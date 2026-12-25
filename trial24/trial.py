"""24 小时影子采集。只读主库，独立记账，不发消息，不交易。"""
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
import random
from email.utils import parsedate_to_datetime

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from wear import depth
from monitor import stamp

WATCH = json.loads((ROOT/"watch.json").read_bytes())
KEY = Path("/run/user/1000/cs2-trial24/key")
HOUR = 3600
CAP = 180


def retry_delay(value):
    if value and value.strip().isdigit():
        return max(1,int(value))
    if value:
        try:
            return max(1,math.ceil(parsedate_to_datetime(value).timestamp()-time.time()))
        except (ValueError,TypeError,OverflowError):
            pass
    return 300+random.uniform(0,30)


def init(db):
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS calls(at REAL, purpose TEXT);
        CREATE INDEX IF NOT EXISTS calls_time ON calls(at);
        CREATE TABLE IF NOT EXISTS paused(source TEXT PRIMARY KEY, until REAL);
        CREATE TABLE IF NOT EXISTS samples(
          slot INTEGER, source TEXT, item TEXT, at REAL, ms INTEGER,
          status TEXT, data TEXT, PRIMARY KEY(slot,source,item)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS listings(
          id TEXT PRIMARY KEY, name TEXT, usd REAL, wear REAL, created REAL,
          seen REAL, initial INTEGER);
        CREATE TABLE IF NOT EXISTS scans(at REAL, fresh INTEGER, overflow INTEGER);
    """)


def block(db, source, until):
    with db:
        db.execute("""INSERT INTO paused VALUES(?,?) ON CONFLICT(source)
                      DO UPDATE SET until=max(until,excluded.until)""", (source,until))


def available(db, source, now):
    return not db.execute("SELECT 1 FROM paused WHERE source=? AND until>?",(source,now)).fetchone()


def extra_available(db,now,purpose):
    # 按整六分钟分配，滚动一小时仍为首页预留 120 次。切换期间旧固定查价也算在内。
    total,period,pages,current=db.execute("""SELECT count(*),sum(at>=?),
        sum(purpose='backfill'),sum(purpose='backfill' AND at>=?)
        FROM calls WHERE at>? AND purpose!='feed'""",(now//360*360,now//360*360,now-HOUR)).fetchone()
    return (total<60 and (period or 0)<6 and
            (purpose!='backfill' or ((pages or 0)<20 and (current or 0)<2)))


def reserve(db, now, purpose):
    # 在发请求前扣额度，失败、超时和重启不能清零。两个任务使用同一张表。
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not available(db,'cf',now):
            return False
        used = db.execute("SELECT count(*) FROM calls WHERE at>?", (now-HOUR,)).fetchone()[0]
        if used >= CAP:
            return False
        if purpose in ('backfill','focus') and not extra_available(db,now,purpose):
            return False
        db.execute("INSERT INTO calls VALUES(?,?)",(now,purpose))
        return True


def order(row, template):
    if str(row.get('templateId')) != str(template) or not row.get('purchaseNo'):
        return None
    rule = row.get('abradeText')
    if row.get('typeId') not in (None,-1) or any(row.get(k) not in (None,[], '') for k in
           ('fadeText','specialStyle','purchaseLabelList','type')):
        rule = None
    return [str(row['purchaseNo']),float(row['purchasePrice']),int(row['surplusQuantity']),rule]


def match(wear, orders):
    valid = {}
    for oid,price,count,rule in orders:
        if oid and isinstance(rule,str):
            valid[oid] = ("磨损："+rule,count,price)
    levels = depth(wear,valid.values())
    return next(iter(levels.items()),None)


def comparable(left,right):
    return left is not None and right is not None and abs(left-right)<=30


def feed(db, rows, now, limit,backfill=False):
    previous = db.execute("SELECT max(at) FROM scans").fetchone()[0]
    risky = bool(previous and len(rows)>=limit and min(r[4] for r in rows)>previous)
    with db:
        old = db.total_changes
        db.executemany("INSERT OR IGNORE INTO listings VALUES(?,?,?,?,?,?,?)",
                       [(*r,now,int(previous is None)) for r in rows])
        n = db.total_changes-old if previous else 0
        if not backfill:
            db.execute("INSERT INTO scans VALUES(?,?,?)",(now,n,int(risky)))
    return n, risky


def log(db, slot, source, item, at, ms, status, payload):
    with db:
        db.execute("INSERT OR IGNORE INTO samples VALUES(?,?,?,?,?,?,?)",
                   (slot,source,item,at,int(ms),status,json.dumps(payload,ensure_ascii=False,allow_nan=False)))


def poll_cf(db,slot,item,stop,focus=None,*,cursor=None):
    import requests
    now = time.time()
    src = 'backfill' if cursor else 'focus' if focus else 'feed' if item=='*' else 'cf'
    if now>=stop or db.execute('SELECT 1 FROM samples WHERE slot=? AND source=? AND item=?',
                                (slot,src,item)).fetchone():
        return
    if not reserve(db,now,src):
        log(db,slot,src,item,now,0,'已暂停',{})
        return
    query = dict(type='buy_now',limit=50,sort_by='most_recent',min_price=1)
    if cursor:
        query['cursor']=cursor
    if item!='*':
        query.update(market_hash_name=focus["name"] if focus else WATCH[item],sort_by='lowest_price')
    meta = {"ref":focus} if focus else {}
    next_page=None
    status = '异常'
    try:
        resp = requests.get('https://csfloat.com/api/v1/listings',params=query,
                            headers={'Authorization':KEY.read_text().strip()},
                            allow_redirects=False,timeout=(3,6) if cursor else (5,10))
        headers=resp.headers
        left=int(headers.get('x-ratelimit-remaining',-1))
        reset=int(headers.get('x-ratelimit-reset',0))
        meta.update(remaining=left,reset=reset,limit=int(headers.get('x-ratelimit-limit',0)))
        if resp.status_code in (401,403):
            block(db,'cf',stop)
        elif resp.status_code==429:
            block(db,'cf',max(reset+3,time.time()+retry_delay(headers.get('Retry-After'))))
        elif left<=8:
            block(db,'cf',reset+3 if reset>now else now+3600)
        elif resp.status_code!=200:
            block(db,'cf',now+300)
        status = str(resp.status_code)
        if resp.status_code==200:
            data=resp.json()
            rows=[]
            seeds=[]
            for x in data['data']:
                it=x['item']
                if x.get('state')!='listed' or x.get('type')!='buy_now' or x['price']<=0:
                    continue
                name=it['market_hash_name']
                if item!='*' and name!=query['market_hash_name']:
                    raise ValueError('规格不符')
                rows.append([str(x['id']),name,x['price']/100,it.get('float_value'),stamp(x['created_at'])])
                seller=x.get('seller') or {}
                sid=seller.get('steam_id')
                if sid:
                    stats=seller.get('statistics') or {}
                    seeds.append({"sid":str(sid),"lid":str(x.get("id") or ""),"trades":int(stats.get("total_trades") or stats.get("total_verified_trades") or 0),
                                  "usd":x['price']/100,"name":name,"at":int(now)})
            if seeds:
                try:
                    import whale_radar
                    whale_radar.record_seed_line(ROOT.parent,seeds)
                except Exception:
                    pass
            seen=time.time()
            if item=='*':
                if (not rows and not cursor) or any(not r[4] for r in rows):
                    raise ValueError('最新流为空或时间缺失')
                n,overflow=feed(db,rows,seen,50,backfill=bool(cursor))
                meta.update(new=n,overflow=overflow,ids=[r[0] for r in rows])
                if not cursor and (overflow or n==50):
                    next_page=data.get("cursor")
                    meta["has_next"]=bool(next_page)
            else:
                meta.update(rows=sorted(rows,key=lambda x:x[2]),more=bool(data.get('cursor')))
            status='ok'
    except Exception as e:
        status=type(e).__name__
        block(db,'cf',time.time()+300)
    log(db,slot,src,item,time.time(),1000*(time.time()-now),status,meta)
    return next_page


def baseline(db,slot):
    import requests
    now=time.time()
    if not available(db,'base',now):
        return
    try:
        r=requests.post('https://api-v2.openskin.dev/v1/prices/batch',
                        json={'items':list(WATCH.values())},timeout=(5,12))
        r.raise_for_status()
        data=r.json()['data']
        seen=time.time()
        for tid,name in WATCH.items():
            row=data.get(name) or {}
            c,u=row.get('csfloat') or {},row.get('youpin') or {}
            native=u.get('native_currency') or {}
            log(db,slot,'base',tid,seen,(seen-now)*1000,'ok' if row else '缺失',
                dict(cf=c.get('ask'),uu=native.get('ask') if native.get('code')=='CNY' else None,
                     tc=stamp(c.get('updated_at')),tu=stamp(u.get('updated_at'))))
    except Exception as e:
        log(db,slot,'base','*',time.time(),(time.time()-now)*1000,type(e).__name__,{})
        block(db,'base',time.time()+300)


def import_uu(db, packet,start,stop):
    slot = int(packet['slot'])
    if not (0<=slot<1440 and slot%3==0 and time.time()<stop+120):
        raise ValueError("无效批次")
    save_rows(db,packet,slot,start+slot*60,start,stop)


def save_rows(db,packet,slot,expected,start,stop):
    for row in packet['rows']:
        tid=str(row['id'])
        if tid not in WATCH:
            raise ValueError("目录外")
        at=float(row['at'])
        if not start<=at<stop or abs(at-expected)>150:
            raise ValueError("时间偏差过大")
        offers=[]
        for oid,p,w,ts in row.get("offers",[]):
            if str(oid).isdigit() and 0<float(p)<1e9 and (w is None or 0<=float(w)<=1):
                offers.append([str(oid),float(p),None if w is None else float(w),ts])
        bids={}
        for raw in row.get('orders',[]):
            record=order(raw,tid)
            if record:
                key=hashlib.sha256(record[0].encode()).hexdigest()[:20]
                bids[key]=[key,*record[1:]]
        total=row.get('total')
        status='ok' if offers else '无有效挂单'
        source='uu'
        if packet.get('book_only'):
            source='book'
            status=row.get('issue') or ('ok' if row.get('buy_at') and not row.get('guest') else '求购缺失')
        log(db,slot,source,tid,at,row.get('ms',0),status,
            dict(offers=sorted(offers,key=lambda o:o[1]),orders=list(bids.values()),
                 origin="server" if packet.get("origin")=="server" else "windows",
                 total=total,complete=total is not None and total==len(bids),
                 stock=row.get('stock'),buy_at=row.get('buy_at'),buy_ms=row.get('buy_ms'),
                 list_at=row.get('list_at'),list_price=row.get('list_price'),
                 issue=row.get('issue','')))

"""从新增挂单筛选少量原页复查目标，消息交给独立的 QQ 服务。"""
import json
import time
import sqlite3
import hashlib
import os
from decimal import Decimal, ROUND_HALF_UP
from contextlib import closing
from statistics import median
from datetime import datetime,timedelta,timezone
from . import trial as t
import resale
import qq_alerts

BJ=timezone(timedelta(hours=8))
LIVE=t.ROOT/"live-start"


def init(db):
    db.executescript("""
        CREATE INDEX IF NOT EXISTS recent_feed ON listings(seen);
        CREATE TABLE IF NOT EXISTS instant(
          id TEXT PRIMARY KEY, name TEXT, usd REAL, seen REAL, checked REAL,
          reason TEXT, message TEXT, sent TEXT, finished REAL);
        CREATE INDEX IF NOT EXISTS instant_time ON instant(checked);
        CREATE INDEX IF NOT EXISTS instant_unsent ON instant(checked) WHERE sent IS NULL AND message IS NOT NULL;
        CREATE INDEX IF NOT EXISTS instant_name ON instant(name,checked);
        CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY, checked REAL, data TEXT);
        CREATE INDEX IF NOT EXISTS review_time ON reviews(checked);
        CREATE INDEX IF NOT EXISTS instant_samples ON samples(source,at);
        CREATE TABLE IF NOT EXISTS fast_prices(
          item TEXT,slot INTEGER,observed REAL,cents INTEGER,stock INTEGER,
          stage TEXT,base INTEGER,direction INTEGER,PRIMARY KEY(item,slot));
    """)


def new_price(db, slot, item, observed, price, stock):
    raw=Decimal(str(price or 0))
    cents=int((raw*100).quantize(Decimal("1"),rounding=ROUND_HALF_UP)) if raw.is_finite() and raw>0 else 0
    with db:
        prev=db.execute("""SELECT slot,observed,cents,stage,base,direction FROM fast_prices
                           WHERE item=? ORDER BY slot DESC LIMIT 3""",(item,)).fetchall()
        if prev and (slot<=prev[0][0] or observed<=prev[0][1]):
            return None
        stage,base,direction="积累",None,0
        history=[(slot,observed,cents),*prev]
        if not cents:
            stage="无效"
        elif prev and (slot-prev[0][0]!=3 or observed-prev[0][1]>720):
            stage="过期"
        elif prev and prev[0][3] in ("候选","确认","持续"):
            base,direction=prev[0][4:6]
            active=cents*1000>=base*1025 if direction==1 else cents*100<=base*98
            stage=("确认" if prev[0][3]=="候选" else "持续") if active else "取消"
        elif len(prev)==3 and all(a[0]-b[0]==3 and 0<a[1]-b[1]<=720 and b[2]
                                  for a,b in zip(history,prev)):
            base=sorted(r[2] for r in prev)[1]
            direction=1 if cents*1000>=base*1025 else -1 if cents*100<=base*98 else 0
            stage="候选" if direction else "平稳"
        db.execute("INSERT INTO fast_prices VALUES(?,?,?,?,?,?,?,?)",
                   (item,slot,observed,cents or None,stock,stage,base,direction))
    return stage,base,direction


def on_quote(db,slot,item,row):
    price=min((float(x[1]) for x in row["offers"]),default=None)
    new_price(db,slot,item,row["at"],price,row.get("stock"))


def candidate(x, ref, now):
    return bool(ref and ref["template"] and ref["rate"] and (ref["uu"] or 0)>resale.MIN_PRICE
                and resale.liquid(ref["stock"],ref["cf_count"])
                and not x.get("initial") and x["usd"]>0 and 0<=now-x["seen"]<=25
                and x["created"] and 0<=now-x["created"]<=120
                and resale.discover(resale.cost(x["usd"],ref["rate"]),int(Decimal(str(ref["uu"]))*100)))


def evaluate(x, ref, page):
    return resale.message(x,ref,page)


def allow(db,name,usd,now,reason="求购达标"):
    recent=db.execute("""SELECT min(usd) FROM instant WHERE name=? AND checked>?
                         AND message IS NOT NULL AND reason!='UU异动'
                         AND (reason!='挂单速报' OR ?='挂单速报')""",(name,now-600,reason)).fetchone()[0]
    return recent is None or usd<=recent*.98


def record(db, x, now, reason, message=None,details=None):
    with db:
        db.execute("""INSERT OR IGNORE INTO instant(id,name,usd,seen,checked,reason,message)
                      VALUES(?,?,?,?,?,?,?)""",
                   (x['id'],x['name'],x['usd'],x['seen'],now,reason,message))
        if details:
            db.execute("INSERT OR IGNORE INTO reviews VALUES(?,?,?)",
                       (x["id"],now,json.dumps(details,ensure_ascii=False,allow_nan=False)))


def shortlist(db,now,enabled):
    rows=db.execute("""SELECT * FROM listings l WHERE initial=0 AND seen>=?
                        AND NOT EXISTS(SELECT 1 FROM instant i WHERE i.id=l.id)
                        ORDER BY usd""",(max(now-60,enabled),)).fetchall()
    if not rows:
        return []
    chosen={}
    with closing(sqlite3.connect((t.ROOT.parent/"行情.sqlite").as_uri()+"?mode=ro",uri=True)) as main:
        main.row_factory=sqlite3.Row
        latest=main.execute("SELECT * FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
        if not latest or now-latest['collected']>7200:
            return []
        path=t.ROOT.parent/"悠悠列表.sqlite"
        recent=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=1) if path.is_file() else None
        if recent:
            recent.row_factory=sqlite3.Row
        try:
            for row in rows:
                x=dict(row)
                if now-x["seen"]>25:
                    record(db,x,now,"复查容量不足")
                    continue
                ref=main.execute("""SELECT template,cn,category,stock,cf_count,uu,? AS rate FROM items
                                    JOIN quotes ON id=item WHERE name=? AND batch=?""",
                                 (latest["rate"],x["name"],latest["batch"])).fetchone()
                if recent and ref and ref["template"]:
                    ref=resale.list_ref(recent,x["name"],dict(ref),now)
                if not candidate(x,ref,now):
                    record(db,x,now,"初筛未过")
                elif x["name"] in chosen or not allow(db,x["name"],x["usd"],now):
                    record(db,x,now,"同款抑制")
                else:
                    if recent:
                        ref.update(qq_alerts.context(recent,x["name"],ref["template"],now))
                    chosen[x["name"]]=(x,dict(ref))
        finally:
            if recent:
                recent.close()
    return sorted(chosen.values(),key=lambda v:resale.priority(v[0]["usd"],v[1]),reverse=True)


def review(db,uid,rows,ct,ref,page,now,normalized=False):
    # 逐件先核算，优先真正达标的实物。最低价未过线也保留在网页供核查。
    name=ref["name"]
    reason,text,details,selected="价差未过线",None,{},None
    for lid,sku,usd,wear,created in rows:
        if sku!=name:
            continue
        x=dict(id=lid,name=name,usd=usd,wear=wear,seen=ct)
        current={}
        result=resale.alert(x,ref,page,normalized,current)
        if not details and current:
            details,selected=current,usd
        if not result:
            continue
        if not resale.worth_sending(current):
            if not text:
                reason="仅网页"
            continue
        if result[0]=="求购达标" or not text or (details["bid"] is None and current["bid"]):
            reason=result[0]
            text=qq_alerts.cross_brief(current,reason)
            details,selected=current,usd
        if reason=="求购达标":
            break
    if not details:
        reason="缺价、错时或流动性不足"
    elif text and not allow(db,name,selected,now,reason):
        reason,text="速报抑制",None
    marker=dict(id=uid,name=name,usd=selected,seen=ct)
    record(db,marker,now,reason,text,details)


def page_quota(db,now):
    # 固定轮复用既有页面样本，不占临时复核页的分钟额度。
    used=db.execute("""SELECT count(*) FROM instant WHERE checked>? AND id NOT LIKE 'watch-%'
         AND reason IN ('线索','回落或错时','失败','求购达标','求购未达标','挂单速报','速报抑制','价差未过线','缺价、错时或流动性不足','仅网页')""",
         (now-60,)).fetchone()[0]
    return max(0,3-used)


def list_page(market,name,tid,ct,now):
    if market is None or not 0<=now-ct<=45:
        return None
    r=market.execute("""SELECT observed,price,stock FROM quotes JOIN items USING(k)
            WHERE name=? AND template=? AND observed BETWEEN ? AND ?
            ORDER BY observed DESC LIMIT 1""",(name,tid,ct-30,min(ct+30,now))).fetchone()
    if not r:
        return None
    return dict(at=r[0],list_price=r[1],stock=r[2],orders=[])


def collect_page(p,ref,ct,deadline,market,lookup,read_book=None):
    from .server_uu import buy_book,collect
    tid=str(ref["template"])
    if market is None:
        page={"orders":[]}
        collect(p,tid,page,True,deadline)
        return page
    page=list_page(market,ref["name"],tid,ct,time.time())
    if not page and lookup and time.time()+5<deadline:
        page=lookup(ref,deadline)
    if page and page["stock"]>=resale.MIN_STOCK and page["list_price"]>resale.MIN_PRICE*100:
        if read_book:
            read_book(p,tid,page,deadline)
        else:
            buy_book(p,tid,page,False,deadline,direct=True)
    return page or {}


def verify_feed(p,db,stop,enabled,market=None,lookup=None,read_book=None):
    from .server_uu import Stop
    from playwright.sync_api import Error
    now=time.time()
    quota=page_quota(db,now)
    # 定向在售页与新挂单共用同一浏览器和分钟限额，不重发历史记录。
    for slot,item,ct,data in db.execute("""SELECT slot,item,at,data FROM samples
        WHERE source='focus' AND status='ok' AND at BETWEEN ? AND ? ORDER BY at""",
        (max(enabled,now-60),now)).fetchall():
        uid=f"focus-{slot}-{item}"
        if db.execute("SELECT 1 FROM instant WHERE id=?",(uid,)).fetchone():
            continue
        sample=json.loads(data)
        ref,rows=sample["ref"],sample["rows"]
        if time.time()-ct>25:
            record(db,dict(id=uid,name=ref["name"],seen=ct,usd=None),time.time(),"复查容量不足")
            continue
        if quota<=0 or time.time()+5>=stop:
            continue
        if not rows:
            record(db,dict(id=uid,name=ref["name"],seen=ct,usd=None),now,"海外无在售")
            continue
        ref["nearby"]=qq_alerts.nearby(rows)
        if market is not None:
            info=qq_alerts.context(market,ref["name"],item,time.time())
            if not info["movement"] and ref.get("movement") and ref.get("ut"):
                info["movement"]=f"{ref['movement']}（列表 {qq_alerts.clock(ref['ut'],'%H:%M:%S')}）"
            ref.update(info)
        page={"orders":[]}
        quota-=1
        try:
            if str(ref["template"])!=item:
                raise ValueError("定向模板不符")
            page=collect_page(p,ref,ct,min(stop,ct+30),market,lookup,read_book)
            review(db,uid,rows,ct,ref,page,time.time())
        except (Stop,Error,ValueError,KeyError,TypeError,TimeoutError) as exc:
            print("定向复核异常",item,type(exc).__name__,len(page.get("offers",[])),len(page["orders"]),flush=True)
            record(db,dict(id=uid,name=ref["name"],seen=ct,usd=None),time.time(),"失败")
            if isinstance(exc,Stop):
                raise
            return
    # 定向先查。低收益新单只占一个名额，估算过线的新单可使用空余名额。
    new_used=db.execute("""SELECT count(*) FROM instant WHERE checked>? AND id NOT LIKE 'watch-%'
        AND id NOT LIKE 'focus-%' AND reason IN ('失败','求购达标','挂单速报','速报抑制','价差未过线','缺价、错时或流动性不足','仅网页')""",
        (now-60,)).fetchone()[0]
    for x,ref in shortlist(db,time.time(),enabled):
        if time.time()-x["seen"]>25:
            record(db,x,time.time(),"复查容量不足")
            continue
        if quota<=0 or (new_used>=1 and not resale.priority(x["usd"],ref)[0]):
            # 不落终态，下次调度在原采样时限内重试。
            break
        if time.time()+5>=stop:
            break
        page={"orders":[]}
        try:
            ref=dict(ref,name=x["name"])
            page=collect_page(p,ref,x['seen'],min(stop,x['seen']+30),market,lookup,read_book)
            review(db,x["id"],[[x["id"],x["name"],x["usd"],x.get("wear"),x["created"]]],
                   x["seen"],ref,page,time.time())
            quota-=1
            new_used+=1
        except Stop:
            record(db,x,time.time(),"失败")
            raise
        except (Error,ValueError,KeyError,TypeError,TimeoutError) as exc:
            print("新单复核异常",ref["template"],type(exc).__name__,len(page.get("offers",[])),len(page["orders"]),flush=True)
            record(db,x,time.time(),"失败")
            break


def watch(db,rate,now,enabled,interval=3,market=None):
    # 六款直采仅比较相邻有效轮次。重启不能补发过时消息。
    since=max(enabled,now-45)
    rows=db.execute("""SELECT u.slot,u.item,u.at,c.at,u.data,c.data,u.source
        FROM samples u JOIN samples c ON c.slot=u.slot AND c.item=u.item
        WHERE u.source IN ('uu','book') AND c.source='cf' AND u.status='ok' AND c.status='ok'
        AND u.at>=? AND max(u.at,c.at)>=? ORDER BY u.source='uu' DESC""",(since-30,since)).fetchall()
    for slot,item,ut,ct,ud,cd,source in rows:
        uid=f"watch-{slot}-{item}"
        if not t.comparable(ct,ut) or db.execute("SELECT 1 FROM instant WHERE id=?",(uid,)).fetchone():
            continue
        u,c=map(json.loads,(ud,cd))
        if not c["rows"]:
            continue
        name=t.WATCH[item]
        if source=="book":
            page=list_page(market,name,item,ct,now)
            if (u.get("list_price") and u.get("stock") and t.comparable(ct,u.get("list_at"))
                    and u["list_at"]<=now and (not page or u["list_at"]>page["at"])):
                page=dict(at=u["list_at"],list_price=u["list_price"],stock=u["stock"])
            if not page or not t.comparable(ct,u.get("buy_at")) or u.get("issue"):
                continue
            u.update(at=page["at"],stock=page["stock"],list_price=page["list_price"])
        elif not u["offers"]:
            continue
        else:
            u["at"]=ut
        category,cn=json.loads((t.ROOT.parent/"品种.json").read_bytes())[name]
        listings=[r for r in c["rows"] if r[1]==name]
        if not listings:
            continue
        ref=dict(name=name,template=item,cn=cn,category=category,source="固定复核",cf_count=len({r[0] for r in listings}),
                 rate=rate,nearby=qq_alerts.nearby(listings))
        if market is not None:
            ref.update(qq_alerts.context(market,name,item,now))
        review(db,uid,listings,ct,ref,u,now,True)


def quick_confirm(db,market,s,cn,now,price):
    from uu_market import direction
    if (not price or price<=resale.MIN_PRICE*100 or not 15<=now-s["trigger"]<=180
            or direction(price,s["base"])!=s["direction"]):
        return False
    uid=f"uu-{s['k']}-{s['trigger']}"
    text=qq_alerts.market_card(market,s,cn,now,quick=price)
    record(db,dict(id=uid,name=s["name"],usd=None,seen=s["trigger"]),now,"UU异动",text)
    return True


def market_alerts(db,market,catalog,now,enabled):
    rows=market.execute("""SELECT s.*,i.name,i.template FROM signals s JOIN items i USING(k)
        JOIN quotes q ON q.k=s.k AND q.observed=s.confirmed
        WHERE confirmed BETWEEN ? AND ? AND active=1 AND stage='确认'
        AND q.price>? AND q.stock>=?""",
        (max(enabled,now-60),now,resale.MIN_PRICE*100,resale.MIN_STOCK)).fetchall()
    for s in rows:
        name=s["name"]
        uid=f"uu-{s['k']}-{s['trigger']}"
        if name not in catalog or db.execute("SELECT 1 FROM instant WHERE id=?",(uid,)).fetchone():
            continue
        last=db.execute("""SELECT max(seen) FROM instant WHERE name=? AND reason='UU异动'
                           AND sent='已回执' AND id LIKE ?""",(name,f"uu-{s['k']}-%")).fetchone()[0]
        text=qq_alerts.market_card(market,s,catalog[name][1],now,last)
        record(db,dict(id=uid,name=name,usd=None,seen=s["confirmed"]),s["confirmed"],"UU异动",text)


def activity(points,now,buy):
    """只统计近 168 个完整小时，每小时最多取一个成交样本。"""
    end=int(now//3600)
    hours={}
    for r in points:
        if not isinstance(r,dict) or r.get("sourceType")!=0 or type(r.get("time")) is not int:
            continue
        h=r["time"]//3600000
        price=str(r.get("price",""))
        if end-168<=h<end and price.replace(".","",1).isdecimal() and len(price)<=15:
            cents=int(Decimal(price)*100)
            if cents>0 and (h not in hours or r["time"]>hours[h][0]):
                hours[h]=(r["time"],cents)
    recent=[price for h,(_,price) in hours.items() if h>=end-24]
    mid=int(median(recent)) if recent else None
    net=resale.net(buy,mid) if mid else None
    if not hours:
        status="成交样本未核实"
    elif len(hours)<84 or len(recent)<12:
        status="成交活跃小时不足"
    elif not resale.worth_sending(dict(buy=buy,net=net)):
        status="样本中位价净余不足"
    else:
        status="通过"
    return dict(end=end*3600,day=len(recent),week=len(hours),mid=mid,net=net,status=status)


def check_activity(db,now,read):
    # 三条跨市路径共用发送前复核。浏览器等待期间不锁库，完成后同时更新卡片和网页。
    row=db.execute("""SELECT i.id,i.reason,r.data,i.checked FROM instant i JOIN reviews r USING(id)
        WHERE i.sent IS NULL AND i.message IS NOT NULL AND i.reason IN ('求购达标','挂单速报')
        AND i.checked BETWEEN ? AND ? AND json_extract(r.data,'$.activity') IS NULL
        ORDER BY i.reason='求购达标' DESC,i.checked LIMIT 1""",(now-60,now)).fetchone()
    if not row:
        return
    uid,reason,data,checked=row
    detail=json.loads(data)
    a=activity(read(detail["template"]),checked,detail["buy"])
    detail["activity"]=a
    if a["status"]=="通过":
        text=qq_alerts.cross_brief(detail,reason)
    else:
        reason,text="仅网页",None
    with db:
        if db.execute("UPDATE instant SET reason=?,message=? WHERE id=? AND sent IS NULL",
                      (reason,text,uid)).rowcount:
            db.execute("UPDATE reviews SET data=? WHERE id=?",(json.dumps(detail,ensure_ascii=False),uid))


def flush(db,now):
    import qq_dispatch
    import qq_bot
    paused=(t.ROOT/"cross-paused").exists()
    with db:
        db.execute("""UPDATE instant SET sent='已过期未发' WHERE sent IS NULL AND message IS NOT NULL
                   AND reason IN ('求购达标','挂单速报','UU异动') AND checked<?""",(now-60,))
    rows=db.execute("""SELECT id,message,checked,reason FROM instant WHERE sent IS NULL
                      AND (?=0 OR reason='UU异动')
                      AND (reason='UU异动' OR EXISTS(SELECT 1 FROM reviews r WHERE r.id=instant.id
                           AND json_extract(r.data,'$.activity.status')='通过'))
                      AND reason IN ('求购达标','挂单速报','UU异动')
                      AND message IS NOT NULL AND checked BETWEEN ? AND ?
                      ORDER BY reason='求购达标' DESC,checked,id LIMIT 1""",
                    (paused,now-60,now)).fetchall()
    if not rows:
        return
    prefix={"求购达标":"instant-","挂单速报":"instant-ask-","UU异动":"uu-"}[rows[0][3]]
    key=prefix+hashlib.sha256(str(rows[0][0]).encode()).hexdigest()[:24]
    with db:
        db.executemany("UPDATE instant SET sent='待核',finished=? WHERE id=?",[(now,r[0]) for r in rows])
    msg=rows[0][1]
    ok=qq_dispatch.deliver(qq_bot.CONFIG,key,msg)
    finished=time.time()
    with db:
        db.executemany("UPDATE instant SET sent=?,finished=? WHERE id=?",
                       [("已回执" if ok else "未发送",finished,r[0]) for r in rows])
    print("即时消息",len(rows),"条线索", "已回执" if ok else "未发送",flush=True)


if __name__=="__main__":
    import fcntl
    from .run import switch_slot
    os.umask(0o077)
    lock=(t.ROOT/"instant.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    start=json.loads((t.ROOT/"window.json").read_bytes())["start"]
    db=sqlite3.connect(t.ROOT/"shadow.sqlite",timeout=10)
    t.init(db)
    init(db)
    enabled=float(LIVE.read_text())
    catalog=json.loads((t.ROOT.parent/"品种.json").read_bytes())
    market=sqlite3.connect((t.ROOT.parent/"悠悠列表.sqlite").as_uri()+"?mode=ro",uri=True,timeout=1)
    market.row_factory=sqlite3.Row
    market_start=max(enabled,time.time())
    with closing(sqlite3.connect((t.ROOT.parent/"行情.sqlite").as_uri()+"?mode=ro",uri=True)) as main:
        while time.time()<start+86400:
            rate=main.execute("SELECT rate,collected FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
            if rate and rate[0] and 0<=time.time()-rate[1]<=7200:
                switch=switch_slot()
                step=6 if switch is not None and time.time()>=start+switch*60 else 3
                watch(db,rate[0],time.time(),enabled,step,market)
            market_alerts(db,market,catalog,time.time(),market_start)
            try:
                flush(db,time.time())
            except Exception as exc:
                print("发送未获确认，保留待核",type(exc).__name__,getattr(exc,"code",""),flush=True)
                time.sleep(20)
            time.sleep(2)

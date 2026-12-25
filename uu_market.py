"""悠悠列表行情。所有价格按人民币分保存，时间为 UTC 秒。"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
import random
import sqlite3
import time



def init(db):
    db.row_factory=sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS rounds(
        rid INTEGER PRIMARY KEY, started REAL, ended REAL, status TEXT, missed INTEGER);
    CREATE TABLE IF NOT EXISTS scope(rid INTEGER PRIMARY KEY,pool INTEGER,watched INTEGER);
    CREATE TABLE IF NOT EXISTS pages(
        rid INTEGER, category TEXT, page INTEGER, started REAL, observed REAL, saved REAL,
        status TEXT, n INTEGER, kept INTEGER, duplicates INTEGER, invalid INTEGER);
    CREATE INDEX IF NOT EXISTS pages_round ON pages(rid,status);
    CREATE TABLE IF NOT EXISTS items(
        k INTEGER PRIMARY KEY, template INTEGER, name TEXT, UNIQUE(template,name));
    CREATE INDEX IF NOT EXISTS names ON items(name);
    CREATE TABLE IF NOT EXISTS quotes(
        k INTEGER,rid INTEGER,observed REAL,price INTEGER,stock INTEGER,category TEXT,
        page INTEGER,chain REAL, PRIMARY KEY(k,rid)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS by_round ON quotes(rid,k);
    CREATE INDEX IF NOT EXISTS by_time ON quotes(k,observed);
    CREATE TABLE IF NOT EXISTS details(
        k INTEGER,rid INTEGER,observed REAL,sell INTEGER,buy INTEGER,PRIMARY KEY(k,rid));
    CREATE TABLE IF NOT EXISTS signals(
        k INTEGER,direction INTEGER,window INTEGER,anchor REAL,trigger REAL,confirmed REAL,
        base INTEGER,latest INTEGER,stage TEXT,active INTEGER,sent REAL,
        PRIMARY KEY(k,direction,trigger));
    CREATE UNIQUE INDEX IF NOT EXISTS current_signal ON signals(k) WHERE active=1;
    CREATE INDEX IF NOT EXISTS dispatch ON signals(confirmed,sent);
    """)


def minor(value):
    try:
        d=Decimal(str(value))
        if d.is_finite() and 0<d<100000000:
            return int((d*100).quantize(Decimal(1),rounding=ROUND_HALF_UP))
    except InvalidOperation:
        pass
    return None


def pause(retry, failures):
    if retry and retry.strip().isdigit():
        return max(1,int(retry))
    if retry:
        try:
            return max(1,parsedate_to_datetime(retry).timestamp()-time.time())
        except (ValueError,TypeError,OverflowError):
            pass
    return min(1800,60*2**min(5,failures-1))+random.uniform(0,20)


def begin(db, ts):
    with db:
        return db.execute("INSERT INTO rounds(started,status) VALUES(?,'运行中')",(ts,)).lastrowid


def finish(db,rid,ts,status="完成",missed=0):
    with db:
        db.execute("UPDATE rounds SET ended=?,status=?,missed=? WHERE rid=?",(ts,status,missed,rid))
        for k, in db.execute("SELECT k FROM signals WHERE active=1").fetchall():
            last=db.execute("SELECT * FROM quotes WHERE k=? ORDER BY rid DESC LIMIT 1",(k,)).fetchone()
            if status!='中止' and last and (last['rid']==rid or pending_tail(db,last,rid+1,ts)):
                continue
            db.execute("""UPDATE signals SET active=0,stage=CASE WHEN stage='候选' THEN '过期' ELSE stage END
                         WHERE active=1 AND k=?""",(k,))


def pending_tail(db,last,rid,ts):
    """只允许正常轮转等待。实际扫过却未命中、中止、缺轮或超过十二分钟均断链。"""
    if last["category"]!="轮转" or not 0<ts-last["observed"]<=720:
        return False
    intact=db.execute("""SELECT count(*) FROM rounds r WHERE rid>? AND rid<? AND status='完成'
        AND NOT EXISTS (SELECT 1 FROM pages p WHERE p.rid=r.rid AND p.category='轮转' AND p.page=?)""",
        (last['rid'],rid,last['page'])).fetchone()[0]
    return intact==rid-last['rid']-1


def direction(p,base):
    if 1000*p>=1025*base:
        return 1
    if 100*p<=98*base:
        return -1
    return 0


def detect(db,k,rid,ts,price,chain):
    s=db.execute('SELECT * FROM signals WHERE k=? AND active=1',(k,)).fetchone()
    if s:
        if chain==ts:
            db.execute("""UPDATE signals SET active=0,stage=CASE WHEN stage='候选' THEN '过期' ELSE stage END
                          WHERE k=? AND active=1""",(k,))
            return
        if direction(price,s['base'])==s['direction']:
            if s['stage']=='候选':
                db.execute("UPDATE signals SET stage='确认',confirmed=?,latest=? WHERE k=? AND active=1",
                           (ts,price,k))
        else:
            db.execute("""UPDATE signals SET active=0,stage=CASE WHEN stage='候选' THEN '取消' ELSE stage END
                          WHERE k=? AND active=1""",(k,))
        return
    if chain==ts:
        return
    last=db.execute("""SELECT observed,price FROM quotes WHERE k=? AND rid<? AND observed>=?
                       ORDER BY rid DESC LIMIT 3""",(k,rid,chain)).fetchall()
    if len(last)<3:
        return
    anchor,base=sorted(last,key=lambda x:x[1])[1]
    win=0
    sign=direction(price,base)
    for minutes in (60,180,360):
        if sign or ts-chain < minutes*60:
            break
        target=ts-minutes*60
        prev=db.execute("""SELECT observed,price FROM quotes WHERE k=? AND observed BETWEEN ? AND ?
                           ORDER BY observed DESC LIMIT 1""",(k,max(chain,target-720),target)).fetchone()
        if prev:
            anchor,base=prev
            win=minutes
            sign=direction(price,base)
    if sign:
        db.execute("""INSERT INTO signals(k,direction,window,anchor,trigger,base,latest,stage,active)
                      VALUES(?,?,?,?,?,?,?,'候选',1)""",(k,sign,win,anchor,ts,base,price))


def save_page(db,catalog,rid,category,page,started,observed,items):
    kept=dup=invalid=0
    with db:
        prev=db.execute("SELECT status FROM rounds WHERE rid=?",(rid-1,)).fetchone()
        for item in items:
            name=item.get("commodityHashName")
            if name not in catalog:
                continue
            tid,stock=item.get("id"),item.get("onSaleCount")
            price=minor(item.get("price"))
            if not price or type(stock) is not int or stock<=0 or not str(tid).isdecimal() or int(tid)<=0:
                invalid+=1
                continue
            db.execute('INSERT OR IGNORE INTO items(template,name) VALUES(?,?)',(int(tid),name))
            k=db.execute("SELECT k FROM items WHERE template=? AND name=?",(int(tid),name)).fetchone()[0]
            last=db.execute('SELECT rid,observed,chain,category,page FROM quotes WHERE k=? ORDER BY rid DESC LIMIT 1',(k,)).fetchone()
            if last and last['rid']>=rid:
                dup+=1
                continue
            chain=observed
            if (last and prev and prev[0] in ('完成','部分')
                    and (last["rid"]==rid-1 or (category=="轮转" and pending_tail(db,last,rid,observed)))
                    and 0<observed-last['observed']<=720):
                chain=last['chain']
            db.execute("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?)",
                       (k,rid,observed,price,stock,category,page,chain))
            detect(db,k,rid,observed,price,chain)
            kept+=1
        db.execute("INSERT INTO pages VALUES(?,?,?,?,?,?,'ok',?,?,?,?)",
                   (rid,category,page,started,observed,time.time(),len(items),kept,dup,invalid))
    return kept


def failure(db,rid,category,page,started,now,status):
    with db:
        db.execute("INSERT INTO pages VALUES(?,?,?,?,?,?,?,0,0,0,0)",
                   (rid,category,page,started,now,time.time(),status))


def repairs(db,rid,bounds,watch,budget):
    urgent=list(db.execute("""SELECT DISTINCT category,page FROM pages p WHERE rid=?
        AND status!='ok' AND category!='详情' AND NOT EXISTS
        (SELECT 1 FROM pages x WHERE x.rid=p.rid AND x.category=p.category AND x.page=p.page AND x.status='ok')""",(rid,)))
    targets=[tuple(x) for x in urgent]
    for name in sorted(watch):
        row=db.execute("""SELECT category,page,rid FROM quotes JOIN items USING(k)
                          WHERE name=? ORDER BY rid DESC LIMIT 1""",(name,)).fetchone()
        if row and row[2]!=rid:
            targets.extend((row[0],row[1]+j) for j in (0,-1,1))
    return list(dict.fromkeys((cat,p) for cat,p in targets if 1<=p<=bounds.get(cat,0)))[:budget]


def details_due(db,rid,limit):
    return db.execute("""SELECT q.k,i.template,i.name FROM quotes q JOIN items i USING(k)
       LEFT JOIN signals s ON s.k=q.k AND s.active=1
       LEFT JOIN quotes p ON p.k=q.k AND p.rid=q.rid-1
       LEFT JOIN details d ON d.k=q.k AND d.rid=q.rid
       WHERE q.rid=? AND q.price>=500 AND q.stock>=10 AND d.k IS NULL AND
         (s.k IS NOT NULL OR (q.chain<q.observed AND abs(q.price-p.price)*1000>=15*p.price))
       ORDER BY CASE WHEN s.confirmed=q.observed THEN 0 WHEN s.stage='候选' THEN 1
                     WHEN s.active=1 THEN 2 ELSE 3 END, q.observed DESC LIMIT ?""",(rid,limit)).fetchall()


def save_detail(db,k,rid,observed,sell,buy):
    with db:
        db.execute("INSERT OR IGNORE INTO details VALUES(?,?,?,?,?)",(k,rid,observed,sell,buy))

"""有限复核额度内，将 UU 异动及静态价差引入海外最低在售页。"""
from collections import defaultdict
from contextlib import closing
import json
import sqlite3
import time
from trial24 import trial as t
import resale


def move(points,now):
    if not points or not 0<=now-points[-1][0]<=720:
        return ""
    ts,price,stock=points[-1][:3]
    options=[]
    for row in points[:-1]:
        at,p,q=row[:3]
        if 300<=ts-at<=2700 and price*100>=p*102 and stock*100<=q*97:
            options.append((price/p-stock/q,at,p,q))
    if not options:
        return ""
    _,at,p,q=max(options)
    gap=(points[-1][3]>at if len(points[-1])>3 else any(
         b[0]-a[0]>720 for a,b in zip(points,points[1:]) if a[0]>=at))
    mark="断档候选" if gap else "量价候选"
    return f"UU {mark} · {round((ts-at)/60)}分钟 涨 {price/p-1:.2%}，在售 {stock/q-1:.2%}"


def fixed(slot,count):
    items=sorted(t.WATCH,key=int)
    shift=(int(slot)//6*2)%len(items)
    group=(items+items)[shift:shift+len(items)-count]
    return sorted(group,key=int)


def pool(main,market,now):
    latest=main.execute("SELECT batch,collected,rate FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
    if not latest or not latest[2] or not 0<=now-latest[1]<=7200:
        return []
    raw=main.execute("""SELECT name,cn,category,template,stock,cf_count,uu,cf,uu_time,cf_time FROM items
        JOIN quotes ON id=item WHERE batch=? AND template>0 AND stock>=? AND cf_count>=? AND cf>0 AND uu>?""",
        (latest[0],resale.MIN_STOCK,resale.MIN_CF,resale.MIN_PRICE))
    points=defaultdict(list)
    for k,tid,name,ts,p,q,chain in market.execute("""SELECT i.k,i.template,i.name,q.observed,q.price,q.stock,q.chain
            FROM rounds r JOIN quotes q ON r.rid=q.rid JOIN items i ON q.k=i.k
            WHERE r.started>=? AND q.observed BETWEEN ? AND ? ORDER BY q.observed""",
            (now-4000,now-3420,now)):
        points[name,tid].append((ts,p,q,chain))
    rising={r[0] for r in market.execute("""SELECT name FROM signals JOIN items USING(k)
        WHERE active=1 AND direction=1 AND trigger BETWEEN ? AND ?""",(now-720,now))}
    results=[]
    for name,cn,cat,tid,stock,count,ask,usd,ut,ct in raw:
        history=points[name,tid]
        motion=move(history,now)
        if not motion and name in rising and history and now-history[-1][0]<=720:
            motion="UU 升价触发 · 查海外存量"
        if history and now-history[-1][0]<=720 and (not ut or history[-1][0]>=ut):
            ut,cents,stock,_=history[-1]
            ask=cents/100
        if stock<resale.MIN_STOCK or ask<=resale.MIN_PRICE:
            continue
        buy=resale.cost(usd,latest[2])
        fresh=ut and ct and 0<=now-ut<=7200 and 0<=now-ct<=7200
        if not motion and not (fresh and resale.discover(buy,round(ask*100))):
            continue
        results.append(dict(name=name,cn=cn,category=cat,template=str(tid),cf_count=count,rate=latest[2],
                            movement=motion,source="异动复核" if motion else "价差复核",
                            gap=round(ask*100/buy-1,5),ut=ut,ct=ct,uu=ask,stock=stock,usd=usd))
    def rank(r):
        passed,margin=resale.priority(r["usd"],r)
        return passed,bool(r["movement"]),r["ut"]//60 if r["movement"] else 0,margin
    return sorted(results,key=rank,reverse=True)


def plan(db,slot,now):
    existing=db.execute("SELECT data FROM samples WHERE slot=? AND source='route'",(slot,)).fetchone()
    if existing:
        return json.loads(existing[0])
    if db.execute("SELECT 1 FROM samples WHERE slot=? AND source='cf'",(slot,)).fetchone():
        return []
    selected=ranked(db,now)[:4]
    t.log(db,slot,"route","*",now,0,"ok",selected)
    return selected


def ranked(db,now):
    def ro(name):
        return closing(sqlite3.connect((t.ROOT.parent/name).as_uri()+"?mode=ro",uri=True,timeout=1))
    with ro("行情.sqlite") as main,ro("悠悠列表.sqlite") as market:
        candidates=pool(main,market,now)
    recent={r[0] for r in db.execute("""SELECT item FROM samples WHERE source='focus' AND at>?
        AND (at>? OR EXISTS (SELECT 1 FROM reviews v WHERE json_extract(v.data,'$.template')=samples.item
              AND v.checked>=samples.at))""",(now-1800,now-360))}
    # 同一个完整小时内，活跃小时不足的商品降至末尾。整点更新后重新竞争。
    thin={r[0] for r in db.execute("""SELECT json_extract(data,'$.template') FROM reviews
        WHERE checked>=? AND json_extract(data,'$.activity.status')='成交活跃小时不足'""",
        (now//3600*3600,))}
    return sorted((r for r in candidates if r["template"] not in recent),
                  key=lambda r:r["template"] in thin)


def follow(db,slot,stop):
    # 六分钟总计六次；候选充足时每 90 秒释放一个定向名额。
    offset=slot%6
    if offset in (0,3):
        return
    start=slot-offset
    row=db.execute("SELECT data FROM samples WHERE slot=? AND source='route'",(start,)).fetchone()
    picks=json.loads(row[0]) if row else []
    slots=list(db.execute("SELECT item,slot FROM samples WHERE source='focus' AND slot>=? AND slot<?",
                          (start,start+6)))
    used={r[0] for r in slots}
    width=1.5 if len(picks)>2 else 3
    if len(slots)>=len(picks) or any((r[1]-start)//width==offset//width for r in slots):
        return
    try:
        current=ranked(db,time.time())
    except sqlite3.Error:
        return
    ref=next((r for r in current+picks if str(r["template"]) not in used),None)
    if ref and (ref.get("movement") or offset%width>=min(2,width-.5)):
        t.poll_cf(db,slot,ref['template'],stop,ref)


def wait_for_prices(db,slot,until,stop):
    # 等待新单流的空档只监听本机列表库。没有新增页面，不重新跑候选查询。
    path=t.ROOT.parent/"悠悠列表.sqlite"
    if slot%3 and path.exists() and time.time()+16<until:
        try:
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.2)) as market:
                version=market.execute("PRAGMA data_version").fetchone()[0]
                while time.time()+18<until:
                    time.sleep(2)
                    current=market.execute("PRAGMA data_version").fetchone()[0]
                    if current!=version:
                        follow(db,slot,stop)
                        version=current
        except sqlite3.Error as exc:
            print("列表更新检查暂缓",type(exc).__name__,flush=True)
    time.sleep(max(0,until-time.time()))


def diverted(db):
    return sum(len(json.loads(r[0])) for r in db.execute("SELECT data FROM samples WHERE source='route'"))


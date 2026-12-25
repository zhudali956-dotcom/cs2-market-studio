"""24 小时固定窗口的行情采集、合并与统计。"""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import math
import os
import sqlite3
import sys
import time

from . import trial as t
from monitor import fresh
import radar

BJ=timezone(timedelta(hours=8))


def clock(x):
    return datetime.fromtimestamp(x,BJ).strftime("%m-%d %H:%M:%S")


def current_slot(start,now):
    if start<=now<start+86400:
        return int((now-start)//60)


def switch_slot():
    path=t.ROOT/"fast.json"
    return json.loads(path.read_bytes())["minute"] if path.exists() else None


def schedule(elapsed, switch):
    # 保留旧整分钟编号，新增半分钟只用于新挂单，六款配对仍使用整分钟编号。
    fast=switch is not None and elapsed>=switch*60
    slot=int(elapsed//30)/2 if fast else int(elapsed//60)
    return slot, slot%(6 if fast else 3)==0, slot+(.5 if fast else 1)


def targets(elapsed,switch):
    minutes=min(1440,max(0,int(elapsed//60)+1))
    old=min(minutes,switch) if switch is not None else minutes
    scans=old+max(0,min(2880,int(elapsed//30)+1)-old*2) if switch is not None else old
    rounds=len(range(0,old,3))+len(range(0,minutes,6))-len(range(0,old,6))
    return scans,rounds*len(t.WATCH)


def pairs(db):
    seen=set()
    for row in db.execute("""
        SELECT c.slot,c.item,c.at ct,u.at ut,c.data c,u.data u,b.data b,b.at bt,u.source
        FROM samples c JOIN samples u ON c.slot=u.slot AND c.item=u.item
        LEFT JOIN samples b ON c.slot=b.slot AND c.item=b.item AND b.source='base'
        WHERE c.source='cf' AND u.source IN ('uu','book') AND c.status='ok' AND u.status='ok'
        ORDER BY c.slot,c.item,u.source='uu' DESC"""):
        cf,uu=json.loads(row["c"]),json.loads(row["u"])
        key=row["slot"],row["item"]
        if not cf["rows"] or key in seen:
            continue
        if row["source"]=="book":
            if not uu.get("list_price") or not uu.get("list_at"):
                continue
            ut,ask=uu["list_at"],uu["list_price"]/100
        elif uu.get("offers"):
            ut,ask=row["ut"],uu["offers"][0][1]
        else:
            continue
        seen.add(key)
        first=cf["rows"][0]
        synced=t.comparable(row['ct'],ut)
        bid=None
        if synced and t.comparable(row['ct'],uu.get('buy_at')):
            bid=t.match(first[3],uu["orders"])
        base=json.loads(row["b"] or "{}")
        yield dict(slot=row["slot"],item=row['item'],cf=first[2],wear=first[3],
                   uu=ask,bid=bid,complete=uu['complete'],synced=synced,
                   skew=abs(row['ct']-ut),base=base,
                   control=t.comparable(row['ct'],row['bt']) and t.comparable(ut,row['bt']))


def stats(values):
    v=sorted(values)
    return "暂无样本" if not v else f"中位 {v[(len(v)-1)//2]:.2f}，P95 {v[math.ceil(.95*len(v))-1]:.2f}"


def report(db,start):
    now=time.time()
    stop=start+86400
    switch=switch_slot()
    slots,expected=targets(now-start,switch)
    shifted=radar.diverted(db)
    expected-=shifted
    rows=list(pairs(db))
    both=[r for r in rows if r["synced"]]
    valid=[r for r in both if r["bid"] and r["complete"]]
    events=list(db.execute("SELECT at,fresh,overflow FROM scans ORDER BY at"))
    times=[r[0] for r in events]
    catalog=json.loads((t.ROOT.parent/'品种.json').read_bytes())
    listings=list(db.execute("SELECT name,created,seen FROM listings WHERE initial=0"))
    ages=[seen-born for _,born,seen in listings if born and born<=seen]
    lines=["# CS2 直采对照试验","",f"北京时间 {clock(start)} 至 {clock(stop)}，报告更新于 {clock(now)}。",
           "已到期，按实际覆盖统计。" if now>=stop else "试验进行中，末轮数据可能尚未到齐。","",
           "## 渠道运行","",
           f"- 最新挂单成功 {len(events)}/{slots} 轮。排除首屏初始存量后首次见到 {len(listings)} 个不同 ID，目录内 {sum(n in catalog for n,_,_ in listings)} 个。疑似翻页溢出 {sum(r[2] for r in events)} 轮。",
           f"- 新挂单创建至首次观察（秒）{stats(ages)}。两次成功轮询间隔（秒）{stats([b-a for a,b in zip(times,times[1:])])}。",
           f"- 目标六款 {expected} 个配对机会。实际双价 {len(rows)}，两端相差不超过 30 秒 {len(both)}，另有求购全页读完且磨损匹配 {len(valid)}。两端时差（秒）{stats([r['skew'] for r in rows])}。"]
    if switch is not None:
        lines.append(f"- {clock(start+switch*60)} 起新挂单每 30 秒、海外每 6 分钟轮换、悠悠六款每 3 分钟。已将 {shifted} 个固定名额转给候选复核。")
        switch_time=start+switch*60
        later=[(seen-born) for _,born,seen in listings if seen>=switch_time and born and born<=seen]
        lines.append(f"- 调整后新挂单首见延迟（秒）{stats(later)}。")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instant'").fetchone():
        accepted=list(db.execute("SELECT finished-seen, finished-checked FROM instant WHERE sent='已回执'"))
        limits=db.execute("SELECT count(*) FROM instant WHERE reason='复查容量不足'").fetchone()[0]
        lines.append(f"- 取得 QQ 回执 {len(accepted)} 条线索。首次看到至回执（秒）{stats([v[0] for v in accepted])}，复核后至回执（秒）{stats([v[1] for v in accepted])}。复查容量不足 {limits} 条。回执不等于手机已读。")
    for src in ["feed","cf","focus","uu","book","base"]:
        samples=list(db.execute("SELECT status,ms FROM samples WHERE source=?",(src,)))
        counts=Counter(x[0] for x in samples)
        lines.append(f"- {src} 状态 {dict(counts)}，读取耗时（毫秒）{stats([x[1] for x in samples if x[0]=='ok'])}。")
    origins=Counter()
    issues=Counter()
    for record, in db.execute("SELECT data FROM samples WHERE source='uu'"):
        decoded=json.loads(record)
        origins[decoded.get("origin","windows")]+=1
        issues[decoded.get("issue")]+=1
    lines.append(f"- 悠悠来源（含窗口前记录）服务器 {origins['server']} 条，本机 {origins['windows']} 条。异常 {dict((k,v) for k,v in issues.items() if k)}。")
    rates=[json.loads(r[0])["remaining"] for r in db.execute("SELECT data FROM samples WHERE source IN ('cf','feed') AND status='ok'")]
    lines.append(f"- CSFloat 共享请求计数 {db.execute('SELECT count(*) FROM calls').fetchone()[0]}，实测最低剩余额度 {min(rates) if rates else '未知'}。")
    # 正式库仅作参照。没有逐件同窗核实的价差不作为复核结果。
    main=sqlite3.connect((t.ROOT.parent/'行情.sqlite').as_uri()+'?mode=ro',uri=True)
    try:
        latest=main.execute("SELECT batch,collected,rate FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
        if latest and latest[2]:
            refs={name:(ask,ts) for name,ask,ts in main.execute(
                "SELECT name,uu,uu_time FROM quotes JOIN items ON item=id WHERE batch=?",(latest[0],))}
            recent=[(name,usd,seen) for name,usd,seen in db.execute(
                "SELECT name,usd,seen FROM listings WHERE initial=0 AND seen>=?",(latest[1],))
                if name in refs and refs[name][0] and fresh(refs[name][1],seen)
                and refs[name][0]/(usd*latest[2])>=1.07]
            lines.append(f"- 与最近正式批次（{clock(latest[1])}）对照，满足 7% 表面挂单差的新单 {len(recent)} 条，国内价格可能滞后。")
    finally:
        main.close()
    for src,label in [('cf','海外'),('uu','悠悠')]:
        samples=[r for r in both if r['control'] and r['base'].get(src)]
        diffs=[abs(r['base'][src]/r[src]-1)*100 for r in samples]
        lines.append(f"- {label}直采对比 OpenSkin，同窗 {len(diffs)} 次，首价不同 {sum(d>1e-7 for d in diffs)} 次，绝对相对偏差（%）{stats(diffs)}。")
    lines+=["","## 最近一轮双价","","|品种|海外美元|实物磨损|悠悠元|两端时差|磨损可匹配档位|","|---|---:|---:|---:|---:|---|"]
    if rows:
        last=rows[-1]["slot"]
        for r in rows:
            if r['slot']!=last:
                continue
            name=catalog[t.WATCH[r['item']]][1].replace('|','·')
            bid="缺条件或无匹配" if not r['bid'] else "¥%g × %d"%r['bid']
            if not r["synced"]:
                bid="错时"
            elif not r["complete"]:
                bid+="（部分订单）"
            lines.append(f"|{name}|{r['cf']}|{r['wear']}|{r['uu']}|{r['skew']:.1f} 秒|{bid}|")
        lines.append(f"\n表格对应北京时间 {clock(start+last*60)} 开始的轮次。")
    lines+=["","首次见到的挂单只代表样本内可见记录。旧单改价、撤单、两次轮询间已成交的订单均可能漏掉，不能据此推导真实漏报率。创建时间精确至秒。求购按同款、同档、精确磨损和已知限制过滤，合并同价剩余数量。未核验库存、解锁时间和费用。QQ 仅发送个人提醒，不进行交易。"]
    tmp=t.ROOT/"试验结果.tmp"
    tmp.write_text("\n".join(lines)+"\n",encoding='utf8')
    tmp.replace(t.ROOT/"试验结果.md")


def run(db,start):
    import fcntl
    lock=(t.ROOT/'worker.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    stop=start+86400
    while time.time()<stop:
        if time.time()<start:
            time.sleep(min(3,start-time.time()))
            continue
        slot,focused,following=schedule(time.time()-start,switch_slot())
        t.poll_cf(db,slot,'*',stop)
        if focused:
            try:
                picks=radar.plan(db,slot,time.time()) if slot%6==0 else []
            except sqlite3.Error as exc:
                print("候选源不可用，保留固定轮",type(exc).__name__,flush=True)
                picks=[]
            for item in radar.fixed(slot,len(picks)):
                if time.time()>=min(start+following*60-6,stop):
                    break
                t.poll_cf(db,slot,item,stop)
            if time.time()<stop:
                t.baseline(db,slot)
        elif time.time()<min(stop,start+following*60-6):
            radar.follow(db,slot,stop)
        if slot%1==0:
            report(db,start)
        radar.wait_for_prices(db,slot,min(start+following*60,stop),stop)
    report(db,start)
    lock.close()


if __name__=="__main__":
    os.umask(0o077)
    start=json.loads((t.ROOT/"window.json").read_bytes())['start']
    db=sqlite3.connect(t.ROOT/'shadow.sqlite',timeout=15)
    t.init(db)
    if sys.argv[1]=='run':
        from .instant import init
        init(db)
        run(db,start)
    elif sys.argv[1]=='import':
        t.import_uu(db,json.load(sys.stdin),start,start+86400)
        print("OK")
    elif sys.argv[1]=='report':
        report(db,start)
    db.close()

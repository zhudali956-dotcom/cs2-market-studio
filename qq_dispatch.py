"""只向已经绑定的私人接收者发送有信号的小时合辑和到期总结。"""
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import closing
from urllib.error import HTTPError
import qq_bot
from monitor import ROOT, SPREAD
from qq_preview import trial


def direct(db,rate,after,until):
    from trial24.trial import comparable, WATCH
    from trial24.run import clock
    names=json.loads((ROOT/"品种.json").read_bytes())
    found={}
    prior={}
    for slot,item,ct,ut,c,u in db.execute("""
      SELECT c.slot,c.item,c.at,u.at,c.data,u.data FROM samples c
      JOIN samples u ON c.slot=u.slot AND c.item=u.item
      WHERE c.source='cf' AND u.source='uu' AND c.status='ok' AND u.status='ok'
      AND c.at BETWEEN ? AND ? ORDER BY c.slot""",(after-300,until)):
        cf,uu=json.loads(c),json.loads(u)
        if not comparable(ct,ut) or not cf['rows'] or not uu['offers']:
            continue
        price=uu['offers'][0][1]
        gap=round(100*(price/(cf['rows'][0][2]*rate)-1),6)
        last=prior.get(item)
        prior[item]=(slot,gap)
        if (last and last[0]+3==slot and last[1]<SPREAD<=gap and after<max(ct,ut)<=until
                and price>=5 and (uu.get("stock") or 0)>=10 and len(cf["rows"])>=5):
            found[item]=f"{clock(max(ct,ut))[-8:]} {names[WATCH[item]][1]} 挂单差 {gap:+.1f}%"
    return list(found.values())


def hourly(db, now, shadow=None):
    row = db.execute("SELECT batch,collected FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
    if not row or not 0 <= now-row[1] <= 900:
        return None
    result = trial(db,row[0])
    extra=[]
    if shadow is not None:
        rate=db.execute("SELECT rate FROM batches WHERE batch=?",(row[0],)).fetchone()[0]
        if rate:
            boundary=now//3600*3600+56*60
            extra=direct(shadow, rate, boundary-3600, min(now,boundary))
    if not result["details"] and not extra:
        return None
    text=result["message"].replace(" · 试播", " · 小时提醒")
    if extra:
        text+="\n六款直采近一小时曾越线（非当前报价）\n"+"\n".join(extra)
    return text + "\n全量每类展示一例，完整候选保留在服务器。"


def final_text(db, start, now):
    if now < start+86400:
        return None
    from trial24.run import pairs, clock, targets, switch_slot
    expected, planned = targets(86400,switch_slot())
    import radar
    shifted=radar.diverted(db)
    planned-=shifted
    db.row_factory = sqlite3.Row
    n, fresh, overflow = db.execute(
        "SELECT count(*),coalesce(sum(fresh),0),coalesce(sum(overflow),0) FROM scans").fetchone()
    ages = [r[0] for r in db.execute(
        "SELECT seen-created AS age FROM listings WHERE initial=0 AND seen>=created ORDER BY age")]
    latency = "暂无可计算样本"
    if ages:
        latency=f"中位 {ages[(len(ages)-1)//2]:.1f} 秒，P95 {ages[math.ceil(.95*len(ages))-1]:.1f} 秒"
    data=list(pairs(db))
    close=[r for r in data if r["synced"]]
    matched=sum(bool(r["bid"]) and r["complete"] for r in close)
    comparable=[r for r in close if r["control"] and r["base"].get("uu")]
    changes=sum(abs(r["base"]["uu"]-r["uu"])>1e-6 for r in comparable)
    return (f"【饰品行情助手 · 24 小时试验总结】\n北京 {clock(start)} 至 {clock(start+86400)}\n"
            f"海外最新挂单成功 {n}/{expected} 轮，新见 {fresh} 条，疑似溢出 {overflow} 轮。\n"
            f"新单首见延迟 {latency}。\n"
            f"固定六款计划 {planned} 次配对，另转给异动和价差复核 {shifted} 次。双价 {len(data)}，时差不超过 30 秒 {len(close)}，"
            f"全页读完且磨损可匹配 {matched} 次。\n"
            f"悠悠与聚合报价同窗对照 {len(comparable)} 次，首价不同 {changes} 次。\n"
            "以上为可见样本，不能据此推断真实成交和漏报率。试验已到期。")


def deliver(conf, key, message):
    if not message or not (conf/"broadcast.enabled").exists() or not (conf/"owner").is_file():
        return False
    if key.startswith(("uu-","instant-")) and (conf/"legacy-qq.paused").exists():
        return False
    uu_link="https://www.youpin898.com/market/goods-list?" in message
    if key.startswith("uu-"):
        if not (uu_link and message.startswith(("【UU 升价异动】","【UU 降价异动】"))
                and "次轮已确认" in message and "仅观察挂牌变化" in message):
            return False
    if key.startswith("instant-"):
        if not (uu_link and message.startswith("【CSFloat→UU 价差】") and "https://csfloat.com/item/" in message):
            return False
        if key.startswith("instant-ask-"):
            if "待复核" not in message or "挂牌差不代表利润" not in message or "【求购核算】" in message:
                return False
        elif "【求购核算】" not in message or "求购达标" not in message:
            return False
    folder=conf/"receipts"
    folder.mkdir(mode=0o700,exist_ok=True)
    path=folder/key
    if path.exists():
        return False
    token=qq_bot.access()["access_token"]
    try:
        with path.open("x") as out:
            out.write("pending")
    except FileExistsError:
        return False
    # 连接中断时平台可能已接收。保留待核记录，不盲目重发。
    try:
        if not qq_bot.send(token,message,conf):
            path.write_text("disabled")
            return False
    except HTTPError as exc:
        path.write_text(f"http-{exc.code}")
        raise
    path.write_text(f"accepted {int(time.time())}")
    return True


def readonly(path):
    return sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)


def main(mode):
    now=time.time()
    if mode=="hourly":
        # 保留旧单元兼容入口，小时挂单合辑不再外发。
        print("小时合辑仅写本地，QQ 由即时服务分三类发送")
        return
    elif mode=="summary":
        start=json.loads((ROOT/"trial24"/"window.json").read_bytes())["start"]
        with closing(readonly(ROOT/"trial24"/"shadow.sqlite")) as db:
            text=final_text(db,start,now)
        key=f"summary-{start}"
    else:
        raise ValueError("模式不支持")
    print(key,"QQ 已返回回执" if deliver(qq_bot.CONFIG,key,text) else "不发送")


if __name__=="__main__":
    os.umask(0o077)
    main(sys.argv[1])

"""正式监控。海外查价和个人 QQ 分进程运行，复用原有的报价与推送校验。"""
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import radar
from trial24 import instant,trial

ROOT=Path(__file__).resolve().parent


def poll(db,now):
    # 绝对分钟编号，跨天、服务重启均不复用旧批次。
    slot=int(now//30)/2
    until=(slot+.5)*60
    used,oldest=db.execute("SELECT count(*),min(at) FROM calls WHERE at>?",(now-trial.HOUR,)).fetchone()
    if used>=trial.CAP:
        # 调度抖动可能让上一小时的第一笔尚未到期。稍等后仍须由 reserve 原子核准。
        wait=oldest+trial.HOUR+.01-now
        if 0<wait<=3 and now+wait<until-16:
            time.sleep(wait)
    cursor=trial.poll_cf(db,slot,"*",float("inf"))
    if cursor and time.time()+10<until and trial.extra_available(db,time.time(),"backfill"):
        trial.poll_cf(db,slot,"*",float("inf"),cursor=cursor)
    # 每分钟后半段取一次当前排名；同一批重启不再占用第二个定向名额。
    if (slot%1 and time.time()+16<until and trial.available(db,"cf",time.time())
            and trial.extra_available(db,time.time(),"focus")
            and not db.execute("SELECT 1 FROM samples WHERE slot=? AND source='focus'",(slot,)).fetchone()):
        try:
            picks=radar.ranked(db,time.time())
        except sqlite3.Error as exc:
            print("候选源暂不可用",type(exc).__name__,flush=True)
            picks=[]
        if picks and time.time()+16<until:
            ref=picks[0]
            trial.poll_cf(db,slot,ref["template"],float("inf"),ref)
    return slot,until


def feed(db):
    # 仅此查价进程读取正式密钥。授权拒绝后不自动重试。
    trial.KEY=Path.home()/".config/cs2-market/csfloat.key"
    if not trial.KEY.is_file() or trial.KEY.stat().st_mode & 0o077:
        raise SystemExit(42)
    while True:
        slot,until=poll(db,time.time())
        time.sleep(max(0,until-time.time()))
        if db.execute("SELECT 1 FROM paused WHERE source='cf' AND until=?",(float("inf"),)).fetchone():
            print("CSFloat 授权被拒，已停止查价",flush=True)
            raise SystemExit(42)


def notify(db):
    catalog=json.loads((ROOT/"品种.json").read_bytes())
    market=sqlite3.connect((ROOT/"悠悠列表.sqlite").as_uri()+"?mode=ro",uri=True,timeout=2)
    market.row_factory=sqlite3.Row
    main=sqlite3.connect((ROOT/"行情.sqlite").as_uri()+"?mode=ro",uri=True)
    enabled=time.time()
    while True:
        now=time.time()
        instant.market_alerts(db,market,catalog,now,enabled)
        rate=main.execute("SELECT rate,collected FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
        if rate and rate[0] and 0<=now-rate[1]<=7200:
            instant.watch(db,rate[0],now,enabled,6,market)
        try:
            instant.flush(db,time.time())
        except Exception as exc:
            print("发送未获确认，保留待核",type(exc).__name__,getattr(exc,"code",""),flush=True)
            time.sleep(20)
        time.sleep(2)


if __name__=="__main__":
    import fcntl
    os.umask(0o077)
    mode=sys.argv[1]
    job={"feed":feed,"notify":notify}[mode]
    lock=(ROOT/f"live-{mode}.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    db=sqlite3.connect(ROOT/"live.sqlite",timeout=15)
    trial.init(db)
    instant.init(db)
    job(db)

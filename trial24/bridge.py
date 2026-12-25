"""Windows 端单次只读采样，凭据留在浏览器内，仅传脱敏行情。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parent
MEMO=ROOT/"bridge-status.json"
SSH=["ssh.exe","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes","-o","UpdateHostKeys=no",
     "-o","ConnectTimeout=8","localhost"]
EGO="ego-browser.exe"


def calibrate(row, offset):
    for field in ("at","buy_at"):
        if row.get(field) is not None:
            row[field]+=offset


def write(path, data):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False),encoding="utf8")
    os.replace(tmp,path)


def transfer(path):
    r=subprocess.run([*SSH,"cd ~/cs2-market && /usr/bin/python3 -B -m trial24.run import"],
                     input=path.read_bytes(),capture_output=True,timeout=25)
    if r.returncode==0 and r.stdout.strip()==b"OK":
        path.unlink()
        return True
    return False


def run():
    start=json.loads((ROOT/"window.json").read_bytes())["start"]
    now=time.time()
    stop=start+86400
    slot=int((now-start)//180)*3
    cache=ROOT/"pending"
    cache.mkdir(exist_ok=True)
    state=json.loads(MEMO.read_bytes()) if MEMO.exists() else {}
    if slot<0 or now>=stop or state.get("blocked") or state.get("slot",-1)>=slot:
        return
    if now>start+slot*60+90:
        return
    failures=state.get("failures",0)
    state=dict(slot=slot,started=now,ok=0,uploaded=False,failures=failures)
    write(MEMO,state)
    try:
        sent=time.time()
        clock=subprocess.run([*SSH,"date +%s.%N"],capture_output=True,timeout=10,check=True)
        received=time.time()
        offset=float(clock.stdout)-(received+sent)/2
        if received-sent>3 or abs(offset)>45:
            raise ValueError("时钟误差过大")
        state.update(offset=offset,rtt=received-sent)
        due=start+slot*60-offset
        time.sleep(max(0,due-time.time()))
        write(ROOT/"plan.json",dict(start=start-offset,stop=stop-offset,slot=slot,deep=slot%60==3))
        command="await import('"+(ROOT/"uu.mjs").as_uri()+"')"
        proc=subprocess.run([str(Path.home()/".local/share/ego/active_version_dir"/EGO),"nodejs","-e",command],capture_output=True,timeout=137)
        # ego 的 console.log 在 stderr。禁止将浏览器调试输出、请求头等写入日志。
        lines=(proc.stderr+b"\n"+proc.stdout).splitlines()
        data=json.loads(next(l[13:] for l in lines if l.startswith(b"TRIAL_RESULT ")))
        if proc.returncode or data['slot']!=slot:
            raise ValueError("采样异常")
        rows=data["rows"]
        for row in rows:
            calibrate(row,offset)
        state["ok"]=sum(bool(x["offers"]) for x in rows)
        state["issues"]=[x["issue"] for x in rows if x.get("issue")]
        failures=failures+1 if data["failed"] else 0
        if any(i in ("登录失效","HTTP401","HTTP403","平台拒绝","规格不符") for i in state['issues']):
            state["blocked"]=True
        target=cache/f"{slot:04d}.json"
        write(target,data)
        state["uploaded"]=transfer(target)
        if state["uploaded"]:
            for old in sorted(cache.glob("*.json"))[:2]:
                if not transfer(old):
                    break
    except (StopIteration,ValueError,subprocess.SubprocessError,OSError) as exc:
        failures+=1
        state["error"]=type(exc).__name__
        if isinstance(exc,StopIteration):
            state["blocked"]=True
    state['failures']=failures
    state['blocked']=bool(state.get('blocked') or failures>=3)
    state['ended']=time.time()
    write(MEMO,state)
    with (ROOT/'bridge.log').open('a',encoding='utf8') as f:
        print(json.dumps(state,ensure_ascii=False),file=f)
    if state["blocked"] or not state["uploaded"]:
        sys.exit(1)


if __name__=="__main__":
    run()

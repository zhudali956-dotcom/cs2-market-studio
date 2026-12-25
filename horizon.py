"""七天情景分析只使用已结束的悠悠日线，不参与当前求购达标判定。"""
from datetime import date,timedelta,datetime,timezone
from pathlib import Path
from functools import lru_cache
import json
import statistics

PATH=Path(__file__).with_name('weekly.json')


def funding(buy):
    # 账户 500 美元到账预览，实际显示需付 505.06 美元。整批按金额分摊。
    return (buy*506+49999)//50000


def withdraw_batch(total):
    return max(200,((total+9999)//10000)*100)


def cashout(price):
    # 大额集中提现按 1% 分摊到分。批次最低费及元取整在整批核对。
    return (price+99)//100


def target(buy):
    return ((buy+funding(buy)+1)*100+98)//99


def weekly(rows,end):
    by_day={r["timestamp"][:10]:r["price"] for r in rows if (r.get("price") or 0)>0}
    end=date.fromisoformat(end)
    result=[]
    for i in range(24):
        b=end-timedelta(days=i*7)
        a=b-timedelta(days=7)
        if a.isoformat() in by_day and b.isoformat() in by_day:
            result.append(round(by_day[b.isoformat()]/by_day[a.isoformat()]-1,6))
    return result


@lru_cache(maxsize=1)
def profiles():
    return json.loads(PATH.read_bytes()) if PATH.exists() else {}


def outlook(name,buy,bid,ask):
    data=profiles()
    samples=data.get("items",{}).get(name,[])
    result=dict(target=target(buy),weeks=len(samples),end=data.get("end"),baseline=bid or ask)
    if len(samples)>=8:
        result.update(median=statistics.median(samples),low=sorted(samples)[len(samples)//10])
    return result


def describe(info,has_bid):
    base="匹配求购" if has_bid else "挂牌参考"
    text=f"T+7 估算正收益需 ¥{info['target']/100:.2f}"
    if "median" not in info:
        return text+" · 同款周样本不足"
    change=info["median"]
    return (text+f"\n历史 {info['weeks']} 周涨跌中位 {change:+.1%}，"
            f"按{base}推算 ¥{info['baseline']*(1+change)/100:.2f}（情景）")


def build(main,dest):
    import requests,time
    names=[r[0] for r in main.execute("""SELECT name FROM quotes JOIN items ON id=item
        WHERE batch=(SELECT max(batch) FROM batches) AND uu>30 AND stock>=100 AND cf_count>=30 AND cf>0""")]
    end=datetime.now(timezone.utc).date()-timedelta(days=1)
    start=end-timedelta(days=168)
    data={"end":end.isoformat(),"items":{}}
    for i in range(0,len(names),100):
        batch=names[i:i+100]
        r=requests.post("https://api-v2.openskin.dev/v1/history/batch",timeout=25,
                        json={"marketplace":"youpin","interval":"daily","from":start.isoformat(),
                              "to":end.isoformat(),"items":batch})
        r.raise_for_status()
        for n,rows in r.json()["data"].items():
            if n in batch:
                data["items"][n]=weekly(rows,data["end"])
        time.sleep(1)
    if not data["items"]:
        raise ValueError("周样本为空")
    tmp=dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False),encoding="utf8")
    tmp.replace(dest)
    print("周线截止",end,"覆盖",len(data["items"]),"至少八周",sum(len(x)>=8 for x in data["items"].values()))


if __name__=="__main__":
    import sqlite3,sys
    with sqlite3.connect(Path(sys.argv[1]).resolve().as_uri()+"?mode=ro",uri=True) as db:
        build(db,PATH)


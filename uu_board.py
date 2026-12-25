"""只读取已提交的悠悠行情，独立生成报告，价格信号不可直接外发。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import sqlite3
import statistics
import time

from monitor import ROOT
import uu_market as m

BJ=timezone(timedelta(hours=8))


def clock(ts):
    return datetime.fromtimestamp(ts,BJ).strftime('%m-%d %H:%M:%S')


def render(db,catalog,now):
    lines=["# 悠悠批量监控", "",f"更新于北京时间 {clock(now)}。每 150 秒启动一轮，优先高在售量前页，其余页连续轮转。单轮不保证全目录覆盖。",
           "", "## 最近轮次","","|轮次 / 开始|状态|耗时|请求|有效款|本轮目标|池内覆盖|重复|失败请求|429 / 千次|重点未命中|",
           "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    rounds=db.execute("""SELECT r.*,s.pool,s.watched,count(p.rid) calls,coalesce(sum(kept),0) kept,
        coalesce(sum(duplicates),0) dup,coalesce(sum(p.status!='ok'),0) fails,
        coalesce(sum(p.status='429'),0) rate_count
        FROM (SELECT * FROM rounds ORDER BY rid DESC LIMIT 12) r
        LEFT JOIN pages p USING(rid) LEFT JOIN scope s USING(rid) GROUP BY r.rid ORDER BY r.rid DESC""").fetchall()
    for r in rounds:
        missing=r['missed'] if r['missed'] is not None else '—'
        pool=r['pool'] if r['pool'] is not None else len(catalog)
        lines.append(f"|{r['rid']} / {clock(r['started'])}|{r['status']}|{(r['ended'] or now)-r['started']:.0f} 秒|"
                     f"{r['calls']}|{r['kept']}|{pool}|{r['kept']/max(1,pool):.1%}|{r['dup']}|{r['fails']}|"
                     f"{1000*r['rate_count']/max(1,r['calls']):.1f}|{missing}|")
    if not rounds:
        return "\n".join(lines)
    last=next((r['rid'] for r in rounds if r['status'] in ('完成','部分')),rounds[0]['rid'])
    lines.extend(["","请求含页面预热，按列表操作统计。覆盖率按有效模板与规格数除以本轮观察池大小计算，完成指本轮预算内计划结束。",
                  "",f"## 第 {last} 轮分类","","|分类|页次|有效款|过滤重复|无效|","|---|---:|---:|---:|---:|"])
    for row in db.execute("""SELECT category,count(*),sum(kept),sum(duplicates),sum(invalid)
                   FROM pages WHERE rid=? GROUP BY category ORDER BY sum(kept) DESC""",(last,)):
        lines.append("|"+"|".join(map(str,row))+"|")
    rows=db.execute("""SELECT s.*,i.name,q.stock FROM signals s JOIN items i USING(k)
            JOIN quotes q ON q.k=s.k AND q.observed=s.confirmed WHERE s.confirmed>=?
            ORDER BY s.confirmed DESC LIMIT 300""",(now-86400,)).fetchall()
    pending=db.execute("SELECT count(*) FROM signals WHERE stage='候选' AND active=1").fetchone()[0]
    lines+=["","## 近期已确认异动", "",f"当前候选 {pending} 款。下表最多 300 条。本表仅用于核价，QQ 另按真实求购和收益门槛筛选。"]
    if rows:
        delays=[r['confirmed']-r['trigger'] for r in rows]
        lines+=["",f"候选到确认的延迟中位数 {statistics.median(delays):.0f} 秒。",
                "","|确认时间|品种|窗口|基准价 → 确认价|幅度|同页在售|QQ|","|---|---|---|---|---:|---:|---|"]
    for r in rows:
        name=catalog[r['name']][1].replace('|','·')
        win=str(r['window'])+'分钟' if r['window'] else '前三点'
        lines.append(f"|{clock(r['confirmed'])}|{name}|{win}|{r['base']/100:.2f} → {r['latest']/100:.2f}|"
                     f"{100*(r['latest']/r['base']-1):+.2f}%|{r['stock']}|{'合辑回执' if r['sent'] else '—'}|")
    return "\n".join(lines)+"\n"


def main():
    import fcntl
    os.umask(0o077)
    lock=(ROOT/"uu_board.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    db=sqlite3.connect(ROOT/"悠悠列表.sqlite",timeout=10)
    m.init(db)
    catalog=json.loads((ROOT/'品种.json').read_bytes())
    last=0
    while True:
        now=time.time()
        if now-last>=30:
            dest=ROOT/"悠悠批量报告.md"
            tmp=dest.with_suffix(".tmp")
            tmp.write_text(render(db,catalog,now),encoding="utf8")
            tmp.replace(dest)
            last=now
        time.sleep(5)


if __name__=='__main__':
    main()

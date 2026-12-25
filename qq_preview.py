"""每轮生成一条私聊样稿和一份完整候选明细，不连接 QQ。"""
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

from monitor import MOVE, ROOT, SPREAD, review_labels


def trial(db, batch=None):
    db.row_factory = sqlite3.Row
    latest = db.execute("SELECT * FROM batches WHERE batch=coalesce(?,(SELECT max(batch) FROM batches))",
                        (batch,)).fetchone()
    ts = datetime.fromtimestamp(latest["collected"], timezone(timedelta(hours=8)))
    rows = db.execute("""
        SELECT q.*,cn FROM quotes q JOIN items i ON i.id=q.item
        WHERE batch=? ORDER BY abs(move) DESC, item""", (latest["batch"],)).fetchall()
    delayed = [r for r in rows if r["state"] == "错时" and r["spread"] >= SPREAD]
    labels = review_labels(db, latest)
    counts = list(labels.values())
    moves = [r for r in rows if abs(r["move"] or 0) >= MOVE]
    up = sum(r["move"] > 0 for r in moves)
    groups = {"优先复核": [], "下跌": [], "走强": [], "价差": []}
    cross = rising = falling = 0
    for r in rows:
        if not r["uu"] or r["uu"] < 5 or (r["stock"] or 0) < 10:
            continue
        gap = labels.get(r["item"]) == "新增待复核" and (r["cf_count"] or 0) >= 5
        delta, move = r["stock_delta"], r["move"]
        before = r["stock"] - delta if delta is not None else 0
        # 悠悠单边异动与海外采样是否同步分开判断。
        change = delta / before if before > 0 else 0
        rise = move is not None and move >= 2 and change <= -.05
        fall = move is not None and move <= -MOVE and change >= .05
        if not (gap or rise or fall):
            continue
        cross += gap
        rising += rise
        falling += fall
        if fall:
            group = "下跌"
        elif rise:
            group = "优先复核" if gap else "走强"
        else:
            group = "价差"
        parts = [f"{group} · {r['cn']}", f"悠悠 ¥{r['uu']:.2f}"]
        if move is not None:
            parts.append(f"{move:+.1f}%")
        if delta is not None:
            parts.append(f"在售 {delta:+d} 至 {r['stock']} 件")
        if gap:
            parts.append(f"海外 ${r['cf']:.2f}，挂单差 {r['spread']:+.1f}%")
        elif r["state"] in ("错时", "缺价", "过期", "求购倒挂"):
            parts.append(r["state"])
        groups[group].append("　".join(parts))

    details = [line for group in groups.values() for line in group]
    lines = [f"【饰品行情助手 · 试播】{ts:%m-%d %H:%M} 北京时间",
             f"本轮 {len(details)} 款（同款合并）　价差 {cross} / 走强 {rising} / 下跌 {falling}",
             "大户库存未接入"]
    lines.extend(group[0] for group in groups.values() if group)
    lines.extend([f"全量 {len(rows):,} 款　新增待复核 {counts.count('新增待复核')}　错时观察 {len(delayed):,}",
                  f"恢复同步 {counts.count('恢复同步'):,}　基准不足 {counts.count('基准不足'):,}　持续待复核 {counts.count('持续待复核'):,}",
                  f"悠悠升价 {up}　降价 {len(moves)-up}（±{MOVE}%）",
                  "挂单未扣费，磨损和买盘待核。在售减少也可能是撤单。"])
    return dict(message="\n".join(lines), details=details, counts=[cross, rising, falling],
                priority=len(groups["优先复核"]), batch=latest["batch"])


def preview(db):
    return trial(db)["message"]


def qualified(shadow,now):
    if shadow is not None:
        row=shadow.execute("""SELECT message FROM instant WHERE reason IN ('求购达标','挂单速报','UU异动')
            AND message IS NOT NULL AND checked BETWEEN ? AND ? ORDER BY checked DESC LIMIT 1""",
            (now-60,now)).fetchone()
        if row:
            return row[0]
    return "本次刷新近一分钟无新提醒。QQ 分别提示 UU 异动、待复核挂单价差和求购达标。求购核算按每充值 500 美元收取 5.06 美元及大额集中提现约 1% 估算。"


if __name__ == "__main__":
    with closing(sqlite3.connect((ROOT/"行情.sqlite").as_uri()+"?mode=ro", uri=True)) as conn:
        result = trial(conn)
    shadow=ROOT/"live.sqlite"
    current=qualified(None,time.time())
    if shadow.is_file():
        with closing(sqlite3.connect(shadow.as_uri()+"?mode=ro",uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='instant'").fetchone():
                current=qualified(db,time.time())
    for name, text in [("QQ播报明细.txt", "\n".join(["仅供本地复盘，以下挂单未核实求购，不对外发送。",result["message"].splitlines()[0], *result["details"]])),
                       ("QQ播报预览.txt", current)]:
        dest = ROOT/name
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf8")
        tmp.replace(dest)

"""每次运行下载一份免费行情，按来源时间去重并进行分析。"""
import json
import logging
import math
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import median
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
URL = "https://api.openskin.dev/v1/prices/all"
MOVE = 5
SPREAD = 7
AGE = 3600
SKEW = 600


def init(db, catalog):
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS items(
            id INTEGER PRIMARY KEY, name TEXT UNIQUE, category TEXT, cn TEXT);
        CREATE TABLE IF NOT EXISTS batches(
            batch INTEGER PRIMARY KEY, collected INTEGER, source_count INTEGER, rate REAL);
        CREATE TABLE IF NOT EXISTS quotes(
            batch INTEGER, item INTEGER, cf REAL, cf_count INTEGER, cf_time INTEGER,
            uu REAL, stock INTEGER, uu_time INTEGER, bid REAL, uu_usd REAL, template INTEGER,
            state TEXT, spread REAL, move REAL, stock_delta INTEGER, is_new INTEGER,
            PRIMARY KEY(batch,item)) WITHOUT ROWID;
    """)
    with db:
        db.executemany("INSERT OR IGNORE INTO items(name,category,cn) VALUES(?,?,?)",
                       ((name, *values) for name, values in catalog.items()))


def stamp(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo:
                return int(dt.timestamp())
        except ValueError:
            return None


def price(value):
    if type(value) in (float, int) and math.isfinite(value) and value > 0:
        return value


def quantity(value):
    if type(value) is int and value >= 0:
        return value


def fresh(t, now):
    return t is not None and 0 <= now - t <= AGE


def batch_rate(data, now):
    # 避免几分钱的饰品换成美元时舍入到零。只采用同批较大额且新鲜的报价。
    ratios = []
    for raw in data:
        u = (raw or {}).get("youpin") or {}
        native = u.get("native_currency") or {}
        if (u.get("currency") == "USD" and native.get("code") == "CNY"
                and (price(u.get("ask")) or 0) >= 50 and price(native.get("ask"))
                and fresh(stamp(u.get("updated_at")), now)):
            ratios.append(native["ask"] / u["ask"])
    if len(ratios) >= 50:
        return median(ratios)


def review_label(prev, now):
    """本轮已达标时，用上一轮的价差判定是否首次越过门槛。"""
    if (prev is None or not 0 <= now - prev["collected"] <= 2 * AGE
            or prev["spread"] is None or prev["state"] == "求购倒挂"):
        return "基准不足"
    if prev["spread"] < SPREAD:
        return "新增待复核"
    return "恢复同步" if prev["state"] == "错时" else "持续待复核"


def review_labels(db, batch):
    # 历史批次的旧 is_new 标记不改写，展示和回放使用现行规则。
    prev = db.execute("SELECT max(batch) FROM batches WHERE batch<?", (batch["batch"],)).fetchone()[0]
    rows = db.execute("""
        SELECT item, state, spread, collected FROM quotes JOIN batches USING(batch)
        WHERE batch=?""", (prev,))
    last = {r["item"]: r for r in rows}
    return {item: review_label(last.get(item), batch["collected"])
            for item, in db.execute("SELECT item FROM quotes WHERE batch=? AND state='待复核'",
                                    (batch["batch"],))}


def analyze(raw, prev, now, rate):
    cf, uu = raw.get("csfloat") or {}, raw.get("youpin") or {}
    native = uu.get("native_currency") or {}
    if native.get("code") != "CNY":
        native = {}
    c = price(cf.get("ask")) if cf.get("currency") == "USD" else None
    u = price(native.get("ask"))
    dollar = price(uu.get("ask")) if uu.get("currency") == "USD" else None
    tc, tu = stamp(cf.get("updated_at")), stamp(uu.get("updated_at"))
    stock = quantity(uu.get("ask_volume"))
    link = (raw.get("links") or {}).get("youpin") or ""
    tid = parse_qs(urlsplit(link).query).get("templateId", [""])[0]
    template = int(tid) if tid.isdecimal() and len(tid) <= 12 else None

    # 两端用美元挂单比较，不混用人民币，也不将求购和在售当成成交。
    spread = move = delta = None
    if not (c and u and (rate or dollar)):
        state = "缺价"
    elif not (fresh(tc, now) and fresh(tu, now)):
        state = "过期"
    else:
        spread = round(((u / rate if rate else dollar) / c - 1) * 100, 6)
        if (price(native.get("bid")) or 0) > u:
            state = "求购倒挂"
        elif abs(tc-tu) > SKEW:
            state = "错时"
        else:
            state = "待复核" if spread >= SPREAD else "正常"

    recent = prev and 0 <= now - prev["collected"] <= 2 * AGE
    if (recent and u and prev["uu"] and fresh(tu, now)
            and prev["uu_time"] and prev["uu_time"] <= prev["collected"]
            and 0 < tu - prev["uu_time"] <= 2 * AGE):
        move = round((u / prev["uu"] - 1) * 100, 6)
        if stock is not None and prev["stock"] is not None:
            delta = stock - prev["stock"]
    is_new = state == "待复核" and review_label(prev, now) == "新增待复核"
    return (c, quantity(cf.get("sell_order_count")), tc, u, stock, tu,
            price(native.get("bid")), dollar, template, state, spread, move, delta, int(is_new))


def ingest(db, payload, now):
    data = payload.get("data")
    batch = stamp(payload.get("updated_at"))
    if not isinstance(data, dict) or not data or len(data) != payload.get("count"):
        raise ValueError("快照为空或条数不一致")
    if not fresh(batch, now):
        raise ValueError("快照整体超过一小时或时间无效")
    with db:
        db.execute("BEGIN IMMEDIATE")
        last = db.execute("SELECT max(batch) FROM batches").fetchone()[0]
        if last is not None and batch <= last:
            return False
        previous = {r["item"]: r for r in db.execute(
            "SELECT * FROM quotes JOIN batches USING(batch) WHERE batch=?", (last,))}
        rows = []
        items = db.execute("SELECT id,name FROM items").fetchall()
        rate = batch_rate((data.get(name) for _, name in items), now)
        for item, name in items:
            fields = analyze(data.get(name) or {}, previous.get(item), now, rate)
            rows.append((batch, item, *fields))
        if not rows or not any(r[2] or r[5] for r in rows):
            raise ValueError("没有匹配到可识别的行情")
        db.execute("INSERT INTO batches VALUES(?,?,?,?)", (batch, now, len(data), rate))
        db.executemany("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return True


def download():
    import requests
    # 仅用于 OpenSkin 公开快照，无须上传平台账号、密钥或 Cookie。
    proxy=os.environ.get("OPENSKIN_PROXY")
    r=requests.get(URL,proxies={"https":proxy} if proxy else None,timeout=(6,45))
    r.raise_for_status()
    return r.json()


def main():
    from report import render

    logging.basicConfig(filename=ROOT / "运行.log", encoding="utf-8",
                        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        catalog = json.loads((ROOT / "品种.json").read_bytes())
        with closing(sqlite3.connect(ROOT / "行情.sqlite", timeout=30)) as db:
            init(db, catalog)
            payload = download()
            saved = ingest(db, payload, int(time.time()))
            output = ROOT / "最新行情.html"
            temp = output.with_suffix(".tmp")
            temp.write_text(render(db), encoding="utf-8")
            temp.replace(output)
            total, pairs, signals = db.execute("""
                SELECT count(*),sum(spread IS NOT NULL),sum(is_new) FROM quotes
                WHERE batch=(SELECT max(batch) FROM batches)""").fetchone()
            logging.info("%s，目录 %d，有效双价 %d，本批新增待复核 %d",
                         "写入成功" if saved else "跳过重复或倒序快照", total, pairs, signals)
    except Exception:
        logging.exception("采集或报告更新失败")
        raise


if __name__ == "__main__":
    main()

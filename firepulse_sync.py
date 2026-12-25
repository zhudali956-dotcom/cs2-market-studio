"""FirePulse (firepulse.com.cn) 免登录公开数据源适配器：
1. 同步「热门候选」高净值大商（>= ¥50,000 自动并入 whales.sqlite）；
2. 增量构建 FirePulse 物品 ID <-> Steam market_hash_name 映射表（fp_item_map）；
3. 批量拉取全网跨平台 30 天日线历史底价（ask）、最高求购（bid）与总在售量（listing_count），
   存入 fp_daily_history，用于补齐「持仓雷达」14 日历史价格线、真实大商建仓成本与 7 日涨跌。
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = "https://firepulse.com.cn"
CANDIDATES_URL = BASE_URL + "/v1/monitor/candidates"
MARKET_LIST_URL = BASE_URL + "/v1/market/facade/wiki/market_index_list"
SERIES_BATCH_URL = BASE_URL + "/v1/md/series:batch"

MIN_ENROLL_YUAN = 50_000.0
HISTORY_DAYS = 30
HISTORY_TTL_SEC = 6 * 3600
CATALOG_PAGE_SIZE = 100
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://firepulse.com.cn/inventory",
    "Content-Type": "application/json",
}


def ensure_tables(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS fp_item_map(
            market_hash_name TEXT PRIMARY KEY,
            fp_id TEXT NOT NULL,
            cn TEXT,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_fp_map_id ON fp_item_map(fp_id);

        CREATE TABLE IF NOT EXISTS fp_daily_history(
            name TEXT NOT NULL,
            day_key INTEGER NOT NULL,
            ask_cents INTEGER,
            bid_cents INTEGER,
            listing_count INTEGER,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(name, day_key)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_fp_hist_name ON fp_daily_history(name, day_key DESC);
    """)


def _post_json(url: str, body: dict, timeout: float = 12.0) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=HEADERS,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def fetch_all_candidates(post_fn=_post_json, delay_sec: float = 0.4, max_pages: int = 20) -> list[dict]:
    """拉取 FirePulse 全部公开「热门候选」大商列表。"""
    by_sid: dict[str, dict] = {}
    for pg in range(1, max_pages + 1):
        j = post_fn(CANDIDATES_URL, {"pagination": {"page": pg, "pageSize": 20}})
        d = j.get("data") or {}
        cs = d.get("candidates") or []
        if not cs:
            break
        for c in cs:
            sid = str(c.get("steamId") or "").strip()
            if sid.isdigit() and len(sid) == 17:
                by_sid[sid] = c
        tot_pages = int((d.get("pagination") or {}).get("totalPages") or 1)
        if pg >= tot_pages:
            break
        if delay_sec > 0:
            time.sleep(delay_sec)
    return list(by_sid.values())


def sync_whales(db: sqlite3.Connection, now: int, post_fn=_post_json) -> dict:
    """将 FirePulse 公开候选池中 >= ¥50,000 的大商同步入 whales 表，新公开大户自动插队抓整仓。"""
    ensure_tables(db)
    cands = fetch_all_candidates(post_fn=post_fn)
    if not cands:
        return {"fetched": 0, "ge5w": 0, "added": 0, "updated": 0}

    w_cols = {r[1] for r in db.execute("PRAGMA table_info(whales)")}
    has_dirty = "dirty_at" in w_cols
    has_origin = "origin" in w_cols
    has_pan_note = "pan_note" in w_cols

    existing = {r["id"]: dict(r) for r in db.execute("SELECT id, label, tier, total_value, total_items, last_ok FROM whales")}
    added = 0
    updated = 0
    ge5w = 0

    with db:
        for c in cands:
            sid = str(c.get("steamId") or "").strip()
            val_yuan = float(c.get("totalValue") or 0)
            if val_yuan < MIN_ENROLL_YUAN:
                continue
            ge5w += 1
            val_cents = int(round(val_yuan * 100))
            cnt = int(c.get("totalCount") or 0)
            nick = str(c.get("displayName") or "").strip() or f"FP大商 · {sid[-4:]}"
            is_hidden = bool(c.get("isHidden"))
            tags = [str(t).strip() for t in (c.get("tags") or []) if str(t).strip()]
            fp_note = ("FirePulse: " + " / ".join(tags[:4])) if tags else "FirePulse热榜"
            tier = "S" if val_yuan >= 500_000 else "A"

            if sid not in existing:
                cols = ["id", "label", "tier", "pinned", "auto_added", "added_at", "next_due", "status", "total_items", "total_value"]
                vals = [sid, nick, tier, 0, 1, now, 0 if not is_hidden else now + 86400, "FirePulse入池(私密)" if is_hidden else "FirePulse入池待抓", cnt, val_cents]
                if has_origin:
                    cols.append("origin")
                    vals.append("firepulse")
                if has_dirty and not is_hidden:
                    cols.append("dirty_at")
                    vals.append(now)
                if has_pan_note:
                    cols.append("pan_note")
                    vals.append(fp_note)
                ph = ",".join("?" for _ in cols)
                db.execute(f"INSERT OR IGNORE INTO whales({','.join(cols)}) VALUES({ph})", vals)
                added += 1
            else:
                ex = existing[sid]
                sets = []
                params = []
                if not ex.get("total_value") and val_cents > 0:
                    sets.append("total_value=?")
                    params.append(val_cents)
                if not ex.get("total_items") and cnt > 0:
                    sets.append("total_items=?")
                    params.append(cnt)
                if has_pan_note and tags:
                    sets.append("pan_note=CASE WHEN COALESCE(pan_note,'')='' THEN ? ELSE pan_note END")
                    params.append(fp_note)
                if sets:
                    params.append(sid)
                    db.execute(f"UPDATE whales SET {','.join(sets)} WHERE id=?", params)
                    updated += 1
        db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('fp_whales_at',?)", (str(now),))

    return {"fetched": len(cands), "ge5w": ge5w, "added": added, "updated": updated}


def sync_catalog_pages(db: sqlite3.Connection, now: int, pages: int = 8, start_page: int = 1, post_fn=_post_json, delay_sec: float = 0.35) -> int:
    """增量同步 FirePulse 热门饰品 ID 映射表（每页 100 款，8 页即覆盖前 800 款核心高流动性饰品）。"""
    ensure_tables(db)
    rows = []
    for pg in range(start_page, start_page + pages):
        try:
            j = post_fn(MARKET_LIST_URL, {"page": pg, "page_size": CATALOG_PAGE_SIZE, "pc": True})
        except Exception:
            break
        data = j.get("data")
        items = data if isinstance(data, list) else ((data or {}).get("list") or [])
        if not items:
            break
        for it in items:
            mhn = str(it.get("market_hash_name") or "").strip()
            fid = str(it.get("id") or "").strip()
            cn = str(it.get("name") or "").strip()
            if mhn and fid:
                rows.append((mhn, fid, cn or mhn, now))
        if len(items) < CATALOG_PAGE_SIZE:
            break
        if delay_sec > 0:
            time.sleep(delay_sec)
    if rows:
        with db:
            db.executemany(
                "INSERT OR REPLACE INTO fp_item_map(market_hash_name, fp_id, cn, updated_at) VALUES(?,?,?,?)",
                rows,
            )
    return len(rows)


def sync_history_for_names(
    db: sqlite3.Connection,
    names: list[str],
    now: int,
    days: int = HISTORY_DAYS,
    post_fn=_post_json,
) -> int:
    """批量拉取指定饰品的 FirePulse 日线历史 ask / bid / listing_count 并落盘至 fp_daily_history。"""
    ensure_tables(db)
    if not names:
        return 0
    ph = ",".join("?" for _ in names)
    id_map = {
        r["market_hash_name"]: r["fp_id"]
        for r in db.execute(f"SELECT market_hash_name, fp_id FROM fp_item_map WHERE market_hash_name IN ({ph})", names)
    }
    if not id_map:
        return 0

    # 跳过 6 小时内刚刷过的饰品
    fresh = {
        r[0]
        for r in db.execute(
            f"SELECT name FROM fp_daily_history WHERE name IN ({ph}) GROUP BY name HAVING MAX(updated_at) >= ?",
            (*names, now - HISTORY_TTL_SEC),
        )
    }
    todo = [(nm, fid) for nm, fid in id_map.items() if nm not in fresh]
    if not todo:
        return 0

    saved_items = 0
    batch_sz = 25
    for k in range(0, len(todo), batch_sz):
        chunk = todo[k:k + batch_sz]
        ser_keys = [f"i:{fid}@all" for _, fid in chunk]
        key_to_name = {f"i:{fid}@all": nm for nm, fid in chunk}
        merged: dict[tuple[str, int], list] = {}  # (name, day_key) -> [ask_c, bid_c, qty]

        for metric_idx, metric in enumerate(("ask", "bid", "listing_count")):
            try:
                j = post_fn(SERIES_BATCH_URL, {"series": ser_keys, "metric": metric, "interval": "1d", "count": days})
            except Exception:
                continue
            ts_list = j.get("t") or []
            for item in (j.get("items") or []):
                sk = str(item.get("series") or item.get("requested") or "")
                nm = key_to_name.get(sk)
                if not nm:
                    continue
                vals = item.get("c") if item.get("shape") == "ohlc" else item.get("v")
                if not isinstance(vals, list):
                    continue
                for ts_ms, v in zip(ts_list, vals):
                    if v is None:
                        continue
                    dk = int((int(ts_ms) // 1000 + 28800) // 86400)
                    rec = merged.setdefault((nm, dk), [None, None, None])
                    if metric_idx in (0, 1):
                        fv = float(v)
                        if fv > 0:
                            rec[metric_idx] = int(round(fv * 100))
                    else:
                        iv = int(round(float(v)))
                        if iv >= 0:
                            rec[2] = iv

        if merged:
            up_rows = [(nm, dk, rec[0], rec[1], rec[2], now) for (nm, dk), rec in merged.items()]
            with db:
                db.executemany(
                    "INSERT OR REPLACE INTO fp_daily_history(name, day_key, ask_cents, bid_cents, listing_count, updated_at) VALUES(?,?,?,?,?,?)",
                    up_rows,
                )
            saved_items += len({nm for nm, _ in merged})
    return saved_items


def load_daily_prices(db: sqlite3.Connection, name: str) -> dict[int, int]:
    """返回 {day_key: ask_cents}，供 whale_radar 14 日真实历史成本与走势补全使用。"""
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fp_daily_history'").fetchone():
            return {}
        return {
            int(r["day_key"]): int(r["ask_cents"])
            for r in db.execute(
                "SELECT day_key, ask_cents FROM fp_daily_history WHERE name=? AND ask_cents IS NOT NULL AND ask_cents > 0",
                (name,),
            )
        }
    except sqlite3.Error:
        return {}

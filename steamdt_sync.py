"""SteamDT 开放平台（open.steamdt.com）官方只读同步适配器。

凭据从 ~/cs2-market/steamdt.env（600 权限）热读取，严禁硬编码或打印密钥。
核心能力：
1. sync_broad_index()：拉取 CS2 全市场大盘实时指数、较昨日涨跌幅与近 25 小时走势，写入 whales.sqlite meta，供「总览大屏」实时展示；
2. sync_kline_for_names()：按 Steam marketHashName 拉取悠悠有品官方日 K 线（近 60 天收盘/最高/最低价，温和节拍远低于 120/min 限额），
   存入 sdt_daily_history，用于 100% 补全任意饰品 14 日真实历史价格曲线与大商建仓成本；
3. load_daily_prices() / load_broad_index()：供 whale_radar 与 overview_board 只读读取。
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from pathlib import Path

BASE_URL = "https://open.steamdt.com"
ENV_FILE = "steamdt.env"
BROAD_INDEX_PATH = "/open/cs2/broad/v1/index"
ITEM_KLINE_PATH = "/open/cs2/item/v1/kline"

KLINE_KEEP_DAYS = 60
KLINE_TTL_SEC = 12 * 3600


def load_api_key(root: Path) -> str:
    p = root / ENV_FILE
    if not p.is_file():
        return ""
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s.startswith("STEAMDT_API_KEY="):
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def ensure_tables(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sdt_daily_history(
            name TEXT NOT NULL,
            day_key INTEGER NOT NULL,
            close_cents INTEGER NOT NULL,
            high_cents INTEGER,
            low_cents INTEGER,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(name, day_key)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_sdt_hist_name ON sdt_daily_history(name, day_key DESC);
    """)


def _call_api(api_key: str, path: str, body: dict | None = None, timeout: float = 12.0) -> dict:
    hdrs = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    req = urllib.request.Request(
        BASE_URL + path,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None,
        headers=hdrs,
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def sync_broad_index(db: sqlite3.Connection, root: Path, now: int, call_fn=_call_api) -> dict | None:
    """拉取 SteamDT CS2 大盘最新指数并原子写入 whales.sqlite meta。"""
    key = load_api_key(root)
    if not key:
        return None
    j = call_fn(key, BROAD_INDEX_PATH, None)
    if not j.get("success") or not isinstance(j.get("data"), dict):
        return None
    d = j["data"]
    idx = d.get("broadMarketIndex")
    if idx is None:
        return None
    hist_raw = d.get("historyMarketIndexList") or []
    hist = []
    for pt in hist_raw[-36:]:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                hist.append([int(pt[0]), round(float(pt[1]), 2)])
            except (TypeError, ValueError):
                continue
    blob = {
        "index": round(float(idx), 2),
        "diff": round(float(d.get("diffYesterday") or 0.0), 2),
        "ratio": round(float(d.get("diffYesterdayRatio") or 0.0), 2),
        "updateTime": int(d.get("updateTime") or now),
        "syncedAt": now,
        "history": hist,
    }
    with db:
        db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('steamdt_broad_index',?)", (json.dumps(blob, separators=(",", ":")),))
    return blob


def sync_kline_for_names(
    db: sqlite3.Connection,
    root: Path,
    names: list[str],
    now: int,
    max_items: int = 20,
    delay_sec: float = 0.65,
    call_fn=_call_api,
) -> int:
    """为指定饰品按 marketHashName 拉取悠悠有品官方日 K 线（近 60 天），补全 14 日真实历史成本。"""
    key = load_api_key(root)
    if not key or not names:
        return 0
    ensure_tables(db)
    ph = ",".join("?" for _ in names)
    fresh = {
        r[0]
        for r in db.execute(
            f"SELECT name FROM sdt_daily_history WHERE name IN ({ph}) GROUP BY name HAVING MAX(updated_at) >= ?",
            (*names, now - KLINE_TTL_SEC),
        )
    }
    todo = [nm for nm in names if nm and nm not in fresh and len(nm) <= 100][:max_items]
    if not todo:
        return 0

    saved = 0
    for idx, nm in enumerate(todo):
        try:
            j = call_fn(key, ITEM_KLINE_PATH, {"marketHashName": nm, "type": 2, "platform": "YOUPIN"})
        except Exception:
            continue
        rows_raw = j.get("data") if j.get("success") else None
        if not isinstance(rows_raw, list) or not rows_raw:
            # 若悠悠无日 K 则回退 ALL 全平台日 K
            try:
                j = call_fn(key, ITEM_KLINE_PATH, {"marketHashName": nm, "type": 2, "platform": "ALL"})
                rows_raw = j.get("data") if j.get("success") else None
            except Exception:
                rows_raw = None
        if isinstance(rows_raw, list) and rows_raw:
            up = []
            for pt in rows_raw[-KLINE_KEEP_DAYS:]:
                if not isinstance(pt, (list, tuple)) or len(pt) < 3:
                    continue
                try:
                    ts = int(float(pt[0]))
                    close_y = float(pt[2])
                    high_y = float(pt[3]) if len(pt) > 3 and pt[3] is not None else close_y
                    low_y = float(pt[4]) if len(pt) > 4 and pt[4] is not None else close_y
                    if close_y <= 0:
                        continue
                    dk = int((ts + 28800) // 86400)
                    up.append((nm, dk, int(round(close_y * 100)), int(round(high_y * 100)), int(round(low_y * 100)), now))
                except (TypeError, ValueError):
                    continue
            if up:
                with db:
                    db.executemany(
                        "INSERT OR REPLACE INTO sdt_daily_history(name, day_key, close_cents, high_cents, low_cents, updated_at) VALUES(?,?,?,?,?,?)",
                        up,
                    )
                saved += 1
        if delay_sec > 0 and idx + 1 < len(todo):
            time.sleep(delay_sec)
    return saved


def load_daily_prices(db: sqlite3.Connection, name: str) -> dict[int, int]:
    """返回 {day_key: close_cents}，供 whale_radar 14 日走势与庄家成本补全使用。"""
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sdt_daily_history'").fetchone():
            return {}
        return {
            int(r["day_key"]): int(r["close_cents"])
            for r in db.execute(
                "SELECT day_key, close_cents FROM sdt_daily_history WHERE name=? AND close_cents > 0",
                (name,),
            )
        }
    except sqlite3.Error:
        return {}


def load_broad_index(db: sqlite3.Connection) -> dict | None:
    try:
        row = db.execute("SELECT v FROM meta WHERE k='steamdt_broad_index'").fetchone()
        if not row or not row[0]:
            return None
        return json.loads(row[0])
    except (sqlite3.Error, ValueError):
        return None

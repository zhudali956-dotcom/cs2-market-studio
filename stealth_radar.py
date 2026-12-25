"""全市场在售缩量监测模块（只读复用 行情.sqlite + whales.sqlite + multi.sqlite）。

基于小时级历史批次统计在售量变化与价格波动，筛选近期在售供给明显收缩的饰品。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import whale_radar as wr

LOOKBACK_SEC = 7 * 86400
MAX_SNAPSHOT_ITEMS = 160
CACHE_TTL_SEC = 120

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, float, dict]] = {}


def _ro(path: Path):
    if not path.is_file():
        return None
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return closing(db)


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (int(st.st_mtime // 30), st.st_size)
    except OSError:
        return (0, 0)


def _uu_url(template: int | None) -> str:
    return f"https://www.youpin898.com/market/goods-list?listType=10&templateId={int(template)}&gameId=730" if template else ""


def _cf_url(name: str) -> str:
    return "https://csfloat.com/search?sort_by=lowest_price&type=buy_now&market_hash_name=" + quote(name, safe="")


def _load_whale_track_map(root: Path) -> dict[str, dict]:
    conn = _ro(root / wr.DB_NAME)
    if conn is None:
        return {}
    out: dict[str, dict] = {}
    try:
        with conn as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(radar_items)")}
            if not cols:
                return {}
            has_flow = {"buy_14d", "sell_14d", "buy_days"}.issubset(cols)
            sql = (
                "SELECT name, stage, holder_count, total_qty, total_value"
                + (", COALESCE(buy_14d,0) AS buy_14d, COALESCE(sell_14d,0) AS sell_14d, COALESCE(buy_days,0) AS buy_days" if has_flow else ", 0 AS buy_14d, 0 AS sell_14d, 0 AS buy_days")
                + " FROM radar_items"
            )
            for r in db.execute(sql):
                out[r["name"]] = dict(r)
    except sqlite3.Error:
        return {}
    return out


def compute_stealth_signal(
    name: str,
    cn: str,
    cat: str,
    template: int | None,
    series: list[tuple[int, float, int, float | None, int | None]],
    whale_info: dict | None = None,
) -> dict | None:
    """基础版缩量评估：对比期初与期末在售量跌幅、价格涨跌与估算成交规模。"""
    if len(series) < 4 or wr.is_junk_non_market_item(name, cn):
        return None
    t0, uu0, s0, b0, cf0 = series[0]
    t1, uu1, s1, b1, cf1 = series[-1]
    if uu0 <= 0 or uu1 < 0.5 or s0 < 15 or s1 <= 0:
        return None
    drain_qty = s0 - s1
    drain_pct = drain_qty / s0
    price_chg = (uu1 / uu0) - 1.0
    if drain_pct < 0.12 or drain_qty < 5 or price_chg > 0.35 or price_chg < -0.25:
        return None

    swept_cents = int(round(drain_qty * ((uu0 + uu1) / 2.0) * 100))
    if swept_cents < 50_000:
        return None

    bid_ratio = (b1 / uu1) if (b1 and uu1 > 0) else 0.0
    cf_stock_chg = ((cf1 - cf0) / cf0) if (cf0 and cf0 >= 5 and cf1 is not None) else None

    w = whale_info or {}
    w_holders = int(w.get("holder_count") or 0)
    w_buy14 = int(w.get("buy_14d") or 0)
    w_sell14 = int(w.get("sell_14d") or 0)
    if w_sell14 > w_buy14 and w_sell14 >= 6:
        track, track_label = "whale_dump", "大商在出"
    elif w_buy14 >= 2:
        track, track_label = "resonance", "双轨共振"
    elif w_holders == 0:
        track, track_label = "blind", "盲区新小号"
    else:
        track, track_label = "whale_hold", "大商静持"

    score = min(92.0, max(20.0, drain_pct * 110.0 + (10.0 if abs(price_chg) <= 0.08 else 0.0) + min(15.0, swept_cents / 500_000.0)))
    if track == "whale_dump":
        score = min(score, 38.0)
    score = round(score, 1)
    if track == "whale_dump" or score < 40.0:
        grade, tier = "D", "需警惕"
    elif score >= 70.0:
        grade, tier = "S", "显著缩量"
    elif score >= 52.0:
        grade, tier = "A", "缩量观察"
    else:
        grade, tier = "B", "温和缩量"

    reasons = [
        f"✓ 在售下降 {drain_pct*100:.1f}% ({s0}→{s1})",
        f"✓ 期间价偏 {price_chg*100:+.1f}% · 估算扫货 ¥{swept_cents/100:.0f}",
    ]
    if track == "whale_dump":
        reasons.insert(0, f"✗ 大商池近14日净出货 ({w_sell14}出 vs {w_buy14}吸)")

    return dict(
        name=name, cn=cn or name, cat=cat or "其他", template=template,
        uu_url=_uu_url(template), cf_url=_cf_url(name),
        score=score, grade=grade, tier=tier, pattern="常规缩量",
        track=track, track_label=track_label,
        base_stock=s0, curr_stock=s1, drain_qty=drain_qty, drain_pct=round(drain_pct, 4),
        base_uu_cents=int(round(uu0 * 100)), curr_uu_cents=int(round(uu1 * 100)),
        curr_bid_cents=int(round(b1 * 100)) if b1 else None,
        price_chg=round(price_chg, 4), bid_ratio=round(bid_ratio, 4),
        swept_cents=swept_cents, cf_stock_chg=round(cf_stock_chg, 4) if cf_stock_chg is not None else None,
        down_steps=0, total_steps=max(1, len(series) - 1), single_drop_share=0.0,
        span_hours=round((t1 - t0) / 3600.0, 1),
        whale_holders=w_holders, whale_buy_14d=w_buy14, whale_sell_14d=w_sell14,
        pan_buyers_tags="", reasons=reasons,
    )


def scan_stealth(root: Path, now: int | None = None, limit: int = MAX_SNAPSHOT_ITEMS) -> dict:
    now_i = int(now if now is not None else time.time())
    hp = root / "行情.sqlite"
    if not hp.is_file():
        return dict(at=now_i, summary=dict(totalScanned=0, matchedCount=0, sCount=0, blindSpotCount=0, resonanceCount=0, batches=0), items=[])

    sig = (_file_sig(hp), _file_sig(root / wr.DB_NAME))
    ck = str(root)
    with _CACHE_LOCK:
        hit = _CACHE.get(ck)
        if hit and hit[0] == sig and (time.monotonic() - hit[1]) < CACHE_TTL_SEC:
            return hit[2]

    whale_map = _load_whale_track_map(root)
    items_out = []
    total_scanned = 0
    batch_cnt = 0
    try:
        with _ro(hp) as db:
            batches = db.execute("SELECT batch, collected FROM batches WHERE collected >= ? ORDER BY collected ASC", (now_i - LOOKBACK_SEC,)).fetchall()
            if len(batches) < 4:
                batches = db.execute("SELECT batch, collected FROM batches ORDER BY collected DESC LIMIT 24").fetchall()
                batches.reverse()
            batch_cnt = len(batches)
            if batch_cnt < 4:
                return dict(at=now_i, summary=dict(totalScanned=0, matchedCount=0, sCount=0, blindSpotCount=0, resonanceCount=0, batches=batch_cnt), items=[])
            b_ts = {int(b["batch"]): int(b["collected"]) for b in batches}
            min_b = min(b_ts.keys())
            meta = {int(r["id"]): (r["name"], r["cn"] or r["name"], r["category"] or "其他", r["template"]) for r in db.execute("SELECT id, name, cn, category, template FROM items")}
            total_scanned = len(meta)
            series_map = defaultdict(list)
            for iid, b, uu, stk, bid, cfc in db.execute("SELECT item, batch, uu, stock, bid, cf_count FROM quotes WHERE batch >= ? AND uu > 0 AND stock > 0 ORDER BY batch ASC", (min_b,)):
                ts = b_ts.get(int(b))
                if ts is not None:
                    series_map[int(iid)].append((ts, float(uu), int(stk), float(bid) if bid else None, int(cfc) if cfc is not None else None))
            for iid, ser in series_map.items():
                info = meta.get(iid)
                if not info:
                    continue
                nm, cn, cat, tpl = info
                sig_row = compute_stealth_signal(nm, cn, cat, tpl, ser, whale_map.get(nm))
                if sig_row:
                    items_out.append(sig_row)
    except sqlite3.Error:
        pass

    items_out.sort(key=lambda x: (-x["score"], -x["drain_pct"], -x["swept_cents"]))
    res = dict(
        at=now_i,
        summary=dict(
            totalScanned=total_scanned,
            matchedCount=len(items_out),
            sCount=sum(1 for x in items_out if x["grade"] == "S"),
            blindSpotCount=sum(1 for x in items_out if x["track"] == "blind" and x["grade"] != "D"),
            resonanceCount=sum(1 for x in items_out if x["track"] == "resonance"),
            batches=batch_cnt,
        ),
        items=items_out[:limit],
    )
    with _CACHE_LOCK:
        _CACHE[ck] = (sig, time.monotonic(), res)
    return res


def search_items(root: Path, q: str, now: int | None = None, limit: int = 50) -> dict:
    kw = (q or "").strip()
    if not kw or len(kw) > 100:
        return {"q": kw, "items": []}
    now_i = int(now if now is not None else time.time())
    hp = root / "行情.sqlite"
    if not hp.is_file():
        return {"q": kw, "items": []}
    tokens = [t.lower() for t in kw.split() if t.strip()]
    like_pat = f"%{tokens[0]}%"
    out = []
    try:
        with _ro(hp) as db:
            batches = db.execute("SELECT batch, collected FROM batches ORDER BY collected DESC LIMIT 24").fetchall()
            batches.reverse()
            b_ts = {int(b["batch"]): int(b["collected"]) for b in batches}
            min_b = min(b_ts.keys()) if b_ts else 0
            for r in db.execute("SELECT id, name, cn, category, template FROM items WHERE lower(cn) LIKE ? OR lower(name) LIKE ? LIMIT 120", (like_pat, like_pat)):
                hay = f"{r['cn'] or ''} {r['name'] or ''}".lower()
                if not all(t in hay for t in tokens):
                    continue
                ser = [(b_ts[int(b)], float(u), int(s), float(bd) if bd else None, int(cf) if cf is not None else None)
                       for b, u, s, bd, cf in db.execute("SELECT batch, uu, stock, bid, cf_count FROM quotes WHERE item=? AND batch>=? AND uu>0 ORDER BY batch ASC", (r["id"], min_b))
                       if int(b) in b_ts]
                if not ser:
                    continue
                sig_row = compute_stealth_signal(r["name"], r["cn"] or r["name"], r["category"] or "其他", r["template"], ser)
                if not sig_row:
                    t0, u0, s0, _, _ = ser[0]
                    t1, u1, s1, b1, _ = ser[-1]
                    dp = (s0 - s1) / s0 if s0 > 0 else 0.0
                    pc = (u1 / u0 - 1.0) if u0 > 0 else 0.0
                    sig_row = dict(
                        name=r["name"], cn=r["cn"] or r["name"], cat=r["category"] or "其他", template=r["template"],
                        uu_url=_uu_url(r["template"]), cf_url=_cf_url(r["name"]),
                        score=0.0, grade="B", tier="全库直查", pattern="直查",
                        track="whale_hold", track_label="全库直查", from_search=True,
                        base_stock=s0, curr_stock=s1, drain_qty=s0 - s1, drain_pct=round(dp, 4),
                        base_uu_cents=int(round(u0 * 100)), curr_uu_cents=int(round(u1 * 100)),
                        curr_bid_cents=int(round(b1 * 100)) if b1 else None,
                        price_chg=round(pc, 4), bid_ratio=0.0, swept_cents=0, cf_stock_chg=None,
                        down_steps=0, total_steps=max(1, len(ser) - 1), single_drop_share=0.0,
                        span_hours=round((t1 - t0) / 3600.0, 1), whale_holders=0, whale_buy_14d=0, whale_sell_14d=0,
                        pan_buyers_tags="", reasons=["全库直查模式"],
                    )
                out.append(sig_row)
                if len(out) >= limit:
                    break
    except sqlite3.Error:
        pass
    return {"q": kw, "items": out}


def item_detail(root: Path, name: str, now: int | None = None) -> dict | None:
    now_i = int(now if now is not None else time.time())
    hp = root / "行情.sqlite"
    if not name or not hp.is_file():
        return None
    try:
        with _ro(hp) as db:
            ir = db.execute("SELECT id, name, cn, category, template FROM items WHERE name=?", (name,)).fetchone()
            if not ir:
                return None
            rows = db.execute("""
                SELECT b.collected, q.uu, q.stock, q.bid, q.cf_count
                FROM quotes q JOIN batches b ON b.batch=q.batch
                WHERE q.item=? AND q.uu>0 ORDER BY b.collected DESC LIMIT 72
            """, (ir["id"],)).fetchall()
            rows.reverse()
            series = [(int(r[0]), float(r[1]), int(r[2] or 0), float(r[3]) if r[3] else None, int(r[4]) if r[4] is not None else None) for r in rows]
    except sqlite3.Error:
        return None
    if not series:
        return None
    w_det = wr.item_detail(root, name, now_i) or {}
    sig = compute_stealth_signal(ir["name"], ir["cn"] or ir["name"], ir["category"] or "其他", ir["template"], series)
    return dict(
        now=now_i, name=ir["name"], cn=ir["cn"] or ir["name"], cat=ir["category"] or "其他",
        uu_url=_uu_url(ir["template"]), cf_url=_cf_url(ir["name"]),
        spanHours=round((series[-1][0] - series[0][0]) / 3600.0, 1),
        signal=sig or dict(grade="B", tier="直查", score=0, drain_pct=0, price_chg=0, base_stock=series[0][2], curr_stock=series[-1][2], curr_uu_cents=int(round(series[-1][1]*100)), swept_cents=0, bid_ratio=0, reasons=[]),
        series=[[t, int(round(u*100)), s, int(round(b*100)) if b else None, cf] for t, u, s, b, cf in series],
        holders=w_det.get("holders") or [],
        quotes=w_det.get("quotes") or [],
    )

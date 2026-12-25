"""CS2 量化情报总览大屏（纯只读聚合层，零额外采集配额、零新库、10 秒内存缓存）。

聚合全站 4 大实时数据库（whales.sqlite / multi.sqlite / 行情.sqlite / major_alerts.sqlite）与
实单炼金快照（tradeup_live.json），向默认首屏「总览大屏」提供：
1. aum：监控大商总持仓资产（亿元级汇总）、≥5万大户规模、24h/14d 多空资金净流向、认证派系资金版图、品类持仓分布；
2. workDelta：对比 1 小时前 / 24 小时前的真实系统战果增量（建库数、盲区候选、抓庄碰撞、流水捕获、撮合微秒耗时 + 24h 活跃火花线）；
3. topOpps：四路高确信机会直通车（S级蹭盘 / 全市场潜伏猎手 / 实单高EV炼金 / 安全实时套利），支持点击一键跳入实操页；
4. ticker & liveFeed：顶部实时跑马灯与右侧实时电报播报流（大商进出、暴涨抓庄、系统整仓建库战果、盘口突发异动与重大推送）。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import whale_radar as wr
import steamdt_sync as sdt_sync

CACHE_TTL_SEC = 10.0
_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, dict]] = {}


def _ro(path: Path):
    if not path.is_file():
        return None
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def _fmt_wan(cents: int) -> str:
    y = abs(cents) / 100.0
    sign = "-" if cents < 0 else ""
    if y >= 1e8:
        return f"{sign}¥{y / 1e8:.2f}亿"
    if y >= 1e4:
        return f"{sign}¥{y / 1e4:.1f}万"
    return f"{sign}¥{y:,.0f}"


def _query_whale_stats(root: Path, now: int) -> dict:
    empty = {
        "aum": {
            "totalValueCents": 0,
            "totalItems": 0,
            "valuedWhales": 0,
            "activeWhales": 0,
            "ge5wWhales": 0,
            "ge5wValueCents": 0,
            "panWhales": 0,
            "originatorWhales": 0,
            "syncedWhales": 0,
            "clusterCount": 0,
            "clusterValueCents": 0,
            "flow24h": {"buyCents": 0, "sellCents": 0, "netCents": 0, "buyQty": 0, "sellQty": 0, "buyPct": 50},
            "flow14d": {"buyCents": 0, "sellCents": 0, "netCents": 0, "buyQty": 0, "sellQty": 0, "buyPct": 50},
            "syndicates": [],
            "categories": [],
        },
        "workDelta": {
            "whalesSynced1h": 0,
            "whalesSynced24h": 0,
            "candsNew1h": 0,
            "candsNew24h": 0,
            "candsPending": 0,
            "surgeHits1h": 0,
            "surgeHits24h": 0,
            "events1h": 0,
            "events24h": 0,
            "hourlyActivity": [0] * 24,
        },
        "feed": [],
        "broadIndex": None,
    }
    conn = _ro(root / wr.DB_NAME)
    if conn is None:
        return empty
    try:
        with conn as db:
            w_cols = {r[1] for r in db.execute("PRAGMA table_info(whales)")}
            has_pan = "pan_tags" in w_cols

            r_act = db.execute("SELECT COUNT(*) FROM whales WHERE tier != 'sleep'").fetchone()[0]
            r_all = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_value),0), COALESCE(SUM(total_items),0) "
                "FROM whales WHERE tier != 'sleep' AND COALESCE(total_value,0) > 0"
            ).fetchone()
            r_5w = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_value),0) "
                "FROM whales WHERE tier != 'sleep' AND COALESCE(total_value,0) >= ?",
                (wr.RADAR_MIN_WHALE_VALUE,),
            ).fetchone()
            synced = db.execute("SELECT COUNT(*) FROM whales WHERE tier != 'sleep' AND last_ok IS NOT NULL").fetchone()[0]
            pan_cnt = db.execute("SELECT COUNT(*) FROM whales WHERE tier != 'sleep' AND COALESCE(pan_tags,'') != ''").fetchone()[0] if has_pan else 0
            orig_cnt = db.execute("SELECT COUNT(*) FROM whales WHERE tier != 'sleep' AND COALESCE(alpha_tier,'') IN ('originator','early_alpha')").fetchone()[0] if "alpha_tier" in w_cols else 0

            cl_cnt, cl_val = 0, 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='whale_clusters'").fetchone():
                cr = db.execute("SELECT COUNT(*), COALESCE(SUM(total_value),0) FROM whale_clusters").fetchone()
                cl_cnt, cl_val = int(cr[0] or 0), int(cr[1] or 0)

            # 派系资金版图
            syndicates = []
            if has_pan:
                syn_map = defaultdict(lambda: [0, 0])
                filter_map = {"千战": "pan_qianzhan", "河南会员": "pan_henan", "DTH认证": "pan_dth", "建仓专项": "pan_dth"}
                for row in db.execute("SELECT pan_tags, COALESCE(total_value,0) AS v FROM whales WHERE tier != 'sleep' AND COALESCE(pan_tags,'') != ''"):
                    seen_g = set()
                    for t in (x.strip() for x in str(row["pan_tags"]).split(",") if x.strip()):
                        grp = "DTH认证" if t.startswith("DTH:") else ("建仓专项" if t.startswith("建仓:") else t)
                        if grp in seen_g:
                            continue
                        seen_g.add(grp)
                        syn_map[grp][0] += 1
                        syn_map[grp][1] += int(row["v"] or 0)
                tot_aum = max(1, int(r_all[1] or 0))
                for k, (cnt, val_c) in sorted(syn_map.items(), key=lambda kv: -kv[1][1])[:6]:
                    syndicates.append({
                        "name": k,
                        "count": cnt,
                        "valueCents": val_c,
                        "sharePct": round(val_c / tot_aum, 4),
                        "filterKey": filter_map.get(k, "pan_any"),
                    })

            # 24h & 14d 大商买卖资金流向 + 24 小时活跃脉冲曲线
            flow24 = [0, 0, 0, 0]  # buyC, sellC, buyQ, sellQ
            flow14 = [0, 0, 0, 0]
            hourly = [0] * 24
            h_start = now - 24 * 3600
            for r in db.execute("SELECT at, delta, COALESCE(est_value,0) AS v FROM whale_events WHERE at >= ?", (now - 14 * 86400,)):
                d = int(r["delta"] or 0)
                v = int(r["v"] or 0)
                ts = int(r["at"] or 0)
                if d > 0:
                    flow14[0] += v
                    flow14[2] += d
                elif d < 0:
                    flow14[1] += v
                    flow14[3] += abs(d)
                if ts >= h_start:
                    if d > 0:
                        flow24[0] += v
                        flow24[2] += d
                    elif d < 0:
                        flow24[1] += v
                        flow24[3] += abs(d)
                    b = min(23, max(0, int((ts - h_start) // 3600)))
                    hourly[b] += 1

            def _mk_flow(arr):
                tot = arr[0] + arr[1]
                return {
                    "buyCents": arr[0],
                    "sellCents": arr[1],
                    "netCents": arr[0] - arr[1],
                    "buyQty": arr[2],
                    "sellQty": arr[3],
                    "buyPct": int(round(arr[0] / tot * 100)) if tot > 0 else 50,
                }

            # 品类持仓与 14 日流向
            categories = []
            r_cols = {r[1] for r in db.execute("PRAGMA table_info(radar_items)")}
            if r_cols:
                has_bf = {"buy_14d", "sell_14d"}.issubset(r_cols)
                sql_cat = (
                    "SELECT COALESCE(cat,'其他') AS cat, COUNT(*) AS skus, COALESCE(SUM(total_value),0) AS val"
                    + (", COALESCE(SUM(buy_14d),0) AS b14, COALESCE(SUM(sell_14d),0) AS s14" if has_bf else ", 0 AS b14, 0 AS s14")
                    + " FROM radar_items GROUP BY cat ORDER BY val DESC LIMIT 7"
                )
                for r in db.execute(sql_cat):
                    if int(r["val"] or 0) <= 0:
                        continue
                    categories.append({
                        "cat": r["cat"],
                        "skus": int(r["skus"] or 0),
                        "valueCents": int(r["val"] or 0),
                        "buy14d": int(r["b14"] or 0),
                        "sell14d": int(r["s14"] or 0),
                    })

            # 1h / 24h 工作战果增量
            sync_1h = db.execute("SELECT COUNT(*) FROM whales WHERE last_ok >= ?", (now - 3600,)).fetchone()[0]
            sync_24h = db.execute("SELECT COUNT(*) FROM whales WHERE last_ok >= ?", (now - 86400,)).fetchone()[0]
            cand_1h = db.execute("SELECT COUNT(*) FROM candidates WHERE first_seen >= ?", (now - 3600,)).fetchone()[0]
            cand_24h = db.execute("SELECT COUNT(*) FROM candidates WHERE first_seen >= ?", (now - 86400,)).fetchone()[0]
            cand_pend = db.execute("SELECT COUNT(*) FROM candidates WHERE state = 'new'").fetchone()[0]
            ev_1h = db.execute("SELECT COUNT(*) FROM whale_events WHERE at >= ?", (now - 3600,)).fetchone()[0]
            ev_24h = db.execute("SELECT COUNT(*) FROM whale_events WHERE at >= ?", (now - 86400,)).fetchone()[0]
            surge_1h, surge_24h = 0, 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='whale_t_signals'").fetchone():
                surge_1h = db.execute("SELECT COUNT(*) FROM whale_t_signals WHERE last_at >= ?", (now - 3600,)).fetchone()[0]
                surge_24h = db.execute("SELECT COUNT(*) FROM whale_t_signals WHERE last_at >= ?", (now - 86400,)).fetchone()[0]

            # 实时电报流（合并：大商大额进出 / 暴涨抓庄实锤 / 最近高净值整仓建库）
            feed = []
            # 1) 最近大商进出流水（>= ¥2,000 或 >= 5件）
            pan_sel = ", COALESCE(w.pan_tags,'') AS pan_tags" if has_pan else ", '' AS pan_tags"
            for r in db.execute(f"""
                SELECT e.steam_id, e.at, e.name, COALESCE(e.cn, e.name) AS cn, e.delta, COALESCE(e.est_value,0) AS val,
                       COALESCE(w.label, e.steam_id) AS label{pan_sel}
                FROM whale_events e LEFT JOIN whales w ON w.id = e.steam_id
                WHERE e.at >= ? AND (COALESCE(e.est_value,0) >= 200000 OR ABS(e.delta) >= 5)
                ORDER BY e.at DESC LIMIT 18
            """, (now - 48 * 3600,)):
                d = int(r["delta"] or 0)
                is_buy = d > 0
                pt = str(r["pan_tags"] or "").split(",")[0].strip()
                feed.append({
                    "at": int(r["at"]),
                    "kind": "whale",
                    "tag": pt or ("大商吸筹" if is_buy else "大商出货"),
                    "title": f"{r['label']} {'买入' if is_buy else '出货'} {r['cn']}",
                    "metric": f"{'+' if is_buy else ''}{d}件 · {_fmt_wan(int(r['val']))}" if r["val"] else f"{'+' if is_buy else ''}{d}件",
                    "tone": "up" if is_buy else "down",
                    "jumpTab": "whales",
                    "jumpSeg": "all",
                    "jumpKey": r["name"],
                })

            # 2) 🐋 巨鲸砸盘 / 做T / 洗盘回补实时电报
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='whale_t_signals'").fetchone():
                for r in db.execute("""
                    SELECT kind, kind_label, sid, label, is_mega, name, cn, sell_qty, buy_qty, remain_qty,
                           sell_val, buy_val, note, last_at
                    FROM whale_t_signals
                    WHERE last_at >= ?
                    ORDER BY score DESC, last_at DESC LIMIT 10
                """, (now - 72 * 3600,)):
                    k = r["kind"]
                    tone = "down" if k == "dump_exit" else ("up" if k == "wash_rebound" else "warn")
                    val_c = int(r["sell_val"] or r["buy_val"] or 0)
                    feed.append({
                        "at": int(r["last_at"]),
                        "kind": "surge",
                        "tag": ("🐋 " if r["is_mega"] else "") + r["kind_label"],
                        "title": f"{r['label']} · {r['cn']}",
                        "metric": f"{r['note'][:26]} ({_fmt_wan(val_c)})" if val_c else r["note"][:32],
                        "tone": tone,
                        "jumpTab": "whales",
                        "jumpSeg": "surge",
                        "jumpKey": r["sid"],
                    })

            # 3) 最近系统整仓建库战果（>= ¥15万高净值大商）
            for r in db.execute(f"""
                SELECT id, COALESCE(label, id) AS label, total_items, total_value, last_ok{', COALESCE(pan_tags,"") AS pan_tags' if has_pan else ', "" AS pan_tags'}
                FROM whales
                WHERE last_ok IS NOT NULL AND last_ok >= ? AND COALESCE(total_value,0) >= 15000000
                ORDER BY last_ok DESC LIMIT 10
            """, (now - 6 * 3600,)):
                pt = str(r["pan_tags"] or "").split(",")[0].strip()
                feed.append({
                    "at": int(r["last_ok"]),
                    "kind": "sys",
                    "tag": "建库战果",
                    "title": f"同步大商整仓 · {r['label']}" + (f" [{pt}]" if pt else ""),
                    "metric": f"{_fmt_wan(int(r['total_value']))} · {r['total_items'] or 0}件",
                    "tone": "muted",
                    "jumpTab": "whales",
                    "jumpSeg": "roster",
                    "jumpKey": r["id"],
                })

            return {
                "aum": {
                    "totalValueCents": int(r_all[1] or 0),
                    "totalItems": int(r_all[2] or 0),
                    "valuedWhales": int(r_all[0] or 0),
                    "activeWhales": int(r_act or 0),
                    "ge5wWhales": int(r_5w[0] or 0),
                    "ge5wValueCents": int(r_5w[1] or 0),
                    "panWhales": int(pan_cnt or 0),
                    "originatorWhales": int(orig_cnt or 0),
                    "syncedWhales": int(synced or 0),
                    "clusterCount": cl_cnt,
                    "clusterValueCents": cl_val,
                    "flow24h": _mk_flow(flow24),
                    "flow14d": _mk_flow(flow14),
                    "syndicates": syndicates,
                    "categories": categories,
                },
                "workDelta": {
                    "whalesSynced1h": int(sync_1h or 0),
                    "whalesSynced24h": int(sync_24h or 0),
                    "candsNew1h": int(cand_1h or 0),
                    "candsNew24h": int(cand_24h or 0),
                    "candsPending": int(cand_pend or 0),
                    "surgeHits1h": int(surge_1h or 0),
                    "surgeHits24h": int(surge_24h or 0),
                    "events1h": int(ev_1h or 0),
                    "events24h": int(ev_24h or 0),
                    "hourlyActivity": hourly,
                },
                "feed": feed,
                "broadIndex": sdt_sync.load_broad_index(db),
            }
    except sqlite3.Error:
        return empty


def _query_major_alerts_feed(root: Path, now: int) -> tuple[int, list[dict]]:
    conn = _ro(root / "major_alerts.sqlite")
    if conn is None:
        return 0, []
    try:
        with conn as db:
            sent_24h = db.execute("SELECT COUNT(*) FROM sent_log WHERE status='sent' AND sent_at >= ?", (now - 86400,)).fetchone()[0]
            rows = []
            for r in db.execute(
                "SELECT category, item_key, metric, sent_at, preview FROM sent_log WHERE status='sent' ORDER BY sent_at DESC LIMIT 6"
            ):
                cat = r["category"]
                tag = {"tradeup": "炼金推送", "whale_accum": "连吸推送", "whale_dump": "砸盘预警", "mega_dump": "巨鲸砸盘", "safe_arb": "套利推送", "stealth_accum": "潜伏推送"}.get(cat, "重大信号")
                rows.append({
                    "at": int(float(r["sent_at"] or 0)),
                    "kind": "major",
                    "tag": tag,
                    "title": (r["preview"] or r["item_key"] or "").splitlines()[0][:52],
                    "metric": f"已发QQ",
                    "tone": "down" if cat == "whale_dump" else "up",
                    "jumpTab": "tradeup" if cat == "tradeup" else ("arb" if cat == "safe_arb" else "whales"),
                    "jumpSeg": "stealth" if cat == "stealth_accum" else "all",
                    "jumpKey": r["item_key"] or "",
                })
            return int(sent_24h or 0), rows
    except sqlite3.Error:
        return 0, []


def snapshot(
    root: Path,
    now: int | None = None,
    *,
    multi: dict | None = None,
    whales: dict | None = None,
    stealth: dict | None = None,
    tradeup_live: dict | None = None,
) -> dict:
    """构建「总览大屏」只读快照（10 秒内存缓存，避免高频重复扫表）。"""
    now_i = int(now if now is not None else time.time())
    ck = str(root)
    with _LOCK:
        hit = _CACHE.get(ck)
        if hit and (time.monotonic() - hit[0]) < CACHE_TTL_SEC:
            return hit[1]

    wstat = _query_whale_stats(root, now_i)
    major_24h, major_feed = _query_major_alerts_feed(root, now_i)

    # 补充 multi / stealth / tradeup 战果指标
    m_perf = (multi or {}).get("perf") or {}
    m_srcs = (multi or {}).get("sources") or []
    st_sum = (stealth or {}).get("summary") or {}
    tu_sum = (tradeup_live or {}).get("summary") or {}

    work = wstat["workDelta"]
    work.update({
        "majorSent24h": major_24h,
        "quotesPerMin": int(m_perf.get("updates_per_min") or 0),
        "matchUs": int(m_perf.get("match_us") or 0),
        "totalQuotes": int(m_perf.get("total_quotes") or 0),
        "sourcesOnline": sum(1 for s in m_srcs if s.get("status") == "ok"),
        "sourcesTotal": len(m_srcs),
        "arbTotal": int((multi or {}).get("arbTotal") or 0),
        "strict30Count": int((multi or {}).get("strict30Count") or 0),
        "askPassCount": int((multi or {}).get("askPassCount") or 0),
        "stealthScanned": int(st_sum.get("totalScanned") or 0),
        "stealthBatches": int(st_sum.get("batches") or 0),
        "stealthBlind": int(st_sum.get("blindSpotCount") or 0),
        "stealthResonance": int(st_sum.get("resonanceCount") or 0),
        "stealthS": int(st_sum.get("sCount") or 0),
        "tradeupEv110": int(tu_sum.get("ev110Count") or 0),
        "tradeupEv100": int(tu_sum.get("ev100Count") or 0),
        "tradeupBestRoi": float(tu_sum.get("bestRoi") or 0.0),
    })

    # 四路高确信机会直通车
    radar_rows = (whales or {}).get("radar") or []
    work["followSCount"] = sum(1 for r in radar_rows if r.get("follow_grade") == "S")
    follow_top = []
    for r in radar_rows:
        if r.get("follow_grade") in ("S", "A") and (r.get("buy_14d") or 0) > (r.get("sell_14d") or 0):
            follow_top.append({
                "name": r["name"],
                "cn": r.get("cn") or r["name"],
                "grade": r.get("follow_grade"),
                "win_prob": int(r.get("win_prob") or 0),
                "buy_14d": int(r.get("buy_14d") or 0),
                "sell_14d": int(r.get("sell_14d") or 0),
                "buy_days": int(r.get("buy_days") or 0),
                "pan_tags": r.get("pan_buyers_tags") or "",
                "curr_price": r.get("curr_price"),
            })
            if len(follow_top) >= 5:
                break

    stealth_top = []
    for r in (stealth or {}).get("items") or []:
        if r.get("grade") == "D":
            continue
        stealth_top.append({
            "name": r["name"],
            "cn": r.get("cn") or r["name"],
            "grade": r.get("grade"),
            "score": r.get("score"),
            "track": r.get("track"),
            "track_label": r.get("track_label"),
            "drain_pct": r.get("drain_pct"),
            "price_chg": r.get("price_chg"),
            "swept_cents": r.get("swept_cents"),
        })
        if len(stealth_top) >= 5:
            break

    tradeup_top = []
    for f in (tradeup_live or {}).get("furnaces") or []:
        if int(f.get("blind_count") or 0) > 0:
            continue
        tradeup_top.append({
            "id": f.get("id") or "",
            "title": f.get("title") or f.get("group_cn") or "",
            "roi_pct": float(f.get("roi_pct") or 0),
            "ev_profit": int(f.get("ev_profit") or 0),
            "total_cost": int(f.get("total_cost") or 0),
            "win_prob": float(f.get("win_prob") or 0),
            "platforms": "/".join(f.get("platforms") or []) or "国内直买",
        })
        if len(tradeup_top) >= 5:
            break

    arb_top = []
    for a in (multi or {}).get("arbitrage") or []:
        dr = a.get("dumpRisk")
        if dr and dr.get("level") == "high":
            continue
        if int(a.get("net_ask_cents") or 0) <= 0:
            continue
        arb_top.append({
            "id": a["id"],
            "name": a["name"],
            "cn": a.get("cn") or a["name"],
            "buy_source": a.get("buy_source"),
            "sell_source": a.get("sell_source"),
            "net_ask_pct": float(a.get("net_ask_pct") or 0),
            "net_ask_cents": int(a.get("net_ask_cents") or 0),
            "skew_sec": int(a.get("skew_sec") or 0),
            "strict30": int(a.get("strict30") or 0),
        })
        if len(arb_top) >= 5:
            break

    # 合并盘口突发异动进实时电报流
    feed = list(wstat["feed"]) + major_feed
    for an in ((multi or {}).get("anomalies") or [])[:8]:
        pct_v = float(an.get("pct") or 0)
        is_drop = pct_v < 0
        feed.append({
            "at": int(an.get("detected_at") or now_i),
            "kind": "anom",
            "tag": "海外骤降" if is_drop else "盘口异动",
            "title": f"{an.get('cn') or an.get('name')} ({an.get('source')})",
            "metric": f"{pct_v * 100:+.1f}% · {_fmt_wan(int(an.get('curr_cents') or 0))}",
            "tone": "up" if is_drop else "warn",
            "jumpTab": "arb",
            "jumpSeg": "anom",
            "jumpKey": an.get("id") or "",
        })
    feed.sort(key=lambda x: -int(x.get("at") or 0))
    feed = feed[:36]

    # 顶部实时快讯跑马灯（14 条精华）
    ticker = []
    for it in follow_top[:4]:
        ticker.append({
            "tag": f"跟庄 {it['grade']}级",
            "text": f"{it['cn'].split('(')[0].strip()} 胜率 {it['win_prob']}% · 吸{it['buy_14d']}/出{it['sell_14d']}",
            "tone": "up",
            "jumpTab": "whales",
            "jumpSeg": "all",
            "jumpKey": it["name"],
        })
    for it in stealth_top[:4]:
        ticker.append({
            "tag": it["track_label"],
            "text": f"{it['cn'].split('(')[0].strip()} 存 -{it['drain_pct']*100:.1f}% · 价 {it['price_chg']*100:+.1f}%",
            "tone": "violet" if it["track"] == "blind" else "warn",
            "jumpTab": "whales",
            "jumpSeg": "stealth",
            "jumpKey": it["name"],
        })
    for it in tradeup_top[:3]:
        ticker.append({
            "tag": "实单炼金",
            "text": f"{it['title']} ROI {it['roi_pct']:.1f}% · 净利 +¥{it['ev_profit']/100:.0f}",
            "tone": "up",
            "jumpTab": "tradeup",
            "jumpSeg": "all",
            "jumpKey": it["id"],
        })
    for it in arb_top[:3]:
        ticker.append({
            "tag": "安全套利",
            "text": f"{it['cn'].split('(')[0].strip()} +{it['net_ask_pct']*100:.1f}% (+¥{it['net_ask_cents']/100:.0f})",
            "tone": "up",
            "jumpTab": "arb",
            "jumpSeg": "safe",
            "jumpKey": it["id"],
        })

    out = {
        "at": now_i,
        "broadIndex": wstat.get("broadIndex"),
        "aum": wstat["aum"],
        "workDelta": work,
        "topOpps": {
            "follow": follow_top,
            "stealth": stealth_top,
            "tradeup": tradeup_top,
            "arb": arb_top,
        },
        "ticker": ticker,
        "liveFeed": feed,
    }
    with _LOCK:
        _CACHE[ck] = (time.monotonic(), out)
    return out

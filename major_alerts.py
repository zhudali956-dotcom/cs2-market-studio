"""高价值重大信号 QQ 推送引擎（零日常刷屏、纯本地只读消费、复用 qq_dispatch 官方幂等通道）。

触发门槛（仅推真正高价值、可落地的重大信号）：
1. 实单炼金 >125%：仅 UU/BUFF/CSFloat 真实独立在售单件（blind_count == 0），扣费 ROI >= 125% 且单炉净利 >= ¥30、总投入 >= ¥50。
2. 大商雷达重大异动：
   - 低位连吸 >=3 天：stage == '低位连吸' 且 buy_days >= 3、buy_14d >= 10、buy_14d > sell_14d * 1.5、监控池总货值 >= ¥10,000。
   - 暴涨重仓实锤砸盘：近 24h 百万巨鲸单品清仓出货 >= ¥15,000。
3. 安全高收益套利 >10%：可直买海外源（CSFloat）→ 国内（UU/BUFF/C5），扣费净余 >= 10% 且 >= ¥15、时差 <= 60s，且通过 T+7 防接盘风控（非高危）。
"""

import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import whale_radar as wr
import stealth_radar as sr

ROOT = Path(__file__).resolve().parent
DB_NAME = "major_alerts.sqlite"
SITE_URL = os.environ.get("SITE_URL", "http://127.0.0.1:8765/")
BJ = timezone(timedelta(hours=8))

POLL_INTERVAL_SEC = 30
MAX_PER_HOUR = 6
MIN_GAP_SEC = 15

# 各类信号冷却时长（秒）
COOLDOWN_SEC = {
    "tradeup": 6 * 3600,
    "whale_accum": 24 * 3600,
    "whale_dump": 6 * 3600,
    "mega_dump": 6 * 3600,
    "safe_arb": 4 * 3600,
    "stealth_accum": 24 * 3600,
}

# 门槛常量
TRADEUP_MIN_ROI = 125.0
TRADEUP_MIN_PROFIT_CENTS = 3000   # ¥30
TRADEUP_MIN_COST_CENTS = 5000     # ¥50

ACCUM_MIN_DAYS = 3
ACCUM_MIN_BUY_14D = 10
ACCUM_MIN_VALUE_CENTS = 1_000_000  # ¥10,000

DUMP_WINDOW_SEC = 2 * 3600
DUMP_MIN_CHG_7D = 0.15
DUMP_MIN_VAL_CENTS = 1_500_000     # ¥15,000
DUMP_ALT_MIN_QTY = 10
DUMP_ALT_MIN_VAL_CENTS = 500_000   # ¥5,000

ARB_BUYABLE_SRCS = frozenset({"csfloat"})
ARB_SELL_SRCS = frozenset({"uu", "buff", "c5"})
ARB_MIN_PCT = 0.10
ARB_MIN_NET_CENTS = 1500           # ¥15
ARB_MAX_SKEW_SEC = 60
ARB_MAX_AGE_SEC = 120


def bj_clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=BJ).strftime("%m-%d %H:%M")


def fmt_cny(cents) -> str:
    if cents is None:
        return "—"
    return f"¥{cents / 100:.2f}"


def connect(root: Path) -> sqlite3.Connection:
    db = sqlite3.connect(root / DB_NAME, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(
            k TEXT PRIMARY KEY,
            v TEXT
        );
        CREATE TABLE IF NOT EXISTS sent_log(
            sig_key TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            item_key TEXT NOT NULL,
            metric REAL NOT NULL DEFAULT 0,
            extra REAL NOT NULL DEFAULT 0,
            sent_at REAL NOT NULL,
            status TEXT NOT NULL,
            preview TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_sent_at ON sent_log(sent_at);
    """)
    return db


def _ro_connect(path: Path):
    if not path.is_file():
        return None
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def scan_tradeup_signals(root: Path, now: float) -> list[dict]:
    """扫描真实独立在售单件炼金炉子（>125% ROI、0 假盲扫、UU/BUFF/CSFloat 可直买）。"""
    p = root / "tradeup_live.json"
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_bytes())
    except Exception:
        return []
    built_at = float(data.get("at") or 0)
    if built_at and now - built_at > 900:
        return []
    out = []
    for f in data.get("furnaces") or []:
        if int(f.get("blind_count") or 0) > 0:
            continue
        roi = float(f.get("roi_pct") or 0)
        profit = int(f.get("ev_profit") or 0)
        cost = int(f.get("total_cost") or 0)
        if roi < TRADEUP_MIN_ROI or profit < TRADEUP_MIN_PROFIT_CENTS or cost < TRADEUP_MIN_COST_CENTS:
            continue
        fid = str(f.get("id") or f.get("group_cn") or "")
        if not fid:
            continue
        plats = "/".join(f.get("platforms") or []) or "UU/BUFF/CSFloat"
        mix_lbl = "跨池混炉" if f.get("is_mixed_col") else "纯血/混磨"
        top_out = ""
        outs = f.get("outcomes") or []
        if outs:
            best_o = max(outs, key=lambda x: x.get("net_cents") or 0)
            top_out = f"最高产出 {best_o.get('cn') or best_o.get('name')} ({fmt_cny(best_o.get('net_cents'))})"
        msg = "\n".join(filter(None, [
            f"【重大信号 · 实单炼金 {roi:.1f}%】",
            f"时间 {bj_clock(now)} · {mix_lbl} · {plats}",
            f"配方：{f.get('group_cn') or f.get('label') or fid}",
            f"实单投入 {fmt_cny(cost)} → 扣费期望 {fmt_cny(f.get('ev_cents'))}（净利 +{fmt_cny(profit)} · 胜率 {round(float(f.get('win_prob') or 0)*100, 1)}%）",
            top_out,
            f"打开直买：{SITE_URL}",
        ]))
        out.append(dict(
            sig_key=f"tradeup:{fid}",
            category="tradeup",
            item_key=fid,
            metric=roi,
            extra=float(profit),
            score=roi * 10.0 + profit / 1000.0,
            message=msg,
        ))
    out.sort(key=lambda x: -x["score"])
    return out


def scan_whale_signals(root: Path, now: float) -> list[dict]:
    """扫描大商低位连吸（>=3天）与暴涨重仓实锤砸盘（近 2h）。"""
    db = _ro_connect(root / wr.DB_NAME)
    if db is None:
        return []
    out = []
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(radar_items)")}
        if {"buy_14d", "sell_14d", "buy_days", "buy_avg_price"}.issubset(cols):
            has_pan = "pan_buyers_count" in cols
            pan_sel = ", COALESCE(pan_buyers_count, 0) AS pan_buyers_count, COALESCE(pan_buyers_tags, '') AS pan_buyers_tags" if has_pan else ", 0 AS pan_buyers_count, '' AS pan_buyers_tags"
            for r in db.execute(f"""
                SELECT name, cn, stage, holder_count, total_qty, total_value, curr_price,
                       price_chg_7d, buy_14d, sell_14d, buy_days, sell_days, buy_avg_price{pan_sel}
                FROM radar_items
                WHERE ((stage='低位连吸' AND buy_days >= ? AND buy_14d >= ? AND COALESCE(total_value, 0) >= ?)
                       OR (COALESCE(pan_buyers_count, 0) >= 2 AND buy_14d >= 4 AND (price_chg_7d IS NULL OR price_chg_7d <= 0.15)))
                ORDER BY COALESCE(pan_buyers_count, 0) DESC, buy_days DESC, buy_14d DESC
                LIMIT 20
            """, (ACCUM_MIN_DAYS, ACCUM_MIN_BUY_14D, ACCUM_MIN_VALUE_CENTS)):
                b14 = int(r["buy_14d"] or 0)
                s14 = int(r["sell_14d"] or 0)
                bdays = int(r["buy_days"] or 0)
                pan_cnt = int(r["pan_buyers_count"] or 0)
                pan_tags = r["pan_buyers_tags"] or ""
                if b14 <= s14 * 1.5:
                    continue
                cn = r["cn"] or r["name"]
                curr_p = r["curr_price"]
                avg_p = r["buy_avg_price"]
                cost_line = f"现价 {fmt_cny(curr_p)}"
                if avg_p and curr_p:
                    prof = (curr_p / avg_p - 1.0) * 100.0
                    cost_line = f"大商均价 {fmt_cny(avg_p)} vs 现价 {fmt_cny(curr_p)}（浮盈 {prof:+.1f}%）"
                chg_txt = f"{r['price_chg_7d']*100:+.1f}%" if r["price_chg_7d"] is not None else "低位"
                title = f"【重大信号 · 派系共振建仓 ({pan_tags})】" if pan_cnt >= 2 else f"【重大信号 · 大商低位连吸 {bdays} 天】"
                msg = "\n".join([
                    title,
                    f"时间 {bj_clock(now)} · 7日涨跌 {chg_txt}",
                    f"饰品：{cn}",
                    f"近14日大商连吸 {bdays} 天 +{b14} 件（仅出 {s14} 件）· 监控池 {r['holder_count']} 人持 {r['total_qty']} 件（{fmt_cny(r['total_value'])}）",
                    cost_line,
                    f"查看14日量价图：{SITE_URL}",
                ])
                out.append(dict(
                    sig_key=f"whale_accum:{r['name']}",
                    category="whale_accum",
                    item_key=r["name"],
                    metric=float(bdays + pan_cnt * 2),
                    extra=float(b14),
                    score=pan_cnt * 300.0 + bdays * 100.0 + b14 * 2.0,
                    message=msg,
                ))

        # 2) 🐋 百万巨鲸 24h 单品大额砸盘清仓警告（>=¥100万巨鲸单品砸出 >=¥15,000 且清仓/几乎清仓）
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='whale_t_signals'").fetchone():
            for r in db.execute("""
                SELECT sig_id, kind_label, sid, label, whale_value, name, cn, sell_qty, remain_qty, sell_val, note, last_at
                FROM whale_t_signals
                WHERE kind='dump_exit' AND is_mega=1 AND last_at >= ? AND sell_val >= 1500000
                ORDER BY score DESC LIMIT 5
            """, (now - 24 * 3600,)):
                msg = "\n".join([
                    f"【重大信号 · 🐋 {r['kind_label']}】",
                    f"时间 {bj_clock(now)} · 巨鲸 {r['label']}（仓位 {fmt_cny(r['whale_value'])}）",
                    f"饰品：{r['cn']}",
                    f"动作：{r['note']} · 累计出货 {fmt_cny(r['sell_val'])}",
                    "风险提示：百万巨鲸砸盘勿盲目猜做T接飞刀，待盘口缩量与源头回补再看",
                    f"查看明细：{SITE_URL}",
                ])
                out.append(dict(
                    sig_key=f"mega_dump:{r['sid']}:{r['name']}",
                    category="mega_dump",
                    item_key=r["name"],
                    metric=float(r["sell_val"] or 0),
                    extra=float(r["sell_qty"] or 0),
                    score=float(r["sell_val"] or 0) / 8000.0 + 150.0,
                    message=msg,
                ))
    except sqlite3.Error:
        pass
    finally:
        db.close()
    out.sort(key=lambda x: -x["score"])
    return out


def scan_safe_arb_signals(root: Path, now: float) -> list[dict]:
    """扫描可直买（CSFloat → UU/BUFF/C5）、扣费净余 >10% 且无 T+7 高危接盘风险的套利机会。"""
    db = _ro_connect(root / "multi.sqlite")
    if db is None:
        return []
    out = []
    try:
        risk_ctx = wr.load_dump_risk_context(root, int(now))
        seen_names = set()
        for r in db.execute("""
            SELECT name, cn, buy_source, sell_source, buy_cents, buy_native, sell_ask, sell_vol,
                   net_ask_cents, net_ask_pct, net_bid_cents, net_bid_pct, skew_sec, buy_ts, sell_ts,
                   buy_url, sell_url
            FROM arbitrage
            WHERE buy_source IN ('csfloat')
              AND sell_source IN ('uu', 'buff', 'c5')
              AND net_ask_pct >= ?
              AND net_ask_cents >= ?
              AND skew_sec <= ?
              AND buy_ts >= ?
              AND sell_ts >= ?
            ORDER BY net_ask_pct DESC, net_ask_cents DESC
            LIMIT 40
        """, (ARB_MIN_PCT, ARB_MIN_NET_CENTS, ARB_MAX_SKEW_SEC, now - ARB_MAX_AGE_SEC, now - ARB_MAX_AGE_SEC)):
            nm = r["name"]
            if nm in seen_names:
                continue
            dr = wr.item_dump_risk(risk_ctx, nm, r["sell_ask"], r["sell_vol"])
            if dr and dr.get("level") == "high":
                continue
            seen_names.add(nm)
            sell_lbl = {"uu": "悠悠有品", "buff": "网易BUFF", "c5": "C5GAME"}.get(r["sell_source"], r["sell_source"])
            bid_txt = f" · 求购净余 {fmt_cny(r['net_bid_cents'])} ({r['net_bid_pct']*100:+.1f}%)" if r["net_bid_cents"] is not None else ""
            warn_txt = "风险校验：通过（无高危暴拉砸盘）" if not dr else f"轻度提示：{dr['reasons'][0]}"
            msg = "\n".join([
                f"【重大信号 · 安全套利 +{r['net_ask_pct']*100:.1f}%】",
                f"时间 {bj_clock(now)} · CSFloat → {sell_lbl} · 时差 {int(r['skew_sec'])}s",
                f"饰品：{r['cn'] or nm}",
                f"买价 {fmt_cny(r['buy_cents'])} (${(r['buy_native'] or 0)/100:.2f}) → 卖价 {fmt_cny(r['sell_ask'])}（扣费净余 +{fmt_cny(r['net_ask_cents'])}{bid_txt}）",
                warn_txt,
                f"CSFloat 直购：{r['buy_url'] or SITE_URL}",
            ])
            out.append(dict(
                sig_key=f"safe_arb:{nm}",
                category="safe_arb",
                item_key=nm,
                metric=float(r["net_ask_pct"]),
                extra=float(r["net_ask_cents"]),
                score=float(r["net_ask_pct"]) * 1000.0 + float(r["net_ask_cents"]) / 100.0,
                message=msg,
            ))
    except sqlite3.Error:
        pass
    finally:
        db.close()
    out.sort(key=lambda x: -x["score"])
    return out


def scan_stealth_signals(root: Path, now: float) -> list[dict]:
    """扫描全市场 1.68 万款无名新小号阶梯潜伏缩量吸筹（S级超高纯度才推，防刷屏）。"""
    snap = sr.scan_stealth(root, int(now), limit=40)
    out = []
    for it in snap.get("items") or []:
        if it.get("grade") != "S" or it.get("pattern") != "阶梯潜伏":
            continue
        if it.get("track") not in ("blind", "resonance"):
            continue
        if float(it.get("score") or 0) < 72.0:
            continue
        if float(it.get("drain_pct") or 0) < 0.28 or float(it.get("single_drop_share") or 1.0) > 0.45:
            continue
        pchg = float(it.get("price_chg") or 0)
        if pchg < -0.05 or pchg > 0.12:
            continue
        if float(it.get("bid_ratio") or 0) < 0.90 or int(it.get("swept_cents") or 0) < 800_000:
            continue
        nm = it["name"]
        cn = it.get("cn") or nm
        trk = "双轨共振" if it["track"] == "resonance" else "无名小号盲区"
        cf_txt = f" · CF存 {it['cf_stock_chg']*100:+.0f}%" if it.get("cf_stock_chg") is not None else ""
        msg = "\n".join([
            f"【重大信号 · 全市场潜伏缩量 ({trk})】",
            f"时间 {bj_clock(now)} · 潜伏分 {it['score']} · {it['cat']}",
            f"饰品：{cn}",
            f"UU在售 {it['base_stock']}→{it['curr_stock']} (-{it['drain_pct']*100:.1f}%) · 价 {fmt_cny(it['curr_uu_cents'])} ({pchg*100:+.1f}%) · 求购贴近 {it['bid_ratio']*100:.1f}%{cf_txt}",
            f"阶梯抽干 {it['down_steps']}/{it['total_steps']} 段（最大单跳 {it['single_drop_share']*100:.0f}%）· 估扫 {fmt_cny(it['swept_cents'])}",
            f"查看小时量价图：{it.get('uu_url') or SITE_URL}",
        ])
        out.append(dict(
            sig_key=f"stealth_accum:{nm}",
            category="stealth_accum",
            item_key=nm,
            metric=float(it["score"]),
            extra=float(it["drain_pct"]),
            score=float(it["score"]) * 10.0 + float(it["swept_cents"]) / 100000.0,
            message=msg,
        ))
    out.sort(key=lambda x: -x["score"])
    return out


def collect_all_signals(root: Path, now: float) -> list[dict]:
    sigs = []
    sigs.extend(scan_tradeup_signals(root, now))
    sigs.extend(scan_whale_signals(root, now))
    sigs.extend(scan_safe_arb_signals(root, now))
    sigs.extend(scan_stealth_signals(root, now))
    return sigs


def _should_notify(db: sqlite3.Connection, sig: dict, now: float) -> bool:
    row = db.execute("SELECT metric, extra, sent_at FROM sent_log WHERE sig_key=?", (sig["sig_key"],)).fetchone()
    if not row:
        return True
    age = now - float(row["sent_at"] or 0)
    cd = COOLDOWN_SEC.get(sig["category"], 6 * 3600)
    if age >= cd:
        return True
    # 冷却期内仅在指标出现重大跃升时才破例补发
    if sig["category"] == "tradeup" and sig["metric"] >= float(row["metric"]) + 8.0:
        return True
    if sig["category"] == "whale_accum" and sig["metric"] >= float(row["metric"]) + 2.0 and sig["extra"] >= float(row["extra"]) + 15.0:
        return True
    return False


def _default_deliver(key: str, message: str) -> bool:
    import qq_bot
    import qq_dispatch
    return qq_dispatch.deliver(qq_bot.CONFIG, key, message)


def run_once(root: Path, db: sqlite3.Connection, now: float, deliver_fn=None) -> dict:
    """执行单轮重大信号扫描与推送（首启自动建立静默基线，杜绝存量轰炸）。"""
    if deliver_fn is None:
        deliver_fn = _default_deliver

    sigs = collect_all_signals(root, now)
    init_row = db.execute("SELECT v FROM meta WHERE k='initialized_at'").fetchone()

    if not init_row:
        # 首次上线：把当前存量全部记为基线，不刷屏，仅发 1 条极简切换确认
        with db:
            for s in sigs:
                db.execute("""
                    INSERT OR REPLACE INTO sent_log(sig_key, category, item_key, metric, extra, sent_at, status, preview)
                    VALUES(?,?,?,?,?,?,?,?)
                """, (s["sig_key"], s["category"], s["item_key"], s["metric"], s["extra"], now, "baseline", s["message"][:120]))
            db.execute("INSERT OR REPLACE INTO meta VALUES('initialized_at', ?)", (str(int(now)),))
        counts = defaultdict(int)
        for s in sigs:
            counts[s["category"]] += 1
        welcome = "\n".join([
            "【CS2 重大信号雷达已开启 · 已静音日常刷屏】",
            f"切换时间 {bj_clock(now)}（原 UU 涨跌与普通 5% 价差推送已暂停）",
            "后续仅在新触发以下高价值信号时推送：",
            "1) 实单炼金 >125%（UU/BUFF/CSFloat 可直买）",
            "2) 大商低位连吸 ≥3天 或 暴涨重仓实锤砸盘",
            "3) CSFloat 安全套利 >10%（已过滤 T+7 高危接盘）",
            f"当前存量已静默入基线（炼金 {counts['tradeup']} · 连吸 {counts['whale_accum']} · 砸盘 {counts['whale_dump']} · 安全套利 {counts['safe_arb']}），完整看板：{SITE_URL}",
        ])
        wkey = "major-init-" + hashlib.sha256(f"init-{int(now // 3600)}".encode()).hexdigest()[:16]
        try:
            ok = deliver_fn(wkey, welcome)
        except Exception:
            ok = False
        return dict(mode="baseline", baselined=len(sigs), sent=1 if ok else 0)

    sent_1h = db.execute(
        "SELECT count(*) FROM sent_log WHERE status='sent' AND sent_at >= ?",
        (now - 3600,),
    ).fetchone()[0]
    if sent_1h >= MAX_PER_HOUR:
        return dict(mode="rate_limited", scanned=len(sigs), sent=0)

    sent_cnt = 0
    for s in sigs:
        if sent_1h + sent_cnt >= MAX_PER_HOUR:
            break
        if not _should_notify(db, s, now):
            continue
        bucket = int(now // 300)
        digest = hashlib.sha256(f"{s['sig_key']}|{bucket}".encode()).hexdigest()[:24]
        key = f"major-{digest}"
        try:
            ok = deliver_fn(key, s["message"])
        except Exception as exc:
            print("重大信号推送异常", s["sig_key"], type(exc).__name__, flush=True)
            continue
        status = "sent" if ok else "skipped"
        with db:
            db.execute("""
                INSERT OR REPLACE INTO sent_log(sig_key, category, item_key, metric, extra, sent_at, status, preview)
                VALUES(?,?,?,?,?,?,?,?)
            """, (s["sig_key"], s["category"], s["item_key"], s["metric"], s["extra"], now, status, s["message"][:160]))
        if ok:
            sent_cnt += 1
            print(f"[major-qq] 已推送 {s['sig_key']} ({s['category']})", flush=True)
            if sent_1h + sent_cnt < MAX_PER_HOUR:
                time.sleep(MIN_GAP_SEC)
    return dict(mode="poll", scanned=len(sigs), sent=sent_cnt)


def serve():
    os.umask(0o077)
    db = connect(ROOT)
    print(f"[major-qq] 重大信号推送引擎已启动，每 {POLL_INTERVAL_SEC}s 扫描，每小时上限 {MAX_PER_HOUR} 条", flush=True)
    while True:
        try:
            res = run_once(ROOT, db, time.time())
            if res.get("sent") or res.get("mode") == "baseline":
                print("[major-qq]", json.dumps(res, ensure_ascii=False), flush=True)
        except Exception as exc:
            print("[major-qq] 轮询异常", type(exc).__name__, exc, flush=True)
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        db = connect(ROOT)
        try:
            print(json.dumps(run_once(ROOT, db, time.time()), ensure_ascii=False))
        finally:
            db.close()
    else:
        serve()

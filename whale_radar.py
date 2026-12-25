"""CS2 大商公开库存监控、倒排持仓雷达与基础活跃评分引擎。

功能范围：
1. 独立 WAL 数据库 whales.sqlite，只读复用 行情.sqlite 与 multi.sqlite 实时行情；
2. 通过公开 Steam 库存轮询、好友图谱扩散、CSFloat 挂单种子、FirePulse 热门大户与 SteamDT 日线构建大商监控池；
3. 提供「以品找人」倒排查询、14 天筹码流向与基础胜率估算、基础大户活跃分层及大额进出预警。
"""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

import shield
import firepulse_sync as fp_sync
import steamdt_sync as sdt_sync

ROOT = Path(__file__).resolve().parent
DB_NAME = "whales.sqlite"
SEEDS_FILE = "whale_seeds.jsonl"
DEFAULT_PROXY = shield.steam_proxy(ROOT)

MAX_WHALES = 20000
TIER_CAPS = {"S": 1500, "A": 6000, "B": 12500}
MEGA_WHALE_VALUE = 100_000_000
TIER_INTERVALS = {
    "S": 45 * 60,
    "A": 3 * 3600,
    "B": 10 * 3600,
    "sleep": 7 * 86400,
}
AUTO_ENROLL_VALUE = 5_000_000
RADAR_MIN_WHALE_VALUE = 5_000_000
SHADOW_ENROLL_VALUE = 2_000_000
SURGE_CHG_MIN = 0.12
DISCOVER_MIN_VALUE = 1_000_000
DISCOVER_MIN_SINGLE = 15
SEED_MIN_TRADES = 150
SEED_MIN_USD = 120.0
PACE_SEC = int(shield.STEAM_PACE_SEC)
EVENT_KEEP_SEC = 14 * 86400
CF_KEEP_SEC = 72 * 3600
GRAPH_REEXPAND_SEC = 7 * 86400

_AGENT_SET_CACHE = None

JUNK_EN_PREFIXES = (
    "5 Year Veteran Coin", "10 Year Veteran Coin", "Global Offensive Badge",
    "Loyalty Badge", "Service Medal", "Storage Unit", "Sealed Graffiti |",
    "Charm Detachment Pack", "StatTrak™ Swap Tool", "Name Tag",
)
JUNK_CN_KEYWORDS = (
    "老兵硬币", "服役勋章", "忠实徽章", "全球攻势徽章", "存储组件", "涂鸦",
    "挂件拆卸器", "名称标签", "武器箱钥匙", "通行证", "硬币", "奖牌",
)


def is_junk_non_market_item(en_name: str, cn_name: str = "") -> bool:
    en = (en_name or "").strip()
    cn = (cn_name or "").strip()
    if not en and not cn:
        return True
    if any(en.startswith(p) for p in JUNK_EN_PREFIXES):
        return True
    if "Service Medal" in en or "Veteran Coin" in en or "Pick'Em" in en or "Coin" in en and "Souvenir" not in en:
        return True
    if any(k in cn for k in JUNK_CN_KEYWORDS):
        return True
    return False


def connect(root: Path) -> sqlite3.Connection:
    db = sqlite3.connect(root / DB_NAME, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA journal_size_limit=16777216")
    db.execute("PRAGMA busy_timeout=5000")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS cooldown(until INTEGER);
        CREATE TABLE IF NOT EXISTS whales(
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'A',
            pinned INTEGER DEFAULT 0,
            auto_added INTEGER DEFAULT 0,
            added_at INTEGER DEFAULT 0,
            next_due INTEGER NOT NULL DEFAULT 0,
            last_ok INTEGER,
            last_try INTEGER,
            fail_count INTEGER DEFAULT 0,
            status TEXT DEFAULT '待首次扫描',
            total_items INTEGER,
            priced_items INTEGER,
            total_value INTEGER,
            main_cat TEXT,
            items_json TEXT,
            origin TEXT DEFAULT 'manual',
            role_tag TEXT DEFAULT '常规观察',
            operator_score REAL DEFAULT 0,
            turnover_score REAL DEFAULT 0,
            prophet_score REAL DEFAULT 0,
            shadow_score REAL DEFAULT 0,
            moves_7d INTEGER DEFAULT 0,
            surge_hits INTEGER DEFAULT 0,
            profile_json TEXT,
            dirty_at INTEGER DEFAULT 0,
            pan_tags TEXT DEFAULT '',
            pan_note TEXT DEFAULT '',
            alpha_score REAL DEFAULT 0,
            alpha_tier TEXT DEFAULT 'unproven',
            alpha_win_rate REAL DEFAULT 0,
            alpha_lead_hrs REAL DEFAULT 0,
            alpha_campaigns INTEGER DEFAULT 0,
            alpha_wins INTEGER DEFAULT 0,
            alpha_avg_gain REAL DEFAULT 0,
            alpha_json TEXT
        );
        CREATE TABLE IF NOT EXISTS item_holders(
            name TEXT NOT NULL,
            steam_id TEXT NOT NULL,
            cn TEXT,
            cat TEXT,
            qty INTEGER NOT NULL,
            tradable_qty INTEGER DEFAULT 0,
            value_cents INTEGER,
            share_pct REAL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(name, steam_id)
        );
        CREATE INDEX IF NOT EXISTS idx_ih_sid ON item_holders(steam_id);
        CREATE INDEX IF NOT EXISTS idx_ih_name ON item_holders(name, qty DESC);

        CREATE TABLE IF NOT EXISTS whale_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            steam_id TEXT NOT NULL,
            at INTEGER NOT NULL,
            name TEXT NOT NULL,
            cn TEXT,
            cat TEXT,
            delta INTEGER NOT NULL,
            est_value INTEGER,
            action TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_we_at ON whale_events(at DESC);
        CREATE INDEX IF NOT EXISTS idx_we_name ON whale_events(name, at DESC);
        CREATE INDEX IF NOT EXISTS idx_we_sid ON whale_events(steam_id, at DESC);

        CREATE TABLE IF NOT EXISTS radar_items(
            name TEXT PRIMARY KEY,
            cn TEXT,
            cat TEXT,
            holder_count INTEGER NOT NULL,
            total_qty INTEGER NOT NULL,
            total_value INTEGER,
            buyers_24h INTEGER DEFAULT 0,
            net_qty_24h INTEGER DEFAULT 0,
            buyers_7d INTEGER DEFAULT 0,
            net_qty_7d INTEGER DEFAULT 0,
            sellers_7d INTEGER DEFAULT 0,
            net_val_7d INTEGER DEFAULT 0,
            curr_price INTEGER,
            price_chg_7d REAL,
            uu_stock INTEGER,
            stage TEXT,
            radar_score REAL DEFAULT 0,
            updated_at INTEGER NOT NULL,
            tradable_qty INTEGER DEFAULT 0,
            buy_14d INTEGER DEFAULT 0,
            sell_14d INTEGER DEFAULT 0,
            buy_days INTEGER DEFAULT 0,
            sell_days INTEGER DEFAULT 0,
            buy_avg_price INTEGER,
            follow_score REAL DEFAULT 0,
            win_prob INTEGER DEFAULT 0,
            follow_grade TEXT DEFAULT 'B',
            follow_tier TEXT DEFAULT '筹码博弈',
            follow_reasons TEXT DEFAULT '[]',
            pan_buyers_count INTEGER DEFAULT 0,
            pan_buyers_tags TEXT DEFAULT '',
            originator_buyers INTEGER DEFAULT 0,
            originator_names TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS candidates(
            id TEXT PRIMARY KEY,
            label TEXT,
            source TEXT NOT NULL,
            trades INTEGER DEFAULT 0,
            max_usd REAL DEFAULT 0,
            seen_count INTEGER DEFAULT 1,
            sample_item TEXT,
            first_seen INTEGER DEFAULT 0,
            last_seen INTEGER DEFAULT 0,
            probe_at INTEGER,
            probe_status TEXT,
            est_count INTEGER,
            est_value INTEGER,
            max_single_qty INTEGER,
            score REAL DEFAULT 0,
            state TEXT DEFAULT 'new'
        );
        CREATE TABLE IF NOT EXISTS cf_listings(
            lid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            sid TEXT NOT NULL,
            trades INTEGER DEFAULT 0,
            usd REAL NOT NULL,
            first_at INTEGER NOT NULL,
            last_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cf_radar(
            name TEXT PRIMARY KEY,
            cn TEXT,
            cat TEXT,
            seller_count INTEGER NOT NULL,
            listing_count INTEGER NOT NULL,
            min_usd REAL NOT NULL,
            avg_usd REAL NOT NULL,
            max_trades INTEGER DEFAULT 0,
            curr_price INTEGER,
            min_cny INTEGER,
            disc_pct REAL,
            stage TEXT,
            score REAL DEFAULT 0,
            latest_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS graph_crawled(
            sid TEXT PRIMARY KEY,
            crawled_at INTEGER NOT NULL,
            friends_found INTEGER DEFAULT 0,
            nick TEXT,
            loc TEXT
        );
        CREATE TABLE IF NOT EXISTS whale_clusters(
            cluster_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            member_count INTEGER NOT NULL,
            blind_count INTEGER DEFAULT 0,
            friend_edges INTEGER DEFAULT 0,
            total_value INTEGER DEFAULT 0,
            avg_sim REAL DEFAULT 0,
            core_items_json TEXT DEFAULT '[]',
            next_targets_json TEXT DEFAULT '[]',
            members_json TEXT DEFAULT '[]',
            score REAL DEFAULT 0,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whale_t_signals(
            sig_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            kind_label TEXT NOT NULL,
            sid TEXT NOT NULL,
            label TEXT NOT NULL,
            whale_value INTEGER DEFAULT 0,
            is_mega INTEGER DEFAULT 0,
            pan_tags TEXT DEFAULT '',
            alpha_tier TEXT DEFAULT 'unproven',
            name TEXT NOT NULL,
            cn TEXT NOT NULL,
            sell_qty INTEGER DEFAULT 0,
            buy_qty INTEGER DEFAULT 0,
            remain_qty INTEGER DEFAULT 0,
            sell_val INTEGER DEFAULT 0,
            buy_val INTEGER DEFAULT 0,
            curr_price INTEGER,
            chg_7d REAL,
            pool_net_14d INTEGER DEFAULT 0,
            note TEXT DEFAULT '',
            last_at INTEGER NOT NULL,
            score REAL DEFAULT 0,
            updated_at INTEGER NOT NULL
        );
    """)
    return db


def ro_connect(path: Path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return closing(db)


def is_profile_private(privacy_state: str) -> bool:
    ps = (privacy_state or "").strip().lower()
    return bool(ps) and ps != "public"


def record_seed_line(root: Path, rows):
    if not rows:
        return
    try:
        p = root / SEEDS_FILE
        with p.open("a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def parse_bulk_targets(raw: str):
    valid, invalid = [], []
    seen = set()
    for tok in re.split(r"[\s,;，；]+", (raw or "").strip()):
        if not tok:
            continue
        try:
            sid = shield.resolve(tok)
            if sid not in seen:
                seen.add(sid)
                valid.append(sid)
        except ValueError:
            invalid.append(tok)
    return valid, invalid


def enroll_whale(db: sqlite3.Connection, sid: str, label: str = "", tier: str = "A",
                 pinned: int = 0, auto_added: int = 0, now: int = 0, origin: str = "manual"):
    sid = shield.resolve(sid)
    now = now or int(time.time())
    t = tier if tier in TIER_INTERVALS else "A"
    lbl = (label or "").strip()[:24] or f"大商 · {sid[-4:]}"
    with db:
        cur = db.execute("SELECT id FROM whales WHERE id=?", (sid,)).fetchone()
        if cur:
            db.execute(
                "UPDATE whales SET label=CASE WHEN ?!='' THEN ? ELSE label END, tier=?, pinned=max(pinned,?) WHERE id=?",
                (label.strip() if label else "", lbl, t, int(bool(pinned)), sid),
            )
        else:
            db.execute("""
                INSERT INTO whales(id, label, tier, pinned, auto_added, added_at, next_due, origin)
                VALUES(?,?,?,?,?,?,?,?)
            """, (sid, lbl, t, int(bool(pinned)), int(bool(auto_added)), now, now, origin))
        db.execute("UPDATE candidates SET state='enrolled' WHERE id=?", (sid,))
    return sid


def remove_or_ignore(db: sqlite3.Connection, sid: str):
    sid = shield.resolve(sid)
    with db:
        db.execute("DELETE FROM whales WHERE id=?", (sid,))
        db.execute("DELETE FROM item_holders WHERE steam_id=?", (sid,))
        db.execute("UPDATE candidates SET state='ignored' WHERE id=?", (sid,))


def load_market_prices(root: Path, now: int):
    """只读聚合 multi.sqlite 与 行情.sqlite 报价与 7 日涨跌幅。"""
    prices = {}
    chg7d = {}
    mp = root / "multi.sqlite"
    if mp.is_file():
        try:
            with ro_connect(mp) as mdb:
                for nm, ask, vol in mdb.execute("""
                    SELECT name, ask_cents, volume FROM quotes
                    WHERE source IN ('uu','buff','c5') AND ask_cents > 0 AND observed >= ?
                    ORDER BY CASE source WHEN 'uu' THEN 0 WHEN 'buff' THEN 1 ELSE 2 END
                """, (now - 86400,)):
                    if nm not in prices:
                        prices[nm] = (int(ask), int(vol) if vol is not None else None)
        except sqlite3.Error:
            pass
    hp = root / "行情.sqlite"
    if hp.is_file():
        try:
            with ro_connect(hp) as hdb:
                latest = hdb.execute("SELECT batch, collected FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
                if latest:
                    b_now, t_now = int(latest[0]), int(latest[1])
                    old = hdb.execute("SELECT batch FROM batches WHERE collected <= ? ORDER BY batch DESC LIMIT 1", (t_now - 7 * 86400,)).fetchone()
                    now_map = {}
                    for nm, uu, stk in hdb.execute("SELECT i.name, q.uu, q.stock FROM quotes q JOIN items i ON i.id=q.item WHERE q.batch=? AND q.uu>0", (b_now,)):
                        now_map[nm] = float(uu)
                        if nm not in prices:
                            prices[nm] = (int(round(float(uu) * 100)), int(stk) if stk is not None else None)
                    if old:
                        for nm, uu_old in hdb.execute("SELECT i.name, q.uu FROM quotes q JOIN items i ON i.id=q.item WHERE q.batch=? AND q.uu>0", (int(old[0]),)):
                            if nm in now_map and float(uu_old) > 0:
                                chg7d[nm] = round(now_map[nm] / float(uu_old) - 1.0, 5)
        except sqlite3.Error:
            pass
    return prices, chg7d


def assess_dump_risk(sell_ask_cents, sell_vol, chg_7d, price_7d_cents,
                     whale_holders=0, whale_tradable=0, surge_sell_qty=0, surge_sell_val=0):
    """套利风控评估：结合近 7 日涨幅与大商可出货件数输出低/中/高风险提示。"""
    reasons = []
    level = "low"
    if chg_7d is not None and chg_7d >= 0.25:
        level = "high"
        reasons.append(f"近7日涨幅 +{chg_7d*100:.1f}%")
    elif chg_7d is not None and chg_7d >= 0.14:
        level = "warn"
        reasons.append(f"近7日上涨 +{chg_7d*100:.1f}%")
    if whale_tradable >= 20 and sell_vol and (whale_tradable / max(1, sell_vol)) >= 0.15:
        if level == "warn":
            level = "high"
        elif level == "low":
            level = "warn"
        reasons.append(f"监控池可出 {whale_tradable} 件")
    if surge_sell_qty >= 5:
        level = "high"
        reasons.append(f"近期大额出货 {surge_sell_qty} 件")
    if level == "low":
        return None
    return dict(
        level=level,
        label="高危·勿接盘" if level == "high" else "警惕回调",
        chg7d=chg_7d,
        price7dCents=price_7d_cents,
        whaleHolders=whale_holders,
        whaleTradable=whale_tradable,
        reasons=reasons,
    )


def load_dump_risk_context(root: Path, now: int):
    prices, chg7d = load_market_prices(root, now)
    holders = {}
    dumps = {}
    wp = root / DB_NAME
    if wp.is_file():
        try:
            with ro_connect(wp) as db:
                for nm, hc, tq in db.execute("SELECT name, holder_count, COALESCE(tradable_qty, total_qty) FROM radar_items"):
                    holders[nm] = (int(hc or 0), int(tq or 0))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='whale_t_signals'").fetchone():
                    for nm, sq, sv in db.execute("SELECT name, sum(sell_qty), sum(sell_val) FROM whale_t_signals WHERE kind='dump_exit' AND last_at>=? GROUP BY name", (now - 72 * 3600,)):
                        dumps[nm] = (int(sq or 0), int(sv or 0))
        except sqlite3.Error:
            pass
    return dict(prices=prices, chg7d=chg7d, holders=holders, dumps=dumps)


def item_dump_risk(ctx, name: str, sell_ask_cents, sell_vol):
    c7 = (ctx.get("chg7d") or {}).get(name)
    p7 = int(round(sell_ask_cents / (1.0 + c7))) if (sell_ask_cents and c7 is not None and (1.0 + c7) > 0.2) else None
    hc, tq = (ctx.get("holders") or {}).get(name, (0, 0))
    sq, sv = (ctx.get("dumps") or {}).get(name, (0, 0))
    return assess_dump_risk(sell_ask_cents, sell_vol, c7, p7, whale_holders=hc, whale_tradable=tq, surge_sell_qty=sq, surge_sell_val=sv)


def save_whale_inventory(db: sqlite3.Connection, root: Path, sid: str, items: list, now: int):
    """落盘单个大商库存快照，自动计算与上次快照的件数差并写入 whale_events 与 item_holders。"""
    prices, _ = load_market_prices(root, now)
    prev_row = db.execute("SELECT items_json, tier FROM whales WHERE id=?", (sid,)).fetchone()
    prev_counts = Counter()
    has_prev = False
    if prev_row and prev_row["items_json"]:
        has_prev = True
        try:
            for it in json.loads(prev_row["items_json"]):
                prev_counts[it["name"]] += int(it.get("qty") or 1)
        except Exception:
            pass

    grouped = {}
    cat_vals = Counter()
    total_items = 0
    priced_items = 0
    total_val = 0
    clean_items = []
    for it in items:
        nm = it.get("name") or ""
        cn = it.get("cn") or nm
        if is_junk_non_market_item(nm, cn):
            continue
        q = max(1, int(it.get("qty") or 1))
        cat = it.get("cat") or shield.classify(nm, cn, None)
        tr = it.get("tradable") is not False
        pi = prices.get(nm)
        p_c = pi[0] if (pi and pi[0]) else it.get("price")
        total_items += q
        if p_c:
            priced_items += q
            total_val += p_c * q
            cat_vals[cat] += p_c * q
        g = grouped.setdefault(nm, [cn, cat, 0, 0, 0])
        g[2] += q
        if tr:
            g[3] += q
        if p_c:
            g[4] += p_c * q
        clean_items.append(dict(assetid=it.get("assetid", ""), name=nm, cn=cn, cat=cat, qty=q, tradable=tr, price=p_c))

    main_cat = cat_vals.most_common(1)[0][0] if cat_vals else "其他"
    ev_rows = []
    if has_prev:
        all_names = set(prev_counts.keys()) | set(grouped.keys())
        for nm in all_names:
            old_q = prev_counts.get(nm, 0)
            cur_g = grouped.get(nm)
            new_q = cur_g[2] if cur_g else 0
            delta = new_q - old_q
            if delta == 0:
                continue
            cn = cur_g[0] if cur_g else nm
            cat = cur_g[1] if cur_g else shield.classify(nm, cn, None)
            pi = prices.get(nm)
            est_v = (pi[0] * abs(delta)) if (pi and pi[0]) else None
            ev_rows.append((sid, now, nm, cn, cat, delta, est_v, "buy" if delta > 0 else "sell"))

    tier = prev_row["tier"] if prev_row else "A"
    next_due = now + TIER_INTERVALS.get(tier, 3 * 3600)
    with db:
        db.execute("DELETE FROM item_holders WHERE steam_id=?", (sid,))
        if grouped:
            db.executemany(
                "INSERT INTO item_holders(name, steam_id, cn, cat, qty, tradable_qty, value_cents, share_pct, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                [(nm, sid, g[0], g[1], g[2], g[3], g[4] or None, round(g[4] / total_val, 5) if (g[4] and total_val) else None, now)
                 for nm, g in grouped.items()],
            )
        if ev_rows:
            db.executemany(
                "INSERT INTO whale_events(steam_id, at, name, cn, cat, delta, est_value, action) VALUES(?,?,?,?,?,?,?,?)",
                ev_rows,
            )
        db.execute("""
            UPDATE whales SET last_ok=?, last_try=?, next_due=?, fail_count=0, status='正常', dirty_at=0,
                   total_items=?, priced_items=?, total_value=?, main_cat=?, items_json=?
            WHERE id=?
        """, (now, now, next_due, total_items, priced_items, total_val or None, main_cat,
              json.dumps(clean_items, ensure_ascii=False, separators=(",", ":")), sid))
    return total_items, total_val, len(ev_rows)


def judge_stage(holder_count, total_qty, buyers_7d, sellers_7d, net_qty_7d, chg_7d,
                buy_days=0, sell_days=0, buy_14d=0, sell_14d=0) -> str:
    if (sellers_7d >= 2 and net_qty_7d < 0) or (sell_14d > buy_14d and sell_14d >= 6):
        return "警惕派发出货"
    if chg_7d is not None and chg_7d >= 0.30 and (buyers_7d > 0 or net_qty_7d > 0):
        return "警惕解盾派发"
    if buy_days >= 2 and buy_14d > sell_14d and (chg_7d is None or chg_7d <= 0.12):
        return "低位连吸"
    if (buyers_7d >= 2 or buy_14d >= 4) and net_qty_7d > 0:
        return "拉升共振" if (chg_7d is not None and chg_7d >= 0.12) else "低位吸筹"
    return "持仓观察"


def compute_follow_signal(
    *,
    holder_count: int,
    total_qty: int,
    total_value=None,
    curr_price=None,
    buy_avg_price=None,
    chg_7d=None,
    uu_stock=None,
    buy_14d: int = 0,
    sell_14d: int = 0,
    buy_days: int = 0,
    sell_days: int = 0,
    buyers_7d: int = 0,
    sellers_7d: int = 0,
    net_qty_7d: int = 0,
    smart_buyers: int = 0,
    in_cluster_next: bool = False,
    surge_sell_72h: int = 0,
    pan_buyers: int = 0,
    pan_tags_summary: str = "",
    originator_buyers: int = 0,
    originator_names: str = "",
    only_follower_buyers: bool = False,
) -> dict:
    """基础跟庄活跃度评分（0~95 分 → 胜率参考与 S/A/B/D 分级）。"""
    reasons = []
    net_14d = buy_14d - sell_14d
    score = 35.0
    if net_14d > 0:
        score += min(30.0, net_14d * 1.2 + buy_days * 4.0)
        reasons.append(f"✓ 近14日净吸筹 +{net_14d} 件 ({buy_days}天)")
    elif net_14d < 0:
        score -= min(30.0, abs(net_14d) * 1.2)
        reasons.append(f"✗ 近14日净出货 {net_14d} 件")
    if holder_count >= 3:
        score += min(12.0, holder_count * 1.5)
    if originator_buyers > 0:
        score += min(10.0, originator_buyers * 5.0)
        reasons.append(f"✓ 活跃主力参与: {originator_names or str(originator_buyers) + '位'}")
    if chg_7d is not None:
        if chg_7d <= 0.10:
            score += 10.0
            reasons.append(f"✓ 近期低位区间 ({chg_7d*100:+.1f}%)")
        elif chg_7d >= 0.25:
            score -= 18.0
            reasons.append(f"⚠ 近7日已拉升 {chg_7d*100:+.1f}%")

    dump_veto = (sell_14d > buy_14d and sell_14d >= 6) or (chg_7d is not None and chg_7d >= 0.30)
    if dump_veto:
        score = min(score, 34.0)
    score = round(max(10.0, min(90.0, score)), 1)
    win_prob = max(20, min(80, int(round(18.0 + score * 0.65))))
    if score >= 68.0 and not dump_veto and net_14d > 0:
        grade, tier = "S", "高胜率蹭盘"
    elif score >= 52.0 and not dump_veto and buy_14d > 0:
        grade, tier = "A", "建仓观察"
    elif dump_veto or score < 36.0:
        grade, tier = "D", "回避砸盘"
    else:
        grade, tier = "B", "筹码博弈"
    return dict(score=score, win_prob=win_prob, grade=grade, tier=tier, reasons=reasons[:4])


def evaluate_whale_profiles(db: sqlite3.Connection, root: Path, now: int, prices=None, chg7d=None) -> int:
    """根据近期换手与持仓估值更新大商基础角色标签。"""
    moves = Counter()
    for sid, d in db.execute("SELECT steam_id, delta FROM whale_events WHERE at >= ?", (now - 7 * 86400,)):
        moves[sid] += abs(int(d or 0))
    updates = []
    for w in db.execute("SELECT id, total_value FROM whales"):
        sid = w["id"]
        mv = moves.get(sid, 0)
        tv = int(w["total_value"] or 0)
        op_sc = round(min(100.0, mv * 2.5 + min(40.0, tv / 2_000_000.0)), 1)
        role = "活跃操盘号" if mv >= 6 else ("重仓持仓号" if tv >= 50_000_000 else "常规观察")
        updates.append((role, op_sc, min(30.0, mv * 2.0), mv, sid))
    with db:
        db.executemany("UPDATE whales SET role_tag=?, operator_score=?, turnover_score=?, moves_7d=? WHERE id=?", updates)
    return len(updates)


def evaluate_originator_alpha(db: sqlite3.Connection, root: Path, now: int, prices=None, chg7d=None) -> int:
    """基础版大商活跃表现评分：按近 14 日买入活跃度、持仓规模与当前 7 日涨跌粗评四档。"""
    if prices is None or chg7d is None:
        prices, chg7d = load_market_prices(root, now)
    buys_by_sid = defaultdict(list)
    for sid, nm, cn, at, delta in db.execute(
        "SELECT steam_id, name, COALESCE(cn, name), at, delta FROM whale_events WHERE at >= ? AND delta > 0",
        (now - 14 * 86400,),
    ):
        buys_by_sid[sid].append((nm, cn, int(at), int(delta)))

    updates = []
    for w in db.execute("SELECT id, COALESCE(total_value, 0) AS tv FROM whales"):
        sid = w["id"]
        tv = int(w["tv"] or 0)
        rows = buys_by_sid.get(sid, [])
        by_nm = {}
        for nm, cn, at, dq in rows:
            cur = by_nm.get(nm)
            if not cur:
                by_nm[nm] = [cn, at, dq]
            else:
                cur[1] = min(cur[1], at)
                cur[2] += dq
        hist = []
        wins = 0
        for nm, (cn, eat, qty) in by_nm.items():
            c7 = chg7d.get(nm) or 0.0
            pi = prices.get(nm)
            cp = pi[0] if pi else None
            ep = int(round(cp / (1.0 + c7))) if (cp and (1.0 + c7) > 0.2) else cp
            is_win = c7 >= 0.10
            if is_win:
                wins += 1
            hist.append(dict(name=nm, cn=cn, qty=qty, entry_at=eat, entry_price=ep, peak_price=cp, curr_price=cp, gain=round(c7, 4), lead_hrs=0.0, peer_count=1, is_win=is_win))
        n = len(hist)
        wr_val = round(wins / n, 4) if n else 0.0
        avg_g = round(sum(x["gain"] for x in hist) / n, 4) if n else 0.0
        sc = round(min(95.0, wr_val * 55.0 + min(25.0, n * 4.0) + min(15.0, tv / 10_000_000.0)), 1) if n else 0.0
        if n >= 3 and sc >= 68.0 and tv >= 15_000_000:
            tier = "originator"
        elif n >= 2 and sc >= 52.0:
            tier = "early_alpha"
        elif n >= 2 and wr_val < 0.35:
            tier = "follower"
        else:
            tier = "unproven"
        blob = json.dumps(dict(tier=tier, score=sc, win_rate=wr_val, lead_hrs=0.0, avg_gain=avg_g, campaigns=n, wins=wins, history=hist[:12], fresh_buys=[]), ensure_ascii=False, separators=(",", ":"))
        updates.append((sc, tier, wr_val, 0.0, n, wins, avg_g, blob, sid))
    with db:
        db.executemany("""
            UPDATE whales SET alpha_score=?, alpha_tier=?, alpha_win_rate=?, alpha_lead_hrs=?,
                   alpha_campaigns=?, alpha_wins=?, alpha_avg_gain=?, alpha_json=?
            WHERE id=?
        """, updates)
    return len(updates)


def compute_whale_t_signals(db: sqlite3.Connection, root: Path, now: int, prices=None, chg7d=None) -> int:
    """基础版大户大额出货 / 双向换手监测。"""
    if prices is None or chg7d is None:
        prices, chg7d = load_market_prices(root, now)
    whales_map = {r["id"]: (r["label"], int(r["total_value"] or 0), r["pan_tags"] or "", r["alpha_tier"] or "unproven")
                  for r in db.execute("SELECT id, label, total_value, pan_tags, alpha_tier FROM whales")}
    remain_map = {(r[0], r[1]): int(r[2] or 0) for r in db.execute("SELECT steam_id, name, qty FROM item_holders")}
    agg = {}
    for sid, nm, cn, at, d, v in db.execute("SELECT steam_id, name, COALESCE(cn,name), at, delta, COALESCE(est_value,0) FROM whale_events WHERE at >= ?", (now - 14 * 86400,)):
        if sid not in whales_map or is_junk_non_market_item(nm, cn):
            continue
        st = agg.setdefault((sid, nm), [cn, 0, 0, 0, 0, 0])
        q = abs(int(d or 0))
        if d < 0:
            st[1] += q
            st[2] += int(v or 0)
        else:
            st[3] += q
            st[4] += int(v or 0)
        st[5] = max(st[5], int(at))
    rows = []
    for (sid, nm), (cn, sq, sv, bq, bv, lat) in agg.items():
        lbl, wv, pt, atier = whales_map[sid]
        is_mega = 1 if wv >= MEGA_WHALE_VALUE else 0
        rem = remain_map.get((sid, nm), 0)
        pi = prices.get(nm)
        cp = pi[0] if pi else None
        c7 = chg7d.get(nm)
        if sq >= 5 and bq >= 5:
            rows.append((f"swing_t:{sid}:{nm}", "swing_t", "双向高频换手", sid, lbl, wv, is_mega, pt, atier, nm, cn, sq, bq, rem, sv, bv, cp, c7, bq - sq, f"14日卖出 {sq} 件 / 买入 {bq} 件 · 现持 {rem} 件", lat, float(sq + bq) + (50.0 if is_mega else 0.0), now))
        elif sq >= 10:
            rows.append((f"dump_exit:{sid}:{nm}", "dump_exit", "巨鲸砸盘清仓" if (is_mega and rem == 0) else "大额集中出货", sid, lbl, wv, is_mega, pt, atier, nm, cn, sq, bq, rem, sv, bv, cp, c7, bq - sq, f"14日累计出货 {sq} 件 · 现持 {rem} 件", lat, float(sq) * 2.0 + (60.0 if is_mega else 0.0), now))
    rows.sort(key=lambda x: (-x[21], -x[20]))
    with db:
        db.execute("DELETE FROM whale_t_signals")
        if rows:
            db.executemany("INSERT INTO whale_t_signals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows[:100])
    return min(len(rows), 100)


def rebuild_radar(db: sqlite3.Connection, root: Path, now: int) -> int:
    prices, chg7d = load_market_prices(root, now)
    evaluate_whale_profiles(db, root, now, prices=prices, chg7d=chg7d)
    evaluate_originator_alpha(db, root, now, prices=prices, chg7d=chg7d)

    ev24 = defaultdict(lambda: [set(), 0])
    ev7d = defaultdict(lambda: [set(), set(), 0, 0])
    ev14 = defaultdict(lambda: [0, 0, set(), set(), 0, 0, {}])
    alpha_map = {r["id"]: (r["alpha_tier"], r["label"], float(r["alpha_score"] or 0))
                 for r in db.execute("SELECT id, label, alpha_tier, alpha_score FROM whales")}

    for nm, sid, at, delta, est_v in db.execute("SELECT name, steam_id, at, delta, COALESCE(est_value,0) FROM whale_events WHERE at >= ?", (now - 14 * 86400,)):
        dk = int((at + 28800) // 86400)
        q = abs(int(delta or 0))
        d14 = ev14[nm]
        if delta > 0:
            d14[0] += q
            d14[2].add(dk)
            if est_v > 0:
                d14[4] += int(est_v)
                d14[5] += q
            ai = alpha_map.get(sid)
            if ai and ai[0] in ("originator", "early_alpha"):
                d14[6][sid] = (ai[1], ai[2])
        elif delta < 0:
            d14[1] += q
            d14[3].add(dk)
        if at >= now - 7 * 86400:
            d7 = ev7d[nm]
            if delta > 0:
                d7[0].add(sid)
                d7[3] += int(est_v or 0)
            else:
                d7[1].add(sid)
                d7[3] -= int(est_v or 0)
            d7[2] += int(delta or 0)
            if at >= now - 86400:
                d24 = ev24[nm]
                if delta > 0:
                    d24[0].add(sid)
                d24[1] += int(delta or 0)

    rows = []
    for r in db.execute("""
        SELECT name, max(cn) AS cn, max(cat) AS cat, count(*) AS holder_count,
               sum(qty) AS total_qty, sum(COALESCE(tradable_qty, qty)) AS tradable_qty,
               sum(COALESCE(value_cents, 0)) AS sum_val
        FROM item_holders GROUP BY name
    """):
        nm = r["name"]
        if is_junk_non_market_item(nm, r["cn"] or nm):
            continue
        pi = prices.get(nm)
        cp = pi[0] if pi else None
        stk = pi[1] if pi else None
        tval = cp * r["total_qty"] if cp else (r["sum_val"] or None)
        c7 = chg7d.get(nm)
        b24, nq24 = (len(ev24[nm][0]), ev24[nm][1]) if nm in ev24 else (0, 0)
        b7, s7, nq7, nv7 = (len(ev7d[nm][0]), len(ev7d[nm][1]), ev7d[nm][2], ev7d[nm][3]) if nm in ev7d else (0, 0, 0, 0)
        if nm in ev14:
            b14, s14, bd, sd, bv14, bpq14, omap = ev14[nm][0], ev14[nm][1], len(ev14[nm][2]), len(ev14[nm][3]), ev14[nm][4], ev14[nm][5], ev14[nm][6]
            bavg = int(round(bv14 / bpq14)) if bpq14 else None
            ob = len(omap)
            onames = " · ".join(l for l, _ in sorted(omap.values(), key=lambda x: -x[1])[:2])
        else:
            b14 = s14 = bd = sd = ob = 0
            bavg = None
            onames = ""
        stage = judge_stage(r["holder_count"], r["total_qty"], b7, s7, nq7, c7, buy_days=bd, sell_days=sd, buy_14d=b14, sell_14d=s14)
        fs = compute_follow_signal(
            holder_count=r["holder_count"], total_qty=r["total_qty"], total_value=tval,
            curr_price=cp, buy_avg_price=bavg, chg_7d=c7, uu_stock=stk,
            buy_14d=b14, sell_14d=s14, buy_days=bd, sell_days=sd,
            buyers_7d=b7, sellers_7d=s7, net_qty_7d=nq7,
            originator_buyers=ob, originator_names=onames,
        )
        rscore = round(ob * 25.0 + bd * 15.0 + b7 * 15.0 + max(0, b14 - s14) + r["holder_count"] * 4.0, 2)
        rows.append((
            nm, r["cn"], r["cat"], r["holder_count"], r["total_qty"], tval,
            b24, nq24, b7, nq7, s7, nv7, cp, c7, stk, stage, rscore, now, r["tradable_qty"],
            b14, s14, bd, sd, bavg,
            fs["score"], fs["win_prob"], fs["grade"], fs["tier"],
            json.dumps(fs["reasons"], ensure_ascii=False, separators=(",", ":")),
            0, "", ob, onames,
        ))
    with db:
        db.execute("DELETE FROM radar_items")
        if rows:
            db.executemany("""
                INSERT INTO radar_items(
                    name, cn, cat, holder_count, total_qty, total_value,
                    buyers_24h, net_qty_24h, buyers_7d, net_qty_7d, sellers_7d, net_val_7d,
                    curr_price, price_chg_7d, uu_stock, stage, radar_score, updated_at, tradable_qty,
                    buy_14d, sell_14d, buy_days, sell_days, buy_avg_price,
                    follow_score, win_prob, follow_grade, follow_tier, follow_reasons,
                    pan_buyers_count, pan_buyers_tags, originator_buyers, originator_names
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, rows)
        db.execute("INSERT OR REPLACE INTO meta VALUES('radar_at', ?)", (str(now),))

    compute_whale_t_signals(db, root, now, prices=prices, chg7d=chg7d)
    try:
        import whale_clusters as wc
        wc.rebuild_clusters(db, root, now, prices=prices, chg7d=chg7d)
    except Exception:
        pass
    return len(rows)


def web_snapshot(root: Path, now: int):
    path = root / DB_NAME
    if not path.is_file():
        return None
    try:
        with ro_connect(path) as db:
            meta = dict(db.execute("SELECT k, v FROM meta").fetchall())
            tiers = {r[0]: r[1] for r in db.execute("SELECT tier, count(*) FROM whales GROUP BY tier")}
            radar = []
            for r in db.execute("SELECT * FROM radar_items ORDER BY follow_score DESC, radar_score DESC LIMIT 240"):
                d = dict(r)
                try:
                    d["follow_reasons"] = json.loads(d.get("follow_reasons") or "[]")
                except Exception:
                    d["follow_reasons"] = []
                radar.append(d)
            roster = [dict(r) for r in db.execute("""
                SELECT id, label, tier, pinned, auto_added, last_ok, last_try, status,
                       total_items, priced_items, total_value, main_cat, origin, role_tag,
                       operator_score, turnover_score, prophet_score, shadow_score, moves_7d, surge_hits,
                       pan_tags, alpha_score, alpha_tier, alpha_win_rate, alpha_lead_hrs,
                       alpha_campaigns, alpha_wins, alpha_avg_gain
                FROM whales ORDER BY alpha_score DESC, COALESCE(total_value, 0) DESC LIMIT 800
            """)]
            clusters = []
            for r in db.execute("SELECT * FROM whale_clusters ORDER BY score DESC LIMIT 60"):
                mems = json.loads(r["members_json"] or "[]")
                clusters.append(dict(
                    id=r["cluster_id"], name=r["name"], kind=r["kind"],
                    member_count=r["member_count"], blind_count=r["blind_count"],
                    originator_count=sum(1 for m in mems if m.get("alpha_tier") in ("originator", "early_alpha")),
                    friend_edges=r["friend_edges"], total_value=r["total_value"], avg_sim=r["avg_sim"],
                    core_items=json.loads(r["core_items_json"] or "[]"),
                    next_targets=json.loads(r["next_targets_json"] or "[]"),
                    members=mems, score=r["score"], updated_at=r["updated_at"],
                ))
            t_sigs = [dict(r) for r in db.execute("SELECT * FROM whale_t_signals ORDER BY score DESC, last_at DESC LIMIT 120")]
            cands = [dict(r) for r in db.execute("SELECT * FROM candidates WHERE state IN ('discovered','new') ORDER BY score DESC LIMIT 80")]
            return dict(
                summary=dict(
                    totalWhales=sum(tiers.values()), maxWhales=MAX_WHALES,
                    syncedWhales=db.execute("SELECT count(*) FROM whales WHERE last_ok IS NOT NULL").fetchone()[0],
                    ge5wCount=db.execute("SELECT count(*) FROM whales WHERE COALESCE(total_value,0)>=?", (RADAR_MIN_WHALE_VALUE,)).fetchone()[0],
                    megaWhaleCount=db.execute("SELECT count(*) FROM whales WHERE COALESCE(total_value,0)>=?", (MEGA_WHALE_VALUE,)).fetchone()[0],
                    originatorCount=db.execute("SELECT count(*) FROM whales WHERE alpha_tier='originator'").fetchone()[0],
                    earlyAlphaCount=db.execute("SELECT count(*) FROM whales WHERE alpha_tier='early_alpha'").fetchone()[0],
                    clusterCount=len(clusters), tSignalCount=len(t_sigs),
                    trackedItems=db.execute("SELECT count(*) FROM radar_items").fetchone()[0],
                    radarHotCount=db.execute("SELECT count(*) FROM radar_items WHERE stage IN ('低位连吸','低位吸筹','拉升共振')").fetchone()[0],
                    highWinCount=db.execute("SELECT count(*) FROM radar_items WHERE follow_grade='S'").fetchone()[0],
                    discoveredCount=len(cands), surgeHunterCount=0,
                    radarAt=int(meta["radar_at"]) if meta.get("radar_at") else None,
                ),
                radar=radar, clusters=clusters, tSignals=t_sigs, surgeHunters=[],
                cfRadar=[], candidates=cands, roster=roster,
            )
    except (sqlite3.Error, ValueError, OSError):
        return None


def search_radar(root: Path, q: str, limit: int = 60) -> dict:
    kw = (q or "").strip()
    if not kw or not (root / DB_NAME).is_file():
        return {"q": kw, "items": []}
    pat = f"%{kw.lower()}%"
    out = []
    try:
        with ro_connect(root / DB_NAME) as db:
            for r in db.execute("SELECT * FROM radar_items WHERE lower(cn) LIKE ? OR lower(name) LIKE ? ORDER BY total_qty DESC LIMIT ?", (pat, pat, limit)):
                d = dict(r)
                try:
                    d["follow_reasons"] = json.loads(d.get("follow_reasons") or "[]")
                except Exception:
                    d["follow_reasons"] = []
                out.append(d)
    except sqlite3.Error:
        pass
    return {"q": kw, "items": out}


def item_detail(root: Path, name: str, now: int):
    path = root / DB_NAME
    if not name or not path.is_file():
        return None
    try:
        with ro_connect(path) as db:
            r_row = db.execute("SELECT * FROM radar_items WHERE name=?", (name,)).fetchone()
            daily_prices = {}
            for dk, pc in sdt_sync.load_daily_prices(db, name).items():
                daily_prices.setdefault(dk, pc)
            for dk, pc in fp_sync.load_daily_prices(db, name).items():
                daily_prices.setdefault(dk, pc)
            day_flow = defaultdict(lambda: [0, 0])
            events = []
            for r in db.execute("""
                SELECT e.steam_id, COALESCE(w.label, e.steam_id) AS label, e.at, e.delta, e.est_value, COALESCE(e.action,'') AS action
                FROM whale_events e LEFT JOIN whales w ON w.id=e.steam_id
                WHERE e.name=? AND e.at>=? ORDER BY e.at DESC LIMIT 120
            """, (name, now - 14 * 86400)):
                d = dict(r)
                events.append(d)
                dk = int((d["at"] + 28800) // 86400)
                if d["delta"] > 0:
                    day_flow[dk][0] += int(d["delta"])
                else:
                    day_flow[dk][1] += abs(int(d["delta"]))
            epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
            today_dk = int((now + 28800) // 86400)
            curr_p = r_row["curr_price"] if r_row else None
            daily_flow = []
            for dk in range(today_dk - 13, today_dk + 1):
                bq, sq = day_flow.get(dk, (0, 0))
                p = daily_prices.get(dk) or (curr_p if dk == today_dk else None)
                daily_flow.append([(epoch + timedelta(days=dk)).strftime("%m-%d"), bq, sq, bq - sq, p])
            holders = [dict(r) for r in db.execute("""
                SELECT h.steam_id, COALESCE(w.label, h.steam_id) AS label, COALESCE(w.tier,'B') AS tier,
                       h.qty, COALESCE(h.tradable_qty, h.qty) AS tradable_qty, h.value_cents, h.share_pct,
                       COALESCE(w.role_tag,'') AS role_tag, COALESCE(w.pan_tags,'') AS pan_tags,
                       COALESCE(w.alpha_tier,'unproven') AS alpha_tier, COALESCE(w.alpha_score,0) AS alpha_score,
                       COALESCE(w.alpha_lead_hrs,0) AS alpha_lead_hrs, COALESCE(w.alpha_wins,0) AS alpha_wins,
                       COALESCE(w.alpha_campaigns,0) AS alpha_campaigns,
                       w.total_value AS whale_total_value, w.total_items AS whale_total_items
                FROM item_holders h LEFT JOIN whales w ON w.id=h.steam_id
                WHERE h.name=? ORDER BY h.qty DESC LIMIT 100
            """, (name,))]
            for h in holders:
                h.setdefault("buy_qty_14d", 0)
                h.setdefault("sell_qty_14d", 0)
                h.setdefault("buy_days", 0)
                h.setdefault("sell_days", 0)
                h.setdefault("delta_7d", 0)
            sum_dict = dict(r_row) if r_row else None
            if sum_dict and isinstance(sum_dict.get("follow_reasons"), str):
                try:
                    sum_dict["follow_reasons"] = json.loads(sum_dict["follow_reasons"])
                except Exception:
                    sum_dict["follow_reasons"] = []
            return dict(
                name=name, summary=sum_dict,
                flowSummary=dict(
                    buy14d=sum(x[1] for x in daily_flow), sell14d=sum(x[2] for x in daily_flow),
                    net14d=sum(x[3] for x in daily_flow), buyDays=sum(1 for x in daily_flow if x[1] > 0),
                    sellDays=sum(1 for x in daily_flow if x[2] > 0), buyAvgPrice=curr_p, whaleProfitPct=0.0,
                ),
                dailyFlow=daily_flow, holders=holders, events=events[:60], cfSummary=None, cfSellers=[], quotes=[],
            )
    except (sqlite3.Error, ValueError, OSError):
        return None


def account_detail(root: Path, sid: str, now: int):
    path = root / DB_NAME
    if not path.is_file():
        return None
    try:
        sid = shield.resolve(sid)
        prices, chg7d = load_market_prices(root, now)
        with ro_connect(path) as db:
            w = db.execute("SELECT * FROM whales WHERE id=?", (sid,)).fetchone()
            if not w:
                return None
            items = json.loads(w["items_json"] or "[]")
            events = [dict(r) for r in db.execute(
                "SELECT at, name, cn, cat, delta, est_value, COALESCE(action,'') AS action FROM whale_events WHERE steam_id=? ORDER BY at DESC LIMIT 120",
                (sid,),
            )]
            holdings = []
            by_nm = {}
            cat_stats = defaultdict(lambda: [0, 0, 0, 0])
            for it in items:
                nm = it["name"]
                q = int(it.get("qty") or 1)
                c = it.get("cat") or "其他"
                pi = prices.get(nm)
                up = pi[0] if pi else it.get("price")
                g = by_nm.setdefault(nm, dict(name=nm, cn=it.get("cn") or nm, cat=c, qty=0, tradable_qty=0, price=up, value=0, chg_7d=chg7d.get(nm), delta_7d=0))
                g["qty"] += q
                if it.get("tradable") is not False:
                    g["tradable_qty"] += q
                    cat_stats[c][3] += q
                cat_stats[c][0] += q
                if up:
                    g["value"] += up * q
                    cat_stats[c][1] += up * q
                    cat_stats[c][2] += q
            tot_v = sum(g["value"] for g in by_nm.values()) or (w["total_value"] or 0)
            for g in by_nm.values():
                g["share_pct"] = round(g["value"] / tot_v, 5) if (g["value"] and tot_v) else None
                holdings.append(g)
            holdings.sort(key=lambda x: (-(x["value"] or 0), -x["qty"]))
            alpha = json.loads(w["alpha_json"]) if w["alpha_json"] else None
            return dict(
                id=w["id"], label=w["label"], tier=w["tier"], pinned=bool(w["pinned"]),
                last_ok=w["last_ok"], last_try=w["last_try"], status=w["status"],
                total_items=w["total_items"], priced_items=w["priced_items"],
                tradable_items=sum(g["tradable_qty"] for g in holdings),
                total_value=tot_v, main_cat=w["main_cat"],
                origin=w["origin"], role_tag=w["role_tag"], pan_tags=w["pan_tags"], pan_note=w["pan_note"],
                operator_score=w["operator_score"] or 0, turnover_score=w["turnover_score"] or 0,
                prophet_score=w["prophet_score"] or 0, shadow_score=w["shadow_score"] or 0,
                moves_7d=w["moves_7d"] or 0, surge_hits=w["surge_hits"] or 0,
                alpha_score=w["alpha_score"] or 0, alpha_tier=w["alpha_tier"] or "unproven",
                alpha_win_rate=w["alpha_win_rate"] or 0, alpha_lead_hrs=w["alpha_lead_hrs"] or 0,
                alpha_campaigns=w["alpha_campaigns"] or 0, alpha_wins=w["alpha_wins"] or 0,
                alpha_avg_gain=w["alpha_avg_gain"] or 0, alpha=alpha, profile=None,
                tradeSummary=dict(tradeCount=len(events), buyQty=sum(e["delta"] for e in events if e["delta"] > 0), buyValue=sum((e["est_value"] or 0) for e in events if e["delta"] > 0), sellQty=sum(abs(e["delta"]) for e in events if e["delta"] < 0), sellValue=sum((e["est_value"] or 0) for e in events if e["delta"] < 0), withdrawQty=0, withdrawValue=0, netValue=0),
                categories=[dict(cat=c, qty=v[0], value=v[1] if v[2] else None, priced=v[2], tradable_qty=v[3]) for c, v in cat_stats.items()],
                holdings=holdings, items=items, events=events,
            )
    except (sqlite3.Error, ValueError, OSError):
        return None


def serve(root: Path = ROOT):
    """独立常驻轮询守护进程（Steam 公开库存 + FirePulse + SteamDT）。"""
    db = connect(root)
    last_fp = 0
    last_sdt = 0
    while True:
        now = int(time.time())
        try:
            if now - last_fp >= 1800:
                last_fp = now
                fp_sync.sync_whales(db, now)
            if now - last_sdt >= 300:
                last_sdt = now
                sdt_sync.sync_broad_index(db, root, now)
            due = db.execute("SELECT id FROM whales WHERE tier != 'sleep' AND next_due <= ? ORDER BY next_due ASC LIMIT 1", (now,)).fetchone()
            if due:
                proxy = shield.steam_proxy(root)
                items = shield.fetch_public(due["id"], proxy=proxy, root=root)
                save_whale_inventory(db, root, due["id"], items, int(time.time()))
                rebuild_radar(db, root, int(time.time()))
            time.sleep(PACE_SEC)
        except Exception:
            time.sleep(15)


if __name__ == "__main__":
    serve(ROOT)

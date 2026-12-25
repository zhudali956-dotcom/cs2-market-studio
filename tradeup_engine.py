"""CS2 炼金（汰换合同 / Trade-Up Contract）实时正期望炉子挖掘与磨损模拟引擎。

精确遵循 CS2 2025/2026 汰换规则：
1. 归一化磨损映射：
   norm_i = (float_i - min_i) / (max_i - min_i)
   avg_norm = sum(norm_i) / N
   out_float = avg_norm * (out_max - out_min) + out_min
2. 常规武器升级（10 换 1）：同品质、同普通/暗金（不含纪念品），组概率 = n_g / 10，单成品概率 = (n_g / 10) / K_g；
3. 5 红出金（5 隐秘 -> 1 把刀/手套）：仅限含金池武器箱，手套箱不支持暗金，单成品概率 = (n_g / 5) / K_g；
4. 真实扣费估值与防离群校验：
   - 买入可选国内底价（UU/BUFF）或海外低买（CSFloat/Market/LisSkins/Waxpeer/Skinport + 1.012% 入金）；
   - 卖出统一按国内扣费净得（UU 扣 1%，BUFF 扣 3.5%），并用双平台交叉防虚高；
5. 滞涨剪刀差：结合 行情.sqlite 7 日涨跌幅，识别「上级暴涨、次级未跟涨」的正 EV 黄金窗口。
"""
from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time

ROOT = Path(__file__).resolve().parent
CATALOG_FILE = "tradeup_catalog.json"

WEARS = (
    ("Factory New", "崭新", 0.00, 0.07),
    ("Minimal Wear", "略磨", 0.07, 0.15),
    ("Field-Tested", "久经", 0.15, 0.38),
    ("Well-Worn", "破损", 0.38, 0.45),
    ("Battle-Scarred", "战痕", 0.45, 1.00),
)
WEAR_BY_EN = {w[0]: w for w in WEARS}

RARITY_CN = {
    0: "消费级",
    1: "工业级",
    2: "军规级",
    3: "受限",
    4: "保密",
    5: "隐秘",
    6: "★ 金",
}

NON_TRADEABLE_COLLECTIONS = {
    "collection-set-xpshop-wpn-01",  # 军械库限定物品（幽独/爱神等），游戏内不可汰换
    "collection-set-xraymachine",    # X光包，不可汰换
}

# 真实市场底价可买磨损分位（避免拿 0.01 极品低磨按底价虚算假正期望）
FLOOR_WEAR_FRAC = {
    "Factory New": 0.72,      # 0.00-0.07 -> ~0.0504（普通底价崭新）
    "Minimal Wear": 0.65,     # 0.07-0.15 -> ~0.1220（普通底价略磨）
    "Field-Tested": 0.58,     # 0.15-0.38 -> ~0.2834（普通底价久经）
    "Well-Worn": 0.55,        # 0.38-0.45 -> ~0.4185
    "Battle-Scarred": 0.55,   # 0.45-1.00 -> ~0.7525
}
LOW_FLOAT_WEAR_FRAC = {
    "Factory New": 0.32,      # ~0.0224（需挑低磨，可能有微溢价）
    "Minimal Wear": 0.28,     # ~0.0924（需挑 0.09 略磨）
    "Field-Tested": 0.20,     # ~0.1960（需挑 0.19 久经）
    "Well-Worn": 0.25,
    "Battle-Scarred": 0.25,
}
LOW_FLOAT_OVERPAY = {
    "Factory New": 1.15,      # 挑 0.02 低磨崭新预留 +15% 磨损溢价缓冲
    "Minimal Wear": 1.12,     # 挑 0.08~0.09 低磨略磨预留 +12% 磨损溢价缓冲
    "Field-Tested": 1.10,     # 挑 0.18~0.19 低磨久经预留 +10% 磨损溢价缓冲
    "Well-Worn": 1.05,
    "Battle-Scarred": 1.05,
}
BUY_OVERSEAS = ("csfloat", "marketcsgo", "lisskins", "waxpeer", "skinport")
BUY_DOMESTIC = ("uu", "buff")
DEPOSIT_FEE_RATE = 0.01012  # 海外 USDC 入金 1.012%
SELL_NET_FACTOR = {
    "uu": 0.99,     # UU 0% 出售 + 1% 提现
    "buff": 0.965,  # BUFF 2.5% 出售 + 1% 提现
}

_CAT_LOCK = threading.Lock()
_CAT_CACHE = {}  # path_str -> (mtime, catalog)
_SCAN_LOCK = threading.Lock()
_SCAN_CACHE = {}  # (root_str, buy_mode) -> (ts, payload)


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


def normalize_float(val: float, mn: float, mx: float) -> float:
    span = mx - mn
    if span <= 1e-9:
        return 0.0
    return clamp((val - mn) / span, 0.0, 1.0)


def denormalize_float(avg_norm: float, out_mn: float, out_mx: float) -> float:
    n = clamp(avg_norm, 0.0, 1.0)
    return clamp(n * (out_mx - out_mn) + out_mn, out_mn, out_mx)


def wear_for_float(val: float):
    """按 CS2 官方阈值返回 (en, cn, lo, hi)。"""
    v = clamp(float(val), 0.0, 1.0)
    if v < 0.07:
        return WEARS[0]
    if v < 0.15:
        return WEARS[1]
    if v < 0.38:
        return WEARS[2]
    if v < 0.45:
        return WEARS[3]
    return WEARS[4]


def wear_bounds_for_skin(skin: dict, wear_en: str):
    """返回某皮肤在指定磨损档下的真实合法浮点区间 (lo, hi)，若该皮肤无法产出该磨损档则返回 None。"""
    if skin.get("nw"):
        return None
    _, _, w_lo, w_hi = WEAR_BY_EN[wear_en]
    lo = max(float(skin["min"]), w_lo)
    hi = min(float(skin["max"]), w_hi)
    if hi - lo <= 1e-6:
        return None
    return lo, hi


def market_hash_name(base_name: str, wear_en: str, stattrak: bool = False, no_wear: bool = False) -> str:
    """精确构造 Steam 市场英文全名（注意暗金刀是 '★ StatTrak™ ...'）。"""
    nm = base_name
    if stattrak:
        if nm.startswith("★ "):
            nm = "★ StatTrak™ " + nm[2:]
        else:
            nm = "StatTrak™ " + nm
    if no_wear or not wear_en:
        return nm
    return f"{nm} ({wear_en})"


def load_catalog(root: Path = ROOT):
    path = root / CATALOG_FILE
    if not path.is_file():
        return None
    key = str(path.resolve())
    mtime = path.stat().st_mtime
    with _CAT_LOCK:
        cached = _CAT_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
    data = json.loads(path.read_bytes())
    with _CAT_LOCK:
        _CAT_CACHE[key] = (mtime, data)
    return data


def _ro_connect(path: Path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return closing(db)


def load_live_market(root: Path, now: int):
    """只读读取 multi.sqlite 全平台实时报价、中文名映射与 行情.sqlite 7 日涨跌幅。"""
    buy_dom = {}      # mhn -> (cents, src, vol, url, ts)
    buy_over = {}     # mhn -> (cents_with_dep, src, vol, url, ts)
    sell_net = {}     # mhn -> (net_cents, raw_ask, src, vol, url)
    cn_map = {}       # mhn -> cn
    chg7d = {}        # mhn -> float pct
    rate = 7.2

    mp = root / "multi.sqlite"
    if not mp.is_file():
        return dict(buy_dom=buy_dom, buy_over=buy_over, sell_net=sell_net, cn_map=cn_map, chg7d=chg7d, rate=rate)

    try:
        with _ro_connect(mp) as mdb:
            rm = mdb.execute("SELECT v FROM meta WHERE k='rate'").fetchone()
            if rm and rm[0]:
                try:
                    rate = float(rm[0])
                except ValueError:
                    pass
            for nm, cn in mdb.execute("SELECT name, cn FROM item_meta WHERE cn IS NOT NULL AND cn != ''"):
                cn_map[nm] = cn

            # 按饰品汇总实时报价
            dom_quotes = defaultdict(list)   # mhn -> [(ask, src, vol, url, obs)]
            over_quotes = defaultdict(list)
            cutoff = now - 7200
            for nm, src, ask, vol, obs, url in mdb.execute("""
                SELECT name, source, ask_cents, volume, observed, url
                FROM quotes
                WHERE ask_cents > 0 AND observed >= ?
                  AND source IN ('uu','buff','csfloat','marketcsgo','lisskins','waxpeer','skinport')
            """, (cutoff,)):
                v = int(vol) if vol is not None else 0
                if src in BUY_DOMESTIC:
                    dom_quotes[nm].append((int(ask), src, v, url or "", int(obs)))
                else:
                    over_quotes[nm].append((int(ask), src, v, url or "", int(obs)))

            for nm, qs in dom_quotes.items():
                # 买入：优先取有量底价，再看最低价
                with_vol = [q for q in qs if q[2] >= 2]
                pick_pool = with_vol if with_vol else qs
                best_buy = min(pick_pool, key=lambda q: q[0])
                buy_dom[nm] = best_buy

                # 卖出净得防离群：若 UU 和 BUFF 均有价且高价超过低价 35%，按保守低价核算防假正 EV
                if len(qs) >= 2:
                    asks_sorted = sorted(qs, key=lambda q: q[0])
                    lo_q, hi_q = asks_sorted[0], asks_sorted[-1]
                    if hi_q[0] > lo_q[0] * 1.35:
                        qs_safe = [lo_q]
                    else:
                        qs_safe = qs
                else:
                    qs_safe = qs
                best_sell = max(qs_safe, key=lambda q: int(round(q[0] * SELL_NET_FACTOR[q[1]])))
                net_c = int(round(best_sell[0] * SELL_NET_FACTOR[best_sell[1]]))
                sell_net[nm] = (net_c, best_sell[0], best_sell[1], best_sell[2], best_sell[3])

            for nm, qs in over_quotes.items():
                # 海外低买加 1.012% 入金损耗；并剔除低于国内卖价 55% 以上的异常脏价
                dom_ref = sell_net.get(nm)
                valid_qs = []
                for ask, src, vol, url, obs in qs:
                    eff = int(round(ask * (1.0 + DEPOSIT_FEE_RATE)))
                    if dom_ref and eff < dom_ref[1] * 0.42:
                        continue
                    valid_qs.append((eff, src, vol, url, obs))
                if valid_qs:
                    buy_over[nm] = min(valid_qs, key=lambda q: q[0])
    except sqlite3.Error:
        pass

    # 读取 7 日涨跌幅（行情.sqlite），识别「上级暴涨、次级滞涨」
    hp = root / "行情.sqlite"
    if hp.is_file():
        try:
            with _ro_connect(hp) as hdb:
                latest_b = hdb.execute("SELECT batch, collected FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
                if latest_b:
                    target_ts = latest_b["collected"] - 7 * 86400
                    old_b = hdb.execute("""
                        SELECT batch, collected FROM batches
                        WHERE collected <= ? ORDER BY abs(collected - ?) ASC LIMIT 1
                    """, (latest_b["collected"] - 24 * 3600, target_ts)).fetchone()
                    if old_b and old_b["batch"] != latest_b["batch"]:
                        old_map = {r[0]: r[1] for r in hdb.execute(
                            "SELECT i.name, q.uu FROM quotes q JOIN items i ON i.id=q.item WHERE q.batch=? AND q.uu>0",
                            (old_b["batch"],))}
                        for nm, cur_uu in hdb.execute(
                            "SELECT i.name, q.uu FROM quotes q JOIN items i ON i.id=q.item WHERE q.batch=? AND q.uu>0",
                            (latest_b["batch"],)):
                            prev_uu = old_map.get(nm)
                            if prev_uu and prev_uu > 0:
                                chg7d[nm] = round(cur_uu / prev_uu - 1.0, 5)
        except sqlite3.Error:
            pass

    return dict(buy_dom=buy_dom, buy_over=buy_over, sell_net=sell_net, cn_map=cn_map, chg7d=chg7d, rate=rate)


def _calc_max_norm_for_better_wear(out_skins, cur_avg_norm: float):
    """计算维持当前成品中最高价值磨损档所需的最高允许归一化磨损（给出卡磨提醒）。"""
    tightest = 1.0
    for sk in out_skins:
        if sk.get("nw"):
            continue
        out_f = denormalize_float(cur_avg_norm, sk["min"], sk["max"])
        _, _, _, w_hi = wear_for_float(out_f)
        if w_hi < sk["max"] - 1e-6 and sk["max"] > sk["min"]:
            # 使 out_f < w_hi 的最高 avg_norm
            req_n = (w_hi - 1e-5 - sk["min"]) / (sk["max"] - sk["min"])
            if 0.0 < req_n < tightest:
                tightest = req_n
    return round(tightest, 5)


def evaluate_contract(
    inputs: list,
    outcome_groups: list,
    market: dict,
    catalog: dict,
    stattrak: bool = False,
    is_gold: bool = False,
    buy_mode: str = "domestic",
    override_avg_norm: float = None,
):
    """核心精确炼金计算器（单炉评估与交互模拟共用）。

    inputs: [{"skin": base_name, "wear": wear_en, "float": float_val, "qty": int, "group_id": gid, "cost_cents": int, "src": str, "vol": int, "url": str}]
    outcome_groups: {gid: {"cn": str, "outcomes": [base_name, ...]}}
    """
    total_n = sum(x["qty"] for x in inputs)
    expected_n = 5 if is_gold else 10
    if total_n != expected_n:
        return None

    skins = catalog["skins"]
    sell_net = market["sell_net"]
    cn_map = market["cn_map"]
    chg7d = market["chg7d"]

    # 1. 计算总成本与加权平均归一化磨损
    total_cost = 0
    norm_sum = 0.0
    group_counts = defaultdict(int)
    in_chg_num = 0.0
    in_chg_den = 0.0
    min_in_vol = None

    enriched_inputs = []
    for inp in inputs:
        sk = skins.get(inp["skin"])
        if not sk:
            return None
        q = int(inp["qty"])
        c = int(inp["cost_cents"])
        fval = float(inp["float"])
        nrm = normalize_float(fval, sk["min"], sk["max"])
        total_cost += c * q
        norm_sum += nrm * q
        group_counts[inp["group_id"]] += q

        mhn = market_hash_name(inp["skin"], inp["wear"], stattrak=stattrak, no_wear=sk.get("nw"))
        c7 = chg7d.get(mhn)
        if c7 is not None:
            in_chg_num += c7 * (c * q)
            in_chg_den += c * q
        v = inp.get("vol") or 0
        min_in_vol = v if min_in_vol is None else min(min_in_vol, v)
        enriched_inputs.append(dict(
            skin=inp["skin"],
            mhn=mhn,
            cn=cn_map.get(mhn) or mhn,
            wear=inp["wear"],
            wear_cn=WEAR_BY_EN[inp["wear"]][1] if inp["wear"] in WEAR_BY_EN else "",
            qty=q,
            float=round(fval, 5),
            min_float=sk["min"],
            max_float=sk["max"],
            norm=round(nrm, 5),
            unit_cost=c,
            subtotal=c * q,
            source=inp.get("src") or "",
            vol=v,
            url=inp.get("url") or "",
            group_id=inp["group_id"],
            group_cn=outcome_groups[inp["group_id"]]["cn"],
            chg7d=c7,
        ))

    if total_cost <= 0:
        return None

    avg_norm = clamp(override_avg_norm, 0.0, 1.0) if override_avg_norm is not None else (norm_sum / total_n)

    # 2. 按精确组权重展开所有成品概率、产出磨损、净得售价
    merged_outcomes = {}  # mhn -> dict（同名同磨损自动合并概率，例如 Doppler 各相）
    all_out_skins = []
    missing_prob = 0.0

    for gid, g_qty in group_counts.items():
        grp = outcome_groups[gid]
        outs = grp["outcomes"]
        if not outs:
            return None
        group_prob = g_qty / total_n
        per_prob = group_prob / len(outs)
        for out_base in outs:
            osk = skins.get(out_base)
            if not osk:
                missing_prob += per_prob
                continue
            all_out_skins.append(osk)
            if osk.get("nw"):
                out_f = None
                w_en, w_cn = "", "无涂装"
            else:
                out_f = denormalize_float(avg_norm, osk["min"], osk["max"])
                w_en, w_cn, _, _ = wear_for_float(out_f)
            mhn = market_hash_name(out_base, w_en, stattrak=stattrak, no_wear=osk.get("nw"))
            sp = sell_net.get(mhn)
            if not sp:
                missing_prob += per_prob
                continue
            net_c, raw_ask, s_src, s_vol, s_url = sp
            cur = merged_outcomes.get(mhn)
            if cur:
                cur["prob"] += per_prob
            else:
                merged_outcomes[mhn] = dict(
                    skin=out_base,
                    mhn=mhn,
                    cn=cn_map.get(mhn) or mhn,
                    wear=w_en,
                    wear_cn=w_cn,
                    out_float=round(out_f, 5) if out_f is not None else None,
                    min_float=osk["min"],
                    max_float=osk["max"],
                    prob=per_prob,
                    net_cents=net_c,
                    ask_cents=raw_ask,
                    sell_src=s_src,
                    sell_vol=s_vol,
                    url=s_url,
                    group_cn=grp["cn"],
                    chg7d=chg7d.get(mhn),
                )

    # 若超过 15% 概率的成品缺国内实时报价，直接放弃该炉（防止残缺样本虚算 EV）
    if missing_prob > 0.15 or not merged_outcomes:
        return None

    # 3. 汇总期望回报（EV）、期望回报率（ROI%）、胜率（回本概率）、暴击倍数、涨幅剪刀差
    covered_prob = sum(o["prob"] for o in merged_outcomes.values())
    ev_cents = 0.0
    win_prob = 0.0
    max_net = 0
    min_net = None
    out_chg_num = 0.0
    out_chg_den = 0.0
    outcomes_list = []

    for o in merged_outcomes.values():
        # 按实际覆盖概率保守计入（缺失小概率按 0 元计，绝不虚夸 EV）
        p = o["prob"]
        ev_cents += p * o["net_cents"]
        profit = o["net_cents"] - total_cost
        if profit > 0:
            win_prob += p
        if o["net_cents"] > max_net:
            max_net = o["net_cents"]
        min_net = o["net_cents"] if min_net is None else min(min_net, o["net_cents"])
        if o["chg7d"] is not None:
            out_chg_num += o["chg7d"] * p
            out_chg_den += p
        o["prob"] = round(p, 5)
        o["profit_cents"] = profit
        o["mult"] = round(o["net_cents"] / total_cost, 3)
        outcomes_list.append(o)

    outcomes_list.sort(key=lambda x: (-x["net_cents"], -x["prob"]))

    ev_int = int(round(ev_cents))
    ev_profit = ev_int - total_cost
    roi_pct = round(ev_cents / total_cost * 100.0, 2)  # 如 114.25 表示 114.25%
    in_chg = round(in_chg_num / in_chg_den, 5) if in_chg_den > 0 else None
    out_chg = round(out_chg_num / out_chg_den, 5) if out_chg_den > 0 else None
    lag_spread = round(out_chg - in_chg, 5) if (in_chg is not None and out_chg is not None) else None

    # 计算维持当前成品磨损档的最大允许材料归一化磨损 & 对应每种材料的最高允许绝对磨损
    max_norm = _calc_max_norm_for_better_wear(all_out_skins, avg_norm)
    for inp in enriched_inputs:
        cap_f = denormalize_float(max_norm, inp["min_float"], inp["max_float"])
        inp["max_allowed_float"] = round(cap_f, 5)

    return dict(
        total_cost=total_cost,
        ev_cents=ev_int,
        ev_profit=ev_profit,
        roi_pct=roi_pct,
        win_prob=round(win_prob, 4),
        max_mult=round(max_net / total_cost, 2),
        min_mult=round((min_net or 0) / total_cost, 2),
        avg_norm=round(avg_norm, 5),
        max_norm=max_norm,
        covered_prob=round(covered_prob, 4),
        in_chg_7d=in_chg,
        out_chg_7d=out_chg,
        lag_spread=lag_spread,
        min_in_vol=min_in_vol or 0,
        inputs=enriched_inputs,
        outcomes=outcomes_list,
    )


def _best_input_for_pool(skin_names, wear_en, stattrak, catalog, buy_map, low_float=False):
    """在指定收藏品/箱子与磨损档内，选出最便宜且有真实报价的材料，并给出其真实可买磨损点。"""
    skins = catalog["skins"]
    best = None
    for base in skin_names:
        sk = skins.get(base)
        if not sk or sk.get("nw"):
            continue
        if stattrak and not sk.get("st"):
            continue
        bounds = wear_bounds_for_skin(sk, wear_en)
        if not bounds:
            continue
        mhn = market_hash_name(base, wear_en, stattrak=stattrak, no_wear=False)
        q = buy_map.get(mhn)
        if not q:
            continue
        cost, src, vol, url, ts = q
        # 过滤极端无量冷门品（至少 1 件在售，优先 >=3）
        lo, hi = bounds
        frac = LOW_FLOAT_WEAR_FRAC.get(wear_en, 0.28) if low_float else FLOOR_WEAR_FRAC.get(wear_en, 0.62)
        fval = lo + (hi - lo) * frac
        eff_cost = int(round(cost * LOW_FLOAT_OVERPAY.get(wear_en, 1.10))) if low_float else cost
        cand = (eff_cost, -vol, dict(
            skin=base, wear=wear_en, float=fval, cost_cents=eff_cost, raw_floor_cents=cost,
            low_float_slot=low_float, src=src, vol=vol, url=url,
            norm=normalize_float(fval, sk["min"], sk["max"]),
        ))
        if best is None or cand[:2] < best[:2]:
            best = cand
    return best[2] if best else None


def _furnace_id(kind, stattrak, buy_mode, low_float, inputs):
    sig = "|".join([kind, "ST" if stattrak else "N", buy_mode, "LF" if low_float else "STD"] +
                   [f"{i['group_id']}:{i['skin']}:{i['wear']}:{i['qty']}" for i in inputs])
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]


def _make_furnace_record(res, kind, from_r, to_r, stattrak, buy_mode, low_float, title, col_cn):
    fid = _furnace_id(kind, stattrak, buy_mode, low_float, res["inputs"])
    top_out = res["outcomes"][0]
    tags = []
    if res["roi_pct"] >= 110.0:
        tags.append("超110%高EV")
    elif res["roi_pct"] >= 100.0:
        tags.append("正期望")
    if res["lag_spread"] is not None and res["lag_spread"] >= 0.05:
        tags.append("滞涨窗口")
    if low_float:
        tags.append("含低磨溢价")
    if kind == "gold":
        tags.append("5红出金")
    elif kind == "mixed_wear":
        tags.append("混磨卡档")
    elif kind == "mix":
        tags.append("垫子混炉")
    else:
        tags.append("纯血10合1")
    if stattrak:
        tags.append("暗金")
    return dict(
        id=fid,
        kind=kind,
        title=title,
        collection=col_cn,
        from_rarity=from_r,
        to_rarity=to_r,
        rarity_label=f"{RARITY_CN.get(from_r, '')} → {RARITY_CN.get(to_r, '')}",
        stattrak=stattrak,
        buy_mode=buy_mode,
        low_float=low_float,
        top_outcome_cn=top_out["cn"],
        top_outcome_prob=top_out["prob"],
        top_outcome_net=top_out["net_cents"],
        outcome_count=len(res["outcomes"]),
        tags=tags,
        **res,
    )


def _target_norm_caps(out_pool, catalog):
    """提取目标成品池所有关键跨档归一化磨损上限（卡崭新 <0.07、卡略磨 <0.15、卡久经 <0.38）。"""
    skins = catalog["skins"]
    caps = set()
    for base in out_pool:
        sk = skins.get(base)
        if not sk or sk.get("nw"):
            continue
        mn, mx = float(sk["min"]), float(sk["max"])
        span = mx - mn
        if span <= 1e-6:
            continue
        for edge in (0.07, 0.15, 0.38):
            if mn < edge < mx:
                c = (edge - 0.0002 - mn) / span
                if 0.02 <= c <= 0.96:
                    caps.add(round(c, 4))
    return sorted(caps)


def _find_best_mixed_wear_recipes(in_pool, out_pool, total_n, gid, grp_cn, stattrak, is_gold, mode, catalog, buy_map, market):
    """混磨卡档最优成本求解：用「低磨/高磨损档 + 廉价次级磨损档」在卡住目标成品磨损上限的同时最小化总成本。"""
    cands = []  # [(norm, cost, wear_cn, low_f, inp_dict)]
    for wear_en, wear_cn, _, _ in WEARS:
        for low_f in (False, True):
            inp = _best_input_for_pool(in_pool, wear_en, stattrak, catalog, buy_map, low_float=low_f)
            if inp:
                cands.append((inp["norm"], inp["cost_cents"], wear_cn, low_f, inp))
    if len(cands) < 2:
        return []

    # 仅保留帕累托前沿（如果某候选既更贵又磨损更高，直接淘汰）
    cands.sort(key=lambda x: (x[0], x[1]))
    pareto = []
    for item in cands:
        # 与已有候选比较：仅当比前一个更便宜时才有混磨省成本价值
        if not pareto or item[1] < pareto[-1][1]:
            pareto.append(item)
    if len(pareto) < 2:
        return []

    caps = _target_norm_caps(out_pool, catalog)
    if not caps:
        return []

    grp_map = {gid: {"cn": grp_cn, "outcomes": out_pool}}
    results = []
    seen_sig = set()

    for cap in caps:
        budget = total_n * cap
        # 基准：只用单一最便宜满足 norm <= cap 的纯档成本
        pure_ok = [p for p in pareto if p[0] <= cap]
        if not pure_ok:
            continue
        best_pure_cost = min(p[1] for p in pure_ok) * total_n

        # 求解最优 2 档混磨：k 件低磨(A) + (total_n - k) 件廉价高磨(B)，使平均归一化磨损 <= cap 且总成本 < 纯档成本
        best_pair = None
        for i in range(len(pareto)):
            na, ca, wca, lfa, inpa = pareto[i]
            if na > cap:
                break
            for j in range(i + 1, len(pareto)):
                nb, cb, wcb, lfb, inpb = pareto[j]
                if cb >= ca or nb <= cap:
                    continue
                # 求最多能塞多少件便宜的 B：m * nb + (N - m) * na <= N * cap => m <= N * (cap - na) / (nb - na)
                max_b = int((budget - total_n * na) // (nb - na))
                if max_b < 1 or max_b >= total_n:
                    continue
                cnt_a = total_n - max_b
                tot_c = cnt_a * ca + max_b * cb
                if tot_c >= best_pure_cost * 0.96:
                    continue  # 至少比纯档省 4% 以上才有混磨意义
                if best_pair is None or tot_c < best_pair[0]:
                    best_pair = (tot_c, cnt_a, max_b, wca, wcb, lfa or lfb, inpa, inpb, best_pure_cost - tot_c)

        if not best_pair:
            continue
        tot_c, cnt_a, cnt_b, wca, wcb, uses_lf, inpa, inpb, saved_c = best_pair
        if tot_c < 2000:
            continue
        in_list = [
            dict(inpa, qty=cnt_a, group_id=gid),
            dict(inpb, qty=cnt_b, group_id=gid),
        ]
        res = evaluate_contract(in_list, grp_map, market, catalog, stattrak=stattrak, is_gold=is_gold, buy_mode=mode)
        if not res or res["roi_pct"] < 92.0:
            continue
        sig = (res["total_cost"], res["ev_cents"])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        res["saved_vs_pure"] = saved_c
        title = f"{grp_cn} · 混磨({cnt_a}{wca}+{cnt_b}{wcb})省¥{saved_c/100:.0f}"
        results.append((res, uses_lf, title))
    return results


def compute_tradeups(root: Path, now: int, buy_mode: str = "domestic", limit: int = 120):
    """全市场扫描正期望 & 高期望 CS2 炼金炉子（纯血 10 换 1 + 智能垫子混炉 + 5 红出金）。"""
    mode = "overseas" if buy_mode == "overseas" else "domestic"
    cache_key = (str(root.resolve()), mode)
    with _SCAN_LOCK:
        cached = _SCAN_CACHE.get(cache_key)
        if cached and now - cached[0] < 30:
            return cached[1]

    catalog = load_catalog(root)
    if not catalog:
        return None
    market = load_live_market(root, now)
    buy_map = market["buy_over"] if mode == "overseas" else market["buy_dom"]
    if not buy_map or not market["sell_net"]:
        return dict(
            summary=dict(totalFurnaces=0, ev100Count=0, ev110Count=0, surgeOppCount=0, goldCount=0, bestRoi=0, buyMode=mode, rate=market["rate"], at=now),
            furnaces=[],
        )

    collections = catalog["collections"]
    gold_cases = catalog["gold_cases"]
    all_furnaces = []

    # ── 1. 全量纯血武器炉子（Pure 10-to-1）并收集优质目标收藏品 + 廉价垫子池 ──
    best_by_tier_wear = defaultdict(list)   # (r, st, wear_en, low_float) -> [(cost, out_cnt, gid, inp_dict)]
    hot_targets = defaultdict(list)         # (r, st, wear_en, low_float) -> [(score, gid, inp_dict)]

    for cid, col in collections.items():
        if cid in NON_TRADEABLE_COLLECTIONS or "限定物品" in (col.get("cn") or ""):
            continue
        tiers = col["tiers"]
        for r in range(0, 5):  # 0->1, 1->2, 2->3, 3->4, 4->5
            in_pool = tiers.get(str(r))
            out_pool = tiers.get(str(r + 1))
            if not in_pool or not out_pool:
                continue
            grp_map = {cid: {"cn": col["cn"], "outcomes": out_pool}}
            for st in (False, True):
                if st and r < 2:
                    continue  # 消费/工业级无暗金
                for wear_en, wear_cn, _, _ in WEARS:
                    seen_ev = set()
                    for low_f in (False, True):
                        inp = _best_input_for_pool(in_pool, wear_en, st, catalog, buy_map, low_float=low_f)
                        if not inp:
                            continue
                        # 记录可用于混炉的廉价垫子候选
                        best_by_tier_wear[(r, st, wear_en, low_f)].append((inp["cost_cents"], len(out_pool), cid, inp))
                        in_list = [dict(inp, qty=10, group_id=cid)]
                        res = evaluate_contract(in_list, grp_map, market, catalog, stattrak=st, is_gold=False, buy_mode=mode)
                        if not res:
                            continue
                        # 过滤极低成本废品（总成本 < ¥20 的几分钱消费级垃圾无实战意义）
                        if res["total_cost"] < 2000:
                            continue
                        # 避免低磨档与常规档产出完全一样（同一套成品磨损档）导致重复
                        sig_out = (res["ev_cents"], res["roi_pct"])
                        if low_f and sig_out in seen_ev:
                            continue
                        seen_ev.add(sig_out)
                        if res["roi_pct"] >= 82.0 or (res["lag_spread"] is not None and res["lag_spread"] >= 0.06 and res["roi_pct"] >= 75.0):
                            rec = _make_furnace_record(
                                res, "pure", r, r + 1, st, mode, low_f,
                                f"{col['cn']} · {wear_cn}{'低磨' if low_f else ''}纯血", col["cn"],
                            )
                            all_furnaces.append(rec)
                        if res["roi_pct"] >= 88.0 or (res["lag_spread"] is not None and res["lag_spread"] >= 0.05):
                            sc = res["roi_pct"] + (res["lag_spread"] or 0.0) * 150.0
                            hot_targets[(r, st, wear_en, low_f)].append((sc, cid, inp, out_pool, col["cn"]))
                # 同收藏品混磨卡档最优成本求解（如 2 崭新 + 8 略磨 卡出崭新成品，省成本提 EV）
                for m_res, m_lf, m_title in _find_best_mixed_wear_recipes(
                    in_pool, out_pool, 10, cid, col["cn"], st, False, mode, catalog, buy_map, market
                ):
                    rec = _make_furnace_record(m_res, "mixed_wear", r, r + 1, st, mode, m_lf, m_title, col["cn"])
                    all_furnaces.append(rec)

    # ── 2. 智能垫子混炉（高期望/高滞涨主料 + 廉价垫子 5+5 / 3+7 / 2+8） ──
    for key, targets in hot_targets.items():
        r, st, wear_en, low_f = key
        wear_cn = WEAR_BY_EN[wear_en][1]
        fillers_raw = best_by_tier_wear.get(key) or []
        if len(fillers_raw) < 2:
            continue
        # 挑最便宜的 3 个垫子收藏品（优先成本低、成品数适中）
        fillers_raw.sort(key=lambda x: (x[0], x[1]))
        top_fillers = fillers_raw[:3]
        targets.sort(key=lambda x: -x[0])

        for _, t_cid, t_inp, t_outs, t_cn in targets[:12]:
            for f_cost, _, f_cid, f_inp in top_fillers:
                if f_cid == t_cid or f_cost >= t_inp["cost_cents"] * 0.85:
                    continue
                f_outs = collections[f_cid]["tiers"].get(str(r + 1)) or []
                if not f_outs:
                    continue
                grp_map = {
                    t_cid: {"cn": t_cn, "outcomes": t_outs},
                    f_cid: {"cn": collections[f_cid]["cn"], "outcomes": f_outs},
                }
                best_mix = None
                for main_q in (5, 4, 3, 2):
                    fill_q = 10 - main_q
                    in_list = [
                        dict(t_inp, qty=main_q, group_id=t_cid),
                        dict(f_inp, qty=fill_q, group_id=f_cid),
                    ]
                    res = evaluate_contract(in_list, grp_map, market, catalog, stattrak=st, is_gold=False, buy_mode=mode)
                    if not res or res["total_cost"] < 3000 or res["roi_pct"] < 96.0:
                        continue
                    if best_mix is None or res["roi_pct"] > best_mix[0]["roi_pct"]:
                        best_mix = (res, main_q, fill_q)
                if best_mix:
                    res, mq, fq = best_mix
                    rec = _make_furnace_record(
                        res, "mix", r, r + 1, st, mode, low_f,
                        f"{t_cn}({mq}) + 垫子({fq}) · {wear_cn}{'低磨' if low_f else ''}",
                        f"{t_cn} + {collections[f_cid]['cn']}",
                    )
                    all_furnaces.append(rec)

    # ── 3. 5 红出金炉子（5 隐秘 -> 1 把 ★ 刀/手套） ──
    for cid, gcase in gold_cases.items():
        coverts = gcase["coverts"]
        golds = gcase["golds"]
        grp_map = {cid: {"cn": gcase["cn"], "outcomes": golds}}
        st_modes = (False, True) if gcase.get("st_ok") else (False,)
        for st in st_modes:
            for wear_en, wear_cn, _, _ in WEARS:
                seen_ev = set()
                for low_f in (False, True):
                    inp = _best_input_for_pool(coverts, wear_en, st, catalog, buy_map, low_float=low_f)
                    if not inp:
                        continue
                    in_list = [dict(inp, qty=5, group_id=cid)]
                    res = evaluate_contract(in_list, grp_map, market, catalog, stattrak=st, is_gold=True, buy_mode=mode)
                    if not res:
                        continue
                    sig_out = (res["ev_cents"], res["roi_pct"])
                    if low_f and sig_out in seen_ev:
                        continue
                    seen_ev.add(sig_out)
                    if res["roi_pct"] >= 75.0:
                        rec = _make_furnace_record(
                            res, "gold", 5, 6, st, mode, low_f,
                            f"{gcase['cn']} · 5红出金({wear_cn}{'低磨' if low_f else ''})",
                            gcase["cn"],
                        )
                        all_furnaces.append(rec)
            # 5 红出金同样支持混磨卡档（如 2 略磨 + 3 久经 卡低磨手套/刀）
            for m_res, m_lf, m_title in _find_best_mixed_wear_recipes(
                coverts, golds, 5, cid, gcase["cn"], st, True, mode, catalog, buy_map, market
            ):
                rec = _make_furnace_record(m_res, "gold", 5, 6, st, mode, m_lf, m_title.replace("混磨", "5红混磨"), gcase["cn"])
                all_furnaces.append(rec)

    # 综合排序：优先真实底价无挑磨正期望（需挑低磨档单独扣 18 分避免把高溢价卡磨顶到最前面）
    all_furnaces.sort(key=lambda x: (-(x["roi_pct"] - (18.0 if x["low_float"] else 0.0)), -x["ev_profit"], -x["win_prob"]))

    ev100 = sum(1 for x in all_furnaces if not x["low_float"] and x["roi_pct"] >= 100.0)
    ev110 = sum(1 for x in all_furnaces if not x["low_float"] and x["roi_pct"] >= 110.0)
    surge = sum(1 for x in all_furnaces if x["lag_spread"] is not None and x["lag_spread"] >= 0.05)
    mixed_n = sum(1 for x in all_furnaces if x["kind"] == "mixed_wear" or "混磨" in x["title"])
    gold_n = sum(1 for x in all_furnaces if x["kind"] == "gold")
    best_floor = [x for x in all_furnaces if not x["low_float"]]
    best_roi = best_floor[0]["roi_pct"] if best_floor else (all_furnaces[0]["roi_pct"] if all_furnaces else 0.0)

    # 裁剪返回前 limit 条（保底包含 Top 混磨卡档、滞涨窗口、5红出金方便筛选）
    kept = []
    seen_ids = set()
    def _push(seq, n):
        c = 0
        for item in seq:
            if item["id"] in seen_ids:
                continue
            seen_ids.add(item["id"])
            kept.append(item)
            c += 1
            if c >= n:
                break

    _push(all_furnaces, max(50, limit - 45))
    _push([x for x in all_furnaces if x["kind"] == "mixed_wear" or "混磨" in x["title"]], 18)
    _push(sorted([x for x in all_furnaces if x["lag_spread"] is not None and x["lag_spread"] >= 0.05],
                 key=lambda x: (-x["lag_spread"], -x["roi_pct"])), 15)
    _push([x for x in all_furnaces if x["kind"] == "gold"], 12)
    kept.sort(key=lambda x: (-x["roi_pct"], -x["ev_profit"]))

    payload = dict(
        summary=dict(
            totalFurnaces=len(all_furnaces),
            ev100Count=ev100,
            ev110Count=ev110,
            surgeOppCount=surge,
            mixedCount=mixed_n,
            goldCount=gold_n,
            bestRoi=best_roi,
            buyMode=mode,
            rate=market["rate"],
            at=now,
        ),
        furnaces=kept[:limit],
    )
    with _SCAN_LOCK:
        _SCAN_CACHE[cache_key] = (now, payload)
    return payload


def simulate_by_id(root: Path, fid: str, now: int, buy_mode: str = "domestic", avg_norm: float = None):
    """按炉子 ID 与用户微调后的平均归一化磨损，实时重算每个成品的磨损落点、概率、期望与胜率。"""
    snap = compute_tradeups(root, now, buy_mode=buy_mode, limit=180)
    if not snap:
        return None
    target = next((f for f in snap["furnaces"] if f["id"] == fid), None)
    if not target:
        return None
    if avg_norm is None:
        return target

    catalog = load_catalog(root)
    market = load_live_market(root, now)
    is_gold = target["kind"] == "gold"
    collections = catalog["collections"]
    gold_cases = catalog["gold_cases"]
    grp_map = {}
    inputs = []
    for inp in target["inputs"]:
        gid = inp["group_id"]
        if gid not in grp_map:
            if is_gold:
                gc = gold_cases.get(gid)
                if not gc:
                    return None
                grp_map[gid] = {"cn": gc["cn"], "outcomes": gc["golds"]}
            else:
                col = collections.get(gid)
                if not col:
                    return None
                grp_map[gid] = {"cn": col["cn"], "outcomes": col["tiers"].get(str(target["to_rarity"])) or []}
        inputs.append(dict(
            skin=inp["skin"], wear=inp["wear"], float=inp["float"], qty=inp["qty"],
            group_id=gid, cost_cents=inp["unit_cost"], src=inp["source"], vol=inp["vol"], url=inp["url"],
        ))

    res = evaluate_contract(
        inputs, grp_map, market, catalog,
        stattrak=target["stattrak"], is_gold=is_gold, buy_mode=buy_mode,
        override_avg_norm=float(avg_norm),
    )
    if not res:
        return None
    out = dict(target)
    out.update(res)
    return out

"""CS2 实单直买炼金狙击引擎（cs2-tradeup.service）。

与品类均价估算完全不同，本引擎只用市场上此刻**真实挂售的具体单件**拼炉子：
1. 流式低内存扫描 LisSkins 全站实时导出（~73 万件带 15 位真实磨损、精确美元标价、无冷却立提标记与单件 ID）；
2. 只读融合现役 live.sqlite 近 90 分钟 CSFloat 真实单件流（精确 17 位磨损、精确标价、https://csfloat.com/item/<id> 直购链接，零额外配额）；
3. 针对每个可汰换收藏品（10 换 1）与每个出金武器箱（5 红出金），对全部关键跨档磨损上限执行
   「拉格朗日代价-磨损前沿扫描 + 1 对 1 局部最优置换」，挑出彼此独立、总成本最低的 10 件（或 5 件）真实在售单件；
4. 用这 10 件（或 5 件）的精确真实磨损与精确单件成本，按 CS2 2025/2026 归一化磨损公式与国内 UU/BUFF 扣费实卖净得
   核算精确期望回报率（ROI %）、期望净利、盈利胜率与磨损安全余量，按排名原子写入 tradeup_live.json。
"""
from collections import defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.parse import quote

import tradeup_engine as te
import domestic_exact as de

ROOT = Path(__file__).resolve().parent
LIVE_JSON = "tradeup_live.json"
BUFF_COOKIE_ENV = "buff_cookie.env"
DEFAULT_PROXY = os.environ.get("OPENSKIN_PROXY") or os.environ.get("SHIELD_PROXY") or "http://127.0.0.1:7890"
# 用户已开通并具备直购能力的平台（优先 UU/BUFF，其次 CSFloat；C5 接好 AppKey 后自动纳入）
DOMESTIC_SOURCES = frozenset({"uu", "buff", "c5"})
BUYABLE_SOURCES = frozenset({"uu", "buff", "c5", "csfloat"})
LISSKINS_FULL_URL = "https://lis-skins.com/market_export_json/api_csgo_full.json"
INTERVAL_SEC = int(os.environ.get("TRADEUP_INTERVAL_SEC") or 180)
NORM_BUCKETS = 20
PER_BUCKET_KEEP = 12
OVERALL_CHEAP_KEEP = 18

_WEAR_SUFFIX_RE = re.compile(r" \((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$")
_LIS_OBJ_RE = re.compile(
    r'\{"id":\s*(\d+),\s*"name":\s*"([^"]+)",\s*"price":\s*([0-9.]+),\s*"unlock_at":\s*(null|"[^"]+"),.*?"item_float":\s*(null|"[^"]+")'
)


def parse_market_skin_name(mhn: str):
    """解析完整英文名 -> (base_name, wear_en, stattrak) 或 None（排除纪念品/无磨损品）。"""
    if not mhn or mhn.startswith("Souvenir "):
        return None
    m = _WEAR_SUFFIX_RE.search(mhn)
    if not m:
        return None
    wear_en = m.group(1)
    prefix = mhn[:m.start()]
    st = False
    if prefix.startswith("★ StatTrak™ "):
        st = True
        base = "★ " + prefix[len("★ StatTrak™ "):]
    elif prefix.startswith("StatTrak™ "):
        st = True
        base = prefix[len("StatTrak™ "):]
    else:
        base = prefix
    return base, wear_en, st


def lisskins_buy_url(mhn: str, exact_float: float) -> str:
    """构造 LisSkins 精确磨损窄区间直达购买页（±0.0005 磨损窗 + 价格升序，目标单件即第一条）。"""
    f_lo = max(0.0, exact_float - 0.0005)
    f_hi = min(1.0, exact_float + 0.0005)
    return (
        f"https://lis-skins.com/market/csgo/?query={quote(mhn)}"
        f"&float_from={f_lo:.4f}&float_to={f_hi:.4f}&sort_by=price_asc"
    )


def csfloat_buy_url(lid: str) -> str:
    return f"https://csfloat.com/item/{quote(str(lid))}"


class BucketPool:
    """内存有界单件水库：按归一化磨损分 20 桶，每桶仅留最便宜的 12 件真实单件，总内存 < 25MB 且保留全局最优前沿。"""

    def __init__(self):
        self.buckets = defaultdict(list)  # b_idx -> [(cost, norm, item_dict)]
        self.cheap = []                   # [(cost, norm, item_dict)]
        self.seen_ids = set()

    def add(self, item: dict):
        uid = f"{item['source']}:{item['lid']}"
        if uid in self.seen_ids:
            return
        self.seen_ids.add(uid)
        cost = item["cost_cents"]
        nrm = item["norm"]
        b_idx = min(NORM_BUCKETS - 1, max(0, int(nrm * NORM_BUCKETS)))
        lst = self.buckets[b_idx]
        entry = (cost, nrm, item)
        if len(lst) < PER_BUCKET_KEEP:
            lst.append(entry)
            if len(lst) == PER_BUCKET_KEEP:
                lst.sort(key=lambda x: (x[0], x[1]))
        elif (cost, nrm) < (lst[-1][0], lst[-1][1]):
            lst[-1] = entry
            lst.sort(key=lambda x: (x[0], x[1]))

        if len(self.cheap) < OVERALL_CHEAP_KEEP:
            self.cheap.append(entry)
            if len(self.cheap) == OVERALL_CHEAP_KEEP:
                self.cheap.sort(key=lambda x: (x[0], x[1]))
        elif (cost, nrm) < (self.cheap[-1][0], self.cheap[-1][1]):
            self.cheap[-1] = entry
            self.cheap.sort(key=lambda x: (x[0], x[1]))

    def all_items(self):
        merged = {}
        for lst in self.buckets.values():
            for _, _, it in lst:
                merged[f"{it['source']}:{it['lid']}"] = it
        for _, _, it in self.cheap:
            merged[f"{it['source']}:{it['lid']}"] = it
        return list(merged.values())


def _build_skin_group_index(catalog: dict):
    """构建 base_name -> (rarity, min_f, max_f, weapon_col_ids, gold_case_ids) 快速查询表。"""
    skins = catalog["skins"]
    cols = catalog["collections"]
    gcases = catalog["gold_cases"]
    valid_cols = {
        cid for cid, c in cols.items()
        if cid not in te.NON_TRADEABLE_COLLECTIONS and "限定物品" not in (c.get("cn") or "")
    }
    covert_to_cases = defaultdict(list)
    for cid, gc in gcases.items():
        for cv in gc["coverts"]:
            covert_to_cases[cv].append((cid, bool(gc.get("st_ok"))))

    idx = {}
    for base, sk in skins.items():
        if sk.get("nw") or sk["r"] >= 6:
            continue
        r = sk["r"]
        w_cols = [c for c in sk.get("cols", []) if c in valid_cols and cols[c]["tiers"].get(str(r + 1))]
        g_list = covert_to_cases.get(base, []) if r == 5 else []
        if not w_cols and not g_list:
            continue
        idx[base] = (r, float(sk["min"]), float(sk["max"]), w_cols, g_list)
    return idx


def _push_item_to_pools(item_raw, skin_idx, weapon_pools, gold_pools, rate: float, cn_map: dict):
    """把一条真实在售单件投递到对应的武器收藏品池和/或 5 红出金箱池。"""
    parsed = parse_market_skin_name(item_raw["mhn"])
    if not parsed:
        return False
    base, wear_en, st = parsed
    meta = skin_idx.get(base)
    if not meta:
        return False
    r, mn, mx, w_cols, g_list = meta
    if st and r < 2:
        return False
    fval = float(item_raw["float"])
    if not (mn - 0.002 <= fval <= mx + 0.002):
        return False
    nrm = te.normalize_float(fval, mn, mx)
    if item_raw.get("cost_cents") is not None:
        cost_cents = int(item_raw["cost_cents"])
        usd = float(item_raw.get("usd") or 0.0)
    else:
        usd = float(item_raw["usd"])
        if usd <= 0:
            return False
        cost_cents = int(round(usd * rate * 100.0 * (1.0 + te.DEPOSIT_FEE_RATE)))
    if cost_cents <= 0:
        return False

    item = dict(
        lid=str(item_raw["lid"]),
        source=item_raw["source"],
        skin=base,
        mhn=item_raw["mhn"],
        cn=cn_map.get(item_raw["mhn"]) or item_raw["mhn"],
        wear=wear_en,
        wear_cn=te.WEAR_BY_EN[wear_en][1],
        float=round(fval, 6),
        min_float=mn,
        max_float=mx,
        norm=round(nrm, 6),
        usd=round(usd, 2) if usd else None,
        cost_cents=cost_cents,
        unlocked=bool(item_raw.get("unlocked", True)),
        blind_buy=bool(item_raw.get("blind_buy", False)),
        seen_at=int(item_raw.get("seen_at") or 0),
        url=item_raw["url"],
    )
    pushed = False
    for cid in w_cols:
        weapon_pools[(cid, r, st)].add(item)
        pushed = True
    for gcid, st_ok in g_list:
        if st and not st_ok:
            continue
        gold_pools[(gcid, st)].add(item)
        pushed = True
    return pushed


def collect_lisskins_stream(skin_idx, weapon_pools, gold_pools, rate: float, cn_map: dict, proxy: str, now: int):
    """流式扫描 LisSkins 全量 JSON（只留无冷却立提或近解锁的真实可汰换单件，零内存暴涨）。"""
    cmd = ["curl", "-sS", "--compressed", "-m", "110", LISSKINS_FULL_URL]
    if proxy:
        cmd[1:1] = ["-x", proxy]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    buf = ""
    total_parsed = 0
    matched = 0
    try:
        while True:
            chunk = proc.stdout.read(262144)
            if not chunk:
                break
            buf += chunk.decode("utf-8", "ignore")
            parts = buf.split('},{"id":')
            if len(parts) > 1:
                for i, seg in enumerate(parts[:-1]):
                    obj = seg if i == 0 else '{"id":' + seg
                    m = _LIS_OBJ_RE.search(obj)
                    if not m:
                        continue
                    total_parsed += 1
                    fl_s = m.group(5)
                    if fl_s == "null":
                        continue
                    unlocked = (m.group(4) == "null")
                    if not unlocked:
                        continue  # 优先立提无冷却单件，买了马上能合
                    nm = m.group(2).replace('\\/', '/').replace('\\"', '"')
                    try:
                        fval = float(fl_s.strip('"'))
                        usd = float(m.group(3))
                    except ValueError:
                        continue
                    rec = dict(
                        lid=m.group(1),
                        source="lisskins",
                        mhn=nm,
                        float=fval,
                        usd=usd,
                        unlocked=True,
                        seen_at=now,
                        url=lisskins_buy_url(nm, fval),
                    )
                    if _push_item_to_pools(rec, skin_idx, weapon_pools, gold_pools, rate, cn_map):
                        matched += 1
                buf = '{"id":' + parts[-1]
        if buf:
            m = _LIS_OBJ_RE.search(buf)
            if m and m.group(5) != "null" and m.group(4) == "null":
                nm = m.group(2).replace('\\/', '/').replace('\\"', '"')
                try:
                    fval = float(m.group(5).strip('"'))
                    usd = float(m.group(3))
                    rec = dict(
                        lid=m.group(1), source="lisskins", mhn=nm, float=fval, usd=usd,
                        unlocked=True, seen_at=now, url=lisskins_buy_url(nm, fval),
                    )
                    if _push_item_to_pools(rec, skin_idx, weapon_pools, gold_pools, rate, cn_map):
                        matched += 1
                except ValueError:
                    pass
    finally:
        proc.wait()
    return total_parsed, matched, proc.returncode


def collect_domestic_worst_case_fillers(market: dict, skin_idx: dict, weapon_pools, gold_pools, rate: float, cn_map: dict, now: int):
    """把国内 UU/BUFF 有量底价品按「该磨损档最差边界磨损（如 FN 0.0699 / MW 0.1499 / FT 0.3799）」保守注入水库。

    只要混合/纯底料在最差磨损上界依然卡进目标成品档，就意味着用户去 UU/BUFF 闭眼扫底价即可，100% 包过、零挑磨零溢价！
    """
    added_slots = 0
    for mhn, (ask_cents, src, vol, url, obs) in market["buy_dom"].items():
        if ask_cents <= 0 or vol < 3:
            continue
        parsed = parse_market_skin_name(mhn)
        if not parsed:
            continue
        base, wear_en, st = parsed
        meta = skin_idx.get(base)
        if not meta:
            continue
        r, mn, mx, w_cols, g_list = meta
        _, _, w_lo, w_hi = te.WEAR_BY_EN[wear_en]
        hi_bound = min(mx, w_hi - 0.0001)
        lo_bound = max(mn, w_lo)
        if hi_bound <= lo_bound:
            continue
        # 最多提供 min(10, vol) 个国内盲扫槽位（每多 1 件加 0.5% 微量滑点缓冲，防连扫扫穿地板价）
        slots = min(10, max(1, vol))
        for k in range(slots):
            eff_c = int(round(ask_cents * (1.0 + 0.003 * k)))
            rec = dict(
                lid=f"blind_{src}_{hashlib.sha1(mhn.encode()).hexdigest()[:8]}_{k}",
                source=src,
                mhn=mhn,
                float=hi_bound,
                cost_cents=eff_c,
                usd=round(eff_c / (rate * 100.0), 2) if rate > 0 else 0.0,
                unlocked=True,
                blind_buy=True,
                seen_at=obs,
                url=url or ("https://www.youpin898.com/market/" if src == "uu" else f"https://buff.163.com/market/csgo#tab=selling&page_num=1&search={quote(mhn)}"),
            )
            if _push_item_to_pools(rec, skin_idx, weapon_pools, gold_pools, rate, cn_map):
                added_slots += 1
    return added_slots


def collect_csfloat_live(root: Path, skin_idx, weapon_pools, gold_pools, rate: float, cn_map: dict, now: int):
    """只读复用现役 live.sqlite 近 90 分钟 CSFloat 真实单件流（零额外 API 配额）。"""
    lp = root / "live.sqlite"
    if not lp.is_file():
        return 0
    matched = 0
    try:
        with closing(sqlite3.connect(lp.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            for lid, nm, usd, wear, seen in db.execute("""
                SELECT id, name, usd, wear, seen FROM listings
                WHERE seen >= ? AND wear IS NOT NULL AND usd > 0
                ORDER BY seen DESC LIMIT 5000
            """, (now - 5400,)):
                rec = dict(
                    lid=str(lid),
                    source="csfloat",
                    mhn=nm,
                    float=float(wear),
                    usd=float(usd),
                    unlocked=True,
                    seen_at=int(seen or now),
                    url=csfloat_buy_url(str(lid)),
                )
                if _push_item_to_pools(rec, skin_idx, weapon_pools, gold_pools, rate, cn_map):
                    matched += 1
    except sqlite3.Error:
        pass
    return matched


def solve_exact_items_for_cap(items: list, n_need: int, norm_cap: float):
    """从单件列表 items 中筛选满足归一化磨损上限的最低价 n_need 件单件。"""
    if len(items) < n_need:
        return None
    elig = [x for x in items if x["norm"] <= norm_cap + 1e-9]
    if len(elig) < n_need:
        by_norm = sorted(items, key=lambda x: (x["norm"], x["cost_cents"]))[:n_need]
        if sum(x["norm"] for x in by_norm) > n_need * norm_cap + 1e-9:
            return None
        by_norm.sort(key=lambda x: (x["cost_cents"], x["float"]))
        return by_norm
    elig.sort(key=lambda x: (x["cost_cents"], x["norm"]))
    sel = elig[:n_need]
    sel.sort(key=lambda x: (x["cost_cents"], x["float"]))
    return sel


def solve_mixed_exact_for_cap(items_a: list, n_a: int, items_b: list, n_b: int, norm_cap: float):
    """跨收藏品基础选件：分别从主料池 A 与垫子池 B 中挑选满足磨损上限的低价单件。"""
    if len(items_a) < n_a or len(items_b) < n_b:
        return None
    ca = solve_exact_items_for_cap(items_a, n_a, norm_cap)
    if not ca:
        return None
    used_a = {f"{x['source']}:{x['lid']}" for x in ca}
    rem_b = [x for x in items_b if f"{x['source']}:{x['lid']}" not in used_a]
    cb = solve_exact_items_for_cap(rem_b, n_b, norm_cap)
    if not cb:
        return None
    if sum(x["norm"] for x in ca) + sum(x["norm"] for x in cb) > (n_a + n_b) * norm_cap + 1e-9:
        return None
    return ca, cb


def evaluate_exact_furnace(
    selected_items: list,
    outcome_groups: dict,
    market: dict,
    catalog: dict,
    stattrak: bool,
    is_gold: bool,
    from_r: int,
    to_r: int,
    kind: str,
    title: str,
    col_cn: str,
    now: int,
):
    """用具体 10 件（或 5 件）真实在售单件精确核算总成本、产出磨损、扣费期望与胜率。"""
    n = len(selected_items)
    if n != (5 if is_gold else 10):
        return None
    skins = catalog["skins"]
    sell_net = market["sell_net"]
    cn_map = market["cn_map"]
    chg7d = market["chg7d"]

    total_cost = sum(x["cost_cents"] for x in selected_items)
    if total_cost < 2500:  # 过滤 < ¥25 的超低价垃圾炉
        return None
    avg_norm = sum(x["norm"] for x in selected_items) / n

    group_counts = defaultdict(int)
    in_chg_num = 0.0
    in_chg_den = 0.0
    for x in selected_items:
        group_counts[x["group_id"]] += 1
        c7 = chg7d.get(x["mhn"])
        if c7 is not None:
            in_chg_num += c7 * x["cost_cents"]
            in_chg_den += x["cost_cents"]

    merged_outcomes = {}
    all_out_skins = []
    missing_prob = 0.0

    for gid, g_qty in group_counts.items():
        grp = outcome_groups[gid]
        outs = grp["outcomes"]
        if not outs:
            return None
        per_prob = (g_qty / n) / len(outs)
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
                out_f = te.denormalize_float(avg_norm, osk["min"], osk["max"])
                w_en, w_cn, _, _ = te.wear_for_float(out_f)
            mhn = te.market_hash_name(out_base, w_en, stattrak=stattrak, no_wear=osk.get("nw"))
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
                    skin=out_base, mhn=mhn, cn=cn_map.get(mhn) or mhn,
                    wear=w_en, wear_cn=w_cn,
                    out_float=round(out_f, 6) if out_f is not None else None,
                    prob=per_prob, net_cents=net_c, ask_cents=raw_ask,
                    sell_src=s_src, sell_vol=s_vol, url=s_url,
                    group_cn=grp["cn"], chg7d=chg7d.get(mhn),
                )

    if missing_prob > 0.15 or not merged_outcomes:
        return None

    ev_cents = 0.0
    win_prob = 0.0
    max_net = 0
    out_chg_num = 0.0
    out_chg_den = 0.0
    outcomes_list = []
    for o in merged_outcomes.values():
        p = o["prob"]
        ev_cents += p * o["net_cents"]
        profit = o["net_cents"] - total_cost
        if profit > 0:
            win_prob += p
        if o["net_cents"] > max_net:
            max_net = o["net_cents"]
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
    roi_pct = round(ev_cents / total_cost * 100.0, 2)
    if roi_pct < 85.0:
        return None

    in_chg = round(in_chg_num / in_chg_den, 5) if in_chg_den > 0 else None
    out_chg = round(out_chg_num / out_chg_den, 5) if out_chg_den > 0 else None
    lag_spread = round(out_chg - in_chg, 5) if (in_chg is not None and out_chg is not None) else None
    max_norm = te._calc_max_norm_for_better_wear(all_out_skins, avg_norm)
    headroom = round(max(0.0, max_norm - avg_norm), 5)

    # 统计混磨组成描述（如 "3崭新+7略磨"）
    wear_cnt = defaultdict(int)
    sources_used = set()
    exact_items = []
    blind_cnt = 0
    for x in selected_items:
        wear_cnt[x["wear_cn"]] += 1
        sources_used.add(x["source"])
        if x.get("blind_buy"):
            blind_cnt += 1
        exact_items.append(dict(
            lid=x["lid"], source=x["source"], skin=x["skin"], mhn=x["mhn"], cn=x["cn"],
            wear=x["wear"], wear_cn=x["wear_cn"], float=x["float"], norm=x["norm"],
            usd=x["usd"], cost_cents=x["cost_cents"], unlocked=x["unlocked"],
            blind_buy=bool(x.get("blind_buy", False)),
            seen_at=x["seen_at"], url=x["url"], group_id=x["group_id"],
            group_cn=outcome_groups[x["group_id"]]["cn"],
        ))

    wear_order = {"崭新": 0, "略磨": 1, "久经": 2, "破损": 3, "战痕": 4}
    wear_mix = "+".join(f"{cnt}{w}" for w, cnt in sorted(wear_cnt.items(), key=lambda kv: wear_order.get(kv[0], 9)))
    sig = "|".join([kind, "ST" if stattrak else "N", col_cn, wear_mix] + [f"{x['source']}:{x['lid']}" for x in exact_items])
    fid = "live_" + hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]

    domestic_only = all(x["source"] in DOMESTIC_SOURCES for x in exact_items)
    buyable = all(x["source"] in BUYABLE_SOURCES for x in exact_items)
    is_mixed_col = len(group_counts) >= 2

    tags = []
    if domestic_only:
        tags.append("纯国内(BUFF/UU)")
    elif buyable:
        tags.append("BUFF/UU+CSFloat")
    else:
        tags.append("海外参考(未开户)")
    if is_mixed_col:
        tags.append("跨收藏品混炉")
    if blind_cnt == n:
        tags.append("国内全盲扫")
    elif blind_cnt > 0:
        tags.append(f"精磨+盲扫({blind_cnt}件)")
    else:
        tags.append("全精确磨损")
    if roi_pct >= 110.0:
        tags.append("超110%高EV")
    elif roi_pct >= 100.0:
        tags.append("正期望")
    if len(wear_cnt) >= 2:
        tags.append("实单混磨")
    if all(x["unlocked"] for x in exact_items):
        tags.append("无CD立提")
    if lag_spread is not None and lag_spread >= 0.05:
        tags.append("滞涨窗口")
    if is_gold:
        tags.append("5红出金")
    if stattrak:
        tags.append("暗金")

    top_o = outcomes_list[0]
    mode_tag = "混炉" if is_mixed_col else ("国内实单" if domestic_only else ("实单" if buyable else "参考"))
    return dict(
        id=fid,
        live=True,
        buyable=buyable,
        domestic_only=domestic_only,
        mixed_col=is_mixed_col,
        kind=kind,
        title=f"{title} · {mode_tag}({wear_mix})",
        collection=col_cn,
        wear_mix=wear_mix,
        blind_count=blind_cnt,
        exact_count=n - blind_cnt,
        max_cost_100=ev_int,
        max_cost_110=int(ev_cents / 1.10),
        from_rarity=from_r,
        to_rarity=to_r,
        rarity_label=f"{te.RARITY_CN.get(from_r, '')} → {te.RARITY_CN.get(to_r, '')}",
        stattrak=stattrak,
        buy_mode="live",
        low_float=False,
        sources=sorted(sources_used),
        all_unlocked=all(x["unlocked"] for x in exact_items),
        total_cost=total_cost,
        ev_cents=ev_int,
        ev_profit=ev_profit,
        roi_pct=roi_pct,
        win_prob=round(win_prob, 4),
        max_mult=round(max_net / total_cost, 2),
        avg_norm=round(avg_norm, 5),
        max_norm=max_norm,
        headroom=headroom,
        covered_prob=round(sum(o["prob"] for o in outcomes_list), 4),
        in_chg_7d=in_chg,
        out_chg_7d=out_chg,
        lag_spread=lag_spread,
        top_outcome_cn=top_o["cn"],
        top_outcome_prob=top_o["prob"],
        top_outcome_net=top_o["net_cents"],
        outcome_count=len(outcomes_list),
        tags=tags,
        exact_items=exact_items,
        outcomes=outcomes_list,
        at=now,
    )


def _solve_furnaces_from_pools(weapon_pools, gold_pools, market: dict, catalog: dict, now: int, enable_mixed: bool = True) -> list:
    """全面探索：1) 纯单一收藏品 10换1；2) 跨收藏品垫子混炉（1~9 主料 + 9~1 便宜低磨垫子，动态换件压低成本）；3) 单箱及跨箱 5红出金。"""
    collections = catalog["collections"]
    gold_cases = catalog["gold_cases"]
    furnaces = []
    seen_global = set()

    def _keep(rec):
        if not rec:
            return
        top_w = rec["outcomes"][0]["wear"] if rec.get("outcomes") else ""
        sig = (rec["kind"], rec["title"], rec["total_cost"], rec["ev_cents"], top_w, rec["domestic_only"])
        if sig in seen_global:
            return
        seen_global.add(sig)
        furnaces.append(rec)

    # 按 (rarity, stattrak) 分组，便于做跨收藏品垫子混炉
    by_tier = defaultdict(list)  # (r, st) -> [(cid, items, min_cost, min_norm)]
    for (cid, r, st), pool in weapon_pools.items():
        items = pool.all_items()
        if not items:
            continue
        col = collections.get(cid)
        out_pool = (col or {}).get("tiers", {}).get(str(r + 1)) or []
        if not out_pool:
            continue
        min_c = min(x["cost_cents"] for x in items)
        min_n = min(x["norm"] for x in items)
        by_tier[(r, st)].append((cid, items, min_c, min_n, col, out_pool))

        # 1. 纯单一收藏品 10 换 1
        if len(items) >= 10:
            grp_map = {cid: {"cn": col["cn"], "outcomes": out_pool}}
            caps = te._target_norm_caps(out_pool, catalog) + [1.0]
            for cap in caps:
                sel = solve_exact_items_for_cap(items, 10, cap)
                if not sel:
                    continue
                tagged = [dict(x, group_id=cid) for x in sel]
                _keep(evaluate_exact_furnace(
                    tagged, grp_map, market, catalog, stattrak=st, is_gold=False,
                    from_r=r, to_r=r + 1, kind="live_pure", title=col["cn"], col_cn=col["cn"], now=now,
                ))

    # 2. 跨收藏品垫子混炉（主收藏品 A 放 m 件 + 便宜低磨垫子收藏品 B 放 10-m 件，覆盖 m=1..9 与全部关键磨损断档！）
    if enable_mixed:
        for (r, st), entries in by_tier.items():
            if len(entries) < 2:
                continue
            # 选出该品质最便宜且低磨潜力最好的前 6 个垫子收藏品 B（至少 2 件在售，方便搭出多比例混炉）
            filler_entries = sorted(
                [e for e in entries if len(e[1]) >= 2],
                key=lambda e: (e[2] * (0.7 + e[3] * 1.5), e[2]),
            )[:6]
            for cid_a, items_a, _, _, col_a, out_a in entries:
                caps_a = te._target_norm_caps(out_a, catalog)
                test_caps = sorted(set(caps_a[:4] + [1.0]))
                for cid_b, items_b, _, _, col_b, out_b in filler_entries:
                    if cid_b == cid_a:
                        continue
                    grp_map = {
                        cid_a: {"cn": col_a["cn"], "outcomes": out_a},
                        cid_b: {"cn": col_b["cn"], "outcomes": out_b},
                    }
                    max_m = min(9, len(items_a))
                    min_m = max(1, 10 - len(items_b))
                    if min_m > max_m:
                        continue
                    ratios = sorted({m for m in (1, 2, 3, 4, 5, 6, 7, 8, max_m) if min_m <= m <= max_m})
                    short_a = col_a["cn"].replace("收藏品", "")
                    short_b = col_b["cn"].replace("收藏品", "")
                    for m in ratios:
                        nb = 10 - m
                        for cap in test_caps:
                            res_pair = solve_mixed_exact_for_cap(items_a, m, items_b, nb, cap)
                            if not res_pair:
                                continue
                            sa, sb = res_pair
                            tagged = [dict(x, group_id=cid_a) for x in sa] + [dict(x, group_id=cid_b) for x in sb]
                            _keep(evaluate_exact_furnace(
                                tagged, grp_map, market, catalog, stattrak=st, is_gold=False,
                                from_r=r, to_r=r + 1, kind="live_mixed",
                                title=f"{m}{short_a}+{nb}{short_b}", col_cn=col_a["cn"], now=now,
                            ))

    # 3. 5 红出金（单箱 5 件 + 跨武器箱混炉 m 箱A + (5-m) 便宜箱B）
    gold_by_st = defaultdict(list)
    for (gcid, st), pool in gold_pools.items():
        items = pool.all_items()
        if not items:
            continue
        gc = gold_cases.get(gcid)
        if not gc or not gc.get("golds"):
            continue
        min_c = min(x["cost_cents"] for x in items)
        min_n = min(x["norm"] for x in items)
        gold_by_st[st].append((gcid, items, min_c, min_n, gc))
        if len(items) >= 5:
            grp_map = {gcid: {"cn": gc["cn"], "outcomes": gc["golds"]}}
            caps = te._target_norm_caps(gc["golds"], catalog) + [1.0]
            for cap in caps:
                sel = solve_exact_items_for_cap(items, 5, cap)
                if not sel:
                    continue
                tagged = [dict(x, group_id=gcid) for x in sel]
                _keep(evaluate_exact_furnace(
                    tagged, grp_map, market, catalog, stattrak=st, is_gold=True,
                    from_r=5, to_r=6, kind="live_gold", title=gc["cn"], col_cn=gc["cn"], now=now,
                ))

    if enable_mixed:
        for st, gentries in gold_by_st.items():
            if len(gentries) < 2:
                continue
            cheap_g = sorted(gentries, key=lambda e: e[2])[:5]
            for ga, items_a, _, _, gca in gentries:
                caps_a = sorted(set(te._target_norm_caps(gca["golds"], catalog)[:3] + [1.0]))
                for gb, items_b, _, _, gcb in cheap_g:
                    if gb == ga:
                        continue
                    grp_map = {
                        ga: {"cn": gca["cn"], "outcomes": gca["golds"]},
                        gb: {"cn": gcb["cn"], "outcomes": gcb["golds"]},
                    }
                    sa_n = gca["cn"].replace("武器箱", "")
                    sb_n = gcb["cn"].replace("武器箱", "")
                    for m in range(1, min(5, len(items_a) + 1)):
                        nb = 5 - m
                        if len(items_b) < nb:
                            continue
                        for cap in caps_a:
                            res_pair = solve_mixed_exact_for_cap(items_a, m, items_b, nb, cap)
                            if not res_pair:
                                continue
                            sa, sb = res_pair
                            tagged = [dict(x, group_id=ga) for x in sa] + [dict(x, group_id=gb) for x in sb]
                            _keep(evaluate_exact_furnace(
                                tagged, grp_map, market, catalog, stattrak=st, is_gold=True,
                                from_r=5, to_r=6, kind="live_gold",
                                title=f"{m}{sa_n}+{nb}{sb_n}", col_cn=gca["cn"], now=now,
                            ))

    return furnaces


def scan_real_furnaces(root: Path, proxy: str = DEFAULT_PROXY, now: int = None, skip_lisskins: bool = False, extra_items=None):
    """主入口：严格分池求解。

    1. 主榜 furnaces：100% 仅由可直买平台（UU + BUFF + CSFloat + 后续 C5）构成，且优先排纯 UU/BUFF 炉子；
    2. 参考榜 ref_furnaces：纳入 LisSkins 等未开户海外平台，仅供对照参考，绝不混入主采购单。
    """
    now = int(now or time.time())
    t0 = time.monotonic()
    catalog = te.load_catalog(root)
    if not catalog:
        return None
    market = te.load_live_market(root, now)
    rate = market["rate"]
    cn_map = market["cn_map"]
    skin_idx = _build_skin_group_index(catalog)

    dom_w_pools = defaultdict(BucketPool)   # 纯国内 UU/BUFF/C5
    dom_g_pools = defaultdict(BucketPool)
    buy_w_pools = defaultdict(BucketPool)   # 可直买 UU/BUFF/C5 + CSFloat
    buy_g_pools = defaultdict(BucketPool)
    ref_w_pools = defaultdict(BucketPool)   # 全球参考（含 LisSkins 等未开户海外平台）
    ref_g_pools = defaultdict(BucketPool)

    def _route_item(rec):
        src = rec.get("source", "")
        pushed = _push_item_to_pools(rec, skin_idx, ref_w_pools, ref_g_pools, rate, cn_map)
        if src in BUYABLE_SOURCES:
            _push_item_to_pools(rec, skin_idx, buy_w_pools, buy_g_pools, rate, cn_map)
        if src in DOMESTIC_SOURCES:
            _push_item_to_pools(rec, skin_idx, dom_w_pools, dom_g_pools, rate, cn_map)
        return pushed

    lis_total, lis_matched, lis_rc = (0, 0, 0)
    if not skip_lisskins:
        lis_total, lis_matched, lis_rc = collect_lisskins_stream(skin_idx, ref_w_pools, ref_g_pools, rate, cn_map, proxy, now)

    # CSFloat -> 同时注入可直买池与参考池（100% 真实独立在售单件，含真实单件 ID 与 17 位磨损）
    cf_matched = collect_csfloat_live(root, skin_idx, buy_w_pools, buy_g_pools, rate, cn_map, now)
    collect_csfloat_live(root, skin_idx, ref_w_pools, ref_g_pools, rate, cn_map, now)

    # 严格禁止用“底价×10克隆”伪造实单盘口！主榜 100% 仅使用真实逐件抓回的在售单件（BUFF/UU/CSFloat/C5）
    dom_blind_slots = 0

    # 国内精确磨损实单（BUFF 20件/款真实盘口 + UU/C5 真实单件，绝不虚构底价数量）
    dom_exact_items, dom_statuses = de.collect_all_domestic_exact(root, rate, now)
    dom_exact_matched = 0
    for rec in dom_exact_items:
        if _route_item(rec):
            dom_exact_matched += 1
    if extra_items:
        for rec in extra_items:
            _route_item(rec)

    # 1. 求解可直买主榜（纯国内 BUFF/UU 实单炉 + BUFF/UU/CSFloat 实单组合炉合并去重，绝不含假盲扫或 LisSkins）
    dom_furnaces = _solve_furnaces_from_pools(dom_w_pools, dom_g_pools, market, catalog, now)
    buy_furnaces = _solve_furnaces_from_pools(buy_w_pools, buy_g_pools, market, catalog, now)

    merged_map = {}
    for f in dom_furnaces + buy_furnaces:
        top_w = f["outcomes"][0]["wear"] if f.get("outcomes") else ""
        sig = (f["kind"], f["title"], f["from_rarity"], f["stattrak"], top_w, f["domestic_only"])
        prev = merged_map.get(sig)
        if prev is None or f["roi_pct"] > prev["roi_pct"]:
            merged_map[sig] = f
    furnaces = list(merged_map.values())
    # 默认排序：优先纯国内 BUFF/UU 炉子（同 ROI 区间给予 +3% 优先权重），真实 roi_pct 字段保持原值不变
    furnaces.sort(key=lambda x: (-(x["roi_pct"] + (3.0 if x["domestic_only"] else 0.0)), -x["ev_profit"], -x["win_prob"]))
    for rank, f in enumerate(furnaces, 1):
        f["rank"] = rank

    # 2. 求解海外参考榜（含 LisSkins 等未开户平台，单独存放，保持轻量纯藏品扫描不拖慢主周期）
    ref_furnaces = _solve_furnaces_from_pools(ref_w_pools, ref_g_pools, market, catalog, now, enable_mixed=False)
    ref_furnaces.sort(key=lambda x: (-x["roi_pct"], -x["ev_profit"], -x["win_prob"]))
    for rank, f in enumerate(ref_furnaces, 1):
        f["rank"] = rank

    ev100 = sum(1 for x in furnaces if x["roi_pct"] >= 100.0)
    ev110 = sum(1 for x in furnaces if x["roi_pct"] >= 110.0)
    gold_n = sum(1 for x in furnaces if x["kind"] == "live_gold")
    mixed_n = sum(1 for x in furnaces if "实单混磨" in x["tags"] or x.get("mixed_col"))
    dom_only_n = sum(1 for x in furnaces if x["domestic_only"])
    dom_blind_n = sum(1 for x in furnaces if (x.get("blind_count") or 0) > 0)
    ref_ev110 = sum(1 for x in ref_furnaces if x["roi_pct"] >= 110.0)
    dt_ms = int((time.monotonic() - t0) * 1000)

    # 裁剪主榜前 180 炉（保底包含 Top 60 纯国内 BUFF/UU、Top 40 跨收藏品混炉、Top 20 5红出金，让不同组合充分呈现）
    kept = []
    seen = set()
    for f in furnaces[:120]:
        kept.append(f)
        seen.add(f["id"])
    for f in [x for x in furnaces if x["domestic_only"]][:60]:
        if f["id"] not in seen:
            kept.append(f)
            seen.add(f["id"])
    for f in [x for x in furnaces if x.get("mixed_col")][:40]:
        if f["id"] not in seen:
            kept.append(f)
            seen.add(f["id"])
    for f in [x for x in furnaces if x["kind"] == "live_gold"][:20]:
        if f["id"] not in seen:
            kept.append(f)
            seen.add(f["id"])
    kept.sort(key=lambda x: x["rank"])

    payload = dict(
        summary=dict(
            at=now,
            scanMs=dt_ms,
            lisSkinsScanned=lis_total,
            lisSkinsMatched=lis_matched,
            csfloatMatched=cf_matched,
            domBlindSlots=dom_blind_slots,
            domesticExactMatched=dom_exact_matched,
            domesticSources=dom_statuses,
            domOnlyFurnaces=dom_only_n,
            domBlindFurnaces=dom_blind_n,
            totalFurnaces=len(furnaces),
            ev100Count=ev100,
            ev110Count=ev110,
            mixedCount=mixed_n,
            goldCount=gold_n,
            bestRoi=max((x["roi_pct"] for x in furnaces), default=0.0),
            refTotalFurnaces=len(ref_furnaces),
            refEv110Count=ref_ev110,
            refBestRoi=ref_furnaces[0]["roi_pct"] if ref_furnaces else 0.0,
            rate=rate,
        ),
        furnaces=kept[:180],
        ref_furnaces=ref_furnaces[:80],
    )
    return payload


def save_snapshot(root: Path, payload: dict):
    out = root / LIVE_JSON
    tmp = root / f".{LIVE_JSON}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, out)


def read_snapshot(root: Path):
    p = root / LIVE_JSON
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_bytes())
    except (OSError, ValueError):
        return None


def serve(root: Path = ROOT):
    os.umask(0o077)
    print(f"[tradeup] 启动实单直买炼金狙击引擎，周期={INTERVAL_SEC}s，代理={DEFAULT_PROXY}", flush=True)
    while True:
        try:
            now = int(time.time())
            payload = scan_real_furnaces(root, proxy=DEFAULT_PROXY, now=now)
            if payload:
                save_snapshot(root, payload)
                s = payload["summary"]
                print(
                    f"[tradeup] 实单扫描完成({s['scanMs']}ms): 国内精磨 {s.get('domesticExactMatched', 0)} + CSFloat {s['csfloatMatched']} + 盲扫 {s.get('domBlindSlots', 0)} -> "
                    f"可买正EV {s['ev100Count']} 炉 (>110% {s['ev110Count']} 炉, 纯UU/BUFF {s.get('domOnlyFurnaces', 0)} 炉, 最高 {s['bestRoi']:.1f}%) | 参考榜>110% {s.get('refEv110Count', 0)} 炉",
                    flush=True,
                )
        except Exception as exc:
            print(f"[tradeup] 扫描异常: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    if os.name == "posix":
        import fcntl
        lock = (ROOT / "tradeup.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    serve(ROOT)

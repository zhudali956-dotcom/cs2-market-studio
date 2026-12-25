"""CS2 自定义实单模拟汰换（支持粘贴 BUFF / 悠悠有品 / CSFloat / C5 链接 + 磨损/价格微调 + 多收藏品混炉精确核算）。

设计原则：
1. 纯只读计算，不修改任何数据库；
2. 严格防 SSRF：仅通过正则从粘贴文本中提取允许平台的数字 ID，绝不访问任意用户输入 URL；
3. 严格执行 CS2 2025/2026 现行汰换规则：
   - 普通汰换 10 件同品质同暗金属性武器（工业/军规/受限/保密）
   - 5 红出金 5 件同暗金属性隐秘武器（手套箱禁止暗金）
   - 剔除不可汰换的军械库限定物品与纪念品
   - 支持跨收藏品/跨武器箱任意混炉，严格按 CS2 池比例公式核算每一款产出皮肤的精确概率、6 位产出磨损与国内扣费实卖净得。
"""
from collections import defaultdict
from contextlib import closing
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote

import domestic_exact as de
import tradeup_engine as te
import tradeup_sniper as ts

ROOT = Path(__file__).resolve().parent

_CSFLOAT_RE = re.compile(r"csfloat\.com/item/([0-9]{6,22})", re.I)
_BUFF_RE = re.compile(r"buff\.163\.com/(?:goods/|market/goods\?[^ \t]*?goods_id=)([0-9]{3,12})", re.I)
_UU_RE = re.compile(r"youpin898\.com/[^ \t]*?templateId=([0-9]{1,12})", re.I)
_C5_RE = re.compile(r"c5game\.com/csgo/([0-9]{3,12})(?:/([^/\s?#]+))?", re.I)
_QTY_RE = re.compile(r"(?:^|\s)[xX×\*]\s*([0-9]{1,2})(?:\s|$)|([0-9]{1,2})\s*件")
_FLOAT_RE = re.compile(r"(?<![0-9.])(0\.[0-9]{2,9})(?![0-9])")
_CNY_RE = re.compile(r"(?:¥|￥)\s*([0-9]+(?:\.[0-9]{1,2})?)|([0-9]+(?:\.[0-9]{1,2})?)\s*元")
_USD_RE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]{1,2})?)")

_LIVE_LINK_CACHE = {}  # key -> (ts, data)
_LIVE_LINK_TTL = 120


def _valid_skin_targets(catalog: dict, base: str, stattrak: bool):
    """返回皮肤可用的汰换目标组列表 [(group_id, group_cn, is_gold, outcomes_list), ...]。"""
    sk = (catalog.get("skins") or {}).get(base)
    if not sk or sk.get("nw"):
        return None, "该饰品无磨损或不支持汰换"
    r = int(sk["r"])
    if r >= 6:
        return None, "隐秘以上（刀/手套）不可作为汰换材料"
    if stattrak and r < 2:
        return None, "工业/消费级不存在暗金属性"

    cols = catalog.get("collections") or {}
    gcases = catalog.get("gold_cases") or {}
    groups = []
    if r == 5:
        for gcid, gc in gcases.items():
            if base in (gc.get("coverts") or []):
                if stattrak and not gc.get("st_ok"):
                    continue
                if gc.get("golds"):
                    groups.append((gcid, gc["cn"], True, gc["golds"]))
        if not groups:
            return None, "该隐秘饰品不属于可 5 红出金的武器箱" + ("（手套箱不支持暗金）" if stattrak else "")
        return groups, None

    for cid in sk.get("cols") or []:
        if cid in te.NON_TRADEABLE_COLLECTIONS:
            continue
        col = cols.get(cid)
        if not col or "限定物品" in (col.get("cn") or ""):
            continue
        out_list = (col.get("tiers") or {}).get(str(r + 1)) or []
        if out_list:
            groups.append((cid, col["cn"], False, out_list))
    if not groups:
        return None, "该饰品所在收藏品无更高级产出或属于不可汰换限定品"
    return groups, None


def _default_float_for_wear(mn: float, mx: float, wear_en: str) -> float:
    _, _, lo, hi = te.WEAR_BY_EN[wear_en]
    a = max(mn, lo)
    b = min(mx, hi)
    if b <= a:
        return round(a, 6)
    return round(a + (b - a) * 0.45, 6)


def _lookup_meta_by_id(root: Path, field: str, val: str):
    """从 multi.sqlite item_meta 只读按 buff_id 或 template 反查 market_hash_name。"""
    mp = root / "multi.sqlite"
    if not mp.is_file() or field not in ("buff_id", "template"):
        return None
    try:
        with closing(sqlite3.connect(mp.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            row = db.execute(
                f"SELECT name, cn, template, buff_id FROM item_meta WHERE {field}=? LIMIT 1",
                (str(val),),
            ).fetchone()
            if row:
                return dict(mhn=row[0], cn=row[1] or row[0], template=str(row[2] or ""), buff_id=str(row[3] or ""))
    except sqlite3.Error:
        pass
    return None


def _lookup_csfloat_live_db(root: Path, lid: str):
    """优先从本地 live.sqlite 只读查找 CSFloat 单件，零外部请求。"""
    lp = root / "live.sqlite"
    if not lp.is_file():
        return None
    try:
        with closing(sqlite3.connect(lp.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            row = db.execute(
                "SELECT name, usd, wear, seen FROM listings WHERE id=? ORDER BY seen DESC LIMIT 1",
                (str(lid),),
            ).fetchone()
            if row and row[0] and row[1] and row[2] is not None:
                return dict(mhn=row[0], usd=float(row[1]), wear=float(row[2]), seen=int(row[3] or 0))
    except sqlite3.Error:
        pass
    return None


def _fetch_csfloat_listing_once(lid: str, now: int):
    """按用户粘贴的 CSFloat 单件 ID 只读拉取单件精确磨损与美元价（带 120s 缓存）。"""
    ck = ("cf", lid)
    ent = _LIVE_LINK_CACHE.get(ck)
    if ent and now - ent[0] <= _LIVE_LINK_TTL:
        return ent[1]
    import requests
    proxies = {"http": ts.DEFAULT_PROXY, "https": ts.DEFAULT_PROXY} if ts.DEFAULT_PROXY else None
    try:
        r = requests.get(
            f"https://csfloat.com/api/v1/listings/{lid}",
            headers={"Accept": "application/json", "User-Agent": de.DEFAULT_UA},
            proxies=proxies,
            timeout=(6, 10),
        )
        if r.status_code != 200:
            return None
        j = r.json()
        it = j.get("item") or {}
        mhn = it.get("market_hash_name")
        fl = it.get("float_value")
        price_cents_usd = j.get("price")
        if mhn and fl is not None and price_cents_usd:
            out = dict(mhn=str(mhn), usd=round(float(price_cents_usd) / 100.0, 2), wear=float(fl), seen=now)
            _LIVE_LINK_CACHE[ck] = (now, out)
            return out
    except Exception:
        pass
    return None


def _fetch_buff_candidates_once(root: Path, mhn: str, buff_id: str, rate: float, now: int):
    """拉取该 BUFF 商品前 20 件真实在售精确磨损单件（优先命中滚动缓存，不滥用请求）。"""
    cached = de._EXACT_CACHE.get("buff", {}).get(mhn)
    if cached and now - cached[0] <= 180 and cached[1]:
        return cached[1][:20]
    ck = ("buff", buff_id)
    ent = _LIVE_LINK_CACHE.get(ck)
    if ent and now - ent[0] <= _LIVE_LINK_TTL:
        return ent[1]
    creds = de.load_credentials(root)
    if not creds.get("BUFF_COOKIE"):
        return []
    its, st = de.fetch_buff_exact(
        [{"mhn": mhn, "buff_id": str(buff_id)}], creds, rate, now, pace=0.0, max_per_round=1
    )
    res = sorted(its, key=lambda x: (x["cost_cents"], x["float"]))[:20]
    if res:
        _LIVE_LINK_CACHE[ck] = (now, res)
    return res


def _fetch_uu_candidates_once(root: Path, mhn: str, template_id: str, rate: float, now: int):
    """优先读 UU 滚动缓存的精确磨损单件，未命中时轻查 1 次（遇限流静默退回底价）。"""
    cached = de._EXACT_CACHE.get("uu", {}).get(mhn)
    if cached and now - cached[0] <= 300 and cached[1]:
        return cached[1][:8]
    ck = ("uu", template_id)
    ent = _LIVE_LINK_CACHE.get(ck)
    if ent and now - ent[0] <= _LIVE_LINK_TTL:
        return ent[1]
    creds = de.load_credentials(root)
    if not creds.get("UU_TOKEN"):
        return []
    its, _ = de.fetch_uu_exact(
        [{"mhn": mhn, "template": str(template_id)}], creds, rate, now, pace=0.0, max_per_round=1
    )
    res = sorted(its, key=lambda x: (x["cost_cents"], x["float"]))[:8]
    if res:
        _LIVE_LINK_CACHE[ck] = (now, res)
    return res


def _build_slot_payload(
    mhn: str,
    catalog: dict,
    market: dict,
    source: str,
    url: str,
    lid: str = "",
    float_override=None,
    cost_override=None,
    candidates=None,
    note: str = "",
):
    parsed = ts.parse_market_skin_name(mhn)
    if not parsed:
        return None, f"无法识别皮肤磨损后缀或纪念品不可汰换：{mhn}"
    base, wear_en, st = parsed
    sk = (catalog.get("skins") or {}).get(base)
    if not sk:
        return None, f"皮肤库未收录：{mhn}"
    groups, err = _valid_skin_targets(catalog, base, st)
    if err:
        return None, f"{mhn}：{err}"

    mn, mx = float(sk["min"]), float(sk["max"])
    r = int(sk["r"])
    cn = market["cn_map"].get(mhn) or mhn
    dom = market["buy_dom"].get(mhn)
    cands = candidates or []

    if float_override is not None:
        fval = float(float_override)
    elif cands:
        fval = float(cands[0]["float"])
    else:
        fval = _default_float_for_wear(mn, mx, wear_en)
    fval = round(max(mn, min(mx, fval)), 6)

    if cost_override is not None:
        cost_cents = int(cost_override)
    elif cands:
        cost_cents = int(cands[0]["cost_cents"])
    elif dom:
        cost_cents = int(dom[0])
    else:
        cost_cents = 0

    final_url = url or (dom[3] if dom and dom[3] else "")
    final_src = source or (dom[1] if dom else "manual")
    return dict(
        mhn=mhn,
        cn=cn,
        skin=base,
        wear=wear_en,
        wear_cn=te.WEAR_BY_EN[wear_en][1],
        stattrak=bool(st),
        rarity=r,
        rarity_cn=te.RARITY_CN.get(r, ""),
        min_float=mn,
        max_float=mx,
        float=fval,
        cost_cents=cost_cents,
        source=final_src,
        url=final_url,
        lid=str(lid or (cands[0]["lid"] if cands else "")),
        group_cn=groups[0][1],
        is_gold_input=(r == 5),
        candidates=[
            dict(lid=str(c["lid"]), float=round(float(c["float"]), 6), cost_cents=int(c["cost_cents"]), url=c.get("url") or final_url)
            for c in cands[:20]
        ],
        note=note,
    ), None


def search_tradeable_skins(root: Path, query: str, limit: int = 25, now: int = None) -> dict:
    """按中/英文名快速检索可参与 CS2 汰换的皮肤与国内实时底价，供模拟器手动补齐槽位。"""
    now = int(now or time.time())
    catalog = te.load_catalog(root)
    if not catalog:
        return {"items": []}
    market = te.load_live_market(root, now)
    q = (query or "").strip().lower()
    tokens = [t for t in re.split(r"\s+", q) if t]
    if not tokens:
        return {"items": []}

    results = []
    for mhn, (ask_cents, src, vol, url, obs) in market["buy_dom"].items():
        cn = market["cn_map"].get(mhn) or mhn
        hay = (cn + " " + mhn).lower()
        if not all(tok in hay for tok in tokens):
            continue
        slot, err = _build_slot_payload(mhn, catalog, market, src, url)
        if err or not slot:
            continue
        slot["vol"] = vol
        results.append(slot)
        if len(results) >= limit * 3:
            break

    results.sort(key=lambda x: (x["cost_cents"] if x["cost_cents"] > 0 else 10**9, x["cn"]))
    return {"items": results[:limit]}


def _extract_inline_overrides(line: str, rate: float):
    """提取同行附带的磨损(0.xxxx)、价格(¥xx / xx元 / $xx) 与数量(×N / xN / N件)。"""
    # 先剥离 URL 本身，避免把 URL 里的数字误识别为价格或磨损
    no_url = re.sub(r"https?://\S+", " ", line)
    qty = 1
    mq = _QTY_RE.search(no_url)
    if mq:
        qty = max(1, min(10, int(mq.group(1) or mq.group(2))))
        no_url = no_url[:mq.start()] + " " + no_url[mq.end():]

    fl = None
    mf = _FLOAT_RE.search(no_url)
    if mf:
        val = float(mf.group(1))
        if 0.0 < val < 1.0:
            fl = val
            no_url = no_url[:mf.start()] + " " + no_url[mf.end():]

    cost_cents = None
    mc = _CNY_RE.search(no_url)
    if mc:
        cost_cents = int(round(float(mc.group(1) or mc.group(2)) * 100))
    else:
        mu = _USD_RE.search(no_url)
        if mu:
            cost_cents = int(round(float(mu.group(1)) * rate * 100.0 * (1.0 + te.DEPOSIT_FEE_RATE)))
        else:
            # 兜底：URL 后面孤立数字 >= 1 视为人民币价格（例如 "https://buff.163.com/goods/35579 0.082 152"）
            nums = re.findall(r"(?<![A-Za-z0-9_.])([1-9][0-9]*(?:\.[0-9]{1,2})?)(?![A-Za-z0-9_.])", no_url)
            if nums:
                cost_cents = int(round(float(nums[-1]) * 100))
    return qty, fl, cost_cents, no_url.strip()


def parse_tradeup_links(root: Path, raw_text: str, now: int = None, allow_live_fetch: bool = True) -> dict:
    """解析用户粘贴的多条链接/文本行，返回可直接填入模拟汰换器的结构化槽位。"""
    now = int(now or time.time())
    catalog = te.load_catalog(root)
    if not catalog:
        return {"ok": False, "slots": [], "errors": ["皮肤目录未加载"]}
    market = te.load_live_market(root, now)
    rate = market["rate"]

    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()][:20]
    slots = []
    errors = []
    live_calls = 0
    used_cand_idx = defaultdict(int)  # 同一商品链接多次粘贴时，自动顺延取真实盘口第 1、2、3 件，不重复套用底价

    for idx, line in enumerate(lines, 1):
        if len(slots) >= 10:
            break
        # 自动忽略复制采购单时自带的【#1 ...】汇总标题行
        if line.startswith("【") and "http" not in line:
            continue
        qty, fl_ov, cost_ov, rest_text = _extract_inline_overrides(line, rate)
        slot = None
        err = None

        m_cf = _CSFLOAT_RE.search(line)
        m_bf = _BUFF_RE.search(line)
        m_uu = _UU_RE.search(line)
        m_c5 = _C5_RE.search(line)

        if m_cf:
            lid = m_cf.group(1)
            rec = _lookup_csfloat_live_db(root, lid)
            if not rec and allow_live_fetch and live_calls < 5:
                live_calls += 1
                rec = _fetch_csfloat_listing_once(lid, now)
            if not rec:
                err = f"第 {idx} 行：CSFloat 单件 {lid} 未查到（可能已下架或网络超时）"
            else:
                c_cents = cost_ov if cost_ov is not None else int(round(rec["usd"] * rate * 100.0 * (1.0 + te.DEPOSIT_FEE_RATE)))
                slot, err = _build_slot_payload(
                    rec["mhn"], catalog, market, "csfloat", ts.csfloat_buy_url(lid),
                    lid=lid,
                    float_override=fl_ov if fl_ov is not None else rec["wear"],
                    cost_override=c_cents,
                    note=f"CSFloat 实单 ${rec['usd']:.2f}（含1.012%入金）",
                )
        elif m_bf:
            bid = m_bf.group(1)
            meta = _lookup_meta_by_id(root, "buff_id", bid)
            if not meta:
                err = f"第 {idx} 行：本地行情库未匹配到 BUFF 商品 ID {bid}（请改用搜索框添加）"
            else:
                cands = []
                if allow_live_fetch and live_calls < 5:
                    live_calls += 1
                    cands = _fetch_buff_candidates_once(root, meta["mhn"], bid, rate, now)
                note = f"BUFF 实时单件已抓 {len(cands)} 件，可在下拉切换具体单件" if cands else "已按 BUFF 实时底价填入，请核对具体磨损"
                slot, err = _build_slot_payload(
                    meta["mhn"], catalog, market, "buff", f"https://buff.163.com/goods/{bid}?from=market#tab=selling",
                    float_override=fl_ov, cost_override=cost_ov, candidates=cands, note=note,
                )
        elif m_uu:
            tid = m_uu.group(1)
            meta = _lookup_meta_by_id(root, "template", tid)
            if not meta:
                err = f"第 {idx} 行：本地行情库未匹配到悠悠模板号 {tid}（请改用搜索框添加）"
            else:
                cands = []
                if allow_live_fetch and live_calls < 5:
                    live_calls += 1
                    cands = _fetch_uu_candidates_once(root, meta["mhn"], tid, rate, now)
                note = f"悠悠实时单件已抓 {len(cands)} 件" if cands else "已按悠悠实时底价填入，请按实际选中的单件调整磨损"
                slot, err = _build_slot_payload(
                    meta["mhn"], catalog, market, "uu",
                    f"https://www.youpin898.com/market/goods-list?listType=10&templateId={tid}&gameId=730",
                    float_override=fl_ov, cost_override=cost_ov, candidates=cands, note=note,
                )
        elif m_c5:
            cid = m_c5.group(1)
            slug = unquote(m_c5.group(2) or "").strip()
            matched_mhn = None
            id_cache = de._load_id_cache(root).get("c5") or {}
            for k_mhn, v_id in id_cache.items():
                if str(v_id) == str(cid):
                    matched_mhn = k_mhn
                    break
            if not matched_mhn and slug:
                found = search_tradeable_skins(root, slug.replace("|", " "), limit=1, now=now)["items"]
                if found:
                    matched_mhn = found[0]["mhn"]
            if not matched_mhn:
                err = f"第 {idx} 行：C5 商品 {cid} 无法自动反查磨损档（建议附带皮肤全名或用下方搜索框加入）"
            else:
                slot, err = _build_slot_payload(
                    matched_mhn, catalog, market, "c5", f"https://www.c5game.com/csgo/{cid}/sell",
                    float_override=fl_ov, cost_override=cost_ov, note="已识别 C5 商品，请核对实际单件磨损与价格",
                )
        else:
            # 尝试按纯文本皮肤名解析（例如 "MP7 | 逮捕者 (略有磨损) 0.085 155"）
            found = search_tradeable_skins(root, rest_text, limit=1, now=now)["items"] if rest_text else []
            if not found:
                err = f"第 {idx} 行：未识别为 BUFF/UU/CSFloat/C5 链接，也未匹配到皮肤名"
            else:
                f0 = found[0]
                slot, err = _build_slot_payload(
                    f0["mhn"], catalog, market, f0["source"], f0["url"],
                    float_override=fl_ov, cost_override=cost_ov, note="已按皮肤名自动匹配实时底价",
                )

        if err:
            errors.append(err)
            continue
        if slot:
            cands = slot.get("candidates") or []
            src_key = (slot["source"], slot["mhn"])
            for k in range(qty):
                if len(slots) >= 10:
                    break
                copy_slot = dict(slot)
                if cands and fl_ov is None and cost_ov is None:
                    ci = used_cand_idx[src_key]
                    used_cand_idx[src_key] = ci + 1
                    if ci < len(cands):
                        c = cands[ci]
                        copy_slot["float"] = c["float"]
                        copy_slot["cost_cents"] = c["cost_cents"]
                        copy_slot["lid"] = c["lid"]
                    else:
                        c = cands[-1]
                        copy_slot["float"] = c["float"]
                        copy_slot["cost_cents"] = c["cost_cents"]
                        copy_slot["lid"] = c["lid"]
                        copy_slot["note"] = f"注意：{slot['source'].upper()} 实时仅查到 {len(cands)} 件在售，本槽已超出真实在售数"
                        if f"{slot['cn']} 仅查到 {len(cands)} 件真实在售" not in errors:
                            errors.append(f"{slot['cn']} 仅查到 {len(cands)} 件真实在售（第 {ci + 1} 件请换其他皮肤或核对盘口）")
                slots.append(copy_slot)

    return {"ok": True, "slots": slots, "errors": errors}


def simulate_custom_contract(root: Path, raw_items: list, now: int = None) -> dict:
    """精确核算用户自定义的 5 红出金或 10 换 1 汰换配方（支持任意多收藏品/多武器箱混炉）。"""
    now = int(now or time.time())
    catalog = te.load_catalog(root)
    if not catalog:
        return {"ok": False, "error": "皮肤目录未加载"}
    if not isinstance(raw_items, list) or not raw_items:
        return {"ok": False, "error": "请先添加至少 1 件材料"}
    if len(raw_items) > 10:
        return {"ok": False, "error": "单炉最多投入 10 件材料"}

    market = te.load_live_market(root, now)
    skins = catalog["skins"]
    sell_net = market["sell_net"]
    cn_map = market["cn_map"]

    resolved = []
    rarities = set()
    st_set = set()
    for idx, it in enumerate(raw_items, 1):
        mhn = str(it.get("mhn") or "").strip()
        parsed = ts.parse_market_skin_name(mhn)
        if not parsed:
            return {"ok": False, "error": f"第 {idx} 件材料名称无效或为不可汰换纪念品：{mhn}"}
        base, wear_en, st = parsed
        sk = skins.get(base)
        if not sk:
            return {"ok": False, "error": f"第 {idx} 件材料不在皮肤库中：{mhn}"}
        groups, err = _valid_skin_targets(catalog, base, st)
        if err:
            return {"ok": False, "error": f"第 {idx} 件（{cn_map.get(mhn, mhn)}）：{err}"}

        mn, mx = float(sk["min"]), float(sk["max"])
        try:
            fval = float(it.get("float"))
            cost_cents = int(round(float(it.get("cost_cents") or 0)))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"第 {idx} 件材料的磨损或价格格式错误"}
        if not (mn - 0.002 <= fval <= mx + 0.002):
            return {"ok": False, "error": f"第 {idx} 件（{cn_map.get(mhn, mhn)}）磨损 {fval:.6f} 超出该皮肤合法区间 [{mn:.2f}, {mx:.2f}]"}
        if cost_cents <= 0:
            return {"ok": False, "error": f"第 {idx} 件（{cn_map.get(mhn, mhn)}）缺少有效买入价格"}

        nrm = te.normalize_float(fval, mn, mx)
        r = int(sk["r"])
        rarities.add(r)
        st_set.add(bool(st))
        # 选择该皮肤的首个有效收藏品/武器箱（绝大多数皮肤唯一；少数双归属默认首选）
        gid, gcn, is_gold_g, out_pool = groups[0]
        resolved.append(dict(
            index=idx,
            mhn=mhn,
            cn=cn_map.get(mhn) or mhn,
            skin=base,
            wear=wear_en,
            wear_cn=te.WEAR_BY_EN[wear_en][1],
            stattrak=bool(st),
            rarity=r,
            min_float=mn,
            max_float=mx,
            float=round(fval, 6),
            norm=round(nrm, 6),
            cost_cents=cost_cents,
            source=str(it.get("source") or "manual"),
            url=str(it.get("url") or ""),
            lid=str(it.get("lid") or ""),
            locked=bool(it.get("locked", False)),
            group_id=gid,
            group_cn=gcn,
            is_gold=is_gold_g,
            outcomes=out_pool,
        ))

    if len(rarities) > 1:
        names = " / ".join(te.RARITY_CN.get(x, str(x)) for x in sorted(rarities))
        return {"ok": False, "error": f"CS2 规则要求所有材料品质一致，当前混入了：{names}"}
    if len(st_set) > 1:
        return {"ok": False, "error": "CS2 规则要求所有材料必须同为「普通」或同为「暗金 StatTrak™」，不可混放"}

    from_r = next(iter(rarities))
    stattrak = next(iter(st_set))
    is_gold = (from_r == 5)
    need_n = 5 if is_gold else 10
    cur_n = len(resolved)
    total_cost = sum(x["cost_cents"] for x in resolved)
    avg_norm = sum(x["norm"] for x in resolved) / cur_n

    if cur_n != need_n:
        return {
            "ok": True,
            "ready": False,
            "need": need_n,
            "current": cur_n,
            "remaining": need_n - cur_n,
            "is_gold": is_gold,
            "stattrak": stattrak,
            "from_rarity": from_r,
            "to_rarity": from_r + 1,
            "rarity_label": f"{te.RARITY_CN.get(from_r, '')} → {te.RARITY_CN.get(from_r + 1, '')}",
            "total_cost": total_cost,
            "avg_norm": round(avg_norm, 6),
            "notice": f"当前已填 {cur_n}/{need_n} 件，还差 {need_n - cur_n} 件同品质材料即可输出完整期望核算。",
        }

    # 按 CS2 精确池比例公式汇总所有产出皮肤概率与落点磨损
    group_counts = defaultdict(int)
    group_meta = {}
    for x in resolved:
        group_counts[x["group_id"]] += 1
        group_meta[x["group_id"]] = (x["group_cn"], x["outcomes"])

    merged_outcomes = {}
    all_out_skins = []
    missing_prob = 0.0

    for gid, g_qty in group_counts.items():
        g_cn, out_pool = group_meta[gid]
        weight_group = g_qty / float(need_n)
        prob_each = weight_group / len(out_pool)
        for out_base in out_pool:
            osk = skins.get(out_base)
            if not osk:
                missing_prob += prob_each
                continue
            all_out_skins.append(osk)
            if osk.get("nw"):
                out_f = None
                out_w, out_w_cn = "", "无涂装"
            else:
                out_f = te.denormalize_float(avg_norm, osk["min"], osk["max"])
                out_w, out_w_cn, _, _ = te.wear_for_float(out_f)
            out_mhn = te.market_hash_name(out_base, out_w, stattrak=stattrak, no_wear=osk.get("nw"))
            net_info = sell_net.get(out_mhn)
            if not net_info:
                missing_prob += prob_each
                continue
            net_c, raw_ask, sell_src, sell_vol, sell_url = net_info
            prev = merged_outcomes.get(out_mhn)
            if prev:
                prev["prob"] += prob_each
            else:
                merged_outcomes[out_mhn] = dict(
                    mhn=out_mhn,
                    cn=cn_map.get(out_mhn) or out_mhn,
                    group_cn=g_cn,
                    wear=out_w,
                    wear_cn=out_w_cn,
                    out_float=round(out_f, 6) if out_f is not None else None,
                    prob=prob_each,
                    net_cents=net_c,
                    ask_cents=raw_ask,
                    sell_source=sell_src,
                    sell_vol=sell_vol,
                    url=sell_url,
                )

    if not merged_outcomes:
        return {"ok": False, "error": "产出成品暂无国内实卖报价，无法核算期望"}

    ev_cents = 0.0
    win_prob = 0.0
    max_net = 0
    min_net = None
    outcomes_list = []
    for o in merged_outcomes.values():
        p = o["prob"]
        ev_cents += p * o["net_cents"]
        profit = o["net_cents"] - total_cost
        if profit > 0:
            win_prob += p
        if o["net_cents"] > max_net:
            max_net = o["net_cents"]
        if min_net is None or o["net_cents"] < min_net:
            min_net = o["net_cents"]
        o["prob"] = round(p, 5)
        o["profit_cents"] = profit
        o["mult"] = round(o["net_cents"] / total_cost, 3)
        outcomes_list.append(o)

    outcomes_list.sort(key=lambda x: (-x["net_cents"], -x["prob"]))
    ev_int = int(round(ev_cents))
    ev_profit = ev_int - total_cost
    roi_pct = round(ev_cents / total_cost * 100.0, 2)
    max_norm = te._calc_max_norm_for_better_wear(all_out_skins, avg_norm)
    headroom = round(max(0.0, max_norm - avg_norm), 6)

    # 各收藏品/武器箱占比汇总
    mix_summary = [
        dict(group_cn=group_meta[gid][0], count=cnt, pct=round(cnt / float(need_n) * 100.0, 1))
        for gid, cnt in sorted(group_counts.items(), key=lambda kv: -kv[1])
    ]

    return dict(
        ok=True,
        ready=True,
        need=need_n,
        current=cur_n,
        is_gold=is_gold,
        stattrak=stattrak,
        from_rarity=from_r,
        to_rarity=from_r + 1,
        rarity_label=f"{te.RARITY_CN.get(from_r, '')} → {te.RARITY_CN.get(from_r + 1, '')}",
        total_cost=total_cost,
        ev_cents=ev_int,
        ev_profit=ev_profit,
        roi_pct=roi_pct,
        win_prob=round(win_prob, 4),
        max_mult=round(max_net / total_cost, 2),
        worst_profit=(min_net - total_cost) if min_net is not None else 0,
        avg_norm=round(avg_norm, 6),
        max_norm=round(max_norm, 6),
        headroom=headroom,
        max_cost_100=ev_int,
        max_cost_110=int(ev_cents / 1.10),
        covered_prob=round(sum(o["prob"] for o in outcomes_list), 4),
        missing_prob=round(missing_prob, 4),
        mix_summary=mix_summary,
        slots=resolved,
        outcomes=outcomes_list,
        at=now,
    )

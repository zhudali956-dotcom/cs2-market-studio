"""国内四大平台（悠悠有品 UU / 网易 BUFF / C5GAME / IGXE）实时精确磨损单件热插拔适配器。

架构原则：
1. 绝不盲爬全站：先由炼金引擎从 multi.sqlite 筛出成本红线内、高正期望潜力的前 24 款候选材料，再仅定向查询这 24 款在售单件；
2. 统一热加载凭据文件 domestic_creds.env（600 权限，兼容旧 buff_cookie.env 与环境变量），填哪家自动亮哪家，不重启服务即生效；
3. 严守单平台温和节拍（UU 5s / BUFF 4.5s / IGXE 4.5s / C5 官方 OpenAPI 0.4s），遇 401/403/429 立即停止本轮并回报清晰状态；
4. 四平台并发执行、彼此故障隔离，任何单平台失效或未配置绝不影响其余平台和主站运行。
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

import tradeup_engine as te

ROOT = Path(__file__).resolve().parent
CREDS_FILE = "domestic_creds.env"
LEGACY_BUFF_FILE = "buff_cookie.env"
ID_CACHE_FILE = ".domestic_id_cache.json"
EXACT_POOL_FILE = ".domestic_exact_pool.json"
CACHE_TTL_SEC = 1500  # 25 分钟滚动缓存，3 轮平滑覆盖 96 款（目标收藏品 + 低价低磨垫子 + 5红）= ~1500 件真实单件
_EXACT_CACHE = {"uu": {}, "buff": {}, "c5": {}, "igxe": {}}  # platform -> {mhn: (fetched_at, [items])}
_UU_WAF_UNTIL = 0  # UU 遇到阿里云 WAF 403 时静默冷却 15 分钟，避免无效重试


def clear_exact_cache():
    global _UU_WAF_UNTIL
    _UU_WAF_UNTIL = 0
    for d in _EXACT_CACHE.values():
        d.clear()


def _pick_stale_targets(platform: str, targets: list, now: int, limit: int) -> list:
    """优先查未缓存或缓存最旧的目标，实现多轮平滑轮巡。"""
    p_cache = _EXACT_CACHE.setdefault(platform, {})
    scored = []
    for idx, t in enumerate(targets):
        ent = p_cache.get(t["mhn"])
        ts = ent[0] if ent else 0
        # 未缓存优先级最高，其次按缓存时间从旧到新
        scored.append((0 if ts == 0 else 1, ts, idx, t))
    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [x[3] for x in scored[:limit]]


def _collect_cached_items(platform: str, valid_mhns: set, now: int) -> list:
    """汇总该平台 15 分钟滚动缓存内所有有效单件（自动淘汰过期项）。"""
    p_cache = _EXACT_CACHE.setdefault(platform, {})
    expired = [k for k, (ts, _) in p_cache.items() if now - ts > CACHE_TTL_SEC]
    for k in expired:
        p_cache.pop(k, None)
    out = []
    for mhn, (_, its) in p_cache.items():
        if not valid_mhns or mhn in valid_mhns:
            out.extend(its)
    return out


def save_exact_pool(root: Path, items: list, now: int):
    """原子落盘当前 15 分钟有效精确盘口单件，供网页端自定义模拟汰换零请求共享。"""
    p = root / EXACT_POOL_FILE
    tmp = root / f".{EXACT_POOL_FILE}.tmp"
    try:
        payload = {"at": int(now), "items": items}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def _preload_cache_from_disk(root: Path, now: int):
    """进程重启后若磁盘快照仍在 TTL 内，自动回填内存滚动缓存，避免丢失已抓的数百件真实 BUFF 单件。"""
    if any(_EXACT_CACHE[p] for p in ("buff", "uu", "c5", "igxe")):
        return
    p = root / EXACT_POOL_FILE
    if not p.is_file():
        return
    try:
        d = json.loads(p.read_bytes())
        ts = int(d.get("at") or 0)
        if now - ts > CACHE_TTL_SEC:
            return
        grouped = {}
        for it in d.get("items") or []:
            src = it.get("source")
            mhn = it.get("mhn")
            if src in _EXACT_CACHE and mhn:
                grouped.setdefault((src, mhn), []).append(it)
        for (src, mhn), its in grouped.items():
            _EXACT_CACHE[src][mhn] = (ts, its)
    except (OSError, ValueError):
        pass


def load_exact_pool(root: Path, now: int) -> list:
    """读取跨进程共享的国内真实精确盘口单件（优先合并本进程缓存与磁盘快照）。"""
    merged = {}
    for plat in ("buff", "uu", "c5", "igxe"):
        for it in _collect_cached_items(plat, set(), now):
            merged[f"{it.get('source')}:{it.get('lid')}"] = it
    p = root / EXACT_POOL_FILE
    if p.is_file():
        try:
            d = json.loads(p.read_bytes())
            if isinstance(d, dict) and now - int(d.get("at") or 0) <= CACHE_TTL_SEC:
                for it in d.get("items") or []:
                    key = f"{it.get('source')}:{it.get('lid')}"
                    if key not in merged:
                        merged[key] = it
        except (OSError, ValueError):
            pass
    return list(merged.values())

PLATFORM_LABELS = {
    "uu": "悠悠有品",
    "buff": "网易 BUFF",
    "c5": "C5GAME",
    "igxe": "IGXE",
}

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _parse_env_file(path: Path) -> dict:
    out = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            val = v.strip().strip('"').strip("'")
            if val:
                out[k.strip()] = val
    except OSError:
        pass
    return out


def load_credentials(root: Path = ROOT) -> dict:
    """热加载四平台凭据：优先 domestic_creds.env，其次 buff_cookie.env，最后环境变量。"""
    merged = {}
    for k in ("C5_APP_KEY", "BUFF_COOKIE", "UU_TOKEN", "UU_UK", "UU_DEVICE_ID", "IGXE_COOKIE"):
        v = (os.environ.get(k) or "").strip()
        if v:
            merged[k] = v
    merged.update(_parse_env_file(root / LEGACY_BUFF_FILE))
    merged.update(_parse_env_file(root / CREDS_FILE))
    return merged


def _load_id_cache(root: Path) -> dict:
    p = root / ID_CACHE_FILE
    if not p.is_file():
        return {"c5": {}, "igxe": {}}
    try:
        d = json.loads(p.read_bytes())
        if isinstance(d, dict):
            d.setdefault("c5", {})
            d.setdefault("igxe", {})
            return d
    except (OSError, ValueError):
        pass
    return {"c5": {}, "igxe": {}}


def _save_id_cache(root: Path, cache: dict):
    p = root / ID_CACHE_FILE
    tmp = root / f".{ID_CACHE_FILE}.tmp"
    try:
        tmp.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def pick_hot_targets(root: Path, now: int, max_targets: int = 96) -> list:
    """三路均衡选品（目标收藏品 + 超低价低磨垫子 + 5红隐秘），确保实时盘口既覆盖 20+ 高价值收藏品又有充足便宜低磨垫子做跨收藏品混炉。"""
    catalog = te.load_catalog(root)
    market = te.load_live_market(root, now)
    tu = te.compute_tradeups(root, now, buy_mode="domestic", limit=120)
    wanted = []
    seen = set()

    def _add(mhn: str):
        if mhn in seen or len(wanted) >= max_targets:
            return False
        if mhn not in market["buy_dom"]:
            return False
        seen.add(mhn)
        wanted.append(mhn)
        return True

    cols = (catalog or {}).get("collections") or {}
    gcases = (catalog or {}).get("gold_cases") or {}
    skins_cat = (catalog or {}).get("skins") or {}
    cols_by_cn = {c.get("cn"): c for c in cols.values()}
    gcases_by_cn = {c.get("cn"): c for c in gcases.values()}

    # ── 通道 1：低磨崭新垫子(4款/品质) + 超低价略磨垫子(3款/品质)，兼顾「强压磨损卡崭新」与「极致压成本」──
    for r in (2, 3, 4, 1):
        for w_en, typical_f, quota in (("Factory New", 0.025, 4), ("Minimal Wear", 0.095, 3)):
            filler_cands = []
            for cid, col in cols.items():
                if cid in te.NON_TRADEABLE_COLLECTIONS or "限定物品" in (col.get("cn") or ""):
                    continue
                ins = (col.get("tiers") or {}).get(str(r)) or []
                outs = (col.get("tiers") or {}).get(str(r + 1)) or []
                if not ins or not outs:
                    continue
                for base in ins:
                    sk = skins_cat.get(base)
                    if not sk or sk.get("nw"):
                        continue
                    mhn = te.market_hash_name(base, w_en, stattrak=False)
                    dom = market["buy_dom"].get(mhn)
                    if not dom or dom[0] <= 0 or dom[2] < 12:
                        continue
                    est_norm = te.normalize_float(max(float(sk["min"]), min(float(sk["max"]), typical_f)), float(sk["min"]), float(sk["max"]))
                    score = dom[0] * (0.6 + est_norm * 3.0)
                    filler_cands.append((score, cid, mhn))
            filler_cands.sort(key=lambda x: x[0])
            picked_w = 0
            used_cids = set()
            for _, cid, mhn in filler_cands:
                if picked_w >= quota:
                    break
                if cid in used_cids and picked_w < quota - 1:
                    continue
                if _add(mhn):
                    used_cids.add(cid)
                    picked_w += 1

    # ── 通道 2：高价值目标收藏品（覆盖前 24 个不同收藏品/品质组，每组只取最便宜的 2~3 款，避免扎堆 6 个收藏品）──
    seen_groups = set()
    for f in (tu or {}).get("furnaces") or []:
        if len(wanted) >= max_targets - 14:
            break
        if f["roi_pct"] < 84.0 and not (f.get("lag_spread") and f["lag_spread"] >= 0.04):
            continue
        col_cn = f.get("collection") or ""
        from_r = int(f.get("from_rarity") or 0)
        st = bool(f.get("stattrak"))
        gkey = (f.get("kind") == "gold", col_cn, from_r, st)
        if gkey in seen_groups:
            continue
        seen_groups.add(gkey)

        added_in_group = 0
        for inp in f.get("inputs") or []:
            if added_in_group >= 2:
                break
            if _add(inp["mhn"]):
                added_in_group += 1

        base_pool = []
        if f.get("kind") == "gold" and col_cn in gcases_by_cn:
            base_pool = list(gcases_by_cn[col_cn].get("coverts") or [])
        elif col_cn in cols_by_cn:
            base_pool = list((cols_by_cn[col_cn].get("tiers") or {}).get(str(from_r)) or [])
        cands = []
        for base in base_pool:
            sk = skins_cat.get(base)
            if not sk or sk.get("nw"):
                continue
            for w_en in ("Factory New", "Minimal Wear", "Field-Tested"):
                mhn = te.market_hash_name(base, w_en, stattrak=st)
                dom = market["buy_dom"].get(mhn)
                if dom and dom[0] > 0 and dom[2] >= 2:
                    cands.append((dom[0], mhn))
        cands.sort(key=lambda x: x[0])
        for _, mhn in cands:
            if added_in_group >= 3:
                break
            if _add(mhn):
                added_in_group += 1

    # ── 通道 3：5 红出金热门箱子便宜隐秘红（填满剩余配额，支持 5 红跨箱混炉）──
    red_cands = []
    for gcid, gc in gcases.items():
        for base in gc.get("coverts") or []:
            sk = skins_cat.get(base)
            if not sk or sk.get("nw"):
                continue
            for w_en in ("Field-Tested", "Minimal Wear", "Factory New"):
                mhn = te.market_hash_name(base, w_en, stattrak=False)
                dom = market["buy_dom"].get(mhn)
                if dom and dom[0] > 0 and dom[2] >= 5:
                    red_cands.append((dom[0], mhn))
    red_cands.sort(key=lambda x: x[0])
    for _, mhn in red_cands:
        if len(wanted) >= max_targets:
            break
        _add(mhn)

    if not wanted:
        return []

    meta_map = {}
    mp = root / "multi.sqlite"
    if mp.is_file():
        try:
            with closing(sqlite3.connect(mp.as_uri() + "?mode=ro", uri=True, timeout=2)) as mdb:
                for mhn in wanted:
                    row = mdb.execute(
                        "SELECT template, buff_id, cn FROM item_meta WHERE name=?", (mhn,)
                    ).fetchone()
                    if row:
                        meta_map[mhn] = (str(row[0] or ""), str(row[1] or ""), str(row[2] or mhn))
        except sqlite3.Error:
            pass

    targets = []
    for mhn in wanted:
        tid, bid, cn = meta_map.get(mhn, ("", "", mhn))
        targets.append(dict(mhn=mhn, cn=cn, template=tid, buff_id=bid))
    return targets


# ─────────────────────── 各平台单件解析函数（纯函数便于单元测试） ───────────────────────

def parse_buff_sell_orders(mhn: str, buff_id: str, payload: dict, rate: float, now: int) -> list:
    if not isinstance(payload, dict) or payload.get("code") != "OK":
        return []
    out = []
    for it in (payload.get("data") or {}).get("items") or []:
        pw = (it.get("asset_info") or {}).get("paintwear")
        pr = it.get("price")
        oid = it.get("id")
        if pw in (None, "") or pr in (None, "") or not oid:
            continue
        try:
            fval = float(pw)
            c_cents = int(round(float(pr) * 100))
        except (TypeError, ValueError):
            continue
        if c_cents <= 0 or not (0.0 <= fval <= 1.0):
            continue
        out.append(dict(
            lid=str(oid),
            source="buff",
            mhn=mhn,
            float=fval,
            cost_cents=c_cents,
            usd=round(c_cents / (rate * 100.0), 2) if rate > 0 else 0.0,
            unlocked=True,
            blind_buy=False,
            seen_at=now,
            url=f"https://buff.163.com/goods/{buff_id}?from=market#tab=selling",
        ))
    return out


def parse_uu_sell_orders(mhn: str, template_id: str, payload: dict, rate: float, now: int) -> list:
    if not isinstance(payload, dict) or payload.get("Code", payload.get("code")) != 0:
        return []
    rows = payload.get("Data") or payload.get("data") or []
    if isinstance(rows, dict):
        rows = rows.get("commodityList") or rows.get("list") or []
    out = []
    for it in rows or []:
        ab = it.get("abrade")
        pr = it.get("price")
        oid = it.get("id") or it.get("commodityId")
        if ab in (None, "") or pr in (None, "") or not oid:
            continue
        try:
            fval = float(ab)
            c_cents = int(round(float(pr) * 100))
        except (TypeError, ValueError):
            continue
        if c_cents <= 0 or not (0.0 <= fval <= 1.0):
            continue
        out.append(dict(
            lid=str(oid),
            source="uu",
            mhn=mhn,
            float=fval,
            cost_cents=c_cents,
            usd=round(c_cents / (rate * 100.0), 2) if rate > 0 else 0.0,
            unlocked=True,
            blind_buy=False,
            seen_at=now,
            url=f"https://www.youpin898.com/market/goods-list?listType=10&templateId={template_id}&gameId=730",
        ))
    return out


def parse_c5_sell_orders(mhn: str, item_id: str, payload: dict, rate: float, now: int) -> list:
    if not isinstance(payload, dict) or not payload.get("success", True):
        return []
    data = payload.get("data")
    rows = data.get("list") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    out = []
    for it in rows or []:
        ai = it.get("assetInfo") or it.get("itemInfo") or {}
        wear = it.get("wear") or it.get("paintwear") or ai.get("wear") or ai.get("floatValue")
        pr = it.get("price") or it.get("cnyPrice")
        oid = it.get("id") or it.get("productId")
        if wear in (None, "") or pr in (None, "") or not oid:
            continue
        try:
            fval = float(wear)
            c_cents = int(round(float(pr) * 100))
        except (TypeError, ValueError):
            continue
        if c_cents <= 0 or not (0.0 <= fval <= 1.0):
            continue
        url = (
            f"https://www.c5game.com/csgo/{item_id}/sell"
            if item_id
            else f"https://www.c5game.com/csgo?keyword={quote(mhn)}"
        )
        out.append(dict(
            lid=str(oid),
            source="c5",
            mhn=mhn,
            float=fval,
            cost_cents=c_cents,
            usd=round(c_cents / (rate * 100.0), 2) if rate > 0 else 0.0,
            unlocked=True,
            blind_buy=False,
            seen_at=now,
            url=url,
        ))
    return out


def parse_igxe_sell_orders(mhn: str, pid: str, payload: dict, rate: float, now: int) -> list:
    if not isinstance(payload, dict) or payload.get("code") == 401 or payload.get("succ") is False:
        return []
    out = []
    for it in payload.get("d_list") or []:
        wear = it.get("exterior_wear")
        pr = it.get("unit_price")
        oid = it.get("id") or it.get("trade_id")
        if wear in (None, "") or pr in (None, "") or not oid:
            continue
        try:
            fval = float(wear)
            c_cents = int(round(float(pr) * 100))
        except (TypeError, ValueError):
            continue
        if c_cents <= 0 or not (0.0 <= fval <= 1.0):
            continue
        out.append(dict(
            lid=str(oid),
            source="igxe",
            mhn=mhn,
            float=fval,
            cost_cents=c_cents,
            usd=round(c_cents / (rate * 100.0), 2) if rate > 0 else 0.0,
            unlocked=True,
            blind_buy=False,
            seen_at=now,
            url=f"https://www.igxe.cn/product/730/{pid}",
        ))
    return out


# ─────────────────────── 四平台温和定向抓取器（独立异常隔离） ───────────────────────

def fetch_buff_exact(targets: list, creds: dict, rate: float, now: int, pace: float = 4.2, max_per_round: int = 24):
    cookie = creds.get("BUFF_COOKIE")
    if not cookie:
        return [], dict(state="needs_auth", label=PLATFORM_LABELS["buff"], count=0, note="待填 BUFF_COOKIE")
    import requests
    p_cache = _EXACT_CACHE.setdefault("buff", {})
    valid_mhns = {t["mhn"] for t in targets}
    batch = _pick_stale_targets("buff", [t for t in targets if t.get("buff_id")], now, max_per_round)
    queried = 0
    err_note = None
    err_state = None
    for t in batch:
        bid = t.get("buff_id")
        if not bid:
            continue
        if queried > 0:
            time.sleep(pace)
        queried += 1
        try:
            r = requests.get(
                "https://buff.163.com/api/market/goods/sell_order",
                params={"game": "csgo", "goods_id": bid, "page_num": "1", "page_size": "20", "sort_by": "default"},
                headers={
                    "Cookie": cookie,
                    "Referer": f"https://buff.163.com/goods/{bid}",
                    "Accept": "application/json",
                    "User-Agent": DEFAULT_UA,
                },
                timeout=(6, 12),
            )
            if r.status_code in (401, 403):
                err_state, err_note = "auth_expired", f"登录失效(HTTP {r.status_code})"
                break
            if r.status_code == 429:
                err_state, err_note = "rate_limited", "限流退避"
                break
            if r.status_code != 200:
                continue
            j = r.json()
            if j.get("code") in ("Login Required", "Action Forbidden", "Forbidden"):
                err_state, err_note = "auth_expired", f"鉴权失败({j.get('code')})"
                break
            parsed = parse_buff_sell_orders(t["mhn"], bid, j, rate, now)
            p_cache[t["mhn"]] = (now, parsed)
        except Exception as exc:
            err_state, err_note = "error", type(exc).__name__
            break
    items = _collect_cached_items("buff", valid_mhns, now)
    covered = sum(1 for m in valid_mhns if m in p_cache)
    if err_state and not items:
        return items, dict(state=err_state, label=PLATFORM_LABELS["buff"], count=0, note=err_note)
    note = f"本轮 {queried} 款 · 池覆盖 {covered} 款" + (f"（{err_note}）" if err_note else "")
    return items, dict(state="ok", label=PLATFORM_LABELS["buff"], count=len(items), note=note)


def fetch_uu_exact(targets: list, creds: dict, rate: float, now: int, pace: float = 8.5, max_per_round: int = 6):
    global _UU_WAF_UNTIL
    token = creds.get("UU_TOKEN")
    if not token:
        return [], dict(state="needs_auth", label=PLATFORM_LABELS["uu"], count=0, note="待填 UU_TOKEN")
    p_cache = _EXACT_CACHE.setdefault("uu", {})
    valid_mhns = {t["mhn"] for t in targets}
    if now < _UU_WAF_UNTIL:
        items = _collect_cached_items("uu", valid_mhns, now)
        rem_min = max(1, int((_UU_WAF_UNTIL - now + 59) // 60))
        return items, dict(state="rate_limited", label=PLATFORM_LABELS["uu"], count=len(items), note=f"WAF 冷却中（约 {rem_min}m 后自动重试）")
    import requests
    auth_hdr = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    hdrs = {
        "Authorization": auth_hdr,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://www.youpin898.com",
        "Referer": "https://www.youpin898.com/",
        "User-Agent": DEFAULT_UA,
        "platform": "pc",
    }
    if creds.get("UU_UK"):
        hdrs["uk"] = creds["UU_UK"]
    if creds.get("UU_DEVICE_ID"):
        hdrs["device-id"] = creds["UU_DEVICE_ID"]

    batch = _pick_stale_targets("uu", [t for t in targets if (t.get("template") or "").isdigit()], now, max_per_round)
    queried = 0
    ok_this_round = 0
    err_state = None
    err_note = None
    for t in batch:
        tid = t.get("template")
        if not tid or not tid.isdigit():
            continue
        if queried > 0:
            time.sleep(pace)
        queried += 1
        try:
            r = requests.post(
                "https://api.youpin898.com/api/homepage/pc/goods/market/queryOnSaleCommodityList",
                json={
                    "templateId": int(tid),
                    "pageIndex": 1,
                    "pageSize": 20,
                    "listSortType": 1,
                    "sortType": 1,
                    "listType": 10,
                },
                headers=hdrs,
                timeout=(6, 12),
            )
            if r.status_code == 401:
                err_state, err_note = "auth_expired", "登录失效(HTTP 401)"
                break
            if r.status_code in (403, 429):
                # 阿里云 WAF/频率保护（HTML 405 页面或 429）：静默冷却 15 分钟，不误报 Token 过期
                _UU_WAF_UNTIL = now + 900
                err_state = "rate_limited"
                err_note = "WAF 冷却中（15m后自动重试）"
                break
            if r.status_code != 200:
                continue
            j = r.json()
            code = j.get("Code", j.get("code"))
            if code in (401, 1001, 1002):
                err_state, err_note = "auth_expired", f"Token 失效({code})"
                break
            parsed = parse_uu_sell_orders(t["mhn"], tid, j, rate, now)
            p_cache[t["mhn"]] = (now, parsed)
            ok_this_round += 1
        except Exception as exc:
            err_state, err_note = "error", type(exc).__name__
            break
    items = _collect_cached_items("uu", valid_mhns, now)
    covered = sum(1 for m in valid_mhns if m in p_cache)
    if err_state == "auth_expired" and not items:
        return items, dict(state="auth_expired", label=PLATFORM_LABELS["uu"], count=0, note=err_note)
    if err_state and not items:
        return items, dict(state=err_state, label=PLATFORM_LABELS["uu"], count=0, note=err_note)
    note = f"本轮 {ok_this_round}/{queried} 款 · 池覆盖 {covered} 款" + (f"（{err_note}）" if err_note else "")
    return items, dict(state="ok", label=PLATFORM_LABELS["uu"], count=len(items), note=note)


def fetch_c5_exact(targets: list, creds: dict, root: Path, rate: float, now: int, pace: float = 0.45):
    app_key = creds.get("C5_APP_KEY")
    if not app_key:
        return [], dict(state="needs_auth", label=PLATFORM_LABELS["c5"], count=0, note="待填 C5_APP_KEY")
    import requests
    hdrs = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_UA,
    }
    cache = _load_id_cache(root)
    c5_ids = cache["c5"]
    cache_dirty = False
    items = []
    queried = 0

    for t in targets:
        mhn = t["mhn"]
        item_id = c5_ids.get(mhn, "")
        if queried > 0:
            time.sleep(pace)
        queried += 1
        try:
            body = {"appId": 730, "pageNum": 1, "pageSize": 15, "delivery": 2}
            if item_id:
                body["itemId"] = int(item_id) if str(item_id).isdigit() else item_id
            else:
                body["marketHashName"] = mhn
            r = requests.post(
                "https://openapi.c5game.com/merchant/market/v2/products/list",
                params={"app-key": app_key},
                json=body,
                headers=hdrs,
                timeout=(6, 12),
            )
            if r.status_code in (401, 403):
                return items, dict(state="auth_expired", label=PLATFORM_LABELS["c5"], count=len(items), note=f"Key 无效或无权限(HTTP {r.status_code})")
            if r.status_code == 429:
                return items, dict(state="rate_limited", label=PLATFORM_LABELS["c5"], count=len(items), note="限流退避")
            if r.status_code != 200:
                continue
            j = r.json()
            if j.get("errorCode") in (401, 403, 10001):
                return items, dict(state="auth_expired", label=PLATFORM_LABELS["c5"], count=len(items), note=str(j.get("errorMsg") or "Key 鉴权失败"))
            parsed = parse_c5_sell_orders(mhn, item_id, j, rate, now)
            if not item_id:
                data = j.get("data") or {}
                lst = data.get("list") if isinstance(data, dict) else (data if isinstance(data, list) else [])
                if lst and lst[0].get("itemId"):
                    c5_ids[mhn] = str(lst[0]["itemId"])
                    cache_dirty = True
            items.extend(parsed)
        except Exception as exc:
            return items, dict(state="error", label=PLATFORM_LABELS["c5"], count=len(items), note=type(exc).__name__)
    if cache_dirty:
        _save_id_cache(root, cache)
    return items, dict(state="ok", label=PLATFORM_LABELS["c5"], count=len(items), note=f"OpenAPI 精查 {queried} 款")


def fetch_igxe_exact(targets: list, creds: dict, root: Path, rate: float, now: int, pace: float = 4.5):
    cookie = creds.get("IGXE_COOKIE")
    if not cookie:
        return [], dict(state="needs_auth", label=PLATFORM_LABELS["igxe"], count=0, note="待填 IGXE_COOKIE")
    import requests
    hdrs = {
        "Cookie": cookie,
        "Accept": "application/json, text/html",
        "Referer": "https://www.igxe.cn/csgo/730",
        "User-Agent": DEFAULT_UA,
    }
    cache = _load_id_cache(root)
    ig_ids = cache["igxe"]
    cache_dirty = False
    items = []
    queried = 0

    for t in targets:
        mhn = t["mhn"]
        pid = ig_ids.get(mhn, "")
        if not pid:
            # 首次查询通过已登录搜索页解析 product_id 并本地缓存
            try:
                if queried > 0:
                    time.sleep(pace)
                queried += 1
                rs = requests.get(
                    "https://www.igxe.cn/csgo/730",
                    params={"keyword": t.get("cn") or mhn, "page_no": 1},
                    headers=hdrs,
                    timeout=(6, 12),
                    allow_redirects=False,
                )
                if rs.status_code in (302, 401, 403):
                    return items, dict(state="auth_expired", label=PLATFORM_LABELS["igxe"], count=len(items), note="IGXE Cookie 失效")
                m_id = re.search(r"/product/730/([0-9]{3,10})", rs.text)
                if m_id:
                    pid = m_id.group(1)
                    ig_ids[mhn] = pid
                    cache_dirty = True
                else:
                    continue
            except Exception:
                continue

        if queried > 0:
            time.sleep(pace)
        queried += 1
        try:
            r = requests.get(
                f"https://www.igxe.cn/product/trade/730/{pid}",
                params={"page_no": 1},
                headers=hdrs,
                timeout=(6, 12),
            )
            if r.status_code in (401, 403):
                return items, dict(state="auth_expired", label=PLATFORM_LABELS["igxe"], count=len(items), note=f"Cookie 失效(HTTP {r.status_code})")
            if r.status_code == 429:
                return items, dict(state="rate_limited", label=PLATFORM_LABELS["igxe"], count=len(items), note="限流退避")
            if r.status_code != 200:
                continue
            j = r.json()
            if j.get("code") == 401 or j.get("succ") is False:
                return items, dict(state="auth_expired", label=PLATFORM_LABELS["igxe"], count=len(items), note=str(j.get("message") or "请重新登录"))
            items.extend(parse_igxe_sell_orders(mhn, pid, j, rate, now))
        except Exception as exc:
            return items, dict(state="error", label=PLATFORM_LABELS["igxe"], count=len(items), note=type(exc).__name__)
    if cache_dirty:
        _save_id_cache(root, cache)
    return items, dict(state="ok", label=PLATFORM_LABELS["igxe"], count=len(items), note=f"定向精查 {queried} 款")


def collect_all_domestic_exact(root: Path, rate: float, now: int, max_targets: int = 96):
    """并发拉取已配置凭据的国内四大平台精确单件磨损；未配置平台零请求立即返回 needs_auth。"""
    creds = load_credentials(root)
    active_any = any(creds.get(k) for k in ("C5_APP_KEY", "BUFF_COOKIE", "UU_TOKEN", "IGXE_COOKIE"))
    if not active_any:
        statuses = {
            "uu": dict(state="needs_auth", label=PLATFORM_LABELS["uu"], count=0, note="待填 UU_TOKEN"),
            "buff": dict(state="needs_auth", label=PLATFORM_LABELS["buff"], count=0, note="待填 BUFF_COOKIE"),
            "c5": dict(state="needs_auth", label=PLATFORM_LABELS["c5"], count=0, note="待填 C5_APP_KEY"),
            "igxe": dict(state="needs_auth", label=PLATFORM_LABELS["igxe"], count=0, note="待填 IGXE_COOKIE"),
        }
        return [], statuses

    _preload_cache_from_disk(root, now)
    targets = pick_hot_targets(root, now, max_targets=max_targets)
    all_items = []
    statuses = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            "uu": pool.submit(fetch_uu_exact, targets, creds, rate, now),
            "buff": pool.submit(fetch_buff_exact, targets, creds, rate, now),
            "c5": pool.submit(fetch_c5_exact, targets, creds, root, rate, now),
            "igxe": pool.submit(fetch_igxe_exact, targets, creds, root, rate, now),
        }
        for name, fut in futs.items():
            try:
                its, st = fut.result()
                all_items.extend(its)
                statuses[name] = st
            except Exception as exc:
                statuses[name] = dict(state="error", label=PLATFORM_LABELS[name], count=0, note=type(exc).__name__)
    if all_items:
        save_exact_pool(root, all_items, now)
    return all_items, statuses

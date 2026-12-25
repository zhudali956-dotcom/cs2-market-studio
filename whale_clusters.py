"""基于共同重仓重叠度（Jaccard）的 CS2 大商盘口/团伙聚类模块。"""
from collections import Counter, defaultdict
import json
import sqlite3

MIN_ITEM_VALUE_CENTS = 20_000
MIN_ITEM_QTY = 5
MIN_CLUSTER_SIZE = 2
MAX_CLUSTER_SIZE = 30
SURGE_CHG_EDGE = 0.12


def _extract_friend_edges(db: sqlite3.Connection, valid_sids: set) -> set:
    """从好友图谱候选备注提取已知好友连通边。"""
    edges = set()
    lbl_to_sids = defaultdict(list)
    for sid, lbl in db.execute("SELECT id, label FROM whales"):
        if sid in valid_sids and lbl:
            lbl_to_sids[lbl.strip()].append(sid)
    for sid, note in db.execute("SELECT id, sample_item FROM candidates WHERE source='domestic_graph' AND sample_item IS NOT NULL"):
        if sid not in valid_sids or not note:
            continue
        s = note.replace("二级关联自 ", "").replace("关联自 ", "")
        src_lbl = s.split("（", 1)[0].strip()
        for other in lbl_to_sids.get(src_lbl, ()):
            if other != sid:
                edges.add((min(sid, other), max(sid, other)))
    return edges


def compute_clusters(whales_meta: dict, holders_by_sid: dict, chg7d: dict,
                     known_sids: set = None, friend_edges: set = None,
                     recent_buys_by_sid: dict = None, now: int = 0) -> list:
    """按主要持仓集合重叠度（Jaccard）计算盘口团伙列表。"""
    known_sids = known_sids or set()
    friend_edges = friend_edges or set()
    recent_buys_by_sid = recent_buys_by_sid or {}

    by_sid_map = {}
    item_sets = {}
    item_meta = {}
    for sid, rows in holders_by_sid.items():
        if sid not in whales_meta:
            continue
        kept = {}
        for r in rows:
            val = int(r.get("value_cents") or 0)
            qty = int(r.get("qty") or 0)
            if val >= MIN_ITEM_VALUE_CENTS or qty >= MIN_ITEM_QTY:
                nm = r["name"]
                kept[nm] = dict(
                    name=nm, cn=r.get("cn") or nm, cat=r.get("cat") or "其他",
                    qty=qty, tradable_qty=int(r.get("tradable_qty") or qty),
                    val=val, share=float(r.get("share_pct") or 0.0),
                )
                item_meta[nm] = (r.get("cn") or nm, r.get("cat") or "其他")
        if kept:
            by_sid_map[sid] = kept
            top_names = [nm for nm, _ in sorted(kept.items(), key=lambda kv: -kv[1]["val"])[:20]]
            item_sets[sid] = set(top_names)

    sids_all = sorted(item_sets.keys(), key=lambda s: -(whales_meta[s].get("total_value") or 0))
    if len(sids_all) < MIN_CLUSTER_SIZE:
        return []

    inv = defaultdict(list)
    for sid in sids_all:
        for nm in item_sets[sid]:
            inv[nm].append(sid)

    pair_shared = Counter()
    for nm, s_list in inv.items():
        if len(s_list) < 2 or len(s_list) > 120:
            continue
        for i in range(len(s_list)):
            u = s_list[i]
            for j in range(i + 1, len(s_list)):
                v = s_list[j]
                key = (u, v) if u < v else (v, u)
                pair_shared[key] += 1

    adj = defaultdict(dict)
    for (u, v), sh in pair_shared.items():
        union_n = len(item_sets[u] | item_sets[v])
        jac = sh / max(1, union_n)
        is_f = (u, v) in friend_edges
        if (sh >= 2 and jac >= 0.20) or (is_f and sh >= 1):
            sim = round(min(1.0, jac), 4)
            adj[u][v] = sim
            adj[v][u] = sim

    assigned = set()
    raw_groups = []
    for seed in sids_all:
        if seed in assigned or seed not in adj:
            continue
        cands = [nb for nb in adj[seed] if nb not in assigned]
        if not cands:
            continue
        cands.sort(key=lambda nb: (-adj[seed][nb], -(whales_meta[nb].get("total_value") or 0)))
        grp = [seed] + cands[:MAX_CLUSTER_SIZE - 1]
        for m in grp:
            assigned.add(m)
        if len(grp) >= MIN_CLUSTER_SIZE:
            raw_groups.append(grp)

    clusters = []
    for idx, g_sids in enumerate(raw_groups, 1):
        sims = [adj[u][v] for i, u in enumerate(g_sids) for v in g_sids[i + 1:] if v in adj[u]]
        avg_sim = round(sum(sims) / len(sims), 4) if sims else 0.0
        f_edges = sum(1 for i, u in enumerate(g_sids) for v in g_sids[i + 1:] if (min(u, v), max(u, v)) in friend_edges)

        item_agg = defaultdict(lambda: [0, 0, 0, 0, 0])
        for sid in g_sids:
            buys_s = recent_buys_by_sid.get(sid) or {}
            for nm, it in by_sid_map[sid].items():
                st = item_agg[nm]
                st[0] += 1
                st[1] += it["qty"]
                st[2] += it["tradable_qty"]
                st[3] += it["val"]
                if buys_s.get(nm, 0) > 0:
                    st[4] += 1

        core_items = []
        next_targets = []
        for nm, (hcnt, tq, trq, tv, b7) in item_agg.items():
            if hcnt < 2:
                continue
            cn, cat = item_meta.get(nm, (nm, "其他"))
            c7 = chg7d.get(nm)
            rec = dict(
                name=nm, cn=cn, cat=cat, holders=hcnt,
                total_qty=tq, tradable_qty=trq, total_val=tv,
                chg_7d=round(c7, 4) if c7 is not None else None,
                buyers_7d=b7,
            )
            core_items.append(rec)
            if (c7 is None or c7 <= SURGE_CHG_EDGE) and (tv >= 80_000 or tq >= 10):
                next_targets.append(rec)
        if not core_items:
            continue
        core_items.sort(key=lambda x: (-x["holders"], -(x["total_val"] or 0)))
        next_targets.sort(key=lambda x: (-x["buyers_7d"], -x["holders"], -(x["total_val"] or 0)))

        top1 = core_items[0]["cn"].split("(", 1)[0].strip()
        c_name = f"{top1} · 共持盘"[:42]
        total_val = 0
        members = []
        for sid in g_sids:
            w = whales_meta[sid]
            tv = int(w.get("total_value") or 0)
            total_val += tv
            members.append(dict(
                id=sid, label=w.get("label") or f"大商 · {sid[-4:]}",
                tier=w.get("tier") or "A", role_tag=w.get("role_tag") or "常规观察",
                pan_tags=w.get("pan_tags") or "",
                alpha_tier=w.get("alpha_tier") or "unproven",
                alpha_score=w.get("alpha_score") or 0,
                alpha_lead_hrs=w.get("alpha_lead_hrs") or 0,
                alpha_wins=w.get("alpha_wins") or 0,
                alpha_campaigns=w.get("alpha_campaigns") or 0,
                total_value=tv, total_items=w.get("total_items") or 0,
                operator_score=w.get("operator_score") or 0,
                sim=avg_sim, blind_spot=(sid not in known_sids and bool(known_sids)),
            ))
        members.sort(key=lambda m: -(m["total_value"] or 0))
        kind = "多品同构团伙" if len(core_items) >= 2 else "单品重仓盘"
        score = round(len(g_sids) * 5.0 + avg_sim * 30.0 + min(25.0, total_val / 10_000_000.0), 2)
        clusters.append(dict(
            cluster_id=f"c_{core_items[0]['name'][:20]}_{idx}",
            name=c_name, kind=kind, member_count=len(g_sids), blind_count=0,
            friend_edges=f_edges, total_value=total_val, avg_sim=avg_sim,
            core_items=core_items[:10], next_targets=next_targets[:8],
            members=members, score=score, updated_at=now,
        ))
    clusters.sort(key=lambda c: (-c["score"], -c["total_value"]))
    return clusters[:60]


def rebuild_clusters(db: sqlite3.Connection, root, now: int, prices=None, chg7d=None) -> int:
    """从 whales.sqlite 计算盘口团伙聚类并落库。"""
    if chg7d is None:
        import whale_radar as wr
        _, chg7d = wr.load_market_prices(root, now)
    w_cols = {r[1] for r in db.execute("PRAGMA table_info(whales)")}
    pan_sel = "COALESCE(pan_tags, '') AS pan_tags" if "pan_tags" in w_cols else "'' AS pan_tags"
    alpha_sel = (
        ", COALESCE(alpha_tier, 'unproven') AS alpha_tier, COALESCE(alpha_score, 0) AS alpha_score, "
        "COALESCE(alpha_lead_hrs, 0) AS alpha_lead_hrs, COALESCE(alpha_wins, 0) AS alpha_wins, "
        "COALESCE(alpha_campaigns, 0) AS alpha_campaigns"
        if "alpha_tier" in w_cols else
        ", 'unproven' AS alpha_tier, 0 AS alpha_score, 0 AS alpha_lead_hrs, 0 AS alpha_wins, 0 AS alpha_campaigns"
    )
    whales_meta = {
        r["id"]: dict(r)
        for r in db.execute(f"""
            SELECT id, label, tier, total_items, total_value,
                   COALESCE(role_tag, '常规观察') AS role_tag,
                   COALESCE(operator_score, 0) AS operator_score,
                   {pan_sel}{alpha_sel}
            FROM whales
            WHERE last_ok IS NOT NULL AND COALESCE(total_items, 0) > 0
        """)
    }
    if len(whales_meta) < MIN_CLUSTER_SIZE:
        with db:
            db.execute("DELETE FROM whale_clusters")
        return 0

    holders_by_sid = defaultdict(list)
    for r in db.execute("SELECT steam_id, name, cn, cat, qty, COALESCE(tradable_qty, qty) AS tradable_qty, value_cents, share_pct FROM item_holders"):
        if r["steam_id"] in whales_meta:
            holders_by_sid[r["steam_id"]].append(dict(r))

    recent_buys = defaultdict(Counter)
    for sid, nm, delta in db.execute("SELECT steam_id, name, delta FROM whale_events WHERE at >= ? AND delta > 0", (now - 7 * 86400,)):
        recent_buys[sid][nm] += int(delta)

    friend_edges = _extract_friend_edges(db, set(whales_meta.keys()))
    clusters = compute_clusters(whales_meta, holders_by_sid, chg7d, set(), friend_edges, recent_buys, now)
    with db:
        db.execute("DELETE FROM whale_clusters")
        if clusters:
            db.executemany("INSERT INTO whale_clusters VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [(
                c["cluster_id"], c["name"], c["kind"], c["member_count"], c["blind_count"],
                c["friend_edges"], c["total_value"], c["avg_sim"],
                json.dumps(c["core_items"], ensure_ascii=False, separators=(",", ":")),
                json.dumps(c["next_targets"], ensure_ascii=False, separators=(",", ":")),
                json.dumps(c["members"], ensure_ascii=False, separators=(",", ":")),
                c["score"], c["updated_at"],
            ) for c in clusters])
        db.execute("INSERT OR REPLACE INTO meta VALUES('clusters_at', ?)", (str(now),))
    return len(clusters)

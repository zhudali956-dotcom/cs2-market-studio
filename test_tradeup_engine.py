import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import multi_market as mm
import tradeup_engine as te


class TradeupEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        # 构建最小可控测试目录：含普通武器升级、5红出金、以及不可汰换的军械库限定物品
        catalog = {
            "skins": {
                "AK-47 | InLow": {"n": "AK-47 | InLow", "r": 4, "min": 0.0, "max": 0.5, "st": True, "nw": False, "cols": ["col-a"], "crates": []},
                "AWP | OutHigh": {"n": "AWP | OutHigh", "r": 5, "min": 0.05, "max": 0.70, "st": True, "nw": False, "cols": ["col-a"], "crates": ["case-g"]},
                "M4A4 | OutMid": {"n": "M4A4 | OutMid", "r": 5, "min": 0.0, "max": 1.0, "st": True, "nw": False, "cols": ["col-a"], "crates": []},
                "★ Karambit | Doppler": {"n": "★ Karambit | Doppler", "r": 6, "min": 0.0, "max": 0.08, "st": True, "nw": False, "cols": [], "crates": ["case-g"]},
                "M4A1-S | Solitude": {"n": "M4A1-S | Solitude", "r": 4, "min": 0.0, "max": 0.7, "st": False, "nw": False, "cols": ["collection-set-xpshop-wpn-01"], "crates": []},
                "AK-47 | Aphrodite": {"n": "AK-47 | Aphrodite", "r": 5, "min": 0.0, "max": 0.8, "st": False, "nw": False, "cols": ["collection-set-xpshop-wpn-01"], "crates": []},
            },
            "collections": {
                "col-a": {"id": "col-a", "cn": "测试收藏品A", "tiers": {"4": ["AK-47 | InLow"], "5": ["AWP | OutHigh", "M4A4 | OutMid"]}},
                "collection-set-xpshop-wpn-01": {"id": "collection-set-xpshop-wpn-01", "cn": "限定物品", "tiers": {"4": ["M4A1-S | Solitude"], "5": ["AK-47 | Aphrodite"]}},
            },
            "gold_cases": {
                "case-g": {"id": "case-g", "en": "Test Case", "cn": "测试出金箱", "coverts": ["AWP | OutHigh"], "golds": ["★ Karambit | Doppler"], "st_ok": True},
            },
        }
        (self.root / te.CATALOG_FILE).write_text(json.dumps(catalog), encoding="utf-8")

        mdb = sqlite3.connect(self.root / mm.DB_NAME)
        try:
            mm.init_db(mdb)
            with mdb:
                mdb.execute("INSERT OR REPLACE INTO meta VALUES('rate','7.0')")
                mdb.executemany("INSERT INTO item_meta VALUES(?,?,?,?,?,NULL)", [
                    ("AK-47 | InLow (Minimal Wear)", "AK | 低价料 (略磨)", "步枪", "1", "1"),
                    ("AWP | OutHigh (Minimal Wear)", "AWP | 高价成品 (略磨)", "狙击", "2", "2"),
                    ("AWP | OutHigh (Field-Tested)", "AWP | 高价成品 (久经)", "狙击", "3", "3"),
                    ("M4A4 | OutMid (Minimal Wear)", "M4A4 | 中价成品 (略磨)", "步枪", "4b", "4b"),
                    ("M4A4 | OutMid (Field-Tested)", "M4A4 | 中价成品 (久经)", "步枪", "4", "4"),
                    ("★ Karambit | Doppler (Factory New)", "爪子刀 | 多普勒 (崭新)", "刀具", "5", "5"),
                    ("M4A1-S | Solitude (Factory New)", "M4A1 | 幽独 (崭新)", "步枪", "6", "6"),
                    ("AK-47 | Aphrodite (Factory New)", "AK | 爱神 (崭新)", "步枪", "7", "7"),
                ])
            mm.upsert_quotes(mdb, [
                ("AK-47 | InLow (Minimal Wear)", "uu", "CNY", 10000, 10000, None, None, 50, 10000, 10000, 1, "https://uu/1", None),
                ("AWP | OutHigh (Minimal Wear)", "uu", "CNY", 250000, 250000, None, None, 20, 10000, 10000, 1, "https://uu/2", None),
                ("AWP | OutHigh (Field-Tested)", "uu", "CNY", 180000, 180000, None, None, 30, 10000, 10000, 1, "https://uu/3", None),
                ("M4A4 | OutMid (Minimal Wear)", "uu", "CNY", 85000, 85000, None, None, 25, 10000, 10000, 1, "https://uu/4b", None),
                ("M4A4 | OutMid (Field-Tested)", "uu", "CNY", 60000, 60000, None, None, 30, 10000, 10000, 1, "https://uu/4", None),
                ("★ Karambit | Doppler (Factory New)", "uu", "CNY", 1200000, 1200000, None, None, 15, 10000, 10000, 1, "https://uu/5", None),
                ("M4A1-S | Solitude (Factory New)", "uu", "CNY", 5000, 5000, None, None, 100, 10000, 10000, 1, "https://uu/6", None),
                ("AK-47 | Aphrodite (Factory New)", "uu", "CNY", 250000, 250000, None, None, 20, 10000, 10000, 1, "https://uu/7", None),
            ])
        finally:
            mdb.close()

    def test_normalized_float_and_stattrak_knife_naming(self):
        # 2025/2026 CS2 归一化磨损公式：norm = (0.10 - 0.0) / (0.5 - 0.0) = 0.20
        # 映射到 AWP (0.05..0.70): 0.20 * 0.65 + 0.05 = 0.18 (久经沙场)
        n = te.normalize_float(0.10, 0.0, 0.5)
        self.assertAlmostEqual(n, 0.20)
        out_f = te.denormalize_float(n, 0.05, 0.70)
        self.assertAlmostEqual(out_f, 0.18)
        self.assertEqual(te.wear_for_float(out_f)[0], "Field-Tested")
        # 暗金刀命名规则必须是 ★ StatTrak™ ...
        self.assertEqual(te.market_hash_name("★ Karambit | Doppler", "Factory New", stattrak=True),
                         "★ StatTrak™ Karambit | Doppler (Factory New)")

    def test_excludes_non_tradeable_limited_edition_and_computes_ev_and_gold(self):
        res = te.compute_tradeups(self.root, 10050, buy_mode="domestic")
        self.assertIsNotNone(res)
        # 严禁将不可汰换的军械库「限定物品」当成正期望炉子
        for f in res["furnaces"]:
            self.assertNotIn("限定物品", f["title"])
            self.assertNotIn("幽独", f["title"])
        # 应正确算出 测试收藏品A（10 换 1）与 测试出金箱（5 红出金）
        kinds = {f["kind"] for f in res["furnaces"]}
        self.assertIn("pure", kinds)
        self.assertIn("gold", kinds)
        pure = [f for f in res["furnaces"] if f["kind"] == "pure" and not f["low_float"]][0]
        # 10 * ¥100 = ¥1000；成品 AWP(久经) ¥1800*0.99=1782 与 M4A4(久经) ¥600*0.99=594，均值 ¥1188 -> ROI 118.8%
        self.assertEqual(pure["total_cost"], 100000)
        self.assertAlmostEqual(pure["roi_pct"], 118.8, places=1)
        self.assertAlmostEqual(pure["win_prob"], 0.5, places=2)

        # 交互式磨损模拟：把平均归一化磨损调低至 0.10 -> AWP 落入 0.115 (略磨 ¥2500)，期望应显著抬升
        sim = te.simulate_by_id(self.root, pure["id"], 10050, buy_mode="domestic", avg_norm=0.10)
        self.assertIsNotNone(sim)
        self.assertGreater(sim["roi_pct"], pure["roi_pct"])

    def test_mixed_wear_optimizer_cuts_cost_while_keeping_fn_output(self):
        # 构造混磨场景：FN 材料 ¥200，MW 材料 ¥50，成品 FN ¥2200（需 avg_norm <= 0.14）
        # 纯 10 件 FN 成本 ¥2000，而混磨（如 4 FN + 6 MW）成本大幅降低且依然卡进成品 FN
        cat = json.loads((self.root / te.CATALOG_FILE).read_text(encoding="utf-8"))
        cat["skins"]["M4A1 | MixIn"] = {"n": "M4A1 | MixIn", "r": 4, "min": 0.0, "max": 0.8, "st": False, "nw": False, "cols": ["col-mix"], "crates": []}
        cat["skins"]["AK-47 | MixOut"] = {"n": "AK-47 | MixOut", "r": 5, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-mix"], "crates": []}
        cat["collections"]["col-mix"] = {"id": "col-mix", "cn": "混磨测试收藏品", "tiers": {"4": ["M4A1 | MixIn"], "5": ["AK-47 | MixOut"]}}
        (self.root / te.CATALOG_FILE).write_text(json.dumps(cat), encoding="utf-8")

        mdb = sqlite3.connect(self.root / mm.DB_NAME)
        try:
            mm.upsert_quotes(mdb, [
                ("M4A1 | MixIn (Factory New)", "uu", "CNY", 20000, 20000, None, None, 40, 10000, 10000, 1, "", None),
                ("M4A1 | MixIn (Minimal Wear)", "uu", "CNY", 5000, 5000, None, None, 80, 10000, 10000, 1, "", None),
                ("AK-47 | MixOut (Factory New)", "uu", "CNY", 220000, 220000, None, None, 20, 10000, 10000, 1, "", None),
                ("AK-47 | MixOut (Minimal Wear)", "uu", "CNY", 90000, 90000, None, None, 20, 10000, 10000, 1, "", None),
            ])
        finally:
            mdb.close()

        te._SCAN_CACHE.clear()
        te._CAT_CACHE.clear()
        res = te.compute_tradeups(self.root, 10060, buy_mode="domestic")
        mixed = [f for f in res["furnaces"] if f["kind"] == "mixed_wear" and "混磨测试收藏品" in f["title"]]
        self.assertTrue(mixed, "应自动找到比纯 FN 更省钱且依然出 FN 的混磨方案")
        best = mixed[0]
        self.assertEqual(len(best["inputs"]), 2)
        self.assertLess(best["total_cost"], 200000)
        self.assertGreater(best["saved_vs_pure"], 0)
        self.assertEqual(best["outcomes"][0]["wear"], "Factory New")

    def test_live_exact_item_sniper_picks_distinct_real_items_and_ranks(self):
        import tradeup_sniper as ts_live
        # 注入 10 件真实 BUFF + 4 件真实 CSFloat + 8 件 LisSkins
        # 守卫：主榜 furnaces 必须 100% 仅由真实逐件抓回的独立单件（blind_buy=False，绝不用底价×10克隆）且仅限可直买平台构成！
        extra = []
        for i in range(10):
            extra.append(dict(
                lid=f"BF{i}", source="buff", mhn="AK-47 | InLow (Minimal Wear)",
                float=0.078 + i * 0.002, cost_cents=7500 + i * 150, usd=11.0, unlocked=True, blind_buy=False, seen_at=10000,
                url="https://buff.163.com/goods/35579?from=market#tab=selling",
            ))
        for i in range(4):
            extra.append(dict(
                lid=f"FN{i}", source="csfloat", mhn="AK-47 | InLow (Minimal Wear)",
                float=0.072 + i * 0.001, usd=14.0, unlocked=True, seen_at=10000,
                url=ts_live.csfloat_buy_url(f"FN{i}"),
            ))
        for i in range(8):
            extra.append(dict(
                lid=f"MW{i}", source="lisskins", mhn="AK-47 | InLow (Minimal Wear)",
                float=0.115 + i * 0.002, usd=10.5, unlocked=True, seen_at=10000,
                url=ts_live.lisskins_buy_url("AK-47 | InLow (Minimal Wear)", 0.115 + i * 0.002),
            ))
        res = ts_live.scan_real_furnaces(self.root, proxy="", now=10050, skip_lisskins=True, extra_items=extra)
        self.assertIsNotNone(res)
        self.assertGreaterEqual(len(res["furnaces"]), 1)
        pure_buy = [f for f in res["furnaces"] if f["kind"] == "live_pure"]
        self.assertGreaterEqual(len(pure_buy), 1)
        self.assertEqual(len(pure_buy[0]["exact_items"]), 10)
        # 守卫 1：主榜 furnaces 绝不可混入 LisSkins，也绝不可混入任何底价克隆假盲扫（blind_buy=True）
        for f in res["furnaces"]:
            self.assertTrue(f["buyable"])
            self.assertEqual(f["blind_count"], 0)
            lids_f = {f"{x['source']}:{x['lid']}" for x in f["exact_items"]}
            self.assertEqual(len(lids_f), len(f["exact_items"]))
            for it in f["exact_items"]:
                self.assertFalse(it["blind_buy"])
                self.assertIn(it["source"], ts_live.BUYABLE_SOURCES)
                self.assertNotEqual(it["source"], "lisskins")
        # 守卫 2：无真实逐件盘口时，哪怕 multi.sqlite 有便宜底价，主榜也绝不可凭底价伪造 10 件假实单炉
        res_empty = ts_live.scan_real_furnaces(self.root, proxy="", now=10050, skip_lisskins=True, extra_items=[])
        self.assertEqual(res_empty["furnaces"], [])
        # 含 LisSkins 的海外单件必须被隔离到 ref_furnaces 参考榜中，且 10 件无重复
        ref_pure = [f for f in res["ref_furnaces"] if f["kind"] == "live_pure"]
        self.assertGreaterEqual(len(ref_pure), 1)
        ref_top = ref_pure[0]
        lids = {f"{x['source']}:{x['lid']}" for x in ref_top["exact_items"]}
        self.assertEqual(len(lids), 10)
        self.assertTrue(all(x["url"].startswith("https://") for x in ref_top["exact_items"]))
        self.assertGreater(ref_top["roi_pct"], 100.0)

    def test_dynamic_mixed_collection_filler_solver_and_cross_pool_swap(self):
        import tradeup_sniper as ts_live
        # 场景：高价值目标收藏品 col-t 只有 3 件便宜真实单件（凑不够纯 10 件！），且磨损较高 (0.10)；
        # 另有一个便宜低磨垫子收藏品 col-f 有 10 件真实 BUFF 单件（¥20, 0.015 极低磨）！
        # 新求解器必须自动发现「2~3 件主料 + 7~8 件低磨垫子」跨收藏品混炉，拉低平均磨损卡出目标崭新，跑出高正 EV！
        cat = json.loads((self.root / te.CATALOG_FILE).read_text(encoding="utf-8"))
        cat["skins"]["MP7 | TargetHot"] = {"n": "MP7 | TargetHot", "r": 2, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-t"], "crates": []}
        cat["skins"]["AWP | TargetPrize"] = {"n": "AWP | TargetPrize", "r": 3, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-t"], "crates": []}
        cat["skins"]["P250 | CheapFiller"] = {"n": "P250 | CheapFiller", "r": 2, "min": 0.0, "max": 0.8, "st": False, "nw": False, "cols": ["col-f"], "crates": []}
        cat["skins"]["M4A1 | FillerOut"] = {"n": "M4A1 | FillerOut", "r": 3, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-f"], "crates": []}
        cat["collections"]["col-t"] = {"id": "col-t", "cn": "高价目标收藏品", "tiers": {"2": ["MP7 | TargetHot"], "3": ["AWP | TargetPrize"]}}
        cat["collections"]["col-f"] = {"id": "col-f", "cn": "便宜垫子收藏品", "tiers": {"2": ["P250 | CheapFiller"], "3": ["M4A1 | FillerOut"]}}
        (self.root / te.CATALOG_FILE).write_text(json.dumps(cat), encoding="utf-8")

        mdb = sqlite3.connect(self.root / mm.DB_NAME)
        try:
            mm.upsert_quotes(mdb, [
                ("AWP | TargetPrize (Factory New)", "uu", "CNY", 350000, 350000, None, None, 20, 10000, 10000, 1, "", None),
                ("AWP | TargetPrize (Minimal Wear)", "uu", "CNY", 120000, 120000, None, None, 20, 10000, 10000, 1, "", None),
                ("M4A1 | FillerOut (Factory New)", "uu", "CNY", 18000, 18000, None, None, 50, 10000, 10000, 1, "", None),
                ("M4A1 | FillerOut (Minimal Wear)", "uu", "CNY", 8000, 8000, None, None, 50, 10000, 10000, 1, "", None),
            ])
        finally:
            mdb.close()

        extra = [
            # 目标收藏品仅有 3 件真实单件（纯单一收藏品完全凑不出 10 件）
            dict(lid="T1", source="buff", mhn="MP7 | TargetHot (Minimal Wear)", float=0.10, cost_cents=15000, unlocked=True, blind_buy=False, seen_at=10000, url="https://buff.163.com/goods/1"),
            dict(lid="T2", source="buff", mhn="MP7 | TargetHot (Minimal Wear)", float=0.11, cost_cents=16000, unlocked=True, blind_buy=False, seen_at=10000, url="https://buff.163.com/goods/1"),
            dict(lid="T3", source="buff", mhn="MP7 | TargetHot (Minimal Wear)", float=0.12, cost_cents=17000, unlocked=True, blind_buy=False, seen_at=10000, url="https://buff.163.com/goods/1"),
        ] + [
            # 垫子收藏品有 10 件极低磨便宜真实 BUFF 单件 (¥20, 0.015)
            dict(lid=f"F{i}", source="buff", mhn="P250 | CheapFiller (Factory New)", float=0.015 + i * 0.001, cost_cents=2000 + i * 50, unlocked=True, blind_buy=False, seen_at=10000, url="https://buff.163.com/goods/2")
            for i in range(10)
        ]
        te._CAT_CACHE.clear()
        te._SCAN_CACHE.clear()
        res = ts_live.scan_real_furnaces(self.root, proxy="", now=10050, skip_lisskins=True, extra_items=extra)
        mixed = [f for f in res["furnaces"] if f.get("mixed_col") and "高价目标" in f["title"]]
        self.assertGreaterEqual(len(mixed), 2, "应自动发现多个不同比例（如 2主+8垫、3主+7垫）的跨收藏品正期望实单混炉")
        best_m = mixed[0]
        self.assertTrue(best_m["domestic_only"])
        self.assertEqual(best_m["blind_count"], 0)
        self.assertGreater(best_m["roi_pct"], 110.0)
        # 确认靠低磨垫子成功把目标产出拉进崭新出厂 (<0.07)
        self.assertTrue(any(o["mhn"] == "AWP | TargetPrize (Factory New)" for o in best_m["outcomes"]))


if __name__ == "__main__":
    unittest.main()

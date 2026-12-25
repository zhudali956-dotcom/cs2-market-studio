import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import multi_market as mm
import tradeup_custom as tc
import tradeup_engine as te
from trial24 import instant, trial


class TradeupCustomTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        cat = {
            "skins": {
                "MP7 | Arrest": {"n": "MP7 | Arrest", "r": 2, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-a"], "crates": []},
                "P250 | Filler": {"n": "P250 | Filler", "r": 2, "min": 0.0, "max": 0.8, "st": False, "nw": False, "cols": ["col-b"], "crates": []},
                "Dual Berettas | Duelist": {"n": "Dual Berettas | Duelist", "r": 3, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-a"], "crates": []},
                "M4A1-S | CheapOut": {"n": "M4A1-S | CheapOut", "r": 3, "min": 0.0, "max": 0.5, "st": False, "nw": False, "cols": ["col-b"], "crates": []},
                "AK-47 | RedCovert": {"n": "AK-47 | RedCovert", "r": 5, "min": 0.0, "max": 0.7, "st": True, "nw": False, "cols": [], "crates": ["case-1"]},
                "★ Butterfly Knife | Fade": {"n": "★ Butterfly Knife | Fade", "r": 6, "min": 0.0, "max": 0.08, "st": True, "nw": False, "cols": [], "crates": ["case-1"]},
            },
            "collections": {
                "col-a": {"id": "col-a", "cn": "解体厂收藏品", "tiers": {"2": ["MP7 | Arrest"], "3": ["Dual Berettas | Duelist"]}},
                "col-b": {"id": "col-b", "cn": "垫子收藏品", "tiers": {"2": ["P250 | Filler"], "3": ["M4A1-S | CheapOut"]}},
            },
            "gold_cases": {
                "case-1": {"id": "case-1", "cn": "蝴蝶武器箱", "st_ok": True, "coverts": ["AK-47 | RedCovert"], "golds": ["★ Butterfly Knife | Fade"]},
            },
        }
        (self.root / te.CATALOG_FILE).write_text(json.dumps(cat), encoding="utf-8")

        mdb = sqlite3.connect(self.root / mm.DB_NAME)
        try:
            mm.init_db(mdb)
            with mdb:
                mdb.execute("INSERT OR REPLACE INTO meta VALUES('rate','7.0')")
                metas = [
                    ("MP7 | Arrest (Minimal Wear)", "MP7 | 逮捕者 (略有磨损)", "冲锋枪", "53080", "35579"),
                    ("P250 | Filler (Minimal Wear)", "P250 | 垫子 (略有磨损)", "手枪", "53081", "35580"),
                    ("Dual Berettas | Duelist (Factory New)", "双持贝瑞塔 | 决斗家 (崭新出厂)", "手枪", "53082", "35581"),
                    ("Dual Berettas | Duelist (Minimal Wear)", "双持贝瑞塔 | 决斗家 (略有磨损)", "手枪", "53083", "35582"),
                    ("M4A1-S | CheapOut (Factory New)", "M4A1 消音型 | 低产 (崭新出厂)", "步枪", "53084", "35583"),
                    ("M4A1-S | CheapOut (Minimal Wear)", "M4A1 消音型 | 低产 (略有磨损)", "步枪", "53085", "35584"),
                    ("AK-47 | RedCovert (Field-Tested)", "AK-47 | 隐秘红 (久经沙场)", "步枪", "53086", "35585"),
                    ("★ Butterfly Knife | Fade (Factory New)", "★ 蝴蝶刀 | 渐变之色 (崭新出厂)", "刀具", "53087", "35586"),
                ]
                for row in metas:
                    mdb.execute("INSERT INTO item_meta VALUES(?,?,?,?,?,NULL)", row)
            mm.upsert_quotes(mdb, [
                ("MP7 | Arrest (Minimal Wear)", "buff", "CNY", 15000, 15000, 14500, 14500, 50, 10000, 10000, 1, "https://buff.163.com/goods/35579", None),
                ("P250 | Filler (Minimal Wear)", "uu", "CNY", 2000, 2000, 1800, 1800, 100, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53081&gameId=730", None),
                ("Dual Berettas | Duelist (Factory New)", "uu", "CNY", 300000, 300000, 290000, 290000, 10, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53082&gameId=730", None),
                ("Dual Berettas | Duelist (Minimal Wear)", "uu", "CNY", 180000, 180000, 175000, 175000, 12, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53083&gameId=730", None),
                ("M4A1-S | CheapOut (Factory New)", "uu", "CNY", 40000, 40000, 38000, 38000, 20, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53084&gameId=730", None),
                ("M4A1-S | CheapOut (Minimal Wear)", "uu", "CNY", 25000, 25000, 24000, 24000, 20, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53085&gameId=730", None),
                ("AK-47 | RedCovert (Field-Tested)", "uu", "CNY", 200000, 200000, 195000, 195000, 15, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53086&gameId=730", None),
                ("★ Butterfly Knife | Fade (Factory New)", "uu", "CNY", 1400000, 1400000, 1380000, 1380000, 5, 10000, 10000, 1, "https://www.youpin898.com/market/goods-list?listType=10&templateId=53087&gameId=730", None),
            ])
        finally:
            mdb.close()

        ldb = sqlite3.connect(self.root / "live.sqlite")
        try:
            trial.init(ldb)
            instant.init(ldb)
            with ldb:
                ldb.execute(
                    "INSERT INTO listings(id, name, seen, usd, wear) VALUES(?,?,?,?,?)",
                    ("1056420700929263296", "MP7 | Arrest (Minimal Wear)", 10000, 20.0, 0.0715),
                )
        finally:
            ldb.close()

        te._CAT_CACHE.clear()
        te._SCAN_CACHE.clear()

    def test_parse_links_buff_uu_csfloat_and_inline_overrides(self):
        raw = "\n".join([
            "https://csfloat.com/item/1056420700929263296",
            "https://buff.163.com/goods/35579 0.0812 ¥152 ×4",
            "https://www.youpin898.com/market/goods-list?listType=10&templateId=53081&gameId=730 0.095 21元 ×5",
        ])
        parsed = tc.parse_tradeup_links(self.root, raw, now=10010, allow_live_fetch=False)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(len(parsed["slots"]), 10)
        self.assertEqual(parsed["slots"][0]["source"], "csfloat")
        self.assertAlmostEqual(parsed["slots"][0]["float"], 0.0715)
        self.assertEqual(parsed["slots"][1]["source"], "buff")
        self.assertAlmostEqual(parsed["slots"][1]["float"], 0.0812)
        self.assertEqual(parsed["slots"][1]["cost_cents"], 15200)
        self.assertEqual(parsed["slots"][5]["source"], "uu")
        self.assertEqual(parsed["slots"][5]["cost_cents"], 2100)

        # 用这 10 件（5 件解体厂 + 5 件垫子）做精确混炉模拟：各占 50% 概率
        sim = tc.simulate_custom_contract(self.root, parsed["slots"], now=10010)
        self.assertTrue(sim["ok"])
        self.assertTrue(sim["ready"])
        self.assertEqual(len(sim["outcomes"]), 2)
        probs = {o["mhn"]: o["prob"] for o in sim["outcomes"]}
        # (0.0715/0.5 + 4*0.0812/0.5 + 5*0.095/0.8)/10 = 0.138635 -> * 0.5 = 0.069318 (成功卡出崭新!)
        self.assertAlmostEqual(probs["Dual Berettas | Duelist (Factory New)"], 0.5)
        self.assertAlmostEqual(probs["M4A1-S | CheapOut (Factory New)"], 0.5)
        self.assertAlmostEqual(sim["outcomes"][0]["out_float"], 0.069318, places=4)
        self.assertGreater(sim["roi_pct"], 100.0)
        self.assertGreater(sim["ev_cents"], sim["total_cost"])

    def test_validation_and_5_red_to_gold(self):
        # 5 红出金
        reds = [
            dict(mhn="AK-47 | RedCovert (Field-Tested)", float=0.16, cost_cents=200000, source="uu")
            for _ in range(5)
        ]
        sim = tc.simulate_custom_contract(self.root, reds, now=10010)
        self.assertTrue(sim["ok"] and sim["ready"] and sim["is_gold"])
        self.assertEqual(sim["outcomes"][0]["mhn"], "★ Butterfly Knife | Fade (Factory New)")
        self.assertGreater(sim["roi_pct"], 100.0)

        # 混放不同品质应被拦截
        bad = [
            dict(mhn="MP7 | Arrest (Minimal Wear)", float=0.08, cost_cents=15000),
            dict(mhn="AK-47 | RedCovert (Field-Tested)", float=0.16, cost_cents=200000),
        ]
        sim_bad = tc.simulate_custom_contract(self.root, bad, now=10010)
        self.assertFalse(sim_bad["ok"])
        self.assertIn("品质一致", sim_bad["error"])

    def test_search_tradeable_skins(self):
        res = tc.search_tradeable_skins(self.root, "逮捕者", now=10010)
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["mhn"], "MP7 | Arrest (Minimal Wear)")

    def test_skip_header_and_step_real_orderbook_without_cloning_floor(self):
        import domestic_exact as de
        de.clear_exact_cache()
        # 模拟真实 BUFF 盘口：#1 ¥150 (0.1097)，#2 ¥199 (0.0712)，仅 2 件在售
        de._EXACT_CACHE["buff"]["MP7 | Arrest (Minimal Wear)"] = (10005, [
            dict(lid="b1", source="buff", mhn="MP7 | Arrest (Minimal Wear)", float=0.109740, cost_cents=15000, url="https://buff.163.com/goods/35579"),
            dict(lid="b2", source="buff", mhn="MP7 | Arrest (Minimal Wear)", float=0.071275, cost_cents=19900, url="https://buff.163.com/goods/35579"),
        ])
        raw = "【#1 解体厂收藏品】总成本 ¥1500\nhttps://buff.163.com/goods/35579 ×3"
        out = tc.parse_tradeup_links(self.root, raw, now=10010, allow_live_fetch=True)
        self.assertEqual(len(out["slots"]), 3)
        # 第 1 件用 ¥150 (0.10974)，第 2 件必须顺延到真实 ¥199 (0.071275)，绝不复制 ¥150；第 3 件超出真实在售数应报警！
        self.assertEqual(out["slots"][0]["cost_cents"], 15000)
        self.assertAlmostEqual(out["slots"][0]["float"], 0.109740)
        self.assertEqual(out["slots"][1]["cost_cents"], 19900)
        self.assertAlmostEqual(out["slots"][1]["float"], 0.071275)
        self.assertTrue(any("仅查到 2 件真实在售" in e for e in out["errors"]))
        de.clear_exact_cache()


if __name__ == "__main__":
    unittest.main()

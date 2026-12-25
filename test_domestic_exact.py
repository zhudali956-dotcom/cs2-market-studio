import tempfile
import unittest
from pathlib import Path

import domestic_exact as de


class DomesticExactTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_load_credentials_and_zero_network_when_empty(self):
        items, st = de.collect_all_domestic_exact(self.root, rate=7.0, now=10000)
        self.assertEqual(items, [])
        self.assertEqual(set(st.keys()), {"uu", "buff", "c5", "igxe"})
        self.assertTrue(all(v["state"] == "needs_auth" for v in st.values()))

        (self.root / de.CREDS_FILE).write_text(
            "# comment\nC5_APP_KEY=abc123\nBUFF_COOKIE='session=xyz'\nUU_TOKEN=tok999\nIGXE_COOKIE=ig=1\n",
            encoding="utf-8",
        )
        creds = de.load_credentials(self.root)
        self.assertEqual(creds["C5_APP_KEY"], "abc123")
        self.assertEqual(creds["BUFF_COOKIE"], "session=xyz")
        self.assertEqual(creds["UU_TOKEN"], "tok999")
        self.assertEqual(creds["IGXE_COOKIE"], "ig=1")

    def test_four_platform_exact_float_parsers(self):
        mhn = "AK-47 | Redline (Field-Tested)"
        buff_items = de.parse_buff_sell_orders(
            mhn, "33960",
            {"code": "OK", "data": {"items": [{"id": "b1", "price": "152.50", "asset_info": {"paintwear": "0.16123456"}}]}},
            7.0, 10000,
        )
        self.assertEqual(len(buff_items), 1)
        self.assertEqual((buff_items[0]["source"], buff_items[0]["cost_cents"]), ("buff", 15250))
        self.assertAlmostEqual(buff_items[0]["float"], 0.16123456)
        self.assertFalse(buff_items[0]["blind_buy"])

        uu_items = de.parse_uu_sell_orders(
            mhn, "1414",
            {"Code": 0, "Data": [{"id": "u1", "price": "149.00", "abrade": "0.158881"}]},
            7.0, 10000,
        )
        self.assertEqual(len(uu_items), 1)
        self.assertEqual((uu_items[0]["source"], uu_items[0]["cost_cents"]), ("uu", 14900))
        self.assertAlmostEqual(uu_items[0]["float"], 0.158881)

        c5_items = de.parse_c5_sell_orders(
            mhn, "22546",
            {"success": True, "data": {"list": [{"id": "c1", "price": "150.20", "assetInfo": {"wear": "0.1645"}}]}},
            7.0, 10000,
        )
        self.assertEqual(len(c5_items), 1)
        self.assertEqual((c5_items[0]["source"], c5_items[0]["cost_cents"]), ("c5", 15020))
        self.assertAlmostEqual(c5_items[0]["float"], 0.1645)

        ig_items = de.parse_igxe_sell_orders(
            mhn, "626470",
            {"succ": True, "d_list": [{"id": "i1", "unit_price": 151.0, "exterior_wear": "0.1721"}]},
            7.0, 10000,
        )
        self.assertEqual(len(ig_items), 1)
        self.assertEqual((ig_items[0]["source"], ig_items[0]["cost_cents"]), ("igxe", 15100))
        self.assertAlmostEqual(ig_items[0]["float"], 0.1721)
        # 401 未登录应返回空列表
        self.assertEqual(de.parse_igxe_sell_orders(mhn, "626470", {"succ": False, "code": 401}, 7.0, 10000), [])

    def test_rolling_cache_rotation_and_ttl(self):
        de.clear_exact_cache()
        targets = [{"mhn": f"Skin {i}", "template": str(i)} for i in range(6)]
        b1 = de._pick_stale_targets("uu", targets, now=1000, limit=2)
        self.assertEqual([x["mhn"] for x in b1], ["Skin 0", "Skin 1"])
        de._EXACT_CACHE["uu"]["Skin 0"] = (1000, [{"lid": "u0"}])
        de._EXACT_CACHE["uu"]["Skin 1"] = (1000, [{"lid": "u1"}])
        # 下一轮应自动轮巡未缓存的 Skin 2, Skin 3
        b2 = de._pick_stale_targets("uu", targets, now=1200, limit=2)
        self.assertEqual([x["mhn"] for x in b2], ["Skin 2", "Skin 3"])
        # TTL 内应保留缓存，超过 TTL 自动淘汰
        self.assertEqual(len(de._collect_cached_items("uu", {x["mhn"] for x in targets}, now=1500)), 2)
        self.assertEqual(len(de._collect_cached_items("uu", {x["mhn"] for x in targets}, now=1000 + de.CACHE_TTL_SEC + 1)), 0)
        de.clear_exact_cache()


if __name__ == "__main__":
    unittest.main()

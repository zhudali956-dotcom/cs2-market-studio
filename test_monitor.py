import sqlite3
import unittest
from datetime import datetime, UTC

import monitor

T = 1797900000
NAME = "AWP | Mortis (Factory New)"


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


def sample(t, price=70, count=100, usd=10, skew=0):
    return {"count": 1, "updated_at": iso(t), "data": {NAME: {
        "csfloat": {"currency": "USD", "ask": usd, "sell_order_count": 8,
                    "updated_at": iso(t - skew)},
        "youpin": {"currency": "USD", "ask": price / 7, "ask_volume": count,
                   "native_currency": {"code": "CNY", "ask": price, "bid": price - 1},
                   "updated_at": iso(t)},
        "links": {"youpin": "https://youpin898.com/market/goods-list?templateId=2611"}
    }}}


class MonitorTest(unittest.TestCase):
    def test_snapshot_fetch_uses_public_market_only(self):
        from unittest.mock import patch
        import requests
        with patch.dict("os.environ",{"OPENSKIN_PROXY":"http://127.0.0.1:7890"}), patch("requests.get") as get:
            get.return_value.json.return_value=sample(T)
            self.assertEqual(monitor.download(),sample(T))
            self.assertEqual(get.call_args.args[0],"https://api.openskin.dev/v1/prices/all")
            self.assertEqual(get.call_args.kwargs["proxies"]["https"],"http://127.0.0.1:7890")
            get.return_value.raise_for_status.side_effect=requests.HTTPError("403")
            with self.assertRaises(requests.HTTPError):
                monitor.download()
            self.assertEqual(get.call_count,2)

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        monitor.init(self.db, {NAME: ["枪械", "死神 <测试>"]})

    def save(self, t, **kwargs):
        return monitor.ingest(self.db, sample(t, **kwargs), t)

    def last(self):
        return self.db.execute("SELECT * FROM quotes ORDER BY batch DESC LIMIT 1").fetchone()

    def test_replay_and_rewind(self):
        self.save(T)
        self.save(T)
        self.save(T - 5)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quotes").fetchone()[0], 1)

    def test_invalid_snapshot_leaves_history_intact(self):
        self.save(T)
        for invalid in [{}, {"data": {}, "count": 0, "updated_at": iso(T+1)},
                        dict(sample(T+1), count=5), sample(T+600)]:
            with self.assertRaises(ValueError):
                monitor.ingest(self.db, invalid, T+1)
        self.assertEqual(self.last()["batch"], T)

    def test_wrong_currency_and_missing_price(self):
        monitor.init(self.db, {"其他": ["探员", "其他"]})
        self.save(T)
        d = sample(T+3600, 80)
        d["data"]["其他"] = sample(T+3600)["data"][NAME]
        d["count"] = 2
        d["data"][NAME]["youpin"]["native_currency"]["code"] = "USD"
        d["data"][NAME]["csfloat"] = None
        monitor.ingest(self.db, d, T+3600)
        r = self.db.execute("SELECT * FROM quotes WHERE item=1 ORDER BY batch DESC LIMIT 1").fetchone()
        self.assertIsNone(r["uu"])
        self.assertIsNone(r["cf"])
        self.assertIsNone(r["move"])
        self.assertIsNone(r["spread"])

    def test_empty_market_is_rejected(self):
        self.save(T)
        d = sample(T+3600)
        d["data"][NAME] = {}
        with self.assertRaises(ValueError):
            monitor.ingest(self.db, d, T+3600)
        self.assertEqual(self.last()["batch"], T)

    def test_report(self):
        from report import render
        self.save(T, price=70)
        self.save(T+3600, price=84)
        html = render(self.db)
        self.assertNotIn("死神 <测试>", html)
        self.assertIn("死神 &lt;测试&gt;", html)
        self.assertIn("templateId=2611", html)
        self.assertIn("AWP%20%7C%20Mortis", html)
        self.assertIn("+20.00%", html)
        self.assertIn("待复核", html)
        self.save(T+7200, usd=0)
        self.assertIn("缺价", render(self.db))

    def test_unverified_bids_do_not_rank_skins(self):
        from report import render
        monitor.init(self.db, {"Other": ["刀", "第二件"]})
        d = sample(T, price=84)
        d["data"][NAME]["youpin"]["native_currency"]["bid"] = 50.23
        d["data"]["Other"] = sample(T, price=80)["data"][NAME]
        d["count"] = 2
        monitor.ingest(self.db, d, T)
        html = render(self.db)
        self.assertIn("磨损未核", html)
        self.assertNotIn("<td>50.23</td>", html)
        self.assertLess(html.index("死神"), html.index("第二件"))

    def test_only_matching_float_counts_even_at_same_price(self):
        from wear import depth
        orders = [("磨损：0.15-0.38", 3, 158), ("磨损：0.21-0.30", 3, 158),
                  ("磨损：不限", 1, 155), ("", 20, 157)]
        self.assertEqual(depth("0.35919687151908875", orders), {158: 3, 155: 1})
        self.assertEqual(depth("0.2399", orders), {158: 6, 155: 1})

    def test_unclear_wear_requires_review(self):
        from wear import depth
        orders = [("磨损：0.15-0.30", 2, 157), ("磨损：0.15-0.38 限模板", 1, 158)]
        for value in [None, "0.30", "0.30000000000000001", "0.38", "NaN", "-1"]:
            self.assertEqual(depth(value, orders), {})
        self.assertEqual(depth("0.29999999999999999", orders), {157: 2})

    def test_up_down_and_inventory_delta(self):
        self.save(T, price=100)
        self.save(T+3600, price=105, count=80)
        self.assertAlmostEqual(self.last()["move"], 5)
        self.assertEqual(self.last()["stock_delta"], -20)
        self.save(T+7200, price=90, count=110)
        self.assertAlmostEqual(self.last()["move"], -14.285714, places=5)
        self.assertEqual(self.last()["stock_delta"], 30)

    def test_no_comparison_across_gap(self):
        self.save(T)
        self.save(T+10800, price=80)
        self.assertIsNone(self.last()["move"])

    def test_skew_and_staleness(self):
        self.save(T, price=84, skew=601)
        self.assertEqual(self.last()["state"], "错时")
        self.assertAlmostEqual(self.last()["spread"], 20)
        self.save(T+3600, price=84, skew=3601)
        self.assertIsNone(self.last()["spread"])
        self.assertEqual(self.last()["state"], "过期")
        self.save(T+7200, price=84, skew=-5)
        self.assertIsNone(self.last()["spread"])

    def test_new_crossing_only(self):
        self.save(T, price=84)
        self.assertEqual(self.last()["state"], "待复核")
        self.assertEqual(self.last()["is_new"], 0)
        self.save(T+3600, price=84)
        self.assertEqual(self.last()["is_new"], 0)
        self.save(T+7200, price=70)
        self.save(T+10800, price=84)
        self.assertEqual(self.last()["is_new"], 1)

    def test_sync_returns_without_new_crossing(self):
        from report import render
        self.save(T, price=84, skew=900)
        self.save(T+3600, price=85)
        self.assertEqual(self.last()["is_new"], 0)
        self.assertIn("<td>恢复同步</td>", render(self.db))

    def test_crossing_after_low_delayed_price(self):
        from qq_preview import preview
        self.save(T, price=70, skew=900)
        self.save(T+3600, price=74.9)
        self.assertEqual(self.last()["is_new"], 1)
        self.assertIn("新增待复核 1", preview(self.db))

    def test_missing_or_old_baseline_is_separate(self):
        from qq_preview import preview
        self.save(T, price=70)
        self.save(T+3600, usd=0)
        self.save(T+7200, price=84)
        self.assertEqual(self.last()["is_new"], 0)
        self.assertIn("基准不足 1", preview(self.db))
        self.save(T+18000, price=90)
        self.assertEqual(self.last()["is_new"], 0)
        self.assertIn("基准不足 1", preview(self.db))

    def test_crossed_order_book_requires_separate_review(self):
        d = sample(T, price=84)
        d["data"][NAME]["youpin"]["native_currency"]["bid"] = 100
        monitor.ingest(self.db, d, T)
        self.assertEqual(self.last()["state"], "求购倒挂")
        self.assertEqual(self.last()["is_new"], 0)

    def test_no_conversion_without_usd_equivalent(self):
        d = sample(T)
        del d["data"][NAME]["youpin"]["ask"]
        monitor.ingest(self.db, d, T)
        self.assertIsNone(self.last()["spread"])
        self.assertEqual(self.last()["uu"], 70)

    def test_low_prices_use_batch_rate_not_rounded_usd(self):
        d = sample(T, price=0.03, usd=0.01)
        d["data"][NAME]["youpin"]["ask"] = 0
        for i in range(51):
            key = str(i)
            d["data"][key] = sample(T, price=700)["data"][NAME]
            monitor.init(self.db, {key: ["刀", key]})
        d["data"]["0"]["youpin"]["ask"] = 200
        d["count"] = len(d["data"])
        monitor.ingest(self.db, d, T)
        row = self.db.execute("SELECT * FROM quotes WHERE item=1").fetchone()
        self.assertAlmostEqual(row["spread"], -57.142857, places=5)
        from report import render
        self.assertIn("≈¥0.07", render(self.db))

    def test_source_interval_despite_cache_delay(self):
        monitor.ingest(self.db, sample(T), T)
        d = sample(T+60, price=80)
        d["data"][NAME]["youpin"]["updated_at"] = iso(T-3600)
        monitor.ingest(self.db, d, T+60)
        self.assertIsNone(self.last()["move"])
        self.save(T+600, price=88)
        self.assertAlmostEqual(self.last()["move"], 10)

    def test_unchanged_source_time_is_not_a_new_move(self):
        self.save(T)
        d = sample(T+60, 80)
        d["data"][NAME]["youpin"]["updated_at"] = iso(T)
        monitor.ingest(self.db, d, T+60)
        self.assertIsNone(self.last()["move"])

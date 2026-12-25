import tempfile
import unittest
from pathlib import Path

import firepulse_sync as fp
import whale_radar as wr


class FirePulseSyncTest(unittest.TestCase):
    def test_sync_whales_and_daily_history_backfill(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = 1798200000
            db = wr.connect(root)
            try:
                def fake_post(url, body):
                    if url == fp.CANDIDATES_URL:
                        return {
                            "code": 200,
                            "data": {
                                "pagination": {"currentPage": 1, "totalPages": 1},
                                "candidates": [
                                    {
                                        "steamId": "76561198000000001",
                                        "displayName": "大户A",
                                        "totalCount": 816,
                                        "totalValue": 1703000.5,
                                        "isHidden": False,
                                        "tags": ["合纵 92件", "抽象派 1337 126件"],
                                    },
                                    {
                                        "steamId": "76561198000000002",
                                        "displayName": "小散户",
                                        "totalCount": 20,
                                        "totalValue": 12000.0,
                                        "isHidden": False,
                                        "tags": [],
                                    },
                                ],
                            },
                        }
                    if url == fp.MARKET_LIST_URL:
                        return {
                            "code": 200,
                            "data": [
                                {"id": "5145284535853043890", "market_hash_name": "M4A4 | The Coalition (Factory New)", "name": "M4A4 | 合纵 (崭新出厂)"}
                            ],
                        }
                    if url == fp.SERIES_BATCH_URL:
                        t_ms = [(now - 10 * 86400) * 1000, (now - 9 * 86400) * 1000]
                        m = body["metric"]
                        if m in ("ask", "bid"):
                            return {"t": t_ms, "items": [{"series": "i:5145284535853043890@all", "shape": "ohlc", "c": [8200.0, 8500.5]}]}
                        return {"t": t_ms, "items": [{"series": "i:5145284535853043890@all", "shape": "line", "v": [450, 420]}]}
                    raise AssertionError(url)

                # 1. 只入池 >= ¥5万大户，跳过 ¥1.2万小散户
                res = fp.sync_whales(db, now, post_fn=fake_post)
                self.assertEqual(res["ge5w"], 1)
                self.assertEqual(res["added"], 1)
                row = db.execute("SELECT label, tier, total_value, origin, pan_note FROM whales WHERE id='76561198000000001'").fetchone()
                self.assertEqual(row["label"], "大户A")
                self.assertEqual(row["tier"], "S")
                self.assertEqual(row["total_value"], 170_300_050)
                self.assertEqual(row["origin"], "firepulse")
                self.assertIn("合纵 92件", row["pan_note"])
                self.assertIsNone(db.execute("SELECT 1 FROM whales WHERE id='76561198000000002'").fetchone())

                # 2. 同步目录映射与 30 天历史日线
                n_cat = fp.sync_catalog_pages(db, now, pages=1, post_fn=fake_post, delay_sec=0)
                self.assertEqual(n_cat, 1)
                n_hist = fp.sync_history_for_names(db, ["M4A4 | The Coalition (Factory New)"], now, days=15, post_fn=fake_post)
                self.assertEqual(n_hist, 1)
                dp = fp.load_daily_prices(db, "M4A4 | The Coalition (Factory New)")
                self.assertEqual(len(dp), 2)
                self.assertIn(820000, dp.values())
                self.assertIn(850050, dp.values())
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()

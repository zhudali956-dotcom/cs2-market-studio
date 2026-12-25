import tempfile
import unittest
from pathlib import Path

import steamdt_sync as sdt
import whale_radar as wr


class SteamDTSyncTest(unittest.TestCase):
    def test_broad_index_and_item_kline_sync(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / sdt.ENV_FILE).write_text("STEAMDT_API_KEY=dummy_test_key\n", encoding="utf-8")
            now = 1798200000
            db = wr.connect(root)
            try:
                def fake_call(key, path, body):
                    self.assertEqual(key, "dummy_test_key")
                    if path == sdt.BROAD_INDEX_PATH:
                        return {
                            "success": True,
                            "data": {
                                "broadMarketIndex": 769.82,
                                "diffYesterday": 31.12,
                                "diffYesterdayRatio": 4.2128,
                                "updateTime": now - 60,
                                "historyMarketIndexList": [[now - 7200, 765.0], [now - 3600, 769.82]],
                            },
                        }
                    if path == sdt.ITEM_KLINE_PATH:
                        return {
                            "success": True,
                            "data": [
                                [str(now - 5 * 86400), 3100.0, 3566.0, 3630.0, 3100.0],
                                [str(now - 4 * 86400), 3566.0, 4788.0, 4788.0, 3500.0],
                            ],
                        }
                    raise AssertionError(path)

                b = sdt.sync_broad_index(db, root, now, call_fn=fake_call)
                self.assertEqual(b["index"], 769.82)
                self.assertEqual(b["ratio"], 4.21)
                loaded = sdt.load_broad_index(db)
                self.assertEqual(loaded["index"], 769.82)
                self.assertEqual(len(loaded["history"]), 2)

                n = sdt.sync_kline_for_names(db, root, ["M4A4 | Falak (Factory New)"], now, delay_sec=0, call_fn=fake_call)
                self.assertEqual(n, 1)
                dp = sdt.load_daily_prices(db, "M4A4 | Falak (Factory New)")
                self.assertEqual(len(dp), 2)
                self.assertIn(356600, dp.values())
                self.assertIn(478800, dp.values())
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()

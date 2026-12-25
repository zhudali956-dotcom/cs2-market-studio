import sqlite3
import tempfile
import unittest
from pathlib import Path

import multi_market as mm
import whale_radar as wr

SID1 = "76561198000000001"
SID2 = "76561198000000002"


class WhaleRadarTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = wr.connect(self.root)
        self.addCleanup(self.db.close)
        mdb = sqlite3.connect(self.root / mm.DB_NAME)
        try:
            mm.init_db(mdb)
            mm.upsert_quotes(mdb, [
                ("AK-47 | Redline (Field-Tested)", "uu", "CNY", 16000, 16000, None, None, 200, 10000, 10000, 1, "", None),
                ("M4A4 | The Coalition (Factory New)", "uu", "CNY", 102000, 102000, None, None, 120, 10000, 10000, 1, "", None),
            ])
        finally:
            mdb.close()

    def test_bulk_parse_and_inventory_radar_rebuild(self):
        valid, invalid = wr.parse_bulk_targets(f"{SID1}\nhttps://steamcommunity.com/profiles/{SID2}/\nbad")
        self.assertEqual(valid, [SID1, SID2])
        self.assertEqual(invalid, ["bad"])

        wr.enroll_whale(self.db, SID1, "大商甲", tier="S", now=9000)
        wr.enroll_whale(self.db, SID2, "大商乙", tier="A", now=9000)
        wr.save_whale_inventory(self.db, self.root, SID1, [dict(assetid="1", name="AK-47 | Redline (Field-Tested)", cn="AK红线", qty=2)], 9500)
        wr.save_whale_inventory(self.db, self.root, SID2, [dict(assetid="2", name="AK-47 | Redline (Field-Tested)", cn="AK红线", qty=1)], 9500)

        wr.save_whale_inventory(self.db, self.root, SID1, [dict(assetid=str(i), name="AK-47 | Redline (Field-Tested)", cn="AK红线", qty=1) for i in range(1, 7)], 10000)
        wr.save_whale_inventory(self.db, self.root, SID2, [dict(assetid=str(i), name="AK-47 | Redline (Field-Tested)", cn="AK红线", qty=1) for i in range(10, 15)], 10000)

        cnt = wr.rebuild_radar(self.db, self.root, 10005)
        self.assertEqual(cnt, 1)
        snap = wr.web_snapshot(self.root, 10005)
        self.assertEqual(snap["summary"]["totalWhales"], 2)
        self.assertEqual(snap["radar"][0]["total_qty"], 11)
        self.assertEqual(snap["radar"][0]["buyers_7d"], 2)

        det = wr.item_detail(self.root, "AK-47 | Redline (Field-Tested)", 10005)
        self.assertEqual(len(det["holders"]), 2)
        acc = wr.account_detail(self.root, SID1, 10005)
        self.assertEqual(acc["total_items"], 6)
        self.assertEqual(len(acc["holdings"]), 1)

    def test_follow_signal_and_t_signals_and_profile_privacy(self):
        self.assertTrue(wr.is_profile_private("private"))
        self.assertFalse(wr.is_profile_private("public"))
        good = wr.compute_follow_signal(holder_count=6, total_qty=50, chg_7d=0.04, buy_14d=24, sell_14d=2, buy_days=4, originator_buyers=2)
        bad = wr.compute_follow_signal(holder_count=6, total_qty=50, chg_7d=0.35, buy_14d=2, sell_14d=30, buy_days=1)
        self.assertEqual(good["grade"], "S")
        self.assertEqual(bad["grade"], "D")
        self.assertGreater(good["score"], bad["score"] + 30)

        now = 20_000 * 86400
        wr.enroll_whale(self.db, SID1, "测试巨鲸", tier="S", now=now - 5 * 86400)
        with self.db:
            self.db.execute("UPDATE whales SET last_ok=?, total_value=150000000 WHERE id=?", (now - 60, SID1))
            self.db.execute("INSERT INTO whale_events(steam_id,at,name,cn,cat,delta,est_value,action) VALUES(?,?,?,?,?,?,?,?)",
                            (SID1, now - 600, "AK-47 | Redline (Field-Tested)", "AK红线", "步枪/狙击", -15, 240000, "sell"))
        n = wr.compute_whale_t_signals(self.db, self.root, now, prices={"AK-47 | Redline (Field-Tested)": (16000, 200)}, chg7d={})
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()

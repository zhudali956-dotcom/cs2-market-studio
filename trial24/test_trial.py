import unittest
import sqlite3
from trial24 import trial as t


class TrialTest(unittest.TestCase):
    def test_retry_after(self):
        self.assertEqual(t.retry_delay("120"),120)
        self.assertGreaterEqual(t.retry_delay(None),300)
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        t.init(self.db)

    def test_shared_budget_debits_before_network_and_persists(self):
        for i in range(180):
            self.assertTrue(t.reserve(self.db, 100+i, "新单" if i%3 else "重点"))
        self.assertFalse(t.reserve(self.db, 300, "重点"))
        self.assertTrue(t.reserve(self.db, 3701, "新单"))

    def test_reserve_and_auth_stop(self):
        t.block(self.db, "cf", 1100)
        self.assertFalse(t.reserve(self.db, 1099, "新单"))
        self.assertTrue(t.reserve(self.db, 1101, "重点"))
        t.block(self.db, "cf", 9000)
        t.block(self.db, "cf", 1300)
        self.assertFalse(t.reserve(self.db, 1500, "新单"))

    def test_equal_prices_unknown_limits_and_duplicates(self):
        orders = [["a",156,3,"不限"],["b",156,1,"不限"],["a",156,3,"不限"],
                  ["c",323,1,"0.15-0.16"],["d",189,2,None],["e",168,2,"0.2-0.35"]]
        result = t.match(0.35, orders)
        self.assertEqual(result, (156,4))
        self.assertIsNone(t.match(0.35, orders[-2:]))
        self.assertIsNone(t.match(None, orders))
        self.assertEqual(t.match(0.151,orders),(323,1))

    def test_unknown_constraints(self):
        row = dict(purchaseNo="x", purchasePrice=1930, surplusQuantity=1,
                   abradeText="不限", typeId=-1, templateId="43812")
        self.assertEqual(t.order(row,43812), ["x",1930,1,"不限"])
        self.assertIsNone(t.order(row,1414))
        self.assertIsNone(t.order(dict(row,fadeText="限制"),43812)[3])
        self.assertIsNone(t.order(dict(row,abradeText=None),43812)[3])

    def test_feed_excludes_initial_and_deduplicates(self):
        first = [["x","AK",1,0.2,900]]
        self.assertEqual(t.feed(self.db,first,1000,50), (0,False))
        second = [["y","AK",1,0.2,1010]]+first
        self.assertEqual(t.feed(self.db,second,1050,50), (1,False))
        self.assertEqual(t.feed(self.db,second,1051,50), (0,False))
        self.assertEqual(t.feed(self.db,[["z","AK",2,0.3,1060]],1100,1), (1,True))
        self.assertEqual(self.db.execute("select count(*) from listings").fetchone()[0],3)

    def test_out_of_window_and_mismatched_data(self):
        self.assertFalse(t.comparable(100, 200))
        self.assertTrue(t.comparable(100, 130))
        self.assertFalse(t.comparable(100, 131))
        self.assertFalse(t.comparable(None, 100))

    def test_partial_match_is_not_full_depth(self):
        from trial24.run import pairs
        t.log(self.db,0,"cf","1414",1000,301,"ok",dict(rows=[["x",t.WATCH["1414"],22.97,0.3488,740]]))
        t.log(self.db,0,"uu","1414",1010,800,"ok",dict(offers=[["1",160,.3,800]],
              orders=[["a",156,3,"不限"],["b",156,1,"不限"]],complete=False,buy_at=1012))
        row=list(pairs(self.db))[0]
        self.assertEqual(row["bid"],(156,4))
        self.assertFalse(row["complete"])
        self.assertEqual(row["skew"],10)

    def test_old_order_book_cannot_confirm(self):
        from trial24.run import pairs
        t.log(self.db,0,"cf","1414",1000,200,"ok",dict(rows=[["x",t.WATCH["1414"],22,.35,900]]))
        t.log(self.db,0,"uu","1414",1002,400,"ok",dict(offers=[["1",160,.3,800]],
              orders=[["a",156,3,"不限"]],complete=True,buy_at=1034))
        self.assertIsNone(list(pairs(self.db))[0]["bid"])

    def test_hard_end_and_missed_ticks(self):
        from trial24.run import current_slot
        self.assertIsNone(current_slot(1000,999))
        self.assertEqual(current_slot(1000,1182),3)
        self.assertIsNone(current_slot(1000,87400))

    def test_cadence_switch_no_double_count(self):
        from trial24.run import schedule, targets
        self.assertEqual(schedule(62*60+45,63), (62,False,63))
        self.assertEqual(schedule(63*60,63), (63,False,63.5))
        self.assertEqual(schedule(63*60+31,63), (63.5,False,64))
        self.assertEqual(schedule(66*60+20,63), (66,True,66.5))
        self.assertEqual(targets(86400,63), (2817,1500))
        self.assertEqual(targets(86400,None), (1440,2880))
        self.assertEqual(targets(63*60+1,63), (64,126))

    def test_clock_offset_corrects_observation_not_listing_time(self):
        from trial24.bridge import calibrate
        row={"at":1008,"buy_at":1012,"offers":[["1",13,.25,1000000]]}
        calibrate(row,-7.8)
        self.assertEqual(row['at'],1000.2)
        self.assertEqual(row['buy_at'],1004.2)
        self.assertEqual(row['offers'][0][-1],1000000)

import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import uu_market
import uu_worker
from trial24 import trial,server_uu,instant


class PacingTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        uu_market.init(self.db)
        self.m=uu_worker.Market(None,self.db,{},set())
        self.now=1000
        for name,f in (("time",lambda:self.now),("sleep",self.sleep)):
            p=patch("time."+name,f)
            p.start()
            self.addCleanup(p.stop)
        self.ref=dict(template=1414,name=trial.WATCH["1414"],cn="红线")

    def sleep(self,s):
        self.now+=s

    def test_spacing_survives_restart_and_does_not_queue_late(self):
        self.assertTrue(self.m.reserve("列表",1100))
        self.assertTrue(self.m.reserve("求购",1100))
        self.assertEqual(self.now,1003)
        m=uu_worker.Market(None,self.db,{},set())
        self.assertTrue(m.reserve("搜索",1100))
        self.assertEqual(self.now,1006)
        self.assertFalse(m.reserve("求购",1012))
        self.assertEqual(self.now,1006)
        self.assertTrue(m.reserve("求购",1100))
        self.assertEqual(self.now,1013)

    def test_same_book_is_reused_without_changing_time(self):
        def get(p,tid,row,deep,deadline,direct):
            self.assertFalse(deep)
            self.assertTrue(direct)
            row.update(orders=[{"purchaseNo":"1"}],buy_at=self.now,total=20)
        with patch.object(server_uu,"buy_book",side_effect=get) as fetch:
            a,b,c={},{},{}
            self.m.book(None,"1414",a,1030)
            self.now+=18
            self.m.book(None,"1414",b,1048)
            self.assertEqual(b["buy_at"],1000)
            self.assertEqual(fetch.call_count,1)
            self.now+=14
            self.m.book(None,"1414",c,1062)
            self.assertEqual(fetch.call_count,2)

    def test_shared_retry_after(self):
        self.m.throttle("搜索",1,self.now,"120")
        self.assertFalse(self.m.reserve("求购",1200))
        m=uu_worker.Market(None,self.db,{},set())
        self.assertFalse(m.reserve("列表",1200))
        self.assertEqual(self.now,1000)

    def test_trend_shares_page_gap_and_rejects_stale_payload(self):
        self.m.reserve("列表",1100)
        data={"timestamp":1003000,"data":{"tradeDataList":[{"price":"99"}]}}
        with patch.object(server_uu,"capture",return_value=data) as capture:
            self.assertEqual(self.m.trend(None,"1414",1020),[{"price":"99"}])
            self.assertEqual(self.now,1003)
            self.assertEqual(capture.call_args.kwargs["params"],{"templateId":"1414","day":"7","orderType":"1"})
            self.now+=30
            self.assertEqual(self.m.trend(None,"1414",1050),[])
            capture.side_effect=server_uu.Stop()
            self.assertEqual(self.m.trend(None,"1414",1050),[])
            self.assertEqual(self.m.trend(None,"1414",1050),[])
            self.assertEqual(capture.call_count,3)

    def test_only_current_overseas_pairs_get_fixed_books(self):
        d=sqlite3.connect(":memory:")
        self.addCleanup(d.close)
        trial.init(d)
        for tid,at,status in [("1414",999,"ok"),("2611",950,"ok"),("53364",999,"已暂停")]:
            trial.log(d,120,"cf",tid,at,15,status,dict(rows=[["x",trial.WATCH[tid],20,.32,900]]))
        def read(p,tid,row,deadline):
            row.update(buy_at=1001,total=0,orders=[])
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(TimeoutError=TimeoutError)}), \
                patch.object(server_uu,"buy_book") as unpaced:
            for _ in range(2):
                server_uu.book_round(None,d,1000-120*60,120,None,None,read)
            unpaced.assert_not_called()
        self.assertEqual([r[0] for r in d.execute("select item from samples where source='book'")],["1414"])

    def test_search_cache_is_bound_to_template_and_name(self):
        key=("1414",self.ref["name"])
        self.m.remember(self.m.quotes,key,dict(at=990,list_price=15700,stock=222,orders=[]))
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(Error=RuntimeError)}), \
                patch.object(self.m,"reserve",return_value=False) as gate:
            data=self.m.lookup(self.ref,1030)
            data["orders"].append("不要混用求购")
            self.assertEqual(self.m.lookup(self.ref,1030)["orders"],[])
            gate.assert_not_called()
            self.assertIsNone(self.m.lookup(dict(self.ref,template=99),1030))
            self.assertIsNone(self.m.lookup(dict(self.ref,name="other"),1030))
            self.now=1016
            self.assertIsNone(self.m.lookup(self.ref,1030))
            self.assertEqual(gate.call_count,3)

    def test_login_required_stops_and_does_not_cache(self):
        def reject(p,tid,row,*args,**kwargs):
            row.update(guest=True,issue="需要登录")
        with patch.object(server_uu,"buy_book",side_effect=reject),self.assertRaises(server_uu.Stop):
            self.m.book(None,"1414",{},1030)
        self.assertFalse(self.m.books)

    def test_throttled_book_blocks_list_and_search(self):
        p=SimpleNamespace(_uu_backoff=1160)
        def reject(p,tid,row,*args,**kwargs):
            row.update(issue="求购限流")
        with patch.object(server_uu,"buy_book",side_effect=reject):
            self.m.book(p,"1414",{},1030)
        self.assertGreaterEqual(self.m.until,1160)
        self.assertFalse(self.m.reserve("列表",1200))
        self.assertFalse(self.m.reserve("搜索",1200))

    def test_fresh_list_avoids_search(self):
        self.db.execute("INSERT INTO items VALUES(1,1414,?)",(self.ref['name'],))
        self.db.execute("INSERT INTO quotes VALUES(1,1,994,15500,110,'步枪',1,994)")
        with patch.object(self.m,"lookup") as lookup,patch.object(self.m,"book") as book:
            page=instant.collect_page(None,self.ref,1000,1030,self.db,self.m.lookup,self.m.book)
            self.assertEqual(page["at"],994)
            lookup.assert_not_called()
            book.assert_called_once()


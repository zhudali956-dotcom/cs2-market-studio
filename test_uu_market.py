import sqlite3
import unittest

import uu_market as m

N = 'AK-47 | Redline (Field-Tested)'
CAT = {N: ['枪械', '红线'], 'Other': ['刀', '另一款']}


def item(price, stock=50, name=N, tid=1414):
    return dict(commodityHashName=name, id=tid, price=price, onSaleCount=stock)


class QuoteTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        m.init(self.db)

    def page(self, rid, ts, *items, page=1):
        return m.save_page(self.db, CAT, rid, '步枪', page, ts-1, ts, items)

    def seq(self, prices, minutes=5):
        for i,p in enumerate(prices):
            ts=10000+i*minutes*60
            rid=m.begin(self.db,ts-2)
            self.page(rid,ts,item(p))
            m.finish(self.db,rid,ts+1)
        return [tuple(r) for r in self.db.execute("SELECT direction,stage,base FROM signals")]

    def test_rise_confirm_only_once(self):
        self.assertEqual(self.seq([100,100,100,103,103,104,106]),[(1,'确认',10000)])

    def test_false_jump(self):
        self.assertEqual(self.seq([100,100,100,103,100]),[(1,'取消',10000)])

    def test_drop_and_decimal_boundary(self):
        self.assertEqual(self.seq([100,100,100,97,97]),[(-1,'确认',10000)])
        self.assertEqual(m.minor('10.29'),1029)

    def test_missing_not_zero(self):
        self.assertEqual(self.seq([100,100,100,None,0]),[])

    def test_duplicate_page_and_first_valid_pair(self):
        self.seq([100,100,100])
        rid=m.begin(self.db,10899)
        self.page(rid,10900,item(0),item(103,42))
        self.page(rid,10901,item(107,41),page=2)
        self.assertEqual(tuple(self.db.execute('SELECT price,stock FROM quotes WHERE rid=?',(rid,)).fetchone()),(10300,42))
        self.assertEqual(self.db.execute('SELECT stage FROM signals').fetchone()[0],'候选')
        self.assertEqual(self.db.execute('SELECT sum(duplicates) FROM pages').fetchone()[0],1)

    def test_gap_and_missing_reset(self):
        self.seq([100,100,100,103])
        rid=m.begin(self.db,12398)
        self.page(rid,12400,item(103))
        self.assertEqual(self.db.execute('SELECT stage FROM signals').fetchone()[0],'过期')

    def test_abort_and_changed_spec(self):
        self.seq([100,100,100,103])
        rid=m.begin(self.db,11199)
        self.page(rid,11200,item(103,name="Other"))
        m.finish(self.db,rid,11201,'中止')
        self.assertEqual(self.db.execute("select count(*) from signals where stage='确认'").fetchone()[0],0)

    def test_slow_move(self):
        self.seq([100]*3 + [round(100*1.004**i,2) for i in range(1,13)])
        self.assertEqual(self.db.execute("select window from signals where stage='确认'").fetchone()[0],60)

    def test_3h_and_6h_with_only_1pct_per_hour(self):
        self.seq([100+round(i*.09,2) for i in range(39)])
        self.assertEqual(self.db.execute("select window from signals where stage='确认'").fetchone()[0],180)

    def test_six_hour_baseline(self):
        self.seq([100+round(i*.05,2) for i in range(76)])
        self.assertEqual(self.db.execute("select window from signals where stage='确认'").fetchone()[0],360)

    def test_lost_page_patch_by_id(self):
        r=m.begin(self.db,9900)
        self.page(r,10000,item(100),page=4)
        m.finish(self.db,r,10001)
        rid=m.begin(self.db,10298)
        self.assertEqual(m.repairs(self.db,rid,{'步枪':8},{N},5),[('步枪',4),('步枪',3),('步枪',5)])
        self.page(rid,10300,item(99),page=3)
        self.assertEqual(m.repairs(self.db,rid,{'步枪':8},{N},5),[])

    def test_detail_limit_cannot_erase_price(self):
        rid=m.begin(self.db,10000)
        self.page(rid,10001,item(75))
        m.failure(self.db,rid,'详情',1,10001,10002,'429')
        self.assertEqual(self.db.execute("select price from quotes").fetchone()[0],7500)
        self.assertEqual(self.db.execute("select count(*) from details").fetchone()[0],0)
        self.assertGreaterEqual(m.pause("120",1),120)
        self.assertGreater(m.pause(None,2),m.pause(None,1))

    def test_page_validation_and_matching(self):
        from uu_worker import parse, Limited
        payload=dict(Code=0,TotalCount=21,HasNext=True,Data=[item(100)]*20)
        params=dict(pageIndex=1,pageSize=20,filterMap={"Type":["CSGO_Type_Rifle_Unlimited"]})
        self.assertEqual(parse(200,params,payload,"步枪",1)[1],2)
        with self.assertRaises(ValueError):
            parse(200,params,payload,"手枪",1)
        with self.assertRaises(ValueError):
            parse(200,params,payload,"步枪",2)
        with self.assertRaises(Limited):
            parse(429,params,{},"步枪",1)

    def test_failed_page_is_repaired_only_once(self):
        rid=m.begin(self.db,10000)
        m.failure(self.db,rid,"步枪",3,10000,10002,"网络")
        self.assertEqual(m.repairs(self.db,rid,{'步枪':4},set(),2),[("步枪",3)])
        self.page(rid,10003,item(100),page=3)
        self.assertEqual(m.repairs(self.db,rid,{'步枪':4},set(),2),[])

    def test_detail_kept_separate_and_near_threshold(self):
        self.seq([100,100,100,102])
        self.assertEqual(m.details_due(self.db,4,1)[0]['template'],1414)
        k=m.details_due(self.db,4,1)[0]['k']
        m.save_detail(self.db,k,4,10920,48,5)
        self.assertEqual(self.db.execute("select stock from quotes where rid=4").fetchone()[0],50)
        self.assertFalse(m.details_due(self.db,4,1))

    def test_repeated_retry_after_blocks_channel(self):
        from uu_worker import Market
        market=Market(None,self.db,CAT,{N})
        market.rid=m.begin(self.db,10000)
        market.throttle('步枪',2,10001,"120")
        self.assertGreaterEqual(market.until,10121)
        market.throttle('步枪',2,10122,"15")
        self.assertGreaterEqual(market.until,10422)

    def test_progress_does_not_confuse_empty_and_down(self):
        from uu_board import render
        self.seq([100,100,100,103,103])
        text=render(self.db,CAT,11201)
        self.assertIn("红线",text)
        self.assertIn("+3.00%",text)
        self.assertIn("300 秒",text)

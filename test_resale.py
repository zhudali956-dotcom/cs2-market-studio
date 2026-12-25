import unittest
from copy import deepcopy
import resale


class ResaleTest(unittest.TestCase):
    def test_preview_omits_prior_raw_pushes(self):
        import sqlite3
        from qq_preview import qualified
        from trial24 import instant,trial
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        trial.init(db)
        instant.init(db)
        instant.record(db,self.x,1005,"线索","买盘未核实")
        self.assertNotIn("买盘未核实",qualified(db,1008))
        good=resale.message(self.x,self.ref,self.page)
        instant.record(db,dict(self.x,id="new"),1006,"求购达标",good)
        self.assertIn(good,qualified(db,1009))
        self.assertNotIn(good,qualified(db,2400))
    def setUp(self):
        self.x=dict(id="1055655121972758214",name="AK-47 | Redline (Field-Tested)",usd=20,wear=.3488,seen=1000,created=962)
        self.ref=dict(rate=5,cn="红线 久经",template=1414,stock=160,cf_count=70,uu=120)
        self.a=dict(templateId=1414,purchaseNo="a",purchasePrice=115,surplusQuantity=3,abradeText="不限",typeId=-1)
        self.page=dict(at=1006,buy_at=1007,stock=160,offers=[["id",120,.31,88]],
                       orders=[self.a,dict(self.a,purchaseNo="b",surplusQuantity=1)])

    def test_real_cost_threshold(self):
        import horizon
        self.assertEqual(horizon.funding(50000),506)
        self.assertEqual(horizon.withdraw_batch(1000),200)
        self.assertEqual(horizon.withdraw_batch(30000),300)
        self.assertEqual(horizon.withdraw_batch(30001),400)
        for buy in (501,10000,30000,30001,150000):
            self.assertTrue(resale.meets(buy,horizon.target(buy)))
            self.assertFalse(resale.meets(buy,horizon.target(buy)-1))

    def test_price_above_thirty_not_equal(self):
        x=dict(self.x,usd=3)
        self.page["orders"][0]["purchasePrice"]=29
        self.page["orders"][1]["purchasePrice"]=29
        for price in (29.99,30):
            self.assertIsNone(resale.message(x,self.ref,dict(self.page,offers=[["1",price,.35,0]])))
        self.assertIsNotNone(resale.message(x,self.ref,dict(self.page,offers=[["1",30.01,.35,0]])))

    def test_price_display_and_links(self):
        message=resale.message(self.x,self.ref,self.page)
        for fragment in ("¥115.00","4 件","12.83 元","12.83%","集中提现","7 天",
                         "https://csfloat.com/item/1055655121972758214",
                         "https://www.youpin898.com/market/goods-list?listType=10&templateId=1414&gameId=730"):
            self.assertIn(fragment,message)

    def test_missing_or_narrow_wear_and_wrong_id(self):
        for changes in [dict(abradeText=None),dict(abradeText='0.15-0.16'),dict(templateId=1415),
                        dict(specialStyle='特定'),dict(surplusQuantity=0),dict(purchasePrice=113.99)]:
            p=deepcopy(self.page)
            for q in p["orders"]:q.update(changes)
            self.assertIsNone(resale.message(self.x,self.ref,p))

    def test_no_reused_units_or_stale_book(self):
        for p in [dict(self.page,orders=[self.a,self.a]),dict(self.page,buy_at=1100),
                  dict(self.page,stock=2),dict(self.page,issue="求购限流")]:
            self.assertIsNone(resale.message(self.x,self.ref,p))
        self.assertIsNone(resale.message(dict(self.x,wear=None),self.ref,self.page))
        self.assertIsNone(resale.message(self.x,dict(self.ref,cf_count=1),self.page))
        self.assertIsNone(resale.message(self.x,dict(self.ref,cn="错款",template=1415),self.page))

    def test_single_high_bid_does_not_pad_depth(self):
        p=dict(self.page,orders=[self.a,dict(self.a,purchaseNo='c',purchasePrice=100,surplusQuantity=800)])
        self.assertIsNone(resale.message(self.x,self.ref,p))

    def test_recent_template_quote_only(self):
        import sqlite3
        import uu_market as market
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        market.init(db)
        n=self.x["name"]
        rid=market.begin(db,1000)
        market.save_page(db,{n:True},rid,"步枪",1,1000,1001,
              [dict(id=1414,commodityHashName=n,price=118.59,onSaleCount=202)])
        updated=resale.list_ref(db,n,self.ref,1050)
        self.assertEqual((updated["uu"],updated["stock"]),(118.59,202))
        self.assertEqual(resale.list_ref(db,n,self.ref,1800)["uu"],120)
        self.assertEqual(resale.list_ref(db,n,dict(self.ref,template=2),1050)["uu"],120)

    def test_book_unknown_cannot_send_even_on_raw_channel(self):
        import qq_dispatch
        from pathlib import Path
        from unittest.mock import patch
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/"owner").write_text("owner")
            (root/"broadcast.enabled").touch()
            with patch("qq_bot.access",return_value={"access_token":"dummy"}),patch("qq_bot.send",return_value=True) as api:
                self.assertFalse(qq_dispatch.deliver(root,"instant-bad","买盘未核实"))
                self.assertFalse(qq_dispatch.deliver(root,"uu-bad","单纯涨价"))
                self.assertTrue(qq_dispatch.deliver(root,"instant-good",resale.message(self.x,self.ref,self.page)))
                self.assertEqual(api.call_count,1)

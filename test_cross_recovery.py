import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import uu_market as market
from trial24 import instant,trial


class CrossRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.market=sqlite3.connect(":memory:")
        for conn in (self.db,self.market):
            self.addCleanup(conn.close)
        trial.init(self.db)
        instant.init(self.db)
        market.init(self.market)
        self.name=trial.WATCH["1414"]
        self.market.execute("INSERT INTO items VALUES(1,1414,?)",(self.name,))
        self.rows=[[str(i),self.name,20,.3488,900] for i in range(30)]
        self.book=dict(orders=[["a",165,2,"不限"],["b",164,1,"不限"],["c",331,1,"0.15-0.16"]],
                       total=3,buy_at=1004,offers=[],stock=None,complete=True)
        trial.log(self.db,120,"cf","1414",1000,50,"ok",dict(rows=self.rows))

    def quote(self,at):
        self.market.execute("INSERT INTO quotes VALUES(1,1,?,17000,120,'步枪',1,?)",(at,at))

    def test_fixed_pair_without_sale_detail(self):
        self.quote(989)
        trial.log(self.db,120,"book","1414",1002,50,"ok",self.book)
        for t in [1007,1009]:
            instant.watch(self.db,7,t,920,6,self.market)
        rows=self.db.execute("SELECT reason,data FROM reviews JOIN instant USING(id)").fetchall()
        self.assertEqual(len(rows),1)
        reason,raw=rows[0]
        a=json.loads(raw)
        self.assertEqual((reason,a["top"],a["bid"],a["qty"]),("求购达标",33100,16500,2))
        self.assertEqual((a["ct"],a["ut"],a["bt"]),(1000,989,1004))
        self.assertIn("列表",a["source"])

    def test_no_stale_or_wrong_listing(self):
        self.quote(969)
        trial.log(self.db,120,"book","1414",1002,50,"ok",self.book)
        instant.watch(self.db,7,1010,920,6,self.market)
        self.market.execute("UPDATE quotes SET observed=1001")
        self.market.execute("UPDATE items SET template=99")
        instant.watch(self.db,7,1010,920,6,self.market)
        self.assertEqual(self.db.execute("SELECT count(*) FROM instant").fetchone()[0],0)

    def test_direct_sale_takes_precedence(self):
        self.quote(998)
        trial.log(self.db,120,"book","1414",1002,50,"ok",self.book)
        trial.log(self.db,120,"uu","1414",1002,50,"ok",dict(self.book,offers=[["3",171,.3,800]],stock=122))
        instant.watch(self.db,7,1007,920,6,self.market)
        self.assertEqual([x[0] for x in self.db.execute("SELECT json_extract(data,'$.ask') FROM reviews")],[17100])

    def test_sale_cooldown_keeps_focus_reviews(self):
        from trial24 import server_uu
        self.quote(996)
        ref=dict(name=self.name,cn="红线",category="枪械",template="1414",rate=7,cf_count=90,source="异动复核")
        trial.log(self.db,121,"focus","1414",1000,50,"ok",dict(rows=self.rows,ref=ref))
        def read(p,tid,page,deep,deadline,direct):
            self.assertTrue(direct)
            page.update(buy_at=1005,total=1,orders=[dict(templateId=1414,purchaseNo="a",purchasePrice=155,
                    surplusQuantity=3,abradeText="不限",typeId=-1)])
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(Error=RuntimeError)}), \
                patch("time.time",return_value=1006),patch.object(server_uu,"buy_book",side_effect=read),patch.object(server_uu,"collect") as sale:
            instant.verify_feed(None,self.db,1080,920,self.market)
            sale.assert_not_called()
        row=self.db.execute("select reason,message from instant").fetchone()
        self.assertEqual(row["reason"],"挂单速报")
        self.assertIn("¥155.00",row["message"])
        self.assertIn("列表",row["message"])

    def test_search_requires_both_identifiers_and_exact_stock(self):
        from uu_worker import search_result
        rec=dict(id=1414,commodityHashName=self.name,price="167.50",onSaleCount=222)
        ref=dict(name=self.name,template="1414")
        for bad in [dict(rec,id=12),dict(rec,commodityHashName="other"),dict(rec,onSaleCount=None),dict(rec,price=0)]:
            self.assertIsNone(search_result([bad],ref,1000))
        self.assertEqual(search_result([rec],ref,1000),dict(list_price=16750,stock=222,at=1000,orders=[]))

    def test_fixed_search_quote_uses_own_time(self):
        trial.log(self.db,120,"book","1414",1002,50,"ok",dict(self.book,list_at=1007,list_price=17000,stock=222))
        instant.watch(self.db,7,1009,920,6,self.market)
        r=self.db.execute("select data from reviews").fetchone()
        self.assertEqual(json.loads(r[0])["ut"],1007)

    def test_new_listing_supplies_name_to_search(self):
        x=dict(id="987",name=self.name,usd=20,wear=.33,seen=1000,created=995)
        ref=dict(cn="红线",category="枪械",template=1414,rate=7,cf_count=90)
        def lookup(info,deadline):
            self.assertEqual(info["name"],self.name)
            return dict(list_price=17000,stock=220,at=1005,orders=[])
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(Error=RuntimeError)}), \
                patch("time.time",return_value=1006),patch.object(instant,"shortlist",return_value=[(x,ref)]), \
                patch("trial24.server_uu.buy_book"):
            instant.verify_feed(None,self.db,1080,920,self.market,lookup)
        self.assertEqual(self.db.execute("select reason from instant").fetchone()[0],"挂单速报")

    def test_book_round_to_qq_candidate(self):
        from trial24 import server_uu
        from trial24.run import pairs
        def buy(p,tid,row,deep,deadline,direct):
            self.assertTrue(direct)
            row.update(buy_at=1003,total=2,orders=[dict(templateId=1414,purchaseNo=k,purchasePrice=165,
                       surplusQuantity=2,abradeText="不限",typeId=-1) for k in ("a","b")])
        def lookup(ref,deadline):
            self.assertEqual(ref["name"],self.name)
            return dict(list_price=17000,stock=165,at=1005)
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(TimeoutError=TimeoutError)}), \
                patch("time.time",return_value=1002),patch.object(trial,"WATCH",{"1414":self.name}), \
                patch.object(server_uu,"buy_book",side_effect=buy):
            server_uu.book_round(None,self.db,1000-120*60,120,lookup,{self.name:["枪械","红线"]})
        instant.watch(self.db,7,1009,920,6,self.market)
        row=self.db.execute("SELECT reason,message FROM instant").fetchone()
        self.assertEqual(row["reason"],"求购达标")
        self.assertIn("¥165.00 × 4 件",row["message"])
        stats=list(pairs(self.db))
        self.assertEqual(len(stats),1)
        self.assertEqual(stats[0]["uu"],170)
        self.assertEqual(stats[0]["skew"],5)


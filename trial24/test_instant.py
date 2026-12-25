import sqlite3
import unittest
from unittest.mock import patch
from trial24 import instant, trial


class InstantTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        trial.init(self.db)
        instant.init(self.db)
        self.offer=dict(id="123",name="Gun",usd=10,wear=.34,created=960,seen=1000)
        self.ref=dict(template=1414,cn="红线",stock=130,cf_count=36,uu=85,rate=7)
        self.page=dict(stock=122,offers=[["5",85,.31,800]],at=1004,buy_at=1005,
                       orders=[dict(templateId=1414,purchaseNo="a",purchasePrice=78,
                                    surplusQuantity=2,abradeText="0.15-0.16")])

    def test_900_past_attempts_do_not_block_fresh_alerts(self):
        self.db.executemany("INSERT INTO instant(id,finished,sent) VALUES(?,?,?)",
                            [(f"old-{i}",i,"已回执") for i in range(900)])
        instant.record(self.db,self.offer,1000,"求购达标","本轮",{"activity":{"status":"通过"}})
        instant.record(self.db,dict(self.offer,id="stale"),920,"求购达标","过时")
        with patch("qq_dispatch.deliver",return_value=True) as send:
            instant.flush(self.db,1005)
            instant.flush(self.db,1007)
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.args[-1],"本轮")
        self.assertEqual(self.db.execute("select sent from instant where id='stale'").fetchone()[0],"已过期未发")

    def test_no_stale_or_thin_or_unmapped(self):
        for offer, ref in [(dict(self.offer,initial=1),self.ref),
                           (dict(self.offer,created=300),self.ref),
                           (dict(self.offer,seen=860),self.ref),
                           (self.offer,dict(self.ref,stock=9)),
                           (self.offer,dict(self.ref,template=None))]:
            self.assertFalse(instant.candidate(offer,ref,1005))
        self.assertTrue(instant.candidate(self.offer,self.ref,1005))

    def test_checks_real_price_and_wear_before_alert(self):
        for update in [dict(at=1031),dict(stock=3),dict(offers=[["2",72,.2,600]])]:
            self.assertIsNone(instant.evaluate(self.offer,self.ref,dict(self.page,**update)))
        result=instant.evaluate(self.offer,self.ref,self.page)
        self.assertIsNone(result)
        self.page["orders"][0]["abradeText"]="不限"
        self.assertIsNone(instant.evaluate(self.offer,self.ref,self.page))
        self.page["orders"][0]["purchasePrice"]=84
        self.page["orders"].append(dict(self.page["orders"][0],purchaseNo="b"))
        self.assertIn("84.00",instant.evaluate(self.offer,self.ref,self.page))

    def test_cooldown_restarts_and_improvement(self):
        self.assertTrue(instant.allow(self.db,"Gun",10,1000))
        instant.record(self.db,self.offer,1006,"线索","新单")
        self.assertFalse(instant.allow(self.db,"Gun",10,1010))
        self.assertTrue(instant.allow(self.db,"Gun",9.7,1015))
        self.assertTrue(instant.allow(self.db,"Gun",10,1607))

    def test_only_fresh_and_no_double_send(self):
        instant.record(self.db,self.offer,1005,"求购达标","测试样例",{"activity":{"status":"通过"}})
        instant.record(self.db,dict(self.offer,id="old",name="Past"),700,"求购达标","旧样例")
        instant.record(self.db,dict(self.offer,id="legacy"),1005,"线索","旧规则")
        with patch("qq_dispatch.deliver",return_value=True) as post:
            instant.flush(self.db,1010)
            instant.flush(self.db,1012)
            self.assertEqual(post.call_count,1)
            self.assertIn("测试样例",post.call_args.args[-1])
            self.assertNotIn("旧样例",post.call_args.args[-1])
            self.assertNotIn("旧规则",post.call_args.args[-1])

    def test_watch_fresh_cross_and_skip_incomplete(self):
        def tick(slot,price,stock,skew=0):
            sec=1000+slot*60
            trial.log(self.db,slot,"cf","1414",sec,80,"ok",{"rows":[["i","name",10,.34,sec]]*5})
            trial.log(self.db,slot,"uu","1414",sec+skew,120,"ok",
                      {"offers":[["id",price,.34,sec]],"stock":stock,"orders":[],"complete":False})
        tick(0,70,100)
        tick(3,78,91)
        instant.watch(self.db,7,1182,1150)
        instant.watch(self.db,7,1184,1150)
        tick(6,78,90)
        instant.watch(self.db,7,1364,1150)
        tick(9,85,90,36)
        instant.watch(self.db,7,1580,1150)
        self.assertEqual(self.db.execute("select count(*) from instant where reason='求购达标'").fetchone()[0],0)
        self.assertEqual(self.db.execute("select count(*) from instant where message is not null").fetchone()[0],0)

    def test_refreshed_ask_below_threshold_cannot_trigger(self):
        self.assertIsNone(instant.evaluate(self.offer,self.ref,dict(self.page,offers=[["2",74.89,.3,800]])))

    def test_freeze_median_and_confirm_once_per_move(self):
        for price, direction in ((103,1),(97,-1)):
            result=[instant.new_price(self.db,slot*3,str(direction),1000+slot*180,p,60)
                    for slot,p in enumerate([100,100,100,price,price,price,price])]
            self.assertEqual(result[3], ("候选",10000,direction))
            self.assertEqual(result[4], ("确认",10000,direction))
            self.assertEqual(sum(x[0]=="确认" for x in result),1)

    def test_gap_recovery_bad_price_and_duplicate_page(self):
        for i,p in enumerate([100,100,100,103]):
            instant.new_price(self.db,i*3,"1414",1000+300*i,p,100)
        self.assertIsNone(instant.new_price(self.db,9,"1414",1910,110,70))
        self.assertEqual(instant.new_price(self.db,12,"1414",2200,100,100)[0],"取消")
        for i,p in enumerate([None,0,103,103]):
            self.assertNotEqual(instant.new_price(self.db,15+i*3,"1414",2500+i*180,p,100)[0],"确认")
        self.assertNotEqual(instant.new_price(self.db,27,"1414",4800,110,100)[0],"确认")

    def test_exact_threshold_and_expiry(self):
        for i,p in enumerate([100,100,100,102.5]):
            result=instant.new_price(self.db,i*3,"2611",1000+i*180,p,50)
        self.assertEqual(result,("候选",10000,1))
        self.assertEqual(instant.new_price(self.db,12,"2611",3040,103,50)[0],"过期")

    def test_confirmed_quote_without_orders(self):
        for i,p in enumerate([100,100,100,103,103,105]):
            instant.on_quote(self.db,i*3,"1414",dict(at=1000+180*i,offers=[["1",p,.33,800]],stock=30))
        rows=self.db.execute("select message from instant").fetchall()
        self.assertFalse(any(r[0] for r in rows))
        self.assertEqual(self.db.execute("select count(*) from fast_prices where stage='确认'").fetchone()[0],1)

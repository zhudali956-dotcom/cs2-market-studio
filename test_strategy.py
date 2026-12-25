import unittest
import sqlite3
from unittest.mock import patch
import resale
from trial24 import instant,trial

class Strategy(unittest.TestCase):
    def setUp(self):
        self.x=dict(id="123",name="AK-47 | Blue Laminate (Factory New)",usd=156.63,wear=.054381,seen=1000,created=995)
        self.ref=dict(rate=1,template=1219,cn="蓝色层压板",category="枪械",uu=172.56,stock=1165,cf_count=828)
        self.page=dict(offers=[["i",172.56,.05,0]],at=1003,buy_at=1006,stock=1165,
                       orders=[["a",190,1,"0.00-0.01"],["b",169,3,"不限"],["c",169,2,"不限"]])

    def test_discovery_before_profit(self):
        self.assertTrue(instant.candidate(self.x,self.ref,1001))
        self.assertTrue(resale.discover(10000,10206))
        self.assertFalse(resale.discover(10000,10205))
        reason,msg=resale.alert(self.x,self.ref,self.page,True)
        self.assertEqual(reason,"求购达标")
        for word in ["CSFloat 在售 ¥156.63","UU 在售 ¥172.56","盘口最高 ¥190.00 × 1 件",
                     "匹配求购 ¥169.00 × 5 件","T+7","¥159.83","9.09 元"]:
            self.assertIn(word,msg)
        self.assertIn("集中提现",msg)
        self.assertIn("¥1.59",msg)
        self.assertIn("¥1.69",msg)

    def test_partial_unknown_dedup_and_stale(self):
        self.page.update(orders=[["a",190,2,None],["a",190,2,None]],total=14)
        text=resale.alert(self.x,self.ref,self.page,True)[1]
        self.assertIn("盘口最高 ¥190.00 × 2 件",text)
        self.assertIn("未找到匹配",text)
        self.page["buy_at"]=1040
        text=resale.alert(self.x,self.ref,self.page,True)[1]
        self.assertNotIn("¥190.00",text)
        self.assertIn("求购未核实",text)

    def test_profile_and_target(self):
        import horizon
        profile=horizon.weekly([{"timestamp":f"2026-10-{d:02}T00:00:00Z","price":v}
                               for d,v in [(1,100),(8,110),(22,100)]],"2026-10-22")
        self.assertEqual(profile,[.1])
        self.assertEqual(horizon.target(30001),30613)
        self.assertEqual(horizon.target(15663),15983)
        self.assertTrue(resale.meets(30001,horizon.target(30001)))
        self.assertFalse(resale.meets(30001,horizon.target(30001)-1))

    def test_gap_recovery_and_queue(self):
        import radar
        history=[(100,16650,1211),(1206,17290,1164)]
        self.assertIn("断档",radar.move(history,1206))
        self.assertFalse(radar.move(history,2200))
        self.assertFalse(radar.move([(100,16650,1211),(1206,17290,1200)],1206))
        self.assertFalse(radar.move([(0,16650,1211),(2900,17290,1164)],2900))
        self.assertEqual(len(set(radar.fixed(60,2))),4)
        self.assertEqual(set(radar.fixed(60,2)+radar.fixed(66,2)),set(trial.WATCH))
        self.assertEqual(len(radar.fixed(60,0)),6)

    def test_focus_wrong_sku_and_hard_stop(self):
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db)
        with patch("requests.get") as get,patch.object(trial.KEY.__class__,"read_text",return_value="fake"):
            trial.poll_cf(db,12,"1219",0,self.ref)
            get.assert_not_called()
            get.return_value.headers={"x-ratelimit-remaining":"150"}
            get.return_value.status_code=200
            get.return_value.json.return_value={"data":[{"type":"buy_now","state":"listed","price":1234,
                "item":{"market_hash_name":"wrong"}}]}
            trial.poll_cf(db,12,"1219",10**10,dict(self.ref,name=self.x["name"]))
            self.assertEqual(db.execute("select source,status from samples").fetchone()[:],("focus","ValueError"))
            self.assertEqual(db.execute("select count(*) from calls").fetchone()[0],1)

    def test_review_upgrade_and_storage(self):
        import json
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db);instant.init(db)
        rows=[["123",self.x["name"],156.63,.054381,990],["124",self.x["name"],157,.009,900]]
        page=dict(self.page,orders=[["a",190,2,"0.00-0.01"],["b",189,1,"0.00-0.01"]])
        instant.review(db,"focus-1",rows,1000,dict(self.ref,name=self.x["name"]),page,1006,True)
        detail=json.loads(db.execute("select data from reviews").fetchone()[0])
        self.assertEqual((detail["lid"],detail["bid"],detail["buy"]),("124",19000,15700))
        self.assertEqual(db.execute("select reason from instant").fetchone()[0],"求购达标")
        self.assertIn("target",detail["outlook"])

    def test_route_retry_same_slot(self):
        import radar
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db)
        trial.log(db,60,"route","*",1000,0,"ok",[dict(self.ref,name=self.x["name"])])
        self.assertEqual(len(radar.plan(db,60,1001)),1)
        def consume(db,slot,tid,stop,ref):
            trial.log(db,slot,"focus",tid,1001,0,"ok",{"ref":ref})
        with patch("trial24.trial.poll_cf",side_effect=consume) as poll,patch("radar.ranked",return_value=[]):
            for slot in (60.5,61,61.5,62,62.5):
                radar.follow(db,slot,1000)
            self.assertEqual(poll.call_count,1)
            self.assertEqual(poll.call_args.args[1],62)

    def test_new_signal_can_overtake_static_queue(self):
        import radar
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db)
        base=dict(self.ref,template="1219",name=self.x["name"])
        hot=dict(base,template="61421",movement="UU 量价候选")
        trial.log(db,60,"route","*",1000,0,"ok",[base,dict(base,template="2611")])
        def consume(db,slot,tid,stop,ref):
            trial.log(db,slot,"focus",tid,1001,0,"ok",{"ref":ref})
        with patch("trial24.trial.poll_cf",side_effect=consume) as poll,patch("radar.ranked",return_value=[hot,base]):
            for slot in (60.5,61,61.5,62,62.5,63,63.5,64,65,65.5):
                radar.follow(db,slot,2000)
            self.assertEqual(poll.call_count,2)
            self.assertEqual(poll.call_args_list[0].args[1:3],(60.5,"61421"))

    def test_fast_confirmation_uses_two_observations_once(self):
        import uu_market as market
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db);instant.init(db)
        m=sqlite3.connect(":memory:");self.addCleanup(m.close);market.init(m)
        name=self.x["name"]
        cat={name:["枪械","蓝板"]}
        for i,p in enumerate([100,100,100,103,104]):
            now=1000+300*i
            rid=market.begin(m,now-1)
            market.save_page(m,cat,rid,"步枪",1,now-1,now,[dict(id=1219,price=p,onSaleCount=300-i,commodityHashName=name)])
            market.finish(m,rid,now+1)
            if i==3:
                s=m.execute("SELECT * FROM signals JOIN items USING(k)").fetchone()
                self.assertFalse(instant.quick_confirm(db,m,s,"蓝板",now+25,10000))
                self.assertTrue(instant.quick_confirm(db,m,s,"蓝板",now+25,10300))
        instant.market_alerts(db,m,cat,2201,2050)
        rows=db.execute("select message from instant").fetchall()
        self.assertEqual(len(rows),1)
        self.assertIn("详情复核",rows[0][0])

    def test_scheduled_samples_do_not_use_extra_page_quota(self):
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db);instant.init(db)
        for i in range(4):
            instant.record(db,dict(self.x,id="watch-"+str(i)),1001,"价差未过线")
        self.assertEqual(instant.page_quota(db,1002),3)
        for i in range(3):
            instant.record(db,dict(self.x,id=str(i)),1003,"失败")
        self.assertEqual(instant.page_quota(db,1005),0)
        self.assertEqual(instant.page_quota(db,1065),3)

    def test_four_target_budget_and_restart(self):
        import radar
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        trial.init(db)
        picks=[dict(template=str(200+i),movement="升价",name=str(i)) for i in range(6)]
        def consume(db,slot,tid,stop,ref):
            trial.log(db,slot,"focus",tid,1000,0,"ok",{})
        with patch("trial24.trial.poll_cf",side_effect=consume) as poll,patch("radar.ranked",return_value=picks):
            self.assertEqual(len(radar.plan(db,60,1000)),4)
            for i in range(12):
                for _ in range(2):
                    radar.follow(db,60+i/2,10000)
            self.assertEqual(poll.call_count,4)
            self.assertEqual(len(set(x.args[2] for x in poll.call_args_list)),4)


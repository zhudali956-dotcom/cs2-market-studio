import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from trial24 import instant, trial, server_uu
import live
import radar


class LiveTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        trial.init(self.db)
        instant.init(self.db)

    def test_fixed_book_uses_absolute_minute_across_midnight(self):
        now=1798156801
        slot=now//360*6
        name=trial.WATCH["1414"]
        trial.log(self.db,slot,"cf","1414",now,20,"ok",{"rows":[["1",name,20,.3,now]]})
        def read(p,tid,row,deadline):
            row.update(buy_at=now+1,total=0)
        with patch("time.time",return_value=now+1):
            server_uu.book_round(None,self.db,None,slot,read_book=read)
        self.assertEqual(tuple(self.db.execute("select slot,status from samples where source='book'").fetchone()),(slot,"ok"))
        with self.assertRaises(ValueError):
            trial.import_uu(self.db,dict(slot=slot,rows=[]),0,86400)

    def test_live_feed_starts_with_inventory_and_skips_repeated_slot(self):
        now=1798156801
        with patch("time.time",return_value=now+35),patch("requests.get") as request, \
                patch("radar.ranked",return_value=[]), \
                patch("pathlib.Path.read_text",return_value="sample"):
            res=request.return_value
            res.status_code=200
            res.headers={"x-ratelimit-remaining":"190"}
            res.json.return_value={"data":[dict(id="1",state="listed",type="buy_now",price=12000,
                created_at="2026-12-24T23:59:57Z",item=dict(market_hash_name="A",float_value=.31))]}
            for _ in range(2):
                live.poll(self.db,now+35)
            self.assertEqual(request.call_count,1)
            self.assertEqual(request.call_args.args[0],"https://csfloat.com/api/v1/listings")
        self.assertEqual(self.db.execute("select initial from listings").fetchone()[0],1)
        self.assertEqual(self.db.execute("select slot from samples where source='feed'").fetchone()[0],29969280.5)

    def test_full_new_page_follows_cursor_once_without_moving_scan_time(self):
        now=1798156801
        trial.feed(self.db,[["0","A",1,.1,now-50]],now-30,50)
        def listing(i):
            return dict(id=str(i),state="listed",type="buy_now",price=12000,
                        created_at="2026-12-24T23:59:57Z",item=dict(market_hash_name="A",float_value=.31))
        with patch("time.time",return_value=now),patch("requests.get") as get, \
                patch("pathlib.Path.read_text",return_value="sample"),patch("radar.ranked",return_value=[]):
            get.return_value.status_code=200
            get.return_value.headers={"x-ratelimit-remaining":"100"}
            get.return_value.json.side_effect=[
                dict(data=[listing(i) for i in range(1,51)],cursor="second"),
                dict(data=[listing(50),listing(51)],cursor="third")]
            live.poll(self.db,now)
            live.poll(self.db,now)
            self.assertEqual(get.call_count,2)
            self.assertEqual(get.call_args.kwargs["params"]["cursor"],"second")
        self.assertEqual(self.db.execute("select count(*) from scans").fetchone()[0],2)
        self.assertEqual(self.db.execute("select count(*) from listings where initial=0").fetchone()[0],51)
        row=self.db.execute("select data from samples where source='backfill'").fetchone()
        self.assertEqual(json.loads(row[0])["new"],1)

    def test_flexible_slots_preserve_first_page_and_share_hard_cap(self):
        now=18001
        for i in range(10):
            t=now+i*360
            for j in range(12):
                self.assertTrue(trial.reserve(self.db,t+j*30,"feed"))
                if j<2:
                    self.assertTrue(trial.reserve(self.db,t+j*30+1,"backfill"))
                elif j==2:
                    self.assertFalse(trial.reserve(self.db,t+j*30+1,"backfill"))
                elif j in (3,5,7,9):
                    self.assertTrue(trial.reserve(self.db,t+j*30+1,"focus"))
            self.assertFalse(trial.reserve(self.db,t+335,"focus"))
        self.assertEqual(self.db.execute("select count(*) from calls").fetchone()[0],180)
        self.assertFalse(trial.reserve(self.db,now+3599,"feed"))
        self.assertTrue(trial.reserve(self.db,now+3600,"feed"))

    def test_no_extra_requests_after_rate_limit_or_restart(self):
        now=1798156835
        with patch("time.time",return_value=now),patch("requests.get") as get, \
                patch("pathlib.Path.read_text",return_value="sample"),patch("radar.ranked") as ranked:
            get.return_value.status_code=429
            get.return_value.headers={"Retry-After":"120"}
            live.poll(self.db,now)
            live.poll(self.db,now)
            self.assertEqual(get.call_count,1)
            ranked.assert_not_called()
            self.assertFalse(trial.reserve(self.db,now+60,"backfill"))
            self.assertEqual(self.db.execute("select count(*) from calls").fetchone()[0],1)

    def test_backfill_cannot_use_all_focus_slots_when_overflow_clusters(self):
        for i in range(10):
            for j in range(2):
                self.assertTrue(trial.reserve(self.db,18000+i*360+300+j*30,"backfill"))
        self.assertFalse(trial.reserve(self.db,21601,"backfill"))
        self.assertTrue(trial.reserve(self.db,21601,"focus"))
        self.assertTrue(trial.reserve(self.db,21602,"feed"))

    def test_extra_calls_protect_the_next_first_page(self):
        self.db.executemany("insert into calls values(?,'focus')",[(18001+i*55,) for i in range(60)])
        self.db.commit()
        self.assertFalse(trial.reserve(self.db,21599,"focus"))
        self.assertTrue(trial.reserve(self.db,21599,"feed"))

    def test_first_page_waits_only_for_imminent_rolling_expiry(self):
        self.db.executemany("insert into calls values(?,'feed')",[(18002+i*19,) for i in range(180)])
        self.db.commit()
        with patch("time.sleep") as sleep,patch("trial24.trial.poll_cf",return_value=None):
            live.poll(self.db,21601)
            sleep.assert_called_once()
            self.assertTrue(1<=sleep.call_args.args[0]<=3)

    def test_retry_never_refreshes_expired_offers_or_focus_samples(self):
        x=dict(id="123",name="A",usd=100,wear=.3,seen=1000,created=999)
        ref=dict(template="42",cn="样例",name="A",uu=120,rate=1,cf_count=50)
        trial.log(self.db,16,"focus","42",1000,1000,"ok",dict(ref=ref,rows=[["1","A",100,.3,999]]))
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(Error=RuntimeError)}), \
                patch.object(instant,"shortlist",return_value=[(x,ref)]), \
                patch.object(instant,"collect_page") as read,patch("time.time",return_value=1026):
            instant.verify_feed(None,self.db,1056,990)
            read.assert_not_called()
        self.assertEqual(self.db.execute("select count(*) from instant where reason='复查容量不足' and message is null").fetchone()[0],2)

    def test_same_slot_can_only_dispatch_one_focus(self):
        now=1798156835
        ref=dict(template="42",name="A")
        with patch("time.time",return_value=now),patch("requests.get") as get, \
                patch("pathlib.Path.read_text",return_value="sample"),patch("radar.ranked",return_value=[ref]) as ranked:
            get.return_value.status_code=200
            get.return_value.headers={"x-ratelimit-remaining":"100"}
            get.return_value.json.return_value=dict(data=[dict(id="1",state="listed",type="buy_now",
                price=12000,created_at="2026-12-24T23:59:57Z",item=dict(market_hash_name="A",float_value=.31))])
            live.poll(self.db,now)
            live.poll(self.db,now)
            ranked.assert_called_once()
            self.assertEqual(get.call_count,2)
            self.assertEqual(get.call_args.kwargs['params']['market_hash_name'],"A")

    def test_original_six_compete_for_slots_without_excluding_profitable_items(self):
        import monitor,uu_market
        main=sqlite3.connect(":memory:")
        market=sqlite3.connect(":memory:")
        self.addCleanup(main.close)
        self.addCleanup(market.close)
        name=trial.WATCH["1414"]
        monitor.init(main,{name:["枪械","红线"],"B":["枪械","样例"]})
        uu_market.init(market)
        main.execute("insert into batches values(1,950,2,1)")
        for n,tid,buy,ask in [(name,1414,100,110),("B",42,30,33.5)]:
            main.execute("""insert into quotes(batch,item,template,stock,cf_count,cf,uu,cf_time,uu_time)
                         select 1,id,?,200,50,?,?,950,950 from items where name=?""",(tid,buy,ask,n))
        self.assertEqual([r["template"] for r in radar.pool(main,market,1000)],["1414","42"])

    def test_valuable_new_offer_waits_for_capacity_and_keeps_original_time(self):
        x=dict(id="123",name="A",usd=100,wear=.3,seen=1000,created=999)
        ref=dict(template=42,cn="样例",uu=120,rate=1,cf_count=50)
        for i in range(3):
            instant.record(self.db,dict(x,id=str(i)),950+i,"仅网页")
        page=dict(at=1015,list_price=12000,stock=110,orders=[])
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(Error=RuntimeError)}), \
                patch.object(instant,"shortlist",return_value=[(x,ref)]), \
                patch.object(instant,"collect_page",return_value=page) as read:
            with patch("time.time",return_value=1002):
                instant.verify_feed(None,self.db,1032,990)
            self.assertIsNone(self.db.execute("select reason from instant where id='123'").fetchone())
            with patch("time.time",return_value=1015):
                instant.verify_feed(None,self.db,1045,990)
            read.assert_called_once()
            self.assertEqual(read.call_args.args[2:4],(1000,1030))
            self.assertEqual(self.db.execute("select seen from instant where id='123'").fetchone()[0],1000)

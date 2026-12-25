import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from trial24 import instant,trial
import resale
import qq_dispatch


class NoticeTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        trial.init(self.db)
        instant.init(self.db)
        self.ref=dict(name="AK-47 | Blue Laminate (Factory New)",cn="蓝色层压板",template="1219",rate=1,cf_count=50)

    def review(self,buy,ask,bids):
        x=["123",self.ref["name"],buy,.054381,990]
        page=dict(at=1002,stock=200,buy_at=1003,offers=[["1",ask,.054,0]],
                  orders=[[str(i),price,2,"不限"] for i,price in enumerate(bids)])
        instant.review(self.db,"123",[x],1000,self.ref,page,1004,True)
        r=self.db.execute("select reason,message,data from instant join reviews using(id)").fetchone()
        return r[0],r[1],json.loads(r[2])

    def test_exact_fee_adjusted_boundaries(self):
        for buy,net,expected in [(5000,299,False),(5000,300,False),(5000,301,True),
                                 (10000,500,False),(10000,501,True),(300000,3000,False),
                                 (300000,15000,False),(300000,15001,True)]:
            self.assertEqual(resale.worth_sending({"buy":buy,"net":net,"asknet":999999}),expected)
            self.assertEqual(resale.worth_sending({"buy":buy,"net":None,"asknet":net}),expected)

    def test_no_cross_delivery_without_activity_even_with_valid_bids(self):
        self.review(100,120,[119,118])
        with patch("qq_dispatch.deliver") as send:
            instant.flush(self.db,1007)
            send.assert_not_called()

    def test_inactive_or_unprofitable_only_on_web(self):
        for day,week,price in [(5,39,130),(11,100,130),(20,83,130),(15,100,106),(0,0,0)]:
            with self.subTest(day=day,week=week,price=price):
                self.db.execute("DELETE FROM instant")
                self.db.execute("DELETE FROM reviews")
                self.review(100,120,[])
                instant.check_activity(self.db,1006,lambda tid: self.points(day,week,price))
                reason,msg,data=self.db.execute("select reason,message,data from instant join reviews using(id)").fetchone()
                self.assertEqual((reason,msg),("仅网页",None))
                self.assertEqual(json.loads(data)["activity"]["day"],day)
                self.assertTrue(instant.allow(self.db,self.ref["name"],100,1007,"挂单速报"))

    @staticmethod
    def points(day,week,price):
        return [dict(time=(-h*3600+10)*1000,price=str(price),sourceType=0)
                for h in [*range(1,day+1),*range(25,25+week-day)]]

    def test_activity_uses_completed_hours_once_and_keeps_fee_gate(self):
        rows=self.points(12,84,120)
        rows+=rows[:3]+[dict(time=s*1000,price="200",sourceType=0) for s in (10,2000,-169*3600)]
        for bids in ([],[119,118]):
            self.db.execute("DELETE FROM instant")
            self.db.execute("DELETE FROM reviews")
            self.review(100,120,bids)
            instant.check_activity(self.db,1006,lambda tid: rows if tid=="1219" else [])
            with patch("qq_dispatch.deliver",return_value=True) as send:
                instant.flush(self.db,1007)
                instant.flush(self.db,1008)
                send.assert_called_once()
                text=send.call_args.args[-1]
                self.assertIn("12/24",text)
                self.assertIn("84/168",text)
                self.assertIn("样本中位",text)
                sections=text.split("\n──────────\n")
                self.assertIn("原名",sections[0])
                self.assertIn("列表毛差",sections[1])
                self.assertIn("扣费后",sections[2])
                self.assertIn("成交活跃小时",sections[3])
                self.assertIn("采样 CSF",sections[4])
                self.assertTrue(sections[5].startswith("买 https://"))
                self.assertIn("\n卖 https://",sections[5])

    def test_known_loss_never_falls_back_to_wide_ask(self):
        reason,text,data=self.review(100,150,[101,100])
        self.assertLess(data["net"],0)
        self.assertIsNone(text)
        self.assertEqual(reason,"仅网页")
        self.assertEqual(instant.page_quota(self.db,1007),2)

    def test_unmatched_buy_ceiling_does_not_support_price(self):
        d=dict(buy=22763,asknet=2746,net=None,top=21200)
        self.assertFalse(resale.worth_sending(d))
        self.assertFalse(resale.worth_sending(dict(d,top=23500)))
        self.assertFalse(resale.worth_sending(dict(d,top=24376)))
        self.assertTrue(resale.worth_sending(dict(d,top=24500)))
        self.assertFalse(resale.worth_sending(dict(d,top=24500,net=0)))

    def test_few_yuan_held_on_web(self):
        reason,text,data=self.review(45.45,46.80,[])
        self.assertEqual(data["asknet"],42)
        self.assertIsNone(text)
        self.assertEqual(reason,"仅网页")

    def test_expensive_low_return_held_on_web(self):
        reason,text,data=self.review(4893.09,5030,[])
        self.assertGreater(data["asknet"],3000)
        self.assertIsNone(text)

    def test_sectioned_cards_pass_the_send_guard(self):
        for bids,reason,key in [([119,118],"求购达标","instant-123"),([119],"挂单速报","instant-ask-123"),([],"挂单速报","instant-ask-124")]:
            with self.subTest(bids=bids):
                self.db.execute("DELETE FROM instant")
                self.db.execute("DELETE FROM reviews")
                status,text,data=self.review(100,120,bids)
                self.assertEqual(status,reason)
                self.assertEqual(text.splitlines().count("──────────"),5)
                self.assertIn("北京时间",text)
                self.assertIn(self.ref["name"],text)
                self.assertIn("20.00%",text)
                self.assertIn("UU 在售 200 件",text)
                self.assertIn("08:16:40",text)
                self.assertIn("08:16:42",text)
                if bids:
                    self.assertIn("08:16:43",text)
                else:
                    self.assertNotIn("08:16:43",text)
                self.assertIn("0.054381",text)
                self.assertIn("近5笔成交",text)
                self.assertIn("180天",text)
                self.assertIn("¥100.00",text)
                self.assertIn("¥120.00",text)
                if bids:
                    self.assertIn("¥119.00 × 2 件",text)
                    self.assertIn("按求购",text)
                else:
                    self.assertIn("未核实",text)
                    self.assertIn("按挂牌",text)
                with TemporaryDirectory() as tmp,patch("qq_bot.access",return_value={"access_token":"sample"}),patch("qq_bot.send",return_value=True):
                    root=Path(tmp)
                    (root/"broadcast.enabled").touch()
                    (root/"owner").write_text("owner")
                    self.assertTrue(qq_dispatch.deliver(root,key,text))


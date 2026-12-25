import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

import resale
import uu_market as market
import qq_alerts as alerts
from trial24 import instant, trial


NAME="Galil AR | Phoenix Blacklight (Factory New)"
CN="加利尔 AR | 凤凰冥灯 (崭新出厂)"
NOW=datetime(2026,12,23,17,18,tzinfo=timezone(timedelta(hours=8))).timestamp()


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        market.init(self.db)
        self.db.execute("INSERT INTO items VALUES(1,42,?)",(NAME,))
        self.shadow=sqlite3.connect(":memory:")
        self.addCleanup(self.shadow.close)
        trial.init(self.shadow)
        instant.init(self.shadow)
        for minute,price,stock in [(-48,115840,347),(-40,116000,347),(-20,116300,339),
                                   (-15,116500,341),(-10,117000,334),(-5,119000,333),(0,118600,332)]:
            self.quote(minute,price,stock)
        self.db.execute("INSERT INTO signals VALUES(1,1,0,?,?,?,?,?,'确认',1,NULL)",
                        (NOW-48*60,NOW-300,NOW,115840,118600))
        self.s=self.db.execute("SELECT * FROM signals JOIN items USING(k)").fetchone()

    def quote(self,minute,p,n):
        self.db.execute("INSERT INTO quotes VALUES(1,?,?,?,?,'步枪',1,?)",
                        (minute,NOW+minute*60,p,n,NOW-48*60))

    def test_market_card(self):
        msg=alerts.market_card(self.db,self.s,CN,NOW+60)
        for part in ("【UU 升价异动】12-23 17:19","17:18 "+CN,"347 → 332 件 (-15件，-4.32%)",
                     "¥1158.40 → ¥1186.00 (+2.38%)","48分钟","-2/-7/-15 件","补货后再减少",
                     "信号 ","今日异动 1 次","近72小时 1 次","历史不足","templateId=42"):
            self.assertIn(part,msg)
        self.assertNotIn("连续走强",msg)
        self.assertNotIn("成交量",msg)

    def test_history_uses_real_windows_and_prior_receipt(self):
        self.quote(-1038,102000,385)
        self.quote(-1440,107049,367)
        self.quote(-4320,99900,383)
        for i,p in enumerate((90000,90500,99000)):
            self.quote(-7*1440-75+i*5,p,366)
            self.quote(-75+i*5,117100,344)
        for minute in (-60,-55,-50,-45):
            self.quote(minute,117100,344)
        self.db.execute("INSERT INTO signals VALUES(1,1,0,?,?,?,?,?,'确认',0,NULL)",
                        (NOW-8000,NOW-6400,NOW-6000,111100,115888))
        self.db.execute("INSERT INTO signals VALUES(1,-1,0,?,?,?,?,?,'确认',0,NULL)",
                        (NOW+1,NOW+2,NOW+3,111100,100000))
        msg=alerts.market_card(self.db,self.s,CN,NOW+60)
        for part in ("今日异动 2 次","升价 2 次｜降价 0 次","连续走强","上次确认",
                     "¥1111.00 → ¥1158.88 (+4.31%)","(+16.27%)","(+10.79%)","(+18.72%)",
                     "零点附近至当前最低售价","383 → 332 (-13.32%)","七日观测","¥905.00 → ¥1171.00 (+29.39%)","366 → 344"):
            self.assertIn(part,msg)
        self.assertNotIn("上次提醒",msg)

    def test_long_alert_uses_last_receipt_even_if_more_recent_signal_was_not_sent(self):
        self.db.execute("UPDATE signals SET window=60")
        for minutes in (183,90):
            self.db.execute("INSERT INTO signals VALUES(1,-1,0,?,?,?,?,?,'确认',0,NULL)",
                            (NOW-minutes*60-600,NOW-minutes*60-300,NOW-minutes*60,15650,15450))
        self.shadow.execute("INSERT INTO instant(id,name,reason,seen,sent) VALUES('uu-1-old',?,'UU异动',?,'已回执')",
                            (NAME,NOW-183*60))
        instant.market_alerts(self.shadow,self.db,{NAME:["枪械",CN]},NOW+1,NOW-1)
        msg=self.shadow.execute("SELECT message FROM instant WHERE message IS NOT NULL").fetchone()[0]
        self.assertIn("持续抬价 · 约48分钟 · 次轮已确认",msg)
        self.assertIn("距上次提醒 3小时03分\n12-23 14:15 降价\n¥156.50 → ¥154.50 (-1.28%)",msg)
        self.assertIn("今日异动 3 次 · 近72小时 3 次",msg)

    def test_cross_card_uses_match_not_ask_and_deduplicates_nearby(self):
        x=dict(id="123",name="FAMAS | Meltdown (Factory New)",usd=499.38,wear=.039759,seen=NOW)
        ref=dict(rate=1,cn="法玛斯 | 熔化 (崭新出厂)",template=61745,cf_count=50)
        page=dict(at=NOW+2,buy_at=NOW+6,stock=125,offers=[["1",565,.03,0]],
                  orders=[["a",555,2,"不限"],["b",554,1,"不限"]])
        text=resale.message(x,ref,page,normalized=True)
        for part in ("【CSFloat→UU 价差】","原名 "+x['name'],"¥65.62","13.14%","¥5.06",
                     "45.01 元","9.01%","17:18:00","17:18:02","17:18:06","UU 在售 ¥565.00 · 共 125 件",
                     "0.039759","近5笔成交","未核实","csfloat.com/item/123","templateId=61745"):
            self.assertIn(part,text)
        self.assertIn("未采到",text)
        rows=[["1",x["name"],100,None,0],["2",x["name"],105,None,0],
              ["2",x["name"],105,None,0],["3",x["name"],105.01,None,0]]
        self.assertEqual(alerts.nearby(rows),2)
        page["orders"]=[["a",515,2,"不限"],["b",515,1,"不限"]]
        self.assertIsNone(resale.message(x,ref,page,normalized=True))
        reason,text=resale.alert(x,ref,page,normalized=True)
        self.assertEqual(reason,"挂单速报")
        self.assertIn("仅比较挂单，未扣费用",text)
        self.assertIn("待复核",text)
        self.assertIn("未达标",text)
        self.assertIn("¥515.00",text)
        self.assertIn("+5.41 元",text)
        self.assertNotIn("求购达标",text)
        bad=dict(page,orders=[["a",600,5,"0.04-0.05"]])
        self.assertIn("盘口最高 ¥600.00 × 5 件（含条件单）",resale.alert(x,ref,bad,True)[1])
        self.assertNotIn("匹配求购 ¥600.00",resale.alert(x,ref,bad,True)[1])
        self.assertIn("未找到匹配",resale.alert(x,ref,bad,True)[1])
        unknown=dict(page,total=69,orders=[[str(i),590,1,None] for i in range(10)])
        reason,preview=resale.alert(x,ref,unknown,True)
        self.assertEqual(reason,"挂单速报")
        self.assertIn("求购已查 10/69 笔",preview)
        self.assertIn("10 笔限制未核实",preview)
        self.assertIn("盘口最高 ¥590.00 × 10 件（含条件单）",preview)
        self.assertNotIn("匹配求购 ¥590.00",preview)
        self.assertIsNone(resale.alert(x,ref,dict(page,at=NOW-31),True))
        self.assertIsNone(resale.alert(x,ref,dict(page,offers=[["1",505,.03,0]],orders=[]),True))

    def test_market_only_new_confirmations_once_and_no_cross_cooldown(self):
        catalog={NAME:["枪械",CN]}
        instant.market_alerts(self.shadow,self.db,catalog,NOW+61,NOW-10)
        instant.market_alerts(self.shadow,self.db,catalog,NOW+1,NOW+0.1)
        self.assertEqual(self.shadow.execute("SELECT count(*) FROM instant").fetchone()[0],0)
        for i in range(2):
            instant.market_alerts(self.shadow,self.db,catalog,NOW+1,NOW-10)
        rows=self.shadow.execute("SELECT reason,message FROM instant").fetchall()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][0],"UU异动")
        self.assertIn("【UU 升价异动】",rows[0][1])
        self.assertIn("起段参考价与当前最低价",rows[0][1])
        self.assertIn("近10/20/40分钟在售净变化 -2/-7/-15 件",rows[0][1])
        self.assertIn("今日异动 1 次 · 近72小时 1 次",rows[0][1])
        self.assertIn("¥1186.00",rows[0][1])
        self.assertIn("templateId=42",rows[0][1])
        self.assertIn("七日观测 · 小时中位数历史不足",rows[0][1])
        self.assertTrue(instant.allow(self.shadow,NAME,100,NOW+2))
        instant.record(self.shadow,dict(id="7",name=NAME,usd=100,seen=NOW),NOW+2,"挂单速报","待核")
        self.assertTrue(instant.allow(self.shadow,NAME,100,NOW+3))
        self.assertFalse(instant.allow(self.shadow,NAME,100,NOW+3,"挂单速报"))

    def test_watch_upgrades_even_after_preview_and_only_sends_once(self):
        from unittest.mock import patch
        name=trial.WATCH["1414"]
        for slot in (0,3,6):
            at=NOW+slot*60
            rows=[[str(i),name,100,.34,at] for i in range(30)]
            trial.log(self.shadow,slot,"cf","1414",at,20,"ok",{"rows":rows})
            orders=[] if not slot else [["1",115,1,"不限"],["2",115,2,"不限"]]
            trial.log(self.shadow,slot,"uu","1414",at,20,"ok",dict(offers=[["a",120,.3,0]],
                      stock=125,orders=orders,buy_at=at+1))
            instant.watch(self.shadow,1,at+3,NOW-1)
        sent=self.shadow.execute("SELECT reason,message FROM instant WHERE message IS NOT NULL ORDER BY checked").fetchall()
        self.assertEqual([r[0] for r in sent],["挂单速报","求购达标"])
        self.assertIn("¥115.00 × 3 件",sent[1][1])
        self.assertIn("CSFloat ¥100.00",sent[1][1])
        self.assertIn("UU ¥120.00",sent[1][1])
        for reason,text in sent:
            self.assertIn("\n──────────\n买 https://",text)
            self.assertIn("csfloat.com/item/",text)
            self.assertIn("templateId=1414",text)
            self.assertIn("180天",text)
            self.assertIn("+5% 内",text)
            self.assertIn("30 件",text)
        with patch("qq_dispatch.deliver",return_value=True) as post:
            points=[dict(time=int(NOW-h*3600)*1000,price="115",sourceType=0) for h in range(1,100)]
            for t in (NOW+5,NOW+6,NOW+185,NOW+186):
                instant.check_activity(self.shadow,t,lambda tid:points)
                instant.flush(self.shadow,t)
            self.assertEqual(post.call_count,2)

    def test_quote_context_excludes_future_and_wrong_sku(self):
        self.quote(5,999999,50)
        ref=alerts.context(self.db,NAME,42,NOW)
        self.assertIn("17:18:00",ref["movement"])
        self.assertIn("本地评分",ref["movement"])
        self.assertEqual(ref["recent_asks"],(117000,119000))
        self.assertFalse(alerts.context(self.db,NAME,43,NOW)["recent_asks"])
        self.assertFalse(alerts.context(self.db,NAME,42,NOW+7200)["recent_asks"])

    def test_does_not_call_targeted_listing_the_lowest(self):
        d=dict(buy=10000,ask=12000,lid="42",name=NAME,cn=CN,template="42",wear=.06123,
               ct=NOW,ut=NOW-4,bt=NOW+2,net=900,bid=11200,qty=3,orders=2,units=4,
               scope=10,total=25,top=12200,top_qty=1,stock=213,usd=14.9,near=3,
               move="UU 异动 17:17:04 升价（本地评分 72 分）",recent_asks=(117000,119000))
        text=alerts.cross_brief(d,"求购达标")
        for label in ("该件磨损 0.061230","¥122.00 × 1 件","¥112.00 × 3 件","10/25","72 分",
                      "近5次挂牌","¥1170.00","¥1190.00","近5笔成交","未核实"):
            self.assertIn(label,text)
        self.assertNotIn("最低价那件",text)

    def test_three_channels_have_separate_guards_and_preview(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import qq_dispatch,qq_preview
        instant.market_alerts(self.shadow,self.db,{NAME:["枪械",CN]},NOW+1,NOW-1)
        msg=self.shadow.execute("SELECT message FROM instant").fetchone()[0]
        self.assertIn(msg,qq_preview.qualified(self.shadow,NOW+5))
        x=dict(id="12",name=NAME,usd=100,wear=.039759,seen=NOW)
        ref=dict(rate=1,cn=CN,template=42,cf_count=100)
        page=dict(at=NOW,stock=125,offers=[["1",120,.03,0]],issue="求购限流")
        reason,text=resale.alert(x,ref,page)
        self.assertEqual(reason,"挂单速报")
        self.assertIn("求购未核实",text)
        with tempfile.TemporaryDirectory() as tmp,patch("qq_bot.access",return_value={"access_token":"fake"}),patch("qq_bot.send",return_value=True) as api:
            root=Path(tmp)
            (root/"owner").write_text("owner")
            (root/"broadcast.enabled").touch()
            self.assertFalse(qq_dispatch.deliver(root,"instant-1",text))
            self.assertFalse(qq_dispatch.deliver(root,"uu-1",text))
            self.assertFalse(qq_dispatch.deliver(root,"instant-ask-1",msg))
            self.assertTrue(qq_dispatch.deliver(root,"uu-1",msg))
            self.assertTrue(qq_dispatch.deliver(root,"instant-ask-1",text))
            self.assertEqual(api.call_count,2)

    def test_drop_and_related_same_template_only(self):
        self.assertIn("升价",alerts.related(self.db,NAME,"42",NOW+100))
        self.assertFalse(alerts.related(self.db,NAME,"41",NOW))
        self.assertFalse(alerts.related(self.db,NAME,"42",NOW+1801))
        self.db.execute("UPDATE signals SET direction=-1,base=125000")
        self.db.execute("UPDATE quotes SET stock=100 WHERE observed=?",(NOW,))
        instant.market_alerts(self.shadow,self.db,{NAME:["枪械",CN]},NOW+1,NOW-1)
        msg=self.shadow.execute("SELECT message FROM instant").fetchone()[0]
        for part in ("【UU 降价异动】","短时降价","次轮已确认","今日异动","升价 0 次｜降价 1 次","七日观测"):
            self.assertIn(part,msg)

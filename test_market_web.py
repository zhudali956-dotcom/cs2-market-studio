import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
import monitor,uu_market
from trial24 import trial,instant


class WebTest(unittest.TestCase):
    def test_snapshot_and_graph_readonly(self):
        import market_web as web
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/"trial24").mkdir()
            name="AK-47 | Blue Laminate (Factory New)"
            (root/"trial24/window.json").write_text('{"start":1000}',encoding="utf8")
            main=sqlite3.connect(root/"行情.sqlite")
            monitor.init(main,{name:["枪械","蓝色层压板"]})
            with main:
                main.execute("INSERT INTO batches VALUES(1,1100,1,7)")
                main.execute("""INSERT INTO quotes(batch,item,template,stock,cf_count,cf,uu,cf_time,uu_time)
                                   VALUES(1,1,1219,100,50,20,160,1090,1092)""")
            main.close()
            m=sqlite3.connect(root/"悠悠列表.sqlite");uu_market.init(m);m.close()
            db=sqlite3.connect(root/"trial24/shadow.sqlite")
            trial.init(db);instant.init(db)
            detail=dict(template="1219",cn="蓝色层压板",name=name,buy=14000,ask=16000,top=15500,qty=2,model="stable500",bt=1100)
            instant.record(db,dict(id="x",name=name,seen=1100,usd=20),1101,"挂单速报","检查",detail)
            db.close()
            result=web.snapshot(root,1105)
            self.assertEqual(result["reviews"][0]["top"],15500)
            self.assertEqual(result["pool"][0]["buy"],14000)
            self.assertEqual(result["pool"][0]["ask"],16000)
            self.assertEqual(result["pool"][0]["template"],"1219")
            self.assertFalse(result["expired"])
            self.assertIsNone(result["uuDetail"])
            self.assertEqual(result["uuBook"],1100)
            self.assertIsNone(result["uuDetailIssue"])
            self.assertIsNone(result["uuList"])
            self.assertEqual(result["scanned5m"],0)
            self.assertEqual(result["updates"],[])
            self.assertTrue(web.snapshot(root,90000)["expired"])
            live=sqlite3.connect(root/"live.sqlite")
            trial.init(live);instant.init(live)
            instant.record(live,dict(id="new",name=name,seen=89999,usd=None),89999,"UU异动","正式提醒")
            live.close()
            result=web.snapshot(root,90000)
            self.assertFalse(result["expired"])
            self.assertIsNone(result["end"])
            self.assertEqual(result["messages"][0]["message"],"正式提醒")
            self.assertEqual(web.trend(root,1219)[0][1:],[14000,16000])
            self.assertFalse(web.trend(root,42))
            book=web.prices(root)
            self.assertEqual(book['items'][0][:4],[name,"蓝色层压板",1219,14000])
            self.assertEqual(book["at"],1100)
            self.assertNotIn("owner",json.dumps(result))

    def test_private_host_only(self):
        import market_web as web
        self.assertTrue(web.private("127.0.0.1:18730"))
        self.assertFalse(web.private("example.org:18730"))
        self.assertFalse(web.private("127.0.0.1.evil.org"))

    def test_five_minute_coverage_counts_each_item_once(self):
        import market_web as web
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        uu_market.init(db)
        for rid,t in [(1,600),(2,760),(3,910)]:
            db.execute("INSERT INTO rounds VALUES(?,?,NULL,'运行中',NULL)",(rid,t))
            for k in (rid,4):
                db.execute("INSERT INTO quotes VALUES(?,?,?,3500,160,'热门',1,?)",(k,rid,t,t))
        self.assertEqual(web.scanned(db,1000),3)
        self.assertEqual(web.scanned(db,1400),0)

    def test_latest_price_keeps_sampling_and_template(self):
        import market_web as web
        u=sqlite3.connect(":memory:");self.addCleanup(u.close)
        s=sqlite3.connect(":memory:");self.addCleanup(s.close)
        uu_market.init(u);trial.init(s)
        u.execute("INSERT INTO items VALUES(1,1219,'Blue')")
        u.execute("INSERT INTO rounds VALUES(1,900,1000,'完成',0)")
        u.execute("INSERT INTO rounds VALUES(2,980,1000,'完成',0)")
        for rid,at,price in [(1,960,16400),(2,980,16500)]:
            u.execute("INSERT INTO quotes VALUES(1,?,?,?,105,'步枪',1,950)",(rid,at,price))
        trial.log(s,3,"focus","1219",975,100,"ok",{"rows":[["1","Blue",22,.1,850]]})
        self.assertEqual(web.updates(u,s,1000),[['1219','Blue',980,16500,105,975,22]])
        self.assertEqual(web.updates(u,s,5000),[])

    def test_multi_endpoints_and_graceful_fallback(self):
        import market_web as web
        import multi_market as mm
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            self.assertIsNone(web.multi_snapshot(root,2000))
            self.assertEqual(web.multi_prices(root)["items"],[])
            self.assertIsNone(web.multi_item(root,"AK-47 | Redline (Field-Tested)",2000))

            name="AK-47 | Redline (Field-Tested)"
            db=sqlite3.connect(root/mm.DB_NAME)
            try:
                mm.init_db(db)
                with db:
                    db.execute("INSERT INTO item_meta VALUES(?,?,?,?,?,NULL)",(name,"AK-47 | 红线","枪械","1414","33960"))
                    db.execute("INSERT OR REPLACE INTO meta VALUES('rate','7.2')")
                mm.upsert_quotes(db,[
                    (name,"marketcsgo","USD",14000,1944,None,None,30,1990,2000,1,"https://market.csgo.com",None),
                    (name,"buff","CNY",16800,16800,16100,16100,90,1995,2000,1,"https://buff.163.com/goods/33960",None),
                ])
                mm.compute_arbitrage(db,2000)
            finally:
                db.close()

            ms=web.multi_snapshot(root,2000)
            self.assertEqual(ms["strict30Count"],1)
            self.assertEqual(ms["arbitrage"][0]["buy_source"],"marketcsgo")
            self.assertEqual(ms["arbitrage"][0]["sell_source"],"buff")
            mp=web.multi_prices(root)
            self.assertEqual(mp["items"][0][0],name)
            detail=web.multi_item(root,name,2000)
            self.assertEqual(len(detail["quotes"]),2)
            self.assertEqual(detail["pairs"][0]["strict30"],1)

    def test_mobile_compat_and_view_partition(self):
        import market_web as web
        html=web.frontend_file(Path(__file__).resolve().parent,"market.html").read_text(encoding="utf-8")
        # 守卫测试：禁止使用旧版移动端浏览器（夸克/WebView）不支持的 AbortSignal.timeout
        self.assertNotIn("AbortSignal.timeout",html)
        # 守卫测试：切页必须同步更新 tab 再调用 withTransition/refresh，且在途刷新结束后补拉新 tab
        self.assertIn("tab = btn.dataset.tab;\n    activeKey = '';\n    withTransition(",html)
        self.assertIn("if (pendingForce || reqTab !== tab)",html)
        # 守卫测试：移动端表格锁死 table-layout:fixed 防右侧裁切，吸顶导航不透明防穿透
        self.assertIn("table{table-layout:fixed;width:100%;font-size:13px}",html)
        self.assertIn("header{background:var(--bg)}",html)
        # 守卫测试：前端已彻底移除黄盾库存入口与渲染逻辑，保留管理员可选 /signin 入口
        self.assertNotIn("黄盾",html)
        self.assertNotIn('data-tab="shield"',html)
        self.assertNotIn("renderShieldView",html)
        self.assertIn('href="/signin"',html)
        full=dict(now=100,rate=7.0,pool=[1,2,3],reviews=[{"a":1}],messages=[{"m":1}],
                  multi=dict(arbAt=99,arbitrage=[{"id":"1"}],anomalies=[{"id":"a"}],sources=[]),
                  shield=dict(at=99,accounts=[dict(protectedCount=7)]))
        sub=web.view_snapshot(full,"arb")
        self.assertNotIn("pool",sub)
        self.assertNotIn("reviews",sub)
        self.assertNotIn("shield",sub)
        self.assertEqual(sub["shieldProtected"],7)
        self.assertEqual(len(sub["multi"]["arbitrage"]),1)


import unittest
from unittest.mock import patch
import time
from trial24 import server_uu as uu


class UUTest(unittest.TestCase):
    def test_trend_requires_same_item_and_uu_weekly_sale_view(self):
        p=unittest.mock.MagicMock()
        reply=p.expect_response.return_value.__enter__.return_value.value
        reply.status=200
        reply.json.return_value={"code":0,"data":{}}
        params=dict(templateId="44387",day="7",orderType="1")
        for change in (dict(templateId="1414"),dict(day="180"),dict(orderType="2")):
            reply.request.post_data_json=dict(params,**change)
            with self.assertRaises(ValueError):
                uu.capture(p,"/api/youpin/price/trend/data",lambda:None,time.time()+4,params)

    def test_sale_http_status_not_confused_with_preflight(self):
        net=uu.SaleTrace()
        url="https://pc-api.youpin898.com"+uu.SALE
        net.request(dict(requestId="options",request=dict(url=url,method="OPTIONS")))
        net.response(dict(requestId="options",statusCode=200,headers={}))
        net.request(dict(requestId="other",request=dict(url=url+"X",method="POST")))
        net.response(dict(requestId="other",statusCode=403,headers={}))
        self.assertIsNone(net.status())
        net.request(dict(requestId="post",request=dict(url=url,method="POST")))
        net.response(dict(requestId="post",statusCode=403,headers={"Set-Cookie":"private"}))
        net.failed(dict(requestId="post",corsErrorStatus={"corsError":"MissingAllowOriginHeader"}))
        self.assertEqual(net.status(),403)
        self.assertNotIn("private",str(vars(net)))
        with self.assertRaises(uu.SaleDenied):
            net.raise_if_blocked()

    def test_sale_deny_skips_only_sale(self):
        import sqlite3
        from types import SimpleNamespace
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        uu.t.init(db)
        start=time.time()-1
        with patch.dict("sys.modules",{"playwright.sync_api":SimpleNamespace(TimeoutError=TimeoutError)}), \
                patch.object(uu,"collect",side_effect=uu.SaleDenied()):
            self.assertEqual(uu.one_round(None,db,start,0,False),0)
        self.assertEqual(db.execute("select json_extract(data,'$.issue') from samples").fetchone()[0],"HTTP 403")
        self.assertFalse(uu.t.available(db,"uu-detail",start+400))
        self.assertTrue(uu.t.available(db,"cf",start+400))
        self.assertTrue(uu.t.available(db,"book",start+400))
    def test_direct_buy_does_not_require_sale(self):
        page=unittest.mock.MagicMock()
        page.locator.return_value.filter.return_value.first.is_visible.return_value=False
        raw=dict(templateId=1414,purchaseNo="a",purchasePrice=153,surplusQuantity=2,abradeText="不限")
        book=dict(total=1,purchaseOrderResponseList=[raw])
        def load(p,path,action,deadline):
            self.assertEqual(path,uu.BIDS)
            action()
            return {"data":book}
        row={"orders":[]}
        with patch.object(uu,"capture",side_effect=load):
            uu.buy_book(page,"1414",row,False,time.time()+15,direct=True)
        self.assertIn("listType=20&templateId=1414",page.goto.call_args.args[0])
        self.assertEqual(row["orders"][0]["surplusQuantity"],2)
        self.assertNotIn("offers",row)

    def test_empty_bid_book_does_not_imply_a_sale_quote(self):
        import sqlite3
        db=sqlite3.connect(":memory:");self.addCleanup(db.close)
        uu.t.init(db)
        now=time.time()
        row={"id":"1414","at":now,"orders":[],"total":0,"buy_at":now}
        uu.t.import_uu(db,{"slot":0,"rows":[row],"book_only":True},now,now+86400)
        self.assertEqual(db.execute("select source,status from samples").fetchone()[:],("book","ok"))
        self.assertFalse(db.execute("select 1 from samples where source='uu'").fetchone())
    def test_diagnostics_removed_after_capture(self):
        p=unittest.mock.MagicMock()
        reply=p.expect_response.return_value.__enter__.return_value.value
        reply.status=200
        reply.json.return_value={"Code":0,"Data":[]}
        uu.capture(p,uu.SALE,lambda:None,time.time()+4)
        self.assertEqual(p.on.call_args_list,p.remove_listener.call_args_list)
        self.assertEqual(p.on.call_count,2)
    def test_access_challenge_stops(self):
        p=unittest.mock.Mock()
        p.locator.return_value.inner_text.return_value="安全验证 请完成验证后再继续"
        with self.assertRaises(uu.Stop):
            uu.check_timeout(p)

    def test_incomplete_page_is_not_a_verified_quote(self):
        p=unittest.mock.Mock()
        p.locator.return_value.inner_text.return_value="数据异常，请稍后再试"
        self.assertEqual(uu.check_timeout(p),"页面异常")

    def test_timeout_diagnostic_hides_page_content(self):
        p=unittest.mock.Mock()
        p.locator.return_value.inner_text.return_value="当前在售(30) 我是买家"
        p.evaluate.return_value=[0,0,0]
        self.assertEqual(uu.check_timeout(p),"已显示在售标签 0行 0个在售响应 0个求购响应")
        p.locator.return_value.inner_text.return_value="请验证您的身份"
        with self.assertRaises(uu.Stop):
            uu.check_timeout(p)
    def test_bid_rate_limit_does_not_lose_sale(self):
        got=[]
        sale=dict(Data=[dict(id=4,templateId=1414,price=157,canSold=1,abrade=.34)],TotalCount=41)
        with patch.object(uu,"capture",side_effect=[sale,uu.RateLimited(120)]):
            page=unittest.mock.Mock()
            row=dict(orders=[])
            uu.collect(page,"1414",row,False,time.time()+40,
                       on_quote=lambda r:got.append(r["offers"][0][1]))
            self.assertEqual(got,[157])
            self.assertEqual(row["issue"],"求购限流")
            self.assertEqual(row["orders"],[])
            self.assertIsNone(row.get("total"))
    def test_no_private_fields_or_wrong_template(self):
        offer=dict(id=1, templateId=1414, userId=93, price="156", abrade="0.34",
                   canSold=1, publishTime=1798000000000)
        self.assertEqual(uu.offers([offer], "1414"), [["1",156,.34,1798000000000]])
        self.assertEqual(uu.offers([dict(offer,canSold=0)], "1414"), [])
        with self.assertRaises(ValueError):
            uu.offers([offer],"2611")

    def test_hasnext_false_does_not_prove_complete(self):
        first=dict(purchaseNo="order",templateId=1414,purchasePrice=150,
                   surplusQuantity=1,abradeText="不限",userName="private")
        row={"orders":[]}
        page=dict(total=2,hasNext=False,purchaseOrderResponseList=[first])
        self.assertTrue(uu.append_page(row,page,"1414"))
        self.assertNotIn("userName",row["orders"][0])
        self.assertFalse(uu.append_page(row,page,"1414"))
        self.assertEqual(len(row["orders"]),1)
        self.assertNotEqual(row["total"],len(row["orders"]))

    def test_auth_failure_stops(self):
        with self.assertRaises(uu.Stop):
            uu.validate(403,{})
        with self.assertRaises(uu.Stop):
            uu.validate(200,{"code":2002})
        with self.assertRaises(uu.Stop):
            uu.validate(429,{})

    def test_handover_needs_verified_complete_book(self):
        row = dict(offers=[["1",157,.35,1]], orders=[{}], total=1)
        self.assertTrue(uu.ready(row, deep=True))
        self.assertFalse(uu.ready(dict(row, total=7), deep=True))
        self.assertFalse(uu.ready(dict(row, guest=True), deep=True))
        self.assertFalse(uu.ready(dict(row, issue="不完整"), deep=True))
        self.assertFalse(uu.ready(dict(row, orders=[],total=0), deep=True))
        self.assertTrue(uu.ready(dict(row, total=7), deep=False))

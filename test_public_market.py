import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from http.client import HTTPConnection
from urllib.parse import urlencode


class PublicMarketTest(unittest.TestCase):
    def setUp(self):
        import public_market as app
        self.app=app
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p=patch.object(app,'STORE',Path(tmp.name)/'login.sqlite')
        p.start()
        self.addCleanup(p.stop)
        app.init()

    def test_single_use_expiry_revocation(self):
        a=self.app
        old=a.issue(1000)
        self.assertIsNone(a.consume(old,1301))
        pin=a.issue(1500)
        token=a.consume(pin,1501)
        self.assertTrue(token)
        self.assertIsNone(a.consume(pin,1502))
        self.assertTrue(a.valid(token,1503))
        self.assertFalse(a.valid(token,1502+7*86400))
        a.revoke(token)
        self.assertFalse(a.valid(token,1504))

    def test_attempt_cap(self):
        a=self.app
        pin=a.issue(5000)
        wrong=str((int(pin)+1)%10**10).zfill(10)
        for i in range(5):
            self.assertIsNone(a.consume(wrong,5010+i))
        self.assertIsNone(a.consume(pin,5020))

    def test_snapshot_expiration(self):
        a=self.app
        with patch.object(a,"latest",(0,b'{}',b'')),patch.object(a.time,"monotonic",return_value=16):
            with self.assertRaises(ValueError):
                a.payload("/api",False)

    def test_stable_etag_ignores_volatile_now(self):
        a=self.app
        e1=a.stable_etag({"now":1000,"rate":7.1,"multi":{"arbAt":900}})
        e2=a.stable_etag({"now":1005,"rate":7.1,"multi":{"arbAt":900}})
        e3=a.stable_etag({"now":1005,"rate":7.2,"multi":{"arbAt":900}})
        self.assertEqual(e1,e2)
        self.assertNotEqual(e1,e3)

    def test_access_control(self):
        import time
        a=self.app
        # 验证公网脱敏：无论是否登录都不泄露 shield，未登录隐藏 messages
        pub_s=a.sanitize_public({"now":1,"shield":{"accounts":[{"owner":True}]},"shieldProtected":7,"messages":[{"m":1}],"multi":{"arbTotal":10}},authed=False)
        self.assertFalse(pub_s["authed"])
        self.assertNotIn("shield",pub_s)
        self.assertNotIn("shieldProtected",pub_s)
        self.assertNotIn("messages",pub_s)
        auth_s=a.sanitize_public({"now":1,"shield":{"accounts":[{"owner":True}]},"messages":[{"m":1}]},authed=True)
        self.assertTrue(auth_s["authed"])
        self.assertNotIn("shield",auth_s)
        self.assertIn("messages",auth_s)

        with a.ThreadingHTTPServer(("127.0.0.1",0),a.Gateway) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            def req(path,token="",host=a.HOST,body=None,origin='https://'+a.HOST,ctype="application/x-www-form-urlencoded"):
                c=HTTPConnection(*server.server_address,timeout=3)
                h={"Host":host,"X-Forwarded-Proto":"https","Origin":origin,"Cookie":token}
                if body is not None:h["Content-Type"]=ctype
                c.request("POST" if body is not None else "GET",path,body,h)
                res=c.getresponse()
                return res.status,dict(res.getheaders()),res.read()
            try:
                # 1. 公开只读页免登录直开（返回市场页，不再拦成登录页）
                st_root,h_root,b_root=req("/")
                self.assertEqual(st_root,200)
                self.assertEqual(h_root["Referrer-Policy"],"same-origin")
                self.assertIn(b"CS2",b_root)
                self.assertIn(b".workspace[hidden]{display:none}",b_root)
                self.assertIn(b".whale-full[hidden]{display:none}",b_root)
                self.assertIn(b".toolbar[hidden]{display:none}",b_root)
                self.assertIn(b".kpi-strip[hidden]{display:none}",b_root)
                self.assertIn(b".ov-board[hidden]{display:none}",b_root)
                self.assertIn(b"height:100dvh;overflow:hidden",b_root)
                self.assertIn(b"height:auto;min-height:100dvh;overflow:visible",b_root)
                self.assertIn(b'id="flow-hud"',b_root)
                self.assertIn(b'id="mc-hud"',b_root)
                self.assertIn(b'id="stealth-hud"',b_root)
                self.assertIn(b'id="overview-board"',b_root)
                self.assertIn(b'data-ver="',b_root)
                self.assertNotIn(b'__HTML_VER__',b_root)
                self.assertIn(b'data-tab="overview" aria-selected="true"',b_root)
                self.assertIn(b'id="plat-mini-win"',b_root)
                self.assertIn("潜伏猎手".encode("utf-8"),b_root)
                self.assertNotIn(b'id="flow-xhair"',b_root)
                self.assertNotIn(b'id="flow-tip"',b_root)
                self.assertNotIn(b'id="mc-xhair"',b_root)
                self.assertNotIn(b'id="mc-tip"',b_root)
                self.assertIn(b".muted-txt{color:var(--muted)",b_root)
                self.assertIn(b"wsEl.classList.toggle('whale-desk', tab === 'whales')",b_root)
                self.assertIn(b"function patchSide(",b_root)
                self.assertNotIn(b'data-tab="reviews"',b_root)
                self.assertNotIn(b'data-tab="anomalies"',b_root)
                self.assertNotIn(b'data-tab="messages"',b_root)
                self.assertNotIn("海外挂单".encode("utf-8"),b_root)
                self.assertIn("边缘候选".encode("utf-8"),b_root)
                self.assertNotIn(b"hint?.dumpRisk",b_root)
                self.assertNotIn(b"one-time-code",b_root)
                # /signin 保留给管理员登录管理操作
                self.assertIn(b"one-time-code",req("/signin")[2])
                self.assertEqual(req("/",host="other.org")[0],403)
                with patch.object(a,"payload",return_value=b'{"authed":false,"ok":true}'):
                    self.assertEqual(req("/api")[0],200)
                    self.assertEqual(req("/prices")[0],200)
                    self.assertEqual(req("/multi/prices")[0],200)
                    self.assertEqual(req("/tradeup/list")[0],200)
                    self.assertEqual(req("/tradeup/search?q=AK")[0],200)
                    self.assertEqual(req("/whale/item?name=AK")[0],200)
                    self.assertEqual(req("/whale/search?q=MP9")[0],200)
                    self.assertEqual(req("/stealth/item?name=AK")[0],200)
                    self.assertEqual(req("/stealth/search?q=MP9")[0],200)
                    self.assertEqual(req("/../trial24/window.json")[0],404)
                # 只读模拟汰换接口支持公网免登录，但仍校验 Origin 与 JSON 类型
                with patch.object(a.web.tc,"parse_tradeup_links",return_value={"ok":True,"slots":[],"errors":[]}), \
                     patch.object(a.web.tc,"simulate_custom_contract",return_value={"ok":True,"ready":False}):
                    self.assertEqual(req("/tradeup/parse_links",body='{"text":""}',ctype="application/json")[0],200)
                    self.assertEqual(req("/tradeup/custom_sim",body='{"items":[]}',ctype="application/json")[0],200)
                    self.assertEqual(req("/tradeup/custom_sim",body='{"items":[]}',ctype="application/json",origin="https://evil.org")[0],403)
                # 2. 写操作（增删监控/大商）未登录必须继续返回 401
                body=urlencode(dict(code=a.issue(time.time())))
                self.assertEqual(req("/login",body=body,origin="https://other.org")[0],403)
                self.assertEqual(req("/shield/add",body=urlencode(dict(target="76561198000000001")))[0],401)
                self.assertEqual(req("/shield/remove",body=urlencode(dict(id="76561198000000001")))[0],401)
                self.assertEqual(req("/whale/bulk_add",body=urlencode(dict(targets="76561198000000001")))[0],401)
                self.assertEqual(req("/whale/promote",body=urlencode(dict(id="76561198000000001",tier="S")))[0],401)
                self.assertEqual(req("/whale/ignore",body=urlencode(dict(id="76561198000000001")))[0],401)
                # 3. 登录后签发安全 Cookie，登出后失效
                code,headers,_=req("/login",body=body)
                self.assertEqual(code,303)
                cookie=headers["Set-Cookie"]
                for x in ["Secure","HttpOnly","SameSite=Strict"]:self.assertIn(x,cookie)
                token=cookie.split(";")[0]
                self.assertTrue(a.valid(token.split("=",1)[1],time.time()))
                self.assertEqual(req("/logout",token,body="")[0],303)
                self.assertFalse(a.valid(token.split("=",1)[1],time.time()))
            finally:
                server.shutdown()

    def test_market_html_contains_broad_index_hero_and_originator_filters(self):
        import market_web as web
        html = web.frontend_file(Path(__file__).resolve().parent, "market.html").read_text(encoding="utf-8")
        for token in (
            'id="ov-broad-card"',
            "CS2 大盘指数 (SteamDT)",
            'value="alpha_orig"',
            'value="no_follower"',
            'value="originator_only"',
            "const RADAR_SF_HTML",
            "sf.innerHTML = RADAR_SF_HTML;",
            "历史做盘复盘表",
            'value="t_dump"',
            'value="t_swing"',
            'value="mega_100w"',
            "renderTSignalDetail",
            "tab === 'whales' && segFilter === 'all'",
            "tab === 'whales' && segFilter === 'roster'",
        ):
            self.assertIn(token, html)
        self.assertGreaterEqual(html.count("sf.innerHTML = RADAR_SF_HTML;"), 2)


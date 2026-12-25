"""仅为行情站提供登录保护，不反代任意 URL。只有服务器本地命令能签发登录码。"""
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import closing
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import market_web as web

HOST=os.environ.get("PUBLIC_HOST","localhost")
STORE=Path.home()/".local/state/cs2-site/login.sqlite"
COOKIE="__Host-cs2"
LIFE=7*86400


def init():
    STORE.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with closing(sqlite3.connect(STORE)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS login(single INTEGER PRIMARY KEY, pin TEXT, expiry INTEGER, attempts INTEGER);
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, expiry INTEGER);
        """)


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def issue(now):
    pin=f"{secrets.randbelow(10**10):010d}"
    with closing(sqlite3.connect(STORE)) as db,db:
        db.execute("DELETE FROM sessions WHERE expiry<=?",(now,))
        db.execute("INSERT OR REPLACE INTO login VALUES(1,?,?,0)",(digest(pin),now+300))
    return pin


def consume(code,now):
    with closing(sqlite3.connect(STORE)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT pin FROM login WHERE expiry>? AND attempts<5",(now,)).fetchone()
        if not row:
            return None
        if not secrets.compare_digest(row[0],digest(code)):
            db.execute("UPDATE login SET attempts=attempts+1")
            return None
        db.execute("DELETE FROM login")
        token=secrets.token_urlsafe(32)
        db.execute("INSERT INTO sessions VALUES(?,?)",(digest(token),now+LIFE))
        return token


def valid(token,now):
    if not token:
        return False
    with closing(sqlite3.connect(STORE)) as db:
        return bool(db.execute("SELECT 1 FROM sessions WHERE token=? AND expiry>?",(digest(token),now)).fetchone())


def revoke(token):
    with closing(sqlite3.connect(STORE)) as db,db:
        db.execute("DELETE FROM sessions WHERE token=?",(digest(token),))


# 异步生成只读快照，多个客户端共享，不把网页刷新变成交易平台请求。
latest=None
latest_pub=None
view_cache={}
pub_view_cache={}
html_cache=None
price_cache=None
multi_price_cache=None


def encode(data):
    return json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()


def sanitize_public(obj,authed=False):
    """公网响应脱敏：彻底不对外输出本人私密黄盾库存；未登录时隐藏 QQ 推送记录，仅标 authed=False。"""
    clean={k:v for k,v in obj.items() if k not in ("shield","shieldProtected","shieldReady")}
    clean["authed"]=bool(authed)
    if not authed:
        clean.pop("messages",None)
    return clean


def stable_etag(obj):
    # 排除每秒变化的 now 字段，使内容未变时稳定命中 HTTP 304（0 字节传输）
    stable={k:v for k,v in obj.items() if k!="now"}
    return '"'+hashlib.sha256(encode(stable)).hexdigest()[:16]+'"'


def rebuild():
    global latest,latest_pub,view_cache,pub_view_cache,price_cache,multi_price_cache
    snapshot=web.snapshot(web.ROOT,time.time())
    mono=time.monotonic()
    auth_full=sanitize_public(snapshot,authed=True)
    pub_full=sanitize_public(snapshot,authed=False)
    data=encode(auth_full)
    latest=(mono,data,gzip.compress(data,compresslevel=3),stable_etag(auth_full))
    pdata=encode(pub_full)
    latest_pub=(mono,pdata,gzip.compress(pdata,compresslevel=3),stable_etag(pub_full))
    vc={}
    pvc={}
    for v in web.VIEWS:
        sub=web.view_snapshot(snapshot,v)
        asub=sanitize_public(sub,authed=True)
        raw=encode(asub)
        vc[v]=(mono,raw,gzip.compress(raw,compresslevel=3),stable_etag(asub))
        psub=sanitize_public(sub,authed=False)
        praw=encode(psub)
        pvc[v]=(mono,praw,gzip.compress(praw,compresslevel=3),stable_etag(psub))
    view_cache=vc
    pub_view_cache=pvc
    if not price_cache or price_cache[0]!=snapshot["lastBatch"]:
        book=web.prices(web.ROOT)
        raw=encode(book)
        price_cache=(book["at"],raw,gzip.compress(raw,compresslevel=4))
    multi_at=(snapshot.get("multi") or {}).get("arbAt")
    if multi_at and (not multi_price_cache or multi_price_cache[0]!=multi_at):
        try:
            mbook=web.multi_prices(web.ROOT)
            mraw=encode(mbook)
            multi_price_cache=(multi_at,mraw,gzip.compress(mraw,compresslevel=4))
        except (sqlite3.Error,OSError,ValueError):
            pass


def update():
    while True:
        try:
            rebuild()
        except Exception as exc:
            print("行情快照更新失败",type(exc).__name__,flush=True)
        time.sleep(2)


def html_payload(compressed):
    global html_cache
    p=web.frontend_file(web.ROOT,"market.html")
    mt=p.stat().st_mtime_ns
    if not html_cache or html_cache[0]!=mt:
        raw=web.html_bytes(web.ROOT)
        html_cache=(mt,raw,gzip.compress(raw,compresslevel=5))
    return html_cache[2 if compressed else 1]


def api_entry(path,authed=True):
    view=parse_qs(urlsplit(path).query).get("view",[""])[0]
    cache=view_cache if authed else pub_view_cache
    if view in web.VIEWS and view in cache:
        return cache[view]
    return latest if authed else (latest_pub or latest)


def payload(path,compressed,authed=True):
    parts=urlsplit(path)
    route=parts.path
    if route=="/":
        return html_payload(compressed)
    if route=="/api":
        snap=api_entry(path,authed=authed)
        if not snap or time.monotonic()-snap[0]>15:
            raise ValueError("行情快照过期")
        return snap[2 if compressed else 1]
    if route=="/prices":
        if not price_cache:
            raise ValueError("查价表尚未生成")
        return price_cache[2 if compressed else 1]
    if route=="/multi/prices":
        if not multi_price_cache:
            raw=encode(web.multi_prices(web.ROOT))
            return gzip.compress(raw,compresslevel=4) if compressed else raw
        return multi_price_cache[2 if compressed else 1]
    if route=="/multi/item":
        nm=parse_qs(parts.query).get("name",[""])[0]
        detail=web.multi_item(web.ROOT,nm,time.time())
        if detail is None:
            raise KeyError(nm)
        return encode(detail)
    if route=="/whale/item":
        nm=parse_qs(parts.query).get("name",[""])[0]
        detail=web.wr.item_detail(web.ROOT,nm,int(time.time()))
        if detail is None:
            raise KeyError(nm)
        return encode(detail)
    if route=="/whale/search":
        kw=parse_qs(parts.query).get("q",[""])[0]
        return encode(web.wr.search_radar(web.ROOT,kw,limit=60))
    if route=="/whale/account":
        sid=parse_qs(parts.query).get("id",[""])[0]
        detail=web.wr.account_detail(web.ROOT,sid,int(time.time()))
        if detail is None:
            raise KeyError(sid)
        return encode(detail)
    if route=="/stealth/item":
        nm=parse_qs(parts.query).get("name",[""])[0]
        detail=web.sr.item_detail(web.ROOT,nm,int(time.time()))
        if detail is None:
            raise KeyError(nm)
        return encode(detail)
    if route=="/stealth/search":
        kw=parse_qs(parts.query).get("q",[""])[0]
        return encode(web.sr.search_items(web.ROOT,kw,int(time.time()),limit=40))
    if route=="/tradeup/list":
        q=parse_qs(parts.query)
        bm=q.get("buy_mode",["domestic"])[0]
        detail=web.te.compute_tradeups(web.ROOT,int(time.time()),buy_mode=bm)
        if detail is None:
            raise KeyError(bm)
        raw=encode(detail)
        return gzip.compress(raw,compresslevel=3) if compressed else raw
    if route=="/tradeup/sim":
        q=parse_qs(parts.query)
        fid=q.get("id",[""])[0]
        bm=q.get("buy_mode",["domestic"])[0]
        norm_s=q.get("norm",[""])[0]
        norm_v=float(norm_s) if norm_s!="" else None
        detail=web.te.simulate_by_id(web.ROOT,fid,int(time.time()),buy_mode=bm,avg_norm=norm_v)
        if detail is None:
            raise KeyError(fid)
        return encode(detail)
    if route=="/tradeup/search":
        q=parse_qs(parts.query)
        kw=q.get("q",[""])[0]
        return encode(web.tc.search_tradeable_skins(web.ROOT,kw,limit=25,now=int(time.time())))
    return encode(web.trend(web.ROOT,int(route.split("/")[-1])))


class Gateway(BaseHTTPRequestHandler):
    server_version="CS2"
    sys_version=""

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self,*args):
        pass

    def allowed(self):
        return self.headers.get("Host")==HOST and self.headers.get("X-Forwarded-Proto")=="https"

    def token(self):
        cookie=SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie",""))
        except CookieError:
            return ""
        return cookie[COOKIE].value if COOKIE in cookie else ""

    def respond(self,status,data=b"",ctype="text/plain",token=None,compressed=False,etag=None):
        self.send_response(status)
        self.send_header("Content-Type",ctype+"; charset=utf-8")
        self.send_header("Cache-Control","private, no-store")
        self.send_header("Content-Length",str(len(data)))
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","same-origin")
        self.send_header("Strict-Transport-Security","max-age=86400")
        self.send_header("Content-Security-Policy","default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if etag:
            self.send_header("ETag",etag)
        if compressed:
            self.send_header("Content-Encoding","gzip")
        if status==303:
            self.send_header("Location","/")
        if token is not None:
            self.send_header("Set-Cookie",f"{COOKIE}={token}; Path=/; Max-Age={LIFE if token else 0}; Secure; HttpOnly; SameSite=Strict")
        self.end_headers()
        if status!=304:
            self.wfile.write(data)

    def signin(self,failed=False):
        html=web.frontend_file(web.ROOT,"signin.html").read_text(encoding="utf8")
        return self.respond(401 if failed else 200,html.replace("<!--notice-->","登录码无效或已过期，请重新获取。" if failed else "").encode(),"text/html")

    def do_GET(self):
        if not self.allowed():
            return self.respond(403)
        parts=urlsplit(self.path)
        route=parts.path
        if route=="/signin":
            return self.signin()
        if route not in ("/","/api","/prices","/multi/prices","/multi/item","/whale/item","/whale/search","/whale/account","/stealth/item","/stealth/search","/tradeup/list","/tradeup/sim","/tradeup/search") and not re.fullmatch(r"/trend/[0-9]{1,12}",route):
            return self.respond(404)
        authed=valid(self.token(),time.time())
        snap=api_entry(self.path,authed=authed) if route=="/api" else None
        if snap and len(snap)>=4 and time.monotonic()-snap[0]<=15:
            if self.headers.get("If-None-Match")==snap[3]:
                return self.respond(304,b"","application/json",etag=snap[3])
        compressed=route in ("/","/api","/prices","/multi/prices","/tradeup/list") and "gzip" in self.headers.get("Accept-Encoding","")
        try:
            data=payload(self.path,compressed,authed=authed)
        except KeyError:
            return self.respond(404)
        except (OSError,ValueError,sqlite3.Error):
            return self.respond(503)
        etag=snap[3] if (snap and len(snap)>=4) else None
        return self.respond(200,data,"text/html" if route=="/" else "application/json",compressed=compressed,etag=etag)

    def do_POST(self):
        if not self.allowed() or self.headers.get("Origin")!="https://"+HOST:
            return self.respond(403)
        if self.path=="/logout":
            revoke(self.token())
            return self.respond(303,token="")
        # 模拟汰换（纯只读解析与核算，不写库，公网免登录可用，严格防 SSRF 仅提取数字 ID）
        if self.path in ("/tradeup/parse_links","/tradeup/custom_sim"):
            if self.headers.get_content_type()!="application/json":
                return self.respond(400)
            size=self.headers.get("Content-Length","")
            if not re.fullmatch(r"[0-9]{1,5}",size) or int(size)>32768:
                return self.respond(400)
            try:
                j=json.loads(self.rfile.read(int(size)).decode("utf-8","replace") or "{}")
                if self.path=="/tradeup/parse_links":
                    out=web.tc.parse_tradeup_links(web.ROOT,str(j.get("text") or ""),now=int(time.time()))
                else:
                    out=web.tc.simulate_custom_contract(web.ROOT,j.get("items") or [],now=int(time.time()))
                return self.respond(200,encode(out),"application/json")
            except Exception as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
        if self.headers.get_content_type()!="application/x-www-form-urlencoded":
            return self.respond(404)
        size=self.headers.get("Content-Length","")
        if not re.fullmatch(r"[0-9]{1,5}",size) or int(size)>65536:
            return self.respond(400)
        form=parse_qs(self.rfile.read(int(size)).decode("utf-8","replace"))
        if self.path=="/login":
            if int(size)>128:
                return self.respond(400)
            code=form.get("code",[""])[0]
            token=consume(code.strip(),time.time())
            return self.respond(303,token=token) if token else self.signin(True)
        if not valid(self.token(),time.time()):
            return self.respond(401)
        if self.path=="/shield/add":
            target=form.get("target",[""])[0]
            label=form.get("label",[""])[0]
            try:
                sid=web.shield.add_target(web.ROOT,target,label,int(time.time()),vanity=web.shield.resolve_vanity)
            except Exception as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
            threading.Thread(target=web.shield.fetch_one,args=(web.ROOT,sid),daemon=True).start()
            threading.Thread(target=rebuild,daemon=True).start()
            return self.respond(200,encode({"ok":True,"id":sid}),"application/json")
        if self.path=="/shield/remove":
            sid=form.get("id",[""])[0]
            try:
                web.shield.remove_target(web.ROOT,sid)
            except Exception as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
            threading.Thread(target=rebuild,daemon=True).start()
            return self.respond(200,encode({"ok":True}),"application/json")
        if self.path=="/shield/refresh":
            sid=form.get("id",[""])[0]
            try:
                sid=web.shield.resolve(sid)
            except ValueError as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
            threading.Thread(target=web.shield.fetch_one,args=(web.ROOT,sid),daemon=True).start()
            return self.respond(200,encode({"ok":True,"id":sid}),"application/json")
        if self.path=="/whale/bulk_add":
            valid_ids,invalid=web.wr.parse_bulk_targets(form.get("targets",[""])[0])
            tier=form.get("tier",["A"])[0]
            try:
                added=[]
                with closing(web.wr.connect(web.ROOT)) as wdb:
                    for sid in valid_ids[:500]:
                        web.wr.enroll_whale(wdb,sid,tier=tier,pinned=1,auto_added=0,now=int(time.time()))
                        added.append(sid)
            except Exception as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
            threading.Thread(target=rebuild,daemon=True).start()
            return self.respond(200,encode({"ok":True,"added":len(added),"invalid":invalid[:10]}),"application/json")
        if self.path=="/whale/promote":
            sid=form.get("id",[""])[0]
            tier=form.get("tier",["A"])[0]
            label=form.get("label",[""])[0]
            try:
                with closing(web.wr.connect(web.ROOT)) as wdb:
                    sid=web.wr.enroll_whale(wdb,sid,label=label,tier=tier,pinned=1,auto_added=0,now=int(time.time()))
            except Exception as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
            threading.Thread(target=rebuild,daemon=True).start()
            return self.respond(200,encode({"ok":True,"id":sid,"tier":tier}),"application/json")
        if self.path=="/whale/ignore":
            sid=form.get("id",[""])[0]
            try:
                with closing(web.wr.connect(web.ROOT)) as wdb:
                    web.wr.remove_or_ignore(wdb,sid)
            except Exception as exc:
                return self.respond(400,encode({"ok":False,"error":str(exc)}),"application/json")
            threading.Thread(target=rebuild,daemon=True).start()
            return self.respond(200,encode({"ok":True}),"application/json")
        return self.respond(404)


if __name__=="__main__":
    os.umask(0o077)
    init()
    if sys.argv[1:]==["code"]:
        print(issue(time.time()))
    elif sys.argv[1:]==["serve"]:
        threading.Thread(target=update,daemon=True).start()
        ThreadingHTTPServer(("127.0.0.1",18731),Gateway).serve_forever()
    else:
        raise SystemExit("使用 serve 或 code")


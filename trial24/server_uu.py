"""服务器正常商品页采样。独立匿名浏览器，不读取 Windows 会话。"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from . import trial as t
from . import instant

PROFILE = Path.home()/".local/share/cs2-market/uu-trial"
SALE = "/api/homepage/pc/goods/market/queryOnSaleCommodityList"
BIDS = "/api/youpin/bff/trade/purchase/order/getTemplatePurchaseOrderListPC"
FIELDS = "purchaseNo purchasePrice surplusQuantity abradeText fadeText specialStyle typeId type purchaseLabelList templateId".split()


class Stop(Exception):
    """访问被拒、限流或需要用户验证时停止。"""


class SaleDenied(Stop):
    """在售详情 POST 返回拒绝，停用该来源。"""


class SaleTrace:
    """浏览器可能只发出 requestfailed；按请求编号区分预检和真正的在售响应。"""
    def __init__(self):
        self.post=None
        self.codes={}
        self.cors=None

    def request(self,event):
        req=event["request"]
        url=urlsplit(req["url"])
        if req["method"]=="POST" and url.hostname=="pc-api.youpin898.com" and url.path==SALE:
            self.post=event["requestId"]

    def response(self,event):
        self.codes[event["requestId"]]=event["statusCode"]

    def failed(self,event):
        if self.post==event["requestId"]:
            self.cors=event.get("corsErrorStatus",{}).get("corsError")

    def status(self):
        return self.codes.get(self.post)

    def raise_if_blocked(self):
        code=self.status()
        print("在售详情 POST",code or "未获取状态码",self.cors or "",flush=True)
        if code==403:
            raise SaleDenied()
        if code in (401,429):
            raise Stop("详情登录失效或限流")


class RateLimited(Stop):
    def __init__(self,seconds):
        self.seconds=seconds


def validate(status, payload):
    if status in (401,403,429) or (status==200 and payload.get("Code",payload.get("code"))!=0):
        raise Stop("平台限制或业务异常")
    if status!=200:
        raise ValueError("未取得有效页面")


def offers(data, tid):
    result=[]
    for x in data:
        if str(x["templateId"])!=tid:
            raise ValueError("规格不符")
        if x.get("canSold")==1 and float(x["price"])>0:
            ts=x.get("publishTime")
            if isinstance(ts,str) and not ts.isdecimal():
                ts=(t.stamp(ts) or 0)*1000 or None
            wear=x.get("abrade")
            result.append([str(x["id"]),float(x["price"]),None if wear is None else float(wear),ts])
    return result


def append_page(row,book,tid):
    prev={str(o["purchaseNo"]) for o in row["orders"]}
    n=len(prev)
    if "total" in row and row["total"]!=book["total"]:
        row["issue"]="翻页总数变化"
    row["total"]=book["total"]
    for x in book["purchaseOrderResponseList"]:
        if str(x["templateId"])!=tid:
            raise ValueError("求购规格不符")
        if x.get("purchaseNo") and str(x["purchaseNo"]) not in prev:
            prev.add(str(x["purchaseNo"]))
            row["orders"].append({k:x.get(k) for k in FIELDS})
    return n<len(prev)<row["total"]


def check_timeout(p):
    text=p.locator("body").inner_text(timeout=2500)
    # 只记录故障分类，不输出账号、页面正文或网络请求参数。
    if any(k in text for k in ("请完成验证","访问受限","请求频繁","滑动验证","安全验证","访问过于频繁","操作过于频繁","请先登录","请验证","请进行验证","人机验证")):
        raise Stop("详情页提示验证、限流或登录")
    if any(k in text for k in ("异常","稍后再试","加载失败","系统繁忙")):
        return "页面异常"
    if "当前在售" in text:
        rows,sales,bids=p.evaluate("""() => {
            const paths=performance.getEntriesByType("resource").map(r=>new URL(r.name).pathname)
            return [document.querySelectorAll("tbody tr").length,
                    paths.filter(p=>p.endsWith("/queryOnSaleCommodityList")).length,
                    paths.filter(p=>p.endsWith("/getTemplatePurchaseOrderListPC")).length]
        }""")
        return f"已显示在售标签 {rows}行 {sales}个在售响应 {bids}个求购响应"
    return "未显示在售标签"


def capture(p,path,action,deadline,params=None):
    if time.time()>=deadline:
        raise TimeoutError
    def expected(r):
        u=urlsplit(r.url)
        return r.request.method=="POST" and u.hostname=="pc-api.youpin898.com" and u.path==path
    def failed(req):
        if urlsplit(req.url).path.endswith(path.split("/")[-1]):
            value=req.failure or ""
            print("详情请求失败",req.method,value.split()[0][:60] if value.startswith("net::") else "网络失败",flush=True)
    def observed(r):
        u=urlsplit(r.url)
        if u.path.endswith(path.split("/")[-1]) and not expected(r):
            print("详情响应未匹配",r.status,r.request.method,u.hostname if (u.hostname or "").endswith(".youpin898.com") else "其他域",flush=True)
    client=None
    if path==SALE:
        trace=SaleTrace()
        client=p.context.new_cdp_session(p)
        client.on("Network.requestWillBeSent",trace.request)
        client.on("Network.responseReceivedExtraInfo",trace.response)
        client.on("Network.loadingFailed",trace.failed)
        client.send("Network.enable")
    p.on("requestfailed",failed)
    p.on("response",observed)
    try:
        with p.expect_response(expected,timeout=min(14000,max(1,(deadline-time.time())*1000))) as event:
            action()
    except Exception as exc:
        if type(exc).__name__=="TimeoutError":
            print("详情超时",path.split("/")[-1],check_timeout(p),flush=True)
            if client:
                trace.raise_if_blocked()
        raise
    finally:
        p.remove_listener("requestfailed",failed)
        p.remove_listener("response",observed)
        if client:
            client.detach()
    r=event.value
    if path==SALE and r.status==403:
        raise SaleDenied()
    if r.status==429:
        raise RateLimited(t.retry_delay(r.headers.get("retry-after")))
    data=r.json() if r.status==200 else {}
    validate(r.status,data)
    if params:
        body=r.request.post_data_json
        if not isinstance(body,dict) or any(str(body.get(k))!=v for k,v in params.items()):
            raise ValueError("走势图模板、周期或类型不符")
    return data


def collect(p,tid,row,deep,deadline,on_quote=None):
    start=time.time()
    url="https://www.youpin898.com/market/goods-list?listType=10&templateId="+tid+"&gameId=730"
    sale=capture(p,SALE,lambda:p.goto(url,wait_until="domcontentloaded"),deadline)
    row.update(at=time.time(),ms=(time.time()-start)*1000,stock=sale.get("TotalCount"),
               offers=offers(sale["Data"],tid))
    if on_quote:
        on_quote(row)
    buy_book(p,tid,row,deep,deadline)


def buy_book(p,tid,row,deep,deadline,direct=False):
    """从官方当前求购页独立读取，或从已打开的在售页切换。"""
    until=getattr(p,"_uu_backoff",0)
    if isinstance(until,(int,float)) and time.time()<until:
        row["issue"]="求购退避"
        return
    before=time.time()
    for index in range(10 if deep else 1):
        if index==0 and direct:
            url=f"https://www.youpin898.com/market/goods-list?listType=20&templateId={tid}&gameId=730"
            go=lambda:p.goto(url,wait_until="domcontentloaded")
        elif index==0:
            go=p.get_by_role("tab",name="当前求购").click
        else:
            # 在售和求购页签各有一套分页，只点可见求购面板的页码。
            if time.time()+5>=deadline:
                break
            button=p.locator(f'[role=tabpanel]:visible [class*="paginationItem"]:visible:text-is("{index+1}")')
            if button.count()!=1:
                break
            go=lambda:button.click(timeout=2200)
        try:
            book=capture(p,BIDS,go,deadline)["data"]
        except RateLimited as err:
            p._uu_backoff=time.time()+err.seconds
            row.update(orders=[],total=None,issue="求购限流")
            return
        except Exception as exc:
            if not index or type(exc).__name__!="TimeoutError":
                raise
            if any(k in p.locator("body").inner_text() for k in ("请完成验证","访问受限","请求频繁","滑动验证")):
                raise Stop from exc
            print("求购翻页超时，保留已核实页面",tid,index,flush=True)
            break
        row.update(buy_at=time.time(),buy_ms=(time.time()-before)*1000)
        more=append_page(row,book,tid)
        if index == 0:
            p.get_by_text("求购单价",exact=True).first.wait_for()
            if p.locator("span[class*='user-name']").filter(has_text="登录").first.is_visible():
                row["guest"]=True
                row.update(orders=[],issue="需要登录",total=None)
                break
        if not more:
            break


def book_round(p,db,start,slot,lookup=None,catalog=None,read_book=None,market=None):
    """只为当前轮已取得、仍有复核时间的同款海外报价读取求购。"""
    from playwright.sync_api import TimeoutError as PageTimeout
    now=time.time()
    fixed=db.execute("""SELECT c.item,c.at,c.data FROM samples c
          WHERE c.slot=? AND c.source='cf' AND c.status='ok' AND c.at BETWEEN ? AND ?
          AND NOT EXISTS (SELECT 1 FROM samples b WHERE b.slot=c.slot AND b.item=c.item
                          AND b.source IN ('book','uu')) ORDER BY c.at""",(slot,now-25,now)).fetchall()
    for tid,ct,data in fixed:
        deadline=ct+30 if start is None else min(start+86400,ct+30)
        listings=json.loads(data).get("rows",[])
        if time.time()+5>=deadline or not listings or tid not in t.WATCH or listings[0][1]!=t.WATCH[tid]:
            continue
        row=dict(id=tid,at=time.time(),orders=[])
        try:
            if read_book:
                read_book(p,tid,row,deadline)
            else:
                buy_book(p,tid,row,False,deadline,direct=True)
            if lookup and not row.get("issue") and row.get("buy_at"):
                if t.comparable(ct,row["buy_at"]):
                    name=t.WATCH[tid]
                    ref=dict(template=tid,name=name,cn=catalog[name][1])
                    quote=instant.list_page(market,name,tid,ct,time.time()) or lookup(ref,deadline)
                    if quote:
                        row.update(list_at=quote["at"],list_price=quote["list_price"],stock=quote["stock"])
        except (TimeoutError,PageTimeout,ValueError,KeyError,TypeError) as exc:
            row["issue"]=type(exc).__name__
        packet=dict(origin="server",slot=slot,book_only=True,rows=[row])
        if start is None:
            t.save_rows(db,packet,slot,slot*60,slot*60,slot*60+60)
        else:
            t.import_uu(db,packet,start,start+86400)
        print("独立求购",slot,tid,len(row["orders"]),row.get("total"),row.get("issue","ok"),flush=True)
        if row.get("issue"):
            break


def ready(row,deep):
    if not row["offers"] or not row["orders"] or row.get("issue") or row.get("guest"):
        return False
    return not deep or row.get("total")==len(row["orders"])


def one_round(p,db,start,slot,probe):
    from playwright.sync_api import TimeoutError as PageTimeout
    deadline=min(start+86400,start+slot*60+130) if not probe else time.time()+125
    good=0
    for tid in sorted(t.WATCH,key=int):
        if time.time()>=deadline:
            break
        if not probe and db.execute("SELECT 1 FROM samples WHERE slot=? AND source='uu' AND item=?",
                                    (slot,tid)).fetchone():
            continue
        row=dict(id=tid,at=time.time(),offers=[],orders=[])
        try:
            def observed(data):
                if not probe:
                    instant.on_quote(db,slot,tid,data)
            collect(p,tid,row,probe or slot%60==3,deadline,observed)
        except SaleDenied:
            if probe:
                raise
            row["issue"]="HTTP 403"
            t.block(db,"uu-detail",start+86400)
        except (TimeoutError,PageTimeout,ValueError,KeyError,TypeError) as err:
            row["issue"]=type(err).__name__
            if any(k in p.locator("body").inner_text() for k in ("请完成验证","访问受限","请求频繁","滑动验证")):
                raise Stop
        if row.get("issue"):
            row["total"]=None
        limited=row.get("issue") in ("求购限流","求购退避")
        if ready(row,deep=probe) or (limited and not probe and row["offers"]):
            good+=1
        print(slot,tid,len(row["offers"]),len(row["orders"]),row.get("total"),row.get("issue","ok"),flush=True)
        if not probe:
            t.import_uu(db,dict(slot=slot,rows=[row],origin="server"),start,start+86400)
        if row.get("issue") and not limited:
            break
    return good


def main(probe):
    import fcntl
    from playwright.sync_api import sync_playwright
    os.umask(0o077)
    start=json.loads((t.ROOT/"window.json").read_bytes())["start"]
    if time.time()>=start+86400:
        return
    lock=(t.ROOT/"uu.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    PROFILE.mkdir(mode=0o700,parents=True,exist_ok=True)
    db=sqlite3.connect(t.ROOT/"shadow.sqlite",timeout=15) if not probe else None
    with sync_playwright() as pw:
        ctx=pw.chromium.launch_persistent_context(str(PROFILE),headless=False,chromium_sandbox=True,
             locale="zh-CN",timezone_id="Asia/Shanghai",viewport={"width":1280,"height":880})
        try:
            p=ctx.pages[0] if ctx.pages else ctx.new_page()
            p.set_default_timeout(14000)
            if probe:
                if one_round(p,None,start,0,True)!=len(t.WATCH):
                    raise SystemExit(2)
                return
            failures=0
            db.row_factory=sqlite3.Row
            instant.init(db)
            enabled=max(time.time()-10,float(instant.LIVE.read_text())) if instant.LIVE.exists() else None
            while time.time()<start+86400:
                slot=int((time.time()-start)//180)*3
                due=start+slot*60
                if slot>=0 and time.time()-due<25 and not db.execute(
                        "SELECT 1 FROM samples WHERE source='uu' AND slot=?",(slot,)).fetchone():
                    good=one_round(p,db,start,slot,False)
                    failures=0 if good==len(t.WATCH) else failures+1
                    if failures>=3:
                        raise Stop
                until=min(due+180,start+86400)
                while time.time()<until:
                    if enabled and time.time()+5<until:
                        try:
                            instant.verify_feed(p,db,until,enabled)
                        except Stop:
                            raise
                        except Exception as exc:
                            print("新单快查暂停至下轮",type(exc).__name__,flush=True)
                            time.sleep(max(0,until-time.time()))
                    time.sleep(min(1.5,max(0,until-time.time())))
        finally:
            ctx.close()


if __name__=="__main__":
    try:
        main("--probe" in sys.argv)
    except Stop:
        print("暂停悠悠采集，请核对平台可用性。",flush=True)
        sys.exit(42)

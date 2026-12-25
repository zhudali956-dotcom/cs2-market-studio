"""单个悠悠浏览器调度器。原六款和新挂单复查优先，空档逐页读取分类。"""
import json
import math
from collections import OrderedDict
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from monitor import ROOT
from trial24 import instant, server_uu, trial
import uu_market as m
import resale

# 保留旧分类页校验，现行计划使用网站的在售数量降序与最低价筛选。
HEADS=("步枪","手枪","微型冲锋枪","霰弹枪","机枪","装备","手套","匕首","探员","印花")
TYPES=dict(zip(HEADS,["CSGO_Type_Rifle_Unlimited","CSGO_Type_Pistol_Unlimited",
    "CSGO_Type_SMG_Unlimited","CSGO_Type_Shotgun_Unlimited","CSGO_Type_Machinegun_Unlimited",
    "CSGO_Type_Equipment_Unlimited","Type_Hands_Unlimited","CSGO_Type_Knife_Unlimited",
    "Type_CustomPlayer","CSGO_Tool_Sticker_Unlimited"]))
INTERVAL=150
LIMIT=30
HOT=8
MIN_LIST_PRICE=resale.MIN_PRICE+.01
PAGE_GAP=3
BOOK_GAP=10
CACHE_AGE=25
URL="https://www.youpin898.com/market/"


def focus(catalog):
    with sqlite3.connect((ROOT/"行情.sqlite").as_uri()+"?mode=ro",uri=True) as source:
        names=source.execute("""SELECT name FROM quotes JOIN items ON items.id=quotes.item
                              WHERE batch=(SELECT max(batch) FROM batches)
                              AND uu>? AND stock>=? AND cf_count>=? AND cf>0""",
                             (resale.MIN_PRICE,resale.MIN_STOCK,resale.MIN_CF)).fetchall()
    source.close()
    return {n:catalog[n] for n, in names if n in catalog}


class Limited(Exception):
    pass


def parse(status,params,payload,category,page):
    if status==429:
        raise Limited
    if status in (401,403):
        raise server_uu.Stop
    if status!=200 or params.get("pageIndex")!=page or params.get("pageSize")!=20:
        raise ValueError("页号或状态不符")
    if category in ("热门","轮转"):
        if (params.get("listSortType")!=7 or params.get("sortType")!=2
                or params.get("minPrice")!=MIN_LIST_PRICE or params.get("keyWords")):
            raise ValueError("市场筛选条件变化")
    expected=[] if category in ("综合","预热","热门","轮转") else [TYPES[category]]
    if (params.get("filterMap") or {}).get("Type",[])!=expected:
        raise ValueError("分类不符")
    if payload.get("Code")!=0:
        raise server_uu.Stop
    data,total=payload.get("Data"),payload.get("TotalCount")
    if not isinstance(data,list) or type(total)!=int or total<0 or len(data)>20 or (not data and total>0):
        raise ValueError("无有效列表")
    if any(not isinstance(x,dict) or not {"id","commodityHashName","price","onSaleCount"}<=x.keys() for x in data):
        raise ValueError("缺少必要字段")
    pages=math.ceil(total/20)
    if page>1 and pages<page:
        raise ValueError("分类页数变化")
    return data,pages


def search_result(items,ref,at):
    for x in items:
        if str(x.get("id"))!=str(ref["template"]) or x.get("commodityHashName")!=ref["name"]:
            continue
        price,stock=m.minor(x.get("price")),x.get("onSaleCount")
        if price and type(stock) is int and stock>0:
            return dict(list_price=price,stock=stock,at=at,orders=[])


class Market:
    def __init__(self,ctx,db,catalog,watch):
        self.db,self.ctx,self.catalog,self.watch=db,ctx,catalog,watch
        self.all_items=catalog
        self.front=self.tail=None
        self.search=None
        self.books=OrderedDict()
        self.trend_disabled=False
        self.quotes=OrderedDict()
        self.front_ready=False
        self.nextpage=HOT+1
        db.execute("CREATE TABLE IF NOT EXISTS uu_actions(at REAL PRIMARY KEY,kind TEXT,until REAL)")
        last,bid,until=db.execute("""SELECT max(at),max(CASE WHEN kind='求购' THEN at END),max(until)
            FROM uu_actions WHERE at>? OR until>?""",(time.time()-60,time.time())).fetchone()
        self.until=until or 0
        self.failed429=0
        self.last=last or 0
        self.last_book=bid or 0
        self.next_round=db.execute("SELECT coalesce(max(started)+?,0) FROM rounds",(INTERVAL,)).fetchone()[0]
        self.gen=None
        self.rid=None
        for rid, in db.execute("select rid from rounds where status='运行中'").fetchall():
            m.finish(db,rid,time.time(),'中止')

    def tab(self):
        tab=self.ctx.new_page()
        tab.set_default_timeout(6500)
        return tab

    def throttle(self,cat,page,now,retry):
        self.failed429+=1
        self.until=max(self.until,now+60,now+m.pause(retry,self.failed429))
        if self.failed429>=2:
            self.until=max(self.until,now+300)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO uu_actions VALUES(?,'退避',?)",(now,self.until))

    def reserve(self,kind,deadline):
        """单进程内共用同一节奏。过了有效期的请求直接放弃，不排队补发。"""
        now=time.time()
        if now<self.until:
            return False
        if kind=="列表" and self.db.execute("""SELECT count(*) FROM uu_actions
                WHERE kind='列表' AND at>?""",(now-300,)).fetchone()[0]>=60:
            return False
        due=max(now,self.last+PAGE_GAP)
        if kind=="求购":
            due=max(due,self.last_book+BOOK_GAP)
        if due+2>=deadline:
            return False
        if due>now:
            time.sleep(due-now)
        at=time.time()
        if at+2>=deadline:
            return False
        with self.db:
            self.db.execute("DELETE FROM uu_actions WHERE at<? AND coalesce(until,0)<?",(at-86400,at))
            self.db.execute("INSERT INTO uu_actions VALUES(?,?,NULL)",(at,kind))
        self.last=at
        if kind=="求购":
            self.last_book=at
        return True

    @staticmethod
    def remember(cache,key,value):
        cache[key]=value
        cache.move_to_end(key)
        if len(cache)>128:
            cache.popitem(last=False)

    def book(self,p,tid,row,deadline):
        cached=self.books.get(tid)
        if cached and 0<=time.time()-cached["buy_at"]<=CACHE_AGE:
            row.update(cached)
            return
        if not self.reserve("求购",deadline):
            row["issue"]="求购限速或时间不足"
            return
        server_uu.buy_book(p,tid,row,False,deadline,direct=True)
        if row.get("guest"):
            raise server_uu.Stop("需要重新登录")
        if row.get("issue")=="求购限流":
            retry=max(1,math.ceil(p._uu_backoff-time.time()))
            self.throttle("求购",1,time.time(),str(retry))
        elif row.get("buy_at") and not row.get("issue") and not row.get("guest"):
            self.remember(self.books,tid,{k:row[k] for k in ("orders","buy_at","buy_ms","total") if k in row})

    def trend(self,p,tid,deadline):
        if self.trend_disabled or not tid.isdecimal() or not self.reserve("成交走势",deadline):
            return []
        url=f"https://www.youpin898.com/market/goods-list?listType=price&templateId={tid}&gameId=730"
        try:
            payload=server_uu.capture(p,"/api/youpin/price/trend/data",
                lambda:p.goto(url,wait_until="domcontentloaded",timeout=max(1,(deadline-time.time())*1000)),
                deadline,params=dict(templateId=tid,day="7",orderType="1"))
            if 0<=time.time()-payload["timestamp"]/1000<=CACHE_AGE:
                return payload["data"]["tradeDataList"] or []
        except server_uu.RateLimited as exc:
            self.throttle("成交走势",1,time.time(),str(exc.seconds))
        except server_uu.Stop:
            self.trend_disabled=True
            print("成交走势受限，停用该来源，价差仅网页",flush=True)
        except Exception as exc:
            print("成交走势未核实",tid,type(exc).__name__,flush=True)
        return []

    def lookup(self,ref,deadline):
        """在售详情超时时，通过市场搜索核实同款同规格，不采用搜索页的其他物品。"""
        from playwright.sync_api import Error
        key=str(ref["template"]),ref["name"]
        cached=self.quotes.get(key)
        if cached and 0<=time.time()-cached["at"]<=CACHE_AGE:
            return dict(cached,orders=[])
        if time.time()<self.until or time.time()+3>=deadline:
            return None
        try:
            if not self.search:
                if not self.reserve("搜索首页",deadline):
                    return None
                self.search=self.tab()
                self.search.goto(URL,wait_until="domcontentloaded")
            tab=self.search
            if not self.reserve("搜索",deadline):
                return None
            tab.get_by_placeholder("请输入物品名称").fill(ref["cn"])
            def match(r):
                u=urlsplit(r.url)
                return (r.request.method=="POST" and u.hostname=="pc-api.youpin898.com"
                        and u.path.endswith("/querySaleTemplate")
                        and (r.request.post_data_json or {}).get("keyWords")==ref["cn"])
            with tab.expect_response(match,timeout=5000) as pending:
                tab.get_by_text("搜 索",exact=True).first.click()
            r=pending.value
            if r.status==429:
                self.throttle("搜索",1,time.time(),r.headers.get("retry-after"))
                return None
            data=r.json() if r.status==200 else {}
            server_uu.validate(r.status,data)
            result=search_result(data.get("Data") or [],ref,time.time())
            if result:
                self.remember(self.quotes,key,dict(result))
            print("在售搜索",ref["template"],"命中" if result else "无同款",data.get("TotalCount"),flush=True)
            return result
        except (ValueError,TypeError,Error) as exc:
            print("在售搜索暂缺",ref["template"],type(exc).__name__,flush=True)
            return None

    def fetch(self,tab,cat,page):
        from playwright.sync_api import Error
        if not self.reserve("列表",self.next_round):
            raise Limited
        start=time.time()
        self.requests+=1
        def wanted(resp):
            url=urlsplit(resp.url)
            return (url.hostname=="pc-api.youpin898.com" and url.path.endswith("/querySaleTemplate")
                    and resp.request.method=="POST")
        try:
            with tab.expect_response(wanted,timeout=9000) as pending:
                if cat=="预热" and not page:
                    tab.goto(URL,wait_until="domcontentloaded",timeout=12000)
                elif cat=="预热":
                    tab.get_by_text("排序",exact=True).first.click()
                    tab.get_by_text("在售数量 ↓",exact=True).first.click()
                elif cat=="热门" and page==1 and not self.front_ready:
                    floor=tab.get_by_placeholder("最低价")
                    floor.fill(str(MIN_LIST_PRICE))
                    floor.hover()
                    tab.get_by_text("确 认",exact=True).first.click()
                else:
                    tab.locator(f'.ant-pagination li[title="{page}"]').first.click()
            r=pending.value
            if r.status==429:
                raise Limited(r.headers.get("retry-after"))
            payload=r.json() if r.status==200 else {}
            observed=time.time()
            data,pages=parse(r.status,r.request.post_data_json,payload,cat,page or 1)
            if cat=="预热":
                m.failure(self.db,self.rid,cat,page,start,observed,"ok")
            else:
                m.save_page(self.db,self.catalog,self.rid,cat,page,start,observed,data)
                if cat=="热门":
                    self.front_ready=True
                elif page>=pages or (data and all(type(x["onSaleCount"]) is int and
                        x["onSaleCount"]<resale.MIN_STOCK for x in data)):
                    self.tail.close()
                    self.tail=None
            self.failed429=0
            self.errors=0
            return True
        except Limited as exc:
            m.failure(self.db,self.rid,cat,page,start,time.time(),"429")
            self.throttle(cat,page,time.time(),exc.args[0] if exc.args else None)
            raise
        except server_uu.Stop:
            m.failure(self.db,self.rid,cat,page,start,time.time(),"访问被拒")
            raise
        except (ValueError,KeyError,Error,TypeError) as e:
            m.failure(self.db,self.rid,cat,page,start,time.time(),type(e).__name__)
            self.errors+=1
            self.partial=True
            if self.errors>=3:
                self.until=time.time()+300
                raise Limited
            return False

    def plans(self):
        # 热门页每轮从头核实，轮转页单独保留进度。每个浏览器操作都经过 reserve。
        if not self.front:
            self.front=self.tab()
            self.front_ready=False
        if not self.front_ready:
            for stage in (0,1):
                if not (yield self.front,"预热",stage):
                    self.front.close()
                    self.front=None
                    return
        for page in range(1,HOT+1):
            if not (yield self.front,"热门",page):
                self.front.close()
                self.front=None
                return
        if self.tail is None:
            self.tail,self.front=self.front,None
            self.nextpage=HOT+1
        while self.tail is not None and self.requests<LIMIT:
            if not (yield self.tail,"轮转",self.nextpage):
                self.tail.close()
                self.tail=None
                return

    def end(self,aborted=False):
        if self.rid is None:
            return
        seen={r[0] for r in self.db.execute("SELECT name FROM quotes JOIN items USING(k) WHERE rid=?",(self.rid,))}
        status='中止' if aborted else ('部分' if self.partial else '完成')
        m.finish(self.db,self.rid,time.time(),status,len(self.watch-seen))
        print("列表",self.rid,status,"页数",self.requests,"有效",len(seen),"重点未命中",len(self.watch-seen),flush=True)
        self.rid=self.gen=None
        if aborted:
            for p in [self.front,self.tail]:
                if p and not p.is_closed():
                    p.close()
            self.front=self.tail=None

    def step(self):
        now=time.time()
        if self.rid is not None and (now>=self.next_round-8 or self.requests>=LIMIT):
            self.partial |= now>=self.next_round-8
            self.end()
        if now<max(self.until,self.last+PAGE_GAP):
            return
        if self.db.execute("SELECT count(*) FROM uu_actions WHERE kind='列表' AND at>?",
                           (now-300,)).fetchone()[0]>=60:
            return
        if self.gen is None:
            if now<self.next_round:
                return
            self.catalog=focus(self.all_items)
            self.watch=set(trial.WATCH.values()) & self.catalog.keys()
            self.rid=m.begin(self.db,now)
            with self.db:
                self.db.execute("INSERT INTO scope VALUES(?,?,?)",(self.rid,len(self.catalog),len(self.watch)))
            self.next_round=now+INTERVAL
            self.requests=self.errors=0
            self.partial=False
            self.gen=self.plans()
            self.result=None
        try:
            task=self.gen.send(self.result)
            self.result=self.fetch(*task)
            # 在本页完成时推进。轮次达到预算上限后不会再恢复生成器。
            if self.result and task[0] is self.tail:
                self.nextpage=task[2]+1
        except StopIteration:
            self.end()
        except Limited:
            self.end(True)
        except server_uu.Stop:
            self.end(True)
            self.until=float("inf")
            print("列表接口拒绝访问，停止列表通道，等待人工检查",flush=True)


def main():
    import fcntl
    from playwright.sync_api import sync_playwright
    os.umask(0o077)
    lock=(trial.ROOT/"uu.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    shadow=sqlite3.connect(ROOT/"live.sqlite",timeout=15)
    trial.init(shadow)
    instant.init(shadow)
    db=sqlite3.connect(ROOT/"悠悠列表.sqlite",timeout=15)
    m.init(db)
    catalog=json.loads((ROOT/"品种.json").read_bytes())
    enabled=time.time()
    with sync_playwright() as pw:
        ctx=pw.chromium.launch_persistent_context(str(server_uu.PROFILE),headless=False,chromium_sandbox=True,
            locale="zh-CN",timezone_id="Asia/Shanghai",viewport={"width":1280,"height":880})
        try:
            p=ctx.pages[0] if ctx.pages else ctx.new_page()
            p.set_default_timeout(14000)
            market=Market(ctx,db,catalog,set(trial.WATCH.values()))
            verify_after=0
            while True:
                now=time.time()
                if now<market.until:
                    time.sleep(1)
                    continue
                if now>=verify_after:
                    slot=int(now//360)*6
                    try:
                        # 等海外报价实际入库。固定、定向、新单共用同一搜索和求购缓存。
                        if now-slot*60<50:
                            server_uu.book_round(p,shadow,None,slot,market.lookup,catalog,market.book,db)
                        if time.time()>=market.until:
                            instant.verify_feed(p,shadow,time.time()+30,enabled,db,market.lookup,market.book)
                            instant.check_activity(shadow,time.time(),
                                lambda tid:market.trend(p,tid,time.time()+10))
                    except server_uu.Stop:
                        raise
                    except Exception as exc:
                        print("跨市复查暂缓",type(exc).__name__,flush=True)
                    verify_after=time.time()+1
                try:
                    market.step()
                except Exception as exc:
                    print("列表任务单独暂停",type(exc).__name__,flush=True)
                    market.end(True)
                    market.until=time.time()+300
                time.sleep(.25)
        finally:
            ctx.close()


if __name__=="__main__":
    try:
        main()
    except server_uu.Stop:
        print("访问受限，暂停请求",flush=True)
        raise SystemExit(42)

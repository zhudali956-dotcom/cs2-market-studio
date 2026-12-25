"""个人行情网页。仅读取服务器三个行情库，不访问交易凭据或私聊绑定信息。"""
from contextlib import closing
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import json
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit
import radar
import resale
import horizon
import multi_market as mm
import shield
import whale_radar as wr
import stealth_radar as sr
import overview_board as ob
import tradeup_engine as te
import tradeup_sniper as ts_live
import tradeup_custom as tc

ROOT=Path(__file__).resolve().parent
PORT=18730


def ro(path):
    db=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2)
    db.row_factory=sqlite3.Row
    return closing(db)


def private(host):
    return host in (f"127.0.0.1:{PORT}",f"localhost:{PORT}")


def frontend_file(root,name):
    p=root/"frontend"/name
    return p if p.is_file() else root/name


def html_version(root):
    p=frontend_file(root,"market.html")
    try:
        return str(p.stat().st_mtime_ns)
    except OSError:
        return "0"


def html_bytes(root):
    raw=frontend_file(root,"market.html").read_bytes()
    return raw.replace(b"__HTML_VER__",html_version(root).encode("ascii"))


def trend(root,tid):
    with ro(root/"行情.sqlite") as db:
        points=db.execute("""SELECT collected,rate,cf,uu FROM quotes JOIN batches USING(batch)
              WHERE template=? AND uu>0 AND cf>0 AND rate>0 ORDER BY batch DESC LIMIT 48""",(tid,)).fetchall()
        return [[t,resale.cost(c,r),round(u*100)] for t,r,c,u in reversed(points)]


def prices(root):
    with ro(root/"行情.sqlite") as main:
        batch,at,rate=main.execute("SELECT batch,collected,rate FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
        rows=main.execute("""SELECT name,cn,template,cf,cf_time,uu,uu_time,stock,cf_count
            FROM quotes JOIN items ON id=item WHERE batch=? ORDER BY stock DESC""",(batch,))
        return dict(at=at,items=[[n,cn,tid,resale.cost(p,rate) if p and rate else None,ct,
            round(ask*100) if ask else None,ut,stock,count,p] for n,cn,tid,p,ct,ask,ut,stock,count in rows])


def updates(uu,live,now):
    # 同款同模板才叠加更新；新单流中单个标价不能代替最低在售页。
    latest={}
    for tid,name,ts,p,q in uu.execute("""SELECT i.template,i.name,q.observed,q.price,q.stock
        FROM quotes q JOIN items i USING(k) WHERE q.rid>=(SELECT max(rid)-16 FROM rounds)
        AND q.observed BETWEEN ? AND ? ORDER BY q.observed""",(now-1200,now)):
        latest[str(tid),name]=[str(tid),name,ts,p,q,None,None]
    for tid,ts,raw in live.execute("""SELECT item,at,data FROM samples
         WHERE source IN ('cf','focus') AND status='ok' AND at BETWEEN ? AND ? ORDER BY at""",(now-1200,now)):
        rows=json.loads(raw).get('rows')
        if rows:
            name=rows[0][1]
            row=latest.setdefault((str(tid),name),[str(tid),name,None,None,None,None,None])
            row[5:]=[ts,rows[0][2]]
    return list(latest.values())


def scanned(uu,now):
    """按实际采样时间跨轮去重，不把页面访问、搜索结果或预热当成覆盖量。"""
    return uu.execute("""SELECT count(DISTINCT q.k) FROM quotes q
        WHERE q.rid IN (SELECT rid FROM rounds WHERE started>=?)
          AND q.observed>? AND q.observed<=?""",(now-600,now-300,now)).fetchone()[0]


def multi_snapshot(root,now):
    path=root/mm.DB_NAME
    if not path.is_file():
        return None
    try:
        with ro(path) as db:
            meta=dict(db.execute("SELECT k,v FROM meta").fetchall())
            sources=[dict(r) for r in db.execute("""SELECT source,label,side,currency,sell_fee_bps,cashout_bps,
                interval_sec,updated_at,ok_at,item_count,latency_ms,status,note FROM sources
                ORDER BY CASE side WHEN 'buy' THEN 0 WHEN 'sell' THEN 1 ELSE 2 END, source""")]
            arb=[]
            for sell_src,cap in (("uu",100),("buff",100),("c5",50)):
                arb.extend(dict(r) for r in db.execute("""SELECT id,name,cn,category,template,buff_id,buy_source,sell_source,
                    buy_native,buy_cents,buy_ts,buy_vol,buy_direct,buy_url,sell_ask,sell_bid,sell_ts,sell_vol,
                    sell_direct,sell_url,gross_cents,gross_pct,deposit_cents,sell_fee_cents,net_ask_cents,
                    net_ask_pct,net_bid_cents,net_bid_pct,skew_sec,strict30,updated_at
                    FROM arbitrage WHERE sell_source=?
                    ORDER BY strict30 DESC,
                    CASE WHEN skew_sec<=600 THEN 1 ELSE 0 END DESC,
                    CASE WHEN net_bid_cents IS NOT NULL AND net_bid_cents>300 THEN 1 ELSE 0 END DESC,
                    net_ask_pct DESC LIMIT ?""",(sell_src,cap)))
            arb.sort(key=lambda r:(r["strict30"],1 if r["skew_sec"]<=600 else 0,
                                   1 if (r["net_bid_cents"] is not None and r["net_bid_cents"]>300) else 0,
                                   r["net_ask_pct"]),reverse=True)
            risk_ctx=wr.load_dump_risk_context(root,int(now))
            high_risk_cnt=0
            for r in arb:
                dr=wr.item_dump_risk(risk_ctx,r["name"],r.get("sell_ask"),r.get("sell_vol"))
                r["dumpRisk"]=dr
                if dr and dr["level"]=="high":
                    high_risk_cnt+=1
            anoms=[dict(r) for r in db.execute("""SELECT id,name,cn,source,side,prev_cents,curr_cents,pct,
                prev_vol,curr_vol,detected_at,url FROM anomalies ORDER BY detected_at DESC LIMIT 60""")]
            perf=None
            if meta.get("perf"):
                try:
                    perf=json.loads(meta["perf"])
                except ValueError:
                    perf=None
            return dict(
                rate=float(meta["rate"]) if meta.get("rate") else None,
                arbAt=int(meta["arb_at"]) if meta.get("arb_at") else None,
                arbTotal=int(meta["arb_total"]) if meta.get("arb_total") else len(arb),
                perf=perf,
                sources=sources,
                arbitrage=arb,
                anomalies=anoms,
                strict30Count=sum(1 for r in arb if r["strict30"]),
                askPassCount=sum(1 for r in arb if r["net_ask_cents"]>300 and r["net_ask_pct"]>0.05),
                bidPassCount=sum(1 for r in arb if r["net_bid_cents"] is not None and r["net_bid_cents"]>300 and (r["net_bid_pct"] or 0)>0.05),
                highRiskCount=high_risk_cnt,
            )
    except (sqlite3.Error,OSError,ValueError):
        return None


def multi_prices(root):
    path=root/mm.DB_NAME
    if not path.is_file():
        return dict(at=None,items=[])
    with ro(path) as db:
        arb_at=db.execute("SELECT v FROM meta WHERE k='arb_at'").fetchone()
        at=int(arb_at[0]) if arb_at and arb_at[0] else int(time.time())
        meta={r["name"]:r for r in db.execute("SELECT name,cn,template,buff_id FROM item_meta")}
        buys={}
        sells={}
        buy_cnt={}
        sell_cnt={}
        for r in db.execute("""SELECT name,source,ask_cents,ask_native,bid_cents,volume,observed
            FROM quotes WHERE ask_cents IS NOT NULL AND ask_cents>0"""):
            nm,src=r["name"],r["source"]
            if src in mm.BUY_SOURCES:
                buy_cnt[nm]=buy_cnt.get(nm,0)+1
                prev=buys.get(nm)
                if prev is None or r["ask_cents"]<prev["ask_cents"]:
                    buys[nm]=r
            elif src in mm.SELL_SOURCES:
                sell_cnt[nm]=sell_cnt.get(nm,0)+1
                prev=sells.get(nm)
                if prev is None or r["ask_cents"]>prev["ask_cents"]:
                    sells[nm]=r
        items=[]
        for nm,info in meta.items():
            b=buys.get(nm)
            s=sells.get(nm)
            if not b and not s:
                continue
            net_pct=None
            if b and s:
                net_c,_,_=mm.calc_net(b["ask_cents"],s["ask_cents"],b["source"],s["source"])
                net_pct=round(net_c/b["ask_cents"],5)
            items.append([
                nm,info["cn"],info["template"],info["buff_id"],
                b["source"] if b else None,b["ask_cents"] if b else None,b["ask_native"] if b else None,b["observed"] if b else None,
                s["source"] if s else None,s["ask_cents"] if s else None,s["bid_cents"] if s else None,s["volume"] if s else None,s["observed"] if s else None,
                net_pct,buy_cnt.get(nm,0),sell_cnt.get(nm,0),
            ])
        items.sort(key=lambda x: (x[11] or 0, x[13] if x[13] is not None else -9), reverse=True)
        return dict(at=at,items=items)


def multi_item(root,name,now):
    path=root/mm.DB_NAME
    if not name or len(name)>220 or not path.is_file():
        return None
    with ro(path) as db:
        info=db.execute("SELECT name,cn,category,template,buff_id,icon FROM item_meta WHERE name=?",(name,)).fetchone()
        if not info:
            return None
        meta_row=db.execute("SELECT v FROM meta WHERE k='rate'").fetchone()
        rate=float(meta_row[0]) if meta_row and meta_row[0] else None
        qrows=db.execute("""SELECT q.source,s.label,s.side,q.currency,q.ask_cents,q.ask_native,
            q.bid_cents,q.bid_native,q.volume,q.observed,q.direct,q.url,q.extra,s.sell_fee_bps,s.cashout_bps
            FROM quotes q LEFT JOIN sources s USING(source)
            WHERE q.name=? ORDER BY CASE s.side WHEN 'buy' THEN 0 WHEN 'sell' THEN 1 ELSE 2 END, q.ask_cents ASC""",(name,)).fetchall()
        quotes=[]
        buys=[]
        sells=[]
        for r in qrows:
            d=dict(r)
            if d["extra"]:
                try:
                    d["extra"]=json.loads(d["extra"])
                except ValueError:
                    d["extra"]=None
            quotes.append(d)
            if d["side"]=="buy" and d["ask_cents"]:
                buys.append(d)
            elif d["side"]=="sell" and d["ask_cents"]:
                sells.append(d)
        pairs=[]
        for b in buys:
            for s in sells:
                net_ask,dep,sfee=mm.calc_net(b["ask_cents"],s["ask_cents"],b["source"],s["source"])
                net_bid=None
                if s["bid_cents"]:
                    net_bid,_,_=mm.calc_net(b["ask_cents"],s["bid_cents"],b["source"],s["source"])
                skew=abs(b["observed"]-s["observed"])
                pairs.append(dict(
                    buy_source=b["source"],buy_label=b["label"],buy_cents=b["ask_cents"],buy_native=b["ask_native"],
                    buy_ts=b["observed"],buy_vol=b["volume"],buy_direct=b["direct"],buy_url=b["url"],
                    sell_source=s["source"],sell_label=s["label"],sell_ask=s["ask_cents"],sell_bid=s["bid_cents"],
                    sell_ts=s["observed"],sell_vol=s["volume"],sell_direct=s["direct"],sell_url=s["url"],
                    deposit_cents=dep,sell_fee_cents=sfee,
                    gross_cents=s["ask_cents"]-b["ask_cents"],
                    gross_pct=round((s["ask_cents"]-b["ask_cents"])/b["ask_cents"],5),
                    net_ask_cents=net_ask,net_ask_pct=round(net_ask/b["ask_cents"],5),
                    net_bid_cents=net_bid,net_bid_pct=round(net_bid/b["ask_cents"],5) if net_bid is not None else None,
                    skew_sec=skew,
                    strict30=int(skew<=mm.STRICT_SKEW_SEC and b["direct"]==1 and s["direct"]==1 and 0<=now-b["observed"]<=mm.STRICT_FRESH_SEC and 0<=now-s["observed"]<=mm.STRICT_FRESH_SEC),
                    outlook=horizon.outlook(name,b["ask_cents"],s["bid_cents"],s["ask_cents"]),
                ))
        pairs.sort(key=lambda x: x["net_ask_pct"], reverse=True)
        hist={}
        for src,ts,ac,bc,vol in db.execute("""SELECT source,ts,ask_cents,bid_cents,volume FROM history
            WHERE name=? AND ts>=? ORDER BY ts ASC""",(name,now-72*3600)):
            hist.setdefault(src,[]).append([ts,ac,bc,vol])
        hourly=[]
        if info["template"] and (root/"行情.sqlite").is_file():
            try:
                hourly=trend(root,int(info["template"]))
            except (sqlite3.Error,ValueError):
                hourly=[]
        w_info=wr.item_detail(root,name,int(now))
        whale_holders=None
        if w_info and (w_info.get("holders") or w_info.get("cfSellers")):
            s=w_info.get("summary") or {}
            cs=w_info.get("cfSummary") or {}
            whale_holders=dict(
                count=len(w_info.get("holders") or []),
                totalQty=s.get("total_qty") or sum(h["qty"] for h in (w_info.get("holders") or [])),
                tradableQty=s.get("tradable_qty") if s.get("tradable_qty") is not None else sum(h.get("tradable_qty",h["qty"]) for h in (w_info.get("holders") or [])),
                net7d=s.get("net_qty_7d",0),
                buyers7d=s.get("buyers_7d",0),
                stage=s.get("stage") or cs.get("stage") or "大商活跃",
                topHolders=(w_info.get("holders") or [])[:12],
                cfSellers=(w_info.get("cfSellers") or [])[:12],
            )
        ref_sell=max(sells,key=lambda x:x["ask_cents"]) if sells else None
        risk_ctx=wr.load_dump_risk_context(root,int(now))
        dump_risk=wr.item_dump_risk(risk_ctx,name,ref_sell["ask_cents"] if ref_sell else None,ref_sell["volume"] if ref_sell else None)
        return dict(meta=dict(info),rate=rate,now=int(now),quotes=quotes,pairs=pairs,history=hist,hourly=hourly,whaleHolders=whale_holders,dumpRisk=dump_risk)


def snapshot(root,now):
    path=root/"live.sqlite"
    end=None
    if not path.is_file():
        path=root/"trial24/shadow.sqlite"
        end=json.loads((root/"trial24/window.json").read_bytes())['start']+86400
    with ro(root/"行情.sqlite") as main,ro(root/"悠悠列表.sqlite") as uu,ro(path) as live:
        pool=[]
        for r in radar.pool(main,uu,now):
            buy=resale.cost(r['usd'],r['rate'])
            ask=round(r["uu"]*100)
            pool.append(dict(r,buy=buy,ask=ask,source=r["source"].replace("复核","候选"),
                             outlook=horizon.outlook(r['name'],buy,None,ask)))
        reviews=[dict(json.loads(data),checked=at,reason=reason,sent=sent)
                 for data,at,reason,sent in live.execute("""SELECT r.data,r.checked,i.reason,i.sent
                   FROM reviews r JOIN instant i USING(id) WHERE json_extract(r.data,'$.model')='stable500'
                   ORDER BY r.checked DESC LIMIT 300""")]
        messages=[dict(r) for r in live.execute("""SELECT reason,message,sent,checked,finished FROM instant
            WHERE message IS NOT NULL AND reason IN ('求购达标','挂单速报','UU异动')
            ORDER BY checked DESC LIMIT 120""")]
        current=uu.execute("""SELECT rid,ended,status,(SELECT count(*) FROM quotes q WHERE q.rid=r.rid) AS scanned,
                              (SELECT pool FROM scope s WHERE s.rid=r.rid) AS total
                              FROM rounds r WHERE ended IS NOT NULL ORDER BY rid DESC LIMIT 1""").fetchone()
        def one(sql,args=()):
            return live.execute(sql,args).fetchone()[0]
        m_snap=multi_snapshot(root,now)
        w_snap=wr.web_snapshot(root,int(now))
        st_snap=sr.scan_stealth(root,int(now))
        tul_snap=ts_live.read_snapshot(root)
        return dict(now=now,end=end,expired=end is not None and now>=end,feed=one("SELECT max(at) FROM scans"),
                    updates=updates(uu,live,now),scanned5m=scanned(uu,now),
                    rate=main.execute("SELECT rate FROM batches ORDER BY batch DESC LIMIT 1").fetchone()[0],
                    uuList=uu.execute("SELECT max(observed) FROM quotes").fetchone()[0],
                    uuDetail=one("SELECT max(at) FROM samples WHERE source='uu' AND status='ok'"),
                    uuDetailIssue=one("""SELECT (SELECT json_extract(data,'$.issue') FROM samples
                        WHERE source='uu' ORDER BY at DESC LIMIT 1)"""),
                    uuBook=max([r.get("bt") for r in reviews if r.get("bt")]+[
                        one("""SELECT max(json_extract(data,'$.buy_at')) FROM samples
                            WHERE source IN ('book','uu') AND status='ok'
                            AND coalesce(json_extract(data,'$.issue'),'')=''""") or 0]) or None,
                    lastReview=one("SELECT max(checked) FROM reviews"),
                    calls=one("SELECT count(*) FROM calls WHERE at>?",(now-3600,)),
                    lastBatch=main.execute("SELECT max(collected) FROM batches").fetchone()[0],
                    market=dict(current) if current else None,pool=pool,reviews=reviews,messages=messages,
                    receipt=one("SELECT count(*) FROM instant WHERE sent='已回执' AND reason IN ('求购达标','挂单速报','UU异动')"),
                    focus=one("SELECT count(*) FROM samples WHERE source='focus' AND status='ok'"),
                    passed=one("SELECT count(*) FROM instant WHERE reason='求购达标'"),
                    multi=m_snap,shield=shield.snapshot(root,now),
                    whales=w_snap,
                    stealth=st_snap,
                    tradeup=te.compute_tradeups(root,int(now),buy_mode="domestic"),
                    tradeupLive=tul_snap,
                    htmlVer=html_version(root),
                    overview=ob.snapshot(root,int(now),multi=m_snap,whales=w_snap,stealth=st_snap,tradeup_live=tul_snap))


VIEWS=("overview","arb","tradeup","reviews","anomalies","shield","whales","messages","prices")


def view_snapshot(snap,view):
    """按页签裁剪只读快照，首屏体积缩小 ~90%，并保持 /api 无参调用 100% 向后兼容。"""
    if not view or view not in VIEWS:
        return snap
    sh=snap.get("shield")
    sh_accs=(sh or {}).get("accounts") or []
    sh_prot=None
    if sh_accs and any(a.get("protectedCount") is not None for a in sh_accs):
        sh_prot=sum(a.get("protectedCount") or 0 for a in sh_accs)
    wh=snap.get("whales")
    base={k:snap[k] for k in ("now","htmlVer","end","expired","feed","scanned5m","rate","uuList",
                               "uuDetail","uuDetailIssue","uuBook","lastReview","calls",
                               "lastBatch","market","receipt","focus","passed") if k in snap}
    base["view"]=view
    base["poolCount"]=len(snap.get("pool") or [])
    base["shieldProtected"]=sh_prot
    base["shieldReady"]=bool(sh)
    base["whaleSummary"]=(wh or {}).get("summary")
    st=snap.get("stealth")
    base["stealthSummary"]=(st or {}).get("summary")
    tu=snap.get("tradeup")
    tul=snap.get("tradeupLive")
    base["tradeupSummary"]=(tul or {}).get("summary") or (tu or {}).get("summary")
    m=snap.get("multi")
    if m:
        m_head={k:m[k] for k in ("rate","arbAt","arbTotal","perf","sources",
                                 "strict30Count","askPassCount","bidPassCount") if k in m}
    else:
        m_head=None
    if view=="overview":
        base["multi"]=m_head
        base["overview"]=snap.get("overview")
    elif view=="arb":
        if m_head is not None:
            m_head["arbitrage"]=(m.get("arbitrage") or [])[:120]
            m_head["anomalies"]=(m.get("anomalies") or [])[:60]
        base["multi"]=m_head
    elif view=="reviews":
        base["multi"]=m_head
        base["reviews"]=(snap.get("reviews") or [])[:120]
    elif view=="anomalies":
        if m_head is not None:
            m_head["anomalies"]=m.get("anomalies") or []
        base["multi"]=m_head
        base["pool"]=(snap.get("pool") or [])[:120]
    elif view=="shield":
        base["multi"]=m_head
        base["shield"]=sh
    elif view=="whales":
        base["multi"]=m_head
        base["whales"]=wh
        base["stealth"]=st
    elif view=="tradeup":
        base["multi"]=m_head
        base["tradeup"]=tu
        base["tradeupLive"]=tul
    elif view=="messages":
        base["multi"]=m_head
        base["messages"]=(snap.get("messages") or [])[:80]
    elif view=="prices":
        base["multi"]=m_head
    return base


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        if not private(self.headers.get("Host")):
            return self.send_error(403)
        parts=urlsplit(self.path)
        route=parts.path
        html=route=="/"
        try:
            if html:
                payload=html_bytes(ROOT)
            elif route=="/api":
                view=parse_qs(parts.query).get("view",[""])[0]
                snap=snapshot(ROOT,time.time())
                payload=json.dumps(view_snapshot(snap,view),ensure_ascii=False,allow_nan=False).encode()
            elif route=="/prices":
                payload=json.dumps(prices(ROOT),ensure_ascii=False,allow_nan=False).encode()
            elif route=="/multi/prices":
                payload=json.dumps(multi_prices(ROOT),ensure_ascii=False,allow_nan=False).encode()
            elif route=="/multi/item":
                nm=parse_qs(parts.query).get("name",[""])[0]
                detail=multi_item(ROOT,nm,time.time())
                if detail is None:
                    return self.send_error(404)
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif route=="/whale/item":
                nm=parse_qs(parts.query).get("name",[""])[0]
                detail=wr.item_detail(ROOT,nm,int(time.time()))
                if detail is None:
                    return self.send_error(404)
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif route=="/whale/search":
                kw=parse_qs(parts.query).get("q",[""])[0]
                payload=json.dumps(wr.search_radar(ROOT,kw,limit=60),ensure_ascii=False,allow_nan=False).encode()
            elif route=="/whale/account":
                sid=parse_qs(parts.query).get("id",[""])[0]
                detail=wr.account_detail(ROOT,sid,int(time.time()))
                if detail is None:
                    return self.send_error(404)
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif route=="/stealth/item":
                nm=parse_qs(parts.query).get("name",[""])[0]
                detail=sr.item_detail(ROOT,nm,int(time.time()))
                if detail is None:
                    return self.send_error(404)
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif route=="/stealth/search":
                kw=parse_qs(parts.query).get("q",[""])[0]
                payload=json.dumps(sr.search_items(ROOT,kw,int(time.time()),limit=40),ensure_ascii=False,allow_nan=False).encode()
            elif route=="/tradeup/list":
                q=parse_qs(parts.query)
                bm=q.get("buy_mode",["domestic"])[0]
                detail=te.compute_tradeups(ROOT,int(time.time()),buy_mode=bm)
                if detail is None:
                    return self.send_error(404)
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif route=="/tradeup/sim":
                q=parse_qs(parts.query)
                fid=q.get("id",[""])[0]
                bm=q.get("buy_mode",["domestic"])[0]
                norm_s=q.get("norm",[""])[0]
                norm_v=float(norm_s) if norm_s!="" else None
                detail=te.simulate_by_id(ROOT,fid,int(time.time()),buy_mode=bm,avg_norm=norm_v)
                if detail is None:
                    return self.send_error(404)
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif route=="/tradeup/search":
                q=parse_qs(parts.query)
                kw=q.get("q",[""])[0]
                detail=tc.search_tradeable_skins(ROOT,kw,limit=25,now=int(time.time()))
                payload=json.dumps(detail,ensure_ascii=False,allow_nan=False).encode()
            elif match:=re.fullmatch(r"/trend/([0-9]{1,12})",route):
                payload=json.dumps(trend(ROOT,int(match[1]))).encode()
            else:
                return self.send_error(404)
        except (sqlite3.Error,OSError,ValueError):
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Type",("text/html" if html else "application/json")+"; charset=utf-8")
        self.send_header("Content-Security-Policy","default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Length",str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if not private(self.headers.get("Host")):
            return self.send_error(403)
        size=self.headers.get("Content-Length","")
        if not re.fullmatch(r"[0-9]{1,5}",size) or int(size)>32768:
            return self.send_error(400)
        raw_body=self.rfile.read(int(size)).decode("utf-8","replace")
        if self.path in ("/tradeup/parse_links","/tradeup/custom_sim"):
            try:
                j=json.loads(raw_body or "{}")
                if self.path=="/tradeup/parse_links":
                    out=tc.parse_tradeup_links(ROOT,str(j.get("text") or ""),now=int(time.time()))
                else:
                    out=tc.simulate_custom_contract(ROOT,j.get("items") or [],now=int(time.time()))
                status=200
            except Exception as exc:
                status=400
                out={"ok":False,"error":str(exc)}
            body=json.dumps(out,ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type","application/json; charset=utf-8")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        form=parse_qs(raw_body)
        status=200
        try:
            if self.path=="/shield/add":
                sid=shield.add_target(ROOT,form.get("target",[""])[0],form.get("label",[""])[0],int(time.time()),vanity=shield.resolve_vanity)
                threading.Thread(target=shield.fetch_one,args=(ROOT,sid),daemon=True).start()
                out={"ok":True,"id":sid}
            elif self.path=="/shield/remove":
                shield.remove_target(ROOT,form.get("id",[""])[0])
                out={"ok":True}
            elif self.path=="/shield/refresh":
                sid=shield.resolve(form.get("id",[""])[0])
                threading.Thread(target=shield.fetch_one,args=(ROOT,sid),daemon=True).start()
                out={"ok":True,"id":sid}
            elif self.path=="/whale/bulk_add":
                valid,invalid=wr.parse_bulk_targets(form.get("targets",[""])[0])
                tier=form.get("tier",["A"])[0]
                added=[]
                with closing(wr.connect(ROOT)) as wdb:
                    for sid in valid[:100]:
                        wr.enroll_whale(wdb,sid,tier=tier,pinned=1,auto_added=0,now=int(time.time()))
                        added.append(sid)
                out={"ok":True,"added":len(added),"invalid":invalid[:10]}
            elif self.path=="/whale/promote":
                sid=form.get("id",[""])[0]
                tier=form.get("tier",["A"])[0]
                label=form.get("label",[""])[0]
                with closing(wr.connect(ROOT)) as wdb:
                    sid=wr.enroll_whale(wdb,sid,label=label,tier=tier,pinned=1,auto_added=0,now=int(time.time()))
                out={"ok":True,"id":sid,"tier":tier}
            elif self.path=="/whale/ignore":
                sid=form.get("id",[""])[0]
                with closing(wr.connect(ROOT)) as wdb:
                    wr.remove_or_ignore(wdb,sid)
                out={"ok":True}
            else:
                return self.send_error(404)
        except Exception as exc:
            status=400
            out={"ok":False,"error":str(exc)}
        body=json.dumps(out,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__=="__main__":
    ThreadingHTTPServer(("127.0.0.1",PORT),Page).serve_forever()


"""Steam 库存只读快照。本人库存由已登录浏览器提交，公开账号只读普通库存。"""
from collections import Counter,defaultdict
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import parse_qs,urlsplit

ROOT=Path(__file__).resolve().parent
BASE=76561197960265728
HOST="https://steamcommunity.com"
DB="shield.sqlite"
MAX_TARGETS=20
STEAM_PACE_SEC=float(os.environ.get("STEAM_PACE_SEC") or 28)
GATE_FILE=".steam_public_gate.json"
GATE_LOCK=".steam_public_gate.lock"
PROXY_ENV_FILE="steam_proxy.env"
STEAM_HEADERS={
    "User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept":"application/json, text/plain, */*",
    "Accept-Language":"zh-CN,zh;q=0.9,en;q=0.8",
    "Referer":"https://steamcommunity.com/",
}
DEFAULT_PROXY=os.environ.get("STEAM_PROXY") or os.environ.get("WHALE_PROXY") or os.environ.get("SHIELD_PROXY") or os.environ.get("OPENSKIN_PROXY") or "http://127.0.0.1:7890"


def steam_proxy(root=None):
    """读取单出口 Steam 代理：优先 steam_proxy.env，其次环境变量 STEAM_PROXY/WHALE_PROXY/SHIELD_PROXY。"""
    base=Path(root) if root else ROOT
    env_p=base/PROXY_ENV_FILE
    if env_p.is_file():
        try:
            for line in env_p.read_text(encoding="utf-8",errors="ignore").splitlines():
                s=line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k,v=s.split("=",1)
                if k.strip() in ("STEAM_PROXY","WHALE_PROXY","SHIELD_PROXY"):
                    val=v.strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            pass
    return (os.environ.get("STEAM_PROXY") or os.environ.get("WHALE_PROXY")
            or os.environ.get("SHIELD_PROXY") or os.environ.get("OPENSKIN_PROXY") or DEFAULT_PROXY)


def proxy_label(proxy_url):
    if not proxy_url:
        return "直连"
    u=urlsplit(proxy_url)
    host=u.hostname or ""
    port=f":{u.port}" if u.port else ""
    if not host:
        return "自定义代理"
    if host in ("127.0.0.1","localhost"):
        return f"本机代理 {host}{port}"
    return f"独立出口 {host}{port}"


def _with_gate_lock(root,fn):
    base=Path(root) if root else ROOT
    base.mkdir(parents=True,exist_ok=True)
    lock_p=base/GATE_LOCK
    gate_p=base/GATE_FILE
    fh=lock_p.open("a+b")
    try:
        try:
            import fcntl
            fcntl.flock(fh.fileno(),fcntl.LOCK_EX)
        except ImportError:
            pass
        state={"last_at":0.0,"cooldown_until":0}
        if gate_p.is_file():
            try:
                raw=json.loads(gate_p.read_text(encoding="utf-8"))
                if isinstance(raw,dict):
                    state["last_at"]=float(raw.get("last_at") or 0.0)
                    state["cooldown_until"]=int(raw.get("cooldown_until") or 0)
            except Exception:
                pass
        res,changed=fn(state)
        if changed:
            tmp=base/(GATE_FILE+".tmp")
            tmp.write_text(json.dumps(state,separators=(",",":")),encoding="utf-8")
            os.replace(tmp,gate_p)
        return res
    finally:
        try:
            import fcntl
            fcntl.flock(fh.fileno(),fcntl.LOCK_UN)
        except ImportError:
            pass
        fh.close()


def public_gate_status(root,now=None):
    ts=int(now if now is not None else time.time())
    gate_p=(Path(root) if root else ROOT)/GATE_FILE
    if not gate_p.is_file():
        return None
    try:
        raw=json.loads(gate_p.read_text(encoding="utf-8"))
        cd=int(raw.get("cooldown_until") or 0)
        return cd if cd>ts else None
    except Exception:
        return None


def public_gate_set_cooldown(root,now=None,retry_after=""):
    ts=int(now if now is not None else time.time())
    wait=max(900,int(retry_after) if str(retry_after).isdecimal() else 0)
    until=ts+wait
    def upd(st):
        st["cooldown_until"]=max(int(st.get("cooldown_until") or 0),until)
        return wait,True
    return _with_gate_lock(root,upd)


def steam_get(url,params=None,proxy=None,timeout=20):
    """统一 Steam HTTP/SOCKS5H 请求：socks 代理经 curl stdin 传参（密码不入进程命令行）并保持 requests 响应契约。"""
    import requests
    if proxy and str(proxy).lower().startswith("socks"):
        import subprocess
        from urllib.parse import urlencode
        full_url=f"{url}?{urlencode(params)}" if params else url
        req_timeout=max(30,int(timeout))
        cfg_lines=[
            f'proxy = "{proxy}"',
            f'url = "{full_url}"',
            f'max-time = {req_timeout}',
            'connect-timeout = 18',
            'compressed',
        ]
        for hk,hv in STEAM_HEADERS.items():
            cfg_lines.append(f'header = "{hk}: {hv}"')
        cfg_bytes=("\n".join(cfg_lines)+"\n").encode("utf-8")
        proc=None
        for attempt in range(2):
            proc=subprocess.run(
                ["curl","-sS","-i","-K","-"],
                input=cfg_bytes,
                capture_output=True,
                timeout=req_timeout+8,
            )
            if proc.returncode==0 or proc.returncode not in (28,35,52,56) or attempt==1:
                break
            time.sleep(3)
        if proc.returncode!=0:
            raise requests.ConnectionError(proc.stderr.decode("utf-8","ignore").strip() or f"curl rc={proc.returncode}")
        raw=proc.stdout
        sep=b"\r\n\r\n"
        parts=raw.split(sep)
        if len(parts)<2:
            sep=b"\n\n"
            parts=raw.split(sep)
        if len(parts)<2:
            raise requests.ConnectionError("invalid curl response")
        # 跳过可能的 100 Continue / 200 Connection established 头部块，取最后一段真实 HTTP 响应头
        body_idx=1
        for i in range(len(parts)-1):
            if parts[i].startswith(b"HTTP/"):
                body_idx=i+1
        hdr_blob=parts[body_idx-1].decode("iso-8859-1","ignore").splitlines()
        body=sep.join(parts[body_idx:])
        status_code=0
        if hdr_blob:
            m=re.match(r"HTTP/[0-9.]+\s+([0-9]{3})",hdr_blob[0])
            if m:
                status_code=int(m[1])
        resp=requests.Response()
        resp.status_code=status_code
        resp.url=full_url
        resp._content=body
        for ln in hdr_blob[1:]:
            if ":" in ln:
                k,v=ln.split(":",1)
                resp.headers[k.strip()]=v.strip()
        return resp
    return requests.get(url,params=params,headers=STEAM_HEADERS,timeout=(6,timeout),allow_redirects=False,
                        proxies={"https":proxy,"http":proxy} if proxy else None)


def public_gate_acquire(root,pace_sec=None):
    """cs2-shield 与 cs2-whale 共享的串行公开 Steam 队列闸门（统一节拍与 429 冷却）。"""
    pace=float(STEAM_PACE_SEC if pace_sec is None else pace_sec)
    def step(st):
        now_f=time.time()
        cd=int(st.get("cooldown_until") or 0)
        if cd>int(now_f):
            return (False,cd),False
        wait=float(st.get("last_at") or 0.0)+pace-now_f
        if wait>0:
            time.sleep(wait)
        st["last_at"]=time.time()
        return (True,0),True
    return _with_gate_lock(root,step)


def resolve(text,vanity=None):
    text=text.strip()
    if not text.isdecimal():
        u=urlsplit(text)
        if u.scheme!="https" or u.netloc!="steamcommunity.com":
            raise ValueError("仅支持 Steam 社区链接")
        path=u.path.strip("/")
        if path=="tradeoffer/new":
            partner=parse_qs(u.query).get("partner",[""])[0]
            if not re.fullmatch("[0-9]{1,10}",partner):
                raise ValueError("交易链接无效")
            text=str(BASE+int(partner))
        elif re.fullmatch("profiles/[0-9]{17}",path):
            text=path.split("/")[1]
        elif re.fullmatch("id/[A-Za-z0-9_-]{1,64}",path) and vanity:
            text=vanity(path.split("/")[1])
        else:
            raise ValueError("主页链接无效")
    if not re.fullmatch("[0-9]{17}",text) or not BASE<int(text)<BASE+2**32:
        raise ValueError("SteamID64 无效")
    return text


def parse_pages(pages,ctx,strict_total=True):
    if not pages or ctx not in (2,16) or len(pages)>20:
        raise ValueError("无完整库存")
    items={}
    descriptions={}
    properties={}
    total=pages[0].get("total_inventory_count")
    for index,page in enumerate(pages):
        if (page.get("success")!=1 or type(total)!=int or total<0
                or page.get("total_inventory_count")!=total
                or bool(page.get("more_items"))!=(index<len(pages)-1)):
            raise ValueError("分页或总数异常")
        for d in page.get("descriptions",[]):
            descriptions[str(d["classid"]),str(d["instanceid"])]=d
        for a in page.get("asset_properties",[]):
            properties[str(a["assetid"])]={str(p["propertyid"]):p for p in a["asset_properties"]}
        for a in page.get("assets",[]):
            key=str(a["assetid"])
            if (not key.isdecimal() or key in items or str(a["appid"])!="730"
                    or str(a["contextid"])!=str(ctx) or int(a["amount"])<=0):
                raise ValueError("资产范围或数量异常")
            items[key]=a
    if strict_total:
        if len(items)!=total:
            raise ValueError("库存不完整")
    else:
        if len(items)>total or (total>0 and not items):
            raise ValueError("库存不完整")
    result=[]
    for key,a in items.items():
        d=descriptions.get((str(a["classid"]),str(a["instanceid"])))
        if not d or not d.get("market_hash_name"):
            raise ValueError("缺少资产名称")
        tags={t["category"]:t.get("localized_tag_name") for t in d.get("tags",[])}
        props=properties.get(key,{})
        seed=props.get("1",{}).get("int_value")
        value=props.get("2",{}).get("float_value")
        value=float(value) if value is not None else None
        if value is not None and not (math.isfinite(value) and 0<=value<=1):
            value=None
        wear=tags.get("Exterior")
        if not wear and value is not None:
            wear=next(label for edge,label in ((.07,"崭新出厂"),(.15,"略有磨损"),(.38,"久经沙场"),
                      (.45,"破损不堪"),(2,"战痕累累")) if value<edge)
        until=None
        if ctx==16:
            for desc in d.get("owner_descriptions",[]):
                line=desc.get("value","")
                stamp=re.search(r"\[date\]([0-9]{10})\[/date\]",line)
                if stamp and ("交易保护" in line or "trade protect" in line.lower()):
                    until=int(stamp[1])
                    break
        result.append(dict(assetid=key,name=d["market_hash_name"],cn=d.get("market_name") or d["market_hash_name"],
            group="protected" if ctx==16 else "public",qty=int(a["amount"]),wear=wear,float=value,
            seed=int(seed) if seed is not None else None,quality=tags.get("Quality"),until=until,
            tradable=bool(d.get("tradable")),price=None,source=None))
    return result


def connect(root):
    db=sqlite3.connect(root/DB,timeout=10)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY,owner INTEGER,at INTEGER,
            checked INTEGER,status TEXT,items TEXT);
        CREATE TABLE IF NOT EXISTS samples(id TEXT,at INTEGER,status TEXT,protected INTEGER,ordinary INTEGER);
        CREATE TABLE IF NOT EXISTS events(id TEXT,at INTEGER,type TEXT,cn TEXT,qty INTEGER);
        CREATE TABLE IF NOT EXISTS targets(id TEXT PRIMARY KEY,label TEXT,added_at INTEGER);
        CREATE INDEX IF NOT EXISTS event_time ON events(id,at);
    """)
    return db


def resolve_vanity(slug):
    proxy=steam_proxy(ROOT)
    r=steam_get(f"{HOST}/id/{slug}/",params={"xml":1},proxy=proxy,timeout=15)
    r.raise_for_status()
    m=re.search(r"<steamID64>([0-9]{17})</steamID64>",r.text)
    if not m:
        raise ValueError("无法解析自定义主页，请直接输入 17 位 SteamID64")
    return m[1]


def add_target(root,raw_target,label="",now=None,vanity=None):
    sid=resolve(raw_target,vanity)
    clean_label=re.sub(r"\s+"," ",str(label or "")).strip()[:24]
    ts=int(now if now is not None else time.time())
    with closing(connect(root)) as db:
        with db:
            exists=db.execute("SELECT 1 FROM targets WHERE id=?",(sid,)).fetchone()
            total=db.execute("SELECT count(*) FROM targets").fetchone()[0]
            if not exists and total>=MAX_TARGETS:
                raise ValueError(f"最多同时监控 {MAX_TARGETS} 个公开账号")
            db.execute("""INSERT INTO targets(id,label,added_at) VALUES(?,?,?)
                ON CONFLICT(id) DO UPDATE SET label=CASE WHEN excluded.label!='' THEN excluded.label ELSE targets.label END""",
                (sid,clean_label,ts))
            db.execute("""INSERT OR IGNORE INTO accounts(id,owner,at,checked,status,items)
                VALUES(?,0,NULL,?,'等待抓取公开库存','[]')""",(sid,ts))
    return sid


def remove_target(root,sid):
    sid=resolve(sid)
    with closing(connect(root)) as db:
        with db:
            if db.execute("SELECT 1 FROM accounts WHERE id=? AND owner=1",(sid,)).fetchone():
                raise ValueError("不能移除本人库存")
            db.execute("DELETE FROM targets WHERE id=?",(sid,))
            db.execute("DELETE FROM accounts WHERE id=? AND owner=0",(sid,))
            db.execute("DELETE FROM events WHERE id=?",(sid,))
    return sid


def list_targets(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='targets'").fetchone():
        return []
    return [r[0] for r in db.execute("SELECT id FROM targets ORDER BY added_at ASC")]


def changes(before,after):
    old={r["assetid"]:r for r in before}
    new={r["assetid"]:r for r in after}
    events=Counter()
    # 资产编号变化时仅关联同规格、精确磨损与图案模板均唯一的单件。
    def unmatched(left,right,group):
        matches=defaultdict(list)
        for key in left.keys()-right.keys():
            x=left[key]
            if x["group"]==group and x["qty"]==1 and x["float"] is not None and x["seed"] is not None:
                matches[x["name"],x["float"],x["seed"]].append(key)
        return {sig:ids[0] for sig,ids in matches.items() if len(ids)==1}
    lost=unmatched(old,new,"protected")
    gained=unmatched(new,old,"public")
    for sig in lost.keys() & gained.keys():
        old.pop(lost[sig])
        events["疑似解除保护",new.pop(gained[sig])["cn"]]+=1
    for key in old.keys() | new.keys():
        a,b=old.get(key),new.get(key)
        if a and b and a["group"]!=b["group"]:
            events["解除保护" if b["group"]=="public" else "进入保护",b["cn"]]+=min(a["qty"],b["qty"])
        delta=(b["qty"] if b else 0)-(a["qty"] if a else 0)
        if delta:
            events["新增" if delta>0 else "减少",(b or a)["cn"]]+=abs(delta)
    return events


def save(db,sid,owner,at,items):
    sid=resolve(sid)
    if len({r["assetid"] for r in items})!=len(items):
        raise ValueError("两组资产重复")
    prot=sum(r["qty"] for r in items if r["group"]=="protected")
    ordinary=sum(r["qty"] for r in items if r["group"]=="public")
    if prot and not owner:
        raise ValueError("公开采集不能写入保护组")
    with db:
        db.execute("BEGIN IMMEDIATE")
        prev=db.execute("SELECT owner,at,items FROM accounts WHERE id=?",(sid,)).fetchone()
        if prev and (prev[0]>owner or (prev[1] and prev[1]>=at)):
            return
        if prev and prev[1] and prev[0]==owner:
            diff=changes(json.loads(prev[2]),items)
            db.executemany("INSERT INTO events VALUES(?,?,?,?,?)",
                [(sid,at,kind,cn,qty) for (kind,cn),qty in diff.items()])
        db.execute("INSERT OR REPLACE INTO accounts VALUES(?,?,?,?,'ok',?)",
                   (sid,owner,at,at,json.dumps(items,ensure_ascii=False,allow_nan=False)))
        db.execute("INSERT INTO samples VALUES(?,?,'ok',?,?)",(sid,at,prot if owner else None,ordinary))


def fail(db,sid,owner,at,status):
    with db:
        db.execute("""INSERT INTO accounts VALUES(?,?,NULL,?,?,'[]') ON CONFLICT(id) DO UPDATE SET
            checked=excluded.checked,status=excluded.status WHERE accounts.owner=excluded.owner
            AND accounts.checked<=excluded.checked""",(resolve(sid),owner,at,status))
        db.execute("INSERT INTO samples VALUES(?,?,?,NULL,NULL)",(sid,at,status))


def prices(root,items,now):
    if not items or not (root/"multi.sqlite").is_file():
        return
    try:
        with closing(sqlite3.connect((root/"multi.sqlite").as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            # 按完整英文规格查价，不混用不同磨损、暗金或纪念品。
            found={}
            names=list({r["name"] for r in items})
            for i in range(0,len(names),500):
                batch=names[i:i+500]
                marks=",".join("(?)" for _ in batch)
                # 以库存名驱动主键查找，避免每秒扫描所有市场报价。
                for name,src,price,ts in db.execute(f"""WITH wanted(name) AS (VALUES {marks})
                    SELECT q.name,q.source,q.ask_cents,q.observed
                    FROM wanted CROSS JOIN quotes q ON q.name=wanted.name
                    WHERE q.source IN ('uu','buff') AND q.ask_cents>0
                    AND q.observed BETWEEN ? AND ? ORDER BY q.source='uu'""",(*batch,now-7200,now)):
                    found[name]=(price,"UU" if src=="uu" else "BUFF",ts)
            for r in items:
                if r["name"] in found:
                    r["price"],r["source"],r["priceAt"]=found[r["name"]]
    except sqlite3.Error:
        return


def classify(name,cn="",wear=None):
    """按 CS2 市场英文名自动归类，无需额外请求，历史快照即时生效。"""
    n=str(name or "")
    nl=n.lower()
    if "gloves" in nl or "hand wraps" in nl:
        return "手套"
    if n.startswith("★"):
        return "刀具"
    if n.startswith(("Sticker |","Charm |","Patch |","Sealed Graffiti |","Graffiti |")):
        return "印花/挂件"
    if any(k in nl for k in ("case","capsule","souvenir package","package","collection package","pin","autograph")):
        if not any(w in nl for w in ("case hardened","pin-up")):
            return "箱子/胶囊"
    rifles=("AK-47 |","M4A4 |","M4A1-S |","AWP |","SSG 08 |","FAMAS |","Galil AR |","AUG |","SG 553 |","SCAR-20 |","G3SG1 |")
    if n.startswith(rifles) or any(n.startswith("StatTrak™ "+r) or n.startswith("Souvenir "+r) for r in rifles):
        return "步枪/狙击"
    pistols=("Glock-18 |","USP-S |","Desert Eagle |","P250 |","Five-SeveN |","Tec-9 |","CZ75-Auto |","Dual Berettas |","P2000 |","R8 Revolver |")
    if n.startswith(pistols) or any(n.startswith("StatTrak™ "+p) or n.startswith("Souvenir "+p) for p in pistols):
        return "手枪"
    smg_heavy=("MP9 |","MAC-10 |","MP7 |","MP5-SD |","UMP-45 |","P90 |","PP-Bizon |","XM1014 |","Nova |","MAG-7 |","Sawed-Off |","M249 |","Negev |","Zeus x27 |")
    if n.startswith(smg_heavy) or any(n.startswith("StatTrak™ "+s) or n.startswith("Souvenir "+s) for s in smg_heavy):
        return "冲锋/重型"
    if " | " in n and not wear and any(k in n for k in ("SWAT","FBI","NSWC","SAS","Gendarmerie","Guerrilla","Sabre","Phoenix","Elite Crew","Professionals","Balkan","TACP","SEAL","Kava","Darryl","Romanov","Ricksaw","McCoy","Crasswater","Buckshot","Muhlik","Voltzmann","Ava")):
        return "探员"
    if "Music Kit" in n or "音乐盒" in str(cn):
        return "音乐盒"
    return "其他"


def snapshot(root,now):
    path=root/DB
    if not path.is_file():
        return None
    accounts=[]
    cat_map={}
    cat_file=root/"品种.json"
    if cat_file.is_file():
        try:
            for nm,vals in json.loads(cat_file.read_bytes()).items():
                if vals and vals[0]=="探员":
                    cat_map[nm]="探员"
        except Exception:
            pass
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            labels={}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='targets'").fetchone():
                labels={sid:lbl for sid,lbl in db.execute("SELECT id,label FROM targets") if lbl}
            for sid,owner,at,checked,status,raw in db.execute("SELECT * FROM accounts ORDER BY owner DESC,id"):
                items=json.loads(raw)
                prices(root,items,now)
                cat_stats=defaultdict(lambda:[0,0,0])  # [qty, value, priced_qty]
                cn_price={}
                for r in items:
                    c=cat_map.get(r["name"]) or classify(r["name"],r.get("cn",""),r.get("wear"))
                    r["cat"]=c
                    qn=r.get("qty") or 1
                    st=cat_stats[c]
                    st[0]+=qn
                    if r.get("price") is not None:
                        st[1]+=qn*r["price"]
                        st[2]+=qn
                        cn_price[r["cn"]]=(r["price"],r.get("source"))
                categories=[dict(cat=c,qty=v[0],value=v[1] if v[2] else None,priced=v[2])
                            for c,v in sorted(cat_stats.items(),key=lambda kv:(-(kv[1][1] or 0),-kv[1][0]))]
                protected=sum(r["qty"] for r in items if r["group"]=="protected") if owner and at else None
                public=sum(r["qty"] for r in items if r["group"]=="public") if at else None
                priced=sum(r["qty"] for r in items if r["price"] is not None) if at else None
                value=sum(r["qty"]*r["price"] for r in items if r["price"] is not None) if priced else None
                records=[]
                for t,k,cn,n in db.execute(
                    "SELECT at,type,cn,qty FROM events WHERE id=? ORDER BY at DESC,rowid DESC LIMIT 100",(sid,)):
                    ref_p,ref_s=cn_price.get(cn,(None,None))
                    records.append(dict(at=t,type=k,cn=cn,qty=n,price=ref_p,source=ref_s,
                                        estValue=ref_p*n if ref_p is not None else None))
                if status=="ok" and now-at>5400:
                    status="库存快照已过期，保留上次成功结果"
                if status=="ok" and not owner:
                    status="仅公开库存，黄盾与完整总数未知"
                custom=labels.get(sid)
                lbl=("我的库存 · "+sid[-4:]) if owner else (f"{custom} · {sid[-4:]}" if custom else "公开库存 · "+sid)
                accounts.append(dict(id=sid,label=lbl,
                    owner=bool(owner),at=at,checked=checked,status=status,protectedCount=protected,
                    publicCount=public,total=protected+public if protected is not None else None,
                    priced=priced,value=value,categories=categories,items=items,events=records))
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        return None
    return dict(at=max((a["at"] or 0 for a in accounts),default=0) or None,accounts=accounts)


def owner(db,packet,at):
    sid=resolve(packet["id"])
    groups=packet.get("groups",{})
    if set(groups)!={"16","2"}:
        raise ValueError("本人库存缺少分组")
    items=parse_pages(groups["16"],16)+parse_pages(groups["2"],2)
    save(db,sid,True,at,items)


def public_items(sid,read):
    params=dict(l="schinese",count=1000,preserve_bbcode=1,raw_asset_properties=1)
    pages=[]
    seen=set()
    for _ in range(20):
        page=read(f"{HOST}/inventory/{resolve(sid)}/730/2",params)
        if not isinstance(page,dict) or page.get("success")!=1:
            raise ValueError("库存不可见")
        pages.append(page)
        if not page.get("more_items"):
            return parse_pages(pages,2,strict_total=False)
        cursor=str(page.get("last_assetid",""))
        if not cursor.isdecimal() or cursor in seen:
            raise ValueError("库存分页中断")
        seen.add(cursor)
        params["start_assetid"]=cursor
    raise ValueError("超过分页限制")


def public(db,targets,root=None):
    import requests
    gate_root=Path(root) if root else ROOT
    def request(url,params):
        ok,cd=public_gate_acquire(gate_root)
        if not ok:
            resp=requests.Response()
            resp.status_code=429
            resp.headers["Retry-After"]=str(max(1,cd-int(time.time())))
            raise requests.HTTPError("shared steam cooldown",response=resp)
        proxy=steam_proxy(gate_root)
        r=steam_get(url,params=params,proxy=proxy,timeout=20)
        r.raise_for_status()
        return r

    def vanity(slug):
        r=request(f"{HOST}/id/{slug}/",{"xml":1})
        m=re.search(r"<steamID64>([0-9]{17})</steamID64>",r.text)
        if not m:
            raise ValueError("无法解析主页")
        return m[1]

    db.execute("CREATE TABLE IF NOT EXISTS cooldown(until INTEGER)")
    now_ts=int(time.time())
    if db.execute("SELECT 1 FROM cooldown WHERE until>?",(now_ts,)).fetchone() or public_gate_status(gate_root,now_ts):
        return
    limited=False
    for target in targets:
        sid=resolve(target,vanity)
        if db.execute("SELECT 1 FROM accounts WHERE owner=1 AND id=?",(sid,)).fetchone():
            continue
        status="Steam 限流，本轮未请求"
        if not limited:
            try:
                items=public_items(sid,lambda url,params:request(url,params).json())
                save(db,sid,False,int(time.time()),items)
                continue
            except requests.HTTPError as e:
                code=e.response.status_code
                status=f"公开库存不可用 · HTTP {code}"
                if code==429:
                    limited=True
                    wait=e.response.headers.get("Retry-After","")
                    w=public_gate_set_cooldown(gate_root,int(time.time()),wait)
                    with db:
                        db.execute("DELETE FROM cooldown")
                        db.execute("INSERT INTO cooldown VALUES(?)",(int(time.time())+w,))
                    status="Steam 限流，已暂停本轮"
            except (requests.RequestException,ValueError,TypeError,KeyError):
                status="公开库存读取失败或数据不完整"
        fail(db,sid,False,int(time.time()),status)


def fetch_one(root,sid):
    """后台按需刷新单个公开监控账号，严格遵守共享串行冷却与限频。"""
    with closing(connect(root)) as db:
        public(db,[sid],root=root)


if __name__=="__main__":
    os.umask(0o077)
    with closing(connect(ROOT)) as db:
        if sys.argv[1:]==["owner"]:
            packet=json.load(sys.stdin)
            now=int(time.time())
            if packet.get("error"):
                for sid, in db.execute("SELECT id FROM accounts WHERE owner=1").fetchall():
                    fail(db,sid,True,now,"本人登录失效或库存暂不可用，保留上次成功快照")
                raise SystemExit(2)
            try:
                owner(db,packet,now)
            except (KeyError,ValueError,TypeError):
                fail(db,packet["id"],True,now,"本人库存未取全，保留上次成功快照")
                raise SystemExit(3)
        elif sys.argv[1:2]==["public"]:
            cli_targets=[a for a in sys.argv[2:] if a!="--db"]
            db_targets=list_targets(db)
            merged=list(dict.fromkeys([*db_targets,*cli_targets]))
            public(db,merged)
        else:
            raise SystemExit("使用 owner 或 public")

"""生成断网可查的本地快照，筛选仅在浏览器本地执行。"""
import json
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote
from monitor import AGE, MOVE, SKEW, SPREAD, review_labels

BJ = timezone(timedelta(hours=8))


def fmt(value, spec):
    return "—" if value is None else format(value, spec)


def clock(t):
    return datetime.fromtimestamp(t, BJ).strftime("%m-%d %H:%M") if t else "—"


def render(db):
    b = db.execute("SELECT * FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
    labels = review_labels(db, b)
    rows = []
    for r in db.execute("""
        SELECT q.*,name,cn,category FROM quotes q JOIN items i ON i.id=q.item
        WHERE batch=? ORDER BY state='待复核' DESC, spread DESC, item
    """, (b["batch"],)):
        cf = "https://csfloat.com/search?sort_by=lowest_price&amp;type=buy_now&amp;market_hash_name=" + quote(r["name"], safe="")
        uu = (f'https://www.youpin898.com/market/goods-list?listType=10&amp;templateId={r["template"]}&amp;gameId=730'
              if r["template"] else "")
        name, cn = escape(r["name"]), escape(r["cn"])
        state = labels.get(r["item"], r["state"])
        move, spread = r["move"], r["spread"]
        tags = ["全部"]
        if state == "求购倒挂":
            tags.append(state)
        if r["state"] == "待复核":
            tags.extend(["待复核", state])
        if r["state"] == "错时" and spread >= SPREAD:
            tags.append("错时观察")
        if move is not None and abs(move) >= MOVE:
            tags.append("升价" if move > 0 else "降价")
        domestic = fmt(r["uu"], ".2f")
        bid = fmt(r["bid"], ".2f")
        if r["category"] in ("枪械", "刀", "手套") and r["bid"] is not None:
            bid = f'<span title="未验证的汇总报价 ¥{bid}，不计入有效求购">磨损未核</span>'
        cost = f' ≈¥{r["cf"] * b["rate"]:.2f}' if b["rate"] and r["cf"] else ""
        if uu:
            domestic = f'<a href="{uu}">{domestic}</a>'
        cells = [f'<strong>{cn}</strong><small>{r["category"]} · {name}</small>',
                 f'<a href="{cf}">{fmt(r["cf"], ".2f")}</a>{cost}<small>{clock(r["cf_time"])}</small>',
                 f'{domestic}<small>{clock(r["uu_time"])}</small>',
                 bid, fmt(r["stock"], ","), fmt(r["stock_delta"], "+d"),
                 fmt(move, "+.2f") + ("%" if move is not None else ""),
                 fmt(spread, "+.2f") + ("%" if spread is not None else ""), state]
        rows.append([tags, r["category"], move, "<tr><td>" + "</td><td>".join(cells) + "</td></tr>"])

    rows.sort(key=lambda row: "新增待复核" not in row[0])
    counts = [sum(tag in row[0] for row in rows) for tag in ("新增待复核", "错时观察", "升价", "降价")]
    fresh = db.execute("SELECT count(*) FROM quotes WHERE batch=? AND spread IS NOT NULL",
                       (b["batch"],)).fetchone()[0]
    conversion = (f'按同批报价估算 1 美元约合 {b["rate"]:.4f} 元'
                  if b["rate"] else '按两端美元报价直接对比')
    return HEAD + f"""
<main>
<header><b>CS2 &nbsp;/&nbsp; 双平台行情</b><span>北京时间　{datetime.fromtimestamp(b['collected'], BJ):%Y-%m-%d %H:%M:%S}</span></header>
<h1>挂单监测</h1>
<p>目录 {len(rows):,} 款　·　双边 {AGE//60} 分钟内有价 {fresh:,} 款　·　来源 OpenSkin</p>
<section>{''.join(f'<div>{k}<strong>{n:,}</strong></div>' for k, n in zip(['新增待复核','错时观察','悠悠升价','悠悠降价'], counts))}</section>
<p>待复核共 {len(labels):,} 款。新增只统计上轮低于 {SPREAD}% 的品种。其余可按恢复同步、持续待复核、基准不足分别查看。</p>
<p>{conversion}，未扣费。挂单差 ≥ {SPREAD}% 且报价时差 ≤ {SKEW//60} 分钟才列入待复核。错时仅供观察。<br>
悠悠涨跌按相邻有效人民币报价计算，阈值 ±{MOVE}%。在售净变动不代表成交量。点击价格打开对应市场，时间为来源更新时间。</p>
<p id="warning" hidden>本页快照已经超过一小时，请重新打开最新报告并检查运行日志。</p>
<p>枪械、刀和手套的汇总求购缺少逐单磨损条件，已从排序中剔除。悬停可看原始报价。待复核只表示挂单差，不能保证卖出。</p>
<nav><select id="group" aria-label="信号"></select><select id="kind" aria-label="类别"></select>
<input id="query" type="search" placeholder="搜中文或英文饰品名称" aria-label="名称搜索"></nav>
<div class="scroll"><table><thead><tr>
<th>饰品</th><th>CSFloat $</th><th>悠悠 ¥</th><th>求购 ¥</th><th>在售</th><th>净变动</th>
<th>悠悠涨跌</th><th>挂单差</th><th>价差状态</th>
</tr></thead><tbody id="body"></tbody></table></div>
<footer><button id="prev">上一页</button><span id="info"></span><button id="next">下一页</button></footer>
</main>
<script>
const collected={b['collected']}, rows={json.dumps(rows, ensure_ascii=False, separators=(',', ':'))};
""" + SCRIPT


HEAD = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><base target="_blank">
<title>CS2 双平台行情</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f4f7f8;color:#162f3e;font:14px/1.6 "Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1380px;margin:auto;padding:26px 4%}header,nav,footer{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
header,footer{justify-content:space-between}header{border-bottom:1px solid #d6dfe3;padding-bottom:14px}header b,a{color:#076556}
h1{margin:22px 0 0;font-size:30px}p,small,header span{color:#516571}p{margin:8px 0 16px}
section{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}section div{padding:14px 20px;background:white;border-radius:10px}
section div:first-child{background:#075951;color:white}section strong{font-size:28px;display:block}
button,select,input{padding:9px 13px;border:1px solid #c6d2d8;background:white;border-radius:6px;font:inherit;color:inherit}
button,select{cursor:pointer}button:disabled{opacity:.45}input{min-width:180px;flex:1}
.scroll{overflow:auto;margin:14px 0;background:white;border-radius:8px;max-height:65vh}
table{width:100%;border-collapse:collapse;text-align:right;white-space:nowrap}
td,th{padding:10px;border-bottom:1px solid #e8edef}th{position:sticky;top:0;background:#203d4c;color:white;font-weight:500}
th:first-child,td:first-child{text-align:left;white-space:normal;min-width:235px;max-width:370px}small{display:block;font-size:12px}
tr:hover{background:#edf7f5}#warning{color:#9f400b}
@media(max-width:1130px){th,td{padding:8px 5px;font-size:13px}td:first-child,th:first-child{min-width:170px}main{padding:18px 2%}}
@media(max-width:650px){section{grid-template-columns:repeat(2,1fr)}main{padding:16px}input{width:100%}}
</style>"""

SCRIPT = """
const el=id=>document.getElementById(id), group=el('group'), kind=el('kind'), query=el('query');
for(const t of ['待复核','新增待复核','恢复同步','持续待复核','基准不足','错时观察','升价','降价','求购倒挂','全部'])group.add(new Option(t,t));
for(const t of ['全部类别','枪械','刀','手套','探员','印花'])kind.add(new Option(t,t));
group.value=['待复核','错时观察','升价','降价','全部'].find(t=>rows.some(r=>r[0].includes(t)));
let page=0, matches=[];
function draw(){
 const n=matches.length;
 el('body').innerHTML=matches.slice(page*50,page*50+50).map(r=>r[3]).join('');
 el('info').textContent=n?('共 '+n+' 款　'+(page+1)+' / '+Math.ceil(n/50)):'当前条件没有记录';
 el('prev').disabled=!page;el('next').disabled=(page+1)*50>=n;
 document.querySelector('.scroll').scrollTop=0;
}
function filter(){
 const q=query.value.trim().toLowerCase();
 matches=rows.filter(r=>(q||r[0].includes(group.value))&&(!kind.selectedIndex||kind.value===r[1])&&(!q||r[3].split('</td>')[0].toLowerCase().includes(q)));
 if(!q&&['升价','降价'].includes(group.value))matches.sort((a,b)=>Math.abs(b[2])-Math.abs(a[2]));
 page=0;draw();
}
query.oninput=()=>{if(query.value)group.value='全部';filter()};
group.onchange=()=>{query.value='';filter()};kind.onchange=filter;
el('prev').onclick=()=>{page--;draw()};el('next').onclick=()=>{page++;draw()};
function warn(){el('warning').hidden=Date.now()/1000-collected<=3600}
warn();setInterval(warn,60000);filter();
</script></html>"""

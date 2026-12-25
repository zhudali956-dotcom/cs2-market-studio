"""按北京时间生成 QQ 行情卡片。只读取信号确认时已经出现的观测。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import median

BJ=timezone(timedelta(hours=8))
LINE="──────────"


def clock(ts,fmt="%m-%d %H:%M"):
    return datetime.fromtimestamp(ts,BJ).strftime(fmt)


def link(template):
    return f"https://www.youpin898.com/market/goods-list?listType=10&templateId={template}&gameId=730"


def nearby(rows):
    prices={r[0]:Decimal(str(r[2])) for r in rows}
    low=min(prices.values())
    return sum(p*100<=low*105 for p in prices.values())


def change(a,b):
    return f"{(b-a)*100/a:+.2f}%"


def prices(a,b):
    return f"¥{a/100:.2f} → ¥{b/100:.2f} ({change(a,b)})"


def movement(db,s):
    k,t,sign=s["k"],s["confirmed"],s["direction"]
    rows=db.execute("""SELECT observed,price,stock,chain FROM quotes WHERE k=?
        AND observed BETWEEN ? AND ? ORDER BY observed""",(k,min(t-3600,s["anchor"]),t)).fetchall()
    start=next(r for r in rows if r[0]==s["anchor"])
    stock=rows[-1][2]
    recent=[r for r in rows if r[0]>=max(t-3600,rows[-1][3])]
    before=[r[1] for r in recent if r[0]<s["trigger"]]
    extreme=len(before)>=3 and (s["latest"]>max(before) if sign>0 else s["latest"]<min(before))
    # 两轮确认 40，价格幅度 25，反向库存变化 20，突破 10，延续 5。
    score=40+min(25,abs(s["latest"]-s["base"])*500//s["base"])
    score+=min(20,max(0,sign*(start[2]-stock)*400//start[2]))+10*extreme
    if (s["latest"]-rows[-2][1])*sign>=0:
        score+=5
    net=[]
    for m in (10,20,40):
        target=t-m*60
        r=min(recent,key=lambda x:abs(x[0]-target))
        net.append(str(stock-r[2]) if abs(r[0]-target)<=180 else "缺")
    series=[r[2] for r in rows if r[0]>=s["anchor"]]
    up=any(a<b for a,b in zip(series,series[1:]))
    note=""
    if stock<start[2]:
        note="补货后再减少" if up else "在售持续减少"
    elif stock>start[2]:
        note="在售净增加"
    level=("突破近期高位" if sign>0 else "跌破近期低位") if extreme else "区间异动"
    return score,start[2],stock,"/".join(net),note,level


def related(db,name,template,at):
    s=db.execute("""SELECT s.* FROM signals s JOIN items USING(k)
        WHERE name=? AND template=? AND confirmed BETWEEN ? AND ? AND active=1
        ORDER BY confirmed DESC LIMIT 1""",(name,template,at-1800,at)).fetchone()
    if not s:
        return ""
    side="升价" if s["direction"]>0 else "降价"
    return f"UU 异动 {clock(s['confirmed'],'%H:%M:%S')} {side}（本地评分 {movement(db,s)[0]} 分）"


def context(db,name,template,at):
    """用同一模板的列表观测补充判断，挂牌样本没有成交含义。"""
    prices=[p for p, in db.execute("""SELECT price FROM quotes JOIN items USING(k)
        WHERE name=? AND template=? AND observed BETWEEN ? AND ? AND price>0
        ORDER BY observed DESC LIMIT 5""",(name,template,at-3600,at))]
    return dict(movement=related(db,name,template,at),
                recent_asks=(median(prices),max(prices)) if len(prices)==5 else None)


def history(db,s,midnight):
    k,t=s["k"],s["confirmed"]
    lines=[]
    missing=[]
    for label,target in (("零点附近",midnight),("近24小时",t-86400),("近72小时",t-259200)):
        r=db.execute("""SELECT price,stock FROM quotes WHERE k=? AND observed BETWEEN ? AND ?
            ORDER BY abs(observed-?) LIMIT 1""",(k,target-720,min(t-1,target+720),target)).fetchone()
        if not r:
            missing.append(label)
            continue
        title="零点附近至当前" if label=="零点附近" else label
        lines.append(f"{title}最低售价 "+prices(r[0],s["latest"]))
        if label=="近72小时":
            lines.append(f"近72小时在售数 {r[1]} → {s['stock']} ({change(r[1],s['stock'])})")
    if missing:
        lines.append("、".join(missing)+"历史不足")
    end=int(t//3600)*3600
    hours=[]
    for until in (end-7*86400,end):
        rows=db.execute("""SELECT price,stock FROM quotes WHERE k=? AND observed>=? AND observed<?""",
                        (k,until-3600,until)).fetchall()
        if len(rows)<2:
            return lines+[LINE,"七日观测 · 小时中位数历史不足"]
        hours.append((median(r[0] for r in rows),median(r[1] for r in rows)))
    (a,b),(c,d)=hours
    return lines+[LINE,"七日观测 · 小时中位数 · 截至 "+clock(end),
                  "最低售价 "+prices(a,c),f"在售 {b:g} → {d:g} 件 ({change(b,d)})"]


def cross_brief(d,reason):
    """跨平台私聊先列可核算的价格，再列买盘、供给、时点和链接。"""
    verified=reason=="求购达标"
    label="求购达标" if verified else "待复核"
    when=clock(max(d["ct"],d["ut"],d["bt"] or 0),"%Y-%m-%d %H:%M:%S")
    buy,ask=d["buy"],d["ask"]
    near=d.get("near")
    supply=f"本页 {near} 件" if near is not None else "未采到"
    depth=f"已查 {d['scope']}/{d['total'] if d.get('total') is not None else '未知'} 笔" if d.get("bt") else "未核实"
    lines=[f"【CSFloat→UU 价差】{label} · {when} 北京时间",d["cn"],"原名 "+d["name"],LINE,
           f"CSFloat ¥{buy/100:.2f}（${d['usd']:.2f}）→ UU ¥{ask/100:.2f}",
           f"列表毛差 ¥{(ask-buy)/100:.2f}｜{100*(ask-buy)/buy:.2f}%（未扣费）",
           f"CSFloat 最低价 +5% 内 {supply} · UU 在售 {d['stock']} 件",LINE]
    if d.get("bid"):
        line=f"匹配求购 ¥{d['bid']/100:.2f} × {d['qty']} 件"
        if d.get("top") and d["top"]>d["bid"]:
            line+=f" · 盘口 ¥{d['top']/100:.2f} × {d['top_qty']} 件未计"
        lines.append(line)
        prefix="【求购核算】" if verified else "买盘偏薄 · "
        lines.append(f"{prefix}按求购扣费后约 +¥{d['net']/100:.2f}（{d['net']*100/buy:.2f}%）")
        lines.append(f"{depth} · 近价有效买盘 {d['orders']} 笔 {d['units']} 件")
    else:
        line=f"盘口 ¥{d['top']/100:.2f} × {d['top_qty']} 件，未匹配" if d.get("top") else "求购价量未核实"
        lines.append(line+(" · "+depth if d.get("bt") else ""))
        lines.append(f"按挂牌扣费后约 +¥{d['asknet']/100:.2f}（{d['asknet']*100/buy:.2f}%）")
    lines.append(LINE)
    a=d.get("activity")
    if a and a["mid"]:
        lines.append(f"UU 成交活跃小时 {a['day']}/24 · {a['week']}/168（非总笔数）")
        lines.append(f"24h 样本中位 ¥{a['mid']/100:.2f} · 按此价净余 ¥{a['net']/100:.2f}")
    else:
        lines.append("UU 近5笔成交与180天笔数未核实")
    if d.get("recent_asks"):
        mid,high=d["recent_asks"]
        lines.append(f"UU 近5次挂牌（非成交）中位 ¥{mid/100:.2f}｜最高 ¥{high/100:.2f}")
    times=f"采样 CSF {clock(d['ct'],'%H:%M:%S')} · UU {clock(d['ut'],'%H:%M:%S')}"
    if d.get("bt"):
        times+=f" · 求购 {clock(d['bt'],'%H:%M:%S')}"
    lines.extend([LINE,times,d.get("move") or "UU 近30分钟无可用的已确认异动"])
    risk="T+7 买盘可撤" if verified else "挂牌差不代表利润"
    wear=f"该件磨损 {d['wear']:.6f} · " if d.get("wear") is not None else ""
    lines.extend([wear+risk,LINE,f"买 https://csfloat.com/item/{d['lid']}","卖 "+link(d['template'])])
    return "\n".join(lines)



def market_card(db,s,cn,now,last_sent=None,quick=None):
    if quick is not None:
        # 主体沿用列表原始量价，独立详情价另列，不回写列表或补造观测点。
        s=dict(s,confirmed=s["trigger"])
    t=s["confirmed"]
    day=datetime.fromtimestamp(t,BJ).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    side="升价" if s["direction"]>0 else "降价"
    score,old,stock,net,note,level=movement(db,s)
    events=db.execute("""SELECT confirmed,direction,base,latest FROM signals WHERE k=?
        AND confirmed BETWEEN ? AND ? ORDER BY confirmed DESC""",(s["k"],t-259200,t)).fetchall()
    if quick is not None:
        events.insert(0,(t,s["direction"],s["base"],s["latest"]))
    rises=sum(r[1]>0 for r in events)
    grade="强烈" if score>=85 else "明显" if score>=70 else "一般"
    trend=("持续抬价" if s["direction"]>0 else "持续降价") if s["window"] else "短时"+side
    lines=[f"【UU {side}异动】{clock(now)}",clock(t,"%H:%M")+" "+cn,
           f"{trend} · 约{round((t-s['anchor'])/60)}分钟 · 次轮已确认",
           "起段参考价与当前最低价 "+prices(s["base"],s["latest"]),
           f"在售 {old} → {stock} 件 ({stock-old:+d}件，{change(old,stock)})",
           f"{level} · {grade}信号 {score} 分",
           f"近10/20/40分钟在售净变化 {net} 件",note,LINE,
           f"今日异动 {sum(r[0]>=day for r in events)} 次 · 近72小时 {len(events)} 次",
           f"升价 {rises} 次｜降价 {len(events)-rises} 次"]
    if quick is not None:
        lines.insert(4,f"{clock(now,'%H:%M:%S')} 详情复核 ¥{quick/100:.2f} · 上方为首轮列表")
    if len(events)>1:
        prev=next((event for event in events[1:] if event[0]==last_sent),events[1])
        if events[1][1]==s["direction"]:
            lines.append("🔴 连续走强" if s["direction"]>0 else "🟢 连续走弱")
        label="上次提醒" if last_sent==prev[0] else "上次确认"
        minutes=int((t-prev[0])//60)
        lines.extend([f"距{label} {minutes//60}小时{minutes%60:02d}分",
                      clock(prev[0])+(" 升价" if prev[1]>0 else " 降价"),prices(*prev[2:])])
    lines.extend([LINE,*history(db,dict(s,stock=stock),day)])
    lines.extend([LINE,"仅观察挂牌变化，撤单也会影响在售数。","UU 在售参考 "+link(s["template"])])
    return "\n".join(x for x in lines if x)

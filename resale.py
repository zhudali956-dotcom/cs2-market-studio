"""区分挂牌速报与匹配实物的求购核算，金额在判定时一律用分。"""
from decimal import Decimal, ROUND_CEILING
from qq_alerts import clock,link,LINE
from trial24 import trial
from wear import depth
import horizon

MIN_STOCK=100
MIN_CF=30
MIN_ORDERS=2
MIN_DEPTH=3
MIN_PRICE=30


def discover(buy,ask):
    return meets(buy,ask)


def cost(usd,rate):
    return int((Decimal(str(usd))*Decimal(str(rate))*100).to_integral_value(rounding=ROUND_CEILING))


def net(buy,price):
    return price-buy-horizon.funding(buy)-horizon.cashout(price)


def meets(buy,bid):
    return buy>0 and net(buy,bid)>0


def worth_sending(detail):
    """QQ 只报扣费后严格超过 3 元且超过买价 5% 的线索。以分比较，不按显示比例舍入。"""
    buy=detail["buy"]
    profit=detail["net"]
    if profit is None:
        profit=detail["asknet"]
        if detail.get("top"):
            # 盘口只用来否决过高的挂牌估算，不当作实物的可成交价。
            profit=min(profit,net(buy,detail["top"]))
    return buy>0 and profit>300 and profit*100>buy*5


def priority(usd,ref):
    """用已有挂牌估算复核顺序，最终推送仍按同窗报价、求购和成交样本重算。"""
    buy=cost(usd,ref["rate"])
    profit=net(buy,int(Decimal(str(ref.get("uu") or 0))*100))
    return worth_sending(dict(buy=buy,net=profit)),profit/buy


def liquid(stock,cf_count):
    return (stock or 0)>=MIN_STOCK and (cf_count or 0)>=MIN_CF


def list_ref(db,name,ref,now):
    """只有同模板、同规格的新鲜列表价和同页数量能一起更新初筛值。"""
    record=db.execute("""SELECT price,stock FROM quotes JOIN items USING(k)
        WHERE name=? AND template=? AND observed BETWEEN ? AND ? ORDER BY rid DESC LIMIT 1""",
        (name,ref['template'],now-720,now)).fetchone()
    if not record:
        return ref
    return dict(ref,uu=record[0]/100,stock=record[1])


def message(x,ref,page,normalized=False):
    result=alert(x,ref,page,normalized)
    return result[1] if result and result[0]=="求购达标" else None


def alert(x,ref,page,normalized=False,details=None):
    if (not ref["rate"] or not ref['template'] or not str(ref['template']).isdecimal()
            or not str(x['id']).isdecimal() or not (page.get('offers') or page.get('list_price'))
            or not liquid(page.get("stock"),ref['cf_count'])
            or not trial.comparable(x['seen'],page.get('at'))):
        return None
    buy=cost(x['usd'],ref['rate'])
    wear=x.get('wear')
    no_wear=x['name'].startswith("Sticker | ") or ref.get('category')=="探员"
    if wear is None and not no_wear:
        return None
    listed=bool(page.get("list_price"))
    ask=Decimal(page["list_price"])/100 if listed else min(Decimal(str(r[1])) for r in page['offers'])
    if ask<=MIN_PRICE or buy<=0:
        return None
    checked=(trial.comparable(x['seen'],page.get("buy_at")) and not page.get("issue")
             and not page.get("guest") and bool(page.get("orders")))
    bids,unknown,raw_book=matched(x,ref,page,normalized,no_wear) if checked else ([],0,[])
    top=max((p for p,q in raw_book),default=0)
    top_qty=sum(q for p,q in raw_book if p==top)
    best=max((p for p,q in bids),default=0)
    qty=sum(q for p,q in bids if p==best)
    strong=[q for p,q in bids if meets(buy,p) and p>=ask*95 and p*100>=best*95]
    qualified=len(strong)>=MIN_ORDERS and sum(strong)>=MIN_DEPTH
    margin=net(buy,best)
    gap=int(ask*100)-buy
    horizon7=horizon.outlook(x['name'],buy,best,int(ask*100))
    if details is not None:
        details.update(name=x["name"],cn=ref["cn"],template=str(ref["template"]),lid=str(x["id"]),
                       wear=wear,ct=x["seen"],ut=page["at"],bt=page.get("buy_at") if checked else None,
                       buy=buy,usd=x["usd"],ask=int(ask*100),stock=page["stock"],near=ref.get("nearby"),
                       top=top or None,top_qty=top_qty,bid=best or None,qty=qty,net=margin if best else None,
                       orders=len(strong),units=sum(strong),scope=len(raw_book),total=page.get("total"),
                       outlook=horizon7,source=ref.get("source","新挂单")+("·列表" if listed else ""),move=ref.get("movement"),
                       recent_asks=ref.get("recent_asks"),
                       deposit=horizon.funding(buy),withdraw=horizon.cashout(best) if best else None,
                       asknet=net(buy,int(ask*100)),model="stable500")
    if not discover(buy,int(ask*100)) and not qualified:
        return None
    at=max(page["at"],x["seen"],page["buy_at"] if checked else 0)
    nearby=ref.get("nearby")
    depth_text=f"本页 {nearby} 件" if nearby is not None else "未采到"
    lines=["【CSFloat→UU 价差】",f"时间 {clock(at,'%Y-%m-%d %H:%M:%S')} · 北京时间",
           "求购达标 · 已按磨损核算" if qualified and not no_wear else
           "求购达标 · 已核算" if qualified else "异动速报 · 待复核",
           LINE,ref["cn"],"原名 "+x["name"],
           f"CSFloat 在售 ¥{buy/100:.2f}（${x['usd']:.2f}）",
           f"UU 在售 ¥{ask:.2f} · 共 {page['stock']} 件",
           (f"UU 求购盘口最高 ¥{top/100:.2f} × {top_qty} 件（含条件单）" if top else "UU 求购未核实 · 价格和件数未知"),
           (f"该件匹配求购 ¥{best/100:.2f} × {qty} 件" if best else "无已核实的匹配价量"),
           f"挂牌价差 ¥{gap/100:.2f}｜{100*gap/buy:.2f}%（仅比较挂单，未扣费用）",
           f"CSFloat 最低价附近在售（+5% 内）{depth_text}",
           f"两边采样　CSF {clock(x['seen'],'%H:%M:%S')} · UU {clock(page['at'],'%H:%M:%S')}"+("（列表）" if listed else ""),
           ref.get("movement") or "UU 近30分钟无可用的持续异动确认",
           "UU 近5笔成交及180天笔数未核实"]
    if wear is not None:
        lines.append(f"CSFloat 该件磨损 {wear:.7f}")
    if checked:
        total=page.get("total")
        scope=f"求购已查 {len(page['orders'])}"+(f"/{total}" if total is not None else "")+" 笔"
        lines.append(scope+(f" · {unknown} 笔限制未核实" if unknown else ""))
    if qualified:
        lines.extend([LINE,f"【求购核算】{clock(page['buy_at'],'%H:%M:%S')}",
                      f"接近最高价的达标求购 {len(strong)} 笔，共 {sum(strong)} 件",
                      f"最高档每件估算剩 {margin/100:.2f} 元（{100*margin/buy:.2f}%）",
                      "交易保护 7 天，当前买盘可能撤单，未锁定利润。"])
    else:
        if bids:
            lines.extend([LINE,f"求购采样 {clock(page['buy_at'],'%H:%M:%S')}",
                          f"按匹配求购每件估算 {margin/100:+.2f} 元（{margin*100/buy:+.2f}%）",
                          f"符合价格条件 {len(strong)} 笔 {sum(strong)} 件，求购未达标。"])
        else:
            lines.append("已查范围内未找到匹配求购。" if checked else "求购未核实。")
        lines.append("挂牌差不代表利润。")
    lines.append(f"充值分摊 ¥{horizon.funding(buy)/100:.2f} · 集中提现约 1%"+
                 (f"（¥{horizon.cashout(best)/100:.2f}）" if best else ""))
    lines.extend(["未计购币溢价、链费和整批取整差额。",horizon.describe(horizon7,bool(best)),
                  f"购买链接（CSFloat） https://csfloat.com/item/{x['id']}",
                  "UU 在售参考 "+link(ref['template'])])
    return ("求购达标" if qualified else "挂单速报"),"\n".join(lines)


def matched(x,ref,page,normalized,no_wear):
    wear=x.get('wear')
    valid={}
    book={}
    unknown=0
    for raw in page.get("orders",[]):
        rec=raw if normalized else trial.order(raw,ref['template'])
        if not rec:
            continue
        oid,price,qty,band=rec
        if qty<=0 or oid in book or not oid:
            continue
        bid=int(Decimal(str(price))*100)
        if bid<=0:
            continue
        book[oid]=(bid,qty)
        if no_wear and not normalized:
            if any(raw.get(k) not in (None,[],"") for k in ("fadeText","specialStyle","purchaseLabelList","type")):
                continue
            if raw.get('typeId') not in (None,-1) or raw.get('abradeText') not in (None,"不限"):
                continue
        elif not isinstance(band,str) or not band:
            unknown+=1
            continue
        elif not depth(wear,[("磨损："+band,qty,price)]):
            continue
        valid[oid]=(bid,qty)
    return valid.values(),unknown,book.values()

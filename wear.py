"""同一款式和磨损档内，仅按明确的单件磨损条件汇总可见求购。"""
import re
from decimal import Decimal, InvalidOperation


def depth(wear, orders):
    """每条订单为（页面条件，数量，价格）。返回各价位通过磨损检查的件数。"""
    try:
        value = Decimal(str(wear))
    except InvalidOperation:
        return {}
    if not value.is_finite() or not 0 <= value <= 1:
        return {}

    result = {}
    for rule, count, price in orders:
        if rule != "磨损：不限":
            match = re.fullmatch(r"磨损：([01](?:\.\d+)?)-([01](?:\.\d+)?)", rule or "")
            if not match:
                continue
            low, high = map(Decimal, match.groups())
            # 页面未说明端点是否包含，不对临界值和带其他限制的单子作成交假设。
            if not 0 <= low < value < high <= 1:
                continue
        if count > 0 and price > 0:
            result[price] = result.get(price, 0) + count
    return dict(sorted(result.items(), reverse=True))

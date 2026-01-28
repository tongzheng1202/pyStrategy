from __future__ import annotations

from typing import Tuple, Literal, Protocol


class _HasLimitsAndQuotes(Protocol):
    bid_price1: float
    ask_price1: float
    lower_limit_price: float
    upper_limit_price: float


Side = Literal["buy", "sell"]


def get_valid_bid_ask(tick: _HasLimitsAndQuotes) -> Tuple[float, float]:
    """
    获取有效 bid/ask（无报价时用涨跌停替代）。
    - bid<=0 视为无买价：用跌停价替代
    - ask<=0 视为无卖价：用涨停价替代
    """
    bid = tick.bid_price1 if tick.bid_price1 > 0 else tick.lower_limit_price
    ask = tick.ask_price1 if tick.ask_price1 > 0 else tick.upper_limit_price
    return bid, ask


def queue_prices(tick: _HasLimitsAndQuotes, step: float) -> Tuple[float, float]:
    """
    排队价：
    - 买：若买1为0取跌停，否则 min(买1+1跳, 涨停)
    - 卖：若卖1为0取涨停，否则 max(卖1-1跳, 跌停)
    """
    q_buy = (
        tick.lower_limit_price
        if tick.bid_price1 == 0
        else min(tick.bid_price1 + step, tick.upper_limit_price)
    )
    q_sell = (
        tick.upper_limit_price
        if tick.ask_price1 == 0
        else max(tick.ask_price1 - step, tick.lower_limit_price)
    )
    return q_buy, q_sell


def mid_price(bid: float, ask: float, price_tick: float) -> float:
    """
    盘口中间价 (bid+ask)/2，取整到最接近的一个 price_tick。
    注意：round 在 .5 情况下是银行家舍入；对策略影响通常可接受。
    """
    if price_tick <= 0:
        return (bid + ask) / 2
    raw = (bid + ask) / 2
    return round(raw / price_tick) * price_tick


def clamp_price_for_side(
    price: float,
    side: Side,
    bid: float,
    ask: float,
    worst_price: float,
) -> float:
    """
    价格保护：保证价格不劣于 worst_price，且在 [bid, ask] 区间内。
    - buy：不得高于 worst_price（更贵=更差），且不得高于 ask，不得低于 bid
    - sell：不得低于 worst_price（更便宜=更差），且不得低于 bid，不得高于 ask
    """
    if side == "buy":
        price = min(price, ask, worst_price)
        price = max(price, bid)
        return price
    else:
        price = max(price, bid, worst_price)
        price = min(price, ask)
        return price


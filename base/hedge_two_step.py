from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Any, Literal, Tuple

from .quotes import mid_price, clamp_price_for_side, Side


@dataclass(frozen=True)
class HedgeOrder:
    leg_key: Literal["F", "C", "P"]
    direction: Side
    mid_price: float
    final_price: float
    volume: int


def should_requote(sent_tick_seq: int, current_tick_seq: int, requote_ticks: int = 1) -> bool:
    """
    中间价单发出后，经过 requote_ticks 个 tick 仍未成交完则改价。
    """
    if requote_ticks <= 0:
        return True
    return (current_tick_seq - sent_tick_seq) >= requote_ticks


def build_hedge_order(
    *,
    leg_key: Literal["F", "C", "P"],
    direction: Side,
    bid: float,
    ask: float,
    price_tick: float,
    worst_price: float,
    volume: int,
) -> HedgeOrder:
    """
    生成两段式对冲的第一段订单：
    - 先用盘口中间价（取整到 tick）
    - 再夹取到 [bid, ask]，且不劣于 worst_price（盈利计算用的对手价）
    """
    m = mid_price(bid, ask, price_tick)
    m = clamp_price_for_side(m, direction, bid, ask, worst_price)
    return HedgeOrder(
        leg_key=leg_key,
        direction=direction,
        mid_price=m,
        final_price=worst_price,
        volume=volume,
    )


def extract_worst_price(hedge_limits: Dict[str, Dict[str, Any]], leg_key: str) -> float | None:
    """
    从策略保存的 hedge_limits 中取 worst_price。不存在返回 None。
    """
    info = hedge_limits.get(leg_key) or {}
    wp = info.get("worst_price")
    return None if wp is None else float(wp)


def make_hedge_limits_for_trigger(
    *,
    f_bid_ask: Tuple[float, float],
    c_bid_ask: Tuple[float, float],
    p_bid_ask: Tuple[float, float],
    direction: Literal["positive", "reverse"],
) -> Dict[str, Dict[str, Any]]:
    """
    生成“盈利计算用的对手价”限制（非优先腿也使用对手价参与盈利计算）。
    """
    f_bid, f_ask = f_bid_ask
    c_bid, c_ask = c_bid_ask
    p_bid, p_ask = p_bid_ask

    if direction == "positive":
        return {
            "F": {"direction": "buy", "worst_price": f_ask},
            "C": {"direction": "sell", "worst_price": c_bid},
            "P": {"direction": "buy", "worst_price": p_ask},
        }
    else:
        return {
            "F": {"direction": "sell", "worst_price": f_bid},
            "C": {"direction": "buy", "worst_price": c_ask},
            "P": {"direction": "sell", "worst_price": p_bid},
        }


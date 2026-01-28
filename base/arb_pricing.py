from __future__ import annotations

from typing import Dict, Tuple, Literal


PriorityLeg = Literal["Future", "Call", "Put"]


def calc_parity_profits(
    priority_leg: PriorityLeg,
    f_bid_ask: Tuple[float, float],
    c_bid_ask: Tuple[float, float],
    p_bid_ask: Tuple[float, float],
    f_queue: Tuple[float, float],
    c_queue: Tuple[float, float],
    p_queue: Tuple[float, float],
    strike_price: float,
) -> Dict[str, float]:
    """
    期货-期权平价套利（3腿）利润计算。

    返回 keys：
    - pos_profit_taker / pos_profit_queue / pos_profit_passive
    - rev_profit_taker / rev_profit_queue / rev_profit_passive

    约定：
    - “Taker” 使用对手价（确保成交）
    - “Queue” 仅优先腿使用排队价（买：买1+1tick；卖：卖1-1tick），其余腿仍用对手价
    - “Passive” 仅优先腿使用被动价（买：买1；卖：卖1），其余腿仍用对手价
    """
    f_bid, f_ask = f_bid_ask
    c_bid, c_ask = c_bid_ask
    p_bid, p_ask = p_bid_ask
    f_q_buy, f_q_sell = f_queue
    c_q_buy, c_q_sell = c_queue
    p_q_buy, p_q_sell = p_queue

    # 通用表达式：
    # 正向： (C_bid - P_ask + K) - F_ask
    # 反向： F_bid - (C_ask - P_bid + K)
    if priority_leg == "Future":
        # 正向：买F, 卖C, 买P
        pos_profit_taker = (c_bid - p_ask + strike_price) - f_ask
        pos_profit_queue = (c_bid - p_ask + strike_price) - f_q_buy
        pos_profit_passive = (c_bid - p_ask + strike_price) - f_bid

        # 反向：卖F, 买C, 卖P
        rev_profit_taker = f_bid - (c_ask - p_bid + strike_price)
        rev_profit_queue = f_q_sell - (c_ask - p_bid + strike_price)
        rev_profit_passive = f_ask - (c_ask - p_bid + strike_price)

    elif priority_leg == "Call":
        # 正向：卖C, 买F, 买P
        pos_profit_taker = (c_bid - p_ask + strike_price) - f_ask
        pos_profit_queue = (c_q_sell - p_ask + strike_price) - f_ask
        pos_profit_passive = (c_ask - p_ask + strike_price) - f_ask

        # 反向：买C, 卖F, 卖P
        rev_profit_taker = f_bid - (c_ask - p_bid + strike_price)
        rev_profit_queue = f_bid - (c_q_buy - p_bid + strike_price)
        rev_profit_passive = f_bid - (c_bid - p_bid + strike_price)

    else:  # Put
        # 正向：买P, 买F, 卖C
        pos_profit_taker = (c_bid - p_ask + strike_price) - f_ask
        pos_profit_queue = (c_bid - p_q_buy + strike_price) - f_ask
        pos_profit_passive = (c_bid - p_bid + strike_price) - f_ask

        # 反向：卖P, 卖F, 买C
        rev_profit_taker = f_bid - (c_ask - p_bid + strike_price)
        rev_profit_queue = f_bid - (c_ask - p_q_sell + strike_price)
        rev_profit_passive = f_bid - (c_ask - p_ask + strike_price)

    return {
        "pos_profit_taker": float(pos_profit_taker),
        "pos_profit_queue": float(pos_profit_queue),
        "pos_profit_passive": float(pos_profit_passive),
        "rev_profit_taker": float(rev_profit_taker),
        "rev_profit_queue": float(rev_profit_queue),
        "rev_profit_passive": float(rev_profit_passive),
    }


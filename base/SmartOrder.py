from typing import Any
from pythongo.base import BaseStrategy
from pythongo.const import OrderDirectionEnum

def smart_order(
    strategy: BaseStrategy,
    exchange: str,
    instrument_id: str,
    order_direction: str,
    price: float,
    volume: int,
    **kwargs
) -> int:
    """
    智能报单函数：自动判断开仓或平仓
    
    逻辑：
    - 如果是 buy：检查是否有 short 持仓，有则平仓，无则开仓
    - 如果是 sell：检查是否有 long 持仓，有则平仓，无则开仓
    
    Args:
        strategy: 策略实例 (self)
        exchange: 交易所
        instrument_id: 合约代码
        order_direction: 报单方向 ('buy' 或 'sell')
        price: 价格
        volume: 手数
        **kwargs: 透传给底层报单函数的其他参数 (如 investor, hedgeflag, order_type, memo 等)
        
    Returns:
        int: 报单编号 (order_id)，失败返回 -1
    """
    try:
        direction_upper = order_direction.upper()
        
        # 1. 过滤 get_position 支持的参数
        pos_kwargs = {k: v for k, v in kwargs.items() if k in ['hedgeflag', 'investor']}
        
        # 获取当前合约的持仓信息
        pos_obj = strategy.get_position(
            instrument_id=instrument_id,
            simple=True,
            **pos_kwargs
        )
        
        # 2. 获取反向持仓信息
        match_direction = OrderDirectionEnum[direction_upper].match_direction
        target_pos = pos_obj.get_single_position(match_direction)
        
        # 可平仓总量 = 昨可用 + 今可用
        available_to_close = target_pos.td_close_available + target_pos.yd_close_available
        
        # 3. 过滤报单函数支持的参数
        order_kwargs = {k: v for k, v in kwargs.items() if k in ['investor', 'hedgeflag', 'order_type', 'memo', 'shfe_close_first', 'market']}

        # 4. 自动判断执行逻辑
        if available_to_close > 0:
            res = strategy.auto_close_position(
                exchange=exchange,
                instrument_id=instrument_id,
                order_direction=order_direction,
                price=price,
                volume=volume,
                **order_kwargs
            )
            return res if res is not None else -1
        else:
            return strategy.send_order(
                exchange=exchange,
                instrument_id=instrument_id,
                order_direction=order_direction,
                price=price,
                volume=volume,
                **order_kwargs
            )
    except Exception as e:
        strategy.output(f"[智能报单错误] {instrument_id}: {e}")
        return -1

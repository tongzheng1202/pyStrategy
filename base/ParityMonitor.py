from typing import Dict
from pythongo.classdef import TickData, InstrumentData

class ParityMonitor:
    """监控模块：负责期权合成价格的实时计算"""
    def __init__(self, strategy):
        self.strategy = strategy
        self.tick_data_dict: Dict[str, TickData] = {}
        self.option_pairs: Dict[float, Dict[str, InstrumentData]] = {}

    def clear(self):
        """清理缓存数据"""
        self.tick_data_dict.clear()
        self.option_pairs.clear()

    def update_tick(self, tick: TickData):
        """更新行情缓存"""
        self.tick_data_dict[tick.instrument_id] = tick

    def get_syn_data(self, strike: float) -> dict:
        """根据行权价计算最新的合成买卖价格"""
        pair = self.option_pairs.get(strike)
        if not pair: return None
        
        c_tick = self.tick_data_dict.get(pair['C'].instrument_id)
        p_tick = self.tick_data_dict.get(pair['P'].instrument_id)
        
        if not c_tick or not p_tick: return None

        # 价格处理：无报价取涨跌停（提高触发灵敏度）
        c_bid = c_tick.bid_price1 if c_tick.bid_price1 > 0 else c_tick.lower_limit_price
        c_ask = c_tick.ask_price1 if c_tick.ask_price1 > 0 else c_tick.upper_limit_price
        p_bid = p_tick.bid_price1 if p_tick.bid_price1 > 0 else p_tick.lower_limit_price
        p_ask = p_tick.ask_price1 if p_tick.ask_price1 > 0 else p_tick.upper_limit_price

        return {
            "syn_long": round(c_ask - p_bid + strike, 2),   # 合成买入价 (用于反向套利成本)
            "syn_short": round(c_bid - p_ask + strike, 2),  # 合成卖出价 (用于正向套利价值)
            "c_ticks": (c_bid, c_ask),
            "p_ticks": (p_bid, p_ask)
        }


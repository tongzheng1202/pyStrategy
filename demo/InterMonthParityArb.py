from typing import Literal, List
from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import OrderData, TickData, TradeData, InstrumentData
from base.ParityMonitor import ParityMonitor
from base.ArbExecutor import ArbExecutor
from base.exchange_resolver import resolve_exchange


class Params(BaseParams):
    """跨月套利参数"""
    underlying_a: str = Field(default="m2605", title="监控标的(A月)-用于计算")
    underlying_b: str = Field(default="m2609", title="对冲标的(B月)-用于下单")
    exchange: str = Field(default="", title="交易所代码(可留空自动识别)")
    investor: str = Field(default="15611548809", title="资金账号")
    order_volume: int = Field(default=1, title="每腿报单手数")
    arbitrage_threshold: float = Field(default=5.0, title="触发阈值(元)")
    order_method: Literal["open", "auto"] = Field(default="auto", title="报单模式")
    order_count: int = Field(default=1, title="总报单组数限制")


class State(BaseState):
    """跨月套利状态"""
    total_groups_sent: int = Field(default=0, title="已发组数")
    total_arbitrage_done: int = Field(default=0, title="成交组数")
    monitored_strikes_count: int = Field(default=0, title="监控期权组数")
    best_spread_arb: str = Field(default="", title="A月内最优机会(K|Sa-Fa)")


class InterMonthParityArb(BaseStrategy):
    """跨月期权平价套利策略：监控 A 月内部平价偏离，使用 B 月期货对冲执行"""

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        
        # 初始化子模块
        self.monitor = ParityMonitor(self)
        self.executor = ArbExecutor(self)

    def on_start(self) -> None:
        """启动逻辑：订阅 A 月期权和 B 月期货行情"""
        super().on_start()
        self.monitor.clear()
        self.executor.clear()
        self.state_map.total_groups_sent = 0
        self.state_map.total_arbitrage_done = 0
        
        if not self.params_map.investor:
            self.output("!! 错误：请设置资金账号")
            self.pause_strategy()
            return

        # 自动识别交易所（可选）
        if not self.params_map.exchange:
            try:
                self.params_map.exchange = resolve_exchange(self, self.params_map.underlying_a)
                self.output(f"自动识别交易所：{self.params_map.underlying_a} -> {self.params_map.exchange}")
            except Exception as e:
                self.output(f"错误：自动识别交易所失败：{e}")
                return

        # 1. 获取 A 月标的信息，用于搜索期权
        underlying_a_info = self.get_instrument_data(self.params_map.exchange, self.params_map.underlying_a)
        if not underlying_a_info:
            self.output(f"错误：无法获取 A 月标的 {self.params_map.underlying_a} 信息")
            return

        # 2. 订阅 A 月期货(监控用) 和 B 月期货(下单用) 行情
        self.sub_market_data(self.params_map.exchange, self.params_map.underlying_a)
        self.sub_market_data(self.params_map.exchange, self.params_map.underlying_b)

        # 3. 搜索并订阅 A 月的所有期权
        from pythongo import infini
        try:
            raw_list = infini.get_instruments_by_product(self.params_map.exchange, underlying_a_info.product_id)
        except Exception as e:
            self.output(f"拉取列表失败: {e}")
            return
        
        for item in raw_list:
            if item.get("ProductClass") in ["2", "8", "h"] and item.get("UnderlyingInstrID") == self.params_map.underlying_a:
                opt = InstrumentData(item)
                k = opt.strike_price
                if k not in self.monitor.option_pairs: 
                    self.monitor.option_pairs[k] = {'C': None, 'P': None}
                if opt.options_type == "CALL": 
                    self.monitor.option_pairs[k]['C'] = opt
                elif opt.options_type == "PUT": 
                    self.monitor.option_pairs[k]['P'] = opt
                self.sub_market_data(opt.exchange, opt.instrument_id)

        self.monitor.option_pairs = {k: v for k, v in self.monitor.option_pairs.items() if v['C'] and v['P']}
        self.state_map.monitored_strikes_count = len(self.monitor.option_pairs)
        self.output(f"跨月套利启动：监控 {self.params_map.underlying_a} 内部偏离，使用 {self.params_map.underlying_b} 对冲。")

    def on_tick(self, tick: TickData) -> None:
        """主调度逻辑：一跳行情只取一个最优机会，防止并发多报"""
        # 1. 严格检查总量限制（顶部拦截）
        if self.state_map.total_groups_sent >= self.params_map.order_count:
            return

        self.monitor.update_tick(tick)
        
        f_tick_a = self.monitor.tick_data_dict.get(self.params_map.underlying_a)
        f_tick_b = self.monitor.tick_data_dict.get(self.params_map.underlying_b)
        
        if not f_tick_a or f_tick_a.bid_price1 <= 0 or f_tick_a.ask_price1 <= 0: return
        if not f_tick_b or f_tick_b.bid_price1 <= 0 or f_tick_b.ask_price1 <= 0: return

        # 临时存储本轮 Tick 发现的最优机会
        best_pos_k, best_pos_diff, best_pos_sd = None, -999.0, None
        best_rev_k, best_rev_diff, best_rev_sd = None, -999.0, None

        # --- 第一步：扫描全市场，找出当前唯一的最佳机会 ---
        for k in self.monitor.option_pairs.keys():
            s_d = self.monitor.get_syn_data(k)
            if not s_d: continue

            pos_diff = round(s_d["syn_short"] - f_tick_a.ask_price1, 2)
            rev_diff = round(f_tick_a.bid_price1 - s_d["syn_long"], 2)

            # 寻找最优正向
            if pos_diff > best_pos_diff:
                best_pos_diff = pos_diff
                best_pos_k = k
                best_pos_sd = s_d

            # 寻找最优反向
            if rev_diff > best_rev_diff:
                best_rev_diff = rev_diff
                best_rev_k = k
                best_rev_sd = s_d

        # 更新状态栏显示（显示全场最优的偏离度）
        current_best_diff = max(best_pos_diff, best_rev_diff)
        current_best_k = best_pos_k if best_pos_diff >= best_rev_diff else best_rev_k
        if current_best_k:
            self.state_map.best_spread_arb = f"K:{int(current_best_k)} | A-Inner:{current_best_diff:.1f}"
        
        # --- 第二步：只针对“最佳”机会进行唯一触发判定 ---
        # 如果当前已经有正在处理的订单组，直接返回（并发保护）
        if self.executor.active_order_groups:
            self.update_status_bar()
            return

        # 优先触发价差更大的方向
        if best_pos_diff >= best_rev_diff:
            if best_pos_diff >= self.params_map.arbitrage_threshold:
                if self.state_map.total_groups_sent < self.params_map.order_count:
                    if self.executor.execute_3leg(best_pos_k, "positive", f_tick_b, best_pos_sd, self.monitor.option_pairs):
                        self.state_map.total_groups_sent += 1
                        self.output(f">>> [第{self.state_map.total_groups_sent}组] 触发最优正向：K={int(best_pos_k)}, 价差={best_pos_diff}")
        else:
            if best_rev_diff >= self.params_map.arbitrage_threshold:
                if self.state_map.total_groups_sent < self.params_map.order_count:
                    if self.executor.execute_3leg(best_rev_k, "reverse", f_tick_b, best_rev_sd, self.monitor.option_pairs):
                        self.state_map.total_groups_sent += 1
                        self.output(f">>> [第{self.state_map.total_groups_sent}组] 触发最优反向：K={int(best_rev_k)}, 价差={best_rev_diff}")

        self.update_status_bar()

    def on_order(self, order: OrderData) -> None:
        super().on_order(order)
        oid = order.order_id
        # 只要 B 月期货成交，计入总数
        if order.status in ["全部成交", "全成"] and order.instrument_id == self.params_map.underlying_b:
            self.state_map.total_arbitrage_done += 1
        
        # 维护活跃组
        if order.status in ["全部成交", "全成", "已撤销", "撤单", "废单", "错单", "部成部撤"]:
            self.executor.order_details.pop(oid, None)
            for k, group in list(self.executor.active_order_groups.items()):
                if oid in group:
                    group.remove(oid)
                    if not group: del self.executor.active_order_groups[k]
            
            if self.state_map.total_groups_sent >= self.params_map.order_count and not self.executor.active_order_groups:
                self.pause_strategy()

    def on_stop(self) -> None:
        super().on_stop()
        self.executor.cancel_all()
        # 取消所有涉及合约的行情订阅
        self.unsub_market_data(self.params_map.exchange, self.params_map.underlying_a)
        self.unsub_market_data(self.params_map.exchange, self.params_map.underlying_b)
        for pair in self.monitor.option_pairs.values():
            self.unsub_market_data(self.params_map.exchange, pair['C'].instrument_id)
            self.unsub_market_data(self.params_map.exchange, pair['P'].instrument_id)
        self.output("跨月替代套利停止并清理订阅。")

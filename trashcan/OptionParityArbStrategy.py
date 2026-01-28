from typing import Literal, List
from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import OrderData, TickData, TradeData, InstrumentData
from base.ParityMonitor import ParityMonitor
from base.ArbExecutor import ArbExecutor
from base.exchange_resolver import resolve_exchange


class Params(BaseParams):
    """参数映射模型"""
    underlying_id: str = Field(default="m2605", title="标的期货代码")
    exchange: str = Field(default="", title="交易所代码(可留空自动识别)")
    investor: str = Field(default="15611548809", title="资金账号")
    order_volume: int = Field(default=1, title="每腿报单手数")
    arbitrage_threshold: float = Field(default=5.0, title="触发阈值(元)")
    order_method: Literal["open", "auto"] = Field(default="auto", title="报单模式")
    order_count: int = Field(default=1, title="总报单组数限制")
    # 套利模式选择：三腿(期货期权)、四腿(跨行权价) 或 两者同时开启
    arb_mode: Literal["3-Leg", "4-Leg", "Both"] = Field(default="Both", title="套利模式选择")


class State(BaseState):
    """状态映射模型"""
    total_groups_sent: int = Field(default=0, title="已发组数")
    total_arbitrage_done: int = Field(default=0, title="成交组数")
    monitored_strikes_count: int = Field(default=0, title="监控数量")
    best_pos_arb: str = Field(default="", title="最优正向(K|S|D)")
    best_rev_arb: str = Field(default="", title="最优反向(K|B|D)")
    best_box_arb: str = Field(default="", title="最优合成套利(S|L|D)")


class OptionParityArbStrategy(BaseStrategy):
    """模块化期权平价套利策略：增加并发保护与全局最优筛选"""

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        
        # 初始化子模块
        self.monitor = ParityMonitor(self)
        self.executor = ArbExecutor(self)

    def on_start(self) -> None:
        """策略启动：执行清理并重新订阅行情"""
        super().on_start()
        # 清理状态
        self.monitor.clear()
        self.executor.clear()
        self.state_map.total_groups_sent = 0
        self.state_map.total_arbitrage_done = 0
        
        if not self.params_map.investor:
            self.output("!! 错误：请先在参数面板设置资金账号")
            self.pause_strategy()
            return

        # 自动识别交易所（可选）
        if not self.params_map.exchange:
            try:
                self.params_map.exchange = resolve_exchange(self, self.params_map.underlying_id)
                self.output(f"自动识别交易所：{self.params_map.underlying_id} -> {self.params_map.exchange}")
            except Exception as e:
                self.output(f"错误：自动识别交易所失败：{e}")
                return

        underlying_info = self.get_instrument_data(self.params_map.exchange, self.params_map.underlying_id)
        if not underlying_info:
            self.output(f"错误：无法获取标的合约 {self.params_map.underlying_id} 信息")
            return

        # 订阅标的行情
        self.sub_market_data(self.params_map.exchange, self.params_map.underlying_id)

        # 搜索并订阅期权
        from pythongo import infini
        try:
            raw_list = infini.get_instruments_by_product(self.params_map.exchange, underlying_info.product_id)
        except Exception as e:
            self.output(f"拉取合约列表失败: {e}")
            return
        
        for item in raw_list:
            if item.get("ProductClass") in ["2", "8", "h"] and item.get("UnderlyingInstrID") == self.params_map.underlying_id:
                opt = InstrumentData(item)
                k = opt.strike_price
                if k not in self.monitor.option_pairs: self.monitor.option_pairs[k] = {'C': None, 'P': None}
                if opt.options_type == "CALL": self.monitor.option_pairs[k]['C'] = opt
                elif opt.options_type == "PUT": self.monitor.option_pairs[k]['P'] = opt
                self.sub_market_data(opt.exchange, opt.instrument_id)

        self.monitor.option_pairs = {k: v for k, v in self.monitor.option_pairs.items() if v['C'] and v['P']}
        self.state_map.monitored_strikes_count = len(self.monitor.option_pairs)
        self.output(f"策略就绪：监控 {len(self.monitor.option_pairs)} 组期权。")

    def on_tick(self, tick: TickData) -> None:
        """主调度逻辑：一跳行情只取一个最优机会，防止并发多报"""
        if self.state_map.total_groups_sent >= self.params_map.order_count: return

        self.monitor.update_tick(tick)
        f_tick = self.monitor.tick_data_dict.get(self.params_map.underlying_id)
        if not f_tick or f_tick.bid_price1 <= 0 or f_tick.ask_price1 <= 0: return

        # 1. 扫描所有行权价，寻找最优 3 腿和 4 腿机会
        best_3l_k, best_3l_dir, best_3l_diff, best_3l_sd = None, "", -999.0, None
        syn_results = {}

        for k in self.monitor.option_pairs.keys():
            s_d = self.monitor.get_syn_data(k)
            if not s_d: continue
            syn_results[k] = s_d

            # 三腿计算
            pos_diff = round(s_d["syn_short"] - f_tick.ask_price1, 2)
            rev_diff = round(f_tick.bid_price1 - s_d["syn_long"], 2)

            if pos_diff > best_3l_diff: best_3l_k, best_3l_dir, best_3l_diff, best_3l_sd = k, "positive", pos_diff, s_d
            if rev_diff > best_3l_diff: best_3l_k, best_3l_dir, best_3l_diff, best_3l_sd = k, "reverse", rev_diff, s_d

        # 2. 计算最优 4 腿机会
        best_4l_ks, best_4l_kl, best_4l_diff = None, None, -999.0
        if len(syn_results) >= 2:
            k_s = max(syn_results, key=lambda x: syn_results[x]["syn_short"])
            k_l = min(syn_results, key=lambda x: syn_results[x]["syn_long"])
            best_4l_diff = round(syn_results[k_s]["syn_short"] - syn_results[k_l]["syn_long"], 2)
            best_4l_ks, best_4l_kl = k_s, k_l

        # 更新显示
        if best_3l_dir == "positive": self.state_map.best_pos_arb = f"K:{int(best_3l_k)}|S:{best_3l_sd['syn_short']}|D:{best_3l_diff}"
        if best_3l_dir == "reverse": self.state_map.best_rev_arb = f"K:{int(best_3l_k)}|B:{best_3l_sd['syn_long']}|D:{best_3l_diff}"
        if best_4l_ks: self.state_map.best_box_arb = f"S:{int(best_4l_ks)}|L:{int(best_4l_kl)}|D:{best_4l_diff}"

        # 3. 唯一触发逻辑 (并发保护)
        if self.executor.active_order_groups: 
            self.update_status_bar()
            return

        # 比较 3 腿和 4 腿哪个利润更高
        if self.params_map.arb_mode in ["3-Leg", "Both"] and best_3l_diff >= best_4l_diff:
            if best_3l_diff >= self.params_map.arbitrage_threshold:
                if self.state_map.total_groups_sent < self.params_map.order_count:
                    if self.executor.execute_3leg(best_3l_k, best_3l_dir, f_tick, best_3l_sd, self.monitor.option_pairs):
                        self.state_map.total_groups_sent += 1
                        self.output(f">>> [第{self.state_map.total_groups_sent}组] 触发最优 3 腿套利: K={int(best_3l_k)}, 价差={best_3l_diff}")
        
        elif self.params_map.arb_mode in ["4-Leg", "Both"]:
            if best_4l_diff >= self.params_map.arbitrage_threshold and best_4l_ks != best_4l_kl:
                if self.state_map.total_groups_sent < self.params_map.order_count:
                    if self.executor.execute_4leg(best_4l_ks, best_4l_kl, syn_results, self.monitor.option_pairs):
                        self.state_map.total_groups_sent += 1
                        self.output(f">>> [第{self.state_map.total_groups_sent}组] 触发最优 4 腿套利: S:{int(best_4l_ks)} L:{int(best_4l_kl)} 价差={best_4l_diff}")

        self.update_status_bar()

    def on_order(self, order: OrderData) -> None:
        super().on_order(order)
        oid = order.order_id
        if order.status in ["全部成交", "全成"] and order.instrument_id == self.params_map.underlying_id:
            self.state_map.total_arbitrage_done += 1
        
        if order.status in ["全部成交", "全成", "已撤销", "撤单", "废单", "错单", "部成部撤"]:
            self.executor.order_details.pop(oid, None)
            for k, group in list(self.executor.active_order_groups.items()):
                if oid in group:
                    group.remove(oid)
                    if not group: del self.executor.active_order_groups[k]
            
            if self.state_map.total_groups_sent >= self.params_map.order_count and not self.executor.active_order_groups:
                self.output("=== 预设任务全部完成，策略自动停止 ===")
                self.pause_strategy()

    def on_stop(self) -> None:
        super().on_stop()
        self.executor.cancel_all()
        self.unsub_market_data(self.params_map.exchange, self.params_map.underlying_id)
        for pair in self.monitor.option_pairs.values():
            self.unsub_market_data(self.params_map.exchange, pair['C'].instrument_id)
            self.unsub_market_data(self.params_map.exchange, pair['P'].instrument_id)
        self.output("策略已停止并清理订阅。")

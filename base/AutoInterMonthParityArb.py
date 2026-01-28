from typing import Literal, List
import json
import os
from datetime import datetime
from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import OrderData, TickData, TradeData, InstrumentData
from base.ParityMonitor import ParityMonitor
from base.ArbExecutor import ArbExecutor
from base.exchange_resolver import resolve_exchange
from pythongo.utils import Scheduler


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

    # 触发器模式：来自 Monitor 的跨月对冲三腿机会（kind=IMON_3LEG）
    trigger_enable: bool = Field(default=False, title="触发器模式(来自Monitor)")
    trigger_file: str = Field(default="monitor_output/triggers.jsonl", title="触发器文件(相对pyStrategy)")
    trigger_poll_s: float = Field(default=0.25, title="触发器轮询间隔(s)")
    trigger_min_edge_ticks: float = Field(default=0.0, title="最小edge(tick)")


class State(BaseState):
    """跨月套利状态"""
    total_groups_sent: int = Field(default=0, title="已发组数")
    total_arbitrage_done: int = Field(default=0, title="成交组数")
    monitored_strikes_count: int = Field(default=0, title="监控期权组数")
    best_spread_arb: str = Field(default="", title="A月内最优机会(K|Sa-Fa)")


class AutoInterMonthParityArb(BaseStrategy):
    """跨月期权平价套利策略：监控 A 月内部平价偏离，使用 B 月期货对冲执行"""

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        
        # 初始化子模块
        self.monitor = ParityMonitor(self)
        self.executor = ArbExecutor(self)

        # 触发器监听
        self._trigger_sched = Scheduler(scheduler_name=f"autointermonth_trigger_{id(self)}")
        self._trigger_job_id = "autointermonth_trigger_poll"
        self._trigger_offset: int = 0
        self._trigger_path: str = ""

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

        if self.params_map.trigger_enable:
            self._start_trigger_listener()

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

        try:
            self._trigger_sched.remove(self._trigger_job_id)
        except Exception:
            pass
        try:
            self._trigger_sched.stop()
        except Exception:
            pass

    def _start_trigger_listener(self) -> None:
        pystrategy_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        rel = (self.params_map.trigger_file or "").strip()
        self._trigger_path = os.path.join(pystrategy_dir, rel) if rel else ""
        self._trigger_offset = 0

        self._trigger_sched.start()
        self._trigger_sched.add_job(
            func=self._poll_trigger_file,
            trigger="interval",
            id=self._trigger_job_id,
            seconds=float(self.params_map.trigger_poll_s or 0.25),
            next_run_time=datetime.now(),
        )
        self.output(f"[Trigger] AutoInterMonthParityArb 已启用：{self._trigger_path}")

    def _poll_trigger_file(self) -> None:
        if not self._trigger_path or (not os.path.exists(self._trigger_path)):
            return
        try:
            with open(self._trigger_path, "r", encoding="utf-8") as f:
                f.seek(self._trigger_offset)
                lines = f.readlines()
                self._trigger_offset = f.tell()
        except Exception:
            return

        best = None
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                j = json.loads(ln)
            except Exception:
                continue
            if j.get("kind") != "IMON_3LEG":
                continue
            ex = str(j.get("exchange", "") or "")
            ua = str(j.get("underlying_a", "") or "")
            ub = str(j.get("underlying_b", "") or "")
            strike = j.get("strike", None)
            direction = str(j.get("direction", "") or "")
            edge_ticks = float(j.get("edge_ticks", 0.0) or 0.0)
            if not ex or not ua or not ub or strike is None:
                continue
            if direction not in {"positive", "reverse"}:
                continue
            if edge_ticks < float(self.params_map.trigger_min_edge_ticks or 0.0):
                continue
            if best is None or edge_ticks > float(best.get("edge_ticks", 0.0) or 0.0):
                best = j

        if not best:
            return

        # 并发保护：已有活跃组则不抢占
        if self.executor.active_order_groups:
            return
        if self.state_map.total_groups_sent >= self.params_map.order_count:
            return

        self._apply_trigger(best)

    def _apply_trigger(self, trig: dict) -> None:
        ex = str(trig.get("exchange", "") or "")
        ua = str(trig.get("underlying_a", "") or "")
        ub = str(trig.get("underlying_b", "") or "")
        strike = float(trig.get("strike"))
        edge = float(trig.get("edge", 0.0) or 0.0)
        edge_ticks = float(trig.get("edge_ticks", 0.0) or 0.0)

        # 先取消旧订阅（避免反复触发导致订阅堆积）
        try:
            old_ex = self.params_map.exchange
            old_a = self.params_map.underlying_a
            old_b = self.params_map.underlying_b
            if old_ex and old_a:
                self.unsub_market_data(old_ex, old_a)
            if old_ex and old_b:
                self.unsub_market_data(old_ex, old_b)
            for pair in self.monitor.option_pairs.values():
                try:
                    self.unsub_market_data(pair["C"].exchange, pair["C"].instrument_id)
                    self.unsub_market_data(pair["P"].exchange, pair["P"].instrument_id)
                except Exception:
                    pass
        except Exception:
            pass

        self.params_map.exchange = ex
        self.params_map.underlying_a = ua
        self.params_map.underlying_b = ub
        # 该策略的阈值单位是“价格(元)”，触发器同时提供 edge(价格) 与 edge_ticks
        self.params_map.arbitrage_threshold = max(0.0, edge)

        self.output(f"[Trigger] AutoInterMonthParityArb 切换：{ex} A={ua} B={ub} K={strike} edge={edge_ticks:.2f}tick")
        # 重新构建订阅（避免递归调用 on_start 导致重复启动 scheduler）
        try:
            self._reload_universe_for_new_params()
        except Exception as e:
            self.output(f"!! Trigger 应用失败：{e}")

    def _reload_universe_for_new_params(self) -> None:
        """触发器切换参数后，重新订阅 A/B 与 A 月期权（不触发 trigger listener 的重复启动）。"""
        self.monitor.clear()
        self.executor.clear()
        self.state_map.total_groups_sent = 0
        self.state_map.total_arbitrage_done = 0

        if not self.params_map.exchange:
            self.params_map.exchange = resolve_exchange(self, self.params_map.underlying_a)

        # 1) 获取 A 月标的信息，用于搜索期权
        underlying_a_info = self.get_instrument_data(self.params_map.exchange, self.params_map.underlying_a)
        if not underlying_a_info:
            raise RuntimeError(f"无法获取 A 月标的 {self.params_map.underlying_a} 信息")

        # 2) 订阅 A 月期货(监控) 和 B 月期货(对冲)
        self.sub_market_data(self.params_map.exchange, self.params_map.underlying_a)
        self.sub_market_data(self.params_map.exchange, self.params_map.underlying_b)

        # 3) 搜索并订阅 A 月所有期权
        from pythongo import infini
        raw_list = infini.get_instruments_by_product(self.params_map.exchange, underlying_a_info.product_id)
        for item in raw_list:
            if item.get("ProductClass") in ["2", "8", "h"] and item.get("UnderlyingInstrID") == self.params_map.underlying_a:
                opt = InstrumentData(item)
                k = opt.strike_price
                if k not in self.monitor.option_pairs:
                    self.monitor.option_pairs[k] = {"C": None, "P": None}
                if opt.options_type == "CALL":
                    self.monitor.option_pairs[k]["C"] = opt
                elif opt.options_type == "PUT":
                    self.monitor.option_pairs[k]["P"] = opt
                self.sub_market_data(opt.exchange, opt.instrument_id)

        self.monitor.option_pairs = {k: v for k, v in self.monitor.option_pairs.items() if v["C"] and v["P"]}
        self.state_map.monitored_strikes_count = len(self.monitor.option_pairs)

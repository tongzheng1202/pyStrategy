from typing import Literal, Dict, Any
import json
import os
import time
from datetime import datetime
from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import OrderData, TickData, TradeData, InstrumentData
from base.SmartOrder import smart_order
from pythongo import infini
from base.quotes import get_valid_bid_ask, queue_prices
from base.arb_pricing import calc_parity_profits
from base.order_group import init_group_state, is_group_hedged, update_priority_fill, update_hedge_fill
from base.hedge_two_step import make_hedge_limits_for_trigger, build_hedge_order, should_requote, extract_worst_price
from base.exchange_resolver import resolve_exchange
from pythongo.utils import Scheduler

# CFFEX：期货品种ID与期权品种ID通常不同（IF->IO, IH->HO, IM->MO）
_CFFEX_FUT_TO_OPT_PRODUCT: dict[str, str] = {"IF": "IO", "IH": "HO", "IM": "MO"}

class Params(BaseParams):
    """参数映射模型"""
    instrument_id: str = Field(default="au2602", title="标的期货代码")
    strike_price: float = Field(default=1040, title="行权价K")
    expected_profit: float = Field(default="", title="期望收益(tick)")
    order_volume: int = Field(default=1, title="报单手数")
    order_count: int = Field(default=1, title="总报单组数限制")
    order_method: Literal["open", "auto"] = Field(default="auto", title="报单模式")
    hedge_chase: bool = Field(default=False, title="对冲腿是否追单")

    # 触发器模式：来自 Monitor 的三腿机会
    trigger_enable: bool = Field(default=False, title="触发器模式(来自Monitor)")
    trigger_file: str = Field(default="monitor_output/triggers.jsonl", title="触发器文件(相对pyStrategy)")
    trigger_poll_s: float = Field(default=0.25, title="触发器轮询间隔(s)")
    trigger_min_edge_ticks: float = Field(default=0.0, title="最小edge(tick)")

class State(BaseState):
    """状态映射模型"""
    total_orders_sent: int = Field(default=0, title="已完成组数")
    pos_profit: float = Field(default=0.0, title="当前正向套利利润")
    rev_profit: float = Field(default=0.0, title="当前反向套利利润")
    current_priority: str = Field(default="", title="当前优先腿(最大价差)")
    status_msg: str = Field(default="等待初始化", title="状态描述")

class AutoTripleArb(BaseStrategy):
    """
    期权平价套利策略 (优先腿排队报单版)
    逻辑：
    1. 计算 3 腿套利价差（优先腿以排队价计算）。
    2. 当价差满足期望收益时，优先腿发送挂单。
    3. 优先腿成交后，立即对冲另外两腿。
    """

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        
        # 缓存数据
        self.tick_data_dict: Dict[str, TickData] = {}
        self.instruments: Dict[str, InstrumentData] = {} # {'F': ..., 'C': ..., 'P': ...}
        
        # 状态控制
        self.is_running = False
        self.remaining_volume = 0  # 当前套利组剩余待成交手数
        
        # 订单追踪
        self.active_order_ids: set[int] = set()
        self.active_priority_order_id: int | None = None
        self.order_group_status: Dict[int, Dict[str, Any]] = {} # {priority_oid: status}
        self.order_to_group: Dict[int, int] = {} # {order_id: priority_oid} 映射所有订单到所属组

        # 成交回报可能滞后于报单终态回报：组完成后保留映射，等待 on_trade 补齐再结算
        self._pending_profit_groups: set[int] = set()
        # 允许后手腿长时间挂单成交（例如 3 分钟）后仍能回填均价并输出实际利润
        self._profit_wait_timeout_s: float = 180.0

        # 用于“一个 tick 未成交后再改价”的计数器（tick 推送驱动）
        self._tick_seq: int = 0

        # 交易所解析结果（静默）：不在 Params 展示，不在控制台输出（仅失败时报错）
        self._exchange: str = ""
        self._last_resolved_inst: str = ""

        # 触发器监听
        self._trigger_sched = Scheduler(scheduler_name=f"autotriplearb_trigger_{id(self)}")
        self._trigger_job_id = "autotriplearb_trigger_poll"
        self._trigger_offset: int = 0
        self._trigger_path: str = ""

    def _leg_key_from_inst_id(self, inst_id: str) -> str:
        """根据合约代码映射到腿标识：F/C/P，未知返回空串。"""
        try:
            if inst_id == self.instruments["F"].instrument_id:
                return "F"
            if inst_id == self.instruments["C"].instrument_id:
                return "C"
            if inst_id == self.instruments["P"].instrument_id:
                return "P"
        except Exception:
            return ""
        return ""

    def on_init(self) -> None:
        """
        初始化完成但未启动时也保持监控刷新：
        - 解析标的+期权腿并订阅行情
        - on_tick 可持续刷新 State（不触发下单）
        """
        super().on_init()
        self.trading = False
        self.is_running = False
        self._ensure_instruments_and_subscribe(monitor_only=True)

    def on_start(self) -> None:
        # 启动交易：不调用父类 on_start（避免默认订阅全市场）
        self.trading = True
        self.is_running = True

        # 未设置阈值时只监控不交易
        if self.params_map.expected_profit == "" or self.params_map.expected_profit is None:
            self.output("!! 警告：期望收益(expected_profit) 未设置，将只监控不触发下单。")
            self.is_running = False

        self.state_map.total_orders_sent = 0
        self.remaining_volume = 0
        self.active_priority_order_id = None
        self.order_group_status.clear()
        self.active_order_ids.clear()
        self.order_to_group.clear()
        
        self._ensure_instruments_and_subscribe(monitor_only=False)
        self.state_map.status_msg = "正在监控行情(交易已开启)" if self.is_running else "正在监控行情(未设置阈值)"
        self.update_status_bar()
        self.output("策略启动")

        if self.params_map.trigger_enable:
            self._start_trigger_listener()

    def on_tick(self, tick: TickData) -> None:
        self._tick_seq += 1
            
        # 更新缓存
        self.tick_data_dict[tick.instrument_id] = tick

        # 若尚未完成订阅/解析，则无法计算展示
        if not all(k in self.instruments for k in ("F", "C", "P")):
            return

        # 获取行情并处理有效性（含涨跌停替代）
        f_tick = self.tick_data_dict.get(self.instruments['F'].instrument_id)
        c_tick = self.tick_data_dict.get(self.instruments['C'].instrument_id)
        p_tick = self.tick_data_dict.get(self.instruments['P'].instrument_id)
        if not all([f_tick, c_tick, p_tick]):
            return

        f_bid, f_ask = get_valid_bid_ask(f_tick)
        c_bid, c_ask = get_valid_bid_ask(c_tick)
        p_bid, p_ask = get_valid_bid_ask(p_tick)

        # 5. 计算各腿价差，确定优先腿 (ask1 - bid1 最大者)
        f_spread = round(f_ask - f_bid, 2)
        c_spread = round(c_ask - c_bid, 2)
        p_spread = round(p_ask - p_bid, 2)

        spreads = {"Future": f_spread, "Call": c_spread, "Put": p_spread}
        priority_leg = max(spreads, key=spreads.get)
        self.state_map.current_priority = f"{priority_leg}({spreads[priority_leg]})"

        # 6. 计算优先腿排队价 (参照 DemoTest.py)
        f_q_buy, f_q_sell = queue_prices(f_tick, self.instruments['F'].price_tick)
        c_q_buy, c_q_sell = queue_prices(c_tick, self.instruments['C'].price_tick)
        p_q_buy, p_q_sell = queue_prices(p_tick, self.instruments['P'].price_tick)

        # 7. 计算套利利润
        profits = calc_parity_profits(
            priority_leg=priority_leg,
            f_bid_ask=(f_bid, f_ask),
            c_bid_ask=(c_bid, c_ask),
            p_bid_ask=(p_bid, p_ask),
            f_queue=(f_q_buy, f_q_sell),
            c_queue=(c_q_buy, c_q_sell),
            p_queue=(p_q_buy, p_q_sell),
            strike_price=self.params_map.strike_price,
        )

        pos_profit_taker = profits["pos_profit_taker"]
        pos_profit_queue = profits["pos_profit_queue"]
        pos_profit_passive = profits["pos_profit_passive"]
        rev_profit_taker = profits["rev_profit_taker"]
        rev_profit_queue = profits["rev_profit_queue"]
        rev_profit_passive = profits["rev_profit_passive"]

        self.state_map.pos_profit = round(pos_profit_queue, 2)
        self.state_map.rev_profit = round(rev_profit_queue, 2)
        self.update_status_bar()

        # 未开启交易：只刷新展示
        if not self.is_running:
            return

        # 1. 优先处理存量的对冲单追价逻辑 (在每个 Tick 检查撤单情况)
        if self.params_map.hedge_chase:
            self._check_and_chase_hedge_orders()

        # 2. 检查优先腿是否需要重新排队
        self._check_and_requeue_priority_order()

        # 2.1 已完成组：等待成交回报补齐后输出实际利润；超时则给出提示并清理
        self._check_pending_profit_groups()
        
        # 2.2 对冲腿“两段式”：先中间价，过 1 个 tick 仍未成交则撤单改为盈利计算用的对手价
        self._check_and_requote_hedge_orders()

        # 3. 检查组数限制
        if self.state_map.total_orders_sent >= self.params_map.order_count:
            return

        # 3. 检查是否已有活跃订单（并发保护）
        if self.active_priority_order_id is not None:
            return

        # 8. 触发判断 (优先级：Taker强吃 > Queue排队 > Passive挂单)
        vol = self.remaining_volume if self.remaining_volume > 0 else self.params_map.order_volume

        # 对冲腿“最差价格”限制：不得劣于触发时计算盈利所用的价格（非优先腿以对手价参与盈亏计算）
        # buy: 价格不得高于 ask；sell: 价格不得低于 bid
        hedge_limits_positive = make_hedge_limits_for_trigger(
            f_bid_ask=(f_bid, f_ask),
            c_bid_ask=(c_bid, c_ask),
            p_bid_ask=(p_bid, p_ask),
            direction="positive",
        )
        hedge_limits_reverse = make_hedge_limits_for_trigger(
            f_bid_ask=(f_bid, f_ask),
            c_bid_ask=(c_bid, c_ask),
            p_bid_ask=(p_bid, p_ask),
            direction="reverse",
        )
        
        # --- 正向套利触发 ---
        if pos_profit_taker >= self.params_map.expected_profit:
            # 对手价即满足，直接以对手价抢单 (Taker)
            self._fire_arbitrage("positive", priority_leg, f_ask, c_bid, p_ask, is_taker=True, volume=vol, hedge_limits=hedge_limits_positive)
        elif pos_profit_queue >= self.params_map.expected_profit:
            # 排队价满足，以排队价挂单 (Queue Maker)
            self._fire_arbitrage("positive", priority_leg, f_q_buy, c_q_sell, p_q_buy, volume=vol, hedge_limits=hedge_limits_positive)
        elif pos_profit_passive >= self.params_map.expected_profit:
            # 只有买1/卖1价满足，以此价格挂单 (Passive Maker)
            self._fire_arbitrage("positive", priority_leg, f_bid, c_ask, p_bid, volume=vol, hedge_limits=hedge_limits_positive)
            
        # --- 反向套利触发 (仅在未发送正向单时判断) ---
        if self.active_priority_order_id is None:
            if rev_profit_taker >= self.params_map.expected_profit:
                self._fire_arbitrage("reverse", priority_leg, f_bid, c_ask, p_bid, is_taker=True, volume=vol, hedge_limits=hedge_limits_reverse)
            elif rev_profit_queue >= self.params_map.expected_profit:
                self._fire_arbitrage("reverse", priority_leg, f_q_sell, c_q_buy, p_q_sell, volume=vol, hedge_limits=hedge_limits_reverse)
            elif rev_profit_passive >= self.params_map.expected_profit:
                self._fire_arbitrage("reverse", priority_leg, f_ask, c_bid, p_ask, volume=vol, hedge_limits=hedge_limits_reverse)
        
        # update_status_bar 已在上方刷新过

    def on_stop(self) -> None:
        """
        暂停交易但保持监控刷新：
        - 不调用父类 on_stop（避免默认取消订阅导致无法刷新）
        - 撤回订单、清理交易状态
        """
        self.trading = False
        self.is_running = False

        for oid in list(self.active_order_ids):
            self.cancel_order(oid)
        self.active_order_ids.clear()

        self.active_priority_order_id = None
        self.order_group_status.clear()
        self.order_to_group.clear()
        self._pending_profit_groups.clear()

        self.save_instance_file()
        self.state_map.status_msg = "暂停(继续监控)"
        self.update_status_bar()
        self.output("策略暂停(监控继续)")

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
        self.output(f"[Trigger] AutoTripleArb 已启用：{self._trigger_path}")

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

        # 只取 edge_ticks 最大的一条
        best = None
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                j = json.loads(ln)
            except Exception:
                continue
            if j.get("kind") != "3LEG":
                continue
            fut = str(j.get("future", "") or "")
            ex = str(j.get("exchange", "") or "")
            strike = j.get("strike", None)
            direction = str(j.get("direction", "") or "")
            edge_ticks = float(j.get("edge_ticks", 0.0) or 0.0)
            if not fut or not ex or strike is None:
                continue
            if direction not in {"positive", "reverse"}:
                continue
            if edge_ticks < float(self.params_map.trigger_min_edge_ticks or 0.0):
                continue
            if best is None or edge_ticks > float(best.get("edge_ticks", 0.0) or 0.0):
                best = j

        if not best:
            return

        # 有活跃组时不抢占
        if self.active_priority_order_id is not None:
            return
        if self.state_map.total_orders_sent >= self.params_map.order_count:
            return

        self._apply_trigger(best)

    def _apply_trigger(self, trig: dict) -> None:
        fut = str(trig.get("future", "") or "")
        ex = str(trig.get("exchange", "") or "")
        strike = float(trig.get("strike"))
        edge_ticks = float(trig.get("edge_ticks", 0.0) or 0.0)

        self.params_map.instrument_id = fut
        self.params_map.strike_price = strike
        # 用触发的 edge_ticks 作为 expected_profit（最小为0）
        self.params_map.expected_profit = max(0.0, edge_ticks)

        # 触发器给出的 exchange 更可信
        if ex:
            self._exchange = ex
            self._last_resolved_inst = fut

        self.output(f"[Trigger] AutoTripleArb 切换：{ex} {fut} K={strike} edge={edge_ticks:.2f}tick")
        self._ensure_instruments_and_subscribe(monitor_only=False)

    def _ensure_instruments_and_subscribe(self, monitor_only: bool = True) -> None:
        """解析标的/期权腿并订阅行情；失败时输出到控制台。"""
        try:
            if (not self._exchange) or (self._last_resolved_inst != self.params_map.instrument_id):
                self._exchange = resolve_exchange(self, self.params_map.instrument_id)
                self._last_resolved_inst = self.params_map.instrument_id

            u_info = self.get_instrument_data(self._exchange, self.params_map.instrument_id)
            if not u_info:
                raise RuntimeError(f"找不到标的 {self.params_map.instrument_id}")
            self.instruments['F'] = u_info

            # 查找期权合约
            self.instruments.pop("C", None)
            self.instruments.pop("P", None)
            fut_pid = str(getattr(u_info, "product_id", "") or "")

            if self._exchange == "CFFEX":
                opt_pid = _CFFEX_FUT_TO_OPT_PRODUCT.get(fut_pid, "")
                if not opt_pid:
                    raise RuntimeError(f"CFFEX 期权品种映射失败：{fut_pid}")
                raw_list = infini.get_instruments_by_product(self._exchange, opt_pid)
                derived_underlying = ""
                if self.params_map.instrument_id.startswith(fut_pid):
                    derived_underlying = opt_pid + self.params_map.instrument_id[len(fut_pid):]
                underlying_candidates = {
                    self.params_map.instrument_id,
                    fut_pid,
                    opt_pid,
                    derived_underlying,
                }
            else:
                raw_list = infini.get_instruments_by_product(self._exchange, fut_pid)
                underlying_candidates = {self.params_map.instrument_id, fut_pid}

            underlying_candidates = {x for x in underlying_candidates if x}
            for item in raw_list:
                u = (item.get("UnderlyingInstrID") or "").strip()
                if u in underlying_candidates and abs(item.get("StrikePrice", 0) - self.params_map.strike_price) < 0.01:
                    opt = InstrumentData(item)
                    if opt.options_type == "CALL":
                        self.instruments['C'] = opt
                    elif opt.options_type == "PUT":
                        self.instruments['P'] = opt

            if 'C' not in self.instruments or 'P' not in self.instruments:
                raise RuntimeError(f"未找到行权价为 {self.params_map.strike_price} 的期权对")

            for inst in self.instruments.values():
                self.sub_market_data(inst.exchange, inst.instrument_id)
        except Exception as e:
            self.output(f"!! 错误：初始化合约失败：{e}")
            if not monitor_only:
                self.is_running = False
            return
    def _check_pending_profit_groups(self) -> None:
        """处理已完成但成交回报未补齐的套利组：补齐即结算，超时则放弃均价结算并清理。"""
        if not self._pending_profit_groups:
            return

        now = time.monotonic()
        for gid in list(self._pending_profit_groups):
            status = self.order_group_status.get(gid)
            if not status:
                self._pending_profit_groups.discard(gid)
                continue

            # 优先尝试补齐结算
            if self._try_print_and_finalize(gid):
                continue

            completed_at = status.get("completed_at_mono")
            if isinstance(completed_at, (int, float)) and (now - completed_at) >= self._profit_wait_timeout_s:
                # 注意：无限易某些版本对 emoji/特殊字符支持不完整，可能导致宿主闪退。
                # 这里避免使用任何 emoji，统一用纯中文/ASCII。
                self.output(
                    f"[警告] 套利组已完成但 {self._profit_wait_timeout_s:.0f}s 内未收齐成交回报，无法计算实际均价利润；将清理状态。"
                )
                self._finalize_group(gid)

    def _fire_arbitrage(self, direction, priority_leg, f_q, c_q, p_q, is_taker=False, volume=1, hedge_limits=None):
        """发送优先腿订单"""
        if priority_leg == "Future":
            inst = self.instruments['F']
            price = f_q
            order_dir = "buy" if direction == "positive" else "sell"
        elif priority_leg == "Call":
            inst = self.instruments['C']
            price = c_q
            order_dir = "sell" if direction == "positive" else "buy"
        else: # Put
            inst = self.instruments['P']
            price = p_q
            order_dir = "buy" if direction == "positive" else "sell"

        oid = self._send_order(inst, order_dir, price, volume)
        if oid != -1:
            self.active_priority_order_id = oid
            self.order_to_group[oid] = oid # 建立映射
            # 如果是新的一组套利，初始化剩余手数
            if self.remaining_volume <= 0:
                self.remaining_volume = volume

            self.order_group_status[oid] = init_group_state(
                direction=direction,
                priority_leg=priority_leg,
                order_price=price,
                order_dir=order_dir,
                inst_id=inst.instrument_id,
                hedge_limits=hedge_limits or {},
            )

    def _send_order(self, inst, direction, price, volume):
        if self.params_map.order_method == "auto":
            oid = smart_order(self, inst.exchange, inst.instrument_id, direction, price, volume)
        else:
            oid = self.send_order(inst.exchange, inst.instrument_id, direction, price, volume)
        
        if oid != -1:
            self.active_order_ids.add(oid)
        return oid

    def on_order(self, order: OrderData) -> None:
        super().on_order(order)
        oid = order.order_id
        
        # 维护活跃订单集合
        final_statuses = ["全成", "撤单", "废单", "错单", "部成部撤", "全部成交", "已撤销"]
        if order.status in final_statuses and oid in self.active_order_ids:
            self.active_order_ids.remove(oid)

        # 1. 处理优先腿更新
        if oid == self.active_priority_order_id:
            status = self.order_group_status[oid]
            diff = update_priority_fill(status, order.traded_volume)
            
            if diff > 0:
                self.remaining_volume -= diff # 减少该组剩余待成交手数
                self._hedge_remaining_legs(oid, diff)

            if order.status in ["全部成交", "全成", "已撤销", "撤单", "废单", "错单", "部成部撤"]:
                status["finished"] = True
                if self.remaining_volume <= 0 and status["traded_volume"] > 0:
                    # 整个组的任务都成交完了，且对冲也满足时才结算
                    if is_group_hedged(status) and not status.get("pending_hedge_orders"):
                        self._complete_group(oid)
                else:
                    # 撤单且还有剩余任务，或者纯撤单
                    self.active_priority_order_id = None
                    if order.status in ["已撤销", "撤单"]:
                        if status["traded_volume"] > 0:
                            pass
                        elif status["traded_volume"] == 0:
                            # 如果是完全没成交的撤单，重置 remaining_volume 以便下次按完整 order_volume 开始
                            self.remaining_volume = 0

        # 2. 处理对冲腿的追价逻辑
        else:
            if not self.is_running:
                return
            
            for p_oid, status in list(self.order_group_status.items()):
                pending = status.get("pending_hedge_orders", {})
                if oid in pending:
                    info = pending[oid]
                    # 两段式改价：中间价单撤销后，补一笔“盈利计算用的对手价”（final_price）
                    if info.get("phase") == "requote_cancelling" and order.status in ["已撤销", "撤单"] and order.traded_volume < info["volume"]:
                        chase_vol = info["volume"] - order.traded_volume
                        new_oid = self._send_order(info["inst"], info["direction"], info["final_price"], chase_vol)
                        if new_oid != -1:
                            self.order_to_group[new_oid] = p_oid
                            status["pending_hedge_orders"][new_oid] = {
                                "inst": info["inst"],
                                "direction": info["direction"],
                                "final_price": info["final_price"],
                                "volume": chase_vol,
                                "phase": "worst",
                            }
                        del pending[oid]

                    # 旧的“撤单追价”逻辑（可选）：仅在 hedge_chase=True 时继续追价
                    elif self.params_map.hedge_chase and order.status in ["已撤销", "撤单"] and order.traded_volume < info["volume"] and info.get("phase") in ["mid", "cancelling"]:
                        chase_vol = info["volume"] - order.traded_volume
                        new_oid = self._send_order(info["inst"], info["direction"], info["final_price"], chase_vol)
                        if new_oid != -1:
                            self.order_to_group[new_oid] = p_oid # 建立映射
                            # 记录新的对冲单，标记为终极阶段 (final)
                            status["pending_hedge_orders"][new_oid] = {
                                "inst": info["inst"], "direction": info["direction"], 
                                "final_price": info["final_price"], "volume": chase_vol, "phase": "final"
                            }
                        del pending[oid] # 移除旧的中间价记录
                    
                    # 如果对冲单（无论哪一阶段）有成交，更新总量
                    if order.traded_volume > 0:
                        if "hedge_traded_map" not in status: status["hedge_traded_map"] = {}
                        old_h_traded = status["hedge_traded_map"].get(oid, 0)
                        new_h_traded = order.traded_volume
                        if new_h_traded > old_h_traded:
                            inc = (new_h_traded - old_h_traded)
                            leg_k = ""
                            try:
                                leg_k = self._leg_key_from_inst_id(info["inst"].instrument_id)
                            except Exception:
                                leg_k = ""
                            if leg_k in ("F", "C", "P"):
                                update_hedge_fill(status, leg_k, inc)  # type: ignore[arg-type]
                            status["hedge_traded_map"][oid] = new_h_traded
                    
                    # 如果对冲单已结束
                    if order.status in ["全部成交", "全成", "已撤销", "撤单"]:
                        if oid in pending: del pending[oid]
                        # 检查整组是否完成：优先腿已结束，且对冲总量满足要求，且该组没有剩余待成交手数
                        if status["finished"] and self.remaining_volume <= 0 and not pending and is_group_hedged(status):
                                self._complete_group(p_oid)
                    break

    def _hedge_remaining_legs(self, priority_oid, volume):
        """对冲逻辑：先尝试盘口中间价，过 1 个 tick 未成交则改为“盈利计算用的对手价”"""
        status = self.order_group_status[priority_oid]
        direction = status["direction"]
        leg = status["priority_leg"]
        
        # 准备待报单列表
        tasks = []
        if direction == "positive":
            if leg != "Future": tasks.append(('F', "buy"))
            if leg != "Call":   tasks.append(('C', "sell"))
            if leg != "Put":    tasks.append(('P', "buy"))
        else: # Reverse
            if leg != "Future": tasks.append(('F', "sell"))
            if leg != "Call":   tasks.append(('C', "buy"))
            if leg != "Put":    tasks.append(('P', "sell"))

        for l_key, d in tasks:
            inst = self.instruments[l_key]
            tick = self.tick_data_dict[inst.instrument_id]
            
            bid, ask = get_valid_bid_ask(tick)
            limit_price = extract_worst_price(status.get("hedge_limits") or {}, l_key)
            if limit_price is None:
                limit_price = ask if d == "buy" else bid

            h = build_hedge_order(
                leg_key=l_key,
                direction=d,
                bid=bid,
                ask=ask,
                price_tick=inst.price_tick,
                worst_price=limit_price,
                volume=volume,
            )

            oid = self._send_order(inst, d, h.mid_price, volume)
            if oid != -1:
                self.order_to_group[oid] = priority_oid # 建立映射
                status["pending_hedge_orders"][oid] = {
                    "inst": inst,
                    "direction": d,
                    "final_price": h.final_price,   # 盈利计算用的对手价（第二次报价）
                    "volume": h.volume,
                    "phase": "mid",
                    "sent_tick_seq": self._tick_seq,
                }

    def _check_and_chase_hedge_orders(self):
        """在每个 Tick 检查未成交的中间价对冲单并执行撤单追价"""
        if not self.params_map.hedge_chase:
            return
        for p_oid, status in list(self.order_group_status.items()):
            pending = status.get("pending_hedge_orders", {})
            for h_oid, info in list(pending.items()):
                # 如果订单还在活跃列表中（未全成），且处于第一阶段（中间价）
                if h_oid in self.active_order_ids and info["phase"] == "mid":
                    # 发起撤单，追价逻辑将在 on_order 的撤单回调中执行
                    self.cancel_order(h_oid)
                    # 标记该单已进入撤单追价流程，防止重复撤单
                    info["phase"] = "cancelling"

    def _check_and_requote_hedge_orders(self) -> None:
        """
        两段式对冲：中间价单挂出后，过 1 个 tick 仍未完全成交则撤单，
        撤单回报到来时在 on_order 中补一笔 final_price（盈利计算对手价）。
        """
        for p_oid, status in list(self.order_group_status.items()):
            pending = status.get("pending_hedge_orders", {})
            for h_oid, info in list(pending.items()):
                if info.get("phase") != "mid":
                    continue
                sent_seq = info.get("sent_tick_seq")
                if not isinstance(sent_seq, int):
                    continue
                # 过 1 个 tick 再改价
                if not should_requote(sent_seq, self._tick_seq, requote_ticks=1):
                    continue
                # 仅对仍在活跃中的订单执行撤单；成交完的撤单会触发 0004，被 on_error 忽略即可
                if h_oid in self.active_order_ids:
                    self.cancel_order(h_oid)
                    info["phase"] = "requote_cancelling"

    def _check_and_requeue_priority_order(self):
        """检查优先腿是否被盖过，如果是则撤单重排"""
        if self.active_priority_order_id is None:
            return
            
        status = self.order_group_status.get(self.active_priority_order_id)
        if not status or status.get("finished"):
            return

        tick = self.tick_data_dict.get(status["inst_id"])
        if not tick:
            return

        my_price = status["order_price"]
        direction = status["order_dir"]
        is_covered = False

        if direction == "buy":
            # 如果当前买1价已经高于我的挂单价，说明我被盖住了
            if tick.bid_price1 > my_price:
                is_covered = True
        else:
            # 如果当前卖1价（且有效）已经低于我的挂单价，说明我被盖住了
            if 0 < tick.ask_price1 < my_price:
                is_covered = True

        if is_covered:
            self.cancel_order(self.active_priority_order_id)

    def _complete_group(self, oid):
        status = self.order_group_status.get(oid)
        if not status or status.get("counted"):
            return
        
        status["counted"] = True
        self.state_map.total_orders_sent += 1
        self.active_priority_order_id = None

        # 标记组已完成：不要立刻清理映射/状态，避免成交回报滞后导致无法计算实际利润
        status["completed"] = True
        status["completed_at_mono"] = time.monotonic()
        
        # 优先尝试立即结算；若成交回报未补齐，则等待 on_trade 或超时处理
        if not self._try_print_and_finalize(oid):
            self.output(
                f"=== 套利组完成：{self.state_map.total_orders_sent}/{self.params_map.order_count} (等待成交回报以计算实际利润...) ==="
            )
            self._pending_profit_groups.add(oid)

    def on_trade(self, trade: TradeData, log: bool = True) -> None:
        # 禁用系统默认成交日志，改为自定义汇总
        super().on_trade(trade, log=False)
        
        # 记录成交均价数据
        p_oid = self.order_to_group.get(trade.order_id)
        if p_oid and p_oid in self.order_group_status:
            status = self.order_group_status[p_oid]
            if "fill_data" not in status:
                status["fill_data"] = {"F": [0.0, 0], "C": [0.0, 0], "P": [0.0, 0]}
            
            # 识别成交属于哪一腿
            leg_key = None
            if trade.instrument_id == self.instruments['F'].instrument_id: leg_key = "F"
            elif trade.instrument_id == self.instruments['C'].instrument_id: leg_key = "C"
            elif trade.instrument_id == self.instruments['P'].instrument_id: leg_key = "P"
            
            if leg_key:
                status["fill_data"][leg_key][0] += trade.price * trade.volume # 总额
                status["fill_data"][leg_key][1] += trade.volume               # 总数

            # 如果该组已完成，尝试补齐后输出实际利润并清理
            if status.get("completed") and not status.get("profit_printed"):
                self._try_print_and_finalize(p_oid)
    
    def on_error(self, error: dict) -> None:
        # 撤单晚一步很常见：比如撤单请求发出时该单已经全部成交。
        # 这类错误不应触发基类的错单流控（会短暂关闭 trading，影响追价/对冲）。
        if error.get("errCode") == "0004" and "报单已经全部成交" in (error.get("errMsg") or ""):
            self.output(f"[提示] 撤单忽略：{error.get('errMsg')} (orderID:{error.get('orderID')})")
            return
        super().on_error(error)
        self.output(f"!! 交易错误：{error}")

    def _try_print_and_finalize(self, gid: int) -> bool:
        """若该组成交回报已补齐，则输出实际利润并清理状态。返回是否已结算并清理。"""
        status = self.order_group_status.get(gid)
        if not status or status.get("profit_printed"):
            return False

        fd = status.get("fill_data") or {}
        if not all(fd.get(k, [0, 0])[1] > 0 for k in ["F", "C", "P"]):
            return False

        f_avg = fd["F"][0] / fd["F"][1]
        c_avg = fd["C"][0] / fd["C"][1]
        p_avg = fd["P"][0] / fd["P"][1]
        k_strike = self.params_map.strike_price

        if status["direction"] == "positive":
            real_profit = (c_avg - p_avg + k_strike) - f_avg
        else:
            real_profit = f_avg - (c_avg - p_avg + k_strike)

        status["profit_printed"] = True
        msg = (
            f"[完成] 套利组完成 [{status['direction']}]：{self.state_map.total_orders_sent}/{self.params_map.order_count} | "
            f"实际利润: {round(real_profit, 2)} | (均价 F:{round(f_avg,2)} C:{round(c_avg,2)} P:{round(p_avg,2)})"
        )
        try:
            self.output(msg)
        except Exception:
            # 兜底：避免 output 编码/渲染异常影响宿主稳定性
            try:
                self.output(str(msg.encode("gbk", errors="ignore"), "gbk"))
            except Exception:
                pass
        self._finalize_group(gid)
        return True

    def _finalize_group(self, gid: int) -> None:
        """清理该组相关映射与状态，并在达到组数限制后自动暂停。"""
        self._pending_profit_groups.discard(gid)

        # 清除该组相关的 ID 映射（必须在成交回报处理完成后再做）
        oids_to_del = [k for k, v in self.order_to_group.items() if v == gid]
        for k in oids_to_del:
            self.order_to_group.pop(k, None)

        # 清理该组状态
        self.order_group_status.pop(gid, None)

        # 达到组数限制：确保没有待结算组再暂停，避免 on_stop 清理导致利润无法输出
        if self.state_map.total_orders_sent >= self.params_map.order_count and not self._pending_profit_groups:
            self.pause_strategy()


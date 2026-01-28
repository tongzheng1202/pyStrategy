from __future__ import annotations

from typing import Any, Dict, Literal, Tuple
import json
import os
from datetime import datetime

from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import OrderData, TickData, InstrumentData
from pythongo import infini
from pythongo.utils import Scheduler

from base.SmartOrder import smart_order
from base.quotes import get_valid_bid_ask, queue_prices
from base.hedge_two_step import build_hedge_order, should_requote
from base.exchange_resolver import resolve_exchange


Side = Literal["buy", "sell"]


class Params(BaseParams):
    """参数映射模型（固定配对：Syn1 vs Syn2）"""

    instrument_id: str = Field(default="au2602", title="标的期货1")
    strike_price1: float = Field(default=1040, title="K1")

    instrument_id2: str = Field(default="au2604", title="标的期货2")
    strike_price2: float = Field(default=1040, title="K2")

    expected_profit: float | None = Field(default=None, title="触发阈值(价差点数)")
    order_volume: int = Field(default=1, title="每组手数")
    order_count: int = Field(default=1, title="最多成交组数")
    order_method: Literal["open", "auto"] = Field(default="auto", title="报单模式")

    hedge_chase: bool = Field(default=False, title="是否启用额外追单(可选)")

    # 触发器模式：来自 Monitor 的四腿机会（case3 -> kind=4LEG）
    trigger_enable: bool = Field(default=False, title="触发器模式(来自Monitor)")
    trigger_file: str = Field(default="monitor_output/triggers.jsonl", title="触发器文件(相对pyStrategy)")
    trigger_poll_s: float = Field(default=0.25, title="触发器轮询间隔(s)")
    trigger_min_edge_ticks: float = Field(default=0.0, title="最小edge(tick)")


class State(BaseState):
    total_orders_sent: int = Field(default=0, title="已完成组数")
    pos_profit: float = Field(default=0.0, title="正向价差(Syn1Bid-Syn2Ask)")
    rev_profit: float = Field(default=0.0, title="反向价差(Syn2Bid-Syn1Ask)")
    current_priority: str = Field(default="", title="当前优先腿")
    status_msg: str = Field(default="等待初始化", title="状态描述")


class AutoQuadraArb(BaseStrategy):
    """
    合成期货价差套利（固定配对）

    口径（按“期货一手多头对一手空头价差”理解）：
    - SynBid = C_bid - P_ask + K
    - SynAsk = C_ask - P_bid + K
    - pos_profit = Syn1Bid - Syn2Ask
    - rev_profit = Syn2Bid - Syn1Ask

    执行：
    - 触发后展开成 4 腿（两条合成各 2 腿）
    - 流动性用“优先腿挂单”解决；其余腿用“两段式”（中间价→1tick→对手价）
    """

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()

        self.is_running = False
        self._tick_seq = 0

        # 行情缓存：instrument_id -> TickData
        self.tick_data: Dict[str, TickData] = {}

        # 合约信息：C1/P1/C2/P2
        self.legs: Dict[str, InstrumentData] = {}

        # 订单追踪
        self.active_order_ids: set[int] = set()
        self.order_to_group: Dict[int, int] = {}

        # 组状态（仅允许同时 1 组在跑）
        self.active_group_id: int | None = None
        self.group_status: Dict[int, Dict[str, Any]] = {}

        # 参数变更检测：在界面改参数后，下一次 tick 自动重载订阅与映射
        self._loaded_sig: tuple | None = None
        self._last_resolved_inst1: str = ""
        self._last_resolved_inst2: str = ""
        self._exchange1: str = ""
        self._exchange2: str = ""

        # 触发器监听
        self._trigger_sched = Scheduler(scheduler_name=f"autoquadra_trigger_{id(self)}")
        self._trigger_job_id = "autoquadra_trigger_poll"
        self._trigger_offset: int = 0
        self._trigger_path: str = ""

    # ---------- 解析合约 ----------
    def _resolve_call_put(self, exchange: str, future_id: str, strike: float) -> Tuple[InstrumentData, InstrumentData]:
        """
        按 (UnderlyingFutureID, K) 匹配 CALL/PUT。
        约束：必须唯一匹配到 1 个 CALL + 1 个 PUT；否则抛异常，由 on_start 输出到控制台并停止。
        """
        u_info = self.get_instrument_data(exchange, future_id)
        if not u_info:
            raise RuntimeError(f"找不到标的期货合约：{exchange} {future_id}")

        raw_list = infini.get_instruments_by_product(exchange, u_info.product_id)
        call_inst: InstrumentData | None = None
        put_inst: InstrumentData | None = None
        call_cnt = 0
        put_cnt = 0

        # CFFEX 股指期权常见情况：UnderlyingInstrID 为品种ID（如 IH），而不是期货合约ID（如 IH2601）
        underlying_candidates = {future_id, getattr(u_info, "product_id", "")}
        underlying_candidates = {x for x in underlying_candidates if x}

        for item in raw_list:
            u = (item.get("UnderlyingInstrID") or "").strip()
            if u not in underlying_candidates:
                continue
            if abs(item.get("StrikePrice", 0) - strike) >= 0.01:
                continue
            opt = InstrumentData(item)
            if opt.options_type == "CALL":
                call_cnt += 1
                if call_inst is None:
                    call_inst = opt
            elif opt.options_type == "PUT":
                put_cnt += 1
                if put_inst is None:
                    put_inst = opt

        if call_cnt != 1 or put_cnt != 1 or not call_inst or not put_inst:
            raise RuntimeError(
                f"期权匹配异常：{exchange} {future_id} K={strike} | CALL:{call_cnt} PUT:{put_cnt}。"
                f"请检查是否存在多个到期/系列，或 K/标的填写不正确。"
            )
        return call_inst, put_inst

    # ---------- 生命周期 ----------
    def on_init(self) -> None:
        """
        初始化完成但未启动时也保持监控刷新：
        - 订阅合成期货两边的期权腿行情
        - 允许 on_tick 刷新 State
        - 不允许触发下单
        """
        super().on_init()
        self.trading = False
        self.is_running = False
        self._ensure_legs_and_subscribe()

    def on_start(self) -> None:
        # 启动交易：不调用父类 on_start（避免默认订阅全市场）
        self.trading = True
        self.state_map.total_orders_sent = 0
        self._ensure_legs_and_subscribe()

        if self.params_map.expected_profit is None:
            self.output("!! 警告：expected_profit 未设置，将只监控价差，不触发下单。")
            self.is_running = False
        else:
            self.is_running = True

        self.state_map.status_msg = "监控价差中(交易已开启)" if self.is_running else "监控价差中(未设置阈值)"
        self.update_status_bar()
        self.output("策略启动")

        if self.params_map.trigger_enable:
            self._start_trigger_listener()

    def on_stop(self) -> None:
        """
        暂停时仍保持监控刷新：
        - 不调用父类 on_stop（避免默认取消订阅导致无法刷新）
        - 仅停止交易、撤单、清理交易状态
        """
        self.trading = False
        self.is_running = False

        for oid in list(self.active_order_ids):
            self.cancel_order(oid)
        self.active_order_ids.clear()

        self.active_group_id = None
        self.group_status.clear()
        self.order_to_group.clear()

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
        self.output(f"[Trigger] AutoQuadraArb 已启用：{self._trigger_path}")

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
            if j.get("kind") != "4LEG":
                continue
            fut = str(j.get("future", "") or "")
            ex = str(j.get("exchange", "") or "")
            sell_k = j.get("sell_k", None)
            buy_k = j.get("buy_k", None)
            edge_ticks = float(j.get("edge_ticks", 0.0) or 0.0)
            if not fut or not ex or sell_k is None or buy_k is None:
                continue
            if edge_ticks < float(self.params_map.trigger_min_edge_ticks or 0.0):
                continue
            if best is None or edge_ticks > float(best.get("edge_ticks", 0.0) or 0.0):
                best = j

        if not best:
            return

        if self.active_group_id is not None:
            return
        if self.state_map.total_orders_sent >= self.params_map.order_count:
            return

        self._apply_trigger(best)

    def _apply_trigger(self, trig: dict) -> None:
        fut = str(trig.get("future", "") or "")
        ex = str(trig.get("exchange", "") or "")
        sell_k = float(trig.get("sell_k"))
        buy_k = float(trig.get("buy_k"))
        edge = float(trig.get("edge", 0.0) or 0.0)
        edge_ticks = float(trig.get("edge_ticks", 0.0) or 0.0)

        # 用 QuadraArb 的 Syn1/Syn2 表示“同一期货不同K”的合成价差
        self.params_map.instrument_id = fut
        self.params_map.instrument_id2 = fut
        self.params_map.strike_price1 = sell_k
        self.params_map.strike_price2 = buy_k
        self.params_map.expected_profit = edge  # 单位：价差点数（价格）

        # 静默设置交易所（避免 resolve_exchange 误判）
        if ex:
            self._exchange1 = ex
            self._exchange2 = ex
            self._last_resolved_inst1 = fut
            self._last_resolved_inst2 = fut

        self.output(f"[Trigger] AutoQuadraArb 切换：{ex} {fut} S={sell_k} L={buy_k} edge={edge_ticks:.2f}tick")
        self._ensure_legs_and_subscribe()
        self.is_running = True

    def _ensure_legs_and_subscribe(self) -> None:
        """根据当前参数解析期权腿并订阅行情；失败时输出错误并保持在监控模式。"""
        self.state_map.status_msg = "正在初始化合约..."
        self.update_status_bar()
        try:
            # 交易所识别静默完成：不在 Params 展示，不在控制台输出（仅失败时报错）
            if (not self._exchange1) or (self._last_resolved_inst1 != self.params_map.instrument_id):
                self._exchange1 = resolve_exchange(self, self.params_map.instrument_id)
                self._last_resolved_inst1 = self.params_map.instrument_id
            if (not self._exchange2) or (self._last_resolved_inst2 != self.params_map.instrument_id2):
                self._exchange2 = resolve_exchange(self, self.params_map.instrument_id2)
                self._last_resolved_inst2 = self.params_map.instrument_id2

            c1, p1 = self._resolve_call_put(self._exchange1, self.params_map.instrument_id, self.params_map.strike_price1)
            c2, p2 = self._resolve_call_put(self._exchange2, self.params_map.instrument_id2, self.params_map.strike_price2)
            self.legs = {"C1": c1, "P1": p1, "C2": c2, "P2": p2}

            for inst in self.legs.values():
                self.sub_market_data(inst.exchange, inst.instrument_id)

            self._loaded_sig = (
                self.params_map.instrument_id,
                float(self.params_map.strike_price1),
                self.params_map.instrument_id2,
                float(self.params_map.strike_price2),
            )
        except Exception as e:
            self.output(f"!! 错误：初始化合约失败：{e}")
            self.state_map.status_msg = "合约初始化失败"
            self.update_status_bar()
            return

    # ---------- 报单 ----------
    def _send_order(self, inst: InstrumentData, direction: Side, price: float, volume: int) -> int:
        if self.params_map.order_method == "auto":
            oid = smart_order(self, inst.exchange, inst.instrument_id, direction, price, volume)
        else:
            oid = self.send_order(inst.exchange, inst.instrument_id, direction, price, volume)
        if oid != -1:
            self.active_order_ids.add(oid)
        return oid

    def _leg_key_from_inst_id(self, inst_id: str) -> str:
        for k, inst in self.legs.items():
            if inst.instrument_id == inst_id:
                return k
        return ""

    # ---------- 行情驱动 ----------
    def on_tick(self, tick: TickData) -> None:
        # 无论是否启动/暂停，都允许刷新 State（前提是已订阅到相关行情）
        self._tick_seq += 1
        self.tick_data[tick.instrument_id] = tick

        # 若用户在界面修改了参数，下一次 tick 自动重载（仅在没有在跑单时执行）
        current_sig = (
            self.params_map.instrument_id,
            float(self.params_map.strike_price1),
            self.params_map.instrument_id2,
            float(self.params_map.strike_price2),
        )
        if self._loaded_sig is not None and current_sig != self._loaded_sig:
            if self.active_group_id is None and not self.active_order_ids:
                # 取消旧订阅（按 legs 缓存），避免长期堆积订阅
                for inst in list(self.legs.values()):
                    try:
                        self.unsub_market_data(inst.exchange, inst.instrument_id)
                    except Exception:
                        pass
                self.tick_data.clear()
                self.legs.clear()
                self._ensure_legs_and_subscribe()
            else:
                # 交易中不热切换，避免造成腿错配
                pass

        # 先处理两段式改价
        self._check_and_requote_hedge_orders()

        # 取齐 4 条腿行情
        try:
            c1t = self.tick_data[self.legs["C1"].instrument_id]
            p1t = self.tick_data[self.legs["P1"].instrument_id]
            c2t = self.tick_data[self.legs["C2"].instrument_id]
            p2t = self.tick_data[self.legs["P2"].instrument_id]
        except KeyError:
            return

        c1_bid, c1_ask = get_valid_bid_ask(c1t)
        p1_bid, p1_ask = get_valid_bid_ask(p1t)
        c2_bid, c2_ask = get_valid_bid_ask(c2t)
        p2_bid, p2_ask = get_valid_bid_ask(p2t)

        k1 = float(self.params_map.strike_price1)
        k2 = float(self.params_map.strike_price2)

        syn1_bid = c1_bid - p1_ask + k1
        syn1_ask = c1_ask - p1_bid + k1
        syn2_bid = c2_bid - p2_ask + k2
        syn2_ask = c2_ask - p2_bid + k2

        pos_profit = syn1_bid - syn2_ask
        rev_profit = syn2_bid - syn1_ask

        self.state_map.pos_profit = round(pos_profit, 2)
        self.state_map.rev_profit = round(rev_profit, 2)
        self.update_status_bar()

        # 未开启交易或未设置阈值：只刷新，不触发下单
        if (not self.is_running) or (self.params_map.expected_profit is None):
            return

        # 组数限制（仅交易时生效）
        if self.state_map.total_orders_sent >= self.params_map.order_count:
            return

        # 并发保护：一次只跑一组（直到完成）
        if self.active_group_id is not None:
            return

        thr = float(self.params_map.expected_profit or 0.0)
        vol = int(self.params_map.order_volume)

        # 触发：正向优先（若两边都满足，先做 pos）
        if pos_profit >= thr:
            self._fire_spread(
                direction="pos",
                vol=vol,
                trigger_quotes={
                    # 每条腿的“对手价”（用于第二次报价 worst_price）
                    "C1": {"dir": "sell", "worst": c1_bid},
                    "P1": {"dir": "buy", "worst": p1_ask},
                    "C2": {"dir": "buy", "worst": c2_ask},
                    "P2": {"dir": "sell", "worst": p2_bid},
                },
            )
        elif rev_profit >= thr:
            self._fire_spread(
                direction="rev",
                vol=vol,
                trigger_quotes={
                    "C2": {"dir": "sell", "worst": c2_bid},
                    "P2": {"dir": "buy", "worst": p2_ask},
                    "C1": {"dir": "buy", "worst": c1_ask},
                    "P1": {"dir": "sell", "worst": p1_bid},
                },
            )

        # update_status_bar 已在上方刷新过

    def _fire_spread(self, *, direction: Literal["pos", "rev"], vol: int, trigger_quotes: Dict[str, Dict[str, Any]]) -> None:
        """
        创建一组价差单：
        - direction=pos: 卖Syn1 买Syn2
        - direction=rev: 卖Syn2 买Syn1
        """
        # 计算 4 条腿点差，选优先腿（点差最大）
        spreads: Dict[str, float] = {}
        for leg_key, inst in self.legs.items():
            t = self.tick_data.get(inst.instrument_id)
            if not t:
                return
            bid, ask = get_valid_bid_ask(t)
            spreads[leg_key] = round(ask - bid, 6)

        priority_leg = max(spreads, key=spreads.get)
        self.state_map.current_priority = f"{priority_leg}({round(spreads[priority_leg], 4)})"

        # 优先腿：使用排队价挂单（买：买1+1tick；卖：卖1-1tick）
        p_inst = self.legs[priority_leg]
        p_tick = self.tick_data[p_inst.instrument_id]
        q_buy, q_sell = queue_prices(p_tick, p_inst.price_tick)
        p_dir: Side = trigger_quotes[priority_leg]["dir"]
        p_price = q_buy if p_dir == "buy" else q_sell

        oid = self._send_order(p_inst, p_dir, p_price, vol)
        if oid == -1:
            return

        self.active_group_id = oid
        self.order_to_group[oid] = oid
        self.group_status[oid] = {
            "direction": direction,
            "priority_leg": priority_leg,
            "priority_dir": p_dir,
            "priority_price": p_price,
            "traded_volume": 0,
            "hedged_leg_volume": {"C1": 0, "P1": 0, "C2": 0, "P2": 0},
            "finished": False,
            "counted": False,
            "pending_hedge_orders": {},  # order_id -> info
            "trigger_quotes": trigger_quotes,  # leg_key -> {dir, worst}
        }

    # ---------- 回调：报单 ----------
    def on_order(self, order: OrderData) -> None:
        super().on_order(order)
        oid = order.order_id

        final_statuses = ["全成", "撤单", "废单", "错单", "部成部撤", "全部成交", "已撤销"]
        if order.status in final_statuses and oid in self.active_order_ids:
            self.active_order_ids.remove(oid)

        gid = self.order_to_group.get(oid)
        if gid is None:
            return
        status = self.group_status.get(gid)
        if not status:
            return

        # 1) 优先腿成交：按新增成交量触发对冲
        if oid == gid:
            old_traded = int(status.get("traded_volume", 0) or 0)
            new_traded = int(order.traded_volume or 0)
            diff = new_traded - old_traded
            if diff > 0:
                status["traded_volume"] = new_traded
                self._hedge_others(gid, diff)

            if order.status in ["全部成交", "全成", "已撤销", "撤单", "废单", "错单", "部成部撤"]:
                status["finished"] = True
                self._try_complete_group(gid)
            return

        # 2) 对冲腿：两段式改价的撤单回报 -> 补一笔对手价
        pending = status.get("pending_hedge_orders", {})
        if oid not in pending:
            return
        info = pending[oid]

        if info.get("phase") == "requote_cancelling" and order.status in ["已撤销", "撤单"]:
            remain = int(info["volume"]) - int(order.traded_volume or 0)
            if remain > 0:
                new_oid = self._send_order(info["inst"], info["direction"], info["final_price"], remain)
                if new_oid != -1:
                    self.order_to_group[new_oid] = gid
                    pending[new_oid] = {
                        "inst": info["inst"],
                        "direction": info["direction"],
                        "final_price": info["final_price"],
                        "volume": remain,
                        "phase": "worst",
                    }
            del pending[oid]

        # 成交量增量统计
        if order.traded_volume and order.traded_volume > 0:
            if "hedge_traded_map" not in status:
                status["hedge_traded_map"] = {}
            old = int(status["hedge_traded_map"].get(oid, 0) or 0)
            new = int(order.traded_volume)
            inc = new - old
            if inc > 0:
                leg_key = self._leg_key_from_inst_id(info["inst"].instrument_id)
                if leg_key:
                    status["hedged_leg_volume"][leg_key] = int(status["hedged_leg_volume"].get(leg_key, 0) or 0) + inc
                status["hedge_traded_map"][oid] = new

        if order.status in ["全部成交", "全成", "已撤销", "撤单"] and oid in pending:
            del pending[oid]

        self._try_complete_group(gid)

    def _hedge_others(self, gid: int, volume: int) -> None:
        """对冲其余 3 条腿：先中间价，过 1 tick 未成交则改到对手价。"""
        status = self.group_status[gid]
        pr_leg = status["priority_leg"]
        trigger_quotes = status["trigger_quotes"]

        for leg_key, q in trigger_quotes.items():
            if leg_key == pr_leg:
                continue
            inst = self.legs[leg_key]
            tick = self.tick_data[inst.instrument_id]
            bid, ask = get_valid_bid_ask(tick)
            worst = float(q["worst"])

            h = build_hedge_order(
                leg_key="F",  # 仅占位；此工具只用 direction/mid/final/volume
                direction=q["dir"],
                bid=bid,
                ask=ask,
                price_tick=inst.price_tick,
                worst_price=worst,
                volume=volume,
            )

            oid = self._send_order(inst, q["dir"], h.mid_price, volume)
            if oid != -1:
                self.order_to_group[oid] = gid
                status["pending_hedge_orders"][oid] = {
                    "inst": inst,
                    "direction": q["dir"],
                    "final_price": h.final_price,
                    "volume": h.volume,
                    "phase": "mid",
                    "sent_tick_seq": self._tick_seq,
                }

    def _check_and_requote_hedge_orders(self) -> None:
        """中间价单发出后，过 1 个 tick 仍未完成成交则撤单 -> on_order 补对手价。"""
        for gid, status in list(self.group_status.items()):
            pending = status.get("pending_hedge_orders", {})
            for h_oid, info in list(pending.items()):
                if info.get("phase") != "mid":
                    continue
                sent_seq = info.get("sent_tick_seq")
                if not isinstance(sent_seq, int):
                    continue
                if not should_requote(sent_seq, self._tick_seq, requote_ticks=1):
                    continue
                if h_oid in self.active_order_ids:
                    self.cancel_order(h_oid)
                    info["phase"] = "requote_cancelling"

    def _try_complete_group(self, gid: int) -> None:
        status = self.group_status.get(gid)
        if not status or status.get("counted"):
            return

        if not status.get("finished"):
            return

        traded = int(status.get("traded_volume", 0) or 0)
        if traded <= 0:
            return

        # 分腿完成：非优先腿每条 >= traded
        pr_leg = status["priority_leg"]
        hv = status.get("hedged_leg_volume") or {}
        other_legs = [k for k in ("C1", "P1", "C2", "P2") if k != pr_leg]
        if not all(int(hv.get(k, 0) or 0) >= traded for k in other_legs):
            return

        pending = status.get("pending_hedge_orders", {})
        if pending:
            return

        status["counted"] = True
        self.state_map.total_orders_sent += 1
        self.output(f"✅ 价差组完成：{self.state_map.total_orders_sent}/{self.params_map.order_count}")

        # 清理
        oids_to_del = [k for k, v in self.order_to_group.items() if v == gid]
        for k in oids_to_del:
            self.order_to_group.pop(k, None)
        self.group_status.pop(gid, None)
        self.active_group_id = None

        if self.state_map.total_orders_sent >= self.params_map.order_count:
            self.pause_strategy()


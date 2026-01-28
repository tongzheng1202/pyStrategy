from __future__ import annotations

"""
MonitorExec.py

一个“监控 + 内置执行器”的结构示例（类名必须与文件名一致：MonitorExec）。

设计目标：
- 复用 Monitor.py 的订阅/筛选思路：主连 + 近月（或单品种全月份），启动时 warmup 收集 OI 并按 K 过滤
- 计算模式：tick 只缓存 + 标记 dirty；由 0.25s 定时批处理统一重算（降低无效计算）
- 执行器：在同一个策略实例内直接下单（不再依赖 Auto* 外部策略）
  - 目前先把 case2（三腿：合成期货 vs 期货对手价偏离）跑通
  - case3/case4 预留接口位，后续可扩展

注意：
- 这是“结构版”落地：核心监控与 case2 执行链路可用，但风控/稳定性仍建议逐步上线验证。
"""

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import DefaultDict, Dict, List, Literal, Optional, Set, Tuple

from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import InstrumentData, TickData, OrderData, TradeData
from pythongo.core import MarketCenter
from pythongo.utils import Scheduler
from pythongo import infini

from base.SmartOrder import smart_order
from base.quotes import get_valid_bid_ask, queue_prices
from base.arb_pricing import calc_parity_profits
from base.order_group import init_group_state, is_group_hedged, update_priority_fill, update_hedge_fill
from base.hedge_two_step import build_hedge_order, should_requote, extract_worst_price, make_hedge_limits_for_trigger


OptClass = Literal["2", "8", "h"]

# CFFEX：期货品种ID与期权品种ID通常不同（IF->IO, IH->HO, IM->MO）
_CFFEX_FUT_TO_OPT_PRODUCT: Dict[str, str] = {"IF": "IO", "IH": "HO", "IM": "MO"}

# ---------------- 内置默认值 ----------------
DEFAULT_EXCHANGES: Tuple[str, ...] = ("SHFE", "DCE", "CZCE", "INE", "CFFEX", "GFEX")
WARMUP_SECONDS = 5
OI_THRESHOLD = 10
SNAPSHOT_INTERVAL = 0.25

# 监控阈值（tick）——用于“是否显示机会”
CASE2_TICKS = 2


@dataclass
class _StrikePair:
    call: InstrumentData
    put: InstrumentData


def _now_ts() -> float:
    return datetime.now().timestamp()


def _safe_tick_size(inst: Optional[InstrumentData]) -> float:
    t = float(getattr(inst, "price_tick", 0.0) or 0.0)
    return t if t > 0 else 0.01


def _fmt_k(k: float) -> str:
    if abs(k - round(k)) < 1e-9:
        return str(int(round(k)))
    return f"{k:.2f}".rstrip("0").rstrip(".")


class Params(BaseParams):
    # 订阅/监控范围（与 Monitor 一致的三种模式）
    exchange: str = Field(default="", title="交易所(留空=全市场)")
    instrument_id: str = Field(default="", title="品种代码(留空=全品种)")

    # --- 内置执行器开关（结构示例：先做 case2） ---
    exec_enable: bool = Field(default=False, title="启用内置执行器(会下单)")
    exec_only_case2: bool = Field(default=True, title="仅执行case2(三腿)")

    # 风控/节流
    exec_order_volume: int = Field(default=1, title="每组手数")
    exec_order_count: int = Field(default=1, title="最多成交组数")
    exec_cooldown_s: float = Field(default=1.0, title="触发冷却(s)")

    # 触发阈值（tick）：把 tick * price_tick 换算为“价格点差”去比较利润
    exec_expected_profit_ticks: float = Field(default=2.0, title="触发阈值(tick)")

    # 报单
    order_method: Literal["open", "auto"] = Field(default="auto", title="报单模式")
    investor: str = Field(default="", title="资金账号(需要时填写)")
    hedge_chase: bool = Field(default=False, title="对冲腿是否追单(可选)")


class State(BaseState):
    products: int = Field(default=0, title="品种数")
    futures_subscribed: int = Field(default=0, title="期货订阅数")
    options_subscribed: int = Field(default=0, title="期权订阅数")
    strikes_kept: int = Field(default=0, title="保留行权价数")
    warmup: str = Field(default="", title="预热状态")

    active_cnt: int = Field(default=0, title="当前机会数(case2)")
    top_case2: str = Field(default="", title="Top 平价偏离(case2)")

    # 执行器状态
    exec_groups_sent: int = Field(default=0, title="已触发组数")
    exec_status: str = Field(default="", title="执行器状态")
    exec_last: str = Field(default="", title="最近一次触发")


class MonitorExec(BaseStrategy):
    """
    监控 + 内置执行器（目前实现 case2 三腿）。
    """

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()

        # 行情缓存
        self._ticks: Dict[str, TickData] = {}
        self._inst: Dict[str, InstrumentData] = {}

        # universe
        self._product_futures: Dict[Tuple[str, str], List[str]] = {}
        self._pairs_all: DefaultDict[Tuple[str, str], Dict[float, _StrikePair]] = defaultdict(dict)
        self._pairs_kept: DefaultDict[Tuple[str, str], Dict[float, _StrikePair]] = defaultdict(dict)

        # warmup OI
        self._warming_up: bool = False
        self._oi_cache: Dict[str, int] = {}
        self._warmup_job_id = "monitor_exec_warmup_finish"

        # 0.25s 批处理 + 机会快照（同 Monitor 的思路，但这里只处理 case2）
        self._sched = Scheduler(scheduler_name=f"monitor_exec_{id(self)}")
        self._snapshot_job_id = "monitor_exec_snapshot"
        self._dirty: bool = False

        # 当前机会（仅 case2）：key -> edge(价格点差)
        self._current_opps: Dict[str, float] = {}

        # ---- 内置执行器（case2 三腿）状态 ----
        self.is_running: bool = False  # 是否允许下单
        self._tick_seq: int = 0
        self._last_fire_ts: float = 0.0

        # 当前执行组（一次只跑一组，降低并发风险）
        self._exec_legs: Dict[str, InstrumentData] = {}  # {"F","C","P"}
        self._exec_exchange: str = ""
        self._exec_strike: float = 0.0
        self._exec_direction: Literal["positive", "reverse"] = "positive"

        # 订单追踪（复用 TripleArb 的组结构）
        self.active_order_ids: set[int] = set()
        self.active_priority_order_id: int | None = None
        self.remaining_volume: int = 0
        self.order_group_status: Dict[int, Dict[str, object]] = {}
        self.order_to_group: Dict[int, int] = {}

        # 成交回报可能滞后：结构版先不做“均价利润”结算，仅维护组完成计数
        self._gone_log = deque(maxlen=20)

    # ---------------- 生命周期 ----------------
    def on_start(self) -> None:
        super().on_start()
        self._reset_runtime()
        self._build_universe_and_subscribe()
        self._start_warmup_and_snapshot()

        self.is_running = bool(self.params_map.exec_enable)
        self.trading = bool(self.params_map.exec_enable)
        self.state_map.exec_status = "执行器已启用" if self.is_running else "仅监控(未启用执行器)"
        self.update_status_bar()
        self.output("MonitorExec 启动：监控 +（可选）内置执行器。")

    def on_stop(self) -> None:
        try:
            self._sched.remove(self._snapshot_job_id)
        except Exception:
            pass
        try:
            self._sched.remove(self._warmup_job_id)
        except Exception:
            pass
        try:
            self._sched.stop()
        except Exception:
            pass

        # 撤单与清理交易状态
        for oid in list(self.active_order_ids):
            self.cancel_order(oid)
        self.active_order_ids.clear()
        self.active_priority_order_id = None
        self.order_group_status.clear()
        self.order_to_group.clear()

        super().on_stop()
        self.output("MonitorExec 已停止并清理订阅/订单。")

    def on_tick(self, tick: TickData) -> None:
        self._tick_seq += 1
        self._ticks[tick.instrument_id] = tick

        if self._warming_up:
            oi = int(getattr(tick, "open_interest", 0) or 0)
            inst = self._inst.get(tick.instrument_id)
            if inst is not None and getattr(inst, "options_type", "") in ("CALL", "PUT"):
                self._oi_cache[tick.instrument_id] = oi
            return

        # 仅标记脏：由 0.25s 批处理统一重算
        self._dirty = True

        # 执行器：仅对“当前执行组”做逐 tick 的订单维护（撤单改价/对冲等）
        if self.is_running and self._exec_legs:
            if self.params_map.hedge_chase:
                self._check_and_chase_hedge_orders()
            self._check_and_requote_hedge_orders()
            self._check_and_requeue_priority_order()

    # ---------------- 初始化与订阅 ----------------
    def _reset_runtime(self) -> None:
        self._ticks.clear()
        self._inst.clear()
        self._product_futures.clear()
        self._pairs_all.clear()
        self._pairs_kept.clear()
        self._oi_cache.clear()
        self._current_opps.clear()
        self._dirty = False

        self._exec_legs.clear()
        self._exec_exchange = ""
        self._exec_strike = 0.0
        self._exec_direction = "positive"
        self._last_fire_ts = 0.0

        self.active_order_ids.clear()
        self.active_priority_order_id = None
        self.remaining_volume = 0
        self.order_group_status.clear()
        self.order_to_group.clear()

        self.state_map.products = 0
        self.state_map.futures_subscribed = 0
        self.state_map.options_subscribed = 0
        self.state_map.strikes_kept = 0
        self.state_map.warmup = ""
        self.state_map.active_cnt = 0
        self.state_map.top_case2 = ""
        self.state_map.exec_groups_sent = 0
        self.state_map.exec_last = ""

    def _build_universe_and_subscribe(self) -> None:
        ex_raw = (self.params_map.exchange or "").strip()
        prod_raw = (self.params_map.instrument_id or "").strip()

        if not ex_raw:
            exchanges = list(DEFAULT_EXCHANGES)
            mode = "ALL_MARKET"
        else:
            exchanges = [x.strip() for x in ex_raw.split(";") if x.strip()]
            mode = "EXCHANGE_ONLY" if not prod_raw else "SINGLE_PRODUCT_ALL_MONTHS"
            if mode == "SINGLE_PRODUCT_ALL_MONTHS":
                exchanges = exchanges[:1]

        mc = MarketCenter()
        futures_to_sub: Set[Tuple[str, str]] = set()
        products_seen: Set[Tuple[str, str]] = set()

        def _get_option_product_ids(ex: str, fut_product_id: str, user_prod: str = "") -> Set[str]:
            if ex != "CFFEX":
                return {fut_product_id}
            if user_prod in {"IO", "HO", "MO"}:
                return {user_prod}
            mapped = _CFFEX_FUT_TO_OPT_PRODUCT.get(fut_product_id, "")
            return {mapped} if mapped else set()

        def _get_fut_product_id_for_cffex(user_prod: str) -> str:
            rev = {v: k for k, v in _CFFEX_FUT_TO_OPT_PRODUCT.items()}
            return rev.get(user_prod, user_prod)

        def _list_all_futures(exchange: str, fut_product_id: str) -> List[str]:
            try:
                raw_list = infini.get_instruments_by_product(exchange, fut_product_id) or []
            except Exception:
                return []
            futs: List[InstrumentData] = []
            for item in raw_list:
                if str(item.get("ProductClass", "") or "") != "1":
                    continue
                inst = InstrumentData(item)
                if inst.product_type != "期货":
                    continue
                if not inst.instrument_id or not inst.expire_date:
                    continue
                futs.append(inst)
            futs.sort(key=lambda x: x.expire_date)
            for inst in futs:
                self._inst[inst.instrument_id] = inst
            return [x.instrument_id for x in futs]

        if mode != "SINGLE_PRODUCT_ALL_MONTHS":
            for ex in exchanges:
                try:
                    dom_list = mc.get_dominant_list(ex) or []
                except Exception as e:
                    self.output(f"!! 警告：get_dominant_list({ex}) 失败：{e}")
                    continue
                for dom_fut in dom_list:
                    try:
                        dom_info = self.get_instrument_data(ex, dom_fut)
                    except Exception:
                        continue
                    if not dom_info or not getattr(dom_info, "product_id", ""):
                        continue

                    fut_product_id = str(dom_info.product_id)
                    products_seen.add((ex, fut_product_id))
                    self._inst[dom_fut] = dom_info

                    near_fut = self._find_nearest_future(ex, fut_product_id, fallback=dom_fut)
                    futs = [dom_fut]
                    if near_fut and near_fut not in futs:
                        futs.append(near_fut)
                    self._product_futures[(ex, fut_product_id)] = futs
                    for fid in futs:
                        futures_to_sub.add((ex, fid))
        else:
            ex = exchanges[0]
            user_prod = prod_raw
            fut_product_id = _get_fut_product_id_for_cffex(user_prod) if ex == "CFFEX" else user_prod
            futs = _list_all_futures(ex, fut_product_id)
            if not futs:
                self.output(f"!! 错误：未找到期货品种 {ex} {fut_product_id} 的合约列表")
                self.pause_strategy()
                return
            products_seen.add((ex, fut_product_id))
            self._product_futures[(ex, fut_product_id)] = futs
            for fid in futs:
                futures_to_sub.add((ex, fid))

        # 订阅期货
        for ex, fid in sorted(futures_to_sub):
            self.sub_market_data(ex, fid)
        self.state_map.products = len(products_seen)
        self.state_map.futures_subscribed = len(futures_to_sub)

        # 期权：先全订阅用于 warmup 过滤
        option_raw_cache: Dict[Tuple[str, str], List[dict]] = {}
        subscribed_opts: Set[Tuple[str, str]] = set()
        opt_sub_cnt = 0

        for (ex, fut_product_id), futs in self._product_futures.items():
            option_product_ids = _get_option_product_ids(ex, fut_product_id, user_prod=prod_raw)
            if not option_product_ids:
                continue
            for opt_pid in option_product_ids:
                cache_key = (ex, opt_pid)
                if cache_key not in option_raw_cache:
                    try:
                        option_raw_cache[cache_key] = infini.get_instruments_by_product(ex, opt_pid) or []
                    except Exception as e:
                        self.output(f"!! 警告：get_instruments_by_product({ex},{opt_pid}) 失败：{e}")
                        continue
                raw_list = option_raw_cache.get(cache_key, [])
                if not raw_list:
                    continue

                by_u: DefaultDict[str, List[dict]] = defaultdict(list)
                for item in raw_list:
                    if str(item.get("ProductClass", "") or "") not in ("2", "8", "h"):
                        continue
                    u = str(item.get("UnderlyingInstrID", "") or "")
                    if u:
                        by_u[u].append(item)

                for fut in futs:
                    candidates: List[str] = []
                    if ex == "CFFEX":
                        if fut.startswith(fut_product_id):
                            candidates.append(opt_pid + fut[len(fut_product_id) :])
                        candidates.append(opt_pid)
                    else:
                        candidates.append(fut)
                        candidates.append(fut_product_id)

                    chosen_u = ""
                    for c in candidates:
                        if c in by_u:
                            chosen_u = c
                            break
                    if not chosen_u:
                        continue

                    tmp: Dict[float, Dict[str, InstrumentData]] = {}
                    for item in by_u[chosen_u]:
                        opt = InstrumentData(item)
                        if opt.options_type not in ("CALL", "PUT"):
                            continue
                        k = float(opt.strike_price)
                        tmp.setdefault(k, {"C": None, "P": None})
                        if opt.options_type == "CALL":
                            tmp[k]["C"] = opt
                        else:
                            tmp[k]["P"] = opt
                        self._inst[opt.instrument_id] = opt

                    group_key = (ex, fut)
                    for k, legs in tmp.items():
                        c, p = legs.get("C"), legs.get("P")
                        if not c or not p:
                            continue
                        self._pairs_all[group_key][k] = _StrikePair(call=c, put=p)
                        if (c.exchange, c.instrument_id) not in subscribed_opts:
                            self.sub_market_data(c.exchange, c.instrument_id)
                            subscribed_opts.add((c.exchange, c.instrument_id))
                            opt_sub_cnt += 1
                        if (p.exchange, p.instrument_id) not in subscribed_opts:
                            self.sub_market_data(p.exchange, p.instrument_id)
                            subscribed_opts.add((p.exchange, p.instrument_id))
                            opt_sub_cnt += 1

        self.state_map.options_subscribed = opt_sub_cnt
        self.update_status_bar()

    def _find_nearest_future(self, exchange: str, product_id: str, fallback: str) -> str:
        try:
            raw_list = infini.get_instruments_by_product(exchange, product_id) or []
        except Exception:
            return fallback

        futs: List[InstrumentData] = []
        for item in raw_list:
            if str(item.get("ProductClass", "") or "") != "1":
                continue
            inst = InstrumentData(item)
            if inst.product_type != "期货":
                continue
            if not inst.instrument_id or not inst.expire_date:
                continue
            futs.append(inst)
        if not futs:
            return fallback
        futs.sort(key=lambda x: x.expire_date)
        near = futs[0].instrument_id
        self._inst[near] = futs[0]
        return near or fallback

    # ---------------- warmup + 批处理 ----------------
    def _start_warmup_and_snapshot(self) -> None:
        self._warming_up = True
        self.state_map.warmup = f"预热中({WARMUP_SECONDS}s)..."
        self.update_status_bar()

        self._sched.start()
        run_at = datetime.now() + timedelta(seconds=int(WARMUP_SECONDS))
        self._sched.add_job(func=self._finish_warmup_once, trigger="date", id=self._warmup_job_id, run_date=run_at)
        self._sched.add_job(
            func=self._snapshot_once,
            trigger="interval",
            id=self._snapshot_job_id,
            seconds=float(SNAPSHOT_INTERVAL),
            next_run_time=datetime.now(),
        )

    def _finish_warmup_once(self) -> None:
        th = int(OI_THRESHOLD)
        kept_cnt = 0
        unsub_cnt = 0

        for group_key, strike_map in self._pairs_all.items():
            if not strike_map:
                continue
            keep_flags: Dict[float, bool] = {}
            group_kept_any = False

            for k, pair in strike_map.items():
                c_oi = int(self._oi_cache.get(pair.call.instrument_id, 0) or 0)
                p_oi = int(self._oi_cache.get(pair.put.instrument_id, 0) or 0)
                keep = (c_oi > th) or (p_oi > th)
                keep_flags[k] = keep
                if keep:
                    group_kept_any = True

            # 若该月份筛选后为 0，则回退为全保留（更稳）
            if not group_kept_any:
                for k in list(keep_flags.keys()):
                    keep_flags[k] = True

            kept: Dict[float, _StrikePair] = {}
            for k, pair in strike_map.items():
                if keep_flags.get(k, False):
                    kept[k] = pair
                    kept_cnt += 1
                else:
                    self.unsub_market_data(pair.call.exchange, pair.call.instrument_id)
                    self.unsub_market_data(pair.put.exchange, pair.put.instrument_id)
                    unsub_cnt += 2
            if kept:
                self._pairs_kept[group_key] = kept

        self._warming_up = False
        self.state_map.warmup = f"预热完成：保留K={kept_cnt}，退订期权腿={unsub_cnt}"
        self.state_map.strikes_kept = kept_cnt
        self.update_status_bar()

        self._recompute_case2()

    def _snapshot_once(self) -> None:
        if (not self._warming_up) and self._dirty:
            self._dirty = False
            self._recompute_case2()

        # 内置执行器：在批处理点触发（避免每个 tick 都判断）
        if self.is_running:
            self._maybe_execute_best_case2()

        # 预留：后续可在这里加入 case3/case4 的执行路由
        # if self.is_running and (not self.params_map.exec_only_case2):
        #     self._maybe_execute_case3()
        #     self._maybe_execute_case4()

    # ---------------- 监控计算（仅 case2） ----------------
    def _recompute_case2(self) -> None:
        opps: Dict[str, float] = {}
        top_key, top_edge = "", float("-inf")

        for (ex, fut), strike_map in self._pairs_kept.items():
            f_tick = self._ticks.get(fut)
            if not f_tick:
                continue
            f_bid, f_ask = get_valid_bid_ask(f_tick)
            if f_bid <= 0 or f_ask <= 0:
                continue
            f_inst = self._inst.get(fut)
            tick_size = _safe_tick_size(f_inst)
            th2 = float(CASE2_TICKS) * tick_size

            for k, pair in strike_map.items():
                c_tick = self._ticks.get(pair.call.instrument_id)
                p_tick = self._ticks.get(pair.put.instrument_id)
                if not c_tick or not p_tick:
                    continue
                c_bid, c_ask = get_valid_bid_ask(c_tick)
                p_bid, p_ask = get_valid_bid_ask(p_tick)

                syn_short = c_bid - p_ask + k
                syn_long = c_ask - p_bid + k

                pos = float(syn_short - f_ask)
                rev = float(f_bid - syn_long)

                if pos >= th2:
                    key = f"2+|{ex}|{fut}|K={_fmt_k(k)}"
                    opps[key] = pos
                    if pos > top_edge:
                        top_key, top_edge = key, pos
                if rev >= th2:
                    key = f"2-|{ex}|{fut}|K={_fmt_k(k)}"
                    opps[key] = rev
                    if rev > top_edge:
                        top_key, top_edge = key, rev

        self._current_opps = opps
        self.state_map.active_cnt = len(opps)
        self.state_map.top_case2 = f"{top_edge:.4g} | {top_key}" if top_key else ""
        self.update_status_bar()

    # ---------------- 执行器路由（case2） ----------------
    def _maybe_execute_best_case2(self) -> None:
        if not self.params_map.exec_enable:
            return
        if self.state_map.exec_groups_sent >= int(self.params_map.exec_order_count):
            return
        if self.active_priority_order_id is not None:
            return
        now = _now_ts()
        if (now - float(self._last_fire_ts or 0.0)) < float(self.params_map.exec_cooldown_s or 0.0):
            return

        # 选当前机会里 edge 最大的一个
        best_key = ""
        best_edge = float("-inf")
        for k, e in self._current_opps.items():
            if e > best_edge:
                best_key, best_edge = k, float(e)
        if not best_key:
            return

        # 解析 key：2+|EX|FUT|K=xxx
        parts = best_key.split("|")
        if len(parts) < 4:
            return
        head, ex, fut, kseg = parts[0], parts[1], parts[2], parts[3]
        direction: Literal["positive", "reverse"] = "positive" if head.startswith("2+") else "reverse"
        if not kseg.startswith("K="):
            return
        try:
            strike = float(kseg[2:])
        except Exception:
            return

        # 触发阈值：tick -> 价格点差
        f_inst = self._inst.get(fut)
        tick_size = _safe_tick_size(f_inst)
        expected_profit = float(self.params_map.exec_expected_profit_ticks or 0.0) * tick_size
        if best_edge < expected_profit:
            return

        # 组装执行腿
        pair = self._pairs_kept.get((ex, fut), {}).get(strike)
        if not pair or not f_inst:
            return
        self._exec_exchange = ex
        self._exec_strike = strike
        self._exec_direction = direction
        self._exec_legs = {"F": f_inst, "C": pair.call, "P": pair.put}

        ok = self._execute_case2_group(expected_profit=expected_profit)
        if ok:
            self._last_fire_ts = now
            self.state_map.exec_groups_sent += 1
            self.state_map.exec_last = f"{best_key} | edge={best_edge:.4g}"
            self.state_map.exec_status = "已触发下单"
            self.update_status_bar()

    # ---------------- 扩展点：case3/case4（结构预留） ----------------
    def _maybe_execute_case3(self) -> None:
        """
        预留：case3（同月跨K四腿）执行器入口。
        建议实现方式：
        - 从“监控计算”的结果中选择 (fut, sell_k, buy_k) 的最优组合
        - 复用 QuadraArb 的 4腿执行逻辑（两条合成各2腿）
        - 与 case2 共用同一套“并发保护/组数限制/冷却”
        """
        return

    def _maybe_execute_case4(self) -> None:
        """
        预留：case4（跨月昨结基准）执行器入口。
        建议实现方式：
        - 需要同时确定：月份A、月份B、K_s、K_l（与 Monitor 的 key 口径一致）
        - 需要额外对冲腿（B月期货/或另一月合成），建议独立一个执行器类
        """
        return

    def _execute_case2_group(self, expected_profit: float) -> bool:
        """
        复用 TripleArb 的执行思路：
        - 先选“价差最大”的腿当优先腿（spread=ask-bid 最大）
        - 触发级别：Taker > Queue > Passive
        - 优先腿成交后，两段式对冲另外两腿
        """
        try:
            f_inst = self._exec_legs["F"]
            c_inst = self._exec_legs["C"]
            p_inst = self._exec_legs["P"]
        except Exception:
            return False

        f_tick = self._ticks.get(f_inst.instrument_id)
        c_tick = self._ticks.get(c_inst.instrument_id)
        p_tick = self._ticks.get(p_inst.instrument_id)
        if not (f_tick and c_tick and p_tick):
            return False

        f_bid, f_ask = get_valid_bid_ask(f_tick)
        c_bid, c_ask = get_valid_bid_ask(c_tick)
        p_bid, p_ask = get_valid_bid_ask(p_tick)
        if min(f_bid, f_ask, c_bid, c_ask, p_bid, p_ask) <= 0:
            return False

        f_spread = float(f_ask - f_bid)
        c_spread = float(c_ask - c_bid)
        p_spread = float(p_ask - p_bid)
        spreads = {"Future": f_spread, "Call": c_spread, "Put": p_spread}
        priority_leg = max(spreads, key=spreads.get)

        f_q_buy, f_q_sell = queue_prices(f_tick, float(f_inst.price_tick))
        c_q_buy, c_q_sell = queue_prices(c_tick, float(c_inst.price_tick))
        p_q_buy, p_q_sell = queue_prices(p_tick, float(p_inst.price_tick))

        profits = calc_parity_profits(
            priority_leg=priority_leg,  # type: ignore[arg-type]
            f_bid_ask=(f_bid, f_ask),
            c_bid_ask=(c_bid, c_ask),
            p_bid_ask=(p_bid, p_ask),
            f_queue=(f_q_buy, f_q_sell),
            c_queue=(c_q_buy, c_q_sell),
            p_queue=(p_q_buy, p_q_sell),
            strike_price=float(self._exec_strike),
        )

        pos_profit_taker = float(profits["pos_profit_taker"])
        pos_profit_queue = float(profits["pos_profit_queue"])
        pos_profit_passive = float(profits["pos_profit_passive"])
        rev_profit_taker = float(profits["rev_profit_taker"])
        rev_profit_queue = float(profits["rev_profit_queue"])
        rev_profit_passive = float(profits["rev_profit_passive"])

        vol = int(self.params_map.exec_order_volume or 1)
        hedge_limits_pos = make_hedge_limits_for_trigger(
            f_bid_ask=(f_bid, f_ask),
            c_bid_ask=(c_bid, c_ask),
            p_bid_ask=(p_bid, p_ask),
            direction="positive",
        )
        hedge_limits_rev = make_hedge_limits_for_trigger(
            f_bid_ask=(f_bid, f_ask),
            c_bid_ask=(c_bid, c_ask),
            p_bid_ask=(p_bid, p_ask),
            direction="reverse",
        )

        # 仅执行指定方向（来自 case2 key）
        if self._exec_direction == "positive":
            if pos_profit_taker >= expected_profit:
                self._fire_arbitrage("positive", priority_leg, f_ask, c_bid, p_ask, volume=vol, hedge_limits=hedge_limits_pos)
            elif pos_profit_queue >= expected_profit:
                self._fire_arbitrage("positive", priority_leg, f_q_buy, c_q_sell, p_q_buy, volume=vol, hedge_limits=hedge_limits_pos)
            elif pos_profit_passive >= expected_profit:
                self._fire_arbitrage("positive", priority_leg, f_bid, c_ask, p_bid, volume=vol, hedge_limits=hedge_limits_pos)
        else:
            if rev_profit_taker >= expected_profit:
                self._fire_arbitrage("reverse", priority_leg, f_bid, c_ask, p_bid, volume=vol, hedge_limits=hedge_limits_rev)
            elif rev_profit_queue >= expected_profit:
                self._fire_arbitrage("reverse", priority_leg, f_q_sell, c_q_buy, p_q_sell, volume=vol, hedge_limits=hedge_limits_rev)
            elif rev_profit_passive >= expected_profit:
                self._fire_arbitrage("reverse", priority_leg, f_ask, c_bid, p_ask, volume=vol, hedge_limits=hedge_limits_rev)

        return self.active_priority_order_id is not None

    # ---------------- 下单/回报（复用 TripleArb 结构） ----------------
    def _send_order(self, inst: InstrumentData, direction: Literal["buy", "sell"], price: float, volume: int) -> int:
        kwargs = {}
        if self.params_map.investor:
            kwargs["investor"] = self.params_map.investor

        if self.params_map.order_method == "auto":
            oid = smart_order(self, inst.exchange, inst.instrument_id, direction, float(price), int(volume), **kwargs)
        else:
            oid = self.send_order(inst.exchange, inst.instrument_id, direction, float(price), int(volume), **kwargs)
        if oid != -1:
            self.active_order_ids.add(oid)
        return oid

    def _fire_arbitrage(
        self,
        direction: Literal["positive", "reverse"],
        priority_leg: str,
        f_q: float,
        c_q: float,
        p_q: float,
        volume: int,
        hedge_limits: Dict[str, Dict[str, object]] | None = None,
    ) -> None:
        # 将优先腿映射到具体合约与报单方向
        if priority_leg == "Future":
            inst = self._exec_legs["F"]
            price = f_q
            order_dir = "buy" if direction == "positive" else "sell"
        elif priority_leg == "Call":
            inst = self._exec_legs["C"]
            price = c_q
            order_dir = "sell" if direction == "positive" else "buy"
        else:  # Put
            inst = self._exec_legs["P"]
            price = p_q
            order_dir = "buy" if direction == "positive" else "sell"

        oid = self._send_order(inst, order_dir, float(price), int(volume))
        if oid == -1:
            return

        self.active_priority_order_id = oid
        self.order_to_group[oid] = oid
        if self.remaining_volume <= 0:
            self.remaining_volume = int(volume)

        self.order_group_status[oid] = init_group_state(
            direction=direction,
            priority_leg=priority_leg,  # type: ignore[arg-type]
            order_price=float(price),
            order_dir=order_dir,  # type: ignore[arg-type]
            inst_id=inst.instrument_id,
            hedge_limits=hedge_limits or {},
        )

    def on_order(self, order: OrderData) -> None:
        super().on_order(order)
        oid = order.order_id

        final_statuses = ["全成", "撤单", "废单", "错单", "部成部撤", "全部成交", "已撤销"]
        if order.status in final_statuses and oid in self.active_order_ids:
            self.active_order_ids.remove(oid)

        # 优先腿：成交增量 -> 触发对冲
        if oid == self.active_priority_order_id:
            status = self.order_group_status.get(oid)
            if not status:
                return
            diff = update_priority_fill(status, int(order.traded_volume))
            if diff > 0:
                self.remaining_volume -= diff
                self._hedge_remaining_legs(oid, diff)

            if order.status in final_statuses:
                status["finished"] = True
                if self.remaining_volume <= 0 and int(status.get("traded_volume", 0) or 0) > 0:
                    if is_group_hedged(status) and not status.get("pending_hedge_orders"):
                        self._complete_group(oid)
                else:
                    # 撤单且没成交：允许下一次重新触发
                    if order.status in ["已撤销", "撤单"] and int(status.get("traded_volume", 0) or 0) == 0:
                        self.remaining_volume = 0
                    self.active_priority_order_id = None

        # 对冲腿：更新成交量、处理两段式追价
        else:
            for p_oid, status in list(self.order_group_status.items()):
                pending = status.get("pending_hedge_orders", {})
                if not isinstance(pending, dict) or oid not in pending:
                    continue
                info = pending.get(oid) or {}

                # 两段式：撤单回报后补 worst_price
                if info.get("phase") == "requote_cancelling" and order.status in ["已撤销", "撤单"] and int(order.traded_volume) < int(info.get("volume", 0) or 0):
                    chase_vol = int(info.get("volume", 0) or 0) - int(order.traded_volume)
                    inst = info.get("inst")
                    if isinstance(inst, InstrumentData) and chase_vol > 0:
                        new_oid = self._send_order(inst, info.get("direction", "buy"), float(info.get("final_price", 0.0) or 0.0), chase_vol)  # type: ignore[arg-type]
                        if new_oid != -1:
                            self.order_to_group[new_oid] = p_oid
                            pending[new_oid] = {
                                "inst": inst,
                                "direction": info.get("direction"),
                                "final_price": info.get("final_price"),
                                "volume": chase_vol,
                                "phase": "worst",
                            }
                    if oid in pending:
                        del pending[oid]

                # 更新对冲成交量（按订单增量）
                if int(order.traded_volume) > 0:
                    if "hedge_traded_map" not in status:
                        status["hedge_traded_map"] = {}
                    hmap = status.get("hedge_traded_map") or {}
                    old = int(hmap.get(oid, 0) or 0)
                    new = int(order.traded_volume)
                    if new > old:
                        inc = new - old
                        leg_k = self._leg_key_from_inst_id(getattr(info.get("inst"), "instrument_id", ""))
                        if leg_k in ("F", "C", "P"):
                            update_hedge_fill(status, leg_k, inc)  # type: ignore[arg-type]
                        hmap[oid] = new
                        status["hedge_traded_map"] = hmap

                if order.status in final_statuses:
                    if oid in pending:
                        del pending[oid]
                    if status.get("finished") and self.remaining_volume <= 0 and (not pending) and is_group_hedged(status):
                        self._complete_group(p_oid)
                break

    def on_trade(self, trade: TradeData) -> None:
        super().on_trade(trade)
        # 结构版：暂不做均价利润结算（可后续按 TripleArb 的 _try_print_and_finalize 补齐）
        return

    def _leg_key_from_inst_id(self, inst_id: str) -> str:
        try:
            if inst_id == self._exec_legs.get("F").instrument_id:
                return "F"
            if inst_id == self._exec_legs.get("C").instrument_id:
                return "C"
            if inst_id == self._exec_legs.get("P").instrument_id:
                return "P"
        except Exception:
            return ""
        return ""

    def _hedge_remaining_legs(self, priority_oid: int, volume: int) -> None:
        status = self.order_group_status.get(priority_oid)
        if not status:
            return
        direction = status.get("direction", "positive")
        leg = status.get("priority_leg", "")

        tasks: List[Tuple[str, Literal["buy", "sell"]]] = []
        if direction == "positive":
            if leg != "Future":
                tasks.append(("F", "buy"))
            if leg != "Call":
                tasks.append(("C", "sell"))
            if leg != "Put":
                tasks.append(("P", "buy"))
        else:
            if leg != "Future":
                tasks.append(("F", "sell"))
            if leg != "Call":
                tasks.append(("C", "buy"))
            if leg != "Put":
                tasks.append(("P", "sell"))

        pending = status.get("pending_hedge_orders")
        if not isinstance(pending, dict):
            status["pending_hedge_orders"] = {}
            pending = status["pending_hedge_orders"]

        for l_key, d in tasks:
            inst = self._exec_legs[l_key]
            tick = self._ticks.get(inst.instrument_id)
            if not tick:
                continue
            bid, ask = get_valid_bid_ask(tick)
            limit_price = extract_worst_price(status.get("hedge_limits") or {}, l_key)
            if limit_price is None:
                limit_price = ask if d == "buy" else bid

            h = build_hedge_order(
                leg_key=l_key,  # type: ignore[arg-type]
                direction=d,
                bid=bid,
                ask=ask,
                price_tick=float(getattr(inst, "price_tick", 0.0) or 0.0),
                worst_price=float(limit_price),
                volume=int(volume),
            )

            oid = self._send_order(inst, d, float(h.mid_price), int(volume))
            if oid != -1:
                self.order_to_group[oid] = priority_oid
                pending[oid] = {
                    "inst": inst,
                    "direction": d,
                    "final_price": float(h.final_price),
                    "volume": int(h.volume),
                    "phase": "mid",
                    "sent_tick_seq": self._tick_seq,
                }

    def _check_and_requote_hedge_orders(self) -> None:
        for p_oid, status in list(self.order_group_status.items()):
            pending = status.get("pending_hedge_orders", {})
            if not isinstance(pending, dict):
                continue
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

    def _check_and_chase_hedge_orders(self) -> None:
        # 结构版保留接口：如果你希望维持旧逻辑，可在这里复制 TripleArb 的追价实现
        return

    def _check_and_requeue_priority_order(self) -> None:
        if self.active_priority_order_id is None:
            return
        status = self.order_group_status.get(self.active_priority_order_id)
        if not status or status.get("finished"):
            return
        inst_id = str(status.get("inst_id", "") or "")
        tick = self._ticks.get(inst_id)
        if not tick:
            return
        my_price = float(status.get("order_price", 0.0) or 0.0)
        direction = str(status.get("order_dir", "") or "")
        if direction not in ("buy", "sell"):
            return
        # 若被盖过，则撤单让下一次批处理重新触发（结构版：不做“同价重排”）
        bid, ask = get_valid_bid_ask(tick)
        if direction == "buy" and (bid > my_price + 1e-12):
            self.cancel_order(self.active_priority_order_id)
        elif direction == "sell" and (ask < my_price - 1e-12):
            self.cancel_order(self.active_priority_order_id)

    def _complete_group(self, gid: int) -> None:
        # 结构版：认为该组完成，清理状态并允许下一次触发
        self.state_map.exec_status = "组完成"
        self.active_priority_order_id = None
        self.remaining_volume = 0
        # 清理组内对冲挂单记录
        self.order_group_status.pop(gid, None)
        # 执行腿保留（便于调试）；若你希望每组结束后清空，取消注释下一行
        # self._exec_legs.clear()
        self.update_status_bar()


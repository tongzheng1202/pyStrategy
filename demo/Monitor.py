from __future__ import annotations

"""
Monitor.py

一个“只监控不下单”的套利监控策略（类名必须与文件名一致：Monitor）。

设计目标（按用户需求）：
- 计算模式：tick 驱动（on_tick 触发计算）
- 订阅策略：每个品种订阅“主连 + 最近月”两个月份期货
- 期权监控范围：仅监控这两个月份对应的期权；启动时做一次 OI 过滤：
  若某行权价的 CALL 或 PUT 任一总持仓(open_interest) > 10，则保留该行权价，并监控该 K 的 C+P
- 预警展示：当前存在套利空间的机会要明显展示（状态栏 Top）
- 机会记录：上一秒出现但随后消失的机会要记录（按 1 秒粒度快照）

覆盖范围：
- 商品期权：UnderlyingInstrID 通常为期货合约（如 m2605）
- 中金所期权：UnderlyingInstrID 可能是品种ID（如 IH），也可能是期货合约ID（如 IH2601）
"""

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
import csv
import os
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import zipfile
import xml.etree.ElementTree as ET
from typing import DefaultDict, Dict, Iterable, List, Literal, Optional, Set, Tuple

from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import InstrumentData, TickData
from pythongo.core import MarketCenter
from pythongo.utils import Scheduler
from pythongo import infini

from base.quotes import get_valid_bid_ask


OptClass = Literal["2", "8", "h"]  # 期权/股票期权/现货期权
FutClass = Literal["1"]  # 期货

# CFFEX：期货品种ID与期权品种ID通常不同（IF->IO, IH->HO, IM->MO）
_CFFEX_FUT_TO_OPT_PRODUCT: Dict[str, str] = {
    "IF": "IO",
    "IH": "HO",
    "IM": "MO",
}

# ---------------- 策略内置默认值（不暴露到 Params 面板） ----------------
DEFAULT_EXCHANGES: Tuple[str, ...] = ("SHFE", "DCE", "CZCE", "INE", "CFFEX", "GFEX")

OI_THRESHOLD = 10
WARMUP_SECONDS = 5
OI_FALLBACK_KEEP_ALL_IF_NONE = True

# 阈值（tick）
CASE1_TICKS = 1
CASE2_TICKS = 2
CASE3_TICKS = 2
CASE4_TICKS = 2

# 展示：每品种 TopN
PER_PRODUCT_TOP_3LEG = 3
PER_PRODUCT_TOP_4LEG = 3
PER_PRODUCT_TOP_XMON = 3

# 快照/看板刷新
SNAPSHOT_INTERVAL = 0.25
SNAPSHOT_TOP_M = 300

# 导出
EXPORT_DIR = "monitor_output"
SNAPSHOT_CSV = "snapshot.csv"
EVENTS_CSV = "events.csv"
TRIGGERS_JSONL = "triggers.jsonl"
EXPORT_EVENTS_XLSX = True
EVENTS_XLSX = "events.xlsx"

# 看板
DASHBOARD_ENABLE = True
DASHBOARD_BIND = "127.0.0.1"
DASHBOARD_PORT = 18080


@dataclass
class _StrikePair:
    call: InstrumentData
    put: InstrumentData


@dataclass
class _OppLife:
    start_ts: float
    max_edge: float
    last_edge: float


def _now_ts() -> float:
    return datetime.now().timestamp()


def _safe_tick_size(inst: Optional[InstrumentData]) -> float:
    t = float(getattr(inst, "price_tick", 0.0) or 0.0)
    return t if t > 0 else 0.01


def _fmt_k(k: float) -> str:
    # 行权价在国内多数是整数/一位小数，展示时更干净
    if abs(k - round(k)) < 1e-9:
        return str(int(round(k)))
    return f"{k:.2f}".rstrip("0").rstrip(".")


class Params(BaseParams):
    """
    参数映射模型
    仅保留两个需要手动输入的字段：
    - exchange：
        - 为空：全市场（所有交易所）每个“具有期权合约”的品种，监控主连+近月
        - 不为空、instrument_id 为空：该交易所内每个“具有期权合约”的品种，监控主连+近月
        - 不为空、instrument_id 不为空：仅该品种，监控该品种所有月份（期货+期权）
    - instrument_id：品种代码（不含年月），如 DCE 的 m、CFFEX 的 IF/IH/IM 等
    """
    exchange: str = Field(default="", title="交易所(留空=全市场)")
    instrument_id: str = Field(default="", title="品种代码(留空=全品种)")


class State(BaseState):
    # Universe
    products: int = Field(default=0, title="品种数")
    futures_subscribed: int = Field(default=0, title="期货订阅数")
    options_subscribed: int = Field(default=0, title="期权订阅数")
    strikes_kept: int = Field(default=0, title="保留行权价数")
    warmup: str = Field(default="", title="预热状态")

    # 当前机会概览
    active_cnt: int = Field(default=0, title="当前机会数")
    gone_last_sec: int = Field(default=0, title="上周期消失数")

    # Top 展示（“明显展示”）
    top_case1: str = Field(default="", title="1)Top 实值<内在")
    top_case2: str = Field(default="", title="2)Top 平价偏离")
    top_case3: str = Field(default="", title="3)Top 跨K合成")
    top_case4: str = Field(default="", title="4)Top 跨月昨结")

    # 最近消失
    last_gone: str = Field(default="", title="最近消失(摘要)")


class Monitor(BaseStrategy):
    """
    套利监控策略（只预警，不下单）
    """

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()

        # 行情缓存
        self._ticks: Dict[str, TickData] = {}
        self._inst: Dict[str, InstrumentData] = {}

        # 选中的 universe：
        # (exchange, product_id) -> futures list（该品种需要监控的期货合约列表）
        self._product_futures: Dict[Tuple[str, str], List[str]] = {}

        # 每个期货月份的期权对： (exchange, future_id) -> strike -> _StrikePair
        self._pairs_all: DefaultDict[Tuple[str, str], Dict[float, _StrikePair]] = defaultdict(dict)
        self._pairs_kept: DefaultDict[Tuple[str, str], Dict[float, _StrikePair]] = defaultdict(dict)

        # warmup OI 采样（只在启动时一次）
        self._warming_up: bool = False
        self._oi_cache: Dict[str, int] = {}
        self._warmup_job_id = "monitor_warmup_finish"

        # 每秒快照：记录消失机会
        # Scheduler 支持“同名单例”；为避免多个实例互相影响，使用实例级唯一名称
        self._sched = Scheduler(scheduler_name=f"monitor_snapshot_{id(self)}")
        self._snapshot_job_id = "monitor_snapshot"
        self._prev_snapshot_keys: Set[str] = set()
        self._life: Dict[str, _OppLife] = {}
        self._gone_log = deque(maxlen=100)

        # 当前（最近一次计算）机会集合：key -> edge
        self._current_opps: Dict[str, float] = {}
        # 当前机会的价格信息：key -> {"syn_price": float, "fut_price": float}
        # 主要用于三腿（case2）展示：合成期货价格 vs 期货对手价
        self._current_prices: Dict[str, Dict[str, float]] = {}

        # 诊断信息（用于定位“为什么没显示”）
        self._diag: Dict[str, object] = {
            "last_recompute_ts": "",
            "tick_cache_size": 0,
            "pairs_groups": 0,
            "kept_strikes": 0,
            "futures_ready": 0,
            "strikes_with_all_ticks": 0,
            "computed_strikes": 0,
            "opps_cnt": 0,
            "note": "",
        }

        # 输出路径（运行时初始化）
        self._export_dir_abs: str = ""
        self._snapshot_path: str = ""
        self._events_path: str = ""
        self._triggers_path: str = ""
        self._events_header_written: bool = False

        # 本地看板服务（方案A）
        self._dash_httpd: ThreadingHTTPServer | None = None
        self._dash_thread: threading.Thread | None = None

        # 看板使用“内存快照”，避免 CSV 被占用导致网页无数据
        self._last_snapshot_rows: List[Dict[str, str]] = []
        self._snapshot_write_fail_last_ts: float = 0.0

        # 建议2：tick 只缓存 + 标记脏；由 0.25s 定时批处理执行 _recompute
        self._dirty: bool = False
        self._dirty_ts: float = 0.0

        # 触发器：记录已触发的机会，避免重复写入
        self._last_triggered: Dict[str, float] = {}  # key -> last_ts

    # ---------------- 生命周期 ----------------
    def on_start(self) -> None:
        super().on_start()

        self._reset_runtime()
        self._init_export_paths()
        self._start_dashboard_server()
        self._build_universe_and_subscribe()
        self._start_warmup_and_snapshot()

        self.output("Monitor 启动：主连+最近月；启动OI过滤一次；tick驱动计算；快照+事件导出；本地看板可选。")

    def on_stop(self) -> None:
        # 停止定时器并让父类取消订阅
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

        super().on_stop()
        self._stop_dashboard_server()
        self._export_events_xlsx_if_enabled()
        self.output("Monitor 已停止并清理订阅。")

    def on_tick(self, tick: TickData) -> None:
        # 1) 缓存 tick
        self._ticks[tick.instrument_id] = tick

        # 2) warmup 阶段：采集期权 open_interest（只做一次过滤）
        if self._warming_up:
            oi = int(getattr(tick, "open_interest", 0) or 0)
            # 仅对我们订阅的期权腿记录 OI（避免缓存膨胀）
            if tick.instrument_id in self._inst and getattr(self._inst[tick.instrument_id], "options_type", "") in ("CALL", "PUT"):
                self._oi_cache[tick.instrument_id] = oi

        # 3) warmup 未结束时不做计算（避免还没筛选就扫全市场）
        if self._warming_up:
            return

        # 4) 建议2：仅标记脏，等待 0.25s 批处理统一计算一次
        self._dirty = True
        self._dirty_ts = _now_ts()

    # ---------------- 初始化与订阅 ----------------
    def _reset_runtime(self) -> None:
        self._ticks.clear()
        self._inst.clear()
        self._product_futures.clear()
        self._pairs_all.clear()
        self._pairs_kept.clear()
        self._oi_cache.clear()
        self._current_opps.clear()
        self._current_prices.clear()

        self._prev_snapshot_keys.clear()
        self._life.clear()
        self._gone_log.clear()
        self._events_header_written = False

        self.state_map.products = 0
        self.state_map.futures_subscribed = 0
        self.state_map.options_subscribed = 0
        self.state_map.strikes_kept = 0
        self.state_map.warmup = ""
        self.state_map.active_cnt = 0
        self.state_map.gone_last_sec = 0
        self.state_map.top_case1 = ""
        self.state_map.top_case2 = ""
        self.state_map.top_case3 = ""
        self.state_map.top_case4 = ""
        self.state_map.last_gone = ""
        self.update_status_bar()

    def _build_universe_and_subscribe(self) -> None:
        ex_raw = (self.params_map.exchange or "").strip()
        prod_raw = (self.params_map.instrument_id or "").strip()

        # 运行模式：
        # - exchange 为空：全市场（所有交易所）主连+近月
        # - exchange 非空、instrument_id 为空：该交易所主连+近月
        # - exchange 非空、instrument_id 非空：该品种所有月份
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

        # (ex, opt_pid) -> raw_list
        option_raw_cache: Dict[Tuple[str, str], List[dict]] = {}

        def _get_option_product_ids(ex: str, fut_product_id: str, user_prod: str = "") -> Set[str]:
            if ex != "CFFEX":
                return {fut_product_id}
            # CFFEX：若用户传 IO/HO/MO，则直接用；否则用 IF/IH/IM 映射
            if user_prod in {"IO", "HO", "MO"}:
                return {user_prod}
            mapped = _CFFEX_FUT_TO_OPT_PRODUCT.get(fut_product_id, "")
            return {mapped} if mapped else set()

        def _get_fut_product_id_for_cffex(user_prod: str) -> str:
            # 允许用户输入 IO/HO/MO；反推期货品种 IF/IH/IM
            rev = {v: k for k, v in _CFFEX_FUT_TO_OPT_PRODUCT.items()}
            return rev.get(user_prod, user_prod)

        def _list_all_futures(exchange: str, fut_product_id: str) -> List[str]:
            """列出某品种所有月份期货合约（按 ExpireDate 排序）"""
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
            # 全市场/单交易所：用主连反推出品种，并为每个品种取 主连+近月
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
            # 单品种全月份：用户给的是“品种代码（不含年月）”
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

        # 构建期权列表并订阅（先全订阅用于 warmup OI 过滤）
        opt_sub_cnt = 0
        subscribed_opts: Set[Tuple[str, str]] = set()

        for (ex, fut_product_id), futs in self._product_futures.items():
            option_product_ids = _get_option_product_ids(ex, fut_product_id, user_prod=prod_raw)
            if not option_product_ids:
                continue

            for opt_pid in option_product_ids:
                # 拉取一次并缓存
                cache_key = (ex, opt_pid)
                if cache_key not in option_raw_cache:
                    try:
                        raw_list = infini.get_instruments_by_product(ex, opt_pid) or []
                    except Exception as e:
                        self.output(f"!! 警告：get_instruments_by_product({ex},{opt_pid}) 失败：{e}")
                        continue
                    if len(raw_list) > 8000 * 3:
                        raw_list = raw_list[: 8000 * 3]
                    option_raw_cache[cache_key] = raw_list

                raw_list = option_raw_cache.get(cache_key, [])
                if not raw_list:
                    continue

                # 期权按 UnderlyingInstrID 归组，便于多月份复用
                by_u: DefaultDict[str, List[dict]] = defaultdict(list)
                for item in raw_list:
                    if str(item.get("ProductClass", "") or "") not in ("2", "8", "h"):
                        continue
                    u = str(item.get("UnderlyingInstrID", "") or "")
                    if not u:
                        continue
                    by_u[u].append(item)

                # 对每个月份期货，找其对应的 underlying，并生成 pairs
                for fut in futs:
                    # 非 CFFEX：常见 u == fut；也允许 u == fut_product_id
                    # CFFEX：常见 u == IO2603/HO2603/MO2603；并可能出现 u == opt_pid（品种级）
                    candidates: List[str] = []
                    if ex == "CFFEX":
                        if fut.startswith(fut_product_id):
                            candidates.append(opt_pid + fut[len(fut_product_id):])
                        candidates.append(opt_pid)  # 品种级（仅主连/默认归属）
                    else:
                        candidates.append(fut)
                        candidates.append(fut_product_id)

                    # 优先用“月份级 underlying”；如果没有则再尝试品种级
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
        """
        从品种全合约里找“最近月份期货合约”（按 ExpireDate 最小值）。
        找不到则返回 fallback。
        """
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
            if not inst.instrument_id:
                continue
            if not inst.expire_date:
                continue
            futs.append(inst)

        if not futs:
            return fallback

        futs.sort(key=lambda x: x.expire_date)
        near = futs[0].instrument_id
        self._inst[near] = futs[0]
        return near or fallback

    # ---------------- warmup OI 过滤 + 每秒快照 ----------------
    def _start_warmup_and_snapshot(self) -> None:
        self._warming_up = True
        self.state_map.warmup = f"预热中({WARMUP_SECONDS}s)..."
        self.update_status_bar()

        # 启动 scheduler：用于（1）warmup结束回调，（2）每秒快照
        self._sched.start()

        # warmup 结束一次性任务
        run_at = datetime.now() + timedelta(seconds=int(WARMUP_SECONDS))
        self._sched.add_job(
            func=self._finish_warmup_once,
            trigger="date",
            id=self._warmup_job_id,
            run_date=run_at,
        )

        # 每秒快照（记录“上一秒出现又消失”）
        self._sched.add_job(
            func=self._snapshot_once,
            trigger="interval",
            id=self._snapshot_job_id,
            seconds=float(SNAPSHOT_INTERVAL),
            next_run_time=datetime.now(),
        )

    def _finish_warmup_once(self) -> None:
        """
        启动时 OI 过滤一次：
        - 任一腿 open_interest > threshold => 保留该 K，并保留 C+P 两腿
        - 否则退订 C+P
        """
        th = int(OI_THRESHOLD)
        fallback_keep_all = bool(OI_FALLBACK_KEEP_ALL_IF_NONE)

        kept_cnt = 0
        unsub_cnt = 0
        fallback_groups = 0

        # 先计算 keep 集合，再做退订（避免“先退订后发现全删光”导致无法回滚）
        for group_key, strike_map in self._pairs_all.items():
            if not strike_map:
                continue

            keep_flags: Dict[float, bool] = {}
            group_kept_any = False

            for k, pair in strike_map.items():
                c_id = pair.call.instrument_id
                p_id = pair.put.instrument_id
                c_oi = int(self._oi_cache.get(c_id, 0) or 0)
                p_oi = int(self._oi_cache.get(p_id, 0) or 0)
                keep = (c_oi > th) or (p_oi > th)
                keep_flags[k] = keep
                if keep:
                    group_kept_any = True

            # 若该月份筛选后为 0，则回退为“全保留”（默认开启）
            if (not group_kept_any) and fallback_keep_all:
                for k in list(keep_flags.keys()):
                    keep_flags[k] = True
                group_kept_any = True
                fallback_groups += 1

            kept: Dict[float, _StrikePair] = {}
            for k, pair in strike_map.items():
                if keep_flags.get(k, False):
                    kept[k] = pair
                    kept_cnt += 1
                else:
                    # 退订两腿（不再监控该 K）
                    self.unsub_market_data(pair.call.exchange, pair.call.instrument_id)
                    self.unsub_market_data(pair.put.exchange, pair.put.instrument_id)
                    unsub_cnt += 2

            if kept:
                self._pairs_kept[group_key] = kept

        self._warming_up = False
        extra = f"，回退全保留组={fallback_groups}" if fallback_groups else ""
        self.state_map.warmup = f"预热完成：保留K={kept_cnt}，退订期权腿={unsub_cnt}{extra}"
        self.state_map.strikes_kept = kept_cnt
        self.update_status_bar()

        # 预热结束后立刻计算一次，尽快在状态栏看到结果
        self._recompute()

    def _snapshot_once(self) -> None:
        """
        1秒快照：
        - 用当前机会 key 集合与上一秒对比，记录消失机会
        - 同时维护机会生命周期（start/max）
        """
        # 0.25s 批处理：如果本周期有新 tick，则先重算一次
        if (not self._warming_up) and self._dirty:
            self._dirty = False
            self._recompute()

        now = _now_ts()
        curr = set(self._current_opps.keys())

        # 新出现：写触发器（仅三腿 case2）
        for k in (curr - self._prev_snapshot_keys):
            self._maybe_emit_trigger(k)

        # 新出现
        for k in curr:
            edge = float(self._current_opps.get(k, 0.0))
            life = self._life.get(k)
            if not life:
                self._life[k] = _OppLife(start_ts=now, max_edge=edge, last_edge=edge)
            else:
                life.max_edge = max(life.max_edge, edge)
                life.last_edge = edge

        # 消失
        gone = self._prev_snapshot_keys - curr
        gone_cnt = 0
        for k in sorted(gone):
            life = self._life.pop(k, None)
            if not life:
                continue
            gone_cnt += 1
            dur = max(0.0, now - life.start_ts)
            gone_msg = f"{k} | max={life.max_edge:.2f} | dur={dur:.1f}s"
            self._gone_log.appendleft(gone_msg)
            self._append_event_csv(
                key=k,
                edge=life.last_edge,
                max_edge=life.max_edge,
                duration_sec=dur,
            )

        self._prev_snapshot_keys = curr
        self.state_map.gone_last_sec = gone_cnt
        self.state_map.last_gone = self._gone_log[0] if self._gone_log else ""
        self.update_status_bar()

        # 实时快照（覆盖写，供 Excel/外部工具查看）
        self._write_snapshot_csv()

    # ---------------- 输出：CSV ----------------
    def _init_export_paths(self) -> None:
        """
        初始化导出路径：
        - 默认导出到 pyStrategy/monitor_output/
        - snapshot.csv 每秒覆盖写（Excel可用“数据-从文本/CSV”导入并刷新）
        - events.csv 追加写（出现/消失等事件）
        """
        if not bool(getattr(self.params_map, "export_csv", True)):
            self._export_dir_abs = ""
            self._snapshot_path = ""
            self._events_path = ""
            return

        # 以 pyStrategy 目录为基准（本文件在 pyStrategy/demo 下）
        pystrategy_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self._export_dir_abs = os.path.join(pystrategy_dir, EXPORT_DIR)
        os.makedirs(self._export_dir_abs, exist_ok=True)

        self._snapshot_path = os.path.join(self._export_dir_abs, SNAPSHOT_CSV)
        self._events_path = os.path.join(self._export_dir_abs, EVENTS_CSV)
        self._triggers_path = os.path.join(self._export_dir_abs, TRIGGERS_JSONL)

        # 提示一次路径，方便用户找到文件
        self.output(f"[Monitor] CSV导出目录：{self._export_dir_abs}")

    def _maybe_emit_trigger(self, key: str) -> None:
        """
        触发器输出（给 Auto* 执行策略用）：
        - 3LEG：三腿（case2：2+ / 2-） -> AutoTripleArb
        - 4LEG：四腿（case3） -> AutoQuadraArb（同一期货不同K，用 QuadraArb 的 Syn1/Syn2 表示）
        - IMON_3LEG：跨月对冲版三腿（由 case2 + 同品种另一月份期货组成） -> AutoInterMonthParityArb
        - XMON：跨月合成（case4）目前仅记录（可后续接入专用执行策略）
        """
        if not self._triggers_path:
            return

        meta = self._parse_key(key)
        case = meta.get("case", "")
        now = _now_ts()

        # 去重：同一个 key 1 秒内最多触发一次（应对批量错误单）
        last = float(self._last_triggered.get(key, 0.0) or 0.0)
        if (now - last) < 1.0:
            return
        self._last_triggered[key] = now

        def _edge_ticks_for_fut(fut_id: str, edge: float) -> float:
            inst = self._inst.get(fut_id)
            tick_size = float(getattr(inst, "price_tick", 0.0) or 0.0) if inst else 0.0
            return (edge / tick_size) if tick_size else 0.0

        def _write(payload: dict) -> None:
            try:
                with open(self._triggers_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False) + "\n")
            except Exception as e:
                if _now_ts() - self._snapshot_write_fail_last_ts > 2.0:
                    self._snapshot_write_fail_last_ts = _now_ts()
                    self.output(f"!! triggers 写入失败：{e}")

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

        if case == "2":
            fut = meta.get("future", "")
            ex = meta.get("exchange", "")
            edge = float(self._current_opps.get(key, 0.0) or 0.0)
            edge_ticks = _edge_ticks_for_fut(fut, edge)

            direction = "positive" if meta.get("dir") == "+" else "reverse"
            strike = None
            try:
                if meta.get("k"):
                    strike = float(meta["k"])
            except Exception:
                strike = None

            # 3LEG（AutoTripleArb）
            _write(
                {
                    "ts": ts,
                    "kind": "3LEG",
                    "exchange": ex,
                    "future": fut,
                    "strike": strike,
                    "direction": direction,
                    "edge": edge,
                    "edge_ticks": edge_ticks,
                    "syn_price": self._current_prices.get(key, {}).get("syn_price", None),
                    "fut_price": self._current_prices.get(key, {}).get("fut_price", None),
                    "raw_key": key,
                }
            )

            # IMON_3LEG（AutoInterMonthParityArb）：为该月份选择一个同品种的“对冲月份期货”
            inst = self._inst.get(fut)
            prod_id = str(getattr(inst, "product_id", "") or "") if inst else ""
            futs = self._product_futures.get((ex, prod_id), []) if prod_id else []
            hedge_fut = ""
            if futs and len(futs) >= 2 and fut in futs:
                i = futs.index(fut)
                if i + 1 < len(futs):
                    hedge_fut = futs[i + 1]
                elif i - 1 >= 0:
                    hedge_fut = futs[i - 1]
            if hedge_fut:
                _write(
                    {
                        "ts": ts,
                        "kind": "IMON_3LEG",
                        "exchange": ex,
                        "underlying_a": fut,
                        "underlying_b": hedge_fut,
                        "strike": strike,
                        "direction": direction,
                        "edge": edge,
                        "edge_ticks": edge_ticks,
                        "raw_key": key,
                    }
                )
            return

        if case == "3":
            fut = meta.get("future", "")
            ex = meta.get("exchange", "")
            edge = float(self._current_opps.get(key, 0.0) or 0.0)
            edge_ticks = _edge_ticks_for_fut(fut, edge)
            s, l = self._parse_sl_from_extra(meta.get("extra", ""))
            try:
                strike_sell = float(s) if s else None
                strike_buy = float(l) if l else None
            except Exception:
                strike_sell, strike_buy = None, None

            _write(
                {
                    "ts": ts,
                    "kind": "4LEG",
                    "exchange": ex,
                    "future": fut,
                    "strike_sell": strike_sell,
                    "strike_buy": strike_buy,
                    "edge": edge,
                    "edge_ticks": edge_ticks,
                    "raw_key": key,
                }
            )
            return

        if case == "4":
            ex = meta.get("exchange", "")
            product = meta.get("product", "")
            edge = float(self._current_opps.get(key, 0.0) or 0.0)
            # futA->futB 在 extra 的第一段
            extra = meta.get("extra", "")
            first = extra.split("|")[0] if extra else ""
            fut_a, fut_b = "", ""
            if "->" in first:
                fut_a, fut_b = first.split("->", 1)
            s, l = self._parse_sl_from_extra(extra)
            try:
                strike_sell = float(s) if s else None
                strike_buy = float(l) if l else None
            except Exception:
                strike_sell, strike_buy = None, None
            edge_ticks = _edge_ticks_for_fut(fut_a, edge) if fut_a else 0.0

            _write(
                {
                    "ts": ts,
                    "kind": "XMON",
                    "exchange": ex,
                    "product": product,
                    "future_a": fut_a,
                    "future_b": fut_b,
                    "strike_sell": strike_sell,
                    "strike_buy": strike_buy,
                    "edge": edge,
                    "edge_ticks": edge_ticks,
                    "raw_key": key,
                }
            )
            return

    @staticmethod
    def _parse_key(key: str) -> Dict[str, str]:
        """
        解析内部 key（形如 '2+|EX|FUT|K=xxx'）为字段，用于导出。
        """
        parts = key.split("|")
        out: Dict[str, str] = {"raw": key, "case": "", "dir": "", "exchange": "", "future": "", "product": "", "k": "", "extra": ""}
        if not parts:
            return out

        head = parts[0]
        out["case"] = head[:1]  # 1/2/3/4
        out["dir"] = head[1:]   # C/P 或 +/- 或空

        # 不同 case 的后续字段格式不一：尽量兼容
        if len(parts) >= 2:
            out["exchange"] = parts[1]
        if len(parts) >= 3:
            # case4 第3段是 product_id；其余通常是 future_id
            if out["case"] == "4":
                out["product"] = parts[2]
            else:
                out["future"] = parts[2]
        if len(parts) >= 4:
            # 常见：K=xxx / S=xxx / L=xxx / FUT->FUT 等
            out["extra"] = "|".join(parts[3:])
            # 抽取 K=（若存在）
            for seg in parts[3:]:
                if seg.startswith("K="):
                    out["k"] = seg[2:]
                    break
        return out

    @staticmethod
    def _parse_sl_from_extra(extra: str) -> Tuple[str, str]:
        """
        从 extra（形如 'S=2400|L=2450' 或 '...|S=..|L=..'）解析两个行权价。
        返回 (S, L)，解析不到则返回 ("","")。
        """
        if not extra:
            return "", ""
        s = ""
        l = ""
        for seg in extra.split("|"):
            seg = seg.strip()
            if seg.startswith("S="):
                s = seg[2:].strip()
            elif seg.startswith("L="):
                l = seg[2:].strip()
        return s, l

    @staticmethod
    def _arb_type_from_case(case: str) -> str:
        if case == "2":
            return "三腿套利"
        if case == "3":
            return "四腿套利"
        if case == "4":
            return "跨月套利"
        return ""

    def _write_snapshot_csv(self) -> None:
        # 生成 rows（先更新“内存快照”，看板永远可用）
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 展示规则（按品种）：
        # - 三腿：case2（2+ / 2-）每品种 TopN
        # - 四腿：case3（3）每品种 TopN
        # - 跨月：case4（4）每品种 TopN
        top3_3leg = int(PER_PRODUCT_TOP_3LEG)
        top3_4leg = int(PER_PRODUCT_TOP_4LEG)
        top3_xm = int(PER_PRODUCT_TOP_XMON)

        # product -> {"3leg": [(key,edge)], "4leg": [(key,edge)], "xmon":[(key,edge)]}
        buckets: Dict[str, Dict[str, List[Tuple[str, float]]]] = defaultdict(lambda: {"3leg": [], "4leg": [], "xmon": []})

        for key, edge in self._current_opps.items():
            meta = self._parse_key(key)
            case = meta.get("case", "")

            # 只展示 三腿/四腿/跨月，其他类型不进快照（避免噪音）
            if case not in {"2", "3", "4"}:
                continue

            # product 取不到时，用 future 的 product_id 兜底
            product = meta.get("product", "") or ""
            fut = meta.get("future", "") or ""
            if (not product) and fut:
                inst = self._inst.get(fut)
                product = str(getattr(inst, "product_id", "") or "")
            if not product:
                product = "UNKNOWN"

            if case == "2":
                buckets[product]["3leg"].append((key, float(edge)))
            elif case == "3":
                buckets[product]["4leg"].append((key, float(edge)))
            elif case == "4":
                buckets[product]["xmon"].append((key, float(edge)))

        # 对每个品种分别取 Top3，然后合并后做全局 TopM 限制
        picked: List[Tuple[str, float]] = []
        for product, d in buckets.items():
            d["3leg"].sort(key=lambda kv: kv[1], reverse=True)
            d["4leg"].sort(key=lambda kv: kv[1], reverse=True)
            d["xmon"].sort(key=lambda kv: kv[1], reverse=True)
            picked.extend(d["3leg"][:top3_3leg])
            picked.extend(d["4leg"][:top3_4leg])
            picked.extend(d["xmon"][:top3_xm])

        top_m = int(SNAPSHOT_TOP_M)
        picked.sort(key=lambda kv: kv[1], reverse=True)
        items = picked[:top_m]

        rows: List[Dict[str, str]] = []
        for key, edge in items:
            meta = self._parse_key(key)
            life = self._life.get(key)
            dur = ""
            max_edge = ""
            if life:
                dur = f"{max(0.0, _now_ts() - life.start_ts):.1f}"
                max_edge = f"{life.max_edge:.6g}"

            # 展示：四腿/跨月在 k 列显示两个行权价（从 extra 解析）
            case = meta.get("case", "")
            k_disp = meta.get("k", "")
            if case in {"3", "4"}:
                s, l = self._parse_sl_from_extra(meta.get("extra", ""))
                if s or l:
                    # 用 “S/L” 展示两档（卖档/买档）
                    k_disp = f"{s}/{l}".strip("/")

            rows.append(
                {
                    "ts": now_str,
                    "edge": f"{edge:.6g}",
                    "max_edge": max_edge,
                    "dur_sec": dur,
                    "arb_type": self._arb_type_from_case(case),
                    "case": meta["case"],
                    "dir": meta["dir"],
                    "exchange": meta["exchange"],
                    "future": meta["future"],
                    "product": meta["product"],
                    "k": k_disp,
                    "syn_price": (
                        f"{self._current_prices.get(key, {}).get('syn_price', '')}"
                        if key in self._current_prices
                        else ""
                    ),
                    "fut_price": (
                        f"{self._current_prices.get(key, {}).get('fut_price', '')}"
                        if key in self._current_prices
                        else ""
                    ),
                    "extra": meta["extra"],
                    "raw_key": meta["raw"],
                }
            )

        self._last_snapshot_rows = rows
        if self._dash_httpd is not None:
            try:
                self._dash_httpd.snapshot_rows = rows  # type: ignore[attr-defined]
            except Exception:
                pass

        # 写盘是“可选/尽力而为”：文件被占用时（WinError 5）不影响网页
        if not self._snapshot_path:
            return
        fieldnames = [
            "ts",
            "edge",
            "max_edge",
            "dur_sec",
            "arb_type",
            "case",
            "dir",
            "exchange",
            "future",
            "product",
            "k",
            "syn_price",
            "fut_price",
            "extra",
            "raw_key",
        ]
        try:
            tmp_path = self._snapshot_path + ".tmp"
            with open(tmp_path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                w.writerows(rows)
            os.replace(tmp_path, self._snapshot_path)
        except PermissionError as e:
            # Windows: snapshot.csv 被 Excel/编辑器占用时，os.replace 会失败
            now = _now_ts()
            if now - self._snapshot_write_fail_last_ts > 2.0:
                self._snapshot_write_fail_last_ts = now
                self.output(f"!! CSV快照写入失败(文件可能被占用)：{e}")
        except Exception as e:
            now = _now_ts()
            if now - self._snapshot_write_fail_last_ts > 2.0:
                self._snapshot_write_fail_last_ts = now
                self.output(f"!! CSV快照写入失败：{e}")

    def _append_event_csv(
        self,
        key: str,
        edge: float,
        max_edge: float,
        duration_sec: float,
    ) -> None:
        if not self._events_path:
            return

        meta = self._parse_key(key)
        row = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "edge": f"{float(edge):.6g}",
            "max_edge": f"{float(max_edge):.6g}",
            "dur_sec": f"{float(duration_sec):.1f}",
            "case": meta["case"],
            "dir": meta["dir"],
            "exchange": meta["exchange"],
            "future": meta["future"],
            "product": meta["product"],
            "k": meta["k"],
            "raw_key": meta["raw"],
        }

        # 用户要求：events.csv 不保留 event / extra 两列
        fieldnames = ["ts", "edge", "max_edge", "dur_sec", "case", "dir", "exchange", "future", "product", "k", "raw_key"]
        try:
            # 首次写入补 header（追加模式）
            file_exists = os.path.exists(self._events_path)
            with open(self._events_path, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                if (not file_exists) and (not self._events_header_written):
                    w.writeheader()
                    self._events_header_written = True
                w.writerow(row)
        except Exception as e:
            self.output(f"!! CSV事件写入失败：{e}")

    # ---------------- 方案A：本地浏览器看板 ----------------
    def _start_dashboard_server(self) -> None:
        """
        启动本地 HTTP 看板：
        - /            -> HTML 页面（JS 250ms 拉取 /snapshot.json 并渲染）
        - /snapshot.json -> 读取 snapshot.csv 并转为 JSON
        - /events.csv /snapshot.csv -> 直接下载
        """
        if not bool(DASHBOARD_ENABLE):
            return
        if not self._export_dir_abs:
            # 需要导出目录
            return
        if self._dash_httpd is not None:
            return

        bind = str(DASHBOARD_BIND)
        port = int(DASHBOARD_PORT)

        export_dir = self._export_dir_abs
        snapshot_path = self._snapshot_path
        events_path = self._events_path

        html = self._dashboard_html(
            interval_ms=int(float(SNAPSHOT_INTERVAL) * 1000),
            title="Monitor Dashboard",
        )

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                try:
                    path = urlparse(self.path).path  # ignore query string

                    if path in ("/", "/index.html"):
                        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                        return

                    if path == "/snapshot.json":
                        # 优先读“内存快照”，避免文件锁导致无数据
                        rows = []
                        try:
                            rows = list(getattr(self.server, "snapshot_rows", []))
                        except Exception:
                            rows = []
                        if not rows and snapshot_path and os.path.exists(snapshot_path):
                            # 兜底：读文件
                            with open(snapshot_path, "r", encoding="utf-8-sig", newline="") as f:
                                r = csv.DictReader(f)
                                rows = [row for row in r]
                        self._send(200, json.dumps({"rows": rows}).encode("utf-8"), "application/json; charset=utf-8")
                        return

                    if path == "/stats.json":
                        # 诊断信息：帮助定位“为什么没机会/没显示”
                        self._send(200, json.dumps({"stats": self.server.stats}).encode("utf-8"), "application/json; charset=utf-8")
                        return

                    if path == "/snapshot.csv":
                        if snapshot_path and os.path.exists(snapshot_path):
                            with open(snapshot_path, "rb") as f:
                                self._send(200, f.read(), "text/csv; charset=utf-8")
                            return
                        self._send(404, json.dumps({"error": "snapshot.csv not found"}).encode("utf-8"), "application/json; charset=utf-8")
                        return

                    if path == "/events.csv":
                        if events_path and os.path.exists(events_path):
                            with open(events_path, "rb") as f:
                                self._send(200, f.read(), "text/csv; charset=utf-8")
                            return
                        self._send(404, json.dumps({"error": "events.csv not found"}).encode("utf-8"), "application/json; charset=utf-8")
                        return

                    if path == "/health":
                        self._send(200, b"ok", "text/plain; charset=utf-8")
                        return

                    self._send(404, json.dumps({"error": "not found", "path": path}).encode("utf-8"), "application/json; charset=utf-8")
                except Exception as e:
                    self._send(500, json.dumps({"error": str(e)}).encode("utf-8", errors="ignore"), "application/json; charset=utf-8")

            # 降低控制台噪音
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        try:
            httpd = ThreadingHTTPServer((bind, port), Handler)
        except Exception as e:
            self.output(f"!! 看板启动失败：{bind}:{port} | {e}")
            return

        # 注入 stats（给 Handler 用）
        httpd.stats = {}  # type: ignore[attr-defined]
        httpd.snapshot_rows = []  # type: ignore[attr-defined]
        self._dash_httpd = httpd
        t = threading.Thread(target=httpd.serve_forever, name=f"monitor_dash_{id(self)}", daemon=True)
        self._dash_thread = t
        t.start()

        self.output(f"[Monitor] 本地看板已启动：http://{bind}:{port} （浏览器打开）")
        self.output(f"[Monitor] 快照/事件文件：{export_dir}")

    def _stop_dashboard_server(self) -> None:
        if self._dash_httpd is None:
            return
        try:
            self._dash_httpd.shutdown()
        except Exception:
            pass
        try:
            self._dash_httpd.server_close()
        except Exception:
            pass
        self._dash_httpd = None
        self._dash_thread = None

    @staticmethod
    def _dashboard_html(interval_ms: int, title: str) -> str:
        # 一个极简 dashboard：每 interval_ms 拉取 snapshot.json，渲染 top 表格，并高亮变化
        interval_ms = max(50, int(interval_ms))
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>{title}</title>
  <style>
    body {{ font-family: Arial, "Microsoft YaHei", sans-serif; margin: 12px; background: #0b0f14; color: #d6deeb; }}
    .row {{ display:flex; gap:12px; align-items:baseline; flex-wrap:wrap; }}
    .pill {{ padding: 4px 10px; border-radius: 999px; background:#121a24; border:1px solid #1c2a3a; }}
    a {{ color:#7aa2f7; }}
    table {{ width:100%; border-collapse: collapse; margin-top: 10px; }}
    th, td {{ border-bottom: 1px solid #1c2a3a; padding: 6px 8px; font-size: 12px; }}
    th {{ text-align:left; color:#9db0c9; position: sticky; top: 0; background:#0b0f14; }}
    tr.new {{ background: rgba(122,162,247,0.12); }}
    tr.up  {{ background: rgba(76,175,80,0.12); }}
    tr.down{{ background: rgba(244,67,54,0.12); }}
    .muted {{ color:#8aa2bd; }}
    .right {{ text-align:right; }}
  </style>
</head>
<body>
  <div class="row">
    <div class="pill"><b>Monitor Dashboard</b></div>
    <div class="pill">刷新间隔：<b>{interval_ms}ms</b></div>
    <div class="pill">下载：<a href="/snapshot.csv" target="_blank">snapshot.csv</a> | <a href="/events.csv" target="_blank">events.csv</a></div>
    <div class="pill muted" id="status">加载中...</div>
    <div class="pill muted" id="stats">stats: ...</div>
  </div>

  <table>
    <thead>
      <tr>
        <th class="right">edge</th>
        <th class="right">max_edge</th>
        <th class="right">dur(s)</th>
        <th>arb_type</th>
        <th>dir</th>
        <th>future</th>
        <th>product</th>
        <th>k</th>
        <th class="right">syn_price</th>
        <th class="right">fut_price</th>
        <th>extra</th>
      </tr>
    </thead>
    <tbody id="tbody"></tbody>
  </table>

  <script>
    const interval = {interval_ms};
    let prev = new Map(); // raw_key -> edge
    let lastTs = "";

    function fmt(x) {{
      if (x === null || x === undefined) return "";
      return String(x);
    }}

    function render(rows) {{
      const tb = document.getElementById("tbody");
      tb.innerHTML = "";
      const nowMap = new Map();

      for (const r of rows) {{
        const key = r.raw_key || r.raw_key === "" ? r.raw_key : (r.raw_key || r.raw_key);
        const edge = parseFloat(r.edge || "0");
        nowMap.set(key, edge);

        const tr = document.createElement("tr");
        const prevEdge = prev.get(key);
        if (prevEdge === undefined) tr.className = "new";
        else if (edge > prevEdge + 1e-12) tr.className = "up";
        else if (edge < prevEdge - 1e-12) tr.className = "down";

        tr.innerHTML = `
          <td class="right"><b>${{fmt(r.edge)}}</b></td>
          <td class="right">${{fmt(r.max_edge)}}</td>
          <td class="right">${{fmt(r.dur_sec)}}</td>
          <td>${{fmt(r.arb_type)}}</td>
          <td>${{fmt(r.dir)}}</td>
          <td>${{fmt(r.future)}}</td>
          <td>${{fmt(r.product)}}</td>
          <td>${{fmt(r.k)}}</td>
          <td class="right">${{fmt(r.syn_price)}}</td>
          <td class="right">${{fmt(r.fut_price)}}</td>
          <td>${{fmt(r.extra)}}</td>
        `;
        tb.appendChild(tr);
        lastTs = r.ts || lastTs;
      }}

      prev = nowMap;
      document.getElementById("status").textContent = `最新快照：${{lastTs}} | 行数：${{rows.length}}`;
    }}

    async function tick() {{
      try {{
        const res = await fetch(`/snapshot.json?_=${{Date.now()}}`, {{ cache: "no-store" }});
        const j = await res.json();
        render(j.rows || []);

        // stats
        const rs = await fetch(`/stats.json?_=${{Date.now()}}`, {{ cache: "no-store" }});
        const js = await rs.json();
        const s = js.stats || {{}};
        document.getElementById("stats").textContent =
          `tick_cache=${{s.tick_cache_size||0}} | futures_ready=${{s.futures_ready||0}} | strikes_kept=${{s.kept_strikes||0}} | ` +
          `strikes_all_ticks=${{s.strikes_with_all_ticks||0}} | opps=${{s.opps_cnt||0}} | last=${{s.last_recompute_ts||""}}` +
          (s.note ? (" | " + s.note) : "");
      }} catch (e) {{
        document.getElementById("status").textContent = "拉取失败：" + e;
      }} finally {{
        setTimeout(tick, interval);
      }}
    }}

    tick();
  </script>
</body>
</html>
"""

    # ---------------- 导出：events.xlsx（无第三方依赖） ----------------
    def _export_events_xlsx_if_enabled(self) -> None:
        if not self._events_path:
            return
        if not bool(EXPORT_EVENTS_XLSX):
            return
        try:
            xlsx_path = os.path.join(self._export_dir_abs, EVENTS_XLSX)
            # 用户要求：xlsx 不需要 event 与 extra 两列
            self._events_csv_to_xlsx_filtered(
                csv_path=self._events_path,
                xlsx_path=xlsx_path,
                sheet_name="events",
                drop_cols={"event", "extra"},
            )
            self.output(f"[Monitor] events.xlsx 已生成：{xlsx_path}")
        except Exception as e:
            self.output(f"!! events.xlsx 生成失败：{e}")

    @staticmethod
    def _events_csv_to_xlsx_filtered(
        csv_path: str,
        xlsx_path: str,
        sheet_name: str,
        drop_cols: Set[str],
    ) -> None:
        """
        读取 events.csv（含表头）并导出 xlsx，过滤指定列。
        """
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            r = csv.DictReader(f)
            fieldnames = [c for c in (r.fieldnames or []) if c not in drop_cols]
            rows = []
            for row in r:
                rows.append([row.get(c, "") for c in fieldnames])

        data = [fieldnames] + rows if fieldnames else [["empty"]]
        Monitor._table_to_xlsx_inline_strings(data, xlsx_path, sheet_name=sheet_name)

    @staticmethod
    def _table_to_xlsx_inline_strings(table: List[List[str]], xlsx_path: str, sheet_name: str = "Sheet1") -> None:
        """
        将二维表（首行为表头）写为最小可用 xlsx（inlineStr）。
        """
        if not table:
            table = [["empty"]]

        def esc(s: str) -> str:
            return (
                s.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
            )

        ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        ET.register_namespace("", ns["main"])

        worksheet = ET.Element(f"{{{ns['main']}}}worksheet")
        sheetData = ET.SubElement(worksheet, f"{{{ns['main']}}}sheetData")

        for r_idx, row in enumerate(table, start=1):
            r_el = ET.SubElement(sheetData, f"{{{ns['main']}}}row", {"r": str(r_idx)})
            for c_idx, val in enumerate(row, start=1):
                col = ""
                n = c_idx
                while n:
                    n, rem = divmod(n - 1, 26)
                    col = chr(65 + rem) + col
                cell_ref = f"{col}{r_idx}"
                c_el = ET.SubElement(r_el, f"{{{ns['main']}}}c", {"r": cell_ref, "t": "inlineStr"})
                is_el = ET.SubElement(c_el, f"{{{ns['main']}}}is")
                t_el = ET.SubElement(is_el, f"{{{ns['main']}}}t")
                t_el.text = esc(str(val))

        sheet_xml = ET.tostring(worksheet, encoding="utf-8", xml_declaration=True)

        content_types = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>
"""
        rels = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>
"""
        workbook = f"""<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="{sheet_name}" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>
"""
        wb_rels = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>
"""

        tmp = xlsx_path + ".tmp"
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", content_types)
            z.writestr("_rels/.rels", rels)
            z.writestr("xl/workbook.xml", workbook)
            z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            z.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        os.replace(tmp, xlsx_path)

    @staticmethod
    def _csv_to_xlsx_inline_strings(csv_path: str, xlsx_path: str, sheet_name: str = "Sheet1") -> None:
        """
        将 CSV 转为最小可用的 .xlsx（纯标准库实现）：
        - 用 inlineStr，避免 sharedStrings 复杂度
        - 所有单元格写为“文本”，便于稳定打开
        """
        # 读 CSV
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            data = [row for row in reader]
        if not data:
            data = [["empty"]]

        def esc(s: str) -> str:
            # Excel XML 里需要转义
            return (
                s.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
            )

        # 生成 sheet XML
        ns = {
            "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        }
        ET.register_namespace("", ns["main"])

        worksheet = ET.Element(f"{{{ns['main']}}}worksheet")
        sheetData = ET.SubElement(worksheet, f"{{{ns['main']}}}sheetData")

        for r_idx, row in enumerate(data, start=1):
            r_el = ET.SubElement(sheetData, f"{{{ns['main']}}}row", {"r": str(r_idx)})
            for c_idx, val in enumerate(row, start=1):
                # 列号转 A1
                col = ""
                n = c_idx
                while n:
                    n, rem = divmod(n - 1, 26)
                    col = chr(65 + rem) + col
                cell_ref = f"{col}{r_idx}"
                c_el = ET.SubElement(r_el, f"{{{ns['main']}}}c", {"r": cell_ref, "t": "inlineStr"})
                is_el = ET.SubElement(c_el, f"{{{ns['main']}}}is")
                t_el = ET.SubElement(is_el, f"{{{ns['main']}}}t")
                t_el.text = esc(str(val))

        sheet_xml = ET.tostring(worksheet, encoding="utf-8", xml_declaration=True)

        # 模板 XML（最小集合）
        content_types = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>
"""
        rels = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>
"""
        workbook = f"""<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="{sheet_name}" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>
"""
        wb_rels = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>
"""

        # 写 xlsx（zip）
        tmp = xlsx_path + ".tmp"
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", content_types)
            z.writestr("_rels/.rels", rels)
            z.writestr("xl/workbook.xml", workbook)
            z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            z.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        os.replace(tmp, xlsx_path)

    # ---------------- 核心计算（tick驱动） ----------------
    def _recompute(self) -> None:
        """
        计算四类机会：
        1) 实值期权 ask < 期货内在价值
        2) 合成期货 vs 期货对手盘偏离
        3) 同月跨K：max(syn_short)-min(syn_long)
        4) 跨月：对比昨结价差基准
        """
        opps: Dict[str, float] = {}
        prices: Dict[str, Dict[str, float]] = {}

        # ---- 诊断统计 ----
        tick_cache_size = len(self._ticks)
        kept_strikes_total = sum(len(v) for v in self._pairs_kept.values())
        futures_ready = 0
        strikes_with_all_ticks = 0
        computed_strikes = 0

        # Top 机会（全局取最大 edge）
        top1_key, top1_edge = "", float("-inf")
        top2_key, top2_edge = "", float("-inf")
        top3_key, top3_edge = "", float("-inf")
        top4_key, top4_edge = "", float("-inf")

        # 诊断：即使没过阈值，也记录全局“最大原始 case2 偏离”（帮助判断阈值/口径问题）
        best_case2_raw_key = ""
        best_case2_raw_val = float("-inf")

        # 为 case4 先收集每个 (exchange, product_id) 的两个月份“最佳合成买卖”
        # product_key -> month_id -> (best_sell_syn_short, sell_k, best_buy_syn_long, buy_k, pre_settle, tick_size)
        best_by_product: DefaultDict[Tuple[str, str], Dict[str, Tuple[float, float, float, float, float, float]]] = defaultdict(dict)

        # ---- case1/2/3：在每个期货月份内扫描行权价 ----
        for (ex, fut), strike_map in self._pairs_kept.items():
            f_tick = self._ticks.get(fut)
            if not f_tick:
                continue
            futures_ready += 1
            f_bid, f_ask = get_valid_bid_ask(f_tick)
            if f_bid <= 0 or f_ask <= 0:
                continue

            f_inst = self._inst.get(fut)
            tick_size = _safe_tick_size(f_inst)

            th1 = float(CASE1_TICKS) * tick_size
            th2 = float(CASE2_TICKS) * tick_size
            th3 = float(CASE3_TICKS) * tick_size

            best_syn_short = float("-inf")
            best_syn_short_k = 0.0
            best_syn_long = float("inf")
            best_syn_long_k = 0.0

            for k, pair in strike_map.items():
                c_tick = self._ticks.get(pair.call.instrument_id)
                p_tick = self._ticks.get(pair.put.instrument_id)
                if not c_tick or not p_tick:
                    continue
                strikes_with_all_ticks += 1

                c_bid, c_ask = get_valid_bid_ask(c_tick)
                p_bid, p_ask = get_valid_bid_ask(p_tick)

                # 合成期货（严格对手盘口径）
                syn_short = c_bid - p_ask + k  # 合成“可卖”
                syn_long = c_ask - p_bid + k   # 合成“可买”
                computed_strikes += 1

                # case1：实值期权 ask < 内在价值
                # CALL：F_bid - K - C_ask
                if f_bid > k:
                    edge = float(f_bid - k - c_ask)
                    if edge >= th1:
                        key = f"1C|{ex}|{fut}|K={_fmt_k(k)}"
                        opps[key] = edge
                        if edge > top1_edge:
                            top1_key, top1_edge = key, edge
                # PUT：K - F_ask - P_ask
                if k > f_ask:
                    edge = float(k - f_ask - p_ask)
                    if edge >= th1:
                        key = f"1P|{ex}|{fut}|K={_fmt_k(k)}"
                        opps[key] = edge
                        if edge > top1_edge:
                            top1_key, top1_edge = key, edge

                # case2：平价偏离
                pos = float(syn_short - f_ask)   # 正向：卖合成 - 买期货
                rev = float(f_bid - syn_long)    # 反向：卖期货 - 买合成

                # raw best（不过滤）
                if pos > best_case2_raw_val:
                    best_case2_raw_val = pos
                    best_case2_raw_key = f"2+|{ex}|{fut}|K={_fmt_k(k)}"
                if rev > best_case2_raw_val:
                    best_case2_raw_val = rev
                    best_case2_raw_key = f"2-|{ex}|{fut}|K={_fmt_k(k)}"
                if pos >= th2:
                    key = f"2+|{ex}|{fut}|K={_fmt_k(k)}"
                    opps[key] = pos
                    prices[key] = {"syn_price": float(syn_short), "fut_price": float(f_ask)}
                    if pos > top2_edge:
                        top2_key, top2_edge = key, pos
                if rev >= th2:
                    key = f"2-|{ex}|{fut}|K={_fmt_k(k)}"
                    opps[key] = rev
                    prices[key] = {"syn_price": float(syn_long), "fut_price": float(f_bid)}
                    if rev > top2_edge:
                        top2_key, top2_edge = key, rev

                # case3：同月跨K合成
                if syn_short > best_syn_short:
                    best_syn_short = syn_short
                    best_syn_short_k = k
                if syn_long < best_syn_long:
                    best_syn_long = syn_long
                    best_syn_long_k = k

            # case3：用“max(syn_short) - min(syn_long)”作为全场最优跨K机会
            if best_syn_short > float("-inf") and best_syn_long < float("inf") and best_syn_short_k != best_syn_long_k:
                edge = float(best_syn_short - best_syn_long)
                if edge >= th3:
                    key = f"3|{ex}|{fut}|S={_fmt_k(best_syn_short_k)}|L={_fmt_k(best_syn_long_k)}"
                    opps[key] = edge
                    if edge > top3_edge:
                        top3_key, top3_edge = key, edge

            # 给 case4 备用：记录每个月份“最佳合成卖/买”与昨结
            pre_settle = float(getattr(f_tick, "pre_settlement_price", 0.0) or 0.0)
            if pre_settle > 0 and best_syn_short > float("-inf") and best_syn_long < float("inf"):
                # 找 product_id：从期货 InstrumentData 取
                product_id = str(getattr(f_inst, "product_id", "") or "")
                if product_id:
                    best_by_product[(ex, product_id)][fut] = (
                        float(best_syn_short),
                        float(best_syn_short_k),
                        float(best_syn_long),
                        float(best_syn_long_k),
                        pre_settle,
                        tick_size,
                    )

        # ---- case4：跨月（同品种不同月份）----
        th4_ticks = float(CASE4_TICKS)
        for (ex, product_id), futs in self._product_futures.items():
            if not futs or len(futs) < 2:
                continue
            data = best_by_product.get((ex, product_id), {})
            # 仅在 best_by_product 中有数据的月份参与比较
            futs_eff = [f for f in futs if f in data]
            if len(futs_eff) < 2:
                continue

            # 两两比较
            for i in range(len(futs_eff)):
                for j in range(i + 1, len(futs_eff)):
                    fut_a = futs_eff[i]
                    fut_b = futs_eff[j]

                    a_sell, a_sell_k, a_buy, a_buy_k, a_settle, a_tick = data[fut_a]
                    b_sell, b_sell_k, b_buy, b_buy_k, b_settle, b_tick = data[fut_b]

                    tick_size = a_tick if a_tick > 0 else (b_tick if b_tick > 0 else 0.01)
                    th4 = th4_ticks * tick_size

                    # 昨结价差基准（A-B）
                    spread_ref = float(a_settle - b_settle)

                    # 两个方向的最佳 edge（允许不同 K）
                    # A->B：卖A合成 / 买B合成，扣除昨结价差
                    edge_ab = float((a_sell - b_buy) - spread_ref)
                    # B->A：卖B合成 / 买A合成，加回基准（等价于 -(A-B)）
                    edge_ba = float((b_sell - a_buy) + spread_ref)

                    edge = max(edge_ab, edge_ba)
                    if edge < th4:
                        continue

                    if edge_ab >= edge_ba:
                        key = f"4|{ex}|{product_id}|{fut_a}->{fut_b}|S={_fmt_k(a_sell_k)}|L={_fmt_k(b_buy_k)}"
                        opps[key] = edge_ab
                        if edge_ab > top4_edge:
                            top4_key, top4_edge = key, edge_ab
                    else:
                        key = f"4|{ex}|{product_id}|{fut_b}->{fut_a}|S={_fmt_k(b_sell_k)}|L={_fmt_k(a_buy_k)}"
                        opps[key] = edge_ba
                        if edge_ba > top4_edge:
                            top4_key, top4_edge = key, edge_ba

        # 写入 current opps（供快照记录）
        self._current_opps = opps
        self._current_prices = prices
        self.state_map.active_cnt = len(opps)

        # 状态栏 Top 文本（更易读）
        self.state_map.top_case1 = (f"{top1_edge:.2f} | {top1_key}" if top1_key else "")
        if top2_key:
            self.state_map.top_case2 = f"{top2_edge:.2f} | {top2_key}"
        elif best_case2_raw_key:
            # 没有过阈值的机会时，也展示 RAW 最大偏离，方便对照你在行情界面看到的“套利空间”
            self.state_map.top_case2 = f"RAW {best_case2_raw_val:.2f} | {best_case2_raw_key}"
        else:
            self.state_map.top_case2 = ""
        self.state_map.top_case3 = (f"{top3_edge:.2f} | {top3_key}" if top3_key else "")
        self.state_map.top_case4 = (f"{top4_edge:.2f} | {top4_key}" if top4_key else "")

        self.update_status_bar()

        # 更新诊断信息，并同步给看板 HTTP server
        self._diag = {
            "last_recompute_ts": datetime.now().strftime("%H:%M:%S.%f")[:-3],
            "tick_cache_size": tick_cache_size,
            "pairs_groups": len(self._pairs_kept),
            "kept_strikes": kept_strikes_total,
            "futures_ready": futures_ready,
            "strikes_with_all_ticks": strikes_with_all_ticks,
            "computed_strikes": computed_strikes,
            "opps_cnt": len(opps),
            "note": (f"best_case2_raw={best_case2_raw_val:.4g}" if best_case2_raw_key else "no_case2_data"),
        }
        if self._dash_httpd is not None:
            try:
                self._dash_httpd.stats = self._diag  # type: ignore[attr-defined]
            except Exception:
                pass

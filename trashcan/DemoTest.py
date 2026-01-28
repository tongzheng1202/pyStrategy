from typing import Literal
from pythongo.base import BaseParams, BaseState, BaseStrategy, Field
from pythongo.classdef import OrderData, TickData, TradeData
from base.SmartOrder import smart_order
from base.exchange_resolver import resolve_exchange
 
 
class Params(BaseParams):
    """参数映射模型：存储用户可配置的外部参数"""
    instrument_id: str = Field(default="pd2606-C-392", title="合约1代码")
    instrument_id2: str = Field(default="pd2606-C-388", title="合约2代码")
    order_volume: int = Field(default=1, title="报单手数")
    order_count: int = Field(default=1, title="总报单组数限制")
    threshold: float | None = Field(default=None, title="价格触发阈值")
    order_direction: str = Field(default="buy", title="方向：buy(买1卖2) 或 sell(卖1买2)")
    order_method: Literal["open", "auto"] = Field(default="auto", title="报单模式：open(仅开) 或 auto(自动开平)")
    exchange: str = Field(default="", title="合约1交易所(可留空自动识别)")
    exchange2: str = Field(default="", title="合约2交易所(可留空自动识别)")
 
 
class State(BaseState):
    """状态映射模型：存储策略运行时的实时状态，显示在界面上"""
    total_orders_sent: int = Field(default=0, title="已完成组数")
    buy_price: float = Field(default=0.0, title="实时买入价差(B1-A2)")
    sell_price: float = Field(default=0.0, title="实时卖出价差(A1-B2)")
    threshold: float | None = Field(default=None, title="当前阈值")
    order_direction: str = Field(default="", title="当前执行方向")
    order_id1: int | None = Field(default=None, title="最新腿1报单号")
    order_id2: int | None = Field(default=None, title="最新腿2报单号")
 
 
class DemoTest(BaseStrategy):
    """优化后的价差套利策略：支持第一腿分笔成交触发第二腿，以及无报价时的涨跌停处理"""

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        # 缓存最新的行情数据
        self.tick_data_dict: dict[str, TickData] = {}
        # 记录当前策略活跃（未结束）的报单 ID 集合
        self.active_order_ids: set[int] = set()
        # 存储等待发送的第二腿信息 {leg1_order_id: leg2_args}
        self.pending_leg2_orders: dict[int, tuple] = {}
        # 维护每一组套利单的详细状态
        self.order_pair_status: dict[int, dict] = {}

    def on_init(self) -> None:
        """实例创建回调"""
        super().on_init()
        self.output("策略初始化完成")
 
    def on_start(self) -> None:
        """策略启动回调"""
        super().on_start()
        # 初始化状态映射
        self.state_map.threshold = self.params_map.threshold
        self.state_map.order_direction = self.params_map.order_direction
        self.state_map.total_orders_sent = 0
        
        self.output(f"策略已启动。参数配置：{self.get_params()}")

        # 自动识别交易所（可选）
        if not self.params_map.exchange:
            self.params_map.exchange = resolve_exchange(self, self.params_map.instrument_id)
            self.output(f"自动识别合约1交易所：{self.params_map.instrument_id} -> {self.params_map.exchange}")
        if not self.params_map.exchange2:
            self.params_map.exchange2 = resolve_exchange(self, self.params_map.instrument_id2)
            self.output(f"自动识别合约2交易所：{self.params_map.instrument_id2} -> {self.params_map.exchange2}")
        
        # 订阅行情
        self.sub_market_data(self.params_map.exchange, self.params_map.instrument_id)
        self.sub_market_data(self.params_map.exchange2, self.params_map.instrument_id2)
 
    def on_stop(self) -> None:
        """策略停止回调"""
        super().on_stop()
        # 停止时自动撤回所有仍处于活跃状态的报单，防止策略关闭后留有挂单风险
        if self.active_order_ids:
            self.output(f"策略停止，正在撤回 {len(self.active_order_ids)} 个活跃报单...")
            for oid in list(self.active_order_ids):
                self.cancel_order(oid)
            self.active_order_ids.clear()
        self.output(f"策略已停止。总计成交组数：{self.state_map.total_orders_sent}")

    def on_tick(self, tick: TickData) -> None:
        """行情推送回调：处理核心触发逻辑"""
        # 1. 检查是否达到用户设定的最大交易组数
        if self.state_map.total_orders_sent >= self.params_map.order_count:
            return

        # 2. 更新行情缓存
        contract_key = f"{tick.exchange}_{tick.instrument_id}"
        self.tick_data_dict[contract_key] = tick
        
        c1_key = f"{self.params_map.exchange}_{self.params_map.instrument_id}"
        c2_key = f"{self.params_map.exchange2}_{self.params_map.instrument_id2}"
        
        if c1_key not in self.tick_data_dict or c2_key not in self.tick_data_dict:
            return
        
        tick1 = self.tick_data_dict[c1_key]
        tick2 = self.tick_data_dict[c2_key]
        
        # 3. 获取 PriceTick 用于价格计算偏移
        instr1_info = self.get_instrument_data(self.params_map.exchange, self.params_map.instrument_id)
        step1 = instr1_info.price_tick if instr1_info else 1.0

        # 4. 价格有效性处理：如果无报价（跌停或涨停），则使用涨跌停价作为逻辑基准
        c1_bid = tick1.bid_price1 if tick1.bid_price1 > 0 else tick1.lower_limit_price
        c1_ask = tick1.ask_price1 if tick1.ask_price1 > 0 else tick1.upper_limit_price
        c2_bid = tick2.bid_price1 if tick2.bid_price1 > 0 else tick2.lower_limit_price
        c2_ask = tick2.ask_price1 if tick2.ask_price1 > 0 else tick2.upper_limit_price

        # 5. 更新界面显示的实时价差
        self.state_map.buy_price = round(c1_bid - c2_ask, 2)
        self.state_map.sell_price = round(c1_ask - c2_bid, 2)
        
        # 6. 计算触发判定价格
        if self.state_map.order_direction == "buy":
            # 买入触发价判定：第一腿跌停时取跌停价，否则取 买1 + 1跳 增加成交概率
            buy_trigger_p1 = tick1.lower_limit_price if tick1.bid_price1 == 0 else min(tick1.bid_price1 + step1, tick1.upper_limit_price)
            # 只有当作为对冲方的第二腿有买报价时，才能执行套利逻辑
            if c2_bid > 0 and self.state_map.threshold is not None:
                # 判定预期价差是否满足阈值，且当前没有正在处理的订单组（并发保护）
                if buy_trigger_p1 - c2_bid <= self.state_map.threshold and not self.pending_leg2_orders:
                    self._execute_leg1_order(
                        (self.params_map.exchange, self.params_map.instrument_id, "buy", buy_trigger_p1),
                        (self.params_map.exchange2, self.params_map.instrument_id2, "sell", c2_bid)
                    )
        else:
            # 卖出触发价判定：第一腿涨停时取涨停价，否则取 卖1 - 1跳
            sell_trigger_p1 = tick1.upper_limit_price if tick1.ask_price1 == 0 else max(tick1.ask_price1 - step1, tick1.lower_limit_price)
            if c2_ask > 0 and self.state_map.threshold is not None:
                if sell_trigger_p1 - c2_ask >= self.state_map.threshold and not self.pending_leg2_orders:
                    self._execute_leg1_order(
                        (self.params_map.exchange, self.params_map.instrument_id, "sell", sell_trigger_p1),
                        (self.params_map.exchange2, self.params_map.instrument_id2, "buy", c2_ask)
                    )

        self.update_status_bar()

    def _execute_leg1_order(self, leg1_args, leg2_args) -> None:
        """执行第一腿报单并初始化本组套利单状态"""
        leg1_order_id = self._send_smart_or_normal(*leg1_args, volume=self.params_map.order_volume)
        if leg1_order_id != -1:
            self.active_order_ids.add(leg1_order_id)
            # 将第二腿的下单参数暂存，等待第一腿成交后取出
            self.pending_leg2_orders[leg1_order_id] = leg2_args
            # 初始化该组订单的状态跟踪字典
            self.order_pair_status[leg1_order_id] = {
                "leg1_traded_volume": 0,      # 第一腿累计成交量
                "leg1_total_volume": self.params_map.order_volume, # 第一腿报单总量
                "leg1_finished": False,       # 第一腿是否已进入终态（全成或撤单）
                "leg2_orders": [],            # 存储本组内发出的所有第二腿订单信息
                "leg2_total_volume": 0,       # 第二腿累计已报单总量
                "leg2_traded_volume": 0,      # 第二腿累计已成交总量
                "counted": False              # 是否已计入 total_orders_sent
            }
            self.output(f">>> 触发套利：发送第一腿 {leg1_args[1]} ID:{leg1_order_id}")
    
    def _execute_leg2_order(self, leg1_order_id: int, leg2_args: tuple, volume: int) -> None:
        """根据第一腿成交数量，发送对应数量的第二腿报单进行对冲"""
        if volume <= 0: return
        leg2_order_id = self._send_smart_or_normal(*leg2_args, volume=volume)
        if leg2_order_id != -1:
            self.active_order_ids.add(leg2_order_id)
            if leg1_order_id in self.order_pair_status:
                pair_status = self.order_pair_status[leg1_order_id]
                pair_status["leg2_orders"].append({"order_id": leg2_order_id, "volume": volume, "traded_volume": 0})
                pair_status["leg2_total_volume"] += volume
            self.output(f"    >>> 对冲跟单：发送第二腿 {leg2_args[1]} 数量:{volume} ID:{leg2_order_id}")

    def _send_smart_or_normal(self, exchange, instrument_id, direction, price, volume):
        """统一报单入口：根据配置决定是使用 smart_order 还是原生 send_order"""
        if self.params_map.order_method == "auto":
            return smart_order(self, exchange, instrument_id, direction, price, volume=volume)
        return self.send_order(exchange=exchange, instrument_id=instrument_id, 
                               order_direction=direction, price=price, volume=volume)

    def on_order(self, order: OrderData) -> None:
        """报单状态回调：维护报单生命周期并更新套利组状态"""
        super().on_order(order)
        oid = order.order_id
        
        # 1. 判断并处理第一腿订单的更新
        if oid in self.order_pair_status:
            self._handle_leg1_update(order)
        # 2. 判断并处理第二腿订单的更新（可能包含多个分笔对冲单）
        else:
            for leg1_id, pair_status in self.order_pair_status.items():
                for l2_order in pair_status["leg2_orders"]:
                    if l2_order["order_id"] == oid:
                        self._handle_leg2_update(order)
                        break
        
        # 3. 活跃订单集合清理：如果订单进入终态，从活跃集合中移除
        final_statuses = ["全成", "撤单", "废单", "错单", "部成部撤", "全部成交", "已撤销"]
        if order.status in final_statuses and oid in self.active_order_ids:
            self.active_order_ids.remove(oid)

    def _handle_leg1_update(self, order: OrderData):
        """处理第一腿的具体逻辑：分笔成交触发跟单、终态判定"""
        pair_status = self.order_pair_status[order.order_id]
        new_traded = order.traded_volume
        old_traded = pair_status["leg1_traded_volume"]
        pair_status["leg1_traded_volume"] = new_traded
        
        # 如果第一腿有新增成交量，立即按新增量发送第二腿
        if new_traded > old_traded:
            needed = new_traded - pair_status["leg2_total_volume"]
            if needed > 0 and order.order_id in self.pending_leg2_orders:
                self._execute_leg2_order(order.order_id, self.pending_leg2_orders[order.order_id], needed)

        # 处理第一腿结束的情况
        if order.status in ["全部成交", "全成"]:
            pair_status["leg1_finished"] = True
            # 清理暂存的参数，避免逻辑残留
            if order.order_id in self.pending_leg2_orders: del self.pending_leg2_orders[order.order_id]
            self._check_and_count_pair(order.order_id)
        elif order.status in ["撤单", "废单", "错单", "已撤销"]:
            # 如果撤单时从未成交，直接视为本组失败并清理
            if new_traded == 0: self._clear_pair_state(order.order_id)
            else:
                # 如果部分成交后被撤，标记第一腿已结束，等待第二腿对冲完成后计数
                pair_status["leg1_finished"] = True
                if order.order_id in self.pending_leg2_orders: del self.pending_leg2_orders[order.order_id]
                self._check_and_count_pair(order.order_id)

    def _handle_leg2_update(self, order: OrderData):
        """处理第二腿的具体逻辑：汇总所有对冲单的成交量"""
        for leg1_id, pair_status in self.order_pair_status.items():
            for l2_order in pair_status["leg2_orders"]:
                if l2_order["order_id"] == order.order_id:
                    l2_order["traded_volume"] = order.traded_volume
                    # 汇总本组内所有第二腿订单的成交量
                    pair_status["leg2_traded_volume"] = sum(o["traded_volume"] for o in pair_status["leg2_orders"])
                    # 如果该单结束，检查本组是否完成
                    if order.status in ["全部成交", "全成", "撤单", "已撤销"]:
                        self._check_and_count_pair(leg1_id)
                    return

    def _check_and_count_pair(self, leg1_id: int) -> None:
        """核心计数逻辑：只有当第二腿完全对冲掉第一腿的实际成交量后，才计为一组完成"""
        pair_status = self.order_pair_status.get(leg1_id)
        if not pair_status or pair_status["counted"]: return
        
        # 判定条件：1. 第一腿已结束 2. 第二腿成交总量 >= 第一腿成交总量
        if pair_status["leg1_finished"]:
            l1_traded = pair_status["leg1_traded_volume"]
            l2_traded = pair_status["leg2_traded_volume"]
            
            if l2_traded >= l1_traded and l1_traded > 0:
                self.state_map.total_orders_sent += 1
                pair_status["counted"] = True
                self.output(f"=== 套利组完成：已报单组数 {self.state_map.total_orders_sent}/{self.params_map.order_count} ===")
                self._clear_pair_state(leg1_id)
                # 达到组数限制则自动暂停
                if self.state_map.total_orders_sent >= self.params_map.order_count: self.pause_strategy()

    def _clear_pair_state(self, leg1_id: int):
        """清理缓存的中间状态"""
        self.pending_leg2_orders.pop(leg1_id, None)
        self.order_pair_status.pop(leg1_id, None)

    def on_trade(self, trade: TradeData, log: bool = True) -> None:
        """成交回调"""
        super().on_trade(trade, log)

    def on_error(self, error: dict) -> None:
        """错误推送回调"""
        super().on_error(error)
        self.output(f"!! 交易错误推送：{error}")

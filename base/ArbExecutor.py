from base.SmartOrder import smart_order

class ArbExecutor:
    """执行模块：负责 3 腿和 4 腿的报单逻辑及订单追踪"""
    def __init__(self, strategy):
        self.strategy = strategy
        # 记录每组套利包含的订单 ID: {group_key: [oid1, oid2, ...]}
        self.active_order_groups: dict = {}
        # 记录每个订单的详细信息用于撤单显示: {order_id: {inst, dir, price}}
        self.order_details: dict = {}

    def clear(self):
        """清理追踪状态"""
        self.active_order_groups.clear()
        self.order_details.clear()

    def execute_3leg(self, k, direction, f_tick, s_d, pair_info):
        """执行期货期权 3 腿套利"""
        c_bid, c_ask = s_d["c_ticks"]
        p_bid, p_ask = s_d["p_ticks"]
        f_bid, f_ask = f_tick.bid_price1, f_tick.ask_price1
        
        oids = []
        if direction == "positive":
            # 正向：买标的 F，卖看涨 C，买看跌 P
            oids += [self._send(f_tick.instrument_id, "buy", f_ask), 
                     self._send(pair_info[k]['C'].instrument_id, "sell", c_bid),
                     self._send(pair_info[k]['P'].instrument_id, "buy", p_ask)]
        else:
            # 反向：卖标的 F，买看涨 C，卖看跌 P
            oids += [self._send(f_tick.instrument_id, "sell", f_bid),
                     self._send(pair_info[k]['C'].instrument_id, "buy", c_ask),
                     self._send(pair_info[k]['P'].instrument_id, "sell", p_bid)]
        
        if -1 not in oids:
            self.active_order_groups[f"3L_{k}"] = oids
            return True
        return False

    def execute_4leg(self, k_short, k_long, syn_data, pair_info):
        """执行期权合成 4 腿套利 (Box Spread)"""
        oids = []
        # 卖出高价合成 (卖C买P)
        oids += [self._send(pair_info[k_short]['C'].instrument_id, "sell", syn_data[k_short]["c_ticks"][0]),
                 self._send(pair_info[k_short]['P'].instrument_id, "buy", syn_data[k_short]["p_ticks"][1])]
        # 买入低价合成 (买C卖P)
        oids += [self._send(pair_info[k_long]['C'].instrument_id, "buy", syn_data[k_long]["c_ticks"][1]),
                 self._send(pair_info[k_long]['P'].instrument_id, "sell", syn_data[k_long]["p_ticks"][0])]
        
        if -1 not in oids:
            self.active_order_groups[f"4L_{int(k_short)}_{int(k_long)}"] = oids
            return True
        return False

    def _send(self, inst_id, direction, price):
        """内部报单转发并记录详情"""
        p = self.strategy.params_map
        args = {"volume": p.order_volume, "investor": p.investor}
        if p.order_method == "auto":
            oid = smart_order(self.strategy, p.exchange, inst_id, direction, price, **args)
        else:
            oid = self.strategy.send_order(p.exchange, inst_id, order_direction=direction, price=price, **args)
        
        if oid != -1:
            self.order_details[oid] = {"inst": inst_id, "dir": direction, "price": price}
        return oid

    def cancel_all(self):
        """
        撤销所有活跃订单。

        约定：仅在出现错误时才输出到控制台（避免常规撤单刷屏）。
        """
        if not self.order_details:
            return

        for oid, detail in list(self.order_details.items()):
            try:
                ret = self.strategy.cancel_order(oid)
                # 不同环境/接口对返回值约定可能不同：这里仅把明显失败(-1/None)当作错误输出
                if ret in (-1, None):
                    self.strategy.output(
                        f"[错误] 撤单失败: {detail['inst']} | 方向:{detail['dir']} | 价格:{detail['price']} (ID:{oid})"
                    )
            except Exception as e:
                self.strategy.output(
                    f"[错误] 撤单异常: {detail['inst']} | 方向:{detail['dir']} | 价格:{detail['price']} (ID:{oid}) | {e}"
                )

        self.order_details.clear()


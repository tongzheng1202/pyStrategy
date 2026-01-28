"""
base 包对外导出（尽量保持“安全导入”）：
- 默认只立即导入轻量函数，避免因策略/模块相互 import 导致循环导入。
- 需要类/较重模块时通过 __getattr__ 延迟导入，兼容 `from base import ArbExecutor` 等老用法。
"""

from .SmartOrder import smart_order

__all__ = [
    "smart_order",
    "ArbExecutor",
    "ParityMonitor",
    "Monitor",
    "AutoTripleArb",
    "AutoQuadraArb",
    "AutoInterMonthParityArb",
    # 常用纯函数工具（可选导出，便于复用）
    "get_valid_bid_ask",
    "queue_prices",
    "mid_price",
    "clamp_price_for_side",
    "calc_parity_profits",
    "init_group_state",
    "update_priority_fill",
    "update_hedge_fill",
    "is_group_hedged",
    "should_requote",
    "build_hedge_order",
    "make_hedge_limits_for_trigger",
]


def __getattr__(name: str):
    if name == "ArbExecutor":
        from .ArbExecutor import ArbExecutor as _ArbExecutor

        return _ArbExecutor
    if name == "ParityMonitor":
        from .ParityMonitor import ParityMonitor as _ParityMonitor

        return _ParityMonitor
    if name == "Monitor":
        from .Monitor import Monitor as _Monitor

        return _Monitor
    if name == "AutoTripleArb":
        from .AutoTripleArb import AutoTripleArb as _AutoTripleArb

        return _AutoTripleArb
    if name == "AutoQuadraArb":
        from .AutoQuadraArb import AutoQuadraArb as _AutoQuadraArb

        return _AutoQuadraArb
    if name == "AutoInterMonthParityArb":
        from .AutoInterMonthParityArb import AutoInterMonthParityArb as _AutoInterMonthParityArb

        return _AutoInterMonthParityArb

    # 纯函数工具：按需导入
    if name in {"get_valid_bid_ask", "queue_prices", "mid_price", "clamp_price_for_side"}:
        from . import quotes as _q

        return getattr(_q, name)
    if name == "calc_parity_profits":
        from .arb_pricing import calc_parity_profits as _calc

        return _calc
    if name in {"init_group_state", "update_priority_fill", "update_hedge_fill", "is_group_hedged"}:
        from . import order_group as _og

        return getattr(_og, name)
    if name in {"should_requote", "build_hedge_order", "make_hedge_limits_for_trigger"}:
        from . import hedge_two_step as _ht

        return getattr(_ht, name)

    raise AttributeError(f"module 'base' has no attribute {name!r}")

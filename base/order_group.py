from __future__ import annotations

from typing import Dict, Any, Literal


LegKey = Literal["F", "C", "P"]
PriorityLeg = Literal["Future", "Call", "Put"]


def priority_leg_to_key(priority_leg: PriorityLeg) -> LegKey:
    m: Dict[str, LegKey] = {"Future": "F", "Call": "C", "Put": "P"}
    return m[priority_leg]


def init_group_state(
    *,
    direction: Literal["positive", "reverse"],
    priority_leg: PriorityLeg,
    order_price: float,
    order_dir: Literal["buy", "sell"],
    inst_id: str,
    hedge_limits: Dict[str, Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """
    初始化一组套利单状态（用 dict 以便与现有策略结构兼容）。
    """
    return {
        "direction": direction,
        "priority_leg": priority_leg,
        "order_price": order_price,
        "order_dir": order_dir,
        "inst_id": inst_id,
        "traded_volume": 0,
        "hedged_volume": 0,
        # 分腿统计对冲成交量：用于避免“只对冲了一条腿就提前完成”
        "hedged_leg_volume": {"F": 0, "C": 0, "P": 0},
        "finished": False,
        "counted": False,
        "completed": False,
        "profit_printed": False,
        "completed_at_mono": None,
        "hedge_limits": hedge_limits or {},
        "pending_hedge_orders": {},
    }


def update_priority_fill(state: Dict[str, Any], new_traded_volume: int) -> int:
    """
    更新优先腿累计成交量，返回新增成交 diff。
    """
    old = int(state.get("traded_volume", 0) or 0)
    new = int(new_traded_volume or 0)
    diff = new - old
    state["traded_volume"] = new
    return diff


def update_hedge_fill(state: Dict[str, Any], leg_key: LegKey, inc: int) -> None:
    """
    对冲腿新增成交量 inc，更新总量与分腿量。
    """
    if inc <= 0:
        return
    state["hedged_volume"] = int(state.get("hedged_volume", 0) or 0) + inc
    hv = state.get("hedged_leg_volume")
    if isinstance(hv, dict):
        hv[leg_key] = int(hv.get(leg_key, 0) or 0) + inc


def is_group_hedged(state: Dict[str, Any]) -> bool:
    """
    判断该组是否已完成两条对冲腿的对冲：
    两条非优先腿的成交量都 >= 优先腿成交量。
    """
    traded = int(state.get("traded_volume", 0) or 0)
    if traded <= 0:
        return False

    pr: str = state.get("priority_leg", "")
    if pr not in ("Future", "Call", "Put"):
        return False
    pr_key = priority_leg_to_key(pr)  # type: ignore[arg-type]

    hv = state.get("hedged_leg_volume") or {}
    hedge_keys = [k for k in ("F", "C", "P") if k != pr_key]
    return all(int(hv.get(k, 0) or 0) >= traded for k in hedge_keys)


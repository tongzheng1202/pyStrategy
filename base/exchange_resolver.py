from __future__ import annotations

from typing import Protocol, Sequence


class _HasGetInstrumentData(Protocol):
    def get_instrument_data(self, exchange: str, instrument_id: str): ...


DEFAULT_EXCHANGES: list[str] = ["SHFE", "DCE", "CZCE", "INE", "CFFEX", "GFEX"]


def resolve_exchange(
    strategy: _HasGetInstrumentData,
    instrument_id: str,
    candidates: Sequence[str] = DEFAULT_EXCHANGES,
) -> str:
    """
    通过 instrument_id 自动识别交易所。

    重要说明：
    - 在部分环境中，底层 getInstrument 可能不会严格校验传入的 exchange，
      因此“逐个试探并用 truthy 判断命中”的方法会误判为全命中。
    - 更稳妥的方法：任选一个 exchange 调用一次 get_instrument_data，
      直接读取返回数据中的真实 exchange 字段。
    """
    if not candidates:
        raise RuntimeError("交易所候选列表为空")

    # 任选一个候选 exchange 调用一次：若底层忽略 exchange，也能返回真实 Exchange 字段
    probe_ex = candidates[0]
    try:
        inst = strategy.get_instrument_data(probe_ex, instrument_id)
    except Exception as e:
        raise RuntimeError(f"无法获取合约信息：{instrument_id}（probe:{probe_ex}）：{e}")

    # InstrumentData 在数据为空时也可能是 truthy，所以必须校验 instrument_id 字段
    inst_id = getattr(inst, "instrument_id", "") or ""
    if not inst_id:
        raise RuntimeError(f"无法识别交易所：instrument_id={instrument_id}（返回空合约信息）")

    ex_real = getattr(inst, "exchange", "") or ""
    if not ex_real:
        raise RuntimeError(f"无法识别交易所：instrument_id={instrument_id}（返回值缺少 Exchange 字段）")

    # 若返回的交易所不在候选中，也仍返回（避免误伤）；但提示更清晰
    if ex_real not in candidates:
        return ex_real

    return ex_real


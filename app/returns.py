"""回水核销纯逻辑：两闸待回水量的可行归属集（无 IO，可单测）。

背景：两闸合用一根回水管，水表只记总量。合流回水在两闸之间的归属
有多种可行分法，因此待回水状态不是单点，而是一个可行集合。

状态表示（线段）：
- total = pending1 + pending2：两闸待回水合计（确定值 =
  累计放行取水 - 累计核销总量）；
- pending1 ∈ [lo, hi]（整数闭区间），pending2 = total - pending1。

该表示对三类事件封闭（线段映射仍为线段）：
- 放行取水 intake(lock, A)：确定平移；
- 单闸回水核销 single(lock, T)：只保留该闸待回水 ≥ T 的可行状态，
  再从中减去 T（存在可行状态才受理，否则归属无解）；
- 两闸合流核销 combined(T)：对每个可行状态枚举分法 x∈[0,T]，
  要求分后两闸待回水均非负，取并集仍为线段。

每笔核销后两闸待回水量都非负 ⟺ 每升水最多被核销一次。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PendingState:
    """待回水可行集：pending1 ∈ [lo, hi]，pending1 + pending2 = total。"""

    total: int  # pending1 + pending2（确定）
    lo: int  # 1 闸待回水下界
    hi: int  # 1 闸待回水上界

    def lock1_range(self) -> tuple[int, int]:
        return (self.lo, self.hi)

    def lock2_range(self) -> tuple[int, int]:
        return (self.total - self.hi, self.total - self.lo)


def initial_state() -> PendingState:
    return PendingState(total=0, lo=0, hi=0)


def apply_intake(state: PendingState, lock_id: int, amount: int) -> PendingState:
    """放行取水：对应闸待回水确定增加 amount。"""
    if lock_id == 1:
        return PendingState(state.total + amount, state.lo + amount, state.hi + amount)
    return PendingState(state.total + amount, state.lo, state.hi)


def apply_writeoff(
    state: PendingState, mode: str, lock_id: int | None, total: int
) -> PendingState | None:
    """核销一笔回水；归属无解（任一可行分法都不存在）时返回 None。

    - single(1, T)：需存在 pending1 >= T 的可行状态；核销后
      pending1' ∈ [max(lo-T, 0), hi-T]（只保留原来 pending1 >= T 的状态）。
    - single(2, T)：对称，需存在 pending2 >= T，即 lo <= total-T。
    - combined(T)：需 T <= total；核销后
      pending1' ∈ [max(lo-T, 0), min(hi, total-T)]。
    三种情形核销后两闸待回水均非负（由构造保证 lo' >= 0 且 hi' <= total'）。
    """
    if mode == "single" and lock_id == 1:
        if state.hi < total:
            return None
        return PendingState(
            state.total - total, max(state.lo - total, 0), state.hi - total
        )
    if mode == "single" and lock_id == 2:
        if state.total - state.lo < total:  # pending2 的最大值 < T
            return None
        return PendingState(
            state.total - total, state.lo, min(state.hi, state.total - total)
        )
    # combined：两闸合流，保留所有可行分法
    if state.total < total:
        return None
    return PendingState(
        state.total - total,
        max(state.lo - total, 0),
        min(state.hi, state.total - total),
    )


def alloc_ranges(
    state: PendingState, mode: str, lock_id: int | None, total: int
) -> tuple[tuple[int, int], tuple[int, int]]:
    """本笔核销总量在两闸之间的可行归属范围（对核销前状态求值）。

    返回 ((1闸下界, 1闸上界), (2闸下界, 2闸上界))；调用前须确认
    apply_writeoff 可行。单闸回水时归属确定，区间退化为单点。
    """
    if mode == "single" and lock_id == 1:
        return (total, total), (0, 0)
    if mode == "single" and lock_id == 2:
        return (0, 0), (total, total)
    # combined：x 分给 1 闸，需 0 <= x <= pending1 且 0 <= T-x <= pending2，
    # 对所有可行状态取并：x ∈ [max(0, T-max_pending2), min(T, max_pending1)]
    a1_lo = max(0, total - (state.total - state.lo))
    a1_hi = min(total, state.hi)
    return (a1_lo, a1_hi), (total - a1_hi, total - a1_lo)

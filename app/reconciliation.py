"""蓄水池核账纯逻辑。

核心模型：
- 每笔流水的取/回水量是整数升闭区间 [amount_lo, amount_hi]，方向 in(回水)/out(取水)。
- 从初始水量出发逐笔传播可行池量区间（整数闭区间），并施加两类约束：
  1. 池量始终在 [0, capacity]；
  2. 若带操作后实测池量，该实测值必须落在传播后的可行区间内，且其后以实测值为准。
- 区间传播是精确的（区间加法、与闭区间求交仍为闭区间），所以最终可行区间非空
  当且仅当全账有解；首次传播失败的那笔就是“最早对不上的一笔”。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    id: int
    kind: str  # 'backfill' 补记 | 'intake' 船闸取水 | 'return' 回水核销入账
    direction: str  # 'in' 回水 | 'out' 取水
    amount_lo: int
    amount_hi: int
    measured_after: int | None
    lock_id: int | None


@dataclass(frozen=True)
class Step:
    entry_id: int
    after_lo: int
    after_hi: int


@dataclass(frozen=True)
class Conflict:
    entry_id: int
    reason: str  # 'level_range' | 'measurement'
    message: str
    propagated_lo: int
    propagated_hi: int
    feasible_lo: int
    feasible_hi: int
    measurement: int | None


@dataclass(frozen=True)
class Report:
    ok: bool
    capacity: int
    initial_level: int
    current_lo: int | None
    current_hi: int | None
    steps: tuple[Step, ...]
    conflict: Conflict | None


def _delta_bounds(entry: Entry) -> tuple[int, int]:
    """把一笔流水换算成池量变化量的闭区间 [dlo, dhi]。"""
    if entry.direction == "in":
        return entry.amount_lo, entry.amount_hi
    # 取水：池量变化为 -amount，区间取反
    return -entry.amount_hi, -entry.amount_lo


def reconcile(
    entries: list[Entry], initial_level: int, capacity: int
) -> Report:
    """对给定流水序列做核账，返回完整报告（含最早冲突点）。"""
    if not (0 <= initial_level <= capacity):
        raise ValueError("初始水量必须满足 0 <= initial <= capacity")

    lo = hi = initial_level
    steps: list[Step] = []

    for entry in entries:
        dlo, dhi = _delta_bounds(entry)
        nlo, nhi = lo + dlo, hi + dhi  # 转移后的未约束可行区间

        # 约束 1：池量始终在 [0, capacity]
        if nlo < 0 or nhi > capacity:
            clo, chi = max(0, nlo), min(capacity, nhi)
            conflict = Conflict(
                entry_id=entry.id,
                reason="level_range",
                message=(
                    f"流水 #{entry.id} 传播后池量区间 [{nlo}, {nhi}] "
                    f"越过合法范围 [0, {capacity}]，不存在可行变化过程"
                ),
                propagated_lo=nlo,
                propagated_hi=nhi,
                feasible_lo=clo,
                feasible_hi=chi,
                measurement=None,
            )
            return Report(
                ok=False,
                capacity=capacity,
                initial_level=initial_level,
                current_lo=None,
                current_hi=None,
                steps=tuple(steps),
                conflict=conflict,
            )

        lo, hi = nlo, nhi

        # 约束 2：操作后实测池量必须落在可行区间内
        if entry.measured_after is not None:
            m = entry.measured_after
            if not (lo <= m <= hi):
                conflict = Conflict(
                    entry_id=entry.id,
                    reason="measurement",
                    message=(
                        f"流水 #{entry.id} 的实测池量 {m} 不在可行区间 "
                        f"[{lo}, {hi}] 内"
                    ),
                    propagated_lo=lo,
                    propagated_hi=hi,
                    feasible_lo=lo,
                    feasible_hi=hi,
                    measurement=m,
                )
                return Report(
                    ok=False,
                    capacity=capacity,
                    initial_level=initial_level,
                    current_lo=None,
                    current_hi=None,
                    steps=tuple(steps),
                    conflict=conflict,
                )
            lo = hi = m  # 实测收敛为确定值，后续以此为准

        steps.append(Step(entry_id=entry.id, after_lo=lo, after_hi=hi))

    return Report(
        ok=True,
        capacity=capacity,
        initial_level=initial_level,
        current_lo=lo,
        current_hi=hi,
        steps=tuple(steps),
        conflict=None,
    )

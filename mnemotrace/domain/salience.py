"""定义单条事实的显著度及其强化规则。"""

from dataclasses import dataclass
from math import exp2

from ._validation import optional_timestamp, timestamp
from .errors import DomainError
from .fact import Fact
from .temporal import FactKind

_BASELINE = 1.0
_FLOOR = 0.8
_MAX_SALIENCE = 1.2
_HALF_LIFE_SECONDS = 14 * 86_400
_REINFORCEMENT_DIVISOR = 3


def _uninitialized_anchor(fact: Fact) -> float:
    """未初始化的计划最多保护到提前失效时，其他事实从生效时回溯。"""
    start = fact.valid_at
    if fact.schedule is not None:
        start = fact.schedule.start or fact.schedule.deadline or start
    anchor = fact.created_at if start is None else start.value
    if fact.kind is FactKind.PLAN and fact.invalid_at is not None:
        return min(anchor, fact.invalid_at.value)
    return anchor


@dataclass(frozen=True)
class FactSalience:
    """保存独立于事实快照的访问强化状态。

    Attributes:
        salience: 上次强化后的显著度，取值为 0.8 至 1.2。
        last_access: 上次强化的 UTC epoch 秒，从未强化时为 None。
    """

    salience: float = _BASELINE
    last_access: float | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.salience, bool)
            or not isinstance(self.salience, (int, float))
            or not _FLOOR <= self.salience <= _MAX_SALIENCE
        ):
            raise DomainError(f"salience 必须介于 {_FLOOR} 和 {_MAX_SALIENCE} 之间")
        last_access = optional_timestamp(self.last_access, "last_access", DomainError)
        if last_access is None and self.salience != _BASELINE:
            raise DomainError("未访问的显著度必须为中性值")
        object.__setattr__(self, "salience", float(self.salience))
        object.__setattr__(self, "last_access", last_access)


def effective_salience(fact: Fact, stored: FactSalience | None, at: float) -> float:
    """从未初始化、已初始化或最后一次强化的状态惰性计算显著度。"""
    at = timestamp(at, "at", DomainError)
    if stored is None:
        anchor, value = _uninitialized_anchor(fact), _BASELINE
    else:
        anchor = fact.created_at if stored.last_access is None else stored.last_access
        value = stored.salience
    elapsed = max(0.0, at - anchor)
    return _FLOOR + (value - _FLOOR) * exp2(-elapsed / _HALF_LIFE_SECONDS)


def reinforce(fact: Fact, stored: FactSalience | None, at: float) -> FactSalience:
    """先衰减，再恢复剩余空间的三分之一。时钟回退不覆盖较新的访问时刻。"""
    value = effective_salience(fact, stored, at)
    if stored is not None and stored.last_access is not None:
        at = max(at, stored.last_access)
    return FactSalience(value + (_MAX_SALIENCE - value) / _REINFORCEMENT_DIVISOR, at)

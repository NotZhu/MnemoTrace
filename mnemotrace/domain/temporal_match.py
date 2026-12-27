"""按单一时间意图评估事实。零分仍保留内容召回资格。"""

from dataclasses import dataclass
from datetime import tzinfo
from enum import StrEnum

from .fact import Fact
from .temporal import FactKind, Schedule, TemporalValue, TimeWindow


class TemporalIntent(StrEnum):
    HISTORICAL_RANGE = "historical_range"
    UPCOMING = "upcoming"
    CURRENT_STATE = "current_state"
    NONE = "none"


@dataclass(frozen=True)
class TemporalQuery:
    intent: TemporalIntent
    window: TimeWindow | None = None

    def __post_init__(self) -> None:
        requires_window = self.intent in (
            TemporalIntent.HISTORICAL_RANGE,
            TemporalIntent.UPCOMING,
        )
        if requires_window != (self.window is not None):
            raise ValueError("历史和未来查询必须带窗口，其他查询不得带窗口")


def _point_match(value: TemporalValue, target: TimeWindow, zone: tzinfo) -> float:
    evidence = value.try_window(zone)
    if evidence is None or not evidence.overlaps(target):
        return 0.0
    return 1.0 if target.start <= evidence.start and evidence.end <= target.end else 0.5


def _interval_match(
    start: TemporalValue, end: TemporalValue | None, target: TimeWindow, zone: tzinfo
) -> float:
    if start.value >= target.end or (end is not None and end.value <= target.start):
        return 0.0
    # 截止起点已晚于目标起点，只有模糊的成立时间可能越过目标终点。
    window = start.try_window(zone)
    if window is None:
        return 0.0
    return 1.0 if window.end <= target.end else 0.5


def _schedule_match(
    schedule: Schedule | None, target: TimeWindow, zone: tzinfo
) -> float:
    if schedule is None:
        return 0.0
    start, end = schedule.start, schedule.end
    execution = 0.0
    if start is not None:
        execution = (
            _point_match(start, target, zone)
            if end is None
            else _interval_match(start, end, target, zone)
        )
    if schedule.deadline is None:
        return execution
    return max(execution, _point_match(schedule.deadline, target, zone))


def temporal_match(
    fact: Fact, query: TemporalQuery, reference_time: float, zone: tzinfo
) -> float:
    """计算时间加分系数。调用方对整批候选复用同一参考时刻和空间时区。"""
    intent, target = query.intent, query.window
    if intent is TemporalIntent.NONE:
        return 0.0
    if intent is TemporalIntent.CURRENT_STATE:
        return float(fact.kind is FactKind.STATE and fact.valid_at_time(reference_time))
    if fact.valid_at is None:
        return 0.0
    assert target is not None
    if intent is TemporalIntent.UPCOMING and not fact.valid_at_time(reference_time):
        return 0.0
    if fact.kind is FactKind.PLAN:
        return _schedule_match(fact.schedule, target, zone)
    if intent is TemporalIntent.UPCOMING:
        return 0.0
    if fact.kind is FactKind.EVENT and fact.invalid_at is None:
        return _point_match(fact.valid_at, target, zone)
    return _interval_match(fact.valid_at, fact.invalid_at, target, zone)

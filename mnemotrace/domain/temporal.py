"""事实时间、日程和空间当地日历。"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum

from ._validation import require_type, timestamp
from .errors import InvalidFact
from .time import utc_datetime


class TimePrecision(StrEnum):
    YEAR = "YEAR"
    MONTH = "MONTH"
    WEEK = "WEEK"
    DAY = "DAY"
    HOUR = "HOUR"
    MINUTE = "MINUTE"
    SECOND = "SECOND"


class FactKind(StrEnum):
    STATE = "STATE"
    EVENT = "EVENT"
    PLAN = "PLAN"


def local_timestamp(local: datetime, timezone: tzinfo) -> float:
    """严格解释当地时刻，拒绝重复或不存在的时刻。"""
    instants: set[datetime] = set()
    for fold in (0, 1):
        # 在 UTC 去重，因为同一时区的 datetime 比较会忽略 fold。
        instant = local.replace(tzinfo=timezone, fold=fold).astimezone(UTC)
        if instant.astimezone(timezone).replace(tzinfo=None) == local:
            instants.add(instant)
    if len(instants) != 1:
        raise ValueError("本地时刻须在配置时区内唯一")
    return instants.pop().timestamp()


@dataclass(frozen=True)
class TimeWindow:
    """左闭右开的精度窗口。"""

    start: float
    end: float

    def __post_init__(self) -> None:
        if not self.start < self.end:
            raise InvalidFact("时间窗口起点必须早于终点")

    def precedes(self, other: "TimeWindow") -> bool:
        return self.end <= other.start

    def overlaps(self, other: "TimeWindow") -> bool:
        return not (self.precedes(other) or other.precedes(self))


_DURATION = {
    TimePrecision.HOUR: 3600,
    TimePrecision.MINUTE: 60,
    TimePrecision.SECOND: 1,
}


@dataclass(frozen=True)
class TemporalValue:
    """保留证据精度的 UTC 起点，最细到整秒。"""

    value: float
    precision: TimePrecision

    def __post_init__(self) -> None:
        require_type(self.precision, TimePrecision, "precision", InvalidFact)
        seconds = timestamp(self.value, "value", InvalidFact)
        if not seconds.is_integer():
            raise InvalidFact("事实业务时间必须为整秒")
        object.__setattr__(self, "value", seconds)

    @classmethod
    def from_iso_week(cls, year: int, week: int, zone: tzinfo) -> "TemporalValue":
        """ISO 周从周一开始，非法周次由标准库拒绝。"""
        return cls.from_calendar(
            datetime.fromisocalendar(year, week, 1), TimePrecision.WEEK, zone
        )

    @classmethod
    def from_calendar(
        cls, at: datetime, precision: TimePrecision, zone: tzinfo
    ) -> "TemporalValue":
        """按证据粒度取单位起点，具体时刻的显式偏移优先。"""
        local = at.replace(tzinfo=None, microsecond=0)
        if precision is TimePrecision.YEAR:
            local = local.replace(month=1, day=1)
        elif precision is TimePrecision.MONTH:
            local = local.replace(day=1)
        elif precision is TimePrecision.WEEK:
            local -= timedelta(days=local.weekday())
        if precision not in _DURATION:
            local = local.replace(hour=0, minute=0, second=0)
        elif precision is TimePrecision.HOUR:
            local = local.replace(minute=0, second=0)
        elif precision is TimePrecision.MINUTE:
            local = local.replace(second=0)
        return cls(
            local_timestamp(
                local, (at.tzinfo or zone) if precision in _DURATION else zone
            ),
            precision,
        )

    def definitely_precedes(self, other: "TemporalValue", zone: tzinfo) -> bool:
        """只有当前精度窗口完全结束于对方起点或之前，才能确定先后。"""
        window = self.try_window(zone)
        return window is not None and window.end <= other.value

    def try_window(self, zone: tzinfo) -> TimeWindow | None:
        """下一日历边界超出可表示范围或当地午夜不唯一时返回空值。"""
        try:
            return self.window(zone)
        except (OverflowError, ValueError):
            return None

    def window(self, zone: tzinfo) -> TimeWindow:
        """日及以上按当地日历推进，避免把自然日固定为 24 小时。"""
        unit = self.precision
        if unit in _DURATION:
            return TimeWindow(self.value, self.value + _DURATION[unit])
        local = utc_datetime(self.value).astimezone(zone).replace(tzinfo=None)
        if unit is TimePrecision.YEAR:
            end = local.replace(year=local.year + 1)
        elif unit is TimePrecision.MONTH:
            end = local.replace(
                year=local.year + int(local.month == 12), month=local.month % 12 + 1
            )
        else:
            end = local + timedelta(days=7 if unit is TimePrecision.WEEK else 1)
        return TimeWindow(self.value, local_timestamp(end, zone))


@dataclass(frozen=True)
class Schedule:
    """计划执行区间和独立期限。"""

    start: TemporalValue | None = None
    end: TemporalValue | None = None
    deadline: TemporalValue | None = None

    def __post_init__(self) -> None:
        for item in (self.start, self.end, self.deadline):
            if item is not None:
                require_type(item, TemporalValue, "schedule", InvalidFact)
        if self.start is None and self.deadline is None:
            raise InvalidFact("日程必须有执行起点或期限")
        if self.end is not None and (
            self.start is None or self.end.value <= self.start.value
        ):
            raise InvalidFact("日程结束须晚于执行起点")


def epoch(value: TemporalValue | None) -> float | None:
    """仅在区间比较或存储标量列时取起点。"""
    return None if value is None else value.value

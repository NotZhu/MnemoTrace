"""问答、画像和评测共享的事实时间表达。"""

from zoneinfo import ZoneInfo

from ..domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from ..domain.time import local_datetime


def format_time(value: TemporalValue, zone: ZoneInfo) -> str | None:
    """按原始粒度和空间日历表达事实时间。"""
    local = local_datetime(value.value, timezone=zone)
    if local is None:
        return None
    match value.precision:
        case TimePrecision.YEAR:
            return f"{local.year:04d}"
        case TimePrecision.MONTH:
            return f"{local.year:04d}-{local.month:02d}"
        case TimePrecision.WEEK:
            year, week, _ = local.isocalendar()
            return f"{year:04d}-W{week:02d}"
        case TimePrecision.DAY:
            return local.date().isoformat()
        case TimePrecision.HOUR | TimePrecision.MINUTE | TimePrecision.SECOND:
            # 换算后的窗口起点可能不在当地整点，精度由独立标签表达。
            if value.precision is TimePrecision.HOUR and not (
                local.minute or local.second
            ):
                return local.isoformat(timespec="hours")
            if value.precision is not TimePrecision.SECOND and not local.second:
                return local.isoformat(timespec="minutes")
            return local.isoformat(timespec="seconds")


def format_evidence(
    text: str,
    kind: FactKind,
    valid_at: TemporalValue | None,
    invalid_at: TemporalValue | None,
    schedule: Schedule | None,
    zone: ZoneInfo,
) -> str:
    """构造保留精度的事实证据，引用编号交给调用方。"""
    parts = [f"kind={kind.value}"]
    times = {"valid_at": valid_at, "invalid_at": invalid_at}
    if schedule:
        times.update(
            start=schedule.start,
            end=schedule.end,
            deadline=schedule.deadline,
        )
    for field, value in times.items():
        if value is not None and (formatted := format_time(value, zone)) is not None:
            parts.append(f"{field}={formatted} ({value.precision.value})")
    return f"{text} ({', '.join(parts)})"

"""验证精度窗口、当地时间和日程约束。"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from mnemotrace.domain.errors import InvalidFact
from mnemotrace.domain.temporal import Schedule, TemporalValue, TimePrecision


@pytest.mark.parametrize(
    ("date", "unit", "first", "hours"),
    [
        ("2024-02-29", TimePrecision.MONTH, "2024-02-01", 696),
        ("2024-12-31", TimePrecision.YEAR, "2024-01-01", 8784),
        ("2026-01-01", TimePrecision.WEEK, "2025-12-29", 168),
        ("2026-03-08", TimePrecision.DAY, "2026-03-08", 23),
        ("2026-11-01", TimePrecision.DAY, "2026-11-01", 25),
    ],
)
def test_calendar(date: str, unit: TimePrecision, first: str, hours: int) -> None:
    zone = ZoneInfo("America/New_York")
    window = TemporalValue.from_calendar(
        datetime.fromisoformat(date), unit, zone
    ).window(zone)
    assert (
        window.start == datetime.fromisoformat(first).replace(tzinfo=zone).timestamp()
    )
    assert window.end - window.start == hours * 3600


@pytest.mark.parametrize("date", ["2026-03-08T02:30", "2026-11-01T01:30"])
def test_local_time_requires_offset(date: str) -> None:
    zone = ZoneInfo("America/New_York")
    with pytest.raises(ValueError):
        TemporalValue.from_calendar(
            datetime.fromisoformat(date), TimePrecision.MINUTE, zone
        )
    explicit = datetime.fromisoformat(date + "-05:00")
    assert (
        TemporalValue.from_calendar(explicit, TimePrecision.MINUTE, zone).value
        == explicit.timestamp()
    )


def test_precision_order() -> None:
    zone = ZoneInfo("Asia/Shanghai")
    month = TemporalValue.from_calendar(
        datetime(2026, 10, 15), TimePrecision.MONTH, zone
    )
    day = TemporalValue.from_calendar(datetime(2026, 10, 1), TimePrecision.DAY, zone)
    assert month.value == day.value == datetime(2026, 9, 30, 16, tzinfo=UTC).timestamp()
    assert day != month and month.window(zone).overlaps(day.window(zone))
    next_month = TemporalValue.from_calendar(
        datetime(2026, 11, 1), TimePrecision.MONTH, zone
    )
    assert month.definitely_precedes(next_month, zone)
    assert not month.definitely_precedes(day, zone)
    assert not next_month.definitely_precedes(month, zone)
    assert month.window(zone).precedes(next_month.window(zone))
    assert not month.window(zone).overlaps(next_month.window(zone))


@pytest.mark.parametrize("precision", list(TimePrecision))
def test_business_time_rejects_fractional_seconds(precision: TimePrecision) -> None:
    with pytest.raises(InvalidFact, match="整秒"):
        TemporalValue(1.25, precision)


def test_second_windows_align_across_epoch() -> None:
    earlier, same, later = (
        TemporalValue.from_calendar(
            datetime.fromtimestamp(t, UTC), TimePrecision.SECOND, UTC
        )
        for t in (-0.2, -0.1, 0.2)
    )
    assert earlier.value == -1 and later.value == 0
    assert earlier == same
    assert not earlier.definitely_precedes(same, UTC)
    assert earlier.definitely_precedes(later, UTC)


def test_schedule() -> None:
    t = TemporalValue(20, TimePrecision.SECOND)
    assert Schedule(deadline=t).start is None
    with pytest.raises(InvalidFact):
        Schedule()
    with pytest.raises(InvalidFact):
        Schedule(end=t, deadline=t)
    with pytest.raises(InvalidFact):
        Schedule(t, t)


def test_iso_week_rejects_nonexistent_week() -> None:
    assert (
        TemporalValue.from_iso_week(2026, 1, UTC).value
        == datetime(2025, 12, 29, tzinfo=UTC).timestamp()
    )
    with pytest.raises(ValueError):
        TemporalValue.from_iso_week(2025, 53, UTC)

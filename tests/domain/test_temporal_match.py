"""事实匹配只依赖查询时钟、业务时间与空间日历。"""

from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from mnemotrace.domain.fact import Fact
from mnemotrace.domain.temporal import (
    FactKind,
    Schedule,
    TemporalValue,
    TimePrecision,
    TimeWindow,
)
from mnemotrace.domain.temporal_match import (
    TemporalIntent,
    TemporalQuery,
    temporal_match,
)


def _at(value: int) -> TemporalValue:
    return TemporalValue(value, TimePrecision.SECOND)


def test_current_state(fact: Fact) -> None:
    query = TemporalQuery(TemporalIntent.CURRENT_STATE)
    unknown = replace(fact, valid_at=None)
    closed = replace(fact, invalid_at=_at(20), expired_at=25.0)
    assert temporal_match(unknown, query, 10, UTC) == 1
    assert temporal_match(closed, query, 19.99, UTC) == 1
    assert temporal_match(closed, query, 20, UTC) == 0
    assert temporal_match(fact, query, 4, UTC) == 0
    assert temporal_match(replace(fact, kind=FactKind.EVENT), query, 10, UTC) == 0
    assert temporal_match(fact, TemporalQuery(TemporalIntent.NONE), 10, UTC) == 0


def test_historical_evidence_precision(fact: Fact) -> None:
    day = TemporalValue.from_calendar(datetime(2025, 5, 10), TimePrecision.DAY, UTC)
    year = TemporalValue.from_calendar(datetime(2025, 5, 10), TimePrecision.YEAR, UTC)
    query = TemporalQuery(TemporalIntent.HISTORICAL_RANGE, day.window(UTC))
    annual = TemporalQuery(TemporalIntent.HISTORICAL_RANGE, year.window(UTC))
    reference = year.window(UTC).end
    event = replace(fact, kind=FactKind.EVENT, valid_at=year)
    assert temporal_match(event, query, reference, UTC) == 0.5
    assert temporal_match(event, annual, reference, UTC) == 1
    assert temporal_match(replace(event, valid_at=day), query, reference, UTC) == 1
    assert (
        temporal_match(
            replace(event, valid_at=_at(int(day.window(UTC).end))),
            query,
            reference,
            UTC,
        )
        == 0
    )
    assert temporal_match(fact, query, reference, UTC) == 1
    assert temporal_match(replace(fact, valid_at=year), query, reference, UTC) == 0.5
    assert temporal_match(replace(fact, valid_at=None), query, reference, UTC) == 0


def test_history_respects_duration_and_cutoff(fact: Fact) -> None:
    query = TemporalQuery(TemporalIntent.HISTORICAL_RANGE, TimeWindow(10, 20))
    closed = replace(fact, invalid_at=_at(11), expired_at=30.0)
    assert temporal_match(closed, query, 30, UTC) == 1
    assert temporal_match(replace(closed, kind=FactKind.EVENT), query, 30, UTC) == 1
    assert temporal_match(replace(closed, invalid_at=_at(10)), query, 30, UTC) == 0
    assert temporal_match(replace(fact, kind=FactKind.EVENT), query, 30, UTC) == 0


def test_plan_execution_and_deadline(fact: Fact) -> None:
    upcoming = TemporalQuery(TemporalIntent.UPCOMING, TimeWindow(20, 30))
    unbounded = TemporalQuery(TemporalIntent.UPCOMING, TimeWindow(20, float("inf")))
    plan = replace(
        fact, kind=FactKind.PLAN, schedule=Schedule(_at(10), _at(25), _at(23))
    )
    assert temporal_match(plan, upcoming, 20, UTC) == 1
    assert temporal_match(plan, unbounded, 20, UTC) == 1
    assert (
        temporal_match(
            plan, TemporalQuery(TemporalIntent.UPCOMING, TimeWindow(25, 30)), 25, UTC
        )
        == 0
    )
    assert (
        temporal_match(
            replace(plan, schedule=Schedule(_at(10), _at(25))), upcoming, 20, UTC
        )
        == 1
    )
    assert (
        temporal_match(
            replace(plan, schedule=Schedule(deadline=_at(23))), upcoming, 20, UTC
        )
        == 1
    )
    assert (
        temporal_match(replace(plan, schedule=Schedule(_at(30))), upcoming, 20, UTC)
        == 0
    )
    assert temporal_match(replace(plan, schedule=None), upcoming, 20, UTC) == 0
    assert temporal_match(replace(plan, valid_at=_at(21)), upcoming, 20, UTC) == 0
    assert temporal_match(replace(plan, valid_at=None), upcoming, 20, UTC) == 0
    cancelled = replace(plan, invalid_at=_at(9), expired_at=10.0)
    assert temporal_match(cancelled, upcoming, 20, UTC) == 0
    history = TemporalQuery(TemporalIntent.HISTORICAL_RANGE, TimeWindow(22, 24))
    assert temporal_match(cancelled, history, 40, UTC) == 1
    assert temporal_match(replace(plan, valid_at=None), history, 40, UTC) == 0
    assert (
        temporal_match(
            plan,
            TemporalQuery(TemporalIntent.HISTORICAL_RANGE, TimeWindow(5, 6)),
            40,
            UTC,
        )
        == 0
    )


@pytest.mark.parametrize(
    ("timezone", "date"),
    [
        ("America/Sao_Paulo", datetime(2018, 11, 3)),  # 次日午夜不存在
        ("America/Havana", datetime(2020, 10, 31)),  # 次日午夜重复
        ("UTC", datetime(9999, 12, 31)),
    ],
)
def test_unrepresentable_window_only_skips_affected_evidence(
    fact: Fact, timezone: str, date: datetime
) -> None:
    zone = ZoneInfo(timezone)
    day = TemporalValue.from_calendar(date, TimePrecision.DAY, zone)
    with pytest.raises((ValueError, OverflowError)):
        day.window(zone)
    target = TimeWindow(day.value, day.value + 3600)
    history = TemporalQuery(TemporalIntent.HISTORICAL_RANGE, target)
    event = replace(fact, valid_at=day, kind=FactKind.EVENT)
    state = replace(fact, valid_at=day)
    deadline = _at(int(day.value) + 60)
    valid = replace(event, valid_at=deadline)
    assert [
        temporal_match(item, history, target.end, zone)
        for item in (event, state, valid)
    ] == [0, 0, 1]
    plan = replace(fact, kind=FactKind.PLAN, schedule=Schedule(day, deadline=deadline))
    upcoming = TemporalQuery(TemporalIntent.UPCOMING, target)
    assert temporal_match(plan, upcoming, target.start, zone) == 1


def test_query_window_constraints() -> None:
    with pytest.raises(ValueError):
        TemporalQuery(TemporalIntent.HISTORICAL_RANGE)
    with pytest.raises(ValueError):
        TemporalQuery(TemporalIntent.UPCOMING)
    for intent in (TemporalIntent.NONE, TemporalIntent.CURRENT_STATE):
        with pytest.raises(ValueError):
            TemporalQuery(intent, TimeWindow(1, 2))

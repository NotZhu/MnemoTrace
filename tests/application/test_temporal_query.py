"""验证日期解析、单一意图和事实时间匹配的组合行为。"""

import asyncio
from datetime import date, datetime
from math import inf
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from mnemotrace.adapters.dates import Text2DateParser
from mnemotrace.application.temporal_query import resolve_temporal_query
from mnemotrace.domain.temporal import TimeWindow
from mnemotrace.domain.temporal_match import TemporalIntent, TemporalQuery

_ZONE = ZoneInfo("Asia/Shanghai")
_ANCHOR = datetime(2026, 6, 15, 12, tzinfo=_ZONE)
_NOW = _ANCHOR.timestamp()


def _window(start: str, end: str) -> TimeWindow:
    return TimeWindow(
        datetime.fromisoformat(start).replace(tzinfo=_ZONE).timestamp(),
        datetime.fromisoformat(end).replace(tzinfo=_ZONE).timestamp(),
    )


@pytest.mark.anyio
async def test_real_parser_with_local_reference_and_multiple_ranges() -> None:
    parser = Text2DateParser()
    try:
        for text, start, end in [
            ("最近 3 天做了什么", "2026-06-12", "2026-06-15T12:00"),
            ("过去三天有什么安排", "2026-06-12", "2026-06-15T12:00"),
            ("What have I been doing lately?", "2026-05-16", "2026-06-15T12:00"),
            ("去年在哪工作", "2025-01-01", "2026-01-01"),
            ("最近三天做了什么", "2026-06-12", "2026-06-15T12:00"),
            ("去年和前年做过什么", "2025-01-01", "2026-01-01"),
            ("明年和去年", "2025-01-01", "2026-01-01"),
            ("last week", "2026-06-08", "2026-06-15"),
            ("最近一个月做了什么", "2026-05-15", "2026-06-15T12:00"),
            ("2024-02-29", "2024-02-29", "2024-03-01"),
            ("从2025年5月到2025年6月", "2025-05-01", "2025-07-01"),
            ("今年的旅行怎么样", "2026-01-01", "2026-06-15T12:00"),
        ]:
            query = await resolve_temporal_query(text, _NOW, _ZONE.key, parser)
            assert query == TemporalQuery(
                TemporalIntent.HISTORICAL_RANGE, _window(start, end)
            ), text
        for text in ("今年还有什么安排", "今年有什么计划"):
            query = await resolve_temporal_query(text, _NOW, _ZONE.key, parser)
            assert query == TemporalQuery(
                TemporalIntent.UPCOMING, _window("2026-06-15T12:00", "2027-01-01")
            )
        for text, intent in [
            ("最近在忙什么", TemporalIntent.NONE),
            ("现在住在哪里", TemporalIntent.CURRENT_STATE),
            ("v2025.03.10", TemporalIntent.NONE),
            ("2025年2月30日", TemporalIntent.NONE),
            ("项目代号", TemporalIntent.NONE),
        ]:
            assert await resolve_temporal_query(
                text, _NOW, _ZONE.key, parser
            ) == TemporalQuery(intent), text
        long_text = "去年在哪工作？" + "这是另外一段话。" * 18 + "明年呢？"
        assert len(await parser.parse(long_text, _ANCHOR, _ZONE.key)) == 2
        (spring,) = await parser.parse("2026-03-08", _ANCHOR, "America/New_York")
        assert spring.end - spring.start == 23 * 3600
    finally:
        await parser.aclose()
    await parser.aclose()
    with pytest.raises(RuntimeError):
        await parser.parse("last week", _ANCHOR, _ZONE.key)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("我现在有什么计划", TemporalIntent.UPCOMING),
        ("最近我目前在哪里工作", TemporalIntent.CURRENT_STATE),
        ("What are my upcoming plans?", TemporalIntent.UPCOMING),
        ("Where do I currently work?", TemporalIntent.CURRENT_STATE),
        ("曾经打算去哪里", TemporalIntent.NONE),
        ("我取消了哪些计划", TemporalIntent.NONE),
        ("最近有什么计划", TemporalIntent.UPCOMING),
        ("最近在忙什么", TemporalIntent.NONE),
        ("技术大会" * 1000, TemporalIntent.NONE),
    ],
)
async def test_parser_timeout_preserves_independent_signals(
    text: str, intent: TemporalIntent, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = Text2DateParser()
    parse = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(parser._worker, "aparse", parse)
    try:
        assert await resolve_temporal_query(
            text, _NOW, _ZONE.key, parser
        ) == TemporalQuery(
            intent, TimeWindow(_NOW, inf) if intent is TemporalIntent.UPCOMING else None
        )
        parse.assert_awaited_once_with(text, _ANCHOR, _ZONE.key)
    finally:
        await parser.aclose()


@pytest.mark.anyio
async def test_calendar_boundaries_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = Text2DateParser()
    parse = AsyncMock(
        side_effect=[
            [
                (None, date(2020, 1, 1)),
                (date.max, date.max),
                (date(2025, 1, 2), date(2025, 1, 1)),
            ],
            asyncio.CancelledError,
        ]
    )
    monkeypatch.setattr(parser._worker, "aparse", parse)
    try:
        assert await parser.parse("before 2020", _ANCHOR, _ZONE.key) == ()
        with pytest.raises(asyncio.CancelledError):
            await parser.parse("today", _ANCHOR, _ZONE.key)
    finally:
        await parser.aclose()


@pytest.mark.anyio
async def test_priority_and_clipping() -> None:
    parser = AsyncMock()
    year = _window("2026-01-01", "2027-01-01")
    past = _window("2025-01-01", "2026-01-01")
    future = _window("2027-01-01", "2028-01-01")
    parser.parse.return_value = (year,)
    query = await resolve_temporal_query(
        "今年已经完成哪些计划", _NOW, _ZONE.key, parser
    )
    assert query == TemporalQuery(
        TemporalIntent.HISTORICAL_RANGE, TimeWindow(year.start, _NOW)
    )
    parser.parse.return_value = (past,)
    assert await resolve_temporal_query(
        "去年有什么计划", _NOW, _ZONE.key, parser
    ) == TemporalQuery(TemporalIntent.HISTORICAL_RANGE, past)
    parser.parse.return_value = (future,)
    assert await resolve_temporal_query(
        "明年", _NOW, _ZONE.key, parser
    ) == TemporalQuery(TemporalIntent.UPCOMING, future)
    parser.parse.return_value = (past, future)
    assert await resolve_temporal_query(
        "去年和明年各有什么安排", _NOW, _ZONE.key, parser
    ) == TemporalQuery(TemporalIntent.HISTORICAL_RANGE, past)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "start", "end", "intent"),
    [
        (
            "最近 3 天有什么计划",
            "2026-06-12",
            "2026-06-16",
            TemporalIntent.HISTORICAL_RANGE,
        ),
        ("最近有什么计划", "2026-05-16", "2026-06-16", TemporalIntent.HISTORICAL_RANGE),
        ("本周做了什么", "2026-06-15", "2026-06-22", TemporalIntent.HISTORICAL_RANGE),
        ("未来三天", "2026-06-15", "2026-06-19", TemporalIntent.UPCOMING),
        (
            "今年已完成的计划",
            "2026-01-01",
            "2027-01-01",
            TemporalIntent.HISTORICAL_RANGE,
        ),
        (
            "今年取消了哪些计划",
            "2026-01-01",
            "2027-01-01",
            TemporalIntent.HISTORICAL_RANGE,
        ),
    ],
)
async def test_calendar_direction(
    text: str, start: str, end: str, intent: TemporalIntent
) -> None:
    parser = AsyncMock()
    window = _window(start, end)
    parser.parse.return_value = (window,)
    result = await resolve_temporal_query(text, _NOW, _ZONE.key, parser)
    parser.parse.assert_awaited_once_with(text, _ANCHOR, _ZONE.key)
    expected = (
        TimeWindow(window.start, _NOW)
        if intent is TemporalIntent.HISTORICAL_RANGE
        else TimeWindow(_NOW, window.end)
    )
    assert result == TemporalQuery(intent, expected)


@pytest.mark.anyio
async def test_midnight_and_month_end() -> None:
    parser = AsyncMock()
    today = _window("2026-06-30", "2026-07-01")
    parser.parse.return_value = (today,)
    assert await resolve_temporal_query(
        "今天发生了什么", today.start, _ZONE.key, parser
    ) == TemporalQuery(TemporalIntent.NONE)
    assert await resolve_temporal_query(
        "今天有什么计划", today.start, _ZONE.key, parser
    ) == TemporalQuery(TemporalIntent.UPCOMING, today)
    past = _window("2026-06-01", "2026-07-01")
    parser.parse.return_value = (today, past)
    assert await resolve_temporal_query(
        "今天和本月做了什么", today.start, _ZONE.key, parser
    ) == TemporalQuery(
        TemporalIntent.HISTORICAL_RANGE, TimeWindow(past.start, today.start)
    )
    parser.parse.return_value = (past,)
    assert (
        await resolve_temporal_query(
            "本月有什么计划", today.start + 3600, _ZONE.key, parser
        )
    ).intent is TemporalIntent.HISTORICAL_RANGE


@pytest.mark.anyio
async def test_unrepresentable_anchor_keeps_independent_signal() -> None:
    parser = AsyncMock()
    for at, zone in [
        (253402300799, "Asia/Shanghai"),
        (-62135596800, "America/New_York"),
        (253402300799, "UTC"),
    ]:
        assert await resolve_temporal_query(
            "目前住在哪", at, zone, parser
        ) == TemporalQuery(TemporalIntent.CURRENT_STATE)
    parser.parse.assert_not_awaited()

"""验证本地日期解析器的日历转换、故障恢复和并发保护。"""

import asyncio
from datetime import date, datetime
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from mnemotrace.adapters.dates import Text2DateParser
from mnemotrace.ports.dates import DateParserUnavailable

_ZONE = ZoneInfo("Asia/Shanghai")
_ANCHOR = datetime(2026, 6, 15, 12, tzinfo=_ZONE)


@pytest.mark.anyio
async def test_real_worker_calendar_and_close() -> None:
    parser = Text2DateParser()
    try:
        await parser.warmup()
        long_text = "去年在哪工作？" + "这是另外一段话。" * 18 + "明年呢？"
        assert len(await parser.parse(long_text, _ANCHOR, _ZONE.key)) == 2
        (spring,) = await parser.parse("2026-03-08", _ANCHOR, "America/New_York")
        assert spring.end - spring.start == 23 * 3600
    finally:
        await parser.aclose()
    await parser.aclose()
    with pytest.raises(RuntimeError, match="日期解析器已关闭"):
        await parser.parse("last week", _ANCHOR, _ZONE.key)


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
async def test_cancelled_waiter_cannot_release_running_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = Text2DateParser()
    started, finish = asyncio.Event(), asyncio.Event()

    async def block(*args: object) -> list[tuple[date, date]]:
        started.set()
        await finish.wait()
        return []

    worker = AsyncMock(side_effect=block)
    monkeypatch.setattr(parser._worker, "aparse", worker)
    try:
        task = asyncio.create_task(parser.parse("今天", _ANCHOR, _ZONE.key))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await parser.parse("排队", _ANCHOR, _ZONE.key)
        worker.assert_awaited_once()
        finish.set()
        assert await parser.parse("恢复", _ANCHOR, _ZONE.key) == ()
        assert worker.await_count == 2
    finally:
        finish.set()
        await parser.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault",
    [RuntimeError(), TimeoutError(), KeyError("ranges"), TypeError(), OverflowError()],
)
async def test_failed_startup_allows_recovery_and_close(
    monkeypatch: pytest.MonkeyPatch, fault: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    parser = Text2DateParser()
    close = Mock()
    monkeypatch.setattr(parser._worker, "close", close)
    monkeypatch.setattr(
        parser._worker,
        "aparse",
        AsyncMock(side_effect=[fault, [(_ANCHOR.date(), _ANCHOR.date())]]),
    )
    try:
        await parser.warmup()
        assert f"日期解析预热失败 reason={type(fault).__name__}" in caplog.text
        assert "ranges" not in caplog.text
        assert len(await parser.parse("今天", _ANCHOR, _ZONE.key)) == 1
    finally:
        await parser.aclose()
    close.assert_called_once()


@pytest.mark.anyio
async def test_warmup_deadline_allows_next_parse(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    parser = Text2DateParser()
    monkeypatch.setattr("mnemotrace.adapters.dates._START_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(parser._worker, "aparse", AsyncMock(return_value=[]))
    try:
        await parser.warmup()
        assert "日期解析预热失败 reason=TimeoutError" in caplog.text
        async with asyncio.timeout(1):
            assert await parser.parse("今天", _ANCHOR, _ZONE.key) == ()
    finally:
        await parser.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault", [TimeoutError(), KeyError("ranges"), TypeError("invalid date pair")]
)
async def test_worker_failure_does_not_block_next_request(
    monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    parser = Text2DateParser()
    monkeypatch.setattr(parser._worker, "aparse", AsyncMock(side_effect=[fault, []]))
    try:
        with pytest.raises(DateParserUnavailable):
            await parser.parse("今天", _ANCHOR, _ZONE.key)
        assert await parser.parse("恢复", _ANCHOR, _ZONE.key) == ()
    finally:
        await parser.aclose()


@pytest.mark.anyio
async def test_failed_task_submission_releases_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = Text2DateParser()
    monkeypatch.setattr(parser._worker, "aparse", AsyncMock(return_value=[]))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                asyncio, "create_task", Mock(side_effect=RuntimeError("synthetic"))
            )
            with pytest.raises(DateParserUnavailable, match="RuntimeError"):
                await parser.parse("今天", _ANCHOR, _ZONE.key)
        async with asyncio.timeout(1):
            assert await parser.parse("恢复", _ANCHOR, _ZONE.key) == ()
    finally:
        await parser.aclose()


@pytest.mark.anyio
async def test_warmup_primes_worker_before_first_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = Text2DateParser()
    aparse = AsyncMock(return_value=[])
    monkeypatch.setattr(parser._worker, "aparse", aparse)
    try:
        await parser.warmup()
        aparse.assert_awaited_once()
    finally:
        await parser.aclose()

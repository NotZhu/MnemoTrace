"""通过可复用的本地子进程异步解析日期，不占用事件循环。"""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from text2date import ProcessParser  # type: ignore[import-untyped]

from ..domain.temporal import TimeWindow, local_timestamp
from ..ports.dates import DateParserUnavailable

_LOG = logging.getLogger(__name__)
_DEFAULT_PARSE_TIMEOUT_SECONDS = 2.0
_START_TIMEOUT_SECONDS = 10.0
_WARMUP_ANCHOR = datetime(2026, 1, 1, tzinfo=UTC)


def _create_parser(timeout: float) -> ProcessParser:
    worker = ProcessParser(timeout=timeout, start_timeout=_START_TIMEOUT_SECONDS)
    # 0.1.3 按系统编码读取 UTF-8 时区表，GBK 下静默丢失窗口。
    # 上游显式指定 UTF-8 或公开子进程编码配置后移除此兼容处理。
    worker._cmd[1:1] = ["-X", "utf8"]
    return worker


def _calendar_window(start: date, end: date, zone: ZoneInfo) -> TimeWindow:
    # 库返回含结束日的范围，跨夏令时不能直接加 86400 秒。
    return TimeWindow(
        local_timestamp(datetime.combine(start, time.min), zone),
        local_timestamp(datetime.combine(end + timedelta(days=1), time.min), zone),
    )


class _ParserClosed(RuntimeError):
    """关闭后调用属于生命周期错误，不能作为解析故障降级。"""


class Text2DateParser:
    """每个服务实例复用一个解析器，退出时调用 aclose。"""

    def __init__(self, *, timeout: float = _DEFAULT_PARSE_TIMEOUT_SECONDS) -> None:
        self._worker = _create_parser(timeout)
        self._lock = asyncio.Lock()
        self._pending: asyncio.Task[Any] | None = None

    def _completed(self, task: asyncio.Task[Any]) -> None:
        # 请求取消只结束等待，底层线程结束后才能放行下一个请求。
        self._pending = None
        self._lock.release()
        if not task.cancelled():
            task.exception()

    async def _run[T](
        self, operation: Callable[[ProcessParser], Coroutine[Any, Any, T]]
    ) -> T:
        await self._lock.acquire()
        work = None
        try:
            if self._worker is None:
                raise _ParserClosed("日期解析器已关闭")
            work = operation(self._worker)
            task = asyncio.create_task(work)
        except BaseException:
            self._lock.release()
            if work is not None:
                work.close()
            raise
        self._pending = task
        task.add_done_callback(self._completed)
        return await asyncio.shield(task)

    async def warmup(self) -> None:
        """启动子进程并完成首调预热；允许预热失败，后续解析按需恢复。"""

        async def _prime(worker: ProcessParser) -> None:
            await asyncio.to_thread(worker.load)
            await worker.aparse("today", _WARMUP_ANCHOR, "UTC")

        try:
            async with asyncio.timeout(_START_TIMEOUT_SECONDS):
                await self._run(_prime)
        except (OSError, RuntimeError, ValueError) as error:
            _LOG.warning("日期解析预热失败 reason=%s", type(error).__name__)

    async def parse(
        self, text: str, anchor: datetime, timezone: str
    ) -> tuple[TimeWindow, ...]:
        zone = ZoneInfo(timezone)
        try:
            ranges = await self._run(
                lambda worker: worker.aparse(text, anchor, timezone)
            )
        except _ParserClosed:
            raise
        # text2date 在解码子进程响应时直接索引 ranges 并解析日期对。
        except (
            OSError,
            RuntimeError,
            ValueError,
            OverflowError,
            KeyError,
            TypeError,
        ) as error:
            raise DateParserUnavailable(type(error).__name__) from error
        windows = []
        for start, end in ranges:
            if start is None or end is None or start > end:
                continue
            try:
                windows.append(_calendar_window(start, end, zone))
            except (OverflowError, ValueError):
                continue
        return tuple(windows)

    async def aclose(self) -> None:
        """等待已提交的解析结束并释放子进程。"""
        async with self._lock:
            if self._worker is not None:
                worker, self._worker = self._worker, None
                await asyncio.to_thread(worker.close)

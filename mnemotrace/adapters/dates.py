"""通过可复用的本地子进程异步解析日期，不占用事件循环。"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from text2date import ProcessParser  # type: ignore[import-untyped]

from ..domain.temporal import TimeWindow, local_timestamp

_LOG = logging.getLogger(__name__)
_DEFAULT_PARSE_TIMEOUT_SECONDS = 2.0
_START_TIMEOUT_SECONDS = 10.0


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


class Text2DateParser:
    """每个服务实例复用一个解析器，退出时调用 aclose。"""

    def __init__(self, *, timeout: float = _DEFAULT_PARSE_TIMEOUT_SECONDS) -> None:
        self._worker = _create_parser(timeout)
        self._lock = asyncio.Lock()

    async def parse(
        self, text: str, anchor: datetime, timezone: str
    ) -> tuple[TimeWindow, ...]:
        zone = ZoneInfo(timezone)
        async with self._lock:
            if self._worker is None:
                raise RuntimeError("日期解析器已关闭")
            try:
                ranges = await self._worker.aparse(text, anchor, timezone)
            except (OSError, RuntimeError, ValueError, OverflowError) as error:
                _LOG.warning("日期解析失败 (%s)", type(error).__name__)
                return ()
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

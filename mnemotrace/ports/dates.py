"""自然语言日期解析端口。"""

from datetime import datetime
from typing import Protocol

from ..domain.temporal import TimeWindow


class DateParserUnavailable(RuntimeError):
    """解析进程或通信不可用，调用方可保留独立方向信号。"""


class DateParser(Protocol):
    async def parse(
        self, text: str, anchor: datetime, timezone: str
    ) -> tuple[TimeWindow, ...]:
        """按文本顺序返回有界日期范围，无匹配返回空元组，运行故障抛出 DateParserUnavailable。"""
        ...

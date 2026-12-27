"""自然语言日期解析端口。"""

from datetime import datetime
from typing import Protocol

from ..domain.temporal import TimeWindow


class DateParser(Protocol):
    async def parse(
        self, text: str, anchor: datetime, timezone: str
    ) -> tuple[TimeWindow, ...]:
        """按文本顺序返回有界日期范围，不可用时返回空元组。"""
        ...

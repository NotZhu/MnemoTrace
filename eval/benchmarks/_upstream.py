"""公开数据在加载时使用的消息字段和时间格式。"""

import re
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from ..contracts import Case, Role, Session

type DatasetContents = tuple[list[Case], dict[str, tuple[Session, ...]]]

_ENGLISH_SESSION_TIME = re.compile(
    r"([0-9]{1,2}):([0-9]{1,2})\s+(am|pm)\s+on\s+([0-9]{1,2})\s+([a-z]+),\s+([0-9]{4})",
    re.ASCII | re.IGNORECASE,
)
_ENGLISH_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


class Upstream(BaseModel):
    """按上游发布格式读取字段。"""

    model_config = ConfigDict(coerce_numbers_to_str=True)


class TextTurn(Upstream):
    """上游历史中的一条文本消息。"""

    role: Role
    content: str


def utc(value: str) -> str:
    """将两个公开基准中无时区的时间统一按 UTC 解释。"""
    text = value.strip()
    if match := _ENGLISH_SESSION_TIME.fullmatch(text):
        hour_text, minute, period, day, month_text, year = match.groups()
        hour = int(hour_text)
        month = _ENGLISH_MONTHS.get(month_text.lower())
        if not 1 <= hour <= 12 or month is None:
            raise ValueError("上游英文日期的小时或月份无效")
        hour_24 = hour % 12 + (12 if period.lower() == "pm" else 0)
        date = datetime(int(year), month, int(day), hour_24, int(minute))
    else:
        simple = re.sub(r" \([A-Za-z]+\)(?= )", "", text).replace("/", "-")
        date = datetime.fromisoformat(simple)
    return (
        date.replace(tzinfo=UTC) if date.tzinfo is None else date.astimezone(UTC)
    ).isoformat()

"""公开数据在加载时使用的消息字段和时间格式。"""

import re
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from ..contracts import Case, Role, Session

type DatasetContents = tuple[list[Case], dict[str, tuple[Session, ...]]]


class Upstream(BaseModel):
    """按上游发布格式读取字段。"""

    model_config = ConfigDict(coerce_numbers_to_str=True)


class TextTurn(Upstream):
    """上游历史中的一条文本消息。"""

    role: Role
    content: str


def utc(value: str) -> str:
    """将两个公开基准中无时区的时间统一按 UTC 解释。"""
    if " on " in value:
        date = datetime.strptime(value.strip(), "%I:%M %p on %d %B, %Y")
    else:
        simple = re.sub(r" \([A-Za-z]+\)(?= )", "", value.strip()).replace("/", "-")
        date = datetime.fromisoformat(simple)
    return (
        date.replace(tzinfo=UTC) if date.tzinfo is None else date.astimezone(UTC)
    ).isoformat()

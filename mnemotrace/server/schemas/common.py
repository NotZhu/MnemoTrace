"""校验 REST 与 MCP 共用的字段。"""

import re
from datetime import UTC, datetime
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

from ...domain._validation import require_nonblank, timestamp
from ...domain.errors import DomainError

_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)


def _nonblank_text(value: str) -> str:
    require_nonblank(value, "文本")
    if "\x00" in value:
        raise ValueError("文本不能包含空字符")
    value.encode("utf-8")
    return value


def _validate_rfc3339_text(value: object) -> str:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise ValueError("须为带时区且最多六位小数的 RFC 3339 日期时间")
    return value


def _normalize_utc(value: datetime) -> datetime:
    try:
        utc_value = value.astimezone(UTC)
    except OverflowError:
        raise ValueError("转换后的 UTC 时间超出支持范围") from None
    timestamp(utc_value.timestamp(), "时间", DomainError)
    return utc_value


def _validate_iana_timezone(value: str) -> str:
    _nonblank_text(value)
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("须为有效的 IANA 时区名") from exc
    return value


NonblankText = Annotated[str, AfterValidator(_nonblank_text)]
IanaTimezone = Annotated[str, AfterValidator(_validate_iana_timezone)]
SessionKey = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")
]
ResourceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
UtcDatetime = Annotated[AwareDatetime, AfterValidator(_normalize_utc)]
RFC3339 = Annotated[UtcDatetime, BeforeValidator(_validate_rfc3339_text)]


class PageQuery(BaseModel):
    """空间、会话和事实列表共用的分页参数。"""

    model_config = ConfigDict(extra="forbid")

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    cursor: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")] | None = None

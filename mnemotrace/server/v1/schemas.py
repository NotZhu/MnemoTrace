"""定义 REST 空间管理和请求头的契约。"""

from datetime import datetime
from typing import Annotated, NotRequired, Self

from fastapi import Header
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    NonNegativeInt,
    StringConstraints,
    with_config,
)
from typing_extensions import TypedDict

from ...domain.space import Space
from ...domain.time import utc_datetime
from ..mcp.settings import MCP_TOOLS, McpToolName
from ..schemas.common import IanaTimezone, NonblankText


def _strip_text(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")
]

CREATED_LOCATION = {
    "headers": {
        "Location": {
            "description": "创建的资源地址",
            "schema": {"type": "string", "format": "uri-reference"},
        }
    }
}


type _SpaceNameText = Annotated[
    NonblankText,
    StringConstraints(min_length=1, max_length=128),
    BeforeValidator(_strip_text),
]


@with_config(ConfigDict(extra="forbid"))
class SpaceName(TypedDict):
    """创建空间时提供的名称。"""

    name: _SpaceNameText
    timezone: NotRequired[IanaTimezone]


@with_config(ConfigDict(extra="forbid", json_schema_extra={"minProperties": 1}))
class SpacePatch(TypedDict, total=False):
    """更新空间名称或记忆策略。"""

    name: _SpaceNameText
    memory_decay: Annotated[bool, Field(strict=True)]
    profile_auto_refresh: Annotated[bool, Field(strict=True)]
    session_summary_enabled: Annotated[bool, Field(strict=True)]
    mcp_enabled_tools: (
        Annotated[list[McpToolName], Field(max_length=len(MCP_TOOLS))] | None
    )
    mcp_instructions: Annotated[NonblankText, Field(max_length=4000)] | None


def _require_space_update(patch: SpacePatch) -> SpacePatch:
    if not patch:
        raise ValueError("请提供要更新的空间设置")
    tools = patch.get("mcp_enabled_tools")
    if tools is not None and len(tools) != len(set(tools)):
        raise ValueError("MCP 工具列表不能包含重复项")
    return patch


type SpacePatchBody = Annotated[SpacePatch, AfterValidator(_require_space_update)]


class SpaceResponse(BaseModel):
    """账号下可访问的空间。"""

    space_id: str
    name: str
    timezone: str
    memory_decay: bool
    profile_auto_refresh: bool
    session_summary_enabled: bool
    mcp_enabled_tools: tuple[str, ...] | None
    mcp_instructions: str | None
    created_at: datetime

    @classmethod
    def from_space(cls, space: Space) -> Self:
        """将核心的 UTC epoch 秒转为 HTTP 日期时间。"""
        return cls(
            space_id=space.id.value,
            name=space.name,
            timezone=space.timezone,
            memory_decay=space.memory_decay,
            profile_auto_refresh=space.profile_auto_refresh,
            session_summary_enabled=space.session_summary_enabled,
            mcp_enabled_tools=space.mcp_enabled_tools,
            mcp_instructions=space.mcp_instructions,
            created_at=utc_datetime(space.created_at),
        )


class SpaceStatsResponse(BaseModel):
    """空间内的可见事实、会话、已保存原文总数，以及按日与按分类的事实统计。"""

    current_fact_count: NonNegativeInt
    historical_fact_count: NonNegativeInt
    session_count: NonNegativeInt
    message_count: NonNegativeInt
    daily_fact_counts: dict[str, NonNegativeInt]
    label_counts: dict[str, NonNegativeInt]


class SpacePage(BaseModel):
    """按空间 ID 分页的结果。"""

    items: list[SpaceResponse]
    next_cursor: str | None

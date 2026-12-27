"""定义具有单一所有者的空间。"""

from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ._validation import require_nonblank, require_type, timestamp
from .errors import InvalidSpace
from .ids import SpaceId


@dataclass(frozen=True)
class SpaceStats:
    """同一空间快照中的事实、会话、原文计数，以及按日和按分类的事实统计。"""

    current_fact_count: int
    historical_fact_count: int
    session_count: int
    message_count: int
    daily_fact_counts: dict[str, int] = field(default_factory=dict)
    label_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Space:
    """标识一个所有者名下的空间及其创建时刻。"""

    id: SpaceId
    owner_id: str
    name: str
    created_at: float
    memory_decay: bool = False
    profile_auto_refresh: bool = False
    session_summary_enabled: bool = False
    mcp_enabled_tools: tuple[str, ...] | None = None
    mcp_instructions: str | None = None
    timezone: str = "UTC"

    def __post_init__(self) -> None:
        validate_timezone(self.timezone)
        require_type(self.id, SpaceId, "id", InvalidSpace)
        require_nonblank(self.owner_id, "owner_id", InvalidSpace)
        require_nonblank(self.name, "name", InvalidSpace)
        require_type(self.memory_decay, bool, "memory_decay", InvalidSpace)
        require_type(
            self.profile_auto_refresh, bool, "profile_auto_refresh", InvalidSpace
        )
        require_type(
            self.session_summary_enabled, bool, "session_summary_enabled", InvalidSpace
        )
        created_at = timestamp(self.created_at, "created_at", InvalidSpace)
        object.__setattr__(self, "created_at", created_at)


def validate_timezone(name: str) -> str:
    """拒绝未知时区及非法路径。"""
    require_nonblank(name, "timezone", InvalidSpace)
    try:
        ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise InvalidSpace("timezone 须为有效的 IANA 时区名称") from None
    return name

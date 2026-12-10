"""序列化会话登记和列表。"""

from datetime import UTC, datetime
from typing import Self

from pydantic import BaseModel

from ...ports.storage import SessionRegistration


class SessionResponse(BaseModel):
    """空间内的会话登记，创建时间以 UTC 返回。"""

    session_id: str
    created_at: datetime

    @classmethod
    def from_registration(cls, session: SessionRegistration) -> Self:
        """将会话登记转换为 HTTP 响应。"""
        return cls(
            session_id=session.session_id.value,
            created_at=session.created_at.astimezone(UTC),
        )


class SessionPage(BaseModel):
    """按创建时间分页的会话登记。"""

    items: list[SessionResponse]
    next_cursor: str | None

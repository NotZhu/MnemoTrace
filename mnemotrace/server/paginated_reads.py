"""解析 REST 与 MCP 共用的列表游标并序列化查询结果。"""

from pydantic import BaseModel, ConfigDict

from ..application.operations import OperationStatus
from ..domain.ids import SessionId, SpaceId
from ..ports.storage import SessionUnavailable, Storage
from .dependencies import OperationAccess
from .page_cursor import SequencePageCursor, SessionPageCursor
from .schemas.common import NonblankText, PageQuery
from .schemas.memory import MessagePage, MessageResponse
from .schemas.operations import (
    OperationListQuery,
    OperationPage,
    OperationSummary,
)
from .schemas.sessions import SessionPage, SessionResponse


class OperationListScope(BaseModel):
    """标识任务列表的空间和完整筛选范围。"""

    model_config = ConfigDict(extra="forbid")

    space_id: NonblankText
    status: OperationStatus | None
    session_id: NonblankText | None


class MessageListScope(BaseModel):
    """标识原文页所属的空间和会话。"""

    model_config = ConfigDict(extra="forbid")

    space_id: NonblankText
    session_id: NonblankText


OperationPageCursor = SequencePageCursor[OperationListScope]
MessagePageCursor = SequencePageCursor[MessageListScope]


async def read_operation_page(
    operations: OperationAccess,
    owner_id: str,
    space_id: SpaceId,
    query: OperationListQuery,
) -> OperationPage:
    """读取授权空间内按接收顺序倒序排列的任务。"""
    scope = OperationListScope(
        space_id=space_id.value, status=query.status, session_id=query.session_id
    )
    items = await operations.list(
        owner_id,
        space_id,
        status=query.status,
        session_id=SessionId(query.session_id)
        if query.session_id is not None
        else None,
        after=OperationPageCursor.position_for(query.cursor, scope),
        limit=query.limit + 1,
    )
    return OperationPage(
        items=[
            OperationSummary.from_operation(item) for _, item in items[: query.limit]
        ],
        next_cursor=(
            OperationPageCursor(
                scope=scope, position=items[query.limit - 1][0]
            ).encode()
            if len(items) > query.limit
            else None
        ),
    )


async def read_session_page(
    storage: Storage, space_id: SpaceId, query: PageQuery
) -> SessionPage:
    """读取授权空间内按创建时间倒序排列的会话。"""
    async with storage.session(space_id) as reader:
        after = SessionPageCursor.position_for(query.cursor, space_id.value)
        sessions = await reader.list_sessions(after=after, limit=query.limit + 1)
    next_cursor = None
    if len(sessions) > query.limit:
        last = sessions[query.limit - 1]
        next_cursor = SessionPageCursor(
            space_id=space_id.value,
            session_id=last.session_id.value,
            created_at=last.created_at,
        ).encode()
    return SessionPage(
        items=[
            SessionResponse.from_registration(item) for item in sessions[: query.limit]
        ],
        next_cursor=next_cursor,
    )


async def read_session_message_page(
    storage: Storage, space_id: SpaceId, session_id: SessionId, query: PageQuery
) -> MessagePage:
    """检查会话登记并按追加顺序读取一页原文。"""
    scope = MessageListScope(space_id=space_id.value, session_id=session_id.value)
    async with storage.session(space_id) as reader:
        if not await reader.has_session(session_id):
            raise SessionUnavailable
        after = MessagePageCursor.position_for(query.cursor, scope)
        messages = await reader.list_session_messages(
            session_id, after=after, limit=query.limit + 1
        )
    return MessagePage(
        items=[
            MessageResponse.from_message(message)
            for _, message in messages[: query.limit]
        ],
        next_cursor=(
            MessagePageCursor(
                scope=scope, position=messages[query.limit - 1][0]
            ).encode()
            if len(messages) > query.limit
            else None
        ),
    )

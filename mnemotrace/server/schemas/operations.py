"""定义写入任务的消息批次、进度和分页契约。"""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field

from ...application.operations import Operation, OperationStatus, SubmitCommand
from ...application.remember import MessageInput, RememberStage
from ...domain.enums import Role
from ...domain.ids import SessionId
from .common import RFC3339, NonblankText, PageQuery, SessionKey


class RememberMessage(BaseModel):
    """一条待抽取的原文。"""

    model_config = ConfigDict(extra="forbid")

    role: Role
    content: NonblankText
    event_time: RFC3339 | None = None

    def to_input(self) -> MessageInput:
        """转换为核心写入接受的消息。"""
        role: Literal["user", "assistant"] = (
            "user" if self.role == Role.USER else "assistant"
        )
        return MessageInput(
            role,
            self.content,
            self.event_time.timestamp() if self.event_time is not None else None,
        )


class RememberRequest(BaseModel):
    """按会话内的发言顺序接收非空批次。"""

    model_config = ConfigDict(extra="forbid")

    session_id: SessionKey | None = None
    messages: Annotated[list[RememberMessage], Field(min_length=1, max_length=64)]

    def to_command(self, key: str) -> SubmitCommand:
        return SubmitCommand(
            tuple(message.to_input() for message in self.messages),
            key,
            SessionId(self.session_id) if self.session_id is not None else None,
        )


class OperationError(BaseModel):
    """后台失败的公开分类。"""

    code: str
    stage: RememberStage | None = None


class OperationSummary(BaseModel):
    """写入进度与失败诊断。"""

    operation_id: str
    session_id: SessionKey
    status: OperationStatus
    attempts: Annotated[int, Field(ge=0)]
    created_at: datetime
    updated_at: datetime
    next_retry_at: datetime | None = None
    error: OperationError | None = None

    @classmethod
    def from_operation(cls, item: Operation) -> Self:
        """投影列表和详情共用的任务字段。"""
        return cls(
            operation_id=item.operation_id,
            session_id=item.session_id.value,
            status=item.status,
            attempts=item.attempts,
            created_at=item.created_at.astimezone(UTC),
            updated_at=item.updated_at.astimezone(UTC),
            next_retry_at=item.next_retry_at.astimezone(UTC)
            if item.next_retry_at
            else None,
            error=OperationError(code=item.error_code, stage=item.error_stage)
            if item.error_code
            else None,
        )


class OperationResponse(OperationSummary):
    """写入进度与已发布的结果摘要。"""

    message_ids: list[str] | None = None
    fact_change_count: int | None = None

    @classmethod
    def from_operation(cls, item: Operation) -> Self:
        """在任务状态的基础上添加已发布的结果。"""
        return cls(
            **OperationSummary.from_operation(item).model_dump(),
            message_ids=list(item.message_ids)
            if item.message_ids is not None
            else None,
            fact_change_count=item.fact_change_count,
        )


class OperationListQuery(PageQuery):
    """查询同一空间内指定状态或会话的任务。"""

    status: OperationStatus | None = None
    session_id: SessionKey | None = None


class OperationPage(BaseModel):
    """一页按接收顺序排列的任务。"""

    items: list[OperationSummary]
    next_cursor: str | None

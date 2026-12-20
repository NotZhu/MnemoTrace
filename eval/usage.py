"""定义评测 Worker 采集文件和公开写入请求的最小字段集。"""

from enum import Enum
from typing import Annotated, Literal, assert_never

from pydantic import Field

from .contracts import Record
from .mnemotrace_contract import MAX_BATCH_MESSAGES, ResourceId, SessionId

_Count = Annotated[int, Field(strict=True, ge=0)]
_Messages = Annotated[int, Field(strict=True, ge=1, le=MAX_BATCH_MESSAGES)]


class WriteSucceeded(Record):
    """按已验证的消息回执统计成功写入量。"""

    operation_id: ResourceId
    message_count: _Messages
    fact_change_count: _Count | None = None


class WriteAccepted(Record):
    """写入批次的受理记录。"""

    operation_id: ResourceId
    session_id: SessionId
    batch: _Count
    message_count: _Messages


class WriteIssue(Record):
    """记录失败或轮询未确认的受控原因。"""

    operation_id: ResourceId
    reason: str = Field(pattern=r"^[a-z0-9_]{1,80}$")


class WriteRole(Enum):
    """内部计量角色，事件仍以原始请求模式保存。"""

    EXTRACTION = "extraction"
    DECISION = "decision"
    EMBEDDING = "embedding"

    @property
    def requires_output(self) -> bool:
        return self is WriteRole.EXTRACTION


class WriteCall(Record):
    """一次实际传输尝试。仅保留计量信息，不接收提示词或响应正文。"""

    operation_id: ResourceId
    attempt_id: ResourceId
    model: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")
    mode: Literal["json_schema", "json_object", "prompt", "noul", "embedding"]
    prompt_tokens: _Count | None
    completion_tokens: _Count | None
    elapsed_ms: float = Field(strict=True, ge=0, allow_inf_nan=False)
    outcome: Literal[
        "ok",
        "cancelled",
        "timeout",
        "auth",
        "quota",
        "rate_limit",
        "input_limit",
        "request",
        "upstream",
        "connection",
        "protocol",
        "response_limit",
    ]

    @property
    def role(self) -> WriteRole:
        match self.mode:
            case "json_schema" | "json_object" | "prompt":
                return WriteRole.EXTRACTION
            case "noul":
                return WriteRole.DECISION
            case "embedding":
                return WriteRole.EMBEDDING
            case _:
                assert_never(self.mode)

    @property
    def missing_usage(self) -> bool:
        """决策与嵌入请求仅需输入用量。"""
        return self.prompt_tokens is None or (
            self.role.requires_output and self.completion_tokens is None
        )


class CaptureEnd(Record):
    """用文件尾的计数识别未正常关闭、丢行或采集出错的文件。"""

    kind: Literal["capture_end"] = "capture_end"
    requests: _Count
    errors: _Count

"""评测阶段共享的数据类型和运行范围标识。"""

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt

from .mnemotrace_contract import ResourceId

PROTOCOL_VERSION = "mnemotrace-eval-1"
EVIDENCE_SEPARATOR = "\n\n"

type Benchmark = Literal["longmemeval-s", "locomo", "personamem-v2"]
type BackendName = Literal["mnemotrace", "full-context", "bm25"]
type Stage = Literal["ingest", "retrieve", "answer", "score", "cleanup"]
type Role = Literal["user", "assistant", "system"]
_SCOPE = re.compile(r"mnemo-eval-[a-f0-9]{32}-[a-f0-9]{16}")


def validate_scope(scope: str) -> str:
    """限制评测空间名的格式。"""
    if not _SCOPE.fullmatch(scope):
        raise ValueError("评测资源名不在允许范围")
    return scope


def scoped_name(run_id: str, history_id: str) -> str:
    """派生专用于本次运行和一份历史的范围标识。"""
    digest = sha256(history_id.encode()).hexdigest()[:16]
    return validate_scope(f"mnemo-eval-{run_id}-{digest}")


class EvaluationError(RuntimeError):
    """表示可记录、可恢复的评测执行错误。"""

    def __init__(self, message: str, *, raw: JsonValue = None) -> None:
        super().__init__(message)
        self.raw = raw


@dataclass(frozen=True, slots=True)
class Turn:
    """保留上游发言标识、顺序、说话人和可用时间。"""

    id: str
    role: Role
    text: str
    sent_at: str | None = None
    speaker: str | None = None


@dataclass(frozen=True, slots=True)
class Session:
    """一段按输入顺序排列的原始会话。"""

    id: str
    turns: tuple[Turn, ...]
    event_time: str | None = None


@dataclass(frozen=True, slots=True)
class Query:
    """提供给检索或回答阶段的公开问题。"""

    text: str
    event_time: str | None = None
    choices: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reference:
    """仅由评分阶段读取的答案和证据标识。"""

    category: str
    answer: str
    evidence: tuple[str, ...] = ()
    abstention: bool = False
    correct_choice: str | None = None
    unmapped_evidence: tuple[str, ...] = ()

    @property
    def has_retrieval_labels(self) -> bool:
        """判断题目是否有完整可核验的检索标注。"""
        return bool(self.evidence) and not (self.abstention or self.unmapped_evidence)


@dataclass(frozen=True, slots=True)
class Case:
    """将题目与其历史及评分标注关联。"""

    id: str
    history_id: str
    query: Query
    reference: Reference


class Record(BaseModel):
    """规范持久化记录的解析行为。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Evidence(Record):
    """记录一条召回文本和可核验的来源。"""

    text: str
    session_ids: tuple[str, ...] = ()
    turn_ids: tuple[str, ...] = ()


class SourceMessage(Record):
    """服务返回的原文及其对应的数据集来源。"""

    message_id: ResourceId
    session_id: str
    turn_id: str
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    sent_at: str | None
    created_at: str


class Retrieval(Record):
    """保存候选证据、排名属性、来源映射状态和原始响应。

    Attributes:
        is_ranked: 后端是否按相关性返回候选，空召回也可以有排名属性。
        sources_mappable: 返回候选的来源是否均可映射，空召回视为可映射。
    """

    evidence: tuple[Evidence, ...]
    is_ranked: StrictBool
    sources_mappable: StrictBool
    source_messages: tuple[SourceMessage, ...] = ()
    source_messages_truncated: StrictBool = False
    raw: JsonValue = None


class ModelCall(Record):
    """保留一次请求的响应和已测得的 token 计数。"""

    status: int | None = Field(ge=100, le=599)
    raw: JsonValue
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)


class Completion(Record):
    """记录模型响应和供应商返回的实际用量。"""

    text: str
    model: str
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    raw: JsonValue = None


class Answer(Record):
    """保留实际送给回答模型的上下文和提示词。"""

    context: str
    prompt: str
    context_tokens: int = Field(ge=0)
    used_candidate_ranks: tuple[StrictInt, ...]
    used_source_ids: tuple[ResourceId, ...] = ()
    source_tokens: int = Field(default=0, ge=0)
    sources_truncated: StrictBool = False
    completion: Completion


class ContextEvidence(Record):
    """记录回答上下文完整保留的金标会话来源。"""

    gold_session_count: int = Field(ge=1)
    covered_session_ids: tuple[str, ...]


class Score(Record):
    """记录逐题判定及用于重算的原始裁判响应。"""

    correct: StrictBool
    judge: Completion | None = None

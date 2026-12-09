"""定义召回、事实和来源读取使用的 HTTP 请求与响应。"""

from datetime import datetime
from typing import Annotated, Self, TypedDict

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from ...application.answer import AnswerStatus
from ...application.graph_recall import (
    DEFAULT_GRAPH_HOPS,
    MAX_EXPLICIT_ANCHORS,
    MAX_GRAPH_HOPS,
    MAX_GRAPH_PREDICATES,
    GraphRecallOptions,
)
from ...application.recall import (
    DEFAULT_TOP_K,
    MAX_QUERY_CHARS,
    MAX_TOP_K,
    RecallDegradedReason,
    RecallEvidence,
    RecallFilters,
    RecallRelation,
    RecallResult,
)
from ...domain.enums import Role, Source
from ...domain.fact import Fact
from ...domain.ids import EntityId
from ...domain.message import Message
from ...domain.time import optional_utc_datetime, utc_datetime
from ...domain.values import KNOWN_LABELS, Label, Predicate
from ...ports.queries import FactState
from .schemas import RFC3339, NonblankText, PageQuery

IdText = Annotated[NonblankText, StringConstraints(max_length=256)]
_QueryText = Annotated[NonblankText, StringConstraints(max_length=MAX_QUERY_CHARS)]


def _validate_label(value: str) -> str:
    return Label(value).value


_LabelText = Annotated[
    str,
    AfterValidator(_validate_label),
    Field(json_schema_extra={"enum": sorted(KNOWN_LABELS)}),
]


class GraphOptions(BaseModel):
    """限制一次图召回的起点、谓词与深度。"""

    model_config = ConfigDict(extra="forbid")

    origin_entity_ids: (
        Annotated[list[IdText], Field(max_length=MAX_EXPLICIT_ANCHORS)] | None
    ) = None
    predicates: (
        Annotated[
            list[NonblankText], Field(min_length=1, max_length=MAX_GRAPH_PREDICATES)
        ]
        | None
    ) = None
    max_hops: Annotated[int, Field(strict=True, ge=1, le=MAX_GRAPH_HOPS)] = (
        DEFAULT_GRAPH_HOPS
    )

    def to_core(self) -> GraphRecallOptions:
        """保留自动选取起点和显式空起点的区别。"""
        return GraphRecallOptions(
            origin_entity_ids=(
                tuple(EntityId(value) for value in self.origin_entity_ids)
                if self.origin_entity_ids is not None
                else None
            ),
            predicates=(
                tuple(Predicate(value) for value in self.predicates)
                if self.predicates is not None
                else None
            ),
            max_hops=self.max_hops,
        )


class RecallFilterRequest(BaseModel):
    """筛选召回候选的标签和来源。"""

    model_config = ConfigDict(extra="forbid")

    labels: list[_LabelText] = Field(default_factory=list)
    source: Source | None = None

    def to_core(self) -> RecallFilters:
        """转换为核心召回使用的领域条件。"""
        return RecallFilters(tuple(map(Label, self.labels)), self.source)


class RecallRequest(BaseModel):
    """查询单一空间内的事实证据。"""

    model_config = ConfigDict(extra="forbid")

    query: _QueryText
    top_k: Annotated[int, Field(strict=True, ge=1, le=MAX_TOP_K)] = DEFAULT_TOP_K
    as_of: RFC3339 | None = None
    graph: GraphOptions | None = None
    rerank: Annotated[bool, Field(strict=True)] | None = None
    prefer_recent: Annotated[bool, Field(strict=True)] = False
    track_usage: Annotated[bool, Field(strict=True)] = True
    include_sensitive: Annotated[bool, Field(strict=True)] = False
    filters: RecallFilterRequest | None = None
    max_evidence_chars: Annotated[int, Field(strict=True, ge=1)] | None = None


class AnswerRequest(RecallRequest):
    """在单一空间内召回证据并流式生成回答。"""


class AnswerDeltaEventResponse(BaseModel):
    """SSE delta 事件携带的文本增量。"""

    text: str


class AnswerDoneEventResponse(BaseModel):
    """SSE done 事件携带的最终回答状态。"""

    answer_status: AnswerStatus


class FactListQuery(PageQuery):
    """筛选事实的业务有效状态并按键集分页。"""

    state: FactState = "current"
    as_of: RFC3339 | None = None
    include_sensitive: bool = False
    labels: list[_LabelText] = Field(default_factory=list)
    source: Source | None = None
    q: (
        Annotated[
            NonblankText,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def validate_state_time(self) -> Self:
        """完整时间线不使用有效时点过滤。"""
        if self.state == "all" and self.as_of is not None:
            raise ValueError("state 为 all 时须省略 as_of")
        return self


class RelationResponse(BaseModel):
    """实体关系事实的两个端点和规范谓词。"""

    subject_entity_id: str
    predicate: str
    object_entity_id: str

    @classmethod
    def from_relation(cls, relation: RecallRelation) -> Self:
        """转换关系中的领域标识。"""
        return cls(
            subject_entity_id=relation.subject_id.value,
            predicate=relation.predicate.value,
            object_entity_id=relation.object_entity_id.value,
        )


class EvidenceResponse(BaseModel):
    """模型可使用的事实证据，不展开原文。"""

    fact_id: str
    text: str
    valid_at: datetime | None
    invalid_at: datetime | None
    source_message_ids: list[str]
    relation: RelationResponse | None


class _EvidenceFields(TypedDict):
    fact_id: str
    text: str
    valid_at: datetime | None
    invalid_at: datetime | None
    source_message_ids: list[str]
    relation: RelationResponse | None


def _evidence_fields(evidence: RecallEvidence) -> _EvidenceFields:
    return {
        "fact_id": evidence.fact_id.value,
        "text": evidence.text,
        "valid_at": optional_utc_datetime(evidence.valid_at),
        "invalid_at": optional_utc_datetime(evidence.invalid_at),
        "source_message_ids": [item.value for item in evidence.source_message_ids],
        "relation": (
            RelationResponse.from_relation(evidence.relation)
            if evidence.relation is not None
            else None
        ),
    }


class RecallResponse(BaseModel):
    """按相关性排序的证据及降级、重排与预算结果。"""

    evidence: list[EvidenceResponse]
    degraded_reason: RecallDegradedReason | None
    rerank_applied: bool
    truncated: bool

    @classmethod
    def from_result(cls, result: RecallResult) -> Self:
        """按核心给出的顺序生成 HTTP 证据。"""
        return cls(
            evidence=[
                EvidenceResponse(**_evidence_fields(item)) for item in result.evidence
            ],
            degraded_reason=result.degraded_reason,
            rerank_applied=result.rerank_applied,
            truncated=result.truncated,
        )


class FactResponse(EvidenceResponse):
    """在证据基础上提供事实的收录、首次获知截止和可见性信息。"""

    recorded_at: datetime
    expired_at: datetime | None
    sensitive: bool
    source: Source
    labels: list[str]

    @classmethod
    def from_fact(cls, fact: Fact) -> Self:
        """将存储事实转换为公开详情。"""
        return cls(
            **_evidence_fields(RecallEvidence.from_fact(fact)),
            recorded_at=utc_datetime(fact.recorded_at),
            expired_at=optional_utc_datetime(fact.expired_at),
            sensitive=fact.sensitive,
            source=fact.source,
            labels=[label.value for label in fact.labels],
        )


class FactPage(BaseModel):
    """可见事实的一页结果。"""

    items: list[FactResponse]
    next_cursor: str | None
    evaluated_at: datetime


class TimelineQueryParams(PageQuery):
    """按事件发生时间倒序分页读取时间线。"""

    include_sensitive: bool = False


class TimelineEntryResponse(BaseModel):
    """时间线主轴事实及其收拢的旧事实链。"""

    fact: FactResponse
    superseded: list[FactResponse]


class TimelinePage(BaseModel):
    """可见时间线的一页结果。"""

    items: list[TimelineEntryResponse]
    next_cursor: str | None
    evaluated_at: datetime


class MessageResponse(BaseModel):
    """独立读取的一条会话原文。"""

    message_id: str
    session_id: str
    role: Role
    content: str
    event_time: datetime | None
    recorded_at: datetime

    @classmethod
    def from_message(cls, message: Message) -> Self:
        """以 UTC 表示原文的事件和收录时间。"""
        return cls(
            message_id=message.id.value,
            session_id=message.session_id.value,
            role=message.role,
            content=message.content,
            event_time=optional_utc_datetime(message.event_time),
            recorded_at=utc_datetime(message.recorded_at),
        )


class MessagePage(BaseModel):
    """按追加位置分页的会话原文。"""

    items: list[MessageResponse]
    next_cursor: str | None

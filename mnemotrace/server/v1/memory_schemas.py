"""定义 REST 的召回、流式问答和事实列表契约。"""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ...application.answer import AnswerStatus
from ...application.graph_recall import (
    DEFAULT_GRAPH_HOPS,
    MAX_EXPLICIT_ANCHORS,
    MAX_GRAPH_HOPS,
    MAX_GRAPH_PREDICATES,
    GraphRecallOptions,
)
from ...application.recall import DEFAULT_TOP_K, MAX_QUERY_CHARS, MAX_TOP_K
from ...domain.entity import EntityType
from ...domain.enums import Source
from ...domain.ids import EntityId
from ...domain.temporal import FactKind
from ...domain.values import Predicate
from ...ports.queries import MAX_GRAPH_EDGES, FactState
from ..schemas.common import (
    RFC3339,
    IanaTimezone,
    NonblankText,
    PageQuery,
)
from ..schemas.memory import (
    FactResponse,
    LabelText,
    RecallFilterRequest,
    ScheduleResponse,
    SourceMessageOptions,
    TemporalResponse,
)

IdText = Annotated[NonblankText, StringConstraints(max_length=256)]
_QueryText = Annotated[NonblankText, StringConstraints(max_length=MAX_QUERY_CHARS)]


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


class RecallRequest(SourceMessageOptions):
    """查询单一空间内的事实证据。"""

    model_config = ConfigDict(extra="forbid")

    query: _QueryText
    top_k: Annotated[int, Field(strict=True, ge=1, le=MAX_TOP_K)] = DEFAULT_TOP_K
    reference_time: RFC3339 | None = None
    graph: GraphOptions | None = None
    rerank: Annotated[bool, Field(strict=True)] | None = None
    prefer_recent: Annotated[bool, Field(strict=True)] = False
    track_usage: Annotated[bool, Field(strict=True)] = True
    include_sensitive: Annotated[bool, Field(strict=True)] = False
    filters: RecallFilterRequest | None = None


class AnswerRequest(RecallRequest):
    """在单一空间内召回证据并流式生成回答。"""


class AnswerDeltaEventResponse(BaseModel):
    """SSE delta 事件携带的文本增量。"""

    text: str


class AnswerDoneEventResponse(BaseModel):
    """SSE done 事件携带的最终回答状态。"""

    answer_status: AnswerStatus


SearchTerm = Annotated[
    NonblankText, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]


class GraphParams(BaseModel):
    """按实体或谓词搜索有界关系图。"""

    model_config = ConfigDict(extra="forbid")
    state: FactState = "current"
    include_sensitive: bool = False
    q: SearchTerm | None = None
    entity_types: list[EntityType] = Field(default_factory=list)
    limit: int = Field(default=MAX_GRAPH_EDGES, ge=1, le=MAX_GRAPH_EDGES)


class GraphNode(BaseModel):
    entity_id: str
    name: str
    entity_type: EntityType
    created_at: datetime


class GraphEdge(BaseModel):
    fact_id: str
    subject_entity_id: str
    predicate: str
    object_entity_id: str
    text: str
    kind: FactKind
    schedule: ScheduleResponse | None
    valid_at: TemporalResponse | None
    invalid_at: TemporalResponse | None
    status: Literal["current", "history", "future"]


class GraphResponse(BaseModel):
    """默认包含固定用户和返回关系涉及的实体，所有状态按同一时刻计算。"""

    nodes: list[GraphNode]
    edges: list[GraphEdge]
    has_more: bool
    evaluated_at: datetime


class FactListQuery(PageQuery):
    """筛选事实的业务有效状态并按键集分页。"""

    state: FactState = "current"
    as_of: RFC3339 | None = None
    include_sensitive: bool = False
    labels: list[LabelText] = Field(default_factory=list)
    source: Source | None = None
    q: SearchTerm | None = None

    @model_validator(mode="after")
    def validate_state_time(self) -> Self:
        """完整时间线不使用有效时点过滤。"""
        if self.state == "all" and self.as_of is not None:
            raise ValueError("state 为 all 时须省略 as_of")
        return self


class FactPage(BaseModel):
    """可见事实的一页结果。"""

    items: list[FactResponse]
    next_cursor: str | None
    evaluated_at: datetime


class TimelineQueryParams(PageQuery):
    """按事件发生时间倒序分页读取时间线，支持双向续页与按时间点跳转。"""

    calendar_only: bool = False
    include_sensitive: bool = False
    prev_cursor: NonblankText | None = None
    since: RFC3339 | None = None
    before: RFC3339 | None = None

    @model_validator(mode="after")
    def validate_positioning(self) -> Self:
        """校验游标方向与半开时间范围。"""
        if self.cursor is not None and self.prev_cursor is not None:
            raise ValueError("cursor 与 prev_cursor 互斥")
        if (
            self.since is not None
            and self.before is not None
            and self.since >= self.before
        ):
            raise ValueError("since 必须早于 before")
        return self


class TimelineMonthsQuery(BaseModel):
    """按可见性和时区读取月份索引。"""

    model_config = ConfigDict(extra="forbid")
    include_sensitive: bool = False
    calendar_only: bool = False
    tz: IanaTimezone = "UTC"


class TimelineMonths(BaseModel):
    """可见主事实所在的自然月，按时间倒序去重。"""

    months: list[str]


class TimelineEntryResponse(BaseModel):
    """时间线主轴事实及其收拢的旧事实链。"""

    fact: FactResponse
    superseded: list[FactResponse]


class TimelinePage(BaseModel):
    """可见时间线的一页结果。"""

    items: list[TimelineEntryResponse]
    next_cursor: str | None
    prev_cursor: str | None
    evaluated_at: datetime

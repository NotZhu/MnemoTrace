"""定义事实、召回证据与来源原文共用的契约。"""

from datetime import datetime
from typing import Annotated, Self, TypedDict
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from ...application.recall import (
    DEFAULT_SOURCE_TOP_K,
    MAX_TOP_K,
    RecallDegradedReason,
    RecallEvidence,
    RecallFilters,
    RecallRelation,
    RecallResult,
    SourceOptions,
)
from ...domain.enums import Role, Source
from ...domain.fact import Fact
from ...domain.message import Message
from ...domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from ...domain.time import local_datetime, optional_utc_datetime, utc_datetime
from ...domain.values import KNOWN_LABELS, Label
from .common import SessionKey


def _validate_label(value: str) -> str:
    return Label(value).value


LabelText = Annotated[
    str,
    AfterValidator(_validate_label),
    Field(json_schema_extra={"enum": sorted(KNOWN_LABELS)}),
]


class RecallFilterRequest(BaseModel):
    """筛选召回候选的标签和来源。"""

    model_config = ConfigDict(extra="forbid")

    labels: list[LabelText] = Field(default_factory=list)
    source: Source | None = None

    def to_core(self) -> RecallFilters:
        """转换为核心召回使用的领域条件。"""
        return RecallFilters(tuple(map(Label, self.labels)), self.source)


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


class TemporalResponse(BaseModel):
    value: datetime
    precision: TimePrecision

    @classmethod
    def from_time(cls, time: TemporalValue, zone: ZoneInfo | None = None) -> Self:
        local = local_datetime(time.value, timezone=zone) if zone else None
        # RFC 3339 不支持秒级历史偏移，越界或不可表示时保留 UTC 时刻。
        offset = local.utcoffset() if local else None
        if offset is not None and offset.total_seconds() % 60:
            local = None
        return cls(value=local or utc_datetime(time.value), precision=time.precision)


def temporal_response(
    time: TemporalValue | None, zone: ZoneInfo | None = None
) -> TemporalResponse | None:
    return TemporalResponse.from_time(time, zone) if time is not None else None


class ScheduleResponse(BaseModel):
    start: TemporalResponse | None
    end: TemporalResponse | None
    deadline: TemporalResponse | None


def schedule_response(
    schedule: Schedule | None, zone: ZoneInfo | None = None
) -> ScheduleResponse | None:
    if schedule is None:
        return None
    return ScheduleResponse(
        start=temporal_response(schedule.start, zone),
        end=temporal_response(schedule.end, zone),
        deadline=temporal_response(schedule.deadline, zone),
    )


class EvidenceResponse(BaseModel):
    """模型可使用的事实证据，不展开原文。"""

    fact_id: str
    text: str
    kind: FactKind
    schedule: ScheduleResponse | None
    valid_at: TemporalResponse | None
    invalid_at: TemporalResponse | None
    source_message_ids: list[str]
    relation: RelationResponse | None


class _EvidenceFields(TypedDict):
    fact_id: str
    text: str
    kind: FactKind
    schedule: ScheduleResponse | None
    valid_at: TemporalResponse | None
    invalid_at: TemporalResponse | None
    source_message_ids: list[str]
    relation: RelationResponse | None


def _evidence_fields(
    evidence: RecallEvidence, zone: ZoneInfo | None
) -> _EvidenceFields:
    return {
        "fact_id": evidence.fact_id.value,
        "text": evidence.text,
        "kind": evidence.kind,
        "schedule": schedule_response(evidence.schedule, zone),
        "valid_at": temporal_response(evidence.valid_at, zone),
        "invalid_at": temporal_response(evidence.invalid_at, zone),
        "source_message_ids": [item.value for item in evidence.source_message_ids],
        "relation": (
            RelationResponse.from_relation(evidence.relation)
            if evidence.relation is not None
            else None
        ),
    }


class MessageResponse(BaseModel):
    """独立读取的一条会话原文。"""

    message_id: str
    session_id: SessionKey
    role: Role
    content: str
    sent_at: datetime | None
    created_at: datetime

    @classmethod
    def from_message(cls, message: Message) -> Self:
        """以 UTC 表示原文的事件和收录时间。"""
        return cls(
            message_id=message.id.value,
            session_id=message.session_id.value,
            role=message.role,
            content=message.content,
            sent_at=optional_utc_datetime(message.sent_at),
            created_at=utc_datetime(message.created_at),
        )


class SourceMessageOptions(BaseModel):
    """显式开启后返回整条原文，可能包含事实之外的内容。"""

    include_source_messages: Annotated[bool, Field(strict=True)] = False
    source_top_k: Annotated[int, Field(strict=True, ge=1, le=MAX_TOP_K)] = (
        DEFAULT_SOURCE_TOP_K
    )

    @model_validator(mode="after")
    def validate_source_options(self) -> Self:
        if not self.include_source_messages and "source_top_k" in self.model_fields_set:
            raise ValueError("指定 source_top_k 时须开启 include_source_messages")
        return self

    def to_source_options(self) -> SourceOptions | None:
        """将接口开关和排名范围转换为应用层选项。"""
        return (
            SourceOptions(top_k=self.source_top_k)
            if self.include_source_messages
            else None
        )


class RecallResponse(BaseModel):
    """按相关性排序的证据及降级、重排与预算结果。"""

    evidence: list[EvidenceResponse]
    degraded_reasons: list[RecallDegradedReason]
    rerank_applied: bool
    truncated: bool
    source_messages: list[MessageResponse] | None
    source_messages_truncated: bool

    @classmethod
    def from_result(cls, result: RecallResult, *, timezone: str | None = None) -> Self:
        """按核心给出的顺序生成 HTTP 证据。"""
        zone = ZoneInfo(timezone) if timezone else None
        return cls(
            evidence=[
                EvidenceResponse(**_evidence_fields(item, zone))
                for item in result.evidence
            ],
            degraded_reasons=list(result.degraded_reasons),
            rerank_applied=result.rerank_applied,
            truncated=result.truncated,
            source_messages=(
                [MessageResponse.from_message(m) for m in result.source_messages]
                if result.source_messages is not None
                else None
            ),
            source_messages_truncated=result.source_messages_truncated,
        )


class FactResponse(EvidenceResponse):
    """在证据基础上提供事实的收录、首次获知截止和可见性信息。"""

    created_at: datetime
    expired_at: datetime | None
    sensitive: bool
    source: Source
    labels: list[str]

    @classmethod
    def from_fact(cls, fact: Fact, *, timezone: str | None = None) -> Self:
        """将存储事实转换为公开详情。"""
        return cls(
            **_evidence_fields(
                RecallEvidence.from_fact(fact), ZoneInfo(timezone) if timezone else None
            ),
            created_at=utc_datetime(fact.created_at),
            expired_at=optional_utc_datetime(fact.expired_at),
            sensitive=fact.sensitive,
            source=fact.source,
            labels=[label.value for label in fact.labels],
        )


class MessagePage(BaseModel):
    """按追加位置分页的会话原文。"""

    items: list[MessageResponse]
    next_cursor: str | None

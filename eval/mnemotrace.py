"""MnemoTrace 评测使用的 v1 HTTP 请求、写入回执和召回映射。"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Literal, Self
from zoneinfo import ZoneInfo

import httpx
from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    JsonValue,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from mnemotrace.application.temporal_text import format_evidence
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision

from .config import Config, MemorySettings
from .contracts import (
    EvaluationError,
    Evidence,
    Query,
    Retrieval,
    Session,
    SourceMessage,
    Turn,
    validate_scope,
)
from .http import Http, RequestFailed
from .mnemotrace_contract import (
    MAX_BATCH_MESSAGES,
    MAX_PAGE_SIZE,
    ResourceId,
    SessionId,
)

EVAL_TIMEZONE = ZoneInfo("UTC")


@dataclass(frozen=True, slots=True)
class PreparedSpace:
    """保存已写入的空间 ID、原文来源映射和写入回执。"""

    space_id: ResourceId
    source_ids: dict[ResourceId, tuple[str, str]]
    receipts: list[JsonValue]


class _Account(BaseModel):
    owner_id: str


class _Space(BaseModel):
    space_id: ResourceId
    name: str


class _CreatedSpace(_Space):
    timezone: str
    memory_decay: StrictBool


class _SpacePage(BaseModel):
    items: list[_Space]
    next_cursor: str | None


class _PollTimeout(EvaluationError):
    """本地等待已截止，远端任务可能仍在执行。"""


class _OperationError(BaseModel):
    code: str = Field(pattern=r"^[a-z0-9_]{1,80}$")


class _Operation(BaseModel):
    session_id: SessionId
    operation_id: ResourceId
    status: Literal["queued", "running", "succeeded", "failed"]
    message_ids: list[ResourceId] | None = None
    fact_change_count: int | None = Field(default=None, strict=True, ge=0)
    error: _OperationError | None = None


class _Temporal(BaseModel):
    value: AwareDatetime
    precision: TimePrecision

    @field_validator("value", mode="before")
    @classmethod
    def check_stamp(cls, value: object) -> str:
        if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value
        ):
            raise ValueError("业务时间必须使用 UTC 整秒")
        return value


def _to_temporal_value(stamp: _Temporal | None) -> TemporalValue | None:
    return TemporalValue(stamp.value.timestamp(), stamp.precision) if stamp else None


class _Schedule(BaseModel):
    start: _Temporal | None
    end: _Temporal | None
    deadline: _Temporal | None

    def as_schedule(self) -> Schedule:
        return Schedule(
            _to_temporal_value(self.start),
            _to_temporal_value(self.end),
            _to_temporal_value(self.deadline),
        )


class _Fact(BaseModel):
    text: str
    kind: FactKind
    valid_at: _Temporal | None
    invalid_at: _Temporal | None
    schedule: _Schedule | None
    source_message_ids: list[ResourceId]

    @model_validator(mode="after")
    def validate_temporal_fields(self) -> Self:
        if (
            self.valid_at
            and self.invalid_at
            and self.valid_at.value >= self.invalid_at.value
        ):
            raise ValueError("业务截止须晚于起点")
        if self.schedule:
            if self.kind != FactKind.PLAN:
                raise ValueError("仅计划可携带日程")
            self.schedule.as_schedule()
        return self


def _evidence_text(fact: _Fact) -> str:
    return format_evidence(
        fact.text,
        fact.kind,
        _to_temporal_value(fact.valid_at),
        _to_temporal_value(fact.invalid_at),
        fact.schedule.as_schedule() if fact.schedule else None,
        EVAL_TIMEZONE,
    )


class _SourceMessage(BaseModel):
    message_id: ResourceId
    session_id: SessionId
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    sent_at: AwareDatetime | None
    created_at: AwareDatetime


class _Recall(BaseModel):
    rerank_applied: StrictBool
    source_messages: list[_SourceMessage] | None
    source_messages_truncated: bool = Field(strict=True)
    evidence: list[_Fact]
    degraded_reasons: list[
        Literal["embedding_timeout", "reranker_timeout", "date_parser_unavailable"]
    ]


def _map_sources(
    recall: _Recall,
    settings: MemorySettings,
    source_ids: dict[str, tuple[str, str]],
) -> tuple[SourceMessage, ...]:
    """按排名核对响应，原文只能来自当前写入历史。"""
    if (recall.source_messages is not None) != settings.include_source_messages:
        raise EvaluationError("原文响应与召回开关不一致")
    ordered = dict.fromkeys(
        mid
        for fact in recall.evidence[: settings.source_top_k]
        for mid in fact.source_message_ids
    )
    positions = {mid: i for i, mid in enumerate(ordered)}
    previous = -1
    sources = []
    for message in recall.source_messages or ():
        mid = message.message_id
        if mid not in source_ids or positions.get(mid, -1) <= previous:
            raise EvaluationError("原文来源或顺序无效")
        previous = positions[mid]
        sid, tid = source_ids[mid]
        sources.append(
            SourceMessage(
                message_id=mid,
                session_id=sid,
                turn_id=tid,
                role=message.role,
                content=message.content,
                sent_at=message.sent_at.isoformat() if message.sent_at else None,
                created_at=message.created_at.isoformat(),
            )
        )
    if recall.source_messages_truncated != (
        settings.include_source_messages and len(sources) < len(ordered)
    ):
        raise EvaluationError("原文截断标记与来源不一致")
    return tuple(sources)


def _validated_recall(raw: JsonValue, settings: MemorySettings) -> _Recall:
    """运行与离线复核共用同一套召回验收规则。"""
    recall = _response(_Recall, raw)
    if recall.degraded_reasons:
        raise EvaluationError("MnemoTrace 召回发生降级", raw=raw)
    # 重排先于 Top-K 裁剪，单条证据既可能已重排，也可能只有一个候选。
    if recall.rerank_applied and (not settings.rerank or not recall.evidence):
        raise EvaluationError("关闭重排或空召回时不应报告已重排", raw=raw)
    if settings.rerank and not recall.rerank_applied and len(recall.evidence) > 1:
        raise EvaluationError("启用重排且返回多条证据时未执行重排", raw=raw)
    return recall


def verify_retrieval(retrieved: Retrieval, settings: MemorySettings) -> bool:
    """复核冻结的召回与来源映射，返回服务报告的实际重排状态。"""
    recall = _validated_recall(retrieved.raw, settings)
    ids = {m.message_id: (m.session_id, m.turn_id) for m in retrieved.source_messages}
    if (
        _map_sources(recall, settings, ids) != retrieved.source_messages
        or recall.source_messages_truncated != retrieved.source_messages_truncated
        or len(recall.evidence) != len(retrieved.evidence)
    ):
        raise EvaluationError("原文与服务响应不一致")
    for fact, item in zip(recall.evidence, retrieved.evidence, strict=True):
        for mid in fact.source_message_ids:
            if mid in ids:
                session, turn = ids[mid]
                if session not in item.session_ids or turn not in item.turn_ids:
                    raise EvaluationError("原文与候选来源不一致")
    return recall.rerank_applied


def _response[M: BaseModel](model: type[M], raw: JsonValue) -> M:
    try:
        return model.model_validate(raw)
    except ValidationError:
        raise EvaluationError("后端响应不符合预期契约") from None


def _message(turn: Turn) -> dict[str, JsonValue]:
    text = f"{turn.speaker}: {turn.text}" if turn.speaker else turn.text
    if turn.role == "system":
        # 评测中的系统文本属于历史资料，不能替换目标系统的指令。
        text = f"[system] {text}"
    body: dict[str, JsonValue] = {
        "role": "assistant" if turn.role == "system" else turn.role,
        "content": text,
    }
    if turn.sent_at:
        body["sent_at"] = turn.sent_at
    return body


def _session_id(index: int) -> str:
    return f"session-{index + 1}"


def _batches(
    turns: tuple[Turn, ...], max_body_bytes: int, session_id: str
) -> list[tuple[tuple[Turn, ...], list[JsonValue]]]:
    batches = []
    start = 0
    messages: list[JsonValue] = []
    overhead = len(
        json.dumps(
            {"session_id": session_id, "messages": []}, separators=(",", ":")
        ).encode()
    )
    size = overhead
    for index, turn in enumerate(turns):
        message = _message(turn)
        length = len(
            json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
        )
        if length + overhead > max_body_bytes:
            raise EvaluationError("单条原文超出后端请求大小")
        if messages and (
            len(messages) == MAX_BATCH_MESSAGES or size + 1 + length > max_body_bytes
        ):
            batches.append((turns[start:index], messages))
            start, size, messages = index, overhead, []
        size += length + int(bool(messages))
        messages.append(message)
    if messages:
        batches.append((turns[start:], messages))
    return batches


def validate_history(history: tuple[Session, ...], config: Config) -> None:
    """在发送网络请求前检查原文能否满足写入协议。"""
    if "mnemotrace" not in config.backends:
        return
    for index, session in enumerate(history):
        _batches(session.turns, config.max_body_bytes, _session_id(index))


class MnemoTrace:
    """通过 v1 HTTP 契约写入独立空间并映射事实来源。"""

    def __init__(self, http: Http, config: Config, owner_id: str) -> None:
        self._http = http
        assert config.mnemotrace is not None
        self._settings = config.mnemotrace
        self._max_body_bytes = config.max_body_bytes
        self._write_timeout = config.write_timeout_seconds
        self.owner_id = owner_id

    @classmethod
    def connect(
        cls,
        client: httpx.Client,
        config: Config,
        *,
        expected_owner_id: str | None = None,
    ) -> Self:
        """认证账号并绑定用于本次空间操作的 HTTP 客户端。"""
        if config.mnemotrace is None:
            raise ValueError("缺少 mnemotrace 实例配置")
        http = Http(client, "mnemotrace", config.mnemotrace)
        try:
            account = _response(_Account, http.request("GET", "/v1/me"))
        except RequestFailed as exc:
            if exc.status == 404:
                raise EvaluationError(
                    "MnemoTrace 不支持账号查询，请升级评测服务"
                ) from None
            raise
        if not account.owner_id.strip() or "\x00" in account.owner_id:
            raise EvaluationError("MnemoTrace 账号响应无效")
        if expected_owner_id is not None and account.owner_id != expected_owner_id:
            raise EvaluationError("当前 MnemoTrace 账号与原评测账号不一致")
        return cls(http, config, account.owner_id)

    def _remember(self, path: str, body: dict[str, JsonValue], key: str) -> JsonValue:
        for attempt in range(3):
            try:
                return self._http.request(
                    "POST", path, body=body, key=key, expected=(202,)
                )
            except RequestFailed as exc:
                if not exc.retryable or attempt == 2:
                    raise
                sleep(2**attempt)
        raise AssertionError("重试循环应已返回或抛错")

    def _await_operation(
        self, op: _Operation, raw: JsonValue, base: str
    ) -> tuple[_Operation, JsonValue]:
        session_id = op.session_id
        deadline = monotonic() + self._write_timeout
        path = f"{base}/operations/{op.operation_id}"

        def remaining_seconds() -> float:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _PollTimeout("写入任务等待超时", raw=raw)
            return remaining

        while op.status not in {"succeeded", "failed"}:
            sleep(min(1.0, remaining_seconds()))
            timeout_limit = remaining_seconds()
            try:
                response = self._http.request(
                    "GET", path, timeout_limit_seconds=timeout_limit
                )
            except EvaluationError as exc:
                remaining_seconds()
                if isinstance(exc, RequestFailed) and exc.retryable:
                    continue
                raise
            remaining_seconds()
            previous_id = op.operation_id
            op = _response(_Operation, response)
            if op.operation_id != previous_id or op.session_id != session_id:
                raise EvaluationError("写入任务响应 ID 不一致")
            raw = response
        return op, raw

    def ingest(
        self,
        scope: str,
        history: tuple[Session, ...],
        *,
        on_created: Callable[[ResourceId], None],
        on_write: Callable[[str, JsonValue], None],
        stop_requested: Callable[[], bool],
    ) -> PreparedSpace | None:
        """按历史顺序写入，收到停止信号时在会话或批次边界返回 None。"""
        scope = validate_scope(scope)
        space = _response(
            _CreatedSpace,
            self._http.request(
                "POST",
                "/v1/spaces",
                body={"name": scope, "timezone": EVAL_TIMEZONE.key},
                expected=(201,),
            ),
        )
        if space.name != scope:
            raise EvaluationError("创建的空间名称与评测范围不一致")
        on_created(space.space_id)
        if space.timezone != EVAL_TIMEZONE.key or space.memory_decay:
            raise EvaluationError("评测空间必须使用 UTC 并关闭记忆衰减")
        source_ids: dict[ResourceId, tuple[str, str]] = {}
        receipts: list[JsonValue] = []
        base = f"/v1/spaces/{space.space_id}"
        for index, session in enumerate(history):
            session_id = _session_id(index)
            batches = _batches(session.turns, self._max_body_bytes, session_id)
            endpoint = f"{base}/remember"
            for batch, (turns, messages) in enumerate(batches):
                if stop_requested():
                    return None
                key = f"{scope}-{index}-{batch}"
                raw = self._remember(
                    endpoint, {"session_id": session_id, "messages": messages}, key
                )
                op = _response(_Operation, raw)
                if op.session_id != session_id:
                    raise EvaluationError("写入会话 ID 不一致")
                on_write(
                    "write_accepted",
                    {
                        "operation_id": op.operation_id,
                        "session_id": session_id,
                        "batch": batch,
                        "message_count": len(messages),
                    },
                )
                try:
                    op, receipt = self._await_operation(op, raw, base)
                except EvaluationError as exc:
                    on_write(
                        "write_unresolved",
                        {
                            "operation_id": op.operation_id,
                            "reason": "timeout"
                            if isinstance(exc, _PollTimeout)
                            else "poll_error",
                        },
                    )
                    raise
                if op.status == "failed":
                    on_write(
                        "write_failed",
                        {
                            "operation_id": op.operation_id,
                            "reason": op.error.code if op.error else "unknown",
                        },
                    )
                    raise EvaluationError("写入任务失败", raw=receipt)
                ids = op.message_ids or []
                if (
                    len(ids) != len(turns)
                    or len(set(ids)) != len(ids)
                    or any(mid in source_ids for mid in ids)
                ):
                    on_write(
                        "write_unresolved",
                        {
                            "operation_id": op.operation_id,
                            "reason": "invalid_receipt",
                        },
                    )
                    raise EvaluationError("写入结果不能与原文一一对应")
                on_write(
                    "write_succeeded",
                    {
                        "operation_id": op.operation_id,
                        "message_count": len(ids),
                        "fact_change_count": op.fact_change_count,
                    },
                )
                for message_id, turn in zip(ids, turns, strict=True):
                    source_ids[message_id] = (session.id, turn.id)
                receipts.append(receipt)
        return PreparedSpace(space.space_id, source_ids, receipts)

    def retrieve(self, prepared: PreparedSpace, query: Query, top_k: int) -> Retrieval:
        """召回事实并映射到数据集既有来源标识。"""
        settings = self._settings
        body: dict[str, JsonValue] = {
            "query": query.text,
            "top_k": top_k,
            "track_usage": False,
            "rerank": settings.rerank,
        }
        if query.event_time is not None:
            body["reference_time"] = query.event_time
        if settings.include_source_messages:
            body.update(
                include_source_messages=True,
                source_top_k=settings.source_top_k,
            )
        raw = self._http.request(
            "POST",
            f"/v1/spaces/{prepared.space_id}/recall",
            body=body,
        )
        recall = _validated_recall(raw, settings)
        evidence = []
        sources_mappable = True
        for fact in recall.evidence:
            known = [
                prepared.source_ids[mid]
                for mid in fact.source_message_ids
                if mid in prepared.source_ids
            ]
            if not known or len(known) != len(fact.source_message_ids):
                sources_mappable = False
            evidence.append(
                Evidence(
                    text=_evidence_text(fact),
                    session_ids=tuple(dict.fromkeys(sid for sid, _ in known)),
                    turn_ids=tuple(dict.fromkeys(tid for _, tid in known)),
                )
            )
        return Retrieval(
            source_messages=_map_sources(recall, settings, prepared.source_ids),
            source_messages_truncated=recall.source_messages_truncated,
            evidence=tuple(evidence),
            is_ranked=True,
            sources_mappable=sources_mappable,
            raw=raw,
        )

    def find_spaces(self, scopes: Iterable[str]) -> dict[str, list[ResourceId]]:
        """一次分页查找与派生名称精确匹配的空间。"""
        ids: dict[str, list[ResourceId]] = {
            validate_scope(scope): [] for scope in scopes
        }
        cursor = None
        visited = set()
        while True:
            params = {"limit": str(MAX_PAGE_SIZE)}
            if cursor is not None:
                params["cursor"] = cursor
            page = _response(
                _SpacePage, self._http.request("GET", "/v1/spaces", params=params)
            )
            for space in page.items:
                if space.name in ids:
                    ids[space.name].append(space.space_id)
            cursor = page.next_cursor
            if cursor is None:
                return ids
            if cursor in visited:
                raise EvaluationError("空间列表游标出现循环")
            visited.add(cursor)

    def delete_space(self, space_id: ResourceId) -> None:
        """按已登记的 ID 删除空间，空间已不存在时视为成功。"""
        try:
            self._http.request("DELETE", f"/v1/spaces/{space_id}", expected=(204,))
        except RequestFailed as exc:
            if exc.status != 404:
                raise

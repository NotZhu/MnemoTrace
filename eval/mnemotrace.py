"""MnemoTrace 评测使用的 v1 HTTP 请求、写入回执和召回映射。"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Literal, Self

import httpx
from pydantic import BaseModel, Field, JsonValue, ValidationError

from .config import Config
from .contracts import (
    EvaluationError,
    Evidence,
    ResourceId,
    Retrieval,
    Session,
    Turn,
    validate_scope,
)
from .http import Http, RequestFailed

_RESOURCE_ID = re.compile(r"[a-f0-9]{32}")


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


class _SpacePage(BaseModel):
    items: list[_Space]
    next_cursor: str | None


class _Session(BaseModel):
    session_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class _Operation(BaseModel):
    operation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: Literal["queued", "running", "succeeded", "failed"]
    message_ids: list[str] | None = None


class _Fact(BaseModel):
    text: str
    source_message_ids: list[str]


class _Recall(BaseModel):
    evidence: list[_Fact]
    degraded_reason: str | None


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
    if turn.event_time:
        body["event_time"] = turn.event_time
    return body


def _batches(
    turns: tuple[Turn, ...], max_body_bytes: int
) -> list[tuple[tuple[Turn, ...], list[JsonValue]]]:
    batches = []
    start = 0
    messages: list[JsonValue] = []
    size = len(b'{"messages":[]}')
    for index, turn in enumerate(turns):
        message = _message(turn)
        length = len(
            json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
        )
        if length + len(b'{"messages":[]}') > max_body_bytes:
            raise EvaluationError("单条原文超出后端请求大小")
        if messages and (len(messages) == 64 or size + 1 + length > max_body_bytes):
            batches.append((turns[start:index], messages))
            start, size, messages = index, len(b'{"messages":[]}'), []
        size += length + int(bool(messages))
        messages.append(message)
    if messages:
        batches.append((turns[start:], messages))
    return batches


def validate_history(history: tuple[Session, ...], config: Config) -> None:
    """在发送网络请求前检查原文能否满足写入协议。"""
    if "mnemotrace" not in config.backends:
        return
    for session in history:
        _batches(session.turns, config.max_body_bytes)


class MnemoTrace:
    """通过 v1 HTTP 契约写入独立空间并映射事实来源。"""

    def __init__(self, http: Http, config: Config, owner_id: str) -> None:
        self._http = http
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
        self, raw: JsonValue, base: str
    ) -> tuple[_Operation, JsonValue]:
        op = _response(_Operation, raw)
        deadline = monotonic() + self._write_timeout
        path = f"{base}/operations/{op.operation_id}"

        def remaining_seconds() -> float:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise EvaluationError("写入任务等待超时", raw=raw)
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
            if op.operation_id != previous_id:
                raise EvaluationError("写入任务响应 ID 不一致")
            raw = response
        if op.status != "succeeded":
            raise EvaluationError("写入任务失败", raw=raw)
        return op, raw

    def ingest(
        self,
        scope: str,
        history: tuple[Session, ...],
        *,
        on_created: Callable[[ResourceId], None],
        stop_requested: Callable[[], bool],
    ) -> PreparedSpace | None:
        """按历史顺序写入，收到停止信号时在会话或批次边界返回 None。"""
        scope = validate_scope(scope)
        space = _response(
            _Space,
            self._http.request(
                "POST",
                "/v1/spaces",
                body={"name": scope},
                expected=(201,),
            ),
        )
        if space.name != scope:
            raise EvaluationError("创建的空间名称与评测范围不一致")
        on_created(space.space_id)
        source_ids: dict[ResourceId, tuple[str, str]] = {}
        receipts: list[JsonValue] = []
        base = f"/v1/spaces/{space.space_id}"
        for index, session in enumerate(history):
            batches = _batches(session.turns, self._max_body_bytes)
            if not batches:
                continue
            if stop_requested():
                return None
            remote = _response(
                _Session,
                self._http.request(
                    "POST",
                    f"{base}/sessions",
                    expected=(201,),
                ),
            )
            endpoint = f"{base}/sessions/{remote.session_id}/remember"
            for batch, (turns, messages) in enumerate(batches):
                if stop_requested():
                    return None
                key = f"{scope}-{index}-{batch}"
                op, receipt = self._await_operation(
                    self._remember(endpoint, {"messages": messages}, key),
                    base,
                )
                ids = op.message_ids or []
                if (
                    len(ids) != len(turns)
                    or len(set(ids)) != len(ids)
                    or any(
                        not _RESOURCE_ID.fullmatch(mid) or mid in source_ids
                        for mid in ids
                    )
                ):
                    raise EvaluationError("写入结果不能与原文一一对应")
                for message_id, turn in zip(ids, turns, strict=True):
                    source_ids[message_id] = (session.id, turn.id)
                receipts.append(receipt)
        return PreparedSpace(space.space_id, source_ids, receipts)

    def restore(
        self,
        space_id: ResourceId,
        source_ids: dict[ResourceId, tuple[str, str]],
        receipts: list[JsonValue],
    ) -> PreparedSpace | None:
        """核对空间及原写入回执，空间或回执消失时返回 None。"""
        base = f"/v1/spaces/{space_id}"
        try:
            space = _response(_Space, self._http.request("GET", base))
            if space.space_id != space_id:
                raise EvaluationError("保留空间与本次运行登记不一致")
            if source_ids and not receipts:
                raise EvaluationError("保留空间缺少原写入回执")
            for receipt in receipts:
                expected = _response(_Operation, receipt)
                if expected.status != "succeeded" or not expected.message_ids:
                    raise EvaluationError("原写入回执缺少成功记录或消息标识")
                current = _response(
                    _Operation,
                    self._http.request(
                        "GET", f"{base}/operations/{expected.operation_id}"
                    ),
                )
                if current != expected:
                    raise EvaluationError("保留空间的写入回执已变化")
        except RequestFailed as exc:
            if exc.status == 404:
                return None
            raise
        return PreparedSpace(space_id, source_ids, receipts)

    def retrieve(self, prepared: PreparedSpace, query: str, top_k: int) -> Retrieval:
        """召回事实并映射到数据集既有来源标识。"""
        raw = self._http.request(
            "POST",
            f"/v1/spaces/{prepared.space_id}/recall",
            body={"query": query, "top_k": top_k, "track_usage": False},
        )
        recall = _response(_Recall, raw)
        if recall.degraded_reason is not None:
            raise EvaluationError("MnemoTrace 召回发生降级", raw=raw)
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
                    text=fact.text,
                    session_ids=tuple(dict.fromkeys(sid for sid, _ in known)),
                    turn_ids=tuple(dict.fromkeys(tid for _, tid in known)),
                )
            )
        return Retrieval(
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
            params = {"limit": "100"}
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

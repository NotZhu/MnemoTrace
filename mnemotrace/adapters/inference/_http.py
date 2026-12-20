"""共享推理客户端的并发、请求预算与错误处理。"""

import asyncio
import json
import logging
import re
import socket
import ssl
import zlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from random import uniform
from typing import Literal, cast
from uuid import uuid4

import httpx

from ...diagnostics import correlation_id
from ...ports.inference import InferenceError

type _FailureKind = Literal[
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

_LOG = logging.getLogger(__name__)
_GZIP_WINDOW_BITS = 16 + zlib.MAX_WBITS
_SSE_NEWLINE = re.compile(rb"\r\n?|\n")
_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
_QUOTA_CODES = {
    "insufficient_quota",
    "billing_hard_limit_reached",
    "insufficient_balance",
    "Arrearage",
    "AllocationQuota.FreeTierOnly",
}
_INPUT_LIMIT_CODES = {"context_length_exceeded", "input_length_exceeded"}


class InferenceRequestError(InferenceError):
    """报告可安全输出的请求或上游响应故障。

    Args:
        kind: 诊断用的错误类别。
        status_code: 有 HTTP 响应时的状态码。
        attempt_id: 本地生成的传输尝试标识。

    Attributes:
        kind: 诊断用的错误类别。
        status_code: 有 HTTP 响应时的状态码。
        attempt_id: 本地生成的传输尝试标识。
    """

    def __init__(
        self,
        kind: _FailureKind,
        *,
        status_code: int | None = None,
        attempt_id: str | None = None,
    ) -> None:
        self._failure_kind: _FailureKind = kind
        super().__init__(
            f"推理请求失败 ({kind}, status={status_code}, attempt_id={attempt_id})",
            kind=kind,
            status_code=status_code,
            attempt_id=attempt_id,
        )

    @property
    def kind(self) -> _FailureKind:
        return self._failure_kind


class _RetryableFailure(Exception):
    def __init__(
        self,
        error: InferenceRequestError | TimeoutError,
        retry_after: float | None = None,
    ) -> None:
        self.error = error
        self.retry_after = retry_after


@dataclass
class RequestBudget:
    """在一次补全或单个嵌入子批内计数，共用操作的绝对时限。"""

    deadline: float
    max_attempts: int = 2
    attempts: int = 0
    transport_retries: int = 0

    def allows_request(self, delay: float = 0) -> bool:
        """判断是否还能在剩余时限内再次请求。

        Args:
            delay: 再次请求前的等待秒数。

        Returns:
            仍有请求次数和时间时为 True。
        """
        return (
            self.attempts < self.max_attempts
            and asyncio.get_running_loop().time() + delay < self.deadline
        )


@dataclass(frozen=True)
class ResponsePolicy:
    """由适配器指定成功响应的校验方式和每次传输的用量字段。"""

    input_field: str = "prompt_tokens"
    output_field: str | None = "completion_tokens"
    unique_keys: bool = False
    validate_success: Callable[[dict[str, object]], None] | None = None

    def tokens(self, body: dict[str, object]) -> tuple[int | None, int | None]:
        usage = body.get("usage")
        return (
            _usage_count(usage, self.input_field),
            _usage_count(usage, self.output_field) if self.output_field else None,
        )


_DEFAULT_POLICY = ResponsePolicy()


class InferenceHTTP:
    """为一个端点和凭据组合共享异步 HTTP 请求。

    Args:
        client: 装配层管理的客户端。
        connect_timeout: 连接、写入及连接池等待的超时秒数。
        max_in_flight: 同时发出的请求上限。
        max_response_bytes: 单响应的传输和解压正文上限，单位为字节。
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        connect_timeout: float,
        max_in_flight: int,
        max_response_bytes: int,
    ) -> None:
        self._client = client
        self._connect_timeout = connect_timeout
        self._slots = asyncio.Semaphore(max_in_flight)
        self._max_response_bytes = max_response_bytes
        self._send_attempt_id = (
            client.base_url.scheme == "https"
            and client.base_url.host == "api.openai.com"
            and client.base_url.port in (None, 443)
        )

    async def post(
        self,
        path: str,
        payload: dict[str, object],
        *,
        budget: RequestBudget,
        mode: str,
        policy: ResponsePolicy = _DEFAULT_POLICY,
    ) -> dict[str, object]:
        """在给定预算内发送推理请求。

        Args:
            path: 相对于已配置 API 前缀的路由。
            payload: 已装配的请求对象。
            budget: 当前补全或子批的尝试次数和时限。
            mode: 用于诊断的调用模式。
            policy: 每次传输都应用的响应协议。

        Returns:
            上游返回的 JSON 对象。

        Raises:
            InferenceRequestError: 请求被拒绝、上游故障或响应不是合法对象。
            TimeoutError: 请求已超时。
        """
        is_retry = False
        while True:
            try:
                return await self._post_once(
                    path, payload, budget, mode, policy, is_retry=is_retry
                )
            except _RetryableFailure as failure:
                delay = (
                    failure.retry_after
                    if failure.retry_after is not None
                    else uniform(0, 0.5)
                )
                if budget.transport_retries or not budget.allows_request(delay):
                    raise failure.error from None
            await asyncio.sleep(delay)
            is_retry = True

    async def _post_once(
        self,
        path: str,
        payload: dict[str, object],
        budget: RequestBudget,
        mode: str,
        policy: ResponsePolicy,
        *,
        is_retry: bool,
    ) -> dict[str, object]:
        loop = asyncio.get_running_loop()
        async with self._slots:
            started = loop.time()
            remaining = budget.deadline - started
            if remaining <= 0:
                raise TimeoutError("推理总时限已用完")
            budget.attempts += 1
            budget.transport_retries += int(is_retry)
            attempt_id = uuid4().hex
            headers = {"Accept-Encoding": "gzip, identity"}
            if self._send_attempt_id:
                headers["X-Client-Request-Id"] = attempt_id
            phase_timeout = min(self._connect_timeout, remaining)
            status: int | None = None
            inputs: int | None = None
            outputs: int | None = None
            outcome = "ok"
            try:
                async with self._client.stream(
                    "POST",
                    path,
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(
                        remaining,
                        connect=phase_timeout,
                        write=phase_timeout,
                        pool=phase_timeout,
                    ),
                ) as response:
                    status = response.status_code
                    raw_body = await _read_response_body(
                        response, self._max_response_bytes
                    )
                body = _response_object(raw_body, unique_keys=policy.unique_keys)
                if body is not None:
                    if response.is_success and policy.validate_success is not None:
                        policy.validate_success(body)
                    # 失败响应也可能产生用量，每次重试分别计量。
                    inputs, outputs = policy.tokens(body)
                    if response.is_success:
                        return body

                outcome, http_failure = _classify_http_failure(
                    status,
                    body,
                    retry_after_header=response.headers.get("retry-after"),
                    attempt_id=attempt_id,
                )
                raise http_failure
            except InferenceRequestError as exc:
                outcome = exc.kind
                if exc.attempt_id is not None:
                    raise
                raise InferenceRequestError(
                    exc.kind, status_code=exc.status_code, attempt_id=attempt_id
                ) from None
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except httpx.RequestError as exc:
                outcome, transport_failure = _classify_transport_failure(
                    exc, status, attempt_id
                )
                raise transport_failure from None

            finally:
                _LOG.info(
                    "推理请求 model=%s mode=%s attempt=%d elapsed_ms=%.0f status=%s "
                    "outcome=%s correlation_id=%s attempt_id=%s "
                    "prompt_tokens=%s completion_tokens=%s",
                    payload["model"],
                    mode,
                    budget.attempts,
                    (loop.time() - started) * 1000,
                    status,
                    outcome,
                    correlation_id.get(),
                    attempt_id,
                    inputs,
                    outputs,
                )

    async def post_sse(
        self, path: str, payload: dict[str, object], *, budget: RequestBudget, mode: str
    ) -> AsyncGenerator[str, None]:
        """在给定预算内发起流式推理请求并按事件产出 SSE data 载荷。

        Args:
            path: 相对于已配置 API 前缀的路由。
            payload: 已装配的流式请求对象。
            budget: 当前补全的尝试次数和总时限。
            mode: 用于诊断的调用模式。

        Yields:
            每个完整 SSE 事件合并后的 data 文本。

        Raises:
            InferenceRequestError: 请求被拒绝、上游故障、协议异常或响应超限。
            TimeoutError: 请求或流式读取已超时。
        """
        loop = asyncio.get_running_loop()
        async with self._slots:
            started = loop.time()
            remaining = budget.deadline - started
            if remaining <= 0:
                raise TimeoutError("推理总时限已用完")
            budget.attempts += 1
            attempt_id = uuid4().hex
            headers = {
                "Accept": "text/event-stream",
                "Accept-Encoding": "gzip, identity",
            }
            if self._send_attempt_id:
                headers["X-Client-Request-Id"] = attempt_id
            phase_timeout = min(self._connect_timeout, remaining)
            status: int | None = None
            outcome = "ok"
            try:
                async with self._client.stream(
                    "POST",
                    path,
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(
                        remaining,
                        connect=phase_timeout,
                        write=phase_timeout,
                        pool=phase_timeout,
                    ),
                ) as response:
                    status = response.status_code
                    if not response.is_success:
                        raw_body = await _read_response_body(
                            response, self._max_response_bytes
                        )
                        body = _response_object(raw_body)
                        outcome, http_failure = _classify_http_failure(
                            status,
                            body,
                            retry_after_header=response.headers.get("retry-after"),
                            attempt_id=attempt_id,
                        )
                        raise (
                            http_failure.error
                            if isinstance(http_failure, _RetryableFailure)
                            else http_failure
                        )
                    async with (
                        aclosing(
                            _iter_response_body(response, self._max_response_bytes)
                        ) as chunks,
                        aclosing(_iter_sse_data(chunks)) as events,
                    ):
                        async for data in events:
                            yield data
            except UnicodeDecodeError:
                outcome = "protocol"
                raise InferenceRequestError(
                    "protocol", status_code=status, attempt_id=attempt_id
                ) from None
            except InferenceRequestError as exc:
                outcome = exc.kind
                if exc.attempt_id is not None:
                    raise
                raise InferenceRequestError(
                    exc.kind, status_code=exc.status_code, attempt_id=attempt_id
                ) from None
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except httpx.RequestError as exc:
                outcome, transport_failure = _classify_transport_failure(
                    exc, status, attempt_id
                )
                raise (
                    transport_failure.error
                    if isinstance(transport_failure, _RetryableFailure)
                    else transport_failure
                ) from None
            finally:
                _LOG.info(
                    "推理流式请求 model=%s mode=%s attempt=%d elapsed_ms=%.0f status=%s "
                    "outcome=%s correlation_id=%s attempt_id=%s",
                    payload["model"],
                    mode,
                    budget.attempts,
                    (loop.time() - started) * 1000,
                    status,
                    outcome,
                    correlation_id.get(),
                    attempt_id,
                )


def require_response_object(value: object) -> dict[str, object]:
    """读取上游响应中必须为 JSON 对象的节点。

    Args:
        value: JSON 解码所得的节点。

    Returns:
        以字符串为键的对象。

    Raises:
        InferenceRequestError: 上游在该节点返回了其他类型。
    """
    if not isinstance(value, dict):
        raise InferenceRequestError("protocol")
    return cast(dict[str, object], value)


async def _read_response_body(
    response: httpx.Response, limit: int
) -> bytes | bytearray:
    body = bytearray()
    async for chunk in _iter_response_body(response, limit):
        body.extend(chunk)
    return body


async def _iter_response_body(
    response: httpx.Response, limit: int
) -> AsyncGenerator[bytes, None]:
    if response.is_stream_consumed:
        # 自定义传输可返回已缓冲内容，此时 HTTPX 已对正文解码。
        if len(response.content) > limit:
            raise _response_error("response_limit", response)
        yield response.content
        return

    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise _response_error("protocol", response)
    decoder = zlib.decompressobj(_GZIP_WINDOW_BITS) if encoding == "gzip" else None
    received = 0
    decoded = 0
    try:
        async for chunk in response.aiter_raw():
            received += len(chunk)
            if received > limit:
                raise _response_error("response_limit", response)
            if decoder is None:
                yield chunk
                continue
            while chunk:
                if decoder.eof:
                    decoder = zlib.decompressobj(_GZIP_WINDOW_BITS)
                # 限制单次解压分配，多读一字节区分恰好达到上限和超限。
                data = decoder.decompress(chunk, limit - decoded + 1)
                decoded += len(data)
                if decoded > limit:
                    raise _response_error("response_limit", response)
                chunk = decoder.unused_data
                if data:
                    yield data
    except zlib.error:
        raise _response_error("protocol", response) from None
    if decoder is not None and not decoder.eof:
        raise _response_error("protocol", response)


async def _iter_sse_data(chunks: AsyncIterator[bytes]) -> AsyncGenerator[str, None]:
    pending_line = bytearray()
    data_lines: list[str] = []
    first_line = True
    skip_lf = False
    async for chunk in chunks:
        if not chunk:
            continue
        start = int(skip_lf and chunk.startswith(b"\n"))
        skip_lf = chunk.endswith(b"\r")
        # ASCII 换行字节不会出现在 UTF-8 多字节字符内，可在解码前分行。
        for newline in _SSE_NEWLINE.finditer(chunk, start):
            pending_line.extend(chunk[start : newline.start()])
            line = pending_line.decode("utf-8-sig" if first_line else "utf-8")
            pending_line.clear()
            first_line = False
            start = newline.end()
            if not line:
                if data_lines:
                    yield "\n".join(data_lines)
                    data_lines.clear()
            else:
                field, _, value = line.partition(":")
                if field == "data":
                    data_lines.append(value.removeprefix(" "))
        pending_line.extend(chunk[start:])


def _response_error(
    kind: _FailureKind, response: httpx.Response
) -> InferenceRequestError:
    return InferenceRequestError(kind, status_code=response.status_code)


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(items) != len(result):
        raise ValueError("重复的 JSON 键")
    return result


def _response_object(
    body: bytes | bytearray, *, unique_keys: bool = False
) -> dict[str, object] | None:
    try:
        value: object = json.loads(
            body, object_pairs_hook=_unique_object if unique_keys else None
        )
    except (ValueError, RecursionError):
        return None
    return cast(dict[str, object], value) if isinstance(value, dict) else None


def _usage_count(usage: object, key: str) -> int | None:
    count: object = usage.get(key) if isinstance(usage, dict) else None
    return count if type(count) is int and count >= 0 else None


def _classify_http_failure(
    status: int,
    body: dict[str, object] | None,
    *,
    retry_after_header: str | None,
    attempt_id: str,
) -> tuple[_FailureKind, InferenceRequestError | _RetryableFailure]:
    kind = _failure_kind(status, body)
    error = InferenceRequestError(kind, status_code=status, attempt_id=attempt_id)
    if kind in ("rate_limit", "upstream") and status in _RETRY_STATUSES:
        return kind, _RetryableFailure(error, _retry_after(retry_after_header))
    return kind, error


def _failure_kind(status_code: int, body: dict[str, object] | None) -> _FailureKind:
    detail: object = (body or {}).get("error", body)
    codes = (
        {value for key in ("code", "type") if isinstance(value := detail.get(key), str)}
        if isinstance(detail, dict)
        else set()
    )
    if status_code == 402 or codes & _QUOTA_CODES:
        return "quota"
    if status_code in (401, 403):
        return "auth"
    if status_code == 429:
        return "rate_limit"
    if status_code == 413 or codes & _INPUT_LIMIT_CODES:
        return "input_limit"
    if status_code == 408 or status_code >= 500:
        return "upstream"
    if status_code >= 400:
        return "request"
    return "protocol"


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        return None
    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


def _classify_transport_failure(
    exc: httpx.RequestError, status: int | None, attempt_id: str
) -> tuple[
    _FailureKind | Literal["timeout"],
    InferenceRequestError | TimeoutError | _RetryableFailure,
]:
    if isinstance(exc, httpx.TimeoutException):
        timeout = TimeoutError(f"推理请求超时 attempt_id={attempt_id}")
        if isinstance(exc, httpx.ConnectTimeout):
            return "timeout", _RetryableFailure(timeout)
        return "timeout", timeout
    kind: _FailureKind = (
        "protocol"
        if isinstance(exc, (httpx.ProtocolError, httpx.DecodingError))
        else "connection"
    )
    error = InferenceRequestError(kind, status_code=status, attempt_id=attempt_id)
    if isinstance(exc, httpx.ConnectError) and _temporary_connection(exc):
        return kind, _RetryableFailure(error)
    return kind, error


def _temporary_connection(error: httpx.ConnectError) -> bool:
    cause: BaseException | None = error.__cause__
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return False
        if isinstance(cause, socket.gaierror) and cause.errno != socket.EAI_AGAIN:
            return False
        cause = cause.__cause__
    return True

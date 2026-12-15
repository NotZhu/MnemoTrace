"""将文本和结构化补全映射到兼容的 Chat Completions 路由。"""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal, cast, overload

from ...diagnostics import correlation_id
from ...ports.inference import (
    Completion,
    CompletionRefused,
    CompletionTruncated,
    InferenceInputTooLarge,
    InvalidStructuredOutput,
)
from ._http import (
    InferenceHTTP,
    InferenceRequestError,
    RequestBudget,
    require_response_object,
)
from ._structured import decode_output, prepare_validator

type _JSONMode = Literal["json_schema", "json_object", "prompt"]
type _TokenLimitField = Literal["max_completion_tokens", "max_tokens"]
type _ThinkingStyle = Literal["deepseek", "dashscope"]
type _ReasoningEffort = Literal["low", "medium", "high", "xhigh", "max"]
CONTEXT_OVERHEAD_TOKENS = 256
CORRECTION_TOKENS = 512
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ChatOptions:
    model: str
    json_mode: _JSONMode
    temperature: float | None
    max_output_tokens: int
    context_window_tokens: int
    token_limit_field: _TokenLimitField
    disable_thinking: _ThinkingStyle | None
    reasoning_effort: _ReasoningEffort | None
    timeout: float


class OpenAIChatLLM:
    """对兼容端点执行带时限的文本和结构化补全。

    Args:
        http: 由装配层共享的 HTTP 请求模块。
        options: 启动时校验的模型及请求选项。
    """

    def __init__(self, http: InferenceHTTP, options: _ChatOptions) -> None:
        self._http = http
        self._options = options

    def structured_prompt_fits(
        self, *, system: str, prompt: str, schema: Mapping[str, object]
    ) -> bool:
        """按真实结构化请求格式估算输入，并预留一次校验反馈。"""
        normalized = cast(Mapping[str, object], prepare_validator(schema).schema)
        payload = self._structured_payload(system, prompt, normalized)
        return self._fits_context_window(payload, reserved_tokens=CORRECTION_TOKENS)

    async def complete(self, *, system: str, prompt: str) -> Completion:
        """请求一次文本补全。

        Args:
            system: 系统指令。
            prompt: 待补全文本。

        Returns:
            可编码为 UTF-8 的正文和上游结束原因。

        Raises:
            CompletionRefused: 上游拒答或过滤输出。
            CompletionTruncated: 上游截断输出。
            InferenceRequestError: 请求故障，或正文为空或无法编码为 UTF-8。
            TimeoutError: 请求已超时。
        """
        budget = self._budget()
        async with asyncio.timeout_at(budget.deadline):
            completion = await self._send(self._payload(system, prompt), budget, "text")
            if not completion.text.strip():
                raise InferenceRequestError("protocol")
            try:
                completion.text.encode("utf-8")
            except UnicodeEncodeError:
                raise InferenceRequestError("protocol") from None
            return completion

    async def stream_complete(
        self, *, system: str, prompt: str
    ) -> AsyncGenerator[str, None]:
        """流式请求一次文本补全并逐块产出增量文本。

        Args:
            system: 系统指令。
            prompt: 待补全文本。

        Yields:
            可编码为 UTF-8 的非空文本增量。

        Raises:
            CompletionRefused: 上游拒答或过滤输出。
            CompletionTruncated: 上游截断输出。
            InferenceRequestError: 请求故障、上游流提前结束或响应协议异常。
            TimeoutError: 流式补全超过总时限。
        """
        budget = self._budget(max_attempts=1)
        payload = self._payload(system, prompt)
        payload["stream"] = True
        saw_done = False
        finish_reason: str | None = None
        async with (
            asyncio.timeout_at(budget.deadline),
            aclosing(
                self._http.post_sse(
                    "chat/completions", payload, budget=budget, mode="text_stream"
                )
            ) as events,
        ):
            async for event_data in events:
                if event_data == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(event_data)
                except (json.JSONDecodeError, RecursionError):
                    raise InferenceRequestError("protocol") from None
                if not isinstance(chunk, dict):
                    raise InferenceRequestError("protocol")
                choices = chunk.get("choices")
                if not isinstance(choices, list):
                    raise InferenceRequestError("protocol")
                if not choices:
                    continue
                if len(choices) != 1:
                    raise InferenceRequestError("protocol")
                choice = require_response_object(choices[0])
                reason = choice.get("finish_reason")
                if reason == "content_filter":
                    raise CompletionRefused("上游拒绝补全")
                if reason == "length":
                    raise CompletionTruncated("上游补全被截断")
                if reason is not None:
                    if reason != "stop":
                        raise InferenceRequestError("protocol")
                    finish_reason = "stop"
                raw_delta = choice.get("delta")
                if raw_delta is None:
                    continue
                delta = require_response_object(raw_delta)
                refusal = delta.get("refusal")
                if isinstance(refusal, str) and refusal:
                    raise CompletionRefused("上游拒绝补全")
                content = delta.get("content")
                if content is None:
                    continue
                if not isinstance(content, str):
                    raise InferenceRequestError("protocol")
                if content:
                    try:
                        content.encode("utf-8")
                    except UnicodeEncodeError:
                        raise InferenceRequestError("protocol") from None
                    yield content
            if not saw_done and finish_reason != "stop":
                raise InferenceRequestError("protocol")

    @overload
    async def complete_json(
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: None = None,
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> Mapping[str, object]: ...

    @overload
    async def complete_json[T](
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: Callable[[Mapping[str, object]], T],
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> T: ...

    async def complete_json[T](
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: Callable[[Mapping[str, object]], T] | None = None,
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> Mapping[str, object] | T:
        """请求并校验一个 JSON 对象。

        Args:
            system: 系统指令。
            prompt: 待补全文本。
            schema: 端口支持的输出 schema。
            parse: 可选的应用解析器，与 JSON 和 schema 校验共享纠错预算。
            enforce_context_budget: 为真时检查首次请求的上下文预算并分类输入超限。
            max_corrections: 适用纠错时的额外生成轮数上限。

        Returns:
            已通过 schema 校验的对象，或 parse 转换后的结果。

        Raises:
            ValueError: schema 不符合端口约定。
            CompletionRefused: 上游拒答或过滤输出。
            CompletionTruncated: 上游截断输出。
            InferenceInputTooLarge: 启用预算校验时，首次请求超出上下文预算，
                或上游以输入超限拒绝首次请求。
            InvalidStructuredOutput: 正文违反 JSON、schema 或应用契约。
            InferenceRequestError: 请求或上游响应故障。
            TimeoutError: 请求已超时。
        """
        validator = prepare_validator(schema)
        normalized = cast(Mapping[str, object], validator.schema)
        mode = self._options.json_mode
        allow_structure_correction = mode != "json_schema"
        initial_payload = self._structured_payload(system, prompt, normalized)
        correction_limit = (
            max_corrections if parse is not None or allow_structure_correction else 0
        )
        budget = self._budget(max_attempts=4 if correction_limit == 2 else 2)
        started = asyncio.get_running_loop().time()
        outcome = "internal_error"
        payload = initial_payload
        previous_error: InvalidStructuredOutput | None = None
        correction_round = 0
        try:
            if enforce_context_budget and not self._fits_context_window(
                initial_payload
            ):
                outcome = "input_limit"
                raise InferenceInputTooLarge("结构化补全输入超出模型上下文预算")
            async with asyncio.timeout_at(budget.deadline):
                while True:
                    completion = await self._send(payload, budget, mode)
                    try:
                        decoded = decode_output(
                            completion.text,
                            validator,
                            collect_schema_issues=allow_structure_correction,
                        )
                        result = decoded if parse is None else parse(decoded)
                    except InvalidStructuredOutput as exc:
                        outcome = "invalid_output"
                        _LOG.info(
                            "结构化补全校验失败 mode=%s phase=%s correction_round=%d "
                            "issue_count=%d correlation_id=%s",
                            mode,
                            exc.phase,
                            correction_round,
                            len(exc.issues),
                            correlation_id.get(),
                        )
                        if (
                            (exc.phase != "domain" and not allow_structure_correction)
                            or correction_round >= correction_limit
                            or not budget.allows_request()
                        ):
                            raise
                        corrected_payload = self._correction_payload(
                            initial_payload,
                            completion,
                            exc,
                            enforce_context_budget=enforce_context_budget,
                        )
                        if corrected_payload is None:
                            outcome = "correction_input_limit"
                            raise
                        previous_error = exc
                        payload = corrected_payload
                        correction_round += 1
                    else:
                        outcome = "ok"
                        return result
        except InvalidStructuredOutput as exc:
            exc.correction_rounds = correction_round
            raise
        except InferenceRequestError as exc:
            outcome = exc.kind
            if exc.kind == "input_limit":
                if previous_error is not None:
                    outcome = "correction_input_limit"
                    previous_error.correction_rounds = correction_round
                    raise previous_error from None
                if enforce_context_budget:
                    raise InferenceInputTooLarge("上游拒绝超出输入预算的请求") from exc
            raise
        except CompletionRefused as exc:
            exc.correction_rounds = correction_round
            outcome = "refused"
            raise
        except CompletionTruncated as exc:
            exc.correction_rounds = correction_round
            outcome = "truncated"
            raise
        except TimeoutError:
            outcome = "timeout"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            _LOG.info(
                "结构化补全 model=%s mode=%s correction_rounds=%d transport_retries=%d "
                "elapsed_ms=%.0f outcome=%s correlation_id=%s",
                self._options.model,
                mode,
                max(0, budget.attempts - budget.transport_retries - 1),
                budget.transport_retries,
                (asyncio.get_running_loop().time() - started) * 1000,
                outcome,
                correlation_id.get(),
            )

    def _correction_payload(
        self,
        initial_payload: dict[str, object],
        completion: Completion,
        error: InvalidStructuredOutput,
        *,
        enforce_context_budget: bool,
    ) -> dict[str, object] | None:
        feedback = [
            "Regenerate the complete JSON object and preserve all valid entries."
        ]
        for issue in error.issues:
            line = f"- {issue}"
            if issue.allowed_values:
                line += f" Allowed values: {json.dumps(issue.allowed_values, ensure_ascii=False)}."
            feedback.append(line)
        user = {"role": "user", "content": "\n".join(feedback)}
        # 上游可能返回孤立代理字符。用其转义形式回传，确保请求可编码。
        previous_text = completion.text.encode("utf-8", "backslashreplace").decode(
            "utf-8"
        )
        assistant = {"role": "assistant", "content": previous_text}
        base_messages = cast(list[dict[str, str]], initial_payload["messages"])
        full = {**initial_payload, "messages": [*base_messages, assistant, user]}
        if self._fits_context_window(full):
            return full
        without_answer = {**initial_payload, "messages": [*base_messages, user]}
        if self._fits_context_window(without_answer):
            return without_answer
        # 首轮已经成功，说明字节估算偏高，交由上游判断精简请求能否容纳。
        if not enforce_context_budget and not self._fits_context_window(
            initial_payload
        ):
            return without_answer
        return None

    def _structured_payload(
        self,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
    ) -> dict[str, object]:
        mode = self._options.json_mode
        if mode != "json_schema":
            system += "\n\nReturn a single JSON object that conforms to the following JSON Schema.\n"
            system += json.dumps(schema, ensure_ascii=False)
        payload = self._payload(system, prompt)
        if mode == "json_schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "mnemotrace_output",
                    "strict": True,
                    "schema": schema,
                },
            }
        elif mode == "json_object":
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _fits_context_window(
        self, payload: dict[str, object], *, reserved_tokens: int = 0
    ) -> bool:
        # 用序列化请求的 UTF-8 字节数估算输入 token 数。
        payload_bytes = len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        )
        return (
            payload_bytes
            + CONTEXT_OVERHEAD_TOKENS
            + reserved_tokens
            + self._options.max_output_tokens
            <= self._options.context_window_tokens
        )

    def _budget(self, *, max_attempts: int = 2) -> RequestBudget:
        return RequestBudget(
            asyncio.get_running_loop().time() + self._options.timeout,
            max_attempts=max_attempts,
        )

    def _payload(self, system: str, prompt: str) -> dict[str, object]:
        options = self._options
        payload: dict[str, object] = {
            "model": options.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            options.token_limit_field: options.max_output_tokens,
        }
        if options.temperature is not None:
            payload["temperature"] = options.temperature
        if options.reasoning_effort is not None:
            payload["reasoning_effort"] = options.reasoning_effort
        elif options.disable_thinking == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        elif options.disable_thinking == "dashscope":
            payload["enable_thinking"] = False
        return payload

    async def _send(
        self, payload: dict[str, object], budget: RequestBudget, mode: str
    ) -> Completion:
        body = await self._http.post(
            "chat/completions", payload, budget=budget, mode=mode
        )
        choices = body.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise InferenceRequestError("protocol")
        choice = require_response_object(choices[0])
        reason = choice.get("finish_reason")
        if reason == "content_filter":
            raise CompletionRefused("上游拒绝补全")
        if reason == "length":
            raise CompletionTruncated("上游补全被截断")
        message = require_response_object(choice.get("message"))
        refusal = message.get("refusal")
        if isinstance(refusal, str) and refusal:
            raise CompletionRefused("上游拒绝补全")
        if reason not in (None, "stop") or "content" not in message:
            raise InferenceRequestError("protocol")
        content = message["content"]
        if content is not None and not isinstance(content, str):
            raise InferenceRequestError("protocol")
        return Completion(content or "", reason)

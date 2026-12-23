"""通过兼容端点的固定 HTTP 响应验证补全端口。"""

import asyncio
import json
from collections.abc import Mapping

import httpx
import pytest

from mnemotrace.adapters.inference import InferenceRequestError
from mnemotrace.ports.inference import (
    Completion,
    CompletionRefused,
    CompletionTruncated,
    InvalidStructuredOutput,
)

from .sample import CHAT_ENV, chat_response, configured_chat

SCHEMA = {
    "type": "object",
    "properties": {
        "records": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["note", "task"]},
                    "due": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                },
                "required": ["kind", "due"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["records"],
    "additionalProperties": False,
}


def test_strict_json_uses_prefix_and_returns_validated_nested_result() -> None:
    """严格模式携带 schema，把解析后的嵌套记录交给调用方。"""
    expected = {"records": [{"kind": "note", "due": None}]}

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert (
            request.url == "https://models.example/compatible-mode/v1/chat/completions"
        )
        assert request.headers["Authorization"] == "Bearer fixture-chat-key"
        assert json.loads(request.content) == {
            "model": "synthetic-chat",
            "messages": [
                {"role": "system", "content": "提取记录"},
                {"role": "user", "content": "备忘，没有日期"},
            ],
            "stream": False,
            "max_completion_tokens": 2048,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "mnemotrace_output",
                    "schema": SCHEMA,
                    "strict": True,
                },
            },
        }
        return chat_response(json.dumps(expected))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            result = await llm.complete_json(
                system="提取记录", prompt="备忘，没有日期", schema=SCHEMA
            )
            assert result == expected

    asyncio.run(exercise())


@pytest.mark.parametrize("temperature", [None, "0"])
def test_plain_completion_preserves_text_and_absent_reason(
    temperature: str | None,
) -> None:
    """普通补全保留正文和结束原因，并仅发送显式配置的温度。

    Args:
        temperature: 可省略的采样温度配置。
    """

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert "response_format" not in payload
        if temperature is None:
            assert "temperature" not in payload
        else:
            assert payload["temperature"] == 0.0
        return chat_response("  合成文本😀\n", finish_reason=None)

    async def exercise() -> None:
        env = dict(CHAT_ENV)
        if temperature is not None:
            env["MNEMOTRACE_LLM_TEMPERATURE"] = temperature
        async with configured_chat(respond, env) as llm:
            assert await llm.complete(system="回复", prompt="合成输入") == Completion(
                "  合成文本😀\n"
            )

    asyncio.run(exercise())


def test_plain_completion_rejects_unpaired_surrogate() -> None:
    """将无法编码为 UTF-8 的补全正文报告为上游协议错误。"""
    body = rb'{"choices":[{"finish_reason":"stop","message":{"content":"\ud800"}}]}'

    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with pytest.raises(InferenceRequestError) as captured:
                await llm.complete(system="回复", prompt="合成输入")
            assert captured.value.kind == "protocol"

    asyncio.run(exercise())


def test_prompted_mode_rejects_invalid_unicode_and_accepts_a_surrogate_pair() -> None:
    """孤立代理字符直接报错，合法的代理对解码为字符。"""
    schema = {
        "type": "object",
        "properties": {"titles": {"type": "array", "items": {"type": "string"}}},
        "required": ["titles"],
        "additionalProperties": False,
    }
    answers = iter((r'{"titles":["\ud800"]}', r'{"titles":["\ud83d\ude00"]}'))

    async def exercise() -> None:
        env = {**CHAT_ENV, "MNEMOTRACE_LLM_JSON_MODE": "json_object"}
        async with configured_chat(lambda _: chat_response(next(answers)), env) as llm:
            with pytest.raises(InvalidStructuredOutput, match="surrogates"):
                await llm.complete_json(
                    system="提取标题", prompt="合成输入", schema=schema
                )
            result = await llm.complete_json(
                system="提取标题", prompt="合成输入", schema=schema
            )
        assert result == {"titles": ["😀"]}

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("mode", "thinking_settings", "expected_fields"),
    [
        (
            "json_object",
            {"MNEMOTRACE_LLM_DISABLE_THINKING": "deepseek"},
            {"thinking": {"type": "disabled"}},
        ),
        (
            "json_object",
            {"MNEMOTRACE_LLM_DISABLE_THINKING": "dashscope"},
            {"enable_thinking": False},
        ),
        ("prompt", {}, {}),
        (
            "prompt",
            {"MNEMOTRACE_LLM_REASONING_EFFORT": "low"},
            {"reasoning_effort": "low"},
        ),
    ],
)
def test_prompted_mode_sends_schema_and_thinking_settings(
    mode: str, thinking_settings: dict[str, str], expected_fields: dict[str, object]
) -> None:
    """提示词携带 schema，并按端点配置发送思考参数。"""
    requests: list[dict[str, object]] = []
    expected = {"records": [{"kind": "task", "due": 12}]}

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["max_tokens"] == 2048
        assert "max_completion_tokens" not in payload
        assert {
            key: payload[key]
            for key in ("thinking", "enable_thinking", "reasoning_effort")
            if key in payload
        } == expected_fields
        if mode == "json_object":
            assert payload["response_format"] == {"type": "json_object"}
        else:
            assert "response_format" not in payload
        system, user = payload["messages"]
        assert user == {"role": "user", "content": "合成任务"}
        assert system["content"].startswith(
            "Extract tasks.\n\nReturn a single JSON object that conforms to the following JSON Schema.\n"
        )
        return chat_response(json.dumps(expected))

    async def exercise() -> None:
        env = {
            **CHAT_ENV,
            "MNEMOTRACE_LLM_JSON_MODE": mode,
            "MNEMOTRACE_LLM_TOKEN_LIMIT_FIELD": "max_tokens",
            **thinking_settings,
        }
        async with configured_chat(respond, env) as llm:
            assert (
                await llm.complete_json(
                    system="Extract tasks.", prompt="合成任务", schema=SCHEMA
                )
                == expected
            )
        assert len(requests) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize(
    ("response_reason", "refusal", "error"),
    [
        ("length", None, CompletionTruncated),
        ("content_filter", None, CompletionRefused),
        ("stop", "fixture-refusal-do-not-print", CompletionRefused),
    ],
)
def test_terminal_states_are_raised_without_reask(
    structured: bool,
    response_reason: str,
    refusal: str | None,
    error: type[RuntimeError],
) -> None:
    """拒答和截断优先于正文校验，并且不触发重问。"""
    attempts = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if response_reason == "content_filter":
            return httpx.Response(
                200, json={"choices": [{"finish_reason": "content_filter"}]}
            )
        return chat_response(
            '{"records":[]}', finish_reason=response_reason, refusal=refusal
        )

    async def exercise() -> None:
        env = {**CHAT_ENV, "MNEMOTRACE_LLM_JSON_MODE": "json_object"}
        async with configured_chat(respond, env) as llm:
            with pytest.raises(error):
                if structured:
                    await llm.complete_json(system="提取", prompt="输入", schema=SCHEMA)
                else:
                    await llm.complete(system="回复", prompt="输入")
        assert attempts == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("invalid_text", "phase"),
    [
        ("   ", "json"),
        ('```json\n{"records":[]}\n```', "json"),
        ("[]", "schema"),
        ("{}", "schema"),
        ('{"records": [], "records": []}', "json"),
        ('{"records": [{"kind":"note", "due":NaN}]}', "json"),
        ('{"records": [{"kind":"note", "due":1e400}]}', "json"),
        ('{"records": [{"kind":"note", "due":true}]}', "schema"),
        ('{"records": [{"kind":"unlisted", "due":true}]}', "schema"),
        ('{"records": [{"kind":"note", "due":null, "extra":0}]}', "schema"),
    ],
)
@pytest.mark.parametrize(
    "after_domain_error", [False, True], ids=["initial", "correction"]
)
@pytest.mark.parametrize("mode", ["json_schema", "json_object", "prompt"])
def test_invalid_output_is_rejected_without_reask(
    mode: str,
    invalid_text: str,
    phase: str,
    after_domain_error: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """所有模式任一轮的结构错误直接结束，只留下首条安全诊断。"""
    attempts = 0
    parse_calls = 0
    caplog.set_level("INFO")

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if after_domain_error and attempts == 1:
            return chat_response('{"records":[]}')
        return chat_response(invalid_text)

    def parse(_: Mapping[str, object]) -> None:
        nonlocal parse_calls
        parse_calls += 1
        raise InvalidStructuredOutput("Synthetic domain error.")

    async def exercise() -> None:
        async with configured_chat(
            respond, {**CHAT_ENV, "MNEMOTRACE_LLM_JSON_MODE": mode}
        ) as llm:
            with pytest.raises(InvalidStructuredOutput) as caught:
                await llm.complete_json(
                    system="提取",
                    prompt="输入",
                    schema=SCHEMA,
                    parse=parse,
                    max_corrections=2,
                )
        assert caught.value.phase == phase
        assert len(caught.value.issues) == 1
        assert caught.value.correction_rounds == int(after_domain_error)
        assert attempts == 1 + int(after_domain_error)
        assert parse_calls == int(after_domain_error)
        assert (
            f"phase={phase} correction_round={int(after_domain_error)} issue_count=1"
            in caplog.text
        )
        assert "unlisted" not in str(caught.value) and "unlisted" not in caplog.text

    asyncio.run(exercise())


def test_array_max_items_is_checked_locally() -> None:
    """上游未遵守长度限制时，本地拒绝超长数组。"""
    schema = {
        "type": "object",
        "properties": {
            "values": {"type": "array", "items": {"type": "string"}, "maxItems": 0}
        },
        "required": ["values"],
        "additionalProperties": False,
    }
    replies = iter(('{"values":[]}', '{"values":["extra"]}'))

    async def exercise() -> None:
        async with configured_chat(lambda _: chat_response(next(replies))) as llm:
            assert await llm.complete_json(
                system="提取", prompt="输入", schema=schema
            ) == {"values": []}
            with pytest.raises(InvalidStructuredOutput) as caught:
                await llm.complete_json(system="提取", prompt="输入", schema=schema)
            assert caught.value.phase == "schema"

    asyncio.run(exercise())


def test_schema_description_is_preserved_and_nullable_errors_use_nonnull_branch() -> (
    None
):
    """描述随 Schema 发给模型，可空字段继续严格验证实际类型。"""
    schema = {
        "type": "object",
        "properties": {
            "value": {
                "anyOf": [
                    {"type": "integer", "description": "Known value."},
                    {"type": "null", "description": "Unknown value."},
                ],
                "description": "Optional numerical value.",
            }
        },
        "required": ["value"],
        "additionalProperties": False,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        assert (
            json.loads(request.content)["response_format"]["json_schema"]["schema"]
            == schema
        )
        return chat_response('{"value":"invalid"}')

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with pytest.raises(InvalidStructuredOutput) as caught:
                await llm.complete_json(system="提取", prompt="输入", schema=schema)
            assert caught.value.phase == "schema"
            (issue,) = caught.value.issues
            assert issue.path == '["value"]'
            assert "type rule" in issue.rule

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "member",
    [
        {"type": "string", "pattern": "a"},
        {"type": "string", "description": 1},
        {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
        {"type": "array", "items": {"type": "integer"}, "maxItems": -1},
        {"type": "array", "items": {"type": "integer"}, "maxItems": 1.5},
        {"type": "array", "items": {"type": "integer"}, "maxItems": True},
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
    ],
)
def test_schema_outside_port_subset_never_reaches_provider(
    member: dict[str, object],
) -> None:
    """本地发现不支持的 schema 时不消耗模型请求。"""

    def respond(_: httpx.Request) -> httpx.Response:
        raise AssertionError("非法 schema 不应发请求")

    async def exercise() -> None:
        schema = {
            "type": "object",
            "properties": {"value": member},
            "required": ["value"],
            "additionalProperties": False,
        }
        async with configured_chat(respond) as llm:
            with pytest.raises(ValueError):
                await llm.complete_json(system="提取", prompt="输入", schema=schema)

    asyncio.run(exercise())


def test_missing_choices_is_a_protocol_error() -> None:
    """损坏的外层响应与有效 JSON 正文校验错误使用不同异常。"""

    async def exercise() -> None:
        async with configured_chat(
            lambda _: httpx.Response(200, json={"choices": []})
        ) as llm:
            with pytest.raises(InferenceRequestError) as captured:
                await llm.complete_json(system="提取", prompt="输入", schema=SCHEMA)
            assert captured.value.kind == "protocol"

    asyncio.run(exercise())


def _reject_domain(_: Mapping[str, object]) -> None:
    raise InvalidStructuredOutput("Synthetic domain error.")


@pytest.mark.parametrize(
    ("statuses", "error"),
    [
        ((200, 200), InvalidStructuredOutput),
        ((503, 200), InvalidStructuredOutput),
        ((200, 503), InferenceRequestError),
    ],
)
def test_network_retry_and_reask_share_one_extra_attempt(
    statuses: tuple[int, int], error: type[RuntimeError]
) -> None:
    """第二次请求失败时按该次故障结束，不能再消耗一次请求。"""
    remaining = iter(statuses)

    def respond(_: httpx.Request) -> httpx.Response:
        status = next(remaining, None)
        assert status is not None, "一次补全至多发送两次"
        if status == 503:
            return httpx.Response(503, headers={"Retry-After": "0"})
        return chat_response('{"records":[]}')

    async def exercise() -> None:
        env = {**CHAT_ENV, "MNEMOTRACE_LLM_JSON_MODE": "json_object"}
        async with configured_chat(respond, env) as llm:
            with pytest.raises(error):
                await llm.complete_json(
                    system="提取", prompt="输入", schema=SCHEMA, parse=_reject_domain
                )
        assert next(remaining, None) is None

    asyncio.run(exercise())


@pytest.mark.parametrize("timed_out", [True, False], ids=["timeout", "cancel"])
def test_structured_correction_releases_slot_on_timeout_or_cancellation(
    timed_out: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """校正使用初次请求的截止时间，中断后同一端点可以继续使用。"""

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        elapsed = 0.0
        calls = 0
        started = asyncio.Event()
        blocked = asyncio.Event()

        async def respond(_: httpx.Request) -> httpx.Response:
            nonlocal calls, elapsed
            calls += 1
            if calls == 1:
                elapsed = 30.0
                return chat_response('{"records":[]}')
            if calls == 2:
                started.set()
                if timed_out:
                    elapsed = 46.0
                await blocked.wait()
            return chat_response('{"records":[]}')

        env = {
            **CHAT_ENV,
            "MNEMOTRACE_LLM_JSON_MODE": "json_object",
            "MNEMOTRACE_INFERENCE_MAX_IN_FLIGHT": "1",
        }
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: real_time() + elapsed)
            async with configured_chat(respond, env) as llm:
                active = asyncio.create_task(
                    llm.complete_json(
                        system="提取",
                        prompt="输入",
                        schema=SCHEMA,
                        parse=_reject_domain,
                        max_corrections=2,
                    )
                )
                await started.wait()
                if not timed_out:
                    active.cancel()
                with pytest.raises(
                    TimeoutError if timed_out else asyncio.CancelledError
                ):
                    await active
                assert calls == 2
                assert await llm.complete_json(
                    system="提取", prompt="输入", schema=SCHEMA
                ) == {"records": []}
        assert calls == 3

    asyncio.run(exercise())

"""验证 OpenAI 兼容 Chat 适配器的流式 SSE 解析与错误处理。"""

import json

import httpx
import pytest

from mnemotrace.adapters.inference._http import InferenceHTTP, InferenceRequestError
from mnemotrace.adapters.inference.openai_chat import OpenAIChatLLM, _ChatOptions
from mnemotrace.ports.inference import CompletionRefused, CompletionTruncated


def _make_llm(handler: httpx.MockTransport) -> OpenAIChatLLM:
    client = httpx.AsyncClient(base_url="https://llm.invalid/v1/", transport=handler)
    http = InferenceHTTP(
        client, connect_timeout=5.0, max_in_flight=4, max_response_bytes=1024 * 1024
    )
    options = _ChatOptions(
        model="gpt-test",
        json_mode="json_schema",
        temperature=0.0,
        max_output_tokens=256,
        context_window_tokens=8192,
        token_limit_field="max_tokens",
        disable_thinking=None,
        reasoning_effort=None,
        timeout=10.0,
    )
    return OpenAIChatLLM(http, options)


@pytest.mark.anyio
async def test_stream_complete_parses_sse_chunks_and_done() -> None:
    seen_payload: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payload.update(json.loads(request.content))
        body = (
            ": keepalive\n\n"
            'data: {"choices":[{"delta":{"role":"assistant","content":"你"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
            'data: {"choices":[]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode("utf-8"),
        )

    llm = _make_llm(httpx.MockTransport(handler))
    chunks = [chunk async for chunk in llm.stream_complete(system="sys", prompt="hi")]
    assert chunks == ["你", "好"]
    assert seen_payload["stream"] is True


@pytest.mark.anyio
async def test_stream_complete_raises_on_length_truncation() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        body = (
            'data: {"choices":[{"delta":{"content":"截断前"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode("utf-8"),
        )

    llm = _make_llm(httpx.MockTransport(handler))
    collected: list[str] = []
    with pytest.raises(CompletionTruncated):
        async for chunk in llm.stream_complete(system="sys", prompt="hi"):
            collected.append(chunk)
    assert collected == ["截断前"]


@pytest.mark.anyio
async def test_stream_complete_raises_on_refusal() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        body = (
            'data: {"choices":[{"delta":{"refusal":"不能回答"}}]}\n\ndata: [DONE]\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode("utf-8"),
        )

    llm = _make_llm(httpx.MockTransport(handler))
    with pytest.raises(CompletionRefused):
        async for _ in llm.stream_complete(system="sys", prompt="hi"):
            pass


@pytest.mark.anyio
async def test_stream_complete_raises_on_http_error_and_incomplete_stream() -> None:
    llm_error = _make_llm(
        httpx.MockTransport(
            lambda _req: httpx.Response(502, json={"error": {"message": "bad"}})
        )
    )
    with pytest.raises(InferenceRequestError):
        async for _ in llm_error.stream_complete(system="sys", prompt="hi"):
            pass

    llm_eof = _make_llm(
        httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"choices":[{"delta":{"content":"half"}}]}\n\n',
            )
        )
    )
    with pytest.raises(InferenceRequestError):
        async for _ in llm_eof.stream_complete(system="sys", prompt="hi"):
            pass

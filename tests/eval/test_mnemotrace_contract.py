"""将独立评测客户端的 HTTP 限制与服务端实际发布的 OpenAPI 对齐。"""

import pytest
from pydantic import JsonValue

from eval.contracts import EvaluationError, Turn
from eval.mnemotrace import _batches, _Operation, _response
from eval.mnemotrace_contract import (
    MAX_BATCH_MESSAGES,
    MAX_PAGE_SIZE,
    MAX_QUERY_CHARS,
    MAX_TOP_K,
    RESOURCE_ID_PATTERN,
    SESSION_ID_PATTERN,
)
from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.app import create_app
from mnemotrace.server.settings import Settings


def test_http_limits_match_openapi() -> None:
    spec = create_app(Settings(RuntimeSettings("dbname=unused"))).openapi()
    schemas = spec["components"]["schemas"]
    recall = schemas["RecallRequest"]["properties"]
    assert recall["query"]["maxLength"] == MAX_QUERY_CHARS
    assert recall["top_k"]["maximum"] == MAX_TOP_K
    assert recall["source_top_k"]["maximum"] == MAX_TOP_K

    remember = schemas["RememberRequest"]["properties"]
    assert remember["messages"]["maxItems"] == MAX_BATCH_MESSAGES
    assert any(
        item.get("pattern") == SESSION_ID_PATTERN
        for item in remember["session_id"]["anyOf"]
    )
    paths = spec["paths"]
    page = paths["/v1/spaces"]["get"]["parameters"]
    assert (
        next(p for p in page if p["name"] == "limit")["schema"]["maximum"]
        == MAX_PAGE_SIZE
    )
    operation = paths["/v1/spaces/{space_id}/operations/{operation_id}"]["get"]
    patterns = {
        p["name"]: p["schema"]["pattern"]
        for p in operation["parameters"]
        if p["in"] == "path"
    }
    assert patterns == {
        "space_id": RESOURCE_ID_PATTERN,
        "operation_id": RESOURCE_ID_PATTERN,
    }


def test_batch_size_honors_http_limit() -> None:
    turns = tuple(Turn(str(i), "user", "x") for i in range(MAX_BATCH_MESSAGES + 1))
    batches = _batches(turns, 65536, "chat-1")
    assert [len(messages) for _, messages in batches] == [MAX_BATCH_MESSAGES, 1]


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("session_id", "chat/1"),
        ("session_id", "x" * 129),
        ("operation_id", "chat-1"),
        ("message_ids", ["bad"]),
    ],
)
def test_write_response_checks_remote_ids(field: str, bad: JsonValue) -> None:
    raw: dict[str, JsonValue] = {
        "session_id": "chat-1",
        "operation_id": "a" * 32,
        "status": "succeeded",
        "message_ids": ["b" * 32],
    }
    with pytest.raises(EvaluationError, match="响应不符合预期契约"):
        _response(_Operation, {**raw, field: bad})

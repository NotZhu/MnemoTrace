"""验证 HTTP 骨架对外公开的契约。"""

import asyncio
import json
import socket
import subprocess
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient, RemoteProtocolError, Response
from starlette.types import Message as ASGIMessage
from uvicorn import Config, Server

from mnemotrace.adapters.postgres.migrate import check_migration_readiness
from mnemotrace.application.operations import (
    IdempotencyConflict,
    Operation,
    OperationNotFound,
    QueueFull,
    WriteModelsUnavailable,
)
from mnemotrace.application.profile_refresh import ProfileRefreshState
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.enums import Role, Source
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import FactId, MessageId, SessionId, SpaceId
from mnemotrace.domain.message import Message
from mnemotrace.domain.profile import Profile, ProfileEntry
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, LiteralValue, Predicate
from mnemotrace.ports.dates import DateParserUnavailable
from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.__main__ import main as server_main
from mnemotrace.server.app import create_app
from mnemotrace.server.auth import authenticated_owner, authorized_storage
from mnemotrace.server.dependencies import (
    OperationAccess,
    operation_access,
    profile_reader,
    profile_refresh_submitter,
)
from mnemotrace.server.health import readiness_check
from mnemotrace.server.mcp.access import AuthorizedMcpRequest
from mnemotrace.server.mcp.settings import MCP_TOOLS
from mnemotrace.server.mcp.tools import FactInput, RecallInput, _get_fact, _recall
from mnemotrace.server.settings import Settings
from mnemotrace.server.v1.memories import _AnswerStreamingResponse
from tests.ports.fakes import FakeClock, FakeDateParser, FakeEmbedder, FakeStorage


@pytest.fixture
def anyio_backend() -> str:
    """使用 Python 后端支持的 asyncio 运行 ASGI 测试。"""
    return "asyncio"


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app(Settings(RuntimeSettings("dbname=unused"), max_body_bytes=64))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture
async def openapi_response(client: AsyncClient) -> Response:
    """读取服务发布的公开契约。"""
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    return response


@pytest.mark.parametrize(
    "origin",
    [
        "http://console.example",
        "https://console.example/",
        "https://console.example:443",
        "https://user@console.example",
        "https://console.example?setting=value",
        "https://console.example:65536",
    ],
)
def test_console_origin_requires_canonical_origin(origin: str) -> None:
    """拒绝不安全或无法与浏览器 Origin 精确比较的配置。"""
    with pytest.raises(ValueError, match="MNEMOTRACE_CONSOLE_ORIGIN"):
        Settings(RuntimeSettings("dbname=unused"), console_origin=origin)


@pytest.mark.parametrize(
    ("allowlist_env", "expected"),
    (
        ({}, MCP_TOOLS),
        ({"MNEMOTRACE_MCP_ENABLED_TOOLS": ""}, MCP_TOOLS),
        ({"MNEMOTRACE_MCP_ENABLED_TOOLS": "recall, get_fact"}, {"recall", "get_fact"}),
    ),
)
def test_mcp_deployment_tool_allowlist(
    allowlist_env: dict[str, str], expected: frozenset[str] | set[str]
) -> None:
    """空白名单与省略配置一样使用默认工具集，显式列表按名称限制。"""
    settings = Settings.from_env(
        {
            "MNEMOTRACE_POSTGRES_DSN": "dbname=unused",
            "MNEMOTRACE_MCP_MODE": "loopback",
            "MNEMOTRACE_MCP_OWNER_ID": "owner",
            "MNEMOTRACE_MCP_ORIGIN": "http://127.0.0.1:8000",
            **allowlist_env,
        }
    )
    assert settings.mcp.enabled_tools == expected


@pytest.mark.parametrize("owner_id", ("", "   ", "Project\nAlpha", "Project\x00Alpha"))
def test_mcp_rejects_blank_or_control_owner_id(owner_id: str) -> None:
    """拒绝空账号和含控制字符的账号配置。"""
    with pytest.raises(ValueError, match="MNEMOTRACE_MCP_OWNER_ID"):
        Settings.from_env(
            {
                "MNEMOTRACE_POSTGRES_DSN": "dbname=unused",
                "MNEMOTRACE_MCP_MODE": "loopback",
                "MNEMOTRACE_MCP_OWNER_ID": owner_id,
                "MNEMOTRACE_MCP_ORIGIN": "http://127.0.0.1:8000",
            }
        )


def _assert_problem(response: Response, status: int, code: str) -> None:
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["status"] == status
    assert response.json()["code"] == code
    assert response.json()["request_id"] == response.headers["x-request-id"]


@pytest.mark.anyio
async def test_session_summary_patch_accepts_only_strict_booleans() -> None:
    app = create_app(Settings(RuntimeSettings("dbname=unused")))
    storage = AsyncMock()
    storage.update_space.return_value = Space(
        SpaceId("a" * 32), "owner", "已改名", 1.0, session_summary_enabled=True
    )
    app.dependency_overrides[authorized_storage] = lambda: storage
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for invalid in (None, "true", 1):
            response = await client.patch(
                f"/v1/spaces/{'a' * 32}", json={"session_summary_enabled": invalid}
            )
            _assert_problem(response, 422, "invalid_request")
            assert response.json()["errors"][0]["path"] == "/session_summary_enabled"
        storage.update_space.assert_not_awaited()
        response = await client.patch(
            f"/v1/spaces/{'a' * 32}",
            json={"name": "已改名", "session_summary_enabled": True},
        )
        assert response.status_code == 200
        assert response.json()["session_summary_enabled"] is True
        storage.update_space.assert_awaited_once_with(
            SpaceId("a" * 32),
            name="已改名",
            memory_decay=None,
            profile_auto_refresh=None,
            session_summary_enabled=True,
            mcp_enabled_tools=None,
            mcp_instructions=None,
            set_mcp_enabled_tools=False,
            set_mcp_instructions=False,
        )


@pytest.mark.parametrize(
    "dsn_template",
    ("postgresql://user:{}@[::1", "postgresql://user:{}%FF@localhost/db"),
)
def test_malformed_postgres_dsn_is_rejected_without_echoing_credentials(
    dsn_template: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """配置对象和命令行都在建池前拒绝错误的连接串。"""
    secret = "synthetic-dsn-secret"
    dsn = dsn_template.format(secret)
    error = "MNEMOTRACE_POSTGRES_DSN 格式无效"
    with pytest.raises(ValueError, match=f"^{error}$") as settings_error:
        RuntimeSettings(dsn)
    assert settings_error.value.__suppress_context__

    monkeypatch.setenv("MNEMOTRACE_POSTGRES_DSN", dsn)
    monkeypatch.setattr(sys, "argv", ["mnemotrace.server"])
    with pytest.raises(SystemExit) as exit_info:
        server_main()
    assert exit_info.value.code == 2
    output = capsys.readouterr()
    assert error in output.err
    assert secret not in output.out + output.err


def test_server_startup_emits_mcp_audit_log() -> None:
    """验证默认启动日志能将 MCP INFO 记录写入标准错误。"""
    script = """
import logging
from unittest.mock import patch

from mnemotrace.server.__main__ import main


def stop_before_serving(config):
    logging.getLogger("mnemotrace.server.mcp.transport").info(
        "mcp_erase target_id=synthetic"
    )
    raise SystemExit(0)


with patch.dict("os.environ", {
    "MNEMOTRACE_POSTGRES_DSN": "dbname=unused",
    "MNEMOTRACE_MCP_MODE": "loopback",
    "MNEMOTRACE_MCP_OWNER_ID": "owner",
    "MNEMOTRACE_MCP_ORIGIN": "http://127.0.0.1:8000",
}, clear=True), patch("uvicorn.Server", stop_before_serving):
    main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert result.stderr.count("mcp_erase target_id=synthetic") == 1


@pytest.mark.anyio
async def test_health_and_bearer_auth(client: AsyncClient) -> None:
    """健康探针公开，账号和空间路由执行 Bearer 认证。"""
    assert (await client.get("/livez")).json() == {"status": "ok"}
    _assert_problem(await client.get("/readyz"), 503, "database_unavailable")
    for headers in (
        {},
        {"Authorization": "Basic sample"},
        {"Authorization": "Bearer invalid"},
    ):
        for path in ("/v1/me", "/v1/spaces", f"/v1/spaces/{'a' * 32}/stats"):
            response = await client.get(path, headers=headers)
            _assert_problem(response, 401, "invalid_api_key")
            assert response.headers["www-authenticate"] == "Bearer"
            assert response.headers["cache-control"] == "no-store"
    refresh = await client.post(f"/v1/spaces/{'a' * 32}/profile/refresh")
    _assert_problem(refresh, 401, "invalid_api_key")
    assert refresh.headers["www-authenticate"] == "Bearer"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "code"),
    (
        (TimeoutError, "database_unavailable"),
        (psycopg.OperationalError, "database_unavailable"),
        (psycopg.errors.UndefinedTable, "database_not_ready"),
    ),
)
async def test_readiness_maps_adapter_failures(
    failure: type[Exception], code: str
) -> None:
    app = create_app(Settings(RuntimeSettings("dbname=unused")))
    pool = MagicMock()
    pool.connection.return_value.__aenter__.side_effect = failure
    check = partial(check_migration_readiness, pool, {}, timeout_seconds=3)
    app.dependency_overrides[readiness_check] = lambda: check
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        _assert_problem(await client.get("/readyz"), 503, code)


@pytest.mark.anyio
async def test_openapi_routes_and_operation_ids(
    client: AsyncClient, openapi_response: Response
) -> None:
    """公开契约发布稳定的 /v1 路由、操作 ID 和认证声明。"""
    for path in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        _assert_problem(await client.get(path), 404, "not_found")
    spec = openapi_response.json()
    assert spec["openapi"].startswith("3.1.")
    assert spec["components"]["securitySchemes"]["ApiKey"]["scheme"] == "bearer"
    assert spec["components"]["securitySchemes"]["ConsoleSession"]["in"] == "cookie"
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            for status in ("400", "413", "500"):
                assert operation["responses"][status]["content"].keys() == {
                    "application/problem+json"
                }
            if path == "/v1/console/session":
                scheme = "ApiKey" if method == "post" else "ConsoleSession"
                assert operation["security"] == [{scheme: []}]
            elif path.startswith("/v1/"):
                assert operation["security"] == [{"ApiKey": []}, {"ConsoleSession": []}]
                assert operation["responses"]["401"]["content"].keys() == {
                    "application/problem+json"
                }
            else:
                assert path in {"/livez", "/readyz"}
                assert "security" not in operation
    assert {
        path: {method: op["operationId"] for method, op in methods.items()}
        for path, methods in spec["paths"].items()
        if path.startswith("/v1/")
    } == {
        "/v1/console/session": {
            "get": "getConsoleSession",
            "post": "createConsoleSession",
            "delete": "deleteConsoleSession",
        },
        "/v1/me": {"get": "getCurrentAccount", "patch": "updateCurrentAccount"},
        "/v1/spaces": {"get": "listSpaces", "post": "createSpace"},
        "/v1/spaces/{space_id}": {
            "get": "getSpace",
            "patch": "updateSpace",
            "delete": "deleteSpace",
        },
        "/v1/spaces/{space_id}/stats": {"get": "getSpaceStats"},
        "/v1/spaces/{space_id}/purge": {"post": "purgeSpace"},
        "/v1/spaces/{space_id}/profile": {"get": "getProfile"},
        "/v1/spaces/{space_id}/profile/refresh": {"post": "refreshProfile"},
        "/v1/spaces/{space_id}/sessions": {
            "get": "listSessions",
            "post": "createSession",
        },
        "/v1/spaces/{space_id}/sessions/{session_id}": {
            "get": "getSession",
            "delete": "deleteSession",
        },
        "/v1/spaces/{space_id}/remember": {"post": "remember"},
        "/v1/spaces/{space_id}/sessions/{session_id}/messages": {
            "get": "listSessionMessages"
        },
        "/v1/spaces/{space_id}/operations": {"get": "listOperations"},
        "/v1/spaces/{space_id}/operations/{operation_id}": {"get": "getOperation"},
        "/v1/spaces/{space_id}/operations/{operation_id}/fact-changes": {
            "get": "listOperationFactChanges"
        },
        "/v1/spaces/{space_id}/recall": {"post": "recall"},
        "/v1/spaces/{space_id}/answer": {"post": "answer"},
        "/v1/spaces/{space_id}/graph": {"get": "getGraph"},
        "/v1/spaces/{space_id}/facts": {"get": "listFacts"},
        "/v1/spaces/{space_id}/timeline/months": {"get": "listTimelineMonths"},
        "/v1/spaces/{space_id}/timeline": {"get": "listTimeline"},
        "/v1/spaces/{space_id}/facts/{fact_id}": {
            "get": "getFact",
            "delete": "deleteFact",
        },
        "/v1/spaces/{space_id}/facts/{fact_id}/changes": {"get": "listFactChanges"},
        "/v1/spaces/{space_id}/messages/{message_id}": {"get": "getMessage"},
    }


@pytest.mark.anyio
async def test_openapi_request_and_response_schemas(openapi_response: Response) -> None:
    """公开契约描述分页、写入与擦除参数，以及响应结构。"""
    spec = openapi_response.json()
    schemas = spec["components"]["schemas"]
    months = spec["paths"]["/v1/spaces/{space_id}/timeline/months"]["get"]
    assert {p["name"] for p in months["parameters"] if p["in"] == "query"} == {
        "include_sensitive",
        "calendar_only",
    }
    answer = spec["paths"]["/v1/spaces/{space_id}/answer"]["post"]["responses"]["200"]
    assert answer["content"] == {"text/event-stream": {"schema": {"type": "string"}}}
    stats = spec["paths"]["/v1/spaces/{space_id}/stats"]["get"]["responses"]
    assert stats["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/SpaceStatsResponse"
    }
    assert "404" in stats
    assert set(schemas["SpaceStatsResponse"]["required"]) == {
        "current_fact_count",
        "historical_fact_count",
        "session_count",
        "message_count",
        "daily_fact_counts",
        "label_counts",
    }
    account = spec["paths"]["/v1/me"]["get"]["responses"]["200"]
    assert account["headers"]["Cache-Control"]["schema"]["type"] == "string"
    assert account["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AccountResponse"
    }
    session_pattern = "^[A-Za-z0-9_-]{1,128}$"
    resource_pattern = "^[0-9a-f]{32}$"
    assert schemas["AccountResponse"]["required"] == ["owner_id", "default_space_id"]
    assert (
        schemas["AccountResponse"]["properties"]["default_space_id"]["pattern"]
        == resource_pattern
    )
    assert schemas["AccountPatch"]["required"] == ["default_space_id"]
    assert schemas["AccountPatch"]["additionalProperties"] is False
    assert "404" in spec["paths"]["/v1/me"]["patch"]["responses"]
    assert "409" in spec["paths"]["/v1/spaces/{space_id}"]["delete"]["responses"]
    for path in spec["paths"].values():
        for operation in path.values():
            for parameter in operation.get("parameters", ()):
                if parameter["in"] == "path":
                    assert parameter["schema"]["pattern"] == (
                        session_pattern
                        if parameter["name"] == "session_id"
                        else resource_pattern
                    )
    request = schemas["RememberRequest"]
    assert request["required"] == ["messages"]
    assert request["additionalProperties"] is False
    assert any(
        item.get("pattern") == session_pattern
        for item in request["properties"]["session_id"]["anyOf"]
    )
    operation_list = spec["paths"]["/v1/spaces/{space_id}/operations"]["get"]
    session_filter = next(
        item for item in operation_list["parameters"] if item["name"] == "session_id"
    )
    assert any(
        item.get("pattern") == session_pattern
        for item in session_filter["schema"]["anyOf"]
    )
    assert set(schemas["ProfileData"]["required"]) == {
        "basic",
        "communication_preferences",
        "preferences",
        "constraints",
    }
    assert set(schemas["ProfileResponse"]["properties"]) == {
        "profile",
        "updated_at",
        "refresh_status",
        "next_retry_at",
        "refresh_error",
    }
    profile_refresh = spec["paths"]["/v1/spaces/{space_id}/profile/refresh"]["post"]
    assert "requestBody" not in profile_refresh
    assert "Location" in profile_refresh["responses"]["202"]["headers"]
    for schema, field in (
        ("FactResponse", "created_at"),
        ("SpaceResponse", "created_at"),
        ("MessageResponse", "created_at"),
        ("FactChangeResponse", "changed_at"),
        ("TemporalResponse", "value"),
    ):
        properties = schemas[schema]["properties"]
        assert properties[field]["type"] == "string"
        assert properties[field]["format"] == "date-time"
        assert field in schemas[schema]["required"]
    assert schemas["CutoffTriggerResponse"]["properties"]["valid_end"]["$ref"].endswith(
        "/TemporalResponse"
    )
    assert {"$ref": "#/components/schemas/TemporalResponse"} in schemas[
        "EvidenceResponse"
    ]["properties"]["valid_at"]["anyOf"]
    for schema, field in (("MessageResponse", "sent_at"),):
        assert {
            item["type"] for item in schemas[schema]["properties"][field]["anyOf"]
        } == {"string", "null"}
    assert set(schemas["OperationFactChangePage"]["properties"]) == {
        "status",
        "items",
        "next_cursor",
    }
    for schema in ("OperationSummary", "OperationResponse"):
        attempts = schemas[schema]["properties"]["attempts"]
        assert attempts["type"] == "integer"
        assert attempts["minimum"] == 0
        assert "attempts" in schemas[schema]["required"]
    for path in (
        "/v1/spaces",
        "/v1/spaces/{space_id}/sessions",
        "/v1/spaces/{space_id}/facts",
        "/v1/spaces/{space_id}/operations",
        "/v1/spaces/{space_id}/operations/{operation_id}/fact-changes",
        "/v1/spaces/{space_id}/facts/{fact_id}/changes",
        "/v1/spaces/{space_id}/sessions/{session_id}/messages",
    ):
        operation = spec["paths"][path]["get"]
        parameters = {p["name"] for p in operation["parameters"] if p["in"] == "query"}
        assert {"cursor", "limit"} <= parameters
        assert "after_id" not in parameters
    recall = spec["paths"]["/v1/spaces/{space_id}/recall"]["post"]
    recall_request = schemas["RecallRequest"]
    assert "prefer_salient" not in recall_request["properties"]
    assert {
        item["type"] for item in recall_request["properties"]["rerank"]["anyOf"]
    } == {"boolean", "null"}
    assert "rerank" not in recall_request["required"]
    response = schemas["RecallResponse"]
    assert "degraded_reasons" in response["required"]
    assert "degraded_reason" not in response["properties"]
    reasons = response["properties"]["degraded_reasons"]
    assert reasons["type"] == "array"
    assert reasons["items"] == {"$ref": "#/components/schemas/RecallDegradedReason"}
    assert schemas["RecallDegradedReason"]["enum"] == [
        "embedding_timeout",
        "reranker_timeout",
        "date_parser_unavailable",
    ]
    assert "rerank_applied" in schemas["RecallResponse"]["required"]
    assert "truncated" in schemas["RecallResponse"]["required"]
    assert {"source_messages", "source_messages_truncated"} <= set(
        schemas["RecallResponse"]["required"]
    )
    for name in ("RecallRequest", "AnswerRequest"):
        fields = schemas[name]["properties"]
        assert fields["top_k"]["default"] == 15
        assert fields["include_source_messages"]["default"] is False
        assert fields["source_top_k"]["default"] == 3
        assert {"max_evidence_chars", "max_source_chars"}.isdisjoint(fields)
    labels = schemas["RecallFilterRequest"]["properties"]["labels"]["items"]
    assert "technology" in labels["enum"]
    fact_list = spec["paths"]["/v1/spaces/{space_id}/facts"]["get"]
    assert {"labels", "source"} <= {
        item["name"] for item in fact_list["parameters"] if item["in"] == "query"
    }
    for option, default in (("prefer_recent", False), ("track_usage", True)):
        schema = recall_request["properties"][option]
        assert schema["type"] == "boolean" and schema["default"] is default
        assert option not in recall_request["required"]
    assert (
        spec["paths"]["/v1/spaces/{space_id}"]["patch"]["operationId"] == "updateSpace"
    )
    assert schemas["SpacePatch"]["properties"]["memory_decay"]["type"] == "boolean"
    assert (
        schemas["SpacePatch"]["properties"]["profile_auto_refresh"]["type"] == "boolean"
    )
    assert "profile_auto_refresh" in schemas["SpaceResponse"]["required"]
    assert (
        schemas["SpacePatch"]["properties"]["session_summary_enabled"]["type"]
        == "boolean"
    )
    assert "session_summary_enabled" in schemas["SpaceResponse"]["required"]
    assert "session_summary_enabled" not in schemas["SpaceName"]["properties"]
    validation = recall["responses"]["422"]["content"]["application/problem+json"]
    assert set(validation["schema"]["properties"]["errors"]["items"]["properties"]) == {
        "location",
        "path",
        "code",
    }
    remember = spec["paths"]["/v1/spaces/{space_id}/remember"]["post"]
    assert any(
        item["name"] == "Idempotency-Key"
        and item["in"] == "header"
        and item["required"]
        for item in remember["parameters"]
    )
    accepted = remember["responses"]["202"]
    assert "Location" in accepted["headers"]
    assert "application/json" in accepted["content"]
    purge = spec["paths"]["/v1/spaces/{space_id}/purge"]["post"]
    assert any(
        item["name"] == "Idempotency-Key"
        and item["in"] == "header"
        and item["required"]
        for item in purge["parameters"]
    )
    for operation in (
        purge,
        spec["paths"]["/v1/spaces/{space_id}"]["delete"],
        spec["paths"]["/v1/spaces/{space_id}/sessions/{session_id}"]["delete"],
        spec["paths"]["/v1/spaces/{space_id}/facts/{fact_id}"]["delete"],
    ):
        assert "requestBody" not in operation
        assert "content" not in operation["responses"]["204"]
    for path in ("/v1/spaces", "/v1/spaces/{space_id}/sessions"):
        responses = spec["paths"][path]["post"]["responses"]
        created = responses["201"]
        assert "Location" in created["headers"]
        assert "application/json" in created["content"]
        assert "application/problem+json" in responses["413"]["content"]


@pytest.mark.anyio
async def test_request_errors_do_not_echo_input(client: AsyncClient) -> None:
    """拒绝非法 JSON、媒体类型和过大的声明长度。"""
    response = await client.post(
        "/v1/spaces",
        headers={"Content-Type": "application/json"},
        content=b"{synthetic",
    )
    _assert_problem(response, 400, "invalid_json")
    assert "errors" not in response.json()
    assert "synthetic" not in response.text

    response = await client.post("/v1/spaces", content=b'{"name":"synthetic"}')
    _assert_problem(response, 415, "unsupported_media_type")
    _assert_problem(
        await client.post("/v1/spaces", content=b" " * 65), 413, "request_too_large"
    )
    _assert_problem(
        await client.get("/v1/spaces", headers={"Content-Length": "-1"}),
        400,
        "invalid_content_length",
    )
    _assert_problem(
        await client.get("/v1/spaces", headers={"Content-Length": "65"}),
        413,
        "request_too_large",
    )

    async def oversize_body() -> AsyncIterator[bytes]:
        yield b" " * 33
        yield b" " * 32

    _assert_problem(
        await client.post(
            "/v1/spaces",
            headers={"Content-Type": "application/json"},
            content=oversize_body(),
        ),
        413,
        "request_too_large",
    )


@pytest.mark.anyio
async def test_unexpected_errors_keep_exception_messages_out_of_uvicorn_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = create_app(Settings(RuntimeSettings("dbname=unused")))
    store = AsyncMock()
    store.create_space.side_effect = RuntimeError("synthetic internal detail")
    app.dependency_overrides[authenticated_owner] = lambda: "synthetic-owner"
    app.dependency_overrides[authorized_storage] = lambda: store

    @app.get("/v1/synthetic-stream")
    async def stream() -> StreamingResponse:
        async def broken_body() -> AsyncIterator[bytes]:
            yield b"synthetic prefix"
            raise RuntimeError("synthetic stream detail")

        return StreamingResponse(broken_body())

    server = Server(
        Config(
            app,
            http="h11",
            lifespan="off",
            access_log=False,
            log_config=None,
            timeout_graceful_shutdown=2,
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5
            ) as client:
                response = await client.post("/v1/spaces", json={"name": "合成空间"})
                async with client.stream("GET", "/v1/synthetic-stream") as started:
                    assert started.status_code == 200
                    assert started.headers["x-request-id"]
                    with pytest.raises(RemoteProtocolError):
                        await started.aread()
        finally:
            server.should_exit = True
            await serving

    _assert_problem(response, 500, "internal_error")
    assert response.json()["detail"] == "服务处理请求时发生错误。"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-request-id"] in caplog.text
    assert started.headers["x-request-id"] in caplog.text
    assert "RuntimeError" in caplog.text
    assert any(
        record.name == "uvicorn.error" and record.exc_info is not None
        for record in caplog.records
    )
    assert "synthetic internal detail" not in caplog.text
    assert "synthetic stream detail" not in caplog.text


@pytest.mark.anyio
async def test_resource_locations_and_injected_dependencies() -> None:
    now = datetime(2020, 1, 1, tzinfo=UTC)
    clock = FakeClock(at=now.timestamp())
    app = create_app(Settings(RuntimeSettings("dbname=unused")), clock=clock)
    store = FakeStorage()
    operations = AsyncMock(spec=OperationAccess)
    read_profile = AsyncMock()
    submit_refresh = AsyncMock(return_value="queued")
    owner = "synthetic-owner"
    app.dependency_overrides[authenticated_owner] = lambda: owner
    app.dependency_overrides[authorized_storage] = lambda: store
    app.dependency_overrides[operation_access] = lambda: operations
    app.dependency_overrides[profile_reader] = lambda: read_profile
    app.dependency_overrides[profile_refresh_submitter] = lambda: submit_refresh

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/spaces", json={"name": "合成空间"})
        assert created.status_code == 201
        assert created.json()["created_at"] == "2020-01-01T00:00:00Z"
        space_id = SpaceId(created.json()["space_id"])
        space_path = created.headers["location"]
        assert space_path == f"/v1/spaces/{space_id.value}"
        assert (await client.get(space_path)).json() == created.json()

        session = await client.post(f"{space_path}/sessions")
        assert session.status_code == 201
        session_id = SessionId(session.json()["session_id"])
        session_path = session.headers["location"]
        assert session_path == f"{space_path}/sessions/{session_id.value}"
        assert (await client.get(session_path)).json() == session.json()

        operation = Operation(
            operation_id="e" * 32,
            session_id=session_id,
            status="queued",
            attempts=0,
            created_at=now,
            updated_at=now,
            next_retry_at=None,
            message_ids=None,
            fact_change_count=None,
            error_code=None,
            error_stage=None,
        )
        operations.submit.return_value = operation
        operations.get.return_value = operation
        operations.list.return_value = ((1, operation),)
        operations.list_fact_changes.return_value = (operation, ())
        accepted = await client.post(
            f"{space_path}/remember",
            headers={"Idempotency-Key": "synthetic-key"},
            json={"messages": [{"role": "user", "content": "合成原文"}]},
        )
        assert accepted.status_code == 202
        operation_path = accepted.headers["location"]
        assert operation_path == f"{space_path}/operations/{operation.operation_id}"
        assert (await client.get(operation_path)).json() == accepted.json()
        listed = await client.get(f"{space_path}/operations")
        assert listed.json()["items"][0]["operation_id"] == operation.operation_id
        changes = await client.get(f"{operation_path}/fact-changes")
        assert changes.json() == {"items": [], "next_cursor": None, "status": "queued"}

        evidence_id = FactId("d" * 32)
        profile = Profile(
            space_id,
            {
                "basic": (ProfileEntry("合成画像", (evidence_id,)),),
                "communication_preferences": (),
                "preferences": (),
                "constraints": (),
            },
            now.timestamp(),
        )
        read_profile.return_value = (
            profile,
            ProfileRefreshState("queued", now + timedelta(seconds=30)),
        )
        refresh = await client.post(f"{space_path}/profile/refresh")
        assert refresh.status_code == 202
        assert refresh.json() == {"refresh_status": "queued"}
        assert refresh.headers["location"] == f"{space_path}/profile"
        view = await client.get(refresh.headers["location"])
        assert view.status_code == 200
        assert view.json()["profile"]["basic"] == [
            {"text": "合成画像", "fact_ids": [evidence_id.value]}
        ]
        assert view.json()["next_retry_at"] == "2020-01-01T00:00:30Z"

    operations.get.assert_awaited_once_with(owner, space_id, operation.operation_id)
    read_profile.assert_awaited_once_with(owner, space_id, clock=clock)
    submit_refresh.assert_awaited_once_with(owner, space_id, configured=False)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "status", "code"),
    (
        (IdempotencyConflict, 409, "idempotency_conflict"),
        (QueueFull, 503, "remember_queue_full"),
        (WriteModelsUnavailable, 503, "write_models_unavailable"),
    ),
)
async def test_remember_maps_submission_failures(
    failure: type[Exception], status: int, code: str
) -> None:
    app = create_app(Settings(RuntimeSettings("dbname=unused")))
    operations = AsyncMock(spec=OperationAccess)
    operations.submit.side_effect = failure
    operations.get.side_effect = OperationNotFound
    app.dependency_overrides[authenticated_owner] = lambda: "synthetic-owner"
    app.dependency_overrides[operation_access] = lambda: operations
    space_path = f"/v1/spaces/{'a' * 32}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"{space_path}/remember",
            headers={"Idempotency-Key": "synthetic-key"},
            json={"messages": [{"role": "user", "content": "合成原文"}]},
        )
        _assert_problem(response, status, code)
        _assert_problem(
            await client.get(f"{space_path}/operations/{'c' * 32}"),
            404,
            "operation_not_found",
        )


@pytest.mark.anyio
async def test_validation_reports_safe_field_locations() -> None:
    """嵌套、列表元素和查询参数错误可定位，额外字段名和请求值不回显。"""
    app = create_app(Settings(RuntimeSettings("dbname=unused")))
    app.dependency_overrides[authenticated_owner] = lambda: "synthetic-owner"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/v1/spaces/{'a' * 32}/recall",
            json={
                "query": "synthetic-query",
                "top_k": 101,
                "prefer_recent": "synthetic-boolean",
                "track_usage": "synthetic-boolean",
                "graph": {
                    "max_hops": 5,
                    "origin_entity_ids": [" ", "valid"],
                    "synthetic-extra": "synthetic-value",
                },
            },
        )
        _assert_problem(response, 422, "invalid_request")
        assert "synthetic-" not in response.text
        assert {
            (error["location"], error["path"], error["code"])
            for error in response.json()["errors"]
        } == {
            ("body", "/top_k", "out_of_range"),
            ("body", "/prefer_recent", "invalid_value"),
            ("body", "/track_usage", "invalid_value"),
            ("body", "/graph/max_hops", "out_of_range"),
            ("body", "/graph/origin_entity_ids/0", "invalid_value"),
            ("body", "/graph", "unknown_field"),
        }
        response = await client.get("/v1/spaces", params={"limit": 0})
        _assert_problem(response, 422, "invalid_request")
        assert response.json()["errors"] == [
            {"location": "query", "path": "/limit", "code": "out_of_range"}
        ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "body", "pointer"),
    (
        ("POST", "/v1/spaces", rb'{"name":"\ud800"}', "/name"),
        ("PATCH", f"/v1/spaces/{'a' * 32}", rb'{"name":"\ud800"}', "/name"),
        ("POST", f"/v1/spaces/{'a' * 32}/recall", rb'{"query":"\ud800"}', "/query"),
        (
            "POST",
            f"/v1/spaces/{'a' * 32}/recall",
            rb'{"query":"valid","graph":{"predicates":["\ud800"]}}',
            "/graph/predicates/0",
        ),
        (
            "POST",
            f"/v1/spaces/{'a' * 32}/remember",
            rb'{"messages":[{"role":"user","content":"\ud800"}]}',
            "/messages/0/content",
        ),
    ),
)
async def test_http_text_rejects_unpaired_surrogates(
    method: str, path: str, body: bytes, pointer: str
) -> None:
    """JSON 解码后无法表示为 UTF-8 的文本在 HTTP 装配层统一失败。"""
    app = create_app(Settings(RuntimeSettings("dbname=unused")))
    app.dependency_overrides[operation_access] = lambda: AsyncMock()
    app.dependency_overrides[authenticated_owner] = lambda: "synthetic-owner"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.request(
            method,
            path,
            content=body,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": "synthetic",
            },
        )
    _assert_problem(response, 422, "invalid_request")
    assert response.json()["errors"] == [
        {"location": "body", "path": pointer, "code": "invalid_value"}
    ]


@pytest.mark.anyio
async def test_answer_stream_closes_when_client_disconnects_during_send() -> None:
    """客户端断开时，应在发送任务退出前完成流清理。"""
    sending = asyncio.Event()
    closed = False

    async def events() -> AsyncGenerator[str, None]:
        nonlocal closed
        try:
            yield "event: delta\ndata: {}\n\n"
        finally:
            await asyncio.sleep(0)
            closed = True

    async def receive() -> ASGIMessage:
        await sending.wait()
        return {"type": "http.disconnect"}

    async def send(message: ASGIMessage) -> None:
        if message["type"] == "http.response.body":
            sending.set()
            await asyncio.Event().wait()

    response = _AnswerStreamingResponse(events())
    await asyncio.wait_for(
        response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send),
        timeout=2,
    )
    assert closed


@pytest.fixture
async def recall_app() -> tuple[FastAPI, FakeStorage, Space]:
    return await _create_recall_app(with_plan=False)


async def _create_recall_app(*, with_plan: bool) -> tuple[FastAPI, FakeStorage, Space]:
    storage = FakeStorage()
    space = Space(
        SpaceId("a" * 32),
        "owner",
        "合成空间",
        10.0,
        memory_decay=True,
        timezone="Asia/Shanghai",
    )
    await storage.create_space(space)
    subject = Entity(space.id, "用户")

    def day(n: int) -> TemporalValue:
        return TemporalValue.from_calendar(
            datetime(2026, 6, n), TimePrecision.DAY, ZoneInfo(space.timezone)
        )

    facts = tuple(
        Fact(
            kind=FactKind.PLAN if with_plan else FactKind.STATE,
            schedule=Schedule(start=day(20), end=day(22), deadline=day(25))
            if with_plan
            else None,
            id=FactId(key * 32),
            space_id=space.id,
            subject=EntityRef(subject.id),
            predicate=Predicate("偏好"),
            object=LiteralValue(key),
            text="合成档案".ljust(6000, key),
            valid_at=day(1) if with_plan else None,
            invalid_at=day(26) if with_plan else None,
            created_at=10.0,
            expired_at=10.0 if with_plan else None,
            source=Source.MANUAL,
            provenance=(),
            labels=(),
            sensitive=False,
        )
        for key in "abc"
    )
    async with storage.session(space.id, write=True) as writer:
        await writer.upsert_entity(subject)
        await writer.save_facts(facts, changed_at=10.0)
    app = create_app(
        Settings(RuntimeSettings("dbname=unused")), clock=FakeClock(at=20.0)
    )
    app.dependency_overrides[authorized_storage] = lambda: storage
    app.state.date_parser = FakeDateParser()
    app.state.embedder = FakeEmbedder()
    app.state.recall_usage = AsyncMock()
    return app, storage, space


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "version", "disconnect"),
    [
        ("recall", "2.3", None),
        ("recall", "2.3", "before"),
        ("answer", "2.3", None),
        ("answer", "2.3", "before"),
        ("answer", "2.3", "first_frame"),
        ("recall", "2.4", None),
        ("recall", "2.4", "error"),
        ("answer", "2.4", None),
        ("answer", "2.4", "error"),
    ],
)
async def test_usage_requires_sent_evidence(
    recall_app: tuple[FastAPI, FakeStorage, Space],
    endpoint: str,
    version: str,
    disconnect: str | None,
) -> None:
    """覆盖静默断连、发送异常，以及首帧成功后模型失败。"""
    app, _, space = recall_app
    submit = app.state.recall_usage.submit
    app.state.llm = MagicMock()
    app.state.llm.stream_complete.side_effect = TimeoutError
    bodies: list[bytes] = []
    body = json.dumps({"query": "合成档案"}).encode()
    disconnected = asyncio.Event()
    if disconnect == "before":
        disconnected.set()

    async def receive() -> ASGIMessage:
        nonlocal body
        if body:
            payload, body = body, b""
            return {"type": "http.request", "body": payload}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: ASGIMessage) -> None:
        # Uvicorn 的 ASGI 2.3 实现会静默丢弃断连后的发送。
        if message["type"] != "http.response.body":
            return
        if disconnect == "first_frame":
            disconnected.set()
        if disconnected.is_set():
            return
        if not bodies:
            submit.assert_not_called()
            if disconnect == "error":
                raise OSError("synthetic disconnect")
        else:
            submit.assert_awaited_once()
        bodies.append(message["body"])

    scope = {
        "type": "http",
        "asgi": {"spec_version": version},
        "method": "POST",
        "path": f"/v1/spaces/{space.id.value}/{endpoint}",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    if disconnect in ("before", "first_frame"):
        await app(scope, receive, send)
        submit.assert_not_called()
        app.state.llm.stream_complete.assert_not_called()
    elif disconnect == "error":
        with pytest.raises(RuntimeError, match="HTTP response interrupted"):
            await app(scope, receive, send)
        submit.assert_not_called()
    else:
        await app(scope, receive, send)
        submit.assert_awaited_once()
        if endpoint == "answer":
            assert b"model_failed" in bodies[1]


def _recall_call(
    app: FastAPI, storage: FakeStorage, space: Space
) -> AuthorizedMcpRequest:
    return AuthorizedMcpRequest(
        request=Request({"type": "http", "app": app}),
        owner_id="owner",
        space_id=space.id,
        storage=MagicMock(wraps=storage),
        operations=MagicMock(),
        tools=frozenset({"recall", "get_fact"}),
        instructions=None,
        timezone=space.timezone,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("degraded", [False, True])
async def test_only_context_endpoints_clip_fact_prefix(
    recall_app: tuple[FastAPI, FakeStorage, Space], degraded: bool
) -> None:
    """HTTP、问答和 MCP 共享降级原因，只有上下文入口裁剪证据。"""
    app, storage, space = recall_app
    if degraded:
        app.state.embedder.embed = AsyncMock(side_effect=TimeoutError)
        app.state.date_parser.parse = AsyncMock(side_effect=DateParserUnavailable)
    path = f"/v1/spaces/{space.id.value}"
    query = {"query": "合成档案", "include_source_messages": True}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        all_facts = (await client.post(f"{path}/recall", json=query)).json()
        answer = await client.post(f"{path}/answer", json=query)
    assert all_facts["degraded_reasons"] == (
        ["embedding_timeout", "date_parser_unavailable"] if degraded else []
    )
    assert len(all_facts["evidence"]) == 3 and not all_facts["truncated"]
    expected = all_facts | {"evidence": all_facts["evidence"][:2], "truncated": True}
    assert json.loads(answer.text.splitlines()[1].removeprefix("data: ")) == expected
    call = _recall_call(app, storage, space)
    mcp = await _recall(call, RecallInput.model_validate(query))
    assert mcp.model_dump(mode="json") == expected
    assert app.state.recall_usage.submit.await_count == (0 if degraded else 2)


@pytest.mark.anyio
async def test_recall_temporal_serialization_across_endpoints() -> None:
    """HTTP 和 SSE 保留 UTC，MCP 召回及详情按空间时区展示同一计划。"""
    app, storage, space = await _create_recall_app(with_plan=True)
    path = f"/v1/spaces/{space.id.value}"
    query = {"query": "合成档案", "include_source_messages": True}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        all_facts = (await client.post(f"{path}/recall", json=query)).json()
        answer = await client.post(f"{path}/answer", json=query)
    assert "space_timezone" not in all_facts
    evidence = all_facts["evidence"][:2]
    assert len(evidence) == 2
    streamed = json.loads(answer.text.splitlines()[1].removeprefix("data: "))
    assert streamed["evidence"] == evidence

    call = _recall_call(app, storage, space)
    mcp = await _recall(call, RecallInput.model_validate(query))
    for item, local in zip(
        evidence, mcp.model_dump(mode="json")["evidence"], strict=True
    ):
        assert local["fact_id"] == item["fact_id"]
        detail = (await _get_fact(call, FactInput(fact_id=item["fact_id"]))).model_dump(
            mode="json"
        )
        for field, n in (
            ("valid_at", 1),
            ("invalid_at", 26),
            ("start", 20),
            ("end", 22),
            ("deadline", 25),
        ):
            scheduled = field in {"start", "end", "deadline"}
            utc = datetime(2026, 6, n, tzinfo=UTC) - timedelta(hours=8)
            assert (item["schedule"] if scheduled else item)[field] == {
                "value": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "precision": "DAY",
            }
            expected = {
                "value": f"2026-06-{n:02d}T00:00:00+08:00",
                "precision": "DAY",
            }
            for response in (local, detail):
                assert (response["schedule"] if scheduled else response)[
                    field
                ] == expected


@pytest.mark.anyio
async def test_graph_query_contract() -> None:
    """查询边界与实体关系的有效时间使用相同参考时刻。"""
    space = Space(SpaceId("a" * 32), "synthetic-owner", "关系", 1.0)
    storage = FakeStorage()
    await storage.create_space(space)
    subject, target = Entity(space.id, "甲"), Entity(space.id, "乙")
    relation = Fact(
        kind=FactKind.STATE,
        id=FactId("b" * 32),
        space_id=space.id,
        subject=EntityRef(subject.id),
        predicate=Predicate("认识"),
        object=EntityRef(target.id),
        text="甲认识乙",
        valid_at=TemporalValue(10.0, TimePrecision.SECOND),
        invalid_at=None,
        created_at=10.0,
        expired_at=None,
        provenance=(),
        labels=(),
        sensitive=False,
        source=Source.MANUAL,
    )
    async with storage.session(space.id, write=True) as writer:
        await writer.upsert_entity(subject)
        await writer.upsert_entity(target)
        await writer.save_facts(
            (
                relation,
                replace(
                    relation,
                    id=FactId("c" * 32),
                    valid_at=None,
                    invalid_at=TemporalValue(10.0, TimePrecision.SECOND),
                    expired_at=10.0,
                ),
            ),
            changed_at=10.0,
        )
    app = create_app(
        Settings(RuntimeSettings("dbname=unused")), clock=FakeClock(at=10.0)
    )
    app.dependency_overrides[authorized_storage] = lambda: storage
    path = f"/v1/spaces/{space.id.value}/graph"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for invalid in (
            "limit=0",
            "limit=501",
            "entity_types=unknown",
            "state=other",
            "other=1",
            "q=%20",
            "q=" + "x" * 257,
            "include_sensitive=bad",
        ):
            assert (await client.get(f"{path}?{invalid}")).status_code == 422
        assert (await client.get(path)).json()["edges"][0]["status"] == "current"
        history = (await client.get(path + "?state=history")).json()
        assert [e["status"] for e in history["edges"]] == ["history"]
        assert history["evaluated_at"] == "1970-01-01T00:00:10Z"


@pytest.mark.anyio
async def test_pre_epoch_times_round_trip_over_http() -> None:
    """读取资源和续页时保留事实与原文的早期日期。"""
    start = datetime(1965, 1, 1, tzinfo=UTC)
    end = datetime(1965, 1, 2, tzinfo=UTC)
    space = Space(SpaceId("a" * 32), "synthetic-owner", "旧空间", start.timestamp())
    session_id = SessionId("b" * 32)
    source = Message(
        MessageId("c" * 32),
        space.id,
        session_id,
        Role.USER,
        "档案中记录了旧格式",
        start.timestamp(),
        start.timestamp(),
    )
    subject = Entity(space.id, "旧档案")
    fact = Fact(
        kind=FactKind.STATE,
        id=FactId("d" * 32),
        space_id=space.id,
        subject=EntityRef(subject.id),
        predicate=Predicate("使用"),
        object=LiteralValue("旧格式"),
        text="旧档案使用旧格式",
        valid_at=TemporalValue(start.timestamp(), TimePrecision.SECOND),
        invalid_at=TemporalValue(end.timestamp(), TimePrecision.SECOND),
        created_at=end.timestamp(),
        expired_at=end.timestamp(),
        provenance=(source.id,),
        labels=(),
        sensitive=False,
        source=Source.EXTRACTED,
    )
    other = replace(fact, id=FactId("e" * 32), created_at=start.timestamp())
    storage = FakeStorage()
    await storage.create_space(space)
    async with storage.session(space.id, write=True) as writer:
        await writer.register_session(session_id)
        await writer.append_messages((source,))
        await writer.upsert_entity(subject)
        await writer.save_facts((fact, other), changed_at=end.timestamp())

    clock = FakeClock(at=end.timestamp())
    app = create_app(Settings(RuntimeSettings("dbname=unused")), clock=clock)
    app.dependency_overrides[authorized_storage] = lambda: storage
    app.state.date_parser = FakeDateParser()
    app.state.embedder = FakeEmbedder()
    path = f"/v1/spaces/{space.id.value}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(path)
        assert response.status_code == 200
        assert response.json()["created_at"] == "1965-01-01T00:00:00Z"
        sessions = (await client.get(f"{path}/sessions")).json()["items"]
        session = await client.get(f"{path}/sessions/{sessions[0]['session_id']}")
        assert session.json()["session_id"] == session_id.value

        filters: dict[str, str | int] = {"state": "all", "limit": 1}
        first = await client.get(f"{path}/facts", params=filters)
        assert first.status_code == 200
        assert first.json()["evaluated_at"] == "1965-01-02T00:00:00Z"
        item = first.json()["items"][0]
        assert item["fact_id"] == fact.id.value
        assert item["valid_at"] == {
            "value": "1965-01-01T00:00:00Z",
            "precision": "SECOND",
        }
        assert (
            item["invalid_at"]["value"]
            == item["created_at"]
            == item["expired_at"]
            == ("1965-01-02T00:00:00Z")
        )
        cursor = first.json()["next_cursor"]
        assert cursor
        clock.at += 86_400
        second = await client.get(f"{path}/facts", params={**filters, "cursor": cursor})
        assert second.json()["evaluated_at"] == first.json()["evaluated_at"]
        assert second.json()["items"][0]["fact_id"] == other.id.value
        as_of = "1965-01-01T12:00:00Z"
        as_of_page = await client.get(f"{path}/facts", params={"as_of": as_of})
        assert as_of_page.status_code == 200
        assert as_of_page.json()["evaluated_at"] == as_of
        detail = await client.get(f"{path}/facts/{item['fact_id']}")
        assert detail.json() == item
        original = await client.get(f"{path}/messages/{item['source_message_ids'][0]}")
        assert original.json()["message_id"] == source.id.value
        assert original.json()["created_at"] == "1965-01-01T00:00:00Z"

        recalled = await client.post(
            f"{path}/recall",
            json={"query": "旧档案", "reference_time": as_of},
        )
        assert recalled.status_code == 200
        evidence = recalled.json()["evidence"]
        assert {entry["fact_id"] for entry in evidence} == {
            fact.id.value,
            other.id.value,
        }
        assert all(entry["valid_at"] == item["valid_at"] for entry in evidence)
        assert recalled.json()["source_messages"] is None
        options = {
            "query": "旧档案",
            "reference_time": as_of,
            "track_usage": False,
            "include_source_messages": True,
        }
        for endpoint in ("recall", "answer"):
            for fields in (
                {"source_top_k": 3},
                {"include_source_messages": False, "source_top_k": 5},
            ):
                rejected = await client.post(
                    f"{path}/{endpoint}", json={"query": "旧档案", **fields}
                )
                _assert_problem(rejected, 422, "invalid_request")
            accepted = await client.post(
                f"{path}/{endpoint}", json=options | {"top_k": 1, "source_top_k": 100}
            )
            assert accepted.status_code == 200, accepted.text

        expanded = await client.post(f"{path}/recall", json=options)
        assert expanded.json()["source_messages"] == [original.json()]
        assert expanded.json()["evidence"] == evidence
        for invalid in (
            {"source_top_k": 0},
            {"source_top_k": 101},
            {"max_source_chars": 8000},
            {"max_evidence_chars": 600},
            {"source_top_k": True},
            {"include_source_messages": "true"},
        ):
            for endpoint in ("recall", "answer"):
                assert (
                    await client.post(f"{path}/{endpoint}", json=options | invalid)
                ).status_code == 422

        answered = await client.post(
            f"{path}/answer",
            json=options,
        )
        assert answered.status_code == 200
        assert answered.headers["content-type"].startswith("text/event-stream")
        assert answered.headers["x-accel-buffering"] == "no"
        frames = [
            block.splitlines()
            for block in answered.text.strip().split("\n\n")
            if block.strip()
        ]
        assert frames[0][0] == "event: evidence"
        assert json.loads(frames[0][1].removeprefix("data: ")) == expanded.json()
        assert frames[-1][0] == "event: done"
        assert '"answer_status":"model_not_configured"' in frames[-1][1]


@pytest.mark.anyio
async def test_list_facts_query_filter_validation_and_cursor_scope() -> None:
    """事实列表支持 q 子串筛选，校验边界并将 q 绑定到分页游标。"""
    storage = FakeStorage()
    space = Space(SpaceId("b" * 32), "owner", "检索空间", 10.0)
    await storage.create_space(space)
    subject = Entity(space.id, "用户")

    def make_fact(fact_id: str, obj: str, text: str, created_at: float) -> Fact:
        return Fact(
            kind=FactKind.STATE,
            id=FactId(fact_id),
            space_id=space.id,
            subject=EntityRef(subject.id),
            predicate=Predicate("偏好"),
            object=LiteralValue(obj),
            text=text,
            valid_at=None,
            invalid_at=None,
            created_at=created_at,
            expired_at=None,
            source=Source.MANUAL,
            provenance=(),
            labels=(),
            sensitive=False,
        )

    first = make_fact(
        "1" * 32, "100%_Python\\Async", "喜欢 100%_Python\\Async 开发", 30.0
    )
    second = make_fact("2" * 32, "Python", "也在用 python 写脚本", 20.0)
    other = make_fact("3" * 32, "Rust", "学习 Rust 语言", 10.0)
    async with storage.session(space.id, write=True) as writer:
        await writer.upsert_entity(subject)
        await writer.save_facts((first, second, other), changed_at=30.0)

    app = create_app(
        Settings(RuntimeSettings("dbname=unused")), clock=FakeClock(at=30.0)
    )
    app.dependency_overrides[authorized_storage] = lambda: storage
    url = f"/v1/spaces/{space.id.value}/facts"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        page1 = await client.get(url, params={"q": "  PYTHON  ", "limit": 1})
        assert page1.status_code == 200
        assert [item["fact_id"] for item in page1.json()["items"]] == [first.id.value]
        cursor = page1.json()["next_cursor"]
        assert cursor

        page2 = await client.get(
            url, params={"q": "PYTHON", "cursor": cursor, "limit": 1}
        )
        assert page2.status_code == 200
        assert [item["fact_id"] for item in page2.json()["items"]] == [second.id.value]
        assert page2.json()["next_cursor"] is None

        mismatched = await client.get(
            url, params={"q": "rust", "cursor": cursor, "limit": 1}
        )
        _assert_problem(mismatched, 422, "invalid_cursor")

        dropped_q = await client.get(url, params={"cursor": cursor, "limit": 1})
        _assert_problem(dropped_q, 422, "invalid_cursor")

        for invalid_q in ("", "   ", "a" * 257, "python\x00"):
            invalid = await client.get(url, params={"q": invalid_q})
            _assert_problem(invalid, 422, "invalid_request")


@pytest.mark.anyio
async def test_list_timeline_orders_dated_facts_groups_superseded_and_isolates_sensitive() -> (
    None
):
    """时间线仅返回带发生时间的主轴事实，收拢多代替换链并隔离敏感节点。"""
    from mnemotrace.ports.storage import CutoffTrigger

    storage = FakeStorage()
    space = Space(SpaceId("c" * 32), "owner", "时间线空间", 10.0)
    await storage.create_space(space)
    subject = Entity(space.id, "用户")

    def make_fact(
        fact_id: str,
        obj: str,
        text: str,
        *,
        valid_at: float | None,
        invalid_at: float | None = None,
        created_at: float = 100.0,
        sensitive: bool = False,
    ) -> Fact:
        return Fact(
            kind=FactKind.STATE,
            id=FactId(fact_id),
            space_id=space.id,
            subject=EntityRef(subject.id),
            predicate=Predicate("居住地"),
            object=LiteralValue(obj),
            text=text,
            valid_at=TemporalValue(valid_at, TimePrecision.SECOND)
            if valid_at is not None
            else None,
            invalid_at=TemporalValue(invalid_at, TimePrecision.SECOND)
            if invalid_at is not None
            else None,
            created_at=created_at,
            expired_at=created_at if invalid_at is not None else None,
            source=Source.MANUAL,
            provenance=(),
            labels=(),
            sensitive=sensitive,
        )

    old_beijing = make_fact(
        "1" * 32, "北京", "住在北京", valid_at=1000.0, created_at=10.0
    )
    mid_hangzhou = make_fact(
        "2" * 32, "杭州", "住在杭州", valid_at=2000.0, created_at=20.0
    )
    new_shanghai = make_fact(
        "3" * 32, "上海", "住在上海", valid_at=3000.0, created_at=30.0
    )
    expired_trip = make_fact(
        "4" * 32,
        "川西",
        "国庆川西自驾",
        valid_at=1500.0,
        invalid_at=1600.0,
        created_at=15.0,
    )
    undated = make_fact(
        "5" * 32, "美式", "喜欢喝美式咖啡", valid_at=None, created_at=40.0
    )
    secret_old = make_fact(
        "6" * 32,
        "敏感旧",
        "敏感旧记录",
        valid_at=2500.0,
        created_at=25.0,
        sensitive=True,
    )
    public_after_secret = make_fact(
        "7" * 32, "公开新", "公开新记录", valid_at=2600.0, created_at=26.0
    )

    async with storage.session(space.id, write=True) as writer:
        await writer.upsert_entity(subject)
        await writer.save_facts(
            (
                old_beijing,
                mid_hangzhou,
                new_shanghai,
                expired_trip,
                undated,
                secret_old,
                public_after_secret,
            ),
            changed_at=40.0,
        )
        await writer.save_facts(
            (
                replace(
                    old_beijing,
                    invalid_at=TemporalValue(2000.0, TimePrecision.SECOND),
                    expired_at=50.0,
                ),
            ),
            changed_at=50.0,
            cutoff_triggers={
                old_beijing.id: (
                    CutoffTrigger(
                        mid_hangzhou.id, TemporalValue(2000.0, TimePrecision.SECOND), ()
                    ),
                )
            },
        )
        await writer.save_facts(
            (
                replace(
                    mid_hangzhou,
                    invalid_at=TemporalValue(3000.0, TimePrecision.SECOND),
                    expired_at=60.0,
                ),
            ),
            changed_at=60.0,
            cutoff_triggers={
                mid_hangzhou.id: (
                    CutoffTrigger(
                        new_shanghai.id, TemporalValue(3000.0, TimePrecision.SECOND), ()
                    ),
                )
            },
        )
        await writer.save_facts(
            (
                replace(
                    secret_old,
                    invalid_at=TemporalValue(2600.0, TimePrecision.SECOND),
                    expired_at=70.0,
                ),
            ),
            changed_at=70.0,
            cutoff_triggers={
                secret_old.id: (
                    CutoffTrigger(
                        public_after_secret.id,
                        TemporalValue(2600.0, TimePrecision.SECOND),
                        (),
                    ),
                )
            },
        )

    clock = FakeClock(at=2800.0)
    app = create_app(Settings(RuntimeSettings("dbname=unused")), clock=clock)
    app.dependency_overrides[authorized_storage] = lambda: storage
    url = f"/v1/spaces/{space.id.value}/timeline"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        page1 = await client.get(url, params={"limit": 2})
        assert page1.status_code == 200
        body1 = page1.json()
        assert [item["fact"]["fact_id"] for item in body1["items"]] == [
            new_shanghai.id.value,
            public_after_secret.id.value,
        ]
        assert [old["fact_id"] for old in body1["items"][0]["superseded"]] == [
            mid_hangzhou.id.value,
            old_beijing.id.value,
        ]
        # 敏感旧记录在 include_sensitive=false 时必须被隐藏。
        assert body1["items"][1]["superseded"] == []
        cursor = body1["next_cursor"]
        assert cursor

        clock.at += 1000.0
        page2 = await client.get(url, params={"cursor": cursor, "limit": 2})
        assert page2.status_code == 200
        body2 = page2.json()
        assert body2["evaluated_at"] == body1["evaluated_at"]
        # 自然过期但未被替代的独立事件保留在主轴，无 valid_at 的事实不出现。
        assert [item["fact"]["fact_id"] for item in body2["items"]] == [
            expired_trip.id.value
        ]
        assert body2["next_cursor"] is None

        # 切换 include_sensitive 复用旧游标返回 422 invalid_cursor。
        mismatched = await client.get(
            url, params={"cursor": cursor, "include_sensitive": "true"}
        )
        _assert_problem(mismatched, 422, "invalid_cursor")

        # 显式 include_sensitive=true 时可展开敏感旧记录。
        with_sensitive = await client.get(url, params={"include_sensitive": "true"})
        assert with_sensitive.status_code == 200
        by_id = {
            item["fact"]["fact_id"]: item for item in with_sensitive.json()["items"]
        }
        assert [
            old["fact_id"] for old in by_id[public_after_secret.id.value]["superseded"]
        ] == [secret_old.id.value]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("zone", "boundary_month"), [("UTC", "2026-03"), ("Asia/Shanghai", "2026-04")]
)
async def test_list_timeline_supports_bidirectional_paging_jump_and_timezone(
    zone: str, boundary_month: str
) -> None:
    """时间线按空间时区归组月份，支持时间点跳转、向上续页及参数互斥校验。"""
    clock = FakeClock(at=1_780_000_000.0)
    storage = FakeStorage(clock=clock)
    space = Space(SpaceId("a" * 32), "owner", "时区时间线", clock.now(), timezone=zone)
    await storage.create_space(space)
    subject = Entity(space.id, "用户")
    t_june = datetime(2026, 6, 10, 12, 0, tzinfo=UTC).timestamp()
    # UTC 下属于 2026-03，东八区（Asia/Shanghai）下属于 2026-04。
    t_boundary = datetime(2026, 3, 31, 20, 0, tzinfo=UTC).timestamp()
    t_nov = datetime(2025, 11, 15, 12, 0, tzinfo=UTC).timestamp()
    t_secret = datetime(2024, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    june = Fact(
        FactId("1" * 32),
        space.id,
        EntityRef(subject.id),
        Predicate("事件"),
        LiteralValue("六月"),
        "六月记录",
        FactKind.EVENT,
        TemporalValue(t_june, TimePrecision.SECOND),
        None,
        t_june,
        None,
        (),
        (),
        False,
        Source.MANUAL,
    )
    boundary = Fact(
        FactId("2" * 32),
        space.id,
        EntityRef(subject.id),
        Predicate("事件"),
        LiteralValue("跨月"),
        "跨月记录",
        FactKind.EVENT,
        TemporalValue(t_boundary, TimePrecision.SECOND),
        None,
        t_boundary,
        None,
        (),
        (),
        False,
        Source.MANUAL,
    )
    nov = Fact(
        FactId("3" * 32),
        space.id,
        EntityRef(subject.id),
        Predicate("事件"),
        LiteralValue("十一月"),
        "十一月记录",
        FactKind.EVENT,
        TemporalValue(t_nov, TimePrecision.SECOND),
        None,
        t_nov,
        None,
        (),
        (),
        False,
        Source.MANUAL,
    )
    secret = Fact(
        FactId("4" * 32),
        space.id,
        EntityRef(subject.id),
        Predicate("事件"),
        LiteralValue("敏感"),
        "敏感记录",
        FactKind.EVENT,
        TemporalValue(t_secret, TimePrecision.SECOND),
        None,
        t_secret,
        None,
        (),
        (),
        True,
        Source.MANUAL,
    )
    async with storage.session(space.id, write=True) as writer:
        await writer.upsert_entity(subject)
        tied = replace(boundary, id=FactId("5" * 32), text="同刻记录")
        await writer.save_facts((june, boundary, tied, nov, secret), changed_at=t_june)

    app = create_app(Settings(RuntimeSettings("dbname=unused")), clock=clock)
    app.dependency_overrides[authorized_storage] = lambda: storage
    url = f"/v1/spaces/{space.id.value}/timeline"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        page = await client.get(url + "/months")
        assert page.status_code == 200
        assert page.json()["months"] == ["2026-06", boundary_month, "2025-11"]
        assert "months" not in (await client.get(url)).json()

        sensitive_page = await client.get(
            url + "/months", params={"include_sensitive": "true"}
        )
        assert sensitive_page.status_code == 200
        assert sensitive_page.json()["months"] == [
            "2026-06",
            boundary_month,
            "2025-11",
            "2024-01",
        ]

        bounds = {
            "since": "2026-03-31T20:00:00Z",
            "before": "2026-06-10T12:00:00Z",
            "limit": "1",
        }
        first = (await client.get(url, params=bounds)).json()
        assert first["items"][0]["fact"]["fact_id"] == boundary.id.value
        assert first["prev_cursor"] is None
        token = first["next_cursor"]
        assert token
        changed = await client.get(
            url, params={**bounds, "cursor": token, "calendar_only": "true"}
        )
        _assert_problem(changed, 422, "invalid_cursor")
        last = (await client.get(url, params={**bounds, "cursor": token})).json()
        assert last["items"][0]["fact"]["fact_id"] == tied.id.value
        assert last["next_cursor"] is None
        assert last["prev_cursor"]
        back = (
            await client.get(url, params={**bounds, "prev_cursor": last["prev_cursor"]})
        ).json()
        assert back == first
        mismatch = await client.get(url, params={"cursor": token})
        _assert_problem(mismatch, 422, "invalid_cursor")
        for bad_params in (
            {"cursor": token, "prev_cursor": token},
            {"since": bounds["before"], "before": bounds["before"]},
            {"since": bounds["before"], "before": bounds["since"]},
        ):
            rejected = await client.get(url, params=bad_params)
            _assert_problem(rejected, 422, "invalid_request")
        invalid = await client.get(url + "/months", params={"tz": "UTC"})
        _assert_problem(invalid, 422, "invalid_request")

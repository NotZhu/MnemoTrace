"""通过真实 MCP SDK、授权空间和独立数据库验证自托管工具。"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx
import httpx2
import psycopg
import pytest
from fastapi import FastAPI
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from mnemotrace import worker
from mnemotrace.adapters.postgres.identity import issue_key
from mnemotrace.adapters.postgres.operations import (
    PostgresOperationQueue,
    PostgresOperations,
    SubmissionSettings,
)
from mnemotrace.adapters.postgres.reader import PostgresReader
from mnemotrace.adapters.postgres.storage import PostgresStorage
from mnemotrace.adapters.runtime import SystemClock, UuidGenerator
from mnemotrace.application.operations import OperationRunner
from mnemotrace.application.remember import Remember
from mnemotrace.diagnostics import session_digest
from mnemotrace.domain.ids import SessionId
from mnemotrace.ports.storage import SessionRegistration, SessionUnavailable
from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.app import create_app
from mnemotrace.server.mcp.access import AuthorizedMcpRequest
from mnemotrace.server.mcp.settings import McpSettings
from mnemotrace.server.mcp.tools import SessionDetailInput, _get_session
from mnemotrace.server.settings import Settings
from tests.ports.fakes import FakeDateParser

from ..ports.decision import FakeDecision
from ..ports.fakes import FakeEmbedder
from .conftest import PgDatabase
from .sample import SESSION, message, pool, resource_id, run, space
from .test_operations import _FACT, _Model

pytestmark = pytest.mark.postgres
_ORIGIN = "https://mcp.example.test"
_TOKEN = "synthetic-mcp-token-test-only-1234567890"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}


def _config(owner: str, *, loopback: bool = False) -> McpSettings:
    return McpSettings.from_env(
        {
            "MNEMOTRACE_MCP_MODE": "loopback" if loopback else "bearer",
            "MNEMOTRACE_MCP_OWNER_ID": owner,
            "MNEMOTRACE_MCP_ORIGIN": "http://127.0.0.1:8000" if loopback else _ORIGIN,
            "MNEMOTRACE_MCP_AUTH_TOKEN": _TOKEN,
        }
    )


@asynccontextmanager
async def _client(
    app: FastAPI, space_id: str, *, legacy: bool = False
) -> AsyncIterator[Client]:
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), headers=_HEADERS
        ) as transport,
        Client(
            streamable_http_client(f"{_ORIGIN}/mcp/{space_id}/", http_client=transport),
            mode="legacy" if legacy else "auto",
        ) as client,
    ):
        yield client


def test_mcp_list_tools_permissions_and_discovery(database: PgDatabase) -> None:
    """两个协议版本读取相同的空间策略，禁用工具无法直接调用。"""
    owner = f"MCP test {uuid4().hex}"
    with psycopg.connect(database.key_admin) as conn:
        key = issue_key(conn, owner)
        foreign = issue_key(conn, uuid4().hex)
    config = replace(
        _config(owner), enabled_tools=frozenset({"list_sessions", "get_fact"})
    )
    app = create_app(Settings(RuntimeSettings(database.runtime), mcp=config))

    async def exercise() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
            ) as http,
        ):
            space_id = key.default_space_id
            endpoint = f"/mcp/{space_id}/"
            r = await http.get(endpoint)
            assert (r.status_code, r.headers["www-authenticate"]) == (401, "Bearer")
            assert (
                await http.get(endpoint, headers=_HEADERS | {"Host": "other.test"})
            ).status_code == 421
            assert (
                await http.get(
                    endpoint, headers=_HEADERS | {"Origin": "https://other.test"}
                )
            ).status_code == 403
            assert (
                await http.get(f"/mcp/{foreign.default_space_id}/", headers=_HEADERS)
            ).status_code == 404
            r = await http.patch(
                f"/v1/spaces/{space_id}",
                headers={"Authorization": f"Bearer {key.token}"},
                json={
                    "mcp_enabled_tools": ["list_sessions", "erase_session"],
                    "mcp_instructions": "只查当前空间。",
                },
            )
            assert r.status_code == 200, r.text
            for legacy in (False, True):
                async with _client(app, space_id, legacy=legacy) as mcp:
                    assert mcp.protocol_version == (
                        "2025-11-25" if legacy else "2026-07-28"
                    )
                    assert mcp.instructions == "只查当前空间。"
                    listed = await mcp.list_tools()
                    assert [tool.name for tool in listed.tools] == ["list_sessions"]
                    assert listed.tools[0].output_schema is not None
                    assert (
                        await mcp.call_tool("list_sessions", {})
                    ).structured_content == {
                        "items": [],
                        "next_cursor": None,
                    }
                    with pytest.raises(MCPError, match="disabled tool"):
                        await mcp.call_tool("erase_session", {"session_id": "f" * 32})
                    with pytest.raises(MCPError, match="disabled tool"):
                        await mcp.call_tool("get_fact", {"fact_id": "f" * 32})
                    invalid = await mcp.call_tool("list_sessions", {"limit": "1"})
                    assert invalid.is_error and invalid.structured_content == {
                        "code": "invalid_request"
                    }

    run(exercise())


def test_mcp_loopback_mode_checks_peer_and_proxy(database: PgDatabase) -> None:
    """免认证模式只接受本机直连，并且仍使用配置账号。"""
    owner = uuid4().hex
    with psycopg.connect(database.key_admin) as conn:
        key = issue_key(conn, owner)
    config = _config(owner, loopback=True)
    with pytest.raises(ValueError, match="loopback"):
        config.validate_bind("0.0.0.0")
    app = create_app(Settings(RuntimeSettings(database.runtime), mcp=config))

    async def exercise() -> None:
        base = "http://127.0.0.1:8000"
        endpoint = f"/mcp/{key.default_space_id}/"
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                base_url=base,
            ) as direct,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 1)),
                base_url=base,
            ) as remote,
        ):
            assert (await remote.get(endpoint)).status_code == 403
            assert (
                await direct.get(endpoint, headers={"Forwarded": "for=192.0.2.1"})
            ).status_code == 403
            response = await direct.post(
                endpoint,
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200, response.text
            assert "recall" in [
                tool["name"] for tool in response.json()["result"]["tools"]
            ]

    run(exercise())


def test_mcp_write_replay_publish_recall_and_erasure(
    database: PgDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    """串起并发归组、写入、按需读取及擦除后的重放拒绝。"""
    owner = uuid4().hex
    with psycopg.connect(database.key_admin) as conn:
        key = issue_key(conn, owner)
    app = create_app(Settings(RuntimeSettings(database.runtime), mcp=_config(owner)))
    caplog.set_level(logging.INFO, logger="mnemotrace.server.mcp.transport")

    async def exercise() -> None:
        async with (
            app.router.lifespan_context(app),
            pool(database.runtime) as conn,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                headers={"Authorization": f"Bearer {key.token}"},
            ) as rest,
        ):
            app.state.date_parser = FakeDateParser()
            app.state.embedder = FakeEmbedder()
            app.state.operations = PostgresOperations(
                conn, SubmissionSettings(10, True)
            )
            runner = OperationRunner(
                PostgresOperationQueue(conn),
                lambda job: Remember(
                    decision=FakeDecision(),
                    space_id=job.space_id,
                    storage=PostgresStorage(conn, owner_id=job.owner_id),
                    llm=_Model(),
                    embedder=FakeEmbedder(),
                    clock=SystemClock(),
                    ids=UuidGenerator(),
                ),
                worker._is_transient,
            )
            async with _client(app, key.default_space_id) as mcp:
                args = {
                    "messages": [
                        {
                            "role": "user",
                            "content": _FACT,
                            "sent_at": "2025-01-01T00:00:00Z",
                        }
                    ],
                    "session_id": "synthetic-chat",
                    "idempotency_key": "write-1",
                }
                second_args = args | {
                    "messages": [{"role": "user", "content": "第二条合成消息。"}],
                    "idempotency_key": "write-2",
                }
                first, second = await asyncio.gather(
                    mcp.call_tool("remember", args),
                    mcp.call_tool("remember", second_args),
                )
                receipt, other_receipt = (
                    first.structured_content,
                    second.structured_content,
                )
                assert not first.is_error and receipt is not None, first
                assert not second.is_error and other_receipt is not None, second
                assert (
                    receipt["session_id"]
                    == other_receipt["session_id"]
                    == "synthetic-chat"
                )
                endpoint = f"/v1/spaces/{key.default_space_id}/remember"
                replay = await rest.post(
                    endpoint,
                    headers={"Idempotency-Key": "write-1"},
                    json={
                        "session_id": args["session_id"],
                        "messages": args["messages"],
                    },
                )
                assert replay.status_code == 202, replay.text
                assert replay.json()["operation_id"] == receipt["operation_id"]
                conflict = await rest.post(
                    endpoint,
                    headers={"Idempotency-Key": "write-1"},
                    json={"messages": args["messages"]},
                )
                assert conflict.status_code == 409
                assert receipt["operation_id"] != other_receipt["operation_id"]
                assert (
                    await mcp.call_tool("remember", args)
                ).structured_content == receipt
                changed = await mcp.call_tool(
                    "remember", args | {"session_id": "another"}
                )
                assert changed.structured_content == {"code": "idempotency_conflict"}
                assert await runner.run_once()
                assert await runner.run_once()
                operation = await mcp.call_tool(
                    "get_operation", {"operation_id": receipt["operation_id"]}
                )
                assert operation.structured_content is not None
                assert operation.structured_content["status"] == "succeeded"
                statuses = await mcp.call_tool(
                    "list_operations", {"status": "succeeded"}
                )
                assert statuses.structured_content is not None
                assert len(statuses.structured_content["items"]) == 2
                page = await mcp.call_tool(
                    "list_operations", {"status": "succeeded", "limit": 1}
                )
                assert not page.is_error and page.structured_content is not None
                cursor = page.structured_content["next_cursor"]
                assert isinstance(cursor, str)
                operations_url = f"/v1/spaces/{key.default_space_id}/operations"
                rest_page = await rest.get(
                    operations_url,
                    params={"status": "succeeded", "limit": 1, "cursor": cursor},
                )
                assert rest_page.status_code == 200, rest_page.text
                assert rest_page.json() == {
                    "items": statuses.structured_content["items"][1:],
                    "next_cursor": None,
                }
                rest_first = await rest.get(
                    operations_url, params={"status": "succeeded", "limit": 1}
                )
                assert rest_first.status_code == 200, rest_first.text
                assert rest_first.json()["next_cursor"] == cursor
                after = await mcp.call_tool(
                    "list_operations", {"status": "succeeded", "cursor": cursor}
                )
                assert after.structured_content == rest_page.json()
                invalid = await mcp.call_tool("list_operations", {"cursor": cursor})
                assert invalid.is_error and invalid.structured_content == {
                    "code": "invalid_cursor"
                }

                search = {"query": _FACT, "reference_time": "2025-01-02T00:00:00Z"}
                for invalid_source in (
                    {"source_top_k": 3},
                    {"include_source_messages": False, "source_top_k": 5},
                ):
                    rejected = await mcp.call_tool("recall", search | invalid_source)
                    assert rejected.is_error and rejected.structured_content == {
                        "code": "invalid_request"
                    }
                recalled = await mcp.call_tool("recall", search)
                assert (
                    not recalled.is_error and recalled.structured_content is not None
                ), recalled
                evidence = recalled.structured_content["evidence"]
                assert evidence[0]["text"] == _FACT
                assert recalled.structured_content["source_messages"] is None
                assert recalled.structured_content["source_messages_truncated"] is False
                raw = await mcp.call_tool(
                    "recall", search | {"include_source_messages": True}
                )
                assert raw.structured_content is not None
                assert raw.structured_content["source_messages"][0]["content"] == _FACT
                listed = await mcp.list_tools()
                schema = next(
                    t.input_schema for t in listed.tools if t.name == "recall"
                )
                assert "reference_time" in schema["properties"]
                assert "prefer_recent" in schema["properties"]
                for removed in ("as_of", "max_source_chars", "max_evidence_chars"):
                    assert removed not in schema["properties"]
                    invalid = await mcp.call_tool("recall", search | {removed: 1})
                    assert invalid.is_error and invalid.structured_content == {
                        "code": "invalid_request"
                    }
                fact = await mcp.call_tool(
                    "get_fact", {"fact_id": evidence[0]["fact_id"]}
                )
                assert (
                    fact.structured_content is not None
                    and fact.structured_content["text"] == _FACT
                )
                session_id = receipt["session_id"]
                for invalid_page in (
                    {"limit": 10},
                    {"cursor": "abc123"},
                    {"include_messages": False, "limit": 5},
                    {"include_messages": False, "cursor": "abc123"},
                    {"include_messages": "true"},
                    {"include_messages": True, "limit": 1.0},
                ):
                    rejected = await mcp.call_tool(
                        "get_session", {"session_id": session_id, **invalid_page}
                    )
                    assert rejected.is_error and rejected.structured_content == {
                        "code": "invalid_request"
                    }
                basic = await mcp.call_tool(
                    "get_session", {"session_id": session_id, "cursor": None}
                )
                assert (
                    basic.structured_content is not None
                    and basic.structured_content.get("messages") is None
                )
                page_args = {
                    "session_id": session_id,
                    "include_messages": True,
                    "limit": 1,
                }
                first_page = await mcp.call_tool("get_session", page_args)
                assert first_page.structured_content is not None
                messages = first_page.structured_content["messages"]
                assert len(messages["items"]) == 1 and messages["next_cursor"]
                next_page = await mcp.call_tool(
                    "get_session", page_args | {"cursor": messages["next_cursor"]}
                )
                assert next_page.structured_content is not None
                assert next_page.structured_content["messages"]["next_cursor"] is None
                assert len(next_page.structured_content["messages"]["items"]) == 1
                session = await mcp.call_tool(
                    "get_session", {"session_id": session_id, "include_messages": True}
                )
                assert session.structured_content is not None
                assert len(session.structured_content["messages"]["items"]) == 2
                erased = await mcp.call_tool(
                    "erase_session", {"session_id": session_id}
                )
                assert erased.structured_content == {"deleted": True}
                for write in (args, args | {"idempotency_key": "write-3"}):
                    assert (
                        await mcp.call_tool("remember", write)
                    ).structured_content == {"code": "write_erased"}
                assert (
                    await mcp.call_tool("get_fact", {"fact_id": evidence[0]["fact_id"]})
                ).structured_content == {
                    "code": "fact_not_found",
                }
                assert f"target_id={session_digest(session_id)}" in caplog.text
                assert f"target_id={session_id}" not in caplog.text
                original = {"messages": args["messages"]}
                http = await rest.post(
                    endpoint, headers={"Idempotency-Key": "auto"}, json=original
                )
                assert http.status_code == 202
                auto = await mcp.call_tool(
                    "remember", original | {"idempotency_key": "auto"}
                )
                assert auto.structured_content is not None
                assert (
                    auto.structured_content["operation_id"]
                    == http.json()["operation_id"]
                )
                assert (
                    auto.structured_content["session_id"] == http.json()["session_id"]
                )
                assert (
                    await mcp.call_tool("remember", args | {"source_id": "legacy"})
                ).is_error
                auto_erased = await mcp.call_tool(
                    "erase_session", {"session_id": http.json()["session_id"]}
                )
                assert auto_erased.structured_content == {"deleted": True}
                replay = await rest.post(
                    endpoint, headers={"Idempotency-Key": "auto"}, json=original
                )
                assert (
                    replay.status_code == 409
                    and replay.json()["code"] == "write_erased"
                )
                assert _FACT not in caplog.text and _TOKEN not in caplog.text

    run(exercise())


def test_session_detail_reads_one_snapshot_during_erasure(database: PgDatabase) -> None:
    """会话登记读取后另一事务擦除会话，本次仍返回同一快照中的原文。"""

    async def exercise() -> None:
        async with pool(database.runtime, max_size=2) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            source = message(scope, resource_id("source"))
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(SESSION)
                await writer.append_messages((source,))

            observed = MagicMock(wraps=storage)
            call = AuthorizedMcpRequest(
                request=MagicMock(),
                owner_id=scope.owner_id,
                space_id=scope.id,
                storage=observed,
                operations=MagicMock(),
                tools=frozenset({"get_session"}),
                instructions=None,
                timezone="UTC",
            )
            query = SessionDetailInput(session_id=SESSION.value)
            with patch.object(
                PostgresReader, "list_session_messages", side_effect=AssertionError
            ):
                detail = await _get_session(call, query)
            assert detail.messages is None
            observed.session.assert_called_once_with(scope.id)
            observed.reset_mock()
            read = PostgresReader.get_session

            async def erase_after_read(
                reader: PostgresReader, identifier: SessionId
            ) -> SessionRegistration | None:
                registration = await read(reader, identifier)
                async with storage.session(scope.id, write=True) as writer:
                    await writer.delete_session_data(identifier)
                return registration

            with (
                patch.object(PostgresReader, "get_session", erase_after_read),
                patch.object(PostgresReader, "has_session", side_effect=AssertionError),
            ):
                detail = await _get_session(
                    call,
                    SessionDetailInput(session_id=SESSION.value, include_messages=True),
                )
            observed.session.assert_called_once_with(scope.id)
            assert detail.messages is not None
            assert [item.message_id for item in detail.messages.items] == [
                source.id.value
            ]
            with pytest.raises(SessionUnavailable):
                await _get_session(call, query)

    run(exercise())

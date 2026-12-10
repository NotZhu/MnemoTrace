"""在真库 MCP 入口上验证无状态协议的诊断场景。"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import warnings
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from fastapi import FastAPI
from mcp import types
from mcp.server import ServerRequestContext
from mcp.server.context import CallNext, HandlerResult
from mcp.shared.exceptions import MCPDeprecationWarning, MCPError
from starlette.routing import Mount

from mnemotrace.adapters.postgres.identity import issue_key
from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.app import create_app
from mnemotrace.server.mcp.settings import McpSettings
from mnemotrace.server.mcp.transport import McpEndpoint
from mnemotrace.server.settings import Settings

from .conftest import PgDatabase
from .sample import run

pytestmark = pytest.mark.postgres
_PROBES = ("test_missing_capability", "test_streaming_elicitation", "test_logging_tool")
_PROBE_TOOLS = [
    types.Tool(name=name, input_schema={"type": "object"}) for name in _PROBES
]
_VERSION = "2026-07-28"
_CONFORMANCE_PACKAGE = "@modelcontextprotocol/conformance@0.2.0-alpha.12"


async def _diagnostics(ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
    """注入只在测试进程中注册的 SEP-2575 诊断工具。"""
    if ctx.method == "tools/list":
        result = await call_next(ctx)
        if isinstance(result, types.ListToolsResult):
            return result.model_copy(update={"tools": [*result.tools, *_PROBE_TOOLS]})
        assert isinstance(result, dict)
        return {
            **result,
            "tools": [
                *result["tools"],
                *(
                    tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for tool in _PROBE_TOOLS
                ),
            ],
        }

    if ctx.method == "tools/call" and ctx.params is not None:
        name = ctx.params.get("name")
        if name == "test_missing_capability":
            if not ctx.session.check_client_capability(
                types.ClientCapabilities(sampling=types.SamplingCapability())
            ):
                raise MCPError(
                    code=types.MISSING_REQUIRED_CLIENT_CAPABILITY,
                    message="The probe requires sampling.",
                    data={"requiredCapabilities": {"sampling": {}}},
                )
            return types.CallToolResult(content=[])
        if name == "test_streaming_elicitation":
            return types.InputRequiredResult(
                input_requests={
                    "probe": types.ElicitRequest(
                        params=types.ElicitRequestFormParams(
                            message="Confirm the protocol probe.",
                            requested_schema={
                                "type": "object",
                                "properties": {"ok": {"type": "boolean"}},
                                "required": ["ok"],
                            },
                        )
                    ),
                }
            )
        if name == "test_logging_tool":
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                await ctx.session.send_log_message("info", "protocol probe")
            return types.CallToolResult(content=[])
    return await call_next(ctx)


def _app(database: PgDatabase, owner_id: str, origin: str) -> FastAPI:
    config = McpSettings.from_env(
        {
            "MNEMOTRACE_MCP_MODE": "loopback",
            "MNEMOTRACE_MCP_OWNER_ID": owner_id,
            "MNEMOTRACE_MCP_ORIGIN": origin,
        }
    )
    app = create_app(Settings(RuntimeSettings(database.runtime), mcp=config))
    endpoint = next(
        route.app
        for route in app.routes
        if isinstance(route, Mount) and isinstance(route.app, McpEndpoint)
    )
    endpoint.server.middleware.append(_diagnostics)
    return app


async def _check_probes(client: httpx.AsyncClient, url: str) -> None:
    meta: dict[str, object] = {
        "io.modelcontextprotocol/protocolVersion": _VERSION,
        "io.modelcontextprotocol/clientInfo": {
            "name": "protocol-probe",
            "version": "1",
        },
        "io.modelcontextprotocol/clientCapabilities": {},
    }

    async def request(
        method: str, metadata: dict[str, object], name: str | None = None
    ) -> httpx.Response:
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": _VERSION,
            "Mcp-Method": method,
        }
        params: dict[str, object] = {"_meta": metadata}
        if name is not None:
            headers["Mcp-Name"] = name
            params.update(name=name, arguments={})
        return await client.post(
            url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )

    listed = await request("tools/list", meta)
    assert listed.status_code == 200
    assert set(_PROBES) <= {tool["name"] for tool in listed.json()["result"]["tools"]}

    missing = await request("tools/call", meta, "test_missing_capability")
    assert missing.status_code == 400
    error = missing.json()["error"]
    assert error["code"] == types.MISSING_REQUIRED_CLIENT_CAPABILITY
    assert error["data"]["requiredCapabilities"] == {"sampling": {}}

    elicitation = await request(
        "tools/call",
        {**meta, "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}},
        "test_streaming_elicitation",
    )
    assert elicitation.status_code == 200
    assert elicitation.headers["content-type"].startswith("application/json")
    result = elicitation.json()["result"]
    assert result["resultType"] == "input_required"
    assert result["inputRequests"]["probe"]["method"] == "elicitation/create"

    logged = await request("tools/call", meta, "test_logging_tool")
    assert logged.status_code == 200
    assert "notifications/message" not in logged.text
    assert "result" in logged.json()


async def _run_conformance(app: FastAPI, listener: socket.socket, url: str) -> None:
    npm = shutil.which("npm.cmd" if sys.platform == "win32" else "npm")
    assert npm is not None, "需要 Node.js 和 npm 才能运行 MCP Conformance"
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                    pytest.fail("MCP 协议测试服务启动失败")
                await asyncio.sleep(0.05)
        result = await asyncio.to_thread(
            subprocess.run,
            [
                npm,
                "exec",
                "--yes",
                f"--package={_CONFORMANCE_PACKAGE}",
                "--",
                "conformance",
                "server",
                "--url",
                url,
                "--scenario",
                "server-stateless",
                "--spec-version",
                _VERSION,
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        print(result.stdout)
        assert result.returncode == 0, result.stderr
        assert "Passed: 25/25, 0 failed" in result.stdout
    finally:
        server.should_exit = True
        await task


def test_mcp_stateless_protocol(database: PgDatabase) -> None:
    """核对缺少能力、嵌入式输入请求和日志授权的 HTTP 响应。"""
    owner = uuid4().hex
    with psycopg.connect(database.key_admin) as conn:
        key = issue_key(conn, owner)
    path = f"/mcp/{key.default_space_id}/"

    async def exercise() -> None:
        if os.environ.get("MNEMOTRACE_RUN_MCP_CONFORMANCE") == "1":
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
                await _run_conformance(
                    _app(database, owner, origin), listener, origin + path
                )
        origin = "http://127.0.0.1:8000"
        app = _app(database, owner, origin)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin
            ) as client,
        ):
            await _check_probes(client, path)

    run(exercise())

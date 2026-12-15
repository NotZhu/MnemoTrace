"""为单一空间提供经过认证的 Streamable HTTP MCP 入口。"""

import logging
from contextvars import ContextVar
from json import dumps
from time import monotonic

import psycopg
from fastapi import Request
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.context import CallNext, HandlerResult
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from psycopg_pool import PoolTimeout, TooManyRequests
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from ...application.facts import FactNotFound
from ...application.operations import (
    ErasedWrite,
    IdempotencyConflict,
    OperationNotFound,
    QueueFull,
    WriteModelsUnavailable,
)
from ...application.recall import RecallModelUnavailable
from ...diagnostics import session_digest
from ...domain.errors import InvalidMessage
from ...ports.inference import InferenceError
from ...ports.storage import CommitOutcomeUnknown, SessionUnavailable, SpaceUnavailable
from ..page_cursor import InvalidCursor
from ..response_headers import request_id
from .access import RESOURCE_ID, AuthorizedMcpRequest, McpAccess
from .settings import McpSettings
from .tools import TOOLS, InvalidToolInput

_LOG = logging.getLogger(__name__)
_ACCESS: ContextVar[AuthorizedMcpRequest] = ContextVar("mcp_access")


def _tool_error(code: str) -> types.CallToolResult:
    return types.CallToolResult(
        is_error=True,
        content=[types.TextContent(type="text", text=code)],
        structured_content={"code": code},
    )


async def _instructions(
    ctx: ServerRequestContext, call_next: CallNext
) -> HandlerResult:
    result = await call_next(ctx)
    if ctx.method in {"initialize", "server/discover"}:
        instructions = _ACCESS.get().instructions
        if instructions is not None:
            if isinstance(result, dict):
                return {**result, "instructions": instructions}
            if isinstance(result, (types.InitializeResult, types.DiscoverResult)):
                return result.model_copy(update={"instructions": instructions})
    return result


async def _list_tools(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[TOOLS[name].schema for name in sorted(_ACCESS.get().tools)]
    )


async def _call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    call = _ACCESS.get()
    if params.name not in call.tools:
        raise MCPError(types.INVALID_PARAMS, "Unknown or disabled tool")
    tool = TOOLS[params.name]
    raw = params.arguments or {}
    started = monotonic()
    status = "error"
    try:
        output = await tool.invoke(call, raw)
        payload = output.model_dump(mode="json", exclude_unset=True)
        result = types.CallToolResult(
            content=[
                types.TextContent(type="text", text=dumps(payload, ensure_ascii=False))
            ],
            structured_content=payload,
        )
        status = "ok"
        return result
    except (InvalidToolInput, InvalidMessage):
        return _tool_error("invalid_request")
    except InvalidCursor:
        return _tool_error("invalid_cursor")
    except FactNotFound:
        return _tool_error("fact_not_found")
    except OperationNotFound:
        return _tool_error("operation_not_found")
    except SessionUnavailable:
        return _tool_error("session_not_found")
    except RecallModelUnavailable as exc:
        return _tool_error(exc.code)
    except IdempotencyConflict:
        return _tool_error("idempotency_conflict")
    except ErasedWrite:
        return _tool_error("write_erased")
    except QueueFull:
        return _tool_error("remember_queue_full")
    except WriteModelsUnavailable:
        return _tool_error("write_models_unavailable")
    except CommitOutcomeUnknown:
        return _tool_error("commit_outcome_unknown")
    except SpaceUnavailable:
        return _tool_error("space_not_found")
    except InferenceError:
        return _tool_error("inference_failed")
    except (PoolTimeout, TooManyRequests, psycopg.OperationalError):
        return _tool_error("database_unavailable")
    except Exception as exc:  # noqa: BLE001 - 避免 SDK 向工具调用方回显内部异常。
        _LOG.error("MCP 工具失败 error_type=%s", type(exc).__name__)
        raise MCPError(types.INTERNAL_ERROR, "Internal server error") from None
    finally:
        if params.name in {"delete_fact", "erase_session"}:
            target = raw.get(
                "fact_id" if params.name == "delete_fact" else "session_id"
            )
            target_id = "-"
            if isinstance(target, str):
                if params.name == "erase_session":
                    target_id = session_digest(target)
                elif RESOURCE_ID.fullmatch(target):
                    target_id = target
            _LOG.info(
                "mcp_erase tool=%s owner_id=%s space_id=%s target_id=%s request_id=%s status=%s",
                params.name,
                call.owner_id,
                call.space_id.value,
                target_id,
                request_id(call.request.scope),
                status,
            )
        _LOG.info(
            "mcp_call tool=%s space_id=%s request_id=%s status=%s duration_ms=%d",
            params.name,
            call.space_id.value,
            request_id(call.request.scope),
            status,
            (monotonic() - started) * 1000,
        )


class McpEndpoint:
    """在进入协议处理前校验连接并装配空间内工具。"""

    def __init__(self, settings: McpSettings, max_body_bytes: int) -> None:
        self._access = McpAccess(settings)
        self.server = Server(
            "MnemoTrace",
            version="0.1.0",
            on_list_tools=_list_tools,
            on_call_tool=_call_tool,
        )
        self.server.middleware.append(_instructions)
        self.app = self.server.streamable_http_app(
            streamable_http_path="/",
            stateless_http=True,
            json_response=True,
            max_request_body_size=max_body_bytes,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[settings.host],
                allowed_origins=[settings.origin],
            ),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope, receive)
        access = await self._access.authorize(request)
        if isinstance(access, Response):
            await access(scope, receive, send)
            return
        token = _ACCESS.set(access)
        try:
            # 子应用写入自己的 app，保留外层 Request 获取共享依赖的入口。
            await self.app(dict(scope), receive, send)
        finally:
            _ACCESS.reset(token)

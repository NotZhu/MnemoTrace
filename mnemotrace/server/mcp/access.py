"""校验 MCP 连接并为工具绑定所属账号和空间。"""

import re
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from time import monotonic
from typing import cast

import psycopg
from fastapi import Request
from psycopg_pool import PoolTimeout, TooManyRequests
from starlette.responses import Response

from ...adapters.postgres.operations import PostgresOperations
from ...adapters.postgres.storage import PostgresStorage
from ...domain.ids import SpaceId
from ...ports.storage import MaintenanceStorage, SpaceUnavailable
from ..auth import connection_pool
from .settings import McpSettings, is_loopback

RESOURCE_ID = re.compile(r"[0-9a-f]{32}\Z")
_MAX_BURST = 60
_TOKENS_PER_SECOND = 20


@dataclass(frozen=True)
class AuthorizedMcpRequest:
    """一次 MCP 请求可调用的工具及其空间范围。"""

    request: Request
    owner_id: str
    space_id: SpaceId
    storage: MaintenanceStorage
    operations: PostgresOperations
    tools: frozenset[str]
    instructions: str | None


class McpAccess:
    """校验连接来源、身份、限流和空间授权。"""

    def __init__(self, settings: McpSettings) -> None:
        self.settings = settings
        self._tokens = float(_MAX_BURST)
        self._last_request = monotonic()

    def _admit(self) -> bool:
        now = monotonic()
        self._tokens = min(
            _MAX_BURST, self._tokens + (now - self._last_request) * _TOKENS_PER_SECOND
        )
        self._last_request = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True

    def _reject(self, request: Request) -> Response | None:
        headers = request.headers
        if headers.getlist("host") != [self.settings.host]:
            return Response(status_code=421)
        origins = headers.getlist("origin")
        if origins and origins != [self.settings.origin]:
            return Response(status_code=403)
        if self.settings.mode == "loopback":
            forwarded = any(
                name == "forwarded" or name.startswith("x-forwarded-")
                for name in headers
            )
            if (
                request.client is None
                or not is_loopback(request.client.host)
                or forwarded
            ):
                return Response(status_code=403)
            return None
        auth = headers.getlist("authorization")
        if len(auth) == 1:
            scheme, _, token = auth[0].partition(" ")
            digest = self.settings.token_hash
            if (
                scheme.lower() == "bearer"
                and digest is not None
                and compare_digest(sha256(token.encode()).digest(), digest)
            ):
                return None
        return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})

    async def authorize(self, request: Request) -> AuthorizedMcpRequest | Response:
        """装配已授权空间的上下文，或返回连接被拒绝的 HTTP 响应。"""
        rejection = self._reject(request)
        if rejection is not None:
            return rejection
        space_id = request.path_params["space_id"]
        if not RESOURCE_ID.fullmatch(space_id):
            return Response(status_code=404)
        if not self._admit():
            return Response(status_code=429, headers={"Retry-After": "1"})
        space_id = SpaceId(space_id)
        owner_id = self.settings.owner_id
        storage = PostgresStorage(
            connection_pool(request),
            owner_id=owner_id,
            maintenance_timeout=request.app.state.maintenance_timeout,
        )
        try:
            async with storage.session(space_id) as reader:
                space = await reader.get_space()
        except SpaceUnavailable:
            return Response(status_code=404)
        except (PoolTimeout, TooManyRequests, psycopg.OperationalError):
            return Response(status_code=503)
        allowed = self.settings.enabled_tools
        if space.mcp_enabled_tools is not None:
            allowed = allowed.intersection(space.mcp_enabled_tools)
        return AuthorizedMcpRequest(
            request,
            owner_id,
            space_id,
            storage,
            cast(PostgresOperations, request.app.state.operations),
            allowed,
            space.mcp_instructions,
        )

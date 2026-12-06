"""认证 Bearer 凭据和控制台会话，并装配账号受限存储。"""

from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from ..adapters.postgres import PostgresStorage
from ..adapters.postgres.console_sessions import ConsoleSession, read_console_session
from ..adapters.postgres.identity import authenticate
from ..adapters.postgres.pool import ConnectionPool

_bearer = HTTPBearer(auto_error=False, scheme_name="ApiKey")
_SECURE_COOKIE = "__Host-mnemotrace_console_session"
_LOCAL_COOKIE = "mnemotrace_console_session"
CONSOLE_SESSION_HEADER = "X-MnemoTrace-Console-Session"


def secure_console_cookie(request: HTTPConnection) -> bool:
    """按配置的公开地址选择生产或回环 Cookie。"""
    return str(request.app.state.console_origin).startswith("https://")


def console_cookie_name(request: HTTPConnection) -> str:
    """返回当前部署使用的会话 Cookie 名称。"""
    return _SECURE_COOKIE if secure_console_cookie(request) else _LOCAL_COOKIE


class _ConsoleCookie(APIKeyCookie):
    async def __call__(self, request: HTTPConnection) -> str | None:
        return request.cookies.get(console_cookie_name(request))


_cookie = _ConsoleCookie(
    name=_SECURE_COOKIE,
    scheme_name="ConsoleSession",
    description=(
        f"同源控制台会话。回环 HTTP 使用 {_LOCAL_COOKIE}。"
        f"业务请求和会话注销同时携带 {CONSOLE_SESSION_HEADER}。"
    ),
    auto_error=False,
)
BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)]
ConsoleToken = Annotated[str | None, Security(_cookie)]


def connection_pool(request: Request) -> ConnectionPool:
    """取得由进程生命周期管理的数据库连接池。"""
    return cast(ConnectionPool, request.app.state.pool)


PoolDependency = Annotated[ConnectionPool, Depends(connection_pool)]


def invalid_api_key() -> HTTPException:
    """构造统一的 Bearer 验证失败响应。"""
    return HTTPException(
        401, detail="invalid_api_key", headers={"WWW-Authenticate": "Bearer"}
    )


def require_console_origin(request: Request) -> None:
    """只允许配置的浏览器来源执行控制台写操作。"""
    if request.headers.getlist("origin") != [request.app.state.console_origin]:
        raise HTTPException(403, detail="invalid_console_origin")


def require_console_session_match(request: Request, session: ConsoleSession) -> None:
    """确认该页面仍持有当前 Cookie 所对应的会话。"""
    if request.headers.getlist(CONSOLE_SESSION_HEADER) != [session.console_session_id]:
        raise HTTPException(409, detail="console_session_changed")


async def authenticated_owner(
    request: Request,
    pool: PoolDependency,
    credentials: BearerCredentials,
    token: ConsoleToken,
) -> str:
    """按请求提供的认证方式取得服务端记录的账号。"""
    authorization = request.headers.getlist("authorization")
    if authorization:
        if len(authorization) == 1 and credentials is not None:
            owner_id = await authenticate(pool, credentials.credentials)
            if owner_id is not None:
                return owner_id
        raise invalid_api_key()
    if token is None and CONSOLE_SESSION_HEADER not in request.headers:
        raise invalid_api_key()
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_console_origin(request)
    session = await read_console_session(pool, token)
    if session is None:
        raise HTTPException(401, detail="invalid_console_session")
    require_console_session_match(request, session)
    return session.owner_id


OwnerDependency = Annotated[str, Depends(authenticated_owner)]


async def authorized_storage(
    pool: PoolDependency, owner_id: OwnerDependency, request: Request
) -> PostgresStorage:
    """为已认证账号绑定空间存储。"""
    return PostgresStorage(
        pool,
        owner_id=owner_id,
        maintenance_timeout=request.app.state.maintenance_timeout,
    )


AuthorizedStorage = Annotated[PostgresStorage, Depends(authorized_storage)]

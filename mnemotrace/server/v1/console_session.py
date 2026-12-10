"""登录、恢复和注销浏览器控制台会话。"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ...adapters.postgres.console_sessions import (
    delete_console_session,
    issue_console_session,
    read_console_session,
)
from ..auth import (
    BearerCredentials,
    ConsoleToken,
    PoolDependency,
    console_cookie_name,
    invalid_api_key,
    require_console_origin,
    require_console_session_match,
    secure_console_cookie,
)
from ..dependencies import require_empty_body
from ..errors import problem_responses
from ..schemas.common import ResourceId
from .identity import AccountResponse

router = APIRouter(
    prefix="/console/session", tags=["console"], responses=problem_responses(503)
)


class ConsoleSessionResponse(AccountResponse):
    """控制台账号及与 Cookie 绑定的公开会话标识。"""

    console_session_id: ResourceId


@router.post(
    "",
    operation_id="createConsoleSession",
    dependencies=[Depends(require_console_origin), Depends(require_empty_body)],
    responses=problem_responses(401, 403),
)
async def create_console_session(
    request: Request,
    response: Response,
    pool: PoolDependency,
    credentials: BearerCredentials,
) -> ConsoleSessionResponse:
    """校验 Bearer Key 并将已提交的会话交给浏览器。"""
    if credentials is None or len(request.headers.getlist("authorization")) != 1:
        raise invalid_api_key()
    cookie = console_cookie_name(request)
    issued = await issue_console_session(
        pool, credentials.credentials, request.cookies.get(cookie)
    )
    if issued is None:
        raise invalid_api_key()
    session = ConsoleSessionResponse.model_validate(
        issued.session, from_attributes=True
    )
    response.set_cookie(
        cookie, issued.token, httponly=True, secure=secure_console_cookie(request)
    )
    return session


@router.get("", operation_id="getConsoleSession", responses=problem_responses(401))
async def get_console_session(
    pool: PoolDependency, token: ConsoleToken
) -> ConsoleSessionResponse:
    """恢复 Cookie 对应的账号和当前默认空间。"""
    session = await read_console_session(pool, token)
    if session is None:
        raise HTTPException(401, detail="invalid_console_session")
    return ConsoleSessionResponse.model_validate(session, from_attributes=True)


@router.delete(
    "",
    status_code=204,
    operation_id="deleteConsoleSession",
    dependencies=[Depends(require_console_origin), Depends(require_empty_body)],
    responses=problem_responses(403, 409),
)
async def logout_console_session(
    request: Request, pool: PoolDependency, token: ConsoleToken
) -> Response:
    """注销匹配的会话，重复退出返回相同状态。"""
    session = await read_console_session(pool, token)
    if session is not None:
        require_console_session_match(request, session)
    await delete_console_session(pool, token)
    response = Response(status_code=204)
    response.delete_cookie(
        console_cookie_name(request),
        httponly=True,
        secure=secure_console_cookie(request),
    )
    return response

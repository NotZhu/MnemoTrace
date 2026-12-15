"""在已授权空间中登记和查看会话。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from ...adapters.runtime import UuidGenerator
from ...application import sessions
from ...domain.ids import SessionId, SpaceId
from ...ports.storage import SessionUnavailable
from ..auth import AuthorizedStorage
from ..dependencies import require_empty_body
from ..errors import problem_responses
from ..paginated_reads import read_message_page, read_session_page
from ..schemas.common import PageQuery, ResourceId, SessionKey
from ..schemas.memory import MessagePage
from ..schemas.sessions import SessionPage, SessionResponse
from .schemas import CREATED_LOCATION

router = APIRouter(
    prefix="/spaces/{space_id}/sessions",
    tags=["sessions"],
    responses=problem_responses(401, 404, 422, 503),
)
_ids = UuidGenerator()


@router.post(
    "",
    operation_id="createSession",
    status_code=201,
    responses={201: CREATED_LOCATION},
)
async def create_session(
    space_id: ResourceId,
    request: Request,
    response: Response,
    storage: AuthorizedStorage,
) -> SessionResponse:
    """登记一个供后续写入使用的会话。"""
    # 登记本身不使用正文，仍需让中间件在写入前检查流式请求的实际字节数。
    async for _ in request.stream():
        pass
    session = await sessions.create_session_registration(
        storage, SpaceId(space_id), _ids
    )
    created = SessionResponse.from_registration(session)
    response.headers["Location"] = str(
        request.app.url_path_for(
            "get_session", space_id=space_id, session_id=created.session_id
        )
    )
    return created


@router.get("", operation_id="listSessions")
async def list_sessions(
    space_id: ResourceId,
    storage: AuthorizedStorage,
    query: Annotated[PageQuery, Query()],
) -> SessionPage:
    """分页列出所属空间的会话，包括尚未写入消息的会话。"""
    return await read_session_page(storage, SpaceId(space_id), query)


@router.get("/{session_id}", operation_id="getSession")
async def get_session(
    space_id: ResourceId, session_id: SessionKey, storage: AuthorizedStorage
) -> SessionResponse:
    """读取空间内指定的会话登记。"""
    async with storage.session(SpaceId(space_id)) as reader:
        session = await sessions.get_session(reader, SessionId(session_id))
    return SessionResponse.from_registration(session)


@router.delete(
    "/{session_id}",
    operation_id="deleteSession",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_empty_body)],
)
async def delete_session(
    space_id: ResourceId, session_id: SessionKey, storage: AuthorizedStorage
) -> Response:
    """擦除会话、原文、写入任务和摘要。抽取事实在最后一个来源被擦除时撤下。"""
    await sessions.erase_session(storage, SpaceId(space_id), SessionId(session_id))
    return Response(status_code=204)


@router.get("/{session_id}/messages", operation_id="listSessionMessages")
async def list_session_messages(
    space_id: ResourceId,
    session_id: SessionKey,
    query: Annotated[PageQuery, Query()],
    storage: AuthorizedStorage,
) -> MessagePage:
    """按追加位置分页读取已登记会话的原文。"""
    identifier = SessionId(session_id)
    async with storage.session(SpaceId(space_id)) as reader:
        if not await reader.has_session(identifier):
            raise SessionUnavailable
        return await read_message_page(reader, identifier, query)

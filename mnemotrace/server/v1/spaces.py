"""管理账号名下的空间。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from ...adapters.runtime import UuidGenerator
from ...domain.ids import SpaceId
from ...domain.space import Space
from ...domain.time import utc_datetime
from ..auth import AuthorizedStorage, OwnerDependency
from ..dependencies import ClockDependency, require_empty_body, require_json
from ..errors import problem_responses
from ..page_cursor import SpacePageCursor
from ..schemas.common import PageQuery, ResourceId
from .schemas import (
    CREATED_LOCATION,
    IdempotencyKey,
    SpaceName,
    SpacePage,
    SpacePatchBody,
    SpaceResponse,
    SpaceStatsResponse,
)

router = APIRouter(
    prefix="/spaces", tags=["spaces"], responses=problem_responses(401, 422, 503)
)
_ids = UuidGenerator()
_json_errors = problem_responses(415)


@router.post(
    "",
    operation_id="createSpace",
    status_code=201,
    dependencies=[Depends(require_json)],
    responses={201: CREATED_LOCATION, **_json_errors},
)
async def create_space(
    body: SpaceName,
    request: Request,
    response: Response,
    storage: AuthorizedStorage,
    owner_id: OwnerDependency,
    clock: ClockDependency,
) -> SpaceResponse:
    """在认证账号下创建空间。"""
    space = Space(
        _ids.new_space_id(),
        owner_id,
        body["name"],
        clock.now(),
        timezone=body.get("timezone", request.app.state.default_space_timezone),
    )
    await storage.create_space(space)
    created = SpaceResponse.from_space(space)
    response.headers["Location"] = str(
        request.app.url_path_for("get_space", space_id=created.space_id)
    )
    return created


@router.get("", operation_id="listSpaces")
async def list_spaces(
    storage: AuthorizedStorage,
    query: Annotated[PageQuery, Query()],
) -> SpacePage:
    """分页列出当前账号的空间。"""
    limit = query.limit
    cursor = SpacePageCursor.decode(query.cursor) if query.cursor is not None else None
    spaces = await storage.list_spaces(
        after_id=cursor.space_id if cursor is not None else "", limit=limit + 1
    )
    return SpacePage(
        items=[SpaceResponse.from_space(space) for space in spaces[:limit]],
        next_cursor=(
            SpacePageCursor(space_id=spaces[limit - 1].id.value).encode()
            if len(spaces) > limit
            else None
        ),
    )


@router.get("/{space_id}", operation_id="getSpace", responses=problem_responses(404))
async def get_space(space_id: ResourceId, storage: AuthorizedStorage) -> SpaceResponse:
    """读取所属空间的元数据。"""
    async with storage.session(SpaceId(space_id)) as reader:
        return SpaceResponse.from_space(await reader.get_space())


@router.get(
    "/{space_id}/stats", operation_id="getSpaceStats", responses=problem_responses(404)
)
async def get_space_stats(
    space_id: ResourceId, storage: AuthorizedStorage, clock: ClockDependency
) -> SpaceStatsResponse:
    """读取所属空间的事实、会话和原文总数。"""
    reference_time = utc_datetime(clock.now()).timestamp()
    stats = await storage.get_space_stats(
        SpaceId(space_id), reference_time=reference_time
    )
    return SpaceStatsResponse.model_validate(stats, from_attributes=True)


@router.patch(
    "/{space_id}",
    operation_id="updateSpace",
    dependencies=[Depends(require_json)],
    responses={**_json_errors, **problem_responses(404)},
)
async def update_space(
    space_id: ResourceId, body: SpacePatchBody, storage: AuthorizedStorage
) -> SpaceResponse:
    """更新所属空间的名称或记忆策略。"""
    return SpaceResponse.from_space(
        await storage.update_space(
            SpaceId(space_id),
            name=body.get("name"),
            memory_decay=body.get("memory_decay"),
            profile_auto_refresh=body.get("profile_auto_refresh"),
            session_summary_enabled=body.get("session_summary_enabled"),
            mcp_enabled_tools=body.get("mcp_enabled_tools"),
            mcp_instructions=body.get("mcp_instructions"),
            set_mcp_enabled_tools="mcp_enabled_tools" in body,
            set_mcp_instructions="mcp_instructions" in body,
        )
    )


@router.post(
    "/{space_id}/purge",
    operation_id="purgeSpace",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_empty_body)],
    responses=problem_responses(404),
)
async def purge_space(
    space_id: ResourceId, key: IdempotencyKey, storage: AuthorizedStorage
) -> Response:
    """按幂等键同步清空空间中的记忆、会话和任务。"""
    await storage.purge_space(SpaceId(space_id), key=key)
    return Response(status_code=204)


@router.delete(
    "/{space_id}",
    operation_id="deleteSpace",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_empty_body)],
    responses=problem_responses(404, 409),
)
async def delete_space(space_id: ResourceId, storage: AuthorizedStorage) -> Response:
    """同步删除绑定账号下的空间及其全部内容。"""
    await storage.delete_space(SpaceId(space_id))
    return Response(status_code=204)

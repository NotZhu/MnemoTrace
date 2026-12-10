"""接收会话记忆批次并公开持久写入的进度。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError

from ...application.operations import (
    IdempotencyConflict,
    OperationNotFound,
    QueueFull,
    WriteModelsUnavailable,
)
from ...application.remember import UnrepresentableMessageTime
from ...domain.ids import SessionId, SpaceId
from ...ports.storage import SessionUnavailable
from ..auth import OwnerDependency
from ..dependencies import OperationsDependency, require_json
from ..errors import problem_responses
from ..paginated_reads import read_operation_page
from ..schemas.common import ResourceId
from ..schemas.operations import (
    OperationListQuery,
    OperationPage,
    OperationResponse,
    RememberRequest,
)
from .audit_schemas import (
    ChangeListScope,
    ChangePageCursor,
    FactChangePage,
    FactChangesQuery,
    OperationFactChangePage,
)
from .schemas import CREATED_LOCATION, IdempotencyKey

router = APIRouter(
    prefix="/spaces/{space_id}",
    tags=["operations"],
    responses=problem_responses(401, 404, 422, 503),
)


@router.post(
    "/sessions/{session_id}/remember",
    operation_id="remember",
    status_code=202,
    response_model_exclude_none=True,
    dependencies=[Depends(require_json)],
    responses={202: CREATED_LOCATION, **problem_responses(409, 415)},
)
async def remember(
    space_id: ResourceId,
    session_id: ResourceId,
    body: RememberRequest,
    request: Request,
    response: Response,
    operations: OperationsDependency,
    owner_id: OwnerDependency,
    key: IdempotencyKey,
) -> OperationResponse:
    """持久接收消息并返回可轮询的任务。"""
    try:
        item = await operations.submit(
            owner_id=owner_id,
            space_id=SpaceId(space_id),
            session_id=SessionId(session_id),
            key=key,
            messages=tuple(message.to_input() for message in body.messages),
            extraction_timezone=request.app.state.extraction_timezone,
            queue_limit=request.app.state.queue_limit,
            configured=request.app.state.write_configured,
        )
    except SessionUnavailable as exc:
        raise HTTPException(404, detail="session_not_found") from exc
    except UnrepresentableMessageTime as exc:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("body", "messages", exc.message_index, "event_time"),
                    "msg": str(exc),
                }
            ]
        ) from exc
    except IdempotencyConflict as exc:
        raise HTTPException(409, detail="idempotency_conflict") from exc
    except QueueFull as exc:
        raise HTTPException(503, detail="remember_queue_full") from exc
    except WriteModelsUnavailable as exc:
        raise HTTPException(503, detail="write_models_unavailable") from exc
    accepted = OperationResponse.from_operation(item)
    response.headers["Location"] = str(
        request.app.url_path_for(
            "get_operation", space_id=space_id, operation_id=accepted.operation_id
        )
    )
    return accepted


@router.get("/operations", operation_id="listOperations")
async def list_operations(
    space_id: ResourceId,
    query: Annotated[OperationListQuery, Query()],
    operations: OperationsDependency,
    owner_id: OwnerDependency,
) -> OperationPage:
    """按接收顺序倒序列出当前空间的任务。"""
    return await read_operation_page(operations, owner_id, SpaceId(space_id), query)


@router.get(
    "/operations/{operation_id}",
    operation_id="getOperation",
    response_model_exclude_none=True,
)
async def get_operation(
    space_id: ResourceId,
    operation_id: ResourceId,
    operations: OperationsDependency,
    owner_id: OwnerDependency,
) -> OperationResponse:
    """查询当前空间内的写入任务状态。"""
    try:
        item = await operations.get(owner_id, SpaceId(space_id), operation_id)
    except OperationNotFound as exc:
        raise HTTPException(404, detail="operation_not_found") from exc
    return OperationResponse.from_operation(item)


@router.get(
    "/operations/{operation_id}/fact-changes", operation_id="listOperationFactChanges"
)
async def list_operation_fact_changes(
    space_id: ResourceId,
    operation_id: ResourceId,
    query: Annotated[FactChangesQuery, Query()],
    operations: OperationsDependency,
    owner_id: OwnerDependency,
) -> OperationFactChangePage:
    """读取任务状态和在同一发布事务中产生的可见事实变更。"""
    scope = ChangeListScope(
        space_id=space_id,
        resource="operation",
        resource_id=operation_id,
        include_sensitive=query.include_sensitive,
    )
    try:
        operation, changes = await operations.list_fact_changes(
            owner_id,
            SpaceId(space_id),
            operation_id,
            after=ChangePageCursor.position_for(query.cursor, scope),
            limit=query.limit + 1,
            exclude_sensitive=not query.include_sensitive,
        )
    except OperationNotFound as exc:
        raise HTTPException(404, detail="operation_not_found") from exc
    page = FactChangePage.from_changes(changes, scope, query.limit)
    return OperationFactChangePage(
        items=page.items,
        next_cursor=page.next_cursor,
        status=operation.status,
    )

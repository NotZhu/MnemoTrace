"""在已授权空间召回事实并读取证据和原文。"""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import replace
from typing import Annotated

from anyio import CancelScope
from anyio.lowlevel import checkpoint
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from starlette.types import Send

from ...application import facts
from ...application.answer import Answer, AnswerDeltaEvent
from ...application.recall import Recall, RecallQuery, resolve_recall_models
from ...domain.entity import Entity, EntityType
from ...domain.ids import FactId, MessageId, SpaceId
from ...domain.time import utc_datetime
from ...domain.values import Label
from ...ports.inference import Embedder
from ...ports.queries import (
    FactFilter,
    FactQuery,
    GraphQuery,
    TimelineQuery,
)
from ...ports.reranker import Reranker
from ..auth import AuthorizedStorage
from ..dependencies import (
    AnswerDependency,
    ClockDependency,
    RecallDependencies,
    RecallDependency,
    require_empty_body,
    require_json,
)
from ..errors import problem_responses
from ..schemas.common import ResourceId
from ..schemas.memory import (
    FactResponse,
    MessageResponse,
    RecallResponse,
    schedule_response,
    temporal_response,
)
from .audit_schemas import (
    ChangeListScope,
    ChangePageCursor,
    FactChangePage,
    FactChangesQuery,
)
from .fact_cursor import (
    FactListScope,
    FactPageCursor,
    TimelineListScope,
    TimelinePageCursor,
)
from .memory_schemas import (
    AnswerDeltaEventResponse,
    AnswerDoneEventResponse,
    AnswerRequest,
    FactListQuery,
    FactPage,
    GraphEdge,
    GraphNode,
    GraphParams,
    GraphResponse,
    RecallRequest,
    TimelineEntryResponse,
    TimelineMonths,
    TimelineMonthsQuery,
    TimelinePage,
    TimelineQueryParams,
)

router = APIRouter(
    prefix="/spaces/{space_id}",
    tags=["memory"],
    responses=problem_responses(401, 404, 422, 503),
)


def _format_sse_event(event: str, data_json: str) -> str:
    return f"event: {event}\ndata: {data_json}\n\n"


class _AnswerStreamingResponse(StreamingResponse):
    """在发送任务内关闭问答流，包括客户端在发送增量期间断开。"""

    def __init__(self, events: AsyncGenerator[str, None]) -> None:
        self._events = events
        super().__init__(
            events,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            with CancelScope(shield=True):
                await self._events.aclose()


async def _prepare_recall(
    space_id: ResourceId,
    body: RecallRequest,
    storage: AuthorizedStorage,
    dependencies: RecallDependencies,
) -> tuple[SpaceId, Embedder, Reranker | None, RecallQuery]:
    try:
        graph = body.graph.to_core() if body.graph is not None else None
    except ValueError as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "graph")}]
        ) from exc
    space = SpaceId(space_id)
    reranker = dependencies.reranker
    embedder, use_rerank = await resolve_recall_models(
        storage, space, dependencies.embedder, reranker, rerank=body.rerank
    )
    query = RecallQuery(
        body.query,
        top_k=body.top_k,
        reference_time=(
            body.reference_time.timestamp() if body.reference_time is not None else None
        ),
        graph=graph,
        prefer_recent=body.prefer_recent,
        rerank=use_rerank,
        filters=body.filters.to_core() if body.filters is not None else None,
        sources=body.to_source_options(),
    )
    return space, embedder, reranker, query


@router.post(
    "/recall",
    operation_id="recall",
    dependencies=[Depends(require_json)],
    responses=problem_responses(415, 502),
)
async def recall(
    space_id: ResourceId,
    body: RecallRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    storage: AuthorizedStorage,
    clock: ClockDependency,
    dependencies: RecallDependency,
) -> RecallResponse:
    """按相关性召回空间内的可见事实证据。"""
    space, embedder, reranker, query = await _prepare_recall(
        space_id, body, storage, dependencies
    )
    queue = dependencies.usage_queue
    reader = Recall(
        space_id=space,
        storage=storage,
        date_parser=dependencies.require_date_parser(),
        embedder=embedder,
        clock=clock,
        exclude_sensitive=not body.include_sensitive,
        reranker=reranker,
    )
    result, usage = await reader.recall_with_usage(
        query, track_usage=body.track_usage and queue is not None
    )
    response = RecallResponse.from_result(result)
    # Uvicorn 断连后可能静默跳过发送。正文发完再探测会把正常结束也当成断连。
    if usage is not None and queue is not None and not await request.is_disconnected():
        background_tasks.add_task(queue.submit, storage, usage)
    return response


@router.post(
    "/answer",
    operation_id="answer",
    response_class=StreamingResponse,
    dependencies=[Depends(require_json)],
    responses={
        200: {
            "description": "OK",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        **problem_responses(415, 502),
    },
)
async def answer(
    space_id: ResourceId,
    body: AnswerRequest,
    storage: AuthorizedStorage,
    clock: ClockDependency,
    dependencies: AnswerDependency,
) -> StreamingResponse:
    """先推送召回证据，再以 SSE 流式返回基于证据生成的回答。"""
    space, embedder, reranker, query = await _prepare_recall(
        space_id, body, storage, dependencies
    )
    queue = dependencies.usage_queue
    service = Answer(
        space_id=space,
        storage=storage,
        date_parser=dependencies.require_date_parser(),
        embedder=embedder,
        clock=clock,
        llm=dependencies.llm,
        exclude_sensitive=not body.include_sensitive,
        reranker=reranker,
    )
    recall_result, usage = await service.recall_for_answer(
        query, track_usage=body.track_usage and queue is not None
    )
    evidence_payload = RecallResponse.from_result(recall_result).model_dump_json()

    async def event_stream() -> AsyncGenerator[str, None]:
        yield _format_sse_event("evidence", evidence_payload)
        # ASGI 2.3 发送可能静默返回，让 Starlette 的断连监听先处理已就绪的通知。
        await checkpoint()
        if usage is not None and queue is not None:
            await queue.submit(storage, usage)
        async with aclosing(service.stream_answer(query, recall_result)) as events:
            async for event in events:
                if isinstance(event, AnswerDeltaEvent):
                    yield _format_sse_event(
                        "delta",
                        AnswerDeltaEventResponse(text=event.text).model_dump_json(),
                    )
                else:
                    yield _format_sse_event(
                        "done",
                        AnswerDoneEventResponse(
                            answer_status=event.answer_status
                        ).model_dump_json(),
                    )

    return _AnswerStreamingResponse(event_stream())


@router.get("/graph", operation_id="getGraph")
async def get_graph(
    space_id: ResourceId,
    query: Annotated[GraphParams, Query()],
    storage: AuthorizedStorage,
    clock: ClockDependency,
) -> GraphResponse:
    """读取空间内可见的实体关系，按关系条数截断。"""
    spec = GraphQuery(
        entity_types=tuple(dict.fromkeys(query.entity_types)),
        state=query.state,
        exclude_sensitive=not query.include_sensitive,
        search=query.q,
        limit=query.limit,
    )
    at = clock.now()
    async with storage.session(SpaceId(space_id)) as reader:
        rows = await reader.query_graph(spec, reference_time=at)
        nodes: dict[str, GraphNode] = {}
        if not spec.search and not spec.entity_types:
            user_id = Entity.user(reader.space_id).id
            user = (await reader.get_entities((user_id,)))[user_id]
            assert user.created_at is not None
            nodes[user.id.value] = GraphNode(
                entity_id=user.id.value,
                name=user.name,
                entity_type=user.entity_type,
                created_at=utc_datetime(user.created_at),
            )
    edges = []
    for row in rows[: query.limit]:
        for entity_id, name, entity_type, created_at in (
            (
                row.subject_id,
                row.subject_name,
                row.subject_type,
                row.subject_created_at,
            ),
            (row.object_id, row.object_name, row.object_type, row.object_created_at),
        ):
            if entity_id not in nodes:
                nodes[entity_id] = GraphNode(
                    entity_id=entity_id,
                    name=name,
                    entity_type=EntityType(entity_type),
                    created_at=utc_datetime(created_at),
                )
        edges.append(
            GraphEdge(
                fact_id=row.fact_id,
                subject_entity_id=row.subject_id,
                object_entity_id=row.object_id,
                predicate=row.predicate,
                text=row.text,
                kind=row.kind,
                schedule=schedule_response(row.schedule),
                valid_at=temporal_response(row.valid_at),
                invalid_at=temporal_response(row.invalid_at),
                status="history"
                if row.invalid_at is not None and row.invalid_at.value <= at
                else "future"
                if row.valid_at is not None and row.valid_at.value > at
                else "current",
            )
        )
    return GraphResponse(
        nodes=list(nodes.values()),
        edges=edges,
        has_more=len(rows) > query.limit,
        evaluated_at=utc_datetime(at),
    )


@router.get("/facts", operation_id="listFacts")
async def list_facts(
    space_id: ResourceId,
    query: Annotated[FactListQuery, Query()],
    storage: AuthorizedStorage,
    clock: ClockDependency,
) -> FactPage:
    """按有效状态筛选并分页列出可见事实。"""
    scope = FactListScope(
        space_id=space_id,
        state=query.state,
        as_of=query.as_of,
        include_sensitive=query.include_sensitive,
        labels=tuple(sorted(set(query.labels))),
        source=query.source,
        q=query.q,
    )
    async with storage.session(SpaceId(space_id)) as reader:
        cursor = (
            FactPageCursor.decode_for_scope(query.cursor, scope)
            if query.cursor is not None
            else None
        )
        evaluated_at = (
            cursor.evaluated_at
            if cursor is not None
            else query.as_of or utc_datetime(clock.now())
        )
        spec = FactQuery(
            filters=FactFilter(
                state=query.state,
                valid_at=query.as_of.timestamp() if query.as_of is not None else None,
                exclude_sensitive=not query.include_sensitive,
                labels=tuple(map(Label, scope.labels)),
                source=scope.source,
                query=scope.q,
            ),
            after=cursor.position() if cursor is not None else None,
            limit=query.limit + 1,
        )
        facts = await reader.query_facts(spec, reference_time=evaluated_at.timestamp())
    next_cursor = None
    if len(facts) > query.limit:
        last = facts[query.limit - 1]
        next_cursor = FactPageCursor(
            scope=scope,
            evaluated_at=evaluated_at,
            created_at=last.created_at,
            fact_id=last.id.value,
        ).encode()
    return FactPage(
        items=[FactResponse.from_fact(fact) for fact in facts[: query.limit]],
        next_cursor=next_cursor,
        evaluated_at=evaluated_at,
    )


@router.get("/timeline/months", operation_id="listTimelineMonths")
async def list_timeline_months(
    space_id: ResourceId,
    query: Annotated[TimelineMonthsQuery, Query()],
    storage: AuthorizedStorage,
) -> TimelineMonths:
    """按指定时区列出可见时间线主事实覆盖的月份。"""
    async with storage.session(SpaceId(space_id)) as reader:
        months = await reader.query_timeline_months(
            exclude_sensitive=not query.include_sensitive,
            timezone=query.tz,
            calendar_only=query.calendar_only,
        )
    return TimelineMonths(months=list(months))


@router.get("/timeline", operation_id="listTimeline")
async def list_timeline(
    space_id: ResourceId,
    query: Annotated[TimelineQueryParams, Query()],
    storage: AuthorizedStorage,
    clock: ClockDependency,
) -> TimelinePage:
    """按事件发生时间倒序分页读取时间线主事实及其被替代的旧事实链。"""
    scope = TimelineListScope(
        calendar_only=query.calendar_only,
        space_id=space_id,
        include_sensitive=query.include_sensitive,
        since=query.since,
        before=query.before,
    )
    token = query.cursor or query.prev_cursor
    cursor = TimelinePageCursor.decode_for_scope(token, scope) if token else None
    evaluated_at = cursor.evaluated_at if cursor else utc_datetime(clock.now())
    newer = query.prev_cursor is not None
    spec = TimelineQuery(
        calendar_only=query.calendar_only,
        exclude_sensitive=not query.include_sensitive,
        since=query.since.timestamp() if query.since is not None else None,
        before=query.before.timestamp() if query.before is not None else None,
        after=cursor.position() if cursor and not newer else None,
        before_cursor=cursor.position() if cursor and newer else None,
        limit=query.limit + 1,
    )
    next_cursor = prev_cursor = None
    async with storage.session(SpaceId(space_id)) as reader:
        entries = await reader.query_timeline(spec)
        page_entries = entries[-query.limit :] if newer else entries[: query.limit]
        if page_entries:

            def boundary(index: int) -> TimelinePageCursor:
                fact = page_entries[index].fact
                assert fact.valid_at is not None
                return TimelinePageCursor(
                    scope=scope,
                    evaluated_at=evaluated_at,
                    valid_at=fact.valid_at.value,
                    fact_id=fact.id.value,
                )

            first, last = boundary(0), boundary(-1)
            # 多取一条判断请求方向，反向检查避免原游标对应的事实已删除。
            has_more = len(entries) > query.limit
            if newer:
                has_newer = has_more
                has_older = await reader.has_timeline_entries(
                    replace(spec, after=last.position(), before_cursor=None)
                )
            else:
                has_older = has_more
                has_newer = cursor is not None and await reader.has_timeline_entries(
                    replace(spec, after=None, before_cursor=first.position())
                )
            if has_newer:
                prev_cursor = first.encode()
            if has_older:
                next_cursor = last.encode()
    return TimelinePage(
        items=[
            TimelineEntryResponse(
                fact=FactResponse.from_fact(entry.fact),
                superseded=[FactResponse.from_fact(old) for old in entry.superseded],
            )
            for entry in page_entries
        ],
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        evaluated_at=evaluated_at,
    )


@router.get("/facts/{fact_id}", operation_id="getFact")
async def get_fact(
    space_id: ResourceId,
    fact_id: ResourceId,
    storage: AuthorizedStorage,
    include_sensitive: bool = False,
) -> FactResponse:
    """读取可见事实的详情和两条时间线。"""
    fact = await facts.get_fact(
        storage,
        SpaceId(space_id),
        FactId(fact_id),
        exclude_sensitive=not include_sensitive,
    )
    return FactResponse.from_fact(fact)


@router.get("/facts/{fact_id}/changes", operation_id="listFactChanges")
async def list_fact_changes(
    space_id: ResourceId,
    fact_id: ResourceId,
    query: Annotated[FactChangesQuery, Query()],
    storage: AuthorizedStorage,
) -> FactChangePage:
    """分页读取事实的可见变更和截止依据。"""
    scope = ChangeListScope(
        space_id=space_id,
        resource="fact",
        resource_id=fact_id,
        include_sensitive=query.include_sensitive,
    )
    identifier = FactId(fact_id)
    exclude_sensitive = not query.include_sensitive
    async with storage.session(SpaceId(space_id)) as reader:
        if (
            await reader.get_fact(identifier, exclude_sensitive=exclude_sensitive)
            is None
        ):
            raise HTTPException(404, detail="fact_not_found")
        changes = await reader.list_fact_changes(
            identifier,
            after=ChangePageCursor.position_for(query.cursor, scope),
            limit=query.limit + 1,
            exclude_sensitive=exclude_sensitive,
        )
    return FactChangePage.from_changes(changes, scope, query.limit)


@router.get("/messages/{message_id}", operation_id="getMessage")
async def get_message(
    space_id: ResourceId, message_id: ResourceId, storage: AuthorizedStorage
) -> MessageResponse:
    """读取所属空间中的完整会话原文。"""
    identifier = MessageId(message_id)
    async with storage.session(SpaceId(space_id)) as reader:
        messages = await reader.get_messages((identifier,))
    message = messages.get(identifier)
    if message is None:
        raise HTTPException(404, detail="message_not_found")
    return MessageResponse.from_message(message)


@router.delete(
    "/facts/{fact_id}",
    operation_id="deleteFact",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_empty_body)],
)
async def delete_fact(
    space_id: ResourceId, fact_id: ResourceId, storage: AuthorizedStorage
) -> Response:
    """删除指定事实及其派生记录，保留会话原文。"""
    await facts.delete_fact(storage, SpaceId(space_id), FactId(fact_id))
    return Response(status_code=204)

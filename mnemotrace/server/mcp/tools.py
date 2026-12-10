"""将现有记忆用例发布为 MCP 工具。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from jsonschema import Draft202012Validator
from mcp import types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...application.facts import delete_fact, get_fact
from ...application.recall import Recall, RecallQuery, resolve_recall_models
from ...application.sessions import erase_session, get_session
from ...domain.ids import FactId, MessageId, SessionId
from ..dependencies import business_clock, recall_dependencies
from ..paginated_reads import (
    read_operation_page,
    read_session_message_page,
    read_session_page,
)
from ..schemas.common import RFC3339, NonblankText, PageQuery, ResourceId
from ..schemas.memory import (
    FactResponse,
    MessagePage,
    MessageResponse,
    RecallFilterRequest,
    RecallResponse,
)
from ..schemas.operations import (
    OperationListQuery,
    OperationPage,
    OperationResponse,
    RememberRequest,
)
from ..schemas.sessions import SessionPage, SessionResponse
from .access import AuthorizedMcpRequest
from .settings import McpToolName

_MAX_SOURCE_MESSAGES = 128
type _ClientId = Annotated[str, Field(pattern=r"^[!-~]{1,128}$")]
type _SourceBudget = Annotated[int, Field(ge=1, le=16_000)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RememberInput(RememberRequest):
    idempotency_key: _ClientId
    source_id: _ClientId | None = None


class OperationInput(_Input):
    operation_id: ResourceId


class FactInput(_Input):
    fact_id: ResourceId


class SessionInput(_Input):
    session_id: ResourceId


class SessionDetailInput(PageQuery):
    session_id: ResourceId
    include_messages: bool = False
    limit: Annotated[int, Field(ge=1, le=20)] = 10


class RecallInput(_Input):
    query: Annotated[NonblankText, Field(max_length=4096)]
    top_k: Annotated[int, Field(ge=1, le=100)] = 10
    as_of: RFC3339 | None = None
    filters: RecallFilterRequest | None = None
    max_evidence_chars: Annotated[int, Field(ge=1, le=24_000)] = 12_000
    include_source_messages: bool = False
    max_source_chars: _SourceBudget = 8_000


class McpRecallResponse(RecallResponse):
    source_messages: list[MessageResponse] | None = None
    source_messages_truncated: bool = False


class SessionDetail(SessionResponse):
    messages: MessagePage | None = None


class EraseResult(BaseModel):
    deleted: bool


async def _remember(
    call: AuthorizedMcpRequest, body: RememberInput
) -> OperationResponse:
    state = call.request.app.state
    result = await call.operations.submit_mcp(
        owner_id=call.owner_id,
        space_id=call.space_id,
        source_id=body.source_id,
        key=body.idempotency_key,
        messages=tuple(message.to_input() for message in body.messages),
        extraction_timezone=state.extraction_timezone,
        queue_limit=state.queue_limit,
        configured=state.write_configured,
    )
    return OperationResponse.from_operation(result)


async def _get_operation(
    call: AuthorizedMcpRequest, body: OperationInput
) -> OperationResponse:
    item = await call.operations.get(call.owner_id, call.space_id, body.operation_id)
    return OperationResponse.from_operation(item)


async def _list_operations(
    call: AuthorizedMcpRequest, body: OperationListQuery
) -> OperationPage:
    return await read_operation_page(
        call.operations, call.owner_id, call.space_id, body
    )


async def _recall(call: AuthorizedMcpRequest, body: RecallInput) -> McpRecallResponse:
    dependencies = await recall_dependencies(call.request)
    embedder, use_rerank = await resolve_recall_models(
        call.storage, call.space_id, dependencies.embedder, dependencies.reranker
    )
    query = RecallQuery(
        body.query,
        top_k=body.top_k,
        as_of=body.as_of.timestamp() if body.as_of is not None else None,
        rerank=use_rerank,
        filters=body.filters.to_core() if body.filters is not None else None,
        max_evidence_chars=body.max_evidence_chars,
    )
    result = await Recall(
        space_id=call.space_id,
        storage=call.storage,
        embedder=embedder,
        clock=await business_clock(call.request),
        exclude_sensitive=True,
        reranker=dependencies.reranker,
    ).recall(query)
    response = McpRecallResponse.from_result(result)
    if not body.include_source_messages:
        return response

    # 按召回顺序去重并限制读取的 ID 数，整条原文才纳入字符预算。
    ids: dict[MessageId, None] = {}
    for evidence in result.evidence:
        for source in evidence.source_message_ids:
            ids[source] = None
            if len(ids) > _MAX_SOURCE_MESSAGES:
                break
        if len(ids) > _MAX_SOURCE_MESSAGES:
            break
    ordered = tuple(ids)[:_MAX_SOURCE_MESSAGES]
    async with call.storage.session(call.space_id) as reader:
        messages = await reader.get_messages(ordered) if ordered else {}
    remaining = body.max_source_chars
    response.source_messages = []
    response.source_messages_truncated = len(ids) > _MAX_SOURCE_MESSAGES
    for message_id in ordered:
        if (message := messages.get(message_id)) is None:
            continue
        if len(message.content) > remaining:
            response.source_messages_truncated = True
            break
        response.source_messages.append(MessageResponse.from_message(message))
        remaining -= len(message.content)
    return response


async def _get_fact(call: AuthorizedMcpRequest, body: FactInput) -> FactResponse:
    fact = await get_fact(
        call.storage, call.space_id, FactId(body.fact_id), exclude_sensitive=True
    )
    return FactResponse.from_fact(fact)


async def _list_sessions(call: AuthorizedMcpRequest, body: PageQuery) -> SessionPage:
    return await read_session_page(call.storage, call.space_id, body)


async def _get_session(
    call: AuthorizedMcpRequest, body: SessionDetailInput
) -> SessionDetail:
    session_id = SessionId(body.session_id)
    session = await get_session(call.storage, call.space_id, session_id)
    result = SessionResponse.from_registration(session)
    page = (
        await read_session_message_page(
            call.storage,
            call.space_id,
            session_id,
            PageQuery(limit=body.limit, cursor=body.cursor),
        )
        if body.include_messages
        else None
    )
    return SessionDetail(
        session_id=result.session_id, created_at=result.created_at, messages=page
    )


async def _delete_fact(call: AuthorizedMcpRequest, body: FactInput) -> EraseResult:
    await delete_fact(call.storage, call.space_id, FactId(body.fact_id))
    return EraseResult(deleted=True)


async def _erase_session(call: AuthorizedMcpRequest, body: SessionInput) -> EraseResult:
    await erase_session(call.storage, call.space_id, SessionId(body.session_id))
    return EraseResult(deleted=True)


@dataclass(frozen=True)
class Tool:
    """同时声明工具的规范元数据和已校验的调用入口。"""

    schema: types.Tool
    invoke: Callable[[AuthorizedMcpRequest, dict[str, object]], Awaitable[BaseModel]]


def _tool[Input: BaseModel, Output: BaseModel](
    name: McpToolName,
    description: str,
    inputs: type[Input],
    outputs: type[Output],
    run: Callable[[AuthorizedMcpRequest, Input], Awaitable[Output]],
    *,
    read_only: bool = True,
    destructive: bool = False,
) -> Tool:
    schema = types.Tool(
        name=name,
        description=description,
        input_schema=inputs.model_json_schema(),
        output_schema=outputs.model_json_schema(),
        annotations=types.ToolAnnotations(
            read_only_hint=read_only,
            destructive_hint=destructive,
            open_world_hint=False,
            idempotent_hint=not read_only,
        ),
    )
    validator = Draft202012Validator(schema.input_schema)

    async def invoke(call: AuthorizedMcpRequest, raw: dict[str, object]) -> Output:
        if not validator.is_valid(raw):
            raise InvalidToolInput
        try:
            body = inputs.model_validate(raw)
        except ValidationError as exc:
            # 只记录通过校验的目标。调用边界会将错误转为固定文案。
            raise InvalidToolInput from exc
        return await run(call, body)

    return Tool(schema, invoke)


class InvalidToolInput(ValueError):
    """工具参数不符合已发布的输入契约。"""


TOOLS = {
    tool.schema.name: tool
    for tool in (
        _tool(
            "remember",
            "Append durable messages. Returns a queued operation; use get_operation to check completion.",
            RememberInput,
            OperationResponse,
            _remember,
            read_only=False,
        ),
        _tool(
            "get_operation",
            "Check the current status and result of a write.",
            OperationInput,
            OperationResponse,
            _get_operation,
        ),
        _tool(
            "list_operations",
            "List recent write operations, optionally by status or session.",
            OperationListQuery,
            OperationPage,
            _list_operations,
        ),
        _tool(
            "recall",
            "Retrieve facts valid at the requested time. Request original messages only when needed.",
            RecallInput,
            McpRecallResponse,
            _recall,
        ),
        _tool(
            "get_fact",
            "Inspect a fact, its validity and source message identifiers.",
            FactInput,
            FactResponse,
            _get_fact,
        ),
        _tool(
            "list_sessions",
            "List sessions in descending creation time.",
            PageQuery,
            SessionPage,
            _list_sessions,
        ),
        _tool(
            "get_session",
            "Inspect one session. Set include_messages to page through the original messages.",
            SessionDetailInput,
            SessionDetail,
            _get_session,
        ),
        _tool(
            "delete_fact",
            "Permanently delete one fact and retain its original conversation.",
            FactInput,
            EraseResult,
            _delete_fact,
            read_only=False,
            destructive=True,
        ),
        _tool(
            "erase_session",
            "Erase one session, its original messages and facts with no other sources.",
            SessionInput,
            EraseResult,
            _erase_session,
            read_only=False,
            destructive=True,
        ),
    )
}

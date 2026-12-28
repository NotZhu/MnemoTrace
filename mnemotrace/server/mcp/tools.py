"""将现有记忆用例发布为 MCP 工具。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Self

from jsonschema import Draft202012Validator
from mcp import types
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ...application.facts import delete_fact, get_fact
from ...application.recall import (
    DEFAULT_TOP_K,
    MAX_QUERY_CHARS,
    MAX_TOP_K,
    Recall,
    RecallPurpose,
    RecallQuery,
    resolve_recall_models,
)
from ...application.sessions import erase_session, get_session
from ...domain.ids import FactId, SessionId
from ..dependencies import business_clock, recall_dependencies
from ..paginated_reads import (
    read_message_page,
    read_operation_page,
    read_session_page,
)
from ..schemas.common import RFC3339, NonblankText, PageQuery, ResourceId, SessionKey
from ..schemas.memory import (
    FactResponse,
    MessagePage,
    RecallFilterRequest,
    RecallResponse,
    SourceMessageOptions,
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

type _ClientId = Annotated[str, Field(pattern=r"^[!-~]{1,128}$")]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RememberInput(RememberRequest):
    idempotency_key: _ClientId


class OperationInput(_Input):
    operation_id: ResourceId


class FactInput(_Input):
    fact_id: ResourceId


class SessionInput(_Input):
    session_id: SessionKey


class SessionDetailInput(PageQuery):
    session_id: SessionKey
    include_messages: Annotated[bool, Field(strict=True)] = False
    limit: Annotated[int, Field(strict=True, ge=1, le=20)] = 10

    @model_validator(mode="after")
    def validate_message_pagination(self) -> Self:
        if not self.include_messages and (
            "limit" in self.model_fields_set or self.cursor is not None
        ):
            raise ValueError("指定 limit 或 cursor 时须开启 include_messages")
        return self


class RecallInput(_Input, SourceMessageOptions):
    query: Annotated[NonblankText, Field(max_length=MAX_QUERY_CHARS)]
    top_k: Annotated[int, Field(ge=1, le=MAX_TOP_K)] = DEFAULT_TOP_K
    reference_time: RFC3339 | None = None
    prefer_recent: Annotated[bool, Field(strict=True)] = False
    filters: RecallFilterRequest | None = None


class SessionDetail(SessionResponse):
    messages: MessagePage | None = None


class EraseResult(BaseModel):
    deleted: bool


async def _remember(
    call: AuthorizedMcpRequest, body: RememberInput
) -> OperationResponse:
    result = await call.operations.submit(
        owner_id=call.owner_id,
        space_id=call.space_id,
        command=body.to_command(body.idempotency_key),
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


async def _recall(call: AuthorizedMcpRequest, body: RecallInput) -> RecallResponse:
    dependencies = await recall_dependencies(call.request)
    embedder, use_rerank = await resolve_recall_models(
        call.storage, call.space_id, dependencies.embedder, dependencies.reranker
    )
    query = RecallQuery(
        body.query,
        top_k=body.top_k,
        reference_time=(
            body.reference_time.timestamp() if body.reference_time is not None else None
        ),
        rerank=use_rerank,
        prefer_recent=body.prefer_recent,
        filters=body.filters.to_core() if body.filters is not None else None,
        sources=body.to_source_options(),
    )
    result = await Recall(
        purpose=RecallPurpose.CONTEXT,
        space_id=call.space_id,
        storage=call.storage,
        date_parser=dependencies.require_date_parser(),
        embedder=embedder,
        clock=await business_clock(call.request),
        exclude_sensitive=True,
        reranker=dependencies.reranker,
    ).recall(query)
    return RecallResponse.from_result(result, timezone=result.space_timezone)


async def _get_fact(call: AuthorizedMcpRequest, body: FactInput) -> FactResponse:
    fact = await get_fact(
        call.storage, call.space_id, FactId(body.fact_id), exclude_sensitive=True
    )
    return FactResponse.from_fact(fact, timezone=call.timezone)


async def _list_sessions(call: AuthorizedMcpRequest, body: PageQuery) -> SessionPage:
    return await read_session_page(call.storage, call.space_id, body)


async def _get_session(
    call: AuthorizedMcpRequest, body: SessionDetailInput
) -> SessionDetail:
    session_id = SessionId(body.session_id)
    async with call.storage.session(call.space_id) as reader:
        session = await get_session(reader, session_id)
        page = (
            await read_message_page(reader, session_id, body)
            if body.include_messages
            else None
        )
    result = SessionDetail.from_registration(session)
    result.messages = page
    return result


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
            "Append messages. Reuse session_id for a conversation (created on first write), or omit for a new session. Retry with the original arguments and key. Check completion with get_operation.",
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
            "Retrieve across the full timeline. Reference time guides ranking, not filtering. Dates use the space offset and stated precision. Request original messages only when needed. Set include_source_messages=true before specifying source_top_k.",
            RecallInput,
            RecallResponse,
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
            "Inspect a session. Set include_messages=true to retrieve original messages and use limit or cursor.",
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

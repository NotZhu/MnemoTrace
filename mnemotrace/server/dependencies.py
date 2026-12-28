"""定义 HTTP 路由的应用依赖和正文校验。"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Protocol, cast

from fastapi import Depends, HTTPException, Request

from ..application.operations import Operation, OperationStatus, SubmitCommand
from ..application.profile_refresh import PendingRefreshStatus, ProfileRefreshState
from ..domain.ids import SessionId, SpaceId
from ..domain.profile import Profile
from ..ports.dates import DateParser
from ..ports.inference import LLM, Embedder
from ..ports.reranker import Reranker
from ..ports.runtime import Clock
from ..ports.storage import FactChange
from .recall_usage import RecallUsageQueue


class OperationAccess(Protocol):
    """提交写入任务，并在授权空间内读取任务及其事实变更。"""

    async def submit(
        self,
        *,
        owner_id: str,
        space_id: SpaceId,
        command: SubmitCommand,
    ) -> Operation: ...

    async def list(
        self,
        owner_id: str,
        space_id: SpaceId,
        *,
        status: OperationStatus | None,
        session_id: SessionId | None,
        after: int | None,
        limit: int,
    ) -> Sequence[tuple[int, Operation]]: ...

    async def get(
        self, owner_id: str, space_id: SpaceId, operation_id: str
    ) -> Operation: ...

    async def list_fact_changes(
        self,
        owner_id: str,
        space_id: SpaceId,
        operation_id: str,
        *,
        after: int | None,
        limit: int,
        exclude_sensitive: bool,
    ) -> tuple[Operation, Sequence[FactChange]]: ...


class ReadProfile(Protocol):
    """在授权读快照中读取可见画像及其刷新状态。"""

    async def __call__(
        self, owner_id: str, space_id: SpaceId, *, clock: Clock
    ) -> tuple[Profile | None, ProfileRefreshState]: ...


class SubmitProfileRefresh(Protocol):
    """为授权空间提交手动画像刷新。"""

    async def __call__(
        self, owner_id: str, space_id: SpaceId, *, configured: bool
    ) -> PendingRefreshStatus: ...


@dataclass(frozen=True)
class RecallDependencies:
    """提供召回所用的模型和可选的强化队列。"""

    date_parser: DateParser | None
    embedder: Embedder | None
    reranker: Reranker | None
    usage_queue: RecallUsageQueue | None

    def require_date_parser(self) -> DateParser:
        """嵌入模型可用时，服务应已同步装配日期解析器。"""
        if self.date_parser is None:
            raise RuntimeError("已配置嵌入模型但未装配日期解析器")
        return self.date_parser


@dataclass(frozen=True)
class AnswerDependencies(RecallDependencies):
    """提供问答所用的召回依赖与可选补全模型。"""

    llm: LLM | None


async def recall_dependencies(request: Request) -> RecallDependencies:
    """取得应用装配的召回模型和强化队列。"""
    state = request.app.state
    return RecallDependencies(
        date_parser=cast(DateParser | None, state.date_parser),
        embedder=cast(Embedder | None, state.embedder),
        reranker=cast(Reranker | None, state.reranker),
        usage_queue=cast(RecallUsageQueue | None, state.recall_usage),
    )


async def answer_dependencies(request: Request) -> AnswerDependencies:
    """取得应用装配的问答模型、召回模型和强化队列。"""
    state = request.app.state
    return AnswerDependencies(
        date_parser=cast(DateParser | None, state.date_parser),
        embedder=cast(Embedder | None, state.embedder),
        reranker=cast(Reranker | None, state.reranker),
        llm=cast(LLM | None, state.llm),
        usage_queue=cast(RecallUsageQueue | None, state.recall_usage),
    )


async def business_clock(request: Request) -> Clock:
    """取得应用装配的业务时钟。"""
    return cast(Clock, request.app.state.clock)


async def operation_access(request: Request) -> OperationAccess:
    """取得写入任务依赖。"""
    return cast(OperationAccess, request.app.state.operations)


async def profile_reader(request: Request) -> ReadProfile:
    """取得一致读取画像和刷新状态的依赖。"""
    return cast(ReadProfile, request.app.state.read_profile)


async def profile_refresh_submitter(request: Request) -> SubmitProfileRefresh:
    """取得手动提交画像刷新的依赖。"""
    return cast(SubmitProfileRefresh, request.app.state.submit_profile_refresh)


ClockDependency = Annotated[Clock, Depends(business_clock)]
OperationsDependency = Annotated[OperationAccess, Depends(operation_access)]
ProfileReaderDependency = Annotated[ReadProfile, Depends(profile_reader)]
ProfileRefreshDependency = Annotated[
    SubmitProfileRefresh, Depends(profile_refresh_submitter)
]
RecallDependency = Annotated[RecallDependencies, Depends(recall_dependencies)]
AnswerDependency = Annotated[AnswerDependencies, Depends(answer_dependencies)]


async def require_json(request: Request) -> None:
    """为接受 JSON 正文的入口校验媒体类型。"""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if media_type.lower() != "application/json":
        raise HTTPException(415, detail="unsupported_media_type")


async def require_empty_body(request: Request) -> None:
    """校验空正文，同时保留流式字节上限。"""
    has_body = False
    async for chunk in request.stream():
        has_body |= bool(chunk)
    if has_body:
        raise HTTPException(400, detail="unexpected_body")

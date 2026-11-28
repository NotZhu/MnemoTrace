"""编排一次同步记忆写入及提交前复核。"""

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, tzinfo
from typing import Literal

from ..domain.enums import Role
from ..domain.errors import InvalidMessage
from ..domain.ids import MessageId, SessionId, SpaceId
from ..domain.message import Message
from ..ports.inference import LLM, Embedder
from ..ports.runtime import Clock, IdGenerator
from ..ports.storage import (
    FactChange,
    SessionUnavailable,
    SpaceReader,
    SpaceSession,
    Storage,
)
from .adjudication import (
    BatchPairs,
    ComparisonCandidates,
    FactComparison,
    PreparedFact,
    build_batch_pairs,
    compare_facts,
    find_comparison_candidates,
    prepare_facts,
    resolve_known_comparisons,
)
from .extraction import extract_facts, message_reference_time
from .fact_lifecycle import calculate_fact_writes
from .session_summary import RECENT_MESSAGE_WINDOW

_COMPARISON_RETRIES = 1


@dataclass(frozen=True)
class MessageInput:
    """接收批次中的一条原文，event_time 是以 UTC epoch 秒表示的发言时刻。"""

    role: Literal["user", "assistant"]
    content: str
    event_time: float | None = None


class UnrepresentableMessageTime(InvalidMessage):
    """表示指定下标的发言时刻超出抽取时区支持的日历范围。"""

    def __init__(self, message_index: int) -> None:
        super().__init__("消息发言时刻超出支持的日历范围")
        self.message_index = message_index


def validate_message_event_times(
    event_times: Iterable[float | None], *, timezone: tzinfo
) -> None:
    """检查已验证的 UTC 发言时刻能否用抽取时区表示，允许尚未补齐的时刻。"""
    for index, event_time in enumerate(event_times):
        if (
            event_time is not None
            and message_reference_time(event_time, timezone=timezone) is None
        ):
            raise UnrepresentableMessageTime(index)


@dataclass(frozen=True)
class RememberResult:
    """保存已提交的原文标识与实际事实变更。

    Attributes:
        message_ids: 按输入顺序排列的原文标识。
        fact_changes: 按审计游标升序排列的事实变更。
    """

    message_ids: tuple[MessageId, ...]
    fact_changes: tuple[FactChange, ...]


class RememberInvalidated(RuntimeError):
    """表示空间发生擦除，本次请求使用的快照已经失效。"""


class RememberRetryRequired(RuntimeError):
    """表示已用完重判机会，且本次提交尚未开始写入。"""


type RememberStage = Literal["extraction", "embedding", "adjudication", "publish"]


@dataclass(frozen=True)
class RememberOperation:
    """持久写入的接收时刻和事务内完成动作。"""

    received_at: float
    enter_stage: Callable[[RememberStage], None]
    complete: Callable[[SpaceSession, RememberResult], Awaitable[None]]


@dataclass(frozen=True)
class _RememberContext:
    """保存本次使用的已提交前文、新原文和提交前须复核的擦除标记。"""

    received_at: float
    erasure_token: str
    previous: tuple[Message, ...]
    session_summary: str | None
    messages: tuple[Message, ...]


class Remember:
    """为服务端选定的空间编排同步记忆写入。

    Args:
        space_id: 服务端选定的目标空间，存储会话仍会校验访问权。
        storage: 已绑定认证账号的存储端口。
        llm: 装配时已校验配置的结构化补全端口。
        embedder: 装配时已校验配置的嵌入端口。
        clock: 提供 UTC epoch 秒的时钟。
        ids: 提供不可复用标识的生成器。
        timezone: 解释日历日期的时区，默认 UTC。
    """

    def __init__(
        self,
        *,
        space_id: SpaceId,
        storage: Storage,
        llm: LLM,
        embedder: Embedder,
        clock: Clock,
        ids: IdGenerator,
        timezone: tzinfo = UTC,
    ) -> None:
        self._space_id = space_id
        self._storage = storage
        self._llm = llm
        self._embedder = embedder
        self._clock = clock
        self._ids = ids
        self._timezone = timezone

    async def remember(
        self,
        messages: str | Sequence[MessageInput],
        *,
        session_id: SessionId,
        operation: RememberOperation | None = None,
    ) -> RememberResult:
        """在事务外生成事实，在空间写锁保护下复核并发布。

        Args:
            messages: 单条用户文本，或非空的有序消息批次。
            session_id: 绑定空间内已登记的会话标识。
            operation: 后台写入的持久接收信息和事务内完成动作。

        Returns:
            PostgreSQL 确认提交后的原文标识和事实变更。

        Raises:
            InvalidMessage: 消息批次或内容无效。
            LookupError: 无权访问绑定空间。
            SessionUnavailable: 会话不可用。
            RememberInvalidated: 空间擦除使本次快照失效。
            RememberRetryRequired: 锁外重查后，事实版本在发布前再次变化。
            CommitOutcomeUnknown: 写事务进入提交阶段后无法确认结果。
        """
        # 固定本批原文和抽取所需的前文，保留擦除标记供提交前复核。
        context = await _prepare_remember_context(
            self._storage,
            self._space_id,
            session_id,
            messages,
            clock=self._clock,
            ids=self._ids,
            timezone=self._timezone,
            accepted_at=operation.received_at if operation else None,
        )

        # 在写锁外抽取事实、生成向量并完成首次裁决。
        if operation:
            operation.enter_stage("extraction")
        extracted = await extract_facts(
            self._llm,
            context.previous,
            context.messages,
            timezone=self._timezone,
            session_summary=context.session_summary,
        )
        if extracted:
            async with self._storage.session(self._space_id) as reader:
                await _check_remember_snapshot(
                    reader, session_id, context.erasure_token
                )
        if operation:
            operation.enter_stage("embedding")
        prepared = await prepare_facts(
            extracted,
            space_id=self._space_id,
            embedder=self._embedder,
            ids=self._ids,
            received_at=context.received_at,
        )
        if operation:
            operation.enter_stage("adjudication")
        batch_pairs = build_batch_pairs(prepared)
        candidates = ComparisonCandidates({}, ())
        candidate_revision: int | None = None
        if prepared:
            candidate_revision, candidates = await self._candidate_snapshot(
                session_id, context, prepared, batch_pairs
            )
        comparisons = await compare_facts(self._llm, prepared, candidates)

        for attempt in range(_COMPARISON_RETRIES + 1):
            result = await self._try_publish(
                session_id,
                context,
                prepared,
                candidates,
                comparisons,
                candidate_revision=candidate_revision,
                operation=operation,
            )
            if result is not None:
                return result

            if attempt == _COMPARISON_RETRIES:
                break
            if operation:
                operation.enter_stage("adjudication")
            candidate_revision, current = await self._candidate_snapshot(
                session_id, context, prepared, batch_pairs
            )
            resolved = resolve_known_comparisons(
                prepared, current, candidates, comparisons
            )
            if len(resolved) == len(current.pairs):
                comparisons = tuple(resolved[pair] for pair in current.pairs)
            else:
                comparisons = await compare_facts(
                    self._llm, prepared, current, reusable=resolved
                )
            candidates = current

        raise RememberRetryRequired("比较依据再次变化，请重新发起写入")

    async def _candidate_snapshot(
        self,
        session_id: SessionId,
        context: _RememberContext,
        prepared: Sequence[PreparedFact],
        batch_pairs: BatchPairs,
    ) -> tuple[int, ComparisonCandidates]:
        async with self._storage.session(self._space_id) as reader:
            await _check_remember_snapshot(reader, session_id, context.erasure_token)
            revision = await reader.get_fact_revision()
            candidates = await find_comparison_candidates(
                reader,
                prepared,
                embedding_space=self._embedder.embedding_space,
                reference_time=context.received_at,
                batch_pairs=batch_pairs,
            )
            return revision, candidates

    async def _try_publish(
        self,
        session_id: SessionId,
        context: _RememberContext,
        prepared: Sequence[PreparedFact],
        candidates: ComparisonCandidates,
        comparisons: Sequence[FactComparison],
        *,
        candidate_revision: int | None,
        operation: RememberOperation | None,
    ) -> RememberResult | None:
        """持锁复核并发布，候选版本已变时返回 None，留待锁外重判。"""
        if operation:
            operation.enter_stage("publish")
        async with self._storage.session(self._space_id, write=True) as writer:
            await _check_remember_snapshot(writer, session_id, context.erasure_token)
            # 仅保存原文的批次没有事实候选，跳过版本检查。
            if (
                candidate_revision is not None
                and candidate_revision != await writer.get_fact_revision()
            ):
                return None
            changes = await self._publish(
                writer, context, prepared, candidates, comparisons
            )
            result = RememberResult(
                tuple(message.id for message in context.messages), changes
            )
            if operation:
                await operation.complete(writer, result)
        return result

    async def _publish(
        self,
        writer: SpaceSession,
        context: _RememberContext,
        prepared: Sequence[PreparedFact],
        candidates: ComparisonCandidates,
        comparisons: Sequence[FactComparison],
    ) -> tuple[FactChange, ...]:
        if not prepared:
            await writer.append_messages(context.messages)
            return ()

        # 读取重复或矛盾裁决涉及的旧事实证据组，用锁内的最新证据计算变更。
        existing = candidates.existing_facts
        evidence_ids = tuple(
            dict.fromkeys(
                fact_id
                for comparison in comparisons
                if comparison.verdict in ("duplicate", "conflict")
                for fact_id in comparison.pair
                if fact_id in existing
            )
        )
        groups = (
            await writer.get_fact_support_groups(evidence_ids) if evidence_ids else {}
        )
        if groups.keys() != set(evidence_ids):
            raise RuntimeError("写会话中旧候选的证据组读取不完整")
        changed_at = max(self._clock.now(), context.received_at)
        writes = calculate_fact_writes(
            prepared,
            comparisons,
            existing_facts=existing,
            existing_support_groups=groups,
            changed_at=changed_at,
        )

        # 原文和实际产生的事实变更在同一事务内提交，零变更也保留原文。
        await writer.append_messages(context.messages)
        if not writes.facts:
            return ()
        if writes.entities:
            existing_entities = await writer.get_entities(
                tuple(entity.id for entity in writes.entities)
            )
            for entity in writes.entities:
                if entity.id not in existing_entities:
                    await writer.upsert_entity(entity)
        changes = await writer.save_facts(
            writes.facts,
            changed_at=changed_at,
            support_groups=writes.support_groups,
            cutoff_triggers=writes.cutoff_triggers,
        )
        if writes.vectors:
            await writer.upsert_vectors(
                tuple(writes.vectors.items()),
                embedding_space=self._embedder.embedding_space,
            )

        return changes


async def _check_remember_snapshot(
    reader: SpaceReader, session_id: SessionId, erasure_token: str
) -> None:
    if not await reader.has_session(session_id):
        raise SessionUnavailable("会话不可用")
    if await reader.get_erasure_token() != erasure_token:
        raise RememberInvalidated("空间发生擦除，本次写入已失效")


async def _prepare_remember_context(
    storage: Storage,
    space_id: SpaceId,
    session_id: SessionId,
    messages: str | Sequence[MessageInput],
    *,
    clock: Clock,
    ids: IdGenerator,
    timezone: tzinfo = UTC,
    accepted_at: float | None = None,
) -> _RememberContext:
    """校验新消息，在一个只读快照里授权并读取抽取前文。

    Args:
        storage: 已绑定认证账号的存储端口。
        space_id: 目标空间。
        session_id: 已登记的会话。
        messages: 单条用户文本或按提交顺序排列的消息批次。
        clock: 提供同步请求的 UTC epoch 接收时刻。
        ids: 提供本批尚未入库的原文标识。
        timezone: 抽取解释日历日期所用的时区。
        accepted_at: 后台任务已持久化的接收时间。

    Returns:
        供后续抽取和提交复核复用的输入。

    Raises:
        InvalidMessage: 批次或其中的消息无效。
        LookupError: 无权访问空间，或会话在该空间内不可用。
    """
    received_at = accepted_at if accepted_at is not None else clock.now()
    inputs = (
        (MessageInput("user", messages),) if isinstance(messages, str) else messages
    )
    if not isinstance(inputs, Sequence) or not inputs:
        raise InvalidMessage("消息批次须为非空的有序序列")

    prepared = tuple(
        _prepare_message(item, space_id, session_id, received_at, ids)
        for item in inputs
    )
    validate_message_event_times(
        (message.event_time for message in prepared), timezone=timezone
    )
    async with storage.session(space_id) as reader:
        if not await reader.has_session(session_id):
            raise SessionUnavailable("会话不可用")
        erasure_token = await reader.get_erasure_token()
        previous = tuple(await reader.last_messages(session_id, RECENT_MESSAGE_WINDOW))
        summary = await reader.get_session_summary(session_id)
    return _RememberContext(received_at, erasure_token, previous, summary, prepared)


def _prepare_message(
    item: MessageInput,
    space_id: SpaceId,
    session_id: SessionId,
    received_at: float,
    ids: IdGenerator,
) -> Message:
    if not isinstance(item, MessageInput):
        raise InvalidMessage("批次成员须为 MessageInput")
    try:
        role = Role(item.role)
    except ValueError:
        raise InvalidMessage("role 须为 user 或 assistant") from None
    message = Message(
        id=ids.new_message_id(),
        space_id=space_id,
        session_id=session_id,
        role=role,
        content=item.content,
        event_time=received_at if item.event_time is None else item.event_time,
        recorded_at=received_at,
    )
    try:
        message.content.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidMessage("原文须能编码为 UTF-8") from None
    if "\x00" in message.content:
        raise InvalidMessage("原文不能含空字符")
    return message

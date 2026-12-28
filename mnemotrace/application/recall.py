"""从已授权空间召回事实证据，按需批量补充来源原文。"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import KW_ONLY, dataclass
from enum import Enum
from math import exp2
from typing import Literal
from zoneinfo import ZoneInfo

from ..domain._validation import optional_timestamp, require_tuple, require_type
from ..domain.enums import Source
from ..domain.errors import DomainError
from ..domain.fact import Fact
from ..domain.ids import EntityId, FactId, MessageId, SpaceId
from ..domain.message import Message
from ..domain.salience import FactSalience, effective_salience
from ..domain.temporal import FactKind, Schedule, TemporalValue, epoch
from ..domain.temporal_match import TemporalIntent, TemporalQuery, temporal_match
from ..domain.values import EntityRef, Label, Predicate
from ..ports.dates import DateParser, DateParserUnavailable
from ..ports.inference import Embedder, InferenceError, validate_embedding_batch
from ..ports.queries import FactFilter
from ..ports.reranker import Reranker
from ..ports.runtime import Clock
from ..ports.storage import SpaceReader, Storage
from .graph_recall import GraphRecallOptions, graph_ranking
from .ranking import rrf_scores
from .temporal_query import fallback_direction, resolve_temporal_query

DEFAULT_TOP_K = 15
MAX_TOP_K = 100
MAX_QUERY_CHARS = 4096
DEFAULT_SOURCE_TOP_K = 3
_MAX_SOURCE_CHARS = 8_000
_MAX_CONTEXT_EVIDENCE_CHARS = 12_000
_MAX_SOURCE_MESSAGES = 128
DEFAULT_VECTOR_MIN_COSINE = 0.5
_RRF_K = 60
_LOG = logging.getLogger(__name__)
_DATE_BUDGET_SECONDS = 0.1
_TEMPORAL_WEIGHT = 0.20
_RECENCY_WEIGHT = 0.05
_RECENCY_HALF_LIFE_SECONDS = 30 * 86_400

type RecallDegradedReason = Literal[
    "embedding_timeout", "reranker_timeout", "date_parser_unavailable"
]
type RecallModelUnavailableCode = Literal[
    "embedding_not_configured", "reranker_not_configured"
]


class RecallModelUnavailable(RuntimeError):
    """服务缺少本次召回所需的模型。"""

    def __init__(self, code: RecallModelUnavailableCode) -> None:
        super().__init__(code)
        self.code = code


async def resolve_recall_models(
    storage: Storage,
    space_id: SpaceId,
    embedder: Embedder | None,
    reranker: Reranker | None,
    *,
    rerank: bool | None = None,
) -> tuple[Embedder, bool]:
    """确定查询模型和重排策略，并优先报告空间访问错误。"""
    use_rerank = reranker is not None if rerank is None else rerank
    if embedder is None or (use_rerank and reranker is None):
        async with storage.session(space_id):
            raise RecallModelUnavailable(
                "embedding_not_configured"
                if embedder is None
                else "reranker_not_configured"
            )
    return embedder, use_rerank


@dataclass(frozen=True)
class RecallFilters:
    """限制参与召回的事实。

    Attributes:
        labels: 匹配任意一项即可的标签，空元组不限。
        source: 事实创建来源，省略时不限。

    Raises:
        ValueError: 标签或来源不是对应的领域值。
    """

    labels: tuple[Label, ...] = ()
    source: Source | None = None

    def __post_init__(self) -> None:
        require_tuple(self.labels, Label, "labels")
        if self.source is not None:
            require_type(self.source, Source, "source")


class RecallPurpose(Enum):
    """普通检索保留候选，模型上下文需要限制事实正文总长度。"""

    RETRIEVAL = "retrieval"
    CONTEXT = "context"


@dataclass(frozen=True)
class SourceOptions:
    """指定从最终排名靠前的多少条事实补充原文。"""

    top_k: int = DEFAULT_SOURCE_TOP_K

    def __post_init__(self) -> None:
        if type(self.top_k) is not int or not 1 <= self.top_k <= MAX_TOP_K:
            raise ValueError(f"source_top_k 须为 1 至 {MAX_TOP_K} 的整数")


@dataclass(frozen=True)
class RecallQuery:
    """保存已校验的召回查询及排序和证据选项。

    Attributes:
        query: 去除首尾空白的查询文本，原文本最长 4096 个字符。
        top_k: 最多返回的证据条数，取 1 至 100。
        reference_time: 以 UTC epoch 秒表示的查询参考时刻，省略时使用当前时间。
        rerank: 是否使用已装配的重排器计算候选相关性。
        graph: 图召回设置，省略时使用普通召回。
        prefer_recent: 是否小幅优先近期生效的候选。
        filters: 筛选候选事实的标签和来源。
        sources: 原文补充选项，省略时只返回事实。

    Raises:
        ValueError: 查询文本或选项无效。
    """

    query: str
    _: KW_ONLY
    top_k: int = DEFAULT_TOP_K
    reference_time: float | None = None
    rerank: bool = False
    graph: GraphRecallOptions | None = None
    prefer_recent: bool = False
    filters: RecallFilters | None = None
    sources: SourceOptions | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "query", _validate_query(self.query))
        if type(self.top_k) is not int or not 1 <= self.top_k <= MAX_TOP_K:
            raise ValueError(f"top_k 须为 1 至 {MAX_TOP_K} 的整数")
        if self.sources is not None and not isinstance(self.sources, SourceOptions):
            raise ValueError("sources 须为 SourceOptions 或 None")
        if type(self.rerank) is not bool:
            raise ValueError("rerank 须为布尔值")
        if self.graph is not None and not isinstance(self.graph, GraphRecallOptions):
            raise ValueError("graph 须为 GraphRecallOptions 或 None")
        if type(self.prefer_recent) is not bool:
            raise ValueError("prefer_recent 须为布尔值")
        if self.filters is not None and not isinstance(self.filters, RecallFilters):
            raise ValueError("filters 须为 RecallFilters 或 None")
        object.__setattr__(
            self,
            "reference_time",
            optional_timestamp(self.reference_time, "reference_time", DomainError),
        )


@dataclass(frozen=True)
class RecallRelation:
    """保存实体关系事实的两个端点及规范谓词。"""

    subject_id: EntityId
    predicate: Predicate
    object_entity_id: EntityId


@dataclass(frozen=True)
class RecallEvidence:
    """保存可见事实及其有效区间和来源标识。"""

    fact_id: FactId
    text: str
    kind: FactKind
    schedule: Schedule | None
    valid_at: TemporalValue | None
    invalid_at: TemporalValue | None
    source_message_ids: tuple[MessageId, ...]
    relation: RecallRelation | None = None

    @classmethod
    def from_fact(cls, fact: Fact) -> "RecallEvidence":
        """从领域事实投影召回证据。"""
        relation = (
            RecallRelation(
                fact.subject.entity_id, fact.predicate, fact.object.entity_id
            )
            if isinstance(fact.object, EntityRef)
            else None
        )
        return cls(
            fact.id,
            fact.text,
            fact.kind,
            fact.schedule,
            fact.valid_at,
            fact.invalid_at,
            fact.provenance,
            relation,
        )


@dataclass(frozen=True)
class RecallResult:
    """保存证据、降级原因、实际重排状态、查询参考时刻及正文截断状态。"""

    evidence: tuple[RecallEvidence, ...]
    degraded_reasons: tuple[RecallDegradedReason, ...] = ()
    rerank_applied: bool = False
    truncated: bool = False
    source_messages: tuple[Message, ...] | None = None
    source_messages_truncated: bool = False
    reference_time: float | None = None
    space_timezone: str = "UTC"


@dataclass(frozen=True)
class RecallUsage:
    """保存最终证据及后台复核所需的原读快照信息。"""

    space_id: SpaceId
    fact_ids: tuple[FactId, ...]
    erasure_token: str
    exclude_sensitive: bool


class Recall:
    """独立装配的只读召回用例。

    Args:
        space_id: 服务端选定的空间，存储会话仍会校验访问权。
        storage: 已绑定认证账号的存储端口。
        date_parser: 由调用方创建并负责关闭的共享日期解析器。
        embedder: 与事实向量使用相同嵌入空间的查询端口。
        clock: 提供 UTC epoch 秒的时钟。
        purpose: 召回结果用于普通检索还是模型上下文。
        exclude_sensitive: 由服务端设置，受限调用为真。
        reranker: 由服务端装配且获准接收候选正文的可选重排端口。
        vector_min_cosine: 向量候选的最低余弦分数，包含阈值本身。

    Raises:
        ValueError: 缺少查询嵌入模型、可见性选项无效或余弦阈值越界。
    """

    def __init__(
        self,
        *,
        space_id: SpaceId,
        storage: Storage,
        date_parser: DateParser,
        embedder: Embedder,
        clock: Clock,
        purpose: RecallPurpose = RecallPurpose.RETRIEVAL,
        exclude_sensitive: bool = False,
        reranker: Reranker | None = None,
        vector_min_cosine: float = DEFAULT_VECTOR_MIN_COSINE,
    ) -> None:
        if embedder is None:
            raise ValueError("Memory 需要配置嵌入模型")
        if not isinstance(purpose, RecallPurpose):
            raise TypeError("purpose 须为 RecallPurpose")
        if type(exclude_sensitive) is not bool:
            raise ValueError("exclude_sensitive 须为布尔值")
        if (
            isinstance(vector_min_cosine, bool)
            or not isinstance(vector_min_cosine, (int, float))
            or not -1 <= vector_min_cosine <= 1
        ):
            raise ValueError("vector_min_cosine 须为 -1 至 1 之间的有限数")
        self._purpose = purpose
        self._space_id = space_id
        self._storage = storage
        self._date_parser = date_parser
        self._embedder = embedder
        self._clock = clock
        self._exclude_sensitive = exclude_sensitive
        self._reranker = reranker
        self._vector_min_cosine = float(vector_min_cosine)

    async def recall(self, query: RecallQuery) -> RecallResult:
        """按查询相关性召回空间内的可见事实。

        Args:
            query: 已校验的召回查询及选项。

        Returns:
            按相关性排列的事实证据及可选的降级原因。

        Raises:
            ValueError: 显式开启重排但未装配重排器。
            LookupError: 无权访问绑定空间。
            InferenceError: 推理端口请求失败或返回无效结果。
        """
        result, _ = await self.recall_with_usage(query, track_usage=False)
        return result

    async def recall_with_usage(
        self,
        query: RecallQuery,
        *,
        track_usage: bool,
    ) -> tuple[RecallResult, RecallUsage | None]:
        """执行只读召回，按服务端策略返回可异步强化的证据凭据。"""
        if not isinstance(query, RecallQuery):
            raise TypeError("query 须为 RecallQuery")
        if type(track_usage) is not bool:
            raise ValueError("track_usage 须为布尔值")
        requested_reranker = self._reranker if query.rerank else None
        if query.rerank and requested_reranker is None:
            raise ValueError("开启重排需要装配重排器")
        filters = query.filters
        fact_filter = FactFilter(
            state="all",
            exclude_sensitive=self._exclude_sensitive,
            labels=filters.labels if filters is not None else (),
            source=filters.source if filters is not None else None,
        )
        if query.reference_time is None:
            is_live_query = True
            reference_time = self._clock.now()
        else:
            is_live_query = False
            reference_time = query.reference_time

        # 授权通过后释放数据库连接，再并行解析日期和生成查询向量。
        async with self._storage.session(self._space_id) as authorized:
            space_timezone = authorized.space_timezone
        query_vector, temporal, date_parse_failed = await self._prepare_query(
            query.query, reference_time, space_timezone
        )
        inference_failure: RecallDegradedReason | None = (
            "embedding_timeout" if query_vector is None else None
        )
        active_reranker = requested_reranker if query_vector is not None else None
        erasure_token = None
        async with self._storage.session(self._space_id) as reader:
            use_salience = is_live_query and reader.memory_decay
            rrf_ranking = await self._retrieve_candidates(
                reader,
                query,
                query_vector,
                fact_filter=fact_filter,
                reference_time=reference_time,
            )
            if not rrf_ranking:
                return RecallResult(
                    evidence=(),
                    degraded_reasons=_degraded_reasons(
                        inference_failure, date_parse_failed
                    ),
                    source_messages=() if query.sources is not None else None,
                    reference_time=reference_time,
                    space_timezone=space_timezone,
                ), None
            # 只有后续不会改变 RRF 顺序时，才可提前取 Top-K。
            use_rrf_only = (
                active_reranker is None
                and not query.prefer_recent
                and not use_salience
                and temporal.intent is TemporalIntent.NONE
            )
            if active_reranker is not None:
                rrf_ranking = rrf_ranking[: _rerank_candidate_limit(query.top_k)]
            elif use_rrf_only:
                rrf_ranking = rrf_ranking[: query.top_k]
            rrf_scores_by_id = dict(rrf_ranking)
            candidate_fact_ids = tuple(rrf_scores_by_id)
            facts = await reader.get_facts(
                candidate_fact_ids, exclude_sensitive=self._exclude_sensitive
            )
            salience = (
                await reader.get_salience(
                    candidate_fact_ids, exclude_sensitive=self._exclude_sensitive
                )
                if use_salience
                else None
            )
            if (
                use_salience
                and track_usage
                and not inference_failure
                and not date_parse_failed
            ):
                erasure_token = await reader.get_erasure_token()

        if use_rrf_only:
            ranked_fact_ids = candidate_fact_ids
            rerank_applied = False
        else:
            ranked_fact_ids, rerank_applied, rerank_failure = await _rank_candidates(
                query.query,
                rrf_scores_by_id,
                facts,
                reranker=active_reranker,
                temporal=temporal,
                zone=ZoneInfo(space_timezone),
                use_recency=query.prefer_recent,
                salience=salience,
                reference_time=reference_time,
            )
            inference_failure = inference_failure or rerank_failure
        reasons = _degraded_reasons(inference_failure, date_parse_failed)
        final_ids, truncated = _select_evidence_ids(
            ranked_fact_ids, facts, top_k=query.top_k, purpose=self._purpose
        )
        evidence = tuple(
            RecallEvidence.from_fact(facts[fact_id]) for fact_id in final_ids
        )
        usage = None
        if final_ids and erasure_token is not None and not reasons:
            usage = RecallUsage(
                space_id=self._space_id,
                fact_ids=final_ids,
                erasure_token=erasure_token,
                exclude_sensitive=self._exclude_sensitive,
            )
        messages = None
        sources_truncated = False
        if query.sources is not None:
            messages, sources_truncated = await self._source_messages(
                evidence[: query.sources.top_k]
            )
        return RecallResult(
            evidence=evidence,
            degraded_reasons=reasons,
            rerank_applied=rerank_applied,
            truncated=truncated,
            source_messages=messages,
            source_messages_truncated=sources_truncated,
            reference_time=reference_time,
            space_timezone=space_timezone,
        ), usage

    async def _prepare_query(
        self, text: str, reference_time: float, timezone: str
    ) -> tuple[Sequence[float] | None, TemporalQuery, bool]:
        """并行准备查询向量与时间意图，分别保留两条路径的降级状态。"""
        temporal_task = asyncio.create_task(
            self._resolve_dates(text, reference_time, timezone)
        )
        try:
            try:
                vectors = await self._embedder.embed((text,))
            except TimeoutError:
                query_vector = None
            else:
                (query_vector,) = validate_embedding_batch(
                    vectors, expected_count=1, dimension=self._embedder.dim
                )
            temporal, date_parse_failed = await temporal_task
        except BaseException:
            temporal_task.cancel()
            await asyncio.gather(temporal_task, return_exceptions=True)
            raise
        return query_vector, temporal, date_parse_failed

    async def _resolve_dates(
        self, text: str, reference_time: float, timezone: str
    ) -> tuple[TemporalQuery, bool]:
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _DATE_BUDGET_SECONDS
            async with asyncio.timeout_at(deadline):
                query = await resolve_temporal_query(
                    text, reference_time, timezone, self._date_parser
                )
                # 同步构建日历窗口时事件循环无法触发超时回调。
                if loop.time() >= deadline:
                    raise TimeoutError
                return query, False
        except (DateParserUnavailable, TimeoutError) as error:
            _LOG.warning("日期解析不可用 reason=%s", type(error).__name__)
            return fallback_direction(text, reference_time), True

    async def _source_messages(
        self, evidence: tuple[RecallEvidence, ...]
    ) -> tuple[tuple[Message, ...], bool]:
        """按最终排名与来源顺序去重，整条选取授权空间内的原文。"""
        ids: dict[MessageId, None] = {}
        for item in evidence:
            for source in item.source_message_ids:
                ids[source] = None
                if len(ids) > _MAX_SOURCE_MESSAGES:
                    break
            if len(ids) > _MAX_SOURCE_MESSAGES:
                break
        if not ids:
            return (), False
        ordered = tuple(ids)[:_MAX_SOURCE_MESSAGES]
        # 重排期间不占用数据库连接，来源消息在此期间可能已被擦除。
        async with self._storage.session(self._space_id) as reader:
            messages = await reader.get_messages(ordered)
        remaining = _MAX_SOURCE_CHARS
        selected: list[Message] = []
        for mid in ordered:
            message = messages.get(mid)
            if message is None or len(message.content) > remaining:
                continue
            selected.append(message)
            remaining -= len(message.content)
        return tuple(selected), len(selected) < len(ids)

    async def _retrieve_candidates(
        self,
        reader: SpaceReader,
        query: RecallQuery,
        query_vector: Sequence[float] | None,
        *,
        fact_filter: FactFilter,
        reference_time: float,
    ) -> list[tuple[FactId, float]]:
        per_channel_limit = _channel_candidate_limit(query.top_k)
        semantic_hits: Sequence[tuple[FactId, float]] = ()
        if query_vector is not None:
            semantic_hits = await reader.search_vectors(
                query_vector,
                per_channel_limit,
                filters=fact_filter,
                reference_time=reference_time,
                embedding_space=self._embedder.embedding_space,
                min_score=self._vector_min_cosine,
            )
        semantic_ids = tuple(fact_id for fact_id, _ in semantic_hits)
        lexical_hits = await reader.search_lexical(
            query.query,
            per_channel_limit,
            filters=fact_filter,
            reference_time=reference_time,
            semantic_ids=semantic_ids,
        )
        lexical_ids = tuple(fact_id for fact_id, _ in lexical_hits)
        graph_ids = (
            await graph_ranking(
                reader,
                query.graph,
                lexical_ids,
                semantic_ids,
                filters=fact_filter,
                reference_time=reference_time,
                edge_budget=_graph_edge_budget(query.top_k),
            )
            if query.graph is not None
            else ()
        )
        return rrf_scores(
            lexical_ids=lexical_ids,
            semantic_ids=semantic_ids,
            graph_ids=graph_ids,
            rank_constant=_RRF_K,
        )


async def _rank_candidates(
    query_text: str,
    rrf_scores_by_id: Mapping[FactId, float],
    facts: Mapping[FactId, Fact],
    *,
    reranker: Reranker | None,
    temporal: TemporalQuery,
    zone: ZoneInfo,
    use_recency: bool,
    salience: Mapping[FactId, FactSalience] | None,
    reference_time: float,
) -> tuple[tuple[FactId, ...], bool, RecallDegradedReason | None]:
    candidate_fact_ids = tuple(rrf_scores_by_id)
    rerank_scores_by_id = None
    degraded_reason: RecallDegradedReason | None = None
    if reranker is not None and len(candidate_fact_ids) > 1:
        documents = tuple(
            (fact_id, facts[fact_id].text) for fact_id in candidate_fact_ids
        )
        try:
            ranked = await reranker.rerank(query_text, documents)
        except TimeoutError:
            degraded_reason = "reranker_timeout"
        else:
            rerank_scores_by_id = _relevance_scores(candidate_fact_ids, ranked)
    relevance_scores_by_id = (
        rrf_scores_by_id if rerank_scores_by_id is None else rerank_scores_by_id
    )

    def ranking_key(fact_id: FactId) -> tuple[float, float]:
        relevance = relevance_scores_by_id[fact_id]
        fact = facts[fact_id]
        match = temporal_match(fact, temporal, reference_time, zone)
        recency = _recency(epoch(fact.valid_at), reference_time) if use_recency else 0.0
        salience_factor = (
            effective_salience(fact, salience.get(fact_id), reference_time)
            if salience is not None
            else 1.0
        )
        return _ranking_score(relevance, match, recency, salience_factor), relevance

    ranked_fact_ids = tuple(sorted(candidate_fact_ids, key=ranking_key, reverse=True))
    return ranked_fact_ids, rerank_scores_by_id is not None, degraded_reason


def _select_evidence_ids(
    ranked_ids: tuple[FactId, ...],
    facts: Mapping[FactId, Fact],
    *,
    top_k: int,
    purpose: RecallPurpose,
) -> tuple[tuple[FactId, ...], bool]:
    """返回 Top-K 内能完整放入的前缀，仅上下文字符预算导致的截断需要标记。"""
    selected = ranked_ids[:top_k]
    if purpose is RecallPurpose.CONTEXT:
        remaining = _MAX_CONTEXT_EVIDENCE_CHARS
        for position, fact_id in enumerate(selected):
            remaining -= len(facts[fact_id].text)
            if remaining < 0:
                return selected[:position], True
    return selected, False


def _validate_query(query: str) -> str:
    if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"查询须为最多 {MAX_QUERY_CHARS} 个字符的字符串")
    query = query.strip()
    if not query or "\x00" in query:
        raise ValueError("查询须为非空且不含空字符的字符串")
    try:
        query.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("查询须能编码为 UTF-8") from exc
    return query


def _channel_candidate_limit(top_k: int) -> int:
    return min(200, max(32, 4 * top_k))


def _rerank_candidate_limit(top_k: int) -> int:
    return min(100, max(20, 2 * top_k))


def _graph_edge_budget(top_k: int) -> int:
    return min(200, 8 * top_k)


def _degraded_reasons(
    inference: RecallDegradedReason | None, date_parse_failed: bool
) -> tuple[RecallDegradedReason, ...]:
    reasons = (inference,) if inference else ()
    return (*reasons, "date_parser_unavailable") if date_parse_failed else reasons


def _recency(valid_at: float | None, reference_time: float) -> float:
    if valid_at is None or valid_at > reference_time:
        return 0.0
    return exp2(-(reference_time - valid_at) / _RECENCY_HALF_LIFE_SECONDS)


def _ranking_score(
    score: float, match: float, recency: float, salience_factor: float
) -> float:
    return (
        score
        * (1 + _TEMPORAL_WEIGHT * match + _RECENCY_WEIGHT * recency)
        * salience_factor
    )


def _relevance_scores(
    candidates: Sequence[FactId], ranked: object
) -> dict[FactId, float]:
    if (
        not isinstance(ranked, Sequence)
        or isinstance(ranked, (str, bytes, bytearray))
        or len(ranked) != len(candidates)
    ):
        raise InferenceError("重排须为每条候选返回一个相关性分数")
    allowed = set(candidates)
    scores: dict[FactId, float] = {}
    for item in ranked:
        if not isinstance(item, tuple) or len(item) != 2:
            raise InferenceError("重排须返回事实标识与相关性分数对")
        fact_id, score = item
        if (
            not isinstance(fact_id, FactId)
            or fact_id not in allowed
            or fact_id in scores
        ):
            raise InferenceError("重排返回了重复或不属于本次候选的事实标识")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not 0 <= score <= 1
        ):
            raise InferenceError("重排相关性分数须为 0 到 1 之间的有限数")
        scores[fact_id] = float(score)
    return scores

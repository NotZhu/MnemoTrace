"""验证 Python 召回入口的行为。"""

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from mnemotrace import (
    GraphRecallOptions,
    Memory,
    RecallFilters,
    RecallQuery,
    RecallResult,
    SourceOptions,
)
from mnemotrace.adapters.dates import Text2DateParser
from mnemotrace.application.recall import (
    Recall,
    RecallPurpose,
    _candidates_within_boost,
    _channel_candidate_limit,
    _graph_edge_budget,
    _recency_bonus,
    _rerank_candidate_limit,
    _score_with_boosts,
)
from mnemotrace.application.temporal_query import resolve_temporal_query
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.enums import Role, Source
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import FactId, MessageId, SessionId, SpaceId
from mnemotrace.domain.message import Message
from mnemotrace.domain.salience import FactSalience
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from mnemotrace.domain.temporal_match import temporal_match
from mnemotrace.domain.values import EntityRef, LiteralValue, Predicate
from mnemotrace.ports.inference import InferenceError
from mnemotrace.ports.storage import SpaceSession
from tests.ports.fakes import (
    FakeClock,
    FakeEmbedder,
    FakeIdGenerator,
    FakeLLM,
    FakeSpaceSession,
    FakeStorage,
)

from ..ports.decision import FakeDecision

_SPACE = Space(SpaceId("recall"), "owner", "召回测试", 0.0)
_SUBJECT = Entity(_SPACE.id, "合成主体")
_RANKING_OPTIONS = ((False, False), (True, False), (False, True), (True, True))


class _UnexpectedEmbedder(FakeEmbedder):
    """验证边界拒绝的请求不会发给嵌入端口。"""

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        raise AssertionError("无效或未授权的查询不能请求嵌入模型")


def _fact(identifier: str, text: str) -> Fact:
    return Fact(
        kind=FactKind.STATE,
        id=FactId(identifier),
        space_id=_SPACE.id,
        subject=EntityRef(_SUBJECT.id),
        predicate=Predicate("preference"),
        object=LiteralValue(text),
        text=text,
        valid_at=None,
        invalid_at=None,
        created_at=10.0,
        expired_at=None,
        provenance=(),
        labels=(),
        sensitive=False,
        source=Source.MANUAL,
    )


@pytest.mark.anyio
async def test_date_to_fact_score() -> None:
    zone = ZoneInfo("Asia/Shanghai")
    now = 1780243200.125
    parser = Text2DateParser()
    try:
        query = await resolve_temporal_query("今年还有什么安排", now, zone.key, parser)
    finally:
        await parser.aclose()
    plan = replace(
        _fact("plan", "计划出差"),
        kind=FactKind.PLAN,
        valid_at=TemporalValue(1780243100, TimePrecision.SECOND),
        schedule=Schedule(deadline=TemporalValue(1780243300, TimePrecision.SECOND)),
    )
    assert temporal_match(plan, query, now, zone) == 1
    assert (
        temporal_match(
            replace(plan, schedule=Schedule(deadline=plan.valid_at)), query, now, zone
        )
        == 0
    )


def test_read_only_recall_combines_independent_hits() -> None:
    """同一事实只返回一次，任一通道的独占命中也可返回。"""
    storage, embedder = FakeStorage(), FakeEmbedder()
    reader = Memory.for_recall(
        space_id=_SPACE.id, storage=storage, embedder=embedder, clock=FakeClock()
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        semantic = _fact("a", "部署前检查变更记录")
        lexical = _fact("b", "MT-042 涉及发布流程")
        shared = _fact("z", "MT-042")
        weak = _fact("weak", "无关事项")
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((semantic, lexical, shared, weak), changed_at=10.0)
            await writer.upsert_vectors(
                (
                    (semantic.id, (1.0, 0.0)),
                    (shared.id, (0.9, 0.3)),
                    (weak.id, (0.0, 1.0)),
                ),
                embedding_space=embedder.embedding_space,
            )

        result = await reader.recall(RecallQuery("MT-042", top_k=5))
        assert [item.fact_id for item in result.evidence] == [
            shared.id,
            semantic.id,
            lexical.id,
        ]
        assert result.evidence[0].text == shared.text
        assert (
            await reader.recall(RecallQuery("MT-042", top_k=1))
        ).evidence == result.evidence[:1]
        assert (
            await reader.recall(RecallQuery("MT-042", top_k=5, prefer_recent=True))
            == result
        )

    asyncio.run(exercise())


@pytest.mark.parametrize("lexical_position", (60, 61))
def test_recall_uses_vector_rank_before_lexical_and_rerank_cutoffs(
    lexical_position: int,
) -> None:
    """仅按标识排在词法边界两侧的同分事实，都能以双路命中进入重排。"""
    storage, embedder = FakeStorage(), FakeEmbedder()
    target = _fact(f"term-{lexical_position:02}", "发布规范")
    lexical = tuple(
        _fact(f"term-{index:02}", "发布规范")
        for index in range(1, 62)
        if index != lexical_position
    )
    semantic = tuple(_fact(f"vector-{index}", "部署流程") for index in range(22))

    class Reranker:
        async def rerank(
            self, query: str, documents: Sequence[tuple[FactId, str]]
        ) -> Sequence[tuple[FactId, float]]:
            assert len(documents) == 30
            assert documents[0][0] == target.id
            return [(fact_id, float(fact_id == target.id)) for fact_id, _ in documents]

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((*lexical, *semantic, target), changed_at=10.0)
            await writer.upsert_vectors(
                (
                    *((item.id, (1.0, 0.0)) for item in semantic),
                    (target.id, (0.8, 0.6)),
                ),
                embedding_space=embedder.embedding_space,
            )
        reader = Memory.for_recall(
            space_id=_SPACE.id,
            storage=storage,
            embedder=embedder,
            clock=FakeClock(),
            reranker=Reranker(),
        )
        result = await reader.recall(RecallQuery("发布规范", top_k=15, rerank=True))
        assert result.rerank_applied
        assert result.evidence[0].fact_id == target.id

    asyncio.run(exercise())


def test_recall_boosts_only_visible_facts_within_the_relevance_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新近度和显著度只调整已授权、能进入截断线的候选。"""
    storage, embedder, clock = FakeStorage(), FakeEmbedder(), FakeClock()
    now = clock.now()
    old = now - 90 * 86_400
    text = "发布规范"
    candidates = tuple(_fact(identifier, text) for identifier in "abcdef")
    unknown, backfill, recent, fourth, fifth, sixth = candidates
    backfill = replace(
        backfill, valid_at=TemporalValue(old, TimePrecision.SECOND), created_at=now
    )
    recent = replace(recent, valid_at=TemporalValue(now, TimePrecision.SECOND))
    salience_before = FactSalience(2.5, now)
    strong = replace(
        _fact("strong", text), valid_at=TemporalValue(old, TimePrecision.SECOND)
    )
    hidden = replace(
        _fact("0-hidden", text),
        valid_at=TemporalValue(now, TimePrecision.SECOND),
        sensitive=True,
    )
    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=embedder,
        clock=clock,
        exclude_sensitive=True,
    )
    reads: list[tuple[FactId, ...]] = []
    salience_reads: list[tuple[FactId, ...]] = []
    get_facts = FakeSpaceSession.get_facts
    get_salience = FakeSpaceSession.get_salience

    async def record_load(
        session: FakeSpaceSession,
        ids: Sequence[FactId],
        *,
        exclude_sensitive: bool = False,
    ) -> Mapping[FactId, Fact]:
        reads.append(tuple(ids))
        return await get_facts(session, ids, exclude_sensitive=exclude_sensitive)

    monkeypatch.setattr(FakeSpaceSession, "get_facts", record_load)

    async def record_salience(
        session: FakeSpaceSession,
        ids: Sequence[FactId],
        *,
        exclude_sensitive: bool = False,
    ) -> Mapping[FactId, FactSalience]:
        assert exclude_sensitive
        salience_reads.append(tuple(ids))
        return await get_salience(session, ids, exclude_sensitive=exclude_sensitive)

    monkeypatch.setattr(FakeSpaceSession, "get_salience", record_salience)

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts(
                (
                    unknown,
                    backfill,
                    recent,
                    fourth,
                    fifth,
                    sixth,
                    strong,
                    hidden,
                ),
                changed_at=now,
            )
            await writer.upsert_vectors(
                ((strong.id, (1.0, 0.0)),), embedding_space=embedder.embedding_space
            )
            await writer.save_salience(
                {item.id: salience_before for item in (recent, hidden)}
            )

        baseline = await reader.recall(RecallQuery(text, top_k=3))
        baseline_ids = (strong.id, unknown.id, backfill.id)
        assert tuple(hit.fact_id for hit in baseline.evidence) == baseline_ids
        assert (
            await reader.recall(RecallQuery(text, top_k=3, prefer_recent=False))
            == baseline
        )

        preferred = await reader.recall(RecallQuery(text, top_k=3, prefer_recent=True))
        assert tuple(hit.fact_id for hit in preferred.evidence) == (
            strong.id,
            recent.id,
            unknown.id,
        )
        boost_ids = (*baseline_ids, recent.id, fourth.id, fifth.id)
        assert reads == [baseline_ids, baseline_ids, boost_ids]
        assert salience_reads == []
        monkeypatch.setattr(
            storage.sessions[_SPACE.id], "_space", replace(_SPACE, memory_decay=True)
        )
        assert await reader.recall(RecallQuery(text, top_k=3)) == preferred
        assert (
            await reader.recall(RecallQuery(text, top_k=3, prefer_recent=True))
            == preferred
        )
        assert salience_reads == [boost_ids, boost_ids]
        # 指定 reference_time 时跳过显著度读取，但 prefer_recent 仍基于 reference_time 生效。
        assert (
            await reader.recall(RecallQuery(text, top_k=3, reference_time=now))
            == baseline
        )
        assert (
            await reader.recall(
                RecallQuery(text, top_k=3, reference_time=now, prefer_recent=True)
            )
            == preferred
        )
        assert salience_reads == [boost_ids, boost_ids]
        with_usage_result, usage = await reader.recall_with_usage(
            RecallQuery(text, top_k=3, reference_time=now), track_usage=True
        )
        assert with_usage_result == baseline and usage is None
        async with storage.session(_SPACE.id) as session:
            assert await session.get_salience((recent.id,), exclude_sensitive=True) == {
                recent.id: salience_before
            }

    asyncio.run(exercise())


def test_recall_includes_historical_future_and_unknown_start_facts() -> None:
    """召回不按时间硬切，历史、未来与未知起点的可见事实均可进入候选。"""
    storage, embedder, clock = FakeStorage(), FakeEmbedder(), FakeClock()
    now = clock.now()
    text = "发布规范"
    unknown = _fact("a-unknown", text)
    current = replace(
        _fact("b-current", text),
        valid_at=TemporalValue(now - 10.0, TimePrecision.SECOND),
    )
    expired = replace(
        _fact("c-expired", text),
        valid_at=TemporalValue(now - 100.0, TimePrecision.SECOND),
        invalid_at=TemporalValue(now - 10.0, TimePrecision.SECOND),
        expired_at=now - 10.0,
    )
    future = replace(
        _fact("d-future", text),
        valid_at=TemporalValue(now + 100.0, TimePrecision.SECOND),
    )
    reader = Memory.for_recall(
        space_id=_SPACE.id, storage=storage, embedder=embedder, clock=clock
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((unknown, current, expired, future), changed_at=now)

        live = await reader.recall(RecallQuery(text, top_k=10))
        assert live.reference_time == now
        assert {item.fact_id for item in live.evidence} == {
            unknown.id,
            current.id,
            expired.id,
            future.id,
        }
        replayed = await reader.recall(
            RecallQuery(text, top_k=10, reference_time=now - 50.0)
        )
        assert replayed.reference_time == now - 50.0
        assert {item.fact_id for item in replayed.evidence} == {
            unknown.id,
            current.id,
            expired.id,
            future.id,
        }

    asyncio.run(exercise())


def test_ranking_cutoff_includes_the_exact_maximum_boost_boundary() -> None:
    """最高加成正好达到截断线时，候选仍可能保留。"""
    ranking = [(FactId("a"), 1.05), (FactId("b"), 1.0), (FactId("c"), 0.99)]
    assert _candidates_within_boost(ranking, 1) == ranking[:2]
    assert _candidates_within_boost(ranking, 5) == ranking


@pytest.mark.parametrize(
    ("age_days", "factor"),
    ((None, 1.0), (-7, 1.0), (0, 1.05), (30, 1.025), (90, 1.00625)),
)
def test_recency_score_uses_a_thirty_day_half_life(
    age_days: int | None, factor: float
) -> None:
    """未知起点与未来起点为中性，已知历史起点的加成按半衰期变化。"""
    now = FakeClock().now()
    valid_at = None if age_days is None else now - age_days * 86_400
    assert _score_with_boosts(
        0.02, _recency_bonus(valid_at, now), 0.0
    ) == pytest.approx(0.02 * factor)


@pytest.mark.parametrize(
    ("recency_bonus", "normalized_salience", "factor"),
    ((0.0, 0.0, 1.0), (0.0, 0.25, 1.0125), (0.02, 0.2, 1.03), (0.05, 1.0, 1.05)),
)
def test_recency_and_salience_share_the_boost_cap(
    recency_bonus: float, normalized_salience: float, factor: float
) -> None:
    """两种信号可以叠加，整体加成至多 5%。"""
    assert _score_with_boosts(
        0.02, recency_bonus, normalized_salience
    ) == pytest.approx(0.02 * factor)


@pytest.mark.parametrize(("prefer_recent", "memory_decay"), _RANKING_OPTIONS)
def test_recall_boosts_after_scoring_the_bounded_rrf_pool(
    prefer_recent: bool, memory_decay: bool
) -> None:
    """加成可把外部分数第六的候选提入 Top-5，池外候选不送重排。"""
    storage = FakeStorage()
    candidates = tuple(
        replace(
            _fact(f"{index:02}", "发布规范"),
            valid_at=TemporalValue(
                100.0 if index in (5, 21) else 100.0 - 90 * 86_400, TimePrecision.SECOND
            ),
        )
        for index in range(25)
    )
    boosted = prefer_recent or memory_decay

    class ScoredReranker:
        async def rerank(
            self, query: str, documents: Sequence[tuple[FactId, str]]
        ) -> Sequence[tuple[FactId, float]]:
            assert query == "发布规范"
            assert tuple(documents) == tuple(
                (candidate.id, candidate.text) for candidate in candidates[:20]
            )
            return tuple(
                (fact_id, 0.9 if i < 4 else 0.6 if i == 4 else 0.59 if i == 5 else 0.1)
                for i, (fact_id, _) in reversed(tuple(enumerate(documents)))
            )

    memory = Memory(
        decision=FakeDecision(),
        space_id=_SPACE.id,
        storage=storage,
        llm=FakeLLM(),
        embedder=FakeEmbedder(),
        clock=FakeClock(),
        ids=FakeIdGenerator(),
        reranker=ScoredReranker(),
    )

    async def exercise() -> None:
        await storage.create_space(replace(_SPACE, memory_decay=memory_decay))
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts(candidates, changed_at=10.0)
            await writer.save_salience(
                {candidates[index].id: FactSalience(2.0, 100.0) for index in (5, 21)}
            )

        result = await memory.recall(
            RecallQuery("发布规范", top_k=5, rerank=True, prefer_recent=prefer_recent),
        )
        assert tuple(item.fact_id for item in result.evidence) == (
            *(item.id for item in candidates[:4]),
            candidates[5 if boosted else 4].id,
        )
        assert result.degraded_reason is None
        assert result.rerank_applied
        replayed = await memory.recall(
            RecallQuery(
                "发布规范",
                top_k=5,
                reference_time=100.0,
                rerank=True,
                prefer_recent=True,
            )
        )
        assert tuple(item.fact_id for item in replayed.evidence) == (
            *(item.id for item in candidates[:4]),
            candidates[5].id,
        )
        replayed_no_recency = await memory.recall(
            RecallQuery(
                "发布规范",
                top_k=5,
                reference_time=100.0,
                rerank=True,
                prefer_recent=False,
            )
        )
        assert tuple(item.fact_id for item in replayed_no_recency.evidence) == tuple(
            item.id for item in candidates[:5]
        )

    asyncio.run(exercise())


def test_recall_skips_reranking_for_a_single_candidate() -> None:
    """候选池只有一条时直接返回证据，不调用外部重排器。"""
    storage = FakeStorage()
    only_fact = _fact("only", "发布规范")

    class UnexpectedReranker:
        async def rerank(
            self, query: str, documents: Sequence[tuple[FactId, str]]
        ) -> Sequence[tuple[FactId, float]]:
            raise AssertionError("单个候选无须调用重排器")

    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=FakeClock(),
        reranker=UnexpectedReranker(),
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((only_fact,), changed_at=10.0)
        result = await reader.recall(RecallQuery("发布规范", rerank=True))
        assert tuple(item.fact_id for item in result.evidence) == (only_fact.id,)
        assert result.degraded_reason is None
        assert not result.rerank_applied

    asyncio.run(exercise())


@pytest.mark.parametrize("embedding_times_out", (True, False), ids=("embed", "rank"))
@pytest.mark.parametrize(("prefer_recent", "memory_decay"), _RANKING_OPTIONS)
def test_recall_reports_inference_timeout_and_keeps_the_expected_order(
    embedding_times_out: bool,
    prefer_recent: bool,
    memory_decay: bool,
) -> None:
    """嵌入超时走词法，重排超时保留 RRF，空结果也报告降级。"""
    storage = FakeStorage()
    semantic = _fact("a", "部署前检查变更记录")
    lexical = replace(
        _fact("b", "发布规范"),
        valid_at=None
        if embedding_times_out
        else TemporalValue(100, TimePrecision.SECOND),
    )
    shared = replace(
        _fact("z", "发布规范"),
        valid_at=TemporalValue(100, TimePrecision.SECOND)
        if embedding_times_out
        else None,
    )
    boosted = prefer_recent or memory_decay

    class QueryEmbedder(FakeEmbedder):
        async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
            if embedding_times_out:
                raise TimeoutError("合成嵌入超时")
            return await super().embed(texts)

    class TimeoutReranker:
        async def rerank(
            self, query: str, documents: Sequence[tuple[FactId, str]]
        ) -> Sequence[tuple[FactId, float]]:
            assert not embedding_times_out
            assert tuple(fact_id for fact_id, _ in documents) == (
                shared.id,
                semantic.id,
                lexical.id,
            )
            raise TimeoutError("合成重排超时")

    embedder = QueryEmbedder()
    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=embedder,
        clock=FakeClock(),
        reranker=TimeoutReranker(),
    )

    async def exercise() -> None:
        await storage.create_space(replace(_SPACE, memory_decay=memory_decay))
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((semantic, lexical, shared), changed_at=10.0)
            await writer.upsert_vectors(
                ((semantic.id, (1.0, 0.0)), (shared.id, (0.7, 0.3))),
                embedding_space=embedder.embedding_space,
            )
            target = shared if embedding_times_out else lexical
            await writer.save_salience({target.id: FactSalience(3.0, 100.0)})

        result = await reader.recall(
            RecallQuery("发布规范", top_k=2, rerank=True, prefer_recent=prefer_recent),
        )
        ids = [item.fact_id for item in result.evidence]
        assert not result.rerank_applied
        if embedding_times_out:
            assert ids == (
                [shared.id, lexical.id] if boosted else [lexical.id, shared.id]
            )
            assert result.degraded_reason == "embedding_timeout"
            assert await reader.recall(
                RecallQuery("未命中", rerank=True, prefer_recent=prefer_recent),
            ) == RecallResult((), "embedding_timeout", reference_time=100.0)
        else:
            assert ids == [shared.id, lexical.id if boosted else semantic.id]
            assert result.degraded_reason == "reranker_timeout"

    asyncio.run(exercise())


def test_recall_rejects_unconfigured_reranking_before_embedding() -> None:
    """显式开启未装配的重排器时报告配置错误。"""
    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=FakeStorage(),
        embedder=_UnexpectedEmbedder(),
        clock=FakeClock(),
    )
    with pytest.raises(ValueError, match="装配重排器"):
        asyncio.run(reader.recall(RecallQuery("发布规范", rerank=True)))


@pytest.mark.parametrize(
    "vectors",
    (
        None,
        (),
        (None,),
        ((),),
        ((1.0, 0.0), (1.0, 0.0)),
        (0.25,),
        (b"12",),
        ((1.0,),),
        ((1.0, 0.0, 0.0),),
        (("1", 0.0),),
        ((True, 0.0),),
        ((float("nan"), 0.0),),
        ((float("inf"), 0.0),),
        ((10**400, 0.0),),
        ((-0.0, 0.0),),
    ),
    ids=(
        "missing-batch",
        "empty-batch",
        "missing-vector",
        "empty-vector",
        "extra-vector",
        "scalar",
        "bytes-vector",
        "short-vector",
        "long-vector",
        "text-component",
        "bool-component",
        "nan-component",
        "infinite-component",
        "overflowing-component",
        "zero-vector",
    ),
)
def test_recall_rejects_an_invalid_query_embedding(vectors: object) -> None:
    """无效查询嵌入在打开候选读会话前报告推理错误。"""

    class AuthOnlyStorage(FakeStorage):
        opened = False

        @asynccontextmanager
        async def session(
            self, space_id: SpaceId, *, write: bool = False
        ) -> AsyncIterator[SpaceSession]:
            assert not self.opened, "无效查询嵌入不应打开候选读会话"
            self.opened = True
            async with super().session(space_id, write=write) as session:
                yield session

    class InvalidEmbedder(FakeEmbedder):
        async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
            return cast(Sequence[Sequence[float]], vectors)

    storage = AuthOnlyStorage()
    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=InvalidEmbedder(),
        clock=FakeClock(),
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        with pytest.raises(InferenceError, match="嵌入"):
            await reader.recall(RecallQuery("发布规范"))

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "ranking",
    (
        (("a", 0.5),),
        (("a", 0.5), ("b", 0.5), ("foreign", 0.7)),
        (("a", 0.5), ("b", 0.5), ("a", 0.7)),
        (("a", 0.5), ("b", 0.5), ("c", float("nan"))),
        (("a", 0.5), ("b", 0.5), ("c", float("inf"))),
        (("a", 0.5), ("b", 0.5), ("c", True)),
        (("a", 0.5), ("b", 0.5), ("c", -0.1)),
        (("a", 0.5), ("b", 0.5), ("c", 1.1)),
    ),
    ids=("missing", "foreign", "duplicate", "nan", "inf", "bool", "negative", "over"),
)
def test_recall_rejects_invalid_reranking(
    ranking: tuple[tuple[str, float], ...],
) -> None:
    """候选外标识、重复和超量都报告推理错误。"""
    storage = FakeStorage()

    class InvalidReranker:
        async def rerank(
            self, query: str, documents: Sequence[tuple[FactId, str]]
        ) -> Sequence[tuple[FactId, float]]:
            return tuple((FactId(identifier), score) for identifier, score in ranking)

    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=FakeClock(),
        reranker=InvalidReranker(),
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts(
                tuple(_fact(identifier, "发布规范") for identifier in ("a", "b", "c")),
                changed_at=10.0,
            )
        with pytest.raises(InferenceError, match="重排"):
            await reader.recall(RecallQuery("发布规范", top_k=2, rerank=True))

    asyncio.run(exercise())


def test_recall_query_normalizes_text_and_uses_default_options() -> None:
    query = RecallQuery("  发布规范  ")
    assert query.query == "发布规范"
    assert query.top_k == 15
    assert query.reference_time is None
    assert not query.rerank
    assert query.graph is None
    assert not query.prefer_recent
    assert query.filters is None
    assert query.sources is None


@pytest.mark.parametrize(
    ("top_k", "channel_limit", "rerank_limit", "edge_budget"),
    (
        (1, 32, 20, 8),
        (11, 44, 22, 88),
        (24, 96, 48, 192),
        (25, 100, 50, 200),
        (49, 196, 98, 200),
        (50, 200, 100, 200),
        (100, 200, 100, 200),
    ),
)
def test_recall_candidate_budget_bounds(
    top_k: int, channel_limit: int, rerank_limit: int, edge_budget: int
) -> None:
    assert _channel_candidate_limit(top_k) == channel_limit
    assert _rerank_candidate_limit(top_k) == rerank_limit
    assert _graph_edge_budget(top_k) == edge_budget


@pytest.mark.parametrize(
    "minimum", (True, "0.5", float("nan"), float("inf"), -1.1, 1.1)
)
def test_recall_rejects_invalid_cosine_threshold(minimum: object) -> None:
    with pytest.raises(ValueError, match="vector_min_cosine"):
        Memory.for_recall(
            space_id=_SPACE.id,
            storage=FakeStorage(),
            embedder=_UnexpectedEmbedder(),
            clock=FakeClock(),
            vector_min_cosine=cast(float, minimum),
        )


def test_recall_includes_vectors_at_the_configured_cosine_threshold() -> None:
    storage, embedder, clock = FakeStorage(), FakeEmbedder(), FakeClock()
    exact = _fact("exact", "精确匹配")
    similar = _fact("similar", "近似匹配")
    unrelated = _fact("unrelated", "其他主题")
    default = Memory.for_recall(
        space_id=_SPACE.id, storage=storage, embedder=embedder, clock=clock
    )
    strict = Memory(
        decision=FakeDecision(),
        space_id=_SPACE.id,
        storage=storage,
        llm=FakeLLM(),
        embedder=embedder,
        clock=clock,
        ids=FakeIdGenerator(),
        vector_min_cosine=1.0,
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((exact, similar, unrelated), changed_at=10.0)
            await writer.upsert_vectors(
                (
                    (exact.id, (1.0, 0.0)),
                    (similar.id, (3.0, 4.0)),
                    (unrelated.id, (0.0, 1.0)),
                ),
                embedding_space=embedder.embedding_space,
            )
        query = RecallQuery("词法无命中")
        default_result = await default.recall(query)
        strict_result = await strict.recall(query)
        assert tuple(item.fact_id for item in default_result.evidence) == (
            exact.id,
            similar.id,
        )
        assert tuple(item.fact_id for item in strict_result.evidence) == (exact.id,)

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("query", "top_k", "reference_time"),
    [
        (" \t ", 1, None),
        ("带\x00空字符", 1, None),
        ("x" * 4097, 1, None),
        ("\ud800", 1, None),
        ("发布规范", True, None),
        ("发布规范", 0, None),
        ("发布规范", 101, None),
        ("发布规范", 1, float("nan")),
        ("发布规范", 1, float("inf")),
        ("发布规范", 1, True),
        ("发布规范", 1, 10**400),
    ],
    ids=[
        "blank",
        "nul",
        "too-long",
        "unicode",
        "bool-limit",
        "zero-limit",
        "large-limit",
        "nan",
        "infinity",
        "bool-time",
        "overflow-time",
    ],
)
def test_recall_query_rejects_invalid_text_limit_and_time(
    query: str, top_k: int, reference_time: float | None
) -> None:
    with pytest.raises(ValueError):
        RecallQuery(query, top_k=top_k, reference_time=reference_time)


def test_recall_query_requires_typed_graph_options_and_filters() -> None:
    with pytest.raises(ValueError, match="GraphRecallOptions"):
        RecallQuery("发布规范", graph=cast(GraphRecallOptions, {}))
    with pytest.raises(ValueError, match="RecallFilters"):
        RecallQuery("发布规范", filters=cast(RecallFilters, {}))


@pytest.mark.parametrize("invalid", (1, "true", None))
def test_recall_query_requires_boolean_ranking_options(invalid: object) -> None:
    with pytest.raises(ValueError, match="prefer_recent"):
        RecallQuery("发布规范", prefer_recent=cast(bool, invalid))
    with pytest.raises(ValueError, match="rerank"):
        RecallQuery("发布规范", rerank=cast(bool, invalid))


def test_recall_rejects_invalid_track_usage_before_accessing_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = FakeStorage()

    def unexpected_session(*args: object, **kwargs: object) -> None:
        raise AssertionError("无效的 track_usage 不能打开存储会话")

    monkeypatch.setattr(storage, "session", unexpected_session)
    reader = Memory.for_recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=_UnexpectedEmbedder(),
        clock=FakeClock(),
    )
    with pytest.raises(ValueError, match="track_usage"):
        asyncio.run(
            reader.recall_with_usage(
                RecallQuery("发布规范"), track_usage=cast(bool, "false")
            )
        )


def test_recall_returns_empty_evidence_for_no_hits() -> None:
    """已授权的空空间可以正常查询。"""
    storage = FakeStorage()
    reader = Memory.for_recall(
        space_id=_SPACE.id, storage=storage, embedder=FakeEmbedder(), clock=FakeClock()
    )

    async def exercise() -> None:
        await storage.create_space(_SPACE)
        assert (await reader.recall(RecallQuery("发布规范"))).evidence == ()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("first_size", "top_k", "count", "truncated"),
    [
        (12_000, 1, 1, False),
        (12_001, 3, 0, True),
        (11_998, 3, 1, True),
        (11_990, 3, 3, False),
    ],
)
def test_context_budget_keeps_and_tracks_reranked_prefix(
    first_size: int, top_k: int, count: int, truncated: bool
) -> None:
    """按 Unicode 码点保留完整前缀，不越过放不下的事实。"""
    storage = FakeStorage()
    first = _fact("b", "预算".ljust(first_size, "🙂"))
    second = _fact("c", "预算 第二条更长")
    last = _fact("a", "预算")

    class FixedReranker:
        async def rerank(
            self, query: str, documents: Sequence[tuple[FactId, str]]
        ) -> Sequence[tuple[FactId, float]]:
            scores = {first.id: 0.9, second.id: 0.8, last.id: 0.7}
            return tuple((fact_id, scores[fact_id]) for fact_id, _ in documents)

    reader = Recall(
        purpose=RecallPurpose.CONTEXT,
        space_id=_SPACE.id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=FakeClock(),
        reranker=FixedReranker(),
    )

    async def exercise() -> None:
        await storage.create_space(replace(_SPACE, memory_decay=True))
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((last, first, second), changed_at=10.0)
        order = (first.id, second.id, last.id)
        expected = order[:count]
        result, usage = await reader.recall_with_usage(
            RecallQuery("预算", rerank=True, top_k=top_k),
            track_usage=True,
        )
        assert result.rerank_applied
        assert result.truncated is truncated
        assert tuple(item.fact_id for item in result.evidence) == expected
        assert (usage.fact_ids if usage else ()) == expected
        no_hits = await reader.recall(RecallQuery("无关查询", sources=SourceOptions()))
        assert not no_hits.evidence and not no_hits.truncated
        assert no_hits.source_messages == ()

    asyncio.run(exercise())


@pytest.mark.parametrize("rank", (False, True, 0, -1, 101, 1.5, "5"))
def test_source_options_reject_invalid_rank(rank: object) -> None:
    with pytest.raises(ValueError, match="source_top_k"):
        SourceOptions(top_k=cast(int, rank))


@pytest.mark.anyio
async def test_source_selection_follows_final_rank_and_fact_budget() -> None:
    storage, embedder = FakeStorage(), FakeEmbedder()
    reader = Memory.for_recall(
        space_id=_SPACE.id, storage=storage, embedder=embedder, clock=FakeClock()
    )
    await storage.create_space(_SPACE)
    session = SessionId("s")
    messages = tuple(
        Message(
            MessageId(key),
            _SPACE.id,
            session,
            Role.USER,
            key * (7998 if key == "a" else 1),
            None,
            1.0,
        )
        for key in "abc"
    )
    async with storage.session(_SPACE.id, write=True) as writer:
        await writer.register_session(session)
        await writer.append_messages(messages)
        await writer.upsert_entity(_SUBJECT)
        facts = tuple(
            replace(
                _fact(key, ("合成消息" + key).ljust(6001, key)),
                source=Source.EXTRACTED,
                provenance=(messages[0].id, messages[i].id),
            )
            for i, key in enumerate("bc", 1)
        )
        await writer.save_facts(facts, changed_at=10.0)
    query = RecallQuery("合成消息", sources=SourceOptions())
    both = await reader.recall(query)
    assert len(both.evidence) == 2 and both.source_messages
    assert sum(len(m.content) for m in both.source_messages) == 8000
    assert not both.source_messages_truncated
    first = both.evidence[0]
    assert tuple(m.id for m in both.source_messages) == (
        *first.source_message_ids,
        both.evidence[1].source_message_ids[-1],
    )
    one = await reader.recall(replace(query, sources=SourceOptions(top_k=1)))
    assert (
        one.evidence == both.evidence
        and one.source_messages == both.source_messages[:2]
    )
    context = Recall(
        space_id=_SPACE.id,
        storage=storage,
        embedder=embedder,
        clock=FakeClock(),
        purpose=RecallPurpose.CONTEXT,
    )
    clipped = await context.recall(query)
    assert clipped.truncated and clipped.source_messages == one.source_messages
    assert not clipped.source_messages_truncated
    assert len(clipped.evidence) == 1 and not both.truncated

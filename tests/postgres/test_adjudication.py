"""验证真库候选和事实计算结果的原子保存与擦除。"""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.application.adjudication import compare_facts
from mnemotrace.application.fact_decision import FactComparison
from mnemotrace.application.fact_lifecycle import calculate_fact_writes
from mnemotrace.application.fact_matching import (
    build_batch_pairs,
    find_comparison_candidates,
)
from mnemotrace.application.fact_preparation import prepare_facts
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.ids import FactId, SessionId
from mnemotrace.domain.temporal import TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, LiteralValue, Predicate
from mnemotrace.ports.storage import CutoffTrigger

from ..inference.adjudication_samples import candidate
from ..ports.decision import FakeDecision
from ..ports.fakes import FakeEmbedder, FakeIdGenerator
from .conftest import PgDatabase
from .sample import fact, message, pool, run, space

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("lexical_position", (6, 7))
def test_write_candidates_fuse_both_routes_and_limit_total(
    database: PgDatabase,
    lexical_position: int,
) -> None:
    """向量第六名在词法同分截断前获优先，融合后两路独占命中也能入选。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope, sibling = space(), space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            await storage.create_space(sibling)
            user, project = Entity.user(scope.id), Entity(scope.id, "星河项目")
            predicate = Predicate("project_owner")
            shared = replace(
                fact(user, f"terms-{lexical_position:02}", text="星河项目归属用户"),
                predicate=predicate,
            )
            lexical = tuple(
                replace(
                    fact(project, f"terms-{index:02}", text=shared.text),
                    predicate=predicate,
                    object=EntityRef(user.id),
                )
                for index in range(1, 13)
                if index != lexical_position
            )
            vectors = tuple(
                fact(project, f"semantic-{index:02}", text="语义近邻")
                for index in range(11)
            )
            foreign_entity = Entity.user(sibling.id)
            foreign = fact(foreign_entity, "foreign", text=shared.text)
            embedding = FakeEmbedder()
            async with storage.session(sibling.id, write=True) as writer:
                await writer.upsert_entity(foreign_entity)
                await writer.save_facts((foreign,), changed_at=20.0)
                await writer.upsert_vectors(
                    ((foreign.id, (1.0, 0.0)),),
                    embedding_space=embedding.embedding_space,
                )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(user)
                await writer.upsert_entity(project)
                await writer.save_facts((shared, *lexical, *vectors), changed_at=20.0)
                await writer.upsert_vectors(
                    (
                        (shared.id, (9.0, 4.0)),
                        *((item.id, (3.0, 4.0)) for item in lexical),
                        *((item.id, (1.0, 0.0)) for item in vectors[:5]),
                        *((item.id, (4.0, 3.0)) for item in vectors[5:]),
                    ),
                    embedding_space=embedding.embedding_space,
                )
            prepared = await prepare_facts(
                (
                    candidate(
                        "source",
                        text=shared.text,
                        predicate=predicate.value,
                        start=30.0,
                    ),
                ),
                space_id=scope.id,
                embedder=embedding,
                ids=FakeIdGenerator(),
                received_at=30.0,
            )
            async with storage.session(scope.id) as reader:
                result = await find_comparison_candidates(
                    reader,
                    prepared,
                    embedding_space=embedding.embedding_space,
                )
            expected = {item.id for item in (shared, *lexical[:2], *vectors[:3])}
            assert result.existing_facts.keys() == expected
            assert [old for _, old in result.pairs] == sorted(
                expected, key=lambda fact_id: fact_id.value
            )

    run(exercise())


def test_lexical_cosine_filters_after_limit_before_fusion(database: PgDatabase) -> None:
    """词法第六名压缩到第二名，第七名不补位，向量第四名进入融合结果。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            user = Entity.user(scope.id)
            embedder = FakeEmbedder()
            text = "星河项目用英文"
            terms = tuple(fact(user, f"term-{i}", text=text) for i in range(1, 8))
            vectors = tuple(
                fact(user, f"vector-{i}", text="语义近邻") for i in range(6)
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(user)
                await writer.save_facts((*terms, *vectors), changed_at=20.0)
                # 第一条无向量，第二条只有其他嵌入空间的向量。
                await writer.upsert_vectors(
                    ((terms[1].id, (1.0, 0.0, 0.0)),), embedding_space="other"
                )
                await writer.upsert_vectors(
                    (
                        (terms[2].id, (0.0, 1.0)),
                        (terms[3].id, (1.0, 1.0)),
                        (terms[4].id, (2.9, 4.0)),
                        (terms[5].id, (3.0, 4.0)),
                        (terms[6].id, (1.0, 1.0)),
                        *((row.id, (1.0, 0.0)) for row in vectors),
                    ),
                    embedding_space=embedder.embedding_space,
                )
            prepared = await prepare_facts(
                (candidate("source", text=text, start=30.0),),
                space_id=scope.id,
                embedder=embedder,
                ids=FakeIdGenerator(),
                received_at=30.0,
            )
            async with storage.session(scope.id) as reader:
                result = await find_comparison_candidates(
                    reader, prepared, embedding_space=embedder.embedding_space
                )
            assert set(result.existing_facts) == {
                row.id for row in (terms[3], terms[5], *vectors[:4])
            }

    run(exercise())


def test_write_candidates_match_each_interval_and_vector_threshold(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """查旧按有效区间检索，仅向量命中时须达到 0.80。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            user = Entity.user(scope.id)
            predicate = Predicate("reply_language")
            fixture = replace(
                fact(user, "fixture", text="回复使用英语"), predicate=predicate
            )
            old = (
                replace(
                    fixture,
                    id=FactId("past"),
                    valid_at=TemporalValue(5.0, TimePrecision.SECOND),
                    invalid_at=TemporalValue(10.0, TimePrecision.SECOND),
                    expired_at=40.0,
                ),
                replace(
                    fixture,
                    id=FactId("unknown-start"),
                    invalid_at=TemporalValue(15.0, TimePrecision.SECOND),
                    expired_at=40.0,
                ),
                replace(
                    fixture,
                    id=FactId("gap"),
                    valid_at=TemporalValue(20.0, TimePrecision.SECOND),
                    invalid_at=TemporalValue(30.0, TimePrecision.SECOND),
                    expired_at=40.0,
                ),
                replace(
                    fixture,
                    id=FactId("future"),
                    text="语义近邻",
                    valid_at=TemporalValue(35.0, TimePrecision.SECOND),
                ),
                replace(
                    fixture,
                    id=FactId("weak"),
                    text="向量弱相关",
                    valid_at=TemporalValue(35.0, TimePrecision.SECOND),
                ),
                replace(
                    fixture,
                    id=FactId("spans"),
                    valid_at=TemporalValue(6.0, TimePrecision.SECOND),
                ),
            )
            embedder = FakeEmbedder()
            prepared = await prepare_facts(
                (
                    candidate(
                        "first",
                        text=fixture.text,
                        predicate=predicate.value,
                        start=10.0,
                        end=20.0,
                    ),
                    candidate(
                        "second",
                        text=fixture.text,
                        predicate=predicate.value,
                        start=30.0,
                        end=40.0,
                    ),
                ),
                space_id=scope.id,
                embedder=embedder,
                ids=FakeIdGenerator(),
                received_at=30.0,
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(user)
                await writer.save_facts(old, changed_at=40.0)
                await writer.upsert_vectors(
                    (
                        (old[3].id, (4.0, 3.0)),
                        (old[4].id, (3.0, 2.5)),
                        *((old[i].id, (1.0, 1.0)) for i in (0, 1, 2, 5)),
                    ),
                    embedding_space=embedder.embedding_space,
                )

            async with storage.session(scope.id) as reader:
                search = AsyncMock(wraps=reader.search_comparisons)
                get_facts = AsyncMock(wraps=reader.get_facts)
                monkeypatch.setattr(reader, "search_comparisons", search)
                monkeypatch.setattr(reader, "get_facts", get_facts)
                found = await find_comparison_candidates(
                    reader,
                    prepared,
                    embedding_space=embedder.embedding_space,
                )
            first, second = (item.fact.id for item in prepared)
            expected = {item.id: item for item in (old[1], old[3], old[5])}
            assert found.existing_facts == expected
            assert found.pairs == (
                (first, old[5].id),
                (first, old[1].id),
                (second, old[3].id),
                (second, old[5].id),
            )
            (call,) = search.await_args_list
            assert len(call.args[0]) == 2
            (read,) = get_facts.await_args_list
            (requested_ids,) = read.args
            assert len(requested_ids) == len(expected)
            assert set(requested_ids) == expected.keys()

    run(exercise())


def test_write_candidates_exclude_disjoint_intervals_before_ranking(
    database: PgDatabase,
) -> None:
    """两路可召回有效期重叠的补录候选，跨谓词矛盾能提前截止旧事实。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            user, embedder = Entity.user(scope.id), FakeEmbedder()
            source = replace(
                message(scope, "backfill", at=30.0, content="星河项目使用英文"),
                created_at=100.0,
            )
            overlapping = replace(
                fact(user, "z-overlapping", text="星河项目使用中文"),
                predicate=Predicate("reply_language"),
                object=LiteralValue("中文"),
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
                invalid_at=TemporalValue(40.0, TimePrecision.SECOND),
                expired_at=80.0,
            )
            disjoint = tuple(
                replace(
                    overlapping,
                    id=FactId(f"earlier-{index:02}"),
                    invalid_at=TemporalValue(30.0, TimePrecision.SECOND),
                )
                for index in range(10)
            )
            lexical_only = replace(
                overlapping,
                id=FactId("unknown-start"),
                text="星河项目使用中文文档",
                valid_at=None,
            )
            vector_only = replace(
                fact(user, "later-overlapping", text="发布告示语种另定"),
                valid_at=TemporalValue(120.0, TimePrecision.SECOND),
            )
            later_disjoint = replace(
                overlapping,
                id=FactId("later-disjoint"),
                valid_at=TemporalValue(150.0, TimePrecision.SECOND),
                invalid_at=None,
                expired_at=None,
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(source.session_id)
                await writer.upsert_entity(user)
                await writer.save_facts(
                    (*disjoint, overlapping, lexical_only, vector_only, later_disjoint),
                    changed_at=80.0,
                )
                await writer.upsert_vectors(
                    tuple(
                        (item.id, (1.0, 0.0))
                        for item in (*disjoint, vector_only, later_disjoint)
                    )
                    + ((overlapping.id, (3.0, 4.0)), (lexical_only.id, (1.0, 1.0))),
                    embedding_space=embedder.embedding_space,
                )
            new = await prepare_facts(
                (candidate("backfill", text=source.content, start=30.0, end=150.0),),
                space_id=scope.id,
                embedder=embedder,
                ids=FakeIdGenerator(),
                received_at=100.0,
            )
            async with storage.session(scope.id) as reader:
                candidates = await find_comparison_candidates(
                    reader,
                    new,
                    embedding_space=embedder.embedding_space,
                )
            assert candidates.existing_facts.keys() == {
                overlapping.id,
                lexical_only.id,
                vector_only.id,
            }

            decision = FakeDecision(
                lambda left, right: (
                    "conflict" if right == overlapping.text else "coexists"
                )
            )
            comparisons = await compare_facts(decision, new, candidates)
            assert {right for _, right in decision.batches[0]} == {
                overlapping.text,
                lexical_only.text,
                vector_only.text,
            }
            result = calculate_fact_writes(
                new,
                comparisons,
                timezone=UTC,
                existing_facts=candidates.existing_facts,
                changed_at=100.0,
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.append_messages((source,))
                changes = await writer.save_facts(
                    result.facts,
                    changed_at=100.0,
                    cutoff_triggers=result.cutoff_triggers,
                )
            updated = next(
                change for change in changes if change.after.id == overlapping.id
            )
            assert updated.after.invalid_at == TemporalValue(30.0, TimePrecision.SECOND)
            assert updated.cutoff_triggers == (
                CutoffTrigger(
                    new[0].fact.id,
                    TemporalValue(30.0, TimePrecision.SECOND),
                    (source.id,),
                ),
            )

    run(exercise())


@pytest.mark.parametrize(
    "reuse_source", [False, True], ids=["new-source", "same-source"]
)
def test_duplicate_evidence_raises_sensitivity_in_storage(
    database: PgDatabase, reuse_source: bool
) -> None:
    """归并发现敏感证据时提升事实敏感性，已有来源无需重复写入。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            original = message(scope, "original", content="默认使用英文")
            evidence = (
                original
                if reuse_source
                else message(scope, "evidence", content=original.content)
            )
            (seed, sensitive, ordinary) = await prepare_facts(
                (
                    candidate(original.id.value, text=original.content),
                    replace(
                        candidate(evidence.id.value, text=evidence.content),
                        sensitive=True,
                    ),
                    candidate(evidence.id.value, text=evidence.content),
                ),
                space_id=scope.id,
                embedder=FakeEmbedder(),
                ids=FakeIdGenerator(),
                received_at=20.0,
            )
            expected_sources = (
                (original.id,) if reuse_source else (original.id, evidence.id)
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(original.session_id)
                await writer.append_messages(
                    (original,) if reuse_source else (original, evidence)
                )
                await writer.upsert_entity(seed.entities[0])
                await writer.save_facts((seed.fact,), changed_at=20.0)
                writes = calculate_fact_writes(
                    (sensitive, ordinary),
                    tuple(
                        FactComparison((item.fact.id, seed.fact.id), "duplicate")
                        for item in (sensitive, ordinary)
                    ),
                    timezone=UTC,
                    existing_facts={seed.fact.id: seed.fact},
                    changed_at=21.0,
                )
                changes = await writer.save_facts(writes.facts, changed_at=21.0)
                (change,) = changes
                assert change.before == seed.fact
                assert change.after.sensitive
                assert change.after.provenance == expected_sources
            async with storage.session(scope.id) as reader:
                assert await reader.get_fact(seed.fact.id) == change.after
                assert (
                    await reader.get_fact(seed.fact.id, exclude_sensitive=True) is None
                )

    run(exercise())


def test_supplemental_evidence_preserves_source_free_cutoff_attribution(
    database: PgDatabase,
) -> None:
    """无原文的旧事实可触发截止，并在同一事务获得补验通过的证据。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            user = Entity.user(scope.id)
            old = replace(
                fact(user, "manual", text="从 20 秒起默认用英文"),
                valid_at=TemporalValue(20.0, TimePrecision.SECOND),
                predicate=Predicate("default_language"),
                object=LiteralValue("英文"),
            )
            earlier, support, later = (
                message(scope, "earlier", content="从 10 秒起默认用法文"),
                message(scope, "support", content="20 至 40 秒期间默认用英文"),
                message(scope, "later", content="从 40 秒起默认用中文"),
            )
            prepared = await prepare_facts(
                (
                    candidate(
                        earlier.id.value,
                        text=earlier.content,
                        start=10.0,
                        target=LiteralValue("法文"),
                    ),
                    candidate(
                        support.id.value, text=support.content, start=20.0, end=40.0
                    ),
                    candidate(
                        later.id.value,
                        text=later.content,
                        start=40.0,
                        target=LiteralValue("中文"),
                    ),
                ),
                space_id=scope.id,
                embedder=FakeEmbedder(),
                ids=FakeIdGenerator(),
                received_at=100.0,
            )
            backfill, duplicate, successor = (item.fact for item in prepared)
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(earlier.session_id)
                await writer.upsert_entity(user)
                await writer.save_facts((old,), changed_at=20.0)
                result = calculate_fact_writes(
                    prepared,
                    (
                        FactComparison((backfill.id, old.id), "conflict"),
                        FactComparison((duplicate.id, old.id), "duplicate"),
                        FactComparison((successor.id, old.id), "conflict"),
                    ),
                    timezone=UTC,
                    existing_facts={old.id: old},
                    changed_at=100.0,
                )
                await writer.append_messages((earlier, support, later))
                changes = await writer.save_facts(
                    result.facts,
                    changed_at=100.0,
                    cutoff_triggers=result.cutoff_triggers,
                )
                history = {change.after.id: change for change in changes}
                assert history[old.id].after.provenance == (support.id,)
                assert history[old.id].after.invalid_at == TemporalValue(
                    40.0, TimePrecision.SECOND
                )
                assert history[backfill.id].cutoff_triggers == (
                    CutoffTrigger(
                        old.id, TemporalValue(20.0, TimePrecision.SECOND), ()
                    ),
                )

    run(exercise())


def test_calculated_cutoffs_persist_evidence_and_erase_audit(
    database: PgDatabase,
) -> None:
    """通过存储端口发布阶段计算结果，并核对擦除后仍有独立证据的事实。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            embedder, ids = FakeEmbedder(), FakeIdGenerator()
            original = message(scope, "original", at=10.0, content="用户参加周末跑团")
            early_session = SessionId("early")
            later = message(
                scope, "later", at=40.0, content="用户从 40 秒起不再参加跑团"
            )
            sooner = message(
                scope,
                "sooner",
                session=early_session,
                at=20.0,
                content="用户从 20 秒起不再参加跑团",
            )
            corroboration = message(
                scope, "corroboration", at=50.0, content="用户从 20 秒起已经退出跑团"
            )
            (seed,) = await prepare_facts(
                (
                    candidate(
                        original.id.value,
                        start=10.0,
                        text=original.content,
                        predicate="runs_with_club",
                    ),
                ),
                space_id=scope.id,
                embedder=embedder,
                ids=ids,
                received_at=10.0,
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(original.session_id)
                await writer.register_session(early_session)
                await writer.append_messages((original,))
                await writer.upsert_entity(seed.entities[0])
                await writer.save_facts((seed.fact,), changed_at=10.0)
                await writer.upsert_vectors(
                    ((seed.fact.id, seed.vector),),
                    embedding_space=embedder.embedding_space,
                )

            new = await prepare_facts(
                tuple(
                    candidate(
                        item.id.value,
                        start=start,
                        text=item.content,
                        predicate="runs_with_club",
                    )
                    for item, start in (
                        (later, 40.0),
                        (sooner, 20.0),
                        (corroboration, 20.0),
                    )
                ),
                space_id=scope.id,
                embedder=embedder,
                ids=ids,
                received_at=60.0,
            )
            async with storage.session(scope.id) as reader:
                candidates = await find_comparison_candidates(
                    reader,
                    new,
                    embedding_space=embedder.embedding_space,
                )

            def verdict(left: str, right: str) -> str:
                if original.content in (left, right):
                    return "conflict"
                if {left, right} == {sooner.content, corroboration.content}:
                    return "duplicate"
                return "coexists"

            comparisons = await compare_facts(FakeDecision(verdict), new, candidates)
            async with storage.session(scope.id, write=True) as writer:
                result = calculate_fact_writes(
                    new,
                    comparisons,
                    timezone=UTC,
                    existing_facts=candidates.existing_facts,
                    changed_at=61.0,
                )
                await writer.append_messages((later, sooner, corroboration))
                changes = await writer.save_facts(
                    result.facts,
                    changed_at=61.0,
                    cutoff_triggers=result.cutoff_triggers,
                )
                await writer.upsert_vectors(
                    tuple(result.vectors.items()),
                    embedding_space=embedder.embedding_space,
                )
                assert {change.after.id for change in changes} == {
                    seed.fact.id,
                    new[0].fact.id,
                    new[1].fact.id,
                }
                updated = next(
                    change for change in changes if change.after.id == seed.fact.id
                )
                assert (
                    updated.before == seed.fact
                    and updated.after.invalid_at
                    == TemporalValue(20.0, TimePrecision.SECOND)
                )
                assert updated.cutoff_triggers == (
                    CutoffTrigger(
                        new[0].fact.id,
                        TemporalValue(40.0, TimePrecision.SECOND),
                        (later.id,),
                    ),
                    CutoffTrigger(
                        new[1].fact.id,
                        TemporalValue(20.0, TimePrecision.SECOND),
                        (sooner.id,),
                    ),
                )
                assert await writer.get_fact(new[1].fact.id) == replace(
                    new[1].fact, provenance=(sooner.id, corroboration.id)
                )
                await writer.delete_session_data(early_session)
                assert await writer.get_fact(seed.fact.id) == updated.after
                assert await writer.get_fact(new[1].fact.id) == replace(
                    new[1].fact, provenance=(corroboration.id,)
                )
                remaining = await writer.list_fact_changes(seed.fact.id)
                assert len(remaining) == 1 and remaining[0].before is None

    run(exercise())


def test_month_end_excludes_touching_and_later_days_from_both_routes(
    database: PgDatabase,
) -> None:
    """十月精度的截止取月初，预筛不按整月扩展。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            user = Entity.user(scope.id)
            embedder = FakeEmbedder()
            october = TemporalValue(
                datetime(2026, 10, 1, tzinfo=UTC).timestamp(), TimePrecision.MONTH
            )
            old = replace(fact(user, "past"), invalid_at=october, expired_at=40.0)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(user)
                await writer.save_facts((old,), changed_at=40.0)
                await writer.upsert_vectors(
                    ((old.id, (1.0, 1.0)),), embedding_space=embedder.embedding_space
                )
            async with storage.session(scope.id) as reader:
                for day in (1, 15):
                    before, after = await prepare_facts(
                        (
                            replace(
                                candidate("before", text=old.text), invalid_at=october
                            ),
                            replace(
                                candidate("after", text=old.text),
                                valid_at=TemporalValue(
                                    datetime(2026, 10, day, tzinfo=UTC).timestamp(),
                                    TimePrecision.DAY,
                                ),
                            ),
                        ),
                        space_id=scope.id,
                        embedder=embedder,
                        ids=FakeIdGenerator(),
                        received_at=40.0,
                    )
                    assert build_batch_pairs((before, after)) == ((), ())
                    found = await find_comparison_candidates(
                        reader, (after,), embedding_space=embedder.embedding_space
                    )
                    assert not found.pairs
                    assert not found.existing_facts

    run(exercise())

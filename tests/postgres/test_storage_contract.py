"""验证 PostgreSQL 和内存替身共同遵守的存储契约。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from itertools import pairwise
from math import inf, nan
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.domain.entity import Entity, EntityType
from mnemotrace.domain.enums import ProfileGroup
from mnemotrace.domain.ids import FactId
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, Label, LiteralValue, Predicate
from mnemotrace.ports.queries import FactFilter, FactQuery, TimelineQuery
from mnemotrace.ports.storage import CutoffTrigger, SpaceUnavailable, Storage

from ..ports.fakes import FakeStorage
from .conftest import PgDatabase
from .sample import SESSION, fact, message, pool, run, space


@pytest.fixture(
    params=(False, pytest.param(True, marks=pytest.mark.postgres)),
    ids=("memory", "postgres"),
)
def storage_database(request: pytest.FixtureRequest) -> PgDatabase | None:
    """真库用例使用专用连接，内存用例可离线执行。"""
    if request.param:
        return cast(PgDatabase, request.getfixturevalue("database"))
    return None


@asynccontextmanager
async def _storage(scope: Space, database: PgDatabase | None) -> AsyncIterator[Storage]:
    if database is None:
        memory = FakeStorage()
        await memory.create_space(scope)
        yield memory
        return
    async with pool(database.runtime) as connections:
        postgres = PostgresStorage(connections, owner_id=scope.owner_id)
        await postgres.create_space(scope)
        yield postgres


def test_calendar_limits_roots_before_pagination(
    storage_database: PgDatabase | None,
) -> None:
    async def exercise() -> None:
        scope = replace(space(), timezone="Asia/Shanghai")
        subject = Entity(scope.id, "地点")
        zone = ZoneInfo(scope.timezone)
        # 粗粒度排在前面，若分页后才过滤，第一页将不足四条。
        expected = {
            TimePrecision.DAY,
            TimePrecision.HOUR,
            TimePrecision.MINUTE,
            TimePrecision.SECOND,
        }
        facts = tuple(
            replace(
                fact(subject, precision.value),
                valid_at=TemporalValue.from_calendar(
                    datetime(2025, 12, 1)
                    if precision in expected
                    else datetime(2026, 2, 2),
                    precision,
                    zone,
                ),
            )
            for precision in TimePrecision
        )
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts(
                    facts, changed_at=datetime(2026, 2, 3, tzinfo=zone).timestamp()
                )
            async with storage.session(scope.id) as reader:
                assert len(await reader.query_timeline(TimelineQuery())) == 7
                rows = await reader.query_timeline(
                    TimelineQuery(calendar_only=True, limit=4)
                )
                assert {row.fact.id for row in rows} == {
                    f.id
                    for f in facts
                    if f.valid_at and f.valid_at.precision in expected
                }
                assert list(
                    await reader.query_timeline_months(
                        calendar_only=True, timezone=scope.timezone
                    )
                ) == ["2025-12"]

    run(exercise())


def test_plan_calendar_uses_decision_not_execution(
    storage_database: PgDatabase | None,
) -> None:
    """上海 6 月成立、7 月执行，月份或未知起点不借用执行日。"""

    async def exercise() -> None:
        scope = replace(space(), timezone="Asia/Shanghai")
        subject = Entity(scope.id, "行程")
        zone = ZoneInfo(scope.timezone)
        june = TemporalValue.from_calendar(
            datetime(2026, 6, 1), TimePrecision.DAY, zone
        )
        july = TemporalValue.from_calendar(
            datetime(2026, 7, 20), TimePrecision.DAY, zone
        )
        plan = replace(
            fact(subject, "day"),
            kind=FactKind.PLAN,
            valid_at=june,
            schedule=Schedule(start=july),
        )
        coarse = replace(
            plan,
            id=FactId("month"),
            valid_at=replace(june, precision=TimePrecision.MONTH),
        )
        unknown = replace(plan, id=FactId("unknown"), valid_at=None)
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((plan, coarse, unknown), changed_at=june.value)
            async with storage.session(scope.id) as reader:
                assert {
                    row.fact.id for row in await reader.query_timeline(TimelineQuery())
                } == {plan.id, coarse.id}
                (row,) = await reader.query_timeline(TimelineQuery(calendar_only=True))
                assert row.fact == plan
                assert list(
                    await reader.query_timeline_months(
                        calendar_only=True, timezone=scope.timezone
                    )
                ) == ["2026-06"]

    run(exercise())


def test_authorized_space_timezone(storage_database: PgDatabase | None) -> None:
    async def exercise() -> None:
        scope = replace(space(), timezone="Asia/Shanghai")
        async with (
            _storage(scope, storage_database) as storage,
            storage.session(scope.id) as reader,
        ):
            assert reader.space_timezone == scope.timezone

    run(exercise())


def test_entity_lifecycle(storage_database: PgDatabase | None) -> None:
    """建空间即有用户，普通实体保留首次具体分类和创建时间。"""

    async def exercise() -> None:
        scope = space()
        user = Entity.user(scope.id)
        generic = Entity(scope.id, "星河")
        place = replace(generic, entity_type=EntityType.LOCATION)
        organization = replace(generic, entity_type=EntityType.ORGANIZATION)
        async with (
            _storage(scope, storage_database) as storage,
            storage.session(scope.id, write=True) as writer,
        ):
            initial = (await writer.get_entities((user.id,)))[user.id]
            assert initial.created_at == scope.created_at
            first = await writer.upsert_entity(generic)
            assert first.created_at is not None
            for candidate in (organization, generic, place):
                saved = await writer.upsert_entity(candidate)
                assert saved == organization
                assert saved.created_at == first.created_at
            relation = replace(fact(user, "public"), object=EntityRef(first.id))
            private = replace(fact(first, "private"), sensitive=True)
            await writer.save_facts((relation, private), changed_at=10.0)
            await writer.delete_facts((private.id,))
            assert (await writer.get_entities((first.id,)))[first.id] == organization
            await writer.delete_facts((relation.id,))
            assert await writer.get_entities((user.id, first.id)) == {user.id: user}
            await writer.purge_space()
            assert await writer.get_entities((user.id,)) == {user.id: user}

    run(exercise())


def test_queries_validate_only_the_effective_time(
    storage_database: PgDatabase | None,
) -> None:
    """空库和未登记的向量空间也校验实际使用的时点。"""

    async def exercise() -> None:
        scope = space()
        async with (
            _storage(scope, storage_database) as storage,
            storage.session(scope.id) as reader,
        ):
            for filters in (FactFilter(), FactFilter(state="history")):
                with pytest.raises(ValueError, match="reference_time"):
                    await reader.query_facts(
                        FactQuery(filters=filters), reference_time=nan
                    )
            with pytest.raises(ValueError, match="reference_time"):
                await reader.search_vectors(
                    (1.0,),
                    1,
                    filters=FactFilter(),
                    reference_time=nan,
                    embedding_space="unregistered",
                )
            for filters in (FactFilter(valid_at=0.0), FactFilter(state="all")):
                assert not await reader.query_facts(
                    FactQuery(filters=filters), reference_time=nan
                )
            assert not (
                await reader.adjacent_edges(
                    (), filters=FactFilter(), reference_time=nan, limit=1
                )
            ).edges
            assert not await reader.outgoing_edges(
                (), filters=FactFilter(), reference_time=nan, limit=1
            )

    run(exercise())


@pytest.mark.parametrize("score", (nan, inf, -inf))
def test_search_rejects_nonfinite_min_score(
    storage_database: PgDatabase | None, score: float
) -> None:
    """词法和向量查询在空库中也拒绝非有限阈值。"""

    async def exercise() -> None:
        scope = space()
        async with (
            _storage(scope, storage_database) as storage,
            storage.session(scope.id) as reader,
        ):
            with pytest.raises(ValueError, match="min_score"):
                await reader.search_lexical(
                    "茶",
                    1,
                    filters=FactFilter(),
                    reference_time=0.0,
                    min_score=score,
                )
            with pytest.raises(ValueError, match="min_score"):
                await reader.search_vectors(
                    (1.0,),
                    1,
                    filters=FactFilter(),
                    reference_time=0.0,
                    embedding_space="unregistered",
                    min_score=score,
                )

    run(exercise())


def test_save_facts_rejects_cutoff_triggers_on_unchanged_facts(
    storage_database: PgDatabase | None,
) -> None:
    """只有实际设置或调整截止才能附带触发归因，普通重放保持幂等。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "星河项目")
        old = replace(
            fact(subject, "old"), valid_at=TemporalValue(10.0, TimePrecision.SECOND)
        )
        cause = replace(
            fact(subject, "cause"), valid_at=TemporalValue(20.0, TimePrecision.SECOND)
        )
        closed = replace(
            old, invalid_at=TemporalValue(20.0, TimePrecision.SECOND), expired_at=30.0
        )
        trigger = CutoffTrigger(cause.id, TemporalValue(20.0, TimePrecision.SECOND), ())
        triggers = {old.id: (trigger,)}
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((old, cause), changed_at=10.0)
                with pytest.raises(ValueError, match="截止"):
                    await writer.save_facts(
                        (old,), changed_at=30.0, cutoff_triggers=triggers
                    )
                (change,) = await writer.save_facts(
                    (closed,), changed_at=30.0, cutoff_triggers=triggers
                )
                assert change.cutoff_triggers == (trigger,)
                with pytest.raises(ValueError, match="截止"):
                    await writer.save_facts(
                        (closed,), changed_at=40.0, cutoff_triggers=triggers
                    )
                assert await writer.save_facts((closed,), changed_at=40.0) == ()
            async with storage.session(scope.id) as reader:
                latest, created = await reader.list_fact_changes(old.id)
                assert latest == change
                assert created.after == old

    run(exercise())


@pytest.mark.parametrize(
    "value", (nan, inf, -inf, -62_135_596_801.0, 253_402_300_800.0)
)
def test_save_facts_rejects_invalid_audit_time(
    storage_database: PgDatabase | None, value: float
) -> None:
    """非法审计时间不能留下事实或变更。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "星河项目")
        target = fact(subject, "target")
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                with pytest.raises(ValueError, match="changed_at"):
                    await writer.save_facts((target,), changed_at=value)
            async with storage.session(scope.id) as reader:
                assert await reader.get_fact(target.id) is None
                assert await reader.list_fact_changes(target.id) == ()

    run(exercise())


def test_save_facts_records_profile_group_updates(
    storage_database: PgDatabase | None,
) -> None:
    """同一事实可以改变画像分组，变更记录保留前后快照。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity.user(scope.id)
        source = message(scope, "profile-source")
        original = replace(
            fact(subject, "profile-fact", provenance=(source.id,)),
            profile_groups=(ProfileGroup.PREFERENCES,),
        )
        updated = replace(original, profile_groups=(ProfileGroup.CONSTRAINTS,))
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(SESSION)
                await writer.append_messages((source,))
                await writer.upsert_entity(subject)
                (creation,) = await writer.save_facts((original,), changed_at=10.0)
                (change,) = await writer.save_facts((updated,), changed_at=20.0)
            async with storage.session(scope.id) as reader:
                assert await reader.get_fact(original.id) == updated
                assert (change.before, change.after) == (original, updated)
                assert await reader.list_fact_changes(original.id) == (change, creation)

    run(exercise())


def test_save_facts_rejects_invalid_updates_before_writing_batch(
    storage_database: PgDatabase | None,
) -> None:
    """缺少截止触发事实或固定字段冲突时，整批保存失败。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "星河项目")
        other = Entity(scope.id, "云海项目")
        original = replace(
            fact(subject, "original"),
            valid_at=TemporalValue(20.0, TimePrecision.SECOND),
        )
        incoming = replace(original, id=FactId("incoming"))
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.upsert_entity(other)
                with pytest.raises(ValueError):
                    await writer.save_facts(
                        (
                            replace(
                                original,
                                invalid_at=TemporalValue(25.0, TimePrecision.SECOND),
                                expired_at=30.0,
                            ),
                            incoming,
                        ),
                        changed_at=30.0,
                        cutoff_triggers={
                            original.id: (
                                CutoffTrigger(
                                    FactId("missing"),
                                    TemporalValue(25.0, TimePrecision.SECOND),
                                ),
                            )
                        },
                    )
                assert await writer.get_facts((original.id, incoming.id)) == {}

                (creation,) = await writer.save_facts((original,), changed_at=30.0)
                for changed in (
                    replace(original, subject=EntityRef(other.id)),
                    replace(original, predicate=Predicate("偏好")),
                    replace(original, object=LiteralValue("咖啡")),
                    replace(original, text="修改原正文"),
                    replace(
                        original, valid_at=TemporalValue(21.0, TimePrecision.SECOND)
                    ),
                    replace(original, created_at=11.0),
                ):
                    with pytest.raises(ValueError):
                        await writer.save_facts((incoming, changed), changed_at=40.0)

            async with storage.session(scope.id) as reader:
                assert await reader.get_facts((original.id, incoming.id)) == {
                    original.id: original
                }
                assert await reader.list_fact_changes(original.id) == (creation,)
                assert await reader.list_fact_changes(incoming.id) == ()

    run(exercise())


def test_fact_cutoff_can_move_in_either_direction(
    storage_database: PgDatabase | None,
) -> None:
    """截止可以提前或延后，首次获知时间和变更记录保留。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "星河项目")
        original = replace(
            fact(subject, "original"),
            valid_at=TemporalValue(20.0, TimePrecision.SECOND),
        )
        closed = replace(
            original,
            invalid_at=TemporalValue(50.0, TimePrecision.SECOND),
            expired_at=60.0,
        )
        shortened = replace(
            closed,
            invalid_at=TemporalValue(40.0, TimePrecision.SECOND),
            labels=(Label("food"),),
            sensitive=True,
        )
        extended = replace(
            shortened, invalid_at=TemporalValue(45.0, TimePrecision.SECOND)
        )
        cause = replace(
            fact(subject, "cause"), valid_at=TemporalValue(45.0, TimePrecision.SECOND)
        )
        trigger = CutoffTrigger(cause.id, TemporalValue(45.0, TimePrecision.SECOND))
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                creation, _ = await writer.save_facts(
                    (original, cause), changed_at=30.0
                )
                (cutoff,) = await writer.save_facts((closed,), changed_at=60.0)
                (earlier,) = await writer.save_facts((shortened,), changed_at=70.0)
                (latest,) = await writer.save_facts(
                    (extended,),
                    changed_at=80.0,
                    cutoff_triggers={extended.id: (trigger,)},
                )
                for changed in (original, replace(extended, expired_at=80.0)):
                    with pytest.raises(ValueError):
                        await writer.save_facts((changed,), changed_at=90.0)
            async with storage.session(scope.id) as reader:
                assert await reader.get_fact(original.id) == extended
                assert await reader.list_fact_changes(original.id) == (
                    latest,
                    earlier,
                    cutoff,
                    creation,
                )
                assert (earlier.before, earlier.after) == (closed, shortened)
                assert (latest.before, latest.after) == (shortened, extended)
                assert latest.cutoff_triggers == (trigger,)
                assert latest.after.expired_at == closed.expired_at == 60.0
                timeline = TimelineQuery(exclude_sensitive=False)
                (entry,) = await reader.query_timeline(timeline)
                assert (entry.fact, entry.superseded) == (cause, (extended,))
            unattributed = replace(
                extended, invalid_at=TemporalValue(35.0, TimePrecision.SECOND)
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.save_facts((unattributed,), changed_at=90.0)
            async with storage.session(scope.id) as reader:
                entries = await reader.query_timeline(timeline)
                assert [entry.fact for entry in entries] == [cause, unattributed]
                assert all(not entry.superseded for entry in entries)

    run(exercise())


def test_timeline_uses_current_cutoff_attribution(
    storage_database: PgDatabase | None,
) -> None:
    """时间线只采用当前截止归因，归因删除或隐藏后不回挂到早期触发项。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "办公地点")
        old = replace(
            fact(subject, "old"), valid_at=TemporalValue(10.0, TimePrecision.SECOND)
        )
        previous = replace(
            fact(subject, "previous"),
            valid_at=TemporalValue(40.0, TimePrecision.SECOND),
        )
        intermediate = replace(
            fact(subject, "intermediate"),
            valid_at=TemporalValue(30.0, TimePrecision.SECOND),
        )
        current = replace(
            fact(subject, "current"), valid_at=TemporalValue(20.0, TimePrecision.SECOND)
        )
        closed = replace(
            old, invalid_at=TemporalValue(40.0, TimePrecision.SECOND), expired_at=40.0
        )
        corrected = replace(
            closed, invalid_at=TemporalValue(20.0, TimePrecision.SECOND)
        )
        first_trigger = CutoffTrigger(
            previous.id, TemporalValue(40.0, TimePrecision.SECOND)
        )
        final_triggers = (
            CutoffTrigger(intermediate.id, TemporalValue(30.0, TimePrecision.SECOND)),
            CutoffTrigger(current.id, TemporalValue(20.0, TimePrecision.SECOND)),
        )
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((old, previous), changed_at=10.0)
                await writer.save_facts(
                    (closed,),
                    changed_at=40.0,
                    cutoff_triggers={old.id: (first_trigger,)},
                )
                await writer.save_facts(
                    (corrected, intermediate, current),
                    changed_at=50.0,
                    cutoff_triggers={old.id: final_triggers},
                )
                await writer.save_facts(
                    (replace(corrected, labels=(Label("food"),)),),
                    changed_at=60.0,
                )
            async with storage.session(scope.id) as reader:
                entries = await reader.query_timeline(TimelineQuery())
                assert [entry.fact.id for entry in entries] == [
                    previous.id,
                    intermediate.id,
                    current.id,
                ]
                assert [
                    tuple(item.id for item in entry.superseded) for entry in entries
                ] == [
                    (),
                    (),
                    (old.id,),
                ]
                changes = await reader.list_fact_changes(old.id)
                assert [change.cutoff_triggers for change in changes] == [
                    (),
                    final_triggers,
                    (first_trigger,),
                    (),
                ]

            async with storage.session(scope.id, write=True) as writer:
                await writer.save_facts(
                    (replace(current, sensitive=True),), changed_at=70.0
                )
            async with storage.session(scope.id) as reader:
                visible = await reader.query_timeline(TimelineQuery())
                assert [entry.fact.id for entry in visible] == [
                    previous.id,
                    intermediate.id,
                    old.id,
                ]
                assert all(not entry.superseded for entry in visible)
                private = await reader.query_timeline(
                    TimelineQuery(exclude_sensitive=False)
                )
                assert private[-1].fact.id == current.id
                assert [item.id for item in private[-1].superseded] == [old.id]

            async with storage.session(scope.id, write=True) as writer:
                await writer.delete_facts((current.id,))
            async with storage.session(scope.id) as reader:
                assert await reader.query_timeline(TimelineQuery()) == visible
                survivor = await reader.get_fact(old.id)
                assert survivor and survivor.invalid_at == corrected.invalid_at
                assert survivor.expired_at == closed.expired_at
                assert all(
                    current.id != trigger.fact_id
                    for change in await reader.list_fact_changes(old.id)
                    for trigger in change.cutoff_triggers
                )
                history = await reader.list_fact_changes(old.id)
                assert (first_trigger,) in [
                    change.cutoff_triggers for change in history
                ]

    run(exercise())


def test_timeline_returns_all_history_beyond_32_facts(
    storage_database: PgDatabase | None,
) -> None:
    """第 33 条事实出现后，最早的旧事实仍可从主轴展开。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "项目状态")
        versions = tuple(
            replace(
                fact(subject, f"version-{version}"),
                valid_at=TemporalValue(float(version), TimePrecision.SECOND),
            )
            for version in range(1, 34)
        )
        cutoffs = {
            old.id: (
                CutoffTrigger(
                    successor.id, TemporalValue(float(version), TimePrecision.SECOND)
                ),
            )
            for version, (old, successor) in enumerate(pairwise(versions), start=2)
        }
        closed = tuple(
            replace(old, invalid_at=cutoffs[old.id][0].valid_end, expired_at=40.0)
            for old in versions[:-1]
        )
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts(
                    (*closed, versions[-1]), changed_at=40.0, cutoff_triggers=cutoffs
                )
            async with storage.session(scope.id) as reader:
                (entry,) = await reader.query_timeline(TimelineQuery())
                assert entry.fact == versions[-1]
                assert entry.superseded == closed[::-1]

    run(exercise())


@pytest.mark.parametrize(
    ("query_vector", "candidate", "orthogonal_vector", "min_score"),
    (
        pytest.param((1.0, 0.0), (1.0, 0.0), (0.0, 1.0), 1.0, id="axis"),
        pytest.param((1.0, 1.0), (1.0, 1.0), (1.0, -1.0), 1.0, id="diagonal"),
        pytest.param(
            (1.0, 1.0, 0.0),
            (1.0, 0.0, 1.0),
            (0.0, 0.0, 1.0),
            0.5,
            id="recall-threshold",
        ),
    ),
)
def test_vector_search_uses_inclusive_cosine_scores_and_tie_order(
    storage_database: PgDatabase | None,
    query_vector: tuple[float, ...],
    candidate: tuple[float, ...],
    orthogonal_vector: tuple[float, ...],
    min_score: float,
) -> None:
    """等比例缩放不影响分数，阈值相等时命中，同分按事实标识排序。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "星河项目")
        first = fact(subject, "a")
        last = fact(subject, "z")
        orthogonal = fact(subject, "orthogonal")
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((last, orthogonal, first), changed_at=10.0)
                await writer.upsert_vectors(
                    (
                        (last.id, tuple(0.5 * value for value in candidate)),
                        (orthogonal.id, orthogonal_vector),
                        (first.id, tuple(2.0 * value for value in candidate)),
                    ),
                    embedding_space="test-embedding",
                )
            async with storage.session(scope.id) as reader:
                for scale in (1.0, 3.0):
                    assert await reader.search_vectors(
                        tuple(scale * value for value in query_vector),
                        3,
                        filters=FactFilter(),
                        reference_time=20.0,
                        embedding_space="test-embedding",
                        min_score=min_score,
                    ) == ((first.id, min_score), (last.id, min_score))

    run(exercise())


def test_vector_write_validates_batch_and_purge_preserves_dimension(
    storage_database: PgDatabase | None,
) -> None:
    """无效向量整批拒绝，清空空间后仍校验已登记维度。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "星河项目")
        first, second = fact(subject, "first"), fact(subject, "second")
        embedding_space = "test-embedding"
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((first, second), changed_at=10.0)
                await writer.upsert_vectors(
                    ((first.id, (1.0, 0.0)),), embedding_space=embedding_space
                )
                for invalid in ((), (0.0, 0.0), (nan, 1.0), (inf, 1.0), (1.0,)):
                    with pytest.raises(ValueError):
                        await writer.upsert_vectors(
                            ((first.id, (0.0, 1.0)), (second.id, invalid)),
                            embedding_space=embedding_space,
                        )
                assert await writer.search_vectors(
                    (1.0, 0.0),
                    2,
                    filters=FactFilter(),
                    reference_time=20.0,
                    embedding_space=embedding_space,
                ) == ((first.id, 1.0),)
                await writer.purge_space()
            async with storage.session(scope.id) as reader:
                with pytest.raises(ValueError):
                    await reader.search_vectors(
                        (1.0,),
                        2,
                        filters=FactFilter(),
                        reference_time=20.0,
                        embedding_space=embedding_space,
                    )

    run(exercise())


def test_vector_dimension_limit_applies_before_registration(
    storage_database: PgDatabase | None,
) -> None:
    """超限向量无法登记嵌入空间，边界维度仍可写入并检索。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "甲")
        item = fact(subject, "vector-limit")
        at_limit = (1.0,) + (0.0,) * 15_999
        too_large = (*at_limit, 0.0)
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((item,), changed_at=20.0)
                with pytest.raises(ValueError, match="16000"):
                    await writer.upsert_vectors(
                        ((item.id, too_large),), embedding_space="limit"
                    )
                await writer.upsert_vectors(
                    ((item.id, at_limit),), embedding_space="limit"
                )
            async with storage.session(scope.id) as reader:
                with pytest.raises(ValueError, match="16000"):
                    await reader.search_vectors(
                        too_large,
                        1,
                        filters=FactFilter(),
                        reference_time=20.0,
                        embedding_space="unregistered",
                    )
                assert await reader.search_vectors(
                    at_limit,
                    1,
                    filters=FactFilter(),
                    reference_time=20.0,
                    embedding_space="limit",
                ) == ((item.id, 1.0),)

    run(exercise())


def test_duplicate_create_preserves_space_and_missing_space_raises(
    storage_database: PgDatabase | None,
) -> None:
    """同 ID 创建失败时保留原数据，缺失空间在进入会话时报错。"""

    async def exercise() -> None:
        scope = space()
        async with _storage(scope, storage_database) as storage:
            async with storage.session(scope.id, write=True) as writer:
                registration = await writer.register_session(SESSION)
            with pytest.raises(ValueError):
                await storage.create_space(replace(scope, name="重复创建"))
            async with storage.session(scope.id) as reader:
                assert await reader.get_space() == scope
                assert await reader.get_session(SESSION) == registration
            with pytest.raises(SpaceUnavailable):
                async with storage.session(space().id):
                    pytest.fail("缺失空间进入了读会话")

    run(exercise())

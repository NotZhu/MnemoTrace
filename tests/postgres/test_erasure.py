"""验证画像、访问强化及擦除路径。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.application.salience import reinforce_context_facts
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.ids import FactId, SessionId
from mnemotrace.domain.profile import Profile, ProfileEntry
from mnemotrace.domain.salience import FactSalience, reinforce
from mnemotrace.domain.temporal import (
    FactKind,
    Schedule,
    TemporalValue,
    TimePrecision,
    TimeWindow,
)
from mnemotrace.domain.temporal_match import (
    TemporalIntent,
    TemporalQuery,
    temporal_match,
)
from mnemotrace.domain.values import Label
from mnemotrace.ports.queries import FactFilter, TimelineQuery
from mnemotrace.ports.storage import CutoffTrigger, SessionUnavailable

from .conftest import PgDatabase
from .sample import fact, message, pool, run, space

pytestmark = pytest.mark.postgres


def test_profile_requires_local_sources_and_monotonic_updates(
    database: PgDatabase,
) -> None:
    """拒绝缺失或跨空间的来源及旧快照，允许同刻修订。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope, sibling = space(), space()
            await storage.create_space(scope)
            await storage.create_space(sibling)
            subject, sibling_subject = Entity(scope.id, "甲"), Entity(sibling.id, "乙")
            local = fact(subject, "local")
            foreign = fact(sibling_subject, "foreign")
            async with storage.session(sibling.id, write=True) as writer:
                await writer.upsert_entity(sibling_subject)
                await writer.save_facts((foreign,), changed_at=20.0)
            saved = Profile(
                scope.id, {"组": (ProfileEntry("画像", (local.id,)),)}, 30.0
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((local,), changed_at=20.0)
                await writer.save_profile(saved)
                for missing in (FactId("absent"), foreign.id):
                    invalid = saved.update(
                        {"组": (ProfileEntry("非法来源", (local.id, missing)),)}, 40.0
                    )
                    with pytest.raises(ValueError, match="事实须在绑定空间内已存在"):
                        await writer.save_profile(invalid)
            newer = saved.update({"组": (ProfileEntry("新版画像", (local.id,)),)}, 40.0)
            async with storage.session(scope.id, write=True) as writer:
                await writer.save_profile(newer)
            revised = newer.update(saved.data, newer.updated_at)
            async with storage.session(scope.id, write=True) as writer:
                with pytest.raises(ValueError, match="更新时间不能倒退"):
                    await writer.save_profile(saved)
                assert await writer.get_profile() == newer
                await writer.save_profile(revised)
            async with storage.session(scope.id) as reader:
                assert await reader.get_profile() == revised

    run(exercise())


@pytest.mark.parametrize("change", ["sensitive", "cutoff", "labels"])
def test_only_sensitivity_and_erasure_prune_the_stored_profile(
    database: PgDatabase,
    change: str,
) -> None:
    async def exercise() -> None:
        scope = space()
        subject = Entity.user(scope.id)
        first = fact(subject, "changed")
        second = fact(subject, "erased")
        third = fact(subject, "kept")
        changed = ProfileEntry("撤下共同引用", (first.id, third.id))
        erased = ProfileEntry("撤下硬删引用", (second.id,))
        kept = ProfileEntry("保留独立条目", (third.id,))
        profile = Profile(scope.id, {"basic": (changed, erased, kept)}, 30.0)
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((first, second, third), changed_at=20.0)
                await writer.save_profile(profile)
            async with storage.session(scope.id, write=True) as writer:
                revised = {
                    "sensitive": replace(first, sensitive=True),
                    "cutoff": replace(
                        first,
                        invalid_at=TemporalValue(35.0, TimePrecision.SECOND),
                        expired_at=40.0,
                    ),
                    "labels": replace(first, labels=(Label("technology"),)),
                }[change]
                await writer.save_facts((revised,), changed_at=40.0)
            retained = () if change == "sensitive" else (changed,)
            async with storage.session(scope.id) as reader:
                assert await reader.get_profile() == profile.update(
                    {"basic": (*retained, erased, kept)}, 30.0
                )
            async with storage.session(scope.id, write=True) as writer:
                await writer.delete_facts((second.id,))
            async with storage.session(scope.id) as reader:
                assert await reader.get_profile() == profile.update(
                    {"basic": (*retained, kept)}, 30.0
                )

    run(exercise())


def test_session_erasure_cleans_indexes_changes_and_dependent_profile(
    database: PgDatabase,
) -> None:
    """跨会话来源撤下整条事实，曾引用该来源的幸存历史同时清理。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope, sibling = space(), space()
            await storage.create_space(scope)
            await storage.create_space(sibling)
            subject = Entity(scope.id, "甲")
            removed = message(scope, "same")
            kept = message(scope, "keep", session=SessionId("keep"))
            async with storage.session(sibling.id, write=True) as writer:
                await writer.register_session(removed.session_id)
                await writer.append_messages((replace(removed, space_id=sibling.id),))
            old = replace(
                fact(
                    subject,
                    "old",
                    text="删除标记",
                    provenance=(removed.id,),
                ),
                invalid_at=TemporalValue(18.0, TimePrecision.SECOND),
                expired_at=20.0,
            )
            future = replace(
                fact(subject, "future", text="删除标记", provenance=(removed.id,)),
                valid_at=TemporalValue(120.0, TimePrecision.SECOND),
            )
            previous = fact(
                subject, "survivor", text="保留标记", provenance=(removed.id,)
            )
            survivor = replace(
                previous, provenance=(removed.id, kept.id), sensitive=True
            )
            manual = fact(subject, "manual", text="手工擦除")
            profile = Profile(
                scope.id,
                {
                    "较长的分组": (ProfileEntry("旧事实", (old.id,)),),
                    "短": (ProfileEntry("保留事实", (survivor.id,)),),
                },
                40.0,
            )
            reinforced = FactSalience(1.1, 25.0)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.register_session(removed.session_id)
                await writer.register_session(kept.session_id)
                await writer.append_messages((removed, kept))
                await writer.save_facts((old, future, manual), changed_at=25.0)
                await writer.save_facts((previous,), changed_at=25.0)
                await writer.save_facts((survivor,), changed_at=40.0)
                await writer.save_profile(profile)
                await writer.upsert_vectors(
                    tuple(
                        (item.id, (1.0,)) for item in (old, future, manual, survivor)
                    ),
                    embedding_space="v1",
                )
                assert await writer.get_salience((old.id, FactId("missing"))) == {}
                with pytest.raises(ValueError):
                    await writer.save_salience(
                        {old.id: reinforced, FactId("missing"): reinforced}
                    )
                assert await writer.get_salience((old.id,)) == {}
                await writer.save_salience(
                    {old.id: reinforced, survivor.id: reinforced, manual.id: reinforced}
                )
                assert len(await writer.list_fact_changes(old.id)) == 1
                assert await writer.get_profile() == profile
                assert (
                    await writer.get_salience((survivor.id,), exclude_sensitive=True)
                    == {}
                )
            async with storage.session(scope.id, write=True) as writer:
                deleted = await writer.delete_session_data(removed.session_id)
                assert deleted == frozenset((old.id, future.id))
                assert (
                    await writer.delete_session_data(removed.session_id) == frozenset()
                )
                assert await writer.get_profile() == profile.update(
                    {"较长的分组": (), "短": profile.data["短"]}, 40.0
                )
                await writer.delete_profile()
                await writer.delete_facts((manual.id, FactId("missing")))
                await writer.delete_facts((manual.id,))
                assert await writer.get_salience((old.id, future.id, manual.id)) == {}
                assert await writer.list_fact_changes(manual.id) == ()
            async with storage.session(scope.id) as reader:
                assert await reader.get_messages((removed.id, kept.id)) == {
                    kept.id: kept
                }
                assert await reader.get_profile() is None
                assert await reader.get_facts(
                    (old.id, future.id, manual.id, survivor.id)
                ) == {
                    survivor.id: replace(survivor, provenance=(kept.id,)),
                }
                assert await reader.get_salience((survivor.id,)) == {
                    survivor.id: reinforced
                }
                assert await reader.list_fact_changes(old.id) == ()
                assert await reader.list_fact_changes(survivor.id) == ()
                assert (
                    await reader.search_lexical(
                        "删除",
                        5,
                        filters=FactFilter(state="all"),
                        reference_time=50.0,
                    )
                    == ()
                )
                assert await reader.search_vectors(
                    (1.0,),
                    10,
                    filters=FactFilter(state="all"),
                    reference_time=50.0,
                    embedding_space="v1",
                ) == ((survivor.id, 1.0),)
            async with storage.session(sibling.id) as reader:
                assert await reader.get_messages((removed.id,)) == {
                    removed.id: replace(removed, space_id=sibling.id),
                }

    run(exercise())


def test_erasure_keeps_cross_session_sources_and_cleans_cutoff_audit(
    database: PgDatabase,
) -> None:
    """逐个清理跨会话的原文引用，最后一个来源被擦除时撤下抽取事实。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "甲")
            original = message(scope, "original", session=SessionId("original"))
            erased = message(scope, "erased")
            joint = message(scope, "joint", session=SessionId("kept"))
            old = replace(
                fact(subject, "old", provenance=(original.id,)),
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            closed = replace(
                old,
                invalid_at=TemporalValue(20.0, TimePrecision.SECOND),
                expired_at=25.0,
            )
            cause = replace(
                fact(subject, "cause", provenance=(erased.id, joint.id, erased.id)),
                valid_at=TemporalValue(23.0, TimePrecision.SECOND),
            )
            successor = replace(
                fact(subject, "successor"),
                valid_at=TemporalValue(20.0, TimePrecision.SECOND),
            )
            triggers = (
                CutoffTrigger(
                    cause.id,
                    TemporalValue(23.0, TimePrecision.SECOND),
                    (erased.id, joint.id),
                ),
                CutoffTrigger(successor.id, TemporalValue(20.0, TimePrecision.SECOND)),
            )
            async with storage.session(scope.id, write=True) as writer:
                for session_id in (
                    original.session_id,
                    erased.session_id,
                    joint.session_id,
                ):
                    await writer.register_session(session_id)
                await writer.append_messages((original, erased, joint))
                await writer.upsert_entity(subject)
                await writer.save_facts((old, cause), changed_at=23.0)
                await writer.save_facts(
                    (closed, successor),
                    changed_at=25.0,
                    cutoff_triggers={old.id: triggers},
                )
                assert await writer.save_facts((cause,), changed_at=26.0) == ()
                assert len(await writer.list_fact_changes(cause.id)) == 1
                assert await writer.get_fact(cause.id) == cause
                assert cause.provenance == (erased.id, joint.id)
                assert (await writer.list_fact_changes(old.id))[
                    0
                ].cutoff_triggers == triggers
                await writer.upsert_vectors(((cause.id, (1.0,)),), embedding_space="v1")

            async with storage.session(scope.id) as reader:
                entries = await reader.query_timeline(TimelineQuery())
                assert [entry.fact for entry in entries] == [cause, successor]
                assert entries[-1].superseded == (closed,)
            async with storage.session(scope.id, write=True) as writer:
                assert (
                    await writer.delete_session_data(erased.session_id) == frozenset()
                )
                assert await writer.get_fact(cause.id) == replace(
                    cause, provenance=(joint.id,)
                )
                assert await writer.get_fact(old.id) == closed
                assert await writer.get_fact(successor.id) == successor
                assert await writer.get_messages((erased.id, joint.id)) == {
                    joint.id: joint
                }
                (remaining_change,) = await writer.list_fact_changes(old.id)
                assert remaining_change.before is None
                assert remaining_change.after == old
                hits = await writer.search_vectors(
                    (1.0,),
                    1,
                    filters=FactFilter(),
                    reference_time=25.0,
                    embedding_space="v1",
                )
                assert hits == ((cause.id, 1.0),)
            async with storage.session(scope.id) as reader:
                entries = await reader.query_timeline(TimelineQuery())
                assert [entry.fact.id for entry in entries] == [
                    cause.id,
                    successor.id,
                    old.id,
                ]
                assert all(not entry.superseded for entry in entries)
            async with storage.session(scope.id, write=True) as writer:
                assert await writer.delete_session_data(joint.session_id) == frozenset(
                    (cause.id,)
                )
                assert await writer.get_fact(cause.id) is None
                assert await writer.get_fact(old.id) == closed

    run(exercise())


class _Clock:
    def now(self) -> float:
        return 30.0


def test_concurrent_reinforcement_uses_latest_state(database: PgDatabase) -> None:
    """两个请求同时写回，各自去重，第二个事务在第一个结果上继续强化。"""

    async def exercise() -> None:
        async with pool(database.runtime, max_size=2) as connections:
            scope = replace(space(), memory_decay=True)
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            subject = Entity(scope.id, "合成主体")
            item = fact(subject, "shared")
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((item,), changed_at=25.0)
                token = await writer.get_erasure_token()
            barrier = asyncio.Barrier(2)
            clock = _Clock()

            async def access() -> None:
                await barrier.wait()
                await reinforce_context_facts(
                    storage,
                    clock,
                    scope.id,
                    (item.id, item.id),
                    expected_erasure_token=token,
                )

            await asyncio.gather(access(), access())
            first = reinforce(item, None, clock.now())
            async with storage.session(scope.id) as reader:
                assert await reader.get_salience((item.id,)) == {
                    item.id: reinforce(item, first, clock.now())
                }

    run(exercise())


def test_session_erasure_rejects_late_reinforcement_after_new_session(
    database: PgDatabase,
) -> None:
    """删除和代际一起提交或回滚，旧会话及旧派生写回仍失效。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = replace(space(), memory_decay=True)
            await storage.create_space(scope)
            subject = Entity(scope.id, "甲")
            source = message(scope, "source")
            item = fact(subject, "fact", provenance=(source.id,))
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.register_session(source.session_id)
                await writer.append_messages((source,))
                await writer.save_facts((item,), changed_at=15.0)
            async with storage.session(scope.id) as reader:
                original_token = await reader.get_erasure_token()
                assert await reader.get_messages((source.id,)) == {source.id: source}
                assert await reader.get_fact(item.id) == item

            with pytest.raises(RuntimeError, match="撤销会话删除"):
                async with storage.session(scope.id, write=True) as writer:
                    await writer.delete_session_data(source.session_id)
                    raise RuntimeError("撤销会话删除")
            async with storage.session(scope.id, write=True) as writer:
                assert await writer.get_erasure_token() == original_token
                assert await writer.get_fact(item.id) == item
                await writer.delete_session_data(source.session_id)
                new_token = await writer.get_erasure_token()
                assert (
                    await writer.delete_session_data(source.session_id) == frozenset()
                )
                assert await writer.get_erasure_token() == new_token
            async with storage.session(scope.id, write=True) as writer:
                with pytest.raises(SessionUnavailable):
                    await writer.append_messages((source,))
                fresh_source = replace(source, session_id=SessionId("new-session"))
                await writer.register_session(fresh_source.session_id)
                await writer.append_messages((fresh_source,))
                assert await writer.get_entities((subject.id,)) == {}
                await writer.upsert_entity(subject)
                await writer.save_facts((item,), changed_at=25.0)

            await reinforce_context_facts(
                storage,
                _Clock(),
                scope.id,
                (item.id,),
                expected_erasure_token=original_token,
            )
            async with storage.session(scope.id) as reader:
                assert await reader.get_messages((source.id,)) == {
                    source.id: fresh_source
                }
                assert await reader.get_fact(item.id) == item
                assert await reader.get_salience((item.id,)) == {}
                assert await reader.get_erasure_token() == new_token != original_token

    run(exercise())


def test_purge_rotates_generation_and_rejects_late_reinforcement(
    database: PgDatabase,
) -> None:
    """清空推进代际并保留维度登记，旧派生写入失效。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = replace(space(), memory_decay=True)
            await storage.create_space(scope)
            subject = Entity(scope.id, "甲")
            source = message(scope, "source")
            item = fact(subject, "fact", provenance=(source.id,))
            profile = Profile(
                scope.id, {"组": (ProfileEntry("画像", (item.id,)),)}, 12.0
            )
            async with storage.session(scope.id, write=True) as writer:
                original_token = await writer.get_erasure_token()
                await writer.upsert_entity(subject)
                await writer.register_session(source.session_id)
                await writer.append_messages((source,))
                await writer.save_facts((item,), changed_at=15.0)
                await writer.save_profile(profile)
                await writer.upsert_vectors(((item.id, (1.0,)),), embedding_space="v1")
                await writer.save_salience({item.id: FactSalience(1.1, 20.0)})
            with pytest.raises(RuntimeError, match="撤销清空"):
                async with storage.session(scope.id, write=True) as writer:
                    await writer.purge_space()
                    raise RuntimeError("撤销清空")
            async with storage.session(scope.id) as old:
                assert await old.get_erasure_token() == original_token
                assert await old.get_fact(item.id) == item
                async with storage.session(scope.id, write=True) as writer:
                    await writer.purge_space()
                assert await old.get_fact(item.id) == item
                assert await old.get_erasure_token() == original_token
            async with storage.session(scope.id) as reader:
                new_token = await reader.get_erasure_token()
                assert new_token != original_token
                assert await reader.get_space() == scope
                assert await reader.get_fact(item.id) is None
                assert await reader.get_entities((subject.id,)) == {}
                assert await reader.get_messages((source.id,)) == {}
                assert await reader.get_profile() is None
                assert await reader.list_fact_changes(item.id) == ()
                assert await reader.get_salience((item.id,)) == {}
                with pytest.raises(ValueError, match="维度不一致"):
                    await reader.search_vectors(
                        (1.0, 0.0),
                        1,
                        filters=FactFilter(),
                        reference_time=20.0,
                        embedding_space="v1",
                    )
            async with storage.session(scope.id, write=True) as writer:
                await writer.purge_space()
                assert await writer.get_erasure_token() not in (
                    original_token,
                    new_token,
                )
                await writer.upsert_entity(subject)
                with pytest.raises(SessionUnavailable):
                    await writer.append_messages((source,))
                fresh_source = replace(source, session_id=SessionId("new-session"))
                await writer.register_session(fresh_source.session_id)
                await writer.append_messages((fresh_source,))
                await writer.save_facts((item,), changed_at=25.0)
                with pytest.raises(ValueError, match="维度不一致"):
                    await writer.upsert_vectors(
                        ((item.id, (1.0, 0.0)),), embedding_space="v1"
                    )
                assert (
                    await writer.search_vectors(
                        (1.0,),
                        1,
                        filters=FactFilter(),
                        reference_time=25.0,
                        embedding_space="v1",
                    )
                    == ()
                )
            await reinforce_context_facts(
                storage,
                _Clock(),
                scope.id,
                (item.id,),
                expected_erasure_token=original_token,
            )
            async with storage.session(scope.id) as reader:
                assert await reader.get_salience((item.id,)) == {}

    run(exercise())


@pytest.mark.parametrize("action", ["reschedule", "cancel"])
@pytest.mark.parametrize("erase_session", [True, False])
def test_forgetting_plan_trigger_preserves_cutoff(
    database: PgDatabase, action: str, erase_session: bool
) -> None:
    """删除改期或取消的依据后，旧计划回到主轴但仍已截止。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "行程")
            source = message(scope, "trigger")

            def january(day: int) -> TemporalValue:
                return TemporalValue.from_calendar(
                    datetime(1970, 1, day), TimePrecision.DAY, UTC
                )

            cutoff = january(2)
            closed_at = cutoff.value + timedelta(hours=1).total_seconds()
            original_start = january(3)
            new_start = january(4)
            old = replace(
                fact(subject, "old"),
                kind=FactKind.PLAN,
                valid_at=january(1),
                schedule=Schedule(start=original_start),
            )
            closed = replace(old, invalid_at=cutoff, expired_at=closed_at)
            cause = replace(
                fact(subject, "cause", text=action, provenance=(source.id,)),
                kind=FactKind.EVENT if action == "cancel" else FactKind.PLAN,
                valid_at=cutoff,
                schedule=None if action == "cancel" else Schedule(start=new_start),
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(source.session_id)
                await writer.append_messages((source,))
                await writer.upsert_entity(subject)
                await writer.save_facts((old,), changed_at=100)
                await writer.save_facts(
                    (closed, cause),
                    changed_at=closed_at,
                    cutoff_triggers={
                        old.id: (CutoffTrigger(cause.id, cutoff, (source.id,)),)
                    },
                )
            async with storage.session(scope.id, write=True) as writer:
                if erase_session:
                    await writer.delete_session_data(source.session_id)
                else:
                    await writer.delete_facts((cause.id,))
            async with storage.session(scope.id) as reader:
                assert await reader.get_messages((source.id,)) == (
                    {} if erase_session else {source.id: source}
                )
                assert await reader.get_fact(cause.id) is None
                (entry,) = await reader.query_timeline(TimelineQuery())
                assert entry.fact == closed and not entry.superseded
                assert not entry.fact.valid_at_time(cutoff.value)
                upcoming = TemporalQuery(
                    TemporalIntent.UPCOMING,
                    TimeWindow(original_start.value, new_start.value),
                )
                assert temporal_match(old, upcoming, closed_at, UTC) == 1
                assert temporal_match(entry.fact, upcoming, closed_at, UTC) == 0
                assert all(
                    not change.cutoff_triggers
                    for change in await reader.list_fact_changes(old.id)
                )

    run(exercise())

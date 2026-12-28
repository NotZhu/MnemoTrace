"""验证事实生命周期、强引用、筛选、分页和一跳边。"""

from dataclasses import replace
from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.adapters.postgres.session import PostgresSession
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.enums import Source
from mnemotrace.domain.ids import FactId, MessageId, SessionId
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, Label
from mnemotrace.ports.queries import FactCursor, FactFilter, FactQuery
from mnemotrace.ports.storage import CutoffTrigger

from .conftest import PgDatabase
from .sample import fact, message, pool, run, space

pytestmark = pytest.mark.postgres


def test_fact_updates_keep_fixed_fields_and_first_expiration(
    database: PgDatabase,
) -> None:
    """修改游标按写入顺序分页，幂等重放保留原索引和历史。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "小夏")
            original = message(scope, "a")
            correction = message(scope, "b")
            old = replace(
                fact(subject, "old", provenance=(original.id,)),
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            closed = replace(
                old,
                invalid_at=TemporalValue(30.0, TimePrecision.SECOND),
                expired_at=35.0,
            )
            shortened = replace(
                closed,
                invalid_at=TemporalValue(25.0, TimePrecision.SECOND),
                labels=(Label("food"),),
                sensitive=True,
                provenance=(original.id, correction.id),
            )
            newer = replace(
                fact(subject, "new"), valid_at=TemporalValue(25.0, TimePrecision.SECOND)
            )
            intermediate = replace(
                fact(subject, "intermediate"),
                valid_at=TemporalValue(28.0, TimePrecision.SECOND),
            )
            triggers = (
                CutoffTrigger(
                    intermediate.id, TemporalValue(28.0, TimePrecision.SECOND)
                ),
                CutoffTrigger(newer.id, TemporalValue(25.0, TimePrecision.SECOND)),
            )
            batch = (shortened, newer, intermediate)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.register_session(original.session_id)
                await writer.append_messages((original, correction))
                await writer.save_facts((old,), changed_at=11.0)
                await writer.save_facts((closed,), changed_at=35.0)
                for provenance in ((correction.id,), (correction.id, original.id)):
                    with pytest.raises(ValueError, match="只能按原顺序追加"):
                        await writer.save_facts(
                            (replace(shortened, provenance=provenance),),
                            changed_at=45.0,
                        )
                with pytest.raises(ValueError, match="每项触发须改变截止时点"):
                    await writer.save_facts(
                        batch,
                        changed_at=45.0,
                        cutoff_triggers={old.id: (triggers[0], *triggers)},
                    )
                assert await writer.get_fact(old.id) == closed
                assert await writer.get_fact(intermediate.id) is None
                saved = await writer.save_facts(
                    batch,
                    changed_at=45.0,
                    cutoff_triggers={old.id: triggers},
                )
                assert tuple(change.after for change in saved) == batch
                assert [change.cursor for change in saved] == sorted(
                    change.cursor for change in saved
                )
                assert await writer.save_facts(batch, changed_at=46.0) == ()
                for invalid in (
                    replace(shortened, text="改写正文"),
                    replace(shortened, expired_at=39.0),
                    replace(shortened, invalid_at=None, expired_at=None),
                ):
                    with pytest.raises(ValueError):
                        await writer.save_facts(
                            (fact(subject, "reject"), invalid), changed_at=47.0
                        )
                with pytest.raises(ValueError):
                    await writer.save_facts((newer, newer), changed_at=47.0)
            async with storage.session(scope.id) as reader:
                assert await reader.get_facts((old.id, FactId("reject"))) == {
                    old.id: shortened
                }
                assert await reader.get_fact(old.id, exclude_sensitive=True) is None
                (latest,) = await reader.list_fact_changes(old.id, limit=1)
                assert latest == saved[0]
                assert latest.cutoff_triggers == triggers
                remaining = await reader.list_fact_changes(old.id, after=latest.cursor)
                assert [
                    (c.before, c.after, c.changed_at) for c in (latest, *remaining)
                ] == [
                    (closed, shortened, 45.0),
                    (old, closed, 35.0),
                    (None, old, 11.0),
                ]
                assert (
                    await reader.list_fact_changes(old.id, after=remaining[-1].cursor)
                    == ()
                )
                assert await reader.get_fact(newer.id) == newer
                hits = await reader.search_lexical(
                    "乌龙",
                    5,
                    filters=FactFilter(valid_at=24.0),
                    reference_time=45.0,
                )
                assert [item for item, _ in hits] == [old.id]
                assert await reader.query_facts(
                    FactQuery(
                        FactFilter(
                            subject=old.subject, predicate=old.predicate, valid_at=25.0
                        ),
                        limit=10,
                    ),
                    reference_time=25.0,
                ) == (newer,)
            async with storage.session(scope.id, write=True) as writer:
                await writer.delete_facts((intermediate.id,))
                assert await writer.get_fact(old.id) == shortened
                assert await writer.get_fact(newer.id) == newer
                assert [
                    change.changed_at
                    for change in await writer.list_fact_changes(old.id)
                ] == [35.0, 11.0]

    run(exercise())


def test_appending_sources_preserves_stored_rows_after_erasure(
    database: PgDatabase,
) -> None:
    """擦除来源留下位置空洞后，追加只写新关系和审计。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            subject = Entity(scope.id, "小夏")
            first, third, extra = (
                message(scope, key) for key in ("first", "third", "extra")
            )
            erased = message(scope, "erased", session=SessionId("erase"))
            original = fact(subject, "old", provenance=(first.id, erased.id, third.id))
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(first.session_id)
                await writer.register_session(erased.session_id)
                await writer.append_messages((first, erased, third, extra))
                await writer.upsert_entity(subject)
                await writer.save_facts(
                    (original,),
                    changed_at=20.0,
                )
                assert (
                    await writer.delete_session_data(erased.session_id) == frozenset()
                )

                conn = cast(PostgresSession, writer)._conn
                params = (scope.id.value, original.id.value)
                relations = """
                    SELECT position, message_id, ctid::text
                    FROM mnemotrace.fact_provenance
                    WHERE space_id = %s AND fact_id = %s ORDER BY position
                    """
                fact_row = """
                    SELECT ctid::text FROM mnemotrace.facts
                    WHERE space_id = %s AND fact_id = %s
                    """
                initial_relations = await (
                    await conn.execute(relations, params)
                ).fetchall()
                initial_fact_row = await (
                    await conn.execute(fact_row, params)
                ).fetchone()
                supported = replace(original, provenance=(first.id, third.id, extra.id))
                (change,) = await writer.save_facts((supported,), changed_at=30.0)
                final_relations = await (
                    await conn.execute(relations, params)
                ).fetchall()
                assert final_relations[:-1] == initial_relations
                assert final_relations[-1][:2] == (3, extra.id.value)
                assert (
                    await (await conn.execute(fact_row, params)).fetchone()
                    == initial_fact_row
                )
                assert change.after == supported
                assert await writer.get_fact(original.id) == supported

    run(exercise())


def test_strong_references_and_failed_batches_do_not_publish(
    database: PgDatabase,
) -> None:
    """实体、原文和截止触发只在绑定空间解析，批次验证失败时原子回滚。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope, sibling = space(), space()
            await storage.create_space(scope)
            await storage.create_space(sibling)
            foreign_entity = Entity(sibling.id, "外空间")
            local_entity = Entity(scope.id, "本空间")
            source = message(sibling, "foreign")
            foreign_fact = fact(foreign_entity, "foreign")
            async with storage.session(sibling.id, write=True) as writer:
                await writer.upsert_entity(foreign_entity)
                await writer.register_session(source.session_id)
                await writer.append_messages((source,))
                await writer.save_facts((foreign_fact,), changed_at=10.0)

            good = fact(local_entity, "good")
            candidate = fact(local_entity, "bad")
            local_source = message(scope, "local")
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(local_entity)
                await writer.register_session(local_source.session_id)
                await writer.append_messages((local_source,))
                await writer.save_facts((good,), changed_at=10.0)
                assert await writer.get_facts((foreign_fact.id,)) == {}
                assert await writer.list_fact_changes(foreign_fact.id) == ()
                pending = fact(local_entity, "pending")
                with pytest.raises(ValueError, match="新建手工事实"):
                    await writer.save_facts(
                        (pending, replace(candidate, provenance=(local_source.id,))),
                        changed_at=20.0,
                    )
                assert await writer.get_facts((pending.id, candidate.id)) == {}
                for invalid in (
                    replace(candidate, subject=EntityRef(foreign_entity.id)),
                    replace(candidate, object=EntityRef(foreign_entity.id)),
                    replace(
                        candidate, source=Source.EXTRACTED, provenance=(source.id,)
                    ),
                    replace(
                        candidate,
                        source=Source.EXTRACTED,
                        provenance=(MessageId("missing"),),
                    ),
                    foreign_fact,
                ):
                    with pytest.raises(ValueError):
                        await writer.save_facts((pending, invalid), changed_at=20.0)
                    assert await writer.get_fact(pending.id) is None
                with pytest.raises(ValueError, match="截止须引用"):
                    await writer.save_facts(
                        (
                            pending,
                            replace(
                                candidate,
                                invalid_at=TemporalValue(18.0, TimePrecision.SECOND),
                                expired_at=20.0,
                            ),
                        ),
                        changed_at=20.0,
                        cutoff_triggers={
                            candidate.id: (
                                CutoffTrigger(
                                    foreign_fact.id,
                                    TemporalValue(18.0, TimePrecision.SECOND),
                                ),
                            )
                        },
                    )
                assert await writer.get_fact(pending.id) is None
                with pytest.raises(ValueError):
                    await writer.save_facts(
                        (
                            replace(good, labels=(Label("food"),)),
                            replace(
                                candidate,
                                source=Source.EXTRACTED,
                                provenance=(source.id,),
                            ),
                        ),
                        changed_at=25.0,
                    )
                assert await writer.get_fact(good.id) == good
                assert len(await writer.list_fact_changes(good.id)) == 1
            async with storage.session(scope.id) as reader:
                assert await reader.query_facts(FactQuery(), reference_time=25.0) == (
                    good,
                )

    run(exercise())


def test_fact_filters_and_keyset_paging(database: PgDatabase) -> None:
    """按查询有效时点、任一标签、任一来源和稳定游标查询。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "用户")
            origin = message(scope, "src")
            food = Label("food")
            current = replace(
                fact(subject, "b", provenance=(origin.id,)),
                valid_at=TemporalValue(50.0, TimePrecision.SECOND),
                labels=(food,),
            )
            ended = replace(
                fact(subject, "a"),
                valid_at=TemporalValue(5.0, TimePrecision.SECOND),
                labels=(food,),
                invalid_at=TemporalValue(50.0, TimePrecision.SECOND),
                expired_at=60.0,
            )
            unknown_end = replace(
                fact(subject, "c"),
                invalid_at=TemporalValue(35.0, TimePrecision.SECOND),
                expired_at=60.0,
            )
            future = replace(
                fact(subject, "中"),
                valid_at=TemporalValue(100.0, TimePrecision.SECOND),
                created_at=12.0,
            )
            unknown = fact(subject, "ä")
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.register_session(origin.session_id)
                await writer.append_messages((origin,))
                await writer.save_facts(
                    (unknown, future, ended, current, unknown_end), changed_at=65.0
                )
            async with storage.session(scope.id) as reader:
                assert await reader.query_facts(FactQuery(), reference_time=50.0) == (
                    current,
                    unknown,
                )
                assert await reader.query_facts(
                    FactQuery(FactFilter(state="history")),
                    reference_time=50.0,
                ) == (ended, unknown_end)
                assert await reader.query_facts(
                    FactQuery(FactFilter(state="history", valid_at=50.0)),
                    reference_time=0.0,
                ) == (ended,)
                filtered = FactFilter(
                    state="all",
                    subject=current.subject,
                    predicate=current.predicate,
                    labels=(Label("music"), food),
                    provenance=(MessageId("absent"), origin.id),
                )
                assert await reader.query_facts(
                    FactQuery(filtered), reference_time=50.0
                ) == (current,)
                timeline = FactFilter(state="all")
                first = await reader.query_facts(
                    FactQuery(timeline, limit=2), reference_time=50.0
                )
                assert first == (future, ended)
                cursor = FactCursor(first[-1].created_at, first[-1].id)
                assert await reader.query_facts(
                    FactQuery(timeline, after=cursor),
                    reference_time=50.0,
                ) == (current, unknown_end, unknown)
                assert await reader.query_facts(
                    FactQuery(
                        FactFilter(
                            state="all",
                            subject=current.subject,
                            predicate=current.predicate,
                        ),
                        limit=10,
                    ),
                    reference_time=50.0,
                ) == (
                    future,
                    ended,
                    current,
                    unknown_end,
                    unknown,
                )

    run(exercise())


def test_edges_follow_direction_time_and_visibility(database: PgDatabase) -> None:
    """一跳只返回实体关系，自环去重，按有效起点排序。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            a, b = Entity(scope.id, "甲"), Entity(scope.id, "乙")
            outbound = replace(
                fact(a, "out"),
                object=EntityRef(b.id),
                valid_at=TemporalValue(20.0, TimePrecision.SECOND),
            )
            inbound = replace(
                fact(b, "in"),
                object=EntityRef(a.id),
                valid_at=TemporalValue(20.0, TimePrecision.SECOND),
            )
            loop = replace(
                fact(a, "loop"),
                object=EntityRef(a.id),
                valid_at=TemporalValue(25.0, TimePrecision.SECOND),
            )
            secret = replace(fact(a, "secret"), object=EntityRef(b.id), sensitive=True)
            ended = replace(
                fact(a, "ended"),
                object=EntityRef(b.id),
                invalid_at=TemporalValue(20.0, TimePrecision.SECOND),
                expired_at=30.0,
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(a)
                await writer.upsert_entity(b)
                await writer.save_facts(
                    (outbound, inbound, loop, secret, ended, fact(a, "literal")),
                    changed_at=30.0,
                )
            async with storage.session(scope.id) as reader:
                assert await reader.relation_facts_for_entity(
                    a.id, reference_time=30.0, limit=10
                ) == (
                    loop,
                    inbound,
                    outbound,
                    secret,
                )
                assert await reader.relation_facts_for_entity(
                    a.id, reference_time=30.0, direction="in", limit=10
                ) == (
                    loop,
                    inbound,
                )
                assert await reader.relation_facts_for_entity(
                    a.id,
                    reference_time=30.0,
                    direction="out",
                    exclude_sensitive=True,
                    limit=10,
                ) == (loop, outbound)
                assert await reader.relation_facts_for_entity(
                    a.id,
                    reference_time=30.0,
                    valid_at=20.0,
                    limit=1,
                ) == (inbound,)

    run(exercise())


def test_space_calendar_and_schedule_round_trip(database: PgDatabase) -> None:
    """事实表、审计快照与触发记录均保留同一 UTC 时刻的不同精度。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = replace(space(), timezone="Asia/Shanghai")
            await storage.create_space(scope)
            subject = Entity(scope.id, "合成用户")
            zone = ZoneInfo(scope.timezone)

            def at(unit: TimePrecision) -> TemporalValue:
                return TemporalValue.from_calendar(datetime(2026, 10, 1), unit, zone)

            values = [
                replace(
                    fact(subject, unit.value), kind=FactKind.EVENT, valid_at=at(unit)
                )
                for unit in TimePrecision
            ]
            plan = replace(
                fact(subject, "plan"),
                kind=FactKind.PLAN,
                valid_at=at(TimePrecision.YEAR),
                schedule=Schedule(
                    start=at(TimePrecision.MONTH), deadline=at(TimePrecision.DAY)
                ),
            )
            values.append(
                replace(
                    fact(subject, "iso-week"),
                    valid_at=TemporalValue.from_iso_week(2026, 1, zone),
                )
            )
            values.append(
                replace(
                    fact(subject, "ended"),
                    kind=FactKind.EVENT,
                    valid_at=at(TimePrecision.YEAR),
                    invalid_at=at(TimePrecision.MONTH),
                    expired_at=10,
                )
            )
            values.append(replace(fact(subject, "midnight"), created_at=57600.0))
            state = fact(subject, "state")
            end = at(TimePrecision.MONTH)
            closed = replace(state, invalid_at=end, expired_at=100)
            trigger = CutoffTrigger(FactId("MONTH"), end)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((*values, plan, state), changed_at=90)
                await writer.save_facts(
                    (closed,), changed_at=100, cutoff_triggers={state.id: (trigger,)}
                )
            stats = await storage.get_space_stats(scope.id, reference_time=86400.0)
            assert stats.daily_fact_counts["1970-01-02"] == 1
            async with storage.session(scope.id) as reader:
                assert await reader.get_space() == scope
                expected = {item.id: item for item in (*values, plan, closed)}
                assert await reader.get_facts(tuple(expected)) == expected
                assert (await reader.list_fact_changes(plan.id))[0].after == plan
                change = (await reader.list_fact_changes(state.id))[0]
                assert (
                    change.before == state
                    and change.after == closed
                    and change.cutoff_triggers == (trigger,)
                )
            async with connections.connection() as conn:
                point = {"value": 1, "precision": "DAY"}
                for data in (
                    {},
                    {"start": None, "end": point, "deadline": point},
                    {"start": point, "end": point, "deadline": None},
                    {
                        "start": dict(point, precision="INVALID"),
                        "end": None,
                        "deadline": None,
                    },
                    {"start": dict(point, value=True), "end": None, "deadline": None},
                ):
                    with pytest.raises(psycopg.errors.CheckViolation):
                        async with conn.transaction():
                            await conn.execute(
                                "UPDATE mnemotrace.facts SET schedule=%s WHERE space_id=%s AND fact_id=%s",
                                (Jsonb(data), scope.id.value, plan.id.value),
                            )
                with pytest.raises(psycopg.errors.CheckViolation):
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE mnemotrace.facts SET valid_at_precision=NULL WHERE space_id=%s AND fact_id=%s",
                            (scope.id.value, plan.id.value),
                        )

    run(exercise())


def test_daylight_saving_days_preserve_local_boundaries(database: PgDatabase) -> None:
    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = replace(space(), timezone="America/New_York")
            await storage.create_space(scope)
            subject = Entity(scope.id, "夏令时测试")
            zone = ZoneInfo(scope.timezone)
            days = [
                replace(
                    fact(subject, day.date().isoformat()),
                    kind=FactKind.EVENT,
                    valid_at=TemporalValue.from_calendar(day, TimePrecision.DAY, zone),
                )
                for day in (datetime(2026, 3, 8), datetime(2026, 11, 1))
            ]
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts(days, changed_at=10)
            async with storage.session(scope.id) as reader:
                saved = await reader.get_facts(tuple(day.id for day in days))
                for day, hours in zip(days, (23, 25), strict=True):
                    start = saved[day.id].valid_at
                    assert start is not None
                    assert start.window(zone).end - start.value == hours * 3600

    run(exercise())

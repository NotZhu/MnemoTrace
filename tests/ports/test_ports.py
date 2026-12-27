"""验证会话记忆端口可以通过内存替身组合使用。"""

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from math import inf, nan
from typing import assert_type, cast

import pytest

from mnemotrace import Memory
from mnemotrace.application.operations import ErasedWrite
from mnemotrace.application.profile import read_visible_profile
from mnemotrace.application.remember import MessageInput
from mnemotrace.application.salience import reinforce_context_facts
from mnemotrace.application.sessions import (
    create_session,
    create_session_registration,
    resolve_session,
)
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.enums import ProfileGroup, Role, Source
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import (
    EntityId,
    FactId,
    MessageId,
    SessionId,
    SpaceId,
)
from mnemotrace.domain.message import Message
from mnemotrace.domain.profile import Profile, ProfileEntry
from mnemotrace.domain.salience import FactSalience
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, Label, LiteralValue, Predicate
from mnemotrace.ports.inference import LLM, DecisionModel, Embedder
from mnemotrace.ports.queries import (
    FactCursor,
    FactFilter,
    FactQuery,
    TimelineCursor,
    TimelineQuery,
)
from mnemotrace.ports.reranker import Reranker
from mnemotrace.ports.runtime import Clock, IdGenerator
from mnemotrace.ports.storage import (
    CutoffTrigger,
    GraphEdge,
    GraphEdgeBatch,
    SpaceReader,
    Storage,
    validate_cutoff_triggers,
)

from ..ports.decision import FakeDecision
from .fakes import (
    FakeClock,
    FakeEmbedder,
    FakeIdGenerator,
    FakeLLM,
    FakeReranker,
    FakeStorage,
)

_SPACE = Space(SpaceId("space"), "owner", "测试空间", 0.0)
_SUBJECT = Entity(_SPACE.id, "用户")
_FACT = Fact(
    kind=FactKind.STATE,
    id=FactId("fact"),
    space_id=_SPACE.id,
    subject=EntityRef(_SUBJECT.id),
    predicate=Predicate("喜欢"),
    object=LiteralValue("茶"),
    text="喜欢喝茶",
    valid_at=None,
    invalid_at=None,
    created_at=10.0,
    expired_at=None,
    provenance=(),
    labels=(),
    sensitive=False,
    source=Source.MANUAL,
)


@pytest.mark.parametrize("missing", ["llm", "embedder", "decision"])
def test_memory_requires_inference_backends(missing: str) -> None:
    """装配时拒绝缺少推理端口，纯助手批次也不能绕过校验。"""
    with pytest.raises(ValueError, match="配置.+模型"):
        Memory(
            decision=cast(DecisionModel, None)
            if missing == "decision"
            else FakeDecision(),
            space_id=_SPACE.id,
            storage=FakeStorage(),
            llm=cast(LLM, None) if missing == "llm" else FakeLLM(),
            embedder=cast(Embedder, None) if missing == "embedder" else FakeEmbedder(),
            clock=FakeClock(),
            ids=FakeIdGenerator(),
        )


def test_ports_smoke() -> None:
    """通过协议类型组装模型调用、空间写入、原文读取与检索。"""

    async def exercise(write: bool) -> None:
        clock: Clock = FakeClock()
        storage: Storage = FakeStorage(clock=clock)
        llm: LLM = FakeLLM()
        embedder: Embedder = FakeEmbedder()
        reranker: Reranker = FakeReranker()
        ids: IdGenerator = FakeIdGenerator()
        now = clock.now()
        space = Space(ids.new_space_id(), "owner", "测试空间", now)
        subject = Entity(space.id, "用户")
        await storage.create_space(space)
        session_id = await create_session(storage, space.id, ids)
        completion = await llm.complete(system="返回原文", prompt="喜欢喝茶")
        structured = await llm.complete_json(
            system="返回结构化字段",
            prompt=completion.text,
            schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        )
        message = Message(
            ids.new_message_id(),
            space.id,
            session_id,
            Role.USER,
            completion.text,
            None,
            now,
        )
        fact = replace(
            _FACT,
            id=ids.new_fact_id(),
            space_id=space.id,
            subject=EntityRef(subject.id),
            text=completion.text,
            created_at=now,
            provenance=(message.id,),
            source=Source.EXTRACTED,
        )
        (vector,) = await embedder.embed((fact.text,))
        assert structured == {"text": message.content}
        assert completion.finish_reason is None
        assert len(vector) == embedder.dim
        assert await embedder.embed(()) == ()

        async with storage.session(space.id, write=True) as session:
            assert session.space_id == space.id
            await session.append_messages((message, message))
            assert await session.upsert_entity(subject) == subject
            await session.save_facts((fact,), changed_at=now)
            await session.upsert_vectors(
                ((fact.id, vector),), embedding_space=embedder.embedding_space
            )

        async def check_reads(reader: SpaceReader) -> None:
            assert await reader.get_space() == space
            assert await reader.last_messages(session_id, limit=2) == (message,)
            assert await reader.get_fact(fact.id) == fact
            assert await reader.get_entities(
                entity_ids=(subject.id, EntityId("absent"))
            ) == {subject.id: subject}
            assert await reader.get_messages((message.id, MessageId("absent"))) == {
                message.id: message
            }

            filters = FactFilter()
            vector_hits = await reader.search_vectors(
                vector,
                1,
                filters=filters,
                reference_time=now,
                embedding_space=embedder.embedding_space,
            )
            lexical_hits = await reader.search_lexical(
                "喝茶", 1, filters=filters, reference_time=now
            )
            assert vector_hits == lexical_hits == ((fact.id, 1.0),)
            candidate_ids = (vector_hits[0][0], lexical_hits[0][0], FactId("absent"))
            assert await reader.get_facts(fact_ids=candidate_ids) == {fact.id: fact}
            assert await reader.get_salience(fact_ids=candidate_ids) == {
                fact.id: FactSalience()
            }

        async with storage.session(space.id, write=write) as reader_session:
            assert_type(reader_session, SpaceReader)
            await check_reads(reader_session)

        assert await reranker.rerank(
            "喝茶", ((FactId("other"), "看书"), (fact.id, fact.text))
        ) == ((FactId("other"), 0.0), (fact.id, 1.0))

    asyncio.run(exercise(write=False))


def test_resolve_session_skips_used_ids_and_preserves_erasure() -> None:
    """生成的会话标识不得碰撞已擦除或仍在使用的业务会话。"""

    async def exercise() -> None:
        storage = FakeStorage()
        await storage.create_space(_SPACE)
        ids = FakeIdGenerator()
        async with storage.session(_SPACE.id, write=True) as writer:
            erased, active = SessionId("session-0"), SessionId("session-1")
            assert await resolve_session(writer, erased, ids) == erased
            await writer.delete_session_data(erased)
            with pytest.raises(ErasedWrite):
                await resolve_session(writer, erased, ids)
            await writer.register_session(active)
            assert await resolve_session(writer, active, ids) == active
            assert await resolve_session(writer, None, ids) == SessionId("session-2")
            await writer.purge_space()
            with pytest.raises(ErasedWrite):
                await resolve_session(writer, active, ids)

    asyncio.run(exercise())


def test_session_pagination_uses_controlled_time_and_unique_ids() -> None:
    """新会话排在前面，同一时刻登记的会话按标识排序。"""

    async def exercise() -> None:
        clock = FakeClock(at=20.0)
        storage: Storage = FakeStorage(clock=clock)
        ids = FakeIdGenerator()
        await storage.create_space(_SPACE)
        first_id = ids.new_session_id()
        second_id = ids.new_session_id()
        async with storage.session(_SPACE.id, write=True) as writer:
            second = await writer.register_session(second_id)
            first = await writer.register_session(first_id)
        clock.at = 30.0
        latest = await create_session_registration(storage, _SPACE.id, ids)
        assert len({first.session_id, second.session_id, latest.session_id}) == 3
        assert first.created_at.timestamp() == second.created_at.timestamp() == 20.0
        assert latest.created_at.timestamp() == 30.0

        async with storage.session(_SPACE.id) as reader:
            (page_one,) = await reader.list_sessions(after=None, limit=1)
            (page_two,) = await reader.list_sessions(after=page_one, limit=1)
            (page_three,) = await reader.list_sessions(after=page_two, limit=1)
            assert (page_one, page_two, page_three) == (latest, first, second)
            assert not await reader.list_sessions(after=page_three, limit=1)

        # 写入消息与关联事实后，会话读取应返回首条用户消息预览、消息数与去重记忆数。
        first_msg = Message(
            MessageId("m1"), _SPACE.id, first_id, Role.ASSISTANT, "开场白", None, 21.0
        )
        user_msg = Message(
            MessageId("m2"),
            _SPACE.id,
            first_id,
            Role.USER,
            "偏好浅烘手冲咖啡",
            None,
            22.0,
        )
        fact = replace(
            _FACT, provenance=(first_msg.id, user_msg.id), source=Source.EXTRACTED
        )
        async with storage.session(_SPACE.id, write=True) as writer:
            await writer.append_messages((first_msg, user_msg))
            await writer.upsert_entity(_SUBJECT)
            await writer.save_facts((fact,), changed_at=22.0)
        async with storage.session(_SPACE.id) as reader:
            hydrated = await reader.get_session(first_id)
            assert hydrated is not None
            assert hydrated.preview == "偏好浅烘手冲咖啡"
            assert hydrated.message_count == 2
            assert hydrated.fact_count == 1
            empty = await reader.get_session(second_id)
            assert empty is not None
            assert empty.preview is None
            assert empty.message_count == 0
            assert empty.fact_count == 0

    asyncio.run(exercise())


def test_reinforce_context_facts_reads_latest_eligible_states() -> None:
    """重复调用累计强化，仅计入在请求时点有效且写回时可见的事实。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        clock = FakeClock()
        now = clock.now()
        reference_time = now - 10.0
        closed = replace(
            _FACT,
            id=FactId("closed"),
            invalid_at=TemporalValue(reference_time, TimePrecision.SECOND),
            expired_at=reference_time,
        )
        future = replace(
            _FACT,
            id=FactId("future"),
            valid_at=TemporalValue(reference_time + 5.0, TimePrecision.SECOND),
        )
        sensitive = replace(_FACT, id=FactId("sensitive"), sensitive=True)
        missing = FactId("missing")
        profile = Profile(
            _SPACE.id, {"偏好": (ProfileEntry("喝茶", (_FACT.id,)),)}, now
        )
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.save_facts((_FACT, closed, future, sensitive), changed_at=now)
            await session.save_profile(profile)
            token = await session.get_erasure_token()

        fact_ids = (_FACT.id, closed.id, future.id, sensitive.id, missing)
        for expected in (1.5, 2.0):
            await reinforce_context_facts(
                storage,
                clock,
                _SPACE.id,
                (*fact_ids, _FACT.id),
                reference_time=reference_time,
                expected_erasure_token=token,
                exclude_sensitive=True,
            )
            async with storage.session(_SPACE.id) as session:
                states = await session.get_salience(fact_ids)
                assert states == {
                    _FACT.id: FactSalience(expected, now),
                    closed.id: FactSalience(),
                    future.id: FactSalience(),
                    sensitive.id: FactSalience(),
                }
                assert await session.get_salience(fact_ids, exclude_sensitive=True) == {
                    fact_id: state
                    for fact_id, state in states.items()
                    if fact_id != sensitive.id
                }
                (created,) = await session.list_fact_changes(_FACT.id)
                assert created.before is None
                assert created.after == await session.get_fact(_FACT.id) == _FACT
                assert await session.get_profile() == profile

        async with storage.session(_SPACE.id, write=True) as session:
            with pytest.raises(ValueError, match="绑定空间"):
                await session.save_salience(
                    {_FACT.id: FactSalience(3.0, now), missing: FactSalience()}
                )
            assert await session.get_salience((_FACT.id,)) == {
                _FACT.id: FactSalience(2.0, now)
            }

    asyncio.run(exercise())


def test_reinforce_context_facts_after_effective_cutoff() -> None:
    """请求时选中的事实可以在有效期结束后写回显著度。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        clock = FakeClock()
        write_time = clock.now()
        reference_time = write_time - 10.0
        fact = replace(
            _FACT,
            invalid_at=TemporalValue(reference_time + 5.0, TimePrecision.SECOND),
            expired_at=reference_time,
        )
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.save_facts((fact,), changed_at=reference_time)

        async with storage.session(_SPACE.id) as session:
            selected = await session.query_facts(
                FactQuery(), reference_time=reference_time
            )
            assert selected == (fact,)
            token = await session.get_erasure_token()

        await reinforce_context_facts(
            storage,
            clock,
            _SPACE.id,
            tuple(selected_fact.id for selected_fact in selected),
            reference_time=reference_time,
            expected_erasure_token=token,
        )
        async with storage.session(_SPACE.id) as session:
            assert await session.get_salience((fact.id,)) == {
                fact.id: FactSalience(1.5, write_time)
            }

    asyncio.run(exercise())


def test_message_replay_retains_first_created_at_and_append_order() -> None:
    """同 ID 重试沿用原收录时刻，原文字段冲突时拒绝整批追加。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        await storage.create_space(_SPACE)
        session_id = SessionId("session")
        original = Message(
            MessageId("original"),
            _SPACE.id,
            session_id,
            Role.USER,
            "记得喝茶",
            5.0,
            10.0,
        )
        following = replace(
            original, id=MessageId("following"), content="记下了", created_at=20.0
        )
        retry = replace(original, created_at=30.0)
        rejected = replace(following, id=MessageId("rejected"))
        async with storage.session(_SPACE.id, write=True) as session:
            await session.register_session(session_id)
            await session.append_messages((original, following))
        async with storage.session(_SPACE.id, write=True) as session:
            await session.append_messages((retry,))
            for conflicting in (
                replace(retry, content="另一段原文"),
                replace(retry, sent_at=6.0),
            ):
                with pytest.raises(ValueError, match="冲突"):
                    await session.append_messages((rejected, conflicting))

        async with storage.session(_SPACE.id) as session:
            assert await session.get_messages((original.id, rejected.id)) == {
                original.id: original
            }
            assert await session.last_messages(session_id, limit=3) == (
                original,
                following,
            )

    asyncio.run(exercise())


def test_fact_filter_rejects_a_time_for_the_full_timeline() -> None:
    """完整时间线与显式有效时点互斥。"""
    with pytest.raises(ValueError, match="valid_at"):
        FactFilter(state="all", valid_at=0.0)


@pytest.mark.parametrize("value", [nan, inf, -inf])
def test_fact_filter_rejects_nonfinite_times(value: float) -> None:
    """任何显式筛选时点都须是有限的 UTC 秒数。"""
    with pytest.raises(ValueError, match="valid_at"):
        FactFilter(valid_at=value)
    with pytest.raises(ValueError, match="overlap_start"):
        FactFilter(overlap_start=value, overlap_end=10.0)
    with pytest.raises(ValueError, match="overlap_end"):
        FactFilter(overlap_start=0.0, overlap_end=value)


def test_fact_query_time_filters_and_cursor() -> None:
    """校验时间边界、过滤组合和同收录时刻的续页。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        await storage.create_space(_SPACE)
        message = Message(
            MessageId("source"),
            _SPACE.id,
            SessionId("session"),
            Role.USER,
            "今天开始喝茶",
            None,
            10.0,
        )
        food = Label("food")
        preferences = Label("user_preferences")
        ended = replace(
            _FACT,
            id=FactId("a"),
            valid_at=TemporalValue(20.0, TimePrecision.SECOND),
            labels=(food,),
            provenance=(message.id,),
            source=Source.EXTRACTED,
            invalid_at=TemporalValue(100.0, TimePrecision.SECOND),
            expired_at=100.0,
        )
        current = replace(
            _FACT,
            id=FactId("b"),
            valid_at=TemporalValue(100.0, TimePrecision.SECOND),
            labels=(food, preferences),
            provenance=(message.id,),
            source=Source.EXTRACTED,
        )
        unknown_end = replace(
            _FACT,
            id=FactId("c"),
            invalid_at=TemporalValue(90.0, TimePrecision.SECOND),
            expired_at=100.0,
        )
        future = replace(
            _FACT,
            id=FactId("d"),
            valid_at=TemporalValue(120.0, TimePrecision.SECOND),
            labels=(Label("music"),),
            provenance=(message.id,),
            source=Source.EXTRACTED,
        )
        unknown = replace(_FACT, id=FactId("e"), created_at=50.0)
        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.register_session(message.session_id)
            await session.append_messages((message,))
            await session.save_facts(
                (future, current, unknown, unknown_end, ended), changed_at=100.0
            )

        async with storage.session(_SPACE.id) as session:
            assert await session.query_facts(FactQuery(), reference_time=100.0) == (
                unknown,
                current,
            )
            assert await session.query_facts(
                FactQuery(filters=FactFilter(state="history")), reference_time=100.0
            ) == (ended, unknown_end)
            history_at = FactFilter(state="history", valid_at=100.0)
            assert await session.query_facts(
                FactQuery(filters=history_at), reference_time=70.0
            ) == (ended,)
            assert await session.query_facts(
                FactQuery(
                    FactFilter(
                        subject=_FACT.subject, predicate=_FACT.predicate, valid_at=100.0
                    ),
                    limit=10,
                ),
                reference_time=100.0,
            ) == (current,)
            filters = FactFilter(state="all")
            first = await session.query_facts(
                FactQuery(filters=filters, limit=2), reference_time=100.0
            )
            assert first == (unknown, ended)
            cursor = FactCursor(first[-1].created_at, first[-1].id)
            assert await session.query_facts(
                FactQuery(filters=filters, after=cursor), reference_time=100.0
            ) == (current, unknown_end, future)
            scoped = FactFilter(
                state="all",
                subject=_FACT.subject,
                predicate=_FACT.predicate,
                labels=(food, preferences),
                provenance=(MessageId("other"), message.id),
            )
            assert await session.query_facts(
                FactQuery(filters=scoped), reference_time=100.0
            ) == (ended, current)

    asyncio.run(exercise())


def test_profile_retains_valid_entries_after_fact_updates() -> None:
    async def exercise() -> None:
        storage: Storage = FakeStorage()
        await storage.create_space(_SPACE)
        subject = Entity.user(_SPACE.id)
        message = Message(
            MessageId("profile-source"),
            _SPACE.id,
            SessionId("profile-session"),
            Role.USER,
            "我喜欢喝茶，也喜欢散步。",
            None,
            10.0,
        )
        group = ProfileGroup.PREFERENCES
        first = replace(
            _FACT,
            subject=EntityRef(subject.id),
            provenance=(message.id,),
            source=Source.EXTRACTED,
            profile_groups=(group,),
        )
        second = replace(
            first, id=FactId("other"), object=LiteralValue("散步"), text="喜欢散步"
        )
        expires = ProfileEntry(first.text, (first.id,))
        remains = ProfileEntry(second.text, (second.id,))
        saved = Profile(_SPACE.id, {group: (expires, remains)}, 20.0)

        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(subject)
            await session.register_session(message.session_id)
            await session.append_messages((message,))
            await session.save_facts((first, second), changed_at=20.0)
            await session.save_profile(saved)

            labeled = replace(first, labels=(Label("food"),))
            await session.save_facts((labeled,), changed_at=30.0)
            assert await session.get_profile() == saved

            closed = replace(
                labeled,
                invalid_at=TemporalValue(50.0, TimePrecision.SECOND),
                expired_at=40.0,
            )
            await session.save_facts((closed,), changed_at=40.0)
            before = await read_visible_profile(session, reference_time=49.0)
            assert before is not None and before.data[group] == (expires, remains)
            after = await read_visible_profile(session, reference_time=50.0)
            assert after is not None and after.data[group] == (remains,)
            assert await session.get_profile() == saved

            await session.save_facts(
                (replace(closed, sensitive=True),), changed_at=51.0
            )
            assert await session.get_profile() == saved.update(
                {group: (remains,)}, 20.0
            )

    asyncio.run(exercise())


def test_restricted_reads_hide_sensitive_facts() -> None:
    """受限读取隐藏敏感事实，图与索引在截取前完成过滤。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        embedder: Embedder = FakeEmbedder()
        await storage.create_space(_SPACE)
        target = Entity(_SPACE.id, "茶")
        edge = replace(
            _FACT,
            object=EntityRef(target.id),
            valid_at=TemporalValue(20.0, TimePrecision.SECOND),
        )
        sensitive = replace(
            edge,
            id=FactId("sensitive"),
            text="茶 茶",
            valid_at=TemporalValue(40.0, TimePrecision.SECOND),
            sensitive=True,
        )
        literal = replace(
            _FACT,
            id=FactId("literal"),
            valid_at=TemporalValue(30.0, TimePrecision.SECOND),
        )
        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.upsert_entity(target)
            await session.save_facts((edge, sensitive, literal), changed_at=50.0)
            await session.upsert_vectors(
                ((edge.id, (0.5, 0.5)), (sensitive.id, (1.0, 0.0))),
                embedding_space=embedder.embedding_space,
            )
        async with storage.session(_SPACE.id) as session:
            assert await session.get_fact(sensitive.id) == sensitive
            assert await session.get_fact(sensitive.id, exclude_sensitive=True) is None
            assert await session.get_fact(edge.id, exclude_sensitive=True) == edge
            assert await session.get_facts(
                (edge.id, sensitive.id, FactId("absent")), exclude_sensitive=True
            ) == {edge.id: edge}
            assert await session.relation_facts_for_entity(
                _SUBJECT.id,
                reference_time=50.0,
                direction="out",
                exclude_sensitive=True,
                limit=1,
            ) == (edge,)
            assert (
                await session.relation_facts_for_entity(
                    target.id, reference_time=50.0, direction="out", limit=1
                )
                == ()
            )

            filters = FactFilter(exclude_sensitive=True)
            visible_edge = GraphEdge(edge.id, _SUBJECT.id, target.id)
            hidden_edge = GraphEdge(sensitive.id, _SUBJECT.id, target.id)
            assert await session.adjacent_edges(
                (_SUBJECT.id, target.id), filters=filters, reference_time=50.0, limit=1
            ) == GraphEdgeBatch((visible_edge,), False)
            assert await session.adjacent_edges(
                (target.id,), filters=FactFilter(), reference_time=50.0, limit=1
            ) == GraphEdgeBatch((visible_edge,), True)
            assert await session.adjacent_edges(
                (target.id,),
                filters=FactFilter(),
                reference_time=50.0,
                limit=1,
                exclude_fact_ids=(edge.id,),
            ) == GraphEdgeBatch((hidden_edge,), False)
            assert await session.get_relation_edges(
                (edge.id, sensitive.id, literal.id), exclude_sensitive=True
            ) == {edge.id: visible_edge}
            assert await session.outgoing_edges(
                (target.id, _SUBJECT.id, _SUBJECT.id),
                filters=filters,
                reference_time=50.0,
                limit=2,
                predicates=(edge.predicate,),
            ) == (visible_edge,)
            assert await session.search_lexical(
                "茶", 1, filters=filters, reference_time=50.0, min_score=1.0
            ) == ((edge.id, 1.0),)
            hits = await session.search_vectors(
                (1.0, 0.0),
                1,
                filters=filters,
                reference_time=50.0,
                embedding_space=embedder.embedding_space,
                min_score=0.5,
            )
            assert tuple(fact_id for fact_id, _ in hits) == (edge.id,)
            assert (
                await session.search_vectors(
                    (1.0, 0.0),
                    1,
                    filters=filters,
                    reference_time=50.0,
                    embedding_space=embedder.embedding_space,
                    min_score=0.8,
                )
                == ()
            )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("previous_sources", "submitted_sources", "expected_error"),
    [
        (None, (), "须提供"),
        ((), (), None),
        (("support",), (), "须提供"),
        (None, ("support",), None),
        ((), ("unrelated",), "须来自"),
    ],
)
def test_validate_cutoff_trigger_sources(
    previous_sources: tuple[str, ...] | None,
    submitted_sources: tuple[str, ...],
    expected_error: str | None,
) -> None:
    """来源必须属于写入后的触发事实，原先无来源的已有事实允许省略。"""
    cutoff_at = 20.0
    closed = replace(
        _FACT,
        invalid_at=TemporalValue(cutoff_at, TimePrecision.SECOND),
        expired_at=30.0,
    )
    cause = replace(
        _FACT,
        id=FactId("cause"),
        valid_at=TemporalValue(cutoff_at, TimePrecision.SECOND),
        provenance=(MessageId("support"),),
        source=Source.EXTRACTED if previous_sources is None else Source.MANUAL,
    )
    existing_causes = (
        {}
        if previous_sources is None
        else {
            cause.id: replace(cause, provenance=tuple(map(MessageId, previous_sources)))
        }
    )
    triggers = (
        CutoffTrigger(
            cause.id,
            TemporalValue(cutoff_at, TimePrecision.SECOND),
            tuple(map(MessageId, submitted_sources)),
        ),
    )
    if expected_error is None:
        validate_cutoff_triggers(
            _FACT, closed, triggers, {cause.id: cause}, existing_causes=existing_causes
        )
    else:
        with pytest.raises(ValueError, match=expected_error):
            validate_cutoff_triggers(
                _FACT,
                closed,
                triggers,
                {cause.id: cause},
                existing_causes=existing_causes,
            )


def test_fact_replacement_keeps_each_body_for_its_effective_time() -> None:
    """旧事实截止后保留原索引，新事实从同一时点生效。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        embedder: Embedder = FakeEmbedder()
        await storage.create_space(_SPACE)
        cutoff, published_at = 40.0, 50.0
        original = replace(_FACT, valid_at=TemporalValue(20.0, TimePrecision.SECOND))
        closed = replace(
            original,
            invalid_at=TemporalValue(cutoff, TimePrecision.SECOND),
            expired_at=published_at,
        )
        successor = replace(
            original,
            id=FactId("successor"),
            object=LiteralValue("咖啡"),
            text="喜欢喝咖啡",
            valid_at=TemporalValue(cutoff, TimePrecision.SECOND),
            created_at=published_at,
        )
        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.save_facts((original,), changed_at=10.0)
            await session.upsert_vectors(
                ((original.id, (1.0, 0.0)),), embedding_space=embedder.embedding_space
            )
        async with storage.session(_SPACE.id, write=True) as session:
            await session.save_facts(
                (closed, successor),
                changed_at=published_at,
                cutoff_triggers={
                    closed.id: (
                        CutoffTrigger(
                            successor.id, TemporalValue(cutoff, TimePrecision.SECOND)
                        ),
                    )
                },
            )
            await session.upsert_vectors(
                ((successor.id, (1.0, 0.0)),), embedding_space=embedder.embedding_space
            )
            await session.save_facts((closed, successor), changed_at=60.0)

        async with storage.session(_SPACE.id) as session:
            assert await session.get_facts((original.id,), exclude_sensitive=True) == {
                original.id: closed
            }
            (latest,) = await session.list_fact_changes(original.id, limit=1)
            assert latest.cutoff_triggers == (
                CutoffTrigger(
                    successor.id, TemporalValue(cutoff, TimePrecision.SECOND)
                ),
            )
            (created,) = await session.list_fact_changes(
                original.id, after=latest.cursor
            )
            assert (latest.before, latest.after, latest.changed_at) == (
                original,
                closed,
                published_at,
            )
            assert (created.before, created.after, created.changed_at) == (
                None,
                original,
                10.0,
            )
            (successor_created,) = await session.list_fact_changes(successor.id)
            assert (successor_created.before, successor_created.after) == (
                None,
                successor,
            )

            for filters, expected in (
                (FactFilter(valid_at=cutoff - 1.0), closed),
                (FactFilter(valid_at=cutoff), successor),
                (FactFilter(state="history", valid_at=cutoff), closed),
            ):
                assert await session.query_facts(
                    FactQuery(filters=filters), reference_time=published_at
                ) == (expected,)
                assert await session.search_lexical(
                    "喜欢喝", 2, filters=filters, reference_time=published_at
                ) == ((expected.id, 1.0),)
                assert await session.search_vectors(
                    (1.0, 0.0),
                    2,
                    filters=filters,
                    reference_time=published_at,
                    embedding_space=embedder.embedding_space,
                ) == ((expected.id, 1.0),)

        async with storage.session(_SPACE.id, write=True) as session:
            await session.delete_facts((original.id,))
            assert await session.get_fact(successor.id) == successor

    asyncio.run(exercise())


def test_delete_session_data_removes_facts_and_source_history() -> None:
    """删除来源时同时撤下派生读模型和仍含该来源的修改记录。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        await storage.create_space(_SPACE)
        removed = Message(
            MessageId("removed"),
            _SPACE.id,
            SessionId("removed"),
            Role.USER,
            "喜欢喝茶、看书，计划参加下次活动",
            30.0,
            10.0,
        )
        kept = replace(
            removed,
            id=MessageId("kept"),
            session_id=SessionId("kept"),
            content="喜欢喝茶，也喜欢看书",
        )
        withdrawn = replace(
            _FACT,
            source=Source.EXTRACTED,
            provenance=(removed.id,),
            invalid_at=TemporalValue(18.0, TimePrecision.SECOND),
            expired_at=18.0,
        )
        scheduled = replace(
            _FACT,
            id=FactId("scheduled"),
            object=LiteralValue("活动"),
            text="计划参加下次活动",
            valid_at=TemporalValue(120.0, TimePrecision.SECOND),
            source=Source.EXTRACTED,
            provenance=(removed.id,),
        )
        old = replace(
            _FACT,
            id=FactId("kept"),
            object=LiteralValue("书"),
            text="喜欢看书",
            source=Source.EXTRACTED,
            provenance=(removed.id,),
        )
        correction = replace(old, provenance=(removed.id, kept.id))
        current = replace(correction, labels=(Label("hobbies"),))
        profile = Profile(
            _SPACE.id, {"偏好": (ProfileEntry("喝茶", (withdrawn.id,)),)}, 25.0
        )
        reinforced = FactSalience().reinforce(25.0)

        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.register_session(removed.session_id)
            await session.register_session(kept.session_id)
            await session.append_messages((removed, kept))
            await session.save_facts((withdrawn, scheduled, old), changed_at=20.0)
            await session.save_facts(
                (correction,),
                changed_at=20.0,
            )
            await session.save_facts((current,), changed_at=25.0)
            await session.save_salience(
                {withdrawn.id: reinforced, current.id: reinforced}
            )
            await session.save_profile(profile)

        async with storage.session(_SPACE.id, write=True) as session:
            assert await session.get_profile() == profile
            original_token = await session.get_erasure_token()
            deleted_ids = await session.delete_session_data(removed.session_id)
            assert deleted_ids == frozenset({withdrawn.id, scheduled.id})
            token_after_delete = await session.get_erasure_token()
            assert token_after_delete != original_token
            assert await session.delete_session_data(removed.session_id) == frozenset()
            assert await session.get_erasure_token() == token_after_delete
            assert await session.get_profile() is None

        async with storage.session(_SPACE.id) as session:
            assert await session.get_profile() is None
            assert await session.get_messages((removed.id, kept.id)) == {kept.id: kept}
            assert await session.get_facts(
                (withdrawn.id, scheduled.id, current.id)
            ) == {current.id: replace(current, provenance=(kept.id,))}
            assert await session.get_salience((withdrawn.id, current.id)) == {
                current.id: reinforced
            }
            assert await session.list_fact_changes(withdrawn.id) == ()
            assert await session.list_fact_changes(current.id) == ()
            assert (
                await session.search_lexical(
                    "茶",
                    10,
                    filters=FactFilter(state="all"),
                    reference_time=30.0,
                )
                == ()
            )

        async with storage.session(_SPACE.id, write=True) as session:
            restored = replace(withdrawn, provenance=(kept.id,))
            await session.save_facts((restored,), changed_at=30.0)
            assert await session.get_salience((restored.id,)) == {
                restored.id: FactSalience()
            }
            await session.purge_space()
            assert await session.get_space() == _SPACE
            assert await session.get_messages((kept.id,)) == {}
            assert await session.get_fact(current.id) is None
            assert await session.list_fact_changes(current.id) == ()

    asyncio.run(exercise())


def test_purge_space_replaces_token_even_when_empty() -> None:
    """清空使先前保存的标记失效，普通事实写入保持标记稳定。"""

    async def exercise() -> None:
        storage: Storage = FakeStorage()
        await storage.create_space(_SPACE)
        async with storage.session(_SPACE.id) as session:
            original_token = await session.get_erasure_token()

        async with storage.session(_SPACE.id, write=True) as session:
            await session.purge_space()

        async with storage.session(_SPACE.id) as session:
            token_after_empty_purge = await session.get_erasure_token()
            assert token_after_empty_purge != original_token
            assert await session.get_space() == _SPACE

        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.save_facts((_FACT,), changed_at=10.0)
            await session.save_salience({_FACT.id: FactSalience().reinforce(10.0)})
            assert await session.get_erasure_token() == token_after_empty_purge
            await session.purge_space()

        async with storage.session(_SPACE.id) as session:
            assert await session.get_erasure_token() not in {
                original_token,
                token_after_empty_purge,
            }
            assert await session.get_fact(_FACT.id) is None

        async with storage.session(_SPACE.id, write=True) as session:
            await session.upsert_entity(_SUBJECT)
            await session.save_facts((_FACT,), changed_at=11.0)
        await reinforce_context_facts(
            storage,
            FakeClock(),
            _SPACE.id,
            (_FACT.id,),
            reference_time=10.0,
            expected_erasure_token=token_after_empty_purge,
        )
        async with storage.session(_SPACE.id) as session:
            assert await session.get_salience((_FACT.id,)) == {_FACT.id: FactSalience()}

    asyncio.run(exercise())


def test_timeline_query_enforces_mutually_exclusive_positioning() -> None:
    """时间线查询不允许同时提供多个定位参数，并校验 limit 和 before。"""
    cursor = TimelineCursor(100.0, FactId("1" * 32))
    assert TimelineQuery(after=cursor).after == cursor
    assert TimelineQuery(before_cursor=cursor).before_cursor == cursor
    assert TimelineQuery(before=100.0).before == 100.0
    invalid_queries: tuple[Callable[[], TimelineQuery], ...] = (
        lambda: TimelineQuery(after=cursor, before_cursor=cursor),
        lambda: TimelineQuery(since=100.0, before=100.0),
        lambda: TimelineQuery(since=101.0, before=100.0),
        lambda: TimelineQuery(since=nan),
        lambda: TimelineQuery(limit=0),
        lambda: TimelineQuery(limit=True),
        lambda: TimelineQuery(before=nan),
        lambda: TimelineQuery(before=inf),
    )
    for invalid in invalid_queries:
        with pytest.raises(ValueError):
            invalid()


def test_concurrent_spaces_anchor_each_message_in_their_own_timezone() -> None:
    """跨上海午夜的两条消息在 UTC 仍为同一天。"""

    async def exercise() -> None:
        storage = FakeStorage()
        barrier = asyncio.Barrier(2)

        class Capture(FakeLLM):
            async def _structured_response(
                self, *, system: str, prompt: str, schema: Mapping[str, object]
            ) -> Mapping[str, object]:
                self.context = json.loads(prompt)
                await barrier.wait()
                return {"facts": []}

        async def write(zone: str) -> list[str]:
            space = replace(_SPACE, id=SpaceId(zone.replace("/", "-")), timezone=zone)
            await storage.create_space(space)
            llm = Capture()
            memory = Memory(
                space_id=space.id,
                storage=storage,
                llm=llm,
                decision=FakeDecision(),
                clock=FakeClock(),
                ids=FakeIdGenerator(),
                embedder=FakeEmbedder(),
            )
            session = await memory.create_session()
            await memory.remember(
                [
                    MessageInput("user", "今天", sent_at=57599),
                    MessageInput("user", "明天", sent_at=57600),
                ],
                session_id=session,
            )
            assert llm.context["timezone"] == zone
            return [message["sent_at"] for message in llm.context["messages"]]

        async with asyncio.timeout(5):
            local, utc = await asyncio.gather(write("Asia/Shanghai"), write("UTC"))
        assert local == ["1970-01-01T23:59:59+08:00", "1970-01-02T00:00:00+08:00"]
        assert utc == ["1970-01-01T15:59:59+00:00", "1970-01-01T16:00:00+00:00"]

    asyncio.run(exercise())

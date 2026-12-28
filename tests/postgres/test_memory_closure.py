"""验证实际写入的事实可经公开召回入口读取和擦除。"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import pytest

from mnemotrace import (
    GraphRecallOptions,
    Memory,
    MessageInput,
    RecallEvidence,
    RecallQuery,
    RecallRelation,
)
from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.domain.entity import EntityType
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import FactId
from mnemotrace.domain.temporal import TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef
from mnemotrace.ports.queries import GraphQuery
from tests.ports.fakes import FakeDateParser

from ..ports.decision import FakeDecision
from ..ports.fakes import FakeClock, FakeEmbedder, FakeIdGenerator, FakeLLM
from .conftest import PgDatabase
from .sample import pool, run, space

pytestmark = pytest.mark.postgres

_OLD = "星河项目默认使用中文"
_NEW = "星河项目默认改用英文"
_BRIDGE = "Atlas-71 项目由林北负责维护"
_TARGET = "林北隶属潮汐运维组"
_SHARED = "潮汐运维组使用值班系统海鸥"
_GRAPH_QUERY = "Atlas-71"


@dataclass(frozen=True)
class _Assertion:
    subject: str
    predicate: str
    target_kind: str
    object_value: str


_ASSERTIONS = {
    _OLD: _Assertion("星河项目", "default_language", "Literal", "中文"),
    _NEW: _Assertion("星河项目", "default_language", "Literal", "英文"),
    _BRIDGE: _Assertion("Atlas-71", "maintained_by", "Entity", "林北"),
    _TARGET: _Assertion("林北", "belongs_to", "Organization", "潮汐运维组"),
    _SHARED: _Assertion("潮汐运维组", "uses", "Entity", "海鸥"),
}


class _Model(FakeLLM):
    sensitive_text: str | None = None

    async def _structured_response(
        self, *, system: str, prompt: str, schema: Mapping[str, object]
    ) -> Mapping[str, object]:
        payload = json.loads(prompt)
        (message,) = payload["messages"]
        text = message["content"]
        source = message["message_number"]
        item = _ASSERTIONS[text]
        return {
            "facts": [
                {
                    "subject": {"kind": "Entity", "value": item.subject},
                    "predicate": item.predicate,
                    "object": {
                        "kind": item.target_kind,
                        "value": item.object_value,
                    },
                    "text": text,
                    "kind": "STATE",
                    "schedule": None,
                    "valid_at": message["sent_at"],
                    "invalid_at": None,
                    "source_message_numbers": [source],
                    "profile_groups": [],
                    "labels": [],
                    "sensitive": text == self.sensitive_text,
                }
            ]
        }


def _verdict(left: str, right: str) -> str:
    if left == right:
        return "duplicate"
    return "conflict" if {left, right} == {_OLD, _NEW} else "coexists"


class _Embedder(FakeEmbedder):
    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return tuple(
            (1.0, 0.0) if text in {_GRAPH_QUERY, _BRIDGE} else (0.0, 1.0)
            for text in texts
        )


def _matching(
    evidence: Sequence[RecallEvidence], *facts: Fact
) -> dict[FactId, RecallEvidence]:
    ids = {fact.id for fact in facts}
    return {item.fact_id: item for item in evidence if item.fact_id in ids}


def test_cross_session_change_is_visible_at_the_effective_boundary(
    database: PgDatabase,
) -> None:
    """两次写入后，旧事实只在新事实生效前被召回。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            memory = Memory(
                date_parser=FakeDateParser(),
                decision=FakeDecision(_verdict),
                space_id=scope.id,
                storage=storage,
                llm=_Model(),
                embedder=_Embedder(),
                clock=FakeClock(),
                ids=FakeIdGenerator(),
            )
            first = await memory.remember(
                (MessageInput("user", _OLD, 10.0),),
                session_id=await memory.create_session(),
            )
            second = await memory.remember(
                (MessageInput("user", _NEW, 50.0),),
                session_id=await memory.create_session(),
            )
            (old,) = (
                change.after for change in first.fact_changes if change.before is None
            )
            (new,) = (
                change.after for change in second.fact_changes if change.before is None
            )
            assert new.valid_at == TemporalValue(50.0, TimePrecision.SECOND)
            for at in (49.0, 50.0, None):
                result = await memory.recall(
                    RecallQuery("星河项目 默认语言", top_k=5, reference_time=at)
                )
                found = _matching(result.evidence, old, new)
                assert set(found) == {old.id, new.id}
                for expected, until, provenance in (
                    (old, TemporalValue(50.0, TimePrecision.SECOND), first.message_ids),
                    (new, None, second.message_ids),
                ):
                    evidence = found[expected.id]
                    assert (
                        evidence.valid_at,
                        evidence.invalid_at,
                        evidence.source_message_ids,
                    ) == (expected.valid_at, until, provenance)

    run(exercise())


def test_written_graph_and_session_erasure_close_through_recall(
    database: PgDatabase,
) -> None:
    """真实写入的二跳边只在足够深度下出现，擦除后按来源去留。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            memory = Memory(
                date_parser=FakeDateParser(),
                decision=FakeDecision(_verdict),
                space_id=scope.id,
                storage=storage,
                llm=_Model(),
                embedder=_Embedder(),
                clock=FakeClock(),
                ids=FakeIdGenerator(),
            )
            erased, kept = await memory.create_session(), await memory.create_session()
            bridge_write = await memory.remember(
                (MessageInput("user", _BRIDGE, 10.0),), session_id=kept
            )
            target_write = await memory.remember(
                (MessageInput("user", _TARGET, 20.0),), session_id=erased
            )
            shared_write = await memory.remember(
                (MessageInput("user", _SHARED, 30.0),), session_id=erased
            )
            support = await memory.remember(
                (MessageInput("user", _SHARED, 30.0),), session_id=kept
            )
            bridge, target, shared = (
                write.fact_changes[0].after
                for write in (bridge_write, target_write, shared_write)
            )
            origin = (bridge.subject.entity_id,)
            one = GraphRecallOptions(origin_entity_ids=origin, max_hops=1)
            two = GraphRecallOptions(origin_entity_ids=origin, max_hops=2)
            for options in (None, one, two):
                result = await memory.recall(
                    RecallQuery(_GRAPH_QUERY, top_k=5, graph=options)
                )
                found = _matching(result.evidence, target)
                assert (target.id in found) is (options is two)
                if found:
                    evidence = found[target.id]
                    assert isinstance(target.object, EntityRef)
                    assert evidence.relation == RecallRelation(
                        target.subject.entity_id,
                        target.predicate,
                        target.object.entity_id,
                    )
                    assert evidence.source_message_ids == target_write.message_ids

            before = await memory.recall(
                RecallQuery(_TARGET, top_k=5, reference_time=40.0)
            )
            assert (
                _matching(before.evidence, target)[target.id].source_message_ids
                == target_write.message_ids
            )
            before = await memory.recall(RecallQuery(_SHARED, top_k=5))
            assert set(
                _matching(before.evidence, shared)[shared.id].source_message_ids
            ) == {*shared_write.message_ids, *support.message_ids}
            async with storage.session(scope.id, write=True) as writer:
                assert await writer.delete_session_data(erased) == {target.id}

            for at in (None, 40.0):
                result = await memory.recall(
                    RecallQuery(_TARGET, top_k=5, reference_time=at)
                )
                assert not _matching(result.evidence, target)
                result = await memory.recall(
                    RecallQuery(_GRAPH_QUERY, top_k=5, graph=two, reference_time=at)
                )
                assert not _matching(result.evidence, target)
                result = await memory.recall(
                    RecallQuery(_SHARED, top_k=5, reference_time=at)
                )
                assert (
                    _matching(result.evidence, shared)[shared.id].source_message_ids
                    == support.message_ids
                )

    run(exercise())


def test_shared_entity_keeps_type_after_sensitive_source_erasure(
    database: PgDatabase,
) -> None:
    """隐藏和擦除敏感关系时保留共享端点已细化的分类。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            scope = space()
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            model = _Model()
            model.sensitive_text = _TARGET
            memory = Memory(
                date_parser=FakeDateParser(),
                decision=FakeDecision(_verdict),
                space_id=scope.id,
                storage=storage,
                llm=model,
                embedder=_Embedder(),
                clock=FakeClock(),
                ids=FakeIdGenerator(),
            )
            kept, erased = await memory.create_session(), await memory.create_session()
            spec = GraphQuery(entity_types=(EntityType.ORGANIZATION,))

            async def visible() -> list[str]:
                async with storage.session(scope.id) as reader:
                    rows = await reader.query_graph(spec, reference_time=100.0)
                    return [row.text for row in rows]

            await memory.remember(
                (MessageInput("user", _SHARED, 10.0),), session_id=kept
            )
            assert await visible() == []
            await memory.remember(
                (MessageInput("user", _TARGET, 20.0),), session_id=erased
            )
            assert await visible() == [_SHARED]
            async with storage.session(scope.id, write=True) as writer:
                await writer.delete_session_data(erased)
            assert await visible() == [_SHARED]

    run(exercise())

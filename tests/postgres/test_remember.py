"""通过公开用例验证 PostgreSQL 中的记忆写入。"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from time import perf_counter
from types import TracebackType
from typing import cast

import pytest
from psycopg import AsyncConnection, errors
from psycopg.pq import TransactionStatus
from psycopg.rows import TupleRow
from psycopg.transaction import AsyncTransaction
from psycopg_pool import AsyncConnectionPool

from mnemotrace import (
    CommitOutcomeUnknown,
    Memory,
    MessageInput,
    RecallQuery,
    RememberInvalidated,
    RememberRetryRequired,
    SessionUnavailable,
)
from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.adapters.postgres import session as postgres_session
from mnemotrace.adapters.postgres.facts import FactWrite, write_fact_batch
from mnemotrace.adapters.postgres.session import PostgresSession
from mnemotrace.application import remember as remember_application
from mnemotrace.application.fact_decision import Question, Verdict
from mnemotrace.application.fact_matching import (
    BatchPairs,
    ComparisonCandidates,
    find_comparison_candidates,
)
from mnemotrace.application.fact_preparation import PreparedFact
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.ids import FactId, MessageId, SessionId, SpaceId
from mnemotrace.domain.profile import Profile, ProfileEntry
from mnemotrace.domain.salience import FactSalience
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import TemporalValue, TimePrecision, epoch
from mnemotrace.domain.values import LiteralValue, Predicate
from mnemotrace.ports.inference import InvalidStructuredOutput
from mnemotrace.ports.queries import FactFilter, FactQuery
from mnemotrace.ports.storage import (
    CutoffTrigger,
    SpaceReader,
    SpaceSession,
    Storage,
)
from tests.ports.fakes import FakeDateParser

from ..ports.decision import scores, text_pairs
from ..ports.fakes import FakeClock, FakeEmbedder, FakeIdGenerator, FakeLLM
from .conftest import PgDatabase
from .sample import fact, message, pool, run, space

pytestmark = pytest.mark.postgres

_PREDICATE = Predicate("project_language")
_CURRENT = "星河项目默认用英文"


async def _index_lexical_candidates(writer: SpaceSession, *ids: FactId) -> None:
    """让测试旧事实刚好达到词法余弦下限，避免通过独立向量路入选。"""
    await writer.upsert_vectors(
        tuple((key, (3.0, 4.0)) for key in ids),
        embedding_space=FakeEmbedder().embedding_space,
    )


class _Embedder(FakeEmbedder):
    def __init__(self, hook: Callable[[int], Awaitable[None]] | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.hook = hook

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        self.calls.append(tuple(texts))
        if self.hook is not None:
            await self.hook(len(self.calls))
        return await super().embed(texts)


class _Model(FakeLLM):
    def __init__(
        self,
        *,
        verdicts: Mapping[str, Verdict] | None = None,
        hook: Callable[[int], Awaitable[None]] | None = None,
        extraction_hook: Callable[[int], Awaitable[None]] | None = None,
        empty: bool = False,
        invalid: bool = False,
        sensitive: bool = False,
    ) -> None:
        self.verdicts = verdicts or {}
        self.hook = hook
        self.extraction_hook = extraction_hook
        self.empty = empty
        self.invalid = invalid
        self.sensitive = sensitive
        self.extraction_calls: list[dict[str, object]] = []
        self.comparison_calls: list[tuple[str, ...]] = []

    async def _structured_response(
        self, *, system: str, prompt: str, schema: Mapping[str, object]
    ) -> Mapping[str, object]:
        payload = json.loads(prompt)
        self.extraction_calls.append(payload)
        if self.extraction_hook is not None:
            await self.extraction_hook(len(self.extraction_calls))
        if self.empty:
            return {"facts": []}
        message = payload["messages"][0]
        source = message["message_number"]
        return {
            "facts": [
                {
                    "subject": {"kind": "Entity", "value": "星河项目"},
                    "predicate": _PREDICATE.value,
                    "object": {"kind": "Literal", "value": "英文"},
                    "text": _CURRENT,
                    "kind": "STATE",
                    "schedule": None,
                    "valid_at": message["sent_at"],
                    "invalid_at": None,
                    "source_message_numbers": [source],
                    "profile_groups": [],
                    "labels": [],
                    "sensitive": self.sensitive,
                }
            ]
        }

    def fits(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> bool:
        return True

    async def decide(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> Mapping[str, float]:
        old_texts = tuple(right for _, right in text_pairs(state, questions))
        self.comparison_calls.append(old_texts)
        if self.hook is not None:
            await self.hook(len(self.comparison_calls))
        if self.invalid:
            return {}
        return scores([self.verdicts.get(text, "coexists") for text in old_texts])


class _ComparisonGate:
    def __init__(self, count: int = 1) -> None:
        self.ready = [asyncio.Event() for _ in range(count)]
        self.resume = [asyncio.Event() for _ in range(count)]

    async def __call__(self, number: int) -> None:
        if number <= len(self.ready):
            self.ready[number - 1].set()
            await self.resume[number - 1].wait()


@asynccontextmanager
async def _workspace(
    database: PgDatabase,
    storage_type: type[PostgresStorage] = PostgresStorage,
    *,
    memory_decay: bool = False,
) -> AsyncIterator[tuple[Space, PostgresStorage]]:
    async with pool(database.runtime, max_size=1) as connections:
        scope = replace(space(), memory_decay=memory_decay)
        storage = storage_type(connections, owner_id=scope.owner_id)
        await storage.create_space(scope)
        yield scope, storage


def _memory(
    scope: Space, storage: Storage, model: _Model, embedder: FakeEmbedder
) -> Memory:
    return Memory(
        date_parser=FakeDateParser(),
        decision=model,
        space_id=scope.id,
        storage=storage,
        llm=model,
        embedder=embedder,
        clock=FakeClock(),
        ids=FakeIdGenerator(),
    )


@pytest.mark.parametrize("memory_decay", [False, True])
def test_remember_commits_messages_facts_indexes_and_audit(
    database: PgDatabase,
    memory_decay: bool,
) -> None:
    """公开用例提交原文、事实、证据、索引及审计，并保留已发布画像快照。"""

    async def exercise() -> None:
        async with _workspace(database, memory_decay=memory_decay) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text="星河项目默认用中文"),
                predicate=_PREDICATE,
                object=LiteralValue("中文"),
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            profile = Profile(
                scope.id, {"language": (ProfileEntry(old.text, (old.id,)),)}, 10.0
            )
            model, embedder = _Model(verdicts={old.text: "conflict"}), _Embedder()
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            history = tuple(
                message(
                    scope,
                    f"sent-{index}",
                    session=session_id,
                    content=f"历史消息 {index}",
                )
                for index in range(12)
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.append_messages(history)
                await writer.upsert_entity(project)
                await writer.save_facts((old,), changed_at=10.0)
                await _index_lexical_candidates(writer, old.id)
                await writer.save_profile(profile)

            result = await memory.remember(
                (
                    MessageInput("user", _CURRENT, 50.0),
                    MessageInput("assistant", "收到"),
                ),
                session_id=session_id,
            )

            assert result.message_ids == (
                MessageId("incoming-0"),
                MessageId("incoming-1"),
            )
            created, cutoff = result.fact_changes
            assert created.before is None and created.after.valid_at == TemporalValue(
                50.0, TimePrecision.SECOND
            )
            assert created.after.provenance == (result.message_ids[0],)
            assert (
                cutoff.before,
                cutoff.after.invalid_at,
                cutoff.after.expired_at,
            ) == (old, TemporalValue(50.0, TimePrecision.SECOND), 100.0)
            assert cutoff.cutoff_triggers == (
                CutoffTrigger(
                    created.after.id,
                    TemporalValue(50.0, TimePrecision.SECOND),
                    (result.message_ids[0],),
                ),
            )
            assert created.cursor < cutoff.cursor
            assert model.comparison_calls == [(old.text,)]
            assert embedder.calls == [(_CURRENT,)]
            (extraction,) = model.extraction_calls
            rows = cast(list[dict[str, object]], extraction["previous"])
            assert [row["message_number"] for row in rows] == list(range(1, 11))
            assert [row["content"] for row in rows] == [
                item.content for item in history[-10:]
            ]
            async with storage.session(scope.id) as reader:
                assert await reader.get_salience((old.id, created.after.id)) == (
                    {created.after.id: FactSalience()} if memory_decay else {}
                )
                assert await reader.get_fact(old.id) == cutoff.after
                assert await reader.get_fact(created.after.id) == created.after
                assert (await reader.list_fact_changes(old.id))[0] == cutoff
                assert (
                    tuple(row.id for row in await reader.last_messages(session_id, 2))
                    == result.message_ids
                )
                assert await reader.get_entities((project.id,)) == {project.id: project}
                assert await reader.get_profile() == profile
                filters = FactFilter()
                assert created.after.id in dict(
                    await reader.search_lexical(
                        _CURRENT, 10, filters=filters, reference_time=100.0
                    )
                )
                assert await reader.search_vectors(
                    (1.0, 0.0),
                    10,
                    filters=filters,
                    reference_time=100.0,
                    embedding_space=embedder.embedding_space,
                ) == ((created.after.id, 1.0),)

    run(exercise())


@pytest.mark.parametrize("verdict", ["coexists", "conflict"])
def test_remember_separates_audit_time_from_future_candidate_created_at(
    database: PgDatabase, verdict: Verdict
) -> None:
    """未来录入时刻不能推迟审计时间，首次截止仍不得早于事实录入。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text="星河项目默认用中文"),
                predicate=_PREDICATE,
                object=LiteralValue("中文"),
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
                created_at=900.0,
            )
            model = _Model(verdicts={old.text: verdict})
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                (original,) = await writer.save_facts((old,), changed_at=900.0)
                await _index_lexical_candidates(writer, old.id)

            result = await memory.remember(_CURRENT, session_id=session_id)
            assert model.comparison_calls == [(old.text,)]
            (created,) = (
                change for change in result.fact_changes if change.before is None
            )
            assert created.changed_at == created.after.created_at == 100.0
            changes = tuple(
                change for change in result.fact_changes if change.before is not None
            )
            async with storage.session(scope.id) as reader:
                assert await reader.list_fact_changes(created.after.id) == (created,)
                history = await reader.list_fact_changes(old.id)
                assert history == (*changes, original)
            if verdict == "conflict":
                (cutoff,) = changes
                assert cutoff.changed_at == 100.0
                assert cutoff.after.invalid_at == TemporalValue(
                    100.0, TimePrecision.SECOND
                )
                assert cutoff.after.expired_at == old.created_at
            else:
                assert changes == ()

    run(exercise())


@pytest.mark.parametrize("empty", [True, False], ids=["zero-facts", "undecided"])
def test_remember_can_commit_only_messages(database: PgDatabase, empty: bool) -> None:
    """合法空抽取或不确定裁决仍提交原文，画像依赖保持有效。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text="星河项目的语言待确认"),
                predicate=_PREDICATE,
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            model, embedder = (
                _Model(verdicts={old.text: "unknown"}, empty=empty),
                _Embedder(),
            )
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            profile = Profile(
                scope.id, {"data": (ProfileEntry(old.text, (old.id,)),)}, 10.0
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((old,), changed_at=10.0)
                await _index_lexical_candidates(writer, old.id)
                await writer.save_profile(profile)

            result = await memory.remember(_CURRENT, session_id=session_id)

            assert result.fact_changes == ()
            assert len(model.extraction_calls) == 1
            assert model.comparison_calls == ([] if empty else [(old.text,)])
            assert embedder.calls == ([] if empty else [(_CURRENT,)])
            async with storage.session(scope.id) as reader:
                assert [
                    row.id for row in await reader.last_messages(session_id, 10)
                ] == list(result.message_ids)
                assert await reader.get_profile() == profile
                assert await reader.query_facts(FactQuery(), reference_time=100.0) == (
                    old,
                )

    run(exercise())


@pytest.mark.parametrize(
    "sensitive", [False, True], ids=["support-only", "sensitivity"]
)
def test_remember_adds_erasable_evidence_to_manual_fact(
    database: PgDatabase, sensitive: bool
) -> None:
    """手工事实可补证，擦除会话后保留事实和独立于原文的审计。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text=_CURRENT),
                predicate=_PREDICATE,
                object=LiteralValue("英文"),
                valid_at=TemporalValue(100.0, TimePrecision.SECOND),
            )
            model = _Model(verdicts={old.text: "duplicate"}, sensitive=sensitive)
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()
            profile = Profile(
                scope.id, {"data": (ProfileEntry(old.text, (old.id,)),)}, 100.0
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                (created,) = await writer.save_facts((old,), changed_at=100.0)
                await _index_lexical_candidates(writer, old.id)
                await writer.save_profile(profile)

            result = await memory.remember(_CURRENT, session_id=session_id)

            (change,) = result.fact_changes
            assert change.before == old
            assert change.after == replace(
                old, provenance=result.message_ids, sensitive=sensitive
            )
            async with storage.session(scope.id, write=True) as writer:
                assert await writer.get_fact(old.id) == change.after
                assert (await writer.list_fact_changes(old.id))[0] == change
                assert await writer.get_profile() == (None if sensitive else profile)

                assert await writer.delete_session_data(session_id) == frozenset()
                assert not await writer.has_session(session_id)
                assert await writer.get_fact(old.id) == replace(
                    old, sensitive=sensitive
                )
                assert await writer.list_fact_changes(old.id) == (created,)
                assert await writer.get_profile() == (None if sensitive else profile)

    run(exercise())


@pytest.mark.parametrize("second_update", ["none", "added", "removed"])
def test_remember_rejudges_only_changed_pairs(
    database: PgDatabase, second_update: str
) -> None:
    """只补判变化的配对，重判期间再次变更时整次写入须重试。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            stable = replace(
                fact(project, "a-stable", text="星河项目初次比较的事实"),
                predicate=_PREDICATE,
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            added = replace(
                stable,
                id=FactId("b-added"),
                text="星河项目首次比较后加入的事实",
                valid_at=TemporalValue(20.0, TimePrecision.SECOND),
            )
            newer = replace(
                stable,
                id=FactId("c-added"),
                text="星河项目重判期间加入的事实",
                valid_at=TemporalValue(30.0, TimePrecision.SECOND),
            )
            gate = _ComparisonGate(1 if second_update == "none" else 2)
            model, embedder = (
                _Model(verdicts={added.text: "conflict"}, hook=gate),
                _Embedder(),
            )
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((stable,), changed_at=10.0)
                await _index_lexical_candidates(writer, stable.id)

            async def compete() -> None:
                await gate.ready[0].wait()
                async with storage.session(scope.id, write=True) as writer:
                    await writer.save_facts((added,), changed_at=20.0)
                    await _index_lexical_candidates(writer, added.id)
                gate.resume[0].set()
                if second_update != "none":
                    await gate.ready[1].wait()
                    async with storage.session(scope.id, write=True) as writer:
                        if second_update == "added":
                            await writer.save_facts((newer,), changed_at=30.0)
                            await _index_lexical_candidates(writer, newer.id)
                        else:
                            await writer.delete_facts((added.id,))
                    gate.resume[1].set()

            should_retry = second_update != "none"
            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(compete())
                if should_retry:
                    with pytest.raises(RememberRetryRequired):
                        await memory.remember(_CURRENT, session_id=session_id)
                else:
                    result = await memory.remember(_CURRENT, session_id=session_id)
                    assert result.message_ids == (MessageId("incoming-0"),)
                    assert len(result.fact_changes) == 2
                    assert result.fact_changes[0].after.id == FactId("new-0")
                    assert result.fact_changes[1].after.id == added.id
                    assert result.fact_changes[1].after.invalid_at == TemporalValue(
                        100.0, TimePrecision.SECOND
                    )
            assert len(model.extraction_calls) == 1
            assert embedder.calls == [(_CURRENT,)]
            assert model.comparison_calls == [(stable.text,), (added.text,)]
            async with storage.session(scope.id) as reader:
                committed = await reader.last_messages(session_id, 10)
                assert [row.id for row in committed] == (
                    [] if should_retry else [MessageId("incoming-0")]
                )
                assert (await reader.get_fact(FactId("new-0")) is None) == should_retry
                if second_update == "added":
                    assert await reader.get_fact(added.id) == added
                elif second_update == "removed":
                    assert await reader.get_fact(added.id) is None
            if should_retry:
                before = await memory.recall(RecallQuery(_CURRENT))
                assert all(item.text != _CURRENT for item in before.evidence)
                retried = await memory.remember(_CURRENT, session_id=session_id)
                assert len(model.extraction_calls) == 2
                (written,) = (
                    change.after
                    for change in retried.fact_changes
                    if change.before is None
                )
                after = await memory.recall(RecallQuery(_CURRENT))
                assert any(
                    item.fact_id == written.id
                    and item.source_message_ids == retried.message_ids
                    for item in after.evidence
                )

    run(exercise())


@pytest.mark.parametrize("vector_only", [False, True])
def test_remember_rejudges_newly_ranked_fact_and_drops_evicted_conflict(
    database: PgDatabase,
    vector_only: bool,
) -> None:
    """候选换榜后仅补判入榜的事实，出榜项原有的矛盾判定不再提交。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            original = tuple(
                replace(
                    fact(project, f"old-{index}", text=f"星河 候选说明 {index}"),
                    predicate=_PREDICATE,
                    valid_at=TemporalValue(10.0, TimePrecision.SECOND),
                )
                for index in range(6)
            )
            evicted = original[-1]
            added = replace(
                original[0],
                id=FactId("late"),
                text=_CURRENT if not vector_only else "vector-only-fixture",
            )
            gate = _ComparisonGate()
            model = _Model(verdicts={evicted.text: "conflict"}, hook=gate)
            embedder = _Embedder()
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                if vector_only:
                    added = replace(added, created_at=1.0)
                await writer.save_facts(
                    (*original, added) if vector_only else original, changed_at=10.0
                )
                await _index_lexical_candidates(writer, *(item.id for item in original))

            async def compete() -> None:
                await gate.ready[0].wait()
                async with storage.session(scope.id, write=True) as writer:
                    if vector_only:
                        vector = (await embedder.embed((_CURRENT,)))[0]
                        await writer.upsert_vectors(
                            ((added.id, vector),),
                            embedding_space=embedder.embedding_space,
                        )
                    else:
                        await writer.save_facts((added,), changed_at=20.0)
                        await _index_lexical_candidates(writer, added.id)
                gate.resume[0].set()

            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(compete())
                result = await memory.remember(_CURRENT, session_id=session_id)

            assert model.comparison_calls == [
                tuple(item.text for item in original),
                (added.text,),
            ]
            (change,) = result.fact_changes
            assert change.after.id == FactId("new-0")
            async with storage.session(scope.id) as reader:
                assert await reader.get_fact(evicted.id) == evicted

    run(exercise())


@pytest.mark.parametrize("update", ["metadata", "shorten", "disjoint"])
def test_remember_revalidates_time_and_reads_latest_sources(
    database: PgDatabase, update: str
) -> None:
    """有效区间变更按最新范围裁决，证据变化沿用比较结果。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text=_CURRENT),
                predicate=_PREDICATE,
                object=LiteralValue("英文"),
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            verdict: Verdict = "duplicate" if update == "metadata" else "unknown"
            gate = _ComparisonGate()
            model = _Model(verdicts={old.text: verdict}, hook=gate)
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()
            evidence = message(scope, "evidence", session=SessionId("competing"))
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((old,), changed_at=10.0)
                await _index_lexical_candidates(writer, old.id)

            async def compete() -> None:
                await gate.ready[0].wait()
                async with storage.session(scope.id, write=True) as writer:
                    if update == "metadata":
                        await writer.register_session(evidence.session_id)
                        await writer.append_messages((evidence,))
                        await writer.save_facts(
                            (replace(old, sensitive=True, provenance=(evidence.id,)),),
                            changed_at=105.0,
                        )
                    else:
                        cutoff = 20.0 if update == "shorten" else 100.0
                        await writer.save_facts(
                            (
                                replace(
                                    old,
                                    invalid_at=TemporalValue(
                                        cutoff, TimePrecision.SECOND
                                    ),
                                    expired_at=105.0,
                                ),
                            ),
                            changed_at=105.0,
                        )
                gate.resume[0].set()

            sent_at = 100.0 if update == "disjoint" else 10.0
            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(compete())
                result = await memory.remember(
                    (MessageInput("user", _CURRENT, sent_at),), session_id=session_id
                )
            assert model.comparison_calls == (
                [(old.text,), (old.text,)] if update == "shorten" else [(old.text,)]
            )
            if update == "metadata":
                (change,) = result.fact_changes
                assert change.after.sensitive and change.after.id == old.id
                async with storage.session(scope.id, write=True) as writer:
                    assert await writer.get_fact(old.id) == replace(
                        old,
                        sensitive=True,
                        provenance=(evidence.id, result.message_ids[0]),
                    )
            elif update == "shorten":
                assert result.fact_changes == ()
            else:
                (change,) = result.fact_changes
                assert change.before is None and change.after.valid_at == TemporalValue(
                    sent_at, TimePrecision.SECOND
                )

    run(exercise())


@pytest.mark.parametrize(
    ("budget", "error"),
    [(8, InvalidStructuredOutput), (8, TimeoutError), (8, None), (100, None)],
    ids=["missing", "timeout", "split", "merged"],
)
def test_remember_publishes_only_after_all_comparisons_succeed(
    database: PgDatabase, budget: int, error: type[Exception] | None
) -> None:
    """合并与拆分得到相同事实，任一批失败时不提交原文或事实。"""

    class Model(_Model):
        def fits(
            self, *, state: Mapping[str, object], questions: Mapping[str, str]
        ) -> bool:
            return len(questions) <= budget * len(Question)

        async def decide(
            self, *, state: Mapping[str, object], questions: Mapping[str, str]
        ) -> Mapping[str, float]:
            response = await super().decide(state=state, questions=questions)
            if error is not None and len(self.comparison_calls) == 2:
                if error is TimeoutError:
                    raise TimeoutError
                return {}
            return response

        async def _structured_response(
            self, *, system: str, prompt: str, schema: Mapping[str, object]
        ) -> Mapping[str, object]:
            response = await super()._structured_response(
                system=system, prompt=prompt, schema=schema
            )
            if "facts" in response:
                (template,) = cast(list[dict[str, object]], response["facts"])
                return {
                    "facts": [
                        {**template, "text": f"星河项目设置 {index}"}
                        for index in range(10)
                    ]
                }
            return response

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            model = Model()
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()
            if error is None:
                await memory.remember(_CURRENT, session_id=session_id)
                assert (len(model.comparison_calls) == 1) == (budget == 100)
                async with storage.session(scope.id) as reader:
                    saved = await reader.query_facts(
                        FactQuery(FactFilter(state="all")), reference_time=100.0
                    )
                    assert sorted(row.text for row in saved) == [
                        f"星河项目设置 {index}" for index in range(10)
                    ]
                return
            with pytest.raises(error):
                await memory.remember(_CURRENT, session_id=session_id)
            assert model.comparison_calls[:2] == [
                tuple(f"星河项目设置 {index}" for index in range(1, 9)),
                ("星河项目设置 9",),
            ]
            async with storage.session(scope.id) as reader:
                assert not await reader.last_messages(session_id, 10)
                assert not await reader.query_facts(
                    FactQuery(FactFilter(state="all")), reference_time=100.0
                )

    run(exercise())


def test_remember_writes_disjoint_facts_without_comparison(
    database: PgDatabase,
) -> None:
    """相邻区间的两条新事实分别入库，无需比较或截止。"""

    class Model(_Model):
        async def _structured_response(
            self, *, system: str, prompt: str, schema: Mapping[str, object]
        ) -> Mapping[str, object]:
            response = await super()._structured_response(
                system=system, prompt=prompt, schema=schema
            )
            if "facts" not in response:
                return response
            (template,) = cast(list[dict[str, object]], response["facts"])
            return {
                "facts": [
                    {
                        **template,
                        "object": {"kind": "Literal", "value": language},
                        "text": f"星河项目在第 {start} 至 {end} 秒使用{language}",
                        "kind": "STATE",
                        "schedule": None,
                        "valid_at": f"1970-01-01T00:00:{start:02d}Z",
                        "invalid_at": f"1970-01-01T00:00:{end:02d}Z",
                    }
                    for language, start, end in (("中文", 10, 20), ("英文", 20, 30))
                ]
            }

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            model = Model()
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()
            result = await memory.remember(
                "分段回顾星河项目的用语", session_id=session_id
            )
            assert result.message_ids == (MessageId("incoming-0"),)
            assert model.comparison_calls == []
            assert all(not change.cutoff_triggers for change in result.fact_changes)
            async with storage.session(scope.id) as reader:
                saved = await reader.query_facts(
                    FactQuery(FactFilter(state="all")), reference_time=100.0
                )
            assert [
                (row.object, epoch(row.valid_at), epoch(row.invalid_at))
                for row in saved
            ] == [
                (LiteralValue("中文"), 10.0, 20.0),
                (LiteralValue("英文"), 20.0, 30.0),
            ]

    run(exercise())


@pytest.mark.parametrize("phase", ["extract", "embed", "compare"])
@pytest.mark.parametrize(
    "erase_current", [True, False], ids=["session", "other-session"]
)
def test_remember_rejects_inflight_erasure(
    database: PgDatabase, erase_current: bool, phase: str
) -> None:
    """原会话撤销和同空间擦除均阻止后续推理与提交。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text="星河项目默认用中文"),
                predicate=_PREDICATE,
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            gate = _ComparisonGate()
            model = _Model(
                hook=gate if phase == "compare" else None,
                extraction_hook=gate if phase == "extract" else None,
            )
            embedder = _Embedder(gate if phase == "embed" else None)
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            erased_id = session_id if erase_current else await memory.create_session()
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((old,), changed_at=10.0)
                await _index_lexical_candidates(writer, old.id)
                await writer.append_messages(
                    (message(scope, "erased", session=erased_id),)
                )

            async def erase() -> None:
                await gate.ready[0].wait()
                async with storage.session(scope.id, write=True) as writer:
                    await writer.delete_session_data(erased_id)
                gate.resume[0].set()

            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(erase())
                with pytest.raises(
                    SessionUnavailable if erase_current else RememberInvalidated
                ):
                    await memory.remember(_CURRENT, session_id=session_id)
            assert embedder.calls == ([] if phase == "extract" else [(_CURRENT,)])
            assert model.comparison_calls == (
                [(old.text,)] if phase == "compare" else []
            )
            async with storage.session(scope.id) as reader:
                assert await reader.get_messages((MessageId("incoming-0"),)) == {}
                assert await reader.query_facts(FactQuery(), reference_time=100.0) == (
                    old,
                )
                assert await reader.search_vectors(
                    (1.0, 0.0),
                    10,
                    filters=FactFilter(),
                    reference_time=100.0,
                    embedding_space=embedder.embedding_space,
                ) == ((old.id, 0.6),)
            recalled = await memory.recall(RecallQuery(_CURRENT))
            assert all(item.text != _CURRENT for item in recalled.evidence)

    run(exercise())


def test_remember_rejects_unavailable_space_or_session_before_inference(
    database: PgDatabase,
) -> None:
    """未授权空间和其他空间的会话不能进入推理。"""

    async def exercise() -> None:
        async with _workspace(database) as (scope, storage):
            model, embedder = _Model(), _Embedder()
            async with pool(database.runtime, max_size=1) as connections:
                outsider = PostgresStorage(connections, owner_id="outsider")
                unauthorized = _memory(scope, outsider, model, embedder)
                with pytest.raises(LookupError, match="空间不可访问"):
                    await unauthorized.remember(
                        _CURRENT, session_id=SessionId("unavailable")
                    )
            sibling = space()
            await storage.create_space(sibling)
            sibling_memory = _memory(sibling, storage, model, embedder)
            foreign_session = await sibling_memory.create_session()
            memory = _memory(scope, storage, model, embedder)
            with pytest.raises(SessionUnavailable):
                await memory.remember(_CURRENT, session_id=foreign_session)
            assert model.extraction_calls == []
            assert embedder.calls == []

    run(exercise())


@pytest.mark.parametrize("fault", ["comparison", "audit", "vector"])
def test_remember_rolls_back_failed_writes(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """推理错误和事务中途故障均不留下这批原文或派生数据。"""

    async def exercise() -> None:
        async with _workspace(database, memory_decay=True) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text="星河项目默认用中文"),
                predicate=_PREDICATE,
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            model, embedder = (
                _Model(verdicts={old.text: "conflict"}, invalid=fault == "comparison"),
                _Embedder(),
            )
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            profile = Profile(
                scope.id, {"data": (ProfileEntry(old.text, (old.id,)),)}, 10.0
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((old,), changed_at=10.0)
                await _index_lexical_candidates(writer, old.id)
                await writer.save_profile(profile)

            async def audit_fault(
                conn: AsyncConnection[TupleRow],
                changes: Sequence[FactWrite],
                changed_at: float,
            ) -> None:
                assert await write_fact_batch(conn, changes, changed_at)
                raise RuntimeError("合成审计故障")

            save_vectors = PostgresSession.upsert_vectors

            async def vector_fault(
                writer: PostgresSession,
                items: Sequence[tuple[FactId, Sequence[float]]],
                *,
                embedding_space: str,
            ) -> None:
                await save_vectors(writer, items, embedding_space=embedding_space)
                raise RuntimeError("合成向量故障")

            if fault == "audit":
                monkeypatch.setattr(postgres_session, "write_fact_batch", audit_fault)
            if fault == "vector":
                monkeypatch.setattr(PostgresSession, "upsert_vectors", vector_fault)
            if fault == "comparison":
                with pytest.raises(InvalidStructuredOutput):
                    await memory.remember(_CURRENT, session_id=session_id)
            else:
                with pytest.raises(RuntimeError, match="合成.*故障"):
                    await memory.remember(_CURRENT, session_id=session_id)

            async with storage.session(scope.id) as reader:
                assert await reader.get_salience((old.id, FactId("new-0"))) == {}
                assert await reader.last_messages(session_id, 10) == ()
                assert await reader.query_facts(FactQuery(), reference_time=100.0) == (
                    old,
                )
                assert await reader.search_vectors(
                    (1.0, 0.0),
                    10,
                    filters=FactFilter(),
                    reference_time=100.0,
                    embedding_space=embedder.embedding_space,
                ) == ((old.id, 0.6),)
                assert len(await reader.list_fact_changes(old.id)) == 1
                assert await reader.get_profile() == profile

    run(exercise())


@pytest.mark.parametrize(
    "fault",
    [
        "before",
        "timeout-before",
        "rejected",
        "unknown",
        "unknown-rollback",
        "timeout-commit",
    ],
)
def test_remember_propagates_commit_failure_without_resending(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """只有进入提交阶段后丢失确认时才返回结果未知。"""
    fail = False
    drop_ack = False
    attempts = 0
    deadline: asyncio.Timeout
    original_exit = AsyncTransaction.__aexit__

    async def timeout_request() -> None:
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Future[None]()

    async def exit_transaction(
        transaction: AsyncTransaction,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        nonlocal drop_ack
        if drop_ack and fault == "unknown-rollback":
            drop_ack = False
            failure = errors.OperationalError("合成提交阶段丢失连接，事务已回滚")
            await original_exit(transaction, type(failure), failure, None)
            raise failure
        result = await original_exit(transaction, exc_type, exc_val, exc_tb)
        if drop_ack and transaction.status is transaction.Status.COMMITTED:
            drop_ack = False
            if fault == "timeout-commit":
                await timeout_request()
            raise errors.OperationalError("合成提交确认丢失")
        return result

    monkeypatch.setattr(AsyncTransaction, "__aexit__", exit_transaction)

    class CommitFaultStorage(PostgresStorage):
        @asynccontextmanager
        async def _session(
            self, space_id: SpaceId, write: bool
        ) -> AsyncIterator[SpaceReader]:
            nonlocal attempts, drop_ack
            async with super()._session(space_id, write) as reader:
                yield reader
                if write and fail:
                    attempts += 1
                    if fault == "before":
                        raise errors.ConnectionFailure("合成提交前连接断开")
                    if fault == "timeout-before":
                        await timeout_request()
                    if fault == "rejected":
                        conn = cast(PostgresSession, reader)._conn
                        await conn.execute("""
                            CREATE TEMP TABLE remember_commit_check (
                                id integer UNIQUE DEFERRABLE INITIALLY DEFERRED
                            ) ON COMMIT DROP
                            """)
                        await conn.execute(
                            "INSERT INTO remember_commit_check VALUES (1), (1)"
                        )
                    else:
                        drop_ack = True

    async def exercise() -> None:
        nonlocal deadline, fail
        async with _workspace(database, CommitFaultStorage, memory_decay=True) as (
            scope,
            storage,
        ):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text="星河项目默认用中文"),
                predicate=_PREDICATE,
                valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            )
            model = _Model(verdicts={old.text: "conflict", _CURRENT: "duplicate"})
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()
            profile = Profile(
                scope.id, {"data": (ProfileEntry(old.text, (old.id,)),)}, 10.0
            )
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((old,), changed_at=10.0)
                await _index_lexical_candidates(writer, old.id)
                await writer.save_profile(profile)

            fail = True
            error = {
                "before": errors.ConnectionFailure,
                "timeout-before": TimeoutError,
                "rejected": errors.UniqueViolation,
                "unknown": CommitOutcomeUnknown,
                "unknown-rollback": CommitOutcomeUnknown,
                "timeout-commit": CommitOutcomeUnknown,
            }[fault]
            with pytest.raises(error) as failure:
                async with asyncio.timeout(None) as deadline:
                    await memory.remember(_CURRENT, session_id=session_id)
            committed = fault in {"unknown", "timeout-commit"}
            if fault in {"unknown", "unknown-rollback"}:
                assert isinstance(failure.value.__cause__, errors.OperationalError)
            if fault == "timeout-commit":
                assert isinstance(failure.value.__cause__, asyncio.CancelledError)
            assert attempts == 1 and len(model.extraction_calls) == 1
            async with storage.session(scope.id) as reader:
                assert bool(await reader.last_messages(session_id, 10)) is committed
                assert await reader.get_profile() == profile
                assert (await reader.get_fact(FactId("new-0")) is not None) is committed
                assert await reader.get_salience((old.id, FactId("new-0"))) == (
                    {FactId("new-0"): FactSalience()} if committed else {}
                )
                assert len(await reader.list_fact_changes(old.id)) == (
                    2 if committed else 1
                )
            if fault in {"unknown", "unknown-rollback"}:
                first_source = MessageId("incoming-0")
                before = await memory.recall(RecallQuery(_CURRENT))
                assert [
                    item.source_message_ids
                    for item in before.evidence
                    if item.text == _CURRENT
                ] == ([(first_source,)] if committed else [])
                fail = False
                prior = FactSalience(1.1, 100.0)
                if committed:
                    async with storage.session(scope.id, write=True) as writer:
                        await writer.save_salience({FactId("new-0"): prior})
                resent = await memory.remember(_CURRENT, session_id=session_id)
                assert resent.message_ids == (MessageId("incoming-1"),)
                assert len(model.extraction_calls) == 2
                expected_sources = (
                    {first_source, *resent.message_ids}
                    if committed
                    else set(resent.message_ids)
                )
                async with storage.session(scope.id) as reader:
                    assert {
                        row.id for row in await reader.last_messages(session_id, 10)
                    } == expected_sources
                after = await memory.recall(RecallQuery(_CURRENT))
                (evidence,) = (item for item in after.evidence if item.text == _CURRENT)
                assert set(evidence.source_message_ids) == expected_sources
                async with storage.session(scope.id) as reader:
                    assert await reader.get_salience((evidence.fact_id,)) == {
                        evidence.fact_id: prior if committed else FactSalience()
                    }

    run(exercise())


def test_remember_returns_committed_result_when_pool_return_times_out(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已确认提交后遇到调用方超时，完成连接归还并返回实际变更。"""
    armed = False
    returning = False
    returned = False
    deadline: asyncio.Timeout
    original_putconn = AsyncConnectionPool.putconn

    async def putconn(
        connections: AsyncConnectionPool[AsyncConnection[TupleRow]],
        conn: AsyncConnection[TupleRow],
    ) -> None:
        nonlocal returning, returned
        if not returning:
            await original_putconn(connections, conn)
            return
        returning = False
        assert conn.info.transaction_status == TransactionStatus.IDLE
        loop = asyncio.get_running_loop()
        resume = asyncio.Event()
        deadline.reschedule(loop.time())
        loop.call_soon(resume.set)
        await resume.wait()
        await original_putconn(connections, conn)
        returned = True

    monkeypatch.setattr(AsyncConnectionPool, "putconn", putconn)

    class ReturnFaultStorage(PostgresStorage):
        @asynccontextmanager
        async def _session(
            self, space_id: SpaceId, write: bool
        ) -> AsyncIterator[SpaceReader]:
            nonlocal returning
            async with super()._session(space_id, write) as reader:
                yield reader
                returning = write and armed

    async def exercise() -> None:
        nonlocal armed, deadline
        async with _workspace(database, ReturnFaultStorage) as (scope, storage):
            model = _Model()
            memory = _memory(scope, storage, model, _Embedder())
            session_id = await memory.create_session()

            armed = True
            async with asyncio.timeout(None) as deadline:
                result = await memory.remember(_CURRENT, session_id=session_id)
            assert deadline.expired() and returned
            assert len(model.extraction_calls) == 1
            (change,) = result.fact_changes

            async with storage.session(scope.id) as reader:
                messages = await reader.last_messages(session_id, 10)
                assert tuple(message.id for message in messages) == result.message_ids
                assert await reader.get_fact(change.after.id) == change.after
                assert await reader.list_fact_changes(change.after.id) == (change,)

    run(exercise())


def test_remember_records_write_lock_duration_for_long_timeline(
    database: PgDatabase,
    record_property: Callable[[str, object], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重叠历史触发锁外混合排序，持锁发布复用同版本候选。"""
    durations: list[tuple[float, float]] = []
    lookup_durations: list[float] = []
    reused_pairs: list[BatchPairs | None] = []
    vector = (1.0,) + (0.0,) * 1023

    class Embedder(FakeEmbedder):
        @property
        def dim(self) -> int:
            return len(vector)

        async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
            return (vector,) * len(texts)

    async def measure_lookup(
        reader: SpaceReader,
        prepared: Sequence[PreparedFact],
        *,
        embedding_space: str,
        batch_pairs: BatchPairs | None = None,
    ) -> ComparisonCandidates:
        assert not isinstance(reader, PostgresSession), "在持有空间写锁时执行了候选检索"
        start = perf_counter()
        result = await find_comparison_candidates(
            reader,
            prepared,
            embedding_space=embedding_space,
            batch_pairs=batch_pairs,
        )
        lookup_durations.append((perf_counter() - start) * 1000)
        reused_pairs.append(batch_pairs)
        return result

    monkeypatch.setattr(
        remember_application, "find_comparison_candidates", measure_lookup
    )

    class TimedStorage(PostgresStorage):
        @asynccontextmanager
        async def _session(
            self, space_id: SpaceId, write: bool
        ) -> AsyncIterator[SpaceReader]:
            start = perf_counter()
            async with super()._session(space_id, write) as reader:
                acquired = perf_counter()
                yield reader
            if write:
                durations.append(
                    ((acquired - start) * 1000, (perf_counter() - acquired) * 1000)
                )

    async def exercise() -> None:
        async with _workspace(database, TimedStorage) as (scope, storage):
            project = Entity(scope.id, "星河项目")
            old = replace(
                fact(project, "old", text=_CURRENT),
                predicate=_PREDICATE,
                valid_at=TemporalValue(1.0, TimePrecision.SECOND),
            )
            history = tuple(
                replace(
                    old,
                    id=FactId(f"history-{index:03}"),
                    text=f"历史安排 {index}",
                    invalid_at=TemporalValue(120.0, TimePrecision.SECOND),
                    expired_at=20.0,
                )
                for index in range(250)
            )
            related = tuple(
                replace(
                    fact(project, f"vector-{index:03}", text=f"发布附录 {index}"),
                    predicate=Predicate("appendix"),
                )
                for index in range(100)
            )
            gate = _ComparisonGate()
            model, embedder = _Model(hook=gate), Embedder()
            memory = _memory(scope, storage, model, embedder)
            session_id = await memory.create_session()
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(project)
                await writer.save_facts((*history, old, *related), changed_at=30.0)
                await writer.upsert_vectors(
                    tuple((item.id, vector) for item in (*history, old, *related)),
                    embedding_space=embedder.embedding_space,
                )
            durations.clear()

            async def competing_writer() -> None:
                await gate.ready[0].wait()
                async with pool(database.runtime, max_size=2) as connections:
                    other = PostgresStorage(connections, owner_id=scope.owner_id)
                    async with other.session(scope.id, write=True):
                        gate.resume[0].set()
                        async with connections.connection() as observer:
                            await observer.set_autocommit(True)
                            while True:
                                rows = await observer.execute(
                                    """
                                    SELECT 1 FROM pg_stat_activity
                                    WHERE pid <> pg_backend_pid()
                                      AND wait_event_type = 'Lock'
                                      AND query LIKE %s
                                    """,
                                    ("%mnemotrace.spaces%FOR UPDATE%",),
                                )
                                if await rows.fetchone() is not None:
                                    break
                                await asyncio.sleep(0.01)

            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(competing_writer())
                write = tasks.create_task(
                    memory.remember(_CURRENT, session_id=session_id)
                )
            result = write.result()

            assert len(result.fact_changes) == 1
            assert model.comparison_calls == [
                tuple(item.text for item in (*history[:5], old))
            ]
            (initial_pairs,) = reused_pairs
            assert initial_pairs is not None
            ((acquire, held),) = durations
            (lookup,) = lookup_durations
            record_property("candidate_lookup_ms", round(lookup, 3))
            record_property("write_lock_candidate_recheck_ms", 0)
            record_property("write_lock_acquire_ms", round(acquire, 3))
            record_property("write_lock_held_ms", round(held, 3))

    run(exercise())

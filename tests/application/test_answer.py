"""验证应用层流式问答的证据短路、正常生成和降级行为。"""

from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import replace
from datetime import datetime
from typing import Literal, overload
from zoneinfo import ZoneInfo

import pytest

from mnemotrace.application.answer import (
    Answer,
    AnswerDeltaEvent,
    AnswerDoneEvent,
    AnswerStreamEvent,
)
from mnemotrace.application.recall import RecallQuery, SourceOptions
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.enums import Role, Source
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import FactId, MessageId, SessionId, SpaceId
from mnemotrace.domain.message import Message
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, LiteralValue, Predicate
from mnemotrace.ports.inference import (
    Completion,
    CompletionRefused,
    CompletionTruncated,
    InferenceError,
)
from tests.ports.fakes import (
    FakeClock,
    FakeDateParser,
    FakeEmbedder,
    FakeSpaceSession,
    FakeStorage,
)


class _StreamLLM:
    def __init__(
        self,
        chunks: list[str] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._chunks = chunks or []
        self._error = error
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    def structured_prompt_fits(
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
    ) -> bool:
        return True

    async def complete(self, *, system: str, prompt: str) -> Completion:
        return Completion("".join(self._chunks))

    async def stream_complete(
        self, *, system: str, prompt: str
    ) -> AsyncGenerator[str, None]:
        self.calls.append((system, prompt))
        try:
            for chunk in self._chunks:
                yield chunk
            if self._error is not None:
                raise self._error
        finally:
            self.closed = True

    @overload
    async def complete_json(
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: None = None,
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> Mapping[str, object]: ...

    @overload
    async def complete_json[T](
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: Callable[[Mapping[str, object]], T],
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> T: ...

    async def complete_json[T](
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: Callable[[Mapping[str, object]], T] | None = None,
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> Mapping[str, object] | T:
        raise NotImplementedError


_DEFAULT_START = TemporalValue(1_690_000_000.0, TimePrecision.SECOND)


async def _prepare_space(
    with_fact: bool = True,
    *,
    sources: tuple[MessageId, ...] = (),
    source_contents: Mapping[int, str] | None = None,
    timezone: str = "UTC",
    valid_at: TemporalValue = _DEFAULT_START,
) -> tuple[FakeStorage, SpaceId, FakeClock]:
    storage = FakeStorage()
    space_id = SpaceId("a" * 32)
    clock = FakeClock(1_700_000_000.0)
    await storage.create_space(
        Space(space_id, "owner", "测试空间", clock.now(), timezone=timezone)
    )
    if with_fact:
        subject = Entity(space_id, "用户")
        fact = Fact(
            kind=FactKind.STATE,
            id=FactId("1" * 32),
            space_id=space_id,
            subject=EntityRef(subject.id),
            predicate=Predicate("工作地点"),
            object=LiteralValue("上海"),
            text="用户目前在上海工作",
            valid_at=valid_at,
            invalid_at=None,
            created_at=clock.now(),
            expired_at=None,
            source=Source.EXTRACTED if sources else Source.MANUAL,
            provenance=sources,
            labels=(),
            sensitive=False,
        )
        embedder = FakeEmbedder()
        [vector] = await embedder.embed((fact.text,))
        async with storage.session(space_id, write=True) as writer:
            if sources:
                sid = SessionId("c" * 32)
                await writer.register_session(sid)
                contents = source_contents or {}
                await writer.append_messages(
                    tuple(
                        Message(
                            mid,
                            space_id,
                            sid,
                            Role.ASSISTANT,
                            contents.get(i, "短"),
                            None,
                            clock.now(),
                        )
                        for i, mid in enumerate(sources)
                    )
                )
            await writer.upsert_entity(subject)
            await writer.save_facts((fact,), changed_at=clock.now())
            await writer.upsert_vectors(
                ((fact.id, vector),), embedding_space=embedder.embedding_space
            )
    return storage, space_id, clock


@pytest.mark.anyio
async def test_stream_answer_emits_deltas_and_answered_status() -> None:
    storage, space_id, clock = await _prepare_space(with_fact=True)
    llm = _StreamLLM(["你目前", "在上海工作。"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("我现在在哪里工作？")
    recall, _ = await service.recall_for_answer(query)
    assert len(recall.evidence) == 1

    events: list[AnswerStreamEvent] = [
        event async for event in service.stream_answer(query, recall)
    ]
    assert events == [
        AnswerDeltaEvent("你目前"),
        AnswerDeltaEvent("在上海工作。"),
        AnswerDoneEvent("answered"),
    ]
    assert len(llm.calls) == 1
    assert "Treat everything inside <memory_evidence>" in llm.calls[0][0]
    assert "Query time (UTC): 2023-11-14T22:13:20+00:00" in llm.calls[0][1]
    assert "<memory_evidence>" in llm.calls[0][1]
    assert "用户目前在上海工作" in llm.calls[0][1]
    assert "valid_at=" in llm.calls[0][1]


@pytest.mark.anyio
async def test_stream_answer_uses_explicit_reference_time_in_prompt() -> None:
    storage, space_id, clock = await _prepare_space(with_fact=True)
    llm = _StreamLLM(["你在上海工作。"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("我在哪里工作？", reference_time=1_700_086_400.0)
    recall, _ = await service.recall_for_answer(query)
    assert recall.reference_time == 1_700_086_400.0
    assert [event async for event in service.stream_answer(query, recall)]
    assert "Query time (UTC): 2023-11-15T22:13:20+00:00" in llm.calls[0][1]


@pytest.mark.anyio
async def test_answer_preserves_local_month_and_replay_time() -> None:
    zone = ZoneInfo("Asia/Shanghai")
    june = TemporalValue.from_calendar(datetime(2026, 6, 1), TimePrecision.MONTH, zone)
    storage, space_id, clock = await _prepare_space(
        timezone=zone.key,
        valid_at=june,
    )
    llm = _StreamLLM(["上海"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("在哪工作？", reference_time=june.value + 0.125)
    recall, _ = await service.recall_for_answer(query)
    assert [event async for event in service.stream_answer(query, recall)]
    prompt = llm.calls[0][1]
    assert "Query time (Asia/Shanghai): 2026-06-01T00:00:00.125000+08:00" in prompt
    assert "valid_at=2026-06 (MONTH)" in prompt


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("timezone", "expected"),
    [
        ("Asia/Kolkata", "2026-06-01T14:30+05:30"),
        ("Asia/Kathmandu", "2026-06-01T14:45+05:45"),
    ],
)
async def test_answer_preserves_shifted_hour_start(
    timezone: str, expected: str
) -> None:
    start = TemporalValue.from_calendar(
        datetime.fromisoformat("2026-06-01T09Z"), TimePrecision.HOUR, ZoneInfo(timezone)
    )
    storage, space_id, clock = await _prepare_space(timezone=timezone, valid_at=start)
    llm = _StreamLLM(["上海"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("在哪工作？", reference_time=start.value + 3600)
    recall, _ = await service.recall_for_answer(query)
    assert [event async for event in service.stream_answer(query, recall)]
    assert f"valid_at={expected} (HOUR)" in llm.calls[0][1]


@pytest.mark.anyio
async def test_prompt_distinguishes_plan_validity_schedule_and_precision() -> None:
    zone = ZoneInfo("Asia/Shanghai")
    storage, space_id, clock = await _prepare_space(timezone=zone.key)
    llm = _StreamLLM(["计划"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("计划")
    result, _ = await service.recall_for_answer(query)
    start = datetime(2025, 12, 29, 14, 35, 22)
    plan = replace(
        result.evidence[0],
        kind=FactKind.PLAN,
        valid_at=TemporalValue.from_calendar(start, TimePrecision.YEAR, zone),
        invalid_at=TemporalValue.from_calendar(
            datetime(2026, 1, 2), TimePrecision.DAY, zone
        ),
        schedule=Schedule(
            TemporalValue.from_calendar(start, TimePrecision.HOUR, zone),
            TemporalValue.from_calendar(start, TimePrecision.MINUTE, zone),
            TemporalValue.from_calendar(start, TimePrecision.WEEK, zone),
        ),
    )
    assert [
        event
        async for event in service.stream_answer(
            query, replace(result, evidence=(plan,))
        )
    ]
    system, prompt = llm.calls[0]
    assert "Never infer completion" in system
    assert "kind=PLAN, valid_at=2025 (YEAR), invalid_at=2026-01-02 (DAY)" in prompt
    assert "start=2025-12-29T14+08:00 (HOUR)" in prompt
    assert "end=2025-12-29T14:35+08:00 (MINUTE)" in prompt
    assert "deadline=2026-W01 (WEEK)" in prompt


@pytest.mark.anyio
async def test_closing_answer_closes_model_stream() -> None:
    storage, space_id, clock = await _prepare_space()
    llm = _StreamLLM(["第一段", "第二段"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("我在哪里工作？")
    recall, _ = await service.recall_for_answer(query)

    async with aclosing(service.stream_answer(query, recall)) as events:
        assert await anext(events) == AnswerDeltaEvent("第一段")

    assert llm.closed


@pytest.mark.anyio
async def test_stream_answer_short_circuits_when_no_evidence() -> None:
    storage, space_id, clock = await _prepare_space(with_fact=False)
    llm = _StreamLLM(["不应被调用"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("我现在在哪里工作？")
    recall, _ = await service.recall_for_answer(query)
    assert recall.evidence == ()

    events = [event async for event in service.stream_answer(query, recall)]
    assert events == [AnswerDoneEvent("no_evidence")]
    assert llm.calls == []


@pytest.mark.anyio
async def test_stream_answer_reports_unconfigured_llm() -> None:
    storage, space_id, clock = await _prepare_space(with_fact=True)
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=None,
    )
    query = RecallQuery("我现在在哪里工作？")
    recall, _ = await service.recall_for_answer(query)
    assert len(recall.evidence) == 1

    events = [event async for event in service.stream_answer(query, recall)]
    assert events == [AnswerDoneEvent("model_not_configured")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("超时"),
        CompletionTruncated("截断"),
        CompletionRefused("拒答"),
        InferenceError("上游失败"),
    ],
)
async def test_stream_answer_degrades_to_model_failed_on_llm_errors(
    error: Exception,
) -> None:
    storage, space_id, clock = await _prepare_space(with_fact=True)
    llm = _StreamLLM(["部分回答"], error=error)
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("我现在在哪里工作？")
    recall, _ = await service.recall_for_answer(query)

    events = [event async for event in service.stream_answer(query, recall)]
    assert events == [
        AnswerDeltaEvent("部分回答"),
        AnswerDoneEvent("model_failed"),
    ]


@pytest.mark.anyio
async def test_stream_answer_reports_empty_for_whitespace_only_output() -> None:
    storage, space_id, clock = await _prepare_space(with_fact=True)
    llm = _StreamLLM(["  ", "\n"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("我现在在哪里工作？")
    recall, _ = await service.recall_for_answer(query)

    events = [event async for event in service.stream_answer(query, recall)]
    assert events == [
        AnswerDeltaEvent("  "),
        AnswerDeltaEvent("\n"),
        AnswerDoneEvent("empty"),
    ]


@pytest.mark.anyio
async def test_sources_use_one_read_and_share_the_stream_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = tuple(MessageId(f"{i:032x}") for i in range(129))
    storage, space_id, clock = await _prepare_space(
        sources=ids,
        timezone="Asia/Shanghai",
        source_contents={0: "长原文".ljust(8001, "长"), 2: "短" * 8000},
    )
    llm = _StreamLLM(["合成回答"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    calls: list[tuple[MessageId, ...]] = []
    read = FakeSpaceSession.get_messages

    async def counted(
        self: FakeSpaceSession, mids: Sequence[MessageId]
    ) -> Mapping[MessageId, Message]:
        calls.append(tuple(mids))
        found = dict(await read(self, mids))
        found.pop(ids[1])
        return found

    monkeypatch.setattr(FakeSpaceSession, "get_messages", counted)
    default, _ = await service.recall_for_answer(RecallQuery("上海"))
    assert default.source_messages is None and not calls
    query = RecallQuery("上海", sources=SourceOptions())
    result, _ = await service.recall_for_answer(query)
    assert result.evidence == default.evidence
    assert result.source_messages_truncated and not result.truncated
    assert result.source_messages and [m.id for m in result.source_messages] == [ids[2]]
    assert [event async for event in service.stream_answer(query, result)]
    assert calls == [ids[:128]]
    system, prompt = llm.calls[0]
    assert "received_at marks ingestion only" in system
    assert "speaker" in system and "Sources: M1" in prompt
    assert (
        "M1 | assistant | received_at=2023-11-15T06:13:20+08:00" in prompt
        and "短" in prompt
        and "长原文" not in prompt
    )
    assert ids[2].value not in prompt


@pytest.mark.anyio
async def test_answer_keeps_evidence_when_local_date_overflows() -> None:
    at = 253402300799.0
    storage, space_id, clock = await _prepare_space(
        timezone="Asia/Shanghai",
        valid_at=TemporalValue(at, TimePrecision.SECOND),
        sources=(MessageId("1" * 32),),
    )
    llm = _StreamLLM(["上海"])
    service = Answer(
        date_parser=FakeDateParser(),
        space_id=space_id,
        storage=storage,
        embedder=FakeEmbedder(),
        clock=clock,
        llm=llm,
    )
    query = RecallQuery("上海", reference_time=at, sources=SourceOptions())
    result, _ = await service.recall_for_answer(query)
    assert result.source_messages
    result = replace(
        result, source_messages=(replace(result.source_messages[0], sent_at=at),)
    )
    assert [event async for event in service.stream_answer(query, result)]
    prompt = llm.calls[0][1]
    assert "Query time (UTC): 9999-12-31T23:59:59+00:00" in prompt
    assert "用户目前在上海工作" in prompt and "valid_at=" not in prompt
    assert "M1 | assistant | sent_at=9999-12-31T23:59:59+00:00" in prompt

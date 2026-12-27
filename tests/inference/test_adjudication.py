"""验证候选绑定和批量比较的结构化调用。"""

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace

import httpx
import pytest

from mnemotrace.adapters.inference import InferenceRequestError, open_inference
from mnemotrace.application.adjudication import compare_facts, resolve_known_comparisons
from mnemotrace.application.extraction import EntityMention, UserMention
from mnemotrace.application.fact_decision import (
    ComparisonScores,
    FactComparison,
    Question,
)
from mnemotrace.application.fact_matching import (
    ComparisonCandidates,
    build_batch_pairs,
    find_comparison_candidates,
)
from mnemotrace.application.fact_preparation import prepare_facts
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.ids import FactId, SpaceId
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef
from mnemotrace.ports.inference import (
    InferenceInputTooLarge,
    InvalidStructuredOutput,
)

from ..ports.decision import text_pairs
from ..ports.fakes import (
    FakeClock,
    FakeEmbedder,
    FakeIdGenerator,
    FakeSpaceSession,
)
from .adjudication_samples import SPACE, candidate

_ENV = {
    "MNEMOTRACE_DECISION_BASE_URL": "https://example.invalid/inference/systemone/v1",
    "MNEMOTRACE_DECISION_MODEL": "jev-1.16",
    "MNEMOTRACE_DECISION_API_KEY": "fixture",
}


def test_resolving_known_comparisons_ignores_pair_orientation() -> None:
    """事实内容和区间相同时复用反向配对，返回当前顺序。"""

    async def exercise() -> None:
        prepared = await prepare_facts(
            (candidate("incoming"), candidate("previous")),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        new, old = (item.fact for item in prepared)
        original = (new.id, old.id)
        reverse = (old.id, new.id)
        previous = ComparisonCandidates({old.id: old}, (original,))
        decisions = (FactComparison(original, "conflict"),)
        current = ComparisonCandidates({old.id: old}, (reverse,))
        assert resolve_known_comparisons(current, previous, decisions) == {
            reverse: FactComparison(reverse, "conflict"),
        }

        updated = ComparisonCandidates(
            {
                old.id: replace(
                    old,
                    invalid_at=TemporalValue(30.0, TimePrecision.SECOND),
                    expired_at=100.0,
                )
            },
            (reverse,),
        )
        assert resolve_known_comparisons(updated, previous, decisions) == {}
        plan = replace(old, kind=FactKind.PLAN)
        for before, after in (
            (old, replace(old, valid_at=TemporalValue(10.0, TimePrecision.MINUTE))),
            (old, plan),
            (
                plan,
                replace(
                    plan,
                    schedule=Schedule(
                        deadline=TemporalValue(50.0, TimePrecision.SECOND)
                    ),
                ),
            ),
        ):
            assert (
                resolve_known_comparisons(
                    ComparisonCandidates({old.id: after}, (reverse,)),
                    ComparisonCandidates({old.id: before}, (original,)),
                    decisions,
                )
                == {}
            )

    asyncio.run(exercise())


class _Vectors(FakeEmbedder):
    def __init__(self, vectors: Sequence[tuple[float, ...]]) -> None:
        self.vectors = vectors
        self.calls: list[tuple[str, ...]] = []

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        self.calls.append(tuple(texts))
        return self.vectors


def test_prepare_facts_binds_user_and_embeds_text_once() -> None:
    """绑定角色使用同一个空间用户，普通同名实体保持独立。"""
    inputs = (
        candidate("first", subject=EntityMention("用户"), target=UserMention()),
        candidate(
            "second",
            subject=UserMention(),
            target=EntityMention("用户"),
            text="用户认识同名实体",
        ),
    )
    embedder = _Vectors(((1.0, 0.0), (0.0, 1.0)))

    async def exercise() -> None:
        ids = FakeIdGenerator()
        first, second = await prepare_facts(
            inputs, space_id=SPACE, embedder=embedder, ids=ids, received_at=100.0
        )
        assert embedder.calls == [tuple(item.text for item in inputs)]
        assert (
            Entity.user(SpaceId("demo")).id.value
            == "1cd68833-0636-5bcd-b601-9367104c6078"
        )
        user = Entity.user(SPACE)
        same_name = Entity(SPACE, "用户")
        assert user.id != same_name.id
        assert user.id != Entity.user(SpaceId("other")).id
        assert first.fact.subject == second.fact.object == EntityRef(same_name.id)
        assert first.fact.object == second.fact.subject == EntityRef(user.id)
        assert second.vector == (0.0, 1.0)
        assert (
            await prepare_facts(
                (), space_id=SPACE, embedder=embedder, ids=ids, received_at=100.0
            )
            == ()
        )
        assert len(embedder.calls) == 1

    asyncio.run(exercise())


def test_batch_pairs_include_threshold_and_cap_each_selection() -> None:
    """余弦达到 0.80 时入选，同分按输入顺序，任一端选中即生成一对。"""

    async def exercise() -> None:
        extracted = (
            candidate("anchor"),
            *(candidate(str(i), predicate=f"related_{i}") for i in range(4)),
            candidate("below_threshold"),
        )
        prepared = await prepare_facts(
            extracted,
            space_id=SPACE,
            embedder=_Vectors(((1.0, 0.0), *((4.0, 3.0),) * 4, (3.0, -4.0))),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        ids = [item.fact.id for item in prepared]
        pairs = tuple(pair for group in build_batch_pairs(prepared) for pair in group)
        # 四个近邻各自先选另外三个相同向量，锚点与它们只有单向命中。
        assert tuple(pair for pair in pairs if ids[0] in pair) == tuple(
            (ids[0], peer) for peer in ids[1:4]
        )
        assert pairs.count((ids[1], ids[2])) == 1
        assert all(ids[-1] not in pair for pair in pairs)
        assert len(pairs) == len({frozenset(pair) for pair in pairs}) == 9

    asyncio.run(exercise())


def test_batch_pairs_exclude_disjoint_intervals_before_ranking() -> None:
    """批内已知错开的事实不占用邻居名额。"""

    async def exercise() -> None:
        extracted = (
            *(
                candidate(f"earlier-{index}", start=10.0, end=30.0)
                for index in range(10)
            ),
            candidate("anchor", start=30.0, end=50.0),
            candidate("overlap", start=40.0),
            candidate("adjacent", start=50.0),
        )
        embedder = FakeEmbedder()
        prepared = await prepare_facts(
            extracted,
            space_id=SPACE,
            embedder=embedder,
            ids=FakeIdGenerator(),
            received_at=30.0,
        )
        reader = FakeSpaceSession(Space(SPACE, "owner", "测试", 0.0), FakeClock())
        result = await find_comparison_candidates(
            reader,
            prepared,
            embedding_space=embedder.embedding_space,
        )
        anchor, overlap = (item.fact.id for item in prepared[-3:-1])
        assert [pair for pair in result.pairs if anchor in pair] == [
            (anchor, overlap),
        ]

    asyncio.run(exercise())


def test_comparison_sends_unique_facts_and_keeps_pair_order() -> None:
    """模型接收唯一事实，结果按候选配对顺序返回。"""

    async def exercise() -> None:
        prepared = await prepare_facts(
            (
                candidate(
                    "new",
                    text="星河项目改由乙负责",
                    predicate="managed_by",
                    subject=EntityMention("星河项目"),
                    target=EntityMention("乙"),
                    start=20.0,
                ),
            ),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        new = prepared[0].fact
        conflict = replace(
            new,
            id=FactId("conflict"),
            text="甲负责星河项目",
            valid_at=TemporalValue(10.0, TimePrecision.SECOND),
            subject=EntityRef(Entity(SPACE, "甲").id),
            predicate=replace(new.predicate, value="manages"),
            object=new.subject,
        )
        unrelated = replace(
            conflict,
            id=FactId("other"),
            text="乙负责远山项目",
            subject=EntityRef(Entity(SPACE, "乙").id),
            object=EntityRef(Entity(SPACE, "远山项目").id),
        )
        pairs = ((new.id, conflict.id), (new.id, unrelated.id))
        candidates = ComparisonCandidates(
            {fact.id: fact for fact in (conflict, unrelated)}, pairs
        )
        calls: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            assert request.url.path == "/inference/systemone/v1/systemone"
            payload = json.loads(request.content)
            facts = payload["state"]["facts"]
            assert len(facts) == 3
            assert (
                facts[0]["subject"]
                == facts[1]["object"]["entity"]
                != facts[2]["object"]["entity"]
            )
            assert "1. Determine" in payload["state"]["rules"]
            questions = payload["questions"]
            assert list(questions) == ["p0d", "p0c", "p0s", "p1d", "p1c", "p1s"]
            assert all(q["type"] == "noul" for q in questions.values())
            assert "identity" in questions["p1s"]["instructions"]
            return httpx.Response(
                200,
                json={
                    "model": payload["model"],
                    "answers": {
                        k: {"type": "noul", "noul": int(k == "p0c")}
                        for k in reversed(questions)
                    },
                },
            )

        async with open_inference(
            _ENV, decision=True, transport_factory=lambda: httpx.MockTransport(respond)
        ) as clients:
            decision = clients.decision
            assert decision is not None
            decisions = await compare_facts(decision, prepared, candidates)
            assert decisions == (
                FactComparison(pairs[0], "conflict"),
                FactComparison(pairs[1], "coexists"),
            )
            assert (
                await compare_facts(decision, prepared, ComparisonCandidates({}, ()))
                == ()
            )
            reusable = {item.pair: item for item in decisions}
            reused = await compare_facts(
                decision, prepared, candidates, reusable=reusable
            )
            assert reused == decisions
        assert len(calls) == 1

    asyncio.run(exercise())


def test_comparison_splits_large_group_and_bounds_concurrency() -> None:
    """过大组拆分后优先合并完整组，四路并发后按原顺序合并。"""

    class Model:
        def __init__(self) -> None:
            self.calls: list[int] = []
            self.active = self.peak = 0

        def fits(
            self, *, state: Mapping[str, object], questions: Mapping[str, str]
        ) -> bool:
            return len(questions) <= 8 * len(Question)

        async def decide(
            self, *, state: Mapping[str, object], questions: Mapping[str, str]
        ) -> Mapping[str, float]:
            self.calls.append(len(questions) // len(Question))
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            return dict.fromkeys(questions, 0.0)

    async def exercise() -> None:
        prepared = await prepare_facts(
            tuple(candidate(str(index), text=f"候选 {index}") for index in range(32)),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        ids = tuple(item.fact.id for item in prepared)
        pairs = (
            *((ids[0], peer) for peer in ids[1:]),
            *((anchor, ids[-1]) for anchor in ids[1:6]),
        )
        model = Model()
        decisions = await compare_facts(
            model, prepared, ComparisonCandidates({}, pairs)
        )
        assert decisions == tuple(FactComparison(pair, "coexists") for pair in pairs)

        assert model.calls == [8, 8, 8, 8, 4]
        assert model.peak == 4

    asyncio.run(exercise())


def test_comparison_cancels_and_joins_slow_shards_after_failure() -> None:
    """后启动的分片失败时，先等慢分片完成取消清理，再传播原异常。"""

    async def exercise() -> None:
        slow_started = asyncio.Event()
        slow_cleaned = asyncio.Event()
        failure = TimeoutError()

        class Model:
            def fits(
                self, *, state: Mapping[str, object], questions: Mapping[str, str]
            ) -> bool:
                return len(questions) <= len(Question)

            async def decide(
                self, *, state: Mapping[str, object], questions: Mapping[str, str]
            ) -> Mapping[str, float]:
                if text_pairs(state, questions)[0][0] == "failed":
                    await slow_started.wait()
                    raise failure
                slow_started.set()
                try:
                    await asyncio.Event().wait()
                    raise AssertionError("慢分片应被取消")
                finally:
                    await asyncio.sleep(0)
                    slow_cleaned.set()

        prepared = await prepare_facts(
            (candidate("slow"), candidate("failed", text="failed"), candidate("peer")),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        slow, failed, peer = (item.fact.id for item in prepared)
        candidates = ComparisonCandidates({}, ((slow, peer), (failed, peer)))
        async with asyncio.timeout(5):
            with pytest.raises(TimeoutError) as captured:
                await compare_facts(Model(), prepared, candidates)
        assert captured.value is failure
        assert slow_cleaned.is_set()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("d", "c", "a", "expected"),
    [
        (1, 0, 0.2999, "duplicate"),
        (0, 0.501, 0, "conflict"),
        (0, 0, 0, "coexists"),
        (1, 0, 0.3, "unknown"),
        (0.5, 1, 0, "unknown"),
        (1, 0.5, 0, "unknown"),
        (1, 1, 0, "unknown"),
    ],
)
def test_decision_thresholds(d: float, c: float, a: float, expected: str) -> None:
    assert ComparisonScores(d, c, a).verdict() == expected


@pytest.mark.parametrize(
    "answer",
    [
        "{}",
        '{"x":{"type":"noul","noul":0},"q":{"type":"noul","noul":1}}',
        '{"q":{},"q":{"type":"noul","noul":1}}',
        '{"q":{"type":"choice","noul":1}}',
        *[
            '{"q":{"type":"noul","noul":' + v + "}}"
            for v in ("true", "null", "-0.01", "1.01", "NaN", "1e999", '"1"')
        ],
    ],
)
def test_invalid_noul(answer: str) -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        model = json.dumps(_ENV["MNEMOTRACE_DECISION_MODEL"])
        return httpx.Response(200, content=f'{{"model":{model},"answers":{answer}}}')

    async def exercise() -> None:
        async with open_inference(
            _ENV, decision=True, transport_factory=lambda: httpx.MockTransport(respond)
        ) as clients:
            assert clients.decision
            with pytest.raises((InferenceRequestError, InvalidStructuredOutput)):
                await clients.decision.decide(state={}, questions={"q": "?"})
            assert len(calls) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("window", "single", "expected"),
    [
        (64000, 32000, "merged"),
        (12500, 12500, "split"),
        (64000, 5500, "split"),
        (64000, 50, "reject"),
    ],
)
def test_noul_context_limits(window: int, single: int, expected: str) -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append(len(payload["questions"]) // len(Question))
        assert len(request.content) <= window
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "answers": {
                    k: {"type": "noul", "noul": 0} for k in payload["questions"]
                },
            },
        )

    async def exercise() -> None:
        env = {
            **_ENV,
            "MNEMOTRACE_DECISION_CONTEXT_WINDOW_TOKENS": str(window),
            "MNEMOTRACE_DECISION_QUESTION_CONTEXT_TOKENS": str(single),
        }
        prepared = await prepare_facts(
            tuple(candidate(str(i), text=f"事实 {i}") for i in range(61)),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        pairs = tuple((prepared[0].fact.id, p.fact.id) for p in prepared[1:])
        async with open_inference(
            env, decision=True, transport_factory=lambda: httpx.MockTransport(respond)
        ) as clients:
            assert clients.decision
            result = compare_facts(
                clients.decision, prepared, ComparisonCandidates({}, pairs)
            )
            if expected == "reject":
                with pytest.raises(InferenceInputTooLarge):
                    await result
                assert not calls
            else:
                assert len(await result) == sum(calls) == 60
                assert (len(calls) == 1) == (expected == "merged")

    asyncio.run(exercise())


def test_long_retry_after() -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "4005"}, json={})

    async def exercise() -> None:
        async with open_inference(
            _ENV, decision=True, transport_factory=lambda: httpx.MockTransport(respond)
        ) as clients:
            assert clients.decision
            with pytest.raises(InferenceRequestError) as error:
                await clients.decision.decide(state={}, questions={"q": "?"})
            assert error.value.status_code == 429
            assert len(calls) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("MODEL", ""),
        ("API_KEY", ""),
        ("TIMEOUT_SECONDS", "nan"),
        ("QUESTION_CONTEXT_TOKENS", "64001"),
        ("CONTEXT_WINDOW_TOKENS", "0"),
    ],
)
def test_decision_configuration(key: str, value: str) -> None:
    async def exercise() -> None:
        with pytest.raises(ValueError, match="MNEMOTRACE_DECISION"):
            async with open_inference(
                {**_ENV, "MNEMOTRACE_DECISION_" + key: value}, decision=True
            ):
                pytest.fail("应拒绝无效配置")

    asyncio.run(exercise())


def test_wrong_model_cannot_be_priced_as_requested_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "private-wrong-model",
                "answers": {"q": {"type": "noul", "noul": 1}},
                "usage": {"input_tokens": 123},
            },
        )

    async def exercise() -> None:
        async with open_inference(
            _ENV, decision=True, transport_factory=lambda: httpx.MockTransport(respond)
        ) as clients:
            assert clients.decision
            with pytest.raises(InferenceRequestError) as error:
                await clients.decision.decide(state={}, questions={"q": "?"})
            assert error.value.kind == "protocol"

    with caplog.at_level("INFO", logger="mnemotrace.adapters.inference._http"):
        asyncio.run(exercise())
    assert "private-wrong-model" not in caplog.text
    assert "prompt_tokens=None" in caplog.text


def test_budget_matches_exact_compact_json_bytes() -> None:
    state = {"facts": ["中文", "a\nb"]}
    questions = {'a"': "短", "long": "更长的文本\n?"}

    def size(items: dict[str, str]) -> int:
        payload = {
            "model": _ENV["MNEMOTRACE_DECISION_MODEL"],
            "state": state,
            "questions": {
                k: {"type": "noul", "instructions": v} for k, v in items.items()
            },
        }
        return len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        )

    total = size(questions)
    longest = max(size({k: v}) for k, v in questions.items())

    async def exercise() -> None:
        for window, single, expected in [
            (total, longest, True),
            (total - 1, longest, False),
            (total, longest - 1, False),
        ]:
            env = {
                **_ENV,
                "MNEMOTRACE_DECISION_CONTEXT_WINDOW_TOKENS": str(window),
                "MNEMOTRACE_DECISION_QUESTION_CONTEXT_TOKENS": str(single),
            }
            async with open_inference(env, decision=True) as clients:
                assert clients.decision
                assert (
                    clients.decision.fits(state=state, questions=questions) is expected
                )

    asyncio.run(exercise())

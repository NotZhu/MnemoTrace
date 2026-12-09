"""验证候选绑定和批量比较的结构化调用。"""

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace

import httpx
import pytest

from mnemotrace.application.adjudication import (
    ComparisonCandidates,
    FactComparison,
    build_batch_pairs,
    compare_facts,
    find_comparison_candidates,
    prepare_facts,
    resolve_known_comparisons,
)
from mnemotrace.application.extraction import EntityMention, SpaceUserMention
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.ids import FactId, SpaceId
from mnemotrace.domain.space import Space
from mnemotrace.domain.values import EntityRef
from mnemotrace.ports.inference import (
    CompletionRefused,
    CompletionTruncated,
    InvalidStructuredOutput,
)

from ..ports.fakes import (
    FakeClock,
    FakeEmbedder,
    FakeIdGenerator,
    FakeLLM,
    FakeSpaceSession,
)
from .adjudication_samples import SPACE, candidate
from .sample import chat_response, configured_chat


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
            {old.id: replace(old, invalid_at=30.0, expired_at=100.0)}, (reverse,)
        )
        assert resolve_known_comparisons(updated, previous, decisions) == {}

    asyncio.run(exercise())


class _Vectors(FakeEmbedder):
    def __init__(self, vectors: Sequence[tuple[float, ...]]) -> None:
        self.vectors = vectors
        self.calls: list[tuple[str, ...]] = []

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        self.calls.append(tuple(texts))
        return self.vectors


def test_prepare_facts_binds_space_user_and_embeds_text_once() -> None:
    """绑定角色使用同一个空间用户，普通同名实体保持独立。"""
    inputs = (
        candidate("first", subject=EntityMention("用户"), target=SpaceUserMention()),
        candidate(
            "second",
            subject=SpaceUserMention(),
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
        user = Entity.space_user(SPACE)
        named = Entity(SPACE, "用户")
        assert user.id != named.id
        assert user.id != Entity.space_user(SpaceId("other")).id
        assert first.fact.subject == second.fact.object == EntityRef(named.id)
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
            reference_time=30.0,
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
            valid_at=10.0,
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
            payload = json.loads(json.loads(request.content)["messages"][-1]["content"])
            assert len(payload["facts"]) == 3
            assert (
                payload["facts"][0]["subject"]
                == payload["facts"][1]["object"]["entity"]
            )
            assert (
                payload["facts"][0]["subject"]
                != payload["facts"][2]["object"]["entity"]
            )
            assert [pair["id"] for pair in payload["pairs"]] == ["1", "2"]
            return chat_response(
                '{"decisions":[{"id":"2","verdict":"coexists"},{"id":"1","verdict":"conflict"}]}'
            )

        async with configured_chat(respond) as llm:
            decisions = await compare_facts(llm, prepared, candidates)
            assert decisions == (
                FactComparison(pairs[0], "conflict"),
                FactComparison(pairs[1], "coexists"),
            )
            assert (
                await compare_facts(llm, prepared, ComparisonCandidates({}, ())) == ()
            )
            reusable = {decision.pair: decision for decision in decisions}
            reused = await compare_facts(llm, prepared, candidates, reusable=reusable)
            assert reused == decisions
        assert len(calls) == 1

    asyncio.run(exercise())


def test_comparison_shards_each_anchor_and_bounds_concurrency() -> None:
    """大量配对按左侧新事实分片，四路并发后按原顺序合并。"""

    class Model(FakeLLM):
        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []
            self.active = 0
            self.peak = 0

        async def _structured_response(
            self, *, system: str, prompt: str, schema: Mapping[str, object]
        ) -> Mapping[str, object]:
            payload = json.loads(prompt)
            pairs = payload["pairs"]
            (anchor,) = {pair["left"] for pair in pairs}
            facts = {row["id"]: row["text"] for row in payload["facts"]}
            self.calls.append((facts[anchor], len(pairs)))
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            return {
                "decisions": [
                    {"id": pair["id"], "verdict": "coexists"}
                    for pair in reversed(pairs)
                ]
            }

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
        llm = Model()
        decisions = await compare_facts(llm, prepared, ComparisonCandidates({}, pairs))
        assert decisions == tuple(FactComparison(pair, "coexists") for pair in pairs)
        assert sorted(llm.calls) == [
            ("候选 0", 7),
            ("候选 0", 8),
            ("候选 0", 8),
            ("候选 0", 8),
            *((f"候选 {index}", 1) for index in range(1, 6)),
        ]
        assert llm.peak == 4

    asyncio.run(exercise())


def test_comparison_cancels_and_joins_slow_shards_after_failure() -> None:
    """后启动的分片失败时，先等慢分片完成取消清理，再传播原异常。"""

    async def exercise() -> None:
        slow_started = asyncio.Event()
        slow_cleaned = asyncio.Event()
        failure = CompletionTruncated("合成裁决分片被截断")

        class Model(FakeLLM):
            async def _structured_response(
                self, *, system: str, prompt: str, schema: Mapping[str, object]
            ) -> Mapping[str, object]:
                (pair,) = json.loads(prompt)["pairs"]
                if pair["id"] == "2":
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
            (candidate("slow"), candidate("failed"), candidate("peer")),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        slow, failed, peer = (item.fact.id for item in prepared)
        candidates = ComparisonCandidates({}, ((slow, peer), (failed, peer)))
        async with asyncio.timeout(5):
            with pytest.raises(CompletionTruncated) as captured:
                await compare_facts(Model(), prepared, candidates)
        assert captured.value is failure
        assert slow_cleaned.is_set()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("body", "finish_reason", "refusal", "error"),
    [
        ('{"decisions":[]}', "stop", None, InvalidStructuredOutput),
        (
            '{"decisions":[{"id":"2","verdict":"unknown"}]}',
            "stop",
            None,
            InvalidStructuredOutput,
        ),
        (
            '{"decisions":[{"id":"1","verdict":"unknown"},{"id":"1","verdict":"duplicate"}]}',
            "stop",
            None,
            InvalidStructuredOutput,
        ),
        ('{"decisions":[', "length", None, CompletionTruncated),
        (None, "stop", "拒答", CompletionRefused),
    ],
    ids=["missing", "unknown-id", "duplicate-id", "truncated", "refusal"],
)
def test_comparison_rejects_incomplete_or_invalid_responses(
    body: str | None, finish_reason: str, refusal: str | None, error: type[Exception]
) -> None:
    """模型失败或配对结果不完整时结束整批裁决。"""

    async def exercise() -> None:
        prepared = await prepare_facts(
            (candidate("new"),),
            space_id=SPACE,
            embedder=FakeEmbedder(),
            ids=FakeIdGenerator(),
            received_at=100.0,
        )
        original = prepared[0].fact
        old = replace(original, id=FactId("old"))
        comparisons = ComparisonCandidates({old.id: old}, ((original.id, old.id),))
        async with configured_chat(
            lambda _: chat_response(body, finish_reason=finish_reason, refusal=refusal)
        ) as llm:
            with pytest.raises(error):
                await compare_facts(llm, prepared, comparisons)

    asyncio.run(exercise())

"""调度事实裁决并复用并发复核中仍然有效的判定。"""

import asyncio
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from itertools import batched

from ..domain.fact import Fact
from ..domain.ids import FactId
from ..ports.inference import DecisionModel, InferenceInputTooLarge
from .fact_decision import (
    DecisionBatch,
    FactComparison,
    build_decision_batch,
    comparison_input,
)
from .fact_matching import ComparisonCandidates, FactPair
from .fact_preparation import PreparedFact

_COMPARISON_CONCURRENCY = 4


async def compare_facts(
    decision: DecisionModel,
    prepared: Sequence[PreparedFact],
    candidates: ComparisonCandidates,
    *,
    reusable: Mapping[FactPair, FactComparison] | None = None,
) -> tuple[FactComparison, ...]:
    """按模型请求与单问题预算合并配对并发裁决，保留原配对顺序。

    Args:
        decision: 已装配的决策模型端口。
        prepared: 本批已绑定的事实候选。
        candidates: 读快照内取得的旧事实和稳定配对。
        reusable: 已复核且按当前配对方向索引的判定。

    Returns:
        按候选配对顺序排列的判定。

    Raises:
        InferenceInputTooLarge: 单个配对已超出预算。
        InvalidStructuredOutput: 模型响应未精确覆盖送入的配对。
    """
    facts = _comparison_facts(prepared, candidates)
    resolved = dict(reusable or {})
    pending_pairs = [pair for pair in candidates.pairs if pair not in resolved]
    shards = _comparison_shards(decision, pending_pairs, facts)
    for wave in batched(shards, _COMPARISON_CONCURRENCY):
        tasks = [asyncio.create_task(_compare_shard(decision, shard)) for shard in wave]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            pending = [task for task in tasks if not task.done()]
            for task in pending:
                # 调用方取消时，gather 已发送取消，重复取消可能打断清理。
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise
        for result in results:
            resolved.update(result)
    return tuple(resolved[pair] for pair in candidates.pairs)


def _comparison_shards(
    decision: DecisionModel, pending: list[FactPair], facts: Mapping[FactId, Fact]
) -> Iterator[DecisionBatch]:
    # 同一左侧事实的配对连续排列。优先使用组边界，单组放不下时才拆组。
    ends = [
        i
        for i, pair in enumerate(pending, 1)
        if i == len(pending) or pending[i][0] != pair[0]
    ]
    start = group = 0
    while start < len(pending):
        shard = _largest_shard(decision, pending, facts, start, ends, group)
        if shard is None:
            shard = _largest_shard(
                decision, pending, facts, start, range(start + 1, ends[group]), 0
            )
        if shard is None:
            raise InferenceInputTooLarge("单个事实配对超出裁决上下文预算")
        yield shard
        start += len(shard.pairs)
        while group < len(ends) and ends[group] <= start:
            group += 1


def _largest_shard(
    decision: DecisionModel,
    pending: list[FactPair],
    facts: Mapping[FactId, Fact],
    start: int,
    ends: Sequence[int],
    first: int,
) -> DecisionBatch | None:
    """先尝试整批，后续分片从小到大探测，二分确定可容纳的最长前缀。"""
    best = None
    low, high = first, len(ends)
    index = high - 1 if start == 0 else low
    while low < high:
        shard = build_decision_batch(tuple(pending[start : ends[index]]), facts)
        if decision.fits(state=shard.state, questions=shard.questions):
            best = shard
            low = index + 1
        else:
            high = index
        if high == len(ends):
            index = min(high - 1, low + (low - first) - 1)
        else:
            index = (low + high) // 2
    return best


async def _compare_shard(
    decision: DecisionModel, shard: DecisionBatch
) -> dict[FactPair, FactComparison]:
    scores = await decision.decide(state=shard.state, questions=shard.questions)
    return shard.resolve(scores)


def resolve_known_comparisons(
    current: ComparisonCandidates,
    previous: ComparisonCandidates,
    comparisons: Sequence[FactComparison],
) -> dict[FactPair, FactComparison]:
    """按当前配对方向复用依据未变的判定。

    Args:
        current: 新读快照内重查的比较候选。
        previous: 上次裁决使用的候选快照。
        comparisons: 基于上次快照取得的判定。

    Returns:
        当前配对中已能确定的判定，缺项须在写锁外请求模型。
    """
    changed = {
        fact_id
        for fact_id, fact in current.existing_facts.items()
        if fact_id not in previous.existing_facts
        or comparison_input(fact) != comparison_input(previous.existing_facts[fact_id])
    }
    reusable = {
        frozenset(comparison.pair): comparison
        for comparison in comparisons
        if changed.isdisjoint(comparison.pair)
    }
    resolved: dict[FactPair, FactComparison] = {}
    for pair in current.pairs:
        if (known := reusable.get(frozenset(pair))) is not None:
            resolved[pair] = known if known.pair == pair else replace(known, pair=pair)
    return resolved


def _comparison_facts(
    prepared: Sequence[PreparedFact], candidates: ComparisonCandidates
) -> dict[FactId, Fact]:
    return {
        **candidates.existing_facts,
        **{item.fact.id: item.fact for item in prepared},
    }

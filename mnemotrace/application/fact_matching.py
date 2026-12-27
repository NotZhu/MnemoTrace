"""筛选与新事实需要比较的历史事实和批内候选。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from heapq import heappush, heappushpop
from itertools import combinations
from math import fsum

from ..domain.fact import Fact, intervals_disjoint
from ..domain.ids import FactId
from ..domain.temporal import epoch
from ..domain.vector import unit_vector
from ..ports.storage import ComparisonHits, ComparisonQuery, SpaceReader
from .fact_preparation import PreparedFact
from .ranking import rrf_scores

_OLD_CANDIDATE_LIMIT = 6
_RRF_OFFSET = 60
_BATCH_PEER_LIMIT = 3
_OLD_CANDIDATE_MIN_COSINE = 0.80
_LEXICAL_MIN_COSINE = 0.60
_BATCH_MIN_COSINE = 0.80

type FactPair = tuple[FactId, FactId]
type BatchPairs = tuple[tuple[FactPair, ...], ...]


@dataclass(frozen=True)
class ComparisonCandidates:
    """保存命中的旧事实和按稳定顺序排列的候选对。

    候选生成时已排除有效区间确定错开的事实对。
    """

    existing_facts: Mapping[FactId, Fact]
    pairs: tuple[FactPair, ...]


async def find_comparison_candidates(
    reader: SpaceReader,
    prepared: Sequence[PreparedFact],
    *,
    embedding_space: str,
    batch_pairs: BatchPairs | None = None,
) -> ComparisonCandidates:
    """用同一快照读取旧事实并生成新旧和批内比较对。

    Args:
        reader: 绑定已授权空间的读快照或提交复核会话。
        prepared: 本批已绑定和嵌入的候选。
        embedding_space: 与候选向量和索引匹配的模型标识。
        batch_pairs: 按 prepared 顺序分组的批内配对，写入与复核可共用。

    Returns:
        命中的旧事实和按裁决顺序排列的去重配对。
    """
    groups = await reader.search_comparisons(
        tuple(
            ComparisonQuery(
                item.fact.text,
                item.vector,
                epoch(item.fact.valid_at),
                epoch(item.fact.invalid_at),
            )
            for item in prepared
        ),
        _OLD_CANDIDATE_LIMIT,
        embedding_space=embedding_space,
        min_cosine=_OLD_CANDIDATE_MIN_COSINE,
        lexical_min_cosine=_LEXICAL_MIN_COSINE,
    )
    old_candidate_ids = [_rank_old_candidates(group) for group in groups]

    selected_ids = tuple(
        dict.fromkeys(fact_id for ids in old_candidate_ids for fact_id in ids)
    )
    existing = await reader.get_facts(selected_ids) if selected_ids else {}
    if batch_pairs is None:
        batch_pairs = build_batch_pairs(prepared)
    pairs: list[FactPair] = []
    for item, old_ids, new_pairs in zip(
        prepared, old_candidate_ids, batch_pairs, strict=True
    ):
        pairs.extend(
            (item.fact.id, old_id)
            for old_id in sorted(old_ids, key=lambda fact_id: fact_id.value)
        )
        pairs.extend(new_pairs)
    return ComparisonCandidates(existing, tuple(pairs))


def _rank_old_candidates(group: ComparisonHits) -> tuple[FactId, ...]:
    ranked = rrf_scores(
        lexical_ids=tuple(fact_id for fact_id, _ in group.lexical),
        semantic_ids=tuple(fact_id for fact_id, _ in group.vectors),
        rank_constant=_RRF_OFFSET,
    )
    return tuple(fact_id for fact_id, _ in ranked[:_OLD_CANDIDATE_LIMIT])


def build_batch_pairs(prepared: Sequence[PreparedFact]) -> BatchPairs:
    """计算可在同次写入初查和复核之间复用的批内配对。

    Args:
        prepared: 按抽取顺序排列且在写入期间固定的新事实候选。

    Returns:
        按左侧候选的输入顺序分组，组内按右侧候选的输入顺序排列。
    """
    if len(prepared) < 2:
        return ((),) * len(prepared)
    pairs: list[set[int]] = [set() for _ in prepared]
    neighbors: list[list[tuple[float, int]]] = [[] for _ in prepared]
    vectors = [unit_vector(item.vector) for item in prepared]
    for left, right in combinations(range(len(prepared)), 2):
        if intervals_disjoint(prepared[left].fact, prepared[right].fact):
            continue
        score = fsum(x * y for x, y in zip(vectors[left], vectors[right], strict=True))
        if score < _BATCH_MIN_COSINE:
            continue
        for index, peer in ((left, right), (right, left)):
            # 堆顶是最弱候选。同分时优先保留输入下标更小的一条。
            rank = (score, -peer)
            if len(neighbors[index]) < _BATCH_PEER_LIMIT:
                heappush(neighbors[index], rank)
            else:
                heappushpop(neighbors[index], rank)
    for index, peers in enumerate(neighbors):
        for _, neg_peer in peers:
            left, right = sorted((index, -neg_peer))
            pairs[left].add(right)
    return tuple(
        tuple((item.fact.id, prepared[peer].fact.id) for peer in sorted(peers))
        for item, peers in zip(prepared, pairs, strict=True)
    )

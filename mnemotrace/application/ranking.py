"""融合按相关性排列的事实候选。"""

from collections.abc import Sequence
from math import fsum, inf

from ..domain.ids import FactId


def rrf_scores(
    *,
    lexical_ids: Sequence[FactId],
    semantic_ids: Sequence[FactId],
    graph_ids: Sequence[FactId] = (),
    rank_constant: int,
) -> list[tuple[FactId, float]]:
    """融合各路去重后的排名，同分先看最佳单路名次，再依次比较向量、词法和图排名。"""
    channels = [
        {fact_id: rank for rank, fact_id in enumerate(ids, start=1)}
        for ids in (semantic_ids, lexical_ids, graph_ids)
    ]
    candidates = []
    for fact_id in set[FactId]().union(*channels):
        ranks = tuple(channel.get(fact_id, inf) for channel in channels)
        score = fsum(1 / (rank_constant + rank) for rank in ranks if rank != inf)
        candidates.append((fact_id, score, ranks))
    candidates.sort(key=lambda hit: (-hit[1], min(hit[2]), hit[2], hit[0].value))
    return [(fact_id, score) for fact_id, score, _ in candidates]

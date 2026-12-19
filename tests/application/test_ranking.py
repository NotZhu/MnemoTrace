"""验证倒数排名融合的计分和稳定顺序。"""

from mnemotrace.application.ranking import rrf_scores
from mnemotrace.domain.ids import FactId


def test_rrf_prefers_semantic_rank_when_best_rank_is_tied() -> None:
    winner, first, second = FactId("winner"), FactId("a"), FactId("b")
    tied_score = 1 / 6 + 1 / 7
    assert rrf_scores(
        lexical_ids=(winner, first, second),
        semantic_ids=(winner, second, first),
        rank_constant=4,
    ) == [(winner, 2 / 5), (second, tied_score), (first, tied_score)]
    assert rrf_scores(lexical_ids=(), semantic_ids=(), rank_constant=4) == []


def test_rrf_prefers_best_single_rank_before_channel_priority() -> None:
    first, combined = FactId("z"), FactId("a")
    # 第一名的 1/2 与第二、第五名合计的 1/3 + 1/6 同分。
    ranking = rrf_scores(
        lexical_ids=(first, combined),
        semantic_ids=(FactId("b"), FactId("c"), FactId("d"), FactId("e"), combined),
        rank_constant=1,
    )
    assert ranking[:3] == [(FactId("b"), 0.5), (first, 0.5), (combined, 0.5)]


def test_rrf_orders_single_channel_ties_by_semantic_lexical_then_graph() -> None:
    semantic, lexical, graph = FactId("z"), FactId("b"), FactId("a")
    assert rrf_scores(
        lexical_ids=(lexical,),
        semantic_ids=(semantic,),
        graph_ids=(graph,),
        rank_constant=4,
    ) == [(semantic, 0.2), (lexical, 0.2), (graph, 0.2)]


def test_rrf_three_channel_permutations_have_equal_scores() -> None:
    """三路名次同为 1、2、7 时，浮点累加顺序不能打破同分。"""
    first, second = FactId("z"), FactId("a")
    others = tuple(FactId(str(i)) for i in range(6))
    ranking = rrf_scores(
        semantic_ids=(first, *others[1:], second),
        lexical_ids=(others[0], second, *others[1:5], first),
        graph_ids=(second, first),
        rank_constant=60,
    )
    assert [fact_id for fact_id, _ in ranking[:2]] == [first, second]
    assert ranking[0][1] == ranking[1][1]

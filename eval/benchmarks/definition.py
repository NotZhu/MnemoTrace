"""定义各基准向评测流程提供的加载、判分和汇总规则。"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..contracts import (
    BackendName,
    Case,
    ContextEvidence,
    Evidence,
    Retrieval,
    Session,
    Turn,
)
from ..tokenizer import TextTokenizer
from ._upstream import DatasetContents
from .verdict import ChoiceVerdict, JudgeVerdict


@dataclass(frozen=True, slots=True)
class RetrievalRanking:
    """记录基准的排名截断点和对应的计算规则。"""

    cutoffs: tuple[int, ...]
    score: Callable[[set[str], tuple[Evidence, ...], tuple[int, ...]], dict[str, float]]


@dataclass(frozen=True, slots=True)
class BenchmarkDefinition:
    """描述一个基准的可执行协议及其可选指标。"""

    load: Callable[[dict[str, Path]], DatasetContents]
    verdict: JudgeVerdict | ChoiceVerdict
    ranking: RetrievalRanking | None = None
    bm25_candidates: (
        Callable[[TextTokenizer, tuple[Session, ...]], tuple[Evidence, ...]] | None
    ) = None
    include_abstentions_in_accuracy: bool = True
    context_evidence: (
        Callable[[Case, Retrieval, str, bool], ContextEvidence | None] | None
    ) = None
    group_details: (
        Callable[[dict[str, list[bool]], list[ContextEvidence], int], dict[str, object]]
        | None
    ) = None
    run_details: Callable[[tuple[Case, ...], set[str]], dict[str, object]] | None = None

    @property
    def requires_judge(self) -> bool:
        """判断基准是否需要调用裁判模型。"""
        return isinstance(self.verdict, JudgeVerdict)

    def ranking_budget_error(
        self, backends: tuple[BackendName, ...], top_k: int
    ) -> str | None:
        """检查主动配置的候选上限是否覆盖基准的全部截断点。"""
        if self.ranking is None or not {"mnemotrace", "bm25"}.intersection(backends):
            return None
        minimum = max(self.ranking.cutoffs)
        if top_k < minimum:
            return f"检索排名指标要求 top_k 至少为 {minimum}，当前为 {top_k}"
        return None

    def retrieval_metrics(
        self, case: Case, retrieved: Retrieval
    ) -> dict[str, float] | None:
        """用基准的排名单位对可核验的有序来源评分。"""
        ranking = self.ranking
        if ranking is None or not (
            retrieved.is_ranked
            and retrieved.sources_mappable
            and case.reference.has_retrieval_labels
        ):
            return None
        return ranking.score(
            set(case.reference.evidence), retrieved.evidence, ranking.cutoffs
        )


def turn_prefix(turn: Turn) -> str:
    """为原文候选标注说话人。"""
    return f"{turn.speaker or turn.role}: "


def session_candidates(history: tuple[Session, ...]) -> tuple[Evidence, ...]:
    """以完整会话为候选，保留原始顺序和来源。"""
    candidates = []
    for session in history:
        date = f"[{session.event_time}]\n" if session.event_time else ""
        candidates.append(
            Evidence(
                text=date
                + "\n".join(turn_prefix(turn) + turn.text for turn in session.turns),
                session_ids=(session.id,),
                turn_ids=tuple(turn.id for turn in session.turns),
            )
        )
    return tuple(candidates)

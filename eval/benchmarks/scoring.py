"""在运行和报告重算中使用同一套基准评分规则。"""

from enum import Enum, auto

from ..contracts import (
    Answer,
    Benchmark,
    Case,
    Completion,
    EvaluationError,
    Retrieval,
    Score,
)
from .registry import benchmark_definition
from .verdict import ChoiceVerdict, JudgeVerdict


class _Uncomputed(Enum):
    RETRIEVAL_METRICS = auto()


def judge_prompt(benchmark: Benchmark, case: Case, hypothesis: str) -> str:
    """生成对应基准的裁判提示，包含参考答案。

    Raises:
        EvaluationError: 基准使用选项字母判分。
    """
    verdict = benchmark_definition(benchmark).verdict
    if isinstance(verdict, JudgeVerdict):
        return verdict.prompt(case, hypothesis)
    raise EvaluationError("该基准使用选项字母判分，无裁判提示")


def score_answer(
    benchmark: Benchmark,
    case: Case,
    retrieved: Retrieval,
    answer: Answer,
    *,
    judge: Completion | None,
    full: bool = False,
    retrieval_metrics: dict[str, float]
    | None
    | _Uncomputed = _Uncomputed.RETRIEVAL_METRICS,
) -> Score:
    """用阶段记录计算逐题分数，可复用从本题召回记录计算的检索指标。"""
    definition = benchmark_definition(benchmark)
    verdict = definition.verdict
    prompt = None
    hypothesis = answer.completion.text
    if isinstance(verdict, ChoiceVerdict):
        correct = verdict.score(case, hypothesis)
    else:
        if judge is None:
            raise EvaluationError("缺少裁判原始输出")
        judgment = judge.text.strip().lower().removesuffix(".")
        if judgment not in {"yes", "no"}:
            raise EvaluationError("裁判未返回有效的 yes/no", raw=judge.raw)
        correct = judgment == "yes"
        prompt = verdict.prompt(case, hypothesis)
    context_evidence = definition.context_evidence
    if isinstance(retrieval_metrics, _Uncomputed):
        retrieval_metrics = definition.retrieval_metrics(case, retrieved)
    return Score(
        correct=correct,
        category=case.reference.category,
        abstention=case.reference.abstention,
        retrieval=retrieval_metrics,
        context_evidence=context_evidence(case, retrieved, answer.context, full)
        if context_evidence is not None
        else None,
        judge_prompt=prompt,
        judge=judge,
    )

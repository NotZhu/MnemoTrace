"""在运行和报告重算中使用同一套基准评分规则。"""

from ..contracts import (
    Benchmark,
    Case,
    Completion,
    EvaluationError,
    Score,
)
from .registry import benchmark_definition
from .verdict import ChoiceVerdict, JudgeVerdict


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
    hypothesis: str,
    *,
    judge: Completion | None,
) -> Score:
    """按基准规则从实际回答或裁判响应得出判定。"""
    verdict = benchmark_definition(benchmark).verdict
    if isinstance(verdict, ChoiceVerdict):
        if judge is not None:
            raise EvaluationError("选项判分基准不应有裁判响应")
        return Score(correct=verdict.score(case, hypothesis))
    if judge is None:
        raise EvaluationError("缺少裁判原始输出")
    judgment = judge.text.strip().lower().removesuffix(".")
    if judgment not in {"yes", "no"}:
        raise EvaluationError("裁判未返回有效的 yes/no", raw=judge.raw)
    return Score(correct=judgment == "yes", judge=judge)

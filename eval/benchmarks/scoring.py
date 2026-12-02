"""在运行和报告重算中使用同一套基准评分规则。"""

from ..contracts import Answer, Benchmark, Case, Completion, Retrieval, Score
from ..http import EvaluationError
from . import locomo, longmemeval, personamem_v2

PROTOCOL_VERSION = "mnemotrace-eval-5"


def judge_prompt(benchmark: Benchmark, case: Case, hypothesis: str) -> str:
    """生成裁判提示，包含参考答案但不暴露系统名称。"""
    if benchmark == "longmemeval-s":
        return longmemeval.judge_prompt(case, hypothesis)
    return locomo.judge_prompt(case, hypothesis)


def retrieval_metrics(
    benchmark: Benchmark, case: Case, retrieved: Retrieval
) -> dict[str, float] | None:
    """将可映射的原始候选交给基准的证据评分规则。"""
    if not retrieved.provenance or not case.reference.has_retrieval_labels:
        return None
    gold = set(case.reference.evidence)
    if benchmark == "longmemeval-s":
        return longmemeval.retrieval_metrics(gold, retrieved.evidence)
    if benchmark == "locomo":
        return locomo.retrieval_metrics(gold, retrieved.evidence)
    return None


def score_answer(
    benchmark: Benchmark,
    case: Case,
    retrieved: Retrieval,
    answer: Answer,
    *,
    judge: Completion | None,
    full: bool = False,
) -> Score:
    """仅用持久化的答案和裁判输出重算逐题分数。"""
    prompt = None
    hypothesis = answer.completion.text
    if benchmark == "personamem-v2":
        correct = personamem_v2.score_choice(case, hypothesis)
    else:
        if judge is None:
            raise EvaluationError("缺少裁判原始输出")
        verdict = judge.text.strip().lower().rstrip(".")
        if verdict not in {"yes", "no"}:
            raise EvaluationError("裁判未返回有效的 yes/no", raw=judge.raw)
        correct = verdict == "yes"
        prompt = judge_prompt(benchmark, case, hypothesis)
    return Score(
        correct=correct,
        category=case.reference.category,
        abstention=case.reference.abstention,
        retrieval=retrieval_metrics(benchmark, case, retrieved),
        context_evidence=longmemeval.context_evidence(
            case, retrieved, answer.context, full=full
        )
        if benchmark == "longmemeval-s"
        else None,
        judge_prompt=prompt,
        judge=judge,
    )

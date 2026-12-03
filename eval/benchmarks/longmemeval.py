"""LongMemEval-S 的数据、上游裁判提示与会话证据评分。"""

import json
import math
from functools import cache
from pathlib import Path
from statistics import fmean

from pydantic import JsonValue, TypeAdapter

from ..contracts import (
    EVIDENCE_SEPARATOR,
    Case,
    ContextEvidence,
    EvaluationError,
    Evidence,
    Query,
    Reference,
    Retrieval,
    Session,
    Turn,
)
from ._upstream import DatasetContents, TextTurn, Upstream, utc
from .definition import BenchmarkDefinition, RetrievalRanking
from .verdict import JudgeVerdict

_JUDGE_TEMPLATES = Path(__file__).with_name("longmemeval-judge.json")
REFERENCE_JUDGE = "gpt-4o-2024-08-06"

CATEGORIES = frozenset(
    {
        "single-session-user",
        "single-session-assistant",
        "single-session-preference",
        "multi-session",
        "knowledge-update",
        "temporal-reasoning",
    }
)


class _LongMemEval(Upstream):
    question_id: str
    question_type: str
    question: str
    answer: JsonValue
    question_date: str
    haystack_session_ids: list[str]
    haystack_dates: list[str]
    haystack_sessions: list[list[TextTurn]]
    answer_session_ids: list[str]


def load(paths: dict[str, Path]) -> DatasetContents:
    """解析锁定的 LongMemEval-S 文件并核对弃答题数量。"""
    path = paths["longmemeval_s_cleaned.json"]
    rows = TypeAdapter(list[_LongMemEval]).validate_json(path.read_bytes())
    histories = {}
    cases = []
    for row in rows:
        if row.question_type not in CATEGORIES:
            raise ValueError("LongMemEval 包含未知题型")
        dates = [utc(date) for date in row.haystack_dates]
        abstention = row.question_id.endswith("_abs")
        if not abstention and (
            not row.answer_session_ids
            or not set(row.answer_session_ids).issubset(row.haystack_session_ids)
        ):
            raise ValueError("LongMemEval 缺少可映射的证据会话")
        sessions = []
        for index, (session_id, date, messages) in enumerate(
            zip(row.haystack_session_ids, dates, row.haystack_sessions, strict=True)
        ):
            turns = tuple(
                Turn(f"{session_id}:{index}:{i}", message.role, message.content, date)
                for i, message in enumerate(messages)
            )
            sessions.append(Session(session_id, turns, date))
        # cleaned 发布仍有乱序会话，相同时间保留文件中的顺序。
        histories[row.question_id] = tuple(
            sorted(sessions, key=lambda session: session.event_time or "")
        )
        cases.append(
            Case(
                row.question_id,
                row.question_id,
                Query(row.question, utc(row.question_date)),
                Reference(
                    row.question_type,
                    str(row.answer),
                    tuple(row.answer_session_ids),
                    abstention,
                ),
            )
        )
    if sum(case.reference.abstention for case in cases) != 30:
        raise ValueError("LongMemEval 弃答题数量不符合发布协议")
    return cases, histories


@cache
def _official_templates() -> dict[str, str]:
    """返回与上游 MIT 许可官方评分器一致的提示。"""
    obj = json.loads(_JUDGE_TEMPLATES.read_text(encoding="utf-8"))
    return TypeAdapter(dict[str, str]).validate_python(obj["templates"])


def judge_prompt(case: Case, hypothesis: str) -> str:
    """选择与题型或弃答标注对应的上游裁判模板。"""
    ref = case.reference
    templates = _official_templates()
    key = "abstention" if ref.abstention else ref.category
    return templates.get(key, templates["general"]).format(
        case.query.text, ref.answer, hypothesis
    )


def retrieval_metrics(
    gold: set[str], evidence: tuple[Evidence, ...], cutoffs: tuple[int, ...]
) -> dict[str, float]:
    """按原始会话的首次命中次序计算检索指标。"""
    ranked = list(dict.fromkeys(sid for item in evidence for sid in item.session_ids))
    scores = {}
    for k in cutoffs:
        hits = [item in gold for item in ranked[:k]]
        scores[f"recall_any@{k}"] = float(any(hits))
        scores[f"recall_all@{k}"] = float(gold.issubset(ranked[:k]))
        # 上游 LongMemEval 的 DCG 第二个位置仍使用 log2(2)。
        gain = sum(1 / math.log2(max(2, i + 1)) for i, hit in enumerate(hits) if hit)
        ideal = sum(1 / math.log2(max(2, i + 1)) for i in range(min(len(gold), k)))
        scores[f"ndcg_any@{k}"] = gain / ideal
    return scores


def context_evidence(
    case: Case, retrieved: Retrieval, context: str, full: bool
) -> ContextEvidence | None:
    """核对回答实际使用的文本覆盖了哪些原始会话。"""
    if not (case.reference.has_retrieval_labels and retrieved.sources_mappable):
        return None
    gold = set(case.reference.evidence)

    packed = EVIDENCE_SEPARATOR.join(item.text for item in retrieved.evidence)
    if not packed.startswith(context) or (full and context != packed):
        raise EvaluationError("回答上下文与原始候选顺序不一致")

    covered: set[str] = set()
    partial: set[str] = set()
    start = 0
    limit = len(context)
    for item in retrieved.evidence:
        if start >= limit:
            break
        end = start + len(item.text)
        if end > limit:
            # 部分候选可能只保留了会话开头，无法确认与问题相关的内容仍在。
            if context[start:limit].strip():
                partial = gold.intersection(item.session_ids)
            break
        if item.text.strip():
            covered.update(gold.intersection(item.session_ids))
        start = end + len(EVIDENCE_SEPARATOR)
    return ContextEvidence(
        gold_session_count=len(gold),
        covered_session_ids=tuple(sorted(covered)),
        partial_session_ids=tuple(sorted(partial - covered)),
    )


def task_averaged_accuracy(categories: dict[str, list[bool]]) -> float | None:
    """计算六类题型的等权平均正确率。"""
    if not CATEGORIES.issubset(categories):
        return None
    return fmean(fmean(categories[category]) for category in sorted(CATEGORIES))


def summarize_context_evidence(
    coverage: list[ContextEvidence], eligible: int
) -> dict[str, int | float | None]:
    """在所有适用题目都可核对时汇总上下文证据覆盖率。"""
    complete = bool(coverage) and len(coverage) == eligible
    fractions = [
        len(item.covered_session_ids) / item.gold_session_count for item in coverage
    ]
    return {
        "eligible_questions": eligible,
        "mapped_questions": len(coverage),
        "any_complete_rate": fmean(value > 0 for value in fractions)
        if complete
        else None,
        "all_complete_rate": fmean(value == 1 for value in fractions)
        if complete
        else None,
        "mean_gold_session_coverage": fmean(fractions) if complete else None,
        "partially_covered_questions": sum(
            bool(item.partial_session_ids) for item in coverage
        )
        if complete
        else None,
    }


def _group_details(
    categories: dict[str, list[bool]], coverage: list[ContextEvidence], eligible: int
) -> dict[str, object]:
    return {
        "task_averaged_accuracy": task_averaged_accuracy(categories),
        "context_evidence_coverage": summarize_context_evidence(coverage, eligible),
    }


def _run_details(_cases: tuple[Case, ...], judge_models: set[str]) -> dict[str, object]:
    return {
        "longmemeval_judge": {
            "template": "upstream",
            "reference_model": REFERENCE_JUDGE,
            "uses_reference_model": judge_models == {REFERENCE_JUDGE},
        }
    }


DEFINITION = BenchmarkDefinition(
    load=load,
    verdict=JudgeVerdict(judge_prompt),
    ranking=RetrievalRanking((5, 10), retrieval_metrics),
    context_evidence=context_evidence,
    group_details=_group_details,
    run_details=_run_details,
)

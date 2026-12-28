"""LoCoMo 的对话加载、原文证据映射和问答评分规则。"""

import math
import re
from pathlib import Path
from typing import Literal

from pydantic import JsonValue, TypeAdapter

from ..contracts import Case, Evidence, Query, Reference, Session, Turn
from ._upstream import DatasetContents, Upstream, utc
from .definition import BenchmarkDefinition, RetrievalRanking
from .verdict import JudgeVerdict

_CATEGORIES = {
    1: "multi-hop",
    2: "temporal",
    3: "open-domain",
    4: "single-hop",
    5: "adversarial",
}


class _LoCoMoTurn(Upstream):
    speaker: str
    dia_id: str
    text: str
    blip_caption: str | None = None


class _LoCoMoQuestion(Upstream):
    question: str
    answer: str | None = None
    evidence: list[str]
    category: Literal[1, 2, 3, 4, 5]


class _LoCoMo(Upstream):
    sample_id: str
    conversation: dict[str, JsonValue]
    qa: list[_LoCoMoQuestion]


def _locomo_sessions(row: _LoCoMo) -> tuple[Session, ...]:
    conversation = row.conversation
    speaker_a, speaker_b = conversation["speaker_a"], conversation["speaker_b"]
    if (
        not isinstance(speaker_a, str)
        or not isinstance(speaker_b, str)
        or speaker_a == speaker_b
    ):
        raise ValueError("LoCoMo 说话人字段无效")
    numbers = sorted(
        int(key[8:]) for key in conversation if re.fullmatch(r"session_\d+", key)
    )
    turns_type = TypeAdapter(list[_LoCoMoTurn])
    date_type = TypeAdapter(str)
    sessions = []
    for number in numbers:
        key = f"session_{number}"
        date = utc(date_type.validate_python(conversation[f"{key}_date_time"]))
        turns = []
        for turn in turns_type.validate_python(conversation[key]):
            if turn.speaker not in {speaker_a, speaker_b}:
                raise ValueError("LoCoMo 有未知说话人")
            text = turn.text
            if turn.blip_caption:
                text += f"\n[Image caption: {turn.blip_caption}]"
            turns.append(
                Turn(
                    turn.dia_id,
                    "user" if turn.speaker == speaker_a else "assistant",
                    text,
                    date,
                    turn.speaker,
                )
            )
        sessions.append(Session(f"D{number}", tuple(turns), date))
    return tuple(sessions)


def _locomo_evidence(
    labels: list[str], turn_ids: set[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    evidence: list[str] = []
    unmapped: list[str] = []
    for label in labels:
        ids = [part.strip() for part in re.split(r"[;,]", label) if part.strip()]
        if not ids or any(turn_id not in turn_ids for turn_id in ids):
            unmapped.append(label)
        evidence.extend(turn_id for turn_id in ids if turn_id in turn_ids)
    return tuple(dict.fromkeys(evidence)), tuple(dict.fromkeys(unmapped))


def parse(path: Path) -> DatasetContents:
    """解析 LoCoMo 原始对话及逐题证据标注。"""
    rows = TypeAdapter(list[_LoCoMo]).validate_json(path.read_bytes())
    histories = {}
    cases = []
    for row in rows:
        sessions = _locomo_sessions(row)
        if not sessions:
            raise ValueError("LoCoMo 缺少会话，无法确定查询时间")
        histories[row.sample_id] = sessions
        turn_ids = {turn.id for session in sessions for turn in session.turns}
        for index, qa in enumerate(row.qa):
            if qa.category != 5 and qa.answer is None:
                raise ValueError("LoCoMo 可答题缺少答案")
            evidence, unmapped = _locomo_evidence(qa.evidence, turn_ids)
            cases.append(
                Case(
                    f"{row.sample_id}:{index:04d}",
                    row.sample_id,
                    Query(qa.question, sessions[-1].event_time),
                    Reference(
                        _CATEGORIES[qa.category],
                        qa.answer or "",
                        evidence,
                        qa.category == 5,
                        unmapped_evidence=unmapped,
                    ),
                )
            )
    return cases, histories


def load(paths: dict[str, Path]) -> DatasetContents:
    """加载完整发布并核对会话与对抗题数量。"""
    cases, histories = parse(paths["locomo10.json"])
    if len(histories) != 10 or sum(case.reference.abstention for case in cases) != 446:
        raise ValueError("LoCoMo 会话或对抗题数量不符合发布协议")
    return cases, histories


def judge_prompt(case: Case, hypothesis: str) -> str:
    """生成 LoCoMo 的语义判分或弃答提示。"""
    ref = case.reference
    instruction = (
        "Was the question correctly identified as unanswerable from the conversation?"
        if ref.abstention
        else "Does the response express the same answer as the reference? Accept equivalent wording, "
        "but require all essential details and reject contradictions."
    )
    return (
        f"{instruction} Evaluate the quoted data below and respond with yes or no only.\n\n"
        f"Question: {case.query.text}\nReference: {ref.answer}\nResponse: {hypothesis}"
    )


def retrieval_metrics(
    gold: set[str], evidence: tuple[Evidence, ...], cutoffs: tuple[int, ...]
) -> dict[str, float]:
    """按候选排名计算原始发言的覆盖。"""
    covered = [gold.intersection(candidate.turn_ids) for candidate in evidence]
    relevant = sum(bool(ids) for ids in covered)
    scores = {}
    for k in cutoffs:
        top = set().union(*covered[:k])
        scores[f"recall_any@{k}"] = float(bool(top))
        scores[f"recall_all@{k}"] = float(gold.issubset(top))
        gain = sum(1 / math.log2(i + 2) for i, ids in enumerate(covered[:k]) if ids)
        ideal = sum(1 / math.log2(i + 2) for i in range(min(k, relevant)))
        scores[f"ndcg_any@{k}"] = gain / ideal if ideal else 0.0
    return scores


def _run_details(cases: tuple[Case, ...], _judge_models: set[str]) -> dict[str, object]:
    return {
        "unmapped_evidence": [
            {"question_id": case.id, "labels": case.reference.unmapped_evidence}
            for case in cases
            if case.reference.unmapped_evidence
        ]
    }


DEFINITION = BenchmarkDefinition(
    load=load,
    verdict=JudgeVerdict(judge_prompt),
    ranking=RetrievalRanking((5, 10), retrieval_metrics),
    include_abstentions_in_accuracy=False,
    run_details=_run_details,
)

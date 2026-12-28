"""用合成数据验证公开发布协议、输入校验和可复算评分。"""

import csv
import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Self

import pytest
from pydantic import TypeAdapter

from eval.benchmarks import _upstream, data, locomo, longmemeval, registry
from eval.benchmarks.registry import benchmark_definition
from eval.benchmarks.scoring import judge_prompt, score_answer
from eval.contracts import (
    Benchmark,
    Case,
    Completion,
    EvaluationError,
    Evidence,
    Query,
    Reference,
    Retrieval,
)


def _put(path: Path, value: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value).encode()
    path.write_bytes(payload)
    return sha256(payload).hexdigest()


def test_benchmark_ids_match_registry_and_data_lock() -> None:
    declared = set(TypeAdapter(Benchmark).json_schema()["enum"])
    locked = json.loads(data._RELEASES.read_text(encoding="utf-8"))

    assert declared == registry._BENCHMARKS.keys()
    assert declared == locked.keys()


def test_load_dataset_reports_missing_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "dataset-lock.json"
    _put(lock, {})
    monkeypatch.setattr(data, "_RELEASES", lock)

    with pytest.raises(EvaluationError, match="基准 locomo 缺少数据锁登记"):
        data.load_dataset("locomo", tmp_path)


@pytest.mark.parametrize("benchmark", ["longmemeval-s", "locomo"])
@pytest.mark.parametrize(
    ("verdict", "correct"),
    [(" YES.\n", True), ("no", False), ("yes...", None), ("no..", None)],
)
def test_judge_verdict_allows_at_most_one_period(
    benchmark: Benchmark, verdict: str, correct: bool | None
) -> None:
    case = Case("q", "h", Query("Where?"), Reference("multi-session", "park"))
    judge = Completion(text=verdict, model="judge")
    if correct is None:
        with pytest.raises(EvaluationError, match="裁判未返回有效的 yes/no"):
            score_answer(benchmark, case, "park", judge=judge)
        return
    assert score_answer(benchmark, case, "park", judge=judge).correct is correct


def test_locomo_recall_cuts_at_candidate_rank() -> None:
    """长会话的后段证据仍属于该候选，排名第 11 的候选不进入前 10。"""
    ranked = Retrieval(
        evidence=(
            Evidence(
                text="long session", turn_ids=tuple(f"D1:{i}" for i in range(1, 13))
            ),
            *(Evidence(text="filler", turn_ids=(f"D{i}:1",)) for i in range(2, 11)),
            Evidence(text="outside top ten", turn_ids=("D11:1",)),
        ),
        is_ranked=True,
        sources_mappable=True,
    )
    case = Case("q", "h", Query("question"), Reference("1", "answer", ("D1:12",)))
    locomo_rules = benchmark_definition("locomo")
    scores = locomo_rules.retrieval_metrics(case, ranked)
    assert scores is not None
    assert scores["recall_all@10"] == scores["recall_any@10"] == 1.0
    assert scores["ndcg_any@10"] == 1.0
    case = Case(
        "q", "h", Query("question"), Reference("1", "answer", ("D1:12", "D11:1"))
    )
    scores = locomo_rules.retrieval_metrics(case, ranked)
    assert scores is not None
    assert scores["recall_any@10"] == 1.0 and scores["recall_all@10"] == 0.0


def test_longmemeval_locked_ids_and_scoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整清单含弃答题，写入历史和查询不含评分标注。"""
    row = {
        "question_id": "q00",
        "question_type": "multi-session",
        "question": "Where?",
        "answer": "gold-answer",
        "question_date": "2024/01/03 (Wed) 11:00",
        "haystack_session_ids": ["s2", "s1"],
        "haystack_dates": ["2024/01/02 (Tue) 11:00", "2024/01/01 (Mon) 11:00"],
        "haystack_sessions": [
            [{"role": "user", "content": "first turn", "has_answer": True}],
            [{"role": "assistant", "content": "second turn"}],
        ],
        "answer_session_ids": ["s2"],
    }
    rows = [
        {**row, "question_id": f"q{i:03}" + ("_abs" if i >= 470 else "")}
        for i in range(500)
    ]
    name = "longmemeval_s_cleaned.json"
    digest = _put(tmp_path / name, rows)
    lock = tmp_path / "lock.json"
    _put(
        lock,
        {
            "longmemeval-s": {
                "revision": "fixture",
                "question_count": 500,
                "files": {name: digest},
            }
        },
    )
    monkeypatch.setattr(data, "_RELEASES", lock)
    loaded = data.load_dataset("longmemeval-s", tmp_path)
    assert len(loaded.cases) == 500
    assert sum(case.reference.abstention for case in loaded.cases) == 30
    first, last = loaded.select(("q499_abs", "q000"))
    assert first.query.text == "Where?"
    assert [session.id for session in loaded.histories[first.history_id]] == [
        "s1",
        "s2",
    ]
    assert (
        loaded.histories[first.history_id][0].turns[0].sent_at
        == "2024-01-01T11:00:00+00:00"
    )
    assert "gold-answer" not in repr(first.query)
    assert "has_answer" not in repr(loaded.histories[first.history_id])
    retrieved = Retrieval(
        evidence=(
            Evidence(text="distractor", session_ids=("s1",)),
            Evidence(text="evidence", session_ids=("s2",)),
        ),
        is_ranked=True,
        sources_mappable=True,
    )
    verdict = Completion(text="no", model="judge")
    score = score_answer("longmemeval-s", first, "wrong", judge=verdict)
    assert not score.correct and score.judge == verdict
    definition = benchmark_definition("longmemeval-s")
    ranking = definition.retrieval_metrics(first, retrieved)
    assert ranking is not None
    assert ranking["recall_all@5"] == 1
    assert ranking["ndcg_any@5"] == 1
    assert "gold-answer" in judge_prompt("longmemeval-s", first, "wrong")
    assert definition.retrieval_metrics(last, retrieved) is None
    assert last.reference.abstention
    (tmp_path / name).write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="校验和"):
        data.load_dataset("longmemeval-s", tmp_path)


def test_longmemeval_full_context_requires_mappable_sources() -> None:
    case = Case("q", "h", Query("Where?"), Reference("multi-session", "park", ("s1",)))
    retrieved = Retrieval(
        evidence=(Evidence(text="park", session_ids=("s1",)),),
        is_ranked=False,
        sources_mappable=False,
    )
    assert longmemeval.context_evidence(case, retrieved) is None


def test_locomo_keeps_dialog_order_and_adversarial_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保留说话人、图注、原始对话 ID 和无答案的对抗题。"""

    class NonEnglishDateTime(datetime):
        @classmethod
        def strptime(cls, date_string: str, format: str) -> Self:
            if "%B" in format or "%p" in format:
                raise ValueError("合成区域设置不识别英文月份或 AM/PM")
            return super().strptime(date_string, format)

    monkeypatch.setattr(_upstream, "datetime", NonEnglishDateTime)
    path = tmp_path / "locomo10.json"
    _put(
        path,
        [
            {
                "sample_id": "dialogue",
                "conversation": {
                    "speaker_a": "A",
                    "speaker_b": "B",
                    "session_2_date_time": "12:15 AM on 9 May, 2023",
                    "session_2": [{"speaker": "B", "dia_id": "D2:1", "text": "seen"}],
                    "session_1_date_time": "12:15 pm on 8 May, 2023",
                    "session_1": [
                        {
                            "speaker": "A",
                            "dia_id": "D1:1",
                            "text": "photo",
                            "blip_caption": "park",
                        }
                    ],
                },
                "qa": [
                    {
                        "question": "Where?",
                        "answer": "park",
                        "category": 4,
                        "evidence": ["D1:1; D2:1", "D1:1"],
                    },
                    {
                        "question": "Missing evidence?",
                        "answer": "park",
                        "category": 4,
                        "evidence": ["D1:1; D2:9"],
                    },
                    {"question": "Which year?", "category": 5, "evidence": []},
                ],
            }
        ],
    )
    cases, histories = locomo.parse(path)
    sessions = histories["dialogue"]
    assert [session.id for session in sessions] == ["D1", "D2"]
    assert [session.event_time for session in sessions] == [
        "2023-05-08T12:15:00+00:00",
        "2023-05-09T00:15:00+00:00",
    ]
    assert all(session.turns[0].sent_at == session.event_time for session in sessions)
    assert sessions[0].turns[0].text == "photo\n[Image caption: park]"
    assert sessions[1].turns[0].role == "assistant"
    assert all(case.query.event_time == sessions[-1].event_time for case in cases)
    assert cases[0].reference.category == "single-hop" and cases[2].reference.abstention
    assert cases[0].reference.evidence == ("D1:1", "D2:1")
    assert cases[1].reference.unmapped_evidence == ("D1:1; D2:9",)
    retrieved = Retrieval(
        evidence=(Evidence(text="park", turn_ids=("D1:1", "D2:1")),),
        is_ranked=True,
        sources_mappable=True,
    )
    locomo_rules = benchmark_definition("locomo")
    scores = locomo_rules.retrieval_metrics(cases[0], retrieved)
    assert scores is not None and scores["recall_all@10"] == 1.0
    assert locomo_rules.retrieval_metrics(cases[1], retrieved) is None
    assert judge_prompt("locomo", cases[0], "park") == locomo.judge_prompt(
        cases[0], "park"
    )


@pytest.mark.parametrize(
    "value",
    [
        "0:15 AM on 9 May, 2023",
        "12:60 PM on 9 May, 2023",
        "12:15 PM on 29 February, 2023",
    ],
)
def test_locomo_rejects_impossible_dates(value: str) -> None:
    with pytest.raises(ValueError):
        _upstream.utc(value)


def test_personamem_public_csv_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """加载 Python 字面量查询、系统历史和确定性选项。"""
    csv_path = "benchmark/text/benchmark.csv"
    history_path = "data/chat_history_32k/history.json"
    file = tmp_path / csv_path
    file.parent.mkdir(parents=True)
    record = {
        "chat_history_32k_link": "https://public.example/history.json",
        "user_query": "{'role': 'user', 'content': 'What is relevant?'}",
        "correct_answer": "choice gold",
        "incorrect_answers": '["one", "two", "three"]',
        "pref_type": "explicit",
    }
    with file.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(record))
        writer.writeheader()
        writer.writerow(record)
    history_hash = _put(
        tmp_path / history_path,
        {"chat_history": [{"role": "system", "content": "historic instruction"}]},
    )
    lock = tmp_path / "lock.json"
    _put(
        lock,
        {
            "personamem-v2": {
                "revision": "fixture",
                "question_count": 1,
                "files": {
                    csv_path: sha256(file.read_bytes()).hexdigest(),
                    history_path: history_hash,
                },
            },
        },
    )
    monkeypatch.setattr(data, "_RELEASES", lock)
    dataset = data.load_dataset("personamem-v2", tmp_path)
    case = dataset.cases[0]
    assert dataset.histories["history.json"][0].turns[0].role == "system"
    assert dataset == data.load_dataset("personamem-v2", tmp_path)
    choice = "ABCD"[case.query.choices.index("choice gold")]
    result = score_answer("personamem-v2", case, choice, judge=None)
    assert result.correct and result.judge is None
    with pytest.raises(EvaluationError, match="选项字母判分"):
        judge_prompt("personamem-v2", case, choice)
    with pytest.raises(ValueError, match="超出"):
        data.verified_files(
            tmp_path,
            data.Release(
                revision="fixture", question_count=1, files={"../outside": ""}
            ),
        )


def test_locomo_proxy_uses_session_number(tmp_path: Path) -> None:
    path = tmp_path / "sample.json"
    conversation: dict[str, object] = {"speaker_a": "A", "speaker_b": "B"}
    rows = [
        {
            "sample_id": "dialogue",
            "conversation": conversation,
            "qa": [{"question": "When?", "category": 5, "evidence": []}],
        }
    ]
    _put(path, rows)
    with pytest.raises(ValueError, match="缺少会话"):
        locomo.parse(path)
    for number, day in ((10, 8), (9, 9)):
        conversation[f"session_{number}"] = [
            {"speaker": "A", "dia_id": f"D{number}:1", "text": "ok"}
        ]
        conversation[f"session_{number}_date_time"] = f"12:15 pm on {day} May, 2023"
    _put(path, rows)
    cases, _ = locomo.parse(path)
    assert cases[0].query.event_time == "2023-05-08T12:15:00+00:00"

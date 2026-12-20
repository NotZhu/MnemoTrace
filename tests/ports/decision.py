"""以固定关系生成三问概率，供写入流程离线验证。"""

import re
from collections.abc import Callable, Mapping, Sequence
from typing import cast

from mnemotrace.application.fact_decision import Question


def text_pairs(
    state: Mapping[str, object], questions: Mapping[str, str]
) -> list[tuple[str, str]]:
    rows = cast(list[dict[str, str]], state["facts"])
    result = []
    for index in range(len(questions) // len(Question)):
        question = questions[Question.DUPLICATE.key(index)]
        left, right = re.findall(r"fact id (\d+)", question)
        result.append((rows[int(left) - 1]["text"], rows[int(right) - 1]["text"]))
    return result


def scores(verdicts: Sequence[str]) -> dict[str, float]:
    return {
        question.key(i): float(verdict == label)
        for i, verdict in enumerate(verdicts)
        for question, label in (
            (Question.DUPLICATE, "duplicate"),
            (Question.CONFLICT, "conflict"),
            (Question.AMBIGUITY, "unknown"),
        )
    }


class FakeDecision:
    def __init__(
        self, verdict: Callable[[str, str], str] = lambda left, right: "coexists"
    ) -> None:
        self.verdict = verdict
        self.batches: list[list[tuple[str, str]]] = []

    def fits(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> bool:
        return True

    async def decide(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> Mapping[str, float]:
        pairs = text_pairs(state, questions)
        self.batches.append(pairs)
        return scores([self.verdict(*pair) for pair in pairs])

"""PersonaMem v2 的历史加载、选项排序和选择题判分。"""

import ast
import csv
import re
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from ..contracts import Case, Query, Reference, Session, Turn
from ._upstream import DatasetContents, TextTurn, Upstream


class _PersonaHistory(Upstream):
    chat_history: list[TextTurn]


class _PersonaQuestion(Upstream):
    chat_history_32k_link: str
    user_query: str
    correct_answer: str
    incorrect_answers: str
    pref_type: str


def _choice_options(
    case_id: str, correct: str, incorrect: list[str]
) -> tuple[tuple[str, ...], str]:
    options = [correct, *incorrect]
    if (
        len(options) != 4
        or len(set(options)) != 4
        or not all(option.strip() for option in options)
    ):
        raise ValueError("PersonaMem 需要四个不同的非空选项")
    options.sort(key=lambda option: sha256(f"{case_id}\0{option}".encode()).digest())
    return tuple(options), "ABCD"[options.index(correct)]


def load(paths: dict[str, Path]) -> DatasetContents:
    """加载锁定 CSV 和原始历史，生成稳定的选项顺序。"""
    histories: dict[str, tuple[Session, ...]] = {}
    cases = []
    with paths["benchmark/text/benchmark.csv"].open(
        encoding="utf-8-sig", newline=""
    ) as file:
        for index, raw in enumerate(csv.DictReader(file)):
            row = _PersonaQuestion.model_validate(raw)
            filename = row.chat_history_32k_link.rsplit("/", 1)[-1]
            history_path = f"data/chat_history_32k/{filename}"
            if history_path not in paths:
                raise ValueError("PersonaMem 历史不在发布锁中")
            if filename not in histories:
                turns = _PersonaHistory.model_validate_json(
                    paths[history_path].read_bytes()
                )
                histories[filename] = (
                    Session(
                        filename,
                        tuple(
                            Turn(f"{filename}:{i}", turn.role, turn.content)
                            for i, turn in enumerate(turns.chat_history)
                        ),
                    ),
                )
            case_id = f"persona:{index:04d}"
            incorrect = TypeAdapter(list[str]).validate_json(row.incorrect_answers)
            options, gold = _choice_options(case_id, row.correct_answer, incorrect)
            # 发布版 CSV 使用 Python 字面量保存问题字段。
            query = TextTurn.model_validate(ast.literal_eval(row.user_query))
            cases.append(
                Case(
                    case_id,
                    filename,
                    Query(query.content, choices=options),
                    Reference(row.pref_type, row.correct_answer, correct_choice=gold),
                )
            )
    return cases, histories


def score_choice(case: Case, hypothesis: str) -> bool:
    """按原样保存的选项字母判断回答。"""
    choice = re.fullmatch(r"\s*([A-D])\.?\s*", hypothesis, re.IGNORECASE)
    return choice is not None and choice[1].upper() == case.reference.correct_choice

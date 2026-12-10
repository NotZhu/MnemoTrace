"""PersonaMem v2 的历史加载、候选切块和选择题判分。"""

import ast
import csv
import re
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from ..contracts import Case, EvaluationError, Evidence, Query, Reference, Session, Turn
from ..tokenizer import TextTokenizer, text_prefix
from ._upstream import DatasetContents, TextTurn, Upstream
from .definition import BenchmarkDefinition, turn_prefix
from .verdict import ChoiceVerdict

_BM25_CHUNK_TOKENS = 512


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


def _turn_fragments(turn: Turn, encoding: TextTokenizer) -> Iterator[str]:
    prefix = turn_prefix(turn)
    text = prefix + turn.text
    while True:
        tokens = encoding.encode(text)
        if len(tokens) <= _BM25_CHUNK_TOKENS:
            yield text
            return
        # 同一发言切开的后段仍须保留说话角色与同一个来源 ID。
        part = text_prefix(encoding, text, tokens, _BM25_CHUNK_TOKENS)
        if len(part) <= len(prefix):
            raise EvaluationError("PersonaMem v2 的 BM25 候选预算不足以切分发言")
        yield part
        text = prefix + text[len(part) :]


def _session_chunks(session: Session, encoding: TextTokenizer) -> Iterator[Evidence]:
    parts: list[str] = []
    turn_ids: list[str] = []

    def candidate() -> Evidence:
        return Evidence(
            text="\n".join(parts),
            session_ids=(session.id,),
            turn_ids=tuple(dict.fromkeys(turn_ids)),
        )

    for turn in session.turns:
        for text in _turn_fragments(turn, encoding):
            if (
                parts
                and len(encoding.encode("\n".join((*parts, text)))) > _BM25_CHUNK_TOKENS
            ):
                yield candidate()
                parts.clear()
                turn_ids.clear()
            parts.append(text)
            turn_ids.append(turn.id)
    if parts:
        yield candidate()


def _bm25_candidates(
    encoding: TextTokenizer, history: tuple[Session, ...]
) -> tuple[Evidence, ...]:
    return tuple(
        item for session in history for item in _session_chunks(session, encoding)
    )


DEFINITION = BenchmarkDefinition(
    load=load,
    verdict=ChoiceVerdict(score_choice),
    bm25_candidates=_bm25_candidates,
)

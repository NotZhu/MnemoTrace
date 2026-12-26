"""准备全文和原文 BM25 对照组的上下文。"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal

from . import tokenizer
from .benchmarks.definition import session_candidates
from .benchmarks.registry import benchmark_definition
from .config import Config
from .contracts import BackendName, Evidence, Query, Retrieval, Session

_WORD = re.compile(r"\w+")


@dataclass(frozen=True, slots=True)
class PreparedOriginalHistory:
    """保存原文候选和这份历史的 BM25 索引。"""

    evidence: tuple[Evidence, ...]
    index: _BM25 | None


class OriginalHistory:
    """提供完整原文或基于原文候选的 BM25 对照。"""

    def __init__(
        self,
        name: Literal["full-context", "bm25"],
        *,
        candidates: Callable[
            [tuple[Session, ...]], tuple[Evidence, ...]
        ] = session_candidates,
    ) -> None:
        self.name: BackendName = name
        self._candidates = candidates

    def prepare(self, history: tuple[Session, ...]) -> PreparedOriginalHistory:
        """按历史准备原文和可供多题共享的 BM25 索引。"""
        evidence = self._candidates(history)
        index = _BM25.build(evidence) if self.name == "bm25" else None
        return PreparedOriginalHistory(evidence=evidence, index=index)

    def retrieve(
        self, prepared: PreparedOriginalHistory, query: Query, top_k: int
    ) -> Retrieval:
        """返回全文或基于 BM25Okapi 的稳定排序。"""
        evidence = prepared.evidence
        if prepared.index is None:
            return Retrieval(evidence=evidence, is_ranked=False, sources_mappable=True)
        scores = prepared.index.scores(query.text)
        ranked = sorted(range(len(scores)), key=lambda index: (-scores[index], index))[
            :top_k
        ]
        return Retrieval(
            evidence=tuple(evidence[i] for i in ranked),
            is_ranked=True,
            sources_mappable=True,
            raw=[
                {
                    "session_id": evidence[i].session_ids[0],
                    "candidate_index": i,
                    "score": scores[i],
                }
                for i in ranked
            ],
        )


@dataclass(frozen=True, slots=True)
class _BM25:
    counts: tuple[Counter[str], ...]
    normalizers: tuple[float, ...]
    weights: dict[str, float]

    @classmethod
    def build(cls, evidence: tuple[Evidence, ...]) -> _BM25:
        counts = tuple(
            Counter(_WORD.findall(item.text.casefold())) for item in evidence
        )
        lengths = [sum(count.values()) for count in counts]
        average = sum(lengths) / len(lengths) if lengths else 0
        normalizers = tuple(
            1.5 * (0.25 + 0.75 * length / (average or 1)) for length in lengths
        )
        frequency = Counter(term for count in counts for term in count)
        # 与 BM25Okapi 的默认参数及负 IDF 修正一致。
        idf = {
            term: math.log(len(counts) - df + 0.5) - math.log(df + 0.5)
            for term, df in frequency.items()
        }
        floor = 0.25 * sum(idf.values()) / len(idf) if idf else 0.0
        weights = {
            term: (value if value >= 0 else floor) for term, value in idf.items()
        }
        return cls(counts, normalizers, weights)

    def scores(self, query: str) -> list[float]:
        terms = _WORD.findall(query.casefold())
        return [
            sum(
                self.weights[term] * count[term] * 2.5 / (count[term] + normalizer)
                for term in terms
                if term in count
            )
            for count, normalizer in zip(self.counts, self.normalizers, strict=True)
        ]


def build_original_backend(
    name: Literal["full-context", "bm25"], config: Config
) -> OriginalHistory:
    """装配原文对照组，按基准选择 BM25 候选切分方式。"""
    candidates = benchmark_definition(config.benchmark).bm25_candidates
    if name == "bm25" and candidates is not None:
        return OriginalHistory(
            name,
            candidates=partial(
                candidates, tokenizer.load_tokenizer(config.reader.tokenizer)
            ),
        )
    return OriginalHistory(name)

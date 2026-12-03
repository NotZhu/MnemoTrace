"""保存原文和远端对照组共用的逐题召回记录。"""

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from .contracts import (
    BackendName,
    Case,
    EvaluationError,
    ResourceId,
    Retrieval,
    Session,
)
from .results.artifacts import Store


@dataclass(frozen=True, slots=True)
class PendingHistory:
    """一份历史及本对照组尚未完成召回的题目。"""

    id: str
    sessions: tuple[Session, ...]
    cases: tuple[Case, ...]


def record_retrievals(
    store: Store,
    backend: BackendName,
    cases: tuple[Case, ...],
    recall: Callable[[str, int], Retrieval],
    *,
    space_id: ResourceId | None = None,
) -> None:
    """逐题请求召回，提交各自的结果、耗时和空间来源。"""
    top_k = store.manifest.config.top_k
    for case in cases:
        start = monotonic()
        try:
            retrieved = recall(case.query.text, top_k)
        except EvaluationError as exc:
            store.event(
                backend,
                case.id,
                "retrieve",
                "failed",
                {"error": str(exc), "raw": exc.raw},
            )
        else:
            store.put(
                backend,
                case.id,
                "retrieve",
                retrieved,
                monotonic() - start,
                space_id=space_id,
            )

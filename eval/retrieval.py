"""保存原文和远端对照组共用的逐题召回记录。"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from time import monotonic

from .contracts import (
    BackendName,
    Case,
    EvaluationError,
    Query,
    Retrieval,
    Session,
)
from .mnemotrace_contract import ResourceId
from .results.artifacts import Store
from .scheduling import EvaluationWork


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
    recall: Callable[[Query, int], Retrieval],
    *,
    work: EvaluationWork,
    space_id: ResourceId | None = None,
) -> None:
    """逐题提交召回结果，再交给答评消费者。"""
    top_k = store.manifest.config.top_k
    for case in cases:
        if work.stopped:
            return
        start = monotonic()
        try:
            retrieved = recall(case.query, top_k)
        except EvaluationError as exc:
            store.event(
                backend,
                case.id,
                "retrieve",
                "failed",
                {"error": str(exc), "raw": exc.raw},
            )
        else:
            work.submit_retrieval(
                backend,
                case,
                partial(
                    store.put,
                    backend,
                    case.id,
                    "retrieve",
                    retrieved,
                    monotonic() - start,
                    space_id=space_id,
                ),
            )

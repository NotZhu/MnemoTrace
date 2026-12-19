"""管理一次评测的 MnemoTrace 空间登记、保留和清理。"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from time import monotonic
from typing import Literal, Self

import httpx

from .contracts import Case, EvaluationError, scoped_name
from .mnemotrace import MnemoTrace, PreparedSpace
from .mnemotrace_contract import ResourceId
from .results.artifacts import IngestRecord, Store
from .retrieval import PendingHistory, record_retrievals
from .scheduling import EvaluationWork

_BACKEND: Literal["mnemotrace"] = "mnemotrace"


class RunSpaces:
    """绑定评测账号与本地登记，集中处理空间的状态转换。"""

    def __init__(self, store: Store, backend: MnemoTrace | None) -> None:
        if (
            backend is not None
            and backend.owner_id != store.manifest.mnemotrace_owner_id
        ):
            raise EvaluationError("当前 MnemoTrace 账号与原评测账号不一致")
        self._store = store
        self._backend = backend

    @classmethod
    def connect(
        cls, store: Store, client: httpx.Client, *, cleanup_only: bool = False
    ) -> Self:
        """需要远端操作时连接服务，并核对首次运行所用账号。"""
        config = store.manifest.config
        needs_cleanup = bool(store.active(include_retained=cleanup_only))
        needs_retrieval = (
            not cleanup_only
            and _BACKEND in config.backends
            and store.needs_stage(_BACKEND, "retrieve")
        )
        if needs_retrieval and store.manifest.keep_spaces:
            retained = store.retained_spaces()
            stages = store.stage_keys()
            if any(
                (_BACKEND, case.history_id) in retained
                and (_BACKEND, case.id, "retrieve") not in stages
                for case in store.questions()
            ):
                raise EvaluationError(
                    "缺少召回的历史仍有保留空间，请先执行 "
                    f'python -m eval cleanup --run-dir "{store.directory}" 再续跑'
                )
        if not needs_cleanup and not needs_retrieval:
            return cls(store, None)
        owner_id = store.manifest.mnemotrace_owner_id
        if owner_id is None:
            raise EvaluationError("远端空间登记缺少对应的 MnemoTrace 账号绑定")
        return cls(
            store, MnemoTrace.connect(client, config, expected_owner_id=owner_id)
        )

    @contextmanager
    def during_run(self) -> Iterator[None]:
        """运行前重试清理，结束或中断时回收仍未保留的空间。"""
        self.cleanup(include_retained=False)
        try:
            yield
        finally:
            self.cleanup(include_retained=False)

    def rewind_partial_histories(
        self,
        histories: Mapping[str, Sequence[Case]],
        stages: set[tuple[str, str, str]],
    ) -> set[tuple[str, str, str]]:
        """回退即将重建空间的部分历史，返回可用于调度的阶段键。"""
        if self._backend is None:
            return stages
        store = self._store
        active = store.active()
        rewind_ids: list[str] = []
        for history_id, cases in histories.items():
            if (_BACKEND, history_id) in active:
                continue
            recalled = sum((_BACKEND, case.id, "retrieve") in stages for case in cases)
            if 0 < recalled < len(cases):
                rewind_ids.extend(case.id for case in cases)
        if not rewind_ids:
            return stages
        store.rewind_questions(_BACKEND, rewind_ids)
        return store.stage_keys()

    def retrieve(
        self, histories: Iterable[PendingHistory], work: EvaluationWork
    ) -> None:
        """为待召回题目写入历史，保存结果后按策略回收空间。"""
        backend = self._backend
        if backend is None:
            raise EvaluationError("MnemoTrace 账号尚未核对")
        active = self._store.active()
        work.retrieve_histories(
            partial(self._retrieve_history, backend, history, work)
            for history in histories
            if (_BACKEND, history.id) not in active
        )

    def _retrieve_history(
        self,
        backend: MnemoTrace,
        history: PendingHistory,
        work: EvaluationWork,
    ) -> None:
        if work.stopped:
            return
        with self._prepare(backend, history, work) as space:
            if space is not None:
                record_retrievals(
                    self._store,
                    _BACKEND,
                    history.cases,
                    partial(backend.retrieve, space),
                    work=work,
                    space_id=space.space_id,
                )

    @contextmanager
    def _prepare(
        self,
        backend: MnemoTrace,
        history: PendingHistory,
        work: EvaluationWork,
    ) -> Iterator[PreparedSpace | None]:
        store = self._store
        scope = scoped_name(store.manifest.id, history.id)
        if work.stopped:
            yield None
            return
        store.acquire(_BACKEND, history.id, uncertain=True)
        try:
            start = monotonic()
            try:
                prepared = backend.ingest(
                    scope,
                    history.sessions,
                    on_created=partial(store.confirm_space, _BACKEND, history.id),
                    on_write=partial(store.event, _BACKEND, history.id, "ingest"),
                    stop_requested=lambda: work.stopped,
                )
            except EvaluationError as exc:
                self._failed(history.id, "ingest", exc)
                yield None
                return
            if prepared is None:
                yield None
                return
            store.record_ingest(
                _BACKEND,
                history.id,
                IngestRecord(
                    scope=scope,
                    seconds=monotonic() - start,
                    remote_id=prepared.space_id,
                    source_ids=prepared.source_ids,
                    receipts=prepared.receipts,
                ),
            )
            yield prepared
        finally:
            # 保留模式在运行结束时回收未完成写入的空间。
            if not store.manifest.keep_spaces:
                self._cleanup_histories(backend, {history.id: scope})

    def cleanup(
        self, *, confirm_uncertain: bool = False, include_retained: bool = True
    ) -> None:
        """按冻结的历史范围清理已登记的空间。"""
        store = self._store
        resources = sorted(store.active(include_retained=include_retained))
        if not resources:
            return
        histories = {case.history_id for case in store.questions()}
        if _BACKEND not in store.manifest.config.backends or any(
            name != _BACKEND or history_id not in histories
            for name, history_id in resources
        ):
            raise EvaluationError("资源登记超出冻结的运行范围")
        backend = self._backend
        if backend is None:
            raise EvaluationError("清理前须核对原评测账号")
        scopes = {
            history_id: scoped_name(store.manifest.id, history_id)
            for _, history_id in resources
        }
        if include_retained:
            store.request_cleanup(_BACKEND, scopes)
        self._cleanup_histories(backend, scopes, confirm_uncertain=confirm_uncertain)

    def _cleanup_histories(
        self,
        backend: MnemoTrace,
        scopes: dict[str, str],
        *,
        confirm_uncertain: bool = False,
    ) -> None:
        store = self._store
        registered = store.registered_spaces(_BACKEND, scopes)
        unknown = {
            history_id: scope
            for history_id, scope in scopes.items()
            if registered[history_id].space_id is None
        }
        matches: dict[str, list[ResourceId]] = {}
        if unknown:
            try:
                matches = backend.find_spaces(unknown.values())
            except EvaluationError as exc:
                for history_id in unknown:
                    self._failed(history_id, "cleanup", exc)

        for history_id, scope in scopes.items():
            resource = registered[history_id]
            space_id = resource.space_id
            if space_id is None:
                ids = matches.get(scope)
                if ids is None:
                    continue
                if len(ids) > 1:
                    self._failed(
                        history_id,
                        "cleanup",
                        EvaluationError("评测空间名称存在多个匹配"),
                    )
                    continue
                if ids:
                    space_id = ids[0]
                    store.confirm_space(_BACKEND, history_id, space_id)
                elif resource.uncertain and not confirm_uncertain:
                    store.event(
                        _BACKEND, history_id, "cleanup", "unconfirmed", {"scope": scope}
                    )
                    continue
            if space_id is not None:
                try:
                    backend.delete_space(space_id)
                except EvaluationError as exc:
                    self._failed(history_id, "cleanup", exc)
                    continue
            store.complete_cleanup(_BACKEND, history_id, scope)

    def _failed(
        self,
        history_id: str,
        stage: Literal["ingest", "cleanup"],
        error: EvaluationError,
    ) -> None:
        self._store.event(
            _BACKEND,
            history_id,
            stage,
            "failed",
            {"error": str(error), "raw": error.raw},
        )

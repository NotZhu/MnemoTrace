"""协调已授权评测的写入、召回、作答、评分和资源回收。"""

from collections import defaultdict
from collections.abc import Callable
from functools import partial
from time import monotonic
from typing import Literal

import httpx

from .backends import (
    MnemoTrace,
    OriginalHistory,
    Prepared,
    build_original_backend,
    scoped_name,
    validate_history,
)
from .benchmarks.data import Dataset, load_dataset
from .benchmarks.scoring import judge_prompt, score_answer
from .benchmarks.verdict import requires_judge
from .config import Config
from .contracts import (
    PROTOCOL_VERSION,
    Answer,
    BackendName,
    Case,
    Retrieval,
    Session,
    Stage,
)
from .http import Chat, EvaluationError, Http
from .reader import Reader
from .results.artifacts import IngestRecord, Manifest, SpaceResumeState, Store, run_id
from .results.provenance import code_fingerprint, source_commit


def reader_for(config: Config) -> Reader:
    """用配置的输出余量计算可供提示词使用的窗口。"""
    return Reader(
        config.tokenizer,
        config.evidence_tokens,
        config.reader_context_tokens - config.reader.max_output_tokens,
    )


def preflight(config: Config, dataset: Dataset, reader: Reader) -> tuple[Case, ...]:
    """验证选题、正文尺寸及回答请求的模型预算，不调用模型。"""
    selected = dataset.select(config.question_ids)
    include_full_context = "full-context" in config.backends
    original = OriginalHistory("full-context")
    previous = ""
    full_context = ""
    verified: set[str] = set()
    for case in selected:
        if "mnemotrace" in config.backends and len(case.query.text) > 4096:
            raise EvaluationError(f"题目 {case.id} 超出 MnemoTrace 查询字符上限")
        if case.history_id not in verified:
            try:
                validate_history(dataset.histories[case.history_id], config)
            except EvaluationError as error:
                raise EvaluationError(
                    f"历史 {case.history_id} 无法写入：{error}"
                ) from None
            verified.add(case.history_id)
        if include_full_context and case.history_id != previous:
            prepared = original.prepare(dataset.histories[case.history_id])
            full_context = reader.context(prepared.evidence, full=True)
            previous = case.history_id
        try:
            reader.prompt(case.query, full_context)
        except EvaluationError:
            request_name = "全文请求" if include_full_context else "基础回答提示"
            raise EvaluationError(
                f"题目 {case.id} 的{request_name}超出模型窗口"
            ) from None
    return selected


def make_manifest(
    config: Config,
    dataset: Dataset,
    cases: tuple[Case, ...],
    *,
    keep_spaces: bool = False,
    mnemotrace_owner_id: str | None = None,
) -> Manifest:
    """冻结本次运行的代码、输入和题目顺序。"""
    fingerprint = code_fingerprint()
    return Manifest(
        id=run_id(),
        config=config,
        dataset=dataset.release,
        protocol_version=PROTOCOL_VERSION,
        code_sha256=fingerprint,
        source_commit=source_commit(fingerprint),
        expected_questions=len(cases),
        question_ids=tuple(case.id for case in cases),
        keep_spaces=keep_spaces,
        mnemotrace_owner_id=mnemotrace_owner_id,
    )


def resume_dataset(store: Store, config: Config) -> Dataset:
    """只有代码、配置、锁定数据和题目保持一致时恢复。"""
    manifest = store.manifest
    if config != manifest.config or code_fingerprint() != manifest.code_sha256:
        raise EvaluationError("评测配置或代码已变化，须创建新的运行")
    dataset = load_dataset(config.benchmark, config.data_dir)
    if dataset.release != manifest.dataset or tuple(
        store.questions()
    ) != dataset.select(config.question_ids):
        raise EvaluationError("数据版本或题目清单已变化")
    return dataset


def connect_run_backend(
    store: Store, client: httpx.Client, *, cleanup_only: bool = False
) -> MnemoTrace | None:
    """为需要访问远端空间的命令连接并核对原评测账号。"""
    config = store.manifest.config
    needs_cleanup = bool(store.active(include_retained=cleanup_only))
    needs_retrieval = (
        not cleanup_only
        and "mnemotrace" in config.backends
        and store.needs_stage("mnemotrace", "retrieve")
    )
    if not needs_cleanup and not needs_retrieval:
        return None
    owner_id = store.manifest.mnemotrace_owner_id
    if owner_id is None:
        raise EvaluationError("远端空间登记缺少对应的 MnemoTrace 账号绑定")
    return MnemoTrace.connect(client, config, expected_owner_id=owner_id)


def _failed(
    store: Store,
    name: BackendName,
    subject: str,
    stage: Stage,
    error: EvaluationError,
    *,
    kind: Literal["failed", "restore_failed"] = "failed",
) -> None:
    store.event(name, subject, stage, kind, {"error": str(error), "raw": error.raw})


def _cleanup_histories(
    store: Store,
    backend: MnemoTrace,
    scopes: dict[str, str],
    *,
    confirm_uncertain: bool = False,
) -> set[str]:
    name = backend.name
    registered = store.registered_spaces(name, scopes)
    unknown = {
        history_id: scope
        for history_id, scope in scopes.items()
        if registered[history_id].space_id is None
    }
    matches: dict[str, list[str]] = {}
    if unknown:
        try:
            matches = backend.find_spaces(unknown.values())
        except EvaluationError as exc:
            for history_id in unknown:
                _failed(store, name, history_id, "cleanup", exc)

    released = set()
    for history_id, scope in scopes.items():
        resource = registered[history_id]
        space_id = resource.space_id
        if space_id is None:
            ids = matches.get(scope)
            if ids is None:
                continue
            if len(ids) > 1:
                _failed(
                    store,
                    name,
                    history_id,
                    "cleanup",
                    EvaluationError("评测空间名称存在多个匹配"),
                )
                continue
            if ids:
                space_id = ids[0]
                store.confirm_space(name, history_id, space_id)
            elif resource.uncertain and not confirm_uncertain:
                store.event(
                    name, history_id, "cleanup", "unconfirmed", {"scope": scope}
                )
                continue
        if space_id is not None:
            try:
                backend.delete_space(space_id)
            except EvaluationError as exc:
                _failed(store, name, history_id, "cleanup", exc)
                continue
        store.release(name, history_id)
        store.event(name, history_id, "cleanup", "succeeded", {"scope": scope})
        released.add(history_id)
    return released


def cleanup(
    store: Store,
    backend: MnemoTrace | None,
    *,
    confirm_uncertain: bool = False,
    include_retained: bool = True,
) -> None:
    """按登记清除该运行的资源，自动回收时跳过主动保留的空间。"""
    resources = sorted(store.active(include_retained=include_retained))
    if not resources:
        return
    config = store.manifest.config
    histories = {case.history_id for case in store.questions()}
    if "mnemotrace" not in config.backends or any(
        name != "mnemotrace" or history_id not in histories
        for name, history_id in resources
    ):
        raise EvaluationError("资源登记超出冻结的运行范围")
    if backend is None or backend.owner_id != store.manifest.mnemotrace_owner_id:
        raise EvaluationError("清理前须核对原评测账号")
    scopes = {
        history_id: scoped_name(store.manifest.id, history_id)
        for _, history_id in resources
    }
    if include_retained:
        store.request_cleanup("mnemotrace", scopes)
    _cleanup_histories(store, backend, scopes, confirm_uncertain=confirm_uncertain)


def _prepare_history(
    store: Store,
    name: BackendName,
    history_id: str,
    scope: str,
    prepare: Callable[[], Prepared],
) -> Prepared | None:
    start = monotonic()
    try:
        prepared = prepare()
    except EvaluationError as exc:
        _failed(store, name, history_id, "ingest", exc)
        return None
    store.record_ingest(
        name,
        history_id,
        IngestRecord(
            scope=scope,
            seconds=monotonic() - start,
            remote_id=prepared.remote_id,
            source_ids=prepared.source_ids,
            receipts=prepared.receipts,
        ),
    )
    return prepared


def _retrieve_cases(
    store: Store,
    backend: MnemoTrace | OriginalHistory,
    prepared: Prepared,
    cases: list[Case],
) -> None:
    name = backend.name
    top_k = store.manifest.config.top_k
    for case in cases:
        start = monotonic()
        try:
            retrieved = backend.retrieve(prepared, case.query.text, top_k)
        except EvaluationError as exc:
            _failed(store, name, case.id, "retrieve", exc)
        else:
            store.put(
                name,
                case.id,
                "retrieve",
                retrieved,
                monotonic() - start,
                space_id=prepared.remote_id,
            )


def _retrieve_mnemotrace_history(
    store: Store,
    backend: MnemoTrace,
    history_id: str,
    history: tuple[Session, ...],
    cases: list[Case],
    space_state: SpaceResumeState,
) -> None:
    if space_state == "pending_cleanup":
        return
    name = backend.name
    space_name = scoped_name(store.manifest.id, history_id)
    if space_state == "retained":
        receipt = store.retained_ingest(name, history_id)
        try:
            if receipt.scope != space_name or receipt.remote_id is None:
                raise EvaluationError("写入回执与本次运行登记不一致")
            prepared = backend.restore(
                receipt.remote_id, receipt.source_ids, receipt.receipts
            )
        except EvaluationError as exc:
            _failed(store, name, history_id, "ingest", exc, kind="restore_failed")
            return
        if prepared is not None:
            _retrieve_cases(store, backend, prepared, cases)
            return
        _failed(
            store,
            name,
            history_id,
            "ingest",
            EvaluationError("保留空间或原写入回执已不存在（HTTP 404）"),
            kind="restore_failed",
        )
        store.request_cleanup(name, (history_id,))
        released = _cleanup_histories(store, backend, {history_id: space_name})
        if history_id not in released:
            return

    store.acquire(name, history_id, uncertain=True)
    try:
        on_created = partial(store.confirm_space, name, history_id)
        prepared = _prepare_history(
            store,
            name,
            history_id,
            space_name,
            partial(backend.ingest, space_name, history, on_created=on_created),
        )
        if prepared is not None:
            _retrieve_cases(store, backend, prepared, cases)
    finally:
        # 保留模式在运行结束时回收未完成写入的空间。
        if not store.manifest.keep_spaces:
            _cleanup_histories(store, backend, {history_id: space_name})


def _retrieve_backend(
    store: Store,
    backend: MnemoTrace | OriginalHistory,
    dataset: Dataset,
    histories: dict[str, list[Case]],
) -> None:
    name = backend.name
    space_states = (
        store.space_resume_states(name) if isinstance(backend, MnemoTrace) else {}
    )
    for history_id, cases in histories.items():
        missing = [case for case in cases if not store.has(name, case.id, "retrieve")]
        if not missing:
            continue
        history = dataset.histories[history_id]
        if isinstance(backend, MnemoTrace):
            _retrieve_mnemotrace_history(
                store,
                backend,
                history_id,
                history,
                missing,
                space_states.get(history_id, "unregistered"),
            )
            continue
        prepared = _prepare_history(
            store,
            name,
            history_id,
            scoped_name(store.manifest.id, history_id),
            partial(backend.prepare, history),
        )
        if prepared is not None:
            _retrieve_cases(store, backend, prepared, missing)


def _answer_and_score(
    store: Store,
    name: BackendName,
    case: Case,
    reader: Reader,
    chat: Chat,
    judge: Chat | None,
) -> None:
    if store.has(name, case.id, "score"):
        return
    entry = store.get(name, case.id, "retrieve")
    if entry is None:
        return
    retrieved = Retrieval.model_validate(entry.payload)
    cached = store.get(name, case.id, "answer")
    if cached is None:
        start = monotonic()
        try:
            answer = reader.answer(
                chat,
                case.query,
                retrieved,
                full=name == "full-context",
                on_call=partial(store.model_call, name, case.id, "answer"),
            )
        except EvaluationError as exc:
            _failed(store, name, case.id, "answer", exc)
            return
        store.put(name, case.id, "answer", answer, monotonic() - start)
    else:
        answer = Answer.model_validate(cached.payload)
    start = monotonic()
    benchmark = store.manifest.config.benchmark
    try:
        judge_response = (
            judge.complete(
                judge_prompt(benchmark, case, answer.completion.text),
                on_call=partial(store.model_call, name, case.id, "score"),
            )
            if judge is not None
            else None
        )
        score = score_answer(
            benchmark,
            case,
            retrieved,
            answer,
            judge=judge_response,
            full=name == "full-context",
        )
    except EvaluationError as exc:
        _failed(store, name, case.id, "score", exc)
    else:
        store.put(name, case.id, "score", score, monotonic() - start)


def execute(
    store: Store,
    dataset: Dataset,
    reader: Reader,
    client: httpx.Client,
    *,
    mnemotrace: MnemoTrace | None,
) -> None:
    """运行缺失阶段，成功、失败或中断时均尝试回收资源。"""
    config = store.manifest.config
    if (
        mnemotrace is not None
        and mnemotrace.owner_id != store.manifest.mnemotrace_owner_id
    ):
        raise EvaluationError("当前 MnemoTrace 账号与原评测账号不一致")
    cases = tuple(store.questions())
    histories: dict[str, list[Case]] = defaultdict(list)
    for case in cases:
        histories[case.history_id].append(case)
    cleanup(store, mnemotrace, include_retained=False)
    try:
        chat = Chat(Http(client, "回答模型", config.reader), config.reader)
        judge = (
            Chat(Http(client, "裁判模型", config.judge), config.judge)
            if requires_judge(config.benchmark) and config.judge is not None
            else None
        )
        for name in config.backends:
            if store.needs_stage(name, "retrieve"):
                backend: MnemoTrace | OriginalHistory
                if name == "mnemotrace":
                    if mnemotrace is None:
                        raise EvaluationError("MnemoTrace 账号尚未核对")
                    backend = mnemotrace
                else:
                    backend = build_original_backend(name, config)
                _retrieve_backend(store, backend, dataset, histories)
            for case in cases:
                _answer_and_score(store, name, case, reader, chat, judge)
    finally:
        cleanup(store, mnemotrace, include_retained=False)

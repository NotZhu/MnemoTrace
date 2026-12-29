"""协调已授权评测的写入、召回、作答、评分和资源回收。"""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from functools import partial
from time import monotonic

import httpx

from .backends import OriginalHistory, build_original_backend
from .benchmarks.data import Dataset, load_dataset
from .benchmarks.registry import benchmark_definition
from .benchmarks.scoring import judge_prompt, score_answer
from .config import Config
from .contracts import (
    PROTOCOL_VERSION,
    Answer,
    BackendName,
    Case,
    EvaluationError,
    Retrieval,
    Stage,
    scoped_name,
)
from .http import Chat, Http
from .mnemotrace import validate_history, verify_retrieval
from .mnemotrace_contract import MAX_QUERY_CHARS
from .reader import Reader
from .results.artifacts import IngestRecord, Manifest, Store, run_id
from .results.provenance import code_fingerprint, source_commit
from .retrieval import PendingHistory, record_retrievals
from .scheduling import EvaluationWork
from .spaces import RunSpaces


def reader_for(config: Config) -> Reader:
    """用配置的输出余量计算可供提示词使用的窗口。"""
    return Reader.from_config(config)


def preflight(config: Config, dataset: Dataset, reader: Reader) -> tuple[Case, ...]:
    """验证选题、正文尺寸及回答请求的模型预算，不调用模型。"""
    definition = benchmark_definition(config.benchmark)
    if error := definition.ranking_budget_error(config.backends, config.top_k):
        raise EvaluationError(error)
    selected = dataset.select(config.question_ids)
    include_full_context = "full-context" in config.backends
    original = OriginalHistory("full-context")
    previous = ""
    full_context = ""
    verified: set[str] = set()
    for case in selected:
        if "mnemotrace" in config.backends and len(case.query.text) > MAX_QUERY_CHARS:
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
            full_context, _ = reader.select_candidates(prepared.evidence, full=True)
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
    keep_spaces: bool,
    mnemotrace_owner_id: str | None = None,
) -> Manifest:
    """冻结本次运行的代码、输入和题目顺序。"""
    fingerprint = code_fingerprint()
    return Manifest(
        id=run_id(),
        started_at=datetime.now(UTC),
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
    if "mnemotrace" in config.backends:
        assert config.mnemotrace is not None
        for retrieved in store.memory_retrievals():
            verify_retrieval(retrieved, config.mnemotrace)
    return dataset


def _failed(
    store: Store, name: BackendName, subject: str, stage: Stage, error: EvaluationError
) -> None:
    store.event(name, subject, stage, "failed", {"error": str(error), "raw": error.raw})


def _pending_histories(
    dataset: Dataset,
    histories: dict[str, list[Case]],
    missing: set[str],
) -> Iterator[PendingHistory]:
    for history_id, cases in histories.items():
        pending = tuple(case for case in cases if case.id in missing)
        if pending:
            yield PendingHistory(history_id, dataset.histories[history_id], pending)


def _retrieve_original(
    store: Store,
    backend: OriginalHistory,
    histories: Iterable[PendingHistory],
    work: EvaluationWork,
) -> None:
    name = backend.name
    for history in histories:
        if work.stopped:
            break
        scope = scoped_name(store.manifest.id, history.id)
        start = monotonic()
        try:
            prepared = backend.prepare(history.sessions)
        except EvaluationError as exc:
            _failed(store, name, history.id, "ingest", exc)
            continue
        store.record_ingest(
            name,
            history.id,
            IngestRecord(
                scope=scope,
                seconds=monotonic() - start,
                remote_id=None,
                source_ids={},
                receipts=[],
            ),
        )
        record_retrievals(
            store, name, history.cases, partial(backend.retrieve, prepared), work=work
        )


def _answer_and_score(
    store: Store,
    name: BackendName,
    case: Case,
    *,
    reader: Reader,
    chat: Chat,
    judge: Chat | None,
) -> None:
    cached = store.get(name, case.id, "answer")
    if cached is None:
        entry = store.get(name, case.id, "retrieve")
        if entry is None:
            raise ValueError("答评队列中的题目缺少已提交的召回结果")
        retrieved = Retrieval.model_validate(entry.payload)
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
            benchmark, case, answer.completion.text, judge=judge_response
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
    spaces: RunSpaces,
) -> None:
    """运行缺失阶段，成功、失败或中断时均尝试回收资源。"""
    config = store.manifest.config
    cases = tuple(store.questions())
    histories: dict[str, list[Case]] = defaultdict(list)
    for case in cases:
        histories[case.history_id].append(case)
    with spaces.during_run(), store.during_execution():
        chat = Chat(Http(client, "回答模型", config.reader), config.reader)
        definition = benchmark_definition(config.benchmark)
        judge = (
            Chat(Http(client, "裁判模型", config.judge), config.judge)
            if definition.requires_judge and config.judge is not None
            else None
        )
        stages = spaces.rewind_partial_histories(histories, store.stage_keys())
        work = EvaluationWork(
            config,
            partial(_answer_and_score, store, reader=reader, chat=chat, judge=judge),
        )
        with work.consuming():
            for name in config.backends:
                missing: set[str] = set()
                awaiting_score: list[Case] = []
                for case in cases:
                    if (name, case.id, "retrieve") not in stages:
                        missing.add(case.id)
                    elif (name, case.id, "score") not in stages:
                        awaiting_score.append(case)
                with work.submitting_saved_retrievals(name, awaiting_score):
                    if missing and not work.stopped:
                        pending = _pending_histories(dataset, histories, missing)
                        if name == "mnemotrace":
                            spaces.retrieve(pending, work)
                        else:
                            _retrieve_original(
                                store,
                                build_original_backend(name, config),
                                pending,
                                work,
                            )
                work.drain()

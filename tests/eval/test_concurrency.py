"""验证评测历史并发、答评队列的背压与中断恢复。"""

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Barrier, Event
from typing import Never

import httpx
import pytest
from pydantic import ValidationError

from eval import runner, scheduling
from eval.benchmarks.data import Dataset
from eval.config import Config
from eval.contracts import (
    BackendName,
    Case,
    EvaluationError,
    Evidence,
    Retrieval,
    Session,
)
from eval.mnemotrace import MnemoTrace, PreparedSpace
from eval.mnemotrace_contract import ResourceId
from eval.results.artifacts import Store
from eval.results.report import build_report
from eval.scheduling import EvaluationWork
from tests.eval.support import OPERATION_ID, FakeEvalApi, execute, make_manifest

_TEST_TIMEOUT = 10


def _histories(dataset: Dataset, counts: tuple[int, ...]) -> Dataset:
    original = dataset.cases[0]
    (session,) = dataset.histories[original.history_id]
    cases = tuple(
        replace(
            original,
            id=f"q{history}-{question}",
            history_id=str(history),
            query=replace(
                original.query, text=f"Which format for q{history}-{question}?"
            ),
            reference=replace(original.reference, evidence=(str(history),)),
        )
        for history, count in enumerate(counts)
        for question in range(count)
    )
    return Dataset(
        dataset.release.model_copy(update={"question_count": len(cases)}),
        cases,
        {str(i): (replace(session, id=str(i)),) for i in range(len(counts))},
    )


def _recall(
    self: MnemoTrace, space: PreparedSpace, query: str, top_k: int
) -> Retrieval:
    return Retrieval(
        evidence=(
            Evidence(text="format XLSX", session_ids=(str(int(space.space_id, 16)),)),
        ),
        is_ranked=True,
        sources_mappable=True,
    )


@pytest.mark.parametrize(
    "field",
    ("history_concurrency", "answer_score_concurrency", "answer_score_queue_capacity"),
)
@pytest.mark.parametrize("value", [0, True, "5"])
def test_concurrency_settings_require_positive_integers(
    config: Config, field: str, value: object
) -> None:
    with pytest.raises(ValidationError, match=field):
        Config.model_validate(config.model_dump() | {field: value})


def test_sixth_history_waits_and_answers_overlap_ingest(
    config: Config, dataset: Dataset, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config.model_copy(
        update={"backends": ("mnemotrace",), "history_concurrency": 5}
    )
    dataset = _histories(dataset, (2, 1, 1, 1, 1, 1))
    five_started = Barrier(5, timeout=_TEST_TIMEOUT)
    two_answers = Barrier(2, timeout=_TEST_TIMEOUT)
    first_answer = Event()
    sixth_started = Event()
    ingests: list[int] = []
    api = FakeEvalApi()

    def ingest(
        self: MnemoTrace,
        scope: str,
        history: tuple[Session, ...],
        *,
        on_created: Callable[[ResourceId], None],
        on_write: Callable[[str, object], None],
        stop_requested: Callable[[], bool],
    ) -> PreparedSpace:
        number = int(history[0].id)
        ingests.append(number)
        space_id = f"{number:032x}"
        on_created(space_id)
        if number < 5:
            five_started.wait()
            if number != 0:
                assert sixth_started.wait(_TEST_TIMEOUT)
        else:
            assert first_answer.is_set()
            sixth_started.set()
        return PreparedSpace(space_id, {}, [])

    def delete(self: MnemoTrace, space_id: ResourceId) -> None:
        if int(space_id, 16) == 0:
            assert first_answer.wait(_TEST_TIMEOUT)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8001:
            if b"q0-0?" in request.content:
                assert set(ingests) == set(range(5))
                two_answers.wait()
                first_answer.set()
                assert sixth_started.wait(_TEST_TIMEOUT)
            elif b"q0-1?" in request.content:
                two_answers.wait()
        return api.handle(request)

    monkeypatch.setattr(MnemoTrace, "ingest", ingest)
    monkeypatch.setattr(MnemoTrace, "retrieve", _recall)
    monkeypatch.setattr(MnemoTrace, "delete_space", delete)
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        execute(store, dataset, runner.reader_for(config), client)
        assert Counter(ingests) == {i: 1 for i in range(6)}
        assert all(store.has("mnemotrace", case.id, "score") for case in dataset.cases)
        assert store.active() == set()


def test_full_queue_allows_two_histories_to_commit_retrievals(
    config: Config, dataset: Dataset, tmp_path: Path
) -> None:
    config = config.model_copy(
        update={
            "backends": ("mnemotrace",),
            "history_concurrency": 2,
            "answer_score_concurrency": 1,
            "answer_score_queue_capacity": 1,
        }
    )
    dataset = _histories(dataset, (2, 1, 1))
    first, queued, *new_retrievals = dataset.cases
    answer_started = Event()
    committed = {case.id: Event() for case in new_retrievals}
    answered: list[str] = []
    retrieval = Retrieval(evidence=(), is_ranked=True, sources_mappable=True)

    with Store.create(
        tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
    ) as store:

        def answer_and_score(backend: BackendName, case: Case) -> None:
            if case.id == first.id:
                answer_started.set()
                for question_id, event in committed.items():
                    assert event.wait(_TEST_TIMEOUT), f"未提交 {question_id} 的召回结果"
                    assert store.get(backend, question_id, "retrieve") is not None
                with work._changed:
                    assert tuple(work._queue) == (("mnemotrace", queued),)
            answered.append(case.id)

        def submit_new_retrieval(case: Case) -> None:
            def save() -> None:
                store.put("mnemotrace", case.id, "retrieve", retrieval, 0.0)
                committed[case.id].set()

            work.submit_retrieval("mnemotrace", case, save)

        work = EvaluationWork(config, answer_and_score)
        with store.during_execution(), work.consuming():
            for case in (first, queued):
                store.put("mnemotrace", case.id, "retrieve", retrieval, 0.0)
                work.submit("mnemotrace", case)
            assert answer_started.wait(_TEST_TIMEOUT)
            work.retrieve_histories(
                partial(submit_new_retrieval, case) for case in new_retrievals
            )
            work.drain()

    assert Counter(answered) == {case.id: 1 for case in dataset.cases}


def test_full_queue_allows_commits_and_resume_only_scores_cached_answer(
    config: Config, dataset: Dataset, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config.model_copy(
        update={
            "backends": ("full-context",),
            "answer_score_concurrency": 1,
            "answer_score_queue_capacity": 1,
        }
    )
    dataset = _histories(dataset, (4,))
    api = FakeEvalApi()
    third_saved = Event()
    first_score_attempted = Event()
    fail_first_score = True
    submit_retrieval = EvaluationWork.submit_retrieval

    def observe_retrieval(
        work: EvaluationWork, backend: BackendName, case: Case, save: Callable[[], None]
    ) -> None:
        assert backend == "full-context"

        def observe_save() -> None:
            if case.id == "q0-3":
                assert first_score_attempted.is_set()
            save()
            if case.id == "q0-2":
                with work._changed:
                    assert len(work._queue) == 1
                third_saved.set()

        submit_retrieval(work, backend, case, observe_save)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal fail_first_score
        if b"q0-0?" in request.content:
            if request.url.port == 8001:
                assert third_saved.wait(_TEST_TIMEOUT)
            elif fail_first_score:
                fail_first_score = False
                first_score_attempted.set()
                return httpx.Response(503)
        return api.handle(request)

    monkeypatch.setattr(EvaluationWork, "submit_retrieval", observe_retrieval)
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        reader = runner.reader_for(config)
        execute(store, dataset, reader, client)
        assert len(api.reader_prompts) == 4
        assert store.has("full-context", "q0-0", "answer")
        assert not store.has("full-context", "q0-0", "score")
        assert store.has("full-context", "q0-3", "score")
        assert any(
            event["subject"] == "q0-0"
            and event["stage"] == "score"
            and event["kind"] == "failed"
            for event in store.events()
        )
        execute(store, dataset, reader, client)
        assert len(api.reader_prompts) == 4
        assert build_report(store)["complete"] is True


def test_fatal_answer_worker_error_reaches_runner(
    config: Config, dataset: Dataset, tmp_path: Path
) -> None:
    config = config.model_copy(update={"backends": ("full-context",)})

    def respond(request: httpx.Request) -> Never:
        assert request.url.port == 8001
        raise RuntimeError("合成答评线程故障")

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        with pytest.raises(RuntimeError, match="合成答评线程故障"):
            execute(store, dataset, runner.reader_for(config), client)
        assert store.has("full-context", "q1", "retrieve")
        assert not store.has("full-context", "q1", "answer")


def test_resume_starts_missing_history_with_full_answer_queue(
    config: Config, dataset: Dataset, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config.model_copy(
        update={
            "backends": ("mnemotrace",),
            "answer_score_concurrency": 1,
            "answer_score_queue_capacity": 1,
        }
    )
    dataset = _histories(dataset, (3, 1))
    api = FakeEvalApi()
    queue_full = Event()
    history_started = Event()
    submit = EvaluationWork.submit

    def observe_submit(work: EvaluationWork, backend: BackendName, case: Case) -> None:
        if case.id == "q0-2":
            with work._changed:
                assert len(work._queue) == 1
            queue_full.set()
        submit(work, backend, case)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8001 and b"q0-0?" in request.content:
            assert history_started.wait(_TEST_TIMEOUT)
        if request.url.path == "/v1/spaces" and request.method == "POST":
            assert queue_full.wait(_TEST_TIMEOUT)
            history_started.set()
        return api.handle(request)

    monkeypatch.setattr(EvaluationWork, "submit", observe_submit)
    monkeypatch.setattr(MnemoTrace, "retrieve", _recall)
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        cached = Retrieval(
            evidence=(Evidence(text="format XLSX", session_ids=("0",)),),
            is_ranked=True,
            sources_mappable=True,
        )
        for case in dataset.cases[:3]:
            store.put("mnemotrace", case.id, "retrieve", cached, 0.0)
        execute(store, dataset, runner.reader_for(config), client)
        assert all(store.has("mnemotrace", case.id, "score") for case in dataset.cases)
        assert len(api.created) == 1
        assert store.active() == set()


@pytest.mark.parametrize("same_session", [True, False])
def test_interrupt_finishes_accepted_write_without_submitting_next_batch(
    config: Config,
    dataset: Dataset,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_session: bool,
) -> None:
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    history_id = dataset.cases[0].history_id
    (session,) = dataset.histories[history_id]
    sessions: tuple[Session, ...]
    if same_session:
        (turn,) = session.turns
        sessions = (
            replace(session, turns=tuple(replace(turn, id=str(i)) for i in range(65))),
        )
    else:
        sessions = (session, replace(session, id="s2"))
    dataset = Dataset(dataset.release, dataset.cases, {history_id: sessions})
    api = FakeEvalApi()
    accepted = Event()
    stopped = Event()
    calls: list[str] = []
    message_count = 0
    stop = EvaluationWork._stop

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal message_count
        path = request.url.path
        if path.endswith("/remember"):
            calls.append("remember")
            message_count = len(json.loads(request.content)["messages"])
            return httpx.Response(
                202,
                json={
                    "operation_id": OPERATION_ID,
                    "session_id": "session-1",
                    "status": "queued",
                },
            )
        if path.endswith(f"/operations/{OPERATION_ID}"):
            accepted.set()
            assert stopped.wait(_TEST_TIMEOUT)
            calls.append("succeeded")
            return httpx.Response(
                200,
                json={
                    "operation_id": OPERATION_ID,
                    "session_id": "session-1",
                    "status": "succeeded",
                    "message_ids": [f"{i:032x}" for i in range(message_count)],
                },
            )
        if request.method == "DELETE":
            calls.append("delete")
        return api.handle(request)

    def observe_stop(
        work: EvaluationWork, failure: BaseException | None = None
    ) -> None:
        stop(work, failure)
        stopped.set()

    def interrupt(*args: object, **kwargs: object) -> Never:
        assert accepted.wait(_TEST_TIMEOUT)
        raise KeyboardInterrupt

    monkeypatch.setattr(EvaluationWork, "_stop", observe_stop)
    monkeypatch.setattr(scheduling, "wait", interrupt)
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        Store.create(
            tmp_path,
            make_manifest(config, dataset, dataset.cases, keep_spaces=True),
            dataset.cases,
        ) as store,
    ):
        with pytest.raises(KeyboardInterrupt):
            execute(store, dataset, runner.reader_for(config), client)
        assert calls == ["remember", "succeeded", "delete"]
        assert store.active() == set()
        assert [
            event["kind"] for event in store.events() if event["stage"] == "ingest"
        ] == ["write_accepted", "write_succeeded"]


def test_interrupt_waits_for_inflight_work_before_final_cleanup(
    config: Config, dataset: Dataset, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config.model_copy(
        update={
            "backends": ("mnemotrace",),
            "history_concurrency": 2,
            "answer_score_concurrency": 1,
        }
    )
    dataset = _histories(dataset, (2, 1))
    api = FakeEvalApi()
    answer_started = Event()
    answer_finished = Event()
    second_queued = Event()
    incomplete_created = Event()
    stopped = Event()
    deleted: list[str] = []
    submit = EvaluationWork.submit
    stop = EvaluationWork._stop

    def ingest(
        self: MnemoTrace,
        scope: str,
        history: tuple[Session, ...],
        *,
        on_created: Callable[[ResourceId], None],
        on_write: Callable[[str, object], None],
        stop_requested: Callable[[], bool],
    ) -> PreparedSpace:
        number = int(history[0].id)
        space_id = f"{number:032x}"
        on_created(space_id)
        if number == 1:
            incomplete_created.set()
            assert stopped.wait(_TEST_TIMEOUT)
            raise EvaluationError("合成写入失败")
        return PreparedSpace(space_id, {}, [])

    def delete(self: MnemoTrace, space_id: ResourceId) -> None:
        assert answer_finished.is_set()
        deleted.append(space_id)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8001:
            assert b"q0-0?" in request.content
            answer_started.set()
            assert stopped.wait(_TEST_TIMEOUT)
        if request.url.port == 8002:
            assert not deleted
            answer_finished.set()
        return api.handle(request)

    def observe_submit(work: EvaluationWork, backend: BackendName, case: Case) -> None:
        assert backend == "mnemotrace"
        submit(work, backend, case)
        if case.id == "q0-1":
            second_queued.set()

    def observe_stop(
        work: EvaluationWork, failure: BaseException | None = None
    ) -> None:
        stop(work, failure)
        stopped.set()

    def interrupt(*args: object, **kwargs: object) -> Never:
        assert incomplete_created.wait(_TEST_TIMEOUT)
        assert answer_started.wait(_TEST_TIMEOUT)
        assert second_queued.wait(_TEST_TIMEOUT)
        raise KeyboardInterrupt

    monkeypatch.setattr(MnemoTrace, "ingest", ingest)
    monkeypatch.setattr(MnemoTrace, "retrieve", _recall)
    monkeypatch.setattr(MnemoTrace, "delete_space", delete)
    monkeypatch.setattr(EvaluationWork, "submit", observe_submit)
    monkeypatch.setattr(EvaluationWork, "_stop", observe_stop)
    monkeypatch.setattr(scheduling, "wait", interrupt)
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        Store.create(
            tmp_path,
            make_manifest(config, dataset, dataset.cases, keep_spaces=True),
            dataset.cases,
        ) as store,
    ):
        with pytest.raises(KeyboardInterrupt):
            execute(store, dataset, runner.reader_for(config), client)
        assert deleted == [f"{1:032x}"]
        assert store.active() == {("mnemotrace", "0")}
        assert store.has("mnemotrace", "q0-0", "score")
        assert store.has("mnemotrace", "q0-1", "retrieve")
        assert not store.has("mnemotrace", "q0-1", "answer")

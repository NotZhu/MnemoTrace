"""验证评测空间的登记、保留、清理与重建。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from eval import __main__ as cli
from eval import mnemotrace
from eval.benchmarks.data import Dataset
from eval.config import Config
from eval.contracts import (
    EvaluationError,
    Evidence,
    Retrieval,
    Session,
    Turn,
    scoped_name,
)
from eval.results.artifacts import IngestRecord, Store
from eval.results.report import build_report
from eval.runner import (
    preflight,
    reader_for,
)
from tests.eval.support import (
    MESSAGE_ID,
    OPERATION_ID,
    OTHER_SPACE_ID,
    OWNER_ID,
    SECOND_SPACE_ID,
    SPACE_ID,
    FakeEvalApi,
    cleanup,
    execute,
    make_manifest,
    recall_response,
)


def test_cleanup_retries_pending_space(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """失败清理保留空间登记，确认删除后运行完成。"""
    api = FakeEvalApi(fail_recall=False, fail_delete=True)
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(tmp_path, make_manifest(config, dataset, cases), cases) as store,
    ):
        execute(store, dataset, reader, client)
        assert store.active() == {("mnemotrace", "history")}
        assert not build_report(store)["complete"]
        api.fail_delete = False
        cleanup(store, client)
        assert not store.active() and build_report(store)["complete"]


def test_cleanup_retries_if_local_confirmation_cannot_commit(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """本地清理事件提交失败时保留登记，按原空间 ID 重试。"""
    manifest = make_manifest(config, dataset, dataset.cases)
    scope = scoped_name(manifest.id, "history")
    api = FakeEvalApi(spaces={SPACE_ID: scope})
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(tmp_path, manifest, dataset.cases) as store,
        closing(sqlite3.connect(store.directory / "run.sqlite3")) as db,
    ):
        store.acquire("mnemotrace", "history", uncertain=True)
        store.confirm_space("mnemotrace", "history", SPACE_ID)
        db.execute("""
            CREATE TRIGGER fail_cleanup_audit BEFORE INSERT ON events
            WHEN NEW.stage = 'cleanup' AND NEW.kind = 'succeeded'
            BEGIN SELECT RAISE(ABORT, 'fixture audit failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="fixture audit failure"):
            cleanup(store, client)
        assert not api.spaces
        assert (
            store.registered_spaces("mnemotrace", ("history",))["history"].space_id
            == SPACE_ID
        )

        db.execute("DROP TRIGGER fail_cleanup_audit")
        cleanup(store, client)
        assert not store.active()
        assert [event["kind"] for event in store.events()] == ["succeeded"]


@pytest.mark.parametrize(
    ("budget", "response_seconds", "first_status", "polls", "phase_caps", "succeeded"),
    [
        (0.25, 0.0, 200, (), (), False),
        (1.5, 0.75, 200, (1.0,), (0.5,), False),
        (1.25, 0.25, 503, (1.0,), (0.25,), False),
        (3.25, 0.5, 503, (1.0, 2.5), (2.25, 0.75), True),
    ],
    ids=("before-first-poll", "late-success", "retry-at-deadline", "retry-in-budget"),
)
def test_write_polling_deadline(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    budget: float,
    response_seconds: float,
    first_status: int,
    polls: tuple[float, ...],
    phase_caps: tuple[float, ...],
    succeeded: bool,
) -> None:
    """走实际写入和回收入口，以虚拟时钟验证轮询截止。"""
    config = config.model_copy(
        update={"backends": ("mnemotrace",), "write_timeout_seconds": budget}
    )
    api = FakeEvalApi(fail_recall=False, fail_delete=not succeeded)
    now = 0.0
    poll_times: list[float] = []
    poll_timeouts: list[dict[str, float | None]] = []

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/remember"):
            return httpx.Response(
                202,
                json={
                    "operation_id": OPERATION_ID,
                    "session_id": "session-1",
                    "status": "queued",
                },
            )
        if request.url.path.endswith(f"/operations/{OPERATION_ID}"):
            poll_times.append(now)
            poll_timeouts.append(request.extensions["timeout"])
            if len(poll_times) == 1:
                advance(response_seconds)
                if first_status != 200:
                    return httpx.Response(first_status)
        return api.handle(request)

    monkeypatch.setattr(mnemotrace, "monotonic", lambda: now)
    monkeypatch.setattr(mnemotrace, "sleep", advance)
    with (
        httpx.Client(
            transport=httpx.MockTransport(handle),
            timeout=httpx.Timeout(2.0, connect=0.75, pool=None),
        ) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        assert tuple(poll_times) == polls
        writes = [e for e in store.events() if e["kind"].startswith("write_")]
        assert [e["kind"] for e in writes] == [
            "write_accepted",
            "write_succeeded" if succeeded else "write_unresolved",
        ]
        if not succeeded:
            assert writes[-1]["value"] == {
                "operation_id": OPERATION_ID,
                "reason": "timeout",
            }
        assert poll_timeouts == [
            {
                "connect": min(0.75, cap),
                "read": min(2.0, cap),
                "write": min(2.0, cap),
                "pool": cap,
            }
            for cap in phase_caps
        ]
        assert store.has("mnemotrace", "q1", "retrieve") is succeeded
        ingest_failures = [
            event["value"]
            for event in store.events()
            if event["stage"] == "ingest" and event["kind"] == "failed"
        ]
        if succeeded:
            assert not ingest_failures and not store.active()
        else:
            assert now == (polls[0] + response_seconds if polls else budget)
            assert ingest_failures == [
                {
                    "error": "写入任务等待超时",
                    "raw": {
                        "operation_id": OPERATION_ID,
                        "session_id": "session-1",
                        "status": "queued",
                    },
                }
            ]
            assert store.active() == {("mnemotrace", "history")}


def test_cleanup_lists_registered_spaces_once_per_attempt(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """遍历完分页后批量清理，失败时只重试仍登记的空间。"""
    cases = tuple(
        replace(dataset.cases[0], id=f"q{i}", history_id=f"history-{i:03}")
        for i in range(500)
    )
    manifest = make_manifest(config, dataset, cases, keep_spaces=True)
    spaces = {
        f"{i:032x}": scoped_name(manifest.id, case.history_id)
        for i, case in enumerate(cases, 1)
    }
    retained_id = f"{250:032x}"
    active = {("mnemotrace", case.history_id) for case in cases}
    cursors: list[str] = []
    deletes: list[str] = []
    fail_listing = True
    fail_deletion = True

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if request.url.path == "/v1/me":
                return httpx.Response(200, json={"owner_id": OWNER_ID})
            assert request.url.path == "/v1/spaces"
            cursor = request.url.params.get("cursor", "")
            limit = int(request.url.params["limit"])
            cursors.append(cursor)
            if fail_listing and cursor:
                return httpx.Response(503)
            matches = sorted(space_id for space_id in spaces if space_id > cursor)
            page = matches[:limit]
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"space_id": space_id, "name": spaces[space_id]}
                        for space_id in page
                    ],
                    "next_cursor": page[-1] if len(matches) > limit else None,
                },
            )
        assert request.method == "DELETE"
        space_id = request.url.path.rsplit("/", 1)[1]
        deletes.append(space_id)
        if space_id == retained_id and fail_deletion:
            raise httpx.ReadTimeout("delete outcome unknown", request=request)
        del spaces[space_id]
        return httpx.Response(204)

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.create(tmp_path, manifest, cases) as store,
    ):
        for case in cases:
            store.acquire("mnemotrace", case.history_id)

        cleanup(store, client)
        assert len(cursors) == 2 and not deletes
        assert store.active() == active

        fail_listing = False
        cursors.clear()
        cleanup(store, client)
        assert len(cursors) == 5 and len(deletes) == 500
        assert store.active() == {("mnemotrace", cases[249].history_id)}
        assert set(spaces) == {retained_id}

        fail_deletion = False
        spaces[OTHER_SPACE_ID] = spaces[retained_id]
        spaces[retained_id] = "renamed"
        cursors.clear()
        deletes.clear()
        cleanup(store, client)
        assert not cursors and deletes == [retained_id]
        assert not store.active() and set(spaces) == {OTHER_SPACE_ID}


def test_cleanup_leaves_ambiguous_name_registered(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """多个同名空间无法确认归属，清理保留待处理登记。"""
    manifest = make_manifest(config, dataset, dataset.cases)
    scope = scoped_name(manifest.id, "history")
    api = FakeEvalApi(spaces={SPACE_ID: scope, OTHER_SPACE_ID: scope})
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(tmp_path, manifest, dataset.cases) as store,
    ):
        store.acquire("mnemotrace", "history", uncertain=True)
        cleanup(store, client, confirm_uncertain=True)
        assert store.active() == {("mnemotrace", "history")}
        assert build_report(store)["pending_cleanup_count"] == 1
        assert not api.deleted


@pytest.mark.parametrize("status", [None, 503])
@pytest.mark.parametrize("lose_delete_response", [False, True])
def test_mnemotrace_cleanup_recovers_late_space(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    status: int | None,
    lose_delete_response: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建状态未知且首次列表为空时，保留登记直到迟到的空间被删除。"""
    config = config.model_copy(update={"backends": ("mnemotrace", "full-context")})
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    manifest = make_manifest(config, dataset, cases)
    api = FakeEvalApi(fail_recall=False)
    scope = scoped_name(manifest.id, "history")
    delete_paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/spaces" and request.method == "POST":
            assert json.loads(request.content) == {"name": scope, "timezone": "UTC"}
            if status is None:
                raise httpx.ReadTimeout("creation outcome unknown", request=request)
            return httpx.Response(status, json={"code": "commit_outcome_unknown"})
        response = api.handle(request)
        if request.method == "DELETE":
            delete_paths.append(request.url.path)
            if lose_delete_response and response.status_code == 204:
                raise httpx.ReadTimeout(
                    "deletion completed but response lost", request=request
                )
        return response

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.create(tmp_path, manifest, cases) as store,
    ):
        execute(store, dataset, reader, client)
        assert store.active() == {("mnemotrace", "history")}
        assert not api.deleted
        directory = store.directory
    client_factory = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **_: client_factory(transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr("sys.argv", ["eval", "cleanup", "--run-dir", str(directory)])
    assert cli.main() == 1
    api.spaces[SPACE_ID] = scope
    if lose_delete_response:
        assert cli.main() == 1
    assert cli.main() == 0
    with Store.open(directory) as store:
        assert not store.active() and api.deleted == [f"/v1/spaces/{SPACE_ID}"]
    assert delete_paths == [f"/v1/spaces/{SPACE_ID}"] * (
        2 if lose_delete_response else 1
    )


def test_keep_spaces_reclaims_incomplete_history_before_retry(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """回收写入未完成的空间，续跑成功后保留新空间。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    manifest = make_manifest(config, dataset, dataset.cases, keep_spaces=True)
    api = FakeEvalApi(fail_write=True, fail_recall=False)
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(tmp_path, manifest, dataset.cases) as store,
    ):
        reader = reader_for(config)
        execute(store, dataset, reader, client)
        result = build_report(store)
        assert result["complete"] is False
        assert result["retained_spaces"] == []
        assert result["pending_cleanup_count"] == 0
        assert api.deleted == [f"/v1/spaces/{SPACE_ID}"] and not api.spaces

        api.fail_write = False
        execute(store, dataset, reader, client)
        result = build_report(store)
        assert isinstance(result["backends"], dict)
        metrics = result["backends"]["mnemotrace"]
        assert metrics["write_coverage"]["accepted_operations"] == 2
        assert metrics["write_coverage"]["successful_messages"] == 1
        assert metrics["write_coverage"]["failed_operations"] == 1
        assert metrics["total_write_cost_usd"] is None
        assert result["complete"] is True
        assert result["retained_spaces"] == [
            {
                "question_ids": ["q1"],
                "space_name": api.spaces[SECOND_SPACE_ID],
                "space_id": SECOND_SPACE_ID,
            }
        ]
        assert api.deleted == [f"/v1/spaces/{SPACE_ID}"]


def test_resume_keeps_shared_space_after_recall_was_saved(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """恢复召回已落盘但作答尚未开始的运行，共享历史只保留一个空间。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    first = dataset.cases[0]
    cases = (first, replace(first, id="q2"))
    dataset = replace(
        dataset,
        release=dataset.release.model_copy(update={"question_count": 2}),
        cases=cases,
    )
    manifest = make_manifest(config, dataset, cases, keep_spaces=True)
    scope = scoped_name(manifest.id, first.history_id)
    with Store.create(tmp_path, manifest, cases) as store:
        directory = store.directory
        store.acquire("mnemotrace", first.history_id)
        store.confirm_space("mnemotrace", first.history_id, SPACE_ID)
        store.record_ingest(
            "mnemotrace",
            first.history_id,
            IngestRecord(
                scope=scope,
                seconds=1.0,
                remote_id=SPACE_ID,
                source_ids={MESSAGE_ID: ("s1", "t1")},
                receipts=[],
            ),
        )
        recalled = Retrieval(
            raw=recall_response(),
            evidence=(Evidence(text="format XLSX", session_ids=("s1",)),),
            is_ranked=True,
            sources_mappable=True,
        )
        for case in cases:
            store.put("mnemotrace", case.id, "retrieve", recalled, 0, space_id=SPACE_ID)

    api = FakeEvalApi(spaces={SPACE_ID: scope}, fail_recall=False)

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.port in {8001, 8002}
        return api.handle(request)

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.open(directory) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        result = build_report(store)
        assert result["complete"] is True
        assert result["retained_spaces"] == [
            {"question_ids": ["q1", "q2"], "space_name": scope, "space_id": SPACE_ID}
        ]
    assert len(api.reader_prompts) == 2
    assert not api.remember_keys and not api.deleted


@pytest.mark.parametrize(
    "keep_spaces", [True, False], ids=["retained", "cleanup-retry"]
)
def test_resume_rebuilds_all_results_for_a_partial_history(
    tmp_path: Path, config: Config, dataset: Dataset, keep_spaces: bool
) -> None:
    """旧空间清理后，同一历史的全部题目在新空间重新召回和答评。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    first = dataset.cases[0]
    cases = (first, replace(first, id="q2"))
    dataset = replace(dataset, cases=cases)
    manifest = make_manifest(config, dataset, cases, keep_spaces=keep_spaces)
    api = FakeEvalApi(fail_recall=False, fail_delete=not keep_spaces)
    recall_paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/recall"):
            recall_paths.append(path)
            if len(recall_paths) == 2:
                raise httpx.ReadTimeout("recall timeout", request=request)
        return api.handle(request)

    reader = reader_for(config)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with Store.create(tmp_path, manifest, cases) as store:
            directory = store.directory
            execute(store, dataset, reader, client)
            assert store.has("mnemotrace", "q1", "score")
            assert not store.has("mnemotrace", "q2", "retrieve")

        with Store.open(directory) as store:
            if keep_spaces:
                with pytest.raises(EvaluationError, match="请先执行.*cleanup"):
                    execute(store, dataset, reader, client)
                cleanup(store, client)
            else:
                execute(store, dataset, reader, client)
                assert store.has("mnemotrace", "q1", "score")
                assert len(recall_paths) == 2
                api.fail_delete = False
            execute(store, dataset, reader, client)
            result = build_report(store)
            assert result["complete"] is True
            failures = result["historical_stage_failures"]
            assert isinstance(failures, dict) and failures["mnemotrace:retrieve"] == 1
            assert result["retained_spaces"] == (
                [
                    {
                        "question_ids": ["q1", "q2"],
                        "space_name": api.spaces[SECOND_SPACE_ID],
                        "space_id": SECOND_SPACE_ID,
                    }
                ]
                if keep_spaces
                else []
            )
            for row in store.results():
                assert row.retrieve is not None
                evidence = Retrieval.model_validate(row.retrieve.payload).evidence
                assert evidence[0].turn_ids == ("t1",)
            store.export()

    rows = (directory / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert [(row["question_id"], row["space_id"]) for row in map(json.loads, rows)] == [
        ("q1", SECOND_SPACE_ID),
        ("q2", SECOND_SPACE_ID),
    ]
    deleted = [SPACE_ID] if keep_spaces else [SPACE_ID, SECOND_SPACE_ID]
    assert api.deleted == [f"/v1/spaces/{space_id}" for space_id in deleted]
    assert len(api.reader_prompts) == 3
    old_recall = f"/v1/spaces/{SPACE_ID}/recall"
    new_recall = f"/v1/spaces/{SECOND_SPACE_ID}/recall"
    assert recall_paths == [old_recall, old_recall, new_recall, new_recall]


def test_ingest_session_ids_and_exact_request_budget(config: Config) -> None:
    """预检和分批使用相同的请求大小，跨批次复用会话，不发送历史原始标识。"""
    api = FakeEvalApi()
    text = "合成原文"
    history = (
        Session("private-first", (Turn("t1", "user", text), Turn("t2", "user", text))),
        Session("private-next", (Turn("t3", "user", text),)),
    )
    message = {"role": "user", "content": text}
    limit = len(
        httpx.Request(
            "POST",
            "http://test",
            json={"session_id": "session-1", "messages": [message]},
        ).content
    )
    settings = config.model_copy(update={"max_body_bytes": limit})
    mnemotrace.validate_history(history, settings)
    with pytest.raises(EvaluationError, match="单条原文"):
        mnemotrace.validate_history(
            history, config.model_copy(update={"max_body_bytes": limit - 1})
        )
    sessions: list[str] = []
    keys: set[str] = set()

    def respond(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/remember"):
            return api.handle(request)
        assert request.url.path == f"/v1/spaces/{SPACE_ID}/remember"
        assert len(request.content) == limit
        body = json.loads(request.content)
        assert body["messages"] == [message]
        sessions.append(body["session_id"])
        keys.add(request.headers["Idempotency-Key"])
        return httpx.Response(
            202,
            json={
                "operation_id": f"{len(keys):032x}",
                "session_id": sessions[-1],
                "status": "succeeded",
                "message_ids": [f"{len(keys):032x}"],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        backend = mnemotrace.MnemoTrace.connect(client, settings)
        prepared = backend.ingest(
            scoped_name("a" * 32, "history"),
            history,
            on_created=lambda _: None,
            on_write=lambda *_: None,
            stop_requested=lambda: False,
        )
    assert prepared is not None
    assert sessions == ["session-1", "session-1", "session-2"]
    assert len(keys) == 3

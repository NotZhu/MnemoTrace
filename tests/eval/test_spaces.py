"""验证评测空间的登记、清理、复用与重建。"""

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
    EVENT_TIME,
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
        assert [event["kind"] for event in store.events()] == ["requested", "succeeded"]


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
                202, json={"operation_id": OPERATION_ID, "status": "queued"}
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
                    "raw": {"operation_id": OPERATION_ID, "status": "queued"},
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
            assert json.loads(request.content) == {"name": scope}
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


@pytest.mark.parametrize("verify_status", [503, 200])
def test_resume_reuses_space_after_recall_timeout(
    tmp_path: Path, config: Config, dataset: Dataset, verify_status: int
) -> None:
    """召回超时后保留原空间，查验不可用或 ID 不匹配时等待重试。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    manifest = make_manifest(config, dataset, dataset.cases, keep_spaces=True)
    api = FakeEvalApi(fail_recall=False)
    recall_paths = []
    verify_available = False

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/recall"):
            recall_paths.append(request.url.path)
            if len(recall_paths) == 1:
                raise httpx.ReadTimeout("recall timeout", request=request)
        if (
            request.method == "GET"
            and request.url.path == f"/v1/spaces/{SPACE_ID}"
            and not verify_available
        ):
            return httpx.Response(
                verify_status, json={"space_id": OTHER_SPACE_ID, "name": "unrelated"}
            )
        return api.handle(request)

    reader = reader_for(config)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with Store.create(tmp_path, manifest, dataset.cases) as store:
            directory = store.directory
            execute(store, dataset, reader, client)
            initial = build_report(store)
            assert (
                initial["complete"] is False and initial["pending_cleanup_count"] == 0
            )
            assert initial["retained_spaces"] == [
                {
                    "question_ids": [],
                    "space_name": api.spaces[SPACE_ID],
                    "space_id": SPACE_ID,
                }
            ]

        with Store.open(directory) as store:
            execute(store, dataset, reader, client)
            assert build_report(store)["retained_spaces"] == initial["retained_spaces"]
            assert len(recall_paths) == 1 and api.created == [SPACE_ID]

            verify_available = True
            execute(store, dataset, reader, client)
            result = build_report(store)
            assert result["complete"] is True
            assert result["retained_spaces"] == [
                {
                    "question_ids": ["q1"],
                    "space_name": api.spaces[SPACE_ID],
                    "space_id": SPACE_ID,
                }
            ]
            entry = store.get("mnemotrace", "q1", "retrieve")
            assert entry is not None
            recalled = Retrieval.model_validate(entry.payload)
            assert recalled.is_ranked and recalled.sources_mappable
            assert recalled.evidence[0].turn_ids == ("t1",)
    assert api.created == [SPACE_ID] and len(api.remember_keys) == 2 and not api.deleted
    assert recall_paths == [f"/v1/spaces/{SPACE_ID}/recall"] * 2


@pytest.mark.parametrize("outcome", ["timeout", "unauthorized", "mismatch", "valid"])
def test_resume_checks_write_receipt_before_accepting_empty_recall(
    tmp_path: Path, config: Config, dataset: Dataset, outcome: str
) -> None:
    """仅在回执核对成功时提交空召回。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    manifest = make_manifest(config, dataset, dataset.cases, keep_spaces=True)
    api = FakeEvalApi()
    reader = reader_for(config)
    resume = False

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if resume and path.endswith(f"/operations/{OPERATION_ID}"):
            if outcome == "timeout":
                raise httpx.ReadTimeout("receipt check timeout", request=request)
            if outcome == "unauthorized":
                return httpx.Response(401)
            if outcome == "mismatch":
                return httpx.Response(
                    200,
                    json={
                        "operation_id": OPERATION_ID,
                        "status": "succeeded",
                        "message_ids": ["9" * 32],
                    },
                )
        if resume and path.endswith("/recall"):
            assert outcome == "valid"
            return httpx.Response(200, json={"evidence": [], "degraded_reason": None})
        return api.handle(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with Store.create(tmp_path, manifest, dataset.cases) as store:
            directory = store.directory
            execute(store, dataset, reader, client)
            assert not store.has("mnemotrace", "q1", "retrieve")
        resume = True
        with Store.open(directory) as store:
            execute(store, dataset, reader, client)
            retrieval = store.get("mnemotrace", "q1", "retrieve")
            assert store.active() == {("mnemotrace", "history")}
            expected_failures = {"mnemotrace:retrieve": 1}
            if outcome == "valid":
                assert retrieval is not None
                recalled = Retrieval.model_validate(retrieval.payload)
                assert recalled.evidence == ()
                assert recalled.is_ranked and recalled.sources_mappable
                assert store.has("mnemotrace", "q1", "score")
            else:
                assert retrieval is None and not store.has("mnemotrace", "q1", "score")
                assert any(
                    event["kind"] == "restore_failed" for event in store.events()
                )
                expected_failures["mnemotrace:ingest"] = 1
            result = json.loads(json.dumps(build_report(store)))
            assert result["historical_stage_failures"] == expected_failures
            if outcome == "valid":
                group = result["backends"]["mnemotrace"]
                assert group["retrieval"]["recall_all@5"] == 0.0
                assert group["context_evidence_coverage"]["all_complete_rate"] == 0.0
    assert api.created == [SPACE_ID] and not api.deleted


@pytest.mark.parametrize(
    ("erasure", "fail_cleanup"),
    [("space", False), ("purge", False), ("session", False), ("purge", True)],
)
def test_resume_rebuilds_erased_history_and_preserves_recall_sources(
    tmp_path: Path, config: Config, dataset: Dataset, erasure: str, fail_cleanup: bool
) -> None:
    """空间或任一回执消失后重写历史，并保留已落盘的召回。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    first = dataset.cases[0]
    cases = (first, replace(first, id="q2"))
    dataset = replace(
        dataset,
        release=dataset.release.model_copy(update={"question_count": 2}),
        cases=cases,
    )
    manifest = make_manifest(config, dataset, cases, keep_spaces=True)
    api = FakeEvalApi(fail_recall=False)
    recall_paths: list[str] = []
    operation_reads: list[str] = []
    second_session, second_op, second_message = "7" * 32, "8" * 32, "9" * 32
    erased = False
    if erasure == "session":
        dataset = replace(
            dataset,
            histories={
                first.history_id: (
                    *dataset.histories[first.history_id],
                    Session(
                        "s2",
                        (Turn("t2", "user", "format XLSX", EVENT_TIME),),
                        EVENT_TIME,
                    ),
                )
            },
        )
    session_counts: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if erasure == "session" and path.endswith("/sessions"):
            space_id = path.split("/")[3]
            session_counts[space_id] = session_counts.get(space_id, 0) + 1
            if session_counts[space_id] == 2:
                return httpx.Response(201, json={"session_id": second_session})
        if path.endswith(f"/sessions/{second_session}/remember"):
            return httpx.Response(
                202, json={"operation_id": second_op, "status": "queued"}
            )
        if "/operations/" in path and erased and path.split("/")[3] == SPACE_ID:
            operation_reads.append(path.rsplit("/", 1)[1])
            if erasure == "purge" or path.endswith(second_op):
                return httpx.Response(404)
        if path.endswith(f"/operations/{second_op}"):
            return httpx.Response(
                200,
                json={
                    "operation_id": second_op,
                    "status": "succeeded",
                    "message_ids": [second_message],
                },
            )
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
            assert build_report(store)["retained_spaces"] == [
                {
                    "question_ids": ["q1"],
                    "space_name": api.spaces[SPACE_ID],
                    "space_id": SPACE_ID,
                }
            ]

        scope = api.spaces[SPACE_ID]
        erased = True
        if erasure == "space":
            del api.spaces[SPACE_ID]
        with Store.open(directory) as store:
            if fail_cleanup:
                api.fail_delete = True
                # 第二次续跑开始时，旧空间已标记为待清理。
                for _ in range(2):
                    execute(store, dataset, reader, client)
                    assert build_report(store)["pending_cleanup_count"] == 1
                    assert not store.has("mnemotrace", "q2", "retrieve")
                    assert api.created == [SPACE_ID] and not api.deleted
                api.fail_delete = False
            execute(store, dataset, reader, client)
            result = build_report(store)
            assert result["complete"] is True
            failures = result["historical_stage_failures"]
            assert isinstance(failures, dict) and failures.get("mnemotrace:ingest") == 1
            assert result["retained_spaces"] == [
                {
                    "question_ids": ["q2"],
                    "space_name": scope,
                    "space_id": SECOND_SPACE_ID,
                }
            ]
            store.export()
    rows = (directory / "retrieve.jsonl").read_text(encoding="utf-8").splitlines()
    assert [(row["question_id"], row["space_id"]) for row in map(json.loads, rows)] == [
        ("q1", SPACE_ID),
        ("q2", SECOND_SPACE_ID),
    ]
    assert (
        operation_reads
        == {
            "space": [],
            "purge": [OPERATION_ID],
            "session": [OPERATION_ID, second_op],
        }[erasure]
    )
    assert api.spaces == {SECOND_SPACE_ID: scope}
    assert api.deleted == ([] if erasure == "space" else [f"/v1/spaces/{SPACE_ID}"])
    if erasure == "session":
        assert session_counts == {SPACE_ID: 2, SECOND_SPACE_ID: 2}
    assert recall_paths == [f"/v1/spaces/{SPACE_ID}/recall"] * 2 + [
        f"/v1/spaces/{SECOND_SPACE_ID}/recall"
    ]

"""验证评测命令的离线行为、续跑与清理。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from eval import __main__ as cli
from eval import runner
from eval.benchmarks.data import Dataset
from eval.config import Config
from eval.contracts import (
    Reference,
    Score,
)
from eval.results import provenance, report
from eval.results.artifacts import Store
from eval.results.report import build_report
from eval.runner import (
    preflight,
    reader_for,
)
from tests.eval.support import (
    OTHER_SPACE_ID,
    OWNER_ID,
    SECOND_SPACE_ID,
    SPACE_ID,
    THIRD_SPACE_ID,
    FakeEvalApi,
    execute,
    make_manifest,
)


def test_cli_offline_commands_do_not_create_http_clients(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """预检、校验和报告通过本地入口执行，且不会连接服务。"""
    run_root = tmp_path / "runs"
    monkeypatch.setattr(cli, "_RUNS", run_root)
    monkeypatch.setattr(cli, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(
        httpx, "Client", lambda **_: pytest.fail("离线命令创建了 HTTP 客户端")
    )
    file = tmp_path / "fixture.toml"
    file.write_text(
        'benchmark = "longmemeval-s"\ndata_dir = "."\nbackends = ["full-context"]\n'
        '[reader]\ncontext_tokens = 2000\nbase_url = "http://127.0.0.1:8001/v1"\n'
        'model = "reader"\n[judge]\nbase_url = "http://127.0.0.1:8002/v1"\nmodel = "judge"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["eval", "prepare", "--config", str(file)])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)["question_ids"] == ["q1"]
    with Store.create(
        run_root, make_manifest(config, dataset, dataset.cases), dataset.cases
    ) as store:
        directory = store.directory
    for command in ("validate", "report"):
        monkeypatch.setattr("sys.argv", ["eval", command, "--run-dir", str(directory)])
        assert cli.main() == 1
        assert not json.loads(capsys.readouterr().out)["complete"]
    assert (directory / "report.json").is_file()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("fingerprint", "评测配置或代码已变化"),
        ("context", "题目 q1 的全文请求超出模型窗口"),
    ],
)
def test_cli_resume_validates_locally_before_connecting(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    message: str,
) -> None:
    """本地续跑条件不满足时直接报告原因。"""
    if failure == "context":
        config = config.model_copy(
            update={"reader": config.reader.model_copy(update={"context_tokens": 50})}
        )
    manifest = make_manifest(config, dataset, dataset.cases)
    with Store.create(tmp_path, manifest, dataset.cases) as store:
        directory = store.directory
    if failure == "fingerprint":
        monkeypatch.setattr(runner, "code_fingerprint", lambda: "0" * 64)
    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr(runner, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(
        httpx, "Client", lambda **_: pytest.fail("本地校验失败后创建了 HTTP 客户端")
    )
    monkeypatch.setattr(
        "sys.argv",
        ["eval", "resume", "--run-dir", str(directory), "--from-stage", "score"],
    )
    assert cli.main() == 2
    assert message in capsys.readouterr().out
    assert not (directory / "report.json").exists()


@pytest.mark.parametrize("with_judge_config", [False, True])
def test_personamem_does_not_call_judge_when_rescoring(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    with_judge_config: bool,
) -> None:
    """首次判分和续跑重算都只使用回答模型的选项字母。"""
    assert config.judge is not None
    unused_key = "MNEMOTRACE_EVAL_TEST_UNUSED_JUDGE_KEY"
    monkeypatch.delenv(unused_key, raising=False)
    judge_config = config.judge.model_copy(update={"key_env": unused_key})
    config = Config.model_validate(
        {
            **config.model_dump(),
            "benchmark": "personamem-v2",
            "backends": ("full-context",),
            "judge": judge_config if with_judge_config else None,
        }
    )
    case = dataset.cases[0]
    case = replace(
        case,
        query=replace(case.query, choices=("CSV", "XLSX", "PDF", "JSON")),
        reference=Reference("explicit", "XLSX", correct_choice="B"),
    )
    dataset = replace(dataset, cases=(case,))
    api = FakeEvalApi()

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.port == 8001
        response = api.handle(request).json()
        response["choices"][0]["message"]["content"] = "B"
        return httpx.Response(200, json=response)

    client_type = httpx.Client
    with (
        client_type(transport=httpx.MockTransport(handle)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, (case,)), (case,)
        ) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        saved = store.get("full-context", case.id, "score")
        assert saved is not None and Score.model_validate(saved.payload).correct
        directory = store.directory

    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr(runner, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **options: client_type(transport=httpx.MockTransport(handle), **options),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["eval", "resume", "--run-dir", str(directory), "--from-stage", "score"],
    )
    assert cli.main() == 0
    assert len(api.reader_prompts) == 1
    result = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    assert result["verdict_format"] == "option_letter"
    assert result["actual_judge_models"] == []
    group = result["backends"]["full-context"]
    assert group["qa"]["correct"] == 1 and group["judge_usage"]["requests"] == 0


def test_cli_keeps_spaces_by_default(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """召回超时后可检查保留空间，清理后只续跑缺失召回。"""
    first = dataset.cases[0]
    dataset = replace(
        dataset,
        release=dataset.release.model_copy(update={"question_count": 2}),
        cases=(first, replace(first, id="q2", history_id="history-2")),
        histories={
            **dataset.histories,
            "history-2": dataset.histories[first.history_id],
        },
    )
    file = tmp_path / "fixture.toml"
    file.write_text(
        'benchmark = "longmemeval-s"\ndata_dir = "."\n'
        'question_ids = ["q1", "q2"]\n'
        '[reader]\ncontext_tokens = 2000\nbase_url = "http://127.0.0.1:8001/v1"\nmodel = "reader"\n'
        '[judge]\nbase_url = "http://127.0.0.1:8002/v1"\nmodel = "judge"\n'
        '[mnemotrace]\nbase_url = "http://127.0.0.1:8000"\nversion = "fixture"\n'
        'write_model = "writer"\ndecision_model = "decision"\nembedding_model = "embedder"\n'
        'rerank = false\nkey_env = "EVAL_FIXTURE_MNEMOTRACE_KEY"\n',
        encoding="utf-8",
    )
    api = FakeEvalApi(fail_recall=False)
    identity_available = False
    account_key = "fixture-original-key"
    key_env = "EVAL_FIXTURE_MNEMOTRACE_KEY"
    memory_calls: list[str] = []
    monkeypatch.setenv(key_env, account_key)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8000:
            path = request.url.path
            memory_calls.append(path)
            assert request.headers["Authorization"] == f"Bearer {account_key}"
            if path == "/v1/me":
                if not identity_available:
                    return httpx.Response(404)
                # 同一命令的空间请求继续使用已核对的凭据。
                monkeypatch.setenv(key_env, "fixture-unrelated-key")
        if request.url.path == f"/v1/spaces/{SECOND_SPACE_ID}/recall":
            raise httpx.ReadTimeout("second recall timeout", request=request)
        return api.handle(request)

    transport = httpx.MockTransport(handle)
    client_type = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client_type(transport=transport, **kwargs)
    )
    run_root = tmp_path / "runs"
    monkeypatch.setattr(cli, "_RUNS", run_root)
    monkeypatch.setattr(cli, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(runner, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(runner, "source_commit", lambda _: "fixture-commit")
    monkeypatch.setattr(
        report, "committed_fingerprint", lambda _: provenance.code_fingerprint()
    )

    monkeypatch.setattr("sys.argv", ["eval", "run", "--config", str(file)])
    assert cli.main() == 2
    assert memory_calls == ["/v1/me"] and not run_root.exists()
    memory_calls.clear()
    identity_available = True
    assert cli.main() == 1
    assert memory_calls[0] == "/v1/me" and memory_calls.count("/v1/me") == 1
    (directory,) = run_root.iterdir()
    assert {p.name for p in directory.iterdir() if p.name != ".lock"} == {
        "run.sqlite3",
        "report.json",
    }
    monkeypatch.setattr("sys.argv", ["eval", "report", "--run-dir", str(directory)])
    assert cli.main() == 1
    results_file = directory / "results.jsonl"
    snapshot = results_file.read_bytes()
    rows = [json.loads(line) for line in snapshot.splitlines()]
    assert len(rows) == 5 and all(row["question_id"] in {"q1", "q2"} for row in rows)
    assert all(
        row["question_id"] == "q1" for row in rows if row["backend"] == "mnemotrace"
    )
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["keep_spaces"] is True
    assert "mnemotrace_owner_id" not in manifest and OWNER_ID not in json.dumps(
        manifest
    )
    with Store.open(directory) as store:
        assert store.manifest.mnemotrace_owner_id == OWNER_ID
    report_file = directory / "report.json"
    original = json.loads(report_file.read_text(encoding="utf-8"))
    assert OWNER_ID not in json.dumps(original)
    assert original["complete"] is False
    assert original["publishable"] is False
    assert original["pending_cleanup_count"] == 0
    assert original["retained_spaces"] == [
        {
            "question_ids": ["q1"],
            "space_name": api.spaces[SPACE_ID],
            "space_id": SPACE_ID,
        },
        {
            "question_ids": [],
            "space_name": api.spaces[SECOND_SPACE_ID],
            "space_id": SECOND_SPACE_ID,
        },
    ]

    api.spaces[SECOND_SPACE_ID] = "renamed-after-ingest"
    account_key = "fixture-rotated-key"
    monkeypatch.setenv(key_env, account_key)
    memory_calls.clear()
    resume = ["eval", "resume", "--run-dir", str(directory)]
    monkeypatch.setattr("sys.argv", [*resume, "--from-stage", "answer"])
    assert cli.main() == 2
    assert not memory_calls
    assert json.loads(report_file.read_text(encoding="utf-8")) == original
    assert len(api.reader_prompts) == 5
    assert len(api.remember_keys) == 3 and not api.deleted

    export = ["eval", "export", "--run-dir", str(directory)]
    monkeypatch.setattr("sys.argv", export)
    assert cli.main() == 1

    api.fail_delete = True
    cleanup_command = ["eval", "cleanup", "--run-dir", str(directory)]
    monkeypatch.setattr("sys.argv", cleanup_command)
    monkeypatch.setenv(key_env, account_key)
    assert cli.main() == 1
    pending = json.loads(report_file.read_text(encoding="utf-8"))
    assert pending["retained_spaces"] == []
    assert pending["pending_cleanup_count"] == 2
    assert not api.deleted

    api.fail_delete = False
    monkeypatch.setenv(key_env, account_key)
    memory_calls.clear()
    assert cli.main() == 0
    assert memory_calls[0] == "/v1/me" and memory_calls.count("/v1/me") == 1
    cleaned = json.loads(report_file.read_text(encoding="utf-8"))
    assert cleaned["complete"] is False
    assert cleaned["retained_spaces"] == []
    assert cleaned["pending_cleanup_count"] == 0
    assert set(api.deleted) == {
        f"/v1/spaces/{SPACE_ID}",
        f"/v1/spaces/{SECOND_SPACE_ID}",
    }
    monkeypatch.setenv(key_env, account_key)
    monkeypatch.setattr("sys.argv", resume)
    assert cli.main() == 0
    resumed = json.loads(report_file.read_text(encoding="utf-8"))
    assert resumed["complete"] is True
    assert resumed["retained_spaces"] == [
        {
            "question_ids": ["q2"],
            "space_name": original["retained_spaces"][1]["space_name"],
            "space_id": THIRD_SPACE_ID,
        }
    ]
    assert api.created == [SPACE_ID, SECOND_SPACE_ID, THIRD_SPACE_ID]
    assert len(api.reader_prompts) == 6 and len(api.remember_keys) == 4
    assert results_file.read_bytes() == snapshot

    monkeypatch.setattr("sys.argv", export)
    assert cli.main() == 1
    monkeypatch.setenv(key_env, account_key)
    monkeypatch.setattr("sys.argv", cleanup_command)
    assert cli.main() == 0
    monkeypatch.setattr("sys.argv", export)
    assert cli.main() == 0


def test_cli_can_automatically_clean_spaces(
    tmp_path: Path, config: Config, dataset: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式关闭保留时，成功运行的空间自动清理。"""
    api = FakeEvalApi(fail_recall=False)
    client_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **opts: client_type(transport=httpx.MockTransport(api.handle), **opts),
    )
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    monkeypatch.setattr(cli, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["eval", "run", "--config", "fixture.toml", "--no-keep-spaces"]
    )

    assert cli.main() == 0
    (directory,) = tmp_path.iterdir()
    with Store.open(directory) as store:
        assert store.manifest.keep_spaces is False
        assert not store.active()
    assert api.deleted == [f"/v1/spaces/{SPACE_ID}"]


@pytest.mark.parametrize("command", ["cleanup", "resume"])
@pytest.mark.parametrize(
    "identity",
    ["different", "unavailable", "unauthorized", "timeout", "invalid"],
)
def test_cli_preserves_run_when_account_cannot_be_verified(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    identity: str,
) -> None:
    """账号未核实前禁止远端空间请求和本地清理、回退。"""
    api = FakeEvalApi(fail_recall=command == "resume", fail_delete=command == "resume")
    manifest = make_manifest(
        config, dataset, dataset.cases, keep_spaces=command == "cleanup"
    )
    client_type = httpx.Client
    with (
        client_type(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(tmp_path, manifest, dataset.cases) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        store.write_json("report.json", build_report(store))
        directory = store.directory
    database = directory / "run.sqlite3"
    report_path = directory / "report.json"
    previous_report = report_path.read_bytes()
    previous_database = database.read_bytes()
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert request.method == "GET" and request.url.path == "/v1/me"
        if identity == "different":
            return httpx.Response(200, json={"owner_id": "fixture-other-owner"})
        if identity == "unavailable":
            return httpx.Response(404)
        if identity == "unauthorized":
            return httpx.Response(401)
        if identity == "timeout":
            raise httpx.ReadTimeout("identity request timeout", request=request)
        return httpx.Response(200, json={"owner_id": " "})

    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr(runner, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **opts: client_type(transport=httpx.MockTransport(handle), **opts),
    )
    options = (
        ["--from-stage", "score"] if command == "resume" else ["--confirm-settled"]
    )
    monkeypatch.setattr(
        "sys.argv", ["eval", command, "--run-dir", str(directory), *options]
    )
    assert cli.main() == 2
    assert requests == ["/v1/me"]
    assert database.read_bytes() == previous_database
    assert report_path.read_bytes() == previous_report
    assert set(api.spaces) == {SPACE_ID} and not api.deleted


@pytest.mark.parametrize("failure", ["interrupt", "report_write"])
def test_cli_cleanup_invalidates_report_before_deleting_renamed_space(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """报告先失效，之后才按已确认的 ID 清理改名空间。"""
    api = FakeEvalApi(fail_recall=False)
    client_type = httpx.Client
    with (
        client_type(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(
            tmp_path,
            make_manifest(config, dataset, dataset.cases, keep_spaces=True),
            dataset.cases,
        ) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        original = build_report(store)
        assert original["complete"] and original["retained_spaces"]
        store.write_json("report.json", original)
        directory = store.directory

    report_path = directory / "report.json"
    api.spaces[OTHER_SPACE_ID] = api.spaces[SPACE_ID]
    api.spaces[SPACE_ID] = "renamed"
    interrupted = failure == "interrupt"

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me":
            return api.handle(request)
        assert (
            request.method == "DELETE" and request.url.path == f"/v1/spaces/{SPACE_ID}"
        )
        if interrupted:
            raise KeyboardInterrupt
        return api.handle(request)

    def fail_report(*_: object) -> None:
        raise OSError("cannot replace report")

    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **opts: client_type(transport=httpx.MockTransport(handle), **opts),
    )
    command = ["eval", "cleanup", "--run-dir", str(directory)]
    monkeypatch.setattr("sys.argv", command)
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            cli.main()
        invalidated = json.loads(report_path.read_text(encoding="utf-8"))
        assert invalidated["complete"] is False and invalidated["publishable"] is False
        assert invalidated["errors"] == ["清理结果待确认"]
        with Store.open(directory) as store:
            assert build_report(store)["pending_cleanup_count"] == 1
        monkeypatch.setattr(
            "sys.argv",
            ["eval", "export", "--run-dir", str(directory)],
        )
        assert cli.main() == 1
    else:
        with monkeypatch.context() as patch:
            patch.setattr(Store, "write_json", fail_report)
            assert cli.main() == 2
        assert json.loads(report_path.read_text(encoding="utf-8")) == original
        with Store.open(directory) as store:
            assert build_report(store)["pending_cleanup_count"] == 0
            assert store.retained_spaces()

    assert not api.deleted
    interrupted = False
    monkeypatch.setattr("sys.argv", command)
    assert cli.main() == 0
    final = json.loads(report_path.read_text(encoding="utf-8"))
    assert final["complete"] and final["pending_cleanup_count"] == 0
    assert set(api.spaces) == {OTHER_SPACE_ID}


@pytest.mark.parametrize(
    ("update", "exclude", "message"),
    [
        pytest.param(
            {"protocol_version": "mnemotrace-eval-3"},
            set(),
            "评测协议版本不匹配，当前仅接受 mnemotrace-eval-1",
            id="old-protocol",
        ),
        pytest.param({}, {"keep_spaces"}, "keep_spaces", id="missing-keep-spaces"),
        pytest.param({}, {"started_at"}, "started_at", id="legacy-eval-1"),
        pytest.param(
            {"started_at": "2026-01-01T00:00:00"}, set(), "started_at", id="naive-time"
        ),
        pytest.param(
            {"mnemotrace_owner_id": None},
            {"started_at"},
            "started_at",
            id="legacy-baseline",
        ),
        pytest.param(
            {}, {"mnemotrace_owner_id"}, "mnemotrace_owner_id", id="missing-owner-field"
        ),
        pytest.param(
            {"mnemotrace_owner_id": None},
            set(),
            "评测输入格式无效",
            id="unbound-mnemotrace",
        ),
    ],
)
def test_cli_rejects_incompatible_manifest_before_processing(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    update: dict[str, str | None],
    exclude: set[str],
    message: str,
) -> None:
    """运行清单不符合当前契约时，命令在连接或导出前终止。"""
    manifest = make_manifest(config, dataset, dataset.cases)
    payload = manifest.model_dump(mode="json", exclude=exclude)
    payload.update(update)
    if "started_at" in exclude and "mnemotrace_owner_id" in update:
        payload["config"].update(backends=["bm25"], mnemotrace=None)
    if "protocol_version" in update:
        payload["config"]["mnemotrace"]["max_source_chars"] = 8000
    invalid_manifest = json.dumps(payload)
    with Store.create(tmp_path, manifest, dataset.cases) as store:
        directory = store.directory
    database = directory / "run.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE manifest SET value=?", (invalid_manifest,))
    previous_database = database.read_bytes()
    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr(
        httpx, "Client", lambda **_: pytest.fail("清单校验失败后创建了 HTTP 客户端")
    )
    for command in ("report", "validate", "resume", "cleanup"):
        monkeypatch.setattr("sys.argv", ["eval", command, "--run-dir", str(directory)])
        assert cli.main() == 2
        assert message in capsys.readouterr().out
    assert database.read_bytes() == previous_database
    assert not (directory / "report.json").exists()
    assert not (directory / "results.jsonl").exists()


def test_cli_failed_rewind_invalidates_previous_report(
    tmp_path: Path, config: Config, dataset: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重跑回退后执行异常时，已完成的旧报告立即失效。"""
    config = config.model_copy(update={"backends": ("full-context",)})
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr("eval.runner.load_dataset", lambda *_: dataset)
    with (
        httpx.Client(transport=httpx.MockTransport(FakeEvalApi().handle)) as client,
        Store.create(tmp_path, make_manifest(config, dataset, cases), cases) as store,
    ):
        execute(store, dataset, reader, client)
        report = build_report(store)
        assert report["complete"]
        store.write_json("report.json", report)
        directory = store.directory

    path = directory / "report.json"

    def fail(*_: object, **_kwargs: object) -> None:
        assert not json.loads(path.read_text(encoding="utf-8"))["complete"]
        raise ValueError("模拟回退后的启动异常")

    monkeypatch.setattr(cli, "execute", fail)
    monkeypatch.setattr(
        "sys.argv",
        ["eval", "resume", "--run-dir", str(directory), "--from-stage", "answer"],
    )
    assert cli.main() == 2
    report = json.loads(path.read_text(encoding="utf-8"))
    assert not report["complete"] and not report["publishable"]
    assert report["errors"] == ["缺少 2 条阶段记录"]
    assert not (directory / "results.jsonl").exists()

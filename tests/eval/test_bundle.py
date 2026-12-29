"""通过 CLI 验证公开包的完整性和离线报告重算。"""

import json
import shutil
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from eval import __main__ as cli
from eval import runner
from eval.benchmarks.data import Dataset
from eval.config import Config, ReaderModel
from eval.results import report
from eval.results.artifacts import Manifest, Store
from eval.usage import CaptureEnd, WriteCall
from tests.eval.support import OPERATION_ID, FakeEvalApi, execute, make_manifest


@pytest.fixture
def completed_run(
    tmp_path: Path, config: Config, dataset: Dataset, monkeypatch: pytest.MonkeyPatch
) -> Path:
    assert config.mnemotrace
    config = config.model_copy(
        update={
            "mnemotrace": config.mnemotrace.model_copy(
                update={
                    "include_source_messages": True,
                    "rerank": True,
                    "rerank_model": "fixture-reranker",
                    "write_input_usd_per_million": 1.0,
                    "write_output_usd_per_million": 2.0,
                    "decision_input_usd_per_million": 0.5,
                    "embedding_input_usd_per_million": 0.1,
                }
            )
        }
    )
    root = tmp_path / "runs"
    monkeypatch.setattr(cli, "_RUNS", root)
    monkeypatch.setattr(runner, "code_fingerprint", lambda: "a" * 64)
    monkeypatch.setattr(runner, "source_commit", lambda _: "b" * 40)
    monkeypatch.setattr(report, "committed_fingerprint", lambda _: "a" * 64)
    api = FakeEvalApi(fail_recall=False, rerank=True)
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(
            root, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        execute(store, dataset, runner.reader_for(config), client)
        return store.directory


@pytest.fixture
def published_bundle(
    completed_run: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Path:
    monkeypatch.setattr("sys.argv", ["eval", "export", "--run-dir", str(completed_run)])
    assert cli.main() == 0
    label, path = capsys.readouterr().out.strip().split("=", 1)
    assert label == "bundle_dir"
    assert Path(path).parent == completed_run
    copied = shutil.copytree(path, tmp_path / "shared-copy")
    monkeypatch.setattr(Store, "open", lambda _: pytest.fail("公开校验访问了 SQLite"))
    monkeypatch.setattr(httpx, "Client", lambda **_: pytest.fail("公开校验连接了服务"))
    monkeypatch.setattr(
        "sys.argv", ["eval", "validate", "--for-publication", str(copied)]
    )
    return copied


def _refresh_digest(directory: Path, name: str, records: int) -> None:
    path = directory / "bundle.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["files"][name] = {
        "sha256": sha256((directory / name).read_bytes()).hexdigest(),
        "records": records,
    }
    path.write_text(json.dumps(index), encoding="utf-8")


def test_import_and_recompute_write_cost_from_public_events(
    completed_run: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """导入不访问服务，公开包不依赖本地 Worker 文件或 SQLite。"""
    monkeypatch.setattr(httpx, "Client", lambda **_: pytest.fail("离线命令访问服务"))
    args = ["eval", "import-usage", "--run-dir", str(completed_run)]
    for i, model in enumerate(["writer", "embedder", "decision"]):
        path = tmp_path / f"private-worker-{i}.jsonl"
        call = WriteCall(
            operation_id=OPERATION_ID,
            attempt_id=f"{i:032x}",
            model=model,
            mode=("json_object", "embedding", "noul")[i],
            prompt_tokens=10,
            completion_tokens=2 if i == 0 else None,
            elapsed_ms=1,
            outcome="ok",
        )
        path.write_text(
            call.model_dump_json()
            + "\n"
            + CaptureEnd(requests=1, errors=0).model_dump_json()
            + "\n",
            encoding="utf-8",
        )
        args.extend(["--usage-file", str(path)])
    monkeypatch.setattr("sys.argv", args)
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)["imported"] == 3
    local = json.loads((completed_run / "report.json").read_bytes())
    assert local["backends"]["mnemotrace"]["total_write_cost_usd"] == pytest.approx(
        20e-6
    )
    assert local["backends"]["mnemotrace"]["decision_usage"][
        "cost_usd"
    ] == pytest.approx(5e-6)
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)["duplicates"] == 3
    monkeypatch.setattr("sys.argv", ["eval", "export", "--run-dir", str(completed_run)])
    assert cli.main() == 0
    bundle = Path(capsys.readouterr().out.strip().split("=", 1)[1])
    assert b"private-worker" not in (bundle / "events.jsonl").read_bytes()
    monkeypatch.setattr(Store, "open", lambda _: pytest.fail("离线校验访问 SQLite"))
    monkeypatch.setattr(
        "sys.argv", ["eval", "validate", "--for-publication", str(bundle)]
    )
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == local


def test_public_manifest_omits_new_local_only_model_settings(
    config: Config, dataset: Dataset
) -> None:
    class LocalModel(ReaderModel):
        local_profile: str = "fixture-profile"

    class LocalConfig(Config):
        reader: LocalModel

    class LocalManifest(Manifest):
        config: LocalConfig

    manifest = LocalManifest.model_validate(
        make_manifest(config, dataset, dataset.cases).model_dump()
    )

    assert manifest.config.reader.local_profile == "fixture-profile"
    public = manifest.public().model_dump(mode="json")
    assert "local_profile" not in public["config"]["reader"]
    assert public["config"]["reader"]["model"] == config.reader.model


def test_validate_exported_copy(
    published_bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert {path.name for path in published_bundle.iterdir()} == {
        "bundle.json",
        "manifest.json",
        "questions.jsonl",
        "events.jsonl",
        "results.jsonl",
        "report.json",
    }
    index = json.loads((published_bundle / "bundle.json").read_bytes())
    assert index.keys() == {"run_id", "registered_spaces", "files"}
    manifest = json.loads(
        (published_bundle / "manifest.json").read_text(encoding="utf-8")
    )
    assert "mnemotrace_owner_id" not in manifest
    assert "data_dir" not in manifest["config"]
    assert manifest["protocol_version"] == "mnemotrace-eval-1"
    assert manifest["config"]["mnemotrace"]["rerank_model"] == "fixture-reranker"
    assert manifest["config"]["history_concurrency"] == 1
    assert manifest["config"]["answer_score_concurrency"] == 2
    assert manifest["config"]["answer_score_queue_capacity"] == 10
    for name in ("reader", "judge", "mnemotrace"):
        assert "base_url" not in manifest["config"][name]
        assert "key_env" not in manifest["config"][name]
    assert cli.main() == 0
    rebuilt = json.loads(capsys.readouterr().out)
    assert rebuilt["publishable"] is True
    backend = rebuilt["backends"]["mnemotrace"]
    assert backend["rerank"] == {
        "applied": 1,
        "not_applied": 0,
        "application_rate": 1.0,
    }
    assert "rerank" not in rebuilt["backends"]["bm25"]
    assert backend["mean_source_tokens"] > 0
    assert backend["source_messages_used"] == 1
    assert rebuilt["backends"]["bm25"]["source_messages_used"] == 0
    assert rebuilt["settings"] == manifest["config"]
    assert rebuilt == json.loads(
        (published_bundle / "report.json").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("baseline_only", [False, True])
def test_reject_legacy_eval_1_bundle(
    published_bundle: Path, capsys: pytest.CaptureFixture[str], baseline_only: bool
) -> None:
    path = published_bundle / "manifest.json"
    manifest = json.loads(path.read_bytes())
    del manifest["started_at"]
    if baseline_only:
        manifest["config"].update(backends=["bm25"], mnemotrace=None)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    _refresh_digest(published_bundle, "manifest.json", records=1)
    assert cli.main() == 2
    assert "started_at" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    ["missing_file", "empty_file", "wrong_count", "old_protocol", "other_report"],
)
def test_validate_rejects_invalid_bundle_files(
    published_bundle: Path, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    scores = published_bundle / "results.jsonl"
    if change == "missing_file":
        scores.unlink()
        message = "文件清单不完整"
    elif change == "empty_file":
        scores.write_bytes(b"")
        message = "校验和或记录数不匹配 results.jsonl"
    elif change == "wrong_count":
        _refresh_digest(published_bundle, "results.jsonl", records=4)
        message = "校验和或记录数不匹配 results.jsonl"
    elif change == "old_protocol":
        path = published_bundle / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["protocol_version"] = "mnemotrace-eval-3"
        manifest["config"]["mnemotrace"]["max_source_chars"] = 8000
        path.write_text(json.dumps(manifest), encoding="utf-8")
        _refresh_digest(published_bundle, "manifest.json", records=1)
        message = "评测协议版本不匹配，当前仅接受 mnemotrace-eval-1"
    else:
        path = published_bundle / "report.json"
        result = json.loads(path.read_text(encoding="utf-8"))
        result["run_id"] = "c" * 32
        path.write_text(json.dumps(result), encoding="utf-8")
        _refresh_digest(published_bundle, "report.json", records=1)
        message = "报告与逐题重算结果不一致"
    assert cli.main() == 2
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("missing_row", "缺少 3 条阶段记录"),
        ("missing_stage", "缺少 1 条阶段记录"),
        ("duplicate", "逐题记录重复或顺序错误"),
        ("out_of_order", "逐题记录重复或顺序错误"),
        ("altered_source", "阶段记录无效"),
        ("missing_rerank", "阶段记录无效"),
        ("degraded", "阶段记录无效"),
        ("wrong_sources", "原文或回答上下文"),
        ("invalid_rank", "装入候选的排名越界或顺序错误"),
        ("missing_rank", "回答上下文与装入候选不一致"),
        ("wrong_verdict", "评分与原始输出不一致"),
    ],
)
def test_validate_checks_results_even_with_valid_digest(
    published_bundle: Path,
    capsys: pytest.CaptureFixture[str],
    change: str,
    message: str,
) -> None:
    path = published_bundle / "results.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    if change == "missing_row":
        rows.pop(0)
    elif change in {"missing_rerank", "degraded"}:
        row = next(row for row in rows if row["backend"] == "mnemotrace")
        raw = row["retrieve"]["payload"]["raw"]
        if change == "missing_rerank":
            del raw["rerank_applied"]
        else:
            raw["degraded_reasons"] = ["reranker_timeout"]
    elif change == "altered_source":
        row = next(row for row in rows if row["backend"] == "mnemotrace")
        row["retrieve"]["payload"]["source_messages"][0]["content"] = "tampered"
    elif change in {"invalid_rank", "missing_rank"}:
        row = next(row for row in rows if row["backend"] == "bm25")
        row["answer"]["payload"]["used_candidate_ranks"] = (
            [0] if change == "invalid_rank" else []
        )
    elif change == "wrong_sources":
        row = next(row for row in rows if row["backend"] == "mnemotrace")
        row["answer"]["payload"]["used_source_ids"] = []
    elif change == "missing_stage":
        del rows[0]["score"]
    elif change == "duplicate":
        rows.insert(0, rows[0])
    elif change == "out_of_order":
        rows[0], rows[1] = rows[1], rows[0]
    else:
        score = rows[0]["score"]["payload"]
        score["correct"] = not score["correct"]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    _refresh_digest(published_bundle, "results.jsonl", records=len(rows))
    assert cli.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["publishable"] is False
    assert any(message in error for error in result["errors"])


def test_validate_rejects_insufficient_rank_budget_even_with_valid_digest(
    published_bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = published_bundle / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["config"]["top_k"] = 3
    path.write_text(json.dumps(manifest), encoding="utf-8")
    _refresh_digest(published_bundle, "manifest.json", records=1)

    assert cli.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["publishable"] is False
    assert result["errors"] == ["检索排名指标要求 top_k 至少为 10，当前为 3"]


def test_interrupted_export_leaves_no_publication_directory(
    completed_run: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = Store.export

    def interrupt(store: Store, directory: Path | None = None) -> None:
        export(store, directory)
        raise OSError("fixture interruption before publication")

    monkeypatch.setattr(Store, "export", interrupt)
    monkeypatch.setattr("sys.argv", ["eval", "export", "--run-dir", str(completed_run)])
    assert cli.main() == 2
    assert not list(completed_run.glob("*publication-*"))

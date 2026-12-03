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
from eval.config import Config, Model
from eval.results import report
from eval.results.artifacts import Manifest, Store
from tests.eval.support import FakeEvalApi, execute, make_manifest


@pytest.fixture
def completed_run(
    tmp_path: Path, config: Config, dataset: Dataset, monkeypatch: pytest.MonkeyPatch
) -> Path:
    root = tmp_path / "runs"
    monkeypatch.setattr(cli, "_RUNS", root)
    monkeypatch.setattr(runner, "code_fingerprint", lambda: "a" * 64)
    monkeypatch.setattr(runner, "source_commit", lambda _: "b" * 40)
    monkeypatch.setattr(report, "committed_fingerprint", lambda _: "a" * 64)
    api = FakeEvalApi(fail_recall=False)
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


def test_public_manifest_omits_new_local_only_model_settings(
    config: Config, dataset: Dataset
) -> None:
    class LocalModel(Model):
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
    assert not list(published_bundle.glob("*.sqlite3"))
    manifest = json.loads(
        (published_bundle / "manifest.json").read_text(encoding="utf-8")
    )
    assert "mnemotrace_owner_id" not in manifest
    assert "data_dir" not in manifest["config"]
    assert manifest["protocol_version"] == "mnemotrace-eval-2"
    assert manifest["config"]["history_concurrency"] == 1
    assert manifest["config"]["answer_score_concurrency"] == 2
    assert manifest["config"]["answer_score_queue_capacity"] == 10
    for name in ("reader", "judge", "mnemotrace"):
        assert "base_url" not in manifest["config"][name]
        assert "key_env" not in manifest["config"][name]
    assert cli.main() == 0
    rebuilt = json.loads(capsys.readouterr().out)
    assert rebuilt["publishable"] is True
    assert rebuilt["settings"] == manifest["config"]
    assert rebuilt == json.loads(
        (published_bundle / "report.json").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize(
    "change", ["missing_file", "empty_file", "wrong_count", "other_report"]
)
def test_validate_rejects_invalid_bundle_files(
    published_bundle: Path, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    scores = published_bundle / "score.jsonl"
    if change == "missing_file":
        scores.unlink()
        message = "文件清单不完整"
    elif change == "empty_file":
        scores.write_bytes(b"")
        message = "校验和或记录数不匹配 score.jsonl"
    elif change == "wrong_count":
        _refresh_digest(published_bundle, "score.jsonl", records=4)
        message = "校验和或记录数不匹配 score.jsonl"
    else:
        path = published_bundle / "report.json"
        result = json.loads(path.read_text(encoding="utf-8"))
        result["run_id"] = "c" * 32
        path.write_text(json.dumps(result), encoding="utf-8")
        _refresh_digest(published_bundle, "report.json", records=1)
        message = "报告与逐题重算结果不一致"
    assert cli.main() == 2
    assert message in capsys.readouterr().out


def test_validate_checks_same_run_stage_coverage_even_with_valid_digest(
    published_bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = published_bundle / "score.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[1:]))
    _refresh_digest(published_bundle, "score.jsonl", records=len(lines) - 1)
    assert cli.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["publishable"] is False
    assert result["errors"] == ["缺少 1 条阶段记录"]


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

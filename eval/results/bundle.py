"""提交完整的公开评测包，并从包内文件离线重算报告。"""

import json
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, BinaryIO

from pydantic import Field, JsonValue, TypeAdapter

from ..contracts import Case, EvaluationError, Record
from .artifacts import (
    Event,
    PublicManifest,
    QuestionResult,
    RetainedSpace,
    Store,
    run_id,
    write_json,
)
from .report import build_report

_INDEX = "bundle.json"
_FILES = (
    "manifest.json",
    "questions.jsonl",
    "events.jsonl",
    "results.jsonl",
    "report.json",
)
_CASE = TypeAdapter(Case)
_EVENT = TypeAdapter(Event)
_JSON = TypeAdapter(JsonValue)


class _FileEntry(Record):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    records: Annotated[int, Field(strict=True, ge=0)]


class _BundleIndex(Record):
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    registered_spaces: Annotated[int, Field(strict=True, ge=0)]
    files: dict[str, _FileEntry]


def export_bundle(store: Store) -> tuple[Path | None, dict[str, object]]:
    """在运行锁内导出同一快照，全部写完后提交公开目录。"""
    result = build_report(store)
    if not result["publishable"]:
        return None, result
    destination = store.directory / f"publication-{run_id()}"
    with TemporaryDirectory(dir=store.directory, prefix=".publication-") as temporary:
        staging = Path(temporary) / "bundle"
        staging.mkdir()
        store.export(staging)
        write_json(staging / "report.json", result)
        index = _BundleIndex(
            run_id=store.manifest.id,
            registered_spaces=len(store.active()),
            files={name: _file_entry(staging / name) for name in _FILES},
        )
        write_json(staging / _INDEX, index.model_dump(mode="json"))
        staging.rename(destination)
    return destination, result


def _file_entry(path: Path) -> _FileEntry:
    with path.open("rb") as file:
        if path.suffix == ".json":
            return _FileEntry(sha256=file_digest(file, "sha256").hexdigest(), records=1)
        digest = sha256()
        count = 0
        for line in file:
            digest.update(line)
            count += 1
        return _FileEntry(sha256=digest.hexdigest(), records=count)


def _checked_json(file: BinaryIO, name: str, entry: _FileEntry) -> bytes:
    raw = file.read()
    if entry.records != 1 or sha256(raw).hexdigest() != entry.sha256:
        raise EvaluationError(f"公开评测包校验和或记录数不匹配 {name}")
    return raw


class _Bundle:
    """在顺序读取记录时验证校验和与记录数。"""

    def __init__(self, index: _BundleIndex, files: Mapping[str, BinaryIO]) -> None:
        self._index = index
        self._files = files

    def _lines(self, name: str) -> Iterator[bytes]:
        entry = self._index.files[name]
        digest = sha256()
        count = 0
        for line in self._files[name]:
            digest.update(line)
            count += 1
            yield line
        if digest.hexdigest() != entry.sha256 or count != entry.records:
            raise EvaluationError(f"公开评测包校验和或记录数不匹配 {name}")

    def read_json(self, name: str) -> bytes:
        return _checked_json(self._files[name], name, self._index.files[name])

    def report_manifest(self) -> PublicManifest:
        manifest = PublicManifest.model_validate_json(self.read_json("manifest.json"))
        if manifest.id != self._index.run_id:
            raise EvaluationError("公开评测包与运行清单 ID 不一致")
        return manifest

    def questions(self) -> Iterator[Case]:
        for line in self._lines("questions.jsonl"):
            yield _CASE.validate_json(line)

    def events(self) -> Iterator[Event]:
        for line in self._lines("events.jsonl"):
            yield _EVENT.validate_json(line)

    def results(self) -> Iterator[QuestionResult]:
        for line in self._lines("results.jsonl"):
            yield QuestionResult.model_validate_json(line)

    def space_status(self) -> tuple[list[RetainedSpace], int]:
        return [], self._index.registered_spaces


def _bundle_file(directory: Path, name: str) -> Path:
    path = directory / name
    if path.is_symlink() or not path.is_file() or path.resolve().parent != directory:
        raise EvaluationError(f"公开评测包缺少常规文件 {name}")
    return path


def validate_bundle(directory: Path) -> dict[str, object]:
    """校验包内文件、逐题评分和报告，再返回本次重算结果。"""
    directory = directory.resolve()
    index = _BundleIndex.model_validate_json(
        _bundle_file(directory, _INDEX).read_bytes()
    )
    if index.files.keys() != set(_FILES) or {p.name for p in directory.iterdir()} != {
        _INDEX,
        *_FILES,
    }:
        raise EvaluationError("公开评测包的文件清单不完整或含未声明文件")
    with ExitStack() as stack:
        files = {
            name: stack.enter_context(_bundle_file(directory, name).open("rb"))
            for name in _FILES
        }
        bundle = _Bundle(index, files)
        stored = _JSON.validate_json(bundle.read_json("report.json"))
        result = build_report(bundle)
    if result["publishable"] and json.dumps(stored, sort_keys=True) != json.dumps(
        result, sort_keys=True
    ):
        raise EvaluationError("公开评测包内的报告与逐题重算结果不一致")
    return result

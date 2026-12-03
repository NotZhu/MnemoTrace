"""提交完整的公开评测包，并从包内文件离线重算报告。"""

import json
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, BinaryIO, Literal

from pydantic import Field, JsonValue, TypeAdapter

from ..contracts import BackendName, Case, EvaluationError, Record, ResourceId, Stage
from .artifacts import (
    RESULT_STAGES,
    Event,
    PublicManifest,
    RetainedSpace,
    StageRecord,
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
    *(f"{stage}.jsonl" for stage in RESULT_STAGES),
    "report.json",
)
_CASE = TypeAdapter(Case)
_EVENT = TypeAdapter(Event)
_JSON = TypeAdapter(JsonValue)


class _FileEntry(Record):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    records: Annotated[int, Field(strict=True, ge=0)]


class _BundleIndex(Record):
    format_version: Literal[1]
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    registered_spaces: Annotated[int, Field(strict=True, ge=0)]
    files: dict[str, _FileEntry]


class _StageRow(StageRecord):
    backend: BackendName
    question_id: str
    space_id: ResourceId | None = None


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
            format_version=1,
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


def _checked_lines(
    file: BinaryIO, name: str, entry: _FileEntry
) -> Iterator[tuple[int, bytes]]:
    digest = sha256()
    offset = count = 0
    for line in file:
        digest.update(line)
        count += 1
        yield offset, line
        offset += len(line)
    if digest.hexdigest() != entry.sha256 or count != entry.records:
        raise EvaluationError(f"公开评测包校验和或记录数不匹配 {name}")


class _Bundle:
    """保留阶段行的位置，按题读取，避免把全部上下文载入内存。"""

    def __init__(self, index: _BundleIndex, files: Mapping[str, BinaryIO]) -> None:
        self._index = index
        self._files = files
        self._stage_rows: dict[tuple[str, str, str], tuple[int, bytes]] = {}
        for stage in RESULT_STAGES:
            name = f"{stage}.jsonl"
            for offset, line in self._lines(name):
                row = _StageRow.model_validate_json(line)
                key = (row.backend, row.question_id, stage)
                if key in self._stage_rows:
                    raise EvaluationError(f"公开评测包包含重复阶段记录 {name}")
                self._stage_rows[key] = (offset, sha256(line).digest())

    def _lines(self, name: str) -> Iterator[tuple[int, bytes]]:
        return _checked_lines(self._files[name], name, self._index.files[name])

    def read_json(self, name: str) -> bytes:
        return _checked_json(self._files[name], name, self._index.files[name])

    def report_manifest(self) -> PublicManifest:
        manifest = PublicManifest.model_validate_json(self.read_json("manifest.json"))
        if manifest.id != self._index.run_id:
            raise EvaluationError("公开评测包与运行清单 ID 不一致")
        return manifest

    def questions(self) -> Iterator[Case]:
        for _, line in self._lines("questions.jsonl"):
            yield _CASE.validate_json(line)

    def events(self) -> Iterator[Event]:
        for _, line in self._lines("events.jsonl"):
            yield _EVENT.validate_json(line)

    def stage_keys(self) -> set[tuple[str, str, str]]:
        return set(self._stage_rows)

    def get(
        self, backend: BackendName, question: str, stage: Stage
    ) -> StageRecord | None:
        position = self._stage_rows.get((backend, question, stage))
        if position is None:
            return None
        offset, expected = position
        name = f"{stage}.jsonl"
        file = self._files[name]
        file.seek(offset)
        line = file.readline()
        if sha256(line).digest() != expected:
            raise EvaluationError(f"公开评测包在校验期间发生变化 {name}")
        return _StageRow.model_validate_json(line)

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

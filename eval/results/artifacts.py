"""提供崩溃后可恢复的评测状态和可归档的原始记录。"""

import json
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from functools import wraps
from itertools import groupby
from pathlib import Path
from tempfile import mkstemp
from typing import Concatenate, Self, TextIO, TypedDict
from uuid import uuid4

from filelock import FileLock
from pydantic import (
    AwareDatetime,
    Field,
    JsonValue,
    StrictBool,
    TypeAdapter,
    field_validator,
    model_validator,
)

from ..benchmarks.data import Release
from ..config import Config, PublicConfig
from ..contracts import (
    PROTOCOL_VERSION,
    BackendName,
    Case,
    EvaluationError,
    ModelCall,
    Record,
    Retrieval,
    Stage,
    scoped_name,
)
from ..mnemotrace_contract import ResourceId

_RUN_ID = re.compile(r"[a-f0-9]{32}")
_CASE = TypeAdapter(Case)
RESULT_STAGES = ("retrieve", "answer", "score")


class PublicManifest(Record):
    """固定一次运行使用的数据、代码和预期对照。"""

    id: str
    started_at: AwareDatetime
    protocol_version: str
    config: PublicConfig
    dataset: Release
    code_sha256: str
    source_commit: str | None
    expected_questions: int
    question_ids: tuple[str, ...]
    keep_spaces: StrictBool

    @field_validator("protocol_version")
    @classmethod
    def validate_protocol_version(cls, version: str) -> str:
        """先检查版本，避免旧清单的已删除配置字段掩盖协议错误。"""
        if version != PROTOCOL_VERSION:
            raise EvaluationError(f"评测协议版本不匹配，当前仅接受 {PROTOCOL_VERSION}")
        return version


_PUBLIC_MANIFEST = TypeAdapter(PublicManifest)


class Manifest(PublicManifest):
    """包含续跑与清理所需本地配置的运行清单。"""

    config: Config
    mnemotrace_owner_id: str | None

    @model_validator(mode="after")
    def validate_owner_binding(self) -> Self:
        """确保账号绑定与本次运行的对照组一致。"""
        if ("mnemotrace" in self.config.backends) != (
            self.mnemotrace_owner_id is not None
        ):
            raise ValueError("MnemoTrace 对照组与账号绑定不一致")
        return self

    def public(self) -> PublicManifest:
        """导出可分享的配置和模型参数，隐去本地连接信息。"""
        data = _PUBLIC_MANIFEST.dump_python(self, mode="json", serialize_as_any=False)
        return _PUBLIC_MANIFEST.validate_python(data)


class StageRecord(Record):
    """记录成功阶段的原始载荷和耗时。"""

    seconds: float = Field(ge=0, allow_inf_nan=False)
    payload: JsonValue


class QuestionResult(Record):
    """记录一个对照组在一道题上已提交的阶段。"""

    backend: BackendName
    question_id: str
    retrieve: StageRecord | None = None
    answer: StageRecord | None = None
    score: StageRecord | None = None
    space_id: ResourceId | None = None

    @model_validator(mode="after")
    def validate_stages(self) -> Self:
        if self.retrieve is None and self.answer is None and self.score is None:
            raise ValueError("逐题结果必须包含阶段记录")
        if self.space_id is not None and (
            self.backend != "mnemotrace" or self.retrieve is None
        ):
            raise ValueError("空间 ID 仅适用于 MnemoTrace 召回记录")
        return self


class IngestRecord(Record):
    """记录已写入的空间、原文来源映射和写入回执。"""

    scope: str
    seconds: float = Field(ge=0, allow_inf_nan=False)
    remote_id: ResourceId | None
    source_ids: dict[ResourceId, tuple[str, str]]
    receipts: list[JsonValue]


class RegisteredSpace(Record):
    """记录评测空间的已知标识和创建结果是否仍待确认。"""

    space_id: ResourceId | None
    uncertain: bool


class Event(TypedDict):
    sequence: int
    backend: str
    subject: str
    stage: str
    kind: str
    value: JsonValue


class RetainedSpace(TypedDict):
    """连接已保留空间和对应题目的报告字段。"""

    question_ids: list[str]
    space_name: str
    space_id: str


def _on_sqlite_thread[**P, T](
    method: Callable[Concatenate["Store", P], T],
) -> Callable[Concatenate["Store", P], T]:
    """并发评测期间将整个存储操作交给同一个 SQLite 线程。"""

    @wraps(method)
    def call(store: "Store", /, *args: P.args, **kwargs: P.kwargs) -> T:
        if store._execution is None:
            return method(store, *args, **kwargs)
        executor, worker_store = store._execution
        return executor.submit(method, worker_store, *args, **kwargs).result()

    return call


class Store:
    """用事务提交单题阶段结果和待回收资源。"""

    def __init__(
        self, directory: Path, db: sqlite3.Connection, manifest: Manifest
    ) -> None:
        self.directory = directory
        self._db = db
        self.manifest = manifest
        self._execution: tuple[ThreadPoolExecutor, Store] | None = None

    @contextmanager
    def during_execution(self) -> Iterator[None]:
        """在运行目录锁内启用线程专属连接，退出前等待连接关闭。"""
        assert self._execution is None
        resources = ExitStack()
        with ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="eval-sqlite"
        ) as executor:
            try:
                db = executor.submit(
                    resources.enter_context, _connection(self.directory / "run.sqlite3")
                ).result()
                self._execution = executor, Store(self.directory, db, self.manifest)
                yield
            finally:
                self._execution = None
                executor.submit(resources.close).result()

    @classmethod
    @contextmanager
    def create(
        cls, root: Path, manifest: Manifest, cases: tuple[Case, ...]
    ) -> Iterator[Self]:
        """创建唯一运行目录并写入题目和配置快照。"""
        PublicManifest.validate_protocol_version(manifest.protocol_version)
        if not _RUN_ID.fullmatch(manifest.id):
            raise ValueError("运行 ID 无效")
        directory = root / manifest.id
        directory.mkdir(parents=True, exist_ok=False)
        with (
            FileLock(directory / ".lock", timeout=0),
            _connection(directory / "run.sqlite3") as db,
        ):
            db.executescript(
                """
                CREATE TABLE manifest(value TEXT NOT NULL);
                CREATE TABLE questions(id TEXT PRIMARY KEY, position INTEGER UNIQUE, value TEXT NOT NULL);
                CREATE TABLE stages(
                    backend TEXT NOT NULL, question_id TEXT NOT NULL REFERENCES questions(id),
                    stage TEXT NOT NULL, value TEXT NOT NULL, space_id TEXT,
                    PRIMARY KEY (backend, question_id, stage)
                );
                CREATE TABLE events(
                    sequence INTEGER PRIMARY KEY, backend TEXT NOT NULL, subject TEXT NOT NULL,
                    stage TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL
                );
                CREATE TABLE resources(
                    backend TEXT NOT NULL, history_id TEXT NOT NULL, uncertain INTEGER NOT NULL,
                    space_id TEXT, retained INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (backend, history_id)
                );
                """
            )
            with db:
                db.execute(
                    "INSERT INTO manifest VALUES (?)", (manifest.model_dump_json(),)
                )
                db.executemany(
                    "INSERT INTO questions VALUES (?, ?, ?)",
                    (
                        (case.id, i, _CASE.dump_json(case).decode())
                        for i, case in enumerate(cases)
                    ),
                )
            yield cls(directory, db, manifest)

    @classmethod
    @contextmanager
    def open(cls, directory: Path) -> Iterator[Self]:
        """独占已存在的运行目录，防止两个进程重复执行。"""
        directory = directory.resolve()
        if (
            not _RUN_ID.fullmatch(directory.name)
            or not (directory / "run.sqlite3").is_file()
            or any((directory / name).is_symlink() for name in ("run.sqlite3", ".lock"))
        ):
            raise ValueError("运行目录无效")
        with (
            FileLock(directory / ".lock", timeout=0),
            _connection(directory / "run.sqlite3") as db,
        ):
            rows = db.execute("SELECT value FROM manifest").fetchall()
            if len(rows) != 1:
                raise ValueError("运行清单缺失或重复")
            manifest = Manifest.model_validate_json(rows[0][0])
            if directory.name != manifest.id:
                raise ValueError("运行目录与清单 ID 不一致")
            yield cls(directory, db, manifest)

    def questions(self) -> Iterator[Case]:
        """按原始题目顺序读取冻结的清单。"""
        for (raw,) in self._db.execute("SELECT value FROM questions ORDER BY position"):
            yield _CASE.validate_json(raw)

    @_on_sqlite_thread
    def get(
        self, backend: BackendName, question: str, stage: Stage
    ) -> StageRecord | None:
        """读取一个已成功提交的阶段。"""
        row = self._db.execute(
            "SELECT value FROM stages WHERE backend=? AND question_id=? AND stage=?",
            (backend, question, stage),
        ).fetchone()
        return StageRecord.model_validate_json(row[0]) if row is not None else None

    @_on_sqlite_thread
    def put(
        self,
        backend: BackendName,
        question: str,
        stage: Stage,
        payload: Record,
        seconds: float,
        *,
        space_id: ResourceId | None = None,
    ) -> None:
        """原子保存唯一的成功阶段记录。"""
        value = StageRecord(
            seconds=seconds, payload=_record_payload(payload)
        ).model_dump_json()
        with self._db:
            self._db.execute(
                "INSERT INTO stages VALUES (?, ?, ?, ?, ?)",
                (backend, question, stage, value, space_id),
            )

    @_on_sqlite_thread
    def event(
        self,
        backend: BackendName,
        subject: str,
        stage: Stage,
        kind: str,
        value: JsonValue,
    ) -> None:
        """追加失败、写入或清理事件。"""
        with self._db:
            self._insert_event(
                backend, subject, stage, kind, json.dumps(value, ensure_ascii=False)
            )

    def _insert_event(
        self, backend: BackendName, subject: str, stage: Stage, kind: str, value: str
    ) -> None:
        self._db.execute(
            "INSERT INTO events(backend, subject, stage, kind, value) VALUES (?, ?, ?, ?, ?)",
            (backend, subject, stage, kind, value),
        )

    @_on_sqlite_thread
    def record_ingest(
        self, backend: BackendName, history: str, receipt: IngestRecord
    ) -> None:
        """原子记录写入成功及当前空间是否供控制台检查。"""
        with self._db:
            self._insert_event(
                backend, history, "ingest", "succeeded", receipt.model_dump_json()
            )
            if receipt.remote_id is not None and self.manifest.keep_spaces:
                cursor = self._db.execute(
                    """
                    UPDATE resources SET retained=1
                    WHERE backend=? AND history_id=? AND space_id=? AND uncertain=0
                      AND retained=0
                    """,
                    (backend, history, receipt.remote_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("已写入空间缺少已确认的资源登记")

    def active(self, *, include_retained: bool = True) -> set[tuple[BackendName, str]]:
        """返回本次运行登记的资源，可跳过仍主动保留的空间。"""
        rows = self._db.execute(
            """
            SELECT backend, history_id FROM resources
            WHERE ? OR retained=0
            """,
            (include_retained,),
        ).fetchall()
        return set(TypeAdapter(list[tuple[BackendName, str]]).validate_python(rows))

    def retained_spaces(self) -> dict[tuple[BackendName, str], RetainedSpace]:
        """列出供控制台检查的空间及其中已提交召回的题目。"""
        if not self.manifest.keep_spaces:
            return {}
        question_ids: dict[str, list[str]] = defaultdict(list)
        for space_id, question_id in self._db.execute(
            """
            SELECT stage.space_id, stage.question_id FROM stages stage
            JOIN questions question ON question.id = stage.question_id
            WHERE stage.backend = 'mnemotrace' AND stage.stage = 'retrieve'
              AND stage.space_id IS NOT NULL
            ORDER BY question.position
            """
        ):
            question_ids[space_id].append(question_id)
        rows = self._db.execute(
            """
            SELECT history_id, space_id FROM resources
            WHERE backend = 'mnemotrace' AND retained=1
            ORDER BY history_id
            """
        )
        retained: dict[tuple[BackendName, str], RetainedSpace] = {}
        for history_id, space_id in rows:
            retained["mnemotrace", history_id] = {
                "question_ids": question_ids[space_id],
                "space_name": scoped_name(self.manifest.id, history_id),
                "space_id": space_id,
            }
        return retained

    def model_call(
        self, backend: BackendName, question: str, stage: Stage, call: ModelCall
    ) -> None:
        """追加模型响应，供审计和累计用量使用。"""
        self.event(backend, question, stage, "model_call", _record_payload(call))

    @_on_sqlite_thread
    def acquire(
        self, backend: BackendName, history: str, *, uncertain: bool = False
    ) -> None:
        """在发出远端写入前登记待清理资源。"""
        with self._db:
            self._db.execute(
                "INSERT INTO resources(backend, history_id, uncertain) VALUES (?, ?, ?)",
                (backend, history, uncertain),
            )

    @_on_sqlite_thread
    def request_cleanup(self, backend: BackendName, histories: Iterable[str]) -> None:
        """一次提交本批清理请求，删除结果未知时也能继续回收。"""
        self._invalidate_report("清理结果待确认")
        with self._db:
            for history in histories:
                changed = self._db.execute(
                    """
                    UPDATE resources SET retained=0
                    WHERE backend=? AND history_id=? AND retained=1
                    """,
                    (backend, history),
                )
                if changed.rowcount:
                    self._insert_event(backend, history, "cleanup", "requested", "null")

    @_on_sqlite_thread
    def registered_spaces(
        self, backend: BackendName, histories: Iterable[str]
    ) -> dict[str, RegisteredSpace]:
        """读取后端已登记的空间，供清理时识别已知 ID。"""
        rows = self._db.execute(
            """
            SELECT history_id, space_id, uncertain FROM resources
            WHERE backend=? AND history_id IN (SELECT value FROM json_each(?))
            """,
            (backend, json.dumps(list(histories))),
        )
        return {
            history: RegisteredSpace(space_id=space_id, uncertain=uncertain)
            for history, space_id, uncertain in rows
        }

    @_on_sqlite_thread
    def confirm_space(
        self, backend: BackendName, history: str, space_id: ResourceId
    ) -> None:
        """保存已创建或从列表找回的空间 ID。"""
        with self._db:
            changed = self._db.execute(
                """
                UPDATE resources SET space_id=?, uncertain=0
                WHERE backend=? AND history_id=? AND (space_id IS NULL OR space_id=?)
                """,
                (space_id, backend, history, space_id),
            )
            if changed.rowcount != 1:
                raise ValueError("空间 ID 与资源登记不一致")

    @_on_sqlite_thread
    def complete_cleanup(self, backend: BackendName, history: str, scope: str) -> None:
        """原子撤销资源登记并记录已确认的清理结果。"""
        with self._db:
            self._db.execute(
                "DELETE FROM resources WHERE backend=? AND history_id=?",
                (backend, history),
            )
            self._insert_event(
                backend, history, "cleanup", "succeeded", json.dumps({"scope": scope})
            )

    def rewind(self, stage: str) -> None:
        """显式重跑作答或评分，保留此前的召回结果和事件。"""
        stages = {"answer": ("answer", "score"), "score": ("score",)}[stage]
        self._invalidate_report("阶段回退，等待重算报告")
        with self._db:
            self._db.executemany(
                "DELETE FROM stages WHERE stage=?", ((key,) for key in stages)
            )

    @_on_sqlite_thread
    def rewind_questions(self, backend: BackendName, question_ids: list[str]) -> None:
        """原子回退指定题目的全部阶段，保留此前的运行事件。"""
        self._invalidate_report("历史重建，等待重算报告")
        with self._db:
            self._db.execute(
                """
                DELETE FROM stages
                WHERE backend=? AND question_id IN (SELECT value FROM json_each(?))
                """,
                (backend, json.dumps(question_ids)),
            )

    def _invalidate_report(self, reason: str) -> None:
        # 报告先失效，避免 SQLite 提交后进程中断而留下过期的已完成结论。
        self.write_json(
            "report.json",
            {
                "run_id": self.manifest.id,
                "complete": False,
                "publishable": False,
                "errors": [reason],
            },
        )

    def stage_keys(self) -> set[tuple[str, str, str]]:
        """读取实际提交记录的唯一键。"""
        return set(
            self._db.execute(
                "SELECT backend, question_id, stage FROM stages"
            ).fetchall()
        )

    def memory_retrievals(self) -> Iterator[Retrieval]:
        """续跑前逐条读取记忆召回，避开全文基线和答评载荷。"""
        rows = self._db.execute(
            "SELECT value FROM stages WHERE backend='mnemotrace' AND stage='retrieve'"
        )
        for (value,) in rows:
            yield Retrieval.model_validate(
                StageRecord.model_validate_json(value).payload
            )

    def results(self) -> Iterator[QuestionResult]:
        """按对照组和题号归拢阶段，每次只读取一道题的载荷。"""
        rows = self._db.execute(
            """
            SELECT backend, question_id, stage, value, space_id FROM stages
            ORDER BY backend, question_id, stage
            """
        )
        for (backend, question_id), stages in groupby(rows, lambda row: row[:2]):
            result: dict[str, object] = {}
            for _, _, stage, value, space_id in stages:
                if stage not in RESULT_STAGES:
                    raise EvaluationError("逐题结果包含无效阶段")
                result[stage] = StageRecord.model_validate_json(value)
                if space_id is not None:
                    result["space_id"] = space_id
            yield QuestionResult.model_validate(
                {"backend": backend, "question_id": question_id, **result}
            )

    def has(self, backend: BackendName, question: str, stage: Stage) -> bool:
        """查询阶段是否已提交，避免反序列化长上下文。"""
        return (
            self._db.execute(
                "SELECT 1 FROM stages WHERE backend=? AND question_id=? AND stage=?",
                (backend, question, stage),
            ).fetchone()
            is not None
        )

    def needs_stage(self, backend: BackendName, stage: Stage) -> bool:
        """判断该后端是否还有题目缺少指定阶段。"""
        return (
            self._db.execute(
                """
            SELECT 1 FROM questions question
            WHERE NOT EXISTS (
                SELECT 1 FROM stages
                WHERE backend=? AND question_id=question.id AND stage=?
            )
            LIMIT 1
            """,
                (backend, stage),
            ).fetchone()
            is not None
        )

    def import_write_events(self, events: Iterable[tuple[str, str, Record]]) -> None:
        """在运行目录锁内流式导入，任一文件解析或写入失败时回滚整批。"""
        with self._db:
            for history, kind, record in events:
                self._insert_event(
                    "mnemotrace", history, "ingest", kind, record.model_dump_json()
                )

    def events(self, *, writes_only: bool = False) -> Iterator[Event]:
        """按提交顺序读取事件。"""
        query = "SELECT sequence, backend, subject, stage, kind, value FROM events"
        if writes_only:
            query += (
                " WHERE backend='mnemotrace' AND stage='ingest' AND kind GLOB 'write_*'"
            )
        for seq, backend, subject, stage, kind, value in self._db.execute(
            query + " ORDER BY sequence"
        ):
            yield {
                "sequence": seq,
                "backend": backend,
                "subject": subject,
                "stage": stage,
                "kind": kind,
                "value": json.loads(value),
            }

    def report_manifest(self) -> PublicManifest:
        """返回报告使用的公开运行清单。"""
        return self.manifest.public()

    def space_status(self) -> tuple[list[RetainedSpace], int]:
        """返回主动保留的空间及待清理空间数量。"""
        registered = self.active()
        retained = self.retained_spaces()
        return list(retained.values()), len(registered - retained.keys())

    def export(self, directory: Path | None = None) -> None:
        """逐行导出状态，公开清单不包含本地路径或端点。"""
        directory = self.directory if directory is None else directory
        write_json(
            directory / "manifest.json", self.report_manifest().model_dump(mode="json")
        )
        _write_lines(
            directory / "questions.jsonl", (asdict(case) for case in self.questions())
        )
        _write_lines(directory / "events.jsonl", self.events())
        _write_lines(
            directory / "results.jsonl",
            (
                result.model_dump(mode="json", exclude_none=True)
                for result in self.results()
            ),
        )

    def write_json(self, filename: str, value: object) -> None:
        """原子更新一个汇总 JSON 文件。"""
        write_json(self.directory / filename, value)


def write_json(path: Path, value: object) -> None:
    """原子写入 UTF-8 JSON 文件。"""
    with _atomic_export(path) as file:
        file.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _write_lines(path: Path, rows: Iterable[Mapping[str, object]]) -> None:
    with _atomic_export(path) as file:
        for row in rows:
            file.write(json.dumps(dict(row), ensure_ascii=False) + "\n")


@contextmanager
def _atomic_export(path: Path) -> Iterator[TextIO]:
    descriptor, name = mkstemp(dir=path.parent, prefix=f".{path.name}-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            yield file
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _record_payload(record: Record) -> JsonValue:
    return TypeAdapter(JsonValue).validate_python(record.model_dump(mode="json"))


def run_id() -> str:
    """分配不依赖外部标识的安全运行 ID。"""
    return uuid4().hex


@contextmanager
def _connection(path: Path) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        yield db
    finally:
        db.close()

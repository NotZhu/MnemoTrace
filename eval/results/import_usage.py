"""把一个或多个评测 Worker 的传输尝试归入当前运行。"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from ..contracts import EvaluationError, Record
from ..usage import CaptureEnd, WriteAccepted, WriteCall
from .artifacts import Store

_LINE = TypeAdapter(WriteCall | CaptureEnd)


@dataclass
class ImportStats:
    """本次导入的请求数，重复请求不计入新增及缺失用量数。"""

    imported: int = 0
    duplicates: int = 0
    unmatched: int = 0
    missing_usage: int = 0
    incomplete_files: int = 0


def _digest(call: WriteCall) -> bytes:
    return sha256(call.model_dump_json().encode()).digest()


def import_usage(store: Store, paths: Sequence[Path]) -> ImportStats:
    """仅关联已受理任务，使用请求 ID 和规范化内容摘要校验重放。"""
    if "mnemotrace" not in store.manifest.config.backends:
        raise EvaluationError("本次评测未包含 MnemoTrace")
    histories: dict[str, str] = {}
    seen: dict[str, bytes] = {}
    incomplete = False
    for event in store.events(writes_only=True):
        if event["kind"] == "write_accepted":
            accepted = WriteAccepted.model_validate(event["value"])
            if (
                histories.setdefault(accepted.operation_id, event["subject"])
                != event["subject"]
            ):
                raise EvaluationError("写入任务跨历史重复")
        elif event["kind"] == "write_model_call":
            call = WriteCall.model_validate(event["value"])
            seen[call.attempt_id] = _digest(call)
        elif event["kind"] == "write_capture_incomplete":
            incomplete = True

    stats = ImportStats()

    def records() -> Iterator[tuple[str, str, Record]]:
        nonlocal incomplete
        for path in paths:
            count = 0
            end = None
            matched_history = None
            with path.open("rb") as file:
                for number, line in enumerate(file, 1):
                    if end is not None:
                        raise EvaluationError(
                            f"{path.name} 第 {number} 行位于结束标记之后"
                        )
                    try:
                        row = _LINE.validate_json(line)
                    except ValidationError:
                        raise EvaluationError(
                            f"{path.name} 第 {number} 行用量格式无效"
                        ) from None
                    if isinstance(row, CaptureEnd):
                        end = row
                        continue
                    count += 1
                    digest = _digest(row)
                    previous = seen.get(row.attempt_id)
                    if previous is not None and previous != digest:
                        raise EvaluationError(
                            f"{path.name} 第 {number} 行请求 ID 内容冲突"
                        )
                    seen[row.attempt_id] = digest
                    history = histories.get(row.operation_id)
                    if history is None:
                        stats.unmatched += 1
                        continue
                    matched_history = history
                    if previous is not None:
                        stats.duplicates += 1
                        continue
                    stats.imported += 1
                    stats.missing_usage += int(row.missing_usage)
                    yield history, "write_model_call", row

            if end is None or end.requests != count or end.errors:
                stats.incomplete_files += 1
                # 未正常关闭的文件仍可保留实测部分，但不能据此推算完整费用。
                if matched_history is not None and not incomplete:
                    incomplete = True
                    yield matched_history, "write_capture_incomplete", Record()

    store.import_write_events(records())
    return stats

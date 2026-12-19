"""给独立评测 Worker 增加只含用量的 JSONL 输出。"""

import argparse
import logging
import sys
from pathlib import Path
from typing import TextIO

from mnemotrace import worker

from .usage import CaptureEnd, WriteCall

_HTTP_LOG = logging.getLogger("mnemotrace.adapters.inference._http")


class UsageHandler(logging.Handler):
    """按适配器的非流式 HTTP 参数顺序读取计量字段，忽略无写入关联的请求。"""

    def __init__(self, output: TextIO) -> None:
        super().__init__(logging.INFO)
        self.output = output
        self.requests = 0
        self.errors = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno != logging.INFO:
            return
        try:
            if not isinstance(record.args, tuple) or len(record.args) != 10:
                raise ValueError("推理请求日志结构已变化")
            model, mode, _, ms, _, outcome, operation, attempt, inputs, outputs = (
                record.args
            )
            if operation is None:
                return
            call = WriteCall.model_validate(
                {
                    "operation_id": operation,
                    "attempt_id": attempt,
                    "model": model,
                    "mode": mode,
                    "elapsed_ms": ms,
                    "outcome": outcome,
                    "prompt_tokens": inputs,
                    "completion_tokens": outputs,
                }
            )
            self.output.write(call.model_dump_json() + "\n")
            self.output.flush()
            self.requests += 1
        except (OSError, ValueError, TypeError):
            # 不让磁盘故障或适配器格式变化影响模型响应，也不打印原始日志参数。
            self.errors += 1
            if self.errors == 1:
                print("写入用量采集失败，费用统计不完整", file=sys.stderr)


def main() -> int:
    """保留 Worker 原有命令行、信号和任务处理逻辑。"""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--usage-file", type=Path, required=True)
    args, remaining = parser.parse_known_args()
    path: Path = args.usage_file
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        output = path.open("x", encoding="utf-8", newline="\n")
    except OSError as exc:
        parser.error(f"无法新建用量文件 {path} ({type(exc).__name__})")

    with output:
        handler = UsageHandler(output)
        level, propagate, argv = _HTTP_LOG.level, _HTTP_LOG.propagate, sys.argv
        _HTTP_LOG.setLevel(logging.INFO)
        _HTTP_LOG.propagate = False
        _HTTP_LOG.addHandler(handler)
        sys.argv = [argv[0], *remaining]
        try:
            result = worker.main()
        finally:
            sys.argv = argv
            _HTTP_LOG.removeHandler(handler)
            _HTTP_LOG.setLevel(level)
            _HTTP_LOG.propagate = propagate
            handler.close()
        end = CaptureEnd(requests=handler.requests, errors=handler.errors)
        output.write(end.model_dump_json() + "\n")
    return result or int(bool(handler.errors))


if __name__ == "__main__":
    raise SystemExit(main())

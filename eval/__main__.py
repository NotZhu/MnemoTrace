"""从仓库根目录运行评测预检、执行、校验和清理。"""

import argparse
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

import httpx
from filelock import Timeout
from pydantic import ValidationError

from .benchmarks.data import Dataset, load_dataset
from .config import load_config
from .contracts import EvaluationError
from .mnemotrace import MnemoTrace
from .reader import Reader
from .results.artifacts import Store
from .results.bundle import export_bundle, validate_bundle
from .results.import_usage import import_usage
from .results.report import build_report
from .runner import (
    execute,
    make_manifest,
    preflight,
    reader_for,
    resume_dataset,
)
from .spaces import RunSpaces

_RUNS = Path(__file__).resolve().parents[1] / ".artifacts" / "eval"


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "run"):
        command = sub.add_parser(name)
        command.add_argument("--config", required=True, type=Path)
        if name == "run":
            command.add_argument(
                "--keep-spaces",
                action=argparse.BooleanOptionalAction,
                default=True,
                help="默认保留已完成写入的评测空间，可用 --no-keep-spaces 自动清理",
            )
    for name in ("resume", "report", "cleanup", "export", "import-usage"):
        command = sub.add_parser(name)
        command.add_argument("--run-dir", required=True, type=Path)
        if name == "import-usage":
            command.add_argument(
                "--usage-file", required=True, type=Path, action="append"
            )
        if name == "resume":
            command.add_argument("--from-stage", choices=("answer", "score"))
            command.add_argument("--config", type=Path)
        if name == "cleanup":
            command.add_argument(
                "--confirm-settled",
                action="store_true",
                help="确认服务端请求已经结束后，清理仍待确认的资源",
            )
    validate = sub.add_parser("validate")
    target = validate.add_mutually_exclusive_group(required=True)
    target.add_argument("--run-dir", type=Path, help="从本地 SQLite 核对运行状态")
    target.add_argument(
        "--for-publication", type=Path, metavar="BUNDLE_DIR", help="离线校验公开评测包"
    )
    return parser.parse_args()


def _print_report(result: dict[str, object], *, for_publication: bool = False) -> int:
    print(json.dumps(result, ensure_ascii=False, indent=2))
    required = "publishable" if for_publication else "complete"
    return 0 if result[required] else 1


def _execute(
    store: Store,
    dataset: Dataset,
    reader: Reader,
    client: httpx.Client,
    spaces: RunSpaces,
) -> int:
    try:
        execute(store, dataset, reader, client, spaces=spaces)
    finally:
        result = build_report(store)
        store.write_json("report.json", result)
    return _print_report(result)


def _new_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    dataset = load_dataset(config.benchmark, config.data_dir)
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    if args.command == "prepare":
        print(
            json.dumps(
                {
                    "benchmark": config.benchmark,
                    "revision": dataset.release.revision,
                    "questions": len(cases),
                    "dataset_questions": dataset.release.question_count,
                    "question_ids": [case.id for case in cases],
                    "backends": list(config.backends),
                },
                ensure_ascii=False,
            )
        )
        return 0
    with httpx.Client(timeout=config.timeout_seconds, trust_env=False) as client:
        mnemotrace = (
            MnemoTrace.connect(client, config)
            if "mnemotrace" in config.backends
            else None
        )
        manifest = make_manifest(
            config,
            dataset,
            cases,
            keep_spaces=args.keep_spaces,
            mnemotrace_owner_id=mnemotrace.owner_id if mnemotrace is not None else None,
        )
        with Store.create(_RUNS, manifest, cases) as store:
            print(f"run_dir={store.directory}", flush=True)
            return _execute(
                store, dataset, reader, client, RunSpaces(store, mnemotrace)
            )


def _existing_run(args: argparse.Namespace) -> int:
    directory = args.run_dir.resolve()
    if directory.parent != _RUNS.resolve():
        raise ValueError("运行目录须位于本仓库的 .artifacts/eval 下")
    with Store.open(directory) as store:
        if args.command == "import-usage":
            stats = import_usage(store, args.usage_file)
            store.write_json("report.json", build_report(store))
            print(json.dumps(asdict(stats)))
            return 0
        if args.command == "export":
            bundle, result = export_bundle(store)
            if bundle is None:
                return _print_report(result, for_publication=True)
            print(f"bundle_dir={bundle}")
            return 0
        if args.command in {"report", "validate"}:
            result = build_report(store)
            if args.command == "report":
                store.export()
                store.write_json("report.json", result)
            return _print_report(result)
        config = store.manifest.config
        if args.command == "cleanup":
            with httpx.Client(
                timeout=config.timeout_seconds, trust_env=False
            ) as client:
                spaces = RunSpaces.connect(store, client, cleanup_only=True)
                spaces.cleanup(confirm_uncertain=args.confirm_settled)
            store.write_json("report.json", build_report(store))
            pending = len(store.active())
            print(f"remaining_resources={pending}")
            return int(bool(pending))
        supplied = load_config(args.config) if args.config is not None else config
        dataset = resume_dataset(store, supplied)
        reader = reader_for(config)
        preflight(config, dataset, reader)
        with httpx.Client(timeout=config.timeout_seconds, trust_env=False) as client:
            spaces = RunSpaces.connect(store, client)
            if args.from_stage is not None:
                store.rewind(args.from_stage)
            return _execute(store, dataset, reader, client, spaces)


def main() -> int:
    """执行单个 CLI 子命令；预检、校验和报告不访问模型接口。"""
    args = _arguments()
    try:
        if args.command == "validate" and args.for_publication is not None:
            return _print_report(
                validate_bundle(args.for_publication), for_publication=True
            )
        return (
            _new_run(args)
            if args.command in {"prepare", "run"}
            else _existing_run(args)
        )
    except ValidationError as error:
        fields = {str(item["loc"]) for item in error.errors(include_input=False)}
        print("评测输入格式无效，字段 " + ", ".join(sorted(fields)))
    except Timeout:
        print("另一个进程正在访问此运行")
    except (EvaluationError, OSError, SyntaxError, ValueError, sqlite3.Error) as error:
        print(f"评测命令失败 ({type(error).__name__})：{error}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

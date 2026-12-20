"""用真实推理传输适配器和合成回执验证写入计量与导入。"""

import asyncio
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from eval import worker
from eval.benchmarks.data import Dataset
from eval.config import Config
from eval.contracts import EvaluationError, Session, Turn
from eval.results.artifacts import Store
from eval.results.import_usage import import_usage
from eval.results.report import build_report
from eval.runner import reader_for
from eval.usage import CaptureEnd, WriteCall
from mnemotrace.adapters.inference._http import InferenceHTTP, RequestBudget
from mnemotrace.adapters.inference.system_one import SystemOneDecisionModel
from mnemotrace.diagnostics import correlate
from tests.eval.support import OPERATION_ID, FakeEvalApi, execute, make_manifest

_OTHER = "b" * 32


def _call(
    number: int, operation: str = OPERATION_ID, *, embedding: bool = False
) -> WriteCall:
    return WriteCall(
        operation_id=operation,
        attempt_id=f"{number:032x}",
        model="embedder" if embedding else "writer",
        mode="embedding" if embedding else "json_schema",
        prompt_tokens=10,
        completion_tokens=None if embedding else 2,
        elapsed_ms=3,
        outcome="ok",
    )


def _capture(path: Path, *calls: WriteCall, errors: int = 0) -> Path:
    with path.open("w", encoding="utf-8") as file:
        for call in calls:
            file.write(call.model_dump_json() + "\n")
        file.write(
            CaptureEnd(requests=len(calls), errors=errors).model_dump_json() + "\n"
        )
    return path


def test_eval_worker_uses_transport_attempts_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "worker.jsonl"
    logger = logging.getLogger("mnemotrace.adapters.inference._http")
    original = logger.level, logger.propagate, logger.handlers.copy()
    statuses = iter([200, 503, 200, 200, 429, 200])

    def respond(request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        usage = {"prompt_tokens": 6}
        if request.url.path.endswith("/systemone"):
            usage = {"input_tokens": 42 if status == 200 else 7}
        if request.url.path.endswith("/chat"):
            usage["completion_tokens"] = 2
        return httpx.Response(
            status,
            headers={"retry-after": "0"},
            json={
                "model": "decision",
                "usage": usage,
                "result": "PRIVATE-RESPONSE",
                "answers": {"q": {"type": "noul", "noul": 0}},
            },
        )

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="https://example.invalid",
            transport=httpx.MockTransport(respond),
            headers={"Authorization": "PRIVATE-KEY"},
        ) as client:
            api = InferenceHTTP(
                client, connect_timeout=1, max_in_flight=1, max_response_bytes=4096
            )
            deadline = asyncio.get_running_loop().time() + 10
            data: dict[str, object] = {"model": "writer", "prompt": "PRIVATE-PROMPT"}
            await api.post(
                "chat", data, mode="json_object", budget=RequestBudget(deadline)
            )
            with correlate(OPERATION_ID):
                await api.post(
                    "chat", data, mode="json_object", budget=RequestBudget(deadline)
                )
                assert len(path.read_bytes().splitlines()) == 2
                await api.post(
                    "embeddings",
                    {"model": "embedder"},
                    mode="embedding",
                    budget=RequestBudget(deadline),
                )
                decision = SystemOneDecisionModel(api, "decision", 10, 64000, 32000)
                await decision.decide(
                    state={"text": "PRIVATE-STATE"}, questions={"q": "PRIVATE-QUESTION"}
                )

    def main() -> int:
        assert sys.argv[1:] == ["--concurrency", "2"]
        asyncio.run(run())
        return 0

    monkeypatch.setattr("mnemotrace.worker.main", main)
    monkeypatch.setattr(
        sys, "argv", ["worker", "--usage-file", str(path), "--concurrency", "2"]
    )
    assert worker.main() == 0
    assert (logger.level, logger.propagate, logger.handlers) == original
    data = path.read_bytes()
    assert b"PRIVATE" not in data
    *lines, end = data.splitlines()
    calls = [WriteCall.model_validate_json(line) for line in lines]
    assert [c.outcome for c in calls] == ["upstream", "ok", "ok", "rate_limit", "ok"]
    assert calls[-2].prompt_tokens == 7
    assert calls[-1].prompt_tokens == 42
    assert len({c.attempt_id for c in calls}) == 5
    assert {c.operation_id for c in calls} == {OPERATION_ID}
    assert calls[-1].completion_tokens is None and not calls[-1].missing_usage
    assert CaptureEnd.model_validate_json(end) == CaptureEnd(requests=5, errors=0)
    with pytest.raises(SystemExit):
        worker.main()
    assert path.read_bytes() == data


def test_capture_failure_does_not_interrupt_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "broken.jsonl"
    finished = False

    def main() -> int:
        nonlocal finished
        logging.getLogger("mnemotrace.adapters.inference._http").info(
            "unexpected %s", "SECRET"
        )
        finished = True
        return 0

    monkeypatch.setattr("mnemotrace.worker.main", main)
    monkeypatch.setattr(sys, "argv", ["worker", "--usage-file", str(path)])
    assert worker.main() != 0 and finished
    stderr = capsys.readouterr().err
    assert "采集失败" in stderr and "SECRET" not in stderr
    assert CaptureEnd.model_validate_json(path.read_bytes()).errors == 1


@pytest.fixture
def priced(config: Config) -> Config:
    values = config.model_dump()
    values["mnemotrace"].update(
        write_input_usd_per_million=1,
        write_output_usd_per_million=2,
        embedding_input_usd_per_million=0.1,
    )
    return Config.model_validate(values)


def _batch(
    store: Store, operation: str, status: str = "succeeded", *, changes: int = 0
) -> None:
    store.event(
        "mnemotrace",
        "history",
        "ingest",
        "write_accepted",
        {
            "session_id": "session-1",
            "batch": 0,
            "message_count": 2,
            "operation_id": operation,
        },
    )
    store.event(
        "mnemotrace",
        "history",
        "ingest",
        f"write_{status}",
        {"operation_id": operation, "message_count": 2, "fact_change_count": changes}
        if status == "succeeded"
        else {"operation_id": operation, "reason": "timeout"},
    )


def test_failed_second_batch_keeps_first_receipt_and_both_costs(
    tmp_path: Path,
    priced: Config,
    dataset: Dataset,
) -> None:
    """同一历史第二批失败，保留第一批成功量和两批真实请求费用。"""
    config = priced.model_copy(update={"backends": ("mnemotrace",)})
    turns = tuple(Turn(str(i), "user", "synthetic") for i in range(65))
    dataset = replace(dataset, histories={"history": (Session("s1", turns),)})
    api = FakeEvalApi()
    with Store.create(
        tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
    ) as store:

        def respond(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("/remember"):
                return api.handle(request)
            batch = json.loads(request.content)
            if len(batch["messages"]) == 64:
                return httpx.Response(
                    202,
                    json={
                        "session_id": "session-1",
                        "operation_id": OPERATION_ID,
                        "status": "succeeded",
                        "fact_change_count": 1,
                        "message_ids": [f"{i:032x}" for i in range(64)],
                    },
                )
            return httpx.Response(
                202,
                json={
                    "session_id": "session-1",
                    "operation_id": _OTHER,
                    "status": "failed",
                    "error": {"code": "inference_failed"},
                },
            )

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            execute(store, dataset, reader_for(config), client)
        writes = list(store.events(writes_only=True))
        assert [e["kind"] for e in writes] == [
            "write_accepted",
            "write_succeeded",
            "write_accepted",
            "write_failed",
        ]
        assert writes[-1]["value"] == {
            "operation_id": _OTHER,
            "reason": "inference_failed",
        }
        path = _capture(
            tmp_path / "usage", _call(1), _call(2, embedding=True), _call(3, _OTHER)
        )
        import_usage(store, [path])
        result = build_report(store)
        assert isinstance(result["backends"], dict)
        group = result["backends"]["mnemotrace"]
        assert group["write_coverage"]["successful_messages"] == 64
        assert group["write_coverage"]["failed_operations"] == 1
        assert group["write_cost_per_1000_messages_usd"] == pytest.approx(
            29e-6 * 1000 / 64
        )


def test_import_multiple_workers_and_replays(
    tmp_path: Path, priced: Config, dataset: Dataset
) -> None:
    first = _capture(tmp_path / "one", _call(1), _call(2, _OTHER), _call(3, "c" * 32))
    second = _capture(tmp_path / "two", _call(1), _call(4, embedding=True), _call(5))
    with Store.create(
        tmp_path, make_manifest(priced, dataset, dataset.cases), dataset.cases
    ) as store:
        _batch(store, _OTHER, "failed")
        _batch(store, OPERATION_ID)
        _batch(store, OPERATION_ID)
        stats = import_usage(store, [first, second])
        assert (stats.imported, stats.duplicates, stats.unmatched) == (4, 1, 1)
        events = list(store.events())
        assert import_usage(store, [first, second]).imported == 0
        assert list(store.events()) == events
        store.write_json("report.json", build_report(store))
        group = json.loads((store.directory / "report.json").read_bytes())["backends"][
            "mnemotrace"
        ]
        assert group["write_coverage"]["successful_messages"] == 2
        assert group["write_coverage"]["accepted_operations"] == 2
        assert group["write_coverage"]["matched_operations"] == 2
        assert group["write_usage"]["requests"] == 3
        assert group["embedding_usage"]["requests"] == 1
        assert group["decision_usage"]["requests"] == 0
        assert group["total_write_cost_usd"] == pytest.approx(43 / 1_000_000)
        assert group["write_cost_per_1000_messages_usd"] == pytest.approx(0.0215)


@pytest.mark.parametrize("changes", [0, 1])
def test_only_require_embedding_for_known_changes(
    tmp_path: Path, priced: Config, dataset: Dataset, changes: int
) -> None:
    """同一任务的两类用量分批导入时，按回执区分仅写原文和漏记嵌入。"""
    with Store.create(
        tmp_path, make_manifest(priced, dataset, dataset.cases), dataset.cases
    ) as store:
        _batch(store, OPERATION_ID, changes=changes)
        import_usage(store, [_capture(tmp_path / "writer", _call(1))])
        result = build_report(store)
        assert isinstance(result["backends"], dict)
        group = result["backends"]["mnemotrace"]
        assert group["write_coverage"]["missing_embedding_operations"] == changes
        assert group["total_write_cost_usd"] == (
            None if changes else pytest.approx(14e-6)
        )
        if changes:
            import_usage(
                store, [_capture(tmp_path / "embedder", _call(2, embedding=True))]
            )
            result = build_report(store)
            assert isinstance(result["backends"], dict)
            assert result["backends"]["mnemotrace"][
                "total_write_cost_usd"
            ] == pytest.approx(15e-6)


@pytest.mark.parametrize("invalid", ["conflict", "invalid", "extra"])
def test_invalid_import_rolls_back_all_files(
    tmp_path: Path,
    priced: Config,
    dataset: Dataset,
    invalid: str,
) -> None:
    with Store.create(
        tmp_path, make_manifest(priced, dataset, dataset.cases), dataset.cases
    ) as store:
        _batch(store, OPERATION_ID)
        first = _capture(tmp_path / "one", _call(1))
        second = _capture(
            tmp_path / "two", _call(1).model_copy(update={"elapsed_ms": 4})
        )
        if invalid == "invalid":
            second.write_text("not-json", encoding="utf-8")
        if invalid == "extra":
            second.write_text(
                json.dumps({**_call(2).model_dump(), "text": "SECRET"}),
                encoding="utf-8",
            )
        before = list(store.events())
        with pytest.raises(EvaluationError) as exc:
            import_usage(store, [first, second])
        assert "SECRET" not in str(exc.value)
        assert list(store.events()) == before
        import_usage(store, [first])
        if invalid == "conflict":
            with pytest.raises(EvaluationError, match="冲突"):
                import_usage(store, [second])


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("mode", "arbitrary"),
        ("prompt_tokens", -1),
        ("prompt_tokens", True),
        ("completion_tokens", 1.3),
        ("model", " "),
        ("attempt_id", "bad"),
        ("operation_id", "bad"),
        ("elapsed_ms", float("inf")),
        ("elapsed_ms", -2),
    ],
)
def test_reject_invalid_calls(key: str, bad: object) -> None:
    with pytest.raises(ValidationError):
        WriteCall.model_validate({**_call(1).model_dump(), key: bad})


@pytest.mark.parametrize(
    ("scenario", "total", "known"),
    [
        ("no_file", None, None),
        ("missing_price", None, 14),
        ("missing_tokens", None, 11),
        ("wrong_model", None, 1),
        ("zero", 0, 0),
        ("failed", 15, 15),
        ("unresolved", None, 15),
        ("unmatched_batch", None, 15),
        ("lost_line", None, 14),
        ("collector_error", None, 15),
        ("unclosed", None, 15),
    ],
)
def test_cost_coverage(
    tmp_path: Path,
    priced: Config,
    dataset: Dataset,
    scenario: str,
    total: int | None,
    known: int | None,
) -> None:
    settings = priced.model_dump()
    if scenario == "missing_price":
        settings["mnemotrace"]["embedding_input_usd_per_million"] = None
    if scenario == "zero":
        settings["mnemotrace"].update(
            write_input_usd_per_million=0,
            write_output_usd_per_million=0,
            embedding_input_usd_per_million=0,
        )
    manifest = make_manifest(Config.model_validate(settings), dataset, dataset.cases)
    with Store.create(tmp_path, manifest, dataset.cases) as store:
        _batch(
            store,
            OPERATION_ID,
            scenario if scenario in {"failed", "unresolved"} else "succeeded",
        )
        if scenario == "unmatched_batch":
            _batch(store, _OTHER)
        writer = _call(1)
        if scenario == "missing_tokens":
            writer = writer.model_copy(update={"completion_tokens": None})
        if scenario == "wrong_model":
            writer = writer.model_copy(update={"model": "unexpected"})
        path = _capture(
            tmp_path / "calls",
            writer,
            _call(2, embedding=True),
            errors=int(scenario == "collector_error"),
        )
        if scenario in {"lost_line", "unclosed"}:
            lines = path.read_bytes().splitlines(keepends=True)
            lines.pop(1 if scenario == "lost_line" else 2)
            path.write_bytes(b"".join(lines))
        if scenario != "no_file":
            stats = import_usage(store, [path])
            assert stats.missing_usage == int(scenario == "missing_tokens")
        store.write_json("report.json", build_report(store))
        group = json.loads((store.directory / "report.json").read_bytes())["backends"][
            "mnemotrace"
        ]
        assert group["total_write_cost_usd"] == (
            pytest.approx(total / 1e6) if total is not None else None
        )
        assert group["measured_write_cost_usd"] == (
            pytest.approx(known / 1e6) if known is not None else None
        )
        assert group["write_coverage"]["cost_complete"] == (total is not None)
        assert group["write_cost_per_1000_messages_usd"] == (
            0 if scenario == "zero" else None
        )


@pytest.mark.parametrize(
    ("price", "model", "tokens", "cost"),
    [
        (0, "decision", 10, 14),
        (0.5, "decision", 10, 19),
        (None, "decision", 10, None),
        (0.5, "other", 10, None),
        (0.5, "decision", None, None),
    ],
)
def test_decision_cost(
    tmp_path: Path,
    priced: Config,
    dataset: Dataset,
    price: float | None,
    model: str,
    tokens: int | None,
    cost: int | None,
) -> None:
    settings = priced.model_dump()
    settings["mnemotrace"]["decision_input_usd_per_million"] = price
    manifest = make_manifest(Config.model_validate(settings), dataset, dataset.cases)
    with Store.create(tmp_path, manifest, dataset.cases) as store:
        _batch(store, OPERATION_ID)
        decision = _call(2).model_copy(
            update={
                "mode": "noul",
                "model": model,
                "prompt_tokens": tokens,
                "completion_tokens": None,
            }
        )
        path = _capture(tmp_path / "calls", _call(1), decision)
        import_usage(store, [path])
        import_usage(store, [path])
        store.write_json("report.json", build_report(store))
        group = json.loads((store.directory / "report.json").read_bytes())["backends"][
            "mnemotrace"
        ]
        assert (
            group["decision_usage"]["requests"] == group["write_usage"]["requests"] == 1
        )
        assert group["decision_usage"]["missing_usage"] == int(tokens is None)
        assert group["total_write_cost_usd"] == (
            None if cost is None else pytest.approx(cost / 1e6)
        )
        assert group["measured_write_cost_usd"] == pytest.approx((cost or 14) / 1e6)

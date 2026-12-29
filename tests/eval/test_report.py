"""验证评测报告的指标、审计事件、重算与发布条件。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from filelock import Timeout

from eval import __main__ as cli
from eval import runner
from eval.benchmarks import longmemeval, registry
from eval.benchmarks.data import Dataset
from eval.config import Config
from eval.contracts import (
    Case,
    EvaluationError,
    Evidence,
    Reference,
    Retrieval,
    Score,
)
from eval.results import provenance, report
from eval.results.artifacts import Store
from eval.results.report import build_report
from eval.runner import (
    preflight,
    reader_for,
    resume_dataset,
)
from tests.eval.support import (
    MESSAGE_ID,
    SPACE_ID,
    FakeEvalApi,
    execute,
    make_manifest,
)


@pytest.mark.parametrize("rewind", [None, "score", "answer"])
def test_resume_and_report_recheck_saved_rerank(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    rewind: str | None,
) -> None:
    """关闭原文补充时也复核已完成、待评分和待回答题目的原始召回。"""
    monkeypatch.setattr(runner, "load_dataset", lambda *_: dataset)
    monkeypatch.setattr(runner, "code_fingerprint", lambda: "a" * 64)
    monkeypatch.setattr(runner, "source_commit", lambda _: None)
    api = FakeEvalApi(fail_recall=False)
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        if rewind:
            store.rewind(rewind)
        assert resume_dataset(store, config) == dataset
        directory = store.directory
    with closing(sqlite3.connect(directory / "run.sqlite3")) as db, db:
        db.execute(
            """UPDATE stages SET value=json_set(value, '$.payload.raw.rerank_applied', json('true'))
               WHERE backend='mnemotrace' AND stage='retrieve'"""
        )
    with Store.open(directory) as store:
        with pytest.raises(EvaluationError, match="重排"):
            resume_dataset(store, config)
        result = json.loads(json.dumps(build_report(store)))
        assert not result["complete"] and not result["publishable"]
        assert any("阶段记录无效" in error for error in result["errors"])
        assert result["backends"]["mnemotrace"]["rerank"] == {
            "applied": 0,
            "not_applied": 0,
            "application_rate": None,
        }


def test_resume_keeps_successes_and_exports_recomputable_report(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从丢响应与召回降级恢复，尝试仅清理本次创建的资源。"""
    api = FakeEvalApi()
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    monkeypatch.setattr(runner, "source_commit", lambda _: None)
    manifest = make_manifest(config, dataset, cases)
    monkeypatch.setattr("eval.runner.load_dataset", lambda *_: dataset)
    with httpx.Client(transport=httpx.MockTransport(api.handle)) as client:
        with Store.create(tmp_path, manifest, cases) as store:
            directory = store.directory
            execute(store, dataset, reader, client)
            report = build_report(store)
            assert not report["complete"]
            assert api.remember_keys[0] == api.remember_keys[1]
            assert len(api.reader_prompts) == 2
            assert not store.active()
            assert api.deleted == [f"/v1/spaces/{SPACE_ID}"]
            with pytest.raises(Timeout), Store.open(directory):
                pytest.fail("不应允许第二个执行器")

        api.fail_recall = False
        with Store.open(directory) as store:
            execute(store, resume_dataset(store, config), reader, client)
            report = build_report(store)
            assert report["complete"] and not report["publishable"]
            assert not report["source_verified"]
            assert len(api.reader_prompts) == 3
            assert len(api.remember_keys) == 3
            assert len(api.deleted) == 2 and not api.spaces
            store.export()
            store.write_json("report.json", report)
            persisted = json.loads(
                (directory / "report.json").read_text(encoding="utf-8")
            )
            assert (
                persisted["backends"]["mnemotrace"]["retrieval"]["recall_all@5"] == 1.0
            )
            assert persisted["backends"]["bm25"]["retrieval"]["recall_all@5"] == 1.0
            assert persisted["protocol_version"] == "mnemotrace-eval-1"
            assert persisted["backends"]["mnemotrace"]["rerank"] == {
                "applied": 0,
                "not_applied": 1,
                "application_rate": 0.0,
            }
            rows = (
                (directory / "results.jsonl").read_text(encoding="utf-8").splitlines()
            )
            retrievals = {
                row["backend"]: row["retrieve"]["payload"]
                for row in map(json.loads, rows)
            }
            assert {
                name: (payload["is_ranked"], payload["sources_mappable"])
                for name, payload in retrievals.items()
            } == {
                "mnemotrace": (True, True),
                "bm25": (True, True),
                "full-context": (False, True),
            }
            assert all("provenance" not in payload for payload in retrievals.values())
            assert (
                persisted["backends"]["full-context"]["context_evidence_coverage"][
                    "all_complete_rate"
                ]
                == 1.0
            )
            assert persisted["backends"]["full-context"]["retrieval"] is None
            assert (
                persisted["backends"]["full-context"]["task_averaged_accuracy"] is None
            )
            assert persisted["backends"]["full-context"]["qa"] == {
                "correct": 0,
                "questions": 1,
                "accuracy": 0.0,
            }
            assert (
                persisted["backends"]["full-context"]["reader_usage"]["measured"] == 1
            )
            assert "base_url" not in (directory / "manifest.json").read_text(
                encoding="utf-8"
            )
            assert (
                sum(1 for _ in (directory / "results.jsonl").open(encoding="utf-8"))
                == 3
            )
            with pytest.raises(EvaluationError, match="配置"):
                resume_dataset(store, config.model_copy(update={"top_k": 25}))
            assert config.mnemotrace
            changed = config.mnemotrace.model_copy(
                update={"rerank": True, "rerank_model": "other"}
            )
            with pytest.raises(EvaluationError, match="配置"):
                resume_dataset(store, config.model_copy(update={"mnemotrace": changed}))
            first = store.get("mnemotrace", "q1", "retrieve")
            assert first is not None
            with pytest.raises(sqlite3.IntegrityError):
                store.put(
                    "mnemotrace",
                    "q1",
                    "retrieve",
                    Retrieval.model_validate(first.payload),
                    0,
                )


@pytest.mark.parametrize(
    ("hook", "conflicting"),
    [
        ("run_details", {"complete": True, "publishable": True}),
        ("group_details", {"qa": {}}),
    ],
)
def test_report_rejects_extensions_that_overwrite_core_fields(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
    conflicting: dict[str, object],
) -> None:
    definition = registry.benchmark_definition(config.benchmark)
    if hook == "run_details":
        modified = replace(definition, run_details=lambda *_: conflicting)
    else:
        modified = replace(definition, group_details=lambda *_: conflicting)
    monkeypatch.setitem(registry._BENCHMARKS, config.benchmark, modified)

    with (
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
        pytest.raises(EvaluationError, match="保留字段.*" + min(conflicting)),
    ):
        build_report(store)


@pytest.mark.parametrize("missing_answer", [False, True])
def test_report_calculates_retrieval_metrics_once_per_question(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    missing_answer: bool,
) -> None:
    config = config.model_copy(update={"backends": ("bm25",)})
    api = FakeEvalApi()
    definition = registry.benchmark_definition(config.benchmark)
    ranking = definition.ranking
    assert ranking is not None
    calls = 0

    def count_ranking(
        gold: set[str], evidence: tuple[Evidence, ...], cutoffs: tuple[int, ...]
    ) -> dict[str, float]:
        nonlocal calls
        calls += 1
        return ranking.score(gold, evidence, cutoffs)

    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        if missing_answer:
            store.rewind("answer")
        monkeypatch.setitem(
            registry._BENCHMARKS,
            config.benchmark,
            replace(definition, ranking=replace(ranking, score=count_ranking)),
        )
        result = json.loads(json.dumps(build_report(store)))

    assert calls == len(dataset.cases)
    assert result["complete"] == (not missing_answer)
    assert result["backends"]["bm25"]["retrieval"]["recall_all@5"] == 1.0


def test_context_evidence_reports_cutoff_from_actual_input(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """排名可命中全部金标，回答上下文只计完整保留的候选。"""
    config = config.model_copy(update={"backends": ("bm25",), "evidence_tokens": 15})
    reader = reader_for(config)
    case = Case(
        "q1",
        "history",
        dataset.cases[0].query,
        Reference("multi-session", "SECRET-GOLD", ("first", "second", "third")),
    )
    dataset = Dataset(dataset.release, (case,), dataset.histories)
    retrieved = Retrieval(
        evidence=(
            Evidence(text="full item", session_ids=("first",)),
            Evidence(text="cut inside candidate", session_ids=("second",)),
            Evidence(text="fits", session_ids=("third",)),
        ),
        is_ranked=True,
        sources_mappable=True,
    )
    api = FakeEvalApi()
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, (case,)), (case,)
        ) as store,
    ):
        store.put("bm25", "q1", "retrieve", retrieved, 0.1)
        execute(store, dataset, reader, client)
        result = json.loads(json.dumps(build_report(store)))
        assert result["complete"]
        group = result["backends"]["bm25"]
        assert group["retrieval"]["recall_all@5"] == 1.0
        assert group["context_evidence_coverage"] == {
            "eligible_questions": 1,
            "mapped_questions": 1,
            "any_complete_rate": 1.0,
            "all_complete_rate": 0.0,
            "mean_gold_session_coverage": 2 / 3,
        }
        assert "Evidence:\nfull item\n\nfits\n\nQuestion:" in api.reader_prompts[0]
        answer = store.get("bm25", "q1", "answer")
        assert answer and isinstance(answer.payload, dict)
        assert answer.payload["used_candidate_ranks"] == [1, 3]
        saved = store.get("bm25", "q1", "score")
        assert saved is not None
        assert Score.model_validate(saved.payload).model_dump().keys() == {
            "correct",
            "judge",
        }


@pytest.mark.parametrize("source_ids", [[], [MESSAGE_ID, "9" * 32]])
def test_mnemotrace_unmapped_sources_skip_evidence_metrics(
    tmp_path: Path, config: Config, dataset: Dataset, source_ids: list[str]
) -> None:
    """候选缺少来源或来源只能部分映射时，仍可完成问答评分。"""
    config = config.model_copy(update={"backends": ("mnemotrace",)})
    api = FakeEvalApi(fail_recall=False)

    def handle(request: httpx.Request) -> httpx.Response:
        response = api.handle(request)
        if request.url.path.endswith("/recall"):
            body = response.json()
            body["evidence"][0]["source_message_ids"] = source_ids
            return httpx.Response(200, json=body)
        return response

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.create(
            tmp_path, make_manifest(config, dataset, dataset.cases), dataset.cases
        ) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        record = store.get("mnemotrace", dataset.cases[0].id, "retrieve")
        assert record is not None
        retrieved = Retrieval.model_validate(record.payload)
        assert retrieved.is_ranked and not retrieved.sources_mappable
        result = json.loads(json.dumps(build_report(store)))

    assert result["complete"]
    group = result["backends"]["mnemotrace"]
    assert group["scored_questions"] == 1
    assert group["retrieval"] is None
    assert group["context_evidence_coverage"]["mapped_questions"] == 0
    assert group["context_evidence_coverage"]["all_complete_rate"] is None


def test_report_rejects_score_that_differs_from_recomputation(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """逐题评分不一致时，报告仍汇总有效的召回和回答。"""
    config = config.model_copy(update={"backends": ("bm25",)})
    case = dataset.cases[0]
    manifest = make_manifest(config, dataset, dataset.cases)
    with (
        httpx.Client(transport=httpx.MockTransport(FakeEvalApi().handle)) as client,
        Store.create(tmp_path, manifest, dataset.cases) as store,
    ):
        execute(store, dataset, reader_for(config), client)
        saved = store.get("bm25", case.id, "score")
        assert saved is not None
        score = Score.model_validate(saved.payload)
        store.rewind("score")
        store.put(
            "bm25",
            case.id,
            "score",
            score.model_copy(update={"correct": not score.correct}),
            saved.seconds,
        )
        result = json.loads(json.dumps(build_report(store)))

    assert not result["complete"] and not result["publishable"]
    assert result["errors"] == [f"bm25/{case.id} 的评分与原始输出不一致"]
    group = result["backends"]["bm25"]
    assert group["retrieval"]["recall_all@5"] == 1.0
    assert group["latency"]["answer"]["samples"] == 1
    assert group["scored_questions"] == 0 and "score" not in group["latency"]


def test_locomo_reports_unmapped_labels_and_adversarial_accuracy(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """证据无法映射的可答题仍计入主问答指标，对抗题单列。"""
    config = config.model_copy(update={"benchmark": "locomo", "backends": ("bm25",)})
    original = dataset.cases[0]
    case = Case(
        original.id,
        original.history_id,
        original.query,
        Reference("single-hop", "SECRET-GOLD", ("t1",), unmapped_evidence=("t1; t9",)),
    )
    adversarial = Case(
        "adversarial",
        original.history_id,
        original.query,
        Reference("adversarial", "SECRET-GOLD", abstention=True),
    )
    cases = (case, adversarial)
    dataset = Dataset(
        dataset.release.model_copy(update={"question_count": len(cases)}),
        cases,
        dataset.histories,
    )
    api = FakeEvalApi()
    reader = reader_for(config)
    with (
        httpx.Client(transport=httpx.MockTransport(api.handle)) as client,
        Store.create(tmp_path, make_manifest(config, dataset, cases), cases) as store,
    ):
        execute(store, dataset, reader, client)
        result = json.loads(json.dumps(build_report(store)))
    assert result["complete"]
    assert result["verdict_format"] == "strict_yes_no"
    assert result["unmapped_evidence"] == [
        {"question_id": case.id, "labels": ["t1; t9"]}
    ]
    group = result["backends"]["bm25"]
    assert group["qa"]["questions"] == 1
    assert group["abstention"]["questions"] == 1
    assert group["scored_questions"] == 2
    assert group["retrieval"] is None
    assert group["evidence_coverage"]["eligible"] == 0


@pytest.mark.parametrize(
    ("all_backends", "source_status"),
    [(False, "verified"), (True, "verified"), (True, "missing"), (True, "different")],
)
def test_longmemeval_report_requires_three_groups_and_macro_average(
    tmp_path: Path,
    config: Config,
    dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    all_backends: bool,
    source_status: str,
) -> None:
    """验证完整性和发布门槛，并区分题目加权与题型等权正确率。"""
    if not all_backends:
        config = config.model_copy(update={"backends": ("mnemotrace", "full-context")})
    categories = sorted(longmemeval.CATEGORIES)
    cases = tuple(
        Case(
            f"q{index}",
            "history",
            dataset.cases[0].query,
            Reference(category, f"SECRET-GOLD-{category}", ("s1",)),
        )
        for index, category in enumerate((*categories, categories[0]))
    )
    release = dataset.release.model_copy(update={"question_count": len(cases)})
    dataset = Dataset(release, cases, dataset.histories)
    source = None if source_status == "missing" else "a" * 40
    monkeypatch.setattr(runner, "source_commit", lambda _: source)
    committed = {
        "verified": provenance.code_fingerprint(),
        "missing": None,
        "different": "other-fingerprint",
    }[source_status]
    monkeypatch.setattr(report, "committed_fingerprint", lambda _: committed)
    publishable = all_backends and source_status == "verified"

    api = FakeEvalApi(fail_recall=False)
    # 并发裁判的请求顺序不固定，按题型标记匹配两道正确答案。
    correct = f"SECRET-GOLD-{categories[0]}".encode()

    def handle(request: httpx.Request) -> httpx.Response:
        response = api.handle(request)
        if request.url.port != 8002:
            return response
        body = response.json()
        body["choices"][0]["message"]["content"] = (
            "yes" if correct in request.content else "no"
        )
        return httpx.Response(200, json=body)

    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.create(tmp_path, make_manifest(config, dataset, cases), cases) as store,
    ):
        execute(store, dataset, reader, client)
        result = json.loads(json.dumps(build_report(store)))
        assert result["complete"] and result["publishable"] == publishable
        assert result["source_verified"] == (source_status == "verified")
        assert result["all_required_backends"] == all_backends
        assert result["verdict_format"] == "strict_yes_no"
        assert result["actual_judge_models"] == ["judge"]
        assert result["longmemeval_judge"] == {
            "template": "upstream",
            "reference_model": "gpt-4o-2024-08-06",
            "uses_reference_model": False,
        }
        assert result["settings"]["top_k"] == config.top_k
        assert result["settings"]["evidence_tokens"] == config.evidence_tokens
        assert result["settings"]["mnemotrace"]["version"] == "fixture"
        assert "base_url" not in json.dumps(result["settings"])
        assert "key_env" not in json.dumps(result["settings"])
        full = result["backends"]["full-context"]
        assert full["qa"]["accuracy"] == pytest.approx(2 / 7)
        assert full["task_averaged_accuracy"] == pytest.approx(1 / 6)
        assert full["scored_questions"] == len(cases)
        assert full["total_write_cost_usd"] is None
        directory = store.directory

    monkeypatch.setattr(cli, "_RUNS", tmp_path)
    monkeypatch.setattr("sys.argv", ["eval", "report", "--run-dir", str(directory)])
    assert cli.main() == 0
    args = ["eval", "validate", "--run-dir", str(directory)]
    monkeypatch.setattr("sys.argv", args)
    assert cli.main() == 0
    monkeypatch.setattr("sys.argv", ["eval", "export", "--run-dir", str(directory)])
    assert cli.main() == (0 if publishable else 1)


def test_rewind_keeps_raw_model_responses_and_total_usage(
    tmp_path: Path, config: Config, dataset: Dataset
) -> None:
    """用最新有效裁判结果计分，累计截断、无效裁判与成功调用的实际用量。"""
    prices = {"input_usd_per_million": 1.0, "output_usd_per_million": 2.0}
    assert config.judge is not None
    config = config.model_copy(
        update={
            "backends": ("full-context",),
            "reader": config.reader.model_copy(update=prices),
            "judge": config.judge.model_copy(update=prices),
        }
    )
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    responses = iter(
        (
            ("reader", "first answer", "stop", 20),
            ("judge", "no", "stop", 30),
            ("reader", "partial answer", "length", 40),
            ("reader", "latest answer", "stop", 50),
            ("judge", "invalid verdict", "stop", 60),
            ("judge", "yes", "stop", 70),
        )
    )

    def handle(request: httpx.Request) -> httpx.Response:
        model, answer, reason, tokens = next(responses)
        assert request.url.port == (8001 if model == "reader" else 8002)
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": answer}, "finish_reason": reason}],
                "usage": {"prompt_tokens": tokens, "completion_tokens": 2},
            },
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.create(tmp_path, make_manifest(config, dataset, cases), cases) as store,
    ):
        execute(store, dataset, reader, client)
        assert build_report(store)["complete"]
        store.rewind("answer")
        for _ in range(2):
            execute(store, dataset, reader, client)
        partial_report = json.loads(json.dumps(build_report(store)))
        assert not partial_report["complete"] and not partial_report["publishable"]
        assert partial_report["errors"] == ["缺少 1 条阶段记录"]
        partial_group = partial_report["backends"]["full-context"]
        assert partial_group["scored_questions"] == 0
        assert {
            stage: latency["samples"]
            for stage, latency in partial_group["latency"].items()
        } == {"ingest": 1, "retrieve": 1, "answer": 1, "query_to_answer": 1}
        execute(store, dataset, reader, client)
        report = json.loads(json.dumps(build_report(store)))
        assert report["complete"]
        group = report["backends"]["full-context"]
        assert group["qa"] == {"correct": 1, "questions": 1, "accuracy": 1.0}
        for role, tokens in (("reader", 110), ("judge", 160)):
            usage = group[f"{role}_usage"]
            assert usage["requests"] == usage["measured"] == 3
            assert usage["prompt_tokens"] == tokens and usage["completion_tokens"] == 6
            assert usage["cost_usd"] == pytest.approx((tokens + 12) / 1_000_000)
        store.export()
        events = (store.directory / "events.jsonl").read_text(encoding="utf-8")
        calls = [
            event["value"]
            for line in events.splitlines()
            if (event := json.loads(line))["kind"] == "model_call"
        ]
        assert [call["raw"]["choices"][0]["message"]["content"] for call in calls] == [
            "first answer",
            "no",
            "partial answer",
            "latest answer",
            "invalid verdict",
            "yes",
        ]


def test_cost_reports_known_usage_when_model_attempts_lack_totals(
    tmp_path: Path, config: Config, dataset: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缺用量的请求保留在流水中，已返回的部分用量仍计费且脱敏。"""
    key = "fixture-key-12345"
    monkeypatch.setenv("EVAL_FIXTURE_READER_KEY", key)
    config = config.model_copy(
        update={
            "backends": ("full-context",),
            "reader": config.reader.model_copy(
                update={
                    "key_env": "EVAL_FIXTURE_READER_KEY",
                    "input_usd_per_million": 1.0,
                    "output_usd_per_million": 1.0,
                }
            ),
        }
    )
    reader = reader_for(config)
    cases = preflight(config, dataset, reader)
    requests = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        if request.url.port == 8002:
            return FakeEvalApi().handle(request)
        assert request.headers["Authorization"] == f"Bearer {key}"
        requests += 1
        if requests == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        if requests == 2:
            return httpx.Response(
                503,
                json={"message": f"failed for {key}", "usage": {"prompt_tokens": 10}},
            )
        return FakeEvalApi().handle(request)

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        Store.create(tmp_path, make_manifest(config, dataset, cases), cases) as store,
    ):
        for _ in range(3):
            execute(store, dataset, reader, client)
        report = json.loads(json.dumps(build_report(store)))
        assert report["complete"]
        usage = report["backends"]["full-context"]["reader_usage"]
        assert usage["requests"] == 3 and usage["measured"] == 1
        assert usage["cost_usd"] is None and usage["prompt_tokens"] is None
        assert (
            usage["measured_prompt_tokens"] == 30
            and usage["measured_completion_tokens"] == 2
        )
        assert usage["measured_cost_usd"] == pytest.approx(32 / 1_000_000)
        calls = [
            event["value"]
            for event in store.events()
            if event["kind"] == "model_call" and event["stage"] == "answer"
        ]
        assert (
            isinstance(calls[0], dict)
            and calls[0]["status"] is None
            and calls[0]["raw"] is None
        )
        assert isinstance(calls[1], dict) and calls[1]["status"] == 503
        assert key not in json.dumps(calls) and "failed for [redacted]" in json.dumps(
            calls
        )

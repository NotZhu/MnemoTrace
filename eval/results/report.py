"""从逐题原始记录验证运行并重算质量和成本汇总。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import ceil
from statistics import fmean

from pydantic import ValidationError

from ..benchmarks import longmemeval
from ..benchmarks.scoring import retrieval_metrics, score_answer
from ..benchmarks.verdict import verdict_format
from ..config import ALL_BACKENDS, Config, Model
from ..contracts import (
    Answer,
    BackendName,
    Benchmark,
    Case,
    ContextEvidence,
    ModelCall,
    Retrieval,
    Score,
)
from ..http import EvaluationError
from .artifacts import RetainedSpace, Store
from .provenance import committed_fingerprint

type _StageKey = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class _RunCoverage:
    expected_stages: set[_StageKey]
    retained_spaces: list[RetainedSpace]
    pending_cleanup_count: int


@dataclass
class _Usage:
    requests: int = 0
    measured: int = 0
    measured_inputs: int = 0
    measured_outputs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, call: ModelCall) -> None:
        self.requests += 1
        if call.prompt_tokens is not None:
            self.measured_inputs += 1
            self.input_tokens += call.prompt_tokens
        if call.completion_tokens is not None:
            self.measured_outputs += 1
            self.output_tokens += call.completion_tokens
        if call.prompt_tokens is not None and call.completion_tokens is not None:
            self.measured += 1

    def summary(self, model: Model | None) -> dict[str, int | float | None]:
        cost = None
        if (
            model is not None
            and model.input_usd_per_million is not None
            and model.output_usd_per_million is not None
            and (self.measured_inputs or self.measured_outputs or not self.requests)
        ):
            cost = (
                self.input_tokens * model.input_usd_per_million
                + self.output_tokens * model.output_usd_per_million
            ) / 1_000_000
        return {
            "requests": self.requests,
            "measured": self.measured,
            "prompt_tokens": self.input_tokens
            if self.measured_inputs == self.requests
            else None,
            "completion_tokens": self.output_tokens
            if self.measured_outputs == self.requests
            else None,
            "cost_usd": cost if self.measured == self.requests else None,
            "measured_prompt_tokens": self.input_tokens,
            "measured_completion_tokens": self.output_tokens,
            "measured_cost_usd": cost,
        }


@dataclass
class _BackendMetrics:
    categories: dict[str, list[bool]] = field(default_factory=lambda: defaultdict(list))
    qa_results: list[bool] = field(default_factory=list)
    abstentions: list[bool] = field(default_factory=list)
    retrieval: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    retrieval_eligible: int = 0
    retrieval_mapped: int = 0
    context_evidence: list[ContextEvidence] = field(default_factory=list)
    latency_seconds: dict[str, list[float]] = field(
        default_factory=lambda: defaultdict(list)
    )
    context_tokens: list[int] = field(default_factory=list)
    reader_models: set[str] = field(default_factory=set)
    judge_models: set[str] = field(default_factory=set)
    reader: _Usage = field(default_factory=_Usage)
    judge: _Usage = field(default_factory=_Usage)


def build_report(store: Store) -> dict[str, object]:
    """验证冻结后的题目覆盖，并基于原始记录生成报告。"""
    manifest = store.manifest
    config = manifest.config
    benchmark = config.benchmark
    cases = tuple(store.questions())
    errors: list[str] = []
    coverage = _check_run_coverage(store, cases, errors)
    groups: dict[str, _BackendMetrics] = {
        name: _BackendMetrics() for name in config.backends
    }
    event_failures = _summarize_events(store, coverage.expected_stages, groups, errors)
    _recompute_questions(store, cases, groups, errors)

    reader_models = {
        model for group in groups.values() for model in group.reader_models
    }
    judge_models = {model for group in groups.values() for model in group.judge_models}
    if len(reader_models) > 1 or len(judge_models) > 1:
        errors.append("回答或裁判响应出现不同实际模型版本")
    all_required_backends = set(config.backends) == set(ALL_BACKENDS)
    source_verified = (
        committed_fingerprint(manifest.source_commit) == manifest.code_sha256
    )
    complete = not errors
    publishable = (
        complete
        and not coverage.retained_spaces
        and len(cases) == manifest.dataset.question_count
        and all_required_backends
        and source_verified
    )
    result: dict[str, object] = {
        "run_id": manifest.id,
        "benchmark": benchmark,
        "dataset_revision": manifest.dataset.revision,
        "dataset_questions": manifest.dataset.question_count,
        "dataset_files": manifest.dataset.files,
        "protocol_version": manifest.protocol_version,
        "source_commit": manifest.source_commit,
        "source_verified": source_verified,
        "code_sha256": manifest.code_sha256,
        "settings": manifest.public()["config"],
        "verdict_format": verdict_format(benchmark),
        "complete": complete,
        "publishable": publishable,
        "retained_spaces": coverage.retained_spaces,
        "pending_cleanup_count": coverage.pending_cleanup_count,
        "errors": errors,
        "all_required_backends": all_required_backends,
        "expected_questions_per_backend": manifest.expected_questions,
        "historical_stage_failures": dict(event_failures),
        "actual_reader_models": sorted(reader_models),
        "actual_judge_models": sorted(judge_models),
        "backends": {
            name: _group_summary(config, group) for name, group in groups.items()
        },
    }
    if benchmark == "longmemeval-s":
        result["longmemeval_judge"] = {
            "template": "upstream",
            "reference_model": longmemeval.REFERENCE_JUDGE,
            "uses_reference_model": judge_models == {longmemeval.REFERENCE_JUDGE},
        }
    if benchmark == "locomo":
        result["unmapped_evidence"] = [
            {"question_id": case.id, "labels": case.reference.unmapped_evidence}
            for case in cases
            if case.reference.unmapped_evidence
        ]
    return result


def _check_run_coverage(
    store: Store, cases: tuple[Case, ...], errors: list[str]
) -> _RunCoverage:
    manifest = store.manifest
    if (
        tuple(case.id for case in cases) != manifest.question_ids
        or len(cases) != manifest.expected_questions
    ):
        errors.append("实际题目清单与冻结清单不一致")
    expected_stages: set[_StageKey] = {
        (name, case.id, stage)
        for name in manifest.config.backends
        for case in cases
        for stage in ("retrieve", "answer", "score")
    }
    actual_stages = store.stage_keys()
    missing_count = len(expected_stages - actual_stages)
    unexpected_count = len(actual_stages - expected_stages)
    if missing_count:
        errors.append(f"缺少 {missing_count} 条阶段记录")
    if unexpected_count:
        errors.append(f"出现 {unexpected_count} 条未声明的阶段记录")

    registered_spaces = store.active()
    retained_spaces = store.retained_spaces()
    pending_cleanup_count = len(registered_spaces - retained_spaces.keys())
    if pending_cleanup_count:
        errors.append(f"有 {pending_cleanup_count} 个资源未确认清理")
    return _RunCoverage(
        expected_stages=expected_stages,
        retained_spaces=list(retained_spaces.values()),
        pending_cleanup_count=pending_cleanup_count,
    )


def _summarize_events(
    store: Store,
    expected_stages: set[_StageKey],
    groups: dict[str, _BackendMetrics],
    errors: list[str],
) -> Counter[str]:
    failures: Counter[str] = Counter()
    for event in store.events():
        name = event["backend"]
        stage = event["stage"]
        kind = event["kind"]
        if kind in {"failed", "restore_failed"}:
            failures[f"{name}:{stage}"] += 1
        elif kind == "succeeded" and stage == "ingest":
            value = event["value"]
            seconds = value.get("seconds") if isinstance(value, dict) else None
            if name in groups and isinstance(seconds, float):
                groups[name].latency_seconds["ingest"].append(seconds)
        elif kind == "model_call":
            if (name, event["subject"], stage) not in expected_stages or stage not in {
                "answer",
                "score",
            }:
                errors.append("模型调用记录超出冻结的题目或阶段范围")
                continue
            try:
                call = ModelCall.model_validate(event["value"])
            except ValidationError:
                errors.append("模型调用记录无效")
                continue
            group = groups[name]
            usage = group.reader if stage == "answer" else group.judge
            usage.add(call)
    return failures


def _recompute_questions(
    store: Store,
    cases: tuple[Case, ...],
    groups: dict[str, _BackendMetrics],
    errors: list[str],
) -> None:
    config = store.manifest.config
    for name in config.backends:
        group = groups[name]
        for case in cases:
            try:
                error = _recompute_question(store, config.benchmark, name, case, group)
            except (EvaluationError, ValidationError):
                error = f"{name}/{case.id} 的阶段记录无效"
            if error is not None:
                errors.append(error)


def _recompute_question(
    store: Store,
    benchmark: Benchmark,
    name: BackendName,
    case: Case,
    group: _BackendMetrics,
) -> str | None:
    if case.reference.has_retrieval_labels:
        group.retrieval_eligible += 1
    retrieval_record, answer_record, score_record = (
        store.get(name, case.id, stage) for stage in ("retrieve", "answer", "score")
    )
    if retrieval_record is None:
        return None
    retrieved = Retrieval.model_validate(retrieval_record.payload)
    group.latency_seconds["retrieve"].append(retrieval_record.seconds)
    metrics = retrieval_metrics(benchmark, case, retrieved)
    if metrics is not None:
        group.retrieval_mapped += 1
        for metric, value in metrics.items():
            group.retrieval[metric].append(value)

    if answer_record is None:
        return None
    answer = Answer.model_validate(answer_record.payload)
    group.latency_seconds["answer"].append(answer_record.seconds)
    group.latency_seconds["query_to_answer"].append(
        retrieval_record.seconds + answer_record.seconds
    )
    group.context_tokens.append(answer.context_tokens)
    group.reader_models.add(answer.completion.model)

    if score_record is None:
        return None
    stored = Score.model_validate(score_record.payload)
    score = score_answer(
        benchmark,
        case,
        retrieved,
        answer,
        judge=stored.judge,
        full=name == "full-context",
    )
    if score != stored:
        return f"{name}/{case.id} 的评分与原始输出不一致"

    group.categories[score.category].append(score.correct)
    if score.context_evidence is not None:
        group.context_evidence.append(score.context_evidence)
    if not (benchmark == "locomo" and score.abstention):
        group.qa_results.append(score.correct)
    if score.abstention:
        group.abstentions.append(score.correct)
    group.latency_seconds["score"].append(score_record.seconds)
    if score.judge is not None:
        group.judge_models.add(score.judge.model)
    return None


def _group_summary(config: Config, group: _BackendMetrics) -> dict[str, object]:
    summary: dict[str, object] = {
        "qa": _accuracy(group.qa_results),
        "abstention": _accuracy(group.abstentions),
        "scored_questions": sum(map(len, group.categories.values())),
        "by_category": {
            category: _accuracy(values) for category, values in group.categories.items()
        },
        "retrieval": (
            {metric: fmean(values) for metric, values in group.retrieval.items()}
            if group.retrieval_mapped
            and group.retrieval_mapped == group.retrieval_eligible
            else None
        ),
        "evidence_coverage": {
            "mapped": group.retrieval_mapped,
            "eligible": group.retrieval_eligible,
        },
        "latency": {
            stage: _latency(values)
            for stage, values in group.latency_seconds.items()
            if values
        },
        "mean_context_tokens": fmean(group.context_tokens)
        if group.context_tokens
        else None,
        "reader_usage": group.reader.summary(config.reader),
        "judge_usage": group.judge.summary(config.judge),
        "write_and_embedding_cost_usd": None,
    }
    if config.benchmark == "longmemeval-s":
        summary["task_averaged_accuracy"] = longmemeval.task_averaged_accuracy(
            group.categories
        )
        summary["context_evidence_coverage"] = longmemeval.summarize_context_evidence(
            group.context_evidence, group.retrieval_eligible
        )
    return summary


def _accuracy(values: list[bool]) -> dict[str, int | float | None]:
    count = len(values)
    correct = sum(values)
    return {
        "correct": correct,
        "questions": count,
        "accuracy": correct / count if count else None,
    }


def _latency(samples: list[float]) -> dict[str, float | int]:
    ordered = sorted(samples)
    return {
        "samples": len(ordered),
        "p50_seconds": ordered[ceil(len(ordered) * 0.5) - 1],
        "p95_seconds": ordered[ceil(len(ordered) * 0.95) - 1],
    }

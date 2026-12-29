"""从逐题原始记录验证运行并重算质量和成本汇总。"""

from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from math import ceil
from statistics import fmean
from typing import Protocol

from pydantic import ValidationError

from ..benchmarks.definition import BenchmarkDefinition
from ..benchmarks.registry import benchmark_definition
from ..benchmarks.scoring import score_answer
from ..config import ALL_BACKENDS, ModelSettings, PublicConfig
from ..contracts import (
    EVIDENCE_SEPARATOR,
    Answer,
    Benchmark,
    Case,
    ContextEvidence,
    EvaluationError,
    Evidence,
    ModelCall,
    Retrieval,
    Score,
)
from ..mnemotrace import verify_retrieval
from ..reader import Reader
from .artifacts import (
    RESULT_STAGES,
    Event,
    PublicManifest,
    QuestionResult,
    RetainedSpace,
)
from .provenance import committed_fingerprint
from .write_usage import WriteMetrics


class ReportSource(Protocol):
    """提供报告重算所需的本地状态或公开记录。"""

    def report_manifest(self) -> PublicManifest: ...

    def questions(self) -> Iterator[Case]: ...

    def results(self) -> Iterator[QuestionResult]:
        """按对照组和题目 ID 的升序逐题返回已提交阶段。"""
        ...

    def events(self) -> Iterator[Event]: ...

    def space_status(self) -> tuple[list[RetainedSpace], int]: ...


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

    def summary(self, model: ModelSettings | None) -> dict[str, int | float | None]:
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
    reranked: int = 0
    not_reranked: int = 0
    writes: WriteMetrics | None = None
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
    source_tokens: list[int] = field(default_factory=list)
    source_messages_used: int = 0
    sources_truncated: int = 0
    reader_models: set[str] = field(default_factory=set)
    judge_models: set[str] = field(default_factory=set)
    reader: _Usage = field(default_factory=_Usage)
    judge: _Usage = field(default_factory=_Usage)


def build_report(source: ReportSource) -> dict[str, object]:
    """验证冻结后的题目覆盖，并基于原始记录生成报告。"""
    manifest = source.report_manifest()
    PublicManifest.validate_protocol_version(manifest.protocol_version)
    config = manifest.config
    benchmark = config.benchmark
    definition = benchmark_definition(benchmark)
    cases = tuple(source.questions())
    errors: list[str] = []
    if error := definition.ranking_budget_error(config.backends, config.top_k):
        errors.append(error)
    questions = {case.id: case for case in cases}
    if (
        tuple(case.id for case in cases) != manifest.question_ids
        or len(cases) != manifest.expected_questions
        or len(questions) != len(cases)
    ):
        errors.append("实际题目清单与冻结清单不一致")
    retained_spaces, pending_cleanup_count = source.space_status()
    if pending_cleanup_count:
        errors.append(f"有 {pending_cleanup_count} 个资源未确认清理")
    eligible = sum(case.reference.has_retrieval_labels for case in cases)
    groups: dict[str, _BackendMetrics] = {
        name: _BackendMetrics(retrieval_eligible=eligible) for name in config.backends
    }
    if "mnemotrace" in groups and config.mnemotrace is not None:
        groups["mnemotrace"].writes = WriteMetrics(config.mnemotrace)
    event_failures = _summarize_events(source, questions, groups, errors)
    _recompute_questions(source, config, questions, groups, errors)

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
        and not retained_spaces
        and len(cases) == manifest.dataset.question_count
        and all_required_backends
        and source_verified
    )
    result: dict[str, object] = {
        "run_id": manifest.id,
        "started_at": manifest.started_at.isoformat(),
        "benchmark": benchmark,
        "dataset_revision": manifest.dataset.revision,
        "dataset_questions": manifest.dataset.question_count,
        "dataset_files": manifest.dataset.files,
        "protocol_version": manifest.protocol_version,
        "source_commit": manifest.source_commit,
        "source_verified": source_verified,
        "code_sha256": manifest.code_sha256,
        "settings": config.model_dump(mode="json"),
        "verdict_format": definition.verdict.format,
        "complete": complete,
        "publishable": publishable,
        "retained_spaces": retained_spaces,
        "pending_cleanup_count": pending_cleanup_count,
        "errors": errors,
        "all_required_backends": all_required_backends,
        "expected_questions_per_backend": manifest.expected_questions,
        "historical_stage_failures": dict(event_failures),
        "actual_reader_models": sorted(reader_models),
        "actual_judge_models": sorted(judge_models),
        "backends": {
            name: _group_summary(name, config, group, definition)
            for name, group in groups.items()
        },
    }
    if definition.run_details is not None:
        _merge_report_details(
            result, definition.run_details(cases, judge_models), section="运行报告"
        )
    return result


def _summarize_events(
    source: ReportSource,
    questions: dict[str, Case],
    groups: dict[str, _BackendMetrics],
    errors: list[str],
) -> Counter[str]:
    failures: Counter[str] = Counter()
    histories = {case.history_id for case in questions.values()}
    for event in source.events():
        name = event["backend"]
        stage = event["stage"]
        kind = event["kind"]
        if kind.startswith("write_"):
            metrics = groups.get(name)
            if (
                metrics is None
                or metrics.writes is None
                or stage != "ingest"
                or event["subject"] not in histories
            ):
                raise EvaluationError("写入用量事件超出评测范围")
            metrics.writes.add(event)
        elif kind == "failed":
            failures[f"{name}:{stage}"] += 1
        elif kind == "succeeded" and stage == "ingest":
            value = event["value"]
            seconds = value.get("seconds") if isinstance(value, dict) else None
            if name in groups and isinstance(seconds, float):
                groups[name].latency_seconds["ingest"].append(seconds)
        elif kind == "model_call":
            if (
                name not in groups
                or event["subject"] not in questions
                or stage not in {"answer", "score"}
            ):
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
    source: ReportSource,
    config: PublicConfig,
    questions: dict[str, Case],
    groups: dict[str, _BackendMetrics],
    errors: list[str],
) -> None:
    benchmark = config.benchmark
    definition = benchmark_definition(benchmark)
    reader = (
        Reader.from_config(config)
        if config.mnemotrace
        and config.mnemotrace.include_source_messages
        and "mnemotrace" in config.backends
        else None
    )
    previous: tuple[str, str] | None = None
    recorded = unexpected = 0
    for result in source.results():
        key = (result.backend, result.question_id)
        if previous is not None and key <= previous:
            errors.append(f"{key[0]}/{key[1]} 的逐题记录重复或顺序错误")
            continue
        previous = key
        count = sum(
            record is not None
            for record in (result.retrieve, result.answer, result.score)
        )
        case = questions.get(result.question_id)
        group = groups.get(result.backend)
        if case is None or group is None:
            unexpected += count
            continue
        recorded += count
        try:
            error = _recompute_question(
                benchmark,
                definition,
                case,
                result,
                group,
                reader if result.backend == "mnemotrace" else None,
                config,
            )
            if error is not None:
                errors.append(f"{key[0]}/{key[1]} 的{error}")
        except (EvaluationError, ValidationError):
            errors.append(f"{key[0]}/{key[1]} 的阶段记录无效")

    missing = len(questions) * len(groups) * len(RESULT_STAGES) - recorded
    if missing:
        errors.append(f"缺少 {missing} 条阶段记录")
    if unexpected:
        errors.append(f"出现 {unexpected} 条未声明的阶段记录")


def _rebuild_answer_context(
    case: Case,
    retrieved: Retrieval,
    answer: Answer,
    reader: Reader | None,
    *,
    full_context: bool,
) -> tuple[Evidence, ...] | str:
    """按冻结排名重建实际装入的证据，校验失败时返回报告错误描述。"""
    # 排名只使用原始候选，覆盖率另按实际装入的来源重建。
    ranks = answer.used_candidate_ranks
    candidates = retrieved.evidence
    if any(rank < 1 or rank > len(candidates) for rank in ranks) or any(
        left >= right for left, right in pairwise(ranks)
    ):
        return "装入候选的排名越界或顺序错误"
    if full_context and len(ranks) != len(candidates):
        return "全文组缺少候选"
    selected = tuple(candidates[rank - 1] for rank in ranks)
    if reader is not None:
        packed = reader.pack(retrieved, full=False)
        if (
            packed.candidate_ranks != ranks
            or packed.text != answer.context
            or packed.source_ids != answer.used_source_ids
            or packed.source_tokens != answer.source_tokens
            or packed.sources_truncated != answer.sources_truncated
            or reader.token_count(packed.text) != answer.context_tokens
            or reader.prompt(case.query, packed.text) != answer.prompt
        ):
            return "原文或回答上下文与冻结记录不一致"
        selected += packed.source_messages
    elif (
        retrieved.source_messages
        or retrieved.source_messages_truncated
        or answer.used_source_ids
        or answer.source_tokens
        or answer.sources_truncated
    ):
        return "未启用原文的对照组含有补充原文"
    if EVIDENCE_SEPARATOR.join(item.text for item in selected) != answer.context:
        return "回答上下文与装入候选不一致"
    return selected


def _recompute_question(
    benchmark: Benchmark,
    definition: BenchmarkDefinition,
    case: Case,
    result: QuestionResult,
    group: _BackendMetrics,
    reader: Reader | None,
    config: PublicConfig,
) -> str | None:
    retrieval_record, answer_record, score_record = (
        result.retrieve,
        result.answer,
        result.score,
    )
    if retrieval_record is None:
        return None
    retrieved = Retrieval.model_validate(retrieval_record.payload)
    if result.backend == "mnemotrace":
        assert config.mnemotrace is not None
        if verify_retrieval(retrieved, config.mnemotrace):
            group.reranked += 1
        else:
            group.not_reranked += 1
    group.latency_seconds["retrieve"].append(retrieval_record.seconds)
    metrics = definition.retrieval_metrics(case, retrieved)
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
    context_evidence = _rebuild_answer_context(
        case,
        retrieved,
        answer,
        reader,
        full_context=result.backend == "full-context",
    )
    if isinstance(context_evidence, str):
        return context_evidence
    group.source_tokens.append(answer.source_tokens)
    group.source_messages_used += len(answer.used_source_ids)
    group.sources_truncated += int(answer.sources_truncated)
    group.context_tokens.append(answer.context_tokens)
    group.reader_models.add(answer.completion.model)

    if score_record is None:
        return None
    stored = Score.model_validate(score_record.payload)
    score = score_answer(benchmark, case, answer.completion.text, judge=stored.judge)
    if score.correct != stored.correct:
        return "评分与原始输出不一致"

    reference = case.reference
    group.categories[reference.category].append(score.correct)
    if definition.context_evidence is not None:
        coverage = definition.context_evidence(
            case, retrieved.model_copy(update={"evidence": context_evidence})
        )
        if coverage is not None:
            group.context_evidence.append(coverage)
    if not reference.abstention or definition.include_abstentions_in_accuracy:
        group.qa_results.append(score.correct)
    if reference.abstention:
        group.abstentions.append(score.correct)
    group.latency_seconds["score"].append(score_record.seconds)
    if score.judge is not None:
        group.judge_models.add(score.judge.model)
    return None


def _group_summary(
    name: str,
    config: PublicConfig,
    group: _BackendMetrics,
    definition: BenchmarkDefinition,
) -> dict[str, object]:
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
        "source_messages_used": group.source_messages_used,
        "questions_with_sources": sum(n > 0 for n in group.source_tokens),
        "sources_truncated_questions": group.sources_truncated,
        "mean_source_tokens": fmean(group.source_tokens)
        if group.source_tokens
        else None,
        "reader_usage": group.reader.summary(config.reader),
        "judge_usage": group.judge.summary(config.judge),
        "total_write_cost_usd": None,
    }
    if name == "mnemotrace":
        total = group.reranked + group.not_reranked
        summary["rerank"] = {
            "applied": group.reranked,
            "not_applied": group.not_reranked,
            "application_rate": group.reranked / total if total else None,
        }
    if group.writes is not None:
        summary.update(group.writes.summary())
    if definition.group_details is not None:
        _merge_report_details(
            summary,
            definition.group_details(
                group.categories, group.context_evidence, group.retrieval_eligible
            ),
            section="对照组报告",
        )
    return summary


def _merge_report_details(
    report: dict[str, object], details: dict[str, object], *, section: str
) -> None:
    if conflicts := report.keys() & details.keys():
        fields = ", ".join(sorted(conflicts))
        raise EvaluationError(f"{section}的基准扩展使用了保留字段 {fields}")
    report.update(details)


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

"""从运行事件重算已受理写入的请求覆盖、分项费用和单位成本。"""

from dataclasses import dataclass, field

from ..config import MemorySettings
from ..contracts import EvaluationError
from ..usage import WriteAccepted, WriteCall, WriteIssue, WriteRole, WriteSucceeded
from .artifacts import Event


@dataclass
class _Requests:
    role: WriteRole
    expected_model: str
    input_price: float | None
    output_price: float | None = None
    operations: set[str] = field(default_factory=set)
    requests: int = 0
    missing: int = 0
    missing_inputs: int = 0
    missing_outputs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    priced_inputs: int = 0
    priced_outputs: int = 0
    priced_requests: int = 0
    mismatched: int = 0

    def add(self, call: WriteCall) -> None:
        self.operations.add(call.operation_id)
        self.requests += 1
        self.missing += int(call.missing_usage)
        self.missing_inputs += int(call.prompt_tokens is None)
        self.missing_outputs += int(call.completion_tokens is None)
        self.input_tokens += call.prompt_tokens or 0
        self.output_tokens += call.completion_tokens or 0
        if call.model != self.expected_model:
            self.mismatched += 1
            return
        if call.prompt_tokens is not None or (
            self.role.requires_output and call.completion_tokens is not None
        ):
            self.priced_requests += 1
            self.priced_inputs += call.prompt_tokens or 0
            self.priced_outputs += call.completion_tokens or 0

    def summary(self, covered: bool) -> dict[str, int | float | None]:
        output_price = self.output_price if self.role.requires_output else 0.0
        cost = None
        if not self.requests and covered:
            cost = 0.0
        elif (
            self.priced_requests
            and self.input_price is not None
            and output_price is not None
        ):
            cost = (
                self.priced_inputs * self.input_price
                + self.priced_outputs * output_price
            ) / 1_000_000
        return {
            "requests": self.requests,
            "measured": self.requests - self.missing,
            "missing_usage": self.missing,
            "model_mismatches": self.mismatched,
            "prompt_tokens": None if self.missing_inputs else self.input_tokens,
            "completion_tokens": None
            if not self.role.requires_output or self.missing_outputs
            else self.output_tokens,
            "measured_prompt_tokens": self.input_tokens,
            "measured_completion_tokens": None
            if not self.role.requires_output
            else self.output_tokens,
            "cost_usd": cost
            if covered and not self.missing and not self.mismatched
            else None,
            "measured_cost_usd": cost,
        }


@dataclass
class WriteMetrics:
    """按任务去重消息，按实际传输尝试计费，保留失败和重跑的开销。"""

    settings: MemorySettings
    accepted: dict[str, tuple[str, WriteAccepted]] = field(default_factory=dict)
    succeeded: dict[str, WriteSucceeded] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)
    attempts: set[str] = field(default_factory=set)
    matched: set[str] = field(default_factory=set)
    incomplete_capture: bool = False
    by_role: dict[WriteRole, _Requests] = field(init=False)

    def __post_init__(self) -> None:
        config = self.settings
        groups = (
            _Requests(
                WriteRole.EXTRACTION,
                config.write_model,
                config.write_input_usd_per_million,
                config.write_output_usd_per_million,
            ),
            _Requests(
                WriteRole.EMBEDDING,
                config.embedding_model,
                config.embedding_input_usd_per_million,
            ),
            _Requests(
                WriteRole.DECISION,
                config.decision_model,
                config.decision_input_usd_per_million,
            ),
        )
        self.by_role = {group.role: group for group in groups}

    def add(self, event: Event) -> None:
        kind, history, value = event["kind"], event["subject"], event["value"]
        if kind == "write_capture_incomplete":
            self.incomplete_capture = True
            return
        if kind == "write_accepted":
            accepted = WriteAccepted.model_validate(value)
            entry = history, accepted
            if self.accepted.setdefault(accepted.operation_id, entry) != entry:
                raise EvaluationError("同一写入任务的批次或消息数量不一致")
            return
        if kind == "write_model_call":
            call = WriteCall.model_validate(value)
            self._check_history(call.operation_id, history)
            if call.attempt_id in self.attempts:
                raise EvaluationError("重复的写入请求记录")
            self.attempts.add(call.attempt_id)
            self.matched.add(call.operation_id)
            self.by_role[call.role].add(call)
            return
        if kind == "write_succeeded":
            success = WriteSucceeded.model_validate(value)
            op = success.operation_id
            batch = self._check_history(op, history)
            if op in self.failed or success.message_count != batch.message_count:
                raise EvaluationError("写入成功回执与任务记录不一致")
            if self.succeeded.setdefault(op, success) != success:
                raise EvaluationError("重复的成功回执内容不一致")
        elif kind in {"write_failed", "write_unresolved"}:
            issue = WriteIssue.model_validate(value)
            self._check_history(issue.operation_id, history)
            if kind == "write_failed":
                if issue.operation_id in self.succeeded:
                    raise EvaluationError("写入任务终态冲突")
                self.failed.add(issue.operation_id)
        else:
            raise EvaluationError("未知写入事件")

    def _check_history(self, operation: str, history: str) -> WriteAccepted:
        entry = self.accepted.get(operation)
        if not entry or entry[0] != history:
            raise EvaluationError("写入事件未关联到同一历史的受理记录")
        return entry[1]

    def summary(self) -> dict[str, object]:
        unresolved = len(self.accepted) - len(self.succeeded) - len(self.failed)
        messages = sum(item.message_count for item in self.succeeded.values())
        # 有事实变更一定走过嵌入。只保留原文的任务可能只有抽取请求。
        missing_embeddings = sum(
            1
            for op, item in self.succeeded.items()
            if item.fact_change_count
            and op not in self.by_role[WriteRole.EMBEDDING].operations
        )
        covered = (
            bool(self.accepted)
            and not self.incomplete_capture
            and not unresolved
            and len(self.matched) == len(self.accepted)
            and self.succeeded.keys() <= self.by_role[WriteRole.EXTRACTION].operations
        )
        summaries = {
            role: group.summary(
                covered and (role is not WriteRole.EMBEDDING or not missing_embeddings)
            )
            for role, group in self.by_role.items()
        }
        costs = [row["cost_usd"] for row in summaries.values()]
        known = [cost for cost in costs if cost is not None]
        total = sum(known) if len(known) == len(costs) else None
        measured = [
            cost
            for row in summaries.values()
            if (cost := row["measured_cost_usd"]) is not None
        ]
        return {
            "write_usage": summaries[WriteRole.EXTRACTION],
            "decision_usage": summaries[WriteRole.DECISION],
            "embedding_usage": summaries[WriteRole.EMBEDDING],
            "write_coverage": {
                "accepted_operations": len(self.accepted),
                "succeeded_operations": len(self.succeeded),
                "failed_operations": len(self.failed),
                "unresolved_operations": unresolved,
                "matched_operations": len(self.matched),
                "missing_embedding_operations": missing_embeddings,
                "successful_messages": messages,
                "missing_usage_requests": sum(
                    group.missing for group in self.by_role.values()
                ),
                "incomplete_capture": self.incomplete_capture,
                "cost_complete": total is not None,
            },
            "total_write_cost_usd": total,
            "measured_write_cost_usd": sum(measured) if measured else None,
            "write_cost_per_1000_messages_usd": total * 1000 / messages
            if total is not None and messages
            else None,
        }

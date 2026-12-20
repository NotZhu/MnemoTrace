"""System One 布尔概率决策适配器。"""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass

from ...ports.inference import InferenceInputTooLarge, InvalidStructuredOutput
from ._http import InferenceHTTP, InferenceRequestError, RequestBudget, ResponsePolicy


def _json_bytes(value: object) -> int:
    # 以紧凑 JSON 的 UTF-8 字节数保守估算输入，包含字段名和分隔符。
    return len(
        json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    )


@dataclass(frozen=True)
class SystemOneDecisionModel:
    """同一份状态共享给批内所有 Noul 问题。"""

    http: InferenceHTTP
    model: str
    timeout: float
    context_window_tokens: int
    question_context_tokens: int

    def fits(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> bool:
        return self._prepare_request(state, questions) is not None

    def _prepare_request(
        self, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> dict[str, object] | None:
        """逐题填充同一份请求，任一预算不足时放弃整批。"""
        entries: dict[str, dict[str, str]] = {}
        payload: dict[str, object] = {
            "model": self.model,
            "state": dict(state),
            "questions": entries,
        }
        # 共享部分已计入 questions 的花括号，单题只需累加键、冒号和值。
        shared_bytes = _json_bytes(payload)
        total_bytes = shared_bytes
        for key, instruction in questions.items():
            question = {"type": "noul", "instructions": instruction}
            entry_bytes = _json_bytes(key) + len(b":") + _json_bytes(question)
            if shared_bytes + entry_bytes > self.question_context_tokens:
                return None
            if entries:
                total_bytes += len(b",")
            total_bytes += entry_bytes
            if total_bytes > self.context_window_tokens:
                return None
            entries[key] = question
        return payload

    async def decide(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> Mapping[str, float]:
        if not questions:
            return {}
        payload = self._prepare_request(state, questions)
        if payload is None:
            raise InferenceInputTooLarge("裁决输入超出上下文预算")
        budget = RequestBudget(asyncio.get_running_loop().time() + self.timeout)
        async with asyncio.timeout_at(budget.deadline):
            response = await self.http.post(
                "systemone",
                payload,
                budget=budget,
                mode="noul",
                policy=ResponsePolicy(
                    input_field="input_tokens",
                    output_field=None,
                    unique_keys=True,
                    validate_success=self._validate_model,
                ),
            )
        return _parse_answers(response, questions)

    def _validate_model(self, body: dict[str, object]) -> None:
        # 计量前核对模型，避免将未知模型的用量按本次请求价格计费。
        if body.get("model") != self.model:
            raise InferenceRequestError("protocol")


def _parse_answers(
    response: Mapping[str, object], questions: Mapping[str, str]
) -> dict[str, float]:
    answers = response.get("answers")
    if not isinstance(answers, dict) or answers.keys() != questions.keys():
        raise InvalidStructuredOutput("决策问题集合不匹配")
    scores: dict[str, float] = {}
    for key, answer in answers.items():
        if not isinstance(answer, dict) or answer.get("type") != "noul":
            raise InvalidStructuredOutput("决策答案类型错误")
        value = answer.get("noul")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 1
        ):
            raise InvalidStructuredOutput("决策概率无效")
        scores[key] = float(value)
    return scores

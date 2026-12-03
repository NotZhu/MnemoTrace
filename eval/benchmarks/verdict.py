"""声明各公开基准使用的判分格式。"""

from typing import Literal

from ..contracts import Benchmark

type VerdictFormat = Literal["strict_yes_no", "option_letter"]

_VERDICT_FORMATS: dict[Benchmark, VerdictFormat] = {
    "longmemeval-s": "strict_yes_no",
    "locomo": "strict_yes_no",
    "personamem-v2": "option_letter",
}


def verdict_format(benchmark: Benchmark) -> VerdictFormat:
    """返回基准用于评分和报告的判分格式。"""
    return _VERDICT_FORMATS[benchmark]


def requires_judge(benchmark: Benchmark) -> bool:
    """判断基准是否需要调用裁判模型。"""
    return verdict_format(benchmark) == "strict_yes_no"

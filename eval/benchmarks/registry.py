"""公开基准的静态注册入口。"""

from ..contracts import Benchmark
from . import locomo, longmemeval, personamem_v2
from .definition import BenchmarkDefinition

_BENCHMARKS: dict[Benchmark, BenchmarkDefinition] = {
    "longmemeval-s": longmemeval.DEFINITION,
    "locomo": locomo.DEFINITION,
    "personamem-v2": personamem_v2.DEFINITION,
}


def benchmark_definition(name: Benchmark) -> BenchmarkDefinition:
    """返回加载、执行和报告共用的基准定义。"""
    return _BENCHMARKS[name]

"""校验锁定数据集并分派到对应的基准加载器。"""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path, PurePosixPath

from pydantic import PositiveInt, TypeAdapter

from ..contracts import Benchmark, Case, Record, Session
from . import locomo, longmemeval, personamem_v2
from ._upstream import DatasetContents

_RELEASES = Path(__file__).with_name("dataset-lock.json")
_LOADERS: dict[Benchmark, Callable[[dict[str, Path]], DatasetContents]] = {
    "longmemeval-s": longmemeval.load,
    "locomo": locomo.load,
    "personamem-v2": personamem_v2.load,
}


class Release(Record):
    """记录上游修订、题量和各原始文件的校验和。"""

    revision: str
    question_count: PositiveInt
    files: dict[str, str]


@dataclass(frozen=True, slots=True)
class Dataset:
    """包含完整题目清单与已验证的输入历史。"""

    release: Release
    cases: tuple[Case, ...]
    histories: dict[str, tuple[Session, ...]]

    def select(self, question_ids: tuple[str, ...]) -> tuple[Case, ...]:
        """按原始数据顺序返回选定题目。"""
        if not question_ids:
            return self.cases
        wanted = set(question_ids)
        selected = tuple(case for case in self.cases if case.id in wanted)
        if len(selected) != len(wanted):
            raise ValueError("选择中含有未知的题目 ID")
        return selected


def verified_files(root: Path, release: Release) -> dict[str, Path]:
    """验证锁定文件的路径归属与内容哈希，再向加载器开放。"""
    root = root.resolve()
    paths = {}
    for name, expected in release.files.items():
        relative = PurePosixPath(name)
        path = (root / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(root):
            raise ValueError(f"数据路径超出配置目录 {name}")
        with path.open("rb") as file:
            if file_digest(file, "sha256").hexdigest() != expected:
                raise ValueError(f"数据文件校验和不匹配 {name}")
        paths[name] = path
    return paths


def load_dataset(name: Benchmark, root: Path) -> Dataset:
    """加载固定发布版本并检查完整题目数量和唯一性。"""
    releases = TypeAdapter(dict[str, Release]).validate_json(_RELEASES.read_bytes())
    release = releases[name]
    cases, histories = _LOADERS[name](verified_files(root, release))
    if len(cases) != release.question_count or len({case.id for case in cases}) != len(
        cases
    ):
        raise ValueError("数据集题目数量不符或 ID 重复")
    return Dataset(release, tuple(cases), histories)

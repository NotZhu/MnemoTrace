"""声明评测支持的两种判分方式。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Literal

from ..contracts import Case


@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    """由语义裁判按基准提示返回 yes 或 no。"""

    format: ClassVar[Literal["strict_yes_no"]] = "strict_yes_no"
    prompt: Callable[[Case, str], str]


@dataclass(frozen=True, slots=True)
class ChoiceVerdict:
    """按基准固定的选项字母直接判分。"""

    format: ClassVar[Literal["option_letter"]] = "option_letter"
    score: Callable[[Case, str], bool]

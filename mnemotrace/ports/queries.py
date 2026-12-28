"""定义事实筛选与分页参数。

请求入口解析并校验状态、布尔值、领域标识和元组元素。所有时刻均为有限的
UTC epoch 秒。
"""

from dataclasses import dataclass, field
from math import isfinite
from typing import Literal

from ..domain._validation import optional_timestamp, timestamp
from ..domain.entity import EntityType
from ..domain.enums import Source
from ..domain.errors import DomainError
from ..domain.ids import FactId, MessageId
from ..domain.temporal import FactKind, Schedule, TemporalValue
from ..domain.values import EntityRef, Label, Predicate

type FactState = Literal["current", "history", "all"]


MAX_GRAPH_EDGES = 500


@dataclass(frozen=True)
class GraphQuery:
    """按两端名称或谓词匹配关系事实。"""

    state: FactState = "current"
    exclude_sensitive: bool = True
    search: str | None = None
    limit: int = MAX_GRAPH_EDGES
    entity_types: tuple[EntityType, ...] = ()


@dataclass(frozen=True)
class GraphRelation:
    """同一读快照中的关系事实及两端实体。"""

    fact_id: str
    subject_id: str
    subject_name: str
    subject_type: str
    subject_created_at: float
    predicate: str
    object_id: str
    object_name: str
    object_type: str
    object_created_at: float
    text: str
    kind: FactKind
    schedule: Schedule | None
    valid_at: TemporalValue | None
    invalid_at: TemporalValue | None


def validate_min_score(min_score: float | None) -> None:
    """拒绝无法作为检索阈值的非有限分数。"""
    if min_score is not None and not isfinite(min_score):
        raise ValueError("min_score 须为有限数值")


@dataclass(frozen=True)
class FactFilter:
    """描述存储和检索共用的事实筛选条件。

    各字段条件取交集。时点取显式 valid_at，省略时使用调用传入的
    reference_time。显式查询要求事实的有效起点已知。

    Attributes:
        state: current 按左闭右开区间匹配该时点有效的事实，省略 valid_at 时
            允许起点未知。history 匹配截至该时点已截止的事实。all 读取完整
            时间线，包含未来生效和起点未知的事实，须省略 valid_at。
        valid_at: 显式有效时点，单位为 UTC epoch 秒。
        subject: 要匹配的主体。
        predicate: 要匹配的谓词。
        labels: 匹配任意一项即可的标签，空元组不限。
        source: 要匹配的事实来源，省略时不限。
        provenance: 匹配任意一项即可的原文标识，空元组不限。
        exclude_sensitive: 是否排除敏感事实。受限读取由服务端设为真。
        overlap_start: 查询区间的有效起点。排除在此时或更早已截止的事实。
        overlap_end: 查询区间的有效截止。排除在此时或更晚才生效的事实。
        query: 事实正文须包含的子串（大小写不敏感），省略时不限。

    Raises:
        ValueError: 时点无效，完整时间线指定了有效时点，或区间起点未早于截止。
    """

    state: FactState = "current"
    valid_at: float | None = None
    subject: EntityRef | None = None
    predicate: Predicate | None = None
    labels: tuple[Label, ...] = ()
    provenance: tuple[MessageId, ...] = ()
    exclude_sensitive: bool = False
    overlap_start: float | None = None
    overlap_end: float | None = None
    source: Source | None = None
    query: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("valid_at", self.valid_at),
            ("overlap_start", self.overlap_start),
            ("overlap_end", self.overlap_end),
        ):
            object.__setattr__(self, name, optional_timestamp(value, name, DomainError))
        if self.query is not None:
            if not isinstance(self.query, str):
                raise ValueError("query 须为字符串")
            normalized_query = self.query.strip()
            if not normalized_query:
                raise ValueError("query 不能为空白")
            object.__setattr__(self, "query", normalized_query)
        if self.state == "all" and self.valid_at is not None:
            raise ValueError("state 为 all 时须省略 valid_at")
        if (
            self.overlap_start is not None
            and self.overlap_end is not None
            and self.overlap_start >= self.overlap_end
        ):
            raise ValueError("overlap_start 必须早于 overlap_end")

    def effective_time(self, reference_time: float) -> float | None:
        """解析用于判断事实状态的 UTC 时点。

        Returns:
            完整时间线返回 None，其他查询优先使用显式的 valid_at。

        Raises:
            ValueError: 实际使用的 reference_time 不是有效的 UTC epoch 秒数。
        """
        if self.state == "all":
            return None
        if self.valid_at is not None:
            return self.valid_at
        return timestamp(reference_time, "reference_time", DomainError)


@dataclass(frozen=True)
class FactCursor:
    """标记上一页最后一条事实的排序位置。

    Attributes:
        created_at: 事实首次收录的 UTC epoch 秒。
        fact_id: 同一收录时刻下用于排序的事实标识。
    """

    created_at: float
    fact_id: FactId


@dataclass(frozen=True)
class FactQuery:
    """读取一页符合筛选条件的事实。

    Attributes:
        filters: 本次查询使用的事实筛选条件。
        after: 从此位置之后读取，省略时读取首页。
        limit: 单页最多返回的条数，外部请求允许 1 至 1000。
    """

    filters: FactFilter = field(default_factory=FactFilter)
    after: FactCursor | None = None
    limit: int = 100


@dataclass(frozen=True)
class TimelineCursor:
    """标记时间线上一页最后一条主事实的排序位置。

    Attributes:
        valid_at: 事实发生/生效的 UTC epoch 秒。
        fact_id: 同刻用于稳定排序的事实标识。
    """

    valid_at: float
    fact_id: FactId


@dataclass(frozen=True)
class TimelineQuery:
    """按事件发生时间倒序读取时间线主事实及其被替代的旧事实链。

    Attributes:
        exclude_sensitive: 是否排除敏感事实并截断穿过敏感节点的替换链。
        calendar_only: 仅保留日或更细精度的主轴事实，替换链不受精度限制。
        after: 向下（更早）续页游标；与 before_cursor 互斥。
        before_cursor: 向上（更新）续页游标；返回紧邻该位置之上的条数，仍按倒序排列。
        since: 主事实发生时间下界（含）。
        before: 仅读取 valid_at 严格早于该 UTC epoch 秒的主事实（用于按月跳转）。
        limit: 单页最多返回的主事实条数。
    """

    exclude_sensitive: bool = True
    after: TimelineCursor | None = None
    calendar_only: bool = False
    before_cursor: TimelineCursor | None = None
    since: float | None = None
    before: float | None = None
    limit: int = 50

    def __post_init__(self) -> None:
        if type(self.calendar_only) is not bool:
            raise ValueError("calendar_only 须为布尔值")
        if type(self.exclude_sensitive) is not bool:
            raise ValueError("exclude_sensitive 须为布尔值")
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("limit 须为正整数")
        if self.after is not None and not isinstance(self.after, TimelineCursor):
            raise ValueError("after 须为 TimelineCursor 或 None")
        if self.before_cursor is not None and not isinstance(
            self.before_cursor, TimelineCursor
        ):
            raise ValueError("before_cursor 须为 TimelineCursor 或 None")
        object.__setattr__(
            self, "before", optional_timestamp(self.before, "before", DomainError)
        )
        object.__setattr__(
            self, "since", optional_timestamp(self.since, "since", DomainError)
        )
        if self.after is not None and self.before_cursor is not None:
            raise ValueError("after 与 before_cursor 互斥")
        if (
            self.since is not None
            and self.before is not None
            and self.since >= self.before
        ):
            raise ValueError("since 必须早于 before")

"""定义带来源及有效区间的事实。"""

from dataclasses import dataclass, replace

from ._validation import (
    optional_timestamp,
    require_nonblank,
    require_tuple,
    require_type,
    timestamp,
)
from .enums import ProfileGroup, Source
from .errors import InvalidFact
from .ids import FactId, MessageId, SpaceId
from .temporal import FactKind, Schedule, TemporalValue
from .values import EntityRef, Label, LiteralValue, Predicate


@dataclass(frozen=True)
class Fact:
    """保存断言、来源和左闭右开的有效区间。

    业务有效时间由 valid_at 和 invalid_at 表示，分别为有效起点和有效截止。
    有效起点可以未知。系统记录时间由 created_at 和 expired_at 表示，
    分别为事实收录和首次记录有效截止的时刻。
    """

    id: FactId
    space_id: SpaceId
    subject: EntityRef
    predicate: Predicate
    object: EntityRef | LiteralValue
    text: str
    kind: FactKind
    valid_at: TemporalValue | None
    invalid_at: TemporalValue | None
    created_at: float
    expired_at: float | None
    provenance: tuple[MessageId, ...]
    labels: tuple[Label, ...]
    sensitive: bool
    source: Source
    schedule: Schedule | None = None
    profile_groups: tuple[ProfileGroup, ...] = ()

    def __post_init__(self) -> None:
        require_type(self.id, FactId, "id", InvalidFact)
        require_type(self.space_id, SpaceId, "space_id", InvalidFact)
        require_type(self.subject, EntityRef, "subject", InvalidFact)
        require_type(self.predicate, Predicate, "predicate", InvalidFact)
        require_type(self.object, (EntityRef, LiteralValue), "object", InvalidFact)
        require_nonblank(self.text, "text", InvalidFact)
        require_type(self.sensitive, bool, "sensitive", InvalidFact)
        require_type(self.source, Source, "source", InvalidFact)
        require_tuple(self.provenance, MessageId, "provenance", InvalidFact)
        require_tuple(self.labels, Label, "labels", InvalidFact)
        require_tuple(self.profile_groups, ProfileGroup, "profile_groups", InvalidFact)
        object.__setattr__(
            self, "profile_groups", tuple(sorted(set(self.profile_groups)))
        )
        if self.source is Source.EXTRACTED and not self.provenance:
            raise InvalidFact("抽取事实必须包含 provenance")

        require_type(self.kind, FactKind, "kind", InvalidFact)
        if self.schedule is not None:
            require_type(self.schedule, Schedule, "schedule", InvalidFact)
            if self.kind is not FactKind.PLAN:
                raise InvalidFact("只有计划可填写日程")
        valid_at, invalid_at = self.valid_at, self.invalid_at
        for name, bound in (("valid_at", valid_at), ("invalid_at", invalid_at)):
            if bound is not None:
                require_type(bound, TemporalValue, name, InvalidFact)
        created_at = timestamp(self.created_at, "created_at", InvalidFact)
        expired_at = optional_timestamp(self.expired_at, "expired_at", InvalidFact)
        if (invalid_at is None) != (expired_at is None):
            raise InvalidFact("invalid_at 和 expired_at 必须成对")
        if (
            valid_at is not None
            and invalid_at is not None
            and valid_at.value >= invalid_at.value
        ):
            raise InvalidFact("valid_at 必须早于 invalid_at")
        if expired_at is not None and expired_at < created_at:
            raise InvalidFact("expired_at 必须晚于或等于 created_at")

        try:
            self.text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise InvalidFact("text 必须能编码为 UTF-8") from exc
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "expired_at", expired_at)
        object.__setattr__(self, "provenance", tuple(dict.fromkeys(self.provenance)))
        labels = tuple(sorted(set(self.labels), key=lambda label: label.value))
        object.__setattr__(self, "labels", labels)

    def valid_at_time(self, at: float) -> bool:
        """按业务时间判断有效性，未知边界视为开放。"""
        return (self.valid_at is None or self.valid_at.value <= at) and (
            self.invalid_at is None or at < self.invalid_at.value
        )

    @property
    def is_edge(self) -> bool:
        """判断事实能否作为关系边使用。

        Returns:
            对象为实体引用时为 True。
        """
        return isinstance(self.object, EntityRef)


def validate_fact_update(before: Fact, after: Fact) -> None:
    """校验同一标识的事实更新。

    Args:
        before: 已保存的事实快照。
        after: 待保存的事实快照。

    Raises:
        ValueError: 更新违反来源追加、有效截止或固定字段约束。
    """
    if after.provenance[: len(before.provenance)] != before.provenance:
        raise ValueError("已有事实的来源只能按原顺序追加")
    if before.invalid_at is not None and after.invalid_at is None:
        raise ValueError("已截止的事实不能重开")
    expected = replace(
        before,
        invalid_at=after.invalid_at,
        expired_at=before.expired_at
        if before.expired_at is not None
        else after.expired_at,
        labels=after.labels,
        sensitive=after.sensitive,
        provenance=after.provenance,
        profile_groups=after.profile_groups,
    )
    if expected != after:
        raise ValueError("同标识的事实不能改变固定字段或首次获知时刻")


def intervals_disjoint(left: Fact, right: Fact) -> bool:
    """判断已有有效边界能否证明两个左闭右开区间错开。

    Args:
        left: 一侧事实。
        right: 另一侧事实。

    Returns:
        至少一侧在另一侧生效前或生效时已截止。
    """
    return (
        left.invalid_at is not None
        and right.valid_at is not None
        and left.invalid_at.value <= right.valid_at.value
    ) or (
        right.invalid_at is not None
        and left.valid_at is not None
        and right.invalid_at.value <= left.valid_at.value
    )

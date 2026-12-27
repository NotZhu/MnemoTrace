"""领域测试共用的合成事实。"""

import pytest

from mnemotrace.domain.enums import Source
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import EntityId, FactId, MessageId, SpaceId
from mnemotrace.domain.temporal import FactKind, TemporalValue, TimePrecision
from mnemotrace.domain.values import EntityRef, Label, Predicate


@pytest.fixture
def fact() -> Fact:
    """为事实生命周期测试提供起始快照。

    Returns:
        有生效时间及来源的未截止事实。
    """
    return Fact(
        id=FactId("fact"),
        space_id=SpaceId("space"),
        subject=EntityRef(EntityId("alice")),
        predicate=Predicate("likes"),
        object=EntityRef(EntityId("tea")),
        text="　Ａｌｉｃｅ\tlikes\ntea ",
        kind=FactKind.STATE,
        valid_at=TemporalValue(5, TimePrecision.SECOND),
        invalid_at=None,
        created_at=10,
        expired_at=None,
        provenance=(MessageId("m2"), MessageId("m1"), MessageId("m2")),
        labels=(Label("sports"), Label("food"), Label("sports")),
        sensitive=False,
        source=Source.EXTRACTED,
    )

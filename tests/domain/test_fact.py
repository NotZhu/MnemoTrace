"""验证事实断言、溯源和两条时间轴。"""

from dataclasses import replace

import pytest

from mnemotrace.domain.enums import Source
from mnemotrace.domain.errors import InvalidFact
from mnemotrace.domain.fact import Fact, validate_fact_update
from mnemotrace.domain.ids import EntityId, FactId, MessageId, SpaceId
from mnemotrace.domain.values import EntityRef, Label, LiteralValue, Predicate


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
        valid_at=5,
        invalid_at=None,
        recorded_at=10,
        expired_at=None,
        provenance=(MessageId("m2"), MessageId("m1"), MessageId("m2")),
        labels=(Label("sports"), Label("food"), Label("sports")),
        sensitive=False,
        source=Source.EXTRACTED,
    )


def test_fact_preserves_text_and_normalizes_provenance_and_labels(fact: Fact) -> None:
    assert fact.text == "　Ａｌｉｃｅ\tlikes\ntea "
    assert fact.provenance == (MessageId("m2"), MessageId("m1"))
    assert fact.labels == (Label("food"), Label("sports"))
    assert fact.is_edge
    assert type(fact.valid_at) is float


def test_manual_literal_fact_can_have_unknown_start_and_no_provenance(
    fact: Fact,
) -> None:
    manual = replace(
        fact,
        object=LiteralValue("茶"),
        source=Source.MANUAL,
        provenance=(),
        valid_at=None,
        invalid_at=30,
        expired_at=10,
    )

    assert manual.valid_at is None
    assert manual.invalid_at == 30.0
    assert manual.provenance == ()
    assert not manual.is_edge


@pytest.mark.parametrize(
    "changes",
    (
        {"text": " \t"},
        {"text": "\ud800"},
        {"space_id": "space"},
        {"subject": LiteralValue("Alice")},
        {"predicate": "likes"},
        {"object": "tea"},
        {"source": "extracted"},
        {"sensitive": 1},
        {"provenance": ()},
        {"provenance": [MessageId("m1")]},
        {"labels": ("unknown",)},
    ),
)
def test_fact_rejects_invalid_fields(fact: Fact, changes: dict[str, object]) -> None:
    with pytest.raises(InvalidFact):
        replace(fact, **changes)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("invalid_at", "expired_at"),
    (
        (12, None),
        (None, 11),
        (5, 11),
        (4, 11),
        (12, 9),
        (float("inf"), 11),
        (12, float("nan")),
    ),
)
def test_fact_rejects_invalid_time_pairs_and_intervals(
    fact: Fact, invalid_at: float | None, expired_at: float | None
) -> None:
    with pytest.raises(InvalidFact):
        replace(fact, invalid_at=invalid_at, expired_at=expired_at)


def test_fact_update_accepts_first_cutoff(fact: Fact) -> None:
    validate_fact_update(fact, replace(fact, invalid_at=30, expired_at=12))


@pytest.mark.parametrize("end", (25.0, 31.0))
def test_fact_update_accepts_cutoff_changes(fact: Fact, end: float) -> None:
    closed = replace(fact, invalid_at=30, expired_at=12)

    validate_fact_update(closed, replace(closed, invalid_at=end))

    with pytest.raises(ValueError, match="首次获知时刻"):
        validate_fact_update(closed, replace(closed, invalid_at=end, expired_at=13))
    with pytest.raises(ValueError, match="不能重开"):
        validate_fact_update(closed, fact)

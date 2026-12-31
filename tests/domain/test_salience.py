"""验证显著度的基准、衰减和强化。"""

from dataclasses import replace

import pytest

from mnemotrace.domain.errors import DomainError
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.salience import FactSalience, effective_salience, reinforce
from mnemotrace.domain.temporal import FactKind, Schedule, TemporalValue, TimePrecision

_HALF_LIFE = 14 * 86_400.0


def test_decay_and_reinforcement(fact: Fact) -> None:
    state = FactSalience()
    at = fact.created_at + _HALF_LIFE
    assert effective_salience(fact, state, at) == pytest.approx(0.9)
    assert reinforce(fact, state, at) == FactSalience(1.0, at)
    high = FactSalience(1.2, at)
    assert reinforce(fact, high, at - 1) == high
    assert effective_salience(fact, high, at + 2 * _HALF_LIFE) == pytest.approx(0.9)
    assert effective_salience(fact, high, at + 100 * _HALF_LIFE) == pytest.approx(0.8)
    assert reinforce(fact, None, 0).salience <= 1.2


def test_plan_cutoff_only_caps_uninitialized_anchor(fact: Fact) -> None:
    def sec(value: float) -> TemporalValue:
        return TemporalValue(value, TimePrecision.SECOND)

    at = 3 * _HALF_LIFE
    plan = replace(
        fact,
        kind=FactKind.PLAN,
        valid_at=sec(0),
        created_at=at,
        invalid_at=sec(at - _HALF_LIFE),
        expired_at=at,
        schedule=Schedule(start=sec(at + 1)),
    )
    assert effective_salience(plan, None, at) == pytest.approx(0.9)
    assert effective_salience(plan, FactSalience(), at) == 1.0
    assert effective_salience(plan, FactSalience(1.1, at), at) == 1.1
    active = replace(plan, invalid_at=None, expired_at=None)
    assert effective_salience(active, None, at) == 1
    assert effective_salience(
        replace(active, schedule=Schedule(deadline=sec(at - _HALF_LIFE))), None, at
    ) == pytest.approx(0.9)
    assert effective_salience(
        replace(active, schedule=None), None, at
    ) == pytest.approx(0.825)


@pytest.mark.parametrize(
    ("salience", "last_access"),
    (
        (0.5, 1.0),
        (4.0, 1.0),
        (True, 1.0),
        (float("nan"), 1.0),
        (1.1, None),
        (0.9, None),
        (1.1, float("inf")),
    ),
)
def test_salience_rejects_invalid_state(
    salience: float, last_access: float | None
) -> None:
    with pytest.raises(DomainError):
        FactSalience(salience, last_access)

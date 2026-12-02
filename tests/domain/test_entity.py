"""验证实体的确定性身份和字段约束。"""

from dataclasses import replace

import pytest

from mnemotrace.domain.entity import Entity
from mnemotrace.domain.errors import InvalidEntity
from mnemotrace.domain.ids import EntityId, MessageId, SpaceId


def test_entity_derives_a_fixed_id_from_its_space_and_normalized_name() -> None:
    original_name = "　ＡlIce\t  Smith "
    entity = Entity(SpaceId("space-a"), original_name)

    assert entity.name == original_name
    assert entity.name_key == "alice smith"
    assert entity.id == EntityId("9d1e461f-625d-5465-bb8c-74d3f47743c4")
    assert Entity(SpaceId("space-a"), "Alice Smith").id == entity.id
    assert Entity(SpaceId("space-b"), "Alice Smith").id != entity.id


def test_entity_id_keeps_space_and_name_separate_with_pipe_characters() -> None:
    first = Entity(SpaceId("a|b"), "c")
    second = Entity(SpaceId("a"), "b|c")

    assert first.id != second.id


@pytest.mark.parametrize(
    "changes",
    (
        {"name": "　\t"},
        {"name": "\ud800"},
        {"space_id": MessageId("space")},
    ),
)
def test_entity_rejects_invalid_fields(changes: dict[str, object]) -> None:
    entity = Entity(SpaceId("space"), "Alice")
    with pytest.raises(InvalidEntity):
        replace(entity, **changes)  # type: ignore[arg-type]

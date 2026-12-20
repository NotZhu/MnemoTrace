"""定义按空间识别的普通实体和固定用户。"""

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Self
from uuid import UUID, uuid5

from ._validation import optional_timestamp, require_nonblank, require_type
from .errors import InvalidEntity
from .ids import EntityId, SpaceId
from .values import ENTITY_ID_NAMESPACE, normalize_name

_USER_NAMESPACE = UUID("b227dad1-bb86-58a2-8ea9-fd7a508c0450")
_USER_NAME = "用户"


class EntityType(StrEnum):
    """标识当前用户或普通实体的语义类型。"""

    USER = "User"
    ENTITY = "Entity"
    LOCATION = "Location"
    ORGANIZATION = "Organization"


@dataclass(frozen=True)
class Entity:
    """保存空间内的实体身份和名称。"""

    space_id: SpaceId
    name: str
    entity_type: EntityType = field(default=EntityType.ENTITY, kw_only=True)
    # 创建时间由首次持久化确定，不参与实体内容比较。
    created_at: float | None = field(default=None, kw_only=True, compare=False)
    name_key: str = field(init=False)
    id: EntityId = field(init=False)

    def __post_init__(self) -> None:
        require_type(self.space_id, SpaceId, "space_id", InvalidEntity)
        require_type(self.name, str, "name", InvalidEntity)
        require_type(self.entity_type, EntityType, "entity_type", InvalidEntity)
        optional_timestamp(self.created_at, "created_at", InvalidEntity)
        name_key = normalize_name(self.name)
        require_nonblank(name_key, "name", InvalidEntity)
        if self.entity_type is EntityType.USER and self.name != _USER_NAME:
            raise InvalidEntity("空间用户须使用固定显示名")
        try:
            if self.entity_type is EntityType.USER:
                identity = uuid5(_USER_NAMESPACE, self.space_id.value)
            else:
                space_namespace = uuid5(ENTITY_ID_NAMESPACE, self.space_id.value)
                identity = uuid5(space_namespace, name_key)
        except UnicodeEncodeError as exc:
            raise InvalidEntity("space_id 和 name 必须能编码为 UTF-8") from exc
        object.__setattr__(self, "name_key", name_key)
        object.__setattr__(self, "id", EntityId(str(identity)))

    def refine(self, candidate: Self) -> Self:
        """同一节点首次获得具体分类后保留该分类。"""
        if self.id != candidate.id:
            raise InvalidEntity("只能细化同一实体的类型")
        if (
            self.entity_type is EntityType.ENTITY
            and candidate.entity_type is not EntityType.ENTITY
        ):
            return replace(self, entity_type=candidate.entity_type)
        return self

    @classmethod
    def user(cls, space_id: SpaceId) -> Self:
        """返回该空间绑定的固定用户实体。

        Args:
            space_id: 用户所属的空间标识。

        Returns:
            使用固定身份及显示名的实体。
        """
        return cls(space_id, _USER_NAME, entity_type=EntityType.USER)

"""绑定抽取事实的实体并为写入准备向量。"""

from collections.abc import Sequence
from dataclasses import dataclass

from ..domain.entity import Entity
from ..domain.enums import Source
from ..domain.fact import Fact
from ..domain.ids import SpaceId
from ..domain.values import EntityRef, LiteralValue
from ..ports.inference import Embedder, validate_embedding_batch
from ..ports.runtime import IdGenerator
from .extraction import EntityMention, ExtractedFact, TimeEvidence, UserMention


@dataclass(frozen=True)
class PreparedFact:
    """保存已绑定的候选及可供后续写入复用的输入。"""

    fact: Fact
    entities: tuple[Entity, ...]
    vector: tuple[float, ...]
    valid_at_evidence: TimeEvidence | None
    invalid_at_evidence: TimeEvidence | None


async def prepare_facts(
    extracted: Sequence[ExtractedFact],
    *,
    space_id: SpaceId,
    embedder: Embedder,
    ids: IdGenerator,
    received_at: float,
) -> tuple[PreparedFact, ...]:
    """绑定实体并为整批候选生成可复用的正文向量。

    Args:
        extracted: 已校验的抽取结果，按模型输出顺序排列。
        space_id: 已授权且绑定的空间。
        embedder: 写入索引使用的嵌入端口。
        ids: 为每条候选分配固定标识。
        received_at: 本次请求的接收时刻。

    Returns:
        按抽取顺序排列的已绑定候选。
    """
    if not extracted:
        return ()
    bound: list[tuple[Fact, tuple[Entity, ...]]] = []
    for item in extracted:
        subject = _bind_entity(item.subject, space_id)
        entities: tuple[Entity, ...] = (subject,)
        if isinstance(item.object, LiteralValue):
            object_value: EntityRef | LiteralValue = item.object
        else:
            target = _bind_entity(item.object, space_id)
            entities = (subject, target)
            object_value = EntityRef(target.id)

        valid_at = item.valid_at_evidence.at if item.valid_at_evidence else None
        invalid_at = item.invalid_at_evidence.at if item.invalid_at_evidence else None
        fact = Fact(
            id=ids.new_fact_id(),
            space_id=space_id,
            subject=EntityRef(subject.id),
            predicate=item.predicate,
            object=object_value,
            text=item.text,
            valid_at=valid_at,
            invalid_at=invalid_at,
            created_at=received_at,
            expired_at=received_at if invalid_at is not None else None,
            provenance=item.provenance,
            labels=item.labels,
            sensitive=item.sensitive,
            source=Source.EXTRACTED,
            profile_groups=item.profile_groups,
        )
        bound.append((fact, entities))
    vectors = await embedder.embed(tuple(fact.text for fact, _ in bound))
    validated = validate_embedding_batch(
        vectors, expected_count=len(bound), dimension=embedder.dim
    )
    return tuple(
        PreparedFact(
            fact,
            entities,
            vector,
            item.valid_at_evidence,
            item.invalid_at_evidence,
        )
        for (fact, entities), item, vector in zip(
            bound, extracted, validated, strict=True
        )
    )


def _bind_entity(mention: EntityMention | UserMention, space: SpaceId) -> Entity:
    if isinstance(mention, UserMention):
        return Entity.user(space)
    return Entity(space, mention.name, entity_type=mention.entity_type)

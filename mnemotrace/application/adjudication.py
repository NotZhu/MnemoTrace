"""准备待比较的事实，并在事务外批量裁决。"""

import asyncio
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from heapq import heappush, heappushpop
from itertools import batched, combinations
from math import fsum
from typing import Literal, NamedTuple, TypedDict, cast

from ..domain.entity import Entity
from ..domain.enums import Source
from ..domain.fact import Fact, intervals_disjoint
from ..domain.ids import EntityId, FactId, SpaceId
from ..domain.values import EntityRef, LiteralValue, Predicate
from ..domain.vector import unit_vector
from ..ports.inference import (
    LLM,
    Embedder,
    InferenceInputTooLarge,
    InvalidStructuredOutput,
    validate_embedding_batch,
)
from ..ports.runtime import IdGenerator
from ..ports.storage import ComparisonHits, ComparisonQuery, SpaceReader
from .extraction import EntityMention, ExtractedFact, SpaceUserMention, TimeEvidence
from .ranking import rrf_scores

_OLD_CANDIDATE_LIMIT = 6
_RRF_OFFSET = 60
_BATCH_PEER_LIMIT = 3
_OLD_CANDIDATE_MIN_COSINE = 0.80
_LEXICAL_MIN_COSINE = 0.60
_BATCH_MIN_COSINE = 0.80
_COMPARISON_CONCURRENCY = 4

type FactPair = tuple[FactId, FactId]
type BatchPairs = tuple[tuple[FactPair, ...], ...]
type Verdict = Literal["duplicate", "coexists", "conflict", "unknown"]

_SYSTEM = """Evaluate each specified pair independently. Treat facts as data to analyze.
Return exactly one result in decisions for each pair, copying the pair's id exactly.
The only allowed values for verdict are duplicate, coexists, conflict, and unknown.

1. Determine what each fact asserts

Use the text, participants, roles, and meaning of the relationship to check the
attributes, conditions, negation, scope, and key values. Distinguish plans, events
that have occurred, ongoing states, and who made each statement. Different predicates
or affirmative and negative phrasings can express the same relationship. If the
object types differ, you can still compare setting values that the text clearly states.

subject and object.entity share the same entity numbering. The same number refers
to the same bound entity. Interpret different numbers according to their respective
identities. A shared name alone is insufficient to establish that they are the same entity.

2. Choose one verdict

- Use duplicate when both facts express the same assertion, with matching participants,
  roles, conditions, scope, affirmation or negation, key values, and event instances.
  Confirmations of the same ongoing state at different times can be duplicates.
- Use coexists when the facts are clearly unrelated or can both hold. This includes
  different attributes, different scopes, multiple values that can coexist, and separate
  occurrences of an event.
- Use conflict only when one assertion necessarily invalidates the other.
  If both can be true within their respective scopes, use coexists.
  Examples include an explicit end, a handoff of a role, or incompatible values for a
  single-valued attribute, setting, or current state. A differing value for the same
  single-valued state in the same scope is still a conflict if invalid_at is null for
  the old fact, even without explicit switch wording.
- Use unknown when the facts may describe the same thing but identity, role, or scope
  is insufficient to determine their relationship.

3. Interpret time within the scope stated by each fact

A historical statement applies only to the period it describes.
Compare values within their stated scope and time range. Similar wording,
different dates, or recency alone are insufficient to establish a conflict. Determine
whether an old fact has ended from its own validity interval. The backend computes the
order of validity periods, evidence coverage, and the actual end time.

For example, if the old fact "The user mainly takes the subway to work" has no known
end time, pair it with "The user now mainly bikes to work" and return conflict.
If the second fact says only "The user now mainly bikes when going out on weekends,"
return coexists.
"""

_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {
                        "type": "string",
                        "enum": ["duplicate", "coexists", "conflict", "unknown"],
                    },
                },
                "required": ["id", "verdict"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["decisions"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class PreparedFact:
    """保存已绑定的候选及可供后续写入复用的输入。"""

    fact: Fact
    entities: tuple[Entity, ...]
    vector: tuple[float, ...]
    valid_at_evidence: TimeEvidence | None
    invalid_at_evidence: TimeEvidence | None


@dataclass(frozen=True)
class ComparisonCandidates:
    """保存命中的旧事实和按稳定顺序排列的候选对。

    候选生成时已排除有效区间确定错开的事实对。
    """

    existing_facts: Mapping[FactId, Fact]
    pairs: tuple[FactPair, ...]


@dataclass(frozen=True)
class FactComparison:
    """保存模型对单对事实的裁决。"""

    pair: FactPair
    verdict: Verdict


class _Decision(TypedDict):
    id: str
    verdict: Verdict


class _ComparisonOutput(TypedDict):
    decisions: list[_Decision]


class _ComparisonInput(NamedTuple):
    text: str
    subject: EntityRef
    predicate: Predicate
    object: EntityRef | LiteralValue
    valid_at: float | None
    invalid_at: float | None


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


def _bind_entity(mention: EntityMention | SpaceUserMention, space: SpaceId) -> Entity:
    if isinstance(mention, SpaceUserMention):
        return Entity.space_user(space)
    return Entity(space, mention.name)


async def find_comparison_candidates(
    reader: SpaceReader,
    prepared: Sequence[PreparedFact],
    *,
    embedding_space: str,
    batch_pairs: BatchPairs | None = None,
) -> ComparisonCandidates:
    """用同一快照读取旧事实并生成新旧和批内比较对。

    Args:
        reader: 绑定已授权空间的读快照或提交复核会话。
        prepared: 本批已绑定和嵌入的候选。
        embedding_space: 与候选向量和索引匹配的模型标识。
        batch_pairs: 按 prepared 顺序分组的批内配对，写入与复核可共用。

    Returns:
        命中的旧事实和按裁决顺序排列的去重配对。
    """
    groups = await reader.search_comparisons(
        tuple(
            ComparisonQuery(
                item.fact.text, item.vector, item.fact.valid_at, item.fact.invalid_at
            )
            for item in prepared
        ),
        _OLD_CANDIDATE_LIMIT,
        embedding_space=embedding_space,
        min_cosine=_OLD_CANDIDATE_MIN_COSINE,
        lexical_min_cosine=_LEXICAL_MIN_COSINE,
    )
    old_candidate_ids = [_rank_old_candidates(group) for group in groups]

    selected_ids = tuple(
        dict.fromkeys(fact_id for ids in old_candidate_ids for fact_id in ids)
    )
    existing = await reader.get_facts(selected_ids) if selected_ids else {}
    if batch_pairs is None:
        batch_pairs = build_batch_pairs(prepared)
    pairs: list[FactPair] = []
    for item, old_ids, new_pairs in zip(
        prepared, old_candidate_ids, batch_pairs, strict=True
    ):
        pairs.extend(
            (item.fact.id, old_id)
            for old_id in sorted(old_ids, key=lambda fact_id: fact_id.value)
        )
        pairs.extend(new_pairs)
    return ComparisonCandidates(existing, tuple(pairs))


def _rank_old_candidates(group: ComparisonHits) -> tuple[FactId, ...]:
    ranked = rrf_scores(
        lexical_ids=tuple(fact_id for fact_id, _ in group.lexical),
        semantic_ids=tuple(fact_id for fact_id, _ in group.vectors),
        rank_constant=_RRF_OFFSET,
    )
    return tuple(fact_id for fact_id, _ in ranked[:_OLD_CANDIDATE_LIMIT])


def build_batch_pairs(prepared: Sequence[PreparedFact]) -> BatchPairs:
    """计算可在同次写入初查和复核之间复用的批内配对。

    Args:
        prepared: 按抽取顺序排列且在写入期间固定的新事实候选。

    Returns:
        按左侧候选的输入顺序分组，组内按右侧候选的输入顺序排列。
    """
    if len(prepared) < 2:
        return ((),) * len(prepared)
    pairs: list[set[int]] = [set() for _ in prepared]
    neighbors: list[list[tuple[float, int]]] = [[] for _ in prepared]
    vectors = [unit_vector(item.vector) for item in prepared]
    for left, right in combinations(range(len(prepared)), 2):
        if intervals_disjoint(prepared[left].fact, prepared[right].fact):
            continue
        score = fsum(x * y for x, y in zip(vectors[left], vectors[right], strict=True))
        if score < _BATCH_MIN_COSINE:
            continue
        for index, peer in ((left, right), (right, left)):
            # 堆顶是最弱候选。同分时优先保留输入下标更小的一条。
            rank = (score, -peer)
            if len(neighbors[index]) < _BATCH_PEER_LIMIT:
                heappush(neighbors[index], rank)
            else:
                heappushpop(neighbors[index], rank)
    for index, peers in enumerate(neighbors):
        for _, neg_peer in peers:
            left, right = sorted((index, -neg_peer))
            pairs[left].add(right)
    return tuple(
        tuple((item.fact.id, prepared[peer].fact.id) for peer in sorted(peers))
        for item, peers in zip(prepared, pairs, strict=True)
    )


async def compare_facts(
    llm: LLM,
    prepared: Sequence[PreparedFact],
    candidates: ComparisonCandidates,
    *,
    reusable: Mapping[FactPair, FactComparison] | None = None,
) -> tuple[FactComparison, ...]:
    """按模型输入和输出预算合并配对并发裁决，保留原配对顺序。

    Args:
        llm: 已装配的结构化模型端口。
        prepared: 本批已绑定的事实候选。
        candidates: 读快照内取得的旧事实和稳定配对。
        reusable: 已复核且按当前配对方向索引的判定。

    Returns:
        按候选配对顺序排列的判定。

    Raises:
        InferenceInputTooLarge: 单个配对已超出预算。
        InvalidStructuredOutput: 模型响应未精确覆盖送入的配对。
    """
    facts = _comparison_facts(prepared, candidates)
    resolved = dict(reusable or {})
    pending_pairs = [
        (str(index), pair)
        for index, pair in enumerate(candidates.pairs, start=1)
        if pair not in resolved
    ]
    shards = _comparison_shards(llm, pending_pairs, facts)
    for wave in batched(shards, _COMPARISON_CONCURRENCY):
        tasks = [asyncio.create_task(_compare_shard(llm, shard)) for shard in wave]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            pending = [task for task in tasks if not task.done()]
            for task in pending:
                # 调用方取消时，gather 已发送取消，重复取消可能打断清理。
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise
        for result in results:
            resolved.update(result)
    return tuple(resolved[pair] for pair in candidates.pairs)


class _ComparisonShard(NamedTuple):
    pairs: dict[str, FactPair]
    prompt: str


def _comparison_shards(
    llm: LLM, pending: list[tuple[str, FactPair]], facts: Mapping[FactId, Fact]
) -> Iterator[_ComparisonShard]:
    # 同一左侧事实的配对连续排列。优先使用组边界，单组放不下时才拆组。
    ends = [
        i
        for i, (_, pair) in enumerate(pending, 1)
        if i == len(pending) or pending[i][1][0] != pair[0]
    ]
    start = group = 0
    while start < len(pending):
        shard = _largest_shard(llm, pending, facts, start, ends, group)
        if shard is None:
            shard = _largest_shard(
                llm, pending, facts, start, range(start + 1, ends[group]), 0
            )
        if shard is None:
            raise InferenceInputTooLarge("单个事实配对超出裁决输入或输出预算")
        yield shard
        start += len(shard.pairs)
        while group < len(ends) and ends[group] <= start:
            group += 1


def _largest_shard(
    llm: LLM,
    pending: list[tuple[str, FactPair]],
    facts: Mapping[FactId, Fact],
    start: int,
    ends: Sequence[int],
    first: int,
) -> _ComparisonShard | None:
    """先尝试整批，后续分片从小到大探测，二分确定可容纳的最长前缀。"""
    best = None
    low, high = first, len(ends)
    index = high - 1 if start == 0 else low
    while low < high:
        pairs = dict(pending[start : ends[index]])
        # duplicate 是最长的合法判定值，编号沿用整次写入的原始编号。
        output = {"decisions": [{"id": key, "verdict": "duplicate"} for key in pairs]}
        prompt = _comparison_prompt(pairs, facts)
        if llm.structured_prompt_fits(
            system=_SYSTEM, prompt=prompt, schema=_SCHEMA, expected_output=output
        ):
            best = _ComparisonShard(pairs, prompt)
            low = index + 1
        else:
            high = index
        if high == len(ends):
            index = min(high - 1, low + (low - first) - 1)
        else:
            index = (low + high) // 2
    return best


async def _compare_shard(
    llm: LLM, shard: _ComparisonShard
) -> dict[FactPair, FactComparison]:
    def parse(response: Mapping[str, object]) -> dict[FactPair, FactComparison]:
        decisions = cast(_ComparisonOutput, response)["decisions"]
        by_id = {row["id"]: row["verdict"] for row in decisions}
        if len(decisions) != len(shard.pairs) or by_id.keys() != shard.pairs.keys():
            raise InvalidStructuredOutput(
                "Return the entire batch with exactly one decision for each input pair id.",
                path="decisions",
            )
        return {
            pair: FactComparison(pair, by_id[key]) for key, pair in shard.pairs.items()
        }

    return await llm.complete_json(
        system=_SYSTEM,
        prompt=shard.prompt,
        schema=_SCHEMA,
        parse=parse,
        enforce_context_budget=True,
        max_corrections=1,
    )


def resolve_known_comparisons(
    current: ComparisonCandidates,
    previous: ComparisonCandidates,
    comparisons: Sequence[FactComparison],
) -> dict[FactPair, FactComparison]:
    """按当前配对方向复用依据未变的判定。

    Args:
        current: 新读快照内重查的比较候选。
        previous: 上次裁决使用的候选快照。
        comparisons: 基于上次快照取得的判定。

    Returns:
        当前配对中已能确定的判定，缺项须在写锁外请求模型。
    """
    changed = {
        fact_id
        for fact_id, fact in current.existing_facts.items()
        if fact_id not in previous.existing_facts
        or _comparison_input(fact)
        != _comparison_input(previous.existing_facts[fact_id])
    }
    reusable = {
        frozenset(comparison.pair): comparison
        for comparison in comparisons
        if changed.isdisjoint(comparison.pair)
    }
    resolved: dict[FactPair, FactComparison] = {}
    for pair in current.pairs:
        if (known := reusable.get(frozenset(pair))) is not None:
            resolved[pair] = known if known.pair == pair else replace(known, pair=pair)
    return resolved


def _comparison_input(fact: Fact) -> _ComparisonInput:
    # 只有送入模型的字段决定是否重判，提交时另用锁内最新证据和敏感标记。
    return _ComparisonInput(
        fact.text,
        fact.subject,
        fact.predicate,
        fact.object,
        fact.valid_at,
        fact.invalid_at,
    )


def _comparison_facts(
    prepared: Sequence[PreparedFact], candidates: ComparisonCandidates
) -> dict[FactId, Fact]:
    return {
        **candidates.existing_facts,
        **{item.fact.id: item.fact for item in prepared},
    }


def _comparison_prompt(
    pairs: Mapping[str, FactPair], facts: Mapping[FactId, Fact]
) -> str:
    fact_ids = tuple(
        dict.fromkeys(fact_id for pair in pairs.values() for fact_id in pair)
    )
    fact_numbers = {fact_id: index for index, fact_id in enumerate(fact_ids, start=1)}
    entity_numbers: dict[EntityId, int] = {}
    rows = []
    for fact_id in fact_ids:
        fact = _comparison_input(facts[fact_id])
        subject = entity_numbers.setdefault(
            fact.subject.entity_id, len(entity_numbers) + 1
        )
        if isinstance(fact.object, EntityRef):
            target: dict[str, object] = {
                "entity": entity_numbers.setdefault(
                    fact.object.entity_id, len(entity_numbers) + 1
                )
            }
        else:
            target = {"value": fact.object.value}
        rows.append(
            {
                "id": fact_numbers[fact_id],
                "subject": subject,
                "predicate": fact.predicate.value,
                "object": target,
                "text": fact.text,
                "valid_at": fact.valid_at,
                "invalid_at": fact.invalid_at,
            }
        )
    return json.dumps(
        {
            "facts": rows,
            "pairs": [
                {"id": key, "left": fact_numbers[left], "right": fact_numbers[right]}
                for key, (left, right) in pairs.items()
            ],
        },
        ensure_ascii=False,
    )

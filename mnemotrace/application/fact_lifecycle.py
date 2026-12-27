"""计算事实归并、有效区间与截止归因。"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import tzinfo

from ..domain.entity import Entity, EntityType
from ..domain.fact import Fact, intervals_disjoint
from ..domain.ids import EntityId, FactId
from ..domain.temporal import FactKind, TemporalValue
from ..domain.values import EntityRef
from ..ports.storage import CutoffTrigger
from .fact_decision import FactComparison, Verdict
from .fact_matching import FactPair
from .fact_preparation import PreparedFact


@dataclass(frozen=True)
class FactWrites:
    """保存供写入用例提交的事实和实际需要的依赖。"""

    facts: tuple[Fact, ...]
    cutoff_triggers: Mapping[FactId, tuple[CutoffTrigger, ...]]
    entities: tuple[Entity, ...]
    vectors: Mapping[FactId, tuple[float, ...]]


@dataclass(frozen=True)
class _Cutoff:
    earlier_id: FactId
    later_id: FactId
    compared_trigger_fact_ids: tuple[FactId, ...]
    earlier_valid_at: float
    valid_end: TemporalValue


def calculate_fact_writes(
    prepared: Sequence[PreparedFact],
    comparisons: Sequence[FactComparison],
    *,
    existing_facts: Mapping[FactId, Fact],
    changed_at: float,
    timezone: tzinfo,
) -> FactWrites:
    """根据固定裁决和当前事实快照计算待保存的变更。

    Args:
        prepared: 按输入顺序排列的候选事实。
        comparisons: 按原配对顺序排列的比较结果。
        existing_facts: 构造比较时使用的旧事实快照。
        timezone: 受权空间的固定日历时区。
        changed_at: 本次审计变更时刻。首次获知截止的时刻另受各事实录入时间约束。

    Returns:
        每个受影响事实的一份最终快照及其写入依赖。
    """
    # 根据裁决为重复事实选代表，无法确定的候选暂缓成为新事实。
    incoming = {item.fact.id: item for item in prepared}
    facts = {
        **existing_facts,
        **{fact_id: item.fact for fact_id, item in incoming.items()},
    }
    duplicates, suspended = _collect_decisions(comparisons, facts, incoming)
    targets, new_ids = _select_representatives(
        prepared, existing_facts, duplicates, suspended
    )

    # 用冲突裁决确定事实的截止和触发依据，标记仍有争议的新代表。
    closed, cutoff_triggers, uncertain_representatives = _resolve_cutoffs(
        comparisons,
        facts,
        incoming,
        targets,
        existing_facts,
        suspended,
        timezone,
        changed_at,
    )
    new_ids.difference_update(uncertain_representatives)

    # 为可写入的新事实组装最终快照及所需的证据、实体和向量。
    updated: dict[FactId, Fact] = {}
    accepted = set(new_ids)
    vectors: dict[FactId, tuple[float, ...]] = {}
    for item in prepared:
        fact = item.fact
        if fact.id in new_ids:
            snapshot = closed.pop(fact.id, fact)
            updated[fact.id] = (
                replace(snapshot, expired_at=snapshot.created_at)
                if snapshot.invalid_at is not None
                else snapshot
            )
            vectors[fact.id] = item.vector

    # 截止裁决可能缩短代表事实的有效期，重复证据须按最终区间验收。
    updated.update(closed)
    for source, target in targets.items():
        if source == target or target in uncertain_representatives:
            continue
        final_fact = updated.get(target, facts[target])
        if not _covers_interval(incoming[source].fact, final_fact):
            continue
        accepted.add(source)
        evidence = incoming[source].fact
        merged = replace(
            final_fact,
            provenance=(*final_fact.provenance, *evidence.provenance),
            sensitive=final_fact.sensitive or evidence.sensitive,
            profile_groups=tuple(
                sorted(set(final_fact.profile_groups) | set(evidence.profile_groups))
            ),
        )
        if merged != final_fact:
            updated[target] = merged

    # 重复事实可能有不同端点，只细化最终事实仍引用的节点。
    entities: dict[EntityId, Entity] = {}
    for item in prepared:
        if item.fact.id not in accepted:
            continue
        target_id = targets[item.fact.id]
        final_fact = updated.get(target_id, facts[target_id])
        for entity in item.entities:
            if item.fact.id not in new_ids and entity.entity_type in (
                EntityType.USER,
                EntityType.ENTITY,
            ):
                continue
            ref = EntityRef(entity.id)
            if ref == final_fact.subject or ref == final_fact.object:
                entities[entity.id] = entities.get(entity.id, entity).refine(entity)

    return FactWrites(
        tuple(updated.values()),
        cutoff_triggers,
        tuple(entities.values()),
        vectors,
    )


def _collect_decisions(
    comparisons: Sequence[FactComparison],
    facts: Mapping[FactId, Fact],
    incoming: Mapping[FactId, PreparedFact],
) -> tuple[dict[FactId, set[FactId]], set[FactId]]:
    duplicates: dict[FactId, set[FactId]] = defaultdict(set)
    suspended: set[FactId] = set()
    for comparison in comparisons:
        left, right = comparison.pair
        if intervals_disjoint(facts[left], facts[right]):
            continue
        if comparison.verdict == "duplicate" and facts[left].kind is facts[right].kind:
            duplicates[left].add(right)
            duplicates[right].add(left)
        elif comparison.verdict == "unknown":
            suspended.update(incoming.keys() & {left, right})
    return duplicates, suspended


def _select_representatives(
    prepared: Sequence[PreparedFact],
    existing: Mapping[FactId, Fact],
    duplicates: Mapping[FactId, set[FactId]],
    suspended: set[FactId],
) -> tuple[dict[FactId, FactId], set[FactId]]:
    targets: dict[FactId, FactId] = {}
    retained: dict[FactId, int] = {}
    for index, item in enumerate(prepared):
        source = item.fact.id
        direct = duplicates.get(source, set())
        old_targets = existing.keys() & direct
        if old_targets:
            targets[source] = min(
                old_targets,
                key=lambda fact_id: (existing[fact_id].created_at, fact_id.value),
            )
        elif source not in suspended:
            new_targets = retained.keys() & direct
            representative = min(new_targets, key=retained.__getitem__, default=source)
            targets[source] = representative
            if representative == source:
                retained[source] = index
    return targets, set(retained)


def _covers_interval(fact: Fact, target: Fact) -> bool:
    if target.valid_at is not None and (
        fact.valid_at is None or fact.valid_at.value > target.valid_at.value
    ):
        return False
    if target.invalid_at is None:
        return fact.invalid_at is None
    return (
        fact.invalid_at is not None and fact.invalid_at.value >= target.invalid_at.value
    )


def _order_by_start_time(
    left: Fact, right: Fact, timezone: tzinfo
) -> tuple[Fact, Fact] | None:
    """只有起点窗口不重叠时才截止，终止事件不能被反向截止。"""
    if left.valid_at is None or right.valid_at is None:
        return None
    if left.valid_at.value > right.valid_at.value:
        left, right = right, left
    if left.kind is FactKind.EVENT:
        return None
    if left.kind != right.kind and right.kind is not FactKind.EVENT:
        return None
    assert left.valid_at is not None and right.valid_at is not None
    if not left.valid_at.definitely_precedes(right.valid_at, timezone):
        return None
    return left, right


def _resolve_cutoffs(
    comparisons: Sequence[FactComparison],
    facts: Mapping[FactId, Fact],
    incoming: Mapping[FactId, PreparedFact],
    targets: Mapping[FactId, FactId],
    existing: Mapping[FactId, Fact],
    suspended: set[FactId],
    timezone: tzinfo,
    changed_at: float,
) -> tuple[dict[FactId, Fact], dict[FactId, tuple[CutoffTrigger, ...]], set[FactId]]:
    new_ids = {source for source, target in targets.items() if source == target}
    direct_conflict_targets: dict[FactId, FactId] = {}
    pending_support_targets: dict[FactId, FactId] = {}
    for source, target in targets.items():
        if source == target or _covers_interval(incoming[source].fact, facts[target]):
            direct_conflict_targets[source] = target
        elif source not in suspended and incoming[source].fact.invalid_at is not None:
            pending_support_targets[source] = target

    # 有限期证据须等独立裁决截短代表的有效期，避免用自身的冲突裁决证明覆盖。
    # 争议淘汰可能撤回独立依据，因此须清空已确认的证据。证据资格稳定后结束。
    confirmed_support_targets: dict[FactId, FactId] = {}
    uncertain_representatives: set[FactId] = set()
    while True:
        cutoffs, disputed_representatives = _project_conflicts(
            comparisons,
            facts,
            existing,
            new_ids - uncertain_representatives,
            {
                source: target
                for source, target in (
                    direct_conflict_targets | confirmed_support_targets
                ).items()
                if target not in uncertain_representatives
            },
            suspended,
            timezone,
        )
        if disputed_representatives:
            uncertain_representatives.update(disputed_representatives)
            confirmed_support_targets.clear()
            continue
        closed: dict[FactId, Fact] = {}
        triggers = _apply_cutoffs(cutoffs, facts, incoming, closed, changed_at)
        rechecked_support_targets = {
            source: target
            for source, target in pending_support_targets.items()
            if target not in uncertain_representatives
            and target in closed
            and _covers_interval(incoming[source].fact, closed[target])
        }
        if rechecked_support_targets == confirmed_support_targets:
            return closed, triggers, uncertain_representatives
        confirmed_support_targets = rechecked_support_targets


def _project_conflicts(
    comparisons: Sequence[FactComparison],
    facts: Mapping[FactId, Fact],
    existing: Mapping[FactId, Fact],
    new_ids: set[FactId],
    projectable_targets: Mapping[FactId, FactId],
    suspended: set[FactId],
    timezone: tzinfo,
) -> tuple[list[_Cutoff], set[FactId]]:
    targets = {fact_id: fact_id for fact_id in existing}
    targets.update(projectable_targets)
    projected: dict[FactPair, list[tuple[Verdict, FactPair]]] = defaultdict(list)
    uncertain: set[FactId] = set()
    for comparison in comparisons:
        source_left, source_right = comparison.pair
        if (
            suspended.intersection(comparison.pair)
            or source_left not in targets
            or source_right not in targets
        ):
            continue
        left, right = targets[source_left], targets[source_right]
        if left == right:
            if comparison.verdict == "conflict" and left in new_ids:
                uncertain.add(left)
            continue
        if intervals_disjoint(facts[left], facts[right]):
            continue
        if left not in new_ids and right not in new_ids:
            continue
        if left.value > right.value:
            left, right = right, left
            source_left, source_right = source_right, source_left
        projected[(left, right)].append(
            (comparison.verdict, (source_left, source_right))
        )

    cutoffs: list[_Cutoff] = []
    existing_successors: dict[FactId, list[_Cutoff]] = defaultdict(list)
    for pair, decisions in projected.items():
        verdicts = {verdict for verdict, _ in decisions}
        left, right = pair
        if len(verdicts) > 1 or "unknown" in verdicts:
            uncertain.update(new_ids.intersection(pair))
        elif "conflict" in verdicts:
            ordered = _order_by_start_time(facts[left], facts[right], timezone)
            if ordered is None:
                # 关系确定但无法证明先后时保留双方，不把时间不确定当成裁决不确定。
                continue
            earlier, later = ordered
            assert earlier.valid_at is not None and later.valid_at is not None
            trigger_sources = tuple(
                source_left if later.id == left else source_right
                for _, (source_left, source_right) in decisions
            )
            cutoff = _Cutoff(
                earlier.id,
                later.id,
                trigger_sources,
                earlier.valid_at.value,
                later.valid_at,
            )
            cutoffs.append(cutoff)
            if later.id in existing:
                existing_successors[earlier.id].append(cutoff)

    # 已知的后继都来自同一快照，补录应一次确定最近的有效截止。
    earliest_successors = {
        min(
            successors,
            key=lambda cutoff: (
                cutoff.valid_end.value,
                existing[cutoff.later_id].created_at,
                cutoff.later_id.value,
            ),
        )
        for successors in existing_successors.values()
    }
    return [
        cutoff
        for cutoff in cutoffs
        if cutoff.later_id not in existing or cutoff in earliest_successors
    ], uncertain


def _apply_cutoffs(
    cutoffs: Sequence[_Cutoff],
    facts: Mapping[FactId, Fact],
    incoming: Mapping[FactId, PreparedFact],
    updated: dict[FactId, Fact],
    changed_at: float,
) -> dict[FactId, tuple[CutoffTrigger, ...]]:
    triggers: dict[FactId, list[CutoffTrigger]] = defaultdict(list)
    # 先确定触发事实的最终区间。同一事实的多个截止仍按原裁决顺序应用。
    for cutoff in sorted(cutoffs, key=lambda item: item.earlier_valid_at, reverse=True):
        earlier_id, later_id = cutoff.earlier_id, cutoff.later_id
        earlier = updated.get(earlier_id, facts[earlier_id])
        later = updated.get(later_id, facts[later_id])
        if intervals_disjoint(earlier, later):
            continue
        if later_id in incoming:
            source = next(
                (
                    incoming[source_id]
                    for source_id in cutoff.compared_trigger_fact_ids
                    if source_id == later_id
                    or _covers_interval(incoming[source_id].fact, later)
                ),
                None,
            )
            if source is None:
                continue
            source_ids = source.fact.provenance
        else:
            source_ids = facts[later_id].provenance
        updated[earlier_id] = replace(
            earlier,
            invalid_at=cutoff.valid_end,
            expired_at=(
                earlier.expired_at
                if earlier.expired_at is not None
                else max(changed_at, earlier.created_at)
            ),
        )
        triggers[earlier_id].append(
            CutoffTrigger(later_id, cutoff.valid_end, source_ids)
        )
    return {fact_id: tuple(items) for fact_id, items in triggers.items()}

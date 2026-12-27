"""保存事实快照、现行引用和变更记录。"""

from collections.abc import Sequence
from dataclasses import dataclass

from psycopg import AsyncConnection, errors
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from ...domain.fact import Fact
from ...domain.ids import MessageId
from ...ports.storage import CutoffTrigger, FactChange
from .rows import fact_to_row

_INSERT_FACT = """
    INSERT INTO mnemotrace.facts
        (space_id, fact_id, subject_id, predicate, object_entity_id, object_value,
         kind, schedule, valid_at_precision, invalid_at_precision,
         text, valid_at, invalid_at, created_at, expired_at, labels, sensitive,
         source, profile_groups)
    VALUES (%(space_id)s, %(fact_id)s, %(subject_id)s, %(predicate)s,
            %(object_entity_id)s, %(object_value)s, %(kind)s, %(schedule)s, %(valid_at_precision)s, %(invalid_at_precision)s, %(text)s,
            %(valid_at)s, %(invalid_at)s, %(created_at)s, %(expired_at)s,
            %(labels)s, %(sensitive)s, %(source)s, %(profile_groups)s)
    """

_UPDATE_FACT = """
    UPDATE mnemotrace.facts
    SET invalid_at_precision = %(invalid_at_precision)s, invalid_at = %(invalid_at)s, expired_at = %(expired_at)s,
        labels = %(labels)s, sensitive = %(sensitive)s, profile_groups = %(profile_groups)s
    WHERE space_id = %(space_id)s AND fact_id = %(fact_id)s
    """


@dataclass(frozen=True)
class FactWrite:
    """保存已验证的事实快照、待追加来源和截止依据。"""

    before: Fact | None
    after: Fact
    new_source_ids: tuple[MessageId, ...]
    triggers: tuple[CutoffTrigger, ...]


def _insert_values(fact: Fact) -> dict[str, object]:
    values: dict[str, object] = dict(fact_to_row(fact))
    if values["schedule"] is not None:
        values["schedule"] = Jsonb(values["schedule"])
    return values


def _fact_row_changes(before: Fact, after: Fact) -> bool:
    return (
        before.invalid_at != after.invalid_at
        or before.expired_at != after.expired_at
        or before.labels != after.labels
        or before.sensitive != after.sensitive
        or before.profile_groups != after.profile_groups
    )


async def write_fact_batch(
    conn: AsyncConnection[TupleRow],
    changes: Sequence[FactWrite],
    changed_at: float,
) -> tuple[FactChange, ...]:
    """写入已校验的事实变化、来源、审计和当前截止归因。

    Args:
        conn: 已取得空间写入权且由调用方管理批次保存点的事务连接。
        changes: 变更前后快照及来源和触发信息。
        changed_at: 保存到变化记录的 UTC epoch 秒。

    Returns:
        按变更游标升序排列的已写入记录。

    Raises:
        ValueError: 事实引用违反外键约束，调用方回滚整个批次。
    """
    if not changes:
        return ()
    created = [change.after for change in changes if change.before is None]
    updated = [
        change.after
        for change in changes
        if change.before is not None and _fact_row_changes(change.before, change.after)
    ]
    existing_with_new_sources = [
        change.after.id.value
        for change in changes
        if change.before is not None and change.new_source_ids
    ]
    try:
        async with conn.cursor() as cursor:
            if created:
                await cursor.executemany(
                    _INSERT_FACT, [_insert_values(fact) for fact in created]
                )
            if updated:
                await cursor.executemany(
                    _UPDATE_FACT, [fact_to_row(fact) for fact in updated]
                )
            next_positions: dict[str, int] = {}
            if existing_with_new_sources:
                await cursor.execute(
                    """
                    SELECT fact_id, max(position) + 1 FROM mnemotrace.fact_provenance
                    WHERE space_id = %s AND fact_id = ANY(%s::text[])
                    GROUP BY fact_id
                    """,
                    (changes[0].after.space_id.value, existing_with_new_sources),
                )
                next_positions = dict(await cursor.fetchall())
            source_rows = [
                (
                    change.after.space_id.value,
                    change.after.id.value,
                    position,
                    source.value,
                )
                for change in changes
                for position, source in enumerate(
                    change.new_source_ids,
                    start=next_positions.get(change.after.id.value, 0),
                )
            ]
            if source_rows:
                await cursor.executemany(
                    """
                    INSERT INTO mnemotrace.fact_provenance
                        (space_id, fact_id, position, message_id)
                    VALUES (%s, %s, %s, %s)
                    """,
                    source_rows,
                )
            await cursor.executemany(
                """
                INSERT INTO mnemotrace.fact_changes
                    (space_id, fact_id, changed_at, before, after, source_message_ids)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING cursor
                """,
                [_change_row(change, changed_at) for change in changes],
                returning=True,
            )
            records: list[FactChange] = []
            for change in changes:
                row = await cursor.fetchone()
                assert row is not None
                records.append(
                    FactChange(
                        row[0], changed_at, change.before, change.after, change.triggers
                    )
                )
                cursor.nextset()
            triggers = [
                (
                    record.after.space_id.value,
                    record.after.id.value,
                    record.cursor,
                    position,
                    trigger.fact_id.value,
                    trigger.valid_end.value,
                    trigger.valid_end.precision.value,
                    [source.value for source in trigger.source_message_ids],
                )
                for record in records
                for position, trigger in enumerate(record.cutoff_triggers)
            ]
            if triggers:
                await cursor.executemany(
                    """
                    INSERT INTO mnemotrace.fact_change_triggers
                        (space_id, fact_id, cursor, position, trigger_fact_id, valid_end, valid_end_precision,
                         source_message_ids)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    triggers,
                )
                await cursor.executemany(
                    """
                    INSERT INTO mnemotrace.fact_current_cutoffs
                        (space_id, fact_id, cursor, position)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (space_id, fact_id) DO UPDATE
                    SET cursor = EXCLUDED.cursor, position = EXCLUDED.position
                    """,
                    [
                        (
                            record.after.space_id.value,
                            record.after.id.value,
                            record.cursor,
                            len(record.cutoff_triggers) - 1,
                        )
                        for record in records
                        if record.cutoff_triggers
                    ],
                )
            unattributed_cutoffs = [
                record.after.id.value
                for record in records
                if record.before is not None
                and record.cutoff_changed
                and not record.cutoff_triggers
            ]
            if unattributed_cutoffs:
                await cursor.execute(
                    """
                    DELETE FROM mnemotrace.fact_current_cutoffs
                    WHERE space_id = %s AND fact_id = ANY(%s::text[])
                    """,
                    (records[0].after.space_id.value, unattributed_cutoffs),
                )
    except errors.ForeignKeyViolation:
        raise ValueError(
            "事实引用的实体、来源及截止触发事实须在绑定空间内存在"
        ) from None
    return tuple(records)


def _change_row(
    change: FactWrite, changed_at: float
) -> tuple[str, str, float, Jsonb | None, Jsonb, list[str]]:
    previous = fact_to_row(change.before) if change.before is not None else None
    current = fact_to_row(change.after)
    sources = dict.fromkeys(current["provenance"])
    for trigger in change.triggers:
        sources.update(dict.fromkeys(item.value for item in trigger.source_message_ids))
    return (
        change.after.space_id.value,
        change.after.id.value,
        changed_at,
        Jsonb(previous) if previous is not None else None,
        Jsonb(current),
        list(sources),
    )

"""实现空间行锁保护下的写入和清理。"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace

from psycopg import DataError, sql
from psycopg.rows import args_row
from psycopg.types.json import Jsonb

from ...application.profile_evidence import (
    ProfileFactChange,
    ProfileFactState,
    changed_profile_evidence,
    profile_evidence_impact,
)
from ...domain._validation import timestamp
from ...domain.entity import Entity
from ...domain.enums import ProfileGroup, Source
from ...domain.errors import DomainError
from ...domain.fact import Fact, validate_fact_update
from ...domain.ids import EntityId, FactId, MessageId, SessionId, SpaceId
from ...domain.message import Message
from ...domain.profile import Profile
from ...domain.salience import FactSalience
from ...ports.storage import (
    CutoffTrigger,
    FactChange,
    SessionIdConflict,
    SessionRegistration,
    SessionUnavailable,
    validate_cutoff_triggers,
)
from . import search
from .facts import FactWrite, write_fact_batch
from .profile_schedule import (
    clear_profile_schedule,
    mark_profile_groups,
    register_profile_transitions,
    schedule_auto_refresh,
    unprocessed_profile_expiry_groups,
)
from .reader import PostgresReader
from .rows import entity_from_row, profile_to_json
from .session_summary_schedule import schedule_summaries


class PostgresSession(PostgresReader):
    """提供同一空间事务中的读取和写入。"""

    def _check_scope(self, space_id: SpaceId) -> None:
        if space_id != self.space_id:
            raise ValueError("记录不属于会话绑定的空间")

    async def register_session(self, session_id: SessionId) -> SessionRegistration:
        """严格创建会话，已有或已擦除的标识均不可登记。"""
        return await self._register_session(session_id, reuse_existing=False)

    async def ensure_session(self, session_id: SessionId) -> None:
        """首次使用时登记，复用已有会话时保留原创建时间。"""
        await self._register_session(session_id, reuse_existing=True)

    async def _register_session(
        self, session_id: SessionId, *, reuse_existing: bool
    ) -> SessionRegistration:
        # 空间写锁串行化登记与擦除。命中已有会话时跳过摘要查询和插入。
        cursor = await self._conn.execute(
            """
            WITH existing AS (
                SELECT created_at FROM mnemotrace.sessions
                WHERE %(reuse)s AND space_id = %(space)s AND session_id = %(session)s
            ), created AS (
                INSERT INTO mnemotrace.sessions (space_id, session_id)
                SELECT %(space)s, %(session)s
                WHERE NOT EXISTS (SELECT FROM existing)
                  AND NOT EXISTS (
                      SELECT FROM mnemotrace.erased_sessions
                      WHERE space_id = %(space)s
                        AND session_hash = sha256(convert_to(%(session)s, 'UTF8'))
                  )
                ON CONFLICT (space_id, session_id) DO NOTHING
                RETURNING created_at
            )
            SELECT created_at FROM existing
            UNION ALL
            SELECT created_at FROM created
            """,
            {
                "space": self.space_id.value,
                "session": session_id.value,
                "reuse": reuse_existing,
            },
        )
        row = await cursor.fetchone()
        if row is None:
            raise SessionIdConflict("会话标识已使用或已擦除")
        return SessionRegistration(session_id, row[0])

    async def append_messages(self, messages: Sequence[Message]) -> None:
        """按输入顺序追加新原文，保留重放消息的首次收录位置。

        Args:
            messages: 待追加或重放的消息。

        Raises:
            SessionUnavailable: 任一原文的对话在绑定空间内不可用。
            ValueError: 消息超出绑定空间，或重放消息与首次收录的字段冲突。
        """
        conn = self._conn
        if not messages:
            return
        for message in messages:
            self._check_scope(message.space_id)
        session_ids = {message.session_id.value for message in messages}
        async with conn.cursor(row_factory=args_row(str)) as cursor:
            await cursor.execute(
                """
                SELECT session_id FROM mnemotrace.sessions
                WHERE space_id = %s AND session_id = ANY(%s::text[])
                """,
                (self.space_id.value, list(session_ids)),
            )
            if set(await cursor.fetchall()) != session_ids:
                raise SessionUnavailable("对话不可用")
        existing = await self.get_messages(tuple(message.id for message in messages))
        pending: dict[MessageId, Message] = {}
        for message in messages:
            first = existing.get(message.id)
            if first is None:
                first = pending.setdefault(message.id, message)
            if first != replace(message, created_at=first.created_at):
                raise ValueError("同 ID 的原文与首次收录的字段冲突")
        if pending:
            async with conn.transaction(), conn.cursor() as cursor:
                await cursor.executemany(
                    """
                    INSERT INTO mnemotrace.messages
                        (space_id, message_id, session_id, role, content, sent_at, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    [
                        (
                            self.space_id.value,
                            message.id.value,
                            message.session_id.value,
                            message.role.value,
                            message.content,
                            message.sent_at,
                            message.created_at,
                        )
                        for message in pending.values()
                    ],
                )
                if self._session_summary_enabled:
                    await schedule_summaries(
                        conn,
                        self.space_id,
                        {message.session_id for message in pending.values()},
                    )

    async def upsert_entity(self, entity: Entity) -> Entity:
        """写入一个实体并返回持久化快照。"""
        return (await self.upsert_entities((entity,)))[0]

    async def upsert_entities(self, entities: Sequence[Entity]) -> tuple[Entity, ...]:
        """批量保存按 ID 去重的节点，只允许通用类型细化。"""
        if not entities:
            return ()
        for entity in entities:
            self._check_scope(entity.space_id)
        async with self._conn.cursor(row_factory=args_row(entity_from_row)) as cursor:
            await cursor.execute(
                """
                INSERT INTO mnemotrace.entities AS stored
                    (space_id, entity_id, name_key, name, entity_type)
                SELECT %s, incoming.* FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[])
                    AS incoming(entity_id, name_key, name, entity_type)
                ON CONFLICT (space_id, entity_id) DO UPDATE
                SET name = EXCLUDED.name,
                    entity_type = CASE WHEN stored.entity_type = 'Entity'
                        THEN EXCLUDED.entity_type ELSE stored.entity_type END
                RETURNING space_id, name, entity_type, created_at
                """,
                (
                    self.space_id.value,
                    [entity.id.value for entity in entities],
                    [entity.name_key for entity in entities],
                    [entity.name for entity in entities],
                    [entity.entity_type.value for entity in entities],
                ),
            )
            return tuple(await cursor.fetchall())

    async def _require_facts(self, ids: Collection[FactId]) -> None:
        if not ids:
            return
        async with self._conn.cursor(row_factory=args_row(FactId)) as cursor:
            await cursor.execute(
                """
                SELECT fact_id FROM mnemotrace.facts
                WHERE space_id = %s AND fact_id = ANY(%s::text[])
                """,
                (self.space_id.value, [fact_id.value for fact_id in ids]),
            )
            if set(await cursor.fetchall()) != set(ids):
                raise ValueError("引用的事实须在绑定空间内已存在")

    async def save_facts(
        self,
        facts: Sequence[Fact],
        *,
        changed_at: float,
        cutoff_triggers: Mapping[FactId, tuple[CutoffTrigger, ...]] | None = None,
    ) -> tuple[FactChange, ...]:
        """保存一批事实及其变更记录，为新事实生成词法索引。

        Args:
            facts: 待保存的事实快照，每个标识只能出现一次。
            changed_at: 写入变更记录的 UTC epoch 秒。
            cutoff_triggers: 按裁决顺序记录设置或调整截止的触发事实及来源。

        Returns:
            本次实际写入的变更，按游标升序排列。

        Raises:
            ValueError: 审计时间无效、标识重复、事实越界、引用缺失或更新违反约束。
        """
        changed_at = timestamp(changed_at, "changed_at", DomainError)
        conn = self._conn
        triggers_by_id = cutoff_triggers or {}
        pending = {fact.id: fact for fact in facts}
        if len(pending) != len(facts):
            raise ValueError("同批每个事实 ID 只接受一份快照")
        if triggers_by_id.keys() - pending.keys():
            raise ValueError("截止触发信息须属于本批事实")
        if not facts:
            return ()
        for fact in facts:
            self._check_scope(fact.space_id)
        existing = await self.get_facts(
            tuple(
                pending.keys()
                | {
                    trigger.fact_id
                    for triggers in triggers_by_id.values()
                    for trigger in triggers
                }
            )
        )
        causes = {**existing, **pending}
        changes: list[FactWrite] = []
        for fact in facts:
            before = existing.get(fact.id)
            if before is not None:
                validate_fact_update(before, fact)
            elif fact.source is Source.MANUAL and fact.provenance:
                raise ValueError("新建手工事实的 provenance 必须为空")
            previous_source_count = len(before.provenance) if before is not None else 0
            triggers = triggers_by_id.get(fact.id, ())
            validate_cutoff_triggers(
                before, fact, triggers, causes, existing_causes=existing
            )
            if before == fact:
                continue
            changes.append(
                FactWrite(
                    before=before,
                    after=fact,
                    new_source_ids=fact.provenance[previous_source_count:],
                    triggers=triggers,
                )
            )
        async with conn.transaction():
            saved = await write_fact_batch(conn, changes, changed_at)
            if saved:
                await self._advance_fact_revision()
            await self._prune_profile(
                {
                    change.after.id
                    for change in saved
                    if change.before is not None
                    and not change.before.sensitive
                    and change.after.sensitive
                }
            )
            await self._track_profile_changes(
                (
                    ProfileFactState.from_fact(change.before)
                    if change.before is not None
                    else None,
                    ProfileFactState.from_fact(change.after),
                )
                for change in saved
            )
        return saved

    async def upsert_vectors(
        self, items: Sequence[tuple[FactId, Sequence[float]]], *, embedding_space: str
    ) -> None:
        """登记嵌入空间并批量写入或替换向量。

        Args:
            items: 事实标识和非零有限向量组成的批次。
            embedding_space: 与查询一致的嵌入空间标识。

        Raises:
            ValueError: 标识为空、事实缺失，或向量无效、维度不一致或超限。
        """
        conn = self._conn
        if not items:
            return
        vectors = [(fact_id, search.cosine_vector(vector)) for fact_id, vector in items]
        dim = len(vectors[0][1])
        registered = await search.embedding_dim(conn, self.space_id, embedding_space)
        if registered not in (None, dim) or any(
            len(vector) != dim for _, vector in vectors
        ):
            raise ValueError("写入向量与嵌入空间登记的维度不一致")
        by_id = dict(vectors)
        await self._require_facts(by_id.keys())
        try:
            async with conn.transaction(), conn.cursor() as cursor:
                if registered is None:
                    await cursor.execute(
                        """
                        INSERT INTO mnemotrace.embedding_spaces (space_id, embedding_space, dim)
                        VALUES (%s, %s, %s)
                        """,
                        (self.space_id.value, embedding_space, dim),
                    )
                await cursor.executemany(
                    """
                    INSERT INTO mnemotrace.fact_vectors
                        (space_id, embedding_space, fact_id, dim, embedding)
                    VALUES (%s, %s, %s, %s, %s::float8[]::public.vector)
                    ON CONFLICT (space_id, embedding_space, fact_id) DO UPDATE
                    SET embedding = EXCLUDED.embedding
                    """,
                    [
                        (
                            self.space_id.value,
                            embedding_space,
                            fact_id.value,
                            dim,
                            vector,
                        )
                        for fact_id, vector in by_id.items()
                    ],
                )
                await self._advance_fact_revision()
        except DataError:
            raise ValueError("向量超出 PostgreSQL 支持的范围") from None

    async def save_salience(self, states: Mapping[FactId, FactSalience]) -> None:
        """批量替换事实的访问强化状态。

        Args:
            states: 以事实标识为键的显著度状态。

        Raises:
            ValueError: 有事实标识在绑定空间内缺失，整批拒绝。
        """
        conn = self._conn
        if not states:
            return
        await self._require_facts(states.keys())
        async with conn.transaction(), conn.cursor() as cursor:
            await cursor.executemany(
                """
                INSERT INTO mnemotrace.fact_salience
                    (space_id, fact_id, salience, last_access)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (space_id, fact_id) DO UPDATE
                SET salience = EXCLUDED.salience, last_access = EXCLUDED.last_access
                """,
                [
                    (
                        self.space_id.value,
                        fact_id.value,
                        state.salience,
                        state.last_access,
                    )
                    for fact_id, state in states.items()
                ],
            )

    async def save_profile(self, profile: Profile) -> None:
        """保存绑定空间的完整画像，保证更新时间单调。

        Args:
            profile: 待保存的画像快照。

        Raises:
            ValueError: 画像超出绑定空间、来源事实缺失或更新时间倒退。
        """
        await self._store_profile(profile, require_monotonic=True)

    async def _store_profile(
        self, profile: Profile, *, require_monotonic: bool
    ) -> None:
        self._check_scope(profile.space_id)
        await self._require_facts(profile.source_fact_ids)
        saved = await self._conn.execute(
            """
            INSERT INTO mnemotrace.profiles AS current_profile (space_id, data, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (space_id) DO UPDATE
            SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
            WHERE NOT %s OR current_profile.updated_at <= EXCLUDED.updated_at
            """,
            (
                self.space_id.value,
                Jsonb(profile_to_json(profile)),
                profile.updated_at,
                require_monotonic,
            ),
        )
        if saved.rowcount == 0:
            raise ValueError("画像更新时间不能倒退")

    async def delete_profile(self) -> None:
        """幂等撤下绑定空间的画像。"""
        await self._conn.execute(
            "DELETE FROM mnemotrace.profiles WHERE space_id = %s",
            (self.space_id.value,),
        )

    async def _prune_profile(
        self, unavailable: set[FactId] | frozenset[FactId]
    ) -> None:
        if not unavailable:
            return
        profile = await self.get_profile()
        if profile is not None:
            retained = profile.without_entries_using_facts(unavailable)
            if retained is None:
                await self.delete_profile()
            elif retained is not profile:
                await self.save_profile(retained)

    async def _profile_reference_time(self) -> float:
        cursor = await self._conn.execute(
            "SELECT EXTRACT(EPOCH FROM statement_timestamp())::double precision"
        )
        row = await cursor.fetchone()
        assert row is not None
        return float(row[0])

    async def _track_profile_changes(
        self, changes: Iterable[ProfileFactChange]
    ) -> None:
        evidence = changed_profile_evidence(changes, Entity.user(self.space_id).id)
        if not evidence:
            return
        impact = profile_evidence_impact(evidence, await self._profile_reference_time())
        dirty = impact.dirty | await unprocessed_profile_expiry_groups(
            self._conn, self.space_id, impact.expiries
        )
        await register_profile_transitions(
            self._conn, self.space_id, impact.transitions
        )
        if dirty:
            await mark_profile_groups(self._conn, self.space_id, dirty)
            await schedule_auto_refresh(self._conn, self.space_id)

    async def delete_facts(self, fact_ids: Sequence[FactId]) -> None:
        """幂等清理事实、索引、变更记录和依赖画像。

        Args:
            fact_ids: 绑定空间内待删除的事实标识。
        """
        async with self._conn.transaction():
            await self._delete_facts(fact_ids)

    async def _delete_facts(self, fact_ids: Sequence[FactId]) -> frozenset[FactId]:
        if not fact_ids:
            return frozenset()
        params = (self.space_id.value, [fact_id.value for fact_id in fact_ids])
        # 触发项依附于完整审计。先删主记录，避免留下缺少部分原因的历史。
        await self._conn.execute(
            """
            DELETE FROM mnemotrace.fact_changes AS change
            USING mnemotrace.fact_change_triggers AS trigger
            WHERE trigger.space_id = %s AND trigger.trigger_fact_id = ANY(%s::text[])
              AND (change.space_id, change.fact_id, change.cursor)
                = (trigger.space_id, trigger.fact_id, trigger.cursor)
            """,
            params,
        )
        async with self._conn.cursor() as cursor:
            await cursor.execute(
                """
                DELETE FROM mnemotrace.facts
                WHERE space_id = %s AND fact_id = ANY(%s::text[])
                RETURNING fact_id, subject_id, source, sensitive, profile_groups, valid_at, invalid_at, object_entity_id
                """,
                params,
            )
            rows = await cursor.fetchall()
        deleted = frozenset(FactId(fact_id) for fact_id, *_ in rows)
        if deleted:
            affected = {
                endpoint
                for _, subject_id, _, _, _, _, _, object_entity_id in rows
                for endpoint in (subject_id, object_entity_id)
                if endpoint is not None
            }
            await self._conn.execute(
                """
                DELETE FROM mnemotrace.entities e
                WHERE e.space_id = %s AND e.entity_id = ANY(%s::text[])
                  AND e.entity_type <> 'User'
                  AND NOT EXISTS (SELECT 1 FROM mnemotrace.facts f
                      WHERE f.space_id = e.space_id AND f.subject_id = e.entity_id)
                  AND NOT EXISTS (SELECT 1 FROM mnemotrace.facts f
                      WHERE f.space_id = e.space_id AND f.object_entity_id = e.entity_id)
                """,
                (self.space_id.value, list(affected)),
            )
            await self._advance_fact_revision()
        await self._prune_profile(deleted)
        await self._track_profile_changes(
            (
                ProfileFactState(
                    EntityId(subject_id),
                    Source(source),
                    sensitive,
                    tuple(map(ProfileGroup, groups)),
                    valid_at,
                    invalid_at,
                ),
                None,
            )
            for _, subject_id, source, sensitive, groups, valid_at, invalid_at, _ in rows
        )
        return deleted

    async def _erase_fact_sources(
        self, erased_message_ids: Sequence[str]
    ) -> list[FactId]:
        """删除命中的原文引用，返回失去全部来源的抽取事实。"""
        if not erased_message_ids:
            return []
        async with self._conn.cursor(row_factory=args_row(FactId)) as cursor:
            await cursor.execute(
                """
                DELETE FROM mnemotrace.fact_provenance
                WHERE space_id = %s AND message_id = ANY(%s::text[])
                RETURNING fact_id
                """,
                (self.space_id.value, list(erased_message_ids)),
            )
            affected = tuple(dict.fromkeys(await cursor.fetchall()))
        async with self._conn.cursor(row_factory=args_row(FactId)) as cursor:
            await cursor.execute(
                """
                SELECT f.fact_id FROM mnemotrace.facts AS f
                WHERE f.space_id = %s AND f.fact_id = ANY(%s::text[]) AND f.source = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM mnemotrace.fact_provenance AS p
                      WHERE p.space_id = f.space_id AND p.fact_id = f.fact_id
                  )
                """,
                (
                    self.space_id.value,
                    [fact_id.value for fact_id in affected],
                    Source.EXTRACTED.value,
                ),
            )
            return await cursor.fetchall()

    async def _delete_fact_changes_for_messages(
        self, erased_message_ids: Sequence[str]
    ) -> None:
        if not erased_message_ids:
            return
        await self._conn.execute(
            """
            DELETE FROM mnemotrace.fact_changes
            WHERE space_id = %s AND source_message_ids && %s::text[]
            """,
            (self.space_id.value, list(erased_message_ids)),
        )

    async def delete_session_data(self, session_id: SessionId) -> frozenset[FactId]:
        """在同一事务内撤销对话并撤下失去全部来源的抽取事实。

        Args:
            session_id: 绑定空间内待清理的会话标识。

        Returns:
            本次删除的事实标识。
        """
        conn = self._conn
        scope = (self.space_id.value, session_id.value)
        async with conn.transaction():
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT message_id FROM mnemotrace.messages
                    WHERE space_id = %s AND session_id = %s
                    """,
                    scope,
                )
                erased_message_ids = [row[0] for row in await cursor.fetchall()]
            unsupported_facts = await self._erase_fact_sources(erased_message_ids)
            await self._delete_fact_changes_for_messages(erased_message_ids)
            deleted = await self._delete_facts(unsupported_facts)
            removed_messages = await conn.execute(
                """
                DELETE FROM mnemotrace.messages WHERE space_id = %s AND session_id = %s
                """,
                scope,
            )
            await conn.execute(
                """
                WITH erased AS (
                    DELETE FROM mnemotrace.sessions WHERE space_id = %s AND session_id = %s
                    RETURNING space_id, session_id
                )
                INSERT INTO mnemotrace.erased_sessions (space_id, session_hash)
                SELECT space_id, sha256(convert_to(session_id, 'UTF8')) FROM erased
                """,
                scope,
            )
            if removed_messages.rowcount > 0:
                await self._advance_erasure_generation()
        return deleted

    async def purge_space(self, *, key_hash: bytes | None = None) -> None:
        """清空内容并推进代际，可按幂等键记录清空结果。"""
        async with self._conn.transaction():
            if key_hash is not None:
                cursor = await self._conn.execute(
                    """
                    INSERT INTO mnemotrace.space_purge_keys (space_id, key_hash)
                    VALUES (%s, %s) ON CONFLICT DO NOTHING
                    """,
                    (self.space_id.value, key_hash),
                )
                if cursor.rowcount == 0:
                    return
            await self._conn.execute(
                """
                INSERT INTO mnemotrace.erased_sessions (space_id, session_hash)
                SELECT space_id, sha256(convert_to(session_id, 'UTF8'))
                FROM mnemotrace.sessions WHERE space_id = %s
                """,
                (self.space_id.value,),
            )
            await self._clear_space_contents()
            await self.upsert_entity(Entity.user(self.space_id))
            await self._advance_erasure_generation()

    async def delete_space(self) -> None:
        """在调用方持有的空间写事务内移除空间及其完整内容。"""
        await self._clear_space_contents()
        await self._conn.execute(
            "DELETE FROM mnemotrace.embedding_spaces WHERE space_id = %s",
            (self.space_id.value,),
        )
        await self._conn.execute(
            "DELETE FROM mnemotrace.spaces WHERE space_id = %s",
            (self.space_id.value,),
        )

    async def _clear_space_contents(self) -> None:
        await clear_profile_schedule(self._conn, self.space_id)
        for table in (
            "profiles",
            "fact_changes",
            "facts",
            "entities",
            "messages",
            "sessions",
        ):
            await self._conn.execute(
                sql.SQL("DELETE FROM mnemotrace.{} WHERE space_id = %s").format(
                    sql.Identifier(table)
                ),
                (self.space_id.value,),
            )

    async def _advance_erasure_generation(self) -> None:
        await self._conn.execute(
            """
            UPDATE mnemotrace.spaces
            SET purge_generation = purge_generation + 1, fact_revision = fact_revision + 1
            WHERE space_id = %s
            """,
            (self.space_id.value,),
        )

    async def _advance_fact_revision(self) -> None:
        await self._conn.execute(
            "UPDATE mnemotrace.spaces SET fact_revision = fact_revision + 1 WHERE space_id = %s",
            (self.space_id.value,),
        )

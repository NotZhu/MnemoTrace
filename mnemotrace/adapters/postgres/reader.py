"""在绑定空间的同一事务连接中读取原文、事实和派生记录。"""

from collections.abc import Mapping, Sequence
from typing import Literal
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow, args_row, kwargs_row

from ...domain.entity import Entity
from ...domain.fact import Fact
from ...domain.ids import EntityId, FactId, MessageId, SessionId, SpaceId
from ...domain.message import Message
from ...domain.profile import Profile
from ...domain.salience import FactSalience
from ...domain.space import Space, SpaceStats
from ...domain.values import Predicate
from ...ports.queries import (
    FactFilter,
    FactQuery,
    GraphQuery,
    GraphRelation,
    TimelineQuery,
    validate_min_score,
)
from ...ports.storage import (
    ComparisonHits,
    ComparisonQuery,
    FactChange,
    GraphEdge,
    GraphEdgeBatch,
    SessionRegistration,
    TimelineEntry,
)
from . import search
from .fact_filters import FactConditions, fact_conditions
from .rows import (
    change_from_row,
    entity_from_row,
    fact_from_row,
    graph_edge_from_row,
    graph_relation_from_row,
    message_from_row,
    profile_from_row,
    salience_from_row,
    space_from_row,
)

_MESSAGE_FIELDS = sql.SQL(
    "message_id, space_id, session_id, role, content, sent_at, created_at"
)
_MESSAGES = sql.SQL("SELECT {} FROM mnemotrace.messages WHERE space_id = %s").format(
    _MESSAGE_FIELDS
)

_SESSIONS = sql.SQL("""
    SELECT session_id, created_at FROM mnemotrace.sessions
    WHERE space_id = %(space_id)s
    """)
_SESSION_ORDER = sql.SQL(" ORDER BY created_at DESC, session_id LIMIT %(limit)s")

# 拆开游标的范围，使每段都能从会话排序索引直接定位，并限制参与合并的行数。
_SESSIONS_AFTER_TIMESTAMP = sql.SQL("""
    ({rows} AND created_at = %(created_at)s AND session_id > %(session_id)s {order})
    UNION ALL
    ({rows} AND created_at < %(created_at)s {order})
    {order}
    """).format(rows=_SESSIONS, order=_SESSION_ORDER)

_SESSION_PREVIEW_LIMIT = 240
_SESSION_DETAILS_SELECT = sql.SQL("""
    SELECT s.session_id,
           s.created_at,
           COALESCE(
               CASE WHEN %(include_summary)s THEN (
                   SELECT NULLIF(btrim(ss.summary_text), '')
                   FROM mnemotrace.session_summaries AS ss
                   WHERE ss.space_id = %(space_id)s AND ss.session_id = s.session_id
               ) END,
               (
                   SELECT left(btrim(m.content), {preview_limit})
                   FROM mnemotrace.messages AS m
                   WHERE m.space_id = %(space_id)s
                     AND m.session_id = s.session_id
                     AND btrim(m.content) <> ''
                   ORDER BY (m.role <> 'user'), m.append_seq ASC
                   LIMIT 1
               )
           ) AS preview,
           (
               SELECT COUNT(*)
               FROM mnemotrace.messages AS m
               WHERE m.space_id = %(space_id)s AND m.session_id = s.session_id
           ) AS message_count,
           (
               SELECT COUNT(DISTINCT fp.fact_id)
               FROM mnemotrace.messages AS m
               JOIN mnemotrace.fact_provenance AS fp
                 ON fp.space_id = m.space_id AND fp.message_id = m.message_id
               WHERE m.space_id = %(space_id)s AND m.session_id = s.session_id
           ) AS fact_count
    FROM ({source}) AS s
    ORDER BY s.created_at DESC, s.session_id
    """)

_SESSION_ONE = _SESSION_DETAILS_SELECT.format(
    preview_limit=sql.Literal(_SESSION_PREVIEW_LIMIT),
    source=sql.SQL("""
        SELECT session_id, created_at FROM mnemotrace.sessions
        WHERE space_id = %(space_id)s AND session_id = %(session_id)s
    """),
)
_SESSION_PAGE_FIRST = _SESSION_DETAILS_SELECT.format(
    preview_limit=sql.Literal(_SESSION_PREVIEW_LIMIT),
    source=_SESSIONS + _SESSION_ORDER,
)
_SESSION_PAGE_AFTER = _SESSION_DETAILS_SELECT.format(
    preview_limit=sql.Literal(_SESSION_PREVIEW_LIMIT),
    source=_SESSIONS_AFTER_TIMESTAMP,
)

_SELECT_FACTS = sql.SQL("""
    SELECT f.space_id, f.fact_id, f.subject_id, f.predicate, f.object_entity_id,
           f.object_value, f.kind, f.schedule, f.valid_at_precision, f.invalid_at_precision, f.text, f.valid_at, f.invalid_at,
           f.created_at, f.expired_at, f.labels, f.sensitive, f.source, f.profile_groups,
           ARRAY(
               SELECT p.message_id FROM mnemotrace.fact_provenance AS p
               WHERE p.space_id = f.space_id AND p.fact_id = f.fact_id
               ORDER BY p.position
           ) AS provenance
    FROM mnemotrace.facts AS f
    """)


_EDGE_DIRECTIONS = {
    "in": "f.object_entity_id = %(endpoint)s",
    "out": "f.subject_id = %(endpoint)s",
    "both": "(f.subject_id = %(endpoint)s OR f.object_entity_id = %(endpoint)s)",
}

# 先按端点筛选，避免为满足排序而沿空间主键扫过大量非邻接事实。
_ADJACENT_EDGES = sql.SQL("""
    WITH adjacent AS MATERIALIZED (
        SELECT f.fact_id, f.subject_id, f.object_entity_id
        FROM mnemotrace.facts AS f
        WHERE {} AND f.object_entity_id IS NOT NULL
    )
    SELECT fact_id, subject_id, object_entity_id FROM adjacent
    ORDER BY fact_id ASC LIMIT %(fetch_limit)s
    """)

_OUTGOING_EDGES = sql.SQL("""
    SELECT f.fact_id, f.subject_id, f.object_entity_id
    FROM unnest(%(subject_ids)s::text[]) WITH ORDINALITY AS frontier(subject_id, position)
    JOIN mnemotrace.facts AS f ON f.subject_id = frontier.subject_id
    WHERE {} AND f.object_entity_id IS NOT NULL
    ORDER BY frontier.position, f.fact_id LIMIT %(limit)s
    """)


def _outgoing_edge_query(
    space_id: SpaceId,
    subject_ids: Sequence[EntityId],
    *,
    filters: FactFilter,
    reference_time: float,
    limit: int,
    predicates: Sequence[Predicate],
) -> tuple[sql.Composed, dict[str, object]]:
    conditions = fact_conditions(space_id, filters, reference_time)
    if predicates:
        conditions.add(
            "f.predicate = ANY(%(predicates)s::text[])",
            predicates=[predicate.value for predicate in predicates],
        )
    return _OUTGOING_EDGES.format(conditions.where()), {
        **conditions.params,
        "subject_ids": [item.value for item in dict.fromkeys(subject_ids)],
        "limit": limit,
    }


_TIMELINE_VISIBLE_CUTOFFS = sql.SQL("""
    SELECT t.trigger_fact_id, t.fact_id
    FROM mnemotrace.fact_current_cutoffs AS selected
    JOIN mnemotrace.fact_change_triggers AS t
      USING (space_id, fact_id, cursor, position)
    JOIN mnemotrace.facts AS old
      ON (old.space_id, old.fact_id) = (t.space_id, t.fact_id)
    JOIN mnemotrace.facts AS cause
      ON (cause.space_id, cause.fact_id) = (t.space_id, t.trigger_fact_id)
    WHERE selected.space_id = %(space_id)s
      AND (NOT %(exclude_sensitive)s OR (NOT old.sensitive AND NOT cause.sensitive))
""")


class PostgresReader:
    """提供单个空间会话中的读取操作。

    会话关闭后继续访问数据库会抛出 RuntimeError。

    Args:
        conn: 会话事务使用的 PostgreSQL 连接。
        space_id: 已通过授权的空间标识。
        memory_decay: 本事务的显著度衰减开关。
        space_timezone: 空间的固定 IANA 时区。
        session_summary_enabled: 空间授权查询在本事务中读取的摘要开关。
    """

    def __init__(
        self,
        conn: AsyncConnection[TupleRow],
        space_id: SpaceId,
        *,
        session_summary_enabled: bool,
        space_timezone: str,
        memory_decay: bool,
    ) -> None:
        self._connection: AsyncConnection[TupleRow] | None = conn
        self._space_id = space_id
        self._session_summary_enabled = session_summary_enabled
        self._space_timezone = space_timezone
        self._memory_decay = memory_decay
        self._embedding_dims: dict[str, int] = {}

    @property
    def space_id(self) -> SpaceId:
        """标识本会话的空间作用域。

        Returns:
            与会话绑定的空间标识。
        """
        return self._space_id

    @property
    def memory_decay(self) -> bool:
        return self._memory_decay

    @property
    def space_timezone(self) -> str:
        return self._space_timezone

    @property
    def _conn(self) -> AsyncConnection[TupleRow]:
        if self._connection is None:
            raise RuntimeError("空间会话已关闭")
        return self._connection

    def _close(self) -> None:
        self._connection = None

    async def get_space(self) -> Space:
        """读取当前空间的元数据。

        Returns:
            当前事务可见的空间快照。
        """
        async with self._conn.cursor(row_factory=args_row(space_from_row)) as cursor:
            await cursor.execute(
                """
                SELECT space_id, owner_id, name, created_at, memory_decay, profile_auto_refresh,
                    session_summary_enabled, mcp_enabled_tools, mcp_instructions, timezone
                FROM mnemotrace.spaces WHERE space_id = %s
                """,
                (self.space_id.value,),
            )
            space = await cursor.fetchone()
            assert space is not None
            return space

    async def get_space_stats(self, *, reference_time: float) -> SpaceStats:
        """按事实列表的默认可见范围统计绑定空间及按日新增事实数。"""
        current = fact_conditions(self.space_id, FactFilter(), reference_time)
        history = fact_conditions(
            self.space_id, FactFilter(state="history"), reference_time
        )
        visible = fact_conditions(
            self.space_id,
            FactFilter(state="all", exclude_sensitive=True),
            reference_time,
        )
        async with self._conn.cursor() as cursor:
            # 分别聚合三个表，避免会话、原文和事实互相放大计数。
            await cursor.execute(
                sql.SQL("""
                    SELECT count(*) FILTER (WHERE {current}),
                           count(*) FILTER (WHERE {history}),
                           (SELECT count(*) FROM mnemotrace.sessions
                            WHERE space_id = %(space_id)s),
                           (SELECT count(*) FROM mnemotrace.messages
                            WHERE space_id = %(space_id)s)
                    FROM mnemotrace.facts AS f
                    WHERE {visible}
                    """).format(
                    current=current.where(),
                    history=history.where(),
                    visible=visible.where(),
                ),
                {**current.params, **history.params, **visible.params},
            )
            counts_row = await cursor.fetchone()
            assert counts_row is not None
            await cursor.execute(
                sql.SQL("""
                    SELECT to_char(
                               to_timestamp(f.created_at)
                                   AT TIME ZONE %(space_zone)s,
                               'YYYY-MM-DD'
                           ) AS day,
                           count(*) AS cnt
                    FROM mnemotrace.facts AS f
                    WHERE {visible}
                    GROUP BY 1
                    ORDER BY 1
                    """).format(visible=visible.where()),
                {**visible.params, "space_zone": self.space_timezone},
            )
            daily_fact_counts = {
                str(day): int(cnt) for day, cnt in await cursor.fetchall()
            }
            await cursor.execute(
                sql.SQL("""
                    SELECT label, count(*) AS cnt
                    FROM mnemotrace.facts AS f,
                         unnest(f.labels) AS label
                    WHERE {visible}
                    GROUP BY 1
                    ORDER BY 2 DESC, 1 ASC
                    """).format(visible=visible.where()),
                visible.params,
            )
            label_counts = {
                str(label): int(cnt) for label, cnt in await cursor.fetchall()
            }
            return SpaceStats(
                current_fact_count=int(counts_row[0]),
                historical_fact_count=int(counts_row[1]),
                session_count=int(counts_row[2]),
                message_count=int(counts_row[3]),
                daily_fact_counts=daily_fact_counts,
                label_counts=label_counts,
            )

    async def get_erasure_token(self) -> str:
        """读取当前事务可见的擦除标记。

        Returns:
            绑定空间的擦除代际标记。
        """
        async with self._conn.cursor(row_factory=args_row(int)) as cursor:
            await cursor.execute(
                """
                SELECT purge_generation FROM mnemotrace.spaces WHERE space_id = %s
                """,
                (self.space_id.value,),
            )
            generation = await cursor.fetchone()
            assert generation is not None
            return str(generation)

    async def get_fact_revision(self) -> int:
        """读取当前空间快照中的事实和向量版本。"""
        async with self._conn.cursor(row_factory=args_row(int)) as cursor:
            await cursor.execute(
                "SELECT fact_revision FROM mnemotrace.spaces WHERE space_id = %s",
                (self.space_id.value,),
            )
            revision = await cursor.fetchone()
            assert revision is not None
            return revision

    async def has_session(self, session_id: SessionId) -> bool:
        """判断绑定空间的快照是否包含此对话。

        Args:
            session_id: 待检查的对话标识。

        Returns:
            在绑定空间仍有登记时为真。
        """
        cursor = await self._conn.execute(
            "SELECT 1 FROM mnemotrace.sessions WHERE space_id = %s AND session_id = %s",
            (self.space_id.value, session_id.value),
        )
        return await cursor.fetchone() is not None

    async def get_session(self, session_id: SessionId) -> SessionRegistration | None:
        """读取绑定空间中的单条会话登记及预览元数据。"""
        cursor = await self._conn.execute(
            _SESSION_ONE,
            {
                "space_id": self.space_id.value,
                "session_id": session_id.value,
                "include_summary": self._session_summary_enabled,
            },
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        sid, created_at, preview, message_count, fact_count = row
        return SessionRegistration(
            SessionId(sid),
            created_at,
            preview=preview,
            message_count=int(message_count),
            fact_count=int(fact_count),
        )

    async def list_sessions(
        self, *, after: SessionRegistration | None, limit: int
    ) -> list[SessionRegistration]:
        """按创建时间倒序和会话标识升序读取绑定空间的会话及预览元数据。"""
        params: dict[str, object] = {
            "space_id": self.space_id.value,
            "limit": limit,
            "include_summary": self._session_summary_enabled,
        }
        if after is None:
            query = _SESSION_PAGE_FIRST
        else:
            query = _SESSION_PAGE_AFTER
            params.update(
                created_at=after.created_at, session_id=after.session_id.value
            )
        cursor = await self._conn.execute(query, params)
        return [
            SessionRegistration(
                SessionId(session_id),
                created_at,
                preview=preview,
                message_count=int(message_count),
                fact_count=int(fact_count),
            )
            for session_id, created_at, preview, message_count, fact_count in await cursor.fetchall()
        ]

    async def last_messages(
        self, session_id: SessionId, limit: int
    ) -> Sequence[Message]:
        """读取会话末尾的原文。

        Args:
            session_id: 要读取的会话标识。
            limit: 最大返回条数，须为正整数。

        Returns:
            最近追加的原文，按追加位置从旧到新排列。
        """
        statement = _MESSAGES + sql.SQL(
            " AND session_id = %s ORDER BY append_seq DESC LIMIT %s"
        )
        async with self._conn.cursor(row_factory=args_row(message_from_row)) as cursor:
            await cursor.execute(
                statement, (self.space_id.value, session_id.value, limit)
            )
            return tuple(reversed(await cursor.fetchall()))

    async def get_session_summary(self, session_id: SessionId) -> str | None:
        """依照当前读快照的空间开关读取本会话的非空摘要。"""
        if not self._session_summary_enabled:
            return None
        async with self._conn.cursor(row_factory=args_row(str)) as cursor:
            await cursor.execute(
                """
                SELECT summary_text FROM mnemotrace.session_summaries
                WHERE space_id = %s AND session_id = %s AND summary_text <> ''
                """,
                (self.space_id.value, session_id.value),
            )
            return await cursor.fetchone()

    async def list_session_messages(
        self,
        session_id: SessionId,
        *,
        after: int | None,
        limit: int,
        through: int | None = None,
    ) -> Sequence[tuple[int, Message]]:
        """使用会话原文索引按追加位置分页。"""
        statement: sql.SQL | sql.Composed = sql.SQL("""
            SELECT append_seq, {} FROM mnemotrace.messages
            WHERE space_id = %s AND session_id = %s AND append_seq > %s
            """).format(_MESSAGE_FIELDS)
        params: tuple[str | int, ...] = (
            self.space_id.value,
            session_id.value,
            after or 0,
        )
        if through is not None:
            statement += sql.SQL(" AND append_seq <= %s")
            params += (through,)
        cursor = await self._conn.execute(
            statement + sql.SQL(" ORDER BY append_seq LIMIT %s"), (*params, limit)
        )
        return tuple(
            (position, message_from_row(*row))
            for position, *row in await cursor.fetchall()
        )

    async def get_messages(
        self, message_ids: Sequence[MessageId]
    ) -> Mapping[MessageId, Message]:
        """按标识批量读取绑定空间内的原文。

        Args:
            message_ids: 要读取的原文标识。

        Returns:
            以原文标识为键的记录映射，缺失的标识省略。
        """
        statement = _MESSAGES + sql.SQL(" AND message_id = ANY(%s::text[])")
        async with self._conn.cursor(row_factory=args_row(message_from_row)) as cursor:
            await cursor.execute(
                statement, (self.space_id.value, [item.value for item in message_ids])
            )
            return {message.id: message for message in await cursor.fetchall()}

    async def _read_facts(
        self, conditions: FactConditions, tail: sql.SQL
    ) -> list[Fact]:
        statement = _SELECT_FACTS + sql.SQL(" WHERE ") + conditions.where() + tail
        async with self._conn.cursor(row_factory=kwargs_row(fact_from_row)) as cursor:
            await cursor.execute(statement, conditions.params)
            return await cursor.fetchall()

    async def get_fact(
        self, fact_id: FactId, *, exclude_sensitive: bool = False
    ) -> Fact | None:
        """按标识读取一条可见事实。

        Args:
            fact_id: 要读取的事实标识。
            exclude_sensitive: 是否排除敏感事实。

        Returns:
            可见的事实快照。找不到或已被过滤时为 None。
        """
        return (
            await self.get_facts((fact_id,), exclude_sensitive=exclude_sensitive)
        ).get(fact_id)

    async def get_facts(
        self, fact_ids: Sequence[FactId], *, exclude_sensitive: bool = False
    ) -> Mapping[FactId, Fact]:
        """按标识批量读取可见事实。

        Args:
            fact_ids: 要读取的事实标识。
            exclude_sensitive: 是否排除敏感事实。

        Returns:
            以事实标识为键的可见事实快照。
        """
        conditions = FactConditions(self.space_id)
        conditions.add(
            "f.fact_id = ANY(%(fact_ids)s::text[])",
            fact_ids=[fact_id.value for fact_id in fact_ids],
        )
        if exclude_sensitive:
            conditions.add("NOT f.sensitive")
        return {
            fact.id: fact for fact in await self._read_facts(conditions, sql.SQL(""))
        }

    async def get_salience(
        self, fact_ids: Sequence[FactId], *, exclude_sensitive: bool = False
    ) -> Mapping[FactId, FactSalience]:
        """批量读取可见事实的显著度。

        Args:
            fact_ids: 要查询显著度的事实标识。
            exclude_sensitive: 是否排除敏感事实。

        Returns:
            以事实标识为键的显著度状态。省略未初始化的事实。
        """
        async with self._conn.cursor(row_factory=args_row(salience_from_row)) as cursor:
            await cursor.execute(
                """
                SELECT f.fact_id, s.salience, s.last_access
                FROM mnemotrace.facts AS f
                JOIN mnemotrace.fact_salience AS s
                  ON s.space_id = f.space_id AND s.fact_id = f.fact_id
                WHERE f.space_id = %s AND f.fact_id = ANY(%s::text[])
                  AND (NOT %s OR NOT f.sensitive)
                """,
                (
                    self.space_id.value,
                    [fact_id.value for fact_id in fact_ids],
                    exclude_sensitive,
                ),
            )
            return dict(await cursor.fetchall())

    async def query_graph(
        self, spec: GraphQuery, *, reference_time: float
    ) -> Sequence[GraphRelation]:
        """按收录时间、事实 ID 倒序读取至多 limit + 1 条关系，用于判断截断。"""
        filters = FactFilter(state=spec.state, exclude_sensitive=spec.exclude_sensitive)
        conditions = fact_conditions(self.space_id, filters, reference_time)
        if spec.entity_types:
            conditions.add(
                "(s.entity_type = ANY(%(types)s::text[]) OR o.entity_type = ANY(%(types)s::text[]))",
                types=[item.value for item in spec.entity_types],
            )
        if spec.search is not None:
            conditions.add(
                """
                (strpos(casefold(s.name COLLATE pg_catalog.pg_unicode_fast),
                         casefold(%(term)s::text COLLATE pg_catalog.pg_unicode_fast)) > 0
                 OR strpos(casefold(o.name COLLATE pg_catalog.pg_unicode_fast),
                         casefold(%(term)s::text COLLATE pg_catalog.pg_unicode_fast)) > 0
                 OR strpos(casefold(f.predicate COLLATE pg_catalog.pg_unicode_fast),
                         casefold(%(term)s::text COLLATE pg_catalog.pg_unicode_fast)) > 0)
                """,
                term=spec.search,
            )
        conditions.params["limit"] = spec.limit + 1
        query = sql.SQL("""
            SELECT f.fact_id, f.predicate, f.text, f.kind, f.schedule,
                   s.entity_id AS subject_id, s.name AS subject_name,
                   s.entity_type AS subject_type, s.created_at AS subject_created_at,
                   o.entity_id AS object_id, o.name AS object_name,
                   o.entity_type AS object_type, o.created_at AS object_created_at,
                   f.valid_at, f.valid_at_precision, f.invalid_at, f.invalid_at_precision
            FROM mnemotrace.facts f
            JOIN mnemotrace.entities s ON (s.space_id, s.entity_id) = (f.space_id, f.subject_id)
            JOIN mnemotrace.entities o ON (o.space_id, o.entity_id) = (f.space_id, f.object_entity_id)
            WHERE {}
            ORDER BY f.created_at DESC, f.fact_id DESC LIMIT %(limit)s
        """).format(conditions.where())
        async with self._conn.cursor(
            row_factory=kwargs_row(graph_relation_from_row)
        ) as cursor:
            await cursor.execute(query, conditions.params)
            return tuple(await cursor.fetchall())

    async def query_facts(
        self, spec: FactQuery, *, reference_time: float
    ) -> Sequence[Fact]:
        """按有效时间和键集位置筛选事实。

        Args:
            spec: 事实筛选条件、分页游标和条数上限。
            reference_time: 用于判断事实状态的默认 UTC epoch 秒。

        Returns:
            游标之后的一页事实，按收录时刻倒序排列，同刻按事实标识升序排列。
        """
        conditions = fact_conditions(self.space_id, spec.filters, reference_time)
        if spec.after is not None:
            conditions.add(
                """
                (f.created_at < %(cursor_at)s OR
                 (f.created_at = %(cursor_at)s AND f.fact_id > %(cursor_id)s))
                """,
                cursor_at=spec.after.created_at,
                cursor_id=spec.after.fact_id.value,
            )
        conditions.params["limit"] = spec.limit
        facts = await self._read_facts(
            conditions,
            sql.SQL(" ORDER BY f.created_at DESC, f.fact_id ASC LIMIT %(limit)s"),
        )
        return tuple(facts)

    def _timeline_conditions(self, spec: TimelineQuery) -> FactConditions:
        conditions = FactConditions(self.space_id)
        conditions.add("f.valid_at IS NOT NULL")
        if spec.calendar_only:
            conditions.add(
                "f.valid_at_precision IN ('DAY', 'HOUR', 'MINUTE', 'SECOND')"
            )
        if spec.exclude_sensitive:
            conditions.add("NOT f.sensitive")
        conditions.add(
            "NOT EXISTS (SELECT 1 FROM visible_cutoffs AS v WHERE v.fact_id = f.fact_id)"
        )
        if spec.since is not None:
            conditions.add("f.valid_at >= %(since_at)s", since_at=spec.since)
        if spec.before is not None:
            conditions.add("f.valid_at < %(before_at)s", before_at=spec.before)
        conditions.params.update(exclude_sensitive=spec.exclude_sensitive)
        if spec.after is not None:
            conditions.add(
                """
                (f.valid_at < %(cursor_at)s OR
                 (f.valid_at = %(cursor_at)s AND f.fact_id > %(cursor_id)s))
                """,
                cursor_at=spec.after.valid_at,
                cursor_id=spec.after.fact_id.value,
            )
        elif spec.before_cursor is not None:
            conditions.add(
                """
                (f.valid_at > %(cursor_at)s OR
                 (f.valid_at = %(cursor_at)s AND f.fact_id < %(cursor_id)s))
                """,
                cursor_at=spec.before_cursor.valid_at,
                cursor_id=spec.before_cursor.fact_id.value,
            )
        return conditions

    async def query_timeline(self, spec: TimelineQuery) -> Sequence[TimelineEntry]:
        """按事件发生时间读取主轴，并沿当前截止归因批量展开可见历史。"""
        conditions = self._timeline_conditions(spec)
        primary_order = (
            sql.SQL("f.valid_at ASC, f.fact_id DESC")
            if spec.before_cursor is not None
            else sql.SQL("f.valid_at DESC, f.fact_id ASC")
        )
        conditions.params["limit"] = spec.limit
        async with self._conn.cursor() as cursor:
            await cursor.execute(
                sql.SQL("""
                WITH RECURSIVE visible_cutoffs AS MATERIALIZED (
                    {cutoffs}
                ), primaries AS (
                    SELECT f.fact_id, f.valid_at
                    FROM mnemotrace.facts AS f
                    WHERE {where}
                    ORDER BY {primary_order}
                    LIMIT %(limit)s
                ), chain(root_id, fact_id) AS (
                    SELECT fact_id, fact_id FROM primaries
                    UNION
                    SELECT c.root_id, v.fact_id
                    FROM chain AS c
                    JOIN visible_cutoffs AS v ON v.trigger_fact_id = c.fact_id
                )
                SELECT p.fact_id,
                       array_agg(c.fact_id) FILTER (WHERE c.fact_id <> p.fact_id)
                FROM primaries AS p JOIN chain AS c ON c.root_id = p.fact_id
                GROUP BY p.fact_id, p.valid_at
                ORDER BY p.valid_at DESC, p.fact_id ASC
                """).format(
                    cutoffs=_TIMELINE_VISIBLE_CUTOFFS,
                    where=conditions.where(),
                    primary_order=primary_order,
                ),
                conditions.params,
            )
            links = await cursor.fetchall()
        if not links:
            return ()

        by_root = {
            FactId(root_id): tuple(FactId(old_id) for old_id in old_ids or ())
            for root_id, old_ids in links
        }
        facts = await self.get_facts(
            tuple(
                fact_id
                for root_id, old_ids in by_root.items()
                for fact_id in (root_id, *old_ids)
            ),
            exclude_sensitive=spec.exclude_sensitive,
        )
        entries: list[TimelineEntry] = []
        for root_id, old_ids in by_root.items():
            linked = sorted(
                (facts[old_id] for old_id in old_ids),
                key=lambda f: (
                    f.valid_at is None,
                    -(f.valid_at.value if f.valid_at is not None else 0.0),
                    -f.created_at,
                    f.id.value,
                ),
            )
            entries.append(TimelineEntry(fact=facts[root_id], superseded=tuple(linked)))
        return tuple(entries)

    async def query_timeline_months(
        self,
        *,
        exclude_sensitive: bool = True,
        calendar_only: bool = False,
        timezone: str = "UTC",
    ) -> Sequence[str]:
        """返回可见时间线主轴事实覆盖的全部自然月（指定时区 YYYY-MM，倒序去重）。"""
        ZoneInfo(timezone)
        conditions = self._timeline_conditions(
            TimelineQuery(
                exclude_sensitive=exclude_sensitive, calendar_only=calendar_only
            )
        )
        conditions.params["timezone"] = timezone
        async with self._conn.cursor() as cursor:
            await cursor.execute(
                sql.SQL("""
                WITH visible_cutoffs AS MATERIALIZED (
                    {cutoffs}
                )
                SELECT DISTINCT to_char(
                    to_timestamp(f.valid_at) AT TIME ZONE %(timezone)s,
                    'YYYY-MM'
                ) AS month_key
                FROM mnemotrace.facts AS f
                WHERE {where}
                ORDER BY month_key DESC
                """).format(
                    cutoffs=_TIMELINE_VISIBLE_CUTOFFS,
                    where=conditions.where(),
                ),
                conditions.params,
            )
            return tuple(str(row[0]) for row in await cursor.fetchall())

    async def has_timeline_entries(self, spec: TimelineQuery) -> bool:
        """判断指定时间范围与游标方向内是否存在可见主事实。"""
        conditions = self._timeline_conditions(spec)
        async with self._conn.cursor() as cursor:
            await cursor.execute(
                sql.SQL("""
                WITH visible_cutoffs AS MATERIALIZED ({cutoffs})
                SELECT EXISTS (SELECT 1 FROM mnemotrace.facts AS f WHERE {where})
                """).format(
                    cutoffs=_TIMELINE_VISIBLE_CUTOFFS, where=conditions.where()
                ),
                conditions.params,
            )
            row = await cursor.fetchone()
            assert row is not None
            return bool(row[0])

    async def list_fact_changes(
        self,
        fact_id: FactId,
        *,
        after: int | None = None,
        limit: int = 100,
        exclude_sensitive: bool = False,
    ) -> Sequence[FactChange]:
        """分页读取指定事实的变更记录。"""
        return await self._list_changes(
            sql.SQL("c.fact_id = %(identifier)s"),
            fact_id.value,
            after=after,
            limit=limit,
            exclude_sensitive=exclude_sensitive,
        )

    async def list_operation_fact_changes(
        self,
        operation_id: str,
        *,
        after: int | None,
        limit: int,
        exclude_sensitive: bool,
    ) -> Sequence[FactChange]:
        """分页读取同一空间内任务发布的变更记录。"""
        return await self._list_changes(
            sql.SQL("c.operation_id = %(identifier)s"),
            operation_id,
            after=after,
            limit=limit,
            exclude_sensitive=exclude_sensitive,
        )

    async def _list_changes(
        self,
        scope: sql.SQL,
        identifier: str,
        *,
        after: int | None,
        limit: int,
        exclude_sensitive: bool,
    ) -> Sequence[FactChange]:
        # 先筛选审计行再截取一页，避免隐藏项消耗可见记录的页容量。
        query = sql.SQL("""
            SELECT c.cursor, c.changed_at, c.before, c.after, ARRAY(
                SELECT jsonb_build_object(
                    'fact_id', t.trigger_fact_id,
                    'valid_end', t.valid_end, 'valid_end_precision', t.valid_end_precision,
                    'source_message_ids', t.source_message_ids
                )
                FROM mnemotrace.fact_change_triggers AS t
                JOIN mnemotrace.facts AS cause
                  ON (cause.space_id, cause.fact_id) = (t.space_id, t.trigger_fact_id)
                WHERE (t.space_id, t.fact_id, t.cursor) = (c.space_id, c.fact_id, c.cursor)
                  AND (NOT %(exclude_sensitive)s OR NOT cause.sensitive)
                ORDER BY t.position
            )
            FROM mnemotrace.fact_changes AS c
            JOIN mnemotrace.facts AS f USING (space_id, fact_id)
            WHERE c.space_id = %(space)s AND {}
              AND (%(after)s::bigint IS NULL OR c.cursor < %(after)s)
              AND (NOT %(exclude_sensitive)s OR (
                    NOT f.sensitive
                    AND NOT COALESCE((c.before ->> 'sensitive')::boolean, false)
                    AND NOT (c.after ->> 'sensitive')::boolean
              ))
            ORDER BY c.cursor DESC LIMIT %(limit)s
            """).format(scope)
        async with self._conn.cursor(row_factory=args_row(change_from_row)) as cursor:
            await cursor.execute(
                query,
                {
                    "space": self.space_id.value,
                    "identifier": identifier,
                    "after": after,
                    "limit": limit,
                    "exclude_sensitive": exclude_sensitive,
                },
            )
            return tuple(await cursor.fetchall())

    async def get_entities(
        self, entity_ids: Sequence[EntityId]
    ) -> Mapping[EntityId, Entity]:
        """按标识批量读取实体。

        Args:
            entity_ids: 要读取的实体标识。

        Returns:
            以实体标识为键的已找到快照。
        """
        async with self._conn.cursor(row_factory=args_row(entity_from_row)) as cursor:
            await cursor.execute(
                """
                SELECT space_id, name, entity_type, created_at FROM mnemotrace.entities
                WHERE space_id = %s AND entity_id = ANY(%s::text[])
                """,
                (self.space_id.value, [entity_id.value for entity_id in entity_ids]),
            )
            return {entity.id: entity for entity in await cursor.fetchall()}

    async def get_relation_edges(
        self, fact_ids: Sequence[FactId], *, exclude_sensitive: bool = False
    ) -> Mapping[FactId, GraphEdge]:
        """按候选事实标识读取可见的关系端点。

        Args:
            fact_ids: 本快照中的候选事实标识。
            exclude_sensitive: 是否排除敏感事实。

        Returns:
            以事实标识为键的可见关系边。
        """
        if not fact_ids:
            return {}
        conditions = FactConditions(self.space_id)
        conditions.add(
            "f.fact_id = ANY(%(fact_ids)s::text[]) AND f.object_entity_id IS NOT NULL",
            fact_ids=[fact_id.value for fact_id in fact_ids],
        )
        if exclude_sensitive:
            conditions.add("NOT f.sensitive")
        async with self._conn.cursor(
            row_factory=args_row(graph_edge_from_row)
        ) as cursor:
            await cursor.execute(
                sql.SQL("""
                    SELECT f.fact_id, f.subject_id, f.object_entity_id
                    FROM mnemotrace.facts AS f
                    WHERE {}
                    """).format(conditions.where()),
                conditions.params,
            )
            return {edge.fact_id: edge for edge in await cursor.fetchall()}

    async def relation_facts_for_entity(
        self,
        entity_id: EntityId,
        *,
        reference_time: float,
        valid_at: float | None = None,
        direction: Literal["in", "out", "both"] = "both",
        exclude_sensitive: bool = False,
        limit: int,
    ) -> Sequence[Fact]:
        """读取指定方向和有效时点的一跳实体关系。

        Args:
            entity_id: 关系的起始实体标识。
            reference_time: 未指定有效时点时使用的 UTC epoch 秒。
            valid_at: 显式有效时点，要求事实的起点已知。
            direction: in 匹配客体，out 匹配主体，both 匹配任一端。
            exclude_sensitive: 是否排除敏感事实。
            limit: 最大返回条数。

        Returns:
            按有效起点倒序排列的关系事实。未知起点排在末尾，同值按事实标识升序排列。
        """
        conditions = fact_conditions(
            self.space_id,
            FactFilter(valid_at=valid_at, exclude_sensitive=exclude_sensitive),
            reference_time,
        )
        conditions.add("f.object_entity_id IS NOT NULL")
        conditions.add(_EDGE_DIRECTIONS[direction], endpoint=entity_id.value)
        conditions.params["limit"] = limit
        facts = await self._read_facts(
            conditions,
            sql.SQL(
                " ORDER BY f.valid_at DESC NULLS LAST, f.fact_id ASC LIMIT %(limit)s"
            ),
        )
        return tuple(facts)

    async def adjacent_edges(
        self,
        entity_ids: Sequence[EntityId],
        *,
        filters: FactFilter,
        reference_time: float,
        limit: int,
        exclude_fact_ids: Sequence[FactId] = (),
    ) -> GraphEdgeBatch:
        """批量读取与给定实体相邻的关系边。

        Args:
            entity_ids: 主体或客体可以命中的实体标识。
            filters: 邻接关系对应的事实筛选条件。
            reference_time: 用于判断事实状态的默认 UTC epoch 秒。
            limit: 最大返回边数。
            exclude_fact_ids: 截取结果前须排除的事实标识。

        Returns:
            按事实标识升序排列的唯一关系边及截断标记。
        """
        if not entity_ids:
            return GraphEdgeBatch((), False)

        conditions = fact_conditions(self.space_id, filters, reference_time)
        conditions.add(
            "(f.subject_id = ANY(%(entity_ids)s::text[])"
            " OR f.object_entity_id = ANY(%(entity_ids)s::text[]))",
            entity_ids=[entity_id.value for entity_id in entity_ids],
        )
        conditions.add(
            "NOT (f.fact_id = ANY(%(exclude_ids)s::text[]))",
            exclude_ids=[fact_id.value for fact_id in exclude_fact_ids],
        )
        async with self._conn.cursor(
            row_factory=args_row(graph_edge_from_row)
        ) as cursor:
            await cursor.execute(
                _ADJACENT_EDGES.format(conditions.where()),
                {**conditions.params, "fetch_limit": limit + 1},
            )
            edges = await cursor.fetchall()
        return GraphEdgeBatch(tuple(edges[:limit]), len(edges) > limit)

    async def outgoing_edges(
        self,
        subject_ids: Sequence[EntityId],
        *,
        filters: FactFilter,
        reference_time: float,
        limit: int,
        predicates: Sequence[Predicate] = (),
    ) -> Sequence[GraphEdge]:
        """按前沿主体顺序批量读取筛选后的出边。

        Args:
            subject_ids: 按遍历顺序排列的主体标识。
            filters: 每条边必须满足的事实筛选条件。
            reference_time: 用于判断事实状态的默认 UTC epoch 秒。
            limit: 整批最多返回的边数。
            predicates: 可选的精确谓词集合。

        Returns:
            按主体输入顺序、再按事实标识升序排列的唯一关系边。
        """
        if not subject_ids:
            return ()
        query, params = _outgoing_edge_query(
            self.space_id,
            subject_ids,
            filters=filters,
            reference_time=reference_time,
            limit=limit,
            predicates=predicates,
        )
        async with self._conn.cursor(
            row_factory=args_row(graph_edge_from_row)
        ) as cursor:
            await cursor.execute(query, params)
            return tuple(await cursor.fetchall())

    async def get_profile(self) -> Profile | None:
        """读取绑定空间已发布的画像快照。"""
        async with self._conn.cursor(row_factory=args_row(profile_from_row)) as cursor:
            await cursor.execute(
                """
                SELECT space_id, data, updated_at FROM mnemotrace.profiles WHERE space_id = %s
                """,
                (self.space_id.value,),
            )
            return await cursor.fetchone()

    async def _embedding_dim(self, embedding_space: str) -> int | None:
        dim = self._embedding_dims.get(embedding_space)
        if dim is None:
            dim = await search.embedding_dim(self._conn, self.space_id, embedding_space)
            # 写会话内之后可能注册尚未登记的模型，只缓存已登记的维度。
            if dim is not None:
                self._embedding_dims[embedding_space] = dim
        return dim

    async def search_comparisons(
        self,
        queries: Sequence[ComparisonQuery],
        limit: int,
        *,
        embedding_space: str,
        min_cosine: float,
        lexical_min_cosine: float,
    ) -> Sequence[ComparisonHits]:
        """在当前快照中按每条新事实的有效区间批量查旧。"""
        if not queries:
            return ()
        validate_min_score(min_cosine)
        validate_min_score(lexical_min_cosine)
        dim = await self._embedding_dim(embedding_space)
        return await search.search_comparisons(
            self._conn,
            self.space_id,
            queries,
            embedding_space,
            dim,
            min_cosine,
            lexical_min_cosine,
            limit,
        )

    async def search_vectors(
        self,
        vector: Sequence[float],
        limit: int,
        *,
        filters: FactFilter,
        reference_time: float,
        embedding_space: str,
        min_score: float | None = None,
    ) -> Sequence[tuple[FactId, float]]:
        """在当前快照中搜索同一嵌入空间的向量。

        Args:
            vector: 用于计算余弦相似性的查询向量。
            limit: 最大返回条数。
            filters: 向量所属事实须满足的筛选条件。
            reference_time: 用于判断事实状态的默认 UTC epoch 秒。
            embedding_space: 与写入时一致的嵌入空间标识。
            min_score: 最低相似度，包含阈值，省略时不限。

        Returns:
            按分数倒序、事实标识升序排列的候选标识和分数。
            嵌入空间尚未登记时返回空序列。

        Raises:
            ValueError: 阈值或有效时点无效、嵌入空间标识为空，或向量无效或维度不符。
        """
        validate_min_score(min_score)
        conditions = fact_conditions(self.space_id, filters, reference_time)
        query_vector = search.cosine_vector(vector)
        dim = await self._embedding_dim(embedding_space)
        if dim is None:
            return ()
        if len(query_vector) != dim:
            raise ValueError("查询向量与嵌入空间登记的维度不一致")
        return tuple(
            await search.search_vectors(
                self._conn,
                conditions,
                query_vector,
                embedding_space,
                min_score,
                limit,
            )
        )

    async def search_lexical(
        self,
        query: str,
        limit: int,
        *,
        filters: FactFilter,
        reference_time: float,
        min_score: float | None = None,
        semantic_ids: Sequence[FactId] = (),
    ) -> Sequence[tuple[FactId, float]]:
        """在当前快照中搜索匹配词项的事实。

        Args:
            query: 用于分词的查询文本。
            limit: 最大返回条数。
            filters: 候选事实须满足的筛选条件。
            reference_time: 用于判断事实状态的默认 UTC epoch 秒。
            min_score: 最低词法得分，包含阈值，省略时不限。
            semantic_ids: 同一快照中的向量命中顺序。

        Returns:
            词法得分降序，同分按向量名次、事实标识升序排列的候选标识和分数。

        Raises:
            ValueError: 阈值或有效时点无效。
        """
        validate_min_score(min_score)
        conditions = fact_conditions(self.space_id, filters, reference_time)
        return tuple(
            await search.search_lexical(
                self._conn, conditions, query, min_score, limit, semantic_ids
            )
        )

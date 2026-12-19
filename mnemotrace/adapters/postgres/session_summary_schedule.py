"""在追加原文和空间设置事务中维护滚动摘要调度。"""

from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from ...application.session_summary import RECENT_MESSAGE_WINDOW
from ...domain.ids import SessionId, SpaceId

TABLE = "mnemotrace.session_summaries"
_SCHEDULE_DELAY = timedelta(seconds=60)


async def schedule_summaries(
    conn: AsyncConnection[TupleRow], space_id: SpaceId, sessions: set[SessionId]
) -> None:
    """持有已启用摘要的空间写锁时，为新增原文的会话登记摘要。"""
    # 最新一条窗口外原文确定待覆盖位置，后续追加沿用该批首次排定的时间。
    await conn.execute(
        f"""
        INSERT INTO {TABLE} AS current
            (space_id, session_id, eligible_through_seq, status, available_at)
        SELECT %(space)s, requested.session_id, eligible.append_seq, 'queued',
            statement_timestamp() + %(delay)s
        FROM unnest(%(sessions)s::text[]) AS requested(session_id)
        CROSS JOIN LATERAL (
            SELECT append_seq FROM mnemotrace.messages
            WHERE space_id = %(space)s AND session_id = requested.session_id
            ORDER BY append_seq DESC LIMIT 1 OFFSET %(window)s
        ) AS eligible
        ON CONFLICT (space_id, session_id) DO UPDATE SET
            eligible_through_seq = EXCLUDED.eligible_through_seq,
            status = CASE WHEN current.target_seq IS NULL THEN 'queued' ELSE current.status END,
            attempts = CASE WHEN current.target_seq IS NULL THEN 0 ELSE current.attempts END,
            error_code = NULL,
            available_at = CASE WHEN current.target_seq IS NULL
                THEN COALESCE(current.available_at, EXCLUDED.available_at)
                ELSE current.available_at END,
            followup_at = CASE WHEN current.target_seq IS NOT NULL
                THEN COALESCE(current.followup_at, EXCLUDED.available_at) END
        WHERE EXCLUDED.eligible_through_seq > COALESCE(current.target_seq, current.covered_through_seq, 0)
        """,
        {
            "space": space_id.value,
            "sessions": sorted(item.value for item in sessions),
            "window": RECENT_MESSAGE_WINDOW,
            "delay": _SCHEDULE_DELAY,
        },
    )


async def cancel_summaries(conn: AsyncConnection[TupleRow], space_id: SpaceId) -> None:
    """持有空间写锁时撤销排队任务和租约，保留最新摘要。"""
    await conn.execute(
        f"""
        UPDATE {TABLE} SET status = 'idle', available_at = NULL, attempts = 0,
            target_seq = NULL, followup_at = NULL, lease_token = NULL, lease_until = NULL
        WHERE space_id = %s AND status IN ('queued', 'running')
        """,
        (space_id.value,),
    )

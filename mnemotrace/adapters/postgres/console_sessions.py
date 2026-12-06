"""保存和验证由 API Key 签发的控制台会话。"""

import re
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

from psycopg.rows import class_row

from .identity import api_key_digest
from .pool import ConnectionPool

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class ConsoleSession:
    """控制台可公开的会话标识和当前账号。"""

    console_session_id: str
    owner_id: str
    default_space_id: str


@dataclass(frozen=True)
class IssuedConsoleSession:
    """已提交的会话以及仅用于设置 Cookie 的凭据。"""

    session: ConsoleSession
    token: str = field(repr=False)


def _token_digest(token: str | None) -> bytes | None:
    if token is None or _TOKEN.fullmatch(token) is None:
        return None
    return sha256(token.encode("ascii")).digest()


async def issue_console_session(
    pool: ConnectionPool, api_key: str, previous_token: str | None
) -> IssuedConsoleSession | None:
    """使用有效密钥签发会话，提交后才返回凭据。"""
    if (key_hash := api_key_digest(api_key)) is None:
        return None
    token = token_urlsafe(32)
    async with (
        pool.connection() as conn,
        conn.cursor(row_factory=class_row(ConsoleSession)) as cursor,
    ):
        await cursor.execute(
            "SELECT * FROM mnemotrace.issue_console_session(%s, %s, %s)",
            (uuid4().hex, sha256(token.encode("ascii")).digest(), key_hash),
        )
        session = await cursor.fetchone()
        if session is None:
            return None
        if (previous_hash := _token_digest(previous_token)) is not None:
            await conn.execute(
                "DELETE FROM mnemotrace.console_sessions WHERE token_hash = %s",
                (previous_hash,),
            )
        await conn.execute("""
            DELETE FROM mnemotrace.console_sessions
            WHERE console_session_id IN (
                SELECT console_session_id FROM mnemotrace.console_sessions
                WHERE expires_at <= statement_timestamp()
                ORDER BY expires_at, console_session_id
                LIMIT 100 FOR UPDATE SKIP LOCKED
            )
            """)
    return IssuedConsoleSession(session, token)


async def read_console_session(
    pool: ConnectionPool, token: str | None
) -> ConsoleSession | None:
    """查询未过期且签发密钥仍有效的会话及当前默认空间。"""
    if (digest := _token_digest(token)) is None:
        return None
    async with (
        pool.connection() as conn,
        conn.cursor(row_factory=class_row(ConsoleSession)) as cursor,
    ):
        await cursor.execute(
            "SELECT * FROM mnemotrace.read_console_session(%s)",
            (digest,),
        )
        return await cursor.fetchone()


async def delete_console_session(pool: ConnectionPool, token: str | None) -> None:
    """按收到的 Cookie 撤销会话，重复撤销安全。"""
    if (digest := _token_digest(token)) is not None:
        async with pool.connection() as conn:
            await conn.execute(
                "DELETE FROM mnemotrace.console_sessions WHERE token_hash = %s",
                (digest,),
            )

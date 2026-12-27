"""签发和验证与账号绑定的高熵 API key。"""

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from secrets import choice
from string import ascii_letters, digits
from uuid import uuid4

from psycopg import AsyncConnection, Connection
from psycopg.rows import TupleRow, class_row
from psycopg_pool import AsyncConnectionPool

from ...domain.space import Space
from ...runtime_settings import read_default_space_timezone
from ..runtime import SystemClock, UuidGenerator
from .rows import INSERT_SPACE, space_insert_values

DEFAULT_OWNER_ID = "owner"
_TOKEN_PREFIX = "mnemo_"
_TOKEN_ALPHABET = ascii_letters + digits
_TOKEN_RANDOM_LENGTH = 32
_TOKEN = re.compile(rf"{_TOKEN_PREFIX}[{_TOKEN_ALPHABET}]{{{_TOKEN_RANDOM_LENGTH}}}")


@dataclass(frozen=True)
class ApiKeyInfo:
    """可列出的凭据元数据。"""

    key_id: str
    created_at: datetime
    revoked_at: datetime | None


@dataclass(frozen=True)
class IssuedApiKey:
    """新凭据及仅在签发时提供的明文。"""

    info: ApiKeyInfo
    owner_id: str
    default_space_id: str
    token: str = field(repr=False)


def api_key_digest(token: str) -> bytes | None:
    """校验 API Key 格式并返回可用于查询的摘要。"""
    if _TOKEN.fullmatch(token) is None:
        return None
    return sha256(token.encode("ascii")).digest()


async def authenticate(
    pool: AsyncConnectionPool[AsyncConnection[TupleRow]], token: str
) -> str | None:
    """验证凭据并返回服务端记录的账号，凭据不可用时返回 None。"""
    if (digest := api_key_digest(token)) is None:
        return None
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """
            SELECT owner_id FROM mnemotrace.api_keys
            WHERE secret_hash = %s AND revoked_at IS NULL
            """,
            (digest,),
        )
        row = await cursor.fetchone()
    return str(row[0]) if row is not None else None


def issue_key(conn: Connection[TupleRow], owner_id: str) -> IssuedApiKey:
    """为账号签发 key，在同一事务内初始化首次签发所需的账号和空间。"""
    space_id = UuidGenerator().new_space_id()
    with conn.transaction():
        inserted = conn.execute(
            """
            INSERT INTO mnemotrace.accounts (owner_id, default_space_id)
            VALUES (%s, %s) ON CONFLICT (owner_id) DO NOTHING
            """,
            (owner_id, space_id.value),
        ).rowcount
        if inserted:
            space = Space(
                space_id,
                owner_id,
                "default",
                SystemClock().now(),
                timezone=read_default_space_timezone(os.environ),
            )
            conn.execute(INSERT_SPACE, space_insert_values(space))
        # READ COMMITTED 下新语句能读取刚结束的并发首签事务。
        row = conn.execute(
            "SELECT default_space_id FROM mnemotrace.accounts WHERE owner_id = %s",
            (owner_id,),
        ).fetchone()
        assert row is not None
        return _insert_key(conn, owner_id, str(row[0]))


def _insert_key(
    conn: Connection[TupleRow], owner_id: str, default_space_id: str
) -> IssuedApiKey:
    key_id = uuid4().hex
    random_part = "".join(choice(_TOKEN_ALPHABET) for _ in range(_TOKEN_RANDOM_LENGTH))
    token = _TOKEN_PREFIX + random_part
    with conn.cursor(row_factory=class_row(ApiKeyInfo)) as cursor:
        cursor.execute(
            """
            INSERT INTO mnemotrace.api_keys (key_id, owner_id, secret_hash)
            VALUES (%s, %s, %s)
            RETURNING key_id, created_at, revoked_at
            """,
            (key_id, owner_id, sha256(token.encode("ascii")).digest()),
        )
        info = cursor.fetchone()
        assert info is not None
    return IssuedApiKey(info, owner_id, default_space_id, token)


def list_keys(conn: Connection[TupleRow], owner_id: str) -> list[ApiKeyInfo]:
    """列出指定账号的 key 元数据，包括已撤销项。"""
    with conn.cursor(row_factory=class_row(ApiKeyInfo)) as cursor:
        return cursor.execute(
            """
            SELECT key_id, created_at, revoked_at FROM mnemotrace.api_keys
            WHERE owner_id = %s ORDER BY key_id
            """,
            (owner_id,),
        ).fetchall()


def revoke_key(conn: Connection[TupleRow], owner_id: str, key_id: str) -> bool:
    """撤销本账号的指定凭据。重复调用保留首次撤销时间。"""
    cursor = conn.execute(
        """
        UPDATE mnemotrace.api_keys
        SET revoked_at = coalesce(revoked_at, statement_timestamp())
        WHERE owner_id = %s AND key_id = %s
        """,
        (owner_id, key_id),
    )
    return cursor.rowcount == 1

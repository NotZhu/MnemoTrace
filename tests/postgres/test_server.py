"""在真实 PostgreSQL 上验证 HTTP、凭据和空间隔离。"""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
from secrets import token_urlsafe
from time import monotonic, sleep
from types import TracebackType
from typing import LiteralString
from uuid import uuid4

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient
from psycopg import AsyncConnection, AsyncTransaction
from psycopg.rows import TupleRow

from mnemotrace.adapters.postgres import migrate
from mnemotrace.adapters.postgres.identity import (
    DEFAULT_OWNER_ID,
    IssuedApiKey,
    issue_key,
    revoke_key,
)
from mnemotrace.adapters.postgres.storage import PostgresStorage
from mnemotrace.admin import main as admin_main
from mnemotrace.domain.ids import SpaceId
from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.app import create_app
from mnemotrace.server.settings import Settings

from .conftest import DatabaseFactory, PgDatabase
from .sample import run

pytestmark = pytest.mark.postgres


@asynccontextmanager
async def _http(dsn: str) -> AsyncIterator[AsyncClient]:
    app = create_app(Settings(RuntimeSettings(dsn), max_body_bytes=128))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


def test_server_space_and_session_isolation(database: PgDatabase) -> None:
    """验证分页、空间归属、会话归属及撤销后的访问。"""
    owner = uuid4().hex
    other_owner = uuid4().hex
    with psycopg.connect(database.admin) as conn:
        first_key = issue_key(conn, owner)
        other_key = issue_key(conn, other_owner)
        rotated_key = issue_key(conn, owner)

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {first_key.token}"}
        other = {"Authorization": f"Bearer {other_key.token}"}
        rotated = {"Authorization": f"Bearer {rotated_key.token}"}
        async with _http(database.runtime) as client:
            assert (await client.get("/readyz")).status_code == 200
            suffix = "A" if first_key.token[-1] != "A" else "B"
            tampered = {"Authorization": f"Bearer {first_key.token[:-1]}{suffix}"}
            assert (await client.get("/v1/spaces", headers=tampered)).status_code == 401
            assert (await client.get("/v1/me", headers=tampered)).status_code == 401
            for credentials, issued in (
                (headers, first_key),
                (rotated, rotated_key),
                (other, other_key),
            ):
                account = await client.get("/v1/me", headers=credentials)
                assert account.status_code == 200
                assert account.headers["cache-control"] == "no-store"
                assert account.json() == {
                    "owner_id": issued.owner_id,
                    "default_space_id": issued.default_space_id,
                }
            response = await client.post(
                "/v1/spaces", headers=headers, json={"name": "  研究  "}
            )
            assert response.status_code == 201, response.text
            first = response.headers["location"]
            body = response.json()
            assert body["name"] == "研究"
            assert set(body) == {
                "space_id",
                "created_at",
                "name",
                "timezone",
                "memory_decay",
                "profile_auto_refresh",
                "session_summary_enabled",
                "mcp_enabled_tools",
                "mcp_instructions",
            }
            assert body["created_at"].endswith("Z")
            assert body["memory_decay"] is False
            assert body["profile_auto_refresh"] is False
            assert body["session_summary_enabled"] is False
            assert body["mcp_enabled_tools"] is None
            assert body["mcp_instructions"] is None
            second = await client.post(
                "/v1/spaces", headers=headers, json={"name": "学习"}
            )
            assert second.status_code == 201

            expected = sorted(
                (
                    first_key.default_space_id,
                    body["space_id"],
                    second.json()["space_id"],
                )
            )
            params: dict[str, str | int] = {"limit": 1}
            for index, space_id in enumerate(expected):
                response = await client.get(
                    "/v1/spaces", params=params, headers=headers
                )
                page = response.json()
                assert [item["space_id"] for item in page["items"]] == [space_id]
                if index + 1 == len(expected):
                    assert page["next_cursor"] is None
                else:
                    assert page["next_cursor"]
                    params["cursor"] = page["next_cursor"]
            assert [
                item["space_id"]
                for item in (await client.get("/v1/spaces", headers=other)).json()[
                    "items"
                ]
            ] == [other_key.default_space_id]

            created = await client.post(first + "/sessions", headers=headers)
            assert created.status_code == 201, created.text
            session_path = created.headers["location"]
            session_id = created.json()["session_id"]
            assert created.json()["created_at"].endswith("Z")
            assert (
                await client.get(session_path, headers=headers)
            ).json() == created.json()
            latest = await client.post(first + "/sessions", headers=headers)
            assert latest.status_code == 201
            sessions = sorted(
                (created.json(), latest.json()),
                key=lambda item: (
                    -datetime.fromisoformat(item["created_at"]).timestamp(),
                    item["session_id"],
                ),
            )
            page = await client.get(
                first + "/sessions", headers=headers, params={"limit": 1}
            )
            cursor = page.json()["next_cursor"]
            assert page.json()["items"] == sessions[:1]
            next_page = await client.get(
                first + "/sessions", headers=headers, params={"cursor": cursor}
            )
            assert next_page.json()["items"] == sessions[1:]
            assert next_page.json()["next_cursor"] is None
            mismatch = await client.get(
                second.headers["location"] + "/sessions",
                headers=headers,
                params={"cursor": cursor},
            )
            assert mismatch.status_code == 422
            assert mismatch.json()["code"] == "invalid_cursor"
            wrong_space = second.headers["location"] + f"/sessions/{session_id}"
            assert (await client.get(wrong_space, headers=headers)).json()["code"] == (
                "session_not_found"
            )

            for path in (first, first + "/sessions", session_path):
                response = await client.get(path, headers=other)
                assert response.status_code == 404
                assert response.json()["code"] == "space_not_found"
            assert (
                await client.post(first + "/sessions", headers=other)
            ).status_code == 404
            response = await client.patch(first, headers=other, json={"name": "越权"})
            assert response.status_code == 404
            response = await client.patch(
                first, headers=other, json={"session_summary_enabled": True}
            )
            assert response.json()["code"] == "space_not_found"
            for invalid in (None, "true", 1):
                response = await client.patch(
                    first, headers=headers, json={"session_summary_enabled": invalid}
                )
                assert response.status_code == 422
                assert (
                    response.json()["errors"][0]["path"] == "/session_summary_enabled"
                )
            response = await client.patch(
                first, headers=headers, json={"session_summary_enabled": True}
            )
            assert (
                response.status_code == 200
                and response.json()["session_summary_enabled"] is True
            )
            response = await client.patch(first, headers=headers, json={"name": "改名"})
            assert response.json()["name"] == "改名"
            assert response.json()["session_summary_enabled"] is True
            assert (await client.get(first, headers=headers)).json() == response.json()
            listed = {
                item["space_id"]: item["session_summary_enabled"]
                for item in (await client.get("/v1/spaces", headers=headers)).json()[
                    "items"
                ]
            }
            assert listed == {
                body["space_id"]: True,
                second.json()["space_id"]: False,
                first_key.default_space_id: False,
            }

            with psycopg.connect(database.admin) as conn:
                assert revoke_key(conn, owner, first_key.info.key_id)
            assert (await client.get(first, headers=headers)).status_code == 401
            assert (await client.get("/v1/me", headers=headers)).status_code == 401
            assert (await client.get("/v1/me", headers=rotated)).json() == {
                "owner_id": owner,
                "default_space_id": first_key.default_space_id,
            }
            assert (await client.get(first, headers=rotated)).status_code == 200

    run(exercise())


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_session_pages_order_by_creation_time_and_id(
    database: PgDatabase, limit: int
) -> None:
    """不同创建时间按降序分页，同一时刻按会话标识排序。"""
    owner, space_id = uuid4().hex, uuid4().hex
    with psycopg.connect(database.admin) as conn:
        key = issue_key(conn, owner)
        conn.execute(
            """
            INSERT INTO mnemotrace.spaces (space_id, owner_id, timezone, name, created_at)
            VALUES (%s, %s, 'UTC', 'sessions', 1)
            """,
            (space_id, owner),
        )
        conn.execute(
            """
            INSERT INTO mnemotrace.sessions (space_id, session_id, created_at)
            VALUES (%s, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '2024-01-01T00:00:00Z'),
                (%s, 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', '2024-01-01T00:00:00Z'),
                (%s, 'cccccccccccccccccccccccccccccccc', '2025-01-01T00:00:00Z'),
                (%s, 'dddddddddddddddddddddddddddddddd', '2025-01-01T00:00:00Z'),
                (%s, 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee', '2025-01-01T00:00:00.000001Z')
            """,
            (space_id,) * 5,
        )

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {key.token}"}
        path = f"/v1/spaces/{space_id}/sessions"
        params: dict[str, str | int] = {"limit": limit}
        expected = [
            {
                "session_id": session_id,
                "created_at": created_at,
                "preview": None,
                "message_count": 0,
                "fact_count": 0,
            }
            for session_id, created_at in (
                ("e" * 32, "2025-01-01T00:00:00.000001Z"),
                ("c" * 32, "2025-01-01T00:00:00Z"),
                ("d" * 32, "2025-01-01T00:00:00Z"),
                ("a" * 32, "2024-01-01T00:00:00Z"),
                ("b" * 32, "2024-01-01T00:00:00Z"),
            )
        ]
        async with _http(database.runtime) as client:
            for start in range(0, len(expected), limit):
                response = await client.get(path, headers=headers, params=params)
                assert response.status_code == 200, response.text
                page = response.json()
                assert page["items"] == expected[start : start + limit]
                if start + limit >= len(expected):
                    assert page["next_cursor"] is None
                else:
                    assert page["next_cursor"]
                    params["cursor"] = page["next_cursor"]
            detail = await client.get(
                f"{path}/{expected[-2]['session_id']}", headers=headers
            )
            assert detail.json() == expected[-2]

    run(exercise())


def test_server_rejects_invalid_and_streamed_oversize_body(
    database: PgDatabase,
) -> None:
    """拒绝越界字段、无效游标和没有声明长度的过大请求。"""
    with psycopg.connect(database.admin) as conn:
        key = issue_key(conn, uuid4().hex)

    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"name":"'
        yield b"x" * 128
        yield b'"}'

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {key.token}"}
        async with _http(database.runtime) as client:
            for body in (
                {"name": "  "},
                {"name": "\x1c"},
                {"name": "x\x00"},
                {"name": "x", "owner_id": "y"},
            ):
                response = await client.post("/v1/spaces", headers=headers, json=body)
                assert response.status_code == 422
            response = await client.get(
                "/v1/spaces", headers=headers, params={"cursor": "\x00"}
            )
            assert response.status_code == 422
            response = await client.post(
                "/v1/spaces",
                headers={**headers, "Content-Type": "application/json"},
                content=chunks(),
            )
            assert response.status_code == 413, response.text
            assert response.json()["code"] == "request_too_large"
            spaces = await client.get("/v1/spaces", headers=headers)
            assert [item["space_id"] for item in spaces.json()["items"]] == [
                key.default_space_id
            ]

    run(exercise())


def test_create_space_reports_lost_commit_acknowledgement(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """创建空间已提交但确认丢失时，返回结果未知并允许核对已有空间。"""
    with psycopg.connect(database.admin) as conn:
        key = issue_key(conn, uuid4().hex)
    original_exit = AsyncTransaction.__aexit__

    async def lose_acknowledgement(
        transaction: AsyncTransaction,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        result = await original_exit(transaction, exc_type, exc_value, traceback)
        if transaction.status is transaction.Status.COMMITTED:
            raise psycopg.errors.ConnectionFailure("合成提交确认丢失")
        return result

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {key.token}"}
        async with _http(database.runtime) as client:
            with monkeypatch.context() as fault:
                fault.setattr(AsyncTransaction, "__aexit__", lose_acknowledgement)
                response = await client.post(
                    "/v1/spaces", headers=headers, json={"name": "已提交空间"}
                )
            assert response.status_code == 503
            assert response.json()["code"] == "commit_outcome_unknown"
            spaces = await client.get("/v1/spaces", headers=headers)
            assert spaces.status_code == 200
            assert {space["name"] for space in spaces.json()["items"]} == {
                "default",
                "已提交空间",
            }

    run(exercise())


def test_create_session_enforces_streamed_body_limit(database: PgDatabase) -> None:
    """不声明正文长度的超限请求不能创建会话。"""
    with psycopg.connect(database.admin) as conn:
        key = issue_key(conn, uuid4().hex)

    async def chunks() -> AsyncIterator[bytes]:
        yield b"x" * 80
        yield b"y" * 64

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {key.token}"}
        async with _http(database.runtime) as client:
            space = await client.post(
                "/v1/spaces", headers=headers, json={"name": "研究"}
            )
            assert space.status_code == 201
            path = space.headers["location"] + "/sessions"
            response = await client.post(path, headers=headers, content=chunks())
            assert "content-length" not in response.request.headers
            assert response.status_code == 413
            assert response.json()["code"] == "request_too_large"
            assert (await client.get(path, headers=headers)).json()["items"] == []
            allowed = await client.post(path, headers=headers, content=b"{}")
            assert allowed.status_code == 201

    run(exercise())


def test_admin_key_lifecycle(
    database: PgDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """管理命令只在签发时输出明文，撤销按账号限定。"""
    monkeypatch.setenv("MNEMOTRACE_POSTGRES_DSN", database.key_admin)
    owner_id = f" {uuid4().hex * 4} "
    owner = ["--owner-id", owner_id]
    assert admin_main(["issue", *owner]) == 0
    issued = json.loads(capsys.readouterr().out)
    valid_format = re.fullmatch(r"mnemo_[A-Za-z0-9]{32}", issued["token"]) is not None
    assert valid_format
    assert issued["owner_id"] == owner_id
    space_id = issued["default_space_id"]
    key_id = issued["key_id"]

    async def verify_space_access() -> None:
        async with _http(database.runtime) as client:
            path = f"/v1/spaces/{space_id}"
            headers = {"Authorization": f"Bearer {issued['token']}"}
            response = await client.get(path, headers=headers)
            assert response.status_code == 200
            assert response.json()["space_id"] == space_id
            assert response.json()["name"] == "default"

            assert admin_main(["list", *owner]) == 0
            assert json.loads(capsys.readouterr().out) == [
                {
                    "key_id": key_id,
                    "created_at": issued["created_at"],
                    "revoked_at": None,
                }
            ]
            assert admin_main(["revoke", "--owner-id", "another-owner", key_id]) == 1
            capsys.readouterr()
            assert admin_main(["revoke", *owner, key_id]) == 0
            assert json.loads(capsys.readouterr().out) == {
                "key_id": key_id,
                "revoked": True,
            }
            assert admin_main(["list", *owner]) == 0
            assert json.loads(capsys.readouterr().out)[0]["revoked_at"] is not None

            response = await client.get(path, headers=headers)
            assert (response.status_code, response.json()["code"]) == (
                401,
                "invalid_api_key",
            )

    run(verify_space_access())
    with psycopg.connect(database.admin) as conn:
        row = conn.execute(
            "SELECT secret_hash FROM mnemotrace.api_keys WHERE key_id = %s",
            (key_id,),
        ).fetchone()
        digest = sha256(issued["token"].encode("ascii")).digest()
        assert row == (digest,)
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(
                """
                INSERT INTO mnemotrace.api_keys (key_id, owner_id, secret_hash)
                VALUES (%s, %s, %s)
                """,
                (uuid4().hex, owner_id, digest),
            )
    with (
        psycopg.connect(database.runtime) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT key_id FROM mnemotrace.api_keys")
    with (
        psycopg.connect(database.runtime) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("UPDATE mnemotrace.api_keys SET revoked_at = NULL")
    with (
        psycopg.connect(database.runtime) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        issue_key(conn, owner_id)
    with (
        psycopg.connect(database.key_admin) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT secret_hash FROM mnemotrace.api_keys")


def test_pgroonga_command_is_restricted_to_database_administration(
    database: PgDatabase,
) -> None:
    """运行与密钥管理账号都不能绕过表权限直接访问索引。"""
    for dsn in (database.runtime, database.key_admin):
        with psycopg.connect(dsn) as conn:
            assert conn.execute("""
                SELECT has_function_privilege('public.pgroonga_command(text)', 'EXECUTE'),
                       has_function_privilege('public.pgroonga_command(text,text[])', 'EXECUTE')
                """).fetchone() == (False, False)


@pytest.mark.parametrize(
    "token_template",
    [
        "mtn_{key_id}.{random}",
        "mnemo_{random}",
        "a" * 32,
        "mnemo" + "a" * 32,
        "mnemo_" + "a" * 31,
        "mnemo_" + "a" * 33,
        "mnemo_" + "a" * 31 + "_",
    ],
    ids=[
        "legacy-80",
        "legacy-49",
        "no-prefix",
        "no-separator",
        "short",
        "long",
        "underscore-in-suffix",
    ],
)
def test_server_rejects_invalid_api_key_format_with_matching_digest(
    database: PgDatabase,
    token_template: str,
) -> None:
    key_id = uuid4().hex
    token = token_template.format(key_id=key_id, random=token_urlsafe(32))
    with psycopg.connect(database.key_admin) as conn:
        conn.execute(
            """
            INSERT INTO mnemotrace.api_keys (key_id, owner_id, secret_hash)
            VALUES (%s, %s, %s)
            """,
            (key_id, DEFAULT_OWNER_ID, sha256(token.encode("ascii")).digest()),
        )

    async def verify() -> None:
        async with _http(database.runtime) as client:
            response = await client.get(
                "/v1/spaces", headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code == 401
            assert response.json()["code"] == "invalid_api_key"

    run(verify())


def test_first_issue_rolls_back_if_default_space_cannot_be_created(
    isolated_database: PgDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """首签创建空间失败时，账号、空间和 Key 一起回滚。"""
    monkeypatch.setenv("MNEMOTRACE_POSTGRES_DSN", isolated_database.key_admin)
    with psycopg.connect(isolated_database.admin) as conn:
        conn.execute("""
            ALTER TABLE mnemotrace.spaces
            ADD CONSTRAINT reject_default_space CHECK (name <> 'default')
            """)
    assert admin_main(["issue"]) == 1
    failed = capsys.readouterr()
    assert failed.out == "" and "23514" in failed.err
    with psycopg.connect(isolated_database.admin) as conn:
        assert conn.execute("""
            SELECT (SELECT count(*) FROM mnemotrace.accounts),
                   (SELECT count(*) FROM mnemotrace.spaces),
                   (SELECT count(*) FROM mnemotrace.api_keys)
            """).fetchone() == (0, 0, 0)
        conn.execute(
            "ALTER TABLE mnemotrace.spaces DROP CONSTRAINT reject_default_space"
        )
    assert admin_main(["issue"]) == 0
    assert json.loads(capsys.readouterr().out)["owner_id"] == DEFAULT_OWNER_ID


@pytest.mark.parametrize("owner_id", [DEFAULT_OWNER_ID, "new-account"])
def test_concurrent_first_issue_creates_one_default_space(
    isolated_database: PgDatabase, owner_id: str
) -> None:
    """两个首签都成功，第二个事务等待第一个提交并复用默认空间。"""
    waiter_name = "mnemo-first-issue-waiter"

    def issue_second() -> IssuedApiKey:
        with psycopg.connect(
            isolated_database.key_admin, application_name=waiter_name
        ) as conn:
            return issue_key(conn, owner_id)

    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        psycopg.connect(isolated_database.admin, autocommit=True) as observer,
    ):
        with (
            psycopg.connect(isolated_database.key_admin) as holder,
            holder.transaction(),
        ):
            first = issue_key(holder, owner_id)
            pending = executor.submit(issue_second)
            deadline = monotonic() + 10
            while monotonic() < deadline:
                waiting = observer.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_stat_activity
                        WHERE datname = current_database() AND application_name = %s
                          AND wait_event_type = 'Lock'
                          AND %s = ANY(pg_blocking_pids(pid))
                    )
                    """,
                    (waiter_name, holder.info.backend_pid),
                ).fetchone()
                if waiting == (True,):
                    break
                assert not pending.done(), "并发首签须等待账号初始化事务提交"
                sleep(0.01)
            else:
                pytest.fail("未观察到并发首签等待账号初始化事务")
        second = pending.result(timeout=10)
        assert first.owner_id == second.owner_id == owner_id
        assert first.default_space_id == second.default_space_id
        assert first.info.key_id != second.info.key_id
        assert observer.execute("""
            SELECT a.owner_id, s.space_id, s.name FROM mnemotrace.accounts a
            JOIN mnemotrace.spaces s USING (owner_id)
            """).fetchall() == [(owner_id, first.default_space_id, "default")]
        assert observer.execute(
            "SELECT count(*) FROM mnemotrace.api_keys WHERE owner_id = %s",
            (owner_id,),
        ).fetchone() == (2,)


def test_default_space_account_isolation_and_deletion_order(
    database: PgDatabase,
) -> None:
    """Key 共用默认空间，删除时依创建时间和 ID 接替，清空时保留设置。"""
    owner_id = uuid4().hex
    prefix = uuid4().hex[:31]
    later, earliest, tied, selected = (f"{prefix}{n}" for n in range(4))
    with psycopg.connect(database.key_admin) as conn:
        key = issue_key(conn, owner_id)
        second_key = issue_key(conn, owner_id)
        foreign_key = issue_key(conn, uuid4().hex)
    with psycopg.connect(database.admin) as conn:
        conn.execute(
            """
            INSERT INTO mnemotrace.spaces (space_id, owner_id, timezone, name, created_at)
            VALUES (%s, %s, 'UTC', 'tie', 1), (%s, %s, 'UTC', 'early', 1),
                   (%s, %s, 'UTC', 'later', 2), (%s, %s, 'UTC', 'selected', 3)
            """,
            (tied, owner_id, earliest, owner_id, later, owner_id, selected, owner_id),
        )
    with (
        pytest.raises(psycopg.errors.ForeignKeyViolation),
        psycopg.connect(database.admin) as conn,
    ):
        conn.execute(
            "UPDATE mnemotrace.accounts SET default_space_id = %s WHERE owner_id = %s",
            (foreign_key.default_space_id, owner_id),
        )
    with (
        pytest.raises(psycopg.errors.ForeignKeyViolation),
        psycopg.connect(database.admin) as conn,
    ):
        conn.execute(
            "DELETE FROM mnemotrace.spaces WHERE space_id = %s",
            (foreign_key.default_space_id,),
        )

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {key.token}"}
        second = {"Authorization": f"Bearer {second_key.token}"}
        async with _http(database.runtime) as client:
            assert (
                await client.patch("/v1/me", json={"default_space_id": selected})
            ).status_code == 401
            for invalid in (
                {},
                {"default_space_id": None},
                {"default_space_id": selected, "owner_id": owner_id},
            ):
                response = await client.patch("/v1/me", headers=headers, json=invalid)
                assert response.status_code == 422
            for inaccessible in (uuid4().hex, foreign_key.default_space_id):
                response = await client.patch(
                    "/v1/me", headers=headers, json={"default_space_id": inaccessible}
                )
                assert (response.status_code, response.json()["code"]) == (
                    404,
                    "space_not_found",
                )
            response = await client.patch(
                "/v1/me", headers=headers, json={"default_space_id": selected}
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {
                "owner_id": owner_id,
                "default_space_id": selected,
            }
            assert (
                await client.get("/v1/me", headers=second)
            ).json() == response.json()
            with psycopg.connect(database.key_admin) as conn:
                assert issue_key(conn, owner_id).default_space_id == selected

            assert (
                await client.delete(f"/v1/spaces/{selected}", headers=headers)
            ).status_code == 204
            assert (await client.get("/v1/me", headers=second)).json()[
                "default_space_id"
            ] == earliest
            path = f"/v1/spaces/{earliest}"
            assert (
                await client.post(path + "/sessions", headers=headers)
            ).status_code == 201
            response = await client.post(
                path + "/purge", headers={**headers, "Idempotency-Key": uuid4().hex}
            )
            assert response.status_code == 204
            assert (await client.get(path + "/sessions", headers=headers)).json()[
                "items"
            ] == []
            assert (await client.get("/v1/me", headers=second)).json()[
                "default_space_id"
            ] == earliest
            for space_id in (key.default_space_id, later, earliest):
                assert (
                    await client.delete(f"/v1/spaces/{space_id}", headers=headers)
                ).status_code == 204
            assert (await client.get("/v1/me", headers=second)).json()[
                "default_space_id"
            ] == tied
            response = await client.delete(f"/v1/spaces/{tied}", headers=headers)
            assert (response.status_code, response.json()["code"]) == (
                409,
                "last_space_required",
            )

    run(exercise())


def test_concurrent_space_deletions_keep_one_default(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个删除请求都到达加锁点，只允许一个提交。"""
    with psycopg.connect(database.key_admin) as conn:
        key = issue_key(conn, uuid4().hex)
    original = PostgresStorage._account_default

    async def exercise() -> None:
        both_deleting = asyncio.Barrier(2)

        async def wait_for_both(
            storage: PostgresStorage, conn: AsyncConnection[TupleRow], *, lock: bool
        ) -> SpaceId:
            if lock:
                await asyncio.wait_for(both_deleting.wait(), timeout=5)
            return await original(storage, conn, lock=lock)

        headers = {"Authorization": f"Bearer {key.token}"}
        async with _http(database.runtime) as client:
            created = await client.post(
                "/v1/spaces", headers=headers, json={"name": "second"}
            )
            assert created.status_code == 201
            with monkeypatch.context() as deleting:
                deleting.setattr(PostgresStorage, "_account_default", wait_for_both)
                deleted = await asyncio.gather(
                    client.delete(
                        f"/v1/spaces/{key.default_space_id}", headers=headers
                    ),
                    client.delete(created.headers["location"], headers=headers),
                )
            assert sorted(item.status_code for item in deleted) == [204, 409]
            assert (
                next(item for item in deleted if item.status_code == 409).json()["code"]
                == "last_space_required"
            )
            account = (await client.get("/v1/me", headers=headers)).json()
            spaces = (await client.get("/v1/spaces", headers=headers)).json()["items"]
            assert [space["space_id"] for space in spaces] == [
                account["default_space_id"]
            ]

    run(exercise())


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE mnemotrace.spaces ADD COLUMN restricted text",
        "UPDATE mnemotrace.schema_migrations SET checksum = 'changed'",
    ],
)
def test_runtime_cannot_modify_schema_or_migration_ledger(
    database: PgDatabase, statement: LiteralString
) -> None:
    """自管分权的运行角色不能执行迁移或改写迁移账本。"""
    with (
        psycopg.connect(database.runtime) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute(statement)


@pytest.mark.parametrize(
    ("remove_prerequisite", "prerequisite_error"),
    [
        ("DROP SCHEMA mnemotrace", "请先初始化 mnemotrace schema"),
        ("DROP EXTENSION vector", "请先在 public schema 安装 vector 扩展"),
        ("DROP EXTENSION btree_gist", "请先在 public schema 安装 btree_gist 扩展"),
    ],
)
def test_readiness_requires_explicit_migration(
    database_factory: DatabaseFactory,
    remove_prerequisite: LiteralString,
    prerequisite_error: str,
) -> None:
    """缺少初始化或迁移时拒绝就绪，准备好数据库后才能迁移。"""
    pending = tuple(migrate.migration_checksums())

    async def exercise(dsn: str) -> None:
        async with _http(dsn) as client:
            assert (await client.get("/livez")).status_code == 200
            response = await client.get("/readyz")
            assert response.status_code == 503
            assert response.json()["code"] == "database_not_ready"
            with psycopg.connect(dsn) as conn:
                conn.execute(remove_prerequisite)
            with pytest.raises(migrate.MigrationError, match=prerequisite_error):
                migrate.apply_migrations(dsn)
            assert (await client.get("/readyz")).status_code == 503
            with psycopg.connect(dsn) as conn:
                conn.execute("CREATE SCHEMA IF NOT EXISTS mnemotrace")
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
                conn.execute(
                    "CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public"
                )
            assert migrate.apply_migrations(dsn) == pending
            assert (await client.get("/readyz")).status_code == 200
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE mnemotrace.schema_migrations SET checksum = %s WHERE version = %s",
                    ("synthetic-mismatch", pending[0]),
                )
            response = await client.get("/readyz")
            assert response.status_code == 503
            assert response.json()["code"] == "database_not_ready"

    with database_factory() as dsn:
        run(exercise(dsn))


def test_space_timezone_is_fixed_at_creation(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次发放密钥与显式创建都固定时区，重发、更新和配置变化不改写。"""
    owner = uuid4().hex
    monkeypatch.setenv("MNEMOTRACE_DEFAULT_SPACE_TIMEZONE", "Asia/Shanghai")
    with psycopg.connect(database.key_admin) as conn:
        first = issue_key(conn, owner)
        monkeypatch.setenv("MNEMOTRACE_DEFAULT_SPACE_TIMEZONE", "Invalid/Zone")
        again = issue_key(conn, owner)
        assert first.default_space_id == again.default_space_id

    async def exercise() -> None:
        headers = {"Authorization": f"Bearer {again.token}"}
        async with _http(database.runtime) as client:
            original = await client.get(
                f"/v1/spaces/{first.default_space_id}", headers=headers
            )
            assert original.json()["timezone"] == "Asia/Shanghai"
            for zone in ("", "Invalid/Zone", None, 42):
                response = await client.post(
                    "/v1/spaces",
                    headers=headers,
                    json={"name": "合成空间", "timezone": zone},
                )
                assert response.status_code == 422
            saved = await client.post(
                "/v1/spaces",
                headers=headers,
                json={"name": "合成空间", "timezone": "America/New_York"},
            )
            assert saved.json()["timezone"] == "America/New_York"
            path = saved.headers["location"]
            assert (
                await client.patch(path, headers=headers, json={"timezone": "UTC"})
            ).status_code == 422
            assert (await client.get(path, headers=headers)).json()[
                "timezone"
            ] == "America/New_York"

    run(exercise())

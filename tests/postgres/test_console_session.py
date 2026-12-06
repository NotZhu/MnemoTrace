"""在真实数据库和分权角色下验证控制台会话的 HTTP 契约。"""

from datetime import UTC, datetime
from hashlib import sha256

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient

from mnemotrace.adapters.postgres.identity import issue_key, revoke_key
from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.app import create_app
from mnemotrace.server.auth import CONSOLE_SESSION_HEADER
from mnemotrace.server.settings import Settings

from .conftest import PgDatabase
from .sample import run

pytestmark = pytest.mark.postgres
_SESSION = "/v1/console/session"


@pytest.mark.parametrize("origin", ["https://console.example", "http://127.0.0.1:5173"])
def test_console_session_lifecycle(database: PgDatabase, origin: str) -> None:
    """恢复及退出会话，校验来源、空间隔离和密钥撤销。"""
    with psycopg.connect(database.key_admin) as conn:
        a = issue_key(conn, "console-a")
        b = issue_key(conn, "console-b")
        assert conn.execute("""
            SELECT has_function_privilege(
                'mnemotrace.issue_console_session(text,bytea,bytea)', 'EXECUTE'
            )
            """).fetchone() == (False,)
    with psycopg.connect(database.runtime) as conn:
        assert conn.execute("""
            SELECT has_column_privilege(
                'mnemotrace.console_sessions', 'api_key_id', 'SELECT'
            )
            """).fetchone() == (False,)

    async def exercise() -> None:
        app = create_app(
            Settings(RuntimeSettings(database.runtime), console_origin=origin)
        )
        transport = ASGITransport(app=app)
        secure = origin.startswith("https:")
        cookie = (
            "__Host-mnemotrace_console_session"
            if secure
            else "mnemotrace_console_session"
        )
        origin_header = {"Origin": origin}
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=transport, base_url=origin) as client,
        ):
            assert (await client.get(_SESSION)).status_code == 401
            bearer = {"Authorization": f"Bearer {a.token}"}
            for source in ({}, {"Origin": "null"}, {"Origin": "https://other.example"}):
                denied = await client.post(_SESSION, headers=bearer | source)
                assert (denied.status_code, denied.json()["code"]) == (
                    403,
                    "invalid_console_origin",
                )
                assert denied.headers["cache-control"] == "no-store"
            invalid = await client.post(
                _SESSION, headers=origin_header | {"Authorization": "Bearer invalid"}
            )
            assert (invalid.status_code, invalid.json()["code"]) == (
                401,
                "invalid_api_key",
            )
            logged_in = await client.post(_SESSION, headers=origin_header | bearer)
            assert logged_in.status_code == 200, logged_in.json()
            assert logged_in.headers["cache-control"] == "no-store"
            attributes = logged_in.headers["set-cookie"].lower()
            assert all(
                item in attributes for item in ("httponly", "samesite=lax", "path=/")
            )
            assert ("; secure" in attributes) == secure
            assert all(
                item not in attributes for item in ("max-age", "expires", "domain")
            )
            token = client.cookies[cookie]
            session = logged_in.json()
            old_page = {CONSOLE_SESSION_HEADER: session["console_session_id"]}
            assert session["owner_id"] == "console-a"
            assert session["default_space_id"] == a.default_space_id
            with psycopg.connect(database.admin) as conn:
                row = conn.execute(
                    """
                    SELECT token_hash, expires_at
                    FROM mnemotrace.console_sessions WHERE console_session_id = %s
                    """,
                    (session["console_session_id"],),
                ).fetchone()
                assert row is not None
                assert row[0] == sha256(token.encode("ascii")).digest()
                expires_at = row[1]
            assert (await client.get(_SESSION)).json() == session
            async with AsyncClient(transport=transport, base_url=origin) as reopened:
                reopened.cookies.set(cookie, token)
                assert (await reopened.get(_SESSION)).json() == session
            with psycopg.connect(database.admin) as conn:
                assert conn.execute(
                    "SELECT expires_at FROM mnemotrace.console_sessions"
                ).fetchone() == (expires_at,)
            assert (await client.get("/v1/me", headers=old_page)).status_code == 200
            assert (
                await client.get(f"/v1/spaces/{b.default_space_id}", headers=old_page)
            ).status_code == 404
            malformed = old_page | {"Authorization": "Basic invalid"}
            assert (await client.get("/v1/me", headers=malformed)).status_code == 401

            path = "/v1/spaces"
            for source in ({}, {"Origin": "https://other.example"}):
                assert (
                    await client.post(
                        path, headers=old_page | source, json={"name": "拒绝"}
                    )
                ).status_code == 403
            assert (
                await client.post(
                    path, headers=origin_header | old_page, json={"name": "允许"}
                )
            ).status_code == 201
            rotated = await client.post(
                _SESSION, headers=origin_header | {"Authorization": f"Bearer {b.token}"}
            )
            assert rotated.status_code == 200
            new_account = rotated.json()
            new_page = {CONSOLE_SESSION_HEADER: new_account["console_session_id"]}
            refused = await client.post(
                path, headers=origin_header | old_page, json={"name": "过时"}
            )
            assert (refused.status_code, refused.json()["code"]) == (
                409,
                "console_session_changed",
            )
            assert (
                await client.request(
                    "DELETE", _SESSION, headers=origin_header | old_page
                )
            ).status_code == 409
            assert (await client.get(_SESSION)).json() == new_account

            with psycopg.connect(database.key_admin) as conn:
                assert revoke_key(conn, "console-b", b.info.key_id)
            assert (await client.get(_SESSION)).status_code == 401
            assert (await client.get(path, headers=new_page)).status_code == 401
            assert (await client.get(path, headers=bearer)).status_code == 200

            logged_in = await client.post(_SESSION, headers=origin_header | bearer)
            session_id = logged_in.json()["console_session_id"]
            with psycopg.connect(database.admin) as conn:
                conn.execute(
                    "UPDATE mnemotrace.console_sessions SET expires_at = %s",
                    (datetime(2000, 1, 1, tzinfo=UTC),),
                )
            assert (await client.get(_SESSION)).status_code == 401
            assert (
                await client.get(path, headers={CONSOLE_SESSION_HEADER: session_id})
            ).status_code == 401
            logged_in = await client.post(_SESSION, headers=origin_header | bearer)
            session_id = logged_in.json()["console_session_id"]
            with psycopg.connect(database.admin) as conn:
                assert conn.execute(
                    "SELECT console_session_id FROM mnemotrace.console_sessions"
                ).fetchall() == [(session_id,)]
            headers = {CONSOLE_SESSION_HEADER: session_id}
            assert (
                await client.request("DELETE", _SESSION, headers=headers)
            ).status_code == 403
            logout = await client.request(
                "DELETE", _SESSION, headers=origin_header | headers
            )
            assert logout.status_code == 204
            assert "Max-Age=0" in logout.headers["set-cookie"]
            assert (await client.get(_SESSION)).status_code == 401
            assert (
                await client.request("DELETE", _SESSION, headers=origin_header)
            ).status_code == 204

    run(exercise())

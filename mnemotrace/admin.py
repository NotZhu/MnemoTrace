"""在服务主机上管理账号级 API key。"""

import argparse
import json
import os
import sys

import psycopg

from .adapters.postgres.identity import (
    DEFAULT_OWNER_ID,
    ApiKeyInfo,
    issue_key,
    list_keys,
    revoke_key,
)
from .runtime_settings import read_postgres_dsn


def _key_json(info: ApiKeyInfo) -> dict[str, str | None]:
    return {
        "key_id": info.key_id,
        "created_at": info.created_at.isoformat(),
        "revoked_at": info.revoked_at.isoformat() if info.revoked_at else None,
    }


def main(argv: list[str] | None = None) -> int:
    """读取管理连接配置，执行指定的凭据操作。"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("issue", "list", "revoke"):
        operation = commands.add_parser(command)
        operation.add_argument("--owner-id", default=DEFAULT_OWNER_ID)
        if command == "revoke":
            operation.add_argument("key_id")
    args = parser.parse_args(argv)
    owner_id: str = args.owner_id
    if not owner_id.strip() or "\x00" in owner_id:
        parser.error("账号标识须非空且不能包含空字符")
    try:
        dsn = read_postgres_dsn(os.environ)
    except ValueError as exc:
        parser.error(str(exc))

    result: object
    try:
        with psycopg.connect(dsn) as conn:
            if args.command == "issue":
                conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                issued = issue_key(conn, owner_id)
                result = {
                    **_key_json(issued.info),
                    "token": issued.token,
                    "owner_id": issued.owner_id,
                    "default_space_id": issued.default_space_id,
                }
            elif args.command == "list":
                result = [_key_json(info) for info in list_keys(conn, owner_id)]
            elif args.command == "revoke":
                if not revoke_key(conn, owner_id, args.key_id):
                    print("未找到指定账号的 key", file=sys.stderr)
                    return 1
                result = {"key_id": args.key_id, "revoked": True}
            else:
                parser.error("未知子命令")
    except psycopg.Error as exc:
        print(f"凭据操作失败（SQLSTATE {exc.sqlstate}）", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

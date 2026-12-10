"""解析自托管 MCP 的部署策略与工具配置。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from typing import Literal, Self, get_args
from urllib.parse import urlsplit

from ...domain._validation import require_nonblank

McpToolName = Literal[
    "remember",
    "get_operation",
    "list_operations",
    "recall",
    "get_fact",
    "list_sessions",
    "get_session",
    "delete_fact",
    "erase_session",
]
MCP_TOOLS: frozenset[str] = frozenset(get_args(McpToolName))
McpMode = Literal["disabled", "bearer", "loopback"]


def is_loopback(host: str) -> bool:
    """验证连接或监听使用的 IP 是回环地址。"""
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _origin(value: str, *, loopback_only: bool) -> str:
    try:
        url = urlsplit(value)
        host = url.hostname
        port = url.port
        if host is not None:
            scheme = url.scheme
            authority = f"[{host}]" if ":" in host else host
            if port not in (None, 443 if scheme == "https" else 80):
                authority = f"{authority}:{port}"
            local = is_loopback(host) or host == "localhost"
            if (
                value == f"{scheme}://{authority}"
                and host.isascii()
                and not any(c.isspace() or c in "\\%\x7f" for c in host)
                and port != 0
                and (scheme == "https" or (scheme == "http" and local))
                and (not loopback_only or local)
            ):
                return authority
    except ValueError:
        pass
    raise ValueError("MNEMOTRACE_MCP_ORIGIN 须为规范的 HTTPS 或回环 HTTP origin")


@dataclass(frozen=True)
class McpSettings:
    """已校验的账号、传输和部署级工具配置。"""

    mode: McpMode = "disabled"
    owner_id: str = ""
    origin: str = ""
    host: str = ""
    token_hash: bytes | None = field(default=None, repr=False)
    enabled_tools: frozenset[str] = MCP_TOOLS

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        """从环境加载 MCP 配置，启用时缺项立即失败。"""
        mode = env.get("MNEMOTRACE_MCP_MODE", "disabled")
        if mode == "disabled":
            return cls()
        if mode != "bearer" and mode != "loopback":
            raise ValueError("MNEMOTRACE_MCP_MODE 须为 disabled、bearer 或 loopback")
        owner_id = env.get("MNEMOTRACE_MCP_OWNER_ID", "")
        require_nonblank(owner_id, "MNEMOTRACE_MCP_OWNER_ID")
        if any(ord(char) < 32 for char in owner_id):
            raise ValueError("MNEMOTRACE_MCP_OWNER_ID 不能包含 ASCII 控制字符")
        origin = env.get("MNEMOTRACE_MCP_ORIGIN", "")
        host = _origin(origin, loopback_only=mode == "loopback")
        raw_tools = env.get("MNEMOTRACE_MCP_ENABLED_TOOLS")
        tools = (
            frozenset(tool.strip() for tool in raw_tools.split(","))
            if raw_tools
            else MCP_TOOLS
        )
        if tools - MCP_TOOLS:
            raise ValueError("MNEMOTRACE_MCP_ENABLED_TOOLS 含未知工具")
        token = env.get("MNEMOTRACE_MCP_AUTH_TOKEN", "")
        if mode == "bearer":
            if len(token) < 32 or any(not 33 <= ord(char) <= 126 for char in token):
                raise ValueError(
                    "MNEMOTRACE_MCP_AUTH_TOKEN 须为至少 32 个可见 ASCII 字符"
                )
            return cls(
                "bearer", owner_id, origin, host, sha256(token.encode()).digest(), tools
            )
        return cls("loopback", owner_id, origin, host, enabled_tools=tools)

    def validate_bind(self, host: str) -> None:
        """免认证实例只允许在回环地址监听。"""
        if self.mode == "loopback" and not is_loopback(host):
            raise ValueError("loopback MCP 模式仅允许在 127.0.0.1 或 ::1 监听")

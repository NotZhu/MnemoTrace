"""读取 HTTP 服务的运行配置和请求限制。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import urlsplit

from ..domain.space import validate_timezone
from ..runtime_settings import RuntimeSettings, read_default_space_timezone
from .mcp.settings import McpSettings

_DEFAULT_MAX_BODY_BYTES = 64 * 1024
_DEFAULT_QUEUE_LIMIT = 100
_DEFAULT_CONSOLE_ORIGIN = "http://127.0.0.1:3000"
READINESS_TIMEOUT_SECONDS = 3


def _int_setting(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(env.get(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} 须为正整数") from None


@dataclass(frozen=True)
class Settings:
    """保存 HTTP 服务启动所需的运行连接和请求限制。"""

    runtime: RuntimeSettings
    max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES
    queue_limit: int = _DEFAULT_QUEUE_LIMIT
    console_origin: str = _DEFAULT_CONSOLE_ORIGIN
    mcp: McpSettings = field(default_factory=McpSettings)
    default_space_timezone: str = "UTC"

    def __post_init__(self) -> None:
        if self.max_body_bytes < 1:
            raise ValueError("MNEMOTRACE_MAX_BODY_BYTES 须为正整数")
        if self.queue_limit < 1:
            raise ValueError("MNEMOTRACE_QUEUE_LIMIT 须为正整数")
        try:
            origin = urlsplit(self.console_origin)
            scheme, host, port = origin.scheme, origin.hostname, origin.port
            authority = f"[{host}]" if host is not None and ":" in host else host
            if port not in (None, 443 if scheme == "https" else 80):
                authority = f"{authority}:{port}"
            if (
                host is None
                or not host.isascii()
                or any(c.isspace() or c in "\\%\x7f" or ord(c) < 32 for c in host)
                or port == 0
                or self.console_origin != f"{scheme}://{authority}"
                or not (
                    scheme == "https"
                    or (scheme == "http" and host in {"127.0.0.1", "localhost", "::1"})
                )
            ):
                raise ValueError
        except ValueError:
            raise ValueError(
                "MNEMOTRACE_CONSOLE_ORIGIN 须为 HTTPS origin 或回环 HTTP origin"
            ) from None
        try:
            validate_timezone(self.default_space_timezone)
        except ValueError:
            raise ValueError(
                "MNEMOTRACE_DEFAULT_SPACE_TIMEZONE 须为有效的 IANA 时区名称"
            ) from None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        """解析运行配置，缺失或非法时拒绝启动。"""
        return cls(
            RuntimeSettings.from_env(env),
            max_body_bytes=_int_setting(
                env, "MNEMOTRACE_MAX_BODY_BYTES", _DEFAULT_MAX_BODY_BYTES
            ),
            queue_limit=_int_setting(
                env, "MNEMOTRACE_QUEUE_LIMIT", _DEFAULT_QUEUE_LIMIT
            ),
            console_origin=env.get(
                "MNEMOTRACE_CONSOLE_ORIGIN", _DEFAULT_CONSOLE_ORIGIN
            ),
            mcp=McpSettings.from_env(env),
            default_space_timezone=read_default_space_timezone(env),
        )

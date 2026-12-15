"""评测客户端依赖的 MnemoTrace HTTP v1 限制与标识格式。"""

from typing import Annotated

from pydantic import Field

MAX_QUERY_CHARS = 4096
MAX_BATCH_MESSAGES = 64
MAX_TOP_K = 100
MAX_PAGE_SIZE = 100

RESOURCE_ID_PATTERN = r"^[0-9a-f]{32}$"
SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"

ResourceId = Annotated[str, Field(pattern=RESOURCE_ID_PATTERN)]
SessionId = Annotated[str, Field(pattern=SESSION_ID_PATTERN)]

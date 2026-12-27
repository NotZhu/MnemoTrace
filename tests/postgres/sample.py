"""提供真库测试使用的合成领域记录。"""

import asyncio
from collections.abc import Coroutine
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from mnemotrace.domain.entity import Entity
from mnemotrace.domain.enums import Role, Source
from mnemotrace.domain.fact import Fact
from mnemotrace.domain.ids import FactId, MessageId, SessionId, SpaceId
from mnemotrace.domain.message import Message
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind
from mnemotrace.domain.values import EntityRef, LiteralValue, Predicate


def resource_id(label: str) -> str:
    """用简短标签生成保留字典序的合成 HTTP 资源标识。"""
    encoded = label.encode("ascii").hex()
    assert len(encoded) <= 32
    return encoded.ljust(32, "0")


SESSION = SessionId(resource_id("session"))


def run(coro: Coroutine[object, object, None]) -> None:
    """使用 psycopg 在各平台均支持的事件循环运行测试。

    Args:
        coro: 待执行的测试协程。
    """
    asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)


def pool(
    dsn: str, *, max_size: int = 4
) -> AsyncConnectionPool[AsyncConnection[TupleRow]]:
    """创建供测试异步上下文管理的连接池。

    Args:
        dsn: 专用测试库的连接串。
        max_size: 连接池的并发连接上限。

    Returns:
        尚未打开的异步连接池。
    """
    return AsyncConnectionPool(
        dsn, open=False, min_size=0, max_size=max_size, timeout=5
    )


def space(owner: str = "owner") -> Space:
    """构造具有随机标识的测试空间。

    Args:
        owner: 测试空间的所有者标识。

    Returns:
        待写入存储的空间快照。
    """
    return Space(SpaceId(uuid4().hex), owner, "测试空间", 0.0)


def message(
    scope: Space,
    identifier: str,
    *,
    session: SessionId = SESSION,
    at: float = 10.0,
    content: str = "喜欢乌龙茶",
) -> Message:
    """构造一条可原样重放的合成原文。

    Args:
        scope: 原文所属的测试空间。
        identifier: 原文标识。
        session: 原文所属的会话标识。
        at: 同时用作事件和收录时刻的 UTC epoch 秒。
        content: 合成正文。

    Returns:
        待追加或重放的用户原文。
    """
    return Message(MessageId(identifier), scope.id, session, Role.USER, content, at, at)


def fact(
    subject: Entity,
    identifier: str,
    *,
    text: str = "喜欢乌龙茶",
    provenance: tuple[MessageId, ...] = (),
) -> Fact:
    """构造一条手工事实或带原文依据的抽取事实。

    Args:
        subject: 事实主体，提供所属空间。
        identifier: 事实标识。
        text: 合成事实的正文。
        provenance: 抽取事实的原文标识。为空时创建手工事实。

    Returns:
        测试空间内有效起点未知的事实。
    """
    return Fact(
        kind=FactKind.STATE,
        id=FactId(identifier),
        space_id=subject.space_id,
        subject=EntityRef(subject.id),
        predicate=Predicate("喜欢"),
        object=LiteralValue("乌龙茶"),
        text=text,
        valid_at=None,
        invalid_at=None,
        created_at=10.0,
        expired_at=None,
        provenance=provenance,
        labels=(),
        sensitive=False,
        source=Source.EXTRACTED if provenance else Source.MANUAL,
    )

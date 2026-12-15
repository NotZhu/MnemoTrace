"""管理记忆写入所需的对话身份。"""

from ..domain.ids import SessionId, SpaceId
from ..ports.runtime import IdGenerator
from ..ports.storage import (
    MaintenanceStorage,
    SessionIdConflict,
    SessionRegistration,
    SessionUnavailable,
    SpaceReader,
    SpaceSession,
    Storage,
)
from .operations import ErasedWrite


async def resolve_session(
    writer: SpaceSession, session_id: SessionId | None, ids: IdGenerator
) -> SessionId:
    """在写入事务内复用指定会话，省略标识时分配独立会话。"""
    if session_id is None:
        return (await _register_new_session(writer, ids)).session_id
    try:
        await writer.ensure_session(session_id)
    except SessionIdConflict as exc:
        raise ErasedWrite from exc
    return session_id


async def create_session(
    storage: Storage, space_id: SpaceId, ids: IdGenerator
) -> SessionId:
    """为已授权空间创建对话并返回标识。"""
    return (await create_session_registration(storage, space_id, ids)).session_id


async def create_session_registration(
    storage: Storage, space_id: SpaceId, ids: IdGenerator
) -> SessionRegistration:
    """为已授权空间创建并返回完整的对话登记。

    Args:
        storage: 已绑定认证账号的存储端口。
        space_id: 对话所属空间。
        ids: 由服务端装配的标识生成器。

    Returns:
        成功提交的对话登记。

    Raises:
        LookupError: 空间不可访问。
    """
    async with storage.session(space_id, write=True) as writer:
        return await _register_new_session(writer, ids)


async def _register_new_session(
    writer: SpaceSession, ids: IdGenerator
) -> SessionRegistration:
    """在当前写事务内分配全新标识，碰撞时不得复用已有或已擦除的会话。"""
    for _ in range(3):
        try:
            return await writer.register_session(ids.new_session_id())
        except SessionIdConflict:
            continue
    raise SessionIdConflict("无法分配新的会话标识")


async def get_session(
    reader: SpaceReader, session_id: SessionId
) -> SessionRegistration:
    """在调用方的授权快照内读取一条会话登记。"""
    session = await reader.get_session(session_id)
    if session is None:
        raise SessionUnavailable
    return session


async def erase_session(
    storage: MaintenanceStorage, space_id: SpaceId, session_id: SessionId
) -> None:
    """在同一维护事务中擦除会话及只来自该会话的事实。"""
    async with storage.maintenance_session(space_id) as writer:
        if not await writer.has_session(session_id):
            raise SessionUnavailable
        await writer.delete_session_data(session_id)

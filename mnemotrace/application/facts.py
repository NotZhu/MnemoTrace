"""读取和删除授权空间内的事实。"""

from ..domain.fact import Fact
from ..domain.ids import FactId, SpaceId
from ..ports.storage import Storage


class FactNotFound(LookupError):
    """目标事实不存在或不可见。"""


async def get_fact(
    storage: Storage, space_id: SpaceId, fact_id: FactId, *, exclude_sensitive: bool
) -> Fact:
    """读取授权空间内的一条可见事实。"""
    async with storage.session(space_id) as reader:
        fact = await reader.get_fact(fact_id, exclude_sensitive=exclude_sensitive)
    if fact is None:
        raise FactNotFound
    return fact


async def delete_fact(storage: Storage, space_id: SpaceId, fact_id: FactId) -> None:
    """在同一事务中检查并删除事实及派生记录。"""
    async with storage.session(space_id, write=True) as writer:
        if await writer.get_fact(fact_id) is None:
            raise FactNotFound
        await writer.delete_facts((fact_id,))

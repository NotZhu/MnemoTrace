"""强化实际进入当前上下文的事实。"""

from collections.abc import Sequence

from ..domain.ids import FactId, SpaceId
from ..domain.salience import reinforce
from ..ports.runtime import Clock
from ..ports.storage import Storage


async def reinforce_context_facts(
    storage: Storage,
    clock: Clock,
    space_id: SpaceId,
    fact_ids: Sequence[FactId],
    *,
    expected_erasure_token: str,
    exclude_sensitive: bool = False,
) -> None:
    """在写事务内复核权限、擦除标记和开关，按最终可见事实去重强化。"""
    if not fact_ids:
        return

    async with storage.session(space_id, write=True) as session:
        if not session.memory_decay:
            return
        if await session.get_erasure_token() != expected_erasure_token:
            return

        facts = await session.get_facts(fact_ids, exclude_sensitive=exclude_sensitive)
        if not facts:
            return
        states = await session.get_salience(tuple(facts))
        reinforced_at = clock.now()
        await session.save_salience(
            {
                fid: reinforce(fact, states.get(fid), reinforced_at)
                for fid, fact in facts.items()
            }
        )

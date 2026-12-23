"""提供事实比较和生命周期测试使用的合成输入。"""

from mnemotrace.application.extraction import (
    EntityMention,
    ExtractedFact,
    UserMention,
)
from mnemotrace.domain.ids import MessageId, SpaceId
from mnemotrace.domain.values import LiteralValue, Predicate

SPACE = SpaceId("adjudication")
_USER = UserMention()
_LANGUAGE = LiteralValue("英文")


def candidate(
    message_id: str,
    *,
    text: str = "用户默认使用英文",
    predicate: str = "default_language",
    subject: EntityMention | UserMention = _USER,
    target: EntityMention | UserMention | LiteralValue = _LANGUAGE,
    start: float | None = 10.0,
    end: float | None = None,
    other_evidence: tuple[MessageId, ...] = (),
) -> ExtractedFact:
    """构造带一组共同证据的抽取结果。"""
    source = MessageId(message_id)
    return ExtractedFact(
        subject=subject,
        predicate=Predicate(predicate),
        object=target,
        text=text,
        valid_at=start,
        invalid_at=end,
        provenance=(source, *other_evidence),
        labels=(),
        sensitive=False,
    )

"""提供事实比较和生命周期测试使用的合成输入。"""

from mnemotrace.application.extraction import (
    EntityMention,
    ExtractedFact,
    UserMention,
)
from mnemotrace.domain.ids import MessageId, SpaceId
from mnemotrace.domain.temporal import FactKind, TemporalValue, TimePrecision
from mnemotrace.domain.values import LiteralValue, Predicate

SPACE = SpaceId("adjudication")
_USER = UserMention()
_LANGUAGE = LiteralValue("英文")


def at_second(value: float) -> TemporalValue:
    """构造以 UTC 秒数表示的秒精度测试时间。"""
    return TemporalValue(value, TimePrecision.SECOND)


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
        kind=FactKind.STATE,
        schedule=None,
        valid_at=at_second(start) if start is not None else None,
        invalid_at=at_second(end) if end is not None else None,
        provenance=(source, *other_evidence),
        labels=(),
        sensitive=False,
    )

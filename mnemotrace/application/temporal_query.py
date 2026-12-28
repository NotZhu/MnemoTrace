"""从原查询选择一个时间意图。日期换算由解析端口完成。"""

import re
from datetime import datetime
from math import inf
from zoneinfo import ZoneInfo

from ..domain.temporal import TemporalValue, TimePrecision, TimeWindow
from ..domain.temporal_match import TemporalIntent, TemporalQuery
from ..domain.time import local_datetime
from ..ports.dates import DateParser

_VERSION = re.compile(r"(?:\bv(?:ersion)?|版本号?|型号)\s*\d+(?:\.\d+)+", re.IGNORECASE)
_CURRENT = re.compile(r"现在|目前|当前|\b(?:now|currently|current)\b", re.IGNORECASE)
_PAST = re.compile(
    r"已经|曾经|原本|之前|去过|做过|做了|发生了|参加了|已完成|完成了|已取消|取消了|"
    r"\b(?:already|previously|originally|completed|cancelled|canceled|did|was|were|had)\b",
    re.IGNORECASE,
)
_UPCOMING = re.compile(
    r"接下来|即将|打算|准备|计划|待办|(?:什么|哪些|还有)安排|还要|"
    r"\b(?:upcoming|coming up|planning to|plans?|going to|will|next steps)\b",
    re.IGNORECASE,
)


def _today_window(anchor: datetime, zone: ZoneInfo) -> TimeWindow | None:
    """空间的当天可能缺少唯一的午夜边界。"""
    try:
        return TemporalValue.from_calendar(anchor, TimePrecision.DAY, zone).window(zone)
    except (OverflowError, ValueError):
        return None


def _is_historical(
    window: TimeWindow, today: TimeWindow, *, past_signal: bool, upcoming_signal: bool
) -> bool:
    if window.end <= today.start:
        return True
    if window.start >= today.end:
        return False
    # 日期库把回溯区间的今天也计入。与自然月末重合时优先保留历史方向。
    if window.start < today.start and window.end == today.end:
        return True
    if past_signal:
        return True
    if window.start == today.start and window.end > today.end:
        return False
    return not upcoming_signal


def _select_window(
    windows: tuple[TimeWindow, ...],
    today: TimeWindow,
    reference_time: float,
    *,
    past_signal: bool,
    upcoming_signal: bool,
) -> TemporalQuery | None:
    """按优先级选择首个有效窗口，裁剪结果供所有事实复用。"""
    first_upcoming = None
    for window in windows:
        if _is_historical(
            window, today, past_signal=past_signal, upcoming_signal=upcoming_signal
        ):
            if window.start >= reference_time:
                continue
            return TemporalQuery(
                TemporalIntent.HISTORICAL_RANGE,
                TimeWindow(window.start, min(window.end, reference_time)),
            )
        if first_upcoming is None and window.end > reference_time:
            first_upcoming = TemporalQuery(
                TemporalIntent.UPCOMING,
                TimeWindow(max(window.start, reference_time), window.end),
            )
    return first_upcoming


def _direction_signals(text: str) -> tuple[str, bool, bool]:
    normalized = _VERSION.sub(" ", text)
    past_signal = bool(_PAST.search(normalized))
    upcoming_signal = bool(_UPCOMING.search(normalized)) and not past_signal
    return normalized, past_signal, upcoming_signal


async def resolve_temporal_query(
    text: str, reference_time: float, timezone: str, parser: DateParser
) -> TemporalQuery:
    """按空间日历解析一次，保留完整日期表达和原始检索文本。"""
    normalized, past_signal, upcoming_signal = _direction_signals(text)
    zone = ZoneInfo(timezone)
    anchor = local_datetime(reference_time, timezone=zone)
    if anchor is not None and (today := _today_window(anchor, zone)) is not None:
        windows = await parser.parse(normalized, anchor, timezone)
        selected = _select_window(
            windows,
            today,
            reference_time,
            past_signal=past_signal,
            upcoming_signal=upcoming_signal,
        )
        if selected is not None:
            return selected
    return _direction(normalized, reference_time, upcoming_signal)


def fallback_direction(text: str, reference_time: float) -> TemporalQuery:
    """日期解析不可用时仅保留独立方向，避免重试。"""
    normalized, _, upcoming_signal = _direction_signals(text)
    return _direction(normalized, reference_time, upcoming_signal)


def _direction(
    normalized: str, reference_time: float, upcoming_signal: bool
) -> TemporalQuery:
    if upcoming_signal:
        return TemporalQuery(TemporalIntent.UPCOMING, TimeWindow(reference_time, inf))
    if _CURRENT.search(normalized):
        return TemporalQuery(TemporalIntent.CURRENT_STATE)
    return TemporalQuery(TemporalIntent.NONE)

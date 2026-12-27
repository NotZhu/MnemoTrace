"""转换领域模型使用的 UTC epoch 时间。"""

from datetime import UTC, datetime, timedelta, tzinfo

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MIN_EPOCH_SECONDS = -62_135_596_800
EPOCH_SECONDS_LIMIT = 253_402_300_800


def utc_datetime(seconds: float) -> datetime:
    """将有限的 epoch 秒数转换为 UTC 日历时刻，兼容 Windows 上的负时间戳。

    Args:
        seconds: 已校验的 UTC epoch 秒数。

    Returns:
        同一时刻的 UTC 日期时间。

    Raises:
        OverflowError: 时刻超出 datetime 的日历范围。
    """
    return _EPOCH + timedelta(seconds=seconds)


def optional_utc_datetime(seconds: float | None) -> datetime | None:
    """将已校验的时刻转换为 UTC，未知时刻保持为空。"""
    return None if seconds is None else utc_datetime(seconds)


def local_datetime(seconds: float | None, *, timezone: tzinfo) -> datetime | None:
    """将 UTC 秒数转换为当地时间，未知或超出当地日历范围时返回空值。"""
    instant = optional_utc_datetime(seconds)
    if instant is None:
        return None
    try:
        return instant.astimezone(timezone)
    except OverflowError:
        return None

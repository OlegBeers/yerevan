"""Time helpers: everything is aware UTC internally, a city timezone (default Asia/Yerevan) for "today"."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

YEREVAN = ZoneInfo("Asia/Yerevan")


def _aware(dt: datetime) -> datetime:
    if dt.utcoffset() is None:
        raise ValueError(f"naive datetime: {dt!r}")
    return dt


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return _aware(dt).astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    return _aware(datetime.fromisoformat(s)).astimezone(timezone.utc)


def to_local(dt: datetime, tz: ZoneInfo = YEREVAN) -> datetime:
    return _aware(dt).astimezone(tz)


def local_date(dt: datetime, tz: ZoneInfo = YEREVAN) -> str:
    return to_local(dt, tz).date().isoformat()


def to_yerevan(dt: datetime, tz: ZoneInfo = YEREVAN) -> datetime:
    return to_local(dt, tz)


def yerevan_date(dt: datetime, tz: ZoneInfo = YEREVAN) -> str:
    return local_date(dt, tz)


def age_days(then: datetime, now: datetime) -> float:
    return (now - then).total_seconds() / 86400

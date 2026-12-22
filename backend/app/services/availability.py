from datetime import datetime, time
import re
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_OPEN_HOURS_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


def resolve_ist_now(now: datetime | None = None) -> datetime:
    """Return an Asia/Kolkata timezone-aware datetime, rejecting naive inputs."""
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Timestamp must be timezone-aware.")
    return now.astimezone(IST)


def parse_open_hours(open_hours: str) -> tuple[time, time] | None:
    """Strictly parse 'HH:MM-HH:MM' into (start_time, end_time), or None if malformed."""
    if not isinstance(open_hours, str):
        return None
    match = _OPEN_HOURS_RE.fullmatch(open_hours)
    if match is None:
        return None
    start_h, start_m, end_h, end_m = (int(part) for part in match.groups())
    if not (0 <= start_h < 24 and 0 <= start_m < 60 and 0 <= end_h < 24 and 0 <= end_m < 60):
        return None
    return time(start_h, start_m), time(end_h, end_m)


def is_within_open_hours(open_hours: str, now: datetime) -> bool:
    """Return True iff the IST time falls inside open_hours (fail closed on bad/equal hours).

    Normal window (start < end): start <= current_time < end.
    Overnight window (start > end): current_time >= start or current_time < end.
    """
    ist_now = resolve_ist_now(now)
    parsed = parse_open_hours(open_hours)
    if parsed is None:
        return False
    start, end = parsed
    if start == end:
        return False
    current_time = ist_now.timetz().replace(tzinfo=None)
    if start < end:
        return start <= current_time < end
    return current_time >= start or current_time < end


def is_restaurant_open(
    persisted_is_open: bool,
    open_hours: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Compute effective IST availability from persisted flag and opening hours."""
    ist_now = resolve_ist_now(now)
    if not persisted_is_open:
        return False
    return is_within_open_hours(open_hours, ist_now)

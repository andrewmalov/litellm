from calendar import monthrange
from datetime import datetime, timezone
from typing import Final
from zoneinfo import ZoneInfo

MOSCOW: Final = ZoneInfo("Europe/Moscow")


def subscription_expired(expires_at: datetime | None, now: datetime) -> bool:
    return expires_at is not None and to_utc(expires_at) <= now


def to_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def next_subscription_expiry(expires_at: datetime, billing_day: int, now: datetime) -> tuple[datetime, int]:
    expired: Final = subscription_expired(expires_at, now)
    anchor: Final = (now if expired else to_utc(expires_at)).astimezone(MOSCOW)
    day: Final = anchor.day if expired else billing_day
    year, month_index = divmod(anchor.year * 12 + anchor.month, 12)
    month: Final = month_index + 1
    expiry: Final = anchor.replace(year=year, month=month, day=min(day, monthrange(year, month)[1]))
    return to_utc(expiry), day

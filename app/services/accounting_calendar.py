from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from jdatetime import date as JalaliDate

TEHRAN = ZoneInfo("Asia/Tehran")
RULE_LABELS = {"daily": "روزانه", "weekly": "هفتگی", "monthly": "ماهانهٔ شمسی", "hours": "دلخواه"}


def next_full_hour(now: datetime) -> datetime:
    local = now.astimezone(TEHRAN)
    boundary = local.replace(minute=0, second=0, microsecond=0)
    return boundary if local == boundary else boundary + timedelta(hours=1)


def next_cutoff(after: datetime, rule: str, hours: int | None = None) -> datetime:
    local = after.astimezone(TEHRAN)
    if rule == "daily":
        day = local.date() + timedelta(days=1)
    elif rule == "weekly":
        days = (5 - local.weekday()) % 7 or 7
        day = local.date() + timedelta(days=days)
    elif rule == "monthly":
        jalali = JalaliDate.fromgregorian(date=local.date())
        year, month = (jalali.year + 1, 1) if jalali.month == 12 else (jalali.year, jalali.month + 1)
        day = JalaliDate(year, month, 1).togregorian()
    elif rule == "hours" and hours is not None and 1 <= hours <= 1000:
        return local + timedelta(hours=hours)
    else:
        raise ValueError("Invalid accounting interval")
    return datetime.combine(day, time.min, tzinfo=TEHRAN)


def accounting_time(value: datetime, *, seconds: bool = False) -> str:
    local = value.astimezone(TEHRAN)
    day = JalaliDate.fromgregorian(date=local.date())
    clock = local.strftime("%H:%M:%S" if seconds else "%H:%M")
    return f"{day.year:04d}/{day.month:02d}/{day.day:02d} {clock}"

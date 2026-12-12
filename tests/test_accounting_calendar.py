from datetime import datetime, timedelta

from app.services.accounting_calendar import TEHRAN, accounting_time, next_cutoff, next_full_hour


def test_cutoffs_find_tehran_midnight_saturday_and_jalali_month_boundaries():
    friday = datetime(2026, 12, 11, 23, 58, tzinfo=TEHRAN)
    saturday = datetime(2026, 12, 12, 0, 0, tzinfo=TEHRAN)
    assert next_cutoff(friday, "daily") == saturday
    assert next_cutoff(friday, "weekly") == saturday
    assert next_cutoff(saturday, "weekly") == saturday + timedelta(days=7)
    before_nowruz = datetime(2024, 3, 19, 23, 59, tzinfo=TEHRAN)
    nowruz = datetime(2024, 3, 20, 0, 0, tzinfo=TEHRAN)
    assert next_cutoff(before_nowruz, "monthly") == nowruz
    assert accounting_time(nowruz) == "1403/01/01 00:00"
    assert next_cutoff(nowruz, "monthly") == nowruz + timedelta(days=31)


def test_custom_intervals_use_full_tehran_hours_including_maximum():
    call = datetime(2026, 12, 12, 8, 41, tzinfo=TEHRAN)
    start = datetime(2026, 12, 12, 9, 0, tzinfo=TEHRAN)
    assert next_full_hour(call) == start
    assert next_full_hour(start) == start
    assert next_cutoff(start, "hours", 1) == start + timedelta(hours=1)
    assert next_cutoff(start, "hours", 1000) == start + timedelta(hours=1000)

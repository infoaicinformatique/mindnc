import datetime as dt
from zoneinfo import ZoneInfo

from pbkb.cli import night_window

TZ = ZoneInfo("Europe/Paris")


def at(day, hm):
    return dt.datetime.combine(dt.date(2026, 11, day), dt.time.fromisoformat(hm), TZ)


def test_night_window():
    assert night_window(at(29, "15:00"), "00:30", "06:00") == (at(30, "00:30"), at(30, "06:00"))
    assert night_window(at(29, "01:00"), "00:30", "06:00") == (at(29, "00:30"), at(29, "06:00"))
    # créneau à cheval sur minuit
    assert night_window(at(29, "23:30"), "23:00", "05:00") == (at(29, "23:00"), at(30, "05:00"))
    assert night_window(at(30, "02:00"), "23:00", "05:00") == (at(29, "23:00"), at(30, "05:00"))

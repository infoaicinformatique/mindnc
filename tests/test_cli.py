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


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_night_slot_retries_until_success():
    from pbkb.cli import run_night_slot

    clock, calls = Clock(), []

    def ingest(deadline):
        calls.append(clock.t)
        if len(calls) < 3:
            raise ConnectionError("IA-Station injoignable")

    assert run_night_slot(ingest, deadline=3600, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert calls == [0, 600, 1200]


def test_night_slot_gives_up_before_deadline():
    from pbkb.cli import run_night_slot

    clock, calls = Clock(), []

    def ingest(deadline):
        calls.append(clock.t)
        raise ConnectionError("IA-Station injoignable")

    assert not run_night_slot(ingest, deadline=1700, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert calls == [0, 600, 1200]  # à 1200 il ne reste que 500 s : abandon


def test_night_slot_success_first_try():
    from pbkb.cli import run_night_slot

    clock = Clock()
    assert run_night_slot(lambda d: None, deadline=100, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert clock.t == 0

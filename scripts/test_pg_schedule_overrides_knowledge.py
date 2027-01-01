#!/usr/bin/env python3
"""PG-график месяца перекрывает knowledge.md work_dates (баг 12.09 12:00)."""
from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import DEFAULT_SETTINGS, Knowledge, Master
from services.slots import create, day_slot_hours
from database.appointments import normalize_slot_hours, slot_hours
import database.appointments as appt_mod
import database.pg as pg_mod

MSK = ZoneInfo("Europe/Moscow")
DAY_OK = _dt.date(2026, 9, 12)
DAY_KB = _dt.date(2026, 9, 3)


class _Ctx:
    def __init__(self):
        self.kb = Knowledge()
        self.kb.settings = dict(DEFAULT_SETTINGS)
        self.kb.settings["min_hours_before_booking"] = 3
        self.kb.settings["date_picker_max_days"] = 21
        self.kb.settings["default_service_duration_min"] = 60
        self.kb.settings["slot_duration_min"] = 60
        self.kb.settings["fixed_slot_hours"] = (10, 12, 14, 16, 18, 20)

    def now_moscow(self):
        return _dt.datetime(2026, 9, 8, 12, 0, tzinfo=MSK)

    def moscow_tz(self):
        return MSK

    def get_vacation_dates(self, _name):
        return set()

    def calendar_service(self):
        return None

    def get_busy_intervals(self, *a, **k):
        return []

    def slot_is_free(self, busy, start, end):
        for a, b in busy or []:
            if start < b and end > a:
                return False
        return True


def _master() -> Master:
    return Master(
        name="Анна",
        work_hours="10:00-22:00",
        work_hours_weekday="10:00-22:00",
        work_hours_weekend="10:00-22:00",
        work_dates="2026-09-03",
        open_slots={"2026-09-03": (10, 12, 14, 16, 18, 20)},
        calendar_id="",
    )


def _patch_hours(mapping: dict[str, list[int] | None]):
    """date iso → hours list, or None = месяца в PG нет."""
    def hours_on_date(name: str, day: _dt.date):
        if name != "Анна":
            return None
        if day.isoformat() in mapping:
            return mapping[day.isoformat()]
        if any(k.startswith(f"{day.year:04d}-{day.month:02d}-") for k in mapping):
            val = mapping.get(day.isoformat())
            return [] if val is None else val
        return None

    appt_mod.hours_on_date = hours_on_date
    pg_mod.pg_enabled = lambda: False


def _api():
    return create(_Ctx())


def test_pg_open_slot_beats_stale_work_dates():
    _patch_hours({"2026-09-12": [12]})
    m = _master()
    assert day_slot_hours(m, DAY_OK) == [12]
    slot = _dt.datetime(2026, 9, 12, 12, 0, tzinfo=MSK)
    v = _api()["resolve_booking_time"]("", m, services=[], preparsed_dt=slot)
    assert v["status"] == "ok", v
    v2 = _api()["resolve_booking_time"]("12.09.2026 12:00", m, services=[])
    assert v2["status"] == "ok", v2


def test_pg_closed_day_is_not_busy():
    _patch_hours({"2026-09-12": []})
    m = _master()
    assert day_slot_hours(m, DAY_OK) == []
    slot = _dt.datetime(2026, 9, 12, 12, 0, tzinfo=MSK)
    v = _api()["resolve_booking_time"]("", m, services=[], preparsed_dt=slot)
    assert v["status"] == "outside_hours", v
    assert "не работает" in v["message"]
    assert "занят" not in v["message"].lower()


def test_empty_pg_month_falls_back_to_knowledge():
    _patch_hours({})
    m = _master()
    assert day_slot_hours(m, DAY_OK) == []
    assert day_slot_hours(m, DAY_KB) == [10, 12, 14, 16, 18, 20]
    slot = _dt.datetime(2026, 9, 12, 12, 0, tzinfo=MSK)
    v = _api()["resolve_booking_time"]("", m, services=[], preparsed_dt=slot)
    assert v["status"] == "outside_hours", v
    assert "не работает" in v["message"]


def test_format_slot_uses_moscow():
    api = _api()
    utc = _dt.datetime(2026, 9, 10, 11, 0, tzinfo=_dt.timezone.utc)
    text = api["format_slot"](utc)
    assert "14:00" in text, text
    assert "11:00" not in text


def test_suggestions_respect_day_hours():
    """Занятый 12:00 при графике [12] не предлагает 10:00 из fixed_slot_hours."""
    _patch_hours({"2026-09-12": [12]})
    api = _api()
    m = _master()
    assert api["allowed_slot_hours"](m, DAY_OK) == [12]
    day_start = _dt.datetime(2026, 9, 12, 0, 0, tzinfo=MSK)
    day_end = day_start + _dt.timedelta(days=1)
    slot = _dt.datetime(2026, 9, 12, 12, 0, tzinfo=MSK)
    busy = [(slot, slot + _dt.timedelta(hours=2))]
    alts = api["find_free_slots"](
        busy, day_start, day_end, slot, duration_min=60, count=3, allowed_hours=[12],
    )
    assert alts == [], alts
    leaked = api["find_free_slots"](
        busy, day_start, day_end, slot, duration_min=60, count=3,
    )
    assert all(s.hour != 12 for s in leaked)
    assert any(s.hour in (10, 14, 16, 18, 20) for s in leaked), leaked


def test_custom_slot_hour_not_dropped():
    assert slot_hours((10, 11, 12, 14)) == (10, 11, 12, 14)
    kept = normalize_slot_hours([10, 11, 12], allowed=(10, 11, 12, 14, 16, 18, 20))
    assert kept == [10, 11, 12]


if __name__ == "__main__":
    test_pg_open_slot_beats_stale_work_dates()
    test_pg_closed_day_is_not_busy()
    test_empty_pg_month_falls_back_to_knowledge()
    test_format_slot_uses_moscow()
    test_suggestions_respect_day_hours()
    test_custom_slot_hour_not_dropped()
    print("OK: pg schedule overrides knowledge")

#!/usr/bin/env python3
"""Прогон 16: окно дня из day_slot_hours, не Mon–Fri work_hours_weekday.

Without DATABASE_URL: unit. PG не нужен.
"""
from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import DEFAULT_SETTINGS, Knowledge, Master, load_knowledge
from services.slots import create, day_slot_hours, window_from_hours

MSK = ZoneInfo("Europe/Moscow")
FIXED = [10, 12, 14, 16, 18, 20]
ROOT = Path(__file__).resolve().parents[1]


class _Ctx:
    def __init__(self):
        self.kb = Knowledge()
        self.kb.settings = dict(DEFAULT_SETTINGS)
        self.kb.settings["min_hours_before_booking"] = 3
        self.kb.settings["date_picker_max_days"] = 21
        self.kb.settings["default_service_duration_min"] = 60
        self.kb.settings["slot_duration_min"] = 120
        self.kb.settings["fixed_slot_hours"] = tuple(FIXED)

    def now_moscow(self):
        return _dt.datetime(2030, 1, 6, 12, 0, tzinfo=MSK)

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


def _anna_misleading_weekday() -> Master:
    """Как баг: weekday 20–22 при open_slots пн 10–20."""
    return Master(
        name="Анна",
        work_hours="10:00-22:00",
        work_hours_weekday="20:00-22:00",
        work_hours_weekend="10:00-22:00",
        work_dates="2030-01-07, 2030-01-08",
        open_slots={
            "2030-01-07": (10, 12, 14, 16, 18, 20),
            "2030-01-08": (20,),
        },
        calendar_id="",
    )


def test_window_from_hours() -> None:
    assert window_from_hours([10, 12, 14, 16, 18, 20], slot_duration_min=120) == (10, 22)
    assert window_from_hours([20], slot_duration_min=120) == (20, 22)
    assert window_from_hours([]) is None
    assert window_from_hours(None) is None


def test_monday_not_clamped_by_weekday_bounds() -> None:
    api = create(_Ctx())
    m = _anna_misleading_weekday()
    mon = _dt.date(2030, 1, 7)
    assert day_slot_hours(m, mon, fixed_hours=FIXED) == FIXED
    win = api["day_window_for"](m, mon)
    assert win == (10, 22), win
    # Свободный текст «пн 14:00» не outside_hours из‑за weekday 20:00
    slot = _dt.datetime(2030, 1, 7, 14, 0, tzinfo=MSK)
    v = api["resolve_booking_time"]("", m, services=[], preparsed_dt=slot)
    assert v["status"] == "ok", v
    text, kb = api["time_picker_kb"]("2030-01-07", m, [])
    labels = []
    for row in kb.keyboard:
        for btn in row:
            if (btn.callback_data or "").startswith("dt:t:"):
                labels.append(btn.text)
    assert "14:00" in labels, labels
    assert "10:00" in labels


def test_tuesday_only_20() -> None:
    api = create(_Ctx())
    m = _anna_misleading_weekday()
    tue = _dt.date(2030, 1, 8)
    assert day_slot_hours(m, tue, fixed_hours=FIXED) == [20]
    assert api["day_window_for"](m, tue) == (20, 22)
    early = _dt.datetime(2030, 1, 8, 14, 0, tzinfo=MSK)
    v = api["resolve_booking_time"]("", m, services=[], preparsed_dt=early)
    assert v["status"] in ("outside_hours", "not_a_slot"), v
    ok = _dt.datetime(2030, 1, 8, 20, 0, tzinfo=MSK)
    v2 = api["resolve_booking_time"]("", m, services=[], preparsed_dt=ok)
    assert v2["status"] == "ok", v2


def test_closed_day_empty() -> None:
    m = _anna_misleading_weekday()
    assert day_slot_hours(m, _dt.date(2030, 1, 9), fixed_hours=FIXED) == []
    api = create(_Ctx())
    assert api["day_window_for"](m, _dt.date(2030, 1, 9)) is None


def test_live_knowledge_anna_monday() -> None:
    kb = load_knowledge(str(ROOT / "scripts" / "fixtures" / "schedule.md"))
    d = kb.masters["Анна"]
    api = create(_Ctx())
    mon = _dt.date(2030, 1, 7)
    assert day_slot_hours(d, mon, fixed_hours=FIXED) == FIXED
    assert api["day_window_for"](d, mon) == (10, 22)


if __name__ == "__main__":
    test_window_from_hours()
    test_monday_not_clamped_by_weekday_bounds()
    test_tuesday_only_20()
    test_closed_day_empty()
    test_live_knowledge_anna_monday()
    print("OK: p16 day window")

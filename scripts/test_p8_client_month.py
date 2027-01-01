#!/usr/bin/env python3
"""Прогон 8: клиентский календарь месяца стрелками.

Without DATABASE_URL: unit + source. PG не нужен.
"""
from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import DEFAULT_SETTINGS, Knowledge, Master
from services.slots import create
import database.appointments as appt_mod
import database.pg as pg_mod

ROOT = Path(__file__).resolve().parents[1]
MSK = ZoneInfo("Europe/Moscow")


class _Ctx:
    def __init__(self, now: _dt.datetime):
        self._now = now
        self.kb = Knowledge()
        self.kb.settings = dict(DEFAULT_SETTINGS)
        self.kb.settings["min_hours_before_booking"] = 3
        self.kb.settings["date_picker_max_days"] = 14
        self.kb.settings["default_service_duration_min"] = 60
        self.kb.settings["slot_duration_min"] = 60
        self.kb.settings["fixed_slot_hours"] = (10, 12, 14, 16, 18, 20)

    def now_moscow(self):
        return self._now

    def moscow_tz(self):
        return MSK

    def get_vacation_dates(self, _name):
        return set()

    def calendar_service(self):
        return None

    def get_busy_intervals(self, *a, **k):
        raise AssertionError("Google busy must not run in p8 picker tests")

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
        work_dates="",
        open_slots={},
        calendar_id="",
    )


HOURS = {
    "2026-09-15": [10],
    "2026-09-16": [10],
    "2026-09-17": [10, 12],
    "2026-09-18": [],
    "2026-09-20": [12],
    "2026-09-25": [10],
    "2026-09-26": [10],
    "2026-10-01": [10],
    "2026-10-08": [12],
    "2026-10-09": [10],
    "2026-12-15": [10],
    "2026-12-16": [10],
}


def _patch_hours(mapping: dict[str, list[int]]) -> None:
    def hours_on_date(name: str, day: _dt.date):
        if name != "Анна":
            return None
        key = day.isoformat()
        if key in mapping:
            return list(mapping[key])
        if any(k.startswith(f"{day.year:04d}-{day.month:02d}-") for k in mapping):
            return []
        return None

    appt_mod.hours_on_date = hours_on_date
    pg_mod.pg_enabled = lambda: False


def _api(now: _dt.datetime):
    return create(_Ctx(now))


def _callbacks(kb) -> list[str]:
    out: list[str] = []
    for row in kb.keyboard:
        for btn in row:
            out.append(btn.callback_data or "")
    return out


def _texts_by_cb(kb) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for row in kb.keyboard:
        for btn in row:
            out.append((btn.text or "", btn.callback_data or ""))
    return out


def test_arrow_changes_month() -> None:
    _patch_hours(HOURS)
    now = _dt.datetime(2026, 9, 25, 9, 0, tzinfo=MSK)
    api = _api(now)
    m = _master()
    sept = api["date_picker_kb"](m)
    cbs = _callbacks(sept)
    assert "dt:m:2026-10" in cbs, cbs
    assert "dt:m:2026-08" not in cbs, cbs
    prev = [cb for text, cb in _texts_by_cb(sept) if text == "◀️"]
    assert prev == ["dt:noop"], prev

    octb = api["date_picker_kb"](m, 2026, 10)
    ocbs = _callbacks(octb)
    assert "dt:m:2026-09" in ocbs, ocbs
    assert "dt:m:2026-11" in ocbs, ocbs
    assert "dt:d:2026-10-01" in ocbs, ocbs
    assert "dt:d:2026-10-08" in ocbs, ocbs
    assert "dt:d:2026-10-09" in ocbs, ocbs
    title = [text for text, cb in _texts_by_cb(octb) if "октябрь" in text]
    assert title, _texts_by_cb(octb)


def test_past_days_not_offered() -> None:
    _patch_hours(HOURS)
    now = _dt.datetime(2026, 9, 16, 9, 0, tzinfo=MSK)
    api = _api(now)
    m = _master()
    kb = api["date_picker_kb"](m)
    cbs = _callbacks(kb)
    assert "dt:d:2026-09-15" not in cbs, cbs
    assert "dt:d:2026-09-16" not in cbs, cbs
    assert "dt:d:2026-09-17" in cbs, cbs
    assert "dt:d:2026-09-20" in cbs, cbs
    assert "dt:m:2026-10" in cbs, cbs
    assert "dt:m:2026-08" not in cbs, cbs
    assert all(cb != "dt:manual" for cb in cbs), cbs
    next_btn = [cb for text, cb in _texts_by_cb(kb) if text == "▶️"]
    assert next_btn == ["dt:m:2026-10"], next_btn
    octb = _callbacks(api["date_picker_kb"](m, 2026, 10))
    assert "dt:d:2026-10-01" in octb, octb
    assert "dt:m:2026-09" in octb, octb


def test_empty_hours_not_in_picker() -> None:
    _patch_hours(HOURS)
    now = _dt.datetime(2026, 9, 16, 9, 0, tzinfo=MSK)
    api = _api(now)
    m = _master()
    cbs = _callbacks(api["date_picker_kb"](m))
    assert "dt:d:2026-09-18" not in cbs, cbs
    assert "dt:d:2026-09-17" in cbs, cbs


def test_stale_month_clamped() -> None:
    _patch_hours(HOURS)
    now = _dt.datetime(2026, 9, 16, 9, 0, tzinfo=MSK)
    api = _api(now)
    m = _master()
    past = _callbacks(api["date_picker_kb"](m, 2026, 8))
    assert "dt:d:2026-09-17" in past, past
    assert any("сентябрь" in t for t, _ in _texts_by_cb(api["date_picker_kb"](m, 2026, 8)))
    # 16.09 + 90д = 15.12 → январь 2027 clamp в декабрь
    future_kb = api["date_picker_kb"](m, 2027, 1)
    future = _callbacks(future_kb)
    assert any("декабрь" in t for t, _ in _texts_by_cb(future_kb)), _texts_by_cb(future_kb)
    assert "dt:d:2026-12-15" in future, future
    assert "dt:d:2026-12-16" not in future, future
    next_btn = [cb for text, cb in _texts_by_cb(future_kb) if text == "▶️"]
    assert next_btn == ["dt:noop"], next_btn


def test_time_picker_back_is_month() -> None:
    _patch_hours(HOURS)
    now = _dt.datetime(2026, 9, 16, 9, 0, tzinfo=MSK)
    api = _api(now)
    m = _master()
    _text, kb = api["time_picker_kb"]("2026-09-17", m, [])
    cbs = _callbacks(kb)
    assert "dt:m:2026-09" in cbs, cbs
    assert "dt:back" not in cbs, cbs


def test_occupancy_busy_pg_on_never_google() -> None:
    text = (ROOT / "services" / "slots.py").read_text(encoding="utf-8")
    chunk = text[text.index("def occupancy_busy"):]
    chunk = chunk[: chunk.index("def allowed_slot_hours")]
    pg_branch = chunk[: chunk.index("svc = ctx.calendar_service()")]
    assert "if pg_enabled()" in pg_branch
    assert "busy_intervals" in pg_branch
    assert "(day_start, day_end)" in pg_branch
    assert "return []" not in pg_branch
    assert "get_busy_intervals" not in pg_branch
    google_branch = chunk[chunk.index("svc = ctx.calendar_service()"):]
    assert "get_busy_intervals" in google_branch


def test_no_manual_button_source() -> None:
    slots = (ROOT / "services" / "slots.py").read_text(encoding="utf-8")
    picker = slots[slots.index("def date_picker_kb"):]
    picker = picker[: picker.index("def time_picker_kb")]
    assert "dt:manual" not in picker
    assert "Ввести вручную" not in picker
    booking = (ROOT / "handlers" / "booking.py").read_text(encoding="utf-8")
    step = booking[booking.index("elif step == ctx.STEP_ENTER_DATETIME"):]
    step = step[: step.index("elif step == ctx.STEP_ENTER_PHONE")]
    assert "resolve_booking_time" not in step
    assert "date_picker_kb" in step
    assert 'action == "m"' in booking


if __name__ == "__main__":
    test_arrow_changes_month()
    test_past_days_not_offered()
    test_empty_hours_not_in_picker()
    test_stale_month_clamped()
    test_time_picker_back_is_month()
    test_occupancy_busy_pg_on_never_google()
    test_no_manual_button_source()
    print("OK: test_p8_client_month")

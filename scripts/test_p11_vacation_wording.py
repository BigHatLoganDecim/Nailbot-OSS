#!/usr/bin/env python3
"""Прогон 11: «отпуск» только из Redis; /vacation_clear возвращает снимок часов.

Without DATABASE_URL.
"""
from __future__ import annotations

import datetime as _dt
import sys
import types
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import DEFAULT_SETTINGS, Knowledge, Master
from services.slots import create
import database.appointments as appt_mod

ROOT = Path(__file__).resolve().parents[1]
MSK = ZoneInfo("Europe/Moscow")
GRID = [10, 12, 14, 16, 18, 20]
OFF = _dt.date(2026, 10, 8)
SHORT = _dt.date(2026, 10, 9)
NOW = _dt.datetime(2026, 10, 7, 12, 0, tzinfo=MSK)


class _Ctx:
    def __init__(self):
        self.kb = Knowledge()
        self.kb.settings = dict(DEFAULT_SETTINGS)
        self.kb.settings["min_hours_before_booking"] = 3
        self.kb.settings["date_picker_max_days"] = 21
        self.kb.settings["default_service_duration_min"] = 60
        self.kb.settings["slot_duration_min"] = 60
        self.kb.settings["fixed_slot_hours"] = tuple(GRID)
        self.vacation: set[_dt.date] = set()

    def now_moscow(self):
        return NOW

    def moscow_tz(self):
        return MSK

    def get_vacation_dates(self, _name):
        return set(self.vacation)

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
        name="Мария",
        work_hours="10:00-22:00",
        work_hours_weekday="10:00-22:00",
        work_hours_weekend="10:00-22:00",
        work_dates="уточняется",
        calendar_id="",
    )


def _patch_hours(mapping: dict[str, list[int]]):
    def hours_on_date(name: str, day: _dt.date):
        if name != "Мария":
            return None
        if day.isoformat() in mapping:
            return list(mapping[day.isoformat()])
        return None

    appt_mod.hours_on_date = hours_on_date


def _callbacks(markup) -> list[str]:
    out = []
    for row in markup.keyboard:
        for btn in row:
            out.append(btn.callback_data)
    return out


def test_grid_day_off_is_not_called_vacation() -> None:
    _patch_hours({OFF.isoformat(): [], SHORT.isoformat(): [10, 14]})
    ctx = _Ctx()
    api = create(ctx)
    master = _master()
    slot = _dt.datetime(2026, 10, 8, 14, 0, tzinfo=MSK)
    got = api["resolve_booking_time"]("завтра в 14", master, services=[], preparsed_dt=slot)
    assert got["status"] == "outside_hours", got
    assert "не работает" in got["message"], got
    assert "отпуск" not in got["message"].lower(), got

    typed = api["resolve_booking_time"]("08.10.2026 14:00", master, services=[])
    assert typed["status"] == "outside_hours", typed
    assert "не работает" in typed["message"], typed
    assert "отпуск" not in typed["message"].lower(), typed

    # dateparser в requirements, но в этом интерпретаторе его нет.
    # Заглушка доводит фразу «завтра в 14» до той же проверки дня.
    stub = types.ModuleType("dateparser")

    def _parse(text, languages=None, settings=None):
        base = (settings or {}).get("RELATIVE_BASE") or NOW
        if "завтра" in (text or "") and "14" in (text or ""):
            return (base + _dt.timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
        return None

    stub.parse = _parse
    sys.modules["dateparser"] = stub
    spoken = api["resolve_booking_time"]("завтра в 14", master, services=[])
    assert spoken["status"] == "outside_hours", spoken
    assert "не работает" in spoken["message"], spoken
    assert "отпуск" not in spoken["message"].lower(), spoken

    kb = api["date_picker_kb"](master, 2026, 10)
    cbs = _callbacks(kb)
    assert f"dt:d:{OFF.isoformat()}" not in cbs, cbs
    assert f"dt:d:{SHORT.isoformat()}" in cbs, cbs


def test_redis_vacation_still_says_vacation() -> None:
    _patch_hours({OFF.isoformat(): []})
    ctx = _Ctx()
    ctx.vacation.add(OFF)
    api = create(ctx)
    slot = _dt.datetime(2026, 10, 8, 14, 0, tzinfo=MSK)
    got = api["resolve_booking_time"]("", _master(), services=[], preparsed_dt=slot)
    assert "отпуск" in got["message"].lower(), got
    assert "не работает" not in got["message"].lower(), got
    cbs = _callbacks(api["date_picker_kb"](_master(), 2026, 10))
    assert f"dt:d:{OFF.isoformat()}" not in cbs


def test_snapshot_roundtrip_and_restore_plan() -> None:
    from handlers.vacation_sick import (
        merge_vacation_range,
        parse_vacation_blob,
        pick_vacation_restore,
        prior_day_hours,
        remember_prior_hours,
        restore_plan,
        vacation_blob,
        vacation_clear_text,
    )

    assert prior_day_hours([10, 14], GRID) == [10, 14]
    assert prior_day_hours([], GRID) == []
    assert prior_day_hours(None, [10, 14]) == [10, 14]

    hours = remember_prior_hours({}, OFF, [10, 14])
    hours = remember_prior_hours(hours, OFF, [])
    assert hours[OFF.isoformat()] == [10, 14]

    raw = vacation_blob({OFF}, hours)
    parsed = parse_vacation_blob(raw)
    assert parsed is not None
    assert parsed[0] == {OFF}
    assert parsed[1][OFF.isoformat()] == [10, 14]
    old = parse_vacation_blob('{"dates": ["2026-10-08"]}')
    assert old is not None and old[0] == {OFF} and old[1] == {}
    assert parse_vacation_blob(None) is None

    restore, missing = restore_plan({OFF, SHORT, _dt.date(2026, 10, 10)}, {
        OFF.isoformat(): [10, 14],
        SHORT.isoformat(): [],
    })
    assert (OFF, [10, 14]) in restore
    assert (SHORT, []) in restore
    assert missing == [_dt.date(2026, 10, 10)]
    assert all(saved != GRID for _, saved in restore)

    closed = {_dt.date(2026, 6, 7)}
    out, added = merge_vacation_range({_dt.date(2026, 6, 1)}, _dt.date(2026, 6, 10), _dt.date(2026, 6, 12))
    assert added == 3
    assert closed.isdisjoint(out)

    text = vacation_clear_text(opened=1, already_off=0, missing=[])
    assert "часы как до отпуска" in text
    assert "не возвращаются" in text
    bare = vacation_clear_text(opened=0, already_off=0, missing=[OFF])
    assert "10–20" in bare
    assert "сетке месяца" in bare
    assert "08.10" in bare


def test_audit_snapshot_ignores_other_days() -> None:
    from handlers.vacation_sick import pick_vacation_restore

    rows = [
        {
            "actor": "master:Мария:vacation",
            "action": "set_hours",
            "payload": {"master": "Мария", "date": OFF.isoformat(), "hours": [], "prior_hours": [10, 14]},
        },
        {
            "actor": "master:Мария:vacation",
            "action": "set_hours",
            "payload": {"master": "Мария", "date": SHORT.isoformat(), "hours": [], "prior_hours": [12]},
        },
    ]
    current = {OFF.isoformat(): [], SHORT.isoformat(): [], "2026-10-01": []}
    picked = pick_vacation_restore(rows, current)
    assert picked[OFF.isoformat()] == [10, 14]
    assert picked[SHORT.isoformat()] == [12]
    assert "2026-10-01" not in picked

    edited = rows + [{
        "actor": "master:1:grid",
        "action": "set_hours",
        "payload": {"date": OFF.isoformat(), "hours": [10]},
    }]
    assert OFF.isoformat() not in pick_vacation_restore(edited, current)

    cleared = [{
        "actor": "master:1:vacation_clear",
        "action": "set_hours",
        "payload": {"date": OFF.isoformat(), "hours": [10, 14], "prior_hours": [10, 14]},
    }]
    assert pick_vacation_restore(cleared, {OFF.isoformat(): []}) == {}

    old = [{
        "actor": "master:Мария:vacation",
        "action": "set_hours",
        "payload": {"date": OFF.isoformat(), "hours": []},
    }]
    assert pick_vacation_restore(old, {OFF.isoformat(): []}) == {}
    reopened = {OFF.isoformat(): [10, 14], SHORT.isoformat(): []}
    assert pick_vacation_restore(rows, reopened) == {SHORT.isoformat(): [12]}


def test_source_vacation_is_redis_only() -> None:
    text = (ROOT / "handlers" / "vacation_sick.py").read_text(encoding="utf-8")
    get = text[text.index("def get_vacation_dates"):]
    get = get[: get.index("def _save_vacation")]
    assert "closed_dates" not in get
    assert "_redis_vacation_dates" in get

    add = text[text.index("def _add_vacation_range"):]
    add = add[: add.index("def _bookings_for_master_on_date")]
    assert "get_vacation_dates" not in add
    assert "_redis_vacation_dates" in add
    assert "merge_vacation_range" in add
    assert "remember_prior_hours" in add
    assert "prior_hours=" in add
    assert "fixed_slot_hours" not in add

    clear = text[text.index("def cmd_vacation_clear"):]
    clear = clear[: clear.index("def on_vacation_callback")]
    assert "fixed_slot_hours" not in clear
    assert "set_hours_on_date" in clear
    assert "restore_plan" in clear
    assert "vacation_clear" in clear

    appt = (ROOT / "database" / "appointments.py").read_text(encoding="utf-8")
    hours = appt[appt.index("def set_hours_on_date"):]
    hours = hours[: hours.index("def fill_weekdays")]
    assert "prior_hours" in hours


if __name__ == "__main__":
    test_grid_day_off_is_not_called_vacation()
    test_redis_vacation_still_says_vacation()
    test_snapshot_roundtrip_and_restore_plan()
    test_audit_snapshot_ignores_other_days()
    test_source_vacation_is_redis_only()
    print("OK: test_p11_vacation_wording")

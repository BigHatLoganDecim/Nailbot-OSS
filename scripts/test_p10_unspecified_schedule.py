#!/usr/bin/env python3
"""Прогон 10: пустой work_dates не открывает 10–20.

Without DATABASE_URL: unit + knowledge.md. PG не нужен.
"""
from __future__ import annotations

import datetime as _dt
import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import Master, load_knowledge
from services.slots import day_slot_hours, knowledge_day_hours
import database.appointments as appt_mod

ROOT = Path(__file__).resolve().parents[1]
DAY = _dt.date(2026, 11, 2)
LISTED = _dt.date(2030, 2, 2)
FIXED = [10, 12, 14, 16, 18, 20]


def _kb():
    return load_knowledge(str(ROOT / "scripts" / "fixtures" / "schedule.md"))


def test_placeholder_and_blank_stay_closed() -> None:
    blank = Master(name="Олег", work_dates="", open_slots={})
    placeholder = Master(name="Олег", work_dates="*(уточняется)*", open_slots={})
    assert knowledge_day_hours(blank, DAY, fixed_hours=FIXED) == []
    assert knowledge_day_hours(placeholder, DAY, fixed_hours=FIXED) == []
    listed = Master(name="Мария", work_dates="2026-11-02", open_slots={})
    assert knowledge_day_hours(listed, DAY, fixed_hours=FIXED) == FIXED
    assert knowledge_day_hours(listed, _dt.date(2026, 11, 3), fixed_hours=FIXED) == []


def test_open_slots_still_win() -> None:
    m = Master(
        name="Мария",
        work_dates="",
        open_slots={"2026-11-02": (14, 16)},
    )
    assert knowledge_day_hours(m, DAY, fixed_hours=FIXED) == [14, 16]


def test_live_knowledge_oleg_closed_maria_listed() -> None:
    kb = _kb()
    oleg = kb.masters["Олег"]
    maria = kb.masters["Мария"]
    anna = kb.masters["Анна"]
    assert "уточня" in (oleg.work_dates or "").lower()
    assert day_slot_hours(oleg, DAY, fixed_hours=FIXED) == []
    assert day_slot_hours(oleg, _dt.date(2026, 10, 6), fixed_hours=FIXED) == []
    assert day_slot_hours(maria, DAY, fixed_hours=FIXED) == []
    assert day_slot_hours(maria, LISTED, fixed_hours=FIXED) == [14, 16]
    # Synthetic full day, short day, then closed day
    assert day_slot_hours(anna, _dt.date(2030, 1, 7), fixed_hours=FIXED) == FIXED
    assert day_slot_hours(anna, _dt.date(2030, 1, 8), fixed_hours=FIXED) == [20]
    assert day_slot_hours(anna, _dt.date(2030, 1, 9), fixed_hours=FIXED) == []


def test_pg_hours_beat_empty_knowledge() -> None:
    kb = _kb()
    oleg = kb.masters["Олег"]
    maria = kb.masters["Мария"]

    def hours_on_date(name: str, day: _dt.date):
        if name == "Олег" and day == DAY:
            return [12]
        if name == "Мария" and day == LISTED:
            return []
        return None

    appt_mod.hours_on_date = hours_on_date
    assert day_slot_hours(oleg, DAY, fixed_hours=FIXED) == [12]
    assert day_slot_hours(maria, LISTED, fixed_hours=FIXED) == []
    assert day_slot_hours(oleg, _dt.date(2026, 11, 3), fixed_hours=FIXED) == []


def test_hold_uses_knowledge_when_pg_day_missing() -> None:
    src = inspect.getsource(appt_mod._assert_slot_on_schedule)
    assert "_knowledge_hours_for" in src
    assert "if hours is not None and" not in src
    from unittest.mock import patch
    with patch("utils.load_knowledge", return_value=_kb()):
        assert appt_mod._knowledge_hours_for("Олег", DAY) == []
        assert appt_mod._knowledge_hours_for("Мария", DAY) == []
        assert appt_mod._knowledge_hours_for("Мария", LISTED) == [14, 16]
        assert appt_mod._knowledge_hours_for("Никто", DAY) == []


if __name__ == "__main__":
    test_placeholder_and_blank_stay_closed()
    test_open_slots_still_win()
    test_live_knowledge_oleg_closed_maria_listed()
    test_pg_hours_beat_empty_knowledge()
    test_hold_uses_knowledge_when_pg_day_missing()
    print("OK: p10 unspecified schedule")

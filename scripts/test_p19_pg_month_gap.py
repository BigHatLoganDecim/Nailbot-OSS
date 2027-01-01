#!/usr/bin/env python3
"""Прогон 19: в редактированном месяце день без ключа = [], не knowledge.

Without DATABASE_URL: mock hours_on_date semantics + source.
"""
from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import Master
from services.slots import day_slot_hours
import database.appointments as appt_mod

ROOT = Path(__file__).resolve().parents[1]
FIXED = [10, 12, 14, 16, 18, 20]


def test_hours_on_date_source_missing_is_closed() -> None:
    appt = (ROOT / "database" / "appointments.py").read_text(encoding="utf-8")
    for name in ("def hours_on_date", "def _hours_on_date_unlocked"):
        chunk = appt[appt.index(name):]
        chunk = chunk[: chunk.index("\ndef ", 1)]
        assert "return []" in chunk
        # больше не возвращаем None на отсутствующий ключ непустого месяца
        assert "if key not in m:\n        return None" not in chunk


def test_day_slot_hours_gap_not_knowledge() -> None:
    """Месяц с одной записью: соседний день без ключа закрыт, даже если knowledge открыт."""
    m = Master(
        name="Анна",
        work_dates="2030-01-07, 2030-01-08",
        open_slots={
            "2030-01-07": (10, 12, 14, 16, 18, 20),
            "2030-01-08": (20,),
        },
    )

    def hours_on_date(name: str, day: _dt.date):
        if name != "Анна":
            return None
        # месяц уже в PG (есть 7-е), 8-го ключа нет → []
        if day.year == 2030 and day.month == 1:
            if day.day == 7:
                return [10, 12, 14, 16, 18, 20]
            return []
        return None

    appt_mod.hours_on_date = hours_on_date
    assert day_slot_hours(m, _dt.date(2030, 1, 7), fixed_hours=FIXED) == FIXED
    assert day_slot_hours(m, _dt.date(2030, 1, 8), fixed_hours=FIXED) == []


if __name__ == "__main__":
    test_hours_on_date_source_missing_is_closed()
    test_day_slot_hours_gap_not_knowledge()
    print("OK: p19 pg month gap")

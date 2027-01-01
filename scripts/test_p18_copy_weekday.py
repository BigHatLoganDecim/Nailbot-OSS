#!/usr/bin/env python3
"""Прогон 18: copy_month_schedule по дню недели (мода), не по числу.

Without DATABASE_URL: pure logic mirror + source assert.
"""
from __future__ import annotations

import datetime as dt
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


def _by_weekday(src: dict[str, list[int]]) -> dict[int, list[int]]:
    votes: dict[int, Counter] = {}
    for iso, hours in src.items():
        wd = dt.date.fromisoformat(iso).weekday()
        votes.setdefault(wd, Counter())[tuple(hours)] += 1
    return {wd: list(c.most_common(1)[0][0]) for wd, c in votes.items()}


def test_copy_preserves_sun_mon_evening_pattern() -> None:
    # Synthetic sample week
    src = {
        "2030-01-06": [10, 12, 14, 16, 18, 20],  # Sun
        "2030-01-07": [10, 12, 14, 16, 18, 20],  # Mon
        "2030-01-08": [20],  # Tue
        "2030-01-09": [20],
        "2030-01-10": [20],
        "2030-01-11": [20],
        "2030-01-12": [20],  # Sat
        "2030-01-13": [10, 12, 14, 16, 18, 20],  # Sun
        "2030-01-14": [10, 12, 14, 16, 18, 20],  # Mon
    }
    by_wd = _by_weekday(src)
    full = [10, 12, 14, 16, 18, 20]
    assert by_wd[6] == full  # Sun
    assert by_wd[0] == full  # Mon
    assert by_wd[1] == [20]  # Tue
    assert by_wd[5] == [20]  # Sat
    # A different month with the same weekdays
    assert by_wd[dt.date(2030, 2, 3).weekday()] == full
    assert by_wd[dt.date(2030, 2, 4).weekday()] == full
    assert by_wd[dt.date(2030, 2, 5).weekday()] == [20]


def test_copy_source_uses_weekday_mode() -> None:
    appt = (ROOT / "database" / "appointments.py").read_text(encoding="utf-8")
    chunk = appt[appt.index("def copy_month_schedule"):]
    chunk = chunk[: chunk.index("def close_window")]
    assert "most_common" in chunk
    assert "weekday()" in chunk
    assert "src_day = min(d, src_last)" not in chunk


if __name__ == "__main__":
    test_copy_preserves_sun_mon_evening_pattern()
    test_copy_source_uses_weekday_mode()
    print("OK: p18 copy weekday")

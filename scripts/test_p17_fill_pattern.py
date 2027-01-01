#!/usr/bin/env python3
"""Check configurable weekday template without a real database."""
from pathlib import Path
import datetime as dt
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database.appointments import weekly_template_hours
from utils import DEFAULT_SETTINGS

def test_template():
    full = [10, 12, 14, 16, 18, 20]
    mon, tue, sat = dt.date(2030, 1, 7), dt.date(2030, 1, 8), dt.date(2030, 1, 12)
    assert weekly_template_hours(mon, full) == full
    assert weekly_template_hours(sat, full) == []
    assert weekly_template_hours(tue, full, (0,), (18,)) == [18]
    assert weekly_template_hours(tue, full, (0,), (99,)) == []
    assert DEFAULT_SETTINGS["schedule_full_weekdays"] == (0,1,2,3,4)

if __name__ == "__main__":
    test_template()
    print("OK configurable template")

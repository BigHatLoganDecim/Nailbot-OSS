#!/usr/bin/env python3
"""Regression against synthetic schedule, not a live salon."""
from pathlib import Path
import sys
import datetime as dt
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.slots import knowledge_day_hours
from utils import load_knowledge, _parse_open_slots

def test_parse():
    d = _parse_open_slots("2030-02-02:14,16; 2030-02-03:18")
    assert d["2030-02-02"] == (14, 16)
    assert d["2030-02-03"] == (18,)

def test_fixture():
    kb = load_knowledge(str(Path(__file__).resolve().parent / "fixtures" / "schedule.md"))
    assert knowledge_day_hours(kb.masters["Анна"], dt.date(2030, 1, 7)) == [10,12,14,16,18,20]
    assert knowledge_day_hours(kb.masters["Анна"], dt.date(2030, 1, 8)) == [20]
    assert knowledge_day_hours(kb.masters["Анна"], dt.date(2030, 1, 9)) == []
    assert knowledge_day_hours(kb.masters["Мария"], dt.date(2030, 2, 2)) == [14,16]
    assert knowledge_day_hours(kb.masters["Олег"], dt.date(2030, 2, 2)) == []

if __name__ == "__main__":
    test_parse()
    test_fixture()
    print("OK open slots")

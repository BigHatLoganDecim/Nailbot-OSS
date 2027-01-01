#!/usr/bin/env python3
"""Прогон 12: сетка gs: не ставит ✅ на час часового /block.

«Весь день» блок не удаляет. Снятие остаётся в /today.
Without DATABASE_URL.
"""
from __future__ import annotations

import sys
from datetime import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
GRID = [10, 12, 14, 16, 18, 20]


def test_block_14_hides_only_that_slot() -> None:
    from database.appointments import (
        blocked_slot_hours, slot_hour_overlaps_hourly_block,
    )

    assert slot_hour_overlaps_hourly_block(14, time(14, 0), time(15, 0)) is True
    assert slot_hour_overlaps_hourly_block(12, time(14, 0), time(15, 0)) is False
    assert slot_hour_overlaps_hourly_block(16, time(14, 0), time(15, 0)) is False
    # Блок кончается ровно в 14:00 — слот 14 ещё открыт.
    assert slot_hour_overlaps_hourly_block(14, time(13, 0), time(14, 0)) is False
    assert slot_hour_overlaps_hourly_block(12, time(13, 0), time(14, 0)) is False
    offs = [{"start_local": "14:00", "end_local": "15:00"}]
    assert blocked_slot_hours(GRID, offs) == [14]


def test_block_13_misses_slot_buttons() -> None:
    from database.appointments import blocked_slot_hours

    offs = [{"start_local": "13:00", "end_local": "14:00"}]
    assert blocked_slot_hours(GRID, offs) == []


def test_full_day_is_not_hourly_block() -> None:
    from database.appointments import (
        blocked_slot_hours, slot_hour_overlaps_hourly_block,
    )

    assert slot_hour_overlaps_hourly_block(14, time(0, 0), time(23, 59)) is False
    assert slot_hour_overlaps_hourly_block(10, time(0, 0), time(23, 59)) is False
    offs = [{"start_local": "00:00", "end_local": "23:59"}]
    assert blocked_slot_hours(GRID, offs) == []


def test_grid_marks_and_caption() -> None:
    from handlers.master import schedule_day_hours_text, schedule_hour_button_label

    blocked = schedule_hour_button_label(14, GRID, [14])
    assert blocked.startswith("🚫")
    assert "✅" not in blocked
    assert schedule_hour_button_label(10, GRID, [14]).startswith("✅")
    assert schedule_hour_button_label(12, [], []) == "·12"

    text = schedule_day_hours_text(GRID, [14])
    slots, closed = text.split("\n", 1)
    assert slots.startswith("Слоты:")
    assert "14:00" not in slots
    assert "10:00" in slots
    assert "16:00" in slots
    assert closed == "Закрыто /block: 14:00"
    assert schedule_day_hours_text([], []) == "Слоты: выходной"
    assert schedule_day_hours_text([], [14]) == "Слоты: нет открытых\nЗакрыто /block: 14:00"


def test_grid_source_keeps_block_on_full_day() -> None:
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    chunk = text[text.index("def on_schedule_grid"): text.index("def _hours_for_day")]
    assert "schedule_hour_button_label" in chunk
    assert "blocked_slot_hours" in chunk
    assert "list_time_off_on_date" in chunk
    assert "delete_time_off" not in chunk
    assert "BLOCKED_HOUR_HINT" in chunk
    assert 'kind == "full"' in chunk
    assert "set_hours_on_date" in chunk
    full = chunk[chunk.index('if kind == "full"'): chunk.index('elif kind == "off"')]
    assert "delete_time_off" not in full
    assert "blocked_tap = True" not in full
    off = chunk[chunk.index('elif kind == "off"'): chunk.index("h = int(parts[3])")]
    assert "cur = []" in off
    assert "delete_time_off" not in off

    today = text[text.index("def _send_time_off_cards"): text.index("def _send_master_appointments")]
    assert 'callback_data=f"to:{iid}"' in today
    unblock = text[text.index("def on_time_off_unblock"):]
    assert "delete_time_off(" in unblock


if __name__ == "__main__":
    test_block_14_hides_only_that_slot()
    test_block_13_misses_slot_buttons()
    test_full_day_is_not_hourly_block()
    test_grid_marks_and_caption()
    test_grid_source_keeps_block_on_full_day()
    print("OK: test_p12_grid_block")

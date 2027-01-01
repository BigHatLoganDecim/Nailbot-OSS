#!/usr/bin/env python3
"""Прогон 3: отпуск не травит Redis; /block 13:00 не убивает день.

Without DATABASE_URL: unit + source.
With DATABASE_URL: hours_on_date after hourly time_off + hold overlap.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Europe/Moscow")
DAY = date(2027, 4, 20)
GRID = [10, 12, 14, 16, 18, 20]


def _iv(day: date, kind: str, start: time, end: time):
    return SimpleNamespace(on_date=day, kind=kind, start_local=start, end_local=end)


def _work(day: date, hour: int):
    return _iv(day, "work", time(hour, 0), time(min(hour + 2, 23), 0))


def test_vacation_union_does_not_poison_redis() -> None:
    from handlers.vacation_sick import merge_vacation_range

    redis = {date(2026, 6, 1)}
    closed = {date(2026, 6, 7), date(2026, 6, 14), date(2026, 6, 20)}
    start, end = date(2026, 6, 10), date(2026, 6, 12)
    out, added = merge_vacation_range(redis, start, end)
    assert added == 3
    assert date(2026, 6, 1) in out
    assert date(2026, 6, 10) in out
    assert date(2026, 6, 12) in out
    assert closed.isdisjoint(out), out

    text = (ROOT / "handlers" / "vacation_sick.py").read_text(encoding="utf-8")
    chunk = text[text.index("def _add_vacation_range"):]
    chunk = chunk[: chunk.index("def _bookings_for_master_on_date")]
    assert "get_vacation_dates" not in chunk
    assert "_redis_vacation_dates" in chunk
    assert "merge_vacation_range" in chunk


def test_set_hours_keeps_hourly_block() -> None:
    from database.appointments import _interval_dropped_on_set_hours

    lunch = _iv(DAY, "time_off", time(13, 0), time(14, 0))
    work = _work(DAY, 10)
    full = _iv(DAY, "time_off", time(0, 0), time(23, 59))
    assert _interval_dropped_on_set_hours(lunch, closing_day=False) is False
    assert _interval_dropped_on_set_hours(work, closing_day=False) is True
    assert _interval_dropped_on_set_hours(full, closing_day=False) is True
    assert _interval_dropped_on_set_hours(lunch, closing_day=True) is True
    assert _interval_dropped_on_set_hours(work, closing_day=True) is True


def test_hourly_time_off_is_not_empty_day() -> None:
    from database.appointments import _hours_map_from_rows, hours_kept_after_block, hours_on_date

    only_hour = [_iv(DAY, "time_off", time(13, 0), time(14, 0))]
    mapped = _hours_map_from_rows(only_hour)
    assert DAY.isoformat() not in mapped
    assert mapped.get(DAY.isoformat()) != []

    with_work = [_work(DAY, h) for h in GRID] + [
        _iv(DAY, "time_off", time(13, 0), time(14, 0)),
    ]
    mapped_w = _hours_map_from_rows(with_work)
    assert mapped_w[DAY.isoformat()] == GRID

    closed = [_iv(DAY, "time_off", time(0, 0), time(23, 59))]
    assert _hours_map_from_rows(closed)[DAY.isoformat()] == []

    closed_wins = [_work(DAY, 10), _iv(DAY, "time_off", time(0, 0), time(23, 59))]
    assert _hours_map_from_rows(closed_wins)[DAY.isoformat()] == []

    kept = hours_kept_after_block(GRID, 13)
    assert kept == GRID
    assert kept != []

    from database.pg import pg_enabled
    if not pg_enabled():
        assert hours_on_date("Мария", DAY) is None


def test_block_13_keeps_neighbors_source() -> None:
    from database.appointments import hours_kept_after_block

    assert hours_kept_after_block([10, 12, 14, 16, 18, 20], 13) == [10, 12, 14, 16, 18, 20]
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    chunk = text[text.index("def cmd_block"):]
    chunk = chunk[: chunk.index("def cmd_add_booking")]
    assert "enqueue_standalone" in chunk
    assert "calendar_upsert" in chunk
    assert "[{master.name}] 🚫" in chunk
    assert "kick_outbox" in chunk
    assert "close_window" in chunk
    assert "write_calendar_directly" in chunk
    pg_branch = chunk[: chunk.index("write_calendar_directly")]
    assert "events().insert" not in pg_branch
    assert "list_time_off_in_range" in text
    assert "delete_time_off" in text
    assert 'callback_data=f"to:{iid}"' in text or 'callback_data=f"to:' in text


def _master_name():
    from database.pg import init_pg, pg_enabled, session_scope
    from database.models import Master
    from sqlalchemy import select

    if not init_pg() or not pg_enabled():
        return None
    with session_scope() as s:
        master = s.scalar(select(Master).where(Master.is_active.is_(True)))
        if master is None:
            return None
        return master.name


def _slot(day: date, hour: int) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(hour, 0), tzinfo=TZ)
    return start, start + timedelta(minutes=60)


def test_pg_block_13_leaves_grid() -> None:
    from database.pg import init_pg, pg_enabled
    from database.appointments import (
        SlotConflict, close_window, hours_on_date, set_hours_on_date, try_hold,
    )

    if not init_pg() or not pg_enabled():
        print("SKIP p3 pg: DATABASE_URL not set")
        return
    name = _master_name()
    if not name:
        print("SKIP p3 pg: no masters seeded")
        return

    set_hours_on_date(name, DAY, GRID, actor="system:test-p3")
    close_window(
        master_name=name, on_date=DAY,
        start_local=time(13, 0), end_local=time(14, 0),
        actor="system:test-p3", reason="обед",
    )
    got = hours_on_date(name, DAY)
    assert got == GRID, got
    assert got != []

    try:
        try_hold(
            master_name=name, start_at=_slot(DAY, 13)[0], end_at=_slot(DAY, 13)[1],
            client_tg_id=930013, client_name="block-13", actor="client", duration_min=60,
        )
        raise AssertionError("13:00 time_off must SlotConflict")
    except SlotConflict:
        pass

    ok, created = try_hold(
        master_name=name, start_at=_slot(DAY, 10)[0], end_at=_slot(DAY, 10)[1],
        client_tg_id=930010, client_name="keep-10", actor="client", duration_min=60,
    )
    assert created is True
    assert ok.status in ("confirmed", "held", "pending_payment")

    set_hours_on_date(name, DAY, GRID, actor="system:test-p3-rewrite")
    assert hours_on_date(name, DAY) == GRID
    try:
        try_hold(
            master_name=name, start_at=_slot(DAY, 13)[0], end_at=_slot(DAY, 13)[1],
            client_tg_id=930014, client_name="block-13-after-rewrite",
            actor="client", duration_min=60,
        )
        raise AssertionError("set_hours must keep 13:00 time_off")
    except SlotConflict:
        pass
    print("OK p3 pg: block 13 keeps grid")


if __name__ == "__main__":
    test_vacation_union_does_not_poison_redis()
    test_set_hours_keeps_hourly_block()
    test_hourly_time_off_is_not_empty_day()
    test_block_13_keeps_neighbors_source()
    print("OK: p3 unit")
    test_pg_block_13_leaves_grid()
    print("OK: test_p3_schedule")

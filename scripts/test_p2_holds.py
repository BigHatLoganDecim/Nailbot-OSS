#!/usr/bin/env python3
"""Прогон 2: walk-in no-reuse, cancel superseded → live, hold vs график.

Without DATABASE_URL: source/unit checks only.
With DATABASE_URL: real Postgres holds.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TZ = ZoneInfo("Europe/Moscow")
# Далеко от боевого графика текущего месяца.
DAY = date(2027, 3, 15)
DAY_CLOSED = date(2027, 3, 16)
DAY_WALK = date(2027, 3, 17)


def _slot(day: date, hour: int) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(hour, 0), tzinfo=TZ)
    return start, start + timedelta(minutes=60)


def test_moved_notice_unit() -> None:
    from handlers.booking import moved_notice
    assert moved_notice(None) is None
    assert moved_notice({"datetime": "10.09 14:00"}) is None
    assert moved_notice({"resolved_from": "", "datetime": "x"}) is None
    msg = moved_notice({"resolved_from": "old-uuid", "datetime": "15.03 14:00"})
    assert msg is not None and "15.03 14:00" in msg
    assert "перенесена" in msg.lower()


def test_add_booking_source_guards() -> None:
    text = Path(__file__).resolve().parents[1].joinpath("handlers", "master.py").read_text(
        encoding="utf-8",
    )
    chunk = text[text.index("def cmd_add_booking"):]
    assert "day_slot_hours" in chunk
    assert "if not created" in chunk
    assert "sqlite_booking_id=row.get" not in text[text.index("def register"):]


def test_empty_span_is_conflict() -> None:
    from database.appointments import SlotConflict, _as_utc_span

    start = datetime(2026, 10, 6, 7, 0, tzinfo=ZoneInfo("UTC"))
    try:
        _as_utc_span(start, start)
    except SlotConflict as e:
        assert "empty slot" in str(e)
    else:
        raise AssertionError("empty span must conflict")
    end = start + timedelta(minutes=60)
    got_start, got_end = _as_utc_span(start, end)
    assert got_end > got_start


def test_try_hold_walkin_no_reuse_source() -> None:
    import inspect
    from database.appointments import try_hold
    src = inspect.getsource(try_hold)
    assert "int(client_tg_id or 0) > 0" in src
    assert "_assert_slot_on_schedule" in src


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


def test_two_walkins_same_start_conflict() -> None:
    from database.pg import init_pg, pg_enabled
    from database.appointments import SlotConflict, try_hold

    if not init_pg() or not pg_enabled():
        print("SKIP walk-in: DATABASE_URL not set")
        return
    name = _master_name()
    if not name:
        print("SKIP walk-in: no masters seeded")
        return

    start, end = _slot(DAY_WALK, 10)
    first, created = try_hold(
        master_name=name, start_at=start, end_at=end,
        client_tg_id=0, client_name="walk-a", actor="admin:1", duration_min=60,
    )
    assert created is True, created
    try:
        try_hold(
            master_name=name, start_at=start, end_at=end,
            client_tg_id=0, client_name="walk-b", actor="admin:2", duration_min=60,
        )
        raise AssertionError("second walk-in must SlotConflict, not reuse")
    except SlotConflict:
        pass

    # tg>0 reuse своего слота всё ещё идемпотентен.
    own_start, own_end = _slot(DAY_WALK, 16)
    a, c1 = try_hold(
        master_name=name, start_at=own_start, end_at=own_end,
        client_tg_id=920001, client_name="own", actor="system:test", duration_min=60,
    )
    assert c1 is True
    b, c2 = try_hold(
        master_name=name, start_at=own_start, end_at=own_end,
        client_tg_id=920001, client_name="own", actor="client", duration_min=60,
    )
    assert c2 is False
    assert str(a.id) == str(b.id)
    print("OK two walk-ins conflict; tg>0 reuse kept")


def test_cancel_superseded_uuid_touches_new() -> None:
    from database.pg import init_pg, pg_enabled
    from database.appointments import (
        cancel_appointment, get_appointment_dict, reschedule_take, try_hold,
    )

    if not init_pg() or not pg_enabled():
        print("SKIP cancel-superseded: DATABASE_URL not set")
        return
    name = _master_name()
    if not name:
        print("SKIP cancel-superseded: no masters seeded")
        return

    old_start, old_end = _slot(DAY_WALK, 12)
    new_start, new_end = _slot(DAY_WALK, 18)
    old, _ = try_hold(
        master_name=name, start_at=old_start, end_at=old_end,
        client_tg_id=920002, client_name="move-me", actor="client", duration_min=60,
    )
    moved, _ = reschedule_take(
        old_id=old.id, master_name=name, start_at=new_start, end_at=new_end,
        client_tg_id=920002, client_name="move-me", actor="client", duration_min=60,
    )
    assert str(moved.sqlite_booking_id or "") != str(old.sqlite_booking_id or "x") or moved.sqlite_booking_id is None

    followed = get_appointment_dict(str(old.id))
    assert followed is not None
    assert followed["id"] == str(moved.id)
    assert followed.get("resolved_from") == str(old.id)
    assert followed["status"] in ("confirmed", "held", "pending_payment")

    cancelled = cancel_appointment(str(old.id), actor="client:920002")
    assert cancelled is not None
    assert cancelled.get("already") is False
    assert cancelled["id"] == str(moved.id)
    assert cancelled["status"] == "cancelled"

    raw_old = get_appointment_dict(str(old.id), follow_superseded=False)
    raw_new = get_appointment_dict(str(moved.id), follow_superseded=False)
    assert raw_old and raw_old["status"] == "superseded", raw_old
    assert raw_new and raw_new["status"] == "cancelled", raw_new
    print("OK cancel superseded UUID touches new")


def test_hold_closed_day_and_time_off() -> None:
    from database.pg import init_pg, pg_enabled
    from database.appointments import (
        SlotConflict, close_window, set_hours_on_date, try_hold,
    )

    if not init_pg() or not pg_enabled():
        print("SKIP schedule: DATABASE_URL not set")
        return
    name = _master_name()
    if not name:
        print("SKIP schedule: no masters seeded")
        return

    set_hours_on_date(name, DAY, [10, 14, 16], actor="system:test")
    ok_start, ok_end = _slot(DAY, 10)
    ok, created = try_hold(
        master_name=name, start_at=ok_start, end_at=ok_end,
        client_tg_id=920003, client_name="open-hour", actor="client", duration_min=60,
    )
    assert created is True
    assert ok.status in ("confirmed", "held", "pending_payment")

    bad_start, bad_end = _slot(DAY, 12)
    try:
        try_hold(
            master_name=name, start_at=bad_start, end_at=bad_end,
            client_tg_id=920004, client_name="off-hour", actor="client", duration_min=60,
        )
        raise AssertionError("hour 12 not on schedule must SlotConflict")
    except SlotConflict:
        pass

    close_window(
        master_name=name, on_date=DAY,
        start_local=time(14, 0), end_local=time(16, 0),
        actor="system:test",
    )
    off_start, off_end = _slot(DAY, 14)
    try:
        try_hold(
            master_name=name, start_at=off_start, end_at=off_end,
            client_tg_id=920005, client_name="time-off", actor="client", duration_min=60,
        )
        raise AssertionError("time_off window must SlotConflict")
    except SlotConflict:
        pass

    neighbor_start, neighbor_end = _slot(DAY, 16)
    neigh, n_created = try_hold(
        master_name=name, start_at=neighbor_start, end_at=neighbor_end,
        client_tg_id=920006, client_name="neighbor", actor="client", duration_min=60,
    )
    assert n_created is True, neigh.status

    set_hours_on_date(name, DAY_CLOSED, [], actor="system:test")
    closed_start, closed_end = _slot(DAY_CLOSED, 10)
    try:
        try_hold(
            master_name=name, start_at=closed_start, end_at=closed_end,
            client_tg_id=920007, client_name="closed-day", actor="client", duration_min=60,
        )
        raise AssertionError("closed day must SlotConflict")
    except SlotConflict:
        pass
    print("OK hold closed day / time_off / off-hour")


if __name__ == "__main__":
    test_moved_notice_unit()
    test_add_booking_source_guards()
    test_try_hold_walkin_no_reuse_source()
    test_empty_span_is_conflict()
    print("OK: p2 unit")
    test_two_walkins_same_start_conflict()
    test_cancel_superseded_uuid_touches_new()
    test_hold_closed_day_and_time_off()
    print("OK: test_p2_holds")

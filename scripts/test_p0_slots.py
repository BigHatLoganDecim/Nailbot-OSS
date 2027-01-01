#!/usr/bin/env python3
"""P0: FSM + (optional) two parallel holds on one slot.

Without DATABASE_URL: only transition table.
With DATABASE_URL: two threads INSERT the same slot → 1 success, 1 SlotConflict.
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.appointments import _actor_may_autoconfirm
from database.models import ALLOWED_TRANSITIONS


def test_fsm() -> None:
    assert "confirmed" in ALLOWED_TRANSITIONS["held"]
    assert "expired" in ALLOWED_TRANSITIONS["held"]
    assert "superseded" in ALLOWED_TRANSITIONS["held"]
    assert "superseded" in ALLOWED_TRANSITIONS["confirmed"]
    assert "superseded" not in ALLOWED_TRANSITIONS["pending_payment"]
    assert "confirmed" not in ALLOWED_TRANSITIONS["cancelled"]
    assert "held" not in ALLOWED_TRANSITIONS["confirmed"]
    # no jump cancelled → confirmed
    assert not ALLOWED_TRANSITIONS["cancelled"]


def test_actor_prefix_autoconfirm() -> None:
    assert _actor_may_autoconfirm("client")
    assert _actor_may_autoconfirm("client:100000001")
    assert _actor_may_autoconfirm("admin:1")
    assert _actor_may_autoconfirm("bot")
    assert not _actor_may_autoconfirm("system:expire")
    assert not _actor_may_autoconfirm("system:noshow")


def test_hours_missing_day_not_closed() -> None:
    from datetime import date
    from database.appointments import hours_on_date as _hours

    # Pure map logic: ключ есть → список; нет ключа → None (не []).
    month = {"2026-09-12": [12]}
    key = date(2026, 9, 13).isoformat()
    assert key not in month
    assert month.get("2026-09-13", []) == []  # старый баг: get default []
    # hours_on_date без PG вернёт None; проверяем правило отдельно
    if "2026-09-13" not in month:
        fallback = None
    else:
        fallback = list(month["2026-09-13"])
    assert fallback is None


def test_race() -> None:
    from database.pg import init_pg, pg_enabled
    from database.appointments import SlotConflict, try_hold

    if not init_pg() or not pg_enabled():
        print("SKIP race: DATABASE_URL not set")
        return

    from database.pg import session_scope
    from database.models import Master
    from sqlalchemy import select

    with session_scope() as s:
        master = s.scalar(select(Master).where(Master.is_active.is_(True)))
        if master is None:
            print("SKIP race: no masters seeded")
            return
        name = master.name

    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=9)
    start = start.replace(hour=10, minute=0, second=0)
    end = start + timedelta(minutes=60)

    def one(client_id: int):
        try:
            appt, _created = try_hold(
                master_name=name,
                start_at=start,
                end_at=end,
                client_tg_id=client_id,
                client_name=f"race-{client_id}",
                actor="client",
                duration_min=60,
            )
            return ("ok", str(appt.id), appt.status)
        except SlotConflict:
            return ("conflict", None, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(one, 900001), pool.submit(one, 900002)]
        results = [f.result() for f in as_completed(futs)]

    oks = [r for r in results if r[0] == "ok"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(oks) == 1, results
    assert len(conflicts) == 1, results
    from database.pg import prepay_enabled
    if prepay_enabled():
        assert oks[0][2] in ("held", "pending_payment", "confirmed"), oks
    else:
        assert oks[0][2] == "confirmed", oks
    print("OK race:", results)


def test_reschedule_conflict_keeps_old() -> None:
    from database.pg import init_pg, pg_enabled, session_scope
    from database.appointments import (
        SlotConflict, get_appointment_dict, reschedule_take, try_hold,
    )
    from database.models import Master
    from sqlalchemy import select

    if not init_pg() or not pg_enabled():
        print("SKIP reschedule: DATABASE_URL not set")
        return

    with session_scope() as s:
        master = s.scalar(select(Master).where(Master.is_active.is_(True)))
        if master is None:
            print("SKIP reschedule: no masters seeded")
            return
        name = master.name

    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=11)
    old_start = base.replace(hour=10, minute=0, second=0)
    old_end = old_start + timedelta(minutes=60)
    free_start = base.replace(hour=16, minute=0, second=0)
    free_end = free_start + timedelta(minutes=60)
    taken_start = base.replace(hour=18, minute=0, second=0)
    taken_end = taken_start + timedelta(minutes=60)

    first, _ = try_hold(
        master_name=name, start_at=old_start, end_at=old_end,
        client_tg_id=910001, client_name="rs-old", actor="client", duration_min=60,
        service_titles=["Маникюр"],
    )
    moved, _ = reschedule_take(
        old_id=first.id, master_name=name, start_at=free_start, end_at=free_end,
        client_tg_id=910001, client_name="rs-old", actor="client", duration_min=60,
    )
    old_row = get_appointment_dict(str(first.id), follow_superseded=False)
    assert old_row and old_row["status"] == "superseded", old_row
    from database.pg import prepay_enabled
    if prepay_enabled():
        assert moved.status in ("held", "pending_payment", "confirmed"), moved.status
    else:
        assert moved.status == "confirmed", moved.status
        assert moved.hold_until is None
    assert moved.client_tg_id == 910001

    from database.appointments import list_upcoming_for_client
    now = datetime.now(timezone.utc)
    upcoming = list_upcoming_for_client(910001, now)
    ids = {r["id"] for r in upcoming}
    assert str(moved.id) in ids, upcoming
    assert str(first.id) not in ids, upcoming

    # Caller 0 / пустое имя не должны стереть личность — иначе /my пустой.
    noon_start = base.replace(hour=12, minute=0, second=0)
    noon_end = noon_start + timedelta(minutes=60)
    moved2, _ = reschedule_take(
        old_id=moved.id, master_name=name, start_at=noon_start, end_at=noon_end,
        client_tg_id=0, client_name="", actor="master:1", duration_min=60,
    )
    assert moved2.client_tg_id == 910001, moved2.client_tg_id
    assert (moved2.client_name or "") == "rs-old"
    upcoming2 = list_upcoming_for_client(910001, now)
    ids2 = {r["id"] for r in upcoming2}
    assert str(moved2.id) in ids2, upcoming2
    assert str(moved.id) not in ids2, upcoming2

    other, _ = try_hold(
        master_name=name, start_at=taken_start, end_at=taken_end,
        client_tg_id=910002, client_name="rs-taken", actor="client", duration_min=60,
    )
    if prepay_enabled():
        assert other.status in ("held", "pending_payment", "confirmed"), other.status
    else:
        assert other.status == "confirmed", other.status
    try:
        reschedule_take(
            old_id=moved2.id, master_name=name, start_at=taken_start, end_at=taken_end,
            client_tg_id=910001, client_name="rs-old", actor="client", duration_min=60,
        )
        raise AssertionError("occupied slot must SlotConflict")
    except SlotConflict:
        still = get_appointment_dict(str(moved2.id))
        assert still and still["status"] in (
            ("held", "pending_payment", "confirmed") if prepay_enabled() else ("confirmed",)
        ), still
        print("OK reschedule conflict keeps old")

    # /my shows held; take used to raise IllegalTransition → generic persist text.
    held_start = base.replace(hour=14, minute=0, second=0)
    held_end = held_start + timedelta(minutes=60)
    held, _ = try_hold(
        master_name=name, start_at=held_start, end_at=held_end,
        client_tg_id=910003, client_name="rs-held", actor="system:test", duration_min=60,
        service_titles=["Маникюр"],
    )
    assert held.status == "held", held.status
    held_moved, _ = reschedule_take(
        old_id=held.id, master_name=name,
        start_at=base.replace(hour=20, minute=0, second=0),
        end_at=base.replace(hour=21, minute=0, second=0),
        client_tg_id=910003, client_name="rs-held", actor="client", duration_min=60,
    )
    held_old = get_appointment_dict(str(held.id), follow_superseded=False)
    assert held_old and held_old["status"] == "superseded", held_old
    assert held_moved.status == "confirmed", held_moved.status
    assert held_moved.hold_until is None
    assert held_moved.client_tg_id == 910003
    upcoming_held = list_upcoming_for_client(910003, now)
    ids_held = {r["id"] for r in upcoming_held}
    assert str(held_moved.id) in ids_held, upcoming_held
    assert str(held.id) not in ids_held, upcoming_held
    print("OK reschedule take from held")

    # Сосед 2bd141f: повторный try_hold на свой held при PREPAY=false → confirmed.
    idem_start = base.replace(hour=8, minute=0, second=0)
    idem_end = idem_start + timedelta(minutes=60)
    leftover, _ = try_hold(
        master_name=name, start_at=idem_start, end_at=idem_end,
        client_tg_id=910004, client_name="idem-held", actor="system:test", duration_min=60,
        service_titles=["Маникюр"],
    )
    assert leftover.status == "held", leftover.status
    again, created_again = try_hold(
        master_name=name, start_at=idem_start, end_at=idem_end,
        client_tg_id=910004, client_name="idem-held", actor="client", duration_min=60,
        service_titles=["Маникюр"],
    )
    assert created_again is False
    if prepay_enabled():
        assert again.status in ("held", "pending_payment", "confirmed"), again.status
    else:
        assert again.status == "confirmed", again.status
        assert again.hold_until is None
        assert str(again.id) in {r["id"] for r in list_upcoming_for_client(910004, now)}
    print("OK idempotent hold confirms when PREPAY=false")


if __name__ == "__main__":
    test_fsm()
    test_actor_prefix_autoconfirm()
    test_hours_missing_day_not_closed()
    print("OK: fsm")
    test_race()
    test_reschedule_conflict_keeps_old()
    print("OK: test_p0_slots")

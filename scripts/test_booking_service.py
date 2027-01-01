#!/usr/bin/env python3
"""Фасад слота, статусы, Redis-список записей — без Telegram/Neon."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.booking_service import calendar_via_outbox, write_calendar_directly
from database.appointments import normalize_slot_hours, slot_hours
from database.status import is_pg_active, sqlite_status
from handlers.booking import (
    booking_matches,
    drop_booking_from_list,
    upsert_booking_in_list,
)
from handlers.booking_cleanup import cleanup_cancelled_booking, notes_used_design_bonus
from handlers.master import income_from_appointment_rows


def test_status_map() -> None:
    assert sqlite_status("superseded") == "rescheduled"
    assert sqlite_status("expired") == "cancelled"
    assert sqlite_status("confirmed") == "confirmed"
    assert sqlite_status(None) == "confirmed"
    assert is_pg_active("held")
    assert is_pg_active("confirmed")
    assert not is_pg_active("no_show")
    assert not is_pg_active("superseded")


def test_calendar_direct_xor_outbox() -> None:
    via = calendar_via_outbox()
    direct = write_calendar_directly()
    assert via is (not direct)


def test_drop_matches_pg_and_sqlite() -> None:
    pg = "11111111-2222-3333-4444-555555555555"
    sqlite = "abc123deadbe"
    bookings = [
        {"id": sqlite, "pg_appointment_id": pg, "master": "Мария", "datetime_iso": "2026-09-10T10:00:00+03:00"},
        {"id": "other", "master": "Анна", "datetime_iso": "2026-09-10T12:00:00+03:00"},
    ]
    target = {"id": pg, "sqlite_booking_id": sqlite, "master": "Мария",
              "datetime_iso": "2026-09-10T10:00:00+03:00"}
    left = drop_booking_from_list(bookings, target, pg)
    assert len(left) == 1
    assert left[0]["id"] == "other"
    assert booking_matches(bookings[0], pg)
    assert booking_matches(bookings[0], sqlite)


def test_upsert_replaces_same_pg_id() -> None:
    pg = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    first = {"id": "oldhex", "pg_appointment_id": pg, "datetime_iso": "2026-09-10T10:00:00+03:00"}
    second = {"id": "newhex", "pg_appointment_id": pg, "datetime_iso": "2026-09-10T10:00:00+03:00"}
    out = upsert_booking_in_list([first], second)
    assert len(out) == 1
    assert out[0]["id"] == "newhex"


def test_slot_hours_keep_custom():
    assert slot_hours((10, 11, 12)) == (10, 11, 12)
    assert normalize_slot_hours([10, 11, 99], allowed=(10, 11, 12)) == [10, 11]
    assert 11 in normalize_slot_hours([10, 11, 12])


def test_design_bonus_notes():
    assert notes_used_design_bonus(["дизайн-бонус"])
    assert notes_used_design_bonus(["x"], referral_note="бонус подружке") is False
    assert notes_used_design_bonus(["бонус подружке"], referral_note="бонус подружке")


def test_cleanup_drops_pg_and_sqlite_ids():
    class Store:
        def __init__(self):
            self.data = {}

        def get(self, uid):
            return self.data.get(uid)

        def set(self, uid, val):
            self.data[uid] = val

    pg = "11111111-2222-3333-4444-555555555555"
    sqlite = "abc123deadbe"
    store = Store()
    store.set(7, {
        "bookings": [
            {"id": sqlite, "pg_appointment_id": pg, "master": "Мария"},
            {"id": "keep", "master": "Анна"},
        ]
    })
    flags = cleanup_cancelled_booking(
        state_store=store,
        client_id=7,
        row={"id": pg, "sqlite_booking_id": sqlite, "master": "Мария"},
        booking_id=pg,
        db=None,
    )
    assert flags["state_cleaned"]
    left = store.get(7)["bookings"]
    assert len(left) == 1
    assert left[0]["id"] == "keep"


def test_income_from_pg_rows():
    rows = [
        {"status": "confirmed", "services": ["Маникюр", "Дизайн"]},
        {"status": "cancelled", "services": ["Педикюр"]},
        {"status": "completed", "services": ["Маникюр"]},
        {"status": "no_show", "services": ["Маникюр"]},
    ]
    out = income_from_appointment_rows(rows, lambda titles: 3000 if "Маникюр" in titles else 0)
    assert out["visits"] == 2
    assert out["total"] == 6000
    assert out["services"]["Маникюр"] == 2
    assert "Педикюр" not in out["services"]


if __name__ == "__main__":
    test_status_map()
    test_calendar_direct_xor_outbox()
    test_drop_matches_pg_and_sqlite()
    test_upsert_replaces_same_pg_id()
    test_slot_hours_keep_custom()
    test_design_bonus_notes()
    test_cleanup_drops_pg_and_sqlite_ids()
    test_income_from_pg_rows()
    print("OK: test_booking_service")

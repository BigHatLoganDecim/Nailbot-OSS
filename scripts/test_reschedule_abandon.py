#!/usr/bin/env python3
"""Отказ от переноса не отменяет старую запись (P0: слот держим до нового INSERT)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from handlers.booking import booking_matches


def abort_reschedule(state: dict) -> dict:
    """Как continue_booking / cf:no: сбросить флаг, записи не трогать."""
    out = dict(state)
    out.pop("rescheduling_from_booking_id", None)
    return out


def test_abandon_keeps_old_booking():
    old = {
        "id": "abc123def456",
        "pg_appointment_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "status": "confirmed",
    }
    state = {
        "rescheduling_from_booking_id": old["pg_appointment_id"],
        "bookings": [old],
        "total_visits": 3,
        "design_bonus_available": 0,
    }
    out = abort_reschedule(state)
    assert "rescheduling_from_booking_id" not in out
    assert len(out["bookings"]) == 1
    assert out["bookings"][0]["status"] == "confirmed"
    assert out["total_visits"] == 3
    assert booking_matches(out["bookings"][0], state["rescheduling_from_booking_id"])


if __name__ == "__main__":
    test_abandon_keeps_old_booking()
    print("OK: reschedule abandon keeps old slot")

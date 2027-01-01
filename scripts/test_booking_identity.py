#!/usr/bin/env python3
"""Кнопка «Мои записи» несёт PG UUID, Redis хранит короткий sqlite id."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from handlers.booking import booking_id_set, booking_matches


PG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SHORT = "abc123def456"


def test_pg_uuid_finds_redis_row():
    redis_row = {
        "id": SHORT,
        "pg_appointment_id": PG,
        "sqlite_booking_id": SHORT,
    }
    assert booking_matches(redis_row, PG)
    assert booking_matches(redis_row, SHORT)
    assert not booking_matches(redis_row, "other")
    assert booking_id_set(redis_row) == {PG, SHORT}


def test_pg_list_row_matches_button():
    pg_row = {"id": PG, "sqlite_booking_id": SHORT}
    assert booking_matches(pg_row, PG)
    assert booking_matches(pg_row, SHORT)


def test_empty_safe():
    assert not booking_matches(None, PG)
    assert not booking_matches({"id": SHORT}, None)
    assert booking_id_set(None) == set()


if __name__ == "__main__":
    test_pg_uuid_finds_redis_row()
    test_pg_list_row_matches_button()
    test_empty_safe()
    print("OK: booking identity")

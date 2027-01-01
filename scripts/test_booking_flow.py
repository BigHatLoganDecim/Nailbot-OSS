#!/usr/bin/env python3
"""Сценарии записи: профиль, лок, напоминания, «как обычно» — без Telegram/Neon."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from handlers.booking import (
    BOOKING_DIALOG_STEPS,
    REMINDER_HOURS,
    client_profile_from,
    format_reminder_time,
    idle_dialog_fields,
    last_usual_booking,
    reminder_when_label,
    send_client_reminder,
    slot_lock_blocks_other,
    upsert_booking_in_list,
)


def test_profile_survives_new_dialog():
    prev = {
        "step": "idle",
        "card": {"name": "Анна", "notes": "", "birthday": "", "tags": [], "phone": "+7999"},
        "referred_by": 42,
        "referral_used": False,
        "design_bonus_available": 1,
        "referrals_brought_count": 3,
        "bookings": [{"id": "x", "status": "confirmed"}],
        "total_visits": 5,
        "pdn_consent": True,
    }
    state = client_profile_from(prev)
    state.update(idle_dialog_fields("choose_master"))
    assert state["card"]["name"] == "Анна"
    assert state["card"]["phone"] == "+7999"
    assert state["referred_by"] == 42
    assert state["design_bonus_available"] == 1
    assert state["bookings"][0]["id"] == "x"
    assert state["total_visits"] == 5
    assert state["pdn_consent"] is True
    assert state["step"] == "choose_master"
    assert state["master"] is None


def test_last_usual_skips_cancelled():
    bookings = [
        {"id": "1", "status": "confirmed", "services": ["Маникюр"], "master": "Мария"},
        {"id": "2", "status": "cancelled", "services": ["Педикюр"], "master": "Мария"},
        {"id": "3", "status": "rescheduled", "services": ["Маникюр"], "master": "Мария"},
    ]
    last = last_usual_booking(bookings)
    assert last is not None
    assert last["id"] == "1"


def test_same_user_lock_not_conflict():
    assert not slot_lock_blocks_other(None, 7)
    assert not slot_lock_blocks_other("7", 7)
    assert slot_lock_blocks_other("9", 7)


def test_reminder_hours_and_moscow_time():
    assert REMINDER_HOURS == (24, 2)
    assert "2 часа" in reminder_when_label(2)
    assert "завтра" in reminder_when_label(24)
    utc = datetime(2026, 9, 10, 11, 0, tzinfo=timezone.utc)
    assert format_reminder_time(utc) == "10.09 14:00"


def test_outbox_reminder_has_buttons():
    class Bot:
        def __init__(self):
            self.sent = []

        def send_message(self, chat_id, text, reply_markup=None, **_kw):
            self.sent.append((chat_id, text, reply_markup))

    bot = Bot()
    bid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    send_client_reminder(
        bot, 100,
        {
            "id": bid,
            "master": "Мария",
            "services": ["Маникюр"],
            "datetime_iso": "2026-09-10T11:00:00+00:00",
            "status": "confirmed",
        },
        2,
    )
    assert len(bot.sent) == 1
    chat_id, text, markup = bot.sent[0]
    assert chat_id == 100
    assert "Мария" in text
    assert "14:00" in text
    assert "2 часа" in text
    assert markup is not None
    data = [btn.callback_data for row in markup.keyboard for btn in row]
    assert f"rm:yes:{bid}" in data
    assert f"rm:cancel:{bid}" in data


def test_dialog_steps_known():
    assert "confirm" in BOOKING_DIALOG_STEPS
    assert "idle" not in BOOKING_DIALOG_STEPS


def test_idempotent_upsert_keeps_one_row():
    pg = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    state_list = [{"id": "first", "pg_appointment_id": pg}]
    again = {"id": "second", "pg_appointment_id": pg, "status": "confirmed"}
    out = upsert_booking_in_list(state_list, again)
    assert len(out) == 1
    assert out[0]["id"] == "second"


if __name__ == "__main__":
    test_profile_survives_new_dialog()
    test_last_usual_skips_cancelled()
    test_same_user_lock_not_conflict()
    test_reminder_hours_and_moscow_time()
    test_outbox_reminder_has_buttons()
    test_dialog_steps_known()
    test_idempotent_upsert_keeps_one_row()
    print("OK: booking flow")

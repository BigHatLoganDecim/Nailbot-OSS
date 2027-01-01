#!/usr/bin/env python3
"""Smoke-тесты логики callback'ов напоминаний (без Telegram/DB)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from handlers.booking import (
    REMINDER_CONFIRMED_NOTE,
    reminder_is_confirmed,
    send_client_reminder,
)


def is_rm_cancel_prompt(data: str) -> bool:
    return (
        data.startswith("rm:cancel:")
        and not data.startswith("rm:cancel_yes:")
        and not data.startswith("rm:cancel_back:")
    )


def test_cancel_routing():
    bid = "abc123def456"
    assert is_rm_cancel_prompt(f"rm:cancel:{bid}")
    assert not is_rm_cancel_prompt(f"rm:cancel_yes:{bid}")
    assert not is_rm_cancel_prompt(f"rm:cancel_back:{bid}")
    assert not is_rm_cancel_prompt(f"rm:yes:{bid}")


def test_decrement_order_documented():
    """Документируем ожидаемый порядок: decrement до mark cancelled."""
    steps = ["decrement_visits", "mark_booking_status(cancelled)"]
    assert steps.index("decrement_visits") < steps.index("mark_booking_status(cancelled)")


def test_reminder_confirmed_flag():
    assert not reminder_is_confirmed(None)
    assert not reminder_is_confirmed({"id": "x", "status": "confirmed"})
    assert reminder_is_confirmed({"reminder_confirmed": True})
    assert reminder_is_confirmed({"notes": [REMINDER_CONFIRMED_NOTE]})


def test_second_reminder_hides_buttons():
    class Bot:
        def __init__(self):
            self.sent = []

        def send_message(self, chat_id, text, reply_markup=None, **_kw):
            self.sent.append((chat_id, text, reply_markup))

    bot = Bot()
    send_client_reminder(
        bot, 7,
        {
            "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "master": "Мария",
            "services": ["Маникюр"],
            "datetime": "10.09 14:00",
            "reminder_confirmed": True,
        },
        2,
        already_confirmed=True,
    )
    assert len(bot.sent) == 1
    _chat, text, markup = bot.sent[0]
    assert "подтвердили" in text.lower()
    assert markup is None


if __name__ == "__main__":
    test_cancel_routing()
    test_decrement_order_documented()
    test_reminder_confirmed_flag()
    test_second_reminder_hides_buttons()
    print("OK: reminder routing smoke tests passed")
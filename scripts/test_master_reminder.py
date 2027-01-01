#!/usr/bin/env python3
"""Адрес в напоминании клиенту и пинг мастеру за 24 ч, 2 ч и 1 ч. Без базы."""
from __future__ import annotations

import inspect
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


class Bot:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.sent.append((chat_id, text, reply_markup, kw))


def test_hours() -> None:
    from handlers.booking import (
        MASTER_REMINDER_HOURS,
        REMINDER_HOURS,
        future_reminder_hours,
        master_reminder_label,
    )

    assert REMINDER_HOURS == (24, 2)
    assert MASTER_REMINDER_HOURS == (24, 2, 1)
    assert master_reminder_label(24) == "за 24 часа"
    assert master_reminder_label(2) == "за 2 часа"
    assert master_reminder_label(1) == "за час"
    start = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    assert future_reminder_hours(start, start - timedelta(hours=30), MASTER_REMINDER_HOURS) == (24, 2, 1)
    assert future_reminder_hours(start, start - timedelta(hours=3), MASTER_REMINDER_HOURS) == (2, 1)
    assert future_reminder_hours(start, start - timedelta(minutes=30), MASTER_REMINDER_HOURS) == ()
    assert 24 not in future_reminder_hours(start, start - timedelta(hours=24), MASTER_REMINDER_HOURS)


def test_client_reminder_links_address() -> None:
    from handlers.booking import send_client_reminder
    from utils import load_knowledge

    sys.modules[__name__].kb = load_knowledge(str(ROOT / "knowledge.md"))
    bot = Bot()
    bid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    send_client_reminder(
        bot, 100,
        {
            "id": bid,
            "master": "Мария",
            "services": ["Маникюр"],
            "datetime_iso": "2026-09-10T11:00:00+00:00",
        },
        24,
    )
    chat_id, text, markup, kw = bot.sent[0]
    assert chat_id == 100
    assert "завтра" in text
    assert "Мария" in text
    assert "Маникюр" in text
    assert "14:00" in text
    assert "ул. Примерная, д. 1 (демо)" in text
    assert "yandex.ru/maps/?text=" in text
    assert kw["parse_mode"] == "HTML"
    assert kw["disable_web_page_preview"] is True
    data = [btn.callback_data for row in markup.keyboard for btn in row]
    assert f"rm:yes:{bid}" in data
    assert f"rm:cancel:{bid}" in data


def test_master_reminder_has_no_buttons() -> None:
    from handlers.booking import send_master_reminder

    bot = Bot()
    send_master_reminder(
        bot, 100000001,
        {
            "master": "Анна",
            "client_name": "Тестовый клиент",
            "client_phone": "+79990001122",
            "services": ["Маникюр"],
            "datetime": "25.11 15:00",
        },
        1,
    )
    _chat, text, markup, kw = bot.sent[0]
    assert markup is None
    assert "за час" in text
    assert "за 24" not in text
    assert "Тестовый клиент" in text
    assert "+79990001122" in text
    assert "Маникюр" in text
    assert "25.11 15:00" in text
    assert "Примерная" in text
    assert "yandex.ru/maps/?text=" in text
    assert "Подтверждаю" not in text
    assert kw["disable_web_page_preview"] is True


def test_enqueue_survives_walkin_and_cancel() -> None:
    from database.appointments import (
        MASTER_SOON_KIND,
        NOTIFY_KINDS_ON_CANCEL,
        _enqueue_master_reminders,
        _enqueue_reminders,
        ensure_master_reminders,
    )
    from database.worker import process_outbox, tick

    assert MASTER_SOON_KIND == "notify_master_soon"
    assert MASTER_SOON_KIND in NOTIFY_KINDS_ON_CANCEL
    src = inspect.getsource(_enqueue_reminders)
    call = [ln for ln in src.splitlines() if "_enqueue_master_reminders(session, appt)" in ln]
    assert call and call[-1].startswith("    _enqueue_master_reminders")
    master_src = inspect.getsource(_enqueue_master_reminders)
    assert "tg <= 0" in master_src
    assert "MASTER_SOON_KIND" in master_src
    has_src = inspect.getsource(
        __import__("database.appointments", fromlist=["_outbox_has_reminder"])._outbox_has_reminder
    )
    assert "payload.contains" in has_src
    assert "status" not in has_src
    assert "ensure_master_reminders" in inspect.getsource(tick)
    assert 'kind == "notify_master_soon"' in inspect.getsource(process_outbox)
    soon = inspect.getsource(
        __import__("database.worker", fromlist=["_notify_master_soon"])._notify_master_soon
    )
    assert 'status != "confirmed"' in soon
    assert "chat_id <= 0" in soon
    assert "raise" not in soon.split("chat_id <= 0", 1)[1]
    assert "pg_enabled" in inspect.getsource(ensure_master_reminders)


if __name__ == "__main__":
    test_hours()
    test_client_reminder_links_address()
    test_master_reminder_has_no_buttons()
    test_enqueue_survives_walkin_and_cancel()
    print("ok")

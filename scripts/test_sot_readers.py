#!/usr/bin/env python3
"""Смешанные источники после Postgres: график, дайджест, отзыв, карточки, stats."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def test_format_month_map_ignores_knowledge():
    from database.appointments import format_month_map_text

    mmap = {
        "2026-09-12": [12, 14],
        "2026-09-13": [12, 14],
        "2026-09-14": [],
    }
    text = format_month_map_text(2026, 9, mmap)
    assert "сентябрь 2026" in text
    assert "12–13: 12:00, 14:00" in text
    assert "выходные: 14" in text
    assert "2026-09-03" not in text
    assert format_month_map_text(2026, 9, {}) == ""


def test_review_prompt_skips_cancelled():
    from handlers.booking import review_prompt_allowed, send_client_review_prompt

    assert review_prompt_allowed({"status": "confirmed"})
    assert review_prompt_allowed({"status": "completed"})
    assert review_prompt_allowed({})  # нет статуса = как confirmed
    assert not review_prompt_allowed({"status": "cancelled"})
    assert not review_prompt_allowed({"status": "superseded"})
    assert not review_prompt_allowed({"status": "no_show"})
    assert not review_prompt_allowed({"status": "expired"})
    assert not review_prompt_allowed(None)

    class Bot:
        def __init__(self):
            self.sent = []

        def send_message(self, *a, **k):
            self.sent.append((a, k))

    bot = Bot()
    send_client_review_prompt(bot, 1, {"status": "cancelled", "id": "x"})
    assert bot.sent == []
    send_client_review_prompt(
        bot, 1,
        {"status": "confirmed", "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
         "master": "Мария", "services": ["Маникюр"]},
    )
    assert len(bot.sent) == 1


def test_booking_stats_from_rows():
    from database.appointments import booking_stats_from_rows

    rows = [
        {"status": "confirmed", "master": "Мария", "client_tg_id": 1, "services": ["Маникюр"]},
        {"status": "held", "master": "Мария", "client_tg_id": 2, "services": ["Маникюр"]},
        {"status": "completed", "master": "Анна", "client_tg_id": 1, "services": ["Педикюр"]},
        {"status": "cancelled", "master": "Мария", "client_tg_id": 3, "services": ["Маникюр"]},
        {"status": "confirmed", "master": "Мария", "client_tg_id": 0, "client_phone": "+79991112233",
         "services": ["Маникюр"]},
    ]
    out = booking_stats_from_rows(rows)
    assert out["total_bookings"] == 3  # confirmed+completed, не held/cancelled
    assert out["unique_clients"] == 4
    assert out["by_master"]["Мария"] == 2
    assert out["by_master"]["Анна"] == 1
    assert out["by_service"]["Маникюр"] == 2


def test_merge_card_sees_pg_without_redis():
    from handlers.clients import merge_card_bookings

    pg = [{
        "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "start_at": "2026-09-12T09:00:00+00:00",
        "datetime_iso": "2026-09-12T09:00:00+00:00",
        "client_tg_id": 7,
        "client_name": "Анна",
        "client_phone": "+7999",
        "master": "Мария",
        "services": ["Маникюр"],
        "status": "confirmed",
    }]
    merged = merge_card_bookings([], pg)
    assert len(merged) == 1
    assert merged[0]["client_name"] == "Анна"
    assert merged[0]["master"] == "Мария"


def test_phone_key_normalizes():
    from database.appointments import phone_key

    assert phone_key("+7 999 211-22-33") == "9992112233"
    assert phone_key("89992112233") == "9992112233"
    assert phone_key("79992112233") == "9992112233"


def test_schedule_handler_calls_pg():
    text = (ROOT / "handlers" / "info.py").read_text(encoding="utf-8")
    assert "format_live_schedule" in text
    assert "schedule_one_liner" in text


def test_digest_calls_list_for_master():
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    assert "def _send_digest_for_master" in text
    assert "list_for_master" in text
    src = text[text.index("def _send_digest_for_master"):]
    src = src[: src.index("def send_morning_digest")]
    assert "list_for_master" in src
    assert "send_morning_digest" in text
    assert "_send_digest_for_master(" in text[text.index("def send_morning_digest"):]


def test_vacation_clear_writes_pg_hours():
    text = (ROOT / "handlers" / "vacation_sick.py").read_text(encoding="utf-8")
    chunk = text[text.index("def cmd_vacation_clear"):]
    chunk = chunk[: chunk.index("def on_vacation_callback")]
    assert "set_hours_on_date" in chunk
    assert "vacation_clear" in chunk


def test_stats_prefers_pg():
    text = (ROOT / "handlers" / "stats.py").read_text(encoding="utf-8")
    assert "booking_stats_from_rows" in text
    assert "list_since" in text
    assert "Google Calendar — зеркало" in text or "зеркало, в цифры не входит" in text


def test_add_booking_uses_overlay():
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    chunk = text[text.index("def cmd_add_booking"):]
    chunk = chunk[: chunk.index("def on_master_cancel")]
    assert "overlay_services" in chunk


def test_review_impl_reloads():
    text = (ROOT / "handlers" / "booking.py").read_text(encoding="utf-8")
    chunk = text[text.index("def send_review_prompt_impl"):]
    chunk = chunk[: chunk.index("def _schedule_review")]
    assert "_reload_booking_from_db" in chunk
    assert "review_prompt_allowed" in chunk


if __name__ == "__main__":
    test_format_month_map_ignores_knowledge()
    test_review_prompt_skips_cancelled()
    test_booking_stats_from_rows()
    test_merge_card_sees_pg_without_redis()
    test_phone_key_normalizes()
    test_schedule_handler_calls_pg()
    test_digest_calls_list_for_master()
    test_vacation_clear_writes_pg_hours()
    test_stats_prefers_pg()
    test_add_booking_uses_overlay()
    test_review_impl_reloads()
    print("OK: test_sot_readers")

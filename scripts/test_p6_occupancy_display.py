#!/usr/bin/env python3
"""Прогон 6: occupancy не читает Google при PG; время Москва; walk-in без Перенести.

Without DATABASE_URL: unit + source.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


def test_occupancy_busy_pg_on_never_google() -> None:
    text = (ROOT / "services" / "slots.py").read_text(encoding="utf-8")
    chunk = text[text.index("def occupancy_busy"):]
    chunk = chunk[: chunk.index("def allowed_slot_hours")]
    pg_branch = chunk[: chunk.index("svc = ctx.calendar_service()")]
    assert "if pg_enabled()" in pg_branch
    assert "busy_intervals" in pg_branch
    assert "(day_start, day_end)" in pg_branch
    assert "return []" not in pg_branch
    assert "get_busy_intervals" not in pg_branch
    google_branch = chunk[chunk.index("svc = ctx.calendar_service()"):]
    assert "get_busy_intervals" in google_branch


def test_occupancy_busy_pg_error_closes_day() -> None:
    import datetime as dt
    from zoneinfo import ZoneInfo

    import database.appointments as appt
    import database.pg as pg
    from services.calendar import slot_is_free
    from services.slots import create

    tz = ZoneInfo("Europe/Moscow")

    class _Kb:
        services = []
        settings = {
            "fixed_slot_hours": [10, 12, 14, 16, 18, 20],
            "date_picker_max_days": 14,
            "min_hours_before_booking": 3,
            "default_service_duration_min": 60,
            "slot_duration_min": 60,
        }

    class _Ctx:
        kb = _Kb()

        def now_moscow(self):
            return dt.datetime(2026, 10, 5, 8, tzinfo=tz)

        def moscow_tz(self):
            return tz

        def calendar_service(self):
            raise AssertionError("Google must stay unread while PG is on")

        def get_busy_intervals(self, *args, **kwargs):
            raise AssertionError("Google must stay unread while PG is on")

        def slot_is_free(self, busy, start, end):
            return slot_is_free(busy, start, end)

    class _Master:
        name = "Мария"
        work_hours = "10:00-22:00"
        work_hours_weekday = "10:00-22:00"
        work_hours_weekend = "10:00-22:00"
        # День открыт в knowledge; PG occupancy падает → слотов на кнопках нет
        work_dates = "2026-10-06"
        open_slots = {"2026-10-06": (10, 12, 14, 16, 18, 20)}

    api = create(_Ctx())
    real_enabled = pg.pg_enabled
    real_busy = appt.busy_intervals
    real_hours = appt.hours_on_date
    pg.pg_enabled = lambda: True
    appt.hours_on_date = lambda *args, **kwargs: None

    def boom(*args, **kwargs):
        raise RuntimeError("failed to resolve host example.aivencloud.com")

    appt.busy_intervals = boom
    try:
        text, kb = api["time_picker_kb"]("2026-10-06", _Master(), [])
        callbacks = [
            btn.callback_data
            for row in kb.keyboard
            for btn in row
        ]
        assert not any(cb.startswith("dt:t:") for cb in callbacks), callbacks
        assert "нет доступных окон" in text
    finally:
        pg.pg_enabled = real_enabled
        appt.busy_intervals = real_busy
        appt.hours_on_date = real_hours


def test_format_appt_when_moscow() -> None:
    from handlers.master import format_appt_when_moscow, iso_to_moscow

    local = iso_to_moscow("2026-10-06T07:00:00+00:00")
    wall = local.strftime("%d.%m.%Y %H:%M")
    assert wall == "06.10.2026 10:00"
    assert "07:00" not in wall
    months = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    notice = f"{local.day} {months[local.month - 1]} в {local.strftime('%H:%M')}"
    assert notice == "6 октября в 10:00"
    assert "07:00" not in notice
    assert iso_to_moscow("2026-10-06T07:00:00Z").strftime("%H:%M") == "10:00"

    assert format_appt_when_moscow({
        "start_at": "2026-09-16T07:00:00+00:00",
    }) == "16.09 10:00"
    assert format_appt_when_moscow({
        "datetime_iso": "2026-09-16T07:00:00Z",
    }) == "16.09 10:00"
    assert format_appt_when_moscow({
        "datetime": "16 сентября в 10:00",
        "start_at": "2026-09-16T07:00:00+00:00",
    }) == "16 сентября в 10:00"
    assert format_appt_when_moscow(None) == "—"
    assert format_appt_when_moscow({}, fallback="запланированное время") == (
        "запланированное время"
    )


def test_walkin_reschedule_hidden_source() -> None:
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    send = text[text.index("def _send_master_appointments"):]
    send = send[: send.index("def _master_range")]
    assert "master_reschedule_client_tg(row) > 0" in send
    assert "🔄 Перенести" in send
    start = text[text.index("def _start_master_reschedule"):]
    start = start[: start.index("def on_master_reschedule_pick")]
    assert "master_reschedule_client_tg(row) <= 0" in start
    assert start.index("master_reschedule_client_tg") < start.index("master_reschedule_id")
    assert "format_appt_when_moscow" in start
    pa = text[text.index("def on_pg_appointment_action"):]
    pa = pa[: pa.index("def _is_master_or_admin")]
    assert "format_appt_when_moscow" in pa
    mc = text[text.index("def on_master_cancel"):]
    mc = mc[: mc.index("@bot.callback_query_handler")]
    assert "format_appt_when_moscow" in mc


def test_sick_vacation_and_cards_print_moscow() -> None:
    """Подписи отпуска, болезни и карточки берут iso_to_moscow, не сырой UTC."""
    vac = (ROOT / "handlers" / "vacation_sick.py").read_text(encoding="utf-8")
    for needle in (
        't_str = dt.strftime("%d.%m %H:%M")',
        'when_str = f"{dt.day} {months_full[dt.month - 1]} в {dt.strftime(\'%H:%M\')}"',
        'time_str = dt.strftime("%H:%M")',
    ):
        start = 0
        found = 0
        while True:
            idx = vac.find(needle, start)
            if idx < 0:
                break
            found += 1
            window = vac[max(0, idx - 250):idx]
            assert "iso_to_moscow" in window, needle
            start = idx + len(needle)
        assert found >= 1, needle
    assert vac.count('dt = iso_to_moscow(') >= 4

    cards = (ROOT / "handlers" / "clients.py").read_text(encoding="utf-8")
    assert cards.count("iso_to_moscow(") >= 3
    for needle in (
        'next_str = f"{dt.strftime(\'%d.%m.%Y %H:%M\')}',
        'd = dt.strftime("%d.%m.%Y %H:%M")',
        'when = dt.strftime("%d.%m.%Y %H:%M")',
    ):
        idx = cards.index(needle)
        window = cards[max(0, idx - 900):idx]
        assert "iso_to_moscow" in window, needle


if __name__ == "__main__":
    test_occupancy_busy_pg_on_never_google()
    test_occupancy_busy_pg_error_closes_day()
    test_format_appt_when_moscow()
    test_walkin_reschedule_hidden_source()
    test_sick_vacation_and_cards_print_moscow()
    print("OK: test_p6_occupancy_display")

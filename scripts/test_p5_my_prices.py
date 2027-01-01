#!/usr/bin/env python3
"""Прогон 5: /my stale reschedule banner, прайс overlay, допы 0 мин.

Without DATABASE_URL: unit + source. PG не нужен.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


def test_parse_duration_dash_is_zero() -> None:
    from database.appointments import _parse_duration_min

    assert _parse_duration_min("—") == 0
    assert _parse_duration_min("") == 0
    assert _parse_duration_min("120 мин") == 120
    assert _parse_duration_min("90") == 90


def test_overlay_addon_and_from_price() -> None:
    from utils import Service
    from services import catalog

    kb_svcs = [
        Service(name="Маникюр с покрытием", price="2800 ₽", duration="120 мин",
                masters=["Мария"], category="Маникюр"),
        Service(name="Ремонт 1 ногтя", price="150 ₽", duration="—",
                masters=["Мария"], category="Дополнительно"),
        Service(name="Сложный дизайн", price="от 1000 ₽", duration="30 мин",
                masters=["Мария"], category="Дизайн"),
    ]
    catalog.pg_rows_by_title = lambda name: {  # type: ignore[method-assign]
        "Маникюр с покрытием": {
            "title": "Маникюр с покрытием",
            "price_minor": 280_000,
            "duration_min": 120,
            "is_active": True,
        },
        "Ремонт 1 ногтя": {
            "title": "Ремонт 1 ногтя",
            "price_minor": 15_000,
            "duration_min": 60,  # old seed default
            "is_active": True,
        },
        "Сложный дизайн": {
            "title": "Сложный дизайн",
            "price_minor": 100_000,
            "duration_min": 30,
            "is_active": True,
        },
    }
    live = catalog.overlay_services(kb_svcs, "Мария")
    repair = next(s for s in live if s.name == "Ремонт 1 ногтя")
    assert repair.duration == "—", repair.duration
    design = next(s for s in live if s.name == "Сложный дизайн")
    assert design.price == "от 1000 ₽", design.price

    catalog.pg_rows_by_title = lambda name: {  # type: ignore[method-assign]
        "Сложный дизайн": {
            "title": "Сложный дизайн",
            "price_minor": 150_000,
            "duration_min": 30,
            "is_active": True,
        },
    }
    live2 = catalog.overlay_services(
        [Service(name="Сложный дизайн", price="от 1000 ₽", duration="30 мин",
                 masters=["Мария"], category="Дизайн")],
        "Мария",
    )
    assert live2[0].price == "1 500 ₽", live2[0].price


def test_duration_minutes_addon_not_plus_sixty() -> None:
    from utils import Service
    from services import catalog

    kb_svcs = [
        Service(name="Маникюр с покрытием", price="2800 ₽", duration="120 мин",
                masters=["Мария"], category="Маникюр"),
        Service(name="Ремонт 1 ногтя", price="150 ₽", duration="—",
                masters=["Мария"], category="Дополнительно"),
    ]
    catalog.pg_rows_by_title = lambda name: {  # type: ignore[method-assign]
        "Маникюр с покрытием": {
            "title": "Маникюр с покрытием",
            "price_minor": 280_000,
            "duration_min": 120,
            "is_active": True,
        },
        "Ремонт 1 ногтя": {
            "title": "Ремонт 1 ногтя",
            "price_minor": 15_000,
            "duration_min": 0,
            "is_active": True,
        },
    }
    n = catalog.duration_minutes(
        ["Маникюр с покрытием", "Ремонт 1 ногтя"], kb_svcs, "Мария", default=60,
    )
    assert n == 120, n

    catalog.pg_rows_by_title = lambda name: {  # type: ignore[method-assign]
        "Маникюр с покрытием": {
            "title": "Маникюр с покрытием",
            "price_minor": 280_000,
            "duration_min": 120,
            "is_active": True,
        },
        "Ремонт 1 ногтя": {
            "title": "Ремонт 1 ногтя",
            "price_minor": 15_000,
            "duration_min": 60,
            "is_active": True,
        },
    }
    n2 = catalog.duration_minutes(
        ["Маникюр с покрытием", "Ремонт 1 ногтя"], kb_svcs, "Мария", default=60,
    )
    assert n2 == 120, n2


def test_duration_minutes_addon_only_uses_default() -> None:
    """Только «—» занимает default, а не точку. Маникюр + «—» остаётся 120. Дизайн 30 остаётся 30."""
    from utils import Service
    from services import catalog

    kb_svcs = [
        Service(name="Маникюр с покрытием", price="2800 ₽", duration="120 мин",
                masters=["Мария"], category="Маникюр"),
        Service(name="Снятие покрытия и опил формы", price="800 ₽", duration="—",
                masters=["Мария"], category="Ремонт и уход"),
        Service(name="Сложный дизайн", price="от 1000 ₽", duration="30 мин",
                masters=["Мария"], category="Дизайн ногтей"),
    ]
    catalog.pg_rows_by_title = lambda name: {  # type: ignore[method-assign]
        "Маникюр с покрытием": {"duration_min": 120, "price_minor": 280_000, "is_active": True},
        "Снятие покрытия и опил формы": {"duration_min": 0, "price_minor": 80_000, "is_active": True},
        "Сложный дизайн": {"duration_min": 30, "price_minor": 100_000, "is_active": True},
    }
    only = catalog.duration_minutes(
        ["Снятие покрытия и опил формы"], kb_svcs, "Мария", default=60,
    )
    assert only == 60, only
    with_main = catalog.duration_minutes(
        ["Маникюр с покрытием", "Снятие покрытия и опил формы"], kb_svcs, "Мария", default=60,
    )
    assert with_main == 120, with_main
    design = catalog.duration_minutes(
        ["Сложный дизайн"], kb_svcs, "Мария", default=60,
    )
    assert design == 30, design


def test_stale_reschedule_hides_banner() -> None:
    from handlers.booking import build_my_bookings_message, clear_stale_reschedule_id

    old = "11111111-1111-1111-1111-111111111111"
    new = "22222222-2222-2222-2222-222222222222"
    upcoming = [({
        "id": new,
        "pg_appointment_id": new,
        "master": "Мария",
        "services": ["Маникюр"],
        "datetime": "20 сентября в 12:00",
    }, None)]
    assert clear_stale_reschedule_id(upcoming, old) is None
    text, kb = build_my_bookings_message(upcoming, resched_id=old, total_visits=5)
    assert "процессе переноса" not in text, text
    assert "переносится" not in text, text
    assert "Мария" in text
    assert "Записаться ещё" in str(kb.to_dict())

    live_text, _ = build_my_bookings_message(
        [({
            "id": old,
            "master": "Мария",
            "services": ["Маникюр"],
            "datetime": "20 сентября в 12:00",
        }, None)],
        resched_id=old,
    )
    assert "процессе переноса" in live_text

    empty, empty_kb = build_my_bookings_message([], resched_id=old, past_count=3)
    assert "процессе переноса" not in empty
    assert "3 визитов" in empty
    assert "Записаться" in str(empty_kb.to_dict())


def test_late_cancel_note_hides_prepay_when_off() -> None:
    from handlers.booking import late_cancel_note

    assert "предоплат" not in late_cancel_note(late=True, prepay=False)
    assert "предоплат" not in late_cancel_note(late=True, prepay=False, html=True)
    assert "предоплат" in late_cancel_note(late=True, prepay=True)
    assert late_cancel_note(late=False, prepay=True) == ""


def test_source_guards() -> None:
    booking = (ROOT / "handlers" / "booking.py").read_text(encoding="utf-8")
    assert "def build_my_bookings_message" in booking
    assert "clear_stale_reschedule_id" in booking
    assert "late_cancel_note" in booking
    # PG /my больше не мержит список в Redis
    pg_chunk = booking[booking.index("if pg_ok:"):]
    pg_chunk = pg_chunk[: pg_chunk.index("return")]
    assert "merged" not in pg_chunk
    assert "save_state" not in pg_chunk or "rescheduling_from_booking_id" in booking[
        booking.index("def _send_my_list"):
    ]
    assert "предоплата (если была) не возвращается" not in booking.split(
        "def late_cancel_note"
    )[0]
    info = (ROOT / "handlers" / "info.py").read_text(encoding="utf-8")
    assert "format_price_index" in info
    assert "resolve_price_screen" in info
    assert 'callback_data="px:home"' in info
    assert 'callback_data="empty:book"' in info
    master = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    assert "PRICE_LIST_MAX_ROWS" in master
    assert "rows[:28]" not in master
    assert "max(0, min(480, n))" in master
    appt = (ROOT / "database" / "appointments.py").read_text(encoding="utf-8")
    assert "default: int = 0" in appt
    assert "existing.duration_min = 0" in appt
    assert "do not touch price_minor" in appt


def test_format_price_line_omits_dash() -> None:
    from services.catalog import format_price_line

    assert "(—)" not in format_price_line("Ремонт 1 ногтя", "150 ₽", "—")
    assert "(120 мин)" in format_price_line("Маникюр", "2800 ₽", "120 мин")


def test_client_price_list_readable() -> None:
    from utils import Service, load_knowledge
    from services.catalog import format_client_price_list, format_price_rub, pretty_price

    assert format_price_rub(220_000) == "2 200 ₽"
    assert pretty_price("2800 ₽") == "2 800 ₽"
    assert pretty_price("от 1000 ₽") == "от 1 000 ₽"

    kb = load_knowledge(str(ROOT / "knowledge.md"))
    text = format_client_price_list(
        kb.services,
        brand=kb.brand.get("name", "Salon"),
        categories=dict(kb.categories),
    )
    assert "Дополнительно к маникюру" not in text
    assert "💅 Маникюр" in text
    assert "👣 Педикюр" in text
    assert "📐 Наращивание и моделирование" in text
    assert "🛠 Ремонт и уход" in text
    assert "🎨 Дизайн ногтей" in text
    assert "2 200 ₽" in text
    assert "(+ доп. время)" not in text
    assert "Слайдеры / Стемпинг" in text
    assert "Слайдеры стемпинг (1 ноготь)" not in text
    assert "особенно выгодно" not in text
    assert "+30 мин" in text
    assert "(—)" not in text
    assert "1 ноготь" in text
    assert "все ногти" in text

    pair = format_client_price_list(
        [
            Service(name="Френч (1 ноготь)", price="150 ₽", duration="—",
                    masters=["Мария"], category="Дизайн ногтей"),
            Service(name="Френч (все ногти)", price="700 ₽", duration="—",
                    masters=["Мария"], category="Дизайн ногтей"),
        ],
        brand="Luna Studio",
        categories={"Дизайн ногтей": "🎨"},
    )
    assert "Френч (1 ноготь)" not in pair
    assert "особенно выгодно" not in pair
    assert "1 ноготь · <b>150 ₽</b>" in pair
    assert "все ногти · <b>700 ₽</b>" in pair


def test_price_editor_cap_covers_knowledge() -> None:
    from handlers.master import PRICE_LIST_MAX_ROWS

    kb = (ROOT / "knowledge.md").read_text(encoding="utf-8")
    svc_n = 0
    in_svc = False
    for line in kb.splitlines():
        if line.startswith("## Услуги"):
            in_svc = True
            continue
        if in_svc and line.startswith("## "):
            break
        if in_svc and line.startswith("- ") and " | " in line:
            svc_n += 1
    assert svc_n > 0
    assert PRICE_LIST_MAX_ROWS >= svc_n
    assert PRICE_LIST_MAX_ROWS > 28


if __name__ == "__main__":
    test_parse_duration_dash_is_zero()
    test_overlay_addon_and_from_price()
    test_duration_minutes_addon_not_plus_sixty()
    test_duration_minutes_addon_only_uses_default()
    test_stale_reschedule_hides_banner()
    test_late_cancel_note_hides_prepay_when_off()
    test_source_guards()
    test_format_price_line_omits_dash()
    test_client_price_list_readable()
    test_price_editor_cap_covers_knowledge()
    print("OK p5 my/prices")

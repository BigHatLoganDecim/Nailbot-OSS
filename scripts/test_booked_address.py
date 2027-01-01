#!/usr/bin/env python3
"""Адрес салона в сообщении после подтверждения записи. Без DATABASE_URL."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


def test_knowledge_parses_salon_address() -> None:
    from utils import load_knowledge

    kb = load_knowledge(str(ROOT / "knowledge.md"))
    assert kb.brand["address"] == "ул. Примерная, д. 1 (демо)"
    for master in kb.masters.values():
        assert master.address == ""


def test_booked_message_links_yandex() -> None:
    from utils import Knowledge, address_maps_line, load_knowledge, resolve_booking_address

    kb = load_knowledge(str(ROOT / "knowledge.md"))
    addr = resolve_booking_address(kb, "Мария")
    line = address_maps_line(addr)
    text = kb.msg(
        "booked",
        master="Мария",
        services="Маникюр",
        datetime="суббота, 14:00",
        address_line=line,
    )
    assert "Запись подтверждена!" in text
    assert "суббота, 14:00" in text
    assert "Мария" in text
    assert "Маникюр" in text
    assert "Ждём вас!" in text
    assert "📍 Адрес:" in text
    assert 'href="https://yandex.ru/maps/?text=' in text
    assert "%20" in text.split('href="', 1)[1].split('"', 1)[0]
    assert "ул. Примерная, д. 1 (демо)" in text


def test_empty_address_omits_line() -> None:
    from utils import Knowledge, Master, address_maps_line, resolve_booking_address

    kb = Knowledge()
    kb.brand["address"] = ""
    kb.masters["Мария"] = Master(name="Мария")
    kb.messages["booked"] = (
        "✅ <b>Запись подтверждена!</b>\n\n"
        "📅 {datetime}\n👤 {master}\n💅 {services}\n"
        "{address_line}Ждём вас!"
    )
    line = address_maps_line(resolve_booking_address(kb, "Мария"))
    assert line == ""
    text = kb.msg(
        "booked",
        master="Мария",
        services="Маникюр",
        datetime="завтра в 12:00",
        address_line=line,
    )
    assert "📍" not in text
    assert "Ждём вас!" in text
    assert "завтра в 12:00" in text
    assert "{" not in text


def test_placeholder_address_is_blank() -> None:
    from utils import address_maps_line, clean_address

    assert clean_address("*(заполнить позже)*") == ""
    assert clean_address("уточняется") == ""
    assert address_maps_line("*(заполнить позже)*") == ""
    assert address_maps_line("") == ""


def test_master_address_overrides_salon() -> None:
    from utils import Knowledge, Master, address_maps_line, resolve_booking_address

    kb = Knowledge()
    kb.brand["address"] = "ул. Примерная, д. 1 (демо)"
    kb.masters["Анна"] = Master(name="Анна", address="ул. Тестовая, д. 2")
    kb.masters["Мария"] = Master(name="Мария")
    assert resolve_booking_address(kb, "Анна") == "ул. Тестовая, д. 2"
    assert resolve_booking_address(kb, "Мария") == "ул. Примерная, д. 1 (демо)"
    line = address_maps_line(resolve_booking_address(kb, "Анна"))
    assert "ул. Тестовая, д. 2" in line
    assert "Примерная" not in line
    assert "yandex.ru/maps/?text=" in line


def test_address_html_is_escaped() -> None:
    from utils import address_maps_line

    line = address_maps_line('ул. <Тест> & "Дом"')
    assert "<Тест>" not in line
    assert "&lt;Тест&gt;" in line
    assert "&amp;" in line
    assert "yandex.ru/maps/?text=" in line


if __name__ == "__main__":
    test_knowledge_parses_salon_address()
    test_booked_message_links_yandex()
    test_empty_address_omits_line()
    test_placeholder_address_is_blank()
    test_master_address_overrides_salon()
    test_address_html_is_escaped()
    print("ok")

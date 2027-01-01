#!/usr/bin/env python3
"""Прогон 14: клиентский прайс — оглавление и разделы. Без DATABASE_URL."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


def _kb():
    from utils import load_knowledge

    return load_knowledge(str(ROOT / "knowledge.md"))


def _icons(kb):
    return dict(kb.categories)


def test_visit_length() -> None:
    from services.catalog import format_visit_length

    assert format_visit_length(60) == "1 ч"
    assert format_visit_length(120) == "2 ч"
    assert format_visit_length(180) == "3 ч"
    assert format_visit_length(240) == "4 ч"
    assert format_visit_length(30) == "30 мин"
    assert format_visit_length(90) == "1 ч 30 мин"
    assert format_visit_length(0) == ""


def test_index_floors_ignore_addons() -> None:
    from services.catalog import format_price_index

    kb = _kb()
    text = format_price_index(
        kb.services,
        brand=kb.brand.get("name", "Salon"),
        categories=_icons(kb),
    )
    assert "Прайс · " + kb.brand.get("name", "Salon") in text
    assert "Одна цена на студию" in text
    assert "<b>💅 Маникюр</b>" in text
    assert "от 2 200 ₽ · 1–2 ч" in text
    assert "от 3 000 ₽ · 1–2 ч" in text
    assert "от 4 000 ₽ · 2–4 ч" in text
    assert "от 150 ₽ · дополнительно" in text
    assert "от 150 ₽ · к визиту" in text
    assert "1 000" not in text
    assert "(+ доп. время)" not in text
    assert len(text) < 4000


def test_sections_split_visits_and_addons() -> None:
    from services.catalog import format_price_section, group_client_prices

    kb = _kb()
    groups = dict(group_client_prices(kb.services))
    manicure = format_price_section("Маникюр", groups["Маникюр"], icon="💅")
    assert "1 ч" in manicure
    assert "2 ч" in manicure
    assert "60 мин" not in manicure
    assert "Основной визит" not in manicure
    assert "Дополнительно" not in manicure
    assert "<b>2 200 ₽</b>" in manicure

    repair = format_price_section("Ремонт и уход", groups["Ремонт и уход"], icon="🛠")
    assert repair.count("Само по себе слот не удлиняет") == 1
    assert "Ремонт 1 ногтя" in repair
    assert "(+ доп. время)" not in repair
    assert "(—)" not in repair
    assert "Основной визит" not in repair

    ext = format_price_section(
        "Наращивание и моделирование",
        groups["Наращивание и моделирование"],
        icon="📐",
    )
    assert "Основной визит" in ext
    assert "Дополнительно" in ext
    assert "4 000 ₽" in ext
    assert "2 ч" in ext
    assert "4 ч" in ext
    assert "Снятие нарощенных и опил формы" in ext
    assert "1 000 ₽" in ext
    visit, addon = ext.split("<b>Дополнительно</b>", 1)
    assert "1 000" not in visit

    design = format_price_section("Дизайн ногтей", groups["Дизайн ногтей"], icon="🎨")
    assert "Слайдеры / Стемпинг" in design
    assert "Слайдеры стемпинг (1 ноготь)" not in design
    assert "1 ноготь · <b>150 ₽</b>" in design
    assert "все ногти · <b>900 ₽</b>" in design
    assert "особенно выгодно" not in design
    assert "+30 мин" in design
    assert "(—)" not in design
    assert "Дополнительно к услуге" in design


def test_single_price_has_no_ot() -> None:
    from utils import Service
    from services.catalog import format_price_index

    text = format_price_index(
        [Service(name="Маникюр", price="2 200 ₽", duration="60 мин",
                 masters=["Мария"], category="Маникюр")],
        brand="Luna Studio",
        categories={"Маникюр": "💅"},
    )
    assert "от 2 200" not in text
    assert "2 200 ₽ · 1 ч" in text


def test_from_price_stays_on_complex_design() -> None:
    from utils import Service
    from services.catalog import format_price_section

    text = format_price_section(
        "Дизайн ногтей",
        [Service(name="Сложный дизайн", price="от 1000 ₽", duration="30 мин",
                 masters=["Мария"], category="Дизайн ногтей")],
        icon="🎨",
    )
    assert "от 1 000 ₽" in text
    assert "+30 мин" in text


def test_html_escapes_service_name() -> None:
    from utils import Service
    from services.catalog import format_price_section

    text = format_price_section(
        "Маникюр",
        [Service(name="A < B & C", price="100 ₽", duration="60 мин",
                 masters=["Мария"], category="Маникюр")],
        icon="💅",
    )
    assert "A &lt; B &amp; C" in text
    assert "A < B" not in text


def test_resolve_screen_and_stale_index() -> None:
    from services.catalog import resolve_price_screen

    kb = _kb()
    icons = _icons(kb)
    brand = kb.brand.get("name", "Salon")
    index, mode = resolve_price_screen(kb.services, "px:home", brand=brand, categories=icons)
    assert mode == "index"
    assert "1–2 ч" in index

    manicure, mode = resolve_price_screen(kb.services, "px:c:0", brand=brand, categories=icons)
    assert mode == "section"
    assert "Маникюр без покрытия" in manicure
    assert "Педикюр" not in manicure

    whole, mode = resolve_price_screen(kb.services, "px:all", brand=brand, categories=icons)
    assert mode == "all"
    assert "💅 Маникюр" in whole
    assert "🎨 Дизайн ногтей" in whole
    assert len(whole) < 4000
    assert "Что говорят клиенты" not in whole

    stale, mode = resolve_price_screen(kb.services, "px:c:99", brand=brand, categories=icons)
    assert mode == "index"
    assert "Прайс ·" in stale

    junk, mode = resolve_price_screen(kb.services, "px:c:nope", brand=brand, categories=icons)
    assert mode == "index"


def test_titles_in_knowledge_unchanged() -> None:
    text = (ROOT / "knowledge.md").read_text(encoding="utf-8")
    assert "Слайдеры стемпинг (1 ноготь)" in text
    assert "Снятие нарощенных и опил формы" in text
    assert "Маникюр с покрытием" in text


def test_master_editor_still_separate() -> None:
    menu = (ROOT / "handlers" / "menu.py").read_text(encoding="utf-8")
    assert 'action == "prices"' in menu
    assert "cmd_edit_prices" in menu
    info = (ROOT / "handlers" / "info.py").read_text(encoding="utf-8")
    assert "px:c:" in info
    assert "format_client_price_list" not in info or "resolve_price_screen" in info
    master = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    assert 'callback_data=f"pr:o:{s[\'id\']}"' in master or "pr:o:" in master


if __name__ == "__main__":
    test_visit_length()
    test_index_floors_ignore_addons()
    test_sections_split_visits_and_addons()
    test_single_price_has_no_ot()
    test_from_price_stays_on_complex_design()
    test_html_escapes_service_name()
    test_resolve_screen_and_stale_index()
    test_titles_in_knowledge_unchanged()
    test_master_editor_still_separate()
    print("OK price menu")

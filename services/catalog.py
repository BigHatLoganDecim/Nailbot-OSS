"""Live service catalog: Postgres overlay on knowledge.md.

knowledge.md is the template (names, categories, which masters).
Postgres `services` is the price list the master edits in the bot.
Client /prices and booking must read Postgres when it is available.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Any

from utils import Service

log = logging.getLogger("nailbot.catalog")


def preferred_master_name(kb: Any) -> str:
    """Чей каталог показывать в /prices: kb.settings.preferred_master, иначе первый в kb."""
    masters = getattr(kb, "masters", None) or {}
    settings = getattr(kb, "settings", None) or {}
    preferred = str(settings.get("preferred_master") or "").strip()
    if preferred and preferred in masters:
        return preferred
    try:
        return next(iter(masters))
    except StopIteration:
        return preferred


def pg_rows_by_title(master_name: str) -> dict[str, dict[str, Any]]:
    if not master_name:
        return {}
    try:
        from database.pg import pg_enabled
        from database.appointments import list_services

        if not pg_enabled():
            return {}
        return {r["title"]: r for r in list_services(master_name)}
    except Exception as e:
        log.warning("pg catalog %s: %s", master_name, e)
        return {}


def format_price_rub(price_minor: int) -> str:
    rub = int(price_minor or 0) // 100
    return f"{rub:,} ₽".replace(",", " ")


def pretty_price(price: str) -> str:
    """Keep optional «от »; insert thousands spaces. «2200 ₽» → «2 200 ₽»."""
    raw = (price or "").strip()
    if not raw:
        return raw
    prefix = ""
    rest = raw
    if rest.lower().startswith("от"):
        prefix = "от "
        rest = rest[2:].lstrip()
    digits = re.sub(r"[^\d]", "", rest.replace("\xa0", " "))
    if not digits:
        return raw
    return f"{prefix}{int(digits):,} ₽".replace(",", " ")


def format_duration_min(duration_min: int, fallback: str = "") -> str:
    n = int(duration_min or 0)
    if n <= 0:
        return fallback or "—"
    return f"{n} мин"


def kb_duration_minutes(duration: str) -> int | None:
    m = re.search(r"(\d+)", duration or "")
    return int(m.group(1)) if m else None


def kb_price_minor(price: str) -> int:
    digits = re.sub(r"[^\d]", "", (price or "").replace("\xa0", " "))
    if not digits:
        return 0
    return int(digits) * 100


_SEED_DEFAULT_MIN = 60


def effective_duration_min(row: dict[str, Any] | None, kb_duration: str = "") -> int:
    """PG minutes. kb without digits stored as 60 (old seed default) → 0."""
    n = int((row or {}).get("duration_min") or 0)
    if kb_duration_minutes(kb_duration) is None and n == _SEED_DEFAULT_MIN:
        return 0
    return n


def overlay_price_text(kb_price: str, price_minor: int) -> str:
    """Keep knowledge «от 1000 ₽» until the master changes the amount."""
    kb_price = (kb_price or "").strip()
    minor = int(price_minor or 0)
    if kb_price.lower().startswith("от") and kb_price_minor(kb_price) == minor:
        return kb_price
    return format_price_rub(minor)


def format_price_line(name: str, price: str, duration: str) -> str:
    dur = (duration or "").strip()
    if not dur or dur in ("—", "-", "–", "0 мин"):
        return f"• {name} — <b>{price}</b>"
    return f"• {name} — <b>{price}</b> ({dur})"


_DESIGN_ONE_RE = re.compile(r"^(.+?)\s*\((1 ноготь|1 штука)\)$")
_DESIGN_ALL_RE = re.compile(r"^(.+?)\s*\(все ногти\)$")
_DESIGN_TITLES = {
    "Слайдеры стемпинг": "Слайдеры / Стемпинг",
}
_EMPTY_DURATION = frozenset({"", "—", "-", "–", "0 мин"})
_ADDON_NOTE = (
    "Само по себе слот не удлиняет. К маникюру время не прибавляется."
)
_DESIGN_NOTE = "Дополнительно к услуге. «Все ногти» — цена за комплект."


def _esc(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_visit_length(minutes: int) -> str:
    """60 → «1 ч», 90 → «1 ч 30 мин», 30 → «30 мин»."""
    n = int(minutes or 0)
    if n <= 0:
        return ""
    hours, mins = divmod(n, 60)
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"


def _is_design_category(category: str) -> bool:
    return (category or "").strip().lower().startswith("дизайн")


def _is_addon_duration(duration: str) -> bool:
    dur = (duration or "").strip()
    if dur in _EMPTY_DURATION:
        return True
    return kb_duration_minutes(dur) is None


def group_client_prices(services: list[Service]) -> list[tuple[str, list[Service]]]:
    by_cat: dict[str, list[Service]] = {}
    order: list[str] = []
    for svc in services:
        if svc.category not in by_cat:
            order.append(svc.category)
            by_cat[svc.category] = []
        by_cat[svc.category].append(svc)
    return [(cat, by_cat[cat]) for cat in order]


def _floor_label(services: list[Service]) -> str:
    priced: list[tuple[int, str]] = []
    for svc in services:
        raw = (svc.price or "").strip()
        if not raw:
            continue
        priced.append((kb_price_minor(raw), raw))
    if not priced:
        return "—"
    minors = {minor for minor, _raw in priced}
    minor = min(minors)
    raw = next(item for item_minor, item in priced if item_minor == minor)
    label = pretty_price(raw)
    if len(minors) > 1 and not label.lower().startswith("от"):
        return f"от {label}"
    return label


def _index_pool(category: str, services: list[Service]) -> list[Service]:
    if _is_design_category(category):
        return list(services)
    mains = [svc for svc in services if not _is_addon_duration(svc.duration)]
    if mains:
        return mains
    return [svc for svc in services if _is_addon_duration(svc.duration)]


def _index_timing(category: str, services: list[Service]) -> str:
    if _is_design_category(category):
        return "к визиту"
    mains = [svc for svc in services if not _is_addon_duration(svc.duration)]
    minutes = [kb_duration_minutes(svc.duration) or 0 for svc in mains]
    minutes = [n for n in minutes if n > 0]
    if not minutes:
        return "дополнительно"
    lo, hi = min(minutes), max(minutes)
    if lo == hi:
        return format_visit_length(lo)
    if lo % 60 == 0 and hi % 60 == 0:
        return f"{lo // 60}–{hi // 60} ч"
    return f"{format_visit_length(lo)}–{format_visit_length(hi)}"


def _visit_lines(svc: Service) -> list[str]:
    name = _esc(svc.name)
    price = pretty_price(svc.price)
    if (svc.name or "").strip() == "Сложный дизайн":
        extra = kb_duration_minutes(svc.duration) or 30
        return [f"<b>{name}</b>", f"<b>{price}</b> · +{extra} мин"]
    if _is_addon_duration(svc.duration):
        return [f"<b>{name}</b>", f"<b>{price}</b>"]
    length = format_visit_length(kb_duration_minutes(svc.duration) or 0)
    second = f"<b>{price}</b> · {length}" if length else f"<b>{price}</b>"
    return [f"<b>{name}</b>", second]


def _format_design_block(services: list[Service]) -> list[str]:
    by_name = {svc.name: svc for svc in services}
    consumed: set[str] = set()
    lines = [f"<i>{_DESIGN_NOTE}</i>", ""]
    for svc in services:
        if svc.name in consumed:
            continue
        m_one = _DESIGN_ONE_RE.match(svc.name)
        m_all = _DESIGN_ALL_RE.match(svc.name)
        if m_one:
            base = m_one.group(1).strip()
            unit = "1 шт" if m_one.group(2) == "1 штука" else "1 ноготь"
            partner = by_name.get(f"{base} (все ногти)")
            title = _DESIGN_TITLES.get(base, base)
            consumed.add(svc.name)
            lines.append(f"<b>{_esc(title)}</b>")
            lines.append(f"{unit} · <b>{pretty_price(svc.price)}</b>")
            if partner is not None:
                consumed.add(partner.name)
                lines.append(f"все ногти · <b>{pretty_price(partner.price)}</b>")
            lines.append("")
            continue
        if m_all:
            base = m_all.group(1).strip()
            partner = by_name.get(f"{base} (1 ноготь)") or by_name.get(f"{base} (1 штука)")
            if partner is not None and partner.name not in consumed:
                continue
            title = _DESIGN_TITLES.get(base, base)
            consumed.add(svc.name)
            lines.append(f"<b>{_esc(title)}</b>")
            lines.append(f"все ногти · <b>{pretty_price(svc.price)}</b>")
            lines.append("")
            continue
        consumed.add(svc.name)
        lines.extend(_visit_lines(svc))
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def format_price_section(
    category: str,
    services: list[Service],
    *,
    icon: str = "📋",
) -> str:
    """One client category: visits, then add-ons. Design stays paired."""
    lines = [f"<b>{icon} {_esc(category)}</b>", ""]
    if _is_design_category(category):
        lines.extend(_format_design_block(services))
        return "\n".join(lines).rstrip()
    mains = [svc for svc in services if not _is_addon_duration(svc.duration)]
    addons = [svc for svc in services if _is_addon_duration(svc.duration)]
    if mains and addons:
        lines.append("<b>Основной визит</b>")
        lines.append("")
    for svc in mains:
        lines.extend(_visit_lines(svc))
        lines.append("")
    if addons:
        lines.append("<b>Дополнительно</b>")
        lines.append(f"<i>{_ADDON_NOTE}</i>")
        lines.append("")
        for svc in addons:
            lines.extend(_visit_lines(svc))
            lines.append("")
    return "\n".join(lines).rstrip()


def format_price_index(
    services: list[Service],
    *,
    brand: str = "Salon",
    categories: dict[str, str] | None = None,
) -> str:
    """Short /prices menu. «от» is the cheapest main visit, not an add-on."""
    icons = dict(categories or {})
    parts = [
        f"<b>Прайс · {_esc(brand)}</b>",
        "Одна цена на студию. Время — сколько займёт визит.",
        "",
    ]
    for category, group in group_client_prices(services):
        icon = icons.get(category, "📋")
        floor = _floor_label(_index_pool(category, group))
        timing = _index_timing(category, group)
        parts.append(f"<b>{icon} {_esc(category)}</b>")
        parts.append(f"{floor} · {timing}")
        parts.append("")
    return "\n".join(parts).rstrip()


def format_client_price_list(
    services: list[Service],
    *,
    brand: str = "Salon",
    categories: dict[str, str] | None = None,
    reviews: list[str] | None = None,
) -> str:
    """Full client price list, same sections as the category screens.

    ``reviews`` is accepted so older callers do not crash. Reviews stay on /reviews.
    """
    del reviews
    icons = dict(categories or {})
    parts = [f"<b>Прайс · {_esc(brand)}</b>"]
    for category, group in group_client_prices(services):
        parts.append("")
        parts.append(format_price_section(
            category, group, icon=icons.get(category, "📋"),
        ))
    return "\n".join(parts).rstrip()


def resolve_price_screen(
    services: list[Service],
    key: str,
    *,
    brand: str = "Salon",
    categories: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(html, mode)``. mode is ``index``, ``section`` or ``all``.

    A stale category index falls back to the index. Buttons use the same order.
    """
    icons = dict(categories or {})
    groups = group_client_prices(services)
    token = (key or "").strip()
    if not groups or token in ("", "home", "px:home"):
        return format_price_index(services, brand=brand, categories=icons), "index"
    if token in ("all", "px:all"):
        return format_client_price_list(services, brand=brand, categories=icons), "all"
    raw = token
    if raw.startswith("px:c:"):
        raw = raw[5:]
    elif raw.startswith("c:"):
        raw = raw[2:]
    try:
        idx = int(raw)
    except ValueError:
        idx = -1
    if idx < 0 or idx >= len(groups):
        return format_price_index(services, brand=brand, categories=icons), "index"
    category, group = groups[idx]
    text = format_price_section(category, group, icon=icons.get(category, "📋"))
    return text, "section"


def overlay_services(
    kb_services: list[Service],
    master_name: str | None = None,
    *,
    active_only: bool = True,
    kb: Any = None,
) -> list[Service]:
    name = master_name or (preferred_master_name(kb) if kb is not None else "")
    rows = pg_rows_by_title(name)
    if not rows:
        return list(kb_services)
    out: list[Service] = []
    for svc in kb_services:
        row = rows.get(svc.name)
        if row is None:
            out.append(svc)
            continue
        if active_only and not row.get("is_active", True):
            continue
        n = effective_duration_min(row, svc.duration)
        out.append(replace(
            svc,
            price=overlay_price_text(svc.price, row.get("price_minor") or 0),
            duration=format_duration_min(n, fallback=svc.duration),
        ))
    return out


def duration_minutes(
    service_names: list[str],
    kb_services: list[Service],
    master_name: str | None = None,
    *,
    default: int = 60,
) -> int:
    rows = pg_rows_by_title(master_name or "")
    total = 0
    any_main = False
    for name in service_names or []:
        svc = next((s for s in kb_services if s.name == name), None)
        row = rows.get(name)
        if row is not None:
            n = effective_duration_min(row, svc.duration if svc else "")
            if n > 0:
                total += n
            any_main = True
            continue
        if svc:
            m = kb_duration_minutes(svc.duration or "")
            if m:
                total += m
                any_main = True
                continue
        total += default
        any_main = True
    # Пустая корзина и корзина только из «—» (сумма 0) занимают default.
    # Иначе пикер считает слот точкой и показывает занятый час свободным.
    # Услуга с минутами плюс «—» сюда не попадает: total уже > 0.
    if not any_main or total <= 0:
        return default
    return total


def price_minor_total(
    service_names: list[str],
    master_name: str | None,
    kb_services: list[Service],
) -> int:
    rows = pg_rows_by_title(master_name or "")
    total = 0
    for name in service_names or []:
        row = rows.get(name)
        if row is not None:
            total += int(row.get("price_minor") or 0)
            continue
        svc = next((s for s in kb_services if s.name == name), None)
        if not svc:
            continue
        m = re.search(r"(\d[\d\s]*)", (svc.price or "").replace("\xa0", " "))
        if not m:
            continue
        try:
            total += int(m.group(1).replace(" ", "")) * 100
        except ValueError:
            pass
    return total

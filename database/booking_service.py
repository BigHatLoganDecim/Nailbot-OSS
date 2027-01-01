"""Фасад слота: Postgres SoT, Google только через outbox, если PG включён.

Хендлеры не должны сами мешать PG + Google API + SQLite.
"""

from __future__ import annotations

import logging
from typing import Any

from .pg import pg_enabled

log = logging.getLogger("nailbot.booking_service")


def calendar_via_outbox() -> bool:
    return pg_enabled()


def write_calendar_directly() -> bool:
    """Прямой Google API только если слоты ещё не в Postgres."""
    return not pg_enabled()


def kick_outbox(bot: Any = None, limit: int = 10) -> dict[str, int]:
    if not pg_enabled():
        return {}
    try:
        from .worker import process_outbox
        return process_outbox(bot=bot, limit=limit)
    except Exception as e:
        log.warning("outbox kick: %s", e)
        return {}


def cancel(key: str, actor: str, reason: str = "client_cancel") -> dict[str, Any] | None:
    from .appointments import cancel_appointment
    return cancel_appointment(key, actor=actor, reason=reason)


def hold_or_confirm(**kwargs: Any) -> tuple[Any, bool]:
    from .appointments import try_hold
    return try_hold(**kwargs)


def reschedule(**kwargs: Any) -> tuple[Any, bool]:
    from .appointments import reschedule_take
    return reschedule_take(**kwargs)


def mark_status(appointment_id: Any, new_status: str, actor: str) -> Any:
    from .appointments import transition
    return transition(appointment_id, new_status, actor)

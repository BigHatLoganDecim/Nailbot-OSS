"""Единый словарь статусов: Postgres SoT ↔ SQLite-история.

PG: held, pending_payment, confirmed, completed, cancelled, expired, no_show, superseded
SQLite (legacy): confirmed, cancelled, rescheduled, completed, no_show
"""

from __future__ import annotations

PG_ACTIVE = ("held", "pending_payment", "confirmed")
PG_GONE = ("cancelled", "expired", "superseded")

SQLITE_FROM_PG = {
    "held": "confirmed",
    "pending_payment": "confirmed",
    "confirmed": "confirmed",
    "completed": "completed",
    "cancelled": "cancelled",
    "expired": "cancelled",
    "no_show": "no_show",
    "superseded": "rescheduled",
}

PG_FROM_SQLITE = {
    "confirmed": "confirmed",
    "completed": "completed",
    "cancelled": "cancelled",
    "no_show": "no_show",
    "rescheduled": "superseded",
}


def sqlite_status(pg_status: str | None) -> str:
    if not pg_status:
        return "confirmed"
    return SQLITE_FROM_PG.get(pg_status, pg_status)


def is_pg_active(status: str | None) -> bool:
    return (status or "confirmed") in PG_ACTIVE

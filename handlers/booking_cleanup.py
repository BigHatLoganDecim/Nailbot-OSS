"""Очистка Redis / SQLite / APScheduler после отмены в Postgres.

Хендлеры сначала зовут booking_service.cancel, потом этот модуль.
Не трогает Google: при PG SoT удаление идёт через outbox.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("nailbot.handlers.booking_cleanup")

REMINDER_CONFIRMED_NOTE = "✅ Клиент подтвердил визит (напоминание)"


def notes_used_design_bonus(notes: list | None, referral_note: str = "") -> bool:
    notes_str = " ".join(notes or [])
    if referral_note and referral_note in notes_str:
        return True
    return "дизайн-бонус" in notes_str.lower()


def drop_scheduler_jobs(scheduler: Any, booking: dict[str, Any] | None) -> None:
    if not scheduler or not booking:
        return
    for job_id in booking.get("reminder_job_ids") or []:
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
    review_id = booking.get("review_job_id")
    if review_id:
        try:
            scheduler.remove_job(review_id)
        except Exception:
            pass


def cleanup_cancelled_booking(
    *,
    state_store: Any,
    scheduler: Any = None,
    db: Any = None,
    client_id: int | None,
    row: dict[str, Any] | None,
    booking_id: str | None = None,
    reason: str = "cancel",
    referral_bonus_note: str = "",
) -> dict[str, bool]:
    """Убрать запись из Redis, снять джобы, SQLite cancelled, вернуть бонус.

    Decrement visits идёт до mark cancelled — иначе only_if_confirmed пропускает.
    """
    from handlers.booking import booking_id_set, booking_matches, drop_booking_from_list
    from database.status import sqlite_status

    flags = {
        "state_cleaned": False,
        "db_updated": False,
        "bonus_restored": False,
        "visits_decremented": False,
    }
    row = row or {}
    uid = int(client_id or row.get("client_tg_id") or 0)
    if uid <= 0:
        return flags

    cancelled = None
    try:
        cs = state_store.get(uid) or {}
        bks = list(cs.get("bookings") or [])
        keys = [
            booking_id,
            row.get("id"),
            row.get("pg_appointment_id"),
            row.get("sqlite_booking_id"),
            row.get("google_event_id"),
            row.get("calendar_event_id"),
        ]
        cancelled = next(
            (b for b in bks if any(booking_matches(b, k) for k in keys if k)),
            None,
        )
        cs["bookings"] = drop_booking_from_list(bks, row if row.get("id") or row.get("master") else cancelled, booking_id)
        state_store.set(uid, cs)
        flags["state_cleaned"] = True
    except Exception as e:
        log.warning("cancel cleanup redis user=%s: %s", uid, e)

    drop_scheduler_jobs(scheduler, cancelled or row)

    if db is None:
        return flags
    try:
        db.clients.decrement_visits(uid, reason=reason)
        flags["visits_decremented"] = True
        ids = booking_id_set(cancelled) | booking_id_set(row)
        if booking_id:
            ids.add(str(booking_id))
        sqlite_id = row.get("sqlite_booking_id") or (cancelled or {}).get("id")
        if sqlite_id:
            ids.add(str(sqlite_id))
        marked = sqlite_status("cancelled")
        for bid in {str(x) for x in ids if x}:
            try:
                db.bookings.mark_booking_status(bid, marked)
            except Exception:
                pass
        notes = (cancelled or {}).get("notes") or row.get("notes") or []
        if notes_used_design_bonus(notes, referral_bonus_note):
            db.clients.update_referral_info(uid, increment_design_bonuses=1)
            flags["bonus_restored"] = True
        flags["db_updated"] = True
    except Exception as e:
        log.error("cancel cleanup sqlite user=%s: %s", uid, e)
    return flags


def sync_client_state_after_reschedule(
    *,
    state_store: Any,
    scheduler: Any = None,
    db: Any = None,
    client_id: int | None,
    old_row: dict[str, Any] | None,
    new_row: dict[str, Any] | None,
) -> dict[str, bool]:
    """Заменить old в Redis на new; sqlite old → rescheduled. Визиты не трогаем."""
    from handlers.booking import booking_id_set, booking_matches, drop_booking_from_list
    from database.status import sqlite_status

    flags = {"state_updated": False, "db_updated": False}
    old_row = old_row or {}
    new_row = new_row or {}
    uid = int(client_id or old_row.get("client_tg_id") or new_row.get("client_tg_id") or 0)
    if uid <= 0 or not new_row.get("id"):
        return flags

    iso = new_row.get("datetime_iso") or new_row.get("start_at")
    new_booking = {
        "id": new_row.get("id"),
        "pg_appointment_id": new_row.get("id"),
        "sqlite_booking_id": new_row.get("sqlite_booking_id"),
        "master": new_row.get("master"),
        "services": list(new_row.get("services") or []),
        "datetime_iso": iso,
        "datetime": new_row.get("datetime"),
        "duration_min": new_row.get("duration_min") or 60,
        "phone": new_row.get("client_phone") or new_row.get("phone"),
        "calendar_event_id": new_row.get("google_event_id") or new_row.get("calendar_event_id"),
        "google_event_id": new_row.get("google_event_id") or new_row.get("calendar_event_id"),
        "status": new_row.get("status") or "confirmed",
        "user_id": uid,
        "client_name": new_row.get("client_name") or "",
    }

    try:
        cs = state_store.get(uid) or {}
        bks = list(cs.get("bookings") or [])
        dropped = drop_booking_from_list(
            bks, old_row, old_row.get("id") or old_row.get("sqlite_booking_id"),
        )
        if not any(booking_matches(b, new_booking.get("id")) for b in dropped):
            dropped.append(new_booking)
        cs["bookings"] = dropped
        state_store.set(uid, cs)
        flags["state_updated"] = True
    except Exception as e:
        log.warning("reschedule sync redis user=%s: %s", uid, e)

    drop_scheduler_jobs(scheduler, old_row)

    if db is None:
        return flags
    try:
        ids = booking_id_set(old_row)
        sqlite_id = old_row.get("sqlite_booking_id")
        if sqlite_id:
            ids.add(str(sqlite_id))
        marked = sqlite_status("superseded")
        for bid in {str(x) for x in ids if x}:
            try:
                db.bookings.mark_booking_status(bid, marked)
            except Exception:
                pass
        flags["db_updated"] = True
    except Exception as e:
        log.error("reschedule sync sqlite user=%s: %s", uid, e)
    return flags

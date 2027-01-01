"""P1 worker tick: expire holds, no-show after review window, outbox (calendar + reminders + review).

Runs in-process via APScheduler. Same code can be a separate process later.
Google API runs outside the outbox DB session so we do not nest session_scope.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from .models import ACTIVE_STATUSES, Appointment, Master, Outbox
from .pg import calendar_write_enabled, pg_enabled, session_scope
from .appointments import (
    IllegalTransition,
    _as_utc,
    _now,
    _transition_unlocked,
    expire_stale_holds,
    review_delay_minutes,
)

log = logging.getLogger("nailbot.worker")

RETRY_DELAYS_SEC = (60, 300, 1800, 7200)  # 1м, 5м, 30м, 2ч, потом dead
STALE_PROCESSING_MIN = 5
STALE_TICK_SEC = 180
DELETE_WAIT_DELAY_SEC = 30
DELETE_WAIT_DEADLINE_SEC = STALE_PROCESSING_MIN * 60
_tick_lock = threading.Lock()
_outbox_lock = threading.Lock()
_tick_started_mono: float = 0.0
_pending_dead_alert: list[str] = []


class WaitForUpsert(Exception):
    """calendar_delete: нет google_event_id, upsert ещё в полёте."""


def _alert_admins(bot: Any, text: str) -> None:
    raw = (os.getenv("ADMIN_IDS", "") or "").strip()
    if not bot or not raw:
        return
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part.lstrip("-").isdigit():
            continue
        try:
            bot.send_message(int(part), f"⚠️ {text}")
        except Exception as e:
            log.warning("dev alert failed: %s", e)


def noshow_grace_min() -> int:
    raw = (os.getenv("NOSHOW_GRACE_MIN", "15") or "15").strip()
    try:
        return max(0, min(180, int(raw)))
    except ValueError:
        return 15


def noshow_due(
    end_at: datetime,
    now: datetime | None = None,
    grace_min: int | None = None,
    review_delay_min: int | None = None,
) -> bool:
    """True если визит кончился, отзыв уже мог уйти, и прошёл grace.

    Не по start_at: слот держим до end_at. Не раньше окна отзыва — иначе
    auto-no_show съедает оценку (review_prompt_allowed режет no_show).
    """
    grace = noshow_grace_min() if grace_min is None else grace_min
    delay = review_delay_minutes() if review_delay_min is None else review_delay_min
    cutoff = (now or _now()) - timedelta(minutes=grace + delay)
    return _as_utc(end_at) <= cutoff


def next_retry_at(attempts: int) -> datetime | None:
    if attempts >= len(RETRY_DELAYS_SEC):
        return None
    return _now() + timedelta(seconds=RETRY_DELAYS_SEC[attempts])


def review_status_blocks_noshow(status: str | None) -> bool:
    """Отзыв ещё в очереди — no_show подождёт следующий тик."""
    return (status or "") in ("pending", "processing")


def _open_review_appointment_ids(session) -> set[str]:
    rows = session.scalars(
        select(Outbox).where(
            Outbox.kind == "notify_review",
            Outbox.status.in_(("pending", "processing")),
        )
    ).all()
    out: set[str] = set()
    for row in rows:
        if not review_status_blocks_noshow(row.status):
            continue
        aid = (row.payload or {}).get("appointment_id")
        if aid:
            out.add(str(aid))
    return out


def mark_no_shows() -> int:
    """Авто-no_show после окна отзыва + NOSHOW_GRACE_MIN.

    Раньше cutoff = end_at + 15 мин, отзыв — end + 60 мин → оценка никогда
    не уходила, если мастер не нажал «Пришёл». Слот до end_at не снимаем.
    completed не трогаем. Календарь при no_show не удаляется.
    pending/processing notify_review не даёт пометить no_show в том же тике:
    опоздавший воркер иначе съедает оценку.
    """
    if not pg_enabled():
        return 0
    n = 0
    waiting = 0
    cutoff = _now() - timedelta(minutes=noshow_grace_min() + review_delay_minutes())
    with session_scope() as session:
        open_reviews = _open_review_appointment_ids(session)
        rows = session.scalars(
            select(Appointment).where(
                Appointment.status == "confirmed",
                Appointment.end_at <= cutoff,
            )
        ).all()
        for appt in rows:
            if str(appt.id) in open_reviews:
                waiting += 1
                continue
            try:
                _transition_unlocked(session, appt, "no_show", actor="system:noshow")
                n += 1
            except IllegalTransition:
                continue
    if waiting:
        log.info("no_show waiting for review: %s", waiting)
    if n:
        log.info("no_show marked: %s", n)
    return n


def reclaim_stale_processing() -> int:
    """processing, чей lease (next_attempt_at) истёк → снова pending."""
    if not pg_enabled():
        return 0
    now = _now()
    n = 0
    with session_scope() as session:
        rows = session.scalars(
            select(Outbox).where(
                Outbox.status == "processing",
                Outbox.next_attempt_at <= now,
            )
        ).all()
        for row in rows:
            row.status = "pending"
            row.next_attempt_at = now
            n += 1
    if n:
        log.warning("outbox reclaim stale processing: %s", n)
    return n


def _fail_or_retry_id(oid, err: str) -> str:
    with session_scope() as session:
        row = session.get(Outbox, oid)
        if row is None:
            return "missing"
        if row.status != "processing":
            return "stale"
        row.attempts += 1
        row.last_error = (err or "")[:2000]
        nxt = next_retry_at(row.attempts)
        if nxt is None:
            row.status = "dead"
            row.next_attempt_at = _now()
            log.error("outbox dead id=%s kind=%s err=%s", row.id, row.kind, err)
            _pending_dead_alert.append(
                f"outbox dead id={row.id} kind={row.kind} err={(err or '')[:300]}"
            )
            return "dead"
        row.status = "pending"
        row.next_attempt_at = nxt
        log.warning("outbox retry id=%s attempt=%s next=%s err=%s", row.id, row.attempts, nxt, err)
        return "retry"


def _finish_done(oid, extra: dict | None = None) -> None:
    with session_scope() as session:
        row = session.get(Outbox, oid)
        if row is None:
            return
        if row.status != "processing":
            return
        if extra and extra.get("google_event_id"):
            payload = dict(row.payload or {})
            payload["google_event_id"] = extra["google_event_id"]
            row.payload = payload
        row.status = "done"


def _defer_pending(oid, delay_sec: int = DELETE_WAIT_DELAY_SEC, err: str = "") -> None:
    """Вернуть в pending без attempts — delete ждёт event id, это не ошибка Google."""
    with session_scope() as session:
        row = session.get(Outbox, oid)
        if row is None or row.status != "processing":
            return
        row.status = "pending"
        row.next_attempt_at = _now() + timedelta(seconds=delay_sec)
        if err:
            row.last_error = err[:2000]


def _refresh_calendar_ids(payload: dict) -> dict:
    aid = payload.get("appointment_id")
    if not aid:
        return payload
    from .models import Master
    try:
        with session_scope() as session:
            appt = session.get(Appointment, uuid.UUID(str(aid)))
            if appt is None:
                return payload
            payload = dict(payload)
            if appt.google_event_id:
                payload["google_event_id"] = appt.google_event_id
            master = session.get(Master, appt.master_id)
            if master and master.google_calendar_id:
                payload["calendar_id"] = payload.get("calendar_id") or master.google_calendar_id
    except Exception as e:
        log.warning("calendar outbox load appt: %s", e)
    return payload


def _appointment_status(aid: str) -> str | None:
    """None — нет строки или ключ не UUID. Ошибка базы летит наверх: это retry, не «не активна»."""
    try:
        uid = uuid.UUID(str(aid))
    except (ValueError, TypeError):
        return None
    with session_scope() as session:
        appt = session.get(Appointment, uid)
        return appt.status if appt else None


def _upsert_should_write(payload: dict) -> bool:
    """False — не create и не set_google_event_id (запись уже не ACTIVE). Без appointment_id — /block."""
    aid = (payload or {}).get("appointment_id")
    if not aid:
        return True
    return _appointment_status(str(aid)) in ACTIVE_STATUSES


def _upsert_still_open(appointment_id: str) -> bool:
    with session_scope() as session:
        row = session.scalars(
            select(Outbox.id).where(
                Outbox.kind == "calendar_upsert",
                Outbox.status.in_(("pending", "processing")),
                Outbox.payload.contains({"appointment_id": appointment_id}),
            ).limit(1)
        ).first()
        return row is not None


def _delete_should_wait(
    appointment_id: str | None,
    event_id: str,
    created_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """True пока upsert в полёте и дедлайн не вышел. Нет id и не ждём — no-op."""
    if event_id:
        return False
    if not appointment_id:
        return False
    if not _upsert_still_open(str(appointment_id)):
        return False
    if created_at is None:
        return True
    age = ((now or _now()) - _as_utc(created_at)).total_seconds()
    return age < DELETE_WAIT_DEADLINE_SEC


def _calendar_api(kind: str, payload: dict, created_at: datetime | None = None) -> dict:
    """Google вне outbox-сессии. 404 delete = успех; прочие ошибки — raise (retry)."""
    from services.calendar import (
        create_event, delete_event, find_event_by_appointment_id, get_service, update_event,
    )

    payload = _refresh_calendar_ids(dict(payload or {}))
    event_id = payload.get("google_event_id") or ""
    aid = payload.get("appointment_id")

    if kind == "calendar_upsert" and not _upsert_should_write(payload):
        log.info("calendar_upsert skip inactive id=%s", aid)
        return {}

    if kind == "calendar_delete" and not event_id:
        if _delete_should_wait(str(aid) if aid else None, event_id, created_at=created_at):
            raise WaitForUpsert("calendar_delete waiting for google_event_id")
        return {}

    if not calendar_write_enabled():
        raise RuntimeError("calendar credentials missing")
    svc = get_service()
    if not svc:
        raise RuntimeError("google calendar service unavailable")

    calendar_id = payload.get("calendar_id") or ""
    if not calendar_id:
        raise RuntimeError("no calendar_id on master/payload")

    if kind == "calendar_delete":
        delete_event(svc, calendar_id, event_id, raise_on_error=True)
        return {}

    event = {
        "summary": payload.get("summary") or "Запись",
        "description": payload.get("description") or "",
        "start": {"dateTime": payload["start"], "timeZone": payload.get("time_zone") or "Europe/Moscow"},
        "end": {"dateTime": payload["end"], "timeZone": payload.get("time_zone") or "Europe/Moscow"},
        "extendedProperties": {
            "private": {
                "source": "nailbot",
                "appointment_id": payload.get("appointment_id") or "",
            }
        },
    }
    # Повтор после успешного insert: id в строке ещё нет — ищем по property, не insert.
    if kind == "calendar_upsert" and not event_id and aid:
        found = find_event_by_appointment_id(
            svc, calendar_id, str(aid), raise_on_error=True,
        )
        if found:
            event_id = found
            log.info("calendar_upsert reuse event id=%s event=%s", aid, found)
    result = None
    if event_id:
        result = update_event(svc, calendar_id, event_id, event, raise_on_error=True)
    if not result:
        result = create_event(svc, calendar_id, event, raise_on_error=True)
    if not result:
        raise RuntimeError("calendar upsert returned None")
    new_id = result.get("id")
    extra: dict[str, Any] = {}
    if aid and new_id:
        # Id до проверки статуса: сбой чтения не должен вести ко второму insert.
        from .appointments import set_google_event_id
        set_google_event_id(aid, new_id)
        if _appointment_status(str(aid)) in ACTIVE_STATUSES:
            extra["google_event_id"] = new_id
        else:
            try:
                delete_event(svc, calendar_id, new_id, raise_on_error=False)
            except Exception as e:
                log.warning("discard ghost event %s: %s", new_id, e)
            set_google_event_id(aid, None)
            log.info("calendar_upsert discarded ghost id=%s event=%s", aid, new_id)
    return extra


def _load_appt_booking(aid: str):
    from .appointments import appointment_to_dict
    from .models import Master
    try:
        uid = uuid.UUID(str(aid))
    except (ValueError, TypeError):
        return None, None, None
    with session_scope() as session:
        appt = session.get(Appointment, uid)
        if appt is None:
            return None, None, None
        master = session.get(Master, appt.master_id)
        booking = appointment_to_dict(appt, master.name if master else "")
        return appt.status, appt.client_tg_id, booking


def _notify_client(payload: dict, bot: Any) -> None:
    if bot is None:
        raise RuntimeError("bot is not available")
    aid = (payload or {}).get("appointment_id")
    if not aid:
        return
    status, chat_id, booking = _load_appt_booking(str(aid))
    if booking is None or status != "confirmed":
        return
    if int(chat_id or 0) <= 0:
        return
    hours = int(payload.get("hours_before") or 0)
    already = bool(booking.get("reminder_confirmed"))
    from handlers.booking import send_client_reminder
    send_client_reminder(bot, chat_id, booking, hours, already_confirmed=already)


def _notify_review(payload: dict, bot: Any) -> None:
    if bot is None:
        raise RuntimeError("bot is not available")
    aid = (payload or {}).get("appointment_id")
    if not aid:
        return
    status, chat_id, booking = _load_appt_booking(str(aid))
    if booking is None:
        return
    from handlers.booking import review_prompt_allowed, send_client_review_prompt
    booking["status"] = status
    if not review_prompt_allowed(booking):
        return
    if int(chat_id or 0) <= 0:
        return
    send_client_review_prompt(bot, int(chat_id), booking)


_MASTER_NEEDS_CONFIRMED = frozenset({"booked", "rescheduled", "reminder_confirmed"})


def _notify_master(payload: dict, bot: Any) -> None:
    if bot is None:
        raise RuntimeError("bot is not available")
    aid = (payload or {}).get("appointment_id")
    outcome = (payload or {}).get("outcome") or "booked"
    if aid and outcome in _MASTER_NEEDS_CONFIRMED:
        status, _chat, booking = _load_appt_booking(str(aid))
        # Нашли строку и она уже не confirmed — не слать «новая запись».
        # Не нашли (легаси sqlite id) — шлём как раньше.
        if booking is not None and status != "confirmed":
            return
    chat_id = int(payload.get("chat_id") or 0)
    text = payload.get("text") or ""
    if chat_id and text:
        bot.send_message(
            chat_id, text,
            parse_mode=payload.get("parse_mode") or "HTML",
        )


def _live_master_tg(aid: str) -> int:
    try:
        uid = uuid.UUID(str(aid))
    except (ValueError, TypeError):
        return 0
    with session_scope() as session:
        appt = session.get(Appointment, uid)
        if appt is None:
            return 0
        master = session.get(Master, appt.master_id)
        if master is None or not master.tg_user_id:
            return 0
        return int(master.tg_user_id)


def _notify_master_soon(payload: dict, bot: Any) -> None:
    """Пинг мастеру за 24/2/1 ч. Не confirmed и пустой telegram — тишина, без ретрая."""
    if bot is None:
        raise RuntimeError("bot is not available")
    aid = (payload or {}).get("appointment_id")
    if not aid:
        return
    status, _chat, booking = _load_appt_booking(str(aid))
    if booking is None or status != "confirmed":
        return
    chat_id = _live_master_tg(str(aid)) or int((payload or {}).get("chat_id") or 0)
    if chat_id <= 0:
        return
    hours = int((payload or {}).get("hours_before") or 0)
    from handlers.booking import send_master_reminder
    send_master_reminder(bot, chat_id, booking, hours)


def process_outbox(bot: Any = None, limit: int = 20) -> dict[str, int]:
    stats = {"done": 0, "retry": 0, "dead": 0, "reclaimed": 0, "deferred": 0}
    if not pg_enabled():
        return stats
    _outbox_lock.acquire(blocking=True)
    try:
        stats["reclaimed"] = reclaim_stale_processing()
        now = _now()
        lease = now + timedelta(minutes=STALE_PROCESSING_MIN)
        with session_scope() as session:
            rows = session.scalars(
                select(Outbox)
                .where(
                    Outbox.status == "pending",
                    Outbox.next_attempt_at <= now,
                )
                .order_by(Outbox.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).all()
            jobs: list[tuple[Any, str, dict, datetime | None]] = []
            for row in rows:
                row.status = "processing"
                row.next_attempt_at = lease
                jobs.append((row.id, row.kind, dict(row.payload or {}), row.created_at))
            session.flush()

        for oid, kind, payload, created_at in jobs:
            try:
                extra: dict[str, Any] = {}
                if kind in ("calendar_upsert", "calendar_delete"):
                    extra = _calendar_api(kind, payload, created_at=created_at)
                elif kind == "notify_client":
                    _notify_client(payload, bot)
                elif kind == "notify_review":
                    _notify_review(payload, bot)
                elif kind == "notify_master":
                    _notify_master(payload, bot)
                elif kind == "notify_master_soon":
                    _notify_master_soon(payload, bot)
                else:
                    raise RuntimeError(f"unknown outbox kind={kind}")
                _finish_done(oid, extra)
                stats["done"] += 1
            except WaitForUpsert as e:
                _defer_pending(oid, err=str(e))
                stats["deferred"] += 1
            except Exception as e:
                outcome = _fail_or_retry_id(oid, str(e))
                if outcome == "dead":
                    stats["dead"] += 1
                elif outcome == "stale":
                    pass
                else:
                    stats["retry"] += 1
        if _pending_dead_alert:
            try:
                _alert_admins(bot, "\n".join(_pending_dead_alert[:5]))
            except Exception:
                pass
            _pending_dead_alert.clear()
        return stats
    finally:
        _outbox_lock.release()


def tick(bot: Any = None) -> dict[str, Any]:
    """One worker pass. Safe to call every 30–60s. Skip if previous tick still runs."""
    global _tick_started_mono
    result: dict[str, Any] = {"expired": 0, "no_show": 0, "outbox": {}}
    if not pg_enabled():
        return result
    try:
        from .pg import ping_pg_detail
        ping_pg_detail()
    except Exception as e:
        log.warning("worker pg ping: %s", e)
    now_mono = time.monotonic()
    if not _tick_lock.acquire(blocking=False):
        age = now_mono - _tick_started_mono if _tick_started_mono else 0.0
        if age >= STALE_TICK_SEC:
            log.error("worker tick skipped=stale age=%.0fs", age)
            result["skipped"] = "stale"
        else:
            log.warning("worker tick skipped=busy age=%.0fs", age)
            result["skipped"] = "busy"
        return result
    _tick_started_mono = now_mono
    try:
        try:
            result["expired"] = expire_stale_holds()
        except Exception as e:
            log.exception("worker expire: %s", e)
        try:
            result["no_show"] = mark_no_shows()
        except Exception as e:
            log.exception("worker noshow: %s", e)
        try:
            from .appointments import enqueue_missing_calendar
            if calendar_write_enabled():
                result["cal_backfill"] = enqueue_missing_calendar()
        except Exception as e:
            log.exception("worker calendar backfill: %s", e)
        try:
            from .appointments import ensure_master_reminders
            result["master_reminders"] = ensure_master_reminders()
        except Exception as e:
            log.exception("worker master reminders: %s", e)
        try:
            result["outbox"] = process_outbox(bot=bot)
        except Exception as e:
            log.exception("worker outbox: %s", e)
        outbox = result.get("outbox") or {}
        elapsed = time.monotonic() - _tick_started_mono
        if elapsed >= STALE_TICK_SEC:
            log.error("worker tick slow %.0fs %s", elapsed, result)
        elif result["expired"] or result["no_show"] or any(outbox.get(k) for k in ("done", "retry", "dead", "reclaimed", "deferred")):
            log.info("worker tick %s", result)
        return result
    finally:
        _tick_lock.release()

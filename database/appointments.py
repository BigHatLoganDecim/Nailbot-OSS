"""Appointment SoT: hold, unique/exclude, transition, occupancy, seed.

Google Calendar is never consulted here.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .models import (
    ACTIVE_STATUSES,
    ALLOWED_TRANSITIONS,
    Appointment,
    AuditLog,
    Master,
    Outbox,
    Service,
    WorkInterval,
)
from .pg import hold_minutes, pg_enabled, prepay_enabled, session_scope

log = logging.getLogger("nailbot.appointments")


class SlotConflict(Exception):
    """Active unique/exclude rejected the insert."""


class IllegalTransition(Exception):
    def __init__(self, old: str, new: str) -> None:
        super().__init__(f"illegal transition {old} → {new}")
        self.old = old
        self.new = new


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_utc_span(start_at: datetime, end_at: datetime) -> tuple[datetime, datetime]:
    """Полуинтервал [start, end). Пустой диапазон не ловит EXCLUDE gist."""
    start_at = _as_utc(start_at)
    end_at = _as_utc(end_at)
    if end_at <= start_at:
        raise SlotConflict("empty slot")
    return start_at, end_at


def _audit(session, actor: str, action: str, appointment_id: uuid.UUID | None, payload: dict | None) -> None:
    session.add(AuditLog(
        actor=actor,
        action=action,
        appointment_id=appointment_id,
        payload=payload or {},
    ))


def _transition_unlocked(session, appt: Appointment, new_status: str, actor: str, **extra: Any) -> Appointment:
    old = appt.status
    allowed = ALLOWED_TRANSITIONS.get(old, frozenset())
    if new_status != old and new_status not in allowed:
        raise IllegalTransition(old, new_status)
    appt.status = new_status
    if new_status not in ACTIVE_STATUSES:
        appt.hold_until = None
    if new_status == "confirmed":
        appt.hold_until = None
    if extra.get("cancel_reason"):
        appt.cancel_reason = extra["cancel_reason"]
    if extra.get("google_event_id") is not None:
        appt.google_event_id = extra["google_event_id"]
    appt.updated_at = _now()
    if old != new_status:
        _enqueue_status_side_effects(session, appt, old, new_status)
    _audit(session, actor, f"transition:{old}->{new_status}", appt.id, {
        "old": old,
        "new": new_status,
        **{k: str(v) if not isinstance(v, (str, int, float, bool, type(None))) else v
           for k, v in extra.items()},
    })
    return appt


def expire_stale_holds(*, keep_ids: list[str] | None = None) -> int:
    if not pg_enabled():
        return 0
    keep = {str(x) for x in (keep_ids or []) if x}
    n = 0
    with session_scope() as session:
        now = _now()
        rows = session.scalars(
            select(Appointment).where(
                Appointment.status.in_(("held", "pending_payment")),
                Appointment.hold_until.is_not(None),
                Appointment.hold_until <= now,
            )
        ).all()
        for appt in rows:
            if keep and (
                str(appt.id) in keep
                or (appt.sqlite_booking_id and str(appt.sqlite_booking_id) in keep)
            ):
                continue
            try:
                _transition_unlocked(session, appt, "expired", actor="system:expire")
                n += 1
            except IllegalTransition:
                log.warning("expire skip %s status=%s", appt.id, appt.status)
    if n:
        log.info("expired %s stale holds", n)
    return n


def get_master_by_name(session, name: str) -> Master | None:
    return session.scalar(select(Master).where(Master.name == name, Master.is_active.is_(True)))


def enqueue_outbox(session, kind: str, payload: dict, when: datetime | None = None) -> None:
    session.add(Outbox(
        kind=kind,
        payload=payload,
        status="pending",
        attempts=0,
        next_attempt_at=when or _now(),
    ))


def enqueue_standalone(kind: str, payload: dict, when: datetime | None = None) -> None:
    """Outbox без чужой сессии (уведомление мастеру из хендлера)."""
    if not pg_enabled():
        return
    with session_scope() as session:
        enqueue_outbox(session, kind, payload, when=when)


def _calendar_payload(session, appt: Appointment) -> dict:
    master = session.get(Master, appt.master_id)
    titles = (appt.services_json or {}).get("titles") or []
    services = ", ".join(titles) or "Запись"
    tz = (master.timezone if master else None) or "Europe/Moscow"
    return {
        "appointment_id": str(appt.id),
        "master_name": master.name if master else "",
        "calendar_id": (master.google_calendar_id if master else None) or "",
        "google_event_id": appt.google_event_id,
        "summary": f"[{master.name if master else ''}] {services}".strip(),
        "description": (
            f"Запись через бот NailBot.\n"
            f"source=nailbot appointment_id={appt.id}\n"
            f"Мастер: {master.name if master else '—'}\n"
            f"Телефон: {appt.client_phone or '—'}\n"
            f"Telegram ID клиента: {appt.client_tg_id}"
        ),
        "start": _as_utc(appt.start_at).isoformat(),
        "end": _as_utc(appt.end_at).isoformat(),
        "time_zone": tz,
    }


def _actor_may_autoconfirm(actor: str) -> bool:
    """PREPAY=false: client:123 / admin:456 тоже подтверждаем, не только голые 'client'."""
    role = (actor or "").strip().lower()
    if ":" in role:
        role = role.split(":", 1)[0]
    return role in ("client", "admin", "bot")


def review_delay_minutes() -> int:
    """Минуты после end_at до отзыва. Env → живой kb → DEFAULT_SETTINGS."""
    import os
    raw = (os.getenv("REVIEW_DELAY_MINUTES") or "").strip()
    if raw:
        try:
            return max(0, min(24 * 60, int(raw)))
        except ValueError:
            pass
    try:
        import sys
        kb = getattr(sys.modules.get("__main__"), "kb", None)
        if kb is not None:
            return max(0, min(24 * 60, int(kb.settings.get("review_delay_minutes_after_end") or 60)))
    except Exception:
        pass
    try:
        from utils import DEFAULT_SETTINGS
        return max(0, min(24 * 60, int(DEFAULT_SETTINGS.get("review_delay_minutes_after_end") or 60)))
    except Exception:
        return 60


MASTER_SOON_KIND = "notify_master_soon"


def _outbox_has_reminder(session, kind: str, appointment_id: str, hours: int) -> bool:
    """Любая уже созданная строка, включая done и dead. Повтор тика копию не ставит."""
    row = session.scalar(
        select(Outbox.id).where(
            Outbox.kind == kind,
            Outbox.payload.contains({
                "appointment_id": str(appointment_id),
                "hours_before": int(hours),
            }),
        ).limit(1)
    )
    return row is not None


def _enqueue_master_reminders(session, appt: Appointment) -> int:
    """Пинг мастеру за 24 ч, 2 ч и 1 ч. Пустой telegram_id — ничего, без ретрая."""
    from handlers.booking import MASTER_REMINDER_HOURS, future_reminder_hours

    master = session.get(Master, appt.master_id)
    tg = int(getattr(master, "tg_user_id", 0) or 0) if master is not None else 0
    if tg <= 0:
        return 0
    now = _now()
    start = _as_utc(appt.start_at)
    aid = str(appt.id)
    n = 0
    for hours in future_reminder_hours(start, now, MASTER_REMINDER_HOURS):
        if _outbox_has_reminder(session, MASTER_SOON_KIND, aid, hours):
            continue
        enqueue_outbox(session, MASTER_SOON_KIND, {
            "appointment_id": aid,
            "hours_before": hours,
            "chat_id": tg,
        }, when=start - timedelta(hours=hours))
        n += 1
    return n


def _enqueue_reminders(session, appt: Appointment) -> None:
    from handlers.booking import REMINDER_HOURS, future_reminder_hours

    now = _now()
    start = _as_utc(appt.start_at)
    if int(appt.client_tg_id or 0) > 0:
        aid = str(appt.id)
        for hours in future_reminder_hours(start, now, REMINDER_HOURS):
            enqueue_outbox(session, "notify_client", {
                "appointment_id": aid,
                "hours_before": hours,
            }, when=start - timedelta(hours=hours))
    _enqueue_master_reminders(session, appt)


def ensure_master_reminders() -> int:
    """Будущие confirmed: пинги мастеру, которых ещё нет в outbox."""
    if not pg_enabled():
        return 0
    n = 0
    now = _now()
    with session_scope() as session:
        rows = session.scalars(
            select(Appointment).where(
                Appointment.status == "confirmed",
                Appointment.start_at > now,
            )
        ).all()
        for appt in rows:
            n += _enqueue_master_reminders(session, appt)
    if n:
        log.info("enqueued %s master reminders", n)
    return n


def _enqueue_review(session, appt: Appointment) -> None:
    """Отзыв в outbox, не APScheduler — переживает редеплой. Walk-in (tg<=0) не зовём."""
    if int(appt.client_tg_id or 0) <= 0:
        return
    when = _as_utc(appt.end_at) + timedelta(minutes=review_delay_minutes())
    if when <= _now():
        return
    enqueue_outbox(session, "notify_review", {
        "appointment_id": str(appt.id),
    }, when=when)


def _cancel_pending_outbox(session, appointment_id, kinds: tuple[str, ...]) -> None:
    aid = str(appointment_id)
    rows = session.scalars(
        select(Outbox).where(
            Outbox.kind.in_(kinds),
            Outbox.status.in_(("pending", "processing")),
            Outbox.payload.contains({"appointment_id": aid}),
        )
    ).all()
    for row in rows:
        row.status = "done"
        row.last_error = "superseded by later status"


NOTIFY_KINDS_ON_CANCEL = (
    "calendar_upsert", "notify_client", "notify_review", "notify_master",
    "notify_master_soon",
)


def _enqueue_status_side_effects(session, appt: Appointment, old: str, new: str) -> None:
    if new == "confirmed" and old != "confirmed":
        enqueue_outbox(session, "calendar_upsert", _calendar_payload(session, appt))
        _enqueue_reminders(session, appt)
        _enqueue_review(session, appt)
    if new in ("cancelled", "expired", "superseded") and (appt.google_event_id or old == "confirmed"):
        _cancel_pending_outbox(session, appt.id, NOTIFY_KINDS_ON_CANCEL)
        payload = _calendar_payload(session, appt)
        enqueue_outbox(session, "calendar_delete", payload)
    elif new in ("cancelled", "expired", "superseded"):
        _cancel_pending_outbox(session, appt.id, NOTIFY_KINDS_ON_CANCEL)


def transition(appointment_id: uuid.UUID | str, new_status: str, actor: str, **extra: Any) -> Appointment:
    if not pg_enabled():
        raise RuntimeError("Postgres SoT выключен")
    aid = appointment_id if isinstance(appointment_id, uuid.UUID) else uuid.UUID(str(appointment_id))
    with session_scope() as session:
        appt = session.get(Appointment, aid)
        if appt is None:
            raise KeyError(f"appointment {aid} not found")
        _transition_unlocked(session, appt, new_status, actor, **extra)
        session.flush()
        session.refresh(appt)
        return appt


def _is_full_day_clock(start: time | None, end: time | None) -> bool:
    """00:00–23:59 — выходной дня, не часовой /block."""
    if start is None or end is None:
        return False
    return start.hour == 0 and start.minute == 0 and end.hour == 23 and end.minute >= 59


def _is_full_day_time_off(iv) -> bool:
    """set_hours=[] пишет time_off 00:00–23:59. Часовой блок таким не считается."""
    if getattr(iv, "kind", None) != "time_off":
        return False
    return _is_full_day_clock(getattr(iv, "start_local", None), getattr(iv, "end_local", None))


def _parse_clock(raw: Any) -> time | None:
    if isinstance(raw, time):
        return raw.replace(tzinfo=None) if raw.tzinfo else raw
    text = str(raw or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) < 2:
        return None
    try:
        return time(int(parts[0]), int(parts[1]))
    except (TypeError, ValueError):
        return None


def slot_hour_overlaps_hourly_block(hour: int, start: time, end: time) -> bool:
    """[H:00, H:00+60) пересекает часовой time_off.

    Окна полуоткрытые: блок, который кончается ровно в H:00, слот H не закрывает.
    Полный выходной 00:00–23:59 сюда не входит.
    """
    if _is_full_day_clock(start, end):
        return False
    slot_start = int(hour) * 60
    slot_end = slot_start + 60
    block_start = start.hour * 60 + start.minute
    block_end = end.hour * 60 + end.minute
    if block_end <= block_start:
        return False
    return block_start < slot_end and block_end > slot_start


def blocked_slot_hours(
    slot_hours: list[int] | tuple[int, ...],
    offs: list[dict[str, Any]] | None,
) -> list[int]:
    """Слот-часы под часовым /block, в порядке кнопок сетки."""
    out: list[int] = []
    for hour in slot_hours:
        h = int(hour)
        for off in offs or []:
            start = _parse_clock((off or {}).get("start_local"))
            end = _parse_clock((off or {}).get("end_local"))
            if start is None or end is None:
                continue
            if slot_hour_overlaps_hourly_block(h, start, end):
                out.append(h)
                break
    return out


def _interval_dropped_on_set_hours(iv, *, closing_day: bool) -> bool:
    """Часовой /block живёт, пока день не закрывают целиком.

    Список часов переписывает work и полный выходной. Пустой список снимает и обед.
    """
    if closing_day:
        return True
    if getattr(iv, "kind", None) == "work":
        return True
    return _is_full_day_time_off(iv)


def _hours_map_from_rows(rows) -> dict[str, list[int]]:
    """date iso -> hours. [] = закрытый день. Часовой time_off ключ не создаёт."""
    work: dict[str, list[int]] = {}
    closed: set[str] = set()
    for iv in rows:
        on_date = getattr(iv, "on_date", None)
        if on_date is None:
            continue
        key = on_date.isoformat()
        kind = getattr(iv, "kind", None)
        if kind == "time_off" and _is_full_day_time_off(iv):
            closed.add(key)
            continue
        if kind == "work":
            start = getattr(iv, "start_local", None)
            if start is None:
                continue
            h = start.hour
            bucket = work.setdefault(key, [])
            if h not in bucket:
                bucket.append(h)
    out: dict[str, list[int]] = {key: [] for key in closed}
    for key, hours in work.items():
        if key in closed:
            continue
        out[key] = sorted(hours)
    return out


def hours_kept_after_block(
    snapshot: list[int] | tuple[int, ...],
    _block_hour: int | None = None,
) -> list[int]:
    """Часовой /block — time_off, не set_hours=[]. Соседи 10/12/14… остаются."""
    return list(snapshot)


def _month_work_map_unlocked(session, master: Master, year: int, month: int) -> dict[str, list[int]]:
    """date iso -> hours. Empty dict = нет рабочего/выходного дня в PG. [] = закрыт."""
    from calendar import monthrange
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    rows = session.scalars(
        select(WorkInterval).where(
            WorkInterval.master_id == master.id,
            WorkInterval.on_date >= start,
            WorkInterval.on_date <= end,
        )
    ).all()
    return _hours_map_from_rows(rows)


def _hours_on_date_unlocked(session, master: Master, day: date) -> list[int] | None:
    """None = месяц в PG пуст (брать knowledge). [] = закрыт.

    Если в месяце уже есть хоть один день — отсутствующий ключ = выходной,
    не stale knowledge.
    """
    m = _month_work_map_unlocked(session, master, day.year, day.month)
    if not m:
        return None
    key = day.isoformat()
    if key not in m:
        return []
    return list(m[key])


def _time_off_ranges_unlocked(
    session, master: Master, local_date: date,
) -> list[tuple[datetime, datetime]]:
    tz = ZoneInfo(master.timezone or "Europe/Moscow")
    intervals = session.scalars(
        select(WorkInterval).where(
            WorkInterval.master_id == master.id,
            WorkInterval.kind == "time_off",
        )
    ).all()
    out: list[tuple[datetime, datetime]] = []
    for iv in intervals:
        if iv.on_date is not None and iv.on_date != local_date:
            continue
        if iv.on_date is None and iv.weekday is not None and iv.weekday != local_date.weekday():
            continue
        if iv.on_date is None and iv.weekday is None:
            continue
        start_l = datetime.combine(local_date, iv.start_local, tzinfo=tz)
        end_l = datetime.combine(local_date, iv.end_local, tzinfo=tz)
        out.append((_as_utc(start_l), _as_utc(end_l)))
    return out


def _knowledge_hours_for(master_name: str, day: date) -> list[int]:
    """Часы knowledge.md, когда в Postgres этого дня нет. Ошибка чтения — день закрыт."""
    try:
        from services.slots import knowledge_day_hours
        from utils import load_knowledge

        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "knowledge.md")
        kb = load_knowledge(path)
        master = (kb.masters or {}).get(master_name)
        if master is None:
            return []
        fixed = list((kb.settings or {}).get("fixed_slot_hours") or (10, 12, 14, 16, 18, 20))
        return knowledge_day_hours(master, day, fixed_hours=fixed)
    except Exception as e:
        log.warning("schedule knowledge fallback: %s", e)
        return []


def _assert_slot_on_schedule(
    session, master: Master, start_at: datetime, end_at: datetime,
) -> None:
    """Часы дня + overlap time_off. Иначе SlotConflict.

    Пустой месяц → knowledge. Месяц уже в PG, дня нет в map → [].
    Пустой work_dates не открывает 10–20.
    """
    tz = ZoneInfo(master.timezone or "Europe/Moscow")
    local = start_at.astimezone(tz)
    hours = _hours_on_date_unlocked(session, master, local.date())
    if hours is None:
        hours = _knowledge_hours_for(master.name, local.date())
    if not hours or local.hour not in hours:
        raise SlotConflict(
            f"hour {local.hour} not on schedule {hours} for {local.date().isoformat()}"
        )
    for off_start, off_end in _time_off_ranges_unlocked(session, master, local.date()):
        if start_at < off_end and end_at > off_start:
            raise SlotConflict(
                f"overlaps time_off {off_start.isoformat()}–{off_end.isoformat()}"
            )


def try_hold(
    *,
    master_name: str,
    start_at: datetime,
    end_at: datetime,
    client_tg_id: int,
    client_name: str = "",
    client_phone: str | None = None,
    service_titles: list[str] | None = None,
    sqlite_booking_id: str | None = None,
    source: str = "bot",
    actor: str = "client",
    duration_min: int = 60,
) -> tuple[Appointment, bool]:
    """INSERT held. Same client+slot reuses the row (False). Walk-in (tg<=0) never reuses."""
    if not pg_enabled():
        raise RuntimeError("Postgres SoT выключен")
    expire_stale_holds()
    start_at, end_at = _as_utc_span(start_at, end_at)
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            raise KeyError(f"master {master_name!r} not in Postgres — seed from knowledge.md")

        # Walk-in (tg<=0) share the same sentinel — reuse would steal a stranger's row.
        if int(client_tg_id or 0) > 0:
            existing = session.scalar(
                select(Appointment).where(
                    Appointment.master_id == master.id,
                    Appointment.start_at == start_at,
                    Appointment.client_tg_id == client_tg_id,
                    Appointment.status.in_(ACTIVE_STATUSES),
                )
            )
            if existing is not None:
                # PREPAY=false: reuse of own held must confirm, else expire burns /my.
                if (
                    existing.status in ("held", "pending_payment")
                    and not prepay_enabled()
                    and _actor_may_autoconfirm(actor)
                ):
                    _transition_unlocked(session, existing, "confirmed", actor=actor)
                    session.flush()
                    session.refresh(existing)
                _audit(session, actor, "hold_idempotent", existing.id, {"start_at": start_at.isoformat()})
                return existing, False

        _assert_slot_on_schedule(session, master, start_at, end_at)

        service_id = None
        titles = service_titles or []
        if titles:
            svc = session.scalar(
                select(Service).where(
                    Service.master_id == master.id,
                    Service.title == titles[0],
                    Service.is_active.is_(True),
                )
            )
            if svc is not None:
                service_id = svc.id
                # end_at задаёт вызывающий (корзина). Не растягивать duration_min
                # из каталога — иначе строка врёт относительно занятого интервала.

        appt = Appointment(
            master_id=master.id,
            client_tg_id=client_tg_id,
            client_name=client_name or "",
            client_phone=client_phone,
            service_id=service_id,
            services_json={"titles": titles} if titles else None,
            start_at=start_at,
            end_at=end_at,
            status="held",
            hold_until=_now() + timedelta(minutes=hold_minutes()),
            payment_status="none",
            source=source,
            sqlite_booking_id=sqlite_booking_id,
            duration_min=duration_min,
        )
        session.add(appt)
        try:
            session.flush()
        except IntegrityError as e:
            session.rollback()
            log.info("slot conflict master=%s start=%s: %s", master_name, start_at.isoformat(), e)
            raise SlotConflict(str(e)) from e

        if not prepay_enabled() and _actor_may_autoconfirm(actor):
            # PREPAY=false: confirm in the same transaction after explicit hold.
            _transition_unlocked(session, appt, "confirmed", actor=actor)
        _audit(session, actor, "hold_created", appt.id, {
            "master": master_name,
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "prepay": prepay_enabled(),
        })
        session.flush()
        session.refresh(appt)
        return appt, True


def confirm_held(appointment_id: uuid.UUID | str, actor: str) -> Appointment:
    return transition(appointment_id, "confirmed", actor)


def reschedule_take(
    *,
    old_id: uuid.UUID | str,
    master_name: str,
    start_at: datetime,
    end_at: datetime,
    client_tg_id: int,
    client_name: str = "",
    client_phone: str | None = None,
    service_titles: list[str] | None = None,
    sqlite_booking_id: str | None = None,
    duration_min: int = 60,
    actor: str = "client",
) -> tuple[Appointment, bool]:
    """Supersede old first (frees overlap), then INSERT new. Rollback restores old.

    Личность клиента всегда с old: caller (мастер pa:r с or 0) не должен обнулять
    client_tg_id — иначе list_upcoming_for_client не видит строку в /my.
    """
    if not pg_enabled():
        raise RuntimeError("Postgres SoT выключен")
    expire_stale_holds(keep_ids=[str(old_id)])
    start_at, end_at = _as_utc_span(start_at, end_at)
    with session_scope() as session:
        old = _load_appointment(session, str(old_id), follow_superseded=True)
        if old is None:
            raise KeyError(f"appointment {old_id} not found")
        if old.status not in ("confirmed", "held"):
            raise IllegalTransition(old.status, "superseded")

        master = get_master_by_name(session, master_name)
        if master is None:
            raise KeyError(f"master {master_name!r} not in Postgres")

        _assert_slot_on_schedule(session, master, start_at, end_at)

        # Свой слот не должен ловить gist/unique: сначала снимаем old, потом INSERT.
        # Если INSERT падает — rollback вернёт old в confirmed/held.
        _transition_unlocked(session, old, "superseded", actor=actor)
        session.flush()

        # Не копировать sqlite id old на new — lookup по hex иначе попадает в superseded.
        if sqlite_booking_id and old.sqlite_booking_id and str(sqlite_booking_id) == str(old.sqlite_booking_id):
            sqlite_booking_id = None

        # /my ищет по old.client_tg_id. Caller (мастер pa:r с or 0) не должен стереть личность.
        old_titles = list((old.services_json or {}).get("titles") or [])
        new = Appointment(
            master_id=master.id,
            client_tg_id=int(old.client_tg_id),
            client_name=client_name or old.client_name or "",
            client_phone=client_phone or old.client_phone,
            services_json={"titles": list(service_titles) if service_titles else old_titles},
            start_at=start_at,
            end_at=end_at,
            status="held",
            hold_until=_now() + timedelta(minutes=hold_minutes()),
            payment_status="none",
            source="bot",
            sqlite_booking_id=sqlite_booking_id,
            duration_min=duration_min,
            supersedes_id=old.id,
        )
        session.add(new)
        try:
            session.flush()
        except IntegrityError as e:
            session.rollback()
            raise SlotConflict(str(e)) from e

        if not prepay_enabled():
            _transition_unlocked(session, new, "confirmed", actor=actor)
        _audit(session, actor, "reschedule", new.id, {
            "old_id": str(old.id),
            "start_at": start_at.isoformat(),
        })
        session.flush()
        session.refresh(new)
        return new, True


def busy_intervals(
    master_name: str,
    day_start: datetime,
    day_end: datetime,
    exclude_ids: list[str] | None = None,
) -> list[tuple[datetime, datetime]]:
    """Active appointments + time_off. Never Google.

    exclude_ids: PG UUID / sqlite_booking_id текущей записи при переносе —
    свой слот не должен блокировать соседнее окно.
    """
    if not pg_enabled():
        return []
    expire_stale_holds()
    day_start = _as_utc(day_start)
    day_end = _as_utc(day_end)
    exclude = {str(x) for x in (exclude_ids or []) if x}
    out: list[tuple[datetime, datetime]] = []
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return []
        rows = session.scalars(
            select(Appointment).where(
                Appointment.master_id == master.id,
                Appointment.status.in_(ACTIVE_STATUSES),
                Appointment.start_at < day_end,
                Appointment.end_at > day_start,
            )
        ).all()
        for a in rows:
            if exclude and (
                str(a.id) in exclude
                or (a.sqlite_booking_id and str(a.sqlite_booking_id) in exclude)
            ):
                continue
            out.append((_as_utc(a.start_at), _as_utc(a.end_at)))

        tz = ZoneInfo(master.timezone or "Europe/Moscow")
        local_date = day_start.astimezone(tz).date()
        out.extend(_time_off_ranges_unlocked(session, master, local_date))
    return out


SLOT_HOURS = (10, 12, 14, 16, 18, 20)


def slot_hours(custom: list[int] | tuple[int, ...] | None = None) -> tuple[int, ...]:
    """Часы чипов графика: kb.settings, иначе дефолт маникюра 10–20."""
    if custom is not None:
        return tuple(sorted({int(h) for h in custom if 0 <= int(h) <= 23}))
    try:
        from utils import DEFAULT_SETTINGS
        raw = DEFAULT_SETTINGS.get("fixed_slot_hours") or SLOT_HOURS
        return tuple(int(h) for h in raw)
    except Exception:
        return SLOT_HOURS


def normalize_slot_hours(
    hours: list[int] | tuple[int, ...],
    allowed: list[int] | tuple[int, ...] | None = None,
) -> list[int]:
    allowed_set = set(slot_hours(allowed) if allowed is not None else range(0, 24))
    return sorted({int(h) for h in hours if int(h) in allowed_set})


def month_work_map(master_name: str, year: int, month: int) -> dict[str, list[int]]:
    """date iso -> hours. Empty dict = no PG schedule for this month (use knowledge)."""
    if not pg_enabled():
        return {}
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return {}
        return _month_work_map_unlocked(session, master, year, month)


def closed_dates(master_name: str, start: date, end: date) -> set[date]:
    """Дни с пустыми часами в PG (выходной / отпуск). Месяц без строк не считается закрытым."""
    out: set[date] = set()
    if not pg_enabled() or end < start:
        return out
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        mmap = month_work_map(master_name, y, m)
        for key, hours in mmap.items():
            try:
                d = date.fromisoformat(key)
            except ValueError:
                continue
            if start <= d <= end and not hours:
                out.add(d)
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return out


def dump_pg_snapshot() -> dict[str, Any]:
    """JSON-снимок SoT для бэкапа в Telegram (Render без pg_dump)."""
    if not pg_enabled():
        return {"ok": False, "reason": "postgres_off"}
    now = _now()
    horizon = now - timedelta(days=14)
    with session_scope() as session:
        masters = session.scalars(select(Master)).all()
        services = session.scalars(select(Service)).all()
        intervals = session.scalars(select(WorkInterval)).all()
        appts = session.scalars(
            select(Appointment).where(Appointment.end_at >= horizon)
        ).all()
        outbox = session.scalars(
            select(Outbox).where(Outbox.status.in_(("pending", "processing", "dead")))
        ).all()
        return {
            "ok": True,
            "dumped_at": now.isoformat(),
            "masters": [
                {"id": str(m.id), "name": m.name, "tg_user_id": m.tg_user_id,
                 "is_active": m.is_active, "google_calendar_id": m.google_calendar_id}
                for m in masters
            ],
            "services": [
                {"id": str(s.id), "master_id": str(s.master_id), "title": s.title,
                 "duration_min": s.duration_min, "price_minor": s.price_minor,
                 "is_active": s.is_active}
                for s in services
            ],
            "work_intervals": [
                {"id": str(i.id), "master_id": str(i.master_id),
                 "on_date": i.on_date.isoformat() if i.on_date else None,
                 "weekday": i.weekday,
                 "start_local": i.start_local.isoformat() if i.start_local else None,
                 "end_local": i.end_local.isoformat() if i.end_local else None,
                 "kind": i.kind}
                for i in intervals
            ],
            "appointments": [
                {"id": str(a.id), "master_id": str(a.master_id),
                 "client_tg_id": a.client_tg_id, "client_name": a.client_name,
                 "client_phone": a.client_phone, "status": a.status,
                 "start_at": _as_utc(a.start_at).isoformat(),
                 "end_at": _as_utc(a.end_at).isoformat(),
                 "services": (a.services_json or {}).get("titles") or [],
                 "google_event_id": a.google_event_id,
                 "sqlite_booking_id": a.sqlite_booking_id,
                 "duration_min": a.duration_min}
                for a in appts
            ],
            "outbox_open": [
                {"id": str(o.id), "kind": o.kind, "status": o.status,
                 "attempts": o.attempts, "last_error": o.last_error,
                 "next_attempt_at": (
                     _as_utc(o.next_attempt_at).isoformat() if o.next_attempt_at else None
                 ),
                 "payload": o.payload}
                for o in outbox
            ],
        }


def hours_on_date(master_name: str, day: date) -> list[int] | None:
    """None = месяц в PG пуст → knowledge.md.

    Закрытый день — ключ есть и [] (time_off / set_hours=[]), либо ключа нет,
    но месяц уже редактировали (не открывать через stale open_slots).
    Часовой time_off ключ дня не создаёт.
    """
    m = month_work_map(master_name, day.year, day.month)
    if not m:
        return None
    key = day.isoformat()
    if key not in m:
        return []
    return list(m[key])


def set_hours_on_date(
    master_name: str,
    day: date,
    hours: list[int],
    actor: str,
    allowed_hours: list[int] | tuple[int, ...] | None = None,
    prior_hours: list[int] | None = None,
) -> list[int]:
    hours = normalize_slot_hours(hours, allowed_hours)
    if not pg_enabled():
        raise RuntimeError("Postgres выключен")
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            raise KeyError(master_name)
        existing = session.scalars(
            select(WorkInterval).where(
                WorkInterval.master_id == master.id,
                WorkInterval.on_date == day,
            )
        ).all()
        closing_day = not hours
        for iv in existing:
            if _interval_dropped_on_set_hours(iv, closing_day=closing_day):
                session.delete(iv)
        if not hours:
            session.add(WorkInterval(
                master_id=master.id,
                on_date=day,
                weekday=None,
                start_local=time(0, 0),
                end_local=time(23, 59),
                kind="time_off",
            ))
        else:
            for h in hours:
                end_h = min(h + 2, 23)
                session.add(WorkInterval(
                    master_id=master.id,
                    on_date=day,
                    weekday=None,
                    start_local=time(h, 0),
                    end_local=time(end_h, 0),
                    kind="work",
                ))
        payload: dict[str, Any] = {
            "master": master_name, "date": day.isoformat(), "hours": hours,
        }
        # Снимок до закрытия отпуском. /vacation_clear читает его, если Redis пуст.
        if prior_hours is not None:
            payload["prior_hours"] = [int(h) for h in prior_hours]
        _audit(session, actor, "set_hours", None, payload)
    return hours


def weekly_template_hours(day: date, full: list[int], full_weekdays=(0, 1, 2, 3, 4), other_hours=()) -> list[int]:
    """Configurable weekly schedule; no production schedule is embedded."""
    if day.weekday() in set(full_weekdays):
        return list(full)
    return [hour for hour in full if hour in set(other_hours)]


def fill_weekdays(
    master_name: str,
    year: int,
    month: int,
    actor: str,
    allowed_hours: list[int] | tuple[int, ...] | None = None,
    *, full_weekdays=(0, 1, 2, 3, 4), other_hours=(),
) -> int:
    """Fill a month from the configured weekday pattern."""
    from calendar import monthrange
    n = 0
    full = list(slot_hours(allowed_hours))
    for d in range(1, monthrange(year, month)[1] + 1):
        day = date(year, month, d)
        hours = weekly_template_hours(day, full, full_weekdays, other_hours)
        set_hours_on_date(master_name, day, hours, actor, allowed_hours=full)
        if hours:
            n += 1
    return n


def copy_month_schedule(master_name: str, src_year: int, src_month: int,
                        dst_year: int, dst_month: int, actor: str) -> int:
    """Копия по дню недели (мода часов), не по числу месяца."""
    from calendar import monthrange
    from collections import Counter

    src = month_work_map(master_name, src_year, src_month)
    if not src:
        return 0
    votes: dict[int, Counter] = {}
    for iso, hours in src.items():
        try:
            wd = date.fromisoformat(iso).weekday()
        except ValueError:
            continue
        votes.setdefault(wd, Counter())[tuple(int(h) for h in hours)] += 1
    by_wd: dict[int, list[int]] = {
        wd: list(counter.most_common(1)[0][0]) for wd, counter in votes.items()
    }
    last = monthrange(dst_year, dst_month)[1]
    n = 0
    for d in range(1, last + 1):
        day = date(dst_year, dst_month, d)
        hours = list(by_wd.get(day.weekday(), []))
        set_hours_on_date(master_name, day, hours, actor)
        if hours:
            n += 1
    return n


def close_window(
    *,
    master_name: str,
    on_date: date,
    start_local: time,
    end_local: time,
    actor: str,
    reason: str = "time_off",
) -> WorkInterval:
    if not pg_enabled():
        raise RuntimeError("Postgres SoT выключен")
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            raise KeyError(f"master {master_name!r} not in Postgres")
        iv = WorkInterval(
            master_id=master.id,
            on_date=on_date,
            weekday=None,
            start_local=start_local,
            end_local=end_local,
            kind="time_off",
        )
        session.add(iv)
        session.flush()
        _audit(session, actor, "close_window", None, {
            "master": master_name,
            "date": on_date.isoformat(),
            "start": start_local.isoformat(),
            "end": end_local.isoformat(),
            "reason": reason,
        })
        session.refresh(iv)
        return iv


def list_time_off_in_range(master_name: str, start: date, end: date) -> list[dict[str, Any]]:
    """Hourly time_off windows (not full-day off). For /today unblock cards."""
    if not pg_enabled() or end < start:
        return []
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return []
        rows = session.scalars(
            select(WorkInterval)
            .where(
                WorkInterval.master_id == master.id,
                WorkInterval.kind == "time_off",
                WorkInterval.on_date >= start,
                WorkInterval.on_date <= end,
            )
            .order_by(WorkInterval.on_date, WorkInterval.start_local)
        ).all()
        out: list[dict[str, Any]] = []
        for iv in rows:
            if _is_full_day_time_off(iv):
                continue
            out.append(_time_off_public(iv, master))
        return out


def list_time_off_on_date(master_name: str, day: date) -> list[dict[str, Any]]:
    return list_time_off_in_range(master_name, day, day)


def _time_off_public(iv: WorkInterval, master: Master | None) -> dict[str, Any]:
    start = iv.start_local
    end = iv.end_local
    return {
        "id": str(iv.id),
        "on_date": iv.on_date.isoformat() if iv.on_date else None,
        "start_local": start.strftime("%H:%M") if start else "",
        "end_local": end.strftime("%H:%M") if end else "",
        "master_name": master.name if master else "",
        "calendar_id": (master.google_calendar_id if master else None) or "",
    }


def _outbox_for_interval(session, interval_id: str) -> list[Outbox]:
    iid = str(interval_id)
    rows = session.scalars(
        select(Outbox).where(Outbox.kind == "calendar_upsert")
    ).all()
    return [
        row for row in rows
        if str((row.payload or {}).get("work_interval_id") or "") == iid
    ]


def _suppress_pending_block_upserts(session, interval_id: str) -> tuple[str, str]:
    """Skip Google create if unblock beat the worker. Return (event_id, calendar_id)."""
    event_id = ""
    calendar_id = ""
    for row in _outbox_for_interval(session, interval_id):
        payload = dict(row.payload or {})
        event_id = payload.get("google_event_id") or event_id
        calendar_id = payload.get("calendar_id") or calendar_id
        if row.status == "pending":
            row.status = "done"
            row.last_error = "unblocked_before_google"
    return event_id or "", calendar_id or ""


def delete_time_off(interval_id: str, actor: str) -> dict[str, Any] | None:
    """Remove one hourly time_off. Full-day off is a closed day, not a /block."""
    if not pg_enabled():
        raise RuntimeError("Postgres SoT выключен")
    try:
        iid = uuid.UUID(str(interval_id))
    except (ValueError, TypeError):
        return None
    with session_scope() as session:
        iv = session.get(WorkInterval, iid)
        if iv is None or iv.kind != "time_off":
            return None
        if _is_full_day_time_off(iv):
            return None
        master = session.get(Master, iv.master_id)
        info = _time_off_public(iv, master)
        event_id, cal_from_outbox = _suppress_pending_block_upserts(session, str(iv.id))
        info["google_event_id"] = event_id
        if cal_from_outbox:
            info["calendar_id"] = cal_from_outbox
        session.delete(iv)
        _audit(session, actor, "delete_time_off", None, {
            "id": str(iid),
            "master": info.get("master_name"),
            "date": info.get("on_date"),
            "start": info.get("start_local"),
            "end": info.get("end_local"),
        })
        return info


def delete_time_off_covering(
    master_name: str,
    day: date,
    at_local: time,
    actor: str,
) -> list[dict[str, Any]]:
    """Legacy Google unblock: drop hourly time_off that covers at_local."""
    if not pg_enabled():
        return []
    removed: list[dict[str, Any]] = []
    ids: list[str] = []
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return []
        rows = session.scalars(
            select(WorkInterval).where(
                WorkInterval.master_id == master.id,
                WorkInterval.kind == "time_off",
                WorkInterval.on_date == day,
            )
        ).all()
        for iv in rows:
            if _is_full_day_time_off(iv):
                continue
            if iv.start_local <= at_local < iv.end_local:
                ids.append(str(iv.id))
    for iid in ids:
        info = delete_time_off(iid, actor)
        if info:
            removed.append(info)
    return removed


def appointment_to_dict(appt: Appointment, master_name: str = "") -> dict[str, Any]:
    payload = appt.services_json or {}
    titles = payload.get("titles") or []
    start = _as_utc(appt.start_at)
    return {
        "id": str(appt.id),
        "sqlite_booking_id": appt.sqlite_booking_id,
        "master": master_name,
        "client_tg_id": appt.client_tg_id,
        "client_name": appt.client_name or "",
        "client_phone": appt.client_phone,
        "services": titles,
        "start_at": start.isoformat(),
        "end_at": _as_utc(appt.end_at).isoformat(),
        "datetime_iso": start.isoformat(),
        "status": appt.status,
        "google_event_id": appt.google_event_id,
        "calendar_event_id": appt.google_event_id,
        "source": appt.source,
        "duration_min": appt.duration_min,
        "reminder_confirmed": bool(payload.get("reminder_confirmed")),
    }


def _follow_live(session, appt: Appointment | None) -> Appointment | None:
    """superseded → строка WHERE supersedes_id = old.id, по цепочке до живой."""
    if appt is None:
        return None
    seen: set[uuid.UUID] = set()
    while appt is not None and appt.status == "superseded":
        if appt.id in seen:
            break
        seen.add(appt.id)
        nxt = session.scalar(
            select(Appointment)
            .where(Appointment.supersedes_id == appt.id)
            .order_by(Appointment.created_at.desc())
        )
        if nxt is None:
            break
        appt = nxt
    return appt


def _pick_sqlite_row(rows: list[Appointment]) -> Appointment | None:
    if not rows:
        return None
    active = [a for a in rows if a.status in ACTIVE_STATUSES]
    if active:
        return max(active, key=lambda a: a.updated_at or a.created_at)
    return rows[0]


def _find_raw_appointment(session, key: str) -> Appointment | None:
    try:
        appt = session.get(Appointment, uuid.UUID(str(key)))
        if appt is not None:
            return appt
    except (ValueError, TypeError):
        pass
    rows = list(session.scalars(
        select(Appointment).where(Appointment.sqlite_booking_id == str(key))
    ).all())
    picked = _pick_sqlite_row(rows)
    if picked is not None:
        return picked
    return session.scalar(
        select(Appointment).where(Appointment.google_event_id == str(key))
    )


def _load_appointment(session, key: str, *, follow_superseded: bool = True) -> Appointment | None:
    appt = _find_raw_appointment(session, str(key))
    if follow_superseded:
        return _follow_live(session, appt)
    return appt


def get_appointment_dict(key: str, *, follow_superseded: bool = True) -> dict[str, Any] | None:
    """Load by PG UUID, sqlite_booking_id, or google_event_id.

    По умолчанию superseded → живая строка. `resolved_from` = исходный UUID, если ушли по цепочке.
    """
    if not pg_enabled() or not key:
        return None
    with session_scope() as session:
        raw = _find_raw_appointment(session, str(key))
        if raw is None:
            return None
        appt = _follow_live(session, raw) if follow_superseded else raw
        if appt is None:
            return None
        master = session.get(Master, appt.master_id)
        d = appointment_to_dict(appt, master.name if master else "")
        if follow_superseded and str(appt.id) != str(raw.id):
            d["resolved_from"] = str(raw.id)
        return d


def mark_reminder_confirmed(key: str) -> dict[str, Any] | None:
    """Клиент нажал «Подтверждаю» на напоминании. Флаг в services_json, без миграции."""
    if not pg_enabled() or not key:
        return None
    with session_scope() as session:
        appt = _load_appointment(session, str(key))
        if appt is None:
            return None
        payload = dict(appt.services_json or {})
        payload["reminder_confirmed"] = True
        appt.services_json = payload
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(appt, "services_json")
        appt.updated_at = _now()
        session.flush()
        master = session.get(Master, appt.master_id)
        return appointment_to_dict(appt, master.name if master else "")


def list_upcoming_for_client(tg_id: int, now: datetime) -> list[dict[str, Any]]:
    if not pg_enabled():
        return []
    now = _as_utc(now)
    with session_scope() as session:
        rows = session.scalars(
            select(Appointment)
            .where(
                Appointment.client_tg_id == int(tg_id),
                Appointment.status.in_(ACTIVE_STATUSES),
                Appointment.start_at > now,
            )
            .order_by(Appointment.start_at)
        ).all()
        out = []
        for a in rows:
            master = session.get(Master, a.master_id)
            out.append(appointment_to_dict(a, master.name if master else ""))
        return out


def cancel_appointment(key: str, actor: str, reason: str = "client_cancel") -> dict[str, Any] | None:
    """Cancel in Postgres. Idempotent if already cancelled. Returns dict or None if missing."""
    if not pg_enabled():
        return None
    with session_scope() as session:
        appt = _load_appointment(session, key)
        if appt is None:
            return None
        master = session.get(Master, appt.master_id)
        name = master.name if master else ""
        if appt.status in ("cancelled", "expired", "superseded"):
            d = appointment_to_dict(appt, name)
            d["already"] = True
            return d
        if appt.status not in ACTIVE_STATUSES:
            d = appointment_to_dict(appt, name)
            d["already"] = True
            return d
        _transition_unlocked(session, appt, "cancelled", actor=actor, cancel_reason=reason)
        session.flush()
        d = appointment_to_dict(appt, name)
        d["already"] = False
        return d


def list_for_master(master_name: str, day_start: datetime, day_end: datetime) -> list[dict[str, Any]]:
    if not pg_enabled():
        return []
    day_start = _as_utc(day_start)
    day_end = _as_utc(day_end)
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return []
        rows = session.scalars(
            select(Appointment)
            .where(
                Appointment.master_id == master.id,
                Appointment.start_at < day_end,
                Appointment.end_at > day_start,
                Appointment.status.in_(("held", "pending_payment", "confirmed", "completed", "no_show")),
            )
            .order_by(Appointment.start_at)
        ).all()
        return [appointment_to_dict(a, master.name) for a in rows]


def list_services(master_name: str) -> list[dict[str, Any]]:
    if not pg_enabled():
        return []
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return []
        rows = session.scalars(
            select(Service).where(Service.master_id == master.id).order_by(Service.sort_order, Service.title)
        ).all()
        return [
            {
                "id": str(s.id),
                "title": s.title,
                "duration_min": s.duration_min,
                "price_minor": s.price_minor,
                "is_active": s.is_active,
            }
            for s in rows
        ]


def update_service(
    service_id: str,
    **fields: Any,
) -> dict[str, Any] | None:
    if not pg_enabled():
        return None
    aid = uuid.UUID(str(service_id))
    master_name = fields.pop("master_name", None)
    allowed = {"is_active", "price_minor", "duration_min", "title"}
    with session_scope() as session:
        row = session.get(Service, aid)
        if row is None:
            return None
        if master_name:
            master = get_master_by_name(session, str(master_name))
            if master is None or row.master_id != master.id:
                return None
        for k, v in fields.items():
            if k in allowed:
                setattr(row, k, v)
        session.flush()
        return {
            "id": str(row.id),
            "title": row.title,
            "duration_min": row.duration_min,
            "price_minor": row.price_minor,
            "is_active": row.is_active,
        }


def week_stats(master_name: str, day_start: datetime, day_end: datetime) -> dict[str, int]:
    if not pg_enabled():
        return {"confirmed": 0, "cancelled": 0, "no_show": 0, "completed": 0}
    day_start = _as_utc(day_start)
    day_end = _as_utc(day_end)
    counts = {"confirmed": 0, "cancelled": 0, "no_show": 0, "completed": 0, "superseded": 0}
    with session_scope() as session:
        master = get_master_by_name(session, master_name)
        if master is None:
            return counts
        rows = session.scalars(
            select(Appointment).where(
                Appointment.master_id == master.id,
                Appointment.start_at >= day_start,
                Appointment.start_at < day_end,
            )
        ).all()
        for a in rows:
            if a.status in counts:
                counts[a.status] += 1
    return counts


def enqueue_missing_calendar() -> int:
    """Queue Calendar upsert for live appointments that never got an event (GOOGLE was off)."""
    if not pg_enabled():
        return 0
    n = 0
    now = _now()
    with session_scope() as session:
        rows = session.scalars(
            select(Appointment).where(
                Appointment.status.in_(ACTIVE_STATUSES),
                Appointment.google_event_id.is_(None),
                Appointment.end_at >= now,
            )
        ).all()
        pending_ids = set()
        pending_rows = session.scalars(
            select(Outbox).where(
                Outbox.kind == "calendar_upsert",
                Outbox.status.in_(("pending", "processing", "done", "dead")),
            )
        ).all()
        for ob in pending_rows:
            aid = (ob.payload or {}).get("appointment_id")
            if aid:
                pending_ids.add(str(aid))
        for appt in rows:
            if str(appt.id) in pending_ids:
                continue
            payload = _calendar_payload(session, appt)
            if not payload.get("calendar_id"):
                continue
            enqueue_outbox(session, "calendar_upsert", payload)
            n += 1
    if n:
        log.info("enqueued %s missing calendar upserts", n)
    return n


def set_google_event_id(appointment_id: uuid.UUID | str, event_id: str | None) -> None:
    if not pg_enabled() or not appointment_id:
        return
    try:
        aid = appointment_id if isinstance(appointment_id, uuid.UUID) else uuid.UUID(str(appointment_id))
    except Exception:
        return
    with session_scope() as session:
        appt = session.get(Appointment, aid)
        if appt is None:
            return
        appt.google_event_id = event_id
        appt.updated_at = _now()


def lookup_pg_id(sqlite_booking_id: str | None) -> uuid.UUID | None:
    if not pg_enabled() or not sqlite_booking_id:
        return None
    with session_scope() as session:
        appt = _load_appointment(session, str(sqlite_booking_id), follow_superseded=True)
        return appt.id if appt else None


def _parse_price_minor(price: str) -> int:
    digits = re.sub(r"[^\d]", "", price or "")
    if not digits:
        return 0
    return int(digits) * 100  # rubles → kopecks if knowledge stores whole rubles


def _parse_duration_min(duration: str, default: int = 0) -> int:
    """«120 мин» → 120. «—» / empty → 0 (addon), not the old seed default 60."""
    m = re.search(r"(\d+)", duration or "")
    return int(m.group(1)) if m else default


def seed_from_knowledge(kb: Any) -> None:
    """Idempotent upsert of masters/services from knowledge.md."""
    if not pg_enabled() or kb is None:
        return
    default_tz = os_tz()
    inserted = 0
    with session_scope() as session:
        for sort_i, (name, m) in enumerate(kb.masters.items()):
            tg_id = None
            raw = str(getattr(m, "telegram_id", "") or "").strip()
            if raw.isdigit():
                tg_id = int(raw)
            row = session.scalar(select(Master).where(Master.name == name))
            cal = (getattr(m, "calendar_id", None) or "").strip() or None
            if cal and "заполнить" in cal.lower():
                cal = None
            if row is None:
                row = Master(
                    name=name,
                    tg_user_id=tg_id,
                    timezone=default_tz,
                    google_calendar_id=cal,
                    is_active=True,
                )
                session.add(row)
                session.flush()
            else:
                if tg_id:
                    row.tg_user_id = tg_id
                row.google_calendar_id = cal
                row.is_active = True

            for svc in kb.services:
                masters = list(getattr(svc, "masters", None) or [])
                if masters and name not in masters:
                    continue
                existing = session.scalar(
                    select(Service).where(Service.master_id == row.id, Service.title == svc.name)
                )
                if existing is None:
                    session.add(Service(
                        master_id=row.id,
                        title=svc.name,
                        duration_min=_parse_duration_min(getattr(svc, "duration", "") or ""),
                        price_minor=_parse_price_minor(getattr(svc, "price", "") or ""),
                        buffer_min=0,
                        is_active=True,
                        sort_order=sort_i,
                    ))
                    inserted += 1
                else:
                    # existing: do not touch price_minor / is_active.
                    # Master edits those in the bot; knowledge.md is only a template
                    # for rows that are not in Postgres yet.
                    # Repair: old parser stored «—» as 60. Leave 30/90 (master set).
                    kb_dur = getattr(svc, "duration", "") or ""
                    if existing.duration_min == 60 and not re.search(r"\d", kb_dur):
                        existing.duration_min = 0
        log.info("seeded masters/services from knowledge.md insert=%s", inserted)


def os_tz() -> str:
    import os
    tz = (os.getenv("TZ") or "Europe/Moscow").strip()
    return tz or "Europe/Moscow"


_MONTHS_RU = (
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)

_INDEX_STATUSES = ("held", "pending_payment", "confirmed", "completed", "no_show")
_STATS_VISITS = frozenset({"confirmed", "completed"})


def phone_key(phone: str | None) -> str:
    """Последние 10 цифр. 8XXXXXXXXXX → как 7XXXXXXXXXX."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("8") and len(digits) == 11:
        digits = "7" + digits[1:]
    if len(digits) >= 10:
        return digits[-10:]
    return digits


def format_month_map_text(year: int, month: int, mmap: dict[str, list[int]]) -> str:
    """Текст графика из month_work_map. Пустой mmap → пустая строка (брать knowledge)."""
    if not mmap:
        return ""
    from calendar import monthrange
    name = _MONTHS_RU[month - 1] if 1 <= month <= 12 else f"{month}"
    last = monthrange(year, month)[1]
    work: list[tuple[int, list[int]]] = []
    off: list[int] = []
    for d in range(1, last + 1):
        key = f"{year:04d}-{month:02d}-{d:02d}"
        if key not in mmap:
            continue
        hours = list(mmap[key] or [])
        if hours:
            work.append((d, hours))
        else:
            off.append(d)
    if not work and not off:
        return ""
    lines = [f"<b>{name} {year}</b>"]
    groups: list[tuple[int, int, tuple[int, ...]]] = []
    for d, hours in work:
        ht = tuple(hours)
        if groups and groups[-1][2] == ht and groups[-1][1] == d - 1:
            groups[-1] = (groups[-1][0], d, ht)
        else:
            groups.append((d, d, ht))
    for a, b, hours in groups:
        span = f"{a}" if a == b else f"{a}–{b}"
        hs = ", ".join(f"{h}:00" for h in hours)
        lines.append(f"• {span}: {hs}")
    if off:
        lines.append("выходные: " + ", ".join(str(x) for x in off))
    return "\n".join(lines)


def format_live_schedule(master_name: str, today: date, months: int = 2) -> str | None:
    """Текущий и следующий месяц из PG. None = месяца в PG нет, брать knowledge.md."""
    if not pg_enabled() or not master_name:
        return None
    parts: list[str] = []
    y, m = today.year, today.month
    for _ in range(max(1, months)):
        text = format_month_map_text(y, m, month_work_map(master_name, y, m))
        if text:
            parts.append(text)
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return "\n".join(parts) if parts else None


def schedule_one_liner(master_name: str, today: date) -> str | None:
    """Короткая строка для /masters. None = нет PG-месяца."""
    if not pg_enabled() or not master_name:
        return None
    mmap = month_work_map(master_name, today.year, today.month)
    if not mmap:
        return None
    work_days = sum(1 for hours in mmap.values() if hours)
    last = 0
    try:
        from calendar import monthrange
        last = monthrange(today.year, today.month)[1]
    except Exception:
        last = len(mmap)
    name = _MONTHS_RU[today.month - 1]
    return f"{name}: {work_days} раб. дн. из {last} (график из бота)"


def list_for_client(tg_id: int, *, limit: int = 80) -> list[dict[str, Any]]:
    """История клиента, новые сверху. Не только upcoming."""
    if not pg_enabled() or int(tg_id or 0) <= 0:
        return []
    with session_scope() as session:
        rows = session.scalars(
            select(Appointment)
            .where(Appointment.client_tg_id == int(tg_id))
            .order_by(Appointment.start_at.desc())
            .limit(max(1, int(limit)))
        ).all()
        out = []
        for a in rows:
            master = session.get(Master, a.master_id)
            out.append(appointment_to_dict(a, master.name if master else ""))
        return out


def list_by_phone(phone: str, *, limit: int = 80) -> list[dict[str, Any]]:
    """Записи по телефону (walk-in и бот). Сравнение по 10 цифрам."""
    key = phone_key(phone)
    if not pg_enabled() or len(key) < 10:
        return []
    with session_scope() as session:
        rows = session.scalars(
            select(Appointment)
            .where(Appointment.client_phone.isnot(None))
            .order_by(Appointment.start_at.desc())
            .limit(500)
        ).all()
        masters = {m.id: m.name for m in session.scalars(select(Master)).all()}
        out: list[dict[str, Any]] = []
        for a in rows:
            if phone_key(a.client_phone) != key:
                continue
            out.append(appointment_to_dict(a, masters.get(a.master_id, "")))
            if len(out) >= limit:
                break
        return out


def list_client_index(*, limit: int = 200) -> list[dict[str, Any]]:
    """Уникальные клиенты из PG: tg или телефон. Новые сверху."""
    if not pg_enabled():
        return []
    with session_scope() as session:
        rows = session.scalars(
            select(Appointment)
            .where(Appointment.status.in_(_INDEX_STATUSES))
            .order_by(Appointment.start_at.desc())
            .limit(2000)
        ).all()
        grouped: dict[tuple, dict[str, Any]] = {}
        order: list[tuple] = []
        for a in rows:
            tg = int(a.client_tg_id or 0)
            if tg > 0:
                k: tuple = ("tg", tg)
            else:
                pk = phone_key(a.client_phone)
                if not pk:
                    continue
                k = ("ph", pk)
            if k not in grouped:
                grouped[k] = {
                    "client_tg_id": tg,
                    "client_name": a.client_name or "",
                    "client_phone": a.client_phone or "",
                    "visits": 0,
                    "last_iso": _as_utc(a.start_at).isoformat(),
                    "walk_in": tg <= 0,
                    "phone_key": phone_key(a.client_phone),
                }
                order.append(k)
            grouped[k]["visits"] += 1
            if a.client_name and not grouped[k]["client_name"]:
                grouped[k]["client_name"] = a.client_name
            if a.client_phone and not grouped[k]["client_phone"]:
                grouped[k]["client_phone"] = a.client_phone
        return [grouped[k] for k in order[:limit]]


def list_since(since: datetime, *, until: datetime | None = None) -> list[dict[str, Any]]:
    if not pg_enabled():
        return []
    since = _as_utc(since)
    until_utc = _as_utc(until) if until is not None else None
    with session_scope() as session:
        q = select(Appointment).where(Appointment.start_at >= since)
        if until_utc is not None:
            q = q.where(Appointment.start_at < until_utc)
        rows = session.scalars(q.order_by(Appointment.start_at)).all()
        masters = {m.id: m.name for m in session.scalars(select(Master)).all()}
        return [appointment_to_dict(a, masters.get(a.master_id, "")) for a in rows]


def booking_stats_from_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Счётчики для /stats. Визиты = confirmed+completed."""
    total = 0
    unique: set[str] = set()
    by_master: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_service: dict[str, int] = {}
    for r in rows or []:
        st = str(r.get("status") or "confirmed")
        by_status[st] = by_status.get(st, 0) + 1
        tg = int(r.get("client_tg_id") or 0)
        if tg > 0:
            unique.add(f"tg:{tg}")
        else:
            unique.add(f"p:{phone_key(r.get('client_phone')) or r.get('id')}")
        if st in _STATS_VISITS:
            total += 1
            master = r.get("master") or "?"
            by_master[master] = by_master.get(master, 0) + 1
            for title in r.get("services") or []:
                name = str(title).strip()[:40]
                if name:
                    by_service[name] = by_service.get(name, 0) + 1
    return {
        "total_bookings": total,
        "unique_clients": len(unique),
        "by_master": by_master,
        "by_status": by_status,
        "by_service": by_service,
    }

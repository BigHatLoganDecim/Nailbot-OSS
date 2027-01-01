"""
Команды мастера: /today, /tomorrow, /week, /income, /block.
Плюс callback'и отмены/разблокировки слота из расписания мастера.

Внешний API:
  - cmd_today, cmd_tomorrow, cmd_week, cmd_income — для меню (menu:today и т.д.)
"""

from __future__ import annotations

import datetime as _dt
import logging
import re
import time

from telebot import types

log = logging.getLogger("nailbot.handlers.master")

INCOME_STATUSES = frozenset({"confirmed", "completed"})
PRICE_LIST_MAX_ROWS = 80
SCHED_PG_DOWN = "Postgres недоступен, график не открылся."
BLOCKED_HOUR_HINT = "Закрыто /block. Снять — в /today"


def schedule_hour_button_label(hour: int, open_hours, blocked_hours) -> str:
    """✅ рабочий час. 🚫 часовой /block — никогда ✅. · часа нет в графике."""
    h = int(hour)
    blocked = {int(x) for x in (blocked_hours or [])}
    if h in blocked:
        return f"🚫{h:02d}"
    open_set = {int(x) for x in (open_hours or [])}
    if h in open_set:
        return f"✅{h:02d}"
    return f"·{h:02d}"


def schedule_day_hours_text(open_hours, blocked_hours) -> str:
    """Рабочие слоты без часов, закрытых /block. Закрытые — отдельной строкой."""
    blocked = [int(h) for h in (blocked_hours or [])]
    blocked_set = set(blocked)
    shown = [int(h) for h in (open_hours or []) if int(h) not in blocked_set]
    if shown:
        slots = ", ".join(f"{h:02d}:00" for h in shown)
    elif blocked:
        slots = "нет открытых"
    else:
        slots = "выходной"
    line = f"Слоты: {slots}"
    if blocked:
        closed = ", ".join(f"{h:02d}:00" for h in blocked)
        line += f"\nЗакрыто /block: {closed}"
    return line


def master_reschedule_client_tg(row: dict | None) -> int:
    """0 = walk-in / нет Telegram — карточкой не переносим (иначе /my пустой)."""
    try:
        return int((row or {}).get("client_tg_id") or 0)
    except (TypeError, ValueError):
        return 0


def parse_master_reschedule_time(data: str) -> tuple[str | None, int | None]:
    """mr:t:14 → (None, 14). mr:t:2026-10-06:14 → (дата, 14). Мусор → (None, None).

    Старая клавиатура без даты остаётся на дне из сессии.
    """
    prefix = "mr:t:"
    if not (data or "").startswith(prefix):
        return None, None
    rest = data[len(prefix):]
    if not rest:
        return None, None
    day_s: str | None = None
    hour_s = rest
    if ":" in rest:
        day_s, hour_s = rest.split(":", 1)
        try:
            _dt.date.fromisoformat(day_s)
        except ValueError:
            return None, None
    try:
        hour = int(hour_s)
    except ValueError:
        return None, None
    if not 0 <= hour <= 23:
        return None, None
    return day_s, hour


_MOSCOW_TZ_NAME = "Europe/Moscow"


def iso_to_moscow(iso: str) -> _dt.datetime:
    """ISO из Postgres (UTC, суффикс Z или +00:00) → aware Europe/Moscow.

    Без смещения строка считается UTC: так пишет appointment_to_dict.
    """
    from zoneinfo import ZoneInfo
    raw = str(iso).replace("Z", "+00:00")
    dt = _dt.datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(ZoneInfo(_MOSCOW_TZ_NAME))


def format_appt_when_moscow(row: dict | None, fallback: str = "—") -> str:
    """PG start_at / datetime_iso (UTC) → «16.09 10:00» Москва. Не сырой iso."""
    if not row:
        return fallback
    pretty = str((row or {}).get("datetime") or "").strip()
    if pretty and "T" not in pretty:
        return pretty
    iso = (row or {}).get("datetime_iso") or (row or {}).get("start_at") or ""
    if not iso:
        return pretty or fallback
    try:
        return iso_to_moscow(iso).strftime("%d.%m %H:%M")
    except Exception:
        return pretty or fallback


def income_from_appointment_rows(rows: list[dict], price_rub_fn) -> dict:
    """Сумма и визиты из PG-строк. price_rub_fn(titles) → рубли."""
    total = 0
    visits = 0
    services_count: dict[str, int] = {}
    for row in rows or []:
        if (row.get("status") or "confirmed") not in INCOME_STATUSES:
            continue
        titles = list(row.get("services") or [])
        visits += 1
        try:
            total += int(price_rub_fn(titles) or 0)
        except Exception:
            pass
        for name in titles:
            services_count[name] = services_count.get(name, 0) + 1
    return {"total": total, "visits": visits, "services": services_count}


def register(ctx) -> dict:
    """
    ctx должен содержать:
      bot, state_store, scheduler,
      master_by_telegram_id, fetch_events_for_range, calendar_service,
      now_moscow, db (optional).
    """
    bot = ctx.bot
    kb = ctx.kb
    state_store = ctx.state_store
    scheduler = ctx.scheduler
    db = getattr(ctx, "db", None)  # Long-term database

    def _send_master_events(chat_id: int, title: str, events: list[dict], master) -> None:
        """Отправляет события мастера отдельными сообщениями с кнопкой отмены для каждого."""
        if not events:
            bot.send_message(chat_id, f"<b>{title}</b>\n\nЗаписей нет.", parse_mode="HTML")
            return
        if title:
            bot.send_message(chat_id, f"<b>{title}</b>", parse_mode="HTML")
        now = ctx.now_moscow()
        for e in events:
            start_iso = e.get("start", {}).get("dateTime") or e.get("start", {}).get("date", "")
            try:
                dt = _dt.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
                when = dt.strftime("%d.%m %H:%M") if "T" in start_iso else dt.strftime("%d.%m весь день")
                is_past = dt < now
            except Exception:
                when = start_iso
                is_past = False
            summary = e.get("summary", "(без названия)")
            desc = (e.get("description", "") or "").strip()
            if len(desc) > 600:
                desc = desc[:600] + "…"

            text = f"<b>{when}</b> — {summary}"
            if desc:
                text += f"\n\n{desc}"

            markup = None
            event_id = e.get("id", "")
            if event_id and "Telegram ID" in desc:
                m_id = re.search(r"Telegram ID клиента:\s*(\d+)", desc)
                client_id = m_id.group(1) if m_id else None
                markup = types.InlineKeyboardMarkup(row_width=2)
                row = []
                if client_id:
                    row.append(types.InlineKeyboardButton("🪪 Карточка",
                                                           callback_data=f"card:{client_id}"))
                row.append(types.InlineKeyboardButton("❌ Отменить",
                                                        callback_data=f"mc:{event_id}"))
                markup.row(*row)
                # «Не пришёл» — только для прошедших записей
                if is_past:
                    markup.add(types.InlineKeyboardButton(
                        "👻 Не пришёл",
                        callback_data=f"mns:{event_id}",
                    ))
            elif event_id and summary.startswith("🚫"):
                markup = types.InlineKeyboardMarkup()
                markup.add(types.InlineKeyboardButton(
                    "🔓 Снять блокировку",
                    callback_data=f"mu:{event_id}",
                ))

            try:
                bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
            except Exception as e_send:
                log.warning("master events: ошибка отправки: %s", e_send)
            time.sleep(0.05)

    def _block_calendar_id(master) -> str:
        cal = (getattr(master, "calendar_id", None) or "").strip()
        if not cal or "заполнить" in cal.lower():
            return ""
        return cal

    def _send_time_off_cards(chat_id: int, offs: list[dict]) -> None:
        for off in offs or []:
            day_s = off.get("on_date") or ""
            try:
                when = _dt.date.fromisoformat(day_s).strftime("%d.%m")
            except Exception:
                when = day_s
            start_s = off.get("start_local") or "?"
            end_s = off.get("end_local") or "?"
            text = f"<b>{when} {start_s}–{end_s}</b> — 🚫 закрыто"
            markup = types.InlineKeyboardMarkup()
            iid = off.get("id") or ""
            if iid:
                markup.add(types.InlineKeyboardButton(
                    "🔓 Снять блокировку",
                    callback_data=f"to:{iid}",
                ))
            try:
                bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
            except Exception as e_send:
                log.warning("master time_off: ошибка отправки: %s", e_send)
            time.sleep(0.05)

    def _send_master_appointments(chat_id: int, title: str, rows: list[dict]) -> None:
        if not rows:
            bot.send_message(chat_id, f"<b>{title}</b>\n\nЗаписей нет.", parse_mode="HTML")
            return
        bot.send_message(chat_id, f"<b>{title}</b>", parse_mode="HTML")
        now = ctx.now_moscow()
        for row in rows:
            try:
                dt = _dt.datetime.fromisoformat(row["start_at"].replace("Z", "+00:00"))
                when = dt.astimezone(now.tzinfo).strftime("%d.%m %H:%M")
                is_past = dt < now
            except Exception:
                when = row.get("start_at") or "—"
                is_past = False
            services = ", ".join(row.get("services") or []) or "—"
            name = row.get("client_name") or "клиент"
            phone = row.get("client_phone") or "—"
            st = row.get("status") or ""
            text = (
                f"<b>{when}</b> — {st}\n"
                f"{name} · {phone}\n"
                f"{services}"
            )
            markup = types.InlineKeyboardMarkup(row_width=2)
            aid = row.get("id") or ""
            uid = row.get("client_tg_id")
            buttons = []
            if uid:
                buttons.append(types.InlineKeyboardButton("🪪 Карточка", callback_data=f"card:{uid}"))
            if st in ("held", "pending_payment", "confirmed"):
                buttons.append(types.InlineKeyboardButton("❌ Отменить", callback_data=f"pa:c:{aid}"))
            if buttons:
                markup.row(*buttons)
            if st == "confirmed":
                markup.row(
                    types.InlineKeyboardButton("✅ Пришёл", callback_data=f"pa:d:{aid}"),
                    types.InlineKeyboardButton("👻 Не пришёл", callback_data=f"pa:n:{aid}"),
                )
                if not is_past and master_reschedule_client_tg(row) > 0:
                    markup.add(types.InlineKeyboardButton(
                        "🔄 Перенести", callback_data=f"pa:r:{aid}",
                    ))
            elif st == "no_show":
                markup.add(types.InlineKeyboardButton("✅ Всё-таки пришёл", callback_data=f"pa:d:{aid}"))
            bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
            time.sleep(0.05)

    def _master_range(master, start, end, title: str, chat_id: int) -> None:
        try:
            from database.pg import pg_enabled
            from database.appointments import list_for_master, list_time_off_in_range
            if pg_enabled():
                rows = list_for_master(master.name, start, end)
                start_d = start.date() if hasattr(start, "date") else start
                end_d = start_d
                if hasattr(end, "date"):
                    end_d = (end - _dt.timedelta(microseconds=1)).date()
                offs = list_time_off_in_range(master.name, start_d, end_d)
                if not rows and not offs:
                    bot.send_message(chat_id, f"<b>{title}</b>\n\nЗаписей нет.", parse_mode="HTML")
                    return
                if rows:
                    _send_master_appointments(chat_id, title, rows)
                else:
                    bot.send_message(chat_id, f"<b>{title}</b>", parse_mode="HTML")
                _send_time_off_cards(chat_id, offs)
                return
        except Exception as e:
            log.warning("master list pg: %s", e)
        cal_id = (getattr(master, "calendar_id", None) or "").strip()
        if not cal_id or "заполнить" in cal_id.lower():
            bot.send_message(chat_id, f"<b>{title}</b>\n\nЗаписей нет.", parse_mode="HTML")
            return
        events = ctx.fetch_events_for_range(master, start, end)
        _send_master_events(chat_id, title, events, master)

    @bot.message_handler(commands=["today", "сегодня"])
    def cmd_today(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        now = ctx.now_moscow()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + _dt.timedelta(days=1)
        _master_range(master, start, end, f"📅 Сегодня — {master.name}", message.chat.id)

    @bot.message_handler(commands=["tomorrow", "завтра"])
    def cmd_tomorrow(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        now = ctx.now_moscow()
        start = (now + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + _dt.timedelta(days=1)
        _master_range(master, start, end, f"📅 Завтра — {master.name}", message.chat.id)

    @bot.message_handler(commands=["week", "неделя"])
    def cmd_week(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        now = ctx.now_moscow()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + _dt.timedelta(days=7)
        _master_range(master, start, end, f"📅 Ближайшие 7 дней — {master.name}", message.chat.id)

    def _sched_month_text(master_name: str, year: int, month: int, mmap: dict) -> str:
        from calendar import monthrange, month_name
        names = ["", "январь", "февраль", "март", "апрель", "май", "июнь",
                 "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
        last = monthrange(year, month)[1]
        work_days = sum(1 for d in range(1, last + 1) if mmap.get(f"{year:04d}-{month:02d}-{d:02d}"))
        return (
            f"🗓 <b>График — {master_name}</b>\n"
            f"{names[month]} {year}: рабочих дней {work_days}/{last}\n"
            f"🟢 точка = рабочий. Нажми день — слоты 10/12/14/16/18/20.\n"
            f"<i>Как только правишь месяц здесь, knowledge.md для него больше не действует.</i>"
        )

    def _sched_month_kb(year: int, month: int, mmap: dict) -> types.InlineKeyboardMarkup:
        from calendar import monthrange, weekday
        last = monthrange(year, month)[1]
        kb_ = types.InlineKeyboardMarkup(row_width=7)
        kb_.row(*[types.InlineKeyboardButton(x, callback_data="gs:noop") for x in
                  ("пн", "вт", "ср", "чт", "пт", "сб", "вс")])
        # pad first week
        pad = weekday(year, month, 1)  # Mon=0
        row = [types.InlineKeyboardButton(" ", callback_data="gs:noop") for _ in range(pad)]
        for d in range(1, last + 1):
            key = f"{year:04d}-{month:02d}-{d:02d}"
            hours = mmap.get(key) or []
            label = f"{d}{'·' if hours else ''}"
            row.append(types.InlineKeyboardButton(label, callback_data=f"gs:d:{key}"))
            if len(row) == 7:
                kb_.row(*row)
                row = []
        if row:
            while len(row) < 7:
                row.append(types.InlineKeyboardButton(" ", callback_data="gs:noop"))
            kb_.row(*row)
        prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
        next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
        kb_.row(
            types.InlineKeyboardButton("◀️", callback_data=f"gs:m:{prev_y:04d}-{prev_m:02d}"),
            types.InlineKeyboardButton("▶️", callback_data=f"gs:m:{next_y:04d}-{next_m:02d}"),
        )
        kb_.row(
            types.InlineKeyboardButton("Шаблон недели", callback_data=f"gs:fill:{year:04d}-{month:02d}"),
            types.InlineKeyboardButton("Копия прошлого", callback_data=f"gs:copy:{year:04d}-{month:02d}"),
        )
        kb_.add(types.InlineKeyboardButton("◀️ Меню мастера", callback_data="menu:master"))
        return kb_

    def cmd_edit_schedule(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        now = ctx.now_moscow()
        _show_sched_month(
            message.chat.id, master, now.year, now.month, message.message_id,
        )

    def _sched_error_kb() -> types.InlineKeyboardMarkup:
        kb_ = types.InlineKeyboardMarkup()
        kb_.add(types.InlineKeyboardButton("◀️ Меню мастера", callback_data="menu:master"))
        return kb_

    def _sched_send(chat_id: int, text: str, markup=None, message_id: int | None = None) -> None:
        if message_id:
            try:
                bot.edit_message_text(
                    text, chat_id=chat_id, message_id=message_id,
                    reply_markup=markup, parse_mode="HTML",
                )
                return
            except Exception:
                pass
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

    def _show_sched_month(chat_id: int, master, year: int, month: int, message_id: int | None = None) -> None:
        from database.pg import pg_enabled
        from database.appointments import month_work_map
        if not pg_enabled():
            _sched_send(chat_id, SCHED_PG_DOWN, _sched_error_kb(), message_id)
            return
        try:
            mmap = month_work_map(master.name, year, month)
        except Exception as e:
            log.exception("schedule month_work_map: %s", e)
            _sched_send(chat_id, SCHED_PG_DOWN, _sched_error_kb(), message_id)
            return
        text = _sched_month_text(master.name, year, month, mmap)
        kb_ = _sched_month_kb(year, month, mmap)
        _sched_send(chat_id, text, kb_, message_id)

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("gs:"))
    def on_schedule_grid(call: types.CallbackQuery) -> None:
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Только для мастера")
            return
        parts = (call.data or "").split(":")
        kind = parts[1] if len(parts) > 1 else ""
        if kind == "noop":
            bot.answer_callback_query(call.id)
            return
        actor = f"master:{call.from_user.id}"
        try:
            from database.appointments import (
                blocked_slot_hours, copy_month_schedule, fill_weekdays,
                hours_on_date, list_time_off_on_date, month_work_map,
                set_hours_on_date,
            )
            SLOT_HOURS = _live_slot_hours()
        except Exception as e:
            bot.answer_callback_query(call.id, str(e), show_alert=True)
            return

        def _gs_write_fail(e: Exception) -> None:
            log.exception("gs %s: %s", kind, e)
            try:
                bot.answer_callback_query(
                    call.id, "Не сохранилось: Postgres недоступен", show_alert=True,
                )
            except Exception:
                pass

        def _day_blocked(day: _dt.date) -> list[int]:
            return blocked_slot_hours(
                SLOT_HOURS, list_time_off_on_date(master.name, day),
            )

        def _paint_sched_day(day: _dt.date, hours, blocked, *, saved: bool) -> None:
            kb_ = types.InlineKeyboardMarkup(row_width=3)
            row = []
            for h in SLOT_HOURS:
                row.append(types.InlineKeyboardButton(
                    schedule_hour_button_label(h, hours, blocked),
                    callback_data=f"gs:h:{day.isoformat()}:{h}",
                ))
            kb_.row(*row[:3])
            kb_.row(*row[3:])
            kb_.row(
                types.InlineKeyboardButton("Весь день", callback_data=f"gs:full:{day.isoformat()}"),
                types.InlineKeyboardButton("Выходной", callback_data=f"gs:off:{day.isoformat()}"),
            )
            kb_.add(types.InlineKeyboardButton(
                "◀️ К месяцу", callback_data=f"gs:m:{day.year:04d}-{day.month:02d}",
            ))
            extra = "" if saved else (
                "\n<i>Ещё не сохранено в боте — нажми слот, чтобы записать день.</i>"
            )
            try:
                bot.edit_message_text(
                    f"🗓 <b>{day.strftime('%d.%m.%Y')}</b> — {master.name}\n"
                    f"{schedule_day_hours_text(hours, blocked)}{extra}",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    reply_markup=kb_,
                    parse_mode="HTML",
                )
            except Exception:
                pass

        if kind == "m" and len(parts) >= 3:
            y, m = parts[2].split("-")
            bot.answer_callback_query(call.id)
            _show_sched_month(call.message.chat.id, master, int(y), int(m), call.message.message_id)
            return
        if kind == "fill" and len(parts) >= 3:
            y, m = parts[2].split("-")
            try:
                fill_weekdays(master.name, int(y), int(m), actor, allowed_hours=SLOT_HOURS,
                              full_weekdays=ctx.kb.settings.get("schedule_full_weekdays", (0, 1, 2, 3, 4)),
                              other_hours=ctx.kb.settings.get("schedule_other_hours", ()))
            except Exception as e:
                _gs_write_fail(e)
                return
            bot.answer_callback_query(call.id, "Шаблон недели применён")
            _show_sched_month(call.message.chat.id, master, int(y), int(m), call.message.message_id)
            return
        if kind == "copy" and len(parts) >= 3:
            y, m = int(parts[2].split("-")[0]), int(parts[2].split("-")[1])
            sy, sm = (y, m - 1) if m > 1 else (y - 1, 12)
            try:
                n = copy_month_schedule(master.name, sy, sm, y, m, actor)
            except Exception as e:
                _gs_write_fail(e)
                return
            bot.answer_callback_query(call.id, f"Скопировано, рабочих дней: {n}")
            _show_sched_month(call.message.chat.id, master, y, m, call.message.message_id)
            return
        if kind == "d" and len(parts) >= 3:
            day = _dt.date.fromisoformat(parts[2])
            try:
                hours, saved = _schedule_day_hours(master, day)
                blocked = _day_blocked(day)
            except Exception as e:
                _gs_write_fail(e)
                return
            bot.answer_callback_query(call.id)
            _paint_sched_day(day, hours, blocked, saved=saved)
            return
        if kind in ("h", "full", "off") and len(parts) >= 3:
            day = _dt.date.fromisoformat(parts[2])
            try:
                cur, saved = _schedule_day_hours(master, day)
                blocked = _day_blocked(day)
                blocked_tap = False
                if kind == "full":
                    cur = list(SLOT_HOURS)
                elif kind == "off":
                    cur = []
                else:
                    h = int(parts[3])
                    if h in blocked:
                        blocked_tap = True
                    else:
                        cur = list(cur)
                        if h in cur:
                            cur.remove(h)
                        else:
                            cur.append(h)
                if not blocked_tap:
                    set_hours_on_date(
                        master.name, day, cur, actor, allowed_hours=SLOT_HOURS,
                    )
                    hours = hours_on_date(master.name, day) or []
                    blocked = _day_blocked(day)
                    saved = True
                else:
                    hours = list(cur)
            except Exception as e:
                _gs_write_fail(e)
                return
            if blocked_tap:
                bot.answer_callback_query(call.id, BLOCKED_HOUR_HINT, show_alert=True)
            else:
                bot.answer_callback_query(call.id, "Сохранил")
            _paint_sched_day(day, hours, blocked, saved=saved)
            return
        bot.answer_callback_query(call.id)

    def _hours_for_day(master, day: _dt.date) -> list[int]:
        from services.slots import day_slot_hours
        kb = ctx.kb
        fixed = [int(h) for h in (kb.settings.get("fixed_slot_hours") or (10, 12, 14, 16, 18, 20))]
        return day_slot_hours(master, day, fixed_hours=fixed)

    def _schedule_day_hours(master, day: _dt.date) -> tuple[list[int], bool]:
        """Часы дня для сетки графика: (hours, saved_in_pg)."""
        from database.appointments import hours_on_date
        pg = hours_on_date(master.name, day)
        if pg is not None:
            return list(pg), True
        return _hours_for_day(master, day), False

    def cmd_free_slots(message: types.Message) -> None:
        """Свободные окна сегодня — тап закрывает слот (как в MastApp)."""
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        now = ctx.now_moscow()
        day = now.date()
        tz = now.tzinfo
        hours = _hours_for_day(master, day)
        day_start = _dt.datetime.combine(day, _dt.time(0, 0), tzinfo=tz)
        day_end = day_start + _dt.timedelta(days=1)
        busy = []
        try:
            from database.pg import pg_enabled
            from database.appointments import busy_intervals
            if pg_enabled():
                busy = busy_intervals(master.name, day_start, day_end)
            elif getattr(ctx, "get_busy_intervals", None) and master.calendar_id:
                svc = ctx.calendar_service()
                if svc:
                    busy = ctx.get_busy_intervals(
                        svc, master.calendar_id, day_start, day_end,
                        master_name=master.name,
                    )
        except Exception as e:
            log.warning("free_slots busy: %s", e)
        from services.calendar import slot_is_free
        markup = types.InlineKeyboardMarkup(row_width=3)
        free_btns = []
        for h in hours:
            slot = _dt.datetime.combine(day, _dt.time(h, 0), tzinfo=tz)
            if slot < now:
                continue
            end = slot + _dt.timedelta(hours=1)
            if busy and not slot_is_free(busy, slot, end):
                continue
            free_btns.append(
                types.InlineKeyboardButton(
                    f"{h:02d}:00",
                    callback_data=f"fs:c:{day.isoformat()}:{h}",
                )
            )
        if not free_btns:
            bot.send_message(
                message.chat.id,
                f"🟢 На {day.strftime('%d.%m')} свободных окон нет — всё занято или день закрыт.",
            )
            return
        for i in range(0, len(free_btns), 3):
            markup.row(*free_btns[i:i + 3])
        markup.add(types.InlineKeyboardButton("🚫 Закрыть весь день", callback_data="menu:off_today"))
        bot.send_message(
            message.chat.id,
            f"🟢 <b>Свободно {day.strftime('%d.%m')}</b>\nНажми час, чтобы закрыть окно.",
            reply_markup=markup,
            parse_mode="HTML",
        )

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("fs:c:"))
    def on_close_free_slot(call: types.CallbackQuery) -> None:
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Только для мастера")
            return
        try:
            _, _, day_s, hour_s = call.data.split(":")
            day = _dt.date.fromisoformat(day_s)
            hour = int(hour_s)
        except Exception:
            bot.answer_callback_query(call.id, "Некорректные данные")
            return
        try:
            from database.pg import pg_enabled
            from database.appointments import set_hours_on_date
            if not pg_enabled():
                bot.answer_callback_query(call.id, "Нужен Postgres (DATABASE_URL)", show_alert=True)
                return
            hours, _saved = _schedule_day_hours(master, day)
            new_hours = [h for h in hours if h != hour]
            set_hours_on_date(
                master.name, day, new_hours,
                actor=f"master:{call.from_user.id}",
            )
            bot.answer_callback_query(call.id, f"Закрыто {hour:02d}:00")
            try:
                bot.edit_message_text(
                    f"✅ Окно {day.strftime('%d.%m')} {hour:02d}:00 закрыто. Клиенты его не увидят.",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                )
            except Exception:
                pass
        except Exception as e:
            log.error("close free slot: %s", e)
            bot.answer_callback_query(call.id, "Не удалось закрыть", show_alert=True)

    @bot.message_handler(commands=["off_today", "не_работаю"])
    def cmd_off_today(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        try:
            from database.pg import pg_enabled
            from database.appointments import set_hours_on_date
            if not pg_enabled():
                bot.send_message(
                    message.chat.id,
                    "Чтобы закрыть день в боте без Google, нужен DATABASE_URL (Postgres).",
                )
                return
            today = ctx.now_moscow().date()
            set_hours_on_date(
                master.name, today, [],
                actor=f"master:{message.chat.id}",
            )
            bot.send_message(
                message.chat.id,
                f"✅ {today.isoformat()}: вы не работаете. Клиенты не запишутся на этот день.",
            )
        except Exception as e:
            log.error("off_today: %s", e)
            bot.send_message(message.chat.id, f"Не удалось закрыть день: {e}")

    @bot.message_handler(commands=["week_stats", "статистика"])
    def cmd_week_stats(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        try:
            from database.pg import pg_enabled
            from database.appointments import week_stats
            if not pg_enabled():
                bot.send_message(message.chat.id, "Статистика недели — после включения Postgres.")
                return
            now = ctx.now_moscow()
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + _dt.timedelta(days=7)
            c = week_stats(master.name, start, end)
            bot.send_message(
                message.chat.id,
                (
                    f"📊 <b>Неделя — {master.name}</b>\n"
                    f"Записи: {c.get('confirmed', 0)}\n"
                    f"Пришли: {c.get('completed', 0)}\n"
                    f"Отмены: {c.get('cancelled', 0)}\n"
                    f"Неявки: {c.get('no_show', 0)}"
                ),
                parse_mode="HTML",
            )
        except Exception as e:
            log.error("week_stats: %s", e)
            bot.send_message(message.chat.id, f"Не удалось посчитать: {e}")

    def _live_slot_hours() -> tuple[int, ...]:
        return tuple(int(h) for h in (kb.settings.get("fixed_slot_hours") or (10, 12, 14, 16, 18, 20)))

    def _cleanup_client_after_master_cancel(row: dict, reason: str = "master_cancel") -> None:
        """Убрать запись из Redis/SQLite клиента после cancel_appointment."""
        from handlers.booking_cleanup import cleanup_cancelled_booking
        cleanup_cancelled_booking(
            state_store=state_store,
            scheduler=scheduler,
            db=db,
            client_id=row.get("client_tg_id"),
            row=row,
            booking_id=row.get("id"),
            reason=reason,
            referral_bonus_note=kb.referral.get("referrer_bonus_master_note", ""),
        )

    def _master_reschedule_state(uid: int) -> dict:
        return ctx.get_state(uid) if hasattr(ctx, "get_state") else (state_store.get(uid) or {})

    def _save_master_state(uid: int, state: dict) -> None:
        if hasattr(ctx, "save_state"):
            ctx.save_state(uid, state)
        else:
            state_store.set(uid, state)

    def _start_master_reschedule(call: types.CallbackQuery, master, aid: str) -> None:
        from database.appointments import get_appointment_dict
        row = get_appointment_dict(aid)
        if not row or (row.get("master") and row.get("master") != master.name):
            bot.answer_callback_query(call.id, "Запись не найдена", show_alert=True)
            return
        if (row.get("status") or "") != "confirmed":
            bot.answer_callback_query(call.id, "Перенести можно только confirmed", show_alert=True)
            return
        if master_reschedule_client_tg(row) <= 0:
            bot.answer_callback_query(
                call.id, "Нет Telegram id клиента — перенос с карточки недоступен",
                show_alert=True,
            )
            return
        uid = call.from_user.id
        st = _master_reschedule_state(uid)
        st["master_reschedule_id"] = str(row["id"])
        st.pop("master_reschedule_date", None)
        _save_master_state(uid, st)
        kb_ = types.InlineKeyboardMarkup(row_width=4)
        now = ctx.now_moscow().date()
        max_days = int(kb.settings.get("date_picker_max_days") or 14)
        buttons = []
        for i in range(max_days):
            d = now + _dt.timedelta(days=i)
            hours = _hours_for_day(master, d)
            if not hours:
                continue
            buttons.append(types.InlineKeyboardButton(
                d.strftime("%d.%m"), callback_data=f"mr:d:{d.isoformat()}",
            ))
        if not buttons:
            bot.answer_callback_query(call.id, "Нет открытых дней в графике", show_alert=True)
            return
        for i in range(0, len(buttons), 4):
            kb_.row(*buttons[i:i + 4])
        kb_.add(types.InlineKeyboardButton("◀️ Отмена", callback_data="mr:x"))
        bot.answer_callback_query(call.id, "Выберите новый день")
        when = format_appt_when_moscow(row)
        try:
            bot.send_message(
                call.message.chat.id,
                f"🔄 Перенос: {row.get('client_name') or 'клиент'} · {when}\n"
                f"Старое время держим, пока не возьмём новое.",
                reply_markup=kb_,
            )
        except Exception as e:
            log.warning("master reschedule start: %s", e)

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("mr:"))
    def on_master_reschedule_pick(call: types.CallbackQuery) -> None:
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Только для мастера")
            return
        uid = call.from_user.id
        st = _master_reschedule_state(uid)
        data = call.data or ""
        if data == "mr:x":
            st.pop("master_reschedule_id", None)
            st.pop("master_reschedule_date", None)
            _save_master_state(uid, st)
            bot.answer_callback_query(call.id, "Перенос отменён")
            try:
                bot.edit_message_reply_markup(
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                pass
            return
        aid = st.get("master_reschedule_id")
        if not aid:
            bot.answer_callback_query(call.id, "Сессия переноса истекла", show_alert=True)
            return
        from database.appointments import SlotConflict, busy_intervals, get_appointment_dict
        from database.booking_service import kick_outbox, reschedule
        row = get_appointment_dict(str(aid))
        if not row or (row.get("status") or "") != "confirmed":
            bot.answer_callback_query(call.id, "Запись уже не активна", show_alert=True)
            return
        if data.startswith("mr:d:"):
            day_s = data.split(":", 2)[2]
            try:
                day = _dt.date.fromisoformat(day_s)
            except ValueError:
                bot.answer_callback_query(call.id, "Некорректная дата")
                return
            st["master_reschedule_date"] = day_s
            _save_master_state(uid, st)
            now = ctx.now_moscow()
            tz = now.tzinfo
            day_start = _dt.datetime.combine(day, _dt.time(0, 0), tzinfo=tz)
            day_end = day_start + _dt.timedelta(days=1)
            hours = _hours_for_day(master, day)
            busy = busy_intervals(
                master.name, day_start, day_end, exclude_ids=[str(aid)],
            )
            from services.calendar import slot_is_free
            duration_min = int(row.get("duration_min") or 60)
            kb_ = types.InlineKeyboardMarkup(row_width=3)
            free_btns = []
            for h in hours:
                slot = _dt.datetime.combine(day, _dt.time(h, 0), tzinfo=tz)
                if slot < now:
                    continue
                end = slot + _dt.timedelta(minutes=duration_min)
                if busy and not slot_is_free(busy, slot, end):
                    continue
                free_btns.append(types.InlineKeyboardButton(
                    f"{h:02d}:00", callback_data=f"mr:t:{day.isoformat()}:{h}",
                ))
            if not free_btns:
                bot.answer_callback_query(call.id, "На этот день свободных окон нет")
                return
            for i in range(0, len(free_btns), 3):
                kb_.row(*free_btns[i:i + 3])
            kb_.add(types.InlineKeyboardButton("◀️ К датам", callback_data=f"pa:r:{aid}"))
            bot.answer_callback_query(call.id)
            try:
                bot.edit_message_text(
                    f"🔄 {day.strftime('%d.%m')} — выберите час",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    reply_markup=kb_,
                )
            except Exception:
                bot.send_message(call.message.chat.id, "Выберите час", reply_markup=kb_)
            return
        if data.startswith("mr:t:"):
            cb_day, hour = parse_master_reschedule_time(data)
            if hour is None:
                bot.answer_callback_query(call.id, "Некорректный час")
                return
            day_s = cb_day or st.get("master_reschedule_date")
            if not day_s:
                bot.answer_callback_query(call.id, "Сначала выберите день", show_alert=True)
                return
            day = _dt.date.fromisoformat(day_s)
            now = ctx.now_moscow()
            start = _dt.datetime.combine(day, _dt.time(hour, 0), tzinfo=now.tzinfo)
            duration_min = int(row.get("duration_min") or 60)
            end = start + _dt.timedelta(minutes=duration_min)
            client_tg = master_reschedule_client_tg(row)
            if client_tg <= 0:
                bot.answer_callback_query(
                    call.id, "Нет Telegram id клиента — перенос с карточки недоступен",
                    show_alert=True,
                )
                return
            try:
                new, _created = reschedule(
                    old_id=str(aid),
                    master_name=master.name,
                    start_at=start,
                    end_at=end,
                    client_tg_id=client_tg,
                    client_name=row.get("client_name") or "",
                    client_phone=row.get("client_phone") or row.get("phone"),
                    service_titles=list(row.get("services") or []),
                    duration_min=duration_min,
                    actor=f"master:{uid}",
                )
            except SlotConflict:
                bot.answer_callback_query(call.id, "Это время только что заняли", show_alert=True)
                return
            except Exception as e:
                log.warning("master reschedule: %s", e)
                bot.answer_callback_query(call.id, "Не удалось перенести", show_alert=True)
                return
            try:
                from handlers.booking_cleanup import sync_client_state_after_reschedule
                from database.appointments import appointment_to_dict
                sync_client_state_after_reschedule(
                    state_store=state_store,
                    scheduler=scheduler,
                    db=db,
                    client_id=client_tg,
                    old_row=row,
                    new_row=appointment_to_dict(new, master.name),
                )
            except Exception as e:
                log.warning("master reschedule client state: %s", e)
            st.pop("master_reschedule_id", None)
            st.pop("master_reschedule_date", None)
            _save_master_state(uid, st)
            kick_outbox(bot=bot, limit=10)
            when = start.strftime("%d.%m %H:%M")
            bot.answer_callback_query(call.id, f"Перенесено на {when}")
            try:
                bot.edit_message_text(
                    f"✅ Перенесено на {when}",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                )
            except Exception:
                pass
            if client_tg > 0:
                try:
                    bot.send_message(
                        client_tg,
                        f"🔄 Мастер перенёс вашу запись на {when}.",
                    )
                except Exception as e:
                    log.warning("master reschedule notify client: %s", e)
            return
        bot.answer_callback_query(call.id, "Некорректные данные")

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("pa:"))
    def on_pg_appointment_action(call: types.CallbackQuery) -> None:
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Только для мастера")
            return
        parts = (call.data or "").split(":", 2)
        if len(parts) != 3:
            bot.answer_callback_query(call.id, "Некорректные данные")
            return
        action, aid = parts[1], parts[2]
        if action == "r":
            _start_master_reschedule(call, master, aid)
            return
        status_map = {"c": "cancelled", "n": "no_show", "d": "completed"}
        new_status = status_map.get(action)
        if not new_status:
            bot.answer_callback_query(call.id, "Неизвестное действие")
            return
        try:
            from database.appointments import get_appointment_dict
            from database.booking_service import cancel as pg_cancel, kick_outbox, mark_status, write_calendar_directly
            if new_status == "cancelled":
                row = pg_cancel(
                    aid, actor=f"master:{call.from_user.id}", reason="master_cancel",
                )
                if not row:
                    bot.answer_callback_query(call.id, "Запись не найдена", show_alert=True)
                    return
                _cleanup_client_after_master_cancel(row, reason="master_cancel")
                kick_outbox(bot=bot, limit=8)
                event_id = row.get("google_event_id") or row.get("calendar_event_id")
                if event_id and write_calendar_directly():
                    try:
                        from services.calendar import delete_event, get_service
                        svc = get_service()
                        cal = master.calendar_id
                        if svc and cal:
                            delete_event(svc, cal, event_id)
                    except Exception as e:
                        log.warning("master cancel calendar: %s", e)
                status_label = row.get("status") or "cancelled"
                client_tg = row.get("client_tg_id")
            else:
                appt = mark_status(aid, new_status, actor=f"master:{call.from_user.id}")
                status_label = appt.status
                client_tg = appt.client_tg_id
                row = get_appointment_dict(aid) or {}
            bot.answer_callback_query(call.id, f"Статус: {status_label}")
            try:
                bot.edit_message_reply_markup(
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                pass
            if new_status == "cancelled" and client_tg:
                try:
                    when = format_appt_when_moscow(row, fallback="")
                    bot.send_message(
                        client_tg,
                        "Мастер отменил вашу запись"
                        + (f" ({when})" if when else "")
                        + ". Выберите другое время через «Записаться».",
                    )
                except Exception:
                    pass
        except Exception as e:
            log.warning("pa action: %s", e)
            bot.answer_callback_query(call.id, "Нельзя так сменить статус", show_alert=True)

    def _is_master_or_admin(chat_id: int) -> bool:
        """True если chat_id — зарегистрированный мастер или админ."""
        return bool(ctx.master_by_telegram_id(chat_id)) or (chat_id in ctx.config.admin_ids)

    def _salon_range(chat_id: int, start, end, header: str) -> None:
        bot.send_message(chat_id, header, parse_mode="HTML")
        any_sent = False
        for master in ctx.kb.masters.values():
            _master_range(master, start, end, f"👤 <b>{master.name}</b>", chat_id)
            any_sent = True
        if not any_sent:
            bot.send_message(chat_id, "Мастера не настроены в knowledge.md.")

    @bot.message_handler(commands=["salon_today", "салон_сегодня"])
    def cmd_salon_today(message: types.Message) -> None:
        """Расписание всего салона на сегодня — доступно обоим мастерам и админу."""
        if not _is_master_or_admin(message.chat.id):
            return
        now = ctx.now_moscow()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + _dt.timedelta(days=1)
        weekday_names = ["Понедельник","Вторник","Среда","Четверг","Пятница","Суббота","Воскресенье"]
        header = f"🏢 <b>Салон сегодня — {weekday_names[now.weekday()]}, {now.strftime('%d.%m.%Y')}</b>"
        _salon_range(message.chat.id, start, end, header)

    @bot.message_handler(commands=["salon_week", "салон_неделя"])
    def cmd_salon_week(message: types.Message) -> None:
        """Расписание всего салона на 7 дней — доступно обоим мастерам и админу."""
        if not _is_master_or_admin(message.chat.id):
            return
        now = ctx.now_moscow()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + _dt.timedelta(days=7)
        header = (
            f"🏢 <b>Салон — ближайшие 7 дней</b> "
            f"(с {start.strftime('%d.%m')} по {(end - _dt.timedelta(days=1)).strftime('%d.%m')})"
        )
        _salon_range(message.chat.id, start, end, header)

    @bot.message_handler(commands=["income", "доход"])
    def cmd_income(message: types.Message) -> None:
        """Финансовый отчёт мастеру (только свой). Считается из Postgres, иначе Google."""
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return

        now = ctx.now_moscow()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + _dt.timedelta(days=1)
        # Понедельник этой недели
        week_start = today_start - _dt.timedelta(days=now.weekday())
        week_end = week_start + _dt.timedelta(days=7)
        # Первое число текущего месяца
        month_start = today_start.replace(day=1)
        if month_start.month == 12:
            next_month = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month = month_start.replace(month=month_start.month + 1)
        # Прошлый месяц для сравнения
        if month_start.month == 1:
            prev_month_start = month_start.replace(year=month_start.year - 1, month=12)
        else:
            prev_month_start = month_start.replace(month=month_start.month - 1)

        price_re = re.compile(r"•\s*([^—\n]+?)\s+—\s+(?:от\s+)?([\d\s]+?)\s*₽", re.MULTILINE)
        source_note = "Считается из записей бота. Наличные мимо бота не учтены."

        def _price_rub(titles: list[str]) -> int:
            from services.catalog import price_minor_total
            return int(price_minor_total(titles, master.name, kb.services) or 0) // 100

        def collect(start: _dt.datetime, end: _dt.datetime) -> dict:
            try:
                from database.pg import pg_enabled
                from database.appointments import list_for_master
                if pg_enabled():
                    rows = list_for_master(master.name, start, end)
                    return income_from_appointment_rows(rows, _price_rub)
            except Exception as e:
                log.warning("income pg: %s", e)
            events = ctx.fetch_events_for_range(master, start, end)
            total = 0
            visits = 0
            services_count: dict[str, int] = {}
            for e in events:
                summary = e.get("summary", "") or ""
                if summary.startswith("🚫"):
                    continue
                desc = e.get("description", "") or ""
                if "Telegram ID" not in desc:
                    continue
                visits += 1
                for m in price_re.finditer(desc):
                    name = m.group(1).strip()
                    try:
                        price = int(m.group(2).replace(" ", ""))
                        total += price
                        services_count[name] = services_count.get(name, 0) + 1
                    except ValueError:
                        pass
            return {"total": total, "visits": visits, "services": services_count}

        today = collect(today_start, today_end)
        week = collect(week_start, week_end)
        month = collect(month_start, next_month)
        prev_month = collect(prev_month_start, month_start)

        top_services = sorted(month["services"].items(), key=lambda x: -x[1])[:5]
        top_str = "\n".join(f"   • {n}: {c}×" for n, c in top_services) or "   —"

        avg = (month["total"] / month["visits"]) if month["visits"] else 0
        if prev_month["total"] > 0:
            days_in_current = max((now - month_start).days, 1)
            days_in_prev = max((month_start - prev_month_start).days, 1)
            projected_month = month["total"] * (days_in_prev / days_in_current)
            delta = (projected_month - prev_month["total"]) / prev_month["total"] * 100
            delta_str = (f"   ~{'+' if delta >= 0 else ''}{delta:.0f}% к прошлому месяцу "
                         f"(прогноз по темпу за {days_in_current} дн.)")
        else:
            delta_str = ""

        text = (
            f"💰 <b>Заработок — {master.name}</b>\n\n"
            f"<b>Сегодня:</b> {today['total']:,} ₽ ({today['visits']} визитов)\n".replace(",", " ") +
            f"<b>На этой неделе:</b> {week['total']:,} ₽ ({week['visits']} визитов)\n".replace(",", " ") +
            f"<b>В этом месяце:</b> {month['total']:,} ₽ ({month['visits']} визитов)\n".replace(",", " ") +
            (f"{delta_str}\n" if delta_str else "") +
            f"<b>Средний чек:</b> {avg:,.0f} ₽\n\n".replace(",", " ") +
            f"<b>Топ услуг в этом месяце:</b>\n{top_str}\n\n"
            f"<i>{source_note}</i>"
        )
        bot.send_message(message.chat.id, text, parse_mode="HTML")

    @bot.message_handler(commands=["block", "заблокировать"])
    def cmd_block(message: types.Message) -> None:
        """Мастер блокирует слот: /block 14:00 завтра обед"""
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        text = (message.text or "").split(maxsplit=1)
        args = text[1].strip() if len(text) > 1 else ""
        if not args:
            bot.send_message(
                message.chat.id,
                "Используйте: <code>/block &lt;дата и время&gt; [причина]</code>\n\n"
                "Примеры:\n"
                "• <code>/block завтра 14:00 обед</code>\n"
                "• <code>/block 5 июня 10:00 личное</code>\n"
                "• <code>/block сегодня 18:00</code>\n\n"
                "Длительность по умолчанию — 1 час. Клиенты не смогут записаться на это время.",
                parse_mode="HTML",
            )
            return

        try:
            import dateparser  # type: ignore
            parsed_dt = dateparser.parse(
                args, languages=["ru"],
                settings={"PREFER_DATES_FROM": "future", "TIMEZONE": "Europe/Moscow",
                           "RETURN_AS_TIMEZONE_AWARE": True, "RELATIVE_BASE": ctx.now_moscow()},
            )
        except Exception as e:
            log.warning("/block: dateparser упал: %s", e)
            parsed_dt = None

        if not parsed_dt:
            bot.send_message(message.chat.id, "Не понял дату. Пример: /block завтра 14:00 обед")
            return

        reason = "Заблокировано"
        m_after_time = re.search(r"\d{1,2}[:.]\d{2}\s*(.+)$", args)
        if m_after_time and m_after_time.group(1).strip():
            reason = m_after_time.group(1).strip()

        end_dt = parsed_dt + _dt.timedelta(hours=1)
        blocked_in_bot = False
        cal_enqueued = False
        try:
            from database.pg import pg_enabled
            from database.appointments import close_window, enqueue_standalone, set_hours_on_date
            from database.booking_service import kick_outbox
            if pg_enabled():
                live_hours = _live_slot_hours()
                hours, saved = _schedule_day_hours(master, parsed_dt.date())
                if not saved and hours:
                    set_hours_on_date(
                        master.name, parsed_dt.date(), hours,
                        actor=f"master:{message.chat.id}",
                        allowed_hours=live_hours,
                    )
                iv = close_window(
                    master_name=master.name,
                    on_date=parsed_dt.date(),
                    start_local=parsed_dt.time().replace(tzinfo=None),
                    end_local=end_dt.time().replace(tzinfo=None),
                    actor=f"master:{message.chat.id}",
                    reason=reason,
                )
                blocked_in_bot = True
                cal_id = _block_calendar_id(master)
                if cal_id:
                    enqueue_standalone("calendar_upsert", {
                        "work_interval_id": str(iv.id),
                        "master_name": master.name,
                        "calendar_id": cal_id,
                        "summary": f"[{master.name}] 🚫 {reason}",
                        "description": "Слот заблокирован мастером через бота.",
                        "start": parsed_dt.isoformat(),
                        "end": end_dt.isoformat(),
                        "time_zone": "Europe/Moscow",
                    })
                    kick_outbox(bot=bot, limit=4)
                    cal_enqueued = True
        except Exception as e:
            log.error("/block: Postgres time_off failed: %s", e)
            bot.send_message(message.chat.id, f"Не удалось закрыть окно в боте: {e}")
            return

        cal_ok = False
        try:
            from database.booking_service import write_calendar_directly
            write_cal = write_calendar_directly()
        except Exception:
            write_cal = not blocked_in_bot
        if write_cal:
            svc = ctx.calendar_service()
            cal_id = _block_calendar_id(master)
            if svc and cal_id:
                event = {
                    "summary": f"[{master.name}] 🚫 {reason}",
                    "description": "Слот заблокирован мастером через бота.",
                    "start": {"dateTime": parsed_dt.isoformat(), "timeZone": "Europe/Moscow"},
                    "end": {"dateTime": end_dt.isoformat(), "timeZone": "Europe/Moscow"},
                }
                try:
                    svc.events().insert(calendarId=cal_id, body=event).execute()
                    cal_ok = True
                except Exception as e:
                    log.error("/block: calendar insert: %s", e)

        if blocked_in_bot:
            extra = " Календарь тоже обновлён." if (cal_ok or cal_enqueued) else ""
            bot.send_message(
                message.chat.id,
                f"✅ Слот закрыт в боте: {parsed_dt.strftime('%d.%m %H:%M')} ({reason})."
                f"{extra}\nКлиенты не смогут записаться в это время.",
            )
            return
        if cal_ok:
            bot.send_message(
                message.chat.id,
                f"✅ Слот заблокирован: {parsed_dt.strftime('%d.%m %H:%M')} ({reason}).\n"
                "Клиенты не смогут записаться в это время.",
            )
            return
        bot.send_message(
            message.chat.id,
            "Не могу закрыть слот: нет Postgres и календарь не настроен. "
            "Задайте DATABASE_URL или calendar_id.",
        )

    @bot.message_handler(commands=["add_booking", "записать"])
    def cmd_add_booking(message: types.Message) -> None:
        """
        Записать клиента «по телефону» (walk-in), без Telegram-бота.

        Формат:
            /add_booking <телефон> | <имя> | <когда> | <услуги>

        Пример:
            /add_booking +79991234567 | Анна | завтра 14:00 | маникюр

        Логика:
          - Только мастер пишет в свой слот.
          - Postgres: hold/confirm с client_tg_id=0 (слот занят, напоминаний нет).
          - Google — проекция через outbox (или прямой insert, если PG выключен).
          - Запись видна в /today, /week, /salon_*.
        """
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return

        usage_hint = (
            "📞 <b>Записать клиента вручную</b>\n\n"
            "Формат:\n"
            "<code>/add_booking телефон | имя | когда | услуги</code>\n\n"
            "Примеры:\n"
            "• <code>/add_booking +79991234567 | Анна | завтра 14:00 | маникюр</code>\n"
            "• <code>/add_booking 89991234567 | Ольга К | 5 июня 11:00 | педикюр</code>\n"
            "• <code>/add_booking +79991234567 | Маша | 27.05 16:30 | маникюр, дизайн</code>\n\n"
            "Бот создаст событие в твоём календаре. Клиенту напоминания "
            "не шлются (нет Telegram), но запись будет видна в /today и /week."
        )

        text = (message.text or "").split(maxsplit=1)
        args_raw = text[1].strip() if len(text) > 1 else ""
        if not args_raw:
            bot.send_message(message.chat.id, usage_hint, parse_mode="HTML")
            return

        parts = [p.strip() for p in args_raw.split("|")]
        if len(parts) < 4:
            bot.send_message(
                message.chat.id,
                "❌ Нужно 4 части через <code>|</code> — телефон, имя, когда, услуги.\n\n"
                + usage_hint,
                parse_mode="HTML",
            )
            return
        phone_raw, name, when_raw, services_raw = parts[0], parts[1], parts[2], "|".join(parts[3:])

        # Нормализуем телефон — оставляем цифры и ведущий +
        phone_digits = re.sub(r"[^\d+]", "", phone_raw)
        if not re.match(r"^\+?\d{10,15}$", phone_digits):
            bot.send_message(message.chat.id,
                "❌ Не распознал телефон. Пример: +79991234567 или 89991234567.")
            return
        if not name:
            bot.send_message(message.chat.id, "❌ Не указано имя клиента.")
            return

        # Парсим datetime через dateparser (как в /block)
        try:
            import dateparser  # type: ignore
            parsed_dt = dateparser.parse(
                when_raw, languages=["ru"],
                settings={"PREFER_DATES_FROM": "future", "TIMEZONE": "Europe/Moscow",
                           "RETURN_AS_TIMEZONE_AWARE": True, "RELATIVE_BASE": ctx.now_moscow()},
            )
        except Exception as e:
            log.warning("/add_booking: dateparser упал: %s", e)
            parsed_dt = None
        if not parsed_dt:
            bot.send_message(message.chat.id,
                f"❌ Не понял время «{when_raw}». Примеры: «завтра 14:00», «5 июня 11:00», «27.05 16:30».")
            return
        if parsed_dt < ctx.now_moscow():
            bot.send_message(message.chat.id, "❌ Это время уже в прошлом.")
            return

        # Тот же фильтр часов, что пикер: закрытый день / час вне графика — без INSERT.
        try:
            from services.slots import day_slot_hours
            fixed = list(kb.settings.get("fixed_slot_hours") or (10, 12, 14, 16, 18, 20))
            allowed = day_slot_hours(master, parsed_dt.date(), fixed_hours=fixed)
        except Exception as e:
            log.warning("/add_booking: day_slot_hours: %s", e)
            allowed = None
        if allowed is not None:
            if not allowed:
                bot.send_message(
                    message.chat.id,
                    f"❌ В этот день мастер {master.name} не работает. "
                    "Выбери другую дату.",
                )
                return
            if parsed_dt.hour not in allowed or parsed_dt.minute != 0:
                hours_txt = ", ".join(f"{h:02d}:00" for h in allowed)
                bot.send_message(
                    message.chat.id,
                    f"❌ Час {parsed_dt.strftime('%H:%M')} не в графике. "
                    f"Доступно: {hours_txt}.",
                )
                return

        # Услуги: живой каталог Postgres, иначе knowledge.md
        kb = ctx.kb
        try:
            from services.catalog import overlay_services
            catalog = overlay_services(kb.services, master.name, kb=kb) or list(kb.services)
        except Exception:
            catalog = list(kb.services)
        known: list[str] = []
        services_tokens = [s.strip() for s in re.split(r"[,;/+]", services_raw) if s.strip()]
        for token in services_tokens:
            tl = token.lower()
            match = next((s for s in catalog if s.name.lower() == tl), None)
            if not match:
                match = next((s for s in catalog if tl in s.name.lower() or s.name.lower() in tl), None)
            if match:
                known.append(match.name)
        if not known:
            known = [services_raw.strip()]
            log.info("/add_booking: услуги «%s» не нашлись в каталоге — пишем raw",
                     services_raw)

        # Длительность
        try:
            duration_min = ctx.total_duration_minutes(known, master.name)
        except Exception:
            duration_min = kb.settings.get("default_service_duration_min", 60)
        if not duration_min:
            duration_min = 60
        end_dt = parsed_dt + _dt.timedelta(minutes=int(duration_min))

        # Проверка свободного слота: Postgres, иначе Google.
        svc = ctx.calendar_service()
        cal_id = (master.calendar_id or "").strip()
        try:
            from database.pg import pg_enabled
            from database.appointments import busy_intervals
            day_start = parsed_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            day_end = day_start + _dt.timedelta(days=1)
            if pg_enabled():
                busy = busy_intervals(master.name, day_start, day_end)
            elif svc and cal_id and "заполнить" not in cal_id.lower():
                busy = ctx.get_busy_intervals(
                    svc, cal_id, day_start, day_end, master_name=master.name,
                )
            else:
                busy = []
            if not ctx.slot_is_free(busy, parsed_dt, end_dt):
                bot.send_message(message.chat.id,
                    f"⚠️ Слот {parsed_dt.strftime('%d.%m %H:%M')} занят. "
                    "Открой /today чтобы посмотреть расписание.")
                return
        except Exception as e:
            log.warning("/add_booking: slot check failed: %s — продолжаю без проверки", e)

        # Формируем событие. Описание — БЕЗ «Telegram ID клиента:»: sync_calendar
        # его специально не подцепит, дубля в DB не будет.
        # [Мастер] в summary — shared-календарь: /today и busy-check фильтруют по тегу.
        services_str = ", ".join(known)
        description = (
            f"Запись по телефону через мастера ({master.name}).\n"
            f"Мастер: {master.name}\n"
            f"Имя клиента: {name}\n"
            f"Телефон клиента: {phone_digits}\n"
            f"Услуги: {services_str}\n"
            f"Длительность: {duration_min} мин"
        )
        emoji = kb.brand.get("emoji", "✨") if hasattr(kb, "brand") else "✨"
        event = {
            "summary": f"[{master.name}] {emoji} {services_str} — {name}",
            "description": description,
            "start": {"dateTime": parsed_dt.isoformat(), "timeZone": "Europe/Moscow"},
            "end":   {"dateTime": end_dt.isoformat(),   "timeZone": "Europe/Moscow"},
        }
        event_id = ""
        try:
            from database.booking_service import (
                calendar_via_outbox, hold_or_confirm, kick_outbox, write_calendar_directly,
            )
            from database.appointments import SlotConflict
            if calendar_via_outbox():
                try:
                    _appt, created = hold_or_confirm(
                        master_name=master.name,
                        start_at=parsed_dt,
                        end_at=end_dt,
                        client_tg_id=0,
                        client_name=name,
                        client_phone=phone_digits,
                        service_titles=known,
                        source="admin",
                        actor=f"admin:{message.chat.id}",
                        duration_min=int(duration_min),
                    )
                except SlotConflict:
                    bot.send_message(
                        message.chat.id,
                        f"⚠️ Слот {parsed_dt.strftime('%d.%m %H:%M')} только что заняли.",
                    )
                    return
                except KeyError as e:
                    bot.send_message(message.chat.id, f"❌ Мастер не в Postgres: {e}")
                    return
                if not created:
                    bot.send_message(
                        message.chat.id,
                        f"⚠️ Слот {parsed_dt.strftime('%d.%m %H:%M')} уже занят — "
                        "вторая запись не создана.",
                    )
                    return
                kick_outbox(bot=bot, limit=8)
            if write_calendar_directly():
                if not svc or not cal_id or "заполнить" in cal_id.lower():
                    bot.send_message(message.chat.id, "❌ Календарь не настроен — записать не могу.")
                    return
                result = svc.events().insert(calendarId=cal_id, body=event).execute()
                event_id = result.get("id", "")
            log.info("/add_booking: pg/calendar master=%s phone=%s when=%s event=%s",
                     master.name, phone_digits, parsed_dt.strftime("%d.%m %H:%M"), event_id)
        except Exception as e:
            log.exception("/add_booking: insert failed: %s", e)
            bot.send_message(message.chat.id, f"❌ Не удалось создать событие: {e}")
            return

        bot.send_message(
            message.chat.id,
            f"✅ <b>Записал</b>\n\n"
            f"👤 {name}\n"
            f"📞 {phone_digits}\n"
            f"📅 {parsed_dt.strftime('%d.%m.%Y %H:%M')} ({duration_min} мин)\n"
            f"💅 {services_str}\n\n"
            f"<i>Событие в твоём календаре. Напоминания клиенту не отправляем — "
            f"нет Telegram. Если клиент позже зайдёт в бота, его новые записи "
            f"подцепятся отдельно.</i>",
            parse_mode="HTML",
        )

    @bot.callback_query_handler(func=lambda c: c.data.startswith("mc:"))
    def on_master_cancel(call: types.CallbackQuery) -> None:
        """Мастер отменяет запись клиента из /today /tomorrow /week."""
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Команда только для мастеров")
            return
        event_id = call.data.split(":", 1)[1]

        from database.booking_service import cancel as pg_cancel, kick_outbox, write_calendar_directly
        pg_row = None
        try:
            pg_row = pg_cancel(
                event_id, actor=f"master:{call.from_user.id}", reason="master_cancel",
            )
        except Exception as e:
            log.warning("master cancel pg: %s", e)

        if pg_row:
            _cleanup_client_after_master_cancel(pg_row, reason="master_cancel")
            kick_outbox(bot=bot, limit=8)

        svc = ctx.calendar_service()
        client_user_id: int | None = pg_row.get("client_tg_id") if pg_row else None
        if not client_user_id and svc and master.calendar_id:
            try:
                event = svc.events().get(calendarId=master.calendar_id, eventId=event_id).execute()
                desc = event.get("description", "") or ""
                m = re.search(r"Telegram ID клиента:\s*(\d+)", desc)
                client_user_id = int(m.group(1)) if m else None
            except Exception as e:
                log.warning("master cancel: get event failed: %s", e)
                if not pg_row:
                    bot.answer_callback_query(call.id, "Событие не найдено")
                    return

        if write_calendar_directly():
            if not svc or not master.calendar_id:
                if not pg_row:
                    bot.answer_callback_query(call.id, "Календарь не настроен")
                    return
            else:
                try:
                    svc.events().delete(calendarId=master.calendar_id, eventId=event_id).execute()
                except Exception as e:
                    log.error("master cancel: delete failed: %s", e)
                    if not pg_row:
                        bot.answer_callback_query(call.id, "Не удалось удалить событие")
                        return
        elif not pg_row:
            bot.answer_callback_query(call.id, "Запись не найдена")
            return

        notified = False
        if client_user_id:
            try:
                cancelled = None
                if not pg_row:
                    from handlers.booking import drop_booking_from_list
                    client_state = state_store.get(client_user_id) or {}
                    bookings = client_state.get("bookings", [])
                    target = {"calendar_event_id": event_id, "google_event_id": event_id}
                    cancelled = next(
                        (b for b in bookings if b.get("calendar_event_id") == event_id
                         or b.get("google_event_id") == event_id),
                        None,
                    )
                    client_state["bookings"] = drop_booking_from_list(bookings, target, event_id)
                    state_store.set(client_user_id, client_state)
                    if db is not None and cancelled and cancelled.get("id"):
                        try:
                            db.clients.decrement_visits(client_user_id, reason="master_cancel")
                            db.bookings.mark_booking_status(cancelled["id"], "cancelled")
                            notes_str = " ".join(cancelled.get("notes") or [])
                            if kb.referral.get("referrer_bonus_master_note", "") in notes_str or "дизайн-бонус" in notes_str.lower():
                                db.clients.update_referral_info(client_user_id, increment_design_bonuses=1)
                                log.info("master_cancel: restored design bonus for user=%s", client_user_id)
                        except Exception as e:
                            log.error("Failed to mark booking cancelled in long-term DB (master cancel): %s", e)
                    if cancelled:
                        for job_id in cancelled.get("reminder_job_ids") or []:
                            try:
                                if scheduler:
                                    scheduler.remove_job(job_id)
                            except Exception:
                                pass
                        if cancelled.get("review_job_id"):
                            try:
                                if scheduler:
                                    scheduler.remove_job(cancelled["review_job_id"])
                            except Exception:
                                pass

                when_str = format_appt_when_moscow(
                    cancelled or pg_row or {},
                    fallback="запланированное время",
                )
                try:
                    bot.send_message(
                        client_user_id,
                        f"❌ Ваша запись ({when_str} — мастер {master.name}) "
                        "была отменена мастером.\n"
                        "Свяжитесь с нами для уточнения причин или новой записи.",
                    )
                    notified = True
                except Exception as e:
                    log.warning("master cancel: notify client %s failed: %s",
                                client_user_id, e)
            except Exception as e:
                log.warning("master cancel: client cleanup failed: %s", e)

        if notified:
            bot.answer_callback_query(call.id, "Запись отменена, клиент уведомлён")
        elif client_user_id:
            bot.answer_callback_query(call.id, "Запись отменена, но уведомить клиента не удалось")
        else:
            bot.answer_callback_query(call.id, "Запись отменена (ID клиента не найден)")
        try:
            bot.edit_message_text(
                (call.message.text or "") + "\n\n❌ <b>ОТМЕНЕНО МАСТЕРОМ</b>",
                chat_id=call.message.chat.id, message_id=call.message.message_id,
                parse_mode="HTML",
            )
        except Exception:
            pass

    def _finish_unblock_google(info: dict | None, master=None) -> None:
        if not info:
            return
        event_id = (info.get("google_event_id") or "").strip()
        calendar_id = (info.get("calendar_id") or "").strip()
        if not calendar_id and master is not None:
            calendar_id = _block_calendar_id(master)
        if not event_id or not calendar_id:
            return
        from database.appointments import enqueue_standalone
        from database.booking_service import kick_outbox
        enqueue_standalone("calendar_delete", {
            "google_event_id": event_id,
            "calendar_id": calendar_id,
        })
        kick_outbox(bot=bot, limit=4)

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("to:"))
    def on_time_off_unblock(call: types.CallbackQuery) -> None:
        """Снять PG time_off с карточки /today."""
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Команда только для мастеров")
            return
        iid = (call.data or "").split(":", 1)[1]
        try:
            from database.appointments import delete_time_off
            info = delete_time_off(iid, actor=f"master:{call.from_user.id}:unblock")
        except Exception as e:
            log.warning("time_off unblock: %s", e)
            bot.answer_callback_query(call.id, "Не удалось снять")
            return
        if not info:
            bot.answer_callback_query(call.id, "Уже снято")
            return
        try:
            _finish_unblock_google(info, master)
        except Exception as e:
            log.warning("time_off unblock google: %s", e)
        bot.answer_callback_query(call.id, "Блок снят")
        try:
            bot.edit_message_text(
                (call.message.text or "") + "\n\n🔓 <b>БЛОК СНЯТ</b>",
                chat_id=call.message.chat.id, message_id=call.message.message_id,
                parse_mode="HTML",
            )
        except Exception:
            pass

    @bot.callback_query_handler(func=lambda c: c.data.startswith("mu:"))
    def on_master_unblock(call: types.CallbackQuery) -> None:
        """Легаси: снять блок по Google event id (старые карточки)."""
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Команда только для мастеров")
            return
        event_id = call.data.split(":", 1)[1]
        svc = ctx.calendar_service()
        cal_id = _block_calendar_id(master)
        event_start = None
        if svc and cal_id:
            try:
                event = svc.events().get(calendarId=cal_id, eventId=event_id).execute()
                start_iso = (event.get("start") or {}).get("dateTime") or ""
                if start_iso:
                    event_start = _dt.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
            except Exception as e:
                log.warning("master unblock get event: %s", e)
            try:
                svc.events().delete(calendarId=cal_id, eventId=event_id).execute()
            except Exception as e:
                log.warning("master unblock google delete: %s", e)
        if event_start is not None:
            try:
                from database.pg import pg_enabled
                from database.appointments import delete_time_off_covering
                if pg_enabled():
                    local = event_start.astimezone(ctx.now_moscow().tzinfo)
                    delete_time_off_covering(
                        master.name, local.date(), local.time().replace(tzinfo=None),
                        actor=f"master:{call.from_user.id}:unblock",
                    )
            except Exception as e:
                log.warning("master unblock pg time_off: %s", e)
        bot.answer_callback_query(call.id, "Блок снят")
        try:
            bot.edit_message_text(
                (call.message.text or "") + "\n\n🔓 <b>БЛОК СНЯТ</b>",
                chat_id=call.message.chat.id, message_id=call.message.message_id,
                parse_mode="HTML",
            )
        except Exception:
            pass

    @bot.callback_query_handler(func=lambda c: c.data.startswith("mns:"))
    def on_master_no_show(call: types.CallbackQuery) -> None:
        """Мастер отмечает, что клиент не пришёл (no-show).

        Защита от двойного клика:
          1. Проверка что нажавший — мастер этого события (master_by_telegram_id +
             события только из своего календаря).
          2. Идемпотентность: если запись уже no_show — ack "уже отмечено", без
             повторного decrement_visits и без приклеивания дубля "НЕ ПРИШЁЛ".
          3. Если запись cancelled/rescheduled — отказ с понятным сообщением.
        """
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Команда только для мастеров")
            return
        event_id = call.data.split(":", 1)[1]

        # Авторизация: событие должно быть из календаря именно этого мастера.
        # Если Мария попыталась нажать "Не пришёл" на запись Анны — event не найдётся
        # в её calendar_id, ловим 404 и отказываем.
        svc = ctx.calendar_service()
        if not svc or not master.calendar_id:
            bot.answer_callback_query(call.id, "Календарь не настроен")
            return
        try:
            event = svc.events().get(calendarId=master.calendar_id, eventId=event_id).execute()
        except Exception as e:
            log.warning("master no-show: get event failed (event=%s, master=%s): %s",
                        event_id, master.name, e)
            bot.answer_callback_query(call.id, "Событие не найдено", show_alert=True)
            return

        desc = event.get("description", "") or ""
        m = re.search(r"Telegram ID клиента:\s*(\d+)", desc)
        client_user_id: int | None = int(m.group(1)) if m else None
        if not client_user_id:
            bot.answer_callback_query(call.id, "В событии нет Telegram ID клиента",
                                       show_alert=True)
            return

        # === Идемпотентность через DB-статус ===
        # Главная защита от двойного клика. Любые изменения статуса делаем
        # только если текущий статус — confirmed/completed.
        matched_id: str | None = None
        current_status: str | None = None
        if db is not None:
            try:
                existing = db.bookings.get_booking_by_calendar_event_id(event_id)
                if existing:
                    matched_id = existing.get("id")
                    current_status = existing.get("status")
            except Exception as e:
                log.warning("master no-show: DB lookup failed: %s", e)

        if current_status == "no_show":
            bot.answer_callback_query(call.id, "Уже отмечено как 'не пришёл'")
            # На случай если предыдущий edit_message_text упал — убираем кнопки
            try:
                bot.edit_message_reply_markup(
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                pass
            return

        if current_status in ("cancelled", "rescheduled"):
            bot.answer_callback_query(
                call.id,
                f"Нельзя — запись уже '{current_status}'",
                show_alert=True,
            )
            return

        # === Применяем no_show ===
        # Порядок важен: сначала меняем статус (теперь нет 'confirmed' для этой
        # записи), потом decrement_visits с only_if_confirmed=True — это
        # дополнительный страховочный слой, не даст словить отрицательный visits
        # при гонке.
        try:
            client_state = state_store.get(client_user_id) or {}
            bookings = client_state.get("bookings") or []
            matched = next((b for b in bookings
                            if b.get("calendar_event_id") == event_id), None)

            if db is not None and matched_id:
                try:
                    db.bookings.mark_booking_status(matched_id, "no_show")
                    db.clients.decrement_visits(client_user_id, reason="no_show")
                    log.info("master no-show: booking %s marked no_show, user=%s",
                             matched_id, client_user_id)
                except Exception as e:
                    log.error("master no-show: DB update failed: %s", e)

            # Снимаем напоминания/review-prompt — уже не нужны
            if matched:
                for job_id in matched.get("reminder_job_ids") or []:
                    try:
                        if scheduler:
                            scheduler.remove_job(job_id)
                    except Exception:
                        pass
                if matched.get("review_job_id"):
                    try:
                        if scheduler:
                            scheduler.remove_job(matched["review_job_id"])
                    except Exception:
                        pass
        except Exception as e:
            log.warning("master no-show: state update failed: %s", e)

        bot.answer_callback_query(call.id, "Отмечено: не пришёл")
        try:
            bot.edit_message_text(
                (call.message.text or "") + "\n\n👻 <b>НЕ ПРИШЁЛ</b>",
                chat_id=call.message.chat.id, message_id=call.message.message_id,
                reply_markup=None, parse_mode="HTML",
            )
        except Exception:
            pass

    def _digest_count_noun(n: int) -> str:
        if n == 1:
            return "запись"
        if n in (2, 3, 4):
            return "записи"
        return "записей"

    def _send_digest_for_master(
        master, start, end, header: str, tg_id: int, log_label: str,
        *, empty_text: str, count_line: str,
    ) -> None:
        """Один мастер: Postgres как /today, Google только если PG выключен.

        count_line — шаблон с {n} и {noun}, например 'Сегодня <b>{n} {noun}</b>:'.
        """
        try:
            from database.pg import pg_enabled
            from database.appointments import list_for_master
            if pg_enabled():
                rows = list_for_master(master.name, start, end)
                n = len(rows)
                extra = (
                    count_line.format(n=n, noun=_digest_count_noun(n))
                    if n else empty_text
                )
                bot.send_message(tg_id, f"{header}\n\n{extra}", parse_mode="HTML")
                if rows:
                    _send_master_appointments(tg_id, "", rows)
                return
        except Exception as e:
            log.warning("%s pg %s: %s", log_label, master.name, e)

        events: list[dict] = []
        cal_ok = False
        cal_id = (master.calendar_id or "").strip()
        if cal_id and "заполнить" not in cal_id.lower():
            svc = ctx.calendar_service()
            if svc:
                try:
                    events = ctx.fetch_events_for_range(master, start, end)
                    cal_ok = True
                except Exception as e:
                    log.warning("%s calendar error for %s: %s", log_label, master.name, e)
        bookings = [e for e in events if not (e.get("summary", "") or "").startswith("🚫")]
        blocked = [e for e in events if (e.get("summary", "") or "").startswith("🚫")]
        if bookings:
            n = len(bookings)
            extra = count_line.format(n=n, noun=_digest_count_noun(n))
        elif not cal_ok:
            extra = (
                "📵 Календарь пока не отвечает — расписание недоступно.\n"
                "Проверьте через /today"
            )
        else:
            extra = empty_text
        bot.send_message(tg_id, f"{header}\n\n{extra}", parse_mode="HTML")
        if bookings:
            _send_master_events(tg_id, "", bookings, master)
        if blocked:
            bl_lines = ["🚫 <b>Заблокировано:</b>"]
            for e in blocked:
                iso = (e.get("start") or {}).get("dateTime", "")
                try:
                    dt = _dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
                    bl_lines.append(f"   • {dt.strftime('%H:%M')} — {e.get('summary', '?')}")
                except Exception:
                    bl_lines.append(f"   • {e.get('summary', '?')}")
            try:
                bot.send_message(tg_id, "\n".join(bl_lines), parse_mode="HTML")
            except Exception:
                pass

    # ── Утренний дайджест ────────────────────────────────────────────────────

    def send_morning_digest() -> None:
        """
        Отправляет каждому мастеру расписание на сегодня.
        Вызывается APScheduler в 9:00 МСК через shim _morning_digest в main.py.
        Также доступна через /digest_now (только для админа).
        """
        now = ctx.now_moscow()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + _dt.timedelta(days=1)

        weekday_names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        today_name = weekday_names[now.weekday()]
        today_str = f"{today_name.capitalize()}, {now.strftime('%d.%m.%Y')}"

        sent_count = 0
        for master in ctx.kb.masters.values():
            tg_id = ctx.normalize_tg_id(master.telegram_id)
            if not tg_id:
                log.warning("morning_digest: нет telegram_id у мастера %s", master.name)
                continue
            greet = f"☀️ Доброе утро, <b>{master.name}</b>!\n<i>{today_str}</i>"
            try:
                _send_digest_for_master(
                    master, today_start, today_end, greet, tg_id, "morning_digest",
                    empty_text="Записей нет ☕ Свободный день!",
                    count_line="Сегодня <b>{n} {noun}</b>:",
                )
                sent_count += 1
            except Exception as e:
                log.error("morning_digest: не смог отправить мастеру %s: %s", master.name, e)
            time.sleep(0.2)

        log.info("morning_digest: отправлено %d/%d мастерам", sent_count, len(ctx.kb.masters))

    # ── Вечерний дайджест ────────────────────────────────────────────────────

    def send_evening_digest() -> None:
        """
        Отправляет каждому мастеру превью завтрашнего расписания в 20:00 МСК.
        Вызывается APScheduler через shim _evening_digest в main.py.
        Также доступна через /digest_evening (только для админа).
        """
        now = ctx.now_moscow()
        tomorrow_start = (now + _dt.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        tomorrow_end = tomorrow_start + _dt.timedelta(days=1)

        weekday_names = ["понедельник", "вторник", "среда", "четверг",
                         "пятница", "суббота", "воскресенье"]
        tomorrow_name = weekday_names[tomorrow_start.weekday()]
        tomorrow_str = f"{tomorrow_name.capitalize()}, {tomorrow_start.strftime('%d.%m.%Y')}"

        sent_count = 0
        for master in ctx.kb.masters.values():
            tg_id = ctx.normalize_tg_id(master.telegram_id)
            if not tg_id:
                log.warning("evening_digest: нет telegram_id у мастера %s", master.name)
                continue
            greet = f"🌆 <b>{master.name}</b>, превью на завтра:\n<i>{tomorrow_str}</i>"
            try:
                _send_digest_for_master(
                    master, tomorrow_start, tomorrow_end, greet, tg_id, "evening_digest",
                    empty_text="Завтра пока свободно 🎉",
                    count_line="Завтра <b>{n} {noun}</b> 📋",
                )
                sent_count += 1
            except Exception as e:
                log.error("evening_digest: не смог отправить мастеру %s: %s", master.name, e)
            time.sleep(0.2)

        log.info("evening_digest: отправлено %d/%d мастерам", sent_count, len(ctx.kb.masters))

    def _booking_total_price(booking: dict) -> int:
        """Ожидаемая сумма записи в рублях (Postgres, иначе knowledge.md)."""
        from services.catalog import preferred_master_name, price_minor_total
        master_name = booking.get("master") or preferred_master_name(ctx.kb)
        return price_minor_total(
            booking.get("services") or [],
            master_name,
            list(ctx.kb.services),
        ) // 100

    @bot.message_handler(commands=["debts", "долги", "неоплачено"])
    def cmd_debts(message: types.Message) -> None:
        """Список неоплаченных прошедших визитов с кнопками отметки оплаты."""
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        if db is None:
            bot.send_message(message.chat.id, "База недоступна.")
            return
        unpaid = db.bookings.get_unpaid_bookings(master=master.name, limit=30)
        if not unpaid:
            bot.send_message(message.chat.id, "✅ Все визиты оплачены — должников нет.")
            return

        bot.send_message(message.chat.id,
                         f"💰 <b>Неоплаченные визиты ({len(unpaid)}):</b>",
                         parse_mode="HTML")
        for b in unpaid:
            services_str = ", ".join(b.get("services") or []) or b.get("services_raw") or "визит"
            amount = _booking_total_price(b)
            when = b.get("datetime") or b.get("datetime_iso") or ""
            phone = b.get("phone") or ""
            text = (f"📅 {when}\n💅 {services_str}\n"
                    f"💵 Сумма: <b>{amount} ₽</b>" + (f"\n📞 {phone}" if phone else ""))
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.row(
                types.InlineKeyboardButton("💵 Наличные", callback_data=f"pay:cash:{b['id']}"),
                types.InlineKeyboardButton("💳 Карта", callback_data=f"pay:card:{b['id']}"),
            )
            bot.send_message(message.chat.id, text, reply_markup=markup, parse_mode="HTML")

    @bot.callback_query_handler(func=lambda c: c.data.startswith("pay:"))
    def on_mark_payment(call: types.CallbackQuery) -> None:
        """Мастер отмечает оплату: pay:cash:<id> / pay:card:<id>."""
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Только для мастеров")
            return
        if db is None:
            bot.answer_callback_query(call.id, "База недоступна")
            return
        try:
            _, method, booking_id = call.data.split(":", 2)
        except ValueError:
            bot.answer_callback_query(call.id, "Ошибка данных")
            return
        booking = db.bookings.get_booking(booking_id)
        if not booking:
            bot.answer_callback_query(call.id, "Запись не найдена", show_alert=True)
            return
        amount = _booking_total_price(booking)
        db.bookings.set_payment(booking_id, method, amount)
        label = "наличными" if method == "cash" else "картой"
        try:
            bot.edit_message_text(
                f"✅ Оплачено {label}: <b>{amount} ₽</b>\n"
                f"<s>{(call.message.text or '').split(chr(10))[0]}</s>",
                call.message.chat.id, call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass
        bot.answer_callback_query(call.id, f"Отмечено: {label}, {amount} ₽")

    def _price_table_text(master_name: str, rows: list[dict]) -> str:
        lines = [
            f"💰 <b>Прайс — {master_name}</b>",
            "<i>Нажми номер услуги, чтобы поменять цену, минуты или вкл/выкл.</i>",
            "",
        ]
        shown = list(rows or [])[:PRICE_LIST_MAX_ROWS]
        for i, s in enumerate(shown, 1):
            title = s.get("title") or ""
            rub = (s.get("price_minor") or 0) // 100
            mins = int(s.get("duration_min") or 0)
            mark = "" if s.get("is_active") else " ×"
            mins_s = "доп" if mins <= 0 else f"{mins} мин"
            lines.append(f"{i}. {title}{mark} — <b>{rub} ₽</b> · {mins_s}")
        lines.append("")
        lines.append("× = выключена, клиент её не увидит.")
        return "\n".join(lines)

    def _price_index_kb(rows: list[dict]) -> types.InlineKeyboardMarkup:
        kb_ = types.InlineKeyboardMarkup(row_width=5)
        btns = [
            types.InlineKeyboardButton(str(i), callback_data=f"pr:o:{s['id']}")
            for i, s in enumerate(list(rows or [])[:PRICE_LIST_MAX_ROWS], 1)
        ]
        for i in range(0, len(btns), 5):
            kb_.row(*btns[i:i + 5])
        return kb_

    def _price_item_kb(sid: str) -> types.InlineKeyboardMarkup:
        kb_ = types.InlineKeyboardMarkup(row_width=3)
        kb_.row(
            types.InlineKeyboardButton("Вкл/выкл", callback_data=f"pr:t:{sid}"),
            types.InlineKeyboardButton("Цена", callback_data=f"pr:p:{sid}"),
            types.InlineKeyboardButton("Минуты", callback_data=f"pr:d:{sid}"),
        )
        kb_.add(types.InlineKeyboardButton("◀️ К списку", callback_data="pr:l:-"))
        return kb_

    def _price_waiting_kb() -> types.InlineKeyboardMarkup:
        kb_ = types.InlineKeyboardMarkup()
        kb_.add(types.InlineKeyboardButton("❌ Отмена", callback_data="pr:x:-"))
        return kb_

    def _price_state(user_id: int) -> dict:
        if hasattr(ctx, "get_state"):
            return ctx.get_state(user_id)
        return ctx.state_store.get(user_id) or {}

    def _save_price_state(user_id: int, st: dict) -> None:
        if hasattr(ctx, "save_state"):
            ctx.save_state(user_id, st)
        else:
            ctx.state_store.set(user_id, st)

    def clear_price_edit(user_id: int) -> bool:
        """Сбросить незавершённую правку цены. True если что-то сбросили."""
        st = _price_state(user_id)
        if not st.get("pending_price_edit"):
            return False
        st.pop("pending_price_edit", None)
        _save_price_state(user_id, st)
        return True

    def _price_item_text(s: dict) -> str:
        rub = (s.get("price_minor") or 0) // 100
        mark = "включена" if s.get("is_active") else "выключена"
        mins = int(s.get("duration_min") or 0)
        mins_s = "доп (0 мин)" if mins <= 0 else f"{mins} мин"
        return (
            f"💰 <b>{s.get('title')}</b>\n"
            f"{rub} ₽ · {mins_s} · {mark}\n\n"
            "Цена — напиши новое число в рублях.\n"
            "Минуты — длительность (0 = доп, не удлиняет слот)."
        )

    def cmd_edit_prices(message: types.Message) -> None:
        master = ctx.master_by_telegram_id(message.chat.id)
        if not master:
            return
        try:
            from database.pg import pg_enabled
            from database.appointments import list_services
            if not pg_enabled():
                bot.send_message(
                    message.chat.id,
                    "Прайс в боте заработает после DATABASE_URL (Postgres).\n"
                    "Сейчас цены в knowledge.md — /prices.",
                )
                return
            rows = list_services(master.name)
        except Exception as e:
            log.error("edit prices: %s", e)
            bot.send_message(message.chat.id, f"Не удалось загрузить прайс: {e}")
            return
        if not rows:
            bot.send_message(message.chat.id, "Услуг в Postgres нет — перезапусти бота, чтобы посеять knowledge.md.")
            return
        bot.send_message(
            message.chat.id,
            _price_table_text(master.name, rows),
            reply_markup=_price_index_kb(rows),
            parse_mode="HTML",
        )

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("pr:"))
    def on_price_action(call: types.CallbackQuery) -> None:
        master = ctx.master_by_telegram_id(call.from_user.id)
        if not master:
            bot.answer_callback_query(call.id, "Только для мастера")
            return
        parts = (call.data or "").split(":", 2)
        if len(parts) != 3:
            bot.answer_callback_query(call.id, "Ошибка")
            return
        action, sid = parts[1], parts[2]
        try:
            from database.appointments import list_services, update_service
        except Exception as e:
            bot.answer_callback_query(call.id, str(e), show_alert=True)
            return

        def _show_list() -> None:
            rows = list_services(master.name)
            bot.edit_message_text(
                _price_table_text(master.name, rows),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=_price_index_kb(rows),
                parse_mode="HTML",
            )

        def _show_item(row: dict) -> None:
            bot.edit_message_text(
                _price_item_text(row),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=_price_item_kb(row["id"]),
                parse_mode="HTML",
            )

        pending_now = _price_state(call.from_user.id).get("pending_price_edit")
        if pending_now and action not in ("x",):
            bot.answer_callback_query(
                call.id,
                "Сначала число в чат — или «Отмена» / меню, тогда правка не сохранится",
                show_alert=True,
            )
            return

        if action == "x":
            clear_price_edit(call.from_user.id)
            bot.answer_callback_query(call.id, "Правку отменил")
            rows = {r["id"]: r for r in list_services(master.name)}
            sid_old = (pending_now or {}).get("service_id")
            cur = rows.get(sid_old) if sid_old else None
            try:
                if cur:
                    _show_item(cur)
                else:
                    _show_list()
            except Exception:
                pass
            return
        if action == "l":
            clear_price_edit(call.from_user.id)
            bot.answer_callback_query(call.id)
            try:
                _show_list()
            except Exception:
                pass
            return
        if action == "o":
            rows = {r["id"]: r for r in list_services(master.name)}
            cur = rows.get(sid)
            if not cur:
                bot.answer_callback_query(call.id, "Услуга не найдена")
                return
            bot.answer_callback_query(call.id)
            try:
                _show_item(cur)
            except Exception:
                pass
            return
        if action == "t":
            rows = {r["id"]: r for r in list_services(master.name)}
            cur = rows.get(sid)
            if not cur:
                bot.answer_callback_query(call.id, "Услуга не найдена")
                return
            updated = update_service(sid, is_active=not cur["is_active"], master_name=master.name)
            bot.answer_callback_query(call.id, "Включено" if updated and updated["is_active"] else "Выключено")
            if updated:
                try:
                    _show_item(updated)
                except Exception:
                    pass
            return
        if action in ("p", "d"):
            field = "price_minor" if action == "p" else "duration_min"
            pending = {
                "field": field,
                "service_id": sid,
                "chat_id": call.message.chat.id,
                "message_id": call.message.message_id,
            }
            st = ctx.get_state(call.from_user.id) if hasattr(ctx, "get_state") else (ctx.state_store.get(call.from_user.id) or {})
            prev = st.get("pending_price_edit") or {}
            already = prev.get("service_id") == sid and prev.get("field") == field
            st["pending_price_edit"] = pending
            _save_price_state(call.from_user.id, st)
            if already:
                bot.answer_callback_query(call.id, "Уже жду число — напиши его в чат")
                return
            bot.answer_callback_query(call.id)
            try:
                bot.edit_message_reply_markup(
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    reply_markup=_price_waiting_kb(),
                )
            except Exception:
                pass
            hint = (
                "Новая цена в рублях, только число. Например: 2500\n"
                "Другие кнопки прайса сейчас не сработают. Меню — выход без сохранения."
                if action == "p"
                else "Длительность в минутах, только число. Например: 90\n"
                "Другие кнопки прайса сейчас не сработают. Меню — выход без сохранения."
            )
            bot.send_message(call.message.chat.id, hint)
            return
        bot.answer_callback_query(call.id)

    def handle_price_edit_text(message: types.Message) -> bool:
        """True если это ввод цены/минут — тогда общий чат записи не трогаем."""
        uid = getattr(message.from_user, "id", None)
        master = ctx.master_by_telegram_id(uid) if uid else None
        if not uid or not master:
            return False
        if hasattr(ctx, "get_state"):
            s = ctx.get_state(uid)
        else:
            s = ctx.state_store.get(uid) or {}
        pending = s.get("pending_price_edit")
        if not pending:
            return False
        raw = (message.text or "").strip()
        low = raw.lower()
        if any(k in low for k in ("отмена", "cancel", "меню", "menu", "записаться")):
            s.pop("pending_price_edit", None)
            _save_price_state(uid, s)
            if "отмена" in low or low == "cancel":
                bot.send_message(message.chat.id, "Правку отменил, ничего не сохранил.")
                return True
            return False
        raw_num = raw.replace(" ", "").replace("₽", "")
        if not raw_num.isdigit():
            bot.send_message(
                message.chat.id,
                "Жду целое число (например 2500). Либо «отмена» / меню — тогда не сохраню.",
            )
            return True
        raw = raw_num
        n = int(raw)
        field = pending.get("field")
        sid = pending.get("service_id")
        s.pop("pending_price_edit", None)
        if hasattr(ctx, "save_state"):
            ctx.save_state(uid, s)
        else:
            ctx.state_store.set(uid, s)
        try:
            from database.appointments import update_service
            if field == "price_minor":
                updated = update_service(sid, price_minor=n * 100, master_name=master.name)
            else:
                updated = update_service(
                    sid, duration_min=max(0, min(480, n)), master_name=master.name,
                )
        except Exception as e:
            bot.send_message(message.chat.id, f"Не сохранилось: {e}")
            return True
        if not updated:
            bot.send_message(message.chat.id, "Услуга не найдена.")
            return True
        rub = (updated["price_minor"] or 0) // 100
        bot.send_message(
            message.chat.id,
            f"✅ {updated['title']}: {rub} ₽ / {updated['duration_min']} мин "
            f"({'вкл' if updated['is_active'] else 'выкл'})",
        )
        chat_id = pending.get("chat_id")
        message_id = pending.get("message_id")
        if chat_id and message_id:
            try:
                bot.edit_message_text(
                    _price_item_text(updated),
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=_price_item_kb(updated["id"]),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return True

    return {
        "cmd_today": cmd_today,
        "cmd_tomorrow": cmd_tomorrow,
        "cmd_week": cmd_week,
        "cmd_free_slots": cmd_free_slots,
        "cmd_edit_schedule": cmd_edit_schedule,
        "cmd_edit_prices": cmd_edit_prices,
        "handle_price_edit_text": handle_price_edit_text,
        "clear_price_edit": clear_price_edit,
        "cmd_off_today": cmd_off_today,
        "cmd_week_stats": cmd_week_stats,
        "cmd_income": cmd_income,
        "cmd_salon_today": cmd_salon_today,
        "cmd_salon_week": cmd_salon_week,
        "cmd_debts": cmd_debts,
        "cmd_add_booking": cmd_add_booking,
        "send_morning_digest": send_morning_digest,
        "send_evening_digest": send_evening_digest,
    }

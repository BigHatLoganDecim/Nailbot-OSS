"""Клиентские справки: прайс, график, мастера, отзывы, правила, /help, GDPR.

Вынесено из main.py. Команды регистрируются в register(ctx) и биндятся
обратно в main globals — меню ходит через late-binding к __main__.
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
from telebot import types

log = logging.getLogger("nailbot.handlers.info")

RULES_VOICE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "assets", "rules_voice.ogg"
)


def register(ctx) -> dict:
    bot = ctx.bot
    kb = ctx.kb
    state_store = ctx.state_store
    config = ctx.config
    db = getattr(ctx, "db", None)

    def _send_invite(chat_id: int, user_id: int) -> None:
        if not kb.features.get("referrals", True):
            bot.send_message(chat_id, "Реферальная программа сейчас не активна.")
            return
        state = ctx.get_state(user_id)
        bot_username = ""
        try:
            bot_username = bot.get_me().username
        except Exception:
            pass
        ref_link = (
            f"https://t.me/{bot_username}?start=ref_{user_id}"
            if bot_username else f"start=ref_{user_id}"
        )
        brought = state.get("referrals_brought_count", 0)
        bonuses = state.get("design_bonus_available", 0)
        pct = kb.referral.get("new_client_discount_pct", 10)
        program = kb.referral.get("program_name", "Подружка")
        text = (
            f"🤝 <b>Реферальная программа «{program}»</b>\n\n"
            "Ваша ссылка для приглашения:\n"
            f"<code>{ref_link}</code>\n\n"
            "Как это работает:\n"
            "• Друг переходит по ссылке и записывается\n"
            f"• Он получает <b>−{pct}% на первый визит</b>\n"
            f"• Вы получаете <b>{kb.referral['referrer_bonus_text']}</b> "
            "на следующую запись\n\n"
            f"📊 Приглашено друзей: <b>{brought}</b>\n"
            f"🎁 Доступно бонусов: <b>{bonuses}</b>"
        )
        bot.send_message(chat_id, text, parse_mode="HTML")

    @bot.message_handler(commands=["invite", "пригласить"])
    def cmd_invite(message: types.Message) -> None:
        _send_invite(message.chat.id, message.from_user.id)

    @bot.message_handler(commands=["правила", "rules"])
    def cmd_rules(message: types.Message) -> None:
        bot.send_message(
            message.chat.id,
            kb.rules or "Правила пока не заполнены.",
            parse_mode="HTML",
        )
        if os.path.exists(RULES_VOICE_PATH):
            try:
                with open(RULES_VOICE_PATH, "rb") as f:
                    bot.send_voice(
                        message.chat.id, f, caption="🎧 Голосовая версия правил"
                    )
            except Exception as e:
                log.warning("cmd_rules: не отправил голосовое: %s", e)

    @bot.message_handler(commands=["privacy", "данные", "политика"])
    def cmd_privacy(message: types.Message) -> None:
        text = kb.msg("privacy") or (
            "🔒 Данные используются только для записи и связи с мастером.\n"
            "Удалить: /delete_my_data · Правила: /rules"
        )
        extra = ""
        try:
            from utils import _split_sections
            sections = _split_sections(kb.raw or "")
            extra = (sections.get("Политика данных") or "").strip()
        except Exception:
            pass
        if extra and extra not in text:
            text = text + "\n\n" + extra
        bot.send_message(message.chat.id, text, parse_mode="HTML")

    @bot.message_handler(commands=["delete_my_data", "удалить_данные"])
    def cmd_delete_my_data(message: types.Message) -> None:
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            types.InlineKeyboardButton("✅ Да, удалить", callback_data="delme:yes"),
            types.InlineKeyboardButton("◀️ Отмена", callback_data="delme:no"),
        )
        bot.send_message(
            message.chat.id,
            "Удалить ваши данные из бота?\n\n"
            "• карточка клиента и история записей в CRM\n"
            "• состояние диалога\n"
            "• согласие и настройки\n\n"
            "<i>События в Google Calendar мастерам могут остаться — "
            "при необходимости напишите мастеру. Активные записи лучше отменить в /my заранее.</i>",
            reply_markup=markup,
            parse_mode="HTML",
        )

    @bot.callback_query_handler(func=lambda c: c.data.startswith("delme:"))
    def on_delete_my_data(call: types.CallbackQuery) -> None:
        user_id = call.from_user.id
        if call.data == "delme:no":
            bot.answer_callback_query(call.id, "Ок, ничего не удаляем")
            try:
                bot.edit_message_text(
                    "Удаление отменено.",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                )
            except Exception:
                pass
            return

        bot.answer_callback_query(call.id, "Удаляю…")
        stats = {"bookings": 0, "clients": 0}
        try:
            from database.booking_service import cancel as pg_cancel, kick_outbox, write_calendar_directly
            st = ctx.get_state(user_id)
            keys = []
            for b in list(st.get("bookings") or []):
                for k in (b.get("pg_appointment_id"), b.get("id"), b.get("sqlite_booking_id"),
                          b.get("google_event_id"), b.get("calendar_event_id")):
                    if k and str(k) not in keys:
                        keys.append(str(k))
            try:
                from database.appointments import list_upcoming_for_client
                now = ctx.now_moscow() if hasattr(ctx, "now_moscow") else None
                if now is not None:
                    for row in list_upcoming_for_client(user_id, now) or []:
                        rid = row.get("id")
                        if rid and str(rid) not in keys:
                            keys.append(str(rid))
            except Exception as e:
                log.warning("delete_my_data pg list: %s", e)
            for key in keys:
                try:
                    pg_cancel(key, actor=f"client:{user_id}", reason="delete_my_data")
                except Exception as e:
                    log.warning("delete_my_data pg cancel %s: %s", key, e)
            kick_outbox(bot=bot, limit=20)
            if write_calendar_directly() and db is not None:
                for b in list(st.get("bookings") or []):
                    eid = b.get("calendar_event_id")
                    master_name = b.get("master")
                    if not eid or not master_name:
                        continue
                    master = kb.masters.get(master_name)
                    if not master or not master.calendar_id:
                        continue
                    try:
                        from services.calendar import delete_event, get_service
                        svc = get_service()
                        if svc:
                            delete_event(svc, master.calendar_id, eid)
                    except Exception as e:
                        log.warning("delete_my_data calendar: %s", e)
            if db is not None:
                stats = db.clients.delete_client_and_bookings(user_id)
        except Exception as e:
            log.exception("delete_my_data DB: %s", e)

        try:
            state_store.clear(user_id)
            if state_store.redis:
                try:
                    state_store.redis.srem("nailbot:all_clients", user_id)
                except Exception:
                    pass
                try:
                    state_store.redis.delete(f"nailbot:psy:user:{user_id}")
                except Exception:
                    pass
        except Exception as e:
            log.warning("delete_my_data state: %s", e)

        try:
            bot.edit_message_text(
                f"✅ Данные удалены из бота.\n"
                f"Записей в CRM: {stats.get('bookings', 0)}, карточка: "
                f"{'удалена' if stats.get('clients') else 'не найдена'}.\n\n"
                "Можно снова /start, если захотите записаться.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
        except Exception:
            bot.send_message(
                call.message.chat.id,
                "✅ Данные удалены. /start — если снова понадобится бот.",
            )

    def _live_schedule_text(master_name: str, fallback: str) -> str:
        """PG-месяц, если мастер правил график в боте; иначе knowledge.md."""
        try:
            from database.appointments import format_live_schedule
            live = format_live_schedule(master_name, ctx.now_moscow().date())
            if live:
                return live
        except Exception as e:
            log.warning("schedule pg %s: %s", master_name, e)
        return fallback

    @bot.message_handler(commands=["мой_график", "schedule"])
    def cmd_schedule(message: types.Message) -> None:
        lines = ["<b>График работы:</b>"]
        for name, m in kb.masters.items():
            sched = _live_schedule_text(name, m.schedule or "(график не указан)")
            block = [f"\n<b>{name}</b>", sched]
            if m.contact_phone:
                block.append(f"Тел.: {m.contact_phone}")
            if m.telegram_channel:
                block.append(f"Канал: {m.telegram_channel}")
            lines.append("\n".join(block))
        bot.send_message(message.chat.id, "\n".join(lines), parse_mode="HTML")

    def _live_client_prices():
        from services.catalog import overlay_services, preferred_master_name

        return overlay_services(kb.services, preferred_master_name(kb), kb=kb)

    def _price_brand() -> str:
        return kb.brand.get("name", "Salon")

    def _price_icons() -> dict:
        return dict(kb.categories)

    def _price_markup(live, mode: str) -> types.InlineKeyboardMarkup:
        from services.catalog import group_client_prices

        markup = types.InlineKeyboardMarkup(row_width=1)
        if mode == "index":
            for i, (cat, _group) in enumerate(group_client_prices(live)):
                icon = _price_icons().get(cat, "📋")
                markup.add(types.InlineKeyboardButton(
                    f"{icon} {cat}", callback_data=f"px:c:{i}",
                ))
            markup.add(types.InlineKeyboardButton(
                "📋 Весь прайс", callback_data="px:all",
            ))
        else:
            markup.add(types.InlineKeyboardButton(
                "◀️ К прайсу", callback_data="px:home",
            ))
        markup.add(types.InlineKeyboardButton(
            "📅 Записаться", callback_data="empty:book",
        ))
        return markup

    def _show_price(chat_id: int, text: str, markup, *, message_id: int | None) -> None:
        if message_id and len(text) <= 4000:
            try:
                bot.edit_message_text(
                    text, chat_id, message_id,
                    reply_markup=markup, parse_mode="HTML",
                )
                return
            except Exception as e:
                if "not modified" in str(e).lower():
                    return
                log.warning("price edit: %s", e)
        if len(text) <= 4000:
            bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
            return
        ctx.safe_send_long(chat_id, text, parse_mode="HTML", reply_markup=markup)

    @bot.message_handler(commands=["цены", "prices"])
    def cmd_prices(message: types.Message) -> None:
        from services.catalog import format_price_index

        live = _live_client_prices()
        if not live:
            bot.send_message(message.chat.id, "Прайс пока не загружен.")
            return
        text = format_price_index(
            live, brand=_price_brand(), categories=_price_icons(),
        )
        bot.send_message(
            message.chat.id, text,
            reply_markup=_price_markup(live, "index"),
            parse_mode="HTML",
        )

    @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("px:"))
    def on_price_nav(call: types.CallbackQuery) -> None:
        from services.catalog import resolve_price_screen

        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass
        live = _live_client_prices()
        chat_id = call.message.chat.id if call.message else call.from_user.id
        message_id = call.message.message_id if call.message else None
        if not live:
            _show_price(chat_id, "Прайс пока не загружен.", None, message_id=message_id)
            return
        text, mode = resolve_price_screen(
            live, call.data or "",
            brand=_price_brand(), categories=_price_icons(),
        )
        _show_price(
            chat_id, text, _price_markup(live, mode), message_id=message_id,
        )

    @bot.message_handler(commands=["reviews", "отзывы"])
    def cmd_reviews(message: types.Message) -> None:
        if db is None:
            bot.send_message(message.chat.id, "База отзывов недоступна.")
            return
        reviews = db.bookings.get_five_star_reviews(limit=10)
        if not reviews:
            bot.send_message(
                message.chat.id,
                "⭐⭐⭐⭐⭐ Отзывы пока копятся — первый может быть твоим! 😊\n\n"
                "После каждого визита бот попросит тебя оценить работу мастера.",
            )
            return

        months = {
            "January": "января", "February": "февраля", "March": "марта",
            "April": "апреля", "May": "мая", "June": "июня",
            "July": "июля", "August": "августа", "September": "сентября",
            "October": "октября", "November": "ноября", "December": "декабря",
        }
        lines = [f"⭐⭐⭐⭐⭐ <b>Отзывы о {kb.brand.get('name', 'студии')}</b>\n"]
        for r in reviews:
            master = r.get("master", "")
            text = (r.get("review_text") or "").strip()
            iso = r.get("datetime_iso") or ""
            raw_name = (r.get("client_name") or "").strip()
            parts_name = raw_name.split()
            display_name = (
                parts_name[0] + " " + parts_name[1][0] + "."
                if len(parts_name) >= 2 else raw_name or "Клиент"
            )
            try:
                dt = _dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
                date_str = dt.strftime("%d %B").lstrip("0")
                for en, ru in months.items():
                    date_str = date_str.replace(en, ru)
            except Exception:
                date_str = ""
            meta = (
                f"<i>{display_name}"
                + (f" — {master}" if master else "")
                + (f", {date_str}" if date_str else "")
                + "</i>"
            )
            lines.append(f"«{text}»\n{meta}\n")
        ctx.safe_send_long(message.chat.id, "\n".join(lines), parse_mode="HTML")

    @bot.message_handler(commands=["сертификаты", "certificates"])
    def cmd_certificates(message: types.Message) -> None:
        text = kb.certificates or "Информация о сертификатах пока не загружена."
        bot.send_message(message.chat.id, text, parse_mode="HTML")

    @bot.message_handler(commands=["masters", "мастера"])
    def cmd_masters(message: types.Message) -> None:
        if not kb.masters:
            bot.send_message(message.chat.id, "Информация о мастерах пока не загружена.")
            return
        parts = ["<b>Наши мастера</b>\n"]
        today = ctx.now_moscow().date()
        for name, m in kb.masters.items():
            block = [f"\n👤 <b>{name}</b>"]
            if m.description:
                block.append(m.description)
            if m.speciality:
                block.append(f"<i>Делает: {m.speciality}</i>")
            hours_line = None
            try:
                from database.appointments import schedule_one_liner
                hours_line = schedule_one_liner(name, today)
            except Exception as e:
                log.warning("masters schedule pg %s: %s", name, e)
            if not hours_line:
                hours_line = m.schedule.splitlines()[0] if m.schedule else "—"
            block.append(f"Часы работы: {hours_line}")
            if m.contact_phone:
                block.append(f"📞 {m.contact_phone}")
            if m.telegram_channel:
                block.append(f"📣 Канал: {m.telegram_channel}")
            parts.append("\n".join(block))
        ctx.safe_send_long(message.chat.id, "\n".join(parts), parse_mode="HTML")

    def _help_example() -> str:
        from services.catalog import preferred_master_name
        master = preferred_master_name(kb) or "мастеру"
        svc = kb.services[0].name.lower() if kb.services else "услугу"
        return (
            f"<b>Записаться можно живым текстом:</b> "
            f"«хочу к {master} на {svc} завтра в 14:00, +79991234567»"
        )

    def _send_help(chat_id: int, user_id: int) -> None:
        is_master = bool(ctx.master_by_telegram_id(user_id))
        is_admin = user_id in config.admin_ids
        oracle_on = kb.features.get("oracle", True)

        oracle_line = (
            "• 🪞 <b>Оракул</b> — AI-ассистент для саморефлексии (3 личности)\n"
            if oracle_on else ""
        )
        psy_delete = (
            "• /delete_psy_data — удалить только данные «Оракула»\n"
            if oracle_on else ""
        )

        client_block = (
            "📋 <b>Что я умею</b>\n\n"
            "<b>Запись:</b>\n"
            "• <b>Записаться</b> или /start — выбрать мастера, услуги, дату\n"
            "• <b>Мои записи</b> /my — список + кнопки перенести/отменить\n"
            "• <b>Цены</b> /prices — прайс-лист\n"
            "• <b>График</b> /schedule — когда работают мастера\n"
            "• <b>Сертификаты</b> /certificates — подарочные сертификаты\n"
            "• <b>Правила</b> /rules — правила салона\n"
            "• /privacy — как используем данные\n\n"
            "<b>Бонусы и приглашения:</b>\n"
            "• /invite — твоя реферальная ссылка. Друг записывается → у тебя бонус (бесплатный дизайн)\n\n"
            "<b>Прочее:</b>\n"
            f"{oracle_line}"
            "• /delete_my_data — удалить мои данные из бота\n"
            f"{psy_delete}"
            "• /cancel — сбросить текущий диалог\n\n"
            + _help_example()
        )

        master_block = (
            "\n\n👤 <b>Команды мастера</b>\n"
            "• /today, /tomorrow, /week — своё расписание\n"
            "• /salon_today, /salon_week — расписание всего салона\n"
            "• /clients — список клиентов салона\n"
            "• /client &lt;имя/телефон&gt; — найти клиента\n"
            "• /income — твой заработок за периоды\n"
            "• /block &lt;дата время&gt; — заблокировать слот (обед, личное)\n"
            "• /add_booking телефон | имя | когда | услуги — записать клиента по телефону\n"
            "• /debts — неоплаченные визиты\n"
            "• карточка дня: отменить / пришёл / не пришёл / перенести\n"
            "• /llm_usage — расход AI за сегодня"
        )

        admin_block = (
            "\n\n🛡 <b>Команды админа</b>\n"
            "• /stats — статистика записей\n"
            "• /psy_stats — статистика «Оракула»\n"
            "• /broadcast — массовая рассылка клиентам\n"
            "• /backup — бэкап Postgres SoT + Redis/SQLite в TG\n"
            "  (авто 21:00 МСК, Postgres всегда)\n"
            "• /reload — перечитать knowledge.md (после правки на GitHub)\n"
            "• /clear_reminders — очистить очередь напоминаний\n"
            "• /digest_now — вручную отправить утренний дайджест мастерам\n"
            "• /digest_evening — вручную отправить вечерний дайджест мастерам\n"
            "• /sync_calendar — диагностика (автоподхват Google выключен: слоты в Postgres)\n"
            "• /sentry_test — проверить ловлю ошибок\n"
            "• /db_backfill_from_redis [audit] — починить DB-историю из Redis (одноразово)"
        )

        text = client_block
        if is_master:
            text += master_block
        if is_admin:
            text += admin_block
        ctx.safe_send_long(chat_id, text, parse_mode="HTML")

    @bot.message_handler(commands=["help", "помощь"])
    def cmd_help(message: types.Message) -> None:
        _send_help(message.chat.id, message.from_user.id)

    return {
        "send_invite": _send_invite,
        "cmd_invite": cmd_invite,
        "cmd_rules": cmd_rules,
        "cmd_privacy": cmd_privacy,
        "cmd_delete_my_data": cmd_delete_my_data,
        "cmd_schedule": cmd_schedule,
        "cmd_prices": cmd_prices,
        "cmd_reviews": cmd_reviews,
        "cmd_certificates": cmd_certificates,
        "cmd_masters": cmd_masters,
        "send_help": _send_help,
        "cmd_help": cmd_help,
    }

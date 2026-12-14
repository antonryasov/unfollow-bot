"""Telegram-бот: отписка от аккаунтов, которые не подписаны в ответ.

Возможности:
  • вход в Instagram прямо из Telegram (логин/пароль, 2FA, challenge);
  • сбор списка «невзаимных» подписок;
  • настройка дневного лимита отписок и интервала между ними;
  • фоновый планировщик с уведомлениями о прогрессе;
  • белый список (от этих аккаунтов не отписываемся).

Запуск: python bot.py
"""
import asyncio
import hashlib
import json
import logging
import os
import random
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import db
from instagram_client import (
    ChallengeNeeded,
    FeedbackRequired,
    InstagramService,
    LoginFailed,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorNeeded,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

HELP_TEXT = (
    "🤖 Бот отписывается от тех, кто не подписан на вас в ответ.\n\n"
    "Как это работает:\n"
    "1. Войдите в свой Instagram (кнопка «Вход в Instagram»): по sessionid\n"
    "   из браузера — рекомендуется для Render/облака, или логин/пароль.\n"
    "2. Задайте дневной лимит и интервал в «Настройках».\n"
    "3. Нажмите «Запустить отписку» — бот начнёт отписываться\n"
    "   маленькими порциями и присылать отчёты.\n\n"
    "Команды:\n"
    "/start — меню\n"
    "/status — текущий статус и прогресс\n"
    "/run — запустить отписку\n"
    "/stop — остановить\n"
    "/login — вход в Instagram\n"
    "/settings — настройки\n"
    "/keep @ник — не отписываться от этого аккаунта\n\n"
    "⚠️ Рекомендуемые безопасные значения: до 50–100 отписок в день "
    "с интервалом 10–30 минут. Более агрессивные значения повышают риск "
    "временной блокировки действий в Instagram."
)


# ============================================================ вспомогательное

def is_owner(user_id: int) -> bool:
    if config.ALLOWED_TELEGRAM_ID:
        if user_id == config.ALLOWED_TELEGRAM_ID:
            # запоминаем владельца — по этому id шлются служебные уведомления
            db.set_setting("owner_id", user_id)
            return True
        return False
    owner = db.get_setting("owner_id")
    if not owner:
        db.set_setting("owner_id", user_id)  # первый, кто написал, становится владельцем
        return True
    return int(owner) == user_id


def owner_chat_id():
    """Куда слать служебные уведомления (результат входа, отчёты об отписках)."""
    owner = db.get_setting("owner_id")
    if owner:
        return int(owner)
    return config.ALLOWED_TELEGRAM_ID or None


def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if user is None or not is_owner(user.id):
            return
        return await func(update, context, *args, **kwargs)

    return wrapper


async def notify(context: ContextTypes.DEFAULT_TYPE, text: str):
    owner = owner_chat_id()
    if not owner:
        log.warning("Уведомление не отправлено (неизвестен владелец): %s", text)
        return
    try:
        await context.bot.send_message(owner, text)
    except TelegramError as e:
        log.warning("Не отправилось уведомление: %s", e)


def menu_kb():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔑 Вход в Instagram", callback_data="login")],
            [
                InlineKeyboardButton("📊 Статистика", callback_data="stats"),
                InlineKeyboardButton("⚙️ Настройки", callback_data="settings"),
            ],
            [
                InlineKeyboardButton("▶️ Запустить отписку", callback_data="run"),
                InlineKeyboardButton("⏸ Остановить", callback_data="stop"),
            ],
            [InlineKeyboardButton("🛡 Белый список", callback_data="wl")],
            [InlineKeyboardButton("❓ Помощь", callback_data="help")],
        ]
    )


def settings_text():
    limit = db.get_setting("daily_limit", "50")
    interval = db.get_setting("interval_min", "10")
    status = "▶️ отписка запущена" if db.get_setting("enabled") == "1" else "⏸ остановлена"
    return (
        "⚙️ Настройки\n\n"
        f"Дневной лимит: {limit} отписок/день\n"
        f"Интервал: {interval} мин между отписками\n"
        f"Статус: {status}\n\n"
        "⚠️ Не ставьте слишком большие значения — Instagram может "
        "временно заблокировать действия."
    )


def settings_kb():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Лимит {n}", callback_data=f"limit:{n}")
                for n in (25, 50, 100, 150)
            ],
            [InlineKeyboardButton("Свой лимит…", callback_data="limit:custom")],
            [
                InlineKeyboardButton(f"{n} мин", callback_data=f"interval:{n}")
                for n in (5, 10, 20, 30, 60)
            ],
            [InlineKeyboardButton("Свой интервал…", callback_data="interval:custom")],
            [InlineKeyboardButton("⬅️ В меню", callback_data="menu")],
        ]
    )


def wl_kb():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ Добавить", callback_data="wl:add"),
                InlineKeyboardButton("➖ Удалить", callback_data="wl:del"),
            ],
            [
                InlineKeyboardButton("🗑 Очистить список", callback_data="wl:clear"),
                InlineKeyboardButton("📋 Показать", callback_data="wl:list"),
            ],
            [InlineKeyboardButton("⬅️ В меню", callback_data="menu")],
        ]
    )


async def safe_answer(query):
    """Подтвердить нажатие кнопки, не падая при устаревшем запросе."""
    try:
        await query.answer()
    except TelegramError:
        pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Глобальный обработчик: любая ошибка обработчика попадает сюда."""
    err = context.error
    if isinstance(err, BadRequest) and "message is not modified" in str(err).lower():
        return  # повторное нажатие той же кнопки — не ошибка
    log.error("Ошибка обработчика: %s", err, exc_info=err)
    chat_id = None
    if isinstance(update, Update) and update.effective_chat:
        chat_id = update.effective_chat.id
    else:
        chat_id = owner_chat_id()
    if chat_id:
        try:
            await context.bot.send_message(
                chat_id,
                "⚠️ Произошла ошибка при обработке действия. Попробуйте ещё раз. "
                "Если повторяется — смотрите логи сервиса.",
            )
        except TelegramError:
            pass


def get_rt(context: ContextTypes.DEFAULT_TYPE):
    return context.bot_data["rt"]


class Runtime:
    """Рантайм-состояние: клиент Instagram и расписание следующей отписки."""

    def __init__(self):
        self.ig = InstagramService(config.SESSION_PATH)
        self.next_at = 0.0
        self.lock = asyncio.Lock()


# ================================================================== обработчики

@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.init()
    await update.message.reply_text(
        "👋 Привет! Я отпишусь от всех, кто не подписан на вас в ответ.\n\n"
        "Начните с кнопки «🔑 Вход в Instagram».",
        reply_markup=menu_kb(),
    )


@owner_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, reply_markup=menu_kb())


@owner_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(await build_status(get_rt(context)), reply_markup=menu_kb())


async def build_status(rt: Runtime) -> str:
    db.ensure_today()
    limit = db.get_setting("daily_limit", "50")
    interval = db.get_setting("interval_min", "10")
    done = int(db.get_setting("today_count", "0"))
    try:
        queue_left = len(json.loads(db.get_setting("queue", "[]")))
    except (ValueError, TypeError):
        queue_left = 0
    status = "▶️ запущена" if db.get_setting("enabled") == "1" else "⏸ остановлена"
    lines = [
        "📊 Статус",
        "",
        f"Instagram: {'вход выполнен (@' + str(rt.ig.username) + ')' if rt.ig.logged_in else 'не выполнен'}",
        f"Отписка: {status}",
        f"Сегодня: {done}/{limit}",
        f"Интервал: {interval} мин",
        f"В очереди: {queue_left}",
        f"Всего отписок за всё время: {db.log_count()}",
    ]
    if done >= int(limit):
        lines.append("✅ Дневной лимит достигнут — продолжу завтра.")
    return "\n".join(lines)


# -------------------------------------------------------------------- вход

@owner_only
async def ask_login(update: Update, context: ContextTypes.DEFAULT_TYPE, edit=False):
    rt = get_rt(context)
    pending = context.bot_data["pending"]
    if rt.ig.logged_in:
        text = f"✅ Вы уже вошли как @{rt.ig.username}.\nХотите сменить аккаунт?"
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔁 Сменить аккаунт", callback_data="login:reenter")],
                [InlineKeyboardButton("🚪 Выйти", callback_data="login:logout")],
                [InlineKeyboardButton("⬅️ В меню", callback_data="menu")],
            ]
        )
    else:
        creds = db.get_credentials()
        text = (
            "🔐 Вход в Instagram. Два способа:\n\n"
            "🍪 По sessionid — рекомендуется для Render/облака: обходит ограничения "
            "Instagram («версия устарела», проверки, 2FA), пароль не нужен.\n\n"
            "🔑 Логин и пароль — обычный вход с поддержкой 2FA.\n\n"
            "🔒 Данные хранятся только на вашем сервере. Сообщение с паролем или "
            "sessionid удаляется из чата автоматически."
        )
        rows = [
            [InlineKeyboardButton("🍪 Войти по sessionid", callback_data="login:session")],
            [InlineKeyboardButton("🔑 Логин и пароль", callback_data="login:password")],
        ]
        if creds:
            text += "\n\nНайдены сохранённые данные входа — можно просто повторить вход:"
            rows.insert(0, [InlineKeyboardButton("🔁 Повторить вход", callback_data="login:retry")])
        rows.append([InlineKeyboardButton("⬅️ В меню", callback_data="menu")])
        kb = InlineKeyboardMarkup(rows)
    if edit:
        await update.callback_query.edit_message_text(text, reply_markup=kb)
    else:
        await update.message.reply_text(text, reply_markup=kb)


async def try_login(context: ContextTypes.DEFAULT_TYPE, username, password, code=None):
    """Выполнить вход в отдельном потоке и разобрать исход."""
    rt = get_rt(context)
    pending = context.bot_data["pending"]
    try:
        await asyncio.wait_for(
            asyncio.to_thread(rt.ig.login, username, password, code),
            timeout=120,
        )
    except TwoFactorNeeded:
        pending["state"] = "2fa"
        pending["data"] = {"username": username, "password": password}
        await notify(
            context,
            "🔑 Instagram запросил код двухфакторной аутентификации.\n"
            "Отправьте мне код из SMS или приложения-аутентификатора.",
        )
        return
    except ChallengeNeeded:
        pending["state"] = "challenge"
        pending["data"] = {"username": username, "password": password}
        await notify(
            context,
            "🛡 Instagram запросил подтверждение входа.\n"
            "1. Откройте Instagram с телефона/почты и подтвердите вход.\n"
            "2. Затем нажмите «🔁 Повторить вход» в меню.",
        )
        return
    except LoginFailed as e:
        pending["state"] = None
        await notify(context, f"❌ Не удалось войти: {e}\nПроверьте логин/пароль и попробуйте снова.")
        return
    except asyncio.TimeoutError:
        pending["state"] = None
        await notify(
            context,
            "⚠️ Instagram не отвечает больше 2 минут — вход прерван.\n"
            "Попробуйте ещё раз позже (/login).",
        )
        return
    except Exception as e:  # noqa: BLE001 — любая другая ошибка должна быть видна
        pending["state"] = None
        await notify(
            context,
            f"⚠️ Непредвиденная ошибка входа: {type(e).__name__}: {e}\n"
            f"Попробуйте ещё раз (/login).",
        )
        return
    pending["state"] = None
    pending["data"] = {}
    db.set_credentials(username, password)
    await notify(context, f"✅ Вход выполнен: @{rt.ig.username}\nТеперь можно запускать отписку.")


async def try_login_sessionid(context: ContextTypes.DEFAULT_TYPE, sessionid):
    """Вход по sessionid из браузера — обходит гейт версии, не требует пароль."""
    rt = get_rt(context)
    pending = context.bot_data["pending"]
    try:
        await asyncio.wait_for(
            asyncio.to_thread(rt.ig.login_by_sessionid, sessionid), timeout=120
        )
    except asyncio.TimeoutError:
        pending["state"] = None
        await notify(context, "⚠️ Instagram не отвечает больше 2 минут — попробуйте позже.")
        return
    except LoginFailed as e:
        pending["state"] = None
        await notify(context, f"❌ {e}")
        return
    except Exception as e:  # noqa: BLE001
        pending["state"] = None
        await notify(context, f"⚠️ Непредвиденная ошибка: {type(e).__name__}: {e}")
        return
    pending["state"] = None
    pending["data"] = {}
    db.set_credentials(rt.ig.username or "", "")  # пароль не нужен — сессия сохранена
    await notify(
        context,
        f"✅ Вход по sessionid выполнен: @{rt.ig.username}\nТеперь можно запускать отписку.",
    )


# ------------------------------------------------------------------ статистика

@owner_only
async def cb_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    rt = get_rt(context)
    if not rt.ig.logged_in:
        await query.edit_message_text(
            "Сначала выполните вход в Instagram.", reply_markup=menu_kb()
        )
        return
    await query.edit_message_text("⏳ Загружаю статистику…")
    try:
        followers, following = await asyncio.to_thread(rt.ig.counts)
    except Exception as e:  # noqa: BLE001
        await query.edit_message_text(f"⚠️ Ошибка: {e}", reply_markup=menu_kb())
        return
    mutual = min(followers, following)
    text = (
        "📊 Статистика Instagram\n\n"
        f"Подписчиков: {followers}\n"
        f"Подписок: {following}\n"
        f"Не подписаны в ответ (примерно): {max(following - mutual, 0)}\n\n"
        + await build_status(rt)
    )
    await query.edit_message_text(text, reply_markup=menu_kb())


# ------------------------------------------------------------------ настройки

@owner_only
async def cb_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cb_set_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    value = query.data.split(":", 1)[1]
    if value == "custom":
        context.bot_data["pending"] = {"state": "custom_limit", "data": {}}
        await query.edit_message_text(
            "Введите дневной лимит отписок (число от 1 до 200):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="settings")]]
            ),
        )
        return
    db.set_setting("daily_limit", int(value))
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cb_set_interval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    value = query.data.split(":", 1)[1]
    if value == "custom":
        context.bot_data["pending"] = {"state": "custom_interval", "data": {}}
        await query.edit_message_text(
            "Введите интервал в минутах между отписками (от 1 до 1440):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="settings")]]
            ),
        )
        return
    db.set_setting("interval_min", float(value))
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


# ---------------------------------------------------------------- запуск/стоп

@owner_only
async def cb_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    rt = get_rt(context)
    if not rt.ig.logged_in:
        creds = db.get_credentials()
        if creds and rt.ig.restore(*creds):
            pass  # сессия восстановлена
        else:
            await query.edit_message_text(
                "Сначала выполните вход в Instagram.", reply_markup=menu_kb()
            )
            return
    await query.edit_message_text(
        "⏳ Собираю список тех, кто не подписан в ответ… Это может занять 1–2 минуты."
    )
    try:
        items = await asyncio.to_thread(rt.ig.non_followers)
    except LoginRequired:
        rt.ig.logged_in = False
        await query.edit_message_text(
            "⚠️ Сессия Instagram истекла. Выполните вход заново.", reply_markup=menu_kb()
        )
        return
    except Exception as e:  # noqa: BLE001
        await query.edit_message_text(f"⚠️ Ошибка: {e}", reply_markup=menu_kb())
        return
    wl = db.whitelist_pks()
    items = [i for i in items if i["pk"] not in wl]
    db.set_setting("queue", json.dumps(items))
    db.ensure_today()
    db.set_setting("enabled", "1")
    rt.next_at = time.time()  # первая отписка сразу
    limit = db.get_setting("daily_limit", "50")
    interval = db.get_setting("interval_min", "10")
    await query.edit_message_text(
        f"▶️ Запущено!\n\n"
        f"Не подписаны в ответ: {len(items)} аккаунтов\n"
        f"Лимит: {limit} отписок/день\n"
        f"Интервал: ~{interval} мин (±30%)\n\n"
        f"Бот будет присылать отчёт о каждой отписке.",
        reply_markup=menu_kb(),
    )


@owner_only
async def cb_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    db.set_setting("enabled", "0")
    await query.edit_message_text(
        "⏸ Отписка остановлена. Очередь сохранена — можно продолжить в любой момент.",
        reply_markup=menu_kb(),
    )


# -------------------------------------------------------------- белый список

@owner_only
async def cb_wl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    action = query.data.split(":", 1)[1] if ":" in query.data else "list"
    pending = context.bot_data["pending"]
    if action == "add":
        pending["state"] = "wl_add"
        await query.edit_message_text(
            "Отправьте @ник аккаунта, от которого НЕ отписываться:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="wl")]]
            ),
        )
    elif action == "del":
        pending["state"] = "wl_del"
        await query.edit_message_text(
            "Отправьте @ник, который нужно убрать из белого списка:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="wl")]]
            ),
        )
    elif action == "clear":
        db.whitelist_clear()
        await query.edit_message_text("🗑 Белый список очищен.", reply_markup=wl_kb())
    else:
        rows = db.whitelist_list()
        if rows:
            text = "🛡 Белый список (не отписываемся):\n\n" + "\n".join(
                f"@{u}" for _, u in rows
            )
        else:
            text = "🛡 Белый список пуст."
        await query.edit_message_text(text, reply_markup=wl_kb())


# ------------------------------------------------------------------ меню/помощь

@owner_only
async def cb_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    context.bot_data["pending"] = {"state": None, "data": {}}
    await query.edit_message_text("Главное меню:", reply_markup=menu_kb())


@owner_only
async def cb_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.edit_message_text(HELP_TEXT, reply_markup=menu_kb())


# ------------------------------------------------------------- текстовые вводы

@owner_only
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pending = context.bot_data["pending"]
    state = pending.get("state")
    text = (update.message.text or "").strip()

    if state == "login":
        if ":" in text:
            username, _, password = text.partition(":")
            try:
                await update.message.delete()
            except TelegramError:
                pass
            await update.message.reply_text("⏳ Выполняю вход… Это может занять до минуты — дождитесь результата.")
            await try_login(context, username.strip(), password)
        else:
            pending["state"] = "password"
            pending["data"] = {"username": text}
            await update.message.reply_text(
                "Теперь отправьте пароль от Instagram "
                "(сообщение можно удалить после отправки)."
            )
        return

    if state == "password":
        try:
            await update.message.delete()
        except TelegramError:
            pass
        username = pending["data"].get("username", "")
        await update.message.reply_text("⏳ Выполняю вход… Это может занять до минуты — дождитесь результата.")
        await try_login(context, username, text)
        return

    if state == "2fa":
        data = pending.get("data", {})
        await update.message.reply_text("⏳ Проверяю код…")
        await try_login(context, data.get("username", ""), data.get("password", ""), code=text)
        return

    if state == "sessionid":
        try:
            await update.message.delete()
        except TelegramError:
            pass
        await update.message.reply_text("⏳ Вхожу по sessionid… Это может занять до минуты.")
        await try_login_sessionid(context, text)
        return

    if state == "challenge":
        await update.message.reply_text(
            "Подтвердите вход в приложении Instagram, затем нажмите «🔁 Повторить вход»."
        )
        return

    if state == "custom_limit":
        try:
            value = int(text)
            if not 1 <= value <= 200:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите число от 1 до 200.")
            return
        pending["state"] = None
        db.set_setting("daily_limit", value)
        await update.message.reply_text(settings_text(), reply_markup=settings_kb())
        return

    if state == "custom_interval":
        try:
            value = float(text.replace(",", "."))
            if not 1 <= value <= 1440:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите число минут от 1 до 1440.")
            return
        pending["state"] = None
        db.set_setting("interval_min", value)
        await update.message.reply_text(settings_text(), reply_markup=settings_kb())
        return

    if state in ("wl_add", "wl_del"):
        rt = get_rt(context)
        if not rt.ig.logged_in:
            pending["state"] = None
            await update.message.reply_text("Сначала выполните вход в Instagram.")
            return
        try:
            pk = await asyncio.to_thread(rt.ig.pk_by_username, text)
        except Exception as e:  # noqa: BLE001
            await update.message.reply_text(f"⚠️ Не нашёл аккаунт: {e}")
            return
        if state == "wl_add":
            db.whitelist_add(pk, text.strip().lstrip("@"))
            await update.message.reply_text(f"✅ @{text.strip().lstrip('@')} в белом списке.")
        else:
            db.whitelist_remove(pk)
            await update.message.reply_text(f"✅ Убран из белого списка.")
        pending["state"] = None
        return

    await update.message.reply_text("Используйте меню или /help 🙂", reply_markup=menu_kb())


@owner_only
async def cb_generic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка кнопок login:retry / login:logout / login:reenter / run / stop."""
    query = update.callback_query
    await safe_answer(query)
    data = query.data
    rt = get_rt(context)
    if data == "login":
        await ask_login(update, context, edit=True)
    elif data == "login:password":
        context.bot_data["pending"] = {"state": "login", "data": {}}
        await query.edit_message_text(
            "🔑 Отправьте логин одним сообщением\n"
            "(или одним сообщением в формате логин:пароль).",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="login")]]
            ),
        )
    elif data == "login:session":
        context.bot_data["pending"] = {"state": "sessionid", "data": {}}
        await query.edit_message_text(
            "🍪 Вход по sessionid:\n\n"
            "1. Откройте instagram.com в браузере на компьютере (где вы залогинены).\n"
            "2. Нажмите F12 → вкладка Application → Cookies → https://www.instagram.com\n"
            "(в Firefox: F12 → Storage → Cookies).\n"
            "3. Найдите cookie «sessionid» и скопируйте её значение целиком.\n"
            "4. Отправьте его мне одним сообщением — сообщение будет удалено.\n\n"
            "Подробная инструкция — в README, раздел «Вход по sessionid».",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="login")]]
            ),
        )
    elif data == "login:retry":
        creds = db.get_credentials()
        if not creds:
            await query.edit_message_text("Сохранённых данных нет — войдите заново.",
                                          reply_markup=menu_kb())
            return
        await query.edit_message_text("⏳ Выполняю вход… Это может занять до минуты — дождитесь результата.")
        if creds[1]:
            await try_login(context, creds[0], creds[1])
        else:
            # сессия без пароля (вход по sessionid) — просто восстанавливаем её
            ok = await asyncio.to_thread(rt.ig.restore, creds[0], creds[1])
            if ok:
                await notify(context, f"✅ Сессия восстановлена: @{rt.ig.username}\nМожно запускать отписку.")
            else:
                await notify(context, "❌ Сессия устарела — войдите заново (sessionid или пароль).")
    elif data == "login:logout":
        rt.ig.logout()
        db.clear_credentials()
        await query.edit_message_text("🚪 Вы вышли из Instagram.", reply_markup=menu_kb())
    elif data == "login:reenter":
        db.clear_credentials()
        context.bot_data["pending"] = {"state": "login", "data": {}}
        await query.edit_message_text(
            "Отправьте логин нового аккаунта (или `логин:пароль` одним сообщением)."
        )
    elif data == "run":
        await cb_run(update, context)
    elif data == "stop":
        await cb_stop(update, context)
    elif data == "stats":
        await cb_stats(update, context)
    elif data == "settings":
        await cb_settings(update, context)
    elif data == "help":
        await cb_help(update, context)


@owner_only
async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ask_login(update, context)


@owner_only
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Используйте кнопку ▶️ «Запустить отписку» в меню (/start)."
    )


@owner_only
async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.set_setting("enabled", "0")
    await update.message.reply_text("⏸ Отписка остановлена.")


@owner_only
async def cmd_keep(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Использование: /keep @ник")
        return
    rt = get_rt(context)
    username = context.args[0].strip().lstrip("@")
    if not rt.ig.logged_in:
        await update.message.reply_text("Сначала выполните вход в Instagram (/login).")
        return
    try:
        pk = await asyncio.to_thread(rt.ig.pk_by_username, username)
    except Exception as e:  # noqa: BLE001
        await update.message.reply_text(f"⚠️ Не нашёл аккаунт: {e}")
        return
    db.whitelist_add(pk, username)
    await update.message.reply_text(f"✅ @{username} добавлен в белый список.")


# ============================================================== планировщик

async def scheduler_tick(application: Application):
    rt: Runtime = application.bot_data["rt"]
    if db.get_setting("enabled") != "1":
        return
    if time.time() < rt.next_at:
        return
    async with rt.lock:
        db.ensure_today()
        limit = int(db.get_setting("daily_limit", "50"))
        interval = float(db.get_setting("interval_min", "10"))
        done = int(db.get_setting("today_count", "0"))

        if done >= limit:
            if db.get_setting("notified_limit") != date.today().isoformat():
                db.set_setting("notified_limit", date.today().isoformat())
                await notify(
                    application,
                    f"✅ Дневной лимит ({limit}) достигнут. Продолжу завтра автоматически.",
                )
            rt.next_at = time.time() + 60 * 30  # проверим позже
            return

        try:
            queue = json.loads(db.get_setting("queue", "[]"))
        except (ValueError, TypeError):
            queue = []
        if not queue:
            await notify(application, "ℹ️ Очередь пуста — все «невзаимные» обработаны.")
            db.set_setting("enabled", "0")
            return

        item = queue.pop(0)
        if not rt.ig.logged_in:
            creds = db.get_credentials()
            if not (creds and rt.ig.restore(*creds)):
                db.set_setting("enabled", "0")
                await notify(application, "⚠️ Сессия Instagram истекла. Выполните /login и запустите снова.")
                return

        try:
            await asyncio.to_thread(rt.ig.unfollow, item["pk"])
        except PleaseWaitFewMinutes:
            rt.next_at = time.time() + 30 * 60
            queue.insert(0, item)
            db.set_setting("queue", json.dumps(queue))
            await notify(application, "⏸ Instagram просит подождать — пауза 30 минут.")
            return
        except (FeedbackRequired, LoginRequired) as e:
            db.set_setting("enabled", "0")
            await notify(
                application,
                f"⚠️ Instagram ограничил действия ({type(e).__name__}). Отписка остановлена.\n"
                f"Попробуйте позже и уменьшите лимит/увеличьте интервал.",
            )
            return
        except Exception as e:  # noqa: BLE001
            db.set_setting("enabled", "0")
            await notify(application, f"⚠️ Ошибка: {e}. Отписка остановлена.")
            return

        done += 1
        db.set_setting("today_count", done)
        db.set_setting("queue", json.dumps(queue))
        db.add_log(item["pk"], item["username"])
        jitter = interval * random.uniform(0.85, 1.35)
        rt.next_at = time.time() + jitter * 60
        await notify(
            application,
            f"👋 Отписался от @{item['username']}\n"
            f"Прогресс: {done}/{limit} сегодня, в очереди {len(queue)}.\n"
            f"Следующая отписка через ~{int(jitter)} мин.",
        )


async def scheduler_loop(application: Application):
    while True:
        try:
            await scheduler_tick(application)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка планировщика")
        await asyncio.sleep(20)


async def post_init(application: Application):
    application.bot_data["rt"] = Runtime()
    application.bot_data["pending"] = {"state": None, "data": {}}
    tasks = []
    creds = db.get_credentials()
    if creds:
        rt: Runtime = application.bot_data["rt"]

        async def _restore():
            try:
                ok = await asyncio.to_thread(rt.ig.restore, *creds)
                log.info("Восстановление сессии: %s", "успех" if ok else "неудача")
            except Exception:  # noqa: BLE001
                log.exception("Не удалось восстановить сессию")

        # не блокируем старт бота сетевым запросом
        tasks.append(asyncio.create_task(_restore()))
    tasks.append(asyncio.create_task(scheduler_loop(application)))
    application.bot_data["bg_tasks"] = tasks


async def post_shutdown(application: Application):
    for task in application.bot_data.get("bg_tasks", []):
        task.cancel()


# ============================================================ health-сервер

class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def run_health_server():
    try:
        server = HTTPServer(("0.0.0.0", config.PORT), _HealthHandler)
        log.info("Health-сервер на порту %s", config.PORT)
        server.serve_forever()
    except Exception:  # noqa: BLE001
        log.exception("Health-сервер не запустился")


def main():
    db.init()

    # Python 3.12+ / 3.14: asyncio.get_event_loop() больше не создаёт цикл
    # автоматически (PTB может зваться внутри него). Создаём и назначаем сами.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    builder = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
    )
    api_base = os.environ.get("TELEGRAM_API_BASE", "").strip()
    if api_base:  # например, локальный Bot API сервер (необязательно)
        builder = builder.base_url(api_base)
    app = builder.build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("keep", cmd_keep))

    app.add_handler(CallbackQueryHandler(cb_generic, pattern=r"^(login|login:|run|stop|stats|settings|help)"))
    app.add_handler(CallbackQueryHandler(cb_set_limit, pattern=r"^limit:"))
    app.add_handler(CallbackQueryHandler(cb_set_interval, pattern=r"^interval:"))
    app.add_handler(CallbackQueryHandler(cb_wl, pattern=r"^wl"))
    app.add_handler(CallbackQueryHandler(cb_menu, pattern=r"^menu$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    # Webhook-режим включается автоматически на Render (RENDER_EXTERNAL_URL)
    # или вручную через WEBHOOK_URL. Иначе — long polling.
    webhook_base = (
        os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")

    if webhook_base:
        url_path = config.BOT_TOKEN  # секретный путь — по нему Telegram шлёт обновления
        secret = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(
            config.BOT_TOKEN.encode()
        ).hexdigest()[:32]
        log.info("Бот запускается в webhook-режиме…")
        app.run_webhook(
            listen="0.0.0.0",
            port=config.PORT,
            url_path=url_path,
            webhook_url=f"{webhook_base}/{url_path}",
            secret_token=secret,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        threading.Thread(target=run_health_server, daemon=True).start()
        log.info("Бот запускается в polling-режиме…")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

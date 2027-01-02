import asyncio
import hmac
import json
import logging
import os
import re
import time
from collections import deque
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from html import escape as _html_escape
from html import unescape as _html_unescape
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    MessageEntity,
    ReplyParameters,
)
from aiogram.utils.text_decorations import html_decoration
from dotenv import load_dotenv

import db

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
START_PHOTO = os.getenv("START_PHOTO", "").strip()
DB_PATH = os.getenv("DB_PATH", "battles.db")
# file_id картинки-заглушки, которой подменяется скрытое (зацензуренное) фото в посте канала.
# Должен быть получен ЭТИМ ЖЕ ботом: отправь заглушку боту и возьми file_id из апдейта.
CENSORED_PHOTO_FILE_ID = os.getenv("CENSORED_PHOTO_FILE_ID", "").strip()
MAX_COMMENT = 200   # комментарий организатора к посту
MAX_REASON = 300    # причина скрытия фото

# Админ-панель (только просмотр). PIN задаётся ТОЛЬКО переменной окружения ADMIN_PIN: в коде, сообщениях
# и логах его нет. Пока ADMIN_PIN пуст, вход в панель отключён.
ADMIN_ID = int(os.getenv("ADMIN_ID", "5185173632"))
ADMIN_PIN = os.getenv("ADMIN_PIN", "").strip()
ADMIN_MAX_ATTEMPTS = int(os.getenv("ADMIN_MAX_ATTEMPTS", "3"))    # неверных кодов подряд до блокировки
ADMIN_LOCK_SECONDS = int(os.getenv("ADMIN_LOCK_SECONDS", "300"))  # длительность блокировки
ADMIN_SESSION_TTL = int(os.getenv("ADMIN_SESSION_TTL", "1200"))   # простой до автоматического выхода (20 мин)

# ID кастомных (премиум) эмодзи для кнопок. Пустое значение — кнопка без кастомного эмодзи.
EMOJI_JOIN_ID = os.getenv("EMOJI_JOIN_ID", "5427009714745517609").strip()
EMOJI_CREATE_ID = os.getenv("EMOJI_CREATE_ID", "5397916757333654639").strip()
EMOJI_PROFILE_ID = os.getenv("EMOJI_PROFILE_ID", "5373012449597335010").strip()
EMOJI_BATTLES_ID = os.getenv("EMOJI_BATTLES_ID", "5431721976769027887").strip()      # Мои фотобаттлы
EMOJI_CHANNELS_ID = os.getenv("EMOJI_CHANNELS_ID", "5469903029144657419").strip()    # Мои каналы
EMOJI_TZ_ID = os.getenv("EMOJI_TZ_ID", "5017179932451668652").strip()                # Пояс
EMOJI_MOD_ID = os.getenv("EMOJI_MOD_ID", "5251203410396458957").strip()              # Модерация
EMOJI_GBL_ID = os.getenv("EMOJI_GBL_ID", "5240241223632954241").strip()              # Глобальный ЧС
EMOJI_BL_ID = os.getenv("EMOJI_BL_ID", "5888553613407559045").strip()                # Чёрный список

# Единый реестр: ключ -> (custom_emoji_id, обычный эмодзи-фолбэк). И кнопки (pbtn), и тексты (te)
# берут эмодзи отсюда, поэтому один и тот же пункт выглядит одинаково на всех экранах.
PREMIUM = {
    "join": (EMOJI_JOIN_ID, "🎁"),
    "create": (EMOJI_CREATE_ID, "➕"),
    "profile": (EMOJI_PROFILE_ID, "👤"),
    "battles": (EMOJI_BATTLES_ID, "📂"),
    "channels": (EMOJI_CHANNELS_ID, "📢"),
    "tz": (EMOJI_TZ_ID, "🕒"),
    "mod": (EMOJI_MOD_ID, "🛡"),
    "gbl": (EMOJI_GBL_ID, "🚷"),
    "blacklist": (EMOJI_BL_ID, "📋"),
}
ICON_FALLBACK = {emoji_id: fallback for emoji_id, fallback in PREMIUM.values() if emoji_id}


def _chat_ref(value: str | None) -> int | str | None:
    value = (value or "").strip()
    if not value:
        return None
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value if value.startswith("@") else f"@{value}"


# Общий канал-фолбэк для баттлов, у которых свой канал не привязан
CHANNEL_ID = _chat_ref(os.getenv("CHANNEL_ID"))

# Поддерживает ли установленная версия aiogram поле icon_custom_emoji_id
HAS_ICON = "icon_custom_emoji_id" in InlineKeyboardButton.model_fields
_custom_ok = HAS_ICON and any(emoji_id for emoji_id, _ in PREMIUM.values())
_custom_logged = False
_tg_emoji_ok = True  # снимается, если Telegram отклонил <tg-emoji> в тексте
_style_ok = True   # снимается, если Telegram отклонил style у кнопок
HAS_STYLE = "style" in InlineKeyboardButton.model_fields

PAGE_SIZE = 25      # участников на странице
LIST_LIMIT = 30     # баттлов в списке «Мои фотобаттлы»
MAX_TITLE = 50      # заголовок баттла
MAX_DESC = 1000     # описание баттла
MAX_TEMPLATE = 500  # свой шаблон анкеты
CAPTION_LIMIT = 1024    # лимит подписи к фото в Telegram
MESSAGE_LIMIT = 4096    # лимит обычного сообщения
DEADLINE_CHECK_SECONDS = 30  # как часто фоновая задача ищет просроченные баттлы
TOTAL_STEPS = 7              # шагов в создании баттла

# Часовые пояса (в профиле переключаются по кругу); оба без перехода на летнее время
TZ_OPTIONS = {"Asia/Bishkek": "Бишкек (UTC+6)", "Europe/Moscow": "МСК (UTC+3)"}
DEFAULT_TZ = "Asia/Bishkek"
_FALLBACK_OFFSETS = {"Asia/Bishkek": 6, "Europe/Moscow": 3}   # если в системе нет tzdata

# Статусы баттла
STATUS_LABELS = {
    "active": "🟢 Приём открыт",
    "finished": "🏁 Завершён",
    "cancelled": "🚫 Отменён",
    "deleted": "🗑 Удалён",
}
STATUS_ICONS = {"active": "🟢", "finished": "🏁", "cancelled": "🚫", "deleted": "🗑"}
STATUS_PROBLEMS = {
    "finished": "🏁 Баттл завершён — приём заявок закрыт.",
    "cancelled": "🚫 Баттл отменён организатором.",
    "deleted": "🗑 Баттл удалён организатором.",
}

# Стили кнопки «Принять участие» (Bot API 9.4+): ключ -> (подпись, значение style)
STYLES = {
    "default": ("⚪ Обычная", None),
    "primary": ("🔵 Синяя", "primary"),
    "success": ("🟢 Зелёная", "success"),
    "danger": ("🔴 Красная", "danger"),
}

BOT_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="create", description="Создать фотобаттл"),
    BotCommand(command="battles", description="Мои фотобаттлы"),
    BotCommand(command="my_channels", description="Мои каналы"),
    BotCommand(command="profile", description="Профиль и настройки"),
    BotCommand(command="help", description="Как это работает"),
    BotCommand(command="cancel", description="Отменить текущее действие"),
]
HELP_TEXT = (
    "ℹ️ Как это работает\n\n"
    "• Организатор создаёт фотобаттл: заголовок, описание, время завершения, канал и шаблон анкеты.\n"
    "• Участник открывает ссылку баттла (или вводит его код), присылает фото и проверяет анкету перед отправкой.\n"
    "• Анкета уходит организатору, а при привязанном канале — ещё и в канал. "
    "Если включена модерация, организатор сначала одобряет заявку.\n"
    "• По таймеру баттл завершается сам, об этом бот пишет в канал.\n\n"
    "Команды:\n"
    "/start — главное меню\n"
    "/create — создать фотобаттл\n"
    "/battles — мои фотобаттлы\n"
    "/my_channels — мои каналы\n"
    "/profile — профиль и настройки (часовой пояс, модерация)\n"
    "/cancel — отменить текущее действие"
)

# Стандартный шаблон анкеты (без премиум-эмодзи). 2-я строка сдвинута пробелами.
DEFAULT_TEMPLATE = (
    "🔱 Участник №{num} 🔱\n"
    "        ({username})\n"
    "\n"
    "1\u2b50\ufe0f➜ 2 реакции 💰\n"
    "\n"
    "1₽/1с ➜ 2 реакции 💰"
)

STATUS_OK = "Опубликовано в канал ✅"
STATUS_FAIL = "Не опубликовано в канал ❌"
STATUS_PENDING = "На модерации ⏳"
STATUS_APPROVED = "Одобрено ✅"
STATUS_REJECTED = "Отклонено ❌"
STATUS_BLACKLIST = "⚠️ Участник в вашем глобальном ЧС"
FINISHED_TEXT = "Баттл завершён. Приём заявок закрыт, итоги рассмотрит администрация."

router = Router()
_creating: set[int] = set()     # защита от двойного клика при создании баттла
_announcing: set[int] = set()   # защита от двойной публикации анонса

WELCOME = "👋 Привет! Это бот для фотобаттлов.\n\nВыбери действие:"
CHANNEL_HELP = (
    "📢 Привязка канала\n\n"
    "1. Добавь бота в канал администратором с правом публикации сообщений.\n"
    "2. Пришли сюда @username канала, ссылку t.me/... или перешли любой пост из канала.\n\n"
    "Отмена — /cancel"
)
CUSTOM_TEMPLATE_HELP = (
    "✍️ Свой шаблон анкеты\n\n"
    "Пришли текст подписи так, как она должна выглядеть под фото. Можно использовать:\n"
    "• {num} или №1 — номер участника\n"
    "• {username} или @юзер — юз участника\n\n"
    "Скобки [ ] ( ) { } вокруг юза я уберу сам.\n\n"
    "Пример:\n"
    "🔥 Участник №1 🔥\n"
    "@юзер\n"
    "\n"
    "1⭐️➜ 2 реакции 💰\n\n"
    f"До {MAX_TEMPLATE} символов. Отмена — /cancel"
)


class Flow(StatesGroup):
    code = State()            # ждём ID/код/ссылку баттла
    photo = State()           # ждём фото участника (в data лежит battle_id)
    confirm = State()         # участник смотрит предпросмотр анкеты (в data: battle_id, photo_id)
    title = State()           # создание, шаг 1: заголовок
    desc = State()            # создание, шаг 2: описание
    deadline = State()        # создание, шаг 3: время завершения
    place = State()           # создание, шаг 4: «Где публиковать?»
    tpl = State()             # создание, шаг 5: выбор шаблона
    tpl_text = State()        # создание: ждём текст своего шаблона
    style = State()           # создание, шаг 6: цвет кнопки
    channel = State()         # ждём канал (в data: mode = create|battle|list)
    announce_photo = State()  # ждём фото для анонса (в data лежит battle_id)
    edit_title = State()      # правка заголовка (в data лежит battle_id)
    edit_desc = State()       # правка описания
    edit_tpl = State()        # правка шаблона (свой текст)
    edit_deadline = State()   # правка дедлайна
    ban_reason = State()      # бан участника (в data: battle_id, user_id, ban_reason, ban_global)
    replace_cfg = State()     # создание, шаг 7: замена фото (да/нет, затем одобрение)
    replace_photo = State()   # участник присылает новое фото для замены (в data: battle_id)
    censor_reason = State()   # организатор скрывает фото: ждём причину (в data: battle_id, user_id)
    admin_comment = State()   # организатор пишет комментарий к посту (в data: battle_id, user_id)
    admin_pin = State()       # админ-панель: ждём код доступа


# ───────────────────────── тексты кнопок ─────────────────────────

_JUNK = re.compile("[\u200b-\u200f\u202a-\u202e\u2060\ufeff\x00-\x1f\x7f]")


def clean_btn_text(text: str) -> str:
    """Схлопывает пробелы/переводы строк и убирает невидимый мусор (variation selector не трогаем)."""
    text = re.sub(r"\s+", " ", text or "")
    return _JUNK.sub("", text).strip()


def short(text: str, n: int = 32) -> str:
    text = clean_btn_text(text)
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def btn(text: str, style: str | None = None, **kw) -> InlineKeyboardButton:
    """style: primary | success | danger (Bot API 9.4+). Новые aiogram принимают поле напрямую, в старых
    оно уходит как extra-поле модели. Если Telegram откажет — StyleFallbackMiddleware повторит запрос
    без style и выключит его (_style_ok), дальше кнопки строятся обычными."""
    if style and _style_ok:
        kw["style"] = style
    return InlineKeyboardButton(text=clean_btn_text(text), **kw)


def pbtn(text: str, key: str, style: str | None = None, **kw) -> InlineKeyboardButton:
    """Кнопка с премиум-эмодзи из реестра PREMIUM (text — БЕЗ эмодзи). Если кастомные эмодзи недоступны
    (старый aiogram / отключены после отказа Telegram) — обычный эмодзи-фолбэк в тексте кнопки.
    Цвет (style) работает как у btn()."""
    emoji_id, fallback = PREMIUM[key]
    if style and _style_ok:
        kw["style"] = style
    if emoji_id and HAS_ICON and _custom_ok:
        return InlineKeyboardButton(text=clean_btn_text(text), icon_custom_emoji_id=emoji_id, **kw)
    return InlineKeyboardButton(text=clean_btn_text(f"{fallback} {text}"), **kw)


async def answer_html(target: Message, text: str, kb: InlineKeyboardMarkup | None = None):
    """Новое сообщение с HTML (премиум-эмодзи в тексте) и откатом на упрощённый вид при отказе Telegram."""
    return await try_html(lambda t, pm: target.answer(t, reply_markup=kb, parse_mode=pm), text)


def te(key: str) -> str:
    """HTML-эмодзи для ТЕКСТОВ (личка/группы): <tg-emoji> с обычным эмодзи внутри как фолбэк.
    Для подписей к фото и постов каналов не использовать — там кастомные эмодзи у бота недоступны."""
    emoji_id, fallback = PREMIUM[key]
    if emoji_id and _tg_emoji_ok:
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'
    return fallback


def mk_btn(text: str, fallback_emoji: str, emoji_id: str, custom: bool, style: str | None = None,
           **kw) -> InlineKeyboardButton:
    """Кнопка с кастомным эмодзи (без обычного в тексте) или обычная с fallback-эмодзи; style — опционально."""
    text = clean_btn_text(text)
    if style and _style_ok:
        kw["style"] = style
    if custom and HAS_ICON and emoji_id:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=emoji_id, **kw)
    return InlineKeyboardButton(text=f"{fallback_emoji} {text}", **kw)


def menu_kb(custom: bool, styled: bool = False) -> InlineKeyboardMarkup:
    primary = "primary" if styled else None  # основные целевые действия — акцентные
    return InlineKeyboardMarkup(inline_keyboard=[
        [mk_btn("Принять участие", "🎁", EMOJI_JOIN_ID, custom, style=primary, callback_data="menu:fill")],
        [mk_btn("Создать фотобаттл", "➕", EMOJI_CREATE_ID, custom, style=primary, callback_data="menu:create")],
        [mk_btn("Профиль", "👤", EMOJI_PROFILE_ID, custom, callback_data="menu:profile")],
    ])


def style_value(key: str | None) -> str | None:
    """Ключ стиля из БД -> значение поля style (None — обычная кнопка)."""
    return STYLES.get(key or "default", STYLES["default"])[1]


def join_kb(battle_id: int, custom: bool, style: str | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [mk_btn("Принять участие", "🎁", EMOJI_JOIN_ID, custom, style=style, callback_data=f"fill:{battle_id}")],
    ])


def style_kb(prefix: str, back_cb: str, styled: bool) -> InlineKeyboardMarkup:
    """Выбор цвета кнопки: каждая кнопка окрашена в свой цвет (если styled). prefix: 'stl:' или 'ess:<id>:'."""
    rows = [[btn(label, style=(value if styled else None), callback_data=f"{prefix}{key}")]
            for key, (label, value) in STYLES.items()]
    rows.append([btn("⬅️ Назад", callback_data=back_cb)])
    rows.append([btn("Отмена / В меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kb_debug(kb: InlineKeyboardMarkup | None):
    if kb is None:
        return "—"
    return [(b.text, getattr(b, "icon_custom_emoji_id", None), getattr(b, "style", None))
            for row in kb.inline_keyboard for b in row]


def check_buttons() -> None:
    """Стартовая самопроверка текстов кнопок меню: пустые, невидимый мусор, дубль эмодзи."""
    problems = 0
    for custom in (True, False):
        for row in menu_kb(custom).inline_keyboard:
            for b in row:
                issues = []
                if not b.text:
                    issues.append("пустой текст")
                if b.text != clean_btn_text(b.text):
                    issues.append("лишние пробелы/невидимые символы")
                if getattr(b, "icon_custom_emoji_id", None) and not b.text[:1].isalpha():
                    issues.append("текст с кастомным эмодзи начинается не с буквы (дубль эмодзи?)")
                if issues:
                    problems += 1
                    logging.warning("Кнопка %r (custom=%s): %s", b.text, custom, "; ".join(issues))
    logging.info("Проверка текстов кнопок меню: %s", "проблем нет" if not problems else f"проблем: {problems}")


async def send_with_emoji_fallback(build_kb, send, has_style: bool = False):
    """build_kb(custom, styled) -> клавиатура, send(kb) -> корутина отправки.
    Порядок попыток: кастомные эмодзи (+style) -> только style -> обычные кнопки. При каждой ошибке
    причина логируется, меню не падает. Если Telegram отверг клавиатуру, а упрощённая прошла —
    соответствующая возможность отключается до перезапуска."""
    global _custom_ok, _style_ok, _custom_logged
    attempts = []
    if _custom_ok:
        attempts.append((True, has_style and _style_ok))
    if has_style and _style_ok:
        attempts.append((False, True))
    attempts.append((False, False))
    failed: list[tuple[bool, bool]] = []
    for i, (custom, styled) in enumerate(attempts):
        kb = None
        try:
            kb = build_kb(custom, styled)
            result = await send(kb)
        except (TelegramAPIError, ValueError, TypeError) as e:
            if i == len(attempts) - 1:
                raise
            logging.warning(
                "Кнопки (custom_emoji=%s, style=%s) отклонены: %s: %s | кнопки: %s",
                custom, styled, type(e).__name__, getattr(e, "message", None) or e, _kb_debug(kb),
            )
            if isinstance(e, TelegramBadRequest):
                failed.append((custom, styled))
            continue
        if (False, True) in failed:
            _style_ok = False
            logging.warning("style у кнопок отключён до перезапуска бота — Telegram его отклоняет")
        if (True, False) in failed or ((True, True) in failed and (custom, styled) == (False, True)):
            _custom_ok = False
            logging.warning("Кастомные эмодзи отключены до перезапуска бота, меню идёт с обычными эмодзи")
        if custom and not _custom_logged:
            _custom_logged = True
            logging.info("Кнопки с кастомными эмодзи успешно отправлены: %s", _kb_debug(kb))
        return result


async def call_with_style_fallback(has_style: bool, call):
    """call(styled: bool) -> корутина. Пробует кнопку со style, при ошибке Telegram — без style."""
    global _style_ok
    if has_style and _style_ok:
        try:
            return await call(True)
        except (TelegramBadRequest, ValueError, TypeError) as e:
            if isinstance(e, TelegramBadRequest) and "not modified" in str(e).lower():
                raise
            logging.warning("Кнопка со style отклонена (%s) — повторяю без style", e)
            result = await call(False)
            if isinstance(e, TelegramBadRequest):
                _style_ok = False
                logging.warning("style у кнопок отключён до перезапуска бота")
            return result
    return await call(False)


def _markup_has_style(markup) -> bool:
    return isinstance(markup, InlineKeyboardMarkup) and any(
        getattr(b, "style", None) for row in markup.inline_keyboard for b in row)


def _markup_has_icon(markup) -> bool:
    return isinstance(markup, InlineKeyboardMarkup) and any(
        getattr(b, "icon_custom_emoji_id", None) for row in markup.inline_keyboard for b in row)


def strip_styles(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Копия клавиатуры без style у кнопок."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [b.model_copy(update={"style": None}) if getattr(b, "style", None) else b for b in row]
        for row in markup.inline_keyboard
    ])


def strip_icons(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Копия клавиатуры без кастомных эмодзи: вместо иконки в начало текста возвращается обычный эмодзи."""
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for b in row:
            icon = getattr(b, "icon_custom_emoji_id", None)
            if icon:
                fallback = ICON_FALLBACK.get(str(icon), "")
                b = b.model_copy(update={"icon_custom_emoji_id": None, "text": f"{fallback} {b.text}".strip()})
            new_row.append(b)
        rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


class StyleFallbackMiddleware(BaseRequestMiddleware):
    """Страховка цветных кнопок и кастомных эмодзи на кнопках для ВСЕХ запросов бота. Если Bot API
    отклонил клавиатуру, запрос повторяется: сначала без кастомных эмодзи (вместо них обычный эмодзи
    в тексте), затем совсем без style. Что именно не принимается, запоминается до перезапуска —
    дальше кнопки строятся сразу в упрощённом виде. Ни одно сообщение бота не падает из-за этого."""

    async def __call__(self, make_request, bot, method):
        global _style_ok, _custom_ok
        original = getattr(method, "reply_markup", None)
        markup = original
        has_style, has_icon = _markup_has_style(markup), _markup_has_icon(markup)
        if not (has_style or has_icon):
            return await make_request(bot, method)
        if has_icon and not _custom_ok:  # уже знаем, что не поддерживается — упрощаем сразу
            markup, has_icon = strip_icons(markup), False
        if has_style and not _style_ok:
            markup, has_style = strip_styles(markup), False
        variants = [("full", markup)]
        if has_icon:
            variants.append(("no_icon", strip_icons(markup)))
        if has_style:
            variants.append(("plain", strip_styles(strip_icons(markup))))
        last_error = None
        for label, variant in variants:
            current = method if variant is original else method.model_copy(update={"reply_markup": variant})
            try:
                result = await make_request(bot, current)
            except TelegramBadRequest as e:
                if "not modified" in str(e).lower():
                    raise
                logging.warning("Клавиатура (%s) отклонена: %s", label, e)
                last_error = e
                continue
            if label == "no_icon":
                _custom_ok = False
                logging.warning("Кастомные эмодзи на кнопках отключены до перезапуска — Telegram их отклоняет")
            elif label == "plain":
                _style_ok = False
                logging.warning("style у кнопок отключён до перезапуска — Telegram его отклоняет")
            return result
        raise last_error


# ───────────────────────── текст: HTML, лимиты, шаблоны ─────────────────────────

def esc(text: str | None) -> str:
    return _html_escape(text or "", quote=False)


def u16len(text: str) -> int:
    """Длина в UTF-16 code units — так Telegram считает лимиты текста/подписей (эмодзи = 2)."""
    return len(text.encode("utf-16-le")) // 2


def fit(text: str, limit: int) -> str:
    """Обрезает текст до limit (в UTF-16 единицах), добавляя «…»."""
    if u16len(text) <= limit:
        return text
    out, n = [], 0
    for ch in text:
        w = 2 if ord(ch) > 0xFFFF else 1
        if n + w > limit - 1:
            break
        out.append(ch)
        n += w
    return "".join(out).rstrip() + "…"


def render_template(tpl: str, num: int, label: str, html: bool = False) -> str:
    """Подставляет {num} и {username}. Остальные фигурные скобки остаются как есть."""
    out = []
    for part in re.split(r"(\{num\}|\{username\})", tpl):
        if part == "{num}":
            out.append(str(num))
        elif part == "{username}":
            out.append(esc(label) if html else label)
        else:
            out.append(esc(part) if html else part)
    return "".join(out)


_U, _N = "\ue000", "\ue001"   # временные маркеры юза и номера
_USER_RE = re.compile(
    r"\{\s*(?:username|user|юзернейм|юзер|юз)\s*\}"
    r"|@(?:username|user|юзернейм|юзер|юз)(?!\w)"
    r"|(?<!\w)(?:юзернейм|юзер|юз)(?!\w)",
    re.I,
)
_NUM_RE = re.compile(r"\{\s*(?:num|number|номер)\s*\}|№\s*1(?!\d)", re.I)
_PAIR_RE = re.compile(r"[\[(\{][ \t]*" + _U + r"[ \t]*[\])\}]")


def normalize_template(raw: str) -> tuple[str | None, str | None, bool]:
    """Приводит свой шаблон к каноничному виду с {num} и {username}.
    Возвращает (шаблон, ошибка, были_убраны_скобки)."""
    t = (raw or "").replace(_U, "").replace(_N, "").replace("\r", "").strip("\n")
    if not t.strip():
        return None, "Шаблон пустой. Пришли текст подписи.", False
    t = _USER_RE.sub(_U, t)
    t = _NUM_RE.sub(lambda m: ("№" if m.group(0).startswith("№") else "") + _N, t)
    cleaned = False
    while True:  # убираем парные скобки вплотную к юзу: (юз), [юз], {юз}, [(юз)] ...
        new = _PAIR_RE.sub(_U, t)
        if new == t:
            break
        t, cleaned = new, True
    t = t.replace(_U, "{username}").replace(_N, "{num}")
    if "{username}" not in t and "{num}" not in t:
        return None, (
            "В шаблоне нет ни номера, ни юза. Добавь {num} (или №1) и/или {username} (или @юзер)."
        ), False
    if len(t) > MAX_TEMPLATE:
        return None, f"Слишком длинно: {len(t)} из {MAX_TEMPLATE} символов. Сократи шаблон.", False
    return t, None, cleaned


# ───────────── форматированный текст (описание с entities) ─────────────

def entities_to_json(entities) -> str | None:
    """Список MessageEntity -> JSON для хранения в БД (offset/length в UTF-16, как отдаёт Telegram)."""
    if not entities:
        return None
    return json.dumps([e.model_dump(mode="json", exclude_none=True) for e in entities], ensure_ascii=False)


def entities_from_json(raw) -> list[MessageEntity]:
    if not raw:
        return []
    try:
        return [MessageEntity.model_validate(d) for d in json.loads(raw)]
    except (ValueError, TypeError):
        logging.warning("Не удалось разобрать description_entities — описание покажу без форматирования")
        return []


def u16_slice(text: str, start: int, end: int) -> str:
    """Срез строки по UTF-16 единицам (так считает Telegram). Обрезанная половина эмодзи отбрасывается."""
    return text.encode("utf-16-le")[2 * start: 2 * end].decode("utf-16-le", errors="ignore")


def sub_entities(entities: list[MessageEntity], start: int, end: int) -> list[MessageEntity]:
    """Entities для фрагмента [start, end) исходного текста: сдвиг и обрезка по границам."""
    out = []
    for e in entities:
        s_, t_ = max(e.offset, start), min(e.offset + e.length, end)
        if t_ <= s_:
            continue
        if e.type == "custom_emoji" and (s_ != e.offset or t_ != e.offset + e.length):
            continue  # половинку кастомного эмодзи не оставляем
        out.append(e.model_copy(update={"offset": s_ - start, "length": t_ - s_}))
    return out


def strip_rich(text: str, entities: list[MessageEntity]) -> tuple[str, list[MessageEntity]]:
    """strip() с пересчётом entities (иначе после обрезки пробелов форматирование съедет)."""
    stripped = (text or "").strip()
    if not stripped:
        return "", []
    start = u16len(text[: len(text) - len(text.lstrip())])
    return stripped, sub_entities(entities or [], start, start + u16len(stripped))


def rich_html(text: str, entities: list[MessageEntity], limit: int | None = None) -> tuple[str, bool]:
    """Текст + entities -> HTML. limit — максимум видимых символов (UTF-16), лишнее обрезается с «…»
    так, что теги не ломаются. Без entities текст просто экранируется. Возвращает (html, обрезано)."""
    if not text:
        return "", False
    truncated = False
    if limit is not None and u16len(text) > limit:
        truncated = True
        text = u16_slice(text, 0, max(limit - 1, 0)).rstrip()
        entities = sub_entities(entities, 0, u16len(text))
    body = html_decoration.unparse(text, entities) if entities else esc(text)
    return body + ("…" if truncated else ""), truncated


def battle_desc(b) -> tuple[str, list[MessageEntity]]:
    """Описание баттла из строки БД: (простой текст, entities). Старые описания — без entities."""
    text = b["description"] or ""
    try:
        raw = b["description_entities"]
    except (KeyError, IndexError):
        raw = None
    ents = entities_from_json(raw)
    return (text if ents else text.strip()), ents


def intro_html(title: str, desc: str | None, ents: list[MessageEntity]) -> str:
    """Что видит участник при входе: заголовок + описание."""
    text = f"🎁 <b>{esc(title)}</b>"
    if desc:
        text += "\n\n" + rich_html(desc, ents)[0]
    return text


_CE_RE = re.compile(r'<tg-emoji emoji-id="[^"]*">(.*?)</tg-emoji>', re.S)
_MARKUP_ERR_HINTS = ("parse entities", "entities", "entity", "emoji")


def strip_custom_emoji(html_text: str) -> str:
    return _CE_RE.sub(r"\1", html_text)


def html_to_plain(html_text: str) -> str:
    return _html_unescape(re.sub(r"<[^>]+>", "", html_text))


async def try_html(send, html_text: str):
    """send(text, parse_mode) -> awaitable. Сначала HTML; если Telegram отклонил разметку или
    кастомные эмодзи — HTML без кастомных эмодзи (обычный эмодзи внутри <tg-emoji> остаётся),
    затем простой текст. Прочие ошибки пробрасываются."""
    global _tg_emoji_ok
    attempts = [(html_text, "HTML")]
    no_emoji = strip_custom_emoji(html_text)
    if no_emoji != html_text:
        attempts.append((no_emoji, "HTML"))
    attempts.append((html_to_plain(html_text), None))
    last = None
    for index, (text, parse_mode) in enumerate(attempts):
        try:
            result = await send(text, parse_mode)
        except TelegramBadRequest as e:
            if not any(h in str(e).lower() for h in _MARKUP_ERR_HINTS):
                raise
            logging.warning("Telegram отклонил разметку (%s), пробую упрощённый вариант", e)
            last = e
            continue
        if index == 1 and no_emoji != html_text and parse_mode == "HTML" and _tg_emoji_ok:
            _tg_emoji_ok = False  # тот же текст без <tg-emoji> прошёл — значит, мешали именно они
            logging.warning("<tg-emoji> в текстах отключены до перезапуска — Telegram их отклоняет")
        return result
    raise last


def announce_text(battle, with_photo: bool) -> tuple[str, bool]:
    """HTML-текст анонса: заголовок + описание с форматированием. Для фото-поста учитывает лимит
    подписи 1024 (UTF-16, считаются только видимые символы). Возвращает (html, описание_сокращено)."""
    title = battle["title"]
    head = f"<b>{esc(title)}</b>"
    desc, ents = battle_desc(battle)
    if not desc:
        return head, False
    limit = CAPTION_LIMIT if with_photo else MESSAGE_LIMIT
    room = limit - u16len(title) - 2
    if room < 2:
        return head, True
    html, truncated = rich_html(desc, ents, limit=room)
    return f"{head}\n\n{html}", truncated

# ───────────── время, часовые пояса, дедлайн ─────────────

@lru_cache(maxsize=8)
def get_zone(name: str):
    try:
        return ZoneInfo(name)
    except Exception:  # нет базы tzdata в системе — оба наших пояса без DST, подойдёт фиксированный сдвиг
        logging.warning("ZoneInfo(%s) недоступен (нет tzdata?) — использую фиксированный сдвиг", name)
        return timezone(timedelta(hours=_FALLBACK_OFFSETS.get(name, 6)))


def tz_label(name: str | None) -> str:
    return TZ_OPTIONS.get(name or DEFAULT_TZ, name or DEFAULT_TZ)


def fmt_dt(ts: int, tzname: str | None) -> str:
    dt = datetime.fromtimestamp(ts, get_zone(tzname or DEFAULT_TZ))
    return f"{dt:%d.%m.%Y %H:%M} ({tz_label(tzname)})"


async def user_tz(user_id: int) -> str:
    row = await db.get_user(user_id)
    return (row["tz"] if row else None) or DEFAULT_TZ


_REL_RE = re.compile(r"^(?:через\s*|\+\s*)(\d+)\s*(минут\w*|мин\w*|м|часов|часа|час|ч|h|дней|дня|день|дн|д|d)(?!\w)")


def parse_deadline(text: str, tzname: str, now: datetime | None = None) -> tuple[int | None, str | None]:
    """Разбирает время завершения в часовом поясе tzname. Возвращает (unix-время UTC, None) или (None, ошибка).
    Форматы: 18:30 · завтра 20:00 · 25.12 18:00 · 25.12.2026 18:00 · 2026-12-25 18:00 · через 3 часа · +45 мин."""
    zone = get_zone(tzname)
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(zone)
    t = " ".join((text or "").strip().lower().split())
    hint = ("Примеры: 25.12 18:00 · завтра 20:00 · через 3 часа · 18:30.\n"
            f"Время — по поясу: {tz_label(tzname)}.")
    target = None
    try:
        m = _REL_RE.match(t)
        if m:
            n, unit = int(m.group(1)), m.group(2)[0]
            if unit == "м":
                target = local_now + timedelta(minutes=n)
            elif unit in ("ч", "h"):
                target = local_now + timedelta(hours=n)
            else:
                target = local_now + timedelta(days=n)
        else:
            mt = re.search(r"(\d{1,2}):(\d{2})$", t)
            if not mt:
                return None, "Не понял время. " + hint
            hh, mm = int(mt.group(1)), int(mt.group(2))
            date_part = t[: mt.start()].strip()
            base = local_now.date()
            year_given = True
            if date_part in ("", "сегодня"):
                day = base
            elif date_part == "завтра":
                day = base + timedelta(days=1)
            elif date_part == "послезавтра":
                day = base + timedelta(days=2)
            elif re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", date_part):
                y, mo, d = (int(x) for x in date_part.split("-"))
                day = base.replace(year=y, month=mo, day=d)
            else:
                md = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", date_part)
                if not md:
                    return None, "Не понял дату. " + hint
                d, mo = int(md.group(1)), int(md.group(2))
                year_given = bool(md.group(3))
                y = int(md.group(3)) if year_given else base.year
                if year_given and y < 100:
                    y += 2000
                day = base.replace(year=y, month=mo, day=d)
            target = datetime(day.year, day.month, day.day, hh, mm, tzinfo=zone)
            if target <= local_now:
                if date_part == "":
                    target += timedelta(days=1)          # «18:30» после 18:30 — это завтра
                elif not year_given and local_now - target > timedelta(days=180):
                    target = target.replace(year=target.year + 1)  # «01.01» в декабре — это следующий год
                # иначе (недавнее прошлое без года) оставляем как есть — ниже будет ошибка «время уже прошло»
    except ValueError:
        return None, "Такой даты или времени не существует. " + hint
    if target <= local_now + timedelta(minutes=1):
        return None, "Это время уже прошло или слишком близко. " + hint
    if target > local_now + timedelta(days=366):
        return None, "Дедлайн не может быть дальше чем через год."
    return int(target.timestamp()), None


# ───────────── подпись поста работы: бан, цензура, комментарий организатора ─────────────

def compose_post_caption(original: str, banned: bool = False, ban_reason: str | None = None,
                         censored: bool = False, censored_reason: str | None = None,
                         comment: str | None = None) -> tuple[str, str | None]:
    """Подпись поста в канале -> (текст, parse_mode). Без пометок — исходный обычный текст.
    Иначе HTML: исходный текст (зачёркнутый при бане), затем строки «фото скрыто», «комментарий»,
    «забанен» (жирным). Дописки всегда влезают целиком — при нехватке места (лимит 1024)
    обрезается исходный текст."""
    if not (banned or censored or comment):
        return fit(original, CAPTION_LIMIT), None
    extras: list[tuple[str, str]] = []  # (простой текст, html)
    if censored:
        t = "🖼 Фото скрыто организатором." + (f" Причина: {fit(censored_reason, 100)}" if censored_reason else "")
        extras.append((t, esc(t)))
    if comment:
        t = f"💬 Комментарий организатора: {fit(comment, MAX_COMMENT)}"
        extras.append((t, esc(t)))
    if banned:
        t = "🚫 Участник забанен." + (f" Причина: {fit(ban_reason, 300)}" if ban_reason else "")
        extras.append((t, f"<b>{esc(t)}</b>"))
    room = max(CAPTION_LIMIT - sum(2 + u16len(plain) for plain, _ in extras), 1)
    body = original if u16len(original) <= room else fit(original, room)
    body_html = f"<s>{esc(body)}</s>" if banned else esc(body)
    return "\n\n".join([body_html] + [html for _, html in extras]), "HTML"


async def edit_post_caption(bot: Bot, chat_id, message_id: int, text: str, parse_mode: str | None):
    """edit_message_caption: HTML с откатом на упрощённый вариант, обычный текст — как есть."""
    async def call(t, pm):
        return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=t, parse_mode=pm)
    if parse_mode == "HTML":
        return await try_html(call, text)
    return await call(text, None)


async def edit_post_media(bot: Bot, chat_id, message_id: int, file_id: str, text: str, parse_mode: str | None):
    """edit_message_media (InputMediaPhoto): меняет картинку поста и сразу задаёт подпись,
    иначе Telegram сбросил бы её."""
    async def call(t, pm):
        return await bot.edit_message_media(
            media=InputMediaPhoto(media=file_id, caption=t, parse_mode=pm),
            chat_id=chat_id, message_id=message_id)
    if parse_mode == "HTML":
        return await try_html(call, text)
    return await call(text, None)


def _err_text(e: Exception) -> str:
    return short(getattr(e, "message", None) or str(e), 150)


# ───────────────────────── helpers ─────────────────────────

def parse_battle_id(text: str) -> int | None:
    """Понимает: 105, #105, battle_105, https://t.me/bot?start=battle_105"""
    text = (text or "").strip()
    m = re.search(r"battle_(\d+)", text, re.I)
    raw = m.group(1) if m else text.lstrip("#")
    if raw.isdigit() and len(raw) <= 12:
        return int(raw)
    return None


def parse_channel_ref(text: str) -> int | str | None:
    """Понимает: @channel, channel, t.me/channel, t.me/channel/12, t.me/c/123456/7, -100123456789"""
    t = (text or "").strip()
    m = re.search(r"(?:t|telegram)\.me/c/(\d+)", t, re.I)
    if m:
        return int("-100" + m.group(1))
    m = re.search(r"(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{3,31})", t, re.I)
    if m:
        return None if m.group(1).lower() == "joinchat" else "@" + m.group(1)
    m = re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{3,31})", t)
    if m:
        return "@" + m.group(1)
    if re.fullmatch(r"-100\d{5,}", t):
        return int(t)
    return None


def bget(row, key, default=None):
    """Значение колонки из строки БД (или dict) с запасным значением."""
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def status_of(battle) -> str:
    status = bget(battle, "status")
    if status:
        return status
    return "active" if bget(battle, "is_active", 1) else "finished"


async def battle_problem(battle, user_id: int) -> str | None:
    """Почему нельзя подать заявку (с указанием статуса баттла) или None."""
    if battle is None:
        return "❌ Баттл с таким ID не найден."
    status = status_of(battle)
    if status != "active":
        return STATUS_PROBLEMS.get(status, "🔒 Приём заявок в этот баттл закрыт.")
    deadline = bget(battle, "deadline_at")
    if deadline and deadline <= time.time():  # фоновая задача ещё не успела закрыть баттл
        return STATUS_PROBLEMS["finished"]
    part = await db.get_participant(battle["id"], user_id)
    if part is not None:
        if part["status"] == "banned":
            return "🚫 Ты забанен в этом баттле — подать заявку нельзя."
        return "⚠️ Ты уже подал заявку в этот баттл."
    return None


def user_label(u) -> str:
    if u.username:
        return f"@{u.username}"
    name = (u.full_name or "").strip()
    return name or f"id:{u.id}"


def effective_channel(battle) -> int | str | None:
    """Свой канал баттла, а если не задан — общий CHANNEL_ID из окружения."""
    return battle["channel_id"] or CHANNEL_ID


def where_label(channel_id: int | None, title: str | None = None) -> str:
    """Куда уходят анкеты (с учётом общего CHANNEL_ID)."""
    if channel_id:
        return f"📢 {title or f'канал {channel_id}'}"
    if CHANNEL_ID:
        return "📢 общий канал (по умолчанию)"
    return "📩 Личка"


def battle_intro_html(battle, extra: str = "") -> str:
    """Что видит участник при входе в баттл: заголовок + описание (с форматированием) + доп. строка."""
    desc, ents = battle_desc(battle)
    text = intro_html(battle["title"], desc, ents)
    return text + (f"\n\n{esc(extra)}" if extra else "")


async def deadline_line(battle) -> str:
    deadline = bget(battle, "deadline_at")
    if not deadline:
        return ""
    return f"⏰ Приём заявок до {fmt_dt(deadline, await user_tz(battle['owner_id']))}"


async def show(c: CallbackQuery, text: str, kb: InlineKeyboardMarkup, html: bool = False) -> None:
    """Редактирует текстовое сообщение с кнопкой; если нельзя (например, это фото-меню) — шлёт новое.
    html=True — text уже HTML (с откатом на упрощённый вариант, если Telegram отклонит разметку)."""
    msg = c.message
    if msg is not None and getattr(msg, "text", None):
        try:
            if html:
                await try_html(lambda t, pm: msg.edit_text(t, reply_markup=kb, parse_mode=pm), text)
            else:
                await msg.edit_text(text, reply_markup=kb)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            logging.info("edit_text не удался (%s), шлю новое сообщение", e)
        except TelegramAPIError as e:
            logging.info("edit_text не удался (%s), шлю новое сообщение", e)
    if html:
        await try_html(lambda t, pm: msg.answer(t, reply_markup=kb, parse_mode=pm), text)
    else:
        await msg.answer(text, reply_markup=kb)


async def send_menu(m: Message) -> None:
    async def send(kb):
        if START_PHOTO:
            photo = FSInputFile(START_PHOTO) if os.path.isfile(START_PHOTO) else START_PHOTO
            try:
                return await m.answer_photo(photo, caption=WELCOME, reply_markup=kb)
            except TelegramAPIError as e:
                logging.warning("Меню с фото не отправилось (%s: %s), пробую текстом", type(e).__name__, e)
        return await m.answer(WELCOME, reply_markup=kb)

    await send_with_emoji_fallback(lambda custom, styled: menu_kb(custom, styled), send, has_style=True)


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена / В меню", style="danger", callback_data="menu:home")]])


# ───────────────────────── /start ─────────────────────────

@router.message(CommandStart(deep_link=True))
async def start_ref(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    args = command.args or ""
    if not args.startswith("battle_"):
        return await send_menu(m)
    battle = await db.get_battle(parse_battle_id(args) or 0)
    entry = await existing_entry(battle, m.from_user.id)
    if entry is not None:  # уже участвует в активном баттле — карточка заявки (+ «Заменить фото»)
        return await show_my_entry(m, battle, entry)
    problem = await battle_problem(battle, m.from_user.id)
    if problem:
        await m.answer(problem)
        return await send_menu(m)
    text = battle_intro_html(battle, await deadline_line(battle))
    style = style_value(bget(battle, "button_style"))
    await send_with_emoji_fallback(
        lambda custom, styled: join_kb(battle["id"], custom, style if styled else None),
        lambda kb: try_html(lambda t, pm: m.answer(t, reply_markup=kb, parse_mode=pm), text),
        has_style=bool(style),
    )


@router.message(CommandStart())
async def start_plain(m: Message, state: FSMContext):
    await state.clear()
    await send_menu(m)


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.")
    await send_menu(m)


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HELP_TEXT)


@router.message(Command("profile"))
async def cmd_profile(m: Message, state: FSMContext):
    await state.clear()
    text, kb = await profile_view(m.from_user.id)
    await answer_html(m, text, kb)


@router.message(Command("battles"))
async def cmd_battles(m: Message, state: FSMContext):
    await state.clear()
    text, kb = await my_battles_view(m.from_user.id)
    await answer_html(m, text, kb)


@router.message(Command("my_channels"))
async def cmd_my_channels(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    text, kb = await channels_view(bot, m.from_user.id)
    await answer_html(m, text, kb)


@router.message(Command("create"))
async def cmd_create(m: Message, state: FSMContext):
    await start_create(m, state)


# ───────────────────────── меню и профиль ─────────────────────────

@router.callback_query(F.data == "menu:home")
async def cb_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await send_menu(c.message)


@router.callback_query(F.data == "menu:fill")
async def cb_fill(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Flow.code)
    await c.answer()
    await c.message.answer(
        "Введи ID или код баттла (например, 105 или battle_105) "
        "либо вставь ссылку на баттл.\n\nОтмена — /cancel"
    )


async def profile_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Профиль. Текст — HTML (премиум-эмодзи), показывать с html=True / answer_html()."""
    created, joined = await db.stats(user_id)
    user = await db.get_user(user_id)
    tz = user["tz"] or DEFAULT_TZ
    mod_on = bool(user["moderation"])
    bl_on = bool(user["global_blacklist_enabled"])
    bl_count = await db.blacklist_count(user_id)
    text = (
        f"{te('profile')} Профиль\n\n"
        f"Создано баттлов: {created}\n"
        f"Принято участий: {joined}\n\n"
        f"{te('tz')} Часовой пояс: {esc(tz_label(tz))}\n"
        f"{te('mod')} Модерация заявок: {'включена' if mod_on else 'выключена'}\n"
        f"{te('gbl')} Глобальный ЧС: {'включён' if bl_on else 'выключен'} (в списке: {bl_count})\n\n"
        "Модерация из профиля подставляется в новые баттлы (в карточке баттла её можно переключить отдельно). "
        "Если глобальный ЧС включён, заявки участников из списка всегда идут к тебе на одобрение, "
        "даже когда модерация выключена. Часовой пояс используется при вводе и показе времени завершения."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [pbtn("Мои фотобаттлы", "battles", callback_data="ml")],
        [pbtn("Мои каналы", "channels", callback_data="mych")],
        [pbtn(f"Пояс: {tz_label(tz)}", "tz", callback_data="tz")],
        [pbtn(f"Модерация: {'вкл' if mod_on else 'выкл'}", "mod", callback_data="mod")],
        [pbtn(f"Глобальный ЧС: {'ВКЛ' if bl_on else 'ВЫКЛ'}", "gbl", callback_data="gbl")],
        [pbtn(f"Чёрный список ({bl_count})", "blacklist", callback_data="bl:0")],
        *([[btn("🔐 Админ-панель", callback_data="adm")]] if user_id == ADMIN_ID else []),
        [btn("⬅️ В меню", callback_data="menu:home")],
    ])
    return text, kb


@router.callback_query(F.data == "menu:profile")
async def cb_profile(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = await profile_view(c.from_user.id)
    await show(c, text, kb, html=True)


@router.callback_query(F.data == "tz")
async def cb_tz(c: CallbackQuery):
    zones = list(TZ_OPTIONS)
    current = await user_tz(c.from_user.id)
    new = zones[(zones.index(current) + 1) % len(zones)] if current in zones else zones[0]
    await db.set_user_tz(c.from_user.id, new)
    await c.answer(f"Часовой пояс: {tz_label(new)}")
    text, kb = await profile_view(c.from_user.id)
    await show(c, text, kb, html=True)


@router.callback_query(F.data == "mod")
async def cb_mod(c: CallbackQuery):
    new = not bool((await db.get_user(c.from_user.id))["moderation"])
    await db.set_user_moderation(c.from_user.id, new)
    await c.answer("Модерация включена 🛡" if new else "Модерация выключена")
    text, kb = await profile_view(c.from_user.id)
    await show(c, text, kb, html=True)


async def channel_title(bot: Bot, user_id: int, ch) -> str:
    """Название канала из сохранённых; если его нет (старые баттлы) — подтягиваем и запоминаем."""
    cid, title = ch["channel_id"], ch["title"]
    if not title:
        try:
            title = (await bot.get_chat(cid)).title
            await db.save_channel(user_id, cid, title)
        except TelegramAPIError:
            title = None
    return title or f"канал {cid}"


async def channels_view(bot: Bot, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Мои каналы. Текст — HTML (премиум-эмодзи, названия каналов экранированы)."""
    channels = await db.owner_channels(user_id)
    counts = await db.channel_battle_counts(user_id)
    rows: list[list[InlineKeyboardButton]] = []
    lines = []
    for ch in channels[:20]:
        title = await channel_title(bot, user_id, ch)
        lines.append(f"{te('channels')} {esc(title)} — баттлов: {counts.get(ch['channel_id'], 0)}")
        rows.append([btn(f"🔍 Проверить: {short(title, 28)}", callback_data=f"chv:{ch['channel_id']}")])
    rows.append([btn("➕ Добавить канал", callback_data="chadd")])
    rows.append([pbtn("В профиль", "profile", callback_data="menu:profile"), btn("⬅️ В меню", callback_data="menu:home")])
    text = f"{te('channels')} Мои каналы\n\n" + ("\n".join(lines) if lines else "Пока нет привязанных каналов.")
    text += "\n\n«Проверить» покажет, что бот — админ канала с правом публикации и ты тоже админ."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "mych")
async def cb_my_channels(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await c.answer()
    text, kb = await channels_view(bot, c.from_user.id)
    await show(c, text, kb, html=True)


@router.callback_query(F.data.startswith("chv:"))
async def cb_channel_check(c: CallbackQuery, bot: Bot):
    channel_id = int(c.data[4:])
    if channel_id not in {ch["channel_id"] for ch in await db.owner_channels(c.from_user.id)}:
        return await c.answer("Этого канала нет в твоём списке.", show_alert=True)
    await c.answer()
    chat, error = await verify_channel(bot, channel_id, c.from_user.id)
    if error:
        return await c.message.answer(error)
    await db.save_channel(c.from_user.id, chat.id, chat.title)
    await c.message.answer(f"✅ Канал «{chat.title}»: бот — админ с правом публикации, ты тоже админ. Всё в порядке.")


@router.callback_query(F.data == "chadd")
async def cb_channel_add(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Flow.channel)
    await state.update_data(mode="list")
    await c.answer()
    await show(c, CHANNEL_HELP, channel_nav_kb("list"))


# ───────── создание баттла: заголовок → описание → «Где публиковать?» → шаблон → баттл ─────────

async def start_create(target: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Flow.title)
    await answer_html(
        target,
        f"<b>Шаг 1/{TOTAL_STEPS}. Введи заголовок баттла</b> (до <b>{MAX_TITLE} символов</b>), например:\n"
        "ФОТО БАТЛ НА 100 ЗВЁЗД\n\n"
        "Его увидят участники при входе в баттл.\n\n"
        "<blockquote><tg-emoji emoji-id=\"5787544344906959608\">ℹ️</tg-emoji> Бот не поддерживает премиум-эмодзи — в канале они превращаются в обычные.</blockquote>",
        cancel_kb(),
    )


@router.callback_query(F.data == "menu:create")
async def cb_create(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await start_create(c.message, state)


@router.message(Flow.title, F.text)
async def got_title(m: Message, state: FSMContext):
    title = re.sub(r"\s+", " ", m.text).strip()
    if not title or len(title) > MAX_TITLE:
        return await m.answer(
            f"Заголовок должен быть от 1 до {MAX_TITLE} символов (сейчас {len(title)}). Попробуй короче.",
            reply_markup=cancel_kb(),
        )
    # Баттл ещё НЕ создаём: всё хранится только в данных FSM
    await state.update_data(new_title=title, new_desc=None, new_desc_entities=None, new_deadline=None,
                            new_template=None)
    await state.set_state(Flow.desc)
    await answer_html(
        m,
        f"<b>Шаг 2/{TOTAL_STEPS}. Введи описание баттла (до {MAX_DESC} символов): условия, призы, правила.</b>\n\n"
        "Форматирование Telegram сохранится: жирный, курсив, подчёркнутый, зачёркнутый, цитата, "
        "спойлер, ссылки и эмодзи.\n\n"
        "Можно пропустить кнопкой ниже.\n\n"
        "<blockquote><tg-emoji emoji-id=\"5787544344906959608\">ℹ️</tg-emoji> Бот не поддерживает премиум-эмодзи — в канале они превращаются в обычные.</blockquote>",
        InlineKeyboardMarkup(inline_keyboard=[
            [btn("⏭ Пропустить", callback_data="skipdesc")],
            [btn("Отмена / В меню", style="danger", callback_data="menu:home")],
        ]),
    )


@router.message(Flow.title)
async def title_not_text(m: Message):
    await m.answer("Нужен текстовый заголовок.", reply_markup=cancel_kb())


async def go_place(target: Message, state: FSMContext, bot: Bot, user_id: int) -> None:
    data = await state.get_data()
    await state.set_state(Flow.place)
    text, kb = await place_view(bot, user_id, data["new_title"])
    await answer_html(target, text, kb)


@router.message(Flow.desc, F.text)
async def got_desc(m: Message, state: FSMContext, bot: Bot):
    # entities приходят с offset/length относительно ИСХОДНОГО текста — при strip() их надо пересчитать
    desc, ents = strip_rich(m.text or "", m.entities or [])
    if desc == "-":
        desc, ents = "", []
    if len(desc) > MAX_DESC:
        return await m.answer(
            f"Описание слишком длинное: {len(desc)} из {MAX_DESC} символов. Сократи или нажми «Пропустить».",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn("⏭ Пропустить", callback_data="skipdesc")],
                [btn("Отмена / В меню", style="danger", callback_data="menu:home")],
            ]),
        )
    await state.update_data(new_desc=desc or None, new_desc_entities=entities_to_json(ents) if desc else None)
    if desc:  # предпросмотр: так описание увидят участники
        title = (await state.get_data()).get("new_title", "")
        preview = "👁 Так участники увидят баттл при входе:\n\n" + intro_html(title, desc, ents)
        try:
            await try_html(lambda t, pm: m.answer(t, parse_mode=pm), preview)
        except TelegramAPIError:
            logging.exception("Не удалось показать предпросмотр описания")
    await go_deadline(m, state, m.from_user.id)


@router.message(Flow.desc)
async def desc_not_text(m: Message):
    await m.answer("Нужно текстовое описание (или нажми «Пропустить» выше).", reply_markup=cancel_kb())


@router.callback_query(F.data == "skipdesc")
async def cb_skip_desc(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_desc=None, new_desc_entities=None)
    await c.answer()
    await go_deadline(c.message, state, c.from_user.id)


def deadline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("⏱ Без таймера", style="success", callback_data="nodl")],
        [btn("Отмена / В меню", style="danger", callback_data="menu:home")],
    ])


async def go_deadline(target: Message, state: FSMContext, user_id: int) -> None:
    tz = await user_tz(user_id)
    await state.set_state(Flow.deadline)
    await answer_html(
        target,
        f"⏰ <b>Шаг 3/{TOTAL_STEPS}. Когда завершить приём заявок?</b>\n\n"
        f"🕒 <b><u>Время — по часовому поясу: {esc(tz_label(tz))}</u></b>\n"
        "Сменить пояс можно в профиле.\n\n"
        "Напиши время любым из способов:\n"
        "<blockquote>"
        "📅 <b>Дата и время:</b>\n"
        "25.12 18:00 или 25.12.2026 18:00\n\n"
        "🌅 <b>Завтра:</b>\n"
        "Завтра 20:00\n\n"
        "⏳ <b>Через сколько:</b>\n"
        "Через 3 часа или через 45 минут\n\n"
        "🕒 <b>Сегодня:</b>\n"
        "Только время: 18:30 (если оно уже прошло, будет завтра)"
        "</blockquote>\n\n"
        "Или нажми «Без таймера» — тогда закроешь баттл вручную.",
        deadline_kb(),
    )


@router.message(Flow.deadline, F.text)
async def got_deadline(m: Message, state: FSMContext, bot: Bot):
    tz = await user_tz(m.from_user.id)
    ts, error = parse_deadline(m.text, tz)
    if error:
        return await m.answer("❌ " + error, reply_markup=deadline_kb())
    await state.update_data(new_deadline=ts)
    await m.answer(f"✅ Приём заявок закончится {fmt_dt(ts, tz)}.")
    await go_place(m, state, bot, m.from_user.id)


@router.message(Flow.deadline)
async def deadline_not_text(m: Message):
    await m.answer("Напиши время текстом (например, завтра 20:00) или нажми «Без таймера».",
                   reply_markup=deadline_kb())


@router.callback_query(F.data == "nodl")
async def cb_no_deadline(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_deadline=None)
    await c.answer()
    await go_place(c.message, state, bot, c.from_user.id)


async def place_view(bot: Bot, user_id: int, title: str) -> tuple[str, InlineKeyboardMarkup]:
    channels = await db.owner_channels(user_id)
    rows: list[list[InlineKeyboardButton]] = []
    for ch in channels[:20]:
        cid, ctitle = ch["channel_id"], ch["title"]
        if not ctitle:  # канал из старых баттлов — название ещё не сохранено, подтягиваем и запоминаем
            try:
                ctitle = (await bot.get_chat(cid)).title
                await db.save_channel(user_id, cid, ctitle)
            except TelegramAPIError:
                ctitle = None
        rows.append([btn(f"📢 {short(ctitle or f'канал {cid}')}", style="success", callback_data=f"pc:{cid}")])
    rows.append([btn("➕ Привязать новый канал", style="primary", callback_data="pn")])
    rows.append([btn("📩 Не выбирать канал (только в личку бота)", callback_data="p0")])
    rows.append([btn("Отмена / В меню", callback_data="menu:home")])

    text = f"📍 <b>Шаг 4/{TOTAL_STEPS}. Где публиковать анкеты баттла «{esc(title)}»?</b>\n\n"
    text += (
        "Выбери свой канал, привяжи новый или оставь анкеты только в личке бота."
        if channels else
        "Каналов пока нет. Привяжи новый или оставь анкеты только в личке бота."
    )
    if CHANNEL_ID:
        text += "\n\nℹ️ Без выбора канала анкеты уйдут в общий канал по умолчанию."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _need_title(c: CallbackQuery, state: FSMContext) -> str | None:
    title = (await state.get_data()).get("new_title")
    if not title:
        await state.clear()
        await c.answer("Создание устарело — начни заново.", show_alert=True)
    return title


@router.callback_query(F.data == "p0")
async def cb_place_none(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_channel=None, new_channel_title=None)
    await c.answer()
    await go_template(c.message, state)


@router.callback_query(F.data.startswith("pc:"))
async def cb_place_channel(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    uid = c.from_user.id
    channel_id = int(c.data[3:])
    if channel_id not in {ch["channel_id"] for ch in await db.owner_channels(uid)}:
        return await c.answer("Этого канала нет в твоём списке.", show_alert=True)
    await c.answer()
    # права бота могли измениться с момента привязки — проверяем заново
    chat, error = await verify_channel(bot, channel_id, uid)
    if error:
        await c.message.answer(error)
        text, kb = await place_view(bot, uid, (await state.get_data())["new_title"])
        return await answer_html(c.message, text, kb)
    await db.save_channel(uid, chat.id, chat.title)
    await state.update_data(new_channel=chat.id, new_channel_title=chat.title)
    await go_template(c.message, state)


@router.callback_query(F.data == "pn")
async def cb_place_new(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await state.set_state(Flow.channel)
    await state.update_data(mode="create")
    await c.answer()
    await c.message.answer(CHANNEL_HELP, reply_markup=channel_nav_kb("create"))


@router.callback_query(F.data == "pback")
async def cb_place_back(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    await state.update_data(mode=None)
    await c.answer()
    await go_place(c.message, state, bot, c.from_user.id)


@router.message(Flow.place)
async def place_hint(m: Message):
    await m.answer("Выбери вариант кнопками выше или нажми «Отмена / В меню».")


# ───────── создание: шаблон анкеты ─────────

async def go_template(target: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.set_state(Flow.tpl)
    preview = render_template(DEFAULT_TEMPLATE, 1, "@username")
    text = (
        f"🧩 <b>Шаг 5/{TOTAL_STEPS}. Шаблон анкеты для баттла «{esc(data['new_title'])}»</b>\n\n"
        "Так выглядит стандартный шаблон (пример для участника №1):\n\n"
        f"{esc(preview)}\n\n"
        "Выбери стандартный или создай свой."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Стандартный шаблон", style="success", callback_data="tstd")],
        [btn("✍️ Свой шаблон", style="primary", callback_data="tcus")],
        [btn("⬅️ Назад к выбору канала", callback_data="pback")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ])
    await answer_html(target, text, kb)


async def go_style(target: Message, state: FSMContext) -> None:
    await state.set_state(Flow.style)
    text = (
        f"🎨 <b>Шаг 6/{TOTAL_STEPS}. Цвет кнопки «Принять участие»</b>\n\n"
        "Кнопка будет в анонсе в канале и в карточке баттла у участников. "
        "Выбери цвет — каждая кнопка ниже окрашена в свой цвет."
    )
    await send_with_emoji_fallback(
        lambda custom, styled: style_kb("stl:", "tback", styled),
        lambda kb: answer_html(target, text, kb),
        has_style=True,
    )


@router.callback_query(F.data.startswith("stl:"))
async def cb_style_pick(c: CallbackQuery, state: FSMContext):
    key = c.data[4:]
    if key not in STYLES:
        return await c.answer()
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_style=key)
    await c.answer()
    await go_replace(c.message, state)


def yes_no_kb(prefix: str, back_cb: str) -> InlineKeyboardMarkup:
    """«Да» — зелёная, «Нет» — красная."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Да", style="success", callback_data=f"{prefix}:1"),
         btn("❌ Нет", style="danger", callback_data=f"{prefix}:0")],
        [btn("⬅️ Назад", callback_data=back_cb)],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ])


async def go_replace(target: Message, state: FSMContext) -> None:
    await state.set_state(Flow.replace_cfg)
    await answer_html(
        target,
        f"🔄 <b>Шаг 7/{TOTAL_STEPS}. Разрешить участникам заменять фото после подачи заявки?</b>\n\n"
        "Если «Да», участник сможет прислать новое фото, пока баттл активен. "
        "Это можно изменить позже в карточке баттла.",
        yes_no_kb("rpl", "stback"),
    )


async def go_replace_approval(target: Message, state: FSMContext) -> None:
    await state.set_state(Flow.replace_cfg)
    await answer_html(
        target,
        f"🛡 <b>Шаг 7/{TOTAL_STEPS} (продолжение). Требовать твоё одобрение для замены фото?</b>\n\n"
        "«Да» — новое фото сначала придёт тебе (старое и новое), а в канале сменится после одобрения.\n"
        "«Нет» — фото в канале сменится сразу.",
        yes_no_kb("rpa", "rpback"),
    )


async def _finish_wizard(c: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    uid = c.from_user.id
    if uid in _creating:  # защита от двойного клика
        return
    _creating.add(uid)
    try:
        await finish_create(c.message, state, bot, uid)
    finally:
        _creating.discard(uid)


@router.callback_query(F.data.startswith("rpl:"))
async def cb_replace_choice(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    on = c.data.endswith(":1")
    await state.update_data(new_allow_replace=int(on), new_replace_approval=1)
    await c.answer()
    if on:
        await go_replace_approval(c.message, state)
    else:
        await _finish_wizard(c, state, bot)


@router.callback_query(F.data.startswith("rpa:"))
async def cb_replace_approval(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_replace_approval=int(c.data.endswith(":1")))
    await c.answer()
    await _finish_wizard(c, state, bot)


@router.callback_query(F.data == "stback")
async def cb_back_to_style(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await c.answer()
    await go_style(c.message, state)


@router.callback_query(F.data == "rpback")
async def cb_back_to_replace(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await c.answer()
    await go_replace(c.message, state)


@router.message(Flow.replace_cfg)
async def replace_cfg_hint(m: Message):
    await m.answer("Выбери «Да» или «Нет» кнопками выше либо нажми «Отмена / В меню».")


@router.message(Flow.style)
async def style_hint(m: Message):
    await m.answer("Выбери цвет кнопкой выше или нажми «Отмена / В меню».")


async def finish_create(target: Message, state: FSMContext, bot: Bot, user_id: int) -> None:
    data = await state.get_data()
    title, desc = data["new_title"], data.get("new_desc")
    desc_json, template = data.get("new_desc_entities"), data.get("new_template")
    channel_id, channel_title = data.get("new_channel"), data.get("new_channel_title")
    deadline = data.get("new_deadline")
    style_key = data.get("new_style") or "default"
    allow_replace = int(data.get("new_allow_replace", 0))
    replace_approval = int(data.get("new_replace_approval", 1))
    user = await db.get_user(user_id)
    moderation = int(user["moderation"])  # новые баттлы берут значение из профиля
    button_style = None if style_key == "default" else style_key
    battle_id = await db.create_battle(user_id, title, channel_id, desc, template, desc_json,
                                       deadline, moderation, button_style, allow_replace, replace_approval)
    await state.clear()
    username = (await bot.me()).username
    text = f"✅ Баттл создан!\n\nЗаголовок: {esc(title)}\n"
    if desc:
        text += f"Описание:\n{rich_html(desc, entities_from_json(desc_json), limit=300)[0]}\n\n"
    if not allow_replace:
        replace_text = "запрещена"
    else:
        replace_text = "разрешена (с одобрением организатора)" if replace_approval else "разрешена (без одобрения)"
    text += (
        f"ID баттла: {battle_id}\n"
        f"Публикация: {esc(where_label(channel_id, channel_title))}\n"
        f"Приём заявок: {('до ' + fmt_dt(deadline, user['tz'])) if deadline else 'без таймера (закроешь вручную)'}\n"
        f"Шаблон: {'свой' if template else 'стандартный'}\n"
        f"Модерация заявок: {'включена' if moderation else 'выключена'}\n"
        f"Замена фото участниками: {replace_text}\n"
        f"Кнопка участия: {STYLES[style_key][0]}\n\n"
        f"Ссылка для участников:\nhttps://t.me/{username}?start=battle_{battle_id}\n\n"
        "Править баттл и управлять им можно в профиле → «Мои фотобаттлы»."
    )
    rows = []
    if channel_id or CHANNEL_ID:
        rows.append([btn("📣 Анонс в канал", style="success", callback_data=f"an:{battle_id}")])
    rows.append([btn("⬅️ В меню", callback_data="menu:home"), pbtn("Создать ещё", "create", style="primary", callback_data="menu:create")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await try_html(lambda t, pm: target.answer(t, reply_markup=kb, parse_mode=pm), text)


@router.callback_query(F.data == "tstd")
async def cb_tpl_standard(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_template=None)
    await c.answer()
    await go_style(c.message, state)


@router.callback_query(F.data == "tcus")
async def cb_tpl_custom(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await state.set_state(Flow.tpl_text)
    await c.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("⬅️ Назад к шаблонам", callback_data="tback")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ])
    await c.message.answer(CUSTOM_TEMPLATE_HELP, reply_markup=kb)


@router.callback_query(F.data == "tback")
async def cb_tpl_back(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    await c.answer()
    await go_template(c.message, state)


@router.message(Flow.tpl_text, F.text)
async def got_template(m: Message, state: FSMContext):
    nav = InlineKeyboardMarkup(inline_keyboard=[
        [btn("⬅️ Назад к шаблонам", callback_data="tback")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ])
    if not (await state.get_data()).get("new_title"):
        await state.clear()
        return await m.answer("Создание устарело — начни заново: /start")
    tpl, error, cleaned = normalize_template(m.text)
    if error:
        return await m.answer("❌ " + error, reply_markup=nav)
    await state.update_data(new_template=tpl)
    preview = render_template(tpl, 1, "@username")
    text = "👀 Так будет выглядеть подпись (пример для участника №1):\n\n" + preview
    if cleaned:
        text += "\n\nℹ️ Скобки вокруг юза убраны автоматически."
    text += "\n\nСоздать баттл с этим шаблоном?"
    await m.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Создать баттл", style="primary", callback_data="tok")],
        [btn("✏️ Изменить шаблон", callback_data="tcus")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ]))


@router.message(Flow.tpl_text)
async def template_not_text(m: Message):
    await m.answer("Пришли шаблон текстом. Отмена — /cancel")


@router.callback_query(F.data == "tok")
async def cb_tpl_ok(c: CallbackQuery, state: FSMContext):
    if await _need_title(c, state) is None:
        return
    if not (await state.get_data()).get("new_template"):
        return await c.answer("Сначала пришли текст шаблона.", show_alert=True)
    await c.answer()
    await go_style(c.message, state)


@router.message(Flow.tpl)
async def tpl_hint(m: Message):
    await m.answer("Выбери вариант кнопками выше или нажми «Отмена / В меню».")


# ───────────────────────── привязка канала ─────────────────────────

def channel_nav_kb(mode: str, battle_id: int | None = None, bound: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if mode == "create":
        rows.append([btn("⬅️ Назад к выбору", callback_data="pback")])
        rows.append([btn("Отмена / В меню", callback_data="menu:home")])
    elif mode == "list":
        rows.append([btn("⬅️ К каналам", callback_data="mych")])
    else:
        if bound:
            rows.append([btn("❌ Отвязать канал", callback_data=f"chx:{battle_id}")])
        rows.append([btn("⬅️ К баттлу", callback_data=f"mb:{battle_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def verify_channel(bot: Bot, ref: int | str, user_id: int):
    """Возвращает (chat, None) или (None, текст ошибки для пользователя)."""
    try:
        chat = await bot.get_chat(ref)
    except TelegramAPIError:
        return None, (
            "❌ Не нашёл такой канал. Проверь @username или ссылку. "
            "Для приватного канала перешли сюда любой его пост."
        )
    if chat.type != "channel":
        return None, "❌ Это не канал. Нужен именно Telegram-канал."

    me = await bot.me()
    try:
        bot_member = await bot.get_chat_member(chat.id, me.id)
    except TelegramAPIError:
        return None, (
            "❌ Не могу проверить свои права в этом канале. "
            "Добавь бота в канал администратором и повтори."
        )
    if bot_member.status == "administrator":
        if not getattr(bot_member, "can_post_messages", False):
            return None, (
                "❌ У бота нет права «Публикация сообщений». "
                "Включи его в настройках администратора канала и повтори."
            )
    elif bot_member.status != "creator":
        return None, "❌ Бот не администратор канала. Добавь его админом с правом публикации и повтори."

    try:
        user_member = await bot.get_chat_member(chat.id, user_id)
    except TelegramAPIError:
        return None, "❌ Не смог проверить, что ты администратор этого канала."
    if user_member.status not in ("creator", "administrator"):
        return None, "❌ Привязать канал может только его администратор."
    return chat, None


@router.callback_query(F.data.startswith("ch:"))
async def cb_channel(c: CallbackQuery, state: FSMContext):
    battle = await db.get_battle(int(c.data.split(":")[1]))
    if battle is None or battle["owner_id"] != c.from_user.id:
        return await c.answer("Это не твой баттл.", show_alert=True)
    await state.clear()
    await state.set_state(Flow.channel)
    await state.update_data(mode="battle", battle_id=battle["id"])
    await c.answer()
    text = f"Баттл «{battle['title']}» (#{battle['id']})\n\n{CHANNEL_HELP}"
    if battle["channel_id"]:
        text += "\n\nСейчас канал привязан."
    await show(c, text, channel_nav_kb("battle", battle["id"], bool(battle["channel_id"])))


@router.callback_query(F.data.startswith("chx:"))
async def cb_channel_unbind(c: CallbackQuery, state: FSMContext, bot: Bot):
    battle_id = int(c.data.split(":")[1])
    if not await db.set_channel(battle_id, c.from_user.id, None):
        return await c.answer("Это не твой баттл.", show_alert=True)
    await state.clear()
    await c.answer("Канал отвязан")
    view = await battle_card(bot, battle_id, c.from_user.id)
    if view:
        await show(c, *view, html=True)


@router.message(Flow.channel)
async def got_channel(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    mode = data.get("mode") or "battle"
    battle = None
    if mode == "create":
        if not data.get("new_title"):
            await state.clear()
            return await m.answer("Создание устарело — начни заново: /start")
    elif mode == "list":
        pass
    else:
        battle = await db.get_battle(data.get("battle_id", 0))
        if battle is None or battle["owner_id"] != m.from_user.id:
            await state.clear()
            return await m.answer("Баттл не найден.")
    nav = channel_nav_kb(mode, battle["id"] if battle else None, bool(battle and battle["channel_id"]))

    ref = None
    origin = getattr(m, "forward_origin", None)
    if origin is not None and getattr(origin, "type", None) == "channel":
        ref = origin.chat.id
    elif m.text:
        ref = parse_channel_ref(m.text)
    if ref is None:
        return await m.answer(
            "Не распознал канал. Пришли @username, ссылку t.me/... или перешли пост из канала.",
            reply_markup=nav,
        )

    chat, error = await verify_channel(bot, ref, m.from_user.id)
    if error:
        return await m.answer(error + "\n\nПопробуй ещё раз.", reply_markup=nav)
    await db.save_channel(m.from_user.id, chat.id, chat.title)

    if mode == "list":
        await state.clear()
        await m.answer(f"✅ Канал «{chat.title}» добавлен в твой список.")
        text, kb = await channels_view(bot, m.from_user.id)
        return await answer_html(m, text, kb)

    if mode == "create":
        # возвращаемся к выбору «Где публиковать?» — новый канал уже в списке
        await state.update_data(mode=None)
        await m.answer(f"✅ Канал «{chat.title}» добавлен в твой список.")
        return await go_place(m, state, bot, m.from_user.id)

    await db.set_channel(battle["id"], m.from_user.id, chat.id)
    await state.clear()
    await m.answer(f"✅ Канал «{chat.title}» привязан к баттлу «{battle['title']}».")
    view = await battle_card(bot, battle["id"], m.from_user.id)
    if view:
        await try_html(lambda t, pm: m.answer(t, reply_markup=view[1], parse_mode=pm), view[0])


# ───────────────────────── «Мои фотобаттлы» ─────────────────────────

async def my_battles_view(user_id: int, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Список баттлов. Текст — HTML (премиум-эмодзи, динамические данные экранированы)."""
    battles = await db.owner_battles(user_id, LIST_LIMIT)
    rows: list[list[InlineKeyboardButton]] = []
    text = (esc(note) + "\n\n" if note else "") + f"{te('battles')} Мои фотобаттлы\n\n"
    if not battles:
        text += "У тебя пока нет баттлов."
        rows.append([pbtn("Создать фотобаттл", "create", style="primary", callback_data="menu:create")])
    else:
        text += "🟢 приём открыт · 🏁 завершён · 🚫 отменён\n\n"
        lines = []
        for b in battles:
            icon = STATUS_ICONS.get(status_of(b), "🟢")
            lines.append(
                f"{icon} #{b['id']} «{esc(short(b['title'], 40))}» — "
                f"{esc(where_label(b['channel_id'], b['channel_title']))} — 👥 {b['participants_count']}"
            )
            rows.append([btn(f"{icon} #{b['id']} {short(b['title'], 28)}", callback_data=f"mb:{b['id']}")])
        text += "\n".join(lines)
        if len(battles) == LIST_LIMIT:
            text += f"\n\nПоказаны последние {LIST_LIMIT}."
        text += "\n\nВыбери баттл для управления."
    rows.append([pbtn("В профиль", "profile", callback_data="menu:profile"), btn("⬅️ В меню", callback_data="menu:home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def battle_card(bot: Bot, battle_id: int, owner_id: int):
    """Карточка баттла. Текст — HTML (описание с форматированием), показывать с html=True."""
    b = await db.get_battle_full(battle_id)
    if b is None or b["owner_id"] != owner_id or status_of(b) == "deleted":
        return None
    username = (await bot.me()).username
    tz = await user_tz(owner_id)
    status = status_of(b)
    has_channel = bool(b["channel_id"] or CHANNEL_ID)
    deadline = bget(b, "deadline_at")
    mod_on = bool(bget(b, "moderation", 0))
    replace_on = bool(bget(b, "allow_photo_replace", 0))
    approval_on = bool(bget(b, "photo_replace_approval", 1))
    style_label = STYLES.get(bget(b, "button_style", "default"), STYLES["default"])[0]
    lines = [f"📂 Баттл «{esc(b['title'])}»", ""]
    desc, ents = battle_desc(b)
    if desc:
        lines += ["Описание:", rich_html(desc, ents, limit=300)[0], ""]
    lines += [
        f"ID: {b['id']}",
        STATUS_LABELS.get(status, status),
        f"Приём до: {fmt_dt(deadline, tz)}" if deadline else "Таймер: нет",
        f"Публикация: {esc(where_label(b['channel_id'], b['channel_title']))}",
        f"Шаблон: {'свой' if b['template'] else 'стандартный'}",
        f"Модерация заявок: {'включена' if mod_on else 'выключена'}",
        f"Цвет кнопки: {style_label}",
        f"Замена фото участниками: "
        f"{('разрешена, ' + ('с одобрением' if approval_on else 'без одобрения')) if replace_on else 'запрещена'}",
        f"Участников: {b['participants_count']}",
    ]
    if has_channel:
        lines.append(f"Анонс: {'опубликован ✅' if b['announce_message_id'] else 'не публиковался'}")
    lines += ["", "Ссылка:", f"https://t.me/{username}?start=battle_{b['id']}"]
    toggle = "🏁 Завершить приём" if status == "active" else "▶️ Возобновить приём"
    rows = [
        [btn(f"👥 Участники ({b['participants_count']})", callback_data=f"mp:{b['id']}:0")],
        [btn(toggle, callback_data=f"mt:{b['id']}")],
        [btn("✏️ Редактировать", callback_data=f"ed:{b['id']}"), btn("📢 Канал", callback_data=f"ch:{b['id']}")],
        [pbtn(f"Модерация: {'вкл' if mod_on else 'выкл'}", "mod", callback_data=f"mm:{b['id']}")],
        [btn(f"🔄 Замена фото: {'вкл' if replace_on else 'выкл'}", callback_data=f"mr:{b['id']}")],
        *([[btn(f"✅ Одобрение замены: {'вкл' if approval_on else 'выкл'}", callback_data=f"mq:{b['id']}")]]
          if replace_on else []),
    ]
    if has_channel:
        rows.append([btn("📣 Анонс в канал", callback_data=f"an:{b['id']}")])
    rows += [
        [btn("🗑 Отменить / удалить баттл", style="danger", callback_data=f"md:{b['id']}")],
        [btn("⬅️ Назад к списку", callback_data="ml"), pbtn("В профиль", "profile", callback_data="menu:profile")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "ml")
async def cb_list(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = await my_battles_view(c.from_user.id)
    await show(c, text, kb, html=True)


@router.callback_query(F.data.startswith("mb:"))
async def cb_battle(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    view = await battle_card(bot, int(c.data[3:]), c.from_user.id)
    if view is None:
        return await c.answer("Баттл не найден.", show_alert=True)
    await c.answer()
    await show(c, *view, html=True)


@router.callback_query(F.data.startswith(("tg:", "mt:")))
async def cb_toggle(c: CallbackQuery, bot: Bot):
    """Завершить приём (active -> finished) или возобновить (finished/cancelled -> active)."""
    battle = await db.get_battle(int(c.data.split(":")[1]))
    if battle is None or battle["owner_id"] != c.from_user.id or status_of(battle) == "deleted":
        return await c.answer("Это не твой баттл.", show_alert=True)
    warn = None
    if status_of(battle) == "active":
        await db.set_active(battle["id"], c.from_user.id, False)
        await c.answer("Приём завершён 🏁")
        fresh = await db.get_battle(battle["id"])
        posted, button = await finalize_in_channel(bot, fresh)  # реплай на анонс + неактивная кнопка
        if posted is False or button is False:
            problems = []
            if posted is False:
                problems.append("сообщение о завершении не отправлено")
            if button is False:
                problems.append("кнопку анонса изменить не удалось")
            warn = f"⚠️ Баттл завершён, но в канале не всё получилось: {', '.join(problems)}. Проверь права бота."
    else:
        deadline = bget(battle, "deadline_at")
        if deadline and deadline <= time.time():  # иначе фоновая задача тут же закроет баттл снова
            await db.update_battle(battle["id"], c.from_user.id, deadline_at=None)
            await c.answer("Приём открыт 🟢. Прошедший таймер сброшен.", show_alert=True)
        else:
            await c.answer("Приём открыт 🟢")
        await db.set_active(battle["id"], c.from_user.id, True)
        fresh = await db.get_battle(battle["id"])
        posted, button = await resume_in_channel(bot, fresh)  # кнопка участия + реплай «приём возобновлён»
        if posted is False or button is False:
            problems = []
            if posted is False:
                problems.append("сообщение о возобновлении не отправлено")
            if button is False:
                problems.append("кнопку анонса вернуть не удалось")
            warn = f"⚠️ Приём открыт, но в канале не всё получилось: {', '.join(problems)}. Проверь права бота."
    view = await battle_card(bot, battle["id"], c.from_user.id)
    if view:
        await show(c, *view, html=True)
    if warn:
        await c.message.answer(warn)


@router.callback_query(F.data.startswith("mm:"))
async def cb_battle_moderation(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    new = not bool(bget(battle, "moderation", 0))
    await db.update_battle(battle["id"], c.from_user.id, moderation=int(new))
    await c.answer("Модерация включена 🛡 — новые заявки ждут решения" if new else "Модерация выключена")
    view = await battle_card(bot, battle["id"], c.from_user.id)
    if view:
        await show(c, *view, html=True)


@router.callback_query(F.data.startswith("mr:"))
async def cb_battle_replace_toggle(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    new = not bool(bget(battle, "allow_photo_replace", 0))
    await db.update_battle(battle["id"], c.from_user.id, allow_photo_replace=int(new))
    await c.answer("Замена фото разрешена 🔄" if new else "Замена фото запрещена")
    view = await battle_card(bot, battle["id"], c.from_user.id)
    if view:
        await show(c, *view, html=True)


@router.callback_query(F.data.startswith("mq:"))
async def cb_battle_replace_approval_toggle(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    new = not bool(bget(battle, "photo_replace_approval", 1))
    await db.update_battle(battle["id"], c.from_user.id, photo_replace_approval=int(new))
    await c.answer("Замена фото теперь требует одобрения ✅" if new else "Замена фото применяется сразу")
    view = await battle_card(bot, battle["id"], c.from_user.id)
    if view:
        await show(c, *view, html=True)


def part_note(r) -> str:
    """Пометка статуса заявки для списков."""
    if bget(r, "status") == "banned":
        return " 🚫 забанен"
    if bget(r, "is_censored", 0):
        return " 🖼 фото скрыто"
    if bget(r, "is_winner", 0):
        return " 🏆 победитель"
    if bget(r, "status") == "pending":
        return " ⏳ на модерации"
    return ""


@router.callback_query(F.data.startswith("mp:"))
async def cb_participants(c: CallbackQuery):
    _, bid, page = c.data.split(":")
    battle = await db.get_battle(int(bid))
    if battle is None or battle["owner_id"] != c.from_user.id:
        return await c.answer("Это не твой баттл.", show_alert=True)
    total = await db.participant_count(battle["id"])
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(int(page), 0), pages - 1)
    items = await db.battle_participants(battle["id"], PAGE_SIZE, page * PAGE_SIZE)
    lines = [
        f"№{r['participant_number']} — {short(r['label'] or 'id:' + str(r['user_id']), 40)}{part_note(r)}"
        for r in items
    ]
    text = f"👥 Участники баттла «{battle['title']}» (#{battle['id']})\nВсего: {total}\n\n"
    text += "\n".join(lines) if lines else "Пока никто не подал заявку."
    text += "\n\nНажми на участника, чтобы открыть его заявку (бан, победитель)."
    if pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for r in items:
        mark = " 🚫" if bget(r, "status") == "banned" else (" 🏆" if bget(r, "is_winner", 0) else "")
        pair.append(btn(f"№{r['participant_number']} {short(r['label'] or str(r['user_id']), 14)}{mark}",
                        callback_data=f"pu:{battle['id']}:{r['user_id']}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    nav = []
    if page > 0:
        nav.append(btn("◀️ Назад", callback_data=f"mp:{battle['id']}:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("Вперёд ▶️", callback_data=f"mp:{battle['id']}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("⬅️ К баттлу", callback_data=f"mb:{battle['id']}"), pbtn("К списку", "battles", callback_data="ml")])
    await c.answer()
    await show(c, text, InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("md:"))
async def cb_delete_ask(c: CallbackQuery):
    """Меню «Отменить / удалить баттл»."""
    battle = await db.get_battle_full(int(c.data[3:]))
    if battle is None or battle["owner_id"] != c.from_user.id or status_of(battle) == "deleted":
        return await c.answer("Это не твой баттл.", show_alert=True)
    text = (
        f"🗑 Баттл «{battle['title']}» (#{battle['id']})\n\nЧто сделать?\n\n"
        "🚫 Отменить — приём закроется, баттл останется в списке со статусом «отменён» "
        "(его можно возобновить).\n"
        "🗑 Удалить навсегда — баттл исчезнет из списка, заявки будут стёрты, "
        "а по ссылке участники увидят «баттл удалён».\n\n"
        "Если нужно просто остановить приём — нажми «Завершить приём» в карточке."
    )
    rows = []
    if status_of(battle) != "cancelled":
        rows.append([btn("🚫 Отменить баттл", style="danger", callback_data=f"mcy:{battle['id']}")])
    rows.append([btn("🗑 Удалить навсегда", style="danger", callback_data=f"mdc:{battle['id']}")])
    rows.append([btn("↩️ Назад", callback_data=f"mb:{battle['id']}")])
    await c.answer()
    await show(c, text, InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("mcy:"))
async def cb_cancel_battle(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[4:])
    if battle is None or status_of(battle) == "deleted":
        return
    await db.set_status(battle["id"], c.from_user.id, "cancelled")
    await c.answer("Баттл отменён 🚫")
    await set_announce_markup(bot, battle, finished_markup("🚫 Баттл отменён"))
    view = await battle_card(bot, battle["id"], c.from_user.id)
    if view:
        await show(c, *view, html=True)


@router.callback_query(F.data.startswith("mdc:"))
async def cb_delete_confirm(c: CallbackQuery):
    battle = await db.get_battle_full(int(c.data[4:]))
    if battle is None or battle["owner_id"] != c.from_user.id or status_of(battle) == "deleted":
        return await c.answer("Это не твой баттл.", show_alert=True)
    text = (
        f"🗑 Удалить баттл «{battle['title']}» (#{battle['id']}) навсегда?\n\n"
        f"Будут стёрты все заявки ({battle['participants_count']}), а ссылка перестанет работать. "
        "Это действие нельзя отменить."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("🗑 Да, удалить", style="danger", callback_data=f"mdy:{battle['id']}")],
        [btn("↩️ Нет, назад", callback_data=f"mb:{battle['id']}")],
    ])
    await c.answer()
    await show(c, text, kb)


@router.callback_query(F.data.startswith("mdy:"))
async def cb_delete_do(c: CallbackQuery):
    battle_id = int(c.data[4:])
    if not await db.delete_battle(battle_id, c.from_user.id):
        return await c.answer("Баттл не найден.", show_alert=True)
    await c.answer("Баттл удалён")
    text, kb = await my_battles_view(c.from_user.id, note=f"🗑 Баттл #{battle_id} удалён.")
    await show(c, text, kb, html=True)


# ───────────────────────── карточка участника: бан и победитель ─────────────────────────

def participant_card(battle, part) -> tuple[str, InlineKeyboardMarkup]:
    uid, num, status = part["user_id"], part["participant_number"], part["status"]
    label = part["label"] or f"id:{uid}"
    status_text = {"approved": "✅ одобрена", "pending": "⏳ на модерации", "banned": "🚫 забанен"}.get(status, status)
    finished = status_of(battle) == "finished"
    censored = bool(bget(part, "is_censored", 0))
    comment = bget(part, "admin_comment")
    lines = [
        f"👤 Участник №{num} — баттл «{battle['title']}»",
        "",
        f"Юз/имя: {label}",
        f"ID: {uid}",
        f"Статус: {status_text}",
    ]
    if status == "banned" and part["ban_reason"]:
        lines.append(f"Причина бана: {part['ban_reason']}")
    if part["is_winner"]:
        lines.append("🏆 Победитель")
    if censored:
        reason = bget(part, "censored_reason")
        lines.append("🖼 Фото скрыто" + (f" — причина: {reason}" if reason else ""))
    if comment:
        lines.append(f"💬 Комментарий к посту: {comment}")
    if bget(part, "pending_photo_id"):
        lines.append("🔄 Есть заявка на замену фото (ждёт решения)")
    lines.append(f"Пост в канале: {'есть' if part['channel_message_id'] else 'нет'}")
    if status == "approved" and not part["is_winner"] and not finished:
        lines.append("ℹ️ Победителя можно выбрать после завершения баттла.")
    bid = battle["id"]
    rows = []
    if status == "banned":
        rows.append([btn("✅ Разбанить", style="success", callback_data=f"ub:{bid}:{uid}")])
    else:
        rows.append([btn("🚫 Забанить", style="danger", callback_data=f"bn:{bid}:{uid}")])
    if status == "approved" and not part["is_winner"] and finished:  # необязательно, но только после завершения
        rows.append([btn("🏆 Выбрать победителем", style="success", callback_data=f"wn:{bid}:{uid}")])
    if censored:
        rows.append([btn("↩️ Вернуть фото", style="success", callback_data=f"cu:{bid}:{uid}")])
    else:
        rows.append([btn("🖼 Удалить фото", style="danger", callback_data=f"cz:{bid}:{uid}")])
    rows.append([btn("💬 Комментарий к посту", style="primary", callback_data=f"cm:{bid}:{uid}")])
    if comment:
        rows.append([btn("🗑 Убрать комментарий", style="danger", callback_data=f"cmx:{bid}:{uid}")])
    rows.append([btn("⬅️ К участникам", callback_data=f"mp:{bid}:0")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _part_target(c: CallbackQuery, raw: str):
    """Разбор «battle_id:user_id»: владелец баттла + существующая заявка. -> (battle, part) или None."""
    try:
        bid, uid = (int(x) for x in raw.split(":"))
    except ValueError:
        await c.answer()
        return None
    battle = await _own_battle(c, str(bid))
    if battle is None:
        return None
    part = await db.get_participant(bid, uid)
    if part is None:
        await c.answer("Участник не найден.", show_alert=True)
        return None
    return battle, part


@router.callback_query(F.data.startswith("pu:"))
async def cb_participant_card(c: CallbackQuery, state: FSMContext):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    await state.clear()
    await c.answer()
    await show(c, *participant_card(*res))


# --- бан
def banned_caption_html(original: str, reason: str | None) -> str:
    """Подпись забаненной работы: исходный текст зачёркнут, снизу жирная приписка. Приписка всегда
    влезает целиком — при нехватке места (лимит 1024) обрезается исходный текст."""
    footer = "🚫 Участник забанен."
    if reason:
        footer += f" Причина: {fit(reason, 300)}"
    room = max(CAPTION_LIMIT - 2 - u16len(footer), 1)
    body = fit(original, room) if u16len(original) > room else original
    return f"<s>{esc(body)}</s>\n\n<b>{esc(footer)}</b>"


async def refresh_channel_caption(bot: Bot, battle, part, ok_text: str, **over) -> str:
    """Пересобирает подпись поста работы в канале по состоянию заявки (+ переопределения over)
    через edit_message_caption — новый пост не создаётся. Возвращает итог для админа
    (пустую строку, если у баттла нет канала)."""
    message_id, original = part["channel_message_id"], part["caption"]
    if not message_id or not original:
        return ("ℹ️ Поста с работой в канале нет — изменения сохранены только в базе."
                if effective_channel(battle) else "")
    state = dict(banned=part["status"] == "banned", ban_reason=part["ban_reason"],
                 censored=bool(bget(part, "is_censored", 0)), censored_reason=bget(part, "censored_reason"),
                 comment=bget(part, "admin_comment"))
    state.update(over)
    text, parse_mode = compose_post_caption(original, **state)
    chat_id = part["channel_chat_id"] or effective_channel(battle)
    try:
        await edit_post_caption(bot, chat_id, message_id, text, parse_mode)
        return ok_text
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return "✏️ Подпись поста в канале уже актуальна."
        logging.warning("Не удалось отредактировать пост %s/%s: %s", chat_id, message_id, e)
    except TelegramAPIError as e:
        logging.warning("Не удалось отредактировать пост %s/%s: %s", chat_id, message_id, e)
    return ("⚠️ Не удалось отредактировать подпись поста в канале (сообщение удалено, слишком старое "
            "или у бота нет прав). Поправь её вручную. В базе изменения сохранены.")


async def strike_channel_post(bot: Bot, battle, part, reason: str | None) -> str:
    """Бан: исходный текст поста зачёркнут + жирная приписка (комментарий и пометка о цензуре сохраняются)."""
    return await refresh_channel_caption(
        bot, battle, part, "✏️ Пост участника в канале отредактирован: текст зачёркнут, добавлена пометка о бане.",
        banned=True, ban_reason=reason)


def ban_confirm_view(data: dict) -> tuple[str, InlineKeyboardMarkup]:
    reason, add_global = data.get("ban_reason"), data.get("ban_global", False)
    bid, uid = data["battle_id"], data["user_id"]
    text = (
        f"🚫 Забанить участника №{data.get('ban_num')} ({data.get('ban_label')})?\n\n"
        f"Причина: {reason or 'без причины'}\n"
        f"В глобальный ЧС: {'да — добавлю в твой чёрный список' if add_global else 'нет (по умолчанию)'}\n\n"
        "Что произойдёт: заявка получит статус «забанен», участник получит уведомление, "
        "повторно подать заявку в этот баттл он не сможет, а его пост в канале (если есть) "
        "будет зачёркнут с пометкой о бане.\n\n"
        "Кнопка «+ В глобальный ЧС» — отдельный выбор: без неё участник блокируется только в этом баттле."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("🚫 Да, забанить", style="danger", callback_data="bny")],
        [pbtn(f"+ В глобальный ЧС: {'☑️ да' if add_global else '⬜ нет'}", "gbl", callback_data="bng")],
        [btn("↩️ Отмена", callback_data=f"pu:{bid}:{uid}")],
    ])
    return text, kb


async def _start_ban(state: FSMContext, battle, part, reason) -> dict:
    await state.update_data(
        battle_id=battle["id"], user_id=part["user_id"], ban_reason=reason, ban_global=False,
        ban_num=part["participant_number"], ban_label=part["label"] or f"id:{part['user_id']}")
    return await state.get_data()


@router.callback_query(F.data.startswith("bn:"))
async def cb_ban_start(c: CallbackQuery, state: FSMContext):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    if part["status"] == "banned":
        return await c.answer("Участник уже забанен.", show_alert=True)
    await state.clear()
    await state.set_state(Flow.ban_reason)
    await _start_ban(state, battle, part, None)
    await c.answer()
    await show(
        c,
        f"🚫 Бан участника №{part['participant_number']} ({part['label'] or part['user_id']})\n\n"
        "Напиши причину — её получит участник, она появится и в посте в канале. "
        "Или нажми «Без причины».",
        InlineKeyboardMarkup(inline_keyboard=[
            [btn("Без причины", callback_data=f"bnn:{battle['id']}:{part['user_id']}")],
            [btn("↩️ Отмена", callback_data=f"pu:{battle['id']}:{part['user_id']}")],
        ]),
    )


@router.callback_query(F.data.startswith("bnn:"))
async def cb_ban_no_reason(c: CallbackQuery, state: FSMContext):
    res = await _part_target(c, c.data[4:])
    if res is None:
        return
    battle, part = res
    if part["status"] == "banned":
        return await c.answer("Участник уже забанен.", show_alert=True)
    await state.set_state(Flow.ban_reason)
    data = await _start_ban(state, battle, part, None)
    await c.answer()
    await show(c, *ban_confirm_view(data))


@router.message(Flow.ban_reason, F.text)
async def got_ban_reason(m: Message, state: FSMContext):
    data = await state.get_data()
    if not data.get("battle_id") or not data.get("user_id"):
        await state.clear()
        return await m.answer("Сессия устарела — открой заявку участника заново.")
    reason = re.sub(r"\s+", " ", m.text).strip()
    if not reason or len(reason) > 300:
        return await m.answer(f"Причина должна быть от 1 до 300 символов (сейчас {len(reason)}). "
                              "Или нажми «Без причины» в сообщении выше.")
    await state.update_data(ban_reason=reason)
    text, kb = ban_confirm_view(await state.get_data())
    await m.answer(text, reply_markup=kb)


@router.message(Flow.ban_reason)
async def ban_reason_not_text(m: Message):
    await m.answer("Напиши причину текстом или нажми «Без причины» в сообщении выше.")


@router.callback_query(F.data == "bng")
async def cb_ban_toggle_global(c: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("battle_id") or not data.get("user_id"):
        return await c.answer("Сессия устарела — открой заявку заново.", show_alert=True)
    await state.update_data(ban_global=not data.get("ban_global", False))
    await c.answer()
    await show(c, *ban_confirm_view(await state.get_data()))


@router.callback_query(F.data == "bny")
async def cb_ban_confirm(c: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    if not data.get("battle_id") or not data.get("user_id"):
        await state.clear()
        return await c.answer("Сессия устарела — открой заявку заново.", show_alert=True)
    res = await _part_target(c, f"{data['battle_id']}:{data['user_id']}")
    if res is None:
        return
    battle, part = res
    if part["status"] == "banned":
        await state.clear()
        return await c.answer("Участник уже забанен.", show_alert=True)
    reason, add_global = data.get("ban_reason"), bool(data.get("ban_global", False))
    await state.clear()
    # 1) статус заявки -> banned (строка остаётся: повторная подача в этот баттл невозможна)
    await db.ban_participant(battle["id"], part["user_id"], reason)
    await c.answer("Участник забанен 🚫")
    notes = [f"🚫 Участник №{part['participant_number']} забанен."]
    # 2) глобальный ЧС организатора
    if add_global:
        await db.add_blacklist(c.from_user.id, part["user_id"], reason, part["label"])
        owner = await db.get_user(c.from_user.id)
        notes.append("🚷 Добавлен в твой глобальный ЧС."
                     + ("" if owner["global_blacklist_enabled"] else " (Сейчас ЧС выключен в профиле — включи тумблер, чтобы он работал.)"))
    # 3) уведомление участнику
    text = f"🚫 Ты забанен в баттле «{battle['title']}»."
    if reason:
        text += f"\nПричина: {reason}"
    text += "\nПодать заявку в этот баттл повторно нельзя."
    notes.append("📨 Участнику отправлено уведомление." if await _notify_user(bot, part["user_id"], text)
                 else "⚠️ Не удалось отправить уведомление участнику (возможно, он заблокировал бота).")
    # 4) правка поста в канале
    channel_note = await strike_channel_post(bot, battle, part, reason)
    if channel_note:
        notes.append(channel_note)
    part = await db.get_participant(battle["id"], part["user_id"])
    card_text, kb = participant_card(battle, part)
    await show(c, "\n".join(notes) + "\n\n" + card_text, kb)


async def restore_channel_post(bot: Bot, battle, part) -> str:
    """Разбан: возвращает исходную подпись (комментарий организатора и пометка о цензуре остаются)."""
    return await refresh_channel_caption(
        bot, battle, part, "✏️ Пост участника в канале восстановлен: исходная подпись возвращена.",
        banned=False, ban_reason=None)


@router.callback_query(F.data.startswith("ub:"))
async def cb_unban(c: CallbackQuery, bot: Bot):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    if part["status"] != "banned" or not await db.unban_participant(battle["id"], part["user_id"]):
        return await c.answer("Участник не забанен.", show_alert=True)
    await c.answer("Участник разбанен ✅")
    notes = [f"✅ Участник №{part['participant_number']} разбанен: заявка снова одобрена, блок снят."]
    channel_note = await restore_channel_post(bot, battle, part)
    if channel_note:
        notes.append(channel_note)
    if await db.is_blacklisted(c.from_user.id, part["user_id"]):
        notes.append("ℹ️ Он всё ещё в твоём глобальном ЧС — убери его там (Профиль → Чёрный список), если нужно.")
    notes.append("📨 Участнику отправлено уведомление." if await _notify_user(
        bot, part["user_id"], f"✅ Ты разбанен в баттле «{battle['title']}». Твоя заявка снова действует.")
        else "⚠️ Не удалось отправить уведомление участнику.")
    part = await db.get_participant(battle["id"], part["user_id"])
    card_text, kb = participant_card(battle, part)
    await show(c, "\n".join(notes) + "\n\n" + card_text, kb)


# --- цензура фото
async def censor_participant(bot: Bot, battle, part, reason: str | None) -> tuple[bool, str]:
    """Подменяет картинку поста в канале на CENSORED_PHOTO_FILE_ID (edit_message_media), дописывает
    причину в подпись и помечает заявку is_censored. Если Telegram не принял заглушку — ничего не меняем
    и возвращаем понятное сообщение."""
    if not CENSORED_PHOTO_FILE_ID:
        return False, ("⚠️ Не задана переменная окружения CENSORED_PHOTO_FILE_ID — "
                       "нечем заменить фото в канале. Фото не скрыто.")
    message_id = part["channel_message_id"]
    posted = bool(message_id and part["caption"])
    if posted:
        chat_id = part["channel_chat_id"] or effective_channel(battle)
        text, parse_mode = compose_post_caption(
            part["caption"], banned=part["status"] == "banned", ban_reason=part["ban_reason"],
            censored=True, censored_reason=reason, comment=bget(part, "admin_comment"))
        try:
            await edit_post_media(bot, chat_id, message_id, CENSORED_PHOTO_FILE_ID, text, parse_mode)
        except TelegramBadRequest as e:
            if "not modified" not in str(e).lower():
                logging.error("edit_message_media с CENSORED_PHOTO_FILE_ID не прошёл (пост %s/%s): %s",
                              chat_id, message_id, e)
                return False, (f"⚠️ Telegram не принял заглушку: {_err_text(e)}\n"
                               "Проверь CENSORED_PHOTO_FILE_ID: file_id должен быть получен этим же ботом "
                               "(отправь заглушку боту и скопируй file_id). Фото не скрыто.")
        except TelegramAPIError as e:
            logging.error("edit_message_media с CENSORED_PHOTO_FILE_ID не прошёл (пост %s/%s): %s",
                          chat_id, message_id, e)
            return False, (f"⚠️ Не удалось подменить фото в канале: {_err_text(e)}. "
                           "Проверь права бота и CENSORED_PHOTO_FILE_ID. Фото не скрыто.")
    await db.set_censored(battle["id"], part["user_id"], True, reason, CENSORED_PHOTO_FILE_ID if posted else None)
    return True, ("🖼 Фото скрыто: в посте канала подменено на заглушку, причина дописана в подпись."
                  if posted else "🖼 Фото помечено скрытым (поста в канале нет).")


async def uncensor_participant(bot: Bot, battle, part) -> tuple[bool, str]:
    """Возвращает original_photo_file_id в пост (edit_message_media), сбрасывает is_censored и причину,
    подпись пересобирается (комментарий организатора остаётся)."""
    original_photo = part["original_photo_file_id"] or part["photo_id"]
    if not original_photo:
        return False, "⚠️ Нет сохранённого оригинала фото — вернуть нечего."
    message_id = part["channel_message_id"]
    posted = bool(message_id and part["caption"])
    if posted:
        chat_id = part["channel_chat_id"] or effective_channel(battle)
        text, parse_mode = compose_post_caption(
            part["caption"], banned=part["status"] == "banned", ban_reason=part["ban_reason"],
            censored=False, comment=bget(part, "admin_comment"))
        try:
            await edit_post_media(bot, chat_id, message_id, original_photo, text, parse_mode)
        except TelegramBadRequest as e:
            if "not modified" not in str(e).lower():
                logging.error("Не удалось вернуть фото в пост %s/%s: %s", chat_id, message_id, e)
                return False, f"⚠️ Не удалось вернуть фото в канале: {_err_text(e)}. Фото остаётся скрытым."
        except TelegramAPIError as e:
            logging.error("Не удалось вернуть фото в пост %s/%s: %s", chat_id, message_id, e)
            return False, f"⚠️ Не удалось вернуть фото в канале: {_err_text(e)}. Фото остаётся скрытым."
    await db.set_censored(battle["id"], part["user_id"], False, None, original_photo if posted else None)
    return True, ("↩️ Фото возвращено в пост, пометка о скрытии убрана." if posted
                  else "↩️ Фото снова не скрыто (поста в канале нет).")


async def present_result(target, notes: list[str], battle, user_id: int, edit_cb: CallbackQuery | None = None) -> None:
    """Показывает итог действия + свежую карточку участника (в callback — правкой, иначе новым сообщением)."""
    part = await db.get_participant(battle["id"], user_id)
    card_text, kb = participant_card(battle, part)
    text = "\n".join(n for n in notes if n) + "\n\n" + card_text
    if edit_cb is not None:
        await show(edit_cb, text, kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("cz:"))
async def cb_censor_start(c: CallbackQuery, state: FSMContext):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    if bget(part, "is_censored", 0):
        return await c.answer("Фото уже скрыто.", show_alert=True)
    await state.clear()
    await state.set_state(Flow.censor_reason)
    await state.update_data(battle_id=battle["id"], user_id=part["user_id"])
    await c.answer()
    await show(
        c,
        f"🖼 Скрыть фото участника №{part['participant_number']}.\n\n"
        "Напиши причину (например, 18+) — она появится в подписи поста. Или нажми «Без причины».",
        InlineKeyboardMarkup(inline_keyboard=[
            [btn("Без причины", style="primary", callback_data=f"czn:{battle['id']}:{part['user_id']}")],
            [btn("↩️ Отмена", style="danger", callback_data=f"pu:{battle['id']}:{part['user_id']}")],
        ]),
    )


@router.callback_query(F.data.startswith("czn:"))
async def cb_censor_no_reason(c: CallbackQuery, state: FSMContext, bot: Bot):
    res = await _part_target(c, c.data[4:])
    if res is None:
        return
    battle, part = res
    if bget(part, "is_censored", 0):
        return await c.answer("Фото уже скрыто.", show_alert=True)
    await state.clear()
    await c.answer()
    ok, note = await censor_participant(bot, battle, part, None)
    await present_result(None, [note], battle, part["user_id"], edit_cb=c)


@router.message(Flow.censor_reason, F.text)
async def got_censor_reason(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    battle = await db.get_battle(data.get("battle_id", 0))
    part = await db.get_participant(data.get("battle_id", 0), data.get("user_id", 0))
    if battle is None or part is None or battle["owner_id"] != m.from_user.id:
        await state.clear()
        return await m.answer("Сессия устарела — открой заявку участника заново.")
    reason = re.sub(r"\s+", " ", m.text).strip()
    if not reason or len(reason) > MAX_REASON:
        return await m.answer(f"Причина должна быть от 1 до {MAX_REASON} символов (сейчас {len(reason)}). "
                              "Или нажми «Без причины» в сообщении выше.")
    await state.clear()
    ok, note = await censor_participant(bot, battle, part, reason)
    await present_result(m, [note], battle, part["user_id"])


@router.message(Flow.censor_reason)
async def censor_reason_not_text(m: Message):
    await m.answer("Напиши причину текстом или нажми «Без причины» в сообщении выше.")


@router.callback_query(F.data.startswith("cu:"))
async def cb_uncensor(c: CallbackQuery, bot: Bot):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    if not bget(part, "is_censored", 0):
        return await c.answer("Фото не скрыто.", show_alert=True)
    await c.answer()
    ok, note = await uncensor_participant(bot, battle, part)
    await present_result(None, [note], battle, part["user_id"], edit_cb=c)


# --- комментарий организатора к посту
@router.callback_query(F.data.startswith("cm:"))
async def cb_comment_start(c: CallbackQuery, state: FSMContext):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    await state.clear()
    await state.set_state(Flow.admin_comment)
    await state.update_data(battle_id=battle["id"], user_id=part["user_id"])
    await c.answer()
    current = bget(part, "admin_comment")
    await show(
        c,
        f"💬 Пришли текст комментария к посту участника №{part['participant_number']} (до {MAX_COMMENT} символов). "
        "Он появится в подписи поста в канале отдельной строкой внизу: «💬 Комментарий организатора: …»."
        + (f"\n\nСейчас: {current}" if current else ""),
        InlineKeyboardMarkup(inline_keyboard=[
            [btn("↩️ Отмена", style="danger", callback_data=f"pu:{battle['id']}:{part['user_id']}")],
        ]),
    )


@router.message(Flow.admin_comment, F.text)
async def got_admin_comment(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    battle = await db.get_battle(data.get("battle_id", 0))
    part = await db.get_participant(data.get("battle_id", 0), data.get("user_id", 0))
    if battle is None or part is None or battle["owner_id"] != m.from_user.id:
        await state.clear()
        return await m.answer("Сессия устарела — открой заявку участника заново.")
    comment = re.sub(r"\s+", " ", m.text).strip()
    if not comment or len(comment) > MAX_COMMENT:
        return await m.answer(f"Комментарий должен быть от 1 до {MAX_COMMENT} символов (сейчас {len(comment)}).")
    await state.clear()
    await db.set_admin_comment(battle["id"], part["user_id"], comment)
    note = await refresh_channel_caption(bot, battle, part, "✏️ Комментарий добавлен в подпись поста в канале.",
                                         comment=comment)
    await present_result(m, ["💬 Комментарий сохранён.", note], battle, part["user_id"])


@router.message(Flow.admin_comment)
async def admin_comment_not_text(m: Message):
    await m.answer("Нужен текст комментария.")


@router.callback_query(F.data.startswith("cmx:"))
async def cb_comment_remove(c: CallbackQuery, bot: Bot):
    res = await _part_target(c, c.data[4:])
    if res is None:
        return
    battle, part = res
    if not bget(part, "admin_comment"):
        return await c.answer("Комментария нет.", show_alert=True)
    await c.answer("Комментарий убран")
    await db.set_admin_comment(battle["id"], part["user_id"], None)
    note = await refresh_channel_caption(bot, battle, part, "✏️ Подпись поста в канале пересобрана без комментария.",
                                         comment=None)
    await present_result(None, ["🗑 Комментарий убран.", note], battle, part["user_id"], edit_cb=c)


# --- победитель
async def announce_winner_in_channel(bot: Bot, battle, part) -> bool:
    """Пост с объявлением победителя: ответом на пост его работы -> на анонс -> обычным сообщением."""
    channel = effective_channel(battle)
    if channel is None:
        return False
    uid, num = part["user_id"], part["participant_number"]
    label = part["label"] or f"id:{uid}"
    who = esc(label) if label.startswith("@") else f'<a href="tg://user?id={uid}">{esc(label)}</a>'
    html = (
        f"🏆 <b>Победитель баттла «{esc(battle['title'])}»</b>\n\n"
        f"{who} — работа №{num}\n\n"
        "Поздравляем! Администрация свяжется с победителем для выдачи приза и подведения итогов."
    )
    attempts = []
    if part["channel_message_id"]:
        attempts.append((part["channel_chat_id"] or channel, ReplyParameters(message_id=part["channel_message_id"])))
    if bget(battle, "announce_message_id"):
        attempts.append((bget(battle, "announce_chat_id") or channel,
                         ReplyParameters(message_id=battle["announce_message_id"])))
    attempts.append((channel, None))
    for chat_id, reply in attempts:
        try:
            await try_html(lambda t, pm: bot.send_message(chat_id, t, parse_mode=pm, reply_parameters=reply), html)
            return True
        except TelegramAPIError as e:
            logging.warning("Объявление победителя (баттл %s, reply=%s) не ушло: %s", battle["id"], bool(reply), e)
    return False


@router.callback_query(F.data.startswith("wn:"))
async def cb_winner_ask(c: CallbackQuery):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    if status_of(battle) != "finished":
        return await c.answer("Победителя можно выбрать только после завершения баттла.", show_alert=True)
    if part["status"] != "approved" or part["is_winner"]:
        return await c.answer("Победителем можно выбрать только одобренную работу (и один раз).", show_alert=True)
    text = (
        f"🏆 Выбрать победителем участника №{part['participant_number']} ({part['label'] or part['user_id']})?\n\n"
        "Победителю придёт уведомление в личку: он победил, администрация скоро свяжется."
    )
    text += ("\nВ канал уйдёт объявление — ответом на пост с его работой." if effective_channel(battle)
             else "\nУ баттла нет канала, объявление в канал не публикуется.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("🏆 Да, выбрать победителем", style="success", callback_data=f"wny:{battle['id']}:{part['user_id']}")],
        [btn("↩️ Отмена", callback_data=f"pu:{battle['id']}:{part['user_id']}")],
    ])
    await c.answer()
    await show(c, text, kb)


@router.callback_query(F.data.startswith("wny:"))
async def cb_winner_confirm(c: CallbackQuery, bot: Bot):
    res = await _part_target(c, c.data[4:])
    if res is None:
        return
    battle, part = res
    if status_of(battle) != "finished":
        return await c.answer("Победителя можно выбрать только после завершения баттла.", show_alert=True)
    if not await db.set_winner(battle["id"], part["user_id"]):
        return await c.answer("Победителем можно выбрать только одобренную работу (и один раз).", show_alert=True)
    await c.answer("Победитель выбран 🏆")
    notes = [f"🏆 Участник №{part['participant_number']} выбран победителем."]
    dm_ok = await _notify_user(
        bot, part["user_id"],
        f"🏆 Поздравляем! Твоя работа №{part['participant_number']} победила в баттле «{battle['title']}»!\n"
        "Администрация скоро свяжется с тобой.")
    notes.append("📨 Победителю отправлено уведомление." if dm_ok
                 else "⚠️ Не удалось написать победителю в личку (возможно, он заблокировал бота).")
    if effective_channel(battle):
        posted = await announce_winner_in_channel(bot, battle, part)
        notes.append("📣 Объявление опубликовано в канале." if posted
                     else "⚠️ Не удалось опубликовать объявление в канале — проверь права бота.")
    part = await db.get_participant(battle["id"], part["user_id"])
    card_text, kb = participant_card(battle, part)
    await show(c, "\n".join(notes) + "\n\n" + card_text, kb)


# ───────────────────────── глобальный чёрный список ─────────────────────────

BL_PAGE = 10


async def blacklist_flag(battle, user_id: int) -> bool:
    """True, если организатор включил глобальный ЧС и участник в нём."""
    owner_id = battle["owner_id"]
    owner = await db.get_user(owner_id)
    return bool(owner["global_blacklist_enabled"]) and await db.is_blacklisted(owner_id, user_id)


async def blacklist_view(user_id: int, page: int = 0, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Чёрный список. Текст — HTML (премиум-эмодзи, имена и причины экранированы)."""
    total = await db.blacklist_count(user_id)
    pages = max(1, (total + BL_PAGE - 1) // BL_PAGE)
    page = min(max(page, 0), pages - 1)
    items = await db.blacklist_page(user_id, BL_PAGE, page * BL_PAGE)
    tz = await user_tz(user_id)
    lines, rows = [], []
    for r in items:
        uid = r["banned_user_id"]
        label = r["label"] or f"id:{uid}"
        date = datetime.fromtimestamp(r["created_at"], get_zone(tz)).strftime("%d.%m.%Y")
        lines.append(f"• {esc(short(label, 30))} (id {uid}) — {esc(short(r['reason'] or 'без причины', 40))} — {date}")
        rows.append([btn(f"♻️ Разбанить: {short(label, 24)}", callback_data=f"blr:{uid}:{page}")])
    text = (esc(note) + "\n\n" if note else "") + f"{te('blacklist')} Глобальный чёрный список (всего: {total})\n\n"
    text += "\n".join(lines) if lines else "Список пуст."
    text += ("\n\nУчастники из списка не блокируются, а попадают к тебе на одобрение (если глобальный ЧС включён "
             "в профиле). Разбан из списка не снимает бан в уже прошедших баттлах.")
    if pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    nav = []
    if page > 0:
        nav.append(btn("◀️ Назад", callback_data=f"bl:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("Вперёд ▶️", callback_data=f"bl:{page + 1}"))
    if nav:
        rows.append(nav)
    if total:
        rows.append([btn("🧹 Очистить весь список", style="danger", callback_data="blc")])
    rows.append([pbtn("В профиль", "profile", callback_data="menu:profile")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "gbl")
async def cb_global_blacklist_toggle(c: CallbackQuery):
    new = not bool((await db.get_user(c.from_user.id))["global_blacklist_enabled"])
    await db.set_user_blacklist_enabled(c.from_user.id, new)
    await c.answer("Глобальный ЧС включён 🚷" if new else "Глобальный ЧС выключен")
    text, kb = await profile_view(c.from_user.id)
    await show(c, text, kb, html=True)


@router.callback_query(F.data.startswith("bl:"))
async def cb_blacklist(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = await blacklist_view(c.from_user.id, int(c.data[3:]))
    await show(c, text, kb, html=True)


@router.callback_query(F.data.startswith("blr:"))
async def cb_blacklist_remove(c: CallbackQuery):
    _, uid, page = c.data.split(":")
    removed = await db.remove_blacklist(c.from_user.id, int(uid))
    await c.answer("Убран из чёрного списка ♻️" if removed else "Его уже нет в списке")
    text, kb = await blacklist_view(c.from_user.id, int(page))
    await show(c, text, kb, html=True)


@router.callback_query(F.data == "blc")
async def cb_blacklist_clear_ask(c: CallbackQuery):
    total = await db.blacklist_count(c.from_user.id)
    await c.answer()
    await show(c, f"🧹 Очистить весь глобальный ЧС ({total})?\n\nВсе участники из списка снова будут "
                  "публиковаться по обычным правилам. Бан в уже прошедших баттлах это не снимает.",
               InlineKeyboardMarkup(inline_keyboard=[
                   [btn("🧹 Да, очистить", style="danger", callback_data="blcy")],
                   [btn("↩️ Отмена", callback_data="bl:0")],
               ]))


@router.callback_query(F.data == "blcy")
async def cb_blacklist_clear(c: CallbackQuery):
    n = await db.clear_blacklist(c.from_user.id)
    await c.answer("Список очищен")
    text, kb = await blacklist_view(c.from_user.id, 0, note=f"🧹 Из ЧС убрано записей: {n}.")
    await show(c, text, kb, html=True)


# ───────────────────────── редактирование баттла ─────────────────────────

async def edit_menu_view(battle_id: int, owner_id: int, note: str = ""):
    b = await db.get_battle_full(battle_id)
    if b is None or b["owner_id"] != owner_id or status_of(b) == "deleted":
        return None
    tz = await user_tz(owner_id)
    desc, _ = battle_desc(b)
    deadline = bget(b, "deadline_at")
    text = (note + "\n\n" if note else "") + (
        f"✏️ Редактирование баттла «{b['title']}» (#{b['id']})\n\n"
        f"Описание: {'есть' if desc else 'нет'}\n"
        f"Шаблон: {'свой' if b['template'] else 'стандартный'}\n"
        f"Дедлайн: {fmt_dt(deadline, tz) if deadline else 'без таймера'}\n"
        f"Цвет кнопки: {STYLES.get(bget(b, 'button_style', 'default'), STYLES['default'])[0]}\n"
        f"Фото анонса: {'есть' if b['announce_photo'] else 'нет'}\n\n"
        "Что изменить?"
    )
    if b["announce_message_id"]:
        text += "\n\nℹ️ Анонс уже опубликован — после правок нажми «🔄 Обновить анонс» в экране анонса."
    i = b["id"]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("✏️ Заголовок", callback_data=f"et:{i}"), btn("📝 Описание", callback_data=f"ee:{i}")],
        [btn("🧩 Шаблон", callback_data=f"ep:{i}"), btn("⏰ Дедлайн", callback_data=f"el:{i}")],
        [btn("🎨 Цвет кнопки", callback_data=f"es:{i}"), btn("🖼 Фото анонса", callback_data=f"anp:{i}")],
        [btn("⬅️ К баттлу", callback_data=f"mb:{i}")],
    ])
    return text, kb


async def reply_edit_menu(target: Message, battle_id: int, owner_id: int, note: str = "") -> None:
    view = await edit_menu_view(battle_id, owner_id, note)
    if view:
        await target.answer(view[0], reply_markup=view[1])


def edit_back_kb(battle_id: int, back: str = "ed", extra: list | None = None) -> InlineKeyboardMarkup:
    rows = list(extra or [])
    rows.append([btn("⬅️ Назад", callback_data=f"{back}:{battle_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("ed:"))
async def cb_edit_menu(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    await state.clear()
    view = await edit_menu_view(battle["id"], c.from_user.id)
    if view is None:
        return await c.answer("Баттл не найден.", show_alert=True)
    await c.answer()
    await show(c, *view)


# --- заголовок
@router.callback_query(F.data.startswith("et:"))
async def cb_edit_title(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    await state.clear()
    await state.set_state(Flow.edit_title)
    await state.update_data(battle_id=battle["id"])
    await c.answer()
    await show(c, f"✏️ Пришли новый заголовок (до {MAX_TITLE} символов).\n\nСейчас: {battle['title']}",
               edit_back_kb(battle["id"]))


@router.message(Flow.edit_title, F.text)
async def got_edit_title(m: Message, state: FSMContext):
    battle_id = (await state.get_data()).get("battle_id", 0)
    title = re.sub(r"\s+", " ", m.text).strip()
    if not title or len(title) > MAX_TITLE:
        return await m.answer(f"Заголовок должен быть от 1 до {MAX_TITLE} символов (сейчас {len(title)}).",
                              reply_markup=edit_back_kb(battle_id))
    if not await db.update_battle(battle_id, m.from_user.id, title=title):
        await state.clear()
        return await m.answer("Баттл не найден.")
    await state.clear()
    await reply_edit_menu(m, battle_id, m.from_user.id, "✅ Заголовок обновлён.")


# --- описание (с entities)
@router.callback_query(F.data.startswith("ee:"))
async def cb_edit_desc(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    await state.clear()
    await state.set_state(Flow.edit_desc)
    await state.update_data(battle_id=battle["id"])
    await c.answer()
    await show(
        c,
        f"📝 Пришли новое описание (до {MAX_DESC} символов). Форматирование Telegram сохранится: "
        "жирный, курсив, цитата, спойлер, ссылки, эмодзи.",
        edit_back_kb(battle["id"], extra=[[btn("🗑 Удалить описание", style="danger", callback_data=f"eex:{battle['id']}")]]),
    )


@router.message(Flow.edit_desc, F.text)
async def got_edit_desc(m: Message, state: FSMContext):
    battle_id = (await state.get_data()).get("battle_id", 0)
    desc, ents = strip_rich(m.text or "", m.entities or [])
    if len(desc) > MAX_DESC:
        return await m.answer(f"Описание слишком длинное: {len(desc)} из {MAX_DESC} символов.",
                              reply_markup=edit_back_kb(battle_id))
    if not desc:
        return await m.answer("Пустое описание. Пришли текст или нажми «Удалить описание».",
                              reply_markup=edit_back_kb(battle_id))
    if not await db.update_battle(battle_id, m.from_user.id, description=desc,
                                  description_entities=entities_to_json(ents)):
        await state.clear()
        return await m.answer("Баттл не найден.")
    await state.clear()
    battle = await db.get_battle(battle_id)
    preview = "👁 Так участники увидят баттл при входе:\n\n" + battle_intro_html(battle)
    try:
        await try_html(lambda t, pm: m.answer(t, parse_mode=pm), preview)
    except TelegramAPIError:
        logging.exception("Не удалось показать предпросмотр описания")
    await reply_edit_menu(m, battle_id, m.from_user.id, "✅ Описание обновлено.")


@router.message(Flow.edit_desc)
async def edit_desc_not_text(m: Message):
    await m.answer("Нужен текст описания.")


@router.callback_query(F.data.startswith("eex:"))
async def cb_edit_desc_clear(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    await state.clear()
    await db.update_battle(battle["id"], c.from_user.id, description=None, description_entities=None)
    await c.answer("Описание удалено")
    view = await edit_menu_view(battle["id"], c.from_user.id, "✅ Описание удалено.")
    if view:
        await show(c, *view)


# --- шаблон
@router.callback_query(F.data.startswith("ep:"))
async def cb_edit_tpl_menu(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    await state.clear()
    tpl = battle["template"] or DEFAULT_TEMPLATE
    text = (
        f"🧩 Шаблон анкеты — сейчас {'свой' if battle['template'] else 'стандартный'}.\n\n"
        f"Пример для участника №1:\n\n{render_template(tpl, 1, '@username')}\n\n"
        "Новый шаблон применяется к заявкам, поданным после изменения."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Стандартный шаблон", style="success", callback_data=f"epd:{battle['id']}")],
        [btn("✍️ Свой шаблон", style="primary", callback_data=f"epc:{battle['id']}")],
        [btn("⬅️ Назад", callback_data=f"ed:{battle['id']}")],
    ])
    await c.answer()
    await show(c, text, kb)


@router.callback_query(F.data.startswith("epd:"))
async def cb_edit_tpl_standard(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    await state.clear()
    await db.update_battle(battle["id"], c.from_user.id, template=None)
    await c.answer("Шаблон: стандартный")
    view = await edit_menu_view(battle["id"], c.from_user.id, "✅ Установлен стандартный шаблон.")
    if view:
        await show(c, *view)


@router.callback_query(F.data.startswith("epc:"))
async def cb_edit_tpl_custom(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    await state.clear()
    await state.set_state(Flow.edit_tpl)
    await state.update_data(battle_id=battle["id"])
    await c.answer()
    await show(c, CUSTOM_TEMPLATE_HELP, edit_back_kb(battle["id"], back="ep"))


@router.message(Flow.edit_tpl, F.text)
async def got_edit_tpl(m: Message, state: FSMContext):
    battle_id = (await state.get_data()).get("battle_id", 0)
    tpl, error, cleaned = normalize_template(m.text)
    if error:
        return await m.answer("❌ " + error, reply_markup=edit_back_kb(battle_id, back="ep"))
    await state.update_data(edit_template=tpl)
    text = "👀 Так будет выглядеть подпись (пример для участника №1):\n\n" + render_template(tpl, 1, "@username")
    if cleaned:
        text += "\n\nℹ️ Скобки вокруг юза убраны автоматически."
    text += "\n\nСохранить этот шаблон?"
    await m.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Сохранить", style="success", callback_data=f"epk:{battle_id}")],
        [btn("✏️ Изменить", callback_data=f"epc:{battle_id}")],
        [btn("⬅️ Назад", callback_data=f"ep:{battle_id}")],
    ]))


@router.message(Flow.edit_tpl)
async def edit_tpl_not_text(m: Message):
    await m.answer("Пришли шаблон текстом.")


@router.callback_query(F.data.startswith("epk:"))
async def cb_edit_tpl_save(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    data = await state.get_data()
    tpl = data.get("edit_template")
    if not tpl or data.get("battle_id") != battle["id"]:
        return await c.answer("Сессия устарела — пришли шаблон заново.", show_alert=True)
    await db.update_battle(battle["id"], c.from_user.id, template=tpl)
    await state.clear()
    await c.answer("Шаблон сохранён")
    view = await edit_menu_view(battle["id"], c.from_user.id, "✅ Свой шаблон сохранён.")
    if view:
        await show(c, *view)


# --- дедлайн
@router.callback_query(F.data.startswith("el:"))
async def cb_edit_deadline(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    await state.clear()
    await state.set_state(Flow.edit_deadline)
    await state.update_data(battle_id=battle["id"])
    tz = await user_tz(c.from_user.id)
    deadline = bget(battle, "deadline_at")
    text = (
        f"⏰ Сейчас: {fmt_dt(deadline, tz) if deadline else 'без таймера'}\n\n"
        f"Пришли новое время завершения. Часовой пояс: {tz_label(tz)}.\n"
        "Примеры: 25.12 18:00 · завтра 20:00 · через 3 часа"
    )
    await c.answer()
    await show(c, text, edit_back_kb(
        battle["id"], extra=[[btn("⏱ Убрать таймер", callback_data=f"elx:{battle['id']}")]]))


@router.message(Flow.edit_deadline, F.text)
async def got_edit_deadline(m: Message, state: FSMContext):
    battle_id = (await state.get_data()).get("battle_id", 0)
    tz = await user_tz(m.from_user.id)
    ts, error = parse_deadline(m.text, tz)
    if error:
        return await m.answer("❌ " + error, reply_markup=edit_back_kb(battle_id))
    if not await db.update_battle(battle_id, m.from_user.id, deadline_at=ts):
        await state.clear()
        return await m.answer("Баттл не найден.")
    await state.clear()
    battle = await db.get_battle(battle_id)
    note = f"✅ Приём заявок закончится {fmt_dt(ts, tz)}."
    if status_of(battle) != "active":
        note += "\nБаттл сейчас не принимает заявки — чтобы открыть приём, нажми «Возобновить приём» в карточке."
    await reply_edit_menu(m, battle_id, m.from_user.id, note)


@router.message(Flow.edit_deadline)
async def edit_deadline_not_text(m: Message):
    await m.answer("Напиши время текстом (например, завтра 20:00).")


@router.callback_query(F.data.startswith("elx:"))
async def cb_edit_deadline_clear(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    await state.clear()
    await db.update_battle(battle["id"], c.from_user.id, deadline_at=None)
    await c.answer("Таймер убран")
    view = await edit_menu_view(battle["id"], c.from_user.id, "✅ Таймер убран.")
    if view:
        await show(c, *view)


# --- цвет кнопки
@router.callback_query(F.data.startswith("es:"))
async def cb_edit_style(c: CallbackQuery):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    current = STYLES.get(bget(battle, "button_style", "default"), STYLES["default"])[0]
    text = f"🎨 Цвет кнопки «Принять участие» — сейчас: {current}\n\nВыбери новый цвет."
    await c.answer()
    await call_with_style_fallback(
        True, lambda styled: show(c, text, style_kb(f"ess:{battle['id']}:", f"ed:{battle['id']}", styled)))


@router.callback_query(F.data.startswith("ess:"))
async def cb_edit_style_set(c: CallbackQuery):
    _, bid, key = c.data.split(":")
    if key not in STYLES:
        return await c.answer()
    battle = await _own_battle(c, bid)
    if battle is None:
        return
    await db.update_battle(battle["id"], c.from_user.id, button_style=None if key == "default" else key)
    await c.answer("Цвет изменён")
    note = f"✅ Цвет кнопки: {STYLES[key][0]}."
    if battle["announce_message_id"]:
        note += " В опубликованном анонсе цвет обновится после «🔄 Обновить анонс»."
    view = await edit_menu_view(battle["id"], c.from_user.id, note)
    if view:
        await show(c, *view)


# ───────────────────────── анонс баттла в канал ─────────────────────────

async def announce_view(bot: Bot, battle_id: int, owner_id: int, note: str = ""):
    b = await db.get_battle_full(battle_id)
    if b is None or b["owner_id"] != owner_id or status_of(b) == "deleted":
        return None
    back = [btn("⬅️ К баттлу", callback_data=f"mb:{b['id']}")]
    if not effective_channel(b):
        return (
            "📣 Анонс баттла\n\nУ баттла нет канала. Привяжи канал в карточке баттла (кнопка «📢 Канал»).",
            InlineKeyboardMarkup(inline_keyboard=[back]),
        )
    has_photo = bool(b["announce_photo"])
    published = bool(b["announce_message_id"])
    _, truncated = announce_text(b, has_photo)
    text = (note + "\n\n" if note else "") + (
        f"📣 Анонс баттла «{b['title']}» (#{b['id']})\n\n"
        f"Канал: {where_label(b['channel_id'], b['channel_title'])}\n"
        f"Фото: {'✅ прикреплено' if has_photo else 'нет'}\n"
        f"Статус: {'опубликован ✅' if published else 'ещё не публиковался'}\n"
        f"Кнопка: {STYLES.get(bget(b, 'button_style', 'default'), STYLES['default'])[0]}\n\n"
        "В пост попадут заголовок, описание и кнопка «Принять участие» — она ведёт в бота "
        "сразу к участию в этом баттле."
    )
    if published and (b["announce_photo"] or None) != (bget(b, "announce_posted_photo") or None):
        text += "\n\n⚠️ Фото изменилось после публикации — нажми «🔄 Обновить анонс»."
    if truncated:
        text += (
            f"\n\n⚠️ Подпись к фото ограничена {CAPTION_LIMIT} символами — описание в посте будет сокращено. "
            "Без фото текст поместится целиком."
        )
    rows = [[btn("🖼 Заменить фото" if has_photo else "🖼 Прикрепить фото",
                 style=None if has_photo else "success", callback_data=f"anp:{b['id']}")]]
    if has_photo:
        rows.append([btn("🗑 Убрать фото", style="danger", callback_data=f"anpx:{b['id']}")])
    rows.append([btn("👁 Предпросмотр", callback_data=f"anv:{b['id']}")])
    if published:
        rows.append([btn("🔄 Обновить анонс", style="primary", callback_data=f"anu:{b['id']}")])
        rows.append([btn("📤 Опубликовать новый пост", callback_data=f"anx:{b['id']}")])
        text += "\n\n«Обновить анонс» правит уже опубликованный пост, «новый пост» создаёт ещё один."
    else:
        rows.append([btn("📤 Опубликовать в канал", style="success" if has_photo else "primary",
                         callback_data=f"anx:{b['id']}")])
    rows.append(back)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def finished_markup(label: str = "🏁 Баттл завершён") -> InlineKeyboardMarkup:
    """Неактивная кнопка вместо «Принять участие»: callback_data не может быть пустым, поэтому «fin»."""
    return InlineKeyboardMarkup(inline_keyboard=[[btn(label, callback_data="fin")]])


def announce_markup(battle, username: str, styled: bool) -> InlineKeyboardMarkup:
    status = status_of(battle)
    if status != "active":  # завершённый/отменённый баттл — кнопка участия неактивна
        return finished_markup("🚫 Баттл отменён" if status == "cancelled" else "🏁 Баттл завершён")
    style = style_value(bget(battle, "button_style")) if styled else None
    # В каналах кастомные эмодзи на кнопках недоступны — обычный эмодзи
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("🎁 Принять участие", style=style, url=f"https://t.me/{username}?start=battle_{battle['id']}"),
    ]])


@router.callback_query(F.data == "fin")
async def cb_finished_button(c: CallbackQuery):
    await c.answer("Приём заявок завершён", show_alert=True)


async def set_announce_markup(bot: Bot, battle, markup: InlineKeyboardMarkup) -> bool | None:
    """Меняет клавиатуру исходного поста анонса. None — поста нет, True/False — получилось или нет."""
    message_id = bget(battle, "announce_message_id")
    chat_id = bget(battle, "announce_chat_id") or effective_channel(battle)
    if not message_id or not chat_id:
        return None
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=markup)
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return True
        logging.warning("Не удалось поменять кнопку анонса %s/%s: %s", chat_id, message_id, e)
    except TelegramAPIError as e:
        logging.warning("Не удалось поменять кнопку анонса %s/%s: %s", chat_id, message_id, e)
    return False


async def reply_to_announce(bot: Bot, battle, html: str) -> bool:
    """Пишет в канал ОТВЕТОМ на исходный пост анонса (announce_message_id); если реплай не вышел
    (пост удалён, ошибка Telegram) — обычным сообщением без реплая. True — сообщение ушло."""
    channel = effective_channel(battle)
    if channel is None:
        return False
    message_id = bget(battle, "announce_message_id")
    announce_chat = bget(battle, "announce_chat_id") or channel
    attempts = []
    if message_id:
        attempts.append((announce_chat, ReplyParameters(message_id=message_id)))
    attempts.append((channel, None))  # фолбэк: без реплая
    for chat_id, reply in attempts:
        try:
            await try_html(lambda t, pm: bot.send_message(chat_id, t, parse_mode=pm, reply_parameters=reply), html)
            return True
        except TelegramAPIError as e:
            logging.warning("Сообщение в канал по баттлу %s (чат %s, reply=%s) не ушло: %s",
                            battle["id"], chat_id, bool(reply), e)
    return False


async def finalize_in_channel(bot: Bot, battle) -> tuple[bool | None, bool | None]:
    """Баттл завершён: (1) кнопка исходного анонса -> «🏁 Баттл завершён», (2) сообщение о завершении
    в канал ответом на анонс (с фолбэком на обычный пост). Ошибки логируются и не мешают закрытию.
    Возвращает (написали_в_канал, кнопка_изменена); None — неприменимо (нет канала / нет анонса)."""
    if effective_channel(battle) is None:
        return None, None
    button = await set_announce_markup(bot, battle, finished_markup())
    posted = await reply_to_announce(bot, battle, f"🏁 <b>{esc(battle['title'])}</b>\n\n{FINISHED_TEXT}")
    return posted, button


async def resume_in_channel(bot: Bot, battle) -> tuple[bool | None, bool | None]:
    """Приём возобновлён: (1) на анонсе снова рабочая кнопка участия, (2) в канал — «Приём заявок
    возобновлён, можно участвовать» ответом на анонс (фолбэк — обычный пост). (написали, кнопка)."""
    if effective_channel(battle) is None:
        return None, None
    button = None
    if bget(battle, "announce_message_id"):
        username = (await bot.me()).username
        button = await call_with_style_fallback(
            bool(style_value(bget(battle, "button_style"))),
            lambda styled: set_announce_markup(bot, battle, announce_markup(battle, username, styled)))
    posted = await reply_to_announce(
        bot, battle, f"▶️ <b>{esc(battle['title'])}</b>\n\nПриём заявок возобновлён, можно участвовать!")
    return posted, button


async def send_announce(bot: Bot, battle, username: str, target: int | str | None = None):
    """Публикует анонс (HTML) в канал или, если задан target, туда (предпросмотр в ЛС).
    Кнопка окрашивается по настройке баттла; если Telegram отвергнет style — уходит обычная кнопка.
    Возвращает (сообщение, None) или (None, исключение)."""
    target = target or effective_channel(battle)
    photo = battle["announce_photo"]
    text, _ = announce_text(battle, bool(photo))
    has_style = bool(style_value(bget(battle, "button_style")))

    async def call(styled: bool):
        kb = announce_markup(battle, username, styled)
        if photo:
            return await try_html(
                lambda t, pm: bot.send_photo(target, photo, caption=t, parse_mode=pm, reply_markup=kb), text)
        return await try_html(
            lambda t, pm: bot.send_message(target, t, parse_mode=pm, reply_markup=kb), text)

    for attempt in (1, 2):
        try:
            return await call_with_style_fallback(has_style, call), None
        except TelegramRetryAfter as e:
            if attempt == 2:
                return None, e
            await asyncio.sleep(min(e.retry_after, 15))
        except TelegramAPIError as e:
            return None, e
    return None, None


async def update_announce(bot: Bot, battle, username: str) -> tuple[str, Exception | None]:
    """Обновляет уже опубликованный анонс по announce_message_id.
    Тип поста (фото/текст) на месте не поменять, поэтому тогда — безопасный fallback: публикуем новый пост
    и удаляем старый. Возвращает ('edited' | 'unchanged' | 'reposted', None) или ('', ошибка)."""
    chat_id = bget(battle, "announce_chat_id") or effective_channel(battle)
    message_id = battle["announce_message_id"]
    photo = battle["announce_photo"]
    posted_photo = bget(battle, "announce_posted_photo")
    text, _ = announce_text(battle, bool(photo))
    has_style = bool(style_value(bget(battle, "button_style")))
    owner_id = battle["owner_id"]

    if message_id and bool(photo) == bool(posted_photo):  # тип поста тот же — правим на месте
        async def call(styled: bool):
            kb = announce_markup(battle, username, styled)
            if photo and photo != posted_photo:  # сменилось фото
                return await try_html(lambda t, pm: bot.edit_message_media(
                    media=InputMediaPhoto(media=photo, caption=t, parse_mode=pm),
                    chat_id=chat_id, message_id=message_id, reply_markup=kb), text)
            if photo:
                return await try_html(lambda t, pm: bot.edit_message_caption(
                    chat_id=chat_id, message_id=message_id, caption=t, parse_mode=pm, reply_markup=kb), text)
            return await try_html(lambda t, pm: bot.edit_message_text(
                t, chat_id=chat_id, message_id=message_id, parse_mode=pm, reply_markup=kb), text)

        try:
            await call_with_style_fallback(has_style, call)
            if photo and photo != posted_photo:
                await db.set_announce_post(battle["id"], owner_id, chat_id, message_id, photo)
            return "edited", None
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return "unchanged", None
            logging.warning("Правка анонса на месте не удалась (%s) — публикую заново", e)
        except TelegramAPIError as e:
            return "", e

    msg, error = await send_announce(bot, battle, username)
    if error is not None:
        return "", error
    new_chat = getattr(getattr(msg, "chat", None), "id", None) or effective_channel(battle)
    await db.set_announce_post(battle["id"], owner_id, new_chat, msg.message_id, photo)
    if message_id and chat_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError as e:
            logging.warning("Старый анонс (%s/%s) удалить не удалось: %s", chat_id, message_id, e)
    return "reposted", None


async def _own_battle(c: CallbackQuery, raw_id: str):
    battle = await db.get_battle(int(raw_id))
    if battle is None or battle["owner_id"] != c.from_user.id:
        await c.answer("Это не твой баттл.", show_alert=True)
        return None
    return battle


@router.callback_query(F.data.startswith("an:"))
async def cb_announce(c: CallbackQuery, state: FSMContext, bot: Bot):
    battle = await _own_battle(c, c.data[3:])
    if battle is None:
        return
    await state.clear()
    await c.answer()
    await show(c, *await announce_view(bot, battle["id"], c.from_user.id))


@router.callback_query(F.data.startswith("anp:"))
async def cb_announce_photo_ask(c: CallbackQuery, state: FSMContext):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    await state.clear()
    await state.set_state(Flow.announce_photo)
    await state.update_data(battle_id=battle["id"])
    await c.answer()
    await show(
        c,
        "🖼 Пришли фото для анонса одним сообщением (как фото, не файлом).",
        InlineKeyboardMarkup(inline_keyboard=[[btn("⬅️ Назад", callback_data=f"an:{battle['id']}")]]),
    )


@router.message(Flow.announce_photo, F.photo)
async def got_announce_photo(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    battle_id = data.get("battle_id", 0)
    if not await db.set_announce_photo(battle_id, m.from_user.id, m.photo[-1].file_id):
        await state.clear()
        return await m.answer("Баттл не найден.")
    await state.clear()
    text, kb = await announce_view(bot, battle_id, m.from_user.id, note="✅ Фото сохранено.")
    await m.answer(text, reply_markup=kb)


@router.message(Flow.announce_photo)
async def announce_photo_expected(m: Message):
    await m.answer("Нужно именно фото (не файл). Отмена — /cancel")


@router.callback_query(F.data.startswith("anpx:"))
async def cb_announce_photo_remove(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[5:])
    if battle is None:
        return
    await db.set_announce_photo(battle["id"], c.from_user.id, None)
    await c.answer("Фото убрано")
    await show(c, *await announce_view(bot, battle["id"], c.from_user.id))


@router.callback_query(F.data.startswith("anx:"))
async def cb_announce_publish(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    if not effective_channel(battle):
        return await c.answer("У баттла нет канала.", show_alert=True)
    if battle["id"] in _announcing:
        return await c.answer()
    _announcing.add(battle["id"])
    try:
        await c.answer("Публикую…")
        username = (await bot.me()).username
        msg, error = await send_announce(bot, battle, username)
        if error is not None:
            logging.error("Не удалось опубликовать анонс баттла %s в %s: %r",
                          battle["id"], effective_channel(battle), error)
            reason = short(getattr(error, "message", None) or str(error), 150)
            note = (f"❌ Не удалось опубликовать: {reason}\n"
                    "Проверь, что бот — админ канала с правом публикации.")
        else:
            chat_id = getattr(getattr(msg, "chat", None), "id", None) or effective_channel(battle)
            await db.set_announce_post(battle["id"], c.from_user.id, chat_id, msg.message_id,
                                       battle["announce_photo"])
            note = "✅ Анонс опубликован в канале."
        await show(c, *await announce_view(bot, battle["id"], c.from_user.id, note=note))
    finally:
        _announcing.discard(battle["id"])


@router.callback_query(F.data.startswith("anu:"))
async def cb_announce_update(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    if not battle["announce_message_id"]:
        return await c.answer("Анонс ещё не публиковался.", show_alert=True)
    if battle["id"] in _announcing:
        return await c.answer()
    _announcing.add(battle["id"])
    try:
        await c.answer("Обновляю…")
        username = (await bot.me()).username
        result, error = await update_announce(bot, battle, username)
        if error is not None:
            logging.error("Не удалось обновить анонс баттла %s: %r", battle["id"], error)
            reason = short(getattr(error, "message", None) or str(error), 150)
            note = f"❌ Не удалось обновить анонс: {reason}\nПроверь права бота в канале."
        else:
            note = {
                "edited": "✅ Пост в канале обновлён.",
                "unchanged": "ℹ️ Пост уже актуален — менять нечего.",
                "reposted": ("♻️ Этот пост нельзя было изменить на месте (например, сменился тип: текст ↔ фото), "
                             "поэтому опубликован новый, а старый удалён (если получилось)."),
            }[result]
        await show(c, *await announce_view(bot, battle["id"], c.from_user.id, note=note))
    finally:
        _announcing.discard(battle["id"])


@router.callback_query(F.data.startswith("anv:"))
async def cb_announce_preview(c: CallbackQuery, bot: Bot):
    battle = await _own_battle(c, c.data[4:])
    if battle is None:
        return
    await c.answer()
    username = (await bot.me()).username
    msg, error = await send_announce(bot, battle, username, target=c.from_user.id)
    if error is not None:
        logging.error("Предпросмотр анонса баттла %s не отправился: %r", battle["id"], error)
        reason = short(getattr(error, "message", None) or str(error), 150)
        return await c.message.answer(f"❌ Не удалось показать предпросмотр: {reason}")
    await c.message.answer("👆 Так будет выглядеть пост в канале.")


# ───────────────────────── анкета участника ─────────────────────────

_chat_cache: dict = {}  # канал -> (время, название, ссылка) — чтобы не дёргать get_chat на каждого участника


async def channel_link(bot: Bot, ref) -> tuple[str | None, str | None]:
    """(название, ссылка для кнопки «Перейти в канал») — публичный @username или invite_link, если он есть."""
    cached = _chat_cache.get(ref)
    if cached and time.time() - cached[0] < 600:
        return cached[1], cached[2]
    try:
        chat = await bot.get_chat(ref)
    except TelegramAPIError:
        return None, None
    username = getattr(chat, "username", None)
    url = f"https://t.me/{username}" if username else getattr(chat, "invite_link", None)
    _chat_cache[ref] = (time.time(), chat.title, url)
    return chat.title, url


async def subscription_gate(bot: Bot, battle, user_id: int):
    """None — можно участвовать; иначе (текст, клавиатура) с просьбой подписаться на канал баттла."""
    ref = effective_channel(battle)
    if ref is None:
        return None
    try:
        member = await bot.get_chat_member(ref, user_id)
    except TelegramAPIError as e:
        # Бот не админ канала / канал недоступен — не блокируем участников из-за настроек организатора
        logging.warning("Не удалось проверить подписку user=%s на %s (%s) — проверка пропущена", user_id, ref, e)
        return None
    if member.status in ("creator", "administrator", "member") or (
            member.status == "restricted" and getattr(member, "is_member", False)):
        return None
    title, url = await channel_link(bot, ref)
    text = (
        f"📢 Чтобы участвовать в баттле «{battle['title']}», подпишись на канал"
        f"{f' «{title}»' if title else ''}, а затем нажми «Я подписался»."
    )
    rows = []
    if url:
        rows.append([btn("📢 Перейти в канал", url=url)])
    rows.append([btn("✅ Я подписался", style="success", callback_data=f"chk:{battle['id']}")])
    rows.append([btn("Отмена / В меню", callback_data="menu:home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def enter_battle(target: Message, state: FSMContext, bot: Bot, battle, user_id: int,
                       card: bool = False) -> None:
    """Вход в баттл: сначала проверка подписки, потом ожидание фото."""
    gate = await subscription_gate(bot, battle, user_id)
    if gate:
        await state.clear()
        return await target.answer(gate[0], reply_markup=gate[1])
    await begin_photo(target, state, battle, card)


async def begin_photo(target: Message, state: FSMContext, battle, card: bool = False) -> None:
    await state.set_state(Flow.photo)
    await state.update_data(battle_id=battle["id"])
    text = (battle_intro_html(battle, await deadline_line(battle)) + "\n\n") if card else ""
    text += "📸 Отправь своё фото одним сообщением.\n\nОтмена — /cancel"
    await try_html(lambda t, pm: target.answer(t, parse_mode=pm), text)


@router.callback_query(F.data.startswith("fill:"))
async def cb_fill_battle(c: CallbackQuery, state: FSMContext, bot: Bot):
    battle = await db.get_battle(int(c.data.split(":")[1]))
    entry = await existing_entry(battle, c.from_user.id)
    if entry is not None:
        await c.answer()
        return await show_my_entry(c.message, battle, entry)
    problem = await battle_problem(battle, c.from_user.id)
    if problem:
        return await c.answer(problem, show_alert=True)
    await c.answer()
    await enter_battle(c.message, state, bot, battle, c.from_user.id)


@router.callback_query(F.data.startswith("chk:"))
async def cb_check_subscription(c: CallbackQuery, state: FSMContext, bot: Bot):
    battle = await db.get_battle(int(c.data[4:]))
    problem = await battle_problem(battle, c.from_user.id)
    if problem:
        return await c.answer(problem, show_alert=True)
    if await subscription_gate(bot, battle, c.from_user.id):
        return await c.answer("Подписка не найдена. Подпишись на канал и нажми кнопку ещё раз.", show_alert=True)
    await c.answer("Подписка подтверждена ✅")
    await begin_photo(c.message, state, battle, card=True)


@router.message(Flow.code, F.text)
async def got_code(m: Message, state: FSMContext, bot: Bot):
    battle_id = parse_battle_id(m.text)
    if battle_id is None:
        return await m.answer("Не смог распознать код. Пример: 105, battle_105 или ссылка t.me/...")
    battle = await db.get_battle(battle_id)
    entry = await existing_entry(battle, m.from_user.id)
    if entry is not None:
        await state.clear()
        return await show_my_entry(m, battle, entry)
    problem = await battle_problem(battle, m.from_user.id)
    if problem:
        return await m.answer(problem + "\nПопробуй другой код или /cancel.")
    await enter_battle(m, state, bot, battle, m.from_user.id, card=True)


@router.message(Flow.code)
async def code_not_text(m: Message):
    await m.answer("Пришли ID, код или ссылку текстом. Отмена — /cancel")


# ───────────────────────── приём фото ─────────────────────────

async def post_work_to_channel(bot: Bot, chat_id: int | str, photo_id: str, caption: str):
    """Публикует работу в канал (обычный текст подписи). Возвращает (сообщение, None) или (None, ошибка)."""
    for attempt in (1, 2):
        try:
            return await bot.send_photo(chat_id, photo_id, caption=caption), None
        except TelegramRetryAfter as e:
            if attempt == 2:
                return None, e
            await asyncio.sleep(min(e.retry_after, 15))  # фото не ушло, повтор безопасен
        except TelegramAPIError as e:
            return None, e
    return None, None


async def post_to_channel(bot: Bot, chat_id: int | str, photo_id: str, caption: str) -> Exception | None:
    """Совместимая обёртка: только ошибка (или None при успехе)."""
    _, error = await post_work_to_channel(bot, chat_id, photo_id, caption)
    return error


async def save_post(battle, user_id: int, posted, channel, caption: str) -> None:
    """Сохраняет id опубликованного поста и подпись — по ним пост правится при бане."""
    chat_id = getattr(getattr(posted, "chat", None), "id", None) or (channel if isinstance(channel, int) else None)
    await db.set_participant_post(battle["id"], user_id, chat_id, posted.message_id, caption)


def build_dm_caption(base: str, has_channel: bool, statuses: list[str]) -> tuple[str, str | None]:
    """Карточка заявки для ЛС организатора -> (простой текст, HTML или None).
    С каналом: заявка в цитате <blockquote>, под ней — НЕ цитируемые жирные статусы.
    Без канала: обычный текст (плюс статус модерации, если он есть)."""
    tail = "\n".join(statuses)
    if not has_channel:
        text = fit(base, CAPTION_LIMIT - (2 + u16len(tail) if statuses else 0))
        return (text + (f"\n\n{tail}" if statuses else ""), None)
    quote = fit(base, CAPTION_LIMIT - 2 - u16len(tail))
    html = f"<blockquote>{esc(quote)}</blockquote>"
    plain = quote
    if statuses:
        html += "\n\n" + "\n".join(f"<b>{esc(s)}</b>" for s in statuses)
        plain += f"\n\n{tail}"
    return plain, html


def moderation_kb(battle_id: int, user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("✅ Одобрить", style="success", callback_data=f"ap:{battle_id}:{user_id}"),
        btn("❌ Отклонить", style="danger", callback_data=f"rj:{battle_id}:{user_id}"),
    ]])


async def send_dm(bot: Bot, owner_id: int, photo_id: str, plain_caption: str, html_caption: str | None,
                  reply_markup: InlineKeyboardMarkup | None = None):
    """Карточка заявки организатору. HTML (цитата) с фолбэком на обычный текст."""
    if html_caption:
        try:
            return await bot.send_photo(owner_id, photo_id, caption=html_caption, parse_mode="HTML",
                                        reply_markup=reply_markup)
        except TelegramBadRequest as e:
            logging.warning("HTML-подпись для ЛС отклонена (%s), шлю обычным текстом", e)
    return await bot.send_photo(owner_id, photo_id, caption=plain_caption, reply_markup=reply_markup)


def confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Отправить", style="success", callback_data="subok"), btn("🔄 Переделать", callback_data="subredo")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ])


@router.message(Flow.photo, F.photo)
@router.message(Flow.confirm, F.photo)
async def got_photo(m: Message, state: FSMContext):
    """Фото получено — показываем предпросмотр анкеты (номер, юз, шаблон, фото), заявку не отправляем."""
    data = await state.get_data()
    battle = await db.get_battle(data.get("battle_id", 0))
    problem = await battle_problem(battle, m.from_user.id)
    if problem:
        await state.clear()
        return await m.answer(problem)
    photo_id = m.photo[-1].file_id
    num = await db.next_number(battle["id"])
    base = render_template(battle["template"] or DEFAULT_TEMPLATE, num, fit(user_label(m.from_user), 64))
    await state.update_data(photo_id=photo_id)
    await state.set_state(Flow.confirm)
    await m.answer_photo(photo_id, caption=fit(base, CAPTION_LIMIT))
    text = (
        "👆 Так будет выглядеть твоя анкета: номер, юз, шаблон и фото.\n"
        "Номер предварительный — окончательный присваивается при отправке."
    )
    if bget(battle, "moderation", 0):
        text += "\nЗаявка сначала попадёт к организатору на модерацию."
    await m.answer(text + "\n\nВсё верно?", reply_markup=confirm_kb())


_submitting: set[int] = set()  # защита от двойного нажатия «Отправить»


@router.callback_query(F.data == "subredo")
async def cb_redo(c: CallbackQuery, state: FSMContext):
    battle_id = (await state.get_data()).get("battle_id")
    if not battle_id:
        await state.clear()
        return await c.answer("Сессия устарела — начни заново.", show_alert=True)
    await state.set_state(Flow.photo)
    await state.update_data(photo_id=None)
    await c.answer()
    await c.message.answer("📸 Пришли другое фото одним сообщением.\n\nОтмена — /cancel")


@router.callback_query(F.data == "subok")
async def cb_submit(c: CallbackQuery, state: FSMContext, bot: Bot):
    uid = c.from_user.id
    if uid in _submitting:
        return await c.answer()
    _submitting.add(uid)
    try:
        data = await state.get_data()
        battle_id, photo_id = data.get("battle_id"), data.get("photo_id")
        if not battle_id or not photo_id:
            await state.clear()
            return await c.answer("Сессия устарела — начни заново.", show_alert=True)
        battle = await db.get_battle(battle_id)
        problem = await battle_problem(battle, uid)
        if problem:
            await state.clear()
            await c.answer()
            return await c.message.answer(problem)
        gate = await subscription_gate(bot, battle, uid)  # подписаться могли и отписаться
        if gate:
            await state.clear()
            await c.answer()
            return await c.message.answer(gate[0], reply_markup=gate[1])
        await c.answer()
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        await submit_application(c.message, state, bot, battle, c.from_user, photo_id)
    finally:
        _submitting.discard(uid)


@router.message(Flow.confirm)
async def confirm_hint(m: Message):
    await m.answer("Нажми «Отправить» или «Переделать» под анкетой — либо пришли другое фото.")


async def submit_application(target: Message, state: FSMContext, bot: Bot, battle, user, photo_id: str) -> None:
    label = user_label(user)
    flagged = await blacklist_flag(battle, user.id)  # организатор включил глобальный ЧС, а участник в нём
    moderated = bool(bget(battle, "moderation", 0)) or flagged
    num = await db.add_participant(battle["id"], user.id, label,
                                   "pending" if moderated else "approved", photo_id)
    if num is None:
        await state.clear()
        return await target.answer("⚠️ Ты уже подал заявку в этот баттл.")

    base = render_template(battle["template"] or DEFAULT_TEMPLATE, num, fit(label, 64))
    channel = effective_channel(battle)

    # published: None — в канал сейчас не публикуем; True/False — результат публикации
    published = None
    statuses: list[str] = []
    if flagged:
        statuses.append(STATUS_BLACKLIST)  # в канал не сразу: сначала решение организатора
    if moderated:
        statuses.append(STATUS_PENDING)  # в канал уйдёт только после одобрения
    elif channel is not None:
        # Канал — первым: так в карточку организатора попадает итоговый статус публикации.
        caption = fit(base, CAPTION_LIMIT)
        posted, error = await post_work_to_channel(bot, channel, photo_id, caption)
        published = error is None
        if posted is not None:
            await save_post(battle, user.id, posted, channel, caption)
        if error is not None:
            logging.error("Не удалось опубликовать участника №%s баттла %s в канале %s: %r",
                          num, battle["id"], channel, error)
        statuses.append(STATUS_OK if published else STATUS_FAIL)

    plain, html = build_dm_caption(base, channel is not None, statuses)
    try:
        await send_dm(bot, battle["owner_id"], photo_id, plain, html,
                      moderation_kb(battle["id"], user.id) if moderated else None)
    except TelegramAPIError:
        logging.exception("Не удалось доставить заявку организатору %s", battle["owner_id"])
        if published:
            # Анкета уже в канале: заявку не откатываем, иначе повтор участника дал бы дубль в канале.
            pass
        else:
            await db.delete_participant(battle["id"], user.id)
            await state.clear()
            return await target.answer("😔 Не удалось передать заявку организатору. Попробуй позже.")

    await state.clear()
    if moderated:
        await target.answer(
            f"✅ Заявка отправлена организатору на модерацию. Предварительный номер: №{num}.\n"
            "Мы сообщим, когда она будет рассмотрена."
        )
    else:
        await target.answer(f"✅ Заявка принята! Твой номер в баттле «{battle['title']}»: №{num}")

    if published is False:
        try:
            await bot.send_message(
                battle["owner_id"],
                f"⚠️ Участник №{num} (баттл #{battle['id']}) принят, но не опубликован в канале.\n"
                "Проверь, что бот — админ канала с правом публикации "
                "(профиль → Мои фотобаттлы → 📢 Канал).",
            )
        except TelegramAPIError:
            logging.exception("Не удалось уведомить организатора об ошибке канала")


# ───── замена фото участником
async def existing_entry(battle, user_id: int):
    """Заявка участника в АКТИВНОМ баттле (чтобы показать его карточку вместо «уже подал заявку»).
    Забаненным карточка не показывается."""
    if battle is None or status_of(battle) != "active":
        return None
    deadline = bget(battle, "deadline_at")
    if deadline and deadline <= time.time():
        return None
    part = await db.get_participant(battle["id"], user_id)
    return part if part is not None and part["status"] != "banned" else None


async def replace_problem(battle, part) -> str | None:
    """Почему сейчас нельзя заменить фото (или None)."""
    if battle is None or status_of(battle) != "active":
        return "Баттл завершён — менять фото уже нельзя."
    deadline = bget(battle, "deadline_at")
    if deadline and deadline <= time.time():
        return "Баттл завершён — менять фото уже нельзя."
    if not bget(battle, "allow_photo_replace", 0):
        return "Организатор не разрешил замену фото в этом баттле."
    if part is None:
        return "Заявка не найдена."
    if part["status"] == "banned":
        return "Ты забанен в этом баттле."
    if part["status"] != "approved":
        return "Заявка ещё на модерации — замена фото пока недоступна."
    if bget(part, "is_censored", 0):
        return "Организатор скрыл твоё фото — заменить его нельзя."
    if bget(part, "pending_photo_id"):
        return "Прошлая замена ещё ждёт решения организатора."
    return None


async def show_my_entry(target: Message, battle, part) -> None:
    """Карточка заявки участника + кнопка «🔄 Заменить фото» (если замена разрешена и баттл не завершён)."""
    num = part["participant_number"]
    caption = part["caption"] or render_template(
        battle["template"] or DEFAULT_TEMPLATE, num, fit(part["label"] or f"id:{part['user_id']}", 64))
    photo = part["photo_id"] or bget(part, "original_photo_file_id")
    if photo:
        try:
            await target.answer_photo(photo, caption=fit(caption, CAPTION_LIMIT))
        except TelegramAPIError as e:
            logging.warning("Не удалось показать фото заявки участнику: %s", e)
    status_text = {"approved": "✅ принята", "pending": "⏳ на модерации"}.get(part["status"], part["status"])
    lines = [f"📋 Твоя заявка №{num} в баттле «{battle['title']}»", f"Статус: {status_text}"]
    if bget(part, "is_censored", 0):
        lines.append("🖼 Организатор скрыл твоё фото в канале.")
    if bget(part, "pending_photo_id"):
        lines.append("⏳ Замена фото ждёт решения организатора.")
    rows = []
    if bget(battle, "allow_photo_replace", 0):
        if await replace_problem(battle, part) is None:
            rows.append([btn("🔄 Заменить фото", style="primary", callback_data=f"rph:{battle['id']}")])
        elif part["status"] == "pending":
            lines.append("Замена фото станет доступна после одобрения заявки.")
    rows.append([btn("⬅️ В меню", callback_data="menu:home")])
    await target.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def apply_photo_change(bot: Bot, battle, part, new_id: str) -> tuple[bool, str]:
    """Применяет новое фото: edit_message_media в посте канала (подпись и комментарий сохраняются),
    затем БД (photo_id, original_photo_file_id, current_photo_file_id). При ошибке БД не меняется."""
    message_id = part["channel_message_id"]
    if message_id and part["caption"]:
        chat_id = part["channel_chat_id"] or effective_channel(battle)
        text, parse_mode = compose_post_caption(part["caption"], comment=bget(part, "admin_comment"))
        try:
            await edit_post_media(bot, chat_id, message_id, new_id, text, parse_mode)
        except TelegramBadRequest as e:
            if "not modified" not in str(e).lower():
                logging.error("Замена фото в посте %s/%s не удалась: %s", chat_id, message_id, e)
                return False, _err_text(e)
        except TelegramAPIError as e:
            logging.error("Замена фото в посте %s/%s не удалась: %s", chat_id, message_id, e)
            return False, _err_text(e)
    await db.apply_photo_replacement(battle["id"], part["user_id"], new_id)
    return True, ""


@router.callback_query(F.data.startswith("rph:"))
async def cb_replace_photo(c: CallbackQuery, state: FSMContext):
    battle = await db.get_battle(int(c.data[4:]))
    part = await db.get_participant(battle["id"], c.from_user.id) if battle else None
    problem = await replace_problem(battle, part)
    if problem:
        return await c.answer(problem, show_alert=True)
    await state.clear()
    await state.set_state(Flow.replace_photo)
    await state.update_data(battle_id=battle["id"])
    await c.answer()
    await c.message.answer(
        "🔄 Пришли новое фото одним сообщением (как фото, не файлом).\n"
        "Пока замена не применена, в посте остаётся старое фото.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn("Отмена / В меню", style="danger", callback_data="menu:home")]]),
    )


@router.message(Flow.replace_photo, F.photo)
async def got_replacement_photo(m: Message, state: FSMContext, bot: Bot):
    battle = await db.get_battle((await state.get_data()).get("battle_id", 0))
    part = await db.get_participant(battle["id"], m.from_user.id) if battle else None
    problem = await replace_problem(battle, part)
    await state.clear()
    if problem:
        return await m.answer("⚠️ " + problem)
    new_id = m.photo[-1].file_id
    if bget(battle, "photo_replace_approval", 1):
        await db.set_pending_photo(battle["id"], m.from_user.id, new_id)
        if not await send_replacement_request(bot, battle, part, new_id):
            await db.clear_pending_photo(battle["id"], m.from_user.id)
            return await m.answer("😔 Не удалось отправить заявку на замену организатору. Попробуй позже.")
        return await m.answer("⏳ Новое фото отправлено организатору на одобрение. "
                              "Пока он не решит, в посте остаётся старое фото.")
    ok, error = await apply_photo_change(bot, battle, part, new_id)
    if not ok:
        try:
            await bot.send_message(battle["owner_id"],
                                   f"⚠️ Участник №{part['participant_number']} (баттл #{battle['id']}) заменил фото, "
                                   f"но в канале пост не обновился: {error}")
        except TelegramAPIError:
            pass
        return await m.answer("😔 Не удалось заменить фото в канале. Попробуй позже.")
    await m.answer("✅ Фото заменено.")
    try:  # сообщаем организатору, что фото сменилось без одобрения
        await bot.send_photo(
            battle["owner_id"], new_id,
            caption=f"🔄 Участник №{part['participant_number']} ({part['label'] or part['user_id']}) "
                    f"заменил фото в баттле «{battle['title']}».")
    except TelegramAPIError as e:
        logging.warning("Не удалось уведомить организатора о замене фото: %s", e)


@router.message(Flow.replace_photo)
async def replacement_not_photo(m: Message):
    await m.answer("Нужно именно фото (не файл). Отмена — /cancel")


async def send_replacement_request(bot: Bot, battle, part, new_id: str) -> bool:
    """Заявка на замену организатору: «Было» / «Стало» + кнопки одобрить / отклонить."""
    owner_id = battle["owner_id"]
    old = part["photo_id"]
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        btn("✅ Одобрить замену", style="success", callback_data=f"ra:{battle['id']}:{part['user_id']}"),
        btn("❌ Отклонить", style="danger", callback_data=f"rr:{battle['id']}:{part['user_id']}"),
    ]])
    try:
        if old:
            await bot.send_media_group(owner_id, [InputMediaPhoto(media=old, caption="Было (сейчас в посте)"),
                                                  InputMediaPhoto(media=new_id, caption="Стало (новое фото)")])
        else:
            await bot.send_photo(owner_id, new_id, caption="Новое фото")
        await bot.send_message(
            owner_id,
            f"🔄 Заявка на замену фото: участник №{part['participant_number']} "
            f"({part['label'] or part['user_id']}), баттл «{battle['title']}».\nОдобрить замену?",
            reply_markup=kb)
        return True
    except TelegramAPIError as e:
        logging.error("Не удалось отправить организатору заявку на замену фото: %s", e)
        return False


_replacing: set[tuple[int, int]] = set()  # защита от двойного клика по «Одобрить замену»


@router.callback_query(F.data.startswith("ra:"))
async def cb_replace_approve(c: CallbackQuery, bot: Bot):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    key = (battle["id"], part["user_id"])
    new_id = bget(part, "pending_photo_id")
    if not new_id:
        await c.answer("Заявка на замену уже обработана.", show_alert=True)
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        return
    if part["status"] != "approved" or bget(part, "is_censored", 0):
        return await c.answer("Сейчас заменить фото нельзя (заявка забанена, скрыта или на модерации).",
                              show_alert=True)
    if key in _replacing:
        return await c.answer()
    _replacing.add(key)
    try:
        ok, error = await apply_photo_change(bot, battle, part, new_id)
        if not ok:
            await c.answer("Не удалось применить замену", show_alert=True)
            return await c.message.answer(
                f"⚠️ Telegram не дал заменить фото в канале: {error}\n"
                "Заявка на замену осталась — попробуй одобрить ещё раз.")
        await c.answer("Замена одобрена ✅")
        try:
            await c.message.edit_text("✅ Замена фото одобрена и применена.", reply_markup=None)
        except TelegramAPIError:
            pass
        await _notify_user(bot, part["user_id"],
                           f"✅ Организатор одобрил замену фото в баттле «{battle['title']}».")
    finally:
        _replacing.discard(key)


@router.callback_query(F.data.startswith("rr:"))
async def cb_replace_reject(c: CallbackQuery, bot: Bot):
    res = await _part_target(c, c.data[3:])
    if res is None:
        return
    battle, part = res
    if not await db.clear_pending_photo(battle["id"], part["user_id"]):
        await c.answer("Заявка на замену уже обработана.", show_alert=True)
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        return
    await c.answer("Замена отклонена ❌")
    try:
        await c.message.edit_text("❌ Замена фото отклонена.", reply_markup=None)
    except TelegramAPIError:
        pass
    await _notify_user(bot, part["user_id"],
                       f"❌ Организатор отклонил замену фото в баттле «{battle['title']}». В посте осталось прежнее фото.")


async def sync_channel_post(bot: Bot, battle, part) -> None:
    """Свежеопубликованный пост приводим к состоянию из БД: заглушка вместо скрытого фото + подпись."""
    censored = bool(bget(part, "is_censored", 0))
    photo = CENSORED_PHOTO_FILE_ID if censored and CENSORED_PHOTO_FILE_ID else (
        part["original_photo_file_id"] or part["photo_id"])
    text, parse_mode = compose_post_caption(
        part["caption"], banned=part["status"] == "banned", ban_reason=part["ban_reason"],
        censored=censored, censored_reason=bget(part, "censored_reason"), comment=bget(part, "admin_comment"))
    chat_id = part["channel_chat_id"] or effective_channel(battle)
    try:
        await edit_post_media(bot, chat_id, part["channel_message_id"], photo, text, parse_mode)
    except TelegramAPIError as e:
        logging.warning("Не удалось синхронизировать пост %s/%s: %s", chat_id, part["channel_message_id"], e)


# ───── модерация заявок
async def _moderation_target(c: CallbackQuery, raw: str):
    """Разбор «battle_id:user_id» + проверка, что кнопку нажал владелец баттла."""
    try:
        battle_id, user_id = (int(x) for x in raw.split(":"))
    except ValueError:
        await c.answer()
        return None
    battle = await db.get_battle(battle_id)
    if battle is None or battle["owner_id"] != c.from_user.id:
        await c.answer("Это не твой баттл.", show_alert=True)
        return None
    return battle, user_id


async def edit_dm_card(message: Message, plain: str, html: str | None) -> None:
    """Обновляет подпись карточки заявки в ЛС организатора и убирает кнопки модерации."""
    empty = InlineKeyboardMarkup(inline_keyboard=[])
    try:
        if html:
            await try_html(lambda t, pm: message.edit_caption(caption=t, parse_mode=pm, reply_markup=empty), html)
        else:
            await message.edit_caption(caption=plain, reply_markup=empty)
    except TelegramAPIError as e:
        logging.warning("Не удалось обновить карточку заявки: %s", e)


async def _notify_user(bot: Bot, user_id: int, text: str) -> bool:
    try:
        await bot.send_message(user_id, text)
        return True
    except TelegramAPIError as e:
        logging.warning("Не удалось уведомить участника %s: %s", user_id, e)
        return False


@router.callback_query(F.data.startswith("ap:"))
async def cb_approve(c: CallbackQuery, bot: Bot):
    res = await _moderation_target(c, c.data[3:])
    if res is None:
        return
    battle, user_id = res
    part = await db.get_participant(battle["id"], user_id)
    if part is None or not await db.set_participant_status(battle["id"], user_id, "approved", expect="pending"):
        await c.answer("Заявка уже обработана или не найдена.", show_alert=True)
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        return
    await c.answer("Одобрено ✅")
    num = part["participant_number"]
    base = render_template(battle["template"] or DEFAULT_TEMPLATE, num, fit(part["label"] or f"id:{user_id}", 64))
    channel = effective_channel(battle)
    statuses = ([STATUS_BLACKLIST] if await blacklist_flag(battle, user_id) else []) + [STATUS_APPROVED]
    if channel is not None:  # публикация в канал — только после одобрения
        error = RuntimeError("нет file_id фото заявки")
        if part["photo_id"]:
            caption = fit(base, CAPTION_LIMIT)
            posted, error = await post_work_to_channel(bot, channel, part["photo_id"], caption)
            if posted is not None:
                await save_post(battle, user_id, posted, channel, caption)
                fresh = await db.get_participant(battle["id"], user_id)
                if bget(fresh, "is_censored", 0) or bget(fresh, "admin_comment"):
                    await sync_channel_post(bot, battle, fresh)
        if error is not None:
            logging.error("Не удалось опубликовать одобренную заявку №%s баттла %s: %r", num, battle["id"], error)
        statuses.append(STATUS_OK if error is None else STATUS_FAIL)
    plain, html = build_dm_caption(base, channel is not None, statuses)
    await edit_dm_card(c.message, plain, html)
    await _notify_user(bot, user_id, f"✅ Твоя заявка №{num} в баттле «{battle['title']}» одобрена!")


@router.callback_query(F.data.startswith("rj:"))
async def cb_reject(c: CallbackQuery, bot: Bot):
    res = await _moderation_target(c, c.data[3:])
    if res is None:
        return
    battle, user_id = res
    part = await db.get_participant(battle["id"], user_id)
    flagged = await blacklist_flag(battle, user_id)
    if part is None or not await db.reject_participant(battle["id"], user_id):
        await c.answer("Заявка уже обработана или не найдена.", show_alert=True)
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        return
    await c.answer("Отклонено ❌")
    base = render_template(battle["template"] or DEFAULT_TEMPLATE, part["participant_number"],
                           fit(part["label"] or f"id:{user_id}", 64))
    statuses = ([STATUS_BLACKLIST] if flagged else []) + [STATUS_REJECTED]
    plain, html = build_dm_caption(base, effective_channel(battle) is not None, statuses)
    await edit_dm_card(c.message, plain, html)
    await _notify_user(
        bot, user_id,
        f"❌ Твоя заявка в баттле «{battle['title']}» отклонена организатором.\n"
        "Ты можешь подать заявку заново, если приём ещё открыт.",
    )


@router.message(Flow.photo)
async def photo_expected(m: Message):
    await m.answer("Нужно именно фото (не файл). Отмена — /cancel")


# ───────────────────────── админ-панель: ТОЛЬКО ПРОСМОТР ─────────────────────────
# Здесь нет ни одной записи в БД и ни одного действия над баттлами (модерация, удаление, закрытие,
# правка голосов). Состояние входа — в памяти процесса: после перезапуска бота нужен новый вход.

class ErrorCounter(logging.Handler):
    """Считает записи WARNING и ERROR в логах за скользящие сутки (с момента запуска бота)."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.errors: deque = deque(maxlen=5000)
        self.warnings: deque = deque(maxlen=5000)

    def emit(self, record: logging.LogRecord) -> None:
        (self.errors if record.levelno >= logging.ERROR else self.warnings).append(record.created)

    def counts(self, window: int = 86400) -> tuple[int, int]:
        cutoff = time.time() - window
        return (sum(1 for t in self.errors if t >= cutoff), sum(1 for t in self.warnings if t >= cutoff))


ERROR_COUNTER = ErrorCounter()
_admin_sessions: dict[int, float] = {}                # user_id -> когда истекает сессия
_admin_fails: dict[int, tuple[int, float]] = {}       # user_id -> (неверных подряд, блокировка до)


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def admin_session_active(user_id: int, touch: bool = True) -> bool:
    """Сессия жива? При touch каждое действие продлевает её на TTL (выход — по простою)."""
    expires = _admin_sessions.get(user_id)
    if not expires or expires < time.time():
        _admin_sessions.pop(user_id, None)
        return False
    if touch:
        _admin_sessions[user_id] = time.time() + ADMIN_SESSION_TTL
    return True


def admin_lock_left(user_id: int) -> int:
    """Сколько секунд ещё действует блокировка после неверных кодов (0 — нет блокировки)."""
    left = _admin_fails.get(user_id, (0, 0.0))[1] - time.time()
    return int(left) + 1 if left > 0 else 0


def admin_register_fail(user_id: int) -> tuple[int, int]:
    """Неверный код: (осталось попыток, секунд блокировки — если лимит исчерпан)."""
    count, until = _admin_fails.get(user_id, (0, 0.0))
    if until and until <= time.time():
        count = 0
    count += 1
    if count >= ADMIN_MAX_ATTEMPTS:
        _admin_fails[user_id] = (0, time.time() + ADMIN_LOCK_SECONDS)
        return 0, ADMIN_LOCK_SECONDS
    _admin_fails[user_id] = (count, 0.0)
    return ADMIN_MAX_ATTEMPTS - count, 0


def pin_matches(candidate: str) -> bool:
    """Сравнение без утечки по времени. Сам PIN нигде не логируется и не выводится."""
    return bool(ADMIN_PIN) and hmac.compare_digest(candidate.encode(), ADMIN_PIN.encode())


def fmt_short(ts: int | None, tz: str) -> str:
    return datetime.fromtimestamp(ts, get_zone(tz)).strftime("%d.%m %H:%M") if ts else "—"


def _minutes(seconds: int) -> str:
    return f"{max(1, (seconds + 59) // 60)} мин"


def admin_kb(current: str) -> InlineKeyboardMarkup:
    """Синие — переключение срезов, зелёная — обновить, красная — выйти."""
    def tab(label: str, key: str) -> InlineKeyboardButton:
        return btn(("• " if current == key else "") + label, style="primary", callback_data=f"adm:{key}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [tab("📊 Обзор", "o"), tab("🟢 Активные", "a"), tab("🗄 Архив", "h")],
        [btn("🔄 Обновить", style="success", callback_data=f"adm:r:{current}")],
        [btn("🚪 Выйти", style="danger", callback_data="adm:x")],
    ])


async def admin_view(user_id: int, slice_key: str) -> tuple[str, InlineKeyboardMarkup]:
    """Экран статистики (HTML). Только SELECT-агрегаты, без побочных эффектов."""
    tz = (await db.peek_user_tz(user_id)) or DEFAULT_TZ  # только SELECT: панель ничего не создаёт в БД
    now = datetime.now(get_zone(tz))
    day_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    week_start = int(time.time()) - 7 * 86400
    stamp = f"обновлено {now:%H:%M:%S} ({tz_label(tz)})"
    counts = await db.admin_battle_counts()
    active, cancelled, deleted = counts.get("active", 0), counts.get("cancelled", 0), counts.get("deleted", 0)
    finished = await db.admin_finished_stats(day_start, week_start)

    if slice_key == "a":
        by_channel = await db.admin_active_by_channel()
        recent = await db.admin_battles("active", 10)
        lines = [f"🔐 <b>Админ-панель</b> · только просмотр\n🟢 <b>Активные баттлы</b> · {stamp}", "",
                 f"Всего активных: <b>{active}</b>"]
        if by_channel:
            lines += ["", "По каналам:"]
            lines += [f"• {esc(where_label(r['channel_id'], r['title']))} — {r['n']}" for r in by_channel]
        if recent:
            lines += ["", "Последние (до 10):"]
            for b in recent:
                due = f" — до {fmt_short(b['deadline_at'], tz)}" if b["deadline_at"] else ""
                lines.append(f"#{b['id']} «{esc(short(b['title'], 30))}» — 👥 {b['participants_count']}{due}")
            if active > len(recent):
                lines.append(f"… и ещё {active - len(recent)}")
        else:
            lines += ["", "Активных баттлов нет."]
    elif slice_key == "h":
        recent = await db.admin_battles("finished", 10, recent_finished=True)
        lines = [f"🔐 <b>Админ-панель</b> · только просмотр\n🗄 <b>Архив</b> · {stamp}", "",
                 f"🏁 Завершено всего: <b>{finished['total']}</b>",
                 f"   сегодня: {finished['today']} · за 7 дней: {finished['week']}"]
        if finished["unknown"]:
            lines.append(f"   без даты завершения (старые): {finished['unknown']}")
        lines += [f"🚫 Отменено: {cancelled}", f"🗑 Удалено: {deleted}"]
        if recent:
            lines += ["", "Последние завершённые (до 10):"]
            lines += [f"#{b['id']} «{esc(short(b['title'], 30))}» — 👥 {b['participants_count']} — "
                      f"{fmt_short(b['finished_at'], tz)}" for b in recent]
    else:
        slice_key = "o"
        people = await db.admin_participant_stats()
        organizers = await db.admin_organizers_count()
        errors, warnings = ERROR_COUNTER.counts()
        lines = [f"🔐 <b>Админ-панель</b> · только просмотр\n📊 <b>Обзор</b> · {stamp}", "",
                 "<b>Баттлы</b>",
                 f"🟢 Активных: <b>{active}</b>",
                 f"🏁 Завершённых: <b>{finished['total']}</b> (сегодня: {finished['today']} · за 7 дней: {finished['week']})",
                 f"🚫 Отменённых: {cancelled} · 🗑 удалённых: {deleted}",
                 f"Организаторов: {organizers}", "",
                 "<b>Участники</b>",
                 f"Заявок всего: <b>{people['total']}</b> (уникальных людей: {people['users']})",
                 f"✅ одобрено {people['approved']} · ⏳ на модерации {people['pending']} · 🚫 забанено {people['banned']}",
                 f"🏆 победителей {people['winners']} · 🖼 скрытых фото {people['censored']} · "
                 f"🔄 замен на рассмотрении {people['replacements']}", "",
                 "<b>Голоса</b>",
                 "🗳 Бот голоса не хранит — реакции считаются в каналах, поэтому счётчика голосов нет.", "",
                 "<b>Ошибки за 24 ч</b> (с запуска бота)",
                 f"❌ ошибок: {errors} · ⚠️ предупреждений: {warnings}"]
    return "\n".join(lines), admin_kb(slice_key)


async def _admin_back_to_profile(c: CallbackQuery) -> None:
    text, kb = await profile_view(c.from_user.id)
    await show(c, text, kb, html=True)


@router.callback_query(F.data == "adm")
async def cb_admin_enter(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not is_admin(uid):  # для остальных кнопки нет, а поддельный callback ничего не даёт
        return await c.answer("Недоступно.", show_alert=True)
    if not ADMIN_PIN:
        return await c.answer("Код доступа не настроен: задай переменную окружения ADMIN_PIN.", show_alert=True)
    if admin_session_active(uid):
        await c.answer()
        text, kb = await admin_view(uid, "o")
        return await show(c, text, kb, html=True)
    left = admin_lock_left(uid)
    if left:
        return await c.answer(f"Слишком много неверных попыток. Повтори через {_minutes(left)}.", show_alert=True)
    await state.clear()
    await state.set_state(Flow.admin_pin)
    await c.answer()
    await show(
        c,
        "🔐 Админ-панель (только просмотр)\n\nВведи код доступа одним сообщением. "
        "Я постараюсь сразу удалить его из чата.",
        InlineKeyboardMarkup(inline_keyboard=[[btn("⬅️ Отмена", callback_data="menu:profile")]]),
    )


@router.message(Flow.admin_pin, F.text)
async def got_admin_pin(m: Message, state: FSMContext):
    uid = m.from_user.id
    candidate = (m.text or "").strip()
    try:  # PIN не должен оставаться в истории чата — удаляем при любом исходе
        await m.delete()
    except TelegramAPIError as e:
        logging.warning("Не удалось удалить сообщение с кодом доступа: %s", type(e).__name__)
    if not is_admin(uid) or not ADMIN_PIN:
        await state.clear()
        return
    left = admin_lock_left(uid)
    if left:
        await state.clear()
        return await m.answer(f"Слишком много неверных попыток. Повтори через {_minutes(left)}.")
    if pin_matches(candidate):
        _admin_fails.pop(uid, None)
        _admin_sessions[uid] = time.time() + ADMIN_SESSION_TTL
        await state.clear()
        text, kb = await admin_view(uid, "o")
        return await answer_html(m, text, kb)
    remaining, lock = admin_register_fail(uid)
    if lock:
        await state.clear()
        return await m.answer(f"❌ Неверный код. Вход заблокирован на {_minutes(lock)}.")
    await m.answer(f"❌ Неверный код. Осталось попыток: {remaining}.")


@router.message(Flow.admin_pin)
async def admin_pin_not_text(m: Message):
    await m.answer("Нужен текст с кодом доступа. Отмена — /cancel")


@router.callback_query(F.data.startswith("adm:"))
async def cb_admin(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not is_admin(uid):
        return await c.answer("Недоступно.", show_alert=True)
    parts = c.data.split(":")
    action = parts[1] if len(parts) > 1 else "o"
    if action == "x":  # выход из админ-сессии
        _admin_sessions.pop(uid, None)
        await state.clear()
        await c.answer("Вы вышли из админ-панели")
        return await _admin_back_to_profile(c)
    if not admin_session_active(uid):
        await c.answer("Сессия истекла — войди снова.", show_alert=True)
        return await _admin_back_to_profile(c)
    refresh = action == "r"
    slice_key = (parts[2] if refresh and len(parts) > 2 else action)
    await c.answer("Обновлено ✅" if refresh else None)
    text, kb = await admin_view(uid, slice_key if slice_key in ("o", "a", "h") else "o")
    await show(c, text, kb, html=True)


# ───────────────────────── запуск ─────────────────────────

async def announce_finish(bot: Bot, battle) -> None:
    """Баттл закрыт по таймеру: реплай на анонс в канале + неактивная кнопка, затем сообщаем организатору."""
    fresh = await db.get_battle(battle["id"]) or battle
    posted, button = await finalize_in_channel(bot, fresh)
    text = f"⏰ Баттл «{battle['title']}» (#{battle['id']}) завершён по таймеру — приём заявок закрыт."
    if posted is True:
        text += "\nВ канал отправлено сообщение о завершении."
    elif posted is False:
        text += "\n⚠️ Не удалось написать в канал — проверь права бота."
    if button is False:
        text += "\n⚠️ Кнопку в анонсе изменить не удалось (пост удалён или нет прав)."
    try:
        await bot.send_message(battle["owner_id"], text)
    except TelegramAPIError as e:
        logging.warning("Не удалось уведомить организатора %s о завершении баттла: %s", battle["owner_id"], e)


async def close_expired(bot: Bot, now_ts: int | None = None) -> int:
    """Закрывает просроченные баттлы. Возвращает, сколько закрыто."""
    now = int(time.time() if now_ts is None else now_ts)
    closed = 0
    for battle in await db.expired_battles(now):
        try:
            if not await db.finish_if_expired(battle["id"], now):  # уже закрыт другим проходом
                continue
            closed += 1
            await announce_finish(bot, battle)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка при завершении баттла %s", battle["id"])
    return closed


async def deadline_loop(bot: Bot) -> None:
    """Фоновая задача: раз в DEADLINE_CHECK_SECONDS закрывает баттлы с наступившим дедлайном."""
    while True:
        try:
            await close_expired(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка фоновой проверки дедлайнов")
        await asyncio.sleep(DEADLINE_CHECK_SECONDS)


async def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger().addHandler(ERROR_COUNTER)  # счётчик WARNING/ERROR для админ-панели
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (см. .env.example)")
    logging.info("DB_PATH=%s | aiogram: icon_custom_emoji_id=%s, style=%s | CHANNEL_ID по умолчанию: %s",
                 DB_PATH, HAS_ICON, HAS_STYLE, CHANNEL_ID)
    logging.info("CENSORED_PHOTO_FILE_ID: %s", "задан" if CENSORED_PHOTO_FILE_ID else "НЕ задан (скрытие фото недоступно)")
    check_buttons()
    await db.init(DB_PATH)
    bot = Bot(BOT_TOKEN)
    bot.session.middleware(StyleFallbackMiddleware())  # цветные кнопки: откат на обычные при отказе API
    dp = Dispatcher()
    dp.include_router(router)
    try:
        await bot.set_my_commands(BOT_COMMANDS)
    except TelegramAPIError:
        logging.exception("Не удалось зарегистрировать команды (set_my_commands)")
    loop_task = asyncio.create_task(deadline_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        loop_task.cancel()
        try:
            await loop_task
        except asyncio.CancelledError:
            pass
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

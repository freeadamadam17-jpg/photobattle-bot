import asyncio
import json
import logging
import os
import re
from html import escape as _html_escape
from html import unescape as _html_unescape

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from aiogram.utils.text_decorations import html_decoration
from dotenv import load_dotenv

import db

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
START_PHOTO = os.getenv("START_PHOTO", "").strip()
DB_PATH = os.getenv("DB_PATH", "battles.db")

# ID кастомных (премиум) эмодзи для кнопок. Пустое значение — кнопка без кастомного эмодзи.
EMOJI_JOIN_ID = os.getenv("EMOJI_JOIN_ID", "5427009714745517609").strip()
EMOJI_CREATE_ID = os.getenv("EMOJI_CREATE_ID", "5397916757333654639").strip()
EMOJI_PROFILE_ID = os.getenv("EMOJI_PROFILE_ID", "5373012449597335010").strip()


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
_custom_ok = HAS_ICON and bool(EMOJI_JOIN_ID or EMOJI_CREATE_ID or EMOJI_PROFILE_ID)
_custom_logged = False

PAGE_SIZE = 25      # участников на странице
LIST_LIMIT = 30     # баттлов в списке «Мои фотобаттлы»
MAX_TITLE = 50      # заголовок баттла
MAX_DESC = 1000     # описание баттла
MAX_TEMPLATE = 500  # свой шаблон анкеты
CAPTION_LIMIT = 1024    # лимит подписи к фото в Telegram
MESSAGE_LIMIT = 4096    # лимит обычного сообщения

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
    title = State()           # создание, шаг 1: заголовок
    desc = State()            # создание, шаг 2: описание
    place = State()           # создание, шаг 3: «Где публиковать?»
    tpl = State()             # создание, шаг 4: выбор шаблона
    tpl_text = State()        # создание: ждём текст своего шаблона
    channel = State()         # ждём канал для привязки (в data: mode = create|battle)
    announce_photo = State()  # ждём фото для анонса (в data лежит battle_id)


# ───────────────────────── тексты кнопок ─────────────────────────

_JUNK = re.compile("[\u200b-\u200f\u202a-\u202e\u2060\ufeff\x00-\x1f\x7f]")


def clean_btn_text(text: str) -> str:
    """Схлопывает пробелы/переводы строк и убирает невидимый мусор (variation selector не трогаем)."""
    text = re.sub(r"\s+", " ", text or "")
    return _JUNK.sub("", text).strip()


def short(text: str, n: int = 32) -> str:
    text = clean_btn_text(text)
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def btn(text: str, **kw) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=clean_btn_text(text), **kw)


def mk_btn(text: str, fallback_emoji: str, emoji_id: str, custom: bool, **kw) -> InlineKeyboardButton:
    """Кнопка с кастомным эмодзи (без обычного в тексте) или обычная с fallback-эмодзи."""
    text = clean_btn_text(text)
    if custom and HAS_ICON and emoji_id:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=emoji_id, **kw)
    return InlineKeyboardButton(text=f"{fallback_emoji} {text}", **kw)


def menu_kb(custom: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [mk_btn("Принять участие", "🎁", EMOJI_JOIN_ID, custom, callback_data="menu:fill")],
        [mk_btn("Создать фотобаттл", "➕", EMOJI_CREATE_ID, custom, callback_data="menu:create")],
        [mk_btn("Профиль", "👤", EMOJI_PROFILE_ID, custom, callback_data="menu:profile")],
    ])


def join_kb(battle_id: int, custom: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [mk_btn("Принять участие", "🎁", EMOJI_JOIN_ID, custom, callback_data=f"fill:{battle_id}")],
    ])


def _kb_debug(kb: InlineKeyboardMarkup | None):
    if kb is None:
        return "—"
    return [(b.text, getattr(b, "icon_custom_emoji_id", None)) for row in kb.inline_keyboard for b in row]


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


async def send_with_emoji_fallback(build_kb, send):
    """build_kb(custom) -> клавиатура, send(kb) -> корутина отправки.
    Сначала пробуем кастомные эмодзи; при ошибке логируем причину и шлём обычные — меню не падает."""
    global _custom_ok, _custom_logged
    if _custom_ok:
        kb = None
        try:
            kb = build_kb(True)
            result = await send(kb)
            if not _custom_logged:
                _custom_logged = True
                logging.info("Кнопки с кастомными эмодзи успешно отправлены: %s", _kb_debug(kb))
            return result
        except (TelegramAPIError, ValueError, TypeError) as e:
            logging.warning(
                "Кастомные эмодзи на кнопках отклонены: %s: %s | кнопки: %s",
                type(e).__name__, getattr(e, "message", None) or e, _kb_debug(kb),
            )
            result = await send(build_kb(False))
            if isinstance(e, TelegramBadRequest):
                # Telegram отверг клавиатуру (нет Premium у владельца бота / неверный ID) — не мучаем дальше
                _custom_ok = False
                logging.warning("Кастомные эмодзи отключены до перезапуска бота, меню идёт с обычными эмодзи")
            return result
    return await send(build_kb(False))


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
    кастомные эмодзи — HTML без кастомных эмодзи, затем простой текст. Прочие ошибки пробрасываются."""
    attempts = [(html_text, "HTML")]
    no_emoji = strip_custom_emoji(html_text)
    if no_emoji != html_text:
        attempts.append((no_emoji, "HTML"))
    attempts.append((html_to_plain(html_text), None))
    last = None
    for text, parse_mode in attempts:
        try:
            return await send(text, parse_mode)
        except TelegramBadRequest as e:
            if not any(h in str(e).lower() for h in _MARKUP_ERR_HINTS):
                raise
            logging.warning("Telegram отклонил разметку (%s), пробую упрощённый вариант", e)
            last = e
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


async def battle_problem(battle, user_id: int) -> str | None:
    if battle is None:
        return "❌ Баттл с таким ID не найден."
    if not battle["is_active"]:
        return "🔒 Приём заявок в этот баттл закрыт."
    if await db.is_participant(battle["id"], user_id):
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


def battle_intro_html(battle) -> str:
    """Что видит участник при входе в баттл: заголовок + описание (с форматированием)."""
    desc, ents = battle_desc(battle)
    return intro_html(battle["title"], desc, ents)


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

    await send_with_emoji_fallback(menu_kb, send)


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена / В меню", callback_data="menu:home")]])


# ───────────────────────── /start ─────────────────────────

@router.message(CommandStart(deep_link=True))
async def start_ref(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    args = command.args or ""
    if not args.startswith("battle_"):
        return await send_menu(m)
    battle = await db.get_battle(parse_battle_id(args) or 0)
    problem = await battle_problem(battle, m.from_user.id)
    if problem:
        await m.answer(problem)
        return await send_menu(m)
    text = battle_intro_html(battle)
    await send_with_emoji_fallback(
        lambda custom: join_kb(battle["id"], custom),
        lambda kb: try_html(lambda t, pm: m.answer(t, reply_markup=kb, parse_mode=pm), text),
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
    created, joined = await db.stats(user_id)
    text = (
        "👤 Профиль\n\n"
        f"Создано баттлов: {created}\n"
        f"Принято участий: {joined}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("📂 Мои фотобаттлы", callback_data="ml")],
        [btn("⬅️ В меню", callback_data="menu:home")],
    ])
    return text, kb


@router.callback_query(F.data == "menu:profile")
async def cb_profile(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = await profile_view(c.from_user.id)
    await show(c, text, kb)


# ───────── создание баттла: заголовок → описание → «Где публиковать?» → шаблон → баттл ─────────

@router.callback_query(F.data == "menu:create")
async def cb_create(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Flow.title)
    await c.answer()
    await c.message.answer(
        f"Шаг 1/4. Введи заголовок баттла (до {MAX_TITLE} символов), например:\n"
        "ФОТО БАТЛ НА 100 ЗВЁЗД\n\n"
        "Его увидят участники при входе в баттл.",
        reply_markup=cancel_kb(),
    )


@router.message(Flow.title, F.text)
async def got_title(m: Message, state: FSMContext):
    title = re.sub(r"\s+", " ", m.text).strip()
    if not title or len(title) > MAX_TITLE:
        return await m.answer(
            f"Заголовок должен быть от 1 до {MAX_TITLE} символов (сейчас {len(title)}). Попробуй короче.",
            reply_markup=cancel_kb(),
        )
    # Баттл ещё НЕ создаём: всё хранится только в данных FSM
    await state.update_data(new_title=title, new_desc=None, new_desc_entities=None)
    await state.set_state(Flow.desc)
    await m.answer(
        f"Шаг 2/4. Введи описание баттла (до {MAX_DESC} символов): условия, призы, правила.\n\n"
        "Форматирование Telegram сохранится: жирный, курсив, подчёркнутый, зачёркнутый, цитата, "
        "спойлер, ссылки и эмодзи.\n\n"
        "Можно пропустить кнопкой ниже.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn("⏭ Пропустить", callback_data="skipdesc")],
            [btn("Отмена / В меню", callback_data="menu:home")],
        ]),
    )


@router.message(Flow.title)
async def title_not_text(m: Message):
    await m.answer("Нужен текстовый заголовок.", reply_markup=cancel_kb())


async def go_place(target: Message, state: FSMContext, bot: Bot, user_id: int) -> None:
    data = await state.get_data()
    await state.set_state(Flow.place)
    text, kb = await place_view(bot, user_id, data["new_title"])
    await target.answer(text, reply_markup=kb)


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
                [btn("Отмена / В меню", callback_data="menu:home")],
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
    await go_place(m, state, bot, m.from_user.id)


@router.message(Flow.desc)
async def desc_not_text(m: Message):
    await m.answer("Нужно текстовое описание (или нажми «Пропустить» выше).", reply_markup=cancel_kb())


@router.callback_query(F.data == "skipdesc")
async def cb_skip_desc(c: CallbackQuery, state: FSMContext, bot: Bot):
    if await _need_title(c, state) is None:
        return
    await state.update_data(new_desc=None, new_desc_entities=None)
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
        rows.append([btn(f"📢 {short(ctitle or f'канал {cid}')}", callback_data=f"pc:{cid}")])
    rows.append([btn("➕ Привязать новый канал", callback_data="pn")])
    rows.append([btn("📩 Не выбирать канал (только в личку бота)", callback_data="p0")])
    rows.append([btn("Отмена / В меню", callback_data="menu:home")])

    text = f"📍 Шаг 3/4. Где публиковать анкеты баттла «{title}»?\n\n"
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
        return await c.message.answer(text, reply_markup=kb)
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
        f"🧩 Шаг 4/4. Шаблон анкеты для баттла «{data['new_title']}»\n\n"
        "Так выглядит стандартный шаблон (пример для участника №1):\n\n"
        f"{preview}\n\n"
        "Выбери стандартный или создай свой."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Стандартный шаблон", callback_data="tstd")],
        [btn("✍️ Свой шаблон", callback_data="tcus")],
        [btn("⬅️ Назад к выбору канала", callback_data="pback")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ])
    await target.answer(text, reply_markup=kb)


async def finish_create(target: Message, state: FSMContext, bot: Bot, user_id: int,
                        template: str | None) -> None:
    data = await state.get_data()
    title, desc = data["new_title"], data.get("new_desc")
    desc_json = data.get("new_desc_entities")
    channel_id, channel_title = data.get("new_channel"), data.get("new_channel_title")
    battle_id = await db.create_battle(user_id, title, channel_id, desc, template, desc_json)
    await state.clear()
    username = (await bot.me()).username
    text = f"✅ Баттл создан!\n\nЗаголовок: {esc(title)}\n"
    if desc:
        text += f"Описание:\n{rich_html(desc, entities_from_json(desc_json), limit=300)[0]}\n\n"
    text += (
        f"ID баттла: {battle_id}\n"
        f"Публикация: {esc(where_label(channel_id, channel_title))}\n"
        f"Шаблон: {'свой' if template else 'стандартный'}\n\n"
        f"Ссылка для участников:\nhttps://t.me/{username}?start=battle_{battle_id}\n\n"
        "Управлять баттлом можно в профиле → «Мои фотобаттлы»."
    )
    rows = []
    if channel_id or CHANNEL_ID:
        rows.append([btn("📣 Анонс в канал", callback_data=f"an:{battle_id}")])
    rows.append([btn("⬅️ В меню", callback_data="menu:home"), btn("➕ Создать ещё", callback_data="menu:create")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await try_html(lambda t, pm: target.answer(t, reply_markup=kb, parse_mode=pm), text)


@router.callback_query(F.data == "tstd")
async def cb_tpl_standard(c: CallbackQuery, state: FSMContext, bot: Bot):
    uid = c.from_user.id
    if uid in _creating:
        return await c.answer()
    _creating.add(uid)
    try:
        if await _need_title(c, state) is None:
            return
        await c.answer()
        await finish_create(c.message, state, bot, uid, None)
    finally:
        _creating.discard(uid)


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
        [btn("✅ Создать баттл", callback_data="tok")],
        [btn("✏️ Изменить шаблон", callback_data="tcus")],
        [btn("Отмена / В меню", callback_data="menu:home")],
    ]))


@router.message(Flow.tpl_text)
async def template_not_text(m: Message):
    await m.answer("Пришли шаблон текстом. Отмена — /cancel")


@router.callback_query(F.data == "tok")
async def cb_tpl_ok(c: CallbackQuery, state: FSMContext, bot: Bot):
    uid = c.from_user.id
    if uid in _creating:
        return await c.answer()
    _creating.add(uid)
    try:
        if await _need_title(c, state) is None:
            return
        template = (await state.get_data()).get("new_template")
        if not template:
            return await c.answer("Сначала пришли текст шаблона.", show_alert=True)
        await c.answer()
        await finish_create(c.message, state, bot, uid, template)
    finally:
        _creating.discard(uid)


@router.message(Flow.tpl)
async def tpl_hint(m: Message):
    await m.answer("Выбери вариант кнопками выше или нажми «Отмена / В меню».")


# ───────────────────────── привязка канала ─────────────────────────

def channel_nav_kb(mode: str, battle_id: int | None = None, bound: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if mode == "create":
        rows.append([btn("⬅️ Назад к выбору", callback_data="pback")])
        rows.append([btn("Отмена / В меню", callback_data="menu:home")])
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
    battles = await db.owner_battles(user_id, LIST_LIMIT)
    rows: list[list[InlineKeyboardButton]] = []
    text = (note + "\n\n" if note else "") + "📂 Мои фотобаттлы\n\n"
    if not battles:
        text += "У тебя пока нет баттлов."
        rows.append([btn("➕ Создать фотобаттл", callback_data="menu:create")])
    else:
        text += "🟢 приём открыт, 🔴 закрыт\n\n"
        lines = []
        for b in battles:
            icon = "🟢" if b["is_active"] else "🔴"
            lines.append(
                f"{icon} #{b['id']} «{short(b['title'], 40)}» — "
                f"{where_label(b['channel_id'], b['channel_title'])} — 👥 {b['participants_count']}"
            )
            rows.append([btn(f"{icon} #{b['id']} {short(b['title'], 28)}", callback_data=f"mb:{b['id']}")])
        text += "\n".join(lines)
        if len(battles) == LIST_LIMIT:
            text += f"\n\nПоказаны последние {LIST_LIMIT}."
        text += "\n\nВыбери баттл для управления."
    rows.append([btn("👤 В профиль", callback_data="menu:profile"), btn("⬅️ В меню", callback_data="menu:home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def battle_card(bot: Bot, battle_id: int, owner_id: int):
    """Карточка баттла. Текст — HTML (описание с форматированием), показывать с html=True."""
    b = await db.get_battle_full(battle_id)
    if b is None or b["owner_id"] != owner_id:
        return None
    username = (await bot.me()).username
    status = "🟢 Приём открыт" if b["is_active"] else "🔴 Приём закрыт"
    has_channel = bool(b["channel_id"] or CHANNEL_ID)
    lines = [f"📂 Баттл «{esc(b['title'])}»", ""]
    desc, ents = battle_desc(b)
    if desc:
        lines += ["Описание:", rich_html(desc, ents, limit=300)[0], ""]
    lines += [
        f"ID: {b['id']}",
        status,
        f"Публикация: {esc(where_label(b['channel_id'], b['channel_title']))}",
        f"Шаблон: {'свой' if b['template'] else 'стандартный'}",
        f"Участников: {b['participants_count']}",
    ]
    if has_channel:
        lines.append(f"Анонс: {'опубликован ✅' if b['announce_message_id'] else 'не публиковался'}")
    lines += ["", "Ссылка:", f"https://t.me/{username}?start=battle_{b['id']}"]
    toggle = "🔒 Закрыть приём" if b["is_active"] else "🔓 Открыть приём"
    rows = [
        [btn(f"👥 Участники ({b['participants_count']})", callback_data=f"mp:{b['id']}:0")],
        [btn(toggle, callback_data=f"mt:{b['id']}")],
        [btn("📢 Канал", callback_data=f"ch:{b['id']}")],
    ]
    if has_channel:
        rows.append([btn("📣 Анонс в канал", callback_data=f"an:{b['id']}")])
    rows += [
        [btn("🗑 Отменить / удалить баттл", callback_data=f"md:{b['id']}")],
        [btn("⬅️ Назад к списку", callback_data="ml"), btn("👤 В профиль", callback_data="menu:profile")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "ml")
async def cb_list(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = await my_battles_view(c.from_user.id)
    await show(c, text, kb)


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
    battle = await db.get_battle(int(c.data.split(":")[1]))
    if battle is None or battle["owner_id"] != c.from_user.id:
        return await c.answer("Это не твой баттл.", show_alert=True)
    new_state = not battle["is_active"]
    await db.set_active(battle["id"], c.from_user.id, new_state)
    await c.answer("Приём открыт 🟢" if new_state else "Приём закрыт 🔴")
    view = await battle_card(bot, battle["id"], c.from_user.id)
    if view:
        await show(c, *view, html=True)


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
        f"№{r['participant_number']} — {short(r['label'] or 'id:' + str(r['user_id']), 40)}"
        for r in items
    ]
    text = f"👥 Участники баттла «{battle['title']}» (#{battle['id']})\nВсего: {total}\n\n"
    text += "\n".join(lines) if lines else "Пока никто не подал заявку."
    if pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    nav = []
    if page > 0:
        nav.append(btn("◀️ Назад", callback_data=f"mp:{battle['id']}:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("Вперёд ▶️", callback_data=f"mp:{battle['id']}:{page + 1}"))
    rows = ([nav] if nav else []) + [
        [btn("⬅️ К баттлу", callback_data=f"mb:{battle['id']}"), btn("📂 К списку", callback_data="ml")],
    ]
    await c.answer()
    await show(c, text, InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("md:"))
async def cb_delete_ask(c: CallbackQuery):
    battle = await db.get_battle_full(int(c.data[3:]))
    if battle is None or battle["owner_id"] != c.from_user.id:
        return await c.answer("Это не твой баттл.", show_alert=True)
    text = (
        f"🗑 Удалить баттл «{battle['title']}» (#{battle['id']})?\n\n"
        f"Будут удалены все заявки ({battle['participants_count']}), а ссылка на баттл перестанет работать. "
        "Это действие нельзя отменить.\n\n"
        "Если нужно просто остановить приём заявок — закрой его в карточке баттла."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("🗑 Да, удалить", callback_data=f"mdy:{battle['id']}")],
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
    await show(c, text, kb)


# ───────────────────────── анонс баттла в канал ─────────────────────────

async def announce_view(bot: Bot, battle_id: int, owner_id: int, note: str = ""):
    b = await db.get_battle_full(battle_id)
    if b is None or b["owner_id"] != owner_id:
        return None
    back = [btn("⬅️ К баттлу", callback_data=f"mb:{b['id']}")]
    if not effective_channel(b):
        return (
            "📣 Анонс баттла\n\nУ баттла нет канала. Привяжи канал в карточке баттла (кнопка «📢 Канал»).",
            InlineKeyboardMarkup(inline_keyboard=[back]),
        )
    has_photo = bool(b["announce_photo"])
    _, truncated = announce_text(b, has_photo)
    text = (note + "\n\n" if note else "") + (
        f"📣 Анонс баттла «{b['title']}» (#{b['id']})\n\n"
        f"Канал: {where_label(b['channel_id'], b['channel_title'])}\n"
        f"Фото: {'✅ прикреплено' if has_photo else 'нет'}\n"
        f"Статус: {'опубликован ✅' if b['announce_message_id'] else 'ещё не публиковался'}\n\n"
        "В пост попадут заголовок, описание и кнопка «Принять участие» — она ведёт в бота "
        "сразу к участию в этом баттле."
    )
    if truncated:
        text += (
            f"\n\n⚠️ Подпись к фото ограничена {CAPTION_LIMIT} символами — описание в посте будет сокращено. "
            "Без фото текст поместится целиком."
        )
    if b["announce_message_id"]:
        text += "\n\nПовторная публикация создаст ещё один пост в канале."
    rows = [[btn("🖼 Заменить фото" if has_photo else "🖼 Прикрепить фото", callback_data=f"anp:{b['id']}")]]
    if has_photo:
        rows.append([btn("🗑 Убрать фото", callback_data=f"anpx:{b['id']}")])
    rows.append([btn("👁 Предпросмотр", callback_data=f"anv:{b['id']}")])
    rows.append([btn("📤 Опубликовать ещё раз" if b["announce_message_id"] else "📤 Опубликовать в канал",
                     callback_data=f"anx:{b['id']}")])
    rows.append(back)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def send_announce(bot: Bot, battle, username: str, target: int | str | None = None):
    """Публикует анонс (HTML) в канал или, если задан target, туда (предпросмотр в ЛС).
    Возвращает (сообщение, None) или (None, исключение)."""
    target = target or effective_channel(battle)
    photo = battle["announce_photo"]
    text, _ = announce_text(battle, bool(photo))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        # В каналах кастомные эмодзи на кнопках недоступны — обычный эмодзи
        btn("🎁 Принять участие", url=f"https://t.me/{username}?start=battle_{battle['id']}"),
    ]])
    for attempt in (1, 2):
        try:
            if photo:
                msg = await try_html(
                    lambda t, pm: bot.send_photo(target, photo, caption=t, parse_mode=pm, reply_markup=kb), text)
            else:
                msg = await try_html(
                    lambda t, pm: bot.send_message(target, t, parse_mode=pm, reply_markup=kb), text)
            return msg, None
        except TelegramRetryAfter as e:
            if attempt == 2:
                return None, e
            await asyncio.sleep(min(e.retry_after, 15))
        except TelegramAPIError as e:
            return None, e
    return None, None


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
            await db.set_announce_message(battle["id"], c.from_user.id, msg.message_id)
            note = "✅ Анонс опубликован в канале."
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

async def begin_photo(target: Message, state: FSMContext, battle, card: bool = False) -> None:
    await state.set_state(Flow.photo)
    await state.update_data(battle_id=battle["id"])
    text = (battle_intro_html(battle) + "\n\n") if card else ""
    text += "📸 Отправь своё фото одним сообщением.\n\nОтмена — /cancel"
    await try_html(lambda t, pm: target.answer(t, parse_mode=pm), text)


@router.callback_query(F.data.startswith("fill:"))
async def cb_fill_battle(c: CallbackQuery, state: FSMContext):
    battle = await db.get_battle(int(c.data.split(":")[1]))
    problem = await battle_problem(battle, c.from_user.id)
    if problem:
        return await c.answer(problem, show_alert=True)
    await c.answer()
    await begin_photo(c.message, state, battle)


@router.message(Flow.code, F.text)
async def got_code(m: Message, state: FSMContext):
    battle_id = parse_battle_id(m.text)
    if battle_id is None:
        return await m.answer("Не смог распознать код. Пример: 105, battle_105 или ссылка t.me/...")
    battle = await db.get_battle(battle_id)
    problem = await battle_problem(battle, m.from_user.id)
    if problem:
        return await m.answer(problem + "\nПопробуй другой код или /cancel.")
    await begin_photo(m, state, battle, card=True)


@router.message(Flow.code)
async def code_not_text(m: Message):
    await m.answer("Пришли ID, код или ссылку текстом. Отмена — /cancel")


# ───────────────────────── приём фото ─────────────────────────

async def post_to_channel(bot: Bot, chat_id: int | str, photo_id: str, caption: str) -> Exception | None:
    """Публикует анкету в канал (обычный текст подписи). Возвращает None при успехе или исключение."""
    for attempt in (1, 2):
        try:
            await bot.send_photo(chat_id, photo_id, caption=caption)
            return None
        except TelegramRetryAfter as e:
            if attempt == 2:
                return e
            await asyncio.sleep(min(e.retry_after, 15))  # фото не ушло, повтор безопасен
        except TelegramAPIError as e:
            return e
    return None


async def send_dm(bot: Bot, owner_id: int, photo_id: str, plain_caption: str, html_caption: str | None):
    """Карточка заявки организатору. HTML (цитата) с фолбэком на обычный текст."""
    if html_caption:
        try:
            return await bot.send_photo(owner_id, photo_id, caption=html_caption, parse_mode="HTML")
        except TelegramBadRequest as e:
            logging.warning("HTML-подпись для ЛС отклонена (%s), шлю обычным текстом", e)
    return await bot.send_photo(owner_id, photo_id, caption=plain_caption)


@router.message(Flow.photo, F.photo)
async def got_photo(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    battle = await db.get_battle(data.get("battle_id", 0))
    problem = await battle_problem(battle, m.from_user.id)
    if problem:
        await state.clear()
        return await m.answer(problem)

    label = user_label(m.from_user)
    num = await db.add_participant(battle["id"], m.from_user.id, label)
    if num is None:
        await state.clear()
        return await m.answer("⚠️ Ты уже подал заявку в этот баттл.")

    photo_id = m.photo[-1].file_id
    base = render_template(battle["template"] or DEFAULT_TEMPLATE, num, fit(label, 64))
    target = effective_channel(battle)

    # published: None — канала нет (только личка); True/False — результат публикации в канал
    published = None
    html_caption = None
    if target is not None:
        # Канал — первым: так в карточку организатора попадает итоговый статус публикации.
        error = await post_to_channel(bot, target, photo_id, fit(base, CAPTION_LIMIT))
        published = error is None
        if error is not None:
            logging.error(
                "Не удалось опубликовать участника №%s баттла %s в канале %s: %r",
                num, battle["id"], target, error,
            )
        status = STATUS_OK if published else STATUS_FAIL
        quote = fit(base, CAPTION_LIMIT - 2 - u16len(status))
        html_caption = f"<blockquote>{esc(quote)}</blockquote>\n\n<b>{status}</b>"
        plain_caption = f"{quote}\n\n{status}"
    else:
        plain_caption = fit(base, CAPTION_LIMIT)

    try:
        await send_dm(bot, battle["owner_id"], photo_id, plain_caption, html_caption)
    except TelegramAPIError:
        logging.exception("Не удалось доставить заявку организатору %s", battle["owner_id"])
        if published:
            # Анкета уже опубликована в канале: заявку не откатываем, иначе повторная
            # попытка участника создала бы дубль в канале.
            pass
        else:
            await db.delete_participant(battle["id"], m.from_user.id)
            await state.clear()
            return await m.answer("😔 Не удалось передать заявку организатору. Попробуй позже.")

    await state.clear()
    await m.answer(f"✅ Заявка принята! Твой номер в баттле «{battle['title']}»: №{num}")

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


@router.message(Flow.photo)
async def photo_expected(m: Message):
    await m.answer("Нужно именно фото (не файл). Отмена — /cancel")


# ───────────────────────── запуск ─────────────────────────

async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (см. .env.example)")
    logging.info("DB_PATH=%s | icon_custom_emoji_id в aiogram: %s | CHANNEL_ID по умолчанию: %s",
                 DB_PATH, HAS_ICON, CHANNEL_ID)
    check_buttons()
    await db.init(DB_PATH)
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import logging
import os
import re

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
)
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

PAGE_SIZE = 25     # участников на странице
LIST_LIMIT = 30    # баттлов в списке «Мои фотобаттлы»

router = Router()
_creating: set[int] = set()  # защита от двойного клика при создании баттла

WELCOME = "👋 Привет! Это бот для фотобаттлов.\n\nВыбери действие:"
CHANNEL_HELP = (
    "📢 Привязка канала\n\n"
    "1. Добавь бота в канал администратором с правом публикации сообщений.\n"
    "2. Пришли сюда @username канала, ссылку t.me/... или перешли любой пост из канала.\n\n"
    "Отмена — /cancel"
)


class Flow(StatesGroup):
    code = State()     # ждём ID/код/ссылку баттла
    photo = State()    # ждём фото (в data лежит battle_id)
    title = State()    # ждём название нового баттла
    place = State()    # выбор «Где публиковать?» (в data лежит new_title)
    channel = State()  # ждём канал для привязки (в data: mode = create|battle, battle_id / new_title)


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


async def show(c: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    """Редактирует текстовое сообщение с кнопкой; если нельзя (например, это фото-меню) — шлёт новое."""
    msg = c.message
    if msg is not None and getattr(msg, "text", None):
        try:
            await msg.edit_text(text, reply_markup=kb)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            logging.info("edit_text не удался (%s), шлю новое сообщение", e)
        except TelegramAPIError as e:
            logging.info("edit_text не удался (%s), шлю новое сообщение", e)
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
    text = f"🎁 Баттл «{battle['title']}» (ID {battle['id']})"
    await send_with_emoji_fallback(
        lambda custom: join_kb(battle["id"], custom),
        lambda kb: m.answer(text, reply_markup=kb),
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


# ───────────────────────── создание баттла: название → «Где публиковать?» → баттл ─────────────────────────

@router.callback_query(F.data == "menu:create")
async def cb_create(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Flow.title)
    await c.answer()
    await c.message.answer("Введи название фотобаттла (до 100 символов).", reply_markup=cancel_kb())


@router.message(Flow.title, F.text)
async def got_title(m: Message, state: FSMContext, bot: Bot):
    title = re.sub(r"\s+", " ", m.text).strip()
    if not title or len(title) > 100:
        return await m.answer("Название должно быть от 1 до 100 символов. Попробуй ещё раз.",
                              reply_markup=cancel_kb())
    # Баттл ещё НЕ создаём: название хранится только в данных FSM
    await state.update_data(new_title=title)
    await state.set_state(Flow.place)
    text, kb = await place_view(bot, m.from_user.id, title)
    await m.answer(text, reply_markup=kb)


@router.message(Flow.title)
async def title_not_text(m: Message):
    await m.answer("Нужно текстовое название.", reply_markup=cancel_kb())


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

    text = f"📍 Где публиковать анкеты баттла «{title}»?\n\n"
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


async def finish_create(target: Message, state: FSMContext, bot: Bot, user_id: int,
                        title: str, channel_id: int | None, channel_title: str | None = None) -> None:
    battle_id = await db.create_battle(user_id, title, channel_id)
    await state.clear()
    username = (await bot.me()).username
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        btn("⬅️ В меню", callback_data="menu:home"),
        btn("➕ Создать ещё", callback_data="menu:create"),
    ]])
    await target.answer(
        f"✅ Баттл создан!\n\n"
        f"Название: {title}\n"
        f"ID баттла: {battle_id}\n"
        f"Публикация: {where_label(channel_id, channel_title)}\n\n"
        f"Ссылка для участников:\nhttps://t.me/{username}?start=battle_{battle_id}\n\n"
        "Управлять баттлом можно в профиле → «Мои фотобаттлы».",
        reply_markup=kb,
    )


@router.callback_query(F.data == "p0")
async def cb_place_none(c: CallbackQuery, state: FSMContext, bot: Bot):
    uid = c.from_user.id
    if uid in _creating:
        return await c.answer()
    _creating.add(uid)
    try:
        title = await _need_title(c, state)
        if title is None:
            return
        await c.answer()
        await finish_create(c.message, state, bot, uid, title, None)
    finally:
        _creating.discard(uid)


@router.callback_query(F.data.startswith("pc:"))
async def cb_place_channel(c: CallbackQuery, state: FSMContext, bot: Bot):
    uid = c.from_user.id
    if uid in _creating:
        return await c.answer()
    _creating.add(uid)
    try:
        title = await _need_title(c, state)
        if title is None:
            return
        channel_id = int(c.data[3:])
        if channel_id not in {ch["channel_id"] for ch in await db.owner_channels(uid)}:
            return await c.answer("Этого канала нет в твоём списке.", show_alert=True)
        await c.answer()
        # права бота могли измениться с момента привязки — проверяем заново
        chat, error = await verify_channel(bot, channel_id, uid)
        if error:
            await c.message.answer(error)
            text, kb = await place_view(bot, uid, title)
            return await c.message.answer(text, reply_markup=kb)
        await db.save_channel(uid, chat.id, chat.title)
        await finish_create(c.message, state, bot, uid, title, chat.id, chat.title)
    finally:
        _creating.discard(uid)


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
    title = await _need_title(c, state)
    if title is None:
        return
    await state.set_state(Flow.place)
    await state.update_data(mode=None)
    await c.answer()
    text, kb = await place_view(bot, c.from_user.id, title)
    await c.message.answer(text, reply_markup=kb)


@router.message(Flow.place)
async def place_hint(m: Message):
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
        await show(c, *view)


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
        await state.set_state(Flow.place)
        await state.update_data(mode=None)
        await m.answer(f"✅ Канал «{chat.title}» добавлен в твой список.")
        text, kb = await place_view(bot, m.from_user.id, data["new_title"])
        return await m.answer(text, reply_markup=kb)

    await db.set_channel(battle["id"], m.from_user.id, chat.id)
    await state.clear()
    await m.answer(f"✅ Канал «{chat.title}» привязан к баттлу «{battle['title']}».")
    view = await battle_card(bot, battle["id"], m.from_user.id)
    if view:
        await m.answer(view[0], reply_markup=view[1])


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
    b = await db.get_battle_full(battle_id)
    if b is None or b["owner_id"] != owner_id:
        return None
    username = (await bot.me()).username
    status = "🟢 Приём открыт" if b["is_active"] else "🔴 Приём закрыт"
    text = (
        f"📂 Баттл «{b['title']}»\n\n"
        f"ID: {b['id']}\n"
        f"{status}\n"
        f"Публикация: {where_label(b['channel_id'], b['channel_title'])}\n"
        f"Участников: {b['participants_count']}\n\n"
        f"Ссылка:\nhttps://t.me/{username}?start=battle_{b['id']}"
    )
    toggle = "🔒 Закрыть приём" if b["is_active"] else "🔓 Открыть приём"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn(f"👥 Участники ({b['participants_count']})", callback_data=f"mp:{b['id']}:0")],
        [btn(toggle, callback_data=f"mt:{b['id']}")],
        [btn("📢 Канал", callback_data=f"ch:{b['id']}")],
        [btn("🗑 Отменить / удалить баттл", callback_data=f"md:{b['id']}")],
        [btn("⬅️ Назад к списку", callback_data="ml"), btn("👤 В профиль", callback_data="menu:profile")],
    ])
    return text, kb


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
    await show(c, *view)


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
        await show(c, *view)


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


# ───────────────────────── анкета ─────────────────────────

async def begin_photo(target: Message, state: FSMContext, battle) -> None:
    await state.set_state(Flow.photo)
    await state.update_data(battle_id=battle["id"])
    await target.answer(
        f"Баттл «{battle['title']}» найден ✅\nОтправь своё фото одним сообщением.\n\nОтмена — /cancel"
    )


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
    await begin_photo(m, state, battle)


@router.message(Flow.code)
async def code_not_text(m: Message):
    await m.answer("Пришли ID, код или ссылку текстом. Отмена — /cancel")


# ───────────────────────── приём фото ─────────────────────────

async def post_to_channel(bot: Bot, chat_id: int | str, photo_id: str, caption: str) -> Exception | None:
    """Публикует анкету в канал. Возвращает None при успехе или исключение при неудаче."""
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

    caption = (
        f"🎁 Участник №{num} 🎁\n"
        f"({label})\n\n"
        "1⭐️➜ 2 реакции💰\n\n"
        "1💸/☺️➜ 2 реакции💰"
    )
    photo_id = m.photo[-1].file_id

    # 1) Организатор — обязательная доставка. Если не ушло, откатываем заявку
    #    (в канал ещё ничего не публиковали, поэтому дублей при повторной попытке не будет).
    try:
        await bot.send_photo(battle["owner_id"], photo_id, caption=caption)
    except TelegramAPIError:
        logging.exception("Не удалось доставить заявку организатору %s", battle["owner_id"])
        await db.delete_participant(battle["id"], m.from_user.id)
        await state.clear()
        return await m.answer("😔 Не удалось передать заявку организатору. Попробуй позже.")

    await state.clear()
    await m.answer(f"✅ Заявка принята! Твой номер в баттле «{battle['title']}»: №{num}")

    # 2) Канал — best effort: ошибка не отменяет заявку и логируется отдельно.
    target = effective_channel(battle)
    if target is not None:
        error = await post_to_channel(bot, target, photo_id, caption)
        if error is not None:
            logging.error(
                "Не удалось опубликовать участника №%s баттла %s в канале %s: %r",
                num, battle["id"], target, error,
            )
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

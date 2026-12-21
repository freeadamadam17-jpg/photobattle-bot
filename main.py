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

router = Router()

WELCOME = "👋 Привет! Это бот для фотобаттлов.\n\nВыбери действие:"


class Flow(StatesGroup):
    code = State()     # ждём ID/код/ссылку баттла
    photo = State()    # ждём фото (в data лежит battle_id)
    title = State()    # ждём название нового баттла
    channel = State()  # ждём канал для привязки (в data лежит battle_id)


# ───────────────────────── кнопки и кастомные эмодзи ─────────────────────────

def mk_btn(text: str, fallback_emoji: str, emoji_id: str, custom: bool, **kw) -> InlineKeyboardButton:
    """Кнопка с кастомным эмодзи (без обычного в тексте) или обычная с fallback-эмодзи."""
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


async def send_with_emoji_fallback(build_kb, send):
    """build_kb(custom) -> клавиатура, send(kb) -> корутина отправки.
    Сначала пробуем кастомные эмодзи; при любой ошибке шлём обычные — меню не падает."""
    global _custom_ok
    if _custom_ok:
        try:
            return await send(build_kb(True))
        except (TelegramAPIError, ValueError, TypeError) as e:
            logging.warning("Кастомные эмодзи на кнопках не сработали (%s) — шлю обычные", e)
            result = await send(build_kb(False))
            if isinstance(e, TelegramBadRequest):
                # Telegram отверг клавиатуру (нет Premium у владельца бота / неверный ID) — не мучаем дальше
                _custom_ok = False
                logging.warning("Кастомные эмодзи отключены до перезапуска бота")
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


async def send_menu(m: Message) -> None:
    async def send(kb):
        if START_PHOTO:
            photo = FSInputFile(START_PHOTO) if os.path.isfile(START_PHOTO) else START_PHOTO
            try:
                return await m.answer_photo(photo, caption=WELCOME, reply_markup=kb)
            except TelegramAPIError as e:
                logging.warning("Не удалось отправить START_PHOTO с меню (%s), пробую текстом", e)
        return await m.answer(WELCOME, reply_markup=kb)

    await send_with_emoji_fallback(menu_kb, send)


async def profile_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    created, joined = await db.stats(user_id)
    battles = await db.owner_battles(user_id)
    text = (
        "👤 Профиль\n\n"
        f"Создано баттлов: {created}\n"
        f"Принято участий: {joined}"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if battles:
        text += "\n\nТвои баттлы (🟢 приём открыт, 🔴 закрыт, 📢 привязан канал):\n"
        text += "\n".join(
            f"{'🟢' if b['is_active'] else '🔴'} #{b['id']} — {b['title']}"
            f"{' 📢' if b['channel_id'] else ''}"
            for b in battles
        )
        for b in battles:
            action = "🔒 Закрыть" if b["is_active"] else "🔓 Открыть"
            rows.append([
                InlineKeyboardButton(text=f"{action} #{b['id']}", callback_data=f"tg:{b['id']}"),
                InlineKeyboardButton(text=f"📢 Канал #{b['id']}", callback_data=f"ch:{b['id']}"),
            ])
    rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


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


# ───────────────────────── меню ─────────────────────────

@router.callback_query(F.data == "menu:home")
async def cb_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await send_menu(c.message)


@router.callback_query(F.data == "menu:fill")
async def cb_fill(c: CallbackQuery, state: FSMContext):
    await state.set_state(Flow.code)
    await c.answer()
    await c.message.answer(
        "Введи ID или код баттла (например, 105 или battle_105) "
        "либо вставь ссылку на баттл.\n\nОтмена — /cancel"
    )


@router.callback_query(F.data == "menu:create")
async def cb_create(c: CallbackQuery, state: FSMContext):
    await state.set_state(Flow.title)
    await c.answer()
    await c.message.answer("Введи название фотобаттла (до 100 символов).\n\nОтмена — /cancel")


@router.callback_query(F.data == "menu:profile")
async def cb_profile(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = await profile_view(c.from_user.id)
    await c.message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("tg:"))
async def cb_toggle(c: CallbackQuery):
    battle = await db.get_battle(int(c.data.split(":")[1]))
    if battle is None or battle["owner_id"] != c.from_user.id:
        return await c.answer("Это не твой баттл.", show_alert=True)
    new_state = not battle["is_active"]
    await db.set_active(battle["id"], c.from_user.id, new_state)
    await c.answer("Приём открыт 🟢" if new_state else "Приём закрыт 🔴")
    text, kb = await profile_view(c.from_user.id)
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramAPIError:
        await c.message.answer(text, reply_markup=kb)


# ───────────────────────── создание баттла ─────────────────────────

@router.message(Flow.title, F.text)
async def got_title(m: Message, state: FSMContext, bot: Bot):
    title = m.text.strip()
    if not title or len(title) > 100:
        return await m.answer("Название должно быть от 1 до 100 символов. Попробуй ещё раз.")
    battle_id = await db.create_battle(m.from_user.id, title)
    await state.clear()
    username = (await bot.me()).username
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Привязать канал", callback_data=f"ch:{battle_id}")],
    ])
    await m.answer(
        f"✅ Баттл «{title}» создан!\n\n"
        f"ID баттла: {battle_id}\n"
        f"Ссылка для участников:\nhttps://t.me/{username}?start=battle_{battle_id}\n\n"
        "Чтобы анкеты автоматически попадали в канал, привяжи его кнопкой ниже "
        "(можно и позже — в профиле).",
        reply_markup=kb,
    )


@router.message(Flow.title)
async def title_not_text(m: Message):
    await m.answer("Нужно текстовое название. Отмена — /cancel")


# ───────────────────────── привязка канала ─────────────────────────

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
    await state.set_state(Flow.channel)
    await state.update_data(battle_id=battle["id"])
    await c.answer()
    text = (
        f"📢 Канал для баттла «{battle['title']}» (#{battle['id']})\n\n"
        "1. Добавь бота в канал администратором с правом публикации сообщений.\n"
        "2. Пришли сюда @username канала, ссылку t.me/... или перешли любой пост из канала.\n\n"
        "Отмена — /cancel"
    )
    kb = None
    if battle["channel_id"]:
        text += "\n\nСейчас канал привязан."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отвязать канал", callback_data=f"chx:{battle['id']}")],
        ])
    await c.message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("chx:"))
async def cb_channel_unbind(c: CallbackQuery, state: FSMContext):
    ok = await db.set_channel(int(c.data.split(":")[1]), c.from_user.id, None)
    if not ok:
        return await c.answer("Это не твой баттл.", show_alert=True)
    await state.clear()
    await c.answer("Канал отвязан")
    await c.message.answer("Канал отвязан. Анкеты больше не публикуются в канал.")


@router.message(Flow.channel)
async def got_channel(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    battle = await db.get_battle(data.get("battle_id", 0))
    if battle is None or battle["owner_id"] != m.from_user.id:
        await state.clear()
        return await m.answer("Баттл не найден.")

    ref = None
    origin = getattr(m, "forward_origin", None)
    if origin is not None and getattr(origin, "type", None) == "channel":
        ref = origin.chat.id
    elif m.text:
        ref = parse_channel_ref(m.text)
    if ref is None:
        return await m.answer(
            "Не распознал канал. Пришли @username, ссылку t.me/... или перешли пост из канала. "
            "Отмена — /cancel"
        )

    chat, error = await verify_channel(bot, ref, m.from_user.id)
    if error:
        return await m.answer(error + "\n\nПопробуй ещё раз или /cancel.")
    await db.set_channel(battle["id"], m.from_user.id, chat.id)
    await state.clear()
    await m.answer(
        f"✅ Канал «{chat.title}» привязан к баттлу «{battle['title']}». "
        "Новые анкеты будут публиковаться туда автоматически."
    )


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

    num = await db.add_participant(battle["id"], m.from_user.id)
    if num is None:
        await state.clear()
        return await m.answer("⚠️ Ты уже подал заявку в этот баттл.")

    caption = (
        f"🎁 Участник №{num} 🎁\n"
        f"({user_label(m.from_user)})\n\n"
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
                    "(профиль → 📢 Канал).",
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

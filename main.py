import asyncio
import logging
import os
import re

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

import db

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
START_PHOTO = os.getenv("START_PHOTO", "").strip()
DB_PATH = os.getenv("DB_PATH", "battles.db")

router = Router()

WELCOME = "👋 Привет! Это бот для фотобаттлов.\n\nВыбери действие:"


class Flow(StatesGroup):
    code = State()   # ждём ID/код/ссылку баттла
    photo = State()  # ждём фото (в data лежит battle_id)
    title = State()  # ждём название нового баттла


# ───────────────────────── helpers ─────────────────────────

def parse_battle_id(text: str) -> int | None:
    """Понимает: 105, #105, battle_105, https://t.me/bot?start=battle_105"""
    text = (text or "").strip()
    m = re.search(r"battle_(\d+)", text, re.I)
    raw = m.group(1) if m else text.lstrip("#")
    if raw.isdigit() and len(raw) <= 12:
        return int(raw)
    return None


def menu_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Заполнить анкету", callback_data="menu:fill")
    kb.button(text="➕ Создать фотобаттл", callback_data="menu:create")
    kb.button(text="👤 Профиль", callback_data="menu:profile")
    kb.adjust(1)
    return kb.as_markup()


async def send_menu(m: Message) -> None:
    if START_PHOTO:
        photo = FSInputFile(START_PHOTO) if os.path.isfile(START_PHOTO) else START_PHOTO
        try:
            await m.answer_photo(photo, caption=WELCOME, reply_markup=menu_kb())
            return
        except TelegramAPIError:
            logging.exception("Не удалось отправить START_PHOTO, шлю текстом")
    await m.answer(WELCOME, reply_markup=menu_kb())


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


async def profile_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    created, joined = await db.stats(user_id)
    battles = await db.owner_battles(user_id)
    text = (
        "👤 Профиль\n\n"
        f"Создано баттлов: {created}\n"
        f"Принято участий: {joined}"
    )
    kb = InlineKeyboardBuilder()
    if battles:
        text += "\n\nТвои баттлы (🟢 приём открыт, 🔴 закрыт):\n"
        text += "\n".join(
            f"{'🟢' if b['is_active'] else '🔴'} #{b['id']} — {b['title']}" for b in battles
        )
        for b in battles:
            action = "🔒 Закрыть" if b["is_active"] else "🔓 Открыть"
            kb.button(text=f"{action} #{b['id']}", callback_data=f"tg:{b['id']}")
    kb.button(text="⬅️ В меню", callback_data="menu:home")
    kb.adjust(1)
    return text, kb.as_markup()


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
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Заполнить анкету", callback_data=f"fill:{battle['id']}")
    await m.answer(f"🎁 Баттл «{battle['title']}» (ID {battle['id']})", reply_markup=kb.as_markup())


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
    await m.answer(
        f"✅ Баттл «{title}» создан!\n\n"
        f"ID баттла: {battle_id}\n"
        f"Ссылка для участников:\nhttps://t.me/{username}?start=battle_{battle_id}\n\n"
        "Управлять приёмом заявок можно в профиле."
    )


@router.message(Flow.title)
async def title_not_text(m: Message):
    await m.answer("Нужно текстовое название. Отмена — /cancel")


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
    try:
        await bot.send_photo(battle["owner_id"], m.photo[-1].file_id, caption=caption)
    except TelegramAPIError:
        logging.exception("Не удалось доставить заявку организатору %s", battle["owner_id"])
        await db.delete_participant(battle["id"], m.from_user.id)
        await state.clear()
        return await m.answer("😔 Не удалось передать заявку организатору. Попробуй позже.")

    await state.clear()
    await m.answer(f"✅ Заявка принята! Твой номер в баттле «{battle['title']}»: №{num}")


@router.message(Flow.photo)
async def photo_expected(m: Message):
    await m.answer("Нужно именно фото (не файл). Отмена — /cancel")


# ───────────────────────── запуск ─────────────────────────

async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (см. .env.example)")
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

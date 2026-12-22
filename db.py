import asyncio
import os

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS battles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id   INTEGER NOT NULL,
    title      TEXT NOT NULL,
    is_active  INTEGER NOT NULL DEFAULT 1,
    channel_id INTEGER,
    description         TEXT,
    description_entities TEXT,
    template            TEXT,
    announce_photo      TEXT,
    announce_message_id INTEGER
);
CREATE TABLE IF NOT EXISTS participants (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    battle_id          INTEGER NOT NULL,
    user_id            INTEGER NOT NULL,
    participant_number INTEGER NOT NULL,
    label              TEXT,
    UNIQUE (battle_id, user_id)
);
CREATE TABLE IF NOT EXISTS channels (
    owner_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    title      TEXT,
    PRIMARY KEY (owner_id, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_battles_owner ON battles(owner_id);
CREATE INDEX IF NOT EXISTS idx_part_user ON participants(user_id);
"""

# Баттл + число участников + название привязанного канала (для карточек и списков)
_BATTLE_SELECT = """
SELECT b.*,
       (SELECT COUNT(*) FROM participants p WHERE p.battle_id = b.id) AS participants_count,
       c.title AS channel_title
FROM battles b
LEFT JOIN channels c ON c.owner_id = b.owner_id AND c.channel_id = b.channel_id
"""

# Колонки battles, которых может не быть в старых базах (добавляются через ALTER TABLE)
_BATTLE_NEW_COLUMNS = [
    ("channel_id", "INTEGER"),
    ("description", "TEXT"),             # описание баттла — простой текст (заголовок хранится в title)
    ("description_entities", "TEXT"),    # JSON со списком entities описания (форматирование Telegram)
    ("template", "TEXT"),                # свой шаблон анкеты; NULL = стандартный
    ("announce_photo", "TEXT"),          # file_id фото для поста-анонса
    ("announce_message_id", "INTEGER"),  # id последнего опубликованного анонса
]

_db: aiosqlite.Connection | None = None
_lock = asyncio.Lock()


async def _columns(table: str) -> set[str]:
    cur = await _db.execute(f"PRAGMA table_info({table})")
    return {row["name"] for row in await cur.fetchall()}


async def _migrate() -> None:
    """Безопасные миграции старых баз (идемпотентны)."""
    battle_cols = await _columns("battles")
    for name, ddl in _BATTLE_NEW_COLUMNS:
        if name not in battle_cols:
            await _db.execute(f"ALTER TABLE battles ADD COLUMN {name} {ddl}")
    await _db.commit()
    if "label" not in await _columns("participants"):
        await _db.execute("ALTER TABLE participants ADD COLUMN label TEXT")
        await _db.commit()
    # В старых базах UNIQUE(battle_id, user_id) мог отсутствовать — пробуем добавить индекс.
    # Если в данных уже есть дубли, молча пропускаем: защита остаётся в add_participant().
    try:
        await _db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_part_battle_user ON participants(battle_id, user_id)"
        )
        await _db.commit()
    except aiosqlite.IntegrityError:
        await _db.rollback()


async def init(path: str) -> None:
    global _db
    # Railway Volume: путь вида /data/battles.db — создаём каталог, если его ещё нет
    folder = os.path.dirname(path)
    if folder and path != ":memory:":
        os.makedirs(folder, exist_ok=True)
    _db = await aiosqlite.connect(path)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA journal_mode=WAL")
    await _db.executescript(SCHEMA)
    await _db.commit()
    await _migrate()


async def close() -> None:
    if _db:
        await _db.close()


# ───────────────────────── баттлы ─────────────────────────

async def create_battle(owner_id: int, title: str, channel_id: int | None = None,
                        description: str | None = None, template: str | None = None,
                        description_entities: str | None = None) -> int:
    async with _lock:
        cur = await _db.execute(
            """INSERT INTO battles(owner_id, title, is_active, channel_id, description,
                                   description_entities, template)
               VALUES (?, ?, 1, ?, ?, ?, ?)""",
            (owner_id, title, channel_id, description, description_entities, template),
        )
        await _db.commit()
        return cur.lastrowid


async def get_battle(battle_id: int):
    cur = await _db.execute("SELECT * FROM battles WHERE id = ?", (battle_id,))
    return await cur.fetchone()


async def get_battle_full(battle_id: int):
    """Баттл + participants_count + channel_title."""
    cur = await _db.execute(_BATTLE_SELECT + " WHERE b.id = ?", (battle_id,))
    return await cur.fetchone()


async def set_active(battle_id: int, owner_id: int, active: bool) -> bool:
    async with _lock:
        cur = await _db.execute(
            "UPDATE battles SET is_active = ? WHERE id = ? AND owner_id = ?",
            (int(active), battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_channel(battle_id: int, owner_id: int, channel_id: int | None) -> bool:
    """Привязать канал к баттлу (None — отвязать). Только владельцу баттла."""
    async with _lock:
        cur = await _db.execute(
            "UPDATE battles SET channel_id = ? WHERE id = ? AND owner_id = ?",
            (channel_id, battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_announce_photo(battle_id: int, owner_id: int, file_id: str | None) -> bool:
    async with _lock:
        cur = await _db.execute(
            "UPDATE battles SET announce_photo = ? WHERE id = ? AND owner_id = ?",
            (file_id, battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_announce_message(battle_id: int, owner_id: int, message_id: int | None) -> bool:
    async with _lock:
        cur = await _db.execute(
            "UPDATE battles SET announce_message_id = ? WHERE id = ? AND owner_id = ?",
            (message_id, battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def owner_battles(owner_id: int, limit: int = 30):
    """Баттлы владельца (новые первыми) + participants_count + channel_title."""
    cur = await _db.execute(
        _BATTLE_SELECT + " WHERE b.owner_id = ? ORDER BY b.id DESC LIMIT ?",
        (owner_id, limit),
    )
    return await cur.fetchall()


async def delete_battle(battle_id: int, owner_id: int) -> bool:
    """Удаляет баттл вместе с заявками. Только владельцу. Номера баттлов не переиспользуются."""
    async with _lock:
        cur = await _db.execute(
            "SELECT 1 FROM battles WHERE id = ? AND owner_id = ?", (battle_id, owner_id)
        )
        if not await cur.fetchone():
            return False
        await _db.execute("DELETE FROM participants WHERE battle_id = ?", (battle_id,))
        await _db.execute("DELETE FROM battles WHERE id = ?", (battle_id,))
        await _db.commit()
        return True


async def stats(user_id: int) -> tuple[int, int]:
    """(создано баттлов, участий в уникальных баттлах)"""
    cur = await _db.execute("SELECT COUNT(*) FROM battles WHERE owner_id = ?", (user_id,))
    created = (await cur.fetchone())[0]
    cur = await _db.execute(
        "SELECT COUNT(DISTINCT battle_id) FROM participants WHERE user_id = ?", (user_id,)
    )
    joined = (await cur.fetchone())[0]
    return created, joined


# ───────────────────────── каналы владельца ─────────────────────────

async def save_channel(owner_id: int, channel_id: int, title: str | None) -> None:
    """Запоминает канал в списке владельца (upsert, без дублей)."""
    async with _lock:
        await _db.execute(
            """INSERT INTO channels(owner_id, channel_id, title) VALUES (?, ?, ?)
               ON CONFLICT(owner_id, channel_id) DO UPDATE SET title = COALESCE(excluded.title, title)""",
            (owner_id, channel_id, title),
        )
        await _db.commit()


async def owner_channels(owner_id: int):
    """Уникальные каналы владельца: из его баттлов и из сохранённых привязок. (channel_id, title)"""
    cur = await _db.execute(
        """SELECT channel_id, MAX(title) AS title FROM (
               SELECT channel_id, NULL AS title FROM battles
                WHERE owner_id = ? AND channel_id IS NOT NULL
               UNION ALL
               SELECT channel_id, title FROM channels WHERE owner_id = ?
           ) GROUP BY channel_id ORDER BY channel_id""",
        (owner_id, owner_id),
    )
    return await cur.fetchall()


# ───────────────────────── участники ─────────────────────────

async def is_participant(battle_id: int, user_id: int) -> bool:
    cur = await _db.execute(
        "SELECT 1 FROM participants WHERE battle_id = ? AND user_id = ?",
        (battle_id, user_id),
    )
    return await cur.fetchone() is not None


async def add_participant(battle_id: int, user_id: int, label: str | None = None) -> int | None:
    """Возвращает номер участника внутри баттла или None, если заявка уже есть."""
    async with _lock:
        cur = await _db.execute(
            "SELECT 1 FROM participants WHERE battle_id = ? AND user_id = ?", (battle_id, user_id)
        )
        if await cur.fetchone():
            return None
        try:
            cur = await _db.execute(
                """INSERT INTO participants(battle_id, user_id, participant_number, label)
                   VALUES (?, ?, (SELECT COALESCE(MAX(participant_number), 0) + 1
                                  FROM participants WHERE battle_id = ?), ?)""",
                (battle_id, user_id, battle_id, label),
            )
            await _db.commit()
        except aiosqlite.IntegrityError:
            await _db.rollback()
            return None
        cur = await _db.execute(
            "SELECT participant_number FROM participants WHERE id = ?", (cur.lastrowid,)
        )
        return (await cur.fetchone())[0]


async def delete_participant(battle_id: int, user_id: int) -> None:
    async with _lock:
        await _db.execute(
            "DELETE FROM participants WHERE battle_id = ? AND user_id = ?",
            (battle_id, user_id),
        )
        await _db.commit()


async def participant_count(battle_id: int) -> int:
    cur = await _db.execute("SELECT COUNT(*) FROM participants WHERE battle_id = ?", (battle_id,))
    return (await cur.fetchone())[0]


async def battle_participants(battle_id: int, limit: int = 25, offset: int = 0):
    """Страница участников: participant_number, user_id, label."""
    cur = await _db.execute(
        """SELECT participant_number, user_id, label FROM participants
           WHERE battle_id = ? ORDER BY participant_number LIMIT ? OFFSET ?""",
        (battle_id, limit, offset),
    )
    return await cur.fetchall()

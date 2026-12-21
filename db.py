import asyncio

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS battles (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id  INTEGER NOT NULL,
    title     TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS participants (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    battle_id          INTEGER NOT NULL,
    user_id            INTEGER NOT NULL,
    participant_number INTEGER NOT NULL,
    UNIQUE (battle_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_battles_owner ON battles(owner_id);
CREATE INDEX IF NOT EXISTS idx_part_user ON participants(user_id);
"""

_db: aiosqlite.Connection | None = None
_lock = asyncio.Lock()


async def init(path: str) -> None:
    global _db
    _db = await aiosqlite.connect(path)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA journal_mode=WAL")
    await _db.executescript(SCHEMA)
    await _db.commit()


async def close() -> None:
    if _db:
        await _db.close()


async def create_battle(owner_id: int, title: str) -> int:
    async with _lock:
        cur = await _db.execute(
            "INSERT INTO battles(owner_id, title, is_active) VALUES (?, ?, 1)",
            (owner_id, title),
        )
        await _db.commit()
        return cur.lastrowid


async def get_battle(battle_id: int):
    cur = await _db.execute("SELECT * FROM battles WHERE id = ?", (battle_id,))
    return await cur.fetchone()


async def set_active(battle_id: int, owner_id: int, active: bool) -> bool:
    async with _lock:
        cur = await _db.execute(
            "UPDATE battles SET is_active = ? WHERE id = ? AND owner_id = ?",
            (int(active), battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def owner_battles(owner_id: int, limit: int = 30):
    cur = await _db.execute(
        "SELECT * FROM battles WHERE owner_id = ? ORDER BY id DESC LIMIT ?",
        (owner_id, limit),
    )
    return await cur.fetchall()


async def stats(user_id: int) -> tuple[int, int]:
    """(создано баттлов, участий в уникальных баттлах)"""
    cur = await _db.execute("SELECT COUNT(*) FROM battles WHERE owner_id = ?", (user_id,))
    created = (await cur.fetchone())[0]
    cur = await _db.execute(
        "SELECT COUNT(DISTINCT battle_id) FROM participants WHERE user_id = ?", (user_id,)
    )
    joined = (await cur.fetchone())[0]
    return created, joined


async def is_participant(battle_id: int, user_id: int) -> bool:
    cur = await _db.execute(
        "SELECT 1 FROM participants WHERE battle_id = ? AND user_id = ?",
        (battle_id, user_id),
    )
    return await cur.fetchone() is not None


async def add_participant(battle_id: int, user_id: int) -> int | None:
    """Возвращает номер участника внутри баттла или None, если заявка уже есть."""
    async with _lock:
        try:
            cur = await _db.execute(
                """INSERT INTO participants(battle_id, user_id, participant_number)
                   VALUES (?, ?, (SELECT COALESCE(MAX(participant_number), 0) + 1
                                  FROM participants WHERE battle_id = ?))""",
                (battle_id, user_id, battle_id),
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

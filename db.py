import asyncio
import os
import time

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
    announce_message_id INTEGER,
    status              TEXT NOT NULL DEFAULT 'active',
    deadline_at         INTEGER,
    moderation          INTEGER NOT NULL DEFAULT 0,
    button_style        TEXT,
    announce_chat_id    INTEGER,
    announce_posted_photo TEXT,
    allow_photo_replace INTEGER NOT NULL DEFAULT 0,
    photo_replace_approval INTEGER NOT NULL DEFAULT 1,
    finished_at         INTEGER
);
CREATE TABLE IF NOT EXISTS participants (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    battle_id          INTEGER NOT NULL,
    user_id            INTEGER NOT NULL,
    participant_number INTEGER NOT NULL,
    label              TEXT,
    status             TEXT NOT NULL DEFAULT 'approved',
    photo_id           TEXT,
    channel_message_id INTEGER,
    channel_chat_id    INTEGER,
    caption            TEXT,
    ban_reason         TEXT,
    is_winner          INTEGER NOT NULL DEFAULT 0,
    original_photo_file_id TEXT,
    current_photo_file_id  TEXT,
    is_censored        INTEGER NOT NULL DEFAULT 0,
    censored_reason    TEXT,
    admin_comment      TEXT,
    pending_photo_id   TEXT,
    UNIQUE (battle_id, user_id)
);
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    tz         TEXT NOT NULL DEFAULT 'Asia/Bishkek',
    moderation INTEGER NOT NULL DEFAULT 0,
    global_blacklist_enabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS blacklist (
    owner_id       INTEGER NOT NULL,
    banned_user_id INTEGER NOT NULL,
    reason         TEXT,
    created_at     INTEGER NOT NULL,
    label          TEXT,
    PRIMARY KEY (owner_id, banned_user_id)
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
    ("status", "TEXT NOT NULL DEFAULT 'active'"),  # active | finished | cancelled | deleted
    ("deadline_at", "INTEGER"),          # unix-время (UTC) завершения приёма; NULL — без таймера
    ("moderation", "INTEGER NOT NULL DEFAULT 0"),  # 1 — заявки ждут одобрения организатора
    ("button_style", "TEXT"),            # NULL/primary/success/danger — стиль кнопки «Принять участие»
    ("announce_chat_id", "INTEGER"),     # чат, где опубликован анонс
    ("announce_posted_photo", "TEXT"),   # file_id фото, с которым анонс был опубликован (NULL — текстовый пост)
    ("allow_photo_replace", "INTEGER NOT NULL DEFAULT 0"),    # 1 — участник может заменить фото
    ("photo_replace_approval", "INTEGER NOT NULL DEFAULT 1"), # 1 — замена требует одобрения организатора
    ("finished_at", "INTEGER"),          # unix-время завершения баттла (NULL — не завершён / время неизвестно)
]

# Колонки participants, которых может не быть в старых базах
_PARTICIPANT_NEW_COLUMNS = [
    ("label", "TEXT"),
    ("status", "TEXT NOT NULL DEFAULT 'approved'"),  # approved | pending (на модерации)
    ("photo_id", "TEXT"),                            # file_id фото заявки
    ("channel_message_id", "INTEGER"),               # id поста с работой в канале (для правки при бане)
    ("channel_chat_id", "INTEGER"),                  # чат, где опубликован пост
    ("caption", "TEXT"),                             # исходная подпись, опубликованная в канале
    ("ban_reason", "TEXT"),                          # причина бана (status = banned)
    ("is_winner", "INTEGER NOT NULL DEFAULT 0"),     # 1 — работа выбрана победителем
    ("original_photo_file_id", "TEXT"),              # настоящее фото (его возвращает «Вернуть фото»)
    ("current_photo_file_id", "TEXT"),               # что сейчас показано в посте (фото или заглушка)
    ("is_censored", "INTEGER NOT NULL DEFAULT 0"),   # 1 — фото скрыто организатором
    ("censored_reason", "TEXT"),
    ("admin_comment", "TEXT"),                       # комментарий организатора к посту
    ("pending_photo_id", "TEXT"),                    # новое фото, ждущее одобрения замены
]

# Колонки users, которых может не быть в старых базах
_USER_NEW_COLUMNS = [
    ("global_blacklist_enabled", "INTEGER NOT NULL DEFAULT 0"),  # 1 — глобальный ЧС организатора включён
]

BATTLE_STATUSES = ("active", "finished", "cancelled", "deleted")
DEFAULT_TZ = "Asia/Bishkek"

# Поля баттла, которые можно менять через update_battle()
_UPDATABLE = {
    "title", "description", "description_entities", "template", "deadline_at",
    "moderation", "button_style", "channel_id", "announce_photo",
    "allow_photo_replace", "photo_replace_approval",
}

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
            if name == "status":
                # раньше «закрыт» = is_active = 0 — переносим в статус «завершён»
                await _db.execute("UPDATE battles SET status = 'finished' WHERE is_active = 0")
    await _db.commit()
    # Уже завершённые по таймеру баттлы: время завершения = дедлайн (только если он уже прошёл и поле ещё пусто)
    await _db.execute(
        "UPDATE battles SET finished_at = deadline_at WHERE status = 'finished' AND finished_at IS NULL "
        "AND deadline_at IS NOT NULL AND deadline_at <= CAST(strftime('%s', 'now') AS INTEGER)")
    await _db.commit()
    part_cols = await _columns("participants")
    for name, ddl in _PARTICIPANT_NEW_COLUMNS:
        if name not in part_cols:
            await _db.execute(f"ALTER TABLE participants ADD COLUMN {name} {ddl}")
    await _db.commit()
    # Старые заявки: оригинал и «текущее» фото = то, что участник присылал (только там, где ещё пусто)
    await _db.execute(
        "UPDATE participants SET original_photo_file_id = photo_id "
        "WHERE original_photo_file_id IS NULL AND photo_id IS NOT NULL")
    await _db.execute(
        "UPDATE participants SET current_photo_file_id = photo_id "
        "WHERE current_photo_file_id IS NULL AND photo_id IS NOT NULL")
    await _db.commit()
    user_cols = await _columns("users")
    for name, ddl in _USER_NEW_COLUMNS:
        if name not in user_cols:
            await _db.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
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
                        description_entities: str | None = None, deadline_at: int | None = None,
                        moderation: int = 0, button_style: str | None = None,
                        allow_photo_replace: int = 0, photo_replace_approval: int = 1) -> int:
    async with _lock:
        cur = await _db.execute(
            """INSERT INTO battles(owner_id, title, is_active, status, channel_id, description,
                                   description_entities, template, deadline_at, moderation, button_style,
                                   allow_photo_replace, photo_replace_approval)
               VALUES (?, ?, 1, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (owner_id, title, channel_id, description, description_entities, template,
             deadline_at, int(moderation), button_style, int(allow_photo_replace), int(photo_replace_approval)),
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
            """UPDATE battles SET is_active = ?, status = ?, finished_at = ?
               WHERE id = ? AND owner_id = ? AND status != 'deleted'""",
            (int(active), "active" if active else "finished", None if active else int(time.time()),
             battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_status(battle_id: int, owner_id: int, status: str) -> bool:
    """Меняет статус баттла (active | finished | cancelled | deleted); is_active синхронизируется."""
    if status not in BATTLE_STATUSES:
        raise ValueError(f"unknown status {status!r}")
    async with _lock:
        cur = await _db.execute(
            """UPDATE battles SET status = ?, is_active = ?,
                      finished_at = CASE WHEN ? = 'finished' THEN ? WHEN ? = 'active' THEN NULL ELSE finished_at END
               WHERE id = ? AND owner_id = ?""",
            (status, int(status == "active"), status, int(time.time()), status, battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def update_battle(battle_id: int, owner_id: int, **fields) -> bool:
    """Правка полей баттла владельцем (только из белого списка _UPDATABLE)."""
    bad = set(fields) - _UPDATABLE
    if bad or not fields:
        raise ValueError(f"unsupported fields: {sorted(bad)}")
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with _lock:
        cur = await _db.execute(
            f"UPDATE battles SET {sets} WHERE id = ? AND owner_id = ? AND status != 'deleted'",
            (*fields.values(), battle_id, owner_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def expired_battles(now_ts: int):
    """Активные баттлы с наступившим дедлайном."""
    cur = await _db.execute(
        "SELECT * FROM battles WHERE status = 'active' AND deadline_at IS NOT NULL AND deadline_at <= ?",
        (now_ts,),
    )
    return await cur.fetchall()


async def finish_if_expired(battle_id: int, now_ts: int) -> bool:
    """Атомарно завершает баттл по дедлайну. True — этот вызов и закрыл баттл."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE battles SET status = 'finished', is_active = 0, finished_at = ?
               WHERE id = ? AND status = 'active' AND deadline_at IS NOT NULL AND deadline_at <= ?""",
            (now_ts, battle_id, now_ts),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_announce_post(battle_id: int, owner_id: int, chat_id: int | str | None,
                            message_id: int | None, photo: str | None) -> bool:
    """Запоминает, где и с каким фото опубликован анонс (нужно для «Обновить анонс»)."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE battles SET announce_chat_id = ?, announce_message_id = ?, announce_posted_photo = ?
               WHERE id = ? AND owner_id = ?""",
            (chat_id if isinstance(chat_id, int) else None, message_id, photo, battle_id, owner_id),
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
        _BATTLE_SELECT + " WHERE b.owner_id = ? AND b.status != 'deleted' ORDER BY b.id DESC LIMIT ?",
        (owner_id, limit),
    )
    return await cur.fetchall()


async def delete_battle(battle_id: int, owner_id: int) -> bool:
    """«Мягкое» удаление: статус deleted, заявки стираются, баттл пропадает из списков владельца.
    Строка баттла остаётся, чтобы по старой ссылке участник увидел «баттл удалён». Только владельцу."""
    async with _lock:
        cur = await _db.execute(
            "SELECT 1 FROM battles WHERE id = ? AND owner_id = ? AND status != 'deleted'",
            (battle_id, owner_id),
        )
        if not await cur.fetchone():
            return False
        await _db.execute("DELETE FROM participants WHERE battle_id = ?", (battle_id,))
        await _db.execute(
            """UPDATE battles SET status = 'deleted', is_active = 0, deadline_at = NULL,
                                  announce_photo = NULL WHERE id = ?""",
            (battle_id,),
        )
        await _db.commit()
        return True


async def stats(user_id: int) -> tuple[int, int]:
    """(создано баттлов, участий в уникальных баттлах)"""
    cur = await _db.execute(
        "SELECT COUNT(*) FROM battles WHERE owner_id = ? AND status != 'deleted'", (user_id,)
    )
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


async def channel_battle_counts(owner_id: int) -> dict[int, int]:
    """channel_id -> число (не удалённых) баттлов владельца в этом канале."""
    cur = await _db.execute(
        """SELECT channel_id, COUNT(*) AS n FROM battles
           WHERE owner_id = ? AND channel_id IS NOT NULL AND status != 'deleted' GROUP BY channel_id""",
        (owner_id,),
    )
    return {r["channel_id"]: r["n"] for r in await cur.fetchall()}


# ───────────────────────── настройки пользователя ─────────────────────────

async def get_user(user_id: int):
    """Настройки пользователя (создаёт запись с дефолтами при первом обращении)."""
    cur = await _db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    row = await cur.fetchone()
    if row is None:
        async with _lock:
            await _db.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
            await _db.commit()
        cur = await _db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    return row


async def set_user_tz(user_id: int, tz: str) -> None:
    async with _lock:
        await _db.execute(
            """INSERT INTO users(user_id, tz) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET tz = excluded.tz""",
            (user_id, tz),
        )
        await _db.commit()


async def set_user_blacklist_enabled(user_id: int, on: bool) -> None:
    async with _lock:
        await _db.execute(
            """INSERT INTO users(user_id, global_blacklist_enabled) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET global_blacklist_enabled = excluded.global_blacklist_enabled""",
            (user_id, int(on)),
        )
        await _db.commit()


async def set_user_moderation(user_id: int, on: bool) -> None:
    async with _lock:
        await _db.execute(
            """INSERT INTO users(user_id, moderation) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET moderation = excluded.moderation""",
            (user_id, int(on)),
        )
        await _db.commit()


# ───────────────────────── участники ─────────────────────────

async def is_participant(battle_id: int, user_id: int) -> bool:
    cur = await _db.execute(
        "SELECT 1 FROM participants WHERE battle_id = ? AND user_id = ?",
        (battle_id, user_id),
    )
    return await cur.fetchone() is not None


async def next_number(battle_id: int) -> int:
    """Номер, который получит следующий участник (для предпросмотра; окончательный — при отправке)."""
    cur = await _db.execute(
        "SELECT COALESCE(MAX(participant_number), 0) + 1 FROM participants WHERE battle_id = ?",
        (battle_id,),
    )
    return (await cur.fetchone())[0]


async def add_participant(battle_id: int, user_id: int, label: str | None = None,
                          status: str = "approved", photo_id: str | None = None) -> int | None:
    """Возвращает номер участника внутри баттла или None, если заявка уже есть."""
    async with _lock:
        cur = await _db.execute(
            "SELECT 1 FROM participants WHERE battle_id = ? AND user_id = ?", (battle_id, user_id)
        )
        if await cur.fetchone():
            return None
        try:
            cur = await _db.execute(
                """INSERT INTO participants(battle_id, user_id, participant_number, label, status, photo_id,
                                            original_photo_file_id, current_photo_file_id)
                   VALUES (?, ?, (SELECT COALESCE(MAX(participant_number), 0) + 1
                                  FROM participants WHERE battle_id = ?), ?, ?, ?, ?, ?)""",
                (battle_id, user_id, battle_id, label, status, photo_id, photo_id, photo_id),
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


async def get_participant(battle_id: int, user_id: int):
    cur = await _db.execute(
        "SELECT * FROM participants WHERE battle_id = ? AND user_id = ?", (battle_id, user_id)
    )
    return await cur.fetchone()


async def set_participant_status(battle_id: int, user_id: int, status: str,
                                 expect: str | None = None) -> bool:
    """Меняет статус заявки; при expect — только если текущий статус совпадает (защита от двойного клика)."""
    async with _lock:
        sql = "UPDATE participants SET status = ? WHERE battle_id = ? AND user_id = ?"
        args = [status, battle_id, user_id]
        if expect is not None:
            sql += " AND status = ?"
            args.append(expect)
        cur = await _db.execute(sql, args)
        await _db.commit()
        return cur.rowcount > 0


async def reject_participant(battle_id: int, user_id: int) -> bool:
    """Отклоняет заявку на модерации: строка удаляется, участник может подать заявку заново."""
    async with _lock:
        cur = await _db.execute(
            "DELETE FROM participants WHERE battle_id = ? AND user_id = ? AND status = 'pending'",
            (battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_participant_post(battle_id: int, user_id: int, chat_id: int | None,
                               message_id: int, caption: str) -> bool:
    """Запоминает пост с работой в канале и исходную подпись (чтобы потом править пост при бане)."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE participants SET channel_message_id = ?, channel_chat_id = ?, caption = ?
               WHERE battle_id = ? AND user_id = ?""",
            (message_id, chat_id, caption, battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def ban_participant(battle_id: int, user_id: int, reason: str | None) -> bool:
    """Статус заявки -> banned (строка остаётся, поэтому повторная подача в этот баттл невозможна)."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE participants SET status = 'banned', ban_reason = ?, is_winner = 0
               WHERE battle_id = ? AND user_id = ? AND status != 'banned'""",
            (reason, battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def unban_participant(battle_id: int, user_id: int) -> bool:
    """Снимает бан: заявка снова approved (дальше участник — обычный одобренный)."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE participants SET status = 'approved', ban_reason = NULL
               WHERE battle_id = ? AND user_id = ? AND status = 'banned'""",
            (battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_winner(battle_id: int, user_id: int) -> bool:
    async with _lock:
        cur = await _db.execute(
            "UPDATE participants SET is_winner = 1 WHERE battle_id = ? AND user_id = ? AND status = 'approved'",
            (battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_pending_photo(battle_id: int, user_id: int, file_id: str) -> bool:
    """Новое фото ждёт одобрения организатора."""
    async with _lock:
        cur = await _db.execute(
            "UPDATE participants SET pending_photo_id = ? WHERE battle_id = ? AND user_id = ?",
            (file_id, battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def clear_pending_photo(battle_id: int, user_id: int) -> bool:
    """Сбрасывает ожидающую замену. True — замена действительно ждала решения."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE participants SET pending_photo_id = NULL
               WHERE battle_id = ? AND user_id = ? AND pending_photo_id IS NOT NULL""",
            (battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def apply_photo_replacement(battle_id: int, user_id: int, file_id: str) -> bool:
    """Фото заменено: новое становится и текущим, и оригиналом (замена доступна только не под цензурой)."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE participants SET photo_id = ?, original_photo_file_id = ?, current_photo_file_id = ?,
                                       pending_photo_id = NULL
               WHERE battle_id = ? AND user_id = ?""",
            (file_id, file_id, file_id, battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_censored(battle_id: int, user_id: int, censored: bool, reason: str | None,
                       current_photo_id: str | None) -> bool:
    """Скрыть/вернуть фото. current_photo_id — что теперь показано в посте (None — не менять)."""
    async with _lock:
        cur = await _db.execute(
            """UPDATE participants SET is_censored = ?, censored_reason = ?,
                                       current_photo_file_id = COALESCE(?, current_photo_file_id)
               WHERE battle_id = ? AND user_id = ?""",
            (int(censored), reason if censored else None, current_photo_id, battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def set_admin_comment(battle_id: int, user_id: int, comment: str | None) -> bool:
    async with _lock:
        cur = await _db.execute(
            "UPDATE participants SET admin_comment = ? WHERE battle_id = ? AND user_id = ?",
            (comment, battle_id, user_id),
        )
        await _db.commit()
        return cur.rowcount > 0


async def participant_count(battle_id: int) -> int:
    cur = await _db.execute("SELECT COUNT(*) FROM participants WHERE battle_id = ?", (battle_id,))
    return (await cur.fetchone())[0]


async def battle_participants(battle_id: int, limit: int = 25, offset: int = 0):
    """Страница участников: participant_number, user_id, label."""
    cur = await _db.execute(
        """SELECT participant_number, user_id, label, status, is_winner, is_censored FROM participants
           WHERE battle_id = ? ORDER BY participant_number LIMIT ? OFFSET ?""",
        (battle_id, limit, offset),
    )
    return await cur.fetchall()


# ───────────────────────── глобальный чёрный список организатора ─────────────────────────

async def add_blacklist(owner_id: int, banned_user_id: int, reason: str | None, label: str | None) -> None:
    """Добавляет (или обновляет) пользователя в глобальном ЧС организатора."""
    async with _lock:
        await _db.execute(
            """INSERT INTO blacklist(owner_id, banned_user_id, reason, created_at, label)
               VALUES (?, ?, ?, strftime('%s', 'now'), ?)
               ON CONFLICT(owner_id, banned_user_id)
               DO UPDATE SET reason = excluded.reason, label = excluded.label""",
            (owner_id, banned_user_id, reason, label),
        )
        await _db.commit()


async def remove_blacklist(owner_id: int, banned_user_id: int) -> bool:
    async with _lock:
        cur = await _db.execute(
            "DELETE FROM blacklist WHERE owner_id = ? AND banned_user_id = ?", (owner_id, banned_user_id)
        )
        await _db.commit()
        return cur.rowcount > 0


async def clear_blacklist(owner_id: int) -> int:
    async with _lock:
        cur = await _db.execute("DELETE FROM blacklist WHERE owner_id = ?", (owner_id,))
        await _db.commit()
        return cur.rowcount


async def is_blacklisted(owner_id: int, user_id: int) -> bool:
    cur = await _db.execute(
        "SELECT 1 FROM blacklist WHERE owner_id = ? AND banned_user_id = ?", (owner_id, user_id)
    )
    return await cur.fetchone() is not None


async def blacklist_count(owner_id: int) -> int:
    cur = await _db.execute("SELECT COUNT(*) FROM blacklist WHERE owner_id = ?", (owner_id,))
    return (await cur.fetchone())[0]


async def blacklist_page(owner_id: int, limit: int = 10, offset: int = 0):
    cur = await _db.execute(
        """SELECT banned_user_id, reason, created_at, label FROM blacklist
           WHERE owner_id = ? ORDER BY created_at DESC, banned_user_id LIMIT ? OFFSET ?""",
        (owner_id, limit, offset),
    )
    return await cur.fetchall()


# ───────────────────────── админ-панель: только чтение ─────────────────────────

async def peek_user_tz(user_id: int) -> str | None:
    """Часовой пояс пользователя БЕЗ создания записи (в отличие от get_user) — для режима «только чтение»."""
    cur = await _db.execute("SELECT tz FROM users WHERE user_id = ?", (user_id,))
    row = await cur.fetchone()
    return row["tz"] if row else None


async def admin_battle_counts() -> dict[str, int]:
    """Число баттлов по статусам (active / finished / cancelled / deleted)."""
    cur = await _db.execute("SELECT status, COUNT(*) AS n FROM battles GROUP BY status")
    return {r["status"]: r["n"] for r in await cur.fetchall()}


async def admin_organizers_count() -> int:
    cur = await _db.execute("SELECT COUNT(DISTINCT owner_id) FROM battles WHERE status != 'deleted'")
    return (await cur.fetchone())[0]


async def admin_active_by_channel():
    """Активные баттлы по каналам: (channel_id | NULL, название канала, число баттлов)."""
    cur = await _db.execute(
        """SELECT b.channel_id,
                  (SELECT c.title FROM channels c
                    WHERE c.channel_id = b.channel_id AND c.title IS NOT NULL LIMIT 1) AS title,
                  COUNT(*) AS n
           FROM battles b WHERE b.status = 'active'
           GROUP BY b.channel_id ORDER BY n DESC, b.channel_id"""
    )
    return await cur.fetchall()


async def admin_finished_stats(today_ts: int, week_ts: int):
    """Завершённые: всего / с начала суток / за 7 дней / без известного времени завершения."""
    cur = await _db.execute(
        """SELECT COUNT(*) AS total,
                  COALESCE(SUM(CASE WHEN finished_at >= ? THEN 1 ELSE 0 END), 0) AS today,
                  COALESCE(SUM(CASE WHEN finished_at >= ? THEN 1 ELSE 0 END), 0) AS week,
                  COALESCE(SUM(CASE WHEN finished_at IS NULL THEN 1 ELSE 0 END), 0) AS unknown
           FROM battles WHERE status = 'finished'""",
        (today_ts, week_ts),
    )
    return await cur.fetchone()


async def admin_participant_stats():
    """Счётчики заявок по всем баттлам одним проходом по таблице."""
    cur = await _db.execute(
        """SELECT COUNT(*) AS total,
                  COUNT(DISTINCT user_id) AS users,
                  COALESCE(SUM(status = 'approved'), 0) AS approved,
                  COALESCE(SUM(status = 'pending'), 0) AS pending,
                  COALESCE(SUM(status = 'banned'), 0) AS banned,
                  COALESCE(SUM(is_winner), 0) AS winners,
                  COALESCE(SUM(is_censored), 0) AS censored,
                  COALESCE(SUM(pending_photo_id IS NOT NULL), 0) AS replacements
           FROM participants"""
    )
    return await cur.fetchone()


async def admin_battles(status: str, limit: int = 10, recent_finished: bool = False):
    """Последние баттлы статуса с числом участников и названием канала (до limit штук)."""
    order = "COALESCE(b.finished_at, 0) DESC, b.id DESC" if recent_finished else "b.id DESC"
    cur = await _db.execute(
        _BATTLE_SELECT + f" WHERE b.status = ? ORDER BY {order} LIMIT ?", (status, limit)
    )
    return await cur.fetchall()

"""
Telegram Watcher Bot — отслеживает изменения, удаления и пересланные сообщения
Требования: pip install telethon python-dotenv
"""

import asyncio
import logging
import sqlite3
import json
from datetime import datetime
from telethon import TelegramClient, events
from telethon.tl.types import MessageService
import os
from dotenv import load_dotenv

load_dotenv()

# ─── Настройки ───────────────────────────────────────────────────────────────
API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
NOTIFY_CHAT = os.getenv("NOTIFY_CHAT")   # "me", "@username" или chat_id

# Сколько последних сообщений из каждого диалога загружать при старте
PRELOAD_LIMIT = int(os.getenv("PRELOAD_LIMIT", "10"))

# ─── Логирование ─────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger(__name__)

# ─── SQLite-кэш (переживает перезапуски) ─────────────────────────────────────
DB_PATH = "message_cache.db"


def db_connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            key     INTEGER PRIMARY KEY,
            chat_id INTEGER,
            msg_id  INTEGER,
            data    TEXT
        )
    """)
    con.commit()
    return con


def cache_put(key: int, chat_id: int, msg_id: int, data: dict):
    with db_connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO messages(key, chat_id, msg_id, data) VALUES (?,?,?,?)",
            (key, chat_id, msg_id, json.dumps(data, ensure_ascii=False))
        )


def cache_get(key: int) -> dict | None:
    with db_connect() as con:
        row = con.execute("SELECT data FROM messages WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def cache_delete(key: int):
    with db_connect() as con:
        con.execute("DELETE FROM messages WHERE key=?", (key,))


def cache_update_text(key: int, new_text: str):
    cached = cache_get(key)
    if cached:
        cached["text"] = new_text
        with db_connect() as con:
            con.execute("UPDATE messages SET data=? WHERE key=?",
                        (json.dumps(cached, ensure_ascii=False), key))


# ─── Вспомогательные функции ──────────────────────────────────────────────────
client = TelegramClient("watcher_session", API_ID, API_HASH)


def format_time() -> str:
    return datetime.now().strftime("%d.%m.%Y %H:%M:%S")


def cache_key(chat_id: int, msg_id: int) -> int:
    # используем строку чтобы избежать коллизий с отрицательными chat_id
    return hash(f"{chat_id}:{msg_id}")


def get_sender_name(sender) -> str:
    if not sender:
        return "канал/неизвестно"
    name = f"{getattr(sender, 'first_name', '')} {getattr(sender, 'last_name', '')}".strip()
    return name or getattr(sender, "username", None) or str(sender.id)


def get_chat_name(chat) -> str:
    return (
        getattr(chat, "title", None)
        or getattr(chat, "username", None)
        or str(chat.id)
    )


def is_channel_only(dialog) -> bool:
    """True если это канал (broadcast), а не группа или личка."""
    from telethon.tl.types import Channel
    entity = dialog.entity
    return isinstance(entity, Channel) and entity.broadcast


# ─── Предзагрузка последних сообщений при старте ─────────────────────────────
async def preload_cache():
    log.info(f"📥 Предзагрузка последних {PRELOAD_LIMIT} сообщений (лички + группы)...")
    count = 0
    async for dialog in client.iter_dialogs():
        # Пропускаем каналы (только broadcast-каналы, не супергруппы)
        if is_channel_only(dialog):
            continue
        try:
            chat_name = get_chat_name(dialog.entity)
            async for msg in client.iter_messages(dialog.id, limit=PRELOAD_LIMIT):
                if isinstance(msg, MessageService) or not msg:
                    continue
                # Имя отправителя без лишних API-запросов
                sender_name = str(msg.sender_id) if msg.sender_id else "неизвестно"
                key = cache_key(dialog.id, msg.id)
                cache_put(key, dialog.id, msg.id, {
                    "text": msg.text or "[медиа/без текста]",
                    "chat_name": chat_name,
                    "chat_id": dialog.id,
                    "sender_name": sender_name,
                    "sender_id": msg.sender_id,
                    "time": msg.date.strftime("%d.%m.%Y %H:%M:%S") if msg.date else format_time(),
                })
                count += 1
        except Exception as e:
            log.warning(f"Не удалось загрузить диалог {dialog.name}: {e}")
    log.info(f"✅ Предзагружено {count} сообщений в кэш")


# ─── Кэшируем все новые сообщения (лички + группы, без каналов) ─────────────
@client.on(events.NewMessage(func=lambda e: not (e.is_channel and not e.is_group)))
async def on_new_message(event):
    msg = event.message
    if isinstance(msg, MessageService):
        return

    chat = await event.get_chat()
    sender = await event.get_sender()
    chat_name = get_chat_name(chat)
    sender_name = get_sender_name(sender)

    key = cache_key(event.chat_id, msg.id)
    cache_put(key, event.chat_id, msg.id, {
        "text": msg.text or "[медиа/без текста]",
        "chat_name": chat_name,
        "chat_id": event.chat_id,
        "sender_name": sender_name,
        "sender_id": sender.id if sender else None,
        "time": format_time(),
    })

    # Пересланные сообщения
    if msg.fwd_from:
        fwd_from_name = ""
        if msg.fwd_from.from_name:
            fwd_from_name = msg.fwd_from.from_name
        elif msg.fwd_from.from_id:
            fwd_from_name = f"ID: {msg.fwd_from.from_id}"

        text = (
            f"📨 *Пересланное сообщение*\n"
            f"🕐 {format_time()}\n"
            f"💬 Чат: `{chat_name}`\n"
            f"👤 От: {sender_name}\n"
            f"↩️ Переслано от: {fwd_from_name}\n"
            f"📝 Текст:\n{msg.text or '[медиа]'}"
        )
        await client.send_message(NOTIFY_CHAT, text, parse_mode="markdown")
        log.info(f"[FWD] {chat_name} | {sender_name}")


# ─── Отслеживаем изменённые сообщения (лички + группы, без каналов) ─────────
@client.on(events.MessageEdited(func=lambda e: not (e.is_channel and not e.is_group)))
async def on_message_edited(event):
    msg = event.message
    if isinstance(msg, MessageService):
        return

    chat = await event.get_chat()
    sender = await event.get_sender()
    chat_name = get_chat_name(chat)
    sender_name = get_sender_name(sender)

    key = cache_key(event.chat_id, msg.id)
    cached = cache_get(key)
    original_text = cached["text"] if cached else "❓ неизвестно (сообщение до запуска бота)"

    text = (
        f"✏️ *Сообщение изменено*\n"
        f"🕐 {format_time()}\n"
        f"💬 Чат: `{chat_name}`\n"
        f"👤 Кто: {sender_name}\n\n"
        f"📝 *Было:*\n{original_text}\n\n"
        f"📝 *Стало:*\n{msg.text or '[медиа]'}"
    )

    await client.send_message(NOTIFY_CHAT, text, parse_mode="markdown")
    log.info(f"[EDIT] {chat_name} | {sender_name}")

    # Обновляем кэш новым текстом
    new_text = msg.text or "[медиа/без текста]"
    if cached:
        cache_update_text(key, new_text)
    else:
        # Добавляем в кэш, чтобы следующие правки уже отслеживались
        cache_put(key, event.chat_id, msg.id, {
            "text": new_text,
            "chat_name": chat_name,
            "chat_id": event.chat_id,
            "sender_name": sender_name,
            "sender_id": sender.id if sender else None,
            "time": format_time(),
        })


# ─── Отслеживаем удалённые сообщения (лички + группы, без каналов) ──────────
@client.on(events.MessageDeleted)
async def on_message_deleted(event):
    for msg_id in event.deleted_ids:
        key = cache_key(event.chat_id or 0, msg_id)
        cached = cache_get(key)

        if cached:
            text = (
                f"🗑 *Сообщение удалено*\n"
                f"🕐 {format_time()}\n"
                f"💬 Чат: `{cached['chat_name']}`\n"
                f"👤 Автор: {cached['sender_name']}\n"
                f"📝 Текст:\n{cached['text']}"
            )
            cache_delete(key)
        else:
            text = (
                f"🗑 *Сообщение удалено*\n"
                f"🕐 {format_time()}\n"
                f"💬 Chat ID: `{event.chat_id}`\n"
                f"🆔 Message ID: `{msg_id}`\n"
                f"❓ Текст неизвестен (не в кэше)"
            )

        await client.send_message(NOTIFY_CHAT, text, parse_mode="markdown")
        log.info(f"[DELETE] msg_id={msg_id} chat_id={event.chat_id}")


# ─── Запуск ───────────────────────────────────────────────────────────────────
async def main():
    await client.start()
    me = await client.get_me()
    log.info(f"✅ Запущен как: {me.first_name} (@{me.username})")
    log.info(f"📡 Уведомления → {NOTIFY_CHAT}")

    await preload_cache()

    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())

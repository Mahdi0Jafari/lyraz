"""Rebuild the tracks table from the Telegram storage channel.

Messages are read by id, 200 per request, as the bot itself. Nothing is
forwarded or posted, so a channel of any size is read completely.

Telegram soon allows only one request per 30 seconds: about 24,000 messages an
hour. A full read runs in the background and continues after a restart.
"""
import logging
import os
import re
import sqlite3

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeAudio
from telethon.utils import pack_bot_file_id, _encode_telegram_base64, _rle_encode
import struct

from core.config import Config

logger = logging.getLogger(__name__)
BATCH = 200
# Deleted messages leave holes in the numbering; only a hole this long is the end of the channel.
END_AFTER_EMPTY = 25
_SIGNATURES = (Config.VAULT_SIGNATURE, "#lyraz_vault", "#lyraz_verified_vault_2026")

_SAVE = """
    INSERT INTO tracks (file_unique_id, file_id, title, performer, duration, file_size,
                        youtube_id, spotify_id, bitrate, storage_message_id, is_tagged)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
    ON CONFLICT(youtube_id) DO UPDATE SET
        file_unique_id=excluded.file_unique_id, file_id=excluded.file_id, title=excluded.title,
        performer=excluded.performer, duration=excluded.duration, file_size=excluded.file_size,
        storage_message_id=excluded.storage_message_id
    WHERE excluded.storage_message_id > COALESCE(tracks.storage_message_id, 0)
"""


def _db():
    conn = sqlite3.connect(Config.DATABASE_URI, timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS vault_scan (id INTEGER PRIMARY KEY CHECK (id = 1), next_id INTEGER)")
    return conn


def unique_id(document):
    return _encode_telegram_base64(_rle_encode(struct.pack("<iq", 2, document.id)))


def read_message(message):
    """Row for the tracks table, or None when the message is not one of our songs."""
    document = getattr(message, "document", None)
    caption = getattr(message, "message", None) or ""
    if not document or not any(sign in caption for sign in _SIGNATURES):
        return None
    video = re.search(r"🆔 YT: (\S+)", caption)
    spotify = re.search(r"🆔 SP: (\S+)", caption)
    if not video and not spotify:
        return None
    audio = next((a for a in document.attributes if isinstance(a, DocumentAttributeAudio)), None)
    title = re.search(r"💽 Title: (.+)", caption)
    artist = re.search(r"👤 Artist: (.+)", caption)
    return (
        unique_id(document),
        pack_bot_file_id(document),
        (audio and audio.title) or (title and title.group(1).strip()) or "Unknown Track",
        (audio and audio.performer) or (artist and artist.group(1).strip()) or "Unknown Artist",
        int(audio.duration or 0) if audio else 0,
        document.size or 0,
        video.group(1) if video else f"sp_{spotify.group(1)}",
        spotify.group(1) if spotify else None,
        int(getattr(Config, "AUDIO_QUALITY", 320) or 320),
        message.id,
    )


async def connect(session_file=None):
    """Log the bot in over MTProto, which can read old messages. None without an API id.

    Telegram limits new logins, so a caller that connects often passes a file to keep the login in.
    """
    with _db() as conn:
        row = conn.execute("SELECT userbot_api_id, userbot_api_hash FROM settings WHERE id = 1").fetchone()
    if not row or not row[0] or not row[1]:
        return None
    saved = None
    if session_file and os.path.exists(session_file):
        with open(session_file) as file:
            saved = file.read().strip()
    client = TelegramClient(StringSession(saved), int(row[0]), str(row[1]).strip(), flood_sleep_threshold=3600,
                            receive_updates=False)
    try:
        await client.start(bot_token=Config.BOT_TOKEN)
    except Exception:
        if saved:
            os.remove(session_file)  # the next call logs in anew
        await client.disconnect()
        raise
    if session_file and client.session.save() != saved:
        with open(os.open(session_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            file.write(client.session.save())
    return client


async def read_channel(client, first_id, end_after_empty=END_AFTER_EMPTY):
    """Yield (next_id, songs) batch by batch up to the newest message."""
    channel = await client.get_input_entity(int(Config.STORAGE_CHANNEL_ID))
    empty, start = 0, first_id
    while empty < end_after_empty:
        found = [m for m in await client.get_messages(channel, ids=list(range(start, start + BATCH))) if m]
        start += BATCH
        empty = 0 if found else empty + 1
        yield start, [row for row in map(read_message, found) if row]


def _first_id(full):
    """Where to read from. An unfinished full read goes on where it stopped."""
    with _db() as conn:
        saved = conn.execute("SELECT next_id FROM vault_scan WHERE id = 1").fetchone()
        newest = conn.execute("SELECT MAX(storage_message_id) FROM tracks").fetchone()[0]
        if not full and saved:
            return saved[0], True
        if full or not newest:
            conn.execute("INSERT OR REPLACE INTO vault_scan VALUES (1, ?)", (Config.MIN_STORAGE_MESSAGE_ID,))
            return Config.MIN_STORAGE_MESSAGE_ID, True
        return newest + 1, False


def _save(songs, next_id, full):
    saved = 0
    with _db() as conn:
        for song in songs:
            try:
                saved += conn.execute(_SAVE, song).rowcount
            except sqlite3.IntegrityError:
                pass  # the same file is already stored under another id
        if full:
            conn.execute("UPDATE vault_scan SET next_id = ? WHERE id = 1", (next_id,))
    return saved


async def sync(full=False):
    """Add songs that are in the channel but not in the database. Returns how many."""
    if not Config.STORAGE_CHANNEL_ID:
        logger.warning("Vault sync skipped: STORAGE_CHANNEL_ID is not configured.")
        return 0
    client = await connect()
    if not client:
        logger.warning("Vault sync skipped: enter the Telegram API id and hash in the admin panel first.")
        return 0
    try:
        first_id, full = _first_id(full)
        logger.info(f"🔄 Vault sync from message {first_id} (full={full})")
        total = 0
        async for next_id, songs in read_channel(client, first_id, END_AFTER_EMPTY if full else 3):
            total += _save(songs, next_id, full)
        with _db() as conn:
            conn.execute("DELETE FROM vault_scan")
        logger.info(f"✅ Vault sync finished: {total} songs added or updated.")
        return total
    finally:
        await client.disconnect()

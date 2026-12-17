"""Read-only: is every song of the storage channel in the database?  python scripts/vault_check.py"""
import asyncio
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import Config
from core.services import vault_sync


async def main():
    began = time.time()
    with sqlite3.connect(f"file:{Config.DATABASE_URI}?mode=ro", uri=True) as conn:
        known = dict(conn.execute("SELECT storage_message_id, file_unique_id FROM tracks WHERE storage_message_id IS NOT NULL"))
    client = await vault_sync.connect()
    if not client:
        return print("No Telegram API id in settings.")
    seen, missing, same_id, sample = 0, 0, 0, None
    try:
        async for _, songs in vault_sync.read_channel(client, Config.MIN_STORAGE_MESSAGE_ID):
            for song in songs:
                seen += 1
                sample = song
                missing += song[9] not in known
                same_id += known.get(song[9]) == song[0]
    finally:
        await client.disconnect()
    print(f"channel songs={seen} db songs={len(known)} not in db={missing} same file id={same_id} seconds={time.time() - began:.0f}")
    if sample:
        from telegram import Bot
        async with Bot(Config.BOT_TOKEN) as bot:
            try:
                print("rebuilt file_id works:", (await bot.get_file(sample[1])).file_unique_id == sample[0])
            except Exception as e:
                print("rebuilt file_id fails:", str(e)[:100])


asyncio.run(main())

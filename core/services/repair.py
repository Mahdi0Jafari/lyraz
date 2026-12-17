"""Find songs that cannot be played as they should and repair them, a few at a time.

Two problems, told apart from the length and size stored with every track:

short - the stored file is only a part of the song, mostly a 30 second SoundCloud preview.
        The whole song is fetched again and takes the place of the old file. The track keeps
        its id, so queues and playlists keep working. The old message stays in the channel.
big   - the song is complete, but Telegram hands bots no file above 20 MB, so the site cannot
        play it. A smaller copy for the site is stored next to it; Telegram users keep the original.

Jobs are keyed by file_unique_id, which changes with the file. A song replaced in any other way
therefore stops counting as broken by itself.
"""
import asyncio
import logging
import os
import re
import shutil
import sqlite3
import time

import requests
from mutagen import File as AudioFile
from mutagen.mp3 import MP3

from core.config import Config
from core.services.matching import PREVIEW_SECONDS, check as check_song, is_known

logger = logging.getLogger("huey.consumer")

WEB_LIMIT = 20_000_000       # Telegram's getFile refuses larger files
COPY_SIZE = 18_500_000
MP3_BITRATES = (256, 224, 192, 160, 128, 112, 96, 80, 64, 48, 32)
SHORTEST_SONG = 45           # a replacement must be longer than this
RETRY_AFTER = (6 * 3600, 2 * 86400, 7 * 86400)  # wait after the first, second, third failed try
TMP_DIR = os.path.join(Config.INSTANCE_PATH, "repair_tmp")
SESSION_FILE = os.path.join(Config.INSTANCE_PATH, "repair_bot.session")

# Add to a query on tracks: a song known to be cut does not count as a song we have.
WHOLE = """file_unique_id NOT IN (
    SELECT bad_unique_id FROM track_repairs WHERE problem = 'short' AND state IN ('pending', 'failed'))"""


def create_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS track_repairs (
            bad_unique_id TEXT PRIMARY KEY,
            track_id INTEGER NOT NULL,
            problem TEXT NOT NULL,           -- short | big
            state TEXT DEFAULT 'pending',    -- pending | fixed | fine | failed
            wanted INTEGER DEFAULT 0,        -- someone tried to play it: goes first
            tries INTEGER DEFAULT 0,
            next_try REAL DEFAULT 0,
            note TEXT,
            old_file_id TEXT,
            old_message_id INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_track_repairs_state ON track_repairs(state, next_try)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stream_copies (
            file_unique_id TEXT PRIMARY KEY,
            file_id TEXT NOT NULL,
            storage_message_id INTEGER
        )""")


def _db():
    conn = sqlite3.connect(Config.DATABASE_URI, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# ==========================================
# Finding
# ==========================================

def scan():
    """Put newly found broken songs in the list. Returns how many were added."""
    with _db() as conn:
        conn.execute("""
            UPDATE track_repairs SET state = 'fixed', note = 'replaced by another download', updated_at = CURRENT_TIMESTAMP
            WHERE state IN ('pending', 'failed') AND bad_unique_id NOT IN (
                SELECT file_unique_id FROM tracks WHERE file_unique_id IS NOT NULL)""")
        before = conn.total_changes
        # `real` is the length Spotify gives for the song. Below 40 kbit/s the file is shorter than its stated length.
        conn.execute("""
            WITH real AS (
                SELECT youtube_id AS vid, MAX(duration_seconds) AS seconds FROM campaign_tracks
                WHERE youtube_id IS NOT NULL AND duration_seconds > 0 GROUP BY youtube_id)
            INSERT OR IGNORE INTO track_repairs (bad_unique_id, track_id, problem, old_file_id, old_message_id)
            SELECT t.file_unique_id, t.id, 'short', t.file_id, t.storage_message_id
            FROM tracks t LEFT JOIN real ON real.vid = t.youtube_id
            WHERE t.file_unique_id IS NOT NULL AND t.youtube_id IS NOT NULL AND t.duration > 0 AND (
                (t.duration BETWEEN 20 AND ? AND (real.seconds IS NULL OR real.seconds > ? OR substr(t.youtube_id, 1, 3) = 'sc_'))
                OR (t.duration < real.seconds * 0.6 AND real.seconds - t.duration > 45)
                OR (t.duration > 60 AND t.file_size > 0 AND t.file_size * 8.0 / t.duration < 40000))
        """, (PREVIEW_SECONDS, SHORTEST_SONG))
        conn.execute("""
            INSERT OR IGNORE INTO track_repairs (bad_unique_id, track_id, problem, old_file_id, old_message_id)
            SELECT file_unique_id, id, 'big', file_id, storage_message_id FROM tracks
            WHERE file_unique_id IS NOT NULL AND file_size > ?
              AND file_unique_id NOT IN (SELECT file_unique_id FROM stream_copies)
        """, (WEB_LIMIT,))
        return conn.total_changes - before


def want(conn, track, problem="big"):
    """A listener needs this song now: repair it before the others."""
    conn.execute("""
        INSERT INTO track_repairs (bad_unique_id, track_id, problem, wanted, old_file_id, old_message_id)
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT(bad_unique_id) DO UPDATE SET wanted = 1 WHERE wanted = 0
    """, (track["file_unique_id"], track["id"], problem, track["file_id"], track["storage_message_id"]))
    conn.commit()


def _next_job(with_short):
    """Take a job. The try is counted before the work, so a job that kills the worker cannot repeat forever."""
    with _db() as conn:
        job = conn.execute("""
            SELECT r.*, t.file_unique_id, t.file_id, t.title, t.performer, t.duration, t.file_size,
                   t.youtube_id, t.spotify_id, t.storage_message_id
            FROM track_repairs r JOIN tracks t ON t.file_unique_id = r.bad_unique_id
            WHERE r.state = 'pending' AND r.next_try <= ? AND (r.problem = 'big' OR ?)
            ORDER BY r.wanted DESC, r.problem = 'short' DESC, r.tries, r.track_id DESC LIMIT 1
        """, (time.time(), int(with_short))).fetchone()
        if not job:
            return None
        wait = RETRY_AFTER[min(job["tries"], len(RETRY_AFTER) - 1)]
        conn.execute("UPDATE track_repairs SET tries = tries + 1, next_try = ?, wanted = 0 WHERE bad_unique_id = ?",
                     (time.time() + wait, job["bad_unique_id"]))
        return dict(job)


def _close(conn, job, state, note):
    conn.execute("UPDATE track_repairs SET state = ?, note = ?, updated_at = CURRENT_TIMESTAMP WHERE bad_unique_id = ?",
                 (state, str(note)[:300], job["bad_unique_id"]))


# ==========================================
# Files
# ==========================================

def _length(path):
    try:
        return float(AudioFile(path).info.length)
    except Exception:
        return 0.0


async def _ffmpeg(*args):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, error = await process.communicate()
    if process.returncode:
        raise RuntimeError(f"ffmpeg: {error.decode(errors='replace')[-200:]}")


async def _as_mp3(path):
    """Players and the tag writer expect mp3; some bots send m4a or flac."""
    try:
        MP3(path)
        return path
    except Exception:
        out = f"{path}.converted.mp3"
        await _ffmpeg("-i", path, "-map", "0:a:0", "-threads", "1", "-b:a", "320k", out)
        return out


def _cover(path):
    try:
        pictures = MP3(path).tags.getall("APIC")
        return pictures[0].data if pictures else None
    except Exception:
        return None


def copy_bitrate(seconds):
    """Best mp3 quality that keeps a song of this length small enough, or None."""
    most = COPY_SIZE * 8 / 1000 / seconds
    return next((rate for rate in MP3_BITRATES if rate <= most), None)


async def _download(url, path):
    def run():
        with requests.get(url, stream=True, timeout=(5, 60)) as response:
            response.raise_for_status()
            with open(path, "wb") as out:
                shutil.copyfileobj(response.raw, out)
    await asyncio.to_thread(run)
    return path


# ==========================================
# Problem: short
# ==========================================

def _real_length(track):
    """Length of the whole song as far as anyone knows it, or None."""
    video_id = track["youtube_id"] or ""
    with _db() as conn:
        row = conn.execute("SELECT MAX(duration_seconds) FROM campaign_tracks WHERE youtube_id = ?", (video_id,)).fetchone()
    seconds = row[0] or None
    if not seconds and re.fullmatch(r"[\w-]{11}", video_id):
        from core.tasks import yt_service
        seconds = yt_service._known_duration(video_id)
    if seconds and video_id.startswith("sc_") and seconds <= PREVIEW_SECONDS:
        return None  # SoundCloud states the length of the preview
    return seconds


def _twins(track, seconds):
    """The same song stored whole under another id, best match first."""
    if not is_known(track["title"]) or not is_known(track["performer"]):
        return []
    title = re.sub(r"[\(\[\{].*?[\)\]\}]", "", track["title"]).strip()
    artist = re.split(r"[,&]", track["performer"])[0].strip()
    if len(title) < 2 or len(artist) < 2:
        return []
    with _db() as conn:
        rows = conn.execute(f"""
            SELECT file_id, title, performer, duration FROM tracks
            WHERE title LIKE ? AND performer LIKE ? AND id != ? AND duration > ? AND file_size BETWEEN 1 AND ? AND {WHOLE}
            LIMIT 50""", (f"%{title}%", f"%{artist}%", track["track_id"], SHORTEST_SONG, WEB_LIMIT)).fetchall()
    found = []
    for row in rows:
        ok, score, _ = check_song(track["title"], track["performer"], seconds, row["title"], row["performer"], row["duration"])
        if ok:
            found.append((score, row["file_id"]))
    return [file_id for _, file_id in sorted(found, reverse=True)[:2]]


async def _candidates(bot, track, seconds, folder):
    """Yield (source, path) of possible replacements. The bots listeners depend on are asked last."""
    for number, file_id in enumerate(await asyncio.to_thread(_twins, track, seconds)):
        try:
            file = await bot.get_file(file_id, read_timeout=40)
            yield "vault", await _download(file.file_path, os.path.join(folder, f"twin{number}.mp3"))
        except Exception as e:
            logger.info(f"[Repair] copy in the vault failed: {type(e).__name__}")

    from core.services.metadata import metadata_service
    from core.tasks import yt_service
    video_id = track["youtube_id"]
    cover = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg" if re.fullmatch(r"[\w-]{11}", video_id) else None
    details = await asyncio.to_thread(metadata_service.get_full_metadata, track["performer"], track["title"],
                                      duration=seconds, thumbnail_url=cover, video_id=video_id)
    details.update(title=track["title"], artist=track["performer"], duration=seconds)
    yt_service.cleanup(video_id=video_id)  # a leftover could be the very file we replace
    path = await yt_service.download(video_id, metadata=details)
    if path:
        yield "download", shutil.move(path, os.path.join(folder, "download.mp3"))

    from core.services.song_links import find_links
    from core.services.telegram_leech_service import telegram_leech_service
    spotify = f"https://open.spotify.com/track/{track['spotify_id']}" if track["spotify_id"] else None
    links = find_links(track["title"], track["performer"], seconds, spotify)
    while True:
        service, link = await asyncio.to_thread(next, links, (None, None))
        if not link:
            break
        yield "bots", await telegram_leech_service.fetch_file(
            link, os.path.join(folder, service), track["title"], track["performer"], seconds)
    if spotify:
        yield "bots", await telegram_leech_service.fetch_file(
            spotify, os.path.join(folder, "spotify"), track["title"], track["performer"], seconds)


def _is_whole(length, track, seconds):
    if length <= SHORTEST_SONG or length < (track["duration"] or 0):
        return False
    return not seconds or seconds * 0.8 <= length <= seconds + 45


async def _fix_short(bot, track, folder):
    seconds = await asyncio.to_thread(_real_length, track)
    if seconds and seconds <= SHORTEST_SONG and abs(seconds - track["duration"]) <= 5:
        return "fine", f"the song really is {seconds}s long"

    async for source, path in _candidates(bot, track, seconds, folder):
        if not path:
            continue
        path = await _as_mp3(path)
        length = _length(path)
        if not _is_whole(length, track, seconds):
            logger.info(f"[Repair] {source} gave {length:.0f}s for '{track['title']}' ({seconds}s). Refused.")
            continue
        from core.tasks import upload_to_telegram
        audio, message_id = await upload_to_telegram(
            bot, path, track["title"], track["performer"], track["youtube_id"], cover_bytes=_cover(path), duration=length)
        if not audio:
            raise RuntimeError("upload to the storage channel failed")
        _replace(track, audio, message_id, int(length), os.path.getsize(path))
        return "fixed", f"{track['duration']}s -> {int(length)}s from {source}"
    return None, "no whole copy found"


def _replace(track, audio, message_id, length, size):
    with _db() as conn:
        conn.execute("""
            UPDATE tracks SET file_unique_id = ?, file_id = ?, duration = ?, file_size = ?, storage_message_id = ?,
                              thumb_id = COALESCE(?, thumb_id)
            WHERE id = ? AND file_unique_id = ?
        """, (audio.file_unique_id, audio.file_id, length, audio.file_size or size, message_id,
              audio.thumbnail.file_id if audio.thumbnail else None, track["track_id"], track["file_unique_id"]))
        conn.execute("""
            INSERT OR IGNORE INTO lyrics_cache (file_unique_id, lyrics, source, updated_at)
            SELECT ?, lyrics, source, updated_at FROM lyrics_cache WHERE file_unique_id = ?
        """, (audio.file_unique_id, track["file_unique_id"]))


# ==========================================
# Problem: big
# ==========================================

async def _fetch_original(client, track, path):
    """Over MTProto, which has no size limit for bots. None if the stored message is not this song."""
    from core.services import vault_sync
    if not track["storage_message_id"]:
        return None
    channel = await client.get_input_entity(int(Config.STORAGE_CHANNEL_ID))
    message = await client.get_messages(channel, ids=track["storage_message_id"])
    if not message or not message.document:
        return None
    same_file = vault_sync.unique_id(message.document) == track["file_unique_id"]
    if not same_file and abs((message.file.duration or 0) - track["duration"]) > 3:
        return None
    return await client.download_media(message, path)


async def _fix_big(bot, client, track, folder):
    original = await _fetch_original(client, track, os.path.join(folder, "original"))
    length = _length(original) if original else 0
    if not length:
        return None, "the original is not in the storage channel"
    rate = copy_bitrate(length)
    if not rate:
        return "failed", f"too long for the site ({length / 60:.0f} min)"
    path = os.path.join(folder, "copy.mp3")
    await _ffmpeg("-i", original, "-map", "0:a:0", "-map_metadata", "-1", "-threads", "1",
                  *(("-ac", "1") if rate < 64 else ()), "-b:a", f"{rate}k", path)
    if abs(_length(path) - length) > 3 or os.path.getsize(path) > WEB_LIMIT:
        return None, "the smaller copy came out wrong"
    # No vault signature in the text: a rebuild of the tracks table must not take this for a song of its own.
    from core.tasks import upload_to_telegram
    audio, message_id = await upload_to_telegram(
        bot, path, track["title"], track["performer"], track["youtube_id"], duration=length,
        caption=f"🌐 Copy for the site ({rate} kbps) of message {track['storage_message_id']}")
    if not audio:
        raise RuntimeError("upload to the storage channel failed")
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO stream_copies VALUES (?, ?, ?)",
                     (track["file_unique_id"], audio.file_id, message_id))
    return "fixed", f"site copy at {rate} kbps"


# ==========================================
# Running
# ==========================================

def is_enabled():
    with _db() as conn:
        row = conn.execute("SELECT repair_enabled FROM settings WHERE id = 1").fetchone()
    return not row or row[0] != 0


def set_enabled(value):
    with _db() as conn:
        conn.execute("UPDATE settings SET repair_enabled = ? WHERE id = 1", (int(value),))


async def run(bot, seconds=100, max_short=2):
    """One round: look for broken songs, then repair until the time is up. `max_short` spares the Telegram bots."""
    if not is_enabled():
        return
    added = await asyncio.to_thread(scan)
    if added:
        logger.info(f"[Repair] {added} broken songs added to the list")
    started, shorts, client = time.time(), 0, None
    try:
        while time.time() - started < seconds:
            job = _next_job(with_short=shorts < max_short)
            if not job:
                return
            shorts += job["problem"] == "short"
            shutil.rmtree(TMP_DIR, ignore_errors=True)
            os.makedirs(TMP_DIR)
            try:
                if job["problem"] == "short":
                    state, note = await _fix_short(bot, job, TMP_DIR)
                else:
                    if not client:
                        from core.services import vault_sync
                        client = await vault_sync.connect(SESSION_FILE)
                    if client:
                        state, note = await _fix_big(bot, client, job, TMP_DIR)
                    else:
                        state, note = None, "enter the Telegram API id and hash in the admin panel first"
            except Exception as e:
                state, note = None, f"{type(e).__name__}: {e}"
            if not state:
                state = "pending" if job["tries"] < len(RETRY_AFTER) else "failed"
            with _db() as conn:
                _close(conn, job, state, note)
            logger.info(f"[Repair] {job['problem']} '{job['title']}' / {job['performer']} (track {job['track_id']}): {state}, {note}")
    finally:
        shutil.rmtree(TMP_DIR, ignore_errors=True)
        if client:
            await client.disconnect()


def summary():
    """Numbers for the admin."""
    with _db() as conn:
        counts = {problem: {} for problem in ("short", "big")}
        for problem, state, count in conn.execute("SELECT problem, state, COUNT(*) FROM track_repairs GROUP BY 1, 2"):
            counts[problem][state] = count
        recent = [dict(row) for row in conn.execute("""
            SELECT t.title, t.performer, r.note FROM track_repairs r JOIN tracks t ON t.id = r.track_id
            WHERE r.state = 'fixed' ORDER BY r.updated_at DESC LIMIT 3""")]
    return {"counts": counts, "recent": recent, "enabled": is_enabled()}

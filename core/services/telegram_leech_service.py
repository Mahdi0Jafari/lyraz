# core/services/telegram_leech_service.py
"""
Lyraz Telegram Cloud Leech Service.
Supports direct MTProto web authentication via Admin Panel, dynamic StringSession
storage in SQLite settings table, and source-specific bot pools:
Spotify -> @MusicsHuntersbot, @SpotSeekBot, @deezload2bot, @DeezerMusicBot
YouTube -> @MusicsHuntersbot only (live-tested; the others refuse YT links).
Relay target is always Config.LEECH_RELAY_BOT_USERNAME (LyrazBot), never local BOT_USERNAME.
"""

import os
import re
import time
import asyncio
import logging
import sqlite3
import requests
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PasswordHashInvalidError,
    FloodWaitError
)

from core.config import Config
from core.services import request_log
from core.services.matching import check as check_song, is_known
from core.services.repair import WHOLE

logger = logging.getLogger(__name__)

# Temporary in-memory state for pending auth requests before session finalization
_PENDING_AUTHS = {}
_LEECH_MARK_RE = re.compile(r"\[leech_(?:miss|gave_up|tries:\d+|at:\d+|silent:\d+)\]")
_LEECH_TRIES_RE = re.compile(r"\[leech_tries:(\d+)\]")
_LEECH_SILENT_RE = re.compile(r"\[leech_silent:(\d+)\]")
_NOT_FOUND_RE = re.compile(
    r"(not found|couldn.?t find|cannot find|can.?t find|unavailable|no results|"
    r"invalid link|nothing found|doesn.?t exist|not available|try again|"
    r"premium user|only for premium|/donate|"
    r"پیدا نشد|موجود نیست|در دسترس نیست)",
    re.IGNORECASE,
)
# MusicsHuntersbot throttles heavy Spotify use; switch bots instead of marking a miss.
_RATE_LIMIT_RE = re.compile(
    r"(many (spotify )?links recently|send a link from another service|"
    r"too many requests|slow down|flood|rate limit|try again later|"
    r"لطفا.? کمی صبر|تعداد درخواست)",
    re.IGNORECASE,
)
_PROGRESS_RE = re.compile(
    r"^(searching|processing|please wait|one moment|در حال|لحظ)",
    re.IGNORECASE,
)
# Some bots (deezload) send a track card first and the audio a moment later.
# That card is not a miss; abandoning it drops a file that is about to arrive.
_AWAIT_FILE_RE = re.compile(r"(🎧\s*track:|👤\s*artist:)", re.IGNORECASE)
_YT_ID_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|embed/|live/)|[?&]v=)([0-9A-Za-z_-]{11})"
)
_SPOTIFY_TRACK_RE = re.compile(r"track/([a-zA-Z0-9]+)")

class TelegramLeechService:
    # handle, click_first_inline_button
    # Live-checked 2026-11-29:
    # - MusicsHuntersbot: works for YT + Spotify, but rate-limits heavy Spotify use
    # - SpotSeekBot: Spotify only; often "not available yet"
    # - deezload2bot: Spotify fallback via inline button
    # - DeezerMusicBot: mostly premium/paywall now, keep as final fallback
    BOT_POOL = (
        ("@MusicsHuntersbot", False),
        ("@SpotSeekBot", False),
        ("@deezload2bot", True),
        ("@DeezerMusicBot", False),
    )
    # Live-tested: only MusicsHuntersbot returns an audio file for a raw YouTube URL.
    YOUTUBE_BOT_POOL = (
        ("@MusicsHuntersbot", False),
    )
    # Both are built on Deezer, so a Deezer link is the recording they actually hold.
    DEEZER_BOT_POOL = (
        ("@deezload2bot", True),
        ("@DeezerMusicBot", False),
        ("@MusicsHuntersbot", False),
    )
    PRIMARY_BOT = BOT_POOL[0][0]
    BACKUP_BOT = BOT_POOL[1][0]
    # First pass is long enough for a cached file. A fully silent pass gets
    # one later retry with the longer window, for an uncached fetch or a blip.
    LEECH_FAST_SECONDS = 12
    LEECH_SLOW_SECONDS = 25
    LEECH_POLL_SECONDS = 0.35
    # Avoid fanning one track to all bots in a burst.
    MAX_SPOTIFY_BOT_ATTEMPTS = 2
    # If early attempts fail without a definitive miss, allow one extra fallback bot.
    MAX_SPOTIFY_FALLBACK_ATTEMPTS = 3
    RATE_LIMIT_COOLDOWN_SECONDS = 15 * 60
    # A track the bots already answered empty is not asked again.
    # Transient failures wait this long before another background attempt.
    LEECH_COOLDOWN_SECONDS = 6 * 60 * 60
    _active_client = None
    _active_session_str = None
    _active_loop = None
    _loop_locks = {}
    _loop_leech_locks = {}
    _bot_entity = None
    _bot_entity_handle = None
    _is_user_busy = False
    _bot_rate_limit_until = {}
    # After one bot actually returns audio, keep using it for the rest of a burst
    # instead of walking the whole pool again for every playlist track.
    _sticky_spotify_bot = None

    @classmethod
    def _get_lock(cls):
        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None
        lid = id(curr_loop)
        if lid not in cls._loop_locks:
            cls._loop_locks[lid] = asyncio.Lock()
        return cls._loop_locks[lid]

    @classmethod
    def _get_leech_lock(cls):
        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None
        lid = id(curr_loop)
        if lid not in cls._loop_leech_locks:
            cls._loop_leech_locks[lid] = asyncio.Lock()
        return cls._loop_leech_locks[lid]

    @classmethod
    async def get_client(cls):
        """
        Returns a persistent connected TelegramClient singleton.
        Reuses warm MTProto connection, eliminating ~1.5s connection handshake per track.
        """
        settings = cls._get_db_settings()
        session_str = settings.get("userbot_session_string")
        api_id = settings.get("userbot_api_id")
        api_hash = settings.get("userbot_api_hash")

        if not session_str or not settings.get("userbot_enabled") or not api_id or not api_hash:
            return None, "Userbot not configured or disabled in settings."

        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None

        if (cls._active_client and
            cls._active_session_str == session_str and
            cls._active_loop == curr_loop and
            cls._active_client.is_connected()):
            try:
                if await cls._active_client.is_user_authorized():
                    return cls._active_client, None
            except Exception:
                pass

        lock = cls._get_lock()
        async with lock:
            if (cls._active_client and
                cls._active_session_str == session_str and
                cls._active_loop == curr_loop and
                cls._active_client.is_connected()):
                return cls._active_client, None

            # Telethon clients are bound to the loop they were created on.
            # Never await disconnect() from a different/closed loop — that is
            # what flooded prod with "Event loop is closed" after each rescue tick.
            if cls._active_client:
                if cls._active_loop is curr_loop:
                    try:
                        await cls._active_client.disconnect()
                    except Exception:
                        pass
                cls._drop_client_refs()

            try:
                client = TelegramClient(StringSession(session_str), int(api_id), str(api_hash).strip())
                await client.connect()
                if not await client.is_user_authorized():
                    await client.disconnect()
                    cls._drop_client_refs()
                    return None, "Userbot session is unauthorized or expired."

                cls._active_client = client
                cls._active_session_str = session_str
                cls._active_loop = curr_loop
                return client, None
            except Exception as e:
                logger.error(f"[LeechEngine] Failed to connect persistent userbot client: {e}")
                return None, str(e)

    @classmethod
    def _drop_client_refs(cls):
        cls._active_client = None
        cls._active_session_str = None
        cls._active_loop = None
        cls._bot_entity = None
        cls._bot_entity_handle = None

    @classmethod
    async def release_client(cls):
        """Disconnect the warm client on the current loop before the loop is closed."""
        client = cls._active_client
        if not client:
            return
        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None
        if cls._active_loop is curr_loop and client.is_connected():
            try:
                await client.disconnect()
            except Exception:
                pass
        cls._drop_client_refs()

    @staticmethod
    def _get_db_settings():
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
            return dict(row) if row else {}

    @classmethod
    def get_status(cls):
        """بررسی وضعیت فعال بودن و اتصال یوزربات از روی دیتابیس"""
        settings = cls._get_db_settings()
        session_str = settings.get("userbot_session_string")
        has_session = bool(session_str and len(session_str) > 50)
        
        api_id = settings.get("userbot_api_id") or None
        api_hash = settings.get("userbot_api_hash") or ""
        phone = settings.get("userbot_phone") or ""

        # ماسک کردن هش برای نمایش امن در فرانت
        masked_hash = f"{api_hash[:4]}...{api_hash[-4:]}" if api_hash and len(api_hash) > 8 else ""

        failed_count = 0
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                failed_count = conn.execute("SELECT COUNT(*) FROM campaign_tracks WHERE status = 'failed' AND spotify_url IS NOT NULL").fetchone()[0]
        except Exception:
            pass

        return {
            "is_connected": has_session and bool(settings.get("userbot_enabled")),
            "phone": phone,
            "first_name": settings.get("userbot_first_name") or "",
            "username": settings.get("userbot_username") or "",
            "api_id": api_id or "",
            "api_hash_masked": masked_hash,
            "enabled": bool(settings.get("userbot_enabled")),
            "remaining_failed_count": failed_count
        }

    @classmethod
    async def send_code(cls, api_id, api_hash, phone):
        """Send verification code and save intermediate StringSession to decouple event loops."""
        try:
            api_id = int(api_id)
            api_hash = str(api_hash).strip()
            phone = str(phone).strip()

            if not phone.startswith("+"):
                phone = f"+{phone}"

            session = StringSession()
            client = TelegramClient(session, api_id, api_hash)
            await client.connect()

            res = await client.send_code_request(phone)
            temp_session_str = client.session.save()
            await client.disconnect()

            _PENDING_AUTHS[phone] = {
                "session_string": temp_session_str,
                "phone_code_hash": res.phone_code_hash,
                "api_id": api_id,
                "api_hash": api_hash,
                "created_at": time.time()
            }
            logger.info(f"Verification code sent to {phone}")
            return True, "Verification code sent to your Telegram."
        except FloodWaitError as e:
            logger.warning(f"FloodWait while sending code to {phone}: {e}")
            return False, f"Telegram rate limit: please wait {e.seconds} seconds before retrying."
        except Exception as e:
            logger.error(f"Error sending verification code: {e}")
            return False, f"Error sending verification code: {str(e)}"

    @classmethod
    async def verify_code(cls, phone, code, password=None):
        """Verify code on the current request's event loop with the saved StringSession."""
        phone = str(phone).strip()
        if not phone.startswith("+"):
            phone = f"+{phone}"

        pending = _PENDING_AUTHS.get(phone)
        if not pending:
            return False, "No active session found for this phone number. Please click Send Code first."

        session_string = pending["session_string"]
        phone_code_hash = pending["phone_code_hash"]
        api_id = pending["api_id"]
        api_hash = pending["api_hash"]

        # Create a fresh client directly bound to the current event loop
        client = TelegramClient(StringSession(session_string), api_id, api_hash)
        await client.connect()

        try:
            try:
                await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
            except SessionPasswordNeededError:
                if not password:
                    await client.disconnect()
                    return False, "2FA_REQUIRED: Please enter your 2FA Cloud Password."
                await client.sign_in(password=password)

            me = await client.get_me()
            final_session_str = client.session.save()

            # Save securely to SQLite database
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.execute("""
                    UPDATE settings 
                    SET userbot_api_id = ?, 
                        userbot_api_hash = ?, 
                        userbot_phone = ?, 
                        userbot_session_string = ?, 
                        userbot_first_name = ?, 
                        userbot_username = ?, 
                        userbot_enabled = 1
                    WHERE id = 1
                """, (api_id, api_hash, phone, final_session_str, me.first_name, me.username or ""))
                conn.commit()

            await client.disconnect()
            _PENDING_AUTHS.pop(phone, None)

            logger.info(f"Userbot successfully linked and saved to DB for {me.first_name} ({phone})")
            return True, {
                "first_name": me.first_name,
                "username": me.username,
                "phone": phone
            }

        except PhoneCodeInvalidError:
            await client.disconnect()
            return False, "Invalid or expired verification code."
        except PasswordHashInvalidError:
            await client.disconnect()
            return False, "Invalid 2FA password."
        except Exception as e:
            logger.error(f"Error during verify_code: {e}")
            try:
                await client.disconnect()
            except Exception:
                pass
            return False, f"Authentication error: {str(e)}"

    @classmethod
    def disconnect(cls):
        """غیرفعال‌سازی و حذف سشن ذخیره شده از دیتابیس"""
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.execute("""
                UPDATE settings 
                SET userbot_session_string = NULL, 
                    userbot_first_name = NULL, 
                    userbot_username = NULL, 
                    userbot_enabled = 0
                WHERE id = 1
            """)
            conn.commit()
        cls._drop_client_refs()
        logger.info("Userbot session cleared from database.")
        return True

    @classmethod
    def find_existing_in_vault(cls, spotify_id=None, youtube_id=None, title=None, artist=None, duration=None):
        """
        Check if track already exists in the database vault (storage channel).
        Priorities:
        1. spotify_id
        2. youtube_id
        3. normalized title + performer
        """
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            # 1. Check by spotify_id
            if spotify_id:
                row = conn.execute(
                    f"SELECT * FROM tracks WHERE spotify_id = ? AND storage_message_id IS NOT NULL AND {WHOLE}", 
                    (spotify_id,)
                ).fetchone()
                if row:
                    return dict(row), "spotify_id"

            # 2. Check by youtube_id
            if youtube_id:
                row = conn.execute(
                    f"SELECT * FROM tracks WHERE youtube_id = ? AND storage_message_id IS NOT NULL AND {WHOLE}", 
                    (youtube_id,)
                ).fetchone()
                if row:
                    return dict(row), "youtube_id"

            # 3. Same title and performer. SQL only narrows the list; the shared
            # song check decides, so "Raaz" no longer returns "Raazeh Khelghat (Remix)".
            if is_known(title) and is_known(artist):
                clean_t = re.sub(r'[\(\[\{].*?[\)\]\}]', '', title).strip()
                primary_artist = re.split(r'[,&]', artist)[0].strip()
                if len(clean_t) >= 2 and len(primary_artist) >= 2:
                    rows = conn.execute(f"""
                        SELECT * FROM tracks
                        WHERE title LIKE ? AND performer LIKE ? AND storage_message_id IS NOT NULL AND {WHOLE}
                        LIMIT 50
                    """, (f"%{clean_t}%", f"%{primary_artist}%")).fetchall()
                    best, best_score = None, 0
                    for row in rows:
                        ok, score, _ = check_song(title, artist, duration, row['title'], row['performer'], row['duration'])
                        if ok and score > best_score:
                            best, best_score = dict(row), score
                    if best:
                        return best, "title_artist"

        return None, None

    @staticmethod
    def _file_details(message):
        """Title, performer and length as the file itself states them."""
        doc = message.document or message.audio
        title = performer = file_name = None
        duration = 0
        for attr in getattr(doc, "attributes", []) or []:
            title = getattr(attr, "title", None) or title
            performer = getattr(attr, "performer", None) or performer
            file_name = getattr(attr, "file_name", None) or file_name
            duration = getattr(attr, "duration", None) or duration
        if not title and file_name:
            title = file_name.rsplit(".", 1)[0].replace("_", " ")
        return title, performer, duration

    @classmethod
    def _audio_matches(cls, message, title, artist, duration=None, credit="artist"):
        """(ok, reason): is this file the song we asked for?"""
        got_title, got_artist, got_duration = cls._file_details(message)
        if not is_known(title):
            return True, "nothing to compare"
        if not is_known(got_title):
            # Untagged file: only the length can speak for it.
            ok = bool(duration and got_duration and abs(duration - got_duration) <= 5)
            return ok, "untagged file"
        ok, _, reason = check_song(title, artist, duration, got_title, got_artist, got_duration, credit=credit)
        return ok, f"{got_title} / {got_artist} {got_duration}s: {reason}"

    @staticmethod
    def parse_youtube_id(url_or_id):
        if not url_or_id:
            return None
        text = str(url_or_id).strip()
        if re.fullmatch(r"[0-9A-Za-z_-]{11}", text) and not text.startswith("sc_"):
            return text
        match = _YT_ID_RE.search(text)
        return match.group(1) if match else None

    @staticmethod
    def parse_spotify_id(url):
        if not url or "deezer.com" in url:
            return None
        match = _SPOTIFY_TRACK_RE.search(url)
        return match.group(1) if match else None

    @classmethod
    def _is_youtube_media_url(cls, media_url):
        """True only when the URL we send to bots is YouTube — not a catalog youtube_id on a Spotify row."""
        return bool(cls.parse_youtube_id(media_url)) and not bool(cls.parse_spotify_id(media_url))

    @classmethod
    def _bot_pool_for(cls, media_url, youtube_id=None):
        if "deezer.com" in (media_url or ""):
            return cls.DEEZER_BOT_POOL
        # Pool follows the link we paste into bots. A Spotify campaign row often also
        # has a catalog youtube_id; that must NOT shrink the pool to Hunters-only,
        # or a Hunters Spotify rate-limit makes every rescue look instantly silent.
        if cls.parse_spotify_id(media_url):
            pool = list(cls.BOT_POOL)
            sticky = cls._sticky_spotify_bot
            if sticky:
                pool.sort(key=lambda item: 0 if item[0] == sticky else 1)
            # The only bot that serves YouTube links throttles Spotify use. Filling the
            # vault must not spend what a waiting listener needs.
            if not request_log.current():
                pool = [item for item in pool if item[0] != "@MusicsHuntersbot"]
            return tuple(pool)
        if cls._is_youtube_media_url(media_url) or (youtube_id and not cls.parse_spotify_id(media_url)):
            return cls.YOUTUBE_BOT_POOL
        pool = list(cls.BOT_POOL)
        sticky = cls._sticky_spotify_bot
        if sticky:
            pool.sort(key=lambda item: 0 if item[0] == sticky else 1)
        return tuple(pool)

    @classmethod
    def _link_kind(cls, media_url):
        if cls.parse_spotify_id(media_url):
            return "spotify"
        return "deezer" if "deezer.com" in (media_url or "") else "youtube"

    @classmethod
    def _bot_is_cooled(cls, bot_handle, kind="spotify"):
        # Bots throttle per service: "too many Spotify links" says nothing about YouTube links.
        until = cls._bot_rate_limit_until.get((bot_handle, kind), 0)
        return until > time.time()

    @classmethod
    def _mark_bot_rate_limited(cls, bot_handle, kind="spotify"):
        cls._bot_rate_limit_until[(bot_handle, kind)] = time.time() + cls.RATE_LIMIT_COOLDOWN_SECONDS

    @classmethod
    def _spotify_bots_available(cls):
        """True when at least one Spotify-pool bot is outside its rate-limit cooldown."""
        return any(not cls._bot_is_cooled(handle) for handle, _ in cls.BOT_POOL)

    @classmethod
    def _outcomes_are_throttled(cls, outcomes):
        """No live miss — every result was cooldown skip and/or an explicit rate-limit."""
        if not outcomes:
            return False
        return all(item in ("cooled", "rate_limited") for item in outcomes)

    @classmethod
    async def leech_track(cls, media_url, target_channel_id=None, title=None, artist=None, youtube_id=None, duration=None, save_to=None):
        """
        Cloud-fetch a track from a Spotify or YouTube link via the Telegram bot pool,
        then relay it to the official Lyraz bot for storage. No server bandwidth.
        With `save_to` the file is only downloaded there: nothing is stored, the second result is its path.
        """
        spotify_id = cls.parse_spotify_id(media_url)
        youtube_id = youtube_id or cls.parse_youtube_id(media_url)

        # ⚡️ Deduplication Gate 1: Check if already stored in database channel
        existing, match_type = cls.find_existing_in_vault(
            spotify_id=spotify_id,
            youtube_id=youtube_id,
            title=title,
            artist=artist,
            duration=duration,
        ) if not save_to else (None, None)
        if existing:
            logger.info(f"[LeechEngine] Duplicate prevented: '{existing['title']}' already in vault via {match_type} (Storage Msg ID: {existing['storage_message_id']})")
            return True, existing

        dest_channel = target_channel_id or Config.STORAGE_CHANNEL_ID
        if not dest_channel:
            return False, "Storage channel STORAGE_CHANNEL_ID is not configured."

        # Re-use persistent warm MTProto client (Zero handshake latency)
        client, err = await cls.get_client()
        if not client:
            return False, err or "Userbot client could not be connected."

        start_time = time.time()
        audio_msg = None
        used_bot = None
        bot_pool = cls._bot_pool_for(media_url, youtube_id)
        youtube_url = cls._is_youtube_media_url(media_url)
        kind = cls._link_kind(media_url)

        cls._is_user_busy = True
        try:
            async with cls._get_leech_lock():
                window = cls.LEECH_SLOW_SECONDS if cls._silence_passes(media_url) >= 1 else cls.LEECH_FAST_SECONDS
                steps = max(1, int(window / cls.LEECH_POLL_SECONDS))
                outcomes = []

                async def _take_audio(bot_handle, click_button):
                    nonlocal audio_msg, used_bot
                    logger.info(f"[LeechEngine] Querying {bot_handle} for {media_url} ({window:.0f}s)...")
                    # Disable link preview — YT/Spotify previews attach huge video docs and confuse polling.
                    sent_req = await client.send_message(bot_handle, media_url, link_preview=False)
                    refused = set()
                    for _ in range(steps):
                        await asyncio.sleep(cls.LEECH_POLL_SECONDS)
                        recent = await client.get_messages(bot_handle, limit=8)
                        for m in recent:
                            if m.id <= sent_req.id or m.out or m.id in refused:
                                continue
                            # An answer to an earlier link that arrives late is not ours.
                            if m.reply_to_msg_id and m.reply_to_msg_id < sent_req.id:
                                continue
                            text = m.message or ""
                            if m.document or m.audio:
                                mime = getattr(m.document or m.audio, "mime_type", "") or ""
                                # Ignore non-audio documents (webpage leftover, images, etc.)
                                if m.document and not m.audio and not mime.startswith("audio"):
                                    continue
                                # Every file is checked, YouTube links included: the chat is
                                # shared, so the newest file can belong to another request.
                                accept, reason = cls._audio_matches(
                                    m, title, artist, duration, credit="link" if youtube_url else "artist")
                                if accept:
                                    audio_msg = m
                                    used_bot = bot_handle
                                    return "audio"
                                refused.add(m.id)
                                logger.info(f"[LeechEngine] {bot_handle} sent another song for '{title}': {reason}")
                                request_log.step(f"{bot_handle} wrong file: {reason}")
                                continue
                            if click_button and m.buttons and not _NOT_FOUND_RE.search(text):
                                try:
                                    await m.click(0, 0)
                                except Exception:
                                    pass
                                continue
                            if text and _RATE_LIMIT_RE.search(text):
                                logger.warning(f"[LeechEngine] {bot_handle} rate-limited: {text[:120]}")
                                return "rate_limited"
                            if text and _AWAIT_FILE_RE.search(text) and not _NOT_FOUND_RE.search(text):
                                # Track card arrived; the audio document usually follows it.
                                continue
                            if text and not _PROGRESS_RE.search(text.strip()):
                                # A text reply that is not a progress ack is the bot's answer.
                                return "rejected"
                    # A refused file was usually another request's answer (parallel downloads share
                    # the chat), so it must not mark this song as permanently unavailable.
                    return "silence"

                # Keep failover controlled: avoid blasting all bots, but allow an extra
                # fallback attempt when early bots are inconclusive.
                attempt_cap = 1 if youtube_url else cls.MAX_SPOTIFY_BOT_ATTEMPTS
                fallback_cap = 1 if youtube_url else min(len(bot_pool), cls.MAX_SPOTIFY_FALLBACK_ATTEMPTS)
                attempts = 0
                for bot_handle, click_button in bot_pool:
                    if attempts >= attempt_cap:
                        if youtube_url or attempt_cap >= fallback_cap:
                            break
                        inconclusive = all(item in ("rejected", "silence", "cooled") for item in outcomes) if outcomes else False
                        saw_rate_limit = any(item == "rate_limited" for item in outcomes)
                        # Escalate to one extra bot only when the first window did not
                        # produce a clear permanent miss. Rate-limit on one bot should
                        # still allow other Spotify fallbacks (SpotSeek/deezload).
                        if inconclusive or saw_rate_limit:
                            attempt_cap = fallback_cap
                            if attempts >= attempt_cap:
                                break
                        else:
                            break
                    # A listener's YouTube link has no other bot, so it is worth one quick ask.
                    if cls._bot_is_cooled(bot_handle, kind) and not (kind == "youtube" and request_log.current()):
                        outcomes.append("cooled")
                        logger.info(f"[LeechEngine] Skipping {bot_handle}; still in cooldown window.")
                        continue
                    attempts += 1
                    outcome = await _take_audio(bot_handle, click_button)
                    request_log.step(f"{bot_handle}: {outcome}")
                    if outcome == "audio":
                        if kind == "spotify":
                            cls._sticky_spotify_bot = bot_handle
                        break
                    if outcome == "rate_limited":
                        cls._mark_bot_rate_limited(bot_handle, kind)
                        if cls._sticky_spotify_bot == bot_handle:
                            cls._sticky_spotify_bot = None
                    outcomes.append(outcome)
                    logger.warning(f"[LeechEngine] {bot_handle} returned {outcome}.")

                if not audio_msg or not (audio_msg.document or audio_msg.audio):
                    if cls._outcomes_are_throttled(outcomes):
                        return False, "Telegram bots rate-limited; try again later."
                    if outcomes and all(item == "rejected" for item in outcomes):
                        return False, "No audio file received from Telegram bots."
                    return False, "Telegram bots stayed silent."

                if save_to:
                    return True, await client.download_media(audio_msg, save_to)

                # 3. Extract metadata from the bot file (keep these for DB wait fallback)
                doc = audio_msg.document or audio_msg.audio
                file_title = "Unknown Track"
                performer = "Unknown Artist"
                duration = 0
                for attr in getattr(doc, 'attributes', []):
                    if hasattr(attr, 'title') and attr.title:
                        file_title = attr.title
                    if hasattr(attr, 'performer') and attr.performer:
                        performer = attr.performer
                    if hasattr(attr, 'duration') and attr.duration:
                        duration = attr.duration

                # 4. Pure Telegram Cloud relay to official Lyraz Bot (Zero Server Bandwidth)
                # NEVER use Config.BOT_USERNAME here — local/dev .env often points at another bot.
                bot_handle = getattr(Config, "LEECH_RELAY_BOT_USERNAME", None) or "LyrazBot"
                bot_handle = str(bot_handle).lstrip("@")
                if not cls._bot_entity or cls._bot_entity_handle != bot_handle:
                    cls._bot_entity = await client.get_entity(bot_handle)
                    cls._bot_entity_handle = bot_handle
                bot_entity = cls._bot_entity
                # caption: #cloud_leech <spotify_id|none> <channel> [yt:<youtube_id>]
                relay_caption = f"#cloud_leech {spotify_id or 'none'} {dest_channel}"
                if youtube_id:
                    relay_caption += f" yt:{youtube_id}"
                
                logger.info(f"[LeechEngine] Relaying '{file_title}' cloud-to-cloud to @{bot_handle} (Zero download)...")
                # Force audio attributes so Bot API is more likely to expose this as playable media.
                await client.send_file(
                    bot_entity,
                    audio_msg.media,
                    caption=relay_caption,
                    attributes=getattr(doc, 'attributes', None),
                )
                
                # Anti-flood breathing room before next track
                await asyncio.sleep(0.8)

            # 5. Wait for official Bot to copy audio to storage channel & save in SQLite
            # YouTube/m4a document handling can need a bit longer than Spotify mp3.
            found_track = None
            wait_loops = 100 if youtube_id and not spotify_id else 60  # up to 15s / 9s
            for _ in range(wait_loops):
                await asyncio.sleep(0.15)
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    conn.row_factory = sqlite3.Row
                    row = None
                    if youtube_id:
                        row = conn.execute(
                            f"SELECT * FROM tracks WHERE youtube_id = ? AND storage_message_id IS NOT NULL AND {WHOLE}",
                            (youtube_id,),
                        ).fetchone()
                    if not row and spotify_id:
                        row = conn.execute(
                            f"SELECT * FROM tracks WHERE spotify_id = ? AND storage_message_id IS NOT NULL AND {WHOLE}", 
                            (spotify_id,)
                        ).fetchone()
                    if not row and is_known(file_title) and is_known(performer):
                        row = conn.execute(
                            f"SELECT * FROM tracks WHERE title = ? AND performer = ? AND storage_message_id IS NOT NULL AND {WHOLE}", 
                            (file_title, performer)
                        ).fetchone()
                    if row:
                        found_track = dict(row)
                        break

            if not found_track:
                return False, "Timed out waiting for official Lyraz Bot to relay audio to storage channel."

            elapsed = round(time.time() - start_time, 2)
            logger.info(
                f"[LeechEngine] Successfully cloud-leeched '{found_track['title']}' via {used_bot} -> "
                f"@{bot_handle} -> Channel in {elapsed}s (Storage Msg ID: {found_track['storage_message_id']})"
            )

            return True, {
                "id": found_track.get('id'),
                "title": found_track['title'],
                "performer": found_track['performer'],
                "duration": found_track['duration'],
                "file_size": found_track['file_size'],
                "file_id": found_track['file_id'],
                "file_unique_id": found_track['file_unique_id'],
                "storage_message_id": found_track['storage_message_id'],
                "spotify_id": spotify_id,
                "youtube_id": youtube_id or found_track.get('youtube_id'),
                "elapsed": elapsed,
                "provider": used_bot
            }

        except Exception as e:
            logger.error(f"[LeechEngine] Leech error: {e}")
            await cls.release_client()
            return False, f"Cloud leech error: {str(e)}"
        finally:
            cls._is_user_busy = False

    @classmethod
    async def fetch_file(cls, media_url, save_to, title, artist, duration=None):
        """Path of the song downloaded from the bots, or None."""
        ok, result = await cls.leech_track(media_url, title=title, artist=artist, duration=duration, save_to=save_to)
        if not ok:
            logger.info(f"[LeechEngine] No file for '{title}': {result}")
        return result if ok else None

    @classmethod
    async def ingest_and_register_track(cls, media_url, target_channel_id=None, title=None, artist=None, youtube_id=None, duration=None):
        """
        Leech track via userbot, relay to official Lyraz Bot, and register in database tracks table.
        Accepts a Spotify or YouTube URL. Checks vault first to avoid re-uploading duplicates.
        """
        spotify_id = cls.parse_spotify_id(media_url)
        youtube_id = youtube_id or cls.parse_youtube_id(media_url)

        # ⚡️ Deduplication Gate 2: Check vault by spotify_id, youtube_id, or title+artist
        existing, match_type = cls.find_existing_in_vault(
            spotify_id=spotify_id,
            youtube_id=youtube_id,
            title=title,
            artist=artist,
            duration=duration
        )
        if existing:
            # Link spotify_id to existing track if missing
            if spotify_id and not existing.get('spotify_id'):
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    conn.execute("UPDATE tracks SET spotify_id = ? WHERE id = ?", (spotify_id, existing['id']))
                    conn.commit()

            # Mark completed in campaign_tracks
            if spotify_id or media_url:
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    conn.execute("""
                        UPDATE campaign_tracks 
                        SET status = 'completed', 
                            error_msg = 'Resolved via existing vault match',
                            delivered_at = CURRENT_TIMESTAMP
                        WHERE (spotify_url = ? OR spotify_url LIKE ?) AND status != 'completed'
                    """, (media_url, f"%{spotify_id}%"))
                    conn.commit()

            logger.info(f"[LeechEngine] Duplicate resolved from vault via {match_type}: '{existing['title']}' (Storage Msg: {existing['storage_message_id']})")
            return True, existing, "cached"

        ok, res = await cls.leech_track(
            media_url, target_channel_id, title=title, artist=artist, youtube_id=youtube_id, duration=duration
        )
        if not ok:
            cls._stamp_leech_result(media_url, res)
            return False, res, "leech_failed"

        return True, res, "ingested"

    @staticmethod
    def _spotify_id_from_url(spotify_url):
        return TelegramLeechService.parse_spotify_id(spotify_url)

    @classmethod
    def _open_campaign_rows(cls, conn, spotify_url):
        spotify_id = cls._spotify_id_from_url(spotify_url)
        if spotify_id:
            return conn.execute(
                """
                SELECT id, error_msg FROM campaign_tracks
                WHERE status != 'completed'
                  AND (spotify_url = ? OR spotify_url LIKE ?)
                """,
                (spotify_url, f"%{spotify_id}%"),
            ).fetchall()
        return conn.execute(
            """
            SELECT id, error_msg FROM campaign_tracks
            WHERE status != 'completed' AND spotify_url = ?
            """,
            (spotify_url,),
        ).fetchall()

    @classmethod
    def _silence_passes(cls, spotify_url):
        """How many fully silent bot-pool passes are already recorded for this track."""
        if not spotify_url:
            return 0
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                best = 0
                for _row_id, error_msg in cls._open_campaign_rows(conn, spotify_url):
                    found = _LEECH_SILENT_RE.search(error_msg or "")
                    if found:
                        best = max(best, int(found.group(1)))
                return best
        except Exception:
            return 0

    @staticmethod
    def preserve_leech_mark(existing, new_message):
        """Keep a permanent bot-miss mark when a later step rewrites error_msg."""
        existing = existing or ""
        marks = []
        for mark in _LEECH_MARK_RE.findall(existing):
            if mark not in marks:
                marks.append(mark)
        permanent = [mark for mark in marks if mark in ("[leech_miss]", "[leech_gave_up]")]
        if permanent:
            if "[max_retries]" in (new_message or "") and "[max_retries]" not in existing:
                return f"{new_message} {' '.join(permanent)}".strip()
            return existing
        if marks:
            return f"{new_message} {' '.join(marks)}".strip()
        return new_message

    @classmethod
    def leech_already_exhausted(cls, spotify_url):
        """True when both bots already returned no audio, or the relay was given up."""
        if not spotify_url:
            return False
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                for _row_id, error_msg in cls._open_campaign_rows(conn, spotify_url):
                    error_msg = error_msg or ""
                    if "[leech_miss]" in error_msg or "[leech_gave_up]" in error_msg:
                        return True
        except Exception:
            return False
        return False

    @classmethod
    def _stamp_leech_result(cls, spotify_url, reason):
        """
        Remember a real bot miss so rescue does not ask again.
        A relay timeout gets one extra try. Other errors only cool down.
        """
        if not spotify_url:
            return
        reason = reason if isinstance(reason, str) else str(reason or "")
        definitive = "No audio file received" in reason
        silent = "stayed silent" in reason
        relay_timeout = "Timed out waiting for official Lyraz Bot" in reason
        rate_limited = "rate-limited" in reason.lower()
        now = int(time.time())
        logged_miss = False
        logged_giveup = False
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                for row_id, prev in cls._open_campaign_rows(conn, spotify_url):
                    prev = prev or ""
                    if "[leech_miss]" in prev or "[leech_gave_up]" in prev:
                        continue
                    if rate_limited:
                        # Soft cooldown only — do not permanently burn the track.
                        msg = f"{reason} [leech_at:{now}]"
                    elif definitive:
                        msg = "No audio file received from Telegram bots. [leech_miss]"
                        if not logged_miss:
                            logger.info(
                                f"[LeechEngine] No audio for {spotify_url}. "
                                "Marked [leech_miss]; bots will not be asked again."
                            )
                            logged_miss = True
                    elif silent:
                        found = _LEECH_SILENT_RE.search(prev)
                        attempt = int(found.group(1)) + 1 if found else 1
                        if attempt >= 2:
                            msg = "No audio file received from Telegram bots. [leech_miss]"
                            if not logged_miss:
                                logger.info(
                                    f"[LeechEngine] Bots stayed silent twice for {spotify_url}. "
                                    "Marked [leech_miss]."
                                )
                                logged_miss = True
                        else:
                            # Stamp leech_at so rescue SQL cools down — without it,
                            # silent:1 tracks were retried every autopilot tick (~3 min).
                            msg = f"{reason} [leech_silent:{attempt}] [leech_at:{now}]"
                    elif relay_timeout:
                        found = _LEECH_TRIES_RE.search(prev)
                        attempt = int(found.group(1)) + 1 if found else 1
                        if attempt >= 2:
                            msg = f"{reason} [leech_gave_up]"
                            if not logged_giveup:
                                logger.info(
                                    f"[LeechEngine] Relay timed out twice for {spotify_url}. "
                                    "Marked [leech_gave_up]."
                                )
                                logged_giveup = True
                        else:
                            msg = f"{reason} [leech_tries:{attempt}]"
                    else:
                        msg = f"{reason} [leech_at:{now}]"
                    conn.execute(
                        "UPDATE campaign_tracks SET error_msg = ? WHERE id = ?",
                        (msg, row_id),
                    )
                conn.commit()
        except Exception as stamp_err:
            logger.warning(f"[LeechEngine] Could not record leech outcome: {stamp_err}")

    @classmethod
    async def rescue_failed_batch(cls, batch_size=5):
        """
        ترمیم دسته‌ای و ایمن قطعات شکست‌خورده با نرخ کنترل‌شده
        """
        settings = cls._get_db_settings()
        if not settings.get('userbot_enabled') or not settings.get('userbot_session_string'):
            return False, "Userbot engine is not enabled or connected."

        if cls._is_user_busy:
            logger.info("[RescueEngine] User download is actively running. Deferring background cloud rescue.")
            return True, {"rescued": 0, "failed": 0, "message": "User download active"}

        # ~4k max_retries rows still have Spotify links. If the whole bot pool is hot,
        # skip the tick instead of stamping false silence / burning the backlog.
        if not cls._spotify_bots_available():
            logger.info("[RescueEngine] All Spotify bots are in cooldown; deferring cloud rescue.")
            return True, {"rescued": 0, "failed": 0, "message": "bot pool cooling"}

        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            failed_tracks = conn.execute("""
                SELECT id, title, artist, spotify_url, youtube_id, campaign_id, duration_seconds
                FROM campaign_tracks
                WHERE status = 'failed'
                  AND spotify_url IS NOT NULL
                  AND instr(IFNULL(error_msg, ''), '[leech_miss]') = 0
                  AND instr(IFNULL(error_msg, ''), '[leech_gave_up]') = 0
                  AND (
                        instr(IFNULL(error_msg, ''), '[leech_at:') = 0
                        OR CAST(substr(error_msg, instr(error_msg, '[leech_at:') + 10, 10) AS INTEGER)
                           < CAST(strftime('%s','now') AS INTEGER) - ?
                  )
                ORDER BY id ASC
                LIMIT ?
            """, (cls.LEECH_COOLDOWN_SECONDS, batch_size)).fetchall()

        if not failed_tracks:
            return True, {"rescued": 0, "failed": 0, "message": "No failed tracks with Spotify links found for rescue."}

        rescued_count = 0
        failed_count = 0

        for trk in failed_tracks:
            if not cls._spotify_bots_available():
                logger.info("[RescueEngine] Bot pool hit cooldown mid-batch; stopping this rescue tick.")
                break

            sp_url = trk['spotify_url']
            ok, res, reason = await cls.ingest_and_register_track(
                sp_url, 
                title=trk['title'], 
                artist=trk['artist'], 
                youtube_id=trk['youtube_id'],
                duration=trk['duration_seconds']
            )
            if ok:
                rescued_count += 1
                logger.info(f"[RescueEngine] Rescued ({reason}): {trk['title']} - {trk['artist']}")
            else:
                failed_count += 1
                logger.warning(f"[RescueEngine] Failed to rescue {trk['title']}: {res}")
                if isinstance(res, str) and "rate-limited" in res.lower():
                    logger.info("[RescueEngine] Rate-limited response; deferring the rest of this tick.")
                    break

            # تاخیر امن فقط زمانی که واکشی واقعی از شبکه انجام شده باشد
            if reason != "cached":
                await asyncio.sleep(3)

        return True, {
            "processed": len(failed_tracks),
            "rescued": rescued_count,
            "failed": failed_count,
            "remaining": cls.get_status().get("remaining_failed_count", 0)
        }

# سینگلتون سراسری سرویس
telegram_leech_service = TelegramLeechService()

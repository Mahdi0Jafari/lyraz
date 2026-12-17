# core/tasks.py

import os
import io
import json
import logging
import asyncio
import requests
import sqlite3
import random
import time
import re
import html
import threading
from huey import SqliteHuey, crontab
from mutagen.mp3 import MP3
from telegram import Bot, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from telegram.request import HTTPXRequest

from core.config import Config
from core.services import request_log
from core.services.youtube import YouTubeService
from core.services.bot.database import bot_db_exec, get_user_id
from core.services.metadata import metadata_service

def get_bot_instance():
    req = HTTPXRequest(connect_timeout=20.0, read_timeout=30.0, write_timeout=30.0)
    return Bot(token=Config.BOT_TOKEN, request=req)

logger = logging.getLogger("huey.consumer")

# 1. Initialize Task Queue (Huey)
huey = SqliteHuey(
    name='Lyraz_tasks',
    filename=os.path.join(Config.INSTANCE_PATH, 'queue.db')
)

# 2. Services
yt_service = YouTubeService()

SONG_FAILED_TEXT = "😕 I couldn't get this song. Try again in a minute, or send another link to it."

def _mark_campaign_track_failed(video_id, message):
    """Mark a campaign row failed without erasing a permanent bot-miss mark."""
    if not video_id:
        return
    try:
        from core.services.telegram_leech_service import telegram_leech_service
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            rows = conn.execute(
                "SELECT id, error_msg FROM campaign_tracks WHERE youtube_id = ?",
                (video_id,),
            ).fetchall()
            for row_id, err in rows:
                kept = telegram_leech_service.preserve_leech_mark(err, message)
                conn.execute(
                    "UPDATE campaign_tracks SET status = 'failed', error_msg = ? WHERE id = ?",
                    (kept, row_id),
                )
            conn.commit()
    except Exception:
        pass

# ==========================================
# 🛠 HELPER FUNCTIONS
# ==========================================

def notify_web_bridge(data_dict):
    """ارسال پیام به کانتینر Web برای آپدیت کردن رابط کاربری تلویزیون‌ها"""
    try:
        url = "http://web:5000/internal/announce"
        sse_msg = f"data: {json.dumps(data_dict)}\n\n"
        requests.post(url, json={'message': sse_msg}, timeout=2)
    except Exception as e:
        logger.error(f"Bridge notification failed: {e}")

async def upload_to_telegram(local_bot, file_path, title, artist, video_id, cover_bytes=None, duration=None, retries=5):
    """آپلود فایل دانلود شده به کانال آرشیو تلگرام و دریافت File ID به همراه تامنیل و شناسه پیام کانال با مکانیزم ضد FloodWait"""
    if not Config.STORAGE_CHANNEL_ID:
        raise Exception("STORAGE_CHANNEL_ID is not set in env vars.")

    if not file_path or not os.path.exists(file_path):
        logger.error(f"Cannot upload to Telegram: file '{file_path}' does not exist.")
        return None, None

    # بررسی حجم فایل برای عدم نقض سقف ۵۰ مگابایت ربات‌های تلگرام
    fsize = os.path.getsize(file_path)
    if fsize > 49.5 * 1024 * 1024:
        logger.error(f"Cannot upload to Telegram: file size ({fsize / (1024*1024):.1f}MB) exceeds Telegram Bot API 50MB limit.")
        return None, None

    # استخراج قطعی مدت زمان فایل از روی تگ‌های صوتی در صورت عدم ارسال
    upload_duration = None
    if duration:
        try: upload_duration = int(float(duration))
        except (ValueError, TypeError): pass
    if not upload_duration and file_path and os.path.exists(file_path):
        try:
            from mutagen.mp3 import MP3
            audio_info = MP3(file_path)
            upload_duration = int(audio_info.info.length)
        except Exception:
            pass

    for attempt in range(retries):
        try:
            with open(file_path, 'rb') as f:
                caption = (
                    f"🎵 Lyraz Cloud Vault\n"
                    f"🏷 Sig: {Config.VAULT_SIGNATURE}\n"
                    f"🆔 YT: {video_id}\n"
                    f"👤 Artist: {artist}\n"
                    f"💽 Title: {title}"
                )
                thumb = None
                if cover_bytes:
                    try:
                        from PIL import Image
                        im = Image.open(io.BytesIO(cover_bytes))
                        if im.mode != 'RGB':
                            im = im.convert('RGB')
                        im.thumbnail((320, 320), Image.Resampling.LANCZOS)
                        thumb_io = io.BytesIO()
                        im.save(thumb_io, format='JPEG', quality=85)
                        thumb_io.name = 'thumbnail.jpg'
                        thumb_io.seek(0)
                        thumb = thumb_io
                    except Exception as thumb_err:
                        logger.warning(f"Telegram thumbnail creation error: {thumb_err}")

                sent_msg = await local_bot.send_audio(
                    chat_id=Config.STORAGE_CHANNEL_ID,
                    audio=f,
                    title=title,
                    performer=artist,
                    duration=upload_duration,
                    caption=caption,
                    thumbnail=thumb,
                    read_timeout=300,
                    write_timeout=300
                )
                return sent_msg.audio, sent_msg.message_id
        except Exception as e:
            err_msg = str(e).lower()
            if "file is too big" in err_msg or "entity too large" in err_msg or "file too large" in err_msg:
                logger.error(f"Telegram rejected file as too large: {e}")
                return None, None

            if ("flood control" in err_msg or "retry in" in err_msg or "retryafter" in err_msg) and attempt < retries - 1:
                wait_seconds = 25
                m = re.search(r'retry in (\d+)', err_msg)
                if m:
                    wait_seconds = int(m.group(1)) + 2
                logger.warning(f"⏳ [Vault Upload] FloodWait hit. Sleeping {wait_seconds}s before retry (Attempt {attempt+1}/{retries})...")
                await asyncio.sleep(wait_seconds)
                continue
            
            logger.error(f"Telegram Upload Error (Attempt {attempt+1}): {e}")
            if attempt < retries - 1:
                await asyncio.sleep(3)
                continue
            return None, None

    return None, None

def generate_progress_bar(current, total, length=12):
    """تولید نوار پیشرفت بصری برای پیام تلگرام"""
    percent = current / total
    filled_length = int(length * percent)
    bar = '█' * filled_length + '░' * (length - filled_length)
    return f"<code>[{bar}]</code> {int(percent * 100)}%"

async def upgrade_track_metadata_if_needed(local_bot, track_dict, title, artist, duration=None, cover_url=None):
    """
    بررسی و ارتقای درجا متادیتا برای قطعات قدیمی کش‌شده در چنل تلگرام.
    اگر is_tagged=1 باشد، بلافاصله همان ترک را برمی‌گرداند (ارسال آنی ۰.۱ ثانیه‌ای).
    اگر is_tagged=0 باشد:
    1. فایل صوتی را در عرض ۱ ثانیه از تلگرام دانلود می‌کند.
    2. لیریک و کاور کامل را با استاندارد ID3v2.3 (USLT + SYLT) به آن تزریق می‌کند.
    3. فایل ارتقایافته را به چنل آرشیو ارسال، پیام قدیمی را حذف، و tracks را با is_tagged=1 آپدیت می‌کند.
    """
    if not track_dict or track_dict.get('is_tagged'):
        return track_dict

    tid = track_dict.get('id')
    old_file_id = track_dict.get('file_id')
    old_storage_msg = track_dict.get('storage_message_id')
    yt_id = track_dict.get('youtube_id')
    
    # واکشی لیریک از دیتابیس یا سرویس متادیتا
    cached_lyrics = None
    if track_dict.get('file_unique_id'):
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                l_row = conn.execute("SELECT lyrics FROM lyrics_cache WHERE file_unique_id=?", (track_dict['file_unique_id'],)).fetchone()
                if l_row:
                    cached_lyrics = l_row[0]
        except Exception:
            pass

    yt_thumb = cover_url or (f"https://i.ytimg.com/vi/{yt_id}/maxresdefault.jpg" if yt_id else None)
    rich_meta = metadata_service.get_full_metadata(
        artist or track_dict.get('performer'),
        title or track_dict.get('title'),
        duration=duration or track_dict.get('duration'),
        thumbnail_url=yt_thumb,
        video_id=yt_id
    )

    if cached_lyrics and not rich_meta.get('lyrics'):
        rich_meta['lyrics'] = cached_lyrics

    # اگر لیریک به هیچ وجه پیدا نشد، فقط علامت‌گذاری کن تا دوباره چک نشود
    if not rich_meta.get('lyrics') and not rich_meta.get('cover_bytes'):
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.execute("UPDATE tracks SET is_tagged = 1 WHERE id = ?", (tid,))
                conn.commit()
        except Exception:
            pass
        track_dict['is_tagged'] = 1
        return track_dict

    temp_path = os.path.join(yt_service.download_dir, f"retag_{yt_id or track_dict.get('file_unique_id')}.mp3")
    try:
        tg_file = await local_bot.get_file(old_file_id)
        await tg_file.download_to_drive(custom_path=temp_path)

        if os.path.exists(temp_path) and os.path.getsize(temp_path) > 1000:
            yt_service.apply_metadata_to_file(temp_path, rich_meta)

            # آپلود فایل جدید به چنل آرشیو با کاور و لیریک کامل
            new_audio, new_storage_msg_id = await upload_to_telegram(
                local_bot, temp_path,
                rich_meta.get('title') or title,
                rich_meta.get('artist') or artist,
                yt_id or 'retagged',
                cover_bytes=rich_meta.get('cover_bytes')
            )

            if new_audio:
                # حذف پیام قدیمی از چنل آرشیو برای تمیز ماندن چنل
                if old_storage_msg and Config.STORAGE_CHANNEL_ID:
                    try:
                        await local_bot.delete_message(chat_id=Config.STORAGE_CHANNEL_ID, message_id=old_storage_msg)
                    except Exception:
                        pass

                # ذخیره در دیتابیس و تنظیم is_tagged=1
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    conn.execute("""
                        UPDATE tracks 
                        SET file_id = ?, file_unique_id = ?, storage_message_id = ?, is_tagged = 1
                        WHERE id = ?
                    """, (new_audio.file_id, new_audio.file_unique_id, new_storage_msg_id, tid))
                    if rich_meta.get('lyrics'):
                        conn.execute("""
                            INSERT OR REPLACE INTO lyrics_cache (file_unique_id, lyrics, source, updated_at)
                            VALUES (?, ?, ?, ?)
                        """, (new_audio.file_unique_id, rich_meta['lyrics'], "lrclib", int(time.time())))
                    conn.commit()

                # به‌روزرسانی دیکشنری ترک
                upgraded_track = dict(track_dict)
                upgraded_track['file_id'] = new_audio.file_id
                upgraded_track['file_unique_id'] = new_audio.file_unique_id
                upgraded_track['storage_message_id'] = new_storage_msg_id
                upgraded_track['is_tagged'] = 1
                logger.info(f"✨ Successfully auto-upgraded metadata & lyrics for: {title}")
                return upgraded_track

    except Exception as retag_err:
        logger.warning(f"Metadata auto-upgrade error for '{title}': {retag_err}")
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass

    return track_dict

async def deliver_audio_safe(local_bot, chat_id, track_row, title, artist, user_caption, reply_markup=None):
    """ارسال فایل صوتی با قابلیت خودترمیمی در صورت تغییر توکن ربات و فال‌بک امن کپشن"""
    file_id = track_row['file_id']
    raw_dur = track_row.get('duration') if isinstance(track_row, dict) else (track_row['duration'] if 'duration' in track_row.keys() else None)
    audio_duration = None
    if raw_dur:
        try:
            d_val = int(raw_dur)
            if d_val > 0: audio_duration = d_val
        except (ValueError, TypeError): pass

    # فال‌بک هوشمند در صورت صفر بودن مدت در دیتابیس قدیمی: محاسبه دقیق از روی حجم و بیت‌ریت
    if not audio_duration and track_row:
        try:
            f_size = track_row.get('file_size') if isinstance(track_row, dict) else (track_row['file_size'] if 'file_size' in track_row.keys() else None)
            b_rate = track_row.get('bitrate') if isinstance(track_row, dict) else (track_row['bitrate'] if 'bitrate' in track_row.keys() else None)
            if f_size and int(f_size) > 200000:
                calc_br = int(b_rate) if b_rate and int(b_rate) > 0 else 320
                audio_duration = max(10, int((int(f_size) - 100000) * 8 / (calc_br * 1000)))
        except Exception:
            pass

    async def _send_as_document(caption, parse_mode):
        """YouTube leech often arrives as m4a Document — send_audio rejects those file_ids."""
        return await local_bot.send_document(
            chat_id=chat_id, document=file_id, caption=caption,
            parse_mode=parse_mode,
            reply_markup=reply_markup
        )

    try:
        try:
            return await local_bot.send_audio(
                chat_id=chat_id, audio=file_id, caption=user_caption,
                title=title, performer=artist,
                duration=audio_duration,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=reply_markup
            )
        except Exception as md_err:
            err_l = str(md_err).lower()
            if "can't find end of the entity" in err_l or "can't parse entities" in err_l:
                # حذف فرمت مارک‌داون در صورت وجود کاراکترهای خاص در نام آهنگ
                clean_caption = user_caption.replace('*', '').replace('_', '').replace('`', '').replace('[', '').replace(']', '')
                return await local_bot.send_audio(
                    chat_id=chat_id, audio=file_id, caption=clean_caption,
                    title=title, performer=artist,
                    duration=audio_duration,
                    parse_mode=None,
                    reply_markup=reply_markup
                )
            # Document file_id (audio/mp4 m4a) cannot be sent via send_audio
            if any(x in err_l for x in ("wrong type of the web page content", "can't use file of type", "wrong file identifier", "file_id_invalid")):
                try:
                    return await _send_as_document(user_caption, ParseMode.MARKDOWN)
                except Exception:
                    clean_caption = user_caption.replace('*', '').replace('_', '').replace('`', '').replace('[', '').replace(']', '')
                    return await _send_as_document(clean_caption, None)
            raise md_err
    except Exception as send_err:
        err_msg = str(send_err).lower()
        # در صورت خطای محدودیت سرعت تلگرام (FloodWait)، بخواب و دوباره بفرست
        if "flood control" in err_msg or "retry in" in err_msg:
            wait_seconds = 25
            m = re.search(r'retry in (\d+)', err_msg)
            if m:
                wait_seconds = int(m.group(1)) + 2
            logger.warning(f"⏳ Flood Control triggered. Sleeping {wait_seconds}s before retrying...")
            await asyncio.sleep(wait_seconds)
            return await deliver_audio_safe(local_bot, chat_id, track_row, title, artist, user_caption, reply_markup)

        # فقط و فقط اگر خود شناسه فایل (file_id) نامعتبر بود خودترمیمی انجام شود
        is_invalid_file = any(err in err_msg for err in ["file_id_invalid", "wrong file identifier", "file is too big", "can't use file", "file identifier"])
        storage_msg_id = track_row.get('storage_message_id') if isinstance(track_row, dict) else (track_row['storage_message_id'] if 'storage_message_id' in track_row.keys() else None)
        if is_invalid_file and storage_msg_id and Config.STORAGE_CHANNEL_ID:
            logger.warning(f"File ID invalid. Attempting safe self-healing via storage msg {storage_msg_id}...")
            try:
                fwd = await local_bot.forward_message(
                    chat_id=Config.STORAGE_CHANNEL_ID,
                    from_chat_id=Config.STORAGE_CHANNEL_ID,
                    message_id=storage_msg_id
                )
                healed_audio = fwd.audio if fwd else None
                healed_doc = fwd.document if fwd and not healed_audio else None
                new_file_id = (healed_audio.file_id if healed_audio else (healed_doc.file_id if healed_doc else None))
                t_id = track_row.get('id') if isinstance(track_row, dict) else (track_row['id'] if 'id' in track_row.keys() else None)
                if new_file_id and t_id:
                    bot_db_exec("UPDATE tracks SET file_id=? WHERE id=?", (new_file_id, t_id))
                    file_id = new_file_id
                try:
                    await local_bot.delete_message(chat_id=Config.STORAGE_CHANNEL_ID, message_id=fwd.message_id)
                except Exception:
                    pass
                if healed_audio:
                    try:
                        return await local_bot.send_audio(
                            chat_id=chat_id, audio=new_file_id, caption=user_caption,
                            title=title, performer=artist, parse_mode=ParseMode.MARKDOWN,
                            reply_markup=reply_markup
                        )
                    except Exception as healed_md_err:
                        clean_caption = user_caption.replace('*', '').replace('_', '').replace('`', '').replace('[', '').replace(']', '')
                        return await local_bot.send_audio(
                            chat_id=chat_id, audio=new_file_id, caption=clean_caption,
                            title=title, performer=artist, parse_mode=None,
                            reply_markup=reply_markup
                        )
                if healed_doc and new_file_id:
                    try:
                        return await _send_as_document(user_caption, ParseMode.MARKDOWN)
                    except Exception:
                        clean_caption = user_caption.replace('*', '').replace('_', '').replace('`', '').replace('[', '').replace(']', '')
                        return await _send_as_document(clean_caption, None)
            except Exception as heal_err:
                logger.error(f"Self-healing failed: {heal_err}")
        raise send_err

async def sync_vault_from_channel(bot=None):
    """
    موتور بازیابی خودکار و همگام‌سازی سریع مخزن تلگرام (Vault Auto-Sync)
    پیام‌های کانال ذخیره‌سازی را اسکن کرده و دیتابیس را پر می‌کند تا در صورت
    پاک شدن دیتابیس، حتی یک آهنگ هم نیاز به دانلود مجدد از یوتیوب نداشته باشد.
    """
    if not Config.STORAGE_CHANNEL_ID:
        logger.warning("Vault sync skipped: STORAGE_CHANNEL_ID is not configured.")
        return 0

    channel_id = Config.STORAGE_CHANNEL_ID
    local_bot = bot
    should_close_bot = False
    if not local_bot:
        local_bot = get_bot_instance()
        await local_bot.initialize()
        should_close_bot = True

    try:
        def get_max_mid():
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                res = conn.execute("SELECT MAX(storage_message_id) FROM tracks").fetchone()
                return res[0] if res and res[0] else Config.MIN_STORAGE_MESSAGE_ID

        start_mid = await asyncio.to_thread(get_max_mid)
        if not start_mid or start_mid < Config.MIN_STORAGE_MESSAGE_ID:
            start_mid = Config.MIN_STORAGE_MESSAGE_ID

        logger.info(f"🔄 Starting Vault Auto-Sync from message ID: {start_mid}")
        current_mid = start_mid + 1 if start_mid > Config.MIN_STORAGE_MESSAGE_ID else Config.MIN_STORAGE_MESSAGE_ID
        synced_count = 0
        batch_size = 15
        consecutive_empty_batches = 0

        async def check_msg(mid):
            try:
                fwd = await local_bot.forward_message(chat_id=channel_id, from_chat_id=channel_id, message_id=mid)
                meta = None
                if fwd and fwd.audio:
                    caption = fwd.caption or ''
                    if any(sig in caption for sig in [Config.VAULT_SIGNATURE, '#lyraz_vault', '#lyraz_verified_vault_2026']):
                        yt_match = re.search(r'🆔 YT: ([^\s]+)', caption)
                        if yt_match:
                            vid = yt_match.group(1).strip()
                            audio = fwd.audio
                            actual_bitrate = int(Config.AUDIO_QUALITY if hasattr(Config, 'AUDIO_QUALITY') else 192)
                            meta = (
                                audio.file_unique_id,
                                audio.file_id,
                                audio.title or 'Unknown Track',
                                audio.performer or 'Unknown Artist',
                                audio.duration or 0,
                                audio.file_size or 0,
                                audio.thumbnail.file_id if audio.thumbnail else None,
                                vid,
                                actual_bitrate,
                                mid
                            )
                if fwd:
                    try:
                        await local_bot.delete_message(chat_id=channel_id, message_id=fwd.message_id)
                    except Exception:
                        pass
                return meta
            except Exception:
                return None

        while consecutive_empty_batches < 2 and current_mid < start_mid + 2000:
            batch_mids = list(range(current_mid, current_mid + batch_size))
            results = await asyncio.gather(*[check_msg(m) for m in batch_mids])
            valid_tracks = [r for r in results if r is not None]

            if valid_tracks:
                consecutive_empty_batches = 0
                sql = """
                    INSERT INTO tracks (file_unique_id, file_id, title, performer, duration, file_size, thumb_id, youtube_id, bitrate, storage_message_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(youtube_id) DO UPDATE SET 
                        file_unique_id=excluded.file_unique_id,
                        file_id=excluded.file_id,
                        title=excluded.title,
                        performer=excluded.performer,
                        duration=excluded.duration,
                        file_size=excluded.file_size,
                        thumb_id=excluded.thumb_id,
                        bitrate=excluded.bitrate,
                        storage_message_id=excluded.storage_message_id
                """
                def save_batch():
                    with sqlite3.connect(Config.DATABASE_URI) as conn:
                        conn.executemany(sql, valid_tracks)
                        conn.commit()
                await asyncio.to_thread(save_batch)
                synced_count += len(valid_tracks)
            else:
                consecutive_empty_batches += 1

            current_mid += batch_size

        logger.info(f"✅ Vault Auto-Sync completed: {synced_count} tracks synchronized into database.")
        return synced_count

    except Exception as e:
        logger.error(f"Error during vault sync: {e}")
        return 0
    finally:
        if should_close_bot and local_bot:
            try:
                await local_bot.shutdown()
            except Exception:
                pass

async def process_auto_broadcast(local_bot, file_id, title, artist, user_first_name):
    """
    موتور انتشار خودکار (Auto-Broadcast Engine).
    بررسی می‌کند که آیا در پنل ادمین انتشار خودکار روشن است یا خیر.
    """
    try:
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
            
            if not settings or not settings['is_auto_broadcast_enabled'] or not settings['auto_broadcast_channel_id']:
                return # انتشار خودکار خاموش است یا کانالی ست نشده
                
            channel_id = settings['auto_broadcast_channel_id']
            base_caption = settings['default_caption'] or "{title} - {artist}"
            
            # پیدا کردن کپشن اختصاصی کانال (در صورت وجود)
            channel_info = conn.execute("SELECT caption_template FROM channels WHERE chat_id = ?", (channel_id,)).fetchone()
            if channel_info and channel_info['caption_template'] and channel_info['caption_template'].strip():
                base_caption = channel_info['caption_template']
                
            # جایگذاری متغیرها
            final_caption = base_caption.replace('{title}', title or 'Unknown')\
                                        .replace('{artist}', artist or 'Unknown')\
                                        .replace('{sender}', user_first_name or 'User')
            
            await local_bot.send_audio(
                chat_id=channel_id,
                audio=file_id,
                caption=final_caption,
                title=title,
                performer=artist,
                parse_mode=ParseMode.MARKDOWN
            )
            logger.info(f"✅ Auto-Broadcast sent to {channel_id}: {title}")
    except Exception as e:
        logger.error(f"❌ Auto-Broadcast Engine Error: {e}")

# ==========================================
# 🌟 BACKGROUND TASK: ARTIST DISCOGRAPHY INGESTION
# ==========================================

@huey.task()
def ingest_artist_campaign_task(campaign_id, tracks, artist_name, target_channel_id):
    """پردازش ناهمگام و تزریق پس‌زمینه ترک‌های یک خواننده بدون مسدود کردن وب سرور"""
    logger.info(f"🌟 Starting Background Ingest for Campaign {campaign_id}: {artist_name} ({len(tracks)} tracks)")
    from core.services.crawler import crawler_service
    import sqlite3

    for trk in tracks:
        title = trk.get('title')
        artist = trk.get('artist_string') or (', '.join(trk.get('artists', [])) if trk.get('artists') else artist_name)
        cover_url = (trk.get('album') or {}).get('cover_url') or trk.get('cover_url')
        duration_sec = trk.get('duration_seconds') or (trk.get('duration_ms', 0) // 1000)
        album_name = (trk.get('album') or {}).get('name') or trk.get('album_name') or ''
        release_date = (trk.get('album') or {}).get('release_date') or trk.get('release_date') or ''
        spotify_url = trk.get('spotify_url') or ''

        # ۱. تطابق هوشمند یوتیوب موزیک برای پیدا کردن Audio Video ID با اعتبارسنجی عنوان، خواننده و طول آهنگ
        query = f"{artist} {title}"
        vid = yt_service.find_best_match(query, title=title, artist=artist, duration=duration_sec)
        if not vid:
            continue

        with sqlite3.connect(Config.DATABASE_URI) as conn:
            # ۲. به‌روزرسانی ردیف موجود در جدول campaign_tracks به جای درج تکراری
            existing = conn.execute("SELECT id FROM campaign_tracks WHERE campaign_id = ? AND title = ?", (campaign_id, title)).fetchone()
            if existing:
                conn.execute("""
                    UPDATE campaign_tracks 
                    SET youtube_id = ?, status = 'queued', duration_seconds = coalesce(nullif(duration_seconds, 0), ?)
                    WHERE id = ?
                """, (vid, duration_sec, existing[0]))
            else:
                conn.execute("""
                    INSERT INTO campaign_tracks (campaign_id, title, artist, album_name, release_date, cover_url, duration_seconds, spotify_url, youtube_id, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued')
                """, (campaign_id, title, artist, album_name, release_date, cover_url, duration_sec, spotify_url, vid))

            # ۳. ثبت در جدول صف ingestion_logs
            cur = conn.execute("""
                INSERT INTO ingestion_logs (title, performer, youtube_id, source, status)
                VALUES (?, ?, ?, ?, 'queued')
            """, (title, artist, vid, f"artist_hub:{artist_name[:20]}"))
            log_id = cur.lastrowid
            conn.commit()

        # ۴. ارسال ترک به صف پس‌زمینه با اولویت استاندارد (تا جلوی کاربران زنده را نگیرد)
        download_and_process_track(
            video_id=vid,
            title=title,
            artist=artist,
            user_id=0,
            user_first_name="ArtistHub",
            session_token=None,
            chat_id=None,
            message_id=None,
            quality=None,
            cover_url=cover_url,
            duration=duration_sec,
            log_id=log_id,
            target_channel_id=target_channel_id,
            priority=8
        )

# ==========================================
# 🎧 MAIN TASK: SINGLE TRACK DOWNLOAD
# ==========================================

def _run_coro_cleanly(coro):
    """Run an async body on a fresh loop and drain Telethon leftovers before close."""
    from core.services.telegram_leech_service import telegram_leech_service

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        async def _wrapped():
            try:
                return await coro
            finally:
                await telegram_leech_service.release_client()

        return loop.run_until_complete(_wrapped())
    finally:
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()
        asyncio.set_event_loop(None)


@huey.task()
def download_and_process_track(video_id, title, artist, user_id, user_first_name, session_token, chat_id, message_id, quality=None, cover_url=None, duration=None, log_id=None, target_channel_id=None, priority=None, spotify_url=None, **kwargs):
    """ورکر تسک برای دانلود و پردازش یک آهنگ (Non-blocking)"""
    logger.info(f"🚀 Task Started: {title} ({video_id})")
    request_log.resume(kwargs.get('request_id'))
    _run_coro_cleanly(
        _async_logic(video_id, title, artist, user_id, user_first_name, session_token, chat_id, message_id, quality, cover_url=cover_url, duration=duration, log_id=log_id, target_channel_id=target_channel_id, spotify_url=spotify_url)
    )

async def _async_logic(video_id, title, artist, user_id, user_first_name, session_token, chat_id, message_id, quality=None, is_batch=False, cover_url=None, duration=None, log_id=None, target_channel_id=None, spotify_url=None):
    """
    is_batch: اگر True باشد، پیام وضعیتی که در هندلر ساخته شده (message_id) پاک نمی‌شود، 
    چون آن پیام قرار است به عنوان نوار پیشرفت کل پلی‌لیست عمل کند. اما فایل صوتی حتماً ارسال می‌شود.
    """
    path = None
    local_bot = get_bot_instance()
    
    if log_id:
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.execute("UPDATE ingestion_logs SET status = 'downloading' WHERE id = ?", (log_id,))
                conn.commit()
        except Exception:
            pass

    try:
        # ۱. تثبیت عنوان و خواننده اصلی (اگر از قبل مشخص است، قفل می‌شود و نباید تغییر کند)
        is_known_title = bool(title and title not in ['Unknown Track', 'YouTube Track'])
        is_known_artist = bool(artist and artist not in ['Unknown', 'Unknown Artist'])

        final_title = title if is_known_title else None
        final_artist = artist if is_known_artist else None

        # ۲. واکشی متادیتای غنی با اولویت کاور ارسالی (از اسپاتیفای) یا کاور یوتیوب
        yt_thumb = cover_url or (f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg" if video_id else None)
        rich_metadata = metadata_service.get_full_metadata(artist, title, duration=duration, thumbnail_url=yt_thumb, video_id=video_id)
        
        if not final_title:
            final_title = rich_metadata.get('title') or title or 'Unknown Track'
        if not final_artist:
            final_artist = rich_metadata.get('artist') or artist or 'Unknown Artist'

        # تضمین تطابق متادیتا برای تزریق به Mutagen با نام‌های قطعی
        rich_metadata['title'] = final_title
        rich_metadata['artist'] = final_artist
        if duration and not rich_metadata.get('duration'):
            rich_metadata['duration'] = duration

        # ۲.۵. ⚡️ بررسی وجود ترک در مخزن (Cache Vault)
        cached_track = None
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.row_factory = sqlite3.Row
                c_row = conn.execute("SELECT * FROM tracks WHERE youtube_id = ?", (video_id,)).fetchone()
                if c_row:
                    cached_track = dict(c_row)
        except Exception as c_err:
            logger.warning(f"Cache check error: {c_err}")

        if cached_track:
            # 🛡 بررسی اعتبارسنجی مدت‌زمان و حجم ترک در کش مخزن (Duration & Size Integrity Guard)
            expected_dur = duration or rich_metadata.get('duration')
            cached_dur = cached_track.get('duration') or 0
            cached_size = cached_track.get('file_size') or 0

            # اگر حجم فایل کمتر از ۵۰۰ کیلوبایت باشد در حالی که آهنگ بیش از ۳۰ ثانیه است، فایل خراب یا خالی است
            is_corrupt_size = bool(cached_dur > 30 and cached_size < 500 * 1024)
            is_duration_mismatch = bool(expected_dur and cached_dur and abs(expected_dur - cached_dur) > 15)

            if is_duration_mismatch or is_corrupt_size:
                logger.warning(
                    f"⚠️ Vault Cache Mismatch/Corrupt for '{final_title}' ({video_id}): "
                    f"Cached duration ({cached_dur}s), size ({cached_size}B, corrupt={is_corrupt_size}). "
                    f"Bypassing stale/corrupted vault cache to re-download true audio."
                )
                cached_track = None
            else:
                logger.info(f"⚡️ Vault Hit for '{final_title}' ({video_id})! Skipping YouTube download.")
                # اطمینان از وجود لیریک در lyrics_cache برای وب‌پلیر بدون بلاک کردن جریان
                if cached_track.get('file_unique_id') and rich_metadata.get('lyrics'):
                    try:
                        with sqlite3.connect(Config.DATABASE_URI) as conn:
                            conn.execute(
                                "INSERT OR REPLACE INTO lyrics_cache (file_unique_id, lyrics, source, updated_at) VALUES (?, ?, ?, ?)",
                                (cached_track['file_unique_id'], rich_metadata['lyrics'], "lrclib", int(time.time()))
                            )
                            conn.commit()
                    except Exception:
                        pass
                track_meta = cached_track
                path = None
        
        if not cached_track:
            # ۲.۸. ⚡️ اولویت اول: واکشی ابری فوق‌سریع ۳۲۰kbps از طریق یوزربات تلگرام (Cloud-to-Cloud Leech)
            if not spotify_url and video_id:
                try:
                    with sqlite3.connect(Config.DATABASE_URI) as conn:
                        row = conn.execute("SELECT spotify_url FROM campaign_tracks WHERE youtube_id = ? AND spotify_url IS NOT NULL LIMIT 1", (video_id,)).fetchone()
                        if row:
                            spotify_url = row[0]
                except Exception:
                    pass

            leech_media_url = spotify_url
            leech_youtube_id = None
            if not leech_media_url and video_id and not str(video_id).startswith('sc_'):
                leech_media_url = f"https://www.youtube.com/watch?v={video_id}"
                leech_youtube_id = video_id

            async def fetch_from_bots(media_url, media_youtube_id=None):
                """Ask the Telegram bots. Returns this task's final result, or None to try the next source."""
                try:
                    from core.services.telegram_leech_service import telegram_leech_service
                    if telegram_leech_service.leech_already_exhausted(media_url):
                        logger.info(f"[Leech Priority] Bots already returned no audio for '{final_title}'. Skipping.")
                        request_log.step("bots: skipped, missed before")
                        return None
                    settings = telegram_leech_service._get_db_settings()
                    if not (settings.get('userbot_enabled') and settings.get('userbot_session_string')):
                        return None
                    logger.info(f"⚡️ [Leech Priority] Attempting cloud leech for '{final_title}' ({media_url})...")
                    leech_ok, leech_track, leech_reason = await telegram_leech_service.ingest_and_register_track(
                        media_url,
                        target_channel_id=target_channel_id,
                        title=final_title,
                        artist=final_artist,
                        youtube_id=media_youtube_id,
                        duration=duration,
                    )
                    if not leech_ok:
                        request_log.step(f"bots: {leech_track}")
                        return None
                except Exception as leech_err:
                    logger.warning(f"Cloud leech attempt skipped/failed: {leech_err}, trying the next source.")
                    request_log.step(f"bots error: {str(leech_err)[:100]}")
                    return None

                logger.info(f"✅ [Leech Priority] Cloud leech succeeded for '{final_title}'!")
                request_log.finish("sent", leech_track)
                if log_id:
                    try:
                        with sqlite3.connect(Config.DATABASE_URI) as conn:
                            conn.execute("UPDATE ingestion_logs SET status = 'completed', completed_at = CURRENT_TIMESTAMP WHERE id = ?", (log_id,))
                            conn.commit()
                    except Exception:
                        pass

                caption = f"🎧 *{final_title}*\n👤 {final_artist}"
                if is_batch:
                    # The batch counts and sends only tuples; a bare True was reported as "not found".
                    return (leech_track, final_title, final_artist, caption, None)
                if message_id and chat_id and leech_track.get('file_id'):
                    try:
                        await deliver_audio_safe(local_bot, chat_id, leech_track, final_title, final_artist, caption)
                        await local_bot.delete_message(chat_id=chat_id, message_id=message_id)
                    except Exception as send_err:
                        logger.warning(f"Failed to forward leeched track to user: {send_err}")
                return True

            if leech_media_url:
                fetched = await fetch_from_bots(leech_media_url, leech_youtube_id)
                if fetched:
                    return fetched

            # محاسبه هوشمند بیت‌ریت برای فایل‌های طولانی (بیش از ۲۰ دقیقه) تا حجم فایل زیر ۴۸ مگابایت تلگرام بماند
            effective_quality = quality
            file_duration = duration or rich_metadata.get('duration')
            if file_duration and file_duration > 1200:
                # فرمول: (45MB * 8192kb) / مدت_ثانیه -> بیت‌ریت بهینه
                calc_bitrate = int((45 * 8192) / file_duration)
                safe_bitrate = max(64, min(128, calc_bitrate))
                effective_quality = str(safe_bitrate)
                logger.info(f"🎧 Long audio detected ({file_duration}s). Auto-adjusting quality to {effective_quality}kbps for Telegram 50MB limit.")

            # ۳. دانلود از یوتیوب یا ساندکلاد و تزریق متادیتا با Mutagen
            path = await yt_service.download(video_id, quality=effective_quality, metadata=rich_metadata)
            
            if not path and not spotify_url:
                # Last source: the same song on Spotify opens the full bot pool.
                from core.services.spotify_extractor import spotify_extractor
                spotify_match = await asyncio.to_thread(
                    spotify_extractor.find_track_url, final_title, final_artist, file_duration
                )
                request_log.step(f"spotify lookup: {spotify_match or 'none'}")
                if spotify_match:
                    fetched = await fetch_from_bots(spotify_match)
                    if fetched:
                        return fetched

            if not path:
                request_log.finish("failed")
                if log_id:
                    try:
                        with sqlite3.connect(Config.DATABASE_URI) as conn:
                            conn.execute("UPDATE ingestion_logs SET status = 'failed', error_msg = 'Download failed' WHERE id = ?", (log_id,))
                            conn.commit()
                    except Exception: pass
                
                _mark_campaign_track_failed(video_id, 'Download failed')

                if message_id and not is_batch:
                    try:
                        await local_bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=SONG_FAILED_TEXT)
                    except Exception: pass
                return False

            # ۳.۵. 🛡 بازرسی نهایی حجم فایل برحسب سایز واقعی دیسک (Strict Size Guard)
            # اگر حجم فایل خروجی تحت هر شرایطی بالای ۴۸ مگابایت بود، با ffmpeg فشرده‌سازی سریع انجام بده
            try:
                actual_size_bytes = os.path.getsize(path)
                if actual_size_bytes > 48 * 1024 * 1024:
                    logger.warning(f"⚠️ File size ({actual_size_bytes / (1024*1024):.1f}MB) exceeds 48MB! Compressing via FFmpeg...")
                    compressed_path = os.path.join(yt_service.download_dir, f"cmp_{video_id}.mp3")
                    # فشرده‌سازی سریع به ۹۶kbps
                    cmd = f'ffmpeg -y -i "{path}" -b:a 96k -map a "{compressed_path}"'
                    proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    await proc.communicate()
                    if os.path.exists(compressed_path) and os.path.getsize(compressed_path) > 0:
                        os.replace(compressed_path, path)
                        logger.info(f"✅ Successfully compressed {video_id}.mp3 down to {os.path.getsize(path) / (1024*1024):.1f}MB!")
            except Exception as sz_err:
                logger.error(f"Size guard compression error: {sz_err}")

            # ۴. آپلود به کانال آرشیو خاموش (Storage) با تزریق تامنیل و دریافت شناسه پیام
            file_duration = 0
            try:
                audio_check = MP3(path)
                file_duration = int(audio_check.info.length)
            except Exception:
                file_duration = duration or rich_metadata.get('duration') or 0

            tg_audio, storage_msg_id = await upload_to_telegram(
                local_bot, path, final_title, final_artist, video_id,
                cover_bytes=rich_metadata.get('cover_bytes'),
                duration=file_duration
            )
            if not tg_audio:
                request_log.step("telegram upload failed")
                request_log.finish("failed")
                if log_id:
                    try:
                        with sqlite3.connect(Config.DATABASE_URI) as conn:
                            conn.execute("UPDATE ingestion_logs SET status = 'failed', error_msg = 'Telegram storage archive failed' WHERE id = ?", (log_id,))
                            conn.commit()
                    except Exception: pass
                
                _mark_campaign_track_failed(video_id, 'Telegram archive failed')

                if message_id and not is_batch:
                    await local_bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=SONG_FAILED_TEXT)
                return False

            actual_bitrate = int(quality) if quality else int(Config.AUDIO_QUALITY if hasattr(Config, 'AUDIO_QUALITY') else 192)

            # ۴. ذخیره در دیتابیس
            track_meta = {
                'file_unique_id': tg_audio.file_unique_id,
                'file_id': tg_audio.file_id,
                'title': final_title, 'performer': final_artist,
                'duration': tg_audio.duration or file_duration,
                'file_size': tg_audio.file_size or (os.path.getsize(path) if os.path.exists(path) else 0),
                'thumb_id': tg_audio.thumbnail.file_id if tg_audio.thumbnail else None,
                'youtube_id': video_id, 'bitrate': actual_bitrate,
                'storage_message_id': storage_msg_id
            }

            sql = """
                INSERT INTO tracks (file_unique_id, file_id, title, performer, duration, file_size, thumb_id, youtube_id, bitrate, storage_message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(youtube_id) DO UPDATE SET 
                    file_unique_id=excluded.file_unique_id,
                    file_id=excluded.file_id,
                    title=excluded.title,
                    performer=excluded.performer,
                    duration=excluded.duration,
                    file_size=excluded.file_size,
                    thumb_id=excluded.thumb_id,
                    bitrate=excluded.bitrate,
                    storage_message_id=excluded.storage_message_id
            """
            bot_db_exec(sql, (
                track_meta['file_unique_id'], track_meta['file_id'], track_meta['title'], 
                track_meta['performer'], track_meta['duration'], track_meta['file_size'], 
                track_meta['thumb_id'], track_meta['youtube_id'], track_meta['bitrate'],
                storage_msg_id
            ))
        
        if log_id:
            try:
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    conn.execute("UPDATE ingestion_logs SET status = 'completed', completed_at = CURRENT_TIMESTAMP WHERE id = ?", (log_id,))
                    conn.commit()
            except Exception: pass

        if rich_metadata.get('lyrics'):
             try:
                 with sqlite3.connect(Config.DATABASE_URI) as conn:
                     conn.execute("INSERT OR REPLACE INTO lyrics_cache (file_unique_id, lyrics, source, updated_at) VALUES (?, ?, ?, ?)",
                                (track_meta['file_unique_id'], rich_metadata['lyrics'], "lrclib", int(time.time())))
                     conn.commit()
             except: pass

        if message_id and not is_batch:
            try: await local_bot.delete_message(chat_id=chat_id, message_id=message_id)
            except: pass

        # ۵. ثبت دانلود کاربر در جدول اختصاصی user_downloads (فقط برای کاربران واقعی، نه عملیات سیستمی)
        track_db_id = None
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            cur = conn.execute("SELECT id FROM tracks WHERE youtube_id=?", (video_id,))
            t_res = cur.fetchone()
            if t_res: track_db_id = t_res[0]

        if track_db_id and user_id and user_id != 0:
            from core.services.bot.database import log_user_download
            source_tag = 'spotify_playlist' if is_batch else 'bot'
            log_user_download(telegram_id=user_id, track_id=track_db_id, source=source_tag, first_name=user_first_name)

        # ۶. تزریق به هاب (در صورت فعال بودن سشن وب‌پلیر)
        reply_markup = None
        d_name = "Hub"
        if session_token:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.row_factory = sqlite3.Row  
                res = conn.execute("SELECT device_name, admin_id FROM sessions WHERE token=?", (session_token,)).fetchone()
                d_name = res['device_name'] if res and res['device_name'] else f"Hub-{session_token[:4]}"
                hub_admin_id = res['admin_id'] if res else None

            base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
            hub_url = f"{base_url}/live/{session_token}"
            reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Open Player", url=hub_url)]])

            if track_db_id:
                internal_user_id = get_user_id(user_id)
                safe_owner_id = hub_admin_id if hub_admin_id else internal_user_id
                
                bot_db_exec("""
                    INSERT INTO playlist_items (owner_id, track_id, added_by, session_token) 
                    VALUES (?, ?, ?, ?)
                """, (safe_owner_id, track_db_id, internal_user_id, session_token))

                notify_web_bridge({
                    'type': 'new_track', 'title': final_title, 'performer': final_artist,
                    'file_unique_id': track_meta['file_unique_id'], 'duration': track_meta['duration'],
                    'added_by': user_first_name, 'session_token': session_token,
                    'sync_timestamp': time.time() 
                })
        
        # ۶. ارسال فایل صوتی به چت درخواست‌کننده با قابلیت خودترمیمی (در صورت وجود کاربر)
        hub_link = f"[{d_name}]({hub_url})" if session_token else ""
        user_caption = f"🎧 *{final_title}*\n👤 {final_artist}" + (f"\n📺 Added to {hub_link}" if session_token else "")
        if not is_batch and chat_id:
            try:
                # نمایش وضعیت زنده تلگرام برای کاربر (Uploading Audio Status)
                from telegram.constants import ChatAction
                try:
                    await local_bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
                except Exception:
                    pass

                await deliver_audio_safe(
                    local_bot=local_bot, chat_id=chat_id, track_row=track_meta,
                    title=final_title, artist=final_artist, user_caption=user_caption,
                    reply_markup=reply_markup
                )
            except Exception as e:
                logger.error(f"Failed to deliver audio to user: {e}")

            # ۷. 🔥 اجرای موتور Automation Rules 🔥
            await process_auto_broadcast(local_bot, track_meta['file_id'], final_title, final_artist, user_first_name)

        # ۸. 📻 ارسال به کانال اختصاصی آرتیست (Target Channel) فقط در صورت تعیین و متفاوت بودن با کانال ذخیره‌سازی اصلی
        channel_delivery_ok = True
        channel_delivery_err = None
        is_distinct_target_channel = target_channel_id and str(target_channel_id).strip() and str(target_channel_id).strip() != str(Config.STORAGE_CHANNEL_ID).strip()
        if is_distinct_target_channel:
            try:
                channel_caption = f"🎵 *{final_title}*\n👤 {final_artist}\n\n📻 @LyrazMusic\n🤖 @LyrazBot"
                await deliver_audio_safe(
                    local_bot=local_bot,
                    chat_id=target_channel_id,
                    track_row=track_meta,
                    title=final_title,
                    artist=final_artist,
                    user_caption=channel_caption
                )
                logger.info(f"✅ Delivered track {final_title} to distinct target channel {target_channel_id}")
                # ایجاد وقفه امن ۱.۵ ثانیه‌ای برای جلوگیری کامل از FloodWait تلگرام
                await asyncio.sleep(1.5)
            except Exception as ch_err:
                channel_delivery_ok = False
                channel_delivery_err = str(ch_err)
                logger.error(f"Failed to deliver track to target channel {target_channel_id}: {ch_err}")

        # ۹. به‌روزرسانی وضعیت کمپین آرتیست در دیتابیس (بر اساس نتیجه واقعی ارسال به کانال)
        try:
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                if channel_delivery_ok:
                    conn.execute("""
                        UPDATE campaign_tracks 
                        SET status = 'completed', error_msg = NULL, delivered_at = CURRENT_TIMESTAMP 
                        WHERE youtube_id = ?
                    """, (video_id,))
                else:
                    _mark_campaign_track_failed(video_id, channel_delivery_err or "Channel delivery failed")
                
                # دریافت campaign_id
                c_row = conn.execute("SELECT campaign_id FROM campaign_tracks WHERE youtube_id = ?", (video_id,)).fetchone()
                if c_row:
                    cid = c_row[0]
                    conn.execute("""
                        UPDATE artist_campaigns 
                        SET completed_tracks = (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = ? AND status = 'completed'),
                            status = CASE 
                                WHEN (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = ? AND status IN ('queued', 'downloading')) = 0 
                                     AND (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = ? AND status = 'completed') > 0
                                THEN 'completed' 
                                ELSE 'processing' 
                            END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                    """, (cid, cid, cid, cid))
                conn.commit()
        except Exception as camp_err:
            logger.warning(f"Campaign status update error: {camp_err}")

        request_log.finish("sent", track_meta)
        if not is_batch:
            return track_meta
        else:
            return (track_meta, final_title, final_artist, user_caption, reply_markup)

    except Exception as e:
        logger.error(f"Worker Task Failed: {e}")
        request_log.step(f"error: {str(e)[:150]}")
        request_log.finish("failed")
        return False
    finally:
        if path or video_id:
            yt_service.cleanup(path, video_id=video_id)
        try: await local_bot.initialize() ; await local_bot.shutdown()
        except: pass


# ==========================================
# 🗂 BATCH PLAYLIST PROCESSING
# ==========================================

@huey.task()
def download_playlist_batch(tracks, playlist_name, cover_url, user_id, user_first_name, session_token, chat_id, message_id, quality=None):
    logger.info(f"🗂 Starting Batch Download: {playlist_name} ({len(tracks)} tracks)")
    _run_coro_cleanly(
        _async_batch_logic(tracks, playlist_name, cover_url, user_id, user_first_name, session_token, chat_id, message_id, quality)
    )

async def _async_batch_logic(tracks, playlist_name, cover_url, user_id, user_first_name, session_token, chat_id, message_id, quality):
    local_bot = get_bot_instance()
    total = len(tracks)
    safe_playlist = html.escape(playlist_name or "Playlist")
    success_count = 0
    failed_count = 0
    processed_count = 0

    state_lock = asyncio.Lock()
    semaphore = asyncio.Semaphore(5)
    last_edit_time = 0

    # ۱. بازیابی سریع از مخزن تلگرام در صورت خالی بودن دیتابیس (Cold-Start Vault Sync)
    def check_db_empty():
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            row = conn.execute("SELECT count(*) FROM tracks").fetchone()
            return (row[0] if row else 0) == 0

    if await asyncio.to_thread(check_db_empty):
        logger.info("Database empty on batch start. Running fast Vault Auto-Sync from channel...")
        await sync_vault_from_channel(local_bot)

    # ۲. صف تحویل لحظه‌ای (Ready-First Delivery Queue)
    # ترک‌ها به محض آماده شدن ارسال می‌شوند تا ابتدای پخش پشت ترک‌های کند صف گیر نکند.
    delivery_queue = asyncio.Queue()

    async def delivery_consumer():
        while True:
            item = await delivery_queue.get()
            if item is None:
                delivery_queue.task_done()
                break
            track_row, t_title, t_artist, t_caption, t_markup = item
            try:
                await deliver_audio_safe(
                    local_bot=local_bot, chat_id=chat_id, track_row=track_row,
                    title=t_title, artist=t_artist, user_caption=t_caption,
                    reply_markup=t_markup
                )
                await asyncio.sleep(0.8)
            except Exception as e:
                logger.error(f"Ready-first delivery error: {e}")
            finally:
                delivery_queue.task_done()

    consumer_task = asyncio.create_task(delivery_consumer())

    async def ship_cached_track(cached, title, artist):
        """Queue one resolved track for immediate send."""
        cached = dict(cached)
        d_name = "Hub"
        reply_markup = None
        hub_url = ""

        track_db_id = cached.get('id') if isinstance(cached, dict) else None
        if not track_db_id and cached.get('storage_message_id'):
            try:
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    row = conn.execute(
                        "SELECT id FROM tracks WHERE storage_message_id = ? LIMIT 1",
                        (cached['storage_message_id'],),
                    ).fetchone()
                    if row:
                        track_db_id = row[0]
            except Exception:
                pass

        if user_id and track_db_id:
            from core.services.bot.database import log_user_download
            await asyncio.to_thread(log_user_download, user_id, track_db_id, 'spotify_playlist', user_first_name)

        if session_token and track_db_id:
            def update_hub():
                with sqlite3.connect(Config.DATABASE_URI) as conn:
                    conn.row_factory = sqlite3.Row
                    res = conn.execute("SELECT device_name, admin_id FROM sessions WHERE token=?", (session_token,)).fetchone()
                    d_n = res['device_name'] if res and res['device_name'] else f"Hub-{session_token[:4]}"
                    h_admin_id = res['admin_id'] if res else None
                int_uid = get_user_id(user_id)
                safe_owner = h_admin_id if h_admin_id else int_uid
                bot_db_exec(
                    "INSERT INTO playlist_items (owner_id, track_id, added_by, session_token) VALUES (?, ?, ?, ?)",
                    (safe_owner, track_db_id, int_uid, session_token),
                )
                return d_n

            d_name = await asyncio.to_thread(update_hub)
            base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
            hub_url = f"{base_url}/live/{session_token}"
            reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Open Player", url=hub_url)]])
            notify_web_bridge({
                'type': 'new_track', 'title': title, 'performer': artist,
                'file_unique_id': cached.get('file_unique_id'), 'duration': cached.get('duration'),
                'added_by': user_first_name, 'session_token': session_token,
                'sync_timestamp': time.time()
            })

        hub_link = f"[{d_name}]({hub_url})" if hub_url else ""
        user_caption = f"🎧 *{title}*\n👤 {artist}" + (f"\n📺 Added to {hub_link}" if hub_link else "")
        await delivery_queue.put((cached, title, artist, user_caption, reply_markup))
        if cached.get('file_id'):
            asyncio.create_task(process_auto_broadcast(local_bot, cached['file_id'], title, artist, user_first_name))

    already_shipped = set()

    def prefetch_vault(spotify_ids):
        if not spotify_ids:
            return {}
        placeholders = ",".join("?" for _ in spotify_ids)
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""
                SELECT * FROM tracks
                WHERE spotify_id IN ({placeholders})
                  AND storage_message_id IS NOT NULL
                  AND file_id IS NOT NULL
                """,
                tuple(spotify_ids),
            ).fetchall()
        return {row["spotify_id"]: dict(row) for row in rows if row["spotify_id"]}

    spotify_ids = []
    for track_info in tracks:
        sp_id = track_info.get('spotify_id') or track_info.get('id')
        if sp_id:
            spotify_ids.append(sp_id)
    vault_hits = await asyncio.to_thread(prefetch_vault, list(dict.fromkeys(spotify_ids)))
    for idx, track_info in enumerate(tracks):
        sp_id = track_info.get('spotify_id') or track_info.get('id')
        cached = vault_hits.get(sp_id) if sp_id else None
        if not cached:
            continue
        await ship_cached_track(cached, track_info.get('title') or "Unknown Track", track_info.get('artist') or "Unknown Artist")
        already_shipped.add(idx)
        async with state_lock:
            success_count += 1
            processed_count += 1

    async def update_progress_safe(current_title=""):
        nonlocal last_edit_time
        now = time.time()
        if now - last_edit_time >= 2.5:
            last_edit_time = now
            try:
                progress = generate_progress_bar(processed_count, total)
                status_text = f"🗂 <b>{safe_playlist}</b>\n\n{progress}\n✅ {success_count} of {total} sent" + (f"\n😕 {failed_count} not found" if failed_count else "")
                await local_bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=status_text, parse_mode=ParseMode.HTML)
            except Exception:
                pass

    async def process_single_batch_track(idx, track_info):
        nonlocal success_count, failed_count, processed_count
        if idx in already_shipped:
            return True
        search_query = track_info['search_query']
        title = track_info['title']
        artist = track_info['artist']
        track_duration = track_info.get('duration')

        async with semaphore:
            await update_progress_safe(title)
            request_log.start(user_id, f"playlist: {playlist_name}", title, artist, track_duration)
            try:
                vid = track_info.get('videoId') or track_info.get('video_id')
                sp_url = track_info.get('spotify_url')
                sp_id = track_info.get('spotify_id') or track_info.get('id')

                # ⚡️ Fast-Track 1: Multi-Gate Vault Cache Check (Zero-Wait)
                from core.services.telegram_leech_service import telegram_leech_service
                cached, match_type = telegram_leech_service.find_existing_in_vault(
                    spotify_id=sp_id,
                    youtube_id=vid,
                    title=title,
                    artist=artist,
                    duration=track_duration
                )

                # ⚡️ Fast-Track 2: If NOT in vault, try Telegram Cloud Leech (bot pool)
                # Bypasses YouTube datacenter bot blocks and downloads 320kbps original audio!
                if not cached and sp_url:
                    if telegram_leech_service.leech_already_exhausted(sp_url):
                        logger.info(f"[Batch Leech] Bots already missed '{title}'. Skipping cloud leech.")
                    else:
                        settings = telegram_leech_service._get_db_settings()
                        if settings.get('userbot_enabled') and settings.get('userbot_session_string'):
                            logger.info(f"⚡️ [Batch Leech] Cloud leeching '{title}' via Telegram userbot ({sp_url})...")
                            leech_ok, leech_data, leech_reason = await telegram_leech_service.ingest_and_register_track(sp_url, title=title, artist=artist, duration=track_duration)
                            if leech_ok and leech_data.get('file_id'):
                                cached = leech_data
                            else:
                                logger.info(f"Batch leech skipped/failed for '{title}': {leech_reason}")

                # 🔄 Fallback 3: YouTube Search & yt-dlp only if leech is not available or failed
                if not cached:
                    if not vid:
                        vid = await asyncio.to_thread(yt_service.find_best_match, search_query, title, artist, track_duration)
                    if not vid:
                        request_log.finish("failed")
                        async with state_lock:
                            failed_count += 1
                            processed_count += 1
                        return False

                    def check_cache():
                        with sqlite3.connect(Config.DATABASE_URI) as conn:
                            conn.row_factory = sqlite3.Row
                            cur = conn.execute("SELECT * FROM tracks WHERE youtube_id=?", (vid,))
                            return cur.fetchone()

                    cached_row = await asyncio.to_thread(check_cache)
                    if cached_row:
                        cached = dict(cached_row)

                if cached:
                    if cached.get('file_unique_id'):
                        def backfill_batch_lyrics():
                            try:
                                with sqlite3.connect(Config.DATABASE_URI) as conn:
                                    exists = conn.execute("SELECT 1 FROM lyrics_cache WHERE file_unique_id=?", (cached['file_unique_id'],)).fetchone()
                                    if not exists:
                                        lyr = metadata_service.fetch_lyrics(artist, title, duration=track_duration)
                                        if lyr:
                                            conn.execute(
                                                "INSERT OR REPLACE INTO lyrics_cache (file_unique_id, lyrics, source, updated_at) VALUES (?, ?, ?, ?)",
                                                (cached['file_unique_id'], lyr, "lrclib", int(time.time()))
                                            )
                                            conn.commit()
                            except Exception:
                                pass
                        asyncio.create_task(asyncio.to_thread(backfill_batch_lyrics))

                    request_log.finish("sent", cached)
                    await ship_cached_track(cached, title, artist)
                    async with state_lock:
                        success_count += 1
                        processed_count += 1
                    await update_progress_safe(title)
                    return True
                else:
                    result = await _async_logic(vid, title, artist, user_id, user_first_name, session_token, chat_id, message_id=message_id, quality=quality, is_batch=True, duration=track_duration, spotify_url=sp_url)
                    if result and isinstance(result, tuple):
                        await delivery_queue.put(result)
                        async with state_lock:
                            success_count += 1
                            processed_count += 1
                        await update_progress_safe(title)
                        return True
                    else:
                        async with state_lock:
                            failed_count += 1
                            processed_count += 1
                        await update_progress_safe(title)
                        return False

            except Exception as e:
                logger.error(f"Error processing track {title}: {e}")
                async with state_lock:
                    failed_count += 1
                    processed_count += 1
                await update_progress_safe(title)
                return False

    try:
        # پین کردن پیام پیشرفت (بدون صدا) تا هنگام دریافت آهنگ‌ها در بالای صفحه چت بماند
        try:
            await local_bot.pin_chat_message(chat_id=chat_id, message_id=message_id, disable_notification=True)
        except Exception as pin_err:
            logger.debug(f"Could not pin progress message: {pin_err}")

        if cover_url:
            try:
                await local_bot.send_photo(
                    chat_id=chat_id, 
                    photo=cover_url, 
                    caption=f"🗂 <b>{safe_playlist}</b>\n{total} songs", 
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.warning(f"Could not send cover photo: {e}")

        # اجرای موازی تا ۵ ترک همزمان با ارسال لحظه‌ای ترک‌های آماده
        tasks = [process_single_batch_track(idx, t) for idx, t in enumerate(tracks)]
        await asyncio.gather(*tasks, return_exceptions=True)
        await delivery_queue.join()
        await delivery_queue.put(None)
        await consumer_task

        # پایان دانلود: آنپین کردن پیام پیشرفت از بالای صفحه چت
        try:
            await local_bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass

        try:
            await local_bot.edit_message_text(
                chat_id=chat_id, 
                message_id=message_id, 
                text=f"🗂 <b>{safe_playlist}</b>\n\n{generate_progress_bar(total, total)}\n✅ Finished", 
                parse_mode=ParseMode.HTML
            )
        except Exception as e:
            logger.error(f"Failed to update final progress bar: {e}")

        try:
            final_text = f"🎉 <b>{safe_playlist}</b> is done: {success_count} of {total} songs sent."
            if failed_count:
                final_text += f"\n\n😕 I couldn't get {failed_count}. Try sending those by name."
            await local_bot.send_message(
                chat_id=chat_id,
                text=final_text,
                parse_mode=ParseMode.HTML
            )
        except Exception as e:
            logger.error(f"Failed to send final completion message: {e}")

    except Exception as e:
        logger.error(f"Batch Logic Error: {e}")
    finally:
        try: await local_bot.initialize() ; await local_bot.shutdown()
        except: pass


# ==========================================
# 📣 ADMIN TOOLS: BULK BROADCASTING
# ==========================================

@huey.task()
def send_bulk_message_task(target_telegram_ids, message_text):
    logger.info(f"📣 Starting Bulk Broadcast to {len(target_telegram_ids)} users.")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(
            _async_bulk_broadcast(target_telegram_ids, message_text)
        )
    finally:
        loop.close()

async def _async_bulk_broadcast(target_telegram_ids, message_text):
    local_bot = Bot(token=Config.BOT_TOKEN)
    success_count = 0
    failed_count = 0
    
    for user_id in target_telegram_ids:
        try:
            await local_bot.send_message(
                chat_id=user_id,
                text=message_text,
                parse_mode=ParseMode.MARKDOWN,
                disable_web_page_preview=True
            )
            success_count += 1
        except Exception as e:
            logger.warning(f"[-] Broadcast failed for {user_id}: {e}")
            failed_count += 1
        
        await asyncio.sleep(0.05)
        
    logger.info(f"✅ Broadcast Completed. Success: {success_count} | Failed: {failed_count}")
    try: await local_bot.initialize() ; await local_bot.shutdown()
    except: pass


# ==========================================
# ⏰ AUTONOMOUS CATALOG PRE-WARMER SCHEDULER
# ==========================================

_LAST_CRAWLER_CHECK = 0
_CRAWLER_LOCK = threading.Lock()

@huey.periodic_task(crontab(minute='*/15'), priority=15, expires=600)
def check_crawler_schedule():
    """
    تسک زمان‌بندی‌شده دوره‌ای (هر ۱۵ دقیقه):
    بررسی ساعت اجرای کراولر خودکار طبق ساعت تنظیم‌شده در داشبورد ادمین
    با قفل ایمن و غیرانسدادی درون‌حافظه‌ای و انقضای خودکار برای جلوگیری از انباشت در صف
    """
    global _LAST_CRAWLER_CHECK
    now_ts = time.time()
    if now_ts - _LAST_CRAWLER_CHECK < 600:
        return
    if not _CRAWLER_LOCK.acquire(blocking=False):
        return

    try:
        _LAST_CRAWLER_CHECK = now_ts
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
            if not settings or 'crawler_enabled' not in settings.keys() or not settings['crawler_enabled']:
                return

            import datetime
            try:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo("Asia/Tehran")
                now_local = datetime.datetime.now(tz)
            except Exception:
                # فال‌بک به زمان ایران (UTC + 3:30)
                now_local = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3, minutes=30)

            today_str = now_local.strftime("%Y-%m-%d")
            sched_hour_str = settings['crawler_schedule_hour'] or '04:00'
            try:
                parts = sched_hour_str.split(':')
                sched_h, sched_m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
            except Exception:
                sched_h, sched_m = 4, 0

            current_h = now_local.hour
            current_m = now_local.minute

            # بررسی اینکه آیا به زمان اجرای تنظیم شده در روز جاری رسیده‌ایم یا خیر
            is_time_to_run = (current_h > sched_h) or (current_h == sched_h and current_m >= sched_m)
            if not is_time_to_run:
                return

            # بررسی اینکه آیا امروز تسک خودکار قبلاً اجرا شده است یا خیر
            already_run = conn.execute("""
                SELECT id FROM ingestion_logs 
                WHERE source LIKE 'auto_%' 
                AND date(created_at, '+3.5 hours') = ?
                LIMIT 1
            """, (today_str,)).fetchone()

            if already_run:
                return

            logger.info(f"🚀 [Auto-Prewarmer] Triggering Scheduled Crawler for {sched_hour_str} (Local Time: {now_local.strftime('%H:%M')})...")
            from core.services.crawler import crawler_service
            source = settings['crawler_source'] or 'global_top_50'
            max_tracks = settings['crawler_max_tracks'] or 30
            
            if source == 'persian_trending':
                tracks = crawler_service.get_persian_trending(limit=max_tracks * 2)
            else:
                chart_res = crawler_service.get_spotify_chart(source)
                tracks = chart_res.get('tracks', [])
                
            res = crawler_service.ingest_tracks_one_by_one(tracks, source_label=f"auto_{source}", max_limit=max_tracks)
            logger.info(f"✅ [Auto-Prewarmer] Dispatched: {res['queued']} queued, {res['skipped']} skipped.")
    except Exception as e:
        logger.error(f"Error in check_crawler_schedule: {e}", exc_info=True)
    finally:
        _CRAWLER_LOCK.release()


# ==========================================
# ⚡️ SPOTIFY RADAR & VAULT AUTOPILOT
# ==========================================

_LAST_AUTOPILOT_TICK = 0
_AUTOPILOT_LOCK = threading.Lock()

@huey.periodic_task(crontab(minute='*/3'), priority=5, expires=180)
def check_autopilot_tick():
    """
    تسک زمان‌بندی‌شده دوره‌ای (هر ۳ دقیقه):
    بررسی و اجرای اتوپایلوت مداوم گنجینه برای تزریق روان و پیوسته دیسکوگرافی خوانندگان و پلی‌لیست‌ها
    با قفل ایمن و غیرانسدادی، انقضای ۲ دقیقه‌ای، مکانیزم ضد انباشتگی (Debounce) و پاکسازی خودکار کش‌های موقت
    """
    global _LAST_AUTOPILOT_TICK
    now_ts = time.time()
    # اگر کمتر از ۱۲۰ ثانیه گذشته باشد، تسک‌های معلق انباشته شده را سریعا نادیده بگیر
    if now_ts - _LAST_AUTOPILOT_TICK < 120:
        return
    if not _AUTOPILOT_LOCK.acquire(blocking=False):
        return

    try:
        _LAST_AUTOPILOT_TICK = now_ts
        # ۱. پاکسازی خودکار فایل‌های واسط و موقت yt_cache قدیمی‌تر از ۱ ساعت
        yt_service.purge_stale_cache(max_age_seconds=3600)

        # ۲. تپش اتوپایلوت
        from core.services.catalog_autopilot import catalog_autopilot
        catalog_autopilot.autopilot_tick()
    except Exception as e:
        logger.error(f"Error in check_autopilot_tick: {e}")
    finally:
        _AUTOPILOT_LOCK.release()
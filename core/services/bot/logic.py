# core/services/bot/logic.py

import html
import json
import logging
import re
import sqlite3
import aiohttp
import asyncio
import time
from telegram import InlineKeyboardMarkup
from telegram.constants import ParseMode

from core.config import Config
from core.services.hub_auth import internal_headers
from .database import (
    bot_db_exec, get_user_id, get_user_current_session, 
    get_session_info, get_settings, get_channel_template
)
from .buttons import button
from .texts import t, hub_html, site_button

logger = logging.getLogger(__name__)

# ==========================================
# 🌉 CONTAINER BRIDGE (Async)
# ==========================================

async def notify_web_container(data_dict):
    """
    Sends data to the Web container to be broadcasted via SSE.
    Optimized: Now fully asynchronous using aiohttp to prevent event loop blocking.
    """
    try:
        url = "http://web:5000/internal/announce"
        sse_msg = f"data: {json.dumps(data_dict)}\n\n"
        
        timeout = aiohttp.ClientTimeout(total=2)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={'message': sse_msg}, headers=internal_headers()) as response:
                if response.status != 200:
                    logger.warning(f"Bridge returned status: {response.status}")
    except Exception as e:
        logger.error(f"Failed to bridge message to Web container: {e}")


async def playback_command(token, action, payload=None):
    """Run a playback command in the web container. Returns the new state, or None if it failed."""
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "http://web:5000/internal/playback",
                json={'token': token, 'action': action, 'payload': payload}, headers=internal_headers()
            ) as response:
                if response.status != 200:
                    logger.error(f"Playback command {action} failed: HTTP {response.status}")
                    return None
                return (await response.json())['state']
    except Exception as e:
        logger.error(f"Playback command {action} failed: {e}")
        return None


# ==========================================
# 🔑 SESSION MANAGEMENT (Live Hubs)
# ==========================================

async def activate_session_and_notify(session_token, user_id, user_first_name, context):
    """
    1. Activates the Hub in the database (via thread).
    2. Notifies the web container to trigger Live Player UI asynchronously.
    """
    # Never auto-create a Hub for a malformed token: an old player QR encoded "null",
    # and everyone who scanned it ended up in one shared Hub that no player listens to.
    if not re.fullmatch(r"[a-z0-9]{7}", session_token) and (
        session_token in ("null", "undefined", "")
        or not await asyncio.to_thread(get_session_info, session_token)
    ):
        return None

    # 1. Database Operations in Thread
    def db_ops():
        # تضمین وجود کاربر در جدول users تا ID کاربر هرگز None نشود
        bot_db_exec(
            "INSERT OR IGNORE INTO users (telegram_id, first_name) VALUES (?, ?)",
            (user_id, user_first_name)
        )
        internal_user_id = get_user_id(user_id)
        session = get_session_info(session_token)
        if not session:
            # 🔥 Auto-Provision: اگر دیتابیس پاک شده باشد یا سشن منقضی شده باشد، هاب را بلافاصله ایجاد می‌کند
            bot_db_exec(
                "INSERT OR REPLACE INTO sessions (token, admin_id, status) VALUES (?, ?, 'active')", 
                (session_token, internal_user_id)
            )
            session = get_session_info(session_token)
            return session, True, internal_user_id
            
        is_new_admin = False
        
        # Scenario 1: Hub has no admin yet -> Current user becomes admin
        # (an active Hub without an owner is a public artist Hub; nobody may take that over)
        if session['admin_id'] is None and session['status'] != 'active':
            bot_db_exec(
                "UPDATE sessions SET status='active', admin_id=?, last_active_at=CURRENT_TIMESTAMP WHERE token=?", 
                (internal_user_id, session_token)
            )
            is_new_admin = True
            
        # Scenario 2: Current user is already the admin -> Just activate & bump timestamp
        elif session['admin_id'] == internal_user_id:
            bot_db_exec(
                "UPDATE sessions SET status='active', last_active_at=CURRENT_TIMESTAMP WHERE token=?", 
                (session_token,)
            )
            
        return session, is_new_admin, internal_user_id

    session, is_new_admin, internal_user_id = await asyncio.to_thread(db_ops)

    if not session:
        return None
    
    # 2. Notify the Web Player Async
    announcement = {
        "type": "session_activated",
        "session_token": session_token,
        "admin": {
            "name": user_first_name,
            "id": user_id,
            "device_display_name": session['device_name'] or f"Hub-{session_token[:4]}"
        }
    }
    
    # Fire and forget
    asyncio.create_task(notify_web_container(announcement))
    
    return is_new_admin


# ==========================================
# 🎵 TRACK PROCESSING LOGIC
# ==========================================

async def process_track_and_queue(update, context, track_meta, is_upload=False, source='bot'):
    """
    Core Processing Hub:
    1. Register track in DB.
    2. Add to Hub queue & Broadcast Sync Signal (if connected to hub).
    3. Log user download (unless it's an uploaded file).
    4. Send audio file back to the user.
    """
    user = update.effective_user
    
    # ==========================
    # Phase 1: Database Logic (Threaded)
    # ==========================
    def db_processing():
        internal_uid = get_user_id(user.id)
        
        # 1. Insert/Update Tracks Table
        try:
            sql = """
                INSERT INTO tracks (file_unique_id, file_id, title, performer, duration, file_size, thumb_id, youtube_id, bitrate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(youtube_id) DO UPDATE SET file_id=excluded.file_id
            """ if track_meta.get('youtube_id') else """
                INSERT INTO tracks (file_unique_id, file_id, title, performer, duration, file_size, thumb_id, bitrate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_unique_id) DO UPDATE SET file_id=excluded.file_id
            """
            
            args = [
                track_meta['file_unique_id'], track_meta['file_id'], 
                track_meta['title'], track_meta['performer'], 
                track_meta['duration'], track_meta['file_size'], 
                track_meta['thumb_id']
            ]
            
            if track_meta.get('youtube_id'):
                args.append(track_meta['youtube_id'])
                
            args.append(track_meta.get('bitrate', 192))
                
            bot_db_exec(sql, tuple(args))
        except Exception as e:
            logger.error(f"DB Insert Error: {e}")

        # 2. Retrieve Internal Track ID
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            key = 'youtube_id' if track_meta.get('youtube_id') else 'file_unique_id'
            val = track_meta.get('youtube_id') if track_meta.get('youtube_id') else track_meta['file_unique_id']
            res = conn.execute(f"SELECT id FROM tracks WHERE {key}=?", (val,)).fetchone()
            track_id = res[0] if res else None
            
        target_token = get_user_current_session(user.id)
        session = get_session_info(target_token) if target_token else None
        
        if track_id:
            # اگر فایل آپلودی خود کاربر نباشد، به عنوان دانلود ثبت می‌شود
            if not is_upload and user:
                from core.services.bot.database import log_user_download
                log_user_download(telegram_id=user.id, track_id=track_id, source=source, first_name=user.first_name, username=user.username)

            if target_token:
                hub_owner_id = session['admin_id'] if (session and session['admin_id']) else internal_uid
                bot_db_exec("""
                    INSERT INTO playlist_items (owner_id, track_id, added_by, session_token) 
                    VALUES (?, ?, ?, ?)
                """, (hub_owner_id, track_id, internal_uid, target_token))
            
        return internal_uid, track_id, target_token, session

    # Execute DB phase in background thread
    internal_user_id, track_id, target_token, session = await asyncio.to_thread(db_processing)

    if not track_id:
        return

    # ==========================
    # Phase 2: User Messaging & Routing
    # ==========================
    if not target_token:
        # User not connected to Hub -> just return file
        song_html = f"🎧 <b>{html.escape(track_meta['title'])}</b>\n👤 {html.escape(track_meta['performer'])}"
        hub_reply_markup = InlineKeyboardMarkup([[site_button()]])

        if track_meta.get('youtube_id'):
            # await context.bot.send_chat_action(chat_id=user.id, action=ChatAction.UPLOAD_VOICE)
            try:
                caption = song_html
                if Config.BOT_USERNAME: caption += f"\n🆔 @{Config.BOT_USERNAME}"
                await context.bot.send_audio(
                    chat_id=user.id, audio=track_meta['file_id'],
                    title=track_meta['title'], performer=track_meta['performer'],
                    caption=caption, parse_mode=ParseMode.HTML,
                    reply_markup=hub_reply_markup
                )
            except Exception: pass
            
        await context.bot.send_message(
            user.id, 
            t("track_saved"),
            parse_mode=ParseMode.HTML,
            reply_markup=hub_reply_markup
        )
        return

    if session:
        # Dispatch to Web Player via Bridge Async
        track_data = {
            'type': 'new_track',
            'title': track_meta['title'], 'performer': track_meta['performer'],
            'file_unique_id': track_meta['file_unique_id'], 'duration': track_meta['duration'],
            'added_by': user.first_name, 'session_token': target_token,
            'sync_timestamp': time.time()
        }
        asyncio.create_task(notify_web_container(track_data))
        
        # Deliver File with Hub Context
        base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
        hub_url = f"{base_url}/live/{target_token}"
        caption = (
            f"🎧 <b>{html.escape(track_meta['title'])}</b>\n👤 {html.escape(track_meta['performer'])}\n"
            f"📺 Added to <a href=\"{hub_url}\">{hub_html(session, target_token)}</a>"
        )
        
        reply_markup = InlineKeyboardMarkup([[
            button("▶️ Open Player", url=hub_url)
        ]])

        if track_meta.get('youtube_id'):
            # await context.bot.send_chat_action(chat_id=user.id, action=ChatAction.UPLOAD_VOICE)
            try:
                await context.bot.send_audio(
                    chat_id=user.id, audio=track_meta['file_id'],
                    title=track_meta['title'], performer=track_meta['performer'],
                    caption=caption, parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup
                )
            except Exception as e:
                logger.error(f"Failed to deliver audio: {e}")
        else:
            await context.bot.send_message(
                chat_id=user.id, text=caption, parse_mode=ParseMode.HTML, reply_markup=reply_markup
            )

        # Trigger broadcast async
        asyncio.create_task(handle_broadcast(context, user, track_meta['file_id'], track_meta, session))
    else:
        await context.bot.send_message(user.id, t("hub_gone"), parse_mode=ParseMode.HTML)


async def handle_broadcast(context, user, file_id, meta, session):
    """
    Broadcasts the processed track to attached public/private channels if configured.
    """
    # DB calls inside threaded function
    def fetch_bc_data():
        settings = get_settings()
        session_dict = dict(session) if session else {}
        target_channel_id = session_dict.get('linked_channel_id')
        channel_tmpl = None
        
        if target_channel_id:
            channel_tmpl = get_channel_template(target_channel_id)
        elif settings and settings['is_auto_broadcast_enabled'] and settings['auto_broadcast_channel_id']:
            target_channel_id = settings['auto_broadcast_channel_id']
            
        return settings, target_channel_id, channel_tmpl

    settings, target_channel_id, channel_tmpl = await asyncio.to_thread(fetch_bc_data)
    
    if target_channel_id:
        final_tmpl = channel_tmpl if channel_tmpl else (settings['default_caption'] if settings else "{title} - {artist}")
        base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
        d_name = (session.get('device_name') or f"Hub-{session.get('token', '')[:4]}") if session else "Lyraz Hub"
        s_token = session.get('token') if session else ""
        hub_url = f"{base_url}/live/{s_token}" if s_token else base_url
        hub_link = f"[{d_name}]({hub_url})"

        caption = final_tmpl.replace('{title}', meta['title']).replace('{artist}', meta['performer']).replace('{sender}', user.first_name)
        if '{hub}' in caption:
            caption = caption.replace('{hub}', hub_link)
        elif '{hub_link}' in caption:
            caption = caption.replace('{hub_link}', hub_link)
        elif session and 'Added to:' not in caption:
            caption += f"\n📡 Added to: {hub_link}"
        try:
            await context.bot.send_audio(chat_id=target_channel_id, audio=file_id, caption=caption, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.error(f"Channel Broadcast Failed: {e}")
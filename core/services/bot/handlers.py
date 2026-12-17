# core/services/bot/handlers.py

import asyncio
import uuid
import re
import html
import urllib.parse
import logging
import time
import sqlite3
from datetime import datetime
from telegram import Update, InlineQueryResultArticle, InputTextMessageContent, InlineKeyboardMarkup, WebAppInfo, ReplyKeyboardRemove
from telegram.error import BadRequest
from telegram.ext import ContextTypes
from telegram.constants import ParseMode

from core.config import Config
from core.services import request_log
from core.services.youtube import YouTubeService
from core.services.spotify_official import spotify_keyless 
from core.services.soundcloud import soundcloud_service 
from .database import (
    bot_db_exec, get_user_id, update_user_session, leave_user_session, get_session_info,
    get_user_current_session, get_user_session_token, get_db_connection,
    set_device_name, remove_hub, get_active_sessions, get_track_by_youtube_id,
    get_user_role, check_user_quota_status, register_referral, get_user_referral_stats
)
from .keyboards import (
    get_main_menu_keyboard, get_onboarding_keyboard, get_hub_list_keyboard, get_hub_card_keyboard,
    get_remove_hub_keyboard, get_cancel_rename_keyboard,
    get_queue_keyboard, build_search_keyboard, get_clear_confirm_keyboard
)
from .buttons import button, PRIMARY, SUCCESS
from .texts import t, hub_name, hub_html, no_hub_prompt, site_button, search_button, my_hubs_button
from .logic import (
    process_track_and_queue, 
    activate_session_and_notify,
    notify_web_container
)

logger = logging.getLogger(__name__)
yt_service = YouTubeService()

HUB_NAME_LIMIT = 40
RENAME_TIMEOUT = 300  # seconds; after that, text is a song search again

# ==========================================
# 🚀 CORE COMMANDS (V4 Live Hubs & Deep Links)
# ==========================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main Entry Point, Optimized for Zero-Latency"""
    user = update.effective_user
    args = context.args
    if not user: return
    context.user_data.pop('renaming', None)

    # تجمیع عملیات دیتابیس اولیه برای جلوگیری از فریز شدن لوپ (I/O Optimization)
    def init_db_ops():
        bot_db_exec("INSERT OR IGNORE INTO users (telegram_id, first_name, username) VALUES (?, ?, ?)", 
                   (user.id, user.first_name, user.username))
        token = get_user_current_session(user.id)
        session = get_session_info(token) if token else None
        internal_uid = get_user_id(user.id)
        return token, session, internal_uid

    current_token, session, internal_uid = await asyncio.to_thread(init_db_ops)

    # ---------------------------------------------------------
    # Scenario 1: Connect via QR Code (Hub Connection)
    # ---------------------------------------------------------
    if args and args[0].startswith('session_'):
        token = args[0].removeprefix('session_')
        
        await asyncio.to_thread(update_user_session, user.id, token)
        is_new_admin = await activate_session_and_notify(token, user.id, user.first_name, context)
        
        if is_new_admin is None:
            # Don't leave the user attached to a Hub that doesn't exist
            await asyncio.to_thread(update_user_session, user.id, current_token)
            await update.message.reply_text(
                t("bad_hub_link"),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[site_button(PRIMARY)]])
            )
            return

        session = await asyncio.to_thread(get_session_info, token)
        text = t("hub_connected", hub=hub_html(session, token))
        if session['admin_id'] != internal_uid:
            text += t("hub_connected_guest")
        elif not session['device_name']:
            text += t("hub_connected_unnamed")
        # One message: the bottom menu already has Search, Remote Control, Queue and My Hubs
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=get_main_menu_keyboard()
        )

    # ---------------------------------------------------------
    # Scenario 2: Admin User Inspection (Deep Link)
    # ---------------------------------------------------------
    elif args and args[0].startswith('view_'):
        if user.id != Config.ADMIN_TELEGRAM_ID:
             logger.warning(f"⚠️ Unauthorized access attempt by {user.id} to view user logs.")
             await update.message.reply_text("⛔️ Access Denied. Master Admin ID mismatch.")
             return

        target_telegram_id = args[0].replace('view_', '')
        
        try:
            await context.bot.send_contact(
                chat_id=user.id,
                phone_number="+00000000000",
                first_name="Intelligence Report",
                last_name=f"[ID: {target_telegram_id}]",
                vcard=f"BEGIN:VCARD\nVERSION:3.0\nN:;{target_telegram_id};;;\nFN:User {target_telegram_id}\nTEL;TYPE=cell:+00000000000\nEND:VCARD"
            )
            
            await update.message.reply_text(
                f"🔍 *Lyraz Intelligence Panel*\n\n"
                f"👤 Target ID: `{target_telegram_id}`\n\n"
                f"👉 If the contact card above doesn't open the profile, try this strict link: [View Profile](tg://user?id={target_telegram_id})",
                parse_mode=ParseMode.MARKDOWN
            )
        except Exception as e:
            logger.error(f"Failed to extract user via bot: {e}")
            await update.message.reply_text(f"❌ Error generating Intelligence Report: {e}")

    # ---------------------------------------------------------
    # Scenario 3: Referral Deep Link
    # ---------------------------------------------------------
    elif args and args[0].startswith('ref_'):
        try:
            referrer_tg_id = int(args[0].replace('ref_', ''))
            success, total_refs, became_pro, referrer_name = await asyncio.to_thread(
                register_referral, referrer_tg_id, user.id
            )
            if success:
                try:
                    ref_reward_msg = t("friend_joined", name=html.escape(user.first_name or "A friend"), count=total_refs)
                    if became_pro:
                        ref_reward_msg += t("friend_joined_pro")
                    await context.bot.send_message(chat_id=referrer_tg_id, text=ref_reward_msg, parse_mode=ParseMode.HTML)
                except Exception as e:
                    logger.warning(f"Could not notify referrer {referrer_tg_id}: {e}")

                inviter_display = referrer_name or "A friend"
                is_admin = bool(
                    current_token and session and session.get('admin_id') == internal_uid
                )
                welcome_msg = t(
                    "welcome_invited",
                    name=html.escape(user.first_name or "there"), inviter=html.escape(inviter_display)
                )
                await update.message.reply_text(
                    welcome_msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_onboarding_keyboard(current_token, is_admin=is_admin),
                    disable_web_page_preview=True,
                )
                return
        except Exception as e:
            logger.error(f"Referral processing error: {e}")

    # ---------------------------------------------------------
    # Scenario 4: Normal Start (Welcome Message)
    # ---------------------------------------------------------
    # (also for invite links that don't count, e.g. from someone who already uses the bot)
    if not args or not args[0].startswith(('session_', 'view_')):
        is_admin = False
        if current_token and session:
            is_admin = (session['admin_id'] == internal_uid)
            welcome_msg = t("welcome_hub", hub=hub_html(session, current_token))
        else:
            current_token = None  # e.g. the Hub was deleted
            welcome_msg = t("welcome", name=html.escape(user.first_name or "there"))

        # One short message + a couple of inline actions (no second "Quick Actions" blast).
        await update.message.reply_text(
            welcome_msg,
            parse_mode=ParseMode.HTML,
            reply_markup=get_onboarding_keyboard(current_token, is_admin=is_admin),
            disable_web_page_preview=True,
        )

# ==========================================
# 📡 LINK PARSERS & DISPATCHERS
# ==========================================

async def check_quota_and_channel_membership(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    بررسی سهمیه دانلود کاربر طبق استراتژی رشد لایراز (docs/growth_and_quota_strategy.md).
    اگر سهمیه تمام شده باشد و عضو کانال نباشد، پیام ترغیب به عضویت نمایش داده می‌شود.
    """
    user = update.effective_user
    if not user: return True

    allowed, current_count, max_quota, role = await asyncio.to_thread(check_user_quota_status, user.id)
    if allowed:
        return True

    # اگر سهمیه پایه تمام شده و کانال اجباری تعریف شده باشد
    if Config.MANDATORY_CHANNELS:
        is_member = True
        for ch in Config.MANDATORY_CHANNELS:
            try:
                member = await context.bot.get_chat_member(chat_id=ch, user_id=user.id)
                if member.status in ['left', 'kicked', 'restricted']:
                    is_member = False
                    break
            except Exception as e:
                logger.warning(f"Failed to check membership for {ch}: {e}")
                is_member = True
                break

        if is_member:
            return True

        # کاربر عضو نیست -> ارسال پیام ترغیب محترمانه
        channel_name = Config.MANDATORY_CHANNELS[0]
        channel_clean = channel_name.lstrip('@')
        channel_url = f"https://t.me/{channel_clean}"

        quota_msg = t("quota", count=current_count, limit=max_quota)

        buttons = [
            [button("🦊 Join the channel", PRIMARY, url=channel_url)],
            [button("✅ I've joined", SUCCESS, callback_data="verify_channel_membership")]
        ]

        if update.message:
            await update.message.reply_text(quota_msg, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))
        return False

    return True

async def start_youtube_playlist_download(update: Update, context: ContextTypes.DEFAULT_TYPE, playlist_url_or_id: str, status_msg):
    """دانلود خودکار و دسته‌ای پلی‌لیست‌های یوتیوب با استفاده از ماژول چندرشته‌ای"""
    if not await check_quota_and_channel_membership(update, context):
        return

    pl_data = await asyncio.to_thread(yt_service.get_playlist_info, playlist_url_or_id, max_tracks=50)
    
    if pl_data.get('status') == 'error':
        logger.warning(f"YouTube playlist failed: {pl_data.get('message')}")
        await status_msg.edit_text(t("link_failed"))
        return

    tracks = pl_data.get('tracks', [])
    playlist_name = pl_data.get('name', 'YouTube Playlist')
    cover_url = pl_data.get('cover')

    if not tracks:
        await status_msg.edit_text(t("playlist_empty"))
        return

    user = update.effective_user
    chat = update.effective_chat

    await status_msg.edit_text(
        t("getting_playlist", name=html.escape(playlist_name or "Playlist"), count=len(tracks)),
        parse_mode=ParseMode.HTML
    )

    from core.tasks import download_playlist_batch
    
    def fetch_meta_sync():
        return get_user_current_session(user.id), get_user_role(user.id)
        
    current_token, role = await asyncio.to_thread(fetch_meta_sync)
    from core.services.bot.database import get_user_referral_stats
    ref_count, _, _ = await asyncio.to_thread(get_user_referral_stats, user.id)
    playlist_prio = 90 if (role == 'admin' or ref_count >= 3) else 45

    download_playlist_batch(
        tracks=tracks,
        playlist_name=playlist_name,
        cover_url=cover_url,
        user_id=user.id,
        user_first_name=user.first_name,
        session_token=current_token,
        chat_id=chat.id,
        message_id=status_msg.message_id,
        quality=Config.AUDIO_QUALITY,
        priority=playlist_prio
    )

async def handle_youtube_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    if not await check_quota_and_channel_membership(update, context):
        return

    # ۱. بررسی اینکه آیا لینک ارسالی یک پلی‌لیست یوتیوب است
    is_pure_playlist = ('/playlist' in url) or ('list=' in url and 'v=' not in url and 'youtu.be/' not in url)
    pl_match = re.search(r'[?&]list=([a-zA-Z0-9_-]+)', url)

    if is_pure_playlist and pl_match:
        playlist_id = pl_match.group(1)
        status_msg = await update.message.reply_text(t("opening_playlist"))
        await start_youtube_playlist_download(update, context, playlist_id, status_msg)
        return

    # ۲. استخراج شناسه ویدیو برای تک‌ترک
    match = re.search(r'(?:v=|/)([0-9A-Za-z_-]{11})', url)
    if not match:
        if pl_match:
            playlist_id = pl_match.group(1)
            status_msg = await update.message.reply_text(t("opening_playlist"))
            await start_youtube_playlist_download(update, context, playlist_id, status_msg)
            return
        await update.message.reply_text(t("link_failed"))
        return
        
    vid = match.group(1)
    status_msg = await update.message.reply_text(t("getting_song"))
    
    try:
        # دریافت مستقیم اطلاعات ترک به جای سرچ اشتباه روی هش ویدیو
        info = await asyncio.to_thread(yt_service.get_video_info, vid)
        title = info.get('title', 'YouTube Track')
        artist = info.get('artist', 'Unknown Artist')
    except:
        title, artist = "YouTube Track", "Unknown Artist"
    request_log.wanted(title, artist)

    # ⚡️ Fast-Track: vault, then @MusicsHuntersbot cloud leech (avoids yt-dlp bot checks)
    from core.services.telegram_leech_service import telegram_leech_service
    existing, match_type = telegram_leech_service.find_existing_in_vault(
        youtube_id=vid, title=title, artist=artist
    )
    if existing and (existing.get('file_id') or existing.get('storage_message_id')):
        logger.info(f"⚡️ [Fast-Track] Instant vault delivery for YouTube '{title}' via {match_type}")
        delivered = await deliver_instant_cached_track(update, context, existing, status_msg)
        if delivered:
            return

    userbot_status = telegram_leech_service.get_status()
    if userbot_status.get('is_connected') and not telegram_leech_service.leech_already_exhausted(url):
        try:
            await status_msg.edit_text(
                t("getting", title=html.escape(title or "the song")),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        leech_ok, leech_data, leech_reason = await telegram_leech_service.ingest_and_register_track(
            url, title=title, artist=artist, youtube_id=vid
        )
        if leech_ok and leech_data.get('file_id'):
            delivered = await deliver_instant_cached_track(update, context, leech_data, status_msg)
            if delivered:
                return
        logger.info(f"YouTube cloud leech skipped/failed ({leech_reason}), falling back to yt-dlp...")

    await dispatch_to_huey(update, context, vid, title, artist, status_msg)

    # ۳. اگر ویدیو عضوی از یک پلی‌لیست بود، دکمه دانلود اختیاری کل پلی‌لیست ارسال شود
    if pl_match:
        playlist_id = pl_match.group(1)
        keyboard = InlineKeyboardMarkup([
            [button("🗂 Get the whole playlist", PRIMARY, callback_data=f"dl_yt_pl:{playlist_id}")]
        ])
        await update.message.reply_text(
            t("part_of_playlist"),
            reply_markup=keyboard
        )


async def handle_spotify_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    if not await check_quota_and_channel_membership(update, context):
        return

    status_msg = await update.message.reply_text(t("opening_link"))
    
    # پردازش شبکه اسپاتیفای در پس‌زمینه
    sp_data = await asyncio.to_thread(spotify_keyless.parse_link, url)
    
    if sp_data.get('status') == 'error':
        logger.warning(f"Spotify link failed: {sp_data.get('message')}")
        request_log.step(f"spotify link failed: {sp_data.get('message')}")
        request_log.finish("failed")
        await status_msg.edit_text(t("link_failed"))
        return

    # --- Case 1: Single Track ---
    if sp_data['type'] == 'track':
        title = sp_data['title']
        artist = sp_data['artist']
        sp_id = sp_data.get('id')
        cover_url = sp_data.get('cover')
        duration = sp_data.get('duration')
        request_log.wanted(title, artist, duration)

        # ⚡️ Fast-Track 1: Instant Database Vault Check (<300ms Delivery)
        from core.services.telegram_leech_service import telegram_leech_service
        existing, match_type = telegram_leech_service.find_existing_in_vault(
            spotify_id=sp_id, title=title, artist=artist, duration=duration
        )
        if existing and (existing.get('file_id') or existing.get('storage_message_id')):
            logger.info(f"⚡️ [Fast-Track] Instant vault delivery for Spotify track '{title}' via {match_type}")
            delivered = await deliver_instant_cached_track(update, context, existing, status_msg)
            if delivered:
                return

        # ⚡️ Fast-Track 2: Direct High-Speed Telegram Cloud Leech (320kbps Original)
        userbot_status = telegram_leech_service.get_status()
        if userbot_status.get('is_connected'):
            await status_msg.edit_text(t("getting", title=html.escape(title or "the song")), parse_mode=ParseMode.HTML)
            leech_ok, leech_data, leech_reason = await telegram_leech_service.ingest_and_register_track(
                url, title=title, artist=artist, duration=duration
            )
            if leech_ok and leech_data.get('file_id'):
                delivered = await deliver_instant_cached_track(update, context, leech_data, status_msg)
                if delivered:
                    return
            logger.info(f"Cloud leech skipped/failed ({leech_reason}), falling back to YouTube matching...")

        # 🔄 Fallback: YouTube Search and Huey queue
        from telegram.constants import ChatAction
        try: await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
        except Exception: pass
        vid = await asyncio.to_thread(yt_service.find_best_match, sp_data['search_query'], title, artist, duration)
        if not vid:
            request_log.finish("failed")
            await status_msg.edit_text(t("song_not_found"))
            return

        await dispatch_to_huey(update, context, vid, title, artist, status_msg, cover_url=cover_url, duration=duration, spotify_url=url)

    # --- Case 2: Playlist or Album (V4.5 Batch Process) ---
    elif sp_data['type'] in ['playlist', 'album']:
        tracks = sp_data['tracks']
        playlist_name = sp_data.get('name', 'Spotify Collection')
        cover_url = sp_data.get('cover')
        
        await status_msg.edit_text(
            t("getting_playlist", name=html.escape(playlist_name or "Playlist"), count=len(tracks)),
            parse_mode=ParseMode.HTML
        )
        
        from core.tasks import download_playlist_batch
        
        def fetch_meta_sync():
            return get_user_current_session(update.effective_user.id), get_user_role(update.effective_user.id)
            
        current_token, role = await asyncio.to_thread(fetch_meta_sync)
        from core.services.bot.database import get_user_referral_stats
        ref_count, _, _ = await asyncio.to_thread(get_user_referral_stats, update.effective_user.id)
        playlist_prio = 90 if (role == 'admin' or ref_count >= 3) else 45
        
        download_playlist_batch(
            tracks=tracks,
            playlist_name=playlist_name,
            cover_url=cover_url,
            user_id=update.effective_user.id,
            user_first_name=update.effective_user.first_name,
            session_token=current_token,
            chat_id=update.effective_chat.id,
            message_id=status_msg.message_id,
            quality=Config.AUDIO_QUALITY,
            priority=playlist_prio
        )


async def handle_soundcloud_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    """پردازش هوشمند و استخراج مستقیم آهنگ‌ها و مجموعه‌های ساندکلاد"""
    if not await check_quota_and_channel_membership(update, context):
        return

    status_msg = await update.message.reply_text(t("opening_link"))
    
    # واکشی متادیتا با سرویس ساندکلاد
    sc_data = await asyncio.to_thread(soundcloud_service.extract_info, url)
    
    if sc_data.get('status') == 'error':
        logger.warning(f"SoundCloud link failed: {sc_data.get('message')}")
        request_log.step(f"soundcloud link failed: {sc_data.get('message')}")
        request_log.finish("failed")
        await status_msg.edit_text(t("link_failed"))
        return

    # --- Case 1: Single Track ---
    if sc_data.get('type') == 'track':
        title = sc_data['title']
        artist = sc_data['artist']
        cover_url = sc_data.get('cover')
        duration = sc_data.get('duration')
        vid = sc_data['id']
        request_log.wanted(title, artist, duration)

        await dispatch_to_huey(update, context, vid, title, artist, status_msg, cover_url=cover_url, duration=duration)

    # --- Case 2: Playlist / Set ---
    elif sc_data.get('type') == 'playlist':
        tracks = sc_data.get('tracks', [])
        set_name = sc_data.get('title', 'SoundCloud Collection')
        cover_url = sc_data.get('cover')

        if not tracks:
            await status_msg.edit_text(t("playlist_empty"))
            return

        await status_msg.edit_text(
            t("getting_playlist", name=html.escape(set_name or "Playlist"), count=len(tracks)),
            parse_mode=ParseMode.HTML
        )

        from core.tasks import download_playlist_batch
        
        def fetch_meta_sync():
            return get_user_current_session(update.effective_user.id), get_user_role(update.effective_user.id)
            
        current_token, role = await asyncio.to_thread(fetch_meta_sync)
        from core.services.bot.database import get_user_referral_stats
        ref_count, _, _ = await asyncio.to_thread(get_user_referral_stats, update.effective_user.id)
        playlist_prio = 90 if (role == 'admin' or ref_count >= 3) else 45

        download_playlist_batch(
            tracks=tracks,
            playlist_name=set_name,
            cover_url=cover_url,
            user_id=update.effective_user.id,
            user_first_name=update.effective_user.first_name,
            session_token=current_token,
            chat_id=update.effective_chat.id,
            message_id=status_msg.message_id,
            quality=Config.AUDIO_QUALITY,
            priority=playlist_prio
        )


async def deliver_instant_cached_track(update: Update, context: ContextTypes.DEFAULT_TYPE, cached_track, status_msg=None, session_token=None):
    """
    ⚡️ Zero-Queue Instant Delivery Engine (<300ms)
    Sends cached audio directly to the user without hitting Huey worker queue.
    Performs background accounting (log_user_download, playlist sync) asynchronously.
    """
    if cached_track and not isinstance(cached_track, dict):
        cached_track = dict(cached_track)
    user = update.effective_user
    chat_id = update.effective_chat.id
    from core.tasks import deliver_audio_safe
    from telegram.constants import ChatAction

    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
    except Exception:
        pass

    if not session_token and user:
        session_token = await asyncio.to_thread(get_user_current_session, user.id)

    reply_markup = None
    d_name = "Hub"
    hub_url = ""
    hub_admin_id = None
    if session_token:
        with sqlite3.connect(Config.DATABASE_URI) as conn:
            conn.row_factory = sqlite3.Row
            res = conn.execute("SELECT device_name, admin_id FROM sessions WHERE token=?", (session_token,)).fetchone()
            d_name = res['device_name'] if res and res['device_name'] else f"Hub-{session_token[:4]}"
            hub_admin_id = res['admin_id'] if res else None

        base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
        hub_url = f"{base_url}/live/{session_token}"
        reply_markup = InlineKeyboardMarkup([[button("▶️ Open Player", url=hub_url)]])

    final_title = cached_track.get('title') or "Unknown Track"
    final_artist = cached_track.get('performer') or "Unknown Artist"
    hub_link = f"[{d_name}]({hub_url})" if session_token else ""
    user_caption = f"🎧 *{final_title}*\n👤 {final_artist}" + (f"\n📺 Added to {hub_link}" if session_token else "")

    delivery_res = await deliver_audio_safe(
        local_bot=context.bot,
        chat_id=chat_id,
        track_row=cached_track,
        title=final_title,
        artist=final_artist,
        user_caption=user_caption,
        reply_markup=reply_markup
    )

    if delivery_res:
        request_log.step("sent from vault")
        request_log.finish("sent", cached_track)
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass

        # Asynchronous non-blocking post-delivery accounting
        async def _bg_accounting():
            try:
                track_db_id = cached_track.get('id')
                if not track_db_id and cached_track.get('youtube_id'):
                    with sqlite3.connect(Config.DATABASE_URI) as conn:
                        row = conn.execute("SELECT id FROM tracks WHERE youtube_id = ?", (cached_track['youtube_id'],)).fetchone()
                        if row: track_db_id = row[0]

                if track_db_id and user and user.id != 0:
                    from core.services.bot.database import log_user_download
                    log_user_download(telegram_id=user.id, track_id=track_db_id, source='bot_instant', first_name=user.first_name)

                if session_token and track_db_id:
                    internal_user_id = get_user_id(user.id)
                    safe_owner_id = hub_admin_id if hub_admin_id else internal_user_id
                    bot_db_exec(
                        "INSERT INTO playlist_items (owner_id, track_id, added_by, session_token) VALUES (?, ?, ?, ?)",
                        (safe_owner_id, track_db_id, internal_user_id, session_token)
                    )
                    from core.tasks import notify_web_bridge
                    notify_web_bridge({
                        'type': 'new_track',
                        'title': final_title,
                        'performer': final_artist,
                        'file_unique_id': cached_track.get('file_unique_id'),
                        'duration': cached_track.get('duration'),
                        'added_by': user.first_name if user else "User",
                        'session_token': session_token,
                        'sync_timestamp': time.time()
                    })
            except Exception as bg_err:
                logger.warning(f"Background accounting error in deliver_instant_cached_track: {bg_err}")

        asyncio.create_task(_bg_accounting())
        return True

    return False


async def dispatch_to_huey(update: Update, context: ContextTypes.DEFAULT_TYPE, vid, title, artist, status_msg, cover_url=None, duration=None, spotify_url=None):
    from core.tasks import download_and_process_track
    user = update.effective_user
    
    def fetch_dispatch_meta():
        c_token = get_user_current_session(user.id)
        c_track = get_track_by_youtube_id(vid)
        if not c_track:
            from core.services.telegram_leech_service import telegram_leech_service
            c_track, _ = telegram_leech_service.find_existing_in_vault(
                youtube_id=vid, title=title, artist=artist, duration=duration
            )
        if c_track and not isinstance(c_track, dict):
            c_track = dict(c_track)
        u_role = get_user_role(user.id)
        return c_token, c_track, u_role

    current_token, cached, role = await asyncio.to_thread(fetch_dispatch_meta)

    # ⚡️ Fast-Track: Instant sub-second delivery for cached tracks (Bypasses Huey queue completely)
    if cached and (cached.get('file_id') or cached.get('storage_message_id')):
        delivered = await deliver_instant_cached_track(update, context, cached, status_msg, current_token)
        if delivered:
            return

    # Dynamic Smart Priority System & Unified Quality
    # محاسبه اولویت صف بر اساس وفاداری، دعوت‌ها و نقش کاربر
    from core.services.bot.database import get_user_referral_stats
    ref_count, _, _ = await asyncio.to_thread(get_user_referral_stats, user.id)

    if role == 'admin':
        user_prio = 100
    elif role == 'pro' or ref_count >= 3:
        user_prio = 80
    else:
        user_prio = 40

    try:
        await status_msg.edit_text(t("getting", title=html.escape(title or "the song")), parse_mode=ParseMode.HTML)
    except Exception:
        pass
    
    download_and_process_track(
        video_id=vid, title=title, artist=artist, 
        user_id=user.id, user_first_name=user.first_name, 
        session_token=current_token, chat_id=update.effective_chat.id, message_id=status_msg.message_id,
        quality=Config.AUDIO_QUALITY,
        cover_url=cover_url,
        duration=duration,
        priority=user_prio,
        spotify_url=spotify_url,
        request_id=request_log.current()
    )

async def show_referral_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    کارت معرفی و سیستم دعوت دوستان (Viral Referral Dashboard).
    نمایش لینک اختصاصی، آمار دعوت‌ها و دکمه اشتراک‌گذاری مستقیم در چت‌های تلگرام.
    """
    user = update.effective_user
    if not user: return
    
    count, quota, role = await asyncio.to_thread(get_user_referral_stats, user.id)
    bot_username = Config.BOT_USERNAME
    invite_link = f"https://t.me/{bot_username}?start=ref_{user.id}"
    share_text = f"🎵 Get any song on Telegram with Lyraz, lyrics included."
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(invite_link)}&text={urllib.parse.quote(share_text)}"
    
    plan = "👑 PRO, unlimited" if role in ['admin', 'pro'] else f"{quota} downloads a day"
    card_text = t("invite", count=count, plan=plan, link=invite_link)

    buttons = [
        [button("🚀 Share with friends", PRIMARY, url=share_url)]
    ]
    
    await update.message.reply_text(
        card_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
        disable_web_page_preview=True
    )

async def render_queue_info(user_id, token):
    """Fetches queue tracks and builds bulletproof formatted HTML message and interactive inline controls."""
    def get_data():
        internal_uid = get_user_id(user_id)
        session = get_session_info(token)
        is_admin = (session['admin_id'] == internal_uid) if session else False
        d_name = (session['device_name'] or f"Hub-{token[:4]}") if session else f"Hub-{token[:4]}"
        is_playing = (session['play_status'] == 'playing') if session and session.get('play_status') else False
        
        conn = get_db_connection()
        if not conn:
            return [], is_admin, d_name, is_playing
        try:
            rows = conn.execute("""
                SELECT pi.id as item_id, t.title, t.performer, pi.is_played 
                FROM playlist_items pi
                JOIN tracks t ON pi.track_id = t.id
                WHERE pi.session_token = ?
                ORDER BY pi.id ASC
            """, (token,)).fetchall()
            return [dict(r) for r in rows], is_admin, d_name, is_playing
        except Exception as e:
            logger.error(f"Error fetching queue items from DB: {e}")
            return [], is_admin, d_name, is_playing

    items, is_admin, d_name, is_playing = await asyncio.to_thread(get_data)

    def safe_text(val, fallback="Unknown"):
        if not val:
            return fallback
        return html.escape(str(val))

    safe_hub = safe_text(d_name, f"Hub-{token[:4]}")
    active_items = [it for it in items if not it.get('is_played')]
    played_items = [it for it in items if it.get('is_played')]
    has_active = len(active_items) > 0

    if not items:
        text = (
            f"📋 <b>Queue: {safe_hub}</b>\n\n"
            f"It's empty. Send a song name or link to start playing."
        )
        markup = get_queue_keyboard(token, is_admin=is_admin, total_items=0, has_active=False, is_playing=is_playing)
        return text, markup

    text = f"📋 <b>Queue: {safe_hub}</b>\n\n"

    if active_items:
        current = active_items[0]
        cur_title = safe_text(current.get('title'), 'Unknown Track')
        cur_artist = safe_text(current.get('performer'), 'Unknown Artist')
        text += f"▶️ <b>Now playing</b>\n   🎵 <b>{cur_title}</b> — <i>{cur_artist}</i>\n\n"
        
        upcoming = active_items[1:10]
        if upcoming:
            text += "⏳ <b>Up next</b>\n"
            for i, it in enumerate(upcoming, 1):
                t_title = safe_text(it.get('title'), 'Unknown Track')
                t_artist = safe_text(it.get('performer'), 'Unknown Artist')
                text += f"   {i}. <b>{t_title}</b> — <i>{t_artist}</i>\n"
            if len(active_items) > 10:
                text += f"\n<i>... and {len(active_items) - 10} more in queue</i>\n"
    else:
        text += "⏹ All songs have finished playing.\n\n"

    if played_items:
        recent_played = played_items[-5:]
        text += "📜 <b>Recently played</b>\n"
        for i, it in enumerate(recent_played, 1):
            p_title = safe_text(it.get('title'), 'Unknown Track')
            p_artist = safe_text(it.get('performer'), 'Unknown Artist')
            text += f"   ✔️ <s>{p_title}</s> — <i>{p_artist}</i>\n"
        if len(played_items) > 5:
            text += f"   <i>(+ {len(played_items) - 5} earlier tracks)</i>\n"

    if not active_items:
        text += "\nSend another song to keep going."

    markup = get_queue_keyboard(token, is_admin=is_admin, total_items=len(items), has_active=has_active, is_playing=is_playing)
    return text, markup

async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Restores the bottom reply keyboard immediately"""
    await update.message.reply_text(
        t("menu"),
        reply_markup=get_main_menu_keyboard()
    )

async def close_menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Removes the reply keyboard completely"""
    await update.message.reply_text(
        t("menu_hidden"),
        reply_markup=ReplyKeyboardRemove()
    )

async def send_no_hub_prompt(update: Update):
    """One helpful answer for every Hub feature opened without an active Hub"""
    user = update.effective_user

    def owns_hubs():
        internal_uid = get_user_id(user.id)
        return bool(internal_uid and get_active_sessions(internal_uid))

    text, markup = no_hub_prompt(owns_hubs=await asyncio.to_thread(owns_hubs))
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
    )

async def handle_queue_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for /queue command"""
    user = update.effective_user
    if not user: return
    context.user_data.pop('renaming', None)
    token = await asyncio.to_thread(get_user_session_token, user.id)
    if not token:
        await send_no_hub_prompt(update)
        return
    q_text, q_markup = await render_queue_info(user.id, token)
    try:
        await update.message.reply_text(q_text, parse_mode=ParseMode.HTML, reply_markup=q_markup)
    except Exception as e:
        logger.warning(f"Failed to send queue message with HTML: {e}")
        plain = re.sub(r'<[^>]+>', '', q_text)
        await update.message.reply_text(plain, reply_markup=q_markup)

async def leave_hub_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for /leave, /leave_hub, and /disconnect commands"""
    user = update.effective_user
    if not user: return
    current_token = await asyncio.to_thread(get_user_current_session, user.id)
    if not current_token:
        await send_no_hub_prompt(update)
        return
    session = await asyncio.to_thread(get_session_info, current_token)
    await asyncio.to_thread(leave_user_session, user.id)
    await update.message.reply_text(
        t("left_hub", name=hub_html(session, current_token)),
        parse_mode=ParseMode.HTML,
        reply_markup=get_main_menu_keyboard()
    )

# ==========================================
# 💬 TEXT & NAVIGATION HANDLER
# ==========================================

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not update.message or not update.message.text: 
        return
    text = update.message.text.strip()
    # Any next message ends a pending rename; only plain text (no menu button, no link) becomes the name
    renaming = context.user_data.pop('renaming', None)
    
    if text.lower() in ["بستن منو", "بستن کیبورد", "close menu", "hide menu", "close", "hide", "/close", "/hide"]:
        await close_menu_cmd(update, context)
        return

    if text in ["📺 My Devices", "📱 My Devices", "📺 My Hubs", "📺 Devices"]: 
        await list_devices(update, context)
        return
        
    if text in ["📖 Setup Guide", "❓ Help", "📖 Guide"]: 
        await update.message.reply_text(
            t("guide"),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[site_button(PRIMARY)], [search_button()]]),
            disable_web_page_preview=True
        )
        return

    if text in ["🔍 Search Music", "🔍 Search"]:
        await update.message.reply_text(
            t("search_help"),
            reply_markup=InlineKeyboardMarkup([[search_button(PRIMARY)]])
        )
        return
        
    if text in ["📥 Download Link", "📥 Download"]:
        await update.message.reply_text(t("send_link"), parse_mode=ParseMode.HTML)
        return

    if text in ["🎁 Invite Friends", "🎁 Invite", "🎁 Referral"]:
        await show_referral_info(update, context)
        return

    if text in ["🎛 Remote Control", "🎛 Remote"]:
        token = await asyncio.to_thread(get_user_session_token, user.id)
        if not token:
            await send_no_hub_prompt(update)
            return
        base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
        remote_url = f"{base_url}/remote/{token}"
        remote_args = {"web_app": WebAppInfo(url=remote_url)} if remote_url.startswith('https') else {"url": remote_url}
        remote_btn = button("🎛 Open Remote Control", PRIMARY, **remote_args)
        session = await asyncio.to_thread(get_session_info, token)
        await update.message.reply_text(
            t("remote", hub=hub_html(session, token)),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[remote_btn]])
        )
        return

    if text in ["📋 Queue", "📋 Playlist", "/queue"] or text.lower().strip() == "queue":
        token = await asyncio.to_thread(get_user_session_token, user.id)
        if not token:
            await send_no_hub_prompt(update)
            return
        q_text, q_markup = await render_queue_info(user.id, token)
        try:
            await update.message.reply_text(q_text, parse_mode=ParseMode.HTML, reply_markup=q_markup)
        except Exception as e:
            logger.warning(f"Failed to send queue message with HTML: {e}")
            plain = re.sub(r'<[^>]+>', '', q_text)
            await update.message.reply_text(plain, reply_markup=q_markup)
        return

    # From here on the message is a link, a search or a complaint: keep it, so a wrong song can be traced.
    request_log.start(user.id, text)

    # --- Smart Link Detection ---
    if re.match(r'(https?://)?(www\.)?(youtube\.com|youtu\.be|music\.youtube\.com)/.+', text):
        await handle_youtube_link(update, context, text)
        return
        
    if re.match(r'(https?://)?(open\.spotify\.com)/.+', text):
        await handle_spotify_link(update, context, text)
        return

    if re.match(r'(https?://)?((www\.|m\.|on\.)?soundcloud\.com)/.+', text, re.IGNORECASE):
        await handle_soundcloud_link(update, context, text)
        return

    if renaming and time.time() - renaming['at'] < RENAME_TIMEOUT:
        await save_hub_name(update, context, renaming['token'], text)
        return

    # --- Interactive Search Results with Pagination (Reddit UX Best Practice) ---
    status_msg = await update.message.reply_text(t("searching", query=html.escape(text)), parse_mode=ParseMode.HTML)
    try:
        results = await asyncio.to_thread(yt_service.search, text)
        if not results:
            request_log.finish("failed")
            await status_msg.edit_text(t("search_empty"))
            return

        # Store in user session cache for pagination
        context.user_data['search_cache'] = {
            'query': text,
            'results': results
        }
        request_log.step(f"search results: {len(results)}")
        request_log.finish("search")

        has_hub = bool(await asyncio.to_thread(get_user_current_session, user.id))
        msg_text, markup = build_search_keyboard(results, text, has_hub, page=0, page_size=4)
        await status_msg.edit_text(
            msg_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup
        )
    except Exception as e:
        logger.error(f"Text Search Error: {e}")
        request_log.step(f"search error: {str(e)[:150]}")
        request_log.finish("failed")
        await status_msg.edit_text(t("search_error"))

# ==========================================
# 🎵 OTHER HANDLERS
# ==========================================

async def load_hubs(user):
    """(Hubs of the user plus the one they joined as a guest, token of the active Hub)"""
    def fetch():
        internal_uid = get_user_id(user.id)
        current_token = get_user_current_session(user.id)
        hubs = [dict(s) for s in get_active_sessions(internal_uid)]
        if current_token and all(h['token'] != current_token for h in hubs):
            joined = get_session_info(current_token)
            if joined:
                hubs.insert(0, {**dict(joined), 'is_guest_entry': joined['admin_id'] != internal_uid})
            else:
                current_token = None
        hubs.sort(key=lambda h: h['token'] != current_token)  # active first, then most recent
        return hubs, current_token
    return await asyncio.to_thread(fetch)

async def render_hub_list(user, page=0):
    """(text, keyboard) of the one-message Hub list"""
    hubs, current_token = await load_hubs(user)
    if not hubs:
        return no_hub_prompt()
    active = next((h for h in hubs if h['token'] == current_token), None)
    status = t("hub_list_active", hub=hub_html(active, current_token)) if active else t("hub_list_inactive")
    return t("hub_list", status=status + "\n"), get_hub_list_keyboard(hubs, current_token, page)

async def render_hub_card(user, token):
    """(text, keyboard) of a single Hub, or None when it no longer exists"""
    def fetch():
        return get_session_info(token), get_user_id(user.id), get_user_current_session(user.id)
    session, internal_uid, current_token = await asyncio.to_thread(fetch)
    if not session or session['status'] == 'removed':
        return None
    is_admin = session['admin_id'] == internal_uid
    is_current = token == current_token
    text = t("hub_card_active" if is_current else "hub_card_inactive", hub=hub_html(session, token))
    if not is_admin:
        text += t("hub_card_guest")
    try:
        last_used = datetime.strptime(str(session['last_active_at'])[:10], "%Y-%m-%d")
        text += t("hub_card_last_used", date=f"{last_used.day} {last_used:%b %Y}")
    except ValueError:
        pass
    return text, get_hub_card_keyboard(token, is_current, is_admin=is_admin)

async def edit_html(query, text, markup):
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise

async def show_hub_card(query, user, token):
    """Show one Hub inside the tapped message; fall back to the list when it's gone"""
    await edit_html(query, *(await render_hub_card(user, token) or await render_hub_list(user)))

async def save_hub_name(update, context, token, text):
    name = " ".join(text.split())
    if len(name) > HUB_NAME_LIMIT:
        context.user_data['renaming'] = {'token': token, 'at': time.time()}
        await update.message.reply_text(
            t("rename_too_long", limit=HUB_NAME_LIMIT), reply_markup=get_cancel_rename_keyboard(token)
        )
        return
    await asyncio.to_thread(set_device_name, token, name)
    await update.message.reply_text(
        t("renamed", hub=html.escape(name)),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[my_hubs_button()]])
    )

async def list_devices(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop('renaming', None)
    text, markup = await render_hub_list(update.effective_user)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
    )

async def show_queue_in_place(query, user_id, token):
    """Re-render the queue inside the message whose button was tapped"""
    q_text, q_markup = await render_queue_info(user_id, token)
    try:
        await query.edit_message_text(q_text, parse_mode=ParseMode.HTML, reply_markup=q_markup)
    except Exception as e:
        if "not modified" in str(e).lower():
            return  # Nothing changed; the plain-text retry below would only strip the formatting
        plain = re.sub(r'<[^>]+>', '', q_text)
        try:
            await query.edit_message_text(plain, reply_markup=q_markup)
        except Exception: pass

# These answer the tap themselves with a toast or alert. Telegram only shows the first
# answer to a tap, so answering them early would hide that message.
SELF_ANSWERING_CALLBACKS = (
    "verify_channel_membership", "dl_yt_pl:", "noop", "sp_", "q_skip_", "q_refresh_",
    "q_clearyes_", "q_toggle_", "leave_", "select_", "hubrmyes_"
)

async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    if not data.startswith(SELF_ANSWERING_CALLBACKS):
        await query.answer()
    user = query.from_user
    
    context.user_data.pop('renaming', None)  # any other tap cancels a pending rename

    if data == "verify_channel_membership":
        is_member = True
        for ch in Config.MANDATORY_CHANNELS:
            try:
                member = await context.bot.get_chat_member(chat_id=ch, user_id=user.id)
                if member.status in ['left', 'kicked', 'restricted']:
                    is_member = False
                    break
            except Exception:
                is_member = True
                break

        if is_member:
            await query.answer("✅ Thanks for joining!")
            await query.edit_message_text(
                t("quota_verified"),
                parse_mode=ParseMode.HTML
            )
        else:
            await query.answer("You haven't joined yet. Join the channel first, then tap this again.", show_alert=True)
        return

    elif data == "open_my_hubs":
        await edit_html(query, *await render_hub_list(user))

    elif data.startswith("hubs_"):
        await edit_html(query, *await render_hub_list(user, page=int(data.removeprefix("hubs_"))))

    elif data.startswith(("hub_", "manage_")):  # manage_: buttons of older messages
        await show_hub_card(query, user, data.split("_", 1)[1])

    elif data.startswith("select_"):
        token = data.removeprefix("select_")
        session = await asyncio.to_thread(get_session_info, token)
        if session and session['status'] != 'removed':
            await asyncio.to_thread(update_user_session, user.id, token)
            await query.answer(f"✅ Songs you send now play on {hub_name(session, token)}"[:200])
        else:
            await query.answer("This Hub no longer exists.", show_alert=True)
        await show_hub_card(query, user, token)

    elif data.startswith("rename_"):
        token = data.removeprefix("rename_")
        session, internal_uid = await asyncio.to_thread(lambda: (get_session_info(token), get_user_id(user.id)))
        if not session or session['admin_id'] != internal_uid:
            await show_hub_card(query, user, token)
            return
        context.user_data['renaming'] = {'token': token, 'at': time.time()}
        await edit_html(query, t("rename_prompt", hub=hub_html(session, token)), get_cancel_rename_keyboard(token))

    elif data.startswith("hubrm_"):
        token = data.removeprefix("hubrm_")
        session = await asyncio.to_thread(get_session_info, token)
        await edit_html(query, t("hub_remove_confirm", hub=hub_html(session, token)), get_remove_hub_keyboard(token))

    elif data.startswith("hubrmyes_"):
        token = data.removeprefix("hubrmyes_")
        def do_remove():
            if not remove_hub(token, get_user_id(user.id)):
                return False
            if get_user_current_session(user.id) == token:
                leave_user_session(user.id)
            return True
        removed = await asyncio.to_thread(do_remove)
        await query.answer("🗑 Hub removed" if removed else "Only the owner can remove this Hub.", show_alert=not removed)
        await edit_html(query, *await render_hub_list(user))

    elif data.startswith("dl_yt_pl:"):
        pl_id = data.split(":", 1)[1]
        try:
            await query.answer()
            status_msg = await query.message.reply_text(t("opening_playlist"))
            await start_youtube_playlist_download(update, context, pl_id, status_msg)
        except Exception as e:
            logger.error(f"Error starting playlist callback download: {e}")
            await query.message.reply_text(t("link_failed"))

    elif data.startswith("dl_"):
        vid = data[3:]
        try:
            await query.edit_message_text(t("getting_song"))
            # The search result already says which song this is, with its exact length.
            results = (context.user_data.get('search_cache') or {}).get('results') or []
            row = next((r for r in results if r.get('videoId') == vid), None)
            if row and row.get('title') and row.get('artists'):
                info = {'title': row['title'],
                        'artist': ', '.join(a['name'] for a in row['artists'] if a.get('name'))}
            else:
                info = await asyncio.to_thread(yt_service.get_video_info, vid)
            if info:
                length = int((row or {}).get('duration_seconds') or 0) or None
                request_log.start(user.id, f"button {vid}", info['title'], info['artist'], length)
                await dispatch_to_huey(update, context, vid, info['title'], info['artist'], query.message, duration=length)
            else:
                await query.edit_message_text(t("song_failed"))
        except Exception as e:
            logger.error(f"Callback dl_ error: {e}")
            await query.edit_message_text(t("song_failed"))

    elif data == "noop":
        await query.answer()

    elif data.startswith("sp_"):
        try:
            target_page = int(data.replace("sp_", ""))
            search_cache = context.user_data.get('search_cache')
            if not search_cache or not search_cache.get('results'):
                await query.answer("This search is too old. Send the song name again.", show_alert=True)
                return

            has_hub = bool(await asyncio.to_thread(get_user_current_session, user.id))
            msg_text, markup = build_search_keyboard(
                search_cache['results'], 
                search_cache['query'], 
                has_hub,
                page=target_page, 
                page_size=4
            )
            await query.edit_message_text(msg_text, parse_mode=ParseMode.HTML, reply_markup=markup)
            await query.answer()
        except Exception as e:
            logger.error(f"Search pagination callback error: {e}")
            await query.answer()

    elif data.startswith("q_skip_"):
        target_token = data.replace("q_skip_", "")
        def do_skip_db():
            internal_uid = get_user_id(user.id)
            session = get_session_info(target_token)
            is_admin = (session['admin_id'] == internal_uid) if session else False
            if not is_admin:
                return False
            conn = get_db_connection()
            if not conn:
                return False
            try:
                with conn:
                    row = conn.execute("SELECT id FROM playlist_items WHERE session_token = ? AND is_played = 0 ORDER BY id ASC LIMIT 1", (target_token,)).fetchone()
                    if row:
                        conn.execute("UPDATE playlist_items SET is_played = 1 WHERE id = ?", (row[0],))
                return True
            except Exception as e:
                logger.error(f"Error skipping track in DB: {e}")
                return False

        allowed = await asyncio.to_thread(do_skip_db)
        if not allowed:
            await query.answer("Only the Hub owner can skip songs.", show_alert=True)
            return

        await notify_web_container({
            'type': 'command',
            'action': 'next',
            'session_token': target_token
        })
        await query.answer("⏭ Skipped")
        await show_queue_in_place(query, user.id, target_token)

    elif data.startswith("q_refresh_"):
        target_token = data.replace("q_refresh_", "")
        await query.answer("🔄 Updated")
        await show_queue_in_place(query, user.id, target_token)

    elif data.startswith("q_clear_"):
        target_token = data.replace("q_clear_", "")
        hub = await asyncio.to_thread(get_session_info, target_token)
        await query.edit_message_text(
            t("clear_confirm", name=hub_html(hub, target_token)),
            parse_mode=ParseMode.HTML,
            reply_markup=get_clear_confirm_keyboard(target_token)
        )

    elif data.startswith("q_clearyes_"):
        target_token = data.replace("q_clearyes_", "")
        def do_clear_db():
            internal_uid = get_user_id(user.id)
            session = get_session_info(target_token)
            is_admin = (session['admin_id'] == internal_uid) if session else False
            if not is_admin:
                return False
            conn = get_db_connection()
            if not conn:
                return False
            try:
                with conn:
                    conn.execute("DELETE FROM playlist_items WHERE session_token = ?", (target_token,))
                return True
            except Exception as e:
                logger.error(f"Error clearing queue in DB: {e}")
                return False

        allowed = await asyncio.to_thread(do_clear_db)
        if not allowed:
            await query.answer("Only the Hub owner can clear the queue.", show_alert=True)
            return

        await notify_web_container({
            'type': 'command',
            'action': 'clear_queue',
            'session_token': target_token
        })
        await query.answer("🗑 Queue cleared")
        await show_queue_in_place(query, user.id, target_token)

    elif data.startswith("q_toggle_"):
        target_token = data.replace("q_toggle_", "")
        def toggle_playback_db():
            internal_uid = get_user_id(user.id)
            session = get_session_info(target_token)
            is_admin = (session['admin_id'] == internal_uid) if session else False
            if not is_admin:
                return False, None
            conn = get_db_connection()
            if not conn:
                return False, None
            try:
                cur_status = session.get('play_status', 'playing') if session else 'playing'
                new_status = 'paused' if cur_status == 'playing' else 'playing'
                with conn:
                    conn.execute("UPDATE sessions SET play_status = ?, sync_timestamp = ? WHERE token = ?", (new_status, time.time(), target_token))
                return True, new_status
            except Exception as e:
                logger.error(f"Error toggling playback in DB: {e}")
                return False, None

        allowed, new_status = await asyncio.to_thread(toggle_playback_db)
        if not allowed or not new_status:
            await query.answer("Only the Hub owner can pause or play.", show_alert=True)
            return

        cmd_action = 'pause' if new_status == 'paused' else 'play'
        await notify_web_container({
            'type': 'command',
            'action': cmd_action,
            'session_token': target_token,
            'server_now': time.time()
        })
        msg_toast = "⏸ Paused" if new_status == 'paused' else "▶️ Playing"
        await query.answer(msg_toast)
        await show_queue_in_place(query, user.id, target_token)

    elif data.startswith("leave_"):
        target_token = data.replace("leave_", "")
        left = await asyncio.to_thread(get_session_info, target_token)
        await asyncio.to_thread(leave_user_session, user.id)
        await query.answer("🚪 You left the Hub")
        try:
            await query.edit_message_text(
                t("left_hub", name=hub_html(left, target_token)),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[my_hubs_button()]])
            )
        except Exception: pass

    elif data == "cancel_search":
        try: await query.message.delete()
        except Exception: pass

async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return

    audio = update.message.audio or update.message.document
    if not audio:
        return

    caption_text = update.message.caption or ""

    # =============================================================
    # ⚡️ CLOUD LEECH RELAY PROTOCOL (Zero Server Bandwidth)
    # =============================================================
    if "#cloud_leech" in caption_text:
        try:
            parts = caption_text.split()
            # caption format: #cloud_leech <spotify_id|none> <target_channel_id> [yt:<youtube_id>]
            spotify_id = parts[1] if len(parts) > 1 and parts[1] != 'none' else None
            target_ch = parts[2] if len(parts) > 2 and parts[2] != 'none' else Config.STORAGE_CHANNEL_ID
            dest_channel = target_ch or Config.STORAGE_CHANNEL_ID
            youtube_id = None
            for token in parts[3:]:
                if token.startswith('yt:'):
                    youtube_id = token[3:] or None
                    break
            vault_youtube_id = youtube_id or (f"sp_{spotify_id}" if spotify_id else None)

            # Extract performer & title safely (Audio object or audio Document/m4a)
            raw_title = getattr(audio, 'title', None)
            raw_performer = getattr(audio, 'performer', None)
            raw_duration = getattr(audio, 'duration', None) or 0
            file_name = getattr(audio, 'file_name', None)
            if (not raw_title or not raw_performer) and file_name:
                base_name = file_name.rsplit('.', 1)[0]
                # Busta_Rhymes_–_Touch_It_... or Artist - Title
                if ' - ' in base_name:
                    left, right = base_name.split(' - ', 1)
                    raw_performer = raw_performer or left.strip()
                    raw_title = raw_title or right.strip()
                elif '_' in base_name and not raw_title:
                    raw_title = base_name.replace('_', ' ').strip()

            clean_title = (raw_title or "Unknown Track").strip()[:300]
            clean_performer = (raw_performer or "Unknown Artist").strip()[:300]
            # Prefer duration from the Audio object; documents may omit it.
            if not raw_duration and update.message.audio:
                raw_duration = update.message.audio.duration or 0

            # Build channel caption with dedicated non-conflicting route tag
            channel_caption = (
                f"🎵 Lyraz Cloud Vault\n"
                f"🏷 Sig: {Config.VAULT_SIGNATURE}\n"
                f"⚡️ Route: #cloud_leech\n"
            )
            if spotify_id:
                channel_caption += f"🆔 SP: {spotify_id}\n"
            if vault_youtube_id:
                channel_caption += f"🆔 YT: {vault_youtube_id}\n"
            channel_caption += (
                f"👤 Artist: {clean_performer}\n"
                f"💽 Title: {clean_title}"
            )

            # ⚡️ Deduplication Check: Do not post duplicate to channel if already stored
            storage_msg_id = None
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.row_factory = sqlite3.Row
                existing = None
                if youtube_id:
                    existing = conn.execute(
                        "SELECT * FROM tracks WHERE youtube_id = ? AND storage_message_id IS NOT NULL",
                        (youtube_id,),
                    ).fetchone()
                if not existing and spotify_id:
                    existing = conn.execute(
                        "SELECT * FROM tracks WHERE spotify_id = ? AND storage_message_id IS NOT NULL", 
                        (spotify_id,)
                    ).fetchone()
                if not existing and clean_title and clean_performer:
                    existing = conn.execute(
                        "SELECT * FROM tracks WHERE LOWER(title) = ? AND LOWER(performer) = ? AND storage_message_id IS NOT NULL LIMIT 1",
                        (clean_title.lower(), clean_performer.lower())
                    ).fetchone()

            if existing:
                storage_msg_id = existing['storage_message_id']
                logger.info(f"⚡️ [CloudLeechRelay] Track '{clean_title}' already in storage channel (Msg ID: {storage_msg_id}), skipping duplicate post.")
            else:
                # Copy message directly into storage channel without downloading to server
                try:
                    copied_msg = await context.bot.copy_message(
                        chat_id=dest_channel,
                        from_chat_id=update.effective_user.id,
                        message_id=update.message.message_id,
                        caption=channel_caption
                    )
                    storage_msg_id = copied_msg.message_id
                except Exception as copy_err:
                    logger.warning(f"copy_message failed ({copy_err}), falling back to re-send...")
                    # m4a from MusicsHuntersbot arrives as Document; send_audio() rejects those file_ids.
                    if update.message.audio:
                        sent_msg = await context.bot.send_audio(
                            chat_id=dest_channel,
                            audio=audio.file_id,
                            caption=channel_caption,
                            title=clean_title,
                            performer=clean_performer,
                            duration=raw_duration or 0,
                        )
                    else:
                        sent_msg = await context.bot.send_document(
                            chat_id=dest_channel,
                            document=audio.file_id,
                            caption=channel_caption,
                            filename=file_name or f"{clean_title}.m4a",
                        )
                    storage_msg_id = sent_msg.message_id

            # Register in SQLite database
            thumb = getattr(audio, 'thumbnail', None)
            thumb_file_id = thumb.file_id if thumb else None
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                conn.execute("""
                    INSERT OR REPLACE INTO tracks 
                    (file_unique_id, file_id, title, performer, duration, file_size, thumb_id, youtube_id, spotify_id, bitrate, storage_message_id, is_tagged)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 320, ?, 1)
                """, (
                    audio.file_unique_id,
                    audio.file_id,
                    clean_title,
                    clean_performer,
                    raw_duration or 0,
                    getattr(audio, 'file_size', 0) or 0,
                    thumb_file_id,
                    vault_youtube_id,
                    spotify_id,
                    storage_msg_id
                ))
                if spotify_id:
                    conn.execute("""
                        UPDATE campaign_tracks 
                        SET status = 'completed', 
                            error_msg = 'Rescued via Telegram Leech',
                            delivered_at = CURRENT_TIMESTAMP
                        WHERE (spotify_url LIKE ? OR spotify_url LIKE ?) AND status != 'completed'
                    """, (f"%{spotify_id}%", f"%{spotify_id}"))
                elif youtube_id:
                    conn.execute("""
                        UPDATE campaign_tracks
                        SET status = 'completed',
                            error_msg = 'Rescued via Telegram Leech',
                            delivered_at = CURRENT_TIMESTAMP
                        WHERE youtube_id = ? AND status != 'completed'
                    """, (youtube_id,))
                conn.commit()

            logger.info(f"⚡️ [CloudLeechRelay] Stored '{clean_title}' by '{clean_performer}' in {dest_channel} (Msg ID: {storage_msg_id})")

            # Clean up temporary private chat message
            try:
                await update.message.delete()
            except Exception:
                pass
            return
        except Exception as e:
            logger.error(f"❌ [CloudLeechRelay] Error handling cloud leech relay: {e}", exc_info=True)
            return

    # Normal user upload handling continues below
    if not update.message.audio:
        return

    meta = {
        'file_unique_id': audio.file_unique_id, 'file_id': audio.file_id,
        'title': audio.title or "Unknown Track", 'performer': audio.performer or "Unknown Artist",
        'duration': audio.duration, 'file_size': audio.file_size,
        'thumb_id': audio.thumbnail.file_id if audio.thumbnail else None,
        'youtube_id': None
    }
    await process_track_and_queue(update, context, meta, is_upload=True)

async def inline_music_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query.query
    if not query: return
    
    # اجرای کامل سرچ و ساخت نتیجه در پس‌زمینه (Zero-Lag Inline)
    def run_inline_search():
        results = yt_service.search(query)
        articles = []
        for song in results:
            vid = song.get('videoId')
            cached = get_track_by_youtube_id(vid)
            prefix = "✅ " if cached else ""
            raw_art = song.get('artists', [{}])[0].get('name', 'Unknown')
            clean_art = re.sub(r'\s*-\s*Topic$', '', raw_art, flags=re.IGNORECASE).strip() or "Unknown"
            content = InputTextMessageContent(f"/dl {vid} | {song.get('title')} :: {clean_art}")
            articles.append(InlineQueryResultArticle(
                id=str(uuid.uuid4()), title=f"{prefix}{song.get('title')}",
                description=f"{clean_art}",
                thumbnail_url=song.get('thumbnails', [{}])[-1].get('url'),
                input_message_content=content
            ))
        return articles

    try:
        articles = await asyncio.to_thread(run_inline_search)
        await context.bot.answer_inline_query(update.inline_query.id, articles, cache_time=0)
    except Exception as e:
        logger.error(f"Inline Search Error: {e}")

async def youtube_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message.text
    try:
        parts = msg.replace('/dl ', '').split('|')
        vid = parts[0].strip()
        meta_part = parts[1].strip() if len(parts) > 1 else "Unknown :: Unknown"
        
        if '::' in meta_part: title, artist = meta_part.split('::')
        else: title, artist = meta_part, "Unknown"

        title, artist = title.strip(), artist.strip()
        request_log.start(update.effective_user.id, msg, title, artist)
        status_msg = await update.message.reply_text(t("getting_song"))
        await dispatch_to_huey(update, context, vid, title, artist, status_msg)
    except Exception as e:
        await update.message.reply_text(t("song_failed"))

async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pass

async def sync_vault_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to manually trigger vault recovery"""
    user = update.effective_user
    if user and user.id != Config.ADMIN_TELEGRAM_ID:
        await update.message.reply_text("⛔️ Access restricted to administrator.")
        return

    msg = await update.message.reply_text("🔄 Synchronizing database with Telegram Cloud Vault...")
    from core.tasks import sync_vault_from_channel
    count = await sync_vault_from_channel(full="full" in (context.args or []))
    await msg.edit_text(
        f"✅ *Vault Synchronization Complete!*\n\n"
        f"📦 Songs added or updated: *{count}*",
        parse_mode=ParseMode.MARKDOWN
    )

async def vault_repair_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to check vault repair progress and trigger background healing"""
    user = update.effective_user
    if user and user.id != Config.ADMIN_TELEGRAM_ID:
        await update.message.reply_text("⛔️ Access restricted to administrator.")
        return

    from scripts.vault_repair import get_status_summary, scan_mismatches

    args = context.args or []
    if args and args[0].lower() in ['start', 'run', 'scan']:
        await update.message.reply_text("🔍 Scanning database and queuing repair jobs...")
        new_count = await asyncio.to_thread(scan_mismatches)
        await update.message.reply_text(f"🚀 Started repair process! {new_count} total suspicious tracks indexed.\nUse /repair or /vault_status to monitor progress.")
        return

    elif args and args[0].lower() in ['lyrics', 'lrc']:
        await update.message.reply_text("🎵 Starting background lyrics backfill from LRCLIB...")
        from scripts.backfill_lyrics import backfill
        asyncio.create_task(asyncio.to_thread(backfill, limit=500, delay=0.2))
        await update.message.reply_text("🚀 Lyrics backfill task dispatched to background! Missing songs will get synchronized lyrics for the web player.")
        return

    elif args and args[0].lower() in ['purge_recent', 'clean_recent']:
        def purge_recent_tracks():
            with sqlite3.connect(Config.DATABASE_URI) as conn:
                cur = conn.execute("DELETE FROM tracks WHERE datetime(created_at) >= datetime('now', '-1 day')")
                deleted = cur.rowcount
                conn.commit()
                return deleted
        deleted_count = await asyncio.to_thread(purge_recent_tracks)
        await update.message.reply_text(f"🧹 Successfully cleared {deleted_count} recently cached tracks from database.\nThey will be re-downloaded with authentic covers and ID3v2.3 lyrics on next user request!")
        return

    s = await asyncio.to_thread(get_status_summary)
    if s['total'] == 0:
        await asyncio.to_thread(scan_mismatches)
        s = await asyncio.to_thread(get_status_summary)

    filled = max(0, min(10, int(s['percent'] / 10)))
    bar = "█" * filled + "░" * (10 - filled)

    msg = (
        f"🛠 *Vault repair*\n\n"
        f"📦 To fix: `{s['total']}`\n"
        f"✅ Fixed: `{s['completed']}` ({s['percent']}%)\n"
        f"⏳ Waiting or running: `{s['in_progress']}`\n"
        f"❌ Failed: `{s['failed']}`\n\n"
        f"`[{bar}]` *{s['percent']}%*\n\n"
        f"_Runs in the background at low priority, so user downloads always go first._\n\n"
        f"• `/repair`: show progress\n"
        f"• `/repair start`: scan again and refill the repair queue\n"
        f"• `/repair lyrics`: fetch missing lyrics from LRCLIB\n"
        f"• `/repair purge_recent`: clear songs cached in the last 24 hours"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
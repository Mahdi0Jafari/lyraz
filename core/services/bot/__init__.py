# core/services/bot/__init__.py

import os
import asyncio
import time
import logging
from telegram import Update, BotCommand
from telegram.request import HTTPXRequest
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, 
    CallbackQueryHandler, InlineQueryHandler, ChatMemberHandler, filters
)
from core.config import Config
from core.models import init_db

# هندلرها
from .handlers import (
    start, list_devices, handle_callbacks, handle_text, 
    handle_audio, inline_music_search, youtube_dl, handle_my_chat_member,
    sync_vault_cmd, show_menu, close_menu_cmd, handle_queue_cmd, vault_repair_cmd, leave_hub_cmd
)

logger = logging.getLogger(__name__)

async def on_post_init(application):
    """Auto-sync vault tracks from channel and configure native Telegram bot menu button"""
    try:
        commands = [
            BotCommand("menu", "📌 Main Navigation Menu"),
            BotCommand("close", "⌨️ Hide Menu Keyboard"),
            BotCommand("start", "🚀 Start / Connect to Hub"),
            BotCommand("queue", "📋 Playback Queue & Controls"),
            BotCommand("devices", "📺 My Connected Live Hubs"),
            BotCommand("leave", "🚪 Disconnect from Active Hub")
        ]
        await application.bot.set_my_commands(commands)
        logger.info("✅ Telegram Bot Commands registered successfully.")
    except Exception as e:
        logger.warning(f"Could not register bot commands with Telegram: {e}")

    try:
        from core.tasks import sync_vault_from_channel
        asyncio.create_task(sync_vault_from_channel(application.bot))
    except Exception as e:
        logger.error(f"Error in on_post_init vault sync: {e}")

def run_bot_service():
    """
    Main Entry Point for the Bot Service (Running in 'bot' container)
    Reverted to POLLING mode for immediate stability and debugging.
    """
    
    # ۱. تضمین وجود دیتابیس قبل از شروع (مستقل از کانتینر وب)
    init_db()

    while True:
        try:
            # ایجاد لوپ جدید برای هر بار تلاش (در صورت ریستارت پس از کرش)
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            
            req = HTTPXRequest(connect_timeout=20.0, read_timeout=30.0, write_timeout=30.0)
            app = ApplicationBuilder().token(Config.BOT_TOKEN).request(req).post_init(on_post_init).build()
            
            # --- Register Handlers (به ترتیب اولویت) ---
            app.add_handler(CommandHandler("start", start))
            app.add_handler(CommandHandler("menu", show_menu))
            app.add_handler(CommandHandler(["close", "hide"], close_menu_cmd))
            app.add_handler(CommandHandler("queue", handle_queue_cmd))
            app.add_handler(CommandHandler("devices", list_devices))
            app.add_handler(CommandHandler(["leave", "leave_hub", "disconnect"], leave_hub_cmd))
            app.add_handler(CommandHandler("dl", youtube_dl))
            app.add_handler(CommandHandler("sync", sync_vault_cmd))
            app.add_handler(CommandHandler("repair", vault_repair_cmd))
            app.add_handler(CommandHandler("vault_status", vault_repair_cmd))
            
            app.add_handler(InlineQueryHandler(inline_music_search))
            app.add_handler(CallbackQueryHandler(handle_callbacks))
            
            # Audio handler. MusicsHuntersbot (YouTube) often sends m4a as a Document
            # (audio/mp4), so cloud-leech captions must accept any document.
            cloud_leech_media = filters.CaptionRegex(r"(?i)#cloud_leech") & (
                filters.AUDIO | filters.Document.ALL
            )
            if hasattr(filters.Document, "AUDIO"):
                normal_audio = filters.AUDIO | filters.Document.AUDIO
            elif hasattr(filters.Document, "Category"):
                normal_audio = filters.AUDIO | filters.Document.Category("audio")
            else:
                normal_audio = filters.AUDIO | filters.Document.ALL
            # m4a from Telegram bots is frequently audio/mp4
            try:
                normal_audio = normal_audio | filters.Document.MimeType("audio/mp4")
            except Exception:
                pass
            try:
                normal_audio = normal_audio | filters.Document.FileExtension("m4a")
            except Exception:
                pass
            app.add_handler(MessageHandler(cloud_leech_media | normal_audio, handle_audio))
            
            app.add_handler(ChatMemberHandler(handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
            
            # هندلر متن (آخرین اولویت برای گرفتن سایر پیام‌ها)
            app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
            
            # ==========================================
            # 🚀 RECOVERY PROTOCOL: STABLE POLLING
            # ==========================================
            # حالت Webhook موقتاً غیرفعال شد تا تداخل‌های شبکه و Nginx حذف شوند.
            
            logger.info("🤖 Starting Bot in POLLING mode (Stable Recovery)...")
            
            app.run_polling(
                poll_interval=1.0, 
                timeout=30,
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=True, # نادیده گرفتن پیام‌های انباشته شده زمان خرابی
                stop_signals=None 
            )
            
        except Exception as e:
            logger.error(f"❌ Bot Critical Crash: {e}", exc_info=True)
            
            try: 
                if loop.is_running(): loop.close()
            except: pass
            
            logger.info("♻️ Restarting Bot Process in 5 seconds...")
            time.sleep(5)
# core/routes/admin.py

import os
import time
import math
import requests
import logging
from collections import deque
from flask import Blueprint, render_template, request, jsonify, session, redirect, url_for, Response, send_file
from core.models import get_db
from core.config import Config
from core.services.admin_service import admin_analytics

logger = logging.getLogger(__name__)
admin_bp = Blueprint('admin', __name__)

def is_admin():
    return session.get('is_admin')

# --- Login / Logout ---
@admin_bp.route('/admin/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        password = request.form.get('password')
        if password == Config.ADMIN_PASSWORD:
            session['is_admin'] = True
            return redirect(url_for('admin.dashboard'))
        else:
            return render_template('login_admin.html', error="Invalid Password")
    return render_template('login_admin.html')

@admin_bp.route('/admin/logout')
def logout():
    session.pop('is_admin', None)
    return redirect(url_for('admin.login'))

# --- Main Dashboard ---
@admin_bp.route('/admin')
def dashboard():
    if not is_admin(): return redirect(url_for('admin.login'))

    db = get_db()
    
    # 1. تنظیمات
    settings = db.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if not settings:
        db.execute("INSERT OR IGNORE INTO settings (id, default_caption, is_auto_broadcast_enabled) VALUES (1, '', 0)")
        db.commit()
        settings = db.execute("SELECT * FROM settings WHERE id = 1").fetchone()

    # 2. آمار اصلی (Hero Stats)
    total_tracks = db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    total_channels = db.execute("SELECT COUNT(*) FROM channels WHERE is_active = 1").fetchone()[0]
    total_devices = db.execute("SELECT COUNT(*) FROM sessions WHERE status = 'active'").fetchone()[0]
    
    # گرفتن آمار تحلیلی مربوط به کاربران از سرویس جدید
    user_stats = admin_analytics.get_dashboard_summary()
    system_health = admin_analytics.get_system_health()
    trending_data = admin_analytics.get_trending_analytics()

    # 3. لیست کانال‌ها
    channels = db.execute("SELECT * FROM channels ORDER BY is_active DESC, title ASC").fetchall()
    
    # 4. لیست دیوایس‌ها
    devices = db.execute("""
        SELECT s.*, u.first_name as owner_name, c.title as channel_name 
        FROM sessions s
        LEFT JOIN users u ON s.admin_id = u.id
        LEFT JOIN channels c ON s.linked_channel_id = c.chat_id
        WHERE s.status = 'active'
        ORDER BY s.created_at DESC
    """).fetchall()

    # 5. لیست موزیک‌ها (Pagination & Search)
    page = request.args.get('page', 1, type=int)
    per_page = 50
    search_query = request.args.get('q', '')
    offset = (page - 1) * per_page
    
    if search_query:
        clean_q = search_query.strip().replace('"', '""')
        try:
            fts_query = f'"{clean_q}"*'
            tracks = db.execute("""
                SELECT t.* FROM tracks_fts fts
                JOIN tracks t ON fts.rowid = t.id
                WHERE tracks_fts MATCH ?
                ORDER BY rank
                LIMIT ? OFFSET ?
            """, (fts_query, per_page, offset)).fetchall()
            
            count_res = db.execute("""
                SELECT COUNT(*) FROM tracks_fts
                WHERE tracks_fts MATCH ?
            """, (fts_query,)).fetchone()[0]
        except Exception:
            search_term = f"%{search_query}%"
            tracks = db.execute("SELECT * FROM tracks WHERE title LIKE ? OR performer LIKE ? ORDER BY id DESC LIMIT ? OFFSET ?", 
                                (search_term, search_term, per_page, offset)).fetchall()
            count_res = db.execute("SELECT COUNT(*) FROM tracks WHERE title LIKE ? OR performer LIKE ?", (search_term, search_term)).fetchone()[0]
    else:
        tracks = db.execute("SELECT * FROM tracks ORDER BY id DESC LIMIT ? OFFSET ?", (per_page, offset)).fetchall()
        count_res = total_tracks

    total_pages = math.ceil(count_res / per_page) if per_page else 1

    # 6. لیست کاربران (واکشی از سرویس تحلیل)
    users_page = request.args.get('u_page', 1, type=int)
    users_search = request.args.get('u_q', '')
    users_sort = request.args.get('sort', 'tracks')
    users_data = admin_analytics.get_users_analytics(page=users_page, per_page=50, search_query=users_search, sort_by=users_sort)

    return render_template(
        'admin.html', 
        tracks=tracks, 
        channels=channels, 
        devices=devices,
        settings=settings,
        stats={'tracks': total_tracks, 'channels': total_channels, 'devices': total_devices},
        user_stats=user_stats,
        users_data=users_data,
        system_health=system_health,
        trending_data=trending_data,
        page=page, 
        total_pages=total_pages,
        search_query=search_query,
        users_search=users_search,
        users_sort=users_sort
    )

# ==========================================
# 📈 SYSTEM MONITORING & LOGS (Real-time SSE)
# ==========================================

@admin_bp.route('/api/admin/logs/stream/<log_type>')
def stream_logs_sse(log_type):
    """
    استریم زنده (Live Stream) لاگ‌ها با استفاده از معماری Server-Sent Events.
    مانند دستور tail -f در لینوکس عمل می‌کند.
    """
    if not is_admin(): return "Unauthorized", 403

    def generate():
        log_files = {
            'web': 'web.log', 
            'bot': 'bot.log', 
            'worker': 'worker.log'
        }
        filename = log_files.get(log_type, 'web.log')
        # محاسبه مسیر مطلق فایل لاگ (مشابه core/logger.py)
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
        path = os.path.join(base_dir, 'logs', filename)
        
        if not os.path.exists(path):
            yield f"data: [SYSTEM] Waiting for {filename} to be created...\n\n"
            # منتظر می‌مانیم تا فایل ساخته شود
            while not os.path.exists(path):
                time.sleep(2)
            yield f"data: [SYSTEM] File {filename} created. Starting stream...\n\n"

        with open(path, 'r', encoding='utf-8') as f:
            # 1. خواندن ۱۰۰ خط آخر (Historical Context)
            initial_lines = deque(f, maxlen=100)
            for line in initial_lines:
                # حذف کاراکترهای خطرناک برای امنیت SSE
                safe_line = line.strip().replace('\n', ' ')
                if safe_line:
                    yield f"data: {safe_line}\n\n"
            
            # 2. رفتن به حالت انتظار برای خطوط جدید (Real-time Streaming)
            while True:
                line = f.readline()
                if not line:
                    time.sleep(0.5) # نیم ثانیه وقفه برای جلوگیری از مصرف CPU
                    continue
                
                safe_line = line.strip().replace('\n', ' ')
                if safe_line:
                    yield f"data: {safe_line}\n\n"

    # تنظیم هدرها برای جلوگیری از بافرینگ در Nginx و مرورگر
    return Response(generate(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no', 
        'Connection': 'keep-alive'
    })


# ==========================================
# 👥 USER MANAGEMENT & ANALYTICS APIs
# ==========================================

@admin_bp.route('/api/admin/users/update_status', methods=['POST'])
def update_user_status():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    
    target_id = data.get('user_id')
    action = data.get('action') # 'role' or 'ban'
    value = data.get('value')
    
    if not target_id or not action:
        return jsonify({'status': 'error', 'message': 'Missing parameters'})
        
    success = admin_analytics.update_user_status(target_id, action, value)
    
    if success:
        return jsonify({'status': 'success'})
    return jsonify({'status': 'error', 'message': 'Database update failed'})

@admin_bp.route('/api/admin/users/broadcast', methods=['POST'])
def broadcast_to_users():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    
    message_text = data.get('message')
    selection_type = data.get('type', 'all') 
    specific_ids = data.get('user_ids', [])
    
    if not message_text:
        return jsonify({'status': 'error', 'message': 'Message text is empty'})
        
    target_telegram_ids = admin_analytics.get_target_telegram_ids(selection_type, specific_ids)
    
    if not target_telegram_ids:
        return jsonify({'status': 'error', 'message': 'No eligible users found'})

    try:
        from core.tasks import send_bulk_message_task
        send_bulk_message_task(target_telegram_ids, message_text)
        return jsonify({'status': 'success', 'count': len(target_telegram_ids)})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})


# ==========================================
# 📻 BROADCAST & MUSIC APIs
# ==========================================

@admin_bp.route('/api/admin/broadcast', methods=['POST'])
def broadcast_track():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    return bulk_broadcast()

@admin_bp.route('/api/admin/bulk/broadcast', methods=['POST'])
def bulk_broadcast():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    
    data = request.json
    track_ids = data.get('track_ids', [])
    single_file_id = data.get('file_id') or data.get('single_file_id')
    channel_id = data.get('channel_id')
    manual_caption = data.get('caption')

    if not channel_id: return jsonify({'status': 'error', 'message': 'No channel selected'})

    db = get_db()
    
    channel_info = db.execute("SELECT caption_template FROM channels WHERE chat_id = ?", (channel_id,)).fetchone()
    channel_specific_template = channel_info['caption_template'] if channel_info else None
    
    settings = db.execute("SELECT default_caption FROM settings WHERE id = 1").fetchone()
    global_default = settings['default_caption'] if settings else "{title} - {artist}"

    tracks_to_send = []
    if single_file_id:
        track = db.execute("SELECT file_id, title, performer FROM tracks WHERE file_id = ?", (single_file_id,)).fetchone()
        if track: tracks_to_send.append(track)
    elif track_ids:
        placeholders = ','.join('?' for _ in track_ids)
        query = f"SELECT file_id, title, performer FROM tracks WHERE id IN ({placeholders})"
        tracks_to_send = db.execute(query, track_ids).fetchall()

    if not tracks_to_send: return jsonify({'status': 'error', 'message': 'No tracks found'})

    url = f"https://api.telegram.org/bot{Config.BOT_TOKEN}/sendAudio"
    success_count = 0
    
    for track in tracks_to_send:
        if manual_caption and manual_caption.strip():
            base_template = manual_caption
        elif channel_specific_template and channel_specific_template.strip():
            base_template = channel_specific_template
        else:
            base_template = global_default
        
        title = track['title'] or 'Unknown'
        artist = track['performer'] or 'Unknown'
        sender_name = "Admin Panel"
        
        final_caption = base_template.replace('{title}', title)\
                                     .replace('{artist}', artist)\
                                     .replace('{sender}', sender_name)
        try:
            resp = requests.post(url, data={'chat_id': channel_id, 'audio': track['file_id'], 'caption': final_caption})
            if resp.status_code == 200: success_count += 1
        except: pass

    return jsonify({'status': 'success', 'count': success_count})


# ==========================================
# ⚙️ SYSTEM & DEVICE APIs
# ==========================================

@admin_bp.route('/api/admin/device/link', methods=['POST'])
def link_device_channel():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    token = data.get('token')
    target_channel = data.get('channel_id') or None
    
    db = get_db()
    db.execute("UPDATE sessions SET linked_channel_id = ? WHERE token = ?", (target_channel, token))
    db.commit()
    return jsonify({'status': 'success'})

@admin_bp.route('/api/admin/settings/update', methods=['POST'])
def update_settings():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    db = get_db()
    is_enabled = 1 if data.get('enabled') else 0
    db.execute("UPDATE settings SET auto_broadcast_channel_id=?, default_caption=?, is_auto_broadcast_enabled=? WHERE id=1",
               (data.get('channel_id'), data.get('caption'), is_enabled))
    db.commit()
    return jsonify({'status': 'success'})

@admin_bp.route('/api/admin/channels/add', methods=['POST'])
def add_channel():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    db = get_db()
    try:
        db.execute("INSERT OR REPLACE INTO channels (chat_id, title, is_active) VALUES (?, ?, 1)", (data.get('chat_id'), data.get('title')))
        db.commit()
        return jsonify({'status': 'success'})
    except Exception as e: return jsonify({'status': 'error', 'message': str(e)})

@admin_bp.route('/api/admin/channels/delete', methods=['POST'])
def delete_channel():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    db.execute("DELETE FROM channels WHERE chat_id = ?", (request.json.get('chat_id'),))
    db.commit()
    return jsonify({'status': 'success'})

@admin_bp.route('/api/admin/channels/update_template', methods=['POST'])
def update_channel_template():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    db = get_db()
    db.execute("UPDATE channels SET caption_template = ? WHERE chat_id = ?", (data.get('template'), data.get('chat_id')))
    db.commit()
    return jsonify({'status': 'success'})

# ==========================================
# 🩺 SYSTEM HEALTH & MAINTENANCE APIs
# ==========================================

@admin_bp.route('/api/admin/system/health', methods=['GET'])
def get_system_health_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    health = admin_analytics.get_system_health()
    return jsonify({'status': 'success', 'data': health})

@admin_bp.route('/api/admin/system/purge-cache', methods=['POST'])
def purge_system_cache_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    result = admin_analytics.purge_cache()
    return jsonify(result)

@admin_bp.route('/api/admin/system/optimize-db', methods=['POST'])
def optimize_db_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    result = admin_analytics.optimize_database()
    return jsonify(result)

@admin_bp.route('/api/admin/system/test-cookies', methods=['POST'])
def test_cookies_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    result = admin_analytics.verify_youtube_cookies_live(force=True)
    return jsonify({'status': 'success', 'data': result})

@admin_bp.route('/api/admin/system/backup-db', methods=['GET'])
def backup_database_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db_path = Config.DATABASE_URI
    if not os.path.exists(db_path):
        return jsonify({'status': 'error', 'message': 'Database file not found'}), 404
    
    timestamp = time.strftime('%Y%m%d_%H%M%S')
    download_filename = f"lyraz_backup_{timestamp}.db"
    return send_file(db_path, as_attachment=True, download_name=download_filename)

@admin_bp.route('/api/admin/users/update_quota', methods=['POST'])
def update_user_quota_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json
    target_id = data.get('user_id')
    quota = data.get('quota')
    
    if target_id is None or quota is None:
        return jsonify({'status': 'error', 'message': 'Missing user_id or quota'}), 400
        
    try:
        quota_int = int(quota)
        success = admin_analytics.update_user_status(target_id, 'quota', quota_int)
        if success:
            return jsonify({'status': 'success', 'quota': quota_int})
        return jsonify({'status': 'error', 'message': 'Update failed in database'}), 500
    except ValueError:
        return jsonify({'status': 'error', 'message': 'Invalid quota number'}), 400

@admin_bp.route('/api/admin/users/<int:user_id>/referrals', methods=['GET'])
def get_user_referrals_api(user_id):
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = admin_analytics.get_user_referral_network(user_id)
    if not data:
        return jsonify({'status': 'error', 'message': 'User not found'}), 404
    return jsonify({'status': 'success', 'data': data})


# ==========================================
# ⚡️ CATALOG PRE-WARMER & QUEUE APIS
# ==========================================

@admin_bp.route('/api/admin/crawler/status', methods=['GET'])
def get_crawler_status_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    from core.services.crawler import crawler_service
    data = crawler_service.get_queue_and_stats()
    return jsonify({'status': 'success', 'data': data})

@admin_bp.route('/api/admin/crawler/trigger', methods=['POST'])
def trigger_crawler_chart_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    chart = data.get('chart', 'global_top_50')
    limit = int(data.get('limit', 20))
    
    from core.services.crawler import crawler_service
    if chart == 'persian_trending':
        tracks = crawler_service.get_persian_trending(limit=limit * 2)
    else:
        chart_res = crawler_service.get_spotify_chart(chart)
        tracks = chart_res.get('tracks', [])
        
    result = crawler_service.ingest_tracks_one_by_one(tracks, source_label=f"trend_{chart}", max_limit=limit)
    return jsonify({'status': 'success', 'result': result})

@admin_bp.route('/api/admin/crawler/ingest_artist', methods=['POST'])
def ingest_artist_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    artist = (data.get('artist') or '').strip()
    limit = int(data.get('limit', 10))
    
    if not artist:
        return jsonify({'status': 'error', 'message': 'Artist name is required'}), 400
        
    from core.services.crawler import crawler_service
    tracks = crawler_service.get_artist_top_tracks(artist, limit=limit)
    if not tracks:
        return jsonify({'status': 'error', 'message': f'No tracks found for {artist}'}), 404
        
    result = crawler_service.ingest_tracks_one_by_one(tracks, source_label=f"artist:{artist[:20]}", max_limit=limit)
    return jsonify({'status': 'success', 'result': result})

@admin_bp.route('/api/admin/crawler/ingest_link', methods=['POST'])
def ingest_link_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    url = (data.get('url') or '').strip()
    
    if not url:
        return jsonify({'status': 'error', 'message': 'URL is required'}), 400
        
    from core.services.crawler import crawler_service
    tracks = crawler_service.parse_custom_link(url)
    if not tracks:
        return jsonify({'status': 'error', 'message': 'Could not parse link or collection is empty'}), 400
        
    result = crawler_service.ingest_tracks_one_by_one(tracks, source_label="custom_link", max_limit=50)
    return jsonify({'status': 'success', 'result': result})

@admin_bp.route('/api/admin/crawler/settings', methods=['POST'])
def update_crawler_settings_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    
    enabled = 1 if data.get('enabled') else 0
    hour = data.get('hour', '04:00')
    max_tracks = int(data.get('max_tracks', 15))
    source = data.get('source', 'global_top_50')
    
    db = get_db()
    db.execute("""
        UPDATE settings SET 
            crawler_enabled = ?,
            crawler_schedule_hour = ?,
            crawler_max_tracks = ?,
            crawler_source = ?
        WHERE id = 1
    """, (enabled, hour, max_tracks, source))
    db.commit()
    return jsonify({'status': 'success'})

@admin_bp.route('/api/admin/crawler/clear_logs', methods=['POST'])
def clear_crawler_logs_api():
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    db.execute("DELETE FROM ingestion_logs WHERE status IN ('completed', 'skipped')")
    db.commit()
    return jsonify({'status': 'success'})

# ==========================================
# 🤖 TELEGRAM USERBOT & CLOUD LEECH API
# ==========================================

@admin_bp.route('/api/admin/userbot/status', methods=['GET'])
def get_userbot_status_api():
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    from core.services.telegram_leech_service import telegram_leech_service
    status_data = telegram_leech_service.get_status()
    return jsonify({'status': 'success', 'data': status_data})

@admin_bp.route('/api/admin/userbot/send_code', methods=['POST'])
def userbot_send_code_api():
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    import asyncio
    from core.services.telegram_leech_service import telegram_leech_service
    data = request.json or {}
    api_id = data.get('api_id')
    api_hash = data.get('api_hash')
    phone = data.get('phone')

    if not api_id or not api_hash or not phone:
        return jsonify({'status': 'error', 'message': 'Please provide API ID, API Hash, and phone number.'}), 400

    ok, msg = asyncio.run(telegram_leech_service.send_code(api_id, api_hash, phone))
    if ok:
        return jsonify({'status': 'success', 'message': msg})
    return jsonify({'status': 'error', 'message': msg}), 400

@admin_bp.route('/api/admin/userbot/verify_code', methods=['POST'])
def userbot_verify_code_api():
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    import asyncio
    from core.services.telegram_leech_service import telegram_leech_service
    data = request.json or {}
    phone = data.get('phone')
    code = data.get('code')
    password = data.get('password')

    if not phone or not code:
        return jsonify({'status': 'error', 'message': 'Phone number and verification code are required.'}), 400

    ok, res = asyncio.run(telegram_leech_service.verify_code(phone, code, password))
    if ok:
        return jsonify({'status': 'success', 'message': 'Userbot connected and session saved successfully.', 'user': res})
    
    if isinstance(res, str) and "2FA_REQUIRED" in res:
        return jsonify({'status': '2fa_required', 'message': res.replace("2FA_REQUIRED:", "").strip()})
    return jsonify({'status': 'error', 'message': str(res)}), 400

@admin_bp.route('/api/admin/userbot/disconnect', methods=['POST'])
def userbot_disconnect_api():
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    from core.services.telegram_leech_service import telegram_leech_service
    telegram_leech_service.disconnect()
    return jsonify({'status': 'success', 'message': 'Userbot disconnected successfully.'})

@admin_bp.route('/api/admin/userbot/test_leech', methods=['POST'])
def userbot_test_leech_api():
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    import asyncio
    from core.services.telegram_leech_service import telegram_leech_service
    data = request.json or {}
    url = data.get('url', '').strip()
    if not url:
        return jsonify({'status': 'error', 'message': 'Spotify URL is required.'}), 400

    ok, res = asyncio.run(telegram_leech_service.leech_track(url))
    if ok:
        return jsonify({'status': 'success', 'message': 'Track successfully leeched and relayed to storage channel.', 'data': res})
    return jsonify({'status': 'error', 'message': str(res)}), 400

@admin_bp.route('/api/admin/userbot/rescue_batch', methods=['POST'])
def userbot_rescue_batch_api():
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    import asyncio
    from core.services.telegram_leech_service import telegram_leech_service
    data = request.json or {}
    batch_size = int(data.get('batch_size', 5))

    ok, res = asyncio.run(telegram_leech_service.rescue_failed_batch(batch_size=batch_size))
    if ok:
        return jsonify({'status': 'success', 'message': 'Rescue batch processed successfully.', 'data': res})
    return jsonify({'status': 'error', 'message': str(res)}), 400

@admin_bp.route('/api/admin/artist_hub/search', methods=['POST'])
def artist_hub_search_api():
    """جستجوی زنده خواننده در اسپاتیفای بر اساس نام"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    q = (data.get('q') or '').strip()
    if not q:
        return jsonify({'status': 'success', 'artists': []})

    from core.services.spotify_extractor import spotify_extractor
    try:
        results = spotify_extractor.search_artist(q)
        return jsonify({'status': 'success', 'artists': results})
    except Exception as e:
        logger.error(f"Artist search error: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@admin_bp.route('/api/admin/artist_hub/preview', methods=['POST'])
def artist_hub_preview_api():
    """استخراج پیش‌نمایش آرتیست یا پلی‌لیست اسپاتیفای"""
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    data = request.json or {}
    url = (data.get('url') or '').strip()
    dedup = data.get('deduplicate', True)
    
    if not url:
        return jsonify({'status': 'error', 'message': 'Spotify URL or ID is required'}), 400

    from core.services.spotify_extractor import spotify_extractor
    try:
        item_type, item_id = spotify_extractor.parse_spotify_link(url)
        if item_type == 'artist':
            res = spotify_extractor.fetch_artist_discography(item_id, deduplicate_by_name=dedup)
            return jsonify({'status': 'success', 'type': 'artist', 'data': res})
        elif item_type == 'playlist':
            res = spotify_extractor.fetch_playlist_tracks(item_id)
            return jsonify({'status': 'success', 'type': 'playlist', 'data': res})
        else:
            return jsonify({'status': 'error', 'message': f"Extraction not supported for link type '{item_type}'. Please provide an Artist or Playlist URL."}), 400
    except Exception as e:
        logger.error(f"Artist Hub preview error: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@admin_bp.route('/api/admin/artist_hub/ingest', methods=['POST'])
def artist_hub_ingest_api():
    """تزریق دسته‌ای آهنگ‌های آرتیست به صف ورکر با مقصد کانال اختصاصی"""
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    data = request.json or {}
    tracks = data.get('tracks', [])
    artist_name = data.get('artist_name', 'Various Artists')
    target_channel_id = data.get('target_channel_id') or None
    limit = int(data.get('limit', 0))

    if not tracks:
        return jsonify({'status': 'error', 'message': 'No tracks provided for ingestion'}), 400

    if limit > 0:
        tracks = tracks[:limit]

    from core.services.crawler import crawler_service
    from core.tasks import download_and_process_track
    import time
    
    queued_count = 0
    skipped_count = 0

    db = get_db()

    # بررسی عدم وجود کمپین تکراری برای همین خواننده
    sp_id = data.get('spotify_id', '').strip()
    existing_camp = db.execute("""
        SELECT id FROM artist_campaigns 
        WHERE (spotify_id = ? AND spotify_id != '') OR LOWER(artist_name) = ?
    """, (sp_id, artist_name.lower().strip())).fetchone()

    if existing_camp:
        campaign_id = existing_camp['id']
        return jsonify({
            'status': 'success',
            'result': {
                'campaign_id': campaign_id,
                'artist_name': artist_name,
                'total_tracks': len(tracks),
                'message': 'Campaign already active'
            }
        })

    # ۱. ایجاد رکورد کمپین در جدول artist_campaigns (با کلید اصلی id)
    cur_camp = db.execute("""
        INSERT INTO artist_campaigns (artist_name, spotify_id, spotify_url, avatar_url, target_channel_id, total_tracks, completed_tracks, status)
        VALUES (?, ?, ?, ?, ?, ?, 0, 'processing')
    """, (
        artist_name,
        sp_id,
        data.get('spotify_url', ''),
        data.get('avatar_url', ''),
        target_channel_id,
        len(tracks)
    ))
    campaign_id = cur_camp.lastrowid
    db.commit()

    # ۲. ایجاد تسک در ورکر پس‌زمینه بدون مسدود کردن ریکوئست وب
    from core.tasks import ingest_artist_campaign_task
    ingest_artist_campaign_task(
        campaign_id=campaign_id,
        tracks=tracks,
        artist_name=artist_name,
        target_channel_id=target_channel_id
    )

    return jsonify({
        'status': 'success',
        'result': {
            'campaign_id': campaign_id,
            'queued': len(tracks),
            'total': len(tracks),
            'target_channel': target_channel_id
        }
    })

@admin_bp.route('/api/admin/artist_hub/campaigns', methods=['GET'])
def get_artist_campaigns_api():
    """واکشی لیست تمام کارت‌های کمپین آرتیست با آمار زنده و درصد پیشرفت"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    rows = db.execute("""
        SELECT c.*, 
               (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = c.id AND status = 'completed') as live_completed,
               (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = c.id AND status = 'queued') as live_queued,
               (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = c.id AND status = 'downloading') as live_downloading,
               (SELECT COUNT(*) FROM campaign_tracks WHERE campaign_id = c.id AND status = 'failed') as live_failed
        FROM artist_campaigns c
        ORDER BY c.created_at DESC
    """).fetchall()
    
    campaigns = []
    for r in rows:
        d = dict(r)
        total = d.get('total_tracks') or 0
        comp = d.get('live_completed') or 0
        d['progress_percent'] = round((comp / total) * 100) if total > 0 else 0
        campaigns.append(d)

    return jsonify({'status': 'success', 'campaigns': campaigns})

@admin_bp.route('/api/admin/artist_hub/campaign/<int:campaign_id>/tracks', methods=['GET'])
def get_campaign_tracks_api(campaign_id):
    """واکشی ریز وضعیت تک‌تک آهنگ‌های یک کمپین آرتیست برای مودال جزییات با شناسه اختصاصی استریم"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    c_row = db.execute("SELECT * FROM artist_campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if not c_row:
        return jsonify({'status': 'error', 'message': 'Campaign not found'}), 404

    tracks = db.execute("""
        SELECT ct.*, t.file_unique_id, t.id as global_track_id
        FROM campaign_tracks ct
        LEFT JOIN tracks t ON ct.youtube_id = t.youtube_id
        WHERE ct.campaign_id = ? 
        ORDER BY ct.id ASC
    """, (campaign_id,)).fetchall()

    return jsonify({
        'status': 'success',
        'campaign': dict(c_row),
        'tracks': [dict(t) for t in tracks]
    })


@admin_bp.route('/api/admin/artist_hub/campaign/<int:campaign_id>', methods=['DELETE'])
def delete_artist_campaign_api(campaign_id):
    """حذف کارت یک کمپین (همراه با cascade روی آهنگ‌های کمپین)"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    db.execute("DELETE FROM campaign_tracks WHERE campaign_id = ?", (campaign_id,))
    db.execute("DELETE FROM artist_campaigns WHERE id = ?", (campaign_id,))
    db.commit()
    return jsonify({'status': 'success'})

@admin_bp.route('/api/admin/artist_hub/verify_channel', methods=['POST'])
def verify_channel_api():
    """بررسی دسترسی و ادمین بودن بات در کانال مورد نظر قبل از شروع کمپین"""
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    data = request.json or {}
    chat_id = str(data.get('channel_id', '')).strip()

    if not chat_id:
        return jsonify({'status': 'error', 'message': 'Channel ID is required'}), 400

    from core.services.bot.instance import get_bot_instance
    import asyncio
    
    local_bot = get_bot_instance()
    
    async def _check_access():
        async with local_bot:
            try:
                # 1. دریافت اطلاعات چت
                chat = await local_bot.get_chat(chat_id)
                # 2. بررسی دسترسی بات در کانال
                me = await local_bot.get_me()
                member = await local_bot.get_chat_member(chat_id, me.id)
                
                is_admin_or_creator = member.status in ['administrator', 'creator']
                can_post = getattr(member, 'can_post_messages', True) or getattr(member, 'can_manage_chat', True)
                
                if is_admin_or_creator:
                    return True, "Bot is verified as Administrator in this channel.", chat.title
                else:
                    return False, "Bot is in channel but DOES NOT have Admin/Post rights.", getattr(chat, 'title', chat_id)
            except Exception as e:
                err_str = str(e)
                if 'chat not found' in err_str.lower():
                    return False, "Channel not found. Ensure bot is added as Administrator to this channel first.", chat_id
                return False, f"Could not check bot permissions: {e}", chat_id

    try:
        ok, msg, info = asyncio.run(_check_access())
        if ok:
            return jsonify({'status': 'success', 'verified': True, 'info': info})
        else:
            return jsonify({'status': 'error', 'verified': False, 'message': msg, 'channel_title': info}), 400
    except Exception as exc:
        logger.error(f"Channel verification error: {exc}")
        return jsonify({'status': 'error', 'verified': False, 'message': str(exc)}), 500

@admin_bp.route('/api/admin/artist_hub/campaign/<int:campaign_id>/retry_failed', methods=['POST'])
def retry_campaign_failed_api(campaign_id):
    """تلاش مجدد برای ارسال تمام آهنگ‌های خطا خورده یک کمپین"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    c_row = db.execute("SELECT * FROM artist_campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if not c_row:
        return jsonify({'status': 'error', 'message': 'Campaign not found'}), 404

    target_channel = c_row['target_channel_id']
    failed_tracks = db.execute("""
        SELECT * FROM campaign_tracks 
        WHERE campaign_id = ? AND status = 'failed'
    """, (campaign_id,)).fetchall()

    if not failed_tracks:
        return jsonify({'status': 'success', 'message': 'No failed tracks to retry', 'retried': 0})

    from core.tasks import download_and_process_track
    for trk in failed_tracks:
        # تغییر وضعیت به queued
        db.execute("UPDATE campaign_tracks SET status = 'queued', error_msg = NULL WHERE id = ?", (trk['id'],))
        
        # ثبت در ingestion_logs
        cur = db.execute("""
            INSERT INTO ingestion_logs (title, performer, youtube_id, source, status)
            VALUES (?, ?, ?, ?, 'queued')
        """, (trk['title'], trk['artist'], trk['youtube_id'], f"retry:{c_row['artist_name'][:15]}"))
        log_id = cur.lastrowid

        download_and_process_track(
            video_id=trk['youtube_id'],
            title=trk['title'],
            artist=trk['artist'],
            user_id=0,
            user_first_name="ArtistHubRetry",
            session_token=None,
            chat_id=None,
            message_id=None,
            quality=None,
            cover_url=trk['cover_url'],
            duration=trk['duration_seconds'],
            log_id=log_id,
            target_channel_id=target_channel,
            priority=15
        )

    db.commit()
    return jsonify({'status': 'success', 'retried': len(failed_tracks)})


@admin_bp.route('/api/admin/artist_hub/campaign/<int:campaign_id>/create_hub', methods=['POST'])
def create_artist_hub_api(campaign_id):
    """ایجاد یا ویرایش هاب اختصاصی لایو برای آرتیست با امکان انتخاب اسلاگ سفارشی"""
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    import re
    
    db = get_db()
    c_row = db.execute("SELECT * FROM artist_campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if not c_row:
        return jsonify({'status': 'error', 'message': 'Campaign not found'}), 404

    data = request.json or {}
    custom_slug = (data.get('custom_slug') or '').strip()

    # ۱. تولید و پاکسازی اسلاگ
    if custom_slug:
        slug = re.sub(r'[^a-zA-Z0-9_\-]', '', custom_slug.lower())
    else:
        # ساخت اسلاگ پیش‌فرض از نام انگلیسی یا شناسه
        raw_name = c_row['artist_name'] or 'artist'
        clean_slug = re.sub(r'[^a-zA-Z0-9_\-]', '', raw_name.lower().replace(' ', '-'))
        if not clean_slug or len(clean_slug) < 2:
            clean_slug = f"artist-{campaign_id}"
        slug = clean_slug

    if not slug:
        return jsonify({'status': 'error', 'message': 'Invalid slug. Please use English letters, numbers, dashes or underscores.'}), 400

    # ۲. بررسی تداخل با سشن‌های موجود دیگر
    existing_session = db.execute("SELECT * FROM sessions WHERE token = ?", (slug,)).fetchone()
    if existing_session and c_row['hub_token'] != slug:
        other_camp = db.execute("SELECT id, artist_name FROM artist_campaigns WHERE hub_token = ? AND id != ?", (slug, campaign_id)).fetchone()
        if other_camp:
            return jsonify({
                'status': 'error', 
                'message': f'Slug "{slug}" is already assigned to artist "{other_camp["artist_name"]}". Please choose a different slug.'
            }), 400

    # ۳. ثبت یا آپدیت سشن در جدول sessions (بدون ارور foreign key)
    hub_name = f"{c_row['artist_name']} Discography"
    db.execute("""
        INSERT INTO sessions (token, admin_id, status, device_name, is_persistent, play_status)
        VALUES (?, NULL, 'active', ?, 1, 'stop')
        ON CONFLICT(token) DO UPDATE SET 
            status='active',
            device_name=excluded.device_name,
            is_persistent=1
    """, (slug, hub_name))

    # ۴. انتقال تمام آهنگ‌های تکمیل‌شده کمپین به جدول playlist_items این هاب
    completed_tracks = db.execute("""
        SELECT ct.*, t.id as global_track_id 
        FROM campaign_tracks ct
        JOIN tracks t ON ct.youtube_id = t.youtube_id
        WHERE ct.campaign_id = ? AND ct.status = 'completed'
        ORDER BY ct.id ASC
    """, (campaign_id,)).fetchall()

    synced_count = 0
    first_track_id = None
    for idx, trk in enumerate(completed_tracks):
        if idx == 0:
            first_track_id = trk['global_track_id']

        existing_item = db.execute(
            "SELECT id FROM playlist_items WHERE session_token = ? AND track_id = ?", 
            (slug, trk['global_track_id'])
        ).fetchone()
        
        if not existing_item:
            db.execute("""
                INSERT INTO playlist_items (session_token, track_id, added_by, position, is_played)
                VALUES (?, ?, NULL, ?, 0)
            """, (slug, trk['global_track_id'], idx))
            synced_count += 1

    if first_track_id:
        db.execute("UPDATE sessions SET current_track_id = ? WHERE token = ? AND (current_track_id IS NULL OR current_track_id = 0)", (first_track_id, slug))

    # ۵. اتصال hub_token به رکورد کمپین
    db.execute("UPDATE artist_campaigns SET hub_token = ? WHERE id = ?", (slug, campaign_id))
    db.commit()

    return jsonify({
        'status': 'success',
        'hub_token': slug,
        'hub_url': f'/live/{slug}',
        'total_tracks': len(completed_tracks),
        'newly_synced': synced_count,
        'message': f'Live Hub created successfully for {c_row["artist_name"]}!'
    })


@admin_bp.route('/api/admin/artist_hub/retry_all_failed', methods=['POST'])
def retry_all_failed_api():
    """تلاش مجدد برای دانلود و ذخیره تمام آهنگ‌های ناموفق در سراسر سیستم"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    
    failed_tracks = db.execute("""
        SELECT ct.*, ac.target_channel_id, ac.artist_name 
        FROM campaign_tracks ct
        JOIN artist_campaigns ac ON ct.campaign_id = ac.id
        WHERE ct.status = 'failed'
    """).fetchall()

    if not failed_tracks:
        return jsonify({'status': 'success', 'message': 'No failed tracks found to retry.', 'retried': 0})

    from core.tasks import download_and_process_track
    for trk in failed_tracks:
        db.execute("UPDATE campaign_tracks SET status = 'queued', error_msg = NULL WHERE id = ?", (trk['id'],))
        
        cur = db.execute("""
            INSERT INTO ingestion_logs (title, performer, youtube_id, source, status)
            VALUES (?, ?, ?, ?, 'queued')
        """, (trk['title'], trk['artist'], trk['youtube_id'], f"retry_all:{trk['artist_name'][:12]}"))
        log_id = cur.lastrowid

        target_ch = trk['target_channel_id']
        from core.config import Config
        distinct_target_ch = target_ch if target_ch and str(target_ch) != str(Config.STORAGE_CHANNEL_ID) else None

        download_and_process_track(
            video_id=trk['youtube_id'],
            title=trk['title'],
            artist=trk['artist'],
            user_id=0,
            user_first_name="AutoRetry",
            session_token=None,
            chat_id=None,
            message_id=None,
            quality=None,
            cover_url=trk['cover_url'],
            duration=trk['duration_seconds'],
            log_id=log_id,
            target_channel_id=distinct_target_ch,
            priority=15
        )

    db.execute("UPDATE artist_campaigns SET status = 'processing' WHERE status = 'failed'")
    db.commit()

    return jsonify({
        'status': 'success',
        'message': f'Re-queued {len(failed_tracks)} failed tracks for automatic download!',
        'retried': len(failed_tracks)
    })

@admin_bp.route('/api/admin/artist_hub/campaign/<int:campaign_id>/sync_hub', methods=['POST'])
def sync_artist_hub_api(campaign_id):
    """سینک کردن آهنگ‌های جدیداً دانلود شده کمپین به پلی‌لیست هاب"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    c_row = db.execute("SELECT * FROM artist_campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if not c_row or not c_row['hub_token']:
        return jsonify({'status': 'error', 'message': 'Campaign or Hub not found'}), 404

    slug = c_row['hub_token']

    completed_tracks = db.execute("""
        SELECT ct.*, t.id as global_track_id 
        FROM campaign_tracks ct
        JOIN tracks t ON ct.youtube_id = t.youtube_id
        WHERE ct.campaign_id = ? AND ct.status = 'completed'
        ORDER BY ct.id ASC
    """, (campaign_id,)).fetchall()

    synced_count = 0
    for idx, trk in enumerate(completed_tracks):
        existing_item = db.execute(
            "SELECT id FROM playlist_items WHERE session_token = ? AND track_id = ?", 
            (slug, trk['global_track_id'])
        ).fetchone()
        
        if not existing_item:
            db.execute("""
                INSERT INTO playlist_items (session_token, track_id, added_by, position, is_played)
                VALUES (?, ?, 1, ?, 0)
            """, (slug, trk['global_track_id'], idx))
            synced_count += 1

    db.commit()
    return jsonify({
        'status': 'success',
        'hub_token': slug,
        'hub_url': f'/live/{slug}',
        'total_tracks': len(completed_tracks),
        'newly_synced': synced_count
    })


# ==========================================
# 🛰 SPOTIFY RADAR & VAULT AUTOPILOT API
# ==========================================

@admin_bp.route('/api/admin/spotify_radar/feed', methods=['GET'])
def get_spotify_radar_feed_api():
    """دریافت فید زنده رادار کشف اسپاتیفای به همراه وضعیت سینک در دیتابیس"""
    if not is_admin(): return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    from core.services.catalog_autopilot import catalog_autopilot
    
    force = request.args.get('refresh', '').lower() in ['true', '1']
    feed = catalog_autopilot.get_radar_feed(force_refresh=force)
    metrics = catalog_autopilot.get_vault_metrics()
    
    return jsonify({
        'status': 'success',
        'feed': feed,
        'metrics': metrics
    })

@admin_bp.route('/api/admin/spotify_radar/vault_metrics', methods=['GET'])
def get_spotify_vault_metrics_api():
    """دریافت آمارهای زنده گنجینه طلایی و اهداف آرشیو"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    from core.services.catalog_autopilot import catalog_autopilot
    metrics = catalog_autopilot.get_vault_metrics()
    return jsonify({'status': 'success', 'metrics': metrics})

@admin_bp.route('/api/admin/spotify_radar/toggle_autopilot', methods=['POST'])
def toggle_autopilot_api():
    """فعال/غیرفعال کردن اتوپایلوت پس‌زمینه ۲۴ ساعته"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    enabled = 1 if data.get('enabled') else 0
    
    db = get_db()
    db.execute("UPDATE settings SET autopilot_enabled = ? WHERE id = 1", (enabled,))
    db.commit()
    
    return jsonify({'status': 'success', 'enabled': bool(enabled)})

@admin_bp.route('/api/admin/spotify_radar/update_target_goal', methods=['POST'])
def update_target_goal_api():
    """تغییر داینامیک تعداد آهنگ‌های هدف گنجینه طلایی توسط ادمین"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    goal = int(data.get('target_goal', 25000))
    if goal < 100: goal = 100
    
    db = get_db()
    db.execute("UPDATE settings SET autopilot_target_goal = ? WHERE id = 1", (goal,))
    db.commit()
    
    from core.services.catalog_autopilot import catalog_autopilot
    metrics = catalog_autopilot.get_vault_metrics()
    return jsonify({'status': 'success', 'metrics': metrics})

@admin_bp.route('/api/admin/spotify_radar/categories', methods=['GET'])
def get_radar_categories_api():
    """لیست تمام دسته‌بندی‌های فعال رادار اسپاتیفای"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    db = get_db()
    cats = db.execute("SELECT * FROM radar_categories ORDER BY is_default DESC, id ASC").fetchall()
    return jsonify({'status': 'success', 'categories': [dict(c) for c in cats]})

@admin_bp.route('/api/admin/spotify_radar/suggest_artists', methods=['GET'])
def suggest_radar_artists_api():
    """پیشنهاد خودکار هنرمندان یک ژانر یا جستجوی سریع خواننده برای افزودن به تگ‌ها"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'status': 'success', 'artists': []})

    from core.services.spotify_extractor import spotify_extractor
    try:
        artists = spotify_extractor.suggest_artists_by_genre(q, limit=12)
        return jsonify({'status': 'success', 'artists': artists})
    except Exception as e:
        logger.error(f"Error suggesting artists for '{q}': {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@admin_bp.route('/api/admin/spotify_radar/categories/add', methods=['POST'])
def add_radar_category_api():
    """افزودن دسته‌بندی و کلیدواژه‌های سفارشی جدید به رادار"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    title = (data.get('title') or '').strip()
    subtitle = (data.get('subtitle') or '').strip()
    queries = (data.get('queries') or '').strip()

    if not title or not queries:
        return jsonify({'status': 'error', 'message': 'Title and Search Queries are required'}), 400

    import re
    category_key = re.sub(r'[^a-zA-Z0-9_]', '_', title.lower()).strip('_')
    if not category_key:
        import time
        category_key = f"custom_cat_{int(time.time())}"

    db = get_db()
    try:
        db.execute("""
            INSERT INTO radar_categories (category_key, title, subtitle, search_queries, is_default)
            VALUES (?, ?, ?, ?, 0)
        """, (category_key, title, subtitle, queries))
        db.commit()
        
        # پاکسازی کش رادار برای لود فوری دیتای جدید
        from core.services.catalog_autopilot import _RADAR_CACHE
        _RADAR_CACHE["data"] = None
        _RADAR_CACHE["cached_at"] = 0

        return jsonify({'status': 'success', 'message': f'Category "{title}" added to radar!'})
    except Exception as e:
        logger.error(f"Error adding radar category: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@admin_bp.route('/api/admin/spotify_radar/categories/add_artist', methods=['POST'])
def add_artist_to_category_api():
    """افزودن مستقیم یک خواننده به یک دسته‌بندی خاص"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    category_key = data.get('category_key')
    artist_name = (data.get('artist_name') or '').strip()

    if not category_key or not artist_name:
        return jsonify({'status': 'error', 'message': 'category_key and artist_name are required'}), 400

    db = get_db()
    row = db.execute("SELECT search_queries FROM radar_categories WHERE category_key = ?", (category_key,)).fetchone()
    if not row:
        return jsonify({'status': 'error', 'message': 'Category not found'}), 404

    existing_queries = [q.strip() for q in row['search_queries'].split(',') if q.strip()]
    if not any(q.lower() == artist_name.lower() for q in existing_queries):
        existing_queries.append(artist_name)
        new_queries_str = ", ".join(existing_queries)
        db.execute("UPDATE radar_categories SET search_queries = ? WHERE category_key = ?", (new_queries_str, category_key))
        db.commit()

        # پاکسازی کش رادار
        from core.services.catalog_autopilot import _RADAR_CACHE
        _RADAR_CACHE["data"] = None
        _RADAR_CACHE["cached_at"] = 0

    return jsonify({'status': 'success', 'message': f'Artist "{artist_name}" added to category!'})

@admin_bp.route('/api/admin/spotify_radar/categories/remove_artist', methods=['POST'])
def remove_artist_from_category_api():
    """حذف یک خواننده از یک دسته‌بندی خاص"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    category_key = data.get('category_key')
    artist_name = (data.get('artist_name') or '').strip()

    if not category_key or not artist_name:
        return jsonify({'status': 'error', 'message': 'category_key and artist_name are required'}), 400

    db = get_db()
    row = db.execute("SELECT search_queries FROM radar_categories WHERE category_key = ?", (category_key,)).fetchone()
    if not row:
        return jsonify({'status': 'error', 'message': 'Category not found'}), 404

    existing_queries = [q.strip() for q in row['search_queries'].split(',') if q.strip()]
    new_queries = [q for q in existing_queries if q.lower() != artist_name.lower()]
    new_queries_str = ", ".join(new_queries)

    db.execute("UPDATE radar_categories SET search_queries = ? WHERE category_key = ?", (new_queries_str, category_key))
    db.commit()

    # پاکسازی کش رادار
    from core.services.catalog_autopilot import _RADAR_CACHE
    _RADAR_CACHE["data"] = None
    _RADAR_CACHE["cached_at"] = 0

    return jsonify({'status': 'success', 'message': f'Artist "{artist_name}" removed from category.'})

@admin_bp.route('/api/admin/spotify_radar/categories/delete', methods=['POST'])
def delete_radar_category_api():
    """حذف دسته‌بندی سفارشی از رادار"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    category_key = data.get('category_key')
    if not category_key:
        return jsonify({'status': 'error', 'message': 'category_key is required'}), 400

    db = get_db()
    db.execute("DELETE FROM radar_categories WHERE category_key = ? AND is_default = 0", (category_key,))
    db.commit()

    # پاکسازی کش رادار
    from core.services.catalog_autopilot import _RADAR_CACHE
    _RADAR_CACHE["data"] = None
    _RADAR_CACHE["cached_at"] = 0

    return jsonify({'status': 'success', 'message': 'Category deleted successfully.'})

@admin_bp.route('/api/admin/spotify_radar/launch_item', methods=['POST'])
def launch_radar_item_api():
    """راه‌اندازی فوری کمپین برای یک خواننده یا پلی‌لیست کشف‌شده از رادار اسپاتیفای"""
    if not is_admin(): return jsonify({'status': 'error'}), 403
    data = request.json or {}
    item_type = data.get('type', 'artist') # artist or playlist
    spotify_id = data.get('spotify_id')
    
    if not spotify_id:
        return jsonify({'status': 'error', 'message': 'Spotify ID is required'}), 400

    from core.services.catalog_autopilot import catalog_autopilot
    try:
        if item_type == 'artist':
            # Radar launches stay demand-first (top-tracks). Full discography remains available via Artist Hub.
            res = catalog_autopilot.launch_artist_campaign(spotify_id, mode="top", max_limit=30)
            return jsonify({'status': 'success', 'result': res, 'message': f'Campaign launched for {res["artist_name"]} with {res["total_tracks"]} top tracks!'})
        elif item_type == 'playlist':
            res = catalog_autopilot.launch_playlist_ingestion(spotify_id)
            return jsonify({'status': 'success', 'result': res, 'message': f'Playlist {res["title"]} queued: {res["queued"]} tracks added ({res["skipped"]} skipped)!'})
        else:
            return jsonify({'status': 'error', 'message': 'Invalid item type'}), 400
    except Exception as e:
        logger.error(f"Error launching radar item {spotify_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': str(e)}), 500
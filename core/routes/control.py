# core/routes/control.py

import time
import logging
from flask import Blueprint, render_template, jsonify, request
from core.models import get_db
from core.services import playback
from core.services.hub_auth import telegram_user_id

control_bp = Blueprint('control', __name__)
logger = logging.getLogger(__name__)

# ==========================================
# 📱 REMOTE CONTROL (Producer)
# ==========================================
@control_bp.route('/remote/<token>')
def remote_ui(token):
    """
    نمایش رابط کاربری موبایل (Remote Control) برای ادمین.
    """
    db = get_db()
    session = db.execute("SELECT * FROM sessions WHERE token = ?", (token,)).fetchone()
    
    if not session:
        return render_template('hub_not_found.html', token=token), 404
    
    from flask import make_response
    from core.sse import announcer
    device_count = max(1, announcer.get_listener_count(token))
    resp = make_response(render_template('mobile_control.html', token=token, session=session, initial_device_count=device_count))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


# ==========================================
# 🎵 QUEUE MANAGEMENT
# ==========================================
@control_bp.route('/api/control/queue/<token>')
def get_queue(token):
    """دریافت لیست صف پخش (Playlist) برای یک هاب خاص"""
    db = get_db()
    query = """
        SELECT 
            pi.id as item_id, 
            t.title, 
            t.performer, 
            t.file_unique_id, 
            t.duration,
            pi.is_played,
            pi.created_at,
            u.first_name as sender_name,
            u.username as sender_username
        FROM playlist_items pi
        JOIN tracks t ON pi.track_id = t.id
        LEFT JOIN users u ON pi.added_by = u.id 
        WHERE pi.session_token = ? 
        ORDER BY pi.id ASC
    """
    try:
        rows = db.execute(query, (token,)).fetchall()
        queue = []
        for row in rows:
            sender = row["sender_name"] or row["sender_username"] or "Unknown"
            queue.append({
                "item_id": row["item_id"],
                "title": row["title"],
                "performer": row["performer"],
                "file_unique_id": row["file_unique_id"],
                "duration": row["duration"],
                "is_played": row["is_played"],
                "sender_name": sender
            })
        return jsonify(queue)
    except Exception as e:
        logger.error(f"Queue Fetch Error: {e}")
        return jsonify({'error': 'Internal Server Error', 'details': str(e)}), 500


@control_bp.route('/api/sync/time', methods=['GET'])
def sync_server_time():
    """
    ⚡️ Cristian's Algorithm NTP Endpoint (High Precision)
    ارائه زمان فوق‌دقیق سرور به کلاینت‌ها برای محاسبه میلی‌ثانیه‌ای RTT و کالیبره کردن ساعت محلی.
    """
    return jsonify({
        'server_time': time.time()
    })


# ==========================================
# ⚡️ PLAYBACK (state lives in core/services/playback.py)
# ==========================================

def sender_owns_hub(token):
    return playback.is_owner(token, telegram_user_id(request.headers.get('X-Telegram-Init-Data')))


@control_bp.route('/api/control/access/<token>')
def check_access(token):
    """The remote asks this first, to show controls only to the person who can use them."""
    return jsonify({'allowed': sender_owns_hub(token)})


@control_bp.route('/api/control/command', methods=['POST'])
def send_command():
    """Only the Hub owner, verified by Telegram's signature, controls playback."""
    data = request.get_json(silent=True) or {}
    token = data.get('token')
    if not token or not sender_owns_hub(token):
        return jsonify({'status': 'error', 'message': 'Only the Hub owner can control playback.'}), 403
    try:
        state = playback.command(token, data.get('action'), data.get('payload'))
    except ValueError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    return jsonify({'status': 'success', 'state': state})


@control_bp.route('/api/playback/ready', methods=['POST'])
def listener_ready():
    """A player with sound enabled is here: starts a Hub that has songs waiting but nothing playing."""
    state = playback.listener_ready((request.get_json(silent=True) or {}).get('token'))
    return jsonify(state) if state else (jsonify({'status': 'error'}), 404)


@control_bp.route('/api/playback/broken', methods=['POST'])
def report_broken():
    """A player could not load a song. Players aren't trusted, so the server tries it itself before skipping it."""
    from core.routes.stream import is_playable, resolve_track
    data = request.get_json(silent=True) or {}
    token = data.get('token')
    hub = playback.get_state(token)
    item = next((i for i in ((hub or {}).get('item'), (hub or {}).get('next')) if i and i['item_id'] == data.get('item_id')), None)
    if not item:
        return jsonify({'skipped': False})
    track = resolve_track(item['file_unique_id'])
    if track and is_playable(track):
        return jsonify({'skipped': False})
    playback.skip_broken(token, item['item_id'])
    return jsonify({'skipped': True})


@control_bp.route('/api/playback/length', methods=['POST'])
def report_length():
    """Real length of the current or next song, so every player moves on at the same moment."""
    data = request.get_json(silent=True) or {}
    try:
        playback.report_length(data.get('token'), int(data.get('item_id')), float(data.get('seconds')))
    except (TypeError, ValueError):
        return jsonify({'status': 'error'}), 400
    return jsonify({'status': 'ok'})

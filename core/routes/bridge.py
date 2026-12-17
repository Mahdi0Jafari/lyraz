# core/routes/bridge.py
"""Calls from the bot and worker containers to the web container, which holds the live connections."""

import json
import logging

from flask import Blueprint, jsonify, request

from core.services import playback
from core.services.hub_auth import is_internal
from core.sse import announcer

bridge_bp = Blueprint('bridge', __name__)
logger = logging.getLogger(__name__)


@bridge_bp.before_request
def require_internal_key():
    if not is_internal(request):
        return jsonify({'status': 'error'}), 403


@bridge_bp.route('/internal/announce', methods=['POST'])
def internal_announce():
    """Send an event to the players of one Hub."""
    message = (request.get_json(silent=True) or {}).get('message')
    if not message:
        return jsonify({'status': 'ignored'})
    try:
        event = json.loads(message.removeprefix('data:').strip())
        token = event['session_token']
    except (ValueError, KeyError, TypeError):
        return jsonify({'status': 'error', 'msg': 'Not a Hub event'}), 400
    announcer.announce(message, token)
    if event.get('type') == 'new_track':
        playback.queue_changed(token)
    return jsonify({'status': 'ok', 'broadcasted': True})


@bridge_bp.route('/internal/playback', methods=['POST'])
def internal_playback():
    """Playback command from the bot, which has already checked that the sender owns the Hub."""
    data = request.get_json(silent=True) or {}
    try:
        state = playback.command(data.get('token'), data.get('action'), data.get('payload'))
    except ValueError as e:
        return jsonify({'status': 'error', 'msg': str(e)}), 400
    if not state:
        return jsonify({'status': 'error', 'msg': 'Hub not found'}), 404
    return jsonify({'status': 'ok', 'state': state})

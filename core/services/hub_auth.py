# core/services/hub_auth.py
"""Who may control a Hub: Telegram's signed Mini App data for people, a shared key between our containers."""

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from core.config import Config

INIT_DATA_MAX_AGE = 24 * 3600
INTERNAL_HEADER = 'X-Lyraz-Internal'


def telegram_user_id(init_data):
    """
    Telegram id of the person who opened the Mini App, or None if the data isn't genuine.
    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data or not Config.BOT_TOKEN:
        return None
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = fields.pop('hash')
        check_string = '\n'.join(f'{k}={v}' for k, v in sorted(fields.items()))
        secret = hmac.new(b'WebAppData', Config.BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if time.time() - int(fields['auth_date']) > INIT_DATA_MAX_AGE:
            return None
        return int(json.loads(fields['user'])['id'])
    except (KeyError, ValueError, TypeError):
        return None


def internal_headers():
    """Headers for calls from the bot and worker to the web container."""
    key = hmac.new((Config.BOT_TOKEN or '').encode(), b'lyraz-internal', hashlib.sha256).hexdigest()
    return {INTERNAL_HEADER: key}


def is_internal(request):
    """/internal/* is reachable from the internet through the same domain, so it needs the key."""
    if not Config.BOT_TOKEN:
        return False
    received = request.headers.get(INTERNAL_HEADER, '')
    return hmac.compare_digest(received.encode(), internal_headers()[INTERNAL_HEADER].encode())

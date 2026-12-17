# core/services/playback.py
"""
Playback state of a Hub.

The server is the only source of truth: which song, where in it, playing or not, what comes next.
The Hub owner changes it through commands; players only follow it and never report a position back.

Position is stored as an anchor: the song is at `seek_position` at server time `sync_timestamp`.
The anchor can lie slightly in the future, so every player can load the song and start together.

Hubs without an owner (public artist Hubs) are "solo": every visitor controls their own player.
"""

import json
import logging
import random
import time

from core.models import get_db
from core.sse import announcer

logger = logging.getLogger(__name__)

# How far ahead a start is scheduled, so the command reaches every player before it is due
LEAD_READY = 0.6   # players already have the song (resume, seek, preloaded next song)
LEAD_LOAD = 1.8    # players still have to load it
# Players ask for the state at least every 20 s. This long without anyone asking = nobody is listening.
ABANDONED_AFTER = 90

# Real song lengths measured by players. The database value may come from Spotify and be seconds off.
_measured = {}
MAX_LENGTH_CORRECTION = 20

# file_unique_id -> time until which a song that could not be played is passed over
_broken = {}
BROKEN_FOR = 600


def is_broken(item):
    return _broken.get(item['file_unique_id'], 0) > time.time()


class Hub:
    def __init__(self, db, token):
        self.db = db
        self.token = token
        self.row = db.execute("""
            SELECT s.*, u.first_name AS host_name, u.telegram_id AS host_telegram_id
            FROM sessions s LEFT JOIN users u ON s.admin_id = u.id
            WHERE s.token = ?
        """, (token,)).fetchone()
        if not self.row:
            return
        row = self.row
        self.items = [dict(r) for r in db.execute("""
            SELECT pi.id AS item_id, pi.is_played, pi.track_id,
                   t.file_unique_id, t.title, t.performer, t.duration,
                   COALESCE(u.first_name, u.username) AS sender_name
            FROM playlist_items pi
            JOIN tracks t ON pi.track_id = t.id
            LEFT JOIN users u ON pi.added_by = u.id
            WHERE pi.session_token = ?
            ORDER BY pi.id
        """, (token,))]
        self.status = row['play_status'] if row['play_status'] in ('playing', 'paused') else 'stop'
        self.position = row['seek_position'] or 0.0
        self.anchor = row['sync_timestamp'] or 0.0
        self.shuffle = bool(row['shuffle'])
        self.repeat = row['repeat_mode'] or 'all'
        self.volume = 100 if row['hub_volume'] is None else row['hub_volume']
        self.version = row['state_version'] or 0
        self.next_id = row['next_item_id']
        self.current = self.find(row['current_item_id'])
        if not self.current and row['current_item_id'] is None and row['current_track_id']:
            # Hub was playing before item ids were stored
            self.current = next((i for i in self.items if i['track_id'] == row['current_track_id']), None)
        if not self.current and self.status != 'stop':
            self.status, self.position = 'stop', 0.0

    # --- Reading ---

    @property
    def mode(self):
        return 'solo' if self.row['admin_id'] is None and self.row['status'] == 'active' else 'hub'

    def find(self, item_id):
        return next((i for i in self.items if i['item_id'] == item_id), None)

    @staticmethod
    def length(item):
        return _measured.get(item['file_unique_id']) or item['duration'] or 0

    def position_at(self, now):
        position = self.position
        if self.status == 'playing':
            position += max(0.0, now - self.anchor)
        length = self.length(self.current) if self.current else 0
        return min(position, length) if length else position

    # --- Order of songs ---

    def pick_next(self, skip=False):
        """Song after the current one. `skip`: the owner pressed Next, which overrides repeat-one."""
        items = [i for i in self.items if not is_broken(i)]
        if not items:
            return None
        current_id = self.current['item_id'] if self.current else 0
        if self.repeat == 'one' and not skip and self.current in items:
            return self.current
        if self.shuffle:
            others = [i for i in items if i['item_id'] != current_id]
            pool = [i for i in others if not i['is_played']]
            if not pool and self.repeat != 'off':
                pool = others or items
            return random.choice(pool) if pool else None
        after = next((i for i in items if i['item_id'] > current_id), None)
        return after or (items[0] if self.repeat != 'off' else None)

    def refresh_next(self, keep=True):
        """Next song is decided ahead of time, so all players preload the same one."""
        chosen = self.find(self.next_id)
        current_id = self.current['item_id'] if self.current else None
        if keep and self.shuffle and self.repeat != 'one' and chosen and self.next_id != current_id:
            return
        chosen = self.pick_next()
        self.next_id = chosen['item_id'] if chosen else None

    # --- Changing ---

    def _set_played(self, item, value):
        item['is_played'] = value
        self.db.execute("UPDATE playlist_items SET is_played = ? WHERE id = ?", (value, item['item_id']))

    def start(self, item, at, status='playing'):
        if self.current and self.current is not item:
            self._set_played(self.current, 1)
        if item['is_played'] and all(i['is_played'] for i in self.items):
            for other in self.items:  # a new round of the whole queue
                self._set_played(other, 0)
        self.current = item
        self.status, self.position, self.anchor = status, 0.0, at
        self.refresh_next(keep=False)

    def stop(self):
        if self.current:
            self._set_played(self.current, 1)
        self.current = None
        self.status, self.position = 'stop', 0.0
        self.refresh_next(keep=False)

    def advance(self, now):
        """Move past songs that have ended. Returns True if anything changed."""
        changed = False
        while self.status == 'playing' and self.current:
            length = self.length(self.current)
            end = self.anchor + length - self.position
            if not length or end > now:
                break
            changed = True
            upcoming = self.find(self.next_id) or self.pick_next()
            if not upcoming:
                self.stop()
            elif now - end > ABANDONED_AFTER:
                self.start(upcoming, now, status='stop')  # waits for the next listener
            else:
                self.start(upcoming, end)
        return changed

    def save(self):
        self.version += 1
        self.db.execute("""
            UPDATE sessions
            SET play_status = ?, seek_position = ?, sync_timestamp = ?, current_item_id = ?, current_track_id = ?,
                next_item_id = ?, shuffle = ?, repeat_mode = ?, hub_volume = ?, state_version = ?,
                last_active_at = CURRENT_TIMESTAMP
            WHERE token = ?
        """, (
            self.status, self.position, self.anchor,
            self.current['item_id'] if self.current else None,
            self.current['track_id'] if self.current else None,
            self.next_id, int(self.shuffle), self.repeat, self.volume, self.version, self.token
        ))

    def to_dict(self):
        def public(item):
            return item and {
                'item_id': item['item_id'], 'file_unique_id': item['file_unique_id'],
                'title': item['title'], 'performer': item['performer'],
                'sender_name': item['sender_name'], 'duration': self.length(item),
            }
        return {
            'type': 'state', 'session_token': self.token, 'mode': self.mode, 'version': self.version,
            'server_now': time.time(), 'status': self.status,
            'position': self.position, 'anchor': self.anchor,
            'item': public(self.current), 'next': public(self.find(self.next_id)),
            'shuffle': self.shuffle, 'repeat': self.repeat, 'volume': self.volume,
            'count': len(self.items), 'waiting': sum(1 for i in self.items if not i['is_played']),
            'host': self.row['host_name'],
        }


def _change(token, action):
    """Run `action(hub, now)` in one write transaction; save and tell the players if it returns True."""
    db = get_db()
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        hub = Hub(db, token)
        if not hub.row:
            db.rollback()
            return None
        now = time.time()
        changed = False
        if hub.mode == 'hub':
            changed = hub.advance(now)
            changed = bool(action(hub, now)) or changed
        if changed:
            hub.save()
        db.commit()
    except Exception:
        db.rollback()
        raise
    state = hub.to_dict()
    if changed:
        announcer.announce(f"data: {json.dumps(state)}\n\n", token)
    return state


def get_state(token):
    """Current state, or None if the Hub doesn't exist."""
    hub = Hub(get_db(), token)
    if not hub.row:
        return None
    if hub.mode == 'hub' and hub.status == 'playing' and hub.current:
        length = hub.length(hub.current)
        if length and hub.anchor + length - hub.position <= time.time():
            # The song ended: move on inside a write transaction
            return _change(token, lambda hub, now: False)
    return hub.to_dict()


def is_owner(token, telegram_id):
    row = get_db().execute("""
        SELECT u.telegram_id FROM sessions s JOIN users u ON s.admin_id = u.id
        WHERE s.token = ? AND s.status = 'active'
    """, (token,)).fetchone()
    return bool(row and telegram_id and row['telegram_id'] == telegram_id)


# ==========================================
# Commands (callers check that the sender owns the Hub)
# ==========================================

def _play(hub, now, payload):
    if hub.status == 'playing' or not hub.items:
        return False
    if hub.status == 'paused':
        hub.status, hub.anchor = 'playing', now + LEAD_READY
        return True
    items = [i for i in hub.items if not is_broken(i)] or hub.items
    item = hub.current or next((i for i in items if not i['is_played']), items[0])
    hub.start(item, now + LEAD_LOAD)
    return True


def _pause(hub, now, payload):
    if hub.status != 'playing':
        return False
    hub.position, hub.status, hub.anchor = hub.position_at(now), 'paused', now
    return True


def _toggle(hub, now, payload):
    return (_pause if hub.status == 'playing' else _play)(hub, now, payload)


def _next(hub, now, payload):
    prepared = hub.find(hub.next_id) if hub.repeat != 'one' else None
    item = prepared or hub.pick_next(skip=True)
    if item:
        hub.start(item, now + (LEAD_READY if prepared else LEAD_LOAD))
    else:
        hub.stop()
    return True


def _prev(hub, now, payload):
    if not hub.items:
        return False
    current_id = hub.current['item_id'] if hub.current else 0
    before = [i for i in hub.items if i['item_id'] < current_id]
    hub.start(before[-1] if before else hub.items[-1], now + LEAD_LOAD)
    return True


def _jump(hub, now, payload):
    item = next((i for i in hub.items if payload in (i['item_id'], i['file_unique_id'])), None)
    if not item:
        return False
    hub.start(item, now + (LEAD_READY if item['item_id'] == hub.next_id else LEAD_LOAD))
    return True


def _seek(hub, now, payload):
    if not hub.current:
        return False
    length = hub.length(hub.current)
    target = max(0.0, float(payload))
    hub.position = min(target, max(0.0, length - 1)) if length else target
    hub.anchor = now + LEAD_READY
    return True


def _volume(hub, now, payload):
    hub.volume = max(0, min(100, int(float(payload))))
    return True


def _shuffle(hub, now, payload):
    hub.shuffle = bool(payload)
    hub.refresh_next(keep=False)
    return True


def _repeat(hub, now, payload):
    if payload not in ('off', 'all', 'one'):
        return False
    hub.repeat = payload
    hub.refresh_next(keep=False)
    return True


def _remove(hub, now, payload):
    item = hub.find(int(payload))
    if not item:
        return False
    if item is hub.current:
        following = hub.pick_next(skip=True)
        if following and following is not item:
            hub.start(following, now + LEAD_LOAD, status=hub.status)
        else:
            hub.stop()
    hub.db.execute("DELETE FROM playlist_items WHERE id = ?", (item['item_id'],))
    hub.items.remove(item)
    hub.refresh_next()
    return True


def _clear(hub, now, payload):
    hub.db.execute("DELETE FROM playlist_items WHERE session_token = ?", (hub.token,))
    hub.items = []
    hub.current, hub.next_id = None, None
    hub.status, hub.position = 'stop', 0.0
    return True


COMMANDS = {
    'play': _play, 'pause': _pause, 'toggle': _toggle, 'next': _next, 'prev': _prev, 'jump': _jump,
    'seek': _seek, 'volume': _volume, 'shuffle': _shuffle, 'repeat': _repeat,
    'remove': _remove, 'clear_queue': _clear,
}


def command(token, action, payload=None):
    """Raises ValueError for an unknown action or a bad payload."""
    if action not in COMMANDS:
        raise ValueError(f"Unknown action: {action}")
    try:
        return _change(token, lambda hub, now: COMMANDS[action](hub, now, payload))
    except (TypeError, OverflowError) as e:
        raise ValueError(str(e))


# ==========================================
# Events that aren't owner commands
# ==========================================

def queue_changed(token):
    """A song was added: work out what's next again. Starting an idle Hub is up to listener_ready()."""
    def action(hub, now):
        hub.refresh_next()
        return True
    return _change(token, action)


def listener_ready(token):
    """
    A player that can really make sound is here. Starts a Hub that has songs but was idle, so the
    first song isn't played to a screen nobody has unmuted yet. Never overrides the owner's pause.
    """
    def action(hub, now):
        if hub.status != 'stop' or not (hub.current or any(not i['is_played'] for i in hub.items)):
            return False
        return _play(hub, now, None)
    return _change(token, action)


def skip_broken(token, item_id):
    """The current or next song cannot be played (the caller made sure of that): go on without it."""
    def action(hub, now):
        item = hub.find(item_id)
        if not item or item_id not in (hub.next_id, hub.current and hub.current['item_id']):
            return False
        logger.warning(f"Hub {token}: '{item['title']}' cannot be played and is skipped")
        if len(_broken) > 5000:
            _broken.clear()
        _broken[item['file_unique_id']] = now + BROKEN_FOR
        if item is not hub.current:
            hub.refresh_next(keep=False)
        else:
            following = hub.pick_next(skip=True)
            if following:
                hub.start(following, now + LEAD_LOAD, status=hub.status)
            else:
                hub.stop()
        return True
    return _change(token, action)


def report_length(token, item_id, seconds):
    """Real length of a song, measured by a player. Bounded, because players aren't trusted."""
    def action(hub, now):
        item = hub.find(item_id)
        if not item or item_id not in (hub.next_id, hub.current and hub.current['item_id']):
            return False
        if item['file_unique_id'] in _measured or not 5 <= seconds <= 4 * 3600:
            return False
        if item['duration'] and abs(item['duration'] - seconds) > MAX_LENGTH_CORRECTION:
            logger.warning(f"Length of {item['file_unique_id']}: database {item['duration']}s, player {seconds}s")
            return False
        if len(_measured) > 20000:
            _measured.clear()
        _measured[item['file_unique_id']] = seconds
        return True
    return _change(token, action)

"""One small row per song request: what was asked, which steps ran, what was sent.

The row is opened in the bot and continued in the worker by id, so a wrong or
missing song can be traced end to end. Size is capped, see prune().
Logging must never break a download: every function swallows its own errors.
"""
import logging
import sqlite3
import time
from contextvars import ContextVar

from core.config import Config

logger = logging.getLogger(__name__)

KEEP_OK_DAYS = 30
KEEP_PROBLEM_DAYS = 120
MAX_ROWS = 30000
MAX_STEPS_CHARS = 1500

_current = ContextVar("request_log_id", default=None)
_last_prune = 0.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS song_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    user_id INTEGER,
    request TEXT,
    title TEXT,
    artist TEXT,
    duration INTEGER,
    steps TEXT DEFAULT '',
    result TEXT DEFAULT 'open',
    track_unique_id TEXT,
    sent_title TEXT,
    sent_artist TEXT,
    sent_duration INTEGER,
    seconds REAL
)
"""


def _run(sql, args=()):
    try:
        with sqlite3.connect(Config.DATABASE_URI, timeout=5) as conn:
            return conn.execute(sql, args).lastrowid
    except sqlite3.Error as err:
        logger.debug(f"request_log: {err}")
        return None


def start(user_id, request, title=None, artist=None, duration=None):
    """Open a row and make it current for this task. Returns its id."""
    prune()
    row_id = _run(
        "INSERT INTO song_requests (user_id, request, title, artist, duration) VALUES (?, ?, ?, ?, ?)",
        (user_id, str(request or "")[:300], title, artist, duration),
    )
    _current.set(row_id)
    return row_id


def current():
    return _current.get()


def resume(row_id):
    """Continue a row opened in another process. None means: do not log."""
    _current.set(row_id)


def wanted(title, artist, duration=None):
    if _current.get():
        _run("UPDATE song_requests SET title = ?, artist = ?, duration = ? WHERE id = ?",
             (title, artist, duration, _current.get()))


def step(text):
    """Append one short step. Costs nothing when no request is being logged."""
    row_id = _current.get()
    if row_id:
        line = " ".join(str(text).split())[:200]
        _run("UPDATE song_requests SET steps = substr(steps || ? || char(10), 1, ?) WHERE id = ?",
             (line, MAX_STEPS_CHARS, row_id))


def finish(result, track=None):
    """result: 'sent', 'search' or 'failed'."""
    row_id = _current.get()
    if not row_id:
        return
    track = dict(track or {})
    _run("""UPDATE song_requests SET result = ?, track_unique_id = ?, sent_title = ?, sent_artist = ?,
                sent_duration = ?, seconds = round((julianday('now') - julianday(created_at)) * 86400, 1)
            WHERE id = ?""",
         (result, track.get("file_unique_id"), track.get("title"), track.get("performer"),
          track.get("duration"), row_id))
    _current.set(None)


def prune():
    """Hourly at most: drop old rows, and keep the table under MAX_ROWS."""
    global _last_prune
    if time.time() - _last_prune < 3600:
        return
    _last_prune = time.time()
    _run("DELETE FROM song_requests WHERE created_at < datetime('now', ?) AND result IN ('sent', 'search')", (f"-{KEEP_OK_DAYS} days",))
    _run("DELETE FROM song_requests WHERE created_at < datetime('now', ?)", (f"-{KEEP_PROBLEM_DAYS} days",))
    _run("DELETE FROM song_requests WHERE id <= (SELECT MAX(id) FROM song_requests) - ?", (MAX_ROWS,))

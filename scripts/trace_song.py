"""Read-only: show everything the server knows about a song or a user's requests.

python /app/scripts/trace_song.py zakaria        part of a title or of the message
python /app/scripts/trace_song.py user:12345     last requests of one Telegram user id
python /app/scripts/trace_song.py failed         last requests that got no song
"""
import os
import sqlite3
import sys

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "instance", os.getenv("DB_NAME") or "database.db")


def main():
    needle = " ".join(sys.argv[1:]).strip()
    if len(needle) < 3:
        sys.exit(__doc__)
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    def show(name, sql, *args):
        print(f"--- {name} ---")
        try:
            for row in conn.execute(sql, args):
                print({key: value for key, value in dict(row).items() if value not in (None, "")})
        except sqlite3.Error as err:
            print("ERR", err)

    requests = "SELECT * FROM song_requests WHERE {} ORDER BY id DESC LIMIT 20"
    if needle.startswith("user:"):
        show("REQUESTS", requests.format("user_id = ?"), needle[5:])
        return
    if needle == "failed":
        show("REQUESTS", requests.format("result IN ('failed', 'open')"))
        return
    like = f"%{needle}%"
    show("REQUESTS", requests.format("title LIKE ?1 OR request LIKE ?1 OR sent_title LIKE ?1"), like)
    show("TRACKS", """SELECT id, title, performer, duration, file_size, youtube_id, spotify_id, is_tagged,
         file_unique_id, created_at FROM tracks WHERE title LIKE ? ORDER BY id DESC LIMIT 20""", like)
    show("CAMPAIGN_TRACKS", """SELECT title, artist, duration_seconds, spotify_url, youtube_id, status, error_msg
         FROM campaign_tracks WHERE title LIKE ? LIMIT 20""", like)


if __name__ == "__main__":
    main()

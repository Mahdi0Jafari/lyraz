#!/usr/bin/env python3
"""Count vault tracks added recently in production."""

import os
import sqlite3
from pathlib import Path

DB = Path("/app/instance") / os.getenv("DB_NAME", "database.db")


def main():
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    cols = [row[1] for row in conn.execute("PRAGMA table_info(tracks)")]
    print("TRACK_COLS", cols)
    ts = next((name for name in ("created_at", "inserted_at", "added_at") if name in cols), None)
    print("TS_COL", ts)
    print("TRACKS_TOTAL", conn.execute("SELECT COUNT(*) n FROM tracks").fetchone()["n"])
    print(
        "WITH_STORAGE",
        conn.execute(
            "SELECT COUNT(*) n FROM tracks WHERE storage_message_id IS NOT NULL"
        ).fetchone()["n"],
    )
    if ts:
        for label, expr in (
            ("1h", "-1 hour"),
            ("6h", "-6 hours"),
            ("24h", "-24 hours"),
            ("7d", "-7 days"),
        ):
            count = conn.execute(
                f"SELECT COUNT(*) n FROM tracks WHERE {ts} >= datetime('now', ?)",
                (expr,),
            ).fetchone()["n"]
            print(f"ADDED_{label}", count)

    print(
        "CAMPAIGN_DONE_6H",
        conn.execute(
            """
            SELECT COUNT(*) n FROM campaign_tracks
            WHERE status = 'completed'
              AND delivered_at >= datetime('now', '-6 hours')
            """
        ).fetchone()["n"],
    )
    print(
        "CAMPAIGN_DONE_24H",
        conn.execute(
            """
            SELECT COUNT(*) n FROM campaign_tracks
            WHERE status = 'completed'
              AND delivered_at >= datetime('now', '-24 hours')
            """
        ).fetchone()["n"],
    )
    print(
        "FAILED_NOW",
        conn.execute(
            "SELECT COUNT(*) n FROM campaign_tracks WHERE status = 'failed'"
        ).fetchone()["n"],
    )
    print(
        "ELIGIBLE_RESCUE",
        conn.execute(
            """
            SELECT COUNT(*) n FROM campaign_tracks
            WHERE status = 'failed'
              AND spotify_url IS NOT NULL
              AND instr(IFNULL(error_msg, ''), '[leech_miss]') = 0
              AND instr(IFNULL(error_msg, ''), '[leech_gave_up]') = 0
            """
        ).fetchone()["n"],
    )

    print("RECENT_TRACKS")
    select_ts = f", {ts}" if ts else ""
    rows = conn.execute(
        f"""
        SELECT id, title, performer, storage_message_id{select_ts}
        FROM tracks
        ORDER BY id DESC
        LIMIT 15
        """
    ).fetchall()
    for row in rows:
        print(dict(row))


if __name__ == "__main__":
    main()

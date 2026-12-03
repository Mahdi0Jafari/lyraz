#!/usr/bin/env python3
"""Count vault tracks added recently + queue/settings health in production."""

import os
import sqlite3
from pathlib import Path

DB = Path("/app/instance") / os.getenv("DB_NAME", "database.db")
QUEUE = Path("/app/instance") / "queue.db"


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

    print("--- QUEUE ---")
    for status in ("queued", "downloading", "completed", "failed", "skipped"):
        n = conn.execute(
            "SELECT COUNT(*) n FROM ingestion_logs WHERE status = ?",
            (status,),
        ).fetchone()["n"]
        print(f"INGEST_{status.upper()}", n)
    print(
        "INGEST_QUEUED_NOW",
        conn.execute(
            "SELECT COUNT(*) n FROM ingestion_logs WHERE status IN ('queued','downloading')"
        ).fetchone()["n"],
    )
    print(
        "ACTIVE_PLAYLIST_SOURCES",
        conn.execute(
            """
            SELECT COUNT(DISTINCT source) n FROM ingestion_logs
            WHERE source LIKE 'pl:%' AND status IN ('queued','downloading')
            """
        ).fetchone()["n"],
    )
    print(
        "ACTIVE_ARTIST_CAMPAIGNS",
        conn.execute(
            """
            SELECT COUNT(DISTINCT ac.id) n
            FROM artist_campaigns ac
            JOIN campaign_tracks ct ON ct.campaign_id = ac.id
            WHERE ac.status = 'processing' AND ct.status IN ('queued','downloading')
            """
        ).fetchone()["n"],
    )

    print("--- SETTINGS ---")
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if settings:
        keys = settings.keys()
        for key in (
            "autopilot_enabled",
            "crawler_enabled",
            "crawler_source",
            "crawler_max_tracks",
            "crawler_schedule_hour",
            "autopilot_target_goal",
            "userbot_enabled",
        ):
            if key in keys:
                print(key, settings[key])

    if QUEUE.exists():
        q = sqlite3.connect(str(QUEUE))
        try:
            print("HUEY_TASKS", q.execute("SELECT COUNT(*) n FROM task").fetchone()[0])
        except Exception as err:
            print("HUEY_TASKS_ERR", err)
        q.close()

    print("RECENT_TRACKS")
    select_ts = f", {ts}" if ts else ""
    rows = conn.execute(
        f"""
        SELECT id, title, performer, storage_message_id{select_ts}
        FROM tracks
        ORDER BY id DESC
        LIMIT 12
        """
    ).fetchall()
    for row in rows:
        print(dict(row))

    print("RECENT_INGEST")
    for row in conn.execute(
        """
        SELECT title, performer, source, status, created_at
        FROM ingestion_logs
        ORDER BY id DESC
        LIMIT 12
        """
    ):
        print(dict(row))


if __name__ == "__main__":
    main()

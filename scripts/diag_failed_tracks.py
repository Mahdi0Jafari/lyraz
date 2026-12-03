#!/usr/bin/env python3
"""One-shot prod diagnostic: summarize failed campaign_tracks + worker log hits."""

import collections
import os
import re
import sqlite3
from pathlib import Path

INSTANCE = Path("/app/instance")
DB = INSTANCE / os.getenv("DB_NAME", "database.db")
WORKER_LOG = Path("/app/logs/worker.log")


def bucket(msg: str) -> str:
    msg = (msg or "").strip() or "(empty)"
    if "[leech_miss]" in msg:
        return "leech_miss"
    if "[leech_gave_up]" in msg:
        return "leech_gave_up"
    if "rate-limited" in msg.lower():
        return "rate_limited"
    if "stayed silent" in msg.lower():
        return "stayed_silent"
    if "Sign in to confirm" in msg or "not a bot" in msg:
        return "youtube_botwall"
    if "DRM" in msg:
        return "drm"
    if "No audio file" in msg:
        return "no_audio"
    if "max_retries" in msg:
        return "max_retries"
    if "ERROR: [youtube]" in msg or "yt-dlp" in msg.lower():
        return "ytdlp_error"
    cleaned = re.sub(r"\[leech_[^\]]+\]", "", msg)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:90] or "(empty)"


def main():
    print("DB", DB, "exists", DB.exists(), "size", DB.stat().st_size if DB.exists() else 0)
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row

    failed = conn.execute(
        "SELECT COUNT(*) n FROM campaign_tracks WHERE status = 'failed'"
    ).fetchone()["n"]
    with_sp = conn.execute(
        "SELECT COUNT(*) n FROM campaign_tracks WHERE status = 'failed' AND spotify_url IS NOT NULL"
    ).fetchone()["n"]
    print("FAILED_TOTAL", failed, "WITH_SPOTIFY", with_sp)

    rows = conn.execute(
        """
        SELECT title, artist, error_msg, youtube_id, spotify_url
        FROM campaign_tracks
        WHERE status = 'failed'
        ORDER BY id DESC
        LIMIT 100
        """
    ).fetchall()

    counts = collections.Counter(bucket(r["error_msg"]) for r in rows)
    print("--- ERROR_BUCKETS (last 100 failed) ---")
    for key, value in counts.most_common():
        print(f"{value:4d}  {key}")

    print("--- SAMPLE_ROWS ---")
    for row in rows[:30]:
        msg = (row["error_msg"] or "")[:160].replace("\n", " ")
        print(
            f"{(row['title'] or '')[:40]} | {(row['artist'] or '')[:25]} | "
            f"yt={bool(row['youtube_id'])} sp={bool(row['spotify_url'])} | {msg}"
        )

    print("--- WORKER_LOG_TAIL ---")
    print(
        "worker.log exists",
        WORKER_LOG.exists(),
        "size",
        WORKER_LOG.stat().st_size if WORKER_LOG.exists() else 0,
    )
    if WORKER_LOG.exists():
        lines = WORKER_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        keys = (
            "RescueEngine",
            "LeechEngine",
            "Failed",
            "rate-limited",
            "stayed silent",
            "Worker Task Failed",
            "ERROR: [youtube]",
            "Successfully cloud-leeched",
            "Rescued",
        )
        hits = [line for line in lines if any(key in line for key in keys)]
        for line in hits[-60:]:
            print(line)


if __name__ == "__main__":
    main()

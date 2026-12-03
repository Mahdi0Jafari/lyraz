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

    all_msgs = conn.execute(
        "SELECT error_msg FROM campaign_tracks WHERE status = 'failed'"
    ).fetchall()
    counts = collections.Counter(bucket(r["error_msg"]) for r in all_msgs)
    print("--- ERROR_BUCKETS (all failed) ---")
    for key, value in counts.most_common(40):
        print(f"{value:5d}  {key}")

    mark_counts = collections.Counter()
    for (msg,) in all_msgs:
        msg = msg or ""
        for mark in (
            "[leech_miss]",
            "[leech_gave_up]",
            "[leech_silent:",
            "[leech_at:",
            "[leech_tries:",
            "[max_retries]",
        ):
            if mark.rstrip(":") in msg or msg.find(mark) >= 0:
                mark_counts[mark.rstrip(":")] += 1
    print("--- LEECH/MAX MARKS ---")
    for key, value in mark_counts.most_common():
        print(f"{value:5d}  {key}")

    print("--- RECENT NON-MAX_RETRY SAMPLES ---")
    rows = conn.execute(
        """
        SELECT title, artist, error_msg, youtube_id, spotify_url
        FROM campaign_tracks
        WHERE status = 'failed'
          AND instr(IFNULL(error_msg, ''), '[max_retries]') = 0
        ORDER BY id DESC
        LIMIT 40
        """
    ).fetchall()
    if not rows:
        print("(none)")
    for row in rows:
        msg = (row["error_msg"] or "")[:180].replace("\n", " ")
        print(
            f"{(row['title'] or '')[:40]} | {(row['artist'] or '')[:25]} | "
            f"yt={bool(row['youtube_id'])} sp={bool(row['spotify_url'])} | {msg}"
        )

    print("--- RESCUE-ELIGIBLE (failed, has spotify, no miss/gave_up, cool or never leeched) ---")
    eligible = conn.execute(
        """
        SELECT COUNT(*) n FROM campaign_tracks
        WHERE status = 'failed'
          AND spotify_url IS NOT NULL
          AND instr(IFNULL(error_msg, ''), '[leech_miss]') = 0
          AND instr(IFNULL(error_msg, ''), '[leech_gave_up]') = 0
        """
    ).fetchone()["n"]
    print("eligible_rough", eligible)

    print("--- LOG FILES ---")
    log_dir = Path("/app/logs")
    if log_dir.exists():
        for path in sorted(log_dir.glob("*")):
            print(path.name, path.stat().st_size)
    keys = (
        "RescueEngine",
        "LeechEngine",
        "stayed silent",
        "rate-limited",
        "Successfully cloud-leeched",
        "Rescued",
        "Worker Task Failed",
        "ERROR: [youtube]",
    )
    for name in ("worker.log", "bot.log", "web.log"):
        path = log_dir / name
        print(f"--- {name} hits ---")
        if not path.exists():
            print("(missing)")
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        hits = [line for line in lines if any(key in line for key in keys)]
        print("hit_count", len(hits), "of", len(lines))
        for line in hits[-40:]:
            print(line)


if __name__ == "__main__":
    main()

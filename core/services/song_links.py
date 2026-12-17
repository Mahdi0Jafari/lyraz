"""Find the exact song on Deezer and Spotify, so the Telegram bots get a link they can serve.

Order of trust: ISRC (the recording's own id), then title + artist + length.
"""
import logging

import requests

from core.services.matching import check, is_known

logger = logging.getLogger(__name__)
_session = requests.Session()


def _deezer(path, **params):
    """One quick try without a key: a user is waiting."""
    try:
        resp = _session.get(f"https://api.deezer.com/{path}", params=params, timeout=6)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"Deezer lookup failed: {e}")
        return {}
    if data.get("error"):
        logger.info(f"Deezer answered {data['error']} for {path}")
        return {}
    return data


def _link(track):
    return f"https://www.deezer.com/track/{track['id']}"


def deezer_url(title, artist, duration=None, isrc=None):
    """Deezer link of exactly this recording, or None."""
    if isrc:
        track = _deezer(f"track/isrc:{isrc}")
        if track.get("id"):
            return _link(track)
    if not is_known(title) or not is_known(artist):
        return None
    best, best_score = None, 0
    for track in _deezer("search", q=f"{artist} {title}", limit=15).get("data") or []:
        ok, score, _ = check(title, artist, duration, track.get("title"),
                             (track.get("artist") or {}).get("name"), track.get("duration"))
        if ok and score > best_score:
            best, best_score = track, score
    return _link(best) if best else None


def find_links(title, artist, duration=None, spotify_url=None):
    """Yield (service, url) one at a time; the next lookup runs only if it is needed."""
    from core.services.spotify_extractor import spotify_extractor
    isrc = spotify_extractor.track_isrc(spotify_url) if spotify_url else None
    url = deezer_url(title, artist, duration, isrc)
    if url:
        yield "deezer", url
    if not spotify_url:
        url = spotify_extractor.find_track_url(title, artist, duration)
        if url:
            yield "spotify", url

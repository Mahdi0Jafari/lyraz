"""Decide whether a found file is really the song that was asked for.

One rule set for every source (vault, Telegram bots, YouTube, SoundCloud), so a
wrong song cannot slip in through the one place that forgot to check.
"""
import re
import unicodedata
from difflib import SequenceMatcher

# SoundCloud and Deezer give 30 seconds of songs they do not give away.
PREVIEW_SECONDS = 31
UNKNOWN = {"", "unknown", "unknown artist", "unknown track", "youtube track", "track"}
# Two recordings that differ in one of these are different songs for the listener.
_VERSION_WORDS = {
    "remix", "live", "slowed", "reverb", "sped", "nightcore", "karaoke", "instrumental", "cover",
    "acoustic", "mashup", "reaction", "8d", "unplugged", "demo", "boosted",
    "teaser", "preview", "snippet", "ai", "تیزر",
    "ریمیکس", "اجرای", "زنده", "بیکلام", "کاور",
}
_NOISE = {
    "official", "video", "audio", "music", "lyrics", "lyric", "lyrical", "hd", "hq", "4k", "mv", "clip", "visualizer",
    "remaster", "remastered", "explicit", "version", "original", "topic", "vevo", "ft", "feat", "featuring",
    "prod", "by", "the", "and", "new", "song", "full", "320", "128", "mp3",
    "آهنگ", "موزیک", "ویدیو", "ویدئو", "رسمی", "جدید", "دانلود", "کلیپ",
}
# Channel names carry these; the singer's name does not need them.
_CHANNEL_WORDS = {"the", "band", "topic", "music", "official", "vevo", "records", "channel", "tv"}
_YEAR = re.compile(r"(?:19|20)\d\d")
_FEAT = re.compile(r"[\(\[]\s*(?:feat|ft|featuring|with|prod)\b.*?[\)\]]|\b(?:feat|ft|featuring)\b\.?.*$", re.I)
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|;|/|،|\bx\b|\bfeat\b\.?|\bft\b\.?|\band\b|\bvs\b\.?)\s*", re.I)
_PERSIAN = re.compile(r"[؀-ۿ]")
_LATIN = re.compile(r"[a-z]")

_FA_SOUND = {
    "ب": "b", "پ": "p", "ت": "t", "ط": "t", "ث": "s", "س": "s", "ص": "s", "ج": "j", "ژ": "j", "چ": "c",
    "خ": "x", "د": "d", "ذ": "z", "ز": "z", "ض": "z", "ظ": "z", "ر": "r", "ش": "$", "غ": "q", "ق": "q",
    "ف": "f", "ک": "k", "گ": "g", "ل": "l", "م": "m", "ن": "n",
}
_EN_PAIRS = (("kh", "x"), ("gh", "q"), ("sh", "$"), ("ch", "c"), ("zh", "j"), ("ph", "f"), ("ck", "k"))


def _fold(text):
    text = unicodedata.normalize("NFKD", str(text or "")).casefold()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.replace("ي", "ی").replace("ك", "ک").replace("‌", " ").replace("'", "").replace("’", "")


def _words(text):
    return [word for word in re.findall(r"[^\W_]+", _fold(text)) if word]


def _spelling(word):
    """Level common Persian-in-Latin spellings: Sasy/Sasi, Raaz/Raz, Eshgh/Eshq."""
    for old, new in (("oo", "u"), ("ou", "u"), ("ee", "i"), ("gh", "q"), ("ph", "f"), ("ck", "k"), ("y", "i"), ("w", "v")):
        word = word.replace(old, new)
    return re.sub(r"(.)\1+", r"\1", word)


def _sound(word):
    """Consonants only, so زکریا and Zakaria compare equal."""
    word = "".join(_words(word))
    if _PERSIAN.search(word):
        return "".join(_FA_SOUND.get(ch, "") for ch in word)
    for old, new in _EN_PAIRS:
        word = word.replace(old, new)
    word = re.sub(r"(.)\1+", r"\1", word)
    return re.sub(r"[^bcdfgjklmnpqrstxz$]", "", word)


def _same_word(a, b):
    a, b = _spelling(a), _spelling(b)
    if a == b:
        return True
    return min(len(a), len(b)) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.8


def _has(word, words):
    return any(_same_word(word, other) for other in words)


def _scripts_differ(a, b):
    a, b = _fold(a), _fold(b)
    return bool(_PERSIAN.search(a)) != bool(_PERSIAN.search(b)) and bool(_LATIN.search(a)) != bool(_LATIN.search(b))


def is_known(text):
    return _fold(text).strip() not in UNKNOWN


def _split_title(title, artist):
    """'Sasy - Zakaria (Official Video)' -> ('Zakaria (Official Video)', 'Sasy')."""
    parts = re.split(r"\s+[-–—|]\s+", str(title or ""), maxsplit=1)
    if len(parts) != 2 or not all(_words(part) for part in parts):
        return title, artist
    left, right = parts
    known = [name for name in artists(artist)]
    if any(_artist_in(name, left) for name in known) or not is_known(artist):
        return right, artist if is_known(artist) else left
    if any(_artist_in(name, right) for name in known):
        return left, artist
    return title, artist


def artists(artist):
    return [name for name in _ARTIST_SPLIT.split(str(artist or "")) if name and is_known(name)]


def _artist_in(name, text):
    words = [word for word in _words(name) if word not in _CHANNEL_WORDS] or _words(name)
    found = _words(text)
    if words and all(_has(word, found) for word in words):
        return True
    # Same singer written in the other alphabet.
    persian = bool(_PERSIAN.search(_fold(name)))
    other = [word for word in found if bool(_PERSIAN.search(word)) != persian]
    sounds = [sound for sound in map(_sound, words) if len(sound) >= 2]
    heard = {_sound(word) for word in other} | {_sound(" ".join(other))}
    return bool(sounds) and all(sound in heard for sound in sounds)


def _core(title, artist):
    skip = set(_words(artist))
    words = [word for word in _words(_FEAT.sub(" ", str(title or "")))]
    core = [word for word in words if word not in _NOISE and word not in _VERSION_WORDS and not _YEAR.fullmatch(word)]
    without_artist = [word for word in core if word not in skip]
    return without_artist or core or words


def _version(title):
    return {word for word in _words(title) if word in _VERSION_WORDS}


def check(want_title, want_artist, want_duration, got_title, got_artist, got_duration, credit="artist"):
    """Return (ok, score 0-100, short reason). Unknown details never count as proof.

    credit says what to do when the file names another artist and the wanted one is
    only in its title ("Zakaria (Sasy)" by Amard Band is a cover):
      artist - refuse; the source names real artists (Spotify, Deezer, vault, bot files)
      length - the name is an uploader; accept only the very same length
      link   - the file answers this exact link; accept
    """
    want_title, want_artist = _split_title(want_title, want_artist)
    if not is_known(want_title):
        return False, 0, "wanted title unknown"
    if not is_known(got_title):
        return False, 0, "file has no title"

    got_text = f"{got_title} {got_artist or ''}"
    if is_known(want_artist):
        got_title, _ = _split_title(got_title, want_artist)
    diff = None
    if want_duration and got_duration:
        diff = abs(float(want_duration) - float(got_duration))

    if _version(want_title) != _version(got_title):
        return False, 0, "different version"

    names = artists(want_artist)
    artist_ok = any(_artist_in(name, got_text) for name in names)
    if names and not artist_ok:
        return False, 0, "different artist"

    credited = not names or not is_known(got_artist) or any(_artist_in(name, got_artist) for name in names)
    if not credited and (credit == "artist" or (credit == "length" and (diff is None or diff > 3))):
        return False, 0, "by another artist"

    if _scripts_differ(want_title, got_title):
        strip = " ".join(_core(got_title, f"{want_artist} {got_artist or ''}"))
        a, b = _sound(" ".join(_core(want_title, want_artist))), _sound(strip)
        same = len(a) >= 2 and (a == b or (len(a) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.8))
        if not same:
            return False, 0, "different title"
        extra = 0
    else:
        want = _core(want_title, want_artist)
        got = _core(got_title, f"{want_artist} {got_artist or ''}")
        if not all(_has(word, got) for word in want):
            return False, 0, "different title"
        # "Zakaria | ساسی - زکریا" repeats the name in the other alphabet; that is not an extra word.
        echo = {_sound(word) for word in want + _words(want_artist)}
        persian = bool(_PERSIAN.search(_fold(want_title)))
        extra = sum(1 for word in got if not _has(word, want)
                    and not (bool(_PERSIAN.search(word)) != persian and _sound(word) in echo))

    # Extra words may just be an uploader's decoration, or a different song ("Raaz" / "Raaz o Niaz").
    # Only a matching length settles that; the same goes for a song whose artist we do not know.
    if (extra or not names) and (diff is None or diff > 5):
        return False, 0, "title only partly matches" if extra else "artist unknown"
    if diff is not None and diff > 45:
        return False, 0, f"length off by {int(diff)}s"
    if diff is None and got_duration and 20 <= float(got_duration) <= PREVIEW_SECONDS:
        return False, 0, "probably a preview"

    score = 100 - min(extra, 4) * 5 - (0 if credited else 8) - (10 if diff is None else int(min(diff, 45)))
    return True, score, "ok"


def is_same_song(*args, **kwargs):
    return check(*args, **kwargs)[0]

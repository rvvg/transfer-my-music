"""Shared helpers: cache paths, environment loading, matching and transliteration."""

import os
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

def _cache_dir() -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    current = root / "transfer-my-music"
    legacy = root / "yandex2spotify"
    if current.exists():
        return current
    if legacy.exists():
        try:
            legacy.rename(current)  # one-time migration from the old project name
        except OSError:
            pass
    return current if current.exists() else legacy


CACHE = _cache_dir()

_NOISE = re.compile(
    r"(?i)\b(feat\.?|ft\.?|featuring|with|prod\.?|\d{4}\s+remaster(ed)?(\s+version)?|"
    r"remaster(ed)?(\s+version)?(\s+\d{4})?|deluxe|bonus track|album version|single version|"
    r"radio edit|mono|stereo)\b"
)
_SUFFIX = re.compile(
    r"(?i)\s+-\s+((\d{4}\s+)?remaster(ed)?(\s+version)?(\s+\d{4})?|album version|"
    r"single version|mono|stereo|bonus track)\s*$"
)

# Simple transliteration: "Мумий Тролль" and "Mumiy Troll" should match.
_CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya", "і": "i", "ї": "yi", "є": "ye", "ґ": "g", "ў": "u",
}


def translit(s: str) -> str:
    return "".join(_CYR.get(ch, ch) for ch in s)


def has_cyrillic(s: str) -> bool:
    return any("\u0400" <= ch <= "\u04FF" for ch in s)


def text_ratio(a: str, b: str) -> float:
    """Compare both as-is and after transliteration: "Ультиматум" ↔ "Ultimatum"."""
    ratio = SequenceMatcher(None, a, b).ratio()
    ta, tb = translit(a), translit(b)
    if ta != a or tb != b:
        ratio = max(ratio, SequenceMatcher(None, ta, tb).ratio())
    return ratio


def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower().replace("ё", "е").replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s)).strip()


def clean_title(s: str) -> str:
    """Remove only noise ("feat.", "Remastered"), not "Live"/"Remix"."""
    s = re.sub(r"[\(\[].*?[\)\]]", lambda m: "" if _NOISE.search(m.group()) else m.group(), s or "")
    dup = re.match(r"(?is)^(.+?)\s*[\(\[]\s*(.+?)\s*[\)\]]\s*$", s)
    if dup and dup.group(1).strip().lower() == dup.group(2).strip().lower():
        s = dup.group(1)  # "Ultimatum (Ultimatum)" → "Ultimatum"
    return normalize(_SUFFIX.sub("", s))


def artist_match(left: list[str], right: list[str]) -> bool:
    for a in left:
        for b in right:
            if not a or not b:
                continue
            if a == b or f" {a} " in f" {b} " or f" {b} " in f" {a} ":
                return True
            ta, tb = translit(a), translit(b)
            if ta == tb or f" {ta} " in f" {tb} " or f" {tb} " in f" {ta} ":
                return True
            if SequenceMatcher(None, ta, tb).ratio() >= 0.82:
                return True
    return False


def track_key(name: str, artists: list[str]) -> str:
    return f"{normalize(name)}|{normalize(artists[0]) if artists else ''}"


def pick_match(source: dict, items: list[dict]):
    """Pick the best catalog candidate for a common track dict.

    Candidates use the shape:
        {"videoId", "title", "duration_seconds", "artists": [{"name"}], "resultType"}
    """
    title = clean_title(source.get("name") or "")
    artists = [normalize(a.get("name", "")) for a in source.get("artists") or []]
    raw_artists = [a.get("name", "") for a in source.get("artists") or []]
    duration = source.get("duration_ms") or 0
    best, best_score = None, 0.0
    candidates = []

    for item in items:
        if not item or not item.get("videoId"):
            continue
        if item.get("resultType") not in (None, "song"):
            continue
        candidate_title = clean_title(item.get("title") or "")
        if not candidate_title:
            continue
        ratio = text_ratio(title, candidate_title)
        candidate_artists = [normalize(a.get("name", "")) for a in item.get("artists") or []]
        raw_candidate_artists = [a.get("name", "") for a in item.get("artists") or []]
        candidate_duration = (item.get("duration_seconds") or 0) * 1000
        diff = abs(candidate_duration - duration) if duration and candidate_duration else 0
        candidates.append((item, ratio, diff, raw_candidate_artists))

        if artists:
            ok = artist_match(artists, candidate_artists) and (
                ratio >= 0.82 or (ratio >= 0.62 and diff <= 8000)
            )
        else:
            ok = ratio >= 0.9
        if not ok:
            continue

        score = ratio - min(diff, 60000) / 60000 * 0.15
        if item.get("videoType") == "MUSIC_VIDEO_TYPE_ATV":
            score += 0.01
        if best is None or score > best_score:
            best, best_score = item, score

    if best:
        return best

    # Fallback for transliterated/translated names: exact title and same duration,
    # when at least one side is Cyrillic. Western covers do not qualify.
    for item, ratio, diff, raw_candidate_artists in candidates:
        if ratio >= 0.93 and diff <= 5000 and any(
            has_cyrillic(name) for name in raw_artists + raw_candidate_artists
        ):
            return item
    return None


def dedupe_tracks(tracks: list[dict]) -> list[dict]:
    unique, seen = [], set()
    for track in tracks:
        key = track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []])
        if key in seen:
            continue
        seen.add(key)
        unique.append(track)
    return unique


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def self_test() -> None:
    assert normalize("Ёлка, Люби меня!") == "елка люби меня"
    assert clean_title("Song (feat. Bob)") == "song"
    assert clean_title("Song - Remastered 2011") == "song"
    assert clean_title("Song - 2006 Remaster") == "song"
    assert clean_title("Song (2006 Remaster)") == "song"
    assert clean_title("Song - Live") == "song live"
    assert clean_title("Ultimatum (Ultimatum)") == "ultimatum"
    assert not artist_match(["queen"], ["queens of the stone age"])
    assert artist_match(["мумий тролль"], ["mumiy troll"])
    assert text_ratio("ультиматум", "ultimatum") > 0.95

    source = {"name": "Karma Police", "duration_ms": 238000,
              "artists": [{"name": "Radiohead"}]}
    items = [
        {"videoId": "1", "title": "Karma Police", "duration_seconds": 237,
         "artists": [{"name": "Radiohead"}], "resultType": "song",
         "videoType": "MUSIC_VIDEO_TYPE_ATV"},
        {"videoId": "2", "title": "Karma Police - Live", "duration_seconds": 400,
         "artists": [{"name": "Radiohead"}], "resultType": "song"},
        {"videoId": "3", "title": "Karma Police", "duration_seconds": 237,
         "artists": [{"name": "Cover Band"}], "resultType": "song"},
        {"videoId": "4", "title": "Creep", "duration_seconds": 238,
         "artists": [{"name": "Radiohead"}], "resultType": "song"},
    ]
    assert pick_match(source, items)["videoId"] == "1"
    assert pick_match({**source, "artists": [{"name": "Nobody"}]}, items) is None

    dolphin = {"name": "Яблоки", "duration_ms": 208000, "artists": [{"name": "Dolphin"}]}
    dolphin_items = [{
        "videoId": "d", "title": "Яблоки", "duration_seconds": 208,
        "artists": [{"name": "Дельфин"}], "resultType": "song",
    }]
    assert pick_match(dolphin, dolphin_items)["videoId"] == "d"
    print("common self-test ok")

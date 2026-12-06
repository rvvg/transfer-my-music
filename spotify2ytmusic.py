#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["ytmusicapi>=1.12", "spotipy>=2.26", "yandex-music>=3"]
# ///
"""Transfer liked tracks or playlists to a YouTube Music playlist.

Run:  uv run spotify2ytmusic.py --source both --dry-run
      uv run spotify2ytmusic.py --source both
"""

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from types import SimpleNamespace

import requests
from spotipy.oauth2 import SpotifyOAuth
from ytmusicapi import OAuthCredentials, YTMusic
from ytmusicapi.exceptions import YTMusicError

from yandex2spotify import SpotifyQuotaError, fetch_yandex_likes, yandex_auth

API = "https://api.spotify.com/v1"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "yandex2spotify"
CHUNK = 100  # video IDs per YouTube Music request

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


def text_ratio(a: str, b: str) -> float:
    """Compare both as-is and after transliteration: "Ультиматум" ↔ "Ultimatum"."""
    ratio = SequenceMatcher(None, a, b).ratio()
    ta, tb = translit(a), translit(b)
    if ta != a or tb != b:
        ratio = max(ratio, SequenceMatcher(None, ta, tb).ratio())
    return ratio


def has_cyrillic(s: str) -> bool:
    return any("\u0400" <= ch <= "\u04FF" for ch in s)


# ---------- matching ----------

def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower().replace("ё", "е").replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s)).strip()


def clean_title(s: str) -> str:
    """Remove only noise ("feat.", "Remastered"), not "Live"/"Remix"."""
    s = re.sub(r"[\(\[].*?[\)\]]", lambda m: "" if _NOISE.search(m.group()) else m.group(), s or "")
    dup = re.match(r"(?is)^(.+?)\s*[\(\[]\s*(.+?)\s*[\)\]]\s*$", s)
    if dup and dup.group(1).strip().lower() == dup.group(2).strip().lower():
        s = dup.group(1)  # «Ultimatum (Ultimatum)» → «Ultimatum»
    return normalize(_SUFFIX.sub("", s))


def artist_match(spotify_artists: list[str], youtube_artists: list[str]) -> bool:
    for a in spotify_artists:
        for b in youtube_artists:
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


def pick_match(src: dict, items: list[dict]):
    """Best YouTube Music search result or None."""
    title = clean_title(src.get("name") or "")
    artists = [normalize(a.get("name", "")) for a in src.get("artists") or []]
    raw_artists = [a.get("name", "") for a in src.get("artists") or []]
    dur = src.get("duration_ms") or 0
    best, best_score = None, 0.0
    candidates = []

    for item in items:
        if not item or not item.get("videoId"):
            continue
        if item.get("resultType") not in (None, "song"):
            continue
        stitle = clean_title(item.get("title") or "")
        if not stitle:
            continue
        ratio = text_ratio(title, stitle)
        sartists = [normalize(a.get("name", "")) for a in item.get("artists") or []]
        raw_sartists = [a.get("name", "") for a in item.get("artists") or []]
        sdur = (item.get("duration_seconds") or 0) * 1000
        diff = abs(sdur - dur) if dur and sdur else 0
        candidates.append((item, ratio, diff, raw_sartists))

        if artists:
            ok = artist_match(artists, sartists) and (ratio >= 0.82 or (ratio >= 0.62 and diff <= 8000))
        else:
            ok = ratio >= 0.9
        if not ok:
            continue

        score = ratio - min(diff, 60000) / 60000 * 0.15
        if item.get("videoType") == "MUSIC_VIDEO_TYPE_ATV":
            score += 0.01  # prefer the official audio track on ties
        if best is None or score > best_score:
            best, best_score = item, score

    if best:
        return best

    # Fallback for transliterated/translated names: exact title and same duration,
    # when at least one side is Cyrillic. Western covers do not qualify.
    for item, ratio, diff, raw_sartists in candidates:
        if ratio >= 0.93 and diff <= 5000 and any(has_cyrillic(x) for x in raw_artists + raw_sartists):
            return item
    return None


# ---------- Spotify ----------

def spotify(path: str, **params):
    for attempt in range(6):
        token = auth.get_access_token(as_dict=False)
        r = requests.get(
            f"{API}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=30,
        )
        if r.status_code == 429:
            retry = int(r.headers.get("Retry-After") or 1)
            if retry > 600:
                raise SpotifyQuotaError(retry)
            time.sleep(retry + 1)
            continue
        if r.status_code == 401 and attempt == 0:
            (CACHE / "spotify_token.json").unlink(missing_ok=True)
            continue
        if r.status_code >= 500:
            time.sleep(2**attempt)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def fetch_spotify_liked() -> list[dict]:
    tracks, seen, offset = [], set(), 0
    while True:
        page = spotify("/me/tracks", limit=50, offset=offset)
        for item in page.get("items") or []:
            t = item.get("track") or {}
            if t.get("id") and t.get("name") and t["id"] not in seen:
                seen.add(t["id"])
                tracks.append(t)
        if not page.get("next"):
            return tracks
        offset += 50


def yandex_to_common(track) -> dict:
    """Convert a yandex-music track to the same shape as a Spotify track."""
    return {
        "name": track.title or "",
        "artists": [{"name": a.name or ""} for a in track.artists or []],
        "duration_ms": track.duration_ms or 0,
    }


# ---------- YouTube Music ----------

def find_auth_file() -> Path | None:
    names = ["browser.json", "oauth.json"]
    candidates = [os.environ.get("YT_AUTH"), *(str(Path(__file__).parent / n) for n in names), *(str(Path.cwd() / n) for n in names)]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return None


def ytmusic_client() -> YTMusic:
    path = find_auth_file()
    if not path:
        sys.exit(
            "YouTube Music is not authenticated.\n"
            "Run `uvx ytmusicapi browser` (browser.json) or `uvx ytmusicapi oauth` (oauth.json)."
        )

    creds = None
    data = json.loads(path.read_text())
    if "refresh_token" in data and "cookie" not in data:
        client_id = os.environ.get("YT_CLIENT_ID")
        client_secret = os.environ.get("YT_CLIENT_SECRET")
        if not client_id or not client_secret:
            sys.exit("oauth.json requires YT_CLIENT_ID and YT_CLIENT_SECRET (see README).")
        creds = OAuthCredentials(client_id=client_id, client_secret=client_secret)

    try:
        yt = YTMusic(str(path), oauth_credentials=creds)
        yt.get_account_info()
    except Exception as e:
        sys.exit(f"Could not sign in to YouTube Music ({path.name}): {e}")
    return yt


def ensure_playlist(yt: YTMusic, name: str, create: bool = True) -> tuple[str | None, bool]:
    playlists = yt.get_library_playlists(limit=None) or []
    for p in playlists:
        if not p.get("owned", True):
            continue
        if p.get("playlistId") == name or (p.get("title") or "").lower() == name.lower():
            return p["playlistId"], False

    if not create:
        return None, False

    playlist_id = yt.create_playlist(name, "Transferred by transfer-my-music", privacy_status="PRIVATE")
    if not isinstance(playlist_id, str):
        sys.exit(f"YouTube Music did not create the playlist: {playlist_id}")
    print(f"Created YouTube Music playlist: {name}", file=sys.stderr)
    return playlist_id, True


def list_youtube_playlists() -> list[dict]:
    yt = ytmusic_client()
    playlists = yt.get_library_playlists(limit=None) or []
    for playlist in playlists:
        print(f"{playlist.get('title')} — {playlist.get('playlistId')} ({playlist.get('count')})")
    return playlists


def _youtube_tracks(data: dict) -> list[dict]:
    return [
        {
            "name": track.get("title") or "",
            "artists": [{"name": a.get("name", "")} for a in track.get("artists") or []],
            "duration_ms": (track.get("duration_seconds") or 0) * 1000,
        }
        for track in data.get("tracks") or []
        if track.get("videoId")
    ]


def read_youtube_liked() -> list[dict]:
    yt = ytmusic_client()
    print("Reading YouTube Music liked songs...", file=sys.stderr)
    data = yt.get_liked_songs(limit=10000)
    tracks = _youtube_tracks(data)
    print(f"Tracks in YouTube Music: {len(tracks)}.", file=sys.stderr)
    return tracks


def read_youtube_playlist(name_or_id: str) -> list[dict]:
    yt = ytmusic_client()
    playlist_id = name_or_id
    for playlist in yt.get_library_playlists(limit=None) or []:
        if playlist.get("playlistId") == name_or_id or (playlist.get("title") or "").lower() == name_or_id.lower():
            playlist_id = playlist["playlistId"]
            break
    try:
        data = yt.get_playlist(playlist_id, limit=None)
    except Exception as e:
        sys.exit(f"YouTube Music playlist not found: {name_or_id} ({e})")
    tracks = _youtube_tracks(data)
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return tracks


def playlist_index(yt: YTMusic, playlist_id: str) -> tuple[set[str], set[str]]:
    for attempt in range(3):
        try:
            data = yt.get_playlist(playlist_id, limit=None)
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)
    keys, ids = set(), set()
    for t in data.get("tracks") or []:
        if not t.get("videoId"):
            continue
        ids.add(t["videoId"])
        keys.add(track_key(t.get("title") or "", [a.get("name", "") for a in t.get("artists") or []]))
    return keys, ids


def search_youtube(yt: YTMusic, track: dict):
    title = track.get("name") or ""
    artist = track["artists"][0].get("name", "") if track.get("artists") else ""
    short = clean_title(title)
    base = re.split(r"[\(\[]", title, 1)[0].strip()
    seen = set()

    def try_query(query: str):
        if not query or query in seen:
            return None
        seen.add(query)
        results = []
        for attempt in range(3):
            try:
                results = yt.search(query, filter="songs", limit=10)
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
                continue
            if results or attempt == 2:
                break
            time.sleep(1.5)  # empty responses are sometimes transient
        return pick_match(track, results)

    queries = [f"{title} {artist}".strip()]
    if short and short != normalize(title):
        queries.append(f"{short} {artist}".strip())
    if artist:
        queries.append(f"{artist} {title}".strip())
        if len(title) > 1:
            queries.append(title.strip())

    for query in queries:
        match = try_query(query)
        if match:
            return match

    # If the artist name is transliterated (Mumiy Troll → Мумий Тролль),
    # take the canonical spelling from its own songs and search again.
    if artist:
        try:
            top = yt.search(artist, filter="songs", limit=1)
        except Exception:
            top = []
        if top:
            canonical = ((top[0].get("artists") or [{}])[0].get("name") or "").strip()
            for query in (f"{canonical} {base}", f"{canonical} {title}"):
                match = try_query(query)
                if match:
                    return match
    return None


# ---------- entry points ----------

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

    src = {"name": "Karma Police", "duration_ms": 238000,
           "artists": [{"name": "Radiohead"}]}
    items = [
        {"videoId": "1", "title": "Karma Police", "duration_seconds": 237,
         "artists": [{"name": "Radiohead"}], "resultType": "song",
         "videoType": "MUSIC_VIDEO_TYPE_ATV"},
        {"videoId": "2", "title": "Karma Police - Live", "duration_seconds": 400,
         "artists": [{"name": "Radiohead"}], "resultType": "song",
         "videoType": "MUSIC_VIDEO_TYPE_ATV"},
        {"videoId": "3", "title": "Karma Police", "duration_seconds": 237,
         "artists": [{"name": "Cover Band"}], "resultType": "song"},
        {"videoId": "4", "title": "Creep", "duration_seconds": 238,
         "artists": [{"name": "Radiohead"}], "resultType": "song"},
    ]
    assert pick_match(src, items)["videoId"] == "1"
    assert pick_match({**src, "artists": [{"name": "Nobody"}]}, items) is None

    dolphin = {"name": "Яблоки", "duration_ms": 208000, "artists": [{"name": "Dolphin"}]}
    dolphin_items = [{
        "videoId": "d", "title": "Яблоки", "duration_seconds": 208,
        "artists": [{"name": "Дельфин"}], "resultType": "song",
    }]
    assert pick_match(dolphin, dolphin_items)["videoId"] == "d"

    yandex = SimpleNamespace(
        title="Creep", duration_ms=238000, artists=[SimpleNamespace(name="Radiohead")]
    )
    common = yandex_to_common(yandex)
    assert common == {
        "name": "Creep",
        "artists": [{"name": "Radiohead"}],
        "duration_ms": 238000,
    }
    print("self-test ok")


def dedupe_tracks(tracks: list[dict]) -> list[dict]:
    unique: list[dict] = []
    seen: set[str] = set()
    for track in tracks:
        key = track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []])
        if key in seen:
            continue
        seen.add(key)
        unique.append(track)
    return unique


def init_spotify_read() -> None:
    global auth
    load_env(Path(__file__).with_name(".env"))
    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET (see README).")
    CACHE.mkdir(parents=True, exist_ok=True)
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        scope="user-library-read",
        cache_path=str(CACHE / "spotify_token.json"),
        open_browser=True,
    )
    auth.get_access_token(as_dict=False)
    if (CACHE / "spotify_token.json").exists():
        (CACHE / "spotify_token.json").chmod(0o600)


def read_spotify() -> list[dict]:
    init_spotify_read()
    print("Reading Spotify...", file=sys.stderr)
    tracks = fetch_spotify_liked()
    print(f"Spotify liked tracks: {len(tracks)}.", file=sys.stderr)
    return tracks


def read_yandex_tracks() -> list[dict]:
    print("Reading Yandex Music liked tracks...", file=sys.stderr)
    tracks = [yandex_to_common(t) for t in fetch_yandex_likes(yandex_auth())]
    print(f"Yandex Music liked tracks: {len(tracks)}.", file=sys.stderr)
    return tracks


def transfer_to_youtube(
    source: str = "both", name: str | None = None, dry_run: bool = False, limit: int = 0
) -> None:
    load_env(Path(__file__).with_name(".env"))
    tracks: list[dict] = []
    if source in ("both", "spotify"):
        tracks += read_spotify()
    if source in ("both", "yandex"):
        tracks += read_yandex_tracks()
    tracks = dedupe_tracks(tracks)
    if limit:
        tracks = tracks[:limit]
    if name is None:
        name = {
            "spotify": "From Spotify",
            "yandex": "From Yandex",
            "both": "From Yandex & Spotify",
        }[source]
    write_youtube(tracks, name, dry_run)


def write_youtube(
    tracks: list[dict], name: str, dry_run: bool = False, playlist: str | None = None
) -> None:
    tracks = dedupe_tracks(tracks)
    print(f"Unique tracks: {len(tracks)}.", file=sys.stderr)

    target = playlist or name
    yt = ytmusic_client()
    playlist_id, created = ensure_playlist(yt, target, create=not dry_run)
    if playlist_id and not created:
        try:
            existing_keys, existing_ids = playlist_index(yt, playlist_id)
            print(f"Playlist already has {len(existing_ids)} tracks.", file=sys.stderr)
        except Exception as e:
            existing_keys, existing_ids = set(), set()
            print(f"Could not read playlist ({e}); YouTube will deduplicate.", file=sys.stderr)
    elif playlist_id:
        existing_keys, existing_ids = set(), set()
        print("New empty playlist; no index to read.", file=sys.stderr)
    else:
        existing_keys, existing_ids = set(), set()
        print(f"Playlist '{target}' will be created on a real run.", file=sys.stderr)

    selected: list[str] = []
    buffer: list[str] = []
    added_ids = set(existing_ids)
    not_found = 0
    missing: list[str] = []

    def flush(ids: list[str]) -> None:
        result = yt.add_playlist_items(playlist_id, ids, duplicates=True)
        if isinstance(result, dict) and "SUCCEEDED" not in str(result.get("status", "")):
            sys.exit(f"YouTube Music rejected the addition: {result}")
        time.sleep(0.5)

    for i, track in enumerate(tracks, 1):
        if i % 40 == 0:
            print(f"… {i}/{len(tracks)}", file=sys.stderr)
        artists = ", ".join(a.get("name", "") for a in track.get("artists") or []) or "?"
        label = f"{artists} — {track.get('name')}"
        key = track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []])
        if key in existing_keys:
            continue

        match = search_youtube(yt, track)
        if not match:
            not_found += 1
            missing.append(label)
            print(f"  not found: {label}")
            continue
        video_id = match["videoId"]
        if video_id in added_ids:
            continue
        added_ids.add(video_id)
        selected.append(video_id)
        buffer.append(video_id)
        print(f"  + {label}" + (f"  →  {match['title']}" if normalize(match["title"]) != normalize(track.get("name") or "") else ""))

        if not dry_run and len(buffer) >= CHUNK:  # write incrementally so progress survives failures
            flush(buffer)
            buffer.clear()

    if buffer and not dry_run:
        flush(buffer)

    print()
    print(f"Already in playlist:     {len(existing_ids)}")
    print(f"{'Would add' if dry_run else 'Added'}:        {len(selected)}")
    print(f"Not found:               {not_found}")
    if playlist_id:
        print(f"Playlist: https://music.youtube.com/playlist?list={playlist_id}")

    if not_found:
        out = Path(__file__).with_name("not_found_youtube.txt")
        out.write_text("\n".join(missing) + "\n")
        print(f"Missing tracks written to {out.name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Spotify and/or Yandex Music liked tracks → YouTube Music playlist")
    parser.add_argument("--source", choices=["both", "spotify", "yandex"], default="both",
                        help="where to read tracks from (default: both)")
    parser.add_argument("--dry-run", action="store_true", help="show matches without writing")
    parser.add_argument("--limit", type=int, default=0, help="process only the first N tracks")
    parser.add_argument("--name", default=None, help="YouTube Music playlist name")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return
    transfer_to_youtube(args.source, args.name, args.dry_run, args.limit)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")
    except SpotifyQuotaError as e:
        reset = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + e.seconds))
        sys.exit(f"Spotify quota exhausted (read). Retry after {reset}.")
    except YTMusicError as e:
        sys.exit(f"YouTube Music error: {e}")
    except requests.RequestException as e:
        sys.exit(f"Network error: {e}")

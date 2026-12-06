#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["yandex-music>=3", "spotipy>=2.26"]
# ///
"""Transfer Yandex Music liked tracks to Spotify.

Run:  uv run yandex2spotify.py --dry-run   # show matches only
      uv run yandex2spotify.py             # add missing tracks
"""

import argparse
import json
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from pathlib import Path
from types import SimpleNamespace

import requests
from spotipy.oauth2 import SpotifyOAuth
from yandex_music import Client as YandexClient
from yandex_music.exceptions import UnauthorizedError, YandexMusicError

API = "https://api.spotify.com/v1"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "yandex2spotify"
MATCH_CACHE = CACHE / "spotify_matches.json"

_token_lock = threading.Lock()
_pause_lock = threading.Lock()
_pause_until = 0.0


class SpotifyQuotaError(Exception):
    """The development-mode daily quota is exhausted; sleeping is pointless."""

    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"quota reset in {seconds}s")

_NOISE = re.compile(
    r"(?i)\b(feat\.?|ft\.?|featuring|with|prod\.?|remaster(ed)?(\s+version)?(\s+\d{4})?|deluxe|"
    r"bonus track|album version|single version|radio edit|mono|stereo)\b"
)
_SUFFIX = re.compile(
    r"(?i)\s+-\s+(remaster(ed)?(\s+version)?(\s+\d{4})?|album version|single version|mono|stereo)\s*$"
)


# ---------- matching ----------

def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower().replace("ё", "е").replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s)).strip()


def clean_title(s: str) -> str:
    """Remove only noise ("feat.", "Remastered"), not "Live"/"Remix"."""
    s = re.sub(r"[\(\[].*?[\)\]]", lambda m: "" if _NOISE.search(m.group()) else m.group(), s or "")
    return normalize(_SUFFIX.sub("", s))


def artist_match(yandex_artists: list[str], spotify_artists: list[str]) -> bool:
    for a in yandex_artists:
        for b in spotify_artists:
            if a and b and (a == b or f" {a} " in f" {b} " or f" {b} " in f" {a} "):
                return True
    return False


def track_key(name: str, artists: list[str]) -> str:
    return f"{normalize(name)}|{normalize(artists[0]) if artists else ''}"


def pick_match(ytrack, items: list[dict]):
    """Best Spotify candidate or None. Filters out other artists and songs."""
    ytitle = clean_title(ytrack.title or "")
    yartists = [normalize(a.name) for a in (ytrack.artists or []) if getattr(a, "name", None)]
    ydur = ytrack.duration_ms or 0
    best, best_score = None, 0.0

    for item in items:
        if not item or item.get("is_local") or not item.get("id"):
            continue
        stitle = clean_title(item.get("name") or "")
        if not stitle:
            continue
        ratio = SequenceMatcher(None, ytitle, stitle).ratio()
        sartists = [normalize(a.get("name", "")) for a in item.get("artists") or []]
        dur = abs((item.get("duration_ms") or 0) - ydur) if ydur else 0

        if yartists:
            ok = artist_match(yartists, sartists) and (ratio >= 0.82 or (ratio >= 0.62 and dur <= 8000))
        else:
            ok = ratio >= 0.9
        if not ok:
            continue

        score = ratio - min(dur, 60000) / 60000 * 0.15  # prefer the closer duration on equal titles
        if best is None or score > best_score:
            best, best_score = item, score
    return best


# ---------- Spotify ----------

def _pause(seconds: float) -> None:
    global _pause_until
    with _pause_lock:
        _pause_until = max(_pause_until, time.time() + seconds)


def _wait_pause() -> None:
    while True:
        with _pause_lock:
            wait = _pause_until - time.time()
        if wait <= 0:
            return
        time.sleep(min(wait, 5))


def spotify(path: str, method: str = "GET", **kwargs):
    for attempt in range(6):
        _wait_pause()
        with _token_lock:
            token = auth.get_access_token(as_dict=False)
        r = requests.request(
            method,
            f"{API}{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            **kwargs,
        )
        if r.status_code == 429:
            retry = int(r.headers.get("Retry-After") or 1)
            if retry > 600:  # not a short rate limit, but an exhausted daily quota
                raise SpotifyQuotaError(retry)
            _pause(retry + 1)
            continue
        if r.status_code == 401 and attempt == 0:
            (CACHE / "spotify_token.json").unlink(missing_ok=True)  # revoked token: sign in again
            continue
        if r.status_code >= 500:
            time.sleep(2**attempt)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def load_match_cache() -> dict[str, dict]:
    try:
        data = json.loads(MATCH_CACHE.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("uri")}


def save_match_cache(cache: dict[str, dict]) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = MATCH_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False))
    tmp.replace(MATCH_CACHE)


def fetch_spotify_keys() -> tuple[set[str], int]:
    keys, offset = set(), 0
    while True:
        page = spotify("/me/tracks", params={"limit": 50, "offset": offset})
        for item in page.get("items") or []:
            t = item.get("track") or {}
            if t.get("name"):
                keys.add(track_key(t["name"], [a.get("name", "") for a in t.get("artists") or []]))
        if not page.get("next"):
            return keys, page.get("total", len(keys))
        offset += 50


def search_spotify(ytrack):
    title, artist = ytrack.title or "", ""
    if ytrack.artists:
        artist = ytrack.artists[0].name or ""
    plain_title = clean_title(title)
    q_title, q_artist = title.replace('"', " "), artist.replace('"', " ")

    queries = [f'track:"{q_title}" artist:"{q_artist}"']
    if plain_title and plain_title != normalize(title):
        queries.append(f"{plain_title} {artist}")

    for q in queries:
        data = spotify("/search", params={"q": q, "type": "track", "limit": 10})
        match = pick_match(ytrack, (data.get("tracks") or {}).get("items") or [])
        if match:
            return match
    return None


# ---------- Yandex Music ----------

def yandex_auth() -> YandexClient:
    token_file = CACHE / "yandex_token"
    token = (os.environ.get("YANDEX_TOKEN") or "").strip()
    if not token and token_file.exists():
        token = token_file.read_text().strip()

    if token:
        try:
            client = YandexClient(token).init()
            if client.account_uid:
                return client
        except UnauthorizedError:
            print("Yandex Music token expired; a new login is required.", file=sys.stderr)
        except YandexMusicError as e:
            sys.exit(f"Yandex Music is unavailable: {e}")

    def on_code(code):
        print("Sign in to Yandex Music:")
        print(f"  1. Open {code.verification_url}")
        print(f"  2. Enter code: {code.user_code}")
        print("Waiting for confirmation...")

    try:
        token = YandexClient().device_auth(on_code).access_token
        client = YandexClient(token).init()
    except YandexMusicError as e:
        sys.exit(f"Yandex Music login failed: {e}")
    if not client.account_uid:
        sys.exit("Could not get the Yandex Music account uid.")

    CACHE.mkdir(parents=True, exist_ok=True)
    token_file.write_text(token)
    token_file.chmod(0o600)
    return client


def _tracks_from_shorts(client: YandexClient, shorts: list) -> list:
    tracks = {str(s.id): s.track for s in shorts if s.track and s.track.title}
    missing = [str(s.id) for s in shorts if str(s.id) not in tracks]
    for i in range(0, len(missing), 100):
        for t in client.tracks(missing[i : i + 100]) or []:
            if t.title:
                tracks[str(t.id)] = t
    return [tracks[str(s.id)] for s in shorts if str(s.id) in tracks]


def fetch_yandex_likes(client: YandexClient) -> list:
    liked = client.users_likes_tracks()
    shorts = (liked.tracks or []) if liked else []
    return _tracks_from_shorts(client, shorts)


def list_yandex_playlists() -> list:
    client = yandex_auth()
    playlists = client.users_playlists_list() or []
    for playlist in playlists:
        print(f"{playlist.title} — {playlist.kind} ({playlist.track_count})")
    return playlists


def find_yandex_playlist(name_or_id: str):
    client = yandex_auth()
    for playlist in client.users_playlists_list() or []:
        if str(playlist.kind) == str(name_or_id):
            return playlist
        if (playlist.title or "").lower() == name_or_id.lower():
            return playlist
    return None


def read_yandex_playlist(name_or_id: str) -> list[dict]:
    client = yandex_auth()
    found = find_yandex_playlist(name_or_id)
    if not found:
        sys.exit(f"Yandex Music playlist not found: {name_or_id}")
    playlist = client.users_playlists(found.kind, user_id=found.uid)
    if isinstance(playlist, list):
        playlist = playlist[0] if playlist else None
    if not playlist:
        sys.exit(f"Yandex Music playlist not found: {name_or_id}")
    print(f"Reading Yandex Music playlist: {playlist.title}", file=sys.stderr)
    tracks = _tracks_from_shorts(client, playlist.tracks or [])
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return [yandex_track_to_common(t) for t in tracks]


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
    assert normalize("Simon & Garfunkel") == "simon and garfunkel"
    assert clean_title("Song (feat. Bob)") == "song"
    assert clean_title("Song - Remastered 2011") == "song"
    assert clean_title("Song - Live") == "song live"
    assert artist_match(["radiohead"], ["radiohead"])
    assert artist_match(["queen"], ["queen", "david bowie"])
    assert not artist_match(["queen"], ["queens of the stone age"])

    def track(title, artist, dur):
        return SimpleNamespace(title=title, duration_ms=dur, artists=[SimpleNamespace(name=artist)])

    items = [
        {"id": "1", "uri": "spotify:track:1", "name": "Karma Police",
         "artists": [{"name": "Radiohead"}], "duration_ms": 237000},
        {"id": "2", "uri": "spotify:track:2", "name": "Karma Police - Live",
         "artists": [{"name": "Radiohead"}], "duration_ms": 400000},
        {"id": "3", "uri": "spotify:track:3", "name": "Karma Police",
         "artists": [{"name": "Cover Band"}], "duration_ms": 237000},
        {"id": "4", "uri": "spotify:track:4", "name": "Creep",
         "artists": [{"name": "Radiohead"}], "duration_ms": 238000},
    ]
    assert pick_match(track("Karma Police", "Radiohead", 238000), items)["id"] == "1"
    assert pick_match(track("Karma Police", "Nobody", 238000), items) is None
    print("self-test ok")


def read_yandex() -> list[dict]:
    print("Reading Yandex Music liked tracks...", file=sys.stderr)
    tracks = [yandex_track_to_common(t) for t in fetch_yandex_likes(yandex_auth())]
    print(f"Yandex Music liked tracks: {len(tracks)}.", file=sys.stderr)
    return tracks


def yandex_track_to_common(track) -> dict:
    return {
        "name": track.title or "",
        "artists": [{"name": a.name or ""} for a in track.artists or []],
        "duration_ms": track.duration_ms or 0,
    }


def common_to_yandex(track: dict):
    return SimpleNamespace(
        title=track.get("name") or "",
        duration_ms=track.get("duration_ms") or 0,
        artists=[SimpleNamespace(name=a.get("name", "")) for a in track.get("artists") or []],
    )


def init_spotify(playlists: bool = False) -> None:
    global auth
    load_env(Path(__file__).with_name(".env"))
    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET (see README).")

    scope = "user-library-read user-library-modify"
    cache_name = "spotify_token.json"
    if playlists:
        scope += (
            " playlist-read-private playlist-read-collaborative"
            " playlist-modify-private playlist-modify-public"
        )
        cache_name = "spotify_playlist_token.json"

    CACHE.mkdir(parents=True, exist_ok=True)
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        scope=scope,
        cache_path=str(CACHE / cache_name),
        open_browser=True,
    )
    auth.get_access_token(as_dict=False)
    cache_file = CACHE / cache_name
    if cache_file.exists():
        cache_file.chmod(0o600)


def _match_tracks(tracks: list[dict], existing_keys: set[str], workers: int):
    existing = 0
    queue: list[tuple[str, object]] = []
    seen_keys: set[str] = set()
    for item in tracks:
        yt = item if hasattr(item, "title") else common_to_yandex(item)
        key = track_key(yt.title or "", [a.name or "" for a in yt.artists or []])
        if key in existing_keys:
            existing += 1
            continue
        if key in seen_keys:
            continue
        seen_keys.add(key)
        queue.append((key, yt))

    cache = load_match_cache()
    found: dict[str, dict] = {key: cache[key] for key, _ in queue if key in cache}
    to_search = [(key, yt) for key, yt in queue if key not in cache]
    failed: set[str] = set()

    if to_search:
        print(f"Searching {len(to_search)} tracks on Spotify ({workers} workers)...", file=sys.stderr)

        def worker(item):
            key, yt = item
            return key, search_spotify(yt)

        try:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = {pool.submit(worker, item): item[0] for item in to_search}
                for done, future in enumerate(as_completed(futures), 1):
                    key = futures[future]
                    try:
                        _, match = future.result()
                    except SpotifyQuotaError:
                        raise
                    except Exception as e:
                        failed.add(key)
                        if len(failed) <= 5:
                            print(f"  search error: {e}", file=sys.stderr)
                        continue
                    if match:
                        found[key] = {"uri": match["uri"], "name": match["name"]}
                        cache[key] = found[key]
                    if done % 50 == 0:
                        print(f"… {done}/{len(to_search)}", file=sys.stderr)
        finally:
            save_match_cache(cache)

    seen_uris: set[str] = set()
    to_add: list[str] = []
    missing: list[str] = []
    not_found = 0

    for key, yt in queue:
        artists = ", ".join(a.name for a in yt.artists or [] if a.name) or "?"
        label = f"{artists} — {yt.title}"
        if key in failed:
            print(f"  skipped after error: {label}")
            continue
        match = found.get(key)
        if not match:
            not_found += 1
            missing.append(label)
            print(f"  not found: {label}")
            continue
        if match["uri"] in seen_uris:
            continue
        seen_uris.add(match["uri"])
        to_add.append(match["uri"])
        print(f"  + {label}" + (f"  →  {match['name']}" if normalize(match["name"]) != normalize(yt.title or "") else ""))

    return existing, to_add, missing, not_found, failed


def _spotify_playlists() -> list[dict]:
    playlists, offset = [], 0
    while True:
        page = spotify("/me/playlists", params={"limit": 50, "offset": offset})
        playlists += page.get("items") or []
        if not page.get("next"):
            return playlists
        offset += 50


def find_spotify_playlist(name_or_id: str) -> dict | None:
    for playlist in _spotify_playlists():
        if playlist.get("id") == name_or_id:
            return playlist
        if (playlist.get("name") or "").lower() == name_or_id.lower():
            return playlist
    return None


def _spotify_playlist_items(playlist_id: str) -> list[dict]:
    items, offset = [], 0
    while True:
        page = spotify(f"/playlists/{playlist_id}/items", params={"limit": 100, "offset": offset})
        batch = page.get("items") or []
        items += batch
        if not page.get("next"):
            return items
        offset += len(batch) or 100


def _spotify_playlist_index(playlist_id: str) -> tuple[set[str], set[str]]:
    keys, ids = set(), set()
    for entry in _spotify_playlist_items(playlist_id):
        track = entry.get("item") or entry.get("track") or {}
        if not track.get("id") or track.get("is_local"):
            continue
        ids.add(track["id"])
        keys.add(track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []]))
    return keys, ids


def list_spotify_playlists() -> list[dict]:
    init_spotify(playlists=True)
    playlists = _spotify_playlists()
    for playlist in playlists:
        count = (playlist.get("items") or playlist.get("tracks") or {}).get("total")
        print(f"{playlist.get('name')} — {playlist.get('id')} ({count})")
    return playlists


def read_spotify_playlist(name_or_id: str) -> list[dict]:
    init_spotify(playlists=True)
    playlist = find_spotify_playlist(name_or_id)
    if not playlist:
        sys.exit(f"Spotify playlist not found: {name_or_id}")
    print(f"Reading Spotify playlist: {playlist.get('name')}", file=sys.stderr)
    tracks = []
    for entry in _spotify_playlist_items(playlist["id"]):
        track = entry.get("item") or entry.get("track") or {}
        if not track.get("id") or track.get("is_local"):
            continue
        tracks.append({
            "name": track.get("name") or "",
            "artists": [{"name": a.get("name", "")} for a in track.get("artists") or []],
            "duration_ms": track.get("duration_ms") or 0,
        })
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return tracks


def _ensure_spotify_playlist(name_or_id: str) -> tuple[str, bool]:
    playlist = find_spotify_playlist(name_or_id)
    if playlist:
        return playlist["id"], False
    created = spotify("/me/playlists", method="POST", json={"name": name_or_id, "public": False})
    print(f"Created Spotify playlist: {name_or_id}", file=sys.stderr)
    return created["id"], True


def write_spotify(
    tracks: list[dict], dry_run: bool = False, workers: int = 5, playlist: str | None = None
) -> None:
    init_spotify(playlists=playlist is not None)

    if playlist:
        playlist_id, created = _ensure_spotify_playlist(playlist)
        existing_keys, existing_ids = _spotify_playlist_index(playlist_id)
        print(f"Playlist already has {len(existing_ids)} tracks.", file=sys.stderr)
    else:
        playlist_id = None
        existing_keys, _ = fetch_spotify_keys()
        print(f"Spotify library already has {len(existing_keys)} tracks.", file=sys.stderr)

    existing, to_add, missing, not_found, failed = _match_tracks(tracks, existing_keys, workers)

    if to_add and not dry_run:
        if playlist_id:
            for i in range(0, len(to_add), 100):
                spotify(f"/playlists/{playlist_id}/items", method="POST", json={"uris": to_add[i : i + 100]})
        else:
            for i in range(0, len(to_add), 40):
                spotify("/me/library", method="PUT", params={"uris": ",".join(to_add[i : i + 40])})

    print()
    print(f"Already in Spotify:      {existing}")
    print(f"{'Would add' if dry_run else 'Added'}:        {len(to_add)}")
    print(f"Not found:               {not_found}")
    if failed:
        print(f"Search errors:           {len(failed)} (rerun to retry)")
    if playlist_id:
        print(f"Playlist: https://open.spotify.com/playlist/{playlist_id}")

    if not_found:
        out = Path(__file__).with_name("not_found_spotify.txt" if playlist_id else "not_found.txt")
        out.write_text("\n".join(missing) + "\n")
        print(f"Missing tracks written to {out.name}")


def transfer_to_spotify(dry_run: bool = False, limit: int = 0, workers: int = 5) -> None:
    tracks = read_yandex()
    if limit:
        tracks = tracks[:limit]
    write_spotify(tracks, dry_run, workers)


def main() -> None:
    parser = argparse.ArgumentParser(description="Yandex Music liked tracks → Spotify")
    parser.add_argument("--dry-run", action="store_true", help="show matches without writing")
    parser.add_argument("--limit", type=int, default=0, help="process only the first N tracks")
    parser.add_argument("--workers", type=int, default=5, help="parallel search requests (default: 5)")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return
    transfer_to_spotify(args.dry_run, args.limit, args.workers)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")
    except SpotifyQuotaError as e:
        reset = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + e.seconds))
        sys.exit(f"Spotify quota exhausted. Retry after {reset}.")
    except YandexMusicError as e:
        sys.exit(f"Yandex Music error: {e}")
    except requests.RequestException as e:
        sys.exit(f"Network error: {e}")

"""Spotify source and destination: liked songs and playlists."""

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from spotipy.oauth2 import SpotifyOAuth

import common

API = "https://api.spotify.com/v1"
MATCH_CACHE = common.CACHE / "spotify_matches.json"

_token_lock = threading.Lock()
_pause_lock = threading.Lock()
_pause_until = 0.0


class SpotifyQuotaError(Exception):
    """The development-mode daily quota is exhausted; sleeping is pointless."""

    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"quota reset in {seconds}s")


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
        response = requests.request(
            method,
            f"{API}{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            **kwargs,
        )
        if response.status_code == 429:
            retry = int(response.headers.get("Retry-After") or 1)
            if retry > 600:  # not a short rate limit, but an exhausted daily quota
                raise SpotifyQuotaError(retry)
            _pause(retry + 1)
            continue
        if response.status_code == 401 and attempt == 0:
            (common.CACHE / "spotify_token.json").unlink(missing_ok=True)
            continue
        if response.status_code >= 500:
            time.sleep(2**attempt)
            continue
        response.raise_for_status()
        return response.json()
    response.raise_for_status()


def load_match_cache() -> dict[str, dict]:
    try:
        data = json.loads(MATCH_CACHE.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("uri")}


def save_match_cache(cache: dict[str, dict]) -> None:
    common.CACHE.mkdir(parents=True, exist_ok=True)
    tmp = MATCH_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False))
    tmp.replace(MATCH_CACHE)


def init(playlists: bool = False) -> None:
    global auth
    common.load_env(Path(__file__).with_name(".env"))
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

    common.CACHE.mkdir(parents=True, exist_ok=True)
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        scope=scope,
        cache_path=str(common.CACHE / cache_name),
        open_browser=True,
    )
    auth.get_access_token(as_dict=False)
    cache_file = common.CACHE / cache_name
    if cache_file.exists():
        cache_file.chmod(0o600)


def fetch_liked() -> list[dict]:
    tracks, seen, offset = [], set(), 0
    while True:
        page = spotify("/me/tracks", params={"limit": 50, "offset": offset})
        for item in page.get("items") or []:
            track = item.get("track") or {}
            if not track.get("id") or not track.get("name") or track["id"] in seen:
                continue
            seen.add(track["id"])
            tracks.append({
                "name": track["name"],
                "artists": [{"name": a.get("name", "")} for a in track.get("artists") or []],
                "duration_ms": track.get("duration_ms") or 0,
            })
        if not page.get("next"):
            return tracks
        offset += 50


def fetch_library_keys() -> set[str]:
    keys, offset = set(), 0
    while True:
        page = spotify("/me/tracks", params={"limit": 50, "offset": offset})
        for item in page.get("items") or []:
            track = item.get("track") or {}
            if track.get("name"):
                keys.add(common.track_key(
                    track["name"],
                    [a.get("name", "") for a in track.get("artists") or []],
                ))
        if not page.get("next"):
            return keys
        offset += 50


def read_liked() -> list[dict]:
    init()
    print("Reading Spotify...", file=sys.stderr)
    tracks = fetch_liked()
    print(f"Spotify liked tracks: {len(tracks)}.", file=sys.stderr)
    return tracks


def _search(track: dict) -> dict | None:
    title = track.get("name") or ""
    artist = track["artists"][0].get("name", "") if track.get("artists") else ""
    plain = common.clean_title(title)
    queries = [f'track:"{title}" artist:"{artist}"']
    if plain and plain != common.normalize(title):
        queries.append(f"{plain} {artist}".strip())

    for query in queries:
        data = spotify("/search", params={"q": query, "type": "track", "limit": 10})
        candidates = []
        for item in (data.get("tracks") or {}).get("items") or []:
            if not item or item.get("is_local") or not item.get("id"):
                continue
            candidates.append({
                "videoId": item.get("uri") or f"spotify:track:{item['id']}",
                "title": item.get("name") or "",
                "duration_seconds": (item.get("duration_ms") or 0) / 1000,
                "artists": [{"name": a.get("name", "")} for a in item.get("artists") or []],
                "resultType": "song",
            })
        match = common.pick_match(track, candidates)
        if match:
            return match
    return None


def _match_tracks(tracks: list[dict], existing_keys: set[str], workers: int):
    existing = 0
    queue: list[tuple[str, dict]] = []
    seen_keys: set[str] = set()
    for track in tracks:
        key = common.track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []])
        if key in existing_keys:
            existing += 1
            continue
        if key in seen_keys:
            continue
        seen_keys.add(key)
        queue.append((key, track))

    cache = load_match_cache()
    found: dict[str, dict] = {key: cache[key] for key, _ in queue if key in cache}
    to_search = [(key, track) for key, track in queue if key not in cache]
    failed: set[str] = set()

    if to_search:
        print(f"Searching {len(to_search)} tracks on Spotify ({workers} workers)...", file=sys.stderr)

        def worker(item):
            key, track = item
            return key, _search(track)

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
                        found[key] = {"uri": match["videoId"], "name": match["title"]}
                        cache[key] = found[key]
                    if done % 50 == 0:
                        print(f"… {done}/{len(to_search)}", file=sys.stderr)
        finally:
            save_match_cache(cache)

    seen_uris: set[str] = set()
    to_add: list[str] = []
    missing: list[str] = []
    not_found = 0

    for key, track in queue:
        artists = ", ".join(a.get("name", "") for a in track.get("artists") or []) or "?"
        label = f"{artists} — {track.get('name')}"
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
        print(f"  + {label}" + (f"  →  {match['name']}" if common.normalize(match["name"]) != common.normalize(track.get("name") or "") else ""))

    return existing, to_add, missing, not_found, failed


def _playlists() -> list[dict]:
    playlists, offset = [], 0
    while True:
        page = spotify("/me/playlists", params={"limit": 50, "offset": offset})
        playlists += page.get("items") or []
        if not page.get("next"):
            return playlists
        offset += 50


def find_playlist(name_or_id: str) -> dict | None:
    for playlist in _playlists():
        if playlist.get("id") == name_or_id:
            return playlist
        if (playlist.get("name") or "").lower() == name_or_id.lower():
            return playlist
    return None


def _playlist_items(playlist_id: str) -> list[dict]:
    items, offset = [], 0
    while True:
        page = spotify(f"/playlists/{playlist_id}/items", params={"limit": 100, "offset": offset})
        batch = page.get("items") or []
        items += batch
        if not page.get("next"):
            return items
        offset += len(batch) or 100


def _playlist_index(playlist_id: str) -> tuple[set[str], set[str]]:
    keys, ids = set(), set()
    for entry in _playlist_items(playlist_id):
        track = entry.get("item") or entry.get("track") or {}
        if not track.get("id") or track.get("is_local"):
            continue
        ids.add(track["id"])
        keys.add(common.track_key(
            track.get("name") or "",
            [a.get("name", "") for a in track.get("artists") or []],
        ))
    return keys, ids


def list_playlists() -> list[dict]:
    init(playlists=True)
    playlists = _playlists()
    for playlist in playlists:
        count = (playlist.get("items") or playlist.get("tracks") or {}).get("total")
        print(f"{playlist.get('name')} — {playlist.get('id')} ({count})")
    return playlists


def read_playlist(name_or_id: str) -> list[dict]:
    init(playlists=True)
    playlist = find_playlist(name_or_id)
    if not playlist:
        sys.exit(f"Spotify playlist not found: {name_or_id}")
    print(f"Reading Spotify playlist: {playlist.get('name')}", file=sys.stderr)
    tracks = []
    for entry in _playlist_items(playlist["id"]):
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


def _ensure_playlist(name_or_id: str) -> tuple[str, bool]:
    playlist = find_playlist(name_or_id)
    if playlist:
        return playlist["id"], False
    created = spotify("/me/playlists", method="POST", json={"name": name_or_id, "public": False})
    print(f"Created Spotify playlist: {name_or_id}", file=sys.stderr)
    return created["id"], True


def write(tracks: list[dict], dry_run: bool = False, workers: int = 5, playlist: str | None = None) -> None:
    init(playlists=playlist is not None)

    if playlist:
        playlist_id, _ = _ensure_playlist(playlist)
        existing_keys, existing_ids = _playlist_index(playlist_id)
        print(f"Playlist already has {len(existing_ids)} tracks.", file=sys.stderr)
    else:
        playlist_id = None
        existing_keys = fetch_library_keys()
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

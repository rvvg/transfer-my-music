"""YouTube Music source and destination: liked songs and playlists."""

import json
import os
import sys
import time
from pathlib import Path

from ytmusicapi import OAuthCredentials, YTMusic
from ytmusicapi.exceptions import YTMusicError

import common

CHUNK = 100


def find_auth_file() -> Path | None:
    names = ["browser.json", "oauth.json"]
    candidates = [
        os.environ.get("YT_AUTH"),
        *(str(Path(__file__).parent / name) for name in names),
        *(str(Path.cwd() / name) for name in names),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return None


def client() -> YTMusic:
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
    for playlist in playlists:
        if not playlist.get("owned", True):
            continue
        if playlist.get("playlistId") == name or (playlist.get("title") or "").lower() == name.lower():
            return playlist["playlistId"], False

    if not create:
        return None, False

    playlist_id = yt.create_playlist(name, "Transferred by transfer-my-music", privacy_status="PRIVATE")
    if not isinstance(playlist_id, str):
        sys.exit(f"YouTube Music did not create the playlist: {playlist_id}")
    print(f"Created YouTube Music playlist: {name}", file=sys.stderr)
    return playlist_id, True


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
    for track in data.get("tracks") or []:
        if not track.get("videoId"):
            continue
        ids.add(track["videoId"])
        keys.add(common.track_key(
            track.get("title") or "",
            [a.get("name", "") for a in track.get("artists") or []],
        ))
    return keys, ids


def list_playlists() -> list[dict]:
    yt = client()
    playlists = yt.get_library_playlists(limit=None) or []
    for playlist in playlists:
        print(f"{playlist.get('title')} — {playlist.get('playlistId')} ({playlist.get('count')})")
    return playlists


def _tracks(data: dict) -> list[dict]:
    return [
        {
            "name": track.get("title") or "",
            "artists": [{"name": a.get("name", "")} for a in track.get("artists") or []],
            "duration_ms": (track.get("duration_seconds") or 0) * 1000,
        }
        for track in data.get("tracks") or []
        if track.get("videoId")
    ]


def read_liked() -> list[dict]:
    yt = client()
    print("Reading YouTube Music liked songs...", file=sys.stderr)
    tracks = _tracks(yt.get_liked_songs(limit=10000))
    print(f"Tracks in YouTube Music: {len(tracks)}.", file=sys.stderr)
    return tracks


def read_playlist(name_or_id: str) -> list[dict]:
    yt = client()
    playlist_id = name_or_id
    for playlist in yt.get_library_playlists(limit=None) or []:
        if playlist.get("playlistId") == name_or_id or (playlist.get("title") or "").lower() == name_or_id.lower():
            playlist_id = playlist["playlistId"]
            break
    try:
        data = yt.get_playlist(playlist_id, limit=None)
    except Exception as e:
        sys.exit(f"YouTube Music playlist not found: {name_or_id} ({e})")
    tracks = _tracks(data)
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return tracks


def search(yt: YTMusic, track: dict):
    title = track.get("name") or ""
    artist = track["artists"][0].get("name", "") if track.get("artists") else ""
    short = common.clean_title(title)
    base = title.split("(")[0].split("[")[0].strip()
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
        return common.pick_match(track, results)

    queries = [f"{title} {artist}".strip()]
    if short and short != common.normalize(title):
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


def write(tracks: list[dict], name: str, dry_run: bool = False, playlist: str | None = None) -> None:
    tracks = common.dedupe_tracks(tracks)
    print(f"Unique tracks: {len(tracks)}.", file=sys.stderr)

    target = playlist or name
    yt = client()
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
        key = common.track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []])
        if key in existing_keys:
            continue

        match = search(yt, track)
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
        print(f"  + {label}" + (f"  →  {match['title']}" if common.normalize(match["title"]) != common.normalize(track.get("name") or "") else ""))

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

"""Tidal: liked tracks as a source and playlists as a destination (tidalapi)."""

import os
import sys
from pathlib import Path

from tidalapi import Config, Session, Track as TidalTrack

import spotify2ytmusic as s2y
from spotify2ytmusic import CACHE, clean_title, pick_match, track_key

SESSION_FILE = CACHE / "tidal_session.json"
CHUNK = 100


def _session() -> Session:
    s2y.load_env(Path(__file__).with_name(".env"))
    config = Config()
    if os.environ.get("TIDAL_CLIENT_ID"):
        config.client_id = os.environ["TIDAL_CLIENT_ID"]
        config.client_secret = os.environ.get("TIDAL_CLIENT_SECRET", "")
    s = Session(config)
    if SESSION_FILE.exists():
        try:
            if s.load_session_from_file(SESSION_FILE) and s.check_login():
                return s
        except Exception:
            pass

    print("Tidal sign-in required: open the link below and confirm.", file=sys.stderr)
    s.login_oauth_simple(lambda text: print(text, file=sys.stderr))
    if not s.check_login():
        sys.exit("Tidal: sign-in failed.")
    CACHE.mkdir(parents=True, exist_ok=True)
    s.save_session_to_file(SESSION_FILE)
    SESSION_FILE.chmod(0o600)
    return s


def _artists(track) -> list[dict]:
    artists = track.artists or ([track.artist] if track.artist else [])
    return [{"name": a.name or ""} for a in artists if a]


def read_liked() -> list[dict]:
    s = _session()
    print("Reading Tidal...", file=sys.stderr)
    tracks, offset = [], 0
    while True:
        chunk = s.user.favorites.tracks(limit=100, offset=offset) or []
        if not chunk:
            break
        tracks += chunk
        offset += len(chunk)
    print(f"Tidal liked tracks: {len(tracks)}.", file=sys.stderr)
    return [
        {
            "name": t.name or "",
            "artists": _artists(t),
            "duration_ms": (t.duration or 0) * 1000,
        }
        for t in tracks
    ]


def _search(session: Session, track: dict) -> dict | None:
    title = track.get("name") or ""
    artist = track["artists"][0].get("name", "") if track.get("artists") else ""
    queries = [f"{title} {artist}".strip()]
    if artist:
        queries.append(f"{artist} {title}".strip())

    for query in queries:
        try:
            result = session.search(query, models=[TidalTrack], limit=10)
        except Exception:
            continue
        items = []
        for item in result.get("tracks") or []:
            if not item.id:
                continue
            items.append({
                "videoId": str(item.id),
                "title": item.name or "",
                "duration_seconds": item.duration or 0,
                "artists": _artists(item),
                "resultType": "song",
            })
        match = pick_match(track, items)
        if match:
            return match
    return None


def list_playlists() -> list:
    session = _session()
    playlists = session.user.playlists()
    for playlist in playlists:
        print(f"{playlist.name} — {playlist.id} ({playlist.num_tracks})")
    return playlists


def _find_playlist(session: Session, name_or_id: str):
    for playlist in session.user.playlists():
        if str(playlist.id) == str(name_or_id):
            return playlist
        if (playlist.name or "").lower() == name_or_id.lower():
            return playlist
    return None


def read_playlist(name_or_id: str) -> list[dict]:
    session = _session()
    playlist = _find_playlist(session, name_or_id)
    if not playlist:
        sys.exit(f"Tidal playlist not found: {name_or_id}")
    print(f"Reading Tidal playlist: {playlist.name}", file=sys.stderr)
    tracks, offset = [], 0
    while True:
        chunk = playlist.tracks(limit=100, offset=offset) or []
        if not chunk:
            break
        tracks += chunk
        offset += len(chunk)
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return [
        {
            "name": t.name or "",
            "artists": _artists(t),
            "duration_ms": (t.duration or 0) * 1000,
        }
        for t in tracks
    ]


def _ensure_playlist(session: Session, name: str):
    playlist = _find_playlist(session, name)
    if playlist:
        return playlist, False
    playlist = session.user.create_playlist(name, "Transferred by transfer-my-music")
    print(f"Created Tidal playlist: {name}", file=sys.stderr)
    return playlist, True


def _playlist_index(playlist) -> tuple[set[str], set[str]]:
    keys, ids = set(), set()
    tracks, offset = [], 0
    while True:
        chunk = playlist.tracks(limit=100, offset=offset) or []
        if not chunk:
            break
        tracks += chunk
        offset += len(chunk)
    for t in tracks:
        if not t.id:
            continue
        ids.add(str(t.id))
        keys.add(track_key(t.name or "", [a.get("name", "") for a in _artists(t)]))
    return keys, ids


def write_playlist(
    tracks: list[dict], name: str, dry_run: bool = False, playlist: str | None = None
) -> None:
    session = _session()
    target = playlist or name
    playlist = None
    created = False
    if not dry_run:
        playlist, created = _ensure_playlist(session, target)

    if playlist and not created:
        existing_keys, existing_ids = _playlist_index(playlist)
        print(f"Playlist already has {len(existing_ids)} tracks.", file=sys.stderr)
    else:
        existing_keys, existing_ids = set(), set()
        if dry_run:
            print(f"Playlist '{target}' will be created on a real run.", file=sys.stderr)

    selected: list[str] = []
    buffer: list[str] = []
    added_ids = set(existing_ids)
    not_found = 0
    missing: list[str] = []

    for i, track in enumerate(tracks, 1):
        if i % 40 == 0:
            print(f"… {i}/{len(tracks)}", file=sys.stderr)
        artists = ", ".join(a.get("name", "") for a in track.get("artists") or []) or "?"
        label = f"{artists} — {track.get('name')}"
        key = track_key(track.get("name") or "", [a.get("name", "") for a in track.get("artists") or []])
        if key in existing_keys:
            continue

        match = _search(session, track)
        if not match:
            not_found += 1
            missing.append(label)
            print(f"  not found: {label}")
            continue
        tidal_id = match["videoId"]
        if tidal_id in added_ids:
            continue
        added_ids.add(tidal_id)
        selected.append(tidal_id)
        buffer.append(tidal_id)
        print(f"  + {label}" + (f"  →  {match['title']}" if clean_title(match["title"]) != clean_title(track.get("name") or "") else ""))

        if not dry_run and len(buffer) >= CHUNK:
            playlist.add(buffer, allow_duplicates=False, limit=CHUNK)
            buffer.clear()

    if buffer and not dry_run:
        playlist.add(buffer, allow_duplicates=False, limit=CHUNK)

    print()
    print(f"Already in playlist:     {len(existing_ids)}")
    print(f"{'Would add' if dry_run else 'Added'}:        {len(selected)}")
    print(f"Not found:               {not_found}")
    if playlist is not None:
        url = getattr(playlist, "share_url", None) or f"https://tidal.com/browse/playlist/{playlist.id}"
        print(f"Playlist: {url}")

    if not_found:
        out = Path(__file__).with_name("not_found_tidal.txt")
        out.write_text("\n".join(missing) + "\n")
        print(f"Missing tracks written to {out.name}")


def self_test() -> None:
    track = {"name": "Karma Police", "duration_ms": 238000,
             "artists": [{"name": "Radiohead"}]}
    items = [{
        "videoId": "1", "title": "Karma Police", "duration_seconds": 237,
        "artists": [{"name": "Radiohead"}], "resultType": "song",
    }]
    assert pick_match(track, items)["videoId"] == "1"
    print("tidal self-test ok")

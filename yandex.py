"""Yandex Music source: liked tracks and playlists."""

import os
import sys
from pathlib import Path

from yandex_music import Client as YandexClient
from yandex_music.exceptions import UnauthorizedError, YandexMusicError

import common

TOKEN_FILE = common.CACHE / "yandex_token"


def auth() -> YandexClient:
    token = (os.environ.get("YANDEX_TOKEN") or "").strip()
    if not token and TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text().strip()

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

    common.CACHE.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token)
    TOKEN_FILE.chmod(0o600)
    return client


def _tracks_from_shorts(client: YandexClient, shorts: list) -> list:
    tracks = {str(s.id): s.track for s in shorts if s.track and s.track.title}
    missing = [str(s.id) for s in shorts if str(s.id) not in tracks]
    for i in range(0, len(missing), 100):
        for track in client.tracks(missing[i : i + 100]) or []:
            if track.title:
                tracks[str(track.id)] = track
    return [tracks[str(s.id)] for s in shorts if str(s.id) in tracks]


def _to_common(track) -> dict:
    return {
        "name": track.title or "",
        "artists": [{"name": a.name or ""} for a in track.artists or []],
        "duration_ms": track.duration_ms or 0,
    }


def read_liked() -> list[dict]:
    client = auth()
    print("Reading Yandex Music liked tracks...", file=sys.stderr)
    liked = client.users_likes_tracks()
    shorts = (liked.tracks or []) if liked else []
    tracks = [_to_common(t) for t in _tracks_from_shorts(client, shorts)]
    print(f"Yandex Music liked tracks: {len(tracks)}.", file=sys.stderr)
    return tracks


def list_playlists() -> list:
    client = auth()
    playlists = client.users_playlists_list() or []
    for playlist in playlists:
        print(f"{playlist.title} — {playlist.kind} ({playlist.track_count})")
    return playlists


def find_playlist(name_or_id: str):
    client = auth()
    for playlist in client.users_playlists_list() or []:
        if str(playlist.kind) == str(name_or_id):
            return playlist
        if (playlist.title or "").lower() == name_or_id.lower():
            return playlist
    return None


def read_playlist(name_or_id: str) -> list[dict]:
    client = auth()
    found = find_playlist(name_or_id)
    if not found:
        sys.exit(f"Yandex Music playlist not found: {name_or_id}")
    playlist = client.users_playlists(found.kind, user_id=found.uid)
    if isinstance(playlist, list):
        playlist = playlist[0] if playlist else None
    if not playlist:
        sys.exit(f"Yandex Music playlist not found: {name_or_id}")
    print(f"Reading Yandex Music playlist: {playlist.title}", file=sys.stderr)
    tracks = [_to_common(t) for t in _tracks_from_shorts(client, playlist.tracks or [])]
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return tracks

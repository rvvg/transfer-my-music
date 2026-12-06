"""Deezer: liked tracks as a source and playlists as a destination."""

import json
import os
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

import spotify2ytmusic as s2y
from spotify2ytmusic import CACHE, clean_title, pick_match, track_key

API = "https://api.deezer.com"
AUTH_URL = "https://connect.deezer.com/oauth/auth.php"
TOKEN_URL = "https://connect.deezer.com/oauth/access_token.php"
TOKEN_FILE = CACHE / "deezer_token.json"
CHUNK = 100


def _redirect_uri() -> str:
    return os.environ.get("DEEZER_REDIRECT_URI", "http://127.0.0.1:8889/callback")


def _app() -> tuple[str, str]:
    s2y.load_env(Path(__file__).with_name(".env"))
    app_id = os.environ.get("DEEZER_APP_ID")
    secret = os.environ.get("DEEZER_APP_SECRET")
    if not app_id or not secret:
        sys.exit("Set DEEZER_APP_ID and DEEZER_APP_SECRET (see README).")
    return app_id, secret


def _token() -> str:
    if TOKEN_FILE.exists():
        try:
            data = json.loads(TOKEN_FILE.read_text())
        except ValueError:
            data = {}
        if data.get("access_token") and (
            not data.get("expires_at") or data["expires_at"] > time.time() + 60
        ):
            return data["access_token"]
    return _login()


def _login() -> str:
    app_id, secret = _app()
    url = AUTH_URL + "?" + urlencode({
        "app_id": app_id,
        "redirect_uri": _redirect_uri(),
        "perms": "basic_access,manage_library,offline_access",
    })

    class Handler(BaseHTTPRequestHandler):
        code = None

        def do_GET(self):
            Handler.code = (parse_qs(urlparse(self.path).query).get("code") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h2>Deezer connected. You can close this tab.</h2>".encode())

        def log_message(self, *args):
            pass

    port = urlparse(_redirect_uri()).port or 80
    server = HTTPServer(("127.0.0.1", port), Handler)
    print(f"Open this URL to sign in to Deezer:\n  {url}", file=sys.stderr)
    webbrowser.open(url)
    while Handler.code is None:
        server.handle_request()
    server.server_close()
    if not Handler.code:
        sys.exit("Deezer did not return an authorization code.")

    r = requests.get(TOKEN_URL, params={
        "app_id": app_id,
        "secret": secret,
        "code": Handler.code,
        "output": "json",
    }, timeout=30)
    r.raise_for_status()
    data = r.json()
    token = data.get("access_token")
    if not token:
        sys.exit(f"Deezer did not issue a token: {data}")

    CACHE.mkdir(parents=True, exist_ok=True)
    expires = int(data.get("expires") or 0)
    TOKEN_FILE.write_text(json.dumps({
        "access_token": token,
        "expires_at": time.time() + expires if expires else 0,
    }))
    TOKEN_FILE.chmod(0o600)
    return token


def _request(method: str, path: str, *, retry: bool = True, **kwargs):
    params = dict(kwargs.pop("params", {}))
    data = dict(kwargs.pop("data", {}))
    params["access_token"] = _token()
    r = requests.request(method, API + path, params=params or None, data=data or None, timeout=30)
    r.raise_for_status()
    result = r.json()
    if isinstance(result, dict) and result.get("error"):
        message = str(result["error"].get("message", result["error"]))
        if retry and ("token" in message.lower() or result["error"].get("code") in (300, 401)):
            TOKEN_FILE.unlink(missing_ok=True)
            return _request(method, path, retry=False, params=params, data=data)
        sys.exit(f"Deezer: {message}")
    return result


def _me() -> dict:
    return _request("GET", "/user/me")


def _paged(path: str, **params) -> list[dict]:
    out, index = [], 0
    while True:
        page = _request("GET", path, params={**params, "limit": 100, "index": index})
        chunk = page.get("data") or []
        out += chunk
        if len(chunk) < 100:
            return out
        index += 100


def read_liked() -> list[dict]:
    user_id = _me()["id"]
    print("Reading Deezer...", file=sys.stderr)
    tracks = _paged(f"/user/{user_id}/tracks")
    print(f"Deezer liked tracks: {len(tracks)}.", file=sys.stderr)
    return [
        {
            "name": t.get("title") or "",
            "artists": [{"name": (t.get("artist") or {}).get("name", "")}],
            "duration_ms": (t.get("duration") or 0) * 1000,
        }
        for t in tracks
    ]


def _search(track: dict) -> dict | None:
    title = track.get("name") or ""
    artist = track["artists"][0].get("name", "") if track.get("artists") else ""
    queries = [f"{title} {artist}".strip()]
    if artist:
        queries.append(f"{artist} {title}".strip())

    for query in queries:
        result = _request("GET", "/search/track", params={"q": query, "limit": 10})
        items = []
        for item in result.get("data") or []:
            if not item.get("id"):
                continue
            items.append({
                "videoId": str(item["id"]),
                "title": item.get("title") or "",
                "duration_seconds": item.get("duration") or 0,
                "artists": [{"name": (item.get("artist") or {}).get("name", "")}],
                "resultType": "song",
            })
        match = pick_match(track, items)
        if match:
            return match
    return None


def list_playlists() -> list[dict]:
    user_id = _me()["id"]
    playlists = _paged(f"/user/{user_id}/playlists")
    for playlist in playlists:
        print(f"{playlist.get('title')} — {playlist.get('id')} ({playlist.get('nb_tracks')})")
    return playlists


def _find_playlist(name_or_id: str) -> dict | None:
    user_id = _me()["id"]
    for playlist in _paged(f"/user/{user_id}/playlists"):
        if str(playlist.get("id")) == str(name_or_id):
            return playlist
        if (playlist.get("title") or "").lower() == name_or_id.lower():
            return playlist
    return None


def read_playlist(name_or_id: str) -> list[dict]:
    _token()
    playlist = _find_playlist(name_or_id)
    if not playlist:
        sys.exit(f"Deezer playlist not found: {name_or_id}")
    print(f"Reading Deezer playlist: {playlist.get('title')}", file=sys.stderr)
    tracks = _paged(f"/playlist/{playlist['id']}/tracks")
    print(f"Tracks in playlist: {len(tracks)}.", file=sys.stderr)
    return [
        {
            "name": t.get("title") or "",
            "artists": [{"name": (t.get("artist") or {}).get("name", "")}],
            "duration_ms": (t.get("duration") or 0) * 1000,
        }
        for t in tracks
    ]


def _ensure_playlist(name: str) -> tuple[str, bool]:
    playlist = _find_playlist(name)
    if playlist:
        return str(playlist["id"]), False
    result = _request("POST", "/user/me/playlists", params={"title": name})
    if not result.get("id"):
        sys.exit(f"Deezer did not create the playlist: {result}")
    print(f"Created Deezer playlist: {name}", file=sys.stderr)
    return str(result["id"]), True


def _playlist_index(playlist_id: str) -> tuple[set[str], set[str]]:
    keys, ids = set(), set()
    for t in _paged(f"/playlist/{playlist_id}/tracks"):
        if not t.get("id"):
            continue
        ids.add(str(t["id"]))
        keys.add(track_key(t.get("title") or "", [(t.get("artist") or {}).get("name", "")]))
    return keys, ids


def write_playlist(
    tracks: list[dict], name: str, dry_run: bool = False, playlist: str | None = None
) -> None:
    _token()  # authenticate before searching
    target = playlist or name
    playlist_id, created = (None, False)
    if not dry_run:
        playlist_id, created = _ensure_playlist(target)

    if playlist_id and not created:
        existing_keys, existing_ids = _playlist_index(playlist_id)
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

        match = _search(track)
        if not match:
            not_found += 1
            missing.append(label)
            print(f"  not found: {label}")
            continue
        deezer_id = match["videoId"]
        if deezer_id in added_ids:
            continue
        added_ids.add(deezer_id)
        selected.append(deezer_id)
        buffer.append(deezer_id)
        print(f"  + {label}" + (f"  →  {match['title']}" if clean_title(match["title"]) != clean_title(track.get("name") or "") else ""))

        if not dry_run and len(buffer) >= CHUNK:
            _request("POST", f"/playlist/{playlist_id}/tracks", params={"songs": ",".join(buffer)})
            buffer.clear()

    if buffer and not dry_run:
        _request("POST", f"/playlist/{playlist_id}/tracks", params={"songs": ",".join(buffer)})

    print()
    print(f"Already in playlist:     {len(existing_ids)}")
    print(f"{'Would add' if dry_run else 'Added'}:        {len(selected)}")
    print(f"Not found:               {not_found}")
    if playlist_id:
        print(f"Playlist: https://www.deezer.com/playlist/{playlist_id}")

    if not_found:
        out = Path(__file__).with_name("not_found_deezer.txt")
        out.write_text("\n".join(missing) + "\n")
        print(f"Missing tracks written to {out.name}")


def self_test() -> None:
    # only checks the search-result conversion, no network
    track = {"name": "Karma Police", "duration_ms": 238000,
             "artists": [{"name": "Radiohead"}]}
    items = [{
        "videoId": "1", "title": "Karma Police", "duration_seconds": 237,
        "artists": [{"name": "Radiohead"}], "resultType": "song",
    }]
    assert pick_match(track, items)["videoId"] == "1"
    print("deezer self-test ok")

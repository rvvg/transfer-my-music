# transfer-my-music

<p align="center">
  <a href="https://music.yandex.ru"><img src="https://upload.wikimedia.org/wikipedia/commons/e/e7/Yandex_Music_icon.svg" width="36" alt="Yandex Music" title="Yandex Music"></a>
  &nbsp;&nbsp;
  <a href="https://open.spotify.com"><img src="https://cdn.simpleicons.org/spotify/1DB954" width="36" alt="Spotify" title="Spotify"></a>
  &nbsp;&nbsp;
  <a href="https://music.youtube.com"><img src="https://cdn.simpleicons.org/youtubemusic/FF0000" width="36" alt="YouTube Music" title="YouTube Music"></a>
  &nbsp;&nbsp;
  <a href="https://www.deezer.com"><img src="https://cdn.simpleicons.org/deezer/A238FF" width="36" alt="Deezer" title="Deezer"></a>
  &nbsp;&nbsp;
  <a href="https://tidal.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://cdn.simpleicons.org/tidal/FFFFFF">
      <img src="https://cdn.simpleicons.org/tidal/000000" width="36" alt="Tidal" title="Tidal">
    </picture>
  </a>
</p>

A command-line tool for moving liked tracks and playlists between **Yandex Music, Spotify,
YouTube Music, Deezer and Tidal**.

It reads a source library (liked tracks or a specific playlist), matches every track in the
destination catalog using title, artist and duration (including transliteration), and writes the
result to liked songs or a playlist. Transfers are resumable: rerunning the same command skips
tracks that are already there.

## Features

- **Five services**: Yandex Music, Spotify, YouTube Music, Deezer, Tidal.
- **Liked tracks or a specific playlist** as the source.
- **Liked songs or a specific playlist** as the destination (playlists only where the service
  supports them; Spotify can write to either).
- **Combine sources**: `--from yandex,spotify` merges and deduplicates both libraries.
- **Resumable**: writes incrementally and keeps a match cache, so a rerun continues where it
  stopped.
- **Reasonable matching**: normalizes `feat.`, `Remastered`, deluxe editions, Cyrillic/Latin
  transliteration, translated titles, and checks duration.
- **No audio processing**: only metadata and catalog links are transferred.

## Supported directions

| Destination | From liked tracks | From a playlist |
|---|---|---|
| Spotify | yes (Liked Songs) | yes |
| YouTube Music | yes (playlist) | yes |
| Deezer | yes (playlist) | yes |
| Tidal | yes (playlist) | yes |

Sources can be `yandex`, `spotify`, `youtube`, `deezer`, `tidal`, `both` (Yandex + Spotify) or
`all`, optionally comma-separated. The destination service is automatically removed from the
source list.

## Requirements

- Python 3.10+ and [uv](https://docs.astral.sh/uv/).
- A Spotify app (and Spotify Premium for the app owner in development mode).
- A Deezer app (free) if you use Deezer.
- Accounts on the services you transfer between.

## Installation

```sh
git clone https://github.com/rvvg/transfer-my-music.git
cd transfer-my-music
cp .env.example .env
```

`uv` installs the Python dependencies declared in the script metadata on first run.

## Configuration

### Spotify

1. Create an app at https://developer.spotify.com/dashboard.
2. Add the redirect URI `http://127.0.0.1:8888/callback`.
3. Enable **Web API** and copy the Client ID and Client secret into `.env`:

```dotenv
SPOTIFY_CLIENT_ID=...
SPOTIFY_CLIENT_SECRET=...
```

The first Spotify run opens a browser. Playlist operations use a separate token cache because
they require additional scopes.

### Yandex Music

No manual token is needed. The first run prints a verification URL and code (`ya.ru/device`);
the token is cached in `~/.cache/transfer-my-music/yandex_token`.

### YouTube Music

The easiest path is browser cookies:

1. Sign in at https://music.youtube.com.
2. Open DevTools → Network, find a `POST /browse` request.
3. Right-click → **Copy → Copy as cURL**.
4. Run:

```sh
pbpaste | ./yt_auth_from_curl.py
```

The helper writes `browser.json` with mode `600` and verifies the sign-in. Alternatively, paste
raw request headers into `uvx ytmusicapi browser`, or use OAuth with
`YT_CLIENT_ID`/`YT_CLIENT_SECRET`.

### Deezer

1. Create an app at https://developers.deezer.com.
2. Set the redirect URI to `http://127.0.0.1:8889/callback`.
3. Add the credentials to `.env`:

```dotenv
DEEZER_APP_ID=...
DEEZER_APP_SECRET=...
```

The first Deezer run opens a browser. The token is cached in
`~/.cache/transfer-my-music/deezer_token.json`.

### Tidal

`tidalapi` uses Tidal's OAuth device flow. The first run prints a link; open it and confirm.
The session is cached in `~/.cache/transfer-my-music/tidal_session.json`. To use your own Tidal
application, set `TIDAL_CLIENT_ID` and `TIDAL_CLIENT_SECRET`.

## Usage

### Liked tracks

```sh
# Yandex Music -> Spotify Liked Songs
./transfer-my-music --from yandex --to spotify

# Spotify -> a new YouTube Music playlist
./transfer-my-music --from spotify --to youtube

# Merge Yandex and Spotify into Deezer
./transfer-my-music --from yandex,spotify --to deezer

# Everything into Tidal (Yandex, Spotify, YouTube Music and Deezer)
./transfer-my-music --from all --to tidal
```

### Playlists

`--from-playlist` and `--to-playlist` accept a playlist name or ID. A name is matched
case-insensitively; for destinations, the playlist is created if it does not exist.
`"Playlists"` below is just an example name.

```sh
# Spotify playlist -> Tidal playlist
./transfer-my-music \
  --from spotify --from-playlist "Playlists" \
  --to tidal --to-playlist "Playlists"

# YouTube Music playlist -> Spotify playlist
./transfer-my-music \
  --from youtube --from-playlist "Playlists" \
  --to spotify --to-playlist "Playlists"
```

List available playlists first:

```sh
./transfer-my-music --list-playlists --from spotify
./transfer-my-music --list-playlists --to youtube
```

### Common flags

| Flag | Description |
|---|---|
| `--dry-run` | Match and print results without writing anything. |
| `--limit N` | Process only the first N tracks. |
| `--workers N` | Parallel Spotify searches (default: 5). |
| `--name NAME` | Default playlist name for YouTube Music/Deezer/Tidal when `--to-playlist` is omitted. |
| `--self-test` | Run offline matching/parser self-tests. |

## How it works

1. **Read** liked tracks or the requested playlist from each source.
2. **Normalize** titles and artists: lowercase, Unicode normalization, punctuation cleanup,
   `feat.`/`Remastered` noise, Cyrillic↔Latin transliteration.
3. **Search** the destination catalog and score candidates by title similarity, artist match and
   duration. For Cyrillic tracks, a relaxed exact-title/duration rule handles translated artist
   names.
4. **Write** in batches: Spotify 40 URIs per request for Liked Songs and 100 for playlists;
   YouTube Music, Deezer and Tidal use 100 items per request.
5. **Record misses** in `not_found*.txt` and keep matched Spotify IDs in
   `~/.cache/transfer-my-music/spotify_matches.json`.

## Limitations

- **Apple Music is not supported**: it requires a paid Apple Developer Program membership, an
  ES256 MusicKit developer token and a Music User Token.
- **Amazon Music** has no public API; **VK Music** is unofficial and restricted; **SoundCloud**
  has effectively closed new API registrations.
- Yandex Music and YouTube Music APIs are unofficial. They can change, geo-block requests or
  revoke tokens at any time.
- Spotify development-mode quotas are small. When the quota is exhausted the tool reports the
  reset time instead of sleeping; matched results are cached.
- Matching is heuristic. Obscure editions, transliterations and translations can end up in the
  `not_found*.txt` files.
- Only tracks are transferred; playlists and albums are not copied as entities.
- YouTube Music cannot batch-populate Liked Songs, so the destination is a private playlist tied
  to the signed-in channel.
- Tidal and Deezer need their own accounts; some Tidal actions may require an active
  subscription.

## Security and privacy

- OAuth tokens are cached under `~/.cache/transfer-my-music/`. Existing caches from the old
  `~/.cache/yandex2spotify/` directory are migrated automatically on first run.
- `.env` (client secrets), `browser.json`/`oauth.json` (YouTube cookies) and transfer logs stay in
  the project directory and are excluded from git.
- Browser cookies for YouTube Music are equivalent to account access. Keep `browser.json`
  private and never paste it into chat or issues.

## Project structure

| File | Purpose |
|---|---|
| `transfer-my-music` | CLI and service dispatcher (PEP 723 script). |
| `common.py` | Shared matching, transliteration, env loading and cache path. |
| `spotify.py` | Spotify source/destination (liked songs and playlists). |
| `yandex.py` | Yandex Music source (liked tracks and playlists). |
| `youtube.py` | YouTube Music source/destination (liked songs and playlists). |
| `deezer.py` | Deezer source/destination. |
| `tidal.py` | Tidal source/destination. |
| `yt_auth_from_curl.py` | Builds `browser.json` from a DevTools cURL copy. |

## Development

```sh
./transfer-my-music --self-test
```

The scripts use [PEP 723](https://peps.python.org/pep-0723/) inline dependency metadata, so no
virtualenv or `requirements.txt` is required. Run them with `uv run <script>` or directly via the
shebang.

## Disclaimer

This project is not affiliated with Yandex, Spotify, Google/YouTube, Deezer or Tidal. Use it in
accordance with each service's terms of service. The authors are not responsible for account
restrictions or data loss.

## License

MIT — see [LICENSE](LICENSE).

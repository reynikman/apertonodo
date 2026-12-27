# Apertonodo

English | [Русский](README.ru.md)

Apertonodo is a self-hosted music, podcast, and audiobook server. Apertono is
its client family across **Web / PWA** (`/app/`), **Desktop** (macOS & Windows),
and **Android** (plus OpenSubsonic at `/rest/`). You search a catalog, press Play,
and the music starts. Your own music folder works too.

Apertonodo contains no music sources; extensions are installed by the user.
The list of extensions: [github.com/apertono/extensions](https://github.com/apertono/extensions).

- **Catalog.** Search by artist, album and song through MusicBrainz.
  Covers come from the Cover Art Archive.
- **Your folder.** Put music files into a folder on the server; the app plays them.
- **Extensions.** Where the music comes from is decided by small separate services.
  Three come with the install: `folder` (your music folder), `archive` (Internet Archive) and
  `lyrics` (LRCLIB lyrics). More extensions, including source extensions: https://github.com/apertono/extensions
- **Accounts.** Every person has a name and a password. No ads, no third-party analytics or tracking.
- **Web, Desktop & OpenSubsonic.** Built-in Web / PWA player at `/app/` with persistent sessions, M3U8/XSPF playlist export, and optional privacy-safe client error reports (`POST /v1/reports`), thin Tauri v2 desktop wrapper (`v0.9.7` for macOS & Windows from GitHub Releases with `/v1/health` pre-check, cancelable connect, local diagnostic log, and macOS Local Network helper), and OpenSubsonic API at `/rest/`.

## Screenshots (Dark Obsidian 2.0)

| Desktop — Catalog & Now Playing | Desktop — Library & Import |
|---|---|
| ![Apertono Web/Desktop catalog and Now Playing drawer](docs/screenshots/desktop-catalog-player.png) | ![Apertono Web/Desktop library and playlist import wizard](docs/screenshots/desktop-library-import.png) |

<p align="center">
  <img src="docs/screenshots/mobile-player.png" alt="Apertono mobile PWA compact player and 5-tab navigation" width="320">
</p>

## Status: v0.9.7-beta (pre-1.0)

Version `v0.9.7-beta` (server, Web / PWA `/app/`, Desktop `0.9.7`, Android APK `0.9.7-beta+3` — see
[docs/release-notes-0.9.7-beta.md](docs/release-notes-0.9.7-beta.md)) is running in production.
What works: catalog search, Play, your music folder, extensions, accounts, playlists,
M3U8/XSPF export, local dislike blacklist, history, podcasts, audiobooks, built-in
Web / PWA player (`/app/`), Desktop app (macOS & Windows in GitHub Releases), and OpenSubsonic API (`/rest/`).

Not ready yet for `1.0`:

- iPhone native app: coming later (for now use Android, Web / PWA `/app/`, or an OpenSubsonic client like Amperfy).
- Extensions are added on the server, not from the app: `./scripts/extension.sh add <name>`.
- Search ranking on very broad queries is still being tuned.
- Non-code `1.0` gates: multi-week listening test, 5–10 Android phone models, and fresh third-party install.

## Requirements

Server:

- Linux, x86_64
- Docker with Docker Compose v2 (check: `docker compose version`)
- `git` and `curl`

Phone: Android 7.0 or newer (the app's `minSdk` is 24).

## Install the server

```bash
git clone https://github.com/reynikman/apertonodo
cd apertonodo
./scripts/install.sh
```

The script does this, in order:

1. checks that Docker Compose works;
2. creates `.env` from `.env.example` with random secrets (API key, database
   password, password of the first user) and makes it readable only by you;
3. starts the server with `docker compose up -d --build`;
4. waits up to 120 seconds for `GET /v1/health`;
5. creates the first user `admin` and prints the address, the name and the password.

The first build downloads images and takes a few minutes. Save the password it prints.
It is also written in `.env`.

If `.env` already exists, the script keeps it and uses its secrets: if the first run stopped halfway, just run it again.
Check that the server is alive: `curl http://localhost:8088/v1/health`.

By default the server searches the online MusicBrainz and writes one line at start:
`catalog: no local MusicBrainz copy, using online MusicBrainz`.

If the app says "The catalog is not responding" (the server log: `catalog search failed: TimeoutError`), the machine cannot reach `musicbrainz.org` (it is blocked in some
countries). Set `MUSICBRAINZ_PROXY` in `.env` to an HTTP(S) proxy that can, then `docker compose up -d api`.

## Install the app (Web, Desktop & Android)

### Web / PWA (browser, iOS, desktop)

Open `http://<server address>:8088/app/` (or `https://<your domain>/app/` behind a reverse proxy) — visiting `/` redirects to `/app/` automatically. Sign in with `admin` and the password printed by `install.sh`. Over HTTPS you can install Apertono as a PWA ("Add to Home Screen" / browser install icon).

### Desktop (macOS & Windows)

Download the desktop wrapper from the **Releases** page, launch **Apertono**, enter your server URL, and sign in. On macOS the app stays running in the menu bar tray when you close the window; choose **Quit** from the tray or app menu to exit completely.

> **macOS note:** Release builds are currently ad-hoc signed for Apple Silicon (`arm64`, macOS 12+). On first launch macOS Gatekeeper may ask you to allow the app in *System Settings → Privacy & Security* (or right-click → Open).

### Android

1. Open the **Releases** page of this repository and download the latest `.apk`.
2. Open the file on the phone and allow installation from this source.
   The app's package name is `app.apertono.player`.
3. Start Apertono. Enter the server address (`http://<server address>:8088`),
   the name `admin` and the password printed by `install.sh`.

The client must reach the server: the same Wi-Fi, or a public address behind a
reverse proxy (below).

### Release assets guide

| Asset | Platform | Notes |
|---|---|---|
| `*.apk` | Android 7.0+ (`minSdk 24`) | Universal APK (`app.apertono.player`) |
| `*.dmg` | macOS 12+ (Apple Silicon `arm64`) | Ad-hoc signed; allow in Privacy & Security on first run |
| `*-setup.exe` | Windows 10/11 (`x64`) | Per-user NSIS installer |
| Web / PWA | Any modern browser | Built into the server at `/app/` — no separate download |

## `/admin` and Invite Codes

Open `http://<server address>:8088/admin` (or `https://<your domain>/admin`) and sign in as an administrator to check server status, add people, issue one-time sign-in codes, or revoke signed-in devices.

- Administrators never set passwords for other users. Clicking **Add** or **New sign-in code** generates a one-time invite code (shown once, alongside the `/app/` web player URL).
- The invited user opens `/app/` (or the Desktop / Android app), switches to **Invite code**, enters their username, the one-time code, and chooses their own password.

## Import from Spotify, Apple Music, M3U8, XSPF, and PLS

You can import existing libraries and playlists right from **Library → Playlists → Import** in the Web / Desktop player (or via `POST /v1/imports`):

- **Spotify** — official privacy export ZIP (`YourLibrary.json`, `Playlist*.json`)
- **Apple Music / iTunes** — exported `Library.xml`
- **Standard playlists** — `.m3u` / `.m3u8`, `.xspf`, `.pls`, or plain text `Artist - Track` lists

If you run behind nginx, make sure `client_max_body_size 16m;` is enabled (see [docs/reverse-proxy.md](docs/reverse-proxy.md)).

## Your music

`install.sh` creates the folder `./music` next to `docker-compose.yml`. Put music
files there; they appear in the app. To use another folder, set `MUSIC_PATH=/path/to/music`
in `.env` and run `docker compose up -d`.

## Extensions

The server asks extensions where to find music. Each one is added with one command, run in the
folder with `docker-compose.yml`; the command downloads the extension (into `./extensions`), updates `.env`
and starts it. Run again, it changes nothing. `install.sh` has already done this for all three.

| Extension | What it does | Add | Remove |
|---|---|---|---|
| `folder` | plays your music folder | `./scripts/extension.sh add folder` | `./scripts/extension.sh remove folder` |
| `archive` | plays from Internet Archive | `./scripts/extension.sh add archive` | `./scripts/extension.sh remove archive` |
| `lyrics` | song lyrics from LRCLIB | `./scripts/extension.sh add lyrics` | `./scripts/extension.sh remove lyrics` |

`./scripts/extension.sh list` shows which are on. More extensions, including source extensions:
https://github.com/apertono/extensions (the same command adds them; read what its page says about your
responsibility first).

Updated from an older version where `folder` and `lyrics` were part of `docker-compose.yml`: run
`./scripts/extension.sh add folder` and `./scripts/extension.sh add lyrics` once.
The extension contract is in `contracts/extension-api.md`.

## Home Assistant

A native HACS-compatible Home Assistant integration is available in a separate repository:
https://github.com/reynikman/apertonodo-homeassistant

It connects directly to the `/v1/*` REST API and provides UI Config Flow, Media Browser, managed playback queues, optional wrapper `media_player` entities, and native Assist LLM tools.

## Reverse proxy

To open the server from the internet, put it behind a reverse proxy with HTTPS.
The server port (`APERTONO_PORT`, 8088) serves plain HTTP without encryption: at home over the local network that is fine, from the internet only through a proxy with TLS.
What the proxy must do and an nginx example: [docs/reverse-proxy.md](docs/reverse-proxy.md).

## Update

```bash
git pull
docker compose up -d --build
```

Your accounts and library stay in the database volume. `.env` is not changed.

## Backup

Everything people created (accounts, library, playlists, history) is in the database.
Music files are not in the archive: copy your music folder yourself.

```bash
docker compose exec -T api cat /app/scripts/backup.sh > backup.sh
docker compose exec -T -e APERTONODO_PG_BIN=/usr/local/bin postgres sh -s -- \
    --database-url postgresql://music@/music --directory /tmp/backup < backup.sh
docker compose cp postgres:/tmp/backup ./backup
```

Details and how to check a restore: [docs/backup.md](docs/backup.md).

## License

MIT, see `LICENSE`. Licenses of third-party components: `THIRD_PARTY_NOTICES.md`.

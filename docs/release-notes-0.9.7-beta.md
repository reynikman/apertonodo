# Apertonodo v0.9.7-beta

Consolidated cross-platform beta release of Apertonodo (server, Web / PWA player, OpenSubsonic API), Apertono Desktop (`0.9.7` for macOS Apple Silicon and Windows x64), and the signed Android app (`0.9.7-beta+3`).

## Highlights

- **Web / PWA & Desktop Redesign (Dark Obsidian 2.0):**
  - Unified 4-zone layout (left library sidebar, persistent 72 px playback bar, Now Playing & queue side panel, main content canvas) with `GET /v1/web/home`, curated genre artwork, CoverGlow backdrop, pure-vector `aβ` brand icon, and strict zero-inline-style CSP.
  - Persistent web refresh sessions (`069_web_refresh_sessions`), media playback tickets (`068_web_media_tickets`), single-flight 401 refresh, M3U8/XSPF playlist export, local dislike blacklist, library filters, and opt-in privacy-safe client error reports (`POST /v1/reports`).
  - Apertono Desktop (`0.9.7`, Tauri v2) for macOS and Windows with dark native startup, `/v1/health` pre-check, cancelable connect, local diagnostic log, and 1-click macOS Local Network settings helper.
- **OpenSubsonic API (`/rest/`) & SQL Performance (`065`–`067`, `070`):**
  - Full OpenSubsonic compatibility layer verified with Feishin, Supersonic, Symfonium, and Amperfy (personal API keys, catalog browsing, search, streaming with `Range`, covers, playlists, favorites, ratings, scrobbling).
  - Migration `070_subsonic_search_perf.sql` adds 6 trigram and composite indexes, fast-path `search3` pagination for large catalogs, and `LATERAL` index-driven single-track resolution (`_RESOLVE_BATCH_SQL`).
- **Reliability, Quarantine & Backups:**
  - Persistent bad-audio quarantine (`bad_assets.json` with `.bak` recovery and file-version checks) and non-blocking background retry.
  - Hardened `backup.sh` and `restore_check.sh` with `.manifest.json` integrity checks (SHA-256, table row counts, `subsonic_catalog_ids` coverage) and PostgreSQL binary version auto-selection (`17 -> 16 -> 15`).
- **Android (`0.9.7-beta+3`):**
  - Added Android 17 `ACCESS_LOCAL_NETWORK` runtime request path in `MainActivity.kt` / `DeviceInfo.ensureLocalNetworkAccess()` for LAN servers (compatible with `targetSdk 36`, ready for `37`).
- **Extensions (`v0.9.7-beta`):**
  - Updated default extensions ref in `scripts/extension.sh` to `v0.9.7-beta` ([github.com/apertono/extensions](https://github.com/apertono/extensions)) with studio-vs-live filtering and persistent bad-audio quarantine.

## Upgrade

- **Server:** `git pull && docker compose up -d --build` (migrations `065`–`070` apply automatically on boot). Refresh extensions to `v0.9.7-beta` if installed.
- **Clients:** download the macOS `.dmg`, Windows `.exe`/`.msi`/portable, or signed Android `.apk` from [GitHub Releases](https://github.com/reynikman/apertonodo/releases/tag/v0.9.7-beta) and verify against `SHA256SUMS.txt`.

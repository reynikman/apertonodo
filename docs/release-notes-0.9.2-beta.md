# Apertonodo 0.9.2 (beta)

Follow-up pre-release hardening extension concurrency, error handling, and playback deadlines.

## What changed

- Updated default extensions ref in `scripts/extension.sh` to `v0.9.2-beta` ([github.com/apertono/extensions](https://github.com/apertono/extensions)).
- Hardened per-release file-selection locking (reference-counted locks without eviction races) and process-wide atomic release ownership across concurrent Plays and race cancellations.
- Bounded streaming range reads and cleanup deletes to the active playback deadline, rejected IPv6 scope IDs in discovered peers, tightened initialization-500 matching so unrelated I/O errors are never retried or masked, and added retry handling for peer hints on existing releases.

## Install or upgrade

Server: pull the release or run `./scripts/install.sh` (see README). Existing installations can refresh extensions from `v0.9.2-beta`.

# Apertonodo 0.9.4 (beta)

Follow-up reliability pre-release hardening background cleanup and error-body reading.

## What changed

- Updated default extensions ref in `scripts/extension.sh` to `v0.9.4-beta` ([github.com/apertono/extensions](https://github.com/apertono/extensions)).
- Moved rejected-release cleanup onto a bounded, deduplicated 2-worker pool so `Play` responses never block behind cleanup locks or timeouts.
- Stopped reading HTTP error bodies in `read_range()` as soon as the 4 KiB diagnostic cap is reached.

## Install or upgrade

Server: pull the release or run `./scripts/install.sh` (see README). Existing installations can refresh extensions from `v0.9.4-beta`.

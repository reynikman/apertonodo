# Apertonodo 0.9.1 (beta)

Maintenance pre-release focused on playback reliability and extension resilience.

## What changed

- Updated default extensions ref in `scripts/extension.sh` to `v0.9.1-beta` ([github.com/apertono/extensions](https://github.com/apertono/extensions)).
- Extension release `v0.9.1-beta` adds optional HTTP proxy configuration for network-restricted environments, enforces a single monotonic playback deadline across preparation steps, serializes concurrent multi-track file selection on the same release, and handles transient initialization races cleanly.

## Install or upgrade

Server: pull the release or run `./scripts/install.sh` (see README). Existing installations can refresh extensions from `v0.9.1-beta`.

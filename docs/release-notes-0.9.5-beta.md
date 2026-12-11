# Apertonodo 0.9.5 (beta)

Follow-up reliability pre-release closing a cleanup deduplication edge case.

## What changed

- Updated default extensions ref in `scripts/extension.sh` to `v0.9.5-beta` ([github.com/apertono/extensions](https://github.com/apertono/extensions)).
- Added atomic re-check queuing in the bounded release cleanup worker so a final cleanup request arriving while a worker is finishing is never dropped.

## Install or upgrade

Server: pull the release or run `./scripts/install.sh` (see README). Existing installations can refresh extensions from `v0.9.5-beta`.

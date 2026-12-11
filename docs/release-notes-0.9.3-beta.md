# Apertonodo 0.9.3 (beta)

Follow-up reliability pre-release closing boundary-race and deadline edge cases.

## What changed

- Updated default extensions ref in `scripts/extension.sh` to `v0.9.3-beta` ([github.com/apertono/extensions](https://github.com/apertono/extensions)).
- Added per-release lifecycle locking around release registration and deletion so a concurrent `Play` claiming a release at the exact delete boundary prevents deletion.
- Detached post-deadline release cleanup onto a bounded background thread so timed-out `Play` responses return immediately while rejected releases are still cleaned up.
- Bounded HTTP error response reading in `read_range()` to the active wall-clock deadline.

## Install or upgrade

Server: pull the release or run `./scripts/install.sh` (see README). Existing installations can refresh extensions from `v0.9.3-beta`.

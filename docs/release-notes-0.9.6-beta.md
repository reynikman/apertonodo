# Apertonodo v0.9.6-beta

## Performance & Reliability

- **Batched playability checks in library endpoints (`GET /v1/history`, `GET /v1/favorites`, `GET /v1/playlists/{id}`):** `Library.public()` now deduplicates `(norm(artist), title)` pairs across the response and resolves them in a single batched `catalog.playable_pairs()` call instead of sequential per-artist round-trips (measured `/v1/history` improvement on localhost: `4418 ms` -> `396-442 ms`).
- **Precomputed alphabetical and per-letter artist indexes (`063_alphabet_artists_ready.sql`, `064_alphabet_artists_hardening.sql`):** Materializes both the global alphabetical order and per-letter artist representatives inside `publish_catalog_open_names()` under advisory lock `17017` (matching `059_genre_artists_ready.sql`), reducing the `alphabet_artists` SQL query from `430.3 ms` (`10 745` buffers) to `0.21 ms` (`7` buffers; full HTTP `/v1/artists` `480 ms` -> `103-155 ms`) with single-snapshot `READ COMMITTED` reads and automatic fallback when unpopulated.
- **Cross-event-loop safety in `Playable`:** Background worker threads running their own event loops now use short-lived local HTTP clients via an explicit `client_factory` (and a non-closing transport wrapper for custom in-memory test transports), preventing cross-loop `RuntimeError` warnings without closing the owner transport.

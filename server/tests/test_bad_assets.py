"""Tests for quarantine reliability: non-blocking startup, corruption recovery, and file_version (P2-04..P2-06)."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.variants import BadAssetStore


class _SlowExtensions:
    def __init__(self, delay_s: float = 0.0, *, ok: bool = False) -> None:
        self.delay_s = delay_s
        self.ok = ok
        self.urls: dict[str, str] = {}
        self.calls: list[tuple[str, str, str | None]] = []

    def failed_sync(
        self,
        name: str,
        file_id: str,
        reason: str,
        *,
        file_version: str | None = None,
    ) -> bool:
        self.calls.append((name, file_id, file_version))
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        return self.ok

    def unquarantine_sync(
        self,
        name: str,
        file_id: str,
        *,
        file_version: str | None = None,
    ) -> bool:
        return self.ok


def test_corrupt_bad_assets_preserves_evidence_and_recovers_from_backup(tmp_path: Path) -> None:
    """P2-05: Corrupt bad_assets.json must not silently wipe quarantine; recovers from .bak and flags degraded."""
    store = BadAssetStore(tmp_path)
    store.mark_bad(
        "folder:track-1",
        ext_name="folder",
        ext_file_id="track-1",
        file_version="v1",
        ext_notified=False,
    )
    assert store.path.is_file()
    assert store.backup_path.is_file()
    assert store.status()["degraded"] is False

    # Corrupt primary file
    store.path.write_text("{corrupt json", encoding="utf-8")

    reloaded = BadAssetStore(tmp_path)
    assert reloaded.degraded is True
    assert reloaded.last_load_error and "corrupt_bad_assets" in reloaded.last_load_error
    assert reloaded.corrupt_backup_path is not None and reloaded.corrupt_backup_path.is_file()
    assert reloaded.is_bad("folder:track-1") is True
    assert reloaded.status()["degraded"] is True
    assert reloaded.status()["quarantined_count"] == 1


def test_is_bad_allows_recheck_on_confirmed_file_version_change(tmp_path: Path) -> None:
    """P2-06: New file_version may be retried while old quarantined file_version remains blocked."""
    store = BadAssetStore(tmp_path)
    store.mark_bad(
        "folder:track-2",
        ext_name="folder",
        ext_file_id="track-2",
        file_version="sha-old",
        ext_notified=True,
    )
    assert store.is_bad("folder:track-2") is True
    assert store.is_bad("folder:track-2", file_version="sha-old") is True
    assert store.is_bad("folder:track-2", file_version="sha-new") is False

    # Clearing after confirmed new version removes stale entry
    assert store.clear_if_version_changed("folder:track-2", "sha-old") is False
    assert store.clear_if_version_changed("folder:track-2", "sha-new") is True
    assert store.is_bad("folder:track-2") is False


def test_retry_pending_notifications_respects_max_duration_cap(tmp_path: Path) -> None:
    """P2-04: Bounded pass duration stops retrying when extension is slow/unavailable."""
    store = BadAssetStore(tmp_path)
    for i in range(5):
        store.mark_bad(
            f"folder:slow-{i}",
            ext_name="folder",
            ext_file_id=f"slow-{i}",
            file_version="v1",
            ext_notified=False,
        )
    ext = _SlowExtensions(delay_s=0.15, ok=False)
    started = time.monotonic()
    sent = store.retry_pending_notifications(ext, max_duration_s=0.2)
    elapsed = time.monotonic() - started
    assert sent == 0
    assert len(ext.calls) < 5
    assert elapsed < 0.6


def test_server_startup_not_blocked_by_unreachable_extension_quarantine(tmp_path: Path) -> None:
    """P2-04: Lifespan startup yields immediately even with pending quarantine retries."""
    store = BadAssetStore(tmp_path)
    store.mark_bad(
        "folder:down-1",
        ext_name="folder",
        ext_file_id="down-1",
        file_version="v1",
        ext_notified=False,
    )
    app = create_app(database_url=None, catalog=[], variant_dir=tmp_path)
    app.state.extensions = _SlowExtensions(delay_s=2.0, ok=False)

    t0 = time.monotonic()
    with TestClient(app) as client:
        startup_s = time.monotonic() - t0
        resp = client.get("/v1/health")
        assert resp.status_code == 200
    assert startup_s < 1.0, f"startup blocked by quarantine retry: {startup_s:.2f}s"

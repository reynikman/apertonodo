"""Tests for W3C-05: StreamCache ENOSPC eviction, storage health API, and rollback drill."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.admin as admin_module
from app import cache as cache_module
from app.admin import install_admin
from app.cache import StreamCache

REPO_ROOT = Path(__file__).resolve().parents[2]
DRILL_SCRIPT = REPO_ROOT / "scripts" / "rollback_drill.sh"
ADMIN_KEY = "k" * 32


def _make_managed_file(cache: StreamCache, name: str, payload: bytes, mtime: float) -> Path:
    digest = hashlib.sha256(name.encode()).hexdigest()
    path = cache.root / f"{digest}.flac"
    path.write_bytes(payload)
    os.utime(path, (mtime, mtime))
    return path


class _FakeConn:
    async def fetchrow(self, query: str, *args: Any) -> dict[str, int]:
        return {"total": 2, "active": 2, "admins": 1}

    async def fetchval(self, query: str, *args: Any) -> int:
        return 3

    async def close(self) -> None:
        return None


def _make_admin_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_admin: bool = True,
    storage: Any = None,
    cache_stats: Any = None,
) -> TestClient:
    async def fake_connect(dsn: str) -> _FakeConn:
        return _FakeConn()

    monkeypatch.setattr(admin_module.asyncpg, "connect", fake_connect)
    app = FastAPI()

    @app.middleware("http")
    async def _attach_user(request: Any, call_next: Any) -> Any:
        request.state.user = {"id": "u1", "is_admin": is_admin}
        return await call_next(request)

    install_admin(
        app,
        database_url="postgresql://user@db.example.test:5432/app",
        api_key=ADMIN_KEY,
        storage=storage,
        cache_stats=cache_stats,
    )
    return TestClient(app)


# --- StreamCache ENOSPC & concurrency ---------------------------------------------------------


@pytest.mark.parametrize(
    "cache_kwargs",
    [
        {"quota_bytes": 10_000},
        {"evict_on_enospc": True},
    ],
    ids=["via_quota", "explicit_evict_on_enospc"],
)
def test_enospc_evicts_only_oldest_unprotected_managed_file_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cache_kwargs: dict[str, Any],
) -> None:
    cache = StreamCache(tmp_path / "cache", **cache_kwargs)
    src = tmp_path / "src"
    src.mkdir()
    incoming = src / "incoming.flac"
    incoming.write_bytes(b"N" * 1000)

    now = time.time()
    # active_file is oldest and large enough to satisfy needed bytes;
    # if _active_dests protection were missing, it would be evicted first.
    active_file = _make_managed_file(cache, "active", b"A" * 1200, now - 300)
    kept_file = _make_managed_file(cache, "kept", b"K" * 1200, now - 200)
    evictable_file = _make_managed_file(cache, "evictable", b"E" * 1200, now - 100)
    unrelated = cache.root / "unrelated.txt"
    unrelated.write_bytes(b"U" * 1200)
    os.utime(unrelated, (now - 400, now - 400))
    custom_part = cache.root / "custom.part"
    custom_part.write_bytes(b"P" * 500)
    os.utime(custom_part, (now - 500, now - 500))

    cache._active_dests.add(active_file.resolve())
    real_copy = cache_module.shutil.copyfileobj
    attempts = 0

    def fail_once(source: Any, target: Any, *args: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            target.write(source.read(200))
            target.flush()
            raise OSError(errno.ENOSPC, "No space left on device")
        real_copy(source, target, *args)

    monkeypatch.setattr(cache_module.shutil, "copyfileobj", fail_once)
    with caplog.at_level(logging.WARNING, logger="apertonodo"):
        result = cache.put(incoming, keep={kept_file})

    assert attempts == 2
    assert result.parent == cache.root
    assert result.read_bytes() == b"N" * 1000
    assert not evictable_file.exists()
    assert active_file.exists()
    assert kept_file.exists()
    assert unrelated.exists()
    assert custom_part.exists()
    assert cache.no_space_count == 0
    assert cache.last_no_space_at is None
    assert caplog.records == []


def test_unrecoverable_enospc_tracks_count_cleans_part_and_logs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cache = StreamCache(tmp_path / "cache", evict_on_enospc=True)
    src = tmp_path / "src"
    src.mkdir()
    incoming = src / "private_song.flac"
    incoming.write_bytes(b"S" * 800)

    def always_full(source: Any, target: Any, *args: Any) -> None:
        target.write(source.read(100))
        target.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cache_module.shutil, "copyfileobj", always_full)
    with caplog.at_level(logging.WARNING, logger="apertonodo"):
        result = cache.put(incoming)

    assert result == incoming
    assert incoming.read_bytes() == b"S" * 800
    assert list(cache.root.iterdir()) == []
    assert cache.no_space_count == 1
    assert cache.last_no_space_at is not None
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "WARNING"
    assert caplog.records[0].getMessage() == "cache: copy failed ENOSPC (disk_full)"


def test_default_quota_none_preserves_existing_cache_files_on_enospc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = StreamCache(tmp_path / "cache")
    assert cache.evict_on_enospc is False
    src = tmp_path / "src"
    src.mkdir()
    existing = _make_managed_file(cache, "existing", b"X" * 1000, time.time() - 100)
    incoming = src / "new.flac"
    incoming.write_bytes(b"Y" * 500)

    def always_full(source: Any, target: Any, *args: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cache_module.shutil, "copyfileobj", always_full)
    assert cache.put(incoming) == incoming
    assert existing.exists()
    assert existing.read_bytes() == b"X" * 1000
    assert cache.no_space_count == 1


def test_concurrent_puts_of_same_file_do_not_delete_each_others_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Quota is tight enough that t1's partial .part file alone triggers _evict_for in t2.
    cache = StreamCache(tmp_path / "cache", quota_bytes=1200)
    src = tmp_path / "src"
    src.mkdir()
    song = src / "same.flac"
    payload = b"Z" * 1024
    song.write_bytes(payload)

    real_copy = cache_module.shutil.copyfileobj
    t1_part_written = threading.Event()
    t2_finished = threading.Event()
    t1_part_paths: list[Path] = []
    t1_part_existed_after_t2: list[bool] = []
    call_lock = threading.Lock()
    copy_calls = 0
    errors: list[BaseException] = []
    results: list[Path] = []

    def synchronized_copy(source: Any, target: Any, *args: Any) -> None:
        nonlocal copy_calls
        with call_lock:
            copy_calls += 1
            is_first = copy_calls == 1
        if is_first:
            target.write(source.read(512))
            target.flush()
            part_path = Path(target.name)
            t1_part_paths.append(part_path)
            t1_part_written.set()
            assert t2_finished.wait(timeout=5), "timed out waiting for second put"
            t1_part_existed_after_t2.append(part_path.exists())
        real_copy(source, target, *args)

    monkeypatch.setattr(cache_module.shutil, "copyfileobj", synchronized_copy)

    def worker1() -> None:
        try:
            results.append(cache.put(song))
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)
            t1_part_written.set()

    def worker2() -> None:
        try:
            results.append(cache.put(song))
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)
        finally:
            t2_finished.set()

    t1 = threading.Thread(target=worker1)
    t2 = threading.Thread(target=worker2)
    t1.start()
    assert t1_part_written.wait(timeout=5), "first put never created its .part file"
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    assert len(t1_part_paths) == 1
    assert t1_part_existed_after_t2 == [True]
    assert len(results) == 2
    assert results[0] == results[1]
    assert results[0].read_bytes() == payload
    assert list(cache.root.iterdir()) == [results[0]]


def test_quota_eviction_preserves_source_inside_cache_root(tmp_path: Path) -> None:
    cache = StreamCache(tmp_path / "cache", quota_bytes=600)
    source = cache.root / "local_source.flac"
    source.write_bytes(b"S" * 500)
    result = cache.put(source)
    assert source.exists()
    assert source.read_bytes() == b"S" * 500
    assert result.read_bytes() == b"S" * 500


# --- GET /v1/admin/storage/health -------------------------------------------------------------


@pytest.mark.parametrize(
    ("free_bytes", "low_env", "critical_env", "expected_status", "expected_low", "expected_crit"),
    [
        (1000, "500", "200", "ok", 500, 200),
        (400, "500", "200", "low", 500, 200),
        (150, "500", "200", "critical", 500, 200),
        (300, "200", "500", "ok", 200, 200),
        (150, "200", "500", "critical", 200, 200),
    ],
)
def test_storage_health_statuses_and_threshold_clamping(
    monkeypatch: pytest.MonkeyPatch,
    free_bytes: int,
    low_env: str,
    critical_env: str,
    expected_status: str,
    expected_low: int,
    expected_crit: int,
) -> None:
    monkeypatch.setenv("STORAGE_LOW_BYTES", low_env)
    monkeypatch.setenv("STORAGE_CRITICAL_BYTES", critical_env)
    probe = lambda: {"total_bytes": 2000, "free_bytes": free_bytes, "cache_bytes": 123}  # noqa: E731
    client = _make_admin_client(
        monkeypatch,
        storage=probe,
        cache_stats=lambda: {"no_space_count": 4},
    )
    resp = client.get("/v1/admin/storage/health")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {
        "status": expected_status,
        "total_bytes": 2000,
        "free_bytes": free_bytes,
        "cache_bytes": 123,
        "low_threshold_bytes": expected_low,
        "critical_threshold_bytes": expected_crit,
        "cache_no_space_count": 4,
    }


def test_storage_health_unknown_and_invalid_env_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORAGE_LOW_BYTES", "not-a-number")
    monkeypatch.setenv("STORAGE_CRITICAL_BYTES", "-10")
    client = _make_admin_client(monkeypatch, storage=None, cache_stats=None)
    resp = client.get("/v1/admin/storage/health")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {
        "status": "unknown",
        "total_bytes": None,
        "free_bytes": None,
        "cache_bytes": None,
        "low_threshold_bytes": 2 * 1024**3,
        "critical_threshold_bytes": 512 * 1024**2,
        "cache_no_space_count": 0,
    }


def test_storage_health_forbidden_for_non_admin_and_state_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    non_admin = _make_admin_client(
        monkeypatch,
        is_admin=False,
        storage=lambda: {"total_bytes": 1000, "free_bytes": 800, "cache_bytes": 50},
    )
    assert non_admin.get("/v1/admin/storage/health").status_code == 403

    admin = _make_admin_client(
        monkeypatch,
        is_admin=True,
        storage=lambda: {"total_bytes": 1000, "free_bytes": 800, "cache_bytes": 50},
        cache_stats=lambda: {"no_space_count": 2},
    )
    state_resp = admin.get("/v1/admin/state")
    assert state_resp.status_code == 200
    assert state_resp.json() == {
        "database": "ok",
        "users": {"total": 2, "active": 2, "admins": 1},
        "devices": 3,
        "storage": {"total_bytes": 1000, "free_bytes": 800, "cache_bytes": 50},
    }


# --- scripts/rollback_drill.sh ----------------------------------------------------------------


_DRILL_COUNTS = {
    "users": 1,
    "user_tokens": 1,
    "subsonic_api_keys": 1,
    "subsonic_scrobbles": 1,
    "subsonic_catalog_ids": 3,
    "web_media_tickets": 1,
    "web_refresh_sessions": 1,
    "web_access_tokens": 1,
}
_DRILL_INTEGRITY = {
    "fk_subsonic_api_keys_users": 1,
    "fk_subsonic_scrobbles_users": 1,
    "fk_web_media_tickets_parent": 1,
    "fk_web_refresh_sessions_parent": 1,
    "fk_web_access_tokens_chain": 1,
}
_DRILL_DIGEST = "0123456789abcdef0123456789abcdef"


def _setup_fake_scripts(
    tmp_path: Path,
    *,
    backup_counts: dict[str, int] | None = None,
    restore_counts: dict[str, int] | None = None,
    backup_integrity: dict[str, int] | None = None,
    restore_integrity: dict[str, int] | None = None,
    backup_digest: str = _DRILL_DIGEST,
    restore_digest: str = _DRILL_DIGEST,
) -> tuple[Path, Path]:
    import hashlib
    import json as _json

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    drill = scripts_dir / "rollback_drill.sh"
    shutil.copy2(DRILL_SCRIPT, drill)
    marker = tmp_path / "calls.log"

    b_counts = dict(_DRILL_COUNTS if backup_counts is None else backup_counts)
    r_counts = dict(b_counts if restore_counts is None else restore_counts)
    b_integ = dict(_DRILL_INTEGRITY if backup_integrity is None else backup_integrity)
    r_integ = dict(b_integ if restore_integrity is None else restore_integrity)
    b_total = sum(b_counts.values())
    r_total = sum(r_counts.values())
    dump_sha256 = hashlib.sha256(b"dump-data").hexdigest()

    b_counts_json = _json.dumps(b_counts, separators=(",", ":"))
    r_counts_json = _json.dumps(r_counts, separators=(",", ":"))
    b_integ_json = _json.dumps(b_integ, separators=(",", ":"))
    r_integ_json = _json.dumps(r_integ, separators=(",", ":"))

    backup = scripts_dir / "backup.sh"
    backup.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'db=""\n'
        'dir=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    --database-url) db=$2; shift 2 ;;\n'
        '    --directory) dir=$2; shift 2 ;;\n'
        '    *) exit 2 ;;\n'
        "  esac\n"
        "done\n"
        f'printf "backup:%s\\n" "$db" >> "{marker}"\n'
        'archive="$dir/drill.dump"\n'
        'manifest="$archive.manifest.json"\n'
        'printf "dump-data" > "$archive"\n'
        'chmod 600 "$archive"\n'
        'cat >"$manifest" <<EOF\n'
        "{\n"
        '  "format_version": 1,\n'
        '  "archive": "drill.dump",\n'
        f'  "archive_sha256": "{dump_sha256}",\n'
        '  "source_db": "drill_src",\n'
        f'  "total_rows": {b_total},\n'
        f'  "subsonic_catalog_ids_digest": "{backup_digest}",\n'
        f'  "counts": {b_counts_json},\n'
        f'  "integrity": {b_integ_json}\n'
        "}\n"
        "EOF\n"
        'chmod 600 "$manifest"\n'
        'printf \'{"status":"completed","archive":"%s","manifest":"%s","archive_sha256":"%s","total_rows":%s,"subsonic_catalog_ids_digest":"%s","counts":%s,"integrity":%s}\\n\' '
        f'"$archive" "$manifest" "{dump_sha256}" "{b_total}" "{backup_digest}" \'{b_counts_json}\' \'{b_integ_json}\'\n',
        encoding="utf-8",
    )

    restore = scripts_dir / "restore_check.sh"
    restore.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'db=""\n'
        'src=""\n'
        'archive=""\n'
        'manifest=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    --database-url) db=$2; shift 2 ;;\n'
        '    --source-database-url) src=$2; shift 2 ;;\n'
        '    --archive) archive=$2; shift 2 ;;\n'
        '    --manifest) manifest=$2; shift 2 ;;\n'
        '    --require-nonempty) shift ;;\n'
        '    --require-tables) shift 2 ;;\n'
        '    *) exit 2 ;;\n'
        "  esac\n"
        "done\n"
        '[ -s "$archive" ] || exit 3\n'
        '[ -s "$manifest" ] || exit 4\n'
        f'printf "restore:%s\\n" "$db" >> "{marker}"\n'
        'printf \'{"status":"completed","archive":"%s","restore_db":"drill_tgt","total_rows":%s,"subsonic_catalog_ids_digest":"%s","manifest_verified":true,"counts":%s,"integrity":%s}\\n\' '
        f'"$archive" "{r_total}" "{restore_digest}" \'{r_counts_json}\' \'{r_integ_json}\'\n',
        encoding="utf-8",
    )
    for script in (drill, backup, restore):
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return drill, marker


def _run_drill(
    drill: Path,
    *,
    database_url: str,
    source_url: str,
    target_url: str,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("DRILL_DATABASE_URL", None)
    env["DATABASE_URL"] = database_url
    env["DRILL_SOURCE_DATABASE_URL"] = source_url
    env["DRILL_TARGET_DATABASE_URL"] = target_url
    return subprocess.run(
        ["sh", str(drill)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_rollback_drill_shell_syntax() -> None:
    proc = subprocess.run(
        ["sh", "-n", str(DRILL_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_rollback_drill_refuses_legacy_single_drill_url(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    env = dict(os.environ)
    env.pop("DRILL_SOURCE_DATABASE_URL", None)
    env.pop("DRILL_TARGET_DATABASE_URL", None)
    env["DRILL_DATABASE_URL"] = "postgresql://u@db.example.test/drill"
    proc = subprocess.run(
        ["sh", str(drill)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "DRILL_SOURCE_DATABASE_URL" in proc.stderr
    assert "DRILL_TARGET_DATABASE_URL" in proc.stderr
    assert not marker.exists()


def test_rollback_drill_refuses_same_source_and_target(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test/prod",
        source_url="postgresql://u@db.example.test:5432/drill_db",
        target_url="postgresql://u@DB.EXAMPLE.TEST/drill_db?port=05432",
    )
    assert proc.returncode != 0
    assert "same database" in proc.stderr
    assert not marker.exists()


@pytest.mark.parametrize(
    ("database_url", "drill_url"),
    [
        (
            "postgresql://old@db.example.test?user=app",
            "postgresql://u@db.example.test/app",
        ),
        (
            "postgresql://u@db.example.test:5432/app",
            "postgresql://u@db.example.test/app?port=05432",
        ),
        (
            "postgresql://u@db.example.test/a+b",
            "postgresql://u@db.example.test/app?dbname=a+b",
        ),
    ],
    ids=["query_user_overrides_authority", "leading_zero_port", "literal_plus_dbname"],
)
def test_rollback_drill_refuses_libpq_equivalent_targets(
    tmp_path: Path, database_url: str, drill_url: str
) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    # Refuse when target matches prod
    proc_target = _run_drill(
        drill,
        database_url=database_url,
        source_url="postgresql://u@db.example.test/drill_source",
        target_url=drill_url,
    )
    assert proc_target.returncode != 0
    assert "Refusing to run rollback drill" in proc_target.stderr
    assert not marker.exists()

    # Refuse when source matches prod
    proc_source = _run_drill(
        drill,
        database_url=database_url,
        source_url=drill_url,
        target_url="postgresql://u@db.example.test/drill_target",
    )
    assert proc_source.returncode != 0
    assert "Refusing to run rollback drill" in proc_source.stderr
    assert not marker.exists()


def test_rollback_drill_allows_multi_port_query_with_different_dbname(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    source_url = (
        "postgresql://u@db.example.test/app"
        "?host=h1.example.test,h2.example.test&port=5432,5433&dbname=drill_src"
    )
    target_url = (
        "postgresql://u@db.example.test/app"
        "?host=h1.example.test,h2.example.test&port=5432,5433&dbname=drill_tgt"
    )
    proc = _run_drill(
        drill,
        database_url=(
            "postgresql://u@db.example.test/app"
            "?host=h1.example.test,h2.example.test&port=5432,5433&dbname=prod"
        ),
        source_url=source_url,
        target_url=target_url,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        f"backup:{source_url}",
        f"restore:{target_url}",
    ]


def test_rollback_drill_refuses_multi_port_leading_zeros_match(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    proc = _run_drill(
        drill,
        database_url=(
            "postgresql://u@db.example.test/app"
            "?host=h1.example.test,h2.example.test&port=5432,5433"
        ),
        source_url="postgresql://u@db.example.test/drill_src",
        target_url=(
            "postgresql://u@db.example.test/app"
            "?host=h1.example.test,h2.example.test&port=05432,05433"
        ),
    )
    assert proc.returncode != 0
    assert "Refusing to run rollback drill" in proc.stderr
    assert not marker.exists()


def test_rollback_drill_rejects_invalid_port_values(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    for bad_port in ("abc", "0", "65536", "5432,abc", "5432,"):
        proc = _run_drill(
            drill,
            database_url="postgresql://u@db.example.test/prod",
            source_url="postgresql://u@db.example.test/drill_src",
            target_url=f"postgresql://u@db.example.test/drill_tgt?port={bad_port}",
        )
        assert proc.returncode != 0, bad_port
        assert not marker.exists()


def test_rollback_drill_distinguishes_plus_and_percent_space_in_dbname(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    source_url = "postgresql://u@db.example.test/drill_src"
    target_url = "postgresql://u@db.example.test/app?dbname=a+b"
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test/a%20b",
        source_url=source_url,
        target_url=target_url,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        f"backup:{source_url}",
        f"restore:{target_url}",
    ]


@pytest.mark.parametrize("tool_name", ["sha256sum", "shasum"])
@pytest.mark.parametrize("fail_mode", ["generate", "verify"])
def test_rollback_drill_stops_before_restore_when_sha256_fails(
    tmp_path: Path, tool_name: str, fail_mode: str
) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    bin_dir = tmp_path / "fake_bin"
    bin_dir.mkdir()
    for candidate in ("sha256sum", "shasum"):
        fake = bin_dir / candidate
        if candidate == tool_name:
            if fail_mode == "generate":
                body = "#!/bin/sh\nexit 1\n"
            else:
                body = (
                    "#!/bin/sh\n"
                    'for arg in "$@"; do\n'
                    '  if [ "$arg" = "-c" ]; then exit 1; fi\n'
                    "done\n"
                    'printf "deadbeef  archive\\n"\n'
                )
        else:
            body = "#!/bin/sh\nexit 127\n"
        fake.write_text(body, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env.pop("DRILL_DATABASE_URL", None)
    env["DATABASE_URL"] = "postgresql://u@db.example.test/prod"
    env["DRILL_SOURCE_DATABASE_URL"] = "postgresql://u@db.example.test/drill_src"
    env["DRILL_TARGET_DATABASE_URL"] = "postgresql://u@db.example.test/drill_tgt"
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    if tool_name == "shasum":
        # Hide any system sha256sum via a restricted fake PATH.
        for cmd in (
            "sh",
            "dirname",
            "pwd",
            "mktemp",
            "chmod",
            "rm",
            "python3",
            "stat",
            "ls",
            "awk",
            "printf",
            "sed",
            "basename",
            "cat",
        ):
            target = shutil.which(cmd)
            if target:
                link = bin_dir / cmd
                if not link.exists():
                    link.symlink_to(target)
        (bin_dir / "sha256sum").unlink()
        env["PATH"] = str(bin_dir)

    proc = subprocess.run(
        ["sh", str(drill)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    calls = marker.read_text(encoding="utf-8").splitlines()
    assert calls == ["backup:postgresql://u@db.example.test/drill_src"]


def test_rollback_drill_fails_when_source_lacks_065_069_rows(tmp_path: Path) -> None:
    bad_counts = dict(_DRILL_COUNTS)
    bad_counts["subsonic_catalog_ids"] = 0
    drill, marker = _setup_fake_scripts(tmp_path, backup_counts=bad_counts)
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test/prod",
        source_url="postgresql://u@db.example.test/drill_src",
        target_url="postgresql://u@db.example.test/drill_tgt",
    )
    assert proc.returncode != 0
    assert "subsonic_catalog_ids" in proc.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        "backup:postgresql://u@db.example.test/drill_src"
    ]


def test_rollback_drill_fails_when_restore_counts_or_digest_mismatch(tmp_path: Path) -> None:
    altered_counts = dict(_DRILL_COUNTS)
    altered_counts["web_refresh_sessions"] = 0
    drill, _ = _setup_fake_scripts(tmp_path, restore_counts=altered_counts)
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test/prod",
        source_url="postgresql://u@db.example.test/drill_src",
        target_url="postgresql://u@db.example.test/drill_tgt",
    )
    assert proc.returncode != 0
    assert "do not match" in proc.stderr

    drill2, _ = _setup_fake_scripts(
        tmp_path / "case2", restore_digest="ffffffffffffffffffffffffffffffff"
    )
    proc2 = _run_drill(
        drill2,
        database_url="postgresql://u@db.example.test/prod",
        source_url="postgresql://u@db.example.test/drill_src",
        target_url="postgresql://u@db.example.test/drill_tgt",
    )
    assert proc2.returncode != 0
    assert "subsonic_catalog_ids_digest" in proc2.stderr


def test_rollback_drill_refuses_matching_canonical_target(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test:5432/app",
        source_url="postgresql://u@db.example.test/drill_src",
        target_url="postgresql://u@DB.EXAMPLE.TEST/app?sslmode=disable",
    )
    assert proc.returncode != 0
    assert not marker.exists()


def test_rollback_drill_allows_different_dbname_query(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    source_url = "postgresql://u@db.example.test/app?dbname=drill_src"
    target_url = "postgresql://u@db.example.test/app?dbname=drill_tgt"
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test/app?dbname=prod",
        source_url=source_url,
        target_url=target_url,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        f"backup:{source_url}",
        f"restore:{target_url}",
    ]


def test_rollback_drill_allows_different_hostaddr(tmp_path: Path) -> None:
    drill, marker = _setup_fake_scripts(tmp_path)
    source_url = "postgresql://u@192.0.2.10/drill_src?host=db.example.test&hostaddr=192.0.2.10"
    target_url = "postgresql://u@192.0.2.10/drill_tgt?host=db.example.test&hostaddr=192.0.2.10"
    proc = _run_drill(
        drill,
        database_url="postgresql://u@db.example.test/app?host=db.example.test",
        source_url=source_url,
        target_url=target_url,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        f"backup:{source_url}",
        f"restore:{target_url}",
    ]

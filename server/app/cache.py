from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any
import uuid

logger = logging.getLogger("apertonodo")

_MANAGED_CACHE_RE = re.compile(r"^[0-9a-f]{64}\.[A-Za-z0-9]{1,16}$")
_MANAGED_PART_RE = re.compile(
    r"^[0-9a-f]{64}\.[A-Za-z0-9]{1,16}(?:\.[0-9a-f]{32})?\.part$"
)


@dataclass
class StorageReconcileResult:
    orphans_on_disk: int
    orphans_counted: int
    orphan_files: list[Path]
    kept_assets: list[str]
    evicted_assets: list[str]

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)

    def get(self, item: str, default: Any = None) -> Any:
        return getattr(self, item, default)


def _is_safely_inside(root: Path, target: Path) -> bool:
    try:
        resolved_root = root.resolve()
        resolved_target = target.resolve()
        return resolved_root in resolved_target.parents
    except (ValueError, OSError, RuntimeError):
        return False


def reconcile_cache(
    managed_root: Path,
    manifest_assets: dict[str, int],
    pins: dict[str, set[str]],
    active_assets: set[str] | None = None,
    quota_bytes: int | None = None,
) -> StorageReconcileResult:
    """Reconciles managed-cache directory against disk storage."""
    managed_root = Path(managed_root)
    if not managed_root.exists():
        return StorageReconcileResult(0, 0, [], [], [])

    root_resolved = managed_root.resolve()
    all_pinned: set[str] = {
        asset for user_pins in pins.values() for asset in user_pins
    }
    active: set[str] = set(active_assets or ())

    valid_manifest: dict[str, int] = {}
    for rel_key, expected_size in manifest_assets.items():
        candidate = managed_root / rel_key
        if not _is_safely_inside(managed_root, candidate):
            continue
        if candidate.is_symlink() and not _is_safely_inside(managed_root, candidate.resolve()):
            continue
        rel = candidate.relative_to(managed_root)
        if rel.parts and rel.parts[0] in ("session", ".session"):
            continue
        valid_manifest[rel_key] = expected_size

    orphan_files: list[Path] = []
    orphans_on_disk = 0

    for dirpath, dirnames, filenames in os.walk(managed_root, followlinks=False):
        current_dir = Path(dirpath)
        try:
            rel_dir = current_dir.relative_to(managed_root)
        except ValueError:
            continue
        if rel_dir.parts and rel_dir.parts[0] in ("session", ".session"):
            dirnames.clear()
            continue

        dirnames[:] = [
            d for d in dirnames
            if d not in ("session", ".session")
            and not (current_dir / d).is_symlink()
        ]

        for fn in filenames:
            file_path = current_dir / fn
            if file_path.is_symlink():
                try:
                    target_resolved = file_path.resolve()
                    if root_resolved not in target_resolved.parents and target_resolved != root_resolved:
                        continue
                except (OSError, RuntimeError):
                    continue

            rel_file = file_path.relative_to(managed_root)
            rel_str = str(rel_file)
            rel_posix = rel_file.as_posix()

            if (
                rel_str in valid_manifest
                or rel_posix in valid_manifest
                or rel_str in all_pinned
                or rel_posix in all_pinned
                or rel_str in active
                or rel_posix in active
            ):
                continue

            size = os.stat(file_path, follow_symlinks=False).st_size
            orphans_on_disk += size
            orphan_files.append(file_path)

    orphans_counted = orphans_on_disk

    managed_asset_sizes: dict[str, int] = {}
    for rel_key in valid_manifest:
        file_path = managed_root / rel_key
        # A manifest entry whose file is gone takes no disk: counting its expected
        # size would evict live files for bytes that are not there.
        managed_asset_sizes[rel_key] = (
            os.stat(file_path, follow_symlinks=False).st_size if file_path.is_file() else 0
        )

    total_used = orphans_counted + sum(managed_asset_sizes.values())

    evicted_assets: list[str] = []
    if quota_bytes is not None and total_used > quota_bytes:
        protected_keys = all_pinned | active
        disposable_keys = [k for k in valid_manifest if k not in protected_keys]

        def _get_mtime(k: str) -> float:
            p = managed_root / k
            try:
                return p.stat().st_mtime
            except (OSError, ValueError):
                return 0.0

        disposable_keys.sort(key=_get_mtime)

        for k in disposable_keys:
            if total_used <= quota_bytes:
                break
            p = managed_root / k
            if p.is_file() or p.is_symlink():
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            total_used -= managed_asset_sizes.get(k, 0)
            evicted_assets.append(k)

    evicted_set = set(evicted_assets)
    kept_assets = [k for k in valid_manifest if k not in evicted_set]

    logger.info(
        "reconcile_cache: %d orphans on disk (%d bytes), kept=%d, evicted=%d",
        len(orphan_files),
        orphans_counted,
        len(kept_assets),
        len(evicted_assets),
    )

    return StorageReconcileResult(
        orphans_on_disk=orphans_on_disk,
        orphans_counted=orphans_counted,
        orphan_files=orphan_files,
        kept_assets=kept_assets,
        evicted_assets=evicted_assets,
    )


class StreamCache:
    def __init__(
        self,
        root: Path,
        quota_bytes: int | None = None,
        *,
        evict_on_enospc: bool | None = None,
    ) -> None:
        self.root = root
        self.quota_bytes = quota_bytes
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._active_dests: set[Path] = set()
        self._active_dest_counts: dict[Path, int] = {}
        self._active_parts: set[Path] = set()
        self.no_space_count: int = 0
        self.last_no_space_at: datetime | None = None
        self.evict_on_enospc: bool = (
            (quota_bytes is not None) if evict_on_enospc is None else bool(evict_on_enospc)
        )

    def put(self, source: Path, keep: set[Path] | None = None) -> Path:
        dest = self.root / f"{hashlib.sha256(str(source).encode()).hexdigest()}{source.suffix}"
        dest_resolved = dest.resolve()
        part = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.part")
        part_resolved = part.resolve()
        with self._lock:
            self._active_dest_counts[dest_resolved] = (
                self._active_dest_counts.get(dest_resolved, 0) + 1
            )
            self._active_dests.add(dest_resolved)
            self._active_parts.add(part_resolved)
        try:
            source_size = source.stat().st_size
            if dest.is_file() and dest.stat().st_size == source_size:
                return dest
            self._sweep_stale_parts()
            with self._lock:
                self._evict_for(source_size, keep or set(), exclude=source)
            for attempt in range(2):
                try:
                    with source.open("rb") as src_f, part.open("wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    os.replace(part, dest)
                    return dest
                except OSError as exc:
                    try:
                        part.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if exc.errno != errno.ENOSPC:
                        raise
                    if attempt == 0 and self.evict_on_enospc:
                        with self._lock:
                            freed = self._evict_for_space(
                                needed=source_size,
                                keep=keep or set(),
                                exclude=source,
                            )
                        if freed > 0:
                            continue
                    with self._lock:
                        self.no_space_count += 1
                        self.last_no_space_at = datetime.now(UTC)
                    logger.warning("cache: copy failed ENOSPC (disk_full)")
                    return source
            return source
        except OSError as exc:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            err_name = (
                errno.errorcode.get(exc.errno, type(exc).__name__)
                if exc.errno is not None
                else type(exc).__name__
            )
            logger.warning("cache: copy failed %s", err_name)
            return source
        finally:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            with self._lock:
                self._active_parts.discard(part_resolved)
                remaining = self._active_dest_counts.get(dest_resolved, 1) - 1
                if remaining <= 0:
                    self._active_dest_counts.pop(dest_resolved, None)
                    self._active_dests.discard(dest_resolved)
                else:
                    self._active_dest_counts[dest_resolved] = remaining

    def purge_unused(self, keep: set[Path]) -> None:
        kept = {path.resolve() for path in keep}
        for path in self.root.iterdir():
            if path.is_file() and path.resolve() not in kept:
                path.unlink()

    def _sweep_stale_parts(self) -> None:
        with self._lock:
            for path in self.root.iterdir():
                if not _MANAGED_PART_RE.fullmatch(path.name):
                    continue
                if path.is_symlink() or not path.is_file():
                    continue
                if path.resolve() in self._active_parts:
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    continue

    def _evict_for_space(self, needed: int, keep: set[Path], exclude: Path) -> int:
        if needed <= 0:
            return 0
        kept = {path.resolve() for path in keep}
        excluded = exclude.resolve()
        candidates: list[tuple[float, Path, int]] = []
        for path in self.root.iterdir():
            if not _MANAGED_CACHE_RE.fullmatch(path.name):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            resolved = path.resolve()
            if resolved in kept or resolved in self._active_dests or resolved == excluded:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            candidates.append((st.st_mtime, path, st.st_size))
        candidates.sort(key=lambda item: item[0])
        freed = 0
        for _mtime, victim, size in candidates:
            if freed >= needed:
                break
            try:
                victim.unlink()
                freed += size
            except OSError:
                continue
        return freed

    def _evict_for(self, needed: int, keep: set[Path], exclude: Path | None = None) -> None:
        if self.quota_bytes is None:
            return
        kept = {path.resolve() for path in keep}
        excluded = exclude.resolve() if exclude is not None else None
        entries: list[tuple[float, int, Path]] = []
        used = 0
        for path in self.root.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            used += st.st_size
            resolved = path.resolve()
            if (
                resolved in kept
                or resolved in self._active_dests
                or resolved in self._active_parts
                or (excluded is not None and resolved == excluded)
            ):
                continue
            entries.append((st.st_mtime, st.st_size, path))
        if used + needed <= self.quota_bytes:
            return
        entries.sort(key=lambda item: item[0])
        for _mtime, size, victim in entries:
            try:
                victim.unlink()
            except OSError:
                continue
            used -= size
            if used + needed <= self.quota_bytes:
                return

from __future__ import annotations

import json
import logging
import math
import os
import hashlib
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO

logger = logging.getLogger("apertonodo")

_LOSSLESS = {"flac", "alac", "wavpack", "ape", "tta"}
_UNSET: Any = object()


class VariantFailed(Exception):
    """Safe log reason; the bounded, private stderr tail is never logged."""

    def __init__(
        self,
        reason: str,
        *,
        stderr: bytes = b"",
        code: int | None = None,
        kind: str = "error",
    ) -> None:
        super().__init__(reason)
        self.stderr = stderr[-2048:]
        self.code = code
        self.kind = kind


def _probe(path: Path, timeout_s: float = 30.0) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-select_streams", "a:0", "-show_entries",
                "stream=codec_name:format=duration", "-of", "json", str(path.resolve()),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=timeout_s,
        )
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except subprocess.TimeoutExpired:
        raise VariantFailed("ffprobe timed out", kind="timeout") from None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise VariantFailed("ffprobe failed") from None


def needs_opus(path: Path) -> bool:
    try:
        codec = _probe(path)["streams"][0]["codec_name"]
        return isinstance(codec, str) and (codec in _LOSSLESS or codec.startswith("pcm_"))
    except (VariantFailed, KeyError, IndexError, TypeError):
        return False


def _duration(path: Path, timeout_s: float) -> float:
    try:
        seconds = float(_probe(path, timeout_s)["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        raise VariantFailed("duration unavailable") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise VariantFailed("duration unavailable")
    return seconds


def _stderr_tail(stderr: BinaryIO) -> bytes:
    stderr.seek(max(0, stderr.tell() - 2048))
    return stderr.read(2048)


def make_opus(source: Path, target: Path, *, timeout_s: float = 600.0) -> None:
    part = target.with_suffix(target.suffix + ".part")
    deadline = time.monotonic() + timeout_s

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if not math.isfinite(seconds) or seconds <= 0:
            raise VariantFailed("conversion timed out", kind="timeout")
        return seconds

    try:
        source = source.resolve(strict=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or part.is_symlink():
            raise VariantFailed("unsafe output file")
        duration = _duration(source, min(30.0, remaining()))
        with tempfile.TemporaryFile() as stderr:
            try:
                result = subprocess.run(
                    [
                        "ffmpeg", "-v", "error", "-y", "-nostdin",
                        "-protocol_whitelist", "file,pipe", "-threads", "1",
                        "-i", str(source), "-map", "0:a:0", "-vn",
                        "-map_metadata", "-1", "-map_chapters", "-1",
                        "-c:a", "libopus", "-b:a", "160k", "-threads", "1",
                        "-f", "ogg", str(part.resolve()),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    timeout=remaining(),
                )
            except subprocess.TimeoutExpired:
                raise VariantFailed(
                    "ffmpeg timed out", stderr=_stderr_tail(stderr), kind="timeout"
                ) from None
            if result.returncode:
                kind = "decode_corrupt" if result.returncode == 69 else "ffmpeg_error"
                raise VariantFailed(
                    f"ffmpeg exited with code {result.returncode}",
                    stderr=_stderr_tail(stderr),
                    code=result.returncode,
                    kind=kind,
                )
        if abs(_duration(part, min(30.0, remaining())) - duration) > 0.1:
            raise VariantFailed("duration mismatch", kind="duration_mismatch")
        remaining()
        os.replace(part, target)
    except OSError:
        raise VariantFailed("file operation failed", kind="io_error") from None
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            raise VariantFailed("partial cleanup failed", kind="io_error") from None


def asset_stem(root: Path, asset: str) -> Path:
    """Stem path for extension file: `<root>/ext/<name>/<sha256(file_id)[:32]>`."""
    name, sep, file_id = asset.partition(":")
    if not sep or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name) or not file_id:
        raise VariantFailed("invalid variant identity")
    stem = root / "ext" / name / hashlib.sha256(file_id.encode()).hexdigest()[:32]
    if not stem.resolve().is_relative_to(root.resolve()):
        raise VariantFailed("variant path leaves storage")
    return stem


def asset_variant_path(root: Path, asset: str) -> Path:
    return asset_stem(root, asset).with_suffix(".opus")


def asset_version_path(variant_dir: Path, asset: str) -> Path:
    return asset_stem(variant_dir, asset).with_suffix(".version")


def read_asset_version(variant_dir: Path, asset: str) -> str | None:
    try:
        path = asset_version_path(variant_dir, asset)
        if not path.is_file() or path.is_symlink():
            return None
        value = path.read_text(encoding="utf-8").strip()
        return value or None
    except (VariantFailed, OSError):
        return None


def write_asset_version(variant_dir: Path, asset: str, file_version: str) -> None:
    value = file_version.strip()
    if not value:
        return
    path = asset_version_path(variant_dir, asset)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise VariantFailed("unsafe version file")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(value)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError:
        raise VariantFailed("version write failed", kind="io_error") from None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def invalidate_stale_variant(
    variant_dir: Path,
    asset: str,
    current_file_version: str | None,
) -> bool:
    current = (current_file_version or "").strip()
    if not current:
        return False
    if read_asset_version(variant_dir, asset) == current:
        return False
    try:
        opus_path = asset_variant_path(variant_dir, asset)
        ver_path = asset_version_path(variant_dir, asset)
    except VariantFailed:
        return False
    opus_path.unlink(missing_ok=True)
    ver_path.unlink(missing_ok=True)
    return True


class BadAssetStore:
    """Persistent server-side quarantine for confirmed decode failures."""

    def __init__(self, variant_dir: Path) -> None:
        self.path = variant_dir / "bad_assets.json"
        self.backup_path = variant_dir / "bad_assets.json.bak"
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self.degraded: bool = False
        self.last_load_error: str | None = None
        self.corrupt_backup_path: Path | None = None
        with self._lock:
            self._load_locked()

    @staticmethod
    def _parse_file(path: Path) -> dict[str, dict[str, Any]]:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("bad_assets root must be a JSON object")
        loaded: dict[str, dict[str, Any]] = {}
        for key, value in raw.items():
            if isinstance(key, str) and isinstance(value, dict):
                loaded[key] = dict(value)
        return loaded

    def _quarantine_corrupt_file_locked(self) -> Path | None:
        ts = int(time.time())
        dest = self.path.with_name(f"bad_assets.json.corrupt.{ts}")
        idx = 1
        while dest.exists():
            dest = self.path.with_name(f"bad_assets.json.corrupt.{ts}.{idx}")
            idx += 1
        try:
            os.replace(self.path, dest)
            return dest
        except OSError:
            return None

    def _load_locked(self) -> None:
        if not self.path.is_file():
            self._items = {}
            self.degraded = False
            self.last_load_error = None
            return
        try:
            self._items = self._parse_file(self.path)
            self.degraded = False
            self.last_load_error = None
            return
        except (OSError, ValueError) as exc:
            self.degraded = True
            self.last_load_error = f"corrupt_bad_assets:{type(exc).__name__}"
            logger.warning("bad_assets load failed: %s", type(exc).__name__)
            self.corrupt_backup_path = self._quarantine_corrupt_file_locked()
            if self.backup_path.is_file():
                try:
                    self._items = self._parse_file(self.backup_path)
                    logger.warning("bad_assets recovered from backup copy")
                    return
                except (OSError, ValueError) as bak_exc:
                    logger.warning("bad_assets backup load failed: %s", type(bak_exc).__name__)
            self._items = {}

    def _write_atomic_locked(self, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=".bad_assets.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(self._items, tmp, ensure_ascii=False, sort_keys=True)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _save_locked(self) -> None:
        self._write_atomic_locked(self.path)
        try:
            self._write_atomic_locked(self.backup_path)
        except OSError as exc:
            logger.warning("bad_assets backup write failed: %s", type(exc).__name__)

    def status(self) -> dict[str, Any]:
        with self._lock:
            pending = sum(1 for entry in self._items.values() if not entry.get("ext_notified"))
            return {
                "degraded": self.degraded,
                "error": self.last_load_error,
                "quarantined_count": len(self._items),
                "pending_notifications": pending,
            }

    def is_bad(self, asset: str, *, file_version: str | None = None) -> bool:
        if not asset:
            return False
        with self._lock:
            entry = self._items.get(asset)
            if entry is None:
                return False
            stored_version = entry.get("file_version")
            if (
                file_version
                and isinstance(stored_version, str)
                and stored_version
                and file_version != stored_version
            ):
                # Confirmed newer/changed file version may be retried while old version stays blocked.
                return False
            return True

    def clear_if_version_changed(self, asset: str, file_version: str | None) -> bool:
        """Drop stale quarantine entry once a different file_version has decoded cleanly."""
        if not asset or not file_version:
            return False
        with self._lock:
            entry = self._items.get(asset)
            if entry is None:
                return False
            stored_version = entry.get("file_version")
            if isinstance(stored_version, str) and stored_version and stored_version != file_version:
                del self._items[asset]
                self._save_locked()
                return True
            return False

    def get(self, asset: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._items.get(asset)
            return dict(entry) if entry is not None else None

    def mark_bad(
        self,
        asset: str,
        *,
        ext_name: str,
        ext_file_id: str,
        file_version: str | None = None,
        reason: str = "confirmed_decode_failure",
        ext_notified: bool = False,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "reason": reason,
            "ext_name": ext_name,
            "ext_file_id": ext_file_id,
            "file_version": file_version,
            "ext_notified": bool(ext_notified),
            "marked_at": time.time(),
        }
        with self._lock:
            self._items[asset] = entry
            self._save_locked()
            return dict(entry)

    def mark_notified(self, asset: str, *, file_version: Any = _UNSET) -> bool:
        with self._lock:
            entry = self._items.get(asset)
            if entry is None:
                return False
            if file_version is not _UNSET and entry.get("file_version") != file_version:
                return False
            if entry.get("ext_notified") is True:
                return True
            entry["ext_notified"] = True
            self._save_locked()
            return True

    def pending_notifications(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [
                (asset, dict(entry))
                for asset, entry in self._items.items()
                if not entry.get("ext_notified")
            ]

    def notify_bad_asset(
        self,
        asset: str,
        *,
        extensions: Any,
        file_version: Any = _UNSET,
    ) -> bool:
        """Send `/v1/failed` ordered against `clear_bad_asset` without holding `_lock`."""
        with self._sync_lock:
            with self._lock:
                entry = self._items.get(asset)
                if entry is None:
                    return False
                if file_version is not _UNSET and entry.get("file_version") != file_version:
                    return False
                if entry.get("ext_notified") is True:
                    return False
                ext_name = str(entry.get("ext_name") or "")
                ext_file_id = str(entry.get("ext_file_id") or "")
                reason = str(entry.get("reason") or "confirmed_decode_failure")
                stored_version = entry.get("file_version")
            if not ext_name or not ext_file_id:
                return False
            if extensions.failed_sync(
                ext_name, ext_file_id, reason, file_version=stored_version
            ):
                return self.mark_notified(asset, file_version=stored_version)
            return False

    def retry_pending_notifications(
        self,
        extensions: Any,
        *,
        max_duration_s: float | None = 5.0,
    ) -> int:
        started = time.monotonic()
        sent = 0
        for asset, entry in self.pending_notifications():
            if max_duration_s is not None and (time.monotonic() - started) >= max_duration_s:
                break
            if self.notify_bad_asset(
                asset,
                extensions=extensions,
                file_version=entry.get("file_version"),
            ):
                sent += 1
        return sent

    def clear_bad_asset(self, asset: str, *, extensions: Any) -> bool:
        with self._sync_lock:
            with self._lock:
                entry = self._items.get(asset)
                if entry is None:
                    return False
                ext_name = str(entry.get("ext_name") or "")
                ext_file_id = str(entry.get("ext_file_id") or "")
                file_version = entry.get("file_version")
            if not extensions.unquarantine_sync(
                ext_name, ext_file_id, file_version=file_version
            ):
                return False
            with self._lock:
                current = self._items.get(asset)
                if current is None or current.get("file_version") != file_version:
                    return False
                del self._items[asset]
                self._save_locked()
                return True

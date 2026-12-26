"""OpenSubsonic cover art endpoint (`getCoverArt`)."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from uuid import UUID

import asyncpg
from fastapi.responses import Response

from app import images
from app.subsonic import (
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
)
from app.subsonic_models import parse_cover_id

__all__ = ["register_cover_methods"]

MIN_COVER_SIZE = 32
MAX_COVER_SIZE = 2048
CACHE_CONTROL = "public, max-age=86400"


def _parse_size(params: dict[str, str]) -> int | None:
    raw = params.get("size")
    if raw is None:
        return None
    try:
        size = int(raw)
    except ValueError:
        raise SubsonicError(10) from None
    if not (MIN_COVER_SIZE <= size <= MAX_COVER_SIZE):
        raise SubsonicError(10)
    return size


def _image_store(ctx: SubsonicContext) -> images.Store | None:
    pictures = getattr(ctx.app.state, "images", None)
    if isinstance(pictures, images.Store):
        return pictures
    store = getattr(pictures, "store", None) if pictures is not None else None
    if store is not None:
        return store
    raw_dir = os.environ.get("IMAGE_DIR", "").strip()
    if not raw_dir:
        return None
    return images.Store(Path(raw_dir))


def _read_cover_bytes(
    store: images.Store, relative: str, size: int | None
) -> tuple[bytes, str] | None:
    """Read image file from disk, validate magic bytes, and optionally resize."""
    path = store.open(relative)
    if path is None:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data:
        return None
    kind = images.kind_of(data)
    if kind is None or kind not in images.CONTENT_TYPE:
        return None
    if size is not None:
        data = images.shrink(data, size)
        kind = images.kind_of(data)
        if kind is None or kind not in images.CONTENT_TYPE:
            return None
    return data, images.CONTENT_TYPE[kind]


async def _find_relative_path(
    database_url: str, target_kind: str, target_uuid: UUID
) -> str | None:
    conn = await asyncpg.connect(database_url)
    try:
        if target_kind == "album":
            return await images.cover_file(conn, target_uuid)
        return await images.photo_file(conn, target_uuid)
    finally:
        await conn.close()


async def _get_cover_art(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> Response:
    raw_id = params.get("id")
    if not raw_id:
        raise SubsonicError(10)
    size = _parse_size(params)
    parsed = parse_cover_id(raw_id)
    if parsed is None:
        raise SubsonicError(70)
    target_kind, target_uuid = parsed

    store = _image_store(ctx)
    if store is None or ctx.database_url is None:
        raise SubsonicError(70)

    relative = await _find_relative_path(ctx.database_url, target_kind, target_uuid)
    if not relative:
        raise SubsonicError(70)

    result = await asyncio.to_thread(_read_cover_bytes, store, relative, size)
    if result is None:
        raise SubsonicError(70)

    data, media_type = result
    etag = f'"{hashlib.sha256(data).hexdigest()[:32]}"'
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Cache-Control": CACHE_CONTROL,
            "ETag": etag,
        },
    )


def register_cover_methods(registry: SubsonicRegistry) -> None:
    """Register OpenSubsonic cover art endpoint (`getCoverArt`) on `registry`."""
    registry.register("getCoverArt", _get_cover_art)

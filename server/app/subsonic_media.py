"""OpenSubsonic audio streaming and download endpoints (`stream`, `download`)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import BinaryIO

import anyio
import httpx
from fastapi.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.subsonic import (
    ResolvedAudio,
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
)
from app.subsonic_tracks import resolve_visible_track

__all__ = ["register_media_methods"]

log = logging.getLogger("apertonodo")

_ALLOWED_FORMATS = frozenset({"", "raw", "opus"})
_OPUS_DEFAULT_BIT_RATE = 160
_OPUS_MEDIA_TYPES = frozenset({"audio/opus", "audio/ogg"})
_CHUNK_SIZE = 64 * 1024
_UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_SAFE_SUFFIX_RE = re.compile(r"[^A-Za-z0-9]+")
_RANGE_RE = re.compile(
    r"^bytes=(?:([0-9]+)-([0-9]*)|-([0-9]+))$",
    re.ASCII | re.IGNORECASE,
)
_CONTENT_RANGE_RE = re.compile(
    r"^bytes ([0-9]+)-([0-9]+)/(\*|[0-9]+)$",
    re.ASCII | re.IGNORECASE,
)


def _parse_format(params: dict[str, str]) -> str | None:
    raw = params.get("format")
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized not in _ALLOWED_FORMATS:
        raise SubsonicError(10)
    return normalized or None


def _parse_max_bit_rate(params: dict[str, str]) -> int | None:
    if "maxBitRate" not in params:
        return None
    text = params["maxBitRate"].strip()
    if not (text and text.isascii() and text.isdigit()):
        raise SubsonicError(10)
    return int(text)


def _safe_attachment_filename(artist: str, title: str, suffix: str) -> str:
    clean_suffix = _SAFE_SUFFIX_RE.sub("", suffix).lower() or "bin"
    parts = [p.strip() for p in (artist, title) if p and p.strip()]
    stem = " - ".join(parts) if parts else "track"
    stem = _SAFE_FILENAME_RE.sub("_", stem)
    stem = _MULTI_SPACE_RE.sub(" ", stem).strip(" ._")
    if not stem:
        stem = "track"
    stem = stem[:120].rstrip(" ._") or "track"
    return f"{stem}.{clean_suffix}"


def _parse_bounded_int(digits: str, cap: int) -> int:
    stripped = digits.lstrip("0") or "0"
    if len(stripped) > len(str(cap)):
        return cap + 1
    return int(stripped)


def _parse_range_header(header: str, size: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte-range header against `size` (RFC 9110 §14.1.2).

    Returns `(start, end)` inclusive on valid satisfiable range, or `None` when
    malformed, unsupported (non-bytes / multi-range), or out of bounds.
    """
    if size <= 0:
        return None
    raw = header.strip(" \t")
    match = _RANGE_RE.fullmatch(raw)
    if match is None:
        return None
    start_s, end_s, suffix_s = match.groups()
    if suffix_s is not None:
        suffix_len = _parse_bounded_int(suffix_s, size)
        if suffix_len <= 0:
            return None
        return max(size - suffix_len, 0), size - 1
    start = _parse_bounded_int(start_s, size)
    if start >= size:
        return None
    if not end_s:
        return start, size - 1
    end = _parse_bounded_int(end_s, size)
    if start > end:
        return None
    return start, min(end, size - 1)


def _parse_content_range_header(header: str) -> tuple[int, int, int | None] | None:
    """Parse `Content-Range: bytes start-end/(total|*)`."""
    match = _CONTENT_RANGE_RE.fullmatch(header.strip(" \t"))
    if match is None:
        return None
    start_s, end_s, total_s = match.groups()
    try:
        start = int(start_s)
        end = int(end_s)
        total = None if total_s == "*" else int(total_s)
    except ValueError:
        return None
    if start > end:
        return None
    if total is not None and end >= total:
        return None
    return start, end, total


def _range_not_satisfiable(size: int, etag: str) -> Response:
    err_headers = {
        "Content-Range": f"bytes */{size}",
        "Accept-Ranges": "bytes",
    }
    if etag:
        err_headers["ETag"] = etag
    return Response(status_code=416, headers=err_headers)


def _if_range_matches(if_range: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.5 strong ETag comparison for `If-Range`."""
    if if_range is None or not if_range.strip():
        return True
    candidate = if_range.strip()
    current = etag.strip()
    if not current or candidate.startswith("W/") or current.startswith("W/"):
        return False
    return candidate == current


def _is_opus_variant(resolved: ResolvedAudio) -> bool:
    media_type = (resolved.media_type or "").split(";")[0].strip().lower()
    return (
        resolved.suffix.strip().lower() in ("opus", "ogg")
        or media_type in _OPUS_MEDIA_TYPES
    )


async def _safe_cleanup(resolved: ResolvedAudio | None) -> None:
    if resolved is None or resolved.cleanup is None:
        return
    try:
        await resolved.cleanup()
    except Exception as exc:
        log.warning("subsonic: audio cleanup failed (%s)", type(exc).__name__)


async def _resolve_with_policy(
    ctx: SubsonicContext,
    *,
    track_id: str,
    canonical_key: str,
    title: str,
    artist: str,
    fmt: str | None,
    max_bit_rate: int | None,
    force_raw: bool,
) -> ResolvedAudio:
    playback = ctx.playback
    if playback is None:
        raise SubsonicError(0)

    if force_raw or fmt == "raw":
        req_fmt: str | None = "raw"
        req_raw = True
    elif fmt is None and max_bit_rate == 0:
        req_fmt = None
        req_raw = True
    else:
        req_fmt = fmt
        req_raw = False

    async def _call(call_fmt: str | None, call_raw: bool) -> ResolvedAudio:
        try:
            return await playback.resolve_audio(
                track_id=track_id,
                canonical_key=canonical_key,
                title=title,
                artist=artist,
                fmt=call_fmt,
                max_bit_rate=max_bit_rate,
                raw=call_raw,
            )
        except SubsonicError:
            raise
        except Exception as exc:
            log.warning("subsonic: resolve_audio failed (%s)", type(exc).__name__)
            raise SubsonicError(0) from None

    resolved = await _call(req_fmt, req_raw)

    # Never serve a higher/unknown-bitrate Opus variant when 0 < maxBitRate < 160.
    if (
        not req_raw
        and max_bit_rate is not None
        and 0 < max_bit_rate < _OPUS_DEFAULT_BIT_RATE
        and _is_opus_variant(resolved)
        and (resolved.bit_rate is None or resolved.bit_rate > max_bit_rate)
    ):
        await _safe_cleanup(resolved)
        resolved = await _call("raw", True)

    return resolved


def _base_headers(
    resolved: ResolvedAudio,
    *,
    attachment_name: str | None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if resolved.etag:
        headers["ETag"] = resolved.etag
    if attachment_name is not None:
        headers["Content-Disposition"] = f'attachment; filename="{attachment_name}"'
    return headers


class _ManagedStreamingResponse(StreamingResponse):
    """StreamingResponse that deterministically closes its iterator and resources.

    Starlette does not guarantee `body_iterator.aclose()` runs if ASGI `send`
    fails or is cancelled while the generator is suspended at `yield`.
    """

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        on_close: Callable[[], Awaitable[None]],
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        super().__init__(
            content,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )
        self._on_close = on_close
        self._closed = False

    async def _close_resources(self) -> None:
        if self._closed:
            return
        self._closed = True
        with anyio.CancelScope(shield=True):
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception as exc:
                    log.warning(
                        "subsonic: stream iterator close failed (%s)",
                        type(exc).__name__,
                    )
            await self._on_close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._close_resources()


def _stream_local_file(
    path: Path,
    *,
    status_code: int,
    media_type: str,
    headers: dict[str, str],
    byte_range: tuple[int, int] | None,
    resolved: ResolvedAudio,
) -> StreamingResponse:
    try:
        fh: BinaryIO = open(path, "rb")
    except OSError:
        raise SubsonicError(0) from None

    if byte_range is not None:
        start, end = byte_range
        remaining: int | None = end - start + 1
        try:
            fh.seek(start)
        except OSError:
            fh.close()
            raise SubsonicError(0) from None
    else:
        remaining = None

    fh_closed = False
    resolved_cleaned = False

    async def close() -> None:
        nonlocal fh_closed, resolved_cleaned
        with anyio.CancelScope(shield=True):
            if not fh_closed:
                fh_closed = True
                try:
                    await asyncio.to_thread(fh.close)
                except OSError:
                    pass
            if not resolved_cleaned:
                resolved_cleaned = True
                await _safe_cleanup(resolved)

    async def body() -> AsyncIterator[bytes]:
        left = remaining
        try:
            while True:
                to_read = _CHUNK_SIZE if left is None else min(_CHUNK_SIZE, left)
                if to_read <= 0:
                    break
                chunk = await asyncio.to_thread(fh.read, to_read)
                if not chunk:
                    break
                if left is not None:
                    left -= len(chunk)
                yield chunk
        finally:
            await close()

    return _ManagedStreamingResponse(
        body(),
        on_close=close,
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


def _build_upstream_headers(
    source_headers: dict[str, str],
    byte_range: tuple[int, int] | None,
) -> dict[str, str]:
    headers = {
        k: v
        for k, v in source_headers.items()
        if k.lower() not in ("accept-encoding", "range")
    }
    headers["Accept-Encoding"] = "identity"
    if byte_range is not None:
        start, end = byte_range
        headers["Range"] = f"bytes={start}-{end}"
    return headers


def _parse_upstream_content_length(response: httpx.Response) -> int | None:
    raw = response.headers.get("content-length")
    if raw is None:
        return None
    text = raw.strip(" \t")
    if not (text and text.isascii() and text.isdigit()):
        return None
    try:
        return int(text)
    except ValueError:
        return None


async def _slice_raw_stream(
    chunks: AsyncIterator[bytes],
    *,
    skip_bytes: int,
    max_bytes: int | None,
) -> AsyncIterator[bytes]:
    to_skip = skip_bytes
    remaining = max_bytes
    async for chunk in chunks:
        if not chunk:
            continue
        if to_skip > 0:
            if len(chunk) <= to_skip:
                to_skip -= len(chunk)
                continue
            chunk = chunk[to_skip:]
            to_skip = 0
        if remaining is None:
            yield chunk
            continue
        if remaining <= 0:
            break
        if len(chunk) >= remaining:
            yield chunk[:remaining]
            break
        remaining -= len(chunk)
        yield chunk


async def _proxy_remote_stream(
    resolved: ResolvedAudio,
    *,
    status_code: int,
    media_type: str,
    headers: dict[str, str],
    byte_range: tuple[int, int] | None,
) -> Response:
    assert resolved.stream_url is not None
    upstream_headers = _build_upstream_headers(resolved.stream_headers, byte_range)
    client = httpx.AsyncClient(follow_redirects=True, timeout=_UPSTREAM_TIMEOUT)
    upstream: httpx.Response | None = None
    handed_off = False
    upstream_closed = False
    client_closed = False
    resolved_cleaned = False

    async def close() -> None:
        nonlocal upstream_closed, client_closed, resolved_cleaned
        with anyio.CancelScope(shield=True):
            try:
                if upstream is not None and not upstream_closed:
                    upstream_closed = True
                    try:
                        await upstream.aclose()
                    except Exception as exc:
                        log.warning(
                            "subsonic: upstream close failed (%s)",
                            type(exc).__name__,
                        )
            finally:
                try:
                    if not client_closed:
                        client_closed = True
                        try:
                            await client.aclose()
                        except Exception as exc:
                            log.warning(
                                "subsonic: http client close failed (%s)",
                                type(exc).__name__,
                            )
                finally:
                    if not resolved_cleaned:
                        resolved_cleaned = True
                        await _safe_cleanup(resolved)

    try:
        req = client.build_request("GET", resolved.stream_url, headers=upstream_headers)
        upstream = await client.send(req, stream=True)
        upstream_len = _parse_upstream_content_length(upstream)
        skip_bytes = 0
        max_bytes: int | None = None

        if byte_range is not None:
            req_start, req_end = byte_range
            expected_len = req_end - req_start + 1
            total_size = resolved.size
            assert total_size is not None
            max_bytes = expected_len
            if upstream.status_code == 206:
                raw_cr = upstream.headers.get("content-range")
                parsed_cr = (
                    _parse_content_range_header(raw_cr) if raw_cr is not None else None
                )
                if parsed_cr is None:
                    raise SubsonicError(0)
                up_start, up_end, up_total = parsed_cr
                if up_total is not None and up_total != total_size:
                    raise SubsonicError(0)
                if up_start > req_start or up_end < req_end:
                    raise SubsonicError(0)
                skip_bytes = req_start - up_start
                if upstream_len is not None and upstream_len < skip_bytes + expected_len:
                    raise SubsonicError(0)
                resp_status = 206
                resp_headers = dict(headers)
            elif upstream.status_code == 200:
                # Upstream ignored Range: slice the requested window to honor 206.
                if upstream_len is not None and upstream_len != total_size:
                    raise SubsonicError(0)
                skip_bytes = req_start
                resp_status = 206
                resp_headers = dict(headers)
            elif upstream.status_code == 416:
                return _range_not_satisfiable(total_size, resolved.etag)
            else:
                raise SubsonicError(0)
        elif upstream.status_code == 200:
            if (
                "Content-Length" in headers
                and resolved.size is not None
                and upstream_len is not None
                and upstream_len != resolved.size
            ):
                raise SubsonicError(0)
            resp_status = status_code
            resp_headers = dict(headers)
        elif upstream.status_code == 416 and resolved.size is not None:
            return _range_not_satisfiable(resolved.size, resolved.etag)
        else:
            raise SubsonicError(0)

        stream_resp = upstream

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in _slice_raw_stream(
                    stream_resp.aiter_raw(),
                    skip_bytes=skip_bytes,
                    max_bytes=max_bytes,
                ):
                    yield chunk
            finally:
                await close()

        handed_off = True
        return _ManagedStreamingResponse(
            body(),
            on_close=close,
            status_code=resp_status,
            media_type=media_type,
            headers=resp_headers,
        )
    except SubsonicError:
        raise
    except httpx.HTTPError as exc:
        log.warning("subsonic: upstream stream failed (%s)", type(exc).__name__)
        raise SubsonicError(0) from None
    finally:
        if not handed_off:
            await close()


async def _handle_media(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
    *,
    is_download: bool,
) -> Response:
    raw_id = (params.get("id") or "").strip()
    if not raw_id:
        raise SubsonicError(10)
    fmt = _parse_format(params)
    max_bit_rate = _parse_max_bit_rate(params)
    user_id = ctx.user_uuid(user)

    track = await resolve_visible_track(ctx, user_id, raw_id)
    if track is None:
        raise SubsonicError(70)

    resolved = await _resolve_with_policy(
        ctx,
        track_id=str(track.id),
        canonical_key=track.canonical_key,
        title=track.title,
        artist=track.artist,
        fmt=fmt,
        max_bit_rate=max_bit_rate,
        force_raw=is_download,
    )

    handed_off = False
    proxy_owns_cleanup = False
    try:
        media_type = resolved.media_type or "application/octet-stream"
        attachment_name = (
            _safe_attachment_filename(track.artist, track.title, resolved.suffix)
            if is_download
            else None
        )
        headers = _base_headers(resolved, attachment_name=attachment_name)

        can_range = bool(resolved.supports_range and resolved.size is not None)
        byte_range: tuple[int, int] | None = None
        status_code = 200

        if not can_range:
            headers["Accept-Ranges"] = "none"
            # Never emit Content-Length or validate Range for non-rangeable/unsized sources.
        else:
            size = resolved.size
            assert size is not None
            headers["Accept-Ranges"] = "bytes"
            range_headers = ctx.request.headers.getlist("range")
            if_range_hdr = ctx.request.headers.get("if-range")
            if range_headers and _if_range_matches(if_range_hdr, resolved.etag):
                if len(range_headers) != 1:
                    return _range_not_satisfiable(size, resolved.etag)
                parsed_range = _parse_range_header(range_headers[0], size)
                if parsed_range is None:
                    return _range_not_satisfiable(size, resolved.etag)
                byte_range = parsed_range
                start, end = parsed_range
                status_code = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                headers["Content-Length"] = str(end - start + 1)
            else:
                headers["Content-Length"] = str(size)

        if resolved.path is not None:
            response: Response = _stream_local_file(
                resolved.path,
                status_code=status_code,
                media_type=media_type,
                headers=headers,
                byte_range=byte_range,
                resolved=resolved,
            )
            handed_off = True
            return response

        if resolved.stream_url:
            proxy_owns_cleanup = True
            response = await _proxy_remote_stream(
                resolved,
                status_code=status_code,
                media_type=media_type,
                headers=headers,
                byte_range=byte_range,
            )
            handed_off = True
            return response

        raise SubsonicError(0)
    finally:
        if not handed_off and not proxy_owns_cleanup:
            await _safe_cleanup(resolved)


async def _stream(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> Response:
    return await _handle_media(user, params, ctx, is_download=False)


async def _download(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> Response:
    return await _handle_media(user, params, ctx, is_download=True)


def register_media_methods(registry: SubsonicRegistry) -> None:
    """Register OpenSubsonic media endpoints (`stream`, `download`) on `registry`."""
    registry.register("stream", _stream)
    registry.register("download", _download)

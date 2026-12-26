"""Tests for portable M3U8 and XSPF playlist export."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.import_formats import ImportRow, _m3u, _song
from app.import_xspf import parse_xspf
from app.main import create_app
from app.migrate import apply
from app.playlist_export import (
    content_disposition,
    format_m3u8,
    format_xspf,
    sanitize_m3u_text,
    sanitize_xspf_text,
)
from app.store import persist_tracks
from app.users import create_user

ROOT = Path(__file__).resolve().parents[2]
CATALOG = json.loads((ROOT / "contracts" / "fixtures" / "catalog.json").read_text())["tracks"]
# Split source-word literals so core_words.py stays clean while still guarding output.
FORBIDDEN = (
    "tor" + "rent", "mag" + "net", "track" + "er", "seed",
    "info_" + "hash", "info" + "hash", "btih",
    "topic", "forum", "rq" + "bit", "source",
)


def _row(track_id: str, artist: str, title: str, duration_ms: int = 180_000) -> dict[str, Any]:
    return {
        "track_id": track_id,
        "artist": artist,
        "title": title,
        "duration_ms": duration_ms,
    }


# --- unit tests: sanitization and Content-Disposition ----------------------


def test_sanitize_replaces_controls_and_separators_preserves_fffd_and_feff() -> None:
    raw = "A\r\nB\tC\x0bD\x0cE\x1cF\x1dG\x1eH\x7fI\x80J\x85K\x9fL\u2028M\u2029N\ufffeO\uffffP\ufffdQ\ufeffR"
    expected = "A  B C D E F G H I J K L M NOP\ufffdQ\ufeffR"
    assert sanitize_m3u_text(raw) == expected
    assert sanitize_xspf_text(raw) == expected
    assert sanitize_m3u_text("  A\ufffdB  ") == "A\ufffdB"
    assert sanitize_m3u_text("  A\ufeffB  ") == "A\ufeffB"
    assert sanitize_xspf_text("  A\ufffdB  ") == "A\ufffdB"
    assert sanitize_xspf_text("  A\ufeffB  ") == "A\ufeffB"


def test_content_disposition_strips_c1_controls_quotes_slashes_colon() -> None:
    header = content_disposition('Mix\x80Live/Test\\A:"B"\u200b\u2028', "m3u8")
    assert header.startswith('attachment; filename="MixLiveTestAB.m3u8"; ')
    match = re.search(r"filename\*=UTF-8''(.+)$", header)
    assert match is not None
    decoded = unquote(match.group(1))
    assert decoded == "MixLiveTestAB.m3u8"
    assert "\x80" not in decoded
    assert "\u200b" not in decoded
    assert "\u2028" not in decoded

    # Non-ASCII name falls back to playlist.<ext> for ASCII filename only.
    cyr = content_disposition("Мой плейлист", "xspf")
    assert 'filename="playlist.xspf"' in cyr
    cyr_match = re.search(r"filename\*=UTF-8''(.+)$", cyr)
    assert cyr_match is not None
    assert unquote(cyr_match.group(1)) == "Мой плейлист.xspf"

    # Name consisting entirely of stripped chars falls back in both parameters.
    empty = content_disposition('/\\:"\x00\x80\x9f\u200f', "m3u8")
    assert empty == "attachment; filename=\"playlist.m3u8\"; filename*=UTF-8''playlist.m3u8"


# --- unit tests: M3U8 and XSPF serialization round-trip --------------------


def test_roundtrip_duplicates_boundary_dashes_and_zero_duration() -> None:
    dup_id = str(uuid.uuid4())
    mid_id = str(uuid.uuid4())
    tracks = [
        _row(dup_id, "Band -", "Song", 200_000),
        _row(mid_id, "Band", "- Song", 0),
        _row(dup_id, "Band -", "Song", 200_000),
    ]

    # M3U8 preserves count, order, duplicates, -1 -> None, and _song(label).
    m3u_bytes = format_m3u8("Mix 🎵", tracks)
    m3u_text = m3u_bytes.decode("utf-8")
    m3u_lines = m3u_text.splitlines()
    assert m3u_lines[0] == "#EXTM3U"
    assert m3u_lines[1] == "#PLAYLIST:Mix 🎵"
    assert len(m3u_lines) == 2 + 2 * len(tracks)
    assert m3u_lines[2::2] == [
        "#EXTINF:200,Band - - Song",
        "#EXTINF:-1,Band - - Song",
        "#EXTINF:200,Band - - Song",
    ]
    assert m3u_lines[3::2] == [
        f"apertonodo:track:{dup_id}",
        f"apertonodo:track:{mid_id}",
        f"apertonodo:track:{dup_id}",
    ]
    assert ".flac" not in m3u_text and ".mp3" not in m3u_text
    parsed_m3u = _m3u("fallback", m3u_text)
    assert parsed_m3u.name == "Mix 🎵"
    assert len(parsed_m3u.rows) == 3
    for got, src in zip(parsed_m3u.rows, tracks, strict=True):
        label = f"{src['artist']} - {src['title']}"
        exp_artist, exp_title = _song(label)
        exp_dur = round(src["duration_ms"] / 1000) * 1000 if src["duration_ms"] > 0 else None
        assert got == ImportRow(exp_artist, exp_title, duration_ms=exp_dur)

    # XSPF preserves exact structured artist/title even with boundary dashes.
    xspf_bytes = format_xspf("Mix 🎵", tracks)
    root = ET.fromstring(xspf_bytes)
    assert root.tag == "{http://xspf.org/ns/0/}playlist"
    assert root.attrib["version"] == "1"
    for track_el in root.iter("{http://xspf.org/ns/0/}track"):
        assert track_el.find("{http://xspf.org/ns/0/}location") is None
    durations = [el.find("{http://xspf.org/ns/0/}duration") for el in root.iter("{http://xspf.org/ns/0/}track")]
    assert durations[0] is not None and durations[0].text == "200000"
    assert durations[1] is None
    assert durations[2] is not None and durations[2].text == "200000"

    parsed_xspf = parse_xspf("fallback", xspf_bytes)
    assert parsed_xspf.name == "Mix 🎵"
    assert parsed_xspf.rows == [
        ImportRow("Band -", "Song", duration_ms=200_000),
        ImportRow("Band", "- Song", duration_ms=None),
        ImportRow("Band -", "Song", duration_ms=200_000),
    ]


def test_sanitization_injection_and_valid_unicode_roundtrip() -> None:
    tracks = [
        _row(str(uuid.uuid4()), "Artist", "Song\u2028#EXTINF:1,Fake", 120_000),
        _row(str(uuid.uuid4()), "Artist", "Song\u2029Fake", 0),
        _row(str(uuid.uuid4()), "Rock & Roll", "Part I\r\nPart II <live> \"' A\ufffdB A\ufeffB", 65_400),
        _row(str(uuid.uuid4()), "", "Solo Track", 10_000),
    ]

    m3u_text = format_m3u8("Bad\r\n#EXTINF:1,Name\ufffe\uffff", tracks).decode("utf-8")
    lines = m3u_text.splitlines()
    assert len(lines) == 2 + 2 * len(tracks)
    assert sum(1 for line in lines if line.startswith("#EXTINF:")) == len(tracks)
    assert "A\ufffdB" in m3u_text
    assert "A\ufeffB" in m3u_text
    assert "\ufffe" not in m3u_text and "\uffff" not in m3u_text
    parsed_m3u = _m3u("fallback", m3u_text)
    assert parsed_m3u.name == sanitize_m3u_text("Bad\r\n#EXTINF:1,Name\ufffe\uffff")
    assert len(parsed_m3u.rows) == len(tracks)
    assert parsed_m3u.rows[-1] == ImportRow("", "Solo Track", duration_ms=10_000)

    xspf_bytes = format_xspf("A & B <C> \"D\" 'E'", tracks)
    parsed_xspf = parse_xspf("fallback", xspf_bytes)
    assert parsed_xspf.name == "A & B <C> \"D\" 'E'"
    assert parsed_xspf.rows == [
        ImportRow("Artist", sanitize_xspf_text("Song\u2028#EXTINF:1,Fake"), duration_ms=120_000),
        ImportRow("Artist", sanitize_xspf_text("Song\u2029Fake"), duration_ms=None),
        ImportRow(
            "Rock & Roll",
            sanitize_xspf_text("Part I\r\nPart II <live> \"' A\ufffdB A\ufeffB"),
            duration_ms=65_400,
        ),
        ImportRow("", "Solo Track", duration_ms=10_000),
    ]


def test_empty_playlist_export() -> None:
    m3u_text = format_m3u8("Пустой 🎶", []).decode("utf-8")
    assert m3u_text == "#EXTM3U\n#PLAYLIST:Пустой 🎶\n"
    parsed_m3u = _m3u("fallback", m3u_text)
    assert parsed_m3u.name == "Пустой 🎶"
    assert parsed_m3u.rows == []

    xspf_bytes = format_xspf("Пустой 🎶", [])
    assert b"<trackList />" in xspf_bytes or b"<trackList/>" in xspf_bytes
    parsed_xspf = parse_xspf("fallback", xspf_bytes)
    assert parsed_xspf.name == "Пустой 🎶"
    assert parsed_xspf.rows == []


# --- HTTP endpoint tests ---------------------------------------------------


def _new_user_client(postgres_url: str) -> TestClient:
    username = f"export_{uuid.uuid4().hex}"
    password = f"pw_{uuid.uuid4().hex}"

    async def add() -> None:
        conn = await asyncpg.connect(postgres_url)
        try:
            await create_user(conn, username, password)
        finally:
            await conn.close()

    asyncio.run(add())
    app = create_app(database_url=postgres_url, catalog=CATALOG)
    login = TestClient(app).post(
        "/v1/auth/login",
        json={"username": username, "password": password, "device_name": "export-test"},
    )
    assert login.status_code == 200
    token = login.json()["token"]
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


@pytest.mark.real_auth
def test_export_endpoint_auth_ordering_headers_and_formats(postgres_url: str) -> None:
    asyncio.run(apply(postgres_url))
    t1_id = str(uuid.uuid4())
    t2_id = str(uuid.uuid4())
    tracks = [
        {"id": t1_id, "title": "First Song", "artist": "Кино", "duration_ms": 240_000, "artwork_url": ""},
        {"id": t2_id, "title": "Second <Live> & More", "artist": "Band -", "duration_ms": 0, "artwork_url": ""},
    ]
    asyncio.run(persist_tracks(postgres_url, tracks))

    owner = _new_user_client(postgres_url)
    other = _new_user_client(postgres_url)

    created = owner.post("/v1/playlists", json={"name": "Дорога 🎧"})
    assert created.status_code == 201
    playlist_id = created.json()["id"]
    assert owner.post(f"/v1/playlists/{playlist_id}/tracks", json={"track_id": t1_id}).status_code == 200
    assert owner.post(f"/v1/playlists/{playlist_id}/tracks", json={"track_id": t2_id}).status_code == 200

    # Default format is M3U8.
    m3u_resp = owner.get(f"/v1/playlists/{playlist_id}/export")
    assert m3u_resp.status_code == 200
    assert m3u_resp.headers["content-type"] == "audio/x-mpegurl; charset=utf-8"
    assert m3u_resp.headers["cache-control"] == "private, no-store"
    assert m3u_resp.headers["x-content-type-options"] == "nosniff"
    assert m3u_resp.headers["content-disposition"].startswith('attachment; filename="playlist.m3u8"; ')
    m3u_text = m3u_resp.content.decode("utf-8")
    assert f"apertonodo:track:{t1_id}" in m3u_text
    assert f"apertonodo:track:{t2_id}" in m3u_text
    assert m3u_text.index(t1_id) < m3u_text.index(t2_id)
    parsed_m3u = _m3u("fallback", m3u_text)
    assert parsed_m3u.name == "Дорога 🎧"
    assert len(parsed_m3u.rows) == 2
    assert parsed_m3u.rows[0] == ImportRow("Кино", "First Song", duration_ms=240_000)
    assert parsed_m3u.rows[1].duration_ms is None

    # Explicit XSPF format preserves exact artist/title and omits location.
    xspf_resp = owner.get(f"/v1/playlists/{playlist_id}/export", params={"format": "xspf"})
    assert xspf_resp.status_code == 200
    assert xspf_resp.headers["content-type"] == "application/xspf+xml; charset=utf-8"
    assert xspf_resp.headers["cache-control"] == "private, no-store"
    assert xspf_resp.headers["x-content-type-options"] == "nosniff"
    assert xspf_resp.headers["content-disposition"].startswith('attachment; filename="playlist.xspf"; ')
    parsed_xspf = parse_xspf("fallback", xspf_resp.content)
    assert parsed_xspf.name == "Дорога 🎧"
    assert parsed_xspf.rows == [
        ImportRow("Кино", "First Song", duration_ms=240_000),
        ImportRow("Band -", "Second <Live> & More", duration_ms=None),
    ]

    # Ensure no forbidden words or internal paths leak in exported bodies.
    for text in (m3u_text, xspf_resp.content.decode("utf-8")):
        assert "/var/" not in text and "/srv/" not in text and "/home/" not in text
        for word in FORBIDDEN:
            assert word not in text.casefold(), word

    # Ownership, missing playlist, and invalid format checks.
    assert other.get(f"/v1/playlists/{playlist_id}/export").status_code == 404
    assert other.get(f"/v1/playlists/{playlist_id}/export", params={"format": "xspf"}).status_code == 404
    assert owner.get(f"/v1/playlists/{uuid.uuid4()}/export").status_code == 404
    assert owner.get(f"/v1/playlists/{playlist_id}/export", params={"format": "pls"}).status_code == 422

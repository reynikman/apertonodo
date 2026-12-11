"""Library.public() batches and deduplicates playability checks in one call."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest

from app import catalog, images
from app.library import Library
from app.main import create_app


class _DummyConn:
    pass


def test_library_public_batches_and_deduplicates_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture_id = str(uuid4())
    app = create_app(
        database_url=None,
        catalog=[
            {
                "id": fixture_id,
                "title": "Tone",
                "artist": "Fixture",
                "duration_ms": 1000,
                "test_tone": True,
            }
        ],
    )
    lib = Library(app, database_url=None)

    async def no_covers(_conn: Any, _ids: list[str]) -> dict[str, str]:
        return {}

    monkeypatch.setattr(images, "song_covers_of", no_covers)

    calls: list[list[tuple[str, str]]] = []
    available = {
        ("dua lipa", "New Rules"),
        ("muse", "Starlight"),
    }

    async def fake_playable_pairs(
        _conn: Any, pairs: list[tuple[str, str]]
    ) -> list[bool]:
        calls.append(list(pairs))
        return [pair in available for pair in pairs]

    async def fail_per_artist(*_args: Any, **_kwargs: Any) -> list[bool]:
        raise AssertionError("Library.public must batch via playable_pairs, not loop playable")

    monkeypatch.setattr(catalog, "playable_pairs", fake_playable_pairs)
    monkeypatch.setattr(catalog, "playable", fail_per_artist)

    rows = [
        {"track_id": uuid4(), "title": "New Rules", "artist": "Dua Lipa", "duration_ms": 200000, "artwork_url": ""},
        {"track_id": uuid4(), "title": "Missing Track", "artist": "Unknown", "duration_ms": 180000, "artwork_url": "", "missing": True},
        {"track_id": fixture_id, "title": "Tone", "artist": "Fixture", "duration_ms": 1000, "artwork_url": ""},
        {"track_id": uuid4(), "title": "Starlight", "artist": "Muse", "duration_ms": 240000, "artwork_url": ""},
        {"track_id": uuid4(), "title": "No Match", "artist": "Coldplay", "duration_ms": 210000, "artwork_url": ""},
        # Non-adjacent duplicate with different artist casing: must be deduplicated
        {"track_id": uuid4(), "title": "New Rules", "artist": "  DUA LIPA ", "duration_ms": 200000, "artwork_url": ""},
    ]

    result = asyncio.run(lib.public(_DummyConn(), rows))  # type: ignore[arg-type]

    assert len(calls) == 1, f"expected 1 batched call, got {len(calls)}"
    assert calls[0] == [
        ("dua lipa", "New Rules"),
        ("muse", "Starlight"),
        ("coldplay", "No Match"),
    ]
    assert [t["playable"] for t in result] == [True, False, True, True, False, True]


def test_library_public_empty_or_only_missing_skips_playable_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(database_url=None, catalog=[])
    lib = Library(app, database_url=None)

    async def no_covers(_conn: Any, _ids: list[str]) -> dict[str, str]:
        return {}

    async def fail_pairs(*_args: Any, **_kwargs: Any) -> list[bool]:
        raise AssertionError("should not query extensions when nothing pending")

    monkeypatch.setattr(images, "song_covers_of", no_covers)
    monkeypatch.setattr(catalog, "playable_pairs", fail_pairs)

    assert asyncio.run(lib.public(_DummyConn(), [])) == []  # type: ignore[arg-type]
    only_missing = [
        {"track_id": uuid4(), "title": "Gone", "artist": "Band", "duration_ms": 1000, "artwork_url": "", "missing": True}
    ]
    out = asyncio.run(lib.public(_DummyConn(), only_missing))  # type: ignore[arg-type]
    assert out[0]["playable"] is False

"""Playable handles calls from background threads running separate event loops."""

from __future__ import annotations

import asyncio
import json
import logging
import threading

import httpx
import pytest

from app.playable_from_extensions import Playable

EXT_URL = "http://ext-cross-loop.test"


def _make_transport(have: set[tuple[str, str]]) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(
                200, json={"name": "ext", "version": "1", "features": ["has"]}
            )
        assert request.url.path == "/v1/has"
        pairs = [(p["artist"], p["title"]) for p in json.loads(request.content)["pairs"]]
        return httpx.Response(200, json={"hits": [pair in have for pair in pairs]})

    return httpx.MockTransport(handler)


def test_playable_worker_thread_first_and_concurrent_without_runtime_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    have = {("Dua Lipa", "New Rules"), ("Muse", "Starlight")}
    created_locals: list[httpx.AsyncClient] = []

    def local_factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=_make_transport(have))
        created_locals.append(client)
        return client

    async def run() -> None:
        async with httpx.AsyncClient(transport=_make_transport(have)) as main_client:
            # Created on the main loop (same as application lifespan in production)
            playable = Playable(
                {"ext": EXT_URL}, client=main_client, client_factory=local_factory
            )

            errors: list[BaseException] = []
            worker_results: list[list[bool]] = []

            def worker(pairs: list[tuple[str, str]]) -> None:
                try:
                    res = asyncio.run(playable.pairs(pairs))
                    worker_results.append(res)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            # 1. Background thread calls Playable FIRST before the main loop ever does
            t1 = threading.Thread(
                target=worker,
                args=([("Dua Lipa", "New Rules"), ("Unknown", "Missing")],),
            )
            t1.start()
            t1.join(timeout=5.0)
            assert not t1.is_alive(), "worker thread timed out"
            assert not errors, f"worker raised: {errors}"
            assert worker_results == [[True, False]]

            # 2. Main loop and another background thread call Playable concurrently
            t2 = threading.Thread(
                target=worker,
                args=([("Muse", "Starlight"), ("Nobody", "Song")],),
            )
            t2.start()
            main_res = await playable.pairs(
                [("Dua Lipa", "New Rules"), ("Nope", "Track")]
            )
            t2.join(timeout=5.0)
            assert not t2.is_alive(), "second worker thread timed out"
            assert not errors, f"worker raised: {errors}"
            assert main_res == [True, False]
            assert worker_results == [[True, False], [True, False]]

    with caplog.at_level(logging.WARNING, logger="apertonodo"):
        asyncio.run(run())

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], (
        f"unexpected warnings: {[r.getMessage() for r in caplog.records]}"
    )
    assert len(created_locals) == 2
    assert all(client.is_closed for client in created_locals)


def test_default_borrowed_transport_is_not_closed_by_worker_thread() -> None:
    """Without an explicit client_factory, worker threads must not close the owner transport."""
    have = {("Dua Lipa", "New Rules")}
    closed = {"count": 0}

    class _TrackingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self._inner = _make_transport(have)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await self._inner.handle_async_request(request)

        async def aclose(self) -> None:
            closed["count"] += 1

    async def run() -> None:
        transport = _TrackingTransport()
        async with httpx.AsyncClient(transport=transport) as main_client:
            playable = Playable({"ext": EXT_URL}, client=main_client)
            errs: list[BaseException] = []
            out: list[list[bool]] = []

            def worker() -> None:
                try:
                    out.append(asyncio.run(playable.pairs([("Dua Lipa", "New Rules"), ("X", "Y")])))
                except BaseException as exc:  # noqa: BLE001
                    errs.append(exc)

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5.0)
            assert not errs and out == [[True, False]]
            assert closed["count"] == 0, "worker thread closed the owner transport"
            # Owner client still works after worker exited
            assert await playable.pairs([("Dua Lipa", "New Rules")]) == [True]
        assert closed["count"] == 1

    asyncio.run(run())

"""W3C-02: End-to-end payload contract tests between real api.js and live FastAPI routes."""

from __future__ import annotations

import json
import secrets
import subprocess
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest

from app.auth import WEB_REFRESH_COOKIE_NAME
from app.main import create_app
from app.migrate import apply
from app.store import persist_tracks
from app.users import create_user

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
KEY = secrets.token_urlsafe(32)
LOOPBACK = ".".join(["127", "0", "0", "1"])

NODE_DUMP_SCRIPT = r"""
import { pathToFileURL } from "node:url";
import path from "node:path";

const webDir = process.env.WEB_DIR;
const cfg = JSON.parse(process.env.CONTRACT_CFG);
const { createApiClient } = await import(pathToFileURL(path.join(webDir, "api.js")).href);

const recorded = [];
globalThis.fetch = async (url, init = {}) => {
  const method = String(init.method || "GET").toUpperCase();
  const pathStr = String(url);
  const rawBody = init.body === undefined ? null : String(init.body);
  const body = rawBody ? JSON.parse(rawBody) : null;
  recorded.push({
    method,
    path: pathStr,
    rawBody,
    body,
    credentials: init.credentials || "omit",
    headers: init.headers || {},
  });
  if (pathStr === "/v1/auth/login") {
    return makeResp(200, { token: cfg.token, user: { id: cfg.userId, username: cfg.username } });
  }
  if (pathStr === "/v1/auth/web-refresh") {
    return makeResp(200, { token: cfg.refreshedToken, user_id: cfg.userId, username: cfg.username });
  }
  return makeResp(200, { status: "ok", expires_in: 1800 });
};

function makeResp(status, payload) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => payload,
  };
}

const api = createApiClient();
if (cfg.phase === "session") {
  await api.login(cfg.username, cfg.password, "ContractTest");
  await api.restoreSession();
  await api.recordHistory(cfg.trackId, 45000);
  await api.setHistoryPause(true, 3);
  await api.setHistoryPause(true);
  await api.setHistoryPause(false);
  await api.addFavorite(cfg.trackId);
  await api.setRating(cfg.trackId, 4, false);
  await api.createPlaylist("Contract Mix");
  await api.logout();
} else if (cfg.phase === "remove") {
  await api.login(cfg.username, cfg.password, "ContractTest");
  await api.removeHistory(cfg.trackId, cfg.playedAt);
}
api.dispose();
process.stdout.write(JSON.stringify(recorded));
"""


def _dump_api_js_requests(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", NODE_DUMP_SCRIPT],
        env={
            "WEB_DIR": str(WEB_DIR),
            "CONTRACT_CFG": json.dumps(cfg),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node contract dump failed:\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout)


def _extract_cookie(set_cookie_headers: list[str], name: str) -> str:
    for header in set_cookie_headers:
        first = header.split(";", 1)[0]
        cname, sep, value = first.partition("=")
        if sep == "=" and cname == name:
            return value
    raise AssertionError(f"cookie {name!r} missing from {set_cookie_headers!r}")


def _replay_headers(
    req: dict[str, Any],
    *,
    expected_token: str | None = None,
    real_bearer: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = dict(req["headers"])
    if expected_token is not None:
        assert headers.get("Authorization") == f"Bearer {expected_token}", (
            f"{req['path']} did not send expected Bearer from api.js: {headers!r}"
        )
        assert real_bearer is not None
        headers["Authorization"] = f"Bearer {real_bearer}"
    else:
        assert "Authorization" not in headers, f"{req['path']} must not send Authorization"
    if extra:
        headers.update(extra)
    return headers


def _client(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(LOOPBACK, 50000)),  # type: ignore[arg-type]
        base_url="http://test",
    )


@pytest.mark.real_auth
async def test_api_js_payloads_match_live_fastapi_contracts(postgres_url: str) -> None:
    await apply(postgres_url)
    username = f"c_{secrets.token_hex(6)}"
    password = secrets.token_urlsafe(16)
    conn = await asyncpg.connect(postgres_url)
    try:
        user_id = str(await create_user(conn, username, password, is_admin=False))
    finally:
        await conn.close()

    track_id = str(uuid.uuid4())
    track = {
        "id": track_id,
        "title": "Contract Song",
        "artist": "Contract Artist",
        "duration_ms": 180_000,
        "artwork_url": "",
    }
    try:
        await persist_tracks(postgres_url, [track])
        app = create_app(database_url=postgres_url, catalog=[track], api_key=KEY)
        requests = _dump_api_js_requests(
            {
                "phase": "session",
                "username": username,
                "password": password,
                "userId": user_id,
                "trackId": track_id,
                "token": "placeholder-token",
                "refreshedToken": "placeholder-refresh",
            }
        )

        by_path: dict[str, list[dict[str, Any]]] = {}
        for req in requests:
            by_path.setdefault(req["path"], []).append(req)

        async with _client(app) as client:
            # Login
            login_req = by_path["/v1/auth/login"][0]
            login_resp = await client.request(
                login_req["method"],
                login_req["path"],
                headers=_replay_headers(login_req),
                content=login_req["rawBody"],
            )
            assert login_resp.status_code == 200, login_resp.text
            bearer = login_resp.json()["token"]

            # Web session issuance (must carry Bearer and raw body captured from api.js)
            ws_req = by_path["/v1/auth/web-session"][0]
            assert ws_req["credentials"] == "same-origin"
            ws_resp = await client.request(
                ws_req["method"],
                ws_req["path"],
                headers=_replay_headers(
                    ws_req, expected_token="placeholder-token", real_bearer=bearer
                ),
                content=ws_req["rawBody"],
            )
            assert ws_resp.status_code == 200, ws_resp.text
            refresh_cookie = _extract_cookie(
                ws_resp.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
            )

            # Web refresh restoreSession() (no Bearer; forward captured headers and body)
            wr_req = by_path["/v1/auth/web-refresh"][0]
            assert wr_req["credentials"] == "same-origin"
            wr_resp = await client.request(
                wr_req["method"],
                wr_req["path"],
                headers=_replay_headers(
                    wr_req,
                    extra={
                        "Origin": "http://test",
                        "Sec-Fetch-Site": "same-origin",
                        "Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_cookie}",
                    },
                ),
                content=wr_req["rawBody"],
            )
            assert wr_resp.status_code == 200, wr_resp.text
            refreshed_bearer = wr_resp.json()["token"]

            # Domain POST contracts: zero 422 responses, all 200/201
            for path in (
                "/v1/history",
                "/v1/history/pause",
                "/v1/favorites",
                "/v1/ratings",
                "/v1/playlists",
            ):
                for req in by_path[path]:
                    resp = await client.request(
                        req["method"],
                        req["path"],
                        headers=_replay_headers(
                            req,
                            expected_token="placeholder-refresh",
                            real_bearer=refreshed_bearer,
                        ),
                        content=req["rawBody"],
                    )
                    assert resp.status_code != 422, (
                        f"{path} rejected api.js payload {req['body']}: {resp.text}"
                    )
                    assert resp.status_code in (200, 201), (
                        f"{path} -> {resp.status_code}: {resp.text}"
                    )

            # Verify persisted history row and replay api.js removeHistory(track_id, played_at)
            refreshed_hdr = {"Authorization": f"Bearer {refreshed_bearer}"}
            hist_resp = await client.get("/v1/history", headers=refreshed_hdr)
            assert hist_resp.status_code == 200, hist_resp.text
            hist_rows = hist_resp.json().get("tracks") or hist_resp.json().get("items") or []
            assert len(hist_rows) >= 1, hist_resp.text
            played_at = hist_rows[0]["played_at"]

            rm_requests = _dump_api_js_requests(
                {
                    "phase": "remove",
                    "username": username,
                    "password": password,
                    "userId": user_id,
                    "trackId": track_id,
                    "playedAt": played_at,
                    "token": "placeholder-token",
                    "refreshedToken": "placeholder-refresh",
                }
            )
            rm_req = next(r for r in rm_requests if r["path"] == "/v1/history/remove")
            rm_resp = await client.request(
                rm_req["method"],
                rm_req["path"],
                headers=_replay_headers(
                    rm_req,
                    expected_token="placeholder-token",
                    real_bearer=refreshed_bearer,
                ),
                content=rm_req["rawBody"],
            )
            assert rm_resp.status_code == 200, rm_resp.text
            assert rm_resp.json()["removed"] == 1

            # Logout (must carry Bearer and forward captured headers/body from api.js)
            lo_req = by_path["/v1/auth/logout"][0]
            assert lo_req["credentials"] == "same-origin"
            lo_resp = await client.request(
                lo_req["method"],
                lo_req["path"],
                headers=_replay_headers(
                    lo_req,
                    expected_token="placeholder-refresh",
                    real_bearer=refreshed_bearer,
                    extra={"Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_cookie}"},
                ),
                content=lo_req["rawBody"],
            )
            assert lo_resp.status_code == 200, lo_resp.text
    finally:
        cleanup_conn = await asyncpg.connect(postgres_url)
        try:
            for tbl in (
                "web_media_tickets",
                "web_access_tokens",
                "web_refresh_sessions",
                "user_tokens",
                "listens",
                "history_pause",
                "favorites",
                "ratings",
                "playlists",
            ):
                await cleanup_conn.execute(f"DELETE FROM {tbl} WHERE user_id = $1::uuid", user_id)
            await cleanup_conn.execute("DELETE FROM users WHERE id = $1::uuid", user_id)
            await cleanup_conn.execute("DELETE FROM tracks WHERE id = $1::uuid", track_id)
        finally:
            await cleanup_conn.close()

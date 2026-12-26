"""OpenSubsonic 30-method registry and unauthenticated access matrix."""

from __future__ import annotations

import secrets
from typing import Any
from xml.etree import ElementTree

import httpx
import pytest

from app.main import create_app

pytestmark = pytest.mark.real_auth

NS = "{http://subsonic.org/restapi}"

BASE_METHODS = frozenset(
    {
        "ping",
        "getLicense",
        "tokenInfo",
        "getOpenSubsonicExtensions",
    }
)
CATALOG_CORE_METHODS = frozenset(
    {
        "getMusicFolders",
        "getArtists",
        "getArtist",
        "getAlbum",
        "getSong",
    }
)
CATALOG_LIST_METHODS = frozenset(
    {
        "getIndexes",
        "getGenres",
        "getAlbumList",
        "getAlbumList2",
        "getRandomSongs",
    }
)
SEARCH_METHODS = frozenset({"search3", "search2"})
MEDIA_METHODS = frozenset({"stream", "download"})
COVER_METHODS = frozenset({"getCoverArt"})
PLAYLIST_METHODS = frozenset(
    {
        "getPlaylists",
        "getPlaylist",
        "createPlaylist",
        "updatePlaylist",
        "deletePlaylist",
    }
)
LIBRARY_METHODS = frozenset(
    {
        "star",
        "unstar",
        "getStarred",
        "getStarred2",
        "setRating",
        "scrobble",
    }
)

EXPECTED_METHODS = (
    BASE_METHODS
    | CATALOG_CORE_METHODS
    | CATALOG_LIST_METHODS
    | SEARCH_METHODS
    | MEDIA_METHODS
    | COVER_METHODS
    | PLAYLIST_METHODS
    | LIBRARY_METHODS
)
PUBLIC_METHODS = frozenset({"getOpenSubsonicExtensions"})
PROTECTED_METHODS = tuple(sorted(EXPECTED_METHODS - PUBLIC_METHODS))


def _build_app_without_db() -> Any:
    return create_app(
        database_url=None,
        catalog=[],
        api_key="matrix-" + secrets.token_hex(16),
    )


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


def _assert_json_error_10(resp: httpx.Response, path: str) -> None:
    assert resp.status_code == 200, f"{path}: HTTP {resp.status_code}: {resp.text}"
    assert resp.headers.get("content-type", "").startswith("application/json"), path
    body = resp.json()["subsonic-response"]
    assert body["status"] == "failed", f"{path}: {body}"
    error = body["error"]
    assert error["code"] == 10, f"{path}: {body}"
    assert isinstance(error["message"], str) and error["message"], f"{path}: {body}"


def _assert_xml_error_10(resp: httpx.Response, path: str) -> None:
    assert resp.status_code == 200, f"{path}: HTTP {resp.status_code}: {resp.text}"
    assert resp.headers.get("content-type", "").startswith(
        ("application/xml", "text/xml")
    ), path
    root = ElementTree.fromstring(resp.content)
    assert root.tag == f"{NS}subsonic-response", path
    assert root.attrib["status"] == "failed", f"{path}: {resp.text}"
    errors = root.findall(f"{NS}error")
    assert len(errors) == 1, f"{path}: {resp.text}"
    assert errors[0].attrib["code"] == "10", f"{path}: {resp.text}"
    assert errors[0].attrib.get("message"), f"{path}: {resp.text}"


def test_registry_contains_exact_30_expected_methods() -> None:
    assert len(BASE_METHODS) == 4
    assert len(EXPECTED_METHODS) == 30
    assert len(PROTECTED_METHODS) == 29

    app = _build_app_without_db()
    registry = app.state.subsonic_registry
    registered = registry.names()

    missing = EXPECTED_METHODS - registered
    extra = registered - EXPECTED_METHODS
    assert not missing and not extra, f"missing={sorted(missing)} extra={sorted(extra)}"
    assert len(registered) == 30
    assert {name for name in registered if registry.is_public(name)} == PUBLIC_METHODS


async def test_all_protected_methods_require_credentials_and_extensions_is_public() -> None:
    app = _build_app_without_db()

    async with _client(app) as client:
        for name in PROTECTED_METHODS:
            for suffix in ("", ".view"):
                path = f"/rest/{name}{suffix}"
                _assert_json_error_10(await client.get(path, params={"f": "json"}), path)
                _assert_xml_error_10(await client.get(path, params={"f": "xml"}), path)

        for suffix in ("", ".view"):
            path = f"/rest/getOpenSubsonicExtensions{suffix}"
            json_resp = await client.get(path, params={"f": "json"})
            assert json_resp.status_code == 200, f"{path}: {json_resp.text}"
            body = json_resp.json()["subsonic-response"]
            assert body["status"] == "ok", body
            ext_names = {item["name"] for item in body["openSubsonicExtensions"]}
            assert {"apiKeyAuthentication", "formPost"} <= ext_names

            xml_resp = await client.get(path, params={"f": "xml"})
            assert xml_resp.status_code == 200, f"{path}: {xml_resp.text}"
            assert xml_resp.headers.get("content-type", "").startswith(
                ("application/xml", "text/xml")
            ), path
            root = ElementTree.fromstring(xml_resp.content)
            assert root.tag == f"{NS}subsonic-response", path
            assert root.attrib["status"] == "ok", xml_resp.text
            xml_ext_names = {
                el.attrib.get("name")
                for el in root.findall(f"{NS}openSubsonicExtensions")
            }
            assert {"apiKeyAuthentication", "formPost"} <= xml_ext_names

"""FT-632 (Р-A94, Р-A16): OpenSubsonic server, first layer — "handshake" with third-party player.

Third-party players (Symfonium, DSub, Tempo, Feishin) communicate with the server in Subsonic dialect: `/rest/…` endpoints,
credentials in parameters, response in single envelope `subsonic-response`, error — code inside 200 response.
This card is language only: envelope, error codes, authentication, three utility endpoints. No music here yet.

Guarded:
- envelope and error codes match OpenSubsonic spec (JSON and XML);
- login by key (`apiKey`) and password (`p`, including `enc:`); "token + salt" login is honestly rejected
  with code 41 — server hashes passwords irreversibly and cannot verify such login;
- two login methods at once is rejected, rather than picking randomly;
- `getOpenSubsonicExtensions` responds without login (per spec), rest — only after login;
- parameters accepted both in URL and in POST body (`formPost` extension);
- logs contain no username, password, or key.

What tests do not prove: that real player connected; that login verifies real accounts
(verification is passed from outside — `SubsonicAuth`); that `/rest/…` endpoints are exposed on server — wiring in
`main.py`, guard entry (`guard.py`), and rate limiting brute force is done by lead on merge (Р-A92).
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID
from xml.etree import ElementTree

import pytest
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient

from app.subsonic import (
    ERRORS,
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
    install_subsonic,
)

NS = "{http://subsonic.org/restapi}"
PASSWORD = "sesam öffne dich"
API_KEY = "k9Qm2-apertonodo-key-7f3a"


class Accounts:
    """Test auth checker: one user, one password, one key."""

    def __init__(self) -> None:
        self.password_calls: list[tuple[str, str]] = []
        self.key_calls: list[str] = []

    async def by_password(self, username: str, password: str) -> SubsonicUser | None:
        self.password_calls.append((username, password))
        if username == "anna" and password == PASSWORD:
            return SubsonicUser(id="u-1", username="anna")
        return None

    async def by_api_key(self, api_key: str) -> SubsonicUser | None:
        self.key_calls.append(api_key)
        return SubsonicUser(id="u-1", username="anna") if api_key == API_KEY else None


@pytest.fixture
def accounts() -> Accounts:
    return Accounts()


@pytest.fixture
def client(accounts: Accounts) -> TestClient:
    app = FastAPI()
    install_subsonic(app, auth=accounts, server_version="0.9.0")
    return TestClient(app)


BY_KEY = {"apiKey": API_KEY, "v": "1.16.1", "c": "pytest", "f": "json"}
BY_PASSWORD = {"u": "anna", "p": PASSWORD, "v": "1.16.1", "c": "pytest", "f": "json"}


def _body(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    return response.json()["subsonic-response"]


def _ok(response: Any) -> dict[str, Any]:
    body = _body(response)
    assert body["status"] == "ok", body
    return body


def _error(response: Any) -> dict[str, Any]:
    body = _body(response)
    assert body["status"] == "failed", body
    assert set(body) == {
        "status",
        "version",
        "type",
        "serverVersion",
        "openSubsonic",
        "error",
    }
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    return body["error"]


def test_ping_envelope(client: TestClient) -> None:
    assert _ok(client.get("/rest/ping", params=BY_KEY)) == {
        "status": "ok",
        "version": "1.16.1",
        "type": "Apertonodo",
        "serverVersion": "0.9.0",
        "openSubsonic": True,
    }


def test_view_suffix_and_post_form(client: TestClient) -> None:
    assert _ok(client.get("/rest/ping.view", params=BY_KEY))["status"] == "ok"
    assert _ok(client.post("/rest/ping.view", data=BY_KEY))["status"] == "ok"
    assert _ok(client.post("/rest/ping", data=BY_PASSWORD))["status"] == "ok"
    # Part of parameters in query, part in body — also common among players.
    mixed = client.post(
        "/rest/ping", params={"f": "json", "c": "pytest"}, data={"apiKey": API_KEY}
    )
    assert _ok(mixed)["status"] == "ok"


def test_xml_is_the_default_format(client: TestClient) -> None:
    params = {k: v for k, v in BY_KEY.items() if k != "f"}
    for response in (
        client.get("/rest/ping", params=params),
        client.get("/rest/ping", params={**params, "f": "xml"}),
    ):
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(
            ("application/xml", "text/xml")
        )
        root = ElementTree.fromstring(response.content)
        assert root.tag == f"{NS}subsonic-response"
        assert root.attrib == {
            "status": "ok",
            "version": "1.16.1",
            "type": "Apertonodo",
            "serverVersion": "0.9.0",
            "openSubsonic": "true",
        }


def test_xml_error_and_license(client: TestClient) -> None:
    root = ElementTree.fromstring(
        client.get("/rest/ping", params={"apiKey": "wrong"}).content
    )
    assert root.attrib["status"] == "failed"
    [error] = root.findall(f"{NS}error")
    assert error.attrib["code"] == "44"
    assert error.attrib["message"]

    params = {k: v for k, v in BY_KEY.items() if k != "f"}
    root = ElementTree.fromstring(client.get("/rest/getLicense", params=params).content)
    [licence] = root.findall(f"{NS}license")
    assert licence.attrib["valid"] == "true"


def test_password_login_plain_and_hex(client: TestClient, accounts: Accounts) -> None:
    assert _ok(client.get("/rest/ping", params=BY_PASSWORD))["status"] == "ok"
    encoded = "enc:" + PASSWORD.encode().hex()
    assert (
        _ok(client.get("/rest/ping", params={**BY_PASSWORD, "p": encoded}))["status"]
        == "ok"
    )
    assert accounts.password_calls == [("anna", PASSWORD), ("anna", PASSWORD)]

    assert (
        _error(client.get("/rest/ping", params={**BY_PASSWORD, "p": "nope"}))["code"]
        == 40
    )
    assert (
        _error(client.get("/rest/ping", params={**BY_PASSWORD, "u": "boris"}))["code"]
        == 40
    )
    assert (
        _error(client.get("/rest/ping", params={**BY_PASSWORD, "p": "enc:zz"}))["code"]
        == 40
    )


def test_wrong_api_key(client: TestClient) -> None:
    assert (
        _error(client.get("/rest/ping", params={**BY_KEY, "apiKey": "wrong"}))["code"]
        == 44
    )


def test_token_and_salt_login_is_honestly_refused(
    client: TestClient, accounts: Accounts
) -> None:
    params = {
        "u": "anna",
        "t": "26719a1196d2a940705a59634eb18eab",
        "s": "c19b2d",
        "f": "json",
    }
    assert _error(client.get("/rest/ping", params=params))["code"] == 41
    assert accounts.password_calls == [] and accounts.key_calls == []


def test_conflicting_or_missing_credentials(
    client: TestClient, accounts: Accounts
) -> None:
    both = {**BY_KEY, "u": "anna"}
    assert _error(client.get("/rest/ping", params=both))["code"] == 43
    with_password = {**BY_KEY, "u": "anna", "p": PASSWORD}
    assert _error(client.get("/rest/ping", params=with_password))["code"] == 43
    assert accounts.password_calls == [] and accounts.key_calls == []

    assert _error(client.get("/rest/ping", params={"f": "json"}))["code"] == 10
    assert (
        _error(client.get("/rest/ping", params={"f": "json", "u": "anna"}))["code"]
        == 10
    )
    assert (
        _error(client.get("/rest/ping", params={"f": "json", "p": PASSWORD}))["code"]
        == 10
    )
    assert (
        _error(client.get("/rest/ping", params={"f": "json", "apiKey": ""}))["code"]
        == 10
    )


def test_license_and_token_info(client: TestClient) -> None:
    assert _ok(client.get("/rest/getLicense", params=BY_KEY))["license"] == {
        "valid": True
    }
    assert _ok(client.get("/rest/tokenInfo", params=BY_KEY))["tokenInfo"] == {
        "username": "anna"
    }
    by_password = client.get("/rest/tokenInfo.view", params=BY_PASSWORD)
    assert _ok(by_password)["tokenInfo"] == {"username": "anna"}


def test_extensions_are_public_everything_else_is_not(
    client: TestClient, accounts: Accounts
) -> None:
    body = _ok(client.get("/rest/getOpenSubsonicExtensions", params={"f": "json"}))
    assert body["openSubsonicExtensions"] == [
        {"name": "apiKeyAuthentication", "versions": [1]},
        {"name": "formPost", "versions": [1]},
    ]
    assert accounts.password_calls == [] and accounts.key_calls == []
    wrong = {"f": "json", "apiKey": "wrong"}
    assert (
        _ok(client.get("/rest/getOpenSubsonicExtensions.view", params=wrong))["status"]
        == "ok"
    )

    for method in ("ping", "getLicense", "tokenInfo"):
        assert (
            _error(client.get(f"/rest/{method}", params={"f": "json"}))["code"] == 10
        ), method
        assert _error(client.get(f"/rest/{method}", params=wrong))["code"] == 44, method


def test_unknown_method_is_an_error_after_login(client: TestClient) -> None:
    assert (
        _error(client.get("/rest/jukeboxControl", params={"f": "json"}))["code"] == 10
    )
    error = _error(client.get("/rest/jukeboxControl.view", params=BY_KEY))
    assert error["code"] == 0
    assert "jukeboxControl" not in error["message"], (
        "do not echo foreign text from url back in response"
    )


def test_auth_check_failing_is_a_generic_error(
    client: TestClient, accounts: Accounts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    async def broken(api_key: str) -> SubsonicUser | None:
        raise RuntimeError(f"database down while checking {api_key}")

    accounts.by_api_key = broken  # type: ignore[method-assign]
    response = client.get("/rest/ping", params=BY_KEY)
    assert _error(response)["code"] == 0
    assert API_KEY not in response.text
    # Exception text contains the key: neither it, nor trace, nor query params must hit the log.
    ours = [r for r in caplog.records if r.name == "apertonodo"]
    assert ours, "auth check failure must leave a log line"
    for record in ours:
        assert API_KEY not in record.getMessage()
        assert record.exc_info is None


def test_log_has_no_credentials(
    client: TestClient, caplog: pytest.LogCaptureFixture, accounts: Accounts
) -> None:
    caplog.set_level(logging.DEBUG)
    client.get("/rest/ping", params=BY_KEY)
    client.get("/rest/ping", params=BY_PASSWORD)
    client.get(
        "/rest/ping", params={**BY_PASSWORD, "p": "enc:" + PASSWORD.encode().hex()}
    )
    client.get("/rest/ping", params={**BY_PASSWORD, "p": "wrong-guess-123"})
    client.post("/rest/ping", data={**BY_KEY, "apiKey": "wrong-key-456"})
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "apertonodo")
    for secret in (
        API_KEY,
        PASSWORD,
        PASSWORD.encode().hex(),
        "anna",
        "wrong-guess-123",
        "wrong-key-456",
    ):
        assert secret not in text, secret


def _make_app(
    accounts: Accounts,
    registry: SubsonicRegistry | None = None,
    *,
    database_url: str | None = None,
) -> tuple[FastAPI, SubsonicRegistry, TestClient]:
    app = FastAPI()
    reg = install_subsonic(
        app,
        auth=accounts,
        server_version="0.9.0",
        database_url=database_url,
        registry=registry,
    )
    return app, reg, TestClient(app)


def test_registry_isolation_and_base_methods(accounts: Accounts) -> None:
    app_a, reg_a, client_a = _make_app(accounts, database_url="postgres://a")
    reg_b_pre = SubsonicRegistry()

    async def only_a(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        assert ctx.app is app_a
        assert ctx.database_url == "postgres://a"
        return {"source": {"name": "a"}}

    async def only_b_pub(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        assert user is None
        return {"source": {"name": "b"}}

    reg_a.register("onlyA", only_a)
    reg_b_pre.register("onlyB", only_b_pub, public=True)
    app_b, reg_b, client_b = _make_app(accounts, registry=reg_b_pre)

    base = {"ping", "getLicense", "tokenInfo", "getOpenSubsonicExtensions"}
    assert reg_a is app_a.state.subsonic_registry
    assert reg_b is app_b.state.subsonic_registry and reg_b is reg_b_pre
    assert reg_a.names() == base | {"onlyA"}
    assert reg_b.names() == base | {"onlyB"}
    assert reg_a.is_public("getOpenSubsonicExtensions")
    assert not reg_a.is_public("ping")
    assert reg_b.is_public("onlyB")
    assert reg_a.get("onlyB") is None
    assert reg_b.get("onlyA") is None

    assert _ok(client_a.get("/rest/onlyA", params=BY_KEY))["source"] == {"name": "a"}
    assert _error(client_b.get("/rest/onlyA", params=BY_KEY))["code"] == 0
    assert _ok(client_b.get("/rest/onlyB", params={"f": "json"}))["source"] == {
        "name": "b"
    }
    assert _error(client_a.get("/rest/onlyB", params=BY_KEY))["code"] == 0


@pytest.mark.parametrize(
    "query",
    [
        f"apiKey={API_KEY}&apiKey=other",
        "u=anna&u=boris&p=secret",
        "u=anna&p=one&p=two",
        "u=anna&t=aaa&t=bbb",
        "u=anna&s=111&s=222",
    ],
)
def test_duplicate_conflicting_auth_params_return_43(
    client: TestClient, accounts: Accounts, query: str
) -> None:
    json_resp = client.get(f"/rest/ping?{query}&f=json")
    assert _error(json_resp)["code"] == 43

    xml_resp = client.get(f"/rest/ping?{query}")
    assert xml_resp.status_code == 200
    root = ElementTree.fromstring(xml_resp.content)
    assert root.attrib["status"] == "failed"
    [err] = root.findall(f"{NS}error")
    assert err.attrib["code"] == "43"
    assert accounts.password_calls == [] and accounts.key_calls == []

    # Same value repeated is not a conflict.
    same = client.get(f"/rest/ping?apiKey={API_KEY}&apiKey={API_KEY}&f=json")
    assert _ok(same)["status"] == "ok"


def test_duplicate_conflicting_auth_across_query_and_post_body(
    client: TestClient,
) -> None:
    resp = client.post(
        "/rest/ping",
        params={"u": "anna", "f": "json"},
        data={"u": "boris", "p": PASSWORD},
    )
    assert _error(resp)["code"] == 43


def test_duplicate_conflicting_auth_in_post_body_with_json_format_in_body(
    client: TestClient, accounts: Accounts
) -> None:
    resp = client.post(
        "/rest/ping",
        content="f=json&u=anna&u=boris&p=secret",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert _error(resp)["code"] == 43
    assert accounts.password_calls == [] and accounts.key_calls == []

    # Same conflict across query and body when f=json is only in the POST body.
    cross = client.post(
        "/rest/ping",
        params={"u": "anna"},
        data={"u": "boris", "p": PASSWORD, "f": "json"},
    )
    assert cross.status_code == 200
    assert cross.headers["content-type"].startswith("application/json")
    assert _error(cross)["code"] == 43

    # Default format remains XML when f is absent from both query and body.
    xml_resp = client.post(
        "/rest/ping",
        content="u=anna&u=boris&p=secret",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert xml_resp.status_code == 200
    root = ElementTree.fromstring(xml_resp.content)
    assert root.attrib["status"] == "failed"
    [err] = root.findall(f"{NS}error")
    assert err.attrib["code"] == "43"


def test_text_key_and_none_omission_in_xml_and_json(accounts: Accounts) -> None:
    _, reg, client = _make_app(accounts)

    async def get_genres(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        return {
            "genres": {
                "genre": [
                    {
                        "_text": "Rock",
                        "songCount": 10,
                        "albumCount": 2,
                        "missing": None,
                    },
                    {"_text": "Jazz", "songCount": 0, "albumCount": None},
                    None,
                ],
                "emptyAttr": None,
            }
        }

    reg.register("getGenres", get_genres)

    json_body = _ok(client.get("/rest/getGenres", params=BY_KEY))
    assert json_body["genres"] == {
        "genre": [
            {"value": "Rock", "songCount": 10, "albumCount": 2},
            {"value": "Jazz", "songCount": 0},
        ]
    }

    xml_params = {k: v for k, v in BY_KEY.items() if k != "f"}
    xml_resp = client.get("/rest/getGenres", params=xml_params)
    assert xml_resp.status_code == 200
    assert "None" not in xml_resp.text
    root = ElementTree.fromstring(xml_resp.content)
    [genres_el] = root.findall(f"{NS}genres")
    assert "emptyAttr" not in genres_el.attrib
    genre_els = genres_el.findall(f"{NS}genre")
    assert [(el.text, el.attrib) for el in genre_els] == [
        ("Rock", {"songCount": "10", "albumCount": "2"}),
        ("Jazz", {"songCount": "0"}),
    ]


def test_multi_params_and_playback_and_binary_response(accounts: Accounts) -> None:
    app, reg, client = _make_app(accounts)
    sentinel_playback = object()
    app.state.subsonic_playback = sentinel_playback

    async def echo_multi(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        assert ctx.playback is sentinel_playback
        return {
            "echo": {
                "first": ctx.param("id"),
                "fallback": ctx.param("absent", "d"),
                "all": ctx.param_list("id"),
                "paramFirst": params.get("id"),
            }
        }

    async def stream(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> Response:
        return Response(content=b"\x00\x01\x02", media_type="audio/mpeg")

    reg.register("echoMulti", echo_multi)
    reg.register("stream", stream)

    body = _ok(
        client.get(
            "/rest/echoMulti",
            params=[("apiKey", API_KEY), ("f", "json"), ("id", "t1"), ("id", "t2")],
        )
    )
    assert body["echo"] == {
        "first": "t1",
        "fallback": "d",
        "all": ["t1", "t2"],
        "paramFirst": "t1",
    }

    binary = client.get("/rest/stream", params=BY_KEY)
    assert binary.status_code == 200
    assert binary.headers["content-type"] == "audio/mpeg"
    assert binary.content == b"\x00\x01\x02"


def test_error_codes_50_70_and_user_uuid(accounts: Accounts) -> None:
    assert ERRORS[50] == "User is not authorized for the given operation."
    assert ERRORS[70] == "The requested data was not found."

    _, reg, client = _make_app(accounts)
    valid_uid = "12345678-1234-5678-1234-567812345678"

    async def fail_50(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        raise SubsonicError(50)

    async def fail_70(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        raise SubsonicError(70, "Track missing")

    async def check_uuid(
        user: SubsonicUser | None, params: dict[str, str], ctx: SubsonicContext
    ) -> dict[str, Any]:
        mode = ctx.param("mode")
        if mode == "ok":
            parsed = ctx.user_uuid(SubsonicUser(id=valid_uid, username="anna"))
            assert isinstance(parsed, UUID) and str(parsed) == valid_uid
            return {"uid": {"value": str(parsed)}}
        if mode == "none":
            ctx.user_uuid(None)
        ctx.user_uuid(user)
        return {}

    reg.register("fail50", fail_50)
    reg.register("fail70", fail_70)
    reg.register("checkUuid", check_uuid)

    err50 = _error(client.get("/rest/fail50", params=BY_KEY))
    assert err50 == {"code": 50, "message": ERRORS[50]}

    err70 = _error(client.get("/rest/fail70", params=BY_KEY))
    assert err70 == {"code": 70, "message": "Track missing"}

    assert _ok(client.get("/rest/checkUuid", params={**BY_KEY, "mode": "ok"}))[
        "uid"
    ] == {"value": valid_uid}
    assert (
        _error(client.get("/rest/checkUuid", params={**BY_KEY, "mode": "none"}))["code"]
        == 50
    )
    assert (
        _error(client.get("/rest/checkUuid", params={**BY_KEY, "mode": "bad"}))["code"]
        == 50
    )

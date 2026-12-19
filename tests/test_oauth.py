from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.testclient import TestClient

from youtube_mcp import oauth
from youtube_mcp.oauth import SimpleOAuthProvider

from .conftest import BASE_URL, CODE_VERIFIER, REDIRECT_URI, pkce_challenge

CHALLENGE = pkce_challenge(CODE_VERIFIER)
MCP_ACCEPT = "application/json, text/event-stream"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _register_payload(name: str = "Claude test", redirect: str = REDIRECT_URI) -> dict:
    return {
        "client_name": name,
        "redirect_uris": [redirect],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


def _client_info(client_id: str, name: str = "c", redirect: str = REDIRECT_URI):
    return OAuthClientInformationFull(
        client_id=client_id,
        client_name=name,
        redirect_uris=[AnyUrl(redirect)],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
    )


def _params(state: str | None = "s", redirect: str = REDIRECT_URI) -> AuthorizationParams:
    return AuthorizationParams(
        state=state,
        scopes=None,
        code_challenge=CHALLENGE,
        redirect_uri=AnyUrl(redirect),
        redirect_uri_provided_explicitly=True,
        resource=None,
    )


def _session_from(location: str) -> str:
    return parse_qs(urlparse(location).query)["session"][0]


def _authorize_url(client_id: str, state: str = "s", redirect: str = REDIRECT_URI) -> dict:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": state,
    }


def _token_form(client_id: str, code: str, verifier: str = CODE_VERIFIER) -> dict:
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id,
        "code_verifier": verifier,
    }


def _parse_mcp_body(resp) -> dict:
    """Answer may be plain JSON or an SSE stream; return the JSON-RPC message."""
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        data_lines = [line[len("data:") :].strip() for line in resp.text.splitlines()]
        payloads = [line for line in data_lines if line.startswith("{")]
        assert payloads, resp.text
        return json.loads(payloads[-1])
    return resp.json()


async def _full_flow(provider: SimpleOAuthProvider, name: str = "c"):
    """Provider-level flow. Returns (client, OAuthToken)."""
    client = _client_info(f"id-{name}-{os.urandom(4).hex()}", name)
    await provider.register_client(client)
    url = await provider.authorize(client, _params())
    session = _session_from(url)
    pending = provider.get_pending(session)
    assert pending is not None
    code_url = provider.approve(session)
    assert code_url is not None
    code = parse_qs(urlparse(code_url).query)["code"][0]
    auth_code = await provider.load_authorization_code(client, code)
    assert auth_code is not None
    token = await provider.exchange_authorization_code(client, auth_code)
    return client, token


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def provider(tmp_path: Path) -> SimpleOAuthProvider:
    return SimpleOAuthProvider(BASE_URL + "/", tmp_path / "state" / "oauth.json")


@pytest.fixture
def fake_clock(monkeypatch):
    now = {"t": 1_900_000_000.0}
    monkeypatch.setattr(oauth.time, "time", lambda: now["t"])

    class Clock:
        def now(self) -> float:
            return now["t"]

        def advance(self, seconds: float) -> None:
            now["t"] += seconds

    return Clock()


# ---------------------------------------------------------------------------
# 1. Full HTTP flow on the real app
# ---------------------------------------------------------------------------


def test_full_http_flow_then_mcp_initialize_and_tools(live_client: TestClient):
    state = "a b&c=d"
    reg = live_client.post("/register", json=_register_payload("Claude flow"))
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    auth = live_client.get("/authorize", params=_authorize_url(client_id, state))
    assert auth.status_code == 302
    location = urlparse(auth.headers["location"])
    assert location.path == "/consent"
    session = _session_from(auth.headers["location"])

    page = live_client.get(f"/consent?session={session}")
    assert page.status_code == 200
    assert "Claude flow" in page.text
    assert "claude.example.com" in page.text
    assert 'method="post"' in page.text
    assert f'action="/consent?session={session}"' in page.text
    assert "<button" in page.text or 'type="submit"' in page.text

    consent = live_client.post(f"/consent?session={session}")
    assert consent.status_code == 302
    back = urlparse(consent.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT_URI
    query = parse_qs(back.query)
    assert query["state"] == [state]
    code = query["code"][0]

    tok = live_client.post("/token", data=_token_form(client_id, code))
    assert tok.status_code == 200, tok.text
    body = tok.json()
    assert body["token_type"].lower() == "bearer"
    assert body["expires_in"] == oauth.ACCESS_TOKEN_TTL
    assert body["refresh_token"]

    headers = {
        "Authorization": f"Bearer {body['access_token']}",
        "Accept": MCP_ACCEPT,
        "Content-Type": "application/json",
    }
    init = live_client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
    )
    assert init.status_code == 200, init.text
    init_msg = _parse_mcp_body(init)
    assert "result" in init_msg
    assert init_msg["result"]["serverInfo"]["name"] == "youtube-transcript-custom"

    listed = live_client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert listed.status_code == 200, listed.text
    names = {t["name"] for t in _parse_mcp_body(listed)["result"]["tools"]}
    assert {"get_transcript", "get_metadata"} <= names


def test_consent_get_does_not_consume_session(live_client: TestClient):
    reg = live_client.post("/register", json=_register_payload("Twice"))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])
    assert live_client.get(f"/consent?session={session}").status_code == 200
    assert live_client.get(f"/consent?session={session}").status_code == 200
    assert live_client.post(f"/consent?session={session}").status_code == 302


def test_consent_session_is_single_use_over_http(live_client: TestClient):
    reg = live_client.post("/register", json=_register_payload("Single"))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])
    assert live_client.post(f"/consent?session={session}").status_code == 302
    second = live_client.post(f"/consent?session={session}")
    assert second.status_code == 400
    assert "Invalid or expired session" in second.text


def test_unknown_consent_session_is_400(live_client: TestClient):
    assert live_client.get("/consent?session=nope").status_code == 400
    resp = live_client.post("/consent?session=nope")
    assert resp.status_code == 400
    assert "Invalid or expired session" in resp.text


# ---------------------------------------------------------------------------
# 2. Unauthenticated access and discovery metadata
# ---------------------------------------------------------------------------


def test_mcp_without_token_is_401_with_resource_metadata(live_client: TestClient):
    resp = live_client.post(
        "/mcp",
        headers={"Accept": MCP_ACCEPT, "Content-Type": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert "resource_metadata" in challenge
    metadata_url = challenge.split("resource_metadata=")[1].split(",")[0].strip().strip('"')
    assert metadata_url.endswith("/.well-known/oauth-protected-resource/mcp")

    meta = live_client.get(urlparse(metadata_url).path)
    assert meta.status_code == 200
    assert meta.json()["resource"] == f"{BASE_URL}/mcp"


def test_mcp_with_bogus_token_is_401(live_client: TestClient):
    resp = live_client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer not-a-real-token",
            "Accept": MCP_ACCEPT,
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp.status_code == 401
    assert "resource_metadata" in resp.headers["www-authenticate"]


def test_protected_resource_metadata_names_mcp_resource(live_client: TestClient):
    resp = live_client.get("/.well-known/oauth-protected-resource/mcp")
    assert resp.status_code == 200
    assert resp.json()["resource"] == f"{BASE_URL}/mcp"


def test_authorization_server_metadata_advertises_registration_and_s256(live_client: TestClient):
    resp = live_client.get("/.well-known/oauth-authorization-server")
    assert resp.status_code == 200
    meta = resp.json()
    assert meta["registration_endpoint"].startswith(BASE_URL)
    assert "S256" in meta["code_challenge_methods_supported"]


# ---------------------------------------------------------------------------
# 3. PKCE, code lifecycle, consent lifecycle (provider level and HTTP)
# ---------------------------------------------------------------------------


def test_wrong_pkce_verifier_is_refused(live_client: TestClient):
    reg = live_client.post("/register", json=_register_payload("pkce"))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])
    consent = live_client.post(f"/consent?session={session}")
    code = parse_qs(urlparse(consent.headers["location"]).query)["code"][0]
    resp = live_client.post("/token", data=_token_form(client_id, code, verifier="w" * 64))
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_authorization_code_is_not_reusable(live_client: TestClient):
    reg = live_client.post("/register", json=_register_payload("reuse"))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])
    consent = live_client.post(f"/consent?session={session}")
    code = parse_qs(urlparse(consent.headers["location"]).query)["code"][0]
    first = live_client.post("/token", data=_token_form(client_id, code))
    assert first.status_code == 200
    second = live_client.post("/token", data=_token_form(client_id, code))
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_grant"


@pytest.mark.anyio
async def test_code_expires_after_code_ttl(provider: SimpleOAuthProvider, fake_clock):
    client = _client_info("expiring")
    await provider.register_client(client)
    session = _session_from(await provider.authorize(client, _params()))
    code = parse_qs(urlparse(provider.approve(session)).query)["code"][0]
    loaded = await provider.load_authorization_code(client, code)
    assert loaded is not None
    assert loaded.expires_at == pytest.approx(fake_clock.now() + oauth.CODE_TTL)

    fake_clock.advance(oauth.CODE_TTL + 1)
    later = await provider.load_authorization_code(client, code)
    # Either dropped, or carried with an expiry already in the past (the SDK token
    # handler then refuses it). Both leave the code unusable.
    assert later is None or later.expires_at < fake_clock.now()


@pytest.mark.anyio
async def test_code_never_works_for_another_client(provider: SimpleOAuthProvider):
    a = _client_info("client-a", "a")
    b = _client_info("client-b", "b")
    await provider.register_client(a)
    await provider.register_client(b)
    session = _session_from(await provider.authorize(a, _params()))
    code = parse_qs(urlparse(provider.approve(session)).query)["code"][0]
    assert await provider.load_authorization_code(b, code) is None
    assert await provider.load_authorization_code(a, code) is not None


@pytest.mark.anyio
async def test_consent_session_single_use_at_provider_level(provider: SimpleOAuthProvider):
    client = _client_info("single")
    await provider.register_client(client)
    session = _session_from(await provider.authorize(client, _params()))
    assert provider.approve(session) is not None
    assert provider.approve(session) is None


@pytest.mark.anyio
async def test_unknown_session_has_no_pending_entry(provider: SimpleOAuthProvider):
    assert provider.get_pending("does-not-exist") is None
    assert provider.approve("does-not-exist") is None


@pytest.mark.anyio
async def test_pending_consent_expires_after_pending_ttl(provider: SimpleOAuthProvider, fake_clock):
    client = _client_info("pending")
    await provider.register_client(client)
    session = _session_from(await provider.authorize(client, _params()))
    assert provider.get_pending(session) is not None
    fake_clock.advance(oauth.PENDING_TTL + 1)
    assert provider.get_pending(session) is None
    assert provider.approve(session) is None


@pytest.mark.anyio
async def test_redirect_carries_exact_state(provider: SimpleOAuthProvider):
    client = _client_info("state")
    await provider.register_client(client)
    session = _session_from(await provider.authorize(client, _params(state="a b&c=d")))
    url = provider.approve(session)
    assert parse_qs(urlparse(url).query)["state"] == ["a b&c=d"]


# ---------------------------------------------------------------------------
# 4. Refresh tokens and lifetimes
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_refresh_returns_same_refresh_token(provider: SimpleOAuthProvider):
    client, token = await _full_flow(provider, "refresh")
    rt = await provider.load_refresh_token(client, token.refresh_token)
    assert rt is not None
    refreshed = await provider.exchange_refresh_token(client, rt, [])
    assert refreshed.refresh_token == token.refresh_token
    assert refreshed.access_token != token.access_token
    assert refreshed.expires_in == oauth.ACCESS_TOKEN_TTL
    access = await provider.load_access_token(refreshed.access_token)
    assert access is not None and access.client_id == client.client_id


@pytest.mark.anyio
async def test_refresh_survives_provider_restart(tmp_path: Path):
    state_path = tmp_path / "oauth.json"
    first = SimpleOAuthProvider(BASE_URL, state_path)
    client, token = await _full_flow(first, "restart")

    second = SimpleOAuthProvider(BASE_URL, state_path)
    stored = await second.get_client(client.client_id)
    assert stored is not None
    rt = await second.load_refresh_token(stored, token.refresh_token)
    assert rt is not None
    refreshed = await second.exchange_refresh_token(stored, rt, [])
    assert refreshed.refresh_token == token.refresh_token


@pytest.mark.anyio
async def test_access_token_expires_after_access_ttl(provider: SimpleOAuthProvider, fake_clock):
    client, token = await _full_flow(provider, "access-ttl")
    assert await provider.load_access_token(token.access_token) is not None
    fake_clock.advance(oauth.ACCESS_TOKEN_TTL + 1)
    assert await provider.load_access_token(token.access_token) is None


@pytest.mark.anyio
async def test_refresh_token_expires_after_refresh_ttl_without_use(
    provider: SimpleOAuthProvider, fake_clock
):
    client, token = await _full_flow(provider, "refresh-ttl")
    fake_clock.advance(oauth.REFRESH_TOKEN_TTL + 1)
    assert await provider.load_refresh_token(client, token.refresh_token) is None


@pytest.mark.anyio
async def test_refresh_use_extends_refresh_token_lifetime(
    provider: SimpleOAuthProvider, fake_clock
):
    client, token = await _full_flow(provider, "refresh-extend")
    fake_clock.advance(oauth.REFRESH_TOKEN_TTL - 100)
    rt = await provider.load_refresh_token(client, token.refresh_token)
    assert rt is not None
    await provider.exchange_refresh_token(client, rt, [])
    # Past the original expiry, but within a fresh REFRESH_TOKEN_TTL from the use.
    fake_clock.advance(200)
    assert await provider.load_refresh_token(client, token.refresh_token) is not None


@pytest.mark.anyio
async def test_refresh_token_is_bound_to_its_client(provider: SimpleOAuthProvider):
    client, token = await _full_flow(provider, "owner")
    other = _client_info("someone-else", "other")
    await provider.register_client(other)
    assert await provider.load_refresh_token(other, token.refresh_token) is None


@pytest.mark.anyio
async def test_revoke_access_token(provider: SimpleOAuthProvider):
    client, token = await _full_flow(provider, "revoke")
    access = await provider.load_access_token(token.access_token)
    assert access is not None
    await provider.revoke_token(access)
    assert await provider.load_access_token(token.access_token) is None


# ---------------------------------------------------------------------------
# 5. State file
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_state_file_never_holds_raw_refresh_token(tmp_path: Path):
    state_path = tmp_path / "oauth.json"
    provider = SimpleOAuthProvider(BASE_URL, state_path)
    _, token = await _full_flow(provider, "hashed")
    text = state_path.read_text(encoding="utf-8")
    assert token.refresh_token not in text
    assert hashlib.sha256(token.refresh_token.encode()).hexdigest() in text


@pytest.mark.anyio
async def test_state_file_mode_is_0600(tmp_path: Path):
    state_path = tmp_path / "oauth.json"
    provider = SimpleOAuthProvider(BASE_URL, state_path)
    await provider.register_client(_client_info("mode"))
    assert stat.S_IMODE(os.stat(state_path).st_mode) == 0o600


def test_corrupt_state_file_gives_empty_provider(tmp_path: Path):
    state_path = tmp_path / "oauth.json"
    state_path.write_text("{this is not json", encoding="utf-8")
    provider = SimpleOAuthProvider(BASE_URL, state_path)  # must not raise
    assert provider is not None


@pytest.mark.anyio
async def test_corrupt_state_file_leaves_provider_usable(tmp_path: Path):
    state_path = tmp_path / "oauth.json"
    state_path.write_text("\x00\xff garbage", encoding="utf-8")
    provider = SimpleOAuthProvider(BASE_URL, state_path)
    assert await provider.get_client("anything") is None
    await provider.register_client(_client_info("after-corrupt"))
    assert await provider.get_client("after-corrupt") is not None


# ---------------------------------------------------------------------------
# 6. Consent page: escaping and headers
# ---------------------------------------------------------------------------


def test_consent_page_escapes_client_name(live_client: TestClient):
    payload = "<script>alert(1)</script>"
    reg = live_client.post("/register", json=_register_payload(payload))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])
    page = live_client.get(f"/consent?session={session}")
    assert page.status_code == 200
    assert payload not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text


def test_consent_headers(live_client: TestClient):
    reg = live_client.post("/register", json=_register_payload("headers"))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])

    responses = [
        live_client.get(f"/consent?session={session}"),
        live_client.get("/consent?session=unknown"),
        live_client.post(f"/consent?session={session}"),
    ]
    for resp in responses:
        assert resp.headers.get("x-frame-options") == "DENY"
        for name, value in resp.headers.items():
            if name.lower() == "content-security-policy":
                assert "form-action" not in value.lower()


def test_consent_page_sends_no_store(live_client: TestClient):
    reg = live_client.post("/register", json=_register_payload("nostore"))
    client_id = reg.json()["client_id"]
    auth = live_client.get("/authorize", params=_authorize_url(client_id))
    session = _session_from(auth.headers["location"])
    resp = live_client.get(f"/consent?session={session}")
    assert resp.headers.get("cache-control") == "no-store"


# ---------------------------------------------------------------------------
# 7. Client eviction
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_max_clients_eviction_keeps_clients_with_live_refresh_token(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(oauth, "MAX_CLIENTS", 3)
    provider = SimpleOAuthProvider(BASE_URL, tmp_path / "oauth.json")

    keeper, _ = await _full_flow(provider, "keeper")
    for name in ("b", "c", "d", "e"):
        await provider.register_client(_client_info(f"filler-{name}", name))

    assert await provider.get_client(keeper.client_id) is not None
    assert await provider.get_client("filler-b") is None
    assert await provider.get_client("filler-c") is None
    assert await provider.get_client("filler-d") is not None
    assert await provider.get_client("filler-e") is not None

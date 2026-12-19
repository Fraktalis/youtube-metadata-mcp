from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Must run before anything imports youtube_mcp.server: the module builds its OAuth
# provider and reads MCP_BASE_URL at import time. Assigned (not setdefault) so that a
# developer's shell environment can never make the tests write into the repo or
# point the OAuth metadata at a real host.
BASE_URL = "https://yt.example.org"
_STATE_DIR = tempfile.mkdtemp(prefix="yt-oauth-tests-")
atexit.register(shutil.rmtree, _STATE_DIR, ignore_errors=True)
os.environ["OAUTH_STATE_PATH"] = str(Path(_STATE_DIR) / "oauth.json")
os.environ["MCP_BASE_URL"] = BASE_URL
os.environ.pop("ALLOWED_HOSTS", None)
os.environ.pop("ALLOWED_ORIGINS", None)

import pytest  # noqa: E402

FIXTURES_DIR = Path(__file__).parent / "fixtures"

REDIRECT_URI = "https://claude.example.com/callback"
CODE_VERIFIER = "v" * 64


def pkce_challenge(verifier: str) -> str:
    import base64
    import hashlib

    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


@pytest.fixture
def rolling_fixture_vtt() -> str:
    return (FIXTURES_DIR / "rolling_autosub_excerpt.fr.vtt").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def live_client() -> Iterator:
    """One lifespan for the real app: the Streamable HTTP session manager can only run once."""
    from starlette.testclient import TestClient

    from youtube_mcp.server import app

    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
        yield client


@pytest.fixture(scope="session")
def mcp_token(live_client) -> str:
    """A bearer token obtained through the real OAuth flow on the live app."""
    reg = live_client.post(
        "/register",
        json={
            "client_name": "conftest-client",
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    auth = live_client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": pkce_challenge(CODE_VERIFIER),
            "code_challenge_method": "S256",
            "state": "conftest-state",
        },
    )
    assert auth.status_code == 302, auth.text
    session = parse_qs(urlparse(auth.headers["location"]).query)["session"][0]

    consent = live_client.post(f"/consent?session={session}")
    assert consent.status_code == 302, consent.text
    code = parse_qs(urlparse(consent.headers["location"]).query)["code"][0]

    tok = live_client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": CODE_VERIFIER,
        },
    )
    assert tok.status_code == 200, tok.text
    return tok.json()["access_token"]

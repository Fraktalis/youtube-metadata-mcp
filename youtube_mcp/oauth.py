"""OAuth provider for the MCP endpoint: dynamic client registration, PKCE, one-click consent.

Single-user server: the consent page asks the owner to press Authorize once per client.
Refresh tokens and registered clients survive restarts (JSON state file); access tokens
and pending consents live in memory only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
from contextlib import suppress
from html import escape
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

log = logging.getLogger(__name__)

ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 90 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600
MAX_PENDING = 200
MAX_CLIENTS = 200

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

_CONSENT_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Authorize {name}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, sans-serif; max-width: 420px; margin: 4rem auto;
         padding: 0 1rem; text-align: center; }}
  button {{ padding: .6rem 2rem; font-size: 1rem; cursor: pointer; }}
</style></head>
<body>
  <h2>Authorize <strong>{name}</strong>?</h2>
  <p>This app is requesting access to <strong>youtube-transcript-mcp</strong>
     at <strong>{host}</strong>.</p>
  <form method="post" action="/consent?session={session}">
    <button type="submit">Authorize</button>
  </form>
</body></html>
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SimpleOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    def __init__(self, base_url: str, state_path: Path) -> None:
        self.base_url = base_url.rstrip("/")
        self.state_path = state_path
        self._clients: dict[str, OAuthClientInformationFull] = {}
        # sha256(refresh token) -> {"client_id", "scopes", "expires_at"}
        self._refresh_tokens: dict[str, dict] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        # session_id -> (client, params, expires_at)
        self._pending: dict[str, tuple[OAuthClientInformationFull, AuthorizationParams, float]] = {}
        # code -> (client_id, params, expires_at)
        self._codes: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self._load()

    # --- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text())
            clients = {
                cid: OAuthClientInformationFull.model_validate(c)
                for cid, c in data.get("clients", {}).items()
            }
            refresh_tokens = data.get("refresh_tokens", {})
        except Exception:
            log.exception("Corrupt OAuth state file %s, starting empty", self.state_path)
            return
        self._clients = clients
        self._refresh_tokens = refresh_tokens

    def _save(self) -> None:
        now = time.time()
        self._refresh_tokens = {
            k: v for k, v in self._refresh_tokens.items() if v["expires_at"] >= now
        }
        data = {
            "clients": {cid: c.model_dump(mode="json") for cid, c in self._clients.items()},
            "refresh_tokens": self._refresh_tokens,
        }
        tmp = None
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            # mkstemp creates the file with mode 0600, so the state is never world-readable.
            fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, prefix=".oauth-", suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self.state_path)
        except OSError:
            log.exception("Could not save OAuth state to %s", self.state_path)
            if tmp is not None:
                with suppress(OSError):
                    os.unlink(tmp)

    # --- clients -----------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._clients[client_info.client_id] = client_info
        if len(self._clients) > MAX_CLIENTS:
            now = time.time()
            busy = {
                rt["client_id"] for rt in self._refresh_tokens.values() if rt["expires_at"] > now
            } | {client.client_id for client, _, _ in self._pending.values()}
            # Dicts keep insertion order, so iterating yields the oldest clients first.
            for cid in list(self._clients):
                if len(self._clients) <= MAX_CLIENTS:
                    break
                if cid != client_info.client_id and cid not in busy:
                    del self._clients[cid]
        self._save()

    # --- consent -----------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
        self._codes = {k: v for k, v in self._codes.items() if v[2] > now}
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]
        session_id = secrets.token_urlsafe(32)
        self._pending[session_id] = (client, params, now + PENDING_TTL)
        return f"{self.base_url}/consent?session={session_id}"

    def get_pending(
        self, session_id: str
    ) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        entry = self._pending.get(session_id)
        if entry is None or entry[2] <= time.time():
            self._pending.pop(session_id, None)
            return None
        return entry[0], entry[1]

    def approve(self, session_id: str) -> str | None:
        """Consume a pending consent and return the client's redirect URL with a code."""
        entry = self.get_pending(session_id)
        self._pending.pop(session_id, None)
        if entry is None:
            return None
        client, params = entry
        code = secrets.token_urlsafe(32)
        self._codes[code] = (client.client_id, params, time.time() + CODE_TTL)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # --- authorization codes and tokens ------------------------------------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        entry = self._codes.get(authorization_code)
        if entry is None or entry[0] != client.client_id:
            return None
        client_id, params, expires_at = entry
        return AuthorizationCode(
            code=authorization_code,
            client_id=client_id,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            expires_at=expires_at,
            scopes=params.scopes or [],
            code_challenge=params.code_challenge,
            resource=params.resource,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Authorization code already used or unknown")
        access_token = self._issue_access_token(client.client_id, authorization_code.scopes)
        refresh_token = secrets.token_urlsafe(32)
        self._refresh_tokens[_hash(refresh_token)] = {
            "client_id": client.client_id,
            "scopes": authorization_code.scopes,
            "expires_at": int(time.time()) + REFRESH_TOKEN_TTL,
        }
        self._save()
        return self._oauth_token(access_token, refresh_token, authorization_code.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        access = self._access_tokens.get(token)
        if access is None:
            return None
        if access.expires_at is not None and access.expires_at < time.time():
            del self._access_tokens[token]
            return None
        return access

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        record = self._refresh_tokens.get(_hash(refresh_token))
        if record is None or record["client_id"] != client.client_id:
            return None
        if record["expires_at"] < time.time():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=record["client_id"],
            scopes=record["scopes"],
            expires_at=record["expires_at"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        # No rotation: a lost response must not force a new consent.
        granted = scopes or refresh_token.scopes
        access_token = self._issue_access_token(client.client_id, granted)
        self._refresh_tokens[_hash(refresh_token.token)]["expires_at"] = (
            int(time.time()) + REFRESH_TOKEN_TTL
        )
        self._save()
        return self._oauth_token(access_token, refresh_token.token, granted)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, AccessToken):
            self._access_tokens.pop(token.token, None)
        elif self._refresh_tokens.pop(_hash(token.token), None) is not None:
            self._save()

    def _issue_access_token(self, client_id: str, scopes: list[str]) -> str:
        now = time.time()
        self._access_tokens = {
            k: v for k, v in self._access_tokens.items() if (v.expires_at or 0) >= now
        }
        token = secrets.token_urlsafe(32)
        self._access_tokens[token] = AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time()) + ACCESS_TOKEN_TTL,
        )
        return token

    @staticmethod
    def _oauth_token(access_token: str, refresh_token: str, scopes: list[str]) -> OAuthToken:
        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes) or None,
            refresh_token=refresh_token,
        )


def _with_security_headers(response: Response) -> Response:
    response.headers.update(_SECURITY_HEADERS)
    return response


async def consent_response(request: Request, provider: SimpleOAuthProvider) -> Response:
    """GET shows the Authorize page; POST approves the session and redirects back to the client.

    No CSP form-action here: browsers would apply it to the redirect and block the return.
    """
    session_id = request.query_params.get("session", "")
    invalid = PlainTextResponse("Invalid or expired session", status_code=400)

    if request.method == "POST":
        redirect = provider.approve(session_id)
        if redirect is None:
            return _with_security_headers(invalid)
        return _with_security_headers(RedirectResponse(url=redirect, status_code=302))

    pending = provider.get_pending(session_id)
    if pending is None:
        return _with_security_headers(invalid)
    client, params = pending
    page = _CONSENT_PAGE.format(
        name=escape(client.client_name or client.client_id),
        host=escape(urlparse(str(params.redirect_uri)).netloc),
        session=escape(session_id),
    )
    return _with_security_headers(HTMLResponse(page))

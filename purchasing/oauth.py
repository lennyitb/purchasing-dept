"""Sign-in for Claude: a small OAuth server in front of the MCP tools.

Claude registers itself, sends Lenny to /connect to approve it (behind the
app's normal password page), and gets an access token for an hour plus a
refresh token. Only Claude's own callback addresses can register. Everything
secret is stored as a hash, and changing the password ends every sign-in.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Callable
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken,
    RegistrationError, TokenError, construct_redirect_uri,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken

from . import db

SCOPE = "bom"
REQUEST_SECONDS = 600
CODE_SECONDS = 300
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 90 * 86400
# A refresh token still works this long after it was used, in case the reply got lost.
REUSE_SECONDS = 60
CALLBACKS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")
LOOPBACK = ("localhost", "127.0.0.1")


def _loopback(uri) -> tuple[str, str] | None:
    """(host, path) of a callback on the user's own machine, else None."""
    u = urlsplit(str(uri))
    return (u.hostname, u.path) if u.scheme == "http" and u.hostname in LOOPBACK else None


class Client(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri):
        # Claude Code listens on whichever port is free (RFC 8252, section 7.3).
        if redirect_uri is not None and _loopback(redirect_uri):
            if _loopback(redirect_uri) in {_loopback(u) for u in self.redirect_uris or ()}:
                return redirect_uri
            raise InvalidRedirectUriError("redirect_uri isn't registered for this client")
        return super().validate_redirect_uri(redirect_uri)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Provider:
    """password_key: a value that changes when the app's password does."""

    def __init__(self, db_path: str, public_url: str, password_key: Callable[[], str]):
        self.db_path = db_path
        self.public_url = public_url
        self.resource = public_url + "/mcp"
        self.password_key = password_key

    # ------------------------------------------------------------ storage

    def _put(self, conn, kind: str, client_id: str, data: dict, seconds: int) -> str:
        token = secrets.token_urlsafe(32)
        with conn:
            conn.execute("DELETE FROM oauth_grants WHERE expires_at < ?", (int(time.time()),))
            conn.execute(
                "INSERT INTO oauth_grants (hash, kind, client_id, data, password, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (_hash(token), kind, client_id, json.dumps(data), _hash(self.password_key()),
                 int(time.time()) + seconds))
        return token

    def _find(self, conn, kind: str, token: str) -> dict | None:
        r = conn.execute(
            "SELECT * FROM oauth_grants WHERE hash = ? AND kind = ? AND expires_at >= ? AND password = ?",
            (_hash(token), kind, int(time.time()), _hash(self.password_key()))).fetchone()
        return {**json.loads(r["data"]), "client_id": r["client_id"], "expires_at": r["expires_at"]} if r else None

    def _take(self, conn, kind: str, token: str) -> dict | None:
        """Find a one-time grant and use it up."""
        found = self._find(conn, kind, token)
        with conn:
            used = conn.execute("DELETE FROM oauth_grants WHERE hash = ? AND kind = ?", (_hash(token), kind)).rowcount
        return found if used else None

    def _tokens(self, conn, client_id: str, scopes: list[str]) -> OAuthToken:
        data = {"scopes": scopes, "resource": self.resource}
        return OAuthToken(
            access_token=self._put(conn, "access", client_id, data, ACCESS_SECONDS), expires_in=ACCESS_SECONDS,
            refresh_token=self._put(conn, "refresh", client_id, data, REFRESH_SECONDS), scope=" ".join(scopes))

    # ------------------------------------------------------------ clients

    async def get_client(self, client_id: str) -> Client | None:
        conn = db.session(self.db_path)
        try:
            r = conn.execute("SELECT info FROM oauth_clients WHERE id = ?", (client_id,)).fetchone()
            return Client.model_validate_json(r["info"]) if r else None
        finally:
            conn.close()

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or ():
            if str(uri) not in CALLBACKS and not _loopback(uri):
                raise RegistrationError("invalid_redirect_uri", "Only Claude can connect to this server.")
        conn = db.session(self.db_path)
        try:
            with conn:
                # Anyone can register, so forget the ones nobody signed in with.
                conn.execute("""DELETE FROM oauth_clients WHERE created_at < datetime('now', '-1 day')
                                 AND id NOT IN (SELECT client_id FROM oauth_grants)""")
                conn.execute("INSERT INTO oauth_clients (id, info) VALUES (?, ?)",
                             (client_info.client_id, client_info.model_dump_json()))
        finally:
            conn.close()

    # ------------------------------------------------------------ approval

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and params.resource != self.resource:
            raise AuthorizeError("invalid_target", f"This server is {self.resource}")
        conn = db.session(self.db_path)
        try:
            token = self._put(conn, "request", client.client_id, {
                "client_name": client.client_name or "", "params": params.model_dump(mode="json")}, REQUEST_SECONDS)
        finally:
            conn.close()
        return f"{self.public_url}/connect?request={token}"

    def pending(self, conn, token: str) -> dict | None:
        """What the approval page shows."""
        r = self._find(conn, "request", token)
        return r and {"name": r["client_name"], "host": urlsplit(r["params"]["redirect_uri"]).hostname}

    def decide(self, conn, token: str, allow: bool) -> str | None:
        """Finish an approval. Returns where to send the browser, None if it expired."""
        r = self._take(conn, "request", token)
        if not r:
            return None
        p = r["params"]
        if not allow:
            return construct_redirect_uri(p["redirect_uri"], error="access_denied", state=p["state"])
        code = self._put(conn, "code", r["client_id"], {
            "scopes": p["scopes"] or [SCOPE], "code_challenge": p["code_challenge"],
            "redirect_uri": p["redirect_uri"],
            "redirect_uri_provided_explicitly": p["redirect_uri_provided_explicitly"]}, CODE_SECONDS)
        return construct_redirect_uri(p["redirect_uri"], code=code, state=p["state"])

    # ------------------------------------------------------------ tokens

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        conn = db.session(self.db_path)
        try:
            r = self._find(conn, "code", authorization_code)
            return AuthorizationCode(code=authorization_code, resource=self.resource, **r) if r else None
        finally:
            conn.close()

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        conn = db.session(self.db_path)
        try:
            if not self._take(conn, "code", authorization_code.code):
                raise TokenError("invalid_grant", "authorization code was already used")
            return self._tokens(conn, client.client_id, authorization_code.scopes)
        finally:
            conn.close()

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        conn = db.session(self.db_path)
        try:
            r = self._find(conn, "refresh", refresh_token)
            return RefreshToken(token=refresh_token, **r) if r else None
        finally:
            conn.close()

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        conn = db.session(self.db_path)
        try:
            with conn:
                conn.execute("UPDATE oauth_grants SET expires_at = MIN(expires_at, ?) WHERE hash = ?",
                             (int(time.time()) + REUSE_SECONDS, _hash(refresh_token.token)))
            return self._tokens(conn, client.client_id, scopes)
        finally:
            conn.close()

    async def load_access_token(self, token: str) -> AccessToken | None:
        conn = db.session(self.db_path)
        try:
            r = self._find(conn, "access", token)
            return AccessToken(token=token, **r) if r else None
        finally:
            conn.close()

    async def revoke_token(self, token) -> None:
        conn = db.session(self.db_path)
        try:
            with conn:
                conn.execute("DELETE FROM oauth_grants WHERE client_id = ? AND kind IN ('access', 'refresh')",
                             (token.client_id,))
        finally:
            conn.close()

    def connections(self, conn) -> int:
        """How many sign-ins still work."""
        return conn.execute(
            "SELECT COUNT(DISTINCT client_id) FROM oauth_grants WHERE kind = 'refresh' AND expires_at >= ? AND password = ?",
            (int(time.time()), _hash(self.password_key()))).fetchone()[0]

    def disconnect_all(self, conn) -> None:
        with conn:
            conn.execute("DELETE FROM oauth_clients")

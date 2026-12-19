"""Login: one password (any user name), kept in a signed session cookie.

The sign-in page is a normal form so password managers save it. Scripts and
Claude can send the password as HTTP basic auth instead.

The password comes from PD_PASSWORD, or is set once on /setup and stored as a
salted PBKDF2 hash in the database. Until it is set, the app serves only
/setup, which needs the one-time setup token the app prints at startup, so
nobody who merely finds the site can claim it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

ITERATIONS = 600_000


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


_verified: set[tuple[str, str]] = set()


def check_password(password: str, stored: str) -> bool:
    """Check against the stored hash. A match is remembered in memory (as a
    fast hash) so each request doesn't pay for the slow PBKDF2 again."""
    key = (stored, hashlib.sha256(password.encode()).hexdigest())
    if key in _verified:
        return True
    if _slow_check(password, stored):
        _verified.add(key)
        return True
    return False


def _slow_check(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(got.hex(), digest)
    except (ValueError, TypeError):
        return False


def basic_password(header: str) -> str | None:
    if not header.lower().startswith("basic "):
        return None
    try:
        return base64.b64decode(header[6:]).decode().partition(":")[2]
    except Exception:
        return None


def get_setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(conn, key: str, value: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def delete_setting(conn, key: str) -> None:
    with conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))


def hash_fast(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _sign(secret: str, key: str, expires: int) -> str:
    msg = f"{expires}|{key}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def make_session(secret: str, key: str, days: int) -> str:
    expires = int(time.time()) + days * 86400
    return f"{expires}.{_sign(secret, key, expires)}"


def check_session(cookie: str, secret: str, key: str) -> bool:
    if not cookie or not key:
        return False
    expires, _, sig = cookie.partition(".")
    try:
        exp = int(expires)
    except ValueError:
        return False
    return exp > time.time() and hmac.compare_digest(sig, _sign(secret, key, exp))

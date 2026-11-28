"""Dashboard login: one password, stored as an scrypt hash, and in-memory sessions.

Cloudflare Access is the outer gate (only your email gets to the page at all).
This is the inner gate in front of anything that sends commands.

    quadctl set-password          # on the Pi, once

Sessions live in memory, so restarting the service signs everyone out.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

DEFAULT_PASSWORD_FILE = Path("~/.config/quad_controller/dashboard_password")
MIN_PASSWORD_LENGTH = 8

# scrypt cost: about 50 ms and 16 MB on a Pi 5.
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.strip().split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), digest)


def save_password(path: Path | str, password: str) -> Path:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"use at least {MIN_PASSWORD_LENGTH} characters")
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(hash_password(password) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


class Auth:
    """Checks the password and keeps track of signed-in browsers."""

    COOKIE = "qc_session"

    def __init__(
        self,
        password_file: Path | str = DEFAULT_PASSWORD_FILE,
        *,
        session_s: float = 12 * 3600,
        max_failures: int = 5,
        lockout_s: float = 60.0,
        clock=time.monotonic,
    ) -> None:
        self.password_file = Path(password_file).expanduser()
        self.session_s = session_s
        self.max_failures = max_failures
        self.lockout_s = lockout_s
        self._clock = clock
        self._sessions: dict[str, float] = {}  # token -> expiry
        self._failures = 0
        self._locked_until = 0.0

    def password_set(self) -> bool:
        return self._stored() is not None

    def _stored(self) -> str | None:
        try:
            text = self.password_file.read_text().strip()
        except OSError:
            return None
        return text or None

    def locked_for(self) -> float:
        return max(0.0, self._locked_until - self._clock())

    def login(self, password: str) -> str | None:
        """A new session token, or None. Raises PermissionError while locked out."""
        if self.locked_for() > 0:
            raise PermissionError(f"too many wrong passwords; wait {self.locked_for():.0f} s")
        stored = self._stored()
        if stored is None or not verify_password(password, stored):
            self._failures += 1
            if self._failures >= self.max_failures:
                self._failures = 0
                self._locked_until = self._clock() + self.lockout_s
            return None
        self._failures = 0
        token = secrets.token_urlsafe(32)
        self._sessions[token] = self._clock() + self.session_s
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        expiry = self._sessions.get(token)
        if expiry is None:
            return False
        if expiry < self._clock():
            self._sessions.pop(token, None)
            return False
        return True

    def logout(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)

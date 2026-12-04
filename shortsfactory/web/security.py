"""Mot de passe, clé de session et limitation des tentatives de connexion."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from pathlib import Path

from ..config import Settings

ITERATIONS = 600_000
PREFIX = "pbkdf2_sha256"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    """Format `pbkdf2_sha256:itérations:sel:empreinte` (sans `$`, que .env et Docker Compose interpréteraient)."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{PREFIX}:{iterations}:{_b64(salt)}:{_b64(digest)}"


def verify_password(password: str, *, plain: str = "", hashed: str = "") -> bool:
    """L'empreinte (ADMIN_PASSWORD_HASH) a la priorité sur le mot de passe en clair (ADMIN_PASSWORD)."""
    if hashed:
        try:
            prefix, iterations, salt, digest = hashed.strip().split(":")
            if prefix != PREFIX:
                return False
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
            return hmac.compare_digest(candidate, _unb64(digest))
        except (ValueError, TypeError):
            return False
    if plain:
        return hmac.compare_digest(hashlib.sha256(password.encode()).digest(), hashlib.sha256(plain.encode()).digest())
    return False


def password_configured(s: Settings) -> bool:
    return bool(s.admin_password_hash or s.admin_password)


def load_secret(s: Settings) -> str:
    """Clé de signature des sessions : SECRET_KEY, sinon une clé générée une fois et gardée dans data/.secret."""
    if s.secret_key:
        return s.secret_key
    path = Path(s.data_dir) / ".secret"
    if path.is_file() and path.read_text().strip():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(48)
    path.write_text(key)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return key


class LoginThrottle:
    """Bloque les essais répétés : 5 échecs par adresse en 15 min, 40 échecs au total (anti-botnet)."""

    def __init__(self, per_key: int = 5, total: int = 40, window: float = 900.0):
        self.per_key, self.total, self.window = per_key, total, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        fails = [t for t in self._fails.get(key, []) if now - t < self.window]
        self._fails[key] = fails
        return fails

    def retry_after(self, key: str) -> int:
        """Secondes à attendre avant le prochain essai (0 = autorisé)."""
        now = time.time()
        with self._lock:
            for k, limit in ((key, self.per_key), ("*", self.total)):
                fails = self._recent(k, now)
                if len(fails) >= limit:
                    return int(self.window - (now - fails[-limit])) + 1
        return 0

    def failed(self, key: str) -> None:
        now = time.time()
        with self._lock:
            for k in (key, "*"):
                self._recent(k, now).append(now)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)

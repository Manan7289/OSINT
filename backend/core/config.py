"""backend/core/config.py - Configuration, CryptoVault, and TokenBucketRateLimiter.

M01: Security Vault, Rate Limiter, Circuit Breaker & OPSEC Guard.
"""

from __future__ import annotations

import base64
import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Dict, Tuple

from cryptography.fernet import Fernet, InvalidToken

# Base paths
BASE_DIR = Path(__file__).resolve().parent.parent.parent


def load_dotenv(path: Path) -> None:
    """Loads KEY=VALUE lines from a .env file. Variables already set in the shell win."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name.strip() and value:
            os.environ.setdefault(name.strip(), value)


def env_flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


if not env_flag("LOCALOSINT_SKIP_DOTENV"):
    load_dotenv(BASE_DIR / ".env")

DATA_DIR = Path(os.environ.get("LOCALOSINT_DATA_DIR", BASE_DIR / "data")).resolve()
FRONTEND_DIR = (BASE_DIR / "frontend").resolve()
DB_PATH = Path(os.environ.get("LOCALOSINT_DB_PATH", DATA_DIR / "localosint.db")).resolve()

# Network settings
HOST = os.environ.get("LOCALOSINT_HOST", "127.0.0.1")
PORT = int(os.environ.get("LOCALOSINT_PORT", "8000"))

# Extra Host header values to accept, comma separated (loopback names are always accepted)
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("LOCALOSINT_ALLOWED_HOSTS", "").split(",") if h.strip()]

# Hard switch that disables every outbound request
OFFLINE_MODE = env_flag("OFFLINE_MODE")

# Days of position history to keep in geo_tracks (0 keeps everything)
TRACK_RETENTION_DAYS = int(os.environ.get("LOCALOSINT_TRACK_RETENTION_DAYS", "0"))

# Ensure data directory exists
DATA_DIR.mkdir(parents=True, exist_ok=True)


class CryptoVault:
    """Fernet (AES-128-CBC + HMAC-SHA256) authenticated encryption for API keys."""

    def __init__(self, key_path: Path | None = None, explicit_key: str | None = None) -> None:
        self.key_path = key_path or (DATA_DIR / ".vault_key")
        self._key = self._load_or_create_key(explicit_key)
        self._fernet = Fernet(self._key)

    @staticmethod
    def _key_from_secret(secret: str) -> bytes:
        """Uses the secret directly if it is a valid Fernet key, otherwise derives one from it."""
        raw = secret.encode("utf-8")
        try:
            Fernet(raw)
            return raw
        except ValueError:
            return base64.urlsafe_b64encode(hashlib.sha256(raw).digest())

    def _load_or_create_key(self, explicit_key: str | None) -> bytes:
        secret = explicit_key or os.environ.get("LOCALOSINT_SECRET_KEY")
        if secret:
            return self._key_from_secret(secret)

        if self.key_path.exists():
            key_bytes = self.key_path.read_bytes().strip()
            try:
                Fernet(key_bytes)
            except ValueError:
                # Replacing the file would make every stored API key unrecoverable.
                raise RuntimeError(
                    f"Vault key file {self.key_path} is not a valid Fernet key. "
                    "Restore it from a backup, or delete it to start with an empty vault."
                ) from None
            return key_bytes

        new_key = Fernet.generate_key()
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        # Create with 0600 from the start so the key is never briefly world-readable.
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_key)
        return new_key

    def encrypt(self, plaintext: str) -> str:
        """Encrypts a plaintext string and returns a base64 Fernet token."""
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypts a Fernet token. Returns empty string on invalid/corrupted token."""
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except (InvalidToken, ValueError):
            return ""

    @staticmethod
    def mask_key(key: str) -> str:
        """Masks an API key for safe display (e.g. shod****3210)."""
        if not key:
            return ""
        if len(key) < 16:
            return "****"
        prefix = key[:4]
        suffix = key[-4:]
        return f"{prefix}****{suffix}"


class TokenBucketRateLimiter:
    """Thread-safe per-source Token Bucket Rate Limiter.
    
    Formula: T_new = min(C, T_old + dt * (RPM / 60))
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # connector_id -> (tokens: float, last_updated: float, capacity: float)
        self._buckets: Dict[str, Tuple[float, float, float]] = {}

    def acquire(self, connector_id: str, rpm: int = 30) -> Tuple[bool, float]:
        """Attempts to consume 1 token for connector_id.
        
        Returns:
            (allowed: bool, wait_seconds: float)
        """
        if rpm <= 0:
            return True, 0.0

        capacity = float(max(1, rpm))
        rate_per_sec = float(rpm) / 60.0
        now = time.monotonic()

        with self._lock:
            if connector_id not in self._buckets:
                # Initialize full bucket
                self._buckets[connector_id] = (capacity - 1.0, now, capacity)
                return True, 0.0

            tokens, last_time, _ = self._buckets[connector_id]
            dt = max(0.0, now - last_time)
            tokens = min(capacity, tokens + (dt * rate_per_sec))

            if tokens >= 1.0:
                tokens -= 1.0
                self._buckets[connector_id] = (tokens, now, capacity)
                return True, 0.0
            else:
                needed = 1.0 - tokens
                wait_seconds = needed / rate_per_sec if rate_per_sec > 0 else 1.0
                self._buckets[connector_id] = (tokens, now, capacity)
                return False, wait_seconds

    def reset(self, connector_id: str | None = None) -> None:
        """Resets token state for a specific connector or all connectors."""
        with self._lock:
            if connector_id:
                self._buckets.pop(connector_id, None)
            else:
                self._buckets.clear()


# Singletons
vault = CryptoVault()
rate_limiter = TokenBucketRateLimiter()

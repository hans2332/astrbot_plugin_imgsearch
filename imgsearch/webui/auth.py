"""WebUI 密码、登录冷却与服务端会话。"""

import asyncio
import hashlib
import hmac
import math
import secrets
import time
from dataclasses import dataclass

COOKIE = "imgsearch_session"
SESSION_AGE = 8 * 60 * 60
MAX_SESSIONS = 128
ATTEMPTS = 5
ATTEMPT_WINDOW = 5 * 60
COOLDOWN = 60
PASSWORD_PREFIX = "pbkdf2-sha256$"
PASSWORD_ITERATIONS = 600_000


@dataclass
class Attempt:
    count: int
    expires_at: float
    blocked_until: float = 0


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS)
    return f"{PASSWORD_PREFIX}{salt.hex()}${digest.hex()}"


def password_matches(password: str, stored: str) -> bool:
    if not stored.startswith(PASSWORD_PREFIX):
        return hmac.compare_digest(password.encode(), stored.encode())
    try:
        salt, digest = (bytes.fromhex(item) for item in stored[len(PASSWORD_PREFIX):].split("$"))
    except ValueError:
        return False
    if len(salt) != 16 or len(digest) != 32:
        return False
    calculated = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS)
    return hmac.compare_digest(calculated, digest)


class LoginState:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.sessions: dict[str, float] = {}
        self.attempts: dict[str, Attempt] = {}

    def wait(self, address: str) -> int:
        now = time.monotonic()
        self.attempts = {ip: entry for ip, entry in self.attempts.items() if entry.expires_at > now}
        attempt = self.attempts.get(address)
        return max(0, math.ceil(attempt.blocked_until - now)) if attempt else 0

    def failure(self, address: str) -> int:
        now = time.monotonic()
        attempt = self.attempts.setdefault(address, Attempt(0, now + ATTEMPT_WINDOW))
        attempt.count += 1
        if attempt.count >= ATTEMPTS:
            end = now + COOLDOWN
            self.attempts[address] = Attempt(0, end, end)
            return COOLDOWN
        return 0

    def issue(self, address: str) -> str:
        self.attempts.pop(address, None)
        now = time.monotonic()
        self.sessions = {token: expiry for token, expiry in self.sessions.items() if expiry > now}
        if len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION_AGE
        return token

    def valid(self, token: str) -> bool:
        expiry = self.sessions.get(token)
        if expiry is None:
            return False
        if expiry <= time.monotonic():
            self.sessions.pop(token, None)
            return False
        return True

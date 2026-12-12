"""Shared token handling. Standard library only."""
import hmac
import os
import secrets
from pathlib import Path

TOKEN_FILE = Path.home() / ".remote-lab" / "token"


def load_token(explicit: str | None = None) -> str:
    token = explicit or os.environ.get("REMOTE_LAB_TOKEN")
    if token:
        return token
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


def check(given: str, expected: str) -> bool:
    return bool(given) and hmac.compare_digest(given.encode(), expected.encode())

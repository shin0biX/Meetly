"""Meetly configuration.

JWT secret comes from the environment (or a gitignored .env). We refuse to
start without it so a misconfigured deployment fails loudly.
"""
import ipaddress
import os
from urllib.parse import urlsplit

ALGORITHM = "HS256"

# Load .env before reading any setting. Previously only the JWT secret loader
# called load_dotenv(), so token lifetimes configured there were silently
# ignored while environment variables worked.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

try:
    _workers = int(os.environ.get("WEB_CONCURRENCY", "1"))
except ValueError as exc:
    raise RuntimeError("WEB_CONCURRENCY must be an integer") from exc
if _workers > 1:
    raise RuntimeError(
        "Meetly presence/moderation state is in-memory; run a single worker "
        "until a shared presence backend is configured."
    )


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name) or default)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


# Access tokens are short-lived (20 minutes by default) and may be renewed while valid
# (see the /auth/refresh endpoint), so active users stay signed in without
# re-entering credentials. Override with MEETLY_ACCESS_TOKEN_EXPIRE_MINUTES.
ACCESS_TOKEN_EXPIRE_MINUTES = _positive_int("MEETLY_ACCESS_TOKEN_EXPIRE_MINUTES", 20)
REFRESH_TOKEN_EXPIRE_DAYS = _positive_int("MEETLY_REFRESH_TOKEN_EXPIRE_DAYS", 30)
MAX_SESSION_LIFETIME_DAYS = _positive_int("MEETLY_MAX_SESSION_LIFETIME_DAYS", 60)
GUEST_TOKEN_EXPIRE_HOURS = _positive_int("MEETLY_GUEST_TOKEN_EXPIRE_HOURS", 24)
MAX_ROOM_MEMBERS = _positive_int("MEETLY_MAX_ROOM_MEMBERS", 50)
MAX_ROOMS_PER_USER = _positive_int("MEETLY_MAX_ROOMS_PER_USER", 100)
MAX_CHAT_MESSAGES_PER_ROOM = _positive_int("MEETLY_MAX_CHAT_MESSAGES_PER_ROOM", 20000)


def _load_secret() -> str:
    secret = os.environ.get("MEETLY_SECRET_KEY", "").strip()
    if not secret:
        raise RuntimeError(
            "MEETLY_SECRET_KEY is not set. Set it in the environment or a .env file."
        )
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("MEETLY_SECRET_KEY must be at least 32 bytes long")
    return secret


SECRET_KEY = _load_secret()


def _load_allowed_origins() -> set[str]:
    """Return the browser origins allowed to open Meetly WebSockets.

    Configure production origins with MEETLY_ALLOWED_ORIGINS as a comma-separated
    list. Localhost origins are included by default for local development.
    """
    defaults = {
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://meetly.ujjawalcodes.site",
    }
    configured = {
        origin.strip().rstrip("/")
        for origin in os.environ.get("MEETLY_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    }
    return defaults | configured


ALLOWED_ORIGINS = _load_allowed_origins()

def is_allowed_origin(origin: str) -> bool:
    if not origin:
        return True
    clean_origin = origin.strip().rstrip("/")
    if clean_origin in ALLOWED_ORIGINS:
        return True

    # Parse the origin properly and compare the *hostname* against real local
    # addresses. Prefix-matching the raw string let attacker-controlled
    # hostnames such as "192.168.1.1.evil.com", "10.attacker.net" or
    # "172.16.foo.com" pass the private-network check and open a cross-origin
    # WebSocket to a victim's Meetly session.
    try:
        parsed = urlsplit(clean_origin)
        host = parsed.hostname or ""
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local

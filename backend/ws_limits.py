"""Process-wide WebSocket admission limits.

The app-level message-size check runs only after uvicorn has decoded a frame.
These limits constrain concurrent unauthenticated sockets; configure uvicorn's
``--ws-max-size`` as documented to constrain frame allocation as well.
"""
from __future__ import annotations

import os
from collections import defaultdict


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


MAX_WS_CONNECTIONS = _positive_int("MEETLY_MAX_WS_CONNECTIONS", 500)
MAX_WS_CONNECTIONS_PER_IP = _positive_int("MEETLY_MAX_WS_CONNECTIONS_PER_IP", 20)

_active_connections = 0
_active_by_ip: dict[str, int] = defaultdict(int)


class WebSocketAdmissionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _active_connections
        if scope.get("type") != "websocket" or not scope.get("path", "").startswith("/ws/"):
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        ip = client[0] if client else "unknown"
        if (
            _active_connections >= MAX_WS_CONNECTIONS
            or _active_by_ip[ip] >= MAX_WS_CONNECTIONS_PER_IP
        ):
            # Reject during the opening handshake instead of accepting and
            # holding an unauthenticated socket open.
            await send({"type": "websocket.close", "code": 1013, "reason": "Server busy"})
            return

        _active_connections += 1
        _active_by_ip[ip] += 1
        try:
            await self.app(scope, receive, send)
        finally:
            _active_connections -= 1
            _active_by_ip[ip] -= 1
            if _active_by_ip[ip] <= 0:
                _active_by_ip.pop(ip, None)

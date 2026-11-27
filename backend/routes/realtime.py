"""WebSocket signaling + chat + host controls for Meetly.

Supports authenticated users and guests. Guest identity is bound to a server-signed token; display names are presentation-only.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from jose import JWTError, jwt

from database import SessionLocal, get_db
from models import User, Room, ChatMessage, UserSession
from routes.auth import get_current_user
from config import SECRET_KEY, ALGORITHM, is_allowed_origin, GUEST_TOKEN_EXPIRE_HOURS, MAX_ROOM_MEMBERS, MAX_CHAT_MESSAGES_PER_ROOM
from routes.turn import issue_turn_ticket, revoke_turn_ticket
from routes.livekit import is_livekit_configured, create_meeting_ticket

router = APIRouter(tags=["realtime"])


# WebSocket abuse limits. These are intentionally generous for WebRTC signaling
# while keeping chat/reaction spam from overwhelming a room or the server.
MAX_WS_MESSAGE_BYTES = 64 * 1024
# Clients must authenticate promptly after the WebSocket is accepted. This prevents
# idle unauthenticated connections from consuming server resources indefinitely.
WS_AUTH_TIMEOUT_SECONDS = 10
# App-level heartbeat. A socket that dies without a close frame (tab killed,
# network drop, sleeping laptop) never raises in receive_text(), so without this
# its member sat in ROOMS forever and the room's participant count included
# people who had long since left.
WS_HEARTBEAT_SECONDS = 25
# A peer that stops reading must not stall broadcasts/reaping forever.
WS_SEND_TIMEOUT_SECONDS = 5
# Revalidate long-lived sockets so logout-all/token expiry also terminates
# established signaling and LiveKit sessions, not just future HTTP requests.
WS_AUTH_RECHECK_SECONDS = 15
# Rooms currently being reaped — guards against recursion, because the
# corrected peer-count broadcast can itself discover more dead sockets.
_REAPING: set[str] = set()
RATE_LIMITS: Dict[str, Tuple[int, float]] = {
    "chat": (8, 10.0),
    "reaction": (15, 5.0),
    "signaling": (120, 10.0),
    "default": (60, 10.0),
}


def _allow_event(
    buckets: Dict[str, Deque[float]], event: str, now: Optional[float] = None
) -> bool:
    """Simple per-connection sliding-window rate limiter."""
    limit, window = RATE_LIMITS[event]
    now = time.monotonic() if now is None else now
    bucket = buckets[event]
    cutoff = now - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def _event_bucket(message_type: object) -> str:
    if not isinstance(message_type, str):
        return "default"
    if message_type in {"offer", "answer", "ice-candidate"}:
        return "signaling"
    if message_type == "chat":
        return "chat"
    if message_type == "reaction":
        return "reaction"
    return "default"


async def _receive_text_frame(websocket: WebSocket) -> str:
    """Receive a text frame, rejecting binary frames with a clean error.

    Starlette's receive_text() raises KeyError for a binary frame, which used
    to escape the WebSocket endpoint as an unhandled server exception.
    """
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    if "text" not in message:
        raise ValueError("Expected a text frame")
    return message["text"]


def create_guest_token(guest_id: str, room_code: str, display_name: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": "guest", "typ": "guest_access", "gid": guest_id,
        "room": room_code, "display": display_name,
        "iat": now, "exp": now + timedelta(hours=GUEST_TOKEN_EXPIRE_HOURS),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_guest_token(token: str, room_code: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if (payload.get("sub") != "guest" or payload.get("typ") != "guest_access"
                or payload.get("room") != room_code or not payload.get("gid")):
            return None
        from uuid import UUID
        payload["gid"] = str(UUID(str(payload["gid"])))
        return payload
    except (JWTError, ValueError, TypeError):
        return None


def _load_room_auth(room_code: str, token_user_id: Optional[int], session_id: Optional[str] = None):
    """Load room/user auth state in a worker thread.

    The WebSocket endpoint is async; running synchronous SQLite queries in it
    can block every socket for the database busy timeout when another request
    holds a write lock.
    """
    db = SessionLocal()
    try:
        room = db.query(Room).filter(Room.code == room_code).first()
        if room is None:
            return None
        user = db.query(User).filter(User.id == token_user_id).first() if token_user_id is not None else None
        if user and session_id:
            session = db.query(UserSession).filter(
                UserSession.id == session_id,
                UserSession.user_id == user.id,
                UserSession.revoked_at == None,
            ).first()
            if session is None:
                user = None
        return {
            "room_id": room.id,
            "room_owner_id": room.owner_id,
            "user_id": user.id if user else None,
            "username": user.username if user else None,
            "token_version": user.token_version if user else None,
        }
    finally:
        db.close()


def _user_token_version_current(user_id: int, expected_version, session_id: Optional[str]) -> bool:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user or user.token_version != expected_version:
            return False
        if session_id and db.query(UserSession).filter(
            UserSession.id == session_id,
            UserSession.user_id == user_id,
            UserSession.revoked_at == None,
        ).first() is None:
            return False
        return True
    finally:
        db.close()


async def _connection_auth_valid(
    token: str,
    guest_token: str,
    room_code: str,
    user_id: Optional[int],
) -> bool:
    if user_id is not None:
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        except JWTError:
            return False
        return await asyncio.to_thread(
            _user_token_version_current, user_id, payload.get("ver"), payload.get("sid")
        )
    return verify_guest_token(guest_token, room_code) is not None


class RoomMember:
    def __init__(self, client_id: str, name: str, websocket: WebSocket, user_id: Optional[int] = None, guest_id: Optional[str] = None, is_owner: bool = False, is_original_owner: bool = False, connection_id: Optional[str] = None, session_id: Optional[str] = None):
        self.client_id = client_id
        self.session_id = session_id
        # Browser-tab scoped identity. This survives a refresh in the same tab,
        # but is different for another tab. It lets us replace only the stale
        # connection created by a refresh/reconnect without treating two tabs
        # from the same account as duplicate participants.
        self.connection_id = connection_id
        self.name = name
        self.websocket = websocket
        self.user_id = user_id
        self.guest_id = guest_id
        self.turn_ticket: Optional[str] = None
        # is_owner: currently has host rights (owner OR promoted). Can be toggled at runtime.
        self.is_owner = is_owner
        # is_original_owner: the room creator (room.owner_id). Never demotable; sole host-manager.
        self.is_original_owner = is_original_owner
        # Live mic/cam state so late-joiners and every peer render tiles correctly.
        self.mic_on = True
        self.cam_on = True
        # P2P screen share replaces the camera track on the same tile/stream.
        # Presence state lets late joiners render that tile even when the
        # participant's physical camera is off.
        self.screen_sharing = False
        # Set by host controls and enforced server-side: while a flag is set,
        # the participant's own mic/cam "on" updates are rejected until a host
        # releases it. Without this, a force-muted participant could immediately
        # unmute themselves with a mic-state message.
        self.host_muted = False
        self.host_cam_off = False
        # Preserve the participant's own choice across a host restriction so
        # releasing it does not unexpectedly unmute/turn on a device they had
        # already switched off.
        self.mic_on_before_force: Optional[bool] = None
        self.cam_on_before_force: Optional[bool] = None
        # Raised-hand is sticky (persists until lowered or the member leaves),
        # unlike one-off emoji reactions which are never stored server-side.
        self.hand_raised = False
        # Set when a send fails: the socket is gone. The member is removed by
        # reap_dead_members() rather than sitting in ROOMS inflating the count.
        self.dead = False

    async def send(self, message: dict) -> bool:
        if self.dead:
            return False
        try:
            await asyncio.wait_for(
                self.websocket.send_text(json.dumps(message)),
                timeout=WS_SEND_TIMEOUT_SECONDS,
            )
            return True
        except Exception:
            self.dead = True
            return False


# room_code -> {client_id: RoomMember}
ROOMS: Dict[str, Dict[str, RoomMember]] = {}

# Connection-scoped roles are otherwise lost on refresh. Keep promoted hosts
# by stable account/guest identity for the lifetime of an active room.
ROOM_HOSTS: Dict[str, set[str]] = {}
# Host restrictions survive reconnect by stable identity.
ROOM_FORCED: Dict[str, Dict[str, dict]] = {}
# Kicked identities cannot immediately rejoin with the same signed credential.
ROOM_BANS: Dict[str, Dict[str, float]] = {}
ROOM_BAN_TTL_SECONDS = 60 * 60


def _identity_key(user_id: Optional[int], guest_id: Optional[str]) -> Optional[str]:
    if user_id is not None:
        return f"user:{user_id}"
    if guest_id is not None:
        return f"guest:{guest_id}"
    return None


def _member_identity(member: "RoomMember") -> Optional[str]:
    return _identity_key(member.user_id, member.guest_id)


def _identity_members(room_code: str, identity: Optional[str]):
    if not identity:
        return []
    return [
        member for member in ROOMS.get(room_code, {}).values()
        if _member_identity(member) == identity
    ]


def _has_forced_media(room_code: str, identity: Optional[str]) -> bool:
    if not identity:
        return False
    state = ROOM_FORCED.get(room_code, {}).get(identity, {})
    return bool(state.get("mic") or state.get("cam"))


def _is_banned(room_code: str, identity: Optional[str]) -> bool:
    if not identity:
        return False
    bans = ROOM_BANS.get(room_code)
    if not bans:
        return False
    now = time.monotonic()
    for key, expiry in list(bans.items()):
        if expiry <= now:
            bans.pop(key, None)
    if not bans:
        ROOM_BANS.pop(room_code, None)
        return False
    return identity in bans


def _ban_identity(room_code: str, identity: Optional[str]) -> None:
    if identity:
        ROOM_BANS.setdefault(room_code, {})[identity] = time.monotonic() + ROOM_BAN_TTL_SECONDS
    if len(ROOM_BANS) > 4096:
        now = time.monotonic()
        for code, bans in list(ROOM_BANS.items()):
            for key, expiry in list(bans.items()):
                if expiry <= now:
                    bans.pop(key, None)
            if not bans:
                ROOM_BANS.pop(code, None)
        while len(ROOM_BANS) > 4096:
            ROOM_BANS.pop(next(iter(ROOM_BANS)), None)


def _clear_room_state(room_code: str) -> None:
    ROOM_HOSTS.pop(room_code, None)
    ROOM_FORCED.pop(room_code, None)
    # Keep kick bans for their TTL even if the host leaves and the active
    # roster becomes empty; otherwise moderation can be bypassed immediately.

# room_code -> client_id currently spotlighted by a host for everyone (or None)
SPOTLIGHTS: Dict[str, Optional[str]] = {}


def _room(room_code: str) -> Dict[str, RoomMember]:
    return ROOMS.setdefault(room_code, {})


def get_room_member_count(room_code: str) -> int:
    """Return the number of connected members in a room."""
    # Read-only: use .get() so counting an idle room does not create an empty
    # ROOMS entry that is never cleaned up. A socket marked dead is no longer
    # connected even if the next reap pass has not removed it yet.
    return sum(1 for member in ROOMS.get(room_code, {}).copy().values() if not member.dead)


async def broadcast(room_code: str, message: dict, exclude: Optional[str | set[str]] = None) -> int:
    """Send to every member; returns how many sends failed (dead sockets)."""
    failures = 0
    excluded = {exclude} if isinstance(exclude, str) else set(exclude or [])
    # Broadcasting is read-only; never recreate an empty room after it was
    # removed during disconnect/reap cleanup.
    for member in list(ROOMS.get(room_code, {}).values()):
        if member.client_id in excluded:
            continue
        # A failed send flags the member as dead; the next reap removes it.
        if not await member.send(message):
            failures += 1
    return failures


async def reap_dead_members(room_code: str, exclude: Optional[str] = None) -> None:
    """Drop dead members, including sockets that fail during cleanup.

    The loop catches members marked dead by peer-left/count broadcasts. The
    old nested count helper could not reap while ``_REAPING`` was held, so
    those newly-dead members stayed counted as live.
    """
    if room_code in _REAPING:
        return
    _REAPING.add(room_code)
    changed = False
    previous_room = None
    try:
        while True:
            # Read-only: never recreate a removed room, and retain the dict
            # identity so an old cleanup cannot pop a newer room.
            room_members = ROOMS.get(room_code)
            if room_members is None:
                return
            if room_members is not previous_room:
                previous_room = room_members
                changed = False

            dead_ids = [cid for cid, m in list(room_members.items()) if m.dead]
            if dead_ids:
                changed = True
                host_left = False
                for cid in dead_ids:
                    dead_member = room_members.pop(cid, None)
                    if dead_member is None:
                        continue
                    host_left = host_left or dead_member.is_owner
                    revoke_turn_ticket(dead_member.turn_ticket)
                    if SPOTLIGHTS.get(room_code) == cid:
                        SPOTLIGHTS[room_code] = None
                    if is_livekit_configured():
                        try:
                            from routes.livekit import remove_livekit_participant
                            await remove_livekit_participant(room_code, cid)
                        except Exception as exc:
                            print(f"[meetly] failed to remove reaped LiveKit participant: {exc}")
                    # A disconnect can empty and replace the room while the
                    # LiveKit call above awaits. Do not announce an old member
                    # into the new room.
                    if ROOMS.get(room_code) is not room_members:
                        return
                    await broadcast(room_code, {"type": "peer-left", "id": cid}, exclude={cid, exclude} if exclude else cid)
                if host_left and room_members:
                    await _promote_successor(room_code, exclude=exclude)
                # Broadcasts above can mark more sockets dead; reap them now.
                continue

            if not room_members:
                if ROOMS.get(room_code) is room_members:
                    ROOMS.pop(room_code, None)
                    SPOTLIGHTS.pop(room_code, None)
                    _clear_room_state(room_code)
                return

            if not changed:
                return

            failures = await broadcast(
                room_code,
                {"type": "peer-count", "count": len(room_members)},
                exclude=exclude,
            )
            if failures == 0:
                return
            # At least one send failed and marked a member dead; loop to reap.
    finally:
        _REAPING.discard(room_code)


async def _promote_successor(room_code: str, exclude: Optional[str] = None) -> Optional[RoomMember]:
    """Hand host rights to a live remaining member after a host disconnects.

    The successor is promoted to host but deliberately NOT made the
    "original owner": that flag belongs to room.owner_id alone and must be
    restored to the creator if they reconnect. Granting it here let an
    auto-promoted member demote or kick the actual creator after a reconnect.
    """
    members = ROOMS.get(room_code)
    if not members:
        return None
    live_members = [m for m in members.values() if not m.dead]
    if not live_members:
        return None
    successor = next((m for m in live_members if m.is_owner), None) or live_members[0]
    if successor.is_owner:
        identity = _member_identity(successor)
        if identity and not successor.is_original_owner:
            ROOM_HOSTS.setdefault(room_code, set()).add(identity)
        return successor
    successor.is_owner = True
    identity = _member_identity(successor)
    if identity:
        ROOM_HOSTS.setdefault(room_code, set()).add(identity)
    # A newcomer being promoted by join-time reaping learns its role from the
    # joined message, which must be the first protocol message it receives.
    if successor.client_id != exclude:
        await successor.send({
            "type": "role-granted", "is_owner": True,
            "reason": "The previous host left. You are now the host.",
        })
    await broadcast(room_code, {
        "type": "role-update", "id": successor.client_id, "is_owner": True
    }, exclude={successor.client_id, exclude} if exclude else successor.client_id)
    return successor


async def broadcast_peer_count(room_code: str) -> None:
    """Notify all members of the current peer count.

    Reaps before counting: a count that includes dead sockets is exactly the
    glitch this guards against. Sending the count is also what reveals a
    socket that failed since the last pass, so repeat until a pass reaches
    every remaining member — peers must never settle on an inflated number.
    """
    while True:
        await reap_dead_members(room_code)
        count = get_room_member_count(room_code)
        failures = await broadcast(room_code, {"type": "peer-count", "count": count})
        if failures == 0:
            return
        # When called from inside reap_dead_members(), the recursion guard
        # prevents another reap until the outer call finishes. Do not spin
        # forever on those sockets; the next ordinary count/reap will clear
        # them. Outside that guard, every failed send marks a member dead, so
        # the next pass removes at least one and this loop must terminate.
        if room_code in _REAPING:
            return


def _can_host_act_on(actor: RoomMember, target: RoomMember) -> bool:
    """Host controls (kick/mute/cam) must never target the room creator unless
    the actor IS the creator. Promoted hosts are subordinate to the original
    owner even though they can moderate everyone else."""
    return not (target.is_original_owner and not actor.is_original_owner)


async def relay(room_code: str, target_id: str, message: dict) -> bool:
    member = ROOMS.get(room_code, {}).get(target_id)
    if member is None:
        return False
    await member.send(message)
    return True


def persist_chat(
    db, room_id: int, user_id: Optional[int], sender_name: str, text: str,
    sender_guest_id: Optional[str] = None,
    is_private: bool = False,
    recipient_user_id: Optional[int] = None,
    recipient_guest_id: Optional[str] = None,
    recipient_name: Optional[str] = None,
) -> Optional[int]:
    """Persist a chat message. Never raises: a storage failure must NOT take
    down the WebSocket connection (chat still broadcasts even if saving fails)."""
    msg_id: Optional[int] = None
    try:
        msg = ChatMessage(
            room_id=room_id, user_id=user_id, sender_name=sender_name, text=text,
            sender_guest_id=sender_guest_id,
            is_private=is_private,
            recipient_user_id=recipient_user_id,
            recipient_guest_id=recipient_guest_id,
            recipient_name=recipient_name,
        )
        db.add(msg)
        db.flush()
        # Keep only the newest configured number of messages in a room. This
        # bounds durable chat growth while preserving recent history.
        keep_ids = db.query(ChatMessage.id).filter(
            ChatMessage.room_id == room_id
        ).order_by(ChatMessage.id.desc()).limit(MAX_CHAT_MESSAGES_PER_ROOM).subquery()
        db.query(ChatMessage).filter(
            ChatMessage.room_id == room_id,
            ~ChatMessage.id.in_(db.query(keep_ids.c.id)),
        ).delete(synchronize_session=False)
        db.commit()
        msg_id = msg.id
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        print(f"[meetly] chat persist failed (non-fatal): {e}")
    return msg_id


def persist_chat_in_thread(*args, **kwargs) -> Optional[int]:
    """Open a session in a worker thread and persist one chat message.

    SQLite's busy timeout can block for seconds. Running the synchronous
    session/commit directly in the WebSocket coroutine stalled every socket
    and heartbeat in the process while a writer held the database lock.
    """
    db = SessionLocal()
    try:
        return persist_chat(db, *args, **kwargs)
    finally:
        db.close()


@router.get("/rooms/{room_code}/peers", tags=["rooms"])
def get_peers(
    room_code: str,
    user: User = Depends(get_current_user),
    db=Depends(get_db),
):
    """Return peer count only to the room owner to prevent room enumeration."""
    room = db.query(Room).filter(Room.code == room_code).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if room.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to view this room")
    return {"room_code": room.code, "count": get_room_member_count(room.code)}


@router.websocket("/ws/{room_code}")
async def websocket_endpoint(
    websocket: WebSocket,
    room_code: str,
):
    room_code = room_code.strip().lower()
    # Validate the browser Origin *before* accepting the WebSocket. This prevents
    # arbitrary websites from opening a WebSocket to Meetly from a victim's browser.
    origin = (websocket.headers.get("origin") or "").rstrip("/")
    if not is_allowed_origin(origin):
        await websocket.close(code=1008, reason="Origin not allowed")
        return

    await websocket.accept()

    # 1) Wait briefly for the required authentication message. Do not allow
    # unauthenticated clients to keep an accepted WebSocket open indefinitely.
    try:
        raw = await asyncio.wait_for(
            _receive_text_frame(websocket), timeout=WS_AUTH_TIMEOUT_SECONDS
        )
        if len(raw.encode("utf-8")) > MAX_WS_MESSAGE_BYTES:
            await websocket.close(code=1009, reason="Message too large")
            return
        data = json.loads(raw)
    except asyncio.TimeoutError:
        await websocket.close(code=4408, reason="Authentication timeout")
        return
    except WebSocketDisconnect:
        return
    except (json.JSONDecodeError, ValueError, TypeError):
        await websocket.close(code=4401, reason="Expected auth message")
        return

    if not isinstance(data, dict) or data.get("type") != "auth":
        await websocket.close(code=4401, reason="Invalid handshake")
        return

    token_value = data.get("token")
    guest_name_value = data.get("guest_name")
    guest_token_value = data.get("guest_token")
    connection_id_value = data.get("connection_id")
    if token_value is not None and not isinstance(token_value, str):
        await websocket.close(code=4401, reason="Invalid authentication")
        return
    if guest_name_value is not None and not isinstance(guest_name_value, str):
        await websocket.close(code=4401, reason="Invalid guest name")
        return
    if guest_token_value is not None and not isinstance(guest_token_value, str):
        await websocket.close(code=4401, reason="Invalid guest token")
        return
    if connection_id_value is not None and not isinstance(connection_id_value, str):
        await websocket.close(code=4401, reason="Invalid connection identity")
        return
    token = (token_value or "").strip()
    guest_name = (guest_name_value or "").strip()
    guest_token = (guest_token_value or "").strip()
    connection_id = (connection_id_value or "").strip()
    if not connection_id or len(connection_id) > 128:
        await websocket.close(code=4401, reason="Invalid connection identity")
        return

    user_id: Optional[int] = None
    stable_guest_id: Optional[str] = None
    display_name: str = ""
    is_owner: bool = False

    # Decode the user token before the database hop. Authentication modes are
    # mutually exclusive: an invalid user token must never fall through to
    # guest authentication.
    token_payload = None
    if token:
        try:
            token_payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        except JWTError:
            await websocket.close(code=4401, reason="Invalid or expired authentication")
            return
        token_user_id = token_payload.get("id")
        token_session_id = token_payload.get("sid")
        if not token_user_id:
            await websocket.close(code=4401, reason="Invalid authentication")
            return
    else:
        token_user_id = None
        token_session_id = None

    auth_state = await asyncio.to_thread(
        _load_room_auth, room_code, token_user_id, token_session_id
    )
    if auth_state is None:
        await websocket.close(code=4404, reason="Room not found")
        return

    room_id: int = auth_state["room_id"]
    room_owner_id: int = auth_state["room_owner_id"]

    if token:
        if auth_state["user_id"] is None or token_payload.get("ver") != auth_state["token_version"]:
            await websocket.close(code=4401, reason="Invalid authentication")
            return
        user_id = auth_state["user_id"]
        display_name = auth_state["username"]
        is_owner = (user_id == room_owner_id)

    # No user token means this is the guest path. A signed credential is
    # required once the browser already has one; otherwise this is a first
    # guest join and the server creates the room-bound credential below.
    if not user_id:
        guest_claims = verify_guest_token(guest_token, room_code) if guest_token else None
        if guest_token and guest_claims is None:
            await websocket.close(code=4401, reason="Invalid guest token")
            return
        if guest_claims:
            stable_guest_id = guest_claims["gid"]
            display_name = str(guest_claims.get("display") or "Guest")[:30]
        else:
            from uuid import uuid4
            stable_guest_id = str(uuid4())
            display_name = guest_name[:30] if guest_name else f"Guest_{secrets.token_hex(2)}"
            guest_token = create_guest_token(stable_guest_id, room_code, display_name)
        is_owner = False

    identity = _identity_key(user_id, stable_guest_id)
    if _is_banned(room_code, identity):
        try:
            await asyncio.wait_for(
                websocket.send_json({
                    "type": "kicked",
                    "reason": "You were removed from this room by the host.",
                }),
                timeout=WS_SEND_TIMEOUT_SECONDS,
            )
        except Exception:
            pass
        await websocket.close(code=4403, reason="Removed by host")
        return

    room_members = _room(room_code)

    # A browser can reconnect before its previous WebSocket has fully closed.
    # Replace only the previous connection from the SAME browser tab. A user
    # may legitimately have the same meeting open in multiple tabs, so user_id
    # alone must never be used as the duplicate-connection key.
    stale_ids = []
    for existing_id, existing_member in list(room_members.items()):
        same_identity = (
            existing_member.connection_id == connection_id
            and (
                (user_id is not None and existing_member.user_id == user_id)
                or (stable_guest_id is not None and existing_member.guest_id == stable_guest_id)
            )
        )
        if same_identity:
            stale_ids.append(existing_id)

    for stale_id in stale_ids:
        stale_member = room_members.pop(stale_id, None)
        if stale_member is not None:
            if SPOTLIGHTS.get(room_code) == stale_id:
                SPOTLIGHTS[room_code] = None
                await broadcast(room_code, {"type": "spotlight-update", "id": None})
            await broadcast(room_code, {"type": "peer-left", "id": stale_id}, exclude=stale_id)
            revoke_turn_ticket(stale_member.turn_ticket)
            if is_livekit_configured():
                try:
                    from routes.livekit import remove_livekit_participant
                    await remove_livekit_participant(room_code, stale_id)
                except Exception as exc:
                    print(f"[meetly] failed to remove stale LiveKit participant: {exc}")
            try:
                await stale_member.websocket.close(code=4000, reason="Replaced by a newer connection")
            except Exception:
                pass

    if sum(1 for existing in room_members.values() if not existing.dead) >= MAX_ROOM_MEMBERS:
        await websocket.close(code=4429, reason="Room is full")
        return

    client_id = secrets.token_hex(8)
    member = RoomMember(
        client_id=client_id,
        name=display_name,
        websocket=websocket,
        user_id=user_id,
        guest_id=stable_guest_id,
        is_owner=is_owner or (identity in ROOM_HOSTS.get(room_code, set())),
        is_original_owner=is_owner,
        connection_id=connection_id,
        session_id=token_session_id,
    )
    forced = ROOM_FORCED.get(room_code, {}).get(identity, {})
    if forced.get("mic"):
        member.host_muted = True
        member.mic_on = False
        member.mic_on_before_force = forced.get("mic_before")
    if forced.get("cam"):
        member.host_cam_off = True
        member.cam_on = False
        member.cam_on_before_force = forced.get("cam_before")
    # TURN authorization is issued only after the participant has passed the
    # WebSocket room authentication. The ticket is short-lived and revoked when
    # the participant disconnects.
    member.turn_ticket = issue_turn_ticket(room_code)
    room_members[client_id] = member

    # Media transport decision: LiveKit SFU when configured (scales to
    # large rooms, no self-hosted TURN needed), otherwise the P2P mesh.
    use_livekit = is_livekit_configured()

    try:
        # A peer whose socket is gone must not appear in the newcomer's roster.
        # Keep join-time cleanup quiet toward the newcomer so 'joined' is its
        # first message; any host role it inherits is included in that message.
        await reap_dead_members(room_code, exclude=client_id)
        # Notify newcomer with self info & peer roster
        peers = [
            {
                "id": pid, "name": m.name, "is_owner": m.is_owner,
                "is_original_owner": m.is_original_owner,
                "mic_on": m.mic_on, "cam_on": m.cam_on, "hand_raised": m.hand_raised,
                "screen_sharing": m.screen_sharing,
                "host_muted": m.host_muted, "host_cam_off": m.host_cam_off,
            }
            for pid, m in room_members.items()
            if pid != client_id
        ]
        joined_msg = {
            "type": "joined",
            "id": client_id,
            "name": display_name,
            "is_owner": member.is_owner,
            "is_original_owner": member.is_original_owner,
            "mic_on": member.mic_on,
            "cam_on": member.cam_on,
            "host_muted": member.host_muted,
            "host_cam_off": member.host_cam_off,
            "peers": peers,
            "spotlight": SPOTLIGHTS.get(room_code),
            "media": "livekit" if use_livekit else "p2p",
            **({"turn_ticket": member.turn_ticket} if not use_livekit else {}),
            **({"guest_token": guest_token} if stable_guest_id is not None else {}),
        }
        if use_livekit:
            # Server-signed proof of room membership; /livekit/token uses
            # it to derive the media identity (cid) — the client never
            # gets to choose its own LiveKit identity.
            joined_msg["meeting_ticket"] = create_meeting_ticket(
                room_code, client_id, display_name, session_id=member.session_id
            )
        await member.send(joined_msg)

        # Broadcast newcomer to existing peers
        await broadcast(room_code, {
            "type": "peer-joined",
            "id": client_id,
            "name": member.name,
            "is_owner": member.is_owner,
            "is_original_owner": member.is_original_owner,
            "mic_on": member.mic_on,
            "cam_on": member.cam_on,
            "screen_sharing": member.screen_sharing,
            "host_muted": member.host_muted,
            "host_cam_off": member.host_cam_off,
        }, exclude=client_id)
        
        await broadcast_peer_count(room_code)

        event_buckets: Dict[str, Deque[float]] = defaultdict(deque)
        malformed_times: Deque[float] = deque()
        missed_heartbeats = 0
        last_auth_recheck = time.monotonic()

        while True:
            if time.monotonic() - last_auth_recheck >= WS_AUTH_RECHECK_SECONDS:
                auth_valid = await _connection_auth_valid(
                    token, guest_token, room_code, user_id
                )
                last_auth_recheck = time.monotonic()
                if not auth_valid:
                    await websocket.close(code=4401, reason="Authentication expired or revoked")
                    break
            try:
                raw = await asyncio.wait_for(
                    _receive_text_frame(websocket), timeout=WS_HEARTBEAT_SECONDS
                )
            except asyncio.TimeoutError:
                # Idle stretch: probe the client. The browser answers with
                # 'pong'; a socket that died without a close frame cannot, so
                # two unanswered probes mean the member is gone.
                still_alive = await member.send({"type": "ping"})
                missed_heartbeats += 1
                if not still_alive or missed_heartbeats >= 2:
                    break
                # We're alive — also clean up any ghosts we just noticed.
                await reap_dead_members(room_code)
                continue
            except ValueError:
                await websocket.close(code=1003, reason="Expected a text frame")
                break
            missed_heartbeats = 0
            if len(raw.encode("utf-8")) > MAX_WS_MESSAGE_BYTES:
                await websocket.close(code=1009, reason="Message too large")
                break
            try:
                data = json.loads(raw)
            except ValueError:
                malformed_times.append(time.monotonic())
                cutoff = time.monotonic() - 60
                while malformed_times and malformed_times[0] <= cutoff:
                    malformed_times.popleft()
                if len(malformed_times) >= 10:
                    await websocket.close(code=1008, reason="Too many malformed messages")
                    break
                continue

            if not isinstance(data, dict):
                malformed_times.append(time.monotonic())
                cutoff = time.monotonic() - 60
                while malformed_times and malformed_times[0] <= cutoff:
                    malformed_times.popleft()
                if len(malformed_times) >= 10:
                    await websocket.close(code=1008, reason="Too many malformed messages")
                    break
                continue
            mtype = data.get("type")
            # A kick/replacement can remove this member while its receive loop
            # is awaiting I/O. Never let the stale socket keep chatting or
            # exercising host privileges until the transport closes.
            if room_members.get(client_id) is not member:
                break
            bucket = _event_bucket(mtype)
            if not _allow_event(event_buckets, bucket):
                # Drop excess events instead of disconnecting legitimate users
                # because browsers can briefly burst ICE candidates. Chat is
                # acknowledged explicitly so a rate-limited message is not
                # falsely shown as sent.
                if mtype == "chat":
                    client_msg_id = data.get("client_msg_id")
                    if isinstance(client_msg_id, str) and client_msg_id:
                        await member.send({
                            "type": "chat-rejected", "client_msg_id": client_msg_id[:64],
                            "reason": "You are sending messages too quickly.",
                        })
                continue

            if mtype == "offer":
                target = data.get("to")
                sdp = data.get("sdp")
                if use_livekit or not isinstance(target, str) or target == client_id or not isinstance(sdp, dict):
                    continue
                await relay(room_code, target, {
                    "type": "offer", "from": client_id,
                    "from_name": member.name, "sdp": data.get("sdp"),
                })
            elif mtype == "answer":
                target = data.get("to")
                sdp = data.get("sdp")
                if use_livekit or not isinstance(target, str) or target == client_id or not isinstance(sdp, dict):
                    continue
                await relay(room_code, target, {
                    "type": "answer", "from": client_id, "sdp": data.get("sdp"),
                })
            elif mtype == "ice-candidate":
                target = data.get("to")
                candidate = data.get("candidate")
                if use_livekit or not isinstance(target, str) or target == client_id or not isinstance(candidate, (dict, str)):
                    continue
                await relay(room_code, target, {
                    "type": "ice-candidate", "from": client_id,
                    "candidate": data.get("candidate"),
                })
            elif mtype == "chat":
                text = str(data.get("text") or "")[:1000]
                text = text.strip()
                if not text:
                    continue
                client_msg_id = data.get("client_msg_id")
                if not isinstance(client_msg_id, str) or not client_msg_id:
                    client_msg_id = None
                else:
                    client_msg_id = client_msg_id[:64]

                dm_target_id = data.get("to")
                if dm_target_id is not None and dm_target_id != "":
                    # Only a non-empty string can name a DM recipient. Lists
                    # used to raise TypeError (unhashable) and falsy values
                    # such as false/0 silently turned a private draft public.
                    if not isinstance(dm_target_id, str):
                        if client_msg_id:
                            await member.send({
                                "type": "chat-rejected", "client_msg_id": client_msg_id,
                                "reason": "Invalid private-message recipient.",
                            })
                        continue
                    # Direct message: only the sender and the target ever see it.
                    target_member = room_members.get(dm_target_id)
                    if not target_member or dm_target_id == client_id:
                        if client_msg_id:
                            await member.send({
                                "type": "chat-rejected", "client_msg_id": client_msg_id,
                                "reason": "The recipient is no longer in the room.",
                            })
                        continue
                    persisted_id = await asyncio.to_thread(
                        persist_chat_in_thread,
                        room_id, member.user_id, member.name, text,
                        is_private=True,
                        sender_guest_id=member.guest_id,
                        recipient_user_id=target_member.user_id,
                        recipient_guest_id=target_member.guest_id,
                        recipient_name=target_member.name,
                    )
                    if room_members.get(client_id) is not member:
                        break
                    await target_member.send({
                        "type": "chat", "from": client_id, "name": member.name,
                        "text": text, "private": True, "id": persisted_id,
                        "to": dm_target_id, "to_name": target_member.name,
                    })
                    if client_msg_id:
                        await member.send({
                            "type": "chat-ack", "client_msg_id": client_msg_id,
                            "persisted": persisted_id is not None,
                        })
                else:
                    persisted_id = await asyncio.to_thread(
                        persist_chat_in_thread,
                        room_id, member.user_id, member.name, text,
                        sender_guest_id=member.guest_id,
                    )
                    if room_members.get(client_id) is not member:
                        break
                    await broadcast(room_code, {
                        "type": "chat", "from": client_id,
                        "name": member.name, "text": text, "private": False,
                        "id": persisted_id,
                    }, exclude=client_id)
                    if client_msg_id:
                        await member.send({
                            "type": "chat-ack", "client_msg_id": client_msg_id,
                            "persisted": persisted_id is not None,
                        })
            elif mtype == "kick":
                if not member.is_owner:
                    continue
                target_id = data.get("target_id")
                if isinstance(target_id, str) and target_id != client_id and target_id in room_members:
                    target_member = room_members.get(target_id)
                    if target_member and _can_host_act_on(member, target_member):
                        target_identity = _member_identity(target_member)
                        affected = _identity_members(room_code, target_identity)
                        _ban_identity(room_code, target_identity)
                        if target_identity:
                            ROOM_HOSTS.get(room_code, set()).discard(target_identity)
                            ROOM_FORCED.get(room_code, {}).pop(target_identity, None)
                        # Commit every tab's moderation before any potentially
                        # slow socket/provider await.
                        for victim in affected:
                            room_members.pop(victim.client_id, None)
                            revoke_turn_ticket(victim.turn_ticket)
                        for victim in affected:
                            await victim.send({
                                "type": "kicked",
                                "reason": "You were removed from this room by the room creator."
                            })
                            try:
                                await victim.websocket.close(code=4403, reason="Removed by host")
                            except Exception:
                                pass
                            if use_livekit:
                                try:
                                    from routes.livekit import remove_livekit_participant
                                    await remove_livekit_participant(room_code, victim.client_id)
                                except Exception as exc:
                                    print(f"[meetly] failed to remove kicked LiveKit participant: {exc}")
                            await broadcast(room_code, {"type": "peer-left", "id": victim.client_id})
                            if SPOTLIGHTS.get(room_code) == victim.client_id:
                                SPOTLIGHTS[room_code] = None
                                await broadcast(room_code, {"type": "spotlight-update", "id": None})
                        await broadcast_peer_count(room_code)

            elif mtype == "make-host":
                # Only the original room owner manages host roles
                if not member.is_original_owner:
                    continue
                target_id = data.get("target_id")
                if not isinstance(target_id, str):
                    continue
                target_member = room_members.get(target_id)
                if target_member and not target_member.is_owner:
                    target_identity = _member_identity(target_member)
                    if target_identity:
                        ROOM_HOSTS.setdefault(room_code, set()).add(target_identity)
                    for promoted in _identity_members(room_code, target_identity):
                        promoted.is_owner = True
                        await promoted.send({"type": "role-granted", "is_owner": True})
                        await broadcast(room_code, {
                            "type": "role-update", "id": promoted.client_id, "is_owner": True
                        }, exclude=promoted.client_id)

            elif mtype == "demote-host":
                # Only the original room owner can revoke host access; the owner is protected
                if not member.is_original_owner:
                    continue
                target_id = data.get("target_id")
                if not isinstance(target_id, str):
                    continue
                target_member = room_members.get(target_id)
                if target_member and target_member.is_owner and not target_member.is_original_owner:
                    target_identity = _member_identity(target_member)
                    if target_identity:
                        ROOM_HOSTS.get(room_code, set()).discard(target_identity)
                    for demoted in _identity_members(room_code, target_identity):
                        demoted.is_owner = False
                        await demoted.send({"type": "role-revoked", "is_owner": False})
                        await broadcast(room_code, {
                            "type": "role-update", "id": demoted.client_id, "is_owner": False
                        }, exclude=demoted.client_id)

            elif mtype == "mute-mic":
                # Host force-mute toggle: mutes an audible participant, or
                # releases a previously force-muted one. The original room
                # creator cannot be muted by a promoted host.
                if not member.is_owner:
                    continue
                target_id = data.get("target_id")
                if not isinstance(target_id, str):
                    continue
                target_member = room_members.get(target_id)
                if target_member and target_id != client_id and _can_host_act_on(member, target_member):
                    target_identity = _member_identity(target_member)
                    affected = _identity_members(room_code, target_identity)
                    forcing = not target_member.host_muted
                    if forcing:
                        forced_state = ROOM_FORCED.setdefault(room_code, {}).setdefault(target_identity, {})
                        forced_state["mic_before"] = target_member.mic_on
                        forced_state["mic"] = True
                    else:
                        forced_state = ROOM_FORCED.get(room_code, {}).get(target_identity, {})
                        forced_state.pop("mic", None)
                        forced_state.pop("mic_before", None)
                        if not forced_state:
                            ROOM_FORCED.get(room_code, {}).pop(target_identity, None)
                    for affected_member in affected:
                        if forcing:
                            if not affected_member.host_muted:
                                affected_member.mic_on_before_force = affected_member.mic_on
                            affected_member.host_muted = True
                            affected_member.mic_on = False
                            await affected_member.send({"type": "mic-force-off"})
                            await broadcast(room_code, {
                                "type": "peer-mic-state", "id": affected_member.client_id,
                                "on": False, "forced": True,
                            }, exclude=affected_member.client_id)
                        else:
                            restored = bool(affected_member.mic_on_before_force)
                            affected_member.host_muted = False
                            affected_member.mic_on = restored
                            affected_member.mic_on_before_force = None
                            await affected_member.send({"type": "mic-unmuted", "on": restored})
                            await broadcast(room_code, {
                                "type": "peer-mic-state", "id": affected_member.client_id,
                                "on": restored, "forced": False,
                            }, exclude=affected_member.client_id)
                        if use_livekit:
                            try:
                                from routes.livekit import set_livekit_media_muted
                                await set_livekit_media_muted(
                                    room_code, affected_member.client_id,
                                    mic_muted=not affected_member.mic_on,
                                )
                            except Exception as exc:
                                print(f"[meetly] failed to enforce LiveKit microphone restriction: {exc}")
                            try:
                                from routes.livekit import set_livekit_publish_allowed
                                await set_livekit_publish_allowed(
                                    room_code, affected_member.client_id,
                                    allowed=not _has_forced_media(room_code, target_identity),
                                )
                            except Exception as exc:
                                print(f"[meetly] failed to update LiveKit publish permission: {exc}")

            elif mtype == "disable-cam":
                # Host camera toggle, mirrored on the mute-mic semantics above.
                if not member.is_owner:
                    continue
                target_id = data.get("target_id")
                if not isinstance(target_id, str):
                    continue
                target_member = room_members.get(target_id)
                if target_member and target_id != client_id and _can_host_act_on(member, target_member):
                    target_identity = _member_identity(target_member)
                    affected = _identity_members(room_code, target_identity)
                    forcing = not target_member.host_cam_off
                    if forcing:
                        forced_state = ROOM_FORCED.setdefault(room_code, {}).setdefault(target_identity, {})
                        forced_state["cam_before"] = target_member.cam_on
                        forced_state["cam"] = True
                    else:
                        forced_state = ROOM_FORCED.get(room_code, {}).get(target_identity, {})
                        forced_state.pop("cam", None)
                        forced_state.pop("cam_before", None)
                        if not forced_state:
                            ROOM_FORCED.get(room_code, {}).pop(target_identity, None)
                    for affected_member in affected:
                        if forcing:
                            if not affected_member.host_cam_off:
                                affected_member.cam_on_before_force = affected_member.cam_on
                            affected_member.host_cam_off = True
                            affected_member.cam_on = False
                            await affected_member.send({"type": "cam-force-off"})
                            await broadcast(room_code, {
                                "type": "peer-cam-state", "id": affected_member.client_id,
                                "on": False, "forced": True,
                            }, exclude=affected_member.client_id)
                        else:
                            restored = bool(affected_member.cam_on_before_force)
                            affected_member.host_cam_off = False
                            affected_member.cam_on = restored
                            affected_member.cam_on_before_force = None
                            await affected_member.send({"type": "cam-unmuted", "on": restored})
                            await broadcast(room_code, {
                                "type": "peer-cam-state", "id": affected_member.client_id,
                                "on": restored, "forced": False,
                            }, exclude=affected_member.client_id)
                        if use_livekit:
                            try:
                                from routes.livekit import set_livekit_media_muted
                                await set_livekit_media_muted(
                                    room_code, affected_member.client_id,
                                    cam_muted=not affected_member.cam_on,
                                )
                            except Exception as exc:
                                print(f"[meetly] failed to enforce LiveKit camera restriction: {exc}")
                            try:
                                from routes.livekit import set_livekit_publish_allowed
                                await set_livekit_publish_allowed(
                                    room_code, affected_member.client_id,
                                    allowed=not _has_forced_media(room_code, target_identity),
                                )
                            except Exception as exc:
                                print(f"[meetly] failed to update LiveKit publish permission: {exc}")

            elif mtype == "mic-state":
                # A participant toggled their own mic; sync the icon on everyone's
                # tile. A host-applied force-mute is enforced: turning the mic
                # back on is rejected until a host releases it.
                on = bool(data.get("on"))
                if member.host_muted and on:
                    await member.send({"type": "mic-force-off"})
                    continue
                member.mic_on = on
                await broadcast(room_code, {
                    "type": "peer-mic-state", "id": client_id, "on": member.mic_on,
                    "forced": member.host_muted,
                }, exclude=client_id)

            elif mtype == "cam-state":
                # A participant toggled their own camera; sync video/avatar on
                # everyone's tile. Host-enforced camera-off works the same way.
                on = bool(data.get("on"))
                if member.host_cam_off and on:
                    await member.send({"type": "cam-force-off"})
                    continue
                member.cam_on = on
                await broadcast(room_code, {
                    "type": "peer-cam-state", "id": client_id, "on": member.cam_on,
                    "forced": member.host_cam_off,
                }, exclude=client_id)

            elif mtype == "media-ready":
                if not use_livekit:
                    continue
                identity = _member_identity(member)
                try:
                    from routes.livekit import set_livekit_publish_allowed, set_livekit_media_muted
                    await set_livekit_publish_allowed(
                        room_code, client_id, allowed=not _has_forced_media(room_code, identity)
                    )
                    if member.host_muted or member.host_cam_off:
                        await set_livekit_media_muted(
                            room_code, client_id,
                            mic_muted=True if member.host_muted else None,
                            cam_muted=True if member.host_cam_off else None,
                        )
                except Exception as exc:
                    print(f"[meetly] failed to apply LiveKit media restrictions: {exc}")
                await member.send({"type": "media-ready-ack"})

            elif mtype == "refresh-turn":
                if use_livekit:
                    continue
                revoke_turn_ticket(member.turn_ticket)
                member.turn_ticket = issue_turn_ticket(room_code)
                await member.send({"type": "turn-ticket", "ticket": member.turn_ticket})

            elif mtype == "screen-share-state":
                # P2P only: LiveKit publishes screen share as a separate SFU
                # track and does not use this roster flag.
                if use_livekit:
                    continue
                member.screen_sharing = bool(data.get("on"))
                await broadcast(room_code, {
                    "type": "screen-share-state", "id": client_id,
                    "on": member.screen_sharing,
                }, exclude=client_id)

            elif mtype == "spotlight":
                # Host spotlights a participant as the main tile for EVERYONE (target_id=None clears)
                if not member.is_owner:
                    continue
                target_id = data.get("target_id")
                if target_id is not None and (not isinstance(target_id, str) or target_id not in room_members):
                    target_id = None
                SPOTLIGHTS[room_code] = target_id
                await broadcast(room_code, {"type": "spotlight-update", "id": target_id})

            elif mtype == "hand-raise":
                # Sticky until lowered or the member leaves; included in the
                # roster so late joiners see who already has a hand up.
                member.hand_raised = bool(data.get("on"))
                await broadcast(room_code, {
                    "type": "peer-hand-state", "id": client_id, "on": member.hand_raised
                }, exclude=client_id)

            elif mtype == "reaction":
                # One-off emoji reaction (thumbs up, clap, etc). Never stored;
                # purely a live, ephemeral broadcast.
                emoji = str(data.get("emoji") or "").strip()[:8]
                if not emoji:
                    continue
                await broadcast(room_code, {
                    "type": "reaction", "from": client_id, "name": member.name, "emoji": emoji,
                }, exclude=client_id)

            elif mtype == "leave":
                break

    except WebSocketDisconnect:
        pass
    finally:
        # If this connection was already replaced by a newer connection from the
        # same user/guest, it was removed above. Do not remove or notify peers
        # about anything again.
        is_current_connection = room_members.get(client_id) is member
        if is_current_connection:
            room_members.pop(client_id, None)
            revoke_turn_ticket(member.turn_ticket)
            if use_livekit:
                try:
                    from routes.livekit import remove_livekit_participant
                    await remove_livekit_participant(room_code, client_id)
                except Exception as exc:
                    print(f"[meetly] failed to remove disconnected LiveKit participant: {exc}")

        if is_current_connection and ROOMS.get(room_code) is room_members and not room_members:
            ROOMS.pop(room_code, None)
            SPOTLIGHTS.pop(room_code, None)
            _clear_room_state(room_code)
        elif is_current_connection and ROOMS.get(room_code) is room_members:
            # If the room's spotlighted member just left, clear it for everyone
            # rather than leaving a stale reference (this previously only
            # happened on kick, not on a normal leave/disconnect).
            if SPOTLIGHTS.get(room_code) == client_id:
                SPOTLIGHTS[room_code] = None
                await broadcast(room_code, {"type": "spotlight-update", "id": None})

            # If a host just left, hand host rights to someone still here so
            # the room isn't left without anyone able to moderate. This covers
            # both the original creator and a promoted successor: if the
            # creator has already left, the successor may be the sole host.
            # Prefer an already-promoted host; otherwise the longest-present
            # remaining member (dict preserves join order).
            if member.is_owner:
                await _promote_successor(room_code)

            await broadcast(room_code, {"type": "peer-left", "id": client_id}, exclude=client_id)
            await broadcast_peer_count(room_code)
        try:
            await websocket.close()
        except Exception:
            pass

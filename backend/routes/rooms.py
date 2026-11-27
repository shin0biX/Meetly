import secrets
import re
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated, Optional
from collections import defaultdict, deque
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_

from database import get_db
from models import User, Room, ChatMessage
from routes.auth import get_current_user, get_optional_user
from routes.realtime import verify_guest_token
from config import MAX_ROOMS_PER_USER

router = APIRouter(prefix="/rooms", tags=["rooms"])

# Lightweight per-user room creation limiter. This is intentionally separate
# from authentication rate limiting because room creation is an authenticated
# resource-consuming operation. For multi-instance deployments this should be
# moved to a shared store such as Redis.
ROOM_CREATION_LIMIT = 10
ROOM_CREATION_WINDOW = timedelta(hours=1)
MAX_ROOM_RATE_KEYS = 10000
_room_creation_attempts: dict[int, deque[datetime]] = defaultdict(deque)
_last_room_rate_cleanup: Optional[datetime] = None


def check_room_creation_rate_limit(user_id: int) -> None:
    global _last_room_rate_cleanup
    now = datetime.now(timezone.utc)
    attempts = _room_creation_attempts[user_id]
    cutoff = now - ROOM_CREATION_WINDOW
    while attempts and attempts[0] <= cutoff:
        attempts.popleft()
    if len(_room_creation_attempts) > 4096 and (
        _last_room_rate_cleanup is None or now - _last_room_rate_cleanup >= ROOM_CREATION_WINDOW
    ):
        _last_room_rate_cleanup = now
        for uid, seen in list(_room_creation_attempts.items()):
            if uid != user_id and (not seen or seen[-1] <= cutoff):
                _room_creation_attempts.pop(uid, None)
    if len(_room_creation_attempts) >= MAX_ROOM_RATE_KEYS:
        for uid in _room_creation_attempts:
            if uid != user_id:
                _room_creation_attempts.pop(uid, None)
                break
    if len(attempts) >= ROOM_CREATION_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Room creation limit exceeded. Please try again later.",
        )
    attempts.append(now)


class RoomCreate(BaseModel):
    name: str = Field(default="", max_length=60)
    code: Optional[str] = Field(default=None, max_length=64)  # if omitted, generate one


class RoomOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    code: str
    name: str
    owner_id: int
    is_owner: Optional[bool] = None


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    text: str
    username: str
    created_at: Optional[datetime] = None
    is_private: bool = False
    to_name: Optional[str] = None
    is_self: bool = False # recipient display name, only set for DMs


def generate_room_code() -> str:
    """Generate a high-entropy, lowercase hexadecimal room access code (128 bits)."""
    return secrets.token_hex(16)


ROOM_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


# Creating a room REQUIRES being logged in
@router.post("/", response_model=RoomOut, status_code=201)
def create_room(
    request: RoomCreate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    check_room_creation_rate_limit(user.id)
    if db.query(Room).filter(Room.owner_id == user.id).count() >= MAX_ROOMS_PER_USER:
        raise HTTPException(status_code=429, detail="Room limit reached. Delete an unused room first.")
    name = (request.name or "").strip() or f"{user.username}'s room"
    code = (request.code or "").strip().lower()
    if not code:
        code = generate_room_code()
    if not ROOM_CODE_PATTERN.fullmatch(code):
        raise HTTPException(status_code=400, detail="Room code must be 6-64 characters and contain only letters, numbers, hyphens, and underscores")
    if db.query(Room).filter(Room.code == code).first():
        raise HTTPException(status_code=400, detail="Room code already in use")

    # Rooms are private by default
    room = Room(code=code, name=name[:60], owner_id=user.id, is_public=False)
    db.add(room)
    try:
        db.commit()
    except IntegrityError:
        # Another request can claim the same custom code between our lookup
        # and insert. Return the same client error instead of a 500.
        db.rollback()
        raise HTTPException(status_code=400, detail="Room code already in use")
    db.refresh(room)
    return RoomOut(
        id=room.id,
        code=room.code,
        name=room.name,
        owner_id=room.owner_id,
        is_owner=True
    )


# Listing personal rooms REQUIRES being logged in
@router.get("/", response_model=list[RoomOut])
def list_rooms(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    # Only return rooms owned by the logged-in user
    rooms = (
        db.query(Room)
        .filter(Room.owner_id == user.id)
        .order_by(Room.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [
        RoomOut(
            id=r.id,
            code=r.code,
            name=r.name,
            owner_id=r.owner_id,
            is_owner=True
        )
        for r in rooms
    ]


@router.delete("/{code}", status_code=204)
async def delete_room(
    code: str,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    code = code.strip().lower()
    room = db.query(Room).filter(Room.code == code).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if room.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Only the room owner can delete this room")

    from routes.realtime import ROOMS, SPOTLIGHTS, _clear_room_state
    from routes.turn import revoke_turn_ticket
    members = list(ROOMS.get(code, {}).values())
    ROOMS.pop(code, None)
    SPOTLIGHTS.pop(code, None)
    _clear_room_state(code)
    for member in members:
        revoke_turn_ticket(member.turn_ticket)
        try:
            await member.websocket.close(code=4404, reason="Room deleted")
        except Exception:
            pass
        try:
            from routes.livekit import remove_livekit_participant
            await remove_livekit_participant(code, member.client_id)
        except Exception as exc:
            print(f"[meetly] failed to remove LiveKit participant for deleted room: {exc}")
    db.delete(room)
    db.commit()
    return Response(status_code=204)


@router.delete("/{code}/messages", status_code=204)
def clear_room_messages(
    code: str,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    code = code.strip().lower()
    room = db.query(Room).filter(Room.code == code).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if room.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Only the room owner can clear chat history")
    db.query(ChatMessage).filter(ChatMessage.room_id == room.id).delete(synchronize_session=False)
    db.commit()
    return Response(status_code=204)


# Getting room details to join allows BOTH logged-in users and guests
@router.get("/{code}", response_model=RoomOut)
def get_room(
    code: str,
    user: Annotated[Optional[User], Depends(get_optional_user)],
    db: Annotated[Session, Depends(get_db)],
):
    code = code.strip().lower()
    room = db.query(Room).filter(Room.code == code).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    
    is_owner = bool(user and user.id == room.owner_id)
    return RoomOut(
        id=room.id,
        code=room.code,
        name=room.name,
        owner_id=room.owner_id,
        is_owner=is_owner
    )


# Fetching chat messages in a room allows BOTH logged-in users and guests.
# guest_name identifies a guest's own DMs across reconnects (their client_id
# changes every time, but the display name is the only stable handle they have).
@router.get("/{code}/messages", response_model=list[MessageOut])
def room_messages(
    code: str,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    authorization: Optional[str] = Header(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    code = code.strip().lower()
    room = db.query(Room).filter(Room.code == code).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    # Guests must prove identity with a signed room-bound credential. A raw
    # guest ID is never accepted as authorization. Requiring this also prevents
    # an unauthenticated visitor from reading persisted room chat before they
    # have actually joined the meeting.
    verified_guest_id = None
    if user is None:
        if not authorization:
            raise HTTPException(status_code=401, detail="Meeting authentication required")
        scheme, _, guest_token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not guest_token:
            raise HTTPException(status_code=401, detail="Invalid guest authentication")
        claims = verify_guest_token(guest_token, code)
        if claims is None:
            raise HTTPException(status_code=401, detail="Invalid guest token")
        verified_guest_id = claims["gid"]

    # Chat history is a room-member resource, not merely a resource protected
    # by knowing the room code. The caller must currently be present in the
    # authoritative WebSocket roster. This also prevents an old guest token or
    # a logged-in user who never joined from reading private chat history.
    from routes.realtime import ROOMS
    # Snapshot the roster: this synchronous endpoint runs in a threadpool
    # while WebSocket tasks mutate the dictionary on the event-loop thread.
    active_members = list(ROOMS.get(code, {}).copy().values())
    if user is not None:
        is_active_member = any(not m.dead and m.user_id == user.id for m in active_members)
    else:
        is_active_member = any(not m.dead and m.guest_id == verified_guest_id for m in active_members)
    if not is_active_member:
        raise HTTPException(status_code=403, detail="Active meeting membership required")

    # Apply DM visibility in SQL. The previous keyset scan was correct but
    # could walk an entire room of other people's private messages before
    # finding one visible row, making history requests increasingly expensive.
    visibility = [
        ChatMessage.is_private.is_(False),
        ChatMessage.is_private.is_(None),  # legacy rows before the DM columns
    ]
    if user is not None:
        visibility.extend([
            ChatMessage.user_id == user.id,
            ChatMessage.recipient_user_id == user.id,
        ])
    if verified_guest_id:
        visibility.extend([
            ChatMessage.sender_guest_id == verified_guest_id,
            ChatMessage.recipient_guest_id == verified_guest_id,
        ])

    messages = (
        db.query(ChatMessage)
        .outerjoin(User, ChatMessage.user_id == User.id)
        .filter(ChatMessage.room_id == room.id, or_(*visibility))
        .order_by(ChatMessage.id.desc())
        .limit(limit)
        .all()
    )
    result = []
    for m in messages:
        # created_at is stored as naive UTC in SQLite; mark it timezone-aware so
        # the frontend's new Date(...) converts it to the viewer's local time
        # instead of misreading UTC as local time (the old chat-time bug).
        ts = m.created_at
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        result.append(
            MessageOut(
                id=m.id,
                text=m.text,
                username=m.sender_name or (m.user.username if m.user else "Guest"),
                created_at=ts,
                is_private=bool(m.is_private),
                to_name=m.recipient_name if m.is_private else None,
                is_self=(
                    (user is not None and m.user_id == user.id)
                    or (user is None and verified_guest_id is not None and m.sender_guest_id == verified_guest_id)
                ),
            )
        )
    return list(reversed(result))

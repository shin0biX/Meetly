from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, Text, Index
from sqlalchemy.orm import relationship
from datetime import datetime, timezone
from database import Base


def utcnow():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, nullable=False, index=True)
    email = Column(String, unique=True, nullable=False)
    full_name = Column(String, nullable=True)
    hashed_password = Column(String, nullable=False)
    # Increment to invalidate all previously issued JWTs for this user.
    token_version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=utcnow)

    owned_rooms = relationship("Room", back_populates="owner")
    messages = relationship("ChatMessage", back_populates="user", foreign_keys="ChatMessage.user_id")


class UserSession(Base):
    __tablename__ = "user_sessions"
    id = Column(String(36), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    revoked_at = Column(DateTime, nullable=True)


class LiveKitRevocation(Base):
    __tablename__ = "livekit_revocations"
    __table_args__ = (
        Index("ix_livekit_revocations_room_identity", "room_code", "identity", unique=True),
    )
    id = Column(Integer, primary_key=True)
    room_code = Column(String(64), nullable=False)
    identity = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    token_hash = Column(String(64), unique=True, nullable=False, index=True)
    session_id = Column(String(36), ForeignKey("user_sessions.id"), nullable=True, index=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    expires_at = Column(DateTime, nullable=False)
    revoked = Column(Boolean, nullable=False, default=False)
    original_session_start = Column(DateTime, nullable=False, default=utcnow)
    user_agent = Column(String, nullable=True)
    ip_address = Column(String, nullable=True)

    user = relationship("User")


class Room(Base):
    __tablename__ = "rooms"
    id = Column(Integer, primary_key=True, index=True)
    code = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    is_public = Column(Boolean, default=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow)

    owner = relationship("User", back_populates="owned_rooms")
    messages = relationship("ChatMessage", back_populates="room",
                            cascade="all, delete-orphan")


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_messages_room_id_id", "room_id", "id"),)
    id = Column(Integer, primary_key=True, index=True)
    room_id = Column(Integer, ForeignKey("rooms.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # Nullable for guests
    sender_name = Column(String, nullable=True)  # Stores display name for guests/users
    text = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    # Direct-message fields. NULL/False recipient means a normal room-wide message.
    is_private = Column(Boolean, default=False, nullable=True)
    recipient_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    # Guest identities are random UUIDs generated per browser session. Display
    # names are presentation-only and must never be used for authorization.
    sender_guest_id = Column(String, nullable=True, index=True)
    recipient_guest_id = Column(String, nullable=True, index=True)
    recipient_name = Column(String, nullable=True)

    room = relationship("Room", back_populates="messages")
    user = relationship("User", back_populates="messages", foreign_keys=[user_id])

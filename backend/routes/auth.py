import time
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Annotated, Optional
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_
from passlib.context import CryptContext
from datetime import timedelta, datetime, timezone
from jose import JWTError, jwt

from database import get_db
from models import User, RefreshToken, UserSession
from config import SECRET_KEY, ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES, REFRESH_TOKEN_EXPIRE_DAYS, MAX_SESSION_LIFETIME_DAYS
import secrets
import hashlib

router = APIRouter(prefix="/auth", tags=["auth"])

bcrypt_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_bearer = OAuth2PasswordBearer(tokenUrl="auth/token")
oauth2_bearer_optional = OAuth2PasswordBearer(tokenUrl="auth/token", auto_error=False)


# ---------- In-memory rate limiter (IP-based sliding window) ----------
_rate_store: dict[str, list[float]] = defaultdict(list)
_last_rate_cleanup = 0.0
RATE_LIMIT_WINDOW = 60  # seconds
RATE_LIMIT_MAX_REQUESTS = 15  # max attempts per window
MAX_RATE_STORE_KEYS = 10000


def _rate_limit_check(request: Request) -> None:
    """Raise 429 if the client IP has exceeded the rate limit."""
    global _last_rate_cleanup
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW

    # Prune old entries. Also periodically drop stale IPs entirely so the store
    # doesn't grow without bound from one-off scanners.
    timestamps = _rate_store[client_ip]
    _rate_store[client_ip] = [t for t in timestamps if t > window_start]
    if len(_rate_store) > 4096 and now - _last_rate_cleanup >= RATE_LIMIT_WINDOW:
        _last_rate_cleanup = now
        for ip in [ip for ip, ts in _rate_store.items() if not ts or ts[-1] <= window_start]:
            _rate_store.pop(ip, None)
    if len(_rate_store) >= MAX_RATE_STORE_KEYS:
        # Active-IP floods must not grow memory without bound. Evict the
        # oldest insertion; the limiter is intentionally best-effort in-memory.
        _rate_store.pop(next(iter(_rate_store)), None)

    if len(_rate_store[client_ip]) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again later.",
        )
    _rate_store[client_ip].append(now)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=2, max_length=30)
    email: EmailStr
    full_name: str = Field(default="", max_length=100)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        # bcrypt has a hard 72-byte input limit and rejects NUL bytes. Without
        # this check passlib silently truncated long passwords (so a 73rd
        # character did not change the password) and NUL caused a 500.
        if "\x00" in value:
            raise ValueError("Password cannot contain NUL characters")
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 UTF-8 bytes")
        return value


class UserOut(BaseModel):
    id: int
    username: str
    email: str
    full_name: str

    class Config:
        from_attributes = True


def create_access_token(username: str, user_id: int, token_version: int, session_id: Optional[str] = None) -> str:
    encode = {"sub": username, "id": user_id, "ver": token_version}
    if session_id:
        encode["sid"] = session_id
    expires = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    encode.update({"exp": expires})
    return jwt.encode(encode, SECRET_KEY, algorithm=ALGORITHM)


def _session_is_active(db: Session, session_id: Optional[str], user_id: int) -> bool:
    if not session_id:
        # Legacy access tokens issued before session-wide logout support remain
        # valid until expiry; all newly issued tokens carry a sid.
        return True
    return db.query(UserSession).filter(
        UserSession.id == session_id,
        UserSession.user_id == user_id,
        UserSession.revoked_at == None,
    ).first() is not None


def get_current_user(
    token: Annotated[str, Depends(oauth2_bearer)],
    db: Annotated[Session, Depends(get_db)],
) -> User:
    credentials_exception = HTTPException(
        status_code=401, detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: int | None = payload.get("id")
        if user_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    user = db.query(User).filter(User.id == user_id).first()
    if user is None or payload.get("ver") != user.token_version:
        raise credentials_exception
    if not _session_is_active(db, payload.get("sid"), user.id):
        raise credentials_exception
    return user


def get_optional_user(
    token: Annotated[Optional[str], Depends(oauth2_bearer_optional)],
    db: Annotated[Session, Depends(get_db)],
) -> Optional[User]:
    """Return user if valid token provided, else None without raising 401."""
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: int | None = payload.get("id")
        if user_id is None:
            return None
        user = db.query(User).filter(User.id == user_id).first()
        if user is None or payload.get("ver") != user.token_version:
            return None
        if not _session_is_active(db, payload.get("sid"), user.id):
            return None
        return user
    except (JWTError, ValueError, TypeError):
        return None


# A known bcrypt hash used to burn the same verify() time when a username
# does not exist — otherwise unknown usernames respond measurably faster than
# real ones, which becomes a username-enumeration oracle.
_DUMMY_BCRYPT_HASH = bcrypt_context.hash("meetly-timing-equalizer")


def authenticate_user(db: Session, username: str, password: str) -> User | None:
    # Reject values bcrypt cannot represent before calling passlib. This keeps
    # malformed login input a normal 401 instead of a PasswordValueError 500.
    if "\x00" in password or len(password.encode("utf-8")) > 72:
        return None
    user = db.query(User).filter(User.username == username).first()
    if not user:
        bcrypt_context.verify(password, _DUMMY_BCRYPT_HASH)
        return None
    if not bcrypt_context.verify(password, user.hashed_password):
        return None
    return user


@router.post("/register", response_model=UserOut, status_code=201)
def register(
    request: RegisterRequest,
    db: Annotated[Session, Depends(get_db)],
    http_request: Request,
):
    _rate_limit_check(http_request)

    # Normalize BEFORE the uniqueness checks and the insert. The checks used to
    # run against the raw input while the row was stored stripped, so
    # "  alice  " passed the duplicate check and then blew up on the unique
    # constraint (500), and a whitespace-only name was stored as "".
    username = request.username.strip()
    email = str(request.email).strip()
    full_name = request.full_name.strip()
    if len(username) < 2:
        raise HTTPException(status_code=400, detail="Username must be at least 2 characters")

    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=400, detail="Username already taken")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=400, detail="Email already registered")

    user = User(
        username=username,
        email=email,
        full_name=full_name,
        hashed_password=bcrypt_context.hash(request.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # Lost a race with a concurrent registration for the same username/email.
        db.rollback()
        raise HTTPException(status_code=400, detail="Username or email already registered")
    db.refresh(user)
    return user


def _hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


MAX_REFRESH_TOKENS_PER_SESSION = 20


def create_refresh_token_for_user(user: User, db: Session, *, original_session_start=None, request: Request | None = None, commit: bool = True, session_id: Optional[str] = None) -> str:
    now = datetime.now(timezone.utc)
    original = original_session_start or now
    if original.tzinfo is None:
        original = original.replace(tzinfo=timezone.utc)
    raw_token = secrets.token_urlsafe(64)
    refresh = RefreshToken(
        user_id=user.id,
        token_hash=_hash_refresh_token(raw_token),
        session_id=session_id,
        created_at=now,
        expires_at=now + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
        original_session_start=original,
        revoked=False,
        user_agent=(request.headers.get("user-agent")[:500] if request and request.headers.get("user-agent") else None),
        ip_address=(request.client.host if request and request.client else None),
    )
    # Bound churn within one logical login session as well as pruning old
    # rows. Sequential refreshes should not create thousands of permanent
    # rows during the retention window.
    old_ids = [
        row[0] for row in db.query(RefreshToken.id).filter(
            RefreshToken.user_id == user.id,
            RefreshToken.original_session_start == original,
        ).order_by(RefreshToken.id.desc()).offset(MAX_REFRESH_TOKENS_PER_SESSION - 1).all()
    ]
    if old_ids:
        db.query(RefreshToken).filter(RefreshToken.id.in_(old_ids)).delete(synchronize_session=False)
    db.add(refresh)
    # Retain revoked/expired rows for a replay-detection window, then prune
    # them so frequent logins/refreshes cannot grow the table forever.
    db.query(RefreshToken).filter(
        RefreshToken.user_id == user.id,
        or_(RefreshToken.revoked == True, RefreshToken.expires_at < now),
        RefreshToken.created_at < now - timedelta(days=30),
    ).delete(synchronize_session=False)
    if commit:
        db.commit()
    return raw_token


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=512)


@router.post("/token")
def login(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[Session, Depends(get_db)],
    request: Request,
):
    _rate_limit_check(request)
    user = authenticate_user(db, form_data.username, form_data.password)
    if not user:
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    issued_version = user.token_version
    session_id = secrets.token_hex(16)
    db.add(UserSession(id=session_id, user_id=user.id))
    db.flush()
    refresh_token = create_refresh_token_for_user(
        user, db, request=request, session_id=session_id
    )
    access_token = create_access_token(
        user.username, user.id, user.token_version, session_id=session_id
    )
    # logout-all can commit between authenticate_user() and the refresh-token
    # insert. Re-check the version after the insert: if it changed, revoke the
    # just-created session instead of letting a concurrent login survive the
    # global revocation. If logout-all commits after this check, its UPDATE
    # sees and revokes the new row.
    db.refresh(user)
    if user.token_version != issued_version:
        db.query(RefreshToken).filter(
            RefreshToken.token_hash == _hash_refresh_token(refresh_token)
        ).update({RefreshToken.revoked: True}, synchronize_session=False)
        db.commit()
        raise HTTPException(status_code=401, detail="Session was revoked")
    return {"access_token": access_token, "refresh_token": refresh_token, "token_type": "bearer", "username": user.username}


@router.get("/me", response_model=UserOut)
def me(current_user: Annotated[User, Depends(get_current_user)]):
    return current_user


def _revoke_refresh_family(
    db: Session,
    user_id: int,
    *,
    session_start: Optional[datetime] = None,
    invalidate_access: bool = False,
) -> None:
    """Revoke live refresh tokens belonging to one login session.

    Independent logins have different ``original_session_start`` values and
    must not be revoked because a token from another session was replayed.
    Access-token revocation is user-wide because access JWTs carry the user's
    token_version rather than a session identifier.
    """
    query = db.query(RefreshToken).filter(
        RefreshToken.user_id == user_id,
        RefreshToken.revoked == False,
    )
    if session_start is not None:
        query = query.filter(RefreshToken.original_session_start == session_start)
    query.update({RefreshToken.revoked: True}, synchronize_session=False)
    if invalidate_access:
        db.query(User).filter(User.id == user_id).update(
            {User.token_version: User.token_version + 1},
            synchronize_session=False,
        )
    db.commit()


@router.post("/refresh")
def refresh(payload: RefreshRequest, db: Annotated[Session, Depends(get_db)], request: Request):
    now = datetime.now(timezone.utc)
    stored = db.query(RefreshToken).filter(RefreshToken.token_hash == _hash_refresh_token(payload.refresh_token)).first()
    if not stored:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    session_start = stored.original_session_start.replace(tzinfo=timezone.utc) if stored.original_session_start.tzinfo is None else stored.original_session_start
    if stored.revoked:
        # This token was already rotated once and is being replayed — the
        # classic stolen-credential signal. Kill this login's session family,
        # including already-issued access tokens, so the attacker's copy
        # cannot outrun the legitimate client.
        _revoke_refresh_family(
            db, stored.user_id, session_start=session_start, invalidate_access=True
        )
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    expires_at = stored.expires_at.replace(tzinfo=timezone.utc) if stored.expires_at.tzinfo is None else stored.expires_at
    if expires_at <= now:
        stored.revoked = True; db.commit()
        raise HTTPException(status_code=401, detail="Refresh token expired")
    if now >= session_start + timedelta(days=MAX_SESSION_LIFETIME_DAYS):
        _revoke_refresh_family(
            db, stored.user_id, session_start=session_start, invalidate_access=True
        )
        raise HTTPException(status_code=401, detail="Session has exceeded maximum lifetime")
    user = db.query(User).filter(User.id == stored.user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    session_id = stored.session_id
    if session_id:
        if not _session_is_active(db, session_id, user.id):
            _revoke_refresh_family(db, user.id, session_start=session_start)
            raise HTTPException(status_code=401, detail="Session has been revoked")
    else:
        # Upgrade a legacy refresh family to session-aware logout semantics.
        session_id = secrets.token_hex(16)
        db.add(UserSession(id=session_id, user_id=user.id))
        db.flush()
        stored.session_id = session_id

    # Claim the token atomically. Two concurrent refreshes used to both read
    # revoked=False, both mark it revoked, and both mint a valid replacement —
    # defeating single-use rotation. The conditional UPDATE lets SQLite
    # serialize the claim so exactly one request can win.
    claimed = db.query(RefreshToken).filter(
        RefreshToken.id == stored.id,
        RefreshToken.revoked == False,
    ).update({RefreshToken.revoked: True, RefreshToken.session_id: session_id}, synchronize_session=False)
    if claimed != 1:
        db.commit()
        _revoke_refresh_family(
            db, stored.user_id, session_start=session_start, invalidate_access=True
        )
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    # Insert the replacement in the same transaction as the claim. If this
    # commit fails, the old token is not silently burned without a successor.
    new_refresh = create_refresh_token_for_user(
        user, db, original_session_start=session_start, request=request,
        commit=False, session_id=session_id,
    )
    access_token = create_access_token(
        user.username, user.id, user.token_version, session_id=session_id
    )
    db.commit()
    return {"access_token": access_token, "refresh_token": new_refresh, "token_type": "bearer", "username": user.username}


@router.post("/logout")
def logout(payload: RefreshRequest, db: Annotated[Session, Depends(get_db)]):
    stored = db.query(RefreshToken).filter(RefreshToken.token_hash == _hash_refresh_token(payload.refresh_token)).first()
    if not stored:
        raise HTTPException(status_code=400, detail="Invalid refresh token")
    session_start = stored.original_session_start.replace(tzinfo=timezone.utc) if stored.original_session_start.tzinfo is None else stored.original_session_start
    if stored.session_id:
        db.query(UserSession).filter(
            UserSession.id == stored.session_id,
            UserSession.user_id == stored.user_id,
            UserSession.revoked_at == None,
        ).update({UserSession.revoked_at: datetime.now(timezone.utc)}, synchronize_session=False)
    # Revoke the whole login session, not just the row we read. A concurrent
    # /auth/refresh may already have rotated this token; revoking only the old
    # row left the child refresh token active after a successful logout.
    _revoke_refresh_family(db, stored.user_id, session_start=session_start)
    return {"detail": "Logged out"}


@router.post("/logout-all")
def logout_all(current_user: Annotated[User, Depends(get_current_user)], db: Annotated[Session, Depends(get_db)]):
    # Atomic SQL increment: two concurrent logout-all calls used to load the
    # same version and both write the same value, allowing a login minted
    # between them to keep a still-valid access token.
    db.query(User).filter(User.id == current_user.id).update(
        {User.token_version: User.token_version + 1},
        synchronize_session=False,
    )
    db.query(RefreshToken).filter(RefreshToken.user_id == current_user.id, RefreshToken.revoked == False).update({RefreshToken.revoked: True}, synchronize_session=False)
    db.query(UserSession).filter(
        UserSession.user_id == current_user.id,
        UserSession.revoked_at == None,
    ).update({UserSession.revoked_at: datetime.now(timezone.utc)}, synchronize_session=False)
    db.commit()
    return {"detail": "All sessions have been invalidated"}


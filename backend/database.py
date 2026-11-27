from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base
from pathlib import Path
import os

Base = declarative_base()

# Store DB next to the backend (gitignored). Tests and tooling can point at an
# isolated database without touching the developer's real Meetly data.
DB_PATH = Path(os.environ.get("MEETLY_DB_PATH") or (Path(__file__).resolve().parent / "meetly.db"))
DATABASE_URL = os.environ.get("MEETLY_DATABASE_URL") or f"sqlite:///{DB_PATH}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


from sqlalchemy import event

@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record):
    """WAL journaling + busy timeout. Without these, a chat write from the
    WebSocket path racing a REST request could fail with 'database is locked'
    (chat persist treats it as non-fatal, so messages were silently dropped).
    WAL also unblocks concurrent readers during a write."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def run_migrations():
    """Lightweight migrations for schema changes that `create_all` can't apply
    to existing tables. Additive columns and nullable-rebuilds live here."""
    insp = inspect(engine)
    if "refresh_tokens" in insp.get_table_names():
        refresh_cols = {c["name"] for c in insp.get_columns("refresh_tokens")}
        if "session_id" not in refresh_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE refresh_tokens ADD COLUMN session_id VARCHAR"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_refresh_tokens_session_id ON refresh_tokens (session_id)"))
            print("migration: added refresh_tokens.session_id")
    if "rooms" in insp.get_table_names():
        with engine.begin() as conn:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_rooms_owner_id ON rooms (owner_id)"))
    # User token version is additive and invalidates all existing JWTs when bumped.
    if "users" in insp.get_table_names():
        user_cols = {c["name"] for c in insp.get_columns("users")}
        if "token_version" not in user_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1"))
            print("migration: added users.token_version")

    if "chat_messages" not in insp.get_table_names():
        return

    cols = {c["name"] for c in insp.get_columns("chat_messages")}
    with engine.begin() as conn:
        # 1) Add sender_name if missing
        if "sender_name" not in cols:
            conn.execute(text("ALTER TABLE chat_messages ADD COLUMN sender_name VARCHAR"))
            print("migration: added chat_messages.sender_name")

        # 2) user_id must be nullable for guests. SQLite can't ALTER a NOT NULL
        #    column, so rebuild the table preserving existing rows.
        col_info = {c["name"]: c for c in insp.get_columns("chat_messages")}
        # Re-inspect after the ALTER above
        insp2 = inspect(engine)
        col_info = {c["name"]: c for c in insp2.get_columns("chat_messages")}
        user_id_notnull = col_info["user_id"].get("nullable") is False
        if user_id_notnull:
            conn.execute(text("""
                CREATE TABLE chat_messages_new (
                    id INTEGER NOT NULL,
                    room_id INTEGER NOT NULL,
                    user_id INTEGER,
                    sender_name VARCHAR,
                    text TEXT NOT NULL,
                    created_at DATETIME,
                    PRIMARY KEY (id),
                    FOREIGN KEY(room_id) REFERENCES rooms (id),
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
            """))
            conn.execute(text("""
                INSERT INTO chat_messages_new (id, room_id, user_id, sender_name, text, created_at)
                SELECT id, room_id, user_id, sender_name, text, created_at FROM chat_messages
            """))
            conn.execute(text("DROP TABLE chat_messages"))
            conn.execute(text("ALTER TABLE chat_messages_new RENAME TO chat_messages"))
            print("migration: rebuilt chat_messages (user_id nullable, + sender_name)")

        # 3) Direct-message columns (all nullable additive columns; SQLite
        #    allows plain ADD COLUMN for these since no NOT NULL is involved)
        insp3 = inspect(engine)
        cols3 = {c["name"] for c in insp3.get_columns("chat_messages")}
        if "is_private" not in cols3:
            conn.execute(text("ALTER TABLE chat_messages ADD COLUMN is_private BOOLEAN"))
            print("migration: added chat_messages.is_private")
        if "recipient_user_id" not in cols3:
            conn.execute(text("ALTER TABLE chat_messages ADD COLUMN recipient_user_id INTEGER"))
            print("migration: added chat_messages.recipient_user_id")
        if "recipient_name" not in cols3:
            conn.execute(text("ALTER TABLE chat_messages ADD COLUMN recipient_name VARCHAR"))
            print("migration: added chat_messages.recipient_name")

        # 4) Stable guest identities for private-message authorization.
        # Existing rows remain readable, but legacy guest DMs without IDs are
        # intentionally not attributed to a newly joined guest with the same name.
        insp4 = inspect(engine)
        cols4 = {c["name"] for c in insp4.get_columns("chat_messages")}
        if "sender_guest_id" not in cols4:
            conn.execute(text("ALTER TABLE chat_messages ADD COLUMN sender_guest_id VARCHAR"))
            print("migration: added chat_messages.sender_guest_id")
        if "recipient_guest_id" not in cols4:
            conn.execute(text("ALTER TABLE chat_messages ADD COLUMN recipient_guest_id VARCHAR"))
            print("migration: added chat_messages.recipient_guest_id")

        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_messages_room_id_id ON chat_messages (room_id, id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_messages_sender_guest_id ON chat_messages (sender_guest_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_messages_recipient_guest_id ON chat_messages (recipient_guest_id)"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

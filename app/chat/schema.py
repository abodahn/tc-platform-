"""Chat tables. Additive + idempotent (SQLite and PostgreSQL); called from init_db."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_threads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL DEFAULT 'direct',    -- direct | group
    title        TEXT,                              -- groups only (optional)
    pair_key     TEXT UNIQUE,                       -- direct: 'a|b' (sorted usernames)
    created_by   TEXT NOT NULL,
    created_at   TEXT,
    last_msg_id  INTEGER,
    last_msg_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_chat_threads_last ON chat_threads(last_msg_at);
CREATE TABLE IF NOT EXISTS chat_members (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id     INTEGER NOT NULL,
    username      TEXT NOT NULL,
    joined_at     TEXT,
    last_read_id  INTEGER NOT NULL DEFAULT 0,
    left_at       TEXT,
    from_id       INTEGER NOT NULL DEFAULT 0,       -- added later: sees only ids above this
    UNIQUE (thread_id, username)
);
CREATE INDEX IF NOT EXISTS ix_chat_members_user ON chat_members(username, left_at);
CREATE TABLE IF NOT EXISTS chat_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id   INTEGER NOT NULL,
    sender      TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'text',       -- text | share | system
    body        TEXT,
    ref_kind    TEXT,                               -- share: pr | ticket
    ref_id      INTEGER,
    ref_label   TEXT,                               -- share: number + status, never a title
    created_at  TEXT,
    deleted_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_chat_messages_thread ON chat_messages(thread_id, id);
CREATE INDEX IF NOT EXISTS ix_chat_messages_sender ON chat_messages(sender, created_at);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    try:   # tables made before from_id existed
        conn.execute("SELECT from_id FROM chat_members LIMIT 1").fetchall()
    except Exception:
        conn.rollback()
        try:
            conn.execute("ALTER TABLE chat_members ADD COLUMN from_id INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        except Exception:
            conn.rollback()

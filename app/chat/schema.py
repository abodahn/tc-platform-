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
    deleted_at  TEXT,
    reply_to    INTEGER                             -- the message this one answers (same thread)
);
CREATE INDEX IF NOT EXISTS ix_chat_messages_thread ON chat_messages(thread_id, id);
CREATE INDEX IF NOT EXISTS ix_chat_messages_sender ON chat_messages(sender, created_at);
CREATE TABLE IF NOT EXISTS chat_files (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id    INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    uploader     TEXT NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,                     -- from the bytes, never the browser's claim
    kind         TEXT NOT NULL,                     -- image | file | audio
    size         INTEGER NOT NULL DEFAULT 0,
    width        INTEGER,                           -- images: for the bubble's aspect ratio
    height       INTEGER,
    content_b64  TEXT,                              -- '' once the message is deleted
    thumb_b64    TEXT,
    created_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_chat_files_msg ON chat_files(message_id);
CREATE INDEX IF NOT EXISTS ix_chat_files_up ON chat_files(uploader, created_at);
CREATE TABLE IF NOT EXISTS chat_reactions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,  -- also the poll's change cursor (rx)
    thread_id    INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    username     TEXT NOT NULL,
    emoji        TEXT NOT NULL DEFAULT '',          -- '' = taken back (still a change to deliver)
    created_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_chat_reactions_thread ON chat_reactions(thread_id, id);
CREATE INDEX IF NOT EXISTS ix_chat_reactions_msg ON chat_reactions(message_id);
"""


def _add_column(conn, table, col, ddl):
    try:
        conn.execute("SELECT %s FROM %s LIMIT 1" % (col, table)).fetchall()
    except Exception:
        conn.rollback()
        try:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
            conn.commit()
        except Exception:
            conn.rollback()


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    # tables made before these columns existed
    _add_column(conn, "chat_members", "from_id", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "chat_messages", "reply_to", "INTEGER")
    _add_column(conn, "chat_messages", "mentions", "TEXT")       # JSON list of usernames
    _add_column(conn, "chat_members", "muted_until", "TEXT")     # NULL = not muted
    _add_column(conn, "chat_files", "duration", "INTEGER")       # voice messages: seconds (display only)

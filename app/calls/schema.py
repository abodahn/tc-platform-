"""Calls tables. Additive + idempotent (SQLite and PostgreSQL); called from init_db."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_rooms (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL UNIQUE,
    created_by    TEXT NOT NULL,
    mode          TEXT NOT NULL DEFAULT 'video',     -- video | audio
    context_kind  TEXT,                              -- e.g. pr | ticket (optional)
    context_ref   TEXT,
    context_label TEXT,
    status        TEXT NOT NULL DEFAULT 'ringing',   -- ringing | active | ended
    created_at    TEXT,
    started_at    TEXT,
    ended_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_call_rooms_status ON call_rooms(status);
CREATE TABLE IF NOT EXISTS call_members (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id     INTEGER NOT NULL,
    username    TEXT NOT NULL,
    invited_by  TEXT,
    state       TEXT NOT NULL DEFAULT 'invited',     -- invited | joined | left | declined | missed
    invited_at  TEXT,
    joined_at   TEXT,
    left_at     TEXT,
    last_seen   TEXT,
    UNIQUE (room_id, username)
);
CREATE INDEX IF NOT EXISTS ix_call_members_user ON call_members(username, state);
CREATE TABLE IF NOT EXISTS call_signals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id     INTEGER NOT NULL,
    from_user   TEXT NOT NULL,
    to_user     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT,
    created_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_call_signals_to ON call_signals(room_id, to_user, id);
CREATE INDEX IF NOT EXISTS ix_call_signals_at ON call_signals(created_at);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()

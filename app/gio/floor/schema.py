"""
Garments IO / floor lane — its own tables only (additive, idempotent).

gio_floor_displays    a TV on the floor: a secret link token + what it plays.
gio_floor_line_alias  the maintenance register writes free text in mnt_machines.line_no
                      ("L1", "Hall A / 3"); this maps such a code to production_lines.id
                      so a machine stop reaches the right line and supervisor.
"""
import json
import secrets

from app.gio import core

SCHEMA = """
CREATE TABLE IF NOT EXISTS gio_floor_displays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token TEXT UNIQUE NOT NULL,            -- secrets.token_urlsafe; the TV link
    playlist_json TEXT,                    -- {"screens": [...], "line_id": n|null}
    lang TEXT DEFAULT 'en',
    active INTEGER DEFAULT 1,
    last_seen_at TEXT,
    created_by TEXT, created_at TEXT,
    revoked_by TEXT, revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS gio_floor_line_alias (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias TEXT UNIQUE NOT NULL,            -- normalised (lower, single spaces) machine line code
    line_id INTEGER NOT NULL,              -- production_lines.id
    created_by TEXT, created_at TEXT, updated_at TEXT
);
"""

# Demo: the maintenance demo machines sit on "L1", "L2", "C1", "F1".
_DEMO_ALIAS = (("l1", "sewing line 1"), ("l2", "sewing line 2"), ("c1", "cutting line a"),
               ("f1", "finishing line"))


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    if not core.demo_allowed():
        return
    now = core.now_utc()
    if not conn.execute("SELECT COUNT(*) AS c FROM gio_floor_line_alias").fetchone()["c"]:
        names = {" ".join((r["name"] or "").split()).lower(): r["id"]
                 for r in conn.execute("SELECT id, name FROM production_lines").fetchall()}
        for alias, name in _DEMO_ALIAS:
            if name in names:
                conn.execute("INSERT INTO gio_floor_line_alias (alias, line_id, created_by, created_at, "
                             "updated_at) VALUES (?,?,?,?,?)", (alias, names[name], "seed", now, now))
    if not conn.execute("SELECT COUNT(*) AS c FROM gio_floor_displays").fetchone()["c"]:
        conn.execute("INSERT INTO gio_floor_displays (name, token, playlist_json, lang, active, "
                     "created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                     ("Demo TV - whole floor", secrets.token_urlsafe(24),
                      json.dumps({"screens": ["line", "bottleneck", "quality", "machines", "packing"],
                                  "line_id": None}), "en", 1, "seed", now))
    conn.commit()

"""Every unhandled error gets a CODE, shown to the person on the 500 page.

Owner, 2026-12-10: a 500 on the live site left nothing anyone could read —
the traceback went to a file on Render's throw-away disk and to an email. Now
each error is kept in the database under a code that stays the same for the
same fault (exception type + the app line it came from), so a user can read
the code off the screen, and the admin page lists every code with its cause,
how often it happened, and the fix — exportable as the "problems sheet".
"""
import hashlib
import traceback as _tb

from app.db import get_db, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_errors (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    created_at  TEXT,
    method      TEXT,
    path        TEXT,
    username    TEXT,
    exc_type    TEXT,
    message     TEXT,
    where_at    TEXT,
    traceback   TEXT
);
CREATE INDEX IF NOT EXISTS ix_app_errors_code ON app_errors(code, id);
CREATE TABLE IF NOT EXISTS app_error_fixes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    status      TEXT DEFAULT 'open',
    cause       TEXT,
    fix         TEXT,
    updated_by  TEXT,
    updated_at  TEXT
);
"""

STATUSES = ("open", "fixed", "ignored")


def ensure_schema(conn):
    """Additive + idempotent (SQLite and PostgreSQL). Called from init_db."""
    conn.executescript(SCHEMA)
    conn.commit()


def where_of(exc):
    """The innermost frame inside the app: the line a fix starts from."""
    frames = _tb.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    # app/db.py is the SQL wrapper every query passes through: the fault is its caller
    ours = [f for f in frames if "/app/" in f.filename.replace("\\", "/")
            and "/site-packages/" not in f.filename.replace("\\", "/")
            and not f.filename.replace("\\", "/").endswith("/app/db.py")]
    f = (ours or frames or [None])[-1]
    if f is None:
        return ""
    fn = f.filename.replace("\\", "/")
    fn = fn[fn.rfind("/app/") + 1:] if "/app/" in fn else fn.rsplit("/", 1)[-1]
    return "%s:%s in %s" % (fn, f.lineno, f.name)


def code_of(exc):
    """Same fault -> same code: exception type + the app function it came from.
    The line number is left out so an unrelated edit above it keeps the code."""
    w = where_of(exc).split(":")[0] + ":" + where_of(exc).rsplit(" in ", 1)[-1]
    h = hashlib.sha1(("%s|%s" % (type(exc).__name__, w)).encode("utf-8")).hexdigest()
    return "E-" + h[:5].upper()


def record(exc, method="", path="", username=""):
    """Keep the error; return its code. Never raises — this runs inside the 500 handler."""
    code = code_of(exc)
    try:
        conn = get_db()
        try:
            # on PostgreSQL this is the request's shared connection, possibly in a
            # failed transaction; the request's own writes are lost either way
            conn.rollback()
            conn.execute(
                "INSERT INTO app_errors (code, created_at, method, path, username, exc_type, "
                "message, where_at, traceback) VALUES (?,?,?,?,?,?,?,?,?)",
                (code, utcnow(), (method or "")[:10], (path or "")[:300], (username or "")[:80],
                 type(exc).__name__, str(exc)[:1000], where_of(exc)[:300],
                 "".join(_tb.format_exception(type(exc), exc, exc.__traceback__))[-20000:]))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — a broken DB must not hide the original error page
        pass
    return code


def summary():
    """One row per code, newest first, with its fix note."""
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT code, COUNT(*) n, MIN(created_at) first_at, MAX(created_at) last_at, "
            "MAX(id) last_id FROM app_errors GROUP BY code ORDER BY MAX(id) DESC").fetchall()]
        fixes = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM app_error_fixes").fetchall()}
        for r in rows:
            last = conn.execute("SELECT * FROM app_errors WHERE id=?", (r["last_id"],)).fetchone()
            r.update({k: last[k] for k in ("method", "path", "username", "exc_type", "message",
                                           "where_at", "traceback")})
            r["users"] = ", ".join(sorted({u["username"] for u in conn.execute(
                "SELECT DISTINCT username FROM app_errors WHERE code=? AND username<>''",
                (r["code"],)).fetchall()}))
            f = fixes.get(r["code"]) or {}
            r.update({"status": f.get("status") or "open", "cause": f.get("cause") or "",
                      "fix": f.get("fix") or "", "fix_by": f.get("updated_by") or "",
                      "fix_at": f.get("updated_at") or ""})
        return rows
    finally:
        conn.close()


def save_fix(code, status, cause, fix, username):
    status = status if status in STATUSES else "open"
    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM app_error_fixes WHERE code=?", (code,)).fetchone():
            conn.execute("UPDATE app_error_fixes SET status=?, cause=?, fix=?, updated_by=?, "
                         "updated_at=? WHERE code=?",
                         (status, cause[:2000], fix[:2000], username, utcnow(), code))
        else:
            conn.execute("INSERT INTO app_error_fixes (code, status, cause, fix, updated_by, "
                         "updated_at) VALUES (?,?,?,?,?,?)",
                         (code, status, cause[:2000], fix[:2000], username, utcnow()))
        conn.commit()
    finally:
        conn.close()

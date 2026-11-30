"""Small SQL helpers for HR code that must behave the same on SQLite and PostgreSQL."""
from app.db import _is_pg


def bulk_insert(conn, table, cols, rows, tail=""):
    """Multi-row INSERTs in chunks: one round trip per chunk instead of one per row (the
    PostgreSQL executemany runs row by row). Chunks stay under the bind limits
    (SQLite 999, PostgreSQL 65535). `tail` is appended to each statement, e.g.
    "ON CONFLICT DO NOTHING" or "ON CONFLICT DO NOTHING RETURNING a, b" (not the
    SQLite ignore form: the PG shim would put its ON CONFLICT after the RETURNING).
    Returns the RETURNING rows of all chunks when `tail` has a RETURNING clause."""
    out = []
    if not rows:
        return out
    n = max(1, (60000 if _is_pg() else 990) // len(cols))
    one = "(" + ",".join("?" * len(cols)) + ")"
    returning = "returning" in tail.lower()
    for i in range(0, len(rows), n):
        chunk = rows[i:i + n]
        cur = conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES " + ",".join([one] * len(chunk))
                           + (" " + tail if tail else ""), [v for r in chunk for v in r])
        if returning:
            out += cur.fetchall()
    return out

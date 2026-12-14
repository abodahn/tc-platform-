"""
Garments IO / capture — the lane's own tables (additive, idempotent).

  gio_capture_pr_links  one row per scan that was offered to the people piece-rate
                        ledger: the UNIQUE scan_id is what makes a scan count once.
  gio_capture_sync      the last scan -> MES hourly sync per line x day x hour, and the
                        conflicts (a hand-typed hour the scans may not overwrite).

The scan ledger itself (gio_scans), operators and assignments are shared foundation
tables. No demo rows: the foundation demo already seeds operators, bundles and scans.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS gio_capture_pr_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id INTEGER NOT NULL,              -- gio_scans.id
    pr_id INTEGER,                         -- ppl_piece_rate.id once posted
    status TEXT DEFAULT 'pending',         -- pending | posted | skipped | reversal_needed
    reason TEXT,                           -- why skipped (people service reason) / who voided
    created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_capture_pr_scan ON gio_capture_pr_links(scan_id);
CREATE INDEX IF NOT EXISTS ix_gio_capture_pr_status ON gio_capture_pr_links(status);

CREATE TABLE IF NOT EXISTS gio_capture_sync (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id INTEGER NOT NULL,
    work_date TEXT NOT NULL,
    hour_slot TEXT NOT NULL,
    order_id INTEGER,
    qty INTEGER DEFAULT 0,                 -- good pieces at the output operation
    status TEXT DEFAULT 'synced',          -- synced | conflict
    detail TEXT,                           -- conflict: who typed the hour by hand
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_capture_sync ON gio_capture_sync(line_id, work_date, hour_slot);
"""

# The line's output operation, when it is not the last one of the bulletin
# (e.g. the line hands over before buttons). Shared table, additive column.
_COLUMNS = [("gio_line_meta", "output_op_seq", "INTEGER")]


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    for table, col, typ in _COLUMNS:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            conn.commit()
        except Exception:
            conn.rollback()
    # lays() counts bundles per lay and generate checks "already made" on every preview
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS ix_mes_bundles_lay ON mes_bundles(lay_id)")
        conn.commit()
    except Exception:
        conn.rollback()

"""
Garments IO — balance lane schema. One table of its own: the audit trail of
engineering actions (allocation applied, targets pushed, bulletin edits).
Everything else it reads or writes is shared (pln_ops, gio_assignments, mes_hourly).
No demo rows: the foundation demo already gives the line a bulletin, scans and
assignments, and an audit log must never hold invented history.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS gio_balance_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,                      -- UTC
    work_date TEXT,                        -- factory (Cairo) production day
    action TEXT NOT NULL,                  -- allocate | push_targets | op_add | op_save | op_delete | copy
    line_id INTEGER,
    order_id INTEGER,
    ref_id INTEGER,                        -- pln_ops.id / source order id
    detail TEXT,
    created_by TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_balance_log ON gio_balance_log(action, line_id, order_id);
-- live WIP is cumulative per line + order (all days), not one day of scans
CREATE INDEX IF NOT EXISTS ix_gio_scans_line_order ON gio_scans(line_id, order_id, op_id);
"""


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()

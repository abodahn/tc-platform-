"""
Garments IO — shared schema (the tables two or more lanes read/write) + the
additive columns it needs on other modules' tables, then each lane's own schema.

Additive only: CREATE TABLE IF NOT EXISTS + guarded ALTER ... ADD COLUMN.
Demo rows only off production (core.demo_allowed()).
"""
import importlib

from app.gio.constants import LANES

SCHEMA = """
CREATE TABLE IF NOT EXISTS gio_settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skey TEXT UNIQUE NOT NULL,
    svalue TEXT,
    updated_by TEXT, updated_at TEXT
);

-- One row per production line: how Garments IO treats it.
CREATE TABLE IF NOT EXISTS gio_line_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id INTEGER UNIQUE NOT NULL,       -- production_lines.id
    factory TEXT,                          -- site / factory name (multi-factory views)
    garment_type TEXT DEFAULT 'jeans',     -- jeans | shirt | jacket | tee | other (QC silhouette)
    capture_mode TEXT DEFAULT 'manual',    -- manual | scan (scan lines post hourly output from scans)
    supervisor_user TEXT,                  -- users.username who gets this line's alerts
    display_order INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1,
    updated_by TEXT, updated_at TEXT
);

-- Sewing operators known to the floor: an employee (prob_employees.id) with a badge
-- (QR/barcode/RFID on the card) and a home line/station.
CREATE TABLE IF NOT EXISTS gio_operators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER UNIQUE NOT NULL,
    badge TEXT,
    line_id INTEGER,
    station TEXT,
    active INTEGER DEFAULT 1,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_operators_line ON gio_operators(line_id);
CREATE INDEX IF NOT EXISTS ix_gio_operators_badge ON gio_operators(badge);

-- The scan ledger: who did which operation on which bundle, how many, when.
-- Append-only; a mistake is VOIDED (kept, flagged), never deleted.
CREATE TABLE IF NOT EXISTS gio_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,                      -- UTC
    work_date TEXT NOT NULL,               -- factory (Cairo) production day
    hour_slot TEXT,                        -- mes HOUR_SLOTS value, NULL off-shift
    line_id INTEGER,
    order_id INTEGER,
    bundle_id INTEGER,                     -- mes_bundles.id
    op_id INTEGER,                         -- pln_ops.id (the operation done)
    employee_id INTEGER,                   -- prob_employees.id (who did it)
    station TEXT,
    qty INTEGER NOT NULL DEFAULT 0,
    result TEXT DEFAULT 'good',            -- good | rework | reject
    source TEXT DEFAULT 'manual',          -- camera | manual | device | supervisor
    device TEXT,
    client_uid TEXT,                       -- idempotency key from the scanner (double tap / retry)
    created_by TEXT,
    voided INTEGER DEFAULT 0, voided_by TEXT, voided_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_scans_day ON gio_scans(work_date, line_id);
CREATE INDEX IF NOT EXISTS ix_gio_scans_bundle ON gio_scans(bundle_id, op_id);
CREATE INDEX IF NOT EXISTS ix_gio_scans_emp ON gio_scans(employee_id, work_date);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_scans_uid ON gio_scans(client_uid);

-- Who sits at which operation on a given day (manual or AI-proposed, then applied).
CREATE TABLE IF NOT EXISTS gio_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_date TEXT NOT NULL,
    line_id INTEGER NOT NULL,
    order_id INTEGER,
    op_id INTEGER NOT NULL,                -- pln_ops.id
    employee_id INTEGER NOT NULL,
    station TEXT,
    share_pct REAL DEFAULT 100,            -- an operator split across two ops
    source TEXT DEFAULT 'manual',          -- manual | ai
    created_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_assign ON gio_assignments(work_date, op_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_gio_assign_line ON gio_assignments(work_date, line_id);
"""

# Additive columns on other modules' tables (never a rename / drop / type change).
_COLUMNS = [
    ("mes_bundles", "lay_id", "INTEGER"),        # cut_lays.id -> fabric -> bundle traceability
    ("mes_bundles", "shade_lot", "TEXT"),
    ("mes_bundles", "line_id", "INTEGER"),       # the sewing line the bundle was issued to
    ("qc_defects", "zone", "TEXT"),              # garment zone -> heatmap on the silhouette
    ("pln_ops", "skill_op", "TEXT"),             # ppl_skills.operation this bulletin op maps to
]


def _add_columns(conn):
    for table, col, typ in _COLUMNS:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            conn.commit()
        except Exception:
            conn.rollback()


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    _add_columns(conn)
    for name in LANES:
        try:
            mod = importlib.import_module(f"app.gio.{name}.schema")
        except ModuleNotFoundError as e:
            if e.name in (f"app.gio.{name}", f"app.gio.{name}.schema"):
                continue
            raise
        try:
            mod.create_and_seed(conn)
            conn.commit()
        except Exception:
            conn.rollback()
    try:
        from app.gio import demo
        demo.seed(conn)
        conn.commit()
    except Exception:
        conn.rollback()

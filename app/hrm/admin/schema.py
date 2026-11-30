"""HR lane I — admin tables (additive). Runs after app.hrm.schema (needs hrm_settings, hrm_delegations).

  hrm_adm_setting_changes  every edit of an hrm_settings value made from /hr/admin/*: old -> new,
                           the Cairo day it takes effect, who and why. A future-dated row stays
                           'pending' until services.apply_due() writes it (scheduler + page loads).
  hrm_delegations          (phase 0 table) gains reason / ended_by / ended_at.
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_adm_setting_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL, old_value TEXT, new_value TEXT,
    effective_from TEXT NOT NULL,          -- Cairo day 'YYYY-MM-DD'
    status TEXT DEFAULT 'pending',         -- pending / applied / cancelled
    reason TEXT, requested_by TEXT, requested_at TEXT,
    applied_at TEXT, cancelled_by TEXT, cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_adm_chg_key ON hrm_adm_setting_changes(key, status, effective_from);
"""

COLUMNS = (("hrm_delegations", "reason", "TEXT"), ("hrm_delegations", "ended_by", "TEXT"),
           ("hrm_delegations", "ended_at", "TEXT"))

# Operational defaults this lane reads (INSERT OR IGNORE: an HR edit is never overwritten).
# Neither is statutory: they are display / reminder knobs.
SETTINGS = {
    "an.min_cell": "3",                 # analytics: a group smaller than this is not shown
    "trv.passport_warn_days": "60",     # travel: warn this many days before a passport expires
}


def create_and_seed(conn):
    from app.db import utcnow
    from app.hrm.schema import _columns, _try
    conn.executescript(SCHEMA)
    conn.commit()
    for table, col, typ in COLUMNS:
        have = _columns(conn, table)
        if have is not None and col not in have:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    for k, v in SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
             (k, v, utcnow(), "system"))

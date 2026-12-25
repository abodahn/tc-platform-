"""End of service — additive columns and settings on top of app/hrm/core/schema.py (hrm_exits)."""
from app.hrm.schema import _columns, _try

SCHEMA = """
-- What Finance adds to a settlement by hand (a lost asset, an unpaid claim, a correction): the
-- amount is signed, a deduction is negative. Written on the settlement step, approved with it.
CREATE TABLE IF NOT EXISTS hrm_exit_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, label TEXT NOT NULL, amount TEXT NOT NULL, reason TEXT NOT NULL,
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exl_exit ON hrm_exit_lines(exit_id);
"""
COLUMNS = ("notice_waive_reason",                  # why a short notice was accepted as served
           "access_closed_at",                     # when this exit disabled the platform account
           "withdraw_reason", "withdraw_at",       # the employee asked to take the resignation back
           "pay_outcome",                          # paid / collected / waived / legal_claim
           "pay_amount", "pay_method", "pay_date", "pay_ref", "pay_note",
           "payee",                                # who received it, for an employee who died
           "paid_by", "paid_at")
# Empty = BLOCKED until Legal states it: the days of notice the company owes when it ends the
# employment, and the end-of-service dues on death.
SETTINGS = ("p25_employer_notice_days", "p25_eos_bands_death")


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    have = _columns(conn, "hrm_exits")
    for col in COLUMNS:
        if have is not None and col not in have:
            _try(conn, f"ALTER TABLE hrm_exits ADD COLUMN {col} TEXT")
    for key in SETTINGS:
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,'',?,'system')",
             (key, utcnow()))

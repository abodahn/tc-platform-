"""End of service — additive columns and settings on top of app/hrm/core/schema.py (hrm_exits)."""
import json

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
# hrm_exit_lines: the payroll item the line answers (src adj / pen / inp + its id; amount 0.00 = not taken).
# hrm_exit_assets: the custody row on the employee file it was copied from. One line / copy per exit.
LINKS = (("hrm_exit_lines", "src", "TEXT"), ("hrm_exit_lines", "src_id", "INTEGER"), ("hrm_exit_lines", "days", "TEXT"),
         ("hrm_exit_assets", "custody_id", "INTEGER"))
LINK_INDEXES = ("CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_exl_src ON hrm_exit_lines(exit_id, src, src_id)",
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_exa_cust ON hrm_exit_assets(exit_id, custody_id)")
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
    for table, col, typ in LINKS:
        have = _columns(conn, table)
        if have is not None and col not in have:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    for sql in LINK_INDEXES:
        _try(conn, sql)
    _open_exits_v3(conn)
    for key in SETTINGS:
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,'',?,'system')",
             (key, utcnow()))


def _open_exits_v3(conn):
    """An open exit keeps the definition it started with: its final payment gets the way back to the settlement."""
    for r in conn.execute("SELECT id, definition_json FROM hrm_wf_instances WHERE process_key='p25_exit' AND status='open' "
                          "AND version<3").fetchall():
        d = json.loads(r["definition_json"] or "{}")
        for s in d.get("steps", ()):
            if s["key"] == "final_payment":
                s["on_reject"] = "goto:settlement"
        conn.execute("UPDATE hrm_wf_instances SET definition_json=?, version=3 WHERE id=?",
                     (json.dumps(dict(d, version=3)), r["id"]))
    conn.commit()

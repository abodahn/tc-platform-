"""HR lane A (employee file, job changes, end of service) — schema, additive only.

Runs from db.init_db after app.hrm.schema (it extends prob_employees, the employee
master, and relies on the hrm_* org / workflow / contract tables).
Every table has `id INTEGER PRIMARY KEY` (nothing for db._NO_ID_TABLES). Money and
day counts are Decimal TEXT; national ID and bank account are stored encrypted
(app/hrm/core/pii.py) with a keyed hash for duplicate checks.
"""
from app.hrm.schema import _columns, _try

SCHEMA = """
-- P2.1 documents checklist (+ the scanned copy, base64 like procurement attachments)
CREATE TABLE IF NOT EXISTS hrm_employee_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, doc_type TEXT NOT NULL,
    required INTEGER DEFAULT 1,
    status TEXT DEFAULT 'missing',          -- missing / received / verified / waived
    note TEXT, file_name TEXT, content_type TEXT, content_b64 TEXT, file_size INTEGER,
    updated_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_docs_emp ON hrm_employee_docs(employee_id, doc_type);

-- Social insurance / labour office registrations (manual; cancelled at exit)
CREATE TABLE IF NOT EXISTS hrm_statutory_registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- si / labour_office
    number TEXT, office TEXT, registered_on TEXT, cancelled_on TEXT, note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_stat_emp ON hrm_statutory_registrations(employee_id, kind);

CREATE TABLE IF NOT EXISTS hrm_bank_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    channel TEXT NOT NULL,                  -- bank / nbe_card / cash
    bank_code TEXT, account_enc TEXT, account_last4 TEXT,
    valid_from TEXT, valid_to TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_bank_emp ON hrm_bank_accounts(employee_id, valid_from);

-- Contracts of record: a renewal chain (prev_id / seq), one live contract per employee
CREATE TABLE IF NOT EXISTS hrm_contracts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, contract_no TEXT,
    contract_type TEXT NOT NULL,            -- fixed_term / indefinite / probationary
    start_date TEXT NOT NULL, end_date TEXT,
    status TEXT DEFAULT 'active',           -- active / superseded / expired / ended
    seq INTEGER DEFAULT 1, prev_id INTEGER, signed_on TEXT, note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_ctr_emp ON hrm_contracts(employee_id, seq);
CREATE INDEX IF NOT EXISTS ix_hrm_ctr_end ON hrm_contracts(status, end_date);

-- USoft / Excel import: staged rows, previewed (dry run), then applied once
CREATE TABLE IF NOT EXISTS hrm_import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT, checksum TEXT, status TEXT DEFAULT 'staged',   -- staged / applied / discarded
    total INTEGER DEFAULT 0, creates INTEGER DEFAULT 0, updates INTEGER DEFAULT 0,
    unchanged INTEGER DEFAULT 0, errors INTEGER DEFAULT 0,
    salary_from TEXT, with_salary INTEGER DEFAULT 0,
    created_by TEXT, created_at TEXT, applied_by TEXT, applied_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_import_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL, row_no INTEGER, employee_code TEXT,
    action TEXT,                            -- create / update / unchanged / error
    data_json TEXT, diff_json TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_improw_batch ON hrm_import_rows(batch_id, row_no);

-- P2.4 job change (transfer / promotion / salary)
CREATE TABLE IF NOT EXISTS hrm_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- transfer / promotion / salary
    effective_date TEXT NOT NULL,
    from_json TEXT, to_json TEXT,
    change_pct TEXT, amount_delta TEXT,     -- Decimal text; pct drives the FM threshold
    reason TEXT,
    status TEXT DEFAULT 'in_review',        -- in_review / rejected / approved / applied
    wf_instance_id INTEGER, letter_no TEXT,
    requested_by TEXT, requested_by_id INTEGER,
    created_at TEXT, updated_at TEXT, applied_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_chg_emp ON hrm_changes(employee_id, status);

-- P2.5 end of service
CREATE TABLE IF NOT EXISTS hrm_exits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT, employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- resignation / termination / end_of_contract / retirement
    reason TEXT, notice_date TEXT, lwd TEXT, notice_served INTEGER,
    status TEXT DEFAULT 'in_progress',      -- in_progress / approved / completed / cancelled
    wf_instance_id INTEGER, settlement_json TEXT, revoked_json TEXT,
    requested_by TEXT, requested_by_id INTEGER,
    created_at TEXT, updated_at TEXT, completed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exit_emp ON hrm_exits(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_clearance_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, area TEXT NOT NULL, ord INTEGER,
    status TEXT DEFAULT 'pending',          -- pending / cleared / not_applicable
    note TEXT, cleared_by TEXT, cleared_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_clr_exit ON hrm_clearance_items(exit_id, ord);

-- Confidential exit interview (exit insights need hrm_sensitive_view)
CREATE TABLE IF NOT EXISTS hrm_exit_interviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, employee_id INTEGER,
    reason_code TEXT, would_rejoin TEXT, comment TEXT,
    captured_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exint_exit ON hrm_exit_interviews(exit_id);
"""

# Master-data fields the employee file needs on top of app/hrm/schema.EMPLOYEE_COLUMNS.
EXTRA_EMPLOYEE_COLUMNS = [
    ("name_ar", "TEXT"), ("phone", "TEXT"), ("email", "TEXT"), ("address", "TEXT"),
    ("marital_status", "TEXT"), ("emergency_contact", "TEXT"), ("governorate", "TEXT"),
    ("national_id_hash", "TEXT"), ("card_no", "TEXT"), ("fingerprint_id", "TEXT"),
    ("exit_date", "TEXT"),
]

# Lane A rules (hrm_settings, INSERT OR IGNORE: an edited value is never overwritten).
# Empty value = not decided: the UI says it is BLOCKED until HR / Finance / Legal confirm.
DEFAULT_SETTINGS = {
    "p25_notice_days": "",                 # notice period the employee owes (days) — Legal
    "p25_notice_effective_from": "",
    "p25_rules_status": "blocked",         # blocked / confirmed (EOS, notice deduction, leave payout)
    "p25_rules_confirmed_by": "",
    "contract_reminder_days": "60",        # operational reminder window, not statutory
    "letter_salary_amounts": "",           # 'yes' = the salary certificate shows the basic (HR policy)
}


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    have = _columns(conn, "prob_employees")
    if have is not None:
        for col, typ in EXTRA_EMPLOYEE_COLUMNS:
            if col not in have:
                _try(conn, f"ALTER TABLE prob_employees ADD COLUMN {col} {typ}")
    now = utcnow()
    for k, v in DEFAULT_SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                   "VALUES (?,?,?,?)", (k, v, now, "system"))

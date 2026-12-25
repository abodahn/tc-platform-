"""HR lane G — employee-relations cases (due process, decision, appeal) and labour relations.
Additive only; no FKs (platform convention); *_at columns are naive UTC, *_date / *_on Cairo days."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_er_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, case_type TEXT NOT NULL,          -- grievance / disciplinary / investigation / general
    employee_id INTEGER NOT NULL,               -- prob_employees.id (the subject)
    title TEXT, severity TEXT, confidentiality TEXT DEFAULT 'confidential',
    status TEXT DEFAULT 'open',
    owner_user_id INTEGER,                      -- the ER handler it is assigned to
    raised_by_employee_id INTEGER, raised_by_name TEXT, subject_date TEXT,
    opened_by TEXT, wf_instance_id INTEGER, appeal_wf_instance_id INTEGER,
    draft_json TEXT,                            -- the decision / appeal outcome waiting for its workflow step
    outcome_code TEXT, outcome_text TEXT, sanction_days TEXT,
    decided_by INTEGER, decided_by_name TEXT, decided_at TEXT, conflict_note TEXT,
    appeal_deadline TEXT,                       -- Cairo day, inclusive
    appeal_grounds TEXT, appealed_at TEXT, appeal_outcome TEXT, appeal_text TEXT, appeal_days TEXT,
    appeal_decided_by INTEGER, appeal_decided_at TEXT,
    penalty_id INTEGER, penalty_period TEXT,    -- hrm_penalty_ledger row sent to payroll
    closure_reason TEXT, closed_at TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_er_ref ON hrm_er_cases(ref);
CREATE INDEX IF NOT EXISTS ix_hrm_er_emp ON hrm_er_cases(employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_er_status ON hrm_er_cases(status);

CREATE TABLE IF NOT EXISTS hrm_er_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL, author_user_id INTEGER, author_name TEXT,
    visibility TEXT DEFAULT 'internal',         -- internal (handlers only) / employee
    is_response INTEGER DEFAULT 0,              -- the worker's own words (typed by them or for them)
    body TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_er_note_case ON hrm_er_notes(case_id);

CREATE TABLE IF NOT EXISTS hrm_er_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL, kind TEXT,        -- document / statement / observation
    description TEXT, body TEXT, doc_ref TEXT,
    added_by_user_id INTEGER, added_by_name TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_er_ev_case ON hrm_er_evidence(case_id);

-- Append-only due-process record: notified, hearing_scheduled, responded, hearing, acknowledged.
CREATE TABLE IF NOT EXISTS hrm_er_due_process (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL, stage TEXT NOT NULL, outcome TEXT, body TEXT,
    hearing_on TEXT,                            -- Cairo local 'YYYY-MM-DD HH:MM' (a time people meet at)
    response_due TEXT,                          -- Cairo day the worker may answer until
    accompanied_by TEXT, recorded_by_user_id INTEGER, recorded_by_name TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_er_dp_case ON hrm_er_due_process(case_id);

CREATE TABLE IF NOT EXISTS hrm_labour_bodies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, kind TEXT,              -- trade_union / worker_committee / safety_committee / other
    recognized_date TEXT, contact TEXT, members_count INTEGER, notes TEXT,
    active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_labour_agreements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body_id INTEGER NOT NULL, reference TEXT, title TEXT,
    effective_from TEXT, effective_to TEXT, summary TEXT, doc_ref TEXT,
    status TEXT DEFAULT 'active',               -- active / superseded
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_lab_agr ON hrm_labour_agreements(body_id);
CREATE TABLE IF NOT EXISTS hrm_labour_consults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body_id INTEGER NOT NULL, met_on TEXT, topic TEXT, attendees TEXT, outcome TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_lab_con ON hrm_labour_consults(body_id);
"""

# hrm_settings (INSERT OR IGNORE: an edited value is never overwritten). The periods are
# operating PLACEHOLDERS so the control works on day one; the ladder is the Egyptian labour-law
# sanction list as a starting point. All of it is BLOCKED until Legal confirms (er.rules_status).
DEFAULT_SETTINGS = {
    "er.notice_days": "2",          # clear days between the allegation notice and the hearing
    "er.response_days": "2",        # days the worker has to answer the allegation
    "er.appeal_days": "7",          # days after the decision in which the worker may appeal
    "er.sanction_ladder": "written_warning,deduction,increment_postponed,bonus_withheld,suspension,"
                          "dismissal_referral",
    "er.max_deduction_days": "",    # per-sanction cap on deduction / suspension days: Legal
    "er.rules_status": "blocked",   # blocked / confirmed
    "er.rules_effective_from": "",
    "er.rules_confirmed_by": "",
}


def create_and_seed(conn):
    from app.db import utcnow
    from app.hrm.schema import _try
    conn.executescript(SCHEMA)
    conn.commit()
    now = utcnow()
    for k, v in DEFAULT_SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
             (k, v, now, "system"))
    from app.hrm.time.schema import _cols
    for table, col in (("hrm_er_cases", "hold_until TEXT"),      # Cairo day an increment / bonus is held back until
                       ("hrm_er_cases", "suspend_dates TEXT"),    # working days of a suspension, comma-separated
                       ("hrm_er_evidence", "file_name TEXT"), ("hrm_er_evidence", "content_type TEXT"),
                       ("hrm_er_evidence", "file_size INTEGER"), ("hrm_er_evidence", "content_b64 TEXT")):
        if col.split()[0] not in (_cols(conn, table) or ()):
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col}")
    drop_old_ethics_defaults(conn)


# The ethics inbox left these two HR roles (2d2d8c8): the code no longer grants them, but a
# custom_roles row saved from Admin -> Roles before that still carries them (it REPLACES the code list).
OLD_ETHICS_GRANTS = {"hr_er_specialist": ("hrm_ethics_view", "hrm_ethics_manage"),
                     "hr_manager": ("hrm_ethics_view",)}


def drop_old_ethics_defaults(conn):
    """Additive + idempotent: take the old ethics grants off a saved role row ONLY while that row is
    still exactly the old code default (today's code permissions + those grants). A row an admin
    customised in any other way is left alone. Returns the number of rows changed."""
    import json
    from app.security import ROLES, refresh_db_roles
    n = 0
    try:
        for key, gone in OLD_ETHICS_GRANTS.items():
            r = conn.execute("SELECT perms_json FROM custom_roles WHERE role_key=?", (key,)).fetchone()
            code = (ROLES.get(key) or {}).get("perms") or []
            try:
                perms = json.loads(r["perms_json"] or "[]") if r else None
            except ValueError:
                continue
            if not isinstance(perms, list) or "*" in code or set(perms) != set(code) | set(gone):
                continue
            conn.execute("UPDATE custom_roles SET perms_json=? WHERE role_key=?",
                         (json.dumps([p for p in perms if p not in gone]), key))
            n += 1
        conn.commit()
    except Exception:
        conn.rollback()        # custom_roles not there yet: nothing saved, nothing to undo
        return 0
    if n:
        refresh_db_roles()
    return n

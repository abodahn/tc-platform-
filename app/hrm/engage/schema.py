"""
HR lane H — communication & engagement tables (additive only; SQLite + PostgreSQL).

Audience snapshots are taken when an item goes live (publish / launch / send), so a
later transfer never changes who was asked, and every receipt (read, acknowledgement,
survey participation, safe check-in) is one snapshot row.

Survey privacy (anonymous mode): a response row carries no employee, no user and no
time; the invitation keeps only `responded` (no time either). An answer first waits in
hrm_survey_staged (written with the invitation flag, so in the database the two can be
paired while it waits) and is moved to hrm_survey_responses, shuffled, in batches of at
least the privacy threshold by a later transaction; a department is kept on a moved
answer only once that department has at least the threshold of respondents. After the
move an answer can be traced at most to a batch / department of threshold-many people.
(PostgreSQL keeps dead row versions until VACUUM; a DBA with page-level access is out
of scope.)
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, campaign_type TEXT NOT NULL,           -- announcement / news / event / greeting / benefits / recognition
    title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT,
    body_en TEXT, body_ar TEXT, body_tr TEXT,
    audience_json TEXT,                              -- {"scope": "all"|"departments"|"locations", "ids": [..]}
    status TEXT DEFAULT 'draft',                     -- draft / pending_approval / scheduled / published / cancelled
    scheduled_for TEXT,                              -- naive UTC; NULL = publish on approval
    event_date TEXT, event_location TEXT,            -- event: Cairo date + place
    nominee_employee_id INTEGER,                     -- recognition: prob_employees.id
    pinned INTEGER DEFAULT 0,
    requires_ack INTEGER DEFAULT 0,                  -- readers confirm 'I have read and understood'
    audience_count INTEGER DEFAULT 0,
    reject_reason TEXT, wf_instance_id INTEGER,
    created_by INTEGER, created_at TEXT, updated_at TEXT,
    submitted_at TEXT, approved_by INTEGER, approved_at TEXT, published_at TEXT, cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_camp_status ON hrm_campaigns(status, published_at);

CREATE TABLE IF NOT EXISTS hrm_campaign_audience (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL, employee_id INTEGER, user_id INTEGER,
    read_at TEXT,                                    -- read receipt (first open)
    rsvp TEXT, rsvp_at TEXT,                         -- event: yes / no / maybe
    ack_at TEXT                                      -- requires_ack campaigns
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_campa_emp ON hrm_campaign_audience(campaign_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_campa_user ON hrm_campaign_audience(user_id, campaign_id);

CREATE TABLE IF NOT EXISTS hrm_policies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT,
    category TEXT, owner_user_id INTEGER,
    status TEXT DEFAULT 'active',                    -- active / retired
    created_by INTEGER, created_at TEXT, updated_at TEXT, retired_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_pol_code ON hrm_policies(code);

CREATE TABLE IF NOT EXISTS hrm_policy_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_id INTEGER NOT NULL, version INTEGER NOT NULL,
    summary_en TEXT, summary_ar TEXT, summary_tr TEXT,
    body_en TEXT, body_ar TEXT, body_tr TEXT,
    change_note TEXT,
    effective_date TEXT,                             -- Cairo date
    requires_ack INTEGER DEFAULT 1, ack_due_days INTEGER DEFAULT 14,
    audience_json TEXT,
    status TEXT DEFAULT 'draft',                     -- draft / pending_approval / published / superseded / retired
    file_name TEXT, content_type TEXT, file_size INTEGER, content_b64 TEXT,
    reject_reason TEXT, wf_instance_id INTEGER, audience_count INTEGER DEFAULT 0,
    created_by INTEGER, created_at TEXT, updated_at TEXT, submitted_at TEXT,
    published_at TEXT, published_by INTEGER, retired_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_polv ON hrm_policy_versions(policy_id, version);

CREATE TABLE IF NOT EXISTS hrm_policy_acks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL, employee_id INTEGER, user_id INTEGER,
    due_date TEXT,                                   -- Cairo date
    acknowledged_at TEXT, channel TEXT,              -- web / easy / paper (recorded by HR)
    acked_by INTEGER,                                -- HR user who recorded a paper acknowledgement
    last_reminded_on TEXT                            -- Cairo date of the last bell reminder
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_polack ON hrm_policy_acks(version_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_polack_user ON hrm_policy_acks(user_id, acknowledged_at);

CREATE TABLE IF NOT EXISTS hrm_surveys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT,
    intro_en TEXT, intro_ar TEXT, intro_tr TEXT,
    anonymity_mode TEXT DEFAULT 'anonymous',         -- anonymous / confidential / identified
    min_group_size INTEGER DEFAULT 5,
    status TEXT DEFAULT 'draft',                     -- draft / open / closed
    audience_json TEXT, closes_on TEXT,              -- Cairo date: closed by the daily sweep after it
    opens_on TEXT,                                   -- Cairo date: a 'scheduled' survey is launched by the sweep
    invite_count INTEGER DEFAULT 0,
    created_by INTEGER, created_at TEXT, updated_at TEXT, launched_at TEXT, closed_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_survey_q (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL, ord INTEGER DEFAULT 0,
    text_en TEXT NOT NULL, text_ar TEXT, text_tr TEXT,
    q_type TEXT NOT NULL,                            -- scale / single / multi / yesno / text
    options_json TEXT,                               -- single / multi: [{"en":..,"ar":..,"tr":..}, ..]
    required INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_hrm_survq ON hrm_survey_q(survey_id, ord);

CREATE TABLE IF NOT EXISTS hrm_survey_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL, employee_id INTEGER, user_id INTEGER, dept_id INTEGER,
    responded INTEGER DEFAULT 0,
    responded_at TEXT                                -- NULL in anonymous mode (never correlatable)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_survinv ON hrm_survey_invites(survey_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_survinv_user ON hrm_survey_invites(user_id, survey_id);

CREATE TABLE IF NOT EXISTS hrm_survey_responses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL,
    employee_id INTEGER,                             -- NULL in anonymous mode
    group_id INTEGER,                                -- department, only when that group was large enough
    answers_json TEXT NOT NULL,
    submitted_at TEXT                                -- NULL in anonymous mode
);
CREATE INDEX IF NOT EXISTS ix_hrm_survresp ON hrm_survey_responses(survey_id);

CREATE TABLE IF NOT EXISTS hrm_survey_staged (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL, group_id INTEGER,    -- anonymous answers waiting for a shuffled batch
    answers_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_hrm_survstg ON hrm_survey_staged(survey_id);

CREATE TABLE IF NOT EXISTS hrm_recognition_nominations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nominee_employee_id INTEGER NOT NULL, reason TEXT NOT NULL,
    status TEXT DEFAULT 'pending',                   -- pending / accepted / declined
    nominated_by INTEGER, created_at TEXT,
    decided_by INTEGER, decided_at TEXT, decline_reason TEXT, campaign_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_hrm_recnom ON hrm_recognition_nominations(status, id);

CREATE TABLE IF NOT EXISTS hrm_emergency (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, title TEXT NOT NULL, message TEXT NOT NULL,
    severity TEXT DEFAULT 'critical',                -- info / warning / critical
    audience_json TEXT,
    status TEXT DEFAULT 'active',                    -- active / closed
    recipients_count INTEGER DEFAULT 0, emailed INTEGER DEFAULT 0,
    created_by INTEGER, sent_at TEXT, closed_at TEXT, closed_by INTEGER
);
CREATE INDEX IF NOT EXISTS ix_hrm_emg_status ON hrm_emergency(status);

CREATE TABLE IF NOT EXISTS hrm_emergency_acks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emergency_id INTEGER NOT NULL, employee_id INTEGER, user_id INTEGER,
    status TEXT DEFAULT 'pending',                   -- pending / safe / help
    note TEXT, responded_at TEXT,
    marked_by INTEGER,                               -- set when a supervisor checked the person in
    link_unverified INTEGER DEFAULT 0                -- the account was matched by an unverified link
);
CREATE INDEX IF NOT EXISTS ix_hrm_emga ON hrm_emergency_acks(emergency_id, status);
CREATE INDEX IF NOT EXISTS ix_hrm_emga_user ON hrm_emergency_acks(user_id, emergency_id);
"""


def create_and_seed(conn):
    """Idempotent. No demo rows: this module ships empty (HR writes the content)."""
    conn.executescript(SCHEMA)
    conn.commit()
    from app.hrm.schema import _columns, _try
    for table, col, typ in (("hrm_campaigns", "requires_ack", "INTEGER DEFAULT 0"),
                            ("hrm_campaign_audience", "ack_at", "TEXT"),
                            ("hrm_policy_acks", "acked_by", "INTEGER"),
                            ("hrm_surveys", "opens_on", "TEXT"),
                            ("hrm_emergency_acks", "link_unverified", "INTEGER DEFAULT 0")):
        cols = _columns(conn, table)
        if cols is not None and col not in cols:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    from app.db import utcnow
    from app.hrm.constants import DEFAULT_SETTINGS
    try:          # app.hrm.schema seeds the same defaults; repeated here for a DB that booted before lane H
        conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                     ("eng.min_group_size", DEFAULT_SETTINGS["eng.min_group_size"], utcnow(), "system"))
        conn.commit()
    except Exception:
        conn.rollback()

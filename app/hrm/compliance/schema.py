"""HR lane G — compliance audits (on top of app/compliance: cmp_audits / cmp_findings stay the
one audit record) and the anonymous ethics channel.

hrm_ethics_reports / hrm_ethics_msgs hold NOTHING that identifies the reporter: no user id, no IP,
no user agent, no timestamp finer than the Cairo day. The reporter's case key is stored only as a
SHA-256 hash, so not even a database reader can follow up in their name."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_cmpl_checklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id INTEGER NOT NULL,                  -- cmp_audits.id
    area TEXT, item TEXT NOT NULL, sort INTEGER DEFAULT 0,
    result TEXT DEFAULT 'pending',              -- pending / compliant / non_compliant / not_applicable
    note TEXT, finding_id INTEGER,              -- cmp_findings.id raised from a non-compliant item
    checked_by TEXT, checked_at TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_cmpl_chk ON hrm_cmpl_checklist(audit_id);

CREATE TABLE IF NOT EXISTS hrm_cmpl_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,                -- cmp_findings.id
    description TEXT, owner_user_id INTEGER, due_date TEXT,
    status TEXT DEFAULT 'open',                 -- open / done
    done_note TEXT, done_by TEXT, done_at TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_cmpl_act ON hrm_cmpl_actions(finding_id);
CREATE INDEX IF NOT EXISTS ix_hrm_cmpl_act_owner ON hrm_cmpl_actions(owner_user_id, status);

CREATE TABLE IF NOT EXISTS hrm_ethics_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash TEXT NOT NULL,                     -- sha256 of the reporter's case key
    category TEXT, description TEXT, location_hint TEXT,
    status TEXT DEFAULT 'received',             -- received / under_review / substantiated / unsubstantiated / closed
    handler_note TEXT,                          -- internal, ethics officer only
    received_on TEXT, updated_on TEXT, closed_on TEXT, bell_on TEXT   -- Cairo days only
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_eth_key ON hrm_ethics_reports(key_hash);

CREATE TABLE IF NOT EXISTS hrm_ethics_msgs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL, direction TEXT,   -- reporter / officer
    body TEXT, sent_on TEXT                        -- Cairo day only
);
CREATE INDEX IF NOT EXISTS ix_hrm_eth_msg ON hrm_ethics_msgs(report_id);
"""


def create_and_seed(conn):
    from app.hrm.time.schema import _cols, _try
    conn.executescript(SCHEMA)
    conn.commit()
    if "source" not in (_cols(conn, "hrm_ethics_reports") or ()):     # 'paper' = typed in by the ethics officer
        _try(conn, "ALTER TABLE hrm_ethics_reports ADD COLUMN source TEXT")

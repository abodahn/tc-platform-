"""HR lane G — HSE incident register (HR package `safety`): incidents, CAPA actions, timeline.
occurred_on / occurred_time are what the reporter typed (Cairo wall clock); *_at are naive UTC."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_safety_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, kind TEXT NOT NULL,               -- injury / near_miss / unsafe_condition / property_damage / fire / environmental
    severity TEXT DEFAULT 'minor',              -- minor / moderate / serious / critical
    status TEXT DEFAULT 'reported',             -- reported / under_investigation / actions_pending / closed
    occurred_on TEXT, occurred_time TEXT, location_text TEXT, department_id INTEGER,
    summary TEXT, immediate_action TEXT,
    reporter_user_id INTEGER, reporter_employee_id INTEGER,
    injured_employee_id INTEGER, injury_body_part TEXT, injury_nature TEXT, first_aid INTEGER DEFAULT 0,
    is_lost_time INTEGER DEFAULT 0, lost_days TEXT,
    root_cause TEXT, root_cause_category TEXT, investigated_by TEXT, investigated_at TEXT,
    closed_by TEXT, closed_at TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_safe_ref ON hrm_safety_incidents(ref);
CREATE INDEX IF NOT EXISTS ix_hrm_safe_status ON hrm_safety_incidents(status);
CREATE INDEX IF NOT EXISTS ix_hrm_safe_on ON hrm_safety_incidents(occurred_on);

CREATE TABLE IF NOT EXISTS hrm_safety_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL, action_type TEXT,   -- corrective / preventive
    description TEXT, owner_user_id INTEGER, due_date TEXT,
    status TEXT DEFAULT 'open',                 -- open / in_progress / done
    done_note TEXT, done_by TEXT, done_at TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_safe_act ON hrm_safety_actions(incident_id);
CREATE INDEX IF NOT EXISTS ix_hrm_safe_owner ON hrm_safety_actions(owner_user_id, status);

-- append-only timeline
CREATE TABLE IF NOT EXISTS hrm_safety_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL, kind TEXT, detail TEXT, actor TEXT, at TEXT
);

-- photos and papers of an incident (app/hrm/files.py)
CREATE TABLE IF NOT EXISTS hrm_safety_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL, file_name TEXT, content_type TEXT, file_size INTEGER, content_b64 TEXT,
    uploaded_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_safe_file ON hrm_safety_files(incident_id);
CREATE INDEX IF NOT EXISTS ix_hrm_safe_ev ON hrm_safety_events(incident_id);
"""


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()

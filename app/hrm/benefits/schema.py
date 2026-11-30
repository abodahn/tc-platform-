"""HR lane F — benefits tables (additive; `id INTEGER PRIMARY KEY` everywhere).

  hrm_ben_plans       catalogue (medical, life, transport, meal, housing, other) + eligibility rules
  hrm_ben_enrolments  one employee on one plan: pending / enrolled / waived / terminated
  hrm_ben_dependents  people covered under an enrolment

Contribution figures are whatever HR enters per plan / enrolment; none is invented.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_ben_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    plan_type TEXT NOT NULL, provider TEXT, effective_from TEXT, active INTEGER DEFAULT 1,
    min_service_months INTEGER, contract_types TEXT, grade_ids TEXT, max_dependents INTEGER,
    employee_contribution TEXT, employer_contribution TEXT, note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_benplan_code ON hrm_ben_plans(code);

CREATE TABLE IF NOT EXISTS hrm_ben_enrolments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    status TEXT DEFAULT 'pending',           -- pending / enrolled / waived / terminated
    start_date TEXT, end_date TEXT,
    employee_contribution TEXT, employer_contribution TEXT, note TEXT,
    requested_by TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_benenr ON hrm_ben_enrolments(employee_id, plan_id, status);

CREATE TABLE IF NOT EXISTS hrm_ben_dependents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    enrolment_id INTEGER NOT NULL, name TEXT NOT NULL, relationship TEXT NOT NULL,
    birth_date TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_bendep ON hrm_ben_dependents(enrolment_id);
"""


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()

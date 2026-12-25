"""
HR lane E — performance tables. Additive only, `id INTEGER PRIMARY KEY` everywhere.
Runs after app.hrm.schema (prob_employees columns, workflow tables).

  hrm_appr_templates / hrm_appr_criteria   what a review rates (competencies + weights)
  hrm_appr_cycles                          one appraisal round: period, scale, population
  hrm_appr_reviews                         one employee in one cycle (+ its p7a_appraisal instance)
  hrm_appr_goals                           weighted goals / KPIs of a review (manual or onboarding)
  hrm_appr_scores                          criterion ratings of a review
  hrm_pips / hrm_pip_checkins              performance improvement plans
  hrm_lc_cases                             lifecycle milestone cases (probation / contract end): owner, decision
Ratings are small integers on the cycle's scale; computed scores are Decimal text.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_appr_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    goals_weight TEXT DEFAULT '60',          -- % of the overall score from goals (rest = criteria)
    active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_appr_criteria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL, competency_id INTEGER,   -- hrm_competencies (lane D library), optional
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT, description TEXT,
    weight TEXT DEFAULT '0', sort INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_hrm_apcr_tpl ON hrm_appr_criteria(template_id);

CREATE TABLE IF NOT EXISTS hrm_appr_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, name TEXT NOT NULL, period_from TEXT, period_to TEXT,
    self_due TEXT, manager_due TEXT,
    template_id INTEGER, scale_json TEXT, self_review INTEGER DEFAULT 1,
    population_json TEXT,                    -- {"dept_id": [..], "job_id": [..], "section_id": [..]}; empty = everyone active
    status TEXT DEFAULT 'draft',             -- draft / open / closed / cancelled
    launched_by TEXT, launched_at TEXT, closed_by TEXT, closed_at TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_appr_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    manager_employee_id INTEGER, onb_plan_id INTEGER,
    status TEXT DEFAULT 'self_review',       -- self_review / manager_review / calibration / pending_signoff /
                                             -- shared / appealed / completed / cancelled
    self_comment TEXT, self_submitted_at TEXT,
    manager_comment TEXT, manager_submitted_at TEXT, manager_user_id INTEGER,
    training_needs TEXT, needs_course_ids TEXT,
    score TEXT, goal_score TEXT, criteria_score TEXT,      -- Decimal text, from the manager ratings
    final_rating INTEGER, calibration_note TEXT, calibrated_by INTEGER, calibrated_at TEXT,
    signed_by INTEGER, signed_at TEXT, shared_at TEXT,
    ack_kind TEXT, ack_comment TEXT, ack_witness_employee_id INTEGER, ack_recorded_by INTEGER, ack_at TEXT,
    appeal_status TEXT, appeal_grounds TEXT, appeal_at TEXT,
    appeal_outcome TEXT, appeal_decided_by INTEGER, appeal_decided_at TEXT,
    wf_instance_id INTEGER, completed_at TEXT, created_at TEXT, updated_at TEXT,
    cancel_reason TEXT, cancelled_by INTEGER, cancelled_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_aprv_cycle_emp ON hrm_appr_reviews(cycle_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_aprv_emp ON hrm_appr_reviews(employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_aprv_mgr ON hrm_appr_reviews(manager_employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_appr_goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL,
    level TEXT DEFAULT 'individual',         -- company / department / team / individual
    title TEXT NOT NULL, measure TEXT, target TEXT,
    weight TEXT DEFAULT '0',
    self_rating INTEGER, manager_rating INTEGER, manager_note TEXT,
    source TEXT DEFAULT 'manual',            -- manual / onboarding
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_apgl_rev ON hrm_appr_goals(review_id);

CREATE TABLE IF NOT EXISTS hrm_appr_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL, criterion_id INTEGER NOT NULL,
    self_rating INTEGER, manager_rating INTEGER, note TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_apsc ON hrm_appr_scores(review_id, criterion_id);

CREATE TABLE IF NOT EXISTS hrm_pips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, review_id INTEGER,
    start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    reason TEXT NOT NULL, objectives TEXT NOT NULL, support TEXT,
    status TEXT DEFAULT 'draft',             -- draft / active / closed / cancelled
    outcome TEXT, outcome_note TEXT,         -- passed / extended / failed
    created_by INTEGER, activated_by INTEGER, activated_at TEXT,
    employee_ack_at TEXT, closed_by INTEGER, closed_at TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_pip_emp ON hrm_pips(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_pip_checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pip_id INTEGER NOT NULL, on_date TEXT NOT NULL,
    progress TEXT NOT NULL,                  -- on_track / at_risk / off_track
    note TEXT NOT NULL, by_user INTEGER, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_pipc ON hrm_pip_checkins(pip_id);

CREATE TABLE IF NOT EXISTS hrm_lc_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, case_type TEXT NOT NULL,       -- probation / contract
    employee_id INTEGER NOT NULL, milestone_date TEXT NOT NULL, contract_id INTEGER,
    status TEXT DEFAULT 'open',              -- open / escalated / decided
    decision TEXT, note TEXT, decided_by INTEGER, decided_at TEXT, escalated_at TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_lc ON hrm_lc_cases(employee_id, case_type, milestone_date);
"""

# A starting template only (an editable row, created once when the table is empty):
# generic factory competencies, equal weights. HR changes or replaces it.
_DEFAULT_TEMPLATE = ("Standard appraisal", "التقييم القياسي", "Standart değerlendirme")
_DEFAULT_CRITERIA = [
    ("Quality of work", "جودة العمل", "İş kalitesi"),
    ("Productivity", "الإنتاجية", "Verimlilik"),
    ("Attendance and discipline", "الانضباط والحضور", "Devam ve disiplin"),
    ("Teamwork", "العمل الجماعي", "Takım çalışması"),
    ("Safety and compliance", "السلامة والالتزام", "Güvenlik ve uyum"),
]


_ADDED_COLUMNS = [("cancel_reason", "TEXT"), ("cancelled_by", "INTEGER"), ("cancelled_at", "TEXT")]


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    from app.hrm.schema import _columns, _try
    have = _columns(conn, "hrm_appr_reviews") or set()
    for col, typ in _ADDED_COLUMNS:          # additive: DBs created before these columns existed
        if have and col not in have:
            _try(conn, f"ALTER TABLE hrm_appr_reviews ADD COLUMN {col} {typ}")
    # days to appeal after the acknowledgement: empty until HR decides = only while the cycle is open
    _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
         ("perf.appeal_days", "", utcnow(), "system"))
    try:
        if not conn.execute("SELECT id FROM hrm_appr_templates LIMIT 1").fetchone():
            now = utcnow()
            tid = conn.execute("INSERT INTO hrm_appr_templates (name_en, name_ar, name_tr, goals_weight, active, "
                               "created_by, created_at, updated_at) VALUES (?,?,?,'60',1,'system',?,?)",
                               _DEFAULT_TEMPLATE + (now, now)).lastrowid
            for i, (en, ar, tr) in enumerate(_DEFAULT_CRITERIA):
                conn.execute("INSERT INTO hrm_appr_criteria (template_id, name_en, name_ar, name_tr, weight, sort) "
                             "VALUES (?,?,?,?,'20',?)", (tid, en, ar, tr, i))
            conn.commit()
    except Exception:
        conn.rollback()

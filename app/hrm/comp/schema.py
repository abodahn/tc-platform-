"""HR lane F — compensation tables (additive; `id INTEGER PRIMARY KEY` everywhere).

  hrm_comp_bands      effective-dated min / mid / max per grade (hrm_grades). CONFIG entered by HR,
                      never a statutory scale; amounts are money TEXT.
  hrm_comp_cycles     merit / review cycle: budget %, guideline range, eligibility, effective date
  hrm_comp_proposals  one employee per cycle: snapshot of the current basic, proposed %, new basic
  hrm_allowances      the fixed allowances HR named; `code` is the hrm_salaries component
  hrm_merit_plans     a costed merit plan (merit.py rules + merit_plans.py): its rule table and totals as JSON
  hrm_merit_lines     one person (or one group total) of a plan: inputs, HR's decision, calculated result

The salary of record stays hrm_salaries (app/hrm/contracts.py): applying a cycle writes it.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_comp_bands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    grade_id INTEGER NOT NULL, currency TEXT DEFAULT 'EGP',
    band_min TEXT NOT NULL, band_mid TEXT, band_max TEXT NOT NULL,
    effective_from TEXT NOT NULL, note TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_compband_grade ON hrm_comp_bands(grade_id, effective_from);

CREATE TABLE IF NOT EXISTS hrm_comp_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, name TEXT NOT NULL, period TEXT,
    status TEXT DEFAULT 'draft',             -- draft / open / in_review / approved / applied / cancelled
    budget_pct TEXT, guide_min_pct TEXT, guide_max_pct TEXT,
    effective_from TEXT, hired_before TEXT, dept_id INTEGER,
    wf_instance_id INTEGER, created_by TEXT, created_at TEXT, updated_at TEXT,
    opened_at TEXT, applied_by TEXT, applied_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_comp_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, grade_id INTEGER,
    current_basic TEXT, proposed_pct TEXT, proposed_basic TEXT,
    change_reason TEXT DEFAULT 'annual_review', rationale TEXT,
    status TEXT DEFAULT 'open',              -- open / rejected / applied
    submitted_at TEXT, submitted_by TEXT, hr_note TEXT,
    salary_row_id INTEGER, updated_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_compprop ON hrm_comp_proposals(cycle_id, employee_id);

CREATE TABLE IF NOT EXISTS hrm_allowances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT, active INTEGER DEFAULT 1,
    created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_allowance_code ON hrm_allowances(code);

CREATE TABLE IF NOT EXISTS hrm_merit_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, name TEXT NOT NULL, as_of TEXT NOT NULL,      -- seniority is counted on as_of, never "today"
    rules_json TEXT NOT NULL, summary_json TEXT, source_file TEXT,
    cycle_id INTEGER, sent_json TEXT, sent_at TEXT, sent_by TEXT,
    rated_json TEXT,                                        -- the appraisal cycle the ratings were last taken from
    created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_merit_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL, row_no INTEGER NOT NULL,
    employee_code TEXT, employee_id INTEGER, name TEXT, group_no TEXT NOT NULL,
    department TEXT, section TEXT, designation TEXT, joining_date TEXT,
    headcount INTEGER DEFAULT 1,                            -- above 1 = a group total without names
    weight TEXT, warnings INTEGER, absence INTEGER, penalties INTEGER, pa_pct TEXT, rating INTEGER,
    basic TEXT NOT NULL, has_incentive INTEGER, has_meal INTEGER, ot_old TEXT, insured_old TEXT, tax_old TEXT,
    transport TEXT,
    rule TEXT, rule_value TEXT, adjusted_basic TEXT, insured_fixed TEXT, tax_fixed TEXT, note TEXT,
    seniority INTEGER, discipline INTEGER, flat TEXT, loyalty TEXT, behaviour TEXT, new_basic TEXT, raise_pct TEXT,
    special TEXT, insured_new TEXT, tax_new TEXT, ctc_old TEXT, ctc_new TEXT,
    file_json TEXT,                                         -- what the uploaded file said, to compare
    unsigned_json TEXT                                      -- a score HR had not signed: its appraisal cycle, and what was here before
);
CREATE INDEX IF NOT EXISTS ix_hrm_meritline_plan ON hrm_merit_lines(plan_id, employee_code);
"""


def create_and_seed(conn):
    from app.db import utcnow
    from app.hrm.schema import _columns, _try
    conn.executescript(SCHEMA)
    conn.commit()
    for table, col, typ in (("hrm_merit_plans", "rated_json", "TEXT"), ("hrm_merit_lines", "unsigned_json", "TEXT")):
        if col not in (_columns(conn, table) or {col}):         # a database that tried the first version of merit plans
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    # how far back a job change may start: empty = no limit, until HR / Finance decide
    conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                 ("p24_backdate_days", "", utcnow(), "system"))
    conn.commit()

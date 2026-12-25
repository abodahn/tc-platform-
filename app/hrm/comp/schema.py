"""HR lane F — compensation tables (additive; `id INTEGER PRIMARY KEY` everywhere).

  hrm_comp_bands      effective-dated min / mid / max per grade (hrm_grades). CONFIG entered by HR,
                      never a statutory scale; amounts are money TEXT.
  hrm_comp_cycles     merit / review cycle: budget %, guideline range, eligibility, effective date
  hrm_comp_proposals  one employee per cycle: snapshot of the current basic, proposed %, new basic
  hrm_allowances      the fixed allowances HR named; `code` is the hrm_salaries component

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
"""


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    # how far back a job change may start: empty = no limit, until HR / Finance decide
    conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                 ("p24_backdate_days", "", utcnow(), "system"))
    conn.commit()

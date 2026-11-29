"""
HR module (hrm) — schema, additive only. Runs on every boot after probation and
people (it extends prob_employees, the platform employee master).

  * prob_employees gains the HR master-data columns (ALTER ADD COLUMN, each one
    only when missing, each in its own try/rollback for PostgreSQL).
  * Org structure tables + hrm_assignments.
  * Workflow engine tables (hrm_wf_*) + hrm_delegations.
  * hrm_settings (key PK -> listed in db._NO_ID_TABLES).
  * Backfill: departments / sections from the free text already on
    prob_employees and users, then prob_employees.dept_id / section_id.
    Idempotent: matching is case-insensitive on the trimmed name.
"""
from .constants import DEFAULT_SETTINGS

_ORG_COLS = """id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    active INTEGER DEFAULT 1, created_at TEXT, updated_at TEXT"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS hrm_departments ({_ORG_COLS},
    parent_id INTEGER, head_employee_id INTEGER);
CREATE TABLE IF NOT EXISTS hrm_sections ({_ORG_COLS},
    department_id INTEGER, head_employee_id INTEGER);
CREATE TABLE IF NOT EXISTS hrm_jobs ({_ORG_COLS},
    department_id INTEGER, grade_id INTEGER);
CREATE TABLE IF NOT EXISTS hrm_grades ({_ORG_COLS},
    level INTEGER);
CREATE TABLE IF NOT EXISTS hrm_cost_centers ({_ORG_COLS});
CREATE TABLE IF NOT EXISTS hrm_locations ({_ORG_COLS});
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_dept_code ON hrm_departments(code);
CREATE INDEX IF NOT EXISTS ix_hrm_sect_dept ON hrm_sections(department_id);

-- Dated history of where an employee sits (written by job changes, phase 4).
CREATE TABLE IF NOT EXISTS hrm_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,          -- prob_employees.id
    dept_id INTEGER, section_id INTEGER, job_id INTEGER, grade_id INTEGER,
    cost_center_id INTEGER, location_id INTEGER, manager_employee_id INTEGER,
    valid_from TEXT, valid_to TEXT, reason TEXT, change_id INTEGER,
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_asg_emp ON hrm_assignments(employee_id, valid_from);

-- Workflow engine. definition_json pins the process definition the instance
-- started with, so a later edit of processes.py never changes a running one.
CREATE TABLE IF NOT EXISTS hrm_wf_instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    process_key TEXT NOT NULL, version INTEGER, definition_json TEXT,
    subject_type TEXT, subject_id INTEGER,
    requester_user_id INTEGER,
    status TEXT DEFAULT 'open',            -- open / completed / rejected / cancelled
    outcome TEXT, current_step TEXT, sla_due_at TEXT, context_json TEXT,
    created_at TEXT, updated_at TEXT, closed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_wfi_subj ON hrm_wf_instances(subject_type, subject_id);
CREATE INDEX IF NOT EXISTS ix_hrm_wfi_status ON hrm_wf_instances(status);

CREATE TABLE IF NOT EXISTS hrm_wf_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id INTEGER NOT NULL, step_key TEXT NOT NULL, kind TEXT,
    assignee_user_id INTEGER, assignee_role TEXT, assignee_scope TEXT,
    parallel_group TEXT,
    status TEXT DEFAULT 'open',            -- open / done / rejected / cancelled
    decision TEXT, reason TEXT,
    requires_signature INTEGER DEFAULT 0, sig_ref TEXT,
    due_at TEXT, acted_by INTEGER, acted_at TEXT, delegated_from INTEGER,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_wft_inst ON hrm_wf_tasks(instance_id, status);
CREATE INDEX IF NOT EXISTS ix_hrm_wft_user ON hrm_wf_tasks(assignee_user_id, status);
CREATE INDEX IF NOT EXISTS ix_hrm_wft_role ON hrm_wf_tasks(assignee_role, status);

CREATE TABLE IF NOT EXISTS hrm_wf_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id INTEGER NOT NULL, task_id INTEGER,
    from_step TEXT, to_step TEXT, action TEXT, actor TEXT, reason TEXT, at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_wfl_inst ON hrm_wf_log(instance_id);

CREATE TABLE IF NOT EXISTS hrm_delegations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_user_id INTEGER NOT NULL, to_user_id INTEGER NOT NULL,
    start_date TEXT, end_date TEXT,        -- inclusive, YYYY-MM-DD (Cairo day)
    active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_deleg_to ON hrm_delegations(to_user_id, active);

CREATE TABLE IF NOT EXISTS hrm_settings (
    key TEXT PRIMARY KEY, value TEXT, updated_at TEXT, updated_by TEXT
);
"""

# plan 5.3 — HR master data on the existing employee record.
EMPLOYEE_COLUMNS = [
    ("national_id_enc", "TEXT"), ("birth_date", "TEXT"), ("gender", "TEXT"),
    ("nationality", "TEXT"), ("hire_date", "TEXT"), ("employment_status", "TEXT"),
    ("contract_type", "TEXT"), ("grade_id", "INTEGER"), ("job_id", "INTEGER"),
    ("dept_id", "INTEGER"), ("section_id", "INTEGER"), ("cost_center_id", "INTEGER"),
    ("location_id", "INTEGER"), ("manager_employee_id", "INTEGER"), ("shift_id", "INTEGER"),
    ("pay_group", "TEXT"), ("insurance_wage", "REAL"), ("user_id", "INTEGER"),
    ("usoft_ref", "TEXT"), ("file_status", "TEXT"),
]


def _columns(conn, table):
    try:
        return {c[0] for c in conn.execute(f"SELECT * FROM {table} WHERE 1=0").description}
    except Exception:
        conn.rollback()
        return None


def _try(conn, sql, params=()):
    try:
        conn.execute(sql, params)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False


def _texts(conn, sql):
    try:
        return [r[0] for r in conn.execute(sql).fetchall()]
    except Exception:
        conn.rollback()
        return []


def backfill_org(conn, now):
    """Departments from prob_employees + users, sections from prob_employees,
    then the employee FK columns. Safe to run any number of times."""
    have = {(n or "").strip().lower() for n in _texts(conn, "SELECT name_en FROM hrm_departments")}
    names = _texts(conn, "SELECT DISTINCT department FROM prob_employees") + \
        _texts(conn, "SELECT DISTINCT department FROM users")
    for n in names:
        n = (n or "").strip()
        if n and n.lower() not in have:
            have.add(n.lower())
            conn.execute("INSERT INTO hrm_departments (name_en, active, created_at, updated_at) "
                         "VALUES (?,1,?,?)", (n, now, now))
    conn.commit()
    dept = {(r["name_en"] or "").strip().lower(): r["id"]
            for r in conn.execute("SELECT id, name_en FROM hrm_departments").fetchall()}
    sect = {(r["department_id"], (r["name_en"] or "").strip().lower())
            for r in conn.execute("SELECT department_id, name_en FROM hrm_sections").fetchall()}
    try:
        pairs = conn.execute("SELECT DISTINCT department, section FROM prob_employees").fetchall()
    except Exception:
        conn.rollback()
        pairs = []
    for p in pairs:
        d, s = (p["department"] or "").strip(), (p["section"] or "").strip()
        did = dept.get(d.lower())
        if s and did and (did, s.lower()) not in sect:
            sect.add((did, s.lower()))
            conn.execute("INSERT INTO hrm_sections (name_en, department_id, active, created_at, updated_at) "
                         "VALUES (?,?,1,?,?)", (s, did, now, now))
    conn.commit()
    _try(conn, "UPDATE prob_employees SET dept_id = (SELECT d.id FROM hrm_departments d "
               "WHERE LOWER(TRIM(d.name_en)) = LOWER(TRIM(prob_employees.department))) "
               "WHERE dept_id IS NULL AND department IS NOT NULL")
    _try(conn, "UPDATE prob_employees SET section_id = (SELECT s.id FROM hrm_sections s "
               "WHERE s.department_id = prob_employees.dept_id "
               "AND LOWER(TRIM(s.name_en)) = LOWER(TRIM(prob_employees.section))) "
               "WHERE section_id IS NULL AND section IS NOT NULL AND dept_id IS NOT NULL")


def create_and_seed(conn):
    from app.db import utcnow
    now = utcnow()
    conn.executescript(SCHEMA)
    conn.commit()
    have = _columns(conn, "prob_employees")
    if have is not None:
        for col, typ in EMPLOYEE_COLUMNS:
            if col not in have:
                _try(conn, f"ALTER TABLE prob_employees ADD COLUMN {col} {typ}")
    for k, v in DEFAULT_SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                   "VALUES (?,?,?,?)", (k, v, now, "system"))
    if have is not None:
        backfill_org(conn, now)

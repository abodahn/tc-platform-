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
    One key (_norm) for dedup and linking; each created row keeps the text it
    came from (source_key), so a department HR renamed or deactivated is never
    re-created on the next boot.
"""
import re

from .constants import DEFAULT_SETTINGS

_ORG_COLS = """id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    active INTEGER DEFAULT 1, created_at TEXT, updated_at TEXT"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS hrm_departments ({_ORG_COLS},
    parent_id INTEGER, head_employee_id INTEGER, source_key TEXT);
CREATE TABLE IF NOT EXISTS hrm_sections ({_ORG_COLS},
    department_id INTEGER, head_employee_id INTEGER, source_key TEXT);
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
    named_by TEXT,                         -- the HR user who handed the step to this person by name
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

-- Cross-lane contracts (who writes / who reads: app/hrm/contracts.py).
-- Money and day counts are Decimal strings (TEXT); dates are Cairo 'YYYY-MM-DD'.
CREATE TABLE IF NOT EXISTS hrm_salaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, component TEXT NOT NULL,
    amount TEXT NOT NULL, currency TEXT DEFAULT 'EGP',
    valid_from TEXT NOT NULL, valid_to TEXT,  -- inclusive; NULL = open-ended
    change_id INTEGER, source TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_sal_emp ON hrm_salaries(employee_id, component, valid_from);

CREATE TABLE IF NOT EXISTS hrm_att_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,                    -- 'YYYY-MM'
    status TEXT DEFAULT 'open',              -- open / closed
    closed_by TEXT, closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_attp_period ON hrm_att_periods(period);

CREATE TABLE IF NOT EXISTS hrm_att_month_totals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, period TEXT NOT NULL,
    worked_days TEXT, absent_days TEXT, unpaid_leave_days TEXT, penalties_days TEXT,
    late_minutes INTEGER DEFAULT 0,
    ot_minutes_json TEXT,                    -- JSON object: ot category -> minutes
    created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_attt_emp ON hrm_att_month_totals(employee_id, period);

CREATE TABLE IF NOT EXISTS hrm_leave_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, leave_type TEXT NOT NULL, year INTEGER,
    entry_kind TEXT NOT NULL,                -- accrual / taken / adjust / payout
    days TEXT NOT NULL,                      -- signed: accrual +, taken/payout -
    entry_date TEXT NOT NULL, ref TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_lvl_emp ON hrm_leave_ledger(employee_id, leave_type, entry_date);

CREATE TABLE IF NOT EXISTS hrm_employee_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                      -- hired / activated / changed / exited
    effective_date TEXT NOT NULL, ref TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_evt_emp ON hrm_employee_events(employee_id, effective_date);
CREATE INDEX IF NOT EXISTS ix_hrm_evt_kind ON hrm_employee_events(kind, effective_date);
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


def _norm(t):
    """The one matching key: trim, collapse any whitespace (tab, NBSP), casefold."""
    return " ".join(str(t or "").split()).casefold()


def _keymap(rows, *scope):
    """{(scope..., key): id} from both the source text and the current name, lowest id wins."""
    out = {}
    for r in sorted(rows, key=lambda r: r["id"]):
        sc = tuple(r[c] for c in scope)
        for k in (r["source_key"], _norm(r["name_en"])):
            if k:
                out.setdefault(sc + (k,), r["id"])
    return out


def backfill_org(conn, now):
    """Departments from prob_employees + users, sections from prob_employees,
    then the employee FK columns (in Python, by exact raw text, with the same key
    that built the rows). Safe to run any number of times."""
    dept = _keymap(conn.execute("SELECT id, name_en, source_key FROM hrm_departments").fetchall())
    names = _texts(conn, "SELECT DISTINCT department FROM prob_employees") +         _texts(conn, "SELECT DISTINCT department FROM users")
    for n in names:
        k = _norm(n)
        if k and (k,) not in dept:
            cur = conn.execute("INSERT INTO hrm_departments (name_en, source_key, active, created_at, updated_at) "
                               "VALUES (?,?,1,?,?)", (" ".join(n.split()), k, now, now))
            dept[(k,)] = cur.lastrowid
    conn.commit()
    sect = _keymap(conn.execute("SELECT id, department_id, name_en, source_key FROM hrm_sections").fetchall(),
                   "department_id")
    try:
        pairs = conn.execute("SELECT DISTINCT department, section FROM prob_employees").fetchall()
    except Exception:
        conn.rollback()
        pairs = []
    for p in pairs:
        did, k = dept.get((_norm(p["department"]),)), _norm(p["section"])
        if k and did and (did, k) not in sect:
            cur = conn.execute("INSERT INTO hrm_sections (name_en, department_id, source_key, active, created_at, "
                               "updated_at) VALUES (?,?,?,1,?,?)", (" ".join(p["section"].split()), did, k, now, now))
            sect[(did, k)] = cur.lastrowid
    conn.commit()
    for d in _texts(conn, "SELECT DISTINCT department FROM prob_employees WHERE dept_id IS NULL"):
        did = dept.get((_norm(d),))
        if did:
            _try(conn, "UPDATE prob_employees SET dept_id=? WHERE dept_id IS NULL AND department=?", (did, d))
    try:
        pairs = conn.execute("SELECT DISTINCT dept_id, section FROM prob_employees "
                             "WHERE section_id IS NULL AND dept_id IS NOT NULL").fetchall()
    except Exception:
        conn.rollback()
        pairs = []
    for p in pairs:
        sid = sect.get((p["dept_id"], _norm(p["section"])))
        if sid:
            _try(conn, "UPDATE prob_employees SET section_id=? WHERE section_id IS NULL AND dept_id=? "
                       "AND section=?", (sid, p["dept_id"], p["section"]))


def create_and_seed(conn):
    from app.db import utcnow
    now = utcnow()
    conn.executescript(SCHEMA)
    conn.commit()
    for table, col, typ in (("hrm_departments", "source_key", "TEXT"), ("hrm_sections", "source_key", "TEXT"),
                            ("hrm_wf_tasks", "named_by", "TEXT"),
                            # set only by services.link_user (HR): the one employee link the engine trusts
                            ("users", "hrm_link_verified", "INTEGER DEFAULT 0")):
        cols = _columns(conn, table)
        if cols is not None and col not in cols:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            if col == "named_by":       # steps a person had handed over before the column existed stay where they are
                # (from the audit of that button: the step log carries a person's name on automatic moves too)
                for a in conn.execute("SELECT username, detail FROM audit_logs WHERE action='hrm_adm_task_move' ORDER BY id").fetchall():
                    m = re.match(r"task (\d+) \S+: .*? -> (.+?): ", a["detail"] or "")
                    if m:
                        _try(conn, "UPDATE hrm_wf_tasks SET named_by=? WHERE id=? AND assignee_user_id=(SELECT id FROM users WHERE username=?)",
                             (a["username"], int(m[1]), m[2]))
    have = _columns(conn, "prob_employees")
    if have is not None:
        for col, typ in EMPLOYEE_COLUMNS:
            if col not in have:
                _try(conn, f"ALTER TABLE prob_employees ADD COLUMN {col} {typ}")
    for k, v in DEFAULT_SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                   "VALUES (?,?,?,?)", (k, v, now, "system"))
    # requisitions already running keep their pinned definition: their budget check becomes the HR
    # manager's own task too (p11 v2), or the two-decisions rule would hand it to somebody else
    was = '"key": "budget", "assignee": "role:hr_manager", "kind": "decision"'
    _try(conn, "UPDATE hrm_wf_tasks SET kind='task' WHERE step_key='budget' AND kind='decision' AND status='open' AND "
               "instance_id IN (SELECT id FROM hrm_wf_instances WHERE process_key='p11_requisition' AND status='open')")
    _try(conn, "UPDATE hrm_wf_instances SET definition_json=REPLACE(definition_json, ?, ?) WHERE "
               "process_key='p11_requisition' AND status='open' AND version=1",
         (was, was.replace("decision", "task")))
    if have is not None:
        backfill_org(conn, now)

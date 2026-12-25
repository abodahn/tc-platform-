"""
HR lane E — learning and skills tables. Additive only, `id INTEGER PRIMARY KEY` everywhere.

ONE course catalogue (the HR package had two: learning + training, merged here):
  hrm_courses             catalogue (classroom / online / self-paced), pass score, certificate validity
  hrm_course_sessions     scheduled classes with a capacity and a register
  hrm_course_invites      who is invited to a class: RSVP, waitlist, attendance, feedback
  hrm_enrolments          one employee on one course: assigned -> in_progress -> completed (+ certificate)
  hrm_training_requests   employee / manager asks for training (p7a_training approval)
  hrm_training_needs      needs named in appraisals (and by HR), turned into enrolments
  hrm_course_requirements mandatory courses by job / department / everyone (training compliance)
Skills reuse the People skill matrix: ppl_skills stays THE current level per employee and
operation; hrm_skills is the catalogue over it (operation = ppl_skills.operation) and
hrm_skill_assessments the dated history (who assessed, evidence, certificate expiry).
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_courses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT, description TEXT,
    category TEXT DEFAULT 'technical',       -- safety / compliance / technical / onboarding / leadership / quality / other
    delivery_mode TEXT DEFAULT 'classroom',  -- classroom / online / self_paced
    provider TEXT, url TEXT, duration_hours TEXT, language TEXT,
    pass_score INTEGER, cert_valid_months INTEGER,
    mandatory INTEGER DEFAULT 0, requires_approval INTEGER DEFAULT 1,
    cost TEXT, currency TEXT DEFAULT 'EGP',
    skill_id INTEGER, skill_level INTEGER,   -- completing the course records this skill level
    active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_course_code ON hrm_courses(code);

CREATE TABLE IF NOT EXISTS hrm_course_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, course_id INTEGER NOT NULL,
    starts_at TEXT NOT NULL, ends_at TEXT,   -- naive UTC
    location TEXT, trainer TEXT, capacity INTEGER DEFAULT 20,
    status TEXT DEFAULT 'open',              -- open / closed (register locked) / cancelled
    register_closed_at TEXT, register_closed_by TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_csess_course ON hrm_course_sessions(course_id, starts_at);

CREATE TABLE IF NOT EXISTS hrm_course_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    status TEXT DEFAULT 'invited',           -- invited / confirmed / waitlisted / declined / attended / absent
    responded_at TEXT, feedback_rating INTEGER, feedback_comment TEXT,
    marked_by TEXT, marked_at TEXT, invited_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_cinv ON hrm_course_invites(session_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_cinv_emp ON hrm_course_invites(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_enrolments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    status TEXT DEFAULT 'assigned',          -- assigned / in_progress / completed / cancelled
    score INTEGER, due_date TEXT, started_at TEXT, completed_at TEXT, cert_expires_on TEXT,
    source TEXT,                             -- assign / request / session / compliance / need / self
    session_id INTEGER, request_id INTEGER, need_id INTEGER,
    assigned_by TEXT, completed_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_enr_emp ON hrm_enrolments(employee_id, course_id, status);
CREATE INDEX IF NOT EXISTS ix_hrm_enr_cert ON hrm_enrolments(status, cert_expires_on);

CREATE TABLE IF NOT EXISTS hrm_training_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, course_id INTEGER,
    requested_title TEXT, requested_url TEXT, justification TEXT, session_id INTEGER,
    status TEXT DEFAULT 'requested',         -- requested / approved / rejected / cancelled / completed
    wf_instance_id INTEGER, requested_by INTEGER, decided_at TEXT, decision_reason TEXT,
    enrolment_id INTEGER, completed_at TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_trainreq_emp ON hrm_training_requests(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_training_needs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, course_id INTEGER, title TEXT,
    source TEXT DEFAULT 'hr',                -- appraisal / manager / hr
    review_id INTEGER, status TEXT DEFAULT 'open',   -- open / planned / done / dismissed
    enrolment_id INTEGER, note TEXT, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_tneed ON hrm_training_needs(status, employee_id);

CREATE TABLE IF NOT EXISTS hrm_course_requirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id INTEGER NOT NULL, job_id INTEGER, dept_id INTEGER,   -- both empty = everyone
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_creq ON hrm_course_requirements(course_id);

CREATE TABLE IF NOT EXISTS hrm_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, operation TEXT NOT NULL,           -- operation = ppl_skills.operation
    category TEXT DEFAULT 'sewing',          -- sewing / cutting / finishing / quality / machine / general
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    is_machine INTEGER DEFAULT 0, machine_type TEXT,
    active INTEGER DEFAULT 1, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_skill_code ON hrm_skills(code);
CREATE INDEX IF NOT EXISTS ix_hrm_skill_op ON hrm_skills(operation);

CREATE TABLE IF NOT EXISTS hrm_skill_levels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level INTEGER NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT, description TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_skill_level ON hrm_skill_levels(level);

CREATE TABLE IF NOT EXISTS hrm_skill_assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, skill_id INTEGER NOT NULL, level INTEGER NOT NULL,
    assessed_by TEXT, assessed_on TEXT NOT NULL, evidence_note TEXT, certificate_expires TEXT,
    source TEXT DEFAULT 'assessment',        -- assessment / course
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_skass ON hrm_skill_assessments(employee_id, skill_id, assessed_on);
"""

# The five levels of the People matrix (1 trainee .. 5 trainer); names editable on /hr/skills.
LEVELS = [
    (1, "Trainee", "متدرب", "Stajyer"),
    (2, "Beginner", "مبتدئ", "Başlangıç"),
    (3, "Competent", "كفء", "Yetkin"),
    (4, "Proficient", "متمكن", "Usta"),
    (5, "Trainer", "مدرب", "Eğitmen"),
]


def _code(op):
    keep = "".join(ch if ch.isalnum() else "-" for ch in op.upper())
    return "-".join(p for p in keep.split("-") if p)[:30] or "SKILL"


def backfill_skills(conn, now):
    """Every operation already on the People matrix becomes a catalogue skill (idempotent:
    an operation that has a catalogue row is never added again)."""
    try:
        ops = [r[0] for r in conn.execute("SELECT DISTINCT operation FROM ppl_skills").fetchall() if r[0]]
    except Exception:
        conn.rollback()
        return
    have = {r[0] for r in conn.execute("SELECT operation FROM hrm_skills").fetchall()}
    codes = {r[0] for r in conn.execute("SELECT code FROM hrm_skills").fetchall()}
    for op in ops:
        if op in have:
            continue
        code, n = _code(op), 1
        while code in codes:
            n += 1
            code = f"{_code(op)[:26]}-{n}"
        conn.execute("INSERT INTO hrm_skills (code, operation, category, name_en, active, created_at) "
                     "VALUES (?,?,'sewing',?,1,?)", (code, op, op, now))
        codes.add(code)
    conn.commit()


def link_orphan_requests(conn, now):
    """Approved requests that lost their enrolment (one was already open for the course): point each at the
    employee's enrolment on that course, and close it when the course is already completed since the request.
    Safe to run again: a linked request is no longer an orphan."""
    for r in conn.execute("SELECT id, employee_id, course_id, created_at FROM hrm_training_requests WHERE "
                          "status='approved' AND enrolment_id IS NULL AND course_id IS NOT NULL ORDER BY id").fetchall():
        e = conn.execute("SELECT id, status, completed_at FROM hrm_enrolments WHERE employee_id=? AND course_id=? AND "
                         "(status IN ('assigned','in_progress') OR (status='completed' AND completed_at>=?)) "
                         "ORDER BY id DESC LIMIT 1", (r["employee_id"], r["course_id"], r["created_at"] or "")).fetchone()
        if not e:
            continue
        done = e["status"] == "completed"
        conn.execute("UPDATE hrm_training_requests SET enrolment_id=?, status=?, completed_at=?, updated_at=? WHERE id=?",
                     (e["id"], "completed" if done else "approved", e["completed_at"] if done else None, now, r["id"]))
    conn.commit()


def create_and_seed(conn):
    from app.db import utcnow
    now = utcnow()
    conn.executescript(SCHEMA)
    conn.commit()
    try:
        if not conn.execute("SELECT id FROM hrm_skill_levels LIMIT 1").fetchone():
            for lv in LEVELS:
                conn.execute("INSERT INTO hrm_skill_levels (level, name_en, name_ar, name_tr) VALUES (?,?,?,?)", lv)
            conn.commit()
    except Exception:
        conn.rollback()
    try:
        link_orphan_requests(conn, now)
    except Exception:
        conn.rollback()
    try:
        backfill_skills(conn, now)
    except Exception:
        conn.rollback()

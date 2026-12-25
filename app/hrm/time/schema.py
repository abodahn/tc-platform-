"""HR time & leave (lane B) — schema, additive only. Runs after app.hrm.schema
(it needs prob_employees, hrm_settings and the contract tables).

  * shifts, patterns, roster; devices, device-user map, punches (+ import batches);
  * attendance exceptions, overtime, time requests (leave / permission / justification);
  * leave types + entitlement rules, calendars + public holidays.
  * ppl_attendance gains the columns the daily build needs; ppl_leave gains the link
    to the HR request that owns it.
  * One-time migration: every existing ppl_leave_balance row becomes ledger entries
    (ref 'migrate:ppl_balance:<id>'), after which ppl_leave_balance is a derived copy.
Every seeded number is BLOCKED (see constants): nothing statutory is applied silently.
"""
from datetime import date

from . import constants as C

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    start_time TEXT NOT NULL, end_time TEXT NOT NULL,      -- 'HH:MM' Cairo wall clock
    break_minutes INTEGER DEFAULT 0, is_night INTEGER DEFAULT 0,
    grace_late INTEGER, grace_early INTEGER,               -- NULL = the time.late_grace_minutes setting
    active INTEGER DEFAULT 1, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_shift_code ON hrm_shifts(code);

CREATE TABLE IF NOT EXISTS hrm_shift_patterns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL,
    cycle_json TEXT NOT NULL,                              -- ["DAY","DAY","OFF",...] shift codes / OFF
    anchor_date TEXT NOT NULL, active INTEGER DEFAULT 1, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_pat_code ON hrm_shift_patterns(code);

CREATE TABLE IF NOT EXISTS hrm_roster (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, work_date TEXT NOT NULL,
    shift_id INTEGER, status TEXT DEFAULT 'planned',       -- planned / off / holiday
    source TEXT, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_roster ON hrm_roster(employee_id, work_date);
CREATE INDEX IF NOT EXISTS ix_hrm_roster_date ON hrm_roster(work_date);

CREATE TABLE IF NOT EXISTS hrm_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name TEXT NOT NULL, kind TEXT DEFAULT 'zkteco',
    host TEXT, port INTEGER, location_id INTEGER, active INTEGER DEFAULT 1,
    last_sync_at TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_dev_code ON hrm_devices(code);

CREATE TABLE IF NOT EXISTS hrm_device_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id INTEGER NOT NULL, device_user TEXT NOT NULL, employee_id INTEGER NOT NULL,
    created_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_devu ON hrm_device_users(device_id, device_user);

-- ts is naive UTC. The unique key makes every source idempotent (device + user + instant).
CREATE TABLE IF NOT EXISTS hrm_punches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id INTEGER, device_user TEXT, employee_id INTEGER,
    ts TEXT NOT NULL, source TEXT, batch_id INTEGER, ref TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_punch ON hrm_punches(device_id, device_user, ts);
CREATE INDEX IF NOT EXISTS ix_hrm_punch_emp ON hrm_punches(employee_id, ts);

CREATE TABLE IF NOT EXISTS hrm_punch_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT, device_id INTEGER, filename TEXT,
    rows_total INTEGER DEFAULT 0, inserted INTEGER DEFAULT 0, duplicates INTEGER DEFAULT 0,
    unmapped INTEGER DEFAULT 0, rejected INTEGER DEFAULT 0, created_by TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_att_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, work_date TEXT NOT NULL,
    kind TEXT NOT NULL,                                    -- late / early_leave / absence / missing_punch
    minutes INTEGER DEFAULT 0, status TEXT DEFAULT 'open',
    request_id INTEGER, note TEXT, decided_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_exc ON hrm_att_exceptions(employee_id, work_date, kind);
CREATE INDEX IF NOT EXISTS ix_hrm_exc_status ON hrm_att_exceptions(status, work_date);

CREATE TABLE IF NOT EXISTS hrm_overtime (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, work_date TEXT NOT NULL,
    category TEXT NOT NULL, minutes INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending', source TEXT DEFAULT 'computed',
    decided_by TEXT, decided_at TEXT, note TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_ot ON hrm_overtime(employee_id, work_date, category);

CREATE TABLE IF NOT EXISTS hrm_time_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                                    -- leave / permission / justification
    leave_type TEXT, from_date TEXT, to_date TEXT, half_day INTEGER DEFAULT 0,
    days TEXT, from_time TEXT, to_time TEXT, minutes INTEGER,
    exception_id INTEGER, reason TEXT,
    status TEXT DEFAULT 'pending', wf_instance_id INTEGER, ppl_leave_id INTEGER,
    requested_by INTEGER, decided_at TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_treq_emp ON hrm_time_requests(employee_id, status);
CREATE INDEX IF NOT EXISTS ix_hrm_treq_wf ON hrm_time_requests(wf_instance_id);

CREATE TABLE IF NOT EXISTS hrm_leave_types (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    is_paid INTEGER DEFAULT 1, balance_tracked INTEGER DEFAULT 1, requires_document INTEGER DEFAULT 0,
    count_basis TEXT DEFAULT 'working',                    -- working / calendar
    max_days_per_request TEXT, carry_max_days TEXT,
    status TEXT DEFAULT 'blocked', confirmed_by TEXT, confirmed_at TEXT,
    active INTEGER DEFAULT 1, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_lt_code ON hrm_leave_types(code);

CREATE TABLE IF NOT EXISTS hrm_leave_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    leave_type TEXT NOT NULL, min_service_months INTEGER DEFAULT 0, max_service_months INTEGER,
    days TEXT NOT NULL, effective_from TEXT NOT NULL, effective_to TEXT,
    status TEXT DEFAULT 'blocked', confirmed_by TEXT, confirmed_at TEXT,
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_lr_type ON hrm_leave_rules(leave_type);

CREATE TABLE IF NOT EXISTS hrm_calendars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL,
    weekend_days TEXT DEFAULT '4',                         -- Python weekday numbers, csv (4 = Friday)
    location_id INTEGER, is_default INTEGER DEFAULT 0,
    status TEXT DEFAULT 'blocked', effective_from TEXT, active INTEGER DEFAULT 1, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_cal_code ON hrm_calendars(code);

CREATE TABLE IF NOT EXISTS hrm_holidays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    calendar_id INTEGER NOT NULL, holiday_date TEXT NOT NULL,
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    status TEXT DEFAULT 'blocked', confirmed_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_hol ON hrm_holidays(calendar_id, holiday_date);

-- the default shift of a section / department (a person's own is prob_employees.shift_id)
CREATE TABLE IF NOT EXISTS hrm_default_shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL, scope_id INTEGER NOT NULL,        -- section / department
    shift_id INTEGER NOT NULL, updated_by TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_defsh ON hrm_default_shifts(scope, scope_id);

-- a dated entitlement to work fewer minutes a day (nursing hours, medical): HR types the minutes
CREATE TABLE IF NOT EXISTS hrm_reduced_hours (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, minutes INTEGER NOT NULL,
    from_date TEXT NOT NULL, to_date TEXT NOT NULL, reason TEXT,
    status TEXT DEFAULT 'blocked',                         -- blocked / confirmed / ended
    created_by TEXT, created_at TEXT, confirmed_by TEXT, confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_redh ON hrm_reduced_hours(employee_id, status);

-- the document behind a request (medical report ...), kept out of hrm_time_requests: lists read that table
CREATE TABLE IF NOT EXISTS hrm_time_request_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL, file_name TEXT, mime TEXT, content_b64 TEXT NOT NULL,
    uploaded_by TEXT, uploaded_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_treqd ON hrm_time_request_docs(request_id);
"""

# (table, column, type) — additive ALTERs on tables other modules own.
ALTERS = [
    ("ppl_attendance", "late_minutes", "INTEGER DEFAULT 0"),
    ("ppl_attendance", "early_minutes", "INTEGER DEFAULT 0"),
    ("ppl_attendance", "worked_minutes", "INTEGER"),
    ("ppl_attendance", "shift_id", "INTEGER"),
    ("ppl_attendance", "source", "TEXT"),
    ("ppl_attendance", "built_at", "TEXT"),     # set only by the daily build: a later updated_at = a manual edit
    ("ppl_leave", "hrm_request_id", "INTEGER"),
    ("hrm_roster", "holiday_work", "INTEGER DEFAULT 0"),        # deliberate work on a public holiday
    ("hrm_roster", "rest_work", "INTEGER DEFAULT 0"),           # asked to work on the weekly rest day
    ("hrm_att_periods", "reopened_by", "TEXT"),
    ("hrm_att_periods", "reopened_at", "TEXT"),
    ("hrm_att_periods", "reopen_reason", "TEXT"),
    ("hrm_overtime", "authorisation", "TEXT"),           # manual OT: pre_approved / after_the_fact
    ("hrm_att_month_totals", "sick_days", "TEXT DEFAULT '0'"),           # approved sick leave -> payroll
    ("hrm_att_month_totals", "early_minutes", "INTEGER DEFAULT 0"),   # payroll hand-off (contracts.closed_totals)
]


def _cols(conn, table):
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


def migrate_ppl_balances(conn, now):
    """Each ppl_leave_balance row -> an accrual (entitled) + a taken entry, once (by ref)."""
    from app.hrm import contracts as k
    try:
        rows = conn.execute("SELECT * FROM ppl_leave_balance").fetchall()
        done = {r["ref"] for r in conn.execute(
            "SELECT DISTINCT ref FROM hrm_leave_ledger WHERE ref LIKE 'migrate:ppl_balance:%'").fetchall()}
        # days of the People demo seed's fake approved leave ('Family matter (DEMO)'): never real
        demo = {}
        for d in conn.execute("SELECT employee_id, leave_type, from_date, days FROM ppl_leave "
                              "WHERE created_by='seed' AND status='approved' AND balance_applied=1").fetchall():
            key = (d["employee_id"], d["leave_type"], int(str(d["from_date"])[:4]))
            demo[key] = demo.get(key, 0) + float(d["days"] or 0)
    except Exception:
        conn.rollback()
        return
    for r in rows:
        ref = f"migrate:ppl_balance:{r['id']}"
        if ref in done:
            continue
        # a year that already has ledger entries was written by the new code: do not double it
        if conn.execute("SELECT id FROM hrm_leave_ledger WHERE employee_id=? AND leave_type=? AND year=? "
                        "LIMIT 1", (r["employee_id"], r["leave_type"], r["year"])).fetchone():
            continue
        day = f"{int(r['year'])}-01-01"
        fake = demo.get((r["employee_id"], r["leave_type"], int(r["year"])), 0)
        ent = k.days(str(r["entitled"] or 0))
        tk = k.days(str(max(0.0, float(r["taken"] or 0) - fake)))
        k.leave_entry(conn, r["employee_id"], r["leave_type"], "accrual", ent, day, ref, "migration")
        if tk:
            k.leave_entry(conn, r["employee_id"], r["leave_type"], "taken", tk, day, ref, "migration")
    conn.commit()


def create_and_seed(conn):
    from app.db import utcnow
    now = utcnow()
    conn.executescript(SCHEMA)
    conn.commit()
    for table, col, typ in ALTERS:
        have = _cols(conn, table)
        if have is not None and col not in have:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    _try(conn, "CREATE INDEX IF NOT EXISTS ix_ppl_leave_treq ON ppl_leave(hrm_request_id)")
    # the reason typed in HR (often medical) was copied to the People page: keep only the request number there
    neutral = ("'HR request ' || COALESCE((SELECT r.ref FROM hrm_time_requests r WHERE r.id=ppl_leave.hrm_request_id), "
               "CAST(ppl_leave.hrm_request_id AS TEXT))")
    _try(conn, f"UPDATE ppl_leave SET reason={neutral} WHERE hrm_request_id IS NOT NULL "
               f"AND COALESCE(reason,'')<>{neutral}")
    for key, val in C.SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
             (key, val, now, "system"))
    for code, en, ar, tr, paid, tracked, doc, basis, mx in C.LEAVE_TYPES:
        _try(conn, "INSERT OR IGNORE INTO hrm_leave_types (code, name_en, name_ar, name_tr, is_paid, "
                   "balance_tracked, requires_document, count_basis, max_days_per_request, status, active, "
                   "created_at) VALUES (?,?,?,?,?,?,?,?,?,'blocked',1,?)",
             (code, en, ar, tr, paid, tracked, doc, basis, mx, now))
    try:
        empty_rules = not conn.execute("SELECT id FROM hrm_leave_rules LIMIT 1").fetchone()
    except Exception:
        conn.rollback()
        empty_rules = False
    if empty_rules:
        for lt, lo, hi, d in C.LEAVE_RULES:
            conn.execute("INSERT INTO hrm_leave_rules (leave_type, min_service_months, max_service_months, days, "
                         "effective_from, status, created_by, created_at) VALUES (?,?,?,?,?,'blocked','seed',?)",
                         (lt, lo, hi, d, "2026-01-01", now))
        conn.commit()
    _try(conn, "INSERT OR IGNORE INTO hrm_calendars (code, name_en, weekend_days, is_default, status, "
               "effective_from, active, created_at) VALUES ('DEFAULT','Factory calendar','4',1,'blocked',"
               "'2026-01-01',1,?)", (now,))
    cal = conn.execute("SELECT id FROM hrm_calendars WHERE code='DEFAULT'").fetchone()
    if cal:
        y = date.today().year
        for yr in (y, y + 1):
            # seed a year once: a holiday HR deleted must not come back on the next boot
            if conn.execute("SELECT 1 FROM hrm_holidays WHERE calendar_id=? AND holiday_date LIKE ? LIMIT 1",
                            (cal["id"], f"{yr}-%")).fetchone():
                continue
            for md, en, ar, tr in C.FIXED_HOLIDAYS:
                _try(conn, "INSERT OR IGNORE INTO hrm_holidays (calendar_id, holiday_date, name_en, name_ar, "
                           "name_tr, status, created_at) VALUES (?,?,?,?,?,'blocked',?)",
                     (cal["id"], f"{yr}-{md}", en, ar, tr, now))
    migrate_ppl_balances(conn, now)
    # ---- HR lane J: leave rule per employment type + the time & leave options ----
    have = _cols(conn, "hrm_leave_rules")
    if have is not None and "employment_type" not in have:
        _try(conn, "ALTER TABLE hrm_leave_rules ADD COLUMN employment_type TEXT")
    from app.hrm.time import options
    options.seed(conn, now)
    # ---- end lane J ----

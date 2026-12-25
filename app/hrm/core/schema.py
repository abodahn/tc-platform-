"""HR lane A (employee file, job changes, end of service) — schema, additive only.

Runs from db.init_db after app.hrm.schema (it extends prob_employees, the employee
master, and relies on the hrm_* org / workflow / contract tables).
Every table has `id INTEGER PRIMARY KEY` (nothing for db._NO_ID_TABLES). Money and
day counts are Decimal TEXT; national ID and bank account are stored encrypted
(app/hrm/core/pii.py) with a keyed hash for duplicate checks.
"""
from app.hrm.schema import _columns, _try

SCHEMA = """
-- P2.1 documents checklist (+ the scanned copy, base64 like procurement attachments)
CREATE TABLE IF NOT EXISTS hrm_employee_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, doc_type TEXT NOT NULL,
    required INTEGER DEFAULT 1,
    status TEXT DEFAULT 'missing',          -- missing / received / verified / waived
    note TEXT, file_name TEXT, content_type TEXT, content_b64 TEXT, file_size INTEGER,
    updated_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_docs_emp ON hrm_employee_docs(employee_id, doc_type);

-- Social insurance / labour office registrations (manual; cancelled at exit)
CREATE TABLE IF NOT EXISTS hrm_statutory_registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- si / labour_office
    number TEXT, office TEXT, registered_on TEXT, cancelled_on TEXT, note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_stat_emp ON hrm_statutory_registrations(employee_id, kind);

CREATE TABLE IF NOT EXISTS hrm_bank_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    channel TEXT NOT NULL,                  -- bank / nbe_card / cash
    bank_code TEXT, account_enc TEXT, account_last4 TEXT,
    valid_from TEXT, valid_to TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_bank_emp ON hrm_bank_accounts(employee_id, valid_from);

-- Contracts of record: a renewal chain (prev_id / seq), one live contract per employee
CREATE TABLE IF NOT EXISTS hrm_contracts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, contract_no TEXT,
    contract_type TEXT NOT NULL,            -- fixed_term / indefinite / probationary
    start_date TEXT NOT NULL, end_date TEXT,
    status TEXT DEFAULT 'active',           -- active / superseded / expired / ended
    seq INTEGER DEFAULT 1, prev_id INTEGER, signed_on TEXT, note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_ctr_emp ON hrm_contracts(employee_id, seq);
CREATE INDEX IF NOT EXISTS ix_hrm_ctr_end ON hrm_contracts(status, end_date);

-- USoft / Excel import: staged rows, previewed (dry run), then applied once
CREATE TABLE IF NOT EXISTS hrm_import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT, checksum TEXT, status TEXT DEFAULT 'staged',   -- staged / applied / discarded
    total INTEGER DEFAULT 0, creates INTEGER DEFAULT 0, updates INTEGER DEFAULT 0,
    unchanged INTEGER DEFAULT 0, errors INTEGER DEFAULT 0,
    salary_from TEXT, with_salary INTEGER DEFAULT 0,
    created_by TEXT, created_at TEXT, applied_by TEXT, applied_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_import_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL, row_no INTEGER, employee_code TEXT,
    action TEXT,                            -- create / update / unchanged / error
    data_json TEXT, diff_json TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_improw_batch ON hrm_import_rows(batch_id, row_no);

-- P2.4 job change (transfer / promotion / salary)
CREATE TABLE IF NOT EXISTS hrm_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- transfer / promotion / salary
    effective_date TEXT NOT NULL,
    from_json TEXT, to_json TEXT,
    change_pct TEXT, amount_delta TEXT,     -- Decimal text; pct drives the FM threshold
    reason TEXT,
    status TEXT DEFAULT 'in_review',        -- in_review / rejected / approved / applied
    wf_instance_id INTEGER, letter_no TEXT,
    requested_by TEXT, requested_by_id INTEGER,
    created_at TEXT, updated_at TEXT, applied_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_chg_emp ON hrm_changes(employee_id, status);

-- P2.5 end of service
CREATE TABLE IF NOT EXISTS hrm_exits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT, employee_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- resignation / termination / end_of_contract / retirement
    reason TEXT, notice_date TEXT, lwd TEXT, notice_served INTEGER,
    status TEXT DEFAULT 'in_progress',      -- in_progress / approved / completed / cancelled
    wf_instance_id INTEGER, settlement_json TEXT, revoked_json TEXT,
    requested_by TEXT, requested_by_id INTEGER,
    created_at TEXT, updated_at TEXT, completed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exit_emp ON hrm_exits(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_clearance_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, area TEXT NOT NULL, ord INTEGER,
    status TEXT DEFAULT 'pending',          -- pending / cleared / not_applicable
    note TEXT, cleared_by TEXT, cleared_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_clr_exit ON hrm_clearance_items(exit_id, ord);

-- Confidential exit interview (exit insights need hrm_sensitive_view)
CREATE TABLE IF NOT EXISTS hrm_exit_interviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, employee_id INTEGER,
    reason_code TEXT, would_rejoin TEXT, comment TEXT,
    captured_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exint_exit ON hrm_exit_interviews(exit_id);
"""

# ---- HR lane J (gap closure): employee file extras, positions, letters, exit extras ----
SCHEMA_J = """
CREATE TABLE IF NOT EXISTS hrm_pay_group_scopes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, pay_group TEXT NOT NULL, created_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_pgs ON hrm_pay_group_scopes(user_id, pay_group);
CREATE TABLE IF NOT EXISTS hrm_employee_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, content_type TEXT, content_b64 TEXT, file_size INTEGER,
    updated_by TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_photo_emp ON hrm_employee_photos(employee_id);
CREATE TABLE IF NOT EXISTS hrm_dependents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, name TEXT NOT NULL, relation TEXT NOT NULL,
    birth_date TEXT, gender TEXT, insured INTEGER DEFAULT 0, note TEXT,
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_dep_emp ON hrm_dependents(employee_id);
CREATE TABLE IF NOT EXISTS hrm_emergency_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, name TEXT NOT NULL, relation TEXT, phone TEXT NOT NULL,
    is_primary INTEGER DEFAULT 0, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_emc_emp ON hrm_emergency_contacts(employee_id);
CREATE TABLE IF NOT EXISTS hrm_qualifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, institution TEXT,
    year INTEGER, note TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_qual_emp ON hrm_qualifications(employee_id);
-- establishment control: budgeted heads per department / section / job
CREATE TABLE IF NOT EXISTS hrm_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dept_id INTEGER NOT NULL, section_id INTEGER, job_id INTEGER NOT NULL,
    budgeted INTEGER NOT NULL DEFAULT 0, note TEXT, active INTEGER DEFAULT 1,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_pos_key ON hrm_positions(dept_id, job_id);
-- HR letters: editable Arabic templates + the issue log (every issued letter is numbered)
CREATE TABLE IF NOT EXISTS hrm_letter_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, title_ar TEXT NOT NULL, body_ar TEXT NOT NULL,
    active INTEGER DEFAULT 1, updated_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_letter_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, template_code TEXT, with_amount INTEGER DEFAULT 0,
    issued_by TEXT, issued_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_ll_emp ON hrm_letter_log(employee_id);
-- exit: item-by-item asset return, knowledge transfer, the leaver's own survey
CREATE TABLE IF NOT EXISTS hrm_exit_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, item TEXT NOT NULL, tag TEXT, qty INTEGER DEFAULT 1,
    status TEXT DEFAULT 'pending',          -- pending / returned / lost / waived
    note TEXT, created_by TEXT, created_at TEXT, done_by TEXT, done_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exa_exit ON hrm_exit_assets(exit_id);
CREATE TABLE IF NOT EXISTS hrm_exit_kt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, item TEXT NOT NULL, receiver TEXT, due_date TEXT,
    status TEXT DEFAULT 'pending',          -- pending / done / not_needed
    note TEXT, created_by TEXT, created_at TEXT, done_by TEXT, done_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exkt_exit ON hrm_exit_kt(exit_id);
CREATE TABLE IF NOT EXISTS hrm_exit_surveys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id INTEGER NOT NULL, answers_json TEXT, reason_code TEXT, recommend TEXT, comment TEXT,
    submitted_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_exs_exit ON hrm_exit_surveys(exit_id);
"""
COLUMNS_J = (("hrm_employee_docs", "expiry_date", "TEXT"), ("hrm_employee_docs", "expiry_reminded", "TEXT"),
             ("hrm_exits", "rehire_status", "TEXT"), ("hrm_exits", "rehire_note", "TEXT"),
             ("hrm_exits", "rehire_by", "TEXT"), ("hrm_exits", "rehire_at", "TEXT"))
# Settlement formula values (BLOCKED under p25_rules_status until Legal / Finance confirm) and the
# document-expiry reminder window (operational, not statutory).
DEFAULT_SETTINGS_J = {"p25_daily_divisor": "", "p25_rate_base": "", "p25_eos_bands": "",
                      "doc_expiry_reminder_days": "30", "p25_rules_edited_by": "",
                      # one end-of-service scale per exit kind, empty (BLOCKED) until Legal states it
                      "p25_eos_bands_resignation": "", "p25_eos_bands_termination": "",
                      "p25_eos_bands_end_of_contract": "", "p25_eos_bands_retirement": ""}
# Default letter bodies (HR edits them on /hr/settings/letters). {placeholders}: see letters.FIELDS.
LETTER_DEFAULTS = (
    ("employment", "شهادة قيد / إفادة عمل",
     "تشهد إدارة الموارد البشرية بأن {title} {name}، كود {code}، {works} لدينا بوظيفة {job} بإدارة {dept} "
     "منذ {hire_date} وحتى تاريخه.\nوقد أُعطيت هذه الشهادة بناءً على {request} دون أدنى مسؤولية على الشركة."),
    ("salary", "شهادة مفردات مرتب",
     "تشهد إدارة الموارد البشرية بأن {title} {name}، كود {code}، {works} لدينا بوظيفة {job} بإدارة {dept} "
     "منذ {hire_date}.\nإجمالي الأجر الشهري: {gross}.\nوقد أُعطيت هذه الشهادة بناءً على {request} لتقديمها إلى من يهمه الأمر."),
    ("experience", "شهادة خبرة",
     "تشهد إدارة الموارد البشرية بأن {title} {name}، كود {code}، قد {worked} لدينا بوظيفة {job} بإدارة {dept} "
     "في الفترة من {hire_date} حتى {exit_date}.\nوقد أُعطيت هذه الشهادة بناءً على {request} دون أدنى مسؤولية على الشركة."),
)
# ---- end lane J ----

# ---- two-person bank changes, custody, HR's own document list, resumable imports ----
SCHEMA_K = """
-- a new / changed payment account waits here until a second person confirms it; only then does it
-- become an hrm_bank_accounts row, so payroll never reads an unconfirmed one
CREATE TABLE IF NOT EXISTS hrm_bank_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, channel TEXT NOT NULL,
    bank_code TEXT, account_enc TEXT, account_last4 TEXT, valid_from TEXT,
    status TEXT DEFAULT 'pending',          -- pending / confirmed / rejected / replaced
    created_by TEXT, created_at TEXT, decided_by TEXT, decided_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_bankreq_emp ON hrm_bank_requests(employee_id, status);
-- what the employee holds today (uniform, tools, card, laptop)
CREATE TABLE IF NOT EXISTS hrm_custody (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, item TEXT NOT NULL, tag TEXT, qty INTEGER DEFAULT 1,
    given_on TEXT, given_by TEXT,
    signed_how TEXT, signed_at TEXT,        -- self (the employee, on their own page) / paper
    returned_on TEXT, returned_by TEXT, note TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_cust_emp ON hrm_custody(employee_id, returned_on);
CREATE TABLE IF NOT EXISTS hrm_doc_types (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    required INTEGER DEFAULT 1,             -- on the checklist of a new file (0 = optional)
    sensitive INTEGER DEFAULT 0,            -- the scan needs hrm_sensitive_view
    active INTEGER DEFAULT 1, updated_by TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_doctype ON hrm_doc_types(code);
"""
COLUMNS_K = (("prob_employees", "disabled", "INTEGER DEFAULT 0"), ("prob_employees", "disability_cert", "TEXT"),
             ("prob_employees", "disability_expiry", "TEXT"),
             ("hrm_import_batches", "with_bank", "INTEGER DEFAULT 0"), ("hrm_import_batches", "ignored_json", "TEXT"),
             ("hrm_import_batches", "lease_until", "TEXT"), ("hrm_import_rows", "done", "INTEGER DEFAULT 0"))
# the share of registered-disabled employees the law asks for: empty until HR / Legal states it
DEFAULT_SETTINGS_K = {"disability_quota_pct": ""}
# (code, en, ar, tr, required, sensitive)
DOC_TYPE_DEFAULTS = (
    ("national_id", "National ID copy", "صورة البطاقة", "Kimlik fotokopisi", 1, 1),
    ("birth_certificate", "Birth certificate", "شهادة الميلاد", "Doğum belgesi", 1, 0),
    ("qualification", "Qualification", "المؤهل الدراسي", "Diploma", 1, 0),
    ("military_status", "Military status", "الموقف من التجنيد", "Askerlik durumu", 1, 1),
    ("criminal_record", "Criminal record certificate", "صحيفة الحالة الجنائية", "Sabıka kaydı", 1, 1),
    ("photos", "Photos", "الصور الشخصية", "Fotoğraflar", 1, 0),
    ("work_stub", "Work stub (Form 111)", "كعب العمل", "Çalışma belgesi (Form 111)", 1, 0),
    ("medical", "Medical certificate", "الشهادة الطبية", "Sağlık raporu", 0, 1),
    ("health_certificate", "Health certificate", "الشهادة الصحية", "Sağlık belgesi", 0, 1),
    ("work_permit", "Work permit (foreign staff)", "تصريح عمل (للأجانب)", "Çalışma izni (yabancı personel)", 0, 0),
    ("licence", "Licence (driver / machine)", "رخصة (قيادة / معدة)", "Ehliyet (sürücü / makine)", 0, 0),
)
# ---- end ----

# Master-data fields the employee file needs on top of app/hrm/schema.EMPLOYEE_COLUMNS.
EXTRA_EMPLOYEE_COLUMNS = [
    ("name_ar", "TEXT"), ("phone", "TEXT"), ("email", "TEXT"), ("address", "TEXT"),
    ("marital_status", "TEXT"), ("emergency_contact", "TEXT"), ("governorate", "TEXT"),
    ("national_id_hash", "TEXT"), ("card_no", "TEXT"), ("fingerprint_id", "TEXT"),
    ("exit_date", "TEXT"),
]

# Lane A rules (hrm_settings, INSERT OR IGNORE: an edited value is never overwritten).
# Empty value = not decided: the UI says it is BLOCKED until HR / Finance / Legal confirm.
DEFAULT_SETTINGS = {
    "p25_notice_days": "",                 # notice period the employee owes (days) — Legal
    "p25_notice_effective_from": "",
    "p25_rules_status": "blocked",         # blocked / confirmed (EOS, notice deduction, leave payout)
    "p25_rules_confirmed_by": "",
    "contract_reminder_days": "60",        # operational reminder window, not statutory
    "letter_salary_amounts": "",           # 'yes' = the salary certificate shows the basic (HR policy)
}


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    # own name (ux_hrm_lt_code is hrm_leave_types'); outside the script so a clash can't abort it
    _try(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_lettpl_code ON hrm_letter_templates(code)")
    have = _columns(conn, "prob_employees")
    if have is not None:
        for col, typ in EXTRA_EMPLOYEE_COLUMNS:
            if col not in have:
                _try(conn, f"ALTER TABLE prob_employees ADD COLUMN {col} {typ}")
    now = utcnow()
    for k, v in DEFAULT_SETTINGS.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                   "VALUES (?,?,?,?)", (k, v, now, "system"))
    # ---- HR lane J ----
    conn.executescript(SCHEMA_J)
    conn.commit()
    for table, col, typ in COLUMNS_J:
        cols = _columns(conn, table)
        if cols is not None and col not in cols:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    for k, v in DEFAULT_SETTINGS_J.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                   "VALUES (?,?,?,?)", (k, v, now, "system"))
    for code, title, body in LETTER_DEFAULTS:
        if not conn.execute("SELECT 1 FROM hrm_letter_templates WHERE code=?", (code,)).fetchone():
            _try(conn, "INSERT INTO hrm_letter_templates (code, title_ar, body_ar, active, updated_by, created_at, "
                       "updated_at) VALUES (?,?,?,1,'system',?,?)", (code, title, body, now, now))
    # ---- end lane J ----
    conn.executescript(SCHEMA_K)
    conn.commit()
    for table, col, typ in COLUMNS_K:
        cols = _columns(conn, table)
        if cols is not None and col not in cols:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    for k, v in DEFAULT_SETTINGS_K.items():
        _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                   "VALUES (?,?,?,?)", (k, v, now, "system"))
    for t in DOC_TYPE_DEFAULTS:
        _try(conn, "INSERT OR IGNORE INTO hrm_doc_types (code, name_en, name_ar, name_tr, required, sensitive, active, "
                   "updated_by, updated_at) VALUES (?,?,?,?,?,?,1,'system',?)", t + (now,))

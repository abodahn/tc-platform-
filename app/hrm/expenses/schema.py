"""HR lane F — expense claims (additive; `id INTEGER PRIMARY KEY` everywhere).

  hrm_exp_categories  travel / meals / ... with an optional per-line limit. A limit nobody has
                      confirmed is seeded BLOCKED with no value: shown, never enforced.
  hrm_exp_claims      header (EGP), workflow pf_exp_claim, settlement (payroll or direct payment)
  hrm_exp_lines       one expense each
  hrm_exp_receipts    the uploaded receipt of a line (PDF / PNG / JPEG, base64, size-capped)
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_exp_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    line_limit TEXT, limit_status TEXT DEFAULT 'blocked', limit_from TEXT,
    receipt_required INTEGER DEFAULT 1, active INTEGER DEFAULT 1,
    updated_by TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_expcat_code ON hrm_exp_categories(code);

CREATE TABLE IF NOT EXISTS hrm_exp_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, title TEXT NOT NULL, currency TEXT DEFAULT 'EGP',
    total TEXT DEFAULT '0.00',
    status TEXT DEFAULT 'draft',             -- draft / submitted / approved / rejected / to_payroll / paid
    note TEXT, wf_instance_id INTEGER, submitted_at TEXT, approved_at TEXT,
    pay_method TEXT, pay_period TEXT, pay_adjustment_id INTEGER, paid_at TEXT, paid_by TEXT, pay_note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_expclaim_emp ON hrm_exp_claims(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_exp_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL, category_id INTEGER NOT NULL, description TEXT,
    amount TEXT NOT NULL, incurred_date TEXT NOT NULL, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_expline_claim ON hrm_exp_lines(claim_id);

CREATE TABLE IF NOT EXISTS hrm_exp_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL, line_id INTEGER NOT NULL, file_name TEXT, content_type TEXT,
    file_size INTEGER, content_b64 TEXT, uploaded_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_exprcpt_line ON hrm_exp_receipts(line_id);
"""

# (code, en, ar, tr) — the HR package's six categories. No limit value is invented.
CATEGORIES = [
    ("travel", "Travel", "سفر", "Seyahat"),
    ("meals", "Meals", "وجبات", "Yemek"),
    ("transport", "Transport", "مواصلات", "Ulaşım"),
    ("supplies", "Supplies", "مستلزمات", "Malzeme"),
    ("accommodation", "Accommodation", "إقامة", "Konaklama"),
    ("other", "Other", "أخرى", "Diğer"),
]


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    from app.hrm.time.schema import _cols, _try
    if "advance_netted" not in _cols(conn, "hrm_exp_claims"):      # what a travel advance already covered
        _try(conn, "ALTER TABLE hrm_exp_claims ADD COLUMN advance_netted TEXT")
    if not conn.execute("SELECT id FROM hrm_exp_categories LIMIT 1").fetchone():
        for code, en, ar, tr in CATEGORIES:
            conn.execute("INSERT INTO hrm_exp_categories (code, name_en, name_ar, name_tr, limit_status, "
                         "receipt_required, active) VALUES (?,?,?,?,'blocked',1,1)", (code, en, ar, tr))
        conn.commit()

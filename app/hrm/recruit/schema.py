"""
HR lane D — recruitment (P1.1-P1.3) tables. Additive only, every table has
`id INTEGER PRIMARY KEY` (translate_ddl -> SERIAL on PostgreSQL), so nothing
goes into db._NO_ID_TABLES.

Money (salary range, offer pay, agency fee, referral bonus) is a Decimal string
(TEXT), dates are Cairo 'YYYY-MM-DD', *_at are naive UTC (app.db.utcnow).
A candidate's national ID is never stored readable: an HMAC of the normalised value
(duplicate detection), its last four characters (masked display) and the encrypted value
(app/hrm/core/pii.py), read once: to hand it to the employee file of an accepted offer.
Runs after app.hrm.schema (hrm_jobs, hrm_departments, prob_employees exist).
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_mpp (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,                   -- plan year 'YYYY'
    dept_id INTEGER, job_id INTEGER,
    planned_hc INTEGER NOT NULL DEFAULT 0,
    due_date TEXT,                          -- P1.2 trigger: when the seats are needed
    budgeted INTEGER DEFAULT 1, note TEXT,
    status TEXT DEFAULT 'draft',            -- draft / approved
    approved_by TEXT, approved_at TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_mpp_key ON hrm_mpp(period, dept_id, job_id);

CREATE TABLE IF NOT EXISTS hrm_requisitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, status TEXT DEFAULT 'draft',
    dept_id INTEGER, section_id INTEGER, job_id INTEGER, title TEXT,
    headcount INTEGER NOT NULL DEFAULT 1,
    employment_type TEXT, contract_type TEXT, shift TEXT,
    is_replacement INTEGER DEFAULT 0, replaced_employee_id INTEGER,
    reason TEXT, justification TEXT,
    budget_status TEXT DEFAULT 'pending',   -- budgeted / unbudgeted / pending
    target_date TEXT, salary_min TEXT, salary_max TEXT,
    priority TEXT DEFAULT 'normal',
    mpp_id INTEGER, mpp_match INTEGER, mpp_note TEXT,
    requester_user_id INTEGER, wf_instance_id INTEGER,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_req_status ON hrm_requisitions(status);
CREATE INDEX IF NOT EXISTS ix_hrm_req_requester ON hrm_requisitions(requester_user_id);

CREATE TABLE IF NOT EXISTS hrm_req_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requisition_id INTEGER NOT NULL, kind TEXT, detail TEXT, actor TEXT, at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_reqev_req ON hrm_req_events(requisition_id);

CREATE TABLE IF NOT EXISTS hrm_vacancies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, requisition_id INTEGER, job_id INTEGER,
    title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT,
    dept_id INTEGER, location_id INTEGER, employment_type TEXT,
    openings INTEGER NOT NULL DEFAULT 1, filled INTEGER NOT NULL DEFAULT 0,
    status TEXT DEFAULT 'open',             -- open / published / on_hold / closed / cancelled
    is_internal INTEGER DEFAULT 0, wf_instance_id INTEGER,
    published_at TEXT, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_vac_req ON hrm_vacancies(requisition_id);

CREATE TABLE IF NOT EXISTS hrm_vacancy_pubs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vacancy_id INTEGER NOT NULL, channel TEXT NOT NULL, status TEXT DEFAULT 'live',
    published_at TEXT, by_user TEXT
);

CREATE TABLE IF NOT EXISTS hrm_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, status TEXT DEFAULT 'active', -- active / archived / blacklisted / hired
    full_name TEXT NOT NULL, name_ar TEXT, email TEXT, mobile TEXT, lang TEXT DEFAULT 'ar',
    nationality TEXT, city TEXT, birth_date TEXT,
    nid_hash TEXT, nid_last4 TEXT,
    current_employer TEXT, current_title TEXT, experience_years TEXT, education TEXT,
    notice_days INTEGER, salary_expectation TEXT,
    source TEXT, is_internal INTEGER DEFAULT 0, internal_employee_id INTEGER,
    consent_at TEXT, blacklist_reason TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_cand_nid ON hrm_candidates(nid_hash);
CREATE INDEX IF NOT EXISTS ix_hrm_cand_mobile ON hrm_candidates(mobile);

CREATE TABLE IF NOT EXISTS hrm_cand_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL, doc_type TEXT, title TEXT, received_on TEXT, note TEXT,
    by_user TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_cand_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL, competency_id INTEGER NOT NULL, level INTEGER, created_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_pools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, name TEXT NOT NULL, category TEXT, active INTEGER DEFAULT 1, created_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_pool_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, consent_expiry TEXT,
    added_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_poolm ON hrm_pool_members(pool_id, candidate_id);

CREATE TABLE IF NOT EXISTS hrm_agencies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, contact TEXT, email TEXT, fee_pct TEXT, guarantee_days INTEGER,
    active INTEGER DEFAULT 1, created_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_agency_subs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agency_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, vacancy_id INTEGER,
    application_id INTEGER, created_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_employee_id INTEGER, candidate_id INTEGER NOT NULL, vacancy_id INTEGER,
    status TEXT DEFAULT 'submitted',        -- submitted / under_review / hired / not_hired
    bonus TEXT, payment_status TEXT DEFAULT 'not_applicable', note TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, candidate_id INTEGER NOT NULL, vacancy_id INTEGER NOT NULL,
    source TEXT, stage TEXT DEFAULT 'application_form',
    status TEXT DEFAULT 'active',           -- active / rejected / withdrawn / hired
    shortlisted INTEGER DEFAULT 0, match_score INTEGER,
    owner_user_id INTEGER, wf_instance_id INTEGER,
    applied_at TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_app_vac ON hrm_applications(vacancy_id, status);
CREATE INDEX IF NOT EXISTS ix_hrm_app_cand ON hrm_applications(candidate_id);

CREATE TABLE IF NOT EXISTS hrm_app_stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL, kind TEXT, from_stage TEXT, to_stage TEXT,
    detail TEXT, actor TEXT, at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_appst_app ON hrm_app_stages(application_id);

CREATE TABLE IF NOT EXISTS hrm_screening (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL, question TEXT, answer TEXT,
    is_knockout INTEGER DEFAULT 0, passed INTEGER
);

CREATE TABLE IF NOT EXISTS hrm_interviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, application_id INTEGER NOT NULL, stage_key TEXT NOT NULL,
    mode TEXT DEFAULT 'onsite', status TEXT DEFAULT 'scheduled',
    scheduled_at TEXT, location TEXT, meeting_link TEXT, overall_score INTEGER,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_iv_app ON hrm_interviews(application_id);

CREATE TABLE IF NOT EXISTS hrm_panel (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    interview_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT,
    weight INTEGER DEFAULT 1, is_required INTEGER DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_panel ON hrm_panel(interview_id, user_id);

CREATE TABLE IF NOT EXISTS hrm_evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    interview_id INTEGER NOT NULL, user_id INTEGER NOT NULL, section TEXT,
    score INTEGER NOT NULL, evidence TEXT, comment TEXT, submitted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_eval_iv ON hrm_evaluations(interview_id);

CREATE TABLE IF NOT EXISTS hrm_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    competency_id INTEGER, category TEXT, question TEXT NOT NULL, language TEXT DEFAULT 'en',
    positive TEXT, warning TEXT, version INTEGER DEFAULT 1, approved_by TEXT,
    active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, status TEXT DEFAULT 'draft',  -- draft / hr_review / approved / sent / accepted / rejected / withdrawn / expired
    version INTEGER DEFAULT 1,
    application_id INTEGER NOT NULL, candidate_id INTEGER, vacancy_id INTEGER,
    position TEXT, dept_id INTEGER, grade_id INTEGER, employment_type TEXT,
    basic_salary TEXT, allowances TEXT, currency TEXT DEFAULT 'EGP',
    band_min TEXT, band_max TEXT, exception_reason TEXT,
    probation_months INTEGER DEFAULT 3, joining_date TEXT, valid_until TEXT, conditions TEXT,
    created_by_user_id INTEGER, approved_by_user_id INTEGER, approved_at TEXT,
    sent_by_user_id INTEGER, sent_at TEXT,
    response TEXT, responded_by_user_id INTEGER, responded_at TEXT,
    employee_id INTEGER, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_offer_app ON hrm_offers(application_id);

CREATE TABLE IF NOT EXISTS hrm_offer_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER NOT NULL, kind TEXT, detail TEXT, actor TEXT, at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_offer_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER NOT NULL, check_type TEXT NOT NULL, required INTEGER DEFAULT 1,
    status TEXT DEFAULT 'pending',          -- pending / passed / failed / waived
    result TEXT, comment TEXT, reviewer TEXT, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_ref_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER NOT NULL, ref_name TEXT NOT NULL, company TEXT, position TEXT,
    relationship TEXT, contacted_at TEXT, employment_confirmed INTEGER, feedback TEXT,
    rehire_eligible INTEGER, concerns TEXT, status TEXT DEFAULT 'pending', created_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_competencies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT, category TEXT,
    active INTEGER DEFAULT 1, created_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_jobs_jd (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    status TEXT DEFAULT 'draft',            -- draft / active / retired
    purpose TEXT, responsibilities TEXT, education TEXT, experience_years TEXT,
    kpis TEXT, working_conditions TEXT, effective_from TEXT, change_summary TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_jd_job ON hrm_jobs_jd(job_id, version);
CREATE TABLE IF NOT EXISTS hrm_jd_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jd_id INTEGER NOT NULL, competency_id INTEGER NOT NULL,
    requirement TEXT DEFAULT 'mandatory', min_level INTEGER DEFAULT 1, weight INTEGER DEFAULT 1
);
"""

# hrm_settings rows this lane reads (INSERT OR IGNORE: an HR edit is never overwritten).
# The minimum hiring age is the HR package's default, NOT a confirmed legal value:
# rec_min_age_confirmed=0 makes every page that uses it say so.
SETTINGS = {"rec_min_age_years": "18", "rec_min_age_confirmed": "0"}


# additive columns (existing databases get them by ALTER; never dropped)
COLUMNS = (("hrm_offers", "override_reason", "TEXT"), ("hrm_offers", "override_scope", "TEXT"),
           ("hrm_offers", "override_by_user_id", "INTEGER"), ("hrm_offers", "override_at", "TEXT"),
           ("hrm_candidates", "former_employee_id", "INTEGER"),     # lane J: exit rehire flag link
           ("hrm_candidates", "national_id_enc", "TEXT"),           # encrypted, only to hand it to the employee file
           ("prob_employees", "offer_id", "INTEGER"),               # the accepted offer (agreed pay) behind this file
           ("prob_employees", "confirmed_on", "TEXT"),              # end of probation, set once by the probation case
           ("hrm_pool_members", "tags", "TEXT"))                    # talent pools: ',tag,tag,' (lower case)


def add_columns(conn, cols):
    from app.hrm.schema import _columns, _try
    for table, col, typ in cols:
        have = _columns(conn, table)
        if have is not None and col not in have:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    add_columns(conn, COLUMNS)
    for k, v in SETTINGS.items():
        try:
            conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) "
                         "VALUES (?,?,?,?)", (k, v, utcnow(), "system"))
            conn.commit()
        except Exception:
            conn.rollback()

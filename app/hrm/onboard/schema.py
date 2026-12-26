"""
HR lane D — onboarding to day 90 (P1.4) tables, plus the probation extension
for the not-match path (prob_360, prob_appeals; /hr/probation itself is untouched).
Additive only, `id INTEGER PRIMARY KEY` everywhere. Runs after recruit.schema.

The default template is the deck's five columns exactly; each task names the
p14_onboarding step it belongs to, and a step cannot be completed while one of
its required tasks is open.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_onb_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT, category TEXT,
    is_default INTEGER DEFAULT 0, active INTEGER DEFAULT 1, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_onbt_code ON hrm_onb_templates(code);

CREATE TABLE IF NOT EXISTS hrm_onb_template_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL, phase TEXT NOT NULL, step_key TEXT NOT NULL,
    title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT,
    owner TEXT NOT NULL,                    -- role key, 'hiring_manager', 'buddy' or 'employee'
    offset_days INTEGER DEFAULT 0, required INTEGER DEFAULT 1, sort INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_hrm_onbtt_tpl ON hrm_onb_template_tasks(template_id);

CREATE TABLE IF NOT EXISTS hrm_onb_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, offer_id INTEGER, template_id INTEGER,
    hiring_manager_user_id INTEGER, buddy_user_id INTEGER,
    start_date TEXT, day90_date TEXT,
    three_month_plan TEXT, kpis TEXT, training_plan TEXT,
    status TEXT DEFAULT 'active',           -- active / completed / cancelled
    outcome TEXT,                           -- confirmed / dismissed
    probation_case_id INTEGER, letter_text TEXT, letter_date TEXT,
    wf_instance_id INTEGER, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_onbp_emp ON hrm_onb_plans(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_onb_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL, phase TEXT NOT NULL, step_key TEXT NOT NULL,
    title_en TEXT NOT NULL, title_ar TEXT, title_tr TEXT, owner TEXT NOT NULL,
    due_date TEXT, required INTEGER DEFAULT 1,
    status TEXT DEFAULT 'open',             -- open / done / na
    done_by TEXT, done_at TEXT, note TEXT, sort INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_hrm_onbtask_plan ON hrm_onb_tasks(plan_id, step_key);

CREATE TABLE IF NOT EXISTS hrm_onb_preboarding (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER, candidate_id INTEGER, employee_id INTEGER, plan_id INTEGER,
    joining_date TEXT, status TEXT DEFAULT 'open',   -- open / in_progress / ready / joined / cancelled
    note TEXT, created_by TEXT, created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_onb_surveys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL, respondent TEXT, score INTEGER, comment TEXT,
    by_user TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_induction_policy (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    effective_from TEXT NOT NULL, validity_months INTEGER, pass_score INTEGER, grace_days INTEGER,
    confirmed INTEGER DEFAULT 0, note TEXT, created_by TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_inductions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, plan_id INTEGER,
    delivered_on TEXT NOT NULL, trainer TEXT NOT NULL, language TEXT, topics TEXT,
    acknowledgement TEXT NOT NULL,          -- signed / refused_to_sign / unable_to_sign
    witness TEXT, check_score INTEGER, passed INTEGER, valid_to TEXT,
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_ind_emp ON hrm_inductions(employee_id, delivered_on);

-- probation extension for the P1.4 not-match path (prob_* is the probation module's prefix)
CREATE TABLE IF NOT EXISTS prob_360 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER, employee_id INTEGER NOT NULL, case_id INTEGER,
    rater_user_id INTEGER, relation TEXT,   -- manager / peer / subordinate / self / od
    score INTEGER NOT NULL, strengths TEXT, improvements TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_prob360_plan ON prob_360(plan_id);
CREATE TABLE IF NOT EXISTS prob_appeals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER, employee_id INTEGER NOT NULL, case_id INTEGER,
    appeal_text TEXT NOT NULL, submitted_by TEXT, submitted_at TEXT,
    decision TEXT, decided_by TEXT, decided_at TEXT, reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_probapp_plan ON prob_appeals(plan_id);
"""

PHASES = ("before_day1", "day1", "week1", "month1_2", "pre_day90")

# The deck (P1.4), column by column: (phase, step_key, owner, offset_days, title_en, title_ar, title_tr)
DEFAULT_TASKS = [
    ("before_day1", "welcome_email", "hr_recruiter", -7, "Send the welcome email with the hiring documents list",
     "إرسال بريد الترحيب مع قائمة مستندات التعيين", "İşe alım belgeleri listesiyle hoş geldin e-postası gönder"),
    ("before_day1", "welcome_email", "employee", -2, "Prepare the documents within the given time",
     "تجهيز المستندات في الموعد المحدد", "Belgeleri belirtilen sürede hazırla"),
    ("before_day1", "email_hiring_manager", "hr_recruiter", -5, "Email the hiring manager the first working day",
     "إرسال بريد لمدير التوظيف بأول يوم عمل", "İşe alım yöneticisine ilk iş gününü e-postayla bildir"),
    ("before_day1", "email_transport", "hr_recruiter", -5,
     "Email transportation the first working day and contact data",
     "إرسال بريد لإدارة النقل بأول يوم عمل وبيانات التواصل", "Ulaşıma ilk iş günü ve iletişim bilgilerini e-postayla bildir"),
    ("day1", "doc_review", "hr_recruiter", 0, "Review the documents", "مراجعة المستندات", "Belgeleri incele"),
    ("day1", "doc_review", "hr_recruiter", 0, "Facility tour", "جولة في المصنع", "Tesis turu"),
    ("day1", "equipment", "hiring_manager", 0, "Inform Administration & IT to complete the equipment list",
     "إبلاغ الإدارة وتقنية المعلومات لاستكمال قائمة المعدات", "İdari İşler ve BT'yi ekipman listesi için bilgilendir"),
    ("day1", "equipment", "it_onboarding", 0, "Complete the final equipment list",
     "استكمال قائمة المعدات النهائية", "Son ekipman listesini tamamla"),
    ("day1", "contract_fingerprint", "hr_personnel", 0, "Sign the employment contract",
     "توقيع عقد العمل", "İş sözleşmesini imzala"),
    ("day1", "contract_fingerprint", "hr_personnel", 0, "Activate the fingerprint", "تفعيل البصمة", "Parmak izini etkinleştir"),
    ("day1", "orientation", "hr_training", 0, "Orientation and policy review",
     "التعريف بالشركة ومراجعة السياسات", "Oryantasyon ve politika incelemesi"),
    ("week1", "buddy_plan", "hiring_manager", 3, "Assign a buddy", "تعيين Buddy", "Bir buddy ata"),
    ("week1", "buddy_plan", "hiring_manager", 5, "Create the plan for the first three months",
     "وضع خطة الأشهر الثلاثة الأولى", "İlk üç ayın planını oluştur"),
    ("week1", "kpis", "hr_od", 7, "Turn the plan into performance indicators",
     "تحويل الخطة إلى مؤشرات أداء", "Planı performans göstergelerine dönüştür"),
    ("week1", "kpis", "employee", 7, "Attend the first-week meeting to discuss the plan",
     "حضور اجتماع الأسبوع الأول لمناقشة الخطة", "Planı görüşmek için ilk hafta toplantısına katıl"),
    ("week1", "training_plan", "hr_training", 7, "Provide customised training courses",
     "توفير دورات تدريبية مخصصة", "Kişiye özel eğitim kursları sağla"),
    ("month1_2", "followup_od", "hr_od", 30, "First-month feedback meeting (OD)",
     "اجتماع متابعة الشهر الأول (OD)", "Birinci ay geri bildirim toplantısı (OD)"),
    ("month1_2", "followup_od", "hr_od", 60, "Second-month feedback meeting (OD)",
     "اجتماع متابعة الشهر الثاني (OD)", "İkinci ay geri bildirim toplantısı (OD)"),
    ("month1_2", "followup_od", "employee", 30, "Attend the first-month feedback meeting",
     "حضور اجتماع متابعة الشهر الأول", "Birinci ay geri bildirim toplantısına katıl"),
    ("month1_2", "followup_od", "employee", 60, "Attend the second-month feedback meeting",
     "حضور اجتماع متابعة الشهر الثاني", "İkinci ay geri bildirim toplantısına katıl"),
    ("month1_2", "followup_hm", "hiring_manager", 30, "First-month feedback meeting (hiring manager)",
     "اجتماع متابعة الشهر الأول (مدير التوظيف)", "Birinci ay geri bildirim toplantısı (işe alım yöneticisi)"),
    ("month1_2", "followup_hm", "hiring_manager", 60, "Second-month feedback meeting (hiring manager)",
     "اجتماع متابعة الشهر الثاني (مدير التوظيف)", "İkinci ay geri bildirim toplantısı (işe alım yöneticisi)"),
    ("pre_day90", "probation_form", "hr_recruiter", 83, "Send the probation evaluation form to the hiring manager",
     "إرسال نموذج تقييم فترة الاختبار لمدير التوظيف", "Deneme süresi değerlendirme formunu işe alım yöneticisine gönder"),
]


def create_and_seed(conn):
    from app.db import utcnow
    from app.hrm.recruit.schema import add_columns
    conn.executescript(SCHEMA)
    conn.commit()
    add_columns(conn, (("prob_appeals", "waived", "INTEGER DEFAULT 0"),    # 'no appeal' recorded by HR
                       ("hrm_onb_plans", "exit_id", "INTEGER")))           # the P2.5 exit a dismissal opened
    # ---- HR lane J: import staging, candidate files, survey answers, IT hand-offs ----
    from app.hrm.recruit.extras_j import create as _j_create
    _j_create(conn)
    # ---- end lane J ----
    now = utcnow()
    try:
        if not conn.execute("SELECT id FROM hrm_onb_templates WHERE code='STD'").fetchone():
            tid = conn.execute(
                "INSERT INTO hrm_onb_templates (code, name_en, name_ar, name_tr, category, is_default, active, "
                "created_at) VALUES ('STD',?,?,?,'standard',1,1,?)",
                ("Standard onboarding (day 1 to day 90)", "التهيئة القياسية (من اليوم الأول إلى اليوم 90)",
                 "Standart işe alıştırma (1. günden 90. güne)", now)).lastrowid
            for i, (ph, step, owner, off, en, ar, tr) in enumerate(DEFAULT_TASKS):
                conn.execute("INSERT INTO hrm_onb_template_tasks (template_id, phase, step_key, title_en, title_ar, "
                             "title_tr, owner, offset_days, required, sort) VALUES (?,?,?,?,?,?,?,?,1,?)",
                             (tid, ph, step, en, ar, tr, owner, off, i))
        conn.commit()
    except Exception:
        conn.rollback()

"""
HR lane E — performance tables. Additive only, `id INTEGER PRIMARY KEY` everywhere.
Runs after app.hrm.schema (prob_employees columns, workflow tables).

  hrm_appr_templates / hrm_appr_criteria   what a review rates (competencies + weights)
  hrm_appr_cycles                          one appraisal round: period, scale, population
  hrm_appr_reviews                         one employee in one cycle (+ its p7a_appraisal instance)
  hrm_appr_goals                           weighted goals / KPIs of a review (manual or onboarding)
  hrm_appr_scores                          criterion ratings of a review
  hrm_pips / hrm_pip_checkins              performance improvement plans
  hrm_lc_cases                             lifecycle milestone cases (probation / contract end): owner, decision
Ratings are small integers on the cycle's scale; computed scores are Decimal text.
"""

import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_appr_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    goals_weight TEXT DEFAULT '60',          -- % of the overall score from goals (rest = criteria)
    scale_json TEXT,                         -- the rating words a cycle on this template starts with; empty = the standard ones
    paper TEXT,                              -- the paper form it prints as: staff = Arabic + English; empty = the worker's, Arabic + Turkish
    active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_appr_criteria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL, competency_id INTEGER,   -- hrm_competencies (lane D library), optional
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT, description TEXT, description_ar TEXT, description_tr TEXT,
    weight TEXT DEFAULT '0', sort INTEGER DEFAULT 0,
    part TEXT                                -- the paper form's table it stands in: work / conduct; empty = no parts
);
CREATE INDEX IF NOT EXISTS ix_hrm_apcr_tpl ON hrm_appr_criteria(template_id);

CREATE TABLE IF NOT EXISTS hrm_appr_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, name TEXT NOT NULL, period_from TEXT, period_to TEXT,
    self_due TEXT, manager_due TEXT,
    template_id INTEGER, scale_json TEXT, self_review INTEGER DEFAULT 1,
    population_json TEXT,                    -- {"dept_id": [..], "job_id": [..], "section_id": [..]}; empty = everyone active
    status TEXT DEFAULT 'draft',             -- draft / open / closed / cancelled
    launched_by TEXT, launched_at TEXT, closed_by TEXT, closed_at TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS hrm_appr_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    manager_employee_id INTEGER, onb_plan_id INTEGER,
    status TEXT DEFAULT 'self_review',       -- self_review / manager_review / manager_confirm / calibration / fm_approval / pending_signoff /
                                             -- shared / appealed / completed / cancelled
    self_comment TEXT, self_submitted_at TEXT,
    manager_comment TEXT, manager_submitted_at TEXT, manager_user_id INTEGER,
    improve TEXT,                            -- the QR card's "what needs to improve": may be about conduct, never a training need
    facts_json TEXT,                         -- set = sent with the Sign button; in it, boxes a rater typed while that was allowed
    training_needs TEXT, needs_course_ids TEXT,
    score TEXT, goal_score TEXT, criteria_score TEXT,      -- Decimal text, from the manager ratings
    final_rating INTEGER, calibration_note TEXT, calibrated_by INTEGER, calibrated_at TEXT,
    signed_by INTEGER, signed_at TEXT, shared_at TEXT,
    ack_kind TEXT, ack_comment TEXT, ack_witness_employee_id INTEGER, ack_recorded_by INTEGER, ack_at TEXT,
    appeal_status TEXT, appeal_grounds TEXT, appeal_at TEXT,
    appeal_outcome TEXT, appeal_decided_by INTEGER, appeal_decided_at TEXT,
    wf_instance_id INTEGER, completed_at TEXT, created_at TEXT, updated_at TEXT,
    cancel_reason TEXT, cancelled_by INTEGER, cancelled_at TEXT,
    version_no INTEGER                       -- which hrm_appr_versions row the marks are (NULL: sent before versions were kept)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_aprv_cycle_emp ON hrm_appr_reviews(cycle_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_aprv_emp ON hrm_appr_reviews(employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_aprv_mgr ON hrm_appr_reviews(manager_employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_appr_goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL,
    level TEXT DEFAULT 'individual',         -- company / department / team / individual
    title TEXT NOT NULL, measure TEXT, target TEXT,
    weight TEXT DEFAULT '0',
    self_rating INTEGER, manager_rating INTEGER, manager_note TEXT,
    source TEXT DEFAULT 'manual',            -- manual / onboarding
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_apgl_rev ON hrm_appr_goals(review_id);

-- the marks as they were each time somebody sent them: the supervisor's, then those of the manager above who changed them. Never edited.
CREATE TABLE IF NOT EXISTS hrm_appr_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL, no INTEGER NOT NULL,
    user_id INTEGER, created_at TEXT,        -- who gave them, and when
    confirmed_by INTEGER, confirmed_at TEXT, -- the manager above who confirmed these very marks
    pct TEXT, data TEXT NOT NULL             -- the total in %; perf.services._marks() as JSON
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_apvr_no ON hrm_appr_versions(review_id, no);

-- the form's four boxes from HR's own file, one row a person: what the form shows in place of the system's records
CREATE TABLE IF NOT EXISTS hrm_appr_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    data TEXT NOT NULL,                      -- {"warnings": "1", "absent": "3", "penalties": "0", "leave": "7"}
    at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_apfa ON hrm_appr_facts(cycle_id, employee_id);

CREATE TABLE IF NOT EXISTS hrm_appr_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL, criterion_id INTEGER NOT NULL,
    self_rating INTEGER, manager_rating INTEGER, note TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_apsc ON hrm_appr_scores(review_id, criterion_id);

CREATE TABLE IF NOT EXISTS hrm_pips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, review_id INTEGER,
    start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    reason TEXT NOT NULL, objectives TEXT NOT NULL, support TEXT,
    status TEXT DEFAULT 'draft',             -- draft / active / closed / cancelled
    outcome TEXT, outcome_note TEXT,         -- passed / extended / failed
    created_by INTEGER, activated_by INTEGER, activated_at TEXT,
    employee_ack_at TEXT, closed_by INTEGER, closed_at TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_pip_emp ON hrm_pips(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_pip_checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pip_id INTEGER NOT NULL, on_date TEXT NOT NULL,
    progress TEXT NOT NULL,                  -- on_track / at_risk / off_track
    note TEXT NOT NULL, by_user INTEGER, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_pipc ON hrm_pip_checkins(pip_id);

CREATE TABLE IF NOT EXISTS hrm_lc_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, case_type TEXT NOT NULL,       -- probation / contract
    employee_id INTEGER NOT NULL, milestone_date TEXT NOT NULL, contract_id INTEGER,
    status TEXT DEFAULT 'open',              -- open / escalated / decided
    decision TEXT, note TEXT, decided_by INTEGER, decided_at TEXT, escalated_at TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_lc ON hrm_lc_cases(employee_id, case_type, milestone_date);
"""

# A starting template only (an editable row, created once when the table is empty):
# generic factory competencies, equal weights. HR changes or replaces it.
_DEFAULT_TEMPLATE = ("Standard appraisal", "التقييم القياسي", "Standart değerlendirme")
_DEFAULT_CRITERIA = [
    ("Quality of work", "جودة العمل", "İş kalitesi"),
    ("Productivity", "الإنتاجية", "Verimlilik"),
    ("Attendance and discipline", "الانضباط والحضور", "Devam ve disiplin"),
    ("Teamwork", "العمل الجماعي", "Takım çalışması"),
    ("Safety and compliance", "السلامة والالتزام", "Güvenlik ve uyum"),
]

# The factory's own yearly form for a worker ("Performance Appraisal Evaluation Form - Final 2025"): the Arabic and Turkish
# are its words exactly as printed, typing slips included, because HR knows the form by them. The first six marks are its
# work part, the rest its conduct part. A normal, editable template, created once.
_WORKER_TEMPLATE = ("Comprehensive worker appraisal form (year end)", "نموذج تقييم الأداء الشامل للعامل (نهاية العام)",
                    "Kapsamlı Çalışan Performans Değerlendirme Formu (Yıl Sonu)")
_FORM_SCALE = [          # the words both forms print; the English is the employee form's
    {"v": 1, "en": "Poor / Unsatisfactory (Does Not Meet Expectations)", "ar": "ضعيف (لا يلبي التوقعات)", "tr": "Zayıf (beklentileri karşılamıyor)"},
    {"v": 2, "en": "Acceptable / Needs Improvement (Partially Meets Expectations)", "ar": "مقبول (يلبي التوقعات جزئيًا)", "tr": "Kabul edilebilir (beklentileri kısmen karşılıyor)"},
    {"v": 3, "en": "Good (Meets Expectations)", "ar": "جيد (يلبي التوقعات)", "tr": "İyi (beklentileri karşılıyor)"},
    {"v": 4, "en": "Very Good (Partially Exceeds Expectations)", "ar": "جيد جدا (يفوق التوقعات جزئيًا)", "tr": "Çok iyi (beklentileri kısmen aşıyor)"},
    {"v": 5, "en": "Excellent (Exceeds Expectations)", "ar": "ممتاز (يفوق التوقعات)", "tr": "Mükemmel (beklentileri aşıyor)"},
]
_WORKER_CRITERIA = [
    ("20", "Technical skill and range", "العمق والكفاءة الفنية المتخصصة", "Derinlik ve uzmanlaşmış teknik uzmanlık",
     "Has the technical skill the job needs. How many machines or operations does the worker master, compared with what the job asks for?",
     "مدى امتلاك الموظف للمهارة الفنية المطلوبة، ومدى اتساع نطاق مهاراته (عدد الماكينات أو العمليات التي يتقنها) مقارنة بمتطلبات الوظيفية.",
     "Çalışanın gerekli teknik becerilere sahip olma derecesi ve becerilerinin genişliği (uzman oldukları makine veya süreç sayısı) iş gereksinimlerine kıyasla."),
    ("15", "Output and meeting the target", "الإنتاجية والالتزام بالهدف", "Üretkenlik ve hedefe bağlılık",
     "Does the worker reach the daily or weekly quantity? Compare the quantity produced with the quantity required.",
     "هل العامل يحقق الكمية المحددة له يومياً/أسبوعياً؟ (قارن بين الكمية المنتجة الفعلية والكمية المطلوبة)",
     "çalışan kendisine belirlenen günlük/haftalık üretim miktarını gerçkleştiriyor mu ? (gerçeklenen üretim miktarını ,hedeflenen üretim miktarıyla karşılaştırın"),
    ("15", "Quality of work (defect rate)", "جودة العمل (معدل العيوب)", "İş Kalitesi (Hata Oranı)",
     "How many faulty pieces came back from quality for this worker to redo? Fewer is better.",
     "كم عدد القطع المعيبة التي عادت من قسم الجودة إلى هذا العامل لإعادة العمل عليها؟ (كلما قلّ العدد كان أفضل)",
     "kalite bölümünden bu işçiye yeniden işlem yapması için geri dönen hatalı parça sayısı kaçtır ? ( sayı ne kazar azsa o kadar iyidir"),
    ("10", "Efficiency and speed on the machine", "الكفاءة والسرعة على الماكينة", "Çalışan Verimliliği ve Makine Hızı",
     "Does the worker keep the standard speed? Can they work on more than one type of machine?",
     "هل العامل يعمل بالسرعة القياسية المطلوبة؟ هل يتقن العمل على أكثر من نوع ماكينة؟",
     "çalışan istenen standart hızla çalışıyor mu? Birden fazla makine türünde çalışma biliyor mu"),
    ("5", "Use of materials", "كفاءة استخدام الموارد", "Kaynak Kullanım Verimliliği",
     "Does the worker waste fabric or thread? Are the machine and tools kept clean to avoid breakdowns?",
     "هل يهدر العامل في الخامات (قماش، خيوط) أثناء العمل؟ هل يحافظ على نظافة الماكينة وأدواته لتجنب الأعطال؟",
     "işçi çalışma süresinde malzemler (kumaş,iplik) israf ediyor mu ? Makine ve araçlarının temizliğine özen gösteriyor mu"),
    ("5", "Safety and cleanliness", "الالتزام بمعايير السلامة والنظافة", "İş Sağlığı ve Güvenliği (İSG) ve Hijyen Standartlarına Uyum",
     "Does the worker wear the protective equipment? Is the work area tidy and clean, so accidents are avoided?",
     "هل يرتدي أدوات السلامة (PPE)؟ هل منطقته منظمة ونظيفة لتقليل الحوادث؟",
     "çalışan kişisel koruyucu donanımını (PPE) takıyor mu ? Çalışma alanı düzenli ve temiz mi ? İş kazalarını önleyecek durumda mı"),
    ("10", "Attendance and punctuality", "الحضور والانضباط في المواعيد", "Devam ve zaman disiplinine uyum",
     "How often was the worker late or slow to start? How many absences without permission?",
     "كم مرة تأخر العامل عن الحضور أو بدء العمل؟ وكم عدد مرات الغياب غير المبرر؟",
     "Mazeretsiz devamsizliğini veya işe başlama saatına geç kaldığını kaç kez olmuştur"),
    ("5", "Response to instructions and change", "الاستجابة للتوجيهات والتغيير", "Yönlendirmelere ve Değişime Uyum sağlama",
     "Does the worker calmly accept a change in the way of working, and follow instructions exactly?",
     "هل يتقبل بهدوء تعليمات المشرف بتغييرطريقة العمل؟ هل ينفذ التعليمات بدقة؟",
     "çalışan süpervizörün iş yapma şeklini değiştirme talimatlarını sakin bir şekilde kabul edip dikkat ile uguluyor mu"),
    ("5", "Cooperation and team spirit", "التعاون وروح الفريق", "İşbirliği ve Ekip Ruhu",
     "Does the worker help colleagues and keep the work flowing on the line without holding it up?",
     "هل يساعد زملاءه؟ هل يتصرف بطريقة تضمن استمرارية \"تدفق العمل\" على الخط دون تعطيل؟",
     "iş arkadaşlarını yardımcı oluyor mu ? Hattaki iş akışının kesintiye uğramadan devam etmesini sağlayacak şekilde harekaet ediyor mu"),
    ("5", "Initiative and reporting problems", "المبادرة والإبلاغ عن المشاكل", "İnisiyatif Alma Ve sorunları zamanında bildirme",
     "Does the worker report a small machine fault or missing material at once, before it gets worse?",
     "هل يبلغ المشرف فوراً عن أي عطل بسيط في الماكينة أو نقص في الخامات قبل أن تتفاقم المشكلة؟",
     "Makinedeki küçük bir arızayı veya hammadde eksikliğini büyümeden önce süpervizörüne zamanında bildiriyor mu"),
    ("5", "Respect and working relations", "العلاقات المهنية والاحترام", "Mesleki İlişkiler ve Saygı",
     "Does the worker treat colleagues and supervisors with respect? Any trouble or disputes at work?",
     "هل يتعامل باحترام مع زملاءه والمشرفين؟ هل يسبب مشاكل أو خلافات داخل العمل؟",
     "arkadaşlarına ve süpervizörlerine saygı gösteriyor mu? İş yerinde sorun veya anlaşmazlık çıkarıyor mu"),
]

# The same for an employee ("Performance Appraisal - White Collar"): the Arabic and English are its words as printed, typing
# slips included; the Turkish is ours, for a Turkish reader. The first five marks are its work part.
_STAFF_TEMPLATE = ("Employee Performance Evaluation Form (Year-End)", "نموذج تقييم الأداء الشامل للموظف (نهاية العام)",
                   "Personel Performans Değerlendirme Formu (Yıl Sonu)")
_STAFF_CRITERIA = [
    ("25", "Achieving Set Objectives (KPIs)", "تحقيق الأهداف المحددة (KPIs)", "Belirlenen hedeflere ulaşma (KPI)",
     "Measures the employee's achievement of pre-agreed essential quantitative and qualitative objectives",
     "قياس مدى إنجاز الموظف للأهداف الكمية والنوعية الأساسية المتفق عليها مسبقاً",
     "Çalışanın önceden üzerinde anlaşılan temel nicel ve nitel hedefleri ne ölçüde gerçekleştirdiğini ölçer."),
    ("15", "Work Quality and Accuracy", "جودة العمل والدقة", "İş kalitesi ve doğruluk",
     "Measures the accuracy and completeness of the employee's outputs. This includes ensuring reports, documents, inputs, and correspondence are error-free",
     "قياس مدى دقة واكتمال المخرجات للموظف. يشمل ذلك خلو التقارير، المستندات، المدخلات، والمراسلات من الأخطاء",
     "Çalışanın çıktılarının doğruluğunu ve eksiksizliğini ölçer. Raporların, belgelerin, girişlerin ve yazışmaların hatasız olması buna dahildir."),
    ("10", "Job Knowledge and Expertise", "المعرفة والخبرة الوظيفية", "İş bilgisi ve uzmanlık",
     "Does the employee know exactly what they are doing? Does the employee possess the necessary technical skills (such as programs, procedures, regulations) to perform their job with high efficiency",
     "هل يعرف الموظف بالضبط ما يفعله؟ وهل يمتلك المهارات التقنية اللازمة (مثل البرامج، الإجراءات، القوانين) لإنجاز عمله بكفاءة عالية؟",
     "Çalışan ne yaptığını tam olarak biliyor mu? İşini yüksek verimle yapmak için gereken teknik becerilere (programlar, prosedürler, mevzuat gibi) sahip mi?"),
    ("10", "Organization and Time Management", "التنظيم وإدارة الوقت", "Organizasyon ve zaman yönetimi",
     "Evaluating the employee's ability to plan work, set the right priorities for multiple tasks, and manage their time to ensure adherence to deadlines and avoid delaying others' work",
     "تقييم قدرة الموظف على التخطيط الفعال، تحديد الأولويات الصحيحة للمهام المتعددة، وإدارة وقته بشكل يضمن الالتزام بالمواعيد النهائية وعدم تأخير عمل الآخرين",
     "Çalışanın işi planlama, birden fazla görev için doğru öncelikleri belirleme ve zamanını son tarihlere uyacak, başkalarının işini geciktirmeyecek şekilde yönetme becerisini değerlendirir."),
    ("10", "Problem Solving and Decision Making", "حل المشكلات واتخاذ القرار", "Problem çözme ve karar verme",
     "Evaluating the employee's ability to analyze complex situations, diagnose the root causes of problems, and proactively propose or make logical and effective decisions within their scope of authority",
     "تقييم قدرة الموظف على تحليل المواقف المعقدة، تشخيص جذور المشكلات، والمبادرة باقتراح أو اتخاذ قرارات منطقية وفعالة ضمن نطاق سلطته",
     "Çalışanın karmaşık durumları analiz etme, sorunların temel nedenlerini belirleme ve yetkisi dahilinde mantıklı ve etkili kararlar önerme veya alma becerisini değerlendirir."),
    ("10", "Attendance and Punctuality", "الحضور والانضباط في المواعيد", "Devam ve zaman disiplinine uyum",
     "How many times was the employee late for work or starting work? What is the number of unauthorized absences",
     "كم مرة تأخر العامل عن الحضور أو بدء العمل؟ وكم عدد مرات الغياب غير المبرر؟",
     "Çalışan işe kaç kez geç geldi veya işe geç başladı? İzinsiz devamsızlık sayısı kaçtır?"),
    ("10", "Initiative and Self-Development", "المبادرة والتطوير الذاتي", "İnisiyatif ve kişisel gelişim",
     "Does the employee always wait for instructions, or do they take the initiative to work and solve problems? Do they attempt to learn new things to develop themselves and their work",
     "هل الموظف ينتظر دائماً التعليمات أم يبادر بالعمل وحل المشاكل؟ هل يحاول تعلم أشياء جديدة لتطوير نفسه وعمله؟",
     "Çalışan her zaman talimat mı bekliyor, yoksa çalışmak ve sorunları çözmek için inisiyatif alıyor mu? Kendini ve işini geliştirmek için yeni şeyler öğrenmeye çalışıyor mu?"),
    ("10", "Professional Relationships and Respect", "العلاقات المهنية والاحترام", "Mesleki İlişkiler ve Saygı",
     "Does the employee commenicate with colleagues, managers, and other departments with courtesy and respect? Do they contribute to creating a positive work environment? Can they clearly convey ideas without causing conflicts? Do they share information and provide assistance when others need it?",
     "هل يتعامل الموظف مع الزملاء والمديرين والأقسام الأخرى بأدب واحترام؟ هل يسهم في خلق بيئة عمل إيجابية؟ هل يستطيع إيصال الأفكار بوضوح دون التسبب في خلافات؟  وهل يشارك معلوماته ويقدم المساعدة عندما يحتاجها الآخرون؟",
     "Çalışan iş arkadaşları, yöneticiler ve diğer bölümlerle nezaket ve saygı içinde iletişim kuruyor mu? Olumlu bir çalışma ortamına katkıda bulunuyor mu? Fikirlerini anlaşmazlığa yol açmadan açıkça aktarabiliyor mu? Başkaları ihtiyaç duyduğunda bilgisini paylaşıp yardım ediyor mu?"),
]

# setting that remembers the form was created, its paper, title, criteria, how many of them are the work part
_FORMS = [("perf.worker_template", None, _WORKER_TEMPLATE, _WORKER_CRITERIA, 6), ("perf.staff_template", "staff", _STAFF_TEMPLATE, _STAFF_CRITERIA, 5)]



_ADDED_COLUMNS = [("hrm_appr_reviews", "cancel_reason", "TEXT"), ("hrm_appr_reviews", "cancelled_by", "INTEGER"),
                  ("hrm_appr_reviews", "cancelled_at", "TEXT"), ("hrm_appr_reviews", "improve", "TEXT"),
                  ("hrm_appr_reviews", "facts_json", "TEXT"), ("hrm_appr_reviews", "version_no", "INTEGER"),
                  ("hrm_appr_criteria", "description_ar", "TEXT"),
                  ("hrm_appr_criteria", "description_tr", "TEXT"), ("hrm_appr_criteria", "part", "TEXT"),
                  ("hrm_appr_templates", "scale_json", "TEXT"), ("hrm_appr_templates", "paper", "TEXT")]


def upgrade_open(conn):
    """Columns added since this database was made; and an appraisal already open keeps the steps it started with: it gets today's
    (the manager above confirms, the factory manager approves). At every start, and on every pass of the scheduler: a start may
    find the tables locked by the old server or a backup."""
    from app.hrm.processes import PROCESSES
    from app.hrm.schema import _columns, _try
    have = {t: _columns(conn, t) or set() for t, _c, _y in _ADDED_COLUMNS}
    for table, col, typ in _ADDED_COLUMNS:
        if have[table] and col not in have[table]:
            _try(conn, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    now_ = PROCESSES["p7a_appraisal"]
    _try(conn, "UPDATE hrm_wf_instances SET definition_json=?, version=? WHERE process_key='p7a_appraisal' AND status='open' AND version<?",
         (json.dumps(now_), now_["version"], now_["version"]))


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    from app.hrm.schema import _try
    upgrade_open(conn)
    # days to appeal after the acknowledgement: empty until HR decides = only while the cycle is open
    _try(conn, "INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
         ("perf.appeal_days", "", utcnow(), "system"))
    try:
        if not conn.execute("SELECT id FROM hrm_appr_templates LIMIT 1").fetchone():
            now = utcnow()
            tid = conn.execute("INSERT INTO hrm_appr_templates (name_en, name_ar, name_tr, goals_weight, active, "
                               "created_by, created_at, updated_at) VALUES (?,?,?,'60',1,'system',?,?)",
                               _DEFAULT_TEMPLATE + (now, now)).lastrowid
            for i, (en, ar, tr) in enumerate(_DEFAULT_CRITERIA):
                conn.execute("INSERT INTO hrm_appr_criteria (template_id, name_en, name_ar, name_tr, weight, sort) "
                             "VALUES (?,?,?,?,'20',?)", (tid, en, ar, tr, i))
            conn.commit()
        # each once, whatever HR later does with it: the setting remembers it was created
        for key, paper, names, marks, n_work in _FORMS:
            if conn.execute("SELECT value FROM hrm_settings WHERE key=?", (key,)).fetchone():
                continue
            now = utcnow()
            tid = conn.execute("INSERT INTO hrm_appr_templates (name_en, name_ar, name_tr, goals_weight, active, "
                               "created_by, created_at, updated_at, scale_json, paper) VALUES (?,?,?,'0',1,'system',?,?,?,?)",
                               names + (now, now, json.dumps(_FORM_SCALE, ensure_ascii=False), paper)).lastrowid
            for i, (w, en, ar, tr, d_en, d_ar, d_tr) in enumerate(marks):
                conn.execute("INSERT INTO hrm_appr_criteria (template_id, name_en, name_ar, name_tr, description, "
                             "description_ar, description_tr, weight, sort, part) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (tid, en, ar, tr, d_en, d_ar, d_tr, w, i, "work" if i < n_work else "conduct"))
            conn.execute("INSERT INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,'system')", (key, str(tid), now))
            conn.commit()
    except Exception:
        conn.rollback()

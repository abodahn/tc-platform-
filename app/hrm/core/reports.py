"""HR lane A — report declarations for the shared reporting engine (/reporting).

Declaration only (no DB work at import). Work data only: no national ID, bank,
salary or exit-interview reason. The engine cannot apply users.scope_department,
and every view offers CSV / XLSX / PDF: gated by hrm_data_export (HR management only).
"""
from app.services import reporting as R

_MOD = dict(module="hrm", module_label="Human Resources", module_label_ar="الموارد البشرية",
            module_label_tr="İnsan Kaynakları", perm="hrm_data_export")
_ACTIVE = "CASE WHEN e.employment_status='active' THEN 1 ELSE 0 END"
_STATUS_OPTS = [("active", "Active", "نشط", "Aktif"), ("draft", "File being opened", "ملف قيد الفتح", "Dosya açılıyor"),
                ("exited", "Exited", "انتهت خدمته", "Ayrıldı")]

R.register(
    key="hrm_core_headcount", **_MOD,
    title="Headcount", title_ar="عدد العاملين", title_tr="Personel sayısı",
    desc="Every employee file with department, job and status.",
    desc_ar="كل ملفات العاملين بالإدارة والوظيفة والحالة.",
    desc_tr="Departman, görev ve durumuyla her personel dosyası.",
    select="e.employee_code AS code, e.employee_name AS name, COALESCE(d.name_en, e.department) AS department, "
           "j.name_en AS job, e.hire_date AS hire_date, e.employment_status AS status",
    frm="prob_employees e LEFT JOIN hrm_departments d ON d.id = e.dept_id LEFT JOIN hrm_jobs j ON j.id = e.job_id",
    base_where=["COALESCE(e.is_deleted,0) = 0"],
    date_col="e.hire_date",
    order="e.employee_code",
    columns=[
        R.col("code", "Code", "الكود", "Sicil"),
        R.col("name", "Name", "الاسم", "Ad"),
        R.col("department", "Department", "الإدارة", "Departman"),
        R.col("job", "Job", "الوظيفة", "Görev"),
        R.col("hire_date", "Hired", "تاريخ التعيين", "İşe giriş", "date"),
        R.col("status", "Status", "الحالة", "Durum"),
    ],
    filters=[
        R.filt("status", "Status", "الحالة", "Durum", "e.employment_status", "select", "=", _STATUS_OPTS),
        R.filt("department", "Department", "الإدارة", "Departman", "COALESCE(d.name_en, e.department)"),
    ],
    kpis=[
        R.kpi("files", "Files", "الملفات", "Dosya", "COUNT(*)", better="none"),
        R.kpi("active", "Active", "نشط", "Aktif", f"SUM({_ACTIVE})", better="none"),
    ],
    chart=R.chart("bar", "COALESCE(d.name_en, e.department, '—')", f"SUM({_ACTIVE})",
                  "COALESCE(d.name_en, e.department, '—')", "Active by department", "النشطون حسب الإدارة",
                  "Departmana göre aktif"),
)

R.register(
    key="hrm_core_contracts", **_MOD,
    title="Contracts by end date", title_ar="العقود حسب تاريخ الانتهاء", title_tr="Bitiş tarihine göre sözleşmeler",
    desc="Contracts of record, soonest end first — the renewal watchlist.",
    desc_ar="عقود العاملين، الأقرب انتهاءً أولاً — قائمة متابعة التجديد.",
    desc_tr="Kayıtlı sözleşmeler, en yakın bitiş önce — yenileme listesi.",
    select="c.contract_no AS contract_no, e.employee_code AS code, e.employee_name AS name, "
           "c.contract_type AS contract_type, c.start_date AS start_date, c.end_date AS end_date, c.status AS status",
    frm="hrm_contracts c JOIN prob_employees e ON e.id = c.employee_id",
    date_col="c.end_date",
    order="c.end_date",
    columns=[
        R.col("contract_no", "Contract", "العقد", "Sözleşme"),
        R.col("code", "Code", "الكود", "Sicil"),
        R.col("name", "Name", "الاسم", "Ad"),
        R.col("contract_type", "Type", "النوع", "Tür"),
        R.col("start_date", "Start", "البداية", "Başlangıç", "date"),
        R.col("end_date", "End", "النهاية", "Bitiş", "date"),
        R.col("status", "Status", "الحالة", "Durum"),
    ],
    filters=[
        R.filt("status", "Status", "الحالة", "Durum", "c.status", "select", "=",
               [("active", "Active", "سارٍ", "Aktif"), ("expired", "Expired", "منتهٍ", "Süresi doldu"),
                ("superseded", "Renewed", "مُجدَّد", "Yenilendi"), ("ended", "Ended", "انتهى", "Sona erdi")]),
    ],
    kpis=[R.kpi("contracts", "Contracts", "العقود", "Sözleşme", "COUNT(*)", better="none")],
)

R.register(
    key="hrm_core_exits", **_MOD,
    title="Exits & turnover", title_ar="إنهاء الخدمة ودوران العمالة", title_tr="Ayrılışlar ve devir",
    desc="End-of-service cases by last working day (reasons stay confidential on /hr/exits/insights).",
    desc_ar="حالات إنهاء الخدمة حسب آخر يوم عمل (الأسباب سرية في صفحة التحليلات).",
    desc_tr="Son iş gününe göre ayrılış dosyaları (nedenler gizli kalır).",
    select="x.reference AS reference, e.employee_code AS code, e.employee_name AS name, "
           "COALESCE(d.name_en, e.department) AS department, x.kind AS kind, x.lwd AS lwd, x.status AS status",
    frm="hrm_exits x JOIN prob_employees e ON e.id = x.employee_id LEFT JOIN hrm_departments d ON d.id = e.dept_id",
    base_where=["x.status <> 'cancelled'"],
    date_col="x.lwd",
    order="x.lwd DESC",
    columns=[
        R.col("reference", "Reference", "المرجع", "Referans"),
        R.col("code", "Code", "الكود", "Sicil"),
        R.col("name", "Name", "الاسم", "Ad"),
        R.col("department", "Department", "الإدارة", "Departman"),
        R.col("kind", "Type", "النوع", "Tür"),
        R.col("lwd", "Last working day", "آخر يوم عمل", "Son iş günü", "date"),
        R.col("status", "Status", "الحالة", "Durum"),
    ],
    filters=[
        R.filt("kind", "Type", "النوع", "Tür", "x.kind", "select", "=",
               [("resignation", "Resignation", "استقالة", "İstifa"), ("termination", "Termination", "فصل", "Fesih"),
                ("end_of_contract", "End of contract", "انتهاء العقد", "Sözleşme sonu"),
                ("retirement", "Retirement", "تقاعد", "Emeklilik"), ("death", "Death", "وفاة", "Vefat")]),
    ],
    kpis=[
        R.kpi("exits", "Exits", "حالات الإنهاء", "Ayrılış", "COUNT(*)", better="down"),
        R.kpi("resignations", "Resignations", "الاستقالات", "İstifa",
              "SUM(CASE WHEN x.kind='resignation' THEN 1 ELSE 0 END)", better="down"),
    ],
    chart=R.chart("trend", "substr(x.lwd, 1, 7)", "COUNT(*)", "substr(x.lwd, 1, 7)",
                  "Exits per month", "حالات الإنهاء شهرياً", "Aylık ayrılış"),
)

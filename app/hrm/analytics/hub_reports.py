"""HR lane I — report declarations for the shared reporting hub (/reporting).

Declaration only (no DB work at import). Work data only: no national ID, passport, bank or
salary. The hub cannot apply users.scope_department and offers CSV / XLSX / PDF on every
report, so like lane A's HR reports these are gated by hrm_data_export. The full set, with
department scope, anonymity rules and audited Excel, is /hr/reports: turnover (a ratio of two
headcounts), payroll (amount-gated), training, employee relations (anonymised) and safety are
computed there and deliberately not offered here.
"""
from app.services import reporting as R

_MOD = dict(module="hrm", module_label="Human Resources", module_label_ar="الموارد البشرية",
            module_label_tr="İnsan Kaynakları", perm="hrm_data_export")
_EMP = "prob_employees e LEFT JOIN hrm_departments d ON d.id = e.dept_id"
_DEPT = "COALESCE(d.name_en, e.department, '—')"
_C = lambda k, en, ar, tr, kind="text": R.col(k, en, ar, tr, kind)          # noqa: E731
_HIRE = "COALESCE(e.hire_date, e.joining_date)"            # as /hr/reports (analytics.services.hire)
_LIVE = ["COALESCE(e.is_deleted,0) = 0", "COALESCE(e.employment_status, 'active') NOT IN ('draft', 'exited')",
         "(e.employment_status = 'active' OR COALESCE(e.active, 1) = 1)"]

R.register(
    key="hrm_an_headcount", **_MOD,
    title="Headcount", title_ar="عدد العاملين", title_tr="Personel sayısı",
    desc="Employees on the books now, by department.", desc_ar="العاملون المسجلون حالياً حسب الإدارة.",
    desc_tr="Şu anda kayıtlı personel, departmana göre.",
    select=f"{_DEPT} AS department, COUNT(*) AS headcount",
    frm=_EMP, base_where=_LIVE, group=_DEPT, order="headcount DESC",
    columns=[_C("department", "Department", "الإدارة", "Departman"),
             _C("headcount", "Headcount", "عدد العاملين", "Personel", "num")],
    kpis=[R.kpi("headcount", "Headcount", "عدد العاملين", "Personel", "SUM(headcount)", better="none")],
    chart=R.chart("bar", _DEPT, "COUNT(*)", _DEPT, "Headcount by department", "عدد العاملين حسب الإدارة",
                  "Departmana göre personel"),
)

R.register(
    key="hrm_an_absence", **_MOD,
    title="Absence", title_ar="الغياب", title_tr="Devamsızlık",
    desc="Days worked, absent and on unpaid leave per department and month (closed attendance months).",
    desc_ar="أيام العمل والغياب والإجازة بدون أجر لكل إدارة وشهر (من الشهور المقفلة).",
    desc_tr="Departman ve ay başına çalışılan, devamsız ve ücretsiz izinli günler (kapanmış aylar).",
    select=f"{_DEPT} AS department, a.period AS period, ROUND(SUM(CAST(a.worked_days AS NUMERIC)), 1) AS worked, "
           "ROUND(SUM(CAST(a.absent_days AS NUMERIC)), 1) AS absent, "
           "ROUND(SUM(CAST(a.unpaid_leave_days AS NUMERIC)), 1) AS unpaid",
    frm="hrm_att_month_totals a JOIN prob_employees e ON e.id = a.employee_id "
        "LEFT JOIN hrm_departments d ON d.id = e.dept_id",
    group=f"{_DEPT}, a.period", date_col="(a.period || '-01')", order="period DESC, department",
    columns=[_C("department", "Department", "الإدارة", "Departman"), _C("period", "Month", "الشهر", "Ay"),
             _C("worked", "Days worked", "أيام العمل", "Çalışılan gün", "num"),
             _C("absent", "Days absent", "أيام الغياب", "Devamsız gün", "num"),
             _C("unpaid", "Unpaid leave days", "أيام الإجازة بدون أجر", "Ücretsiz izin günü", "num")],
    kpis=[R.kpi("absent", "Days absent", "أيام الغياب", "Devamsız gün", "SUM(absent)", better="down")],
    chart=R.chart("bar", _DEPT, "ROUND(SUM(CAST(a.absent_days AS NUMERIC)), 1)", _DEPT, "Days absent by department",
                  "أيام الغياب حسب الإدارة", "Departmana göre devamsız gün"),
)

R.register(
    key="hrm_an_joiners", **_MOD,
    title="Joiners", title_ar="المعيَّنون الجدد", title_tr="İşe girenler",
    desc="Employees by hire date, with department.", desc_ar="العاملون حسب تاريخ التعيين مع الإدارة.",
    desc_tr="İşe giriş tarihine göre personel ve departmanı.",
    select=f"e.employee_code AS code, e.employee_name AS name, {_DEPT} AS department, {_HIRE} AS hire_date",
    frm=_EMP, base_where=["COALESCE(e.is_deleted,0) = 0", f"{_HIRE} IS NOT NULL",
                          "COALESCE(e.employment_status, 'active') <> 'draft'"],
    date_col=_HIRE, order=f"{_HIRE} DESC",
    columns=[_C("code", "Code", "الكود", "Sicil"), _C("name", "Name", "الاسم", "Ad"),
             _C("department", "Department", "الإدارة", "Departman"),
             _C("hire_date", "Hired", "تاريخ التعيين", "İşe giriş", "date")],
    kpis=[R.kpi("joiners", "Joiners", "المعيَّنون", "Girenler", "COUNT(*)", better="none")],
    chart=R.chart("trend", f"substr({_HIRE}, 1, 7)", "COUNT(*)", f"substr({_HIRE}, 1, 7)",
                  "Joiners per month", "المعيَّنون شهرياً", "Aylık işe girenler"),
)

R.register(
    key="hrm_an_overtime", **_MOD,
    title="Approved overtime", title_ar="العمل الإضافي المعتمد", title_tr="Onaylı fazla mesai",
    desc="Approved overtime hours per employee and day (no pay amounts).",
    desc_ar="ساعات العمل الإضافي المعتمدة لكل موظف ويوم (بدون مبالغ).",
    desc_tr="Personel ve gün bazında onaylı fazla mesai saatleri (tutar yok).",
    select=f"e.employee_code AS code, e.employee_name AS name, {_DEPT} AS department, o.work_date AS work_date, "
           "o.category AS category, ROUND(o.minutes / 60.0, 2) AS hours",
    frm="hrm_overtime o JOIN prob_employees e ON e.id = o.employee_id LEFT JOIN hrm_departments d ON d.id = e.dept_id",
    base_where=["o.status = 'approved'"], date_col="o.work_date", order="o.work_date DESC",
    columns=[_C("code", "Code", "الكود", "Sicil"), _C("name", "Name", "الاسم", "Ad"),
             _C("department", "Department", "الإدارة", "Departman"), _C("work_date", "Day", "اليوم", "Gün", "date"),
             _C("category", "Category", "الفئة", "Kategori"), _C("hours", "Hours", "الساعات", "Saat", "num")],
    kpis=[R.kpi("hours", "Hours", "الساعات", "Saat", "ROUND(SUM(o.minutes) / 60.0, 1)", better="down")],
    chart=R.chart("bar", _DEPT, "ROUND(SUM(o.minutes) / 60.0, 1)", _DEPT, "Hours by department",
                  "الساعات حسب الإدارة", "Departmana göre saat"),
)

R.register(
    key="hrm_an_leave_balance", **_MOD,
    title="Leave balances", title_ar="أرصدة الإجازات", title_tr="İzin bakiyeleri",
    desc="Days left per employee and leave type: every leave ledger entry (a balance, so no date range).",
    desc_ar="الأيام المتبقية لكل موظف ونوع إجازة: كل قيود دفتر الإجازات (رصيد، لذلك بدون فترة).",
    desc_tr="Personel ve izin türü başına kalan gün: tüm izin defteri kayıtları (bakiye, tarih aralığı yok).",
    select=f"e.employee_code AS code, e.employee_name AS name, {_DEPT} AS department, l.leave_type AS leave_type, "
           "ROUND(SUM(CAST(l.days AS NUMERIC)), 2) AS balance",
    frm="hrm_leave_ledger l JOIN prob_employees e ON e.id = l.employee_id LEFT JOIN hrm_departments d ON d.id = e.dept_id",
    group="e.employee_code, e.employee_name, d.name_en, e.department, l.leave_type",
    order="code",     # no date_col: a range would sum one month's movements and call it a balance
    columns=[_C("code", "Code", "الكود", "Sicil"), _C("name", "Name", "الاسم", "Ad"),
             _C("department", "Department", "الإدارة", "Departman"), _C("leave_type", "Leave type", "نوع الإجازة", "İzin türü"),
             _C("balance", "Days", "الأيام", "Gün", "num")],
    kpis=[R.kpi("days", "Days outstanding", "الأيام المتبقية", "Kalan gün", "SUM(balance)", better="none")],
)

R.register(
    key="hrm_an_recruit_funnel", **_MOD,
    title="Recruitment funnel", title_ar="مسار التوظيف", title_tr="İşe alım hunisi",
    desc="Applications by current stage and status.", desc_ar="الطلبات حسب المرحلة والحالة الحالية.",
    desc_tr="Mevcut aşama ve duruma göre başvurular.",
    select="a.stage AS stage, a.status AS status, COUNT(*) AS applications",
    frm="hrm_applications a", group="a.stage, a.status", date_col="a.created_at", order="applications DESC",
    columns=[_C("stage", "Stage", "المرحلة", "Aşama"), _C("status", "Status", "الحالة", "Durum"),
             _C("applications", "Applications", "الطلبات", "Başvuru", "num")],
    kpis=[R.kpi("apps", "Applications", "الطلبات", "Başvuru", "SUM(applications)", better="none"),
          R.kpi("hired", "Hired", "المعيَّنون", "İşe alınan",
                "SUM(CASE WHEN status='hired' THEN applications ELSE 0 END)", better="up")],
    chart=R.chart("bar", "a.stage", "COUNT(*)", "a.stage", "Applications by stage", "الطلبات حسب المرحلة",
                  "Aşamaya göre başvuru"),
)

R.register(
    key="hrm_an_probation", **_MOD,
    title="Probation outcomes", title_ar="نتائج فترة الاختبار", title_tr="Deneme süresi sonuçları",
    desc="Decided probation cases by outcome and department.", desc_ar="حالات فترة الاختبار المحسومة حسب النتيجة والإدارة.",
    desc_tr="Sonuca ve departmana göre karara bağlanan deneme süreleri.",
    select="COALESCE(c.department, '—') AS department, COALESCE(c.final_outcome, c.status) AS outcome, COUNT(*) AS cases",
    frm="prob_cases c", base_where=["COALESCE(c.is_deleted,0) = 0", "c.closed_at IS NOT NULL"],
    group="c.department, COALESCE(c.final_outcome, c.status)", date_col="c.closed_at", order="cases DESC",
    columns=[_C("department", "Department", "الإدارة", "Departman"), _C("outcome", "Outcome", "النتيجة", "Sonuç"),
             _C("cases", "Cases", "الحالات", "Dosya", "num")],
    kpis=[R.kpi("cases", "Decided", "المحسومة", "Karara bağlanan", "SUM(cases)", better="none")],
)

R.register(
    key="hrm_an_travel", **_MOD,
    title="Business travel", title_ar="سفر العمل", title_tr="İş seyahati",
    desc="Trips by departure date and status (no passport data).", desc_ar="الرحلات حسب تاريخ السفر والحالة (بدون بيانات الجواز).",
    desc_tr="Gidiş tarihine ve duruma göre seyahatler (pasaport verisi yok).",
    select="r.ref AS ref, e.employee_code AS code, e.employee_name AS name, r.destination AS destination, "
           "r.depart_date AS depart_date, r.return_date AS return_date, r.status AS status",
    frm="hrm_trv_requests r JOIN prob_employees e ON e.id = r.employee_id",
    date_col="r.depart_date", order="r.depart_date DESC",
    columns=[_C("ref", "Reference", "المرجع", "Referans"), _C("code", "Code", "الكود", "Sicil"),
             _C("name", "Name", "الاسم", "Ad"), _C("destination", "Destination", "الوجهة", "Varış"),
             _C("depart_date", "Departs", "السفر", "Gidiş", "date"), _C("return_date", "Returns", "العودة", "Dönüş", "date"),
             _C("status", "Status", "الحالة", "Durum")],
    filters=[R.filt("status", "Status", "الحالة", "Durum", "r.status", "select", "=",
                    [("in_approval", "In approval", "قيد الاعتماد", "Onayda"), ("booked", "Booked", "محجوز", "Rezerve"),
                     ("rejected", "Rejected", "مرفوض", "Reddedildi"), ("cancelled", "Cancelled", "ملغى", "İptal")])],
    kpis=[R.kpi("trips", "Trips", "الرحلات", "Seyahat", "COUNT(*)", better="none")],
)

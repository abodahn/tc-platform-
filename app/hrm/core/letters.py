"""Self-service letters (Arabic): employment certificate and salary certificate.
No national ID. Pay only on the salary certificate, and only when HR has allowed it
(hrm_settings.letter_salary_amounts = 'yes'); otherwise the letter says Payroll confirms it."""
import io


def _letter(emp, title, rows, closing):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf
    from app.hrm.core.services import today

    female = emp.get("gender") == "f"
    buf = io.BytesIO()
    c = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, h - 80
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y, title)
    y -= 30
    c.setFont("Helvetica", 11)
    c.drawRightString(right, y, "التاريخ: " + today().isoformat())
    y -= 40
    c.setFont("Helvetica", 13)
    c.drawRightString(right, y, "تشهد إدارة الموارد البشرية بأن:")
    y -= 30
    name = emp.get("name_ar") or emp.get("employee_name")
    for k_, v in [("الاسم", ("السيدة/ " if female else "السيد/ ") + (name or "-")),
                  ("الكود", emp.get("employee_code")),
                  ("الإدارة", emp.get("dept")),
                  ("الوظيفة", emp.get("job")),
                  ("تاريخ التعيين", emp.get("hire_date") or emp.get("joining_date"))] + list(rows):
        c.drawRightString(right, y, f"{k_}: {v or '-'}")
        y -= 24
    y -= 16
    c.drawRightString(right, y, closing(female))
    y -= 60
    c.drawRightString(right, y, "مدير الموارد البشرية")
    c.showPage()
    c.save()
    return buf.getvalue()


def employment_certificate(emp):
    return _letter(emp, "شهادة قيد / إفادة عمل", (), lambda f: (
        "تعمل لدينا حتى تاريخه، وقد أُعطيت لها هذه الشهادة بناءً على طلبها." if f
        else "يعمل لدينا حتى تاريخه، وقد أُعطيت له هذه الشهادة بناءً على طلبه."))


def salary_certificate(emp, basic=None, gross=False):
    """basic: Decimal monthly basic (shown only when the policy allows), or None.
    gross=True (lane J): the amount is the gross of the latest locked payroll run."""
    line = (f"{basic} ج.م" if basic is not None else "يُعتمد من إدارة الرواتب عند الطلب")
    label = "إجمالي الأجر الشهري" if gross else "الأجر الأساسي الشهري"
    return _letter(emp, "شهادة مفردات مرتب", ((label, line),), lambda f: (
        "تعمل لدينا حتى تاريخه، وقد أُعطيت لها هذه الشهادة بناءً على طلبها لتقديمها إلى من يهمه الأمر." if f
        else "يعمل لدينا حتى تاريخه، وقد أُعطيت له هذه الشهادة بناءً على طلبه لتقديمها إلى من يهمه الأمر."))


# ---- HR lane J: editable letter templates (/hr/settings/letters) + numbered issue log ------------
CODES = ("employment", "salary", "experience")
FIELDS = ("name", "code", "dept", "job", "hire_date", "exit_date", "gross", "today", "title", "works", "worked",
          "request")


def latest_gross(conn, emp_id):
    """The employee's gross from the latest locked / disbursed / paid payroll run, or None."""
    try:
        r = conn.execute("SELECT e.gross, r.period FROM hrm_pay_run_emps e JOIN hrm_pay_runs r ON r.id=e.run_id "
                         "WHERE e.employee_id=? AND r.status IN ('locked','disbursed','paid') AND e.gross IS NOT NULL "
                         "ORDER BY r.period DESC, r.version DESC, r.id DESC LIMIT 1", (emp_id,)).fetchone()
    except Exception:
        conn.rollback()
        return None
    return (r["gross"], r["period"]) if r else None


def template(conn, code):
    r = conn.execute("SELECT * FROM hrm_letter_templates WHERE code=? AND active=1", (code,)).fetchone()
    return dict(r) if r else None


def fields(emp, amount=None):
    from app.hrm.core.services import today
    f = emp.get("gender") == "f"
    return {"name": emp.get("name_ar") or emp.get("employee_name") or "-", "code": emp.get("employee_code") or "-",
            "dept": emp.get("dept") or "-", "job": emp.get("job") or "-",
            "hire_date": emp.get("hire_date") or emp.get("joining_date") or "-", "exit_date": emp.get("exit_date") or "-",
            "gross": (f"{amount} ج.م" if amount is not None else "يُعتمد من إدارة الرواتب عند الطلب"),
            "today": today().isoformat(), "title": "السيدة/" if f else "السيد/", "works": "تعمل" if f else "يعمل",
            "worked": "عملت" if f else "عمل", "request": "طلبها" if f else "طلبه"}


class _Safe(dict):
    def __missing__(self, key):          # an unknown {placeholder} in an HR-edited body prints as typed
        return "{" + key + "}"


def check_body(body):
    """None, or the i18n error key: only {name}-style FIELDS, no positional field, no format spec or
    conversion, balanced braces — an HR typo must never break every letter or build a huge string."""
    import string
    try:
        for _lit, name, spec, conv in string.Formatter().parse(body or ""):
            if name is None:
                continue
            if name not in FIELDS or spec or conv:
                return "hrm.core.let.err_field"
    except ValueError:
        return "hrm.core.let.err_field"
    return None


def render(tpl, emp, amount=None, ref=None):
    """PDF bytes of one template letter (Arabic, right-aligned, wrapped)."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf

    if check_body(tpl["body_ar"]):          # a body saved before validation existed: printed as typed
        body = tpl["body_ar"]
    else:
        body = tpl["body_ar"].format_map(_Safe(fields(emp, amount)))
    buf = io.BytesIO()
    c = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, h - 80
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y, tpl["title_ar"])
    y -= 28
    c.setFont("Helvetica", 11)
    c.drawRightString(right, y, "التاريخ: " + fields(emp)["today"] + (f"   رقم: {ref}" if ref else ""))
    y -= 40
    c.setFont("Helvetica", 13)
    for para in body.split("\n"):
        line = ""
        for word in para.split():
            if len(line) + len(word) + 1 > 70:
                c.drawRightString(right, y, line)
                y -= 22
                line = word
            else:
                line = (line + " " + word).strip()
        if line:
            c.drawRightString(right, y, line)
            y -= 22
        y -= 8
        if y < 120:
            c.showPage()
            c.setFont("Helvetica", 13)
            y = h - 80
    y -= 50
    c.drawRightString(right, y, "مدير الموارد البشرية")
    c.showPage()
    c.save()
    return buf.getvalue()


def issue(conn, code, emp, user, amount=None):
    """Log a numbered letter (HRL-YYYY-00001) and return its PDF; None if the template is off.
    The caller owns the transaction and has already checked who may issue it."""
    from app.db import utcnow
    from app.hrm.core.services import audit
    tpl = template(conn, code)
    if not tpl:
        return None
    lid = conn.execute("INSERT INTO hrm_letter_log (employee_id, template_code, with_amount, issued_by, issued_at) "
                       "VALUES (?,?,?,?,?)", (emp["id"], code, 1 if amount is not None else 0,
                                              (user or {}).get("username"), utcnow())).lastrowid
    ref = f"HRL-{utcnow()[:4]}-{lid:05d}"
    conn.execute("UPDATE hrm_letter_log SET ref=? WHERE id=?", (ref, lid))
    audit(conn, user, "hrm_letter_issue", f"{emp['employee_code']}: {code} {ref} amount={'yes' if amount is not None else 'no'}")
    return render(tpl, emp, amount, ref)

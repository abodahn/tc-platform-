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


def salary_certificate(emp, basic=None):
    """basic: Decimal monthly basic (shown only when the policy allows), or None."""
    line = (f"{basic} ج.م" if basic is not None else "يُعتمد من إدارة الرواتب عند الطلب")
    return _letter(emp, "شهادة مفردات مرتب", (("الأجر الأساسي الشهري", line),), lambda f: (
        "تعمل لدينا حتى تاريخه، وقد أُعطيت لها هذه الشهادة بناءً على طلبها لتقديمها إلى من يهمه الأمر." if f
        else "يعمل لدينا حتى تاريخه، وقد أُعطيت له هذه الشهادة بناءً على طلبه لتقديمها إلى من يهمه الأمر."))

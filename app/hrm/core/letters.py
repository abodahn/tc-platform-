"""Employment certificate (Arabic) for the self-service tile. No pay, no national ID."""
import io


def employment_certificate(emp):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf
    from app.hrm.core.services import today

    buf = io.BytesIO()
    c = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, h - 80
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y, "شهادة قيد / إفادة عمل")
    y -= 30
    c.setFont("Helvetica", 11)
    c.drawRightString(right, y, "التاريخ: " + today().isoformat())
    y -= 40
    c.setFont("Helvetica", 13)
    c.drawRightString(right, y, "تشهد إدارة الموارد البشرية بأن:")
    y -= 30
    for k_, v in (("الاسم", emp.get("name_ar") or emp.get("employee_name")),
                  ("الكود", emp.get("employee_code")),
                  ("الإدارة", emp.get("dept")),
                  ("الوظيفة", emp.get("job")),
                  ("تاريخ التعيين", emp.get("hire_date") or emp.get("joining_date"))):
        c.drawRightString(right, y, f"{k_}: {v or '-'}")
        y -= 24
    y -= 16
    c.drawRightString(right, y, "يعمل لدينا حتى تاريخه، وقد أُعطيت له هذه الشهادة بناءً على طلبه.")
    y -= 60
    c.drawRightString(right, y, "مدير الموارد البشرية")
    c.showPage()
    c.save()
    return buf.getvalue()

"""Data for the forms HR and Finance file on paper or on the authority's site: social insurance Form 1
(joiners), Form 2 (insured people and their wage) and Form 6 (leavers) of a month; the yearly salary-tax
reconciliation (Form 4) and one employee's tax certificate, from the year's locked runs.

Each file is the data to copy into the official form, never the official form itself (first line)."""
import csv
import io
import json
from decimal import Decimal

from app.hrm import contracts as k
from app.hrm.payroll_engine import statutory_reports as SR
from app.hrm.payroll_engine.ledger import Component, PayrollRun

from . import outputs, runs

MONTH_FORMS = ("SI_FORM_1", "SI_FORM_2", "SI_FORM_6")
YEAR_FORMS = ("TAX_FORM_4", "TAX_CERTIFICATE")
NOTE = ("Data for the official form, not the official template - check it against the authority's form before filing / "
        "بيانات للنموذج الرسمي وليست النموذج نفسه - تُراجع على نموذج الجهة قبل التقديم")
CODE, NAME, NID, SI_NO, WAGE = ("Employee code / كود الموظف", "Name / الاسم", "National ID / الرقم القومي",
                                "Insurance number / الرقم التأميني", "Insurable wage / الأجر التأميني")
JOB, HIRED = "Job / المهنة", "Hire date / تاريخ التعيين"


def _csv(title, head, rows, total=None):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["# " + NOTE])
    w.writerow(["# " + title])
    w.writerow(head)
    w.writerows([[outputs._cell(v if v is not None else "") for v in r] for r in rows])
    if total:
        w.writerow(total)
    return out.getvalue(), len(rows)


def _nid(e, sensitive):
    n = (outputs._dec(e.get("national_id_enc")) or "").strip()
    return n if sensitive else outputs.mask(n)


def month_form(conn, form, period, sensitive):
    """(csv text, number of people) of one social-insurance form of a month."""
    first, last = (d.isoformat() for d in runs.bounds(period))
    emps = {e["id"]: dict(e) for e in conn.execute(
        "SELECT * FROM prob_employees WHERE COALESCE(is_deleted,0)=0 ORDER BY employee_code").fetchall()}
    si, salaries = outputs.si_registrations(conn), k.salary_rows(conn, first, last)

    def wage(e, day):
        v = k.salary_over(salaries.get(e["id"], []), day, day)[0].get("insurance_wage")
        return str(v["amount"]) if v else e.get("insurance_wage") or ""

    def reg(e, key):
        r = si.get(e["id"])
        return (r[key] or "") if r else ""
    if form == "SI_FORM_1":
        hired = {x["employee_id"]: x["effective_date"] for x in k.events(conn, kind="hired", date_to=last)
                 if x["effective_date"] >= first}
        for i, e in emps.items():             # a file not activated yet: the registration comes before it
            d = str(e.get("hire_date") or e.get("joining_date") or "")[:10]
            if first <= d <= last:
                hired.setdefault(i, d)
        rows = [[e["employee_code"], e["employee_name"], _nid(e, sensitive), e.get("birth_date"), e.get("designation"),
                 hired[i], wage(e, last), reg(e, "number"), reg(e, "registered_on")] for i, e in emps.items() if i in hired]
        return _csv(f"Form 1 - joiners {period} / نموذج 1 - اشتراك عامل", [
            CODE, NAME, NID, "Birth date / تاريخ الميلاد", JOB, HIRED, WAGE, SI_NO,
            "Registered on / تاريخ التسجيل"], rows)
    if form == "SI_FORM_6":
        left = {x["employee_id"]: x["effective_date"] for x in k.events(conn, kind="exited", date_to=last)
                if x["effective_date"] >= first}
        kinds = {}
        for x in conn.execute("SELECT employee_id, kind, lwd, status FROM hrm_exits WHERE status IN ('in_progress','approved',"
                              "'completed') AND lwd>=? AND lwd<=? ORDER BY id", (first, last)).fetchall():
            kinds[x["employee_id"]] = x["kind"]
            if x["status"] != "completed":            # still being processed: the last day is already known
                left.setdefault(x["employee_id"], x["lwd"][:10])
        rows = [[e["employee_code"], e["employee_name"], _nid(e, sensitive), reg(e, "number"), left[i], kinds.get(i),
                 wage(e, left[i]), reg(e, "cancelled_on")] for i, e in emps.items() if i in left]
        return _csv(f"Form 6 - leavers {period} / نموذج 6 - انتهاء خدمة", [
            CODE, NAME, NID, SI_NO, "Last working day / آخر يوم عمل", "Reason / سبب الانتهاء", WAGE,
            "Cancelled on / تاريخ الإلغاء"], rows)
    people, _drafts = runs._population(conn, *runs.bounds(period), runs._open_exits(conn))
    rows = []
    for e, term, hire in people:
        w = wage(e, last)
        if not (term and term < last) and (w or (reg(e, "number") and not reg(e, "cancelled_on"))):
            rows.append([e["employee_code"], e["employee_name"], _nid(e, sensitive), reg(e, "number"),
                         reg(e, "registered_on"), e.get("designation"), hire, w])
    return _csv(f"Form 2 - insured people and wages {period} / نموذج 2 - بيان المؤمن عليهم والأجور", [
        CODE, NAME, NID, SI_NO, "Registered on / تاريخ التسجيل", JOB, HIRED, WAGE], rows,
        ["TOTAL", "", "", "", "", "", "", str(sum((Decimal(str(r[7] or 0)) for r in rows), Decimal(0)))])


def _year(conn, year, emp_id=None):
    """{month: {employee_code: run with only its income-tax lines}} of the year's locked runs. None when a
    stored run no longer matches its SHA-256."""
    out = {}
    for period, rid in runs._paid_runs(conn, f"{year}-01", f"{int(year) + 1}-01").items():
        r = conn.execute("SELECT version, sha256 FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()
        if runs.run_sha(conn, rid) != r["sha256"]:
            return None
        got = out.setdefault(period, {})
        for ln in conn.execute(
                "SELECT l.*, x.employee_code FROM hrm_pay_lines l JOIN hrm_pay_run_emps x ON x.run_id=l.run_id AND "
                "x.employee_id=l.employee_id WHERE l.run_id=? AND l.code IN ('INCOME_TAX','TAX_YEAR') AND l.counts_to_net=1"
                + (" AND l.employee_id=?" if emp_id else ""), (rid, emp_id) if emp_id else (rid,)).fetchall():
            got.setdefault(ln["employee_code"], PayrollRun(ln["employee_code"], period, r["version"], [], "", "", "")
                           ).components.append(Component(ln["code"], ln["label_ar"], ln["label_en"], ln["category"],
                                                         Decimal(ln["amount"]), trace=json.loads(ln["trace_json"] or "{}")))
    return out


def year_form(conn, form, year, sensitive, emp=None):
    """(csv text, number of rows) of Form 4, or of one employee's certificate (`emp`: his file).
    (None, error) when there is nothing locked, or a locked run was changed."""
    months = _year(conn, year, emp["id"] if emp else None)
    if months is None:
        return None, "sha_mismatch"
    if not any(months.values()):
        return None, "no_locked_year"
    if form == "TAX_CERTIFICATE":
        code = next(c for m in months.values() for c in m)
        rep = SR.employee_tax_certificate(months, code)
        t = rep["totals"]
        return _csv(f"Salary-tax certificate data {year}: {emp['employee_code']} {emp['employee_name']} "
                    f"{_nid(emp, sensitive)} / بيانات شهادة ضريبة الأجور", [
                        "Month / الشهر", "Taxable income / وعاء الضريبة", "Year-end settlement / تسوية نهاية السنة",
                        "Tax withheld / الضريبة المستقطعة"],
                    [[r["period"], r["taxable_earnings"], r["year_settlement"], r["tax_withheld"]] for r in rep["rows"]],
                    ["TOTAL", t["taxable_earnings"], "", t["tax_withheld"]])
    rep, people = SR.form4_annual_reconciliation(months), {}
    for e in conn.execute("SELECT employee_code, employee_name, national_id_enc FROM prob_employees").fetchall():
        people[e["employee_code"]] = dict(e)
    t = rep["totals"]
    return _csv(f"Form 4 - yearly salary-tax reconciliation {year} / نموذج 4 - التسوية السنوية لضريبة الأجور. "
                f"Months in the file / الشهور: {', '.join(sorted(months))}", [
                    CODE, NAME, NID, "Taxable income of the year / وعاء الضريبة السنوي", "Year-end settlement / تسوية نهاية السنة",
                    "Tax withheld in the year / الضريبة المستقطعة", "Months / عدد الشهور"],
                [[r["employee_id"], people.get(r["employee_id"], {}).get("employee_name"),
                  _nid(people.get(r["employee_id"], {}), sensitive), r["annual_taxable_earnings"], r["year_settlement"],
                  r["annual_tax_withheld"], r["months_reported"]] for r in rep["rows"]],
                ["TOTAL", "", "", t["annual_taxable_earnings"], "", t["annual_tax_withheld"], ""])

"""A whole demo year: tax settlement, joiners and leavers payroll must not forget, payments that came
back, the data for the official forms.  python -m app.hrm.payroll.tests_pay_year

Tax figures by hand (exemption 20,000; 0% to 40,000; 10% to 55,000; 15% to 70,000; 20% to 200,000;
22.5% to 400,000; 25% to 1,200,000), nobody insured so the base is the pay:
  10,000 a month   -> 100,000 a year taxable: 1,500 + 2,250 + 6,000 = 9,750 = 812.50 a month
  one month 70,000 -> 820,000: 1,500 + 2,250 + 26,000 + 45,000 + 105,000 = 179,750 / 12 = 14,979.17
  one month 22,000 -> 244,000: 1,500 + 2,250 + 26,000 + 9,900 = 39,650 / 12 = 3,304.17"""
import csv
import io
import json
import logging
import os
import tempfile
import time
from decimal import Decimal as D

FAILS = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"  {extra}"))
    if not ok:
        FAILS.append(name)


def main():
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrmpy_"), "p.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from flask import g
    from app import create_app
    app = create_app()
    from app.db import get_db, init_db
    from app.hrm import bell_text, contracts as k
    from app.hrm.benefits import services as ben
    from app.hrm.payroll import forms, ledgers, outputs, runs, schema
    from app.hrm.payroll_engine import params, tax
    from app.hrm.payroll_engine.calculator import EmployeeRunInput, calculate
    with app.app_context():
        init_db()
        c = get_db()

        # ---- the formula alone
        check("year tax: 180,000 in 12 months", tax.year_tax("180000", 12) == D("21750.00"), tax.year_tax("180000", 12))
        check("year tax: 42,000 in 3 months, bands for the months worked", tax.year_tax("42000", 3) == D("4837.50"))
        check("year tax: 42,000 in 3 months, full-year exemption", tax.year_tax("42000", 3, full_year=True) == 0)
        with params.overlay({"P-STATUTORY-ENABLED": 1}, reset=True):
            r = calculate(EmployeeRunInput(employee_id="x", period="2026-12", basic_salary=D("10000"), incentives_from_source=True))
            net = r.net
            runs._settle_tax_year(r, (D("110000"), D("8000"), 12), D(1))
            line = next((x for x in r.components if x.code == "TAX_YEAR"), None)
            check("too little tax in the year is taken in December: 9,750 - 8,812.50",
                  line and line.category == "DEDUCTION" and line.amount == D("937.50") and r.net == net - D("937.50"), line)

        ids, hires = {}, {"EVEN": "2025-01-01", "HIGH": "2025-01-01", "JOIN": "2026-10-01", "LEFT": "2025-01-01",
                          "LATE": "2026-09-10", "CASH": "2025-01-01"}
        for code, hire in hires.items():
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date, pay_group, "
                      "department, section, employment_status) VALUES (?,?,?,0,?,?,?,?,?)",
                      ("PY-" + code, "Demo " + code, int(code != "LATE"), hire, "cash" if code != "EVEN" else "bank",
                       "Sewing" if code in ("EVEN", "HIGH") else "Cutting", "Line 1", "draft" if code == "LATE" else "active"))
            ids[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", ("PY-" + code,)).fetchone()["id"]
            k.set_salary(c, ids[code], "basic", "10000", hire)
        for un, role in (("py.fin", "finance_payroll"), ("py.fin2", "finance_payroll"), ("py.mgr", "payroll_manager")):
            c.execute("INSERT INTO users (username, password_hash, role, is_active) VALUES (?,?,?,1)", (un, "x", role))
        users = {r["username"]: dict(r) for r in c.execute("SELECT * FROM users").fetchall()}
        c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (users["py.fin2"]["id"], ids["CASH"]))
        c.commit()
        su = {"id": 1, "username": "admin", "role": "super_admin", "extra_perms": None}

        def adj(e, period, amount, origin=None):
            aid, err = ledgers.add_adjustment(c, ids[e], period, origin, "EARNING", "Demo", amount, "demo", "D-1", {"username": "m1"})
            if aid:
                c.execute("UPDATE hrm_pay_adjustments SET status='approved' WHERE id=?", (aid,))
                c.commit()
            return err

        def run(m):
            p = f"2026-{m:02d}"
            c.execute("INSERT INTO hrm_att_periods (period, status) VALUES (?, 'closed')", (p,))
            c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES (?, 'open')", (p,))
            c.commit()
            if m == 6:
                adj("HIGH", p, "60000"), adj("LEFT", p, "60000")
            if m == 11:
                adj("JOIN", p, "12000")
            rid, err = runs.create_run(p, su)
            if err:
                check(f"run {p}", False, err)
            return rid

        def lock(rid):
            c.execute("UPDATE hrm_pay_runs SET status='locked', sha256=? WHERE id=?", (runs.run_sha(c, rid), rid))
            c.execute("UPDATE hrm_pay_periods SET status='locked' WHERE period=(SELECT period FROM hrm_pay_runs WHERE id=?)", (rid,))
            c.execute("UPDATE hrm_pay_adjustments SET status='applied', run_id=? WHERE status='approved' AND target_period="
                      "(SELECT period FROM hrm_pay_runs WHERE id=?)", (rid, rid))
            c.commit()

        def issues(rid, code):
            return [i for i in json.loads(c.execute("SELECT issues_json FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()["issues_json"])
                    if i["code"] == code]

        def settled(rid, e):
            r = c.execute("SELECT category, amount, taxable, gl_account, trace_json FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND "
                          "code='TAX_YEAR'", (rid, ids[e])).fetchone()
            return (r["category"], D(r["amount"]), r["taxable"]) if r else None

        rule = ("INSERT INTO hrm_pay_rules (rule_key, version, value_json, unit, effective_from, status, created_by, created_at) "
                "VALUES ('P-TAX-YEAR-SETTLE', ?, ?, 'flag', '2026-01-01', 'active', 'demo', '2026-01-01')")
        rid = {}
        for m in range(1, 8):
            rid[m] = run(m)
            lock(rid[m])
        check("an ordinary month says nothing about the year", not issues(rid[7], "TAX-YEAR"))

        # ---- the leaver's last month, first with the rule still blocked
        c.execute("INSERT INTO hrm_exits (employee_id, kind, lwd, status) VALUES (?, 'resignation', '2026-08-31', 'in_progress')",
                  (ids["LEFT"],))
        c.commit()
        rid[8] = run(8)
        check("rule blocked: one warning, no line, the lock is not stopped", len(issues(rid[8], "TAX-YEAR")) == 1 and not settled(
            rid[8], "LEFT") and "P-TAX-YEAR-SETTLE" not in json.loads(c.execute(
                "SELECT totals_json FROM hrm_pay_runs WHERE id=?", (rid[8],)).fetchone()["totals_json"])["blocked_rules"])
        c.execute(rule, (2, "1"))
        c.commit()
        runs.recalculate(rid[8], su)
        # 8 months, 140,000: 190,000 a year taxable = 27,750 x 8/12 = 18,500; withheld 7 x 812.50 + 14,979.17
        check("a leaver's last month gives back 20,666.67 - 18,500", settled(rid[8], "LEFT") == ("EARNING", D("2166.67"), 0), settled(rid[8], "LEFT"))
        check("the others wait for December", not settled(rid[8], "HIGH") and not issues(rid[8], "TAX-YEAR"))
        lock(rid[8])

        # ---- nothing for a month after the last day
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES ('2026-09', 'open')")
        check("an adjustment after the last day is refused", adj("LEFT", "2026-09", "50") == "after_exit")
        check("... a penalty too", ledgers.add_penalty(c, ids["LEFT"], "2026-09", "1", "demo", {"username": "m1"}, "D-1")[1] == "after_exit")
        check("... and in the month of the last day the exit is no reason", adj("LEFT", "2026-08", "50") == "period_locked")
        k.add_event(c, ids["LEFT"], "hired", "2027-01-05", ref="demo", by="demo")
        check("... an exit in progress counts even beside a later hire date", ledgers.after_exit(c, ids["LEFT"], "2026-09"))
        c.execute("UPDATE hrm_exits SET status='completed'")
        k.add_event(c, ids["LEFT"], "exited", "2026-08-31", ref="demo", by="demo")
        check("hired again: allowed again", not ledgers.after_exit(c, ids["LEFT"], "2027-02"))
        c.execute("DELETE FROM hrm_employee_events WHERE employee_id=? AND kind='hired'", (ids["LEFT"],))
        check("a completed exit is refused the same way", ledgers.after_exit(c, ids["LEFT"], "2026-09"))
        c.execute("DELETE FROM hrm_pay_periods WHERE period='2026-09'")
        c.commit()

        # ---- a file activated after its month was closed
        rid[9] = run(9)
        check("the file not activated yet is named in its month", [i["employee_code"] for i in issues(rid[9], "DRAFT-JOINER")] == ["PY-LATE"])
        lock(rid[9])
        c.execute("UPDATE prob_employees SET employment_status='active', active=1 WHERE id=?", (ids["LATE"],))
        c.commit()
        rid[10] = run(10)
        got = issues(rid[10], "MISSED-MONTH")
        check("the month missed is named after the activation", [i["employee_code"] for i in got] == ["PY-LATE"] and "2026-09" in got[0]["message"], got)
        adj("LATE", "2026-10", "7000", "2026-09")
        runs.recalculate(rid[10], su)
        check("... until an approved adjustment names that month", not issues(rid[10], "MISSED-MONTH"))
        lock(rid[10])
        rid[11] = run(11)
        lock(rid[11])

        # ---- December
        rid[12] = run(12)
        check("an even year settles nothing", not settled(rid[12], "EVEN"), settled(rid[12], "EVEN"))
        # year 21,750; withheld 11 x 812.50 + 14,979.17 = 23,916.67
        check("one very high month: 2,166.67 given back, untaxed", settled(rid[12], "HIGH") == ("EARNING", D("2166.67"), 0), settled(rid[12], "HIGH"))
        # 42,000 in 3 months: 4,837.50; withheld 812.50 + 3,304.17 + 812.50 = 4,929.17
        check("joined in October: 91.67 given back", settled(rid[12], "JOIN") == ("EARNING", D("91.67"), 0), settled(rid[12], "JOIN"))
        x = c.execute("SELECT gross, deductions, net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?", (rid[12], ids["HIGH"])).fetchone()
        check("net = 10,000 - 812.50 + 2,166.67", D(x["net"]) == D("11354.17"), dict(x))
        c.execute(rule, (3, "2"))
        c.commit()
        runs.recalculate(rid[12], su)
        check("full-year method: the joiner gets all 4,929.17 back", settled(rid[12], "JOIN") == ("EARNING", D("4929.17"), 0), settled(rid[12], "JOIN"))
        c.execute("DELETE FROM hrm_pay_rules WHERE rule_key='P-TAX-YEAR-SETTLE' AND version=3")
        c.commit()
        runs.recalculate(rid[12], su)
        c.execute("UPDATE hrm_pay_adjustments SET origin_period=NULL WHERE employee_id=?", (ids["LATE"],))
        c.commit()
        was = settled(rid[12], "LATE")
        runs.recalculate(rid[12], su)
        check("a person with a month still owed is not settled", was and not settled(rid[12], "LATE") and len(issues(rid[12], "TAX-YEAR-GAP")) == 1)
        c.execute("UPDATE hrm_pay_adjustments SET origin_period='2026-09' WHERE employee_id=?", (ids["LATE"],))
        c.commit()
        runs.recalculate(rid[12], su)
        done, gaps = runs._tax_year(c, "2027-03", {ids["EVEN"]: "2025-01-01"})
        check("a year with a month not paid here is never settled", not done and gaps == 1)
        lock(rid[12])
        R12 = runs.get_run(c, rid[12])

        # ---- the year in the tax files and the official-form data
        table = lambda text: list(csv.reader(io.StringIO(text)))          # noqa: E731
        text, n = forms.year_form(c, "TAX_FORM_4", "2026", True)
        rows = {r[0]: r for r in table(text)}
        check("Form 4: tax of the year after the settlement", D(rows["PY-HIGH"][5]) == D("21750.00") and D(rows["PY-HIGH"][3]) == 180000
              and D(rows["PY-LEFT"][5]) == D("18500.00") and rows["PY-JOIN"][6] == "3", rows["PY-HIGH"])
        check("Form 4 is marked as data, not the form", "not the official template" in text.splitlines()[0])
        emp = dict(c.execute("SELECT * FROM prob_employees WHERE id=?", (ids["HIGH"],)).fetchone())
        text, n = forms.year_form(c, "TAX_CERTIFICATE", "2026", True, emp)
        check("certificate: 12 months, the same total", n == 12 and D(table(text)[-1][3]) == D("21750.00"), table(text)[-1])
        check("no locked month = a reason, not an empty file", forms.year_form(c, "TAX_FORM_4", "2025", True) == (None, "no_locked_year"))
        eta = next(r for r in csv.reader(io.StringIO(outputs.statutory(c, R12, "ETA_WHT_MONTHLY", True)[0])) if r and r[0] == "PY-HIGH")
        check("monthly tax file: tax withheld less the settlement", D(eta[-1]) == D("812.50") - D("2166.67"), eta)
        _e, tb, payable, total = outputs.gl(c, R12)
        check("journal: balanced, payable = net, the settlement on the tax account", tb["balanced"] and payable == total and c.execute(
            "SELECT gl_account FROM hrm_pay_lines WHERE run_id=? AND code='TAX_YEAR'", (rid[12],)).fetchone()["gl_account"] == "2110")

        c.execute("INSERT INTO hrm_statutory_registrations (employee_id, kind, number, registered_on) VALUES (?, 'si', 'SI-77', '2025-01-15')",
                  (ids["EVEN"],))
        k.set_salary(c, ids["EVEN"], "insurance_wage", "6000", "2026-12-01")
        c.commit()
        info = outputs.employees_info(c, R12)["PY-EVEN"]
        check("the files carry the insurance number and its date", info["insurance_no"] == "SI-77" and info["registered_on"] == "2025-01-15")
        head, row = [r for r in csv.reader(io.StringIO(outputs.statutory(c, R12, "ETA_109", True)[0])) if r][0], None
        row = next(r for r in csv.reader(io.StringIO(outputs.statutory(c, R12, "ETA_109", True)[0])) if "PY-EVEN" in r or "SI-77" in r)
        check("ETA sheet: insurance number and joining date", "SI-77" in row and "20250115" in row, row[:20])
        text, n = forms.month_form(c, "SI_FORM_1", "2026-09", True)
        check("Form 1: who was hired in the month", "PY-LATE" in text and "PY-JOIN" not in text, text)
        text, n = forms.month_form(c, "SI_FORM_6", "2026-08", True)
        check("Form 6: who left in the month", n == 1 and table(text)[3][0] == "PY-LEFT" and table(text)[3][4:6] == ["2026-08-31", "resignation"], text)
        text, n = forms.month_form(c, "SI_FORM_2", "2026-12", True)
        check("Form 2: the insured people and their wage", n == 1 and table(text)[3][3] == "SI-77" and D(table(text)[4][7]) == 6000, text)

        # ---- a payment that came back
        fin, fin2 = users["py.fin"], users["py.fin2"]
        check("nothing to return before the payment", runs.mark_returned(rid[12], ids["HIGH"], "REF-1", fin) == "not_disbursed")
        outputs.freeze_destinations(c, rid[12])
        pf = outputs.payment(c, R12)
        t0 = "2099-01-28 10:00:00"          # even a wrong clock: the second file comes after the first
        outputs.stamp_paid(c, rid[12], t0, pf["held_ids"])
        c.execute("UPDATE hrm_pay_runs SET status='disbursed', disbursed_at=? WHERE id=?", (t0, rid[12]))
        c.commit()
        sha = runs.run_sha(c, rid[12])
        before = outputs.payment(c, runs.get_run(c, rid[12]), t0)
        check("only Finance records a return", runs.mark_returned(rid[12], ids["HIGH"], "REF-1", users["py.mgr"]) == "not_assignee")
        check("a return needs its reference", runs.mark_returned(rid[12], ids["HIGH"], " ", fin) == "return_ref")
        check("never one's own pay", runs.mark_returned(rid[12], ids["CASH"], "REF-1", fin2) == "returned_own")
        check("never a held amount", runs.mark_returned(rid[12], ids["EVEN"], "REF-1", fin) == "not_paid_yet")
        check("the return is recorded", runs.mark_returned(rid[12], ids["HIGH"], "REF-1", fin) is None)
        check("... once", runs.mark_returned(rid[12], ids["HIGH"], "REF-1", fin) == "not_paid_yet")
        pf = outputs.payment(c, runs.get_run(c, rid[12]))
        b = next(x for x in pf["blocked"] if x["employee_id"] == "PY-HIGH")
        check("the amount is held again with its reference", b["returned"] == "REF-1" and D(b["amount"]) == D("11354.17") and pf["reconciled"], b)
        check("who recorded it does not send it again", runs.release_held(rid[12], fin) == (None, "returned_same"))
        check("a colleague does", runs.release_held(rid[12], fin2) == (1, None))
        check("... once", runs.release_held(rid[12], fin2)[1] == "held_none_ready")
        R12 = runs.get_run(c, rid[12])
        stamps = outputs.payment(c, R12)["batches"]
        one, two = (outputs.payment(c, R12, s) for s in stamps)
        check("the first file never changes", (one["reference"], one["cash"], one["cash_total"]) == (before["reference"], before["cash"], before["cash_total"]))
        check("the second file has only the returned one, under its own reference", [x["employee_id"] for x in two["cash"]] == ["PY-HIGH"]
              and two["cash_total"] == D("11354.17") and two["reference"] != one["reference"] and two["reconciled"], two["cash"])
        entries, tb, payable, total = outputs.gl(c, R12)
        back = [(x.component, x.debit, x.credit) for x in entries if x.component.startswith("PAYMENT_")]
        check("journal: the return and the second payment, salary and tax booked once", tb["balanced"] and payable == total and back == [
            ("PAYMENT_RETURNED", D("11354.17"), D(0)), ("PAYMENT_RETURNED", D(0), D("11354.17")),
            ("PAYMENT_SENT_AGAIN", D("11354.17"), D(0)), ("PAYMENT_SENT_AGAIN", D(0), D("11354.17"))], back)
        check("the locked run is unchanged", runs.run_sha(c, rid[12]) == sha == R12["sha256"])
        check("a second return of the same person is possible", runs.mark_returned(rid[12], ids["HIGH"], "REF-2", fin2) is None
              and runs.release_held(rid[12], fin) == (1, None) and len(set(outputs.payment(c, runs.get_run(c, rid[12]))["batches"])) == 3)

        # ---- a month paid by the version before paid_at existed: a transfer of it that bounces can be recorded
        t11, who = "2026-12-02 08:00:00", (rid[11], ids["HIGH"])
        c.execute("UPDATE hrm_pay_runs SET status='paid', disbursed_at=? WHERE id=?", (t11, rid[11]))
        c.commit()
        old = outputs.payment(c, runs.get_run(c, rid[11]))
        emp11 = lambda: dict(c.execute("SELECT paid_at, pay_channel FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?", who).fetchone())  # noqa: E731
        check("(the run as the old version left it)", emp11() == {"paid_at": None, "pay_channel": None})
        schema.create_and_seed(c)
        schema.create_and_seed(c)
        check("the start of the new version stamps it with its own payment date", emp11() == {"paid_at": t11, "pay_channel": None})
        check("an unpaid month is not stamped", not c.execute("SELECT 1 FROM hrm_pay_run_emps x JOIN hrm_pay_runs r ON r.id=x.run_id "
              "WHERE r.status NOT IN ('disbursed','paid') AND x.paid_at IS NOT NULL").fetchone())
        check("its bounced transfer is recorded", runs.mark_returned(*who, "REF-11", fin) is None)
        schema.create_and_seed(c)
        pf = outputs.payment(c, runs.get_run(c, rid[11]))
        check("... and stays held after a restart, only that one", emp11()["paid_at"] is None and [b["employee_id"] for b in pf["blocked"]
              if b["returned"]] == ["PY-HIGH"] and pf["blocked_count"] == old["blocked_count"] + 1 and pf["reconciled"], pf["blocked"])
        check("... a colleague sends it again, once", runs.release_held(rid[11], fin2) == (1, None)
              and runs.release_held(rid[11], fin2)[1] == "held_none_ready")
        first = outputs.payment(c, runs.get_run(c, rid[11]), t11)
        check("... and the first file still says what was sent", (first["cash"], first["total"], first["reference"])
              == (old["cash"], old["total"], old["reference"]), first["cash"])

        # ---- every warning of a run has its text in the three languages; the figure is beside it
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        read = lambda *p: open(os.path.join(here, *p), encoding="utf-8").read()          # noqa: E731
        codes = set(re.findall(r'"code": "([A-Z-]+)"', read("runs.py"))) | set(re.findall(
            r'Issue\(\w+, "([A-Z0-9-]+)"', read("..", "payroll_engine", "guards.py"))) | set(re.findall(
                r'blocked_by=[^)\n]*"(OP-\d+)"', read("..", "payroll_engine", "calculator.py")))
        for lang in ("en", "ar", "tr"):
            words = json.loads(read("..", "..", "static", "i18n", lang + ".json"))
            check(f"warnings: every code has its text ({lang})", len(codes) > 20 and not [x for x in codes if "hrm.pay.iss." + x not in words],
                  [x for x in codes if "hrm.pay.iss." + x not in words])
        got = [i.get("detail") for i in issues(rid[9], "DRAFT-JOINER")]
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"] = 1, int(c.execute("SELECT session_epoch FROM users WHERE id=1").fetchone()["session_epoch"] or 0)
        html = cl.get(f"/hr/payroll/runs/{rid[9]}").get_data(as_text=True)
        check("warnings: the date stands beside the text, not in it", got == ["2026-09-10"] and "</span> <bdi>2026-09-10</bdi>" in html, got)

        # ---- payslips: all of a month in one file; the pages through the browser
        c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (users["py.mgr"]["id"], ids["EVEN"]))
        c.execute("UPDATE users SET hrm_link_verified=1 WHERE username IN ('py.mgr','py.fin2')")
        c.commit()
        runs._issue_payslips(c, runs.get_run(c, rid[12]), su)
        c.commit()
        bells = {r["target_user"]: r["message"] for r in c.execute("SELECT target_user, message FROM notifications WHERE title='Payslip ready'").fetchall()}
        check("a held worker is told the pay did not leave, a paid one is not", "is held" in bells["py.mgr"] and bells["py.fin2"]
              == "Your payslip for 2026-12 is ready", bells)
        check("... in Arabic and Turkish too", all("2026-12" in m and "is held" not in m for m in (
            bell_text.localise("Payslip ready", bells["py.mgr"], x)[1] for x in ("ar", "tr"))))

        def client(un):
            for name in list(g):                 # the outer app context would keep the last user
                g.pop(name)
            u, cl = users[un], app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["auth_at"], s["_csrf_token"] = u["id"], u.get("session_epoch") or 0, int(time.time()), "t"
            return cl
        c.execute("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, status, reason) VALUES (?, '2026-11', 'manual', '1', 'applied', '=1+1')",
                  (ids["EVEN"],))
        c.commit()
        check("... and on the My payslips page", "hrm.pay.my.held" in client("py.mgr").get("/hr/me/payslips").text
              and "hrm.pay.my.held" not in client("py.fin2").get("/hr/me/payslips").text)
        cl = client("admin")
        r = cl.get("/hr/payroll/payslips/print.pdf?period=2026-12")
        pages = lambda b: b.count(b"/Type /Page\n")                       # noqa: E731
        check("print all: one page for each payslip", r.status_code == 200 and pages(r.data) == 5, (r.status_code, pages(r.data)))
        r = cl.get("/hr/payroll/payslips/print.pdf?period=2026-12&dept=Sewing&section=Line 1")
        check("... of one department and section", pages(r.data) == 2, pages(r.data))
        check("... audited with the count", c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_pay_payslips_print' AND "
                                                      "detail LIKE '5 payslips of 2026-12%'").fetchone()["n"] == 1)
        check("... never without a month", cl.get("/hr/payroll/payslips/print.pdf").status_code == 302)
        r = cl.get("/hr/payroll/penalties.csv?from=2026-11&to=2026-11")
        check("the penalty register is a file, formulas neutralised", r.status_code == 200 and "PY-EVEN" in r.text and "'=1+1" in r.text, r.text)
        for url in (f"/hr/payroll/runs/{rid[12]}/bank", f"/hr/payroll/runs/{rid[12]}/gl", "/hr/payroll/payslips?period=2026-12",
                    "/hr/payroll/statutory", "/hr/payroll/penalties", "/hr/payroll/rules", f"/hr/payroll/runs/{rid[12]}"):
            check("page " + url.split("?")[0].replace(str(rid[12]), "N"), cl.get(url).status_code == 200)
        for f in ("SI_FORM_1&month=2026-09", "SI_FORM_2&month=2026-12", "SI_FORM_6&month=2026-08", "TAX_FORM_4&year=2026",
                  "TAX_CERTIFICATE&year=2026&employee_code=PY-HIGH"):
            r = cl.get("/hr/payroll/statutory/form.csv?form=" + f)
            check("file " + f.split("&")[0], r.status_code == 200 and r.mimetype == "text/csv", r.status_code)
        c.execute("INSERT INTO hrm_pay_group_scopes (user_id, pay_group, created_by, created_at) VALUES (?, 'bank', 'demo', '2026-01-01')",
                  (users["py.fin"]["id"],))
        c.commit()
        no = client("py.fin")
        check("a user limited to a pay group gets no whole-company form", no.get(
            "/hr/payroll/statutory/form.csv?form=SI_FORM_2&month=2026-12").status_code == 403)
        r = no.get("/hr/payroll/payslips/print.pdf?period=2026-12")
        check("... and prints only that group", r.status_code == 200 and pages(r.data) == 1, r.status_code)
        r = no.post(f"/hr/payroll/runs/{rid[12]}/returned", data={"_csrf": "t", "employee_code": "PY-HIGH", "reference": "REF-3"})
        check("... and records no return in a run beyond it", r.status_code == 403, r.status_code)
        c.execute("DELETE FROM hrm_pay_group_scopes")

        # ---- one share per benefit plan
        c.execute("INSERT INTO hrm_ben_plans (code, name_en, name_ar, plan_type) VALUES ('MED', 'Medical', 'علاج', 'medical')")
        plan = c.execute("SELECT id FROM hrm_ben_plans WHERE code='MED'").fetchone()["id"]
        for status, start, end, amount in (("ended", "2026-01-01", "2026-12-10", "300"), ("enrolled", "2026-12-11", None, "450")):
            c.execute("INSERT INTO hrm_ben_enrolments (plan_id, employee_id, status, start_date, end_date, employee_contribution) "
                      "VALUES (?,?,?,?,?,?)", (plan, ids["EVEN"], status, start, end, amount))
        got = ben.monthly_deductions(c, "2026-12").get(ids["EVEN"])
        check("a plan ended and started again is deducted once, at the new share", [x[2] for x in got or []] == [D("450")], got)
        c.rollback()

        # ---- old double months: the lock is missing and the log says which month
        c.execute("DROP INDEX ux_hrm_payrun_live")
        for _ in range(2):
            c.execute("INSERT INTO hrm_pay_runs (period, status) VALUES ('2024-05', 'locked')")
        c.commit()
        seen = []
        h = logging.Handler()
        h.emit = lambda rec: seen.append(rec.getMessage())
        logging.getLogger(schema.__name__).addHandler(h)
        schema.create_and_seed(c)
        check("two live runs for a month are named in the log", len(seen) == 1 and "2024-05" in seen[0], seen)
        c.close()
    print("FAILED: %d" % len(FAILS) if FAILS else "ALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())

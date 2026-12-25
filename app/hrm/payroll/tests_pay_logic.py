"""Pay rules found wrong in the end-to-end review of 2026-12-25.  python -m app.hrm.payroll.tests_pay_logic"""
import json
import os
import tempfile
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrmpl_"), "p.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    app = create_app()
    from app.db import get_db, init_db
    from app.hrm import contracts as k
    from app.hrm.core import services as S
    from app.hrm.payroll import ledgers, outputs, rules as R, runs
    from app.hrm.payroll_engine import settlement
    with app.app_context():
        init_db()
        c = get_db()
        check("12.5 typed on an Arabic keyboard is 12.5", S.dec("\u0661\u0662\u066b\u0665") == D("12.5"), S.dec("\u0661\u0662\u066b\u0665"))
        check("Arabic thousands mark", k.money("\u0661\u0662\u066c\u0665\u0660\u0660") == D("12500.00"))

        ids = {}
        for code, hire in (("A", "2025-01-01"), ("B", "2025-01-01"), ("C", "2025-01-01"), ("D", "2026-06-16")):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date) "
                      "VALUES (?,?,1,0,?)", ("PL-" + code, "Demo " + code, hire))
            ids[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", ("PL-" + code,)).fetchone()["id"]
        k.set_salary(c, ids["A"], "basic", "9000", "2025-01-01")
        k.set_salary(c, ids["A"], "insurance_wage", "4000", "2025-01-01")
        k.set_salary(c, ids["B"], "basic", "9000", "2025-01-01")
        k.set_salary(c, ids["B"], "basic", "12000", "2026-06-16")          # half the 30-day month each
        k.set_salary(c, ids["C"], "basic", "9000", "2025-01-01")
        k.set_salary(c, ids["D"], "basic", "9000", "2026-06-20")           # entered 4 days after joining
        rows = k.salary_rows(c, "2026-06-01", "2026-06-30")
        got, changed = k.salary_over(rows[ids["B"]], "2026-06-01", "2026-06-30")
        check("a mid-month raise is paid from its date", changed and got["basic"]["amount"] == D("10500.00"), got)
        got, changed = k.salary_over(rows[ids["D"]], "2026-06-16", "2026-06-30")
        check("a salary entered late still covers the days before it", not changed and got["basic"]["amount"] == D("9000"), got)
        check("day 31 adds nothing", k.salary_over([
            {"component": "basic", "amount": "9000", "currency": "EGP", "valid_from": "2025-01-01", "valid_to": "2026-07-30"},
            {"component": "basic", "amount": "12000", "currency": "EGP", "valid_from": "2026-07-31", "valid_to": None}],
            "2026-07-01", "2026-07-31")[0]["basic"]["amount"] == D("9000"))
        check("settlement never counts the insurance wage as pay",
              settlement._monthly_base(c, ids["A"], "2026-06-30", "gross") == D("9000.00"))

        for e, sick, ot in (("A", "0", "{}"), ("B", "0", "{}"), ("C", "4", '{"night": 120}'), ("D", "0", "{}")):
            c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, "
                      "penalties_days, sick_days, late_minutes, ot_minutes_json, created_at) VALUES (?,?,?,?,?,?,?,0,?,?)",
                      (ids[e], "2026-06", "26", "0", "0", "0", sick, ot, "2026-07-01"))
        c.execute("INSERT INTO hrm_att_periods (period, status) VALUES ('2026-06', 'closed')")
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES ('2026-06', 'open')")
        aid, err = ledgers.add_adjustment(c, ids["A"], "2026-06", None, "EARNING", "Expense", "500", "claim", "X",
                                          {"username": "m1"}, code="EXP_REIMB")
        c.execute("UPDATE hrm_pay_adjustments SET status='approved' WHERE id=?", (aid,))
        c.commit()
        u = {"id": 1, "username": "admin", "role": "super_admin", "extra_perms": None}
        rid, err = runs.create_run("2026-06", u)
        check("the month calculates", rid and not err, err)

        def lines(e):
            return {r["code"]: r for r in c.execute("SELECT * FROM hrm_pay_lines WHERE run_id=? AND employee_id=?", (rid, ids[e])).fetchall()}

        def issues(e):
            return {i["code"] for i in json.loads(c.execute("SELECT issues_json FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                                                            (rid, ids[e])).fetchone()["issues_json"])}
        a = lines("A")
        check("the insurance wage is not an allowance", not any("INSURANCE" in x for x in a), list(a))
        check("social insurance is 11% of the insurance wage", D(a["EMP_SI"]["amount"]) == D("440.00"), dict(a["EMP_SI"]))
        check("no insurance wage = a warning", "NO-INSURANCE-WAGE" in issues("B") and "NO-INSURANCE-WAGE" not in issues("A"))
        exp = next(v for x, v in a.items() if x.startswith("ADJ_EXP_REIMB"))
        check("an expense refund is paid untaxed", D(exp["amount"]) == 500 and not exp["taxable"], dict(exp))
        cc = lines("C")
        check("4 approved sick days cost a quarter day each", D(cc["SICK"]["amount"]) == D("300.00"), dict(cc.get("SICK") or {}))
        check("night overtime 2h = 9000/210 x 1.70 x 2", D(cc["OT_NIGHT"]["amount"]) == D("145.71"), dict(cc.get("OT_NIGHT") or {}))
        emps = outputs.employees_info(c, dict(c.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()))
        check("statutory files show the wage the run insured", D(str(emps["PL-A"]["insurance_salary"])) == 4000, emps["PL-A"])
        fp = json.loads(c.execute("SELECT totals_json FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()["totals_json"])["inputs_fp"]
        check("nothing changed = same inputs", runs.inputs_fp(c, "2026-06") == fp)
        k.set_salary(c, ids["A"], "basic", "9500", "2026-06-01")
        check("a raise after the calculation forces a recalculation", runs.inputs_fp(c, "2026-06") != fp)
        c.rollback()
        try:
            c.execute("INSERT INTO hrm_pay_runs (period, status) VALUES ('2026-06', 'draft')")
            dup = True
        except Exception:
            dup = False
        c.rollback()
        check("the database refuses a second live run for a month", not dup)
        # loan ceiling and minimum wage: a signed rule is applied, an unsigned one is only shown
        from app.hrm.payroll_engine import params
        from app.hrm.payroll_engine.calculator import EmployeeRunInput, calculate
        with params.overlay(R.overlay(R.in_force(c, "2026-06-30")), reset=True):
            r = calculate(EmployeeRunInput(employee_id="x", period="2026-06", basic_salary=D("4000"),
                                           loan_installment=D("900"), loan_balance=D("900"),
                                           incentives_from_source=True))
            m = {x.code: x for x in r.components}
            check("a loan takes at most 10% of basic", m["LOAN"].amount == 400 and m["LOAN"].trace["capped_by"] == "AFFORDABILITY")
            check("unsigned minimum wage is not paid", m["MIN_WAGE_ADJ"].amount == 1500 and not m["MIN_WAGE_ADJ"].counts_to_net)
            r = calculate(EmployeeRunInput(employee_id="x", period="2026-06", basic_salary=D("4000"), min_wage_share=D("0.5"),
                                           incentives_from_source=True))
            m = {x.code: x for x in r.components}
            check("signed minimum wage is paid for the share of the month", m["MIN_WAGE_ADJ"].amount == 750 and m["MIN_WAGE_ADJ"].counts_to_net)
        c.close()
    print("FAILED: %d" % len(FAILS) if FAILS else "ALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())

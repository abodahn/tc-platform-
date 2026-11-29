"""Payroll calculation kernel (ported from TC Payroll Test) — golden cases + modules.

    python -m app.hrm.payroll_engine.tests_payroll_engine

Pure Python, no database. Golden policy cases TC-001..036 are copied as they are
(synthetic reference salary 6,300: daily 210, hourly 30, minute 0.50). The other
checks are rewritten with synthetic numbers only — the source suite's
'production case' amounts are not carried over.
"""
import sys
from decimal import Decimal

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app.hrm.payroll_engine import (rates, overtime, meal, attendance, penalties, incentive,
                                    minimum_wage, breastfeeding, validation, loans, guards,
                                    tax, social_insurance as si, finance, gl_export,
                                    statutory_reports as sr, eta_export, params)
from app.hrm.payroll_engine.calculator import EmployeeRunInput, calculate
from app.hrm.payroll_engine.ledger import Component, PayrollRun, EARNING, DEDUCTION, INFO
from app.hrm.payroll_engine.money import money, D
from app.hrm.payroll_engine.overtime import OTSegment, hm
from app.hrm.payroll_engine.finance import NotLockedError

FAIL = []
SALARY = 6300


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def eq(label, actual, expected):
    check(label, actual == expected, f"expected {expected!r}, got {actual!r}")


def _inc(leave, absence):
    return incentive.production_incentive(SALARY, leave_days=leave, absence_days=absence).amount


def golden():
    eq("TC-001 rates", (rates.daily_rate(SALARY), rates.hourly_rate(SALARY), rates.minute_rate(SALARY)),
       (money(210), money(30), money("0.50")))
    eq("TC-002 meal 7h", meal.meal_allowance(total_hours=7), money(30))
    eq("TC-003 meal 12h double", meal.meal_allowance(total_hours=12), money(60))
    eq("TC-004 meal 10h no extra", meal.meal_allowance(total_hours=10), money(30))
    eq("TC-005 breastfeeding (blocked, earning mode)",
       breastfeeding.breastfeeding_earning(SALARY, mode=breastfeeding.EARNING), money("40.50"))
    eq("TC-006 OT day", overtime.overtime_amount(SALARY, [OTSegment(hm("08:00"), hm("11:00"))]), money("121.50"))
    eq("TC-007 OT night", overtime.overtime_amount(SALARY, [OTSegment(hm("18:00"), hm("21:00"))]), money("153"))
    eq("TC-008 OT split day/night",
       overtime.overtime_amount(SALARY, [OTSegment(hm("16:00"), hm("19:00"))]), money("142.50"))
    eq("TC-009 OT holiday",
       overtime.overtime_amount(SALARY, [OTSegment(hm("08:00"), hm("16:00"), holiday=True)]), money("480"))
    eq("TC-010 holiday night no stacking",
       overtime.overtime_amount(SALARY, [OTSegment(hm("18:00"), hm("21:00"), holiday=True)]), money("180"))
    for cid, (lv, ab), exp in (("TC-011", (0, 0), 945), ("TC-012", (1, 0), 945), ("TC-013", (2, 0), 756),
                               ("TC-014", (3, 0), "472.50"), ("TC-015", (4, 0), 0), ("TC-016", (0, 1), 756),
                               ("TC-017", (0, 2), 300), ("TC-018", (0, 3), 0), ("TC-019", (1, 1), "661.50"),
                               ("TC-020", (2, 1), "472.50"), ("TC-021", (1, 2), 200), ("TC-022", (2, 2), 0)):
        eq(f"{cid} production incentive leave={lv} absence={ab}", _inc(lv, ab), money(exp))
    eq("TC-023 absence", attendance.absence_deduction(SALARY, 1), money(210))
    eq("TC-024 sick", attendance.sick_leave_deduction(SALARY, 1), money("52.50"))
    eq("TC-025 permission", attendance.permission_deduction(SALARY, 45), money("22.50"))
    eq("TC-026 simple lateness", attendance.simple_lateness_deduction(SALARY, 12), money(6))
    eq("TC-027 lateness penalty 1st", penalties.lateness_penalty_days(1), D("0.5"))
    ex = penalties.apply_monthly_cap(6)
    eq("TC-028 penalty cap + carry", (ex.executed_days, ex.carried_days), (D(5), D(1)))
    eq("TC-029 proration day 10", rates.proration_deduction(SALARY, rates.pre_hire_nonworking_days(10)),
       money("1890"))
    eq("TC-030 minimum wage mechanics",
       minimum_wage.net_with_minimum(4850, excluded_earnings=405, deductions=0, target=5500), money("5905"))
    eq("TC-031 duplicate premium invoice", validation.validate_premium_batch("INV-1", {"INV-1"}).code, "REJECT")
    eq("TC-032 missing employee id", validation.validate_employee_id("").code, "REJECT")
    eq("TC-033 negative OT", validation.validate_overtime_hours(-2).code, "REJECT")
    eq("TC-034 unapproved incentive held",
       incentive.production_incentive(SALARY, 0, 0, approved=False).status, "PENDING")
    eq("TC-035 negative piece incentive", validation.piece_incentive_guard(D("-50")).code, "REVIEW")
    eq("TC-036 post-lock edit -> retro", validation.post_lock_edit(is_locked=True).code, "RETRO")


def modules():
    # loans (VR-016)
    r = loans.installment_for(balance=2000, installment=500)
    check("loan: normal installment", r.amount == money(500) and r.remaining_balance == money(1500))
    r = loans.installment_for(balance=300, installment=500)
    check("loan: never above the balance", r.amount == money(300) and r.capped_by == "BALANCE")
    run = calculate(EmployeeRunInput(employee_id="E1", period="2026-07", basic_salary=6300,
                                     loan_installment=D(500), loan_balance=D(300)))
    check("loan: wired into the calculator, capped", [c.amount for c in run.components if c.code == "LOAN"]
          == [money(300)])

    # tax (synthetic): 100,000 taxable -> 0 + 1,500 + 2,250 + 6,000
    eq("tax: nothing below the first band", tax.annual_tax(D(35000)), money(0))
    eq("tax: band edges", (tax.annual_tax(D(40000)), tax.annual_tax(D(55000)), tax.annual_tax(D(70000))),
       (money(0), money(1500), money(3750)))
    eq("tax: synthetic 100k", tax.annual_tax(D(100000)), money(9750))
    b = tax.tax_breakdown(D(10000), D(1000), D(20000), D(500))
    eq("tax: base = allowances - SI - attendance", b["monthly_income_for_tax"], money(8500))
    eq("tax: monthly = annual / 12", b["monthly_tax"], money(tax.annual_tax(D(8500 * 12 - 20000)) / 12))
    with params.overlay({"P-TAX-BRACKETS": [[D(10000), D(0)], [None, D("0.10")]]}, reset=True):
        eq("tax: brackets come from the rule overlay", tax.annual_tax(D(30000)), money(2000))
    eq("tax: default scale again outside the overlay", tax.annual_tax(D(30000)), money(0))

    # social insurance
    eq("SI: 11% of the insurance wage", si.employee_si(D(5000)), money(550))
    eq("SI: zero insurance wage -> no SI", si.employee_si(0), money(0))
    eq("SI: floor/ceiling clamp", si.employee_si(D(20000), D("0.11"), D(2000), D(10000)), money(1100))

    # statutory on: tax still due with no insurance wage
    with params.overlay({"P-STATUTORY-ENABLED": 1}, reset=True):
        r = calculate(EmployeeRunInput(employee_id="E9", period="2026-07", basic_salary=12000))
        codes = {c.code: c.amount for c in r.components}
        check("statutory: tax without SI when insurance wage is 0", "INCOME_TAX" in codes and "EMP_SI" not in codes)
        check("statutory: net reconciles to the ledger", r.reconciles())

    # rule overlay changes the fingerprint (reproducibility key)
    base = calculate(EmployeeRunInput(employee_id="E1", period="2026-07", basic_salary=6300)).fingerprint
    with params.overlay({"P-MEAL-BASE": 31}, reset=True):
        other = calculate(EmployeeRunInput(employee_id="E1", period="2026-07", basic_salary=6300)).fingerprint
    again = calculate(EmployeeRunInput(employee_id="E1", period="2026-07", basic_salary=6300)).fingerprint
    check("fingerprint: same inputs, same hash", base == again)
    check("fingerprint: a changed rule changes the hash", base != other)

    # penalty days input (platform port) obey the monthly cap
    r = calculate(EmployeeRunInput(employee_id="E2", period="2026-07", basic_salary=6300, penalty_days=D(7)))
    pen = [c for c in r.components if c.code == "PENALTY"][0]
    check("penalty days: cap 5 executed, 2 carried", pen.amount == money(1050) and pen.trace["carried_days"] == "2")

    # guards
    bad = PayrollRun("X", "2026-07", 1, [Component("BASIC", "a", "a", EARNING, money(100)),
                                         Component("ABSENCE", "a", "a", DEDUCTION, money(300))],
                     "t", "t", "t")
    ok, blocking = guards.can_lock({"X": bad})
    check("guards: negative net blocks the lock", not ok and any(i.code == "BR-046" for i in blocking))

    # finance outputs — locked only, totals equal net, GL balanced
    runs = {"E001": calculate(EmployeeRunInput(employee_id="E001", period="2026-07", basic_salary=6300,
                                               sick_days=1, loan_installment=D(500),
                                               breastfeeding_eligible=True)),
            "E002": calculate(EmployeeRunInput(employee_id="E002", period="2026-07", basic_salary=5000,
                                               premium_card=D(120))),
            "E003": calculate(EmployeeRunInput(employee_id="E003", period="2026-07", basic_salary=4000))}
    for state in ("Draft", "Approved"):
        try:
            finance.payment_file(runs, state)
            check(f"payment file refused for {state}", False)
        except NotLockedError:
            check(f"payment file refused for {state}", True)
    emps = {"E001": {"payment_method": "account", "account_no": "100200300"},
            "E002": {"payment_method": "card", "national_id": "00000000000000"},
            "E003": {"payment_method": "cash"}}
    pay = finance.payment_file(runs, "Locked", employees=emps)
    net = money(sum(r.net for r in runs.values()))
    check("payment: bank + cash + held == total net",
          money(pay["total"] + pay["cash_total"] + pay["blocked_total"]) == net, (pay["total"], net))
    check("payment: the cash payee is on the cash sheet only", pay["cash_count"] == 1 and pay["count"] == 2)
    gl = finance.gl_summary(runs, "Locked")
    check("GL summary balanced and payable == net", gl["balanced"] and gl["payable_net"] == net)
    check("blocked components never reach the GL", all(e["component"] != "BREASTFEED" for e in gl["entries"]))
    lines = gl_export.journal_entries(runs, cost_center_of=lambda e: "CC1" if e != "E003" else "CC2")
    tb = gl_export.trial_balance(lines)
    check("GL journal balanced", tb["balanced"], tb["difference"])
    check("GL journal: each cost centre balances",
          all(v["balanced"] for v in gl_export.group_by_cost_center(lines).values()))
    check("GL journal: net payable == run net", gl_export.net_payable_total(lines, period="2026-07") == net)

    # statutory returns foot to their rows
    with params.overlay({"P-STATUTORY-ENABLED": 1}, reset=True):
        sruns = {"E1": calculate(EmployeeRunInput(employee_id="E1", period="2026-07", basic_salary=15000,
                                                  insurance_salary=D(8000))),
                 "E2": calculate(EmployeeRunInput(employee_id="E2", period="2026-07", basic_salary=5000,
                                                  insurance_salary=D(4000)))}
    w = sr.income_tax_withholding_return(sruns)
    check("ETA withholding: total = sum of INCOME_TAX lines", w["totals"]["total_tax_withheld"] == money(
        sum(c.amount for r in sruns.values() for c in r.components if c.code == "INCOME_TAX")))
    s = sr.social_insurance_contribution_return(sruns)
    check("NOSI schedule: employee share = 11% of each insurance wage",
          s["totals"]["total_employee_share"] == money(880 + 440))
    check("every statutory spec is marked needs_official_template",
          all(x.needs_official_template for x in sr.REPORT_CATALOG))
    txt = eta_export.to_csv([])
    check("ETA 109-column file header", len(txt.splitlines()[0].split(",")) >= 100 and eta_export.NEEDS_OFFICIAL_TEMPLATE)


def run():
    golden()
    modules()
    print(f"\n{len(FAIL)} failure(s)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(run())

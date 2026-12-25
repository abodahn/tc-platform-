"""Monthly payroll runs (PPTX P2.3) on the ported kernel.

  create_run -> calculate (draft, any number of times) -> 'calculate' task done
  -> payroll_manager -> hr_manager -> finance_budget -> factory_manager|ceo
  (every reject goes back to calculate) -> lock (SHA-256, guards, no blocked rule)
  -> disburse (bank / cash from the LOCKED run) -> payslips -> paid.

Inputs come only from the shared contracts (app/hrm/contracts.py): salary of
record, the CLOSED attendance month, the leave ledger through unpaid days, plus
this lane's approved input batches, adjustments, advances and penalties.

Connections: on PostgreSQL get_db() is one shared connection per request and the
workflow engine commits it, so every function here commits its own writes BEFORE it
calls workflow.start / workflow.act, and the p23 hook below never commits.
"""
import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.db import get_db, log_audit, utcnow
from app.hrm import contracts as k, workflow as wf
from app.hrm.dbx import bulk_insert as _bulk_insert
from app.hrm.payroll_engine import gl_export, guards, params, rates, tax
from app.hrm.payroll_engine.ledger import DEDUCTION, EARNING, Component, fit_to_pay
from app.hrm.payroll_engine.calculator import NON_TAXABLE_EARNINGS, EmployeeRunInput, calculate as kcalc

from . import advances, bell, inputs as pin, ledgers, outputs, rules as R, scope_j
from .constants import INPUT_CODES, OT_CATEGORIES, VARIANCE_FLAG_PCT
from .signing import sign_task

ZERO = Decimal("0")


def now_cairo():
    from app.timefmt import now_local
    return now_local().date()


# ---- periods --------------------------------------------------------------------
def bounds(period):
    y, m = (int(x) for x in period.split("-"))
    first = date(y, m, 1)
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return first, last


def add_months(period, n):
    y, m = (int(x) for x in period.split("-"))
    i = y * 12 + (m - 1) + n
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def valid_period(p):
    try:
        y, m = (int(x) for x in str(p).split("-"))
        return 2000 <= y <= 2100 and 1 <= m <= 12 and len(str(p)) == 7
    except Exception:
        return False


def open_period(conn, period, cutoff, user):
    if not valid_period(period):
        return None, "bad_period"
    if conn.execute("SELECT id FROM hrm_pay_periods WHERE period=?", (period,)).fetchone():
        return None, "duplicate"
    if cutoff:
        try:
            cutoff = date.fromisoformat(cutoff).isoformat()
        except ValueError:
            return None, "bad_date"
    pid = conn.execute("INSERT INTO hrm_pay_periods (period, status, cutoff_date, created_by, created_at) "
                       "VALUES (?,'open',?,?,?)", (period, cutoff or None, user["username"], utcnow())).lastrowid
    return pid, None


def set_cutoff(period, cutoff, reason, user):
    """Correct the input cut-off date of an open month, with a reason (a wrong date would otherwise
    stop every input of the month)."""
    reason = (reason or "").strip()[:300]
    try:
        new = date.fromisoformat((cutoff or "").strip()).isoformat() if (cutoff or "").strip() else None
    except ValueError:
        return "bad_date"
    if not reason:
        return "reason_required"
    conn = get_db()
    try:
        p = conn.execute("SELECT status, cutoff_date FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
        if not p:
            return "no_period"
        if p["status"] != "open":
            return "period_locked"
        conn.execute("UPDATE hrm_pay_periods SET cutoff_date=? WHERE period=?", (new, period))
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_cutoff", f"{period} cut-off {p['cutoff_date'] or '-'} -> {new or '-'}: {reason}")
    return None


def periods(conn):
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_periods ORDER BY period DESC").fetchall()]
    closed = {r["period"] for r in conn.execute("SELECT period FROM hrm_att_periods WHERE status='closed'").fetchall()}
    by = {}
    for r in conn.execute("SELECT id, period, version, status, totals_json, sha256 FROM hrm_pay_runs ORDER BY id DESC").fetchall():
        by.setdefault(r["period"], []).append(dict(r, totals=json.loads(r["totals_json"] or "{}")))
    for p in rows:
        p["attendance_closed"], p["runs"] = p["period"] in closed, by.get(p["period"], [])
    return rows


# ---- run creation / calculation -----------------------------------------------------
def create_run(period, user):
    """(run_id, None) or (None, error). Starts the P2.3 workflow on the new run."""
    conn = get_db()
    try:
        p = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
        if not p:
            return None, "no_period"
        if p["status"] != "open":
            return None, "period_locked"
        if _earlier_open(conn, period):
            return None, "previous_open"
        if conn.execute("SELECT id FROM hrm_pay_runs WHERE period=? AND status!='cancelled'",
                        (period,)).fetchone():
            return None, "run_exists"
        if k.closed_totals(conn, period) is None:
            return None, "attendance_open"
        rid = conn.execute("INSERT INTO hrm_pay_runs (period, version, status, maker_user_id, created_by, "
                           "created_at) VALUES (?,0,'draft',?,?,?)",
                           (period, user["id"], user["username"], utcnow())).lastrowid
        err = _calculate(conn, rid, user)
        if err:
            conn.rollback()
            return None, err
        conn.commit()
    except Exception as e:
        conn.rollback()
        if "ux_hrm_payrun_live" in str(e) or "hrm_pay_runs.period" in str(e):
            return None, "run_exists"            # two people pressed the button together
        raise
    finally:
        conn.close()
    inst = wf.start("p23_payroll", "pay_run", rid, user, {"period": period, "run_id": rid})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_pay_runs SET wf_instance_id=? WHERE id=?", (inst["id"], rid))
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_create", f"run {rid} period {period}")
    return rid, None


def recalculate(run_id, user):
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        if run["status"] != "draft":
            return "not_draft"
        err = _calculate(conn, run_id, user)
        if err:
            conn.rollback()
            return err
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_recalc", f"run {run_id}")
    return None


def _earlier_open(conn, period):
    """Months are paid in order: carried penalty days and loan repayments are posted at
    the previous month's lock, so an earlier opened month must be locked first."""
    return bool(conn.execute("SELECT id FROM hrm_pay_periods WHERE period<? AND status NOT IN ('locked','paid')",
                             (period,)).fetchone())


def _open_exits(conn):
    """{employee_id: last working day} of the exits still being processed: pay stops on that day, the
    final settlement pays the rest."""
    return {r["employee_id"]: r["lwd"][:10] for r in conn.execute(
        "SELECT employee_id, lwd FROM hrm_exits WHERE status IN ('in_progress','approved') "
        "AND COALESCE(lwd,'')<>'' ORDER BY id").fetchall()}


def _population(conn, first, last, open_exits):
    """([(employee row, termination_date | None, hire_date | None)] paid in the period, [the files not
    activated yet whose hire date is not after it])."""
    exited, hired = {}, {}
    for e in k.events(conn, kind="exited", date_to=last):
        exited[e["employee_id"]] = max(exited.get(e["employee_id"], ""), e["effective_date"])
    for e in k.events(conn, kind="hired", date_to=last):
        hired[e["employee_id"]] = max(hired.get(e["employee_id"], ""), e["effective_date"])
    for eid in [x for x, d in exited.items() if hired.get(x, "") > d]:
        del exited[eid]                               # rehired after that exit: employed again
    exited = {**open_exits, **exited}
    out, drafts = [], []
    for e in conn.execute("SELECT * FROM prob_employees WHERE COALESCE(is_deleted,0)=0 ORDER BY employee_code"
                          ).fetchall():
        e = dict(e)
        if (e.get("employment_status") or "") == "draft":     # file not activated yet (P2.1), a rehire's too
            hire = str(e.get("hire_date") or e.get("joining_date") or "")[:10]
            if hire and hire <= last.isoformat():
                drafts.append((e, hire))
            continue
        term = exited.get(e["id"])
        if term and term < first.isoformat():
            continue                                  # left before the month
        if not term and not e.get("active", 1):
            continue
        hire = hired.get(e["id"]) or e.get("hire_date") or e.get("joining_date")
        if hire and str(hire)[:10] > last.isoformat():
            continue                                  # joins after the month
        out.append((e, term, str(hire)[:10] if hire else None))
    return out, drafts


def _paid_runs(conn, first_period, period):
    """{month: run id} of the locked runs from `first_period` up to the month before `period`."""
    return {r["period"]: r["id"] for r in conn.execute(
        "SELECT id, period FROM hrm_pay_runs WHERE status IN ('locked','disbursed','paid') AND period>=? AND period<? "
        "ORDER BY id", (first_period, period)).fetchall()}


def _missed_months(conn, period, people):
    """{employee_id: [locked months since the hire date in which the person was not paid]} — the file was
    activated after that month closed. An approved adjustment that names the month closes it.
    shortcut: looks 12 months back, enough while HR activates a file within the year."""
    paid = _paid_runs(conn, add_months(period, -12), period)
    since = {e["id"]: hire[:7] for e, _t, hire in people if hire and paid and hire[:7] < period and hire[:7] >= min(paid)}
    out = {i: {m for m in paid if m >= h} for i, h in since.items()}
    ids = sorted(out)
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ",".join("?" * len(part))
        for r in conn.execute("SELECT x.employee_id, r.period FROM hrm_pay_run_emps x JOIN hrm_pay_runs r ON r.id=x.run_id "
                              f"WHERE x.employee_id IN ({marks}) AND r.status IN ('locked','disbursed','paid')", part).fetchall():
            out[r["employee_id"]].discard(r["period"])
        for r in conn.execute("SELECT employee_id, origin_period FROM hrm_pay_adjustments WHERE status IN ('approved','applied') "
                              f"AND employee_id IN ({marks})", part).fetchall():
            out[r["employee_id"]].discard(r["origin_period"])
    return {i: sorted(m) for i, m in out.items() if m}


def _tax_year(conn, period, closing):
    """{employee_id: (taxable base, tax withheld, months) of the year's earlier months} for the people whose
    tax year closes in this run ({employee_id: hire date}), and how many of them worked a month of this
    year that was not paid here: their year is not complete, so it is not settled."""
    jan = period[:4] + "-01"
    paid = _paid_runs(conn, jan, period)
    base, withheld, months = {}, {}, {i: set() for i in closing}
    ids = sorted(closing)
    one = f" AND employee_id IN ({','.join('?' * len(ids))})" if len(ids) <= 500 else ""
    for month, rid in paid.items():
        for r in conn.execute("SELECT employee_id, code, category, amount, trace_json FROM hrm_pay_lines WHERE run_id=? "
                              "AND code IN ('INCOME_TAX','TAX_YEAR') AND counts_to_net=1" + one,
                              [rid] + (ids if one else [])).fetchall():
            i = r["employee_id"]
            if i not in closing:
                continue
            months[i].add(month)
            withheld[i] = withheld.get(i, ZERO) + (1 if r["category"] == DEDUCTION else -1) * Decimal(r["amount"])
            if r["code"] == "INCOME_TAX":
                base[i] = base.get(i, ZERO) + Decimal(json.loads(r["trace_json"] or "{}").get("monthly_income_for_tax") or 0)
    out, gaps = {}, 0
    for i, hire in closing.items():
        m = max(jan, (hire or jan)[:7])
        while m < period:
            months[i].add(m)
            m = add_months(m, 1)
        if months[i] - set(paid):
            gaps += 1
        else:
            out[i] = (base.get(i, ZERO), withheld.get(i, ZERO), len(months[i]) + 1)
    return out, gaps


def _settle_tax_year(r, year, mode):
    """Add the year-end line to the calculated run `r`: tax due on the year's taxable base less the tax
    withheld in the year, taken (DEDUCTION) or given back (EARNING, not taxed)."""
    now = next((c for c in r.components if c.code == "INCOME_TAX" and c.counts_to_net), None)
    if not now:
        return
    base, withheld, months = year
    base += Decimal(now.trace["monthly_income_for_tax"])
    withheld += now.amount
    due = tax.year_tax(base, months, mode == 2, params.value("P-TAX-EXEMPT"))
    diff = due - withheld
    if abs(diff) <= Decimal("0.01") * months:          # only the piastres of the monthly rounding
        return
    r.components.append(Component(
        "TAX_YEAR", "تسوية ضريبة الدخل عن السنة", "Income tax settlement for the year",
        DEDUCTION if diff > 0 else EARNING, k.money(abs(diff)), "STAT-TAX-YEAR",
        param_refs=("P-TAX-YEAR-SETTLE", "P-TAX-EXEMPT", "P-TAX-BRACKETS"),
        trace={"year_taxable_base": str(base), "months": months, "method": int(mode),
               "year_tax_due": str(due), "tax_withheld_in_year": str(withheld)}))


def _gl_account(coa, code, category):
    if code == gl_export.EMPLOYER_SI_CODE:
        return coa.employer_si_expense
    return gl_export.account_for(coa.component_accounts, coa, code, category)


def _after_exit(conn, leavers, last):
    """{employee_id: {total: days}} the closed month counted AFTER a leaver's last day (the exit was
    recorded after the close). Those days are already outside the pay: never deducted a second time."""
    if not leavers:
        return {}
    from app.hrm.time import engine as te
    from app.hrm.time.constants import EXC_COUNTED
    out, end = {}, last.isoformat()
    first_exit = min(leavers.values())

    def add(eid, key, n):
        d = out.setdefault(eid, {})
        d[key] = d.get(key, ZERO) + k.days(n)
    for r in conn.execute("SELECT employee_id, work_date FROM hrm_att_exceptions WHERE kind='absence' AND work_date>? "
                          f"AND work_date<=? AND status IN ({','.join('?' * len(EXC_COUNTED))})",
                          (first_exit, end, *EXC_COUNTED)).fetchall():
        if r["work_date"] > leavers.get(r["employee_id"], end):
            add(r["employee_id"], "absent_days", 1)
    types = {r["code"]: r for r in conn.execute("SELECT code, is_paid, count_basis FROM hrm_leave_types").fetchall()}
    wk, hol = te.calendar(conn)
    for r in conn.execute("SELECT employee_id, leave_type, from_date, to_date, days FROM ppl_leave WHERE "
                          "status='approved' AND to_date>? AND from_date<=?", (first_exit, end)).fetchall():
        term, lt = leavers.get(r["employee_id"]), types.get(r["leave_type"] or "")
        sick = (r["leave_type"] or "") == "sick"
        if not term or not lt or (lt["is_paid"] and not sick):
            continue                                  # the same rows as the month totals (time/engine)
        s = max(date.fromisoformat(r["from_date"][:10]), date.fromisoformat(term) + timedelta(days=1))
        e = min(date.fromisoformat(r["to_date"][:10]), last)
        if s > e:
            continue
        n = te._working_days(s, e, wk, hol) if lt["count_basis"] == "working" else (e - s).days + 1
        if r["days"] is not None and float(r["days"]) < 1:
            n = min(n, 1) * Decimal("0.5")
        add(r["employee_id"], "sick_days" if sick and lt["is_paid"] else "unpaid_leave_days", n)
    return out


def _days_in_month(att, after, start, on, outside, dm):
    """The absent, unpaid and sick days a 30-day month can hold: without the days after the exit, never
    more than the days owed. Calendar days fill it: 31 (or 28) unpaid days are a whole month, and a
    person entitled to one day of a 31-day month keeps one day."""
    att = dict(att, **{key: max(ZERO, att[key] - n) for key, n in (after or {}).items()})
    left = max(ZERO, dm - outside)
    owed = Decimal((date.fromisoformat(on) - date.fromisoformat(start)).days + 1)       # calendar days employed
    off = att["unpaid_leave_days"] + att["absent_days"]
    if att["unpaid_leave_days"] >= owed:
        att["unpaid_leave_days"] = left
    elif off < owed:
        left = max(ZERO, left - min(Decimal(1), owed - off)) if off >= left else left
    for key in ("unpaid_leave_days", "absent_days", "sick_days"):
        att[key] = min(att[key], left)
        left -= att[key]
    return att


def _benefits(conn, period):
    """{employee_id: [(plan_code, label, amount)]}: the employees' share of their benefit plans."""
    from app.hrm.benefits import services as bs
    fn = getattr(bs, "monthly_deductions", None)       # the benefits module adds it
    return fn(conn, period) if fn else {}


def _calculate(conn, run_id, user):
    """Draft: replace the run's lines with a fresh calculation. Never commits."""
    run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    period = run["period"]
    first, last = bounds(period)
    totals = k.closed_totals(conn, period)
    if totals is None:
        return "attendance_open"
    rules = R.in_force(conn, last)
    snap = R.snapshot(rules)
    batch = pin.approved_inputs(conn, period)
    adjs = ledgers.approved_adjustments(conn, period)
    due = advances.due_for_period(conn, period)
    pen = ledgers.penalty_days_for(conn, period, add_months(period, -1))
    ben, exits = _benefits(conn, period), _open_exits(conn)
    fp = _fp(batch, adjs, due, pen, _people_fp(conn, first, last, ben, exits))
    people, drafts = _population(conn, first, last, exits)
    missed = _missed_months(conn, period, people)
    after = _after_exit(conn, {e["id"]: t for e, t, _h in people if t and t < last.isoformat()}, last)
    with_dest = outputs.with_destination(conn)
    retro_tax = (rules.get("P-RETRO-TAX") or {}).get("value")
    salaries = k.salary_rows(conn, first, last)
    alw_prorate = str((rules.get("P-ALW-PRORATE") or {}).get("value") or "0") not in ("0", "0.0")
    prev = _prev_nets(conn, period)
    coa = gl_export._effective_coa(period)
    version = (run["version"] or 0) + 1
    issues, lines, emps = [], [], []
    tot = {"employees": 0, "gross": ZERO, "deductions": ZERO, "net": ZERO, "employer_cost": ZERO,
           "excluded": 0, "prev_net": ZERO}
    # the tax year closes in December, and in the last month of a leaver
    closing = {e["id"]: hire for e, t, hire in people if period.endswith("-12") or (t and t <= last.isoformat())}
    year_rule = rules.get("P-TAX-YEAR-SETTLE") or {}
    year_mode = Decimal(str(year_rule.get("value") or 0)) if year_rule.get("status") == "active" else None
    years = {}
    if closing and year_mode is None:
        issues.append({"severity": "Warning", "code": "TAX-YEAR", "employee_code": "", "message":
                       f"the income tax of the year is not settled for {len(closing)} people whose tax year closes in this "
                       "month: rule P-TAX-YEAR-SETTLE waits for Finance"})
    elif closing and year_mode in (1, 2):
        years, gaps = _tax_year(conn, period, closing)
        gaps += sum(1 for i in missed if years.pop(i, None))       # a month still owed: the year is not complete
        if gaps:
            issues.append({"severity": "Warning", "code": "TAX-YEAR", "employee_code": "", "message":
                           f"the income tax of the year is not settled for {gaps} people: they worked months of this year "
                           "that were not paid on this system"})
    for e, hire in drafts:
        issues.append({"severity": "Warning", "code": "DRAFT-JOINER", "employee_code": e["employee_code"], "message":
                       f"hired on {hire}, the file is not activated yet: not paid in this run"})
    with params.overlay(R.overlay(rules), reset=True):
        for eid in sorted((set(batch) | set(adjs)) - {e["id"] for e, _t, _h in people}):
            r = conn.execute("SELECT employee_code FROM prob_employees WHERE id=?", (eid,)).fetchone()
            issues.append({"severity": "Warning", "code": "INPUT-NOT-PAID", "employee_code": r["employee_code"] if r else str(eid),
                           "message": "approved input or adjustment for someone not employed in this month: not paid"})
        for e, term, hire in people:
            eid, code = e["id"], e["employee_code"]
            on = min(last.isoformat(), term) if term else last.isoformat()
            start = hire if hire and hire > first.isoformat() else first.isoformat()
            sal, raised = k.salary_over(salaries.get(eid, []), min(start, on), on)
            basic = sal.pop("basic", None)
            insured = sal.pop("insurance_wage", None)          # a base for social insurance, never paid
            if not basic:
                tot["excluded"] += 1
                # worked in the closed month: never silently unpaid -> the run cannot lock
                issues.append({"severity": "Critical" if eid in totals or eid in batch or eid in adjs else "Warning",
                               "code": "NO-SALARY",
                               "employee_code": code,
                               "message": "no salary of record on the period end - not paid"})
                continue
            emp_issues = []
            if eid in missed:
                emp_issues.append({"severity": "Warning", "code": "MISSED-MONTH", "employee_code": code, "message":
                                   f"employed but not paid in {', '.join(missed[eid])}: pay it with an adjustment that "
                                   "names the original month"})
            if any(v["currency"] != "EGP" for v in [basic, *sal.values()]):
                emp_issues.append({"severity": "Critical", "code": "CURRENCY", "employee_code": code,
                                   "message": "salary not in EGP"})
            if raised:
                emp_issues.append({"severity": "Info", "code": "SALARY-CHANGED", "employee_code": code,
                                   "message": "salary changed during the month: each amount is paid for its own days"})
            att = totals.get(eid)
            if att is None:
                att = {"sick_days": ZERO, "absent_days": ZERO, "unpaid_leave_days": ZERO, "penalties_days": ZERO,
                       "late_minutes": 0, "ot_minutes": {}}
                emp_issues.append({"severity": "Warning", "code": "NO-ATTENDANCE", "employee_code": code,
                                   "message": "no closed attendance totals for this employee"})
            # the kernel counts a 30-day month: day 31 is day 30, a last-day leaver worked it all
            join_day = min(int(hire[8:10]), 30) if hire and hire[:7] == period and hire > first.isoformat() else None
            term_day = min(int(term[8:10]), 30) if term and term[:7] == period and term < last.isoformat() else None
            dm, outside = Decimal(str(params.value("P-DAYS-MONTH"))), Decimal(rates.nonworking_days(join_day, term_day))
            att = _days_in_month(att, after.get(eid), min(start, on), on, outside, dm)
            if eid in exits:
                emp_issues.append({"severity": "Info", "code": "OPEN-EXIT", "employee_code": code,
                                   "message": f"end of service in progress: paid to the last working day {exits[eid]}"})
            kw = {"join_day": join_day, "termination_day": term_day, "absence_days": att["absent_days"], "unpaid_days": att["unpaid_leave_days"],
                  "late_hours": Decimal(att["late_minutes"]) / 60,
                  "penalty_days": att["penalties_days"] + pen.get(eid, ZERO),
                  "sick_days": att["sick_days"], "incentives_from_source": True}
            for cat, minutes in att["ot_minutes"].items():
                f = OT_CATEGORIES.get(str(cat).lower())
                if not f:
                    emp_issues.append({"severity": "Critical", "code": "OT-CATEGORY", "employee_code": code,
                                       "message": f"unknown overtime category {cat!r}"})
                    continue
                kw[f] = kw.get(f, ZERO) + Decimal(minutes) / 60
            typed = batch.get(eid, {})
            if att["ot_minutes"] and any(typed.get(c) for c in ("ot_day_hours", "ot_night_hours", "ot_rest_hours")):
                emp_issues.append({"severity": "Critical", "code": "OT-TWICE", "employee_code": code,
                                   "message": "overtime comes from attendance and from an input sheet: keep one"})
            if att["sick_days"] and typed.get("sick_days"):
                emp_issues.append({"severity": "Critical", "code": "SICK-TWICE", "employee_code": code,
                                   "message": "sick days come from approved leave and from an input sheet: keep one"})
            for c, val in typed.items():
                f = INPUT_CODES[c][0]
                kw[f] = kw.get(f, ZERO) + val
            ins = insured["amount"] if insured else (k.money(str(e["insurance_wage"]))
                                                     if e.get("insurance_wage") not in (None, "") else ZERO)
            kw["insurance_salary"] = ins
            for f, key in (("si_floor", "P-SI-FLOOR"), ("si_ceil", "P-SI-CEIL")):
                v = (rules.get(key) or {}).get("value")
                kw[f] = Decimal(str(v)) if v is not None else None       # no figure from Finance = no clamp
            if ins <= 0:
                emp_issues.append({"severity": "Warning", "code": "NO-INSURANCE-WAGE", "employee_code": code,
                                   "message": "no insurance wage on file: no social insurance is deducted"})
            d = due.get(eid)
            if d:
                kw["loan_installment"], kw["loan_balance"] = d["installment"], d["balance"]
            # allowances follow the basic's entitled days (P-ALW-PRORATE, HR to confirm)
            off = outside + att["absent_days"] + att["unpaid_leave_days"]
            worked = max(ZERO, (dm - off) / dm) if off > 0 else Decimal("1")
            frac = worked if alw_prorate else Decimal("1")
            if (rules.get("P-MIN-WAGE") or {}).get("status") == "active":
                kw["min_wage_share"] = worked
            manual, prorated = [], set()
            for comp, v in sorted(sal.items()):
                amt = k.money(v["amount"] * frac) if frac != 1 else v["amount"]
                if v["amount"] <= 0 or amt <= 0:
                    continue
                if frac != 1:
                    prorated.add("ADJ_ALW_" + comp.upper()[:16])
                manual.append({"code": "ALW_" + comp.upper()[:16], "label_ar": comp, "label_en": comp,
                               "category": "EARNING", "amount": amt,
                               "reason": "salary of record" + (f" x {dm - off}/{dm} days" if frac != 1 else "")})
            for a in adjs.get(eid, []):
                if a["code"].startswith("RETRO") and a["category"] == "DEDUCTION":
                    if retro_tax is None:
                        emp_issues.append({"severity": "Warning", "code": "RETRO-TAX", "employee_code": code,
                                           "message": "takes back pay of an earlier month: the tax already paid on it is "
                                                      "not lowered until the P-RETRO-TAX rule is decided"})
                    elif Decimal(str(retro_tax)) == 1:
                        a = dict(a, code="RETROTAX" + a["code"][5:])
                manual.append(dict(a))
            for plan, label, amount in ben.get(eid, []):
                if k.money(amount) > 0:                                  # after tax: no rule says otherwise
                    manual.append({"code": f"BEN_{plan}"[:40], "label_ar": label, "label_en": label,
                                   "category": "DEDUCTION", "amount": k.money(amount), "reason": "benefit plan"})
            kw["manual_adjustments"] = manual
            r = kcalc(EmployeeRunInput(employee_id=code, period=period, basic_salary=basic["amount"], **kw),
                      run_version=version)
            if eid in years:
                _settle_tax_year(r, years[eid], year_mode)
            owed = fit_to_pay(r)
            if owed:
                emp_issues.append({"severity": "Warning", "code": "NOT-COVERED", "employee_code": code, "message":
                                   f"deductions above the month's pay: {sum(Decimal(o['amount']) for o in owed)} "
                                   "waits as a deduction of the next month"})
            if r.net > 0 and eid not in with_dest and (e.get("pay_group") or "").lower() != "cash":
                emp_issues.append({"severity": "Warning", "code": "NO-PAY-DETAILS", "employee_code": code,
                                   "message": "no bank account, salary card or cash choice on file: the pay will be held"})
            for i in guards.check_run(r):
                emp_issues.append({"severity": i.severity, "code": i.code, "employee_code": code,
                                   "message": i.message})
            if any(c.code == "MIN_WAGE_ADJ" and c.blocked_by and c.amount > 0 for c in r.components):
                emp_issues.append({"severity": "Warning", "code": "BELOW-MIN-WAGE", "employee_code": code,
                                   "message": "pay is under the minimum wage; the top-up waits for the P-MIN-WAGE rule"})
            pn = prev.get(eid)
            var = (r.net - pn) if pn is not None else None
            emps.append((run_id, eid, code, str(r.total_earnings), str(r.total_deductions), str(r.net),
                         str(r.net_before_floor), None if pn is None else str(pn),
                         None if var is None else str(var), r.fingerprint,
                         json.dumps(emp_issues), json.dumps({
                             "adjustments": [a["id"] for a in adjs.get(eid, [])],
                             "advances": [[x[0], str(x[1])] for x in d["items"]] if d else [],
                             "owed": owed, "insurance_wage": str(ins), "basic": str(basic["amount"])})))
            for c in r.components:
                refs = tuple(c.param_refs) + (("P-ALW-PRORATE",) if c.code in prorated else ()) + (
                    ("P-RETRO-TAX",) if retro_tax is not None and c.code.startswith("ADJ_RETRO") else ())
                lines.append((run_id, eid, c.code, c.label_ar, c.label_en, c.category, str(c.amount),
                              c.rule_id, ",".join(refs), c.status, c.blocked_by, int(c.counts_to_net),
                              json.dumps(c.trace, default=str, ensure_ascii=False),
                              _gl_account(coa, c.code, c.category),
                              int(c.category in ("EARNING", "ADJUSTMENT") and c.code not in NON_TAXABLE_EARNINGS)))
                if c.code == gl_export.EMPLOYER_SI_CODE:
                    tot["employer_cost"] += c.amount
            issues += emp_issues
            tot["employees"] += 1
            tot["gross"] += r.total_earnings
            tot["deductions"] += r.total_deductions
            tot["net"] += r.net
            tot["prev_net"] += pn or ZERO
    first_ones = ("TAX-YEAR", "DRAFT-JOINER", "MISSED-MONTH")          # the page shows the first 300
    issues.sort(key=lambda i: (i["severity"] != "Critical", i["code"] not in first_ones))
    conn.execute("DELETE FROM hrm_pay_lines WHERE run_id=?", (run_id,))
    conn.execute("DELETE FROM hrm_pay_run_emps WHERE run_id=?", (run_id,))
    _bulk_insert(conn, "hrm_pay_run_emps", ("run_id", "employee_id", "employee_code", "gross", "deductions", "net",
                                            "net_before_floor", "prev_net", "variance", "fingerprint", "issues_json",
                                            "inputs_json"), emps)
    _bulk_insert(conn, "hrm_pay_lines", ("run_id", "employee_id", "code", "label_ar", "label_en", "category",
                                         "amount", "rule_id", "param_refs", "status", "blocked_by", "counts_to_net",
                                         "trace_json", "gl_account", "taxable"), lines)
    # the employer SI share is not in net but is a real cost: its rule governs the lock too
    used = R.used_keys(r[8] for r in lines if r[11] or r[2] == gl_export.EMPLOYER_SI_CODE)
    tot = {key: (str(k.money(v)) if isinstance(v, Decimal) else v) for key, v in tot.items()}
    tot["blocked_rules"] = R.blocked_used(snap, used) if lines else []
    tot["used_rules"] = sorted(used) if lines else []
    tot["pending_rules"] = sorted(key for key in used if (rules.get(key) or {}).get("pending")) if lines else []
    tot["critical"] = sum(1 for i in issues if i["severity"] == "Critical")
    tot["inputs_fp"] = fp
    conn.execute("UPDATE hrm_pay_runs SET version=?, rules_json=?, totals_json=?, issues_json=?, calculated_at=?, "
                 "sha256=NULL WHERE id=?",
                 (version, json.dumps(snap, default=str), json.dumps(tot), json.dumps(issues), utcnow(), run_id))
    return None


def _people_fp(conn, first, last, ben, exits):
    """The salaries, the joiners / leavers (open exits too) and the benefit shares a month is paid on: a
    raise or an exit recorded after the calculation must force a recalculation too."""
    rows = [[e, [[r["component"], r["amount"], r["valid_from"], r["valid_to"]] for r in v]]
            for e, v in sorted(k.salary_rows(conn, first, last).items())]
    ev = [[e["employee_id"], kind, e["effective_date"]] for kind in ("hired", "exited")
          for e in k.events(conn, kind=kind, date_to=last)]
    return [rows, sorted(ev), sorted(exits.items()), sorted((e, v) for e, v in ben.items())]


def _fp(batch, adjs, due, pen, people=None):
    """Fingerprint of the approved inputs a calculation used (batches, adjustments, advances due,
    penalty days, salaries, joiners and leavers). Anything approved, voided or disbursed afterwards
    changes it, and the run must be recalculated before it can go up or lock."""
    blob = json.dumps([batch, adjs, due, pen, people], sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def inputs_fp(conn, period):
    return _fp(pin.approved_inputs(conn, period), ledgers.approved_adjustments(conn, period),
               advances.due_for_period(conn, period), ledgers.penalty_days_for(conn, period, add_months(period, -1)),
               _people_fp(conn, *bounds(period), _benefits(conn, period), _open_exits(conn)))


def _prev_nets(conn, period):
    r = conn.execute("SELECT id FROM hrm_pay_runs WHERE period=? AND status IN ('locked','disbursed','paid') "
                     "ORDER BY id DESC LIMIT 1", (add_months(period, -1),)).fetchone()
    if not r:
        return {}
    return {x["employee_id"]: Decimal(x["net"]) for x in conn.execute(
        "SELECT employee_id, net FROM hrm_pay_run_emps WHERE run_id=?", (r["id"],)).fetchall()}


# ---- SHA-256 -------------------------------------------------------------------------
def run_sha(conn, run_id):
    """Canonical hash of what a run pays: period, version, the rule versions it used,
    every line and every employee's gross / deductions / net. Rows are sorted, so
    storage order never changes the hash."""
    run = conn.execute("SELECT period, version, rules_json FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    # two plain reads, no join: just after a calculation Postgres has no statistics and joins row by row (30 s)
    rows = conn.execute("SELECT employee_id, employee_code, gross, deductions, net FROM hrm_pay_run_emps "
                        "WHERE run_id=?", (run_id,)).fetchall()
    emps = sorted((r["employee_code"], r["gross"], r["deductions"], r["net"]) for r in rows)
    codes = {r["employee_id"]: r["employee_code"] for r in rows}
    lines = sorted((codes[r["employee_id"]], r["code"], r["category"], r["amount"], r["counts_to_net"],
                    r["status"] or "", r["blocked_by"] or "") for r in conn.execute(
        "SELECT employee_id, code, category, amount, counts_to_net, status, blocked_by FROM hrm_pay_lines "
        "WHERE run_id=?", (run_id,)).fetchall() if r["employee_id"] in codes)
    rules = {key: [v.get("version"), v.get("status"), v.get("value")]
             for key, v in json.loads(run["rules_json"] or "{}").items()}
    blob = json.dumps({"period": run["period"], "version": run["version"], "rules": rules, "lines": lines,
                       "employees": emps},
                      sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---- lock ---------------------------------------------------------------------------------
def lock_check(conn, run):
    """[] when the run may be locked, else the reasons (i18n-able codes)."""
    out = []
    if run["status"] != "approved":
        out.append("not_approved")
    tot = json.loads(run["totals_json"] or "{}")
    if tot.get("critical"):
        out.append("critical_issues")
    snap = json.loads(run["rules_json"] or "{}")
    # a used version blocked since the calculation counts too (status read live, by key + version)
    blocked = set(tot.get("blocked_rules") or [])
    live = {(r["rule_key"], r["version"]) for r in conn.execute(
        "SELECT rule_key, version FROM hrm_pay_rules WHERE status='blocked'").fetchall()}
    blocked |= {key for key in tot.get("used_rules") or [] if (key, (snap.get(key) or {}).get("version")) in live}
    if blocked:
        out.append("blocked_rules")
    if tot.get("inputs_fp") != inputs_fp(conn, run["period"]):
        out.append("inputs_changed")
    if ledgers.waiting(conn, run["period"]):
        out.append("pending_items")
    if _earlier_open(conn, run["period"]):
        out.append("previous_open")
    return out


def lock(run_id, user):
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        why = lock_check(conn, run)
        if why:
            return why[0]
        sha = run_sha(conn, run_id)
        now = utcnow()
        if not (conn.execute("UPDATE hrm_pay_runs SET status='locked', sha256=?, locked_by=?, locked_at=? "
                             "WHERE id=? AND status='approved'", (sha, user["username"], now, run_id)).rowcount or 0):
            conn.rollback()
            return "not_approved"
        conn.execute("UPDATE hrm_pay_periods SET status='locked', locked_at=? WHERE period=?", (now, run["period"]))
        # the inputs fingerprint just matched, so the approved items are the ones the run used
        conn.execute("UPDATE hrm_pay_adjustments SET status='applied', run_id=? WHERE target_period=? AND "
                     "status='approved' AND employee_id IN (SELECT employee_id FROM hrm_pay_run_emps WHERE run_id=?)",
                     (run_id, run["period"], run_id))
        outputs.freeze_destinations(conn, run_id)
        loans, owed = {}, []
        for e in conn.execute("SELECT employee_id, inputs_json FROM hrm_pay_run_emps WHERE run_id=?",
                              (run_id,)).fetchall():
            meta = json.loads(e["inputs_json"] or "{}")
            loans[e["employee_id"]] = meta.get("advances") or []
            owed += [(e["employee_id"], o) for o in meta.get("owed") or []]
        rows = conn.execute("SELECT employee_id, code, amount, trace_json FROM hrm_pay_lines WHERE run_id=? "
                            "AND code IN ('LOAN','PENALTY') AND counts_to_net=1", (run_id,)).fetchall()
        advances.apply_repayments(conn, run["period"], [(Decimal(r["amount"]), loans.get(r["employee_id"], []))
                                                        for r in rows if r["code"] == "LOAN"], run_id, user["username"])
        ledgers.post_penalties(conn, run["period"], [(r["employee_id"], json.loads(r["trace_json"]))
                                                     for r in rows if r["code"] == "PENALTY"], run_id, user["username"])
        if owed:     # what the pay did not cover waits, undecided, in the next month
            nxt = ledgers.next_open_month(conn, run["period"])
            _bulk_insert(conn, "hrm_pay_adjustments",
                         ("employee_id", "target_period", "origin_period", "code", "label", "category", "amount",
                          "reason", "evidence", "status", "maker", "created_at"),
                         [(eid, nxt, run["period"], o["code"], f"{o['label_ar']} {run['period']}"[:120], "DEDUCTION",
                           o["amount"], f"not covered by the pay of {run['period']}", f"run {run_id}", "pending",
                           "system", now) for eid, o in owed])
            bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:owed:{run_id}", "Payroll adjustment to check",
                         f"Adjustment for {nxt} waiting for a checker", "/hr/payroll/adjustments")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_lock", f"run {run_id} sha256 {sha}")
    return None


def cancel(run_id, user):
    """A draft run, or an approved one that can no longer be locked (a rule it used was
    blocked afterwards), is withdrawn; a new run may then be created for the period."""
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        if run["status"] not in ("draft", "approved"):
            return "not_draft"
        now = utcnow()
        conn.execute("UPDATE hrm_pay_runs SET status='cancelled' WHERE id=?", (run_id,))
        if run["wf_instance_id"]:
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'",
                         (run["wf_instance_id"],))
            conn.execute("UPDATE hrm_wf_instances SET status='cancelled', outcome='cancelled', current_step='end', "
                         "closed_at=?, updated_at=? WHERE id=?", (now, now, run["wf_instance_id"]))
            wf._log(conn, run["wf_instance_id"], "end:cancelled", user["username"], None, "end", "run cancelled")
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_cancel", f"run {run_id}")
    return None


def set_budget(period, amount, user):
    """The month's payroll budget (compared with gross + employer cost at finance_budget).
    Frozen once the run reaches the Finance step; the setter is recorded, and the
    Finance approver may not be the person who set it."""
    conn = get_db()
    try:
        try:
            v = k.money(str(amount).strip())
        except Exception:
            return "bad_amount"
        if v < 0:
            return "bad_amount"
        p = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
        if not p:
            return "no_period"
        if p["status"] != "open":
            return "period_locked"
        for r in conn.execute("SELECT * FROM hrm_pay_runs WHERE period=? AND status IN ('in_approval','approved')",
                              (period,)).fetchall():
            t = open_task(conn, dict(r))
            if r["status"] == "approved" or (t and t["step_key"] not in ("calculate", "payroll_manager",
                                                                          "hr_manager")):
                return "budget_frozen"
        conn.execute("UPDATE hrm_pay_periods SET budget_amount=?, budget_set_by=?, budget_set_at=? WHERE period=?",
                     (str(v), user["username"], utcnow(), period))
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_budget", f"{period} budget {v}")
    return None


def budget_basis(tot):
    """What the budget is compared with: the cost to the company (gross + employer SI)."""
    return Decimal(tot.get("gross") or "0") + Decimal(tot.get("employer_cost") or "0")


# ---- workflow wiring (P2.3) ---------------------------------------------------------------
def _p23_hook(conn, inst, task, decision, user):
    """Called by workflow.act inside its transaction (no commit here)."""
    run = conn.execute("SELECT * FROM hrm_pay_runs WHERE wf_instance_id=?", (inst["id"],)).fetchone()
    if not run:
        return None
    # the generic HR inbox acts here too: a user limited to some pay groups never decides a whole run
    if not scope_j.allowed_all(conn, user, "SELECT employee_id FROM hrm_pay_run_emps WHERE run_id=?", (run["id"],)):
        return "hrm.pay.err.scope_run"
    step, now = task["step_key"], utcnow()
    tot = json.loads(run["totals_json"] or "{}")
    err = sign_task(conn, task, decision, user, f"run:{run['id']}:v{run['version']}:{tot.get('net')}")
    if err:
        return err
    if decision == "reject":                       # every P2.3 reject goes back to calculate
        conn.execute("UPDATE hrm_pay_runs SET status='draft' WHERE id=?", (run["id"],))
        return None
    if step == "calculate":
        if not run["calculated_at"] or run["status"] != "draft":
            return "hrm.pay.err.not_calculated"
        if tot.get("critical"):                    # never send up a run that could not be locked
            return "hrm.pay.err.critical_issues"
        if tot.get("blocked_rules"):
            return "hrm.pay.err.blocked_rules"
        if tot.get("inputs_fp") != inputs_fp(conn, run["period"]):
            return "hrm.pay.err.inputs_changed"
        if ledgers.waiting(conn, run["period"]):
            return "hrm.pay.err.pending_items"
        b = conn.execute("SELECT budget_amount FROM hrm_pay_periods WHERE period=?", (run["period"],)).fetchone()
        if not b or b["budget_amount"] in (None, ""):      # not found out three signatures later
            return "hrm.pay.err.no_budget"
        conn.execute("UPDATE hrm_pay_runs SET status='in_approval' WHERE id=?", (run["id"],))
    elif step == "finance_budget":                 # budget check: a budget is set and the run fits it
        b = conn.execute("SELECT budget_amount, budget_set_by FROM hrm_pay_periods WHERE period=?",
                         (run["period"],)).fetchone()
        if not b or b["budget_amount"] in (None, ""):
            return "hrm.pay.err.no_budget"
        if b["budget_set_by"] and b["budget_set_by"] == user.get("username"):
            return "hrm.pay.err.self_budget"       # the checker never certifies their own budget
        if budget_basis(tot) > Decimal(b["budget_amount"]):
            return "hrm.pay.err.over_budget"
    elif step == "fm_ceo":
        conn.execute("UPDATE hrm_pay_runs SET status='approved' WHERE id=?", (run["id"],))
        bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:lock:{run['id']}:v{run['version']}",
                     "Payroll run to lock", f"Payroll {run['period']} approved - lock it before disbursement",
                     f"/hr/payroll/runs/{run['id']}")
    elif step == "disburse":
        if run["status"] != "locked":
            return "hrm.pay.err.not_locked"
        if conn.execute("SELECT 1 AS x FROM hrm_pay_run_emps WHERE run_id=? AND pay_channel IS NULL",
                        (run["id"],)).fetchone():
            outputs.freeze_destinations(conn, run["id"])      # locked before the copy existed
        pf = outputs.payment(conn, dict(run))
        why = disburse_check(conn, run, pf)
        if why:
            return f"hrm.pay.err.{why}"
        outputs.stamp_paid(conn, run["id"], now, pf["held_ids"])
        conn.execute("UPDATE hrm_pay_runs SET status='disbursed', disbursed_by=?, disbursed_at=? WHERE id=?",
                     (user["username"], now, run["id"]))
    elif step == "payslips":
        if run["status"] != "disbursed":
            return "hrm.pay.err.not_disbursed"
        if run_sha(conn, run["id"]) != run["sha256"]:
            return "hrm.pay.err.sha_mismatch"
        _issue_payslips(conn, run, user)
        conn.execute("UPDATE hrm_pay_runs SET status='paid', paid_at=? WHERE id=?", (now, run["id"]))
        conn.execute("UPDATE hrm_pay_periods SET status='paid' WHERE period=?", (run["period"],))
    return None


wf.PRE_HOOKS["p23_payroll"] = _p23_hook


def disburse_check(conn, run, pf=None):
    """None when money may leave: the locked lines still match the SHA-256, the payment file
    reconciles to net pay and at least somebody can be paid (the others stay held, listed)."""
    if not run["sha256"] or run_sha(conn, run["id"]) != run["sha256"]:
        return "sha_mismatch"
    pf = pf or outputs.payment(conn, dict(run))
    if not pf["reconciled"]:
        return "not_reconciled"
    if pf["blocked_total"] > 0 and not pf["count"] and not pf["cash_count"]:
        return "held_payments"
    return None


HELD_ROLES = ("finance_payroll", "super_admin")          # the role of the 'disburse' step


def release_held(run_id, user):
    """Finance pays the held amounts whose payment details were recorded since: they get their own
    payment stamp (one bank file per stamp), never the releaser's own. (count, None) or (None, error)."""
    if user.get("role") not in HELD_ROLES:
        return None, "not_assignee"
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return None, "not_found"
        if run["status"] not in ("disbursed", "paid"):
            return None, "not_disbursed"
        if run_sha(conn, run_id) != run["sha256"]:
            return None, "sha_mismatch"
        me = {r["id"] for r in conn.execute("SELECT id FROM prob_employees WHERE user_id=?", (user["id"],)).fetchall()}
        info = outputs.employees_info(conn, dict(run))
        ids = {i["emp_id"] for i in info.values() if i.get("ready")} - me
        back = outputs.returns(conn, run_id)
        # who recorded a payment as returned never sends it again: two people for a second payment
        mine = {r["employee_id"] for r in back if not r["repaid_at"] and r["created_by"] == user["username"]}
        if ids and not ids - mine:
            return None, "returned_same"
        ids = sorted(ids - mine)
        if not ids:
            return None, "held_none_ready"
        now = utcnow()
        used = max(i["paid_at"] or "" for i in [*info.values(), *back])
        if now <= used:      # the stamp names and numbers the payment file: always a new one, after the others
            now = (datetime.fromisoformat(used) + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
        outputs.freeze_destinations(conn, run_id, ids)
        n = 0
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            n += conn.execute(f"UPDATE hrm_pay_run_emps SET paid_at=? WHERE run_id=? AND paid_at IS NULL AND employee_id "
                              f"IN ({','.join('?' * len(part))})", [now, run_id] + part).rowcount or 0
        if n != len(ids):                              # someone released them in the same moment
            conn.rollback()
            return None, "held_none_ready"
        for r in back:
            if not r["repaid_at"] and r["employee_id"] in ids:
                conn.execute("UPDATE hrm_pay_returns SET repaid_at=?, repaid_by=? WHERE id=? AND repaid_at IS NULL",
                             (now, user["username"], r["id"]))
        users = {r["id"]: r["username"] for r in conn.execute(
            "SELECT p.id, u.username FROM prob_employees p JOIN users u ON u.id=p.user_id WHERE u.is_active=1 AND "
            "u.hrm_link_verified=1 AND p.id IN (SELECT employee_id FROM hrm_pay_run_emps WHERE run_id=? AND paid_at=?)",
            (run_id, now)).fetchall()}
        _bulk_insert(conn, "notifications", ("severity", "module", "title", "message", "target_user", "link", "ext_key",
                                             "created_at"),
                     [("info", "hrm", "Pay sent", f"Your pay for {run['period']} was sent", u, "/hr/me/payslips",
                       f"hrm:pay:sent:{run_id}:{i}:{now}", now) for i, u in users.items()])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_pay_held_release", f"run {run_id}: {n} held payment(s) released at {now}")
    return n, None


def mark_returned(run_id, emp_id, reference, user):
    """A payment came back (refused by the bank, cash not collected): the net is owed again and held, never
    a new pay — nothing is calculated or taxed a second time. Another person of Finance releases it
    (release_held) with a new payment reference. None or an error."""
    if user.get("role") not in HELD_ROLES:
        return "not_assignee"
    ref = " ".join(str(reference or "").split())[:80]
    if len(ref) < 3:
        return "return_ref"
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        if run["status"] not in ("disbursed", "paid"):
            return "not_disbursed"
        if run_sha(conn, run_id) != run["sha256"]:
            return "sha_mismatch"
        x = conn.execute("SELECT * FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?", (run_id, emp_id)).fetchone()
        if not x:
            return "not_found"
        if conn.execute("SELECT 1 AS x FROM prob_employees WHERE id=? AND user_id=?", (emp_id, user["id"])).fetchone():
            return "returned_own"
        if not x["paid_at"] or Decimal(x["net"]) <= 0:
            return "not_paid_yet"
        now = utcnow()
        # the stamp is the lock: two people who press together, or an old page, mark it once
        if not (conn.execute("UPDATE hrm_pay_run_emps SET paid_at=NULL WHERE run_id=? AND employee_id=? AND paid_at=?",
                             (run_id, emp_id, x["paid_at"])).rowcount or 0):
            conn.rollback()
            return "not_paid_yet"
        conn.execute("INSERT INTO hrm_pay_returns (run_id, employee_id, amount, paid_at, pay_channel, pay_bank_code, "
                     "pay_account_enc, pay_nid_enc, reference, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (run_id, emp_id, x["net"], x["paid_at"], x["pay_channel"], x["pay_bank_code"], x["pay_account_enc"],
                      x["pay_nid_enc"], ref, user["username"], now))
        bell.to_users(conn, [bell.user_of_employee(conn, emp_id)], f"hrm:pay:back:{run_id}:{emp_id}:{x['paid_at']}",
                      "Your pay came back", f"Your pay for {run['period']} did not arrive - check your bank details with HR",
                      "/hr/me/payslips")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_pay_returned", f"run {run_id} employee {x['employee_code']}: payment of {x['paid_at']} came back, "
                                     f"reference {ref}: paid -> held")
    return None


def _issue_payslips(conn, run, user):
    """One payslip per employee, archived: the slip keeps a frozen copy of what it prints
    (name, code, lines, totals), so a later edit to the employee file never changes it."""
    now = utcnow()
    rid = run["id"]
    # a handful of set queries up front, not 4-5 round trips per employee (PG over the network)
    lines = {}
    for l in conn.execute("SELECT employee_id, code, label_ar, label_en, category, amount FROM hrm_pay_lines "
                          "WHERE run_id=? AND counts_to_net=1 ORDER BY id", (rid,)).fetchall():
        lines.setdefault(l["employee_id"], []).append([l["code"], l["label_ar"], l["label_en"], l["category"],
                                                       l["amount"]])
    users = {r["id"]: r["username"] for r in conn.execute(
        "SELECT p.id, u.username FROM prob_employees p JOIN users u ON u.id=p.user_id "
        "JOIN hrm_pay_run_emps x ON x.employee_id=p.id WHERE x.run_id=? AND u.is_active=1 "
        "AND u.hrm_link_verified=1", (rid,)).fetchall()}
    belled = {r["ext_key"] for r in conn.execute("SELECT ext_key FROM notifications WHERE ext_key LIKE ?",
                                                 (f"hrm:payslip:{rid}:%",)).fetchall()}
    slips, bells = [], []
    for e in conn.execute("SELECT x.employee_id, x.employee_code, x.gross, x.deductions, x.net, x.paid_at, x.pay_channel, "
                          "p.employee_name FROM hrm_pay_run_emps x JOIN prob_employees p ON p.id=x.employee_id WHERE x.run_id=?",
                          (rid,)).fetchall():
        ref = hashlib.sha256(f"{run['sha256']}:{e['employee_id']}:{e['net']}".encode()).hexdigest()[:16].upper()
        snap = {"employee_code": e["employee_code"], "employee_name": e["employee_name"],
                "run_id": rid, "run_version": run["version"], "sha256": run["sha256"],
                "gross": e["gross"], "deductions": e["deductions"], "net": e["net"],
                "lines": lines.get(e["employee_id"], [])}
        slips.append((rid, e["employee_id"], run["period"], e["net"], ref, user["username"], now,
                      json.dumps(snap, ensure_ascii=False)))
        key = f"hrm:payslip:{rid}:{e['employee_id']}"
        if e["employee_id"] in users and key not in belled:
            held = not e["paid_at"] and e["pay_channel"] is not None and Decimal(e["net"]) > 0
            bells.append(("info", "hrm", "Payslip ready", f"Your payslip for {run['period']} is ready" + (
                          " - your pay is held until your payment details are on file, please see HR" if held else ""),
                          users[e["employee_id"]], "/hr/me/payslips", key, now))
    _bulk_insert(conn, "hrm_payslips", ("run_id", "employee_id", "period", "net", "verify_ref", "issued_by",
                                        "issued_at", "snapshot_json"), slips, "ON CONFLICT DO NOTHING")
    _bulk_insert(conn, "notifications", ("severity", "module", "title", "message", "target_user", "link", "ext_key",
                                         "created_at"), bells)


# ---- reads ------------------------------------------------------------------------------------
def get_run(conn, run_id):
    r = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["totals"] = json.loads(r["totals_json"] or "{}")
    r["issues"] = json.loads(r["issues_json"] or "[]")
    r["rules"] = json.loads(r["rules_json"] or "{}")
    r["period_row"] = dict(conn.execute("SELECT * FROM hrm_pay_periods WHERE period=?", (r["period"],)).fetchone())
    r["sha_ok"] = (run_sha(conn, run_id) == r["sha256"]) if r["sha256"] else None
    return r


def run_employees(conn, run_id, q=None, limit=200, offset=0, scope=None):
    sql = ("SELECT x.*, p.employee_name FROM hrm_pay_run_emps x JOIN prob_employees p ON p.id = x.employee_id "
           "WHERE x.run_id=?")
    args = [run_id]
    if q:
        sql += " AND (LOWER(p.employee_name) LIKE ? OR LOWER(x.employee_code) LIKE ?)"
        args += [f"%{q.lower()}%"] * 2
    if scope and scope[0]:              # lane J: (' AND ...', args) from payroll.scope_j.sql
        sql, args = sql + scope[0], args + list(scope[1])
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY x.employee_code LIMIT ? OFFSET ?",
                                          args + [limit, offset]).fetchall()]
    for r in rows:
        r["issues"] = json.loads(r["issues_json"] or "[]")
        r["flag"] = False
        if r["prev_net"] and Decimal(r["prev_net"]) != 0 and r["variance"] is not None:
            r["flag"] = abs(Decimal(r["variance"]) / Decimal(r["prev_net"]) * 100) > VARIANCE_FLAG_PCT
    return rows


def employee_lines(conn, run_id, emp_id):
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_lines WHERE run_id=? AND employee_id=? "
                                          "ORDER BY id", (run_id, emp_id)).fetchall()]
    for r in rows:
        r["trace"] = json.loads(r["trace_json"] or "{}")
    return rows


def open_task(conn, run):
    if not run.get("wf_instance_id"):
        return None
    t = conn.execute("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open' ORDER BY id LIMIT 1",
                     (run["wf_instance_id"],)).fetchone()
    return dict(t) if t else None


def work_items(user):
    """/my-work: payroll items that wait on this user (counts + links)."""
    from app.security import user_has_permission
    out = []
    if not user_has_permission(user, ("hrm_payroll_view", "hrm_payroll_approve", "hrm_payroll_manage")):
        return out
    conn = get_db()
    try:
        if user_has_permission(user, "hrm_payroll_approve"):
            for key, en, sql, url in (
                    ("hrm.pay.mw.batches", "Input batches to check",
                     "SELECT COUNT(*) AS n FROM hrm_pay_batches WHERE status='staged' AND created_by!=?",
                     "/hr/payroll/inputs"),
                    ("hrm.pay.mw.adjustments", "Adjustments to check",
                     "SELECT COUNT(*) AS n FROM hrm_pay_adjustments WHERE status='pending' AND maker!=?",
                     "/hr/payroll/adjustments"),
                    ("hrm.pay.mw.penalties", "Manual penalties to check",
                     "SELECT COUNT(*) AS n FROM hrm_penalty_ledger WHERE kind='manual' AND status='pending' "
                     "AND maker!=?", "/hr/payroll/penalties"),
                    ("hrm.pay.mw.rules", "Rule versions to activate",
                     "SELECT COUNT(*) AS n FROM hrm_pay_rules WHERE status='blocked' AND decided_at IS NULL "
                     "AND created_by NOT IN ('system', ?)", "/hr/payroll/rules")):
                n = conn.execute(sql, (user["username"],)).fetchone()["n"]
                if n:
                    out.append({"key": key, "en": en, "n": n, "url": url})
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_pay_runs WHERE status='approved'").fetchone()["n"]
        if n and user_has_permission(user, "hrm_payroll_approve"):
            out.append({"key": "hrm.pay.mw.lock", "en": "Approved runs to lock", "n": n, "url": "/hr/payroll"})
        if user.get("role") in HELD_ROLES:
            h = conn.execute("SELECT COUNT(*) AS n, MIN(r.id) AS rid FROM hrm_pay_run_emps x JOIN hrm_pay_runs r ON r.id=x.run_id "
                             "WHERE r.status IN ('disbursed','paid') AND x.paid_at IS NULL AND x.pay_channel IS NOT NULL "
                             "AND x.net<>'0.00'").fetchone()
            if h["n"]:
                out.append({"key": "hrm.pay.mw.held", "en": "Salaries held without payment details", "n": h["n"],
                            "url": f"/hr/payroll/runs/{h['rid']}/bank"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out


def _audit(user, action, detail):
    try:
        log_audit(user.get("username"), action, detail)
    except Exception:
        pass

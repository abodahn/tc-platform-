"""Final settlement for an exit (P2.5) — the worksheet app/hrm/exit/services.settlement shows.

final_settlement(conn, employee_id, last_working_day, kind, notice_short_days, leave_days)
  -> {"lines": [...], "complete": bool, "total": str | None, "currency": "EGP", "rules": {...}}

Lines (amounts are Decimal TEXT, 2 dp, half-up; a deduction is negative):
  leave_encashment  leave balance days (hrm_leave_ledger) x day rate
  eos_gratuity      years of service x months per year (progressive bands) x monthly base
  notice_deduction  days of notice short (resignation only) x day rate
  notice_pay        termination only: days of notice the company owes and did not give x day rate
  overpaid_after_lwd - what locked payroll runs paid for days after the last working day (a run
                      calculated while the exit was still open pays the whole month); 0 = no line
  other             what Finance typed on the settlement step (hrm_exit_lines), signed, with a reason
  advances          - outstanding advance / loan balance (hrm_advance_ledger) less the installment the
                      exit month's payroll run still deducts — a fact, no rule; posted at exit completion
  final_salary      the last month's pay runs in the normal payroll: shown, never summed here

Every formula value is an hrm_settings rule with an effective date, under p25_rules_status:
  p25_rate_base      'basic' | 'gross'   — what the day rate / monthly base is built from
  p25_daily_divisor  e.g. 30 or 26       — monthly base / divisor = day rate
  p25_eos_bands_<kind> 'from_years:months_per_year;...' e.g. '0:0.5;5:1' ('0:0' = no gratuity), one per
                     exit kind (resignation / termination / end_of_contract / retirement / death): a kind with
                     no bands typed is BLOCKED — one kind's scale is never applied to another
Nothing is invented: a line whose rule is not confirmed (or not yet in force on the last
working day, or empty) has amount None and a 'blocked' code, and complete=False. The exit
workflow refuses the HR Manager's approval and the final payment while complete is False.
"""
import json
from datetime import date
from decimal import Decimal, InvalidOperation

from app.hrm import contracts as k
from app.hrm import workflow as wf

ZERO = Decimal("0")
B_RULE = "hrm.exit.set.b_rule"            # rule not confirmed / not in force
B_VALUE = "hrm.exit.set.b_value"          # confirmed but the value is missing or invalid
B_SALARY = "hrm.exit.set.b_salary"        # no salary on file on the last working day


def parse_bands(text):
    """'0:0.5;5:1' -> [(Decimal 0, Decimal 0.5), (5, 1)] sorted; None when empty / invalid."""
    out = []
    for part in (text or "").replace(",", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        try:
            a, b = part.split(":")
            a, b = Decimal(a.strip()), Decimal(b.strip())
        except (ValueError, InvalidOperation):
            return None
        if a < 0 or b < 0:
            return None
        out.append((a, b))
    out.sort()
    if not out or out[0][0] != 0 or len({a for a, _ in out}) != len(out):
        return None
    return out


def gratuity_months(years, bands):
    """Progressive: each band's months_per_year applies to the years inside that band."""
    total = ZERO
    for i, (start, per) in enumerate(bands):
        end = bands[i + 1][0] if i + 1 < len(bands) else None
        if years <= start:
            break
        span = (min(years, end) if end is not None else years) - start
        total += span * per
    return total


EOS_KINDS = ("resignation", "termination", "end_of_contract", "retirement", "death")


def rules(on_date, kind=None):
    st = wf._settings()
    bands_text = (st.get(f"p25_eos_bands_{kind}") or "") if kind in EOS_KINDS else ""
    eff = st.get("p25_notice_effective_from") or ""
    in_force = st.get("p25_rules_status") == "confirmed" and (not eff or eff <= on_date)
    try:
        div = Decimal(str(st.get("p25_daily_divisor") or "").strip())
        div = div if div > 0 else None
    except InvalidOperation:
        div = None
    base = st.get("p25_rate_base") if st.get("p25_rate_base") in ("basic", "gross") else None
    return {"in_force": in_force, "status": st.get("p25_rules_status") or "blocked", "effective_from": eff,
            "divisor": div, "rate_base": base, "bands": parse_bands(bands_text), "bands_text": bands_text}


def _monthly_base(conn, emp_id, on, which):
    sal = k.salary_on(conn, emp_id, on)
    if not sal:
        return None
    if which == "basic":
        return sal["basic"]["amount"] if "basic" in sal else None
    # the insurance wage is the base social insurance is computed on, never money paid
    return sum((v["amount"] for c, v in sal.items() if c != "insurance_wage"), ZERO)


def _years(conn, emp_id, lwd):
    r = conn.execute("SELECT hire_date, joining_date FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    start = (r and (r["hire_date"] or r["joining_date"]) or "")[:10]
    try:
        d0 = date.fromisoformat(start)
    except ValueError:
        return None
    days = (date.fromisoformat(lwd) - d0).days + 1
    return (Decimal(max(days, 0)) / Decimal("365.25")).quantize(Decimal("0.0001"))


def payable_leave_days(conn, emp_id, lwd):
    """Annual days to pay out on the last working day: the ledger balance less the part of the
    exit year's accrual not yet earned. accrual_run posts the whole year on 1 January, so the
    year's accrual is pro-rated to the days worked in the year, up to the last day (inclusive).
    In the year of hire the days before the hire date were never worked either: a full-year grant
    earns hire..LWD of the year; one the 'pro-rate the first year' option already cut to
    hire..31 Dec earns hire..LWD of that same span."""
    d = date.fromisoformat(str(lwd)[:10])
    acc = sum((Decimal(r["days"]) for r in conn.execute(
        "SELECT days FROM hrm_leave_ledger WHERE employee_id=? AND leave_type='annual' AND year=? "
        "AND entry_kind='accrual' AND entry_date<=?", (emp_id, d.year, d.isoformat())).fetchall()), ZERO)
    start, end = date(d.year, 1, 1), date(d.year, 12, 31)
    span = (end - start).days + 1
    e = conn.execute("SELECT hire_date, joining_date, birth_date, contract_type FROM prob_employees WHERE id=?",
                     (emp_id,)).fetchone()
    from app.hrm.time import ledger, options
    hire = ledger._hire(dict(e)) if e else None
    if hire and hire.year == d.year and hire > start:
        rules_ = [dict(r) for r in conn.execute("SELECT * FROM hrm_leave_rules WHERE leave_type='annual'").fetchall()]
        opts = dict(options.active(conn), **{"time.opt.leave_prorate": ""})
        full, _r = ledger.entitlement(rules_, dict(e), d.year, opts, end)
        if full is not None and acc < full:
            span = (end - hire).days + 1
        start = hire
    worked = max((d - start).days + 1, 0)
    unearned = acc * Decimal(span - worked) / Decimal(span)
    return k.days(k.leave_balance(conn, emp_id, "annual", d.isoformat()) - unearned)


def _unpaid_leave_days(conn, emp_id, a, b):
    """Approved unpaid-leave days inside a..b, counted as the month totals count them."""
    from app.hrm.time import engine as TE
    wk, hol = TE.calendar(conn)
    total = ZERO
    for r in conn.execute("SELECT l.from_date, l.to_date, l.days, t.count_basis FROM ppl_leave l JOIN hrm_leave_types t "
                          "ON t.code=l.leave_type WHERE l.employee_id=? AND l.status='approved' AND l.leave_type<>'sick' "
                          "AND COALESCE(t.is_paid,0)=0 AND l.from_date<=? AND l.to_date>=?",
                          (emp_id, b.isoformat(), a.isoformat())).fetchall():
        x, y = max(TE.as_date(r["from_date"]), a), min(TE.as_date(r["to_date"]), b)
        n = Decimal(TE._working_days(x, y, wk, hol) if r["count_basis"] == "working" else (y - x).days + 1)
        total += min(n, Decimal(1)) / 2 if r["days"] is not None and float(r["days"]) < 1 else n
    return total


def overpaid_after_lwd(conn, emp_id, lwd):
    """What locked runs paid for days after the last working day, because the exit was still open
    (or not yet opened) when they were calculated. 0 when the run already stopped the pay there.
    Each run is priced with its own stored rules, the way it would have priced a known leaver;
    never more than what the run really gave him (net + the loan it repaid).
    shortcut: gross of tax and social insurance; recompute the month if Finance wants them netted."""
    from app.hrm.payroll import rules as PR
    from app.hrm.payroll_engine import params, rates
    from app.hrm.time import engine as TE
    from app.hrm.time.constants import EXC_COUNTED
    d = date.fromisoformat(str(lwd)[:10])
    total, seen = ZERO, set()
    for run in conn.execute("SELECT r.id, r.period, r.rules_json, e.net, e.inputs_json FROM hrm_pay_runs r "
                            "JOIN hrm_pay_run_emps e ON e.run_id=r.id WHERE e.employee_id=? AND r.period>=? "
                            "AND r.status IN ('locked','disbursed','paid') ORDER BY r.id DESC",
                            (emp_id, d.isoformat()[:7])).fetchall():
        if run["period"] in seen:
            continue
        seen.add(run["period"])
        first, last = TE.period_range(run["period"])
        snap = json.loads(run["rules_json"] or "{}")
        lines = {r["code"]: (Decimal(r["amount"] or "0"), json.loads(r["trace_json"] or "{}")) for r in conn.execute(
            "SELECT code, amount, trace_json FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND counts_to_net=1",
            (run["id"], emp_id)).fetchall()}
        stopped = Decimal(str(lines.get("PRORATION", (0, {}))[1].get("nonworking_days") or 0))
        docked = sum((Decimal(str(lines[c][1].get("days") or 0)) for c in ("ABSENCE", "UNPAID") if c in lines), ZERO)
        exit_month = first <= d
        kept = ZERO                             # days up to the last day the run already docked
        with params.overlay(PR.overlay_from_snapshot(snap), reset=True):
            dm = Decimal(str(params.value("P-DAYS-MONTH")))
            after = (dm - min(Decimal(d.day), dm) if d < last else ZERO) if exit_month else dm
            if exit_month and docked:
                marks = ",".join("?" * len(EXC_COUNTED))
                kept += Decimal(conn.execute(
                    "SELECT COUNT(*) AS n FROM hrm_att_exceptions WHERE employee_id=? AND kind='absence' AND work_date>=? "
                    f"AND work_date<=? AND status IN ({marks})",
                    (emp_id, first.isoformat(), d.isoformat(), *EXC_COUNTED)).fetchone()["n"])
                kept += _unpaid_leave_days(conn, emp_id, first, d)
            join = lines.get("PRORATION", (0, {}))[1].get("join_day")
            pre = Decimal(rates.pre_hire_nonworking_days(join)) if join else ZERO      # joined this same month
            n = after - (stopped - pre) - max(docked - kept, ZERO)
            if n <= 0:
                continue
            due = rates.proration_deduction(json.loads(run["inputs_json"] or "{}").get("basic") or "0", n)
        worked = dm - stopped - docked
        prorate = str((snap.get("P-ALW-PRORATE") or {}).get("value") or "0") not in ("0", "0.0")
        for code, (amt, _t) in lines.items():
            if code == "BASIC_MIN_ADJ" or (code.startswith("ADJ_ALW_") and (prorate or not exit_month)):
                due += amt * (min(n / worked, Decimal(1)) if worked > 0 else ZERO)
            # allowances the policy does not pro-rate are paid whole in the month of leaving
        got = Decimal(run["net"] or "0") + lines.get("LOAN", (ZERO, {}))[0]
        total += max(min(k.money(due), got), ZERO)
    return k.money(total)


def advance_recovery(conn, emp_id, lwd):
    """[(advance_id, amount)] the settlement recovers: each open advance's balance less the
    installment the exit month's payroll run still deducts (once that run is locked its repayment
    is in the ledger and nothing is due any more), so a debt is never recovered twice."""
    from app.hrm.payroll.advances import _closed_period, due_for_period, outstanding
    month = str(lwd)[:7]                    # a locked month deducts nothing more: all of it is recovered here
    due = {} if _closed_period(conn, month) else dict(
        (int(a), Decimal(str(m))) for a, m in due_for_period(conn, month).get(emp_id, {}).get("items", []))
    out = []
    for r in conn.execute("SELECT id FROM hrm_advances WHERE employee_id=? AND status IN ('approved','disbursed') "
                          "ORDER BY id", (emp_id,)).fetchall():
        amt = k.money(Decimal(outstanding(conn, r["id"])) - due.get(r["id"], ZERO))
        if amt > 0:
            out.append((r["id"], amt))
    return out


def final_settlement(conn, employee_id, last_working_day, kind, notice_short_days=None, leave_days=None, other=()):
    lwd = str(last_working_day)[:10]
    R = rules(lwd, kind)
    base = _monthly_base(conn, employee_id, lwd, R["rate_base"]) if R["rate_base"] else None
    leave = k.days(leave_days if leave_days is not None else payable_leave_days(conn, employee_id, lwd))

    def rate_block():
        if not R["in_force"]:
            return B_RULE
        if R["divisor"] is None or R["rate_base"] is None:
            return B_VALUE
        if base is None:
            return B_SALARY
        return None

    lines = []
    # leave encashment
    if leave <= 0:
        lines.append({"code": "leave_encashment", "days": str(leave), "amount": "0.00", "blocked": None})
    else:
        b = rate_block()
        lines.append({"code": "leave_encashment", "days": str(leave), "blocked": b,
                      "amount": None if b else str(k.money(leave * base / R["divisor"]))})
    # end-of-service gratuity
    yrs = _years(conn, employee_id, lwd)
    b = B_RULE if not R["in_force"] else (B_VALUE if R["bands"] is None or R["rate_base"] is None
                                          else (B_SALARY if base is None else (B_VALUE if yrs is None else None)))
    months = None if b else gratuity_months(yrs, R["bands"])
    lines.append({"code": "eos_gratuity", "days": None, "years": None if yrs is None else str(yrs.quantize(Decimal("0.01"))),
                  "months": None if months is None else str(months.quantize(Decimal("0.01"))), "blocked": b,
                  "amount": None if b else str(k.money(months * base))})
    # notice deduction (an employee resigning without serving the notice owes it)
    if kind != "resignation" or notice_short_days == 0:
        lines.append({"code": "notice_deduction", "days": "0", "amount": "0.00", "blocked": None})
    elif notice_short_days is None:
        lines.append({"code": "notice_deduction", "days": None, "amount": None, "blocked": B_RULE})
    else:
        b = rate_block()
        lines.append({"code": "notice_deduction", "days": str(notice_short_days), "blocked": b,
                      "amount": None if b else str(-k.money(Decimal(notice_short_days) * base / R["divisor"]))})
    if kind == "termination":           # the other side: notice the company owed and did not give
        b = B_RULE if not R["in_force"] else B_VALUE if notice_short_days is None else \
            rate_block() if notice_short_days else None
        lines.append({"code": "notice_pay", "days": None if notice_short_days is None else str(notice_short_days),
                      "blocked": b, "amount": None if b else "0.00" if not notice_short_days else
                      str(k.money(Decimal(notice_short_days) * base / R["divisor"]))})
    over = overpaid_after_lwd(conn, employee_id, lwd)
    if over:
        lines.append({"code": "overpaid_after_lwd", "days": None, "amount": str(-over), "blocked": None})
    rec = advance_recovery(conn, employee_id, lwd)
    adv = sum((a for _i, a in rec), ZERO)
    # the items are what completion posts to the advances, so the books match the approved amount
    lines.append({"code": "advances", "days": None, "amount": str(-adv) if adv else "0.00", "blocked": None,
                  "items": [[i, str(a)] for i, a in rec]})
    lines += [{"code": "other", "days": None, "label": o["label"], "reason": o["reason"], "blocked": None,
               "amount": str(k.money(o["amount"]))} for o in other]
    lines.append({"code": "final_salary", "days": None, "amount": None, "blocked": None, "note": "hrm.exit.set.in_payroll"})
    blocked = [l for l in lines if l["blocked"]]
    total = None if blocked else str(k.money(sum((Decimal(l["amount"]) for l in lines if l["amount"] is not None), ZERO)))
    return {"lines": lines, "complete": not blocked, "total": total, "currency": "EGP",
            "rules": {"status": R["status"], "in_force": R["in_force"], "effective_from": R["effective_from"],
                      "divisor": None if R["divisor"] is None else str(R["divisor"]), "rate_base": R["rate_base"],
                      "bands": R["bands_text"]}}


def _selfcheck():
    b = parse_bands("0:0.5;5:1")
    assert gratuity_months(Decimal("3"), b) == Decimal("1.5")
    assert gratuity_months(Decimal("7"), b) == Decimal("4.5")      # 5 x 0.5 + 2 x 1
    assert parse_bands("2:1") is None and parse_bands("x") is None and parse_bands("") is None
    assert gratuity_months(Decimal("9"), parse_bands("0:0")) == 0


_selfcheck()

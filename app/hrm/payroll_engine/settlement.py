"""Final settlement for an exit (P2.5) — the worksheet app/hrm/exit/services.settlement shows.

final_settlement(conn, employee_id, last_working_day, kind, notice_short_days, leave_days)
  -> {"lines": [...], "complete": bool, "total": str | None, "currency": "EGP", "rules": {...}}

Lines (amounts are Decimal TEXT, 2 dp, half-up; a deduction is negative):
  leave_encashment  leave balance days (hrm_leave_ledger) x day rate
  eos_gratuity      years of service x months per year (progressive bands) x monthly base
  notice_deduction  days of notice short (resignation only) x day rate
  advances          - outstanding advance / loan balance (hrm_advance_ledger) less the installment the
                      exit month's payroll run still deducts — a fact, no rule; posted at exit completion
  final_salary      the last month's pay runs in the normal payroll: shown, never summed here

Every formula value is an hrm_settings rule with an effective date, under p25_rules_status:
  p25_rate_base      'basic' | 'gross'   — what the day rate / monthly base is built from
  p25_daily_divisor  e.g. 30 or 26       — monthly base / divisor = day rate
  p25_eos_bands_<kind> 'from_years:months_per_year;...' e.g. '0:0.5;5:1' ('0:0' = no gratuity), one per
                     exit kind (resignation / termination / end_of_contract / retirement): a kind with
                     no bands typed is BLOCKED — one kind's scale is never applied to another
Nothing is invented: a line whose rule is not confirmed (or not yet in force on the last
working day, or empty) has amount None and a 'blocked' code, and complete=False. The exit
workflow refuses the HR Manager's approval and the final payment while complete is False.
"""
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


EOS_KINDS = ("resignation", "termination", "end_of_contract", "retirement")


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
    year's accrual is pro-rated to the days from 1 January to the last day (inclusive)."""
    d = date.fromisoformat(str(lwd)[:10])
    acc = sum((Decimal(r["days"]) for r in conn.execute(
        "SELECT days FROM hrm_leave_ledger WHERE employee_id=? AND leave_type='annual' AND year=? "
        "AND entry_kind='accrual' AND entry_date<=?", (emp_id, d.year, d.isoformat())).fetchall()), ZERO)
    year_days = (date(d.year, 12, 31) - date(d.year, 1, 1)).days + 1
    worked = (d - date(d.year, 1, 1)).days + 1
    unearned = acc * Decimal(year_days - worked) / Decimal(year_days)
    return k.days(k.leave_balance(conn, emp_id, "annual", d.isoformat()) - unearned)


def advance_recovery(conn, emp_id, lwd):
    """[(advance_id, amount)] the settlement recovers: each open advance's balance less the
    installment the exit month's payroll run still deducts (once that run is locked its repayment
    is in the ledger and nothing is due any more), so a debt is never recovered twice."""
    try:
        from app.hrm.payroll.advances import due_for_period, outstanding
        due = dict((int(a), Decimal(str(m))) for a, m in
                   due_for_period(conn, str(lwd)[:7]).get(emp_id, {}).get("items", []))
        out = []
        for r in conn.execute("SELECT id FROM hrm_advances WHERE employee_id=? AND status IN ('approved','disbursed') "
                              "ORDER BY id", (emp_id,)).fetchall():
            amt = k.money(Decimal(outstanding(conn, r["id"])) - due.get(r["id"], ZERO))
            if amt > 0:
                out.append((r["id"], amt))
        return out
    except Exception:
        conn.rollback()
        return []


def outstanding_advances(conn, emp_id, lwd=None):
    return k.money(sum((a for _i, a in advance_recovery(conn, emp_id, lwd or "")), ZERO))


def final_settlement(conn, employee_id, last_working_day, kind, notice_short_days=None, leave_days=None):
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
    adv = outstanding_advances(conn, employee_id, lwd)
    lines.append({"code": "advances", "days": None, "amount": str(-adv) if adv else "0.00", "blocked": None})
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

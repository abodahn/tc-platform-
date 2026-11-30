"""Final settlement for an exit (P2.5) — the worksheet app/hrm/exit/services.settlement shows.

final_settlement(conn, employee_id, last_working_day, kind, notice_short_days, leave_days)
  -> {"lines": [...], "complete": bool, "total": str | None, "currency": "EGP", "rules": {...}}

Lines (amounts are Decimal TEXT, 2 dp, half-up; a deduction is negative):
  leave_encashment  leave balance days (hrm_leave_ledger) x day rate
  eos_gratuity      years of service x months per year (progressive bands) x monthly base
  notice_deduction  days of notice short (resignation only) x day rate
  advances          - outstanding advance / loan balance (hrm_advance_ledger) — a fact, no rule
  final_salary      the last month's pay runs in the normal payroll: shown, never summed here

Every formula value is an hrm_settings rule with an effective date, under p25_rules_status:
  p25_rate_base      'basic' | 'gross'   — what the day rate / monthly base is built from
  p25_daily_divisor  e.g. 30 or 26       — monthly base / divisor = day rate
  p25_eos_bands      'from_years:months_per_year;...' e.g. '0:0.5;5:1' ('0:0' = no gratuity)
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


def rules(on_date):
    st = wf._settings()
    eff = st.get("p25_notice_effective_from") or ""
    in_force = st.get("p25_rules_status") == "confirmed" and (not eff or eff <= on_date)
    try:
        div = Decimal(str(st.get("p25_daily_divisor") or "").strip())
        div = div if div > 0 else None
    except InvalidOperation:
        div = None
    base = st.get("p25_rate_base") if st.get("p25_rate_base") in ("basic", "gross") else None
    return {"in_force": in_force, "status": st.get("p25_rules_status") or "blocked", "effective_from": eff,
            "divisor": div, "rate_base": base, "bands": parse_bands(st.get("p25_eos_bands")),
            "bands_text": st.get("p25_eos_bands") or ""}


def _monthly_base(conn, emp_id, on, which):
    sal = k.salary_on(conn, emp_id, on)
    if not sal:
        return None
    if which == "basic":
        return sal["basic"]["amount"] if "basic" in sal else None
    return sum((v["amount"] for v in sal.values()), ZERO)


def _years(conn, emp_id, lwd):
    r = conn.execute("SELECT hire_date, joining_date FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    start = (r and (r["hire_date"] or r["joining_date"]) or "")[:10]
    try:
        d0 = date.fromisoformat(start)
    except ValueError:
        return None
    days = (date.fromisoformat(lwd) - d0).days + 1
    return (Decimal(max(days, 0)) / Decimal("365.25")).quantize(Decimal("0.0001"))


def outstanding_advances(conn, emp_id):
    try:
        from app.hrm.payroll.advances import outstanding
        rows = conn.execute("SELECT id FROM hrm_advances WHERE employee_id=? AND status IN ('approved','disbursed')",
                            (emp_id,)).fetchall()
        return k.money(sum((Decimal(outstanding(conn, r["id"])) for r in rows), ZERO))
    except Exception:
        conn.rollback()
        return k.money(0)


def final_settlement(conn, employee_id, last_working_day, kind, notice_short_days=None, leave_days=None):
    lwd = str(last_working_day)[:10]
    R = rules(lwd)
    base = _monthly_base(conn, employee_id, lwd, R["rate_base"]) if R["rate_base"] else None
    leave = k.days(leave_days if leave_days is not None else k.leave_balance(conn, employee_id, "annual", lwd))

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
    adv = outstanding_advances(conn, employee_id)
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

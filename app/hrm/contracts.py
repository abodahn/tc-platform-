"""HR shared data contracts — the only tables more than one lane touches.

Lanes never import each other; they meet here. Tables live in schema.py.
Conventions (all functions):
  * take an open conn and never commit — the caller owns the transaction;
  * money and day counts are Decimal (stored as TEXT, money quantized 0.01
    ROUND_HALF_UP, days 0.001); never float;
  * dates are Cairo calendar days 'YYYY-MM-DD' (str or date accepted);
    periods are 'YYYY-MM'; *_at columns are naive UTC (app.db.utcnow).

  table                 writer                         readers
  hrm_salaries          lane A (job changes, import)   lane C payroll, A exit
  hrm_att_periods       lane B (period close)          lane C
  hrm_att_month_totals  lane B (period close)          lane C
  hrm_leave_ledger      lane B (accrual / taken)       lane A exit settlement (payout), lane C
  hrm_employee_events   any lane (append only)         any lane
"""
import json
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.db import utcnow

CENT = Decimal("0.01")
DAY = Decimal("0.001")
LEAVE_KINDS = ("accrual", "taken", "adjust", "payout")
EVENT_KINDS = ("hired", "activated", "changed", "exited")


class BadNumber(ValueError, InvalidOperation):
    """Typed garbage ("3 years", "NaN"): a ValueError for form handlers, still an InvalidOperation
    for callers that already catch that, so a bad form value is a form error and never a 500."""


def _quant(v, q):
    try:
        d = Decimal(str(v)).quantize(q, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise BadNumber(str(v)[:40]) from None
    if not d.is_finite():
        raise BadNumber(str(v)[:40])
    return d


def money(v):
    """Decimal from str/int/Decimal, 0.01 ROUND_HALF_UP. Floats are refused."""
    if isinstance(v, float):
        raise TypeError("money must not be float")
    return _quant(v, CENT)


def days(v):
    if isinstance(v, float):
        raise TypeError("days must not be float")
    return _quant(v if v not in (None, "") else 0, DAY)


def _d(v):
    return v.isoformat() if isinstance(v, date) else str(v)[:10]


# ---- hrm_salaries --------------------------------------------------------------
def set_salary(conn, employee_id, component, amount, valid_from, currency="EGP",
               change_id=None, source=None, by=None):
    """Lane A: component's new amount from valid_from. Closes the open row for the
    same component the day before (an earlier-dated row is never overwritten)."""
    vf = _d(valid_from)
    prev = (date.fromisoformat(vf) - timedelta(days=1)).isoformat()
    conn.execute("UPDATE hrm_salaries SET valid_to=? WHERE employee_id=? AND component=? "
                 "AND valid_from<? AND (valid_to IS NULL OR valid_to>=?)",
                 (prev, employee_id, component, vf, vf))
    return conn.execute(
        "INSERT INTO hrm_salaries (employee_id, component, amount, currency, valid_from, change_id, "
        "source, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (employee_id, component, str(money(amount)), currency, vf, change_id, source, by, utcnow())).lastrowid


def salary_on(conn, employee_id, on_date):
    """Lane C: {component: {"amount": Decimal, "currency": str}} valid on on_date.
    Overlaps resolve to the latest valid_from, then the latest row."""
    d = _d(on_date)
    out = {}
    for r in conn.execute("SELECT component, amount, currency FROM hrm_salaries WHERE employee_id=? "
                          "AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?) "
                          "ORDER BY valid_from, id", (employee_id, d, d)).fetchall():
        out[r["component"]] = {"amount": Decimal(r["amount"]), "currency": r["currency"] or "EGP"}
    return out


# ---- hrm_att_periods / hrm_att_month_totals ----------------------------------------
def closed_totals(conn, period):
    """Lane C: {employee_id: totals} for a CLOSED period, or None when the period
    is missing or still open (payroll must not run on an open month).
    totals = worked_days, absent_days, unpaid_leave_days, penalties_days (Decimal),
    late_minutes, early_minutes (int), ot_minutes {category: int}."""
    p = conn.execute("SELECT status FROM hrm_att_periods WHERE period=?", (period,)).fetchone()
    if not p or p["status"] != "closed":
        return None
    out = {}
    for r in conn.execute("SELECT * FROM hrm_att_month_totals WHERE period=?", (period,)).fetchall():
        out[r["employee_id"]] = {
            **{k: days(r[k]) for k in ("worked_days", "absent_days", "unpaid_leave_days", "penalties_days")},
            "late_minutes": int(r["late_minutes"] or 0),
            "early_minutes": int(dict(r).get("early_minutes") or 0),     # lane B: additive column
            "ot_minutes": {k: int(v) for k, v in json.loads(r["ot_minutes_json"] or "{}").items()},
        }
    return out


# ---- hrm_leave_ledger ---------------------------------------------------------------
def leave_entry(conn, employee_id, leave_type, entry_kind, n_days, entry_date, ref=None, by=None):
    """Lanes B (accrual/taken/adjust) and A (payout at exit). Sign is fixed by kind:
    accrual +|n|, taken/payout -|n|, adjust as given."""
    if entry_kind not in LEAVE_KINDS:
        raise ValueError(entry_kind)
    n = days(n_days)
    n = abs(n) if entry_kind == "accrual" else -abs(n) if entry_kind in ("taken", "payout") else n
    d = _d(entry_date)
    return conn.execute(
        "INSERT INTO hrm_leave_ledger (employee_id, leave_type, year, entry_kind, days, entry_date, ref, "
        "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (employee_id, leave_type, int(d[:4]), entry_kind, str(n), d, ref, by, utcnow())).lastrowid


def leave_balance(conn, employee_id, leave_type, on_date):
    """Days left (Decimal) = sum of every entry dated <= on_date. Carry-over limits
    and expiry are lane B's job, written as 'adjust' entries."""
    rows = conn.execute("SELECT days FROM hrm_leave_ledger WHERE employee_id=? AND leave_type=? "
                        "AND entry_date<=?", (employee_id, leave_type, _d(on_date))).fetchall()
    return sum((Decimal(r["days"]) for r in rows), Decimal("0.000"))


# ---- hrm_employee_events ------------------------------------------------------------
def add_event(conn, employee_id, kind, effective_date, ref=None, by=None):
    """Any lane: append one lifecycle event (ref e.g. 'change:12', 'exit:3')."""
    if kind not in EVENT_KINDS:
        raise ValueError(kind)
    return conn.execute(
        "INSERT INTO hrm_employee_events (employee_id, kind, effective_date, ref, created_by, created_at) "
        "VALUES (?,?,?,?,?,?)", (employee_id, kind, _d(effective_date), ref, by, utcnow())).lastrowid


def events(conn, employee_id=None, kind=None, date_from=None, date_to=None):
    """Events filtered by any of employee / kind / effective_date range (inclusive), oldest first."""
    sql, args = "SELECT * FROM hrm_employee_events WHERE 1=1", []
    for cond, v in (("employee_id=?", employee_id), ("kind=?", kind),
                    ("effective_date>=?", date_from and _d(date_from)),
                    ("effective_date<=?", date_to and _d(date_to))):
        if v is not None:
            sql += " AND " + cond
            args.append(v)
    return [dict(r) for r in conn.execute(sql + " ORDER BY effective_date, id", args).fetchall()]

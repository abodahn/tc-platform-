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
EVENT_KINDS = ("hired", "activated", "confirmed", "changed", "exited")


class BadNumber(ValueError, InvalidOperation):
    """Typed garbage ("3 years", "NaN"): a ValueError for form handlers, still an InvalidOperation
    for callers that already catch that, so a bad form value is a form error and never a 500."""


def western(v):
    """Typed text with the Arabic decimal mark (U+066B) as '.' and thousands mark (U+066C) as ','.
    Arabic digits need nothing: Decimal and int read them."""
    return str("" if v is None else v).replace("\u066b", ".").replace("\u066c", ",")


def _quant(v, q):
    try:
        # callers strip ',' themselves; an Arabic thousands mark can only be a thousands mark
        d = Decimal(western(str(v).replace("\u066c", ""))).quantize(q, rounding=ROUND_HALF_UP)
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


def allowances(conn, active_only=False):
    """{code: row}: the fixed monthly allowances HR named (each is an hrm_salaries component; taxed)."""
    return {r["code"]: dict(r) for r in conn.execute(
        "SELECT * FROM hrm_allowances" + (" WHERE active=1" if active_only else "") + " ORDER BY code").fetchall()}


def salary_rows(conn, d_from, d_to):
    """{employee_id: [salary rows valid on some day of the range]} in salary_on order (one query)."""
    out = {}
    for r in conn.execute("SELECT employee_id, component, amount, currency, valid_from, valid_to FROM hrm_salaries "
                          "WHERE valid_from<=? AND (valid_to IS NULL OR valid_to>=?) ORDER BY employee_id, valid_from, id",
                          (_d(d_to), _d(d_from))).fetchall():
        out.setdefault(r["employee_id"], []).append(dict(r))
    return out


def salary_over(rows, d_from, d_to):
    """({component: {"amount", "currency"}}, changed) — what the rows give over d_from..d_to on the
    30-day month payroll counts in. A component that changed inside the range is the average of its
    amounts weighted by the days each was in force, so a mid-month raise is paid from its own date.
    Days before the first basic on record are ignored (a salary entered late covers the month)."""
    a, b = date.fromisoformat(_d(d_from)), date.fromisoformat(_d(d_to))
    first = min((r["valid_from"] for r in rows if r["component"] == "basic"), default=None)
    if first and first > a.isoformat():
        a = min(date.fromisoformat(first[:10]), b)

    def on(d):
        return {r["component"]: r for r in rows if r["valid_from"] <= d and (not r["valid_to"] or r["valid_to"] >= d)}
    cuts = {a.isoformat()} | {r["valid_from"] for r in rows if a.isoformat() < r["valid_from"] <= b.isoformat()}
    for r in rows:
        if r["valid_to"] and a.isoformat() <= r["valid_to"] < b.isoformat():
            cuts.add((date.fromisoformat(r["valid_to"][:10]) + timedelta(days=1)).isoformat())
    cuts = sorted(cuts)

    def day30(d):                       # 0..30: days of the 30-day month completed at the START of d
        return min(d.day, 31) - 1 if d.day <= 30 else 30
    end = 30 if (b + timedelta(days=1)).day == 1 else min(b.day, 30)
    segs = []
    for i, c in enumerate(cuts):
        s = day30(date.fromisoformat(c))
        e = day30(date.fromisoformat(cuts[i + 1])) if i + 1 < len(cuts) else end
        segs.append((max(e - s, 0), on(c)))
    total = sum(n for n, _ in segs)
    if len(segs) == 1 or not total:
        return ({c: {"amount": Decimal(r["amount"]), "currency": r["currency"] or "EGP"}
                 for c, r in segs[-1][1].items()}, False)
    out, changed = {}, False
    for comp in sorted({c for _, m in segs for c in m}):
        got = [(n, Decimal(m[comp]["amount"]) if comp in m else Decimal("0")) for n, m in segs]
        cur = next(m[comp]["currency"] for _, m in reversed(segs) if comp in m)
        if len({v for n, v in got if n}) > 1:
            changed = True
            out[comp] = {"amount": money(sum(n * v for n, v in got) / total), "currency": cur or "EGP"}
        else:
            out[comp] = {"amount": next(v for n, v in got if n), "currency": cur or "EGP"}
    return out, changed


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
            "sick_days": days(dict(r).get("sick_days") or 0),            # approved sick leave (calendar days)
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

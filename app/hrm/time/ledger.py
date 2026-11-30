"""Leave balance = the hrm_leave_ledger, nothing else (contracts.leave_entry / leave_balance).

ppl_leave_balance is a DERIVED copy, rewritten from the ledger after every write so the
/people pages keep working: per (employee, type, year)
    remaining = sum of the year's entries
    taken     = -(taken + payout entries) - (reversal adjusts, ref '...:reverse')
    entitled  = remaining + taken
Every function takes an open conn and never commits.
"""
from datetime import date
from decimal import Decimal

from app.db import utcnow
from app.hrm import contracts as k

REVERSE = ":reverse"


def today_year():
    from .engine import today
    return today().year


def _cairo_today():
    from .engine import today
    return today()


def year_balance(conn, emp, lt, year):
    """Days left in the leave year (Decimal): reservations included, carry-over is explicit."""
    rows = conn.execute("SELECT days FROM hrm_leave_ledger WHERE employee_id=? AND leave_type=? AND year=?",
                        (emp, lt, int(year))).fetchall()
    return sum((Decimal(r["days"]) for r in rows), Decimal("0.000"))


def year_summary(conn, emp, lt, year):
    rows = conn.execute("SELECT entry_kind, days, ref FROM hrm_leave_ledger WHERE employee_id=? "
                        "AND leave_type=? AND year=?", (emp, lt, int(year))).fetchall()
    remaining = taken = Decimal("0.000")
    for r in rows:
        d = Decimal(r["days"])
        remaining += d
        if r["entry_kind"] in ("taken", "payout"):
            taken -= d
        elif r["entry_kind"] == "adjust" and (r["ref"] or "").endswith(REVERSE):
            taken -= d
    return {"entitled": remaining + taken, "taken": taken, "remaining": remaining, "entries": len(rows)}


def sync_ppl(conn, emp, lt, year):
    """Rewrite the derived ppl_leave_balance row. Returns the summary."""
    s = year_summary(conn, emp, lt, year)
    row = conn.execute("SELECT id FROM ppl_leave_balance WHERE employee_id=? AND leave_type=? AND year=?",
                       (emp, lt, int(year))).fetchone()
    ent, tk = float(s["entitled"]), float(s["taken"])   # ppl_leave_balance is REAL: a display copy only
    if row:
        conn.execute("UPDATE ppl_leave_balance SET entitled=?, taken=?, updated_at=? WHERE id=?",
                     (ent, tk, utcnow(), row["id"]))
    else:
        conn.execute("INSERT INTO ppl_leave_balance (employee_id, leave_type, year, entitled, taken, updated_at) "
                     "VALUES (?,?,?,?,?,?)", (emp, lt, int(year), ent, tk, utcnow()))
    return s


def entry(conn, emp, lt, kind, n, on, ref=None, by=None):
    """One ledger entry + the derived copy for its year."""
    rid = k.leave_entry(conn, emp, lt, kind, n, on, ref, by)
    sync_ppl(conn, emp, lt, int(str(on)[:4]))
    return rid


def reserve(conn, emp, lt, n, on, ref, by=None):
    return entry(conn, emp, lt, "taken", n, on, ref, by)


def release(conn, ref, by=None):
    """Reverse every still-standing 'taken' entry with this ref, exactly once."""
    out = 0
    for r in conn.execute("SELECT * FROM hrm_leave_ledger WHERE ref=? AND entry_kind='taken'", (ref,)).fetchall():
        if conn.execute("SELECT id FROM hrm_leave_ledger WHERE ref=?", (ref + REVERSE,)).fetchone():
            continue
        entry(conn, r["employee_id"], r["leave_type"], "adjust", -Decimal(r["days"]), r["entry_date"],
              ref + REVERSE, by)
        out += 1
    return out


# ---- entitlement -------------------------------------------------------------------------
def service_months(hire, on):
    """Completed months of service on `on` (the leave year's start)."""
    if not hire:
        return 0
    if on < hire:
        return 0
    m = (on.year - hire.year) * 12 + (on.month - hire.month)
    return max(0, m - (1 if on.day < hire.day else 0))


def _hire(e):
    for c in ("hire_date", "joining_date"):
        v = (e.get(c) or "")[:10]
        try:
            return date.fromisoformat(v)
        except ValueError:
            continue
    return None


def held_type(conn, rid, default):
    """lane J: the balance a request really reserved (casual may be held on 'annual')."""
    r = conn.execute("SELECT leave_type FROM hrm_leave_ledger WHERE ref=? AND entry_kind='taken' ORDER BY id LIMIT 1",
                     (f"treq:{rid}",)).fetchone()
    return r["leave_type"] if r else default


def entitlement(rules, e, year, opts=None, as_of=None):
    """(days Decimal | None, rule) from CONFIRMED rules only: the narrowest service band in force
    on the year's start (or the hire date, if later). None = nothing confirmed applies.
    lane J: a rule with an employment_type applies only to that contract type (and wins over a
    general one); `opts` (options.active) adds the first-year, age-50 and pro-rata rules."""
    on = date(int(year), 1, 1)
    hire = _hire(e)
    if hire and hire > on:
        on = hire
    months = service_months(hire, on)
    ok = [r for r in rules if r["status"] == "confirmed"
          and r["effective_from"] <= on.isoformat()
          and (not r["effective_to"] or r["effective_to"] >= on.isoformat())
          and int(r["min_service_months"] or 0) <= months
          and (r["max_service_months"] is None or int(r["max_service_months"]) > months)
          and (not r.get("employment_type") or r.get("employment_type") == e.get("contract_type"))]
    if not ok:
        return None, None
    r = max(ok, key=lambda r: (1 if r.get("employment_type") else 0, int(r["min_service_months"] or 0)))
    if not opts:
        return k.days(r["days"]), r
    from app.hrm.time.options import adjust_entitlement
    try:
        birth = date.fromisoformat((e.get("birth_date") or "")[:10])
    except ValueError:
        birth = None
    return adjust_entitlement(k.days(r["days"]), opts, year, hire, birth, as_of), r


def accrual_run(conn, year, dry_run=True, employee_ids=None, by=None):
    """Post each employee's confirmed entitlement for `year` (ref 'accrual:<year>'). Idempotent:
    only the difference to what is already accrued for that year is posted (a legacy /people
    default counts). Blocked rules are never applied — they are reported."""
    year = int(year)
    types = {r["code"]: dict(r) for r in conn.execute(
        "SELECT * FROM hrm_leave_types WHERE active=1 AND balance_tracked=1 AND status='confirmed'").fetchall()}
    rules = {}
    for r in conn.execute("SELECT * FROM hrm_leave_rules").fetchall():
        rules.setdefault(r["leave_type"], []).append(dict(r))
    from app.hrm.time.options import active as _opts        # lane J
    opts = _opts(conn)
    sql = ("SELECT id, employee_code, employee_name, hire_date, joining_date, birth_date, contract_type "
           "FROM prob_employees "
           "WHERE COALESCE(is_deleted,0)=0 AND COALESCE(active,1)=1 "
           "AND COALESCE(employment_status,'active') NOT IN ('exited','draft')")
    emps = [dict(r) for r in conn.execute(sql + " ORDER BY employee_code").fetchall()]
    if employee_ids is not None:
        emps = [e for e in emps if e["id"] in set(employee_ids)]
    out = {"year": year, "dry_run": dry_run, "granted": 0, "unchanged": 0, "no_rule": 0,
           "blocked_rules": sum(1 for rs in rules.values() for r in rs if r["status"] != "confirmed"),
           "days": Decimal("0.000"), "lines": []}
    for e in emps:
        for code in types:
            want, rule = entitlement(rules.get(code, []), e, year, opts if code == "annual" else None,
                                     as_of=_cairo_today())
            if want is None:
                out["no_rule"] += 1
                continue
            have = sum((Decimal(r["days"]) for r in conn.execute(
                "SELECT days FROM hrm_leave_ledger WHERE employee_id=? AND leave_type=? AND year=? "
                "AND entry_kind='accrual'", (e["id"], code, year)).fetchall()), Decimal("0.000"))
            diff = want - have
            if diff <= 0:       # never claw back by a run: a reduction is an explicit HR adjust
                out["unchanged"] += 1
                continue
            out["granted"] += 1
            out["days"] += diff
            if len(out["lines"]) < 300:
                out["lines"].append({"employee": e, "leave_type": code, "days": diff, "rule_id": rule["id"]})
            if not dry_run:
                entry(conn, e["id"], code, "accrual", diff, f"{year}-01-01", f"accrual:{year}", by)
    return out


def carry_over(conn, year, leave_type, dry_run=True, by=None):
    """Close `year` for one type: the year's remainder is zeroed on 31 Dec and up to the type's
    carry_max_days re-opens on 1 Jan. Refused while carry_max_days is not set or not confirmed
    by HR, and for a year that has not ended (it would zero balances still being used).
    Idempotent by ref."""
    year = int(year)
    lt = conn.execute("SELECT * FROM hrm_leave_types WHERE code=?", (leave_type,)).fetchone()
    if not lt:
        return {"error": "not_found"}
    if year >= today_year():
        return {"error": "carry_year_open"}
    if lt["status"] != "confirmed":
        return {"error": "type_blocked"}
    if lt["carry_max_days"] in (None, ""):
        return {"error": "carry_unset"}
    cap = k.days(lt["carry_max_days"])
    ref_c, ref_o = f"carry:{year}:close", f"carry:{year + 1}:open"
    out = {"dry_run": dry_run, "employees": 0, "closed": Decimal("0.000"), "carried": Decimal("0.000")}
    for r in conn.execute("SELECT DISTINCT employee_id FROM hrm_leave_ledger WHERE leave_type=? AND year=?",
                          (leave_type, year)).fetchall():
        emp = r["employee_id"]
        if conn.execute("SELECT id FROM hrm_leave_ledger WHERE employee_id=? AND leave_type=? AND ref=?",
                        (emp, leave_type, ref_c)).fetchone():
            continue
        rem = year_balance(conn, emp, leave_type, year)
        if rem <= 0:
            continue
        carry = min(rem, cap)
        out["employees"] += 1
        out["closed"] += rem
        out["carried"] += carry
        if not dry_run:
            entry(conn, emp, leave_type, "adjust", -rem, f"{year}-12-31", ref_c, by)
            if carry > 0:
                entry(conn, emp, leave_type, "adjust", carry, f"{year + 1}-01-01", ref_o, by)
    return out

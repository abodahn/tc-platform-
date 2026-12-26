"""Salary advances & loans (HR package IN-17) as payroll deductions.

request -> p23a_advance: direct manager -> payroll_manager -> disburse (finance)
On disbursement the installment schedule is frozen (even split, the last absorbs
the rounding remainder) and the ledger gets +principal. Each LOCKED payroll run posts
one repayment per advance and period (idempotent, never above the outstanding
balance); at zero the advance is settled. Policy ceilings (ADV-MAX-*) are rules:
enforced only once a value is ACTIVE — none is invented.
"""
from datetime import date
from decimal import Decimal

from app.db import get_db, log_audit, utcnow
from app.hrm import contracts as k, workflow as wf
from app.hrm.dbx import bulk_insert
from app.timefmt import now_local

from . import bell, rules as R
from .constants import ADV_KINDS
from .signing import sign_task

ZERO = Decimal("0")


def _add_months(period, n):
    y, m = (int(x) for x in period.split("-"))
    i = y * 12 + (m - 1) + n
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def build_schedule(principal, count, first_period):
    """[(seq, period, Decimal)] summing exactly to principal."""
    if count < 1:
        raise ValueError("installments")
    principal = k.money(principal)
    base = k.money(principal / count)
    out, run = [], ZERO
    for i in range(count):
        amt = principal - run if i == count - 1 else base
        run += amt
        out.append((i + 1, _add_months(first_period, i), k.money(amt)))
    return out


def policy(conn):
    """{key: Decimal | None} — None = not set (blocked / placeholder): not enforced."""
    rules = R.in_force(conn, now_local().date())
    out = {}
    for key in ("ADV-MAX-PRINCIPAL", "ADV-MAX-INSTALLMENTS", "ADV-MAX-OPEN"):
        r = rules.get(key)
        out[key] = Decimal(str(r["value"])) if r and r["status"] == "active" and r["value"] is not None else None
    return out


def _closed_period(conn, period):
    r = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
    return bool(r and r["status"] in ("locked", "paid"))


def earliest_open_period(conn):
    """The first month a new deduction can still reach: the oldest open payroll month,
    else the month after the last one opened, else last month (its payroll may still be
    prepared in the first days of this one)."""
    r = conn.execute("SELECT MIN(period) AS p FROM hrm_pay_periods WHERE status='open'").fetchone()
    if r and r["p"]:
        return r["p"]
    r = conn.execute("SELECT MAX(period) AS p FROM hrm_pay_periods").fetchone()
    if r and r["p"]:
        return _add_months(r["p"], 1)
    return _add_months(now_local().date().strftime("%Y-%m"), -1)


def next_open_period(conn, period):
    """`period`, moved forward to the earliest month a run can still deduct in and past
    any month already locked / paid (a schedule never starts in the past)."""
    period = max(period, earliest_open_period(conn))
    while _closed_period(conn, period):
        period = _add_months(period, 1)
    return period


def outstanding(conn, adv_id):
    tot = ZERO
    for r in conn.execute("SELECT amount FROM hrm_advance_ledger WHERE advance_id=?", (adv_id,)).fetchall():
        tot += Decimal(r["amount"])
    return k.money(tot)


def _employed(conn, emp_id):
    return bool(conn.execute("SELECT 1 FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0 AND COALESCE(active,1)=1 "
                             "AND COALESCE(employment_status,'active') NOT IN ('exited','draft')", (emp_id,)).fetchone())


def open_exit(conn, emp_id):
    """The employee's end of service in progress ({id, reference, lwd, status}), or None: a warning on
    the advance. Money already lent is recovered by the final settlement."""
    r = conn.execute("SELECT id, reference, lwd, status FROM hrm_exits WHERE employee_id=? AND "
                     "status IN ('in_progress','approved') ORDER BY id DESC LIMIT 1", (emp_id,)).fetchone()
    return dict(r) if r else None


def cancel_unpaid(conn, emp_id, by, reason):
    """The employee left: an advance not paid out yet is cancelled with its workflow. Never commits."""
    now = utcnow()
    for a in conn.execute("SELECT id, wf_instance_id FROM hrm_advances WHERE employee_id=? AND status IN "
                          "('in_approval','approved') ORDER BY id", (emp_id,)).fetchall():
        if outstanding(conn, a["id"]) > 0:           # money out: the settlement recovers it
            continue
        conn.execute("UPDATE hrm_advances SET status='cancelled', closed_at=? WHERE id=?", (now, a["id"]))
        inst = wf._load(conn, a["wf_instance_id"]) if a["wf_instance_id"] else None
        if inst and inst["status"] == "open":
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'", (inst["id"],))
            wf._close(conn, inst, "cancelled", "cancelled", by, inst["current_step"])
            wf._log(conn, inst["id"], "cancel_reason", by, None, None, reason)


def request(user, emp_id, kind, principal, installments, reason, first_period=None):
    """(advance_id, None) or (None, error)."""
    if kind not in ADV_KINDS:
        return None, "bad_kind"
    try:
        principal = k.money(str(principal).strip())
        installments = int(str(installments).strip())
    except Exception:
        return None, "bad_amount"
    if principal <= 0 or not 1 <= installments <= 120:
        return None, "bad_amount"
    reason = (reason or "").strip()
    if not reason:
        return None, "reason_required"
    if first_period:
        try:
            y, m = (int(x) for x in first_period.split("-"))
            date(y, m, 1)
            first_period = f"{y:04d}-{m:02d}"
        except Exception:
            return None, "bad_period"
    conn = get_db()
    try:
        if first_period and next_open_period(conn, first_period) != first_period:
            return None, "first_period_past"            # a past or already-locked month
        # the employee's row is held until commit: the second of two taps waits here, then finds the first request
        conn.execute("UPDATE prob_employees SET id=id WHERE id=?", (emp_id,))
        if not conn.execute("SELECT id FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0",
                            (emp_id,)).fetchone():
            return None, "not_found"
        if conn.execute("SELECT 1 FROM hrm_advances WHERE employee_id=? AND status='in_approval' AND kind=? AND "
                        "principal=? AND installments=?", (emp_id, kind, str(principal), installments)).fetchone():
            return None, "adv_twice"
        if not _employed(conn, emp_id):
            return None, "not_employed"
        pol = policy(conn)
        if pol["ADV-MAX-PRINCIPAL"] is not None and principal > pol["ADV-MAX-PRINCIPAL"]:
            return None, "over_policy"
        if pol["ADV-MAX-INSTALLMENTS"] is not None and installments > pol["ADV-MAX-INSTALLMENTS"]:
            return None, "over_policy"
        if pol["ADV-MAX-OPEN"] is not None:
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_advances WHERE employee_id=? AND status IN "
                             "('in_approval','approved','disbursed')", (emp_id,)).fetchone()["n"]
            if n >= pol["ADV-MAX-OPEN"]:
                return None, "over_policy"
        now = utcnow()
        aid = conn.execute("INSERT INTO hrm_advances (employee_id, kind, principal, installments, reason, status, "
                           "requested_by, first_period, created_at) VALUES (?,?,?,?,?,'in_approval',?,?,?)",
                           (emp_id, kind, str(principal), installments, reason[:300], user["id"],
                            first_period or None, now)).lastrowid
        conn.execute("UPDATE hrm_advances SET ref=? WHERE id=?", (f"ADV-{aid:05d}", aid))
        conn.commit()
    finally:
        conn.close()
    try:
        inst = wf.start("p23a_advance", "employee", emp_id, user, {"advance_id": aid, "employee_id": emp_id})
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_advances SET wf_instance_id=? WHERE id=?", (inst["id"], aid))
            conn.commit()
        finally:
            conn.close()
    except Exception:           # no workflow behind it: it would sit 'in approval' and count as an open advance
        conn = get_db()
        try:
            conn.rollback()
            conn.execute("UPDATE hrm_advances SET status='cancelled', closed_at=? WHERE id=?", (utcnow(), aid))
            conn.commit()
        finally:
            conn.close()
        raise
    try:
        log_audit(user["username"], "hrm_pay_advance_request", f"advance {aid} employee {emp_id}")
    except Exception:
        pass
    return aid, None


def _hook(conn, inst, task, decision, user):
    a = conn.execute("SELECT * FROM hrm_advances WHERE wf_instance_id=?", (inst["id"],)).fetchone()
    if not a:
        return None
    if decision == "approve":
        if not _employed(conn, a["employee_id"]):
            return "hrm.pay.err.not_employed"
        # the final settlement is approved: money lent now would never be recovered
        if (open_exit(conn, a["employee_id"]) or {}).get("status") == "approved":
            return "hrm.pay.err.exit_settled"
    from . import scope_j                          # the generic HR inbox acts here too
    if not scope_j.allowed(conn, user, a["employee_id"]):
        return "hrm.pay.err.scope_run"
    err = sign_task(conn, task, decision, user, f"advance:{a['id']}:{a['principal']}:{a['installments']}")
    if err:
        return err
    notify = [bell.username_of(conn, a["requested_by"]), bell.user_of_employee(conn, a["employee_id"])]
    if decision == "reject":
        conn.execute("UPDATE hrm_advances SET status='rejected', closed_at=? WHERE id=?", (utcnow(), a["id"]))
    elif task["step_key"] == "payroll_manager":
        conn.execute("UPDATE hrm_advances SET status='approved' WHERE id=?", (a["id"],))
        bell.to_users(conn, notify, f"hrm:pay:adv:{a['id']}:approved", "Advance approved",
                      f"{a['ref'] or a['id']} approved, waiting for Finance to disburse", "/hr/me/advances")
    elif task["step_key"] == "disburse":
        # a stale first month (typo, or a month locked meanwhile) moves forward: never a lump catch-up
        first = next_open_period(conn, a["first_period"] or _add_months(now_local().date().strftime("%Y-%m"), 1))
        now = utcnow()
        conn.executemany("INSERT INTO hrm_advance_installments (advance_id, seq, period, amount) VALUES (?,?,?,?)",
                         [(a["id"], s, p, str(v)) for s, p, v in
                          build_schedule(Decimal(a["principal"]), a["installments"], first)])
        conn.execute("INSERT OR IGNORE INTO hrm_advance_ledger (advance_id, entry_type, amount, period, created_by, "
                     "created_at) VALUES (?,'disbursement',?,?,?,?)",
                     (a["id"], a["principal"], first, user["username"], now))
        conn.execute("UPDATE hrm_advances SET status='disbursed', first_period=?, disbursed_by=?, disbursed_at=? "
                     "WHERE id=?", (first, user["username"], now, a["id"]))
        bell.to_users(conn, notify, f"hrm:pay:adv:{a['id']}:disbursed", "Advance disbursed",
                      f"{a['ref'] or a['id']} disbursed; repayments from {first}", "/hr/me/advances")
    return None


wf.PRE_HOOKS["p23a_advance"] = _hook


def due_for_period(conn, period):
    """{employee_id: {installment, balance, items: [(advance_id, amount)]}} — disbursed
    advances with an installment due in (or overdue before) the period and no repayment
    posted for it yet. Missed earlier installments roll into this month."""
    out, bal, repaid, sched, posted = {}, {}, {}, {}, set()
    live = "advance_id IN (SELECT id FROM hrm_advances WHERE status='disbursed')"
    for r in conn.execute(f"SELECT advance_id, entry_type, amount, period FROM hrm_advance_ledger WHERE {live}").fetchall():
        aid = r["advance_id"]
        bal[aid] = bal.get(aid, ZERO) + Decimal(r["amount"])
        if r["entry_type"] == "repayment":
            repaid[aid] = repaid.get(aid, ZERO) - Decimal(r["amount"])
            if r["period"] == period:
                posted.add(aid)
    for r in conn.execute(f"SELECT advance_id, amount FROM hrm_advance_installments WHERE period<=? AND {live}",
                          (period,)).fetchall():
        sched[r["advance_id"]] = sched.get(r["advance_id"], ZERO) + Decimal(r["amount"])
    for a in conn.execute("SELECT id, employee_id FROM hrm_advances WHERE status='disbursed' ORDER BY id").fetchall():
        aid = a["id"]
        left = k.money(bal.get(aid, ZERO))
        # scheduled-to-date minus repaid-to-date, all in Decimal
        amt = min(k.money(sched.get(aid, ZERO) - repaid.get(aid, ZERO)), left)
        if aid in posted or amt <= 0:
            continue
        d = out.setdefault(a["employee_id"], {"installment": ZERO, "balance": ZERO, "items": []})
        d["installment"] += amt
        d["balance"] += left
        d["items"].append((aid, amt))
    return out


def apply_repayments(conn, period, rows, run_id, username):
    """At lock: rows = [(LOAN line amount, items)], items = the [(advance_id, amount)] stored at
    calculation. Each line is spread over its advances (oldest first), so what is posted is what was
    deducted; an advance that reaches zero is settled."""
    now, post = utcnow(), []
    for amount, items in rows:
        left = k.money(amount)
        for adv_id, amt in ((int(i), Decimal(str(a))) for i, a in items):
            pay = min(amt, left)
            if pay <= 0:
                break
            left -= pay
            post.append((adv_id, "repayment", str(-pay), period, run_id, username, now))
    bulk_insert(conn, "hrm_advance_ledger", ("advance_id", "entry_type", "amount", "period", "run_id", "created_by",
                                             "created_at"), post, "ON CONFLICT DO NOTHING")
    bal = {}
    for r in conn.execute("SELECT advance_id, amount FROM hrm_advance_ledger WHERE advance_id IN "
                          "(SELECT advance_id FROM hrm_advance_ledger WHERE run_id=?)", (run_id,)).fetchall():
        bal[r["advance_id"]] = bal.get(r["advance_id"], ZERO) + Decimal(r["amount"])
    for adv_id in (x for x, v in bal.items() if v <= 0):
        conn.execute("UPDATE hrm_advances SET status='settled', closed_at=? WHERE id=?", (now, adv_id))


def listing(conn, emp_id=None, status=None):
    sql = ("SELECT a.*, p.employee_name, p.employee_code FROM hrm_advances a "
           "JOIN prob_employees p ON p.id = a.employee_id WHERE 1=1")
    args = []
    if emp_id is not None:
        sql += " AND a.employee_id=?"
        args.append(emp_id)
    if status:
        sql += " AND a.status=?"
        args.append(status)
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY a.id DESC LIMIT 300", args).fetchall()]
    for r in rows:
        r["outstanding"] = outstanding(conn, r["id"]) if r["status"] in ("disbursed", "settled") else None
    return rows


def detail(conn, adv_id):
    r = conn.execute("SELECT a.*, p.employee_name, p.employee_code FROM hrm_advances a "
                     "JOIN prob_employees p ON p.id = a.employee_id WHERE a.id=?", (adv_id,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["schedule"] = [dict(x) for x in conn.execute(
        "SELECT * FROM hrm_advance_installments WHERE advance_id=? ORDER BY seq", (adv_id,)).fetchall()]
    r["ledger"] = [dict(x) for x in conn.execute(
        "SELECT * FROM hrm_advance_ledger WHERE advance_id=? ORDER BY id", (adv_id,)).fetchall()]
    r["outstanding"] = outstanding(conn, adv_id)
    r["exit_open"] = open_exit(conn, r["employee_id"])
    return r

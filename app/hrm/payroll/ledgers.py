"""Adjustments / retro (BR-047, maker-checker) and the penalty-days ledger.

Adjustment: a one-off earning or deduction for a target period (open). A retro
adjustment also names the origin period, which must be locked or paid — the locked
run itself is never edited (Test FR-019). Only APPROVED items reach a calculation;
at lock they become 'applied' with the run id.

Penalties: manual penalty days (maker-checker) + the closed attendance month's
penalty days + days carried from last month feed the kernel's monthly cap
(P-PENALTY-CAP). At lock the executed and carried days are written once per month.
"""
from decimal import Decimal

from app.db import utcnow
from app.hrm import contracts as k

from . import bell
from .constants import ADJ_CATEGORIES

ZERO = Decimal("0")


def _period_status(conn, period):
    r = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
    return r["status"] if r else None


def after_cutoff(conn, period):
    """True once the period's input cut-off date (a Cairo calendar day) has passed."""
    from app.timefmt import now_local
    r = conn.execute("SELECT cutoff_date FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
    return bool(r and r["cutoff_date"] and now_local().date().isoformat() > r["cutoff_date"])


def _emp_ok(conn, emp_id):
    return bool(conn.execute("SELECT id FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0",
                             (emp_id,)).fetchone())


# ---- adjustments --------------------------------------------------------------------
def add_adjustment(conn, emp_id, target, origin, category, label, amount, reason, evidence, user, code=None):
    if category not in ADJ_CATEGORIES:
        return None, "bad_category"
    if _period_status(conn, target) != "open":
        return None, "period_locked" if _period_status(conn, target) else "no_period"
    if after_cutoff(conn, target):
        return None, "after_cutoff"
    if origin:
        if _period_status(conn, origin) not in ("locked", "paid"):
            return None, "origin_not_locked"
        if origin >= target:
            return None, "bad_period"
    if not _emp_ok(conn, emp_id):
        return None, "not_found"
    try:
        amt = k.money(str(amount).strip())
    except Exception:
        return None, "bad_amount"
    if amt <= 0:
        return None, "bad_amount"
    reason, label = (reason or "").strip(), (label or "").strip()
    if not reason or not label:
        return None, "reason_required"
    code = code or ("RETRO" if origin else "MANUAL")
    aid = conn.execute("INSERT INTO hrm_pay_adjustments (employee_id, target_period, origin_period, code, label, "
                       "category, amount, reason, evidence, status, maker, created_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                       (emp_id, target, origin or None, code, label[:120], category, str(amt), reason[:300],
                        (evidence or "").strip()[:200] or None, user["username"], utcnow())).lastrowid
    bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:adj:{aid}", "Payroll adjustment to check",
                 f"Adjustment for {target} waiting for a checker", "/hr/payroll/adjustments",
                 exclude=(user["username"],))
    return aid, None


def decide_adjustment(conn, adj_id, decision, reason, user):
    a = conn.execute("SELECT * FROM hrm_pay_adjustments WHERE id=?", (adj_id,)).fetchone()
    if not a:
        return "not_found"
    if a["status"] != "pending":
        return "not_pending"
    if a["maker"] == user["username"] or bell.user_of_employee(conn, a["employee_id"]) == user["username"]:
        return "self_approval"                      # neither the maker nor the person who gets the money
    if decision not in ("approve", "reject"):
        return "bad_decision"
    if decision == "reject" and not (reason or "").strip():
        return "reason_required"
    if _period_status(conn, a["target_period"]) != "open":
        return "period_locked"
    conn.execute("UPDATE hrm_pay_adjustments SET status=?, checker=?, decided_at=?, decision_reason=? WHERE id=?",
                 ("approved" if decision == "approve" else "rejected", user["username"], utcnow(),
                  (reason or "").strip()[:300] or None, adj_id))
    return None


def approved_adjustments(conn, period):
    """{employee_id: [kernel manual_adjustments dict]} for the period's approved items."""
    out = {}
    for a in conn.execute("SELECT * FROM hrm_pay_adjustments WHERE target_period=? AND status='approved' "
                          "ORDER BY id", (period,)).fetchall():
        out.setdefault(a["employee_id"], []).append({
            "id": a["id"], "code": f"{a['code']}{a['id']}", "label_ar": a["label"], "label_en": a["label"],
            "category": a["category"], "amount": Decimal(a["amount"]), "reason": a["reason"],
            "retro": bool(a["origin_period"]), "original_period": a["origin_period"] or "",
            "maker_id": a["maker"], "checker_id": a["checker"]})
    return out


def adjustments(conn, status=None):
    sql = ("SELECT a.*, p.employee_name, p.employee_code FROM hrm_pay_adjustments a "
           "JOIN prob_employees p ON p.id = a.employee_id")
    args = []
    if status:
        sql += " WHERE a.status=?"
        args.append(status)
    return [dict(r) for r in conn.execute(sql + " ORDER BY a.id DESC LIMIT 300", args).fetchall()]


# ---- penalties ------------------------------------------------------------------------
def add_penalty(conn, emp_id, period, days, reason, user):
    if _period_status(conn, period) != "open":
        return None, "period_locked" if _period_status(conn, period) else "no_period"
    if after_cutoff(conn, period):
        return None, "after_cutoff"
    if not _emp_ok(conn, emp_id):
        return None, "not_found"
    try:
        d = k.days(str(days).strip())
    except Exception:
        return None, "bad_amount"
    if d <= 0 or d > 30:
        return None, "bad_amount"
    if not (reason or "").strip():
        return None, "reason_required"
    pid = conn.execute("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, reason, status, maker, "
                       "created_at) VALUES (?,?,'manual',?,?,'pending',?,?)",
                       (emp_id, period, str(d), reason.strip()[:300], user["username"], utcnow())).lastrowid
    bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:pen:{pid}", "Penalty days to check",
                 f"Manual penalty for {period} waiting for a checker", "/hr/payroll/penalties",
                 exclude=(user["username"],))
    return pid, None


def decide_penalty(conn, pen_id, decision, user, reason=None):
    p = conn.execute("SELECT * FROM hrm_penalty_ledger WHERE id=? AND kind='manual'", (pen_id,)).fetchone()
    if not p:
        return "not_found"
    if p["status"] != "pending":
        return "not_pending"
    if p["maker"] == user["username"]:
        return "self_approval"
    if decision not in ("approve", "reject"):
        return "bad_decision"
    if _period_status(conn, p["period"]) != "open":
        return "period_locked"
    conn.execute("UPDATE hrm_penalty_ledger SET status=?, checker=? WHERE id=?",
                 ("approved" if decision == "approve" else "rejected", user["username"], pen_id))
    if decision == "reject":              # lane G: the disciplinary case it came from can be sent again
        from app.hrm.core.services import audit
        c = conn.execute("SELECT id, ref FROM hrm_er_cases WHERE penalty_id=?", (pen_id,)).fetchone()
        why = " ".join((reason or "").split())[:200]
        if c:
            conn.execute("UPDATE hrm_er_cases SET penalty_id=NULL, penalty_period=NULL, updated_at=? WHERE id=?",
                         (utcnow(), c["id"]))
            audit(conn, user, "hrm_er_penalty_rejected", f"{c['ref']}: penalty {pen_id} ({p['period']}) -> none")
        bell.to_users(conn, [p["maker"]], f"hrm:pay:pen:{pen_id}:rejected", "Penalty days rejected",
                      f"{c['ref'] if c else 'Manual penalty'} {p['period']}: " + (why or "no reason given"),
                      f"/hr/er/cases/{c['id']}" if c else "/hr/payroll/penalties")
    return None


def penalty_days_for(conn, period, prev_period):
    """{employee_id: Decimal} approved manual days this month + days carried from last month."""
    out = {}
    for r in conn.execute("SELECT employee_id, days FROM hrm_penalty_ledger WHERE (period=? AND kind='manual' "
                          "AND status='approved') OR (period=? AND kind='carried')",
                          (period, prev_period)).fetchall():
        out[r["employee_id"]] = out.get(r["employee_id"], ZERO) + Decimal(r["days"])
    return out


def post_penalty(conn, emp_id, period, trace, run_id, username):
    """At lock, once per employee and month: executed and carried days from the PENALTY line."""
    if conn.execute("SELECT id FROM hrm_penalty_ledger WHERE employee_id=? AND period=? AND kind='executed'",
                    (emp_id, period)).fetchone():
        return
    now = utcnow()
    for kind, key in (("executed", "executed_days"), ("carried", "carried_days")):
        d = Decimal(str(trace.get(key) or "0"))
        if kind == "executed" or d > 0:
            conn.execute("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, status, run_id, maker, "
                         "created_at) VALUES (?,?,?,?,'approved',?,?,?)",
                         (emp_id, period, kind, str(d), run_id, username, now))


def penalties(conn, period=None):
    sql = ("SELECT l.*, p.employee_name, p.employee_code FROM hrm_penalty_ledger l "
           "JOIN prob_employees p ON p.id = l.employee_id")
    args = []
    if period:
        sql += " WHERE l.period=?"
        args.append(period)
    return [dict(r) for r in conn.execute(sql + " ORDER BY l.period DESC, l.id DESC LIMIT 500", args).fetchall()]

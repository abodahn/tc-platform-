"""Adjustments / retro (BR-047, maker-checker) and the penalty-days ledger.

Adjustment: a one-off earning or deduction for a target period (open). A retro
adjustment also names the origin period, which must be locked or paid — the locked
run itself is never edited (Test FR-019). Only APPROVED items reach a calculation;
at lock they become 'applied' with the run id.

Penalties: manual penalty days (maker-checker) + the closed attendance month's
penalty days + days carried from last month feed the kernel's monthly cap
(P-PENALTY-CAP). At lock the executed and carried days are written once per month.
"""
import re
from decimal import Decimal

from app.db import utcnow
from app.hrm import contracts as k
from app.hrm.dbx import bulk_insert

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


def last_days(conn, upto=None, emp_id=None):
    """{employee_id: last working day}: the exits still being processed (pay stops on that day, the final
    settlement pays the rest) and the completed ones, unless the person was hired again since."""
    out = {r["employee_id"]: r["lwd"][:10] for r in conn.execute(
        "SELECT employee_id, lwd FROM hrm_exits WHERE status IN ('in_progress','approved') AND COALESCE(lwd,'')<>''"
        + (" AND employee_id=?" if emp_id else "") + " ORDER BY id", (emp_id,) if emp_id else ()).fetchall()}
    exited, hired = {}, {}
    for kind, found in (("exited", exited), ("hired", hired)):
        for e in k.events(conn, emp_id, kind, date_to=upto):
            found[e["employee_id"]] = max(found.get(e["employee_id"], ""), e["effective_date"])
    out.update((i, d) for i, d in exited.items() if hired.get(i, "") <= d)
    return out


def after_exit(conn, emp_id, period):
    """True for a month after the person's last working day: payroll never pays it, the settlement does."""
    d = last_days(conn, emp_id=emp_id).get(emp_id)
    return bool(d and period > d[:7])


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
    if after_exit(conn, emp_id, target):
        return None, "after_exit"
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
    if conn.execute("SELECT id FROM hrm_pay_adjustments WHERE employee_id=? AND target_period=? AND category=? "
                    "AND label=? AND amount=? AND status IN ('pending','approved')",
                    (emp_id, target, category, label[:120], str(amt))).fetchone():
        return None, "duplicate_entry"
    aid = conn.execute("INSERT INTO hrm_pay_adjustments (employee_id, target_period, origin_period, code, label, "
                       "category, amount, reason, evidence, status, maker, created_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                       (emp_id, target, origin or None, code, label[:120], category, str(amt), reason[:300],
                        (evidence or "").strip()[:200] or None, user["username"], utcnow())).lastrowid
    bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:adj:{aid}", "Payroll adjustment to check",
                 f"Adjustment for {target} waiting for a checker", "/hr/payroll/adjustments",
                 exclude=(user["username"],), also="hrm_pay_amounts_view")
    return aid, None


def _decision_error(conn, row, period, decision, reason, user):
    """The shared maker-checker rules of adjustments and manual penalties, or None. 'void' takes an
    approved item out again; a rejection or a void also works after the month is locked, for what the
    lock left behind."""
    if decision not in ("approve", "reject", "void"):
        return "bad_decision"
    if row["status"] != ("approved" if decision == "void" else "pending"):
        return "not_pending"
    if row["maker"] == user["username"] or bell.user_of_employee(conn, row["employee_id"]) == user["username"]:
        return "self_approval"                      # neither the maker nor the person it is about
    if decision != "approve" and not (reason or "").strip():
        return "reason_required"
    if decision == "approve" and _period_status(conn, period) != "open":
        return "period_locked"
    return None


_NEW_STATUS = {"approve": "approved", "reject": "rejected", "void": "void"}


def decide_adjustment(conn, adj_id, decision, reason, user):
    a = conn.execute("SELECT * FROM hrm_pay_adjustments WHERE id=?", (adj_id,)).fetchone()
    if not a:
        return "not_found"
    err = _decision_error(conn, a, a["target_period"], decision, reason, user)
    if err:
        return err
    conn.execute("UPDATE hrm_pay_adjustments SET status=?, checker=?, decided_at=?, decision_reason=? WHERE id=?",
                 (_NEW_STATUS[decision], user["username"], utcnow(), (reason or "").strip()[:300] or None, adj_id))
    return None


# ---- items nobody has decided: they stop the run until decided or moved --------------------------
def waiting(conn, period):
    """Pending adjustments, pending manual penalties and staged input batches of the month."""
    out = [dict(r, kind="adjustment") for r in conn.execute(
        "SELECT a.id, a.employee_id, p.employee_code, p.employee_name, a.label, a.maker FROM hrm_pay_adjustments a "
        "JOIN prob_employees p ON p.id=a.employee_id WHERE a.target_period=? AND a.status='pending' ORDER BY a.id",
        (period,)).fetchall()]
    out += [dict(r, kind="penalty") for r in conn.execute(
        "SELECT l.id, l.employee_id, p.employee_code, p.employee_name, l.reason AS label, l.maker "
        "FROM hrm_penalty_ledger l JOIN prob_employees p ON p.id=l.employee_id WHERE l.period=? AND l.kind='manual' "
        "AND l.status='pending' ORDER BY l.id", (period,)).fetchall()]
    out += [dict(r, kind="batch", employee_id=None, employee_code="", employee_name="") for r in conn.execute(
        "SELECT id, filename AS label, created_by AS maker FROM hrm_pay_batches WHERE period=? AND status='staged' "
        "ORDER BY id", (period,)).fetchall()]
    return out


def next_open_month(conn, period):
    """The month after `period`, past any month already locked or paid (it need not be opened yet)."""
    while True:
        y, m = (int(x) for x in period.split("-"))
        period = f"{y + m // 12:04d}-{m % 12 + 1:02d}"
        if _period_status(conn, period) not in ("locked", "paid"):
            return period


def move(conn, kind, item_id, user):
    """(old month, new month) or (None, error). Move an undecided item, or an approved one no run has
    used, to the next month; it waits for a checker there."""
    if kind == "batch":
        r = conn.execute("SELECT period, idempotency_key FROM hrm_pay_batches WHERE id=? AND status IN "
                         "('staged','approved')", (item_id,)).fetchone()
        if not r:
            return None, "not_pending"
        new = next_open_month(conn, r["period"])
        conn.execute("UPDATE hrm_pay_batches SET period=?, status='staged', checked_by=NULL, checked_at=NULL, "
                     "idempotency_key=? WHERE id=?", (new, f"{r['idempotency_key']}:{item_id}", item_id))
        conn.execute("UPDATE hrm_pay_inputs SET period=? WHERE batch_id=?", (new, item_id))
        return r["period"], new
    table, col, extra = (("hrm_pay_adjustments", "target_period", "") if kind == "adjustment"
                         else ("hrm_penalty_ledger", "period", " AND kind='manual'"))
    r = conn.execute(f"SELECT employee_id, status, {col} AS period FROM {table} WHERE id=? AND "
                     f"status IN ('pending','approved'){extra}", (item_id,)).fetchone()
    if not r:
        return None, "not_pending"
    if bell.user_of_employee(conn, r["employee_id"]) == user["username"]:
        return None, "self_approval"                # nobody puts off their own deduction
    if kind == "penalty" and r["status"] == "approved" and _period_status(conn, r["period"]) != "open":
        return None, "period_locked"                # already deducted: moving it would deduct it twice
    new = next_open_month(conn, r["period"])
    if after_exit(conn, r["employee_id"], new):
        return None, "after_exit"
    conn.execute(f"UPDATE {table} SET {col}=?, status='pending', checker=NULL, decided_at=NULL WHERE id=?", (new, item_id))
    return r["period"], new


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
def _case_covers(conn, ref, emp_id, d):
    """A closed employee-relations case of this employee whose final decision gives at least d days."""
    from app.hrm.er import services as ER
    c = conn.execute("SELECT * FROM hrm_er_cases WHERE ref=? AND employee_id=? AND status='closed'",
                     (ref, emp_id)).fetchone()
    return bool(c and d <= (ER.effective_days(c) or ZERO))


def add_penalty(conn, emp_id, period, days, reason, user, ref=None):
    """`ref` = the employee-relations case number, or the document a correction rests on. The ER module
    sends its case inside the reason ("ER case <ref>: ...")."""
    if _period_status(conn, period) != "open":
        return None, "period_locked" if _period_status(conn, period) else "no_period"
    if after_cutoff(conn, period):
        return None, "after_cutoff"
    if not _emp_ok(conn, emp_id):
        return None, "not_found"
    if after_exit(conn, emp_id, period):
        return None, "after_exit"
    try:
        d = k.days(str(days).strip())
    except Exception:
        return None, "bad_amount"
    if d <= 0 or d > 30:
        return None, "bad_amount"
    reason, ref = (reason or "").strip()[:300], (ref or "").strip()[:120]
    if not reason:
        return None, "reason_required"
    m = re.match(r"ER case (\S+):", reason)
    ref = ref or (m.group(1) if m else "")
    if len(ref) < 3:
        return None, "penalty_ref"
    is_case = ref.upper().startswith("ER-")
    if is_case:
        ref = ref.upper()
        if not _case_covers(conn, ref, emp_id, d):
            return None, "penalty_case"
    if conn.execute("SELECT id FROM hrm_penalty_ledger WHERE employee_id=? AND kind='manual' AND status IN "
                    "('pending','approved') AND ((period=? AND days=? AND reason=?) OR (?=1 AND doc_ref=?))",
                    (emp_id, period, str(d), reason, int(is_case), ref)).fetchone():
        return None, "duplicate_entry"             # one case is executed once, whatever the month
    pid = conn.execute("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, reason, doc_ref, status, "
                       "maker, created_at) VALUES (?,?,'manual',?,?,?,'pending',?,?)",
                       (emp_id, period, str(d), reason, ref, user["username"], utcnow())).lastrowid
    bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:pen:{pid}", "Penalty days to check",
                 f"Manual penalty for {period} waiting for a checker", "/hr/payroll/penalties",
                 exclude=(user["username"],))
    return pid, None


def decide_penalty(conn, pen_id, decision, user, reason=None):
    p = conn.execute("SELECT * FROM hrm_penalty_ledger WHERE id=? AND kind='manual'", (pen_id,)).fetchone()
    if not p:
        return "not_found"
    err = _decision_error(conn, p, p["period"], decision, reason, user)
    if not err and decision == "void" and _period_status(conn, p["period"]) != "open":
        err = "period_locked"                       # already deducted by the locked run
    if err:
        return err
    conn.execute("UPDATE hrm_penalty_ledger SET status=?, checker=?, decided_at=?, decision_reason=? WHERE id=?",
                 (_NEW_STATUS[decision], user["username"], utcnow(), (reason or "").strip()[:300] or None, pen_id))
    if decision != "approve":              # lane G: the disciplinary case it came from can be sent again
        from app.hrm.core.services import audit
        c = conn.execute("SELECT id, ref FROM hrm_er_cases WHERE penalty_id=?", (pen_id,)).fetchone()
        why = " ".join((reason or "").split())[:200]
        if c:
            conn.execute("UPDATE hrm_er_cases SET penalty_id=NULL, penalty_period=NULL, updated_at=? WHERE id=?",
                         (utcnow(), c["id"]))
            audit(conn, user, "hrm_er_penalty_rejected", f"{c['ref']}: penalty {pen_id} ({p['period']}) -> none")
        bell.to_users(conn, [p["maker"]], f"hrm:pay:pen:{pen_id}:{_NEW_STATUS[decision]}", "Penalty days rejected",
                      f"{c['ref'] if c else 'Manual penalty'} {p['period']}: " + (why or "no reason given"),
                      f"/hr/er/cases/{c['id']}" if c else "/hr/payroll/penalties")
    if decision != "reject":                       # the worker hears of every cut, and of its withdrawal
        title, msg = (("Penalty days recorded", f"{p['days']} penalty day(s) will be deducted from your pay of {p['period']}")
                      if decision == "approve" else
                      ("Penalty days withdrawn", f"{p['days']} penalty day(s) of {p['period']} will not be deducted"))
        bell.to_users(conn, [bell.user_of_employee(conn, p["employee_id"])],
                      f"hrm:pay:pen:{pen_id}:{decision}:{p['period']}", title, msg, "/hr/me/payslips")
    return None


def penalty_days_for(conn, period, prev_period):
    """{employee_id: Decimal} approved manual days this month + days carried from last month."""
    out = {}
    for r in conn.execute("SELECT employee_id, days FROM hrm_penalty_ledger WHERE (period=? AND kind='manual' "
                          "AND status='approved') OR (period=? AND kind='carried' AND status='approved')",
                          (period, prev_period)).fetchall():
        out[r["employee_id"]] = out.get(r["employee_id"], ZERO) + Decimal(r["days"])
    return out


def post_penalties(conn, period, rows, run_id, username):
    """At lock: [(employee_id, PENALTY line trace)] -> the executed and carried days, once per employee
    and month."""
    done = {r["employee_id"] for r in conn.execute(
        "SELECT employee_id FROM hrm_penalty_ledger WHERE period=? AND kind='executed'", (period,)).fetchall()}
    now, out = utcnow(), []
    for emp_id, trace in rows:
        for kind, key in (("executed", "executed_days"), ("carried", "carried_days")):
            d = Decimal(str(trace.get(key) or "0"))
            if emp_id not in done and (kind == "executed" or d > 0):
                out.append((emp_id, period, kind, str(d), "approved", run_id, username, now))
    bulk_insert(conn, "hrm_penalty_ledger", ("employee_id", "period", "kind", "days", "status", "run_id", "maker",
                                             "created_at"), out)


def penalties(conn, period=None, to=None, limit=500):
    """The register, newest first; `to` makes `period` the first month of a range."""
    sql = ("SELECT l.*, p.employee_name, p.employee_code FROM hrm_penalty_ledger l "
           "JOIN prob_employees p ON p.id = l.employee_id")
    args = []
    if period:
        sql += " WHERE l.period>=? AND l.period<=?"
        args += [period, to or period]
    return [dict(r) for r in conn.execute(sql + " ORDER BY l.period DESC, l.id DESC"
                                          + (f" LIMIT {int(limit)}" if limit else ""), args).fetchall()]

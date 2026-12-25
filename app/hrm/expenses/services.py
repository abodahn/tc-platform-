"""HR lane F — employee expense claims.

Ported from the HR package (app/modules/expenses): a draft with lines (category, amount,
date, receipt) -> submit -> approve / reject -> paid; summary and CSV export, lists scoped.
Changed here: approval runs on the HR workflow engine (pf_exp_claim: direct manager, then
Finance), categories carry an optional per-line limit (BLOCKED / not enforced until HR or
Finance confirm a value), receipts are uploaded files (PDF / PNG / JPEG, <= 5 MB, type taken
from the bytes), and an approved claim is settled either through payroll (to_payroll(): a
maker-checker payroll adjustment) or on a direct payment list.

Statuses: draft -> submitted -> approved -> to_payroll -> paid | approved -> paid (direct);
submitted -> rejected (the employee may copy it into a new draft) | withdrawn -> draft.
"""
import base64
import csv
import io

from decimal import Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as k, workflow as wf

from app.hrm.comp.common import (Err, audit, bell, can, employee, holders, int_in, iso_date, level, money_in, my_emp, run,
                                 scope_clause, today, username_of_employee)

MAX_BYTES = 5 * 1024 * 1024
STATUSES = ("draft", "submitted", "approved", "rejected", "to_payroll", "paid")
VIEW = ("hrm_exp_view", "hrm_exp_manage", "hrm_exp_approve")
ZERO = Decimal("0.00")


# ---- categories -------------------------------------------------------------------------
def categories(conn, active_only=False):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_exp_categories" + (" WHERE active=1" if active_only else "")
                                          + " ORDER BY id").fetchall()]


def save_category(user, cat_id, form):
    """HR / Finance set a category's per-line limit. A limit only binds once 'active' with a value
    and an effective date; 'blocked' = shown as awaiting confirmation, never enforced."""
    def go(conn):
        if not can(user, "hrm_exp_manage"):
            raise Err("hrm.exp.err.forbidden")
        c = conn.execute("SELECT * FROM hrm_exp_categories WHERE id=?", (cat_id,)).fetchone()
        if not c:
            raise Err("hrm.exp.err.not_found")
        raw = str(form.get("line_limit") or "").strip()
        lim = str(money_in(raw, "hrm.exp.err.amount")) if raw else None
        st = form.get("limit_status") or "blocked"
        if st not in ("blocked", "active"):
            raise Err("hrm.exp.err.state")
        frm = iso_date(form.get("limit_from"), code="hrm.exp.err.date")
        if st == "active" and (lim is None or not frm):
            raise Err("hrm.exp.err.limit_incomplete")
        conn.execute("UPDATE hrm_exp_categories SET name_ar=COALESCE(?, name_ar), name_tr=COALESCE(?, name_tr), "
                     "line_limit=?, limit_status=?, limit_from=?, receipt_required=?, active=?, updated_by=?, "
                     "updated_at=? WHERE id=?",
                     ((form.get("name_ar") or "").strip()[:80] or None, (form.get("name_tr") or "").strip()[:80] or None,
                      lim, st, frm, 1 if form.get("receipt_required") else 0, 1 if form.get("active") else 0,
                      user["username"], utcnow(), cat_id))
        audit(conn, user, "hrm_exp_category", f"{c['code']}: limit {lim} {st} from {frm}")
    return run(go)


def limit_of(cat, on):
    """The enforced per-line limit (Decimal) on `on`, or None."""
    if cat.get("limit_status") == "active" and cat.get("line_limit") and cat.get("limit_from") and cat["limit_from"] <= on:
        return Decimal(cat["line_limit"])
    return None


# ---- claims -----------------------------------------------------------------------------
def _claim(conn, cid):
    r = conn.execute("SELECT c.*, e.employee_code, e.employee_name, e.name_ar AS emp_ar, e.manager_employee_id "
                     "FROM hrm_exp_claims c JOIN prob_employees e ON e.id=c.employee_id WHERE c.id=?", (cid,)).fetchone()
    return dict(r) if r else None


def _own_draft(conn, user, cid):
    c = _claim(conn, cid)
    if not c or my_emp(conn, user) != c["employee_id"]:
        raise Err("hrm.exp.err.not_found")
    if c["status"] != "draft":
        raise Err("hrm.exp.err.not_draft")
    return c


def create(user, form):
    def go(conn):
        me = my_emp(conn, user)
        if not me:
            raise Err("hrm.exp.err.not_linked")
        title = (form.get("title") or "").strip()[:120]
        if not title:
            raise Err("hrm.exp.err.title")
        now = utcnow()
        cid = conn.execute("INSERT INTO hrm_exp_claims (employee_id, title, currency, total, status, note, created_by, "
                           "created_at, updated_at) VALUES (?,?,'EGP','0.00','draft',?,?,?,?)",
                           (me, title, (form.get("note") or "").strip()[:300] or None, user["username"], now,
                            now)).lastrowid
        conn.execute("UPDATE hrm_exp_claims SET ref=? WHERE id=?", (f"EXP-{cid:05d}", cid))
        return cid
    return run(go)


def _recompute(conn, cid):
    tot = sum((Decimal(r["amount"]) for r in conn.execute("SELECT amount FROM hrm_exp_lines WHERE claim_id=?",
                                                          (cid,)).fetchall()), ZERO)
    conn.execute("UPDATE hrm_exp_claims SET total=?, updated_at=? WHERE id=?", (str(k.money(tot)), utcnow(), cid))


def read_receipt(upload):
    """(name, mime, raw) from an uploaded receipt, or raises Err. The bytes decide the type."""
    from app.services.file_view import sniff
    raw = upload.read(MAX_BYTES + 1)
    if not raw:
        raise Err("hrm.exp.err.file_required")
    if len(raw) > MAX_BYTES:
        raise Err("hrm.exp.err.file_big")
    kind, mime = sniff(raw, upload.mimetype, upload.filename)
    if kind not in ("pdf", "image") or mime not in ("application/pdf", "image/png", "image/jpeg"):
        raise Err("hrm.exp.err.file_type")
    name = (upload.filename or "receipt").replace("\\", "/").rsplit("/", 1)[-1][:120]
    return name, mime, raw


def add_line(user, cid, form, upload=None):
    def go(conn):
        c = _own_draft(conn, user, cid)
        cat = conn.execute("SELECT * FROM hrm_exp_categories WHERE id=? AND active=1",
                           (int_in(form.get("category_id")),)).fetchone()
        if not cat:
            raise Err("hrm.exp.err.category")
        cat = dict(cat)
        amt = money_in(form.get("amount"), "hrm.exp.err.amount")
        day = iso_date(form.get("incurred_date"), required=True, code="hrm.exp.err.date")
        if day > today():
            raise Err("hrm.exp.err.future")
        lim = limit_of(cat, day)
        if lim is not None and amt > lim:
            raise Err("hrm.exp.err.over_limit")
        has_file = upload is not None and getattr(upload, "filename", "")
        rcpt = read_receipt(upload) if has_file else None
        now = utcnow()
        lid = conn.execute("INSERT INTO hrm_exp_lines (claim_id, category_id, description, amount, incurred_date, "
                           "created_at) VALUES (?,?,?,?,?,?)",
                           (cid, cat["id"], (form.get("description") or "").strip()[:200] or None, str(amt), day,
                            now)).lastrowid
        if rcpt:
            _store_receipt(conn, c, lid, rcpt, user)
        _recompute(conn, cid)
        return lid
    return run(go)


def _store_receipt(conn, c, line_id, rcpt, user):
    name, mime, raw = rcpt
    conn.execute("DELETE FROM hrm_exp_receipts WHERE line_id=?", (line_id,))
    conn.execute("INSERT INTO hrm_exp_receipts (claim_id, line_id, file_name, content_type, file_size, content_b64, "
                 "uploaded_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                 (c["id"], line_id, name, mime, len(raw), base64.b64encode(raw).decode(), user["username"], utcnow()))


def attach_receipt(user, cid, line_id, upload):
    def go(conn):
        c = _own_draft(conn, user, cid)
        if not conn.execute("SELECT id FROM hrm_exp_lines WHERE id=? AND claim_id=?", (line_id, cid)).fetchone():
            raise Err("hrm.exp.err.not_found")
        if upload is None or not getattr(upload, "filename", ""):
            raise Err("hrm.exp.err.file_required")
        _store_receipt(conn, c, line_id, read_receipt(upload), user)
    return run(go)


def remove_line(user, cid, line_id):
    def go(conn):
        _own_draft(conn, user, cid)
        if not (conn.execute("DELETE FROM hrm_exp_lines WHERE id=? AND claim_id=?", (line_id, cid)).rowcount or 0):
            raise Err("hrm.exp.err.not_found")
        conn.execute("DELETE FROM hrm_exp_receipts WHERE line_id=?", (line_id,))
        _recompute(conn, cid)
    return run(go)


def delete_draft(user, cid):
    def go(conn):
        _own_draft(conn, user, cid)
        for t in ("hrm_exp_receipts", "hrm_exp_lines"):
            conn.execute(f"DELETE FROM {t} WHERE claim_id=?", (cid,))
        conn.execute("DELETE FROM hrm_exp_claims WHERE id=?", (cid,))
    return run(go)


def submit(user, cid):
    conn = get_db()
    try:
        try:
            c = _own_draft(conn, user, cid)
        except Err as e:
            return e.code
        lines = lines_of(conn, cid)
        if not lines:
            return "hrm.exp.err.no_lines"
        if any(ln["receipt_required"] and not ln["receipt_id"] for ln in lines):
            return "hrm.exp.err.receipt_missing"
        for ln in lines:            # a limit confirmed since the line was added still binds
            lim = limit_of(ln, ln["incurred_date"])
            if lim is not None and Decimal(ln["amount"]) > lim:
                return "hrm.exp.err.over_limit"
        now = utcnow()
        if not (conn.execute("UPDATE hrm_exp_claims SET status='submitted', submitted_at=?, updated_at=? WHERE id=? "
                             "AND status='draft'", (now, now, cid)).rowcount or 0):
            return "hrm.exp.err.not_draft"
        conn.commit()
    finally:
        conn.close()
    try:
        inst = wf.start("pf_exp_claim", "employee", c["employee_id"], user, {"claim_id": cid,
                                                                             "employee_id": c["employee_id"]})
    except Exception:
        _set(cid, status="draft", submitted_at=None)
        raise

    def go(conn):
        conn.execute("UPDATE hrm_exp_claims SET wf_instance_id=? WHERE id=?", (inst["id"], cid))
        audit(conn, user, "hrm_exp_submit", c["ref"])
    run(go)
    return None


def _set(cid, **cols):
    def go(conn):
        conn.execute(f"UPDATE hrm_exp_claims SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                     list(cols.values()) + [cid])
    run(go)


def withdraw(user, cid):
    """The employee takes a submitted claim back while nobody has decided it yet (-> draft)."""
    conn = get_db()
    try:
        c = _claim(conn, cid)
        if not c or my_emp(conn, user) != c["employee_id"]:
            return "hrm.exp.err.not_found"
        if c["status"] != "submitted" or not c["wf_instance_id"]:
            return "hrm.exp.err.state"
        if conn.execute("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status IN ('done','rejected')",
                        (c["wf_instance_id"],)).fetchone():
            return "hrm.exp.err.decided"
    finally:
        conn.close()
    res = wf.cancel(c["wf_instance_id"], user, "withdrawn by the employee")
    return None if res["ok"] else ("hrm.exp.err.state" if res["error"] != "not_requester" else "hrm.exp.err.not_found")


def copy_rejected(user, cid):
    """A rejected claim is final; its lines (and receipts) start a new draft."""
    def go(conn):
        c = _claim(conn, cid)
        if not c or my_emp(conn, user) != c["employee_id"]:
            raise Err("hrm.exp.err.not_found")
        if c["status"] != "rejected":
            raise Err("hrm.exp.err.state")
        now = utcnow()
        new = conn.execute("INSERT INTO hrm_exp_claims (employee_id, title, currency, total, status, note, created_by, "
                           "created_at, updated_at) VALUES (?,?,'EGP',?,'draft',?,?,?,?)",
                           (c["employee_id"], c["title"][:120], c["total"], c["note"], user["username"], now,
                            now)).lastrowid
        conn.execute("UPDATE hrm_exp_claims SET ref=? WHERE id=?", (f"EXP-{new:05d}", new))
        for ln in conn.execute("SELECT * FROM hrm_exp_lines WHERE claim_id=? ORDER BY id", (cid,)).fetchall():
            lid = conn.execute("INSERT INTO hrm_exp_lines (claim_id, category_id, description, amount, incurred_date, "
                               "created_at) VALUES (?,?,?,?,?,?)", (new, ln["category_id"], ln["description"],
                                                                    ln["amount"], ln["incurred_date"], now)).lastrowid
            r = conn.execute("SELECT * FROM hrm_exp_receipts WHERE line_id=?", (ln["id"],)).fetchone()
            if r:
                conn.execute("INSERT INTO hrm_exp_receipts (claim_id, line_id, file_name, content_type, file_size, "
                             "content_b64, uploaded_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                             (new, lid, r["file_name"], r["content_type"], r["file_size"], r["content_b64"],
                              user["username"], now))
        return new
    return run(go)


# ---- workflow hooks -------------------------------------------------------------------
def _claim_of(conn, inst):
    r = conn.execute("SELECT * FROM hrm_exp_claims WHERE wf_instance_id=?", (inst["id"],)).fetchone()
    return dict(r) if r else None


def _pre(conn, inst, task, decision, user):
    c = _claim_of(conn, inst)
    if c and c["status"] != "submitted":
        return "hrm.exp.err.state"
    if task["step_key"] == "finance" and decision == "approve" and conn.execute(
            "SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key='manager' AND acted_by=?",
            (inst["id"], user["id"])).fetchone():
        return "hrm.exp.err.same_approver"      # two levels means two people
    return None


def _on_close(conn, inst, status, outcome):
    c = _claim_of(conn, inst)
    if not c:
        return
    now = utcnow()
    who = [username_of_employee(conn, c["employee_id"])]
    if status == "completed":
        conn.execute("UPDATE hrm_exp_claims SET status='approved', approved_at=?, updated_at=? WHERE id=?",
                     (now, now, c["id"]))
        bell(conn, who, f"hrm:exp:approved:{c['id']}", "Expense claim approved",
             f"{c['ref']} approved; Finance will settle it", f"/hr/me/expenses/{c['id']}")
        bell(conn, holders(conn, "hrm_exp_manage"), f"hrm:exp:settle:{c['id']}", "Expense claim to settle",
             f"{c['ref']} approved: send to payroll or pay directly", f"/hr/expenses/{c['id']}")
    elif status == "rejected":
        conn.execute("UPDATE hrm_exp_claims SET status='rejected', updated_at=? WHERE id=?", (now, c["id"]))
    else:                      # withdrawn by the employee: editable again
        conn.execute("UPDATE hrm_exp_claims SET status='draft', submitted_at=NULL, wf_instance_id=NULL, updated_at=? "
                     "WHERE id=?", (now, c["id"]))


wf.PRE_HOOKS["pf_exp_claim"] = _pre
wf.ON_CLOSE["pf_exp_claim"] = _on_close


def act(user, cid, task_id, decision, reason):
    conn = get_db()
    try:
        c = _claim(conn, cid)
        t = conn.execute("SELECT instance_id FROM hrm_wf_tasks WHERE id=?", (task_id,)).fetchone()
        if not c or not t or t["instance_id"] != c["wf_instance_id"]:
            return "hrm.exp.err.not_found"
    finally:
        conn.close()
    res = wf.act(task_id, user, decision, reason)
    return None if res["ok"] else res["error"]


# ---- settlement -----------------------------------------------------------------------
def _guard_settle(conn, user, cid, statuses=("approved",)):
    if not can(user, "hrm_exp_manage"):
        raise Err("hrm.exp.err.forbidden")
    c = _claim(conn, cid)
    if c and my_emp(conn, user) == c["employee_id"]:
        raise Err("hrm.exp.err.self")
    if not c or level(conn, user, employee(conn, c["employee_id"]), VIEW) != "hr":
        raise Err("hrm.exp.err.not_found")
    if c["status"] not in statuses:
        raise Err("hrm.exp.err.state")
    return c


def to_payroll(conn, claim, period, user):
    """THE payroll hand-off (lane C public API, no payroll internals touched): one approved claim
    becomes a pending EARNING adjustment for `period` in hrm_pay_adjustments, labelled with the
    claim reference. Payroll's own maker-checker approves it (the handing-off user is the maker
    and can never check it), the run pays it, and once its money is sent sync()
    then marks the claim paid. Code EXP_REIMB keeps it out of the income-tax base.
    Returns (adjustment_id, None) or (None, payroll error code). Inside the caller's transaction."""
    from app.hrm.payroll import ledgers
    return ledgers.add_adjustment(conn, claim["employee_id"], period, None, "EARNING",
                                  f"Expense reimbursement {claim['ref']}", claim["total"],
                                  f"Approved expense claim {claim['ref']}: {claim['title']}"[:300], claim["ref"], user,
                                  code="EXP_REIMB")


def left_to_pay(c):
    return Decimal(c["total"] or "0") - Decimal(c.get("advance_netted") or "0")


def _net_advance(conn, c, user):
    """Finance settles the claim: the trip's travel advance comes off first (lane I). Returns what is still
    to pay; zero means the advance covered it and the claim is closed here."""
    from app.hrm.travel.services import settle_advance
    left = left_to_pay(c)
    n = settle_advance(conn, c, left, user)
    if n:
        conn.execute("UPDATE hrm_exp_claims SET advance_netted=? WHERE id=?",
                     (str(Decimal(c.get("advance_netted") or "0") + n), c["id"]))
    if left - n <= 0:
        now = utcnow()
        conn.execute("UPDATE hrm_exp_claims SET status='paid', pay_method='advance', pay_period=NULL, paid_at=?, "
                     "paid_by=?, updated_at=? WHERE id=?", (now, user["username"], now, c["id"]))
        bell(conn, [username_of_employee(conn, c["employee_id"])], f"hrm:exp:paid:{c['id']}", "Expense claim paid",
             f"{c['ref']} was settled against your travel advance", f"/hr/me/expenses/{c['id']}")
        audit(conn, user, "hrm_exp_paid", f"{c['ref']} by the travel advance")
    return left - n


def send_to_payroll(user, cid, period):
    def go(conn):
        c = _guard_settle(conn, user, cid)
        p = str(period or "").strip()
        if len(p) != 7 or p[4] != "-" or not (p[:4] + p[5:]).isdigit():
            raise Err("hrm.exp.err.period")
        # claim the row first: a double click / a second settler finds it no longer 'approved'
        if not (conn.execute("UPDATE hrm_exp_claims SET status='to_payroll', pay_method='payroll', pay_period=?, "
                             "updated_at=? WHERE id=? AND status='approved'", (p, utcnow(), cid)).rowcount or 0):
            raise Err("hrm.exp.err.state")
        left = _net_advance(conn, c, user)
        if left <= 0:
            return None
        aid, err = to_payroll(conn, dict(c, total=str(left)), p, user)
        if err:
            raise Err(f"hrm.exp.err.pay_{err}" if err in ("period_locked", "after_cutoff", "no_period",
                                                             "after_exit") else "hrm.exp.err.payroll")
        conn.execute("UPDATE hrm_exp_claims SET pay_adjustment_id=? WHERE id=?", (aid, cid))
        bell(conn, [username_of_employee(conn, c["employee_id"])], f"hrm:exp:payroll:{cid}", "Expense claim",
             f"{c['ref']} will be paid with the {p} salary", f"/hr/me/expenses/{cid}")
        audit(conn, user, "hrm_exp_to_payroll", f"{c['ref']} -> {p} adjustment {aid}")
        return aid
    return run(go)


def mark_paid(user, cid, note):
    """Direct payment (cash / transfer outside payroll), recorded by Finance."""
    def go(conn):
        c = _guard_settle(conn, user, cid)
        now = utcnow()
        if not (conn.execute("UPDATE hrm_exp_claims SET status='paid', pay_method='direct', paid_at=?, paid_by=?, "
                             "pay_note=?, updated_at=? WHERE id=? AND status='approved'",
                             (now, user["username"], (note or "").strip()[:200] or None, now, cid)).rowcount or 0):
            raise Err("hrm.exp.err.state")
        if _net_advance(conn, c, user) <= 0:
            return
        bell(conn, [username_of_employee(conn, c["employee_id"])], f"hrm:exp:paid:{cid}", "Expense claim paid",
             f"{c['ref']} has been paid", f"/hr/me/expenses/{cid}")
        audit(conn, user, "hrm_exp_paid", c["ref"])
    return run(go)


def sync(conn):
    """Follow the payroll adjustments: applied and the run's money sent (not held) -> paid; rejected or
    voided by the payroll checker -> back to approved so Finance settles it another way; moved to
    another month -> the claim follows. Caller commits."""
    now = utcnow()
    for r in conn.execute("SELECT c.id, c.ref, c.employee_id, a.status AS a_status, a.decision_reason, a.run_id "
                          "FROM hrm_exp_claims c JOIN hrm_pay_adjustments a ON a.id=c.pay_adjustment_id "
                          "LEFT JOIN hrm_pay_runs r ON r.id=a.run_id "
                          "LEFT JOIN hrm_pay_run_emps x ON x.run_id=a.run_id AND x.employee_id=a.employee_id "
                          "WHERE c.status='to_payroll' AND (a.status IN ('rejected','void') OR (a.status='applied' "
                          "AND r.status IN ('disbursed','paid') AND (x.paid_at IS NOT NULL OR x.pay_channel IS NULL)))"
                          ).fetchall():
        if r["a_status"] == "applied":
            conn.execute("UPDATE hrm_exp_claims SET status='paid', paid_at=?, paid_by='payroll', pay_note=?, "
                         "updated_at=? WHERE id=?", (now, f"payroll run {r['run_id']}", now, r["id"]))
            bell(conn, [username_of_employee(conn, r["employee_id"])], f"hrm:exp:paid:{r['id']}",
                 "Expense claim paid", f"{r['ref']} was paid with your salary", f"/hr/me/expenses/{r['id']}")
        else:
            conn.execute("UPDATE hrm_exp_claims SET status='approved', pay_method=NULL, pay_period=NULL, "
                         "pay_adjustment_id=NULL, pay_note=?, updated_at=? WHERE id=?",
                         (("payroll: " + (r["decision_reason"] or "rejected"))[:200], now, r["id"]))
    conn.execute("UPDATE hrm_exp_claims SET pay_period=(SELECT a.target_period FROM hrm_pay_adjustments a WHERE "
                 "a.id=hrm_exp_claims.pay_adjustment_id) WHERE status='to_payroll' AND pay_adjustment_id IS NOT NULL "
                 "AND pay_period<>(SELECT a.target_period FROM hrm_pay_adjustments a WHERE a.id=hrm_exp_claims.pay_adjustment_id)")
    # the period locked while the adjustment was still pending / approved-after-the-calculation:
    # it will never be paid. Void it and give the claim back to Finance to settle again.
    for r in conn.execute("SELECT c.id, a.id AS aid FROM hrm_exp_claims c JOIN hrm_pay_adjustments a "
                          "ON a.id=c.pay_adjustment_id JOIN hrm_pay_periods p ON p.period=a.target_period "
                          "WHERE c.status='to_payroll' AND a.status IN ('pending','approved') "
                          "AND p.status IN ('locked','paid')").fetchall():
        conn.execute("UPDATE hrm_pay_adjustments SET status='rejected', decided_at=?, decision_reason=? "
                     "WHERE id=? AND status IN ('pending','approved')",
                     (now, "period locked before this adjustment was paid", r["aid"]))
        conn.execute("UPDATE hrm_exp_claims SET status='approved', pay_method=NULL, pay_period=NULL, "
                     "pay_adjustment_id=NULL, pay_note=?, updated_at=? WHERE id=?",
                     ("payroll: period locked before the adjustment was checked", now, r["id"]))


def _sync_safe():
    conn = get_db()
    try:
        sync(conn)
        conn.commit()
    except Exception:
        conn.rollback()          # payroll tables missing / locked: the list still shows
    finally:
        conn.close()


# ---- reading --------------------------------------------------------------------------
def lines_of(conn, cid):
    return [dict(r) for r in conn.execute(
        "SELECT l.*, c.code AS cat_code, c.name_en AS cat_en, c.name_ar AS cat_ar, c.name_tr AS cat_tr, "
        "c.receipt_required, c.line_limit, c.limit_status, c.limit_from, "
        "r.id AS receipt_id, r.file_name AS receipt_name, r.file_size AS receipt_size "
        "FROM hrm_exp_lines l JOIN hrm_exp_categories c ON c.id=l.category_id "
        "LEFT JOIN hrm_exp_receipts r ON r.line_id=l.id WHERE l.claim_id=? ORDER BY l.incurred_date, l.id",
        (cid,)).fetchall()]


def detail(user, cid):
    """The claim for its owner ('self'), the direct manager ('team') or expense HR/Finance ('hr'),
    else None. A draft is only ever visible to its owner."""
    _sync_safe()
    conn = get_db()
    try:
        c = _claim(conn, cid)
        if not c:
            return None
        lvl = level(conn, user, employee(conn, c["employee_id"]), VIEW)
        if not lvl and c["wf_instance_id"] and any(t["instance_id"] == c["wf_instance_id"]
                                                   for t in wf.pending_for(user)):
            lvl = "approver"        # e.g. the desk that decides without a list right: the task must open
        if not lvl or (c["status"] == "draft" and lvl != "self"):
            return None
        c["level"] = lvl
        c["lines"] = lines_of(conn, cid)
        if c["status"] == "approved":            # what Finance will really pay, and why
            from app.hrm.travel.services import advances_on_claim
            c["trips"] = advances_on_claim(conn, c, left_to_pay(c))
            c["to_pay"] = left_to_pay(c) - sum(a for _, _, a in c["trips"])
        return c
    finally:
        conn.close()


def receipt(user, cid, rid):
    c = detail(user, cid)
    if not c:
        return None
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_exp_receipts WHERE id=? AND claim_id=?", (rid, cid)).fetchone()
        if not r:
            return None
        if c["level"] != "self":
            audit(conn, user, "hrm_exp_receipt_view", f"{c['ref']} receipt {rid}")
            conn.commit()
        return r["file_name"], r["content_type"], base64.b64decode(r["content_b64"])
    finally:
        conn.close()


def mine(user):
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if not me:
            return None
        return [dict(r) for r in conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM hrm_exp_lines l WHERE l.claim_id=c.id) AS n_lines FROM hrm_exp_claims c "
            "WHERE c.employee_id=? ORDER BY c.id DESC LIMIT 200", (me,)).fetchall()]
    finally:
        conn.close()


def queue(user, f):
    """Expense HR / Finance: every non-draft claim in department scope. A direct manager (no
    expense permission): their reports' non-draft claims. f: status, q."""
    _sync_safe()
    conn = get_db()
    try:
        q = ("SELECT c.*, e.employee_code, e.employee_name, e.name_ar AS emp_ar, "
             "(SELECT COUNT(*) FROM hrm_exp_lines l WHERE l.claim_id=c.id) AS n_lines FROM hrm_exp_claims c "
             "JOIN prob_employees e ON e.id=c.employee_id WHERE c.status!='draft' ")
        if can(user, VIEW):
            sql, args = scope_clause(user, "e")
            q, args = q + f"AND {sql}", list(args)
        else:
            me = my_emp(conn, user)
            if not me:
                return []
            q, args = q + "AND e.manager_employee_id=?", [me]
        if f.get("status") in STATUSES:
            q += " AND c.status=?"
            args.append(f["status"])
        if f.get("q"):
            q += " AND (LOWER(c.ref) LIKE ? OR LOWER(c.title) LIKE ? OR LOWER(e.employee_code) LIKE ? " \
                 "OR LOWER(e.employee_name) LIKE ?)"
            args += [f"%{f['q'].lower()}%"] * 4
        return [dict(r) for r in conn.execute(q + " ORDER BY COALESCE(c.submitted_at, c.created_at) DESC, c.id DESC "
                                              "LIMIT 500", args).fetchall()]
    finally:
        conn.close()


def summarize(rows):
    out = {s: {"n": 0, "amount": ZERO} for s in STATUSES}
    for r in rows:
        out[r["status"]]["n"] += 1
        out[r["status"]]["amount"] += Decimal(r["total"] or "0")
    return out


def export_rows(user, f):
    """Queue rows for a CSV (the route gates hrm_data_export and audits)."""
    head = ["reference", "employee_code", "employee_name", "title", "currency", "total", "status",
            "submitted_at_utc", "approved_at_utc", "pay_method", "pay_period", "paid_at_utc"]
    rows = [[r["ref"], r["employee_code"], r["employee_name"], r["title"], r["currency"], r["total"], r["status"],
             r["submitted_at"] or "", r["approved_at"] or "", r["pay_method"] or "", r["pay_period"] or "",
             r["paid_at"] or ""] for r in queue(user, f)]
    return head, rows


def payment_list(user):
    """Approved claims waiting for a direct payment (not handed to payroll), one row each. The amount is
    what is left after the trip's travel advance."""
    from app.hrm.travel.services import advances_on_claim
    head = ["reference", "employee_code", "employee_name", "currency", "amount", "approved_at_utc"]
    claims, rows, conn = queue(user, {"status": "approved"}), [], get_db()
    try:
        for r in claims:
            left = left_to_pay(r)
            left -= sum(a for _, _, a in advances_on_claim(conn, r, left))
            if left > 0:
                rows.append([r["ref"], r["employee_code"], r["employee_name"], r["currency"], str(left),
                             r["approved_at"] or ""])
    finally:
        conn.close()
    return head, rows


def to_csv(head, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(head)
    for r in rows:
        # a cell starting with = + - @ (also after spaces) or a tab / CR would run as a formula in Excel
        w.writerow([("'" + str(v)) if (str(v)[:1] in ("\t", "\r") or str(v).lstrip()[:1] in ("=", "+", "-", "@"))
                    else v for v in r])
    return "﻿" + buf.getvalue()


def open_periods(conn):
    try:
        return [r["period"] for r in conn.execute("SELECT period FROM hrm_pay_periods WHERE status='open' "
                                                  "ORDER BY period").fetchall()]
    except Exception:
        conn.rollback()
        return []


# ---- cross-surface --------------------------------------------------------------------
def my_work_items(user):
    out = []
    if can(user, "hrm_exp_manage"):
        n = len(queue(user, {"status": "approved"}))
        if n:
            out.append(("hrm.exp.mw.settle", "Approved expense claims to settle", n, "/hr/expenses/queue?status=approved"))
    conn = get_db()
    try:
        me = my_emp(conn, user)
        n = me and conn.execute("SELECT COUNT(*) AS n FROM hrm_exp_claims WHERE employee_id=? AND status='draft'",
                                (me,)).fetchone()["n"]
    finally:
        conn.close()
    if n:
        out.append(("hrm.exp.mw.drafts", "My expense drafts not sent yet", n, "/hr/me/expenses"))
    return out


def search(user, q):
    conn = get_db()
    try:
        like = f"%{q.lower()}%"
        base = ("SELECT c.id, c.ref, c.title, c.status, c.employee_id FROM hrm_exp_claims c JOIN prob_employees e "
                "ON e.id=c.employee_id WHERE (LOWER(c.ref) LIKE ? OR LOWER(c.title) LIKE ?) ")
        me = my_emp(conn, user)
        out = []
        if me:
            out += [{"type": "expense_claim", "name": f"{r['ref']} · {r['title']}", "sub": r["status"],
                     "url": f"/hr/me/expenses/{r['id']}"} for r in conn.execute(
                base + "AND c.employee_id=? ORDER BY c.id DESC LIMIT 5", (like, like, me)).fetchall()]
        if can(user, VIEW):
            sql, args = scope_clause(user, "e")
            out += [{"type": "expense_claim", "name": f"{r['ref']} · {r['title']}", "sub": r["status"],
                     "url": f"/hr/expenses/{r['id']}"} for r in conn.execute(
                base + f"AND c.status!='draft' AND c.employee_id!=? AND {sql} ORDER BY c.id DESC LIMIT 5",
                [like, like, me or -1] + list(args)).fetchall()]
        return out
    finally:
        conn.close()

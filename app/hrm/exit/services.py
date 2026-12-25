"""P2.5 end of service (and the HR product's offboarding case / exit interview pages).

Workflow p25_exit (v2), subject 'exit', context employee_id:
  confirm_lwd (direct manager) -> clearance (Personnel: notice served?) ->
  parallel department sign-off clr_it / clr_assets / clr_finance / clr_production / clr_hr
  (each task clears its checklist item, or marks it not applicable) ->
  notice_deduction (Finance, only when notice was not served) -> settlement (Finance) ->
  assets_access (Personnel: SI cancelled, fingerprint/card revoked) ->
  hr_manager (decision; reject -> settlement) -> final_payment (Payroll, with the payment on
  record; reject -> settlement) -> Exit Completed (employment ended, leave balance paid out in the ledger, whatever was
  still open for the leaver closed).

The platform account closes at assets_access, or by the daily access_sweep the day after the last
working day, whichever is first; the leaver's open approvals move to their manager, else to HR.

Statutory money is NOT computed here: the EOS gratuity, the notice deduction amount and the
leave encashment rate await Legal / Finance (plan decision 12). The settlement uses the
payroll lane's engine when it exists (app.hrm.payroll_engine.settlement.final_settlement),
otherwise every amount line is an explicit BLOCKED placeholder.
"""
import json
import logging
from datetime import date
from decimal import Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.hrm.exit import pay_items
from app.security import user_has_permission

KINDS = ("resignation", "termination", "end_of_contract", "retirement", "death")
STATUSES = ("in_progress", "approved", "completed", "cancelled")
# (area, order, the workflow step that clears it)
AREAS = (("it", 1, "clr_it"), ("assets", 2, "clr_assets"), ("finance", 3, "clr_finance"),
         ("production", 4, "clr_production"), ("hr", 5, "clr_hr"))
STEP_AREA = {s: a for a, _, s in AREAS}
REASONS = ("exit_comp", "exit_career", "exit_mgmt", "exit_relocation", "exit_family", "exit_health",
           "exit_other")
REJOIN = ("yes", "no", "unsure")


def _visible_sql(user, conn):
    if user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage")):
        return S.dept_scope_sql(user, "e")         # users.scope_department, as on employee files
    me = wf._employee_of_user(conn, user["id"])
    return "(x.employee_id=? OR e.manager_employee_id=? OR x.requested_by_id=?)", [me or -1, me or -1, user["id"]]


def create(user, form, self_service=False):
    """HR (hrm_exit_manage) opens any kind; an employee only their own resignation.
    Returns (exit_id, None) or (None, error)."""
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        emp_id = me if self_service else S.to_int(form.get("employee_id"))
        emp = S.get_employee(conn, emp_id or 0)
        if not emp:
            return None, "hrm.exit.err.no_employee"
        kind = "resignation" if self_service else form.get("kind")
        if kind not in KINDS:
            return None, "hrm.exit.err.kind"
        if self_service:
            if emp_id != me:
                return None, "hrm.exit.err.forbidden"
        elif not user_has_permission(user, "hrm_exit_manage") or me == emp_id \
                or not _in_dept_scope(conn, user, emp_id):
            return None, "hrm.exit.err.forbidden"
        if S.status_of(emp) != "active":
            return None, "hrm.exit.err.not_active"
        if conn.execute("SELECT 1 FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved')",
                        (emp_id,)).fetchone():
            return None, "hrm.exit.err.open"
        try:
            # an employee cannot backdate their own notice: self-service notice is today
            notice = S.today().isoformat() if self_service else (S.iso(form.get("notice_date"))
                                                                 or S.today().isoformat())
            lwd = S.iso(form.get("lwd"), required=True)
        except S.Err as e:
            return None, e.code
        if kind == "death":                       # the day of death: no notice, and never a future day
            if lwd > S.today().isoformat():
                return None, "hrm.exit.err.death_future"
            notice = lwd
        if lwd < notice:
            return None, "hrm.exit.err.lwd_before_notice"
        if _before_hire(conn, emp_id, lwd):
            return None, "hrm.exit.err.lwd_before_hire"
        now = utcnow()
        xid = conn.execute(
            "INSERT INTO hrm_exits (employee_id, kind, reason, notice_date, lwd, status, requested_by, requested_by_id, "
            "created_at, updated_at) VALUES (?,?,?,?,?, 'in_progress', ?,?,?,?)",
            (emp_id, kind, (form.get("reason") or "").strip()[:500] or None, notice, lwd,
             user.get("username"), user["id"], now, now)).lastrowid
        conn.execute("UPDATE hrm_exits SET reference=? WHERE id=?", (f"EX-{lwd[:4]}-{xid:05d}", xid))
        for area, order, _ in AREAS:
            conn.execute("INSERT INTO hrm_clearance_items (exit_id, area, ord, status) VALUES (?,?,?,'pending')",
                         (xid, area, order))
        sync_custody(conn, {"id": xid, "employee_id": emp_id})
        S.audit(conn, user, "hrm_exit_open", f"{emp['employee_code']}: {kind}, lwd {lwd}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    inst = None
    try:
        inst = wf.start("p25_exit", "exit", xid, user, {"employee_id": emp_id, "kind": kind})
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_exits SET wf_instance_id=? WHERE id=?", (inst["id"], xid))
            conn.commit()
        finally:
            conn.close()
    except Exception:           # no workflow behind it: an open exit would block every retry
        conn = get_db()
        try:
            conn.rollback()
            conn.execute("UPDATE hrm_exits SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), xid))
            if inst:
                _cancel_instance(conn, inst["id"], user.get("username"), "exit not opened")
            conn.commit()
        finally:
            conn.close()
        raise
    return xid, None


def _before_hire(conn, emp_id, lwd):
    r = conn.execute("SELECT hire_date, joining_date FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return lwd < ((r["hire_date"] or r["joining_date"] or "")[:10])


def sync_custody(conn, x):
    """The return list follows the custody on the employee file: what he still holds is added as pending, what
    the file already got back is returned here too. Safe to repeat; the caller commits."""
    now = utcnow()
    conn.execute("INSERT OR IGNORE INTO hrm_exit_assets (exit_id, item, tag, qty, status, note, custody_id, created_by, created_at) "
                 "SELECT ?, c.item, c.tag, c.qty, 'pending', c.note, c.id, 'system', ? FROM hrm_custody c WHERE c.employee_id=? "
                 "AND c.returned_on IS NULL AND NOT EXISTS (SELECT 1 FROM hrm_exit_assets a WHERE a.exit_id=? AND a.custody_id=c.id)",
                 (x["id"], now, x["employee_id"], x["id"]))
    conn.execute("UPDATE hrm_exit_assets SET status='returned', done_by=(SELECT c.returned_by FROM hrm_custody c WHERE "
                 "c.id=hrm_exit_assets.custody_id), done_at=? WHERE exit_id=? AND status='pending' AND custody_id IN "
                 "(SELECT id FROM hrm_custody WHERE employee_id=? AND returned_on IS NOT NULL)", (now, x["id"], x["employee_id"]))


def notice_rule():
    st = wf._settings()
    raw = (st.get("p25_notice_days") or "").strip()
    days = int(raw) if raw.isdigit() else None
    return {"days": days, "effective_from": st.get("p25_notice_effective_from") or "",
            "status": st.get("p25_rules_status") or "blocked", "confirmed_by": st.get("p25_rules_confirmed_by") or ""}


def notice_info(x):
    """Days of notice given vs the rule. 'required' / 'short' are None while the rule is BLOCKED or
    not yet in force on the notice date. Resignation: the days the employee owes; Personnel's
    'notice served' tick wins and 'waived' says how many days it forgave. Termination: the days
    the COMPANY owes (p25_employer_notice_days); no tick forgives those."""
    rule = notice_rule()
    given = (date.fromisoformat(x["lwd"]) - date.fromisoformat(x["notice_date"])).days if x.get("lwd") else None
    if x["kind"] == "termination":
        raw = (wf._settings().get("p25_employer_notice_days") or "").strip()
        rule["days"] = int(raw) if raw.isdigit() else None
    in_force = (rule["status"] == "confirmed" and rule["days"] is not None
                and (not rule["effective_from"] or (x.get("notice_date") or "") >= rule["effective_from"]))
    required = rule["days"] if in_force else None
    short, waived = None, 0
    if required is not None and given is not None and x["kind"] in ("resignation", "termination"):
        short = max(required - given, 0)
        if x["kind"] == "resignation" and x.get("notice_served"):
            short, waived = 0, short
    return {"given": given, "required": required, "short": short, "waived": waived, "rule": rule,
            "served": None if short is None else short == 0}


def _engine():
    try:
        from app.hrm.payroll_engine import settlement as eng      # lane C, when merged
        return getattr(eng, "final_settlement", None)
    except Exception:
        return None


def other_lines(conn, xid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_exit_lines WHERE exit_id=? ORDER BY id", (xid,))]


def settlement(conn, x):
    """The final-settlement worksheet. Known: leave balance days, notice days short.
    Amounts come from the payroll engine or stay BLOCKED (never invented here)."""
    lwd = x["lwd"]
    leave_days = k.leave_balance(conn, x["employee_id"], "annual", lwd)
    try:                                   # lane J: only the part of the exit year's accrual earned
        from app.hrm.payroll_engine.settlement import payable_leave_days
        leave_days = payable_leave_days(conn, x["employee_id"], lwd)
    except ImportError:
        pass
    ni = notice_info(x)
    eng = _engine()
    if eng:
        try:
            res = eng(conn, employee_id=x["employee_id"], last_working_day=lwd, kind=x["kind"],
                      notice_short_days=ni["short"], leave_days=leave_days, other=other_lines(conn, x["id"]))
            if isinstance(res, dict) and res.get("lines") is not None:
                return dict(res, source="engine", leave_days=str(leave_days), notice=ni)
        except Exception:        # never a settlement with a piece missing: the step refuses the placeholder
            conn.rollback()
            logging.getLogger(__name__).exception("final settlement of exit %s failed", x.get("id"))
    blocked = "BLOCKED: needs Legal / Finance confirmation"
    lines = [
        {"code": "leave_encashment", "days": str(leave_days), "amount": None, "blocked": blocked},
        {"code": "eos_gratuity", "days": None, "amount": None, "blocked": blocked},
        {"code": "notice_deduction", "days": None if ni["short"] is None else str(ni["short"]),
         "amount": None, "blocked": blocked},
        {"code": "final_salary", "days": None, "amount": None, "blocked": "payroll engine (lane C) not available"},
        {"code": "advances", "days": None, "amount": None, "blocked": "payroll engine (lane C) not available"},
    ]
    return {"source": "placeholder", "lines": lines, "complete": False, "leave_days": str(leave_days),
            "notice": ni, "currency": "EGP"}


def blocked_error(ws):
    """None, or why this worksheet has no total: only the salary is missing (HR enters it), or a rule is."""
    from app.hrm.payroll_engine.settlement import B_SALARY
    if ws and ws.get("complete"):
        return None
    why = {ln["blocked"] for ln in (ws or {}).get("lines", ()) if ln.get("blocked")}
    return "hrm.exit.err.no_salary" if why == {B_SALARY} else "hrm.exit.err.rules_blocked"


def approval_error(conn, x, paying=False):
    """Why the stored settlement cannot be approved, or paid (`paying`), now. A figure something has moved since
    (a loan repaid, a claim netted, a payroll item changed) goes back to Finance."""
    if paying:
        if open_reports(conn, x["employee_id"]):
            return "hrm.exit.err.team_open"           # nobody is left reporting to someone who is gone
        if _assets_pending(conn, x):
            return "hrm.exit.err.assets_pending"
    ws = json.loads(x["settlement_json"]) if x.get("settlement_json") else None
    err = blocked_error(ws) or pay_items.error(conn, x)      # never finalise on a BLOCKED formula
    if err:
        return err
    fresh = settlement(conn, x)
    if fresh["source"] != "engine":
        return "hrm.exit.err.settle_failed"

    def key(s):
        return s.get("total"), s.get("leave_days"), [ln.get("items") for ln in s["lines"] if ln["code"] == "advances"]
    return "hrm.exit.err.stale" if key(fresh) != key(ws) else None


def _assets_pending(conn, x):
    sync_custody(conn, x)
    return bool(conn.execute("SELECT 1 FROM hrm_exit_assets WHERE exit_id=? AND status='pending'", (x["id"],)).fetchone())


def _exit_row(conn, inst):
    if inst["subject_type"] != "exit":
        return None
    r = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (inst["subject_id"],)).fetchone()
    return dict(r) if r else None


def _close_access(conn, emp_id, by, reason, xid=None):
    """Disable the leaver's account, end its sessions and hand over every open step that waits for them,
    about themselves or about anybody else. Safe to repeat. True when this call is the one that closed it."""
    r = conn.execute("SELECT user_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    uid = r and r["user_id"]
    if not uid:
        return False
    n = conn.execute("UPDATE users SET is_active=0, session_epoch=COALESCE(session_epoch,0)+1 WHERE id=? "
                     "AND is_active=1", (uid,)).rowcount or 0
    if n and xid:
        conn.execute("UPDATE hrm_exits SET access_closed_at=? WHERE id=?", (utcnow(), xid))
    move = getattr(wf, "reassign_tasks", None)          # the leaver's manager when there is one, else HR
    if move:
        move(conn, uid, reason, by, to_user_id=wf._manager_of(conn, emp_id))
    return bool(n)


def access_sweep():
    """Daily: an exit still in clearance after its last working day no longer keeps the account
    open. A resignation whose last day the manager has not confirmed yet is left alone."""
    conn = get_db()
    try:
        n = 0
        for x in conn.execute(
                "SELECT x.id, x.employee_id, x.reference, x.lwd FROM hrm_exits x WHERE x.status IN ('in_progress','approved') "
                "AND x.lwd<? AND x.access_closed_at IS NULL AND (x.kind<>'resignation' OR EXISTS (SELECT 1 FROM "
                "hrm_wf_tasks t WHERE t.instance_id=x.wf_instance_id AND t.step_key='confirm_lwd' AND t.status='done'))",
                (S.today().isoformat(),)).fetchall():
            if _close_access(conn, x["employee_id"], "system", f"last working day passed ({x['reference']})", x["id"]):
                S.audit(conn, {"username": "system"}, "hrm_exit_access_closed", f"{x['reference']}: lwd {x['lwd']}")
                n += 1
        conn.commit()
        return {"closed": n}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def open_reports(conn, emp_id):
    """The active employees who still report to the leaver."""
    return [dict(r) for r in conn.execute(
        f"SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE e.manager_employee_id=? "
        f"AND e.id<>? AND COALESCE(e.is_deleted,0)=0 AND {S.ACTIVE_SQL} ORDER BY e.employee_code", (emp_id, emp_id))]


def complete(conn, x, user):
    """Exit Completed: the employment ends on the last working day."""
    emp = dict(conn.execute("SELECT * FROM prob_employees WHERE id=?", (x["employee_id"],)).fetchone())
    lwd = x["lwd"]
    by = (user or {}).get("username")
    why = f"employee exited ({x['reference']})"
    _close_access(conn, emp["id"], by, why)      # before the file closes: the hand-over needs the manager
    conn.execute("UPDATE prob_employees SET employment_status='exited', active=0, exit_date=?, updated_at=? "
                 "WHERE id=?", (lwd, utcnow(), emp["id"]))
    conn.execute("UPDATE hrm_assignments SET valid_to=? WHERE employee_id=? AND valid_to IS NULL", (lwd, emp["id"]))
    conn.execute("UPDATE hrm_salaries SET valid_to=? WHERE employee_id=? AND (valid_to IS NULL OR valid_to>?)",
                 (lwd, emp["id"], lwd))                     # payroll stops after the last day
    conn.execute("UPDATE hrm_contracts SET status='ended', updated_at=? WHERE employee_id=? AND status='active'",
                 (utcnow(), emp["id"]))
    _end_leave(conn, emp["id"], lwd, user)
    # pay the days on the worksheet the HR Manager approved, not a fresh balance
    ws = json.loads(x["settlement_json"]) if x.get("settlement_json") else {}
    approved = ws.get("leave_days")
    bal = k.days(approved) if approved not in (None, "") else k.leave_balance(conn, emp["id"], "annual", lwd)
    if bal > 0:
        k.leave_entry(conn, emp["id"], "annual", "payout", bal, lwd, ref=f"exit:{x['id']}", by=by)
    # ---- lane J: the settlement's advance / loan recovery is posted, so no later run deducts it again ----
    from app.hrm.payroll import advances as ADV
    from app.hrm.payroll_engine.settlement import advance_recovery
    items = next((ln["items"] for ln in ws.get("lines", ()) if ln["code"] == "advances" and "items" in ln), None)
    for adv_id, amt in (advance_recovery(conn, emp["id"], lwd) if items is None else items):
        conn.execute("INSERT OR IGNORE INTO hrm_advance_ledger (advance_id, entry_type, amount, period, run_id, "
                     "created_by, created_at) VALUES (?,'exit_settlement',?,?,NULL,?,?)",
                     (adv_id, str(-Decimal(str(amt))), lwd[:7], by, utcnow()))
        if ADV.outstanding(conn, adv_id) <= 0:
            conn.execute("UPDATE hrm_advances SET status='settled', closed_at=? WHERE id=?", (utcnow(), adv_id))
    # ---- end lane J ----
    pay_items.close(conn, x, user)
    k.add_event(conn, emp["id"], "exited", lwd, ref=f"exit:{x['id']}", by=by)
    # nothing that was still open for the leaver goes on without them: an unpaid advance, a job change
    # (in review, or approved for a later date), a time request, a benefit
    ADV.cancel_unpaid(conn, emp["id"], by, why)
    for ch in conn.execute("SELECT id, wf_instance_id FROM hrm_changes WHERE employee_id=? AND "
                           "status IN ('in_review','approved')", (emp["id"],)).fetchall():
        conn.execute("UPDATE hrm_changes SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), ch["id"]))
        if ch["wf_instance_id"]:
            _cancel_instance(conn, ch["wf_instance_id"], by, why)
    from app.hrm.time import requests as TR
    for r in conn.execute("SELECT id, wf_instance_id FROM hrm_time_requests WHERE employee_id=? AND status='pending'",
                          (emp["id"],)).fetchall():
        TR._finish(conn, r["id"], "cancelled", by)          # releases the days it held
        if r["wf_instance_id"]:
            _cancel_instance(conn, r["wf_instance_id"], by, why)
    conn.execute("UPDATE hrm_ben_enrolments SET status='terminated', end_date=?, updated_by=?, updated_at=? "
                 "WHERE employee_id=? AND status IN ('pending','enrolled')", (lwd, by, utcnow(), emp["id"]))
    conn.execute("UPDATE hrm_exits SET status='completed', completed_at=?, updated_at=? WHERE id=?",
                 (utcnow(), utcnow(), x["id"]))
    S.audit(conn, user, "hrm_exit_completed", f"{emp['employee_code']}: lwd {lwd}")
    from app.hrm.exit.people_close import close_people_records      # reviews, training, raises, policy lists
    close_people_records(conn, emp["id"], lwd, user)


def _end_leave(conn, emp_id, lwd, user):
    """Approved leave stops on the last working day: the days after it go back to the balance (the settlement
    already counted them), a leave that had not started is cancelled."""
    from app.hrm.payroll_engine.settlement import untaken_leave
    from app.hrm.time import ledger as L
    by, now = (user or {}).get("username"), utcnow()
    for u in untaken_leave(conn, emp_id, lwd):
        for (src, y), n in u["back"].items():
            L.entry(conn, emp_id, src, "adjust", n, max(u["from_date"], f"{y}-01-01"), f"{u['ref']}:exit{L.REVERSE}", by)
        cut = u["from_date"] <= lwd
        if cut:
            conn.execute("UPDATE ppl_leave SET to_date=?, days=? WHERE id=?", (lwd, float(u["days"]), u["id"]))
            conn.execute("UPDATE hrm_time_requests SET to_date=?, days=?, updated_at=? WHERE id=? AND status='approved'",
                         (lwd, str(u["days"]), now, u["hrm_request_id"]))
        else:
            conn.execute("UPDATE ppl_leave SET status='cancelled', decided_at=?, balance_applied=0 WHERE id=?", (now, u["id"]))
            conn.execute("UPDATE hrm_time_requests SET status='cancelled', updated_at=? WHERE id=? AND status='approved'",
                         (now, u["hrm_request_id"]))
        S.audit(conn, user, "hrm_exit_close", f"employee {emp_id}: leave {u['id']}: "
                + (f"last day {u['to_date']} -> {lwd}" if cut else "approved -> cancelled"))


def _cancel_instance(conn, inst_id, by, reason):
    now = utcnow()
    conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'", (inst_id,))
    conn.execute("UPDATE hrm_wf_instances SET status='cancelled', outcome='cancelled', current_step='end', "
                 "closed_at=?, updated_at=? WHERE id=? AND status='open'", (now, now, inst_id))
    wf._log(conn, inst_id, "end:cancelled", by, None, "end", reason)


def p25_hook(conn, inst, ctx, step, decision, user, data):
    x = _exit_row(conn, inst)
    if not x:
        return None
    if wf._employee_of_user(conn, user["id"]) == x["employee_id"]:
        return "hrm.exit.err.self"      # segregation of duties on every step, not only decisions
    now = utcnow()
    today = S.today().isoformat()
    if decision == "approve":
        if step == "confirm_lwd" and not x.get("lwd"):
            return "hrm.exit.err.lwd"
        if step == "clearance":
            served = 1 if ctx.get("notice_served") else 0
            waived, why = notice_info(dict(x, notice_served=served))["waived"], None
            if waived:            # ticking 'served' on a short notice forgives money: say why
                t = conn.execute("SELECT reason FROM hrm_wf_tasks WHERE instance_id=? AND step_key='clearance' "
                                 "AND status='done' ORDER BY id DESC LIMIT 1", (inst["id"],)).fetchone()
                why = ((t and t["reason"]) or "").strip()[:500]
                if not why:
                    return "hrm.exit.err.waive_reason"
                S.audit(conn, user, "hrm_exit_notice_waived", f"{x['reference']}: {waived} days: {why[:200]}")
            conn.execute("UPDATE hrm_exits SET notice_served=?, notice_waive_reason=?, updated_at=? WHERE id=?",
                         (served, why, now, x["id"]))
        if step == "clr_hr" and open_reports(conn, x["employee_id"]):
            return "hrm.exit.err.team_open"           # nobody is left reporting to someone who is gone
        # ---- HR lane J: item-by-item returns and the hand-over list gate their department's sign-off ----
        # 'not applicable' never waives a listed item: each one is returned / lost / waived first
        if step in ("clr_assets", "assets_access") and _assets_pending(conn, x):
            return "hrm.exit.err.assets_pending"
        if step == "clr_production" and conn.execute(
                "SELECT 1 FROM hrm_exit_kt WHERE exit_id=? AND status='pending'", (x["id"],)).fetchone():
            return "hrm.exit.err.kt_pending"
        if step in ("hr_manager", "final_payment"):
            err = approval_error(conn, x, paying=step == "final_payment")
            if err:
                return err
        # ---- end lane J ----
        if step in STEP_AREA:
            na = bool((data or {}).get("not_applicable"))
            conn.execute("UPDATE hrm_clearance_items SET status=?, cleared_by=?, cleared_at=? WHERE exit_id=? "
                         "AND area=?", ("not_applicable" if na else "cleared", user.get("username"), now,
                                        x["id"], STEP_AREA[step]))
        if step == "settlement" and x["lwd"] > today:
            return "hrm.exit.err.settle_before_lwd"   # the worksheet is final only after the last day
        if step == "settlement" and conn.execute(
                "SELECT 1 FROM hrm_time_requests WHERE employee_id=? AND kind='leave' AND status='pending' AND from_date<=?",
                (x["employee_id"], x["lwd"])).fetchone():
            return "hrm.exit.err.leave_pending"       # it holds days: paid out or taken, but decided first
        err = pay_items.error(conn, x) if step == "settlement" else None
        if err:
            return err
        if step in ("notice_deduction", "settlement"):
            ws = settlement(conn, dict(x, notice_served=1 if ctx.get("notice_served") else 0))
            if ws["source"] != "engine":
                return "hrm.exit.err.settle_failed"
            conn.execute("UPDATE hrm_exits SET settlement_json=?, updated_at=? WHERE id=?",
                         (json.dumps(ws, default=str), now, x["id"]))
        if step == "assets_access":
            if conn.execute("SELECT 1 FROM hrm_clearance_items WHERE exit_id=? AND status='pending'",
                            (x["id"],)).fetchone():
                return "hrm.exit.err.clearance_open"
            if x["lwd"] > today:
                return "hrm.exit.err.lwd_future"      # the employee still clocks in until the last day
            if not x.get("revoked_json"):              # a second pass (HR Manager sent back) keeps the record
                n = S.cancel_statutory(conn, x["employee_id"], x["lwd"], user)
                emp = conn.execute("SELECT fingerprint_id, card_no FROM prob_employees WHERE id=?",
                                   (x["employee_id"],)).fetchone()
                conn.execute("UPDATE prob_employees SET fingerprint_id=NULL, card_no=NULL, updated_at=? WHERE id=?",
                             (now, x["employee_id"]))
                conn.execute("UPDATE hrm_exits SET revoked_json=?, updated_at=? WHERE id=?",
                             (json.dumps({"statutory_cancelled": n, "fingerprint": bool(emp and emp["fingerprint_id"]),
                                          "card": bool(emp and emp["card_no"]), "by": user.get("username"),
                                          "at": now}), now, x["id"]))
            _close_access(conn, x["employee_id"], user.get("username"), f"access revoked ({x['reference']})", x["id"])
        if step == "hr_manager":
            conn.execute("UPDATE hrm_exits SET status='approved', updated_at=? WHERE id=?", (now, x["id"]))
        if step == "final_payment":
            if x["lwd"] > today:
                return "hrm.exit.err.lwd_future"
            due = json.loads(x["settlement_json"])["total"]
            if Decimal(due) != 0 and x.get("pay_amount") != due:
                return "hrm.exit.err.pay_missing"     # paid / collected / waived / claimed: on record first
            complete(conn, x, user)
            rq = conn.execute("SELECT username FROM users WHERE id=?", (inst["requester_user_id"],)).fetchone()
            if rq:
                S.bell(conn, "Exit completed", f"{x['reference']} — exit completed", f"/hr/exits/{x['id']}",
                       f"hrm:exit:{x['id']}:done:{rq['username']}", rq["username"])
    elif step in ("hr_manager", "final_payment"):    # back to Finance: what was recorded against the old total is void
        if x.get("pay_outcome"):
            S.audit(conn, user, "hrm_exit_payment", f"{x['reference']}: {x['pay_outcome']} {x.get('pay_method') or ''} "
                    f"{x.get('pay_date') or ''} {x.get('pay_ref') or ''} -> - (sent back to the settlement)")
        conn.execute("UPDATE hrm_exits SET status='in_progress', pay_outcome=NULL, pay_amount=NULL, pay_method=NULL, "
                     "pay_date=NULL, pay_ref=NULL, pay_note=NULL, payee=NULL, paid_by=NULL, paid_at=NULL, updated_at=? "
                     "WHERE id=?", (now, x["id"]))
    return None


wf.HOOKS["p25_exit"] = p25_hook


def can_interview(user):
    """Exit interview, survey and insights: HR only. Finance (no hrm_core_view) and the ER desk (no
    exit rights of its own) hold hrm_sensitive_view for other pages, not for why people leave."""
    return (user_has_permission(user, "hrm_sensitive_view") and user_has_permission(user, "hrm_core_view")
            and user_has_permission(user, ("hrm_exit_manage", "hrm_exit_approve")))


def can_cancel(user):
    """Withdrawing is an HR act (Finance holds hrm_exit_manage for its own steps only)."""
    return user_has_permission(user, "hrm_exit_manage") and user_has_permission(user, "hrm_core_view")


def cancel(user, xid, reason):
    """HR withdraws an exit (e.g. resignation taken back) before access is revoked. After
    'Revoke access' the SI, fingerprint and card are gone, so the exit runs to its end."""
    reason = (reason or "").strip()
    if not reason:
        return "hrm.exit.err.reason"
    if not can_cancel(user):
        return "hrm.exit.err.forbidden"
    conn = get_db()
    try:
        x = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (xid,)).fetchone()
        if not x or x["status"] not in ("in_progress", "approved"):
            return "hrm.exit.err.closed"
        if x["revoked_json"]:
            return "hrm.exit.err.revoked"
        if not _in_dept_scope(conn, user, x["employee_id"]) or \
                wf._employee_of_user(conn, user["id"]) == x["employee_id"]:
            return "hrm.exit.err.forbidden"
        now = utcnow()
        conn.execute("UPDATE hrm_exits SET status='cancelled', updated_at=? WHERE id=?", (now, xid))
        if x["access_closed_at"]:                 # the sweep closed it for this exit: they stay, so it opens
            conn.execute("UPDATE users SET is_active=1 WHERE id=(SELECT user_id FROM prob_employees WHERE id=?)",
                         (x["employee_id"],))
        if x["wf_instance_id"]:
            _cancel_instance(conn, x["wf_instance_id"], user.get("username"), reason)
        S.audit(conn, user, "hrm_exit_cancel", f"{x['reference']}: {reason[:200]}")
        conn.commit()
        return None
    finally:
        conn.close()


def _in_dept_scope(conn, user, emp_id):
    sql, args = S.dept_scope_sql(user, "e")
    return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone())


def set_lwd(user, xid, lwd):
    """The direct manager, on their open 'confirm last working day' step, may move the date."""
    try:
        lwd = S.iso(lwd, required=True)
    except S.Err as e:
        return e.code
    conn = get_db()
    try:
        x = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (xid,)).fetchone()
        if not x or x["status"] != "in_progress":
            return "hrm.exit.err.closed"
        if wf._employee_of_user(conn, user["id"]) == x["employee_id"] or not any(
                t["instance_id"] == x["wf_instance_id"] and t["step_key"] == "confirm_lwd" for t in wf.pending_for(user)):
            return "hrm.exit.err.forbidden"
        death = x["kind"] == "death"
        if death and lwd > S.today().isoformat():
            return "hrm.exit.err.death_future"
        if lwd < x["notice_date"] and not death:
            return "hrm.exit.err.lwd_before_notice"
        if _before_hire(conn, x["employee_id"], lwd):
            return "hrm.exit.err.lwd_before_hire"
        conn.execute("UPDATE hrm_exits SET lwd=?, notice_date=?, updated_at=? WHERE id=?",
                     (lwd, lwd if death else x["notice_date"], utcnow(), xid))
        S.audit(conn, user, "hrm_exit_lwd", f"{x['reference']}: {x['lwd']} -> {lwd}")
        conn.commit()
        return None
    finally:
        conn.close()


def listing(user, f, lang="en"):
    conn = get_db()
    try:
        sql, args = _visible_sql(user, conn)
        where = [sql]
        if f.get("status") in STATUSES:
            where.append("x.status=?")
            args.append(f["status"])
        if f.get("kind") in KINDS:
            where.append("x.kind=?")
            args.append(f["kind"])
        q = (f.get("q") or "").strip()
        if q:
            where.append("(LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?) "
                         "OR LOWER(COALESCE(x.reference,'')) LIKE LOWER(?))")
            args += [f"%{q}%"] * 3
        rows = conn.execute(
            "SELECT x.*, e.employee_code, e.employee_name, e.name_ar, "
            "(SELECT COUNT(*) FROM hrm_clearance_items c WHERE c.exit_id=x.id AND c.status<>'pending') AS cleared, "
            "(SELECT step_key FROM hrm_wf_tasks t WHERE t.instance_id=x.wf_instance_id AND t.status='open' "
            "ORDER BY t.id LIMIT 1) AS open_step "
            "FROM hrm_exits x JOIN prob_employees e ON e.id=x.employee_id WHERE " + " AND ".join(where)
            + " ORDER BY x.id DESC LIMIT 300", args).fetchall()
        return [dict(r, display_name=(r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"]),
                     areas=len(AREAS)) for r in rows]
    finally:
        conn.close()


def detail(user, xid, lang="en"):
    conn = get_db()
    try:
        sql, args = _visible_sql(user, conn)
        r = conn.execute("SELECT x.* FROM hrm_exits x JOIN prob_employees e ON e.id=x.employee_id "
                         f"WHERE x.id=? AND {sql}", [xid] + args).fetchone()
        if not r:
            r = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (xid,)).fetchone()
            if not r or not any(t["instance_id"] == r["wf_instance_id"] for t in wf.pending_for(user)):
                return None
        x = dict(r)
        x["emp"] = S.get_employee(conn, x["employee_id"], lang)
        x["items"] = [dict(i) for i in conn.execute("SELECT * FROM hrm_clearance_items WHERE exit_id=? ORDER BY ord",
                                                    (xid,))]
        x["notice"] = notice_info(x)
        x["is_self"] = wf._employee_of_user(conn, user["id"]) == x["employee_id"]
        x["my_tasks"] = [t for t in wf.pending_for(user) if t["instance_id"] == x["wf_instance_id"]]
        # whoever acts on a step (Payroll's final payment) sees the worksheet; the leaver only once approved
        hr_view = (user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage")) or bool(x["my_tasks"])) \
            and not x["is_self"]
        stored = json.loads(x["settlement_json"]) if x.get("settlement_json") else None
        x["at_step"] = {r["step_key"] for r in conn.execute(
            "SELECT step_key FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", (x["wf_instance_id"] or 0,))}
        if x["is_self"]:
            x["settlement"] = stored if x["status"] in ("approved", "completed") else None
        elif hr_view:         # while Finance still prepares it, today's figures; then what was sent for approval
            x["settlement"] = settlement(conn, x) if not stored or x["at_step"] & {"notice_deduction", "settlement"} \
                else stored
        else:
            x["settlement"] = None
        x["show_amounts"] = x["is_self"] or user_has_permission(user, "hrm_pay_amounts_view")
        x["hr_view"] = hr_view
        x["revoked"] = json.loads(x["revoked_json"]) if x.get("revoked_json") else None
        x["can_interview"] = hr_view and can_interview(user) and x["kind"] != "death"
        if x["can_interview"]:
            iv = conn.execute("SELECT * FROM hrm_exit_interviews WHERE exit_id=? ORDER BY id DESC LIMIT 1",
                              (xid,)).fetchone()
            x["interview"] = dict(iv) if iv else None
        return x
    finally:
        conn.close()


def save_interview(user, xid, form):
    if not can_interview(user):
        return "hrm.exit.err.forbidden"
    code = form.get("reason_code")
    if code not in REASONS:
        return "hrm.exit.err.reason_code"
    conn = get_db()
    try:
        x = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (xid,)).fetchone()
        if not x or x["kind"] == "death":
            return "hrm.exit.err.not_found"
        if wf._employee_of_user(conn, user["id"]) == x["employee_id"] or not _in_dept_scope(conn, user, x["employee_id"]):
            return "hrm.exit.err.forbidden"
        conn.execute("INSERT INTO hrm_exit_interviews (exit_id, employee_id, reason_code, would_rejoin, comment, "
                     "captured_by, created_at) VALUES (?,?,?,?,?,?,?)",
                     (xid, x["employee_id"], code, form.get("would_rejoin") if form.get("would_rejoin") in REJOIN
                      else None, (form.get("comment") or "").strip()[:1000] or None, user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_exit_interview", f"{x['reference']}")    # the reason itself is not audited
        conn.commit()
        return None
    finally:
        conn.close()


def insights(user, lang="en"):
    """Exit reasons and trends — confidential (can_interview), inside users.scope_department."""
    conn = get_db()
    try:
        sql, args = S.dept_scope_sql(user, "e")
        rows = [dict(r) for r in conn.execute(
            "SELECT x.id, x.kind, x.lwd, x.status, e.hire_date, e.joining_date, e.dept_id, "
            "d.name_en AS d_en, d.name_ar AS d_ar, d.name_tr AS d_tr, e.department, "
            "(SELECT reason_code FROM hrm_exit_interviews i WHERE i.exit_id=x.id ORDER BY i.id DESC LIMIT 1) AS reason, "
            "(SELECT would_rejoin FROM hrm_exit_interviews i WHERE i.exit_id=x.id ORDER BY i.id DESC LIMIT 1) AS rejoin "
            "FROM hrm_exits x JOIN prob_employees e ON e.id=x.employee_id "
            f"LEFT JOIN hrm_departments d ON d.id=e.dept_id WHERE x.status<>'cancelled' AND {sql}", args)]
    finally:
        conn.close()

    def count(key):
        out = {}
        for r in rows:
            v = key(r)
            if v is not None:
                out[v] = out.get(v, 0) + 1
        total = sum(out.values())
        return sorted(({"key": a, "n": b, "pct": round(b * 100 / total) if total else 0} for a, b in out.items()),
                      key=lambda x: -x["n"])

    def tenure(r):
        start = r.get("hire_date") or r.get("joining_date")
        if not start or not r.get("lwd"):
            return None
        try:
            yrs = (date.fromisoformat(r["lwd"]) - date.fromisoformat(start[:10])).days / 365.25
        except ValueError:
            return None
        return "lt1" if yrs < 1 else "1to3" if yrs < 3 else "3to5" if yrs < 5 else "gt5"

    return {"total": len(rows),
            "with_reason": sum(1 for r in rows if r["reason"]),
            "reasons": count(lambda r: r["reason"]),
            "kinds": count(lambda r: r["kind"]),
            "depts": count(lambda r: S.label(r, "d", lang) or r.get("department") or "-")[:12],
            "tenure": count(tenure),
            "rejoin": count(lambda r: r["rejoin"]),
            "months": sorted(count(lambda r: (r["lwd"] or "")[:7] or None), key=lambda x: x["key"])[-12:]}

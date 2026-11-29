"""Monthly payroll runs (PPTX P2.3) on the ported kernel.

  create_run -> calculate (draft, any number of times) -> 'calculate' task done
  -> payroll_manager -> hr_manager -> finance_budget -> factory_manager|ceo
  (every reject goes back to calculate) -> lock (SHA-256, guards, no blocked rule)
  -> disburse (bank / cash from the LOCKED run) -> payslips -> paid.

Inputs come only from the shared contracts (app/hrm/contracts.py): salary of
record, the CLOSED attendance month, the leave ledger through unpaid days, plus
this lane's approved input batches, adjustments, advances and penalties.

Connections: on PostgreSQL get_db() is one shared connection per request and the
workflow engine commits it, so every function here commits its own writes BEFORE it
calls workflow.start / workflow.act, and the p23 hook below never commits.
"""
import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal

from app.db import get_db, log_audit, utcnow
from app.hrm import contracts as k, workflow as wf
from app.hrm.payroll_engine import gl_export, guards, params
from app.hrm.payroll_engine.calculator import NON_TAXABLE_EARNINGS, EmployeeRunInput, calculate as kcalc

from . import advances, inputs as pin, ledgers, rules as R
from .constants import INPUT_CODES, OT_CATEGORIES, VARIANCE_FLAG_PCT

ZERO = Decimal("0")


def now_cairo():
    from app.timefmt import now_local
    return now_local().date()


# ---- periods --------------------------------------------------------------------
def bounds(period):
    y, m = (int(x) for x in period.split("-"))
    first = date(y, m, 1)
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return first, last


def add_months(period, n):
    y, m = (int(x) for x in period.split("-"))
    i = y * 12 + (m - 1) + n
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def valid_period(p):
    try:
        y, m = (int(x) for x in str(p).split("-"))
        return 2000 <= y <= 2100 and 1 <= m <= 12 and len(str(p)) == 7
    except Exception:
        return False


def open_period(conn, period, cutoff, user):
    if not valid_period(period):
        return None, "bad_period"
    if conn.execute("SELECT id FROM hrm_pay_periods WHERE period=?", (period,)).fetchone():
        return None, "duplicate"
    if cutoff:
        try:
            cutoff = date.fromisoformat(cutoff).isoformat()
        except ValueError:
            return None, "bad_date"
    pid = conn.execute("INSERT INTO hrm_pay_periods (period, status, cutoff_date, created_by, created_at) "
                       "VALUES (?,'open',?,?,?)", (period, cutoff or None, user["username"], utcnow())).lastrowid
    return pid, None


def periods(conn):
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_periods ORDER BY period DESC").fetchall()]
    for p in rows:
        p["attendance_closed"] = k.closed_totals(conn, p["period"]) is not None
        p["runs"] = [dict(r) for r in conn.execute(
            "SELECT id, version, status, totals_json, sha256 FROM hrm_pay_runs WHERE period=? ORDER BY id DESC",
            (p["period"],)).fetchall()]
        for r in p["runs"]:
            r["totals"] = json.loads(r["totals_json"] or "{}")
    return rows


# ---- run creation / calculation -----------------------------------------------------
def create_run(period, user):
    """(run_id, None) or (None, error). Starts the P2.3 workflow on the new run."""
    conn = get_db()
    try:
        p = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
        if not p:
            return None, "no_period"
        if p["status"] != "open":
            return None, "period_locked"
        if conn.execute("SELECT id FROM hrm_pay_runs WHERE period=? AND status!='cancelled'",
                        (period,)).fetchone():
            return None, "run_exists"
        if k.closed_totals(conn, period) is None:
            return None, "attendance_open"
        rid = conn.execute("INSERT INTO hrm_pay_runs (period, version, status, maker_user_id, created_by, "
                           "created_at) VALUES (?,0,'draft',?,?,?)",
                           (period, user["id"], user["username"], utcnow())).lastrowid
        err = _calculate(conn, rid, user)
        if err:
            conn.rollback()
            return None, err
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    inst = wf.start("p23_payroll", "pay_run", rid, user, {"period": period, "run_id": rid})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_pay_runs SET wf_instance_id=? WHERE id=?", (inst["id"], rid))
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_create", f"run {rid} period {period}")
    return rid, None


def recalculate(run_id, user):
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        if run["status"] != "draft":
            return "not_draft"
        err = _calculate(conn, run_id, user)
        if err:
            conn.rollback()
            return err
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_recalc", f"run {run_id}")
    return None


def _population(conn, first, last):
    """[(employee row, termination_date | None, hire_date | None)] paid in the period."""
    exited = {}
    for e in k.events(conn, kind="exited", date_to=last):
        exited[e["employee_id"]] = e["effective_date"]
    hired = {e["employee_id"]: e["effective_date"] for e in k.events(conn, kind="hired", date_to=last)}
    out = []
    for e in conn.execute("SELECT * FROM prob_employees WHERE COALESCE(is_deleted,0)=0 ORDER BY employee_code"
                          ).fetchall():
        e = dict(e)
        term = exited.get(e["id"])
        if term and term < first.isoformat():
            continue                                  # left before the month
        if (e.get("employment_status") or "") == "draft":
            continue                                  # file not activated yet (P2.1)
        if not term and not e.get("active", 1):
            continue
        hire = hired.get(e["id"]) or e.get("hire_date") or e.get("joining_date")
        if hire and str(hire)[:10] > last.isoformat():
            continue                                  # joins after the month
        out.append((e, term, str(hire)[:10] if hire else None))
    return out


def _gl_account(coa, code, category):
    if code == gl_export.EMPLOYER_SI_CODE:
        return coa.employer_si_expense
    return coa.component_accounts.get(code, coa.category_default.get(category, coa.category_default["DEDUCTION"]))


def _calculate(conn, run_id, user):
    """Draft: replace the run's lines with a fresh calculation. Never commits."""
    run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    period = run["period"]
    first, last = bounds(period)
    totals = k.closed_totals(conn, period)
    if totals is None:
        return "attendance_open"
    rules = R.in_force(conn, last)
    snap = R.snapshot(rules)
    batch = pin.approved_inputs(conn, period)
    adjs = ledgers.approved_adjustments(conn, period)
    due = advances.due_for_period(conn, period)
    pen = ledgers.penalty_days_for(conn, period, add_months(period, -1))
    prev = _prev_nets(conn, period)
    coa = gl_export._effective_coa(period)
    version = (run["version"] or 0) + 1
    issues, lines, emps = [], [], []
    tot = {"employees": 0, "gross": ZERO, "deductions": ZERO, "net": ZERO, "employer_cost": ZERO,
           "excluded": 0, "prev_net": ZERO}
    with params.overlay(R.overlay(rules), reset=True):
        for e, term, hire in _population(conn, first, last):
            eid, code = e["id"], e["employee_code"]
            on = min(last.isoformat(), term) if term else last.isoformat()
            sal = k.salary_on(conn, eid, on)
            basic = sal.pop("basic", None)
            if not basic:
                tot["excluded"] += 1
                issues.append({"severity": "Warning", "code": "NO-SALARY", "employee_code": code,
                               "message": "no salary of record on the period end - not paid"})
                continue
            emp_issues = []
            if any(v["currency"] != "EGP" for v in [basic, *sal.values()]):
                emp_issues.append({"severity": "Critical", "code": "CURRENCY", "employee_code": code,
                                   "message": "salary not in EGP"})
            att = totals.get(eid)
            if att is None:
                att = {"absent_days": ZERO, "unpaid_leave_days": ZERO, "penalties_days": ZERO,
                       "late_minutes": 0, "ot_minutes": {}}
                emp_issues.append({"severity": "Warning", "code": "NO-ATTENDANCE", "employee_code": code,
                                   "message": "no closed attendance totals for this employee"})
            kw = {"absence_days": att["absent_days"], "unpaid_days": att["unpaid_leave_days"],
                  "late_hours": Decimal(att["late_minutes"]) / 60,
                  "penalty_days": att["penalties_days"] + pen.get(eid, ZERO),
                  "incentives_from_source": True}
            for cat, minutes in att["ot_minutes"].items():
                f = OT_CATEGORIES.get(str(cat).lower())
                if not f:
                    emp_issues.append({"severity": "Critical", "code": "OT-CATEGORY", "employee_code": code,
                                       "message": f"unknown overtime category {cat!r}"})
                    continue
                kw[f] = kw.get(f, ZERO) + Decimal(minutes) / 60
            for c, val in batch.get(eid, {}).items():
                f = INPUT_CODES[c][0]
                kw[f] = kw.get(f, ZERO) + val
            if hire and hire[:7] == period:
                kw["join_day"] = int(hire[8:10])
            if term and term[:7] == period:
                kw["termination_day"] = int(term[8:10])
            if e.get("insurance_wage") not in (None, ""):
                kw["insurance_salary"] = k.money(str(e["insurance_wage"]))
            d = due.get(eid)
            if d:
                kw["loan_installment"], kw["loan_balance"] = d["installment"], d["balance"]
            manual = [{"code": "ALW_" + comp.upper()[:16], "label_ar": comp, "label_en": comp,
                       "category": "EARNING", "amount": v["amount"], "reason": "salary of record"}
                      for comp, v in sorted(sal.items()) if v["amount"] > 0]
            manual += [dict(a) for a in adjs.get(eid, [])]
            kw["manual_adjustments"] = manual
            r = kcalc(EmployeeRunInput(employee_id=code, period=period, basic_salary=basic["amount"], **kw),
                      run_version=version)
            for i in guards.check_run(r):
                emp_issues.append({"severity": i.severity, "code": i.code, "employee_code": code,
                                   "message": i.message})
            pn = prev.get(eid)
            var = (r.net - pn) if pn is not None else None
            emps.append((run_id, eid, code, str(r.total_earnings), str(r.total_deductions), str(r.net),
                         str(r.net_before_floor), None if pn is None else str(pn),
                         None if var is None else str(var), r.fingerprint,
                         json.dumps(emp_issues), json.dumps({
                             "adjustments": [a["id"] for a in adjs.get(eid, [])],
                             "advances": [x[0] for x in d["items"]] if d else [],
                             "basic": str(basic["amount"])})))
            for c in r.components:
                lines.append((run_id, eid, c.code, c.label_ar, c.label_en, c.category, str(c.amount),
                              c.rule_id, ",".join(c.param_refs), c.status, c.blocked_by, int(c.counts_to_net),
                              json.dumps(c.trace, default=str, ensure_ascii=False),
                              _gl_account(coa, c.code, c.category),
                              int(c.category in ("EARNING", "ADJUSTMENT") and c.code not in NON_TAXABLE_EARNINGS)))
                if c.code == gl_export.EMPLOYER_SI_CODE:
                    tot["employer_cost"] += c.amount
            issues += emp_issues
            tot["employees"] += 1
            tot["gross"] += r.total_earnings
            tot["deductions"] += r.total_deductions
            tot["net"] += r.net
            tot["prev_net"] += pn or ZERO
    conn.execute("DELETE FROM hrm_pay_lines WHERE run_id=?", (run_id,))
    conn.execute("DELETE FROM hrm_pay_run_emps WHERE run_id=?", (run_id,))
    conn.executemany("INSERT INTO hrm_pay_run_emps (run_id, employee_id, employee_code, gross, deductions, net, "
                     "net_before_floor, prev_net, variance, fingerprint, issues_json, inputs_json) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", emps)
    conn.executemany("INSERT INTO hrm_pay_lines (run_id, employee_id, code, label_ar, label_en, category, amount, "
                     "rule_id, param_refs, status, blocked_by, counts_to_net, trace_json, gl_account, taxable) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", lines)
    used = R.used_keys(r[8] for r in lines if r[11])
    tot = {key: (str(k.money(v)) if isinstance(v, Decimal) else v) for key, v in tot.items()}
    tot["blocked_rules"] = R.blocked_used(snap, used) if lines else []
    tot["used_rules"] = sorted(used) if lines else []
    tot["critical"] = sum(1 for i in issues if i["severity"] == "Critical")
    conn.execute("UPDATE hrm_pay_runs SET version=?, rules_json=?, totals_json=?, issues_json=?, calculated_at=?, "
                 "sha256=NULL WHERE id=?",
                 (version, json.dumps(snap, default=str), json.dumps(tot), json.dumps(issues), utcnow(), run_id))
    return None


def _prev_nets(conn, period):
    r = conn.execute("SELECT id FROM hrm_pay_runs WHERE period=? AND status IN ('locked','disbursed','paid') "
                     "ORDER BY id DESC LIMIT 1", (add_months(period, -1),)).fetchone()
    if not r:
        return {}
    return {x["employee_id"]: Decimal(x["net"]) for x in conn.execute(
        "SELECT employee_id, net FROM hrm_pay_run_emps WHERE run_id=?", (r["id"],)).fetchall()}


# ---- SHA-256 -------------------------------------------------------------------------
def run_sha(conn, run_id):
    """Canonical hash of what a run pays: period, version, the rule versions it used and
    every line. Lines are sorted, so storage order never changes the hash."""
    run = conn.execute("SELECT period, version, rules_json FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    lines = sorted((r["employee_code"], r["code"], r["category"], r["amount"], r["counts_to_net"],
                    r["status"] or "", r["blocked_by"] or "") for r in conn.execute(
        "SELECT e.employee_code, l.code, l.category, l.amount, l.counts_to_net, l.status, l.blocked_by "
        "FROM hrm_pay_lines l JOIN hrm_pay_run_emps e ON e.run_id=l.run_id AND e.employee_id=l.employee_id "
        "WHERE l.run_id=?", (run_id,)).fetchall())
    rules = {key: [v.get("version"), v.get("status"), v.get("value")]
             for key, v in json.loads(run["rules_json"] or "{}").items()}
    blob = json.dumps({"period": run["period"], "version": run["version"], "rules": rules, "lines": lines},
                      sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---- lock ---------------------------------------------------------------------------------
def lock_check(conn, run):
    """[] when the run may be locked, else the reasons (i18n-able codes)."""
    out = []
    if run["status"] != "approved":
        out.append("not_approved")
    tot = json.loads(run["totals_json"] or "{}")
    if tot.get("critical"):
        out.append("critical_issues")
    snap = json.loads(run["rules_json"] or "{}")
    # a used version blocked since the calculation counts too (status read live, by key + version)
    blocked = set(tot.get("blocked_rules") or [])
    for key in tot.get("used_rules") or []:
        v = (snap.get(key) or {}).get("version")
        r = conn.execute("SELECT status FROM hrm_pay_rules WHERE rule_key=? AND version=?", (key, v)).fetchone()
        if r and r["status"] == "blocked":
            blocked.add(key)
    if blocked:
        out.append("blocked_rules")
    return out


def lock(run_id, user):
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        why = lock_check(conn, run)
        if why:
            return why[0]
        sha = run_sha(conn, run_id)
        now = utcnow()
        if not (conn.execute("UPDATE hrm_pay_runs SET status='locked', sha256=?, locked_by=?, locked_at=? "
                             "WHERE id=? AND status='approved'", (sha, user["username"], now, run_id)).rowcount or 0):
            conn.rollback()
            return "not_approved"
        conn.execute("UPDATE hrm_pay_periods SET status='locked', locked_at=? WHERE period=?", (now, run["period"]))
        for e in conn.execute("SELECT employee_id, inputs_json FROM hrm_pay_run_emps WHERE run_id=?",
                              (run_id,)).fetchall():
            meta = json.loads(e["inputs_json"] or "{}")
            for aid in meta.get("adjustments", []):
                conn.execute("UPDATE hrm_pay_adjustments SET status='applied', run_id=? WHERE id=? "
                             "AND status='approved'", (run_id, aid))
        for ln in conn.execute("SELECT employee_id, code, amount, trace_json FROM hrm_pay_lines WHERE run_id=? "
                               "AND code IN ('LOAN','PENALTY') AND counts_to_net=1", (run_id,)).fetchall():
            if ln["code"] == "LOAN":
                advances.apply_repayment(conn, ln["employee_id"], run["period"], Decimal(ln["amount"]),
                                         run_id, user["username"])
            else:
                ledgers.post_penalty(conn, ln["employee_id"], run["period"], json.loads(ln["trace_json"]),
                                     run_id, user["username"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_lock", f"run {run_id} sha256 {sha}")
    return None


def cancel(run_id, user):
    """A draft run, or an approved one that can no longer be locked (a rule it used was
    blocked afterwards), is withdrawn; a new run may then be created for the period."""
    conn = get_db()
    try:
        run = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return "not_found"
        if run["status"] not in ("draft", "approved"):
            return "not_draft"
        now = utcnow()
        conn.execute("UPDATE hrm_pay_runs SET status='cancelled' WHERE id=?", (run_id,))
        if run["wf_instance_id"]:
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'",
                         (run["wf_instance_id"],))
            conn.execute("UPDATE hrm_wf_instances SET status='cancelled', outcome='cancelled', current_step='end', "
                         "closed_at=?, updated_at=? WHERE id=?", (now, now, run["wf_instance_id"]))
            wf._log(conn, run["wf_instance_id"], "end:cancelled", user["username"], None, "end", "run cancelled")
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_run_cancel", f"run {run_id}")
    return None


def set_budget(period, amount, user):
    conn = get_db()
    try:
        try:
            v = k.money(str(amount).strip())
        except Exception:
            return "bad_amount"
        if v < 0:
            return "bad_amount"
        conn.execute("UPDATE hrm_pay_periods SET budget_amount=? WHERE period=?", (str(v), period))
        conn.commit()
    finally:
        conn.close()
    _audit(user, "hrm_pay_budget", f"{period} budget {v}")
    return None


# ---- workflow wiring (P2.3) ---------------------------------------------------------------
def _p23_hook(conn, inst, task, decision, user):
    """Called by workflow.act inside its transaction (no commit here)."""
    run = conn.execute("SELECT * FROM hrm_pay_runs WHERE wf_instance_id=?", (inst["id"],)).fetchone()
    if not run:
        return None
    step, now = task["step_key"], utcnow()
    if decision == "reject":                       # every P2.3 reject goes back to calculate
        conn.execute("UPDATE hrm_pay_runs SET status='draft' WHERE id=?", (run["id"],))
        return None
    if step == "calculate":
        if not run["calculated_at"] or run["status"] != "draft":
            return "hrm.pay.err.not_calculated"
        tot = json.loads(run["totals_json"] or "{}")
        if tot.get("critical"):                    # never send up a run that could not be locked
            return "hrm.pay.err.critical_issues"
        if tot.get("blocked_rules"):
            return "hrm.pay.err.blocked_rules"
        conn.execute("UPDATE hrm_pay_runs SET status='in_approval' WHERE id=?", (run["id"],))
    elif step == "finance_budget":                 # budget check: a budget is set and the run fits it
        b = conn.execute("SELECT budget_amount FROM hrm_pay_periods WHERE period=?", (run["period"],)).fetchone()
        if not b or b["budget_amount"] in (None, ""):
            return "hrm.pay.err.no_budget"
        net = Decimal(json.loads(run["totals_json"] or "{}").get("net") or "0")
        if net > Decimal(b["budget_amount"]):
            return "hrm.pay.err.over_budget"
    elif step == "fm_ceo":
        conn.execute("UPDATE hrm_pay_runs SET status='approved' WHERE id=?", (run["id"],))
    elif step == "disburse":
        if run["status"] != "locked":
            return "hrm.pay.err.not_locked"
        conn.execute("UPDATE hrm_pay_runs SET status='disbursed', disbursed_by=?, disbursed_at=? WHERE id=?",
                     (user["username"], now, run["id"]))
    elif step == "payslips":
        if run["status"] != "disbursed":
            return "hrm.pay.err.not_disbursed"
        _issue_payslips(conn, run, user)
        conn.execute("UPDATE hrm_pay_runs SET status='paid', paid_at=? WHERE id=?", (now, run["id"]))
        conn.execute("UPDATE hrm_pay_periods SET status='paid' WHERE period=?", (run["period"],))
    return None


wf.HOOKS["p23_payroll"] = _p23_hook


def _issue_payslips(conn, run, user):
    now = utcnow()
    for e in conn.execute("SELECT employee_id, net FROM hrm_pay_run_emps WHERE run_id=?", (run["id"],)).fetchall():
        ref = hashlib.sha256(f"{run['sha256']}:{e['employee_id']}:{e['net']}".encode()).hexdigest()[:16].upper()
        conn.execute("INSERT OR IGNORE INTO hrm_payslips (run_id, employee_id, period, net, verify_ref, issued_by, "
                     "issued_at) VALUES (?,?,?,?,?,?,?)",
                     (run["id"], e["employee_id"], run["period"], e["net"], ref, user["username"], now))
        u = conn.execute("SELECT u.username FROM prob_employees p JOIN users u ON u.id=p.user_id "
                         "WHERE p.id=? AND u.is_active=1 AND u.hrm_link_verified=1", (e["employee_id"],)).fetchone()
        key = f"hrm:payslip:{run['id']}:{e['employee_id']}"
        if u and not conn.execute("SELECT id FROM notifications WHERE ext_key=?", (key,)).fetchone():
            conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                         "created_at) VALUES ('info','hrm',?,?,?,?,?,?)",
                         ("Payslip ready", f"Your payslip for {run['period']} is ready", u["username"],
                          "/hr/me/payslips", key, now))


# ---- reads ------------------------------------------------------------------------------------
def get_run(conn, run_id):
    r = conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["totals"] = json.loads(r["totals_json"] or "{}")
    r["issues"] = json.loads(r["issues_json"] or "[]")
    r["rules"] = json.loads(r["rules_json"] or "{}")
    r["period_row"] = dict(conn.execute("SELECT * FROM hrm_pay_periods WHERE period=?", (r["period"],)).fetchone())
    r["sha_ok"] = (run_sha(conn, run_id) == r["sha256"]) if r["sha256"] else None
    return r


def run_employees(conn, run_id, q=None, limit=200, offset=0):
    sql = ("SELECT x.*, p.employee_name FROM hrm_pay_run_emps x JOIN prob_employees p ON p.id = x.employee_id "
           "WHERE x.run_id=?")
    args = [run_id]
    if q:
        sql += " AND (LOWER(p.employee_name) LIKE ? OR LOWER(x.employee_code) LIKE ?)"
        args += [f"%{q.lower()}%"] * 2
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY x.employee_code LIMIT ? OFFSET ?",
                                          args + [limit, offset]).fetchall()]
    for r in rows:
        r["issues"] = json.loads(r["issues_json"] or "[]")
        r["flag"] = False
        if r["prev_net"] and Decimal(r["prev_net"]) != 0 and r["variance"] is not None:
            r["flag"] = abs(Decimal(r["variance"]) / Decimal(r["prev_net"]) * 100) > VARIANCE_FLAG_PCT
    return rows


def employee_lines(conn, run_id, emp_id):
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_lines WHERE run_id=? AND employee_id=? "
                                          "ORDER BY id", (run_id, emp_id)).fetchall()]
    for r in rows:
        r["trace"] = json.loads(r["trace_json"] or "{}")
    return rows


def open_task(conn, run):
    if not run.get("wf_instance_id"):
        return None
    t = conn.execute("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open' ORDER BY id LIMIT 1",
                     (run["wf_instance_id"],)).fetchone()
    return dict(t) if t else None


def work_items(user):
    """/my-work: payroll items that wait on this user (counts + links)."""
    from app.security import user_has_permission
    out = []
    if not user_has_permission(user, ("hrm_payroll_view", "hrm_payroll_approve", "hrm_payroll_manage")):
        return out
    conn = get_db()
    try:
        if user_has_permission(user, "hrm_payroll_approve"):
            for key, en, sql, url in (
                    ("hrm.pay.mw.batches", "Input batches to check",
                     "SELECT COUNT(*) AS n FROM hrm_pay_batches WHERE status='staged' AND created_by!=?",
                     "/hr/payroll/inputs"),
                    ("hrm.pay.mw.adjustments", "Adjustments to check",
                     "SELECT COUNT(*) AS n FROM hrm_pay_adjustments WHERE status='pending' AND maker!=?",
                     "/hr/payroll/adjustments"),
                    ("hrm.pay.mw.penalties", "Manual penalties to check",
                     "SELECT COUNT(*) AS n FROM hrm_penalty_ledger WHERE kind='manual' AND status='pending' "
                     "AND maker!=?", "/hr/payroll/penalties"),
                    ("hrm.pay.mw.rules", "Rule versions to activate",
                     "SELECT COUNT(*) AS n FROM hrm_pay_rules WHERE status='blocked' AND decided_at IS NULL "
                     "AND created_by NOT IN ('system', ?)", "/hr/payroll/rules")):
                n = conn.execute(sql, (user["username"],)).fetchone()["n"]
                if n:
                    out.append({"key": key, "en": en, "n": n, "url": url})
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_pay_runs WHERE status='approved'").fetchone()["n"]
        if n and user_has_permission(user, "hrm_payroll_approve"):
            out.append({"key": "hrm.pay.mw.lock", "en": "Approved runs to lock", "n": n, "url": "/hr/payroll"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out


def _audit(user, action, detail):
    try:
        log_audit(user.get("username"), action, detail)
    except Exception:
        pass

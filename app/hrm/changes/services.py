"""P2.4 job change: transfer / promotion / salary adjustment.

Raised by the direct manager (verified link) or HR personnel (hrm_changes_manage);
the workflow is p24_job_change (subject 'job_change', context employee_id, kind,
change_pct). Owner rule 2026-11-29: a transfer with no pay impact stops at the HR
Manager; a promotion / raise above hrm_settings.p24_fm_threshold_pct also needs the
Factory Manager (workflow.CONDITIONS['above_threshold']). On the last step the hook
writes hrm_assignments + hrm_salaries effective-dated and the 'changed' event; the
master fields move on the effective date (apply_due).

Pay = the basic, the allowances HR named (hrm_allowances) and the insurance wage, all from the
same date. A date inside a month already paid books one PENDING payroll adjustment per paid
month (arrears). At the eligibility step (first time or sent back) the request can be corrected.
"""
import io
import json
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.security import user_has_permission

KINDS = ("transfer", "promotion", "salary")
DIMS = ("dept_id", "section_id", "job_id", "grade_id", "location_id", "cost_center_id", "manager_employee_id")
STATUSES = ("in_review", "rejected", "approved", "applied", "cancelled")
PCT_Q = Decimal("0.01")
INSURED = "insurance_wage"             # a base for social insurance, never paid
# payslip lines priced on the basic (calculator.py): they move with it when a paid month is corrected
BASIC_LINES = {"BASIC", "PRORATION", "OVERTIME", "OT_DAY", "OT_NIGHT", "OT_REST", "ABSENCE", "UNPAID", "NON_WORKING",
               "SICK", "PERMISSION", "LATE_SIMPLE", "PENALTY", "BREASTFEED"}


def can_request(user, emp, conn):
    if not emp or S.status_of(emp) != "active":
        return False
    me = wf._employee_of_user(conn, user["id"])
    if me and me == emp["id"]:
        return False                       # nobody raises their own change
    if bool(me and emp.get("manager_employee_id") == me):
        return True
    return user_has_permission(user, "hrm_changes_manage") and S.access(user, emp, conn) == "hr"   # dept scope


def _visible_sql(user, conn):
    """(sql, params) on hrm_changes c JOIN prob_employees e."""
    if user_has_permission(user, ("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve")):
        return S.dept_scope_sql(user, "e")         # users.scope_department, as on employee files
    me = wf._employee_of_user(conn, user["id"])
    return "(c.requested_by_id=? OR e.manager_employee_id=?)", [user["id"], me or -1]


def _pct(old, new, exact=False):
    """Change in %. The FM route is decided on the exact ratio; 2 decimals are for display."""
    if old is None or old == 0 or new is None:
        return None
    r = (Decimal(new) - Decimal(old)) / Decimal(old) * 100
    return r if exact else r.quantize(PCT_Q, rounding=ROUND_HALF_UP)


def _circle(conn, emp_id, mgr):
    """True when `mgr` is the employee or reports to them, directly or not, today or once the
    approved changes that still wait for their date have moved."""
    seen, todo = {None}, [mgr]
    while todo:
        m = todo.pop()
        if m and m == emp_id:
            return True
        if m in seen:
            continue
        seen.add(m)
        todo += [r["manager_employee_id"] for r in conn.execute(
            "SELECT manager_employee_id FROM prob_employees WHERE id=?", (m,)).fetchall()]
        todo += [json.loads(r["to_json"]).get("manager_employee_id") for r in conn.execute(
            "SELECT to_json FROM hrm_changes WHERE employee_id=? AND status='approved'", (m,)).fetchall()]
    return False


def pay_fields(conn, emp_id, on, lang="en"):
    """[{code, field, label, now}]: the pay parts a change may set (a label of None = its i18n key)."""
    cur, named = k.salary_on(conn, emp_id, on), k.allowances(conn)
    codes = sorted((set(cur) | {c for c, a in named.items() if a["active"]}) - {"basic", INSURED})
    return [{"code": c, "field": {"basic": "new_basic", INSURED: "new_insurance_wage"}.get(c, "alw_" + c),
             "label": _comp_name(named, c, lang), "now": cur[c]["amount"] if c in cur else None}
            for c in ["basic", *codes, INSURED]]


def save_allowance(user, form):
    """Name a new allowance (`code` set) or rename / switch one off (`id` set). Error code or None."""
    vals = {f: (form.get(f) or "").strip()[:80] or None for f in ("name_en", "name_ar", "name_tr")}
    code, aid = (form.get("code") or "").strip().lower(), S.to_int(form.get("id"))
    if not vals["name_en"] or not vals["name_ar"]:
        return "hrm.chg.err.alw_name"
    conn = get_db()
    try:
        named, now = k.allowances(conn), utcnow()
        if aid:
            old = next((a for a in named.values() if a["id"] == aid), None)
            if not old:
                return "hrm.core.err.not_found"
            vals["active"] = 1 if form.get("active") else 0
            conn.execute(f"UPDATE hrm_allowances SET {', '.join(c + '=?' for c in vals)}, updated_by=?, updated_at=? "
                         "WHERE id=?", [*vals.values(), user["username"], now, aid])
            what = f"{old['code']}: " + ", ".join(f"{c} {old[c]} -> {v}" for c, v in vals.items() if v != old[c])
        else:
            # 16 characters: payroll cuts a component's payslip code there
            if not re.fullmatch(r"[a-z][a-z0-9_]{1,15}", code) or code in ("basic", INSURED):
                return "hrm.chg.err.alw_code"
            if code in named:
                return "hrm.msg.duplicate"
            conn.execute("INSERT INTO hrm_allowances (code, name_en, name_ar, name_tr, active, created_by, created_at) "
                         "VALUES (?,?,?,?,1,?,?)", (code, *vals.values(), user["username"], now))
            what = f"{code}: {vals['name_en']}"
        S.audit(conn, user, "hrm_allowance_save", what)
        conn.commit()
        return None
    finally:
        conn.close()


def _comp_name(named, code, lang):
    if code in ("basic", INSURED):
        return None
    a = named.get(code) or {}
    return a.get(f"name_{lang}") or a.get("name_en") or code.replace("_", " ")


def _pay(salary):
    return sum((v for c, v in salary.items() if c != INSURED), Decimal("0"))


def _build(conn, user, emp, kind, form, keep=None):
    """The validated columns of a change + route_pct. `keep` = the to_json of a request being
    corrected: its moves stay and a pay part left blank stays as requested. Raises S.Err."""
    eff = S.iso(form.get("effective_date"), required=True)
    if (emp.get("hire_date") or "") > eff:
        raise S.Err("hrm.chg.err.before_hire")
    back = S.to_int(S.setting("p24_backdate_days"))
    if back is not None and eff < (S.today() - timedelta(days=back)).isoformat():
        raise S.Err("hrm.chg.err.too_old")
    to = {d: keep[d] for d in DIMS if d in (keep or {})}
    for d in DIMS if keep is None else ():
        v = S.to_int(form.get(d))
        if v is not None and v != emp.get(d):
            if not S._org_exists(conn, d, v):
                raise S.Err("hrm.core.err.org")
            if d == "manager_employee_id" and _circle(conn, emp["id"], v):
                raise S.Err("hrm.chg.err.circle")
            to[d] = v
    fields = pay_fields(conn, emp["id"], eff)
    cur = {f["code"]: f["now"] for f in fields if f["now"] is not None}
    old = cur.get("basic")
    want = {c: Decimal(v) for c, v in ((keep or {}).get("salary") or {}).items()}
    pct = S.dec(form.get("pct"))
    if pct is None and str(form.get("pct") or "").strip():
        raise S.Err("hrm.chg.err.bad_amount")
    if pct is not None:
        if old is None:
            raise S.Err("hrm.chg.err.no_salary")
        want["basic"] = k.money(old * (1 + pct / 100))
    for f in fields:
        raw = str(form.get(f["field"]) or "").strip()
        if not raw:
            continue
        if not user_has_permission(user, "hrm_pay_amounts_view"):
            raise S.Err("hrm.chg.err.amount_perm")
        try:
            want[f["code"]] = k.money(S.dec(raw))
        except ValueError:
            raise S.Err("hrm.chg.err.bad_amount")
    if want.get("basic", 1) <= 0:
        raise S.Err("hrm.chg.err.amount")
    if any(v < 0 for v in want.values()):
        raise S.Err("hrm.chg.err.bad_amount")
    salary = {c: v for c, v in want.items() if v != cur.get(c, 0)}
    paid = bool(set(salary) - {INSURED})
    if paid and not old:
        raise S.Err("hrm.chg.err.no_salary")         # a raise must be measurable for the FM threshold
    new = {**cur, **salary}
    # the larger of the change in the basic and in basic + allowances decides the FM step
    exact = max(_pct(old, new["basic"], True), _pct(_pay(cur), _pay(new), True), key=abs) if paid else None
    if salary:
        to["salary"] = {c: str(v) for c, v in salary.items()}
    if kind == "salary" and not salary:
        raise S.Err("hrm.chg.err.salary_required")
    if kind == "promotion" and not ({"job_id", "grade_id"} & set(to)):
        raise S.Err("hrm.chg.err.promotion_required")
    if kind == "transfer" and not (set(DIMS) & set(to)):
        raise S.Err("hrm.chg.err.transfer_required")
    frm = {d: emp.get(d) for d in DIMS}
    frm["salary"] = {c: str(cur.get(c, "0.00")) for c in {*salary, *({"basic"} & set(cur))}}
    # no pay impact = 0% -> stops at the HR Manager (owner rule); a transfer without pay carries none
    none = None if kind == "transfer" and not salary else "0.00"
    return {"effective_date": eff, "from_json": json.dumps(frm), "to_json": json.dumps(to),
            "change_pct": str(exact.quantize(PCT_Q, rounding=ROUND_HALF_UP)) if paid else none,
            "amount_delta": str(k.money(_pay(new) - _pay(cur))) if paid else None,
            "reason": (form.get("reason") or "").strip()[:500] or None}, \
        str(exact) if paid else none                 # unrounded: 10.004% is above 10


def create(user, form):
    """Returns (change_id, None) or (None, error code)."""
    conn = get_db()
    try:
        emp = S.get_employee(conn, S.to_int(form.get("employee_id")) or 0)
        if not emp:
            return None, "hrm.core.err.not_found"
        if not can_request(user, emp, conn):
            return None, "hrm.chg.err.forbidden"
        kind = form.get("kind")
        if kind not in KINDS:
            return None, "hrm.chg.err.kind"
        conn.execute("UPDATE prob_employees SET id=id WHERE id=?", (emp["id"],))      # two clicks at once: one waits
        if conn.execute("SELECT 1 FROM hrm_changes WHERE employee_id=? AND status='in_review'", (emp["id"],)).fetchone():
            return None, "hrm.chg.err.open"
        vals, route_pct = _build(conn, user, emp, kind, form)
        now = utcnow()
        vals = {"employee_id": emp["id"], "kind": kind, **vals, "status": "in_review",
                "requested_by": user.get("username"), "requested_by_id": user["id"], "created_at": now, "updated_at": now}
        cid = conn.execute(f"INSERT INTO hrm_changes ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                           list(vals.values())).lastrowid
        S.audit(conn, user, "hrm_change_request", f"{emp['employee_code']}: {kind} from {vals['effective_date']}")
        conn.commit()
    except S.Err as e:
        return None, e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    try:
        wf.start("p24_job_change", "job_change", cid, user,
                 {"employee_id": emp["id"], "kind": kind, "change_pct": route_pct})
    finally:
        conn = get_db()
        try:
            inst = conn.execute("SELECT id FROM hrm_wf_instances WHERE subject_type='job_change' AND subject_id=?",
                                (cid,)).fetchone()
            if inst:
                conn.execute("UPDATE hrm_changes SET wf_instance_id=? WHERE id=?", (inst["id"], cid))
            else:                    # the start failed: a request nobody can approve would block the next one
                conn.execute("DELETE FROM hrm_changes WHERE id=?", (cid,))
            conn.commit()
        finally:
            conn.close()
    return cid, None


def _change(conn, cid):
    r = conn.execute("SELECT * FROM hrm_changes WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def can_amend(conn, user, ch):
    """The requester, or whoever may act on the eligibility step, while the request is there."""
    if not ch or ch["status"] != "in_review" or wf._employee_of_user(conn, user["id"]) == ch["employee_id"] \
            or not conn.execute("SELECT 1 FROM hrm_wf_tasks WHERE instance_id=? AND step_key='eligibility' "
                                "AND status='open'", (ch["wf_instance_id"],)).fetchone():
        return False
    return ch["requested_by_id"] == user["id"] or any(t["instance_id"] == ch["wf_instance_id"]
                                                      for t in wf.pending_for(user))


def amend(user, cid, form):
    """Correct the pay, the date or the reason. Error code or None."""
    conn = get_db()
    try:
        ch = _change(conn, cid)
        if not can_amend(conn, user, ch):
            return "hrm.chg.err.amend"
        emp = S.get_employee(conn, ch["employee_id"])
        vals, route_pct = _build(conn, user, emp, ch["kind"], form, keep=json.loads(ch["to_json"]))
        vals["reason"] = vals["reason"] or ch["reason"]
        now, iid = utcnow(), ch["wf_instance_id"]
        ctx = dict(json.loads(wf._load(conn, iid)["context_json"] or "{}"), change_pct=route_pct)
        if not (conn.execute("UPDATE hrm_wf_instances SET context_json=?, updated_at=? WHERE id=? AND status='open' "
                             "AND current_step='eligibility'", (json.dumps(ctx), now, iid)).rowcount or 0):
            conn.rollback()
            return "hrm.chg.err.amend"               # approved or withdrawn a moment ago
        conn.execute(f"UPDATE hrm_changes SET {', '.join(c + '=?' for c in vals)}, updated_at=? WHERE id=?",
                     [*vals.values(), now, cid])
        what = " · ".join(f"{ch[c] or '-'} → {vals[c] or '-'}{u}" for c, u in (("effective_date", ""), ("change_pct", " %")))
        wf._log(conn, iid, "change_edit", user.get("username"), "eligibility", "eligibility", what)
        S.audit(conn, user, "hrm_change_edit", f"{emp['employee_code']} #{cid}: {what}")
        conn.commit()
        return None
    except S.Err as e:
        return e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def can_withdraw(conn, user, ch):
    """The requester, or the HR manager of the employee's scope; never the employee concerned."""
    if not ch or ch["status"] != "in_review" or wf._employee_of_user(conn, user["id"]) == ch["employee_id"]:
        return False
    return ch["requested_by_id"] == user["id"] or (
        user_has_permission(user, "hrm_changes_approve") and user_has_permission(user, "hrm_core_manage")
        and S.access(user, S.get_employee(conn, ch["employee_id"]), conn) == "hr")


def withdraw(user, cid, reason):
    """Take a request in review back, whatever step it waits on. Error code or None."""
    reason = (reason or "").strip()[:500]
    if not reason:
        return "hrm.chg.err.withdraw_reason"
    conn = get_db()
    try:
        ch = _change(conn, cid)
        if not can_withdraw(conn, user, ch):
            return "hrm.chg.err.withdraw"
        inst = conn.execute("SELECT id, requester_user_id FROM hrm_wf_instances WHERE subject_type='job_change' "
                            "AND subject_id=? AND status='open'", (cid,)).fetchone()
    finally:
        conn.close()
    if inst:
        # the engine lets only the requester cancel; the HR manager's right was checked above
        res = wf.cancel(inst["id"], {"id": inst["requester_user_id"], "username": user.get("username")}, reason)
        if not res["ok"]:
            return "hrm.chg.err.withdraw"
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_changes SET status='cancelled', updated_at=? WHERE id=? AND status='in_review'",
                     (utcnow(), cid))                # a request that never reached the workflow
        code = S.get_employee(conn, ch["employee_id"])["employee_code"]
        S.audit(conn, user, "hrm_change_withdraw", f"{code} #{cid}: in_review -> cancelled: {reason[:200]}")
        if ch["requested_by_id"] != user["id"]:
            _tell_requester(conn, ch, "Job change withdrawn", reason, f"hrm:change:{cid}:withdrawn")
        conn.commit()
    finally:
        conn.close()
    return None


def _tell_requester(conn, ch, title, reason, ext_key):
    code = conn.execute("SELECT employee_code FROM prob_employees WHERE id=?", (ch["employee_id"],)).fetchone()
    S.bell(conn, title, f"{code['employee_code']} · {ch['kind']} from {ch['effective_date']}: {reason}",
           f"/hr/changes/{ch['id']}", ext_key, ch["requested_by"])


# ---- a date inside months already paid ----------------------------------------------------
def arrears(conn, emp_id, eff, salary):
    """[{"period", "amount"}]: what each paid month from `eff` would have paid on top (negative: less)
    with `salary` in force. The basic moves every line of that payslip priced on it (hours, absence,
    penalty days); an allowance follows the days worked. Social insurance is not reopened."""
    salary = {c: Decimal(v) for c, v in (salary or {}).items() if c != INSURED}
    runs = conn.execute(
        "SELECT r.id, r.period, r.rules_json, e.inputs_json FROM hrm_pay_runs r JOIN hrm_pay_run_emps e ON "
        "e.run_id=r.id WHERE e.employee_id=? AND r.period>=? AND r.status IN ('locked','disbursed','paid') "
        "ORDER BY r.period", (emp_id, eff[:7])).fetchall() if salary else []
    if not runs:
        return []
    from app.hrm.payroll.runs import bounds
    emp = S.get_employee(conn, emp_id)
    hire = (emp.get("hire_date") or "")[:10]
    before = [dict(r) for r in conn.execute("SELECT component, amount, currency, valid_from, valid_to FROM hrm_salaries "
                                            "WHERE employee_id=? ORDER BY valid_from, id", (emp_id,)).fetchall()]
    prev = (date.fromisoformat(eff) - timedelta(days=1)).isoformat()      # what contracts.set_salary will do
    after = [dict(r, valid_to=prev) if r["component"] in salary and r["valid_from"] < eff
             and (not r["valid_to"] or r["valid_to"] >= eff) else r for r in before]
    after = sorted(after + [{"component": c, "amount": str(v), "currency": "EGP", "valid_from": eff, "valid_to": None}
                            for c, v in salary.items()], key=lambda r: r["valid_from"])
    out = []
    for run in runs:
        first, last = (d.isoformat() for d in bounds(run["period"]))

        def over(rows):
            got = k.salary_over([r for r in rows if r["valid_from"] <= last and (not r["valid_to"] or r["valid_to"] >= first)],
                                max(first, hire), last)[0]
            return {c: v["amount"] for c, v in got.items()}
        line = {}
        for r in conn.execute("SELECT code, category, amount FROM hrm_pay_lines WHERE run_id=? AND employee_id=? "
                              "AND counts_to_net=1", (run["id"], emp_id)).fetchall():
            line[r["code"]] = line.get(r["code"], 0) + Decimal(r["amount"]) * (-1 if r["category"] == "DEDUCTION" else 1)
        basic = line.get("BASIC")
        if not basic:
            continue
        old, new = over(before), over(after)
        worked = max(sum(line.get(c, 0) for c in ("BASIC", "PRORATION", "ABSENCE", "UNPAID")) / basic, Decimal("0"))
        if str((json.loads(run["rules_json"] or "{}").get("P-ALW-PRORATE") or {}).get("value") or "0") in ("0", "0.0"):
            worked = Decimal("1")
        d = sum(((new.get(c, 0) - old.get(c, 0))
                 * (sum(v for code, v in line.items() if code in BASIC_LINES) / basic if c == "basic" else worked)
                 for c in salary), Decimal("0"))
        # a minimum-wage top-up already paid part of it. shortcut: two backdated raises over one topped-up
        # month both deduct it; Payroll sees the figure before it is paid. Track it if that ever happens.
        if d > 0:
            d = max(d - line.get("MIN_WAGE_ADJ", 0), Decimal("0"))
        if k.money(d):
            out.append({"period": run["period"], "amount": k.money(d)})
    return out


def _book_arrears(conn, ch, items, user):
    """One pending adjustment per paid month, in the first month still open. Error code or None."""
    from app.hrm.payroll import ledgers
    target = next((p["period"] for p in conn.execute("SELECT period FROM hrm_pay_periods WHERE status='open' "
                                                     "ORDER BY period").fetchall()
                   if items and p["period"] > items[-1]["period"] and not ledgers.after_cutoff(conn, p["period"])), None)
    for it in items:
        err = "no_period" if not target else ledgers.add_adjustment(
            conn, ch["employee_id"], target, it["period"], "EARNING" if it["amount"] > 0 else "DEDUCTION",
            f"فروق راتب {it['period']} / Salary difference {it['period']}", abs(it["amount"]),
            f"Job change #{ch['id']} from {ch['effective_date']}: {it['period']} at the new pay",
            f"change:{ch['id']}", user)[1]
        if err:
            return "hrm.pay.err.after_exit" if err == "after_exit" else "hrm.chg.err.no_open_period"
    return None


def _without_leaver(conn, ch, to, user=None):
    """`to` without its new manager when that person has left since the change was written: the present
    manager stays, on the file and in the dated history, and HR is told to choose another."""
    mgr = to.get("manager_employee_id")
    emp = conn.execute("SELECT employee_code, manager_employee_id FROM prob_employees WHERE id=?", (ch["employee_id"],)).fetchone()
    if not mgr or mgr == emp["manager_employee_id"]:
        return to
    m = conn.execute("SELECT employee_code, employment_status, active, is_deleted FROM prob_employees WHERE id=?", (mgr,)).fetchone()
    if m and not m["is_deleted"] and S.status_of(dict(m)) != "exited":
        return to
    conn.execute("UPDATE hrm_assignments SET manager_employee_id=? WHERE employee_id=? AND manager_employee_id=? AND valid_from>=?",
                 (emp["manager_employee_id"], ch["employee_id"], mgr, ch["effective_date"]))
    S.audit(conn, user, "hrm_change_manager_left", f"{emp['employee_code']}: #{ch['id']} new manager "
            f"{m['employee_code'] if m else mgr} -> not applied, the present manager stays")
    S.bell_hr(conn, "New manager has left", f"{emp['employee_code']} · change #{ch['id']}: the new manager no longer works "
              "here, the present manager stays", f"/hr/changes/{ch['id']}", f"hrm:change:{ch['id']}:mgr_left")
    return {f: v for f, v in to.items() if f != "manager_employee_id"}


def _place_on(conn, emp, day):
    """Department, job, manager ... of one employee on a date: the dated row for a past day, else the file
    plus the approved changes that take effect by then."""
    if day < S.today().isoformat():
        r = conn.execute("SELECT * FROM hrm_assignments WHERE employee_id=? AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?) "
                         "ORDER BY COALESCE(valid_from,'') DESC, id DESC LIMIT 1", (emp["id"], day, day)).fetchone()
        if r:
            return {d: r[d] for d in DIMS}
    out = {d: emp.get(d) for d in DIMS}
    for r in conn.execute("SELECT to_json FROM hrm_changes WHERE employee_id=? AND status='approved' AND effective_date<=? "
                          "ORDER BY effective_date, id", (emp["id"], day)).fetchall():
        out.update({d: v for d, v in json.loads(r["to_json"] or "{}").items() if d in DIMS})
    return out


def _move_master(conn, emp_id, to, by="system"):
    """The file takes the changed fields from the dated row in force today: a change approved late, from an older
    day than a newer one, never puts the file back."""
    vals, day = {d: to[d] for d in DIMS if d in to}, S.today().isoformat()
    if not vals:
        return
    r = conn.execute("SELECT * FROM hrm_assignments WHERE employee_id=? AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?) "
                     "ORDER BY COALESCE(valid_from,'') DESC, id DESC LIMIT 1", (emp_id, day, day)).fetchone()
    if r:
        vals = {d: r[d] for d in vals}
    emp = conn.execute("SELECT employee_code, manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    mgr = vals.get("manager_employee_id")
    for d, col in (("dept_id", "department"), ("section_id", "section"), ("job_id", "designation")):
        if d in vals:
            vals[col] = S._org_name(conn, d, vals[d])
    conn.execute(f"UPDATE prob_employees SET {', '.join(c + '=?' for c in vals)}, updated_at=? WHERE id=?",
                 list(vals.values()) + [utcnow(), emp_id])
    if mgr and mgr != emp["manager_employee_id"]:
        move, was = getattr(wf, "reassign_tasks", None), wf._user_of_employee(conn, emp["manager_employee_id"])
        if move and was:                                 # what waits for the old manager follows the employee
            move(conn, was, "transfer", by, to_user_id=wf._user_of_employee(conn, mgr), employee_id=emp_id)
        un = S.username_of_employee(conn, mgr)
        if un:
            S.bell(conn, "New team member", f"{emp['employee_code']} · joined your team", "/hr/team",
                   f"hrm:team:{emp_id}:{mgr}:{S.today().isoformat()}", un)


def apply_change(conn, ch, user):
    """Write the approved change: dated assignment + salary rows + event; master fields now
    when the effective date has come, else on that day (apply_due). Error code or None."""
    to = _without_leaver(conn, ch, json.loads(ch["to_json"] or "{}"), user)
    emp = dict(conn.execute("SELECT * FROM prob_employees WHERE id=?", (ch["employee_id"],)).fetchone())
    if set(DIMS) & set(to):
        dims = {**_place_on(conn, emp, ch["effective_date"]), **{d: to[d] for d in DIMS if d in to}}
        S.write_assignment(conn, emp["id"], dims, ch["effective_date"], ch["kind"], user, change_id=ch["id"])
    owed = arrears(conn, emp["id"], ch["effective_date"], to.get("salary"))      # before the new rows
    for comp, amt in (to.get("salary") or {}).items():
        k.set_salary(conn, emp["id"], comp, amt, ch["effective_date"], change_id=ch["id"], source="change",
                     by=(user or {}).get("username"))
    err = _book_arrears(conn, ch, owed, user)
    if err:
        return err
    k.add_event(conn, emp["id"], "changed", ch["effective_date"], ref=f"change:{ch['id']}",
                by=(user or {}).get("username"))
    due = ch["effective_date"] <= S.today().isoformat()
    if due:
        _move_master(conn, emp["id"], to, (user or {}).get("username"))
    conn.execute("UPDATE hrm_changes SET status=?, letter_no=?, applied_at=?, updated_at=? WHERE id=?",
                 ("applied" if due else "approved", f"JC-{ch['effective_date'][:4]}-{ch['id']:05d}",
                  utcnow() if due else None, utcnow(), ch["id"]))
    S.audit(conn, user, "hrm_change_applied", f"{emp['employee_code']}: {ch['kind']} #{ch['id']}")
    mine = S.username_of_employee(conn, emp["id"])
    for un in {ch["requested_by"], mine} - {None}:       # the employee may open the letter, not the record
        S.bell(conn, "Job change approved", f"{emp['employee_code']} · {ch['kind']} from {ch['effective_date']}",
               f"/hr/changes/{ch['id']}" + ("/letter.pdf" if un == mine else ""), f"hrm:change:{ch['id']}:done:{un}", un)
    return None


def apply_due(conn):
    """Approved changes whose effective date has arrived: move the master fields. Idempotent."""
    n = 0
    for ch in conn.execute("SELECT * FROM hrm_changes WHERE status='approved' AND effective_date<=? "
                           "ORDER BY effective_date, id", (S.today().isoformat(),)).fetchall():
        _move_master(conn, ch["employee_id"], _without_leaver(conn, ch, json.loads(ch["to_json"] or "{}")))
        conn.execute("UPDATE hrm_changes SET status='applied', applied_at=?, updated_at=? WHERE id=?",
                     (utcnow(), utcnow(), ch["id"]))
        n += 1
    return n


def p24_hook(conn, inst, ctx, step, decision, user, data):
    if inst["subject_type"] != "job_change":
        return None
    ch = conn.execute("SELECT * FROM hrm_changes WHERE id=?", (inst["subject_id"],)).fetchone()
    if not ch:
        return None
    if wf._employee_of_user(conn, user["id"]) == ch["employee_id"]:
        return "hrm.chg.err.self"       # segregation of duties on task steps too (update record)
    if inst["status"] == "completed":
        if ch["status"] != "in_review":
            return "hrm.msg.closed"
        if _circle(conn, ch["employee_id"], json.loads(ch["to_json"]).get("manager_employee_id")):
            return "hrm.chg.err.circle"                  # another transfer closed the circle meanwhile
        return apply_change(conn, dict(ch), user)
    if inst["status"] == "rejected":
        conn.execute("UPDATE hrm_changes SET status='rejected', updated_at=? WHERE id=?", (utcnow(), ch["id"]))
    if decision == "reject":
        log = conn.execute("SELECT id, reason FROM hrm_wf_log WHERE instance_id=? AND action LIKE ? "
                           "ORDER BY id DESC LIMIT 1", (inst["id"], "reject%")).fetchone()
        if inst["status"] == "rejected":                 # this key replaces the engine's nameless bell
            _tell_requester(conn, ch, "Job change rejected", log["reason"], f"hrm:end:{inst['id']}:{ch['requested_by']}")
        else:
            _tell_requester(conn, ch, "Job change sent back", log["reason"], f"hrm:change:{ch['id']}:back:{log['id']}")
    return None


def p24_pre(conn, inst, task, decision, user):
    if inst["subject_type"] != "job_change" or decision != "approve":
        return None
    if task["step_key"] in ("hr_manager", "factory_manager") and conn.execute(
            "SELECT 1 FROM hrm_wf_log WHERE instance_id=? AND action='change_edit' AND actor=?",
            (inst["id"], user["username"])).fetchone():
        return "hrm.chg.err.editor"                      # whoever set the figure is not its approver
    from app.hrm.payroll.signing import sign_task
    ch = _change(conn, inst["subject_id"]) or {}
    return sign_task(conn, task, decision, user, f"change:{ch.get('id')}:{ch.get('effective_date')}:{ch.get('to_json')}")


def p24_close(conn, inst, status, outcome):
    if inst["subject_type"] == "job_change" and status == "cancelled":
        conn.execute("UPDATE hrm_changes SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), inst["subject_id"]))


wf.HOOKS["p24_job_change"] = p24_hook
wf.PRE_HOOKS["p24_job_change"] = p24_pre
wf.ON_CLOSE["p24_job_change"] = p24_close


def _names(conn, dims, lang):
    out = {}
    for d in DIMS:
        v = dims.get(d)
        if not v:
            out[d] = None
        elif d == "manager_employee_id":
            r = conn.execute("SELECT employee_code, employee_name FROM prob_employees WHERE id=?", (v,)).fetchone()
            out[d] = f"{r['employee_code']} — {r['employee_name']}" if r else str(v)
        else:
            r = conn.execute(f"SELECT name_en, name_ar, name_tr FROM {S.ORG_TABLE[d]} WHERE id=?", (v,)).fetchone()
            out[d] = (r[f"name_{lang}"] or r["name_en"]) if r else str(v)
    return out


def listing(user, f, lang="en"):
    conn = get_db()
    try:
        apply_due(conn)
        conn.commit()
        sql, args = _visible_sql(user, conn)
        where = [sql]
        if f.get("status") in STATUSES:
            where.append("c.status=?")
            args.append(f["status"])
        if f.get("kind") in KINDS:
            where.append("c.kind=?")
            args.append(f["kind"])
        q = (f.get("q") or "").strip()
        if q:
            where.append("(LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?))")
            args += [f"%{q}%"] * 2
        rows = conn.execute(
            "SELECT c.*, e.employee_code, e.employee_name, e.name_ar, "
            "(SELECT step_key FROM hrm_wf_tasks t WHERE t.instance_id=c.wf_instance_id AND t.status='open' "
            "ORDER BY t.id LIMIT 1) AS open_step "
            "FROM hrm_changes c JOIN prob_employees e ON e.id=c.employee_id WHERE " + " AND ".join(where)
            + " ORDER BY c.id DESC LIMIT 300", args).fetchall()
        return [dict(r, display_name=(r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"]))
                for r in rows]
    finally:
        conn.close()


def detail(user, cid, lang="en", letter=False):
    """`letter`: the subject employee may fetch their own letter once the change is decided
    (never the record itself, its trail or the amounts)."""
    conn = get_db()
    try:
        apply_due(conn)
        conn.commit()
        sql, args = _visible_sql(user, conn)
        r = conn.execute("SELECT c.* FROM hrm_changes c JOIN prob_employees e ON e.id=c.employee_id "
                         f"WHERE c.id=? AND {sql}", [cid] + args).fetchone()
        subject = False
        if not r:
            # an assignee of one of its open steps may always open it; the employee, once decided
            r = conn.execute("SELECT * FROM hrm_changes WHERE id=?", (cid,)).fetchone()
            subject = bool(letter and r and r["status"] in ("approved", "applied")
                           and wf._employee_of_user(conn, user["id"]) == r["employee_id"])
            if not r or not (subject or any(t["instance_id"] == r["wf_instance_id"] for t in wf.pending_for(user))):
                return None
        ch = dict(r)
        ch["is_subject"] = subject
        ch["from"], ch["to"] = json.loads(ch["from_json"] or "{}"), json.loads(ch["to_json"] or "{}")
        ch["from_names"], ch["to_names"] = _names(conn, ch["from"], lang), _names(conn, ch["to"], lang)
        ch["emp"] = S.get_employee(conn, ch["employee_id"], lang)
        ch["show_amounts"] = user_has_permission(user, "hrm_pay_amounts_view") and not subject
        ch["threshold"] = S.setting("p24_fm_threshold_pct", "")
        named, frm = k.allowances(conn), ch["from"].get("salary") or {}
        ch["pay"] = [{"code": c, "label": _comp_name(named, c, "ar" if letter else lang), "from": frm.get(c), "to": v}
                     for c, v in sorted((ch["to"].get("salary") or {}).items(),
                                        key=lambda x: (x[0] != "basic", x[0] == INSURED, x[0]))]
        if not letter:
            live = ch["status"] == "in_review"
            ch["arrears"] = arrears(conn, ch["employee_id"], ch["effective_date"], ch["to"].get("salary")) if live else [
                dict(r) for r in conn.execute("SELECT origin_period AS period, target_period, amount, category, status "
                                              "FROM hrm_pay_adjustments WHERE evidence=? ORDER BY id",
                                              (f"change:{cid}",)).fetchall()]
            ch["can_amend"], ch["can_withdraw"] = can_amend(conn, user, ch), can_withdraw(conn, user, ch)
            ch["fields"] = pay_fields(conn, ch["employee_id"], ch["effective_date"], lang) if ch["can_amend"] else []
        return ch
    finally:
        conn.close()


# ---- the change letter (Arabic PDF) -------------------------------------------------------
AR_KIND = {"transfer": "نقل", "promotion": "ترقية", "salary": "تعديل راتب"}
AR_DIM = {"dept_id": "الإدارة", "section_id": "القسم", "job_id": "الوظيفة", "grade_id": "الدرجة",
          "location_id": "الموقع", "cost_center_id": "مركز التكلفة", "manager_employee_id": "المدير المباشر"}


def letter_pdf(ch, with_amounts):
    """Arabic change letter. Amounts only for hrm_pay_amounts_view holders."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf

    emp = ch["emp"]
    buf = io.BytesIO()
    c = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, h - 70
    title = "السيد" if emp.get("gender") != "f" else "السيدة"
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y, "إدارة الموارد البشرية — خطاب " + AR_KIND.get(ch["kind"], ch["kind"]))
    c.setFont("Helvetica", 11)
    y -= 30
    c.drawString(50, y, f"Ref: {ch.get('letter_no') or '-'}")
    c.drawRightString(right, y, "التاريخ: " + S.today().isoformat())
    y -= 36
    c.setFont("Helvetica", 13)
    c.drawRightString(right, y, f"{title}/ {emp.get('name_ar') or emp['employee_name']}  —  كود {emp['employee_code']}")
    y -= 28
    c.drawRightString(right, y, "تحية طيبة وبعد،")
    y -= 26
    c.drawRightString(right, y, "نحيطكم علماً بأنه تقرر " + AR_KIND.get(ch["kind"], "")
                      + " سيادتكم اعتباراً من " + ch["effective_date"] + " كما يلي:")
    y -= 30
    c.setFont("Helvetica", 12)
    for d in DIMS:
        if d in ch["to"]:
            c.drawRightString(right, y, f"{AR_DIM[d]}: {ch['from_names'].get(d) or '-'}  ←  {ch['to_names'].get(d) or '-'}")
            y -= 22
    for p in ch["pay"]:
        label = p["label"] or {"basic": "الأجر الأساسي", INSURED: "الأجر التأميني"}[p["code"]]
        c.drawRightString(right, y, f"{label} (القيمة الجديدة): {p['to']} ج.م" if with_amounts
                          else f"تعديل {label}: يُبلَّغ من إدارة الرواتب")
        y -= 22
    y -= 40
    c.setFont("Helvetica", 12)
    c.drawRightString(right, y, "مع خالص التحية،")
    y -= 50
    c.drawRightString(right, y, "مدير الموارد البشرية")
    c.drawString(50, y, "توقيع الموظف بالاستلام: ..................")
    c.showPage()
    c.save()
    return buf.getvalue()

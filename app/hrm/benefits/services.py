"""HR lane F — benefits: plan catalogue with eligibility rules, enrolment, dependents.

Ported from the HR package (app/modules/benefits): plan types medical / life / transport /
meal / housing / other; one ACTIVE (pending | enrolled) enrolment per employee and plan;
dependents on an enrolment; waive / terminate; summary. Added here: eligibility rules on the
plan (minimum service months, contract types, grades, max dependents) checked on every
enrolment, and an employee self-service request (pending) that HR confirms.
Contribution figures are entered by HR; none is invented. Admin pages show them only with
hrm_pay_amounts_view; the employee always sees their own.
"""
from datetime import date

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm.dbx import bulk_insert

from app.hrm.comp.common import (Err, audit, bell, bell_many, can, employee, holders, int_in, iso_date, level, money_in, my_emp, run,
                                 scope_clause, today, username_of_employee, usernames_of)

PLAN_TYPES = ("medical", "life", "transport", "meal", "housing", "other")
STATUSES = ("pending", "enrolled", "waived", "terminated")
ACTIVE = ("pending", "enrolled")
RELATIONSHIPS = ("spouse", "child", "parent", "other")
VIEW = ("hrm_ben_view", "hrm_ben_manage")


def _csv(v):
    if isinstance(v, (list, tuple)):
        items = v
    else:
        items = str(v or "").split(",")
    return ",".join(sorted({str(x).strip() for x in items if str(x).strip()})) or None


def plans(conn, active_only=False):
    q = "SELECT * FROM hrm_ben_plans" + (" WHERE active=1" if active_only else "") + " ORDER BY plan_type, name_en"
    return [dict(r) for r in conn.execute(q).fetchall()]


def _plan(conn, pid):
    r = conn.execute("SELECT * FROM hrm_ben_plans WHERE id=?", (pid,)).fetchone()
    return dict(r) if r else None


def save_plan(user, form, plan_id=None):
    def go(conn):
        if not can(user, "hrm_ben_manage"):
            raise Err("hrm.ben.err.forbidden")
        code = (form.get("code") or "").strip().upper()[:24]
        name = (form.get("name_en") or "").strip()[:120]
        if not code or not name:
            raise Err("hrm.ben.err.required")
        ptype = form.get("plan_type")
        if ptype not in PLAN_TYPES:
            raise Err("hrm.ben.err.type")
        dup = conn.execute("SELECT id FROM hrm_ben_plans WHERE code=? AND id!=?", (code, plan_id or 0)).fetchone()
        if dup:
            raise Err("hrm.ben.err.duplicate")

        def opt_int(key):
            v = str(form.get(key) or "").strip()
            if not v:
                return None
            if not v.isdigit() or int(v) > 600:
                raise Err("hrm.ben.err.number")
            return int(v)

        def opt_money(key):
            v = str(form.get(key) or "").strip()
            return str(money_in(v, "hrm.ben.err.amount", allow_zero=True)) if v else None

        vals = {"code": code, "name_en": name, "name_ar": (form.get("name_ar") or "").strip()[:120] or None,
                "name_tr": (form.get("name_tr") or "").strip()[:120] or None, "plan_type": ptype,
                "provider": (form.get("provider") or "").strip()[:120] or None,
                "effective_from": iso_date(form.get("effective_from"), code="hrm.ben.err.date"),
                "active": 1 if form.get("active") else 0,
                "min_service_months": opt_int("min_service_months"),
                "contract_types": _csv(form.getlist("contract_types") if hasattr(form, "getlist")
                                       else form.get("contract_types")),
                "grade_ids": _csv(form.getlist("grade_ids") if hasattr(form, "getlist") else form.get("grade_ids")),
                "max_dependents": opt_int("max_dependents"),
                "employee_contribution": opt_money("employee_contribution"),
                "employer_contribution": opt_money("employer_contribution"),
                "note": (form.get("note") or "").strip()[:300] or None, "updated_at": utcnow()}
        if plan_id and not can(user, "hrm_pay_amounts_view"):
            for key in ("employee_contribution", "employer_contribution"):   # masked on the form: blank = unchanged
                if not str(form.get(key) or "").strip():
                    vals.pop(key)
        if plan_id:
            if not _plan(conn, plan_id):
                raise Err("hrm.ben.err.not_found")
            conn.execute(f"UPDATE hrm_ben_plans SET {', '.join(c + '=?' for c in vals)} WHERE id=?",
                         list(vals.values()) + [plan_id])
            pid = plan_id
        else:
            vals.update(created_by=user["username"], created_at=utcnow())
            pid = conn.execute(f"INSERT INTO hrm_ben_plans ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                               list(vals.values())).lastrowid
        audit(conn, user, "hrm_ben_plan_save", code)
        return pid
    return run(go)


def _service_months(hire, on):
    try:
        h, d = date.fromisoformat(hire[:10]), date.fromisoformat(on)
    except (TypeError, ValueError):
        return None
    return (d.year - h.year) * 12 + d.month - h.month - (1 if d.day < h.day else 0)


def eligibility(conn, plan, emp_id, on=None):
    """None when eligible, else the i18n key of the first rule that fails."""
    e = conn.execute("SELECT * FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0", (emp_id,)).fetchone()
    if not e:
        return "hrm.ben.err.not_found"
    return _why_not(plan, dict(e), on, _last_days(conn).get(emp_id))


def _last_days(conn):
    """{employee_id: last working day} of the exits still open: the days payroll stops at."""
    from app.hrm.payroll.runs import _open_exits
    return _open_exits(conn)


def _why_not(plan, e, on=None, last_day=None):
    """eligibility() for one prob_employees row already read."""
    if not plan["active"]:
        return "hrm.ben.elig.inactive"
    if (e.get("employment_status") or ("active" if e.get("active", 1) else "exited")) != "active":
        return "hrm.ben.elig.not_active"
    on = on or today()
    if last_day and on > last_day:
        return "hrm.ben.elig.leaving"
    if plan.get("effective_from") and on < plan["effective_from"]:
        return "hrm.ben.elig.not_yet"
    if plan.get("min_service_months"):
        m = _service_months(e.get("hire_date") or e.get("joining_date"), on)
        if m is None or m < plan["min_service_months"]:
            return "hrm.ben.elig.service"
    if plan.get("contract_types"):
        ct = (e.get("contract_type") or e.get("employment_type") or "").strip().lower()
        if ct not in {x.lower() for x in plan["contract_types"].split(",")}:
            return "hrm.ben.elig.contract"
    if plan.get("grade_ids"):
        if str(e.get("grade_id") or "") not in plan["grade_ids"].split(","):
            return "hrm.ben.elig.grade"
    return None


def _lock_plan(conn, plan_id):
    """One enrolment run per plan at a time: a double click or a second officer waits here, then sees who is in."""
    conn.execute("UPDATE hrm_ben_plans SET updated_at=updated_at WHERE id=?", (plan_id,))


def _dup(conn, emp_id, plan_id):
    return conn.execute("SELECT id FROM hrm_ben_enrolments WHERE employee_id=? AND plan_id=? AND status IN "
                        "('pending','enrolled')", (emp_id, plan_id)).fetchone()


def _hr_emp(conn, user, emp_id):
    emp = employee(conn, emp_id)
    if not emp or level(conn, user, emp, "hrm_ben_manage") != "hr" or not can(user, "hrm_ben_manage"):
        raise Err("hrm.ben.err.not_found")
    return emp


def enrol(user, form):
    """HR enrols an employee (status enrolled)."""
    def go(conn):
        emp_id = int_in(form.get("employee_id"))
        if my_emp(conn, user) == emp_id:
            raise Err("hrm.ben.err.self")
        emp = _hr_emp(conn, user, emp_id)
        plan = _plan(conn, int_in(form.get("plan_id")))
        if not plan:
            raise Err("hrm.ben.err.not_found")
        start = iso_date(form.get("start_date"), required=True, code="hrm.ben.err.date")
        why = eligibility(conn, plan, emp_id, start)
        if why:
            raise Err(why)
        _lock_plan(conn, plan["id"])
        if _dup(conn, emp_id, plan["id"]):
            raise Err("hrm.ben.err.duplicate_enrol")

        def amt(key, default):
            v = str(form.get(key) or "").strip()
            return str(money_in(v, "hrm.ben.err.amount", allow_zero=True)) if v else default
        now = utcnow()
        eid = conn.execute("INSERT INTO hrm_ben_enrolments (plan_id, employee_id, status, start_date, "
                           "employee_contribution, employer_contribution, note, created_by, created_at, updated_at) "
                           "VALUES (?,?,'enrolled',?,?,?,?,?,?,?)",
                           (plan["id"], emp_id, start, amt("employee_contribution", plan["employee_contribution"]),
                            amt("employer_contribution", plan["employer_contribution"]),
                            (form.get("note") or "").strip()[:300] or None, user["username"], now, now)).lastrowid
        bell(conn, [username_of_employee(conn, emp_id)], f"hrm:ben:enrolled:{eid}", "Benefit enrolment",
             f"You are enrolled in {plan['name_en']} from {start}", "/hr/me/benefits")
        audit(conn, user, "hrm_ben_enrol", f"{emp['employee_code']} -> {plan['code']}")
        return eid
    return run(go)


def enrol_many(user, form, apply=False):
    """One plan for a department (dept_id) or everybody in the user's scope (dept_id 'all'), at the plan's own
    contributions and by the same rules as enrol(). Without `apply` it only counts. -> {"plan", "start",
    "ok": how many (would be) enrolled, "refused": {reason key: [employee codes]}}."""
    def go(conn):
        if not can(user, "hrm_ben_manage"):
            raise Err("hrm.ben.err.forbidden")
        plan = _plan(conn, int_in(form.get("plan_id")))
        if not plan:
            raise Err("hrm.ben.err.not_found")
        start = iso_date(form.get("start_date"), required=True, code="hrm.ben.err.date")
        sql, params = scope_clause(user, "e")
        if form.get("dept_id") != "all":
            dept = int_in(form.get("dept_id"))
            if not dept:
                raise Err("hrm.ben.err.dept")
            sql, params = sql + " AND e.dept_id=?", params + [dept]
        if apply:
            _lock_plan(conn, plan["id"])
        me = my_emp(conn, user)
        held = {r["employee_id"] for r in conn.execute("SELECT employee_id FROM hrm_ben_enrolments WHERE plan_id=? "
                                                       "AND status IN ('pending','enrolled')", (plan["id"],)).fetchall()}
        ok, refused, last_days = [], {}, _last_days(conn)
        for r in conn.execute(
                "SELECT e.* FROM prob_employees e WHERE COALESCE(e.is_deleted,0)=0 AND (e.employment_status='active' OR "
                f"(e.employment_status IS NULL AND COALESCE(e.active,1)=1)) AND {sql} ORDER BY e.employee_code",
                params).fetchall():
            why = ("hrm.ben.err.self" if r["id"] == me else "hrm.ben.err.duplicate_enrol" if r["id"] in held
                   else _why_not(plan, dict(r), start, last_days.get(r["id"])))
            if why:
                refused.setdefault(why, []).append(r["employee_code"])
            else:
                ok.append(r["id"])
        if apply and not ok:
            raise Err("hrm.ben.err.nobody")
        if apply:
            now, note = utcnow(), (form.get("note") or "").strip()[:300] or None
            new = bulk_insert(conn, "hrm_ben_enrolments",
                              ("plan_id", "employee_id", "status", "start_date", "employee_contribution",
                               "employer_contribution", "note", "created_by", "created_at", "updated_at"),
                              [(plan["id"], e, "enrolled", start, plan["employee_contribution"],
                                plan["employer_contribution"], note, user["username"], now, now) for e in ok],
                              "RETURNING id, employee_id")
            names = usernames_of(conn, ok)
            bell_many(conn, [(names[r["employee_id"]], f"hrm:ben:enrolled:{r['id']}", "Benefit enrolment",
                              f"You are enrolled in {plan['name_en']} from {start}", "/hr/me/benefits")
                             for r in new if r["employee_id"] in names])
            audit(conn, user, "hrm_ben_enrol_many", f"{plan['code']} from {start}, department {form.get('dept_id')}: "
                  f"{len(ok)} enrolled, {sum(map(len, refused.values()))} refused")
        return {"plan": plan, "start": start, "ok": len(ok), "refused": refused}
    return run(go)


def request_enrolment(user, plan_id, note=""):
    """The employee asks to join an eligible plan: a pending enrolment HR confirms."""
    def go(conn):
        me = my_emp(conn, user)
        if not me:
            raise Err("hrm.ben.err.not_linked")
        plan = _plan(conn, plan_id)
        if not plan:
            raise Err("hrm.ben.err.not_found")
        why = eligibility(conn, plan, me)
        if why:
            raise Err(why)
        _lock_plan(conn, plan_id)
        if _dup(conn, me, plan_id):
            raise Err("hrm.ben.err.duplicate_enrol")
        now = utcnow()
        eid = conn.execute("INSERT INTO hrm_ben_enrolments (plan_id, employee_id, status, start_date, "
                           "employee_contribution, employer_contribution, note, requested_by, created_at, updated_at) "
                           "VALUES (?,?,'pending',?,?,?,?,?,?,?)",
                           (plan_id, me, today(), plan["employee_contribution"], plan["employer_contribution"],
                            (note or "").strip()[:300] or None, user["username"], now, now)).lastrowid
        bell(conn, holders(conn, "hrm_ben_manage"), f"hrm:ben:req:{eid}", "Benefit enrolment request",
             f"An employee asked to join {plan['name_en']}", f"/hr/benefits-admin/enrolments/{eid}")
        audit(conn, user, "hrm_ben_request", f"plan {plan['code']}")
        return eid
    return run(go)


def monthly_deductions(conn, period):
    """Payroll: {employee_id: [(plan code, label, Decimal amount)]}, the employee's monthly share of every
    confirmed enrolment in force on any day of `period` ('YYYY-MM'); one that ended counts to its last month.
    One share per plan: when a plan was ended and started again in the month, the latest enrolment counts."""
    last = {}
    for r in conn.execute(
            "SELECT n.employee_id, p.code, p.name_en, n.employee_contribution FROM hrm_ben_enrolments n "
            "JOIN hrm_ben_plans p ON p.id=n.plan_id WHERE n.status IN ('enrolled','terminated') "
            "AND COALESCE(n.start_date,'')<=? "
            "AND (n.end_date IS NULL OR n.end_date>=?) ORDER BY n.employee_id, p.code, n.start_date, n.id",
            (period + "-31", period + "-01")).fetchall():
        last[r["employee_id"], r["code"]] = (r["code"], r["name_en"], k.money(r["employee_contribution"] or "0"))
    out = {}
    for (emp, _code), share in last.items():
        if share[2] > 0:
            out.setdefault(emp, []).append(share)
    return out


def _enr(conn, eid):
    r = conn.execute("SELECT n.*, p.code AS plan_code, p.name_en AS plan_en, p.name_ar AS plan_ar, "
                     "p.name_tr AS plan_tr, p.plan_type, p.max_dependents FROM hrm_ben_enrolments n "
                     "JOIN hrm_ben_plans p ON p.id=n.plan_id WHERE n.id=?", (eid,)).fetchone()
    return dict(r) if r else None


def _guard_enr(conn, user, eid):
    e = _enr(conn, eid)
    if not e:
        raise Err("hrm.ben.err.not_found")
    _hr_emp(conn, user, e["employee_id"])
    if my_emp(conn, user) == e["employee_id"]:
        raise Err("hrm.ben.err.self")
    return e


def change_status(user, eid, action, form):
    """confirm (pending -> enrolled), waive (pending|enrolled -> waived), terminate (enrolled -> terminated)."""
    def go(conn):
        e = _guard_enr(conn, user, eid)
        now, note = utcnow(), (form.get("note") or "").strip()[:300]
        if action == "confirm":
            if e["status"] != "pending":
                raise Err("hrm.ben.err.state")
            plan = _plan(conn, e["plan_id"])
            start = iso_date(form.get("start_date"), code="hrm.ben.err.date") or e["start_date"] or today()
            why = eligibility(conn, plan, e["employee_id"], start)
            if why:
                raise Err(why)
            conn.execute("UPDATE hrm_ben_enrolments SET status='enrolled', start_date=?, updated_by=?, updated_at=? "
                         "WHERE id=?", (start, user["username"], now, eid))
            msg = f"Your enrolment in {e['plan_en']} is confirmed from {start}"
        elif action == "waive":
            if e["status"] not in ACTIVE:
                raise Err("hrm.ben.err.state")
            if not note:
                raise Err("hrm.msg.reason_required")
            conn.execute("UPDATE hrm_ben_enrolments SET status='waived', note=?, updated_by=?, updated_at=? WHERE id=?",
                         (note, user["username"], now, eid))
            msg = f"Your enrolment in {e['plan_en']} was waived"
        elif action == "terminate":
            if e["status"] != "enrolled":
                raise Err("hrm.ben.err.state")
            end = iso_date(form.get("end_date"), code="hrm.ben.err.date") or today()
            if e["start_date"] and end < e["start_date"]:
                raise Err("hrm.ben.err.date")
            conn.execute("UPDATE hrm_ben_enrolments SET status='terminated', end_date=?, note=COALESCE(?, note), "
                         "updated_by=?, updated_at=? WHERE id=?", (end, note or None, user["username"], now, eid))
            msg = f"Your enrolment in {e['plan_en']} ends on {end}"
        else:
            raise Err("hrm.ben.err.state")
        bell(conn, [username_of_employee(conn, e["employee_id"])], f"hrm:ben:{action}:{eid}", "Benefit enrolment",
             msg, "/hr/me/benefits")
        audit(conn, user, f"hrm_ben_{action}", f"enrolment {eid}")
    return run(go)


def add_dependent(user, eid, form):
    def go(conn):
        e = _guard_enr(conn, user, eid)
        if e["status"] not in ACTIVE:
            raise Err("hrm.ben.err.state")
        name = (form.get("name") or "").strip()[:120]
        rel = form.get("relationship")
        if not name or rel not in RELATIONSHIPS:
            raise Err("hrm.ben.err.required")
        bd = iso_date(form.get("birth_date"), code="hrm.ben.err.date")
        if bd and bd > today():
            raise Err("hrm.ben.err.date")
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_ben_dependents WHERE enrolment_id=?", (eid,)).fetchone()["n"]
        if e["max_dependents"] is not None and n >= e["max_dependents"]:
            raise Err("hrm.ben.err.max_dependents")
        conn.execute("INSERT INTO hrm_ben_dependents (enrolment_id, name, relationship, birth_date, created_by, "
                     "created_at) VALUES (?,?,?,?,?,?)", (eid, name, rel, bd, user["username"], utcnow()))
        audit(conn, user, "hrm_ben_dependent_add", f"enrolment {eid}")
    return run(go)


def remove_dependent(user, eid, dep_id):
    def go(conn):
        _guard_enr(conn, user, eid)
        if not (conn.execute("DELETE FROM hrm_ben_dependents WHERE id=? AND enrolment_id=?", (dep_id, eid)).rowcount
                or 0):
            raise Err("hrm.ben.err.not_found")
        audit(conn, user, "hrm_ben_dependent_remove", f"enrolment {eid} dependent {dep_id}")
    return run(go)


_ENR_SQL = ("SELECT n.*, p.code AS plan_code, p.name_en AS plan_en, p.name_ar AS plan_ar, p.name_tr AS plan_tr, "
            "p.plan_type, p.provider, p.max_dependents, e.employee_code, e.employee_name, e.name_ar AS emp_ar, "
            "(SELECT COUNT(*) FROM hrm_ben_dependents d WHERE d.enrolment_id=n.id) AS n_dep "
            "FROM hrm_ben_enrolments n JOIN hrm_ben_plans p ON p.id=n.plan_id "
            "JOIN prob_employees e ON e.id=n.employee_id ")


def enrolments(user, f, limit=None):
    """HR list (department scope), newest first. f: status, plan_id, q."""
    conn = get_db()
    try:
        sql, params = scope_clause(user, "e")
        q, args = _ENR_SQL + f"WHERE {sql}", list(params)
        if f.get("status") in STATUSES:
            q += " AND n.status=?"
            args.append(f["status"])
        if str(f.get("plan_id") or "").isdigit():
            q += " AND n.plan_id=?"
            args.append(int(f["plan_id"]))
        if f.get("q"):
            q += " AND (LOWER(e.employee_code) LIKE ? OR LOWER(e.employee_name) LIKE ?)"
            args += [f"%{f['q'].lower()}%"] * 2
        return [dict(r) for r in conn.execute(q + " ORDER BY n.id DESC" + (f" LIMIT {int(limit)}" if limit else ""),
                                              args).fetchall()]
    finally:
        conn.close()


def export_rows(user, f):
    """The insurer's list: every enrolment the filters select, with its start and end (the route gates
    hrm_data_export). Contributions only for who may see pay amounts. Audited."""
    from app.services.reports import _cell        # spreadsheet formula-injection guard
    show = can(user, "hrm_pay_amounts_view")
    out = [["employee_code", "employee_name", "name_ar", "plan_code", "plan", "provider", "status", "start_date",
            "end_date", "dependents"] + (["employee_contribution", "employer_contribution"] if show else [])]
    rows = enrolments(user, f)
    for r in rows:
        out.append([_cell(v) for v in [r["employee_code"], r["employee_name"], r["emp_ar"] or "", r["plan_code"],
                                       r["plan_en"], r["provider"] or "", r["status"], r["start_date"] or "",
                                       r["end_date"] or "", r["n_dep"]]
                    + ([r["employee_contribution"] or "", r["employer_contribution"] or ""] if show else [])])

    def go(conn):
        audit(conn, user, "hrm_data_export", f"benefit enrolments: {len(rows)} rows, plan {f.get('plan_id') or 'all'}, "
              f"status {f.get('status') or 'all'}, amounts={'yes' if show else 'no'}")
    run(go)
    return out


def departments(user):
    """The departments that have people in this user's scope."""
    conn = get_db()
    try:
        sql, params = scope_clause(user, "e")
        return [dict(r) for r in conn.execute(
            "SELECT id, name_en, name_ar, name_tr FROM hrm_departments WHERE id IN (SELECT e.dept_id FROM "
            f"prob_employees e WHERE COALESCE(e.is_deleted,0)=0 AND {sql}) ORDER BY name_en", params).fetchall()]
    finally:
        conn.close()


def enrolment_detail(user, eid):
    """HR (benefits view, in scope) or the employee themself; else None."""
    conn = get_db()
    try:
        r = conn.execute(_ENR_SQL + "WHERE n.id=?", (eid,)).fetchone()
        if not r:
            return None
        e = dict(r)
        lvl = level(conn, user, employee(conn, e["employee_id"]), VIEW)
        if lvl not in ("hr", "self"):
            return None
        e["level"] = lvl
        e["dependents"] = [dict(x) for x in conn.execute(
            "SELECT * FROM hrm_ben_dependents WHERE enrolment_id=? ORDER BY id", (eid,)).fetchall()]
        return e
    finally:
        conn.close()


def mine(user):
    """(linked, my enrolments with dependents, [(plan, eligibility error|None)] for active plans)."""
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if not me:
            return False, [], []
        rows = [dict(r) for r in conn.execute(_ENR_SQL + "WHERE n.employee_id=? ORDER BY n.id DESC", (me,)).fetchall()]
        for r in rows:
            r["dependents"] = [dict(x) for x in conn.execute(
                "SELECT * FROM hrm_ben_dependents WHERE enrolment_id=? ORDER BY id", (r["id"],)).fetchall()]
        held = {r["plan_id"] for r in rows if r["status"] in ACTIVE}
        offer = [(p, eligibility(conn, p, me)) for p in plans(conn, active_only=True) if p["id"] not in held]
        return True, rows, offer
    finally:
        conn.close()


def summary(user):
    conn = get_db()
    try:
        sql, params = scope_clause(user, "e")
        by_status = {s: 0 for s in STATUSES}
        by_type = {}
        for r in conn.execute("SELECT n.status, p.plan_type FROM hrm_ben_enrolments n JOIN hrm_ben_plans p ON "
                              f"p.id=n.plan_id JOIN prob_employees e ON e.id=n.employee_id WHERE {sql}",
                              params).fetchall():
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
            if r["status"] in ACTIVE:
                by_type[r["plan_type"]] = by_type.get(r["plan_type"], 0) + 1
        n_plans = conn.execute("SELECT COUNT(*) AS n FROM hrm_ben_plans WHERE active=1").fetchone()["n"]
        return {"by_status": by_status, "by_type": by_type, "active_plans": n_plans,
                "active": by_status["pending"] + by_status["enrolled"]}
    finally:
        conn.close()


def employees_for_select(user, lang="en"):
    conn = get_db()
    try:
        sql, params = scope_clause(user, "e")
        me = my_emp(conn, user)
        return [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE "
            "COALESCE(e.is_deleted,0)=0 AND (e.employment_status='active' OR (e.employment_status IS NULL AND "
            f"COALESCE(e.active,1)=1)) AND e.id!=? AND {sql} ORDER BY e.employee_code LIMIT 20000",
            [me or -1] + params).fetchall()]
    finally:
        conn.close()


# ---- cross-surface --------------------------------------------------------------------
def my_work_items(user):
    if not can(user, "hrm_ben_manage"):
        return []
    conn = get_db()
    try:
        sql, params = scope_clause(user, "e")
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_ben_enrolments n JOIN prob_employees e ON e.id=n.employee_id "
                         f"WHERE n.status='pending' AND {sql}", params).fetchone()["n"]
        return [("hrm.ben.mw.pending", "Benefit requests to confirm", n,
                 "/hr/benefits-admin?tab=enrolments&status=pending")] if n else []
    finally:
        conn.close()


def search(user, q):
    if not can(user, VIEW):
        return []
    conn = get_db()
    try:
        like = f"%{q.lower()}%"
        return [{"type": "benefit_plan", "name": f"{r['code']} · {r['name_en']}", "sub": "Benefit plan",
                 "url": f"/hr/benefits-admin?tab=plans&edit={r['id']}"} for r in conn.execute(
            "SELECT id, code, name_en FROM hrm_ben_plans WHERE LOWER(code) LIKE ? OR LOWER(name_en) LIKE ? "
            "OR LOWER(COALESCE(name_ar,'')) LIKE ? ORDER BY code LIMIT 5", (like, like, like)).fetchall()]
    finally:
        conn.close()

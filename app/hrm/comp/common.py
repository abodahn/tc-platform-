"""HR lane F shared helpers (compensation, benefits, expenses).

Who may see whom reuses lane A's employee scope (app/hrm/core/services): 'self' / 'team' /
'hr'. A lane-F HR permission (e.g. hrm_comp_view) gives the 'hr' level within the user's
department scope even without hrm_core_view. Every function that writes takes an open conn
and never commits unless it says so; Err(code) carries an i18n key.
"""
import json
from decimal import Decimal, InvalidOperation

from app.db import get_db, utcnow
from app.hrm import contracts as k, workflow as wf
from app.hrm.dbx import bulk_insert
from app.security import user_has_permission


class Err(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def can(user, perm):
    return bool(user) and user_has_permission(user, perm)


def today():
    from app.timefmt import now_local
    return now_local().date().isoformat()


def iso_date(v, required=False, code="hrm.comp.err.date"):
    from datetime import date
    s = str(v or "").strip()[:10]
    if not s:
        if required:
            raise Err(code)
        return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise Err(code)


def money_in(v, code="hrm.comp.err.amount", allow_zero=False):
    """Decimal (0.01) from a form value; never float. Commas are thousands separators."""
    s = str(v if v is not None else "").replace(",", "").strip()
    try:
        m = k.money(s)
    except (InvalidOperation, ValueError, TypeError):
        raise Err(code)
    if m < 0 or (m == 0 and not allow_zero):
        raise Err(code)
    return m


def pct_in(v, code="hrm.comp.err.pct", lo=Decimal("-100"), hi=Decimal("1000")):
    s = k.western(v).replace("%", "").strip()
    if not s:
        return None
    try:
        p = Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise Err(code)
    if not p.is_finite() or not lo <= p <= hi:      # NaN first: comparing NaN raises
        raise Err(code)
    return p


def int_in(v):
    """A form id: a malformed value is 0 (-> 'not found'), never a 500."""
    s = str(v if v is not None else "").strip()
    return int(s) if s.isdigit() else 0


def dec(v):
    try:
        return Decimal(str(v)) if v not in (None, "") else None
    except InvalidOperation:
        return None


def fmt(v):
    d = dec(v)
    return "—" if d is None else f"{d:,.2f}"


def masker(show):
    """Template money(): '•••' when the viewer may not see amounts."""
    return (lambda v: fmt(v) if v not in (None, "") else "—") if show else (lambda v: "•••" if v not in (None, "") else "—")


def run(fn):
    """fn(conn) in one transaction -> (result, None) or (None, error code)."""
    conn = get_db()
    try:
        out = fn(conn)
        conn.commit()
        return out, None
    except Err as e:
        conn.rollback()
        return None, e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def audit(conn, user, action, detail):
    conn.execute("INSERT INTO audit_logs (username, action, detail, ip, created_at) VALUES (?,?,?,?,?)",
                 ((user or {}).get("username") or "system", action, str(detail)[:500], "", utcnow()))


def bell(conn, usernames, key, title, message, link):
    """One bell row per user (module hrm), de-duplicated on ext_key; inside the caller's transaction."""
    now = utcnow()
    for u in sorted(set(filter(None, usernames))):
        ext = f"{key}:{u}"
        if conn.execute("SELECT id FROM notifications WHERE ext_key=?", (ext,)).fetchone():
            continue
        conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                     "created_at) VALUES ('info','hrm',?,?,?,?,?,?)", (title, message, u, link, ext, now))


def holders(conn, perm):
    return [r["username"] for r in conn.execute(
        "SELECT username, role, extra_perms FROM users WHERE is_active=1").fetchall()
        if user_has_permission({"role": r["role"], "extra_perms": r["extra_perms"]}, perm)]


def username_of_employee(conn, emp_id):
    uid = wf._user_of_employee(conn, emp_id)
    r = uid and conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
    return r["username"] if r else None


def usernames_of(conn, emp_ids):
    """{employee_id: username} of `emp_ids` who have a verified account (one query for any number of people)."""
    want = set(emp_ids)
    return {r["id"]: r["username"] for r in conn.execute("SELECT e.id, u.username " + wf._LINK).fetchall()
            if r["id"] in want}


def bell_many(conn, rows):
    """bell() for a whole run: [(username, ext_key, title, message, link)], a few round trips in all. The keys
    are new by nature (a fresh enrolment, a cycle applied once), so nothing is looked up first."""
    now = utcnow()
    bulk_insert(conn, "notifications", ("severity", "module", "title", "message", "target_user", "link", "ext_key",
                                        "created_at"),
                [("info", "hrm", title, message, u, link, f"{key}:{u}", now) for u, key, title, message, link in rows])


def my_emp(conn, user):
    return wf._employee_of_user(conn, user["id"]) if user else None


def employee(conn, emp_id, lang="en"):
    from app.hrm.core import services as S
    return S.get_employee(conn, emp_id, lang) if emp_id else None


def level(conn, user, emp, hr_perm):
    """'self' / 'team' / 'hr' / None for one employee row. 'hr' needs this lane's HR permission
    (`hr_perm`) and the user's department scope (users.scope_department); 'team' = a direct report."""
    from app.hrm.core import services as S
    if not emp or not user:
        return None
    me = my_emp(conn, user)
    if me and me == emp["id"]:
        return "self"
    if can(user, hr_perm):
        sql, params = S.dept_scope_sql(user, "e")
        if conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp["id"]] + params).fetchone():
            return "hr"
    if me and emp.get("manager_employee_id") == me:
        return "team"
    return None


def team_ids(conn, me):
    if not me:
        return []
    return [r["id"] for r in conn.execute("SELECT id FROM prob_employees WHERE manager_employee_id=? "
                                          "AND COALESCE(is_deleted,0)=0", (me,)).fetchall()]


def scope_clause(user, alias="e"):
    from app.hrm.core import services as S
    return S.dept_scope_sql(user, alias)


def name_of(r, lang):
    return (r.get("name_ar") if lang == "ar" and r.get("name_ar") else None) or r.get("employee_name")


def org_name(r, lang, base="name"):
    return r.get(f"{base}_{lang}") or r.get(f"{base}_en")


def sign(conn, task, decision, user, digest):
    """A step marked requires_signature needs the approver's saved digital signature
    (users.sig_png, /profile); the task gets a verifiable sig_ref."""
    import hashlib
    if decision != "approve" or not task.get("requires_signature"):
        return None
    r = conn.execute("SELECT sig_png FROM users WHERE id=?", (user["id"],)).fetchone()
    if not r or not (r["sig_png"] or "").strip():
        return "hrm.comp.err.signature_required"
    sig = hashlib.sha256(r["sig_png"].encode("utf-8")).hexdigest()
    ref = "SIG-" + hashlib.sha256(f"{task['id']}|{user['id']}|{digest}|{sig}".encode()).hexdigest()[:24].upper()
    conn.execute("UPDATE hrm_wf_tasks SET sig_ref=? WHERE id=?", (ref, task["id"]))
    return None


def wf_panel(user, inst_id):
    """State, history and the tasks this user may act on, for one workflow instance."""
    if not inst_id:
        return None
    st = wf.state(inst_id)
    if not st:
        return None
    import json
    steps = {s["key"]: s for s in json.loads(st.get("definition_json") or "{}").get("steps", ())}
    mine = [t for t in wf.pending_for(user) if t["instance_id"] == inst_id]
    for t in mine:
        t["can_reject"] = bool(steps.get(t["step_key"], {}).get("on_reject"))
    return {"state": st, "history": wf.history(inst_id), "mine": mine}


WF_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed", "not_assignee": "hrm.msg.not_assignee",
          "self_approval": "hrm.msg.self_approval", "reject_not_allowed": "hrm.msg.reject_not_allowed",
          "reason_required": "hrm.msg.reason_required", "bad_decision": "hrm.msg.bad_decision"}


def wf_error(code):
    return WF_ERR.get(code, code if str(code).startswith("hrm.") else "hrm.msg.save_failed")


# ---- lane F processes on the shared approvals page / my-work: open the record, never act there ----
TITLE_KEYS = {"pf_comp_cycle": "hrm.comp.proc.title", "pf_exp_claim": "hrm.exp.proc.title"}


def record_url(task):
    """The page that owns a lane-F engine task (it carries the gates: ctx sync, signature), else None."""
    pk = (task or {}).get("process_key")
    if pk == "pf_comp_cycle":
        cid = json.loads(task.get("context_json") or "{}").get("cycle_id")
        return f"/hr/comp/cycles/{int(cid)}" if cid else "/hr/comp/cycles"
    if pk == "pf_exp_claim":
        cid = json.loads(task.get("context_json") or "{}").get("claim_id")
        return f"/hr/expenses/{int(cid)}" if cid else "/hr/expenses/queue"
    return None


def decorate_tasks(tasks):
    for t in tasks:
        url = record_url(t)
        if url:
            t["open_url"], t["title_key"] = url, TITLE_KEYS[t["process_key"]]
    return tasks


def task_record_url(task_id):
    conn = get_db()
    try:
        r = conn.execute("SELECT i.process_key, i.context_json FROM hrm_wf_tasks t JOIN hrm_wf_instances i "
                         "ON i.id=t.instance_id WHERE t.id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    return record_url(dict(r)) if r else None


def nav_hidden(user):
    """Sidebar keys to hide: the "my team's" merit / expense entries are for a manager with direct
    reports who has no HR comp / expense view (that view has its own entry)."""
    if not can(user, "hrm_self"):
        return ()
    comp = can(user, ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve"))
    exp = can(user, ("hrm_exp_view", "hrm_exp_manage", "hrm_exp_approve"))
    mgr = False
    if not (comp and exp):
        conn = get_db()
        try:
            mgr = wf.nav_facts(conn, user)["live_reports"]
        except Exception:
            conn.rollback()
        finally:
            conn.close()
    return tuple(key for key, hide in (("hrm_comp_team", comp or not mgr), ("hrm_exp_team", exp or not mgr)) if hide)

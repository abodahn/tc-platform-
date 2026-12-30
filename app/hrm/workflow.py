"""
HR workflow engine — small, generic, driven by the definitions in processes.py.

  start(process_key, subject_type, subject_id, requester_user, context)
  act(task_id, user, decision, reason, data=None)      decision: approve | reject
  pending_for(user) / overdue(now) / history(instance_id)

Fixed controls: only the assignee, a holder of the task's role, or an active
delegate may act; the requester and the subject employee (or a delegate of either)
never act on a 'decision' step of their case; nobody decides two decision steps of one
instance, directly or by delegation; an account limited to a department (users.scope_department) takes no
desk step about an employee outside it; a step nobody left can take goes to a named backup
role (BACKUP), and when there is none the super admins are rung; a reject
needs a reason; a closed task cannot be acted on twice (atomic status flip). Every
transition is written to hrm_wf_log. A running instance keeps the definition it
started with (definition_json). Bell rows go to the next assignees after the
commit, deduplicated on notifications.ext_key, and never raise into the caller.
"""
import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from app.db import get_db, utcnow, _open_db


def _settings():
    """Read on its own connection, before any write: a failed read can never abort
    or roll back the caller's (possibly request-shared) transaction."""
    c = _open_db()
    try:
        return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM hrm_settings")}
    except Exception:
        return {}
    finally:
        c.close()


def _above_threshold(ctx, st):
    """P2.4 (owner decision 2026-11-29): a transfer with no pay impact stops at the
    HR Manager; a promotion / raise / paid transfer above the configured % goes to
    the FM. A missing or unknown kind, or a bad number, routes to the FM (stricter).
    Lane A: compared in Decimal on the unrounded %, and a pay cut beyond the threshold
    (abs) goes to the FM too — the largest pay impact is never decided below it."""
    kind, pct = ctx.get("kind"), ctx.get("change_pct")
    if kind == "transfer" and not pct:
        return False
    if kind not in ("promotion", "salary", "transfer"):
        return True
    if pct in (None, ""):          # a promotion / raise with no % given: the stricter side
        return True
    try:
        return abs(Decimal(str(pct or 0))) > Decimal(str(st.get("p24_fm_threshold_pct") or 0))
    except (TypeError, ValueError, InvalidOperation):
        return True


# Per-process behaviour: HOOKS[process_key](conn, inst, ctx, step_key, decision, user, data)
# runs inside act()'s transaction after the transition (inst re-read, so status /
# current_step are the new ones). Returning an error code vetoes the act: the whole
# transition is rolled back and act() returns {"ok": False, "error": code}.
HOOKS = {}


# Named predicates usable as a step `condition`; a false condition skips the step.
CONDITIONS = {
    "match": lambda c, s: bool(c.get("match")),
    "not_match": lambda c, s: not c.get("match"),
    "local_hiring": lambda c, s: bool(c.get("local_hiring", True)),
    "not_local_hiring": lambda c, s: not c.get("local_hiring", True),
    "exception": lambda c, s: bool(c.get("exception")),
    # unset -> deduction runs; only a resignation owes notice (lane A: not for an employer-side exit)
    "not_notice_served": lambda c, s: c.get("kind", "resignation") == "resignation"
    and not c.get("notice_served", False),
    "above_threshold": _above_threshold,
    # lane B (P2.2 requests): decision 7 — leave longer than time.leave_hr_days also goes to the
    # HR manager. Unset (the default, until HR decides) = the direct manager alone, as in the deck.
    "leave_above_hr_days": lambda c, s: (c.get("kind") == "leave" and _num(s.get("time.leave_hr_days")) is not None
                                         and _num(c.get("days")) is not None
                                         and _num(c.get("days")) > _num(s.get("time.leave_hr_days"))),
    # lane E (p7a_appraisal): the cycle asks for a self review AND the employee has an account
    "perf_self_review": lambda c, s: bool(c.get("self_review")),
}


def _num(v):
    from decimal import Decimal, InvalidOperation
    try:
        return Decimal(str(v).strip()) if str(v or "").strip() else None
    except InvalidOperation:
        return None


# --- lane B: close hooks + cancel --------------------------------------------
# ON_CLOSE[process_key](conn, inst, status, outcome) runs inside the closing transaction
# (completed / rejected / cancelled), so a request's side effects commit with the decision.
ON_CLOSE = {}


def _today():
    try:
        from app.timefmt import now_local
        return now_local().date().isoformat()        # a delegation is a Cairo-day range
    except Exception:
        return utcnow()[:10]


def _plus_hours(h):
    return (datetime.strptime(utcnow(), "%Y-%m-%d %H:%M:%S")
            + timedelta(hours=float(h or 0))).strftime("%Y-%m-%d %H:%M:%S")


def _log(conn, inst_id, action, actor, from_step=None, to_step=None, reason=None, task_id=None):
    conn.execute("INSERT INTO hrm_wf_log (instance_id, task_id, from_step, to_step, action, actor, "
                 "reason, at) VALUES (?,?,?,?,?,?,?,?)",
                 (inst_id, task_id, from_step, to_step, action, actor, reason, utcnow()))


# --- who is who ------------------------------------------------------------
# Only the HR-verified link counts (prob_employees.user_id + users.hrm_link_verified,
# both set by services.link_user). users.employee_id is self-typed at signup: never trusted.
_LINK = ("FROM prob_employees e JOIN users u ON u.id = e.user_id "
         "WHERE u.is_active=1 AND u.hrm_link_verified=1 ")


def _user_of_employee(conn, emp_id):
    if not emp_id:
        return None
    r = conn.execute("SELECT u.id " + _LINK + "AND e.id=?", (emp_id,)).fetchone()
    return r["id"] if r else None


def _req_memo(name):
    """A per-GET-request dict (None outside a request or on a write request). Kept on the request
    itself, not flask.g: g outlives one request when an app context is already pushed (tests)."""
    from flask import has_request_context, request
    if not has_request_context() or request.method != "GET":
        return None
    return request.environ.setdefault("tc." + name, {})


def _employee_of_user(conn, uid):
    memo = _req_memo("_hrm_emp_of")   # the sidebar and /my-work ask this many times per page
    if memo is not None and uid in memo:
        return memo[uid]
    r = conn.execute("SELECT e.id " + _LINK + "AND u.id=? ORDER BY e.id LIMIT 1", (uid,)).fetchone()
    eid = r["id"] if r else None
    if memo is not None:
        memo[uid] = eid
    return eid


def nav_facts(conn, user):
    """Sidebar facts about the signed-in employee in ONE query, once per request: their employee
    id, whether anyone reports to them (any / not deleted) and whether they head a dept/section."""
    none = {"emp": None, "reports": False, "live_reports": False, "head": False}
    uid = (user or {}).get("id")
    if not uid or not user.get("hrm_link_verified"):   # _LINK needs a verified link: nothing to ask
        return none
    memo = _req_memo("_hrm_nav_facts")
    if memo is not None and uid in memo:
        return memo[uid]
    r = conn.execute(
        "SELECT e.id AS emp, "
        "EXISTS (SELECT 1 FROM prob_employees x WHERE x.manager_employee_id=e.id) AS rep, "
        "EXISTS (SELECT 1 FROM prob_employees x WHERE x.manager_employee_id=e.id "
        "AND COALESCE(x.is_deleted,0)=0) AS live, "
        "(EXISTS (SELECT 1 FROM hrm_departments d WHERE d.head_employee_id=e.id) OR "
        "EXISTS (SELECT 1 FROM hrm_sections s WHERE s.head_employee_id=e.id)) AS head "
        + _LINK + "AND u.id=? ORDER BY e.id LIMIT 1", (uid,)).fetchone()
    out = none if not r else {"emp": r["emp"], "reports": bool(r["rep"]),
                              "live_reports": bool(r["live"]), "head": bool(r["head"])}
    if memo is not None:
        memo[uid] = out
        _req_memo("_hrm_emp_of")[uid] = out["emp"]
    return out


def _subject_employee(inst, ctx):
    return inst["subject_id"] if inst["subject_type"] == "employee" else ctx.get("employee_id")


def _subject_map(conn, emps):
    """{employee id: their account(s)}. An unverified self-typed users.employee_id never
    grants authority, but it may safely remove it, so a claim on the subject's code counts."""
    emps, out = sorted({e for e in emps if e}), {}
    if emps:
        for r in conn.execute(
                "SELECT e.id AS emp, u.id AS uid FROM prob_employees e JOIN users u ON e.employee_code = u.employee_id "
                "OR (u.id = e.user_id AND u.is_active=1 AND u.hrm_link_verified=1) "
                f"WHERE e.id IN ({','.join('?' * len(emps))})", emps).fetchall():
            out.setdefault(r["emp"], set()).add(r["uid"])
    return out


def _subject_users(conn, emp):
    return _subject_map(conn, [emp]).get(emp, set())


def _blocked(conn, inst, ctx, step=None):
    """Users who may never decide this case: the requester (but see _LINE) and the subject employee."""
    return {u for u in {inst["requester_user_id"]} if u and (inst["process_key"], step) not in _LINE} | _subject_users(conn, _subject_employee(inst, ctx))


def outside_dept(conn, emps):
    """{employee id: the active accounts limited (users.scope_department) to another department than theirs}."""
    from app.security import user_permissions
    ids = sorted({e for e in emps if e})
    lim = [r for r in conn.execute(
        "SELECT id, role, extra_perms, LOWER(TRIM(scope_department)) AS dept FROM users WHERE is_active=1 AND "
        "COALESCE(TRIM(scope_department),'')<>''").fetchall() if "*" not in user_permissions(dict(r))] if ids else ()
    if not lim:
        return {e: set() for e in ids}
    dept = {r["id"]: {r["a"], r["b"]} for r in conn.execute(          # the rule of core.services.dept_scope_sql
        "SELECT e.id, LOWER(TRIM(e.department)) AS a, LOWER(TRIM(d.name_en)) AS b FROM prob_employees e "
        f"LEFT JOIN hrm_departments d ON d.id=e.dept_id WHERE e.id IN ({','.join('?' * len(ids))})", ids).fetchall()}
    return {e: {u["id"] for u in lim if u["dept"] not in dept.get(e, ())} for e in ids}


def _outside(conn, tasks):
    """{task id: the accounts whose department limit bars them from it}: every desk step about an employee outside
    it. Never whoever holds a person's own step by name (line manager, requester, the employee)."""
    emp = {t["id"]: _subject_employee(t, json.loads(t["context_json"] or "{}")) for t in tasks}
    far = outside_dept(conn, emp.values())
    return {t["id"]: far.get(emp[t["id"]], set()) - (
        set() if (t["assignee_scope"] or "").startswith("role:") else {t["assignee_user_id"]}) for t in tasks}


def _bars(conn, tasks):
    """{task id: the users who may not take that step}. Any step: the subject, except a 'task' addressed
    to them by name (their self review), and the accounts limited to another department (_outside). A decision:
    also the requester and whoever already decided another decision step of the instance; of an appraisal, also
    whoever rated the employee (_raters). A step of _OTHER_HAND: also whoever decided the steps it names. `tasks` are rows of _TASK_SQL."""
    if not tasks:
        return {}
    emp, far = {t["id"]: _subject_employee(t, json.loads(t["context_json"] or "{}")) for t in tasks}, _outside(conn, tasks)
    subj, done = _subject_map(conn, emp.values()), {}
    other = lambda t: _OTHER_HAND.get((t["process_key"], t["step_key"]), ())        # noqa: E731
    ids = sorted({t["instance_id"] for t in tasks if t["kind"] == "decision" or other(t)})
    if ids:
        for r in conn.execute("SELECT instance_id, step_key, acted_by FROM hrm_wf_tasks WHERE kind='decision' AND "
                              f"acted_by IS NOT NULL AND instance_id IN ({','.join('?' * len(ids))})", ids).fetchall():
            done.setdefault(r["instance_id"], []).append((r["step_key"], r["acted_by"]))
    out, rated = {}, _raters(conn, {t["instance_id"] for t in tasks if t["kind"] == "decision" and t["process_key"] == "p7a_appraisal"})
    for t in tasks:
        bar = set(subj.get(emp[t["id"]], ()))
        if t["kind"] == "decision":
            bar |= rated.get(t["instance_id"], set())
            if (t["process_key"], t["step_key"]) not in _LINE:
                bar |= {t["requester_user_id"]} | {u for s, u in done.get(t["instance_id"], ()) if s != t["step_key"] and (t["process_key"], s) not in _LINE}
            elif t["step_key"] == "fm_approval":            # who reviewed it for HR does not approve it too, as his substitute
                bar |= {u for s, u in done.get(t["instance_id"], ()) if s == "calibration"}
        else:
            bar.discard(t["assignee_user_id"])
            bar |= {u for s, u in done.get(t["instance_id"], ()) if s in other(t)}
        out[t["id"]] = (bar | far[t["id"]]) - {None}
    return out


def _raters(conn, ids):
    """{appraisal instance: who gave the ratings and the direct manager now}: the rules of the appraisal refuse them
    as confirmer or signer (perf._pre_hook), so the step must reach somebody else."""
    ids = sorted(ids)
    return {r["i"]: {r["rater"], r["boss"]} for r in conn.execute(
        "SELECT r.wf_instance_id AS i, r.manager_user_id AS rater, u.id AS boss FROM hrm_appr_reviews r JOIN prob_employees e "
        "ON e.id=r.employee_id LEFT JOIN prob_employees m ON m.id=e.manager_employee_id LEFT JOIN users u ON u.id=m.user_id "
        f"AND u.is_active=1 AND u.hrm_link_verified=1 WHERE r.wf_instance_id IN ({','.join('?' * len(ids))})", ids).fetchall()} if ids else {}


def _as_task(inst, kind, step_key, uid=None, scope="role:"):
    """One step of one instance shaped like a row of _TASK_SQL (uid = the person it is addressed to by name,
    scope = the step's `assignee`; the default is a desk's step)."""
    return {"id": 0, "instance_id": inst["id"], "process_key": inst["process_key"], "kind": kind, "step_key": step_key,
            "assignee_user_id": uid, "assignee_scope": scope, "subject_type": inst["subject_type"],
            "subject_id": inst["subject_id"], "requester_user_id": inst["requester_user_id"], "context_json": inst["context_json"]}


def _bar(conn, inst, *step):
    """_bars() for one step of one instance; `step` as in _as_task()."""
    return _bars(conn, [_as_task(inst, *step)])[0]


# (process, work step): the decisions whose signer never does that work too: one person must not approve a
# loan (as a delegate, say) and pay it out. Not the monthly payroll: there Finance does both by design.
_OTHER_HAND = {("p23a_advance", "disburse"): ("payroll_manager",)}
# The manager above who confirms a supervisor's marks, and the factory manager who approves what HR reviewed, speak for the line,
# not for HR: it bars them from no HR step (the factory manager stands in for the HR manager's signature) and no HR step bars
# them from it (but see _bars: HR's own review does, at the factory manager's step). Nor does having been the direct manager when the cycle was launched (the instance's requester).
_LINE = {("p7a_appraisal", "manager_confirm"), ("p7a_appraisal", "fm_approval")}


# --- stand-ins: role map + backup roles --------------------------------------------------
# When nobody active and unblocked holds a step's role, the step goes to the first of these with
# somebody who can act (and on from there). Any HR desk not listed goes to the HR manager.
BACKUP = {"hr_manager": ("factory_manager", "ceo"), "payroll_manager": ("hr_manager",),
          "finance_payroll": ("factory_manager", "ceo"), "factory_manager": ("ceo",), "ceo": ("factory_manager",),
          "hr_personnel": ("hr_personnel_manager", "hr_manager")}
# work steps done on the employee file: HR administration may open that file, the factory manager may not
_RECORD_WORK = ("p21_employee_file",)
# personnel work the personnel manager does not stand in for: they sign that file themselves (p21), or have
# no right to do it (onboarding, travel desk)
_NOT_PERSONNEL_MANAGER = ("p21_employee_file", "p14_onboarding", "trv_travel")
# a last signature that closes by itself when nobody else is left and its own signer already approved the case
# for somebody else, or raised it: others have decided it by then, and no side effect hangs on the step
_CLOSED_BY_STAND_IN = {("p11_requisition", "ceo")}
# processes whose record only some may open: a backup without that right would never see the step
_NEED = {"p8_er_case": "hrm_er_view", "p8_er_appeal": "hrm_er_view",
         "p9_campaign": "hrm_engage_view", "p9_policy": "hrm_engage_view"}
ROLE_MAP_KEY = "wf.role_map"       # hrm_settings: {"<HR role>": ["<existing role>", ...]}; empty until a super admin sets it


def role_map(conn):
    r = conn.execute("SELECT value FROM hrm_settings WHERE key=?", (ROLE_MAP_KEY,)).fetchone()
    try:
        m = json.loads((r["value"] if r else "") or "{}")
        return {k: [x for x in v if isinstance(x, str)] for k, v in m.items() if isinstance(v, list)}
    except (ValueError, AttributeError):
        return {}


def _acting_roles(role, rmap):
    """The account roles that may take a step of `role` ('a|b'): the role(s) + the ones standing for them."""
    rs = {r for r in (role or "").split("|") if r}
    return rs | {x for r in rs for x in rmap.get(r, ())}


def _holders(conn, role, rmap, need=None, users=None):
    """`users` = the active accounts (id, role, extra_perms) when the caller has read them already."""
    from app.security import user_has_permission
    rs = sorted(_acting_roles(role, rmap))
    if users is None:
        users = conn.execute("SELECT id, role, extra_perms FROM users WHERE is_active=1 AND role IN (%s)"
                             % ",".join("?" * len(rs)), rs).fetchall() if rs else ()
    return {r["id"] for r in users if r["role"] in rs and (not need or user_has_permission(dict(r), need))}


def _backup(conn, role, bar, rmap, pk=None, kind=None, users=None):
    """(role, user ids) of the first desk with somebody who may act: the step's own role, else its
    backups. Nobody at all: (role, empty set). `users` as in _holders()."""
    todo, seen = [role], []
    while todo:
        r = todo.pop(0)
        if r in seen:
            continue
        seen.append(r)
        ids = _holders(conn, r, rmap, _NEED.get(pk), users) - bar
        if ids:
            return r, ids
        for x in r.split("|"):
            if x == "hr_manager" and kind == "task" and pk in _RECORD_WORK:
                todo.append("hr_admin")
            todo += [b for b in BACKUP.get(x, ("hr_manager",))
                     if b != "hr_personnel_manager" or pk not in _NOT_PERSONNEL_MANAGER]
    return role, set()


def _signed_before(conn, inst, ctx, step, rmap):
    """True when nobody can take this last signature because its own signer has already had their say."""
    if (inst["process_key"], step["key"]) not in _CLOSED_BY_STAND_IN:
        return False
    role = step["assignee"][5:]
    bar = _bar(conn, dict(inst, context_json=json.dumps(ctx)), step["kind"], step["key"])
    return bool(_holders(conn, role, rmap) & bar) and not _backup(conn, role, bar, rmap, inst["process_key"])[1]


_SIGNED_WHY = "already approved or raised by the same person"
_NOBODY_WHY = "nobody who may take it"


def _active(conn, uid):
    return bool(uid and conn.execute("SELECT 1 AS x FROM users WHERE id=? AND is_active=1", (uid,)).fetchone())


def _manager_of(conn, emp_id):
    if not emp_id:
        return None
    r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return _user_of_employee(conn, r["manager_employee_id"]) if r else None


def _manager_above(conn, emp_id):
    """The account of the direct manager's own manager, for somebody nobody reports to; None for who leads people."""
    r = conn.execute("SELECT m.manager_employee_id AS up FROM prob_employees e JOIN prob_employees m ON m.id=e.manager_employee_id "
                     "WHERE e.id=? AND NOT EXISTS (SELECT 1 FROM prob_employees x WHERE x.manager_employee_id=e.id AND COALESCE(x.is_deleted,0)=0 "
                     "AND (x.employment_status='active' OR (x.employment_status IS NULL AND COALESCE(x.active,1)=1)))", (emp_id,)).fetchone()
    return _user_of_employee(conn, r["up"]) if r else None


def _resolve(conn, inst, ctx, assignee, fallback=None):
    """(assignee_user_id, assignee_role). A person nobody can be found for falls
    back to role hr_manager (or the step's own `fallback_role`) — the caller logs it."""
    subj_emp = _subject_employee(inst, ctx)
    if assignee.startswith("role:"):
        return None, assignee[5:]
    uid = None
    if assignee == "requester":
        uid = inst["requester_user_id"] if _active(conn, inst["requester_user_id"]) else None
    elif assignee == "subject_employee":
        uid = _user_of_employee(conn, subj_emp)
    elif assignee == "manager_of:subject":
        uid = _manager_of(conn, subj_emp)
    elif assignee == "manager_above:subject":
        uid = _manager_above(conn, subj_emp)
    elif assignee == "manager_of:requester":
        uid = _manager_of(conn, _employee_of_user(conn, inst["requester_user_id"]))
    return (uid, None) if uid else (None, fallback or "hr_manager")


# process -> the word in its rights: hrm_<word>_approve signs its decisions, hrm_<word>_manage does its work
_AREA = {"p11_requisition": "recruit", "p12_sourcing": "recruit", "p13_selection": "recruit", "p14_onboarding": "onboard",
         "p21_employee_file": "core", "p22_attendance": "time", "p22_request": "time", "p23_payroll": "payroll",
         "p23a_advance": "payroll", "p24_job_change": "changes", "p25_exit": "exit", "pf_comp_cycle": "comp",
         "pf_exp_claim": "exp", "p7a_appraisal": "perf", "p7a_training": "learn", "p8_er_case": "er",
         "p8_er_appeal": "er", "p9_campaign": "engage", "p9_policy": "engage", "trv_travel": "travel"}


def desk(task):
    """The role desk ('a|b') a step belongs to, also while one person holds it by name; '' = a person's own
    step (the line manager, the requester, the employee)."""
    scope = task["assignee_scope"] or ""
    return task["assignee_role"] or (scope[5:] if scope.startswith("role:") else "")


def can_carry(process_key, kind, role, to, rmap=None):
    """May `to` do this kind of step of desk `role` ('a|b') for somebody else: they hold the HR rights the desk
    uses for it (all its rights when the process has none of its own), or are its stand-in or backup desk."""
    from app.security import user_has_permission, user_permissions
    q, need = user_permissions(to), _NEED.get(process_key)
    if not role or "*" in q:
        return True
    if need and not user_has_permission(to, need):
        return False
    for r in role.split("|"):
        if to.get("role") in _acting_roles(r, rmap or {}) | set(BACKUP.get(r, ("hr_manager",))):
            return True
        mine = {p for p in user_permissions({"role": r}) if p.startswith("hrm_") and p.endswith(("_approve", "_manage"))}
        here = {p for p in mine if p.startswith(f"hrm_{_AREA.get(process_key)}_")}
        want = kind == "decision" and {p for p in here if p.endswith("_approve")} or here or mine
        if want and want <= q:
            return True
    return False


def lent_steps(conn, frm, to):
    """(carried, left): the [(process_key, step_key)] of `frm`'s role a delegation to `to` does / does not hand over."""
    from .processes import PROCESSES
    rmap, out = role_map(conn), ([], [])
    for pk, d in PROCESSES.items():
        for s in d["steps"]:
            role = desk({"assignee_role": None, "assignee_scope": s["assignee"]})
            if role and frm.get("role") in _acting_roles(role, rmap):
                out[0 if can_carry(pk, s["kind"], role, to, rmap) else 1].append((pk, s["key"]))
    return out


def _delegators(conn, uid):
    """[(from_user_id, from_role)] delegating to uid today; _may_act checks step by step what that hands over."""
    d = _today()
    return [(r["from_user_id"], r["role"]) for r in conn.execute(
        "SELECT d.from_user_id, u.role FROM hrm_delegations d JOIN users u ON u.id = d.from_user_id "
        "WHERE d.to_user_id=? AND d.active=1 AND d.start_date<=? AND d.end_date>=? AND u.is_active=1",
        (uid, d, d)).fetchall()]


def _may_act(conn, task, user, blocked=(), delegators=None, rmap=None):
    """(allowed, delegated_from_user_id) for a task row with its process_key. A delegator in `blocked` lends no
    authority, and a delegate takes only the kinds of step they may do themselves (can_carry)."""
    rmap = role_map(conn) if rmap is None else rmap
    roles = _acting_roles(task["assignee_role"], rmap)
    if task["assignee_user_id"] and task["assignee_user_id"] == user["id"]:
        return True, None
    if roles and user.get("role") in roles:
        return True, None
    for frm, frole in (_delegators(conn, user["id"]) if delegators is None else delegators):
        if frm in blocked:
            continue
        if ((task["assignee_user_id"] and frm == task["assignee_user_id"]) or (roles and frole in roles)) \
                and can_carry(task["process_key"], task["kind"], desk(task), user, rmap):
            return True, frm
    return False, None


# --- engine ------------------------------------------------------------------
def _steps(defn):
    return {s["key"]: s for s in defn["steps"]}


def _close(conn, inst, status, outcome, actor, from_step):
    now = utcnow()
    conn.execute("UPDATE hrm_wf_instances SET status=?, outcome=?, current_step='end', closed_at=?, "
                 "updated_at=? WHERE id=?", (status, outcome, now, now, inst["id"]))
    _log(conn, inst["id"], "end:" + status, actor, from_step, "end", outcome)
    hook = ON_CLOSE.get(inst["process_key"])          # lane B
    if hook:
        hook(conn, inst, status, outcome)


def _enter(conn, inst, defn, ctx, key, actor, from_step, outbox, st):
    steps = _steps(defn)
    last = steps.get(from_step) if from_step else None
    while True:
        if key == "end":
            _close(conn, inst, "completed", (last or {}).get("end_status") or "completed", actor,
                   (last or {}).get("key"))
            return
        step = steps[key]
        grp = step.get("parallel_group")
        members = [s for s in defn["steps"] if s.get("parallel_group") == grp] if grp else [step]
        live = [m for m in members
                if not m.get("condition") or CONDITIONS[m["condition"]](ctx, st)]
        if not live:
            _log(conn, inst["id"], "skip", "system", key, step["on_approve"], step.get("condition"))
            last, key = step, step["on_approve"]
            continue
        rmap = role_map(conn)
        if step.get("optional"):                # only its own person or desk takes it: no backup, the case goes on without it
            uid, role = _resolve(conn, inst, ctx, step["assignee"])
            who = {uid} - {None} if not step["assignee"].startswith("role:") else _holders(conn, role, rmap)
            if not who - _bar(conn, dict(inst, context_json=json.dumps(ctx)), step["kind"], key, uid, step["assignee"]):
                _log(conn, inst["id"], "skip", "system", key, step["on_approve"], f"{step['assignee']}: {_NOBODY_WHY}")
                last, key = step, step["on_approve"]
                continue
        if not grp and _signed_before(conn, inst, ctx, step, rmap):
            _log(conn, inst["id"], "skip", "system", key, step["on_approve"], f"{step['assignee']}: {_SIGNED_WHY}")
            last, key = step, step["on_approve"]
            continue
        due_max = None
        now = utcnow()
        for m in live:
            uid, role = _resolve(conn, inst, ctx, m["assignee"], m.get("fallback_role"))
            now_inst, named = dict(inst, context_json=json.dumps(ctx)), None
            if (m["kind"] == "task" or (inst["process_key"], m["key"]) in _LINE) and not m["assignee"].startswith("role:"):
                was = conn.execute("SELECT assignee_user_id AS uid, named_by FROM hrm_wf_tasks WHERE instance_id=? AND step_key=? "
                                   "ORDER BY id DESC LIMIT 1", (inst["id"], m["key"])).fetchone()
                if was and was["named_by"] and _active(conn, was["uid"]) and \
                        was["uid"] not in _bar(conn, now_inst, m["kind"], m["key"], was["uid"], m["assignee"]):
                    uid, role, named = was["uid"], None, was["named_by"]        # sent back: to the person HR had handed it to by name
            bar, why = _bar(conn, now_inst, m["kind"], m["key"], uid, m["assignee"]), None
            if uid and uid in bar:     # never a dead lock on somebody who cannot decide
                why = f"{m['assignee']} is the requester or subject, or already decided a step"
                uid, role = None, "hr_manager"
            elif not uid and not m["assignee"].startswith("role:"):
                why = f"no user for {m['assignee']}"
            who = {uid}
            if not uid:
                want = role
                role, who = _backup(conn, want, bar, rmap, inst["process_key"], m["kind"])
                if role != want or not who:
                    why = f"{why}; " if why else ""
                    why += f"nobody can act as role:{want}"
            if why:
                _log(conn, inst["id"], "assignee_fallback", "system", m["key"], m["key"],
                     f"{why}; " + (f"routed to role:{role}" if who else "super admins told"))
            due = _plus_hours(m.get("sla_hours"))
            due_max = max(due_max or due, due)
            cur = conn.execute(
                "INSERT INTO hrm_wf_tasks (instance_id, step_key, kind, assignee_user_id, assignee_role, "
                "assignee_scope, parallel_group, status, requires_signature, due_at, named_by, created_at) "
                "VALUES (?,?,?,?,?,?,?,'open',?,?,?,?)",
                (inst["id"], m["key"], m["kind"], uid, role, m["assignee"], grp,
                 1 if m.get("requires_signature") else 0, due, named if uid else None, now))
            outbox.append((cur.lastrowid, m["key"], who))
            _log(conn, inst["id"], "enter", actor, from_step, m["key"])
        conn.execute("UPDATE hrm_wf_instances SET current_step=?, sla_due_at=?, updated_at=? WHERE id=?",
                     (grp or key, due_max, now, inst["id"]))
        return


# subject_type -> (table, column) of the number people know the record by
_REFS = {"requisition": ("hrm_requisitions", "ref"), "vacancy": ("hrm_vacancies", "ref"),
         "application": ("hrm_applications", "ref"), "travel": ("hrm_trv_requests", "ref"),
         "comp_cycle": ("hrm_comp_cycles", "ref"), "hrm_training_request": ("hrm_training_requests", "ref"),
         "exit": ("hrm_exits", "reference"), "time_request": ("hrm_time_requests", "ref"),
         "er_case": ("hrm_er_cases", "ref"), "employee": ("prob_employees", "employee_code")}


_OWN_PAGE = ("p22_request", "trv_travel", "pf_exp_claim")      # the employee's own request pages


def _refs(conn, insts):
    """{(subject_type, subject_id): the record's number, '#id' when it has none}; one query per table."""
    want, out = {}, {}
    for i in insts:
        want.setdefault(i["subject_type"], set()).add(i["subject_id"])
    for st, ids in want.items():
        out.update({(st, x): f"#{x}" for x in ids})
        ids = sorted(x for x in ids if x is not None)
        if st in _REFS and ids:
            tab, col = _REFS[st]
            for r in conn.execute(f"SELECT id, {col} AS ref FROM {tab} WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall():
                if (r["ref"] or "").strip():
                    out[st, r["id"]] = r["ref"].strip().replace(" ", "-")
    return out


def _label(conn, inst, title):
    """'<process title> <number>' for a bell row; never a person's name."""
    return f"{title} {_refs(conn, [inst])[inst['subject_type'], inst['subject_id']]}"


def _record_link(inst):
    from app.hrm.admin.services import record_url
    return record_url(inst)[0] or "/hr/approvals"


def _bell(conn, uids, key, title, message, link, severity="info"):
    """One bell row per active user and key, on the caller's transaction."""
    uids = sorted(u for u in uids if u)
    for r in conn.execute("SELECT username FROM users WHERE is_active=1 AND id IN (%s)" % ",".join("?" * len(uids)),
                          uids).fetchall() if uids else ():
        ext = f"{key}:{r['username']}"
        if not conn.execute("SELECT id FROM notifications WHERE ext_key=?", (ext,)).fetchone():
            conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                         "created_at) VALUES (?,'hrm',?,?,?,?,?,?)",
                         (severity, title, message, r["username"], link, ext, utcnow()))


def _ring(conn, inst, title, task_id, who, again=""):
    """Tell whoever can act on a step; when nobody can, tell every super admin."""
    label = _label(conn, inst, title)
    if who:
        _bell(conn, who, f"hrm:task:{task_id}{again}", "HR approval waiting", f"{label} — your action is needed",
              "/hr/approvals")
        return
    admins = {r["id"] for r in conn.execute("SELECT id FROM users WHERE is_active=1 AND role='super_admin'").fetchall()}
    _bell(conn, admins, f"hrm:stuck:{task_id}{again}", "HR step with nobody to act",
          f"{label} — nobody can act on this step, move it to someone", _record_link(inst), "warning")


def _flush(outbox, inst_id, title, notify_end_to=(), reason=None, done_to=None, rung=None):
    """Bell rows after the commit, so a failed insert can never undo the transition. rung: see act()."""
    if rung is not None:
        outbox = [(tid, key, who and set(who) - rung) for tid, key, who in outbox if not who or set(who) - rung]
        rung.update(*(x[2] or () for x in outbox))
    if not outbox and not notify_end_to and not done_to:
        return
    conn = get_db()
    try:
        inst = _load(conn, inst_id)
        for task_id, _step, who in outbox:
            _ring(conn, inst, title, task_id, who)
        for uid in notify_end_to:
            # the typed reason and the record go to whoever may open it: the requester, and the
            # employee for their own requests (a rejected raise or case is not explained to its subject here)
            own = uid == inst["requester_user_id"] or inst["process_key"] in _OWN_PAGE
            _bell(conn, {uid}, f"hrm:end:{inst_id}", "HR request rejected",
                  f"{_label(conn, inst, title)} was rejected" + (f": {reason[:200]}" if reason and own else ""),
                  _record_link(inst) if own else "/hr/me")
        if done_to:
            _bell(conn, {done_to}, f"hrm:end:{inst_id}", "HR request approved",
                  f"{_label(conn, inst, title)} was approved", _record_link(inst))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()


# --- moving a step to somebody else ----------------------------------------------------------
def _own(conn, inst, t, uid):
    """Is this work step `uid`'s by the process itself (the line manager, the employee, the requester)? It may always
    go back to them, also when they are the requester."""
    return bool(uid and t["kind"] != "decision" and uid == _resolve(
        conn, inst, json.loads(inst["context_json"] or "{}"), t["assignee_scope"] or "role:")[0])


def _desk_only(inst, t):
    """An optional step of a role desk: nobody stands in for it, the case goes on without it."""
    return (t["assignee_scope"] or "").startswith("role:") and bool(_steps(json.loads(inst["definition_json"])).get(t["step_key"], {}).get("optional"))


def _move(conn, inst, t, reason, actor, uid, role, skip=(), again=None, named=None, rung=None):
    """Hand one open task to user `uid`, or (none given / not allowed) to `role` or its backups.
    named = the HR user who chose this very person (an automatic move leaves it empty). rung: see act().
    Never to the subject, the requester (but see _own), `skip`, or whoever decided another step. False = already closed."""
    from .processes import PROCESSES
    ctx = json.loads(inst["context_json"] or "{}")
    bar = _bar(conn, inst, t["kind"], t["step_key"], uid, t["assignee_scope"]) | set(skip) | (
        set() if _own(conn, inst, t, uid) else _blocked(conn, inst, ctx, t["step_key"]))
    who, skips = {uid}, False
    if uid in bar or not _active(conn, uid):
        uid, role, rmap = None, desk(t) or role or "hr_manager", role_map(conn)
        if _desk_only(inst, t):
            who = _holders(conn, role, rmap) - bar          # its own desk only
            skips = not who                                 # nobody there: the night goes on without the step
        else:
            role, who = _backup(conn, role, bar, rmap, inst["process_key"], t["kind"])
    if not (conn.execute("UPDATE hrm_wf_tasks SET assignee_user_id=?, assignee_role=?, named_by=? WHERE id=? AND status='open'",
                         (uid, None if uid else role, named if uid else None, t["id"])).rowcount or 0):
        return False
    names = {r["id"]: r["username"] for r in conn.execute(
        "SELECT id, username FROM users WHERE id IN (?,?)", (t["assignee_user_id"] or 0, uid or 0)).fetchall()}
    old = names.get(t["assignee_user_id"]) or f"role:{t['assignee_role']}"
    _log(conn, inst["id"], "reassign", actor, t["step_key"], t["step_key"],
         f"{old} -> {names[uid] if uid else 'role:' + role}: {reason}", t["id"])
    if skips:
        return True
    if rung is not None and who:
        who = set(who) - rung
        rung |= who
        if not who:
            return True
    _ring(conn, inst, PROCESSES.get(inst["process_key"], {}).get("title", inst["process_key"]), t["id"], who,
          again or f":m{utcnow()}")
    return True


def reassign_tasks(conn, from_user_id, reason, actor, to_user_id=None, to_role="hr_manager", employee_id=None, by_link=False):
    """Move the open tasks addressed to `from_user_id` by name (somebody left, was switched off, or no
    longer manages `employee_id`) to `to_user_id`, else to `to_role`. With employee_id only the cases
    about that employee; with by_link only the steps they got through the link to an employee file. Never to the
    subject or the requester. Each move is logged on the instance and
    the new holder is belled. A confirmation by the manager above that nobody is named for stays where it is: whoever takes that
    place on the file gets it, else the sweep sends it on to HR. The caller commits. Returns how many tasks moved."""
    actor = actor.get("username") if isinstance(actor, dict) else actor
    n, rung = 0, set()
    for t in conn.execute("SELECT t.* FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id "
                          "WHERE t.status='open' AND i.status='open' AND t.assignee_user_id=? " + (
                              "AND t.named_by IS NULL AND t.assignee_scope IN ('manager_of:subject','manager_of:requester',"
                              "'manager_above:subject','subject_employee') " if by_link else
                              "" if to_user_id else "AND (t.named_by IS NOT NULL OR COALESCE(t.assignee_scope,'')<>'manager_above:subject') ") + (
                              "AND (i.subject_type<>'employee' OR i.subject_id=?) " if employee_id is not None else "") + "ORDER BY t.id",
                          (from_user_id,) + ((employee_id,) if employee_id is not None else ())).fetchall():
        inst = _load(conn, t["instance_id"])
        if employee_id is not None and \
                _subject_employee(inst, json.loads(inst["context_json"] or "{}")) != int(employee_id):
            continue
        n += bool(_move(conn, inst, t, reason, actor, None if _desk_only(inst, t) else to_user_id, to_role, skip={from_user_id},
                        rung=rung if (inst["process_key"], t["step_key"]) in _LINE else None))       # hundreds of them: one bell
    return n


UNLINKED = "account unlinked from the employee file"


def return_tasks(conn, user_id, actor):
    """An account was linked (again, or the right one after a wrong one): the steps that unlinking sent to an HR desk
    go to it, if they are its own now. The caller commits."""
    for t in conn.execute("SELECT t.* FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id WHERE t.status='open' AND "
                          "i.status='open' AND t.assignee_user_id IS NULL AND t.id IN (SELECT task_id FROM hrm_wf_log WHERE "
                          "action='reassign' AND reason LIKE ?) ORDER BY t.id", ("%: " + UNLINKED,)).fetchall():
        inst = _load(conn, t["instance_id"])
        if _resolve(conn, inst, json.loads(inst["context_json"] or "{}"), t["assignee_scope"] or "role:")[0] == user_id and \
                user_id not in _bar(conn, inst, t["kind"], t["step_key"], user_id, t["assignee_scope"]):
            _move(conn, inst, t, "account linked", actor.get("username"), user_id, None)


def _load(conn, inst_id):
    r = conn.execute("SELECT * FROM hrm_wf_instances WHERE id=?", (inst_id,)).fetchone()
    return dict(r) if r else None


def state(instance_id):
    conn = get_db()
    try:
        inst = _load(conn, instance_id)
        if not inst:
            return None
        inst["open_tasks"] = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open' ORDER BY id", (instance_id,))]
        inst["context"] = json.loads(inst.get("context_json") or "{}")
        return inst
    finally:
        conn.close()


def start(process_key, subject_type, subject_id, requester_user, context=None, conn=None):
    """Open an instance -> its state. With `conn` it is written in the caller's transaction (the record
    and its workflow land together, or neither): nothing is committed here, and the return value is
    (instance id, ring) — call ring() after your commit, it sends the bells."""
    from .processes import PROCESSES
    defn = PROCESSES[process_key]
    ctx = dict(context or {})
    st = _settings()
    own, conn = conn is None, conn or get_db()
    outbox = []
    try:
        now = utcnow()
        cur = conn.execute(
            "INSERT INTO hrm_wf_instances (process_key, version, definition_json, subject_type, subject_id, "
            "requester_user_id, status, context_json, created_at, updated_at) VALUES (?,?,?,?,?,?,'open',?,?,?)",
            (process_key, defn["version"], json.dumps(defn), subject_type, subject_id,
             requester_user["id"], json.dumps(ctx), now, now))
        inst = _load(conn, cur.lastrowid)
        _log(conn, inst["id"], "start", requester_user.get("username"), None, defn["start"])
        _enter(conn, inst, defn, ctx, defn["start"], requester_user.get("username"), None, outbox, st)
        if not own:
            return inst["id"], lambda: _flush(outbox, inst["id"], defn["title"])
        conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()
    _flush(outbox, inst["id"], defn["title"])
    return state(inst["id"])


def cancel(instance_id, user, reason=None):
    """Lane B: withdraw an open instance (the requester, before anyone decided). Open tasks are
    cancelled, the close hook runs. Returns {"ok": bool, "error": code}."""
    conn = get_db()
    try:
        inst = _load(conn, instance_id)
        if not inst:
            return {"ok": False, "error": "not_found"}
        if inst["status"] != "open":
            return {"ok": False, "error": "closed"}
        if inst["requester_user_id"] != user["id"]:
            return {"ok": False, "error": "not_requester"}
        now = utcnow()
        if not (conn.execute("UPDATE hrm_wf_instances SET updated_at=? WHERE id=? AND status='open'",
                             (now, instance_id)).rowcount or 0):
            return {"ok": False, "error": "closed"}
        conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'",
                     (instance_id,))
        _close(conn, inst, "cancelled", "cancelled", user.get("username"), inst["current_step"])
        if reason:
            _log(conn, instance_id, "cancel_reason", user.get("username"), None, None, reason)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"ok": True}
# --- lane C: process_key -> hook(conn, inst, task, decision, user) -> error code | None.
# Runs inside act() before the transition; it must not commit. Registered by the
# owning package (app/hrm/payroll/runs.py, advances.py) on import. Named PRE_HOOKS: lane A's
# HOOKS (after the transition, other signature) shares this module.
PRE_HOOKS = {}
# --- end lane C ---


def _flag(v):
    """Form values arrive as text: '1' / 'true' / 'on' / 'yes' mean yes."""
    return v.strip().lower() in ("1", "true", "on", "yes") if isinstance(v, str) else bool(v)


def act(task_id, user, decision, reason=None, data=None, rung=None, before=None):
    """Returns {"ok": True, "instance": state} or {"ok": False, "error": code}.
    Error codes: not_found, closed, not_assignee, self_approval,
    reject_not_allowed, reason_required, bad_decision.
    `data` may only set the step's own `sets` flags; anything else is ignored. rung = the user ids already
    rung about the list this one is decided with: they are not rung again, anybody new is and joins the set.
    before(conn) = what the decision itself writes, once it is known to be theirs: kept or undone together with it."""
    from .processes import PROCESSES
    decision = {"done": "approve"}.get(decision, decision)
    if decision not in ("approve", "reject"):
        return {"ok": False, "error": "bad_decision"}
    reason = (reason or "").strip()
    st = _settings()
    conn = get_db()
    outbox, notify_end_to, done_to = [], [], None
    try:
        t = conn.execute("SELECT * FROM hrm_wf_tasks WHERE id=?", (task_id,)).fetchone()
        if not t:
            return {"ok": False, "error": "not_found"}
        inst = _load(conn, t["instance_id"])
        t = dict(t, process_key=inst["process_key"])
        if t["status"] != "open" or inst["status"] != "open":
            return {"ok": False, "error": "closed"}
        ctx = json.loads(inst["context_json"] or "{}")
        # requester, subject, and anyone acting on their delegation never decide their own case
        gate = t["kind"] == "decision"
        step_ = _as_task(inst, t["kind"], t["step_key"], t["assignee_user_id"], t["assignee_scope"])
        bar, far = _bars(conn, [step_])[0], _outside(conn, [step_])[0]
        blocked = _blocked(conn, inst, ctx, t["step_key"]) if gate else bar - far
        if user["id"] in blocked:
            mine = gate or user["id"] in _subject_users(conn, _subject_employee(inst, ctx))
            return {"ok": False, "error": "self_approval" if mine else "hrm.msg.already_decided"}
        allowed, via = _may_act(conn, t, user, bar if gate else far)      # a limited account lends no more than it has
        if user["id"] in bar or not allowed:
            if user["id"] in far:                                       # the case is outside their department
                return {"ok": False, "error": "not_assignee"}
            if gate and _may_act(conn, t, user, blocked | far)[0]:      # only the two-decisions rule stops them
                return {"ok": False, "error": "hrm.msg.already_decided"}
            laundered = gate and _may_act(conn, t, user, far)[0]
            return {"ok": False, "error": "self_approval" if laundered else "not_assignee"}
        defn = json.loads(inst["definition_json"])
        step = _steps(defn)[t["step_key"]]
        if decision == "reject":
            if not step.get("on_reject"):
                return {"ok": False, "error": "reject_not_allowed"}
            if not reason:
                return {"ok": False, "error": "reason_required"}
        now = utcnow()
        # Serialise acts on one instance: a row lock on PostgreSQL (READ COMMITTED), the
        # writer lock on SQLite. A parallel member approved at the same moment waits here,
        # so its group count below sees this commit and exactly one actor advances.
        if not (conn.execute("UPDATE hrm_wf_instances SET updated_at=? WHERE id=? AND status='open'",
                             (now, inst["id"])).rowcount or 0):
            return {"ok": False, "error": "closed"}
        inst = _load(conn, inst["id"])                  # re-read after the lock
        ctx = json.loads(inst["context_json"] or "{}")
        cur = conn.execute(
            "UPDATE hrm_wf_tasks SET status=?, decision=?, reason=?, acted_by=?, acted_at=?, delegated_from=? "
            "WHERE id=? AND status='open'",
            ("done" if decision == "approve" else "rejected", decision, reason or None,
             user["id"], now, via, task_id))
        if not (cur.rowcount or 0):
            conn.rollback()
            return {"ok": False, "error": "closed"}       # someone else got there first
        if before:
            before(conn)
        # --- lane C: per-process side effects in the same transaction (payroll) ---
        hook = PRE_HOOKS.get(inst["process_key"])
        if hook:
            err = hook(conn, inst, t, decision, user)
            if err:
                conn.rollback()
                return {"ok": False, "error": err}
        # --- end lane C ---
        data = {k: _flag(v) for k, v in (data or {}).items() if k in (step.get("sets") or ())}
        if data:
            ctx.update(data)
            conn.execute("UPDATE hrm_wf_instances SET context_json=?, updated_at=? WHERE id=?",
                         (json.dumps(ctx), now, inst["id"]))
        actor = user.get("username")
        _log(conn, inst["id"], decision + (" (delegate)" if via else ""), actor,
             t["step_key"], None, reason or None, task_id)
        if decision == "approve":
            grp = t["parallel_group"]
            left = grp and conn.execute(
                "SELECT COUNT(*) AS c FROM hrm_wf_tasks WHERE instance_id=? AND parallel_group=? "
                "AND status='open'", (inst["id"], grp)).fetchone()["c"]
            if not left:
                _enter(conn, inst, defn, ctx, step["on_approve"], actor, t["step_key"], outbox, st)
        else:
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'",
                         (inst["id"],))
            r = step["on_reject"]
            if r.startswith("goto:"):
                _enter(conn, inst, defn, ctx, r[5:], actor, t["step_key"], outbox, st)
            else:
                _close(conn, inst, "rejected", "rejected", actor, t["step_key"])
                if r == "notify_end":       # per step: the deck names who hears of a rejection
                    who = step.get("notify") or ("requester",)
                    notify_end_to = {inst["requester_user_id"] if w == "requester"
                                     else _user_of_employee(conn, _subject_employee(inst, ctx)) for w in who}
                    notify_end_to = [u for u in notify_end_to if u]
        if (decision == "approve" and PROCESSES.get(inst["process_key"], {}).get("notify_done")
                and inst["requester_user_id"] != user["id"]
                and _load(conn, inst["id"])["status"] == "completed"):
            done_to = inst["requester_user_id"]
        hook = HOOKS.get(inst["process_key"])
        if hook:
            err = hook(conn, _load(conn, inst["id"]), ctx, t["step_key"], decision, user, data)
            if err:
                conn.rollback()
                return {"ok": False, "error": err}
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _flush(outbox, inst["id"], defn["title"], notify_end_to, reason, done_to, rung)
    return {"ok": True, "instance": state(inst["id"])}


_TASK_SQL = ("SELECT t.*, i.process_key, i.subject_type, i.subject_id, i.requester_user_id, i.context_json, "
             "i.created_at AS started_at, u.full_name AS requester_name, u.username AS requester_username "
             "FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id = t.instance_id "
             "LEFT JOIN users u ON u.id = i.requester_user_id "
             "WHERE t.status='open' AND i.status='open' ")


def _with_titles(rows):
    from .processes import PROCESSES
    out = []
    for r in rows:
        d = dict(r)
        defn = PROCESSES.get(d["process_key"], {})
        d["process_title"] = defn.get("title", d["process_key"])
        d["sets"] = next((st.get("sets") or [] for st in defn.get("steps", ()) if st["key"] == d["step_key"]), [])
        out.append(d)
    return out


def pending_for(user):
    """Open tasks this user may act on now (own, role, or by delegation) — the same
    rules as act(), so a decision on my own case never shows up as mine to sign, and
    no step of a case about me reaches me through my role (requester / subject / self)."""
    memo = _req_memo("_hrm_pending")   # /my-work asks twice (inbox + onboarding lane)
    if memo is not None and user["id"] in memo:
        return [dict(t) for t in memo[user["id"]]]
    conn = get_db()
    try:
        dl, rmap = _delegators(conn, user["id"]), role_map(conn)
        ids = {user["id"]} | {frm for frm, _ in dl}
        ph = ",".join("?" * len(ids))
        rows = conn.execute(_TASK_SQL + f"AND (t.assignee_user_id IN ({ph}) OR t.assignee_role IS NOT NULL) "
                            "ORDER BY t.due_at, t.id", tuple(ids)).fetchall()
        # cheap authority check first (no queries; a superset of the final answer), so the
        # subject / requester / earlier-decision lookups run only for tasks this user could act on at all
        rows = [r for r in rows if _may_act(conn, r, user, (), dl, rmap)[0]]
        bars, far = _bars(conn, rows), _outside(conn, rows) if dl else {}
        keep = [r for r in rows if user["id"] not in bars[r["id"]]
                and _may_act(conn, r, user, bars[r["id"]] if r["kind"] == "decision" else far.get(r["id"], ()), dl, rmap)[0]]
        out = _with_titles(keep)
        if memo is not None:
            memo[user["id"]] = out
        return [dict(t) for t in out]
    except Exception:
        conn.rollback()
        return []
    finally:
        conn.close()


def overdue(now=None):
    """Open tasks past their SLA (for the reminder cron)."""
    conn = get_db()
    try:
        return _with_titles(conn.execute(_TASK_SQL + "AND t.due_at IS NOT NULL AND t.due_at < ? "
                                         "ORDER BY t.due_at", (now or utcnow(),)).fetchall())
    finally:
        conn.close()


def _stuck(conn, rows, rmap):
    """The ids of the open steps (rows of _TASK_SQL) that nobody active may take."""
    active = {r["id"] for r in conn.execute("SELECT id FROM users WHERE is_active=1").fetchall()}
    held, bars, out = {}, _bars(conn, rows), set()
    for t in rows:
        r = t["assignee_role"]
        if r and r not in held:
            held[r] = _holders(conn, r, rmap)
        who = ({t["assignee_user_id"]} & active) if t["assignee_user_id"] else held.get(r, set())
        if not who - bars[t["id"]]:
            out.add(t["id"])
    return out


def daily_sweep():
    """Scheduler, once per Cairo day: steps nobody can take any more go to a backup desk; whoever holds
    a late step is reminded once a day; the HR manager hears about steps late by a second full period."""
    day, done, moved, closed = _today(), "hrm_wf.sweep_day", 0, []
    conn = get_db()
    try:
        r = conn.execute("SELECT value FROM hrm_settings WHERE key=?", (done,)).fetchone()
        if r and r["value"] == day:
            return 0
        rmap = role_map(conn)
        rows = conn.execute(_TASK_SQL + "ORDER BY t.id").fetchall()
        stuck = _stuck(conn, rows, rmap)
        for t in _with_titles(x for x in rows if x["id"] in stuck):
            inst = _load(conn, t["instance_id"])
            bar = _bar(conn, inst, t["kind"], t["step_key"]) | _blocked(conn, inst, json.loads(inst["context_json"] or "{}"), t["step_key"])
            role = desk(t) or "hr_manager"
            defn, ctx, box = json.loads(inst["definition_json"]), json.loads(inst["context_json"] or "{}"), []
            step = _steps(defn).get(t["step_key"])
            optional = step and step.get("optional")
            if step and _desk_only(inst, t) and _holders(conn, role, rmap) - bar:        # put in one person's name: the desk has others
                moved += _move(conn, inst, t, "nobody could act on this step", "system", None, role)
            elif step and (optional or _signed_before(conn, inst, ctx, step, rmap)):
                if not (conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE id=? AND status='open'", (t["id"],)).rowcount or 0):
                    continue                                    # somebody closed it since the list was read
                _log(conn, inst["id"], "skip", "system", t["step_key"], step["on_approve"],
                     f"{step['assignee']}: {_NOBODY_WHY if optional else _SIGNED_WHY}", t["id"])
                _enter(conn, inst, defn, ctx, step["on_approve"], "system", t["step_key"], box, _settings())
                if optional and HOOKS.get(inst["process_key"]):          # the case goes on: its record follows
                    HOOKS[inst["process_key"]](conn, _load(conn, inst["id"]), ctx, t["step_key"], "approve", {"id": None, "username": "system"}, {})
                closed.append((box, inst, t["process_title"], None if optional else inst["requester_user_id"]))
            elif _backup(conn, role, bar, rmap, t["process_key"], t["kind"])[1]:
                moved += _move(conn, inst, t, "nobody could act on this step", "system", None, role)
            else:
                _ring(conn, inst, t["process_title"], t["id"], (), f":{day}")
        now = utcnow()
        late = [dict(t) for t in conn.execute(_TASK_SQL + "AND t.due_at IS NOT NULL AND t.due_at < ? ORDER BY t.due_at",
                                              (now,)).fetchall()]
        bars, bosses = _bars(conn, late), _backup(conn, "hr_manager", set(), rmap)[1]
        held = {r: _holders(conn, r, rmap) for r in {t["assignee_role"] for t in late if not t["assignee_user_id"]}}
        mine, over = {}, {}
        for t in late:
            who = ({t["assignee_user_id"]} if t["assignee_user_id"] else held[t["assignee_role"]]) - bars[t["id"]]
            for u in who:
                mine.setdefault(u, []).append(t["due_at"])
            due, made = (datetime.strptime(t[c][:19], "%Y-%m-%d %H:%M:%S") for c in ("due_at", "created_at"))
            if str(due + (due - made)) < now:
                for u in bosses - bars[t["id"]] - who:
                    over.setdefault(u, []).append(t["due_at"])
        for u, d in mine.items():
            _bell(conn, {u}, f"hrm:late:{day}", "HR steps are late",
                  f"{len(d)} HR steps waiting for you are late, the oldest since {d[0][:10]}", "/hr/approvals", "warning")
        for u, d in over.items():
            _bell(conn, {u}, f"hrm:late2:{day}", "HR steps need a push",
                  f"{len(d)} HR steps are late by more than twice their time, the oldest since {d[0][:10]}",
                  "/hr/tasks", "warning")
        conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value) VALUES (?, '')", (done,))
        conn.execute("UPDATE hrm_settings SET value=? WHERE key=?", (day, done))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    rung = set()
    for box, inst, title, done_to in closed:             # every step of _CLOSED_BY_STAND_IN is the last one: approved
        _flush(box, inst["id"], title, done_to=done_to, rung=rung)
    return moved + len(closed) + len(mine) + len(over)


def history(instance_id):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_wf_log WHERE instance_id=? ORDER BY id", (instance_id,)).fetchall()]
    finally:
        conn.close()

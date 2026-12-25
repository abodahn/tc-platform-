"""
HR workflow engine — small, generic, driven by the definitions in processes.py.

  start(process_key, subject_type, subject_id, requester_user, context)
  act(task_id, user, decision, reason, data=None)      decision: approve | reject
  pending_for(user) / overdue(now) / history(instance_id)

Fixed controls: only the assignee, a holder of the task's role, or an active
delegate may act; the requester and the subject employee (or a delegate of either)
never act on a 'decision' step of their case; a reject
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


def _subject_users(conn, emp):
    """The subject employee's account(s). An unverified self-typed users.employee_id never
    grants authority, but it may safely remove it, so a claim on the subject's code counts."""
    if not emp:
        return set()
    out = {_user_of_employee(conn, emp)} | {r["id"] for r in conn.execute(
        "SELECT u.id FROM users u JOIN prob_employees e ON e.employee_code = u.employee_id "
        "WHERE e.id=?", (emp,)).fetchall()}
    return {u for u in out if u}


def _blocked(conn, inst, ctx):
    """Users who may never decide this case: the requester and the subject employee."""
    return {u for u in {inst["requester_user_id"]} if u} | _subject_users(conn, _subject_employee(inst, ctx))


def _own_case_task(conn, task, inst, ctx, user):
    """Self rule for 'task' steps: a step of a case about me (my ER case, my selection, my file)
    reaches me only when it is addressed to me by name (e.g. my self review), never through my role."""
    return (task["kind"] != "decision" and task["assignee_user_id"] != user["id"]
            and user["id"] in _subject_users(conn, _subject_employee(inst, ctx)))


def _manager_of(conn, emp_id):
    if not emp_id:
        return None
    r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return _user_of_employee(conn, r["manager_employee_id"]) if r else None


def _resolve(conn, inst, ctx, assignee, fallback=None):
    """(assignee_user_id, assignee_role). A person nobody can be found for falls
    back to role hr_manager (or the step's own `fallback_role`) — the caller logs it."""
    subj_emp = _subject_employee(inst, ctx)
    if assignee.startswith("role:"):
        return None, assignee[5:]
    uid = None
    if assignee == "requester":
        uid = inst["requester_user_id"]
    elif assignee == "subject_employee":
        uid = _user_of_employee(conn, subj_emp)
    elif assignee == "manager_of:subject":
        uid = _manager_of(conn, subj_emp)
    elif assignee == "manager_of:requester":
        uid = _manager_of(conn, _employee_of_user(conn, inst["requester_user_id"]))
    return (uid, None) if uid else (None, fallback or "hr_manager")


def can_carry(frm, to):
    """May `to` carry `frm`'s HR approvals? Someone who approves by role (salaries, exits, payroll)
    can only be replaced by a person who already holds one of those approve rights; a line manager,
    who approves only for their own team, by any HR user."""
    from app.security import user_permissions
    p, q = user_permissions(frm), user_permissions(to)
    mine = {x for x in p if x.startswith("hrm_") and x.endswith("_approve")}
    if "*" in p:
        return "*" in q
    return not mine or "*" in q or bool(mine & q)


def _delegators(conn, uid):
    """[(from_user_id, from_role)] delegating to uid today. The delegate's rights are checked again
    here: an old delegation to someone who cannot carry it lends nothing."""
    d = _today()
    rows = conn.execute(
        "SELECT d.from_user_id, u.role, u.extra_perms FROM hrm_delegations d JOIN users u ON u.id = d.from_user_id "
        "WHERE d.to_user_id=? AND d.active=1 AND d.start_date<=? AND d.end_date>=? AND u.is_active=1",
        (uid, d, d)).fetchall()
    to = dict(conn.execute("SELECT role, extra_perms FROM users WHERE id=?", (uid,)).fetchone() or {}) if rows else {}
    return [(r["from_user_id"], r["role"]) for r in rows if can_carry(dict(r), to)]


def _may_act(conn, task, user, blocked=(), delegators=None):
    """(allowed, delegated_from_user_id). A delegator in `blocked` lends no authority."""
    roles = set((task["assignee_role"] or "").split("|")) - {""}
    if task["assignee_user_id"] and task["assignee_user_id"] == user["id"]:
        return True, None
    if roles and user.get("role") in roles:
        return True, None
    for frm, frole in (_delegators(conn, user["id"]) if delegators is None else delegators):
        if frm in blocked:
            continue
        if (task["assignee_user_id"] and frm == task["assignee_user_id"]) or (roles and frole in roles):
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
        due_max = None
        now = utcnow()
        blocked = None
        for m in live:
            uid, role = _resolve(conn, inst, ctx, m["assignee"], m.get("fallback_role"))
            if uid and m["kind"] == "decision":
                blocked = _blocked(conn, inst, ctx) if blocked is None else blocked
                if uid in blocked:     # the requester / subject cannot decide: never a dead lock
                    _log(conn, inst["id"], "assignee_fallback", "system", m["key"], m["key"],
                         f"{m['assignee']} is the requester or subject; routed to role:hr_manager")
                    uid, role = None, "hr_manager"
            elif not uid and not m["assignee"].startswith("role:"):
                _log(conn, inst["id"], "assignee_fallback", "system", m["key"], m["key"],
                     f"no user for {m['assignee']}; routed to role:{role}")
            due = _plus_hours(m.get("sla_hours"))
            due_max = max(due_max or due, due)
            cur = conn.execute(
                "INSERT INTO hrm_wf_tasks (instance_id, step_key, kind, assignee_user_id, assignee_role, "
                "assignee_scope, parallel_group, status, requires_signature, due_at, created_at) "
                "VALUES (?,?,?,?,?,?,?,'open',?,?,?)",
                (inst["id"], m["key"], m["kind"], uid, role, m["assignee"], grp,
                 1 if m.get("requires_signature") else 0, due, now))
            outbox.append((cur.lastrowid, uid, role))
            _log(conn, inst["id"], "enter", actor, from_step, m["key"])
        conn.execute("UPDATE hrm_wf_instances SET current_step=?, sla_due_at=?, updated_at=? WHERE id=?",
                     (grp or key, due_max, now, inst["id"]))
        return


def _flush(outbox, inst_id, title, notify_end_to=()):
    """Bell rows after the commit, so a failed insert can never undo the transition."""
    if not outbox and not notify_end_to:
        return
    conn = get_db()
    try:
        now = utcnow()
        names = []
        for task_id, uid, role in outbox:
            if uid:
                rows = conn.execute("SELECT username FROM users WHERE id=? AND is_active=1", (uid,)).fetchall()
            else:
                rs = [r for r in (role or "").split("|") if r]
                rows = conn.execute("SELECT username FROM users WHERE is_active=1 AND role IN (%s)"
                                    % ",".join("?" * len(rs)), rs).fetchall() if rs else []
            names += [(r["username"], f"hrm:task:{task_id}:{r['username']}",
                       "HR approval waiting", f"{title} — your action is needed") for r in rows]
        for uid in notify_end_to:
            r = conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
            if r:
                names.append((r["username"], f"hrm:end:{inst_id}:{r['username']}",
                              "HR request rejected", f"{title} was rejected"))
        for username, key, t, msg in names:
            if conn.execute("SELECT id FROM notifications WHERE ext_key=?", (key,)).fetchone():
                continue
            conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, "
                         "ext_key, created_at) VALUES ('info','hrm',?,?,?,?,?,?)",
                         (t, msg, username, "/hr/approvals", key, now))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()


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


def act(task_id, user, decision, reason=None, data=None):
    """Returns {"ok": True, "instance": state} or {"ok": False, "error": code}.
    Error codes: not_found, closed, not_assignee, self_approval,
    reject_not_allowed, reason_required, bad_decision.
    `data` may only set the step's own `sets` flags; anything else is ignored."""
    decision = {"done": "approve"}.get(decision, decision)
    if decision not in ("approve", "reject"):
        return {"ok": False, "error": "bad_decision"}
    reason = (reason or "").strip()
    st = _settings()
    conn = get_db()
    outbox, notify_end_to = [], []
    try:
        t = conn.execute("SELECT * FROM hrm_wf_tasks WHERE id=?", (task_id,)).fetchone()
        if not t:
            return {"ok": False, "error": "not_found"}
        t = dict(t)
        inst = _load(conn, t["instance_id"])
        if t["status"] != "open" or inst["status"] != "open":
            return {"ok": False, "error": "closed"}
        ctx = json.loads(inst["context_json"] or "{}")
        # requester, subject, and anyone acting on their delegation never decide their own case
        blocked = _blocked(conn, inst, ctx) if t["kind"] == "decision" else set()
        if user["id"] in blocked or _own_case_task(conn, t, inst, ctx, user):
            return {"ok": False, "error": "self_approval"}
        allowed, via = _may_act(conn, t, user, blocked)
        if not allowed:
            laundered = blocked and _may_act(conn, t, user)[0]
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
    _flush(outbox, inst["id"], defn["title"], notify_end_to)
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
        dl = _delegators(conn, user["id"])
        ids = {user["id"]} | {frm for frm, _ in dl}
        ph = ",".join("?" * len(ids))
        rows = conn.execute(_TASK_SQL + f"AND (t.assignee_user_id IN ({ph}) OR t.assignee_role IS NOT NULL) "
                            "ORDER BY t.due_at, t.id", tuple(ids)).fetchall()
        keep = []
        for r in rows:
            # cheap authority check first (no queries; a superset of the final answer), so the
            # subject/blocked lookups below run only for tasks this user could act on at all
            if not _may_act(conn, r, user, (), dl)[0]:
                continue
            ctx = json.loads(r["context_json"] or "{}")
            blocked = _blocked(conn, r, ctx) if r["kind"] == "decision" else set()
            if user["id"] not in blocked and not _own_case_task(conn, r, r, ctx, user)                     and _may_act(conn, r, user, blocked, dl)[0]:
                keep.append(r)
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


def history(instance_id):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_wf_log WHERE instance_id=? ORDER BY id", (instance_id,)).fetchall()]
    finally:
        conn.close()

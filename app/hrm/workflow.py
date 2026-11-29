"""
HR workflow engine — small, generic, driven by the definitions in processes.py.

  start(process_key, subject_type, subject_id, requester_user, context)
  act(task_id, user, decision, reason, data=None)      decision: approve | reject
  pending_for(user) / overdue(now) / history(instance_id)

Fixed controls: only the assignee, a holder of the task's role, or an active
delegate may act; nobody acts on a 'decision' step of their own request; a reject
needs a reason; a closed task cannot be acted on twice (atomic status flip). Every
transition is written to hrm_wf_log. A running instance keeps the definition it
started with (definition_json). Bell rows go to the next assignees after the
commit, deduplicated on notifications.ext_key, and never raise into the caller.
"""
import json
from datetime import datetime, timedelta

from app.db import get_db, utcnow


def _settings(conn):
    try:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM hrm_settings")}
    except Exception:
        conn.rollback()
        return {}


def _above_threshold(ctx, st):
    """P2.4: promotion / salary change above the configured % goes to the FM.
    A transfer with no money impact stops at the HR Manager. Bad numbers route
    to the FM (the stricter side)."""
    if ctx.get("kind") not in ("promotion", "salary"):
        return False
    try:
        return float(ctx.get("change_pct") or 0) > float(st.get("p24_fm_threshold_pct") or 0)
    except (TypeError, ValueError):
        return True


# Named predicates usable as a step `condition`; a false condition skips the step.
CONDITIONS = {
    "match": lambda c, s: bool(c.get("match")),
    "not_match": lambda c, s: not c.get("match"),
    "local_hiring": lambda c, s: bool(c.get("local_hiring", True)),
    "not_local_hiring": lambda c, s: not c.get("local_hiring", True),
    "exception": lambda c, s: bool(c.get("exception")),
    "not_notice_served": lambda c, s: not c.get("notice_served", True),
    "above_threshold": _above_threshold,
}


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
def _user_of_employee(conn, emp_id):
    if not emp_id:
        return None
    e = conn.execute("SELECT user_id, employee_code FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    if not e:
        return None
    if e["user_id"]:
        u = conn.execute("SELECT id FROM users WHERE id=? AND is_active=1", (e["user_id"],)).fetchone()
        if u:
            return u["id"]
    if e["employee_code"]:      # users.employee_id holds the employee code
        u = conn.execute("SELECT id FROM users WHERE employee_id=? AND is_active=1 ORDER BY id LIMIT 1",
                         (e["employee_code"],)).fetchone()
        if u:
            return u["id"]
    return None


def _employee_of_user(conn, uid):
    r = conn.execute("SELECT id FROM prob_employees WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
    if r:
        return r["id"]
    r = conn.execute("SELECT e.id FROM prob_employees e JOIN users u ON u.employee_id = e.employee_code "
                     "WHERE u.id=? AND u.employee_id IS NOT NULL AND u.employee_id <> '' "
                     "ORDER BY e.id LIMIT 1", (uid,)).fetchone()
    return r["id"] if r else None


def _manager_of(conn, emp_id):
    if not emp_id:
        return None
    r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return _user_of_employee(conn, r["manager_employee_id"]) if r else None


def _resolve(conn, inst, ctx, assignee):
    """(assignee_user_id, assignee_role). A person nobody can be found for falls
    back to role hr_manager — the caller logs it."""
    subj_emp = inst["subject_id"] if inst["subject_type"] == "employee" else ctx.get("employee_id")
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
    return (uid, None) if uid else (None, "hr_manager")


def _delegators(conn, uid):
    """[(from_user_id, from_role)] delegating to uid today."""
    d = _today()
    return [(r["from_user_id"], r["role"]) for r in conn.execute(
        "SELECT d.from_user_id, u.role FROM hrm_delegations d JOIN users u ON u.id = d.from_user_id "
        "WHERE d.to_user_id=? AND d.active=1 AND d.start_date<=? AND d.end_date>=? AND u.is_active=1",
        (uid, d, d)).fetchall()]


def _may_act(conn, task, user):
    """(allowed, delegated_from_user_id)."""
    roles = set((task["assignee_role"] or "").split("|")) - {""}
    if task["assignee_user_id"] and task["assignee_user_id"] == user["id"]:
        return True, None
    if roles and user.get("role") in roles:
        return True, None
    for frm, frole in _delegators(conn, user["id"]):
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


def _enter(conn, inst, defn, ctx, key, actor, from_step, outbox):
    steps = _steps(defn)
    st = _settings(conn)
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
        for m in live:
            uid, role = _resolve(conn, inst, ctx, m["assignee"])
            if role == "hr_manager" and not m["assignee"].startswith("role:"):
                _log(conn, inst["id"], "assignee_fallback", "system", m["key"], m["key"],
                     f"no user for {m['assignee']}; routed to role:hr_manager")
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


def start(process_key, subject_type, subject_id, requester_user, context=None):
    from .processes import PROCESSES
    defn = PROCESSES[process_key]
    ctx = dict(context or {})
    conn = get_db()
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
        _enter(conn, inst, defn, ctx, defn["start"], requester_user.get("username"), None, outbox)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _flush(outbox, inst["id"], defn["title"])
    return state(inst["id"])


def act(task_id, user, decision, reason=None, data=None):
    """Returns {"ok": True, "instance": state} or {"ok": False, "error": code}.
    Error codes: not_found, closed, not_assignee, self_approval,
    reject_not_allowed, reason_required, bad_decision."""
    decision = {"done": "approve"}.get(decision, decision)
    if decision not in ("approve", "reject"):
        return {"ok": False, "error": "bad_decision"}
    reason = (reason or "").strip()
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
        allowed, via = _may_act(conn, t, user)
        if not allowed:
            return {"ok": False, "error": "not_assignee"}
        if t["kind"] == "decision" and inst["requester_user_id"] == user["id"]:
            return {"ok": False, "error": "self_approval"}
        defn = json.loads(inst["definition_json"])
        step = _steps(defn)[t["step_key"]]
        if decision == "reject":
            if not step.get("on_reject"):
                return {"ok": False, "error": "reject_not_allowed"}
            if not reason:
                return {"ok": False, "error": "reason_required"}
        now = utcnow()
        cur = conn.execute(
            "UPDATE hrm_wf_tasks SET status=?, decision=?, reason=?, acted_by=?, acted_at=?, delegated_from=? "
            "WHERE id=? AND status='open'",
            ("done" if decision == "approve" else "rejected", decision, reason or None,
             user["id"], now, via, task_id))
        if not (cur.rowcount or 0):
            conn.rollback()
            return {"ok": False, "error": "closed"}       # someone else got there first
        ctx = json.loads(inst["context_json"] or "{}")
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
                _enter(conn, inst, defn, ctx, step["on_approve"], actor, t["step_key"], outbox)
        else:
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'",
                         (inst["id"],))
            r = step["on_reject"]
            if r.startswith("goto:"):
                _enter(conn, inst, defn, ctx, r[5:], actor, t["step_key"], outbox)
            else:
                _close(conn, inst, "rejected", "rejected", actor, t["step_key"])
                if r == "notify_end":
                    subj = inst["subject_id"] if inst["subject_type"] == "employee" else ctx.get("employee_id")
                    notify_end_to = [u for u in {inst["requester_user_id"], _user_of_employee(conn, subj)} if u]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _flush(outbox, inst["id"], defn["title"], notify_end_to)
    return {"ok": True, "instance": state(inst["id"])}


_TASK_SQL = ("SELECT t.*, i.process_key, i.subject_type, i.subject_id, i.requester_user_id, "
             "i.created_at AS started_at, u.full_name AS requester_name, u.username AS requester_username "
             "FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id = t.instance_id "
             "LEFT JOIN users u ON u.id = i.requester_user_id "
             "WHERE t.status='open' AND i.status='open' ")


def _with_titles(rows):
    from .processes import PROCESSES
    out = []
    for r in rows:
        d = dict(r)
        d["process_title"] = PROCESSES.get(d["process_key"], {}).get("title", d["process_key"])
        out.append(d)
    return out


def pending_for(user):
    """Open tasks this user may act on now (own, role, or by delegation)."""
    conn = get_db()
    try:
        ids = {user["id"]}
        roles = {user.get("role")}
        for frm, frole in _delegators(conn, user["id"]):
            ids.add(frm)
            roles.add(frole)
        ph = ",".join("?" * len(ids))
        rows = conn.execute(_TASK_SQL + f"AND (t.assignee_user_id IN ({ph}) OR t.assignee_role IS NOT NULL) "
                            "ORDER BY t.due_at, t.id", tuple(ids)).fetchall()
        keep = [r for r in rows if r["assignee_user_id"] in ids
                or (r["assignee_role"] and set(r["assignee_role"].split("|")) & roles)]
        return _with_titles(keep)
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

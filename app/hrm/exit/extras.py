"""HR lane J — end-of-service extras on top of services.py (P2.5):

  * assets     item-by-item return list (HR personnel, or whoever holds the assets clearance step);
               the clr_assets sign-off is refused while an item is still pending
  * kt         knowledge-transfer checklist (the leaver's direct manager or HR); clr_production is
               refused while an item is pending
  * survey     the leaver fills their own exit survey once, from /hr/me/exit. Answers are confidential:
               per exit only for hrm_sensitive_view; in the insights only aggregated and only when
               at least MIN_GROUP surveys exist (no small cells that point at a person)
  * rehire     rehire / not eligible / blacklist flag (HR with hrm_exit_manage + hrm_sensitive_view)
  * experience certificate (letters.issue 'experience') once the exit is completed
"""
import json

from app.db import get_db, utcnow
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.security import user_has_permission

ASSET_STATUSES = ("pending", "returned", "lost", "waived")
KT_STATUSES = ("pending", "done", "not_needed")
REHIRE = ("eligible", "not_eligible", "blacklisted")
QUESTIONS = ("q_role", "q_manager", "q_pay", "q_growth", "q_conditions")   # 1..5
RECOMMEND = ("yes", "no", "unsure")
MIN_GROUP = 3
OPEN = ("in_progress", "approved")


def _exit(conn, xid):
    r = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (xid,)).fetchone()
    return dict(r) if r else None


def _is_leaver(conn, user, x):
    return wf._employee_of_user(conn, user["id"]) == x["employee_id"]


def _is_manager(conn, user, x):
    me = wf._employee_of_user(conn, user["id"])
    return bool(me) and bool(conn.execute("SELECT 1 FROM prob_employees WHERE id=? AND manager_employee_id=?",
                                          (x["employee_id"], me)).fetchone())


def _has_step(user, x, step):
    return any(t["instance_id"] == x["wf_instance_id"] and t["step_key"] == step for t in wf.pending_for(user))


def _hr(user):
    return user_has_permission(user, "hrm_exit_manage")


def _in_scope(conn, user, x):
    """users.scope_department, as the exit page itself applies it."""
    sql, args = S.dept_scope_sql(user, "e")
    return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}",
                             [x["employee_id"]] + args).fetchone())


def _hr_here(conn, user, x):
    return _hr(user) and _in_scope(conn, user, x)


def can_assets(conn, user, x):
    return not _is_leaver(conn, user, x) and (_hr_here(conn, user, x) or _has_step(user, x, "clr_assets"))


def can_kt(conn, user, x):
    return not _is_leaver(conn, user, x) and (_hr_here(conn, user, x) or _is_manager(conn, user, x))


def lists(conn, xid):
    return {"assets": [dict(r) for r in conn.execute("SELECT * FROM hrm_exit_assets WHERE exit_id=? ORDER BY id", (xid,))],
            "kt": [dict(r) for r in conn.execute("SELECT * FROM hrm_exit_kt WHERE exit_id=? ORDER BY id", (xid,))]}


def _guarded(xid, user, gate, fn):
    conn = get_db()
    try:
        x = _exit(conn, xid)
        if not x:
            return "hrm.exit.err.not_found"
        if x["status"] not in OPEN:
            return "hrm.exit.err.closed"
        if not gate(conn, user, x):
            return "hrm.exit.err.forbidden"
        err = fn(conn, x)
        if err:
            conn.rollback()
            return err
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def asset_add(xid, user, form):
    item = (form.get("item") or "").strip()[:120]
    qty = S.to_int(form.get("qty")) or 1

    def go(conn, x):
        if not item or qty < 1 or qty > 999:
            return "hrm.exit.err.item"
        conn.execute("INSERT INTO hrm_exit_assets (exit_id, item, tag, qty, status, note, created_by, created_at) "
                     "VALUES (?,?,?,?, 'pending', ?,?,?)", (x["id"], item, (form.get("tag") or "").strip()[:60] or None,
                                                           qty, (form.get("note") or "").strip()[:300] or None,
                                                           user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_exit_asset_add", f"{x['reference']}: {item}")
    return _guarded(xid, user, can_assets, go)


def asset_set(xid, aid, user, status, note=None):
    def go(conn, x):
        if status not in ASSET_STATUSES[1:]:
            return "hrm.exit.err.item"
        if status in ("lost", "waived") and not (note or "").strip():
            return "hrm.exit.err.note_required"
        if not (conn.execute("UPDATE hrm_exit_assets SET status=?, note=COALESCE(?, note), done_by=?, done_at=? "
                             "WHERE id=? AND exit_id=?", (status, (note or "").strip()[:300] or None,
                                                          user.get("username"), utcnow(), aid, x["id"])).rowcount or 0):
            return "hrm.exit.err.not_found"
        S.audit(conn, user, "hrm_exit_asset_" + status, f"{x['reference']}: item {aid}")
    return _guarded(xid, user, can_assets, go)


def kt_add(xid, user, form):
    item = (form.get("item") or "").strip()[:200]

    def go(conn, x):
        if not item:
            return "hrm.exit.err.item"
        try:
            due = S.iso(form.get("due_date"))
        except S.Err as e:
            return e.code
        conn.execute("INSERT INTO hrm_exit_kt (exit_id, item, receiver, due_date, status, created_by, created_at) "
                     "VALUES (?,?,?,?, 'pending', ?,?)", (x["id"], item, (form.get("receiver") or "").strip()[:120] or None,
                                                          due, user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_exit_kt_add", f"{x['reference']}")
    return _guarded(xid, user, can_kt, go)


def kt_set(xid, kid, user, status):
    def go(conn, x):
        if status not in KT_STATUSES[1:]:
            return "hrm.exit.err.item"
        if not (conn.execute("UPDATE hrm_exit_kt SET status=?, done_by=?, done_at=? WHERE id=? AND exit_id=?",
                             (status, user.get("username"), utcnow(), kid, x["id"])).rowcount or 0):
            return "hrm.exit.err.not_found"
        S.audit(conn, user, "hrm_exit_kt_" + status, f"{x['reference']}: item {kid}")
    return _guarded(xid, user, can_kt, go)


# ---- the leaver's own survey ------------------------------------------------------------------
def my_open_exit(user):
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        r = me and conn.execute("SELECT * FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved') "
                                "ORDER BY id DESC LIMIT 1", (me,)).fetchone()
        if not r:
            return None
        x = dict(r)
        x["survey_done"] = bool(conn.execute("SELECT 1 FROM hrm_exit_surveys WHERE exit_id=?", (x["id"],)).fetchone())
        x["kt"] = lists(conn, x["id"])["kt"]
        return x
    finally:
        conn.close()


def submit_survey(user, form):
    from app.hrm.exit.services import REASONS
    answers = {}
    for q in QUESTIONS:
        v = S.to_int(form.get(q))
        if v is None or not 1 <= v <= 5:
            return "hrm.exit.err.survey_incomplete"
        answers[q] = v
    reason = form.get("reason_code") if form.get("reason_code") in REASONS else None
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        x = me and conn.execute("SELECT * FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved') "
                                "ORDER BY id DESC LIMIT 1", (me,)).fetchone()
        if not x:
            return "hrm.exit.err.forbidden"
        if conn.execute("SELECT 1 FROM hrm_exit_surveys WHERE exit_id=?", (x["id"],)).fetchone():
            return "hrm.exit.err.survey_done"
        # no user / employee column: the row is tied to the exit only, never to who typed it
        conn.execute("INSERT INTO hrm_exit_surveys (exit_id, answers_json, reason_code, recommend, comment, submitted_at) "
                     "VALUES (?,?,?,?,?,?)", (x["id"], json.dumps(answers), reason,
                                              form.get("recommend") if form.get("recommend") in RECOMMEND else None,
                                              (form.get("comment") or "").strip()[:1500] or None, utcnow()))
        S.audit(conn, user, "hrm_exit_survey", x["reference"])         # that it was filled, not what it says
        conn.commit()
        return None
    finally:
        conn.close()


def survey_for(conn, user, x):
    """One exit's survey — confidential: hrm_sensitive_view + exit view, never the leaver themself."""
    if not (user_has_permission(user, "hrm_sensitive_view")
            and user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage"))) or _is_leaver(conn, user, x):
        return None
    r = conn.execute("SELECT * FROM hrm_exit_surveys WHERE exit_id=?", (x["id"],)).fetchone()
    if not r:
        return {"done": False}
    return dict(r, done=True, answers=json.loads(r["answers_json"] or "{}"))


def survey_insights():
    """Averages per question and recommend counts; suppressed below MIN_GROUP responses."""
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute("SELECT answers_json, recommend FROM hrm_exit_surveys")]
    finally:
        conn.close()
    n = len(rows)
    if n < MIN_GROUP:
        return {"n": n, "suppressed": True, "min": MIN_GROUP}
    avg = {}
    for q in QUESTIONS:
        vals = [json.loads(r["answers_json"] or "{}").get(q) for r in rows]
        vals = [v for v in vals if isinstance(v, int)]
        avg[q] = round(sum(vals) / len(vals), 1) if vals else None
    rec = {k_: sum(1 for r in rows if r["recommend"] == k_) for k_ in RECOMMEND}
    return {"n": n, "suppressed": False, "min": MIN_GROUP, "avg": avg, "recommend": rec}


# ---- rehire flag ------------------------------------------------------------------------------
def can_rehire_flag(user):
    return _hr(user) and user_has_permission(user, "hrm_sensitive_view")


def set_rehire(xid, user, status, note):
    if not can_rehire_flag(user):
        return "hrm.exit.err.forbidden"
    if status not in REHIRE:
        return "hrm.exit.err.item"
    note = (note or "").strip()[:300]
    if status != "eligible" and not note:
        return "hrm.exit.err.note_required"
    conn = get_db()
    try:
        x = _exit(conn, xid)
        if not x or x["status"] == "cancelled":
            return "hrm.exit.err.not_found"
        if _is_leaver(conn, user, x) or not _in_scope(conn, user, x):
            return "hrm.exit.err.forbidden"
        conn.execute("UPDATE hrm_exits SET rehire_status=?, rehire_note=?, rehire_by=?, rehire_at=? WHERE id=?",
                     (status, note or None, user.get("username"), utcnow(), xid))
        S.audit(conn, user, "hrm_exit_rehire", f"{x['reference']}: {status}")
        conn.commit()
        return None
    finally:
        conn.close()


def rehire_of_employee(conn, emp_id):
    r = conn.execute("SELECT rehire_status, rehire_note, reference FROM hrm_exits WHERE employee_id=? AND "
                     "rehire_status IS NOT NULL ORDER BY id DESC LIMIT 1", (emp_id,)).fetchone()
    return dict(r) if r else None


# ---- experience certificate --------------------------------------------------------------------
def experience_pdf(xid, user, lang="en"):
    """HR (exit view / manage) prints the experience certificate of a completed exit. Audited + numbered."""
    from app.hrm.core import letters
    if not user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage")):
        return None
    conn = get_db()
    try:
        x = _exit(conn, xid)
        if not x or x["status"] != "completed" or _is_leaver(conn, user, x):
            return None
        sql, args = S.dept_scope_sql(user, "e")
        if not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [x["employee_id"]] + args).fetchone():
            return None
        emp = S.get_employee(conn, x["employee_id"], lang)
        emp["exit_date"] = emp.get("exit_date") or x["lwd"]
        pdf = letters.issue(conn, "experience", emp, user)
        conn.commit()
        return pdf, emp["employee_code"]
    finally:
        conn.close()

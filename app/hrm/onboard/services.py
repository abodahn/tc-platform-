"""
Onboarding to day 90 (P1.4) — templates in the deck's five phases, plans with a
checklist per engine step (p14_onboarding), buddy + 3-month plan + KPIs + training,
the three before-day-one emails, the documented safety / policy induction, the
day-90 probation form (a /hr/probation case) and, on the not-match path, the 360
review (prob_360), the employee's appeal (prob_appeals) and the written termination.
Ported from the HR package's onboarding service; the step order is the engine's.
"""
from app.db import get_db, utcnow

from app.hrm.recruit import common as c
from app.hrm.recruit import emails
from .schema import PHASES

PHASE_STEPS = {
    "before_day1": ("welcome_email", "email_hiring_manager", "email_transport"),
    "day1": ("doc_review", "equipment", "contract_fingerprint", "orientation"),
    "week1": ("buddy_plan", "kpis", "training_plan"),
    "month1_2": ("followup_od", "followup_hm"),
    "pre_day90": ("probation_form", "hm_decision", "eval_360", "appeal", "appeal_decision", "inform_employee",
                  "dismissal"),
}
STEP_PHASE = {s: p for p, ss in PHASE_STEPS.items() for s in ss}
OWNERS = ("hr_recruiter", "hiring_manager", "buddy", "employee", "it_onboarding", "hr_personnel", "hr_training", "hr_od")
PREBOARDING_STATUSES = ("open", "in_progress", "ready", "joined", "cancelled")
ACKS = ("signed", "refused_to_sign", "unable_to_sign")
NEEDS_WITNESS = ("refused_to_sign", "unable_to_sign")
RELATIONS = ("manager", "peer", "subordinate", "self", "od")
RESPONDENTS = ("new_hire", "manager", "buddy")
EMAIL_STEP = {"welcome": "welcome_email", "hm_first_day": "email_hiring_manager", "transport": "email_transport"}
DAY90_LEAD = 7          # the deck: "last week before day 90"


# ========================================================================= templates
def templates(conn):
    return [dict(r) for r in conn.execute(
        "SELECT t.*, (SELECT COUNT(*) FROM hrm_onb_template_tasks x WHERE x.template_id=t.id) AS tasks "
        "FROM hrm_onb_templates t ORDER BY t.is_default DESC, t.name_en")]


def template(conn, tid):
    t = conn.execute("SELECT * FROM hrm_onb_templates WHERE id=?", (tid,)).fetchone()
    if not t:
        return None
    t = dict(t)
    t["items"] = [dict(r) for r in conn.execute(
        "SELECT * FROM hrm_onb_template_tasks WHERE template_id=? ORDER BY sort, id", (tid,))]
    return t


def template_create(form, user):
    name = c.text(form.get("name_en"), 160)
    code = (c.text(form.get("code"), 20) or "").upper()
    if not name or not code:
        return False, "name_required"
    conn = get_db()
    try:
        if conn.execute("SELECT id FROM hrm_onb_templates WHERE code=?", (code,)).fetchone():
            return False, "duplicate"
        tid = conn.execute("INSERT INTO hrm_onb_templates (code, name_en, name_ar, name_tr, category, is_default, active, "
                           "created_at) VALUES (?,?,?,?,?,0,1,?)", (code, name, c.text(form.get("name_ar"), 160),
                                                                   c.text(form.get("name_tr"), 160),
                                                                   c.text(form.get("category"), 40), utcnow())).lastrowid
        src = c.int_in(form.get("copy_from"))
        if src:
            for r in conn.execute("SELECT * FROM hrm_onb_template_tasks WHERE template_id=?", (src,)).fetchall():
                conn.execute("INSERT INTO hrm_onb_template_tasks (template_id, phase, step_key, title_en, title_ar, "
                             "title_tr, owner, offset_days, required, sort) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (tid, r["phase"], r["step_key"], r["title_en"], r["title_ar"], r["title_tr"], r["owner"],
                              r["offset_days"], r["required"], r["sort"]))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_template_create", code)
    return True, tid


def template_add_task(tid, form, user):
    ph, step, owner = form.get("phase"), form.get("step_key"), form.get("owner")
    if ph not in PHASES or step not in PHASE_STEPS[ph]:
        return False, "bad_phase_step"            # phases and steps are exactly the deck's
    if owner not in OWNERS:
        return False, "bad_owner"
    title = c.text(form.get("title_en"), 200)
    if not title:
        return False, "title_required"
    off = c.int_in(form.get("offset_days"), -60, 120, 0)
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM hrm_onb_templates WHERE id=?", (tid,)).fetchone():
            return False, "not_found"
        n = conn.execute("SELECT COALESCE(MAX(sort),0)+1 AS n FROM hrm_onb_template_tasks WHERE template_id=?",
                         (tid,)).fetchone()["n"]
        conn.execute("INSERT INTO hrm_onb_template_tasks (template_id, phase, step_key, title_en, title_ar, title_tr, "
                     "owner, offset_days, required, sort) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (tid, ph, step, title, c.text(form.get("title_ar"), 200), c.text(form.get("title_tr"), 200),
                      owner, off, 1 if form.get("required") else 0, n))
        conn.commit()
    finally:
        conn.close()
    return True, tid


def template_remove_task(tid, item_id, user):
    conn = get_db()
    try:
        conn.execute("DELETE FROM hrm_onb_template_tasks WHERE id=? AND template_id=?", (item_id, tid))
        conn.commit()
    finally:
        conn.close()
    return True, tid


def template_set_default(tid, user):
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM hrm_onb_templates WHERE id=? AND active=1", (tid,)).fetchone():
            return False, "not_found"
        conn.execute("UPDATE hrm_onb_templates SET is_default=0")
        conn.execute("UPDATE hrm_onb_templates SET is_default=1 WHERE id=?", (tid,))
        conn.commit()
    finally:
        conn.close()
    return True, tid


# ============================================================================ plans
def _plan_sql():
    return ("SELECT p.*, e.employee_name, e.employee_code, e.designation, e.department, e.employment_status AS emp_status, "
            "hm.full_name AS hm_name, hm.username AS hm_username, b.full_name AS buddy_name, "
            "b.username AS buddy_username, t.name_en AS template_name, pc.id AS case_id, pc.case_no, "
            "pc.status AS case_status, pc.final_outcome AS case_outcome, pc.probation_end_date AS case_end "
            "FROM hrm_onb_plans p "
            "JOIN prob_employees e ON e.id=p.employee_id LEFT JOIN users hm ON hm.id=p.hiring_manager_user_id "
            "LEFT JOIN users b ON b.id=p.buddy_user_id LEFT JOIN hrm_onb_templates t ON t.id=p.template_id "
            # the plan's probation case; once that one is cancelled, the employee's newest one for this probation
            "LEFT JOIN prob_cases pc ON pc.id=COALESCE((SELECT x.id FROM prob_cases x WHERE x.id=p.probation_case_id "
            "AND x.status<>'cancelled' AND x.is_deleted=0), (SELECT MAX(x.id) FROM prob_cases x WHERE "
            "x.employee_id=p.employee_id AND x.status<>'cancelled' AND x.is_deleted=0 AND "
            "x.probation_end_date>=p.start_date)) ")


def _progress(conn, pid):
    r = conn.execute("SELECT COUNT(*) AS n, SUM(CASE WHEN status IN ('done','na') THEN 1 ELSE 0 END) AS d "
                     "FROM hrm_onb_tasks WHERE plan_id=?", (pid,)).fetchone()
    return c.pct(r["d"] or 0, r["n"]) or 0


def _follow_case(conn, p):
    """The probation case is the single decision: the plan keeps its case and its end date (an extension
    moves day 90), it never decides on its own."""
    if p["status"] != "active" or not p["case_id"]:
        return
    link = p["case_id"] if p["probation_case_id"] else None
    day90 = p["case_end"] or p["day90_date"]
    if (link, day90) != (p["probation_case_id"], p["day90_date"]):
        conn.execute("UPDATE hrm_onb_plans SET probation_case_id=?, day90_date=?, updated_at=? WHERE id=?",
                     (link, day90, utcnow(), p["id"]))
        conn.commit()
        p["probation_case_id"], p["day90_date"] = link, day90


def case_says(p):
    """'confirm' / 'not_confirm' once HR has decided the plan's probation case, else None."""
    if not p.get("probation_case_id") or p.get("case_status") not in ("approved", "rejected"):
        return None
    return "confirm" if p["case_status"] == "approved" and p["case_outcome"] == "confirm" else "not_confirm"


def sync_plan(conn, p):
    if not p or not p.get("wf_instance_id"):
        return p
    _follow_case(conn, p)
    i = conn.execute("SELECT status, outcome, current_step FROM hrm_wf_instances WHERE id=?",
                     (p["wf_instance_id"],)).fetchone()
    p["current_step"] = i["current_step"] if i else None
    if not i or i["status"] == "open" or p["status"] != "active":
        return p
    st = "completed" if i["status"] == "completed" else "cancelled"
    outcome = i["outcome"] if i["outcome"] in ("confirmed", "dismissed") else None
    if (conn.execute("UPDATE hrm_onb_plans SET status=?, outcome=?, updated_at=? WHERE id=? AND status='active'",
                     (st, outcome, utcnow(), p["id"])).rowcount or 0) and outcome == "confirmed":
        from app.probation import services as prob
        prob.mark_confirmed(conn, p["employee_id"], None, p["ref"])
    conn.commit()
    p["status"], p["outcome"] = st, outcome
    return p


def get_plan(conn, pid):
    r = conn.execute(_plan_sql() + "WHERE p.id=?", (pid,)).fetchone()
    if not r:
        return None
    p = sync_plan(conn, dict(r))
    p["progress"] = _progress(conn, pid)
    p["employee_user_id"] = c.user_of_employee(conn, p["employee_id"])
    # the hiring manager is the employee's reporting-line manager, the same person the engine
    # gives the HM steps to (manager_of:subject); the plan's stored one is kept for history
    p["hm_ids"] = {u for u in (p["hiring_manager_user_id"], c.wf._manager_of(conn, p["employee_id"])) if u}
    return p


def _in_dept(user, emp_id):
    """Inside the department the account is limited to (users.scope_department); no limit = every employee."""
    from app.hrm.core.services import dept_scope_sql
    sql, args = dept_scope_sql(user, "e")
    if not args:
        return True
    conn = get_db()
    try:
        return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone())
    finally:
        conn.close()


def list_plans(conn, status=None, hm_user=None, user=None):
    """`user`: the HR account reading, for its department limit (its own people and buddies stay)."""
    sql, q = _plan_sql() + "WHERE 1=1 ", []
    if status:
        sql, q = sql + "AND p.status=? ", [status]
    if hm_user:
        sql, q = sql + "AND (p.hiring_manager_user_id=? OR p.buddy_user_id=?) ", q + [hm_user, hm_user]
    from app.hrm.core.services import dept_scope_sql
    scope, args = dept_scope_sql(user, "e") if user else ("", [])
    if args:
        sql, q = sql + f"AND ({scope} OR p.hiring_manager_user_id=? OR p.buddy_user_id=?) ", q + args + [user["id"]] * 2
    rows = [sync_plan(conn, dict(r)) for r in conn.execute(sql + "ORDER BY p.id DESC LIMIT 500", q)]
    for r in rows:
        r["progress"] = _progress(conn, r["id"])
    return rows


def can_see_plan(conn, user, p):
    if not p:
        return False
    return (c.can(user, c.OV) and _in_dept(user, p["employee_id"]) or user["id"] in p["hm_ids"] or user["id"] == p["buddy_user_id"]
            or user["id"] == p.get("employee_user_id"))


def can_see_confidential(user, p):
    """The 360 ratings (rater names, comments), the appeal file, the termination letter and
    the workflow history: onboarding roles and the hiring manager only, never the buddy
    (a peer) and never the employee, whatever onboarding role they hold (they see their own
    appeal and the outcome)."""
    return user["id"] != p.get("employee_user_id") and (
        user["id"] in p["hm_ids"] or c.can(user, c.OV) and _in_dept(user, p["employee_id"]))


def can_cancel(user, p):
    """Ending a new hire's onboarding is the recruiter's or the HR manager's act, not any supporting department's."""
    return ((user.get("role") == "hr_recruiter" or c.can(user, c.OA)) and user["id"] != p.get("employee_user_id")
            and _in_dept(user, p["employee_id"]))


def plan_tasks(conn, pid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_onb_tasks WHERE plan_id=? ORDER BY sort, id", (pid,))]


def create_plan(conn, employee_id, template_id, start_date, hm_user_id, user, offer_id=None):
    """Plan + checklist from the template (due = start + offset). Does not commit
    and does not start the engine (the caller does, after committing)."""
    t = conn.execute("SELECT * FROM hrm_onb_templates WHERE id=? AND active=1", (template_id,)).fetchone() \
        if template_id else conn.execute("SELECT * FROM hrm_onb_templates WHERE is_default=1 AND active=1 "
                                         "ORDER BY id LIMIT 1").fetchone()
    if not t:
        return None
    sd = c.as_date(start_date)
    # day 90 = the employee's probation end (the /hr/probation case uses the same date), else first day + 89
    e = conn.execute("SELECT probation_end_date FROM prob_employees WHERE id=?", (employee_id,)).fetchone()
    pe = c.as_date(e["probation_end_date"]) if e else None
    day90 = pe if pe and sd <= pe <= sd + c.timedelta(days=92) else sd + c.timedelta(days=89)
    now = utcnow()
    pid = conn.execute("INSERT INTO hrm_onb_plans (employee_id, offer_id, template_id, hiring_manager_user_id, start_date, "
                       "day90_date, status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,'active',?,?,?)",
                       (employee_id, offer_id, t["id"], hm_user_id, sd.isoformat(),
                        day90.isoformat(), user.get("username"), now, now)).lastrowid
    conn.execute("UPDATE hrm_onb_plans SET ref=? WHERE id=?", (f"ONB-{pid:05d}", pid))
    for x in conn.execute("SELECT * FROM hrm_onb_template_tasks WHERE template_id=? ORDER BY sort, id",
                          (t["id"],)).fetchall():
        conn.execute("INSERT INTO hrm_onb_tasks (plan_id, phase, step_key, title_en, title_ar, title_tr, owner, due_date, "
                     "required, status, sort) VALUES (?,?,?,?,?,?,?,?,?,'open',?)",
                     (pid, x["phase"], x["step_key"], x["title_en"], x["title_ar"], x["title_tr"], x["owner"],
                      (sd + c.timedelta(days=x["offset_days"] or 0)).isoformat(), x["required"], x["sort"]))
    return pid


def _start_engine(pid, emp_id, user):
    inst = c.wf.start("p14_onboarding", "employee", emp_id, user, {"plan_id": pid})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_onb_plans SET wf_instance_id=? WHERE id=?", (inst["id"], pid))
        p = get_plan(conn, pid)
        if p and p["hm_username"]:
            c.bell(conn, [p["hm_username"]], "New joiner", f"{p['employee_name']} · {p['start_date']}",
                   f"/hr/onboarding/plans/{pid}", ext_key=f"hrm:onb:new:{pid}")
        conn.commit()
    finally:
        conn.close()


def start_from_offer(offer_id, emp_id, user):
    """Accepted offer (recruit.pipeline.respond_offer): preboarding case + plan from
    the default template + p14_onboarding (subject = the new employee)."""
    conn = get_db()
    try:
        o = conn.execute("SELECT * FROM hrm_offers WHERE id=?", (offer_id,)).fetchone()
        # one hiring manager: the draft file's reporting line (set from the requester), as the engine resolves it
        pid = create_plan(conn, emp_id, None, o["joining_date"], c.wf._manager_of(conn, emp_id), user, offer_id)
        if not pid:
            conn.rollback()
            return None
        now = utcnow()
        conn.execute("INSERT INTO hrm_onb_preboarding (offer_id, candidate_id, employee_id, plan_id, joining_date, status, "
                     "created_by, created_at, updated_at) VALUES (?,?,?,?,?,'open',?,?,?)",
                     (offer_id, o["candidate_id"], emp_id, pid, o["joining_date"], user.get("username"), now, now))
        conn.commit()
    finally:
        conn.close()
    _start_engine(pid, emp_id, user)
    c.audit(user, "hrm_onb_plan_from_offer", f"plan {pid} offer {offer_id}")
    return pid


def plan_create_manual(form, user):
    """A plan for an employee who did not come through an offer (HR package
    create_plan_for_employee)."""
    emp, sd = c.int_in(form.get("employee_id")), c.as_date(form.get("start_date"))
    if not emp or not sd:
        return False, "plan_fields"
    if not _in_dept(user, emp):
        return False, "forbidden"
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM prob_employees WHERE id=?", (emp,)).fetchone():
            return False, "not_found"
        if conn.execute("SELECT id FROM hrm_onb_plans WHERE employee_id=? AND status='active'", (emp,)).fetchone():
            return False, "plan_exists"
        # never a free choice: the HM steps go to the reporting-line manager, so the plan names the same person
        pid = create_plan(conn, emp, c.int_in(form.get("template_id")), sd, c.wf._manager_of(conn, emp), user)
        if not pid:
            conn.rollback()
            return False, "no_template"
        conn.commit()
    finally:
        conn.close()
    _start_engine(pid, emp, user)
    c.audit(user, "hrm_onb_plan_create", f"plan {pid} employee {emp}")
    return True, pid


def _may_tick(conn, user, p, t):
    """The line's owner ticks it (the deck's split of who does what). The HR-manager
    override is hrm_onboard_approve; onboarding staff (hrm_onboard_manage) stand in only
    for an owner who has no account (no linked HM / buddy / employee)."""
    if c.can(user, c.OA):
        return True
    o, om = t["owner"], c.can(user, c.OM)
    if o == "hiring_manager":
        return user["id"] in p["hm_ids"] or (om and not p["hm_ids"])
    if o == "buddy":
        return user["id"] == p["buddy_user_id"] or (om and not p["buddy_user_id"])
    if o == "employee":
        return user["id"] == p.get("employee_user_id") or (om and not p.get("employee_user_id"))
    return user.get("role") == o


def task_set(pid, task_id, user, done, note=None):
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        t = conn.execute("SELECT * FROM hrm_onb_tasks WHERE id=? AND plan_id=?", (task_id, pid)).fetchone()
        if not p or not t:
            return False, "not_found"
        if p["status"] != "active":
            return False, "bad_state"
        if not _may_tick(conn, user, p, dict(t)):
            return False, "forbidden"
        if done == "na" and not c.text(note):
            return False, "reason_required"
        st = "na" if done == "na" else ("done" if done else "open")
        conn.execute("UPDATE hrm_onb_tasks SET status=?, done_by=?, done_at=?, note=COALESCE(?, note) WHERE id=?",
                     (st, user.get("username") if st != "open" else None, utcnow() if st != "open" else None,
                      c.text(note), task_id))
        conn.commit()
    finally:
        conn.close()
    return True, pid


def plan_save(pid, form, user):
    """Each field belongs to its deck actor: buddy + 3-month plan (hiring manager),
    KPIs (OD), training (Training), the written termination (Personnel); the HR
    manager (hrm_onboard_approve) may fill any of them."""
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p:
            return False, "not_found"
        if p["status"] != "active":
            return False, "bad_state"
        mgr = c.can(user, c.OA)               # HR-manager override; otherwise each field's own actor
        hm = user["id"] in p["hm_ids"] or (c.can(user, c.OM) and not p["hm_ids"])
        sets = {}
        if "buddy_user_id" in form or "three_month_plan" in form:
            if not (mgr or hm):
                return False, "forbidden"
            b = c.int_in(form.get("buddy_user_id"))
            if b and (b == p.get("employee_user_id") or not c.user_row(conn, b)):
                return False, "bad_buddy"
            sets.update(buddy_user_id=b, three_month_plan=c.text(form.get("three_month_plan"), 4000))
        if "kpis" in form:
            if not (mgr or user.get("role") == "hr_od"):
                return False, "forbidden"
            sets["kpis"] = c.text(form.get("kpis"), 4000)
        if "training_plan" in form:
            if not (mgr or user.get("role") == "hr_training"):
                return False, "forbidden"
            sets["training_plan"] = c.text(form.get("training_plan"), 4000)
        if "letter_text" in form:
            if not (mgr or user.get("role") == "hr_personnel"):
                return False, "forbidden"
            sets.update(letter_text=c.text(form.get("letter_text"), 6000), letter_date=c.today().isoformat())
        if not sets:
            return False, "nothing"
        conn.execute("UPDATE hrm_onb_plans SET " + ", ".join(f"{k}=?" for k in sets) + ", updated_at=? WHERE id=?",
                     tuple(sets.values()) + (utcnow(), pid))
        if sets.get("buddy_user_id"):
            b = c.user_row(conn, sets["buddy_user_id"])
            c.bell(conn, [b["username"]], "You are a buddy", p["employee_name"], f"/hr/onboarding/plans/{pid}",
                   ext_key=f"hrm:onb:buddy:{pid}:{b['id']}")
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_plan_save", f"plan {pid} {','.join(sets)}")
    return True, pid


def _valid_induction_sql():
    # passed (or not scored) and not expired: a failed check or a lapsed induction is no induction
    return "COALESCE(passed, 1)<>0 AND (valid_to IS NULL OR valid_to>=?)"


def _ready(conn, p, step):
    """(ok, error) — the deck's evidence (and timeline) each step needs before it can be closed."""
    if conn.execute("SELECT 1 FROM hrm_onb_tasks WHERE plan_id=? AND step_key=? AND required=1 AND status='open'",
                    (p["id"], step)).fetchone():
        return False, "tasks_open"
    today = c.today()
    if step in ("followup_od", "followup_hm"):        # the month-1 and month-2 meetings, not before month 2
        due = conn.execute("SELECT MAX(due_date) AS d FROM hrm_onb_tasks WHERE plan_id=? AND step_key=?",
                           (p["id"], step)).fetchone()["d"]
        if due and today < c.as_date(due):
            return False, "too_early"
    if step == "probation_form" and today < c.as_date(p["day90_date"]) - c.timedelta(days=DAY90_LEAD):
        return False, "too_early"                     # the deck: the last week before day 90
    if step == "contract_fingerprint" and not conn.execute(
            "SELECT 1 FROM hrm_contracts WHERE employee_id=? AND status='active'", (p["employee_id"],)).fetchone():
        return False, "contract_missing"              # 'signed' means the contract is on the employee's file
    if step == "orientation" and not conn.execute(
            "SELECT 1 FROM hrm_inductions WHERE employee_id=? AND plan_id=? AND " + _valid_induction_sql(),
            (p["employee_id"], p["id"], today.isoformat())).fetchone():
        return False, "induction_missing"
    if step == "buddy_plan" and not (p["buddy_user_id"] and p["three_month_plan"]):
        return False, "buddy_plan_missing"
    if step == "kpis" and not p["kpis"]:
        return False, "kpis_missing"
    if step == "training_plan" and not p["training_plan"]:
        return False, "training_plan_missing"
    if step == "appeal" and not conn.execute("SELECT 1 FROM prob_appeals WHERE plan_id=?", (p["id"],)).fetchone():
        return False, "no_appeal"
    if step == "dismissal" and not p["letter_text"]:
        return False, "letter_missing"
    return True, None


def _open_exit(p, user, form):
    """A dismissal ends the employment, not only the plan: the P2.5 exit opens before the step closes.
    Personnel states the last working day; the exit's own first step confirms it."""
    from app.hrm.exit import services as ex
    if not c.as_date(form.get("lwd")):
        return False, "lwd_required"
    xid, err = ex.create(user, {"employee_id": str(p["employee_id"]), "kind": "termination", "lwd": form.get("lwd"),
                                "notice_date": p["letter_date"] or c.today().isoformat(),
                                "reason": f"probation not passed · {p['ref']} · {p['case_no'] or ''}"})
    conn = get_db()
    try:
        if err in ("hrm.exit.err.open", "hrm.exit.err.not_active"):     # already opened (or finished) by hand: that one
            xid = conn.execute("SELECT MAX(id) AS id FROM hrm_exits WHERE employee_id=? AND status<>'cancelled'",
                               (p["employee_id"],)).fetchone()["id"]
        if not xid:
            code = str(err).rsplit(".", 1)[-1]
            return False, "exit_" + code if code in ("not_active", "lwd_before_notice") else "exit_failed"
        conn.execute("UPDATE hrm_onb_plans SET exit_id=?, updated_at=? WHERE id=?", (xid, utcnow(), p["id"]))
        c.bell(conn, [u["username"] for u in c.users_with_role(conn, "hr_personnel", "hr_personnel_manager")],
               "Exit opened after a failed probation", f"{p['employee_name']} · {p['ref']}", f"/hr/exits/{xid}",
               ext_key=f"hrm:onb:exit:{p['id']}")
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_dismissal_exit", f"plan {p['id']} -> exit {xid}")
    return True, xid


def plan_act(pid, task_id, user, decision, reason, form):
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p or p["status"] != "active":
            return False, "bad_state"
        t = next((t for t in c.wf_open_tasks(p["wf_instance_id"])[0] if t["id"] == task_id), None)
        if not t:
            return False, "not_found"
        step = t["step_key"]
        if not any(x["id"] == task_id for x in c.wf.pending_for(user)):
            return False, "not_assignee"          # before any side effect (the probation case below)
        if step == "eval_360" and not conn.execute("SELECT 1 FROM prob_360 WHERE plan_id=?", (pid,)).fetchone():
            return False, "no_360"
        if step == "hm_decision":
            # the day-90 decision follows the 8-criterion /hr/probation case, once HR has decided it
            if not case_says(p):
                return False, "probation_case_open"
            if (decision == "approve") != (case_says(p) == "confirm"):
                return False, "case_outcome_mismatch"
        if decision == "approve" and case_says(p) != {"inform_employee": "confirm", "dismissal": "not_confirm"}.get(
                step, case_says(p)):
            return False, "case_outcome_mismatch"     # the case was reopened or decided otherwise meanwhile
        if decision == "approve":
            ok, err = _ready(conn, p, step)
            if not ok:
                return False, err
    finally:
        conn.close()
    if step == "probation_form" and decision == "approve" and not p["probation_case_id"]:
        # the deck's probation evaluation form IS the /hr/probation case (that module is unchanged)
        from app.probation import services as prob
        case_id, err = (p["case_id"], None) if p["case_id"] else prob.create_case(user, p["employee_id"])
        if not case_id:
            return False, "probation_case_failed"
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_onb_plans SET probation_case_id=? WHERE id=?", (case_id, pid))
            conn.commit()
        finally:
            conn.close()
    if step == "dismissal" and decision == "approve" and not p.get("exit_id"):
        ok, err = _open_exit(p, user, form)
        if not ok:
            return False, err
    res = c.wf_act(p["wf_instance_id"], task_id, user, decision, reason)
    if not res["ok"]:
        return False, res["error"]
    if step in ("eval_360", "appeal_decision") and decision == "approve" and p["probation_case_id"]:
        from app.probation import services as prob    # keeping the employee is written on the case itself
        prob.confirm_after_review(p["probation_case_id"], user, "360" if step == "eval_360" else "appeal", reason)
    conn = get_db()
    try:
        if step == "appeal_decision":
            conn.execute("UPDATE prob_appeals SET decision=?, decided_by=?, decided_at=?, reason=? WHERE plan_id=? "
                         "AND decision IS NULL", ("upheld" if decision == "approve" else "rejected",
                                                  user.get("username"), utcnow(), c.text(reason), pid))
        if step in ("probation_form", "inform_employee", "dismissal") or res["instance"]["status"] != "open":
            sync_plan(conn, get_plan(conn, pid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_plan_act", f"plan {pid} {step} {decision}")
    return True, pid


def send_plan_email(pid, kind, user):
    """The three before-day-one emails. Sent -> the recruiter's checklist line for
    that step is ticked; not sent (no relay / address) -> nothing is ticked."""
    if kind not in EMAIL_STEP:
        return False, "bad_state"
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p or p["status"] != "active":
            return False, "bad_state"
        o = conn.execute("SELECT o.*, k.email, k.lang, k.mobile, k.city, k.full_name FROM hrm_offers o "
                         "JOIN hrm_candidates k ON k.id=o.candidate_id WHERE o.id=?", (p["offer_id"],)).fetchone() \
            if p["offer_id"] else None
        name, position = p["employee_name"], p["designation"]
        lang = (o["lang"] if o else None) or "ar"
        if kind == "welcome":
            docs = c.setting(conn, "onb_documents_" + ("ar" if lang == "ar" else "en"), "") or "—"
            res = emails.send("welcome", lang, o["email"] if o else None, name=name, joining_date=p["start_date"],
                              documents=docs)
        elif kind == "hm_first_day":
            hm = c.user_row(conn, p["hiring_manager_user_id"]) or {}
            res = emails.send("hm_first_day", "en", hm.get("email"), name=name, position=position,
                              joining_date=p["start_date"])
        else:
            res = emails.send("transport", "ar", c.setting(conn, "onb_transport_email"), name=name,
                              joining_date=p["start_date"], mobile=o["mobile"] if o else None,
                              city=o["city"] if o else None)
        if res == "sent":
            conn.execute("UPDATE hrm_onb_tasks SET status='done', done_by=?, done_at=?, note=? WHERE plan_id=? "
                         "AND step_key=? AND owner='hr_recruiter' AND status='open'",
                         (user.get("username"), utcnow(), "email sent", pid, EMAIL_STEP[kind]))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_email_" + kind, f"plan {pid}: {res}")
    return True, res


def cancel_plan(pid, user, reason):
    if not c.text(reason):
        return False, "reason_required"
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p or p["status"] != "active":
            return False, "bad_state"
        if not can_cancel(user, p):
            return False, "forbidden"
        c.wf_cancel(conn, p["wf_instance_id"], user.get("username"), reason)
        conn.execute("UPDATE hrm_onb_plans SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), pid))
        c.bell(conn, [u for u in (p["hm_username"], p["created_by"]) if u != user.get("username")],
               "Onboarding plan cancelled", f"{p['employee_name']} · {p['ref']}", f"/hr/onboarding/plans/{pid}")
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_plan_cancel", f"plan {pid}: active -> cancelled")
    return True, pid


def surveys(conn, pid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_onb_surveys WHERE plan_id=? ORDER BY id", (pid,))]


def add_survey(pid, form, user):
    who, score = form.get("respondent"), c.int_in(form.get("score"), 1, 5)
    from app.hrm.recruit.extras_j import survey_parts          # lane J: milestone + 1-5 answers
    score, milestone, answers = survey_parts(form, score)
    if who not in RESPONDENTS or score is None:
        return False, "bad_score"
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p:
            return False, "not_found"
        own = {"new_hire": p.get("employee_user_id"), "manager": p["hiring_manager_user_id"],
               "buddy": p["buddy_user_id"]}[who]
        if not (c.can(user, c.OM) or user["id"] == own):
            return False, "forbidden"
        conn.execute("INSERT INTO hrm_onb_surveys (plan_id, respondent, score, comment, by_user, created_at, "
                     "milestone, answers_json) VALUES (?,?,?,?,?,?,?,?)",
                     (pid, who, score, c.text(form.get("comment"), 2000), user.get("username"), utcnow(),
                      milestone, answers))
        conn.commit()
    finally:
        conn.close()
    return True, pid


# ============================================================= 360 review and appeal
def reviews_360(conn, pid):
    return [dict(r) for r in conn.execute(
        "SELECT x.*, u.full_name, u.username FROM prob_360 x LEFT JOIN users u ON u.id=x.rater_user_id "
        "WHERE x.plan_id=? ORDER BY x.id", (pid,))]


def add_360(pid, form, user):
    """OD collects the 360 ratings (P1.4 not-match path); one row per rater."""
    rel, score = form.get("relation"), c.int_in(form.get("score"), 1, 5)
    if rel not in RELATIONS or score is None:
        return False, "bad_score"
    if not (c.can(user, c.OA) or user.get("role") == "hr_od"):
        return False, "forbidden"
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p or p.get("current_step") != "eval_360":
            return False, "bad_state"
        rater = c.int_in(form.get("rater_user_id")) or user["id"]
        if conn.execute("SELECT 1 FROM prob_360 WHERE plan_id=? AND rater_user_id=?", (pid, rater)).fetchone():
            return False, "duplicate"
        conn.execute("INSERT INTO prob_360 (plan_id, employee_id, case_id, rater_user_id, relation, score, strengths, "
                     "improvements, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (pid, p["employee_id"], p["probation_case_id"], rater, rel, score,
                      c.text(form.get("strengths"), 2000), c.text(form.get("improvements"), 2000), utcnow()))
        conn.commit()
    finally:
        conn.close()
    return True, pid


def appeals(conn, pid):
    return [dict(r) for r in conn.execute("SELECT * FROM prob_appeals WHERE plan_id=? ORDER BY id", (pid,))]


def submit_appeal(pid, form, user):
    """The employee's appeal to the manager. Written by the employee; onboarding HR may
    record it on their behalf only when the new hire has no linked account. With
    `waived`, onboarding HR records in writing that no appeal was made (declined or the
    deadline passed), so the flow can go on to the manager's decision."""
    txt = c.text(form.get("appeal_text"), 6000)
    if not txt:
        return False, "appeal_required"
    waived = bool(form.get("waived"))
    conn = get_db()
    try:
        p = get_plan(conn, pid)
        if not p or p.get("current_step") != "appeal":
            return False, "bad_state"
        own = user["id"] == p.get("employee_user_id")
        hr = c.can(user, c.OM)
        if not (own and not waived or hr and (waived or not p.get("employee_user_id"))):
            return False, "forbidden"
        if conn.execute("SELECT 1 FROM prob_appeals WHERE plan_id=? AND decision IS NULL", (pid,)).fetchone():
            return False, "duplicate"
        conn.execute("INSERT INTO prob_appeals (plan_id, employee_id, case_id, appeal_text, submitted_by, submitted_at, "
                     "waived) VALUES (?,?,?,?,?,?,?)", (pid, p["employee_id"], p["probation_case_id"], txt,
                                                         user.get("username"), utcnow(), 1 if waived else 0))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_appeal", f"plan {pid}")
    return True, pid


# ======================================================================== induction
def policy(conn, on=None):
    on = (on or c.today()).isoformat()
    r = conn.execute("SELECT * FROM hrm_induction_policy WHERE effective_from<=? ORDER BY effective_from DESC, id DESC "
                     "LIMIT 1", (on,)).fetchone()
    return dict(r) if r else None


def policy_series(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_induction_policy ORDER BY effective_from DESC, id DESC")]


def policy_save(form, user):
    ef = c.as_date(form.get("effective_from"))
    if not ef:
        return False, "bad_date"
    vals = (c.int_in(form.get("validity_months"), 1, 120), c.int_in(form.get("pass_score"), 0, 100),
            c.int_in(form.get("grace_days"), 0, 365, 0))
    conn = get_db()
    try:
        conn.execute("INSERT INTO hrm_induction_policy (effective_from, validity_months, pass_score, grace_days, confirmed, "
                     "note, created_by, created_at) VALUES (?,?,?,?,0,?,?,?)",
                     (ef.isoformat(), *vals, c.text(form.get("note"), 500), user.get("username"), utcnow()))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_induction_policy", f"from {ef}")
    return True, None


def policy_confirm(pol_id, user):
    """HR confirms a policy version; until then every page shows it as unconfirmed."""
    conn = get_db()
    try:
        r = conn.execute("SELECT created_by FROM hrm_induction_policy WHERE id=?", (pol_id,)).fetchone()
        if not r:
            return False, "not_found"
        if r["created_by"] == user.get("username"):
            return False, "self_approval"
        conn.execute("UPDATE hrm_induction_policy SET confirmed=1 WHERE id=?", (pol_id,))
        conn.commit()
    finally:
        conn.close()
    return True, None


def _norm_name(s):
    return " ".join(str(s or "").split()).casefold()


def record_induction(form, user):
    """A documented induction (HR package safety_induction_records): who delivered it,
    when, in which language, and the worker's acknowledgement — a refusal or an
    inability to sign is evidence only with a witness who is neither party."""
    emp = c.int_in(form.get("employee_id"))
    day = c.as_date(form.get("delivered_on"))
    trainer = c.text(form.get("trainer"), 160)
    ack, witness = form.get("acknowledgement"), c.text(form.get("witness"), 160)
    if not emp or not day or not trainer:
        return False, "induction_fields"
    if day > c.today():
        return False, "future_date"
    if ack not in ACKS:
        return False, "bad_ack"
    conn = get_db()
    try:
        e = conn.execute("SELECT employee_name FROM prob_employees WHERE id=?", (emp,)).fetchone()
        if not e or not _in_dept(user, emp):
            return False, "not_found"
        if ack in NEEDS_WITNESS and not witness:
            return False, "witness_required"
        if witness and _norm_name(witness) in (_norm_name(trainer), _norm_name(e["employee_name"])):
            return False, "witness_is_party"
        pol = policy(conn, day)
        score = c.int_in(form.get("check_score"), 0, 100)
        passed = None if score is None or not pol or pol["pass_score"] is None else int(score >= pol["pass_score"])
        valid_to = (c.add_months(day, pol["validity_months"]).isoformat()
                    if pol and pol["validity_months"] else None)
        plan = conn.execute("SELECT id FROM hrm_onb_plans WHERE employee_id=? AND status='active'", (emp,)).fetchone()
        conn.execute("INSERT INTO hrm_inductions (employee_id, plan_id, delivered_on, trainer, language, topics, "
                     "acknowledgement, witness, check_score, passed, valid_to, created_by, created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (emp, plan["id"] if plan else None, day.isoformat(), trainer,
                      form.get("language") if form.get("language") in ("ar", "en", "tr") else "ar",
                      c.text(form.get("topics"), 1000), ack, witness, score, passed, valid_to, user.get("username"),
                      utcnow()))
        if plan:
            conn.execute("UPDATE hrm_onb_tasks SET status='done', done_by=?, done_at=?, note='induction recorded' "
                         "WHERE plan_id=? AND step_key='orientation' AND owner='hr_training' AND status='open'",
                         (user.get("username"), utcnow(), plan["id"]))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_induction_record", f"employee {emp} {ack}")
    return True, None


def _scope(user):
    """(sql, params) on prob_employees `e`: the department limit of the account reading a list."""
    from app.hrm.core.services import dept_scope_sql
    return dept_scope_sql(user, "e") if user else ("1=1", [])


def inductions(conn, employee_id=None, user=None):
    scope, q = _scope(user)
    sql = ("SELECT i.*, e.employee_name, e.employee_code FROM hrm_inductions i JOIN prob_employees e "
           f"ON e.id=i.employee_id WHERE {scope} ")
    if employee_id:
        sql, q = sql + "AND i.employee_id=? ", q + [employee_id]
    return [dict(r) for r in conn.execute(sql + "ORDER BY i.delivered_on DESC, i.id DESC LIMIT 500", q)]


def induction_due(conn, user=None):
    """Who is (or will be) on the line without a valid induction: new joiners whose active
    plan has none yet (overdue past the policy's grace window after the first day), and
    any active worker whose latest induction failed its check or has expired (overdue)."""
    pol, (scope, sq) = policy(conn), _scope(user)
    grace = (pol or {}).get("grace_days") or 0
    today = c.today().isoformat()
    out, seen = [], set()
    for r in conn.execute("SELECT p.id AS plan_id, p.ref, p.start_date, e.id AS employee_id, e.employee_name, "
                          "e.employee_code FROM hrm_onb_plans p JOIN prob_employees e ON e.id=p.employee_id "
                          "WHERE p.status='active' AND NOT EXISTS (SELECT 1 FROM hrm_inductions i "
                          "WHERE i.employee_id=p.employee_id AND i.plan_id=p.id AND " + _valid_induction_sql() + ") "
                          f"AND {scope} ORDER BY p.start_date", [today] + sq).fetchall():
        d = dict(r)
        sd = c.as_date(d["start_date"])
        d["overdue"] = bool(sd and c.today() > sd + c.timedelta(days=grace))
        out.append(d)
        seen.add(d["employee_id"])
    for r in conn.execute("SELECT i.employee_id, i.passed, i.valid_to, e.employee_name, e.employee_code "
                          "FROM hrm_inductions i JOIN prob_employees e ON e.id=i.employee_id "
                          "WHERE COALESCE(e.is_deleted,0)=0 AND (e.active=1 OR e.employment_status='draft') "
                          f"AND {scope} ORDER BY i.employee_id, i.delivered_on DESC, i.id DESC", sq).fetchall():
        if r["employee_id"] in seen:
            continue
        seen.add(r["employee_id"])           # the latest record per worker decides
        if r["passed"] == 0 or (r["valid_to"] and r["valid_to"] < today):
            out.append({"plan_id": None, "ref": None, "start_date": None, "employee_id": r["employee_id"],
                        "employee_name": r["employee_name"], "employee_code": r["employee_code"], "overdue": True,
                        "reason": "failed" if r["passed"] == 0 else "expired"})
    return out


# ====================================================================== preboarding
def preboarding(conn, status=None, user=None):
    scope, q = _scope(user)
    sql = ("SELECT b.*, k.full_name, k.ref AS cand_ref, o.ref AS offer_ref, o.position, p.ref AS plan_ref "
           "FROM hrm_onb_preboarding b LEFT JOIN hrm_candidates k ON k.id=b.candidate_id "
           "LEFT JOIN hrm_offers o ON o.id=b.offer_id LEFT JOIN hrm_onb_plans p ON p.id=b.plan_id "
           f"LEFT JOIN prob_employees e ON e.id=b.employee_id WHERE {scope} ")
    if status:
        sql, q = sql + "AND b.status=? ", q + [status]
    rows = [dict(r) for r in conn.execute(sql + "ORDER BY b.joining_date, b.id LIMIT 500", q)]
    for r in rows:
        r["docs_open"] = conn.execute("SELECT COUNT(*) AS n FROM hrm_onb_tasks WHERE plan_id=? AND phase='before_day1' "
                                      "AND status='open'", (r["plan_id"],)).fetchone()["n"] if r["plan_id"] else 0
    return rows


_PRE_NEXT = {"open": ("in_progress", "cancelled"), "in_progress": ("ready", "cancelled"),
             "ready": ("joined", "cancelled")}


def preboarding_status(bid, status, user, note=None):
    conn = get_db()
    try:
        b = conn.execute("SELECT * FROM hrm_onb_preboarding WHERE id=?", (bid,)).fetchone()
        if not b or not _in_dept(user, b["employee_id"]):
            return False, "not_found"
        if status not in _PRE_NEXT.get(b["status"], ()):
            return False, "bad_state"
        if status == "cancelled" and not c.text(note):
            return False, "reason_required"
        if status == "cancelled" and b["offer_id"]:   # the hire is off: undo all of it, not this line alone
            from app.hrm.recruit import pipeline as pl
            ok, err = pl.did_not_join(b["offer_id"], user, note)
            return (True, bid) if ok else (False, err)
        conn.execute("UPDATE hrm_onb_preboarding SET status=?, note=COALESCE(?, note), updated_at=? WHERE id=?",
                     (status, c.text(note), utcnow(), bid))
        conn.commit()
    finally:
        conn.close()
    return True, bid


# ========================================================== console, reminders, mine
def remind_day90(conn, today=None):
    """Last week before day 90: ring recruitment once per plan to send the probation
    form (the deck's trigger). Returns how many plans were due."""
    t = today or c.today()
    due = conn.execute("SELECT id, ref, day90_date, created_by FROM hrm_onb_plans WHERE status='active' AND "
                       "probation_case_id IS NULL AND day90_date<=?",
                       ((t + c.timedelta(days=DAY90_LEAD)).isoformat(),)).fetchall()
    if due:
        rec = [u["username"] for u in c.users_with_role(conn, "hr_recruiter")]
        if not rec:                          # nobody holds the role: every onboarding manager hears it
            rec = [u["username"] for u in c.users_with_perm(conn, c.OM)]
        for p in due:
            c.bell(conn, rec + [p["created_by"]], "Probation form due", f"{p['ref']} · day 90 = {p['day90_date']}",
                   f"/hr/onboarding/plans/{p['id']}", ext_key=f"hrm:onb:d90:{p['id']}")
        conn.commit()
    return len(due)


def remind_day90_sweep():
    """The platform scheduler's pass (app/approvals/scheduler._sweeps, /api/cron/tick):
    the day-90 reminder rings even when nobody opens the onboarding pages."""
    conn = get_db()
    try:
        return remind_day90(conn)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def console(conn, user=None):
    today = c.today().isoformat()
    remind_day90(conn)
    plans, (scope, sq) = list_plans(conn, "active", user=user), _scope(user)
    mine = f"p.employee_id IN (SELECT e.id FROM prob_employees e WHERE {scope})"
    return {
        "active": len(plans),
        "avg_progress": c.pct(sum(p["progress"] for p in plans), len(plans) * 100) or 0,
        "overdue_tasks": conn.execute("SELECT COUNT(*) AS n FROM hrm_onb_tasks t JOIN hrm_onb_plans p ON p.id=t.plan_id "
                                      f"WHERE p.status='active' AND t.status='open' AND t.due_date<? AND {mine}",
                                      [today] + sq).fetchone()["n"],
        "upcoming": [p for p in plans if (p["start_date"] or "") >= today][:10],
        "day90_soon": [p for p in plans if p["day90_date"] and p["day90_date"] <= (
            c.today() + c.timedelta(days=DAY90_LEAD)).isoformat()],
        "outcomes": {r["outcome"]: r["n"] for r in conn.execute(
            f"SELECT p.outcome, COUNT(*) AS n FROM hrm_onb_plans p WHERE p.outcome IS NOT NULL AND {mine} GROUP BY p.outcome",
            sq)},
        "plans": plans[:20],
    }


def my_plan(conn, user):
    emp = c.employee_of(conn, user)
    if not emp:
        return None
    r = conn.execute("SELECT id FROM hrm_onb_plans WHERE employee_id=? ORDER BY (status='active') DESC, id DESC LIMIT 1",
                     (emp,)).fetchone()
    return get_plan(conn, r["id"]) if r else None


def my_tasks(conn, user):
    """Open checklist lines this user may tick: their role's (inside their department limit), or theirs as the
    hiring manager / buddy / the new employee themself."""
    emp, (scope, sq) = c.employee_of(conn, user), _scope(user)
    rows = conn.execute("SELECT t.*, p.ref, p.hiring_manager_user_id, p.buddy_user_id, p.employee_id, e.employee_name, "
                        f"CASE WHEN {scope} THEN 1 ELSE 0 END AS in_dept "
                        "FROM hrm_onb_tasks t JOIN hrm_onb_plans p ON p.id=t.plan_id JOIN prob_employees e "
                        "ON e.id=p.employee_id WHERE p.status='active' AND t.status='open' ORDER BY t.due_date, t.id "
                        "LIMIT 400", sq).fetchall()
    out = []
    for r in rows:
        o = r["owner"]
        if (o == user.get("role") and r["in_dept"] or (o == "hiring_manager" and r["hiring_manager_user_id"] == user["id"])
                or (o == "buddy" and r["buddy_user_id"] == user["id"]) or (o == "employee" and emp == r["employee_id"])):
            out.append(dict(r))
    return out


def work_items(user):
    """/my-work rows (lane D): interviews I sit on and have not evaluated, my own
    onboarding plan, and the checklist lines waiting for me. Never raises."""
    out = []
    conn = get_db()
    try:
        for r in conn.execute(
                "SELECT i.id, i.ref, i.scheduled_at, k.full_name FROM hrm_interviews i JOIN hrm_panel p "
                "ON p.interview_id=i.id JOIN hrm_applications a ON a.id=i.application_id JOIN hrm_candidates k "
                "ON k.id=a.candidate_id WHERE p.user_id=? AND i.status='scheduled' AND NOT EXISTS "
                "(SELECT 1 FROM hrm_evaluations e WHERE e.interview_id=i.id AND e.user_id=?) "
                "ORDER BY i.scheduled_at LIMIT 10", (user["id"], user["id"])).fetchall():
            out.append({"kind": "interview", "title": f"{r['ref']} · {r['full_name']}", "due_utc": r["scheduled_at"],
                        "url": f"/hr/recruit/interviews/{r['id']}"})
        mine = my_plan(conn, user)
        if mine and mine["status"] == "active":
            out.append({"kind": "my_onboarding", "title": f"{mine['ref']} · {mine['progress']}%",
                        "due": mine["day90_date"], "url": "/hr/me/onboarding"})
        for t in my_tasks(conn, user)[:8]:
            out.append({"kind": "onboarding_task", "title": f"{t['employee_name']} · {t['title_en']}",
                        "due": t["due_date"], "url": f"/hr/onboarding/plans/{t['plan_id']}"})
        from app.hrm.recruit.extras_j import it_work_items      # lane J: IT equipment hand-offs
        out += it_work_items(conn, user)
        # the hiring manager's P1.3 decision after the technical interview (/hr/team/interviews)
        for t in c.wf.pending_for(user):
            if (t["process_key"] == "p13_selection" and t["step_key"] == "technical_interview"
                    and t["assignee_user_id"] == user["id"]):
                out.append({"kind": "team_decision", "title": t.get("ref") or f"APP-{t['subject_id']:05d}",
                            "due_utc": t["due_at"], "url": "/hr/team/interviews"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out

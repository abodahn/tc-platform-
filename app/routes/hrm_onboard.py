"""
HR lane D — onboarding to day 90 (P1.4) under /hr/onboarding, plus the new
employee's own page /hr/me/onboarding.

Onboarding roles see every plan; a hiring manager or buddy sees only the plans
they are named on; the new employee sees only their own (verified account link).
Checklist lines are ticked by their owner (role, hiring manager, buddy or the
employee) — checked again server-side in services.task_set.
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm import workflow as wf
from app.hrm.onboard import services as ob
from app.hrm.onboard.schema import PHASES
from app.hrm.recruit import common as c
from app.probation import services as prob

bp = Blueprint("hrm_onboard", __name__, url_prefix="/hr")
OV, OM, OA = c.OV, c.OM, c.OA


def _u():
    return current_user()


def _done(ok, val, ok_msg="hrm.onb.msg.saved"):
    if ok:
        flash(ok_msg, "success")
    else:
        flash(val if str(val).startswith("hrm.") else "hrm.onb.err." + str(val), "error")


@bp.route("/onboarding")
@login_required
def console():
    user = _u()
    if not c.can(user, OV):
        return redirect(url_for("hrm_onboard.plans"))
    conn = get_db()
    try:
        d = ob.console(conn, user)
        pol = ob.policy(conn)
        due = ob.induction_due(conn, user)
    finally:
        conn.close()
    return render_template("hrm/onboard/console.html", d=d, pol=pol, due=due, active="hrm_onb")


# -------------------------------------------------------------------- preboarding
@bp.route("/onboarding/preboarding", methods=["GET", "POST"])
@login_required
@permission_required(OV)
def preboarding():
    user = _u()
    if request.method == "POST":
        if not c.can(user, OM):
            abort(403)
        _done(*ob.preboarding_status(request.form.get("id", type=int), request.form.get("status"), user,
                                     request.form.get("note")))
        return redirect(url_for("hrm_onboard.preboarding"))
    st = request.args.get("status") if request.args.get("status") in ob.PREBOARDING_STATUSES else None
    conn = get_db()
    try:
        rows = ob.preboarding(conn, st, user)
    finally:
        conn.close()
    return render_template("hrm/onboard/preboarding.html", rows=rows, status=st, statuses=ob.PREBOARDING_STATUSES,
                           nxt=ob._PRE_NEXT, active="hrm_onb")


# -------------------------------------------------------------------------- plans
@bp.route("/onboarding/plans")
@login_required
def plans():
    user = _u()
    st = request.args.get("status") if request.args.get("status") in ("active", "completed", "cancelled") else None
    conn = get_db()
    try:
        rows = ob.list_plans(conn, st, None if c.can(user, OV) else user["id"], user)
    finally:
        conn.close()
    if not rows and not c.can(user, OV) and not st:
        conn = get_db()
        try:
            hm = c.is_line_manager(conn, user)
        finally:
            conn.close()
        if not hm:
            abort(403)
    return render_template("hrm/onboard/plans.html", rows=rows, status=st, active="hrm_onb")


@bp.route("/onboarding/plans/new", methods=["GET", "POST"])
@login_required
@permission_required(OM)
def plan_new():
    user = _u()
    if request.method == "POST":
        ok, val = ob.plan_create_manual(request.form, user)
        _done(ok, val, "hrm.onb.msg.plan_started")
        if ok:
            return redirect(url_for("hrm_onboard.plan", pid=val))
    from app.hrm.core.services import dept_scope_sql
    scope, args = dept_scope_sql(user, "e")
    conn = get_db()
    try:
        emps = [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e WHERE COALESCE(e.is_deleted,0)=0 "
            "AND NOT EXISTS (SELECT 1 FROM hrm_onb_plans p WHERE p.employee_id=e.id AND p.status='active') "
            f"AND {scope} ORDER BY e.employee_name LIMIT 20000", args)]
        data = {"emps": emps, "tpls": [t for t in ob.templates(conn) if t["active"]], "users": c.active_users(conn)}
    finally:
        conn.close()
    return render_template("hrm/onboard/plan_new.html", form=request.form, active="hrm_onb", **data)


@bp.route("/onboarding/plans/<int:pid>")
@login_required
def plan(pid):
    user = _u()
    conn = get_db()
    try:
        p = ob.get_plan(conn, pid)
        if not ob.can_see_plan(conn, user, p):
            abort(404 if not p else 403)
        tasks = ob.plan_tasks(conn, pid)
        for t in tasks:
            t["may"] = p["status"] == "active" and ob._may_tick(conn, user, p, t)
        conf = ob.can_see_confidential(user, p)
        data = {"p": p, "tasks": tasks, "conf": conf, "r360": ob.reviews_360(conn, pid) if conf else [],
                "appeals": ob.appeals(conn, pid) if conf or user["id"] == p["employee_user_id"] else [],
                "surveys": ob.surveys(conn, pid), "inductions": ob.inductions(conn, p["employee_id"]),
                "it_rows": xj.it_handoffs(conn, plan_id=pid),  # lane J (xj: imported at the end of this module)
                "users": c.active_users(conn) if (c.can(user, OM) or c.can(user, OA) or user["id"] in p["hm_ids"]) else []}
    finally:
        conn.close()
    wtasks, _ = c.wf_open_tasks(p["wf_instance_id"])
    case = prob.get_case_full(p["probation_case_id"]) if p["probation_case_id"] else None
    data.update(case_says=ob.case_says(p), can_open_case=bool(case) and prob.can_view_case(user, case),
                may_cancel=ob.can_cancel(user, p) and c.can(user, OM))
    for t in wtasks:
        if t["step_key"] == "hm_decision":        # the manager carries out what the probation case decided
            t["only"] = {"confirm": "approve", "not_confirm": "reject"}.get(data["case_says"], "wait")
    return render_template("hrm/onboard/plan.html", wtasks=wtasks, history=c.wf_history(p["wf_instance_id"]),
                           my_ids={t["id"] for t in wf.pending_for(user)}, phases=PHASES,
                           relations=ob.RELATIONS, respondents=ob.RESPONDENTS, today=c.today().isoformat(),
                           active="hrm_onb", **data)


@bp.route("/onboarding/plans/<int:pid>/<what>", methods=["POST"])
@login_required
def plan_post(pid, what):
    user, f = _u(), request.form
    conn = get_db()
    try:
        p = ob.get_plan(conn, pid)
        if not ob.can_see_plan(conn, user, p):
            abort(404 if not p else 403)
    finally:
        conn.close()
    if what == "task":
        done = "na" if f.get("done") == "na" else f.get("done") == "1"
        _done(*ob.task_set(pid, f.get("task_id", type=int), user, done, f.get("note")))
    elif what == "act":
        _done(*ob.plan_act(pid, f.get("task_id", type=int), user, f.get("decision"), f.get("reason"), f),
              "hrm.onb.msg.done")
    elif what == "save":
        _done(*ob.plan_save(pid, f, user))
    elif what == "360":
        _done(*ob.add_360(pid, f, user))
    elif what == "appeal":
        _done(*ob.submit_appeal(pid, f, user), "hrm.onb.msg.appeal_sent")
    elif what == "survey":
        _done(*ob.add_survey(pid, f, user))
    elif not c.can(user, OM):
        abort(403)
    elif what == "email":
        ok, val = ob.send_plan_email(pid, f.get("kind"), user)
        if ok:
            flash("hrm.onb.msg.email_" + val, "success" if val == "sent" else "info")
        else:
            _done(ok, val)
    elif what == "cancel":
        _done(*ob.cancel_plan(pid, user, f.get("reason")))
    else:
        abort(404)
    nxt = f.get("next") or ""
    if nxt in ("/hr/me/onboarding", "/hr/onboarding/tasks"):
        return redirect(nxt)
    return redirect(url_for("hrm_onboard.plan", pid=pid))


# ---------------------------------------------------------------------- templates
@bp.route("/onboarding/templates", methods=["GET", "POST"])
@login_required
@permission_required(OV)
def templates():
    user = _u()
    conn = get_db()
    try:
        if request.method == "POST":
            if not c.can(user, OM):
                abort(403)
            if request.form.get("settings"):
                for k in ("onb_documents_ar", "onb_documents_en", "onb_transport_email"):
                    c.set_setting(conn, k, c.text(request.form.get(k), 3000) or "", user)
                conn.commit()
                c.audit(user, "hrm_onb_settings", "documents/transport")
                flash("hrm.onb.msg.saved", "success")
                return redirect(url_for("hrm_onboard.templates"))
            ok, val = ob.template_create(request.form, user)
            _done(ok, val)
            return redirect(url_for("hrm_onboard.template", tid=val) if ok else url_for("hrm_onboard.templates"))
        rows = ob.templates(conn)
        st = {k: c.setting(conn, k, "") for k in ("onb_documents_ar", "onb_documents_en", "onb_transport_email")}
    finally:
        conn.close()
    return render_template("hrm/onboard/templates.html", rows=rows, st=st, active="hrm_onb")


@bp.route("/onboarding/templates/<int:tid>", methods=["GET", "POST"])
@login_required
@permission_required(OV)
def template(tid):
    user = _u()
    if request.method == "POST":
        if not c.can(user, OM):
            abort(403)
        a = request.form.get("action")
        if a == "add":
            _done(*ob.template_add_task(tid, request.form, user))
        elif a == "remove":
            _done(*ob.template_remove_task(tid, request.form.get("item_id", type=int), user))
        elif a == "default":
            _done(*ob.template_set_default(tid, user))
        else:
            abort(404)
        return redirect(url_for("hrm_onboard.template", tid=tid))
    conn = get_db()
    try:
        t = ob.template(conn, tid)
    finally:
        conn.close()
    if not t:
        abort(404)
    return render_template("hrm/onboard/template.html", t=t, phases=PHASES, phase_steps=ob.PHASE_STEPS,
                           owners=ob.OWNERS, active="hrm_onb")


# ---------------------------------------------------------------------- induction
@bp.route("/onboarding/induction", methods=["GET", "POST"])
@login_required
@permission_required(OV)
def induction():
    user = _u()
    if request.method == "POST":
        a = request.form.get("action")
        if a == "confirm":
            if not c.can(user, OA):
                abort(403)
            _done(*ob.policy_confirm(request.form.get("id", type=int), user))
        elif not c.can(user, OM):
            abort(403)
        elif a == "policy":
            _done(*ob.policy_save(request.form, user))
        elif a == "record":
            _done(*ob.record_induction(request.form, user), "hrm.onb.msg.induction_recorded")
        else:
            abort(404)
        return redirect(url_for("hrm_onboard.induction"))
    scope, args = ob._scope(user)
    conn = get_db()
    try:
        data = {"pol": ob.policy(conn), "series": ob.policy_series(conn), "rows": ob.inductions(conn, user=user),
                "due": ob.induction_due(conn, user),
                "emps": [dict(r) for r in conn.execute(
                    "SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e JOIN hrm_onb_plans p "
                    f"ON p.employee_id=e.id WHERE p.status='active' AND {scope} ORDER BY e.employee_name", args)]}
    finally:
        conn.close()
    return render_template("hrm/onboard/induction.html", acks=ob.ACKS, today=c.today().isoformat(),
                           active="hrm_onb", **data)


@bp.route("/onboarding/probation")
@login_required
@permission_required(OV)
def probation():
    """Day-90 review: every plan in its last week or past day 90, with its
    /hr/probation case once recruitment has sent the form."""
    conn = get_db()
    try:
        ob.remind_day90(conn)
        horizon = (c.today() + c.timedelta(days=ob.DAY90_LEAD)).isoformat()
        rows = [p for p in ob.list_plans(conn, user=_u()) if p["status"] == "active" and (p["day90_date"] or "9") <= horizon
                or p["outcome"]]
    finally:
        conn.close()
    return render_template("hrm/onboard/probation.html", rows=rows, today=c.today().isoformat(), active="hrm_onb")


# ------------------------------------------------------------------ mine / my tasks
@bp.route("/onboarding/tasks")
@login_required
def my_tasks():
    user = _u()
    conn = get_db()
    try:
        rows = ob.my_tasks(conn, user)
    finally:
        conn.close()
    return render_template("hrm/onboard/my_tasks.html", rows=rows, today=c.today().isoformat(), active="hrm_onb")


@bp.route("/me/onboarding")
@login_required
def mine():
    user = _u()
    conn = get_db()
    try:
        p = ob.my_plan(conn, user)
        tasks = ob.plan_tasks(conn, p["id"]) if p else []
        appeals = ob.appeals(conn, p["id"]) if p else []
    finally:
        conn.close()
    return render_template("hrm/onboard/mine.html", p=p, tasks=tasks, appeals=appeals, phases=PHASES,
                           respondents=ob.RESPONDENTS, active="hrm_onb")


# =============================================================================================
# HR lane J — internal careers, self-referral, onboarding survey analytics, IT hand-offs
# =============================================================================================
from app.hrm.constants import HUB_PERMS              # noqa: E402
from app.hrm.recruit import extras_j as xj         # noqa: E402


@bp.route("/careers")
@login_required
@permission_required(*HUB_PERMS)   # lane J: any HR user or linked employee; acting needs a link
def careers():
    conn = get_db()
    try:
        emp, vacs = xj.careers(conn, _u())
    finally:
        conn.close()
    return render_template("hrm/onboard/careers.html", emp=emp, vacs=vacs, active="hrm_careers")


@bp.route("/careers/<int:vid>/apply", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)   # lane J: any HR user or linked employee; acting needs a link
def careers_apply(vid):
    ok, val = xj.careers_apply(vid, _u())
    if ok:
        flash("hrm.rec.car.msg_applied", "success")
    else:
        flash("hrm.rec.err." + str(val), "error")
    return redirect(url_for("hrm_onboard.careers"))


@bp.route("/me/referral", methods=["GET", "POST"])
@login_required
@permission_required(*HUB_PERMS)   # lane J: any HR user or linked employee; acting needs a link
def me_referral():
    user = _u()
    if request.method == "POST":
        ok, val = xj.self_referral(request.form, user)
        if ok:
            flash("hrm.rec.ref.msg_sent", "success")
            return redirect(url_for("hrm_onboard.me_referral"))
        flash("hrm.rec.err." + str(val), "error")
    conn = get_db()
    try:
        emp = c.employee_of(conn, user)
        mine = xj.my_referrals(conn, emp) if emp else []
        vacs = xj.live_vacancies(conn)
    finally:
        conn.close()
    return render_template("hrm/onboard/referral.html", emp=emp, mine=mine, vacs=vacs,
                           form=request.form if request.method == "POST" else {}, active="hrm_referral")


@bp.route("/onboarding/surveys")
@login_required
@permission_required(OV)
def survey_analytics():
    conn = get_db()
    try:
        a = xj.survey_analytics(conn)
    finally:
        conn.close()
    return render_template("hrm/onboard/surveys.html", a=a, questions=xj.SURVEY_QUESTIONS,
                           milestones=xj.SURVEY_MILESTONES, active="hrm_onb")


@bp.route("/onboarding/it-handoffs", methods=["GET", "POST"])
@login_required
@permission_required(OV)
def it_handoffs():
    if request.method == "POST":
        pid = request.form.get("plan_id", type=int)
        _done(*xj.it_handoff_create(pid, request.form, _u()))
        return redirect(url_for("hrm_onboard.plan", pid=pid) if pid else url_for("hrm_onboard.it_handoffs"))
    conn = get_db()
    try:
        rows = xj.it_handoffs(conn, request.args.get("status") or None, user=_u())
    finally:
        conn.close()
    return render_template("hrm/onboard/it_handoffs.html", rows=rows, status=request.args.get("status") or "",
                           active="hrm_onb")


@bp.route("/onboarding/it-handoffs/<int:hid>/done", methods=["POST"])
@login_required
@permission_required(OM)
def it_handoff_done(hid):
    _done(*xj.it_handoff_done(hid, request.form, _u()))
    return redirect(url_for("hrm_onboard.it_handoffs"))
# ---- end lane J ----

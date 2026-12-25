"""
HR lane E — performance pages under /hr:
  /hr/perf                          overview: open cycles, reviews by status, overdue, PIPs (hrm_perf_view)
  /hr/perf/cycles  [/<id>]          appraisal cycles: create, period, rating scale, template, population, launch, close
  /hr/perf/templates [/<id>]        what a review rates: criteria (competency library) and weights, goals weight %
  /hr/perf/appraisals [/<id>]       every review in scope (HR) / one review (HR, the line manager)
  /hr/perf/appraisals.csv           appraisal register (hrm_data_export, audited)
  /hr/perf/goals                    goals / KPIs across reviews, incl. the onboarding 3-month KPI plan
  /hr/perf/lifecycle [/<emp_id>]    probation -> confirmed -> appraisals -> changes timeline per employee
  /hr/perf/pips [/new, /<id>]       performance improvement plans
  /hr/me/reviews, /hr/me/appraisal/<id>   the employee's own reviews (and PIPs)
  /hr/team/appraisals               the line manager's team reviews (reporting line, not a role)
Every POST carries the CSRF token (app/csrf.py); every view re-checks access server-side.
"""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm.core import services as S
from app.hrm.perf import services as P

bp = Blueprint("hrm_perf", __name__, url_prefix="/hr")
PV, PM, PA = P.PV, P.PM, P.PA
REVIEW_ACTIONS = ("goal", "self", "manager", "calibrate", "signoff", "ack", "refusal", "appeal", "appeal_decide",
                  "cancel", "skip_self")


def _u():
    return current_user()


def _done(res, ok_msg="hrm.perf.msg.saved"):
    ok, val = res
    flash(ok_msg if ok else (val if str(val).startswith("hrm.") else "hrm.perf.err.save"), "success" if ok else "error")
    return ok, val


def _org(conn):
    q = lambda t: [dict(r) for r in conn.execute(f"SELECT id, name_en, name_ar, name_tr FROM {t} WHERE "
                                                 "COALESCE(active,1)=1 ORDER BY name_en")]
    return {"depts": q("hrm_departments"), "sections": q("hrm_sections"), "jobs": q("hrm_jobs")}


# ------------------------------------------------------------------------ overview
@bp.route("/perf")
@login_required
@permission_required(PV)
def overview():
    return render_template("hrm/perf/overview.html", d=P.overview(_u()), active="hrm_perf")


# -------------------------------------------------------------------------- cycles
@bp.route("/perf/cycles", methods=["GET", "POST"])
@login_required
@permission_required(PV)
def cycles():
    user = _u()
    if request.method == "POST":
        ok, val = _done(P.cycle_save(request.form, user), "hrm.perf.msg.cycle_saved")
        if ok:
            return redirect(url_for("hrm_perf.cycle", cid=val))
    conn = get_db()
    try:
        rows, tpls = P.cycles(conn), P.templates(conn, active_only=True)
    finally:
        conn.close()
    return render_template("hrm/perf/cycles.html", rows=rows, tpls=tpls, scale=P.DEFAULT_SCALE, form=request.form,
                           active="hrm_perf")


@bp.route("/perf/cycles/<int:cid>", methods=["GET", "POST"])
@login_required
@permission_required(PV)
def cycle(cid):
    user = _u()
    if request.method == "POST":
        _done(P.cycle_save(request.form, user, cid), "hrm.perf.msg.cycle_saved")
        return redirect(url_for("hrm_perf.cycle", cid=cid))
    conn = get_db()
    try:
        c = P.get_cycle(conn, cid)
        if not c:
            abort(404)
        pop = P.population(conn, c) if c["status"] == "draft" else []
        data = {"c": c, "pop_n": len(pop), "pop": pop[:50], "tpls": P.templates(conn, active_only=True),
                "crit": P.criteria(conn, c["template_id"]) if c["template_id"] else [], **_org(conn)}
    finally:
        conn.close()
    rows = P.reviews_list(user, {"cycle": cid}, limit=2000) if c["status"] != "draft" else []
    return render_template("hrm/perf/cycle.html", rows=rows, active="hrm_perf", **data)


@bp.route("/perf/cycles/<int:cid>/<action>", methods=["POST"])
@login_required
@permission_required(PM)
def cycle_action(cid, action):
    user = _u()
    if action == "launch":
        _done(P.launch(cid, user), "hrm.perf.msg.launched")
    elif action in ("close", "cancel"):
        _done(P.cycle_close(cid, user, cancel=action == "cancel"), "hrm.perf.msg.saved")
    elif action == "start_missing":
        _done(P.start_missing(cid, user), "hrm.perf.msg.started")
    elif action == "add_missing":
        _done(P.add_missing(cid, user), "hrm.perf.msg.added")
    else:
        abort(404)
    return redirect(url_for("hrm_perf.cycle", cid=cid))


# ----------------------------------------------------------------------- templates
@bp.route("/perf/templates", methods=["GET", "POST"])
@login_required
@permission_required(PV)
def templates():
    user = _u()
    if request.method == "POST":
        ok, val = _done(P.template_save(request.form, user))
        if ok:
            return redirect(url_for("hrm_perf.template", tid=val))
    conn = get_db()
    try:
        rows = P.templates(conn)
    finally:
        conn.close()
    return render_template("hrm/perf/templates.html", rows=rows, active="hrm_perf")


@bp.route("/perf/templates/<int:tid>", methods=["GET", "POST"])
@login_required
@permission_required(PV)
def template(tid):
    user = _u()
    if request.method == "POST":
        if request.form.get("part") == "criterion":
            _done(P.criterion_save(tid, request.form, user))
        elif request.form.get("part") == "copy":
            ok, val = _done(P.template_copy(tid, user))
            if ok:
                return redirect(url_for("hrm_perf.template", tid=val))
        else:
            _done(P.template_save(request.form, user, tid))
        return redirect(url_for("hrm_perf.template", tid=tid))
    conn = get_db()
    try:
        t = next((x for x in P.templates(conn) if x["id"] == tid), None)
        if not t:
            abort(404)
        comps = P.competencies(conn)
    finally:
        conn.close()
    return render_template("hrm/perf/template.html", t=t, comps=comps, active="hrm_perf")


# ---------------------------------------------------------------------- appraisals
@bp.route("/perf/appraisals")
@login_required
@permission_required(PV)
def appraisals():
    user = _u()
    f = request.args
    conn = get_db()
    try:
        cyc, org = P.cycles(conn), _org(conn)
    finally:
        conn.close()
    return render_template("hrm/perf/appraisals.html", rows=P.reviews_list(user, f), cycles=cyc, f=f,
                           statuses=P.STATUSES, active="hrm_perf", **org)


@bp.route("/perf/appraisals.csv")
@login_required
@permission_required(PV)
def appraisals_csv():
    user = _u()
    if not P.can(user, "hrm_data_export"):
        abort(403)
    return Response(P.export_csv(user, request.args), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=appraisals.csv"})


def _review_page(rid, want_self):
    user = _u()
    conn = get_db()
    try:
        rv = P.get_review(conn, rid, P._lang(user))
        level = P.review_access(conn, user, rv)
        if not rv or not level:
            abort(404)
        if (level == "self") != want_self:
            return redirect(url_for("hrm_perf.my_review" if level == "self" else "hrm_perf.review", rid=rid))
        steps = P.open_steps(conn, rv)
        witnesses = [] if level == "self" else [dict(r) for r in conn.execute(
            "SELECT id, employee_code, employee_name FROM prob_employees WHERE COALESCE(is_deleted,0)=0 AND id!=? "
            "ORDER BY employee_code LIMIT 3000", (rv["employee_id"],))]
        try:
            courses = [dict(r) for r in conn.execute("SELECT id, code, title_en, title_ar, title_tr FROM hrm_courses "
                                                     "WHERE active=1 ORDER BY code")]
        except Exception:
            conn.rollback()
            courses = []
        pips = [dict(r) for r in conn.execute("SELECT id, ref, status FROM hrm_pips WHERE review_id=?", (rid,))]
        decides = P.may_decide(conn, user, rv)
    finally:
        conn.close()
    mine = {t["step_key"]: t for t in P.my_tasks_on(user, rv.get("wf_instance_id"))}
    v = P.view_for(rv, level)
    calc = P.compute(rv["goals"], rv["scores"], rv["goals_weight"], "manager") if level != "self" or v["shared"] else None
    return render_template("hrm/perf/review.html", rv=v, level=level, mine=mine, steps=steps, calc=calc,
                           witnesses=witnesses, courses=courses, pips=pips, levels=P.GOAL_LEVELS,
                           can_appeal=level == "self" and not P.appeal_window(rv), appeal_days=P.appeal_days(),
                           decides=decides,
                           active="hrm_me_reviews" if level == "self" else
                           ("hrm_team_appraisals" if level == "manager" else "hrm_perf"))


@bp.route("/perf/appraisals/<int:rid>")
@login_required
def review(rid):
    return _review_page(rid, want_self=False)


@bp.route("/me/appraisal/<int:rid>")
@login_required
def my_review(rid):
    return _review_page(rid, want_self=True)


@bp.route("/perf/appraisals/<int:rid>/<action>", methods=["POST"])
@login_required
def review_action(rid, action):
    if action not in REVIEW_ACTIONS:
        abort(404)
    user, f = _u(), request.form
    submit = f.get("op") != "save"
    dec = f.get("decision") if f.get("decision") in ("approve", "reject") else None   # the engine refuses None
    res = {"goal": lambda: P.goal_save(rid, f, user),
           "self": lambda: P.self_submit(rid, f, user, submit),
           "manager": lambda: P.manager_submit(rid, f, user, submit),
           "calibrate": lambda: P.calibrate(rid, f, user, dec),
           "signoff": lambda: P.signoff(rid, user, dec, f.get("reason")),
           "ack": lambda: P.acknowledge(rid, {"kind": "acknowledged", "comment": f.get("comment")}, user),
           "refusal": lambda: P.acknowledge(rid, dict(f.items(), kind="refused_to_sign"), user),
           "appeal": lambda: P.appeal(rid, f, user),
           "appeal_decide": lambda: P.appeal_decide(rid, f, user),
           "cancel": lambda: P.review_cancel(rid, f, user),
           "skip_self": lambda: P.skip_self(rid, f, user)}[action]()
    _done(res, "hrm.perf.msg.submitted" if action in ("self", "manager", "calibrate", "signoff") and submit
          else "hrm.perf.msg.saved")
    conn = get_db()
    try:
        rv = P.get_review(conn, rid)
        level = P.review_access(conn, user, rv)
    finally:
        conn.close()
    if not level:
        return redirect(url_for("hrm_perf.team" if action == "manager" else "hrm.approvals"))
    return redirect(url_for("hrm_perf.my_review" if level == "self" else "hrm_perf.review", rid=rid))


@bp.route("/me/reviews")
@login_required
def my_reviews():
    user = _u()
    conn = get_db()
    try:
        linked = bool(P.my_emp(conn, user))
    finally:
        conn.close()
    if not linked:
        return render_template("hrm/core/not_linked.html", active="hrm_me_reviews")
    return render_template("hrm/perf/my_reviews.html", rows=P.my_reviews(user), pips=P.my_pips(user),
                           active="hrm_me_reviews")


@bp.route("/team/appraisals")
@login_required
def team():
    user = _u()
    conn = get_db()
    try:
        team_ok = P.has_team(conn, user)
    finally:
        conn.close()
    if not team_ok and not P.can(user, PV):
        abort(403)
    st = request.args.get("status")
    rows = P.team_reviews(user, st)
    return render_template("hrm/perf/team.html", rows=rows, status=st, statuses=P.STATUSES,
                           pips=[p for p in P.pips_list(user, {}) if p["status"] in ("draft", "active")],
                           team_ok=team_ok, active="hrm_team_appraisals")


@bp.route("/perf/goals")
@login_required
@permission_required(PV)
def goals():
    user = _u()
    conn = get_db()
    try:
        cyc = P.cycles(conn)
    finally:
        conn.close()
    return render_template("hrm/perf/goals.html", rows=P.goals_list(user, request.args), cycles=cyc, f=request.args,
                           active="hrm_perf")


# ----------------------------------------------------------------------- lifecycle
@bp.route("/perf/lifecycle", methods=["GET", "POST"])
@login_required
@permission_required(PV)
def lifecycle():
    user = _u()
    if request.method == "POST":
        _done(P.lc_decide(request.form.get("case_id", type=int), request.form, user))
        return redirect(url_for("hrm_perf.lifecycle"))
    conn = get_db()
    try:
        org = _org(conn)
    finally:
        conn.close()
    return render_template("hrm/perf/lifecycle.html", rows=P.lifecycle_list(user, request.args), f=request.args,
                           due=P.LC_DUE, cases=P.lc_cases(user, open_only=request.args.get("cases") != "all"),
                           decisions=P.LC_DECISIONS, active="hrm_perf", **org)


@bp.route("/perf/lifecycle/<int:emp_id>")
@login_required
def timeline(emp_id):
    emp, events = P.timeline(_u(), emp_id)
    if not emp:
        abort(404)
    return render_template("hrm/perf/timeline.html", emp=emp, events=events, active="hrm_perf")


# ---------------------------------------------------------------------------- PIPs
@bp.route("/perf/pips", methods=["GET", "POST"])
@login_required
def pips():
    user = _u()
    if request.method == "POST":
        ok, val = _done(P.pip_create(request.form, user), "hrm.perf.msg.pip_created")
        return redirect(url_for("hrm_perf.pip", pid=val) if ok else url_for("hrm_perf.pip_new",
                                                                             employee_id=request.form.get("employee_id")))
    conn = get_db()
    try:
        team_ok = P.has_team(conn, user)
    finally:
        conn.close()
    if not (team_ok or P.can(user, PV)):
        abort(403)
    st = request.args.get("status")
    return render_template("hrm/perf/pips.html", rows=P.pips_list(user, request.args), status=st,
                           statuses=P.PIP_STATUSES, active="hrm_perf" if P.can(user, PV) else "hrm_team_appraisals")


@bp.route("/perf/pips/new")
@login_required
def pip_new():
    user = _u()
    conn = get_db()
    try:
        me = P.my_emp(conn, user)
        if P.can(user, PM):
            sql, params = S.dept_scope_sql(user, "e")
            emps = [dict(r) for r in conn.execute(f"SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e "
                                                  f"WHERE {sql} AND {S.ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 AND "
                                                  "e.id!=? ORDER BY e.employee_code LIMIT 3000", params + [me or -1])]
        else:
            emps = [dict(r) for r in conn.execute("SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e "
                                                  f"WHERE e.manager_employee_id=? AND {S.ACTIVE_SQL} AND "
                                                  "COALESCE(e.is_deleted,0)=0 ORDER BY e.employee_code", (me or -1,))]
        if not emps:
            abort(403)
        sel = request.args.get("employee_id", type=int)
        reviews = [dict(r) for r in conn.execute(
            "SELECT r.id, c.name FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id WHERE r.employee_id=? "
            "ORDER BY r.id DESC", (sel or -1,))] if sel else []
    finally:
        conn.close()
    return render_template("hrm/perf/pip_new.html", emps=emps, sel=sel, reviews=reviews,
                           review_id=request.args.get("review_id", type=int), today=S.today().isoformat(),
                           active="hrm_perf" if P.can(user, PV) else "hrm_team_appraisals")


@bp.route("/perf/pips/<int:pid>")
@login_required
def pip(pid):
    user = _u()
    conn = get_db()
    try:
        p = P.get_pip(conn, pid)
        level = P.pip_access(conn, user, p)
    finally:
        conn.close()
    if not p or not level:
        abort(404)
    return render_template("hrm/perf/pip.html", p=p, level=level, today=S.today().isoformat(),
                           active="hrm_me_reviews" if level == "self" else "hrm_perf")


@bp.route("/perf/pips/<int:pid>/<action>", methods=["POST"])
@login_required
def pip_action(pid, action):
    _done(P.pip_action(pid, action, request.form, _u()))
    return redirect(url_for("hrm_perf.pip", pid=pid))


# Lane E: the self-service home (/hr/me, lane A) lists its tiles from this tuple, filtered to routes
# that exist; adding ours here keeps lane A's file untouched.
S.ME_TILES = S.ME_TILES + (("/hr/me/reviews", "hrm.perf.me.t_reviews", "trend"),)

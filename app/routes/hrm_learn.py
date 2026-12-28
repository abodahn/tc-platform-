"""
HR lane E — learning and skills pages under /hr:
  /hr/learning                       learning admin: completion, mandatory open, certificates, requests, classes
  /hr/learning/courses [/<id>]       the ONE course catalogue; a course page assigns it and lists its classes
  /hr/learning/sessions [/<id>]      classes: capacity, invitations, RSVP / waitlist, register, feedback analytics
  /hr/learning/requests [/<id>]      training requests (p7a_training: manager, then the training department)
  /hr/learning/certificates          certificates expiring / expired
  /hr/learning/needs                 training needs from appraisals (and HR / managers) -> enrolments
  /hr/learning/compliance [.csv]     mandatory courses by job / department / everyone, the compliance matrix
  /hr/training?employee_id=          one employee's learning record (HR, the line manager) — the employee file's tab
  /hr/skills                         skills catalogue + levels, assessment, qualified people, expiring certificates
  /hr/skills/employee/<id>           one employee's skills passport
  /hr/me/learning, /hr/me/training, /hr/me/skills    the employee's own pages
"""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db, utcnow
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.hrm.learn import services as L
from app.hrm.learn import skills as SK

bp = Blueprint("hrm_learn", __name__, url_prefix="/hr")
LV, LM, LA = L.LV, L.LM, L.LA


def _u():
    return current_user()


def _done(res, ok_msg="hrm.learn.msg.saved"):
    ok, val = res
    flash(ok_msg if ok else (val if str(val).startswith("hrm.") else "hrm.learn.err.save"), "success" if ok else "error")
    return ok, val


def _people(conn, user):
    sql, params = S.dept_scope_sql(user, "e")
    return [dict(r) for r in conn.execute(f"SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e WHERE "
                                          f"{sql} AND {S.ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 ORDER BY "
                                          "e.employee_code LIMIT 20000", params)]


def _depts(conn):
    return [dict(r) for r in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_departments WHERE "
                                          "COALESCE(active,1)=1 ORDER BY name_en")]


def _safe_next(default):
    n = request.form.get("next") or ""
    return n if n.startswith("/hr/") and "//" not in n and "\\" not in n else default


# ------------------------------------------------------------------------- admin
@bp.route("/learning")
@login_required
@permission_required(LV)
def admin():
    return render_template("hrm/learn/admin.html", d=L.dashboard(_u()), active="hrm_learn")


@bp.route("/learning/courses", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def courses():
    user = _u()
    if request.method == "POST":
        ok, val = _done(L.course_save(request.form, user), "hrm.learn.msg.course_saved")
        if ok:
            return redirect(url_for("hrm_learn.course", cid=val))
    conn = get_db()
    try:
        rows = L.courses(conn, q=request.args.get("q", ""), category=request.args.get("category"))
        skills = SK.skills(conn, active_only=True)
    finally:
        conn.close()
    return render_template("hrm/learn/courses.html", rows=rows, skills=skills, f=request.args, cats=L.CATEGORIES,
                           modes=L.MODES, form=request.form, active="hrm_learn")


@bp.route("/learning/courses/<int:cid>", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def course(cid):
    user = _u()
    if request.method == "POST":
        if request.form.get("part") == "assign":
            ok, val = L.assign(cid, request.form, user)
            flash("hrm.learn.msg.assigned" if ok else val, "success" if ok else "error")
        else:
            _done(L.course_save(request.form, user, cid), "hrm.learn.msg.course_saved")
        return redirect(url_for("hrm_learn.course", cid=cid))
    conn = get_db()
    try:
        c = L.get_course(conn, cid)
        if not c:
            abort(404)
        data = {"c": c, "enr": L.course_enrolments(conn, cid, user), "sess": L.sessions(conn, course_id=cid),
                "skills": SK.skills(conn, active_only=True), "people": _people(conn, user), "depts": _depts(conn),
                "reqs": [q for q in L.requirements(conn) if q["course_id"] == cid]}
    finally:
        conn.close()
    return render_template("hrm/learn/course.html", cats=L.CATEGORIES, modes=L.MODES, active="hrm_learn", **data)


@bp.route("/learning/enrolments/<int:eid>/<action>", methods=["POST"])
@login_required
def enrolment(eid, action):
    _done(L.enrol_action(eid, action, request.form, _u()),
          "hrm.learn.msg.completed" if action == "complete" else "hrm.learn.msg.saved")
    return redirect(_safe_next(url_for("hrm_learn.my_learning")))


# ----------------------------------------------------------------------- sessions
@bp.route("/learning/sessions", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def sessions():
    user = _u()
    if request.method == "POST":
        ok, val = _done(L.session_save(request.form, user), "hrm.learn.msg.session_saved")
        if ok:
            return redirect(url_for("hrm_learn.session", sid=val))
    conn = get_db()
    try:
        rows = L.sessions(conn, upcoming_only=request.args.get("upcoming") == "1")
        crs = L.courses(conn, active_only=True)
    finally:
        conn.close()
    return render_template("hrm/learn/sessions.html", rows=rows, courses=crs, f=request.args,
                           course_id=request.args.get("course_id", type=int), active="hrm_learn")


@bp.route("/learning/sessions/<int:sid>", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def session(sid):
    user = _u()
    if request.method == "POST":
        part = request.form.get("part")
        if part == "invite":
            ok, val = L.invite(sid, request.form, user)
            flash("hrm.learn.msg.invited" if ok else val, "success" if ok else "error")
        elif part == "mark":
            _done(L.mark(sid, request.form, user))
        elif part == "close":
            _done(L.close_register(sid, user), "hrm.learn.msg.register_closed")
        elif part == "cancel":
            _done(L.session_cancel(sid, user))
        else:
            _done(L.session_save(request.form, user, sid), "hrm.learn.msg.session_saved")
        return redirect(url_for("hrm_learn.session", sid=sid))
    conn = get_db()
    try:
        s = L.get_session(conn, sid, user)
        if not s:
            abort(404)
        people, depts = _people(conn, user), _depts(conn)
    finally:
        conn.close()
    return render_template("hrm/learn/session.html", s=s, people=people, depts=depts, active="hrm_learn",
                           begun=s["starts_at"] <= utcnow())


@bp.route("/learning/invites/<int:iid>/<action>", methods=["POST"])
@login_required
def invite_action(iid, action):
    user = _u()
    if action == "respond":
        _done(L.respond(iid, request.form.get("answer"), user), "hrm.learn.msg.responded")
    elif action == "feedback":
        _done(L.feedback(iid, request.form, user), "hrm.learn.msg.thanks")
    else:
        abort(404)
    return redirect(url_for("hrm_learn.my_learning"))


# ----------------------------------------------------------------------- requests
@bp.route("/learning/requests")
@login_required
@permission_required(LV)
def requests_list():
    st = request.args.get("status")
    return render_template("hrm/learn/requests.html", rows=L.requests_list(_u(), request.args), status=st,
                           statuses=L.REQ_STATUSES, active="hrm_learn")


@bp.route("/learning/requests/<int:rid>", methods=["GET", "POST"])
@login_required
def request_detail(rid):
    user = _u()
    conn = get_db()
    try:
        r = L.get_request(conn, rid)
        level = r and L.access(conn, user, r["employee_id"])
    finally:
        conn.close()
    if not r or not level:
        abort(404)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "cancel":
            _done(L.request_cancel(rid, user), "hrm.learn.msg.cancelled")
        elif action == "complete":
            _done(L.request_complete(rid, user), "hrm.learn.msg.completed")
        elif action in ("approve", "reject"):
            t = next((t for t in wf.pending_for(user) if t["instance_id"] == r["wf_instance_id"]), None)
            if not t:
                flash("hrm.learn.err.not_your_step", "error")
            else:
                res = wf.act(t["id"], user, action, request.form.get("reason"))
                flash(("hrm.learn.msg.decided" if res["ok"] else res["error"] if res["error"].startswith("hrm.")
                       else "hrm.learn.err.wf_" + res["error"]),
                      "success" if res["ok"] else "error")
        return redirect(url_for("hrm_learn.request_detail", rid=rid))
    mine = [t for t in wf.pending_for(user) if t["instance_id"] == r["wf_instance_id"]] if r["wf_instance_id"] else []
    hist = wf.history(r["wf_instance_id"]) if r["wf_instance_id"] else []
    st = wf.state(r["wf_instance_id"]) if r["wf_instance_id"] else None
    return render_template("hrm/learn/request.html", r=r, level=level, mine=mine, hist=hist, st=st,
                           active="hrm_me_training" if level == "self" else "hrm_learn")


@bp.route("/learning/certificates")
@login_required
@permission_required(LV)
def certificates():
    user = _u()
    conn = get_db()
    try:
        skill_certs = SK.cert_expiring(conn, user)
    finally:
        conn.close()
    return render_template("hrm/learn/certificates.html", rows=L.certificates(user, request.args),
                           skill_certs=skill_certs, f=request.args, within=L.ADMIN_EXPIRY_DAYS, active="hrm_learn")


@bp.route("/learning/needs", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def needs():
    user = _u()
    if request.method == "POST":
        if request.form.get("action") == "add":
            _done(L.need_add(request.form, user))
        else:
            _done(L.need_action(request.form.get("id", type=int), request.form.get("action"), request.form, user))
        return redirect(url_for("hrm_learn.needs", status=request.args.get("status")))
    conn = get_db()
    try:
        crs, people = L.courses(conn, active_only=True), _people(conn, user)
    finally:
        conn.close()
    return render_template("hrm/learn/needs.html", rows=L.needs_list(user, request.args), courses=crs, people=people,
                           status=request.args.get("status") or "open", statuses=L.NEED_STATUSES, active="hrm_learn")


@bp.route("/learning/compliance", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def compliance():
    user = _u()
    if request.method == "POST":
        if request.form.get("action") == "assign_missing":
            ok, val = L.assign_missing(user, request.form.get("course_id", type=int))
            flash("hrm.learn.msg.assigned" if ok else val, "success" if ok else "error")
        else:
            _done(L.requirement_save(request.form, user))
        return redirect(url_for("hrm_learn.compliance"))
    conn = get_db()
    try:
        crs = L.courses(conn, active_only=True)
        jobs = [dict(r) for r in conn.execute("SELECT id, name_en FROM hrm_jobs WHERE COALESCE(active,1)=1 ORDER BY name_en")]
        depts = _depts(conn)
    finally:
        conn.close()
    return render_template("hrm/learn/compliance.html", d=L.compliance(user, request.args), courses=crs, jobs=jobs,
                           depts=depts, f=request.args, active="hrm_learn")


@bp.route("/learning/compliance.csv")
@login_required
@permission_required(LV)
def compliance_csv():
    user = _u()
    if not L.can(user, "hrm_data_export"):
        abort(403)
    return Response(L.compliance_csv(user, request.args), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=training_compliance.csv"})


@bp.route("/training")
@login_required
def employee_record():
    """One employee's learning record (HR in scope, or the line manager)."""
    user = _u()
    emp_id = request.args.get("employee_id", type=int)
    conn = get_db()
    try:
        level = emp_id and L.access(conn, user, emp_id)
        if level == "self":
            return redirect(url_for("hrm_learn.my_learning"))
        if not level:
            if L.can(user, LV):
                return redirect(url_for("hrm_learn.admin"))
            abort(404)
        emp = L._emp(conn, emp_id)
        data = L.employee_learning(conn, emp_id, L._lang(user))
        crs = L.courses(conn, active_only=True)
    finally:
        conn.close()
    return render_template("hrm/learn/record.html", emp=emp, d=data, level=level, courses=crs, active="hrm_learn")


# ---------------------------------------------------------------------- self-service
def _me_or_unlinked(conn, user):
    return L.my_emp(conn, user)


@bp.route("/me/learning")
@login_required
def my_learning():
    user = _u()
    conn = get_db()
    try:
        me = _me_or_unlinked(conn, user)
        if not me:
            return render_template("hrm/core/not_linked.html", active="hrm_me_learning")
        data = L.employee_learning(conn, me, L._lang(user))
    finally:
        conn.close()
    return render_template("hrm/learn/my_learning.html", d=data, active="hrm_me_learning")


@bp.route("/me/training", methods=["GET", "POST"])
@login_required
def my_training():
    user = _u()
    if request.method == "POST":
        ok, val = _done(L.request_create(request.form, user), "hrm.learn.msg.requested")
        return redirect(url_for("hrm_learn.request_detail", rid=val) if ok else url_for("hrm_learn.my_training"))
    conn = get_db()
    try:
        me = _me_or_unlinked(conn, user)
        if not me:
            return render_template("hrm/core/not_linked.html", active="hrm_me_training")
        crs = L.courses(conn, active_only=True, q=request.args.get("q", ""), category=request.args.get("category"))
        reqs = L.requests_of(conn, me)
        team = [dict(r) for r in conn.execute("SELECT id, employee_code, employee_name FROM prob_employees WHERE "
                                              "manager_employee_id=? AND COALESCE(is_deleted,0)=0 ORDER BY employee_code",
                                              (me,))]
        open_sess = {}
        for s in L.sessions(conn, upcoming_only=True):
            open_sess.setdefault(s["course_id"], []).append(s)
    finally:
        conn.close()
    return render_template("hrm/learn/my_training.html", courses=crs, reqs=reqs, team=team, open_sess=open_sess,
                           f=request.args, pick=request.args.get("course_id", type=int), cats=L.CATEGORIES,
                           active="hrm_me_training")


@bp.route("/me/skills")
@login_required
def my_skills():
    user = _u()
    conn = get_db()
    try:
        me = L.my_emp(conn, user)
        if not me:
            return render_template("hrm/core/not_linked.html", active="hrm_me_skills")
        pp = SK.passport(conn, me, L._lang(user))
    finally:
        conn.close()
    return render_template("hrm/learn/passport.html", pp=pp, emp=None, mine=True, active="hrm_me_skills")


# --------------------------------------------------------------------------- skills
@bp.route("/skills", methods=["GET", "POST"])
@login_required
@permission_required(LV)
def skills():
    user = _u()
    if request.method == "POST":
        part = request.form.get("part")
        if part == "levels":
            _done(SK.levels_save(request.form, user))
        elif part == "assess":
            _done(SK.assess(request.form, user), "hrm.learn.msg.assessed")
        else:
            _done(SK.skill_save(request.form, user, request.form.get("id", type=int)))
        return redirect(url_for("hrm_learn.skills", category=request.args.get("category")))
    conn = get_db()
    try:
        SK.refresh(conn)
        rows = SK.skills(conn, category=request.args.get("category"))
        sid, mn = request.args.get("skill_id", type=int), request.args.get("min_level", type=int) or 2
        data = {"rows": rows, "levels": SK.levels(conn), "people": _people(conn, user),
                "qualified": SK.qualified(conn, user, sid, mn) if sid else None, "sid": sid, "min_level": mn,
                "expiring": SK.cert_expiring(conn, user), "edit": next((r for r in rows if r["id"] == request.args.get(
                    "edit", type=int)), None)}
    finally:
        conn.close()
    return render_template("hrm/learn/skills.html", cats=SK.CATEGORIES, f=request.args, today=L.today().isoformat(),
                           active="hrm_skills", **data)


@bp.route("/skills/employee/<int:emp_id>")
@login_required
def skills_employee(emp_id):
    user = _u()
    conn = get_db()
    try:
        level = L.access(conn, user, emp_id)
        if level == "self":
            return redirect(url_for("hrm_learn.my_skills"))
        if not level:
            abort(404)
        emp = L._emp(conn, emp_id)
        pp = SK.passport(conn, emp_id, L._lang(user))
    finally:
        conn.close()
    return render_template("hrm/learn/passport.html", pp=pp, emp=emp, mine=False, active="hrm_skills")


S.ME_TILES = S.ME_TILES + (("/hr/me/learning", "hrm.learn.me.t_learning", "book"),
                           ("/hr/me/training", "hrm.learn.me.t_training", "report"),
                           ("/hr/me/skills", "hrm.learn.me.t_skills", "trend"))

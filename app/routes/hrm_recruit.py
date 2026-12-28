"""
HR lane D — recruitment pages under /hr/recruit (P1.1-P1.3).

Every route checks permission server-side; every POST carries the platform CSRF
token (app/csrf.py, global). Recruitment roles see all records; a hiring manager
(known from the reporting line, not a role) sees only their own requisitions and
the applicants on them; an interviewer sees only the interviews they sit on.
Amounts are shown only with hrm_pay_amounts_view, ID / birth date only with
hrm_sensitive_view (the ID itself is never stored: hash + last four).
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm import workflow as wf
from app.hrm.recruit import common as c
from app.hrm.recruit import pipeline as pl
from app.hrm.recruit import services as rs

bp = Blueprint("hrm_recruit", __name__, url_prefix="/hr/recruit")
# the line manager's side of recruitment (reporting line, not a role): /hr/team/interviews, /hr/team/requests/new
team_bp = Blueprint("hrm_recruit_team", __name__, url_prefix="/hr/team")
RV, RM, RA = c.RV, c.RM, c.RA


def _u():
    return current_user()


def _done(ok, val, ok_msg="hrm.rec.msg.saved"):
    if ok:
        flash(ok_msg, "success")
    else:
        flash(val if str(val).startswith("hrm.") else "hrm.rec.err." + str(val), "error")


def _back(default):
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/hr/") and not nxt.startswith("//") else default)


def _my_task_ids(user):
    return {t["id"] for t in wf.pending_for(user)}


def _lookups(conn):
    return {
        "depts": [dict(r) for r in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_departments WHERE active=1 "
                                                "ORDER BY name_en")],
        "jobs": [dict(r) for r in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_jobs WHERE active=1 "
                                               "ORDER BY name_en")],
        "grades": [dict(r) for r in conn.execute("SELECT id, name_en FROM hrm_grades WHERE active=1 ORDER BY COALESCE(level, -1), name_en")],
        "locations": [dict(r) for r in conn.execute("SELECT id, name_en FROM hrm_locations WHERE active=1 ORDER BY name_en")],
    }


def _hm_or(perm):
    """Recruitment permission, or a direct manager (self-service hiring manager)."""
    user = _u()
    if c.can(user, perm):
        return user
    conn = get_db()
    try:
        if c.is_line_manager(conn, user):
            return user
    finally:
        conn.close()
    abort(403)


@bp.route("/")
@login_required
def home():
    user = _u()
    if c.can(user, RV):
        return redirect(url_for("hrm_recruit.analytics"))
    _hm_or(RV)
    return redirect(url_for("hrm_recruit.requisitions"))


# ------------------------------------------------------------------ analytics
@bp.route("/analytics")
@login_required
@permission_required(RV)
def analytics():
    conn = get_db()
    try:
        data = pl.analytics(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/analytics.html", d=data, stages=pl.STAGES[:-1], active="hrm_rec")


@bp.route("/settings", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def settings():
    user = _u()
    conn = get_db()
    try:
        if request.method == "POST":
            if request.form.get("confirm") and c.can(user, RA):
                c.set_setting(conn, "rec_min_age_confirmed", "1", user)
            elif c.can(user, RM):
                n = c.int_in(request.form.get("min_age"), 14, 70)
                if n is None:
                    flash("hrm.rec.err.bad_number", "error")
                    return redirect(url_for("hrm_recruit.settings"))
                c.set_setting(conn, "rec_min_age_years", str(n), user)
                c.set_setting(conn, "rec_min_age_confirmed", "0", user)   # a change waits for HR confirmation again
            else:
                abort(403)
            conn.commit()
            c.audit(user, "hrm_rec_settings", request.form.get("min_age") or "confirm")
            flash("hrm.rec.msg.saved", "success")
            return redirect(url_for("hrm_recruit.settings"))
        st = {"min_age": c.setting(conn, "rec_min_age_years", "18"),
              "confirmed": c.setting(conn, "rec_min_age_confirmed") == "1"}
    finally:
        conn.close()
    return render_template("hrm/recruit/settings.html", st=st, active="hrm_rec")


# ------------------------------------------------------------------------ MPP
@bp.route("/mpp", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def mpp():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        ok, val = rs.mpp_save(request.form, user, request.form.get("id", type=int))
        _done(ok, val)
        return redirect(url_for("hrm_recruit.mpp", period=request.form.get("period")))
    period = request.args.get("period") or str(c.today().year)
    conn = get_db()
    try:
        rows = rs.mpp_rows(conn, period)
        lk = _lookups(conn)
    finally:
        conn.close()
    edit = next((r for r in rows if r["id"] == request.args.get("edit", type=int)), None)
    return render_template("hrm/recruit/mpp.html", rows=rows, period=period, edit=edit, active="hrm_rec", **lk)


@bp.route("/mpp/<int:row_id>/approve", methods=["POST"])
@login_required
@permission_required(RA)
def mpp_approve(row_id):
    ok, val = rs.mpp_approve(row_id, _u())
    _done(ok, val, "hrm.rec.msg.approved")
    return redirect(url_for("hrm_recruit.mpp", period=request.form.get("period")))


# ---------------------------------------------------------------- requisitions
@bp.route("/requisitions")
@login_required
def requisitions():
    user = _u()
    conn = get_db()
    try:
        raise_ok = rs.can_raise(conn, user)
        if not (c.can(user, RV) or raise_ok):
            abort(403)
        st = request.args.get("status") if request.args.get("status") in rs.REQ_STATUSES else None
        rows = rs.list_requisitions(conn, user, st, mine=bool(request.args.get("mine")))
    finally:
        conn.close()
    return render_template("hrm/recruit/requisitions.html", rows=rows, status=st, statuses=rs.REQ_STATUSES,
                           can_raise=raise_ok, active="hrm_rec")


@bp.route("/requisitions/new", methods=["GET", "POST"])
@login_required
def requisition_new():
    user = _u()
    conn = get_db()
    try:
        if not rs.can_raise(conn, user):
            abort(403)
        lk = _lookups(conn)
        hms = rs.hiring_managers(conn) if c.can(user, RM) else []
        own = c.is_line_manager(conn, user)
    finally:
        conn.close()
    if request.method == "POST":
        ok, val = rs.create_requisition(request.form, user)
        _done(ok, val, "hrm.rec.msg.submitted")
        if ok:
            return redirect(url_for("hrm_recruit.requisition", rid=val))
    # lane J: GET ?dept_id=&job_id=&headcount= prefills from /hr/positions (vacancy -> requisition);
    # /hr/team/requests/new adds ?replaced_employee_id= (shown only when that person may be named by me)
    form = request.form if request.method == "POST" else request.args
    conn = get_db()
    try:
        replaced = rs.replaceable(conn, _u(), form.get("replaced_employee_id", type=int))
    finally:
        conn.close()
    return render_template("hrm/recruit/requisition_new.html", form=form, replaced=replaced, budget=rs.BUDGET, hms=hms, own=own,
                           priorities=rs.PRIORITIES, etypes=rs.EMPLOYMENT_TYPES, active="hrm_rec", **lk)


@bp.route("/requisitions/<int:rid>")
@login_required
def requisition(rid):
    user = _u()
    conn = get_db()
    try:
        r = rs.get_requisition(conn, rid)
        if not rs.can_see_req(user, r):
            abort(404 if not r else 403)
        vacs = rs.list_vacancies(conn, requisition_id=rid)
        r.update(rs.headcount_ledger(r, vacs))
        events = rs.req_events(conn, rid)
        tasks, inst = c.wf_open_tasks(r["wf_instance_id"])
        mpp_row = conn.execute("SELECT * FROM hrm_mpp WHERE id=?", (r["mpp_id"],)).fetchone() if r["mpp_id"] else None
        lk = _lookups(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/requisition.html", r=r, vacs=vacs, events=events, tasks=tasks,
                           history=c.wf_history(r["wf_instance_id"]), my_ids=_my_task_ids(user),
                           mpp=dict(mpp_row) if mpp_row else None, active="hrm_rec", **lk)


@bp.route("/requisitions/<int:rid>/act", methods=["POST"])
@login_required
def requisition_act(rid):
    ok, val = rs.req_act(rid, request.form.get("task_id", type=int), _u(), request.form.get("decision"),
                         request.form.get("reason"), request.form)
    _done(ok, val, "hrm.rec.msg.done")
    return redirect(url_for("hrm_recruit.requisition", rid=rid))


@bp.route("/requisitions/<int:rid>/state", methods=["POST"])
@login_required
def requisition_state(rid):
    ok, val = rs.req_set_state(rid, _u(), request.form.get("action"), request.form.get("note"))
    _done(ok, val)
    return redirect(url_for("hrm_recruit.requisition", rid=rid))


@bp.route("/requisitions/<int:rid>/headcount", methods=["POST"])
@login_required
@permission_required(RA)
def requisition_headcount(rid):
    ok, val = rs.amend_headcount(rid, _u(), request.form.get("headcount"), request.form.get("reason"))
    _done(ok, val)
    return redirect(url_for("hrm_recruit.requisition", rid=rid))


@bp.route("/requisitions/<int:rid>/vacancy", methods=["POST"])
@login_required
@permission_required(RM)
def requisition_vacancy(rid):
    ok, val = rs.open_vacancy(rid, request.form, _u())
    _done(ok, val, "hrm.rec.msg.vacancy_opened")
    return redirect(url_for("hrm_recruit.vacancy", vid=val) if ok else url_for("hrm_recruit.requisition", rid=rid))


# ------------------------------------------------------------------ vacancies
@bp.route("/vacancies")
@login_required
@permission_required(RV)
def vacancies():
    st = request.args.get("status") if request.args.get("status") in rs.VAC_STATUSES else None
    conn = get_db()
    try:
        rows = rs.list_vacancies(conn, st)
    finally:
        conn.close()
    return render_template("hrm/recruit/vacancies.html", rows=rows, status=st, statuses=rs.VAC_STATUSES,
                           active="hrm_rec")


@bp.route("/vacancies/<int:vid>")
@login_required
def vacancy(vid):
    user = _u()
    conn = get_db()
    try:
        v = rs.get_vacancy(conn, vid)
        if not v or not (c.can(user, RV) or v["requester_user_id"] == user["id"]):
            abort(404 if not v else 403)
        apps = pl.list_applications(conn, user, vacancy_id=vid)
        pubs = rs.vacancy_pubs(conn, vid)
        tasks, _ = c.wf_open_tasks(v["wf_instance_id"])
        cands = rs.list_candidates(conn, status="active") if c.can(user, RM) else []
    finally:
        conn.close()
    return render_template("hrm/recruit/vacancy.html", v=v, apps=apps, pubs=pubs, tasks=tasks,
                           history=c.wf_history(v["wf_instance_id"]), my_ids=_my_task_ids(user),
                           channels=rs.CHANNELS, cands=cands, active="hrm_rec")


@bp.route("/vacancies/<int:vid>/publish", methods=["POST"])
@login_required
@permission_required(RM)
def vacancy_publish(vid):
    ok, val = rs.vacancy_publish(vid, _u(), request.form.get("channel"))
    _done(ok, val)
    return redirect(url_for("hrm_recruit.vacancy", vid=vid))


@bp.route("/vacancies/<int:vid>/state", methods=["POST"])
@login_required
@permission_required(RM)
def vacancy_state(vid):
    ok, val = rs.vacancy_set_state(vid, _u(), request.form.get("action"))
    _done(ok, val)
    return redirect(url_for("hrm_recruit.vacancy", vid=vid))


@bp.route("/vacancies/<int:vid>/act", methods=["POST"])
@login_required
def vacancy_act(vid):
    ok, val = rs.vacancy_act(vid, request.form.get("task_id", type=int), _u(), request.form.get("decision"),
                             request.form.get("reason"), request.form)
    _done(ok, val, "hrm.rec.msg.done")
    return redirect(url_for("hrm_recruit.vacancy", vid=vid))


@bp.route("/vacancies/<int:vid>/apply", methods=["POST"])
@login_required
@permission_required(RM)
def vacancy_apply(vid):
    ok, val = pl.create_application(request.form.get("candidate_id", type=int), vid, _u(),
                                    source=request.form.get("source"))
    _done(ok, val, "hrm.rec.msg.applied")
    return redirect(url_for("hrm_recruit.application", aid=val) if ok else url_for("hrm_recruit.vacancy", vid=vid))


# ------------------------------------------------------------ agencies, referrals
@bp.route("/agencies", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def agencies():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        _done(*rs.agency_save(request.form, user))
        return redirect(url_for("hrm_recruit.agencies"))
    conn = get_db()
    try:
        data = {"rows": rs.agencies(conn), "subs": rs.agency_subs(conn),
                "vacs": rs.list_vacancies(conn), "cands": rs.list_candidates(conn, status="active")}
    finally:
        conn.close()
    return render_template("hrm/recruit/agencies.html", active="hrm_rec", **data)


@bp.route("/agencies/<int:aid>/submit", methods=["POST"])
@login_required
@permission_required(RM)
def agency_submit(aid):
    ok, val, dups = rs.agency_submit(aid, request.form, _u())
    _done(ok, val, "hrm.rec.msg.saved")
    return redirect(url_for("hrm_recruit.candidate", cid=val) if ok else url_for("hrm_recruit.agencies"))


@bp.route("/referrals", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def referrals():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        fid = request.form.get("id", type=int)
        if fid:
            _done(*rs.referral_status(fid, user, request.form.get("status"), request.form.get("payment_status")))
        else:
            _done(*rs.referral_save(request.form, user))
        return redirect(url_for("hrm_recruit.referrals"))
    conn = get_db()
    try:
        data = {"rows": rs.referrals(conn), "vacs": rs.list_vacancies(conn),
                "cands": rs.list_candidates(conn, status="active"),
                "emps": [dict(r) for r in conn.execute(
                    "SELECT id, employee_code, employee_name FROM prob_employees WHERE COALESCE(is_deleted,0)=0 "
                    "AND COALESCE(active,1)=1 ORDER BY employee_name LIMIT 20000")]}
    finally:
        conn.close()
    return render_template("hrm/recruit/referrals.html", statuses=rs.REFERRAL_STATUSES, pays=rs.PAYMENT_STATUSES,
                           active="hrm_rec", **data)


# ------------------------------------------------------------------ candidates
@bp.route("/candidates", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def candidates():
    user = _u()
    dups, form = [], {}
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        ok, val, dups = rs.create_candidate(request.form, user)
        if ok:
            flash("hrm.rec.msg.saved", "success")
            return redirect(url_for("hrm_recruit.candidate", cid=val))
        flash("hrm.rec.err." + val, "error")
        form = request.form
    conn = get_db()
    try:
        rows = rs.list_candidates(conn, request.args.get("q"), request.args.get("status"), request.args.get("source"))
    finally:
        conn.close()
    return render_template("hrm/recruit/candidates.html", rows=rows, dups=dups, form=form,
                           statuses=rs.CAND_STATUSES, q=request.args.get("q") or "", active="hrm_rec")


@bp.route("/candidates/<int:cid>", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def candidate(cid):
    user = _u()
    _j_not_own_file(cid, user)                   # lane J: nobody opens or edits their own candidate file
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        _done(*rs.update_candidate(cid, request.form, user))
        return redirect(url_for("hrm_recruit.candidate", cid=cid))
    conn = get_db()
    try:
        k = rs.get_candidate(conn, cid)
        if not k:
            abort(404)
        from app.hrm.recruit.extras_j import rehire_flag             # lane J: the exit's rehire flag
        data = {"rehire": rehire_flag(conn, k) if c.can(user, "hrm_sensitive_view") else None,
                "k": k, "x": rs.candidate_extras(conn, cid), "el": rs.eligibility(conn, k),
                "pools": rs.pools(conn), "comps": rs.competencies(conn, True),
                "vacs": [v for v in rs.list_vacancies(conn) if v["status"] in rs.VAC_LIVE]}
    finally:
        conn.close()
    return render_template("hrm/recruit/candidate.html", doc_types=rs.DOC_TYPES, active="hrm_rec", **data)


def _j_not_own_file(cid, user):
    """lane J: an internal applicant holding a recruitment role never sees their own file (404)."""
    from app.hrm.recruit.extras_j import is_own_file
    conn = get_db()
    try:
        if is_own_file(conn, user, rs.get_candidate(conn, cid)):
            abort(404)
    finally:
        conn.close()


@bp.route("/candidates/<int:cid>/<what>", methods=["POST"])
@login_required
@permission_required(RM)
def candidate_post(cid, what):
    user, f = _u(), request.form
    _j_not_own_file(cid, user)
    if what == "status":
        _done(*rs.candidate_set_status(cid, user, f.get("status"), f.get("reason")))
    elif what == "doc":
        _done(*rs.add_doc(cid, f, user))
    elif what == "skill":
        _done(*rs.add_skill(cid, f, user))
    elif what == "pool":
        _done(*rs.pool_add(f.get("pool_id", type=int), cid, user, f.get("consent_expiry")))
    elif what == "apply":
        ok, val = pl.create_application(cid, f.get("vacancy_id", type=int), user, source=f.get("source"))
        _done(ok, val, "hrm.rec.msg.applied")
        if ok:
            return redirect(url_for("hrm_recruit.application", aid=val))
    else:
        abort(404)
    return redirect(url_for("hrm_recruit.candidate", cid=cid))


@bp.route("/pools", methods=["GET", "POST"])            # older links
@bp.route("/talent-pools", methods=["GET", "POST"])     # HR product /talent-pools (canonical: registered first)
@login_required
@permission_required(RV)
def pools():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        _done(*rs.pool_save(request.form, user))
        return redirect(url_for("hrm_recruit.pools"))
    q, tag = (request.args.get("q") or "").strip()[:80], (request.args.get("tag") or "").strip()[:30]
    conn = get_db()
    try:
        rows = rs.pools(conn)
        pid = request.args.get("pool", type=int)
        members = rs.pool_members(conn, pid, q or None, tag or None) if (pid or q or tag) else []
        cands = rs.list_candidates(conn) if pid and c.can(user, RM) else []
        vacs = [v for v in rs.list_vacancies(conn) if v["status"] in rs.VAC_LIVE] if c.can(user, RM) else []
        tags = rs.pool_tags(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/pools.html", rows=rows, pid=pid, members=members, cands=cands, vacs=vacs,
                           tags=tags, q=q, tag=tag, active="hrm_rec_pools")


@bp.route("/pools/<int:pid>/<what>", methods=["POST"])
@login_required
@permission_required(RM)
def pool_post(pid, what):
    user, f = _u(), request.form
    if what == "add":
        _done(*rs.pool_add(pid, f.get("candidate_id", type=int), user, f.get("consent_expiry"), f.get("tags")))
    elif what == "remove":
        _done(*rs.pool_remove(pid, f.get("member_id", type=int), user))
    elif what == "tags":
        _done(*rs.pool_set_tags(pid, f.get("member_id", type=int), f.get("tags"), user))
    elif what == "reengage":
        ok, val = rs.pool_reengage(pid, f.get("member_id", type=int), f.get("vacancy_id", type=int), user)
        _done(ok, val, "hrm.rec.pool.reengaged")
        if ok:
            return redirect(url_for("hrm_recruit.application", aid=val))
    else:
        abort(404)
    return _back(url_for("hrm_recruit.pools", pool=pid))


# ------------------------------------------------------------- board, applications
@bp.route("/board")
@login_required
def board():
    user = _hm_or(RV)
    vid = request.args.get("vacancy", type=int)
    conn = get_db()
    try:
        cols = pl.board(conn, user, vid)
        vacs = rs.list_vacancies(conn) if c.can(user, RV) else []
    finally:
        conn.close()
    return render_template("hrm/recruit/board.html", cols=cols, vacs=vacs, vid=vid, active="hrm_rec")


@bp.route("/applications")
@login_required
def applications():
    user = _hm_or(RV)
    conn = get_db()
    try:
        rows = pl.list_applications(conn, user, request.args.get("vacancy", type=int), request.args.get("stage"),
                                    request.args.get("status"), mine=bool(request.args.get("mine")))
    finally:
        conn.close()
    return render_template("hrm/recruit/applications.html", rows=rows, stages=pl.STAGES + pl.OUTCOMES,
                           stage=request.args.get("stage"), active="hrm_rec")


@bp.route("/applications/<int:aid>")
@login_required
def application(aid):
    user = _u()
    conn = get_db()
    try:
        a = pl.get_application(conn, aid)
        if not pl.can_see_app(conn, user, a):
            abort(404 if not a else 403)
        k = rs.get_candidate(conn, a["candidate_id"])
        ivs = [dict(r) for r in conn.execute("SELECT * FROM hrm_interviews WHERE application_id=? ORDER BY scheduled_at",
                                             (aid,))]
        offers = [dict(r) for r in conn.execute("SELECT * FROM hrm_offers WHERE application_id=? ORDER BY id DESC", (aid,))]
        data = {"a": a, "k": k, "el": rs.eligibility(conn, k), "ivs": ivs, "offers": offers,
                "timeline": pl.app_timeline(conn, aid), "screening": pl.screening(conn, aid),
                "pools": rs.pools(conn), "users": c.active_users(conn) if c.can(user, RM) else [],
                "prof": xj.profile(conn, a["candidate_id"], user)}
        tasks, _ = c.wf_open_tasks(a["wf_instance_id"])
    finally:
        conn.close()
    return render_template("hrm/recruit/application.html", tasks=tasks, history=c.wf_history(a["wf_instance_id"]),
                           my_ids=_my_task_ids(user), stages=pl.STAGES, iv_stages=pl.INTERVIEW_STAGES,
                           modes=pl.MODES, active="hrm_rec", **data)


@bp.route("/applications/<int:aid>/<what>", methods=["POST"])
@login_required
def application_post(aid, what):
    user, f = _u(), request.form
    conn = get_db()
    try:
        a = pl.get_application(conn, aid)
        if not pl.can_see_app(conn, user, a):
            abort(404 if not a else 403)
    finally:
        conn.close()
    if what == "act":
        ok, val = pl.app_act(aid, f.get("task_id", type=int), user, f.get("decision"), f.get("reason"), f)
        _done(ok, val, "hrm.rec.msg.done")
        return _back(url_for("hrm_recruit.application", aid=aid))   # /hr/team/interviews decides here too
    elif what == "schedule":
        ok, val = pl.schedule(aid, f, user)
        _done(ok, val, "hrm.rec.msg.scheduled")
        if ok:
            return redirect(url_for("hrm_recruit.interview", iid=val))
    elif not c.can(user, RM):
        abort(403)
    elif what == "withdraw":
        _done(*pl.withdraw(aid, user, f.get("reason")))
    elif what == "shortlist":
        _done(*pl.shortlist(aid, user, f.get("on") == "1"))
        return _back(url_for("hrm_recruit.application", aid=aid))
    elif what == "screening":
        _done(*pl.screening_add(aid, f, user))
    else:
        abort(404)
    return redirect(url_for("hrm_recruit.application", aid=aid))


# ------------------------------------------------------------------ interviews
@bp.route("/interviews")
@login_required
def interviews():
    user = _u()
    conn = get_db()
    try:
        rows = pl.list_interviews(conn, user, request.args.get("status"), mine=bool(request.args.get("mine")))
    finally:
        conn.close()
    return render_template("hrm/recruit/interviews.html", rows=rows, mine=bool(request.args.get("mine"))
                           or not c.can(user, RV), active="hrm_rec")


@bp.route("/interviews/schedule")
@login_required
@permission_required(RM)
def interview_schedule():
    conn = get_db()
    try:
        apps = pl.list_applications(conn, _u(), status="active")
        users = c.active_users(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/interview_schedule.html", apps=apps, users=users,
                           sel=request.args.get("application", type=int), iv_stages=pl.INTERVIEW_STAGES,
                           modes=pl.MODES, active="hrm_rec")


@bp.route("/interviews/schedule", methods=["POST"])
@login_required
@permission_required(RM)
def interview_schedule_post():
    ok, val = pl.schedule(request.form.get("application_id", type=int), request.form, _u())
    _done(ok, val, "hrm.rec.msg.scheduled")
    return redirect(url_for("hrm_recruit.interview", iid=val) if ok else url_for("hrm_recruit.interview_schedule"))


@bp.route("/interviews/<int:iid>")
@login_required
def interview(iid):
    user = _u()
    conn = get_db()
    try:
        iv = pl.get_interview(conn, iid)
        if not iv or not (c.can(user, RV) or pl.is_panelist(iv, user)):
            abort(404 if not iv else 403)
        qs = rs.questions(conn)
        users = c.active_users(conn) if c.can(user, RM) else []
        prof = xj.profile(conn, iv["candidate_id"], user)
    finally:
        conn.close()
    return render_template("hrm/recruit/interview.html", iv=iv, prof=prof, qs=[q for q in qs if q["active"]], users=users,
                           panelist=pl.is_panelist(iv, user), active="hrm_rec")


@bp.route("/interviews/<int:iid>/<what>", methods=["POST"])
@login_required
def interview_post(iid, what):
    user, f = _u(), request.form
    if what == "evaluate":
        _done(*pl.evaluate(iid, f, user))
    elif what == "state":
        _done(*pl.iv_set_state(iid, user, f.get("action"), f.get("reason")))
    elif not c.can(user, RM):
        abort(403)
    elif what == "panel":
        _done(*pl.panel_add(iid, f, user))
    elif what == "unpanel":
        _done(*pl.panel_remove(iid, f.get("panel_id", type=int), user))
    elif what == "reschedule":
        _done(*pl.reschedule(iid, f, user))
    else:
        abort(404)
    return redirect(url_for("hrm_recruit.interview", iid=iid))


@bp.route("/questions", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def questions():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        qid = request.form.get("toggle", type=int)
        _done(*(rs.question_toggle(qid, user) if qid else rs.question_save(request.form, user)))
        return redirect(url_for("hrm_recruit.questions"))
    conn = get_db()
    try:
        rows = rs.questions(conn, request.args.get("competency", type=int), request.args.get("category"))
        comps = rs.competencies(conn, True)
    finally:
        conn.close()
    return render_template("hrm/recruit/questions.html", rows=rows, comps=comps, active="hrm_rec")


# ---------------------------------------------------------------------- offers
@bp.route("/offers")
@login_required
@permission_required(RV)
def offers():
    st = request.args.get("status")
    conn = get_db()
    try:
        rows = pl.list_offers(conn, st)
    finally:
        conn.close()
    return render_template("hrm/recruit/offers.html", rows=rows, status=st,
                           statuses=("draft", "hr_review", "approved", "sent", "accepted", "rejected", "withdrawn",
                                     "expired"), active="hrm_rec")


@bp.route("/offers/new", methods=["GET", "POST"])
@login_required
@permission_required(RM)
def offer_new():
    user = _u()
    aid = request.values.get("application_id", type=int)
    if request.method == "POST":
        ok, val = pl.create_offer(aid, request.form, user)
        _done(ok, val)
        if ok:
            return redirect(url_for("hrm_recruit.offer", oid=val))
    conn = get_db()
    try:
        apps = [a for a in pl.list_applications(conn, user, status="active") if a["stage"] == "job_offer"]
        lk = _lookups(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/offer_new.html", apps=apps, sel=aid, form=request.form,
                           etypes=rs.EMPLOYMENT_TYPES, active="hrm_rec", **lk)


@bp.route("/offers/<int:oid>")
@login_required
@permission_required(RV)
def offer(oid):
    conn = get_db()
    try:
        o = pl.get_offer(conn, oid)
        if not o:
            abort(404)
        lk = _lookups(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/offer.html", o=o, etypes=rs.EMPLOYMENT_TYPES,
                           check_statuses=pl.CHECK_STATUSES, ref_statuses=pl.REF_STATUSES, active="hrm_rec", **lk)


@bp.route("/offers/<int:oid>/<what>", methods=["POST"])
@login_required
@permission_required(RV)
def offer_post(oid, what):
    user, f = _u(), request.form
    acts = {
        "update": lambda: pl.update_offer(oid, f, user),
        "submit": lambda: pl.submit_offer(oid, user),
        "approve": lambda: pl.approve_offer(oid, f, user),
        "return": lambda: pl.return_offer(oid, user, f.get("reason")),
        "send": lambda: pl.send_offer(oid, f, user),
        "accept": lambda: pl.respond_offer(oid, "accepted", f, user),
        "reject": lambda: pl.respond_offer(oid, "rejected", f, user),
        "withdraw": lambda: pl.withdraw_offer(oid, f, user, "withdrawn"),
        "expire": lambda: pl.withdraw_offer(oid, f, user, "expired"),
        "no_show": lambda: pl.did_not_join(oid, user, f.get("reason")),
        "override": lambda: pl.approve_override(oid, f, user),
        "check": lambda: (pl.check_update(oid, f.get("check_id", type=int), f, user) if f.get("check_id")
                          else pl.check_add(oid, f, user)),
        "ref": lambda: (pl.ref_update(oid, f.get("ref_id", type=int), f, user) if f.get("ref_id")
                        else pl.ref_add(oid, f, user)),
    }
    if what not in acts:
        abort(404)
    if what in ("check", "ref", "update") and not c.can(user, RM):
        abort(403)
    _done(*acts[what]())
    return redirect(url_for("hrm_recruit.offer", oid=oid))


# ------------------------------------------------------- jobs / JD / competencies
@bp.route("/jobs", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def jobs():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        ok, val = rs.job_create(request.form, user)
        _done(ok, val)
        return redirect(url_for("hrm_recruit.job", jid=val) if ok else url_for("hrm_recruit.jobs"))
    conn = get_db()
    try:
        rows = rs.jobs(conn)
        lk = _lookups(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/jobs.html", rows=rows, active="hrm_rec", **lk)


@bp.route("/jobs/<int:jid>")
@login_required
@permission_required(RV)
def job(jid):
    conn = get_db()
    try:
        j = rs.job_detail(conn, jid)
        if not j:
            abort(404)
        comps = rs.competencies(conn, True)
    finally:
        conn.close()
    return render_template("hrm/recruit/job.html", j=j, comps=comps, reqs=rs.JD_REQUIREMENTS,
                           fields=rs.JD_FIELDS, active="hrm_rec")


@bp.route("/jobs/<int:jid>/version", methods=["POST"])
@login_required
@permission_required(RM)
def job_version(jid):
    _done(*rs.jd_new_version(jid, _u()))
    return redirect(url_for("hrm_recruit.job", jid=jid))


@bp.route("/jd/<int:jd_id>/<what>", methods=["POST"])
@login_required
@permission_required(RM)
def jd_post(jd_id, what):
    user = _u()
    if what == "save":
        ok, val, jid = rs.jd_save(jd_id, request.form, user)
    elif what == "activate":
        ok, val, jid = rs.jd_activate(jd_id, user)
    elif what == "skill":
        ok, val, jid = rs.jd_add_skill(jd_id, request.form, user)
    elif what == "unskill":
        ok, val, jid = rs.jd_remove_skill(request.form.get("skill_id", type=int), user)
    else:
        abort(404)
    _done(ok, val)
    return redirect(url_for("hrm_recruit.job", jid=jid) if jid else url_for("hrm_recruit.jobs"))


@bp.route("/competencies", methods=["GET", "POST"])
@login_required
@permission_required(RV)
def competencies():
    user = _u()
    if request.method == "POST":
        if not c.can(user, RM):
            abort(403)
        _done(*rs.competency_save(request.form, user, request.form.get("id", type=int)))
        return redirect(url_for("hrm_recruit.competencies"))
    conn = get_db()
    try:
        rows = rs.competencies(conn)
    finally:
        conn.close()
    edit = next((r for r in rows if r["id"] == request.args.get("edit", type=int)), None)
    return render_template("hrm/recruit/competencies.html", rows=rows, edit=edit, cats=rs.COMP_CATEGORIES,
                           active="hrm_rec")


# =============================================================================================
# HR lane J — batch candidate import (staged + preview), candidate files, Arabic offer letter
# =============================================================================================
import io as _io                                   # noqa: E402

from flask import send_file                        # noqa: E402

from app.hrm.recruit import extras_j as xj         # noqa: E402


@bp.route("/candidates/import", methods=["GET", "POST"])
@login_required
@permission_required(RM)
def candidate_import():
    if request.method == "POST":
        ok, val = xj.stage_import(request.files.get("file"), _u())
        if ok:
            return redirect(url_for("hrm_recruit.candidate_import_view", imp_id=val))
        _done(ok, val)
        return redirect(url_for("hrm_recruit.candidate_import"))
    conn = get_db()
    try:
        recent = xj.recent_imports(conn)
    finally:
        conn.close()
    return render_template("hrm/recruit/import.html", imp=None, recent=recent, fields=xj.IMPORT_FIELDS,
                           max_rows=xj.IMPORT_MAX_ROWS, active="hrm_rec")


@bp.route("/candidates/import/<int:imp_id>")
@login_required
@permission_required(RM)
def candidate_import_view(imp_id):
    conn = get_db()
    try:
        imp = xj.get_import(conn, imp_id)
    finally:
        conn.close()
    if not imp:
        abort(404)
    return render_template("hrm/recruit/import.html", imp=imp, recent=[], fields=xj.IMPORT_FIELDS,
                           max_rows=xj.IMPORT_MAX_ROWS, active="hrm_rec")


@bp.route("/candidates/import/<int:imp_id>/apply", methods=["POST"])
@login_required
@permission_required(RM)
def candidate_import_apply(imp_id):
    _done(*xj.apply_import(imp_id, _u()), ok_msg="hrm.rec.imp.msg_applied")
    return redirect(url_for("hrm_recruit.candidate_import_view", imp_id=imp_id))


@bp.route("/candidates/<int:cid>/files", methods=["POST"])
@login_required
@permission_required(RM)
def candidate_file_upload(cid):
    _done(*xj.upload_doc(cid, request.form, request.files.get("file"), _u()))
    return redirect(url_for("hrm_recruit.candidate", cid=cid))


@bp.route("/candidates/<int:cid>/files/<int:did>")
@login_required          # doc_file: recruitment, or the hiring manager / panel for the CV and certificates
def candidate_file(cid, did):
    got = xj.doc_file(cid, did, _u())
    if not got:
        abort(404)
    name, mime, raw = got
    resp = send_file(_io.BytesIO(raw), mimetype=mime, as_attachment=True, download_name=name)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/offers/<int:oid>/letter.pdf")
@login_required
@permission_required(RV)
def offer_letter(oid):
    pdf, err = xj.offer_letter(oid, _u())
    if err:
        abort(404 if err in ("not_found", "bad_state") else 403)
    resp = send_file(_io.BytesIO(pdf), mimetype="application/pdf", as_attachment=True,
                     download_name=f"offer-{oid}.pdf")
    resp.headers["Cache-Control"] = "private, no-store"
    return resp
# ---- end lane J ----


# ------------------------------------------------------- line manager: /hr/team/*
def _team_user():
    """A reporting-line manager (or recruitment): anyone else is 403."""
    user = _u()
    conn = get_db()
    try:
        ok = c.can(user, RV) or c.is_line_manager(conn, user)
    finally:
        conn.close()
    if not ok:
        abort(403)
    return user


@team_bp.route("/interviews")
@login_required
def team_interviews():
    """HR product /my-interviews: my technical interviews, my evaluation, and my P1.3 decision."""
    user = _team_user()
    conn = get_db()
    try:
        rows = pl.team_interviews(conn, user)
    finally:
        conn.close()
    return render_template("hrm/recruit/team_interviews.html", rows=rows, vac_tasks=pl.team_sourcing_tasks(user),
                           active="hrm_team_iv")


@team_bp.route("/requests/new")
@login_required
def team_request_new():
    """One door for a line manager: a hiring requisition or a job change, handed over to the existing
    forms with the team member preselected (GET only; the target form checks and saves)."""
    from app.hrm.core import services as S
    user = _team_user()
    team = [e for e in S.team(user, user.get("lang_pref") or "en") if e["status"] == "active"]
    kind, emp_id = request.args.get("kind"), request.args.get("employee_id", type=int)
    emp = next((e for e in team if e["id"] == emp_id), None)
    if emp_id and not emp:
        abort(403)                       # never a person outside my team (no IDOR through the hand-over)
    if kind == "change":
        if not emp:
            flash("hrm.rec.team.pick_member", "error")
        else:
            return redirect(url_for("hrm_changes.change_new", employee_id=emp["id"]))
    elif kind == "hire":
        args = {"replaced_employee_id": emp["id"], "is_replacement": "1", "dept_id": emp.get("dept_id") or "",
                "job_id": emp.get("job_id") or ""} if emp else {}
        return redirect(url_for("hrm_recruit.requisition_new", **{k: v for k, v in args.items() if v != ""}))
    return render_template("hrm/recruit/team_request.html", team=team, kind=kind, emp_id=emp_id, active="hrm_team_req")

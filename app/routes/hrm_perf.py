"""
HR lane E — performance pages under /hr:
  /hr/perf                          overview: open cycles, reviews by status, overdue, PIPs (hrm_perf_view)
  /hr/perf/cycles  [/<id>]          appraisal cycles: create, period, rating scale, template, population, launch, close
  /hr/perf/templates [/<id>]        what a review rates: criteria (competency library) and weights, goals weight %
  /hr/perf/appraisals [/<id>]       every review in scope (HR; confirm or sign a whole list) / one review (HR, the line manager)
  /hr/perf/appraisals/<id>/sheet    one review as the factory's paper form, to read or print (whoever may open the review)
  /hr/perf/appraisals.csv           appraisal register (hrm_data_export, audited)
  /hr/perf/reports                  who is evaluated and who is not, by department and by who rates (.xlsx: hrm_data_export, audited)
  /hr/perf/reports/people           the names behind any number of the reports (?show= &rating= &final= &at= &crit= &mark= &q= &sort=)
  /hr/perf/reports/curve            the bell curve of the results     /hr/perf/reports/criteria   the marks of every criterion
  /hr/perf/goals                    goals / KPIs across reviews, incl. the onboarding 3-month KPI plan
  /hr/perf/lifecycle [/<emp_id>]    probation -> confirmed -> appraisals -> changes timeline per employee
  /hr/perf/pips [/new, /<id>]       performance improvement plans
  /hr/me/reviews, /hr/me/appraisal/<id>   the employee's own reviews (and PIPs)
  /hr/team/appraisals               the line manager's team reviews (reporting line, not a role)
  /hr/perf/cards                    QR card per worker to print (HR: its scope, a manager: their team)
  /hr/rate/<employee code>          what a card opens: the manager's rating form, made for a phone
Every POST carries the CSRF token (app/csrf.py); every view re-checks access server-side.
"""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, send_file, session, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm.core import services as S
from app.hrm.perf import reports as R
from app.hrm.perf import services as P

bp = Blueprint("hrm_perf", __name__, url_prefix="/hr")
PV, PM, PA = P.PV, P.PM, P.PA
REVIEW_ACTIONS = ("version", "goal", "self", "manager", "calibrate", "signoff", "ack", "refusal", "appeal", "appeal_decide",
                  "cancel", "skip_self", "paper", "proxy", "confirm")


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
                "crit": P.criteria(conn, c["template_id"]) if c["template_id"] else [], **_org(conn),
                "facts": conn.execute("SELECT COUNT(*) AS n, MAX(at) AS at FROM hrm_appr_facts WHERE cycle_id=?", (cid,)).fetchone()}
    finally:
        conn.close()
    rows = P.reviews_list(user, {"cycle": cid}, limit=2000) if c["status"] != "draft" else []
    return render_template("hrm/perf/cycle.html", rows=rows, left=session.pop("facts_left", None), active="hrm_perf", **data)


@bp.route("/perf/cycles/<int:cid>/<action>", methods=["POST"])
@login_required
@permission_required(PM)
def cycle_action(cid, action):
    user, run = _u(), None
    if action == "launch":
        run = _done(P.launch(cid, user), "hrm.perf.msg.launched")[0] or None
    elif action in ("close", "cancel"):
        _done(P.cycle_close(cid, user, cancel=action == "cancel"), "hrm.perf.msg.saved")
    elif action == "start_missing":
        ok, left = _done(P.start_missing(cid, user), "hrm.perf.msg.started")
        run = ok and 0 < left < request.form.get("left", 0, type=int) or None       # goes on by itself while it gets anywhere
    elif action == "add_missing":
        _done(P.add_missing(cid, user), "hrm.perf.msg.added")
    elif action == "facts":
        f = request.files.get("file")
        ok, left = _done(P.load_facts(cid, f.filename if f else "", f.read() if f else b"", user), "hrm.perf.msg.facts")
        session["facts_left"] = ok and left and [len(left), ", ".join(x[:20] for x in left[:60])]
    else:
        abort(404)
    return redirect(url_for("hrm_perf.cycle", cid=cid, run=run and 1))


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


@bp.route("/perf/templates/<int:tid>/form")
@login_required
@permission_required(PV)
def template_form(tid):
    """The form as the supervisor gets it after a scan, with nobody on it: to look at, try and print. Nothing is sent."""
    conn = get_db()
    try:
        rv = P.blank_form(conn, tid)
    finally:
        conn.close()
    if not rv:                                      # a general template has no paper form
        return redirect(url_for("hrm_perf.template", tid=tid))
    return render_template("hrm/perf/template_form.html", rv=rv, sh=P.sheet(rv, _u()), active="hrm_perf")


# ---------------------------------------------------------------------- appraisals
@bp.route("/perf/appraisals", methods=["GET", "POST"])
@login_required
@permission_required(PV)
def appraisals():
    user, f, left, rung, bulk = _u(), request.args.copy(), 0, "", None
    f.update({k: v for k, v in request.form.items() if k.startswith("from")})      # the limits that were on the page
    did = (request.form if request.method == "POST" else f).get("did", 0, type=int)
    if request.form.get("signed"):
        _done(P.sign_for(user, "signed_on_paper", request.form.getlist("rid")), "hrm.perf.msg.signed_for")
        return redirect(url_for("hrm_perf.appraisals", **{k: v for k, v in f.items() if k in ("q", "cycle", "status", "dept")}))
    if request.method == "POST":
        ok, val = P.bulk_approve(user, f, request.form)
        if ok:
            did, left, rung = did + val[0], val[0] and val[1], val[2]
        bulk = left and P.bulk(user, f)
        if not (bulk and bulk["n"]):            # else the page below sends the same form again by itself
            _done((ok, val))
            keep = {k: v for k, v in f.items() if k in ("q", "cycle", "status", "dept") or k.startswith("from")}
            return redirect(url_for("hrm_perf.appraisals", **keep, did=did or None))
    conn = get_db()
    try:
        cyc, org = P.cycles(conn), _org(conn)
    finally:
        conn.close()
    rows = P.reviews_list(user, f, 10 ** 6 if f.get("dept") else 500)
    return render_template("hrm/perf/appraisals.html", rows=rows, cycles=cyc, f=f, paper=f.get("status") == "shared" and P.may_sign_for(user, "signed_on_paper", rows),
                           bulk=bulk or P.bulk(user, f), did=did, left=left, rung=rung, statuses=P.STATUSES, active="hrm_perf", **org)


@bp.route("/perf/appraisals.csv")
@login_required
@permission_required(PV)
def appraisals_csv():
    user = _u()
    if not P.can(user, "hrm_data_export"):
        abort(403)
    return Response(P.export_csv(user, request.args), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=appraisals.csv"})


def _sorts(user, cols):
    """The choices of a "Sort by" list, {column: i18n key} -> [(value, words)]. In the reader's language: a data-i18n option holds one key only."""
    from app.approvals.guide import t
    lang = P._lang(user)
    return [(f"{c}_{w}", f"{t(lang, k)} · {t(lang, 'hrm.perf.sort.' + w)}") for c, k in cols.items() for w in ("asc", "desc")]


# ------------------------------------------------------------------------- reports
def _report(page, d, **more):
    q = {"cycle": d["cycle"] and d["cycle"]["id"], "dept": d["dept"], "sec": d["sec"], "mgr": d["mgr"]}
    return render_template(f"hrm/perf/report_{page}.html", d=d, q=q, active="hrm_perf_reports", **more)


@bp.route("/perf/reports")
@login_required
@permission_required(PV)
def reports():
    d = R.load(_u(), request.args)
    if not d["cycle"]:
        return _report("who", d)
    by = lambda k: sorted(R.groups(d["rows"], k, d["top"]), key=lambda g: (-g["left"], g["dept_en"] or "", g["mgr_name"] or ""))
    return _report("who", d, st=R.stats(d["rows"], d["top"]), depts=by("dept_id"), raters=by("mgr_id"), LEFT=R.LEFT,
                   secs=sorted(R.groups(d["rows"], "sec_id", d["top"]), key=lambda g: R.natural(g["sec_en"])) if d["dept"] and not d["sec"] else [])


@bp.route("/perf/reports/people")
@login_required
@permission_required(PV)
def report_people():
    user = _u()
    d = R.people(user, request.args)
    if not d["cycle"]:
        return _report("people", d)
    n, size, cols = len(d["people"]), R.PAGE, {**R.SORTS, **({"mark": "hrm.perf.rep.mark"} if d["crit"] else {})}
    pages = max(1, -(-n // size))
    p = min(max(1, request.args.get("page", 1, type=int)), pages)
    return _report("people", d, people=d["people"][(p - 1) * size:p * size], pg={"p": p, "size": size, "n": n, "pages": pages, "name": "page"},
                   sorts=_sorts(user, cols))


@bp.route("/perf/reports/curve")
@login_required
@permission_required(PV)
def report_curve():
    from app.approvals.guide import t
    user = _u()
    d = R.load(user, request.args)
    if not d["cycle"]:
        return _report("curve", d)
    st = R.stats(d["rows"], d["top"])
    by = lambda k: sorted((g for g in R.groups(d["rows"], k, d["top"]) if g["n"]), key=lambda g: -g["mean"])
    return _report("curve", d, st=st, bars=st["n"] and R.curve(d["rows"], st, d["top"]), depts=by("dept_id"), raters=by("mgr_id"), secs=by("sec_id") if d["dept"] and not d["sec"] else [],
                   T=lambda k: t(P._lang(user), k))      # words inside a <canvas>: data-i18n cannot reach them


@bp.route("/perf/reports/criteria")
@login_required
@permission_required(PV)
def report_criteria():
    d = R.load(_u(), request.args)
    return _report("criteria", d, c=d["cycle"] and R.criteria(_u(), d))


@bp.route("/perf/reports.xlsx")
@login_required
@permission_required(PV)
def reports_xlsx():
    if not P.can(_u(), "hrm_data_export"):
        abort(403)
    got = R.xlsx(_u(), request.args) or abort(404)
    return send_file(got[0], mimetype=got[1], as_attachment=True, download_name="appraisal_report.xlsx")


# ----------------------------------------------------------------- the worker's QR card
def _qr_svg(text):
    import qrcode
    from qrcode.image.svg import SvgPathImage
    svg = qrcode.make(text, image_factory=SvgPathImage, box_size=10, border=2).to_string(encoding="unicode")
    return svg[svg.index("<svg"):]


@bp.route("/perf/cards")
@login_required
def cards():
    from app.routes.maintenance_machine import _public_url, sticker_here
    d = P.cards(_u(), request.args, min(max(1, request.args.get("page", 1, type=int)), 10 ** 6))
    if d is None:
        abort(404)
    # a review lives in one database: a card printed on a copy that is not the public address opens that copy
    here, public = request.url_root.rstrip("/"), _public_url()
    base = public.rstrip("/") if public and sticker_here() else here
    for r in d["rows"]:
        r["qr"] = _qr_svg(base + url_for("hrm_perf.rate", code=r["employee_code"]))
    conn = get_db()
    try:
        org = _org(conn)
    finally:
        conn.close()
    return render_template("hrm/perf/cards.html", f=request.args, public_url="" if sticker_here() else public,
                           no_public="" if public else here, active="hrm_perf" if d["hr"] else "hrm_team_appraisals",
                           **d, **org)


@bp.route("/rate/<path:code>", methods=["GET", "POST"])
@login_required
def rate(code):
    user, f = _u(), request.form
    rid = f.get("rid", type=int) or request.args.get("rid", type=int)          # the form on the page, before the link that opened it
    if request.method == "POST":
        send = f.get("op") != "save"
        signed = not send or bool(f.get("sign"))
        res = P.manager_submit(rid, f, user, send and signed)
        if res[0] and not signed:          # nothing typed is lost: kept as a draft
            res = False, "hrm.perf.err.sign_first"
        _done(res, "hrm.perf.msg.submitted" if send else "hrm.perf.msg.saved")
        if res[0] and P.scan(user, code.strip())[0] == "none":      # a substitute: the worker is theirs only until sent
            return redirect(url_for("hrm.approvals"))
        return redirect(url_for("hrm_perf.rate", code=code, rid=rid))
    state, rv = P.scan(user, code.strip(), rid)
    if state == "self":
        return redirect(url_for("hrm_perf.my_review", rid=rv["id"]))
    if state == "rate" and not rv["paper"]:         # not HR's form: goals, courses and the self rating are on the full page
        return redirect(url_for("hrm_perf.review", rid=rv["id"]))
    left, n_left = ([], 0) if state == "rate" else P.to_rate(user)
    return render_template("hrm/perf/rate.html", state=state, rv=rv, left=left, n_left=n_left, pct=rv and P.percent(rv),
                           sh=P.sheet(rv, user) if state == "rate" else None,
                           active="hrm_team_appraisals"), 404 if state == "none" else 200


def _review_page(rid, want_self):
    user = _u()
    conn = get_db()
    try:
        rv, level = P._load_for(conn, rid, user)
        if not rv or not level:
            abort(404)
        if (level == "self") != want_self:
            return redirect(url_for("hrm_perf.my_review" if level == "self" else "hrm_perf.review", rid=rid))
        steps = P.open_steps(conn, rv)
        # HR picks from everybody; a manager from the worker's own department, never the whole factory's names and codes
        witnesses = [] if level == "self" or rv["status"] != "shared" else [dict(r) for r in conn.execute(
            "SELECT id, employee_code, employee_name FROM prob_employees WHERE COALESCE(is_deleted,0)=0 AND id!=? "
            + ("" if level == "hr" else "AND dept_id=(SELECT dept_id FROM prob_employees WHERE id=?) ")
            + "ORDER BY employee_code LIMIT 20000", (rv["employee_id"],) * (1 if level == "hr" else 2))]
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
                           pct=calc and calc[2] and P.percent(dict(rv, score=calc[2])),
                           witnesses=witnesses, courses=courses, pips=pips, levels=P.GOAL_LEVELS,
                           can_appeal=level == "self" and not P.appeal_window(rv), appeal_days=P.appeal_days(),
                           decides=decides, paper=level == "hr" and P.may_sign_for(user, "signed_on_paper", [rv]),
                           proxy=level == "manager" and P.may_sign_for(user, "signed_by_proxy", [rv]),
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


@bp.route("/perf/appraisals/<int:rid>/sheet")
@login_required
def sheet(rid):
    user = _u()
    conn = get_db()
    try:
        rv, level = P._load_for(conn, rid, user)
    finally:
        conn.close()
    if not rv or not level:
        abort(404)
    v, no = P.view_for(rv, level), request.args.get("v", type=int) if level != "self" else None
    if no and no != rv["now_no"]:          # an earlier version, to read or to print
        conn = get_db()
        try:
            v = P.as_version(conn, v, no)
        finally:
            conn.close()
        if not v:
            abort(404)
        return render_template("hrm/perf/sheet.html", rv=v, level=level, old=True, sh=P.sheet(v, user), active="hrm_team_appraisals" if level == "manager" else "hrm_perf")
    # the line this reader may sign here and now, and what signing it does
    mine = {t["step_key"]: t["id"] for t in P.my_tasks_on(user, rv["wf_instance_id"])}
    turn = (("employee", "ack") if level == "self" and rv["status"] == "shared" and not rv["ack_kind"] else
            ("manager", "confirm") if "manager_confirm" in mine else
            ("hr", "signoff") if level == "hr" and "hr_signoff" in mine else (None, None))
    return render_template("hrm/perf/sheet.html", rv=v, level=level, sh=dict(P.sheet(v, user), turn=turn, task=mine.get("manager_confirm")), appeal_days=P.appeal_days(),
                           active={"self": "hrm_me_reviews", "manager": "hrm_team_appraisals"}.get(level, "hrm_perf"))


@bp.route("/perf/appraisals/<int:rid>/edit", methods=["GET", "POST"])
@login_required
def amend(rid):
    """The manager above changes the marks they were asked to confirm, on the same form."""
    user, f, res = _u(), request.form, None
    if request.method == "POST":
        res = P.amend(rid, f, user) if f.get("sign") else (False, "hrm.perf.err.save")      # nothing is kept here
        _done(res, "hrm.perf.msg.submitted")
        if res[0]:
            return redirect(url_for("hrm_perf.confirm", step=P.CONFIRMS[0]))
    conn = get_db()
    try:
        rv, level = P._load_for(conn, rid, user)
    finally:
        conn.close()
    task = level and P._task(user, rv, P.CONFIRMS[0])
    if res:                 # refused: the form again, or, when it was decided meanwhile, where the message can be read
        return redirect(url_for("hrm_perf.amend", rid=rid) if task else url_for("hrm.approvals"))
    if not level:
        abort(404)
    if not task:
        return redirect(url_for("hrm_perf.review", rid=rid))
    return render_template("hrm/perf/rate.html", state="rate", rv=rv, task=task["id"], sh=dict(P.sheet(rv, user), hand="manager"), active="hrm_team_appraisals")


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
           "confirm": lambda: P.confirm(rid, user, dec, f.get("reason"), f.get("task")),
           "version": lambda: P.use_version(rid, f.get("no", type=int), user),
           "signoff": lambda: P.signoff(rid, user, dec, f.get("reason")),
           "ack": lambda: P.acknowledge(rid, {"kind": "acknowledged", "comment": f.get("comment")}, user),
           "paper": lambda: P.sign_for(user, "signed_on_paper", [rid]),
           "proxy": lambda: P.sign_for(user, "signed_by_proxy", [rid], f.get("agreed")),
           "refusal": lambda: P.acknowledge(rid, dict(f.items(), kind="refused_to_sign"), user),
           "appeal": lambda: P.appeal(rid, f, user),
           "appeal_decide": lambda: P.appeal_decide(rid, f, user),
           "cancel": lambda: P.review_cancel(rid, f, user),
           "skip_self": lambda: P.skip_self(rid, f, user)}[action]()
    _done(res, "hrm.perf.msg.submitted" if action in ("self", "manager", "confirm", "calibrate", "signoff") and submit
          else "hrm.perf.msg.saved")
    if action == "confirm" and res[0]:          # on to the next one
        return redirect(url_for("hrm_perf.confirm", step=res[1]))
    conn = get_db()
    try:
        rv = P.get_review(conn, rid)
        level = P.review_access(conn, user, rv)
    finally:
        conn.close()
    if not level:                   # a substitute, once it is sent
        return redirect(url_for("hrm.approvals"))
    if f.get("page") == "sheet":          # signed on the form itself: back to it, with the signature on its line
        return redirect(url_for("hrm_perf.sheet", rid=rid))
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


@bp.route("/team/appraisals", methods=["GET", "POST"])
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
    if request.method == "POST":
        _done(P.sign_for(user, "signed_by_proxy", request.form.getlist("rid"), request.form.get("agreed")), "hrm.perf.msg.signed_for")
        return redirect(url_for("hrm_perf.team"))
    st = request.args.get("status")
    rows = P.team_reviews(user, st)
    return render_template("hrm/perf/team.html", rows=rows, status=st, statuses=P.STATUSES,
                           pips=[p for p in P.pips_list(user, {}) if p["status"] in ("draft", "active")],
                           team_ok=team_ok, to_confirm=P.to_confirm(user), proxy=P.may_sign_for(user, "signed_by_proxy", rows), active="hrm_team_appraisals")


@bp.route("/team/confirm", methods=["GET", "POST"], defaults={"step": "manager_confirm"})
@bp.route("/perf/factory-approval", methods=["GET", "POST"], defaults={"step": "fm_approval"})
@login_required
def confirm(step):
    """The marks this user's supervisors gave, or for the factory manager what HR reviewed: to confirm for one group or for all together."""
    user, f, left, rung = _u(), request.form, 0, ""
    did = (f if request.method == "POST" else request.args).get("did", 0, type=int)      # the address still carries the last list's
    if request.method == "POST":
        n, left, rung = P.confirm_many(user, f, step)
        did, left = did + n, n and left
        if not left:                    # else the page below sends the same form again by itself
            _done((bool(did), "hrm.perf.err.bulk_none"))
            return redirect(url_for("hrm_perf.confirm", step=step, did=did or None))
    conn = get_db()
    try:
        team_ok = P.has_team(conn, user) or P.can(user, PV)         # a substitute may have no team page to go back to
    finally:
        conn.close()
    return render_template("hrm/perf/confirm.html", groups=[] if left else P.to_confirm(user, step), did=did, left=left, rung=rung, fm=step == "fm_approval",
                           team_ok=team_ok, active="hrm_inbox" if step == "fm_approval" else "hrm_team_appraisals")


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
                                                  "e.id!=? ORDER BY e.employee_code LIMIT 20000", params + [me or -1])]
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

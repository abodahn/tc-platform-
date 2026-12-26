"""HR lane F — compensation pages under /hr/comp.

  /hr/comp                              -> the cycles list
  /hr/comp/cycles            GET/POST   merit / review cycles (HR) or my team's cycles (line manager)
  /hr/comp/cycles/<id>       GET        budget, guidelines, eligible population, proposals, approval
  POST /hr/comp/cycles/<id>/population | open | refresh | send | cancel | submit-team | act/<task>
  POST /hr/comp/proposals/<id>          a manager's / HR's proposal (% + reason + justification)
  POST /hr/comp/proposals/<id>/status   HR excludes / restores one proposal
  /hr/comp/bands             GET/POST   salary bands per grade (min / mid / max), compa-ratio by grade
  /hr/comp/plans             GET/POST   costed merit plans: upload HR's list, compare versions
  /hr/comp/plans/<id>        GET        cost before / after, what to check, the people, the rules
  POST /hr/comp/plans/<id>/rules | ratings | send | copy | delete       GET /hr/comp/plans/<id>/export
  /hr/comp/plans/line/<id>   GET/POST   how one person's raise was calculated, and HR's decision on it
  /hr/comp/employee[/<id>]              salary of record + history (amounts gated)
  /hr/comp/me                           my own salary of record (-> /hr/comp/employee/<my id>)
"""
import io

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm.comp import merit, merit_plans as MP, services as C
from app.hrm.comp.common import can, dec, masker, my_emp, wf_error, wf_panel

bp = Blueprint("hrm_comp", __name__, url_prefix="/hr")


def _lang(user):
    return (user or {}).get("lang_pref") or "en"


def _done(err, ok="hrm.comp.msg.saved"):
    flash(err or ok, "error" if err else "success")


def _r(tpl, **kw):
    user = current_user()
    kw.setdefault("active", "hrm_comp")
    kw.setdefault("money", masker(C.show_amounts(user)))
    kw.setdefault("show_amounts", C.show_amounts(user))
    kw.setdefault("dec", dec)
    return render_template(tpl, lang=_lang(user), **kw)


@bp.route("/comp")
@login_required
def comp_home():
    return redirect(url_for("hrm_comp.cycles"))


@bp.route("/comp/cycles", methods=["GET", "POST"])
@login_required
@permission_required(*C.VIEW, "hrm_self")
def cycles():
    user = current_user()
    if request.method == "POST":
        cid, err = C.create_cycle(user, request.form)
        _done(err, "hrm.comp.msg.created")
        return redirect(url_for("hrm_comp.cycle", cid=cid) if cid else url_for("hrm_comp.cycles"))
    conn = get_db()
    try:
        depts = [dict(r) for r in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_departments "
                                               "WHERE COALESCE(active,1)=1 ORDER BY name_en").fetchall()]
    finally:
        conn.close()
    return _r("hrm/comp/cycles.html", rows=C.cycles(user), depts=depts, can_manage=can(user, "hrm_comp_manage"),
              is_hr=can(user, C.VIEW), statuses=C.STATUSES, active=_active(user))


def _active(user):
    return "hrm_comp" if can(user, C.VIEW) else "hrm_comp_team"


@bp.route("/comp/cycles/<int:cid>")
@login_required
@permission_required(*C.VIEW, "hrm_self")
def cycle(cid):
    user = current_user()
    c = C.cycle_detail(user, cid, _lang(user))
    if not c:
        abort(404)
    return _r("hrm/comp/cycle.html", c=c, panel=wf_panel(user, c["wf_instance_id"]), reasons=C.REASONS,
              can_manage=can(user, "hrm_comp_manage"), is_hr=can(user, C.VIEW), threshold=C.fm_threshold(),
              active=_active(user))


@bp.route("/comp/cycles/<int:cid>/<any(population, open, refresh, send, cancel, submit_team):verb>", methods=["POST"])
@login_required
@permission_required(*C.VIEW, "hrm_self")
def cycle_verb(cid, verb):
    user = current_user()
    if verb == "population":
        n, err = C.generate_population(user, cid)
        _done(err, "hrm.comp.msg.population")
    elif verb == "open":
        _done(C.open_cycle(user, cid)[1], "hrm.comp.msg.opened")
    elif verb == "refresh":
        _done(C.refresh_snapshots(user, cid)[1], "hrm.comp.msg.refreshed")
    elif verb == "send":
        _done(C.send_for_approval(user, cid), "hrm.comp.msg.sent")
    elif verb == "cancel":
        _done(C.cancel_cycle(user, cid, request.form.get("reason"))[1], "hrm.comp.msg.cancelled")
    else:
        _done(C.submit_team(user, cid)[1], "hrm.comp.msg.team_submitted")
    return redirect(url_for("hrm_comp.cycle", cid=cid))


@bp.route("/comp/cycles/<int:cid>/act/<int:task_id>", methods=["POST"])
@login_required
def cycle_act(cid, task_id):
    err = C.act(current_user(), cid, task_id, request.form.get("decision"), request.form.get("reason"))
    _done(wf_error(err) if err else None,
          "hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected")
    return redirect(url_for("hrm_comp.cycle", cid=cid))


@bp.route("/comp/proposals/<int:pid>", methods=["POST"])
@login_required
@permission_required(*C.VIEW, "hrm_self")
def proposal(pid):
    cid, err = C.save_proposal(current_user(), pid, request.form)
    _done(err)
    back = request.form.get("cycle_id", type=int)
    return redirect(url_for("hrm_comp.cycle", cid=cid or back) + f"#p{pid}" if (cid or back)
                    else url_for("hrm_comp.cycles"))


@bp.route("/comp/proposals/<int:pid>/status", methods=["POST"])
@login_required
@permission_required("hrm_comp_manage")
def proposal_status(pid):
    cid, err = C.set_proposal_status(current_user(), pid, request.form.get("action") == "reject",
                                     request.form.get("note"))
    _done(err)
    cid = cid or request.form.get("cycle_id", type=int)
    return redirect(url_for("hrm_comp.cycle", cid=cid) + f"#p{pid}" if cid else url_for("hrm_comp.cycles"))


@bp.route("/comp/bands", methods=["GET", "POST"])
@login_required
@permission_required(*C.VIEW)
def bands():
    user = current_user()
    if request.method == "POST":
        _done(C.add_band(user, request.form)[1], "hrm.comp.msg.band_added")
        return redirect(url_for("hrm_comp.bands"))
    conn = get_db()
    try:
        gr = C.grades(conn)
        rows = C.bands(conn)
        stats = C.grade_stats(conn, user) if C.show_amounts(user) else {}
        current = C.bands_on(conn)
    finally:
        conn.close()
    return _r("hrm/comp/bands.html", grades=gr, rows=rows, stats=stats, current=current,
              can_manage=can(user, "hrm_comp_manage"))


@bp.route("/comp/plans", methods=["GET", "POST"])
@login_required
@permission_required(*C.VIEW)
def plans():
    user, err, bad = current_user(), None, ()
    if request.method == "POST":
        pid, err, bad = MP.create_plan(user, request.form, request.files.get("file"))
        if pid:
            _done(None, "hrm.comp.mp.msg.created")
            return redirect(url_for("hrm_comp.plan", pid=pid))
    return _r("hrm/comp/plans.html", rows=MP.plans(user), allowed=MP.allowed(user), can_edit=MP.allowed(user, manage=True),
              err=err, bad=bad, inputs=[h for h, _f in MP.INPUTS], numbers=merit.NUMBERS, accept=".xlsx", active="hrm_comp_plans")


@bp.route("/comp/plans/<int:pid>")
@login_required
@permission_required(*C.VIEW)
def plan(pid):
    user, a = current_user(), request.args
    p = MP.detail(user, pid, q=(a.get("q") or "").strip()[:60], group=a.get("group") or "", show=a.get("show") or "",
                  page=min(max(1, a.get("page", 1, type=int)), 10 ** 6))
    if not p:
        abort(404)
    return _plan_page(user, p)


def _plan_page(user, p, **kw):
    return _r("hrm/comp/plan.html", p=p, can_edit=MP.allowed(user, manage=True), can_export=MP.can_export(user),
              shows=MP.SHOW, sent=MP.SENT, rated=MP.RATED, rules=merit.RULES, numbers=merit.NUMBERS, active="hrm_comp_plans", **kw)


@bp.route("/comp/plans/<int:pid>/<any(rules, ratings, send, copy, delete):verb>", methods=["POST"])
@login_required
@permission_required("hrm_comp_manage")
def plan_verb(pid, verb):
    user = current_user()
    if verb == "rules":
        err, bad = MP.save_rules(user, pid, request.form)
        _done(err, "hrm.comp.mp.msg.rules")
        if bad:                                             # keep what was typed: the form has dozens of fields
            p = MP.detail(user, pid)
            flash(MP.rule_label(p["rules"], bad[0]), "error")
            p["rules"] = MP.rules_form(request.form, p["rules"])
            p["stamp"] = request.form.get("seen") or p["stamp"]     # still the version these values were typed over
            p["pg"]["pages"] = 1                            # the pager would link to this POST address
            return _plan_page(user, p, open_rules=True)
    elif verb == "ratings":
        _done(MP.take_ratings(user, pid, request.form), "hrm.comp.mp.msg.rated")
    elif verb == "send":
        _done(MP.send(user, pid, request.form.get("cycle_id", type=int) or 0)[1], "hrm.comp.mp.msg.sent")
    elif verb == "copy":
        new, err = MP.copy_plan(user, pid)
        _done(err, "hrm.comp.mp.msg.copied")
        pid = new or pid
    else:
        err = MP.delete_plan(user, pid)
        _done(err, "hrm.comp.mp.msg.deleted")
        if not err:
            return redirect(url_for("hrm_comp.plans"))
    return redirect(url_for("hrm_comp.plan", pid=pid))


@bp.route("/comp/plans/<int:pid>/export")
@login_required
@permission_required(*C.VIEW)
def plan_export(pid):
    got = MP.export(current_user(), pid)
    if not got:
        abort(404)
    return send_file(io.BytesIO(got[1]), as_attachment=True, download_name=got[0], max_age=0,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/comp/plans/line/<int:line_id>", methods=["GET", "POST"])
@login_required
@permission_required(*C.VIEW)
def plan_line(line_id):
    user = current_user()
    if request.method == "POST":
        _done(MP.save_line(user, line_id, request.form)[1])
        return redirect(url_for("hrm_comp.plan_line", line_id=line_id))
    ln = MP.line(user, line_id)
    if not ln:
        abort(404)
    return _r("hrm/comp/plan_line.html", ln=ln, p=ln["plan"], can_edit=MP.allowed(user, manage=True),
              rules=merit.RULES, active="hrm_comp_plans")


@bp.route("/comp/employee")
@login_required
@permission_required(*C.VIEW)
def employee_lookup():
    emp_id = C.employee_by_code(current_user(), request.args.get("code"))
    if not emp_id:
        flash("hrm.comp.err.no_employee", "error")
        return redirect(url_for("hrm_comp.cycles"))
    return redirect(url_for("hrm_comp.employee", emp_id=emp_id))


@bp.route("/comp/me")
@login_required
@permission_required("hrm_self")
def my_salary():
    conn = get_db()
    try:
        me = my_emp(conn, current_user())
    finally:
        conn.close()
    if not me:
        return render_template("hrm/core/not_linked.html", active="hrm_me_salary")
    return redirect(url_for("hrm_comp.employee", emp_id=me))


@bp.route("/comp/employee/<int:emp_id>")
@login_required
def employee(emp_id):
    user = current_user()
    d = C.employee_view(user, emp_id, _lang(user))
    if not d:
        abort(404)
    return _r("hrm/comp/employee.html", d=d, money=masker(d["show"]),
              active="hrm_me_salary" if d["level"] == "self" else _active(user))

"""HR lane G (phase 8): compliance audits (on app/compliance records) + the anonymous ethics channel.
  /hr/compliance/audits[/new|/<id>]   audits, checklist, findings (CAP) and owned actions
  /hr/ethics                          report anonymously (any signed-in user) -> a case key, shown once
  /hr/ethics/follow                   follow up with the key (POST only: the key never sits in a URL)
  /hr/ethics/paper                    the ethics officer types in a report that came on paper
  /hr/ethics/inbox, /hr/ethics/reports/<id>   the ethics officer's triage, status, private note, reply
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.compliance.constants import AUDIT_STATUS, FINDING_SEVERITY, FINDING_STATUS, SCHEMES
from app.db import get_db
from app.hrm.compliance import services as C

bp = Blueprint("hrm_cmpl", __name__, url_prefix="/hr")


def _done(err, ok="hrm.msg.saved"):
    flash(err or ok, "error" if err else "success")


def _to(aid):
    return redirect(url_for("hrm_cmpl.audit", aid=aid))


@bp.route("/compliance/audits")
@login_required
def audits():
    f = {k: request.args.get(k, "") for k in ("scheme", "status")}
    user = current_user()
    mine = C.my_actions(user)
    if not (C.can_view(user) or mine):           # an action owner sees only their own actions here
        abort(403)
    return render_template("hrm/compliance/audits.html", rows=C.audits(f) if C.can_view(user) else None, f=f,
                           schemes=SCHEMES, statuses=AUDIT_STATUS, can_manage=C.can_manage(user), mine=mine,
                           active="hrm_cmpl_audits")


@bp.route("/compliance/audits/new", methods=["GET", "POST"])
@login_required
@permission_required(*C.MANAGE)
def audit_new():
    if request.method == "POST":
        aid, err = C.create_audit(current_user(), request.form)
        if not err:
            flash("hrm.cmpl.msg.created", "success")
            return _to(aid)
        flash(err, "error")
    return render_template("hrm/compliance/audit_new.html", form=request.form, schemes=SCHEMES, statuses=AUDIT_STATUS,
                           active="hrm_cmpl_audits")


def _owns_action(user, aid):
    conn = get_db()
    try:
        return bool(conn.execute("SELECT 1 FROM hrm_cmpl_actions a JOIN cmp_findings f ON f.id=a.finding_id "
                                 "WHERE f.audit_id=? AND a.owner_user_id=? AND a.status!='done'",
                                 (aid, user["id"])).fetchone())
    finally:
        conn.close()


@bp.route("/compliance/audits/<int:aid>", methods=["GET", "POST"])
@login_required
def audit(aid):
    user = current_user()
    if request.method == "POST":
        _done(C.update_audit(user, aid, request.form))
        return _to(aid)
    if not (C.can_view(user) or _owns_action(user, aid)):     # an action owner sees the audit they work on
        abort(403)
    b = C.audit_detail(user, aid)
    if not b:
        abort(404)
    return render_template("hrm/compliance/audit.html", b=b, a=b["audit"], statuses=AUDIT_STATUS, results=C.RESULTS,
                           severities=FINDING_SEVERITY, finding_statuses=FINDING_STATUS, can_manage=C.can_manage(user),
                           cmp_link=C.user_has_permission(user, "cmp_view"), active="hrm_cmpl_audits")


@bp.route("/compliance/audits/<int:aid>/checklist", methods=["POST"])
@login_required
@permission_required(*C.MANAGE)
def checklist_add(aid):
    _done(C.add_items(current_user(), aid, request.form))
    return _to(aid)


@bp.route("/compliance/checklist/<int:iid>", methods=["POST"])
@login_required
@permission_required(*C.MANAGE)
def checklist_set(iid):
    aid, err = C.set_item(current_user(), iid, request.form)
    if not aid:
        abort(404)
    _done(err)
    return _to(aid)


@bp.route("/compliance/audits/<int:aid>/findings", methods=["POST"])
@login_required
@permission_required(*C.MANAGE)
def finding_add(aid):
    _done(C.add_finding(current_user(), aid, request.form))
    return _to(aid)


@bp.route("/compliance/findings/<int:fid>", methods=["POST"])
@login_required
@permission_required(*C.MANAGE)
def finding_set(fid):
    aid, err = C.set_finding(current_user(), fid, request.form)
    if not aid:
        abort(404)
    _done(err)
    return _to(aid)


@bp.route("/compliance/findings/<int:fid>/actions", methods=["POST"])
@login_required
@permission_required(*C.MANAGE)
def action_add(fid):
    aid, err = C.add_action(current_user(), fid, request.form)
    if not aid:
        abort(404)
    _done(err)
    return _to(aid)


@bp.route("/compliance/actions/<int:act_id>", methods=["POST"])
@login_required
def action_done(act_id):
    aid, err = C.done_action(current_user(), act_id, request.form.get("done_note"))
    if not aid:
        abort(404)
    _done(err)
    return _to(aid)


# ---- ethics ---------------------------------------------------------------------------------------
@bp.route("/ethics", methods=["GET", "POST"])
@login_required
@permission_required("hrm_self")      # an employee (HR-verified link), as the nav entry; nothing about them is stored
def ethics():
    if request.method == "POST":
        key, err = C.submit(request.form)          # no user is passed: the row cannot know who sent it
        if not err:
            resp = render_template("hrm/compliance/ethics_done.html", key=key, active="hrm_ethics")
            return resp, 200, {"Cache-Control": "no-store"}
        flash(err, "error")
    return render_template("hrm/compliance/ethics.html", form=request.form, categories=C.ETHICS_CATEGORIES,
                           active="hrm_ethics")


@bp.route("/ethics/follow", methods=["GET", "POST"])
@login_required
@permission_required("hrm_self")
def ethics_follow():
    r, key = None, ""
    if request.method == "POST":
        key = (request.form.get("key") or "").strip().upper()
        if request.form.get("reply"):
            err = C.follow_reply(key, request.form.get("reply"))
            flash(err or "hrm.cmpl.msg.eth_sent", "error" if err else "success")
        r = C.follow(key)
        if not r:
            flash("hrm.cmpl.err.eth_key", "error")
            key = ""
    return render_template("hrm/compliance/ethics_follow.html", r=r, key=key, active="hrm_ethics"), 200, \
        {"Cache-Control": "no-store"}


@bp.route("/ethics/inbox")
@login_required
@permission_required("hrm_ethics_view", "hrm_ethics_manage")
def ethics_inbox():
    f = {k: request.args.get(k, "") for k in ("status", "category")}
    return render_template("hrm/compliance/ethics_inbox.html", rows=C.inbox(current_user(), f), f=f,
                           statuses=C.ETHICS_STATUSES, categories=C.ETHICS_CATEGORIES,
                           can_manage=C.user_has_permission(current_user(), "hrm_ethics_manage"),
                           active="hrm_ethics_inbox")


@bp.route("/ethics/paper", methods=["GET", "POST"])
@login_required
@permission_required("hrm_ethics_manage")
def ethics_paper():
    if request.method == "POST":
        key, err = C.submit_paper(current_user(), request.form)
        if not err:
            return render_template("hrm/compliance/ethics_done.html", key=key, paper=True, active="hrm_ethics_inbox"), 200, \
                {"Cache-Control": "no-store"}
        flash(err, "error")
    return render_template("hrm/compliance/ethics.html", form=request.form, categories=C.ETHICS_CATEGORIES, paper=True,
                           active="hrm_ethics_inbox")


@bp.route("/ethics/reports/<int:rid>", methods=["GET", "POST"])
@login_required
@permission_required("hrm_ethics_view", "hrm_ethics_manage")
def ethics_report(rid):
    user = current_user()
    if request.method == "POST":
        _done(C.update_report(user, rid, request.form))
        return redirect(url_for("hrm_cmpl.ethics_report", rid=rid))
    r = C.report(user, rid)
    if not r:
        abort(404)
    return render_template("hrm/compliance/ethics_report.html", r=r, statuses=C.ETHICS_STATUSES,
                           can_manage=C.user_has_permission(user, "hrm_ethics_manage"), active="hrm_ethics_inbox")

"""HR lane G (phase 8): HSE incidents.
  /hr/me/safety-report   anyone signed in reports an incident, hazard or near miss
  /hr/me/safety          my reports + the safety actions assigned to me
  /hr/safety             dashboard (days since the last lost-time injury, injuries, lost days, trend) + register
  /hr/safety/<id>        investigation (root cause), corrective / preventive actions, close, reopen, timeline
  /hr/safety/<id>/files  photos and papers of the incident (audited opening)
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.hrm.safety import services as H
from app.routes.hrm_core import lang

bp = Blueprint("hrm_safety", __name__, url_prefix="/hr")


def _done(err, ok="hrm.msg.saved"):
    flash(err or ok, "error" if err else "success")


@bp.route("/me/safety-report", methods=["GET", "POST"])
@login_required
@permission_required("hrm_self", *H.VIEW)          # an employee (HR-verified link) or HSE, as the nav entry
def report():
    user = current_user()
    if request.method == "POST":
        iid, err = H.report(user, request.form, request.files.get("file"))
        if not err:
            flash("hrm.safe.msg.reported", "success")
            return redirect(url_for("hrm_safety.incident", iid=iid))
        flash(err, "error")
    return render_template("hrm/safety/report.html", form=request.form, kinds=H.KINDS, severities=H.SEVERITIES,
                           today=H.today().isoformat(), active="hrm_me_safety")


@bp.route("/me/safety")
@login_required
def mine():
    user = current_user()
    return render_template("hrm/safety/mine.html", rows=H.mine(user, lang(user)), actions=H.my_actions(user),
                           active="hrm_me_safety")


@bp.route("/safety")
@login_required
def register():
    user = current_user()
    f = {k: request.args.get(k, "") for k in ("kind", "status", "severity", "year", "q")}
    rows, lvl = H.register(user, f, lang(user))
    if not lvl:
        return redirect(url_for("hrm_safety.mine"))
    return render_template("hrm/safety/register.html", rows=rows, st=H.stats(user), f=f, level=lvl,
                           kinds=H.KINDS, severities=H.SEVERITIES, statuses=H.STATUSES, active="hrm_safety")


@bp.route("/safety/<int:iid>")
@login_required
def incident(iid):
    user = current_user()
    d = H.detail(user, iid, lang(user))
    if not d:
        abort(404)
    return render_template("hrm/safety/incident.html", d=d, i=d["i"], kinds=H.KINDS, severities=H.SEVERITIES,
                           categories=H.ROOT_CATEGORIES, action_types=H.ACTION_TYPES,
                           back=url_for("hrm_safety.register") if d["level"] in ("hse", "team")
                           else url_for("hrm_safety.mine"),
                           active="hrm_safety" if d["level"] in ("hse", "team") else "hrm_me_safety")


@bp.route("/safety/<int:iid>/investigate", methods=["POST"])
@login_required
@permission_required(H.MANAGE)
def investigate(iid):
    _done(H.investigate(current_user(), iid, request.form))
    return redirect(url_for("hrm_safety.incident", iid=iid))


@bp.route("/safety/<int:iid>/actions", methods=["POST"])
@login_required
@permission_required(H.MANAGE)
def add_action(iid):
    _done(H.add_action(current_user(), iid, request.form))
    return redirect(url_for("hrm_safety.incident", iid=iid))


@bp.route("/safety/actions/<int:aid>", methods=["POST"])
@login_required
def update_action(aid):
    iid, err = H.update_action(current_user(), aid, request.form)
    if not iid:
        abort(404)
    _done(err)
    return redirect(url_for("hrm_safety.incident", iid=iid))


@bp.route("/safety/<int:iid>/files", methods=["POST"])
@login_required
def add_file(iid):
    err = H.add_file(current_user(), iid, request.files.get("file"))
    if err == "hrm.safe.err.not_found":
        abort(404)
    _done(err)
    return redirect(url_for("hrm_safety.incident", iid=iid))


@bp.route("/safety/<int:iid>/files/<int:fid>")
@login_required
def open_file(iid, fid):
    got = H.file(current_user(), iid, fid)
    if not got:
        abort(404)
    from app.services.file_view import file_response
    name, mime, raw = got
    return file_response(raw, mime, name)


@bp.route("/safety/<int:iid>/close", methods=["POST"])
@login_required
@permission_required(H.MANAGE)
def close(iid):
    _done(H.close(current_user(), iid, request.form), "hrm.safe.msg.closed")
    return redirect(url_for("hrm_safety.incident", iid=iid))


@bp.route("/safety/<int:iid>/reopen", methods=["POST"])
@login_required
@permission_required(H.MANAGE)
def reopen(iid):
    _done(H.reopen(current_user(), iid, request.form.get("reason")))
    return redirect(url_for("hrm_safety.incident", iid=iid))

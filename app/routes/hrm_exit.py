"""HR lane A: P2.5 end of service at /hr/exits (+ /hr/me/exit self resignation)."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm.core import services as S
from app.hrm.exit import services as X
from app.routes.hrm_core import lang, wf_panel
from app.security import user_has_permission

bp = Blueprint("hrm_exit", __name__, url_prefix="/hr")
_VIEW = ("hrm_exit_view", "hrm_exit_manage")


@bp.route("/exits")
@login_required
def exits():
    user = current_user()
    f = {k: request.args.get(k, "") for k in ("status", "kind", "q")}
    rows = X.listing(user, f, lang(user))
    if not rows and not user_has_permission(user, _VIEW) and not S.has_team(user):
        return redirect(url_for("hrm_exit.me_exit"))
    return render_template("hrm/exit/list.html", rows=rows, f=f, kinds=X.KINDS, statuses=X.STATUSES,
                           can_new=user_has_permission(user, "hrm_exit_manage"),
                           can_insights=user_has_permission(user, "hrm_sensitive_view") and user_has_permission(user, _VIEW),
                           active="hrm_exits")


@bp.route("/exits/new", methods=["GET", "POST"])
@login_required
@permission_required("hrm_exit_manage")
def exit_new():
    user = current_user()
    if request.method == "POST":
        xid, err = X.create(user, request.form)
        if err:
            flash(err, "error")
        else:
            flash("hrm.exit.msg.created", "success")
            return redirect(url_for("hrm_exit.exit_detail", xid=xid))
    me = S.my_employee_id(user)
    choices = [c for c in S.list_employees(user, {"status": "active"}, lang(user), limit=3000)[0] if c["id"] != me]
    return render_template("hrm/exit/new.html", choices=choices, kinds=X.KINDS, form=request.form,
                           pre=request.args.get("employee_id", type=int), rule=X.notice_rule(), self_service=False,
                           active="hrm_exits")


@bp.route("/me/exit", methods=["GET", "POST"])
@login_required
def me_exit():
    user = current_user()
    me = S.my_employee_id(user)
    if not me:
        return render_template("hrm/core/not_linked.html", active="hrm_me")
    if request.method == "POST":
        xid, err = X.create(user, request.form, self_service=True)
        if err:
            flash(err, "error")
        else:
            flash("hrm.exit.msg.resigned", "success")
            return redirect(url_for("hrm_exit.exit_detail", xid=xid))
    conn = get_db()
    try:
        mine = [dict(r) for r in conn.execute("SELECT id, reference, kind, status, lwd FROM hrm_exits WHERE employee_id=? "
                                              "ORDER BY id DESC", (me,))]
    finally:
        conn.close()
    return render_template("hrm/exit/new.html", choices=[], kinds=("resignation",), form=request.form, pre=None,
                           rule=X.notice_rule(), self_service=True, mine=mine, active="hrm_me")


@bp.route("/exits/<int:xid>")
@login_required
def exit_detail(xid):
    user = current_user()
    x = X.detail(user, xid, lang(user))
    if not x:
        abort(404)
    return render_template("hrm/exit/detail.html", x=x, panel=wf_panel(user, x["wf_instance_id"]),
                           reasons=X.REASONS, rejoin=X.REJOIN, can_manage=X.can_cancel(user) and not x["revoked"],
                           active="hrm_exits")


@bp.route("/exits/<int:xid>/lwd", methods=["POST"])
@login_required
def exit_lwd(xid):
    """The direct manager moves the last working day on their 'confirm' step."""
    err = X.set_lwd(current_user(), xid, request.form.get("lwd"))
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid))


@bp.route("/exits/<int:xid>/interview", methods=["POST"])
@login_required
@permission_required("hrm_sensitive_view")
def exit_interview(xid):
    err = X.save_interview(current_user(), xid, request.form)
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid))


@bp.route("/exits/<int:xid>/cancel", methods=["POST"])
@login_required
@permission_required("hrm_exit_manage")
def exit_cancel(xid):
    err = X.cancel(current_user(), xid, request.form.get("reason"))
    flash(err or "hrm.exit.msg.cancelled", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid))


@bp.route("/exits/insights")
@login_required
@permission_required("hrm_sensitive_view")
def insights():
    user = current_user()
    if not user_has_permission(user, _VIEW):
        abort(403)
    return render_template("hrm/exit/insights.html", d=X.insights(user, lang(user)), active="hrm_exits")

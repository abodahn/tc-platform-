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
                           can_insights=X.can_interview(user),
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
    choices = [c for c in S.list_employees(user, {"status": "active"}, lang(user), limit=20000)[0] if c["id"] != me]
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
    from app.hrm.exit import extras as XE        # lane J: the leaver's survey + hand-over list
    return render_template("hrm/exit/new.html", choices=[], kinds=("resignation",), form=request.form, pre=None,
                           rule=X.notice_rule(), self_service=True, mine=mine, open_exit=XE.my_open_exit(user),
                           questions=XE.QUESTIONS, reasons=X.REASONS, recommend=XE.RECOMMEND, active="hrm_me")


@bp.route("/exits/<int:xid>")
@login_required
def exit_detail(xid):
    user = current_user()
    x = X.detail(user, xid, lang(user))
    if not x:
        abort(404)
    # ---- lane J: asset returns, hand-over, survey, rehire flag, experience certificate ----
    from app.hrm.exit import extras as XE, pay_items
    conn = get_db()
    try:
        xr = XE._exit(conn, xid)
        if xr["status"] in XE.OPEN:             # what the file says he holds is on the return list
            X.sync_custody(conn, xr)
            conn.commit()
        money = x["hr_view"] and xr["status"] != "cancelled" and user_has_permission(user, _VIEW + ("hrm_pay_amounts_view",))
        j = dict(XE.lists(conn, xid), can_assets=XE.can_assets(conn, user, xr), can_kt=XE.can_kt(conn, user, xr),
                 survey=XE.survey_for(conn, user, xr), can_rehire=XE.can_rehire_flag(user) and not x["is_self"],
                 rehire=xr, can_cert=xr["status"] == "completed" and user_has_permission(user, _VIEW) and not x["is_self"],
                 can_lines=XE.can_lines(conn, user, xr), pay=XE.pay_choices(conn, user, xr), methods=XE.METHODS,
                 lines=X.other_lines(conn, xid), can_team=XE.can_team(conn, user, xr),
                 items=pay_items.unanswered(conn, xr) if money else [],
                 blocked=X.blocked_error(x["settlement"]) if x["settlement"] else None,
                 open=XE.open_matters(conn, user, xr) if x["hr_view"] and xr["status"] in XE.OPEN else None)
    finally:
        conn.close()
    j["managers"] = [m for m in S.org_options(lang(user))["managers"] if m["id"] != x["employee_id"]] \
        if j["can_team"] and j["open"] and j["open"]["team"] else []
    return render_template("hrm/exit/detail.html", x=x, panel=wf_panel(user, x["wf_instance_id"]),
                           reasons=X.REASONS, rejoin=X.REJOIN, can_manage=X.can_cancel(user) and not x["revoked"],
                           j=j, asset_st=XE.ASSET_STATUSES, kt_st=XE.KT_STATUSES, rehire_st=XE.REHIRE,
                           questions=XE.QUESTIONS, active="hrm_exits")


@bp.route("/exits/<int:xid>/assets", methods=["POST"])
@bp.route("/exits/<int:xid>/assets/<int:aid>", methods=["POST"])
@login_required
def exit_asset(xid, aid=None):
    from app.hrm.exit import extras as XE
    u = current_user()
    err = XE.asset_set(xid, aid, u, request.form.get("status"), request.form.get("note")) if aid else \
        XE.asset_add(xid, u, request.form)
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid) + "#assets")


@bp.route("/exits/<int:xid>/kt", methods=["POST"])
@bp.route("/exits/<int:xid>/kt/<int:kid>", methods=["POST"])
@login_required
def exit_kt(xid, kid=None):
    from app.hrm.exit import extras as XE
    u = current_user()
    err = XE.kt_set(xid, kid, u, request.form.get("status")) if kid else XE.kt_add(xid, u, request.form)
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid) + "#kt")


@bp.route("/exits/<int:xid>/team", methods=["POST"])
@login_required
@permission_required("hrm_exit_manage")
def exit_team(xid):
    """The leaver's direct reports move to another manager."""
    from app.hrm.exit import extras as XE
    err = XE.move_team(xid, current_user(), request.form.get("manager_id"))
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid) + "#open")


@bp.route("/exits/<int:xid>/lines", methods=["POST"])
@bp.route("/exits/<int:xid>/lines/<int:lid>/delete", methods=["POST"])
@login_required
def exit_line(xid, lid=None):
    """Finance, on the open settlement step."""
    from app.hrm.exit import extras as XE
    u = current_user()
    err = XE.line_del(xid, lid, u) if lid else XE.line_add(xid, u, request.form)
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid) + "#settlement")


@bp.route("/exits/<int:xid>/items", methods=["POST"])
@login_required
def exit_item(xid):
    """Finance, on the open settlement step: one payroll item is added to the settlement or left out."""
    from app.hrm.exit import extras as XE
    err = XE.item_answer(xid, current_user(), request.form)
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid) + "#items")


@bp.route("/exits/<int:xid>/payment", methods=["POST"])
@login_required
def exit_payment(xid):
    """Payroll records the payment on its open step; the HR Manager waives or claims a debt."""
    from app.hrm.exit import extras as XE
    u = current_user()
    err = XE.record_payment(xid, u, request.form)
    flash(err or "hrm.msg.saved", "error" if err else "success")
    # Payroll reads the exit only while its step is open: once done, back to the inbox
    return redirect(url_for("hrm_exit.exit_detail", xid=xid) + "#payment" if X.detail(u, xid) else url_for("hrm.approvals"))


@bp.route("/exits/<int:xid>/settlement.pdf")
@login_required
def exit_statement(xid):
    from flask import Response
    from app.hrm.exit import extras as XE
    got = XE.statement_pdf(xid, current_user())
    if not got:
        abort(404)
    return Response(got[0], mimetype="application/pdf", headers={
        "Content-Disposition": f'inline; filename="settlement-{got[1]}.pdf"', "Cache-Control": "private, no-store"})


@bp.route("/me/exit/withdraw", methods=["POST"])
@login_required
def me_exit_withdraw():
    from app.hrm.exit import extras as XE
    err = XE.request_withdrawal(current_user(), request.form.get("reason"))
    flash(err or "hrm.exit.msg.withdraw_sent", "error" if err else "success")
    return redirect(url_for("hrm_exit.me_exit"))


@bp.route("/exits/<int:xid>/rehire", methods=["POST"])
@login_required
@permission_required("hrm_exit_manage")
def exit_rehire(xid):
    from app.hrm.exit import extras as XE
    err = XE.set_rehire(xid, current_user(), request.form.get("rehire_status"), request.form.get("note"))
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm_exit.exit_detail", xid=xid))


@bp.route("/exits/<int:xid>/experience.pdf")
@login_required
@permission_required(*_VIEW)
def exit_experience(xid):
    from flask import Response
    from app.hrm.exit import extras as XE
    got = XE.experience_pdf(xid, current_user(), lang(current_user()))
    if not got:
        abort(404)
    pdf, code = got
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'inline; filename="experience-{code}.pdf"', "Cache-Control": "private, no-store"})


@bp.route("/me/exit/survey", methods=["POST"])
@login_required
def me_exit_survey():
    from app.hrm.exit import extras as XE
    err = XE.submit_survey(current_user(), request.form)
    flash(err or "hrm.exit.msg.survey_thanks", "error" if err else "success")
    return redirect(url_for("hrm_exit.me_exit"))
    # ---- end lane J ----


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
    if not X.can_interview(user):
        abort(403)
    from app.hrm.exit import extras as XE        # lane J: aggregated, suppressed below 3 answers
    return render_template("hrm/exit/insights.html", d=X.insights(user, lang(user)), sv=XE.survey_insights(user),
                           questions=XE.QUESTIONS, active="hrm_exits")

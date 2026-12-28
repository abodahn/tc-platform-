"""HR lane A: P2.4 job change (transfer / promotion / salary) at /hr/changes."""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm import contracts as k
from app.hrm.changes import services as CH
from app.hrm.core import services as S
from app.hrm.er.services import raise_holds
from app.routes.hrm_core import lang, wf_panel
from app.security import user_has_permission

bp = Blueprint("hrm_changes", __name__, url_prefix="/hr")


@bp.route("/changes")
@login_required
def changes():
    user = current_user()
    f = {k: request.args.get(k, "") for k in ("status", "kind", "q")}
    return render_template("hrm/changes/list.html", rows=CH.listing(user, f, lang(user)), f=f,
                           can_new=user_has_permission(user, "hrm_changes_manage") or S.has_team(user),
                           statuses=CH.STATUSES, active="hrm_changes")


@bp.route("/changes/allowances", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def allowances():
    """The short list of fixed allowances a pay change may set (names only, never amounts)."""
    user = current_user()
    if request.method == "POST":
        err = CH.save_allowance(user, request.form)
        flash(err or "hrm.msg.saved", "error" if err else "success")
        return redirect(url_for("hrm_changes.allowances"))
    conn = get_db()
    try:
        rows = list(k.allowances(conn).values())
    finally:
        conn.close()
    return render_template("hrm/changes/allowances.html", rows=rows, active="hrm_changes")


@bp.route("/changes/new", methods=["GET", "POST"])
@login_required
def change_new():
    user = current_user()
    emp_id = request.values.get("employee_id", type=int)
    conn = get_db()
    try:
        emp = S.get_employee(conn, emp_id, lang(user)) if emp_id else None
        allowed = CH.can_request(user, emp, conn) if emp else (
            user_has_permission(user, "hrm_changes_manage") or S.has_team(user))
        fields = CH.pay_fields(conn, emp["id"], S.today(), lang(user)) if emp else []
        paid = conn.execute("SELECT MAX(period) AS p FROM hrm_pay_periods WHERE status IN ('locked','paid')").fetchone()["p"]
        rating = None
        if emp and allowed:             # shown only to somebody who may open that review; information, no formula
            from app.hrm.perf import services as PF
            if PF.is_manager_of(conn, user, emp["id"]) or PF.hr_scope(conn, user, emp["id"]):
                rating = PF.last_shared_rating(conn, [emp["id"]]).get(emp["id"])
        hold = raise_holds(conn, {emp["id"]}).get(emp["id"]) if emp and allowed else None
    finally:
        conn.close()
    if not allowed:
        abort(403)
    if request.method == "POST":
        cid, err = CH.create(user, request.form)
        if err:
            flash(err, "error")
        else:
            flash("hrm.chg.msg.created", "success")
            return redirect(url_for("hrm_changes.change", cid=cid))
    # picking the employee: HR sees everyone in scope, a manager only their team
    choices = []
    if not emp:
        choices = S.list_employees(user, {"status": "active"}, lang(user), limit=20000)[0] \
            if user_has_permission(user, "hrm_changes_manage") else S.team(user, lang(user))
        me = S.my_employee_id(user)
        choices = [c for c in choices if c["id"] != me and c["status"] == "active"]
    return render_template("hrm/changes/new.html", emp=emp, hold=hold, choices=choices, opts=S.org_options(lang(user)),
                           form=request.form, kinds=CH.KINDS, amounts=user_has_permission(user, "hrm_pay_amounts_view"),
                           threshold=S.setting("p24_fm_threshold_pct", ""), fields=fields, paid=paid,
                           active="hrm_changes",
                           last_rating=rating, lang=lang(user))


@bp.route("/changes/<int:cid>")
@login_required
def change(cid):
    user = current_user()
    ch = CH.detail(user, cid, lang(user))
    if not ch:
        abort(404)
    return render_template("hrm/changes/detail.html", ch=ch, dims=CH.DIMS, panel=wf_panel(user, ch["wf_instance_id"]),
                           active="hrm_changes")


@bp.route("/changes/<int:cid>/edit", methods=["POST"])
@login_required
def change_edit(cid):
    err = CH.amend(current_user(), cid, request.form)
    flash(err or "hrm.chg.msg.amended", "error" if err else "success")
    return redirect(url_for("hrm_changes.change", cid=cid))


@bp.route("/changes/<int:cid>/cancel", methods=["POST"])
@login_required
def change_cancel(cid):
    err = CH.withdraw(current_user(), cid, request.form.get("reason"))
    flash(err or "hrm.chg.msg.withdrawn", "error" if err else "success")
    return redirect(url_for("hrm_changes.change", cid=cid))


@bp.route("/changes/<int:cid>/letter.pdf")
@login_required
def change_letter(cid):
    user = current_user()
    ch = CH.detail(user, cid, lang(user), letter=True)      # the employee gets their own letter
    if not ch or ch["status"] not in ("approved", "applied"):
        abort(404)
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_change_letter", f"{ch['emp']['employee_code']}: {ch.get('letter_no') or cid}")
        conn.commit()
    finally:
        conn.close()
    return Response(CH.letter_pdf(ch, ch["show_amounts"]), mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="change-{cid}.pdf"'})

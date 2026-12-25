"""HR lane F — expense claims.

  /hr/me/expenses            GET/POST   my claims + a new draft
  /hr/me/expenses/<id>       GET        my claim: lines + receipts (draft), submit, withdraw, copy
  POST /hr/me/expenses/<id>/lines | lines/<lid>/remove | lines/<lid>/receipt | submit | withdraw | copy | delete
  /hr/expenses/queue                    direct manager (my reports) / HR + Finance (all in scope); summary
  /hr/expenses/queue.csv  /hr/expenses/payment-list.csv     hrm_data_export, audited
  /hr/expenses/<id>                     approver / Finance view: approve, reject, settle
  POST /hr/expenses/<id>/act/<task> | payroll | paid
  /hr/expenses/<id>/receipts/<rid>      the receipt file (in-app viewer with ?view=1)
  /hr/expenses/categories   GET/POST    categories and their per-line limits
"""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db, log_audit
from app.hrm.comp.common import can, masker, wf_error, wf_panel
from app.hrm.expenses import services as X

bp = Blueprint("hrm_expenses", __name__, url_prefix="/hr")


def _lang(user):
    return (user or {}).get("lang_pref") or "en"


def _done(err, ok="hrm.exp.msg.saved"):
    flash(err or ok, "error" if err else "success")


def _claim_page(cid, own):
    user = current_user()
    c = X.detail(user, cid)
    if c and not own and c["level"] == "self":
        return redirect(url_for("hrm_expenses.my_claim", cid=cid))
    if not c or (own and c["level"] != "self"):
        abort(404)
    conn = get_db()
    try:
        cats = X.categories(conn, active_only=True)
        periods = X.open_periods(conn) if can(user, "hrm_exp_manage") else []
    finally:
        conn.close()
    return render_template("hrm/expenses/claim.html", c=c, own=own, cats=cats, periods=periods,
                           panel=wf_panel(user, c["wf_instance_id"]), today=X.today(), lang=_lang(user),
                           can_settle=can(user, "hrm_exp_manage") and c["level"] == "hr",
                           money=masker(True), active="hrm_me_expenses" if own else _active(user))


def _active(user):
    return "hrm_exp_queue" if can(user, X.VIEW) else "hrm_exp_team"


@bp.route("/me/expenses", methods=["GET", "POST"])
@login_required
@permission_required("hrm_self")
def mine():
    user = current_user()
    if request.method == "POST":
        cid, err = X.create(user, request.form)
        _done(err, "hrm.exp.msg.created")
        return redirect(url_for("hrm_expenses.my_claim", cid=cid) if cid else url_for("hrm_expenses.mine"))
    rows = X.mine(user)
    if rows is None:
        return render_template("hrm/core/not_linked.html", active="hrm_me_expenses")
    return render_template("hrm/expenses/mine.html", rows=rows, money=masker(True), lang=_lang(user),
                           active="hrm_me_expenses")


@bp.route("/me/expenses/<int:cid>")
@login_required
@permission_required("hrm_self")
def my_claim(cid):
    return _claim_page(cid, own=True)


@bp.route("/me/expenses/<int:cid>/lines", methods=["POST"])
@login_required
@permission_required("hrm_self")
def line_add(cid):
    _done(X.add_line(current_user(), cid, request.form, request.files.get("receipt"))[1], "hrm.exp.msg.line_added")
    return redirect(url_for("hrm_expenses.my_claim", cid=cid))


@bp.route("/me/expenses/<int:cid>/lines/<int:lid>/remove", methods=["POST"])
@login_required
@permission_required("hrm_self")
def line_remove(cid, lid):
    _done(X.remove_line(current_user(), cid, lid)[1], "hrm.exp.msg.line_removed")
    return redirect(url_for("hrm_expenses.my_claim", cid=cid))


@bp.route("/me/expenses/<int:cid>/lines/<int:lid>/receipt", methods=["POST"])
@login_required
@permission_required("hrm_self")
def line_receipt(cid, lid):
    _done(X.attach_receipt(current_user(), cid, lid, request.files.get("receipt"))[1], "hrm.exp.msg.receipt")
    return redirect(url_for("hrm_expenses.my_claim", cid=cid))


@bp.route("/me/expenses/<int:cid>/<any(submit, withdraw, copy, delete):verb>", methods=["POST"])
@login_required
@permission_required("hrm_self")
def my_verb(cid, verb):
    user = current_user()
    if verb == "submit":
        _done(X.submit(user, cid), "hrm.exp.msg.submitted")
    elif verb == "withdraw":
        _done(X.withdraw(user, cid), "hrm.exp.msg.withdrawn")
    elif verb == "copy":
        new, err = X.copy_rejected(user, cid)
        _done(err, "hrm.exp.msg.copied")
        if new:
            return redirect(url_for("hrm_expenses.my_claim", cid=new))
    else:
        err = X.delete_draft(user, cid)[1]
        _done(err, "hrm.exp.msg.deleted")
        if not err:
            return redirect(url_for("hrm_expenses.mine"))
    return redirect(url_for("hrm_expenses.my_claim", cid=cid))


@bp.route("/expenses/queue")
@login_required
@permission_required(*X.VIEW, "hrm_self")
def queue():
    user = current_user()
    f = {k: request.args.get(k, "") for k in ("status", "q")}
    all_rows = X.queue(user, {"q": f["q"]})
    rows = [r for r in all_rows if not f["status"] or r["status"] == f["status"]]
    return render_template("hrm/expenses/queue.html", rows=rows, flt=f, summary=X.summarize(all_rows),
                           statuses=X.STATUSES, is_hr=can(user, X.VIEW), lang=_lang(user),
                           can_export=can(user, "hrm_data_export") and can(user, X.VIEW),
                           can_settle=can(user, "hrm_exp_manage"), money=masker(True), active=_active(user))


def _csv(name, head_rows, action):
    user = current_user()
    if not (can(user, "hrm_data_export") and can(user, X.VIEW)):
        abort(403)
    head, rows = head_rows
    try:
        log_audit(user["username"], action, f"{len(rows)} rows")
    except Exception:
        pass
    return Response(X.to_csv(head, rows), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}",
                             "Cache-Control": "private, no-store"})


@bp.route("/expenses/queue.csv")
@login_required
@permission_required("hrm_data_export")
def queue_csv():
    return _csv("expense_claims.csv", X.export_rows(current_user(), {k: request.args.get(k, "") for k in
                                                                       ("status", "q")}), "hrm_exp_export")


@bp.route("/expenses/payment-list.csv")
@login_required
@permission_required("hrm_data_export")
def payment_csv():
    return _csv("expense_payment_list.csv", X.payment_list(current_user()), "hrm_exp_payment_list")


@bp.route("/expenses/<int:cid>")
@login_required
@permission_required(*X.VIEW, "hrm_self")
def claim(cid):
    return _claim_page(cid, own=False)


@bp.route("/expenses/<int:cid>/act/<int:task_id>", methods=["POST"])
@login_required
def claim_act(cid, task_id):
    err = X.act(current_user(), cid, task_id, request.form.get("decision"), request.form.get("reason"))
    _done(wf_error(err) if err else None,
          "hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected")
    return redirect(url_for("hrm_expenses.claim", cid=cid))


@bp.route("/expenses/<int:cid>/<any(payroll, paid):verb>", methods=["POST"])
@login_required
@permission_required("hrm_exp_manage")
def settle(cid, verb):
    user = current_user()
    if verb == "payroll":
        aid, err = X.send_to_payroll(user, cid, request.form.get("period"))
        _done(err, "hrm.exp.msg.to_payroll" if aid else "hrm.exp.msg.paid")    # no adjustment: the advance covered it
    else:
        _done(X.mark_paid(user, cid, request.form.get("note"))[1], "hrm.exp.msg.paid")
    return redirect(url_for("hrm_expenses.claim", cid=cid))


@bp.route("/expenses/<int:cid>/receipts/<int:rid>")
@login_required
def receipt_file(cid, rid):
    got = X.receipt(current_user(), cid, rid)
    if not got:
        abort(404)
    from app.services.file_view import file_response
    name, mime, raw = got
    return file_response(raw, mime, name)


@bp.route("/expenses/categories", methods=["GET", "POST"])
@login_required
@permission_required(*X.VIEW)
def categories():
    user = current_user()
    if request.method == "POST":
        _done(X.save_category(user, request.form.get("id", type=int) or 0, request.form)[1])
        return redirect(url_for("hrm_expenses.categories"))
    conn = get_db()
    try:
        cats = X.categories(conn)
    finally:
        conn.close()
    return render_template("hrm/expenses/categories.html", cats=cats, can_manage=can(user, "hrm_exp_manage"),
                           lang=_lang(user), money=masker(True), today=X.today(), active="hrm_exp_cats")

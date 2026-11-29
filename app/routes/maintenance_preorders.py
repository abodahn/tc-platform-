"""
Suggested pre-orders page (/maintenance/pre-orders) on the maintenance blueprint
(imported once at the end of app/routes/maintenance.py). The engine is
app/maintenance/preorders.py; this file only checks permissions and parses forms.

View: maint_approve (the maintenance approver). Creating the draft PR also needs
proc_create — the draft is the clicking user's own request in Procurement, so
someone who cannot raise PRs there cannot raise one from here either.
No amounts are shown on this page (quantities only), so money views are untouched.
"""
from flask import abort, flash, redirect, render_template, request, url_for

from app.auth import login_required
from app.db import get_db
from app.maintenance import preorders as po
from app.routes.maintenance import bp, _can, _lang, _require, _u


def _picks():
    """[(machine_id, spare_id, qty)] from the ticked rows; qty from its own input."""
    out = []
    for raw in request.form.getlist("pick"):
        mid, _, sid = raw.partition(":")
        if not (mid.isdigit() and sid.isdigit()):
            continue
        try:
            qty = float(request.form.get(f"qty_{mid}_{sid}") or 0)
        except ValueError:
            qty = 0
        out.append((int(mid), int(sid), qty))
    return out


@bp.route("/pre-orders")
@login_required
def preorders():
    _require("maint_approve")
    conn = get_db()
    try:
        data = po.suggestions(conn)
    finally:
        conn.close()
    from app.approvals.guide import t as _t
    lang = _lang()
    return render_template("maintenance/preorders.html", data=data,
                           can_draft=_can("proc_create"), pp_t=lambda k: _t(lang, k),
                           active="maint_preorders")


@bp.route("/pre-orders/act", methods=["POST"])
@login_required
def preorders_act():
    _require("maint_approve")
    do = request.form.get("do")
    picks = _picks()
    if not picks:
        flash("pp.flash_none", "error")
        return redirect(url_for("maintenance.preorders"))
    conn = get_db()
    try:
        if do == "draft":
            if not _can("proc_create"):
                abort(403)
            pr_id, pr_no = po.create_draft(conn, picks, _u())
            if not pr_id:
                flash("pp.flash_none", "error")
                return redirect(url_for("maintenance.preorders"))
            flash("pp.flash_draft", "success")
            return redirect(url_for("approvals.detail", pr_id=pr_id))
        if do in ("snooze", "dismiss"):
            po.hide(conn, [(m, s) for m, s, _q in picks], do, _u())
            flash("pp.flash_" + do, "success")
            return redirect(url_for("maintenance.preorders"))
    finally:
        conn.close()
    abort(400)

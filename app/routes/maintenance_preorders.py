"""
Suggested pre-orders page (/maintenance/pre-orders) on the maintenance blueprint
(imported once at the end of app/routes/maintenance.py). The engine is
app/maintenance/preorders.py; this file only checks permissions and parses forms.

View and act: preorders.can_review (maint_approve AND maint_manage — the
maintenance / factory managers; maint_approve alone also reaches storekeepers and
production managers). Creating the draft PR also needs proc_create — the draft is
the clicking user's own request in Procurement, so someone who cannot raise PRs
there cannot raise one from here either.
No amounts are shown on this page (quantities only), so money views are untouched.
"""
import re

from flask import abort, flash, redirect, render_template, request, url_for

from app.auth import login_required
from app.db import get_db
from app.maintenance import preorders as po
from app.routes.maintenance import bp, _can, _lang, _u

_ID = re.compile(r"[0-9]{1,9}")


def _require_review():
    if not po.can_review(_u()):
        abort(403)


def _picks():
    """[(machine_id, spare_id, qty)] from the ticked rows; qty from its own input.
    Anything that is not two plain ids is dropped, never a 500."""
    out = []
    for raw in request.form.getlist("pick"):
        mid, _, sid = raw.partition(":")
        if not (_ID.fullmatch(mid) and _ID.fullmatch(sid)):
            continue
        try:
            qty = float(request.form.get(f"qty_{mid}_{sid}") or 0)
        except ValueError:
            qty = 0
        out.append((int(mid), int(sid), qty if qty == qty else 0))   # NaN -> 0
    return out


@bp.route("/pre-orders")
@login_required
def preorders():
    _require_review()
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
    _require_review()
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
        if do in ("snooze", "dismiss", "restore"):
            n = po.hide(conn, [(m, s) for m, s, _q in picks], do, _u())
            flash("pp.flash_" + do if n else "pp.flash_none", "success" if n else "error")
            return redirect(url_for("maintenance.preorders"))
    finally:
        conn.close()
    abort(400)

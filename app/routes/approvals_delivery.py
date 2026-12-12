"""
TC Platform — delivery follow-up routes on the procurement blueprint: the
buyer's promised date per purchase order, the open-orders / late-deliveries
list, and cancelling ONE supplier's order on a split request.

Registered on approvals.bp (imported at the very end of app/routes/approvals.py),
so every URL lives under /procurement and every message leaves through the same
translating flash().
"""
from flask import jsonify, render_template, request, redirect, url_for

from app.auth import login_required, permission_required, user_can
from app.approvals import delivery as dl
from app.approvals import otw
from app.routes.approvals import bp, flash, _u, _ip


@bp.app_template_global()
def delivery_today():
    return dl._today().isoformat()


@bp.app_template_global()
def delivery_late():
    """{pr_id: {"days", "promised"}} for every request still owed goods."""
    try:
        return dl.late_map()
    except Exception:                                        # noqa: BLE001
        return {}


@bp.app_template_global()
def delivery_pos(pr_id):
    """Per-order delivery state for the request page."""
    try:
        return dl.po_states(pr_id, is_admin=user_can("proc_admin"))
    except Exception:                                        # noqa: BLE001
        return []


@bp.app_template_global()
def delivery_dead(pr_id):
    """Line ids of a supplier's order cancelled alone: not receivable."""
    from app.db import get_db
    conn = get_db()
    try:
        return dl.cancelled_item_ids(conn, pr_id)
    except Exception:                                        # noqa: BLE001
        return set()
    finally:
        conn.close()


_PROMISE_ERR = {
    "bad_date": "Enter the promised delivery date as a valid date.",
    "not_found": "That purchase order no longer exists.",
    "po_cancelled": "That purchase order is cancelled.",
    "not_open": "This request is no longer waiting for delivery.",
}

_CANCEL_ERR = {
    "reason_required": "Write why this purchase order is being cancelled.",
    "not_found": "That purchase order no longer exists.",
    "not_split": "This request has only one purchase order — cancel the request itself instead.",
    "already_cancelled": "This purchase order is already cancelled.",
    "not_cancellable": "Only an order that is still waiting for delivery can be cancelled.",
    "already_received": "Goods were already received or returned against this order, so it "
                        "cannot be cancelled. Close the request short instead.",
    "has_payments": "Money was already invoiced or paid against this order, so it cannot be "
                    "cancelled.",
    "needs_admin": "This is the last open order on the request, so cancelling it cancels the "
                   "whole request — only an administrator can do that.",
}

_CANCEL_OK = {
    "cancelled": "Purchase order cancelled.",
    "emailed": "Purchase order cancelled and the cancellation emailed to the supplier.",
    "no_smtp": "Purchase order cancelled. The cancellation email was not sent — email "
               "(SMTP) is not set up on this server, so tell the supplier yourself.",
    "no_email": "Purchase order cancelled. The supplier has no email address on file, so "
                "tell them yourself.",
    "send_failed": "Purchase order cancelled, but the cancellation email could not be sent — "
                   "tell the supplier yourself.",
}


def _back(pr_id):
    return redirect(url_for("approvals.detail", pr_id=pr_id) if pr_id
                    else url_for("approvals.deliveries"))


@bp.route("/po/<int:po_id>/promised", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def po_promised(po_id):
    ok, code, pr_id = dl.set_promised(po_id, request.form.get("promised_date"), _u(), ip=_ip())
    if ok:
        flash("Promised delivery date saved.", "success")
    else:
        flash(_PROMISE_ERR.get(code, "That purchase order no longer exists."), "error")
    return _back(pr_id)


@bp.route("/po/<int:po_id>/cancel", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def po_cancel(po_id):
    ok, code, pr_id = dl.cancel_po(po_id, request.form.get("reason"), _u(), ip=_ip(),
                                   email_vendor=request.form.get("email_vendor") == "1",
                                   is_admin=user_can("proc_admin"))
    if ok:
        flash(_CANCEL_OK.get(code, "Purchase order cancelled."),
              "success" if code in ("cancelled", "emailed") else "warning")
    else:
        flash(_CANCEL_ERR.get(code, "That purchase order no longer exists."), "error")
    return _back(pr_id)


def _delivery_rows():
    """(late_only, rows, n_late) for the viewer. Open to everyone with procurement
    view (owner 2026-12-08), scoped like the request list and On the way: a plain
    requester sees the orders they raised."""
    late_only = request.args.get("late") == "1"
    from app.db import get_db
    conn = get_db()
    try:
        rows = dl.open_orders(conn)
    finally:
        conn.close()
    own = otw._own_only(_u())
    if own is not None:
        rows = [r for r in rows if (r.get("requester") or "") == own]
    n_late = sum(1 for r in rows if r["days_late"] > 0)
    if late_only:
        rows = [r for r in rows if r["days_late"] > 0]
    return late_only, rows, n_late


@bp.route("/deliveries.xlsx")
@login_required
@permission_required("proc_view")
def deliveries_xlsx():
    """The list on screen (same scope, same Late-only filter) as a workbook. No
    money, like the page."""
    import io
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from app.services.file_view import file_response
    from app.approvals import xlsx as xlsxgen
    late_only, rows, _n = _delivery_rows()
    cols = ["Request", "PO", "Title", "Department", "Vendor", "ETA",
            "Promised delivery", "Days late", "Status"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Late deliveries" if late_only else "Open orders"
    ws.append(cols)
    for r in rows:
        ws.append([r.get("pr_no"), r.get("po_no"), r.get("title"), r.get("department"),
                   r.get("vendor") or r.get("head_vendor"), r.get("eta"),
                   r.get("promised_date"), r["days_late"] or None,
                   (r.get("pr_status") or "").replace("_", " ").title()])
    # every order's lines, one row each (owner 2026-12-09)
    it = wb.create_sheet("Items")
    it.append(["Request", "PO", "Department", "Vendor", "Item", "Description", "Unit",
               "Qty", "Received", "Outstanding", "ETA", "Promised delivery", "Days late"])
    for r in rows:
        for i in r.get("lines") or []:
            qty, got = float(i.get("qty") or 0), float(i.get("received_qty") or 0)
            it.append([r.get("pr_no"), r.get("po_no"), r.get("department"),
                       i.get("vendor") or r.get("vendor") or r.get("head_vendor"),
                       i.get("item"), i.get("description"), i.get("unit"), qty, got,
                       max(round(qty - got, 6), 0), (str(i.get("eta") or "")[:10] or r.get("eta")),
                       r.get("promised_date"), r["days_late"] or None])
    for sh in (ws, it):
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.freeze_panes = "A2"
        for i, col in enumerate(sh.iter_cols(), start=1):
            longest = max(len(str(c.value or "")) for c in col)
            sh.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 42)
        sh.auto_filter.ref = sh.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return file_response(buf.getvalue(), xlsxgen.MIME,
                         "late_deliveries.xlsx" if late_only else "open_orders.xlsx")


@bp.route("/deliveries")
@login_required
@permission_required("proc_view")
def deliveries():
    late_only, rows, n_late = _delivery_rows()
    from app.approvals.guide import t
    buyer = user_can("proc_purchasing")
    # the store reaches this page from its own "Receiving" entry; light that one
    return render_template("approvals/deliveries.html",
                           active="proc_deliveries" if buyer or not user_can("proc_receive") else "wh_receiving",
                           rows=rows, late_only=late_only, n_late=n_late,
                           can_receive=buyer or user_can("proc_receive"),   # the request page's rule
                           page_title=t((_u() or {}).get("lang_pref") or "en",
                                        "proc.delivery.list_title"))


def _otw_args():
    q = (request.args.get("q") or "").strip()[:100]
    f = "late" if request.args.get("late") == "1" else request.args.get("f", "")
    return q, (f if f in otw.FILTERS else "")


@bp.route("/on-the-way")
@login_required
@permission_required("proc_view")
def on_the_way():
    """The team's On the way dashboard: every open order, its journey and its
    expected arrival. Scoped like the request list (a plain requester: own only)."""
    q, f = _otw_args()
    from app.approvals.guide import t
    lang = (_u() or {}).get("lang_pref") or "en"
    return render_template("approvals/on_the_way.html", active="proc_on_the_way",
                           v=otw.board(_u(), q=q, f=f), q=q, f=f, lang=lang, T=t,
                           can_purchasing=user_can("proc_purchasing"),
                           # the request page's rule (detail: can_receive)
                           can_receive=user_can("proc_purchasing") or user_can("proc_receive"),
                           page_title=t(lang, "otw.title"))


@bp.route("/on-the-way.json")
@login_required
@permission_required("proc_view")
def on_the_way_json():
    """The dashboard's counters for its 60-second refresh; same scope as the page."""
    v = otw.board(_u())
    return jsonify(counts=v["counts"])

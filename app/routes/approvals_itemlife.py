"""
TC Platform — item life cycle routes on the procurement blueprint (imported at
the very end of app/routes/approvals.py): the Item history page + its Excel,
and the two helpers of the new-request form ("requested before" hint and the
"request again" chips). Logic and gating live in app/approvals/item_life.py.
"""
import io

from flask import jsonify, render_template, request, url_for

from app.auth import login_required, permission_required, user_can
from app.db import get_db
from app.approvals import item_life as IL
from app.approvals import services as svc
from app.routes.approvals import bp, _u


def _key():
    """(key for item_life.history, the text shown back in the search box)."""
    q = (request.args.get("q") or "").strip()[:200]
    iid = request.args.get("item_id", type=int)
    return (iid or q or None), q


def _life():
    key, q = _key()
    if not key:
        return q, None
    conn = get_db()
    try:
        return q, IL.for_user(conn, _u(), key)
    finally:
        conn.close()


@bp.route("/item-life")
@login_required
@permission_required("proc_view")
def item_life():
    q, h = _life()
    matches = svc.search_items(q)[0] if q and not request.args.get("item_id") else []
    from app.approvals.guide import t
    return render_template("approvals/item_life.html", active="proc_itemlife", q=q, h=h,
                           matches=matches,
                           page_title=t((_u() or {}).get("lang_pref") or "en", "proc.itemlife.title"))


@bp.route("/item-life.xlsx")
@login_required
@permission_required("proc_view")
def item_life_xlsx():
    """The rows on screen, same gating: masked rows stay masked, a price column
    only when this viewer may see at least one price (never for the store)."""
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from app.services.file_view import file_response
    from app.services.reports import _cell
    from app.timefmt import local
    from app.approvals import xlsx as xlsxgen
    _q, h = _life()
    rows = (h or {}).get("rows") or []
    money = any(r["money"] for r in rows)
    cols = ["Date", "Request", "Requester", "Department", "Item", "Qty", "Unit", "Status",
            "Supplier", "PO", "PO date", "Received", "Received date", "Lead time (days)"]
    if money:
        cols += ["Unit price", "Currency"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Item history"
    ws.append(cols)
    for r in rows:
        line = [r["date"], r["pr_no"], r["requester_name"] or r["requester"], r["department"],
                r["item"], r["qty_req"], r["unit"], (r["status"] or "").replace("_", " ").title(),
                r["supplier"], r["po_no"], local(r["po_date"], 10) or None,
                float(r["received_qty"] or 0), local(r["recv_date"], 10) or None, r["lead_days"]]
        if not r["visible"]:          # the page's rule: date / department / qty / status only
            line = [x if i in (0, 3, 4, 5, 6, 7) else None for i, x in enumerate(line)]
        if money:
            line += [r["price"], r["currency"] if r["price"] is not None else None]
        ws.append([_cell(x) for x in line])
    for c in ws[1]:
        c.font = Font(bold=True)
    if money:
        for c in ws[get_column_letter(len(cols) - 1)][1:]:
            c.number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    for i, col in enumerate(ws.iter_cols(), start=1):
        longest = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 42)
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return file_response(buf.getvalue(), xlsxgen.MIME, "item_history.xlsx")


@bp.route("/api/item-seen")
@login_required
@permission_required("proc_create")
def api_item_seen():
    """"Requested before" hint for ONE line of the request form. Request numbers
    only of requests this user may open; a price only for a full money view."""
    a = request.args
    key = a.get("item_id", type=int) or (a.get("item") or "").strip()[:200]
    if not key:
        return jsonify({"times": 0, "open": []})
    conn = get_db()
    try:
        h = IL.for_user(conn, _u(), key, exclude_pr_id=a.get("exclude", type=int))
    finally:
        conn.close()
    s, last = h["summary"], h["summary"]["last"]
    out = {"times": s["times"], "lead_avg": s["lead_avg"],
           "last": last and {"date": last["date"], "qty": last["qty_req"], "unit": last["unit"]},
           "open": [{"pr_no": o["pr_no"], "status": o["status"]} for o in s["open"]][:3],
           "url": (url_for("approvals.item_life", item_id=key) if isinstance(key, int)
                   else url_for("approvals.item_life", q=key)) if user_can("proc_view") else ""}
    if h["money"] and s.get("last_price"):
        out.update(price=s["last_price"], currency=s["last_currency"], supplier=s["last_supplier"])
    return jsonify(out)


@bp.route("/api/my-items")
@login_required
@permission_required("proc_create")
def api_my_items():
    """"Request again": the user's own recent lines. No price, no other people."""
    from app.approvals import fuzzy as fz
    fz.warm_async()          # the form just opened: get the spelling caches ready for its hints
    conn = get_db()
    try:
        return jsonify({"items": IL.my_items(conn, (_u() or {}).get("username"))})
    finally:
        conn.close()

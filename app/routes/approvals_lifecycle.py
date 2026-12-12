"""
TC Platform — "PR vs PO" routes on the procurement blueprint: every order number's
life cycle, request against order (app/approvals/lifecycle.py).

Registered on approvals.bp (imported at the end of app/routes/approvals.py), so the
requester-scope guard there already 404s /pr-vs-po/<pr_id> for a request the
reader may not open; the list is scoped the same way (otw._own_only).
"""
import io

from flask import abort, render_template, request

from app.auth import login_required, permission_required
from app.approvals import lifecycle as LC
from app.approvals import services as svc
from app.routes.approvals import bp, _u


def _lang():
    return (_u() or {}).get("lang_pref") or "en"


@bp.route("/pr-vs-po")
@login_required
@permission_required("proc_view")
def pr_vs_po():
    from app.approvals.guide import t
    v = LC.report(_u(), request.args)
    return render_template("approvals/pr_vs_po.html", active="proc_prpo", v=v,
                           xlsx_args={k: x for k, x in v["f"].items() if x},
                           page_title=t(_lang(), "proc.prpo.nav"))


@bp.route("/pr-vs-po/<int:pr_id>")
@login_required
@permission_required("proc_view")
def pr_vs_po_detail(pr_id):
    user = _u()
    r = LC.detail(user, pr_id, _lang())
    if not r or not svc.can_view_pr(user, r["_pr"]):
        abort(404)
    from app.approvals.guide import t
    return render_template("approvals/pr_vs_po_detail.html", active="proc_prpo", r=r,
                           T=lambda k: t(_lang(), k),   # phone-card labels
                           page_title="%s · %s" % (r["pr_no"], t(_lang(), "proc.prpo.nav")))


def _cell(v):
    from app.services.reports import _cell as c
    return c(v)


def _day(ts):
    from app.timefmt import local
    return local(ts, 10, clt=False) or None


@bp.route("/pr-vs-po.xlsx")
@login_required
@permission_required("proc_view")
def pr_vs_po_xlsx():
    """The list on screen (same filters, same scope) as three sheets. A money
    column exists only when at least one row may show it; rows without the
    level leave it empty. Price-blind readers get no money column at all."""
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from app.services.file_view import file_response
    from app.approvals import xlsx as xlsxgen
    from app.timefmt import local
    user = _u()
    v = LC.report(user, request.args)
    rows = v["rows"]
    own_m, full_m = v["any_money"], v["any_full"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders"
    head = ["PR", "Title", "Department", "Requester", "PR date", "Approved", "Days to approve",
            "PO", "PO date", "Days approved to PO", "Suppliers", "ETA", "Promised", "Received",
            "Days PO to received", "Total cycle days", "Qty requested", "Qty ordered",
            "Qty received", "Qty rejected", "Status", "Days late"]
    if own_m:
        head += ["Currency", "Estimated value", "PO value", "Variance PO vs estimate"]
    if full_m:
        head += ["Invoiced", "Paid", "Outstanding"]
    ws.append(head)
    money_cols = set()

    def d1(x):
        return None if x is None else round(x, 1)
    for r in rows:
        row = [r["pr_no"], r["title"], r["department"], r["requester_name"], r["pr_date"],
               _day(r["approved_at"]), d1(r["d_approve"]), ", ".join(r["po_nos"]), _day(r["po_at"]),
               d1(r["d_po"]), ", ".join(r["suppliers"]), r["eta"], r["promised"], _day(r["received_at"]),
               d1(r["d_recv"]), d1(r["d_total"]), r["qty_req"], r["qty_ord"], r["qty_rcv"],
               r["qty_rej"], (r["status"] or "").replace("_", " ").title(), r["late"] or None]
        if own_m:
            show = bool(r["money"])
            row += [r["currency"] if show else None] + [r[k] if show else None
                                                        for k in ("est", "po_value", "variance")]
        if full_m:
            show = r["money"] == "full"
            row += [r[k] if show else None for k in ("invoiced", "paid", "outstanding")]
        ws.append([_cell(x) for x in row])
    if own_m:
        money_cols |= {"Estimated value", "PO value", "Variance PO vs estimate", "Invoiced", "Paid",
                       "Outstanding", "Est. unit price", "PO unit price", "Line value"}
    li = wb.create_sheet("Lines")
    lh = ["PR", "PO", "Supplier", "Item", "Description", "Unit", "PR qty", "PO qty", "Received",
          "Rejected", "Outstanding", "ETA"]
    if own_m:
        lh += ["Currency", "Est. unit price", "PO unit price", "Line value"]
    li.append(lh)
    for r in rows:
        for ln in r["lines"]:
            row = [r["pr_no"], ln["po_no"], ln["supplier"], ln["item"], ln["description"], ln["unit"],
                   ln["req_qty"], ln["po_qty"], ln["rcv_qty"], ln["rej_qty"], ln["out_qty"], ln["eta"]]
            if own_m:
                show = bool(r["money"])
                row += [r["currency"] if show else None] + [ln[k] if show else None
                                                            for k in ("est_unit", "po_unit", "value")]
            li.append([_cell(x) for x in row])
    tl = wb.create_sheet("Timeline")
    tl.append(["PR", "#", "Stage", "Step", "Who", "When (CLT)", "Hours since previous", "Document",
               "Accepted", "Rejected"] + (["Amount", "Currency"] if full_m else []))
    from app.db import get_db
    conn = get_db()
    try:
        events = LC.timeline(conn, rows, "en")
    finally:
        conn.close()
    for r in rows:
        for e in events.get(r["id"], []):
            row = [r["pr_no"], e["n"], e.get("stage") or "", e["key"].replace("_", " ").capitalize(),
                   e.get("who"), local(e["at"], 16), None if e["since_h"] is None else round(e["since_h"], 1),
                   e.get("doc"), e.get("acc"), e.get("rej")]
            if full_m:
                row += [e.get("amount"), e.get("currency") if e.get("amount") is not None else None]
            tl.append([_cell(x) for x in row])
    for sh in (ws, li, tl):
        for c in sh[1]:
            c.font = Font(bold=True)
            if c.value in money_cols or c.value == "Amount":
                for cell in sh[get_column_letter(c.column)][1:]:
                    cell.number_format = xlsxgen.MONEY
        sh.freeze_panes = "A2"
        for i, col in enumerate(sh.iter_cols(), start=1):
            longest = max(len(str(c.value or "")) for c in col)
            sh.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 42)
        sh.auto_filter.ref = sh.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return file_response(buf.getvalue(), xlsxgen.MIME, "pr_vs_po.xlsx")

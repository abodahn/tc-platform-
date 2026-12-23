"""
TC Platform — Procurement & Approvals blueprint (thin controllers).

Digital Purchase Request lifecycle: raise -> route through the threshold-driven
approval ladder -> each approver stamps their digital signature -> auto-generate
the Purchase Order. Every page requires auth + the right procurement permission;
approval actions are additionally gated by the per-stage authority check.
"""
import base64
import io
import math
import re
import time

from flask import (Blueprint, render_template, request, redirect, url_for,
                   abort, jsonify, send_file, current_app)
from flask import flash as _flask_flash

from app.services.file_view import file_response
from app.auth import login_required, permission_required, current_user, user_can, price_blind
# Module scope on purpose. This module used to import get_db inside each
# function that needed it, and twice a helper called it without that line: the
# NameError went into a bare `except` and the feature silently reported
# "nothing to show". One import here is the fix that a third caller cannot undo.
from app.db import get_db
from app.approvals.messages import translate as _translate_msg


def _code(msg):
    """The bare refusal code, without the detail a colon may carry."""
    return str(msg or "").split(":", 1)[0].strip()


def flash(message, category="message"):
    """Flash a message in the reader's own language.

    Every message in this module leaves through here, so translating at this one
    point beats threading a language through ninety-three call sites — and beats
    giving each message a key and rewriting all of them, which would have been a
    very wide diff through the route of every action in the module in order to
    change no behaviour at all.

    An untranslated string passes through unchanged, so a message added tomorrow
    still works in English while it waits for its Arabic and Turkish. It does not
    wait SILENTLY: tests_messages_i18n.py fails on any user-facing string in this
    file with no entry in app/approvals/messages.py.
    """
    try:
        lang = (current_user() or {}).get("lang_pref") or "en"
    except Exception:
        lang = "en"
    return _flask_flash(_translate_msg(message, lang), category)


from app.approvals import services as svc
from app.approvals import pdf as pdfgen
from app.approvals import xlsx as xlsxgen
from app.approvals import constants as C
from app.approvals import market_check
from app.approvals import track as _track
from app.approvals import otw as _otw
from app.timefmt import local
from app.approvals import rcvscan
from app.approvals import fastsign
from app.approvals.delivery import req_date_refusal as _req_date_refusal

bp = Blueprint("approvals", __name__, url_prefix="/procurement")

# run_escalations() from the landing page: at most once per process per 5 min
_SWEEP_INTERVAL = 300  # seconds
_LAST_SWEEP = [float("-inf")]  # monotonic() can be < 300 right after boot

_MAX_ATTACH = 3 * 1024 * 1024  # 3 MB per quotation file
_ATTACH_EXT = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".csv")


def _u():
    return current_user()


def _hr_depts():
    """Departments the ladder preview puts the HR Director rung in front of —
    none for a viewer who holds that rung (their request skips it)."""
    if (_u() or {}).get("role") in svc.stage_role(C.HR_HEAD_STAGE):
        return []
    return sorted(C.HR_DEPARTMENTS)


def _ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "")


def _save_attachments(pr_id, user):
    """Persist any files posted under name='attachments' on the PR form.
    Returns the count saved; silently skips empty / oversized / unsupported files."""
    saved = 0
    for file in request.files.getlist("attachments"):
        if not file or not file.filename:
            continue
        if not file.filename.lower().endswith(_ATTACH_EXT):
            continue
        raw = file.read()
        if not raw or len(raw) > _MAX_ATTACH:
            continue
        b64 = base64.b64encode(raw).decode("ascii")
        svc.add_attachment(pr_id, file.filename,
                           file.mimetype or "application/octet-stream",
                           b64, len(raw), user, ip=_ip())
        saved += 1
    return saved


def _save_item_photos(pr_id, items):
    """Each line's photo from the request form (file input photo_<key>, named by the
    line's hidden photo_key[]). Runs after create_pr / update_pr, which number the
    lines 1..n in `items` order. Only real JPEG/PNG/WebP bytes of 3 MB or less; a
    refused photo never costs the request, it is saved without it and the line named."""
    from app.db import get_db
    conn = get_db()
    try:
        lines = conn.execute("SELECT id FROM pr_items WHERE pr_id=? ORDER BY seq, id",
                             (pr_id,)).fetchall()
    finally:
        conn.close()
    bad = []
    for n, (it, line) in enumerate(zip(items, lines), start=1):
        f = request.files.get("photo_" + it["photo_key"]) if it.get("photo_key") else None
        raw = f.read(_MAX_ATTACH + 1) if f and f.filename else b""
        kind = rcvscan.photo_kind(raw)
        if raw and (not kind or len(raw) > _MAX_ATTACH):
            bad.append(str(n))
        elif kind or it.get("photo_del"):
            svc.set_item_photo(pr_id, line["id"], _u(), ip=_ip(),
                               raw=raw if kind else None, kind=kind)
    if bad:
        flash("The request is saved, but a photo was not attached: it must be a JPEG, "
              "PNG or WebP photo of 3 MB or less. Line: " + ", ".join(bad), "warning")


# --------------------------------------------------------------------------
# Landing — KPIs + my approval queue + recent requests
# --------------------------------------------------------------------------
@bp.route("/")
@login_required
@permission_required("proc_view")
def index():
    user = _u()
    try:  # opportunistically flag overdue approvals (no cron needed)
        now = time.monotonic()
        if now - _LAST_SWEEP[0] >= _SWEEP_INTERVAL:
            _LAST_SWEEP[0] = now
            from app.approvals import scheduler
            scheduler.exclusive(svc.run_escalations)   # skipped while a pass runs
            # Overdue-delivery alerts are NOT run here: they may send email, so
            # they ride the notification feed's background pass instead.
    except Exception:
        pass
    queue = svc.my_queue(user)
    # What is stuck on me first (owner 2026-12-02): urgent before normal, then the
    # longest on my desk. Only this page's order; my_queue stays newest-first.
    _rank = {"top_urgent": 0, "urgent": 1}
    queue.sort(key=lambda p: (_rank.get(p.get("priority") or "normal", 2),
                              -(p.get("_age_hours") or 0)))
    svc.mark_quote_wait(queue)   # 'Waiting for Purchasing (quotes)' badges (stamp-based, cheap)
    recent = svc.list_prs(limit=12, **svc.list_scope(user))
    return render_template(
        "approvals/index.html", active="procurement",
        kpi=svc.counts(user), queue=queue, recent=recent,
        money=svc.money_views(user, queue + recent),
        items=svc.items_preview(queue + recent),
        show_value=(svc.money_view(user) == "full"),
        can_create=user_can("proc_create"), ladder=C.LADDER_RANK)


@bp.route("/analytics")
@login_required
@permission_required("proc_view")
def analytics():
    from app.routes.approvals_analytics import dashboard_page
    return dashboard_page()


@bp.route("/fast-signatures")
@bp.route("/fast-signatures.csv", endpoint="fastsign_csv")
@login_required
@permission_required("proc_pay", "proc_admin")
def fastsign_report():
    """Management only (finance / CFO level and procurement admins): large
    requests signed seconds after they were opened. The signer is never told."""
    user = _u()
    if svc.money_view(user) != "full":          # values on every row
        abort(403)
    v = fastsign.report(request.args, lang=(user or {}).get("lang_pref") or "en")
    if request.endpoint == "approvals.fastsign_csv":
        import csv
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(fastsign.CSV_HEADERS)
        writer.writerows(fastsign.csv_rows(v))
        data = ("﻿" + buf.getvalue()).encode("utf-8")
        return send_file(io.BytesIO(data), mimetype="text/csv", as_attachment=True,
                         download_name="procurement_fast_signatures.csv")
    return render_template("approvals/fastsign.html", active="proc_fastsign", v=v)


@bp.route("/savings")
@bp.route("/savings.xlsx", endpoint="savings_xlsx")
@login_required
@permission_required("proc_pay", "proc_admin")
def savings():
    """Management only (super admin, procurement admin, finance / CFO level): the
    money the procurement cycle saved, worked out from what it already stores."""
    from app.approvals import savings as sav
    if svc.money_view(_u()) != "full":          # amounts on every row
        abort(403)
    v = sav.report(request.args)
    if request.endpoint == "approvals.savings_xlsx":
        return send_file(io.BytesIO(sav.xlsx(v)), mimetype=xlsxgen.MIME, as_attachment=True,
                         download_name="procurement_savings_%s.xlsx" % v["year"])
    return render_template("approvals/savings.html", active="proc_savings", v=v)


@bp.route("/export/<key>.csv")
@login_required
@permission_required("proc_view")
def export_csv(key):
    """Download a procurement report as CSV (register / spend / orders / payments)."""
    if svc.money_view(_u()) != "full":
        abort(403)
    import csv  # local import keeps this addition self-contained
    headers, rows = svc.export_dataset(key)
    if headers is None:
        abort(404)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    # utf-8-sig (BOM) so Excel detects the encoding and renders Arabic text.
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return send_file(io.BytesIO(data), mimetype="text/csv", as_attachment=True,
                     download_name=f"procurement_{key}.csv")


# The columns the register exports, in the order a buyer reads them. Kept beside
# the list route rather than in services, because this IS the list screen in a
# spreadsheet — change one and you should be looking at the other.
_LIST_EXPORT = (
    ("pr_no", "PR number"), ("request_date", "Date"), ("title", "Title"),
    ("department", "Department"), ("requester_name", "Requester"),
    ("expenditure_kind", "OPEX / CAPEX"), ("vendor", "Supplier"),
    ("total", "Total"), ("currency", "Currency"),
    ("status", "Status"), ("pricing_status", "Priced"),
    ("budget_state", "Budget"), ("po_no", "PO number"),
    ("approved_at", "Approved"), ("payment_status", "Payment"),
)


@bp.route("/list.xlsx")
@login_required
@permission_required("proc_view")
def listing_xlsx():
    """The purchase-request register as a real .xlsx.

    It exports WHAT IS ON SCREEN — the same status filter and the same "only
    mine" toggle the page was rendered with. An export that silently returns
    everything is worse than none: the buyer who filtered to 'pending' and sent
    the file on has no idea they shared the whole register.

    A real workbook rather than CSV-with-a-BOM because money and dates survive
    it: Excel reads 1,250.00 as a number and 2026-10-13 as a date instead of
    guessing from the text, and nobody has to fight the import wizard over
    Arabic.
    """
    import openpyxl
    from openpyxl.styles import Font, Alignment
    from openpyxl.utils import get_column_letter

    status = request.args.get("status", "all")
    user = _u()
    signed = request.args.get("signed") == "1"
    mine = (request.args.get("mine") == "1" or not (svc.sees_all_prs(user) or svc.hr_depts(user))) and not signed
    f = _list_filters(user)
    prs = svc.list_prs(status=status, signer=(user["username"] if signed else ""),
                       **({} if signed else svc.list_scope(user, mine)), **f)

    levels = svc.money_views(user, prs)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Purchase requests"
    ws.append([label for _k, label in _LIST_EXPORT])
    for c in ws[1]:
        c.font = Font(bold=True)
        c.alignment = Alignment(vertical="center")
    ws.freeze_panes = "A2"

    for pr in prs:
        row = []
        for key, _label in _LIST_EXPORT:
            v = pr[key] if key in pr.keys() else None
            if key == "total":
                try:
                    v = float(v or 0)
                except (TypeError, ValueError):
                    v = 0.0
            elif key in ("request_date", "approved_at"):
                v = (local(str(v), 10, clt=False) or None) if v else None
            if key == "total" and not levels.get(pr["id"]):
                v = None
            elif key == "payment_status" and levels.get(pr["id"]) != "full":
                v = None
            row.append(v)
        ws.append(row)

    money = [i for i, (k, _l) in enumerate(_LIST_EXPORT, start=1) if k == "total"]
    for i in money:
        for c in ws[get_column_letter(i)][1:]:
            c.number_format = "#,##0.00"
    # Width from the widest cell, capped: a Title column sized to its longest
    # entry pushes everything else off the screen.
    for i, (_k, label) in enumerate(_LIST_EXPORT, start=1):
        longest = max([len(str(label))]
                      + [len(str(c.value or "")) for c in ws[get_column_letter(i)]])
        ws.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 42)
    ws.auto_filter.ref = ws.dimensions

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    name = "purchase_requests_%s%s.xlsx" % (status, "_mine" if mine else "")
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=name)


_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _list_filters(user):
    """The list's search / filter / sort arguments, cleaned. Sorting by value
    is only honoured for a viewer who sees every amount: ranking requests by a
    figure the viewer may not see would leak it."""
    a = request.args
    sort = a.get("sort", "new")
    if sort not in svc.LIST_SORTS or (sort.startswith("value")
                                      and svc.money_view(user) != "full"):
        sort = "new"
    day = lambda k: a.get(k, "") if _ISO_DAY.match(a.get(k, "")) else ""
    return {"q": a.get("q", "").strip()[:100], "dept": a.get("dept", "").strip(),
            "priority": a.get("priority", "") if a.get("priority") in C.PRIORITY_LABELS else "",
            "date_from": day("from"), "date_to": day("to"), "sort": sort,
            # analytics drill-down (a chart bar -> the requests behind it)
            "vendor": a.get("vendor", "").strip()[:120], "cat": a.get("cat", "").strip()[:120],
            "cc": a.get("cc", "").strip()[:120],
            "kind": a.get("kind", "") if a.get("kind") in ("opex", "capex") else "",
            "committed": a.get("committed", "") if a.get("committed") in ("1", "open") else "",
            "cur": a.get("cur", "").strip().upper() if re.match(r"^[A-Za-z]{3}$", a.get("cur", "").strip()) else "",
            # quick-filter chip; "overdue in stage" is the super admin's only (owner 2026-11-28)
            "quick": a.get("qf", "") if a.get("qf") in svc.QUICK_FILTERS and (
                a.get("qf") != "overdue" or (user or {}).get("role") == "super_admin") else ""}


def _lv_board(pr, w):
    """(key, English label, i18n key) of a request's Board column: the stage it
    waits on (the earliest in ladder order when rungs run in parallel), on hold,
    back with the requester, or past approval."""
    st = pr.get("status")
    if st == "pending" and w and w.get("kind") == "hold":
        return "hold", "On hold", "proc.waiting_hold"
    if st == "pending" and w and w.get("stages"):
        key, label = min(w["stages"], key=lambda s: C.ladder_rank(s[0]))
        return key, label, "proc.analytics.stg." + key
    if st == "pending":
        return "pending", "Pending approval", "proc.status.pending"
    if st in ("budget_review", "deferred"):
        return st, C.status_label(st), "proc.status." + st

    if st in ("draft", "rejected"):
        return "requester", "With requester", "lv.b.requester"
    if st == "cancelled":
        return "cancelled", "Cancelled", "proc.status.cancelled"
    return "after", "After approval", "lv.b.after"


@bp.route("/list")
@login_required
@permission_required("proc_view")
def listing():
    status = request.args.get("status", "all")
    user = _u()
    own_only = not (svc.sees_all_prs(user) or svc.hr_depts(user))
    # "Signed by me" (owner 2026-12-09): every request this user signed a step of,
    # wherever it is now — open to everyone, including the requester-scoped.
    signed = request.args.get("signed") == "1"
    mine = (request.args.get("mine") == "1" or own_only) and not signed
    f = _list_filters(user)
    prs = svc.list_prs(status=status, signer=(user["username"] if signed else ""),
                       **({} if signed else svc.list_scope(user, mine)), **f)
    # Every link on the page (status chips, Mine, headers, Excel) keeps the rest.
    keep = {k: v for k, v in (("q", f["q"]), ("dept", f["dept"]), ("priority", f["priority"]),
                              ("from", f["date_from"]), ("to", f["date_to"]),
                              ("vendor", f["vendor"]), ("cat", f["cat"]), ("cc", f["cc"]),
                              ("kind", f["kind"]), ("committed", f["committed"]), ("cur", f["cur"]),
                              ("qf", f["quick"]),
                              # the chosen table view rides along too (table-views.js does the same in-page)
                              ("view", request.args.get("view") if request.args.get("view")
                               in ("board", "grouped", "preview") else ""),
                              ("group", request.args.get("group") if request.args.get("group")
                               in ("stage", "dept", "priority") else ""),
                              ("sort", f["sort"] if f["sort"] != "new" else ""),
                              ("status", status if status != "all" else ""),
                              ("mine", "1" if mine else ""),
                              ("signed", "1" if signed else "")) if v}
    steps = {}
    waiting = svc.waiting_on(prs, steps_out=steps)
    # The requester's own view: where each request is and when. Never costs the page.
    try:
        # owner 2026-11-28: the tracker is shown to the super admin only, for now
        trk = (_track.row_status(prs, steps=steps)
               if mine and (_u() or {}).get("role") == "super_admin" else {})
    except Exception:
        trk = {}
    try:
        from app.approvals import remind as _remind
        remind = _remind.list_state(prs, steps, waiting, user)
    except Exception:
        remind = {}
    return render_template("approvals/list.html", active="proc_list",
                           remind=remind,
                           f=f, keep=keep, depts=svc.list_departments(),
                           value_sort=svc.money_view(user) == "full",
                           filtered=any(f[k] for k in ("q", "dept", "priority", "date_from", "date_to",
                                                       "vendor", "cat", "cc", "kind", "committed", "cur", "quick")),
                           quick=[q for q in svc.QUICK_FILTERS
                                  if q != "overdue" or (user or {}).get("role") == "super_admin"],
                           ladder=C.LADDER_RANK,
                           prs=prs, status=status, mine=mine, own_only=own_only, signed=signed,
                           statuses=C.PR_STATUSES,
                           money=svc.money_views(user, prs),
                           items=svc.items_preview(prs),
                           waiting=waiting, trk=trk,
                           board={p["id"]: _lv_board(p, waiting.get(p["id"])) for p in prs},
                           status_label=C.status_label)


# --------------------------------------------------------------------------
# New request
# --------------------------------------------------------------------------
# Picker copy for the request form. The item rows are built by JavaScript AFTER
# app.js has swapped every data-i18n attribute, so a data-i18n here would never
# be translated — these are resolved server-side from the reader's language,
# the same approach the Workflow & Governance page uses for its prose.
_PICK_I18N = {
    "en": {"ph": "Search item or type your own",
           "browse": "Browse the item catalogue",
           "hint": "Type at least 2 letters, or choose a category to browse.",
           "none": "No match in the catalogue — you can type your own item.",
           "ask": "Request a new item"},
    "ar": {"ph": "ابحث عن صنف أو اكتب صنفك",
           "browse": "استعرض كتالوج الأصناف",
           "hint": "اكتب حرفين على الأقل، أو اختر فئة للاستعراض.",
           "none": "لا يوجد صنف مطابق في الكتالوج — يمكنك كتابة صنفك.",
           "ask": "طلب صنف جديد"},
    "tr": {"ph": "Kalem ara veya kendi kalemini yaz",
           "browse": "Kalem kataloğuna göz at",
           "hint": "En az 2 harf yazın veya göz atmak için bir kategori seçin.",
           "none": "Katalogda eşleşme yok — kendi kaleminizi yazabilirsiniz.",
           "ask": "Yeni kalem talebi"},
}


_LANG_IDX = {"en": 0, "ar": 1, "tr": 2}

# Refusal copy for an expenditure type nobody could read. Straight quotes and
# apostrophes are avoided on purpose: base.html emits flashes into a JS string
# literal, where Jinja escaping would surface as &#34; on the screen.
I18N = {
    "proc.kind_unreadable": (
        "Expenditure type “{}” was not understood, so nothing was saved. "
        "Answer Operating (OPEX) or Capital (CAPEX). Capital spend is signed "
        "as a joint approval under DOAM §4.2, so an answer that cannot be read "
        "is never taken to mean OPEX.",
        "لم يُفهم نوع الإنفاق «{}»، ولم يتم حفظ أي شيء. اختر إنفاقاً تشغيلياً "
        "(OPEX) أو إنفاقاً رأسمالياً (CAPEX). الإنفاق الرأسمالي يُعتمد "
        "اعتماداً مشتركاً وفق (DOAM §4.2)، لذلك لا تُعتبر الإجابة غير المفهومة "
        "إنفاقاً تشغيلياً أبداً.",
        "“{}” harcama türü anlaşılmadı, bu nedenle hiçbir şey kaydedilmedi. "
        "İşletme gideri (OPEX) veya Yatırım harcaması (CAPEX) seçin. Yatırım "
        "harcaması DOAM §4.2 uyarınca ortak onayla imzalanır; bu yüzden "
        "okunamayan bir yanıt asla OPEX sayılmaz.",
    ),
    "proc.kind_blank": (
        "(nothing was chosen)",
        "(لم يتم اختيار أي قيمة)",
        "(hiçbir şey seçilmedi)",
    ),
}


@bp.route("/new", methods=["GET"])
@login_required
@permission_required("proc_create")
def new():
    prefill = {}
    copy_items = []
    ticket_id = request.args.get("from_ticket")
    if ticket_id and ticket_id.isdigit():
        prefill = svc.ticket_prefill(int(ticket_id)) or {}
    elif any(request.args.get(k, "").isdigit() for k in ("copy", "stock", "spare")):
        from app.routes.approvals_porev import form_prefill    # copy a request / low stock
        resp, prefill, copy_items = form_prefill(request.args.get("copy", ""),
                                                 request.args.get("stock", ""),
                                                 request.args.get("spare", ""))
        if resp is not None:
            return resp
    return render_template("approvals/new.html", active="proc_new", edit_items=copy_items,
                           lock_hint=_LOCK_HINT.get(_lang(), _LOCK_HINT["en"]),
                           desc_ph=_DESC_PH.get(_lang(), _DESC_PH["en"]),
                           can_buy=user_can("proc_purchasing") or user_can("proc_admin"),
                           fields=svc.visible_fields(),
                           vendors=svc.list_vendors(), units=C.PR_UNITS, pack_units=C.PACK_UNITS,
                           sales_orders=svc.list_sales_orders(),
                           forecasts=svc.list_forecasts(active_only=True),
                           currencies=C.CURRENCIES, payments=C.PAYMENT_CONDITIONS,
                           deliveries=C.DELIVERY_CONDITIONS, departments=svc.list_departments(),
                           matrix=C.ACTIVE_MATRIX, ladder=C.LADDER,
                           dept_matrices=svc.all_dept_matrices(),
                           stage_labels=C.STAGE_LABELS, prefill=prefill,
                           hr_depts=_hr_depts(),
                           item_categories=svc.item_categories(),
                           pick_i18n=_PICK_I18N.get(
                               ((_u() or {}).get("lang_pref") or "en"), _PICK_I18N["en"]),
                           can_price=_can_price())


def _can_price():
    """NOBODY prices a request at creation/edit time — not Purchasing, not even
    a super admin. A requester states WHAT they need; the commercial value
    enters the system exactly once, at the Purchasing pricing gate
    (svc.price_pr), where the RFQ rule and the value ladder are enforced.
    Hardcoded False on purpose: this is a governance rule, not a permission."""
    return False


# Settings key -> the header field it switches off.
_OPTIONAL_FIELD_NAMES = {
    "show_expenditure_kind": "expenditure_kind",
    "show_sales_order": "so_no",
    "show_forecast_ref": "forecast_ref",
    "show_cost_center": "cost_center",
    "show_delivery_condition": "delivery_condition",
}


# Why the locked boxes on a requester's line are locked. Server-rendered as a
# tooltip, so it needs all three languages like every other sentence on the page.
_LOCK_HINT = {
    "en": "Purchasing set this. Say what you need and how many.",
    "ar": "المشتريات هي من تحدد هذا. اذكر ما تحتاجه والكمية فقط.",
    "tr": "Bunu Satın Alma belirler. Siz ne ve ne kadar istediğinizi yazın.",
}

# Placeholder inside the locked ITEM box, so the empty cell says WHY it is empty
# rather than just looking broken.
_DESC_PH = {
    "en": "What you need — name it, with any size, model or spec",
    "ar": "ما تحتاجه — اذكره مع المقاس أو الموديل أو المواصفة إن وُجدت",
    "tr": "İhtiyacınız — adını, varsa ölçü, model veya teknik özelliğiyle yazın",
}


def _lang():
    """The reader's language, defaulting to English."""
    try:
        from flask import session as _s
        return (_s.get("lang") or "en")[:2].lower()
    except Exception:
        return "en"


def _parse_header(f, can_price=False, existing=None):
    _kind_raw = f.get("expenditure_kind")
    _kind, _kind_ok = C.normalise_expenditure_kind(_kind_raw)
    h = {
        "title": f.get("title", "").strip(),
        # "Request for" is answered in one of two boxes depending on the kind
        # chosen above it — a picked machine/line/area, or free text for
        # something no register holds. Exactly one is enabled at a time, so
        # taking whichever arrived is unambiguous.
        "request_for": (f.get("request_for", "").strip()
                        or f.get("request_for_free", "").strip()),
        "request_for_kind": f.get("request_for_kind", "").strip()[:20],
        "department": f.get("department", "").strip(),
        # Normalised in the service, not here: an unreadable value must land on
        # 'normal', never on the loudest one.
        "priority": f.get("priority", "").strip(),
        # Local or import. Normalised in the service; an unreadable value lands
        # on 'local', the case with no customs consequences.
        "order_type": f.get("order_type", "").strip(),
        "request_date": f.get("request_date", "").strip(),
        "currency": f.get("currency", "EGP"),
        "vendor": f.get("vendor", "").strip(),               # a *suggested* vendor is allowed
        "payment_condition": f.get("payment_condition", "").strip(),
        "delivery_condition": f.get("delivery_condition", "").strip(),
        "req_del_date": f.get("req_del_date", "").strip(),
        "asset_code": f.get("asset_code", "").strip(),
        "notes": f.get("notes", "").strip(),
        "tax_rate": f.get("tax_rate", "").strip() or 0,
        # DOAM §4.2 — capital expenditure follows a different ladder. Anything
        # not explicitly marked capital is operating expenditure.
        # Normalised, not lower-cased: "capitol", "1", a blank and a capex
        # carrying an invisible character all used to store opex — the
        # weaker §4.1 ladder — with nothing saying so. The helper reports
        # whether it recognised the value; _kind_refusal turns a "no" into a
        # refused POST, so a downgrade cannot happen silently.
        "expenditure_kind": _kind,
        # A key the form never posted at all is the UNMARKED request that
        # build_ladder already documents as OPEX: the browser omits the field
        # when an admin hides the switch, and the other in-house forms that
        # reach this parser have never sent it. Only an answer that WAS given
        # and could not be read is a refusal — the raw text is carried along so
        # the refusal can quote what actually arrived.
        "_kind_recognised": _kind_ok or _kind_raw is None,
        "_kind_raw": "" if _kind_raw is None else str(_kind_raw),
        # DOAM §5 — the cost object this spend belongs to.
        "so_no": f.get("so_no", "").strip(),
        "cost_center": f.get("cost_center", "").strip(),
        # DOAM §3.4 — "...OR AGREED FORECAST": the other reference the clause
        # accepts, for material bought ahead of a confirmed client order.
        "forecast_ref": f.get("forecast_ref", "").strip(),
    }
    if not can_price:
        # Server-side commercial lockout (defence-in-depth — independent of the UI):
        # a requester can never set the payment terms or tax, whatever is POSTed.
        h["payment_condition"] = ""
        h["tax_rate"] = 0
    # A field switched OFF in Settings is not rendered, so the browser posts
    # nothing for it and the parser above reads "". On an edit that would blank
    # whatever the request already carries — a sales order quietly erased by an
    # admin toggling a display switch. So for any hidden field the stored value
    # wins over the empty post. Nothing is lost by hiding a field, and unhiding
    # it shows the value again.
    hidden = [f_ for k_, f_ in _OPTIONAL_FIELD_NAMES.items()
              if not svc.visible_fields().get(k_, True)]
    # The supplier box is gone from the request form for everyone, so nothing is
    # ever posted for it. Treat it exactly like a switched-off field: the stored
    # value wins on an edit, rather than an absent field silently clearing the
    # supplier a buyer already chose.
    hidden.append("vendor")
    if hidden:
        for name in hidden:
            if existing is not None:
                try:
                    h[name] = existing[name]
                except (KeyError, IndexError, TypeError):
                    pass
            else:
                # On a NEW request there is nothing to preserve; drop the key so
                # create_pr applies its own default rather than storing "".
                h.pop(name, None)
        if "expenditure_kind" in hidden:
            # Hiding the switch is an administrative decision that this site does
            # not classify capital spend on the form. Everything is then OPEX by
            # policy, and that is a recognised answer, not an unreadable one.
            h["expenditure_kind"] = (h.get("expenditure_kind") or "opex")
            h["_kind_recognised"] = True
    return h


def _kind_refusal(header):
    """The message refusing a request whose expenditure type could not be read.

    DOAM §4.1 is the SHORTER ladder, so treating an unreadable answer as OPEX is
    a downgrade nobody sees — a 900,000 capital request loses the Managing
    Director and the audit trail says nothing. The normaliser has always
    reported that it could not read the value; this is the refusal that was
    missing. It names what arrived and the two answers that are accepted, so a
    requester can fix it without guessing. Returns None when there is nothing
    to refuse.
    """
    if header.get("_kind_recognised"):
        return None
    lang = (_u() or {}).get("lang_pref") or "en"
    i = _LANG_IDX.get(lang, 0)
    # Truncated: the message is flashed into the page, and a hand-crafted post
    # can carry a kilobyte of "expenditure type".
    shown = (header.get("_kind_raw") or "").strip()[:40]
    return I18N["proc.kind_unreadable"][i].format(
        shown or I18N["proc.kind_blank"][i])


def _unpack(unit, qty):
    """A pack unit ("Box (12)") becomes pieces: 2 boxes -> (Pcs, 24, "2 x Box (12)").

    Any other unit passes through untouched. A qty that is not a number is left
    for create_pr to reject as it always has.
    """
    unit = unit or ""
    size = C.PACK_UNITS.get(unit)
    if not size:
        return unit, qty, ""
    try:
        n = float(qty or 0)
    except (TypeError, ValueError):
        return "Pcs", qty, ""
    return "Pcs", n * size, f"{n:g} x {unit} = {n * size:g} Pcs"


def _parse_items(f, can_price=False, can_buy=False):
    from app.approvals.arabic_pdf import has_arabic
    from app.approvals import english_only
    items = []
    names = f.getlist("item[]"); descs = f.getlist("description[]")
    units = f.getlist("unit[]"); qtys = f.getlist("qty[]")
    stocks = f.getlist("current_stock[]"); prices = f.getlist("unit_price[]")
    notes = f.getlist("item_notes[]"); spares = f.getlist("spare_id[]")
    line_ids = f.getlist("line_id[]")
    item_ids = f.getlist("item_id[]"); vendors = f.getlist("vendor[]")
    photo_keys = f.getlist("photo_key[]"); photo_dels = f.getlist("photo_del[]")
    # A line is real if it says WHAT is needed — in the item box or, on a request
    # form where that box is locked, in the description. Requiring item[] would
    # have silently dropped every line of every request the moment the picker was
    # locked, and the request would submit with nothing on it.
    for i in range(len(names)):
        name = (names[i] or "").strip()
        desc = (descs[i].strip() if i < len(descs) else "")
        if not name and not desc:
            continue
        unit, qty, pack = _unpack(units[i] if i < len(units) else "",
                                  qtys[i] if i < len(qtys) else 0)
        note = notes[i] if i < len(notes) else ""
        if pack:
            note = pack + (" | " + note if note else "")
        items.append({
            # The description IS the line when nothing else names it: pr_items.item
            # is what the PDFs print, what the off-catalogue queue groups by, and
            # what Purchasing read when they assign the Optima code. Leaving it
            # blank would put an unnamed line on a purchase order.
            # An Arabic hidden name (a refilled old line) gives way to the English
            # description, keeping its "CODE — " head: requests are English only.
            "item": (name if not has_arabic(name) else
                     " — ".join(x for x in (english_only.code_head(name), desc) if x)) or desc,
            "description": desc,
            # A REQUESTER states WHAT they need and HOW MANY, and nothing else
            # about the line. Unit of measure, stock on hand and the supplier are
            # commercial and warehouse facts they are not placed to assert, and
            # the form locks all three — but the form is not the control. These
            # are dropped here too, so a hand-crafted POST cannot set them
            # either, exactly as unit_price already works below.
            #
            # UNIT is now the requester's to state, changed 2026-10-14 on
            # instruction. It was locked for everyone, on the reasoning that a
            # unit is master data and not an opinion — true for a line picked
            # from the catalogue, and wrong for every line that is not. A request
            # for five DAYS of contract labour, or a machine rental by the MONTH,
            # has no catalogue row to inherit from, and people were writing the
            # number against "Pcs" because that was the only thing the form could
            # produce.
            #
            # The master data still wins where it exists: a line picked from the
            # catalogue has its unit overwritten from item_id in
            # services.fill_units_from_catalogue(), exactly as before. What the
            # requester types only survives on a line the catalogue does not
            # hold — which is the case it was missing.
            #
            # Still locked for everyone: price, supplier and stock figures.
            "unit": unit,
            "qty": qty,
            "current_stock": (stocks[i] if i < len(stocks) else 0) if can_buy else 0,
            # One requisition, several suppliers: each line may name its own.
            # Left blank it stays blank here and services.py falls back to the
            # header vendor — the behaviour every existing request relies on.
            "vendor": (vendors[i].strip() if i < len(vendors) else "") if can_buy else "",
            # Commercial lockout: unit price is forced to 0 for requesters, no
            # matter what the form (or a hand-crafted request) sends.
            "unit_price": (prices[i] if i < len(prices) else 0) if can_price else 0,
            "notes": note,
            # cross-module mesh: the picked spare part (mnt_spare_parts.id) —
            # its goods receipt will post straight back into that spare's stock
            "spare_id": spares[i] if i < len(spares) else "",
            # OPTIONAL catalogue link (proc_items.id). Blank on a free-text line,
            # which stays a first-class way to raise a request.
            "item_id": item_ids[i] if i < len(item_ids) else "",
            "line_id": line_ids[i] if i < len(line_ids) else "",
            # the line's photo input is photo_<key>; photo_del = remove the saved one
            "photo_key": photo_keys[i] if i < len(photo_keys) else "",
            "photo_del": (photo_dels[i] if i < len(photo_dels) else "") == "1",
        })
    return items


@bp.route("/api/spares")
@login_required
@permission_required("proc_view")
def api_spares():
    """Live spare-part search for the PR form: type-ahead over the maintenance
    spare-parts warehouse. Returns code/name/unit and REAL current availability
    so requesters stop typing stock numbers by hand. No costs are exposed."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"results": []})
    from app.db import get_db
    conn = get_db()
    try:
        like = f"%{q}%"
        rows = conn.execute(
            "SELECT id, code, name, uom, stock_qty, reserved_qty, reorder_level "
            "FROM mnt_spare_parts WHERE is_active=1 AND "
            "(LOWER(code) LIKE LOWER(?) OR LOWER(name) LIKE LOWER(?)) "
            "ORDER BY code LIMIT 10", (like, like)).fetchall()
    except Exception:
        rows = []
    try:
        from app.approvals import fuzzy as fz
        if len(rows) < 10 and len(fz.fold(q)) >= 3:
            # the same part written differently / with a typo; names from a cached
            # copy, stock re-read live for the few that match
            near = [r["id"] for r in fz.search(fz.spares(conn), q, limit=10 - len(rows),
                                                skip={r["id"] for r in rows})]
            if near:
                fresh = {r["id"]: r for r in conn.execute(
                    "SELECT id, code, name, uom, stock_qty, reserved_qty, reorder_level "
                    "FROM mnt_spare_parts WHERE is_active=1 AND id IN (%s)" % ",".join("?" * len(near)),
                    near).fetchall()}
                rows = list(rows) + [fresh[i] for i in near if i in fresh and fz.fits(q, fresh[i]["name"])]
    except Exception:
        pass
    finally:
        conn.close()
    return jsonify({"results": [{
        "id": r["id"], "code": r["code"], "name": r["name"] or "",
        "unit": r["uom"] or "Pcs",
        "available": round(float(r["stock_qty"] or 0) - float(r["reserved_qty"] or 0), 2),
        "low": (float(r["stock_qty"] or 0) - float(r["reserved_qty"] or 0))
               <= float(r["reorder_level"] or 0),
    } for r in rows]})


@bp.route("/api/items")
@login_required
@permission_required("proc_view")
def api_items():
    """Type-ahead over the procurement item catalogue for the PR line picker.

    Returns code / name / unit / category ONLY. There is no cost field here and
    there must never be one: a requester can call this endpoint, and the
    commercial value enters the platform exactly once, at the Purchasing pricing
    gate. Capped and paginated — 19k rows never leave in one response."""
    results, has_more = svc.search_items(
        request.args.get("q"), request.args.get("cat"),
        offset=request.args.get("offset", 0, type=int) or 0)
    return jsonify({"results": results, "has_more": has_more})


@bp.route("/api/qty-check")
@login_required
@permission_required("proc_create")
def api_qty_check():
    """Unusual-quantity hint for ONE line of the request form (qtyflag.py).

    Aggregates only — median, busiest month, how many earlier requests. No
    request numbers, no requesters and no prices: a plain requester calls this
    while typing, and may not open other people's requests. Never blocks."""
    from app.approvals import qtyflag
    a = request.args
    unit, qty, _ = _unpack(a.get("unit"), a.get("qty"))   # the server stores pieces
    conn = get_db()
    try:
        r = qtyflag.assess(conn, a.get("department"), [{
            "item_id": a.get("item_id"), "item": a.get("item"),
            "unit": unit, "qty": qty}],
            exclude_pr_id=a.get("exclude", type=int))[0]
    finally:
        conn.close()
    r.pop("recent", None)
    r["unit"] = unit        # the unit compared in (a pack unit becomes Pcs)
    return jsonify(r)


# --------------------------------------------------------------------------
# New-item requests — the missing door into the catalogue
#
# WHY A SEPARATE PAGE AND NOT A PANEL ON THE PR FORM: the requester is half way
# through typing a purchase request that has NO id yet — it exists only in the
# browser. Any POST from that form (or a navigation to a request form) throws
# the draft away, and an in-page modal means re-implementing a form, its
# validation and its error states in JavaScript. So the picker's "no match"
# message links here with target="_blank": the draft sits untouched in its own
# tab, the request is a normal server-rendered form that works with no JS at
# all, and the requester closes the tab and carries on. The PR line stays free
# text and submits exactly as it does today — this path never gates anything.
# --------------------------------------------------------------------------
@bp.route("/item-request", methods=["GET"])
@login_required
@permission_required("proc_create")
def item_request_new():
    from app.approvals import item_requests as ir
    u = _u() or {}
    return render_template("approvals/item_request_new.html", active="proc_item_requests",
                           units=C.UNITS, item_categories=svc.item_categories(),
                           prefill={"name": (request.args.get("name") or "")[:200],
                                    "unit": (request.args.get("unit") or "")[:40],
                                    "pr_id": request.args.get("pr", ""),
                                    "line_no": request.args.get("line", "")},
                           sent=request.args.get("sent") == "1",
                           mine=ir.my_requests(u.get("username")))


@bp.route("/item-request", methods=["POST"])
@login_required
@permission_required("proc_create")
def item_request_create():
    """A requester asks for an item. NO price is read from this form and none is
    stored — proc_item_requests has no price column, so a POSTed one is ignored."""
    from app.approvals import item_requests as ir
    cat = (request.form.get("category_code") or "").strip()
    names = dict(svc.item_categories())
    data = dict(request.form)
    data["category_name"] = names.get(cat, "")
    req_id, err = ir.create_item_request(data, _u(), ip=_ip())
    if err:
        flash("Write the item name and reason in English only. Arabic text is not accepted."
              if err == "arabic_text" else "Type the name of the item you need.", "error")
        return redirect(url_for("approvals.item_request_new",
                                name=request.form.get("name", "")))
    return redirect(url_for("approvals.item_request_new", sent=1))


@bp.route("/item-requests", methods=["GET"])
@login_required
@permission_required("proc_purchasing")
def item_requests():
    from app.approvals import item_requests as ir
    status = request.args.get("status", "pending")
    return render_template("approvals/item_requests.html", active="proc_item_requests",
                           status=status, requests=ir.list_requests(status),
                           counts=ir.counts(), refused=None)


def _queue(refused=None, code=200):
    from app.approvals import item_requests as ir
    status = request.args.get("status", "pending")
    return render_template("approvals/item_requests.html", active="proc_item_requests",
                           status=status, requests=ir.list_requests(status),
                           counts=ir.counts(), refused=refused), code


@bp.route("/item-requests/<int:req_id>/approve", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def item_request_approve(req_id):
    """Approve by TYPING the Optima code. Refuses a code the catalogue already
    holds and re-renders the queue showing the item that holds it — nothing is
    written. A similar NAME only warns: telling one part from another is the
    judgement Purchasing are here to make, not something a LIKE query decides."""
    from app.approvals import item_requests as ir
    ok, msg, existing = ir.approve_item_request(
        req_id, request.form.get("code"), _u(), ip=_ip(),
        unit=request.form.get("unit"),
        category_name=request.form.get("category_name"))
    if not ok:
        if msg == "duplicate_code":
            return _queue(refused={"code": (request.form.get("code") or "").strip(),
                                   "item": existing, "req_id": req_id})
        flash({"code_required": "Type the Optima code before approving.",
               "not_pending": "That request has already been decided.",
               "not_found": "That request no longer exists."}.get(msg, msg), "error")
        return redirect(url_for("approvals.item_requests"))
    flash("Item added to the catalogue." + (
        "  Similar items were already on file — check it is not the same part "
        "under another name." if msg == "approved_similar" else ""), "success")
    return redirect(url_for("approvals.item_requests"))


@bp.route("/item-requests/<int:req_id>/reject", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def item_request_reject(req_id):
    from app.approvals import item_requests as ir
    ok, msg = ir.reject_item_request(req_id, request.form.get("note"), _u(), ip=_ip())
    flash({"reason_required": "Give a reason so the requester knows what to do next.",
           "not_pending": "That request has already been decided.",
           "not_found": "That request no longer exists.",
           "rejected": "Request rejected. The purchase-request line is untouched."
           }.get(msg, msg), "success" if ok else "error")
    return redirect(url_for("approvals.item_requests"))


@bp.route("/pr/<int:pr_id>/reverse-issue/<int:line_id>", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def reverse_stock_issue(pr_id, line_id):
    """Put back what was issued off the shelf, and restore the line."""
    ok, msg = svc.reverse_stock_issue(pr_id, line_id, _u(), ip=_ip())
    flash({"reversed": "Put back. The stock is on the shelf again and the line "
                       "asks for the full quantity.",
           "reopened": "Put back, and the request is circulating again — it had "
                       "been closed because stock covered it.",
           "nothing_issued": "Nothing was issued on that line.",
           "already_priced": "This request already carries prices. Putting stock "
                             "back now would restore a quantity people have "
                             "priced against.",
           "not_reversible": "This request has moved on — it can no longer be "
                             "unwound from here.",
           "stock_item_gone": "That stock item is no longer in the register.",
           "not_eligible": "Only the warehouse rung or a procurement admin can "
                           "reverse an issue.",
           "line_not_found": "That line is not on this request.",
           "line_locked": _LINE_LOCKED,
           "not_found": "That request no longer exists."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/issue-stock", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def issue_from_stock(pr_id):
    """The store hands part of a request over off the shelf instead of buying it.

    Nothing moves that the storekeeper did not pick: a line only issues when they
    chose a stock code AND a quantity for it.
    """
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    f = request.form
    issues = {}
    for it in bundle["items"]:
        code = (f.get("issuecode_%s" % it["id"]) or "").strip()
        qty = (f.get("issueqty_%s" % it["id"]) or "").strip()
        if code and qty:
            issues[it["id"]] = {"code": code, "qty": qty}
    ok, msg = svc.issue_from_stock(pr_id, issues, _u(), ip=_ip())
    flash({"met_from_stock": "Issued from stock. The whole request was met off the "
                             "shelf, so it is closed and nothing will be bought.",
           "partly_issued": "Issued from stock. The request continues for what is "
                            "left to buy.",
           "nothing_issued": "Nothing was issued — pick a stock item and a quantity "
                             "on a line first.",
           "not_enough_free_stock": "That is more than the free stock on that item "
                                    "(free = on hand minus what another order is "
                                    "already promised).",
           "not_a_spare": "Only the spare store can be issued from here. Materials "
                          "are issued against a production order, not a purchase "
                          "request.",
           "already_priced": "This request already carries prices — issuing now "
                             "would move a total people have signed.",
           "not_warehouse_rung": "The request is not on the warehouse stage.",
           "not_eligible": "You are not one of the people who signs the warehouse "
                           "stage on this request.",
           "stock_would_go_negative": "That would take the shelf below zero.",
           "line_locked": _LINE_LOCKED,
           "not_pending": "This request is not circulating.",
           "not_found": "That request no longer exists."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/warehouse", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def warehouse_revise(pr_id):
    """The warehouse rung corrects quantities and records stock on hand."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    f = request.form
    qtys, stocks, fields = {}, {}, {}
    for it in bundle["items"]:
        q = f.get("whqty_%s" % it["id"])
        st = f.get("whstock_%s" % it["id"])
        if q is not None and str(q).strip() != "":
            qtys[it["id"]] = q
        if st is not None and str(st).strip() != "":
            stocks[it["id"]] = st
        # The store's own figures (spec §1/§3). A key present with an empty value
        # is meaningful — it clears the override — so these are collected on
        # PRESENCE in the form, not on being non-blank like the two above.
        posted = {col: f.get("wh%s_%s" % (col, it["id"]))
                  for col, _kind in svc._WH_FIELDS
                  if ("wh%s_%s" % (col, it["id"])) in f}
        if posted:
            fields[it["id"]] = posted
    ok, msg = svc.warehouse_revise(pr_id, qtys, stocks, _u(), ip=_ip(), fields=fields)
    flash({"revised": "Saved. The requester has been told what changed.",
           "unchanged": "Nothing was changed.",
           "already_priced": "This request already carries prices, so a quantity "
                             "cannot be changed here — it would move a total that "
                             "people have already signed. Reject it back instead.",
           "not_warehouse_rung": "The request is not on the warehouse stage.",
           "not_eligible": "You are not one of the people who signs the warehouse "
                           "stage on this request.",
           "bad_item_class": "Item classification must be Stock item, New stock "
                             "item or Non-stock item. Nothing was saved.",
           "bad_safety_stock": "Proposed safety stock must be a number of 0 or "
                               "more. Nothing was saved.",
           "arabic_text": "Write the item and description in English only. "
                          "Arabic text is not accepted. Nothing was saved.",
           "line_locked": _LINE_LOCKED,
           "not_pending": "This request is not circulating.",
           "not_found": "That request no longer exists."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


# --------------------------------------------------------------------------
# Off-catalogue lines — text somebody typed that is not an item yet.
# The report told you it happened; this is where you do something about it.
# --------------------------------------------------------------------------
@bp.route("/off-catalogue", methods=["GET"])
@login_required
@permission_required("proc_purchasing")
def off_catalogue():
    from app.db import get_db
    from app.approvals import off_catalogue as OC
    show_all = request.args.get("all") == "1"
    conn = get_db()
    try:
        rows = OC.pending(conn, include_decided=show_all)
        cats = [r["c"] for r in conn.execute(
            "SELECT DISTINCT category_name AS c FROM proc_items "
            "WHERE COALESCE(category_name,'') <> '' ORDER BY c").fetchall()]
    finally:
        conn.close()
    return render_template("approvals/off_catalogue.html", active="procurement",
                           rows=rows, cats=cats, show_all=show_all)


@bp.route("/off-catalogue/add", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def off_catalogue_add():
    from app.approvals import off_catalogue as OC
    f = request.form
    ok, msg, linked = OC.add_to_catalogue(
        f.get("text"), f.get("code"), _u(), unit=f.get("unit", ""),
        category_name=f.get("category_name", ""), ip=_ip())
    flash(("Added. %d request line(s) now point at it." % linked) if ok else
          {"code_required": "Type the Optima code before adding.",
           "duplicate_code": "That code is already in the catalogue.",
           "no_text": "Nothing to add.",
           "name_required": "That line has no text to use as a name."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.off_catalogue"))


@bp.route("/off-catalogue/link", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def off_catalogue_link():
    """The item was never missing — the line was typed instead of picked."""
    from app.approvals import off_catalogue as OC
    f = request.form
    ok, msg, linked = OC.link_to_existing(f.get("text"), f.get("code"), _u(), ip=_ip())
    flash(("Linked. %d request line(s) now point at it." % linked) if ok else
          {"unknown_code": "No catalogue item holds that code.",
           "no_text": "Nothing to link."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.off_catalogue"))


@bp.route("/off-catalogue/reject", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def off_catalogue_reject():
    from app.approvals import off_catalogue as OC
    f = request.form
    ok, msg = OC.reject(f.get("text"), f.get("note"), _u(), ip=_ip())
    flash("Recorded. The people who typed it have been told." if ok else
          {"note_required": "Say why, and which code to use instead.",
           "no_text": "Nothing to reject."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.off_catalogue", all=request.form.get("all")))


@bp.route("/off-catalogue/reopen", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def off_catalogue_reopen():
    from app.approvals import off_catalogue as OC
    OC.reopen(request.form.get("text"), _u(), ip=_ip())
    flash("Back in the queue.", "success")
    return redirect(url_for("approvals.off_catalogue", all="1"))


# --------------------------------------------------------------------------
# Item master — the store's door. Browse, add, edit, retire, one row at a time.
# The bulk import below is a different door for a different job.
# --------------------------------------------------------------------------
@bp.route("/items", methods=["GET"])
@login_required
@permission_required("proc_catalogue")
def items():
    from app.db import get_db
    from app.approvals import items_admin as IA
    q = (request.args.get("q") or "").strip()
    cat = (request.args.get("cat") or "").strip()
    active = request.args.get("active", "1")
    if active not in ("0", "1", "all"):
        active = "1"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    per = 60
    conn = get_db()
    try:
        rows, total = IA.search_items(conn, q, cat, active, limit=per,
                                      offset=(page - 1) * per)
        cats = IA.categories(conn)
        edit_id = request.args.get("edit", type=int)
        editing = IA.get_item(conn, edit_id) if edit_id else None
        # change history is audit trail: the super admin's alone (owner, 2026-11-29)
        history = (IA.item_history(conn, edit_id)
                   if edit_id and (_u() or {}).get("role") == "super_admin" else [])
    finally:
        conn.close()
    return render_template("approvals/items.html", active="procurement",
                           rows=rows, total=total, page=page, per=per,
                           q=q, cat=cat, cats=cats, active_filter=active,
                           editing=editing, history=history,
                           can_cost=(user_can("proc_purchasing") or user_can("proc_admin")) and not price_blind(),
                           pages=max(1, (total + per - 1) // per))


@bp.route("/items/new", methods=["POST"])
@login_required
@permission_required("proc_catalogue")
def items_new():
    from app.db import get_db
    from app.approvals import items_admin as IA
    conn = get_db()
    try:
        ok, msg = IA.create_item(conn, request.form, _u(), _ip())
    finally:
        conn.close()
    flash(("Item %s added." % msg) if ok else
          {"code_required": "An item needs the code the ERP issued for it.",
           "name_required": "An item needs a name.",
           "duplicate_code": "That code is already in the catalogue — search for "
                             "it instead of adding it twice."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.items", q=msg if ok else
                            (request.form.get("code") or "").strip()))


@bp.route("/items/<int:item_id>", methods=["POST"])
@login_required
@permission_required("proc_catalogue")
def items_edit(item_id):
    from app.db import get_db
    from app.approvals import items_admin as IA
    conn = get_db()
    try:
        ok, msg = IA.update_item(conn, item_id, request.form, _u(), _ip())
    finally:
        conn.close()
    flash({"updated": "Saved. Purchasing have been told.",
           "unchanged": "Nothing was changed.",
           "not_found": "That item no longer exists.",
           "code_required": "An item needs the code the ERP issued for it.",
           "name_required": "An item needs a name.",
           "duplicate_code": "Another item already carries that code."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.items", q=(request.form.get("code") or "").strip()))


@bp.route("/items/<int:item_id>/active", methods=["POST"])
@login_required
@permission_required("proc_catalogue")
def items_active(item_id):
    from app.db import get_db
    from app.approvals import items_admin as IA
    conn = get_db()
    try:
        ok, msg = IA.set_item_active(conn, item_id, request.form.get("active"),
                                     _u(), _ip())
    finally:
        conn.close()
    flash({"retired": "Retired. It stays on every document that already used it.",
           "restored": "Back in use.",
           "unchanged": "Nothing was changed.",
           "not_found": "That item no longer exists."}.get(msg, msg),
          "success" if ok else "error")
    return redirect(request.referrer or url_for("approvals.items"))


# --------------------------------------------------------------------------
# Item catalogue — admin import (front door A; the CLI is front door B)
# --------------------------------------------------------------------------
@bp.route("/catalogue", methods=["GET"])
@login_required
@permission_required("proc_admin")
def catalogue():
    from app.db import get_db
    from app.approvals.catalogue import catalogue_stats
    conn = get_db()
    try:
        stats = catalogue_stats(conn)
    finally:
        conn.close()
    return render_template("approvals/catalogue.html", active="procurement",
                           stats=stats, result=None, parsed=None)


@bp.route("/catalogue/import", methods=["POST"])
@login_required
@permission_required("proc_admin")
def catalogue_import():
    """Upload an ERP item export and upsert it. Same parser + same upsert as
    scripts/import_items.py, so the two front doors cannot drift."""
    from app.db import get_db
    from app.approvals.catalogue import parse_workbook, upsert_items, catalogue_stats
    file = request.files.get("file")
    result = parsed = None
    if not file or not file.filename:
        flash("Choose a file to import.", "error")
    else:
        try:
            items, parsed = parse_workbook(io.BytesIO(file.read()))
        except Exception as exc:
            items, parsed = [], {"error": f"{type(exc).__name__}: {exc}", "rejects": [],
                                 "unmapped_units": {}}
        if parsed.get("error"):
            flash(parsed["error"], "error")
        else:
            conn = get_db()
            try:
                result = upsert_items(conn, items, _u(),
                                      source=file.filename[:120])
            except Exception as exc:
                # A second import running at the same time (a double-clicked
                # Import button is enough) hits the UNIQUE on code and raises.
                # On PostgreSQL that failure also aborts the transaction, so
                # roll back and say so instead of returning a 500 page: the
                # upsert is by code, so simply running the import again
                # reconciles whatever landed before the error.
                try:
                    conn.rollback()
                except Exception:
                    pass
                result = None
                flash(f"Import failed part-way ({type(exc).__name__}). Nothing was "
                      f"corrupted — run the import again to finish it.", "error")
            finally:
                conn.close()
            if result is not None:
                flash(f"{result['added']} added, {result['updated']} updated, "
                      f"{result['unchanged']} unchanged, "
                      f"{len(parsed.get('rejects') or [])} rejected.", "success")
    conn = get_db()
    try:
        stats = catalogue_stats(conn)
    finally:
        conn.close()
    return render_template("approvals/catalogue.html", active="procurement",
                           stats=stats, result=result, parsed=parsed)


@bp.route("/new", methods=["POST"])
@login_required
@permission_required("proc_create")
def create():
    from app.approvals import english_only
    bad_lang = english_only.arabic_in_form(request.form)
    if bad_lang:
        flash(english_only.REFUSAL + ", ".join(bad_lang) + ".", "error")
        return redirect(url_for("approvals.new"))
    can_price = _can_price()
    header = _parse_header(request.form, can_price)
    # Nobody states unit, stock or supplier on a REQUEST form.
    items = _parse_items(request.form, can_price, can_buy=False)
    # Refused before anything is written: a request stored with a guessed
    # expenditure type is already on the wrong ladder.
    bad_kind = _kind_refusal(header) or _req_date_refusal(header["req_del_date"])
    if not header["title"] or not items or bad_kind:
        flash(bad_kind or "A title and at least one line item are required.", "error")
        return redirect(url_for("approvals.new"))
    submit = request.form.get("action") != "draft"
    # priced=None -> inferred from the total: a requester's locked (zero-value)
    # request is 'unpriced' and routed to the pricing gate; a Purchasing-priced
    # one is 'priced'.
    # Submitted separately (below) so a refusal — e.g. the requester is the only
    # possible signer of a rung and nothing sits above that role — reaches them
    # as a message instead of leaving a silent draft.
    pr_id, pr_no = svc.create_pr(header, items, _u(), ip=_ip(), submit=False)
    # Cross-module mesh: a PR raised from a maintenance ticket keeps a
    # persistent two-way link (ticket page lists it; goods receipt notifies
    # the ticket). The hidden from_ticket field is set by the prefill flow.
    ft = (request.form.get("from_ticket") or "").strip()
    if ft.isdigit():
        from app.db import get_db
        conn = get_db()
        try:
            trow = conn.execute("SELECT id, ticket_no FROM mnt_tickets WHERE id=?",
                                (int(ft),)).fetchone()
        except Exception:
            trow = None
        finally:
            conn.close()
        if trow:
            svc.link_source(pr_id, "maintenance", f"ticket:{trow['id']}", _u(), ip=_ip())
    n = _save_attachments(pr_id, _u())
    flash(f"Purchase request {pr_no} created." + (f" {n} file(s) attached." if n else ""),
          "success")
    _save_item_photos(pr_id, items)
    from flask import session as _s
    _s["chat_new"] = "pr:%s" % pr_id   # the detail page offers 'Share' once
    if submit:
        ok, msg = svc.submit_pr(pr_id, _u(), ip=_ip())
        if not ok:
            flash(_submit_error(msg), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


def _submit_error(msg):
    """Human-readable reason a submit was refused, in the reader's language for the
    one case the reader has to act on (no superior above their own role)."""
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    if msg == "no_eligible_approver":
        return ui["esc_blocked_flash"]
    if msg in ("dept_required", "cost_object_required", "so_unknown", "so_closed",
               "fc_unknown", "fc_expired", "fc_unapproved"):
        return ui[msg + "_flash"]
    return f"Could not submit ({msg})."


@bp.route("/pr/<int:pr_id>/edit", methods=["GET"])
@login_required
@permission_required("proc_create")
def edit(pr_id):
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    pr = bundle["pr"]
    if pr["status"] not in ("draft", "rejected"):
        flash("Only draft or rejected requests can be edited.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    if pr["requester"] != (_u() or {}).get("username") and not user_can("proc_admin"):
        abort(403)
    prefill = {"title": pr.get("title"), "request_for": pr.get("request_for"),
               # without the kind the Request-for box opens hidden and its value can't be seen
               "request_for_kind": pr.get("request_for_kind") or ("other" if pr.get("request_for") else ""),
               "department": pr.get("department"), "notes": pr.get("notes"),
               "vendor": pr.get("vendor"), "payment_condition": pr.get("payment_condition"),
               "delivery_condition": pr.get("delivery_condition"), "currency": pr.get("currency"),
               "req_del_date": pr.get("req_del_date"), "asset_code": pr.get("asset_code"),
               "tax_rate": pr.get("tax_rate"),
               "expenditure_kind": pr.get("expenditure_kind"),
               "so_no": pr.get("so_no"), "cost_center": pr.get("cost_center"),
               "forecast_ref": pr.get("forecast_ref")}
    return render_template("approvals/new.html", active="proc_list",
                           lock_hint=_LOCK_HINT.get(_lang(), _LOCK_HINT["en"]),
                           desc_ph=_DESC_PH.get(_lang(), _DESC_PH["en"]),
                           can_buy=user_can("proc_purchasing") or user_can("proc_admin"),
                           fields=svc.visible_fields(),
                           vendors=svc.list_vendors(), units=C.PR_UNITS, pack_units=C.PACK_UNITS,
                           sales_orders=svc.list_sales_orders(),
                           forecasts=svc.list_forecasts(active_only=True),
                           currencies=C.CURRENCIES, payments=C.PAYMENT_CONDITIONS,
                           deliveries=C.DELIVERY_CONDITIONS, departments=svc.list_departments(),
                           matrix=C.ACTIVE_MATRIX, ladder=C.LADDER,
                           dept_matrices=svc.all_dept_matrices(),
                           stage_labels=C.STAGE_LABELS, prefill=prefill,
                           hr_depts=_hr_depts(),
                           # the page source must not carry prices the reader may not see
                           editing=pr, edit_items=bundle["items"] if svc.money_view(_u(), pr) == "full" else [
                               {k: v for k, v in it.items() if k not in (
                                   "unit_price", "est_cost", "net_price", "disc_type", "disc_value",
                                   "disc_amount", "last_order_price", "cost")}
                               for it in bundle["items"]],
                           item_categories=svc.item_categories(),
                           can_price=_can_price())


@bp.route("/pr/<int:pr_id>/edit", methods=["POST"])
@login_required
@permission_required("proc_create")
def edit_save(pr_id):
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    if bundle["pr"]["requester"] != (_u() or {}).get("username") and not user_can("proc_admin"):
        abort(403)
    can_price = _can_price()
    from app.approvals import english_only
    bad_lang = english_only.arabic_in_form(request.form)
    if bad_lang:
        flash(english_only.REFUSAL + ", ".join(bad_lang) + ".", "error")
        return redirect(url_for("approvals.edit", pr_id=pr_id))
    header = _parse_header(request.form, can_price, existing=bundle["pr"])
    # Nobody states unit, stock or supplier on a REQUEST form.
    items = _parse_items(request.form, can_price, can_buy=False)
    # Same refusal on the re-file after a rejection, which is where a CAPEX
    # request would otherwise be downgraded on its way back through.
    bad_kind = _kind_refusal(header) or _req_date_refusal(header["req_del_date"],
                                                          bundle["pr"].get("req_del_date"))
    if not header["title"] or not items or bad_kind:
        flash(bad_kind or "A title and at least one line item are required.", "error")
        return redirect(url_for("approvals.edit", pr_id=pr_id))
    ok, msg = svc.update_pr(pr_id, header, items, _u(), ip=_ip(), can_price=can_price)
    if not ok:
        _issued = ("A line that already had stock issued against it cannot be removed "
                   "or changed to another item. Reverse the stock issue on that line first.")
        flash({"issued_line_removed": _issued, "issued_line_changed": _issued}.get(
            msg, f"Could not save ({msg})."), "error")
        return redirect(url_for("approvals.edit", pr_id=pr_id))
    _save_attachments(pr_id, _u())
    _save_item_photos(pr_id, items)
    if request.form.get("action") != "draft":
        ok, msg = svc.submit_pr(pr_id, _u(), ip=_ip())
        flash("Saved and submitted for approval." if ok else _submit_error(msg),
              "success" if ok else "error")
    else:
        flash("Draft saved.", "success")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


# --------------------------------------------------------------------------
# Detail + actions
# --------------------------------------------------------------------------
@bp.route("/pr/<int:pr_id>/preview")
@login_required
@permission_required("proc_view")
def preview(pr_id):
    """The request list's "List + preview" pane: a slim read-only fragment.

    Never more than the request page shows this reader, and less: no audit trail,
    no tracker, no prices — the total only with a money view, as on the list. No
    side effects either (no stock-posting retry, no fast-signature stamp): a row
    glanced at in a list is not a request opened. _requester_scope 404s a plain
    requester on anyone else's request before this runs."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    pr = bundle["pr"]
    return render_template("approvals/_preview.html", pr=pr, items=bundle["items"],
                           steps=[s for s in bundle["steps"] if s.get("status") != "skipped"],
                           money=svc.money_view(_u(), pr, bundle["steps"]),
                           waiting=svc.waiting_on([pr]).get(pr["id"]), stage_labels=C.STAGE_LABELS)


@bp.route("/pr/<int:pr_id>/next")
@login_required
@permission_required("proc_view")
def pr_next(pr_id):
    """Next request waiting for this user's signature after pr_id — the request
    page's Next button when it was not opened from a list (bell, email, link).
    The queue is newest first (id DESC), so "next" is the next older one; past
    the oldest it wraps to the newest. pr_id need not be in the queue any more:
    it usually just left it, because this user signed it."""
    ids = [p["id"] for p in svc.my_queue(_u()) if p["id"] != pr_id]
    nxt = next((i for i in ids if i < pr_id), ids[0] if ids else None)
    if nxt is None:
        flash("No other request is waiting for your signature.", "info")
        return redirect(url_for("approvals.index"))
    return redirect(url_for("approvals.detail", pr_id=nxt))


def _back_to_requester(pr, step):
    """May this signer return the request to whoever raised it (svc.send_back, to_seq 0)?"""
    if not step or step["stage"] != C.PRICING_GATE_STAGE:
        return False
    conn = get_db()
    try:
        return svc.requester_can_fix(conn, pr)
    finally:
        conn.close()


@bp.route("/pr/<int:pr_id>")
@login_required
@permission_required("proc_view")
def detail(pr_id):
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    user = _u()
    svc.post_stock_postings(pr_id, user)   # opportunistic retry; never raises
    pr = bundle["pr"]
    # Escalation stamp -> one readable sentence per step, in the reader's language
    # (the stored value is a role-key list, so it cannot use data-i18n).
    _lang = (user or {}).get("lang_pref") or "en"
    _ui = svc.labels(_lang)["ui"]
    for s in bundle["steps"]:
        if s.get("esc_from"):
            s["esc_why"] = (_ui["esc_from_to"] % {
                "from": svc.role_names(s["esc_from"], _lang),
                "to": svc.role_names(s["esc_role"], _lang)}) \
                if s.get("esc_role") else _ui["esc_stuck"]
    # The current rung may hold several parallel steps; find the one this user
    # can act on (if any), and the labels of everyone currently on the rung.
    actionable = None
    current_stages = []
    if pr["status"] == "pending":
        cur = [s for s in bundle["steps"]
               if s["seq"] == pr["current_seq"] and s["status"] == "pending"]
        current_stages = [s["stage"] for s in cur]
        # can_act_step, not can_act: an escalated rung is signed by the superior.
        actionable = next((s for s in cur if svc.can_act_step(user, s)), None)
    # Later approver waiting their turn (can't act until earlier rungs finish)?
    queued = False
    if pr["status"] == "pending" and not actionable:
        for s in bundle["steps"]:
            if s["status"] == "pending" and s["seq"] != pr["current_seq"] \
               and svc.can_act_step(user, s):
                queued = s
                break
    # Management-only fast-signature report: note when a signer first opened a
    # rung they may sign (current or queued). Invisible to them; never raises.
    fastsign.record_open((user or {}).get("username"), pr_id,
                         [s["id"] for s in (actionable, queued) if s])
    queued = bool(queued)
    has_sig = bool((user or {}).get("has_sig") or (user or {}).get("sig_png"))
    # DOAM Table 5 — the English source wording behind the proc.act.* i18n keys,
    # so the action box says what THIS signature is before the client swaps in
    # the reader's language (and still says it if the key is ever missing).
    _act = (actionable or {}).get("action") or "approve"
    act_why = C.STEP_ACTION_WHY[_act]
    act_sign = "%s & sign" % C.STEP_ACTION_LABELS[_act]
    # DOAM Table 4 L2 — PD owns production/maintenance, SC-D owns operational and
    # inventory replenishment. Only shown when one of them was actually left off.
    # The sentence names the director who is actually ON the ladder, not the
    # classifier's verdict: dept_ladder applies the split to the DOAM floor and
    # then merges the department responsibility matrix back on top, which can
    # leave the OTHER director on. The verdict is only consulted to confirm the
    # split is WHY one of them is missing (rather than a short ladder), and it
    # rides along on the bundle get_pr already built — no second connection.
    _on = {s["stage"] for s in bundle["steps"]}
    l2_dom = ("plant" if "factory_manager" in _on and "scd" not in _on else
              "supply_chain" if "scd" in _on and "factory_manager" not in _on else None)
    # The domain note applies only to requests using the earlier director ladder.
    if "control" in _on or not bundle.get("l2_domain"):
        l2_dom = None
    # Same wording as the proc.l2.* i18n keys, so the pre-swap render and the
    # English dictionary do not drift apart.
    l2_note = ("DOAM Table 4: the Plant Director owns production and maintenance "
               "commitments, so he is the only L2 signature on this request. The "
               "Supply Chain Director does not sign it." if l2_dom == "plant" else
               "DOAM Table 4: the Supply Chain Director owns operational and "
               "inventory replenishment, so he is the only L2 signature on this "
               "request. The Plant Director does not sign it." if l2_dom else "")
    cur_label = " + ".join(C.stage_label(s) for s in current_stages) if current_stages else None
    can_purchasing = user_can("proc_purchasing")
    can_receive = can_purchasing or user_can("proc_receive")
    is_priced = (pr.get("pricing_status") or "priced") == "priced"
    # Cross-module mesh: live warehouse availability for spare-linked lines and
    # a clickable origin (the maintenance ticket / spare this PR came from).
    spare_live = {}
    sids = [it.get("spare_id") for it in bundle["items"] if it.get("spare_id")]
    if sids:
        from app.db import get_db
        conn = get_db()
        try:
            ph = ",".join("?" for _ in sids)
            for r in conn.execute(
                    f"SELECT id, stock_qty, reserved_qty, uom FROM mnt_spare_parts "
                    f"WHERE id IN ({ph})", tuple(sids)).fetchall():
                spare_live[r["id"]] = {
                    "available": round(float(r["stock_qty"] or 0) - float(r["reserved_qty"] or 0), 2),
                    "uom": r["uom"] or ""}
        except Exception:
            spare_live = {}
        finally:
            conn.close()
    source_link = None
    src = str(pr.get("source_ref") or "")
    if pr.get("source_module") == "maintenance" and ":" in src:
        kind, _, sid = src.partition(":")
        if sid.isdigit():
            if kind == "ticket":
                source_link = {"label": f"Maintenance ticket #{sid}",
                               "url": url_for("maintenance.ticket_detail", tid=int(sid))}
            elif kind == "spare":
                source_link = {"label": f"Spare part #{sid} (auto-reorder)",
                               "url": url_for("maintenance.spare_profile", sid=int(sid))}
            elif kind == "preorder":
                source_link = {"label": f"Machine #{sid} (predictive pre-order)",
                               "url": url_for("maintenance.machine_profile", mid=int(sid))}
    # Catalogue cost REFERENCE for the pricing gate — Purchasing only. Built
    # solely when the reader holds proc_purchasing, so it never reaches a
    # requester's render context at all.
    item_costs = (svc.item_costs([it.get("item_id") for it in bundle["items"]])
                  if can_purchasing and not price_blind() else {})
    # Purchasing can enter pricing while the PR is still being decided — and
    # change it whenever the request sits on Purchasing's own rung again: a
    # signer above who sends it back "for prices" lands it there already priced,
    # and the form used to stay shut, leaving Purchasing nothing to edit.
    # price_pr() re-collects every signature the changed terms touch.
    reprice = (is_priced and pr["status"] == "pending"
               and C.PRICING_GATE_STAGE in current_stages)
    needs_pricing = (can_purchasing and (not is_priced or reprice)
                     and pr["status"] in ("draft", "rejected", "pending"))
    # Requesters don't see commercial figures until Purchasing has priced the PR.
    money = svc.money_view(user, pr, bundle["steps"])
    show_commercial = _shows_commercial(pr, money)
    # Silent market check: what it found, for a reader who may see prices only
    # (None otherwise — nothing priced reaches the page).
    market = market_check.page_view(pr, bundle["items"], actionable, show_commercial)
    vendors = svc.list_vendors()
    # The competitive-quote rule, with its numbers, from the SAME function the
    # Purchasing sign-off is gated on — the badge used the pre-DOAM flat rule
    # on the pre-VAT total and could say "done" while the gate refused.
    _c = svc.get_db()   # detail() imports get_db locally further down
    try:
        rfq = svc.rfq_requirement(_c, pr)
        # A rung past Purchasing that the quote rule blocks: banner + no Approve.
        quote_wait = svc.quote_wait(_c, pr)
        # Codes a scan / typed code may match, per receivable line.
        rcv_codes = rcvscan.line_codes(_c, bundle["items"]) if can_receive else {}
    finally:
        _c.close()
    # ?sign=1 (the Sign now link of a sign prompt) opens at the decision box, but
    # only for someone who may sign the current rung now; anyone else gets the page.
    sign_now = (request.args.get("sign") == "1" and bool(actionable)
                and not (pr.get("hold_reason") or "").strip())
    # The audit trail is the super admin's alone (owner, 2026-11-29). The reasons
    # it carried are lifted out first, then the rows are not sent to anyone else.
    reasons = svc.pr_reasons(bundle["events"], pr, show_commercial, bundle["steps"])
    # Every send-back, drawn over the ladder (owner, 2026-12-23).
    sb_hist = svc.sendback_history(bundle["events"], pr, bundle["steps"], reasons, show_commercial)
    # The Warehouse Manager reads the trail too (owner, 2026-12-06).
    if (user or {}).get("role") not in ("super_admin", "warehouse_manager"):
        bundle["events"] = []
    if (user or {}).get("role") != "super_admin":
        reasons["wh_revised"] = []   # "Revised by the warehouse": super admin only (owner, 2026-11-29)
    # "Where is my request?" — a broken estimate must never cost the page.
    try:
        trk = (_track.tracker(pr, bundle["steps"])      # super admin only, for now
               if (user or {}).get("role") == "super_admin" else None)
    except Exception:
        trk = None
    if pr["status"] in svc._HISTORY_STATUSES:
        try:      # past approval the tracker follows the goods — for everyone who can open it
            dv = _otw.delivery_track(pr)
            trk = dict(trk or {}, delivery=dv)
        except Exception:
            pass
    # The super admin's trail as a table; [] for everyone else (emptied above).
    atr = (_otw.audit_view(bundle["events"], _lang, money, blind=price_blind(user))
           if bundle["events"] else None)
    _wh_review = bool(actionable and actionable.get("stage") in C.WAREHOUSE_STAGES)
    if _wh_review:                     # consumption hint, one query for all lines
        svc.attach_consumption(pr, bundle["items"])
    try:      # Reminder button (2+ days at one signature) — never costs the page
        from app.approvals import remind as _remind
        remind = _remind.page_state(pr, bundle["steps"], user)
    except Exception:
        remind = None
    try:      # a pending PO revision: whose confirmation it waits for (header badge)
        rev_wait = svc.waiting_on([dict(pr)]).get(pr["id"])
        rev_wait = rev_wait if (rev_wait or {}).get("kind") == "revision" else None
    except Exception:
        rev_wait = None
    return render_template("approvals/detail.html", active="proc_list", sign_now=sign_now,
                           remind=remind, rev_wait=rev_wait,
                           trk=trk, atr=atr, reasons=reasons, sb_hist=sb_hist,
                           req_users=(svc.active_users_brief() if (user or {}).get("role") == "super_admin" else []),
                           stock_issues=svc.stock_posting_issues(pr_id),
                           stock_skipped=svc.stock_posting_issues(pr_id, ("skipped",)),
                           fields=svc.visible_fields(),
                           # Approved suppliers, for the per-line supplier boxes
                           # at the pricing gate. Free text is still allowed —
                           # a select cannot hold a supplier not in its options,
                           # and vendor_approved() is the real control.
                           vendors=vendors,
                           # Prefills the payment terms on the RFQ / quote forms.
                           vendor_terms={(v.get("name") or "").strip().lower(): v["payment_terms"]
                                         for v in vendors if v.get("payment_terms")},
                           quote_terms=C.QUOTE_PAYMENT_TERMS, vat_rate=C.QUOTE_VAT_RATE,
                           b=bundle, pr=pr, actionable=actionable, has_sig=has_sig,
                           wh_photos=_wh_photo_ids(bundle["attachments"]) if price_blind() else (),
                           # The rungs THIS request could go back to. Built from
                           # its own steps, not a generic ladder: a request whose
                           # value never reached the CFO has no CFO rung to
                           # return to.
                           back_rungs=(svc.rungs_behind(bundle["steps"],
                                                       pr.get("current_seq"))
                                       if actionable else []),
                           back_req=_back_to_requester(pr, actionable),
                           # a send-back in force: its lines, what moved, what is locked
                           sbv=svc.sendback_view(pr, bundle["items"], bundle["steps"],
                                                 show_commercial),
                           act_why=act_why, act_sign=act_sign,
                           l2_domain=l2_dom, l2_note=l2_note,
                           # Rung names in the reader's language; English keeps
                           # the DOAM wording C.stage_label prints on the PDF.
                           stage_label=(C.stage_label if _lang == "en" else
                                        lambda s, _m=svc.labels(_lang)["stage"]:
                                        _m.get(s) or C.stage_label(s)),
                           queued=queued,
                           current_stage_label=cur_label, amounts=svc.pr_amounts(pr),
                           match=svc.three_way_match(pr_id),
                           quote_cmp=svc.quote_comparison(bundle.get("quotes", [])),
                           quote_matrix=svc.quote_matrix(bundle["items"], bundle.get("quotes", [])),
                           budget=svc.budget_status(pr.get("department")) if money == "full" and C.BUDGET_CONTROL else None,
                           budget_on=C.BUDGET_CONTROL,
                           # monthly budget (owner 2026-12-14): the strip, and the CFO stage's panel
                           mb=_mb_view(pr, money, user),
                           can_purchasing=can_purchasing, can_receive=can_receive, is_priced=is_priced,
                           rcv_codes=rcv_codes,
                           # Offering a form the viewer cannot submit is worse
                           # than hiding it: Purchasing no longer releases payment.
                           can_pay=user_can("proc_pay"),
                           # DOAM §4.3: only someone who could sign Finance/CFO/MD
                           # is offered the advance-authorisation control.
                           can_advance=any(svc.can_act(user, s)
                                           for s in ("finance", "cfo", "ceo")),
                           needs_pricing=needs_pricing, reprice=reprice,
                           show_commercial=show_commercial,
                           money=money, money_full=(money == "full"),
                           # The warehouse rung may correct quantities, but only
                           # while the request is still worth nothing — after
                           # pricing a quantity moves a signed total.
                           # An issue can be unwound by the warehouse rung or a
                           # procurement admin, and — unlike the review panel —
                           # ALSO on a request the issue itself closed, which is
                           # exactly the case that needs unwinding.
                           can_reverse_issue=bool(
                               (not is_priced)
                               and pr["status"] in ("pending", "closed", "rejected")
                               and ((actionable
                                     and actionable["stage"] == "warehouse")
                                    or user_can("proc_admin")
                                    or svc.can_act_step(
                                        user, {"stage": "warehouse", "pr_id": pr["id"]}))),
                           # `is_priced` is deliberately NOT a condition here any
                           # more (2026-10-13). It used to hide this panel the
                           # moment a request carried money, which meant a buyer
                           # could neutralise the warehouse rung by pricing on
                           # arrival — the service now allows the correction and
                           # rebuilds the ladder, so the screen must offer it.
                           wh_review=_wh_review,
                           # act_on_step refuses the WH rung while lines lack these
                           wh_missing=svc.wh_fields_missing(bundle["items"]) if _wh_review else [],
                           item_classes=C.ITEM_CLASSES, item_class_labels=C.ITEM_CLASS_LABELS,
                           currencies=C.CURRENCIES, payments=C.PAYMENT_CONDITIONS,
                           quote_wait=quote_wait,
                           rfq_min=rfq["required"], rfq_have=rfq["have"],
                           rfq_value=rfq["value"], rfq_threshold=C.RFQ_VALUE_THRESHOLD,
                           # Who to ask for a price, defaulted to the vendors the
                           # lines already name (the header vendor covers a line
                           # that names none).
                           rfq_vendors=[v for v in svc.po_groups(bundle["items"], pr) if v],
                           rfq_required=rfq["required"] > 0,
                           rfq_locked=(pr["status"] in ("approved", "po_issued", "in_transit",
                                                        "partially_received",
                                                        "received", "closed", "cancelled")),
                           # DOAM §6: whether this request needs an engineering
                           # justification, which one it cites, and the approved
                           # reports Purchasing can choose from. Computed here so
                           # the page only shows the control when it applies —
                           # a picker on an IT stationery order is noise.
                           **_ejr_context(pr_id, pr),
                           # DOAM §4.4: how far each line departs from its target
                           # price / stock ceiling. Fails soft — a grading error
                           # must never take the request page down with it.
                           deviation=_deviation_context(pr_id, pr),
                           # Unusual quantity against the department's own
                           # history (qtyflag.py). Informs only; fails soft.
                           qty_flags=_qty_flags(pr, bundle["items"]),
                           qty_flag_recent=bool(svc.sees_all_prs(user) or actionable),
                           # Control D: new supplier + large first order.
                           newvendor=_newvendor_context(pr, bundle, actionable, money),
                           # Audit 3.4-b9b: the record's own retention date, and
                           # whether it has passed. Shown on every request, not
                           # only the eligible ones — "kept until 2031" is the
                           # fact an auditor asks for.
                           retention=svc.retention_state(pr),
                           # DOAM §4.1 t7 / §4.2 t4 — the business-case panel is
                           # rendered only for a request that has actually
                           # reached the tier, on the SAME committed EGP figure
                           # the gate refuses on.
                           business_case_required=(
                               is_priced and bool(money) and svc.egp_commitment(pr) > C.BUSINESS_CASE_OVER),
                           can_dispose=user_can("proc_admin"),
                           spare_live=spare_live, source_link=source_link,
                           item_costs=item_costs,
                           # Escalation stamps are DB-stored role keys: their names
                           # and the explanatory sentences are resolved server-side.
                           L=svc.labels(_lang),
                           # Online price comparison: Financial Control and up.
                           # The search text is prefilled from the line itself.
                           ps_queries=({it["id"]: _ps_line_query(it) for it in bundle["items"]}
                                       if user_can("proc_price_search") else None),
                           ps_refs=(_ps_refs(bundle, show_commercial)
                                    if user_can("proc_price_search") else None),
                           market=market,
                           is_owner=(pr["requester"] == (user or {}).get("username")))


# --------------------------------------------------------------------------
# Online price comparison for a request's lines (proc_price_search)
# --------------------------------------------------------------------------
_PS_MAX_LINES = 25


def _shows_commercial(pr, money):
    """THE rule for the request page's Unit price column (and every other
    commercial figure there): requesters see none until Purchasing has priced
    the request, and only a reader with a money view sees any."""
    is_priced = (pr.get("pricing_status") or "priced") == "priced"
    return (is_priced or user_can("proc_purchasing")) and bool(money)


# One definition, shared with the background market check (market_check.py).
_ps_unit_cost = market_check.unit_cost


def _ps_refs(bundle, shown=None):
    """{line_id: {"unit_price", "currency", "vat"}} — what the request pays per
    unit of each line (net, VAT included, as store prices are), to compare the
    offers against — or None when this reader may not see the request's prices
    (same rule as the Unit price column, decided here on the server; `shown` is
    that rule when the caller already has it). unit_price is None while the
    line is not priced."""
    pr = bundle["pr"]
    if shown is None:
        shown = _shows_commercial(pr, svc.money_view(_u(), pr, bundle["steps"]))
    if not shown:
        return None
    cur = (pr.get("currency") or "EGP").upper()
    try:
        vat = max(float(pr.get("tax_rate") or 0), 0.0)
    except (TypeError, ValueError):
        vat = 0.0
    return {it["id"]: {"unit_price": _ps_unit_cost(it, vat), "currency": cur, "vat": vat}
            for it in bundle["items"]}


_ps_line_query = market_check.line_query


def _ps_line_bundle(pr_id):
    """The request bundle when this user may view it; aborts otherwise."""
    bundle = svc.get_pr(pr_id)
    if not bundle or not svc.can_view_pr(_u(), bundle["pr"]):
        abort(404)
    return bundle


def _ps_audit(pr_id, results):
    """Who looked up which price, on the request's own trail (fresh searches only)."""
    done = [r for r in results if r.get("ok") and not r.get("cached")]
    if not done:
        return
    conn = get_db()
    try:
        for r in done:
            svc.audit(conn, pr_id, (_u() or {}).get("username"), "price_search",
                      r.get("query") or "", ip=_ip())
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


@bp.route("/pr/<int:pr_id>/price-search", methods=["POST"])
@login_required
@permission_required("proc_price_search")
def price_search(pr_id):
    bundle = _ps_line_bundle(pr_id)
    data = request.get_json(silent=True) or {}
    it = next((i for i in bundle["items"] if str(i["id"]) == str(data.get("line_id"))), None)
    if it is None:
        return jsonify(ok=False, error="bad_line", message="That line is not on this request."), 404
    from app.services import garamento as gm
    q = str(data.get("query") or "").strip() or _ps_line_query(it)
    res = gm.price_search(q, lang=(_u() or {}).get("lang_pref") or "en",
                          fresh=bool(data.get("fresh")))
    _ps_audit(pr_id, [res])
    status = 400 if res.get("error") == "bad_query" else 200
    refs = _ps_refs(bundle)
    return jsonify(dict(res, line_id=it["id"], ref=(refs or {}).get(it["id"]))), status


@bp.route("/pr/<int:pr_id>/price-search-all", methods=["POST"])
@login_required
@permission_required("proc_price_search")
def price_search_all(pr_id):
    """Every line of the request (max 25). The page asks in small batches
    (`line_ids`) so no single request runs for minutes on a phone network."""
    from concurrent.futures import ThreadPoolExecutor
    from app.services import garamento as gm
    bundle = _ps_line_bundle(pr_id)
    data = request.get_json(silent=True) or {}
    items = bundle["items"][:_PS_MAX_LINES]
    want = data.get("line_ids")
    if isinstance(want, list):
        want = {str(x) for x in want}
        items = [it for it in items if str(it["id"]) in want]
    fresh, lang = bool(data.get("fresh")), (_u() or {}).get("lang_pref") or "en"
    # 2 at a time (the page asks for 2 per call): each search already runs 3 web
    # searches + SerpAPI and up to 10 page checks of its own.
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda it: gm.price_search(_ps_line_query(it), lang=lang,
                                                           fresh=fresh), items))
    _ps_audit(pr_id, results)
    refs = _ps_refs(bundle)
    lines = [{"line_id": it["id"], "item": it.get("item") or "", "qty": it.get("qty"),
              "unit": it.get("unit") or "", "result": dict(r, ref=(refs or {}).get(it["id"]))}
             for it, r in zip(items, results)]
    return jsonify(ok=True, lines=lines, truncated=len(bundle["items"]) > _PS_MAX_LINES)


@bp.route("/pr/<int:pr_id>/stock-postings/retry", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def retry_stock_postings(pr_id):
    r = svc.post_stock_postings(pr_id, _u(), manual=True)
    if r["failed"] or svc.stock_posting_issues(pr_id):
        flash("Some stock postings still need attention. Check the store before retrying.", "error")
    else:
        flash("Stock posting retry completed.", "success")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/stock-postings/<int:posting_id>/resolve", methods=["POST"])
@login_required
@permission_required("proc_purchasing", "proc_admin")
def resolve_stuck_posting(pr_id, posting_id):
    ok, code = svc.resolve_stuck_posting(
        pr_id, posting_id, request.form.get("outcome"), request.form.get("note"), _u(), ip=_ip())
    messages = {
        "posted": "Stock posting marked as posted after checking the store.",
        "failed": "Stock posting marked as failed. You can retry it now.",
        "bad_outcome": "Choose posted or failed to resolve the stock posting.",
        "note_required": "Enter a note about checking the store.",
        "not_stuck": "This stock posting is no longer stuck in posting.",
    }
    flash(messages[code], "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


# --------------------------------------------------------------------------
# Multi-quote comparison
# --------------------------------------------------------------------------
def _posted_line_prices(f, items):
    """{pr_item_id: raw unit price} for the uprice_<id> boxes the form sent."""
    return {it["id"]: f.get("uprice_%s" % it["id"]) for it in items
            if ("uprice_%s" % it["id"]) in f}


def _posted_discounts(f, items, prefix):
    """{pr_item_id: (type, raw value)} for the <prefix>type_<id> / <prefix>_<id>
    discount boxes the form sent. Discounts are Purchasing's alone: anybody else
    gets an empty map, so a hand-crafted post cannot set one."""
    if not user_can("proc_purchasing"):
        return {}
    return {it["id"]: (f.get("%stype_%s" % (prefix, it["id"])), f.get("%s_%s" % (prefix, it["id"])))
            for it in items if ("%s_%s" % (prefix, it["id"])) in f}


def _posted_quote_discount(f):
    """The quotation-level discount fields, Purchasing only (see above)."""
    if not user_can("proc_purchasing") or "disc_value" not in f:
        return {}
    return {"disc_type": f.get("disc_type"), "disc_value": f.get("disc_value")}


def _quote_upload():
    """(filename, content_type, base64, error) for the posted quotation file.
    All None when no file was sent; error is the flash text when it is refused."""
    file = request.files.get("file")
    if not (file and file.filename):
        return None, None, None, None
    if not file.filename.lower().endswith(_ATTACH_EXT):
        return None, None, None, "Unsupported quote file type."
    raw = file.read()
    if len(raw) > _MAX_ATTACH:
        return None, None, None, "Quote file too large (max 3 MB)."
    if not raw:
        return None, None, None, "Attach the supplier's quotation file."
    return (file.filename, file.mimetype or "application/octet-stream",
            base64.b64encode(raw).decode("ascii"), None)


@bp.route("/pr/<int:pr_id>/quote", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def add_quote(pr_id):
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    f = request.form
    lines = _posted_line_prices(f, bundle["items"])
    fn, ct, b64, bad = _quote_upload()
    if bad:          # a missing file is refused by the service, after the terms
        flash(bad, "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    if not f.get("vendor") or not (f.get("amount") or any(
            str(v or "").strip() for v in lines.values())):
        flash("Vendor and amount are required for a quote.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    ok, code = svc.add_quote(pr_id, {
        "vendor": f.get("vendor", "").strip(), "amount": f.get("amount"),
        "currency": f.get("currency", "EGP"), "fx_rate": f.get("fx_rate"),
        "lead_time_days": f.get("lead_time_days"),
        "warranty": f.get("warranty", "").strip(), "notes": f.get("notes", "").strip(),
        "payment_terms": f.get("payment_terms", "").strip(),
        "vat_applies": f.get("vat_applies", "1"),
        # The RFQ this quotation came back against, when it answers one.
        "rfq_id": f.get("rfq_id", "").strip(),
        # Unit price per request line; the amount is then their sum (service).
        "lines": lines,
        "line_discs": _posted_discounts(f, bundle["items"], "qdisc"),
        **_posted_quote_discount(f),
    }, _u(), filename=fn, content_type=ct, content_b64=b64, ip=_ip())
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash("Quote added." if ok else _QUOTE_ERRORS.get(code) or ui.get(str(code) + "_flash") or
          f"Could not add quote ({code}).", "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/quote/<int:quote_id>/choose", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def choose_quote(pr_id, quote_id):
    ok, msg = svc.choose_quote(pr_id, quote_id, _u(), ip=_ip())
    if not ok:
        flash(_QUOTE_ERRORS.get(msg) or f"Could not select quote ({msg}).", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    # The chosen offer's prices + VAT flow into the request's lines and total.
    ok2, msg2 = svc.apply_chosen_quote(pr_id, quote_id, _u(), ip=_ip())
    if ok2:
        flash("Quote selected — its prices and VAT are now the request's prices.", "success")
    else:
        flash("Quote selected.", "success")
        _flash_not_applied(msg2)
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/quote/<int:quote_id>/award/<int:item_id>", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def award_quote_line(pr_id, quote_id, item_id):
    """Per-line supplier choice: this quotation wins this one line."""
    ok, msg = svc.award_quote_line(pr_id, item_id, quote_id, _u(), ip=_ip())
    flash("Line awarded — its price, line discount and supplier are now on the request."
          if ok else _QUOTE_ERRORS.get(msg) or f"Could not award the line ({msg}).",
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id) + "#qtItems")   # the quotes' Per item tab


def _flash_not_applied(msg):
    """Why the chosen quotation's prices did not reach the request. A foreign
    quote with no rate is an ERROR, not a hint: the request keeps a value that
    is not the order, and Purchasing cannot sign it off until this is fixed."""
    flash({"no_lines": "Its prices were not applied: it has no per-item prices, so "
                       "enter each line's price in Pricing.",
           "quote_fx_required": "Its prices were NOT applied: the quotation is in a "
                                "foreign currency and has no FX rate to EGP. Edit the "
                                "quotation and enter its FX rate — Purchasing cannot "
                                "sign the request off until then.",
           "fx_required": "Its prices were NOT applied: the quotation is in a "
                          "foreign currency and has no FX rate to EGP. Edit the "
                          "quotation and enter its FX rate — Purchasing cannot "
                          "sign the request off until then.",
           "bad_currency": "Its prices were NOT applied: the quotation's currency is "
                           "not recognised. Edit the quotation and choose its currency.",
           "partial_other_currency": "Its prices were NOT applied: it prices only some "
                                     "lines, in another currency than the request. Add "
                                     "the other lines' prices to the quotation, or price "
                                     "the request in Pricing.",
           "demand_rungs_pending": "Its prices will apply once the warehouse has "
                                   "checked the request — save the quotation again then.",
           "line_locked": "Its prices were NOT applied: this request was sent back for "
                          "certain lines only, and they would change another line."}
          .get(msg) or _QUOTE_ERRORS.get(msg)
          or "Its prices were not applied. Enter them in Pricing.",
          "error" if msg in ("quote_fx_required", "fx_required", "bad_currency",
                             "partial_other_currency", "vendor_pending",
                             "vendor_blocked") else "warning")


# --- editing an RFQ and the quotations against it (spec §4 and §5) ----------
# Both sit behind proc_purchasing, the same permission that issues the RFQ and
# chooses the quote. Both refuse once the document has been acted on — an RFQ
# that has been answered, a quotation that has been chosen — because changing
# either afterwards rewrites what somebody already priced or signed against.
_RFQ_ERRORS = {
    "answered": "This RFQ has already been answered. Remove the quotation "
                "against it first, or issue a new RFQ.",
    "locked": "Sourcing is locked — this request is already approved, ordered, "
              "closed or cancelled.",
    "all_removed": "An RFQ has to ask for at least one line.",
    "terms_required": "Enter the payment terms you are asking the supplier for.",
    "not_found": "Request for quotation not found.",
    "unavailable": "Requests for quotation are not available on this database yet.",
}
# A send-back for chosen lines locks every other line (svc.send_back).
_LINE_LOCKED = ("This request was sent back for certain lines only, and this would "
                "change another line. Nothing was saved.")

_QUOTE_ERRORS = {
    "line_locked": _LINE_LOCKED,
    "chosen": "This is the chosen quotation. Choose another one first, then "
              "remove this.",
    "bad_currency": "Choose the quotation's currency from the list.",
    "quote_fx_required": "Enter the FX rate to EGP for a quotation in a foreign currency.",
    "self_quote_choice": "You raised this request, so you cannot choose or change its "
                         "chosen quotation. Another buyer — or a procurement admin — does it.",
    "locked": "This request is already approved, ordered, closed or cancelled.",
    "bad_amount": "Enter the quoted amount as a positive number.",
    "terms_required": "Enter the payment terms the supplier is offering.",
    "not_found": "Quotation not found.",
    "unavailable": "Could not reach the quotations table.",
    "attachment_required": "Attach the supplier's quotation file.",
    "no_attachment": "This quotation has no supplier file. Attach it (Edit this "
                     "quotation) before choosing it.",
    "no_line_price": "This quotation has no price for that line.",
    "vat_mismatch": "This quotation's VAT differs from the request's other priced lines. "
                    "A request has one VAT rate — choose a quotation with the same VAT "
                    "for this line, or enter its price in Pricing.",
    "partial_other_currency": "This quotation is in another currency than the request's "
                              "other priced lines. A request has one currency — choose a "
                              "quotation in the same currency for this line.",
    "awarded": "A line of this request is awarded to this quotation. Choose another "
               "supplier for that line first, then remove this.",
}


@bp.route("/pr/<int:pr_id>/rfq/<int:rfq_id>/edit", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def edit_rfq(pr_id, rfq_id):
    f = request.form
    ok, msg = svc.update_rfq(
        rfq_id, vendor=f.get("vendor"), reply_by=f.get("reply_by"),
        notes=f.get("notes"), keep_items=f.getlist("keep_items"),
        user=_u(), ip=_ip(), payment_terms=f.get("payment_terms"))
    flash(("No change." if msg == "no_change" else "Request for quotation updated.")
          if ok else _RFQ_ERRORS.get(msg, "Could not update the RFQ (%s)." % msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/quote/<int:quote_id>/edit", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def edit_quote(pr_id, quote_id):
    f = request.form
    data = {k: f.get(k) for k in ("vendor", "amount", "currency", "fx_rate", "lead_time_days",
                                  "warranty", "notes", "payment_terms", "vat_applies")
            if k in f}
    bundle = svc.get_pr(pr_id)
    lines = _posted_line_prices(f, bundle["items"]) if bundle else {}
    if lines:
        data["lines"] = lines
        data["line_discs"] = _posted_discounts(f, bundle["items"], "qdisc")
    data.update(_posted_quote_discount(f))
    fn, ct, b64, bad = _quote_upload()
    if bad:
        flash(bad, "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    ok, msg = svc.update_quote(quote_id, data, user=_u(), ip=_ip(),
                               filename=fn, content_type=ct, content_b64=b64, pr_id=pr_id)
    flash(("No change." if msg == "no_change" else "Quotation updated.")
          if ok else _QUOTE_ERRORS.get(msg, "Could not update the quotation (%s)." % msg),
          "success" if ok else "error")
    # Any save of the CHOSEN quotation (a correction, its FX rate, or its file
    # filed late) is re-applied: the request carries its prices, VAT and currency.
    chosen = ok and bundle and any(
        q.get("id") == quote_id and q.get("is_chosen") for q in bundle.get("quotes") or [])
    if chosen:
        ok2, msg2 = svc.apply_chosen_quote(pr_id, quote_id, _u(), ip=_ip())
        if ok2:
            flash("Quote selected — its prices and VAT are now the request's prices.", "success")
        else:
            _flash_not_applied(msg2)
    elif ok and msg != "no_change":
        # A quotation lines were awarded from (per-line choice) carries its
        # corrected figures to those lines, the same way.
        ok2, msg2 = svc.reaward_quote_lines(pr_id, quote_id, _u(), ip=_ip())
        if msg2 == "line_locked":
            _flash_not_applied(msg2)   # nothing moved, the award mark stays
        elif msg2 == "line_locked_partial":
            flash("Corrected prices were applied only to the lines this request was "
                  "sent back for; the other lines are locked.", "warning")
        elif not ok2:
            if msg2 in _QUOTE_ERRORS:
                flash(_QUOTE_ERRORS[msg2], "error")
            flash("A line awarded from this quotation could not take its corrected "
                  "figures, so it is no longer marked as awarded. Check that line's "
                  "price in Pricing.", "warning")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/quote/<int:quote_id>/delete", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def delete_quote(pr_id, quote_id):
    ok, msg = svc.delete_quote(quote_id, user=_u(), ip=_ip())
    flash("Quotation removed." if ok
          else _QUOTE_ERRORS.get(msg, "Could not remove the quotation (%s)." % msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


def _qty_flags(pr, items):
    """{line id: qtyflag result} — {} when the check cannot run."""
    from app.approvals import qtyflag
    try:
        conn = get_db()
        try:
            return qtyflag.for_pr(conn, pr, items)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — a hint must not take the page down
        current_app.logger.warning("qty flags unavailable for PR %s: %s", pr.get("id"), exc)
        return {}


def _newvendor_context(pr, bundle, actionable, money):
    """Control D (new_vendor.py) for the request page, or None when every
    supplier has history. Fails soft: act_on_step still enforces the control."""
    if not C.NEWVENDOR_REVIEW_REQUIRED:     # Control D off (owner 2026-12-04)
        return None
    from app.approvals import new_vendor as NV
    try:
        conn = get_db()
        try:
            a = NV.assess(conn, pr, items=bundle["items"])
            if not a["new"]:
                return None
            revs = NV.reviews(conn, pr["id"])
            fps = {r["fingerprint"] for r in revs}
            open_a = NV.open_review(conn, pr, a, done=fps, steps=bundle["steps"])
            return {"new": a["new"], "flagged": bool(a["flagged"]), "threshold": a["threshold"],
                    "open": bool(open_a),
                    # Done for THESE suppliers, not a review of an earlier one
                    # (or nothing left to sign after a vendor-master edit).
                    "done": bool(a["flagged"]) and (a["fingerprint"] in fps
                                                    or bool(fps and not open_a)),
                    "required_here": bool(open_a and actionable
                                          and actionable["stage"] in NV.FINANCE_STAGES),
                    "reviews": revs, "checks": NV.CHECKS,
                    "show_value": bool(money)}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — fail soft, but never in silence
        current_app.logger.warning("new-supplier panel unavailable for PR %s: %s",
                                   pr.get("id"), exc)
        return None


def _deviation_context(pr_id, pr):
    """DOAM §4.4 grading for one request, or None when there is nothing to show
    (an unpriced request, or every line on plan)."""
    if (pr.get("pricing_status") or "priced") != "priced":
        return None
    try:
        conn = get_db()
        try:
            dev = svc.deviation_findings(conn, pr_id)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — fail soft, but never in silence
        current_app.logger.warning("deviation panel unavailable for PR %s: %s",
                                   pr_id, exc)
        return None
    off = [l for l in dev["lines"] if l["grade"] != "on_plan"]
    # DOAM §3.4 — the coverage check is shown whether or not it found anything:
    # "we netted this and it is clean" is a result, and the lines that could not
    # be netted at all have to be visible or the reader assumes they were.
    cov = [l for l in dev["lines"] if l.get("coverage")]
    if not off and not dev["unassessable"] and not cov and not dev["coverage_blind"]:
        return None
    dev["off_plan"] = off
    dev["coverage"] = cov
    return dev


def _ejr_context(pr_id, pr):
    """DOAM §6 state for one request: is a report required, which is cited, and
    what approved reports are available. Fails soft — a maintenance-module error
    must not take down the procurement page."""
    out = {"ejr_required": False, "ejr_reason": "", "ejr_row": None,
           "ejr_choices": [], "ejr_gate_on": False}
    try:
        from app.maintenance import eng_justification as ejr
        conn = get_db()
        try:
            items = conn.execute("SELECT * FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
            required, why = ejr.ejr_required(pr, items)
            out["ejr_required"] = required
            out["ejr_reason"] = why
            out["ejr_gate_on"] = ejr.gate_enabled(conn)
            cited = pr.get("ejr_id") if isinstance(pr, dict) else None
            if cited:
                out["ejr_row"] = ejr.get(conn, cited)
            if required:
                out["ejr_choices"] = ejr.approved_for_picker(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — fail soft, but never in silence
        current_app.logger.warning("EJR panel unavailable for PR %s: %s", pr_id, exc)
    return out


@bp.route("/pr/<int:pr_id>/engineering-justification", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def attach_ejr(pr_id):
    """Cite an approved Engineering Justification Report (DOAM §6, T&C-PUF-09).

    Purchasing does this, not the requester: the DOAM makes Procurement the party
    that refuses a requisition without a report, so Procurement is the party that
    records which report satisfies it.
    """
    if not svc.get_pr(pr_id):
        abort(404)
    try:
        ejr_id = int(request.form.get("ejr_id") or 0)
    except (TypeError, ValueError):
        ejr_id = 0
    if not ejr_id:
        flash("Choose an approved engineering justification.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id) + "#qtChecks")   # the quotes' Checks tab
    ok, msg = svc.attach_ejr(pr_id, ejr_id, _u(), ip=_ip())
    if ok:
        flash(f"Engineering justification {msg} cited on this request.", "success")
    else:
        flash({"ejr_not_found": "That engineering justification no longer exists.",
               "ejr_not_approved": "That report is not signed yet. Engineering must "
                                   "approve it before Procurement can accept the request."
               }.get(msg, f"Could not attach the report ({msg})."), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id) + "#qtChecks")   # the quotes' Checks tab


@bp.route("/pr/<int:pr_id>/single-source", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def single_source(pr_id):
    """Purchasing waives the competitive-quote (RFQ) rule with a justification."""
    if not svc.get_pr(pr_id):
        abort(404)
    ok, msg = svc.set_single_source(pr_id, request.form.get("reason", ""), _u(), ip=_ip())
    if ok:
        flash("Single-source justification saved — competitive quotes waived.", "success")
    else:
        flash({"reason_required": "A justification is required to waive competitive quotes.",
               "locked": "Sourcing is locked — this request is already approved or closed."
               }.get(msg, f"Could not save the justification ({msg})."), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id) + "#qtChecks")   # the quotes' Checks tab


@bp.route("/pr/<int:pr_id>/rfq", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def issue_rfq(pr_id):
    """Issue one Request for Quotation per chosen vendor. Asking for a price is
    not a commitment: the request's status, total and ladder are untouched."""
    if not svc.get_pr(pr_id):
        abort(404)
    f = request.form
    vendors = f.getlist("vendors") + [f.get("vendor_other", "")]
    ok, res = svc.issue_rfqs(pr_id, vendors, _u(), reply_by=f.get("reply_by", "").strip(),
                             notes=f.get("notes", "").strip(), ip=_ip(),
                             payment_terms=f.get("payment_terms", ""))
    flash("%d request(s) for quotation issued." % len(res) if ok
          else {"no_vendors": "Choose at least one vendor to send the RFQ to.",
                "terms_required": _RFQ_ERRORS["terms_required"],
                "locked": "Sourcing is locked — this request is already approved, "
                          "ordered, closed or cancelled.",
                "unavailable": "Requests for quotation are not available on this "
                               "database yet.",
                "not_found": "Request not found."}.get(res, f"Could not issue the RFQ ({res})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


def _rfq_doc(pr_id):
    """(bundle, rfq) for the RFQ documents — PDF and Excel share this, so
    their access rules cannot drift apart."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    rfqs = bundle.get("rfqs") or []
    want = request.args.get("rfq", type=int)
    rfq = next((r for r in rfqs if r["id"] == want), None) if want else (rfqs[0] if rfqs else None)
    if not rfq:
        abort(404)
    return bundle, rfq


def _xlsx(data, name):
    # ?view=1 opens the sheet inside the app (file_view); a plain link still downloads.
    return file_response(data, xlsxgen.MIME, name)


@bp.route("/pr/<int:pr_id>/rfq.xlsx")
@login_required
@permission_required("proc_view")
def rfq_xlsx(pr_id):
    """The RFQ PDF's twin as a spreadsheet: same ?rfq=, same lines, no prices."""
    bundle, rfq = _rfq_doc(pr_id)
    return _xlsx(xlsxgen.rfq_xlsx(bundle, rfq), f"{rfq.get('rfq_no') or 'RFQ'}.xlsx")


@bp.route("/pr/<int:pr_id>/rfq.pdf")
@login_required
@permission_required("proc_view")
def rfq_pdf(pr_id):
    """?rfq=<id> prints THAT supplier's request for quotation; without it, the
    first one. One document per supplier, each carrying its own lines and no
    prices at all."""
    bundle, rfq = _rfq_doc(pr_id)
    try:
        data = pdfgen.rfq_pdf(bundle, rfq)
    except Exception:
        return jsonify(error="PDF support unavailable."), 500
    return file_response(data, "application/pdf", f"{rfq.get('rfq_no') or 'RFQ'}.pdf",
                         as_attachment=False)


@bp.route("/quote/<int:quote_id>/file")
@login_required
@permission_required("proc_view")
def quote_file(quote_id):
    q = svc.get_quote(quote_id)
    if not q or not q["content_b64"]:
        abort(404)
    bundle = svc.get_pr(q["pr_id"])
    if not bundle:
        abort(404)
    if not svc.money_view(_u(), bundle["pr"], bundle["steps"]):
        abort(403)
    fastsign.record_files((_u() or {}).get("username"), q["pr_id"])
    try:
        raw = base64.b64decode(q["content_b64"])
    except Exception:
        abort(404)
    return file_response(raw, q["content_type"], q["filename"] or "quote")


# --------------------------------------------------------------------------
# Budgets
# --------------------------------------------------------------------------
# GET /budgets (the monthly grid) lives in app/routes/approvals_mbudget.py.


@bp.route("/budgets", methods=["POST"])
@login_required
@permission_required("proc_admin")
def save_budget():
    f = request.form
    if not f.get("department") or not f.get("amount"):
        flash("Department and amount are required.", "error")
    elif svc._money(f.get("amount")) is None:
        flash("Enter the budget as a positive number.", "error")
    else:
        svc.set_budget(f.get("department").strip(), f.get("amount"),
                       period=f.get("period", "").strip() or None,
                       currency=f.get("currency", "EGP"), user=_u())
        flash("Budget saved.", "success")
    return redirect(url_for("approvals.budgets"))


# --------------------------------------------------------------------------
# Agreed production forecasts — DOAM §3.4, the second half of the sales-order
# gate. Anyone who may raise a request may DRAFT one; only the DOAM planning
# authority (Table 4 L2, SC-D) may AGREE it, and only an agreed forecast that is
# inside its validity dates lets direct material be requisitioned against it.
# --------------------------------------------------------------------------
@bp.route("/forecasts", methods=["GET"])
@login_required
@permission_required("proc_view")
def forecasts():
    return render_template("approvals/forecasts.html", active="proc_forecasts",
                           forecasts=svc.list_forecasts(),
                           can_add=user_can("proc_create"),
                           can_agree=svc.can_act(_u(), "scd"))


@bp.route("/forecasts", methods=["POST"])
@login_required
@permission_required("proc_create")
def add_forecast():
    ok, msg = svc.create_forecast(request.form, _u())
    flash(f"Forecast {msg} recorded as a draft — it buys nothing until the "
          f"Supply Chain Director agrees it." if ok
          else f"Could not record the forecast ({msg}).",
          "success" if ok else "error")
    return redirect(url_for("approvals.forecasts"))


@bp.route("/forecasts/<int:fc_id>/agree", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def agree_forecast(fc_id):
    ok, msg = svc.agree_forecast(fc_id, _u())
    if ok:
        text = (f"Forecast {msg} agreed — direct material may now be "
                f"requisitioned against it while it is in date.")
    elif msg == "not_authorised":
        text = ("Only the Supply Chain Director (or a Procurement admin) may "
                "agree a forecast.")
    elif msg in ("own_forecast", "fc_expired"):
        # Translated, because these are the refusals the reader has to act on:
        # find a second signatory, or register a forecast for this period.
        text = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"][
            "own_forecast_flash" if msg == "own_forecast" else "fc_lapsed_flash"]
    else:
        text = f"Could not agree the forecast ({msg})."
    flash(text, "success" if ok else "error")
    return redirect(url_for("approvals.forecasts"))


# --------------------------------------------------------------------------
# Delegations
# --------------------------------------------------------------------------
@bp.route("/delegations", methods=["GET"])
@login_required
@permission_required("proc_view")
def delegations():
    from app.db import get_db
    conn = get_db()
    try:
        # Fallback page only — both pickers search /api/lookup/users.
        users = [dict(r) for r in conn.execute(
            "SELECT username, full_name, role FROM users WHERE is_active=1 "
            "ORDER BY username LIMIT 25").fetchall()]
    finally:
        conn.close()
    return render_template("approvals/delegations.html", active="proc_delegations",
                           delegations=svc.list_delegations(), users=users,
                           can_manage=user_can("proc_admin"))


@bp.route("/delegations", methods=["POST"])
@login_required
@permission_required("proc_admin")
def add_delegation():
    f = request.form
    ok, msg = svc.add_delegation(f.get("from_user"), f.get("to_user"),
                                 f.get("from_date"), f.get("to_date"),
                                 f.get("note", "").strip(), user=_u())
    flash("Delegation added." if ok else
          "That person cannot sign procurement requests (no approval permission, or the "
          "account is inactive). Choose a delegate who can sign." if msg == "delegate_cannot_sign"
          else f"Could not add delegation ({msg}).", "success" if ok else "error")
    return redirect(url_for("approvals.delegations"))


@bp.route("/delegations/<int:deleg_id>/revoke", methods=["POST"])
@login_required
@permission_required("proc_admin")
def revoke_delegation(deleg_id):
    svc.revoke_delegation(deleg_id)
    flash("Delegation revoked.", "success")
    return redirect(url_for("approvals.delegations"))


# "On leave": a signer hands their OWN signature to a deputy (any signer, not
# only admins). The card lives on /my-work and /profile; it posts here.
def _leave_back():
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt in ("/my-work", "/profile") else url_for("main.my_work"))


@bp.route("/leave", methods=["POST"])
@login_required
def start_leave():
    f = request.form
    ok, code = svc.start_leave(_u(), f.get("deputy"), f.get("from_date"), f.get("to_date"),
                               f.get("note", ""), ip=request.remote_addr or "")
    flash("leave.flash_started" if ok else "leave.err_" + code, "success" if ok else "error")
    return _leave_back()


@bp.route("/leave/<int:deleg_id>/end", methods=["POST"])
@login_required
def end_leave(deleg_id):
    ok, _code = svc.end_leave(_u(), deleg_id, ip=request.remote_addr or "")
    flash("leave.flash_ended" if ok else "leave.err_not_yours", "success" if ok else "error")
    return _leave_back()


@bp.route("/jobs/escalate", methods=["POST"])
@login_required
@permission_required("proc_admin")
def escalate_now():
    from app.approvals import scheduler
    n = scheduler.exclusive(svc.run_escalations)
    if n is None:
        flash("digest.pass_busy", "warning")
        return redirect(url_for("approvals.index"))
    flash(f"{n} overdue approval(s) escalated." if n else "No overdue approvals.", "success")
    return redirect(url_for("approvals.index"))


@bp.route("/jobs/digest-test", methods=["POST"])
@login_required
@permission_required("proc_admin")
def digest_test():
    """The weekly management digest, now, to the admin who asked (their language,
    their money rule). Not stamped: the Sunday send is unaffected."""
    user = _u() or {}
    try:
        from app.approvals import digest
        sent = digest.send([user])
    except Exception:  # noqa: BLE001
        sent = 0
    flash("digest.test_sent" if sent else "digest.test_not_sent", "success" if sent else "warning")
    return redirect(url_for("approvals.settings"))


# act_on_step's refusals, in the words the approve route flashes. Shared with
# the bulk-sign summary (approvals_porev.py) so both read the same sentence.
APPROVE_REFUSALS = {
    "forbidden": "You are not authorised for this approval stage.",
    "not_pending": "This request is not awaiting approval.",
    "needs_pricing": "Enter the pricing before approving the Purchasing stage — "
                     "the request has no commercial value yet.",
    "needs_quotes": "Competitive quotes required — this order value needs more "
                    "quotations than are on file. The Vendor quotes panel shows "
                    "how many: each must come from a different supplier with "
                    "its file attached. Or record a single-source justification "
                    "there.",
    "needs_quote_file": "The quotation on file has no supplier document. "
                        "Attach the supplier's quotation file before "
                        "approving.",
    "chosen_quote_no_file": "The chosen quotation has no supplier file. "
                            "Attach it in the Vendor quotes panel before "
                            "approving.",
    "chosen_quote_not_applied": "The chosen quotation's prices are not on the "
                                "request: it is in another currency. Edit the "
                                "chosen quotation, check its currency and FX "
                                "rate to EGP, and save it — then approve.",
    "self_approval": "You cannot approve your own request — raising it is "
                     "your signature.",
    "dual_role": "You already signed another stage of this request — a "
                 "different approver must take this one.",
    "deviation_memo_required": "This order is off plan (over target price, over "
                               "the stock ceiling, or above the net requirement "
                               "after inventory netting — §3.4). DOAM §4.4 "
                               "requires a written justification memo before it "
                               "is signed — record it in the Coverage check / "
                               "Deviation from plan panel.",
    "newvendor_review_required": "This is the first order from a new supplier and "
                                 "it is above the review amount. Tick every check "
                                 "in the New supplier review box above the sign "
                                 "button, then sign.",
    "business_case_required": "Above 10,000,000 EGP the DOAM requires a written "
                              "business case before this request is signed. "
                              "Record it first.",
    "no_active_step": "No active approval step.",
    "on_hold": "This request is on hold. Open it and resume it before signing.",
    # The DOAM §6 gate answers with the maintenance module's codes.
    # Without these three they reached the buyer raw, inside an
    # otherwise translated sentence: "Could not approve
    # (ejr_incomplete:root cause, criticality)."
    "ejr_missing": "This request has no signed engineering justification. "
                   "Cite an Engineering-Head-approved report before "
                   "approving.",
    "ejr_not_approved": "That report is not signed yet. Engineering must "
                        "approve it before Procurement can accept the "
                        "request.",
    # Fail-closed: the gate could not be evaluated, so nothing is
    # approved. The exception class rides along in the generic tail for
    # IT; the sentence tells the buyer what to do about it.
    "ejr_check_failed": "The engineering justification could not be checked, "
                        "so this request cannot be approved yet. Report this "
                        "to IT.",
    "ejr_rejected": "Engineering rejected the justification report for this "
                    "request. It has to be corrected and signed before "
                    "Procurement can accept the request.",
    # No field list here on purpose: the report page already names the
    # blank fields, in the reader's language, and a list assembled here
    # would have to be translated AFTER the %s substitution — which is
    # the one thing the flash shim cannot do.
    "ejr_incomplete": "The engineering justification report is not finished, "
                      "so it cannot be relied on. Open the report to see "
                      "what is still needed.",
    "retired": "This record has already been retired.",
    # Ends in ": " so the route appends the lines (refusal_text); the prefix
    # still translates, see messages.translate.
    "wh_fields_missing": "Before you sign, give every line an Item classification, "
                         "and every stock or new stock line a Proposed safety stock, "
                         "then Save quantities. Missing on line: ",
}


def refusal_text(msg, table=None):
    """act_on_step's refusal in words; a sentence ending in ': ' takes the detail."""
    text = (table or APPROVE_REFUSALS).get(_code(msg), "Could not approve (%s)." % msg)
    return text + str(msg).split(":", 1)[1].strip() if text.endswith(": ") else text


@bp.route("/pr/<int:pr_id>/approve", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def approve(pr_id):
    ok, msg = svc.act_on_step(pr_id, _u(), "approve",
                              comment=request.form.get("comment", "").strip() or None,
                              ip=_ip(),
                              nv_review={"checks": request.form.getlist("nv_check"),
                                         "note": request.form.get("nv_note", "")})
    if not ok:
        flash(refusal_text(msg), "error")
    else:
        flash({"advanced": "Approved — routed to the next approver.",
               "budget_review": "Approved. This request is over the department's monthly "
                                "budget, so it now waits for Finance (CFO) to approve an "
                                "exception or defer it to next month.",
               "partial": "Approved & signed. Waiting on the co-approver at this stage.",
               "approved": "Final approval complete. Purchase Order drafted."}.get(msg, "Approved."),
              "success")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/reject", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def reject(pr_id):
    reason = request.form.get("comment", "").strip()
    ok, msg = svc.act_on_step(pr_id, _u(), "reject", comment=reason, ip=_ip())
    flash("Request rejected and returned to the requester." if ok
          else f"Could not reject ({msg}).", "warning" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/price", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def price(pr_id):
    """Purchasing enters the commercial value at the pricing gate."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    f = request.form
    prices = {}
    for it in bundle["items"]:
        raw = f.get("price_%s" % it["id"])
        if raw is not None and str(raw).strip() != "":
            prices[it["id"]] = raw
    # The supplier per LINE is set here, not on the request form. A requester
    # states what is needed; who supplies it is a sourcing decision, and this is
    # the moment Purchasing make it — the same moment they put a price against
    # the line, which is the price THAT supplier quoted.
    vendors = {}
    line_fields = {}
    for it in bundle["items"]:
        raw = f.get("linevendor_%s" % it["id"])
        if raw is not None:
            vendors[it["id"]] = str(raw).strip()[:120]
        # Spec §2 — the two line figures Purchasing owns. Collected on PRESENCE,
        # because an empty box is a meaningful answer here: it clears the
        # override and hands the figure back to what order history computes.
        posted = {c: f.get("%s_%s" % (c, it["id"]))
                  for c in ("last_order_price", "lead_time_days")
                  if ("%s_%s" % (c, it["id"])) in f}
        if posted:
            line_fields[it["id"]] = posted
    meta = {"tax_rate": f.get("tax_rate", "").strip(),
            "payment_condition": f.get("payment_condition", "").strip(),
            "vendor": f.get("vendor", "").strip(),
            "currency": f.get("currency", "").strip(),
            "fx_rate": f.get("fx_rate", "").strip()}   # EGP-equivalent rate for non-EGP PRs
    # Discounts: per line (% or value off the line) and on the whole request.
    meta.update(_posted_quote_discount(f))
    ok, msg = svc.price_pr(pr_id, prices, meta, _u(), ip=_ip(), vendors=vendors,
                        line_fields=line_fields,
                        discounts=_posted_discounts(f, bundle["items"], "disc"))
    flash("Pricing saved — the request now carries its commercial value and any "
          "value-based approvals have joined the ladder." if ok
          else {"locked": "This request can no longer be priced.",
                "budget_locked": "This request is waiting for Finance's monthly budget "
                                 "decision, so its price cannot change now.",
                "line_locked": _LINE_LOCKED,
                "fx_required": "Foreign-currency request: enter the EGP exchange rate "
                               "before pricing, so the value approvals route on the true "
                               "EGP equivalent.",
                "self_pricing": "You raised this request, so you cannot price it. The "
                                "price decides which approvals it needs, and nobody "
                                "sets their own threshold. Another buyer — or a "
                                "procurement admin — enters it.",
                "demand_rungs_pending": "The warehouse has not checked this request "
                                        "yet. Pricing it now would lock the quantity "
                                        "before the store has confirmed what is on the "
                                        "shelf. It can be priced once it reaches the "
                                        "Purchasing rung."}.get(
              msg, f"Could not save pricing ({msg})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/submit", methods=["POST"])
@login_required
@permission_required("proc_create")
def submit(pr_id):
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    # only the owner (or an admin) may put a request into circulation
    if bundle["pr"]["requester"] != (_u() or {}).get("username") and not user_can("proc_admin"):
        abort(403)
    ok, msg = svc.submit_pr(pr_id, _u(), ip=_ip())
    flash("Submitted for approval." if ok else _submit_error(msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/issue-po", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def issue_po(pr_id):
    # An override must be ASKED FOR, not inherited from a role. Passing
    # force=user_can("proc_admin") meant the three-way match, the payment cap,
    # the budget check and the DOAM §4.3 advance authorisation were all silently
    # off for every admin on every request — a bypass nobody chose and nobody
    # could see. Now the caller has to tick "override" and the reason is audited.
    _override = user_can("proc_admin") and request.form.get("override") == "1"
    ok, res = svc.issue_po(pr_id, _u(), ip=_ip(), force=_override)
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    if not ok and res in ("vendor_required", "vendor_not_in_master"):
        # PR-134 (2026-12-17): name the supplier(s) the master lacks, or nobody knows which to fix
        _missing = svc.missing_master_vendors(pr_id) if res == "vendor_not_in_master" else []
        flash((ui.get(str(res) + "_flash") or f"Could not issue PO ({res}).")
              + (" [" + ", ".join(_missing) + "]" if _missing else "")
              + " " + url_for("approvals.vendors"), "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    flash(f"Purchase Order {res} issued." if ok else ui.get(str(res) + "_flash") or
          {"over_budget": "The department budget for this period is exceeded — "
                          "an administrator must issue this PO (or raise the budget).",
           }.get(res, f"Could not issue PO ({res})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/revise-po", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def revise_po(pr_id):
    """Open a numbered revision on an issued PO (reason required, history kept)."""
    ok, res = svc.revise_po(pr_id, request.form.get("reason", ""), _u(), ip=_ip())
    flash(f"PO revision opened — the order now reads Rev {res}." if ok else
          {"reason_required": "Enter the reason for the revision — it is kept in "
                              "the PO history.",
           "not_revisable": "Only an issued (or partially received) Purchase Order "
                            "can be revised.",
           }.get(res, f"Could not revise the PO ({res})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/fx", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def set_fx(pr_id):
    """Purchasing sets the EGP conversion rate for a foreign-currency request."""
    ok, res = svc.set_fx(pr_id, request.form.get("fx_rate", ""), _u(), ip=_ip())
    flash("FX rate saved — approval thresholds now route on the EGP equivalent."
          if ok else
          {"bad_rate": "Enter the real FX rate (a number above 0, not 1).",
           "locked": "The FX rate is locked once the request is approved.",
           "budget_locked": "This request is waiting for Finance's monthly budget "
                            "decision, so its price cannot change now.",
           }.get(res, f"Could not set the FX rate ({res})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/email-po", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def email_po(pr_id):
    ok, res = svc.email_po_to_vendor(pr_id, _u(), ip=_ip())
    if not ok:
        flash({"no_vendor_email": "No email on file for this vendor — add one in Vendors.",
               "not_approved": "The PO isn't ready to send yet.",
               "issue_first": "This request buys from more than one supplier. Issue the "
                              "purchase orders first, then each supplier gets only its own order."}.get(res)
              or _QUOTE_ERRORS.get(res) or f"Could not send ({res}).", "error")
    elif res == "sent":
        flash("Purchase Order emailed to the vendor.", "success")
    else:
        flash("Email logged (set the SMTP env vars to actually send).", "warning")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


_RECEIVE_ERR = {
    "not_receivable": "This request is not open for receiving — a receipt can only "
                      "be booked once the purchase order has been issued.",
    "nothing_received": "Enter an accepted or a rejected quantity on at least one line.",
    "not_found": "That purchase request no longer exists.",
    "po_cancelled": "That supplier's purchase order was cancelled — its lines cannot be received.",
}


@bp.route("/pr/<int:pr_id>/receive", methods=["POST"])
@login_required
@permission_required("proc_purchasing", "proc_receive")
def receive(pr_id):
    f = request.form
    ids = f.getlist("recv_item_id[]")

    def _col(name):
        """{item_id: qty} from one parallel column of the receipt form."""
        vals = f.getlist(name)
        out = {}
        for i, iid in enumerate(ids):
            try:
                q = float(vals[i]) if i < len(vals) and vals[i] else 0
                if not math.isfinite(q):
                    q = 0
            except ValueError:
                q = 0
            if q > 0:
                out[iid] = q
        return out

    receipts, rejects = _col("recv_qty[]"), _col("rej_qty[]")
    vend = f.getlist("recv_vendor[]")
    suppliers = {iid: vend[i].strip()[:120] for i, iid in enumerate(ids)
                 if i < len(vend) and vend[i].strip()}
    if not receipts and not rejects:
        flash("Enter an accepted or a rejected quantity on at least one line.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    reason = f.get("reject_reason", "").strip()
    if rejects and not reason:
        flash("A rejected quantity needs a reason.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    ok, msg = svc.receive_items(pr_id, receipts, _u(),
                                notes=f.get("notes", "").strip() or None, ip=_ip(),
                                rejects=rejects, reject_reason=reason or None,
                                suppliers=suppliers)
    flash({"received": "Delivery fully confirmed.", "partial": "Partial receipt recorded."}.get(msg, "Receipt recorded.")
          + (" Rejected goods returned to the supplier under a debit note." if rejects else "")
          if ok else _RECEIVE_ERR.get(msg, f"Could not record receipt ({msg})."),
          "success" if ok else "error")
    photo = request.files.get("delivery_photo")
    if ok and photo and photo.filename:
        _attach_receipt_photo(pr_id, photo)
    return redirect(url_for("approvals.detail", pr_id=pr_id))


_RCV_PHOTO = re.compile(r" delivery note\.(jpg|png|webp)$")   # the name given below


def _wh_photo_ids(atts):
    """Ids of the delivery-note photos the warehouse itself took on the receive
    form: the only documents a price-blind reader may open. A quotation, an
    invoice, or a photo a buyer took never qualifies."""
    atts = [a for a in atts if _RCV_PHOTO.search(a["filename"] or "")
            and (a["content_type"] or "").startswith("image/")]
    if not atts:
        return set()
    conn = get_db()
    try:
        names = {a["uploaded_by"] for a in atts}
        ph = ",".join("?" * len(names))
        wh = {r["username"] for r in conn.execute(
            f"SELECT username, role FROM users WHERE username IN ({ph})", tuple(names)).fetchall()
            if r["role"] in C.NO_PRICE_ROLES}
    finally:
        conn.close()
    return {a["id"] for a in atts if a["uploaded_by"] in wh}


def _attach_receipt_photo(pr_id, photo):
    """The delivery note / invoice photo taken on the receive form, filed with the
    request's documents under the GRN it came with. Only real JPEG/PNG/WebP bytes
    within the attachment limit; the receipt itself is already booked, so a refused
    photo is a warning, never a lost receipt."""
    raw = photo.read(_MAX_ATTACH + 1)
    kind = rcvscan.photo_kind(raw)
    if not kind or len(raw) > _MAX_ATTACH:
        flash("The receipt is recorded, but the photo was not attached: it is larger than 3 MB."
              if kind else "The receipt is recorded, but the photo was not attached: "
              "the file is not a JPEG, PNG or WebP photo.", "warning")
        return
    conn = get_db()
    try:
        g = conn.execute("SELECT grn_no FROM pr_grn WHERE pr_id=? ORDER BY id DESC",
                         (pr_id,)).fetchone()
    finally:
        conn.close()
    name = "%s delivery note%s" % ((g and g["grn_no"]) or "Receipt", kind[0])
    svc.add_attachment(pr_id, name, kind[1], base64.b64encode(raw).decode("ascii"),
                       len(raw), _u(), ip=_ip())
    flash("Delivery-note photo attached to the request's documents.", "success")


@bp.route("/pr/<int:pr_id>/invoice", methods=["POST"])
@login_required
@permission_required("proc_purchasing", "proc_pay")
def add_invoice(pr_id):
    if not svc.get_pr(pr_id):
        abort(404)
    f = request.form
    if not f.get("invoice_no") or not f.get("amount"):
        flash("Invoice number and amount are required.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    fn = ct = b64 = None
    file = request.files.get("file")
    if file and file.filename:
        if not file.filename.lower().endswith(_ATTACH_EXT):
            flash("Unsupported invoice file type.", "error")
            return redirect(url_for("approvals.detail", pr_id=pr_id))
        raw = file.read()
        if len(raw) > _MAX_ATTACH:
            flash("Invoice file too large (max 3 MB).", "error")
            return redirect(url_for("approvals.detail", pr_id=pr_id))
        fn, ct, b64 = file.filename, (file.mimetype or "application/octet-stream"), \
            base64.b64encode(raw).decode("ascii")
    ok, msg = svc.add_invoice(pr_id, {
        "invoice_no": f.get("invoice_no", "").strip(), "invoice_date": f.get("invoice_date", "").strip(),
        "amount": f.get("amount"), "tax": f.get("tax"), "notes": f.get("notes", "").strip(),
        "po_id": f.get("po_id"),
    }, _u(), filename=fn, content_type=ct, content_b64=b64, ip=_ip())
    # The two per-order refusals are described in AR and TR alongside the payment
    # gates they belong with, so they must not arrive in English only.
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash("Invoice recorded and matched." if ok else
          ui.get(str(msg) + "_flash") or
          {"not_invoicable": "Invoices can be recorded once the request is approved / ordered.",
           "duplicate_invoice": "An invoice with this number is already recorded on this request.",
           }.get(msg, f"Could not record invoice ({msg})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/invoice/<int:inv_id>/file")
@login_required
@permission_required("proc_view")
def invoice_file(inv_id):
    iv = svc.get_invoice(inv_id)
    if not iv or not iv["content_b64"]:
        abort(404)
    bundle = svc.get_pr(iv["pr_id"])
    if not bundle:
        abort(404)
    if svc.money_view(_u(), bundle["pr"], bundle["steps"]) != "full":
        abort(403)
    try:
        raw = base64.b64decode(iv["content_b64"])
    except Exception:
        abort(404)
    return file_response(raw, iv["content_type"], iv["filename"] or "invoice")


@bp.route("/pr/<int:pr_id>/payment", methods=["POST"])
@login_required
# DOAM §7.3.4 "FIND owns payment", Table 4 L2 "FIN-D owns payment control".
# This was proc_purchasing, so the buyer who committed the spend also released
# the money and Finance could not — the separation the clause exists to create,
# exactly inverted. proc_pay is held by the Financial Director, Finance Manager
# and CFO; super_admin keeps it as the break-glass path.
@permission_required("proc_pay")
def add_payment(pr_id):
    if not svc.get_pr(pr_id):
        abort(404)
    f = request.form
    ok, res = svc.add_payment(pr_id, {
        "amount": f.get("amount"), "method": f.get("method", "").strip(),
        "reference": f.get("reference", "").strip(), "paid_at": f.get("paid_at", "").strip(),
        "invoice_id": f.get("invoice_id"), "notes": f.get("notes", "").strip(),
        "po_id": f.get("po_id"),
    }, _u(), ip=_ip(), force=(user_can("proc_admin") and f.get("override") == "1"))
    # Refusals in the reader's language, the way _submit_error does it: these
    # gates are described in AR and TR on /procurement/workflow, so the sentence
    # that fires must not arrive in English only. labels() already falls back to
    # the English wording for any key a language has not translated.
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash(f"Payment recorded ({res})." if ok else
          ui.get(str(res) + "_flash") or f"Could not record payment ({res}).",
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/advance", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def authorize_advance(pr_id):
    """DOAM §4.3 — Finance / CFO / MD authorises an advance before it is paid."""
    if not svc.get_pr(pr_id):
        abort(404)
    f = request.form
    ok, msg = svc.authorize_advance(pr_id, f.get("advance_pct"),
                                    f.get("bank_guarantee_ref", "").strip(),
                                    _u(), ip=_ip())
    flash("Advance authorised." if ok else
          {"bad_pct": "Enter the advance as a percentage of the PO value (1–100).",
           "no_po": "There is no Purchase Order yet to advance against.",
           "vendor_not_approved": "This supplier is not on the approved vendor list, "
                                  "so no advance may be authorised (DOAM §4.3).",
           "guarantee_required": "An advance above 25% on an order over 500,000 EGP "
                                 "needs a bank guarantee reference.",
           "not_authorised": "An advance of this size needs a higher authority: up to "
                             "25% the Financial Director, above that the CFO or the "
                             "Managing Director.",
           }.get(msg, f"Could not authorise the advance ({msg})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/close", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def close(pr_id):
    ok, msg = svc.close_pr(pr_id, _u(), ip=_ip(), reason=request.form.get("reason"))
    flash("Request closed." if ok else
          "Part of this order was never received. Give a short-close reason to close it."
          if msg == "reason_required" else f"Could not close ({msg}).",
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/cancel", methods=["POST"])
@login_required
@permission_required("proc_create")
def cancel(pr_id):
    ok, msg = svc.cancel_pr(pr_id, _u(), ip=_ip(),
                            is_purchasing=user_can("proc_purchasing"),
                            is_admin=user_can("proc_admin"))
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash("Request cancelled." if ok else ui.get(str(msg) + "_flash") or
          {"forbidden": "Only the requester (or Purchasing/an admin) can cancel this request.",
           "needs_admin": "This request is already approved — only an administrator can cancel it.",
           "already_received": "Goods were already received against this order — close it instead of cancelling.",
           }.get(msg, f"Could not cancel ({msg})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/doam-doc", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def doam_doc(pr_id):
    """Record the §4.1/§4.2 business case or the §4.4 justification memo.

    Purchasing owns both, for the same reason it owns the pricing gate: both are
    conditions attached to the COMMERCIAL value, which only exists once
    Purchasing has priced the request."""
    field = request.form.get("field", "")
    ok, msg = svc.set_doam_document(pr_id, field, request.form.get("text", ""),
                                    _u(), ip=_ip())
    flash(("Business case recorded." if field == "business_case"
           else "Justification memo recorded.") if ok
          else {"too_short": "Write the actual reasoning — a few words cannot "
                             "satisfy a DOAM document requirement.",
                "bad_field": "Unknown document.",
                "locked": "This request is closed."}.get(msg, f"Could not save ({msg})."),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id) + "#qtChecks")   # the quotes' Checks tab


@bp.route("/pr/<int:pr_id>/dispose", methods=["POST"])
@login_required
@permission_required("proc_admin")
def dispose(pr_id):
    """Retire ONE record whose retention period has expired. There is no bulk
    action and no scheduled job on purpose: the report says what is eligible,
    a person decides, and the guard refuses anything still inside its window."""
    ok, msg = svc.dispose_pr(pr_id, _u(), ip=_ip())
    if ok:
        flash(f"Record retired from the register (retention expired {msg}).", "success")
    elif msg.startswith("retained_until:"):
        flash("This record is still inside its retention period — it must be kept "
              f"until {msg.split(':', 1)[1]}.", "error")
    else:
        flash({"already_disposed": "This record has already been retired."}
              .get(msg, f"Could not retire this record ({msg})."), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


# --------------------------------------------------------------------------
# PDFs
# --------------------------------------------------------------------------
def _pr_doc(pr_id):
    """(bundle, money) for the PR documents. `money` False = the PDF and the
    Excel both leave out every price, discount, VAT and total."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    return bundle, bool(svc.money_view(_u(), bundle["pr"], bundle["steps"]))


def _po_doc(pr_id):
    """(bundle, po) for the PO documents, after the commercial and status
    gates — shared by po.pdf and po.xlsx."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    if not svc.money_view(_u(), bundle["pr"], bundle["steps"]):
        abort(403)
    # ORDER_FLOW, not a hand list: the hand list missed 'in_transit' (PR-69, 2026-12-08)
    if bundle["pr"]["status"] not in ("approved",) + C.ORDER_FLOW:
        abort(400, "The Purchase Order is available only after full approval.")
    pos = bundle.get("pos") or []
    want = request.args.get("po", type=int)
    po = next((p for p in pos if p["id"] == want), None) if want else (pos[0] if pos else None)
    if want and not po:
        abort(404)
    return bundle, po


def _po_name(bundle, po, ext):
    return f"{(po or {}).get('po_no') or bundle['pr'].get('po_no', 'PO')}.{ext}"


@bp.route("/pr/<int:pr_id>/pr.xlsx")
@login_required
@permission_required("proc_view")
def pr_xlsx(pr_id):
    bundle, money = _pr_doc(pr_id)
    return _xlsx(xlsxgen.pr_xlsx(bundle, money=money),
                 f"{bundle['pr'].get('pr_no', 'PR')}.xlsx")


@bp.route("/pr/<int:pr_id>/po.xlsx")
@login_required
@permission_required("proc_view")
def po_xlsx(pr_id):
    bundle, po = _po_doc(pr_id)
    return _xlsx(xlsxgen.po_xlsx(bundle, po), _po_name(bundle, po, "xlsx"))


@bp.route("/pr/<int:pr_id>/pdf")
@login_required
@permission_required("proc_view")
def pr_pdf(pr_id):
    bundle, money = _pr_doc(pr_id)
    tx = None
    if request.args.get("tx") == "1":
        try:
            tx = _tx_bundle(bundle)
        except Exception:                       # translation trouble: still give the original
            tx = None
    try:
        data = pdfgen.pr_pdf(tx or bundle, money=money)
    except Exception:
        return jsonify(error="PDF support unavailable."), 500
    name = (bundle["pr"].get("pr_no") or "PR") + ("-translated" if tx else "")
    return file_response(data, "application/pdf", f"{name}.pdf", as_attachment=False)


_TX_STAMP = {
    "en": ("TRANSLATED COPY", "Machine translation · the official document is the original PDF"),
    "ar": ("نسخة مترجمة", "ترجمة آلية · المستند الرسمي هو الـ PDF الأصلي"),
    "tr": ("ÇEVİRİ KOPYASI", "Makine çevirisi · resmî belge orijinal PDF'tir"),
}


def _tx_bundle(bundle):
    """The PR's typed text (title, items, conditions) in the reader's language, for the
    'Translated PDF' (owner 2026-12-07). None when nothing needed translating, so the
    plain original is served unstamped. Names, numbers and signatures are untouched."""
    from app.ut import core as ut
    lang = ut._reader_lang() or "en"
    if lang not in _TX_STAMP:
        lang = "en"
    pr, items = dict(bundle["pr"]), [dict(i) for i in bundle["items"]]
    slots = [(pr, k) for k in ("title", "request_for", "payment_condition", "delivery_condition")]
    slots += [(it, k) for it in items for k in ("item", "description", "master_description")]
    slots = [(d, k) for d, k in slots if isinstance(d.get(k), str) and d[k].strip()]
    texts, out = [d[k] for d, k in slots], []
    conn = get_db()
    try:
        i = 0
        while i < len(texts):                   # batches within /api/ut's limits: 40 texts, 16k chars
            j, chars = i, 0
            while j < len(texts) and j - i < ut.MAX_BATCH and (j == i or chars + len(texts[j]) <= ut.MAX_CHARS):
                chars += len(texts[j])
                j += 1
            out += ut.translate_many(conn, texts[i:j], lang)
            i = j
    finally:
        conn.close()
    if not any(out):
        return None
    for (d, k), t in zip(slots, out):
        if t:
            d[k] = t
    return dict(bundle, pr=pr, items=items, tx_stamp=_TX_STAMP[lang])


@bp.route("/pr/<int:pr_id>/po.pdf")
@login_required
@permission_required("proc_view")
def po_pdf(pr_id):
    """?po=<id> prints THAT vendor's order; without it, the primary one. A
    request buying from several suppliers issues one document each, and each
    carries only its own vendor's lines and prices.

    Delivery statuses are on the list because the order genuinely exists at
    them and reprinting it after a delivery is ordinary: on a split request the
    per-vendor table is the ONLY route to the second and third suppliers'
    documents, and the narrower gate made them unreachable the moment the first
    supplier delivered."""
    bundle, po = _po_doc(pr_id)
    try:
        data = pdfgen.po_pdf(bundle, po)
    except Exception:
        return jsonify(error="PDF support unavailable."), 500
    return file_response(data, "application/pdf", _po_name(bundle, po, "pdf"), as_attachment=False)


@bp.route("/pr/<int:pr_id>/grn.pdf")
@login_required
@permission_required("proc_view")
def grn_pdf(pr_id):
    """?grn=<id> prints THAT goods-received note; without it, the latest one.
    Each receipt event has its own pre-allocated number, so partial deliveries no
    longer reprint one document under one number."""
    bundle = svc.get_pr(pr_id)
    if not bundle:
        abort(404)
    if bundle["pr"]["status"] not in ("partially_received", "received", "closed"):
        abort(400, "The Goods Received Note is available once a delivery is recorded.")
    grns = bundle.get("grns") or []
    want = request.args.get("grn", type=int)
    grn = next((g for g in grns if g["id"] == want), None) if want else (grns[-1] if grns else None)
    if want and not grn:
        abort(404)
    try:
        data = pdfgen.grn_pdf(bundle, grn)
    except Exception:
        return jsonify(error="PDF support unavailable."), 500
    name = (grn or {}).get("grn_no") or pdfgen.grn_doc_no(bundle["pr"].get("pr_no"))
    return file_response(data, "application/pdf", f"{name}.pdf", as_attachment=False)


@bp.route("/return/<int:ret_id>/debit-note.pdf")
@login_required
@permission_required("proc_view")
def debit_note_pdf(ret_id):
    """The debit note raised when goods were rejected on receipt and returned."""
    ret = svc.get_return(ret_id)
    if not ret:
        abort(404)
    bundle = svc.get_pr(ret["pr_id"])
    if not bundle:
        abort(404)
    if svc.money_view(_u(), bundle["pr"], bundle["steps"]) != "full":
        abort(403)
    try:
        data = pdfgen.debit_note_pdf(bundle, ret)
    except Exception:
        return jsonify(error="PDF support unavailable."), 500
    return file_response(data, "application/pdf", f"{ret.get('dn_no') or 'DN'}.pdf",
                         as_attachment=False)


@bp.route("/return/<int:ret_id>/settle", methods=["POST"])
@login_required
# Finance clears what the supplier owes, the way it releases payments (proc_pay).
@permission_required("proc_pay")
def settle_return(ret_id):
    f = request.form
    ok, msg = svc.settle_return(ret_id, _u(), ip=_ip(), settle_type=f.get("settle_type", ""),
                                ref=f.get("settle_ref", ""), amount=f.get("settle_amount"))
    flash(f"Debit note {msg} settled — the supplier's dues are cleared." if ok
          else {"already_settled": "That debit note is already settled.",
                "not_found": "Debit note not found.",
                "settle_type_required": "Choose how the supplier settled the debit note.",
                "settle_ref_required": "Enter the supplier's document number.",
                "settle_amount_required": "Enter the credited amount.",
                }.get(msg, f"Could not settle ({msg})."),
          "success" if ok else "error")
    return redirect(request.referrer or url_for("approvals.index"))


@bp.route("/pr/<int:pr_id>/send-back", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def send_back(pr_id):
    """Send a request back to a rung the approver picks, with a reason."""
    ok, msg = svc.send_back(pr_id, request.form.get("to_seq"),
                            request.form.get("reason"), _u(), ip=_ip(),
                            lines=request.form.getlist("sb_lines"))
    # The stage name goes LAST: messages.translate matches on the fixed opening.
    flash("Sent back to the requester. They edit the request and submit it again; the "
          "approvals start from the first step." if ok and request.form.get("to_seq") == "0"
          else ("Only that step and yours are reopened; the signatures in between stay, "
                "and it comes straight back to you. Sent back to: " + msg) if ok
          else {"reason_required": "Say why it is going back. The rung receiving it "
                                   "needs to know what to look at.",
                "not_backwards": "A request can only go BACKWARDS. Sending it forward "
                                 "would skip the rungs in between.",
                "no_such_rung": "That rung is not on this request's ladder.",
                "forbidden": "Only somebody who could sign the live rung can send it back.",
                "bad_target": "Choose a rung to send it back to.",
                "line_locked": "This request was sent back to you for certain lines only. "
                               "Tick only those lines to send it further back.",
                }.get(msg) or APPROVE_REFUSALS.get(msg, "Could not send it back (%s)." % msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/remind", methods=["POST"])
@login_required
def remind_signer(pr_id):
    """Reminder button: buzz whose turn it is on a request stuck 2+ days."""
    from app.approvals import remind as _remind
    ok, code = _remind.send(pr_id, _u(), ip=_ip())
    flash("Reminder sent — they got a notification with a sound." if ok
          else {"too_soon": "A reminder was already sent in the last 4 hours.",
                "not_due": "A reminder can be sent once a request has waited 2 days at one signature.",
                "forbidden": "You cannot open this request.",
                "nobody": "There is nobody to remind at this signature.",
                }.get(code, "Could not send the reminder."),
          "success" if ok else "error")
    nxt = request.form.get("next") or ""
    if nxt.startswith("/procurement") and "\\" not in nxt:
        return redirect(nxt)
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/hold", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def hold(pr_id):
    """Park a request without rejecting it. The reason is mandatory."""
    ok, msg = svc.hold_request(pr_id, request.form.get("hold_reason"), _u(), ip=_ip())
    flash("Put on hold. It stays in the queue and nobody can sign it until it "
          "is resumed — the requester has been told why." if ok
          else {"reason_required": "Say why it is on hold. A request parked with no "
                                   "reason cannot be told apart from one forgotten.",
                "already_held": "This request is already on hold.",
                "forbidden": "Only somebody who could sign this rung can hold it.",
                "not_pending": "Only a circulating request can be held.",
                }.get(msg, "Could not hold it (%s)." % msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/resume", methods=["POST"])
@login_required
@permission_required("proc_approve", "proc_admin")
def resume(pr_id):
    """Lift a hold. Open to anyone who could sign the rung, not only whoever
    placed it — the person who parked it may be on leave."""
    ok, msg = svc.resume_request(pr_id, request.form.get("note"), _u(), ip=_ip())
    flash("Hold lifted — the approvals are moving again." if ok
          else {"not_held": "This request is not on hold.",
                "forbidden": "Only somebody who could sign this rung can resume it.",
                }.get(msg, "Could not resume it (%s)." % msg),
          "success" if ok else "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/in-transit", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def mark_in_transit(pr_id):
    """ON ORDER -> ON THE WAY. A status, not a receipt: nothing is booked."""
    ok, msg = svc.mark_in_transit(pr_id, _u(), note=request.form.get("note"), ip=_ip())
    flash("Marked as on the way — the requester has been told." if ok
          else {"not_on_order": "Only an order that is still on order can be marked "
                                "as dispatched.",
                "not_found": "Request not found."}.get(msg, "Could not update (%s)." % msg),
          "success" if ok else "error")
    # The On the way board posts here too and wants its page back: a local
    # /procurement/ path only, never another host.
    nxt = request.form.get("next") or ""
    if nxt.startswith("/procurement/") and "//" not in nxt and "\\" not in nxt:
        return redirect(nxt)
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/quarantine/<int:q_id>/<decision>", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def resolve_quarantine(q_id, decision):
    ok, msg = svc.resolve_quarantine(q_id, decision, _u(), ip=_ip())
    if ok:
        note = {"return": "Over-delivery marked for return to the supplier.",
                "accept": "Over-delivery accepted as a free issue — on the shelf "
                          "at zero cost, and not payable.",
                "accept_tolerance": "Over-delivery accepted within tolerance — on "
                                    "the shelf at the order price, and payable on "
                                    "the supplier's invoice.",
                }.get(msg, f"Could not resolve the quarantine ({msg}).")
    elif str(msg).startswith("over_tolerance:"):
        # The numbers, not just a refusal: the buyer needs to know how far past
        # the clause this delivery is before deciding to return it or escalate.
        _, _got, _max = str(msg).split(":")
        note = ("This over-delivery is %s, beyond the %s the DOAM allows (5%% of "
                "the ordered quantity). It stays in quarantine until it is "
                "authorised — return it, or accept it as a free issue." % (_got, _max))
    else:
        note = {"already_resolved": "That quarantine record is already decided.",
                "bad_decision": "Unknown decision.",
                }.get(msg, f"Could not resolve the quarantine ({msg}).")
    flash(note, "success" if ok else "error")
    return redirect(request.referrer or url_for("approvals.index"))


# --------------------------------------------------------------------------
# Attachments (vendor quotations)
# --------------------------------------------------------------------------
@bp.route("/pr/<int:pr_id>/attach", methods=["POST"])
@login_required
@permission_required("proc_create")
def attach(pr_id):
    b = svc.get_pr(pr_id)
    if not b:
        abort(404)
    pr = b["pr"]
    # Buyers attach to any live request; a requester only to their own.
    if not (user_can("proc_purchasing") or pr["requester"] == (_u() or {}).get("username")):
        abort(403)
    if pr["status"] in ("closed", "cancelled"):
        flash("This request is closed or cancelled, so files can no longer be attached.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    file = request.files.get("file")
    if not file or not file.filename:
        flash("No file selected.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    name = file.filename
    if not name.lower().endswith(_ATTACH_EXT):
        flash("Unsupported file type.", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    raw = file.read()
    if len(raw) > _MAX_ATTACH:
        flash("File too large (max 3 MB).", "error")
        return redirect(url_for("approvals.detail", pr_id=pr_id))
    b64 = base64.b64encode(raw).decode("ascii")
    svc.add_attachment(pr_id, name, file.mimetype or "application/octet-stream",
                       b64, len(raw), _u(), ip=_ip())
    flash("Quotation attached.", "success")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/attachment/<int:att_id>")
@login_required
@permission_required("proc_view")
def download_attachment(att_id):
    row = svc.get_attachment(att_id)
    if not row:
        abort(404)
    # PR documents are mostly supplier quotations: same gate as quote_file.
    bundle = svc.get_pr(row["pr_id"])
    if not bundle or not (svc.money_view(_u(), bundle["pr"], bundle["steps"])
                          or (price_blind() and _wh_photo_ids([row]))):
        abort(403)
    fastsign.record_files((_u() or {}).get("username"), row["pr_id"])
    try:
        raw = base64.b64decode(row["content_b64"])
    except Exception:
        abort(404)
    return file_response(raw, row["content_type"], row["filename"] or "attachment")


@bp.route("/pr/<int:pr_id>/line/<int:line_id>/photo")
@login_required
@permission_required("proc_view")
def item_photo(pr_id, line_id):
    """A request line's photo, for anyone who may open the request (the
    _requester_scope guard checks pr_id). Not download_attachment: that one is
    money-gated, and stamps the fast-sign 'opened the files' time on every load."""
    row = svc.item_photo(pr_id, line_id)
    if not row:
        abort(404)
    return file_response(base64.b64decode(row["content_b64"]), row["content_type"],
                         row["filename"] or "photo")


# --------------------------------------------------------------------------
# Vendors
# --------------------------------------------------------------------------
@bp.route("/vendors", methods=["GET"])
@login_required
@permission_required("proc_view")
def vendors():
    from app.approvals import vendors as V
    money_full = svc.money_view(_u()) == "full"
    return render_template("approvals/vendors.html", active="proc_vendors",
                           money_full=money_full,
                           # The flag says "at or above the review amount": money.
                           first_orders=_first_orders() if money_full else {},
                           can_manage=user_can("proc_purchasing"),
                           **V.page_context(svc.list_vendors(active_only=False),
                                            request.args, _u()))


def _first_orders():
    """Control D: {supplier name key: [pr_no]} still owing the new-supplier review."""
    from app.approvals import new_vendor as NV
    try:
        conn = get_db()
        try:
            return NV.pending_first_orders(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        current_app.logger.warning("first-order flags unavailable: %s", exc)
        return {}


@bp.route("/vendors", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def create_vendor():
    ok, code = svc.create_vendor(request.form, _u(), ip=_ip())
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash(ui["vendor_saved_flash"] if ok else ui.get(str(code) + "_flash") or
          f"Could not save vendor ({code}).", "success" if ok else "error")
    return redirect(url_for("approvals.vendors"))


# --------------------------------------------------------------------------
# Settings — responsibility (approval) matrix per department
# --------------------------------------------------------------------------
@bp.route("/settings", methods=["GET"])
@login_required
@permission_required("proc_admin")
def settings():
    depts = svc.list_departments()
    dept = request.args.get("department") or (depts[0] if depts else "")
    lang = (_u() or {}).get("lang_pref") or "en"
    return render_template("approvals/settings.html", active="proc_settings",
                           departments=depts, department=dept,
                           matrix=svc.get_dept_matrix(dept), ladder=C.LADDER,
                           # ACTIVE_MATRIX, not APPROVAL_MATRIX. The template
                           # iterates C.LADDER, which rebinds to the 8-stage DOAM
                           # ladder when the manual is in force, while
                           # APPROVAL_MATRIX is the 6-stage paper form — so
                           # 'scd' and 'bod' were missing keys and the {:,.0f}
                           # format on an Undefined raised, taking the whole
                           # screen to a 500 for every admin including
                           # super_admin. The responsibility matrix could not be
                           # opened at all.
                           stage_labels=C.STAGE_LABELS,
                           # The amounts in force, which now includes whatever the
                           # admin saved under "Configurable rules" — showing the
                           # shipped constant here would invite a department
                           # matrix the live floor then refuses.
                           default_matrix=svc.effective_thresholds("opex"),
                           is_builtin=(dept in C.DEPARTMENTS),
                           has_custom=(dept in svc.all_dept_matrices()),
                           # Escalation chain: role names and the section's own
                           # wording are resolved server-side (see svc.labels).
                           L=svc.labels(lang), chain=svc.escalation_rows(lang),
                           role_choices=svc.role_choices(lang))


@bp.route("/settings", methods=["POST"])
@login_required
@permission_required("proc_admin")
def save_settings():
    f = request.form
    dept = (f.get("new_department") or "").strip() or (f.get("department") or "").strip()
    if not dept:
        flash("Choose or name a department.", "error")
        return redirect(url_for("approvals.settings"))
    rows = []
    for stage in C.LADDER:                       # canonical order preserved
        if f.get(f"inc_{stage}") == "1":
            try:
                thr = float(f.get(f"thr_{stage}") or 0)
            except ValueError:
                thr = 0
            rows.append({"stage": stage, "threshold": thr})
    # A brand-new department (Add form, no stages ticked) seeds with the default
    # ladder so it persists and is immediately usable; admins tune it afterwards.
    if not rows and f.get("new_department"):
        _live = svc.effective_thresholds("opex")
        rows = [{"stage": s, "threshold": _live.get(s, 0)} for s in C.LADDER]
    ok, msg = svc.set_dept_matrix(dept, rows, _u())
    flash(f"Responsibility matrix saved for {dept}." if ok else f"Could not save ({msg}).",
          "success" if ok else "error")
    return redirect(url_for("approvals.settings", department=dept))


@bp.route("/settings/escalation", methods=["POST"])
@login_required
@permission_required("proc_admin")
def save_escalation():
    """Save the escalation chain (who signs one level up when the requester is the
    only eligible signer for a rung). POST-only, proc_admin, audited per row like
    every other governance edit. A blank superior means 'nobody above'."""
    f = request.form
    dept = (f.get("department") or "").strip()
    saved, errs = 0, []
    for role_key in f.getlist("role_key"):
        ok, msg = svc.set_escalation(role_key, f.get("sup_" + role_key),
                                     user=_u(), ip=_ip())
        if ok:
            saved += 1
        else:
            errs.append(f"{role_key}: {_ESC_ERRORS.get(msg, msg)}")
    if errs:
        flash(" ".join(errs), "error")
    else:
        flash(f"Escalation chain saved ({saved} role(s)).", "success")
    return redirect(url_for("approvals.settings", department=dept or None))


_ESC_ERRORS = {
    "self_superior": "a role cannot be its own superior.",
    "unknown_role": "unknown role.",
}


@bp.route("/settings/delete", methods=["POST"])
@login_required
@permission_required("proc_admin")
def delete_settings():
    dept = (request.form.get("department") or "").strip()
    ok, was_builtin = svc.delete_dept_matrix(dept)
    if ok:
        flash(f"“{dept}” reset to the default approval route." if was_builtin
              else f"Removed “{dept}”.", "success")
    else:
        flash("Choose a department first.", "error")
    return redirect(url_for("approvals.settings"))


@bp.route("/settings/rename", methods=["POST"])
@login_required
@permission_required("proc_admin")
def rename_settings():
    old = (request.form.get("department") or "").strip()
    new = (request.form.get("rename_to") or "").strip()
    ok, msg = svc.rename_dept(old, new)
    if ok:
        flash(f"Renamed to “{new}”.", "success")
        return redirect(url_for("approvals.settings", department=new))
    reason = {"builtin": "Built-in departments can’t be renamed.",
              "exists": "A department with that name already exists.",
              "empty": "Enter a new name."}.get(msg, "Could not rename.")
    flash(reason, "error")
    return redirect(url_for("approvals.settings", department=old))


# --------------------------------------------------------------------------
# Workflow & Governance — the cycle explained, and every rule that drives it.
# Reading it needs proc_view (any procurement user should be able to look up how
# their own approval cycle works); every edit needs proc_admin and is audited.
# --------------------------------------------------------------------------
@bp.route("/workflow", methods=["GET"])
@login_required
@permission_required("proc_view")
def workflow():
    # The explanation prose lives in the database, so it cannot be swapped by the
    # client-side data-i18n pass — the reader's own language picks the column here.
    lang = (_u() or {}).get("lang_pref") or "en"
    return render_template("approvals/workflow.html", active="proc_workflow",
                           v=svc.workflow_view(request.args.get("department"), lang,
                                               with_log=(_u() or {}).get("role") == "super_admin"),
                           can_edit=user_can("proc_admin"))


@bp.route("/guide", methods=["GET"])
@login_required
@permission_required("proc_view")
def guide():
    # Rendered in the reader's language server-side, like the workflow page:
    # the language switch saves the preference and reloads.
    from app.approvals import guide as G
    user = _u()
    return render_template("approvals/guide.html", active="proc_guide",
                           g=G.view(user, (user or {}).get("lang_pref") or "en"),
                           T=G.t, R=G.rich)


def _back(dept=None):
    return redirect(url_for("approvals.workflow", department=dept or None))


_WF_ERRORS = {
    "bad_value": "That value isn’t valid for this setting.",
    "out_of_range": "That value is outside the allowed range.",
    "unknown_setting": "Unknown setting.",
    "unknown_stage": "Unknown stage.",
    "unknown_role": "Unknown role.",
    "unknown_section": "Unknown section.",
    "not_a_signing_stage": "The requester signs by submitting — no approver role applies.",
    "empty": "Enter some text first.",
}


def _wf_flash(ok, msg, done):
    flash(done if ok else _WF_ERRORS.get(msg, "Could not save."),
          "success" if ok else "error")


@bp.route("/workflow/stage", methods=["POST"])
@login_required
@permission_required("proc_admin")
def workflow_stage():
    """Save one stage: its signing roles and/or its explanation. `reset` names the
    part to clear ('role' or 'explanation') — clearing DELETES the override so the
    code default applies again."""
    f = request.form
    stage, reset = f.get("stage") or "", f.get("reset") or ""
    ok, msg = svc.set_stage_meta(
        stage,
        roles=None if reset else f.getlist("roles"),
        explanation=None if reset else f.get("explanation"),
        explanation_ar=None if reset else f.get("explanation_ar"),
        explanation_tr=None if reset else f.get("explanation_tr"),
        user=_u(), ip=_ip(),
        reset_role=(reset == "role"), reset_explanation=(reset == "explanation"))
    _wf_flash(ok, msg, "Reset to the default." if reset else "Stage saved.")
    return _back(f.get("department"))


@bp.route("/workflow/role", methods=["POST"])
@login_required
@permission_required("proc_admin")
def workflow_role():
    f = request.form
    reset = f.get("reset") == "1"
    ok, msg = svc.set_role_meta(f.get("role_key"), f.get("explanation"),
                                user=_u(), ip=_ip(), reset=reset,
                                explanation_ar=f.get("explanation_ar"),
                                explanation_tr=f.get("explanation_tr"))
    _wf_flash(ok, msg, "Reset to the default." if reset else "Role description saved.")
    return _back(f.get("department"))


@bp.route("/workflow/doc", methods=["POST"])
@login_required
@permission_required("proc_admin")
def workflow_doc():
    f = request.form
    reset = f.get("reset") == "1"
    ok, msg = svc.set_doc(f.get("section"), f.get("body"),
                          user=_u(), ip=_ip(), reset=reset,
                          body_ar=f.get("body_ar"), body_tr=f.get("body_tr"))
    _wf_flash(ok, msg, "Reset to the default." if reset else "Text saved.")
    return _back(f.get("department"))


@bp.route("/workflow/setting", methods=["POST"])
@login_required
@permission_required("proc_admin")
def workflow_setting():
    f = request.form
    key = f.get("key") or ""
    if f.get("reset") == "1":
        ok, msg = svc.reset_setting(key, user=_u(), ip=_ip())
        _wf_flash(ok, msg, "Reset to the code default.")
    else:
        ok, msg = svc.set_setting(key, f.get("value"), user=_u(), ip=_ip())
        _wf_flash(ok, msg, "Setting saved — it applies to the next action.")
    return _back(f.get("department"))


# ---------------------------------------------------------------------------
# Public signature verification — no login on purpose: the code printed on a
# PR/PO PDF must let anyone (an auditor, a vendor) confirm the document is
# genuine. Codes are unguessable (secrets.token_urlsafe) and the page reveals
# only what the PDF itself already shows.
# ---------------------------------------------------------------------------
@bp.route("/verify/<code>")
def verify_signature(code):
    ev, pr = svc.verify_sign_code(code)
    return render_template("approvals/verify.html", ev=ev, pr=pr), (200 if ev else 404)


# Report declarations for the shared reporting engine (/reporting). Imported for
# its import-time side effect: it registers the specs and touches no database.
from app.approvals import reports as _reports  # noqa: E402,F401


@bp.route("/vendors/<int:vendor_id>", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def update_vendor(vendor_id):
    ok, code = svc.update_vendor(vendor_id, request.form, _u(), ip=_ip())
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash(ui["vendor_saved_flash"] if ok else ui.get(str(code) + "_flash") or
          f"Could not save vendor ({code}).", "success" if ok else "error")
    return redirect(url_for("approvals.vendors"))


@bp.route("/vendors/<int:vendor_id>/active", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def set_vendor_active(vendor_id):
    ok, code = svc.set_vendor_active(vendor_id, request.form.get("active") == "1", _u(), ip=_ip(),
                                     reason=request.form.get("reason"))
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash(ui["vendor_saved_flash"] if ok else ui.get(str(code) + "_flash") or
          f"Could not update vendor ({code}).", "success" if ok else "error")
    return redirect(url_for("approvals.vendors"))


def _correction_flash(ok, code):
    ui = svc.labels((_u() or {}).get("lang_pref") or "en")["ui"]
    flash(ui["correction_saved_flash"] if ok else ui.get(str(code) + "_flash") or
          f"Could not correct record ({code}).", "success" if ok else "error")


@bp.route("/pr/<int:pr_id>/reverse-receipt", methods=["POST"])
@login_required
@permission_required("proc_purchasing", "proc_admin")
def reverse_receipt(pr_id):
    ok, code = svc.reverse_receipt(pr_id, request.form.get("item_id"), request.form.get("qty"),
                                   request.form.get("reason"), _u(), ip=_ip())
    _correction_flash(ok, code)
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/pr/<int:pr_id>/return-to-supplier", methods=["POST"])
@login_required
@permission_required("proc_purchasing")
def return_to_supplier(pr_id):
    ok, code = svc.return_to_supplier(pr_id, request.form.get("item_id"), request.form.get("qty"),
                                      request.form.get("reason"), _u(), ip=_ip())
    _correction_flash(ok, code)
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/invoice/<int:inv_id>/void", methods=["POST"])
@login_required
@permission_required("proc_purchasing", "proc_pay", "proc_admin")
def void_invoice(inv_id):
    conn = get_db()
    try:
        row = conn.execute("SELECT pr_id FROM pr_invoices WHERE id=?", (inv_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    ok, code = svc.void_invoice(inv_id, request.form.get("reason"), _u(), ip=_ip())
    _correction_flash(ok, code)
    return redirect(url_for("approvals.detail", pr_id=row["pr_id"]))


@bp.route("/payment/<int:pay_id>/reverse", methods=["POST"])
@login_required
@permission_required("proc_pay", "proc_admin")
def reverse_payment(pay_id):
    conn = get_db()
    try:
        row = conn.execute("SELECT pr_id FROM pr_payments WHERE id=?", (pay_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    ok, code = svc.reverse_payment(pay_id, request.form.get("reason"), _u(), ip=_ip())
    _correction_flash(ok, code)
    return redirect(url_for("approvals.detail", pr_id=row["pr_id"]))


_REQUESTER_ERRORS = {
    "reason_required": "Write why the requester is being changed.",
    "no_user": "No such user. Pick the person from the list.",
    "inactive": "That user is not active.",
    "same": "That user is already the requester.",
    "signed_own": "That user already signed this request, so they cannot become its requester.",
    "item_controller": "That user is the Item control signer of this request, so they cannot become its requester.",
    "not_found": "Request not found.",
}


@bp.route("/pr/<int:pr_id>/requester", methods=["POST"])
@login_required
def change_requester(pr_id):
    if (_u() or {}).get("role") != "super_admin":
        abort(403)
    ok, msg = svc.change_requester(pr_id, request.form.get("username", ""), _u(),
                                   request.form.get("reason", ""), ip=_ip())
    if ok:
        flash("Requester changed.", "success")
    else:
        flash(_REQUESTER_ERRORS.get(msg, "Request not found."), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


_REOPEN_ERRORS = {
    "reason_required": "Write why the request is being reopened.",
    "not_rejected": "Only a rejected request can be reopened.",
    "retired": "This request was retired from the register.",
    "no_rejected_step": "The step that rejected this request cannot be found, so it cannot be reopened.",
    "changed_since_reject": "This request was changed after it was rejected. Tick “Reopen even if the request was changed” to reopen it anyway, or the requester can resubmit it.",
    "agreement_lines": "This request draws on a framework agreement whose ceiling was released when it was rejected, so it cannot be reopened. The requester can resubmit it.",
    "not_found": "Request not found.",
}


@bp.route("/pr/<int:pr_id>/reopen", methods=["POST"])
@login_required
def reopen_rejected(pr_id):
    if (_u() or {}).get("role") != "super_admin":
        abort(403)
    ok, msg = svc.reopen_rejected(pr_id, request.form.get("reason", ""), _u(), ip=_ip(),
                                  force=request.form.get("force") == "1")
    if ok:
        flash("Request reopened. The step that rejected it signs again.", "success")
    else:
        flash(_REOPEN_ERRORS.get(msg, "Request not found."), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


# Vendor approval / supplier documents / request comments (registers on bp).
from app.routes import approvals_vendors as _approvals_vendors  # noqa: E402,F401
from app.routes import approvals_delivery  # noqa: E402,F401  (delivery follow-up routes on bp)
from app.routes import approvals_lifecycle  # noqa: E402,F401  (PR vs PO report routes on bp)


from app.routes import approvals_imports  # noqa: E402,F401  imports + framework agreements

from app.routes import approvals_porev as _porev  # noqa: E402,F401  PO lane routes


from app.routes import approvals_analytics  # noqa: E402,F401  (analytics routes on bp)
from app.routes import approvals_itemctl  # noqa: E402,F401  Item control rung (settings + access)
from app.routes import approvals_itemlife  # noqa: E402,F401  item life cycle + form hints
from app.routes.approvals_mbudget import _mb_view  # noqa: E402  monthly budgets (lane A)
from app.routes import approvals_monthly  # noqa: E402,F401  monthly report + department managers


# Requesters see only their own requests. One guard for every procurement URL
# that points at a request (page, edit, PDFs, Excel, quote/invoice/attachment
# files), and the company-wide pages a plain requester has no business in.
_ALL_ONLY_ENDPOINTS = {"approvals.export_csv", "approvals.agreements", "approvals.agreements_xlsx",
                       "approvals.agreement_detail"}


@bp.before_request
def _requester_scope():
    user = _u()
    if not user or svc.sees_all_prs(user):
        return None
    ep = request.endpoint or ""
    if ep in _ALL_ONLY_ENDPOINTS or ep.startswith("approvals.analytics"):
        abort(403)
    # Viewing only: every action (POST) keeps its own permission check and its
    # own refusal, which already stops a requester acting on someone else's request.
    if request.method not in ("GET", "HEAD"):
        return None
    pr = svc.pr_for_args(request.view_args)
    if pr is not None and not svc.can_view_pr(user, pr):
        abort(404)
    return None

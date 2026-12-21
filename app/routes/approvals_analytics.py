"""
TC Platform — Procurement Analytics workspace routes (thin controllers).

Registered on the approvals blueprint (one import line at the end of
app/routes/approvals.py), so every URL lives under /procurement/analytics and
the existing /procurement/analytics address keeps working.

Who sees what. Everyone with proc_view opens the workspace. Money — spend,
savings, open commitments, budgets, prices — is shown only when
services.money_view(user) == "full" (Purchasing, Finance, procurement admins,
super admin); everybody else gets the same page built on counts and times, and
any money measure they ask the builder or an export for is refused (403 / an
error message), never silently zeroed.
"""
import csv
import io
import re
from calendar import monthrange
from urllib.parse import parse_qs

from flask import abort, jsonify, redirect, render_template, request, send_file, url_for

from app.auth import login_required, permission_required, price_blind
from app.approvals import analytics as an
from app.approvals import services as svc
from app.routes.approvals import bp, flash, _u

PIN_LIMIT = 6


def _lang():
    return (_u() or {}).get("lang_pref") or "en"


def _full():
    return svc.money_view(_u()) == "full"


def _T(lang):
    return lambda key: an.t(key, lang)


# --------------------------------------------------------------------------
# drill-down: a chart value -> the request list, filtered to it
# --------------------------------------------------------------------------
# Measures counted on approved-or-later requests only (analytics.query adds
# status IN COMMITTED for them): their drill-down list must say the same.
_COMMITTED_MEASURES = ("spend", "qty", "price", "savings")


def _list_base(f, committed=""):
    lo, hi = an.date_range(f)
    p = {"from": lo, "to": hi, "dept": f["dept"], "vendor": f["vendor"], "cat": f["cat"],
         "cc": f["cc"], "status": f["status"], "cur": f["cur"], "committed": committed}
    return {k: v for k, v in p.items() if v}


def _dim_params(dim, raw):
    """The request-list arguments that select one value of a dimension, or
    None when the list cannot filter by it (Others, not set, currency)."""
    if raw is None or raw == "" or raw == an.UNASSIGNED or not dim:
        return None
    simple = {"supplier": "vendor", "department": "dept", "category": "cat",
              "cost_centre": "cc", "status": "status", "kind": "kind",
              "item": "q", "requester": "q"}
    if dim in simple:
        return {simple[dim]: str(raw)[:100]}
    try:
        if dim == "month":
            y, m = int(raw[:4]), int(raw[5:7])
            return {"from": "%04d-%02d-01" % (y, m), "to": "%04d-%02d-%02d" % (y, m, monthrange(y, m)[1])}
        if dim == "quarter":
            y, q = int(raw[:4]), int(raw[-1])
            m1, m3 = 3 * q - 2, 3 * q
            return {"from": "%04d-%02d-01" % (y, m1), "to": "%04d-%02d-%02d" % (y, m3, monthrange(y, m3)[1])}
    except (TypeError, ValueError, IndexError):
        return None
    return None


def _spec(cfg, rows, f, lang, title=""):
    """Chart-ready JSON for one result: translated labels, series, and the
    drill-down arguments of every label / series."""
    sh = an.shape(cfg, rows, an.date_range(f))
    d1, d2, m = cfg["d1"], cfg.get("d2") or "", cfg["m"]
    mlabel = an.t("proc.analytics.m." + m, lang)
    series = [{"label": an.label(d2, s, lang) if d2 else mlabel, "data": data}
              for s, data in zip(sh["series_keys"], sh["data"])]
    return {
        "title": title, "chart": cfg["chart"], "measure": m, "unit": an.unit_of(m),
        "money": m in an.money_measures(), "two": bool(d2),
        "labels": [an.label(d1, k, lang) for k in sh["keys"]],
        "series": series, "n": sh["n"],
        "dp": [_dim_params(d1, k) for k in sh["keys"]],
        "sp": [_dim_params(d2, s) for s in sh["series_keys"]] if d2 else None,
        "base": _list_base(f, "1" if m in _COMMITTED_MEASURES else ""),
        "cols": [an.t("proc.analytics.dim." + d1, lang)]
                + ([an.t("proc.analytics.dim." + d2, lang)] if d2 else [])
                + [mlabel + (" — " + an.t("proc.analytics.agg." + cfg["agg"], lang)
                             if cfg["agg"] not in ("sum", "count") else "")]
                + ([] if d2 else [an.t("proc.analytics.col.n", lang)]),
    }


def _run(cfg, f, lang, title="", conn=None):
    return _spec(cfg, an.query(cfg, f, conn=conn), f, lang, title)


def _flat(spec):
    """The table a spec shows, as plain rows (exports)."""
    out = []
    for i, lab in enumerate(spec["labels"]):
        if spec["two"]:
            for s in spec["series"]:
                out.append([lab, s["label"], s["data"][i]])
        else:
            out.append([lab, spec["series"][0]["data"][i], (spec["n"] or [None] * len(spec["labels"]))[i]])
    return out


# --------------------------------------------------------------------------
# file exports
# --------------------------------------------------------------------------
def _safe(v):
    """CSV formula-injection guard: user text starting = + - @ stays text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _send(fmt, name, headers, rows, title="", money=()):
    """`money` = the column indexes holding EGP amounts; other decimals (days,
    hours, %, quantities) get a plain number format."""
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(headers)
        w.writerows([[_safe(v) for v in r] for r in rows])
        data = ("﻿" + buf.getvalue()).encode("utf-8")   # BOM: Excel reads Arabic
        return send_file(io.BytesIO(data), mimetype="text/csv", as_attachment=True,
                         download_name=name + ".csv")
    from app.approvals.xlsx import _Sheet, MIME, MONEY
    sh = _Sheet(re.sub(r"[\\/?*\[\]:]", " ", title or name))   # Excel refuses these in a sheet name
    if title:
        sh.line(title, bold=True, size=13)
    numeric = [any(isinstance(r[j], float) for r in rows) for j in range(len(headers))]
    sh.table([(h, MONEY if j in money else ("#,##0.0#" if numeric[j] else None))
              for j, h in enumerate(headers)], rows)
    return send_file(io.BytesIO(sh.save()), mimetype=MIME, as_attachment=True,
                     download_name=name + ".xlsx")


def _err(code, lang):
    return an.t("proc.analytics.err." + code, lang)


# --------------------------------------------------------------------------
# the dashboard (served by approvals.analytics, the original URL)
# --------------------------------------------------------------------------
def _filters_summary(f, lang):
    """A saved report's own period and filters, as one readable line."""
    T = _T(lang)
    if f["period"] == "custom":
        parts = [(f.get("from") or "…") + " → " + (f.get("to") or "…")]
    else:
        parts = [T("proc.analytics.p." + f["period"])]
    for key in an.FILTER_KEYS:
        if f.get(key):
            val = an.label("status", f[key], lang) if key == "status" else f[key]
            parts.append(T("proc.analytics.f." + key) + ": " + val)
    return T("proc.analytics.pin_own") + " " + " · ".join(parts)


def dashboard_page():
    user, lang, full = _u(), _lang(), _full()
    f = an.parse_filters(request.args)
    try:
        rise = float(request.args.get("rise") or 10)
    except ValueError:
        rise = 10.0
    rise = max(0.0, min(1000.0, rise))
    m = "spend" if full else "requests"
    T = _T(lang)
    charts = [
        ("trend", "proc.analytics.c.trend", {"d1": "month", "m": m, "chart": "line", "top": 24}, True),
        ("supplier", "proc.analytics.c.supplier", {"d1": "supplier", "m": m, "chart": "hbar", "top": 10}, True),
        ("dept", "proc.analytics.c.dept", {"d1": "department", "m": m, "chart": "bar", "top": 12}, True),
        ("cat", "proc.analytics.c.cat", {"d1": "category", "m": m, "chart": "doughnut", "top": 8}, True),
        ("kind", "proc.analytics.c.kind", {"d1": "kind", "m": m, "chart": "doughnut", "top": 4}, False),
        ("status", "proc.analytics.c.status", {"d1": "status", "m": "requests", "chart": "doughnut", "top": 12}, False),
    ]
    reports = [r for r in an.visible_reports(user, full) if r.get("pinned")]
    base = _list_base(f)
    links = _decision_links(f, base)
    from app.db import get_db
    conn = get_db()
    try:
        # S is built ONCE for the page's filters; every KPI / chart / table
        # statement below reads it (analytics.facts).
        with an.facts(f, conn):
            k = an.kpis(f, conn=conn)
            cfgs = [an.parse_config(raw, money=full)[0] for _k, _t, raw, _c in charts]
            specs = []
            for (key, tkey, _raw, counted), cfg, rows in zip(charts, cfgs, an.query_many(cfgs, f, conn=conn)):
                spec = _spec(cfg, rows, f, lang, T(tkey + ("" if full or not counted else "_n")))
                spec["key"] = key
                spec["qs"] = dict(an.config_args(cfg), **an.filter_args(f))
                specs.append(spec)
            stages = an.stage_times(f, conn=conn)
            suppliers = an.supplier_performance(f, conn=conn, money=full)
            sig = an.pr_signals(f, conn=conn)        # decisions + rejections: one grouped statement
            rejects = an.rejections(f, sig=sig)
            year, budget = an.budget_vs_actual(f, conn=conn) if full else (None, [])
            prices = an.price_history(f, rise, request.args.get("item", "")[:200], conn=conn) if full else None
            # money signals (price rises, budget, EGP values) only when `full`
            dec = an.decisions(f, k, suppliers, prices, budget, money=full, links=links, sig=sig)
        savings = k["quotes"] if full else None
        options = an.filter_options(conn)
        # Pinned reports keep their OWN saved filters (shown on each card).
        pinned = []
        for r in reports:
            cfg, e = an.parse_config((r["config"] or {}).get("cfg") or {}, money=full)
            if e:
                continue
            if len(pinned) >= PIN_LIMIT:
                pinned.append(None)          # counted, not run: see pin_over below
                continue
            rf = an.parse_filters((r["config"] or {}).get("filters") or {})
            spec = _run(cfg, rf, lang, r["name"], conn)
            spec["rid"] = r["id"]
            spec["qs"] = dict(an.config_args(cfg), **an.filter_args(rf))
            spec["sub"] = _filters_summary(rf, lang)
            pinned.append(spec)
    finally:
        conn.close()
    pin_over = sum(1 for p in pinned if p is None)
    pinned = [p for p in pinned if p is not None]
    for s in stages:
        s["label"] = an.stage_name(s["stage"], lang)
    for s in dec:
        if s["key"] == "suppliers_red" and s["n"] == 1:    # one supplier: straight to its requests
            s["href"] = url_for("approvals.listing", **dict(base, vendor=s["arg"]["names"]))
    base_c = _list_base(f, "1")

    def mini(key, title, labels, series, chart, unit="", dp=None, money=False, colors=None, b=None):
        return {"key": key, "title": title, "labels": labels, "chart": chart, "unit": unit,
                "series": series, "n": None, "two": len(series) > 1, "dp": dp, "sp": None,
                "base": b or base, "money": money, "colors": colors, "cols": None}
    timed = [s for s in stages if s["hours"] is not None]     # a stage nobody signed yet has no time
    extra = {"stages": mini("stages", T("proc.analytics.c.stages"), [s["label"] for s in timed],
                            [{"label": T("proc.analytics.col.hours"), "data": [s["hours"] for s in timed]}],
                            "hbar", "h", colors=["hot"] + ["base"] * max(0, len(timed) - 1)),
             "ontime": mini("ontime", T("proc.analytics.c.suppliers"), [r["supplier"] for r in suppliers],
                            [{"label": T("proc.analytics.col.ontime"), "data": [r["ontime"] for r in suppliers]}],
                            "hbar", "%", dp=[{"vendor": r["supplier"]} for r in suppliers]),
             "rejects": mini("rejects", T("proc.analytics.c.rejects"),
                             [r["dept"] or T("proc.analytics.none") for r in rejects[:12]],
                             [{"label": T("proc.analytics.col.reject"), "data": [r["rejected"] for r in rejects[:12]]},
                              {"label": T("proc.analytics.col.sent_back"), "data": [r["sent_back"] for r in rejects[:12]]},
                              {"label": T("proc.analytics.col.cancelled"), "data": [r["cancelled"] for r in rejects[:12]]}],
                             "hbar", dp=[{"dept": r["dept"]} if r["dept"] else None for r in rejects[:12]],
                             colors=["hot", "base", "muted"])}
    if full:
        extra["savings"] = mini("savings", T("proc.analytics.c.savings"),
                                [T("proc.analytics.q." + q) for q in ("first", "hi", "lo", "chosen")],
                                [{"label": "EGP", "data": [savings["firstq"], savings["hi"], savings["lo"],
                                                           savings["chosen"]]}], "bar", "EGP", money=True,
                                colors=["muted", "muted", "good", "base"])
        extra["budget"] = mini("budget", T("proc.analytics.c.budget") + " — " + str(year),
                               [r["dept"] or T("proc.analytics.none") for r in budget],
                               [{"label": T("proc.analytics.budget"), "data": [r["budget"] for r in budget]},
                                {"label": T("proc.analytics.committed"), "data": [r["actual"] for r in budget]}],
                               "bar", "EGP", dp=[{"dept": r["dept"]} if r["dept"] else None for r in budget],
                               money=True, colors=["muted", "base"], b=base_c)
        extra["price"] = mini("price", prices["item"] or T("proc.analytics.c.price"),
                              [p["month"] for p in prices["points"]],
                              [{"label": T("proc.analytics.col.price"), "data": [p["price"] for p in prices["points"]]}],
                              "line", "EGP", dp=[{"q": prices["item_name"][:100]} if prices["item_name"] else None
                                                 for _p in prices["points"]], money=True, b=base_c)
    if not full:
        k = {key: v for key, v in k.items()
             if key not in ("spend", "open_commit", "savings", "missed", "vs_first", "quotes", "competed")}
    return render_template(
        "approvals/analytics.html", active="proc_analytics", T=T, lang=lang,
        f=f, fargs=an.filter_args(f), rng=an.date_range(f), options=options,
        statuses=an.STATUSES, periods=an.PERIODS, show_money=full,
        k=k, specs=specs, stages=stages, suppliers=suppliers, savings=savings,
        year=year, budget=budget, prices=prices, rise=rise, pinned=pinned, pin_over=pin_over,
        dec=dec, rejects=rejects, related=_related(user, full),
        pin_limit=PIN_LIMIT, extra=extra, list_base=base, list_committed=base_c,
        list_open=_list_base(f, "open"), an=an,
        reset_url=url_for("approvals.analytics"), keep_extra={"rise": request.args.get("rise")} if request.args.get("rise") else {})


def _decision_links(f, base):
    """Where each "Needs your decision" line opens. Stuck = the aging screen
    (proc_view, both bands, the department filter). Unpriced / approved-no-PO
    open the wider pending / approved list (it has no such filter): their
    lines say so."""
    lst = lambda **kw: url_for("approvals.listing", **dict(base, **kw))
    return {"stuck": url_for("proc_aging.index", **({"dept": f["dept"]} if f["dept"] else {})),
            "budget_review": lst(status="budget_review"), "approved_no_po": lst(status="approved"),
            "unpriced": lst(status="pending"), "on_hold": lst(status="pending", qf="hold"),
            "late_pos": url_for("approvals.deliveries", late=1),     # proc_view, like this page
            "po_rev_pending": None,                                  # no all-requests view of it
            "suppliers_red": "#an-h-ontime", "price_rises": "#an-h-alerts", "over_budget": "#an-h-budget"}


def _related(user, full):
    """[(i18n key, url)] of the insight pages this viewer may open: each one's
    own route check, repeated here (never a link to a 403)."""
    from app.approvals import monthly_report as MR
    has = lambda *perms: any(svc.user_has_permission(user, p) for p in perms)
    mgmt = has("proc_pay", "proc_admin") and full          # savings / fast signatures
    rows = [("aging", "proc_aging.index", {}, True),
            ("overdue", "approvals.analytics_overdue", {}, has("proc_admin")),
            ("bottlenecks", "proc_bottleneck.index", {}, has("proc_admin")),
            ("savings", "approvals.savings", {}, mgmt),
            ("prpo", "approvals.pr_vs_po", {}, True),
            ("otw", "approvals.on_the_way", {}, True),
            ("late", "approvals.deliveries", {"late": 1}, True),
            ("fastsign", "approvals.fastsign_report", {}, mgmt),
            ("monthly", "approvals.monthly_report", {}, "proc_monthly" not in MR.nav_hidden(user)),
            ("itemlife", "approvals.item_life", {}, True),
            ("budgets", "approvals.budgets", {}, True)]
    # True = proc_view, which this page's own decorator already required
    return [("proc.analytics.rel." + key, url_for(ep, **kw)) for key, ep, kw, ok in rows if ok]


# --------------------------------------------------------------------------
# all requests (lazy fragment)
# --------------------------------------------------------------------------
@bp.route("/analytics/requests")
@login_required
@permission_required("proc_view")
def analytics_requests():
    """The requests behind the page's filters, for the in-page table. The list
    page's own rules: requester scope, a row's amount only with that row's money
    view and a priced request, never for the warehouse roles."""
    user, lang = _u(), _lang()
    f = an.parse_filters(request.args)
    lo, hi = an.date_range(f)
    prs = svc.list_prs(status=f["status"] or "all",
                       requester=None if svc.sees_all_prs(user) else user["username"],
                       date_from=lo, date_to=hi, dept=f["dept"], vendor=f["vendor"],
                       cat=f["cat"], cc=f["cc"], cur=f["cur"])
    money = {} if price_blind(user) else svc.money_views(user, prs)
    waiting = svc.waiting_on(prs)
    rows = []
    for pr in prs:
        shown = money.get(pr["id"]) in ("full", "own") and (pr.get("pricing_status") or "priced") == "priced"
        fx = 1.0 if (pr.get("currency") or "EGP").upper() == "EGP" else float(pr.get("fx_rate") or 1)
        hrs = svc._age_hours(pr.get("submitted_at") or pr.get("created_at"))
        rows.append({"pr": pr, "w": waiting.get(pr["id"]),
                     "egp": round(float(pr.get("total") or 0) * fx, 2) if shown else None,
                     "unpriced": (pr.get("pricing_status") or "priced") != "priced",
                     "age": int(hrs // 24) if hrs is not None else None})
    return render_template("approvals/_analytics_requests.html", rows=rows, T=_T(lang), an=an, lang=lang,
                           capped=len(prs) >= 500, has_amount=any(r["egp"] is not None for r in rows))


# --------------------------------------------------------------------------
# overdue report: late approvals + late deliveries, with every item line
# --------------------------------------------------------------------------
def _overdue():
    """(data, money) for the viewer. Time-in-stage is management data (owner
    rule, as the bottleneck screen), so the routes need proc_admin; prices on a
    line follow that request's money view, never for the warehouse roles."""
    from app.approvals import overdue as OV
    user = _u()
    d = OV.build(dept=(request.args.get("dept") or "").strip() or None,
                 with_due_soon=request.args.get("soon") == "1", lang=_lang())
    money = {} if price_blind(user) else svc.money_views(
        user, [{"id": r["pr_id"], "requester": r["requester"], "current_seq": r["seq"],
                "status": "pending"} for r in d["approvals"]]
        + [{"id": r["pr_id"], "requester": r["requester"], "current_seq": 0,
            "status": "approved"} for r in d["no_po"]])
    priced = lambda r: money.get(r["pr_id"]) in ("full", "own") and \
        (r.get("pricing_status") or "priced") == "priced"
    rows = d["approvals"] + d["no_po"]
    for r in rows:
        r["show_money"] = priced(r)
    d["value_egp"] = round(sum(r["value_egp"] for r in rows if r["show_money"]), 2)
    d["any_money"] = any(r["show_money"] for r in rows)
    return d


@bp.route("/analytics/overdue")
@login_required
@permission_required("proc_admin")
def analytics_overdue():
    lang = _lang()
    d = _overdue()
    return render_template("approvals/overdue.html", d=d, T=_T(lang), lang=lang,
                           rule=an.t("proc.analytics.ovd.rule", lang).format(
                               warn=d["warn_days"], overdue=d["overdue_days"],
                               nopo=an.NO_PO_DAYS),
                           active="proc_overdue")


@bp.route("/analytics/overdue.xlsx")
@login_required
@permission_required("proc_admin")
def analytics_overdue_xlsx():
    """The page as a workbook: one sheet per kind of late, one per their lines."""
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from app.services.file_view import file_response
    from app.approvals import xlsx as xlsxgen
    d = _overdue()
    m = d["any_money"]

    def _add(sh, row):
        """Typed text: strip what openpyxl refuses, keep =/+/-/@ as text (xlsx.put's rules)."""
        sh.append([xlsxgen._ILLEGAL.sub("", v) if isinstance(v, str) else v for v in row])
        for c in sh[sh.max_row]:
            if isinstance(c.value, str) and c.value[:1] in ("=", "+", "-", "@", "\t", "\r"):
                c.data_type, c.quotePrefix = "s", True
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Overdue approvals"
    _add(ws, ["Request", "Title", "Department", "Requester", "Priority", "Rung", "Who can sign",
               "Days on rung", "Days since submitted", "Submitted", "On rung since", "Required by",
               "Lines"] + (["Value (EGP)"] if m else []))
    for r in d["approvals"]:
        _add(ws, [r["pr_no"], r["title"], r["department"], r["requester_name"] or r["requester"],
                   r.get("priority"), r["stage_label"],
                   r["signers"]["role_names"] + (" — " + ", ".join(r["signers"]["people"])
                                                 if r["signers"]["people"] else ""),
                   r["days_on_rung"], r["days_since_submit"], (r["submitted_at"] or "")[:10],
                   (r["activated_at"] or "")[:10], (r.get("req_del_date") or "")[:10],
                   len(r["items"])] + ([r["value_egp"] if r["show_money"] else None] if m else []))
    ai = wb.create_sheet("Approval items")
    _add(ai, ["Request", "Department", "Rung", "Days on rung", "#", "Item", "Description", "Qty",
               "Unit", "In stock", "Supplier", "ETA", "Notes"]
              + (["Unit price", "Line total", "Currency"] if m else []))
    for r in d["approvals"]:
        for n, i in enumerate(r["items"], start=1):
            _add(ai, [r["pr_no"], r["department"], r["stage_label"], r["days_on_rung"], n,
                       i["item"], i["description"], i["qty"], i["unit"], i["current_stock"],
                       i["vendor"] or r.get("vendor"), (i["eta"] or "")[:10], i["notes"]]
                      + (([i["unit_cost"], i["line_total"], r["currency"]] if r["show_money"]
                          else [None, None, None]) if m else []))
    npo = wb.create_sheet("Approved, no PO")
    _add(npo, ["Request", "Title", "Department", "Requester", "Priority", "Approved on",
                "Days since approved", "Required by", "Supplier", "Lines"]
               + (["Value (EGP)"] if m else []))
    for r in d["no_po"]:
        _add(npo, [r["pr_no"], r["title"], r["department"], r["requester_name"] or r["requester"],
                    r.get("priority"), (r["approved_at"] or "")[:10], r["days_since_approved"],
                    (r.get("req_del_date") or "")[:10], r.get("vendor"), len(r["items"])]
                   + ([r["value_egp"] if r["show_money"] else None] if m else []))
    ni = wb.create_sheet("No-PO items")
    _add(ni, ["Request", "Department", "Days since approved", "#", "Item", "Description", "Qty",
               "Unit", "In stock", "Supplier", "ETA", "Notes"]
              + (["Unit price", "Line total", "Currency"] if m else []))
    for r in d["no_po"]:
        for n, i in enumerate(r["items"], start=1):
            _add(ni, [r["pr_no"], r["department"], r["days_since_approved"], n, i["item"],
                       i["description"], i["qty"], i["unit"], i["current_stock"],
                       i["vendor"] or r.get("vendor"), (i["eta"] or "")[:10], i["notes"]]
                      + (([i["unit_cost"], i["line_total"], r["currency"]] if r["show_money"]
                          else [None, None, None]) if m else []))
    ld = wb.create_sheet("Late deliveries")
    _add(ld, ["Request", "PO", "Title", "Department", "Supplier", "Promised delivery",
               "Days late", "Status"])
    for p in d["deliveries"]:
        _add(ld, [p.get("pr_no"), p.get("po_no"), p.get("title"), p.get("department"),
                   p.get("vendor") or p.get("head_vendor"), p.get("promised_date"), p["days_late"],
                   (p.get("pr_status") or "").replace("_", " ").title()])
    li = wb.create_sheet("Delivery items")
    _add(li, ["Request", "PO", "Supplier", "Item", "Description", "Unit", "Qty", "Received",
               "Outstanding", "ETA", "Days late"])
    for p in d["deliveries"]:
        for i in p.get("lines") or []:
            _add(li, [p.get("pr_no"), p.get("po_no"), i.get("vendor") or p.get("vendor")
                       or p.get("head_vendor"), i.get("item"), i.get("description"), i.get("unit"),
                       i.get("qty"), i.get("received_qty") or 0, i["outstanding"],
                       (str(i.get("eta") or "")[:10] or None), p["days_late"]])
    for sh in wb.worksheets:
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.freeze_panes = "A2"
        for n, col in enumerate(sh.iter_cols(), start=1):
            longest = max(len(str(c.value or "")) for c in col)
            sh.column_dimensions[get_column_letter(n)].width = min(max(longest + 2, 10), 42)
        sh.auto_filter.ref = sh.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return file_response(buf.getvalue(), xlsxgen.MIME, "overdue_report.xlsx")


# --------------------------------------------------------------------------
# builder
# --------------------------------------------------------------------------
@bp.route("/analytics/builder")
@login_required
@permission_required("proc_view")
def analytics_builder():
    user, lang, full = _u(), _lang(), _full()
    reports = an.visible_reports(user, full)
    editing = None
    args = request.args
    rid = request.args.get("rid", type=int)
    if rid:
        editing = next((r for r in reports if r["id"] == rid), None)
        if not editing:
            flash("Report not found.", "error")
            return redirect(url_for("approvals.analytics_builder"))
        if "d1" not in request.args:
            saved = editing["config"] or {}
            args = dict((saved.get("filters") or {}), **(saved.get("cfg") or {}))
    f = an.parse_filters(args)
    cfg, err = an.parse_config(args, money=full)
    if err:
        cfg, _e = an.parse_config({}, money=full)
    spec = _run(cfg, f, lang)
    from app.db import get_db
    conn = get_db()
    try:
        options = an.filter_options(conn)
    finally:
        conn.close()
    T = _T(lang)
    measures = [m for m in an.MEASURES if full or m not in an.money_measures()]
    return render_template(
        "approvals/analytics_builder.html", active="proc_analytics", T=T, lang=lang,
        f=f, fargs=an.filter_args(f), options=options, statuses=an.STATUSES,
        periods=an.PERIODS, cfg=cfg, err=err and _err(err, lang), spec=spec,
        dims=an.DIMS, measures=measures, aggs={m: an.MEASURES[m][1] for m in measures},
        charts=an.CHARTS, sorts=an.SORTS, line_dims=sorted(an.LINE_DIMS),
        share_only=[m for m, v in an.MEASURES.items() if v[2] == "share"],
        mine=[r for r in reports if r["owner"] == user["username"]],
        shared=[r for r in reports if r["owner"] != user["username"]],
        editing=editing if editing and editing["owner"] == user["username"] else None,
        viewing=editing, show_money=full, an=an,
        reset_url=url_for("approvals.analytics_builder", **an.config_args(cfg)),
        keep_extra=dict(an.config_args(cfg), **({"rid": rid} if rid else {})))


@bp.route("/analytics/run.<fmt>")
@login_required
@permission_required("proc_view")
def analytics_run(fmt):
    """One builder result as JSON (live preview), CSV or Excel."""
    if fmt not in ("json", "csv", "xlsx"):
        abort(404)
    lang, full = _lang(), _full()
    f = an.parse_filters(request.args)
    cfg, err = an.parse_config(request.args, money=full)
    if err:
        if fmt == "json":
            return jsonify({"error": _err(err, lang), "code": err}), (403 if err == "money_hidden" else 400)
        abort(403 if err == "money_hidden" else 400)
    spec = _run(cfg, f, lang)
    if fmt == "json":
        return jsonify(spec)
    title = an.t("proc.analytics.m." + cfg["m"], lang) + " — " + " / ".join(
        an.t("proc.analytics.dim." + d, lang) for d in (cfg["d1"], cfg.get("d2")) if d)
    money = {2 if spec["two"] else 1} if spec["money"] else ()
    return _send(fmt, "procurement_%s_by_%s" % (cfg["m"], cfg["d1"]), spec["cols"], _flat(spec), title, money)


_DATASETS = ("stages", "suppliers", "savings", "budget", "price_alerts", "rejections")


@bp.route("/analytics/data/<key>.<fmt>")
@login_required
@permission_required("proc_view")
def analytics_data(key, fmt):
    """The dashboard's non-builder tables as CSV / Excel."""
    if key not in _DATASETS or fmt not in ("csv", "xlsx"):
        abort(404)
    lang, full = _lang(), _full()
    T = _T(lang)
    if key in ("savings", "budget", "price_alerts") and not full:
        abort(403)
    f = an.parse_filters(request.args)
    money = ()
    if key == "stages":
        rows = an.stage_times(f)
        heads = [T("proc.analytics.col.stage"), T("proc.analytics.col.hours"), T("proc.analytics.col.steps"),
                 T("proc.analytics.col.rejected"), T("proc.analytics.col.waiting")]
        body = [[an.stage_name(r["stage"], lang), r["hours"], r["steps"], r["rejected"], r["waiting"]] for r in rows]
    elif key == "suppliers":
        rows = an.supplier_performance(f, top=500, money=full)
        money = {1} if full else ()
        heads = ([T("proc.analytics.col.supplier")] + ([T("proc.analytics.col.spend")] if full else [])
                 + [T("proc.analytics.col.pos"), T("proc.analytics.col.lead"), T("proc.analytics.col.ontime") + " %",
                    T("proc.analytics.col.overdue"), T("proc.analytics.col.reject") + " %",
                    T("proc.analytics.col.fill") + " %"]
                 + ([T("proc.analytics.col.score"), T("proc.analytics.col.price_var") + " %"] if full else []))
        body = [[r["supplier"]] + ([r["spend"]] if full else [])
                + [r["pos"], r["lead"], r["ontime"], r["overdue"], r["reject"], r["fill"]]
                + ([r["score"], r["price_var"]] if full else []) for r in rows]
    elif key == "rejections":
        rows = an.rejections(f)
        heads = [T("proc.analytics.f.dept"), T("proc.analytics.col.n"), T("proc.analytics.col.reject"),
                 T("proc.analytics.col.sent_back"), T("proc.analytics.col.cancelled"),
                 T("proc.analytics.col.rate") + " %"]
        body = [[r["dept"] or "—", r["n"], r["rejected"], r["sent_back"], r["cancelled"], r["rate"]] for r in rows]
    elif key == "savings":
        s = an.savings_totals(f)
        heads = [T("proc.analytics.col.value"), "EGP"]
        body = [[T("proc.analytics.q.first"), s["firstq"]], [T("proc.analytics.q.hi"), s["hi"]],
                [T("proc.analytics.q.lo"), s["lo"]], [T("proc.analytics.q.chosen"), s["chosen"]],
                [T("proc.analytics.k.savings"), round(s["firstq"] - s["chosen"], 2)],
                [T("proc.analytics.k.vs_hi"), round(s["hi"] - s["chosen"], 2)],
                [T("proc.analytics.k.missed"), round(s["chosen"] - s["lo"], 2)]]
        money = {1}
    elif key == "budget":
        year, rows = an.budget_vs_actual(f)
        heads = [T("proc.analytics.f.dept"), T("proc.analytics.year"), T("proc.analytics.budget") + " (EGP)",
                 T("proc.analytics.committed") + " (EGP)", T("proc.analytics.used") + " %"]
        body = [[r["dept"] or "—", year, r["budget"], r["actual"], r["pct"]] for r in rows]
        money = {2, 3}
    else:
        try:
            rise = float(request.args.get("rise") or 10)
        except ValueError:
            rise = 10.0
        rows = an.price_history(f, rise, limit=1000)["alerts"]
        heads = [T("proc.analytics.col.item"), T("proc.analytics.col.month"), T("proc.analytics.col.prev"),
                 T("proc.analytics.col.month"), T("proc.analytics.col.last"), T("proc.analytics.col.rise") + " %"]
        body = [[r["item"], r["prev_month"], r["prev"], r["month"], r["last"], r["rise"]] for r in rows]
        money = {2, 4}
    return _send(fmt, "procurement_" + key, heads, body, T("proc.analytics.title"), money)


# --------------------------------------------------------------------------
# saved reports
# --------------------------------------------------------------------------
_SAVE_ERRORS = {
    "name_required": "Give the report a name.",
    "money_hidden": "This report shows money, which your role does not see.",
    "share_denied": "Only Purchasing, Finance and procurement admins can share reports.",
    "not_found": "Report not found.",
    "not_owner": "Only the person who created this report can change it.",
    "bad_dim": "Choose what to group the report by.",
    "bad_measure": "Choose what the report should measure.",
    "needs_request_dim": "This measure is counted per request, so it cannot be split by item or category.",
}


def _back(default):
    nxt = request.form.get("next") or ""
    return nxt if nxt.startswith("/procurement/analytics") and "//" not in nxt else default


@bp.route("/analytics/reports", methods=["POST"])
@login_required
@permission_required("proc_view")
def analytics_save():
    user, full = _u(), _full()
    qs = {k: v[0] for k, v in parse_qs(request.form.get("qs", "")[:4000]).items() if v}
    cfg, err = an.parse_config(qs, money=full)
    rid = request.form.get("rid", type=int) if request.form.get("mode") != "new" else None
    if err:
        flash(_SAVE_ERRORS.get(err, "Report not found."), "error")
        return redirect(url_for("approvals.analytics_builder", **qs))
    ok, code, rid = an.save_report(user, request.form.get("name", ""), cfg, an.parse_filters(qs),
                                   shared=request.form.get("shared") == "1", rid=rid, full_money=full)
    if not ok:
        flash(_SAVE_ERRORS.get(code, "Report not found."), "error")
        return redirect(url_for("approvals.analytics_builder", **qs))
    flash("Report saved.", "success")
    return redirect(url_for("approvals.analytics_builder", rid=rid))


@bp.route("/analytics/reports/<int:rid>/delete", methods=["POST"])
@login_required
@permission_required("proc_view")
def analytics_delete(rid):
    ok, code = an.delete_report(_u(), rid)
    flash("Report deleted." if ok else _SAVE_ERRORS.get(code, "Report not found."),
          "success" if ok else "error")
    return redirect(_back(url_for("approvals.analytics_builder")))


@bp.route("/analytics/reports/<int:rid>/pin", methods=["POST"])
@login_required
@permission_required("proc_view")
def analytics_pin(rid):
    ok, code = an.toggle_pin(_u(), rid, _full())
    if not ok:
        flash(_SAVE_ERRORS.get(code, "Report not found."), "error")
    else:
        flash("Report pinned to the analytics dashboard." if code == "pinned" else "Report unpinned.", "success")
    return redirect(_back(url_for("approvals.analytics_builder")))

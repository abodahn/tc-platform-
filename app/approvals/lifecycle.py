# -*- coding: utf-8 -*-
"""
TC Platform — "PR vs PO": one order number's whole life, request against order.

The list (/procurement/pr-vs-po), the per-request page and the Excel all read
build(): a fixed handful of batched queries whatever the number of requests
(headers + invoices/debit notes, orders, lines, receipts, applied PO revisions,
the milestone events). Nothing new is stored.

Figures, and where each comes from:
  * requested qty = qty + issued_qty (an issue from stock lowers qty), or the
    first applied PO revision's snapshot qty + issued_qty when the order was
    revised; ordered = the line's qty on a live order; received = received_qty;
    rejected = the GRN lines' "rejected" (pr_grn.lines_json, the only place it lives).
  * estimated value = each order's value before its first applied revision
    (old_grand / snapshot grand), else the order as issued; PO value = live orders'
    grand. invoiced / outstanding = the proc_payables report's SQL (reports._INV,
    _DN, _OUTSTANDING); paid = pr_requests.paid_amount, as that report.
  * durations: otw._legs / otw._days (UTC text, hours in Python: no julianday).
Money is gated by the caller per row (svc.money_views); this module never decides it.
"""
import json
from datetime import datetime, timezone

from app.approvals import constants as C
from app.approvals import delivery as dl
from app.approvals import otw
from app.approvals import reports as RP
from app.approvals import services as svc
from app.approvals.track import _day, _hours, _parse

PO_STATUSES = ("po_issued", "in_transit", "partially_received", "received", "closed")
OPEN = ("po_issued", "in_transit", "partially_received")
STATUS_SETS = {"": PO_STATUSES, "open": OPEN, "done": ("received", "closed"),
               "approved": ("approved",), "pending": ("pending",),
               "all": ("pending", "approved") + PO_STATUSES + ("cancelled",)}
_PR_DATE = "COALESCE(NULLIF(p.request_date, ''), SUBSTR(p.created_at, 1, 10))"
# Lifecycle steps taken from the audit trail. Signatures come from pr_sign_events,
# receipts from pr_grn, invoices / payments from their own tables (money-gated).
_EVENTS = ("created", "submitted", "sent_back", "held", "resumed", "reopened", "fully_approved",
           "po_issued", "po_revised", "po_cancelled", "marked_in_transit", "issued_from_stock",
           "met_from_stock", "returned_after_receipt", "closed", "cancelled")
_SIGN_FALLBACK = ("approved", "reviewed", "endorsed", "rejected")   # requests older than pr_sign_events


def _ph(ids):
    return ",".join("?" * len(ids))


def _f(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _json(v):
    try:
        return json.loads(v or "null")
    except (TypeError, ValueError):
        return None


def filters(a):
    """The query string, cleaned: dates must parse, status must be known."""
    a = a or {}
    d1, d2 = dl._d(a.get("from")), dl._d(a.get("to"))
    if "from" not in a and "to" not in a and not (a.get("q") or "").strip():
        # first open: the last 6 months, not the whole history (an emptied box = everything)
        import datetime as _dt
        d1 = _dt.date.today() - _dt.timedelta(days=183)
    st = a.get("st") or ""
    return {"from": d1.isoformat() if d1 else "", "to": d2.isoformat() if d2 else "",
            "dept": (a.get("dept") or "").strip()[:120], "sup": (a.get("sup") or "").strip()[:120],
            "st": st if st in STATUS_SETS else "", "q": (a.get("q") or "").strip()[:100]}


def _late(promised, received_at, status, today):
    """Days late against the promise: received after it, or still owed past it."""
    due = dl._d(promised)
    if not due:
        return 0
    got = _parse(received_at)
    if got:
        return max(0, (_day(got) - due).days)
    if status in OPEN and today > due:
        return (today - due).days
    return 0


def _lines(pr, items, pos, revs, rejected):
    """Per line: requested / ordered / received / rejected / outstanding, the
    order it sits on, and the estimated vs ordered unit price."""
    head = pr.get("vendor")
    live = [p for p in pos if p.get("status") != "cancelled"]
    dead = {C.vendor_key(p.get("vendor")) for p in pos if p.get("status") == "cancelled"}
    dead -= {C.vendor_key(p.get("vendor")) for p in live}
    snap = {}
    for r in revs:                    # oldest first: the first snapshot is the order as issued
        for it in ((_json(r.get("snapshot_json")) or {}).get("items") or []):
            snap.setdefault(it.get("id"), it)
    ordered = pr.get("status") in PO_STATUSES or bool(pos)
    out = []
    for i in items:
        vk = C.vendor_key(i.get("vendor") or head)
        po = (live[0] if len(live) == 1 and len(pos) == 1
              else next((p for p in pos if C.vendor_key(p.get("vendor")) == vk), None))
        s = snap.get(i["id"]) or {}
        issued = _f(i.get("issued_qty"))
        qty, got = _f(i.get("qty")), _f(i.get("received_qty"))
        cancelled = vk in dead
        po_qty = 0.0 if cancelled else (qty if ordered else None)
        unit = svc.net_unit_price(i)
        out.append({
            "id": i["id"], "pr_id": pr["id"], "item": i.get("item"), "description": i.get("description"),
            "unit": i.get("unit"), "supplier": (i.get("vendor") or head or ""),
            "vendor": i.get("vendor"),    # delivery._lines_of splits the lines by it
            "po_no": po.get("po_no") if po else None, "cancelled": cancelled,
            "req_qty": round((_f(s["qty"]) if "qty" in s else qty) + issued, 6),
            "po_qty": po_qty, "rcv_qty": got, "rej_qty": round(rejected.get(i["id"], 0.0), 6),
            "out_qty": max(round((po_qty or 0) - got, 6), 0.0),
            "est_unit": _f(s["unit_price"]) if "unit_price" in s else _f(i.get("unit_price")),
            "po_unit": unit, "value": round((po_qty or 0) * unit, 2), "eta": (str(i.get("eta") or "")[:10] or None)})
    return out


def _estimate(pos, revs, pr):
    """Each order's value before its first applied revision; the request's value
    when nothing was ordered yet."""
    if not pos:
        return svc.pr_amounts(pr)["grand"]
    first = {}
    for r in revs:
        key = r.get("po_id") or pos[0].get("id")     # pre-split revisions = the primary order
        old = r.get("old_grand")
        if old is None:
            old = (_json(r.get("snapshot_json")) or {}).get("grand")
        if old is not None:
            first.setdefault(key, _f(old))
    return round(sum(first.get(p.get("id"), _f(p.get("grand"))) for p in pos), 2)


def build(conn, user, f, pr_id=None):
    """Rows (one per request) with lines, orders, durations and money figures.
    Scoped like the request list: a plain requester gets the requests they raised."""
    sql = ("SELECT p.*, %s AS pr_date, COALESCE(i.inv_gross,0) AS invoiced, "
           "COALESCE(p.paid_amount,0) AS paid, %s AS dn_open, %s AS outstanding "
           "FROM pr_requests p %s %s WHERE COALESCE(p.is_active,1)=1"
           % (_PR_DATE, RP._DN_OPEN, RP._OUTSTANDING, RP._INV, RP._DN))
    args = []
    if pr_id is not None:
        sql += " AND p.id=?"
        args.append(pr_id)
    else:
        sts = STATUS_SETS[f["st"]]
        sql += " AND p.status IN (%s)" % _ph(sts)
        args += list(sts)
        if f["from"]:
            sql += " AND %s >= ?" % _PR_DATE
            args.append(f["from"])
        if f["to"]:
            sql += " AND %s <= ?" % _PR_DATE
            args.append(f["to"])
        if f["dept"]:
            sql += " AND p.department = ?"
            args.append(f["dept"])
        own = otw._own_only(user)
        if own is not None:
            sql += " AND LOWER(COALESCE(p.requester,'')) = LOWER(?)"
            args.append(own)
    sql += " ORDER BY p.id DESC"
    prs = [dict(r) for r in conn.execute(sql, args).fetchall()]
    ids = [p["id"] for p in prs]
    if not ids:
        return []
    pos, items, rej, revs, grns = {}, {}, {}, {}, {}
    for r in conn.execute("SELECT * FROM pr_purchase_orders WHERE pr_id IN (%s) ORDER BY id"
                          % _ph(ids), ids).fetchall():
        pos.setdefault(r["pr_id"], []).append(dict(r))
    for r in conn.execute("SELECT * FROM pr_items WHERE pr_id IN (%s) ORDER BY seq, id"
                          % _ph(ids), ids).fetchall():
        items.setdefault(r["pr_id"], []).append(dict(r))
    for r in conn.execute("SELECT id, pr_id, grn_no, lines_json, accepted_qty, received_by, created_at "
                          "FROM pr_grn WHERE pr_id IN (%s) ORDER BY id" % _ph(ids), ids).fetchall():
        grns.setdefault(r["pr_id"], []).append(dict(r))
        m = rej.setdefault(r["pr_id"], {})
        for ln in _json(r["lines_json"]) or []:
            m[ln.get("item_id")] = m.get(ln.get("item_id"), 0.0) + _f(ln.get("rejected"))
    for r in conn.execute("SELECT pr_id, po_id, po_no, old_grand, snapshot_json, created_at "
                          "FROM pr_po_revisions WHERE pr_id IN (%s) "
                          "AND COALESCE(status,'applied')='applied' ORDER BY id" % _ph(ids),
                          ids).fetchall():
        revs.setdefault(r["pr_id"], []).append(dict(r))
    ms = otw.milestones(conn, ids)
    today = dl._today()
    out = []
    for p in prs:
        pid = p["id"]
        orders = pos.get(pid) or []
        if not orders and p.get("status") in PO_STATUSES and (p.get("po_no") or "").strip():
            orders = [   # svc._pos_for's legacy fallback (issued before the per-vendor split), no query
                {"id": None, "pr_id": pid, "po_no": p["po_no"].strip(), "vendor": p.get("vendor"),
                 "currency": p.get("currency"), "grand": svc.pr_amounts(p)["grand"],
                 "status": "issued",
                 "issued_at": None, "issued_by": None, "promised_date": None}]
        live = [o for o in orders if o.get("status") != "cancelled"]
        m = ms.get(pid, {})
        legs = otw._legs(p, m)
        po_at = min((o["issued_at"] for o in orders if o.get("issued_at")), default=None) or m.get("po_issued")
        promised = max((o["promised_date"] for o in live if o.get("promised_date")), default=None)
        lines = _lines(p, items.get(pid, []), orders, revs.get(pid, []), rej.get(pid, {}))
        etas = sorted(ln["eta"] for ln in lines if ln["eta"])
        late = _late(promised, p.get("received_at"), p.get("status"), today)
        est = _estimate(orders, revs.get(pid, []), p)
        po_val = round(sum(_f(o.get("grand")) for o in live), 2) if orders else None
        sups = []
        for o in (orders or [{"vendor": p.get("vendor")}]):
            if (o.get("vendor") or "").strip() and o["vendor"] not in sups:
                sups.append(o["vendor"])
        out.append({
            "id": pid, "pr_no": p.get("pr_no"), "title": p.get("title"), "department": p.get("department"),
            "requester": p.get("requester"), "requester_name": p.get("requester_name") or p.get("requester"),
            "status": p.get("status"), "pr_date": p.get("pr_date"), "created_at": p.get("created_at"),
            "submitted_at": p.get("submitted_at"), "approved_at": p.get("approved_at"),
            "po_at": po_at, "in_transit": m.get("in_transit"), "partly": m.get("partly"), "received_at": p.get("received_at"),
            "closed_at": p.get("closed_at"),
            "d_approve": legs["approve"], "d_po": otw._days(p.get("approved_at"), po_at),
            "d_recv": otw._days(po_at, p.get("received_at")), "d_total": legs["total"],
            "orders": orders, "po_nos": [o["po_no"] for o in orders], "suppliers": sups,
            "eta": etas[0] if etas else ((p.get("req_del_date") or "")[:10] or None),
            "promised": promised, "late": late,
            # on time = received by the promise; None while it can still make it
            "on_time": (None if not dl._d(promised) or (not p.get("received_at") and not late)
                        else late == 0),
            "qty_req": round(sum(ln["req_qty"] for ln in lines), 6),
            "qty_ord": round(sum(ln["po_qty"] or 0 for ln in lines), 6),
            "qty_rcv": round(sum(ln["rcv_qty"] for ln in lines), 6),
            "qty_rej": round(sum(ln["rej_qty"] for ln in lines), 6),
            "lines": lines, "grns": grns.get(pid, []), "revs": revs.get(pid, []),
            "currency": p.get("currency") or "EGP", "fx": svc._pr_fx(p),
            "est": est, "po_value": po_val,
            "variance": None if po_val is None else round(po_val - est, 2),
            "invoiced": round(_f(p.get("invoiced")), 2), "paid": round(_f(p.get("paid")), 2),
            "outstanding": round(_f(p.get("outstanding")), 2) if orders else None,
            "_pr": p})
    return out


def _match(r, f):
    if f["sup"] and C.vendor_key(f["sup"]) not in {C.vendor_key(s) for s in r["suppliers"]}:
        return False
    if f["q"]:
        hay = " ".join(str(x or "") for x in [r["pr_no"], r["title"], r["requester_name"]]
                       + r["po_nos"] + r["suppliers"]).lower()
        return f["q"].lower() in hay
    return True


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def report(user, a):
    """Everything the list page and the Excel show: rows (money level attached),
    filter choices, KPIs. Cross-request money only for the full money view."""
    f = filters(a)
    conn = svc.get_db()
    try:
        rows = build(conn, user, f)
    finally:
        conn.close()
    depts = sorted({r["department"] for r in rows if r["department"]})
    sups = sorted({s for r in rows for s in r["suppliers"]}, key=str.lower)
    rows = [r for r in rows if _match(r, f)]
    levels = svc.money_views(user, [r["_pr"] for r in rows]) if rows else {}
    for r in rows:
        r["money"] = levels.get(r["id"], "")
    full = svc.money_view(user) == "full"
    timed = [r["on_time"] for r in rows if r["on_time"] is not None]
    k = {"n": len(rows), "approve": _avg(r["d_approve"] for r in rows),
         "po": _avg(r["d_po"] for r in rows), "recv": _avg(r["d_recv"] for r in rows),
         "total": _avg(r["d_total"] for r in rows),
         "on_time": round(100.0 * sum(timed) / len(timed)) if timed else None,
         "n_late": sum(1 for r in rows if r["late"])}
    if full:      # EGP, so mixed currencies add up (reports.py's rule)
        k["po_value"] = round(sum((r["po_value"] or 0) * r["fx"] for r in rows), 2)
        k["variance"] = round(sum((r["variance"] or 0) * r["fx"] for r in rows), 2)
    return {"f": f, "rows": rows, "depts": depts, "suppliers": sups, "kpi": k, "money_full": full,
            "any_money": any(r["money"] for r in rows),
            "any_full": any(r["money"] == "full" for r in rows),
            "statuses": [s for s in STATUS_SETS if s]}


def timeline(conn, rows, lang="en"):
    """{pr_id: [entry]} oldest first: created, submitted, each signature (stage,
    signer, when), send-back / hold episodes, PO issued / revised / cancelled,
    on the way, each receipt (accepted / rejected, by whom), invoices and payments
    (only on rows whose money level is "full"), closed. Each entry carries the
    hours since the previous one. Free-text audit details are never shown: the
    audit trail itself stays the super admin's (owner rule)."""
    ids = [r["id"] for r in rows]
    out = {i: [] for i in ids}
    if not ids:
        return out
    full = {r["id"] for r in rows if r.get("money") == "full"}
    stage_l = svc.labels(lang)["stage"] if lang != "en" else {}

    def add(pid, at, key, who=None, **kw):
        if _parse(at):
            out[pid].append(dict(kw, at=at, key=key, who=who))

    signed = set()
    for r in conn.execute("SELECT pr_id, stage, action, signer, signer_name, seq, created_at "
                          "FROM pr_sign_events WHERE pr_id IN (%s) ORDER BY id" % _ph(ids), ids).fetchall():
        signed.add(r["pr_id"])
        act = "rejected" if (r["action"] or "").startswith("reject") else "approved"
        st = r["stage"] or ""
        add(r["pr_id"], r["created_at"], act, r["signer_name"] or r["signer"],
            stage=(stage_l.get(st) or C.stage_label(st)) if st else "", rev=(r["seq"] or 0) >= 1000)
    actors = set()
    evs = conn.execute("SELECT pr_id, action, actor, created_at FROM pr_events WHERE pr_id IN (%s) "
                       "AND action IN (%s) ORDER BY id" % (_ph(ids), _ph(_EVENTS + _SIGN_FALLBACK)),
                       ids + list(_EVENTS + _SIGN_FALLBACK)).fetchall()
    for e in evs:
        if e["action"] in _SIGN_FALLBACK and e["pr_id"] in signed:
            continue
        actors.add(e["actor"])
    for r in rows:
        for g in r.get("grns") or []:
            actors.add(g["received_by"])
    people = {}
    actors.discard(None)
    if actors:
        people = {u["username"]: u["full_name"] for u in conn.execute(
            "SELECT username, full_name FROM users WHERE username IN (%s)" % _ph(list(actors)),
            list(actors)).fetchall()}
    for e in evs:
        if e["action"] in _SIGN_FALLBACK and e["pr_id"] in signed:
            continue
        key = "rejected" if e["action"] == "rejected" else (
            "approved" if e["action"] in _SIGN_FALLBACK else e["action"])
        add(e["pr_id"], e["created_at"], key, people.get(e["actor"]) or e["actor"])
    for r in rows:
        for g in r.get("grns") or []:
            ln = _json(g["lines_json"]) or []
            add(r["id"], g["created_at"], "goods_received", people.get(g["received_by"]) or g["received_by"],
                doc=g["grn_no"], acc=_f(g["accepted_qty"]), rej=round(sum(_f(x.get("rejected")) for x in ln), 6))
    if full:
        fids = sorted(full)
        for v in conn.execute("SELECT pr_id, invoice_no, amount, tax, currency, created_by, created_at "
                              "FROM pr_invoices WHERE pr_id IN (%s) ORDER BY id" % _ph(fids), fids).fetchall():
            add(v["pr_id"], v["created_at"], "invoice_added", v["created_by"], doc=v["invoice_no"],
                amount=round(_f(v["amount"]) + _f(v["tax"]), 2), currency=v["currency"])
        for v in conn.execute("SELECT pr_id, amount, currency, reference, created_by, created_at, paid_at "
                              "FROM pr_payments WHERE pr_id IN (%s) ORDER BY id" % _ph(fids), fids).fetchall():
            add(v["pr_id"], v["created_at"] or v["paid_at"], "payment", v["created_by"], doc=v["reference"],
                amount=round(_f(v["amount"]), 2), currency=v["currency"])
    for pid, evl in out.items():
        evl.sort(key=lambda x: str(x["at"])[:19])
        prev = None
        for n, x in enumerate(evl, 1):
            x["n"], x["since_h"] = n, (_hours(prev, x["at"]) if prev else None)
            prev = x["at"]
    return out


def detail(user, pr_id, lang="en"):
    """One request's lifecycle: its row (lines, orders with per-order money),
    the journey strip and the timeline."""
    conn = svc.get_db()
    try:
        rows = build(conn, user, filters({}), pr_id=pr_id)
        if not rows:
            return None
        r = rows[0]
        r["money"] = svc.money_views(user, [r["_pr"]]).get(r["id"], "")
        single = len(r["orders"]) == 1
        for o in r["orders"]:
            lines = dl._lines_of(r["lines"], r["_pr"], o, single)
            o["delivered"] = bool(lines) and all(ln["rcv_qty"] + 1e-9 >= (ln["po_qty"] or 0) for ln in lines)
            o["state"] = ("cancelled" if o.get("status") == "cancelled" else
                          "received" if o["delivered"] else "open")
            got = r["received_at"] if o["delivered"] else None
            if o["delivered"] and not single:    # the request's date waits for the other suppliers
                ids = {ln["id"] for ln in lines}
                got = max((g["created_at"] for g in r["grns"] for x in _json(g["lines_json"]) or []
                           if x.get("item_id") in ids and _f(x.get("accepted")) > 0), default=got)
            o["late"] = 0 if o["state"] == "cancelled" or (o["delivered"] and not got) else _late(
                o.get("promised_date"), got, r["status"], dl._today())
            if r["money"] == "full":
                ex = ({"invoiced": r["invoiced"], "paid": r["paid"]} if single or not o.get("id")
                      else svc.po_exposure(conn, r["_pr"], o))
                o["invoiced"], o["paid"] = ex["invoiced"], ex["paid"]
        tl = timeline(conn, [r], lang)[r["id"]]
    finally:
        conn.close()
    keys = ["opened", "approved", "po_issued", "in_transit"]
    m = {"po_issued": r["po_at"], "in_transit": r["in_transit"], "partly": r["partly"]}
    if r["status"] == "partially_received" or r["partly"]:
        keys.append("partly")
    keys += ["received", "closed"]
    r["journey"] = otw.journey(r["_pr"], m, keys, datetime.now(timezone.utc))
    r["timeline"] = tl
    return r

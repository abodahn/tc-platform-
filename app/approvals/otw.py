# -*- coding: utf-8 -*-
"""
TC Platform — "On the way": where an approved request's goods are, for the team.

Three readers share this module:
  * the request page's tracker, which carries on past approval (delivery_track),
  * the On the way dashboard at /procurement/on-the-way (board / counts),
  * the super admin's audit trail table on the request page (audit_view).

Every date is something the engine already writes: pr_requests.created_at /
approved_at / received_at / closed_at, the po_issued, marked_in_transit and
"Partial receipt" goods_received audit events, and the promised_date on each
pr_purchase_orders row (delivery.py). Nothing new is stored.

COST. A board read is a fixed handful of queries whatever the number of orders:
delivery.open_orders (its own three), one header read, one items read, one
events read, the batched money check. The 90-day cycle-time history is one
header read plus one events read, cached per process for CACHE_SECONDS.
"""
import re
import time
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.approvals import delivery as dl
from app.approvals import services as svc
from app.approvals.track import _day, _hours, _parse

# Board sections, in the order the page shows them.
SECTIONS = ("in_transit", "po_issued", "partially_received")
FILTERS = SECTIONS + ("late", "today", "week")
WINDOW_DAYS = 90
CACHE_SECONDS = 60
LEGS = ("approve", "po", "ship", "arrive", "total")

_STATUS_RANK = {"approved": 1, "po_issued": 2, "in_transit": 3, "partially_received": 4,
                "received": 5, "closed": 6}
_STEP_RANK = {"opened": 0, "approved": 1, "po_issued": 2, "in_transit": 3, "partly": 4,
              "received": 5, "closed": 6}
# svc.mark_in_transit writes "... on the way (<carrier / waybill note>)".
_NOTE = re.compile(r"on the way \((.*)\)\s*$", re.S)
_CACHE = {}


def _ph(ids):
    return ",".join("?" * len(ids))


def milestones(conn, ids):
    """{pr_id: {"po_issued", "in_transit", "note", "partly"}} from the audit trail,
    one query for every request in `ids`."""
    ids = list(ids)
    out = {i: {} for i in ids}
    if not ids:
        return out
    for r in conn.execute(
            "SELECT pr_id, action, detail, created_at FROM pr_events WHERE action IN "
            "('po_issued','marked_in_transit','goods_received') AND pr_id IN (%s) "
            "ORDER BY id" % _ph(ids), ids).fetchall():
        m = out.setdefault(r["pr_id"], {})
        if r["action"] == "po_issued":
            m.setdefault("po_issued", r["created_at"])
        elif r["action"] == "marked_in_transit":
            m["in_transit"] = r["created_at"]
            hit = _NOTE.search(r["detail"] or "")
            m["note"] = hit.group(1).strip() if hit else None
        elif (r["detail"] or "").startswith("Partial receipt"):
            m.setdefault("partly", r["created_at"])
    return out


def journey(pr, ms, keys, now=None):
    """The request's steps along `keys` (opened, approved, po_issued, in_transit,
    partly, received, closed): state done | current | upcoming, the UTC stamp
    and Cairo day it happened, how long the leg into it took, and how long the
    current step has been waiting. A step the status is past but nobody stamped
    (an order received without ever being marked on the way) is done, undated."""
    now = now or datetime.now(timezone.utc)
    status = pr.get("status")
    rank = _STATUS_RANK.get(status, 0)
    stamp = {"opened": pr.get("created_at"), "approved": pr.get("approved_at"),
             "po_issued": ms.get("po_issued"), "in_transit": ms.get("in_transit"),
             "partly": ms.get("partly"), "received": pr.get("received_at"),
             "closed": pr.get("closed_at")}
    steps, prev_at, prev_ts, has_cur = [], None, None, False
    # The tracker's delivery half starts at po_issued: its clock runs from approval.
    before = [s for s in _STEP_RANK if _STEP_RANK[s] < _STEP_RANK[keys[0]]]
    for k in before:
        if _STEP_RANK[k] <= rank and _parse(stamp[k]):
            prev_at, prev_ts = _parse(stamp[k]), stamp[k]
    for k in keys:
        done = _STEP_RANK[k] <= rank
        at = _parse(stamp[k]) if done else None
        s = {"key": k, "state": "done" if done else "upcoming", "at": stamp[k] if at else None,
             "day": _day(at) if at else None, "took_h": None, "waited_h": None}
        if at and prev_at:
            s["took_h"] = _hours(prev_ts, stamp[k])
        if not done and not has_cur and status not in ("closed", "cancelled"):
            s["state"], has_cur = "current", True
            if prev_at:
                s["waited_h"] = max(0.0, (now - prev_at).total_seconds() / 3600.0)
        if at:
            prev_at, prev_ts = at, stamp[k]
        steps.append(s)
    return steps


def _arrival(pos, today):
    """One request's open orders -> expected arrival: the LATEST open promised date
    (the day everything is there), late = any open order past its promise."""
    dates = [p["promised_date"] for p in pos if p.get("promised_date")]
    last = max(dates) if dates else None
    late = max((p.get("days_late") or 0 for p in pos), default=0)
    left = (dl._d(last) - today).days if last and not late else None
    chip = ("late" if late else "today" if left == 0 else
            "week" if left is not None and left < 7 else "later" if left is not None else "none")
    return {"date": last, "late": late, "left": left, "chip": chip,
            "vendors": [{"vendor": p.get("vendor") or p.get("head_vendor") or "",
                         "po_no": p.get("po_no"), "promised": p.get("promised_date"),
                         "late": p.get("days_late") or 0} for p in pos]}


def delivery_track(pr, now=None):
    """The tracker's delivery half for one request (approved or later)."""
    conn = get_db()
    try:
        ms = milestones(conn, [pr["id"]]).get(pr["id"], {})
        pos = dl.open_orders(conn, pr["id"])
    finally:
        conn.close()
    keys = ["po_issued", "in_transit"]
    if pr.get("status") == "partially_received" or ms.get("partly"):
        keys.append("partly")
    keys += ["received", "closed"]
    out = {"steps": journey(pr, ms, keys, now), "note": ms.get("note")}
    out.update(_arrival(pos, dl._today()) if pos else {"date": None, "late": 0, "left": None,
                                                       "chip": "none", "vendors": []})
    return out


# --------------------------------------------------------------------------
# Cycle times
# --------------------------------------------------------------------------
def _days(a, b):
    h = _hours(a, b)
    return None if h is None else h / 24.0


def _legs(pr, ms):
    o, a, r = pr.get("created_at"), pr.get("approved_at"), pr.get("received_at")
    p, s = ms.get("po_issued"), ms.get("in_transit")
    return {"approve": _days(o, a), "po": _days(a, p), "ship": _days(p, s),
            "arrive": _days(s, r), "total": _days(o, r)}


def _recent_received(refresh=False):
    """[(requester, legs)] for requests fully received in the last WINDOW_DAYS,
    cached CACHE_SECONDS per process."""
    t = time.monotonic()
    if not refresh and _CACHE.get("at") is not None and t - _CACHE["at"] < CACHE_SECONDS:
        return _CACHE["rows"]
    cutoff = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    try:
        prs = [dict(r) for r in conn.execute(
            "SELECT id, requester, created_at, approved_at, received_at FROM pr_requests "
            "WHERE is_active=1 AND status IN ('received','closed') AND received_at >= ?",
            (cutoff,)).fetchall()]
        ms = milestones(conn, [p["id"] for p in prs])
    finally:
        conn.close()
    rows = [(p["requester"], _legs(p, ms.get(p["id"], {}))) for p in prs]
    _CACHE.update(at=t, rows=rows)
    return rows


def _averages(legs_list):
    out = {}
    for k in LEGS:
        v = [legs[k] for legs in legs_list if legs.get(k) is not None]
        out[k] = {"days": round(sum(v) / len(v), 1) if v else None, "n": len(v)}
    return out


# --------------------------------------------------------------------------
# The board
# --------------------------------------------------------------------------
def _own_only(user):
    """The list page's rule: a plain requester sees the requests they raised."""
    return None if svc.sees_all_prs(user) else (user or {}).get("username") or ""


def board(user, q="", f="", now=None):
    """Everything the On the way page shows, scoped like the request list."""
    now = now or datetime.now(timezone.utc)
    today = dl._today()
    own = _own_only(user)
    conn = get_db()
    try:
        pos = dl.open_orders(conn)
        if own is not None:
            pos = [p for p in pos if (p.get("requester") or "") == own]
        by_pr = {}
        for p in pos:
            by_pr.setdefault(p["pr_id"], []).append(p)
        ids = sorted(by_pr)
        heads, items, ms = {}, {}, {}
        if ids:
            heads = {r["id"]: dict(r) for r in conn.execute(
                "SELECT id, pr_no, title, requester, requester_name, department, status, "
                "created_at, approved_at, received_at, closed_at, total, currency "
                "FROM pr_requests WHERE id IN (%s)" % _ph(ids), ids).fetchall()}
            for r in conn.execute("SELECT pr_id, item, description FROM pr_items WHERE pr_id "
                                  "IN (%s) ORDER BY pr_id, seq, id" % _ph(ids), ids).fetchall():
                items.setdefault(r["pr_id"], []).append(r["item"] or r["description"] or "")
            ms = milestones(conn, ids)
    finally:
        conn.close()
    money = svc.money_views(user, list(heads.values())) if heads else {}
    rows = []
    for pid in ids:
        pr = heads.get(pid)
        if not pr or pr["status"] not in SECTIONS:
            continue
        m = ms.get(pid, {})
        arr = _arrival(by_pr[pid], today)
        opened = _parse(pr["created_at"])
        its = items.get(pid, [])
        rows.append(dict(
            arr, id=pid, pr_no=pr["pr_no"], title=pr["title"], status=pr["status"],
            requester=pr["requester_name"] or pr["requester"], dept=pr["department"],
            first_item=its[0] if its else (pr["title"] or ""), n_items=len(its),
            ordered=m.get("po_issued"), dispatched=m.get("in_transit"), note=m.get("note"),
            age_days=int((now - opened).total_seconds() // 86400) if opened else None,
            steps=journey(pr, m, ("opened", "approved", "po_issued", "in_transit", "received"), now),
            legs=_legs(pr, m),
            total=pr["total"] if money.get(pid) else None, currency=pr["currency"]))
    counts = {"in_transit": 0, "po_issued": 0, "partially_received": 0,
              "late": 0, "today": 0, "week": 0}
    for r in rows:
        counts[r["status"]] += 1
        counts["late"] += r["chip"] == "late"
        counts["today"] += r["chip"] == "today"
        counts["week"] += r["chip"] in ("today", "week")
    done = [legs for who, legs in _recent_received() if own is None or who == own]
    cycle = _averages([r["legs"] for r in rows] + done)
    cycle["received_n"] = len(done)
    # Arrivals chart: the overdue pile first, then each of the next 14 days.
    days = [(today + timedelta(days=i)).isoformat() for i in range(14)]
    per_day = {d: 0 for d in days}
    for r in rows:
        if r["chip"] != "late" and r["date"] in per_day:
            per_day[r["date"]] += 1
    chart = {"stages": [counts[s] for s in SECTIONS], "days": days,
             "arrivals": [counts["late"]] + [per_day[d] for d in days]}
    # Filters, then late first and soonest arrival.
    qn = (q or "").strip().lower()[:100]
    if qn:
        rows = [r for r in rows if qn in " ".join(
            [r["pr_no"] or "", r["title"] or "", r["first_item"] or ""]
            + [v["vendor"] or "" for v in r["vendors"]]
            + items.get(r["id"], [])).lower()]
    if f in SECTIONS:
        rows = [r for r in rows if r["status"] == f]
    elif f == "late":
        rows = [r for r in rows if r["chip"] == "late"]
    elif f == "today":
        rows = [r for r in rows if r["chip"] == "today"]
    elif f == "week":
        rows = [r for r in rows if r["chip"] in ("today", "week")]
    rows.sort(key=lambda r: (-r["late"], r["date"] or "9999", r["id"]))
    sections = [{"key": s, "rows": [r for r in rows if r["status"] == s]} for s in SECTIONS]
    return {"counts": counts, "cycle": cycle, "chart": chart, "sections": sections,
            "n_rows": len(rows), "today": today.isoformat()}


# --------------------------------------------------------------------------
# Audit trail as a table (super admin, request page)
# --------------------------------------------------------------------------
PHASES = ("request", "approvals", "order", "delivery", "money", "other")
_PHASE_OF = {
    "request": {"created", "submitted", "edited", "priced", "attachment", "comment", "linked",
                "requester_changed", "expenditure_kind_changed", "single_source", "unbudgeted",
                "ejr_attached", "price_search", "market_check", "pricing_reminder", "fx_set",
                "coverage_self_edit", "aggregated", "item_request_approved",
                "item_request_rejected", "newvendor_review"},
    "approvals": {"approved", "reviewed", "endorsed", "rejected", "sent_back", "held", "resumed",
                  "fully_approved", "signed_in_place", "signatures_recollected", "aging_alert",
                  "ladder_rung_removed", "deviation_approval", "warehouse_revised"},
    "order": {"agreement_drawn", "agreement_released", "cancelled"},
    "delivery": {"marked_in_transit", "shipment_updated", "goods_received", "goods_rejected",
                 "over_delivery_quarantined", "quarantine_resolved", "surplus_rejected",
                 "returned_after_receipt", "receipt_reversed", "issued_from_stock",
                 "met_from_stock", "stock_issue_reversed", "stock_posting_resolved", "disposed",
                 "po_overdue", "closed"},
    "money": {"advance_authorised", "debit_note_settled"},
}
_PHASE_PREFIX = (("quote_", "request"), ("rfq_", "request"), ("item_control", "approvals"),
                 ("escalat", "approvals"), ("single_source_", "approvals"),
                 ("unbudgeted_", "approvals"), ("po_", "order"), ("landed_charge", "delivery"),
                 ("invoice", "money"), ("payment", "money"))
# Detail text a viewer without the full money view never sees (the old list's rule).
_MONEY_DETAIL = ("invoice_added", "payment", "debit_note_settled")


def phase(action):
    a = action or ""
    for ph, names in _PHASE_OF.items():
        if a in names:
            return ph
    for prefix, ph in _PHASE_PREFIX:
        if a.startswith(prefix):
            return ph
    return "other"


def audit_view(events, lang="en", money=""):
    """The request's audit events oldest first, each with its phase, the actor's
    full name and role (one users query), the time since the previous step, and
    the detail only where the money rule allows it; plus the summary line."""
    evs = sorted((dict(e) for e in events), key=lambda e: e.get("id") or 0)
    if not evs:
        return None
    actors = sorted({e.get("actor") for e in evs if e.get("actor")})
    people = {}
    if actors:
        conn = get_db()
        try:
            people = {r["username"]: r for r in conn.execute(
                "SELECT username, full_name, role FROM users WHERE username IN (%s)"
                % _ph(actors), actors).fetchall()}
        finally:
            conn.close()
    roles = svc.labels(lang)["role"]
    rows, prev = [], None
    for n, e in enumerate(evs, 1):
        u = people.get(e.get("actor"))
        act = e.get("action") or ""
        show = e.get("detail") and (money == "full" or (money and act not in _MONEY_DETAIL))
        rows.append({"n": n, "action": act, "phase": phase(act), "actor": e.get("actor") or "",
                     "name": (u["full_name"] if u else None) or e.get("actor") or "—",
                     "role": (roles.get(u["role"]) or u["role"]) if u and u["role"] else "",
                     "at": e.get("created_at"), "ip": e.get("ip") or "",
                     "since_h": _hours(prev, e.get("created_at")) if prev else None,
                     "detail": e.get("detail") if show else ""})
        if _parse(e.get("created_at")):
            prev = e.get("created_at")
    present = []
    for r in rows:
        if r["phase"] not in present:
            present.append(r["phase"])
    return {"rows": rows, "first": rows[0]["at"], "last": rows[-1]["at"],
            "elapsed_h": _hours(rows[0]["at"], rows[-1]["at"]),
            "phases": [p for p in PHASES if p in present]}

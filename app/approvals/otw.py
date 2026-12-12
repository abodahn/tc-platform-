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
events read, the batched money check. The 90-day history (cycle times, the
received station, supplier on-time) is one header read, one events read and
one orders read, cached per process for CACHE_SECONDS. The Trends charts add _history (one
orders read, plus items and receipts of split requests), cached the same way.
"""
import json
import re
import time
from datetime import date, datetime, timedelta, timezone

from app.db import get_db
from app.approvals import delivery as dl
from app.approvals import services as svc
from app.approvals.track import _day, _hours, _parse

# Board sections, in the order the page shows them. "approved" = fully approved,
# PO not issued yet: the first station, so the board is not empty while the
# buyers have not issued the orders in the system.
SECTIONS = ("in_transit", "po_issued", "partially_received", "approved")
FILTERS = SECTIONS + ("late", "today", "week")
WINDOW_DAYS = 90
RECEIVED_DAYS = 30      # the pipeline's last station
DOTS = 12               # moving dots per pipeline leg; the rest read "+N"
WEEK_CHIPS = 6          # orders listed per arrivals-week day; the rest read "+N"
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
            m.setdefault("in_transit_first", r["created_at"])   # survives a re-mark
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
    """Requests fully received in the last WINDOW_DAYS: [{requester, received_at,
    legs, ms, pos: [(vendor, promised_date)]}], cached CACHE_SECONDS per process.
    Plus "gone": requests that left the board in the last 8 days without a full
    receipt (closed short, cancelled), for the 7-day delta: [{requester, gone_at, ms}]."""
    t = time.monotonic()
    if not refresh and _CACHE.get("at") is not None and t - _CACHE["at"] < CACHE_SECONDS:
        return _CACHE["rows"], _CACHE["gone"]
    utc = datetime.now(timezone.utc)
    cutoff = (utc - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    cut8 = (utc - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    try:
        prs = [dict(r) for r in conn.execute(
            "SELECT id, requester, vendor, created_at, approved_at, received_at FROM pr_requests "
            "WHERE is_active=1 AND status IN ('received','closed') AND received_at >= ?",
            (cutoff,)).fetchall()]
        gone = [dict(r) for r in conn.execute(
            "SELECT r.id, r.requester, MAX(e.created_at) AS gone_at FROM pr_requests r "
            "JOIN pr_events e ON e.pr_id = r.id AND e.action IN ('closed','cancelled') "
            "WHERE r.is_active=1 AND r.status IN ('closed','cancelled') AND r.received_at IS NULL "
            "AND e.created_at >= ? GROUP BY r.id, r.requester", (cut8,)).fetchall()]
        ids = [p["id"] for p in prs]
        ms = milestones(conn, ids + [g["id"] for g in gone])
        pos = {}
        if ids:
            for r in conn.execute(
                    "SELECT pr_id, vendor, promised_date FROM pr_purchase_orders WHERE pr_id IN (%s) "
                    "AND COALESCE(status,'issued') <> 'cancelled'" % _ph(ids), ids).fetchall():
                pos.setdefault(r["pr_id"], []).append((r["vendor"], r["promised_date"]))
    finally:
        conn.close()
    rows = [{"requester": p["requester"], "received_at": p["received_at"],
             "legs": _legs(p, ms.get(p["id"], {})), "ms": ms.get(p["id"], {}),
             "pos": [(v or p["vendor"] or "", d) for v, d in pos.get(p["id"], [])]}
            for p in prs]
    gone = [{"requester": g["requester"], "gone_at": g["gone_at"], "ms": ms.get(g["id"], {})}
            for g in gone]
    _CACHE.update(at=t, rows=rows, gone=gone)
    return rows, gone


def _averages(legs_list):
    out = {}
    for k in LEGS:
        v = [legs[k] for legs in legs_list if legs.get(k) is not None]
        out[k] = {"days": round(sum(v) / len(v), 1) if v else None, "n": len(v)}
    return out


def cycle_bar(cycle):
    """The four legs as one segmented bar: each known leg's share of their sum,
    an unknown leg (no data) a fixed neutral slice so it still shows as "no data
    yet". A known 0-day leg is 0 wide (the template gives it a hairline)."""
    keys = LEGS[:4]
    known = sum(cycle[k]["days"] or 0 for k in keys)
    n_none = sum(1 for k in keys if cycle[k]["days"] is None)
    none_pct = 12.0 if n_none < 4 else 25.0
    left = 100.0 - none_pct * n_none
    return [{"key": k, "days": cycle[k]["days"], "n": cycle[k]["n"],
             "pct": none_pct if cycle[k]["days"] is None else
             round(cycle[k]["days"] / known * left, 2) if known else 0.0}
            for k in keys]


def bar_total(bar):
    """What the bar adds up to: the sum of the shown leg averages (None when no
    leg has data), so the number at the end of the bar is the bar."""
    days = [s["days"] for s in bar if s["days"] is not None]
    return round(sum(days), 1) if days else None


def suppliers(received, open_pos):
    """Per supplier, worst first: on-time % = orders received on or before the
    promised day / (received with a promise + open orders already past it);
    late now; average days late over every late one. Orders with no promised
    date are left out. A request's received_at stands for each of its orders.
    shortcut: per-order receipt dates are not stored, so a split request uses the
    request's last receipt; store a received_at per order if suppliers dispute it."""
    out = {}

    def sup(v):
        return out.setdefault(v or "—", {"vendor": v or "—", "on_time": 0, "late": 0,
                                         "late_now": 0, "late_days": []})
    for r in received:
        got = _parse(r["received_at"])
        if not got:
            continue
        got = _day(got)
        for vendor, promised in r["pos"]:
            due = dl._d(promised)
            if not due:
                continue
            x = sup(vendor)
            if got <= due:
                x["on_time"] += 1
            else:
                x["late"] += 1
                x["late_days"].append((got - due).days)
    for p in open_pos:
        if p.get("promised_date") and (p.get("days_late") or 0) > 0:
            x = sup(p.get("vendor") or p.get("head_vendor"))
            x["late_now"] += 1
            x["late_days"].append(p["days_late"])
    rows = []
    for x in out.values():
        n = x["on_time"] + x["late"] + x["late_now"]
        if not n:
            continue
        pct = round(100.0 * x["on_time"] / n)
        d = x.pop("late_days")
        x.update(n=n, pct=pct, avg_late=round(sum(d) / len(d), 1) if d else None,
                 tone="good" if pct >= 90 else "warn" if pct >= 70 else "crit")
        rows.append(x)
    rows.sort(key=lambda x: (x["pct"], -x["late_now"], -(x["avg_late"] or 0), x["vendor"].lower()))
    return rows


def arrivals_week(rows, today):
    """The late pile (only when there is one), then today .. today+6: the
    orders expected each day, late-most / earliest first."""
    days = [{"key": "late", "date": None, "rows": []}] + [
        {"key": "today" if i == 0 else "day", "date": (today + timedelta(days=i)).isoformat(),
         "wd": (today + timedelta(days=i)).weekday(), "rows": []} for i in range(7)]
    at = {d["date"]: d for d in days[1:]}
    for r in sorted(rows, key=lambda r: (-r["late"], r["date"] or "", r["id"])):
        d = days[0] if r["chip"] == "late" else at.get(r["date"])
        if d is not None:
            d["rows"].append({"id": r["id"], "pr_no": r["pr_no"], "late": r["late"],
                              "vendor": next((v["vendor"] for v in r["vendors"] if v["vendor"]), "")})
    if not days[0]["rows"]:
        days.pop(0)
    return days


# --------------------------------------------------------------------------
# Trends: the four charts under the list. Pure functions over _history()
# (one query, cached) and the board's own rows; a request is one "order",
# exactly as in the list and the Late counter.
# --------------------------------------------------------------------------
TREND_DAYS = 30
TREND_MONTHS = 6
LATE_BACK = 90          # "received late" window of the how-late histogram
TOP_BARS = 8
BUCKETS = (("1", 1, 1), ("2-3", 2, 3), ("4-7", 4, 7), ("8-14", 8, 14), ("15+", 15, None))
_HCACHE = {}


def _cday(ts):
    at = _parse(ts)
    return _day(at) if at else None


def _month_start(d, back):
    y, m = divmod(d.year * 12 + d.month - 1 - back, 12)
    return date(y, m + 1, 1)


def _history(refresh=False):
    """Every request with an issued order that could have been open in the last
    TREND_DAYS, or fully received since the first of the month TREND_MONTHS-1
    ago: [{id, requester, pos: [(issued, promised | None, end | None, cancelled)],
    received: day | None, ended: day | None}], cached CACHE_SECONDS per process.
    An order's "end" is the day it stopped being owed on its own: delivered in
    full on a split request (its last goods receipt), or cancelled (cancel_po's
    cancelled_at, else the request's cancel event). "ended" = the request left
    the board without a full receipt: closed short (closed_at) or cancelled.
    Days are Cairo days. Three queries: orders, then items and receipts of the
    split requests."""
    t = time.monotonic()
    if not refresh and _HCACHE.get("at") is not None and t - _HCACHE["at"] < CACHE_SECONDS:
        return _HCACHE["rows"]
    today = dl._today()
    # UTC stamps against Cairo days: a day of slack here, the day math is in python
    cut_rec = (_month_start(today, TREND_MONTHS - 1) - timedelta(days=1)).isoformat()
    cut_end = (today - timedelta(days=max(TREND_DAYS, LATE_BACK) + 1)).isoformat()
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT o.pr_id, o.vendor, o.status AS o_status, o.cancelled_at AS o_cancelled, "
            "o.promised_date, COALESCE(o.issued_at, p.approved_at, p.created_at) AS issued_at, "
            "p.requester, p.vendor AS head_vendor, p.status, p.received_at, p.closed_at, "
            "(SELECT MAX(e.created_at) FROM pr_events e WHERE e.pr_id = p.id "
            " AND e.action IN ('cancelled','po_cancelled')) AS cancelled_at "
            "FROM pr_purchase_orders o JOIN pr_requests p ON p.id = o.pr_id "
            "WHERE p.is_active=1 AND ("
            "p.status IN ('po_issued','in_transit','partially_received') "
            "OR (p.status IN ('received','closed') AND p.received_at >= ?) "
            "OR (p.status = 'closed' AND p.received_at IS NULL AND p.closed_at >= ?) "
            "OR (p.status = 'cancelled' AND EXISTS (SELECT 1 FROM pr_events e2 WHERE "
            "e2.pr_id = p.id AND e2.action IN ('cancelled','po_cancelled') "
            "AND e2.created_at >= ?)))",
            (cut_rec, cut_end, cut_end)).fetchall()]
        n_po = {}
        for r in rows:
            n_po[r["pr_id"]] = n_po.get(r["pr_id"], 0) + 1
        split = sorted(k for k, n in n_po.items() if n > 1)
        items, grns = {}, {}
        if split:
            for r in conn.execute("SELECT id, pr_id, vendor, qty, received_qty FROM pr_items "
                                  "WHERE pr_id IN (%s)" % _ph(split), split).fetchall():
                items.setdefault(r["pr_id"], []).append(dict(r))
            for r in conn.execute("SELECT pr_id, lines_json, created_at FROM pr_grn WHERE pr_id "
                                  "IN (%s) ORDER BY id" % _ph(split), split).fetchall():
                try:
                    got = {l.get("item_id") for l in json.loads(r["lines_json"] or "[]")
                           if float(l.get("accepted") or 0) > 0}
                except (ValueError, TypeError, AttributeError):
                    got = set()
                grns.setdefault(r["pr_id"], []).append((_cday(r["created_at"]), got))
    finally:
        conn.close()

    def delivered(r):
        """A split order's own receipt day, None while it is still owed: the last
        receipt that took any of its lines (after it nothing more came for them).
        shortcut: a receipt reversed and never re-received is not replayed; replay
        pr_grn quantities if that skews the chart."""
        lines = dl._lines_of(items.get(r["pr_id"], []), {"vendor": r["head_vendor"]}, r, False)
        if not lines or dl._outstanding(lines):
            return None
        ids = {i["id"] for i in lines}
        days = [d for d, got in grns.get(r["pr_id"], []) if d and got & ids]
        # no receipt on record (met another way): not owed, never counted late
        return max(days) if days else _cday(r["issued_at"])

    out = {}
    for r in rows:
        h = out.get(r["pr_id"])
        st, got = r["status"], r["received_at"]
        if h is None:
            h = out[r["pr_id"]] = {
                "id": r["pr_id"], "requester": r["requester"] or "", "pos": [],
                "received": _cday(got) if st in ("received", "closed") else None,
                "ended": (_cday(r["closed_at"]) if st == "closed" and not got else
                          _cday(r["cancelled_at"]) if st == "cancelled" else None)}
        gone = r["o_status"] == "cancelled"
        if gone:
            end = _cday(r["o_cancelled"]) or _cday(r["cancelled_at"]) or _cday(r["issued_at"])
        else:
            end = delivered(r) if n_po[r["pr_id"]] > 1 else None
        h["pos"].append((_cday(r["issued_at"]), dl._d(r["promised_date"]), end, gone))
    rows = list(out.values())
    _HCACHE.update(at=t, rows=rows)
    return rows


def _due(h):
    """The request's expected arrival: its latest promise over orders not cancelled."""
    return max((p[1] for p in h["pos"] if p[1] and not p[3]), default=None)


def late_per_day(hist, today, days=TREND_DAYS):
    """[{date, n}] for each of the last `days` days, today last: requests late at
    the end of day d = an order issued on/before d, promised before d and still
    owed at d (not delivered / cancelled by d), the request not fully received,
    closed short or cancelled by d."""
    out = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        out.append({"date": d.isoformat(), "n": sum(
            1 for h in hist
            if (h["received"] is None or h["received"] > d) and (h["ended"] is None or h["ended"] > d)
            and any(due and due < d and (iss is None or iss <= d) and (end is None or end > d)
                    for iss, due, end, _ in h["pos"]))})
    return out


def on_time_by_month(hist, today, months=TREND_MONTHS):
    """[{month: "YYYY-MM", m, n, on_time, pct, tone}], oldest first: requests fully
    received in that month, on time = received on/before their latest promised
    date (the list's "expected arrival"). No promised date: left out. A month
    with nothing received has pct None."""
    out = [{"month": m.strftime("%Y-%m"), "m": m.month, "n": 0, "on_time": 0, "pct": None,
            "tone": None} for m in (_month_start(today, k) for k in range(months - 1, -1, -1))]
    at = {o["month"]: o for o in out}
    for h in hist:
        due = _due(h)
        o = at.get(h["received"].strftime("%Y-%m")) if h["received"] and due else None
        if o:
            o["n"] += 1
            o["on_time"] += h["received"] <= due
    for o in out:
        if o["n"]:
            o["pct"] = round(100.0 * o["on_time"] / o["n"])
            o["tone"] = "good" if o["pct"] >= 90 else "warn" if o["pct"] >= 70 else "crit"
    return out


def bucket(days):
    return next((k for k, lo, hi in BUCKETS if days >= lo and (hi is None or days <= hi)), None)


def late_buckets(open_days, received_days):
    """Days late, bucketed 1 / 2-3 / 4-7 / 8-14 / 15+: [{key, open, received}]."""
    out = [{"key": k, "open": 0, "received": 0} for k, _, _ in BUCKETS]
    at = {o["key"]: o for o in out}
    for kind, days in (("open", open_days), ("received", received_days)):
        for n in days:
            k = bucket(n)
            if k:
                at[k][kind] += 1
    return out


def top_bars(totals, k=TOP_BARS):
    """{label: amount} -> the biggest k as [{label, v, pct}], the rest as one
    "others" row (label None, n_more); pct is the share of the longest bar."""
    items = sorted(((v, lab) for lab, v in totals.items() if v > 0),
                   key=lambda x: (-x[0], str(x[1]).lower()))
    rows = [{"label": lab, "v": v} for v, lab in items[:k]]
    if items[k:]:
        rows.append({"label": None, "v": sum(v for v, _ in items[k:]), "n_more": len(items) - k})
    top = max((r["v"] for r in rows), default=0)
    for r in rows:
        r["pct"] = round(100.0 * r["v"] / top, 1) if top else 0.0
    return rows


def _scale(top):
    """A round axis top and its ticks for whole counts (at most 5 ticks)."""
    step = next((s for s in (1, 2, 5, 10, 20, 25, 50, 100, 250, 500) if top <= 4 * s),
                -(-top // 4))
    hi = step * max(1, -(-top // step))
    return hi, list(range(0, hi + 1, step))


def trends(hist, rows, by_pr, today, money):
    """What the four Trends charts draw, in the viewer's own scope: `hist`
    (_history, already scoped), the board's rows before any filter and their open
    orders `by_pr`. `money` is the Value on the way flag; without it the fourth
    chart counts open orders by department instead."""
    days = late_per_day(hist, today)
    hi, ticks = _scale(max(d["n"] for d in days))
    n = len(days)
    pts = [(round((i + 0.5) * 300.0 / n, 2), round(100 - d["n"] * 100.0 / hi, 2))
           for i, d in enumerate(days)]
    line = "M" + " L".join("%g,%g" % p for p in pts)
    late = {"days": days if hist or rows else [], "now": days[-1]["n"],
            "now_p": round(days[-1]["n"] * 100.0 / hi, 2),
            "ticks": [{"v": t, "p": round(t * 100.0 / hi, 2)} for t in ticks],
            "line": line, "area": "%s L%g,100 L%g,100 Z" % (line, pts[-1][0], pts[0][0]),
            "x": [{"date": days[i]["date"], "p": round((i + 0.5) * 100.0 / n, 2)}
                  for i in (0, 10, 20)]}
    months = on_time_by_month(hist, today)
    back = today - timedelta(days=LATE_BACK)
    rec_late = []
    for h in hist:
        due = _due(h)
        if h["received"] and due and back < h["received"] <= today and h["received"] > due:
            rec_late.append((h["received"] - due).days)
    bk = late_buckets([r["late"] for r in rows if r["chip"] == "late"], rec_late)
    top = max((b["open"] + b["received"] for b in bk), default=0)
    for b in bk:
        b["open_p"] = round(b["open"] * 100.0 / top, 2) if top else 0
        b["rec_p"] = round(b["received"] * 100.0 / top, 2) if top else 0
    if money:
        # Value on the way split over the request's open orders by order value
        # (evenly when unpriced), so the bars add up to the counter.
        val = {}
        for r in rows:
            pos = by_pr.get(r["id"]) or []
            if r["total"] is None or not pos:
                continue
            g = [max(0.0, float(p.get("grand") or 0)) for p in pos]
            for p, w in zip(pos, g):
                v = (p.get("vendor") or p.get("head_vendor") or "").strip() or "—"
                share = w / sum(g) if sum(g) else 1.0 / len(pos)
                val[v] = val.get(v, 0.0) + (r["total"] or 0) * r["fx"] * share
        bars = {"kind": "value", "rows": [dict(b, v=round(b["v"])) for b in top_bars(val)]}
    else:
        cnt = {}
        for r in rows:
            cnt[r["dept"] or ""] = cnt.get(r["dept"] or "", 0) + 1
        bars = {"kind": "dept", "rows": top_bars(cnt)}
    return {"late": late, "months": months, "months_any": any(m["n"] for m in months),
            "buckets": bk, "buckets_n": {"open": sum(b["open"] for b in bk),
                                         "received": sum(b["received"] for b in bk)},
            "bars": bars}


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
        sql = "SELECT id FROM pr_requests WHERE is_active=1 AND status='approved'"
        args = ()
        if own is not None:
            sql, args = sql + " AND requester=?", (own,)
        for r in conn.execute(sql, args).fetchall():
            by_pr.setdefault(r["id"], [])
        ids = sorted(by_pr)
        heads, items, ms = {}, {}, {}
        if ids:
            heads = {r["id"]: dict(r) for r in conn.execute(
                "SELECT id, pr_no, title, requester, requester_name, department, status, vendor, "
                "created_at, approved_at, received_at, closed_at, total, currency, fx_rate "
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
        if not by_pr[pid] and pr["vendor"]:   # waiting for its PO: the request's supplier
            arr["vendors"] = [{"vendor": pr["vendor"], "po_no": None, "promised": None, "late": 0}]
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
            total=pr["total"] if money.get(pid) else None, currency=pr["currency"],
            # EGP equivalent, the rule services uses for the approval thresholds
            fx=1.0 if (pr["currency"] or "EGP") == "EGP" else float(pr["fx_rate"] or 1) or 1.0))
    recent, gone = _recent_received()
    recent = [r for r in recent if own is None or r["requester"] == own]
    gone = [g for g in gone if own is None or g["requester"] == own]
    cut30 = (now - timedelta(days=RECEIVED_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    counts = {"in_transit": 0, "po_issued": 0, "partially_received": 0, "approved": 0,
              "late": 0, "today": 0, "week": 0,
              "received": sum(1 for r in recent if (r["received_at"] or "") >= cut30)}
    for r in rows:
        counts[r["status"]] += 1
        counts["late"] += r["chip"] == "late"
        counts["today"] += r["chip"] == "today"
        counts["week"] += r["chip"] in ("today", "week")
    cycle = _averages([r["legs"] for r in rows] + [r["legs"] for r in recent])
    cycle["received_n"] = len(recent)
    cycle["bar"] = cycle_bar(cycle)
    cycle["bar_total"] = bar_total(cycle["bar"])
    # Pipeline: a station per stage; its orders ride the leg out of it, late first.
    pipe = {}
    for s in SECTIONS:
        mine = sorted((r for r in rows if r["status"] == s), key=lambda r: (-r["late"], r["id"]))
        n = len(mine)
        pipe[s] = {"key": s, "n": n, "late": sum(1 for r in mine if r["chip"] == "late"),
                   "dots": [{"late": r["chip"] == "late",
                             "p": round((i + 0.5) * 100.0 / min(n, DOTS), 1)}
                            for i, r in enumerate(mine[:DOTS])],
                   "more": max(0, n - DOTS)}
    # The way goods move: waiting for PO -> ordered -> on the way -> partly received (-> received).
    pipe = [pipe["approved"], pipe["po_issued"], pipe["in_transit"], pipe["partially_received"]]
    # Value, trends and the arrivals week are about orders actually placed.
    placed = [r for r in rows if r["status"] != "approved"]
    # On the way a week ago, from stamps that never move: first marked on the
    # way by then, and neither partly nor fully received by then; counting the
    # ones still open, received since, or closed short / cancelled since.
    # shortcut: a receipt reversed back to "ordered" is not replayed; drop the
    # delta if reversals become common.
    t7 = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    def was_on_way(m, received_at):
        first = m.get("in_transit_first")
        return bool(first and first <= t7
                    and not (m.get("partly") and m["partly"] <= t7)
                    and not (received_at and received_at <= t7))
    deltas = {"in_transit": counts["in_transit"] - (
        sum(was_on_way(ms.get(r["id"], {}), None) for r in rows)
        + sum(was_on_way(r["ms"], r["received_at"]) for r in recent)
        + sum(was_on_way(g["ms"], None) for g in gone if (g["gone_at"] or "") > t7))}
    # Value on the way: only when every order in scope shows its value anyway.
    money_all = svc.money_view(user) == "full" or (
        bool(placed) and all(r["total"] is not None for r in placed))
    value = round(sum((r["total"] or 0) * r["fx"] for r in placed)) if money_all else None
    tr = trends([h for h in _history() if own is None or h["requester"] == own],
                placed, by_pr, today, value is not None)
    week = arrivals_week(placed, today)
    vendors = suppliers(recent, pos)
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
    # Late orders first, in their own group whatever their stage.
    sections = [{"key": "late", "rows": [r for r in rows if r["chip"] == "late"]}] + [
        {"key": s, "rows": [r for r in rows if r["status"] == s and r["chip"] != "late"]}
        for s in SECTIONS]
    return {"counts": counts, "deltas": deltas, "value": value, "cycle": cycle, "pipe": pipe,
            "week": week, "suppliers": vendors, "sections": sections, "trends": tr,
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
    "approvals": {"approved", "reviewed", "endorsed", "rejected", "sent_back", "held", "resumed", "reopened",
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
# What a price-blind reader (the warehouse) may still read: steps whose detail
# never carries a price — the reason, the who/what, quantities.
_NO_PRICE_DETAIL = ("approved", "reviewed", "endorsed", "rejected", "sent_back", "held",
                    "resumed", "reopened", "submitted", "comment",
                    "goods_received", "goods_rejected",
                    "over_delivery_quarantined", "marked_in_transit", "stock_issue_reversed",
                    "item_control_skipped", "cancelled")  # not created/closed/warehouse_revised: they carry totals


def phase(action):
    a = action or ""
    for ph, names in _PHASE_OF.items():
        if a in names:
            return ph
    for prefix, ph in _PHASE_PREFIX:
        if a.startswith(prefix):
            return ph
    return "other"


def audit_view(events, lang="en", money="", blind=False):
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
        show = e.get("detail") and (money == "full" or (money and act not in _MONEY_DETAIL)
                                    or (blind and act in _NO_PRICE_DETAIL))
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

# -*- coding: utf-8 -*-
"""
TC Platform — the Overdue report: everything late in procurement, with its lines.

Two kinds of late, each read from the code that already owns it (nothing is
re-measured here, so this page can never disagree with the screen it drills from):

  * approvals — a request sitting on its current rung past the overdue line
    (aging.aging_view: same clocks, same knobs, same "who can sign");
  * no PO — a fully approved request still without a purchase order after
    analytics.NO_PO_DAYS (the same rule as the analytics decisions panel);
  * deliveries — an issued order still owed goods past its promised date
    (delivery.open_orders: same backfill, same outstanding rule).

Each request carries its item lines. Prices on a line only travel with a money
view on that request, as everywhere else; the route decides that.
"""
from app.db import get_db
from app.approvals import aging
from app.approvals import services as svc
from app.approvals import delivery as dl

_ITEM_COLS = ("id, pr_id, seq, item, description, unit, qty, current_stock, vendor, "
              "unit_price, net_price, notes, eta, received_qty")


def _items(conn, ids):
    if not ids:
        return {}
    out = {}
    for r in conn.execute("SELECT %s FROM pr_items WHERE pr_id IN (%s) ORDER BY pr_id, seq, id"
                          % (_ITEM_COLS, ",".join("?" * len(ids))), tuple(ids)).fetchall():
        d = dict(r)
        unit = d["net_price"] if d["net_price"] is not None else d["unit_price"]
        d["unit_cost"] = float(unit or 0)
        d["line_total"] = round(float(d["qty"] or 0) * d["unit_cost"], 2)
        out.setdefault(d["pr_id"], []).append(d)
    return out


def _heads(conn, ids):
    """The request-header facts the aging rows do not carry."""
    if not ids:
        return {}
    return {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, priority, req_del_date, vendor, pricing_status, status FROM pr_requests "
        "WHERE id IN (%s)" % ",".join("?" * len(ids)), tuple(ids)).fetchall()}


_NO_PO_SQL = ("SELECT id AS pr_id, pr_no, title, department, requester, requester_name, currency, "
              "total, tax_rate, fx_rate, approved_at, submitted_at, priority, req_del_date, vendor, "
              "pricing_status FROM pr_requests WHERE status = 'approved' AND COALESCE(is_active, 1) = 1 "
              "AND COALESCE(approved_at, '') <> ''")


def _no_po(conn, dept):
    """Approved requests waiting longer than NO_PO_DAYS for their purchase order."""
    from app.approvals.analytics import NO_PO_DAYS
    sql, args = _NO_PO_SQL, ()
    if dept:
        sql, args = sql + " AND TRIM(department) = ?", (dept,)
    out = []
    for r in conn.execute(sql, args).fetchall():
        d = dict(r)
        days = aging._days(d["approved_at"])
        if days is not None and days >= NO_PO_DAYS:
            d["days_since_approved"] = round(days, 1)
            d["value_egp"] = svc.egp_commitment(d)
            out.append(d)
    out.sort(key=lambda d: -d["days_since_approved"])
    return out


def build(dept=None, with_due_soon=False, lang="en"):
    """{"approvals": [...], "no_po": [...], "deliveries": [...], knobs, departments} — longest late first."""
    v = aging.aging_view(department=dept, lang=lang)
    bands = ("overdue", "warn") if with_due_soon else ("overdue",)
    approvals = [r for r in v["rows"] if r["level"] in bands]
    conn = get_db()
    try:
        late = [p for p in dl.open_orders(conn) if p["days_late"] > 0
                and (not dept or (p.get("department") or "").strip() == dept)]
        no_po = _no_po(conn, dept)
        ids = sorted({r["pr_id"] for r in approvals})
        items, heads = _items(conn, ids + [r["pr_id"] for r in no_po]), _heads(conn, ids)
        depts = {(r["department"] or "").strip() for r in conn.execute(
            "SELECT DISTINCT department FROM pr_requests WHERE is_active=1").fetchall()}
    finally:
        conn.close()
    for r in approvals:
        r["items"] = items.get(r["pr_id"], [])
        r.update({k: v2 for k, v2 in (heads.get(r["pr_id"]) or {}).items() if k != "id"})
    for r in no_po:
        r["items"] = items.get(r["pr_id"], [])
    for p in late:
        for i in p.get("lines") or []:
            qty, got = float(i.get("qty") or 0), float(i.get("received_qty") or 0)
            i["outstanding"] = max(round(qty - got, 6), 0)
    return {
        "approvals": approvals, "no_po": no_po, "deliveries": late,
        "warn_days": v["warn_days"], "overdue_days": v["overdue_days"],
        "dept": dept or "", "due_soon": bool(with_due_soon),
        "departments": sorted(d for d in depts if d),
        "n_items": sum(len(r["items"]) for r in approvals + no_po)
                   + sum(1 for p in late for i in p.get("lines") or [] if i["outstanding"] > 0),
    }

"""Unusual-quantity control: is this line's quantity far above what THIS
department usually asks for, for the SAME item?

Informs, never blocks. The baseline is the department's own previous requests
for the item over the last 12 months that actually went through (approved and
later), compared like for like:

  * same item: the catalogue id when the line has one, else the normalised
    name (lower-cased, whitespace collapsed);
  * same unit: history in another unit is never converted — a unit mismatch
    gives no flag rather than a wrong one;
  * per REQUEST: two lines for the item on one earlier request count as one
    data point of their summed quantity.

Flag when   qty > max(median_x x median per-request qty,
                      month_x  x the highest monthly total)
with at least `min_samples` prior requests. Both multipliers and the sample
floor are Workflow & Governance knobs (constants.WORKFLOW_SETTINGS qtyflag_*).

Warehouse issues are NOT part of the baseline: spare-part issues are booked to
maintenance tickets (the machine's floor department, not the requesting one)
and wh_issue_requests carry a free-text destination and warehouse material ids
that do not map to catalogue items — neither can be attributed to a request
department without guessing.

No money is read or returned here: quantities, dates and request numbers only.
"""
from datetime import datetime, timedelta, timezone
from statistics import median

from app.approvals import services as svc
from app.timefmt import local as _local

LOOKBACK_DAYS = 365
# Went through the ladder. Pending/draft are not demand yet; rejected and
# cancelled were refused, so they must not raise the "usual" figure.
COUNTED = ("approved", "po_issued", "in_transit", "partially_received",
           "received", "closed")
RECENT_SHOWN = 5


def _norm(s):
    return " ".join(str(s or "").split()).lower()


def _line_key(it):
    iid = it.get("item_id")
    try:
        iid = int(iid) if iid not in (None, "") else None
    except (TypeError, ValueError):
        iid = None
    if iid:
        return ("id", iid)
    name = _norm(it.get("item") or it.get("description"))
    return ("name", name) if name else None


def assess(conn, department, lines, *, exclude_pr_id=None, before=None):
    """[{item_id, item, description, unit, qty}] -> [result per line, same order].

    result = {"status": flag|ok|none|few|unit_mismatch, "qty", "median",
              "max_month", "threshold", "n", "recent": [{pr_no, date, qty}]}
    `before` (a "YYYY-MM-DD HH:MM:SS" string) closes the window, so an old
    request is judged against what came BEFORE it, not after. Two queries
    (history + the three knobs)."""
    dept = _norm(department)
    keys = [_line_key(it) for it in lines]
    blank = {"status": "none", "n": 0, "recent": []}
    if not dept or not any(keys):
        return [dict(blank) for _ in lines]

    end = (str(before or "")[:19].replace("T", " ")
           or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    if len(end) == 10:                                  # a bare date
        end += " 00:00:00"
    start = (datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
             - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    ids = sorted({k[1] for k in keys if k and k[0] == "id"})
    names = sorted({k[1] for k in keys if k and k[0] == "name"})
    conds, params = [], []
    if ids:
        conds.append("i.item_id IN (%s)" % ",".join("?" * len(ids)))
        params += ids
    if names:
        # LOWER/TRIM narrows in SQL; the exact normalised compare is redone below.
        conds.append("LOWER(TRIM(i.item)) IN (%s)" % ",".join("?" * len(names)))
        params += names
    rows = conn.execute(
        "SELECT i.pr_id, i.item_id, i.item, i.unit, i.qty, p.pr_no, "
        "COALESCE(p.submitted_at, p.created_at) AS d "
        "FROM pr_items i JOIN pr_requests p ON p.id = i.pr_id "
        "WHERE p.is_active=1 AND LOWER(TRIM(p.department))=? "
        "AND p.status IN (%s) AND p.id <> ? "
        "AND COALESCE(p.submitted_at, p.created_at) >= ? "
        "AND COALESCE(p.submitted_at, p.created_at) < ? AND (%s)"
        % (",".join("?" * len(COUNTED)), " OR ".join(conds)),
        (dept,) + COUNTED + (int(exclude_pr_id or 0), start, end) + tuple(params)
    ).fetchall()

    knobs = ("qtyflag_median_x", "qtyflag_month_x", "qtyflag_min_samples")
    try:                                # one round trip for all three knobs
        stored = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM proc_settings WHERE key IN (?,?,?)", knobs)}
    except Exception:                   # pre-migration: constants, as _raw_setting
        stored = {}
    s = {k: svc.num_setting(conn, k, rows=stored) for k in knobs}
    out = []
    for it, key in zip(lines, keys):
        if not key:
            out.append(dict(blank))
            continue
        unit = _norm(it.get("unit"))
        hist = [r for r in rows if (
            (key[0] == "id" and r["item_id"] == key[1])
            or (key[0] == "name" and _norm(r["item"]) == key[1]))]
        same = [r for r in hist if _norm(r["unit"]) == unit]
        if hist and not same:
            out.append({"status": "unit_mismatch", "n": 0, "recent": []})
            continue
        per_pr, month, meta = {}, {}, {}
        for r in same:
            q = float(r["qty"] or 0)
            per_pr[r["pr_id"]] = per_pr.get(r["pr_id"], 0.0) + q
            m = str(r["d"] or "")[:7]
            month[m] = month.get(m, 0.0) + q
            meta[r["pr_id"]] = (r["pr_no"], _local(r["d"], 10))
        n = len(per_pr)
        recent = sorted(({"pr_no": meta[p][0], "date": meta[p][1], "qty": q}
                         for p, q in per_pr.items()),
                        key=lambda x: x["date"], reverse=True)[:RECENT_SHOWN]
        try:
            qty = float(it.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if n == 0:
            out.append(dict(blank))
            continue
        med = median(per_pr.values())
        top = max(month.values())
        thr = max(s["qtyflag_median_x"] * med, s["qtyflag_month_x"] * top)
        if n < s["qtyflag_min_samples"]:
            status = "few"
        else:
            status = "flag" if qty > thr else "ok"
        out.append({"status": status, "qty": qty, "median": round(med, 3),
                    "max_month": round(top, 3), "threshold": round(thr, 3),
                    "n": n, "recent": recent})
    return out


def for_pr(conn, pr, items):
    """{pr_items.id: result} for a request page, judged against the 12 months
    before the request was submitted."""
    res = assess(conn, pr.get("department"), items, exclude_pr_id=pr.get("id"),
                 before=pr.get("submitted_at") or pr.get("created_at") or None)
    return {it["id"]: r for it, r in zip(items, res)}

# -*- coding: utf-8 -*-
"""
TC Platform — savings tracker: "how much did the system save us?" (management only).

Nothing new is recorded. Every figure is worked out at report time from what
procurement ALREADY stores, for requests that were committed (approved and on
through PO / receipt / closed; cancelled and rejected ones never count), booked
in the month the request was approved. Amounts are ex-VAT EGP: each request's own
figures are converted with its own rate (services._fx_of, the egp_total() rule),
each quotation with its own (services._quote_fx_fields); a foreign figure with no
rate is left out, never added raw.

THE UNIT IS ONE REQUEST LINE, AND A LINE IS COUNTED ONCE. Methods are tried in
this order (PRECEDENCE) and the first that has evidence takes the line:

  1. competition — the line was awarded from a quotation (pr_items.quote_id, or
     the whole-quote choice pr_quotes.is_chosen) and at least one OTHER supplier
     priced the same line (pr_quote_lines). Saving = the others' average (or the
     highest, ?vs=max) unit price x qty, minus what the line finally costs.
     A total-only quotation (no per-line prices) is compared request-to-request
     with the other total-only quotations. A second quote from the SAME supplier
     is not competition, and a single-source request is skipped. Negative lines
     (a dearer supplier chosen for lead time or quality) offset positive ones;
     a request's competition result never goes below zero.
  2. agreement — the line was drawn against a framework agreement
     (agreement_line_id) and the same item was bought before WITHOUT one: the
     last such price (EGP per unit) x qty, minus what the line costs now.
  3-5. on every other line one baseline is taken — the HIGHER of the first price
     recorded for the line and its list price (qty x unit_price) — and the drop
     from it to the final cost is split, never added twice:
       discount    — list price minus final cost (the line's own discount and its
                     share of the request discount; pr_items.net_price / est_cost);
       market      — the background market check (pr_market_checks) found an
                     offer at least market_check_cheaper_pct cheaper BEFORE the
                     final pricing, and the price then fell: only the part of the
                     fall down to that offer is the market check's;
       negotiation — what is left of the fall from the first recorded price.
     The first recorded price is the line's earliest market-check reference
     (net, VAT taken out) or, failing that, the price in the earliest PO-revision
     snapshot (pr_po_revisions.snapshot_json).

WHAT THE APP DOES NOT KEEP (said on the page, never invented): a price history
for lines priced before the market check existed (2026-11-28) or on non-EGP
requests — those lines have no "first price", so negotiation and market show
nothing for them; market prices for agreement items (store offers are not a fair
baseline for a negotiated framework price, so agreements compare with the last
price paid only).
"""
import io
import json
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.db import get_db
from app.approvals import constants as C
from app.approvals import services as svc
from app.timefmt import local

METHODS = ("competition", "agreement", "discount", "market", "negotiation")
COMMITTED = svc._HISTORY_STATUSES
LIST_MAX = 300
_CHUNK = 500
TZ = ZoneInfo("Africa/Cairo")       # months and years follow the company's clock
STD_VAT = C.QUOTE_VAT_RATE * 100    # 14: the most VAT a market-check reference can carry
MAX_FALL = 2.0                      # a first price above 2x the final one is a slip, not a saving
ROUND_TOL = 0.01                    # market-check refs are rounded to the piastre


def _f(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def _chunks(ids):
    ids = sorted(set(i for i in ids if i is not None))
    for i in range(0, len(ids), _CHUNK):
        yield ids[i:i + _CHUNK]


def _rows(conn, sql, ids, extra=()):
    """sql has one %s for the IN list; run it per chunk, rows as dicts."""
    out = []
    for ch in _chunks(ids):
        out += [dict(r) for r in conn.execute(sql % ",".join("?" * len(ch)),
                                              tuple(ch) + tuple(extra)).fetchall()]
    return out


def _try_rows(conn, variants, ids):
    """The first SQL variant the database accepts (older databases lack columns)."""
    for sql in variants:
        try:
            return _rows(conn, sql, ids)
        except Exception:                                    # noqa: BLE001
            conn.rollback()
    return []


# --------------------------------------------------------------------------
# loading — a fixed number of round trips, whatever the number of requests
# --------------------------------------------------------------------------
_PR_SQL = ("SELECT id, pr_no, title, department, currency, fx_rate, total, tax_rate, "
           "approved_at, priced_at, priced_by, single_source_reason, vendor "
           "FROM pr_requests WHERE COALESCE(is_active,1)=1 AND approved_at IS NOT NULL "
           "AND approved_at >= ? AND approved_at < ? AND status IN (%s)")


def _load(conn, d_from, d_to):
    prs = [dict(r) for r in conn.execute(
        _PR_SQL % ",".join("?" * len(COMMITTED)), (d_from, d_to) + COMMITTED).fetchall()]
    ids = [p["id"] for p in prs]
    items = _rows(conn, "SELECT id, pr_id, seq, item, item_id, qty, unit_price, est_cost, "
                        "disc_amount, net_price, quote_id, agreement_line_id, vendor "
                        "FROM pr_items WHERE pr_id IN (%s)", ids)
    quotes = _try_rows(conn, [
        "SELECT id, pr_id, vendor, amount, currency, fx_rate, is_chosen "
        "FROM pr_quotes WHERE pr_id IN (%s)",
        "SELECT id, pr_id, vendor, amount, currency, is_chosen FROM pr_quotes WHERE pr_id IN (%s)"],
        ids)
    qlines = _try_rows(conn, ["SELECT quote_id, pr_item_id, unit_price, qty, line_total "
                              "FROM pr_quote_lines WHERE quote_id IN (%s)"],
                       [q["id"] for q in quotes])
    checks = _try_rows(conn, ["SELECT id, pr_id, line_id, ref_unit_price, currency, status, "
                              "best_price, diff_pct, created_at, done_at FROM pr_market_checks "
                              "WHERE pr_id IN (%s) ORDER BY id"], ids)
    revs = _try_rows(conn, ["SELECT id, pr_id, snapshot_json, status FROM pr_po_revisions "
                            "WHERE pr_id IN (%s) ORDER BY id"], ids)
    return prs, items, quotes, qlines, checks, revs


def _previous_prices(conn, items):
    """{line key: [(date, EGP per unit), ...] oldest first} for the parts drawn
    against an agreement, from committed lines that were NOT drawn against one."""
    keys = {svc._line_key(it) for it in items if it.get("agreement_line_id")}
    keys.discard(None)
    if not keys:
        return {}
    ids = [v for k, v in keys if k == "id"]
    codes = [v for k, v in keys if k == "code"]
    where, args = [], []
    if ids:
        where.append("i.item_id IN (%s)" % ",".join("?" * len(ids)))
        args += ids
    if codes:
        where.append("LOWER(COALESCE(i.item,'')) IN (%s)" % ",".join("?" * len(codes)))
        args += codes
    sql = ("SELECT i.item_id, i.item, i.qty, i.unit_price, i.est_cost, i.disc_amount, "
           "i.net_price, r.currency, r.fx_rate, r.approved_at AS d "
           "FROM pr_items i JOIN pr_requests r ON r.id = i.pr_id "
           "WHERE COALESCE(r.is_active,1)=1 AND r.approved_at IS NOT NULL "
           "AND i.agreement_line_id IS NULL AND (" + " OR ".join(where) + ") "
           "AND r.status IN (%s) ORDER BY r.approved_at" % ",".join("?" * len(COMMITTED)))
    out = {}
    for r in conn.execute(sql, tuple(args) + COMMITTED).fetchall():
        r = dict(r)
        qty = _f(r["qty"])
        unit = _unit_net(r)
        if qty <= 0 or unit <= 0:
            continue
        out.setdefault(svc._line_key(r), []).append((r["d"] or "", unit * svc._fx_of(r)))
    return out


# --------------------------------------------------------------------------
# the arithmetic
# --------------------------------------------------------------------------
def _final(it):
    """What the line finally costs, ex-VAT, in the request's currency."""
    if it.get("net_price") is not None:
        return _f(it["net_price"]) * _f(it["qty"])
    return _f(svc._amount(it))


def _unit_net(it):
    qty = _f(it.get("qty"))
    return _final(it) / qty if qty > 0 else 0.0


def _quote_rate(q):
    """EGP per unit of the quotation's currency, or None when it is unknown."""
    return svc._quote_fx_fields(dict(q))["egp_rate"]


def _ref(values, vs):
    return (max(values) if vs == "max" else sum(values) / len(values)) if values else None


def _per_vendor(pairs):
    """[(vendor, EGP)] -> one figure per supplier, its lowest: a replaced or
    revised quote never weighs in twice, nor becomes the 'highest' on its own."""
    best = {}
    for v, x in pairs:
        k = C.vendor_key(v)
        best[k] = min(x, best.get(k, x))
    return list(best.values())


def _vat_out(price, vat):
    return _f(price) / (1 + vat / 100.0)


def _first_unit(it, mc_rows, rev_items, cur, vat):
    """(earliest recorded unit price of the line, net ex-VAT, request currency;
    'mc' | 'rev'), or (None, None)."""
    for c in mc_rows:                                    # ordered by id: the first
        if (c.get("currency") or "EGP").upper() == cur and _f(c.get("ref_unit_price")) > 0:
            # the ref carries the VAT of the day it was queued; take out at least the
            # standard rate so a request made VAT-free later never looks cheaper
            return _vat_out(c["ref_unit_price"], max(vat, STD_VAT)), "mc"
    for snap in rev_items:
        for s in snap:
            if s.get("id") == it["id"] and _f(s.get("unit_price")) > 0:
                return _f(s["unit_price"]), "rev"
    return None, None


def _market_alert(mc_rows, cur, thr, priced_at):
    """The first finished check that found an offer >= thr % cheaper, done
    before the request's final pricing; None otherwise."""
    for c in mc_rows:
        if (c.get("status") == "done" and _f(c.get("best_price")) > 0
                and c.get("diff_pct") is not None and _f(c["diff_pct"]) <= -thr
                and (c.get("currency") or "EGP").upper() == cur
                and c.get("done_at") and priced_at and str(c["done_at"]) <= str(priced_at)):
            return c
    return None


def compute(conn, d_from, d_to, vs="avg"):
    """One dict per committed request approved in [d_from, d_to) with a saving:
    {pr fields..., month, saving: {method: EGP}, total, evidence: {...}}.
    Also returns the source counts the page uses to say which methods have data."""
    prs, items, quotes, qlines, checks, revs = _load(conn, d_from, d_to)
    thr = _f(svc.num_setting(conn, "market_check_cheaper_pct"))
    prev = _previous_prices(conn, items)

    by_pr_items, by_pr_quotes, lines_of, mc_of, revs_of = {}, {}, {}, {}, {}
    for it in items:
        by_pr_items.setdefault(it["pr_id"], []).append(it)
    for q in quotes:
        q["rate"] = _quote_rate(q)
        by_pr_quotes.setdefault(q["pr_id"], []).append(q)
    for ln in qlines:
        lines_of.setdefault(ln["quote_id"], {})[ln["pr_item_id"]] = ln
    for c in checks:
        mc_of.setdefault(c["line_id"], []).append(c)
    for rv in revs:
        if (rv.get("status") or "applied") != "applied":
            continue
        try:
            snap = json.loads(rv["snapshot_json"] or "{}").get("items") or []
        except (TypeError, ValueError):
            snap = []
        revs_of.setdefault(rv["pr_id"], []).append(snap)

    src = {m: 0 for m in METHODS}
    src["quotes"] = sum(1 for qs in by_pr_quotes.values() if len(qs) > 1)
    src["agreement_lines"] = sum(1 for it in items if it.get("agreement_line_id"))
    src["market_checks"] = len(checks)
    src["revisions"] = len(revs)
    src["no_fx"] = 0
    src["capped"] = 0
    out = []
    for pr in prs:
        cur = (C.currency_code(pr.get("currency") or "EGP") or "EGP")
        if cur != "EGP" and svc._valid_fx(pr.get("fx_rate")) is None:
            src["no_fx"] += 1                  # unknown EGP value: never counted 1:1
            continue
        fx = svc._fx_of(pr)
        vat = max(_f(pr.get("tax_rate")), 0.0)
        its = sorted(by_pr_items.get(pr["id"], []), key=lambda i: (i.get("seq") or 0, i["id"]))
        qs = by_pr_quotes.get(pr["id"], [])
        qby = {q["id"]: q for q in qs}
        single = bool((pr.get("single_source_reason") or "").strip())
        chosen = next((q for q in qs if q.get("is_chosen")), None)
        s = {m: 0.0 for m in METHODS}
        ev = {"quotes": 0}
        taken = set()

        def factor(q):
            # the quote-level discount, spread over its lines like the request's own
            tot = sum(_f(l.get("line_total")) for l in lines_of.get(q["id"], {}).values())
            amt = _f(q.get("amount"))
            return min(1.0, amt / tot) if tot > 0 and amt > 0 else 1.0

        # 1a. competition, request to request (total-only quotations)
        if (not single and chosen and chosen["rate"] and _f(chosen.get("amount")) > 0
                and not lines_of.get(chosen["id"])):
            others = _per_vendor([(q.get("vendor"), _f(q["amount"]) * q["rate"]) for q in qs
                                  if q["id"] != chosen["id"] and q["rate"] and _f(q.get("amount")) > 0
                                  and not lines_of.get(q["id"])
                                  and C.vendor_key(q.get("vendor")) != C.vendor_key(chosen.get("vendor"))])
            if others:
                s["competition"] = _ref(others, vs) - _f(chosen["amount"]) * chosen["rate"]
                ev["quotes"] = len(others) + 1
                taken = {it["id"] for it in its}

        # 1b. competition, line by line
        for it in its:
            if it["id"] in taken or single:
                continue
            qid = it.get("quote_id")
            if qid is None and chosen:
                ln = lines_of.get(chosen["id"], {}).get(it["id"])
                if (ln and abs(_f(ln.get("unit_price")) - _f(it.get("unit_price"))) < 1e-4
                        and C.vendor_key(it.get("vendor") or pr.get("vendor"))
                        == C.vendor_key(chosen.get("vendor"))):
                    qid = chosen["id"]
            won = qby.get(qid)
            if not won or it["id"] not in lines_of.get(won["id"], {}):
                continue
            qty = _f(it.get("qty"))
            others = []
            for q in qs:
                ln = lines_of.get(q["id"], {}).get(it["id"])
                if (q["id"] == won["id"] or not ln or not q["rate"] or _f(ln.get("unit_price")) <= 0
                        or C.vendor_key(q.get("vendor")) == C.vendor_key(won.get("vendor"))):
                    continue
                lq = _f(ln.get("qty"))
                unit = (_f(ln["line_total"]) / lq) if (ln.get("line_total") is not None and lq > 0) \
                    else _f(ln["unit_price"])
                others.append((q.get("vendor"), unit * factor(q) * q["rate"]))
            others = _per_vendor(others)
            if not others or qty <= 0:
                continue
            s["competition"] += _ref(others, vs) * qty - _final(it) * fx
            ev["quotes"] = max(ev["quotes"], len(others) + 1)
            taken.add(it["id"])
        s["competition"] = max(0.0, s["competition"])

        for it in its:
            if it["id"] in taken:
                continue
            qty, final = _f(it.get("qty")), _final(it)
            if qty <= 0:
                continue
            # 2. agreement vs the last price paid without one
            if it.get("agreement_line_id"):
                hist = [u for d, u in prev.get(svc._line_key(it), [])
                        if d and str(d) < str(pr["approved_at"])]
                if hist:
                    s["agreement"] += max(0.0, hist[-1] * qty - final * fx)
                    continue
            # 3-5. one baseline, the fall from it split discount -> market -> negotiation
            mc = mc_of.get(it["id"], [])
            first, how = _first_unit(it, mc, revs_of.get(pr["id"], []), cur, vat)
            gross = qty * _f(it.get("unit_price"))
            if first and abs(first - final / qty) < ROUND_TOL:
                first = final / qty                # piastre rounding of the ref, not a saving
            if first and first * qty > MAX_FALL * final:
                first, how = None, None            # a typo or unit correction, not a negotiation
                src["capped"] += 1
            first_t = first * qty if first else 0.0
            total = max(0.0, max(first_t, gross) - final)
            if total <= 0:
                continue
            disc = min(total, max(0.0, gross - final))
            rem = total - disc
            market = 0.0
            if rem > 0 and how == "mc":
                alert = _market_alert(mc, cur, thr, pr.get("priced_at"))
                if alert:
                    floor = max(final, _vat_out(alert["best_price"], vat) * qty)
                    market = min(rem, max(0.0, first_t - floor))
            s["discount"] += disc * fx
            s["market"] += market * fx
            s["negotiation"] += (rem - market) * fx

        s = {m: round(v, 2) for m, v in s.items()}
        total = round(sum(s.values()), 2)
        for m in METHODS:
            src[m] += 1 if s[m] > 0 else 0
        if total <= 0:
            continue
        out.append(dict(pr, month=_month_of(pr["approved_at"]), saving=s, total=total,
                        quotes=ev["quotes"],
                        value_egp=round(svc.egp_total(pr), 2)))
    return out, src


# --------------------------------------------------------------------------
# the page
# --------------------------------------------------------------------------
def _utc(y, m):
    """Midnight on the 1st of a Cairo month, as the stored UTC timestamp text."""
    return datetime(y, m, 1, tzinfo=TZ).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _month_of(ts):
    """The Cairo month (YYYY-MM) of a stored UTC timestamp."""
    try:
        d = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)[:7]
    return d.replace(tzinfo=timezone.utc).astimezone(TZ).strftime("%Y-%m")


def _local_now(now=None):
    now = now or datetime.now(timezone.utc)
    return (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(TZ)


def _year_bounds(year):
    return _utc(year, 1), _utc(year + 1, 1)


def month_total(now=None, vs="avg"):
    """EGP saved in the Cairo calendar month of `now` so far — the digest line."""
    now = _local_now(now)
    start = _utc(now.year, now.month)
    end = _utc(*((now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)))
    conn = get_db()
    try:
        rows, _src = compute(conn, start, end, vs)
    finally:
        conn.close()
    return round(sum(r["total"] for r in rows), 2)


def _names(conn, usernames):
    names = {}
    for ch in _chunks(list(usernames)):
        for r in conn.execute("SELECT username, full_name FROM users WHERE username IN (%s)"
                              % ",".join("?" * len(ch)), tuple(ch)).fetchall():
            names[r["username"]] = r["full_name"] or r["username"]
    return names


def report(args=None):
    """Everything the page and the workbook need. `args` is request.args-like."""
    args = args or {}
    now = _local_now()
    try:
        year = int(args.get("year") or now.year)
    except (TypeError, ValueError):
        year = now.year
    year = min(max(year, 2000), now.year)
    vs = "max" if args.get("vs") == "max" else "avg"
    f_month = (args.get("month") or "").strip()
    f_month = f_month if (len(f_month) == 7 and f_month[:4] == str(year)) else ""
    f_method = args.get("method") if args.get("method") in METHODS else ""
    f_dept = (args.get("dept") or "").strip()
    f_buyer = (args.get("buyer") or "").strip()

    conn = get_db()
    try:
        rows, src = compute(conn, *_year_bounds(year), vs=vs)
        names = _names(conn, {r["priced_by"] for r in rows if r.get("priced_by")})
        mc_on = svc.bool_setting(conn, "market_check_enabled")
        first = conn.execute("SELECT MIN(approved_at) AS m FROM pr_requests "
                             "WHERE approved_at IS NOT NULL").fetchone()
    finally:
        conn.close()
    for r in rows:
        r["buyer_name"] = names.get(r.get("priced_by"), r.get("priced_by") or "")
        r["dept"] = r.get("department") or ""

    months = []
    for m in range(1, 13):
        key = "%04d-%02d" % (year, m)
        mine = [r for r in rows if r["month"] == key]
        months.append({"key": key, "n": len(mine),
                       "total": round(sum(r["total"] for r in mine), 2),
                       "by": {k: round(sum(r["saving"][k] for r in mine), 2) for k in METHODS}})

    def group(key):
        acc = {}
        for r in rows:
            a = acc.setdefault(r[key] or "", {"key": r[key] or "", "total": 0.0, "n": 0})
            a["total"] += r["total"]
            a["n"] += 1
        return sorted(({**a, "total": round(a["total"], 2)} for a in acc.values()),
                      key=lambda a: -a["total"])

    by_buyer = []
    for a in group("priced_by"):
        a["name"] = names.get(a["key"], a["key"])
        by_buyer.append(a)
    ytd = round(sum(r["total"] for r in rows), 2)
    by_method = [{"key": k, "total": round(sum(r["saving"][k] for r in rows), 2),
                  "n": sum(1 for r in rows if r["saving"][k] > 0)} for k in METHODS]
    for m in by_method:
        m["share"] = round(100.0 * m["total"] / ytd) if ytd else 0

    listing = rows
    if f_month:
        listing = [r for r in listing if r["month"] == f_month]
    if f_method:
        listing = [r for r in listing if r["saving"][f_method] > 0]
    if f_dept:
        listing = [r for r in listing if r["dept"] == f_dept]
    if f_buyer:
        listing = [r for r in listing if (r.get("priced_by") or "") == f_buyer]
    key = (lambda r: r["saving"][f_method]) if f_method else (lambda r: r["total"])
    listing = sorted(listing, key=lambda r: (-key(r), r["pr_no"] or ""))
    filtered = bool(f_month or f_method or f_dept or f_buyer or args.get("all"))

    this_month = now.strftime("%Y-%m")
    first_year = int(str(first["m"])[:4]) if first and first["m"] else now.year
    return {
        "year": year, "years": list(range(now.year, min(first_year, now.year) - 1, -1)),
        "vs": vs, "month": f_month, "method": f_method, "dept": f_dept, "buyer": f_buyer,
        "buyer_name": names.get(f_buyer, f_buyer), "filtered": filtered,
        "is_current": year == now.year, "this_month": this_month,
        "kpi_month": next((m["total"] for m in months if m["key"] == this_month), 0.0),
        "ytd": ytd, "n": len(rows),
        "months": months, "max_month": max([m["total"] for m in months] + [0]),
        "by_method": by_method, "by_dept": group("dept"), "by_buyer": by_buyer,
        "rows": listing, "shown": listing[:LIST_MAX] if filtered else listing[:10],
        "src": src, "market_on": mc_on, "methods": METHODS,
        "xlsx_args": {k: x for k, x in (("year", year), ("vs", vs), ("month", f_month),
                                        ("method", f_method), ("dept", f_dept), ("buyer", f_buyer),
                                        ("all", 1 if args.get("all") else "")) if x},
    }


# --------------------------------------------------------------------------
# the workbook
# --------------------------------------------------------------------------
METHOD_LABEL = {"competition": "Competition (quotes)", "agreement": "Framework agreement",
                "discount": "Discounts", "market": "Market check", "negotiation": "Negotiation"}
HOW = [
    ("Unit", "One request line, counted once, in ex-VAT EGP, booked in the month the "
             "request was approved. Cancelled and rejected requests never count."),
    ("Order", "Competition, then agreement, then discount, market check and negotiation. "
              "The first method with evidence takes the line."),
    ("Competition (quotes)", "Other suppliers' prices for the same line (average, or highest) "
                             "minus what the line costs. Same-supplier re-quotes and "
                             "single-source requests are not competition."),
    ("Framework agreement", "The last price paid for the same item without an agreement, "
                            "minus the agreement price."),
    ("Discounts", "List price minus the final cost of the line."),
    ("Market check", "Only when the background check found an offer cheaper by the set "
                     "percentage before the final price, and only the fall down to that offer."),
    ("Negotiation", "The rest of the fall from the first price recorded for the line "
                    "(market-check reference or PO-revision snapshot)."),
    ("Safeguards", "A first price more than twice the final price is treated as a typing or "
                   "unit correction and not counted. Differences under 0.01 per unit are "
                   "rounding. Foreign-currency requests without an exchange rate are left out."),
    ("Months", "Months and years follow Cairo time."),
    ("Not available", "Lines priced before 2026-11-28 and non-EGP lines have no first-price "
                      "history, so negotiation and market check show nothing for them."),
]


def xlsx(v):
    """The year's savings as a real workbook: months, requests, how we count."""
    import openpyxl
    from openpyxl.styles import Font
    from app.services import reports
    cell = reports._cell                     # requester-typed text: no formulas
    money = "#,##0.00"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "By month"
    ws.append(["Month"] + [METHOD_LABEL[m] for m in METHODS] + ["Total (EGP)", "Requests"])
    for m in v["months"]:
        ws.append([m["key"]] + [m["by"][k] for k in METHODS] + [m["total"], m["n"]])
    ws.append(["Total"] + [b["total"] for b in v["by_method"]] + [v["ytd"], v["n"]])
    ws2 = wb.create_sheet("Requests")
    ws2.append(["PR number", "Title", "Approved", "Department", "Buyer", "Value (EGP)"]
               + [METHOD_LABEL[m] for m in METHODS] + ["Saved (EGP)", "Quotes compared"])
    for r in v["rows"]:
        ws2.append([cell(r["pr_no"] or ""), cell(r["title"] or ""), local(r["approved_at"], 10, clt=False),
                    cell(r["dept"]), cell(r["buyer_name"] or ""), r["value_egp"]]
                   + [r["saving"][m] for m in METHODS] + [r["total"], r["quotes"] or None])
    ws3 = wb.create_sheet("How we count")
    ws3.append(["Competition baseline", "highest other quote" if v["vs"] == "max"
                else "average of the other quotes"])
    for k, t in HOW:
        ws3.append([k, t])
    for sh in (ws, ws2, ws3):
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.freeze_panes = "A2"
    for col in "BCDEFGH":
        for c in ws[col][1:]:
            c.number_format = money
    for col in "FGHIJKL":
        for c in ws2[col][1:]:
            c.number_format = money
    for sh, widths in ((ws, [10] + [20] * 7), (ws2, [14, 40, 12, 18, 20] + [16] * 8),
                       (ws3, [24, 100])):
        for i, w in enumerate(widths):
            sh.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

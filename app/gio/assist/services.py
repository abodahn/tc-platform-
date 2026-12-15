# -*- coding: utf-8 -*-
"""
Garments IO · assist lane — "ask the floor" and the daily insights.

Three layers, all read-only:
  1. data functions (line_status, bottlenecks, quality, machines_down,
     operator_summary, order_progress, downtime) — plain reads of the canonical
     tables / the owning modules' services, with a guarded try for the tables a
     parallel lane owns (gio_qc_pieces, gio_pack_cartons);
  2. tool_* adapters in garamento_tools' return shape ({cols, rows, total, how,
     links} + say/source/asof) — garamento_tools.CATALOGUE points at them, so the
     AI and the offline matcher run the SAME scoped, validated tool via gt.run();
  3. ask() (AI when OpenRouter is configured, else the offline intent matcher)
     and insights() (rule-based cards, no AI) + sweep() (top 3 to the bell, daily).

Nothing here shows a price, a cost or a salary.
"""
import json
import math
import re
from datetime import date, datetime, timedelta, timezone

from app.gio import core
from app.gio.constants import OUTPUT_RESULTS, PROCESSED_RESULTS

LANGS = ("en", "ar", "tr")
MAX_Q = 300                 # characters of a question
LINE_DAYS = 7               # comparison window for the insights


# ------------------------------------------------------------------ helpers
def tr(key, lang="en", **kw):
    """Lane string in a language, {placeholders} filled; the key itself if unknown."""
    from app.gio.assist.i18n import I18N
    v = I18N.get(key)
    if not v:
        return key
    s = v[LANGS.index(lang)] if lang in LANGS else v[0]
    if not kw:
        return s
    try:
        return s.format(**kw)
    except (KeyError, IndexError, ValueError):
        return s


def _fi(v):
    try:
        return "{:,}".format(int(round(float(v or 0))))
    except (TypeError, ValueError):
        return "0"


def _fp(v):
    return "—" if v is None else "%.1f%%" % float(v)


def _f(v):
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) else 0.0


def _d(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def asof():
    return core.local_now().strftime("%Y-%m-%d %H:%M") + " CLT"


def _url(endpoint, **kw):
    try:
        from flask import url_for
        return url_for(endpoint, **kw)
    except Exception:                                        # noqa: BLE001
        return ""


def _link(user, key, endpoint, perm, **kw):
    """A link the reader can open: the owning module's page when they may see it,
    else the hub (a 403 is not an answer)."""
    from app.security import user_has_permission
    if perm and not (user and user_has_permission(user, perm)):
        endpoint, kw = "gio.index", {}
    return {"key": key, "url": _url(endpoint, **kw)}


def _safe(conn, sql, args=()):
    """Rows as dicts, [] when the table is missing (rollback: PG aborts the txn)."""
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:                                        # noqa: BLE001
        conn.rollback()
        return []


def _norm(s):
    from app.services.garamento_tools import _norm_q
    return _norm_q(s)


def _key(s):
    return re.sub(r"[^0-9a-z؀-ۿ]+", "", _norm(s))


# ------------------------------------------------------------------- lines
_AR_ORD = {"الاول": 1, "التاني": 2, "الثاني": 2, "التالت": 3, "الثالث": 3, "الرابع": 4,
           "الخامس": 5, "السادس": 6, "السابع": 7, "التامن": 8, "الثامن": 8, "التاسع": 9, "العاشر": 10}


def resolve_line(conn, raw):
    """'3', 'Line 3', 'خط 3', 'الخط التالت', 'Sewing Line 1' -> (line, None) or
    (None, {"not_found"|"ambiguous", "known"})."""
    ls = core.lines(conn)
    v = _norm(core.clean(raw, 60))
    if not v:
        return None, {"not_found": "", "known": [l["name"] for l in ls][:25]}
    for w, n in _AR_ORD.items():
        v = re.sub(r"(?<!\w)%s(?!\w)" % w, str(n), v)
    exact = [l for l in ls if _key(l["name"]) == _key(v)]
    if exact:
        return exact[0], None
    nums = re.findall(r"\d+", v)
    if nums:
        n = str(int(nums[-1]))
        hits = [l for l in ls if n in [str(int(x)) for x in re.findall(r"\d+", l["name"] or "")]]
        sew = [l for l in hits if "sew" in (l["name"] or "").lower()]
        if len(hits) == 1 or len(sew) == 1:
            return (hits if len(hits) == 1 else sew)[0], None
        if hits:
            return None, {"ambiguous": [l["name"] for l in hits][:10]}
    else:
        near = [l for l in ls if _key(v) and _key(v) in _key(l["name"])]
        if len(near) == 1:
            return near[0], None
        if near:
            return None, {"ambiguous": [l["name"] for l in near][:10]}
    return None, {"not_found": core.clean(raw, 60), "known": [l["name"] for l in ls][:25]}


# ================================================================ 1. data
def running_orders(conn, line_ids, wd, last_scan=None):
    """core.running_order for many lines in 3 queries, not 3 per line (a far DB
    makes a per-line loop seconds long). Same rule, same order: today's last scan,
    else the line's last MES hour with an order, else the latest planning allocation.
    last_scan: {line_id: order_id} of today's last scan when the caller already read it."""
    ids = sorted({i for i in line_ids if i})
    out = {}
    if not ids:
        return out

    def ph(xs):
        return ",".join("?" * len(xs))
    if last_scan is not None:
        out.update({i: last_scan[i] for i in ids if last_scan.get(i)})
    for r in ([] if last_scan is not None else _safe(conn, "SELECT line_id, order_id FROM gio_scans WHERE id IN (SELECT MAX(id) FROM gio_scans "
                         "WHERE work_date=? AND order_id IS NOT NULL AND voided=0 AND line_id IN (%s) "
                         "GROUP BY line_id)" % ph(ids), [wd] + ids)):
        out[r["line_id"]] = r["order_id"]
    rest = [i for i in ids if not out.get(i)]
    if rest:
        last = {}
        for r in _safe(conn, "SELECT h.line_id, h.order_id, h.work_date, h.hour_slot FROM mes_hourly h "
                             "WHERE h.order_id IS NOT NULL AND h.line_id IN (%s) AND h.work_date=(SELECT "
                             "MAX(h2.work_date) FROM mes_hourly h2 WHERE h2.line_id=h.line_id AND "
                             "h2.order_id IS NOT NULL)" % ph(rest), rest):
            k = (str(r["work_date"])[:10], r["hour_slot"] or "")
            if r["line_id"] not in last or k > last[r["line_id"]][0]:
                last[r["line_id"]] = (k, r["order_id"])
        out.update({lid: v[1] for lid, v in last.items()})
    rest = [i for i in ids if not out.get(i)]
    if rest:
        last = {}
        for r in _safe(conn, "SELECT l.line_id, a.order_id, a.start_date FROM pln_allocations a JOIN pln_lines l "
                             "ON l.id = a.pline_id WHERE l.line_id IN (%s) AND a.status <> 'cancelled' "
                             "AND a.start_date <= ? AND a.order_id IS NOT NULL" % ph(rest), rest + [wd]):
            k = str(r["start_date"])[:10]
            if r["line_id"] not in last or k > last[r["line_id"]][0]:
                last[r["line_id"]] = (k, r["order_id"])
        out.update({lid: v[1] for lid, v in last.items()})
    return out


def _order_nos(conn, ids):
    ids = sorted({i for i in ids if i})
    if not ids:
        return {}
    return {r["id"]: r["order_no"] for r in _safe(
        conn, "SELECT id, order_no FROM ord_orders WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)}


def line_status(conn, line_id=None):
    """Output vs target, efficiency and running order per line for the production
    day (today, else the last day with output — the MES board's own rule)."""
    from app.mes import services as mes
    wd = mes.resolve_date(None)
    rows, _dt = mes._rollup(conn, wd, core.as_id(line_id))
    ro = running_orders(conn, [r["line_id"] for r in rows], wd)
    nos = _order_nos(conn, ro.values())
    for r in rows:
        oid = ro.get(r["line_id"])
        r["order_id"], r["order_no"] = oid, nos.get(oid)
    return {"work_date": wd, "today": wd == core.work_date(), "lines": rows,
            "t": mes._totals(rows) if rows else None}


def bottlenecks(conn, wd=None):
    """Per line, the operation /gio/balance/live names (same rule): core.op_wip +
    core.wip_before = pieces waiting in front of each op; the biggest pile at or over
    bottleneck_wip_pcs is the bottleneck, else (scans today) the slowest op in the last
    hour. A line with no scans today falls back to its bulletin's static bottleneck."""
    from app.planning.services import balance_metrics
    wd = wd or core.work_date()
    thr = core.setting(conn, "bottleneck_wip_pcs") or 0
    out = []
    ls = core.lines(conn)
    since = (datetime.now(timezone.utc) - timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M:%S")
    good = ",".join("'%s'" % x for x in OUTPUT_RESULTS)
    agg, last = {}, {}
    for r in _safe(conn, "SELECT line_id, order_id, op_id, SUM(CASE WHEN result IN (%s) THEN qty ELSE 0 END) AS done, "
                         "SUM(CASE WHEN result IN (%s) AND ts>=? THEN qty ELSE 0 END) AS hr, "
                         "SUM(CASE WHEN result IN (%s) THEN 1 ELSE 0 END) AS n, MAX(id) AS last_id FROM gio_scans "
                         "WHERE work_date=? AND voided=0 AND order_id IS NOT NULL GROUP BY line_id, order_id, op_id"
                         % (good, good, good), (since, wd)):
        agg[(r["line_id"], r["order_id"], r["op_id"])] = r
        if r["last_id"] > last.get(r["line_id"], (0, None))[0]:
            last[r["line_id"]] = (r["last_id"], r["order_id"])
    ro = running_orders(conn, [ln["id"] for ln in ls], wd, last_scan={k: v[1] for k, v in last.items()})
    oids = sorted({o for o in ro.values() if o})
    bull = {}
    if oids:     # every bulletin in one read, in core.bulletin's order
        for r in _safe(conn, "SELECT id, order_id, seq, name, smv, operators FROM pln_ops WHERE order_id IN (%s) "
                             "ORDER BY order_id, seq, id" % ",".join("?" * len(oids)), oids):
            bull.setdefault(r["order_id"], []).append(r)
    cum = core.op_wip(conn, [(lid, o) for lid, o in ro.items() if o], wd)   # one WIP rule (core)
    for ln in ls:
        oid = ro.get(ln["id"])
        ops = bull.get(oid) or []
        if not ops:
            continue
        today = {o["id"]: agg.get((ln["id"], oid, o["id"])) for o in ops}
        n = sum(int(_f(r["n"])) for r in today.values() if r)
        wip = core.wip_before(ops, {o["id"]: cum[(ln["id"], oid, o["id"])] for o in ops
                                    if (ln["id"], oid, o["id"]) in cum})

        def row(o, kind):
            t = today.get(o["id"])
            return {"op": o["name"], "seq": o["seq"], "done": int(_f(t["done"])) if t else 0,
                    "wip": wip.get(o["id"]) or 0, "rate_hr": int(_f(t["hr"])) if t else 0, "kind": kind,
                    "line_id": ln["id"], "line": ln["name"], "order_id": oid, "basis": "scan"}
        tail = [o for o in ops[1:] if wip.get(o["id"])]
        worst = max(tail, key=lambda o: (wip[o["id"]], -(o["seq"] or 0))) if tail else None
        if worst and wip[worst["id"]] >= thr:
            out.append(dict(row(worst, "wip"), alert=True))
        elif n:      # the slowest rate needs today's scans (balance live's rule)
            rate = {o["id"]: int(_f(today[o["id"]]["hr"])) if today.get(o["id"]) else 0 for o in ops}
            slow = min([ops[0]] + tail, key=lambda o: (rate[o["id"]], o["seq"] or 0))
            out.append(dict(row(slow, "rate"), alert=False))
        else:
            bm = balance_metrics(ops)
            if bm["bottleneck_op"]:
                out.append({"line_id": ln["id"], "line": ln["name"], "order_id": oid, "op": bm["bottleneck_op"],
                            "seq": None, "done": None, "wip": None, "basis": "plan",
                            "pitch": round(bm["bottleneck_time"], 2), "out_hr": bm["output_per_hour"],
                            "alert": False})
    out.sort(key=lambda r: (not r["alert"], r["basis"] != "scan", -(r.get("wip") or 0), -(r.get("pitch") or 0)))
    return {"work_date": wd, "rows": out, "threshold": thr}


def _qc_pieces(conn, d0, d1):
    """The quality lane's piece tally (app/gio/quality/schema.py) between two days.
    One entry per (piece, defect code): {line_id, work_date, employee_id, qty, defects,
    bad, code}; a passed piece is one entry with defects 0 and code "". None when the
    table is absent (callers fall back to qc_*); [] when it exists but is empty."""
    try:
        rows = conn.execute(
            "SELECT p.id, p.line_id, p.work_date, p.employee_id, p.result, d.code "
            "FROM gio_qc_pieces p LEFT JOIN gio_qc_piece_defects d ON d.piece_id = p.id "
            "WHERE p.work_date >= ? AND p.work_date <= ? AND COALESCE(p.voided, 0) = 0 "
            "ORDER BY p.id DESC LIMIT 50000", (d0, d1)).fetchall()
    except Exception:                                        # noqa: BLE001
        conn.rollback()
        return None
    out, seen = [], set()
    for r in rows:
        first = r["id"] not in seen          # a piece counts once in qty, each defect once
        seen.add(r["id"])
        bad = str(r["result"] or "") in ("defect", "reject")
        code = core.clean(r["code"] or "", 80)
        out.append({"line_id": r["line_id"], "work_date": str(r["work_date"])[:10],
                    "employee_id": r["employee_id"], "qty": 1 if first else 0,
                    "defects": 1 if code else 0, "bad": 1 if (bad and first) else 0, "code": code})
    return out


def _line_names(conn):
    return {l["id"]: l["name"] for l in core.lines(conn, active_only=False)}


def quality(conn, line_id=None, wd=None):
    """DHU / RFT / top defects for the day, per line where the data allows it.
    Piece tally (gio_qc_pieces) first; else the QC lots of the day (qc_inspections,
    factory-wide: lots carry no line) + MES rejects per line."""
    from app.quality import services as qs
    wd = wd or core.work_date()
    lid = core.as_id(line_id)
    names = _line_names(conn)
    pcs = _qc_pieces(conn, wd, wd)
    if pcs:
        sel = [p for p in pcs if not lid or p["line_id"] == lid]
        units, defects = sum(p["qty"] for p in sel), sum(p["defects"] for p in sel)
        bad = sum(p["bad"] for p in sel)
        m = qs.metrics(units, min(bad, units), defects)
        top = {}
        for p in sel:
            if p["code"] and p["defects"]:
                top[p["code"]] = top.get(p["code"], 0) + p["defects"]
        per = {}
        for p in pcs:
            a = per.setdefault(p["line_id"], {"checked": 0, "defects": 0})
            a["checked"] += p["qty"]
            a["defects"] += p["defects"]
        lines = [{"line_id": k, "line": names.get(k) or "—", "checked": v["checked"], "defects": v["defects"],
                  "rate": round(v["defects"] / v["checked"] * 100, 2) if v["checked"] else 0.0}
                 for k, v in per.items() if not lid or k == lid]
        return {"work_date": wd, "basis": "pieces", "units": units, "defects": defects,
                "dhu": m["dhu"] if units else None, "rft": m["rft"] if units else None, "top": sorted(top.items(), key=lambda kv: -kv[1])[:5],
                "lines": sorted(lines, key=lambda r: -r["defects"])}
    ins = _safe(conn, "SELECT id, units_inspected, defective_units FROM qc_inspections WHERE inspection_date=?",
                (wd,))
    dfs = _safe(conn, "SELECT d.defect_type, d.qty FROM qc_defects d JOIN qc_inspections i "
                      "ON i.id=d.inspection_id WHERE i.inspection_date=?", (wd,))
    units = sum(_f(r["units_inspected"]) for r in ins)
    m = qs.metrics(units, sum(_f(r["defective_units"]) for r in ins), sum(_f(r["qty"]) for r in dfs))
    top = [(p["defect_type"], p["qty"]) for p in qs.pareto(dfs)[:5]]
    q = "SELECT line_id, SUM(actual_qty) AS a, SUM(reject_qty) AS r FROM mes_hourly WHERE work_date=?"
    args = [wd]
    if lid:
        q += " AND line_id=?"
        args.append(lid)
    lines = [{"line_id": r["line_id"], "line": names.get(r["line_id"]) or "—", "checked": int(_f(r["a"])),
              "defects": int(_f(r["r"])), "rate": round(_f(r["r"]) / _f(r["a"]) * 100, 2) if _f(r["a"]) else 0.0}
             for r in _safe(conn, q + " GROUP BY line_id", args)]
    return {"work_date": wd, "basis": "lots", "units": int(units), "defects": int(m["defects"]),
            "dhu": m["dhu"] if units else None, "rft": m["rft"] if units else None, "lots": len(ins),
            "top": top, "lines": sorted(lines, key=lambda r: -r["defects"])}


def machines_down(conn):
    """Machines stopped / under maintenance now (CMMS), with how long the open
    ticket has been running."""
    from app.maintenance.mes_bridge import down_machines
    rows = down_machines(200)
    ids = [r["ticket_id"] for r in rows if r.get("ticket_id")]
    opened = {}
    if ids:
        opened = {r["id"]: r for r in _safe(
            conn, "SELECT id, created_at, priority FROM mnt_tickets WHERE id IN (%s)" % ",".join("?" * len(ids)),
            ids)}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for r in rows:
        t = opened.get(r.get("ticket_id")) or {}
        try:
            r["down_min"] = max(0, int((now - datetime.strptime(str(t["created_at"])[:19],
                                                                "%Y-%m-%d %H:%M:%S")).total_seconds() // 60))
        except (KeyError, TypeError, ValueError):
            r["down_min"] = None
        r["priority"] = t.get("priority")
    rows.sort(key=lambda r: -(r["down_min"] or 0))
    return rows


def _minutes_worked(conn, eid, wd):
    """The plan scorecard's minutes-worked rule (one rule for both screens): elapsed shift
    today, attendance hours or the full shift for a closed day."""
    from app.gio.plan.services import minutes_worked
    a = _safe(conn, "SELECT worked_hours FROM ppl_attendance WHERE employee_id=? AND work_date=?", (eid, wd))
    return minutes_worked(wd, a[0]["worked_hours"] if a else None)


def find_employee(conn, code):
    op = core.find_operator(conn, code)
    if op:
        return op
    c = core.norm_code(code)
    if not c:
        return None
    r = _safe(conn, "SELECT id, employee_code, employee_name FROM prob_employees WHERE UPPER(employee_code)=? "
                    "AND COALESCE(is_deleted,0)=0", (c,))
    return {"employee_id": r[0]["id"], "badge": None, "code": r[0]["employee_code"], "name": r[0]["employee_name"],
            "line_id": None, "station": None} if r else None


def operator_summary(conn, code, wd=None):
    """Pieces, earned minutes, efficiency and quality for one operator — never pay."""
    op = find_employee(conn, code)
    if not op:
        return None
    wd = wd or core.work_date()
    eid = op["employee_id"]
    scans = _safe(conn, "SELECT s.qty, s.result, p.smv, p.name FROM gio_scans s LEFT JOIN pln_ops p ON p.id=s.op_id "
                        "WHERE s.employee_id=? AND s.work_date=? AND COALESCE(s.voided,0)=0", (eid, wd))
    good = sum(int(_f(s["qty"])) for s in scans if (s["result"] or "good") in OUTPUT_RESULTS)
    rework = sum(int(_f(s["qty"])) for s in scans if s["result"] == "rework")
    reject = sum(int(_f(s["qty"])) for s in scans if s["result"] == "reject")
    earned = sum(_f(s["qty"]) * _f(s["smv"]) for s in scans if (s["result"] or "good") in OUTPUT_RESULTS)
    worked = round(_minutes_worked(conn, eid, wd))
    eff = round(earned / worked * 100, 1) if scans and worked >= 15 else None
    ops = sorted({s["name"] for s in scans if s["name"]})
    pr = _safe(conn, "SELECT SUM(earned_minutes) AS e, SUM(minutes_worked) AS w, SUM(pieces) AS p FROM ppl_piece_rate "
                     "WHERE employee_id=? AND work_date>=? AND work_date<=?",
               (eid, (date.fromisoformat(wd) - timedelta(days=29)).isoformat(), wd))
    pr = pr[0] if pr else {}
    eff30 = round(_f(pr.get("e")) / _f(pr.get("w")) * 100, 1) if _f(pr.get("w")) > 0 else None
    pcs_qc = _qc_pieces(conn, wd, wd) or []
    mine = [p for p in pcs_qc if p.get("employee_id") == eid]
    if mine:
        checked = sum(p["qty"] for p in mine)
        dhu = round(sum(p["defects"] for p in mine) / checked * 100, 2) if checked else None
        qbasis = "pieces"
    else:
        total = sum(int(_f(s["qty"])) for s in scans if (s["result"] or "good") in PROCESSED_RESULTS)
        dhu = round((rework + reject) / total * 100, 2) if total else None     # rework is not another piece
        qbasis = "scans"
    skills = _safe(conn, "SELECT operation, level, efficiency_pct FROM ppl_skills WHERE employee_id=? "
                         "ORDER BY efficiency_pct DESC, level DESC LIMIT 3", (eid,))
    line = core.line(conn, op.get("line_id")) if op.get("line_id") else None
    return {"employee_id": eid, "code": op["code"], "name": op["name"], "line": (line or {}).get("name"),
            "station": op.get("station"), "work_date": wd, "good": good, "rework": rework, "reject": reject,
            "earned_min": round(earned, 1), "worked_min": worked, "efficiency": eff, "eff_30d": eff30,
            "pieces_30d": int(_f(pr.get("p"))), "dhu": dhu, "quality_basis": qbasis, "operations": ops,
            "skills": skills}


def find_order(conn, raw, exact=False):
    """Order id by order no / PO; `exact=False` also takes the bare digits ("1001")."""
    c = core.norm_code(raw)
    if not c:
        return None
    rows = _safe(conn, "SELECT id, order_no, po_no FROM ord_orders WHERE UPPER(order_no)=? OR UPPER(COALESCE(po_no,''))=?",
                 (c, c))
    if rows:
        return rows[0]["id"]
    digits = re.sub(r"\D", "", c)
    if exact or not digits:
        return None
    rows = _safe(conn, "SELECT id, order_no FROM ord_orders WHERE order_no LIKE ? ORDER BY id DESC LIMIT 20",
                 ("%" + digits,))
    hits = [r for r in rows if re.sub(r"\D", "", r["order_no"] or "").lstrip("0") == digits.lstrip("0")]
    return hits[0]["id"] if len(hits) == 1 else None


def _packed_from_cartons(conn, oid):
    """Pieces packed per the packing lane (app/gio/pack/schema.py), None when the
    order has no carton plan there (or the tables are absent)."""
    rows = _safe(conn, "SELECT COUNT(DISTINCT c.id) AS n, SUM(i.qty_packed) AS q FROM gio_pack_cartons c "
                       "LEFT JOIN gio_pack_carton_items i ON i.carton_id = c.id "
                       "WHERE c.order_id=? AND c.status <> 'void'", (oid,))
    if not rows or not rows[0]["n"]:
        return None
    return int(_f(rows[0]["q"]))


def order_progress(conn, order_no):
    """Ordered / cut / sewn (good) / packed / shipped for one order."""
    from app.planning.services import _mes_rows, measured
    oid = find_order(conn, order_no)
    if not oid:
        return None
    o = _safe(conn, "SELECT id, order_no, buyer, style_ref, style_name, qty, ship_date, status FROM ord_orders "
                    "WHERE id=?", (oid,))[0]
    cut = None
    try:
        from app.cutroom import services as cr
        s = cr.order_summary(oid)
        cut = int(_f(s["pieces_cut"])) if s else None
    except Exception:                                        # noqa: BLE001
        conn.rollback()
    sewn = measured(_mes_rows(conn, order_id=oid))["good"]
    packed = shipped = None
    try:
        from app.shipping import services as shp
        rec = shp.reconciliation(oid)
        if rec:
            packed, shipped = int(_f(rec[0]["packed"])), int(_f(rec[0]["shipped"]))
    except Exception:                                        # noqa: BLE001
        conn.rollback()
    lane = _packed_from_cartons(conn, oid)
    if lane:
        packed = lane
    sd = _d(o["ship_date"])
    days = (sd - date.fromisoformat(core.work_date())).days if sd else None
    last = _safe(conn, "SELECT verdict, stage FROM qc_inspections WHERE order_id=? ORDER BY inspection_date DESC, id DESC "
                       "LIMIT 1", (oid,))
    return {"order_id": oid, "order_no": o["order_no"], "buyer": o["buyer"], "style": o["style_ref"] or o["style_name"],
            "qty": int(_f(o["qty"])), "ship_date": o["ship_date"], "days_left": days, "status": o["status"],
            "cut": cut, "sewn": sewn, "packed": packed, "shipped": shipped,
            "qc": last[0] if last else None}


def downtime(conn, days=7):
    """Downtime minutes by reason over the last N production days (MES)."""
    days = core.as_int(days, 1, 90, 7)
    wd = date.fromisoformat(core.work_date())
    d0 = (wd - timedelta(days=days - 1)).isoformat()
    rows = _safe(conn, "SELECT reason, SUM(minutes) AS m, COUNT(*) AS n FROM mes_downtime WHERE work_date>=? "
                       "AND work_date<=? GROUP BY reason", (d0, wd.isoformat()))
    total = sum(_f(r["m"]) for r in rows)
    out = sorted(({"reason": r["reason"] or "other", "minutes": round(_f(r["m"]), 1), "events": int(_f(r["n"])),
                   "share": round(_f(r["m"]) / total * 100, 1) if total else 0.0} for r in rows),
                 key=lambda r: -r["minutes"])
    return {"days": days, "from": d0, "to": wd.isoformat(), "rows": out, "total": round(total, 1)}


# ============================================== 2. garamento tool adapters
def _reason(code, lang):
    k = "gio.assist.reason." + (code or "other")
    v = tr(k, lang)
    return code if v == k else v


def _ctx_lang(ctx):
    return ctx.get("lang") if ctx.get("lang") in LANGS else "en"


def _with_conn(fn):
    from app.db import get_db
    conn = get_db()
    try:
        return fn(conn)
    finally:
        conn.close()


def tool_line_status(a, ctx):
    user = ctx.get("user")

    def go(conn):
        lid = None
        if a.get("line"):
            ln, err = resolve_line(conn, a["line"])
            if err:
                return {"refused": dict(err, filter="line")}
            lid = ln["id"]
            name = ln["name"]
        d = line_status(conn, lid)
        rows = [[l["line_name"], l["actual"], l["target"], l["achievement"], l["efficiency"], l["reject"],
                 l["order_no"] or "—"] for l in d["lines"]]
        if lid and not d["lines"]:
            say = ["gio.assist.say.no_output", {"line": name, "date": d["work_date"]}]
        elif len(d["lines"]) == 1:
            l = d["lines"][0]
            say = ["gio.assist.say.line" if l["order_no"] else "gio.assist.say.line_no_order",
                   {"line": l["line_name"], "actual": _fi(l["actual"]), "target": _fi(l["target"]),
                    "ach": _fp(l["achievement"]), "eff": _fp(l["efficiency"]), "order": l["order_no"] or "",
                    "date": d["work_date"]}]
        elif d["lines"]:
            t = d["t"]
            ranked = sorted((l for l in d["lines"] if l["target"]), key=lambda l: l["achievement"])
            best, worst = (ranked[-1], ranked[0]) if ranked else (d["lines"][0], d["lines"][-1])
            say = ["gio.assist.say.lines", {"actual": _fi(t["actual"]), "target": _fi(t["target"]),
                                            "ach": _fp(t["achievement"]), "eff": _fp(t["efficiency"]),
                                            "best": best["line_name"], "bach": _fp(best["achievement"]),
                                            "worst": worst["line_name"], "wach": _fp(worst["achievement"]),
                                            "date": d["work_date"]}]
        else:
            say = ["gio.assist.say.no_output_all", {"date": d["work_date"]}]
        link = (_link(user, "gio.assist.link.line", "mes.line", "mes_view", line_id=lid, date=d["work_date"])
                if lid else _link(user, "gio.assist.link.board", "mes.board", "mes_view", date=d["work_date"]))
        return {"cols": [("gio.assist.col.line", "text"), ("gio.assist.col.output", "int"),
                         ("gio.assist.col.target", "int"), ("gio.assist.col.achievement", "num"),
                         ("gio.assist.col.efficiency", "num"), ("gio.assist.col.rejects", "int"),
                         ("gio.assist.col.order", "text")],
                "rows": rows[:25], "total": (d["t"] or {}).get("actual") if len(rows) > 1 else None,
                "how": "gio.assist.how.line_status", "links": [link], "say": say,
                "source": "gio.assist.src.mes", "asof": asof(), "work_date": d["work_date"]}
    return _with_conn(go)


def tool_bottlenecks_now(a, ctx):
    lang, user = _ctx_lang(ctx), ctx.get("user")

    def go(conn):
        d = bottlenecks(conn)
        rows = []
        for r in d["rows"][:int(a.get("top") or 10)]:
            basis = (tr("gio.assist.basis.scan", lang) if r["basis"] == "scan"
                     else tr("gio.assist.basis.plan", lang, pitch="%.2f" % r["pitch"]))
            rows.append([r["line"], r["op"], r["done"], r["wip"], basis])
        if not d["rows"]:
            say = ["gio.assist.say.no_bottleneck", {}]
        else:
            b = d["rows"][0]
            say = (["gio.assist.say.bottleneck_rate", {"line": b["line"], "op": b["op"], "rate": _fi(b["rate_hr"]),
                                                        "wip": _fi(b["wip"])}] if b.get("kind") == "rate"
                   else ["gio.assist.say.bottleneck", {"line": b["line"], "op": b["op"], "wip": _fi(b["wip"]),
                                                       "done": _fi(b["done"])}] if b["basis"] == "scan"
                   else ["gio.assist.say.bottleneck_plan", {"line": b["line"], "op": b["op"],
                                                            "pitch": "%.2f" % b["pitch"], "out": _fi(b["out_hr"])}])
        return {"cols": [("gio.assist.col.line", "text"), ("gio.assist.col.operation", "text"),
                         ("gio.assist.col.done", "int"), ("gio.assist.col.wip", "int"),
                         ("gio.assist.col.basis", "text")],
                "rows": rows, "matches": len(d["rows"]), "how": "gio.assist.how.bottlenecks",
                "links": [_link(user, "gio.assist.link.hub", "gio.index", None)], "say": say,
                "source": "gio.assist.src.scans", "asof": asof()}
    return _with_conn(go)


def tool_quality_today(a, ctx):
    user = ctx.get("user")

    def go(conn):
        lid = name = None
        if a.get("line"):
            ln, err = resolve_line(conn, a["line"])
            if err:
                return {"refused": dict(err, filter="line")}
            lid, name = ln["id"], ln["name"]
        q = quality(conn, lid)
        rows = [[l["line"], l["checked"], l["defects"], l["rate"]] for l in q["lines"][:25]]
        top = ", ".join("%s (%s)" % (k, _fi(v)) for k, v in q["top"][:3]) or "—"
        w = q["lines"][0] if q["lines"] else None
        if lid:      # one line asked: that line's own numbers, never the factory's DHU as if it were the line's
            say = (["gio.assist.say.quality_line", {"line": w["line"], "defects": _fi(w["defects"]),
                                                     "checked": _fi(w["checked"]), "rate": _fp(w["rate"]),
                                                     "date": q["work_date"]}] if w and w["checked"]
                   else ["gio.assist.say.no_quality", {"date": q["work_date"]}])
        elif q["dhu"] is None and not (w and w["defects"]):
            say = ["gio.assist.say.no_quality", {"date": q["work_date"]}]
        elif q["dhu"] is None:
            say = ["gio.assist.say.quality_lines", {"line": w["line"], "defects": _fi(w["defects"]),
                                                    "rate": _fp(w["rate"])}]
        else:
            say = ["gio.assist.say.quality_worst" if w and w["defects"] else "gio.assist.say.quality",
                   {"dhu": "%.2f" % q["dhu"], "rft": _fp(q["rft"]), "units": _fi(q["units"]), "top": top,
                    "line": (w or {}).get("line") or name or "", "defects": _fi((w or {}).get("defects")),
                    "rate": _fp((w or {}).get("rate"))}]
        rate_col = "gio.assist.col.dhu" if q["basis"] == "pieces" else "gio.assist.col.reject_pct"
        return {"cols": [("gio.assist.col.line", "text"), ("gio.assist.col.checked", "int"),
                         ("gio.assist.col.defects", "int"), (rate_col, "num")],
                "rows": rows, "total": None,
                "how": "gio.assist.how.quality_pieces" if q["basis"] == "pieces" else "gio.assist.how.quality_lots",
                "links": [_link(user, "gio.assist.link.quality", "quality.index", "qc_view")], "say": say,
                "source": "gio.assist.src.qc_pieces" if q["basis"] == "pieces" else "gio.assist.src.qc",
                "asof": asof(), "summary": {"dhu": q["dhu"], "rft": q["rft"], "units": q["units"],
                                             "top_defects": q["top"]}}
    return _with_conn(go)


def tool_machines_down(a, ctx):
    lang, user = _ctx_lang(ctx), ctx.get("user")

    def go(conn):
        ms = machines_down(conn)
        rows = []
        for m in ms[:int(a.get("top") or 10)]:
            st = tr("gio.assist.mstat." + (m["status"] or ""), lang)
            rows.append(["%s%s" % (m["code"], (" · " + m["name"]) if m.get("name") else ""),
                         m.get("line_name") or m.get("line_no") or "—",
                         m["status"] if st.startswith("gio.assist.") else st,
                         m.get("ticket_no") or "—", m["down_min"]])
        say = (["gio.assist.say.machines", {"n": _fi(len(ms)), "first": rows[0][0],
                                            "line": rows[0][1], "min": "—" if ms[0]["down_min"] is None else _fi(ms[0]["down_min"])}]
               if ms else ["gio.assist.say.no_machines", {}])
        return {"cols": [("gio.assist.col.machine", "text"), ("gio.assist.col.line", "text"),
                         ("gio.assist.col.status", "text"), ("gio.assist.col.ticket", "text"),
                         ("gio.assist.col.down_min", "int")],
                "rows": rows, "total": len(ms), "how": "gio.assist.how.machines",
                "links": [_link(user, "gio.assist.link.tickets", "maintenance.tickets", "maint_view")], "say": say,
                "source": "gio.assist.src.cmms", "asof": asof()}
    return _with_conn(go)


def tool_operator_summary(a, ctx):
    user = ctx.get("user")
    if not a.get("code"):
        return {"refused": {"missing": "code", "filter": "code"}}

    def go(conn):
        s = operator_summary(conn, a["code"])
        if not s:
            return {"refused": {"not_found": core.clean(a["code"], 40), "filter": "code"}}
        rows = [["gio.assist.row.good", s["good"]], ["gio.assist.row.rework", s["rework"]],
                ["gio.assist.row.reject", s["reject"]], ["gio.assist.row.earned", s["earned_min"]],
                ["gio.assist.row.eff_today", s["efficiency"]], ["gio.assist.row.eff_30d", s["eff_30d"]],
                ["gio.assist.row.dhu", s["dhu"]]]
        lang = _ctx_lang(ctx)
        rows = [[tr(k, lang), v] for k, v in rows]
        say = ["gio.assist.say.operator", {"name": s["name"], "code": s["code"], "pcs": _fi(s["good"]),
                                           "earned": "%.1f" % s["earned_min"], "eff": _fp(s["efficiency"]),
                                           "bad": _fi(s["rework"] + s["reject"]), "line": s["line"] or "—"}]
        return {"cols": [("gio.assist.col.measure", "text"), ("gio.assist.col.value", "num")],
                "rows": rows, "how": "gio.assist.how.operator",
                "links": [_link(user, "gio.assist.link.hub", "gio.index", None)], "say": say,
                "source": "gio.assist.src.scans", "asof": asof(),
                "summary": {"operator": s["name"], "code": s["code"], "line": s["line"],
                            "operations_today": s["operations"],
                            "skills": [[k["operation"], k["level"]] for k in s["skills"]]}}
    return _with_conn(go)


def tool_order_progress(a, ctx):
    lang, user = _ctx_lang(ctx), ctx.get("user")
    if not a.get("order_no"):
        return {"refused": {"missing": "order_no", "filter": "order_no"}}

    def go(conn):
        p = order_progress(conn, a["order_no"])
        if not p:
            return {"refused": {"not_found": core.clean(a["order_no"], 40), "filter": "order_no"}}
        q = p["qty"] or 0

        def row(k, v):
            return [tr(k, lang), v, round(v / q * 100, 1) if (q and v is not None) else None]
        rows = [row("gio.assist.row.ordered", q), row("gio.assist.row.cut", p["cut"]),
                row("gio.assist.row.sewn", p["sewn"]), row("gio.assist.row.packed", p["packed"]),
                row("gio.assist.row.shipped", p["shipped"])]
        say = ["gio.assist.say.order", {"order": p["order_no"], "qty": _fi(q), "cut": _fi(p["cut"]),
                                        "sewn": _fi(p["sewn"]), "packed": _fi(p["packed"]),
                                        "shipped": _fi(p["shipped"]), "ship": p["ship_date"] or "—",
                                        "days": "—" if p["days_left"] is None else str(p["days_left"])}]
        return {"cols": [("gio.assist.col.stage", "text"), ("gio.assist.col.pieces", "int"),
                         ("gio.assist.col.pct_order", "num")],
                "rows": rows, "how": "gio.assist.how.order",
                "links": [_link(user, "gio.assist.link.order", "orders.detail", "view_dashboard",
                                order_id=p["order_id"])], "say": say,
                "source": "gio.assist.src.orders", "asof": asof(),
                "summary": {"order_no": p["order_no"], "style": p["style"], "ship_date": p["ship_date"],
                            "days_left": p["days_left"], "status": p["status"],
                            "last_qc": p["qc"]}}
    return _with_conn(go)


def tool_downtime_reasons(a, ctx):
    lang, user = _ctx_lang(ctx), ctx.get("user")

    def go(conn):
        d = downtime(conn, a.get("days") or 7)
        rows = [[_reason(r["reason"], lang), r["minutes"], r["events"], r["share"]] for r in d["rows"][:25]]
        say = (["gio.assist.say.downtime", {"days": d["days"], "minutes": _fi(d["total"]),
                                            "reason": rows[0][0], "rmin": _fi(d["rows"][0]["minutes"]),
                                            "share": _fp(d["rows"][0]["share"])}]
               if d["rows"] else ["gio.assist.say.no_downtime", {"days": d["days"]}])
        return {"cols": [("gio.assist.col.reason", "text"), ("gio.assist.col.minutes", "num"),
                         ("gio.assist.col.events", "int"), ("gio.assist.col.share", "num")],
                "rows": rows, "total": d["total"], "how": "gio.assist.how.downtime",
                "links": [_link(user, "gio.assist.link.board", "mes.index", "mes_view")], "say": say,
                "source": "gio.assist.src.mes", "asof": asof(),
                "period_days": {"from": d["from"], "to": d["to"]}}
    return _with_conn(go)


# ===================================================== 3a. ask the floor
_KW = {
    "order": ("order", "اوردر", "الاوردر", "طلبيه", "الطلبيه", "sipariş", "siparis"),
    "operator": ("operator", "worker", "badge", "العامل", "الشغيل", "operatör", "işçi", "isci"),
    "machines": ("machine", "ماكين", "مكن", "المكن", "makine", "makina"),
    "downtime": ("downtime", "lost time", "stoppage", "stopped", "توقف", "واقف", "وقفه", "الوقت الضايع",
                 "وقت ضايع", "duruş", "durus", "kayıp zaman", "durma"),
    "bottleneck": ("bottleneck", "slowest", "stuck", "piling", "wip", "اختناق", "عنق الزجاجه", "زحمه", "متكوم",
                   "مكدس", "darboğaz", "darbogaz", "yığılma", "en yavaş"),
    "quality": ("defect", "dhu", "quality", "rft", "reject", "rework", "عيوب", "عيب", "الجوده", "جوده", "مرفوض",
                "تصليح", "hata", "kusur", "kalite", "defo", "tamir"),
    "line": ("line", "output", "efficiency", "target", "produced", "pieces", "الخط", "خط", "انتاج", "الانتاج",
             "كفاءه", "الكفاءه", "التارجت", "طلع", "عامل كام", "قطعه", "hat", "üretim", "uretim", "verim", "hedef"),
    "mine": ("my line", "our line", "خطي", "الخط بتاعي", "خطنا", "hattım", "hattim", "benim hat"),
    "week": ("week", "اسبوع", "الاسبوع", "hafta"),
    "month": ("month", "شهر", "الشهر", "bu ay", "son ay"),
    "today": ("today", "النهارده", "النهاردة", "اليوم", "bugün", "bugun"),
}
_RX = {}


def _rx(kind):
    if kind not in _RX:
        # Arabic glues the article / a clitic to the word: "الاختناق", "والتوقف"
        _RX[kind] = re.compile(r"(?<!\w)(?:[وفبل]?ال|[وفبل])?(?:%s)" % "|".join(
            re.escape(_norm(k).strip()) for k in _KW[kind]))
    return _RX[kind]


def _has(kind, text):
    return bool(_rx(kind).search(text))


_LINE_NO = re.compile(r"(?<!\w)(?:line|الخط|خط|hat|hatti|hattı)\s*(?:no\.?|number|رقم|#)?\s*(\d{1,3})(?!\d)")
_LINE_NO_TR = re.compile(r"(?<!\d)(\d{1,3})\s*\.?\s*(?:hat|nolu hat)")
_DAYS = re.compile(r"(\d{1,2})\s*(?:days?|يوم|ايام|gün|gun)")
_TOKEN = re.compile(r"(?:[A-Za-z]{1,6}[-_/]?){0,3}\d[\w\-/]*")


def detect_lang(q, fallback="en"):
    if re.search(r"[؀-ۿ]", q or ""):
        return "ar"
    if re.search(r"[ğüşıöçĞÜŞİÖÇ]", q or "") or re.search(
            r"(?<!\w)(hat|hangi|kaç|kac|makine|sipariş|bugün|nedir|nerede|neden)(?!\w)", (q or "").lower()):
        return "tr"
    if re.search(r"[A-Za-z]", q or ""):
        return "en"
    return fallback if fallback in LANGS else "en"


def match(conn, q, user):
    """Offline intent matcher: (tool, args) or (None, {}) when nothing fits."""
    t = _norm(q)
    for w, n in _AR_ORD.items():
        t = re.sub(r"(?<!\w)%s(?!\w)" % w, str(n), t)
    m = _LINE_NO.search(t) or _LINE_NO_TR.search(t)
    line_no = m.group(1) if m else None
    line_arg = None
    if line_no:
        line_arg = line_no          # the bare number: a "not found" reply quotes it in the reader's language
    elif _has("mine", t):
        mine = core.user_lines(conn, (user or {}).get("username"))
        if mine:
            line_arg = mine[0]["name"]
    raw = (q or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
    tokens = [x for x in _TOKEN.findall(raw) if len(x) >= 3 and x != line_no and not re.fullmatch(r"\d{1,2}", x)]
    if _has("order", t) and tokens:
        return "order_progress", {"order_no": tokens[0][:40]}
    for tok in tokens:
        if find_order(conn, tok, exact=True):
            return "order_progress", {"order_no": tok[:40]}
    for tok in tokens:
        if find_employee(conn, tok):
            return "operator_summary", {"code": tok[:40]}
    if _has("operator", t) and tokens:
        return "operator_summary", {"code": tokens[0][:40]}
    if _has("machines", t):
        return "machines_down", {}
    if _has("downtime", t):
        dm = _DAYS.search(t)
        days = int(dm.group(1)) if dm else (30 if _has("month", t) else (1 if _has("today", t) else 7))
        return "downtime_reasons", {"days": max(1, min(90, days))}
    if _has("bottleneck", t):
        return "bottlenecks_now", {}
    if _has("quality", t):
        return "quality_today", ({"line": line_arg} if line_arg else {})
    if line_arg or _has("line", t) or _has("mine", t):
        return "line_status", ({"line": line_arg} if line_arg else {})
    if _has("order", t):            # "order?" with no number: ask which one instead of the generic help
        return "order_progress", {}
    if _has("operator", t):
        return "operator_summary", {}
    return None, {}


def _label(key, lang):
    if key.startswith("gio.assist."):
        return tr(key, lang)
    from app.services import garamento_tools as gt
    return gt.text(key, lang)


def _cell(v):
    if v is None:
        return "—"
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return "{:,}".format(v)
    if isinstance(v, float):
        return "{:,.1f}".format(v) if v != int(v) else "{:,}".format(int(v))
    return v


def present(ui, lang):
    """A tool's ui payload -> what the Ask page draws: labels resolved, cells formatted."""
    if not ui or ui.get("denied") or not ui.get("cols"):
        return None, []
    table = {"cols": [_label(c, lang) for c in ui["cols"]], "kinds": ui.get("kinds") or [],
             "rows": [[_cell(c) for c in r] for r in ui.get("rows") or []]}
    links = [{"label": _label(x["key"], lang), "url": x["url"]} for x in ui.get("links") or [] if x.get("url")]
    return table, links


def _refusal_text(model, lang):
    fp = (model or {}).get("filter_problem") or {}
    f = fp.get("filter")
    if fp.get("missing"):
        return tr("gio.assist.say.missing_" + f, lang)
    if fp.get("ambiguous"):
        return tr("gio.assist.say.ambiguous", lang, options=", ".join(fp["ambiguous"]))
    if f == "line":
        known = ", ".join(fp.get("known") or [])
        return tr("gio.assist.say.no_line", lang, value=fp.get("not_found") or "", known=known or "—")
    if f == "code":
        return tr("gio.assist.say.no_operator", lang, value=fp.get("not_found") or "")
    if f == "order_no":
        return tr("gio.assist.say.no_order", lang, value=fp.get("not_found") or "")
    return tr("gio.assist.say.cannot", lang)


def offline_answer(conn, q, user, lang):
    from app.services import garamento_tools as gt
    tool, args = match(conn, q, user)
    if not tool:
        return {"ok": True, "mode": "offline", "matched": False, "lang": lang, "text": tr("gio.assist.say.help", lang),
                "table": None, "links": [], "source": None, "asof": asof()}
    res = gt.run(tool, args, user, question=q, lang=lang)
    if not res["ok"]:
        denied = bool((res.get("ui") or {}).get("denied"))
        return {"ok": True, "mode": "offline", "matched": True, "intent": tool, "lang": lang,
                "text": tr("gio.assist.say.denied", lang) if denied else _refusal_text(res["model"], lang),
                "table": None, "links": [], "source": None, "asof": asof()}
    ui = res["ui"]
    table, links = present(ui, lang)
    say = ui.get("say") or ["gio.assist.say.cannot", {}]
    return {"ok": True, "mode": "offline", "matched": True, "intent": tool, "lang": lang,
            "text": tr(say[0], lang, **say[1]), "table": table, "links": links,
            "source": tr(ui["source"], lang) if ui.get("source") else None, "asof": ui.get("asof") or asof()}


def ask(conn, q, user, ui_lang="en", ai=True):
    """Answer one floor question. Garamento (with the production tools) when the
    OpenRouter key is set and `ai` (the POST path only: a GET reload must not buy
    another paid model call); the deterministic matcher otherwise or when the AI fails."""
    from app.services import garamento as g
    q = core.clean(q, MAX_Q)
    lang = detect_lang(q, ui_lang)
    out = None
    if ai and g.is_enabled():
        try:
            r = g.chat([{"role": "user", "content": q}], user=user, lang=lang)
        except Exception:                                    # noqa: BLE001
            r = {"ok": False}
        if r.get("ok") and (r.get("reply") or "").strip():
            ui = r.get("data") or None
            table, links = present(ui, lang)
            out = {"ok": True, "mode": "ai", "matched": bool(ui), "intent": (ui or {}).get("tool"), "lang": lang,
                   "text": r["reply"].strip(), "table": table, "links": links,
                   "source": tr(ui["source"], lang) if ui and ui.get("source") else None,
                   "asof": (ui or {}).get("asof") or asof()}
    if out is None:
        out = offline_answer(conn, q, user, lang)
    try:
        from app.db import log_audit
        log_audit((user or {}).get("username"), "gio_ask", json.dumps(
            {"mode": out["mode"], "intent": out.get("intent"), "matched": out.get("matched"), "lang": lang},
            default=str)[:500])
    except Exception:                                        # noqa: BLE001
        pass
    return out


def suggestions(conn, user):
    """Starter chips: [{key, en, arg}] — `arg` is appended (a line / order number)."""
    mine = core.user_lines(conn, (user or {}).get("username"))
    out = [{"key": "gio.assist.chip.my_line", "en": "How is my line doing today?", "arg": ""} if mine
           else {"key": "gio.assist.chip.lines", "en": "How are the lines doing today?", "arg": ""},
           {"key": "gio.assist.chip.defects", "en": "Which line has the most defects today?", "arg": ""},
           {"key": "gio.assist.chip.bottleneck", "en": "Where is the bottleneck now?", "arg": ""},
           {"key": "gio.assist.chip.machines", "en": "Which machines are down?", "arg": ""},
           {"key": "gio.assist.chip.downtime", "en": "Downtime reasons this week", "arg": ""}]
    oid = core.running_order(conn, mine[0]["id"]) if mine else None
    if not oid:
        r = _safe(conn, "SELECT id FROM ord_orders WHERE COALESCE(status,'') NOT IN ('shipped','closed','cancelled') "
                        "AND ship_date IS NOT NULL ORDER BY ship_date LIMIT 1")
        oid = r[0]["id"] if r else None
    lab = core.order_label(conn, oid) if oid else None
    if lab and lab.get("order_no"):
        out.append({"key": "gio.assist.chip.order", "en": "Progress of order", "arg": lab["order_no"]})
    return out


# ======================================================= 3b. daily insights
def _card(key, severity, subject, metrics, url, score, bell, hint=True):
    """metrics: [(i18n key, value text)] — labels translate in the page, values stay numbers."""
    return {"key": key, "severity": severity, "title_key": "gio.assist.ins.%s" % key, "title_en": tr(
        "gio.assist.ins.%s" % key), "hint_key": "gio.assist.ins.%s.hint" % key if hint else None,
            "hint_en": tr("gio.assist.ins.%s.hint" % key) if hint else "", "subject": subject,
            "metrics": [{"key": k, "en": tr(k), "value": v} for k, v in metrics], "url": url,
            "score": round(score, 2), "bell": bell}


def _pts(v):
    return ("+" if v > 0 else "") + "%.1f" % v


def _days(wd, n, back=0):
    return [(wd - timedelta(days=back + i)).isoformat() for i in range(n)]


def _ins_eff_drop(conn, wd, user):
    from app.mes.constants import SLOT_MINUTES
    d0 = (wd - timedelta(days=LINE_DAYS)).isoformat()
    rows = _safe(conn, "SELECT line_id, work_date, actual_qty, operators, smv FROM mes_hourly WHERE work_date>=? "
                       "AND work_date<=?", (d0, wd.isoformat()))
    acc = {}
    for r in rows:
        ops = int(_f(r["operators"]))
        if ops <= 0:
            continue
        side = "cur" if str(r["work_date"])[:10] == wd.isoformat() else "avg"
        a = acc.setdefault(r["line_id"], {"cur": [0.0, 0.0], "avg": [0.0, 0.0], "days": set()})
        a[side][0] += _f(r["actual_qty"]) * _f(r["smv"])
        a[side][1] += ops * SLOT_MINUTES
        if side == "avg":
            a["days"].add(str(r["work_date"])[:10])
    names, best = _line_names(conn), None
    for lid, a in acc.items():
        if a["cur"][1] <= 0 or a["avg"][1] <= 0:
            continue
        cur, avg = a["cur"][0] / a["cur"][1] * 100, a["avg"][0] / a["avg"][1] * 100
        drop = cur - avg
        if drop <= -5 and (best is None or drop < best[0]):
            best = (drop, lid, cur, avg, len(a["days"]))
    if not best:
        return None
    drop, lid, cur, avg, n = best
    name = names.get(lid) or "Line %s" % lid
    sev = "critical" if drop <= -20 else ("warning" if drop <= -10 else "info")
    return _card("eff_drop", sev, name,
                 [("gio.assist.ins.m.today", _fp(cur)), ("gio.assist.ins.m.avg7", _fp(avg)),
                  ("gio.assist.ins.m.change", _pts(drop) + " pts")],
                 _link(user, "", "mes.line", "mes_view", line_id=lid, date=wd.isoformat())["url"], 40 - drop,
                 "%s: efficiency %s on %s vs %s average of the previous %d days (%s pts)." % (
                     name, _fp(cur), wd.isoformat(), _fp(avg), n, _pts(drop)))


def _ins_dhu_rise(conn, wd, user):
    names = _line_names(conn)
    d0 = (wd - timedelta(days=LINE_DAYS)).isoformat()
    pcs = _qc_pieces(conn, d0, wd.isoformat())
    acc = {}
    if pcs:
        basis = "dhu"
        for p in pcs:
            side = "cur" if p["work_date"] == wd.isoformat() else "avg"
            a = acc.setdefault(p["line_id"], {"cur": [0, 0], "avg": [0, 0]})
            a[side][0] += p["defects"]
            a[side][1] += p["qty"]
    else:
        basis = "reject"
        for r in _safe(conn, "SELECT line_id, work_date, actual_qty, reject_qty FROM mes_hourly WHERE work_date>=? "
                             "AND work_date<=?", (d0, wd.isoformat())):
            side = "cur" if str(r["work_date"])[:10] == wd.isoformat() else "avg"
            a = acc.setdefault(r["line_id"], {"cur": [0, 0], "avg": [0, 0]})
            a[side][0] += _f(r["reject_qty"])
            a[side][1] += _f(r["actual_qty"])
    best = None
    for lid, a in acc.items():
        if a["cur"][1] < 20 or a["avg"][1] <= 0:
            continue
        cur, avg = a["cur"][0] / a["cur"][1] * 100, a["avg"][0] / a["avg"][1] * 100
        rise = cur - avg
        if rise >= 1.0 and (cur >= avg * 1.5 or avg == 0) and (best is None or rise > best[0]):
            best = (rise, lid, cur, avg)
    if not best:
        return None
    rise, lid, cur, avg = best
    name = names.get(lid) or "Line %s" % lid
    lim = core.setting(conn, "dhu_line_alert") or 8.0
    label = "gio.assist.ins.m.dhu_today" if basis == "dhu" else "gio.assist.ins.m.reject_today"
    return _card("dhu_rise", "warning" if cur >= lim else "info", name,
                 [(label, "%.2f" % cur if basis == "dhu" else _fp(cur)),
                  ("gio.assist.ins.m.avg7", "%.2f" % avg if basis == "dhu" else _fp(avg)),
                  ("gio.assist.ins.m.change", _pts(rise) + " pts")],
                 _link(user, "", "quality.index", "qc_view")["url"], 30 + rise * 3,
                 "%s: %s %s today vs %s average of the previous %d days." % (
                     name, "DHU" if basis == "dhu" else "reject rate",
                     "%.2f" % cur if basis == "dhu" else _fp(cur), "%.2f" % avg if basis == "dhu" else _fp(avg),
                     LINE_DAYS))


def _ins_repeat_defect(conn, wd, user):
    d0 = (wd - timedelta(days=2)).isoformat()
    lim = core.setting(conn, "defect_repeat_alert") or 5
    pcs = _qc_pieces(conn, d0, wd.isoformat())
    agg = {}
    if pcs:
        names = _line_names(conn)
        for p in pcs:
            if p["code"] and p["defects"]:
                a = agg.setdefault((p["code"], names.get(p["line_id"]) or ""), {"qty": 0, "days": set()})
                a["qty"] += p["defects"]
                a["days"].add(p["work_date"])
    else:
        for r in _safe(conn, "SELECT d.defect_type, d.qty, i.inspection_date FROM qc_defects d JOIN qc_inspections i "
                             "ON i.id=d.inspection_id WHERE i.inspection_date>=? AND i.inspection_date<=?",
                       (d0, wd.isoformat())):
            a = agg.setdefault((r["defect_type"], ""), {"qty": 0, "days": set()})
            a["qty"] += _f(r["qty"])
            a["days"].add(str(r["inspection_date"])[:10])
    total = sum(a["qty"] for a in agg.values())
    hits = [(k, a) for k, a in agg.items() if len(a["days"]) >= 2 and a["qty"] >= lim]
    if not hits:
        return None
    (code, line), a = max(hits, key=lambda kv: (kv[1]["qty"], len(kv[1]["days"])))
    subject = code + ((" · " + line) if line else "")
    share = a["qty"] / total * 100 if total else 0
    return _card("repeat_defect", "warning", subject,
                 [("gio.assist.ins.m.qty3", _fi(a["qty"])), ("gio.assist.ins.m.days3", str(len(a["days"]))),
                  ("gio.assist.ins.m.share", _fp(share))],
                 _link(user, "", "quality.index", "qc_view")["url"], 25 + a["qty"] / 2 + len(a["days"]) * 5,
                 "Repeat defect %s: %s pieces on %d of the last 3 days (%s of all defects)." % (
                     subject, _fi(a["qty"]), len(a["days"]), _fp(share)))


def _ins_op_improve(conn, wd, user):
    cur0, prev0, prev1 = ((wd - timedelta(days=6)).isoformat(), (wd - timedelta(days=13)).isoformat(),
                          (wd - timedelta(days=7)).isoformat())
    rows = _safe(conn, "SELECT employee_id, work_date, earned_minutes, minutes_worked FROM ppl_piece_rate "
                       "WHERE work_date>=? AND work_date<=?", (prev0, wd.isoformat()))
    acc = {}
    for r in rows:
        side = "cur" if str(r["work_date"])[:10] >= cur0 else ("prev" if str(r["work_date"])[:10] <= prev1 else None)
        if side:
            a = acc.setdefault(r["employee_id"], {"cur": [0.0, 0.0], "prev": [0.0, 0.0]})
            a[side][0] += _f(r["earned_minutes"])
            a[side][1] += _f(r["minutes_worked"])
    best = None
    for eid, a in acc.items():
        if a["cur"][1] < 240 or a["prev"][1] < 240:
            continue
        cur, prev = a["cur"][0] / a["cur"][1] * 100, a["prev"][0] / a["prev"][1] * 100
        if cur - prev >= 5 and (best is None or cur - prev > best[0]):
            best = (cur - prev, eid, cur, prev, "pr")
    if not best:     # no piece-rate records: earned minutes from today's scans vs the days before
        rows = _safe(conn, "SELECT s.employee_id, s.work_date, SUM(s.qty * COALESCE(p.smv,0)) AS e FROM gio_scans s "
                           "LEFT JOIN pln_ops p ON p.id=s.op_id WHERE s.work_date>=? AND s.work_date<=? "
                           "AND COALESCE(s.voided,0)=0 AND COALESCE(s.result,'good') IN (%s) "
                           "GROUP BY s.employee_id, s.work_date" % ",".join("'%s'" % x for x in OUTPUT_RESULTS), ((wd - timedelta(days=7)).isoformat(), wd.isoformat()))
        per = {}
        for r in rows:
            per.setdefault(r["employee_id"], {})[str(r["work_date"])[:10]] = _f(r["e"])
        for eid, days in per.items():
            cur = days.get(wd.isoformat())
            prev = [v for k, v in days.items() if k != wd.isoformat()]
            if cur is None or len(prev) < 2:
                continue
            avg = sum(prev) / len(prev)
            if avg > 0 and cur >= avg * 1.15 and (best is None or cur / avg > best[0]):
                best = (cur / avg, eid, cur, avg, "scan")
    if not best:
        return None
    _gain, eid, cur, prev, basis = best
    e = core.employee(conn, eid) or {}
    who = "%s (%s)" % (e.get("employee_name") or "—", e.get("employee_code") or eid)
    if basis == "pr":
        mets = [("gio.assist.ins.m.eff7", _fp(cur)), ("gio.assist.ins.m.eff_prev7", _fp(prev)),
                ("gio.assist.ins.m.change", _pts(cur - prev) + " pts")]
        bell = "%s: efficiency %s over the last 7 days vs %s the week before." % (who, _fp(cur), _fp(prev))
        score = 10 + (cur - prev) / 2
    else:
        mets = [("gio.assist.ins.m.earned_today", "%.1f" % cur), ("gio.assist.ins.m.earned_avg", "%.1f" % prev),
                ("gio.assist.ins.m.change", _pts((cur / prev - 1) * 100) + "%")]
        bell = "%s: %.1f earned minutes today vs %.1f a day on average before." % (who, cur, prev)
        score = 10 + (cur / prev - 1) * 20
    return _card("op_improve", "ok", who, mets, _link(user, "", "gio.index", None)["url"], score, bell)


def _ins_machine_breaks(conn, wd, user):
    now = datetime.now(timezone.utc)
    w0 = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    p0 = (now - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _safe(conn, "SELECT t.machine_id, t.created_at, COALESCE(t.total_downtime_min,0) AS dm, m.code, m.name "
                       "FROM mnt_tickets t JOIN mnt_machines m ON m.id=t.machine_id WHERE t.created_at>=? "
                       "AND COALESCE(t.is_active,1)=1 AND COALESCE(t.status,'') NOT IN ('cancelled','rejected','draft')",
                 (p0,))
    acc = {}
    for r in rows:
        a = acc.setdefault(r["machine_id"], {"n": 0, "prev": 0, "dm": 0.0, "label": "%s%s" % (
            r["code"] or "", (" · " + r["name"]) if r["name"] else "")})
        if str(r["created_at"]) >= w0:
            a["n"] += 1
            a["dm"] += _f(r["dm"])
        else:
            a["prev"] += 1
    hits = [(mid, a) for mid, a in acc.items() if a["n"] >= 2]
    if not hits:
        return None
    mid, a = max(hits, key=lambda kv: (kv[1]["n"], kv[1]["dm"]))
    return _card("machine_breaks", "warning" if a["n"] >= 3 else "info", a["label"],
                 [("gio.assist.ins.m.breaks7", str(a["n"])), ("gio.assist.ins.m.breaks_prev7", str(a["prev"])),
                  ("gio.assist.ins.m.down_min", _fi(a["dm"]))],
                 _link(user, "", "maintenance.machine_profile", "maint_view", mid=mid)["url"], 20 + a["n"] * 8,
                 "Machine %s: %d breakdowns in the last 7 days (%d the week before), %s min down." % (
                     a["label"], a["n"], a["prev"], _fi(a["dm"])))


def _ins_order_risk(conn, wd, user):
    from app.planning.services import _mes_rows, measured
    orders = _safe(conn, "SELECT id, order_no, qty, ship_date FROM ord_orders WHERE COALESCE(status,'') NOT IN "
                         "('shipped','closed','cancelled','draft') AND ship_date>=? AND ship_date<=?",
                   (wd.isoformat(), (wd + timedelta(days=14)).isoformat()))
    if not orders:
        return None
    rows = _mes_rows(conn, order_ids=[o["id"] for o in orders])
    by = {}
    for r in rows:
        by.setdefault(r["order_id"], []).append(r)
    w0 = (wd - timedelta(days=6)).isoformat()
    best = None
    for o in orders:
        got = by.get(o["id"], [])
        good = measured(got)["good"]
        recent = [r for r in got if str(r["work_date"])[:10] >= w0]
        m7 = measured(recent)
        rate = m7["good"] / max(1, m7["days"]) if m7["good"] else 0.0
        remaining = max(0, int(_f(o["qty"])) - good)
        sd = _d(o["ship_date"])
        if not remaining or not sd:
            continue
        left = (sd - wd).days
        need = remaining / rate if rate > 0 else None
        if need is not None and need <= left:
            continue
        gap = (need - left) if need is not None else 99
        if best is None or gap > best[0]:
            best = (gap, o, remaining, left, need, rate)
    if not best:
        return None
    gap, o, remaining, left, need, rate = best
    return _card("order_risk", "critical" if left <= 3 else "warning", o["order_no"] or "—",
                 [("gio.assist.ins.m.remaining", _fi(remaining)), ("gio.assist.ins.m.days_left", str(left)),
                  ("gio.assist.ins.m.days_needed", "%.1f" % need if need is not None else "—"),
                  ("gio.assist.ins.m.rate", _fi(rate))],
                 _link(user, "", "orders.detail", "view_dashboard", order_id=o["id"])["url"], 50 + min(50, gap * 5),
                 "Order %s at risk: %s pcs still to sew, ships in %d days, %s at the last 7 days' rate (%s pcs/day)." % (
                     o["order_no"], _fi(remaining), left,
                     ("needs %.1f days" % need) if need is not None else "no output", _fi(rate)))


RULES = (("eff_drop", _ins_eff_drop), ("dhu_rise", _ins_dhu_rise), ("repeat_defect", _ins_repeat_defect),
         ("op_improve", _ins_op_improve), ("machine_breaks", _ins_machine_breaks), ("order_risk", _ins_order_risk))


def insights(conn, user=None):
    """{work_date, data_date, cards (score desc), quiet (rule keys that found nothing)}.
    One rule failing never blanks the page."""
    from app.mes import services as mes
    today = core.work_date()
    data_day = _d(mes.resolve_date(None)) or date.fromisoformat(today)
    cards, quiet = [], []
    for key, fn in RULES:
        day = data_day if key in ("eff_drop", "dhu_rise") else date.fromisoformat(today)
        try:
            c = fn(conn, day, user)
        except Exception:                                    # noqa: BLE001
            conn.rollback()
            c = None
        (cards.append(c) if c else quiet.append({"key": "gio.assist.ins." + key, "en": tr("gio.assist.ins." + key)}))
    cards.sort(key=lambda c: -c["score"])
    return {"work_date": today, "data_date": data_day.isoformat(), "cards": cards, "quiet": quiet, "asof": asof()}


# -------------------------------------------------------------- bell sweep
_SWEEP = {"day": None, "empty_at": 0.0}
PUSH_HOUR = 10          # Cairo: two shift hours in, so today's numbers exist


def _owners(conn):
    from app.security import user_has_permission
    return [u["username"] for u in _safe(conn, "SELECT * FROM users WHERE COALESCE(is_active,1)=1")
            if user_has_permission(u, "gio_manage")]


def sweep(conn, force=False):
    """Once per production day: the top 3 insights to every gio_manage owner's bell."""
    import time
    wd = core.work_date()
    if not force:
        if _SWEEP["day"] == wd or core.local_now().hour < PUSH_HOUR:
            return 0
        if time.time() - _SWEEP["empty_at"] < 1800:
            return 0
    if _safe(conn, "SELECT 1 FROM notifications WHERE ext_key LIKE ? LIMIT 1", ("gio:assist:insight:%s:%%" % wd,)):
        _SWEEP["day"] = wd
        return 0
    top = insights(conn)["cards"][:3]
    if not top:
        _SWEEP["empty_at"] = time.time()
        return 0
    sev = {"critical": "critical", "warning": "warning"}
    n = 0
    owners = _owners(conn)
    for rank, c in enumerate(top, 1):
        for u in owners:
            if core.bell(conn, "gio:assist:insight:%s:%d:%s:%s" % (wd, rank, c["key"], u),
                         sev.get(c["severity"], "info"), "Daily insight: " + c["title_en"], c["bell"],
                         _url("gio.assist_insights") or "/gio/assist/insights", u):
                n += 1
    conn.commit()
    _SWEEP["day"] = wd
    return n

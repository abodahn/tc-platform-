"""
Garments IO plan lane — all logic. Routes validate input, these functions compute.

Sources (read through their owning modules, never copied):
  output / earned minutes   mes_hourly rows, rolled up by planning.services.measured with the
                            SMV stored on each hour (the record MES, hub, floor and assist use);
                            orders whose planned SMV differs are only counted (smv_differs)
  OEE                       mes.services.oee_parts (same clamp rules as the MES dashboard)
  downtime                  mes_downtime (reason-coded)
  RFT / DHU                 qc_inspections + qc_defects via quality.services.metrics
  attendance / workers      core.present_today over the line roster (unmarked = present)
  on-time delivery          ord_orders.ship_date vs first shp_shipments.dispatched_at
  schedule + re-plan        planning.services (what_if, board, create/delete_allocation)
  incentive                 people.services.compute_incentive / incentive_summary

Money: labour / overhead per paid operator minute are gio_settings (0 = not set). A cost is
never invented: unset settings give None and the page says where to set them.
"""
import json
import math
import time
from datetime import date, timedelta

from app.gio import core
from app.gio.constants import OUTPUT_RESULTS, PROCESSED_RESULTS

PERIODS = ("today", "7", "30", "90", "custom")
SHIFT_MIN = 480                     # one MES shift: 8 hourly slots x 60 min
MIN_WORKED = 15                     # fewer minutes worked than this -> no efficiency yet (assist too)
MAX_SPAN_DAYS = 366
DETECT_EVERY = 600                  # s between disruption scans from the hub sweep
BEHIND_PCT = 10.0                   # actual cumulative this far under plan -> proposal
DOWN_HOURS = 2.0                    # machine down longer than this -> proposal
ABSENT_PRESENT_PCT = 80.0           # present operators under this share of planned -> proposal
OT_MAX_HOURS = 4.0                  # overtime per operator per day a proposal may suggest
DROP_PCT = 10.0                     # day-over-day KPI drop that lands in /my-work

EXEC_ROLES = ("ceo", "cfo", "board", "managing_director", "plant_director", "factory_manager",
              "executive_viewer", "financial_director", "financial_controller", "supply_chain_director")

COST_KEYS = {"wasted_cost", "cpm", "paid_cost", "wasted_cost_per_day", "cost_by_reason", "incentive",
             "incentive_recorded"}

# KPI -> +1 higher is better, -1 lower is better
KPI_DIR = {"pieces": 1, "pieces_per_day": 1, "earned_min": 1, "efficiency": 1, "mpw": 1, "ppo": 1,
           "oee": 1, "rft": 1, "good_pct": 1, "otd": 1, "dhu": -1, "downtime_min": -1,
           "downtime_per_day": -1, "wasted_cost_per_day": -1, "cpm": -1}
IMPACT_KPIS = ("efficiency", "oee", "ppo", "mpw", "pieces_per_day", "dhu", "rft", "downtime_per_day",
               "wasted_cost_per_day", "cpm", "otd")
SNAP_KPIS = ("pieces", "good", "earned_min", "avail_min", "efficiency", "workers", "mpw", "ppo", "oee",
             "good_pct", "rft", "dhu", "downtime_min", "wasted_min", "wasted_cost", "cpm", "otd",
             "has_data")
DROP_KPIS = ("efficiency", "pieces", "oee", "rft", "dhu", "downtime_min")
PROPOSAL_KINDS = ("behind", "machine_down", "absenteeism")
DECISIONS = ("extend", "split", "overtime")

_LAST = {"snap": None, "detect": 0.0}


# ------------------------------------------------------------------- helpers
def _rows(conn, sql, args=()):
    """Read-only query that degrades to [] when a module's tables are missing."""
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        conn.rollback()
        return []


def today():
    return date.fromisoformat(core.work_date())


def parse_date(v):
    s = core.clean(v, 10)
    try:
        d = date.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return d if 2000 <= d.year <= 2100 else None


def period_from(args, default="7"):
    """(from, to, key) from ?p=today|7|30|90|custom&from=&to= ; bad input -> default."""
    p = core.clean(args.get("p"), 10) or default
    t = today()
    if p not in PERIODS:
        p = default
    if p == "custom":
        a, b = parse_date(args.get("from")), parse_date(args.get("to"))
        if a and b and a <= b and (b - a).days < MAX_SPAN_DAYS:
            return a, b, p
        p = default
    if p == "today":
        return t, t, p
    return t - timedelta(days=int(p) - 1), t, p


def can_see_cost(user):
    """Costs only for planners, Garments IO managers and executives; never price-blind roles."""
    if not user:
        return False
    from app.auth import price_blind
    from app.security import user_has_permission
    if price_blind(user):
        return False
    return (user_has_permission(user, "gio_plan") or user_has_permission(user, "gio_manage")
            or (user.get("role") in EXEC_ROLES))


def is_manager(user):
    from app.security import user_has_permission
    return bool(user) and (user_has_permission(user, "gio_manage") or user.get("role") in EXEC_ROLES)


def strip_costs(obj):
    """Remove every money figure (recursively) for a user who may not see costs."""
    if isinstance(obj, dict):
        return {k: strip_costs(v) for k, v in obj.items() if k not in COST_KEYS}
    if isinstance(obj, list):
        return [strip_costs(v) for v in obj]
    return obj


def _rate(conn):
    return (max(0.0, core.setting(conn, "labour_cost_per_min") or 0.0),
            max(0.0, core.setting(conn, "overhead_cost_per_min") or 0.0))


def _r(v, n=1):
    return None if v is None else round(v, n)


# ============================================================ KPI engine
def _agg(cells, lab, ovh):
    """Roll (line, day) cells into one KPI set. Ratios are recomputed from sums."""
    from app.mes.services import oee_parts
    s = {k: 0.0 for k in ("pieces", "good", "earned", "avail", "ideal", "planned", "down", "down_cl",
                          "workers", "wasted")}
    days = set()
    for c in cells:
        for k in s:
            s[k] += c[k]
        if c["hours"] or c["down"]:
            days.add(c["day"])
    nd = len(days)
    out = {"pieces": int(s["pieces"]), "good": int(s["good"]), "earned_min": _r(s["earned"]),
           "avail_min": _r(s["avail"]), "workers": int(s["workers"]),
           "downtime_min": _r(s["down"]), "wasted_min": _r(s["wasted"]), "days": nd,
           "has_data": 1 if nd else 0}
    out["efficiency"] = _r(s["earned"] / s["avail"] * 100) if s["avail"] > 0 else None
    out["oee"] = (oee_parts(s["planned"], s["down_cl"], s["ideal"], s["pieces"], s["good"])["oee"]
                  if s["planned"] > 0 else None)
    out["mpw"] = _r(s["earned"] / s["workers"]) if s["workers"] else None
    out["ppo"] = _r(s["pieces"] / s["workers"]) if s["workers"] else None
    out["good_pct"] = _r(s["good"] / s["pieces"] * 100) if s["pieces"] else None
    out["pieces_per_day"] = _r(s["pieces"] / nd) if nd else None
    out["downtime_per_day"] = _r(s["down"] / nd) if nd else None
    out["wasted_cost"] = round(s["wasted"] * lab, 2) if lab > 0 else None
    out["wasted_cost_per_day"] = (round(s["wasted"] * lab / nd, 2) if lab > 0 and nd else None)
    out["paid_cost"] = round(s["avail"] * (lab + ovh), 2) if (lab + ovh) > 0 else None
    out["cpm"] = (round((lab + ovh) * s["avail"] / s["earned"], 3)
                  if (lab + ovh) > 0 and s["earned"] > 0 else None)
    return out


def _quality(conn, d1, d2):
    """{day: (units, defective, defects)} from the QMS (inspected lots only)."""
    from datetime import timedelta as _td
    hi = str(d2 + _td(days=1))
    out = {}
    for r in _rows(conn, "SELECT inspection_date AS d, units_inspected AS u, defective_units AS dv "
                         "FROM qc_inspections WHERE inspection_date>=? AND inspection_date<? "
                         "AND COALESCE(units_inspected,0)>0", (str(d1), hi)):
        k = str(r["d"])[:10]
        u, dv, q = out.get(k, (0.0, 0.0, 0.0))
        out[k] = (u + float(r["u"] or 0), dv + float(r["dv"] or 0), q)
    for r in _rows(conn, "SELECT i.inspection_date AS d, f.qty AS q FROM qc_defects f "
                         "JOIN qc_inspections i ON i.id=f.inspection_id WHERE i.inspection_date>=? "
                         "AND i.inspection_date<? AND COALESCE(i.units_inspected,0)>0", (str(d1), hi)):
        k = str(r["d"])[:10]
        u, dv, q = out.get(k, (0.0, 0.0, 0.0))
        out[k] = (u, dv, q + float(r["q"] or 0))
    return out


def _qmetrics(parts):
    from app.quality.services import metrics
    u = sum(p[0] for p in parts)
    if u <= 0:
        return None
    return metrics(u, sum(p[1] for p in parts), sum(p[2] for p in parts))


def _otd(conn, d1, d2):
    """On-time delivery: orders due in the window (up to today) shipped by their ship date."""
    t = today()
    hi = min(d2, t)
    if hi < d1:
        return {"otd": None, "due": 0, "on_time": 0, "late": []}
    due = _rows(conn, "SELECT id, order_no, buyer, ship_date FROM ord_orders WHERE ship_date>=? "
                      "AND ship_date<=? AND COALESCE(status,'') <> 'cancelled' ORDER BY ship_date",
                (str(d1), str(hi) + " 23:59:59"))
    if not due:
        return {"otd": None, "due": 0, "on_time": 0, "late": []}
    ids = [o["id"] for o in due]
    from app.timefmt import local
    shipped = {}
    for r in _rows(conn, "SELECT order_id, MIN(dispatched_at) AS d FROM shp_shipments "
                         "WHERE dispatched_at IS NOT NULL AND order_id IN (%s) GROUP BY order_id"
                         % ",".join("?" * len(ids)), ids):
        shipped[r["order_id"]] = local(r["d"], 10, clt=False)    # UTC stamp -> Cairo day
    on_time, late, counted = 0, [], 0
    for o in due:
        sd = str(o["ship_date"])[:10]
        got = shipped.get(o["id"])
        if got:
            counted += 1
            if got <= sd:
                on_time += 1
            else:
                late.append({**o, "shipped": got})
        elif sd < str(t):            # due and gone without a dispatch: late
            counted += 1
            late.append({**o, "shipped": None})
    return {"otd": _r(on_time / counted * 100) if counted else None, "due": counted,
            "on_time": on_time, "late": late[:12]}


def _present_by_day(conn, employee_ids, days, s1, s2):
    """{day: core.present_today(conn, employee_ids, day)} for every day, from ONE attendance read."""
    ids = [i for i in (employee_ids or []) if i]
    if not ids:
        return {d: set() for d in days}
    try:
        rows = conn.execute("SELECT employee_id, work_date, status FROM ppl_attendance WHERE work_date>=? "
                            "AND work_date<=? AND employee_id IN (%s)" % ",".join("?" * len(ids)),
                            [s1, s2] + ids).fetchall()
    except Exception:
        conn.rollback()
        rows = []
    marked = {}
    for r in rows:
        marked.setdefault(str(r["work_date"])[:10], {})[r["employee_id"]] = r["status"]
    # present_today: no row that day -> everyone; else unmarked = present, marked only if present/late
    return {d: {i for i in ids if marked.get(d, {}).get(i, "present") in ("present", "late")} for d in days}


def compute(conn, d1, d2, line_id=None):
    """Every leadership number for [d1, d2], optionally one production line."""
    from app.planning.services import measured
    from app.services.smv import resolve, sources_for_orders
    s1, s2 = str(d1), str(d2)
    lab, ovh = _rate(conn)
    lines = {ln["id"]: ln for ln in core.lines(conn, active_only=False)}
    hourly = _rows(conn, "SELECT line_id, order_id, work_date, actual_qty, reject_qty, operators, smv "
                         "FROM mes_hourly WHERE work_date>=? AND work_date<=?", (s1, s2))
    down = _rows(conn, "SELECT line_id, work_date, reason, SUM(minutes) AS m FROM mes_downtime "
                       "WHERE work_date>=? AND work_date<=? GROUP BY line_id, work_date, reason", (s1, s2))
    roster = {}
    for r in _rows(conn, "SELECT o.line_id, o.employee_id FROM gio_operators o JOIN prob_employees e "
                         "ON e.id=o.employee_id WHERE o.active=1"):
        roster.setdefault(r["line_id"], []).append(r["employee_id"])
    if line_id:
        hourly = [r for r in hourly if r["line_id"] == line_id]
        down = [r for r in down if r["line_id"] == line_id]
    # the hour's SMV is the record; only count the orders whose planned SMV says otherwise
    srcs = sources_for_orders(conn, list({r["order_id"] for r in hourly if r["order_id"]}))
    canon = {oid: resolve(v)["smv"] for oid, v in srcs.items()}
    smv_differs = len({r["order_id"] for r in hourly if canon.get(r["order_id"]) and r["smv"]
                       and abs(float(canon[r["order_id"]]) - float(r["smv"])) > 0.001})

    cells = {}

    def cell(lid, day):
        return cells.setdefault((lid, str(day)[:10]), {"line_id": lid, "day": str(day)[:10], "rows": [],
                                                      "down_by": {}, "att": 0})
    for r in hourly:
        cell(r["line_id"], r["work_date"])["rows"].append(r)
    for r in down:
        c = cell(r["line_id"], r["work_date"])
        c["down_by"][r["reason"] or "other"] = c["down_by"].get(r["reason"] or "other", 0.0) + float(r["m"] or 0)
    # present heads per line-day: the floor's rule (core.present_today), one read for the window
    used = {k[0] for k in cells}
    everyone = [e for lid, ids in roster.items() if lid in used for e in ids]
    present = _present_by_day(conn, everyone, {k[1] for k in cells}, s1, s2)
    for (lid, dd), c in cells.items():
        c["att"] = sum(1 for e in roster.get(lid, []) if e in present.get(dd, ()))

    reasons = {}
    for c in cells.values():
        m = measured(c["rows"])
        ideal = sum(float(r["actual_qty"] or 0) * float(r["smv"] or 0) / int(r["operators"])
                    for r in c["rows"] if (r["operators"] or 0) > 0 and (r["smv"] or 0) > 0)
        heads = (m["operator_min"] / (m["manned_hours"] * 60.0)) if m["manned_hours"] else 0.0
        workers = c["att"] or max([int(r["operators"] or 0) for r in c["rows"]] or [0])
        idle_heads = heads or workers or int((lines.get(c["line_id"]) or {}).get("operators") or 0)
        dmin = sum(c["down_by"].values())
        planned = m["hours"] * 60.0
        c.update({"hours": m["hours"], "pieces": m["pieces"], "good": m["good"], "earned": m["earned_min"],
                  "avail": m["operator_min"], "ideal": ideal, "planned": planned, "down": dmin,
                  "down_cl": min(dmin, planned), "workers": workers, "wasted": dmin * idle_heads})
        for rs, mins in c["down_by"].items():
            a = reasons.setdefault(rs, {"reason": rs, "minutes": 0.0, "wasted_min": 0.0})
            a["minutes"] += mins
            a["wasted_min"] += mins * idle_heads

    allc = list(cells.values())
    total = _agg(allc, lab, ovh)
    qc = _quality(conn, d1, d2) if not line_id else {}
    qm = _qmetrics(list(qc.values()))
    total["dhu"] = qm["dhu"] if qm else None
    total["rft"] = qm["rft"] if qm else total["good_pct"]
    total["rft_source"] = "qc" if qm else ("mes" if total["good_pct"] is not None else None)
    otd = _otd(conn, d1, d2) if not line_id else {"otd": None, "due": 0, "on_time": 0, "late": []}
    total["otd"] = otd["otd"]

    per_line = []
    by_line = {}
    for c in allc:
        by_line.setdefault(c["line_id"], []).append(c)
    for lid, cs in by_line.items():
        ln = lines.get(lid) or {}
        a = _agg(cs, lab, ovh)
        a.update({"line_id": lid, "name": ln.get("name") or ("Line %s" % lid),
                  "factory": ln.get("factory") or ""})
        a["rft"] = a["good_pct"]
        per_line.append(a)
    per_line.sort(key=lambda x: x["name"])

    factories = []
    by_fac = {}
    for c in allc:
        by_fac.setdefault((lines.get(c["line_id"]) or {}).get("factory") or "", []).append(c)
    if len(by_fac) > 1 or any(by_fac):
        for f, cs in sorted(by_fac.items()):
            a = _agg(cs, lab, ovh)
            a["factory"] = f
            factories.append(a)

    series = []
    by_day = {}
    for c in allc:
        by_day.setdefault(c["day"], []).append(c)
    n = (d2 - d1).days + 1
    for i in range(n):
        day = str(d1 + timedelta(days=i))
        a = _agg(by_day.get(day, []), lab, ovh)
        q = _qmetrics([qc[day]]) if day in qc else None
        series.append({"day": day, "pieces": a["pieces"], "efficiency": a["efficiency"], "oee": a["oee"],
                       "downtime_min": a["downtime_min"], "dhu": q["dhu"] if q else None})

    rs = sorted(reasons.values(), key=lambda x: -x["minutes"])
    for r in rs:
        r["minutes"] = round(r["minutes"], 1)
        r["cost"] = round(r["wasted_min"] * lab, 2) if lab > 0 else None
        r["wasted_min"] = round(r["wasted_min"], 1)
    cost_by_reason = {r["reason"]: r.pop("cost") for r in rs}
    return {"d1": s1, "d2": s2, "period_days": n, "line_id": line_id, "total": total, "lines": per_line,
            "factories": factories, "series": series, "reasons": rs, "cost_by_reason": cost_by_reason,
            "otd": otd, "qc_units": qm["units"] if qm else 0, "labour_set": lab > 0,
            "cost_set": (lab + ovh) > 0, "smv_differs": smv_differs}


# ============================================================ snapshots
def snapshot_day(conn, day):
    """Idempotent: replace the day's snapshot rows (factory + each line) in one transaction."""
    data = compute(conn, day, day)
    rows = [(None, data["total"])] + [(ln["line_id"], ln) for ln in data["lines"]]
    now = core.now_utc()
    conn.execute("DELETE FROM gio_plan_kpi_daily WHERE work_date=?", (str(day),))
    for lid, k in rows:
        for kpi in SNAP_KPIS:
            v = k.get(kpi)
            if v is None or isinstance(v, str):
                continue
            conn.execute("INSERT INTO gio_plan_kpi_daily (work_date, line_id, kpi, value, created_at) "
                         "VALUES (?,?,?,?,?)", (str(day), lid, kpi, float(v), now))
    conn.commit()
    return len(rows)


def snapshot_missing(conn, upto=None, back=7):
    """Snapshot each of the last `back` complete days that has no snapshot yet."""
    t = upto or today()
    have = {str(r["work_date"])[:10] for r in _rows(
        conn, "SELECT DISTINCT work_date FROM gio_plan_kpi_daily WHERE work_date>=? AND work_date<?",
        (str(t - timedelta(days=back)), str(t)))}
    done = 0
    for i in range(back, 0, -1):
        d = t - timedelta(days=i)
        if str(d) not in have:
            snapshot_day(conn, d)
            done += 1
    return done


def snapshots(conn, day, line_id=None):
    q = "SELECT kpi, value FROM gio_plan_kpi_daily WHERE work_date=? AND "
    q += "line_id=?" if line_id else "line_id IS NULL"
    args = (str(day), line_id) if line_id else (str(day),)
    return {r["kpi"]: r["value"] for r in _rows(conn, q, args)}


def kpi_drops(conn):
    """Factory KPIs that got >DROP_PCT worse yesterday vs the day before (from snapshots)."""
    y = today() - timedelta(days=1)
    a, b = snapshots(conn, y - timedelta(days=1)), snapshots(conn, y)
    if not (a.get("has_data") and b.get("has_data")):
        return []
    out = []
    for k in DROP_KPIS:
        old, new = a.get(k), b.get(k)
        if old is None or new is None or old == 0:
            continue
        ch = (new - old) / abs(old) * 100.0
        worse = -ch * KPI_DIR[k]
        if worse > DROP_PCT:
            out.append({"kpi": k, "old": round(old, 1), "new": round(new, 1), "change_pct": round(ch, 1),
                        "worse_pct": round(worse, 1), "day": str(y)})
    return out


# ============================================================ baselines + impact
def create_baseline(conn, name, d1, d2, line_id, user, notes=None):
    name = core.clean(name, 120)
    if not name:
        return False, "gio.plan.err.name"
    if not d1 or not d2 or d1 > d2 or (d2 - d1).days >= MAX_SPAN_DAYS:
        return False, "gio.plan.err.period"
    if d2 >= today():
        return False, "gio.plan.err.baseline_past"
    if line_id and not core.line(conn, line_id):
        return False, "gio.err.no_line"
    data = compute(conn, d1, d2, line_id)
    t = data["total"]
    if not t["has_data"]:
        return False, "gio.plan.err.no_data"
    kpis = {k: t.get(k) for k in set(IMPACT_KPIS) | {"pieces", "earned_min", "days", "has_data", "good_pct",
                                                    "downtime_min", "wasted_cost"}}
    cur = conn.execute("INSERT INTO gio_plan_baselines (name, line_id, date_from, date_to, kpis_json, "
                       "days_with_data, period_days, notes, created_by, created_at, voided) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (name, line_id, str(d1), str(d2), json.dumps(kpis), t["days"], data["period_days"],
                        core.clean(notes, 500) or None, user, core.now_utc(), 0))
    conn.commit()
    return True, cur.lastrowid


def void_baseline(conn, bid, user):
    r = conn.execute("SELECT id, voided FROM gio_plan_baselines WHERE id=?", (bid,)).fetchone()
    if not r or r["voided"]:
        return False, "gio.plan.err.not_found"
    conn.execute("UPDATE gio_plan_baselines SET voided=1, voided_by=?, voided_at=? WHERE id=?",
                 (user, core.now_utc(), bid))
    conn.commit()
    return True, "gio.plan.msg.voided"


def baselines(conn):
    out = _rows(conn, "SELECT * FROM gio_plan_baselines WHERE COALESCE(voided,0)=0 ORDER BY id DESC")
    for b in out:
        try:
            b["kpis"] = json.loads(b["kpis_json"] or "{}")
        except ValueError:
            b["kpis"] = {}
    return out


def impact(conn, baseline, d1, d2):
    """Baseline (frozen) vs the current period, per KPI: delta, %, better/worse."""
    cur = compute(conn, d1, d2, baseline.get("line_id"))
    t = cur["total"]
    rows = []
    for k in IMPACT_KPIS:
        before, after = baseline["kpis"].get(k), t.get(k)
        row = {"kpi": k, "before": before, "after": after, "delta": None, "pct": None, "verdict": "na"}
        if before is not None and after is not None:
            row["delta"] = round(after - before, 3 if k == "cpm" else 1)
            row["pct"] = round((after - before) / abs(before) * 100, 1) if before else None
            better = (after - before) * KPI_DIR[k]
            row["verdict"] = "better" if better > 0 else ("worse" if better < 0 else "same")
        rows.append(row)
    cov_b = (baseline.get("days_with_data") or 0, baseline.get("period_days") or 0)
    cov_a = (t["days"], cur["period_days"])
    return {"rows": rows, "current": cur, "cov_before": cov_b, "cov_after": cov_a,
            "thin": any(p and d / p < 0.5 for d, p in (cov_b, cov_a))}


# ============================================================ order -> schedule
def _order_map(conn, ids):
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    return {r["id"]: r for r in _rows(conn, "SELECT id, order_no, buyer, style_ref, style_name, qty, ship_date, "
                                             "status FROM ord_orders WHERE id IN (%s)" % ",".join("?" * len(ids)),
                                       ids)}


def schedulable(conn):
    """Open orders with quantity not yet on any line, soonest ship date first."""
    from app.planning import services as pl
    from app.services.smv import resolve, sources_for_orders
    orders = pl.list_orders()
    planned = {}
    for a in pl.list_allocations():
        planned[a["order_id"]] = planned.get(a["order_id"], 0.0) + float(a["qty"] or 0)
    srcs = sources_for_orders(conn, [o["id"] for o in orders])
    out = []
    for o in orders:
        left = round(float(o["qty"] or 0) - planned.get(o["id"], 0.0), 2)
        if left <= 0:
            continue
        o["planned_qty"] = round(planned.get(o["id"], 0.0), 2)
        o["unplanned_qty"] = left
        o["smv_use"] = (o.get("smv") if (o.get("smv") or 0) > 0 else resolve(srcs.get(o["id"], []))["smv"])
        out.append(o)
    return out


def _first_free(cells, cap, start):
    for c in cells:
        if c["date"] >= str(start) and cap > 0 and c["minutes"] < cap * 0.9:
            return c["date"]
    return str(start)


_STATUS_RANK = {"on_time": 0, "at_risk": 1, "no_ship_date": 2, "late": 3}


def propose_schedule(conn, order_id, qty=None, start=None):
    """Rank every active line for an order: earliest free day, projected finish, overloads."""
    from app.planning import services as pl
    o = next((x for x in schedulable(conn) if x["id"] == order_id), None)
    if not o:
        return {"ok": False, "error_key": "gio.plan.err.order_planned"}
    if not o["smv_use"]:
        return {"ok": False, "error_key": "gio.plan.err.no_smv", "order": o}
    q = qty if qty and qty <= o["unplanned_qty"] else o["unplanned_qty"]
    st = start or today()
    plines = [ln for ln in pl.list_lines(active_only=True) if ln["capacity"] > 0]
    sew = [ln for ln in plines if "sew" in (ln.get("section") or "").lower()]
    plines = sew or plines
    b = pl.board(60)
    cells_of = {g["line"]["id"]: g["cells"] for g in b["grid"]}
    opts = []
    for ln in plines:
        s = _first_free(cells_of.get(ln["id"], []), ln["capacity"], st)
        w = pl.what_if(order_id, ln["id"], s, q, o["smv_use"])
        if not w.get("ok"):
            continue
        opts.append({"pline_id": ln["id"], "name": ln["name"], "code": ln.get("code"),
                     "section": ln.get("section"), "operators": ln.get("operators"),
                     "working_minutes": ln.get("working_minutes"), "efficiency_pct": ln.get("efficiency_pct"),
                     "measured_eff": ln.get("measured_efficiency"), "capacity": ln["capacity"],
                     "start": w["start"], "finish": w["finish"], "days": w["days"], "status": w["status"],
                     "days_late": w["days_late"], "peak_pct": w["peak_pct"], "overload_days": w["overload_days"]})
    opts.sort(key=lambda x: (_STATUS_RANK.get(x["status"], 9), x["overload_days"], x["finish"], x["start"]))
    return {"ok": True, "order": o, "qty": q, "start": str(st), "options": opts,
            "best": opts[0] if opts else None}


_PLN_ERR = {"bad_qty": "gio.plan.err.qty", "line_not_found": "gio.plan.err.line", "order_not_found":
            "gio.plan.err.order", "no_smv": "gio.plan.err.no_smv", "no_capacity": "gio.plan.err.no_capacity",
            "unplannable": "gio.plan.err.unplannable", "duplicate": "gio.plan.err.duplicate"}


def confirm_schedule(conn, order_id, pline_id, qty, start, user):
    from app.planning import services as pl
    o = next((x for x in schedulable(conn) if x["id"] == order_id), None)
    if not o:
        return False, "gio.plan.err.order_planned"
    if qty > o["unplanned_qty"] + 0.001:
        return False, "gio.plan.err.qty_over"
    if not o["smv_use"]:
        return False, "gio.plan.err.no_smv"
    if not any(ln["id"] == pline_id and ln["capacity"] > 0 for ln in pl.list_lines(active_only=True)):
        return False, "gio.plan.err.line"      # retired / zero-capacity line: never load work onto it
    conn.commit()        # SQLite: planning writes on its own connection
    ok, res = pl.create_allocation({"order_id": order_id, "pline_id": pline_id, "qty": qty,
                                    "start_date": str(start), "smv": o["smv_use"],
                                    "notes": "Garments IO schedule"}, {"username": user})
    if not ok:
        return False, _PLN_ERR.get(res, "gio.plan.err.plan_failed")
    return True, "gio.plan.msg.scheduled"


def gantt(conn, days=21):
    """Planning's load board (lines x days) plus the allocation bars on it, conflicts flagged."""
    from app.planning import services as pl
    b = pl.board(days)
    t0 = date.fromisoformat(b["dates"][0])
    last = len(b["dates"]) - 1
    allocs = pl.list_allocations()
    om = _order_map(conn, [a["order_id"] for a in allocs])
    bars = {}
    for a in allocs:
        s, e = parse_date(a["start_date"]), parse_date(a["end_date"]) or parse_date(a["start_date"])
        if not s or e < t0 or (s - t0).days > last:
            continue
        o = om.get(a["order_id"]) or {}
        ship = parse_date(o.get("ship_date"))
        bars.setdefault(a["pline_id"], []).append({
            "id": a["id"], "order_id": a["order_id"], "order_no": o.get("order_no") or "#%s" % a["order_id"],
            "qty": a["qty"], "start": str(s), "end": str(e), "c1": max(0, (s - t0).days),
            "c2": min(last, (e - t0).days), "late": bool(ship and e > ship)})
    for g in b["grid"]:
        g["bars"] = bars.get(g["line"]["id"], [])
        g["over_days"] = sum(1 for c in g["cells"] if c["over"])
    return b


# ============================================================ disruption -> proposals
def _alloc_active(conn, t):
    return _rows(conn, "SELECT a.id, a.order_id, a.pline_id, a.qty, a.smv, a.start_date, a.end_date, a.status, "
                       "l.name AS line_name, l.line_id AS prod_line_id, l.section, l.operators, "
                       "l.working_minutes, l.efficiency_pct FROM pln_allocations a "
                       "JOIN pln_lines l ON l.id=a.pline_id WHERE a.status <> 'cancelled' "
                       "AND a.start_date<=? AND (a.end_date IS NULL OR a.end_date>=?)",
                 (str(t), str(t - timedelta(days=7))))


def _free_minutes(grid_by_id, pline_id, t, until):
    g = grid_by_id.get(pline_id)
    if not g or g["capacity"] <= 0:
        return 0.0
    return sum(max(g["capacity"] - c["minutes"], 0.0) for c in g["cells"] if str(t) <= c["date"] <= str(until))


def _build(a, act, ratio, t, alt_lines, grid_by_id, facts):
    """The three fixes for one allocation running at `ratio` of its planned pace.
    None when the plan still finishes on time at that pace."""
    from app.planning import services as pl
    cap = pl.daily_capacity_minutes(a)
    smv = float(a["smv"] or 0)
    qty = float(a["qty"] or 0)
    old_end = parse_date(a["end_date"])
    if cap <= 0 or smv <= 0 or not old_end:
        return None
    produced = float((act or {}).get("good") or 0)
    remaining = max(qty - produced, 0.0)
    if remaining <= 0:
        return None
    rem_min = pl.required_minutes(remaining, smv)
    ratio = min(max(ratio, 0.3), 1.0)
    eff_cap = cap * ratio
    new_end = parse_date(pl.plan_end_date(t, rem_min, eff_cap))
    if not new_end or new_end <= old_end:
        return None
    slip = (new_end - old_end).days
    days_left = max((old_end - t).days + 1, 1)
    deficit = max(rem_min - eff_cap * days_left, 0.0)
    ops = max(float(a["operators"] or 0), 1.0)
    eff = max(float(a["efficiency_pct"] or 0), 1.0) / 100.0
    ot = deficit / (ops * eff * days_left) / 60.0
    move_qty = int(math.ceil(deficit / smv)) if smv else 0
    move_qty = min(move_qty, int(remaining))
    split = None
    for ln in alt_lines:
        if ln["id"] == a["pline_id"] or ln["capacity"] <= 0:
            continue
        free = _free_minutes(grid_by_id, ln["id"], t, old_end)
        cand = {"pline_id": ln["id"], "line_name": ln["name"], "qty": move_qty, "free_min": round(free),
                "feasible": free >= move_qty * smv}
        if not split or (cand["feasible"], cand["free_min"]) > (split["feasible"], split["free_min"]):
            split = cand
    return {"remaining_qty": round(remaining), "produced_qty": round(produced), "ratio": round(ratio, 2),
            "old_end": str(old_end), "new_end": str(new_end), "slip_days": slip,
            "overtime_hours": round(ot, 1), "overtime_days": days_left, "overtime_ok": ot <= OT_MAX_HOURS,
            "split": split, "facts": facts}


def _absent_base(roster, planned_ops):
    """Heads to measure attendance against. Only the registered roster can be marked present,
    so a line with 40 planned operators but 10 on the roster is judged on those 10."""
    planned = int(planned_ops or 0)
    return min(planned, roster) if planned and roster else (planned or roster)


def _norm(s):
    return " ".join(str(s or "").split()).lower()


def _line_lookup(conn):
    """normalised line text -> production_lines.id, honouring the floor lane's aliases
    (the same map the floor overview uses for down machines)."""
    try:
        from app.gio.floor.services import line_map
        return line_map(conn)
    except Exception:
        conn.rollback()
        return {_norm(ln["name"]): ln["id"] for ln in core.lines(conn, active_only=False)}


def _close_stale(conn, who):
    """Open proposals whose allocation was cancelled (re-planned here or in planning) are
    closed with who/when, so they neither linger in My work nor block a fresh proposal."""
    try:
        conn.execute("UPDATE gio_plan_proposals SET status='dismissed', decision_note=?, decided_by=?, "
                     "decided_at=? WHERE status='open' AND allocation_id IN "
                     "(SELECT id FROM pln_allocations WHERE status='cancelled')",
                     ("Superseded: the allocation was re-planned", who, core.now_utc()))
        conn.commit()
    except Exception:
        conn.rollback()


def detect(conn, user="system"):
    """Find lines behind plan, machines down > 2 h and absenteeism; open one proposal per
    (kind, allocation) per day and bell the planners once. Returns the new proposal ids."""
    from app.planning import services as pl
    t = today()
    _close_stale(conn, user)
    allocs = _alloc_active(conn, t)
    if not allocs:
        return []
    by_name = _line_lookup(conn)
    oids = list({a["order_id"] for a in allocs})
    mes = _rows(conn, "SELECT work_date, actual_qty, reject_qty, operators, smv, order_id, line_id "
                      "FROM mes_hourly WHERE order_id IN (%s) AND work_date>=?" % ",".join("?" * len(oids)),
                oids + [min(str(a["start_date"]) for a in allocs)])
    # machines down longer than DOWN_HOURS, per production line
    from app.maintenance.mes_bridge import down_machines
    dm = down_machines()
    tids = [m["ticket_id"] for m in dm if m.get("ticket_id")]
    since = {}
    if tids:
        for r in _rows(conn, "SELECT id, created_at FROM mnt_tickets WHERE id IN (%s)" % ",".join("?" * len(tids)),
                       tids):
            since[r["id"]] = r["created_at"]
    now = core.now_utc()
    down_by_line = {}
    for m in dm:
        lid = by_name.get(_norm(m.get("line_name"))) or by_name.get(_norm(m.get("line_no")))
        st = since.get(m.get("ticket_id"))
        if not lid or not st:
            continue
        try:
            from datetime import datetime
            hrs = (datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
                   - datetime.strptime(str(st)[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600.0
        except ValueError:
            continue
        if hrs > DOWN_HOURS:
            d = down_by_line.setdefault(lid, {"machines": [], "hours": 0.0})
            d["machines"].append(m.get("code") or m.get("name"))
            d["hours"] = max(d["hours"], round(hrs, 1))
    # attendance today on each line roster (only where attendance is actually kept today)
    present_by_line = {}
    for lid in {a["prod_line_id"] for a in allocs if a["prod_line_id"]}:
        ids = [o["employee_id"] for o in core.line_operators(conn, lid)]
        if not ids:
            continue
        marks = _rows(conn, "SELECT COUNT(*) AS c FROM ppl_attendance WHERE work_date=? AND employee_id IN (%s)"
                      % ",".join("?" * len(ids)), [str(t)] + ids)
        if marks and marks[0]["c"]:
            present_by_line[lid] = (len(core.present_today(conn, ids, str(t))), len(ids))
    plines = pl.list_lines(active_only=True)
    grid_by_id = {g["line"]["id"]: g for g in pl.board(60)["grid"]}
    om = _order_map(conn, oids)

    found = []
    for a in allocs:
        plid = a["prod_line_id"]
        rows = [r for r in mes if r["order_id"] == a["order_id"] and plid and r["line_id"] == plid
                and str(r["work_date"]) >= str(a["start_date"])]
        act = pl.measured(rows)
        vs = pl.plan_vs_actual({}, [a], act, t)
        same = [ln for ln in plines if (ln.get("section") or "") == (a.get("section") or "")] or plines
        o = om.get(a["order_id"]) or {}
        label = o.get("order_no") or "#%s" % a["order_id"]
        if vs["status"] != "no_actuals" and vs["expected_qty"] > 0:
            gap = (vs["expected_qty"] - vs["produced_qty"]) / vs["expected_qty"] * 100.0
            if gap > BEHIND_PCT:
                p = _build(a, act, vs["produced_qty"] / vs["expected_qty"], t, same, grid_by_id,
                           {"expected": vs["expected_qty"], "produced": vs["produced_qty"], "behind_pct": round(gap, 1)})
                if p:
                    found.append(("behind", a, p, "%s is %s%% behind plan on %s (%s of %s pcs expected)" % (
                        a["line_name"], round(gap), label, int(vs["produced_qty"]), int(vs["expected_qty"]))))
        if plid in down_by_line:
            d = down_by_line[plid]
            ops = max(float(a["operators"] or 0), 1.0)
            p = _build(a, act, 1 - len(d["machines"]) / ops, t, same, grid_by_id,
                       {"machines": d["machines"][:8], "count": len(d["machines"]), "hours": d["hours"]})
            if p:
                found.append(("machine_down", a, p, "%s: %d machine(s) down for %.1f h while running %s" % (
                    a["line_name"], len(d["machines"]), d["hours"], label)))
        if plid in present_by_line:
            present, roster = present_by_line[plid]
            planned = _absent_base(roster, a["operators"])
            if planned and present < planned * ABSENT_PRESENT_PCT / 100.0:
                p = _build(a, act, present / planned, t, same, grid_by_id,
                           {"present": present, "planned": planned})
                if p:
                    found.append(("absenteeism", a, p, "%s: %d of %d operators present while running %s" % (
                        a["line_name"], present, planned, label)))

    new_ids = []
    for kind, a, p, reason in found:
        if _rows(conn, "SELECT id FROM gio_plan_proposals WHERE kind=? AND order_id=? AND pline_id=? "
                       "AND (status='open' OR work_date=?)", (kind, a["order_id"], a["pline_id"], str(t))):
            continue
        cur = conn.execute(
            "INSERT INTO gio_plan_proposals (work_date, kind, line_id, pline_id, allocation_id, order_id, reason, "
            "proposal_json, status, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(t), kind, a["prod_line_id"], a["pline_id"], a["id"], a["order_id"], reason[:300],
             json.dumps(p), "open", user, core.now_utc()))
        pid = cur.lastrowid
        conn.commit()          # keep the proposal even if the bell insert has to roll back
        new_ids.append(pid)
        core.bell(conn, "gio:plan:proposal:%s:%s:%s" % (kind, a["id"], t), "warning",
                  "Re-plan needed: %s" % a["line_name"], reason, "/gio/plan/proposals#p%s" % pid)
    conn.commit()
    return new_ids


def proposals(conn, status="open", limit=100):
    if status == "open":
        rows = _rows(conn, "SELECT * FROM gio_plan_proposals WHERE status='open' ORDER BY id DESC LIMIT ?", (limit,))
    else:
        rows = _rows(conn, "SELECT * FROM gio_plan_proposals WHERE status<>'open' ORDER BY id DESC LIMIT ?",
                     (limit,))
    om = _order_map(conn, [r["order_id"] for r in rows])
    for r in rows:
        for k in ("proposal_json", "prev_json", "result_json"):
            try:
                r[k[:-5]] = json.loads(r[k] or "null")
            except ValueError:
                r[k[:-5]] = None
        r["order"] = om.get(r["order_id"]) or {}
    return rows


def alt_lines(pline_id):
    from app.planning import services as pl
    return [ln for ln in pl.list_lines(active_only=True) if ln["id"] != pline_id and ln["capacity"] > 0]


def apply_proposal(conn, pid, decision, user, move_qty=None, target_pline=None, note=None):
    """Apply one fix through planning.services. The replaced allocation is stored in
    prev_json; a failed second write undoes the first so the plan is never half-changed."""
    from app.planning import services as pl
    if decision not in DECISIONS:
        return False, "gio.err.bad_value"
    p = conn.execute("SELECT * FROM gio_plan_proposals WHERE id=?", (pid,)).fetchone()
    if not p or p["status"] != "open":
        return False, "gio.plan.err.not_open"
    p = dict(p)
    a = conn.execute("SELECT * FROM pln_allocations WHERE id=?", (p["allocation_id"],)).fetchone()
    if not a or a["status"] == "cancelled":
        return False, "gio.plan.err.alloc_gone"
    a = dict(a)
    try:
        pj = json.loads(p["proposal_json"] or "{}")
    except ValueError:
        pj = {}
    result = {}
    base = {"order_id": a["order_id"], "smv": a["smv"], "notes": "Garments IO re-plan #%s" % pid}
    conn.commit()
    if decision == "extend":
        slip = int(pj.get("slip_days") or 0)
        s = parse_date(a["start_date"])
        if slip < 1 or not s:
            return False, "gio.plan.err.nothing_to_extend"
        ok, nid = pl.create_allocation({**base, "pline_id": a["pline_id"], "qty": a["qty"],
                                        "start_date": str(s + timedelta(days=slip))}, {"username": user})
        if not ok:
            return False, _PLN_ERR.get(nid, "gio.plan.err.plan_failed")
        pl.delete_allocation(a["id"])
        result = {"new_allocations": [nid], "cancelled": [a["id"]], "slip_days": slip}
    elif decision == "split":
        qty = float(a["qty"] or 0)
        if not move_qty or move_qty <= 0 or move_qty > qty:
            return False, "gio.plan.err.qty"
        tgt = next((ln for ln in alt_lines(a["pline_id"]) if ln["id"] == target_pline), None)
        if not tgt:
            return False, "gio.plan.err.line"
        ok, nb = pl.create_allocation({**base, "pline_id": tgt["id"], "qty": move_qty,
                                       "start_date": str(today())}, {"username": user})
        if not ok:
            return False, _PLN_ERR.get(nb, "gio.plan.err.plan_failed")
        new = [nb]
        keep = round(qty - move_qty, 2)
        if keep > 0:
            ok, na = pl.create_allocation({**base, "pline_id": a["pline_id"], "qty": keep,
                                           "start_date": a["start_date"]}, {"username": user})
            if not ok:
                pl.delete_allocation(nb)
                return False, _PLN_ERR.get(na, "gio.plan.err.plan_failed")
            new.append(na)
        pl.delete_allocation(a["id"])
        result = {"new_allocations": new, "cancelled": [a["id"]], "moved_qty": move_qty,
                  "to_pline_id": tgt["id"], "to_line": tgt["name"]}
    else:
        hrs = float(pj.get("overtime_hours") or 0)
        result = {"overtime_hours": hrs, "overtime_days": pj.get("overtime_days")}
        if p["line_id"]:
            core.bell_line(conn, p["line_id"], "gio:plan:ot:%s" % pid, "info",
                           "Overtime approved: %s h per operator" % hrs,
                           "%s h overtime per operator per day for %s day(s) to hold the plan." % (
                               hrs, pj.get("overtime_days")), "/gio/plan/proposals#p%s" % pid)
    conn.execute("UPDATE gio_plan_proposals SET status='applied', decision=?, decision_note=?, prev_json=?, "
                 "result_json=?, decided_by=?, decided_at=? WHERE id=? AND status='open'",
                 (decision, core.clean(note, 300) or None, json.dumps(a, default=str), json.dumps(result),
                  user, core.now_utc(), pid))
    conn.commit()
    _close_stale(conn, user)
    return True, "gio.plan.msg.applied"


def dismiss_proposal(conn, pid, note, user):
    note = core.clean(note, 300)
    if len(note) < 3:
        return False, "gio.plan.err.reason"
    p = conn.execute("SELECT status FROM gio_plan_proposals WHERE id=?", (pid,)).fetchone()
    if not p or p["status"] != "open":
        return False, "gio.plan.err.not_open"
    conn.execute("UPDATE gio_plan_proposals SET status='dismissed', decision_note=?, decided_by=?, decided_at=? "
                 "WHERE id=? AND status='open'", (note, user, core.now_utc(), pid))
    conn.commit()
    return True, "gio.plan.msg.dismissed"


# ============================================================ operator scorecard
def weights(conn):
    w = {"eff": core.setting(conn, "score_w_eff", 40.0), "quality": core.setting(conn, "score_w_quality", 30.0),
         "att": core.setting(conn, "score_w_att", 20.0), "skill": core.setting(conn, "score_w_skill", 10.0)}
    return {k: max(0.0, float(v or 0)) for k, v in w.items()}


def save_weights(conn, form, user):
    vals = {}
    for k in ("eff", "quality", "att", "skill"):
        v = core.as_float(form.get(k), 0, 100)
        if v is None:
            return False, "gio.err.bad_value"
        vals[k] = v
    if sum(vals.values()) <= 0:
        return False, "gio.plan.err.weights"
    for k, v in vals.items():
        core.set_setting(conn, "score_w_" + k, v, user)
    conn.commit()
    return True, "gio.msg.saved"


def balanced_score(parts, w):
    """Weighted mean of the components that exist (missing ones drop out, weights renormalise)."""
    num = den = 0.0
    for k, v in parts.items():
        if v is None or w.get(k, 0) <= 0:
            continue
        num += v * w[k]
        den += w[k]
    return round(num / den) if den else None


def minutes_worked(wd, worked_hours=None):
    """The one minutes-worked rule for an operator-day (scorecard and assistant): today = shift
    minutes elapsed so far (capped by attendance hours when set); a closed day = attendance
    worked hours, else the full shift."""
    from app.mes.constants import HOUR_SLOTS
    wh = float(worked_hours or 0) * 60.0
    if str(wd)[:10] == core.work_date():
        start, end = int(HOUR_SLOTS[0][:2]), int(HOUR_SLOTS[-1].split("-")[1][:2])
        now = core.local_now()
        el = max(0, (min(max(now.hour, start), end) - start) * 60 + (now.minute if start <= now.hour < end else 0))
        return float(min(el, wh) if wh > 0 else el)
    return wh if wh > 0 else float(SHIFT_MIN)


def _board_quality(conn, s1, s2):
    """{employee_id: {checked, defects, dhu, score}} over the window: the quality lane's
    operator_quality() (board()'s operator rows over a range, fixed number of queries)."""
    try:
        from app.gio.quality.services import operator_quality
        return operator_quality(conn, s1, s2)
    except Exception:          # no quality lane / tables yet
        conn.rollback()
        return {}


def scorecard(conn, d1, d2, line_id=None):
    from app.people.services import compute_incentive, incentive_summary
    s1, s2 = str(d1), str(d2)
    ops = _rows(conn, "SELECT o.employee_id, o.line_id, o.station, o.badge, e.employee_code, e.employee_name "
                      "FROM gio_operators o JOIN prob_employees e ON e.id=o.employee_id WHERE o.active=1 "
                      "ORDER BY o.line_id, o.station, e.employee_name")
    if line_id:
        ops = [o for o in ops if o["line_id"] == line_id]
    ids = {o["employee_id"] for o in ops}
    scans = _rows(conn, "SELECT s.employee_id, s.work_date, s.result, SUM(s.qty) AS q, "
                        "SUM(s.qty * COALESCE(p.smv,0)) AS em FROM gio_scans s LEFT JOIN pln_ops p ON p.id=s.op_id "
                        "WHERE COALESCE(s.voided,0)=0 AND s.work_date>=? AND s.work_date<=? "
                        "GROUP BY s.employee_id, s.work_date, s.result", (s1, s2))
    # piece-rate rows the capture lane posted ARE those scans (posted or not yet, the scan counts);
    # only rows entered outside Garments IO are added on top. A scan-feeder row is skipped by its
    # author too: its link may still be pending (pr_id NULL) or orphaned
    from app.gio.capture.services import SCAN_BY
    pr_sql = ("SELECT employee_id, work_date, SUM(pieces) AS pcs, SUM(earned_minutes) AS em, "
              "SUM(minutes_worked) AS mw FROM ppl_piece_rate r WHERE work_date>=? AND work_date<=? "
              "AND COALESCE(r.created_by, '') <> ? %s GROUP BY employee_id, work_date")
    try:
        pr = [dict(x) for x in conn.execute(pr_sql % "AND NOT EXISTS (SELECT 1 FROM gio_capture_pr_links k "
                                                     "WHERE k.pr_id = r.id)", (s1, s2, SCAN_BY)).fetchall()]
    except Exception:          # no capture lane: nothing was posted from scans
        conn.rollback()
        pr = _rows(conn, pr_sql % "", (s1, s2, SCAN_BY))
    att = _rows(conn, "SELECT employee_id, work_date, status, worked_hours FROM ppl_attendance "
                      "WHERE work_date>=? AND work_date<=?", (s1, s2))
    skills = {r["employee_id"]: int(r["c"] or 0) for r in _rows(
        conn, "SELECT employee_id, COUNT(*) AS c FROM ppl_skills WHERE COALESCE(level,0)>=2 GROUP BY employee_id")}
    # QC checks from the quality lane: its board() is the operator DHU/score of record.
    # Preferred over scan rework/reject results.
    bq = _board_quality(conn, s1, s2)
    recorded = {r["employee_id"]: r for r in incentive_summary(s1, s2)["rows"]}
    w = weights(conn)
    alert = core.setting(conn, "operator_dhu_alert") or 10.0

    day = {}            # (emp, day) -> {em, pcs, mw, src}
    qual = {}           # emp -> [processed, defective]
    for r in scans:
        e = r["employee_id"]
        if e not in ids:
            continue
        q = float(r["q"] or 0)
        qa = qual.setdefault(e, [0.0, 0.0])
        if r["result"] in PROCESSED_RESULTS:     # a rework is the same piece again, not another one
            qa[0] += q
        if r["result"] in ("rework", "reject"):
            qa[1] += q
        d = day.setdefault((e, str(r["work_date"])[:10]), {"em": 0.0, "pcs": 0.0, "mw": 0.0, "src": "scan"})
        if r["result"] in OUTPUT_RESULTS:
            d["em"] += float(r["em"] or 0)
            d["pcs"] += q
    for r in pr:
        if r["employee_id"] in ids:
            d = day.setdefault((r["employee_id"], str(r["work_date"])[:10]),
                               {"em": 0.0, "pcs": 0.0, "mw": 0.0, "src": "piece_rate"})
            d["em"] += float(r["em"] or 0)
            d["pcs"] += float(r["pcs"] or 0)
            d["mw"] += float(r["mw"] or 0)
    attd = {}
    for r in att:
        if r["employee_id"] not in ids:
            continue
        k = (r["employee_id"], str(r["work_date"])[:10])
        attd[k] = r
        a = attd.setdefault(("sum", r["employee_id"]), {"present": 0, "absent": 0})
        if r["status"] in ("present", "late"):
            a["present"] += 1
        elif r["status"] == "absent":
            a["absent"] += 1
    tot = {}            # emp -> [earned, worked, pieces, days]
    for (e, dd), d in day.items():
        if d["src"] == "scan":      # one rule with the assistant (minutes_worked)
            d["mw"] = minutes_worked(dd, (attd.get((e, dd)) or {}).get("worked_hours"))
        t = tot.setdefault(e, [0.0, 0.0, 0.0, 0])
        t[0] += d["em"]
        t[1] += d["mw"]
        t[2] += d["pcs"]
        t[3] += 1

    out = []
    for o in ops:
        e = o["employee_id"]
        em, mw, pcs, days = tot.get(e, [0.0, 0.0, 0.0, 0])
        eff = round(em / mw * 100, 1) if mw >= MIN_WORKED else None
        b = bq.get(e)
        if b and b["checked"]:
            dhu, dhu_src, qscore = b["dhu"], "qc", b["score"]
        else:
            q = qual.get(e)
            dhu, dhu_src = (round(q[1] / q[0] * 100, 1), "scan") if q and q[0] > 0 else (None, None)
            qscore = None if dhu is None else max(0.0, 100.0 - 5.0 * dhu)    # board()'s score formula
        a = attd.get(("sum", e))
        att_pct = round(a["present"] / (a["present"] + a["absent"]) * 100, 1) if a and (a["present"] + a["absent"]) else None
        sk = skills.get(e, 0)
        parts = {"eff": None if eff is None else min(eff, 100.0),
                 "quality": qscore,
                 "att": att_pct, "skill": min(sk, 5) / 5.0 * 100.0}
        inc = compute_incentive(em, 1, mw) if mw >= MIN_WORKED else None
        rec = recorded.get(e)
        out.append({**o, "earned_min": round(em, 1), "minutes_worked": round(mw), "pieces": int(pcs), "days": days,
                    "efficiency": eff, "dhu": dhu, "dhu_source": dhu_src, "attendance": att_pct, "skills": sk,
                    "parts": {k: (None if v is None else round(v)) for k, v in parts.items()},
                    "score": balanced_score(parts, w), "incentive": inc["incentive"] if inc else None,
                    "incentive_recorded": rec["incentive"] if rec else None})
    out.sort(key=lambda x: (x["score"] is None, -(x["score"] or 0), x["employee_name"] or ""))
    from app.people.constants import DEFAULT_RATE_PER_MINUTE, INCENTIVE_THRESHOLD_PCT
    return {"rows": out, "weights": w, "dhu_alert": alert, "rate": DEFAULT_RATE_PER_MINUTE,
            "threshold": INCENTIVE_THRESHOLD_PCT, "d1": s1, "d2": s2}


def _cell(v):
    s = "" if v is None else v
    if isinstance(s, str) and s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s     # CSV formula injection guard
    return s


def scorecard_csv_rows(sc, with_money):
    head = ["employee_code", "employee_name", "line_id", "station", "days", "pieces", "earned_min",
            "minutes_worked", "efficiency_pct", "defects_per_100", "attendance_pct", "skills", "score"]
    if with_money:
        head += ["incentive_preview", "incentive_recorded"]
    rows = []
    for r in sc["rows"]:
        row = [r["employee_code"], r["employee_name"], r["line_id"], r["station"], r["days"], r["pieces"],
               r["earned_min"], r["minutes_worked"], r["efficiency"], r["dhu"], r["attendance"], r["skills"],
               r["score"]]
        if with_money:
            row += [r["incentive"], r["incentive_recorded"]]
        rows.append([_cell(v) for v in row])
    return head, rows


# ============================================================ hub hooks
def sweep(conn, force=False):
    t = today()
    key = core.local_now().strftime("%Y-%m-%d %H")
    if force or _LAST["snap"] != key:
        snapshot_missing(conn, t)
        snapshot_day(conn, t - timedelta(days=1))    # hours booked late for yesterday land in the drop check
        _LAST["snap"] = key
    if force or time.time() - _LAST["detect"] >= DETECT_EVERY:
        _LAST["detect"] = time.time()
        detect(conn)


def my_work(conn, user):
    from app.security import user_has_permission
    items = []
    if user_has_permission(user, "gio_plan"):
        rows = _rows(conn, "SELECT kind, reason FROM gio_plan_proposals WHERE status='open' ORDER BY id")
        if rows:
            crit = any(r["kind"] == "machine_down" for r in rows)
            items.append({"title": "Re-plan proposals waiting", "title_i18n": "gio.plan.mw.proposals",
                          "sub": rows[0]["reason"], "url": "/gio/plan/proposals",
                          "severity": "critical" if crit else "warning", "badge": len(rows)})
    if is_manager(user):
        for d in kpi_drops(conn):
            items.append({"title": "KPI got worse vs the day before", "title_i18n": "gio.plan.mw.kpi_drop",
                          "sub": "%s: %s -> %s (%s)" % (d["kpi"], d["old"], d["new"], d["day"]),
                          "url": "/gio/plan/leadership?p=7",
                          "severity": "critical" if d["worse_pct"] > 25 else "warning",
                          "badge": "%+.0f%%" % d["change_pct"]})
    return items


def search(conn, q, user):
    from app.security import user_has_permission
    q = core.clean(q, 80).lower()
    if len(q) < 2 or not user_has_permission(user, "gio_plan"):
        return []
    rows = _rows(conn, "SELECT id, kind, status, reason, work_date FROM gio_plan_proposals "
                       "WHERE LOWER(COALESCE(reason,'')) LIKE ? ORDER BY id DESC LIMIT 10", ("%" + q + "%",))
    return [{"type": "re-plan", "name": r["reason"], "sub": "%s · %s · %s" % (r["kind"], r["status"], r["work_date"]),
             "url": "/gio/plan/proposals#p%s" % r["id"]} for r in rows]

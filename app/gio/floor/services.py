"""
Garments IO / floor lane — visual management on the floor (TV screens), the
per-line rollup, and the maintenance response picture (MMS).

Reads only; the owning modules stay the record:
  output / hours / downtime  mes_hourly, mes_downtime (via app.mes.services._rollup)
  scans, bulletin            gio_scans, pln_ops (core helpers)
  quality                    the quality lane if present, else gio_scans results, else mes rejects
  machines / breakdowns      mnt_machines, mnt_tickets (stage stamps)
  packing                    the pack lane if present, else shp_cartons vs ord_orders.qty
Writes only its own tables (gio_floor_displays, gio_floor_line_alias) and bell rows.

Maintenance stage stamps used (all UTC text):
  report   = created_at
  response = first of diag_started_at / repair_started_at (technician hands on)
  work     = repair_started_at
  fix      = repair_done_at   (MTTR = work -> fix; falls back to total_downtime_min)
"""
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from app.gio import core
from app.gio.constants import OUTPUT_RESULTS, PROCESSED_RESULTS

SCREENS = ("line", "bottleneck", "quality", "machines", "packing")
LANGS = ("en", "ar", "tr")
WINDOWS = (7, 30, 90)
GROUPS = ("line", "department", "type")
DOWN_STATUSES = ("stopped", "under_maintenance", "waiting_spare", "under_testing")
CLOSED_STATUSES = ("draft", "cancelled", "rejected")           # not a breakdown at all
PARTS_STATUSES = ("spare_required", "waiting_stock", "waiting_approval", "approved_issue", "parts_issued")
SWEEP_LOOKBACK_H = 48          # a stop older than this was already handled (or is backlog): no new bell
CACHE_SEC = 15
STALE_SEC = 120
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{16,64}$")


# ---------------------------------------------------------------------- helpers
def _norm(s):
    return " ".join(str(s or "").split()).lower()


def _dt(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _mins(a, b):
    a, b = _dt(a) if isinstance(a, str) else a, _dt(b) if isinstance(b, str) else b
    if not a or not b:
        return None
    return max(0, int((b - a).total_seconds() // 60))


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def _pct(a, b):
    return round(a / b * 100.0, 1) if b else None


def _open_statuses():
    from app.maintenance.services import OPEN_TICKET_STATUSES
    return OPEN_TICKET_STATUSES


def line_map(conn):
    """normalised text -> production_lines.id: every line's own name, then the aliases."""
    return core._memo("floor_line_map", lambda: _line_map(conn))


def _line_map(conn):
    out = {_norm(r["name"]): r["id"] for r in conn.execute("SELECT id, name FROM production_lines").fetchall()}
    try:
        for r in conn.execute("SELECT alias, line_id FROM gio_floor_line_alias").fetchall():
            out[_norm(r["alias"])] = r["line_id"]
    except Exception:
        conn.rollback()
    return out


def line_names(conn):
    return core._memo("floor_line_names", lambda: {
        r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM production_lines").fetchall()})


# ============================================================ maintenance (MMS)
_T_SQL = ("SELECT t.id, t.ticket_no, t.status, t.priority, t.production_stopped, t.created_at, "
          "t.assigned_to, t.diag_started_at, t.repair_started_at, t.repair_done_at, t.closed_at, "
          "t.total_downtime_min, t.line_no AS t_line, t.department AS t_dept, t.machine_id, "
          "t.machine_code, m.code AS m_code, m.name AS m_name, m.type AS m_type, "
          "m.department AS m_dept, m.line_no AS m_line, m.status AS m_status "
          "FROM mnt_tickets t LEFT JOIN mnt_machines m ON m.id = t.machine_id "
          "WHERE t.is_active=1 AND t.status NOT IN ('draft','cancelled','rejected') ")


def _decorate(r, lmap, names, sla, now, open_st):
    d = dict(r)
    code = (d.get("t_line") or "").strip() or (d.get("m_line") or "").strip()
    d["line_code"] = code
    d["line_id"] = lmap.get(_norm(code)) if code else None
    d["line_name"] = names.get(d["line_id"]) if d["line_id"] else None
    d["dept"] = (d.get("m_dept") or d.get("t_dept") or "").strip() or None
    d["mtype"] = (d.get("m_type") or "").strip() or None
    d["code"] = d.get("m_code") or d.get("machine_code") or d.get("ticket_no")
    d["is_open"] = d["status"] in open_st
    stamps = [x for x in (_dt(d["diag_started_at"]), _dt(d["repair_started_at"])) if x]
    d["responded_at"] = min(stamps) if stamps else None
    d["response_min"] = _mins(d["created_at"], d["responded_at"]) if stamps else None
    d["waiting_min"] = _mins(d["created_at"], now) if (d["is_open"] and not stamps) else None
    rm = _mins(d["repair_started_at"], d["repair_done_at"])
    d["repair_min"] = rm if rm is not None else (int(d["total_downtime_min"] or 0) or None if d["repair_done_at"]
                                     or d["status"] == "closed" else None)
    if d["is_open"]:
        d["down_min"] = (_mins(d["created_at"], now) or 0) if d["production_stopped"] else 0
    else:
        d["down_min"] = int(d["total_downtime_min"] or 0)
    if d["response_min"] is not None:
        d["sla_state"] = "met" if d["response_min"] <= sla else "missed"
    elif d["waiting_min"] is not None:
        d["sla_state"] = "missed" if d["waiting_min"] > sla else "pending"
    else:
        d["sla_state"] = None      # closed without a response stamp: not judged
    return d


def tickets(conn, since=None, open_only=False):
    """Breakdown tickets (decorated) created since `since` (UTC text), or open ones."""
    sla = core.setting(conn, "response_sla_min")
    now = _utcnow()
    open_st = _open_statuses()
    lmap, names = line_map(conn), line_names(conn)
    sql, args = _T_SQL, []
    if open_only:
        sql += "AND t.status IN (%s) " % ",".join("?" * len(open_st))
        args += list(open_st)
    if since:
        sql += "AND t.created_at >= ? "
        args.append(since)
    try:
        rows = conn.execute(sql + "ORDER BY t.id", args).fetchall()
    except Exception:
        conn.rollback()
        return []
    return [_decorate(r, lmap, names, sla, now, open_st) for r in rows]


def _state(t):
    if t is None:
        return "no_ticket"
    if t["responded_at"] is None:
        return "waiting"
    if t["status"] == "testing":
        return "testing"
    if t["status"] in PARTS_STATUSES:
        return "parts"
    return "working"


def down_now(conn, line_id=None, old=False):
    """Machines stopped right now: open stop tickets + machines flagged down with no
    open ticket. Longest down first. No names of people, no costs.
    A stop ticket open longer than stale_down_days is 'old' (left open, nobody closed it):
    old=False -> current stops only, the ONE set every 'machines down' count uses (hub,
    overview, TV, line cards, my-work); old=True -> only those old tickets."""
    out, sla = core._memo("floor_down_now", lambda: _down_now_all(conn))
    out = [d for d in out if d["stale"] == old]
    if line_id:
        out = [d for d in out if d["line_id"] == line_id]
    return out, sla


def _down_now_all(conn):
    sla = core.setting(conn, "response_sla_min")
    days = core.setting(conn, "stale_down_days")
    out, seen = [], set()
    for t in tickets(conn, open_only=True):
        if not _is_stop(t):
            continue
        if t["machine_id"]:
            seen.add(t["machine_id"])
        mins = _mins(t["created_at"], _utcnow())
        out.append({"ticket_id": t["id"], "ticket_no": t["ticket_no"], "machine_id": t["machine_id"],
                    "code": t["code"], "name": t["m_name"], "line_id": t["line_id"],
                    "line_name": t["line_name"], "line_code": t["line_code"], "dept": t["dept"],
                    "since": t["created_at"], "minutes": mins,
                    "state": _state(t), "waited": t["waiting_min"], "response_min": t["response_min"],
                    "over_sla": t["sla_state"] == "missed" and t["responded_at"] is None,
                    "priority": t["priority"],
                    "stale": bool(days > 0 and mins is not None and mins > days * 1440)})
    lmap, names = line_map(conn), line_names(conn)
    try:
        rows = conn.execute("SELECT id, code, name, line_no, department, status FROM mnt_machines "
                            "WHERE is_active=1 AND status IN (%s) ORDER BY code"
                            % ",".join("?" * len(DOWN_STATUSES)), DOWN_STATUSES).fetchall()
    except Exception:
        conn.rollback()
        rows = []
    for m in rows:
        if m["id"] in seen:
            continue
        lid = lmap.get(_norm(m["line_no"])) if m["line_no"] else None
        out.append({"ticket_id": None, "ticket_no": None, "machine_id": m["id"], "code": m["code"],
                    "name": m["name"], "line_id": lid, "line_name": names.get(lid),
                    "line_code": m["line_no"], "dept": m["department"], "since": None, "minutes": None,
                    "state": "no_ticket", "waited": None, "response_min": None, "over_sla": False,
                    "priority": None, "stale": False})
    out.sort(key=lambda d: (d["minutes"] is None, -(d["minutes"] or 0)))
    return out, sla


def _agg(rows, sla, machines_n, hours):
    met = sum(1 for r in rows if r["sla_state"] == "met")
    missed = sum(1 for r in rows if r["sla_state"] == "missed")
    n = len(rows)
    down = sum(r["down_min"] or 0 for r in rows)
    mtbf = None
    if n and machines_n:
        mtbf = round(max(0.0, machines_n * hours * 60 - down) / 60.0 / n, 1)
    return {"breakdowns": n, "open": sum(1 for r in rows if r["is_open"]),
            "response": _mean([r["response_min"] for r in rows]),
            "mttr": _mean([r["repair_min"] for r in rows]),
            "sla_pct": _pct(met, met + missed), "met": met, "missed": missed,
            "down_min": down, "mtbf_h": mtbf, "machines": machines_n}


def _gkey(t, group):
    if group == "line":
        return t["line_name"] or (("? " + t["line_code"]) if t["line_code"] else None)
    return t["dept"] if group == "department" else t["mtype"]


def machine_kpis(conn, days=30, group="line"):
    """Response / repair KPIs over the window, per group, per machine, per technician + trend."""
    days = days if days in WINDOWS else 30
    group = group if group in GROUPS else "line"
    sla = core.setting(conn, "response_sla_min")
    since = (_utcnow() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = tickets(conn, since=since)
    hours = days * 24
    lmap, names = line_map(conn), line_names(conn)
    fleet = {}
    try:
        mrows = conn.execute("SELECT line_no, department, type FROM mnt_machines WHERE is_active=1 "
                             "AND COALESCE(status,'') <> 'decommissioned'").fetchall()
    except Exception:
        conn.rollback()
        mrows = []
    for m in mrows:
        if group == "line":
            lid = lmap.get(_norm(m["line_no"])) if m["line_no"] else None
            k = names.get(lid) if lid else (("? " + m["line_no"].strip()) if (m["line_no"] or "").strip() else None)
        else:
            k = ((m["department"] if group == "department" else m["type"]) or "").strip() or None
        fleet[k] = fleet.get(k, 0) + 1
    by = {}
    for t in rows:
        by.setdefault(_gkey(t, group), []).append(t)
    groups = []
    for k in set(by) | {k for k in fleet if k is not None}:
        g = _agg(by.get(k, []), sla, fleet.get(k, 0), hours)
        g["key"] = k
        groups.append(g)
    groups.sort(key=lambda g: (-g["breakdowns"], str(g["key"] or "~")))
    total = _agg(rows, sla, len(mrows), hours)
    # machines that fail most
    per_m = {}
    for t in rows:
        if t["machine_id"]:
            per_m.setdefault(t["machine_id"], []).append(t)
    top = []
    for mid, ts in per_m.items():
        a = _agg(ts, sla, 1, hours)
        a.update({"machine_id": mid, "code": ts[0]["code"], "name": ts[0]["m_name"],
                  "line": ts[0]["line_name"] or ts[0]["line_code"], "type": ts[0]["mtype"]})
        top.append(a)
    top.sort(key=lambda a: (-a["breakdowns"], -(a["down_min"] or 0)))
    # technicians (assigned_to is a name or username as typed by the CMMS)
    per_t = {}
    for t in rows:
        if (t["assigned_to"] or "").strip():
            per_t.setdefault(t["assigned_to"].strip(), []).append(t)
    techs = []
    for who, ts in per_t.items():
        a = _agg(ts, sla, 0, hours)
        a["who"] = who
        techs.append(a)
    techs.sort(key=lambda a: (a["response"] is None, a["response"] or 0))
    # daily trend (factory day)
    from app.timefmt import local
    today = core.local_now().date()
    labels = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    bucket = {d: [] for d in labels}
    for t in rows:
        d = local(t["created_at"], 10)
        if d in bucket:
            bucket[d].append(t)
    trend = {"labels": labels, "breakdowns": [len(bucket[d]) for d in labels],
             "response": [_mean([t["response_min"] for t in bucket[d]]) for d in labels],
             "mttr": [_mean([t["repair_min"] for t in bucket[d]]) for d in labels]}
    return {"days": days, "group": group, "sla": sla, "total": total, "groups": groups,
            "top": top[:10], "techs": techs, "trend": trend, "unmapped": unmapped_codes(conn)}


def unmapped_codes(conn):
    """Machine line codes that reach no production line (their stops reach no supervisor)."""
    lmap = line_map(conn)
    out = {}
    try:
        rows = conn.execute("SELECT line_no FROM mnt_machines WHERE is_active=1 AND line_no IS NOT NULL "
                            "AND COALESCE(status,'') <> 'decommissioned'").fetchall()
    except Exception:
        conn.rollback()
        return []
    for r in rows:
        k = _norm(r["line_no"])
        if k and k not in lmap:
            out[k] = out.get(k, 0) + 1
    return [{"code": k, "machines": n} for k, n in sorted(out.items())]


def save_alias(conn, alias, line_id, user):
    a = _norm(core.clean(alias, 80))
    lid = core.as_id(line_id)
    if not a:
        return False, "gio.err.bad_value"
    if not lid or not conn.execute("SELECT 1 FROM production_lines WHERE id=?", (lid,)).fetchone():
        return False, "gio.err.no_line"
    now = core.now_utc()
    if conn.execute("SELECT 1 FROM gio_floor_line_alias WHERE alias=?", (a,)).fetchone():
        conn.execute("UPDATE gio_floor_line_alias SET line_id=?, created_by=?, updated_at=? WHERE alias=?",
                     (lid, user, now, a))
    else:
        conn.execute("INSERT INTO gio_floor_line_alias (alias, line_id, created_by, created_at, updated_at) "
                     "VALUES (?,?,?,?,?)", (a, lid, user, now, now))
    return True, "gio.floor.msg.alias_saved"


def line_downtime(conn, wd=None):
    """Per line: minutes booked in MES today (by reason) + machines down right now."""
    wd = wd or core.work_date()
    down, sla = down_now(conn)
    booked = {}
    try:
        for r in conn.execute("SELECT line_id, reason, SUM(minutes) AS m FROM mes_downtime WHERE work_date=? "
                              "GROUP BY line_id, reason", (wd,)).fetchall():
            b = booked.setdefault(r["line_id"], {"total": 0.0, "reasons": []})
            b["total"] += float(r["m"] or 0)
            b["reasons"].append({"reason": r["reason"], "minutes": round(float(r["m"] or 0), 1)})
    except Exception:
        conn.rollback()
    # live minutes count from the start of today's production day at most
    midnight_local = core.local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    midnight_utc = midnight_local.astimezone(timezone.utc).replace(tzinfo=None)
    out = []
    for ln in core.lines(conn):
        ms = [d for d in down if d["line_id"] == ln["id"]]
        live = 0
        for d in ms:
            if d["since"]:
                live += _mins(max(_dt(d["since"]) or midnight_utc, midnight_utc), _utcnow()) or 0
        b = booked.get(ln["id"], {"total": 0.0, "reasons": []})
        b["reasons"].sort(key=lambda x: -x["minutes"])
        out.append({"line_id": ln["id"], "name": ln["name"], "factory": ln.get("factory"),
                    "booked": round(b["total"], 1), "reasons": b["reasons"], "live": live,
                    "machines": ms})
    out.sort(key=lambda x: (-len(x["machines"]), -(x["booked"] + x["live"]), x["name"] or ""))
    return {"work_date": wd, "lines": out, "unlinked": [d for d in down if not d["line_id"]], "sla": sla}


# ================================================================ line screens
def _hour_rows(conn, wd):
    out = {}
    try:
        for r in conn.execute("SELECT line_id, hour_slot, target_qty, actual_qty, reject_qty FROM mes_hourly "
                              "WHERE work_date=?", (wd,)).fetchall():
            out.setdefault(r["line_id"], {})[r["hour_slot"]] = dict(r)
    except Exception:
        conn.rollback()
    return out


def _output_ops(conn, scans):
    """{(line_id, pln_ops id)} of each line's output operation (core.output_seq: the line's
    configured output op, else the last op) for the orders in these scans."""
    out = set()
    for lid, oid in {(s["line_id"], s["order_id"]) for s in scans if s["order_id"]}:
        try:
            ops = core.bulletin(conn, oid)
        except Exception:
            conn.rollback()
            continue
        seq = core.output_seq(conn, lid, ops)
        out |= {(lid, o["id"]) for o in ops if o["seq"] == seq}
    return out


def _qc_slot(dt=None):
    """The hour the quality lane stamps pieces with (quality.slot_now): the MES slot, or
    the clock hour off-shift, so overtime keeps its own 'this hour'."""
    dt = dt or core.local_now()
    return core.hour_slot(dt) or "%02d:00-%02d:00" % (dt.hour, dt.hour + 1)


def _current_quality(e, min_n):
    """(figures to show, alert allowed): this hour once it has min_n pieces checked, else
    the day; a DHU over fewer than min_n pieces is noise, never an alert."""
    h, d = (e or {}).get("hour"), (e or {}).get("day")
    cur = h if h and h["checked"] >= min_n else (d or h)
    return cur, bool(cur and cur["checked"] >= min_n)


def _scan_rows(conn, wd):
    try:
        return [dict(r) for r in conn.execute(
            "SELECT line_id, order_id, op_id, hour_slot, result, SUM(qty) AS q FROM gio_scans "
            "WHERE work_date=? AND voided=0 GROUP BY line_id, order_id, op_id, hour_slot, result",
            (wd,)).fetchall()]
    except Exception:
        conn.rollback()
        return []


def target_so_far(day_target, slots, now=None):
    """The share of a day target due by `now` (local): finished slots + the running
    slot pro rata. Comparing output-so-far with the WHOLE day's target paints every
    scan-fed line red all morning."""
    if not day_target or not slots:
        return 0
    now = now or core.local_now()
    due = 0.0
    for s in slots:
        a, b = int(s[:2]), int(s.split("-")[1][:2])
        if now.hour >= b:
            due += 1
        elif now.hour >= a:
            due += (now.hour - a + now.minute / 60.0) / max(1, b - a)
    return int(round(day_target * due / len(slots)))


def _line_people(conn, line_ids, wd):
    """{line_id: (assigned, present)} in two queries, not two per line."""
    out = {lid: (0, 0) for lid in line_ids}
    try:
        rows = conn.execute("SELECT o.line_id, o.employee_id FROM gio_operators o JOIN prob_employees e "
                            "ON e.id = o.employee_id WHERE o.active=1").fetchall()
    except Exception:
        conn.rollback()
        return out
    by = {}
    for r in rows:
        if r["line_id"] in out:
            by.setdefault(r["line_id"], []).append(r["employee_id"])
    # one call over every line gives the same answer as per line: an unmarked id counts present
    present = core.present_today(conn, [e for ids in by.values() for e in ids], wd)
    for lid, ids in by.items():
        out[lid] = (len(ids), sum(1 for e in ids if e in present))
    return out


def _labels(conn, order_ids):
    ids = sorted({i for i in order_ids if i})
    if not ids:
        return {}
    try:
        return {r["id"]: dict(r) for r in conn.execute(
            "SELECT id, order_no, style_ref, style_name FROM ord_orders WHERE id IN (%s)"
            % ",".join("?" * len(ids)), ids).fetchall()}
    except Exception:
        conn.rollback()
        return {}


def line_board(conn, line_id=None, wd=None):
    """Per line today: output vs target, hourly bars, efficiency, running order, operators present."""
    from app.mes import services as mes
    from app.mes.constants import HOUR_SLOTS
    wd = wd or core.work_date()
    try:
        roll = {r["line_id"]: r for r in mes._rollup(conn, wd)[0]}
    except Exception:
        conn.rollback()
        roll = {}
    hrs = _hour_rows(conn, wd)
    scans = _scan_rows(conn, wd)
    last = _output_ops(conn, scans)
    scan_out = {}
    for s in scans:
        if (s["line_id"], s["op_id"]) in last and s["result"] in OUTPUT_RESULTS:
            d = scan_out.setdefault(s["line_id"], {})
            d[s["hour_slot"]] = d.get(s["hour_slot"], 0) + int(s["q"] or 0)
    down, _ = down_now(conn)
    now_slot = core.hour_slot()
    lns = [ln for ln in core.lines(conn) if not line_id or ln["id"] == line_id]
    orders = {ln["id"]: core.running_order(conn, ln["id"], wd) for ln in lns}
    labels = _labels(conn, orders.values())
    people = _line_people(conn, [ln["id"] for ln in lns], wd)
    out = []
    for ln in lns:
        r, h = roll.get(ln["id"]), hrs.get(ln["id"], {})
        source = "hourly" if h else ("scans" if scan_out.get(ln["id"]) else None)
        day_t = int(ln.get("target_output") or 0)
        per_slot = int(round(day_t / len(HOUR_SLOTS))) if day_t else 0
        hours = []
        for slot in HOUR_SLOTS:
            if source == "hourly":
                c = h.get(slot) or {}
                a, t = int(c.get("actual_qty") or 0), int(c.get("target_qty") or 0)
            else:
                a, t = int(scan_out.get(ln["id"], {}).get(slot, 0)), per_slot
            hours.append({"slot": slot, "actual": a, "target": t, "rag": mes.rag_for(a, t),
                          "now": slot == now_slot})
        if source == "hourly" and r:
            output, target, eff = r["actual"], r["target"], r["efficiency"]
        else:
            output = sum(scan_out.get(ln["id"], {}).values())     # off-shift scans count too
            target, eff = target_so_far(day_t, HOUR_SLOTS), None  # like MES: the target due so far
        oid = orders[ln["id"]]
        lab = labels.get(oid)
        n_ops, n_present = people.get(ln["id"], (0, 0))
        out.append({"id": ln["id"], "name": ln["name"], "factory": ln.get("factory"), "source": source,
                    "output": output, "target": target,
                    "pct": mes.achievement(output, target) if (target and source) else None,
                    "rag": mes.rag_for(output, target) if source else "none", "efficiency": eff,
                    "red_hours": (r or {}).get("red_hours", 0) if source == "hourly" else 0,
                    "order_id": oid, "order_no": (lab or {}).get("order_no"),
                    "style": (lab or {}).get("style_ref") or (lab or {}).get("style_name"),
                    "operators": n_ops, "present": n_present, "hours": hours,
                    "down": sum(1 for d in down if d["line_id"] == ln["id"])})
    return {"work_date": wd, "slot": now_slot, "lines": out}


def line_quality(conn, wd=None):
    """{line_id: {"hour": {...}, "day": {...}, "source": ...}} — DHU / RFT now and today.
    Quality lane's piece tally first (gio_qc_pieces, read guarded: the lane may not be
    in this build); else scan results (rework + reject at every operation per 100 GARMENTS
    that entered the line = the busiest op's good + reject per order; rework is the same
    piece, not another unit); else MES rejects."""
    wd = wd or core.work_date()
    slot = _qc_slot()
    out = {}

    def put(lid, key, units, defects, source, defective=None):
        if units <= 0:
            return
        bad = min(defects if defective is None else defective, units)
        e = out.setdefault(lid, {"hour": None, "day": None, "source": source})
        e[key] = {"checked": units, "defects": defects, "dhu": round(defects / units * 100.0, 1),
                  "rft": round(max(0.0, (units - bad) / units * 100.0), 1)}

    try:
        acc = {}
        for r in conn.execute("SELECT line_id, hour_slot, COUNT(*) AS u, "
                              "SUM(CASE WHEN result <> 'pass' THEN 1 ELSE 0 END) AS bad FROM gio_qc_pieces "
                              "WHERE work_date=? AND voided=0 GROUP BY line_id, hour_slot", (wd,)).fetchall():
            a = acc.setdefault(r["line_id"], {"u": 0, "b": 0, "d": 0, "uh": 0, "bh": 0, "dh": 0})
            a["u"] += int(r["u"] or 0)
            a["b"] += int(r["bad"] or 0)
            if r["hour_slot"] == slot:
                a["uh"] += int(r["u"] or 0)
                a["bh"] += int(r["bad"] or 0)
        for r in conn.execute("SELECT p.line_id, p.hour_slot, COUNT(*) AS n FROM gio_qc_piece_defects d "
                              "JOIN gio_qc_pieces p ON p.id = d.piece_id WHERE p.work_date=? AND p.voided=0 "
                              "GROUP BY p.line_id, p.hour_slot", (wd,)).fetchall():
            a = acc.get(r["line_id"])
            if a:
                a["d"] += int(r["n"] or 0)
                if r["hour_slot"] == slot:
                    a["dh"] += int(r["n"] or 0)
        for lid, a in acc.items():
            put(lid, "day", a["u"], a["d"], "quality", a["b"])
            put(lid, "hour", a["uh"], a["dh"], "quality", a["bh"])
    except Exception:
        conn.rollback()     # quality lane not installed

    scans = _scan_rows(conn, wd)
    acc, proc = {}, {}
    for s in scans:
        a = acc.setdefault(s["line_id"], {"d": 0, "dh": 0})
        q = int(s["q"] or 0)
        if s["result"] in PROCESSED_RESULTS:
            p = proc.setdefault((s["line_id"], s["order_id"], s["op_id"]), [0, 0])
            p[0] += q
            if s["hour_slot"] == slot:
                p[1] += q
        if s["result"] in ("rework", "reject"):
            a["d"] += q
            if s["hour_slot"] == slot:
                a["dh"] += q
    # per 100 GARMENTS: pieces that entered = the busiest op's processed count per (line, order),
    # not the sum over every op (that is ~N ops x pieces and hides DHU behind the op count)
    pcs = {}
    for (lid, oid, _op), (u, uh) in proc.items():
        m = pcs.setdefault((lid, oid), [0, 0])
        m[0], m[1] = max(m[0], u), max(m[1], uh)
    for (lid, _oid), (u, uh) in pcs.items():
        a = acc.setdefault(lid, {"d": 0, "dh": 0})
        a["u"], a["uh"] = a.get("u", 0) + u, a.get("uh", 0) + uh
    tallied = set(out)          # the quality lane's own count wins for its lines
    for lid, a in acc.items():
        if lid in tallied:
            continue
        put(lid, "day", a.get("u", 0), a["d"], "scans")
        put(lid, "hour", a.get("uh", 0), a["dh"], "scans")
    for lid, h in _hour_rows(conn, wd).items():
        if lid in out:
            continue
        u = sum(int(c.get("actual_qty") or 0) for c in h.values())
        d = sum(int(c.get("reject_qty") or 0) for c in h.values())
        put(lid, "day", u, d, "hourly")
        c = h.get(slot) or {}
        put(lid, "hour", int(c.get("actual_qty") or 0), int(c.get("reject_qty") or 0), "hourly")
    return out


def quality_board(conn, line_id=None, wd=None):
    lim = core.setting(conn, "dhu_line_alert")
    min_n = core.setting(conn, "dhu_min_checked", 10)   # = the quality lane's line-alert minimum
    q = line_quality(conn, wd)
    out = []
    for ln in core.lines(conn):
        if line_id and ln["id"] != line_id:
            continue
        e = q.get(ln["id"]) or {}
        cur, enough = _current_quality(e, min_n)
        # cur = the figure the alert judged; basis says which label the TV must show with it
        out.append({"id": ln["id"], "name": ln["name"], "hour": e.get("hour"), "day": e.get("day"),
                    "cur": cur, "basis": (None if not cur else "hour" if cur is e.get("hour") else "day"),
                    "source": e.get("source"), "alert": bool(enough and cur["dhu"] > lim)})
    return {"limit": lim, "slot": core.hour_slot(), "lines": out}


def line_wip(conn, line_id, order_id, wd=None):
    """WIP in front of each operation of the running order: [{seq, name, done, reject, wip}]
    by THE WIP rule (core.op_wip + core.wip_before, same as balance live and the assistant):
    good at op N-1 minus good + reject at op N over wip_window_days. Nothing is in front of
    op 1 by this rule (0). A rework is the same piece, never done, never processed."""
    ops = core.bulletin(conn, order_id)
    if not ops:
        return []
    cum = {k[2]: v for k, v in core.op_wip(conn, [(line_id, order_id)], wd).items()}
    before = core.wip_before(ops, cum)
    out = []
    for op in ops:
        fwd, used = cum.get(op["id"], (0, 0))
        out.append({"seq": op["seq"], "name": op["name"], "done": fwd, "reject": max(used - fwd, 0),
                    "wip": before.get(op["id"]) or 0})
    return out


def bottleneck_board(conn, line_id=None, wd=None):
    lim = core.setting(conn, "bottleneck_wip_pcs")
    wd = wd or core.work_date()
    out = []
    for ln in core.lines(conn):
        if line_id and ln["id"] != line_id:
            continue
        oid = core.running_order(conn, ln["id"], wd)
        ops = line_wip(conn, ln["id"], oid, wd) if oid else []
        if not ops:
            continue
        worst = max(ops, key=lambda o: o["wip"])
        lab = core.order_label(conn, oid) or {}
        out.append({"id": ln["id"], "name": ln["name"], "order_no": lab.get("order_no"),
                    "ops": ops, "bottleneck": worst if worst["wip"] > 0 else None,
                    "flagged": worst["wip"] > lim})
    return {"limit": lim, "lines": out}


def packing_board(conn):
    """Open orders: pieces packed vs ordered, by ship date. Orders with a carton plan in
    the pack lane use it (its ready_board, when the lane is in this build); every other
    open order falls back to shipping cartons, so an order is never missing from the TV
    just because nobody planned its cartons yet. Whitelisted fields only: the lane's rows
    carry buyer / PO, which a public TV must never show."""
    out, seen, source = [], set(), "shipping"
    try:
        from app.gio.pack import services as psvc
        res = psvc.ready_board(conn)
        if isinstance(res, list):
            for r in res:
                seen.add(r.get("order_no"))
                out.append({"order_no": r.get("order_no"), "style": r.get("style_ref") or r.get("style_name"),
                            "qty": int(r.get("ordered") or r.get("qty") or 0), "packed": int(r.get("packed") or 0),
                            "pct": r.get("pct"), "ship_date": r.get("ship_date")})
            if res:
                source = "pack"
    except Exception:
        conn.rollback()     # pack lane not installed (or an older one)
    try:
        rows = conn.execute(
            "SELECT o.id, o.order_no, o.style_ref, o.style_name, o.qty, o.ship_date, "
            "(SELECT COALESCE(SUM(c.qty_per_carton * c.cartons),0) FROM shp_cartons c "
            " JOIN shp_shipments s ON s.id = c.shipment_id "
            " WHERE s.order_id = o.id AND COALESCE(s.status,'') <> 'cancelled') AS packed "
            "FROM ord_orders o WHERE o.status IN ('confirmed','in_production') "
            "ORDER BY COALESCE(o.ship_date,'9999-12-31'), o.id LIMIT 40").fetchall()
    except Exception:
        conn.rollback()
        rows = []
    for r in rows:
        if r["order_no"] in seen:
            continue
        qty, packed = float(r["qty"] or 0), float(r["packed"] or 0)
        out.append({"order_no": r["order_no"], "style": r["style_ref"] or r["style_name"],
                    "qty": int(qty), "packed": int(packed), "pct": _pct(min(packed, qty), qty),
                    "ship_date": r["ship_date"]})
    out.sort(key=lambda o: (o.get("ship_date") or "9999-12-31", o.get("order_no") or ""))
    return {"orders": out[:14], "source": source}


def machines_screen(conn, line_id=None):
    down, sla = down_now(conn, line_id)
    return {"sla": sla, "down": [{k: d[k] for k in ("code", "name", "line_name", "line_code", "minutes",
                                                    "state", "waited", "over_sla")} for d in down[:16]],
            "count": len(down), "waiting": sum(1 for d in down if d["state"] == "waiting"),
            "over_sla": sum(1 for d in down if d["over_sla"]),
            "old": len(down_now(conn, line_id, old=True)[0]), "old_days": core.setting(conn, "stale_down_days")}


def screen_data(conn, screen, line_id=None):
    if screen == "line":
        d = line_board(conn, line_id)
        for ln in d["lines"]:   # TV: no internal ids beyond the line
            ln.pop("order_id", None)
    elif screen == "bottleneck":
        d = bottleneck_board(conn, line_id)
    elif screen == "quality":
        d = quality_board(conn, line_id)
    elif screen == "machines":
        d = machines_screen(conn, line_id)
    elif screen == "packing":
        d = packing_board(conn)
    else:
        return None
    d["screen"] = screen
    d["as_of"] = core.now_utc()
    return d


_CACHE = {}


def cached_screen(conn, screen, line_id=None):
    """Rate-limit friendly: N TVs on the same screen cost one computation per 15 s."""
    key = (screen, line_id)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]
    d = screen_data(conn, screen, line_id)
    if len(_CACHE) > 256:
        _CACHE.clear()
    _CACHE[key] = (time.time(), d)
    return d


# ===================================================================== overview
def overview(conn, factory=None, username=None):
    """Every line: RAG, output/target, efficiency, DHU, machines down, open alert conditions."""
    from app.mes.constants import RAG_AMBER
    board = line_board(conn)
    qual = line_quality(conn)
    lim_dhu = core.setting(conn, "dhu_line_alert")
    lim_wip = core.setting(conn, "bottleneck_wip_pcs")
    min_n = core.setting(conn, "dhu_min_checked", 10)   # = the quality lane's line-alert minimum
    metas = {r["id"]: r for r in core.lines(conn)}
    mine = {r["id"] for r in core.user_lines(conn, username)} if username else set()
    factories = sorted({(m.get("factory") or "") for m in metas.values() if m.get("factory")})
    out = []
    for b in board["lines"]:
        if factory and (metas.get(b["id"], {}).get("factory") or "") != factory:
            continue
        cur, enough = _current_quality(qual.get(b["id"]), min_n)
        wip = line_wip(conn, b["id"], b["order_id"]) if b["order_id"] else []
        worst = max((o["wip"] for o in wip), default=0)
        alerts = []
        if b["down"]:
            alerts.append("down")
        if b["red_hours"]:
            alerts.append("red_hours")
        if enough and cur["dhu"] > lim_dhu:
            alerts.append("dhu")
        if worst > lim_wip:
            alerts.append("bottleneck")
        if b["target"] and b["pct"] is not None and b["pct"] < RAG_AMBER:
            alerts.append("behind")
        if b["down"] or "dhu" in alerts or b["rag"] == "red":
            rag = "red"
        elif alerts or b["rag"] == "amber":
            rag = "amber"
        elif not b["source"]:
            rag = "none"          # nothing recorded today yet: grey, not a false red
        else:
            rag = "green"
        out.append(dict(b, dhu=(cur or {}).get("dhu"), rft=(cur or {}).get("rft"), wip_max=worst,
                        alerts=alerts, status=rag, mine=b["id"] in mine))
    out.sort(key=lambda x: (not x["mine"], {"red": 0, "amber": 1, "green": 2, "none": 3}[x["status"]],
                            x["name"] or ""))
    tot_o = sum(x["output"] for x in out)
    tot_t = sum(x["target"] for x in out if x["source"])   # like the hub: only lines working today
    old, ids = down_now(conn, old=True)[0], {x["id"] for x in out}
    return {"work_date": board["work_date"], "lines": out, "factories": factories, "factory": factory,
            "old_days": core.setting(conn, "stale_down_days"),
            "totals": {"output": tot_o, "target": tot_t, "pct": _pct(tot_o, tot_t),
                       # all factories: every stopped machine, even one not mapped to a line (= hub);
                       # one factory: only what can be placed on its lines
                       "down": sum(x["down"] for x in out) if factory else len(down_now(conn)[0]),
                       "down_old": sum(1 for d in old if d["line_id"] in ids) if factory else len(old),
                       "red": sum(1 for x in out if x["status"] == "red"),
                       "alerts": sum(len(x["alerts"]) for x in out)}}


# ===================================================================== displays
def _playlist(raw):
    try:
        p = json.loads(raw or "{}")
    except (TypeError, ValueError):
        p = {}
    screens = [s for s in (p.get("screens") or []) if s in SCREENS] or list(SCREENS)
    return {"screens": screens, "line_id": core.as_id(p.get("line_id"))}


def displays(conn, include_revoked=True):
    sql = "SELECT * FROM gio_floor_displays"
    if not include_revoked:
        sql += " WHERE active=1"
    out = []
    names = line_names(conn)
    for r in conn.execute(sql + " ORDER BY active DESC, name").fetchall():
        d = dict(r)
        d["playlist"] = _playlist(d.get("playlist_json"))
        d["line_name"] = names.get(d["playlist"]["line_id"])
        out.append(d)
    return out


def create_display(conn, form, user):
    name = core.clean(form.get("name"), 80)
    if not name:
        return False, "gio.floor.err.name"
    picked = set(form.getlist("screens") if hasattr(form, "getlist") else (form.get("screens") or []))
    screens = [s for s in SCREENS if s in picked]
    if not screens:
        return False, "gio.floor.err.screens"
    lid = None
    if core.clean(form.get("line_id"), 12):
        lid = core.as_id(form.get("line_id"))
        if not lid or not conn.execute("SELECT 1 FROM production_lines WHERE id=?", (lid,)).fetchone():
            return False, "gio.err.no_line"
    lang = core.clean(form.get("lang"), 4) or "en"
    if lang not in LANGS:
        return False, "gio.err.bad_value"
    cur = conn.execute("INSERT INTO gio_floor_displays (name, token, playlist_json, lang, active, created_by, "
                       "created_at) VALUES (?,?,?,?,?,?,?)",
                       (name, secrets.token_urlsafe(24), json.dumps({"screens": screens, "line_id": lid}),
                        lang, 1, user, core.now_utc()))
    return True, cur.lastrowid


def revoke_display(conn, display_id, user):
    did = core.as_id(display_id)
    r = conn.execute("SELECT id, active FROM gio_floor_displays WHERE id=?", (did or 0,)).fetchone()
    if not r:
        return False, "gio.floor.err.no_display"
    if not r["active"]:
        return True, "gio.floor.msg.revoked"
    conn.execute("UPDATE gio_floor_displays SET active=0, revoked_by=?, revoked_at=? WHERE id=?",
                 (user, core.now_utc(), did))
    _TOKENS.clear()
    return True, "gio.floor.msg.revoked"


_TOKENS = {}       # token -> (checked_at, display dict|None): one DB read per token per 15 s
_SEEN = {}         # display id -> last time last_seen_at was written


def display_by_token(conn, token):
    t = str(token or "")
    if not _TOKEN_RE.match(t):
        return None
    hit = _TOKENS.get(t)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]
    found = None
    for d in conn.execute("SELECT id, name, token, playlist_json, lang FROM gio_floor_displays "
                          "WHERE active=1").fetchall():
        if hmac.compare_digest(str(d["token"]).encode(), t.encode()):
            found = dict(d)
            found["playlist"] = _playlist(found.get("playlist_json"))
    if len(_TOKENS) > 512:
        _TOKENS.clear()
    _TOKENS[t] = (time.time(), found)
    return found


def touch_display(conn, display_id):
    """last_seen_at, written at most once a minute per display."""
    if time.time() - _SEEN.get(display_id, 0) < 60:
        return
    _SEEN[display_id] = time.time()
    try:
        conn.execute("UPDATE gio_floor_displays SET last_seen_at=? WHERE id=?", (core.now_utc(), display_id))
        conn.commit()
    except Exception:
        conn.rollback()


# ============================================================ alerts + my work
def _is_stop(t):
    return bool(t["production_stopped"] or t["m_status"] in DOWN_STATUSES)


def _maint_owners(conn):
    from app.security import user_has_permission
    try:
        rows = conn.execute("SELECT username, role, extra_perms FROM users WHERE is_active=1 "
                            "AND role <> 'super_admin'").fetchall()
    except Exception:
        conn.rollback()
        rows = conn.execute("SELECT username, role FROM users WHERE is_active=1 "
                            "AND role <> 'super_admin'").fetchall()
    return [r["username"] for r in rows if user_has_permission(dict(r), "maint_manage")]


def sweep(conn):
    """Machine stop -> the line supervisor, once per ticket. Response over SLA ->
    maintenance owners, once per ticket. Stable ext_keys; core.bell dedupes."""
    from app.timefmt import local
    since = (_utcnow() - timedelta(hours=SWEEP_LOOKBACK_H)).strftime("%Y-%m-%d %H:%M:%S")
    # a PM request or a running machine is not a floor alarm
    stops = [t for t in tickets(conn, since=since, open_only=True) if _is_stop(t)]
    late = [t for t in stops if t["responded_at"] is None and t["sla_state"] == "missed"]
    # owners are read BEFORE any bell is written: a failed read rolls back, and on
    # PostgreSQL that would silently drop the bells already inserted in this sweep
    owners = _maint_owners(conn) if late else []
    for t in stops:
        day = local(t["created_at"], 10)
        where = t["code"] or t["ticket_no"]
        if t["line_id"]:
            core.bell_line(conn, t["line_id"], "gio:floor:down:%s:%s" % (t["id"], day), "critical",
                           "Machine stopped on %s" % t["line_name"],
                           "%s stopped (%s). Maintenance ticket %s." % (where, t["m_name"] or "machine",
                                                                       t["ticket_no"]),
                           "/gio/floor/downtime?line=%s" % t["line_id"])
        if t in late:
            title = "No technician yet: %s" % where
            msg = "%s waiting %s min (target %s min)%s." % (
                t["ticket_no"], t["waiting_min"], core.setting(conn, "response_sla_min"),
                (" on " + t["line_name"]) if t["line_name"] else "")
            link = "/maintenance/tickets/%s" % t["id"]
            key = "gio:floor:sla:%s:%s" % (t["id"], day)
            if owners:
                for u in owners:
                    core.bell(conn, key + ":" + u, "critical", title, msg, link, u)
            else:
                core.bell(conn, key, "critical", title, msg, link)


def my_work(conn, user):
    from app.security import user_has_permission
    out = []
    if user_has_permission(user, "maint_manage"):
        for d in down_now(conn)[0]:   # current stops only: tickets left open past stale_down_days are not urgent
            if d["over_sla"]:
                out.append({"title": "Breakdown waiting for a technician",
                            "title_i18n": "gio.floor.mw.sla",
                            "sub": " · ".join(x for x in (d["code"], d["line_name"] or d["line_code"]) if x),
                            "url": "/maintenance/tickets/%s" % d["ticket_id"], "severity": "critical",
                            "badge": "%s min" % d["waited"]})
    mine = {r["id"] for r in core.user_lines(conn, (user or {}).get("username"))}
    if mine:
        down, _ = down_now(conn)
        for d in down:
            if d["line_id"] in mine:
                out.append({"title": "Machine down on my line", "title_i18n": "gio.floor.mw.down",
                            "sub": " · ".join(x for x in (d["code"], d["line_name"]) if x),
                            "url": "/gio/floor/downtime?line=%s" % d["line_id"],
                            "severity": "critical" if d["over_sla"] else "warning",
                            "badge": ("%s min" % d["minutes"]) if d["minutes"] is not None else ""})
    return out


def search(conn, q, user):
    from app.security import user_has_permission
    qn = _norm(q)
    if len(qn) < 2 or not user_has_permission(user, "gio_manage"):
        return []
    out = []
    for d in displays(conn):
        if qn in _norm(d["name"]):
            out.append({"type": "TV display", "name": d["name"],
                        "sub": ", ".join(d["playlist"]["screens"]) + ("" if d["active"] else " (revoked)"),
                        "url": "/gio/floor/tv#d%s" % d["id"]})
    return out[:10]

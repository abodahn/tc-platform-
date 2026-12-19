"""
TC Platform — Maintenance: the machine heat map (/maintenance/heatmap).

One state per active machine, the most urgent one wins:

  stopped     an open ticket says production stopped, or the machine's own status is
              'stopped' (unless its last ticket is already fixed and only waits to be closed)
  repair      an open corrective ticket and the machine still runs, or the machine's
              status is under_maintenance / waiting_spare / under_testing (same exception)
  idle        status 'decommissioned' (grey: parked, nothing to do)
  pm_overdue  an active PM plan whose next_due is before today, or an open PM work order
              scheduled before today
  pm_due      the same, due today or within PM_SOON_DAYS days
  at_risk     the AI failure-risk score (ai.predict_machine_risk) is >= RISK_AT
  ok          none of the above

fleet() answers the whole fleet in a FIXED number of queries (machines, open tickets,
PM plans, PM work orders, plus the four of ai._risk_prefetch), never one per machine:
prod has ~5,100 machines, and on the cloud PostgreSQL every query is a network round
trip. detail() is the one-machine drill-down opened by a tap.
"""
from datetime import date, datetime, timedelta, timezone

from app.maintenance import ai
from app.maintenance import machine_screen as ms
from app.maintenance.services import OPEN_TICKET_STATUSES, _parse_dt, iso_day
from app.timefmt import now_local

STATES = ("stopped", "repair", "pm_overdue", "pm_due", "at_risk", "ok", "idle")
RISK_AT = 66            # the AI 'high' band; the same cut as the dashboard's "AI at-risk" tile
PM_SOON_DAYS = 7
_WORKING = ("under_maintenance", "waiting_spare", "under_testing")
_KEEP = ("id", "code", "state")
_TICKET_COLS = ("id, machine_id, ticket_no, status, priority, production_stopped, created_at, "
                "assigned_to, fault_code_id, issue_category")


def _today():
    return now_local().date()


def _mins(ts, now):
    d = _parse_dt((ts or "")[:19])
    return max(0, int((now - d).total_seconds() // 60)) if d else None


def _risk_candidate(m, interesting):
    """Same shortcut as ai.risk_ranking(candidates_only=True): a running, normal machine
    with no ticket ever, no overdue PM and no breakdowns scores 0 and is not scored."""
    return (m["id"] in interesting or (m["breakdowns"] or 0) > 0 or m["criticality"] == "critical"
            or m["status"] in ("stopped",) + _WORKING)


def _why(r):
    """The risk drivers, plus low health: the score starts at 100 - health, so a machine can
    carry risk (open reports, breakdowns, its status) with no other driver to name."""
    out = [[k, v] for k, v in r["drivers"]]
    if r["health"] < 75:
        out.append(["health", r["health"]])
    return out


def fleet(conn, today=None, lang="en"):
    """{'today', 'risk_at', 'pm_soon_days', 'counts', 'machines': [...]} for every active machine."""
    today = today or _today()
    lang = lang if lang in ("en", "ar", "tr") else "en"
    t_iso, soon_iso = today.isoformat(), (today + timedelta(days=PM_SOON_DAYS)).isoformat()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    machines = conn.execute(
        "SELECT id, code, name, type, department, area, line_no, location, status, criticality, breakdowns "
        "FROM mnt_machines WHERE is_active=1").fetchall()

    # Tickets that still matter: open ones, and 'resolved' (fixed, waits for the manager's close).
    ph = ",".join("?" * (len(OPEN_TICKET_STATUSES) + 1))
    open_t, resolved = {}, set()
    for t in conn.execute(f"SELECT {_TICKET_COLS} FROM mnt_tickets WHERE is_active=1 AND status IN ({ph}) "
                          "ORDER BY id", (*OPEN_TICKET_STATUSES, "resolved")).fetchall():
        if t["status"] == "resolved":
            resolved.add(t["machine_id"])
            continue
        cur = open_t.get(t["machine_id"])
        # the newest open ticket is the one shown; any stopped one makes the machine stopped
        open_t[t["machine_id"]] = {"t": t, "stopped": bool(t["production_stopped"]) or bool(cur and cur["stopped"])}

    pm = {}     # machine_id -> (earliest next_due, plan title)
    for p in conn.execute("SELECT machine_id, title, next_due FROM mnt_pm_plans "
                          "WHERE active=1 AND next_due IS NOT NULL AND next_due<>''").fetchall():
        d = iso_day(p["next_due"])      # an imported '14/12/2026' must not 500 the whole map
        if d and (p["machine_id"] not in pm or d < pm[p["machine_id"]][0]):
            pm[p["machine_id"]] = (d, p["title"])
    wo = {}     # machine_id -> (earliest scheduled date of an open PM work order, pm_no)
    for w in conn.execute("SELECT machine_id, pm_no, scheduled_date FROM mnt_pm_work_orders "
                          "WHERE status NOT IN ('completed','cancelled') AND scheduled_date IS NOT NULL").fetchall():
        d = iso_day(w["scheduled_date"])
        if d and (w["machine_id"] not in wo or d < wo[w["machine_id"]][0]):
            wo[w["machine_id"]] = (d, w["pm_no"])

    pre = ai._risk_prefetch(conn, machines)       # 4 queries for the whole fleet
    interesting = set(pre["tickets"]) | set(pre["pm_overdue"])
    codes = {r["id"]: r for r in conn.execute(
        "SELECT id, code, icon, name_en, name_ar, name_tr FROM mnt_fault_codes").fetchall()}

    out, counts = [], dict.fromkeys(STATES, 0)
    for m in machines:
        mid = m["id"]
        r = (ai.predict_machine_risk(conn, m, pre, recommend=False)
             if _risk_candidate(m, interesting) else None)
        ot = open_t.get(mid)
        fixed = mid in resolved and not ot
        plan, order = pm.get(mid), wo.get(mid)
        due = min([d for d in ((plan or (None,))[0], (order or (None,))[0]) if d] or [None])

        if (ot and ot["stopped"]) or (m["status"] == "stopped" and not fixed):
            state = "stopped"
        elif ot or (m["status"] in _WORKING and not fixed):
            state = "repair"
        elif m["status"] == "decommissioned":
            state = "idle"
        elif due and due < t_iso:
            state = "pm_overdue"
        elif due and due <= soon_iso:
            state = "pm_due"
        elif r and r["risk"] >= RISK_AT:
            state = "at_risk"
        else:
            state = "ok"
        counts[state] += 1

        row = {"id": mid, "code": m["code"], "name": m["name"] or "", "type": m["type"] or "",
               "area": (m["area"] or "").strip(), "line": (m["line_no"] or "").strip(),
               "loc": m["location"] or "", "status": m["status"] or "running", "state": state,
               "risk": r["risk"] if r else 0}
        if ot:
            t = ot["t"]
            fc = codes.get(t["fault_code_id"])
            row["ticket"] = {"id": t["id"], "no": t["ticket_no"], "status": t["status"],
                             "stage": ms.STAGES[ms._STAGE_OF.get(t["status"], 0)],
                             "age_min": _mins(t["created_at"], now), "tech": t["assigned_to"] or "",
                             "priority": t["priority"] or "medium", "stopped": ot["stopped"],
                             "fault": ((fc["icon"] or "") + " " + ms._name(fc, lang)).strip() if fc else "",
                             "cat": t["issue_category"] or ""}
        if fixed:
            row["fixed"] = 1
        if due:
            row["pm"] = {"due": due, "late_days": max(0, (today - date.fromisoformat(due)).days),
                         "title": plan[1] if plan and plan[0] == due else "", "wo": order[1] if order else ""}
        if r:
            row["why"] = _why(r)
            row["f90"] = r["failures_90d"]
            if r["mtbf_days"]:
                row["mtbf"] = r["mtbf_days"]
        # ~5,100 rows every minute, often on a phone: drop empty fields (the page defaults them)
        out.append({k: v for k, v in row.items() if v not in ("", 0, None, "running") or k in _KEEP})
    return {"today": t_iso, "risk_at": RISK_AT, "pm_soon_days": PM_SOON_DAYS,
            "counts": counts, "machines": out}


def detail(conn, mid, lang="en", money=False):
    """The drill-down for ONE machine (a tap): its record, risk with reasons, history."""
    m = conn.execute("SELECT * FROM mnt_machines WHERE id=? AND is_active=1", (mid,)).fetchone()
    if not m:
        return None
    lang = lang if lang in ("en", "ar", "tr") else "en"
    r = ai.predict_machine_risk(conn, m, recommend=False)
    since = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
    d90 = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(total_downtime_min),0) dt FROM mnt_tickets "
                       "WHERE machine_id=? AND is_active=1 AND created_at>=?", (mid, since)).fetchone()
    codes = {}

    def fname(t):
        key = t["fault_code_id"]
        if key and key not in codes:
            codes[key] = conn.execute("SELECT * FROM mnt_fault_codes WHERE id=?", (key,)).fetchone()
        fc = codes.get(key)
        return ((fc["icon"] or "") + " " + ms._name(fc, lang)).strip() if fc else ""

    # no fault code (older / classic tickets): the category (translated on the page), else the text
    faults = [{"id": t["id"], "no": t["ticket_no"], "at": t["created_at"], "status": t["status"],
               "fault": fname(t), "cat": t["issue_category"] or "", "desc": (t["description"] or "")[:80],
               "downtime": t["total_downtime_min"] or 0}
              for t in conn.execute("SELECT id, ticket_no, created_at, status, fault_code_id, issue_category, "
                                    "description, total_downtime_min FROM mnt_tickets "
                                    "WHERE machine_id=? AND is_active=1 ORDER BY id DESC LIMIT 3", (mid,)).fetchall()]
    plans = [dict(p) for p in conn.execute(
        "SELECT title, frequency, next_due, last_done FROM mnt_pm_plans WHERE machine_id=? AND active=1 "
        "ORDER BY next_due", (mid,)).fetchall()]
    out = {"id": mid, "code": m["code"], "name": m["name"] or "", "type": m["type"] or "",
           "brand": m["brand"] or "", "model": m["model"] or "", "department": m["department"] or "",
           "area": m["area"] or "", "line": m["line_no"] or "", "loc": m["location"] or "",
           "status": m["status"] or "running", "criticality": m["criticality"] or "medium",
           "risk": r["risk"], "band": r["band"], "health": r["health"],
           "why": _why(r), "mtbf": r["mtbf_days"],
           "next_failure": r["next_failure"], "breakdowns": m["breakdowns"] or 0,
           "f90": d90["n"] or 0, "downtime_90": d90["dt"] or 0,
           "downtime_total": m["total_downtime_min"] or 0, "faults": faults, "plans": plans}
    if money:
        out["cost_to_date"] = round(m["cost_to_date"] or 0, 2)
    return out

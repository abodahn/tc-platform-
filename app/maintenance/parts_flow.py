"""
Spare-part requests, the approvals queue and preventive-maintenance work orders: the
store / approver / PM side of the maintenance flow (fix lane D, 2026-12-14).

Thin on purpose: the stock, reservation and ladder rules stay in services.py; this
module adds what the screens and the background tick need on top of them.
"""
import logging
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.timefmt import now_local
from app.maintenance import services as svc
from app.maintenance import people

log = logging.getLogger("tc.maintenance")

SYSTEM = {"username": "system", "role": ""}
_PR_OPEN = "p.is_active=1 AND p.status NOT IN ('rejected','cancelled','closed','received')"
STALL_DEFAULT_HOURS = 24
# The tick never works off an old backlog in one burst (first run after deploy): PM plans
# overdue longer than this, and items stalled longer than threshold + this, are left alone.
BACKLOG_DAYS = 3


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --- cancel a spare request -------------------------------------------------
def may_cancel(conn, req, user, manager):
    """The manager, or the technician who raised it / works the ticket."""
    if manager:
        return True
    t = conn.execute("SELECT assigned_to FROM mnt_tickets WHERE id=?", (req["ticket_id"],)).fetchone()
    return (user or {}).get("username") in svc._usernames_for(
        conn, [req["technician"], t["assigned_to"] if t else None])


def viewer_names(conn, user):
    """The names svc._usernames_for() resolves to this user: his username, and his full name
    when no other active user has it (as username or full name). For list pages: no per-row query."""
    u = (user or {}).get("username")
    if not u:
        return set()
    names = {u}
    me = conn.execute("SELECT full_name FROM users WHERE username=?", (u,)).fetchone()
    fn = ((me["full_name"] if me else None) or "").strip()
    if fn and not conn.execute("SELECT 1 FROM users WHERE is_active=1 AND username=?", (fn,)).fetchone():
        same = conn.execute("SELECT username FROM users WHERE is_active=1 AND full_name=?", (fn,)).fetchall()
        if len(same) == 1 and same[0]["username"] == u:
            names.add(fn)
    return names


def cancel_request(rid, user, ip=None, manager=False):
    """Withdraw an open spare request (found another part, ordered the wrong one...)."""
    conn = get_db()
    try:
        req = conn.execute("SELECT * FROM mnt_requests WHERE id=?", (rid,)).fetchone()
        if not req:
            return False, "not_found"
        if not may_cancel(conn, req, user, manager):
            return False, "mt2d.err_not_yours"
        if req["status"] not in svc.OPEN_REQUEST_STATUSES or not svc._cancel_request_row(conn, rid, req["status"]):
            conn.rollback()
            return False, "mt2d.err_cannot_cancel"
        tid = req["ticket_id"]
        if tid:
            # nothing else open: the technician goes on with the repair (he can still ask for more)
            svc._sync_ticket_from_requests(conn, tid, user, ip, empty="repair",
                                           comment=svc._system_text(conn, "%s cancelled", req["request_no"]))
            svc._note_open_prs(conn, tid)
        if req["status"] == "approved":   # the store must not issue it any more
            svc._notify_people(conn, people.usernames(people.holders(conn, "maint_store")),
                               "Spare request cancelled", "%s was cancelled. Do not issue it.",
                               "/maintenance/requests", args=(req["request_no"],), actor=user)
        svc.audit(conn, user, "request_cancel", "request", rid, req["status"], "cancelled", ip=ip)
        conn.commit()
        svc._flush_notes(conn)
        return True, ""
    except Exception:
        svc._PENDING_NOTES.pop(conn, None)
        conn.rollback()
        raise
    finally:
        conn.close()


# --- linked purchase requests -------------------------------------------------
def linked_prs(conn, spare_ids):
    """Open PRs covering any of these spares: the ticket's own, the auto-reorder PR or another
    ticket's (raise_for_request only LINKS an existing one, in the super-admin audit)."""
    spare_ids = [s for s in dict.fromkeys(spare_ids) if s]
    if not spare_ids:
        return []
    try:
        rows = conn.execute(
            "SELECT DISTINCT p.id, p.pr_no, p.status, p.po_no, i.spare_id FROM pr_requests p "
            "JOIN pr_items i ON i.pr_id=p.id WHERE " + _PR_OPEN + " AND i.spare_id IN (%s) "
            "ORDER BY p.id DESC" % ",".join("?" * len(spare_ids)), tuple(spare_ids)).fetchall()
    except Exception:   # procurement tables absent (stand-alone test DB)
        return []
    return [dict(r) for r in rows]


def prs_for(prs, spare_ids):
    out, seen = [], set()
    for p in prs:
        if p["id"] not in seen and p["spare_id"] in spare_ids:
            seen.add(p["id"])
            out.append(p)
    return out


# --- what the ticket page shows about its parts ---------------------------------
def ticket_parts(conn, ticket_id):
    """Every spare request of a ticket with who it waits on since when, the PRs it
    waits for, and the parts still out on the ticket."""
    t = conn.execute("SELECT id, status, closed_at, assigned_to FROM mnt_tickets WHERE id=?",
                     (ticket_id,)).fetchone()
    if not t:
        return None
    reqs = [dict(r) for r in conn.execute(
        "SELECT * FROM mnt_requests WHERE ticket_id=? ORDER BY id DESC", (ticket_id,)).fetchall()]
    ids = [r["id"] for r in reqs]
    lines, rungs = {}, {}
    if ids:
        ph = ",".join("?" * len(ids))
        for it in conn.execute(f"SELECT request_id, spare_id FROM mnt_request_items WHERE request_id IN ({ph})",
                               tuple(ids)).fetchall():
            lines.setdefault(it["request_id"], []).append(it["spare_id"])
        for a in conn.execute(f"SELECT * FROM mnt_approvals WHERE request_id IN ({ph}) ORDER BY level, id",
                              tuple(ids)).fetchall():
            rungs.setdefault(a["request_id"], []).append(a)
    short = [s for r in reqs if r["status"] == "out_of_stock" for s in lines.get(r["id"], [])]
    prs = linked_prs(conn, short)
    for r in reqs:
        ap = rungs.get(r["id"], [])
        pending = next((a for a in ap if a["status"] == "pending"), None)
        r["rung"] = dict(pending) if pending and r["status"] == "waiting_approval" else None
        if r["rung"]:
            signed = [a["decided_at"] for a in ap if a["level"] < pending["level"] and a["decided_at"]]
            r["since"] = max(signed) if signed else pending["created_at"] or r["created_at"]
        else:
            r["since"] = r["decided_at"] or r["created_at"]
        back = [a for a in ap if a["status"] == "returned"]
        r["question"] = back[-1]["comment"] if back and r["status"] == "returned" else None
        r["prs"] = prs_for(prs, set(lines.get(r["id"], []))) if r["status"] == "out_of_stock" else []
    issued = conn.execute(
        "SELECT s.id spare_id, s.code, s.name, -SUM(m.qty) qty FROM mnt_stock_movements m "
        "JOIN mnt_spare_parts s ON s.id=m.spare_id WHERE m.ticket_id=? AND m.type IN ('issue','return') "
        "GROUP BY s.id, s.code, s.name HAVING -SUM(m.qty)>0 ORDER BY s.code", (ticket_id,)).fetchall()
    closed = t["status"] == "closed"
    return {"reqs": reqs, "issued": [dict(i) for i in issued], "ticket": dict(t),
            "returnable": bool(issued) and t["status"] not in ("cancelled", "rejected")
            and (not closed or svc.return_window_open(t["closed_at"]))}


# --- approvals center ----------------------------------------------------------
def approval_queue(conn, user, is_admin=False):
    """Only the rung that is next in line, and only rungs this user may sign."""
    rows = conn.execute(
        "SELECT a.*, r.request_no, r.ticket_id, r.reason, r.urgency, r.technician, "
        "t.machine_code, t.ticket_no FROM mnt_approvals a JOIN mnt_requests r ON r.id=a.request_id "
        "LEFT JOIN mnt_tickets t ON t.id=r.ticket_id "
        "WHERE a.status='pending' AND r.status NOT IN ('rejected','returned','cancelled') "
        "AND NOT EXISTS (SELECT 1 FROM mnt_approvals b WHERE b.request_id=a.request_id "
        "AND b.status='pending' AND b.level < a.level) ORDER BY a.id").fetchall()
    if is_admin:
        return [dict(r) for r in rows]
    ok = {}
    for r in rows:
        role = r["approver_role"] or ""
        if role not in ok:
            ok[role] = svc._rung_signer_ok(conn, user, role)
    return [dict(r) for r in rows if ok[r["approver_role"] or ""]]


def request_lines(conn, request_ids):
    """{request_id: [item rows + avg_cost]} in one query."""
    out = {rid: [] for rid in request_ids}
    if request_ids:
        ph = ",".join("?" * len(request_ids))
        for it in conn.execute(
                f"SELECT i.*, s.avg_cost FROM mnt_request_items i LEFT JOIN mnt_spare_parts s "
                f"ON s.id=i.spare_id WHERE i.request_id IN ({ph}) ORDER BY i.id", tuple(request_ids)).fetchall():
            out.setdefault(it["request_id"], []).append(it)
    return out


# --- requests center ---------------------------------------------------------------
REQUEST_TABS = {
    "open": ("submitted", "waiting_approval", "returned", "out_of_stock", "approved", "issued"),
    "todo": ("approved",),
    "receipt": ("issued",),
    "stock": ("out_of_stock",),
    "wait": ("submitted", "waiting_approval", "returned"),
    "all": None,
}
REQUEST_LIMIT = 200


def requests_page(conn, tab):
    statuses = REQUEST_TABS.get(tab, REQUEST_TABS["open"])
    sql, args = "SELECT * FROM mnt_requests", ()
    if statuses:
        sql += " WHERE status IN (%s)" % ",".join("?" * len(statuses))
        args = statuses
    rows = conn.execute(sql + " ORDER BY id DESC LIMIT %d" % REQUEST_LIMIT, args).fetchall()
    counts = {k: conn.execute("SELECT COUNT(*) c FROM mnt_requests WHERE status IN (%s)"
                              % ",".join("?" * len(v)), v).fetchone()["c"]
              for k, v in REQUEST_TABS.items() if v}
    return rows, counts


# --- preventive maintenance ------------------------------------------------------
def pm_generate(conn, plan_id, user, ip=None):
    """One open work order per plan: a double tap, two managers or the tick get the same one.
    Returns (wo_id, '') or (existing_id, 'pm_open_exists') / (None, 'not_found'). No commit."""
    conn.execute("UPDATE mnt_pm_plans SET id=id WHERE id=?", (plan_id,))   # lock the plan row (PG)
    p = conn.execute("SELECT * FROM mnt_pm_plans WHERE id=?", (plan_id,)).fetchone()
    if not p:
        return None, "not_found"
    open_wo = conn.execute(
        "SELECT id FROM mnt_pm_work_orders WHERE plan_id=? AND COALESCE(status,'') NOT IN "
        "('completed','cancelled','missed') ORDER BY id LIMIT 1", (plan_id,)).fetchone()
    if open_wo:
        return open_wo["id"], "pm_open_exists"
    cur = conn.execute(
        "INSERT INTO mnt_pm_work_orders (plan_id,machine_id,scheduled_date,status,assigned_to,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (plan_id, p["machine_id"], p["next_due"], "scheduled", p["assigned_to"], svc._now()))
    wid = cur.lastrowid
    pm_no = svc.doc_no("PM", wid)   # from the row id: COUNT(*)+1 repeated a number after a delete
    conn.execute("UPDATE mnt_pm_work_orders SET pm_no=? WHERE id=?", (pm_no, wid))
    svc.audit(conn, user, "pm_generate", "pm_wo", wid, None, pm_no, ip=ip)
    svc._notify_people(conn, svc._usernames_for(conn, [p["assigned_to"]]), "Preventive maintenance due",
                       "%s: %s is due on %s.", "/maintenance/pm",
                       args=(pm_no, p["title"] or "", p["next_due"] or "-"), actor=user)
    return wid, ""


def pm_generate_due(conn):
    """Work orders for every active plan due today (or up to BACKLOG_DAYS late) that has none open. Idempotent:
    a second tick finds the open order and adds nothing. Returns how many were made."""
    today = now_local().date()
    made = 0
    for p in conn.execute(
            "SELECT id FROM mnt_pm_plans p WHERE active=1 AND next_due IS NOT NULL AND next_due<>'' "
            "AND next_due<=? AND next_due>=? AND NOT EXISTS (SELECT 1 FROM mnt_pm_work_orders w WHERE w.plan_id=p.id "
            "AND COALESCE(w.status,'') NOT IN ('completed','cancelled','missed')) ORDER BY next_due, id",
            (today.isoformat(), (today - timedelta(days=BACKLOG_DAYS)).isoformat())).fetchall():
        wid, err = pm_generate(conn, p["id"], SYSTEM)
        made += 0 if err else 1
    conn.commit()
    svc._flush_notes(conn)
    return made


# --- reminders for parts that stall ------------------------------------------------
def _stall_hours(conn):
    """mnt_approval_matrix.escalation_hours ("Escalates after" on the settings page), smallest active."""
    try:
        r = conn.execute("SELECT MIN(escalation_hours) h FROM mnt_approval_matrix "
                         "WHERE active=1 AND escalation_hours > 0").fetchone()
        return float(r["h"]) if r and r["h"] else STALL_DEFAULT_HOURS
    except Exception:
        return STALL_DEFAULT_HOURS


def _older(stamp, hours):
    d = svc._parse_dt(stamp)
    return bool(d) and _utcnow() - d > timedelta(hours=hours)


def _stalled(stamp, hours):
    """Past the threshold but not part of the old backlog (no reminder burst after a deploy)."""
    return _older(stamp, hours) and not _older(stamp, hours + BACKLOG_DAYS * 24)


def _remind_once(conn, kind, entity_id, usernames, title, message, link, args):
    """One reminder per stalled item, ever: the mnt_notifications row is the dedupe key."""
    if conn.execute("SELECT 1 FROM mnt_notifications WHERE entity_type=? AND entity_id=?",
                    (kind, entity_id)).fetchone():
        return 0
    svc.notify(conn, "maintenance_manager", title, message % args, kind, entity_id, "info", link)
    svc._notify_people(conn, usernames, title, message, link, args=args)
    return 1


def stall_sweep(conn):
    """Pending rung / approved-not-issued / issued-not-received older than the matrix's
    escalation hours: one reminder to whoever holds it up (managers copied on the rung)."""
    hours, sent = _stall_hours(conn), 0
    managers = people.usernames(people.managers(conn))
    for a in approval_queue(conn, None, is_admin=True):
        prev = conn.execute("SELECT MAX(decided_at) d FROM mnt_approvals WHERE request_id=? AND level<?",
                            (a["request_id"], a["level"] or 1)).fetchone()["d"]
        if _stalled(prev or a["created_at"], hours):
            who = (svc._role_usernames(conn, a["approver_role"])
                   or svc._role_usernames(conn, svc._fallback_approver_role(conn)))
            sent += _remind_once(conn, "stall_approval", a["id"], who + managers,
                                 "Spare request still waiting", "%s is still waiting for approval.",
                                 "/maintenance/approvals", (a["request_no"],))
    store = people.usernames(people.holders(conn, "maint_store"))
    for r in conn.execute("SELECT id, request_no, ticket_id, technician, status, decided_at, created_at "
                          "FROM mnt_requests WHERE status IN ('approved','issued')").fetchall():
        if not _stalled(r["decided_at"] or r["created_at"], hours):
            continue
        if r["status"] == "approved":
            sent += _remind_once(conn, "stall_issue", r["id"], store, "Spare request still waiting",
                                 "%s is approved and still waiting to be issued.",
                                 "/maintenance/requests?s=todo", (r["request_no"],))
        else:
            sent += _remind_once(conn, "stall_receive", r["id"],
                                 svc._tech_usernames(conn, r["ticket_id"], r["technician"]),
                                 "Spare request still waiting",
                                 "%s: parts were issued. Please confirm you received them.",
                                 f"/maintenance/tickets/{r['ticket_id']}", (r["request_no"],))
    conn.commit()
    svc._flush_notes(conn)
    return sent


def sweep():
    """Background tick (app/approvals/scheduler.py): due PM work orders + stalled-parts reminders."""
    conn = get_db()
    try:
        out = {"pm": pm_generate_due(conn)}
        out["stalls"] = stall_sweep(conn)
        return out
    except Exception:
        svc._PENDING_NOTES.pop(conn, None)
        conn.rollback()
        raise
    finally:
        conn.close()

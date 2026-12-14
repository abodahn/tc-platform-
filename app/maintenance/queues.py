"""Ticket queues: list filters, SLA/age marks, technician workload, 'your turn'.

Shared by the tickets board/list, the dashboard, /floor and /my-work so they all
count the same tickets the same way. People are found by PERMISSION (people.py).
"""
from datetime import datetime, timezone

from app.maintenance import constants as C
from app.maintenance import people

DONE = ("closed", "cancelled", "rejected")
# Out of the technician's hands: waiting for the test, then for the manager's Close.
WAITING_OTHERS = ("testing", "resolved")
# The board's "Spare & Approval" column; the dashboard tile counts the same set.
PARTS = ("spare_required", "waiting_stock", "waiting_approval", "approved_issue")
# Statuses where the assigned technician has the next step.
TECH_ACTS = ("assigned", "diagnosis", "spare_required", "parts_issued", "repair")
PAGE = 100
CHIPS = ("mine", "none", "reported", "close", "parts", "overdue")


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _ph(seq):
    return ",".join("?" * len(seq))


def me(user):
    """The two spellings a ticket may store for this user (username, display name)."""
    un = user.get("username") or ""
    return un, (user.get("full_name") or "").strip() or un


def ticket_where(args, user, now=None):
    """request.args -> (WHERE sql, params). Default: open tickets only."""
    w, p = ["is_active=1"], []
    status, f = args.get("status") or "", args.get("f") or ""
    if status == "open":
        w.append("status NOT IN (%s)" % _ph(DONE)); p += DONE
    elif status == "parts":
        w.append("status IN (%s)" % _ph(PARTS)); p += PARTS
    elif status in C.TICKET_STATUSES:
        w.append("status=?"); p.append(status)
    elif not args.get("closed"):
        w.append("status NOT IN (%s)" % _ph(DONE)); p += DONE
    if args.get("priority") in C.PRIORITIES:
        w.append("priority=?"); p.append(args["priority"])
    mine = me(user)
    if f == "mine":
        w.append("assigned_to IN (?,?)"); p += mine
    elif f == "none":
        w.append("COALESCE(assigned_to,'')=''")
    elif f == "reported":
        w.append("(requester_user_id=? OR requester IN (?,?))"); p += [user.get("id") or -1, *mine]
    elif f == "close":
        w.append("status='resolved'")
    elif f == "parts":
        w.append("status IN (%s)" % _ph(PARTS)); p += PARTS
    elif f == "overdue":
        w.append("resolution_due IS NOT NULL AND resolution_due < ? AND status NOT IN (%s)"
                 % _ph(DONE + WAITING_OTHERS)); p += [now or now_utc(), *DONE, *WAITING_OTHERS]
    if (args.get("tech") or "").strip():
        # the technician column may hold his username (older rows / machine screen)
        w.append("(assigned_to=? OR assigned_to IN (SELECT username FROM users WHERE full_name=?))")
        p += [args["tech"].strip()] * 2
    if (args.get("line") or "").strip():
        w.append("line_no=?"); p.append(args["line"].strip())
    term = (args.get("q") or "").strip().lower()[:60]
    if term:
        like = "%" + term + "%"
        w.append("(LOWER(COALESCE(ticket_no,'')) LIKE ? OR LOWER(COALESCE(machine_code,'')) LIKE ? "
                 "OR LOWER(COALESCE(work_order_no,'')) LIKE ? OR LOWER(COALESCE(description,'')) LIKE ?)")
        p += [like] * 4
    return " AND ".join(w), p


def age(created_at, now):
    """(number, unit) with unit m/h/d, or None when the date can't be read."""
    try:
        a = datetime.strptime(created_at[:19], "%Y-%m-%d %H:%M:%S")
        b = datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    mins = max(0, int((b - a).total_seconds() // 60))
    if mins < 60:
        return mins, "m"
    if mins < 1440:
        return mins // 60, "h"
    return mins // 1440, "d"


def decorate(rows, now=None):
    """Rows -> dicts with .age and .overdue (open, not yet repaired, past resolution_due)."""
    now = now or now_utc()
    out = []
    for r in rows:
        d = dict(r)
        live = d.get("status") not in DONE + WAITING_OTHERS
        d["overdue"] = bool(live and d.get("resolution_due") and d["resolution_due"] < now)
        d["age"] = age(d.get("created_at"), now) if d.get("status") not in DONE else None
        out.append(d)
    return out


def workload(conn):
    """One row per technician (by permission): open tickets and the job he is on now."""
    techs = people.technicians(conn)
    if not techs:
        return []
    counts = {r["assigned_to"]: r["c"] for r in conn.execute(
        "SELECT assigned_to, COUNT(*) c FROM mnt_tickets WHERE is_active=1 AND assigned_to IS NOT NULL "
        "AND status NOT IN (%s) GROUP BY assigned_to" % _ph(DONE + WAITING_OTHERS),
        DONE + WAITING_OTHERS).fetchall()}
    try:   # a session forgotten > 12h is not "working now"
        from app.maintenance.machine_screen import auto_close_stale
        auto_close_stale(conn)
    except Exception:
        pass
    now_on = {}
    for r in conn.execute(
            "SELECT u.username, t.id AS ticket_id, t.ticket_no, t.machine_code, l.started_at "
            "FROM mnt_labour l JOIN users u ON u.id = l.user_id JOIN mnt_tickets t ON t.id = l.ticket_id "
            "WHERE l.ended_at IS NULL ORDER BY l.id").fetchall():
        now_on[r["username"]] = dict(r)
    out = []
    for t in techs:
        n = counts.get(t["name"], 0) + (counts.get(t["username"], 0) if t["username"] != t["name"] else 0)
        out.append({"username": t["username"], "name": t["name"], "open": n, "now": now_on.get(t["username"])})
    out.sort(key=lambda x: (x["now"] is None, -x["open"], x["name"].lower()))
    return out


def close_queue(conn, limit=10):
    """Repaired and tested: waiting for a manager's Close, oldest first."""
    return conn.execute(
        "SELECT id, ticket_no, machine_code, status, priority, testing_done_at FROM mnt_tickets "
        "WHERE is_active=1 AND status='resolved' "
        "ORDER BY COALESCE(testing_done_at, created_at) LIMIT ?", (limit,)).fetchall()


def my_turn(t, user):
    """'fix' (my repair job), 'try' (I reported it: try the machine) or None."""
    mine = me(user)
    if t["assigned_to"] in mine and t["status"] in TECH_ACTS:
        return "fix"
    reporter = (t["requester_user_id"] and t["requester_user_id"] == user.get("id")) or t["requester"] in mine
    if t["status"] == "testing" and reporter and t["assigned_to"] not in mine:
        return "try"
    return None


if __name__ == "__main__":   # self-check: python -m app.maintenance.queues
    assert age("2026-01-01 10:00:00", "2026-01-01 10:30:00") == (30, "m")
    assert age("2026-01-01 10:00:00", "2026-01-03 11:00:00") == (2, "d")
    assert age(None, "2026-01-01 10:00:00") is None
    u = {"id": 7, "username": "ali", "full_name": "Ali T"}
    sql, p = ticket_where({}, u)
    assert "NOT IN" in sql and p == list(DONE)
    sql, p = ticket_where({"closed": "1", "f": "mine", "q": "M-1"}, u)
    assert "NOT IN" not in sql and p[:2] == ["ali", "Ali T"] and p[-1] == "%m-1%"
    assert my_turn({"assigned_to": "Ali T", "status": "repair", "requester": "x", "requester_user_id": 1}, u) == "fix"
    assert my_turn({"assigned_to": "Bob", "status": "testing", "requester": "z", "requester_user_id": 7}, u) == "try"
    assert my_turn({"assigned_to": "Ali T", "status": "testing", "requester": "Ali T", "requester_user_id": 7}, u) is None
    print("PASS queues")

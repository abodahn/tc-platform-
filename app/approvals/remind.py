# -*- coding: utf-8 -*-
"""Reminder button (owner 2026-12-15): anyone who may open a request that has sat
at the same signature for 2+ days can buzz whose turn it is — a critical bell row
that pushes to their phone/PC with a sound and stays on screen.

One reminder per request every COOLDOWN_H hours (from anyone), so it cannot be
used to spam. Never while on hold (the wait is deliberate) and never at the top
signatures (C.NO_REMIND_BUTTON_STAGES: CEO, Board and — owner 2026-12-15 — the
CFO, though the overdue emails still reach the CFO)."""
from app.db import get_db
from app.approvals import constants as C
from app.approvals import services as svc

COOLDOWN_H = 4
MARK = "buzz=1"          # in the row's link: push.py / sw.js / app.js treat it as a buzz


def _rungs(steps, pr):
    """The pending steps at the request's current position (parallel rungs too)."""
    return [s for s in steps if s["status"] == "pending" and s["seq"] == pr["current_seq"]]


def _age_days(rungs, pr):
    hrs = [svc._age_hours(s["activated_at"] or pr["submitted_at"]) for s in rungs]
    hrs = [h for h in hrs if h is not None]
    return min(hrs) / 24.0 if hrs else None


def _base(pr, rungs):
    """(days, stages) when this request may be buzzed at all, else None."""
    if pr["status"] != "pending" or (pr.get("hold_reason") or "").strip() or not rungs:
        return None
    if any(s["stage"] in C.NO_REMIND_BUTTON_STAGES for s in rungs):
        return None
    days = _age_days(rungs, pr)
    if days is None or days * 24 < C.SLA_HOURS_PER_STAGE:
        return None
    return int(days), list(dict.fromkeys(s["stage"] for s in rungs))


def _last_sent(conn, ids):
    """{pr_id: hours since the last reminder} for requests buzzed recently."""
    if not ids:
        return {}
    rows = conn.execute(
        "SELECT pr_id, MAX(created_at) AS t FROM pr_events WHERE action='reminder' "
        "AND pr_id IN (%s) GROUP BY pr_id" % ",".join("?" * len(ids)), tuple(ids)).fetchall()
    out = {}
    for r in rows:
        h = svc._age_hours(r["t"])
        if h is not None and h < COOLDOWN_H:
            out[r["pr_id"]] = h
    return out


def list_state(prs, steps, waiting, user):
    """{pr_id: {'days', 'sent'}} for the list rows that show the button. `steps`
    and `waiting` come from svc.waiting_on (no extra query but the cooldown one).
    Hidden from the people it would buzz (they see their own queue)."""
    me = (user or {}).get("username")
    cand = {}
    for pr in prs:
        b = _base(pr, _rungs(steps.get(pr["id"], []), pr))
        w = waiting.get(pr["id"]) or {}
        if b and w.get("kind") == "sign" and me not in (w.get("users") or ()):
            cand[pr["id"]] = {"days": b[0], "sent": False}
    if cand:
        conn = get_db()
        try:
            for pid in _last_sent(conn, list(cand)):
                cand[pid]["sent"] = True
        finally:
            conn.close()
    return cand


def page_state(pr, steps, user):
    """The same for the request page: None, or {'days', 'sent'}."""
    b = _base(pr, _rungs(steps, pr))
    if not b:
        return None
    conn = get_db()
    try:
        targets = _targets(conn, pr)
        if not targets or (user or {}).get("username") in targets:
            return None
        return {"days": b[0], "sent": pr["id"] in _last_sent(conn, [pr["id"]])}
    finally:
        conn.close()


def _targets(conn, pr):
    rows = conn.execute("SELECT * FROM pr_steps WHERE pr_id=? AND status='pending' AND seq=? "
                        "ORDER BY id", (pr["id"], pr["current_seq"])).fetchall()
    people, cache = set(), {}
    for s in rows:
        people |= svc._step_notify(conn, pr, s, cache)
    return people - {pr["requester"]}


def send(pr_id, user, ip=None):
    """(ok, code). Codes: sent | not_found | forbidden | not_due | too_soon | nobody."""
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not row:
            return False, "not_found"
        pr = dict(row)
        if not svc.can_view_pr(user, pr):
            return False, "forbidden"
        steps = [dict(s) for s in conn.execute("SELECT * FROM pr_steps WHERE pr_id=?", (pr_id,))]
        b = _base(pr, _rungs(steps, pr))
        if not b:
            return False, "not_due"
        if _last_sent(conn, [pr_id]):
            return False, "too_soon"
        targets = _targets(conn, pr)
        me = user.get("username")
        if not targets or me in targets:
            return False, "nobody"
        days, stages = b
        who = user.get("full_name") or me
        where = " + ".join(svc.stage_label(s) for s in stages)
        svc.notify_users(conn, targets, "critical", f"Reminder: {pr['pr_no']}",
                         f"{who} is waiting on {pr['pr_no']} — it has been at {where} "
                         f"for {days} days. Please sign it.",
                         link=svc._sign_link(pr_id) + "&" + MARK, email=False, personal=True)
        svc.audit(conn, pr_id, me, "reminder",
                  f"Reminder sent to {', '.join(sorted(targets))} ({days} days at {where})", ip)
        conn.commit()
        return True, "sent"
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

# -*- coding: utf-8 -*-
"""
TC Platform — "Where is my request?": the requester's tracker and its ETA.

WHAT IT ANSWERS. The question a requester walks down the corridor to ask: which
signature is my request on, how long has it sat there, and when will it be done.
The ladder panel further down the request page answers "who signed what"; this
answers "where is it and when".

THE ESTIMATE. For every rung still ahead, the MEDIAN time that stage took
(pr_steps.activated_at -> acted_at) on requests that went on to be approved, over
the last 90 days, summed from now. The median, not the mean: one request parked
over a three-week holiday would drag a mean for months. A stage with fewer than
MIN_SAMPLES signatures in the window has no history worth quoting, so it falls
back to C.SLA_HOURS_PER_STAGE — the time the plant has agreed a rung may take.
On the current rung only what is LEFT of its median counts (never below zero).

WHEN THERE IS NO ESTIMATE, the page says why instead of printing a date it cannot
stand behind: a draft has not entered the ladder, a held request's clock is
stopped by a person, a rejected one is back with the requester, a cancelled one
is finished.

COST. The medians and the two aging knobs are ONE query each, cached per process
for CACHE_SECONDS: they move by a signature or two a day, and the request page is
the hottest read in the module. The per-request part reads only rows the page
already has. row_status() for a list costs one query for the whole list, or none
when it is handed the steps svc.waiting_on() already read.

Times are the UTC stamps the engine writes; a date shown is the UTC date. The
output carries no text, only stage keys, numbers and dates, so the template
renders them in the reader's language.
"""
import statistics
import time
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.approvals import constants as C
from app.approvals import services as svc
from app.timefmt import TZ as _TZ

WINDOW_DAYS = 90
MIN_SAMPLES = 5
CACHE_SECONDS = 600
_TS = "%Y-%m-%d %H:%M:%S"

# Requests that made it through the ladder: their rungs are the history.
_DONE_STATUSES = svc._HISTORY_STATUSES

_CACHE = {}


def _parse(ts):
    try:
        return datetime.strptime(str(ts)[:19], _TS).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _day(dt):
    """The company-clock calendar day of a UTC instant (a 00:30 Cairo signature is today)."""
    return dt.astimezone(_TZ).date()


def _hours(a, b):
    a, b = _parse(a), _parse(b)
    return None if a is None or b is None else max(0.0, (b - a).total_seconds() / 3600.0)


def stats(conn=None, now=None, refresh=False):
    """{"median": {stage: hours}, "samples": {stage: n}, "warn": d, "overdue": d},
    cached CACHE_SECONDS per process. `refresh` drops the cache (tests, admin)."""
    t = time.monotonic()
    if not refresh and _CACHE.get("at") and t - _CACHE["at"] < CACHE_SECONDS:
        return _CACHE["data"]
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=WINDOW_DAYS)).strftime(_TS)
    own = conn is None
    conn = conn or get_db()
    try:
        ph = ",".join("?" * len(_DONE_STATUSES))
        rows = conn.execute(
            "SELECT s.stage, s.activated_at, s.acted_at FROM pr_steps s "
            "JOIN pr_requests p ON p.id = s.pr_id "
            "WHERE s.status = 'approved' AND s.activated_at IS NOT NULL "
            "AND s.acted_at IS NOT NULL AND s.acted_at >= ? "
            "AND p.status IN (%s)" % ph, (cutoff,) + tuple(_DONE_STATUSES)).fetchall()
        try:
            knobs = {r["key"]: r["value"] for r in conn.execute(
                "SELECT key, value FROM proc_settings WHERE key IN (?, ?)",
                ("aging_warn_days", "aging_overdue_days")).fetchall()}
        except Exception:       # settings table not created yet: the defaults
            knobs = {}
    finally:
        if own:
            conn.close()
    by_stage = {}
    for r in rows:
        h = _hours(r["activated_at"], r["acted_at"])
        if h is not None:
            by_stage.setdefault(r["stage"], []).append(h)
    data = {"median": {k: statistics.median(v) for k, v in by_stage.items()},
            "samples": {k: len(v) for k, v in by_stage.items()},
            "warn": int(svc.num_setting(None, "aging_warn_days", rows=knobs)),
            "overdue": int(svc.num_setting(None, "aging_overdue_days", rows=knobs))}
    _CACHE.update(at=t, data=data)
    return data


def stage_hours(stage, st):
    """Expected hours for one rung of `stage`: its median when the window holds
    enough signatures, else the agreed SLA."""
    if st["samples"].get(stage, 0) >= MIN_SAMPLES:
        return st["median"][stage]
    return float(C.SLA_HOURS_PER_STAGE)


def tracker(pr, steps, st=None, now=None):
    """The tracker for one request, from the header and steps already loaded.

    Returns {"state", "rungs", "eta", "approved_on"}. state: draft | pending |
    held | rejected | cancelled | complete. Each rung: {"stages": [keys], "state":
    done|current|upcoming|rejected, "signed": date, "took_h", "waited_h", "days",
    "tone": ok|warn|crit, "expected": date}. eta is a date or None."""
    now = now or datetime.now(timezone.utc)
    st = st or stats()
    status = pr.get("status") or "draft"
    held = status == "pending" and bool(pr.get("hold_reason"))
    if status == "pending":
        state = "held" if held else "pending"
    elif status in ("draft", "rejected", "cancelled"):
        state = status
    elif status in _DONE_STATUSES or status == "received":
        state = "complete"
    else:
        state = status
    seqs = {}
    for s in steps:
        if s.get("status") != "skipped":
            seqs.setdefault(s.get("seq") or 0, []).append(s)
    rungs, ahead_h = [], 0.0
    for seq in sorted(seqs):
        grp = seqs[seq]
        r = {"seq": seq, "stages": list(dict.fromkeys(s["stage"] for s in grp)),
             "signed": None, "took_h": None, "waited_h": None, "days": None,
             "tone": "ok", "expected": None}
        if any(s.get("status") == "rejected" for s in grp):
            r["state"] = "rejected"
        elif all(s.get("status") == "approved" for s in grp):
            r["state"] = "done"
            acted = max((s.get("acted_at") or "") for s in grp)
            r["signed"] = _day(_parse(acted)) if _parse(acted) else None
            took = [_hours(s.get("activated_at"), s.get("acted_at")) for s in grp]
            took = [h for h in took if h is not None]
            r["took_h"] = max(took) if took else None
        elif status == "pending" and seq == pr.get("current_seq"):
            r["state"] = "current"
            start = min(((s.get("activated_at") or pr.get("submitted_at") or "")
                         for s in grp if s.get("status") == "pending"), default="")
            started = _parse(start)
            waited = max(0.0, (now - started).total_seconds() / 3600.0) if started else 0.0
            r["waited_h"] = waited
            r["days"] = int(waited // 24)
            # On hold the clock is stopped (reminders paused, resume resets it): no ageing colour.
            r["tone"] = ("ok" if held else
                         "crit" if waited >= st["overdue"] * 24 else
                         "warn" if waited >= st["warn"] * 24 else "ok")
            ahead_h += max(max((stage_hours(s["stage"], st) for s in grp
                                if s.get("status") == "pending"), default=0.0) - waited, 0.0)
        else:
            r["state"] = "upcoming"
            ahead_h += max(stage_hours(s["stage"], st) for s in grp)
            r["expected"] = _day(now + timedelta(hours=ahead_h))
        rungs.append(r)
    has_current = any(r["state"] == "current" for r in rungs)
    eta = _day(now + timedelta(hours=ahead_h)) if state == "pending" and has_current else None
    if state != "pending":      # no dates promised for a stopped clock
        for r in rungs:
            r["expected"] = None
    approved = _parse(pr.get("approved_at"))
    return {"state": state, "rungs": rungs, "eta": eta,
            "approved_on": _day(approved) if approved and state == "complete" else None}


def row_status(prs, now=None, steps=None):
    """{pr_id: {"stages": [(key, label)], "days": n, "tone", "eta": date}} for the pending,
    not-held requests in `prs` — the one-line status on the requester's lists.
    One query for the whole list (plus the cached stats); none when `steps` is the
    {pr_id: [step rows]} that svc.waiting_on(prs, steps_out=...) already read."""
    live = [p for p in prs if p.get("status") == "pending" and not p.get("hold_reason")]
    if not live:
        return {}
    if steps is not None:
        st, by_pr = stats(), steps
    else:
        conn = get_db()
        try:
            st = stats(conn)
            ph = ",".join("?" * len(live))
            rows = conn.execute(
                "SELECT pr_id, seq, stage, status, activated_at, acted_at FROM pr_steps "
                "WHERE pr_id IN (%s) ORDER BY pr_id, seq, id" % ph,
                tuple(p["id"] for p in live)).fetchall()
        finally:
            conn.close()
        by_pr = {}
        for r in rows:
            by_pr.setdefault(r["pr_id"], []).append(dict(r))
    out = {}
    for p in live:
        t = tracker(p, by_pr.get(p["id"], []), st, now)
        cur = next((r for r in t["rungs"] if r["state"] == "current"), None)
        if cur:
            out[p["id"]] = {"stages": [(k, C.stage_label(k)) for k in cur["stages"]],
                            "days": cur["days"],
                            "tone": cur["tone"], "eta": t["eta"]}
    return out

# -*- coding: utf-8 -*-
"""
TC Platform — approval bottleneck report (/procurement/bottlenecks), management only.

WHO. super_admin and proc_admin holders (owner rule: time-in-stage data is the
super admin's territory, proc_admin is management). The per-PERSON table is the
super admin's alone; everyone else gets signer ROLES. No money anywhere.

WHAT IS ONE "WAIT". One activation of one rung: from the moment it landed on the
signer's desk to the signature (or rejection). Calendar hours.

WHY NOT pr_steps ALONE. pr_steps keeps only the LATEST activation of a rung: a
send-back wipes acted_at and restarts activated_at, resubmission after a
rejection deletes every row, and a resume restarts activated_at. So completed
waits are rebuilt per request from the immutable trails, in time order:
  * pr_sign_events (seq < 1000 — porev uses 1000+ for PO revisions): every
    signature / rejection ever given = the END of one wait;
  * pr_events 'submitted' / 'sent_back': a rung (re)lands -> the clock
    restarts; 'held' stops it, 'resumed' restarts it (the pre-hold part is
    kept, the held time is not) — so on-hold time and draft time (before
    'submitted') are never counted, and every send-back loop is its own wait.
    A send-back (or a cancel) also ENDS the sender's wait: that one counts too
    (stage from the "Sent back from X" detail), with no signer;
  * 'signatures_recollected' restarts the clock only when it drops the request
    BELOW the live rung (the next sign is on a lower rung); a co-signer
    withdrawn on the live rung leaves the rung's clock running (that co-signer's
    re-sign is then measured from when the rung opened);
  * 'item_control_added' that becomes the current rung ("now waits for their
    signature"): the displaced rung's wait so far is parked and resumes after
    the Item control signature, so each rung keeps its own hours;
  * a sign closes its rung when every stage pr_steps lists on that seq has
    signed, or the NEXT sign is on another rung (or, for the last one, the
    request has moved on) — so parallel signers on one rung each wait from
    when the rung opened.
pr_steps rows signed before pr_sign_events existed (no matching event) join the
same timeline as signs. A wait with no start in the trail (legacy request) falls
back to the row's activated_at, else the request's submitted_at.

OPEN waits (the rung a pending request is on right now) come straight from
pr_steps.activated_at -> now, or -> held_at while it is on hold (the clock is
stopped). A resume restarts activated_at, so the pre-hold part of an open,
resumed rung is not in that figure.

A wait reopened by a stock-issue reversal is not a clock event (rare).

COST. Five queries for the whole report, whatever the period: requests, sign
events (+ signer role via a users join), trail markers, steps, the two aging knobs.
"""
import io
import math
import statistics
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, render_template, request, send_file

from app.auth import login_required, permission_required, current_user
from app.db import get_db
from app.approvals import constants as C
from app.approvals import services as svc

bp = Blueprint("proc_bottleneck", __name__, url_prefix="/procurement")

DEFAULT_DAYS = 90
MAX_DAYS = 400
SLOWEST_N = 10
TREND_STAGES = 6
_TS = "%Y-%m-%d %H:%M:%S"
_SIGN_SEQ_MAX = 1000                        # porev.py: PO revision signs are 1000+
_MARKS = ("submitted", "sent_back", "reopened", "signatures_recollected", "held", "resumed",
          "item_control_added", "cancelled")
_FLOOR = date(2000, 1, 1)                   # ?from / ?to below this are typos (and overflow)
_PRIO = ("top_urgent", "urgent", "normal")
# Global search (routes/main.py search()), every reader language.
SEARCH_TERMS = ("approval bottlenecks bottleneck slowest stage time in stage waiting "
                "اختناقات الاعتماد أبطأ مرحلة زمن الانتظار "
                "onay darboğazları en yavaş aşama bekleme")

# Requests the period touches: a wait ended in it, or one is open now.
_REL = ("SELECT pr_id FROM pr_sign_events WHERE created_at >= ? AND created_at < ? AND seq < %d "
        "UNION SELECT pr_id FROM pr_steps WHERE acted_at >= ? AND acted_at < ? "
        "UNION SELECT pr_id FROM pr_events WHERE action IN ('sent_back', 'cancelled') "
        "AND created_at >= ? AND created_at < ? "
        "UNION SELECT id FROM pr_requests WHERE status = 'pending'" % _SIGN_SEQ_MAX)


def _parse(ts):
    try:
        return datetime.strptime(str(ts)[:19], _TS).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _h(a, b):
    return max(0.0, (b - a).total_seconds() / 3600.0)


def _day(s, fallback):
    try:
        return date.fromisoformat(str(s or "").strip()[:10])
    except ValueError:
        return fallback


def period(args, now):
    """(from_date, to_date) from ?from=&to=, default the last 90 days, at most 400."""
    args = args or {}
    today = now.date()
    to = min(max(_day(args.get("to"), today), _FLOOR), today)
    frm = _day(args.get("from"), None)
    frm = to - timedelta(days=DEFAULT_DAYS - 1) if frm is None else min(max(frm, _FLOOR), today)
    if frm > to:                                # both already within [_FLOOR, today]
        frm, to = to, frm
    frm = max(frm, to - timedelta(days=MAX_DAYS - 1), _FLOOR)
    return frm, to


def _sender(detail, stages):
    """The stage a send-back came FROM, read off "Sent back from <label> to ..."."""
    d = detail or ""
    hit = [st for st in stages if d.startswith("Sent back from %s to " % C.stage_label(st))]
    return max(hit, key=lambda st: len(C.stage_label(st))) if hit else None


def _waits(pr, signs, marks, legacy_start, rungs=None):
    """Completed waits of one request, rebuilt from its trail (see module doc).
    `rungs`: {seq: {stage, ...}} from the request's pr_steps."""
    rungs = rungs or {}
    seqs = sorted(rungs)
    stages = set().union(*rungs.values()) if rungs else set()
    evs = sorted([(s["t"], 0, i, "sign", s) for i, s in enumerate(signs)]
                 + [(m["t"], 1, i, m["action"], m) for i, m in enumerate(marks)],
                 key=lambda e: e[:3])
    nseq, upcoming = [None] * len(evs), None    # seq of the next sign after each event
    for k in range(len(evs) - 1, -1, -1):
        nseq[k] = upcoming
        if evs[k][3] == "sign":
            upcoming = evs[k][4]["seq"]
    start, accum, running, live, got, carry, out = None, 0.0, False, None, set(), 0.0, []
    for k, (t, _o, _i, act, s) in enumerate(evs):
        if act == "submitted":
            start, accum, running, live, got, carry = t, 0.0, True, (seqs[0] if seqs else None), set(), 0.0
        elif act in ("sent_back", "cancelled"):
            st = _sender(s.get("detail"), stages) if act == "sent_back" else None
            st = st or min(rungs.get(live) or [""])
            if running and start and st:        # the sender's (or cancelled rung's) wait ends here
                out.append({"t": t, "key": None, "pr_id": pr.get("id"), "seq": live, "stage": st,
                            "action": act, "user": "", "name": "", "role": "",
                            "hours": accum + _h(start, t)})
            if act == "sent_back":
                start, accum, running, live, got, carry = t, 0.0, True, None, set(), 0.0
            else:
                start, accum, running = None, 0.0, False
        elif act == "signatures_recollected":
            n = nseq[k]
            if live is None or n is None or n < live:   # dropped below the live rung: it re-lands
                start, accum, running, live, got, carry = t, 0.0, True, n, set(), 0.0
        elif act == "item_control_added":
            if "now waits for their signature" in (s.get("detail") or "") and running and start:
                carry, start, accum = accum + _h(start, t), t, 0.0
        elif act == "held":
            if running and start:
                accum += _h(start, t)
            running = False
        elif act == "resumed":
            start, running = t, True
        elif act == "reopened":                 # a rejection undone: the rung waits again
            start, accum, running, live, got, carry = t, 0.0, True, None, set(), 0.0
        else:
            if start is None:                   # legacy: nothing in the trail opened it
                start = legacy_start.get(s["key"]) or _parse(pr.get("submitted_at")) or t
                running = True
            out.append(dict(s, hours=accum + (_h(start, t) if running else 0.0)))
            if s["action"] == "reject":         # back with the requester: no clock till resubmit
                start, accum, running, live, got = None, 0.0, False, None, set()
                continue
            if live != s["seq"]:
                got = set()
            live = s["seq"]
            got.add(s["stage"])
            after = nseq[k]
            if after is None and pr.get("status") == "pending":
                after = pr.get("current_seq")
            need = rungs.get(s["seq"])
            if (need and need <= got) or after != s["seq"]:     # rung complete: the next opens now
                start, running, got = t, True, set()
                accum, carry = (carry, 0.0) if s["stage"] == C.ITEM_CONTROL_STAGE else (0.0, carry)
                live = next((q for q in seqs if q > s["seq"]), None)
    return out


def _load(conn, frm_ts, to_ts):
    p = (frm_ts, to_ts) * 3
    prs = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, pr_no, title, department, priority, status, current_seq, submitted_at, "
        "hold_reason, held_at FROM pr_requests WHERE COALESCE(is_active, 1) = 1 "
        "AND id IN (%s)" % _REL, p).fetchall()}
    signs = conn.execute(
        "SELECT e.pr_id, e.seq, e.stage, e.action, e.signer, e.signer_name, e.created_at, "
        "u.role AS role, u.full_name AS full_name FROM pr_sign_events e "
        "LEFT JOIN users u ON u.username = e.signer "
        "WHERE e.seq < %d AND e.pr_id IN (%s)" % (_SIGN_SEQ_MAX, _REL), p).fetchall()
    ph = ",".join("?" * len(_MARKS))
    marks = conn.execute(
        "SELECT pr_id, action, detail, created_at FROM pr_events WHERE action IN (%s) "
        "AND pr_id IN (%s)" % (ph, _REL), _MARKS + p).fetchall()
    steps = conn.execute(
        "SELECT s.pr_id, s.seq, s.stage, s.status, s.activated_at, s.acted_at, "
        "s.approver_user, s.approver_name, s.approver_role, u.full_name AS full_name "
        "FROM pr_steps s LEFT JOIN users u ON u.username = s.approver_user "
        "WHERE s.pr_id IN (%s)" % _REL, p).fetchall()
    try:
        knobs = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM proc_settings WHERE key IN (?, ?)",
            ("aging_warn_days", "aging_overdue_days")).fetchall()}
    except Exception:                           # settings table not created yet
        knobs = {}
    return prs, signs, marks, steps, knobs


def _stats(hours, warn_h, over_h):
    if not hours:
        return {"n": 0, "median": None, "p90": None, "warn_pct": 0, "over_pct": 0, "total": 0.0}
    s = sorted(hours)
    n = len(s)
    return {"n": n, "median": statistics.median(s), "p90": s[max(0, math.ceil(0.9 * n) - 1)],
            "warn_pct": round(100.0 * sum(1 for x in s if x >= warn_h) / n),
            "over_pct": round(100.0 * sum(1 for x in s if x >= over_h) / n),
            "total": sum(s)}


def report(args=None, lang="en", now=None, people=False, conn=None, open_waits=True):
    """Everything the page, the Excel export and the digest line need. Language
    resolved server-side only for stage / role names; the rest is numbers + keys.
    open_waits=False keeps waits still running out of the distributions."""
    now = now or datetime.now(timezone.utc)
    frm, to = period(args, now)
    frm_ts = datetime(frm.year, frm.month, frm.day, tzinfo=timezone.utc)
    to_ex = datetime(to.year, to.month, to.day, tzinfo=timezone.utc) + timedelta(days=1)
    own = conn is None
    conn = conn or get_db()
    try:
        prs, signs, marks, steps, knobs = _load(conn, frm_ts.strftime(_TS), to_ex.strftime(_TS))
    finally:
        if own:
            conn.close()
    warn_d = int(svc.num_setting(None, "aging_warn_days", rows=knobs))
    over_d = int(svc.num_setting(None, "aging_overdue_days", rows=knobs))
    warn_h, over_h = warn_d * 24.0, over_d * 24.0

    # ---- per-request trails ------------------------------------------------
    by_pr = {}
    seen = set()
    for r in signs:
        t = _parse(r["created_at"])
        if t is None or r["pr_id"] not in prs:
            continue
        key = (r["pr_id"], r["seq"], r["stage"], str(r["created_at"])[:19])
        seen.add(key)
        by_pr.setdefault(r["pr_id"], {"s": [], "m": []})["s"].append(
            {"t": t, "key": key, "pr_id": r["pr_id"], "seq": r["seq"], "stage": r["stage"],
             "action": "reject" if r["action"] == "reject" else "sign",
             "user": r["signer"] or "", "name": r["full_name"] or r["signer_name"] or r["signer"] or "",
             "role": r["role"] or ""})
    step_role, legacy_start, open_steps, rungs = {}, {}, [], {}
    for r in steps:
        if r["pr_id"] not in prs:
            continue
        rungs.setdefault(r["pr_id"], {}).setdefault(r["seq"], set()).add(r["stage"])
        acted = _parse(r["acted_at"])
        if acted and r["status"] in ("approved", "rejected"):
            key = (r["pr_id"], r["seq"], r["stage"], str(r["acted_at"])[:19])
            step_role[key] = r["approver_role"] or ""
            legacy_start[key] = _parse(r["activated_at"])
            if key not in seen:                 # signed before pr_sign_events existed
                by_pr.setdefault(r["pr_id"], {"s": [], "m": []})["s"].append(
                    {"t": acted, "key": key, "pr_id": r["pr_id"], "seq": r["seq"],
                     "stage": r["stage"], "action": "reject" if r["status"] == "rejected" else "sign",
                     "user": r["approver_user"] or "",
                     "name": r["full_name"] or r["approver_name"] or r["approver_user"] or "",
                     "role": r["approver_role"] or ""})
        pr = prs[r["pr_id"]]
        if (r["status"] == "pending" and pr["status"] == "pending"
                and r["seq"] == pr["current_seq"]):
            open_steps.append(r)
    for r in marks:
        t = _parse(r["created_at"])
        if t is not None and r["pr_id"] in by_pr:
            by_pr[r["pr_id"]]["m"].append({"t": t, "action": r["action"], "detail": r["detail"]})

    waits = []
    for pid, tr in by_pr.items():
        for w in _waits(dict(prs[pid], id=pid), tr["s"], tr["m"], legacy_start, rungs.get(pid)):
            if frm_ts <= w["t"] < to_ex:
                # the role the signer held WHEN signing (pr_steps), else today's
                w["role"] = step_role.get(w["key"]) or w["role"]
                w["open"] = False
                waits.append(w)

    opens = []
    for r in open_steps:
        pr = prs[r["pr_id"]]
        a = _parse(r["activated_at"]) or _parse(pr["submitted_at"])
        if a is None:
            continue
        held = bool((pr.get("hold_reason") or "").strip())
        end = (_parse(pr.get("held_at")) or now) if held else now
        opens.append({"pr_id": r["pr_id"], "seq": r["seq"], "stage": r["stage"],
                      "hours": _h(a, end), "held": held, "open": True,
                      "user": "", "name": "", "role": "", "t": now})
    # open waits count in the distributions only while the period reaches today
    live = opens if to_ex > now and open_waits else []
    every = waits + live

    # ---- tables --------------------------------------------------------------
    L = svc.labels(lang if lang in ("en", "ar", "tr") else "en")
    st_lbl = lambda s: L["stage"].get(s, svc.stage_label(s))      # noqa: E731
    order = {s: i for i, s in enumerate(C.LADDER_RANK)}
    for w in every:
        p = prs[w["pr_id"]]
        w["dept"] = (p.get("department") or "").strip()
        w["prio"] = p.get("priority") if p.get("priority") in _PRIO else "normal"

    def group(rows, keyf):
        g = {}
        for w in rows:
            g.setdefault(keyf(w), []).append(w["hours"])
        return {k: _stats(v, warn_h, over_h) for k, v in g.items()}

    stage_st = group(every, lambda w: w["stage"])
    open_by = {}
    for o in opens:
        open_by.setdefault(o["stage"], []).append(o)
    stages = []
    for s in sorted(set(stage_st) | set(open_by), key=lambda s: (order.get(s, len(order)), s)):
        o = open_by.get(s, [])
        row = dict(stage_st.get(s) or _stats([], warn_h, over_h), key=s, label=st_lbl(s),
                   open_n=len(o), open_held=sum(1 for x in o if x["held"]),
                   open_oldest=max((x["hours"] for x in o), default=None),
                   open_median=statistics.median([x["hours"] for x in o]) if o else None)
        stages.append(row)
    grand = sum(r["total"] for r in stages) or 0.0
    for r in stages:
        r["share"] = round(100.0 * r["total"] / grand) if grand else 0
    top = max(stages, key=lambda r: r["total"]) if grand else None

    def table(stats, label):
        rows = [dict(v, key=k, label=label(k)) for k, v in stats.items()]
        return sorted(rows, key=lambda r: (-r["total"], r["label"]))

    signed = [w for w in waits if w["action"] in ("sign", "reject")]   # a send-back wait has no signer
    roles = table(group(signed, lambda w: w["role"] or "—"),
                  lambda k: svc.role_names(k, lang) if k != "—" else "—")
    depts = table(group(every, lambda w: w["dept"] or "—"), lambda k: k)
    prios = sorted(table(group(every, lambda w: w["prio"]), lambda k: k),
                   key=lambda r: _PRIO.index(r["key"]))
    person = []
    if people:
        names = {}
        for w in signed:
            names.setdefault(w["user"] or "—", w["name"] or w["user"] or "—")
        person = table(group(signed, lambda w: w["user"] or "—"), lambda k: names.get(k, k))

    # ---- weekly trend: median hours per stage, by the week the wait ended ------
    wk0 = frm - timedelta(days=frm.weekday())
    weeks = []
    d = wk0
    while d <= to:
        weeks.append(d)
        d += timedelta(days=7)
    busiest = sorted(stage_st, key=lambda s: (-stage_st[s]["n"], order.get(s, 99)))[:TREND_STAGES]
    cells = {}
    for w in waits:
        if w["stage"] in busiest:
            wd = w["t"].date()
            cells.setdefault((w["stage"], wd - timedelta(days=wd.weekday())), []).append(w["hours"])
    peak = max((statistics.median(v) for v in cells.values()), default=0.0) or 1.0
    trend = []
    for s in sorted(busiest, key=lambda s: order.get(s, len(order))):
        pts = []
        for wk in weeks:
            v = cells.get((s, wk))
            m = statistics.median(v) if v else None
            pts.append({"week": wk, "median": m, "n": len(v or ()),
                        "pct": 0 if m is None else max(3, round(100.0 * m / peak))})
        trend.append({"key": s, "label": st_lbl(s), "points": pts,
                      "last": next((p["median"] for p in reversed(pts) if p["median"] is not None), None)})

    # ---- slowest requests: total waiting in the period ------------------------
    per = {}
    for w in every:
        e = per.setdefault(w["pr_id"], {"hours": 0.0, "n": 0, "by": {}})
        e["hours"] += w["hours"]
        e["n"] += 1
        e["by"][w["stage"]] = e["by"].get(w["stage"], 0.0) + w["hours"]
    slow = []
    for pid, e in sorted(per.items(), key=lambda kv: -kv[1]["hours"])[:SLOWEST_N]:
        p = prs[pid]
        worst = max(e["by"], key=e["by"].get)
        slow.append({"pr_id": pid, "pr_no": p.get("pr_no") or "#%s" % pid, "title": p.get("title") or "",
                     "dept": (p.get("department") or "").strip(), "status": p.get("status") or "",
                     "hours": e["hours"], "waits": e["n"], "worst": worst, "worst_label": st_lbl(worst),
                     "worst_hours": e["by"][worst], "held": bool((p.get("hold_reason") or "").strip()),
                     "prio": p.get("priority") if p.get("priority") in _PRIO else "normal"})

    alls = _stats([w["hours"] for w in every], warn_h, over_h)
    return {"from": frm.isoformat(), "to": to.isoformat(), "warn_days": warn_d, "overdue_days": over_d,
            "n": alls["n"], "median": alls["median"], "over_pct": alls["over_pct"],
            "n_open": len(opens), "n_held": sum(1 for o in opens if o["held"]),
            "n_loops": sum(1 for m in marks if m["action"] == "sent_back"
                           and frm_ts <= (_parse(m["created_at"]) or now) < to_ex),
            "stages": stages, "top": top, "roles": roles, "depts": depts, "prios": prios,
            "people": person, "trend": trend, "weeks": weeks, "slowest": slow}


def slowest_stage(conn, now=None):
    """(stage, median hours) of the slowest rung over the last 7 days, or None —
    the weekly digest's one line. Only waits that ENDED this week: a request
    sitting untouched for months is the aging page's alert, not this week's figure."""
    now = now or datetime.now(timezone.utc)
    v = report({"from": (now - timedelta(days=6)).date().isoformat(),
                "to": now.date().isoformat()}, now=now, conn=conn, open_waits=False)
    rows = [r for r in v["stages"] if r["median"] is not None]
    if not rows:
        return None
    r = max(rows, key=lambda r: r["median"])
    return r["key"], r["median"]


def hours(v):
    """'7.5' under ten hours, '31' above — the page and the workbook agree."""
    if v is None:
        return "—"
    return ("%.1f" % v) if v < 10 else "{:,.0f}".format(v)


def xlsx(v, people=False):
    """One sheet, the page's tables stacked (values, not formulas)."""
    from app.approvals.xlsx import _Sheet
    sh = _Sheet("Bottlenecks")
    sh.title("Approval bottlenecks", "%s to %s" % (v["from"], v["to"]),
             "Calendar hours. On-hold and draft time excluded; each send-back is a new wait. "
             "Amber at %d days, red at %d." % (v["warn_days"], v["overdue_days"]))
    H = "0.0"
    std = [("Waits", None), ("Median h", H), ("P90 h", H), ("Over %d d %%" % v["warn_days"], None),
           ("Over %d d %%" % v["overdue_days"], None), ("Total h", H)]

    def rows(tbl):
        return [[r["label"], r["n"], r["median"], r["p90"], r["warn_pct"], r["over_pct"],
                 round(r["total"], 1)] for r in tbl]

    sh.line("By stage", bold=True)
    sh.table([("Stage", None)] + std + [("Share %", None), ("Open now", None), ("On hold", None),
                                        ("Oldest open h", H)],
             [rr + [r["share"], r["open_n"], r["open_held"], r["open_oldest"]]
              for rr, r in zip(rows(v["stages"]), v["stages"])], freeze=False)
    for title, key, col in (("By signer role (completed waits)", "roles", "Role"),
                            ("By department", "depts", "Department"),
                            ("By priority", "prios", "Priority")):
        sh.line(title, bold=True)
        tbl = v[key]
        if key == "prios":
            tbl = [dict(r, label=C.PRIORITY_LABELS.get(r["key"], r["key"])) for r in tbl]
        sh.table([(col, None)] + std, rows(tbl), freeze=False)
    if people and v["people"]:
        sh.line("By person (completed waits)", bold=True)
        sh.table([("Signer", None)] + std, rows(v["people"]), freeze=False)
    sh.line("Weekly median hours (by the week a wait ended)", bold=True)
    sh.table([("Stage", None)] + [(w.isoformat(), H) for w in v["weeks"]],
             [[t["label"]] + [p["median"] for p in t["points"]] for t in v["trend"]], freeze=False)
    sh.line("Slowest %d requests" % SLOWEST_N, bold=True)
    sh.table([("Request", None), ("Title", None), ("Department", None), ("Status", None),
              ("Waits", None), ("Total h", H), ("Longest at", None), ("There h", H)],
             [[r["pr_no"], r["title"], r["dept"], r["status"], r["waits"], round(r["hours"], 1),
               r["worst_label"], round(r["worst_hours"], 1)] for r in v["slowest"]],
             wrap=("Title",), freeze=False)
    return sh.save()


@bp.route("/bottlenecks")
@bp.route("/bottlenecks.xlsx", endpoint="export")
@login_required
@permission_required("proc_admin")             # super_admin holds "*"
def index():
    user = current_user() or {}
    people = user.get("role") == "super_admin"   # per-person waits: the super admin only
    v = report(request.args, lang=user.get("lang_pref") or "en", people=people)
    if request.endpoint == "proc_bottleneck.export":
        from app.approvals.xlsx import MIME
        return send_file(io.BytesIO(xlsx(v, people)), mimetype=MIME, as_attachment=True,
                         download_name="procurement_bottlenecks_%s_%s.xlsx" % (v["from"], v["to"]))
    return render_template("approvals/bottleneck.html", active="proc_bottleneck", v=v,
                           people=people, fmt=hours, ladder=C.LADDER_RANK)

"""The nine USoft HR processes as a reviewable map (/hr#map) and walk-through (/hr/flow/<code>).

FLOW is the deck order. Step data comes from admin.services.matrix() + annotate(), so the
map always shows what the engine runs; the owner's own step names (hrm.flow.s.<pk>.<step>)
are shown first, the engine label is the fallback.

Privacy: step counts are company-wide, so they are only computed for unscoped users
(no department scope, no pay-group scope). Names on case rows are for hrm_admin_manage only.
Queries: step_counts() and done_30() are one GROUP BY each; case_rows() is LIMIT 200.
"""
from datetime import datetime, timedelta

from app.db import get_db, utcnow
from app.security import user_has_permission

RV, RM = "hrm_recruit_view", "hrm_recruit_manage"
OV, OM = "hrm_onboard_view", "hrm_onboard_manage"
_TIME = ("hrm_time_view",)
_PAY = ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")

# code, lane, process keys, list endpoint, its perms, start endpoint, its perms, next code
FLOW = [
    {"code": "p1-1", "lane": "p1", "keys": ("p11_requisition",), "list_ep": "hrm_recruit.requisitions",
     "list_perms": (RV,), "start_ep": "hrm_recruit.requisition_new", "start_perms": ("hrm_self", RM), "next": "p1-2"},
    {"code": "p1-2", "lane": "p1", "keys": ("p12_sourcing",), "list_ep": "hrm_recruit.vacancies",
     "list_perms": (RV,), "next": "p1-3"},
    {"code": "p1-3", "lane": "p1", "keys": ("p13_selection",), "list_ep": "hrm_recruit.applications",
     "list_perms": (RV,), "next": "p1-4"},
    {"code": "p1-4", "lane": "p1", "keys": ("p14_onboarding",), "list_ep": "hrm_onboard.plans",
     "list_perms": (OV,), "start_ep": "hrm_onboard.plan_new", "start_perms": (OM,), "next": "p2-1"},
    {"code": "p2-1", "lane": "p2", "keys": ("p21_employee_file",), "list_ep": "hrm_core.employees",
     "list_perms": ("hrm_core_view", "hrm_core_manage", "hrm_changes_manage"), "next": "p2-3"},
    {"code": "p2-2", "lane": "p2", "keys": ("p22_request",), "list_ep": "hrm_time.console",
     "list_perms": _TIME, "start_ep": "hrm_time.request_new", "start_perms": ("hrm_self", "hrm_time_manage"),
     "next": "p2-3"},
    {"code": "p2-3", "lane": "p2", "keys": ("p23_payroll",), "list_ep": "hrm_pay.payroll_index",
     "list_perms": _PAY, "next": None},
    {"code": "p2-4", "lane": "p2", "keys": ("p24_job_change",), "list_ep": "hrm_changes.changes",
     "list_perms": ("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve"), "next": "p2-3"},
    {"code": "p2-5", "lane": "p2", "keys": ("p25_exit",), "list_ep": "hrm_exit.exits",
     "list_perms": ("hrm_exit_view", "hrm_exit_manage"), "next": "p2-3"},
]
BY_CODE = {f["code"]: f for f in FLOW}
# P2.2: attendance capture, overtime and the monthly close are done on T&A pages, not as approval steps
PAGE_STEPS = {"p2-2": {"before": [("capture", "hrm_time.console")],
                       "after": [("overtime", "hrm_time.overtime"), ("close_cycle", "hrm_time.periods")]}}
RELATED = {"p2-3": ("p23a_advance", "hrm_pay.advances", "hrm.flow.related_adv")}
PHASES = {"p1-4": [("before_day1", ("welcome_email", "email_hiring_manager", "email_transport")),
                   ("day1", ("doc_review", "equipment", "contract_fingerprint", "orientation")),
                   ("week1", ("buddy_plan", "kpis", "training_plan")),
                   ("month1_2", ("followup_od", "followup_hm")),
                   ("day90", ("probation_form", "hm_decision", "eval_360", "appeal", "appeal_decision",
                              "inform_employee", "dismissal"))]}
DIFF_COUNT = {"p1-2": 2, "p1-3": 2, "p1-4": 3, "p2-1": 1, "p2-2": 2, "p2-3": 2, "p2-5": 2}
ALL_SEEING = ("hrm_admin_manage", "hrm_exec_view")


def visible(user):
    """FLOW rows whose list page the user may open (HR admin / executives see all)."""
    if user_has_permission(user, ALL_SEEING):
        return list(FLOW)
    return [f for f in FLOW if user_has_permission(user, f["list_perms"])]


def unscoped(user):
    """True when company-wide counts may be shown: no department scope and no pay-group scope."""
    if (user or {}).get("scope_department"):
        return False
    from app.hrm.payroll.scope_j import groups
    conn = get_db()
    try:
        return groups(conn, user) is None
    finally:
        conn.close()


def _keys(codes_or_keys):
    return [k for k in codes_or_keys if k]


def step_counts(keys):
    """{(process_key, step_key): (open cases, late tasks)} for the given process keys, plus one
    {(process_key, None): (open cases, late cases)} row counted per case: a case with no open task, or with
    two parallel tasks, counts once, the way "Your requests in progress" counts. Two queries."""
    keys = _keys(keys)
    if not keys:
        return {}
    conn = get_db()
    try:
        now = utcnow()
        tot = conn.execute(
            "SELECT i.process_key, COUNT(*) AS cases, SUM(CASE WHEN EXISTS (SELECT 1 FROM hrm_wf_tasks t "
            "WHERE t.instance_id = i.id AND t.status = 'open' AND t.due_at IS NOT NULL AND t.due_at < ?) "
            "THEN 1 ELSE 0 END) AS late FROM hrm_wf_instances i WHERE i.status = 'open' AND i.process_key IN (%s) "
            "GROUP BY i.process_key" % ",".join("?" * len(keys)), (now, *keys)).fetchall()
        out = {(r["process_key"], None): (int(r["cases"] or 0), int(r["late"] or 0)) for r in tot}
        rows = conn.execute(
            "SELECT i.process_key, t.step_key, COUNT(DISTINCT t.instance_id) AS cases, "
            "SUM(CASE WHEN t.due_at IS NOT NULL AND t.due_at < ? THEN 1 ELSE 0 END) AS late "
            "FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id = t.instance_id "
            "WHERE t.status = 'open' AND i.status = 'open' AND i.process_key IN (%s) "
            "GROUP BY i.process_key, t.step_key" % ",".join("?" * len(keys)),
            (now, *keys)).fetchall()
        out.update({(r["process_key"], r["step_key"]): (int(r["cases"] or 0), int(r["late"] or 0)) for r in rows})
        return out
    finally:
        conn.close()


def done_30(keys):
    """{process_key: cases closed (completed or rejected) in the last 30 days}; one query."""
    keys = _keys(keys)
    if not keys:
        return {}
    since = (datetime.strptime(utcnow(), "%Y-%m-%d %H:%M:%S") - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT process_key, COUNT(*) AS n FROM hrm_wf_instances WHERE status IN ('completed','rejected') "
            "AND closed_at >= ? AND process_key IN (%s) GROUP BY process_key" % ",".join("?" * len(keys)),
            (since, *keys)).fetchall()
        return {r["process_key"]: int(r["n"] or 0) for r in rows}
    finally:
        conn.close()


def open_cases(pk):
    """Open tasks of one process (LIMIT 200), oldest due first — for the walk-through case rows."""
    from app.hrm.workflow import _TASK_SQL
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(_TASK_SQL + "AND i.process_key=? ORDER BY t.due_at, t.id LIMIT 200",
                                              (pk,)).fetchall()]
    finally:
        conn.close()


def _en():
    from app.hrm.analytics.services import _i18n
    return _i18n("en")


def steps(pk, en=None):
    """The process's steps (matrix rows + labels) with the owner's step name when there is one."""
    from app.hrm.admin.services import matrix, annotate
    en = en or _en()
    procs = annotate([p for p in matrix() if p["key"] == pk], en)
    out = procs[0]["steps"] if procs else []
    for s in out:
        k = f"hrm.flow.s.{pk}.{s['key']}"
        s["name_key"] = k if k in en else s["label_key"]
        s["engine_en"] = en.get(s["label_key"] or "", s["key"].replace("_", " ").capitalize())
        s["name_en"] = en.get(s["name_key"] or "", s["engine_en"])
        s["cond_key"] = f"hrm.flow.cond.{s['condition']}" if s["condition"] and \
            f"hrm.flow.cond.{s['condition']}" in en else None
    names = {s["key"]: s for s in out}
    for s in out:
        r = names.get(s["reject_to"])
        s["reject_name_key"], s["reject_name_en"] = (r["name_key"], r["name_en"]) if r else (None, s["reject_to"])
    return out


def step_name_key(pk, step, en):
    """The owner's name for a step, else the engine label key, else None."""
    for k in (f"hrm.flow.s.{pk}.{step}", f"hrm.wf.step.{pk}.{step}"):
        if k in en:
            return k
    return None


def current_step_key(pk, current_step, en):
    """Label key of an open instance's current step; None while a parallel group is open."""
    from app.hrm.processes import PROCESSES
    groups = {s.get("parallel_group") for s in PROCESSES.get(pk, {}).get("steps", ())} - {None}
    return None if current_step in groups else step_name_key(pk, current_step, en)


def cells(flow, counts, mine=frozenset(), en=None):
    """One process as display cells, deck order: page steps, engine steps (a parallel group is one
    cell with its members), page steps. Each step cell carries cases / late / you."""
    en = en or _en()
    pk = flow["keys"][0]
    out = []
    page = PAGE_STEPS.get(flow["code"], {})

    def page_cell(key, ep):
        k = f"hrm.flow.s.p22_attendance.{key}"
        return {"kind": "page", "key": key, "name_key": k, "name_en": en.get(k, key), "ep": ep}

    out += [page_cell(k, ep) for k, ep in page.get("before", ())]
    for s in steps(pk, en):
        c = counts.get((pk, s["key"])) if counts is not None else None
        s.update(kind="step", cases=c[0] if c else 0, late=c[1] if c else 0, you=(pk, s["key"]) in mine)
        if s["group"] and out and out[-1]["kind"] == "group" and out[-1]["group"] == s["group"]:
            out[-1]["members"].append(s)
        elif s["group"]:
            out.append({"kind": "group", "group": s["group"], "members": [s]})
        else:
            out.append(s)
    for g in out:
        if g["kind"] == "group":
            g.update(cases=sum(m["cases"] for m in g["members"]), late=sum(m["late"] for m in g["members"]),
                     you=any(m["you"] for m in g["members"]))
    out += [page_cell(k, ep) for k, ep in page.get("after", ())]
    return out


def phase_of(code):
    return {s: ph for ph, members in PHASES.get(code, ()) for s in members}


def totals(flow, counts):
    """{cases, late} of one process, counted per case (step_counts' (pk, None) row); None when not counted."""
    if counts is None:
        return None
    cases, late = counts.get((flow["keys"][0], None), (0, 0))
    return {"cases": cases, "late": late}


def lanes(user, counts, mine=frozenset(), en=None):
    """The /hr map: [{lane, procs:[{flow, cells, totals}], open, late}] for the user's visible processes."""
    en = en or _en()
    out = []
    vis = visible(user)
    codes = {f["code"] for f in vis}
    for lane in ("p1", "p2"):
        # can_list / next_ok: HR admin and executives see every flow, but a link must never 403
        procs = [{"flow": f, "cells": cells(f, counts, mine, en), "totals": totals(f, counts),
                  "can_list": user_has_permission(user, f["list_perms"]), "next_ok": f["next"] in codes}
                 for f in vis if f["lane"] == lane]
        if procs:
            out.append({"lane": lane, "procs": procs,
                        "open": sum((p["totals"] or {}).get("cases", 0) for p in procs),
                        "late": sum((p["totals"] or {}).get("late", 0) for p in procs)})
    return out


def case_groups(user, pk, lang="en"):
    """{step_key: [rows]} (up to 10 per step) for the walk-through; names only for hrm_admin_manage."""
    tasks = open_cases(pk)
    if user_has_permission(user, "hrm_admin_manage"):
        from app.hrm.core.inbox import describe
        describe(user, tasks, lang)
    from app.hrm.admin.services import record_url
    out, now = {}, utcnow()
    for t in tasks:
        t["url"] = record_url(t)[0]
        emp = (t.get("info") or {}).get("emp")
        t["who"] = emp["name"] if emp else None
        t["late"] = bool(t.get("due_at") and t["due_at"] < now)
        rows = out.setdefault(t["step_key"], [])
        if len(rows) < 10:
            rows.append(t)
    return out

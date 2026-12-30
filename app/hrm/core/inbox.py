"""HR lane J — the /hr/approvals inbox rows: WHO the request is about and WHAT it is.

describe(user, tasks, lang) adds to every pending task (workflow.pending_for rows):
  info  = {"emp": {id, code, name} | None, "parts": [(i18n key | None, text)], "url": str | None}
  can_reject = the step's definition (the one the instance started with) has an on_reject
Amounts (an advance principal) only for hrm_pay_amounts_view, a raise's % for whoever decides it; nothing else
sensitive (national ID, bank) is ever read here.
"""
import json

from app.db import get_db
from app.security import user_has_permission
from app.timefmt import local


def _emps(conn, ids, lang):
    """{employee id: {id, code, name}}; one query for the whole list."""
    ids = sorted({i for i in ids if i})
    return {r["id"]: {"id": r["id"], "code": r["employee_code"],
                      "name": (r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"])}
            for r in conn.execute("SELECT id, employee_code, employee_name, name_ar FROM prob_employees WHERE id IN "
                                  f"({','.join('?' * len(ids))})", ids).fetchall()} if ids else {}


def _one(conn, sql, args):
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def _pct(v):
    try:
        from decimal import Decimal
        d = Decimal(str(v))
        return ("+" if d > 0 else "") + format(d.normalize(), "f") + "%"
    except Exception:
        return None


def _what(conn, t, ctx, lang, amounts):
    """(employee id, parts, url) for one task."""
    st, sid, pk = t.get("subject_type"), t.get("subject_id"), t.get("process_key")
    if st == "job_change":
        c = _one(conn, "SELECT * FROM hrm_changes WHERE id=?", (sid,)) or {}
        parts = [(f"hrm.chg.k.{c.get('kind')}", c.get("kind") or "")]
        if c.get("change_pct") not in (None, ""):
            parts.append((None, _pct(c["change_pct"]) or ""))
        if c.get("effective_date"):
            parts += [("hrm.wf.from", "from"), (None, c["effective_date"])]
        return c.get("employee_id"), parts, f"/hr/changes/{sid}"
    if st == "exit":
        x = _one(conn, "SELECT * FROM hrm_exits WHERE id=?", (sid,)) or {}
        parts = [("hrm.wf.what.exit", "End of service"), (f"hrm.exit.k.{x.get('kind')}", x.get("kind") or "")]
        if x.get("lwd"):
            parts += [("hrm.wf.lwd", "last day"), (None, x["lwd"])]
        return x.get("employee_id"), parts, f"/hr/exits/{sid}"
    if st == "time_request":
        r = _one(conn, "SELECT * FROM hrm_time_requests WHERE id=?", (sid,)) or {}
        kind = r.get("kind") or "leave"
        parts = [(f"hrm.wf.what.{kind}", kind)]
        if kind == "leave":
            lt = _one(conn, "SELECT name_en, name_ar, name_tr FROM hrm_leave_types WHERE code=?", (r.get("leave_type"),))
            if lt:
                parts.append((None, lt.get(f"name_{lang}") or lt["name_en"]))
            if r.get("days") not in (None, ""):
                parts += [(None, _num(r["days"])), ("hrm.wf.days", "days")]
        elif r.get("from_date"):
            parts.append((None, r["from_date"]))
        return r.get("employee_id"), parts, f"/hr/me/time-requests/{sid}"
    if st == "pay_run":
        r = _one(conn, "SELECT period, version FROM hrm_pay_runs WHERE id=?", (sid,)) or {}
        return None, [("hrm.wf.what.payroll_run", "Payroll run"),
                      (None, f"{r.get('period') or ctx.get('period') or ''} v{r.get('version') or 0}")], \
            f"/hr/payroll/runs/{sid}"
    if st == "requisition":
        r = _one(conn, "SELECT title, headcount FROM hrm_requisitions WHERE id=?", (sid,)) or {}
        return None, [("hrm.wf.what.requisition", "Employment requisition"), (None, r.get("title") or ""),
                      (None, f"× {r.get('headcount') or 1}")], f"/hr/recruit/requisitions/{sid}"
    if st == "vacancy":
        r = _one(conn, "SELECT title_en, title_ar, title_tr FROM hrm_vacancies WHERE id=?", (sid,)) or {}
        return None, [("hrm.wf.what.vacancy", "Vacancy sourcing"),
                      (None, r.get(f"title_{lang}") or r.get("title_en") or "")], f"/hr/recruit/vacancies/{sid}"
    if st == "application":
        r = _one(conn, "SELECT k.full_name, k.name_ar, v.title_en, v.title_ar, v.title_tr FROM hrm_applications a "
                       "JOIN hrm_candidates k ON k.id=a.candidate_id LEFT JOIN hrm_vacancies v ON v.id=a.vacancy_id "
                       "WHERE a.id=?", (sid,)) or {}
        name = (r.get("name_ar") if lang == "ar" and r.get("name_ar") else r.get("full_name")) or ""
        return None, [("hrm.wf.what.application", "Candidate"), (None, name),
                      (None, r.get(f"title_{lang}") or r.get("title_en") or "")], f"/hr/recruit/applications/{sid}"
    if st == "travel":
        r = _one(conn, "SELECT * FROM hrm_trv_requests WHERE id=?", (sid,)) or {}
        parts = [("hrm.wf.what.travel", "Business trip"), (None, r.get("destination") or ""),
                 (None, f"{r.get('depart_date') or ''} → {r.get('return_date') or ''}")]
        if amounts and r.get("est_cost"):
            parts += [("hrm.wf.cost", "cost"), (None, f"{r['est_cost']} EGP")]
        if amounts and r.get("advance_amount"):
            parts += [("hrm.wf.advance", "advance"), (None, f"{r['advance_amount']} EGP")]
        return r.get("employee_id"), parts, f"/hr/travel/{sid}"
    if pk == "p7a_training":
        r = _one(conn, "SELECT q.employee_id, q.requested_title, c.title_en, c.title_ar, c.title_tr, c.cost, c.currency, "
                       "s.starts_at FROM hrm_training_requests q LEFT JOIN hrm_courses c ON c.id=q.course_id "
                       "LEFT JOIN hrm_course_sessions s ON s.id=q.session_id WHERE q.id=?", (sid,)) or {}
        parts = [("hrm.wf.what.training", "Training"),
                 (None, r.get(f"title_{lang}") or r.get("title_en") or r.get("requested_title") or "")]
        if r.get("starts_at"):
            parts.append((None, local(r["starts_at"], 10, clt=False)))
        if amounts and r.get("cost"):
            parts += [("hrm.wf.cost", "cost"), (None, f"{r['cost']} {r.get('currency') or 'EGP'}")]
        return r.get("employee_id"), parts, f"/hr/learning/requests/{sid}"
    # subject 'employee'
    if pk == "p21_employee_file":
        return sid, [("hrm.wf.what.new_file", "New employee file")], f"/hr/employees/{sid}"
    if pk == "p14_onboarding":
        pid = ctx.get("plan_id")
        return sid, [("hrm.wf.what.onboarding", "Onboarding")], \
            (f"/hr/onboarding/plans/{int(pid)}" if pid else "/hr/onboarding/plans")
    if pk == "p23a_advance":
        a = _one(conn, "SELECT kind, principal, installments FROM hrm_advances WHERE id=?",
                 (ctx.get("advance_id"),)) or {}
        parts = [(f"hrm.wf.what.{a.get('kind') or 'advance'}", a.get("kind") or "advance")]
        if amounts and a.get("principal"):
            parts.append((None, f"{a['principal']} EGP"))
        if a.get("installments"):
            parts += [(None, f"× {a['installments']}")]
        if _one(conn, "SELECT 1 AS x FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved')", (sid,)):
            parts.append(("hrm.pay.adv.exit_open", "Leaving: an end of service is open"))
        return sid, parts, (f"/hr/payroll/advances/{int(ctx['advance_id'])}" if ctx.get("advance_id") else None)
    return (sid if st == "employee" else ctx.get("employee_id")), [], None


def _num(v):
    try:
        from decimal import Decimal
        return format(Decimal(str(v)).normalize(), "f")
    except Exception:
        return str(v)


def describe(user, tasks, lang="en"):
    if not tasks:
        return tasks
    amounts = user_has_permission(user, "hrm_pay_amounts_view")
    conn = get_db()
    try:
        ids = sorted({t["instance_id"] for t in tasks})
        defs = {r["id"]: r["definition_json"] for r in conn.execute(
            f"SELECT id, definition_json FROM hrm_wf_instances WHERE id IN ({','.join('?' * len(ids))})", ids)}
        about = []
        for t in tasks:
            ctx = json.loads(t.get("context_json") or "{}")
            try:
                emp_id, parts, url = _what(conn, t, ctx, lang, amounts)
            except Exception:
                conn.rollback()
                emp_id, parts, url = ctx.get("employee_id"), [], None
            about.append(emp_id)
            t["info"] = {"parts": [p for p in parts if p[1] or p[0]], "url": url}
            steps = {s["key"]: s for s in json.loads(defs.get(t["instance_id"]) or "{}").get("steps", ())}
            t["can_reject"] = bool(steps.get(t["step_key"], {}).get("on_reject"))
        emps = _emps(conn, about, lang)
        for t, emp_id in zip(tasks, about):
            t["info"]["emp"] = emps.get(emp_id)
        return tasks
    finally:
        conn.close()

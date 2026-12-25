"""HR time & leave pages (lane B, plan P2 / deck P2.2), all under /hr.

Self-service (hrm_self, own verified employee only)
  GET  /hr/me/attendance              my days, roster, exceptions to justify
  GET  /hr/me/leave                   balances + request + my leave
  GET  /hr/me/catalogue               the time & leave services
  GET/POST /hr/me/time-requests/new   one request (leave / permission / justification)
  GET  /hr/me/time-requests           my requests
  GET  /hr/me/time-requests/<id>      detail + timeline (owner, their manager, hrm_time_view)
  POST /hr/me/time-requests/<id>/cancel | /decide
Direct manager (derived from manager_employee_id, not a role)
  GET  /hr/team/attendance            today, last 7 days, exceptions, requests waiting for me
Time & attendance (hrm_time_view; writes hrm_time_manage; confirming BLOCKED values hrm_time_approve)
  /hr/time/console  /hr/time/roster  /hr/time/devices  /hr/time/overtime  /hr/time/periods  /hr/time/leave-admin
  exports gated by hrm_data_export and audited
Device agent
  POST /hr/api/punches                X-HRM-Punch-Token = env TC_HRM_PUNCH_TOKEN (503 when unset)
"""
import base64
import csv
import hmac
import io
import json
import os
import re
from datetime import date, datetime, timedelta

from flask import (Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, send_file,
                   url_for)

from app import csrf as _csrf
from app.auth import current_user, login_required, permission_required
from app.db import get_db, log_audit, utcnow
from app.hrm import contracts as k, workflow as wf
from app.hrm.constants import HUB_PERMS
from app.hrm.core.services import can_edit, dept_scope_sql
from app.hrm.dbx import bulk_insert
from app.hrm.time import constants as C, devices as DV, engine as E, ledger as L, requests as R
from app.security import user_has_permission

bp = Blueprint("hrm_time", __name__, url_prefix="/hr")
_csrf._EXEMPT.add("hrm_time.api_punches")       # token-authenticated device agent, no session

VIEW, MANAGE, APPROVE, EXPORT = "hrm_time_view", "hrm_time_manage", "hrm_time_approve", "hrm_data_export"
PAY_RULES = ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")
_WF_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed", "not_assignee": "hrm.msg.not_assignee",
           "self_approval": "hrm.msg.self_approval", "reject_not_allowed": "hrm.msg.reject_not_allowed",
           "reason_required": "hrm.msg.reason_required", "bad_decision": "hrm.msg.bad_decision"}


def _need(*perms):
    if not any(user_has_permission(current_user(), p) for p in perms):
        abort(403)


def _err(code):
    return f"hrm.leave.err.{code}"


def _audit(action, detail):
    try:
        log_audit((current_user() or {}).get("username"), action, detail, request.remote_addr or "")
    except Exception:
        pass


def _date_arg(name, default):
    return E.as_date(request.values.get(name)) or default


def _period_arg(default=None):
    p = (request.values.get("period") or "").strip()
    return p if E.valid_period(p) else (default or E.period_of(E.today()))


def _scope(alias="e"):
    """(" AND ...", params): the department scope of the signed-in user on prob_employees `alias`."""
    sql, args = dept_scope_sql(current_user(), alias)
    return " AND " + sql, args


def _find(alias="e"):
    """(" AND ...", params, q, dept): the code / name search and the department filter of the request."""
    q, dept = (request.args.get("q") or "").strip()[:80], request.args.get("dept") or ""
    sql, args = "", []
    if q:
        like = f"%{q.lower()}%"
        sql += f" AND (LOWER({alias}.employee_code) LIKE ? OR LOWER({alias}.employee_name) LIKE ? OR {alias}.name_ar LIKE ?)"
        args += [like, like, like]
    if dept:
        sql += f" AND {alias}.department=?"
        args.append(dept)
    return sql, args, q, dept


PAGE = 500                # rows of a long list on one screen; the pager under it reaches the rest


def _paged(conn, cols, body, args, order, name, size=PAGE):
    """({rows, n, p, pages, name}): one page of a list and how long the list really is. `name` = its page
    number in the address."""
    n = int(conn.execute("SELECT COUNT(*) AS c " + body, args).fetchone()["c"] or 0)
    pg = _pages(n, name, size)
    pg["rows"] = [dict(r) for r in conn.execute(f"SELECT {cols} {body} ORDER BY {order} LIMIT ? OFFSET ?",
                                                list(args) + [size, (pg["p"] - 1) * size]).fetchall()]
    return pg


def _pages(n, name, size=PAGE):
    pages = max(1, -(-n // size))
    p = min(max(1, request.args.get(name, type=int) or 1), pages)
    return {"n": n, "p": p, "pages": pages, "name": name, "size": size}


def _departments(emps):
    return sorted({e["department"] for e in emps if e["department"]})


def _company_wide(conn):
    """Closing a month or granting the yearly leave touches everyone: not for a department-scoped user."""
    if R.scope_ids(conn, current_user()) is not None:
        abort(403)


def _in_scope(conn, emp_id):
    if not R.in_scope(conn, current_user(), emp_id):
        abort(404)


def _emps(conn):
    return E.employees(conn, R.scope_ids(conn, current_user()))


def _ctx(conn):
    return {"scoped": R.scope_ids(conn, current_user()) is not None, "leave_types": R.leave_types(conn), "today": E.today(),
            "can_manage": user_has_permission(current_user(), MANAGE),
            "can_approve": user_has_permission(current_user(), APPROVE),
            "can_export": user_has_permission(current_user(), EXPORT)}


def _names(types):
    return {t["code"]: t for t in types}


def _me_or_none():
    return R.my_employee(current_user())


def _is_self(emp_id):
    """Segregation of duties: T&A never decides about their own employee record."""
    me = _me_or_none()
    return bool(me and emp_id is not None and me["id"] == emp_id)


# =============================================================================================
# Self-service
# =============================================================================================
@bp.route("/me/attendance")
@login_required
@permission_required("hrm_self", VIEW)
def me_attendance():
    me = _me_or_none()
    conn = get_db()
    try:
        ctx = _ctx(conn)
        if not me:
            return render_template("hrm/time/me_attendance.html", me=None, active="hrm_me_attendance", **ctx)
        t = E.today()
        days = [dict(r) for r in conn.execute(
            "SELECT * FROM ppl_attendance WHERE employee_id=? AND work_date>=? ORDER BY work_date DESC",
            (me["id"], (t - timedelta(days=31)).isoformat())).fetchall()]
        excs = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_att_exceptions WHERE employee_id=? AND work_date>=? ORDER BY work_date DESC",
            (me["id"], (t - timedelta(days=62)).isoformat())).fetchall()]
        plan = [{"date": d, "status": p[me["id"]][0], "shift": p[me["id"]][1]}
                for d, p in E.plan_range(conn, t, t + timedelta(days=13), [me]).items()]
        reqs = [r for r in R.list_requests(conn, [me["id"]]) if r["kind"] != "leave"]
        return render_template("hrm/time/me_attendance.html", me=me, days=days, excs=excs, plan=plan,
                               reqs=reqs, active="hrm_me_attendance", web_punch=web_punch_ok(), **ctx)   # lane J
    finally:
        conn.close()


@bp.route("/me/leave")
@login_required
@permission_required("hrm_self", VIEW)
def me_leave():
    me = _me_or_none()
    conn = get_db()
    try:
        ctx = _ctx(conn)
        if not me:
            return render_template("hrm/time/me_leave.html", me=None, active="hrm_me_leave", **ctx)
        year = request.args.get("year", type=int) or E.today().year
        return render_template("hrm/time/me_leave.html", me=me, year=year,
                               balances=R.balances(conn, me["id"], year),
                               reqs=[r for r in R.list_requests(conn, [me["id"]]) if r["kind"] == "leave"],
                               types=_names(ctx["leave_types"]), active="hrm_me_leave", **ctx)
    finally:
        conn.close()


@bp.route("/me/catalogue")
@login_required
@permission_required("hrm_self", VIEW)
def catalogue():
    conn = get_db()
    try:
        return render_template("hrm/time/catalogue.html", items=R.catalogue(conn), me=_me_or_none(),
                               active="hrm_me_requests", **_ctx(conn))
    finally:
        conn.close()


@bp.route("/me/time-requests")
@login_required
@permission_required("hrm_self", VIEW)
def my_requests():
    me = _me_or_none()
    conn = get_db()
    try:
        ctx = _ctx(conn)
        rows = R.list_requests(conn, [me["id"]]) if me else []
        return render_template("hrm/time/requests.html", me=me, rows=rows, types=_names(ctx["leave_types"]),
                               active="hrm_me_requests", **ctx)
    finally:
        conn.close()


@bp.route("/me/time-requests/new", methods=["GET", "POST"])
@login_required
@permission_required(*HUB_PERMS)
def request_new():
    user = current_user()
    conn = get_db()
    try:
        ctx = _ctx(conn)
        on_behalf = None
        emp_id = request.values.get("employee_id", type=int)
        me = _me_or_none()
        if emp_id and (not me or emp_id != me["id"]):
            r = conn.execute("SELECT * FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0",
                             (emp_id,)).fetchone()
            if not r and user_has_permission(user, MANAGE):
                abort(404)
            if not r or not R.can_enter_for(conn, user, r):
                abort(403)
            on_behalf = dict(r)
        else:
            _need("hrm_self", MANAGE)
        emp = on_behalf or me
        exc = None
        if request.values.get("exception_id", type=int) and emp:
            exc = conn.execute("SELECT * FROM hrm_att_exceptions WHERE id=? AND employee_id=?",
                               (request.values.get("exception_id", type=int), emp["id"])).fetchone()
        balances = R.balances(conn, emp["id"], E.today().year) if emp else []
    finally:
        conn.close()
    if request.method == "POST":
        if not emp:
            abort(403)
        rid, err = R.submit(user, emp, request.form, on_behalf=bool(on_behalf), upload=request.files.get("doc"))
        if err:
            flash(_err(err), "error")
        else:
            flash("hrm.leave.msg.submitted", "success")
            return redirect(url_for("hrm_time.request_detail", rid=rid))
    kind = request.values.get("kind") or ("justification" if exc else "leave")
    return render_template("hrm/time/request_new.html", me=me, emp=emp, on_behalf=on_behalf, exc=exc,
                           kind=kind if kind in C.REQ_KINDS else "leave",
                           leave_type=request.values.get("leave_type") or "annual", balances=balances,
                           form=request.form, active="hrm_me_requests", **ctx)


def _load_visible(rid):
    conn = get_db()
    try:
        r = R.get_request(conn, rid)
        # an active delegate (hrm_delegations) holds the task: they may open what they decide
        if not r or not (R.can_see_employee(conn, current_user(), r["employee_id"])
                         or R.open_task_for(current_user(), r["wf_instance_id"])):
            abort(404)                      # someone else's request does not exist for you
        return r
    finally:
        conn.close()


@bp.route("/me/time-requests/<int:rid>")
@login_required
@permission_required(*HUB_PERMS)
def request_detail(rid):
    r = _load_visible(rid)
    user = current_user()
    conn = get_db()
    try:
        ctx = _ctx(conn)
        exc = conn.execute("SELECT * FROM hrm_att_exceptions WHERE id=?", (r["exception_id"],)).fetchone() \
            if r["exception_id"] else None
        doc = conn.execute("SELECT id, file_name FROM hrm_time_request_docs WHERE request_id=? ORDER BY id DESC LIMIT 1",
                           (rid,)).fetchone() if _may_read_doc(r) else None
        manage, own = R._rights(conn, user, r)
        ctx["can_manage"] = manage              # T&A never corrects their own leave
        hist = wf.history(r["wf_instance_id"]) if r["wf_instance_id"] else []
        task = R.open_task_for(user, r["wf_instance_id"])
        open_tasks = [dict(t) for t in conn.execute(
            "SELECT t.*, u.full_name FROM hrm_wf_tasks t LEFT JOIN users u ON u.id=t.assignee_user_id "
            "WHERE t.instance_id=? AND t.status='open'", (r["wf_instance_id"] or 0,)).fetchall()]
        return render_template("hrm/time/request_detail.html", r=r, exc=exc, hist=hist, task=task,
                               open_tasks=open_tasks, types=_names(ctx["leave_types"]), doc=doc, own=own,
                               mine=r["requested_by"] == user["id"], active="hrm_me_requests", **ctx)
    finally:
        conn.close()


def _may_read_doc(r):
    """A medical report is for the person, whoever sent it, whoever decides it and the HR that runs
    leave — not for everybody who may see the request."""
    user = current_user()
    return (r["requested_by"] == user["id"] or _is_self(r["employee_id"]) or user_has_permission(user, (MANAGE, APPROVE))
            or bool(R.open_task_for(user, r["wf_instance_id"])))


@bp.route("/me/time-requests/<int:rid>/document")
@login_required
@permission_required(*HUB_PERMS)
def request_document(rid):
    r = _load_visible(rid)
    if not _may_read_doc(r):
        abort(404)
    conn = get_db()
    try:
        d = conn.execute("SELECT * FROM hrm_time_request_docs WHERE request_id=? ORDER BY id DESC LIMIT 1",
                         (rid,)).fetchone()
    finally:
        conn.close()
    if not d:
        abort(404)
    _audit("hrm_time_request_doc_open", f"request {rid}")
    resp = send_file(io.BytesIO(base64.b64decode(d["content_b64"])), mimetype=d["mime"], as_attachment=False,
                     download_name=d["file_name"] or "document")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/me/time-requests/<int:rid>/cancel", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def request_cancel(rid):
    _load_visible(rid)
    err = R.cancel(current_user(), rid)
    flash(_err(err) if err else "hrm.leave.msg.cancelled", "error" if err else "success")
    return redirect(url_for("hrm_time.request_detail", rid=rid))


@bp.route("/me/time-requests/<int:rid>/shorten", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def request_shorten(rid):
    _load_visible(rid)
    err = R.shorten(current_user(), rid, request.form.get("end_date"), request.form.get("reason"))
    flash(_err(err) if err else "hrm.leave.msg.shortened", "error" if err else "success")
    return redirect(url_for("hrm_time.request_detail", rid=rid))


@bp.route("/me/time-requests/<int:rid>/revoke", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def request_revoke(rid):
    _load_visible(rid)
    err = R.revoke(current_user(), rid, request.form.get("reason"))
    flash(_err(err) if err else "hrm.leave.msg.revoked", "error" if err else "success")
    return redirect(url_for("hrm_time.request_detail", rid=rid))


@bp.route("/me/time-requests/<int:rid>/decide", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def request_decide(rid):
    r = _load_visible(rid)
    task = R.open_task_for(current_user(), r["wf_instance_id"])
    if not task:
        flash("hrm.msg.not_assignee", "error")
    else:
        dec = request.form.get("decision")
        res = wf.act(task["id"], current_user(), dec, request.form.get("reason"))
        flash(("hrm.msg.approved" if dec == "approve" else "hrm.msg.rejected") if res["ok"]
              else _WF_ERR.get(res["error"], "hrm.msg.save_failed"), "success" if res["ok"] else "error")
    nxt = request.form.get("next")
    return redirect(url_for("hrm_time.team") if nxt == "team" else url_for("hrm_time.request_detail", rid=rid))


# =============================================================================================
# Direct manager
# =============================================================================================
@bp.route("/team/attendance")  # /hr/team is lane A's direct-reports page
@login_required
@permission_required(*HUB_PERMS)
def team():
    me = _me_or_none()
    user = current_user()
    conn = get_db()
    try:
        ctx = _ctx(conn)
        members = R.team(conn, me["id"]) if me else []
        ids = [m["id"] for m in members]
        t = E.today()
        today_rows, counts = [], {"in": 0, "late": 0, "absent": 0, "leave": 0, "mission": 0, "off": 0, "waiting": 0}
        week, excs, waiting = {}, [], []
        if members:
            st = dict(E.settings(conn), _ot_window=E.ot_window(conn))
            plan = E.day_plan(conn, t, members)
            leave = E.approved_leave(conn, t, t, set(ids))
            pun = E.punches_between(conn, datetime(t.year, t.month, t.day) - timedelta(hours=12),
                                    datetime(t.year, t.month, t.day) + timedelta(hours=36), set(ids))
            perms = E.permissions_on(conn, t)
            reduced = E.reduced_hours(conn, t, t, set(ids))
            away = E.on_mission(conn, t, plan)
            for m in members:
                status, sh = plan[m["id"]]
                status = "mission" if m["id"] in away else status
                lv = leave.get((m["id"], t.isoformat()))
                ev = E.evaluate(t, status, sh, pun.get(m["id"], []), st, lv and lv[0], perms.get(m["id"], ()),
                                half=bool(lv and lv[1]), reduced=sum(x[2] for x in reduced.get(m["id"], ())))
                s = ev["status"] or ("waiting" if status == "planned" else status)
                key = {"present": "in", "late": "late", "absent": "absent", "leave": "leave", "mission": "mission",
                       "off": "off", "holiday": "off"}.get(s, "waiting")
                counts[key] += 1
                today_rows.append({"e": m, "status": s, "shift": sh, "ev": ev})
            ph = ",".join("?" * len(ids))
            for r in conn.execute(f"SELECT employee_id, work_date, status FROM ppl_attendance WHERE employee_id IN ({ph}) "
                                  "AND work_date>=? AND work_date<?",
                                  ids + [(t - timedelta(days=7)).isoformat(), t.isoformat()]).fetchall():
                week[(r["employee_id"], r["work_date"])] = r["status"]
            excs = [dict(r) for r in conn.execute(
                f"SELECT x.*, e.employee_code, e.employee_name FROM hrm_att_exceptions x JOIN prob_employees e "
                f"ON e.id=x.employee_id WHERE x.employee_id IN ({ph}) AND x.status IN ('open','requested','rejected') "
                "AND x.work_date>=? ORDER BY x.work_date DESC",
                ids + [(t - timedelta(days=31)).isoformat()]).fetchall()]
        mine = {tk["instance_id"]: tk for tk in wf.pending_for(user) if tk["process_key"] == R.PROCESS}
        if mine:
            ph2 = ",".join("?" * len(mine))
            waiting = [dict(r) for r in conn.execute(R._REQ_SQL + f"WHERE r.wf_instance_id IN ({ph2}) ORDER BY r.id",
                                                     list(mine)).fetchall()]
            for w in waiting:
                w["task"] = mine[w["wf_instance_id"]]
        days7 = [t - timedelta(days=i) for i in range(7, 0, -1)]
        accounts = {r["id"] for r in conn.execute("SELECT id FROM users WHERE is_active=1").fetchall()} if members else set()
        for m in members:               # a worker with no account: the manager enters their leave
            m["enter"] = R.can_enter_for(conn, user, m, me, accounts)
        return render_template("hrm/time/team.html", me=me, members=members, today_rows=today_rows, counts=counts,
                               week=week, days7=days7, excs=excs, waiting=waiting,
                               types=_names(ctx["leave_types"]), active="hrm_team", **ctx)
    finally:
        conn.close()


# =============================================================================================
# Time & attendance console
# =============================================================================================
@bp.route("/time/console")
@login_required
@permission_required(VIEW)
def console():
    d = _date_arg("d", E.today() - timedelta(days=1))
    status = request.args.get("status") or "open"
    kind = request.args.get("kind") or ""
    conn = get_db()
    try:
        ctx = _ctx(conn)
        scope, sargs = _scope()
        found, fargs, q, dept = _find()
        scope, sargs = scope + found, sargs + fargs
        counts = {r["status"]: r["c"] for r in conn.execute(
            "SELECT a.status, COUNT(*) AS c FROM ppl_attendance a JOIN prob_employees e ON e.id=a.employee_id "
            "WHERE a.work_date=?" + scope + " GROUP BY a.status", [d.isoformat()] + sargs).fetchall()}
        sql = ("FROM hrm_att_exceptions x "
               "JOIN prob_employees e ON e.id=x.employee_id WHERE x.work_date>=? AND x.work_date<=?" + scope)
        args = [(d - timedelta(days=6)).isoformat(), d.isoformat()] + sargs
        if status in C.EXC_STATUSES:
            sql += " AND x.status=?"
            args.append(status)
        if kind in C.EXC_KINDS:
            sql += " AND x.kind=?"
            args.append(kind)
        excs = _paged(conn, "x.*, e.employee_code, e.employee_name, e.department", sql, args,
                      "x.work_date DESC, e.employee_code, x.id", "xp")
        days = _paged(conn, "a.*, e.employee_code, e.employee_name, e.department",
                      "FROM ppl_attendance a JOIN prob_employees e ON e.id=a.employee_id WHERE a.work_date=?" + scope,
                      [d.isoformat()] + sargs, "e.employee_code", "dp")
        pending = R.list_requests(conn, R.scope_ids(conn, current_user()), status="pending")
        # who a request may be entered for from here (T&A: anyone; HR personnel: workers with no account)
        everyone = _emps(conn)
        emps = [e for e in everyone if ctx["can_manage"] or not e["user_id"]] if (
            ctx["can_manage"] or can_edit(current_user())) else []
        closed = E.is_closed(conn, E.period_of(d))
        return render_template("hrm/time/console.html", d=d, counts=counts, excs=excs, days=days, pending=pending,
                               emps=emps, f_status=status, f_kind=kind, closed=closed, export_from=d - timedelta(days=30),
                               q=q, dept=dept, depts=_departments(everyone), kinds=C.EXC_KINDS,
                               absent_n=R.absent_count(current_user()),
                               types=_names(ctx["leave_types"]), active="hrm_time_console", **ctx)
    finally:
        conn.close()


@bp.route("/time/console/build", methods=["POST"])
@login_required
@permission_required(MANAGE)
def console_build():
    a = E.as_date(request.form.get("from_date")) or (E.today() - timedelta(days=1))
    b = E.as_date(request.form.get("to_date")) or a
    if b < a or (b - a).days > 62:
        flash(_err("range_too_long"), "error")
        return redirect(url_for("hrm_time.console", d=a.isoformat()))
    conn = get_db()
    try:
        out = E.build_range(conn, a, b, R.scope_ids(conn, current_user()), by=current_user().get("username"))
        R.bell_new_exceptions(conn, out["new_exceptions"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("hrm_time_build", f"{a}..{b}: {out['days']} days, {out['exceptions']} new exceptions")
    flash("hrm.time.msg.built_closed" if out["closed_days"] else "hrm.time.msg.built", "success")
    return redirect(url_for("hrm_time.console", d=b.isoformat()))


@bp.route("/time/absent")
@login_required
@permission_required(VIEW, "hrm_er_manage")
def absent_in_row():
    """Who stays away day after day: the time desk sees it, employee relations opens the case."""
    conn = get_db()
    try:
        opt = OPT.active(conn)
        least = max(1, request.args.get("min", type=int) or 2)
        return render_template("hrm/time/absent.html", rows=R.absent_in_row(conn, current_user(), least), least=least,
                               warn=E._int(opt.get("time.opt.absent_warn_days"), 0),
                               final=E._int(opt.get("time.opt.absent_final_days"), 0), active="hrm_time_console",
                               can_case=user_has_permission(current_user(), "hrm_er_manage"), **_ctx(conn))
    finally:
        conn.close()


@bp.route("/time/exceptions/waive", methods=["POST"])
@login_required
@permission_required(MANAGE)
def exceptions_waive():
    """One reason for many exceptions (a dead device, a late bus). Each row is checked like a single one:
    the user's scope, not their own, the month still open, not handled yet."""
    f = request.form
    ids = sorted({int(x) for x in f.getlist("xid") if str(x).isdigit()})
    reason = (f.get("reason") or "").strip()[:500]
    back = redirect(url_for("hrm_time.console", **{x: f.get(x) or None for x in ("d", "status", "kind", "q", "dept", "xp")}))
    if not ids or not reason:
        flash(_err("reason_required") if ids else "hrm.time.err.pick_rows", "error")
        return back
    conn = get_db()
    try:
        rows = []
        for i in range(0, len(ids), 900):
            part = ids[i:i + 900]
            rows += conn.execute("SELECT id, employee_id, work_date, status FROM hrm_att_exceptions WHERE id IN "
                                 f"({','.join('?' * len(part))})", part).fetchall()
        mine, me = R.scope_ids(conn, current_user()), _me_or_none()
        closed = {p: E.is_closed(conn, p) for p in {E.period_of(r["work_date"]) for r in rows}}
        ok = [r for r in rows if (mine is None or r["employee_id"] in mine) and not (me and me["id"] == r["employee_id"])
              and not closed[E.period_of(r["work_date"])] and r["status"] in ("open", "rejected")]
        now, who, n = utcnow(), current_user().get("username"), 0
        for i in range(0, len(ok), 900):
            part = [r["id"] for r in ok[i:i + 900]]
            n += conn.execute("UPDATE hrm_att_exceptions SET status='waived', note=?, decided_by=?, updated_at=? WHERE id IN "
                              f"({','.join('?' * len(part))}) AND status IN ('open','rejected')",
                              [reason, who, now] + part).rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if n:
        was = {s: sum(1 for r in ok if r["status"] == s) for s in ("open", "rejected")}
        _audit("hrm_time_exception_waive", f"{n} exceptions {min(r['work_date'] for r in ok)}..{max(r['work_date'] for r in ok)} "
                                           f"(open {was['open']}, rejected {was['rejected']}) -> waived: {reason}; "
                                           f"ids {', '.join(str(r['id']) for r in ok)}")
    flash("hrm.time.msg.waived_many" if n == len(ids) else "hrm.time.msg.waived_some", "success" if n == len(ids) else "error")
    return back


@bp.route("/time/exceptions/<int:xid>/waive", methods=["POST"])
@login_required
@permission_required(MANAGE)
def exception_waive(xid):
    reason = (request.form.get("reason") or "").strip()[:500]
    conn = get_db()
    try:
        x = conn.execute("SELECT * FROM hrm_att_exceptions WHERE id=?", (xid,)).fetchone()
        if not x:
            abort(404)
        _in_scope(conn, x["employee_id"])
        if not reason:
            flash(_err("reason_required"), "error")
        elif _is_self(x["employee_id"]):
            flash("hrm.msg.self_approval", "error")
        elif E.is_closed(conn, E.period_of(x["work_date"])):
            flash(_err("period_closed"), "error")
        elif x["status"] not in ("open", "rejected"):
            flash(_err("exception_handled"), "error")
        else:
            conn.execute("UPDATE hrm_att_exceptions SET status='waived', note=?, decided_by=?, updated_at=? WHERE id=?",
                         (reason, current_user().get("username"), utcnow(), xid))
            conn.commit()
            _audit("hrm_time_exception_waive", f"exception {xid} {x['kind']} {x['work_date']} employee "
                                               f"{x['employee_id']}: {x['status']} -> waived: {reason}")
            flash("hrm.time.msg.waived", "success")
        return redirect(url_for("hrm_time.console", d=x["work_date"]))
    finally:
        conn.close()


@bp.route("/time/attendance.csv")
@login_required
@permission_required(VIEW)
def attendance_csv():
    _need(EXPORT)
    a = _date_arg("from_date", E.today() - timedelta(days=30))
    b = _date_arg("to_date", E.today())
    conn = get_db()
    try:
        scope, sargs = _scope()
        rows = conn.execute("SELECT e.employee_code, e.employee_name, a.work_date, a.status, a.check_in, a.check_out, "
                            "a.worked_minutes, a.late_minutes, a.early_minutes, a.ot_hours FROM ppl_attendance a "
                            "JOIN prob_employees e ON e.id=a.employee_id WHERE a.work_date>=? AND a.work_date<=?"
                            + scope + " ORDER BY a.work_date, e.employee_code",
                            [a.isoformat(), b.isoformat()] + sargs).fetchall()
    finally:
        conn.close()
    _audit("hrm_data_export", f"attendance {a}..{b}: {len(rows)} rows")
    return _csv("attendance_%s_%s.csv" % (a, b),
                ["employee_code", "employee_name", "work_date", "status", "check_in", "check_out",
                 "worked_minutes", "late_minutes", "early_minutes", "ot_hours"], [list(r.values()) if isinstance(r, dict)
                                                                                    else list(r) for r in rows])


def _csv(name, head, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(head)
    for r in rows:
        w.writerow(["'" + str(v) if isinstance(v, str) and v[:1] in "=+-@" else v for v in r])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


# =============================================================================================
# Roster: shifts, patterns, assignments
# =============================================================================================
@bp.route("/time/roster")
@login_required
@permission_required(VIEW)
def roster():
    start = _date_arg("week", E.today())
    start = start - timedelta(days=(start.weekday() - 5) % 7)       # weeks start on Saturday
    days = [start + timedelta(days=i) for i in range(7)]
    dept, sec = request.args.get("dept") or "", request.args.get("sec", type=int)
    q = (request.args.get("q") or "").strip()[:80]
    conn = get_db()
    try:
        ctx = _ctx(conn)
        everyone = _emps(conn)
        emps = [e for e in everyone if (not dept or (e["department"] or "") == dept) and (not sec or e["section_id"] == sec)
                and (not q or q.lower() in f"{e['employee_code']} {e['employee_name']} {e['name_ar'] or ''}".lower())]
        pg = _pages(len(emps), "p", 300)
        shs = E.shifts(conn)
        grid = {}
        for r in conn.execute("SELECT * FROM hrm_roster WHERE work_date>=? AND work_date<=?",
                              (days[0].isoformat(), days[-1].isoformat())).fetchall():
            grid[(r["employee_id"], r["work_date"])] = dict(r)
        pats = [dict(r) for r in conn.execute("SELECT * FROM hrm_shift_patterns ORDER BY code").fetchall()]
        for p in pats:
            p["cycle"] = json.loads(p["cycle_json"] or "[]")
        depts = _departments(everyone)
        ids = {e["id"] for e in everyone}
        hol = E.calendar(conn)[1]
        dfl = E.default_shifts(conn)
        units = {}
        for scope, table, col in (("department", "hrm_departments", "dept_id"), ("section", "hrm_sections", "section_id")):
            here = {e[col] for e in everyone}
            units[scope] = [dict(r, shift_id=dfl.get((scope, r["id"]))) for r in conn.execute(
                f"SELECT * FROM {table} WHERE active=1 ORDER BY name_en").fetchall()
                if r["id"] in here or not ctx["scoped"]]
        dep = {d["id"]: dict(d) for d in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_departments").fetchall()}
        for u in units["section"]:           # every department has its 'Line 1': a section is named with its department
            d = dep.get(u["department_id"])
            for c in ("name_ar", "name_tr", "name_en") if d else ():
                u[c] = f"{d[c] or d['name_en']} · {u[c] or u['name_en']}"
        units["section"].sort(key=lambda u: u["name_en"])
        reduced = [dict(r) for r in conn.execute(
            "SELECT h.*, e.employee_code, e.employee_name FROM hrm_reduced_hours h JOIN prob_employees e "
            "ON e.id=h.employee_id WHERE h.status<>'ended' AND h.to_date>=? ORDER BY e.employee_code",
            ((E.today() - timedelta(days=62)).isoformat(),)).fetchall() if r["employee_id"] in ids] \
            if ctx["can_manage"] or ctx["can_approve"] else []
        edit = shs.get(request.args.get("edit", type=int))
        return render_template("hrm/time/roster.html", days=days, emps=emps[(pg["p"] - 1) * 300:pg["p"] * 300], picks=emps,
                               pg=pg, sec=sec, q=q,
                               shifts=list(shs.values()), shift_map=shs, grid=grid, patterns=pats, depts=depts,
                               everyone=everyone, hol=hol, units=units, reduced=reduced,
                               me_name=current_user().get("username"), dept=dept, edit=edit, prev=days[0] - timedelta(days=7),
                               purge_n=request.args.get("purge_n", type=int),
                               nxt=days[0] + timedelta(days=7), active="hrm_time_roster", **ctx)
    finally:
        conn.close()


@bp.route("/time/shifts", methods=["POST"])
@login_required
@permission_required(MANAGE)
def shift_save():
    f = request.form
    code = (f.get("code") or "").strip().upper()[:20]
    name = (f.get("name_en") or "").strip()[:80]
    try:
        E.hhmm(f.get("start_time"))
        E.hhmm(f.get("end_time"))
        brk = max(0, int(f.get("break_minutes") or 0))
        gl = int(f["grace_late"]) if (f.get("grace_late") or "").strip() else None
        ge = int(f["grace_early"]) if (f.get("grace_early") or "").strip() else None
    except (ValueError, TypeError):
        flash(_err("bad_time"), "error")
        return redirect(url_for("hrm_time.roster"))
    if not code or not name:
        flash("hrm.msg.name_required", "error")
        return redirect(url_for("hrm_time.roster"))
    sid = f.get("id", type=int)
    conn = get_db()
    try:
        dup = conn.execute("SELECT id FROM hrm_shifts WHERE code=?", (code,)).fetchone()
        if dup and dup["id"] != sid:
            flash("hrm.msg.duplicate", "error")
            return redirect(url_for("hrm_time.roster"))
        vals = (code, name, (f.get("name_ar") or "").strip()[:80] or None, (f.get("name_tr") or "").strip()[:80] or None,
                f.get("start_time")[:5], f.get("end_time")[:5], brk, 1 if f.get("is_night") else 0, gl, ge,
                0 if f.get("active") == "0" else 1, utcnow())
        if sid:
            conn.execute("UPDATE hrm_shifts SET code=?, name_en=?, name_ar=?, name_tr=?, start_time=?, end_time=?, "
                         "break_minutes=?, is_night=?, grace_late=?, grace_early=?, active=?, updated_at=? WHERE id=?",
                         vals + (sid,))
        else:
            conn.execute("INSERT INTO hrm_shifts (code, name_en, name_ar, name_tr, start_time, end_time, break_minutes, "
                         "is_night, grace_late, grace_early, active, updated_at, created_at) VALUES "
                         "(?,?,?,?,?,?,?,?,?,?,?,?,?)", vals + (utcnow(),))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_shift_save", code)
    flash("hrm.msg.saved", "success")
    return redirect(url_for("hrm_time.roster"))


@bp.route("/time/patterns", methods=["POST"])
@login_required
@permission_required(MANAGE)
def pattern_save():
    f = request.form
    code = (f.get("code") or "").strip().upper()[:20]
    anchor = E.as_date(f.get("anchor_date"))
    cycle = [c.strip().upper() for c in (f.get("cycle") or "").replace(";", ",").split(",") if c.strip()]
    conn = get_db()
    try:
        known = {s["code"] for s in E.shifts(conn).values()}
        if not code or not anchor or not cycle or len(cycle) > 62 or any(c not in known and c != "OFF" for c in cycle):
            flash(_err("bad_pattern"), "error")
            return redirect(url_for("hrm_time.roster"))
        if conn.execute("SELECT id FROM hrm_shift_patterns WHERE code=?", (code,)).fetchone():
            conn.execute("UPDATE hrm_shift_patterns SET name_en=?, cycle_json=?, anchor_date=? WHERE code=?",
                         ((f.get("name_en") or code)[:80], json.dumps(cycle), anchor.isoformat(), code))
        else:
            conn.execute("INSERT INTO hrm_shift_patterns (code, name_en, cycle_json, anchor_date, active, created_at) "
                         "VALUES (?,?,?,?,1,?)", (code, (f.get("name_en") or code)[:80], json.dumps(cycle),
                                                  anchor.isoformat(), utcnow()))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_pattern_save", code)
    flash("hrm.msg.saved", "success")
    return redirect(url_for("hrm_time.roster"))


def _assign(conn, emp_ids, a, b, value_for, policy, by, holiday_work=False, rest=()):
    """value_for(day) -> (status, shift_id, source). policy: skip / overwrite. Closed months refused.
    rest: the weekdays of the weekly rest these people are asked to work on (rest-day overtime)."""
    n = {"written": 0, "skipped": 0, "closed": 0}
    now, rows, hol = utcnow(), [], E.calendar(conn)[1]
    have = {(r["employee_id"], r["work_date"]) for r in conn.execute(
        "SELECT employee_id, work_date FROM hrm_roster WHERE work_date>=? AND work_date<=?",
        (a.isoformat(), b.isoformat())).fetchall()} if policy != "overwrite" else set()
    d = a
    while d <= b:
        day = d.isoformat()
        if E.is_closed(conn, E.period_of(d)):
            n["closed"] += 1
        else:
            st, sh, src = value_for(d)
            deliberate = 1 if holiday_work and st == "planned" and day in hol else 0
            on_rest = 1 if st == "planned" and d.weekday() in rest else 0
            new = [e for e in emp_ids if (e, day) not in have]
            n["skipped"] += len(emp_ids) - len(new)
            rows += [(e, day, sh, st, src, deliberate, on_rest, by, now, now) for e in new]
        d += timedelta(days=1)
    n["written"] = len(rows)
    bulk_insert(conn, "hrm_roster", ["employee_id", "work_date", "shift_id", "status", "source", "holiday_work", "rest_work",
                                     "created_by", "created_at", "updated_at"], rows,
                "ON CONFLICT (employee_id, work_date) DO UPDATE SET shift_id=excluded.shift_id, status=excluded.status, "
                "source=excluded.source, holiday_work=excluded.holiday_work, rest_work=excluded.rest_work, "
                "updated_at=excluded.updated_at"
                if policy == "overwrite" else "ON CONFLICT DO NOTHING")
    return n


def _target_emps(conn, form):
    ids = [int(x) for x in form.getlist("employee_id") if str(x).isdigit()]
    dept, sec = form.get("dept") or "", form.get("sec", type=int)
    emps = _emps(conn)
    if ids:
        ok = {e["id"] for e in emps}
        return [i for i in ids if i in ok]
    return [e["id"] for e in emps if (not dept or (e["department"] or "") == dept) and (not sec or e["section_id"] == sec)]


@bp.route("/time/roster/assign", methods=["POST"])
@login_required
@permission_required(MANAGE)
def roster_assign():
    f = request.form
    a, b = E.as_date(f.get("from_date")), E.as_date(f.get("to_date") or f.get("from_date"))
    if not a or not b or b < a or (b - a).days > 92:
        flash(_err("dates_required"), "error")
        return redirect(url_for("hrm_time.roster"))
    conn = get_db()
    try:
        shs, rest = E.shifts(conn), ()
        emp_ids = _target_emps(conn, f)
        if f.get("mode") == "pattern":
            p = conn.execute("SELECT * FROM hrm_shift_patterns WHERE id=?", (f.get("pattern_id", type=int),)).fetchone()
            if not p:
                flash(_err("bad_pattern"), "error")
                return redirect(url_for("hrm_time.roster"))
            cycle, anchor = json.loads(p["cycle_json"]), E.as_date(p["anchor_date"])
            by_code = {s["code"]: s["id"] for s in shs.values()}

            def value_for(d):           # a public holiday keeps the shift in the row: the calendar wins over it
                c = cycle[(d - anchor).days % len(cycle)]
                return ("off", None, "pattern") if c == "OFF" else ("planned", by_code.get(c), "pattern")
        else:
            sid = f.get("shift_id", type=int)
            off = f.get("shift_id") == "off"
            if not off and sid not in shs:
                flash(_err("bad_pattern"), "error")
                return redirect(url_for("hrm_time.roster"))

            # the weekend stays a rest day unless HR ticks that these people work on it (rest-day overtime)
            wk = E.calendar(conn)[0]
            if f.get("include_rest"):
                wk, rest = set(), wk

            def value_for(d):
                return ("off", None, "manual") if off or d.weekday() in wk else ("planned", sid, "manual")
        n = _assign(conn, emp_ids, a, b, value_for, f.get("policy") or "skip", current_user().get("username"),
                    holiday_work=bool(f.get("holiday_work")), rest=rest)
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_roster_assign", f"{a}..{b} {len(emp_ids)} employees: {n}"
           + (", rest days included" if f.get("include_rest") else "")
           + (", work on holidays" if f.get("holiday_work") else ""))
    if n["written"]:
        flash("hrm.time.msg.roster_closed" if n["closed"] else "hrm.time.msg.roster_saved", "success")
    else:                                        # nothing was planned: say so, and why
        flash(_err("roster_nobody" if not emp_ids else "roster_planned" if n["skipped"] else "period_closed"), "error")
    return redirect(url_for("hrm_time.roster", week=a.isoformat(), dept=f.get("dept") or None, sec=f.get("sec") or None))


@bp.route("/time/default-shift", methods=["POST"])
@login_required
@permission_required(MANAGE)
def default_shift_save():
    """The shift used on a working day with no roster entry: of one person, a section or a department
    (the narrowest one wins). An empty shift clears it."""
    scope, _, sid = (request.form.get("target") or "").partition(":")
    sid = int(sid) if sid.isdigit() else 0
    raw = (request.form.get("shift_id") or "").strip()
    conn = get_db()
    try:
        shs = E.shifts(conn)
        shift = shs.get(int(raw)) if raw.isdigit() else None
        col = {"person": "id", "section": "section_id", "department": "dept_id"}.get(scope)
        if not col or not sid or (raw and not (shift and shift["active"])):
            flash(_err("default_shift"), "error")
            return redirect(url_for("hrm_time.roster"))
        hit = {r["id"] for r in conn.execute(f"SELECT id FROM prob_employees WHERE {col}=? AND COALESCE(is_deleted,0)=0",
                                             (sid,)).fetchall()}
        allowed = R.scope_ids(conn, current_user())
        if (scope == "person" and not hit) or (allowed is not None and (not hit or not hit <= allowed)):
            abort(404)
        if scope == "person" and _is_self(sid):
            flash("hrm.msg.self_approval", "error")
            return redirect(url_for("hrm_time.roster"))
        who, now = current_user().get("username"), utcnow()
        if scope == "person":
            old = conn.execute("SELECT shift_id FROM prob_employees WHERE id=?", (sid,)).fetchone()["shift_id"]
            conn.execute("UPDATE prob_employees SET shift_id=? WHERE id=?", (shift["id"] if shift else None, sid))
        else:
            old = E.default_shifts(conn).get((scope, sid))
            conn.execute("DELETE FROM hrm_default_shifts WHERE scope=? AND scope_id=?", (scope, sid))
            if shift:
                conn.execute("INSERT INTO hrm_default_shifts (scope, scope_id, shift_id, updated_by, updated_at) "
                             "VALUES (?,?,?,?,?)", (scope, sid, shift["id"], who, now))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_default_shift", f"{scope} {sid}: {shs[old]['code'] if old in shs else '-'} -> "
                                     f"{shift['code'] if shift else '-'}")
    flash("hrm.msg.saved", "success")
    return redirect(url_for("hrm_time.roster") + "#default-shift")


@bp.route("/time/reduced-hours", methods=["POST"])
@login_required
@permission_required(MANAGE, APPROVE)
def reduced_hours_save():
    """A dated entitlement to fewer minutes a day (nursing hours ...). T&A types it, the HR manager
    confirms it (never the one who typed it, never for oneself); the minutes come from HR."""
    f, who, now = request.form, current_user().get("username"), utcnow()
    back = redirect(url_for("hrm_time.roster") + "#reduced-hours")
    act = f.get("action")
    conn = get_db()
    try:
        h = None
        if act in ("confirm", "end"):
            h = conn.execute("SELECT * FROM hrm_reduced_hours WHERE id=? AND status<>'ended'",
                             (f.get("id", type=int),)).fetchone()
        emp = h["employee_id"] if h else f.get("employee_id", type=int)
        if (act in ("confirm", "end") and not h) or not conn.execute(
                "SELECT id FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0", (emp,)).fetchone():
            abort(404)
        _in_scope(conn, emp)
        if _is_self(emp):
            flash("hrm.msg.self_approval", "error")
            return back
        if act == "confirm":
            _need(APPROVE)
            if h["created_by"] == who:
                flash("hrm.time.opt.err_two_person", "error")
                return back
            conn.execute("UPDATE hrm_reduced_hours SET status='confirmed', confirmed_by=?, confirmed_at=? WHERE id=?",
                         (who, now, h["id"]))
            note, first = f"{h['minutes']} min/day {h['from_date']}..{h['to_date']}: {h['status']} -> confirmed", h["from_date"]
        elif act == "end":
            last = (E.today() - timedelta(days=1)).isoformat()
            keep = h["status"] == "confirmed" and h["from_date"] <= last      # the days already used stay
            conn.execute("UPDATE hrm_reduced_hours SET status=?, to_date=? WHERE id=?",
                         ("confirmed" if keep else "ended", min(h["to_date"], last) if keep else h["to_date"], h["id"]))
            note, first = f"{h['from_date']}..{h['to_date']} {h['status']} -> ended by {last}", None
        else:
            _need(MANAGE)
            a, b, m = E.as_date(f.get("from_date")), E.as_date(f.get("to_date")), f.get("minutes", type=int)
            if not a or not b or b < a or not m or not 0 < m < 480:
                flash(_err("reduced_bad"), "error")
                return back
            if conn.execute("SELECT id FROM hrm_reduced_hours WHERE employee_id=? AND status<>'ended' AND from_date<=? "
                            "AND to_date>=?", (emp, b.isoformat(), a.isoformat())).fetchone():
                flash(_err("reduced_overlap"), "error")
                return back
            conn.execute("INSERT INTO hrm_reduced_hours (employee_id, minutes, from_date, to_date, reason, status, "
                         "created_by, created_at) VALUES (?,?,?,?,?,'blocked',?,?)",
                         (emp, m, a.isoformat(), b.isoformat(), (f.get("reason") or "").strip()[:200] or None, who, now))
            note, first = f"{m} min/day {a}..{b}: new, blocked", None
        if first:                       # days already built in the open months follow the entitlement
            E.build_range(conn, max(first, (E.today() - timedelta(days=62)).isoformat()), h["to_date"], [emp], who)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("hrm_time_reduced_hours", f"employee {emp} {note}")
    flash("hrm.msg.saved", "success")
    return back


@bp.route("/time/roster/purge", methods=["POST"])
@login_required
@permission_required(MANAGE)
def roster_purge():
    a, b = E.as_date(request.form.get("from_date")), E.as_date(request.form.get("to_date"))
    if not a or not b or b < a or (b - a).days > 366:
        flash(_err("dates_required"), "error")
        return redirect(url_for("hrm_time.roster"))
    commit = bool(request.form.get("commit"))
    conn = get_db()
    try:
        _company_wide(conn)
        n = E.purge_roster_outside_employment(conn, a, b, dry_run=not commit)
        conn.commit()
    finally:
        conn.close()
    if commit:
        _audit("hrm_time_roster_purge", f"{a}..{b}: {n} rows outside employment removed")
    flash("hrm.time.msg.purge_done" if commit else "hrm.time.msg.purge_preview", "success")
    return redirect(url_for("hrm_time.roster", week=a.isoformat(), purge_n=n))


# =============================================================================================
# Devices, mapping, file import, the agent API
# =============================================================================================
@bp.route("/time/devices")
@login_required
@permission_required(VIEW)
def devices():
    conn = get_db()
    scope, sargs = dept_scope_sql(current_user())
    try:
        devs = [dict(r) for r in conn.execute("SELECT * FROM hrm_devices ORDER BY code").fetchall()]
        maps = _paged(conn, "m.*, d.code AS device_code, e.employee_code, e.employee_name", "FROM hrm_device_users m "
                      "JOIN hrm_devices d ON d.id=m.device_id LEFT JOIN prob_employees e ON e.id=m.employee_id "
                      f"WHERE {scope}", sargs, "d.code, m.device_user", "mp")
        unmapped = _paged(conn, "*", "FROM (SELECT p.device_id, d.code AS device_code, p.device_user, COUNT(*) AS n, "
                          "MAX(p.ts) AS last_ts FROM hrm_punches p JOIN hrm_devices d ON d.id=p.device_id "
                          "WHERE p.employee_id IS NULL GROUP BY p.device_id, d.code, p.device_user) u", [],
                          "device_code, device_user", "up")
        batches = [dict(r) for r in conn.execute(
            "SELECT b.*, d.code AS device_code FROM hrm_punch_batches b LEFT JOIN hrm_devices d ON d.id=b.device_id "
            "ORDER BY b.id DESC LIMIT 20").fetchall()]
        return render_template("hrm/time/devices.html", devs=devs, maps=maps, unmapped=unmapped, batches=batches,
                               emps=_emps(conn), token_set=bool(os.environ.get("TC_HRM_PUNCH_TOKEN")),
                               zk_mode="mock" if DV.ZKTecoAdapter().mock else "device", active="hrm_time_devices",
                               **_ctx(conn))
    finally:
        conn.close()


@bp.route("/time/devices/save", methods=["POST"])
@login_required
@permission_required(MANAGE)
def device_save():
    f = request.form
    code = (f.get("code") or "").strip().upper()[:20]
    name = (f.get("name") or "").strip()[:80]
    kind = f.get("kind") if f.get("kind") in C.DEVICE_KINDS else "zkteco"
    if not code or not name:
        flash("hrm.msg.name_required", "error")
        return redirect(url_for("hrm_time.devices"))
    conn = get_db()
    try:
        port = f.get("port", type=int)
        if conn.execute("SELECT id FROM hrm_devices WHERE code=?", (code,)).fetchone():
            conn.execute("UPDATE hrm_devices SET name=?, kind=?, host=?, port=?, active=? WHERE code=?",
                         (name, kind, (f.get("host") or "").strip()[:80] or None, port,
                          0 if f.get("active") == "0" else 1, code))
        else:
            conn.execute("INSERT INTO hrm_devices (code, name, kind, host, port, active, created_at) "
                         "VALUES (?,?,?,?,?,1,?)", (code, name, kind, (f.get("host") or "").strip()[:80] or None,
                                                    port, utcnow()))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_device_save", code)
    flash("hrm.msg.saved", "success")
    return redirect(url_for("hrm_time.devices"))


@bp.route("/time/devices/map", methods=["POST"])
@login_required
@permission_required(MANAGE)
def device_map():
    f = request.form
    conn = get_db()
    try:
        dev = conn.execute("SELECT id FROM hrm_devices WHERE id=?", (f.get("device_id", type=int),)).fetchone()
        # the list of unknown numbers asks for the code (a whole employee list per row is too heavy)
        emp = conn.execute("SELECT id FROM prob_employees WHERE (id=? OR employee_code=?) AND COALESCE(is_deleted,0)=0",
                           (f.get("employee_id", type=int) or 0,
                            (f.get("employee_code") or "").split("·")[0].strip() or None)).fetchone()
        du = str(f.get("device_user") or "").strip()[:40]
        was = {(r["employee_id"], r["ts"]) for r in conn.execute(
            "SELECT employee_id, ts FROM hrm_punches WHERE device_id=? AND device_user=? AND employee_id IS NOT NULL",
            (dev["id"], du)).fetchall()} if dev else set()
        if emp:
            _in_scope(conn, emp["id"])
        # whoever has the number now loses it, with their stored punches: they must be in scope too
        scope = R.scope_ids(conn, current_user())
        had = {i for i, _ in was} | ({DV.mapping(conn, dev["id"]).get(du)} - {None} if dev else set())
        if scope is not None and had - scope:
            flash(_err("map_other_dept"), "error")
            return redirect(url_for("hrm_time.devices"))
        if not dev or not emp or not DV.map_user(conn, dev["id"], f.get("device_user"), emp["id"],
                                                 current_user().get("username")):
            flash(_err("map_failed"), "error")
        else:
            # the punches stored while unmapped now belong to someone: rebuild those days, and the days of
            # whoever had them until now
            linked = was | {(r["employee_id"], r["ts"]) for r in conn.execute(
                "SELECT employee_id, ts FROM hrm_punches WHERE device_id=? AND device_user=?",
                (dev["id"], du)).fetchall()}
            _rebuild_after_ingest(conn, {"days": linked}, current_user().get("username"))
            conn.commit()
            _audit("hrm_time_device_map", f"device {dev['id']} user {du}: employee "
                   f"{', '.join(map(str, sorted(had))) or 'none'} -> {emp['id']}")
            flash("hrm.time.msg.mapped", "success")
    finally:
        conn.close()
    return redirect(url_for("hrm_time.devices"))


@bp.route("/time/devices/link", methods=["POST"])
@login_required
@permission_required(MANAGE)
def device_link():
    """Punches of unknown clock numbers that the employee files know by now (the night does the same)."""
    conn = get_db()
    try:
        _company_wide(conn)
        n = R.link_waiting_punches(conn, current_user().get("username"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("hrm_time_punch_link", f"{n} waiting punches linked by the fingerprint number")
    flash("hrm.time.msg.linked" if n else "hrm.time.msg.linked_none", "success")
    return redirect(url_for("hrm_time.devices"))


def _rebuild_after_ingest(conn, c, by):
    """Rebuild the Cairo days the new punches touch (the day before too: a night shift)."""
    days = {}
    for emp, ts in c["days"]:
        d = E.utc_to_local(ts).date()
        for dd in (d - timedelta(days=1), d):
            if dd <= E.today():
                days.setdefault(dd, set()).add(emp)
    if len(days) > 10:          # an old backlog: month by month instead of one build per day
        out = E.build_range(conn, min(days), max(days), set().union(*days.values()), by)
        R.bell_new_exceptions(conn, out["new_exceptions"])
        return
    new = []
    for d in sorted(days):              # every touched day (a closed month answers 'closed' at once)
        r = E.build_day(conn, d, days[d], by)
        new += r.get("new_exceptions") or []
    R.bell_new_exceptions(conn, new)


def _flash_ingest(c):
    """Never a plain 'received' when rows were refused or belong to nobody: the batch list has the numbers."""
    if c["rejected"] or c["unmapped"]:
        flash("hrm.time.msg.imported_check", "error")
    else:
        flash("hrm.time.msg.imported", "success")


@bp.route("/time/devices/import", methods=["POST"])
@login_required
@permission_required(MANAGE)
def device_import():
    from app import tabular
    f = request.files.get("file")
    conn = get_db()
    try:
        dev = conn.execute("SELECT * FROM hrm_devices WHERE id=?", (request.form.get("device_id", type=int),)).fetchone()
        if not dev or not f:
            flash(_err("file_required"), "error")
            return redirect(url_for("hrm_time.devices"))
        try:
            rows = DV.rows_from_grid(tabular.read_grid(f)[0])
        except Exception:
            rows = None
        if rows is None:
            flash(_err("file_unreadable"), "error")
            return redirect(url_for("hrm_time.devices"))
        c = DV.ingest(conn, dict(dev), rows, "import", current_user().get("username"), (f.filename or "")[:120])
        _rebuild_after_ingest(conn, c, current_user().get("username"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("hrm_time_punch_import", f"device {dev['code']}: {c['inserted']} new, {c['duplicates']} dup, "
                                    f"{c['unmapped']} unmapped, {c['rejected']} rejected")
    _flash_ingest(c)
    return redirect(url_for("hrm_time.devices"))


@bp.route("/time/devices/<int:dev_id>/sync", methods=["POST"])
@login_required
@permission_required(MANAGE)
def device_sync(dev_id):
    conn = get_db()
    try:
        dev = conn.execute("SELECT * FROM hrm_devices WHERE id=?", (dev_id,)).fetchone()
        if not dev:
            abort(404)
        ad = DV.ZKTecoAdapter(mapped_users=list(DV.mapping(conn, dev_id)))
        try:
            rows = ad.fetch(dict(dev))
        except Exception:
            flash(_err("device_unreachable"), "error")
            return redirect(url_for("hrm_time.devices"))
        c = DV.ingest(conn, dict(dev), rows, "mock" if ad.mock else "device", current_user().get("username"))
        _rebuild_after_ingest(conn, c, current_user().get("username"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("hrm_time_device_sync", f"device {dev_id}: {c['inserted']} new")
    _flash_ingest(c)
    return redirect(url_for("hrm_time.devices"))


@bp.route("/api/punches", methods=["POST"])
def api_punches():
    """{"device": "CODE", "punches": [{"user": "17", "ts": "2026-11-29 07:58:00"}, ...]}.
    Idempotent: a re-sent punch counts as a duplicate. 503 until TC_HRM_PUNCH_TOKEN is set."""
    token = os.environ.get("TC_HRM_PUNCH_TOKEN") or ""
    if not token:
        return jsonify({"ok": False, "error": "disabled"}), 503
    sent = request.headers.get("X-HRM-Punch-Token") or ""
    if not hmac.compare_digest(sent.encode(), token.encode()):
        return jsonify({"ok": False, "error": "forbidden"}), 401
    data = request.get_json(silent=True) or {}
    items = data.get("punches")
    if not isinstance(items, list) or len(items) > DV.MAX_ROWS:
        return jsonify({"ok": False, "error": "bad_payload"}), 400
    conn = get_db()
    try:
        dev = conn.execute("SELECT * FROM hrm_devices WHERE code=? AND active=1",
                           (str(data.get("device") or "").strip().upper(),)).fetchone()
        if not dev:
            return jsonify({"ok": False, "error": "unknown_device"}), 400
        rows = [(i.get("user"), i.get("ts")) for i in items if isinstance(i, dict)]
        c = DV.ingest(conn, dict(dev), rows, "api", "agent:" + dev["code"])
        _rebuild_after_ingest(conn, c, "agent")
        conn.commit()
    except Exception:
        conn.rollback()
        return jsonify({"ok": False, "error": "failed"}), 500
    finally:
        conn.close()
    c.pop("days", None)
    return jsonify({"ok": True, **c})


# =============================================================================================
# Overtime
# =============================================================================================
@bp.route("/time/overtime")
@login_required
@permission_required(VIEW)
def overtime():
    period = _period_arg()
    status = request.args.get("status") or "pending"
    first, last = E.period_range(period)
    conn = get_db()
    try:
        ctx = _ctx(conn)
        scope, sargs = _scope()
        sql = ("FROM hrm_overtime o "
               "JOIN prob_employees e ON e.id=o.employee_id WHERE o.work_date>=? AND o.work_date<=?" + scope)
        args = [first.isoformat(), last.isoformat()] + sargs
        if status in C.OT_STATUSES:
            sql += " AND o.status=?"
            args.append(status)
        pg = _paged(conn, "o.*, e.employee_code, e.employee_name, e.department", sql, args,
                    "o.work_date DESC, e.employee_code, o.id", "p")
        rows = pg["rows"]
        st = E.settings(conn)
        cap_d, cap_m = st.get("time.ot_daily_cap_minutes"), st.get("time.ot_monthly_cap_minutes")
        month = {}
        for r in conn.execute("SELECT employee_id, SUM(minutes) AS m FROM hrm_overtime WHERE work_date>=? AND "
                              "work_date<=? AND status<>'rejected' GROUP BY employee_id",
                              (first.isoformat(), last.isoformat())).fetchall():
            month[r["employee_id"]] = int(r["m"] or 0)
        by_cat = {r["category"]: int(r["m"] or 0) for r in conn.execute(
            "SELECT o.category, SUM(o.minutes) AS m FROM hrm_overtime o JOIN prob_employees e ON e.id=o.employee_id "
            "WHERE o.work_date>=? AND o.work_date<=? AND o.status='approved'" + scope + " GROUP BY o.category",
            [first.isoformat(), last.isoformat()] + sargs).fetchall()}
        for r in rows:
            r["month_total"] = month.get(r["employee_id"], 0)
            r["over_day"] = bool(cap_d) and r["minutes"] > E._int(cap_d)
            r["over_month"] = bool(cap_m) and r["month_total"] > E._int(cap_m)
        hr_emp, hr_day = request.args.get("h_emp", type=int), E.as_date(request.args.get("h_date"))
        if hr_emp:
            _in_scope(conn, hr_emp)
        headroom = E.ot_headroom(conn, hr_emp, hr_day, request.args.get("h_min", type=int) or 0) \
            if hr_emp and hr_day else None
        return render_template("hrm/time/overtime.html", period=period, rows=rows, pg=pg, f_status=status, st=st,
                               headroom=headroom, emps=_emps(conn), h_emp=hr_emp, h_date=hr_day,
                               rates=E.ot_rates(conn), can_rules=user_has_permission(current_user(), PAY_RULES),
                               by_cat=by_cat, closed=E.is_closed(conn, period), cats=C.OT_CATEGORIES,
                               active="hrm_time_overtime", **ctx)
    finally:
        conn.close()


@bp.route("/time/overtime/decide", methods=["POST"])
@login_required
@permission_required(MANAGE, APPROVE)
def overtime_decide():
    dec = request.form.get("decision")
    ids = [int(x) for x in request.form.getlist("ot_id") if str(x).isdigit()]
    period = _period_arg()
    if dec not in ("approve", "reject") or not ids:
        flash("hrm.msg.bad_decision", "error")
        return redirect(url_for("hrm_time.overtime", period=period))
    note = (request.form.get("reason") or "").strip()[:300]
    if dec == "reject" and not note:
        flash("hrm.msg.reason_required", "error")
        return redirect(url_for("hrm_time.overtime", period=period))
    conn = get_db()
    n = mine = 0
    try:
        for i in ids:
            o = conn.execute("SELECT * FROM hrm_overtime WHERE id=?", (i,)).fetchone()
            if not o or o["status"] != "pending" or E.is_closed(conn, E.period_of(o["work_date"])) \
                    or not R.in_scope(conn, current_user(), o["employee_id"]):
                continue
            if _is_self(o["employee_id"]):
                mine += 1
                continue
            n += conn.execute("UPDATE hrm_overtime SET status=?, decided_by=?, decided_at=?, note=?, updated_at=? "
                              "WHERE id=? AND status='pending'",
                              ("approved" if dec == "approve" else "rejected", current_user().get("username"),
                               utcnow(), note or None, utcnow(), i)).rowcount or 0
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_ot_" + dec, f"{n} rows {ids}")
    flash("hrm.msg.self_approval" if mine else "hrm.time.msg.ot_decided", "error" if mine else "success")
    return redirect(url_for("hrm_time.overtime", period=period))


@bp.route("/time/overtime/record", methods=["POST"])
@login_required
@permission_required(MANAGE)
def overtime_record():
    """Record overtime by hand: planned and authorised in advance (pre_approved -> approved now)
    or reported after the fact (pending, decided like computed OT). A manual row replaces a
    pending computed one for the same day and category; a decided row stands."""
    f = request.form
    emp, d = f.get("employee_id", type=int), E.as_date(f.get("work_date"))
    cat, auth = f.get("category"), f.get("authorisation")
    mins, reason = f.get("minutes", type=int), (f.get("reason") or "").strip()[:300]
    period = E.period_of(d) if d else _period_arg()
    if not emp or not d or cat not in C.OT_CATEGORIES or auth not in C.OT_AUTH or not mins or not 0 < mins <= 1440:
        flash(_err("bad_ot"), "error")
        return redirect(url_for("hrm_time.overtime", period=period))
    if not reason:
        flash(_err("reason_required"), "error")
        return redirect(url_for("hrm_time.overtime", period=period))
    if _is_self(emp):
        flash("hrm.msg.self_approval", "error")
        return redirect(url_for("hrm_time.overtime", period=period))
    who, now = current_user().get("username"), utcnow()
    status = "approved" if auth == "pre_approved" else "pending"
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0", (emp,)).fetchone():
            abort(404)
        _in_scope(conn, emp)
        if E.is_closed(conn, period):
            flash(_err("period_closed"), "error")
            return redirect(url_for("hrm_time.overtime", period=period))
        o = conn.execute("SELECT * FROM hrm_overtime WHERE employee_id=? AND work_date=? AND category=?",
                         (emp, d.isoformat(), cat)).fetchone()
        if o and not (o["status"] == "pending" and o["source"] == "computed"):
            flash(_err("ot_exists"), "error")
            return redirect(url_for("hrm_time.overtime", period=period))
        vals = (mins, status, auth, who if status == "approved" else None, now if status == "approved" else None,
                reason, now)
        if o:
            conn.execute("UPDATE hrm_overtime SET minutes=?, status=?, source='manual', authorisation=?, decided_by=?, "
                         "decided_at=?, note=?, updated_at=? WHERE id=?", vals + (o["id"],))
        else:
            conn.execute("INSERT INTO hrm_overtime (minutes, status, source, authorisation, decided_by, decided_at, note, "
                         "updated_at, employee_id, work_date, category, created_at) VALUES (?,?,'manual',?,?,?,?,?,?,?,?,?)",
                         vals + (emp, d.isoformat(), cat, now))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_ot_record", f"employee {emp} {d} {cat} {mins} min {auth}: {reason}")
    flash("hrm.time.msg.ot_recorded", "success")
    return redirect(url_for("hrm_time.overtime", period=period))


@bp.route("/time/settings", methods=["POST"])
@login_required
@permission_required(MANAGE, APPROVE)
def settings_save():
    """Edit the time.* settings (hrm_time_manage): they go back to BLOCKED until an HR manager
    confirms them (hrm_time_approve, a separate post)."""
    back = request.form.get("back") if request.form.get("back") in ("overtime", "leave_admin") else "overtime"
    conn = get_db()
    try:
        now, who = utcnow(), current_user().get("username")
        if request.form.get("confirm"):
            _need(APPROVE)
            conn.execute("UPDATE hrm_settings SET value='confirmed', updated_at=?, updated_by=? "
                         "WHERE key='time.settings_status'", (now, who))
            _audit("hrm_time_settings_confirm", "time.* settings confirmed")
        else:
            routing_only = {x for x in C.SETTING_KEYS if x in request.form} == {"time.leave_hr_days"}
            _need(APPROVE) if routing_only else _need(MANAGE)   # the HR routing knob is the HR manager's
            hr_mgr = user_has_permission(current_user(), APPROVE)
            changed, was = [], E.settings(conn)
            for key in C.SETTING_KEYS:
                # the overtime rates live in the payroll rules (P-OT-*): a second copy here would mislead
                if key == "time.settings_status" or key.startswith("time.ot_rate.") or key not in request.form:
                    continue
                if key == "time.leave_hr_days" and not hr_mgr:     # applied at once: never by T&A
                    continue
                v = (request.form.get(key) or "").strip()[:20]
                if v and wf._num(v) is None:
                    flash(_err("bad_number"), "error")
                    return redirect(url_for("hrm_time." + back))
                conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key=?", (v, now, who, key))
                changed.append(f"{key}: {was.get(key) or '-'} -> {v or '-'}")
            if any(not c.startswith("time.leave_hr_days:") for c in changed):   # the routing knob is not a rule
                conn.execute("UPDATE hrm_settings SET value='blocked', updated_at=?, updated_by=? "
                             "WHERE key='time.settings_status'", (now, who))
            _audit("hrm_time_settings_save", "; ".join(changed))
        conn.commit()
    finally:
        conn.close()
    flash("hrm.msg.saved", "success")
    return redirect(url_for("hrm_time." + back))


# =============================================================================================
# Monthly close
# =============================================================================================
@bp.route("/time/periods")
@login_required
@permission_required(VIEW)
def periods():
    t = E.today()
    sel = _period_arg(E.period_of(date(t.year, t.month, 1) - timedelta(days=1)))
    conn = get_db()
    try:
        ctx = _ctx(conn)
        stored = {r["period"]: dict(r) for r in conn.execute("SELECT * FROM hrm_att_periods").fetchall()}
        plist, y, m = [], t.year, t.month
        for _ in range(12):
            p = f"{y:04d}-{m:02d}"
            plist.append({"period": p, "row": stored.get(p), "closed": (stored.get(p) or {}).get("status") == "closed"})
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        closed = E.is_closed(conn, sel)
        totals = k.closed_totals(conn, sel) if closed else E.month_totals(conn, sel)
        mine = R.scope_ids(conn, current_user())
        emps = {e["id"]: e for e in E.employees(conn, since=E.period_range(sel)[0])}
        if closed:
            for r in conn.execute("SELECT id, employee_code, employee_name FROM prob_employees WHERE id IN "
                                  "(SELECT employee_id FROM hrm_att_month_totals WHERE period=?)", (sel,)).fetchall():
                emps.setdefault(r["id"], dict(r))
        rows = sorted(({"e": emps.get(i, {"employee_code": i, "employee_name": ""}), **t2} for i, t2 in totals.items()
                       if mine is None or i in mine),
                      key=lambda x: str(x["e"].get("employee_code")))
        gaps = [] if closed else sorted(
            ({"e": emps.get(i, {}), "days": ds} for i, ds in E.no_shift_days(conn, sel).items() if mine is None or i in mine),
            key=lambda x: str(x["e"].get("employee_code")))
        pg = _pages(len(rows), "p")
        return render_template("hrm/time/periods.html", plist=plist, sel=sel, closed=closed, pg=pg,
                               rows=rows[(pg["p"] - 1) * PAGE:pg["p"] * PAGE], gaps=gaps[:200], gaps_n=len(gaps),
                               pay_locked=closed and E.payroll_locked(conn, sel),
                               blockers=E.close_blockers(conn, sel), cats=C.OT_CATEGORIES,
                               row=stored.get(sel), active="hrm_time_periods", **ctx)
    finally:
        conn.close()


@bp.route("/time/periods/close", methods=["POST"])
@login_required
@permission_required(MANAGE)
def period_close():
    p = _period_arg("")
    conn = get_db()
    try:
        _company_wide(conn)
        res = E.close_period(conn, p, current_user())
        if res.get("ok"):
            R.bell_role(conn, "payroll_maker", f"hrm:attclose:{p}:{utcnow()}", "Attendance month closed for payroll", p,
                        url_for("hrm_time.periods", period=p))
            conn.commit()
        elif res["error"] == "new_exceptions":     # keep the rebuild: the employees explain first
            R.bell_new_exceptions(conn, res["new"])
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if res.get("ok"):
        _audit("hrm_time_period_close", f"{p}: {res['employees']} employees")
        flash("hrm.time.msg.closed", "success")
    else:
        flash("hrm.time.err." + res["error"], "error")
    return redirect(url_for("hrm_time.periods", period=p or None))


@bp.route("/time/periods/reopen", methods=["POST"])
@login_required
@permission_required(APPROVE)
def period_reopen():
    p, why = _period_arg(""), (request.form.get("reason") or "").strip()[:500]
    conn = get_db()
    try:
        _company_wide(conn)
        res = E.reopen_period(conn, p, current_user(), why) if p else {"error": "bad_period"}
        if res.get("ok"):
            # one bell per reopening: the month can be closed and opened again more than once
            R.bell_role(conn, "payroll_maker", f"hrm:attreopen:{p}:{utcnow()}", "Attendance month reopened", p,
                        url_for("hrm_time.periods", period=p))
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if res.get("ok"):
        _audit("hrm_time_period_reopen", f"{p}: closed -> open, {res['runs']} payroll run(s) must be recalculated: {why}")
        flash("hrm.time.msg.reopened", "success")
    else:
        flash("hrm.time.err." + res["error"], "error")
    return redirect(url_for("hrm_time.periods", period=p or None))


@bp.route("/time/periods/<period>/totals.csv")
@login_required
@permission_required(VIEW)
def period_csv(period):
    _need(EXPORT)
    if not E.valid_period(period):
        abort(404)
    conn = get_db()
    try:
        totals = k.closed_totals(conn, period)
        if totals is None:
            abort(404)
        mine = R.scope_ids(conn, current_user())
        totals = {i: t for i, t in totals.items() if mine is None or i in mine}
        codes = {r["id"]: (r["employee_code"], r["employee_name"]) for r in conn.execute(
            "SELECT id, employee_code, employee_name FROM prob_employees").fetchall()}
    finally:
        conn.close()
    rows = []
    for emp, t in sorted(totals.items(), key=lambda x: str(codes.get(x[0], ("",))[0])):
        c = codes.get(emp, ("", ""))
        rows.append([c[0], c[1], str(t["worked_days"]), str(t["absent_days"]), str(t["unpaid_leave_days"]),
                     str(t["penalties_days"]), t["late_minutes"], t.get("early_minutes", 0)]
                    + [t["ot_minutes"].get(x, 0) for x in C.OT_CATEGORIES])
    _audit("hrm_data_export", f"attendance totals {period}: {len(rows)} rows")
    return _csv(f"attendance_totals_{period}.csv",
                ["employee_code", "employee_name", "worked_days", "absent_days", "unpaid_leave_days",
                 "penalties_days", "late_minutes", "early_minutes"] + [f"ot_{x}_minutes" for x in C.OT_CATEGORIES], rows)


# =============================================================================================
# Leave administration
# =============================================================================================
@bp.route("/time/leave-admin")
@login_required
@permission_required(VIEW)
def leave_admin():
    conn = get_db()
    try:
        ctx = _ctx(conn)
        rules = [dict(r) for r in conn.execute("SELECT * FROM hrm_leave_rules ORDER BY leave_type, min_service_months")]
        cal = conn.execute("SELECT * FROM hrm_calendars ORDER BY is_default DESC, id LIMIT 1").fetchone()
        hols = [dict(r) for r in conn.execute("SELECT * FROM hrm_holidays WHERE calendar_id=? ORDER BY holiday_date",
                                              (cal["id"] if cal else 0,)).fetchall()]
        emp_id = request.args.get("employee_id", type=int)
        ledger = []
        if emp_id:
            _in_scope(conn, emp_id)
            ledger = [dict(r) for r in conn.execute(
                "SELECT * FROM hrm_leave_ledger WHERE employee_id=? ORDER BY entry_date DESC, id DESC",
                (emp_id,)).fetchall()]
        run = None
        if request.args.get("preview_year", type=int):
            run = L.accrual_run(conn, request.args.get("preview_year", type=int), dry_run=True,
                                employee_ids=R.scope_ids(conn, current_user()))
        everyone, coll = _emps(conn), None
        tab = request.args.get("tab") or "types"
        if ctx["can_approve"] and request.args.get("from_date"):
            coll, err = R.collective_plan(conn, current_user(), request.args)
            if err:
                flash(_err(err), "error")
        return render_template("hrm/time/leave_admin.html", rules=rules, cal=dict(cal) if cal else None, hols=hols,
                               emps=everyone, emp_id=emp_id, ledger=ledger, run=run, coll=coll,
                               depts=_departments(everyone), coll_types=R.collective_types(conn),
                               st=E.settings(conn), year=E.today().year, tab=tab,
                               booked=R.collective_bookings(conn, current_user()) if tab == "collective" and ctx["can_approve"] else [],
                               types=_names(ctx["leave_types"]), all_types=R.leave_types(conn, active=False),
                               active="hrm_time_leave_admin", **ctx)
    finally:
        conn.close()


@bp.route("/time/leave-admin/collective", methods=["POST"])
@login_required
@permission_required(APPROVE)
def collective_leave():
    """Book what the preview showed; the plan is worked out again here, on the balances of this moment."""
    f = request.form
    plan, err = R.collective_commit(current_user(), f)
    if err:
        flash(_err(err), "error")
        return _la("collective", **{x: f.get(x) or None for x in ("leave_type", "from_date", "to_date", "dept")})
    flash("hrm.leave.msg.collective" if plan["people"] else "hrm.leave.msg.collective_none", "success" if plan["people"] else "error")
    return _la("collective", booked=len(plan["people"]), left=len(plan["skip"]))


@bp.route("/time/leave-admin/collective/withdraw", methods=["POST"])
@login_required
@permission_required(APPROVE)
def collective_withdraw():
    """The shutdown moved, or the wrong department was chosen: one button takes the leave back for everybody."""
    n, err = R.collective_withdraw(current_user(), request.form.get("id", type=int), request.form.get("reason"))
    if err:
        flash(_err(err), "error")
        return _la("collective")
    flash("hrm.leave.msg.collective_off", "success")
    return _la("collective", back=n["back"], kept=n["kept"])


def _la(tab, **kw):
    return redirect(url_for("hrm_time.leave_admin", tab=tab, **kw))


@bp.route("/time/leave-admin/type", methods=["POST"])
@login_required
@permission_required(MANAGE, APPROVE)
def leave_type_save():
    f = request.form
    conn = get_db()
    try:
        who, now = current_user().get("username"), utcnow()
        new = not f.get("id")
        if new:                 # a new type: BLOCKED until the HR manager confirms it, like the seeded ones
            _need(MANAGE)
            name = (f.get("name_en") or "").strip()[:80]
            code = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:30]
            if not code:
                flash("hrm.msg.name_required", "error")
                return _la("types")
            if conn.execute("SELECT id FROM hrm_leave_types WHERE code=?", (code,)).fetchone():
                flash("hrm.msg.duplicate", "error")
                return _la("types")
            conn.execute("INSERT INTO hrm_leave_types (code, name_en, status, active, created_at) "
                         "VALUES (?,?,'blocked',1,?)", (code, name, now))
            t = conn.execute("SELECT * FROM hrm_leave_types WHERE code=?", (code,)).fetchone()
        else:
            t = conn.execute("SELECT * FROM hrm_leave_types WHERE id=?", (f.get("id", type=int),)).fetchone()
        if not t:
            abort(404)
        if f.get("confirm"):
            _need(APPROVE)
            conn.execute("UPDATE hrm_leave_types SET status='confirmed', confirmed_by=?, confirmed_at=? WHERE id=?",
                         (who, now, t["id"]))
            _audit("hrm_leave_type_confirm", f"{t['code']}: {t['status']} -> confirmed")
        else:
            _need(MANAGE)
            mx, carry = (f.get("max_days_per_request") or "").strip(), (f.get("carry_max_days") or "").strip()
            if (mx and wf._num(mx) is None) or (carry and wf._num(carry) is None):
                conn.rollback()                 # a new type is not kept half typed
                flash(_err("bad_number"), "error")
                return _la("types")
            conn.execute("UPDATE hrm_leave_types SET name_ar=?, name_tr=?, is_paid=?, balance_tracked=?, "
                         "requires_document=?, count_basis=?, max_days_per_request=?, carry_max_days=?, active=?, "
                         "status='blocked' WHERE id=?",
                         ((f.get("name_ar") or "").strip()[:80] or t["name_ar"],
                          (f.get("name_tr") or "").strip()[:80] or t["name_tr"],
                          1 if f.get("is_paid") else 0, 1 if f.get("balance_tracked") else 0,
                          1 if f.get("requires_document") else 0,
                          f.get("count_basis") if f.get("count_basis") in ("working", "calendar") else "working",
                          mx or None, carry or None, 0 if f.get("active") == "0" else 1, t["id"]))
            after = conn.execute("SELECT * FROM hrm_leave_types WHERE id=?", (t["id"],)).fetchone()
            diff = "; ".join(f"{c}: {t[c]} -> {after[c]}" for c in (
                "is_paid", "balance_tracked", "requires_document", "count_basis", "max_days_per_request",
                "carry_max_days", "active", "status") if t[c] != after[c])
            conn.commit()
            _audit("hrm_leave_type_" + ("add" if new else "save"), f"{t['code']} {diff}")
        conn.commit()
    finally:
        conn.close()
    flash("hrm.msg.saved", "success")
    return _la("types")


@bp.route("/time/leave-admin/rule", methods=["POST"])
@login_required
@permission_required(MANAGE, APPROVE)
def leave_rule_save():
    f = request.form
    conn = get_db()
    try:
        who, now = current_user().get("username"), utcnow()
        rid = f.get("id", type=int)
        if f.get("confirm") and rid:
            _need(APPROVE)
            conn.execute("UPDATE hrm_leave_rules SET status='confirmed', confirmed_by=?, confirmed_at=? WHERE id=?",
                         (who, now, rid))
            _audit("hrm_leave_rule_confirm", str(rid))
        elif f.get("delete") and rid:
            _need(MANAGE)
            conn.execute("UPDATE hrm_leave_rules SET effective_to=?, status='blocked' WHERE id=?",
                         ((E.today() - timedelta(days=1)).isoformat(), rid))
            _audit("hrm_leave_rule_end", str(rid))
        else:
            _need(MANAGE)
            lt = (f.get("leave_type") or "").strip()
            ef = E.as_date(f.get("effective_from"))
            try:
                lo = int(f.get("min_service_months") or 0)
                hi = int(f["max_service_months"]) if (f.get("max_service_months") or "").strip() else None
            except ValueError:
                lo, hi = -1, None
            d = (f.get("days") or "").strip()
            if (not conn.execute("SELECT id FROM hrm_leave_types WHERE code=?", (lt,)).fetchone() or not ef
                    or lo < 0 or (hi is not None and hi <= lo) or wf._num(d) is None or wf._num(d) < 0):
                flash(_err("bad_rule"), "error")
                return _la("rules")
            # lane J: a band can be limited to one employment (contract) type
            from app.hrm.core.services import CONTRACT_TYPES
            et = f.get("employment_type") if f.get("employment_type") in CONTRACT_TYPES else None
            conn.execute("INSERT INTO hrm_leave_rules (leave_type, min_service_months, max_service_months, days, "
                         "effective_from, status, created_by, created_at, employment_type) "
                         "VALUES (?,?,?,?,?,'blocked',?,?,?)",
                         (lt, lo, hi, str(k.days(d)), ef.isoformat(), who, now, et))
            _audit("hrm_leave_rule_add", f"{lt} {lo}-{hi} {d} {et or 'all types'}")
        conn.commit()
    finally:
        conn.close()
    flash("hrm.msg.saved", "success")
    return _la("rules")


@bp.route("/time/leave-admin/calendar", methods=["POST"])
@login_required
@permission_required(MANAGE, APPROVE)
def calendar_save():
    f = request.form
    conn = get_db()
    try:
        cal = conn.execute("SELECT * FROM hrm_calendars ORDER BY is_default DESC, id LIMIT 1").fetchone()
        if not cal:
            abort(404)
        who, now = current_user().get("username"), utcnow()
        act, note = f.get("action"), ""
        if act == "confirm_calendar":
            _need(APPROVE)
            conn.execute("UPDATE hrm_calendars SET status='confirmed' WHERE id=?", (cal["id"],))
        elif act == "weekend":
            _need(MANAGE)
            wk = sorted({int(x) for x in f.getlist("weekend") if str(x).isdigit() and 0 <= int(x) <= 6})
            conn.execute("UPDATE hrm_calendars SET weekend_days=?, status='blocked' WHERE id=?",
                         (",".join(map(str, wk)), cal["id"]))
            note = f"weekend {cal['weekend_days']} -> {','.join(map(str, wk))}"
        elif act == "holiday_add":
            _need(MANAGE)
            d = E.as_date(f.get("holiday_date"))
            name = (f.get("name_en") or "").strip()[:80]
            if not d or not name:
                flash(_err("dates_required"), "error")
                return _la("calendar")
            conn.execute("INSERT OR IGNORE INTO hrm_holidays (calendar_id, holiday_date, name_en, name_ar, name_tr, "
                         "status, created_at) VALUES (?,?,?,?,?,'blocked',?)",
                         (cal["id"], d.isoformat(), name, (f.get("name_ar") or "").strip()[:80] or None,
                          (f.get("name_tr") or "").strip()[:80] or None, now))
        elif act in ("holiday_confirm", "holiday_delete"):
            h = conn.execute("SELECT * FROM hrm_holidays WHERE id=?", (f.get("holiday_id", type=int),)).fetchone()
            if not h:
                abort(404)
            if E.is_closed(conn, E.period_of(h["holiday_date"])):
                flash(_err("period_closed"), "error")
                return _la("calendar")
            if act == "holiday_confirm":
                _need(APPROVE)
                conn.execute("UPDATE hrm_holidays SET status='confirmed', confirmed_by=? WHERE id=?", (who, h["id"]))
            else:
                _need(MANAGE)
                conn.execute("DELETE FROM hrm_holidays WHERE id=?", (h["id"],))
            note = f"{h['holiday_date']}: {h['status']} -> {'confirmed' if act == 'holiday_confirm' else 'removed'}"
            if E.as_date(h["holiday_date"]) <= E.today():       # a day already built follows the calendar now
                built = E.build_day(conn, h["holiday_date"], by=who)
                R.bell_new_exceptions(conn, built.get("new_exceptions") or [])
        conn.commit()
        _audit("hrm_leave_calendar_" + str(act), note or f.get("holiday_date") or "")
    finally:
        conn.close()
    flash("hrm.msg.saved", "success")
    return _la("calendar")


@bp.route("/time/leave-admin/accrual", methods=["POST"])
@login_required
@permission_required(MANAGE)
def accrual_run():
    year = request.form.get("year", type=int) or E.today().year
    if not request.form.get("commit"):
        return _la("accrual", preview_year=year)
    conn = get_db()
    try:
        _company_wide(conn)
        out = L.accrual_run(conn, year, dry_run=False, by=current_user().get("username"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("hrm_leave_accrual_run", f"{year}: {out['granted']} grants, {out['days']} days")
    flash("hrm.leave.msg.accrued", "success")
    return _la("accrual")


@bp.route("/time/leave-admin/carry", methods=["POST"])
@login_required
@permission_required(MANAGE)
def carry_run():
    year = request.form.get("year", type=int) or (E.today().year - 1)
    lt = request.form.get("leave_type") or "annual"
    conn = get_db()
    try:
        _company_wide(conn)
        out = L.carry_over(conn, year, lt, dry_run=not request.form.get("commit"), by=current_user().get("username"))
        if out.get("error"):
            flash(_err(out["error"]), "error")
            conn.rollback()
            return _la("accrual")
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_leave_carry", f"{lt} {year}: {out}")
    flash("hrm.leave.msg.carried" if request.form.get("commit") else "hrm.leave.msg.carry_preview", "success")
    return _la("accrual")


@bp.route("/time/leave-admin/adjust", methods=["POST"])
@login_required
@permission_required(MANAGE)
def ledger_adjust():
    f = request.form
    emp = f.get("employee_id", type=int)
    lt = f.get("leave_type") or ""
    d = E.as_date(f.get("entry_date")) or E.today()
    reason = (f.get("reason") or "").strip()[:200]
    n = wf._num(f.get("days"))
    conn = get_db()
    try:
        ok = (conn.execute("SELECT id FROM prob_employees WHERE id=?", (emp,)).fetchone()
              and conn.execute("SELECT id FROM hrm_leave_types WHERE code=?", (lt,)).fetchone())
        if not ok or n is None or n == 0 or abs(n) > 400 or not reason:
            flash(_err("bad_adjust"), "error")
            return _la("ledger", employee_id=emp or None)
        _in_scope(conn, emp)
        if _is_self(emp):
            flash("hrm.msg.self_approval", "error")
            return _la("ledger", employee_id=emp)
        L.entry(conn, emp, lt, "adjust", str(n), d, "manual:" + reason, current_user().get("username"))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_leave_adjust", f"employee {emp} {lt} {n} on {d}: {reason}")
    flash("hrm.msg.saved", "success")
    return _la("ledger", employee_id=emp)


# =============================================================================================
# HR lane J — time & leave options (BLOCKED until confirmed), web punch, payroll-inputs export
# =============================================================================================
from decimal import Decimal                  # noqa: E402

from app.hrm.time import options as OPT      # noqa: E402


@bp.route("/time/options", methods=["GET", "POST"])
@login_required
@permission_required(VIEW, MANAGE, APPROVE)
def time_options():
    conn = get_db()
    try:
        if request.method == "POST":
            if request.form.get("confirm"):
                _need(APPROVE)
                err = OPT.confirm(conn, current_user())
                if err:
                    flash(err, "error")
                else:
                    _audit("hrm_time_options_confirm", "time.opt.* confirmed")
                    flash("hrm.time.opt.msg_confirmed", "success")
            else:
                _need(MANAGE, APPROVE)
                try:
                    changed = OPT.save(conn, request.form, current_user())
                except ValueError as e:
                    conn.rollback()
                    flash(str(e), "error")
                    return redirect(url_for("hrm_time.time_options"))
                _audit("hrm_time_options_save", "; ".join(changed))
                flash("hrm.msg.saved", "success")
            conn.commit()
            return redirect(url_for("hrm_time.time_options"))
        ctx = _ctx(conn)
        return render_template("hrm/time/options.html", o=OPT.load(conn), yes_no=OPT.YES_NO, active="hrm_time_options",
                               **ctx)
    finally:
        conn.close()


@bp.route("/me/punch", methods=["POST"])
@login_required
@permission_required("hrm_self")
def me_punch():
    """Web punch (off by default): allowed roles only, optional IP allow-list; records the IP and,
    when the browser shares it, the location. The daily build treats it like a device punch."""
    me = _me_or_none()
    if not me:
        abort(404)
    ip = OPT.client_ip(request)
    conn = get_db()
    try:
        if not OPT.web_punch_allowed(conn, current_user(), ip):
            abort(403)
        now = utcnow()
        last = conn.execute("SELECT ts FROM hrm_punches WHERE employee_id=? AND source='web' ORDER BY ts DESC LIMIT 1",
                            (me["id"],)).fetchone()
        if last and (datetime.strptime(now, "%Y-%m-%d %H:%M:%S") -
                     datetime.strptime(str(last["ts"])[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() < OPT.WEB_PUNCH_GAP_SECONDS:
            flash("hrm.time.opt.err_punch_twice", "error")
            return redirect(url_for("hrm_time.me_attendance"))
        geo = ""
        try:
            lat, lng = float(request.form.get("lat", "")), float(request.form.get("lng", ""))
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                geo = f";geo={lat:.5f},{lng:.5f}"
        except ValueError:
            pass
        conn.execute("INSERT INTO hrm_punches (device_id, device_user, employee_id, ts, source, ref, created_at) "
                     "VALUES (NULL, ?, ?, ?, 'web', ?, ?)", (f"web:{me['id']}", me["id"], now, f"ip={ip[:45]}{geo}", now))
        conn.commit()
        E.build_day(conn, E.today(), [me["id"]], by=current_user().get("username"))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_time_web_punch", f"employee {me['id']} ip={ip}")
    flash("hrm.time.opt.msg_punched", "success")
    return redirect(url_for("hrm_time.me_attendance"))


def web_punch_ok():
    """For the template: may the signed-in user punch from this browser?"""
    conn = get_db()
    try:
        return OPT.web_punch_allowed(conn, current_user(), OPT.client_ip(request))
    finally:
        conn.close()


@bp.route("/time/periods/<period>/payroll-inputs.csv")
@login_required
@permission_required(VIEW)
def period_payroll_inputs(period):
    """A CLOSED month's OT hours per kernel bucket + sick days, for USoft during the parallel run and
    for reconciliation. NOT an upload file: the platform payroll run already takes the closed
    month's OT, so the columns are named att_* and /hr/payroll/inputs refuses them (no double OT).
    Sick days follow the leave type's count basis and the half-day rule, as month_totals does.
    Gated by hrm_data_export and audited."""
    _need(EXPORT)
    if not E.valid_period(period):
        abort(404)
    from app.hrm.payroll.constants import OT_CATEGORIES as PAY_OT
    bucket = {"ordinary": PAY_OT.get("day"), "night": PAY_OT.get("night"), "rest_day": PAY_OT.get("rest"),
              "public_holiday": PAY_OT.get("holiday")}
    cols = ["ot_day_hours", "ot_night_hours", "ot_rest_hours", "sick_days"]
    heads = ["employee_code"] + [f"att_{c_}" for c_ in cols]      # never the upload codes
    conn = get_db()
    try:
        totals = k.closed_totals(conn, period)
        if totals is None:
            abort(404)
        mine = R.scope_ids(conn, current_user())
        totals = {i: t for i, t in totals.items() if mine is None or i in mine}
        first, last = E.period_range(period)
        sick = {}
        lt = conn.execute("SELECT count_basis FROM hrm_leave_types WHERE code='sick'").fetchone()
        wk, hol = E.calendar(conn)
        for r in conn.execute("SELECT employee_id, from_date, to_date, days FROM ppl_leave WHERE status='approved' AND "
                              "leave_type='sick' AND from_date<=? AND to_date>=?",
                              (last.isoformat(), first.isoformat())).fetchall():
            a, b = max(E.as_date(r["from_date"]), first), min(E.as_date(r["to_date"]), last)
            n = E._working_days(a, b, wk, hol) if lt and lt["count_basis"] == "working" else max((b - a).days + 1, 0)
            if r["days"] is not None and Decimal(str(r["days"])) < 1:      # a half day stays a half day
                n = min(n, 1) * Decimal("0.5")
            sick[r["employee_id"]] = sick.get(r["employee_id"], 0) + Decimal(n)
        codes = {r["id"]: r["employee_code"] for r in conn.execute("SELECT id, employee_code FROM prob_employees").fetchall()}
    finally:
        conn.close()
    rows = []
    for emp, t in sorted(totals.items(), key=lambda x: str(codes.get(x[0], ""))):
        hours = {c: Decimal("0") for c in cols}
        for cat, m in (t.get("ot_minutes") or {}).items():
            b = bucket.get(cat)
            if b:
                hours[b] += Decimal(int(m or 0)) / Decimal(60)
        rows.append([codes.get(emp, "")] + [str(hours[c].quantize(Decimal("0.01"))) for c in cols[:3]]
                    + [str(k.days(sick.get(emp, 0))).rstrip("0").rstrip(".")])
    _audit("hrm_data_export", f"payroll inputs {period}: {len(rows)} rows")
    return _csv(f"attendance_reference_{period}.csv", heads, rows)
# ---- end lane J ----

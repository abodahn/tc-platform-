"""HR payroll (lane C, PPTX P2.3) under /hr.

  /hr/payroll                         periods + runs (open a period, start a run)
  /hr/payroll/inputs[/<id>]           input batches: staging, checksum, idempotency, control totals, maker-checker
  /hr/payroll/runs/<id>               draft per employee, variance, approval chain, lock (SHA-256)
  /hr/payroll/runs/<id>/emp/<emp>     one employee's calculation trace
  /hr/payroll/runs/<id>/bank[.xlsx]   bank Excel + cash sheet (LOCKED run only, total = net)
  /hr/payroll/runs/<id>/gl[.csv]      balanced GL journal;  /register.csv
  /hr/payroll/payslips[/<id>.pdf]     issued payslips (Arabic PDF);  /print.pdf = a whole month in one file
  /hr/payroll/adjustments             adjustments / retro (maker-checker)
  /hr/payroll/advances[/<id>]         advances & loans with installments
  /hr/payroll/penalties[.csv]         penalty-days ledger
  /hr/payroll/statutory               ETA / NOSI files (needs_official_template);  /form.csv = data for the forms
  /hr/payroll/rules                   rule versions, blocked flags, activation (maker-checker)
  /hr/me/payslips[/<id>.pdf]          the employee's own payslips only
  /hr/me/advances                     the employee's own advances + request
"""
import csv
import io
from decimal import Decimal

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db, log_audit
from app.hrm import workflow as wf
from app.hrm.payroll import advances as adv, forms, inputs as pin, ledgers, outputs, rules as R, runs
from app.hrm.payroll.constants import ADJ_CATEGORIES, ADV_KINDS, INPUT_SOURCES
from app.hrm.processes import PROCESSES
from app.security import user_has_permission
from app.services.reports import _cell

bp = Blueprint("hrm_pay", __name__, url_prefix="/hr")

VIEW = ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")


def _can(p):
    return user_has_permission(current_user(), p)


def _money_fn():
    show = _can("hrm_pay_amounts_view")

    def money(v):
        if v is None or str(v) == "":           # also a template's undefined: a limited account gets no run totals
            return "—"
        if not show:
            return "•••"
        return f"{Decimal(str(v)):,.2f}"
    return money


def _render(tpl, **kw):
    kw.setdefault("active", "hrm_payroll")
    kw.setdefault("me", current_user()["username"])
    return render_template(tpl, money=_money_fn(), dept_limit=SC.dept_limit(current_user()), show_amounts=_can("hrm_pay_amounts_view"), **kw)


def _err(code):
    flash(code if str(code).startswith("hrm.") else f"hrm.pay.err.{code}", "error")


def _ok(key="hrm.pay.msg.saved"):
    flash(key, "success")


def _audit(action, detail):
    try:
        log_audit(current_user()["username"], action, detail)
    except Exception:
        pass


def _emp_by_code(conn, code):
    r = conn.execute("SELECT id FROM prob_employees WHERE employee_code=? AND COALESCE(is_deleted,0)=0",
                     ((code or "").strip(),)).fetchone()
    return r["id"] if r else None


def _run_or_404(conn, run_id):
    r = runs.get_run(conn, run_id)
    if not r:
        abort(404)
    return r


def _download(data, name, mime):
    return Response(data, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                  "Cache-Control": "no-store"})


def _export_gate():
    if not (_can("hrm_data_export") and _can("hrm_pay_amounts_view")):
        abort(403)


def _locked_run(conn, run_id):
    """A locked run whose stored lines still match its SHA-256 — the only source of an
    export. 409 when it is not locked or the tamper check fails."""
    run = _run_or_404(conn, run_id)
    if run["status"] not in outputs.LOCKED or run["sha_ok"] is not True:
        abort(409)
    return run


# ---- periods & runs ------------------------------------------------------------------
@bp.route("/payroll")
@login_required
@permission_required(*VIEW)
def payroll_index():
    conn = get_db()
    try:
        rows = runs.periods(conn)
        limited = SC.limited(conn, current_user())      # lane J: a whole month's net is not for a scoped user
        if limited:
            for p in rows:
                for r in p["runs"]:
                    r["totals"] = {}
        return _render("hrm/payroll/index.html", periods=rows, limited=limited, tab="periods")
    finally:
        conn.close()


@bp.route("/payroll/periods/<period>/cutoff", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def period_cutoff(period):
    err = runs.set_cutoff(period, request.form.get("cutoff"), request.form.get("reason"), current_user())
    _err(err) if err else _ok()
    return redirect(url_for("hrm_pay.payroll_index"))


@bp.route("/payroll/periods", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage")
def payroll_period_new():
    conn = get_db()
    try:
        pid, err = runs.open_period(conn, request.form.get("period", "").strip(), request.form.get("cutoff"),
                                    current_user())
        if err:
            conn.rollback()
            _err(err)
        else:
            conn.commit()
            _audit("hrm_pay_period_open", request.form.get("period", ""))
            _ok()
    finally:
        conn.close()
    return redirect(url_for("hrm_pay.payroll_index"))


@bp.route("/payroll/runs", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage")
def payroll_run_new():
    rid, err = runs.create_run(request.form.get("period", "").strip(), current_user())
    if err:
        _err(err)
        return redirect(url_for("hrm_pay.payroll_index"))
    _ok("hrm.pay.msg.calculated")
    return redirect(url_for("hrm_pay.run_view", run_id=rid))


def _chain(conn, run):
    """[{key, state: done|current|todo|rejected}] for the P2.3 steps + the log."""
    steps = PROCESSES["p23_payroll"]["steps"]
    log = wf.history(run["wf_instance_id"]) if run["wf_instance_id"] else []
    t = runs.open_task(conn, run)
    cur = t["step_key"] if t else None
    keys = [s["key"] for s in steps]
    idx = keys.index(cur) if cur in keys else (len(keys) if run["status"] == "paid" else -1)
    out = [{"key": k, "state": "done" if i < idx else ("current" if i == idx else "todo"),
            "sig": steps[i].get("requires_signature")} for i, k in enumerate(keys)]
    return out, log, t


@bp.route("/payroll/runs/<int:run_id>")
@login_required
@permission_required(*VIEW)
def run_view(run_id):
    u = current_user()
    q = (request.args.get("q") or "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    conn = get_db()
    try:
        run = _run_or_404(conn, run_id)
        chain, log, task = _chain(conn, run)
        can_act = bool(task) and task["id"] in {t["id"] for t in wf.pending_for(u)}      # the engine's own rules
        emps = runs.run_employees(conn, run_id, q or None, limit=100, offset=(page - 1) * 100,
                                  scope=SC.sql(conn, u))                       # lane J: pay-group scope
        waiting = ledgers.waiting(conn, run["period"]) if run["status"] in ("draft", "in_approval", "approved") else []
        limited = SC.limited(conn, u)      # nor the whole run's totals, issues and waiting items
        # what _j_pay_scope refuses is not offered: run actions with anybody outside the limit in the run
        whole = not limited or _j_all_allowed(conn, u, "SELECT employee_id FROM hrm_pay_run_emps WHERE run_id=?", run_id)
        if limited:
            codes = {e["employee_code"] for e in runs.run_employees(conn, run_id, limit=100000, scope=SC.sql(conn, u))}
            run["totals"], run["issues"] = {"employees": len(codes)}, [i for i in run["issues"] if i.get("employee_code") in codes]
            waiting = SC.filter_rows(conn, u, waiting)
        return _render("hrm/payroll/run.html", run=run, chain=chain, log=log, task=task, can_act=can_act and whole,
                       limited=limited, whole=whole,
                       waiting=waiting, emps=emps, q=q, page=page, tab="periods",
                       # read only where the lock button is: it goes through the whole month
                       lock_why=runs.lock_check(conn, run) if run["status"] == "approved" else [])
    finally:
        conn.close()


@bp.route("/payroll/runs/<int:run_id>/recalc", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage")
def run_recalc(run_id):
    err = runs.recalculate(run_id, current_user())
    _err(err) if err else _ok("hrm.pay.msg.calculated")
    return redirect(url_for("hrm_pay.run_view", run_id=run_id))


@bp.route("/payroll/runs/<int:run_id>/cancel", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage")
def run_cancel(run_id):
    err = runs.cancel(run_id, current_user())
    _err(err) if err else _ok()
    return redirect(url_for("hrm_pay.payroll_index"))


@bp.route("/payroll/runs/<int:run_id>/act", methods=["POST"])
@login_required
@permission_required(*VIEW)
def run_act(run_id):
    conn = get_db()
    try:
        run = _run_or_404(conn, run_id)
        task = runs.open_task(conn, run)
    finally:
        conn.close()
    if not task or str(task["id"]) != request.form.get("task_id"):
        _err("closed")
        return redirect(url_for("hrm_pay.run_view", run_id=run_id))
    decision = request.form.get("decision")
    res = wf.act(task["id"], current_user(), decision, request.form.get("reason"))
    if res["ok"]:
        _ok("hrm.pay.msg.approved" if decision != "reject" else "hrm.pay.msg.rejected")
    else:
        _err(res["error"])
    return redirect(url_for("hrm_pay.run_view", run_id=run_id))


@bp.route("/payroll/runs/<int:run_id>/budget", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def run_budget(run_id):
    if not _can("hrm_pay_amounts_view"):
        abort(403)
    conn = get_db()
    try:
        run = _run_or_404(conn, run_id)
    finally:
        conn.close()
    err = runs.set_budget(run["period"], request.form.get("budget", ""), current_user())
    _err(err) if err else _ok()
    return redirect(url_for("hrm_pay.run_view", run_id=run_id))


@bp.route("/payroll/runs/<int:run_id>/lock", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def run_lock(run_id):
    err = runs.lock(run_id, current_user())
    _err(err) if err else _ok("hrm.pay.msg.locked")
    return redirect(url_for("hrm_pay.run_view", run_id=run_id))


@bp.route("/payroll/runs/<int:run_id>/emp/<int:emp_id>")
@login_required
@permission_required(*VIEW)
def run_emp(run_id, emp_id):
    conn = get_db()
    try:
        run = _run_or_404(conn, run_id)
        x = conn.execute("SELECT x.*, p.employee_name FROM hrm_pay_run_emps x JOIN prob_employees p "
                         "ON p.id=x.employee_id WHERE x.run_id=? AND x.employee_id=?", (run_id, emp_id)).fetchone()
        if not x:
            abort(404)
        import json
        x = dict(x)
        x["issues"] = json.loads(x["issues_json"] or "[]")
        return _render("hrm/payroll/emp.html", run=run, emp=x, lines=runs.employee_lines(conn, run_id, emp_id),
                       tab="periods")
    finally:
        conn.close()


# ---- outputs of a LOCKED run ---------------------------------------------------------------
@bp.route("/payroll/runs/<int:run_id>/bank")
@login_required
@permission_required(*VIEW)
def run_bank(run_id):
    conn = get_db()
    try:
        run = _run_or_404(conn, run_id)
        if run["status"] not in outputs.LOCKED:
            _err("not_locked")
            return redirect(url_for("hrm_pay.run_view", run_id=run_id))
        pf = outputs.payment(conn, run)
        return _render("hrm/payroll/bank.html", run=run, pf=pf, mask=outputs.mask, returned=outputs.returns(conn, run_id),
                       can_release=current_user().get("role") in runs.HELD_ROLES and run["status"] in ("disbursed", "paid"),
                       sensitive=_can("hrm_sensitive_view"), tab="periods")
    finally:
        conn.close()


@bp.route("/payroll/runs/<int:run_id>/held/release", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def held_release(run_id):
    if not _can("hrm_pay_amounts_view"):
        abort(403)
    n, err = runs.release_held(run_id, current_user())
    _err(err) if err else _ok("hrm.pay.msg.held_released")
    return redirect(url_for("hrm_pay.run_bank", run_id=run_id))


@bp.route("/payroll/runs/<int:run_id>/returned", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def payment_returned(run_id):
    if not _can("hrm_pay_amounts_view"):
        abort(403)
    conn = get_db()
    try:
        emp = _emp_by_code(conn, request.form.get("employee_code"))
    finally:
        conn.close()
    err = runs.mark_returned(run_id, emp, request.form.get("reference"), current_user()) if emp else "not_found"
    _err(err) if err else _ok("hrm.pay.msg.returned")
    return redirect(url_for("hrm_pay.run_bank", run_id=run_id))


@bp.route("/payroll/runs/<int:run_id>/bank.xlsx")
@login_required
@permission_required(*VIEW)
def run_bank_xlsx(run_id):
    _export_gate()
    conn = get_db()
    try:
        run = _locked_run(conn, run_id)
        stamps = outputs.payment(conn, run)["batches"]
        # one file per payment: a second one never repeats who the first already paid
        batch = request.args.get("batch") or (run["disbursed_at"] if stamps else None)
        if batch and batch not in stamps:
            abort(404)
        pf = outputs.payment(conn, run, batch)
        if not pf["reconciled"]:
            _err("not_reconciled")
            return redirect(url_for("hrm_pay.run_bank", run_id=run_id))
        data = outputs.bank_xlsx(pf, _can("hrm_sensitive_view"))
    finally:
        conn.close()
    _audit("hrm_pay_export_bank", f"run {run_id} payment {batch or 'before disbursement'} total {pf['total']} cash {pf['cash_total']} "
                                  f"held {pf['blocked_total']} unmasked {int(_can('hrm_sensitive_view'))}")
    return _download(data, f"payroll_{run['period']}_bank{'_' + str(stamps.index(batch) + 1) if batch else ''}.xlsx",
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/payroll/runs/<int:run_id>/gl")
@login_required
@permission_required(*VIEW)
def run_gl(run_id):
    conn = get_db()
    try:
        run = _run_or_404(conn, run_id)
        if run["status"] not in outputs.LOCKED:
            _err("not_locked")
            return redirect(url_for("hrm_pay.run_view", run_id=run_id))
        entries, tb, payable, net = outputs.gl(conn, run)
        return _render("hrm/payroll/gl.html", run=run, tb=tb, payable=payable, net=net, tab="periods",
                       returned=outputs.returns(conn, run_id))
    finally:
        conn.close()


@bp.route("/payroll/runs/<int:run_id>/gl.csv")
@login_required
@permission_required(*VIEW)
def run_gl_csv(run_id):
    _export_gate()
    conn = get_db()
    try:
        run = _locked_run(conn, run_id)
        entries, tb, payable, net = outputs.gl(conn, run)
    finally:
        conn.close()
    if not tb["balanced"] or payable != net:
        _err("unbalanced")
        return redirect(url_for("hrm_pay.run_gl", run_id=run_id))
    _audit("hrm_pay_export_gl", f"run {run_id} debit {tb['total_debit']} credit {tb['total_credit']}")
    return _download("﻿" + outputs.gl_csv(entries), f"payroll_{run['period']}_gl.csv", "text/csv")


@bp.route("/payroll/runs/<int:run_id>/register.csv")
@login_required
@permission_required(*VIEW)
def run_register_csv(run_id):
    _export_gate()
    conn = get_db()
    try:
        run = _locked_run(conn, run_id)
        data = outputs.register_csv(conn, run)
    finally:
        conn.close()
    _audit("hrm_pay_export_register", f"run {run_id}")
    return _download("﻿" + data, f"payroll_{run['period']}_register.csv", "text/csv")


# ---- payslips --------------------------------------------------------------------------------
def _slip_filter(conn):
    """(' AND ...', args, the chosen values) of the month / department / section filters and the pay-group scope."""
    f = {key: (request.args.get(key) or "").strip() for key in ("period", "dept", "section")}
    sql, args = SC.sql(conn, current_user())       # lane J: pay-group scope
    for key, col in (("period", "s.period"), ("dept", "p.department"), ("section", "p.section")):
        if f[key]:
            sql += f" AND {col}=?"
            args = args + [f[key]]
    return sql, args, f


@bp.route("/payroll/payslips")
@login_required
@permission_required(*VIEW)
def payslips():
    q = (request.args.get("q") or "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    sql = ("SELECT s.id, s.run_id, s.employee_id, s.period, s.net, s.verify_ref, s.issued_by, s.issued_at, "
           "p.employee_code, p.employee_name FROM hrm_payslips s JOIN prob_employees p ON p.id=s.employee_id "
           "WHERE 1=1")
    args = []
    if q:
        sql += " AND (LOWER(p.employee_name) LIKE ? OR LOWER(p.employee_code) LIKE ?)"
        args += [f"%{q.lower()}%"] * 2
    conn = get_db()
    try:
        sc_sql, sc_args, f = _slip_filter(conn)
        sql, args = sql + sc_sql, args + sc_args
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY s.period DESC, p.employee_code LIMIT 101 OFFSET ?",
                                              args + [(page - 1) * 100]).fetchall()]
        pers = [r["period"] for r in conn.execute("SELECT DISTINCT period FROM hrm_payslips ORDER BY period DESC")]
        places = [dict(r) for r in conn.execute("SELECT DISTINCT p.department, p.section FROM prob_employees p WHERE "
                                                "COALESCE(p.is_deleted,0)=0 ORDER BY 1, 2").fetchall()]
        return _render("hrm/payroll/payslips.html", rows=rows[:100], more=len(rows) > 100, q=q, period=f["period"], f=f,
                       depts=sorted({r["department"] for r in places if r["department"]}),
                       sections=sorted({r["section"] for r in places if r["section"]}),
                       page=page, periods=pers, tab="payslips")
    finally:
        conn.close()


@bp.route("/payroll/payslips/print.pdf")
@login_required
@permission_required(*VIEW)
def payslips_print():
    """Every payslip of a month (or of one department / section) in one file, for the people without an account."""
    _export_gate()
    conn = get_db()
    try:
        sql, args, f = _slip_filter(conn)
        slips = [dict(r) for r in conn.execute(
            "SELECT s.* FROM hrm_payslips s JOIN prob_employees p ON p.id=s.employee_id WHERE 1=1" + sql +
            " ORDER BY p.department, p.section, p.employee_code", args).fetchall()] if f["period"] else []
        if not slips:
            _err("print_none" if f["period"] else "print_period")
            return redirect(url_for("hrm_pay.payslips", **{key: v for key, v in f.items() if v}))
        data = outputs.payslips_pdf(conn, slips, f"Payslips {f['period']}")
    finally:
        conn.close()
    _audit("hrm_pay_payslips_print", f"{len(slips)} payslips of {f['period']} department {f['dept'] or 'all'} "
                                     f"section {f['section'] or 'all'}")
    return _download(data, f"payslips_{f['period']}.pdf", "application/pdf")


def _slip_pdf(slip_id, own_emp=None):
    conn = get_db()
    try:
        s = conn.execute("SELECT * FROM hrm_payslips WHERE id=?", (slip_id,)).fetchone()
        if not s or (own_emp is not None and s["employee_id"] != own_emp):
            abort(404)                                  # never reveal another person's slip exists
        data = outputs.payslip_pdf(conn, dict(s), show_amounts=True)
    finally:
        conn.close()
    _audit("hrm_pay_payslip_pdf", f"payslip {slip_id}")
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="payslip_{s["period"]}.pdf"',
                             "Cache-Control": "no-store"})


@bp.route("/payroll/payslips/<int:slip_id>.pdf")
@login_required
@permission_required(*VIEW)
def payslip_pdf(slip_id):
    _export_gate()                       # HR downloading anyone's slip is an export
    return _slip_pdf(slip_id)


def _my_emp():
    conn = get_db()
    try:
        return wf._employee_of_user(conn, current_user()["id"])
    finally:
        conn.close()


@bp.route("/me/payslips")
@login_required
@permission_required("hrm_self")
def my_payslips():
    emp = _my_emp()
    conn = get_db()
    try:
        # the slip is frozen; whether the money really left is read live from the run
        rows = [dict(r) for r in conn.execute(
            "SELECT s.id, s.period, s.net, s.verify_ref, x.paid_at, x.pay_channel, (SELECT COUNT(*) FROM hrm_pay_returns t "
            "WHERE t.run_id=s.run_id AND t.employee_id=s.employee_id AND t.repaid_at IS NULL) AS came_back "
            "FROM hrm_payslips s LEFT JOIN hrm_pay_run_emps x ON x.run_id=s.run_id AND x.employee_id=s.employee_id "
            "WHERE s.employee_id=? ORDER BY s.period DESC", (emp or -1,)).fetchall()]
        for r in rows:
            r["held"] = not r["paid_at"] and r["pay_channel"] is not None and Decimal(r["net"]) > 0
    finally:
        conn.close()
    return render_template("hrm/payroll/my_payslips.html", rows=rows, linked=bool(emp), active="hrm_my_payslips",
                           money=lambda v: f"{Decimal(str(v)):,.2f}")


@bp.route("/me/payslips/<int:slip_id>.pdf")
@login_required
@permission_required("hrm_self")
def my_payslip_pdf(slip_id):
    emp = _my_emp()
    if not emp:
        abort(404)
    return _slip_pdf(slip_id, own_emp=emp)


@bp.route("/me/advances", methods=["GET", "POST"])
@login_required
@permission_required("hrm_self")
def my_advances():
    emp = _my_emp()
    if request.method == "POST":
        if not emp:
            abort(403)
        aid, err = adv.request(current_user(), emp, request.form.get("kind", "advance"), request.form.get("principal"),
                               request.form.get("installments"), request.form.get("reason"))
        _err(err) if err else _ok("hrm.pay.msg.requested")
        return redirect(url_for("hrm_pay.my_advances"))
    conn = get_db()
    try:
        rows = adv.listing(conn, emp_id=emp) if emp else []
        pol = adv.policy(conn)
    finally:
        conn.close()
    return render_template("hrm/payroll/my_advances.html", rows=rows, linked=bool(emp), kinds=ADV_KINDS, pol=pol,
                           active="hrm_my_payslips", money=lambda v: "—" if v in (None, "") else
                           f"{Decimal(str(v)):,.2f}")


# ---- inputs ------------------------------------------------------------------------------------
@bp.route("/payroll/inputs")
@login_required
@permission_required(*VIEW)
def inputs():
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_batches ORDER BY id DESC LIMIT 200").fetchall()]
        if SC.limited(conn, current_user()):      # lane J: a scoped user sees only batches of their groups
            rows = [r for r in rows if _j_all_allowed(conn, current_user(), "SELECT employee_id FROM hrm_pay_inputs "
                                                      "WHERE batch_id=?", r["id"])]
        per = [r["period"] for r in conn.execute("SELECT period FROM hrm_pay_periods WHERE status='open' "
                                                 "ORDER BY period DESC").fetchall()]
        return _render("hrm/payroll/inputs.html", rows=rows, open_periods=per, sources=INPUT_SOURCES, tab="inputs")
    finally:
        conn.close()


@bp.route("/payroll/inputs/template.csv")
@login_required
@permission_required(*VIEW)
def inputs_template():
    return _download(pin.template_csv(), "payroll_inputs_template.csv", "text/csv")


@bp.route("/payroll/inputs/upload", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage")
def inputs_upload():
    f = request.files.get("file")
    try:
        rows = pin.read_upload(f.filename if f else "", f.read() if f else b"")
    except ValueError as e:
        _err(str(e))
        return redirect(url_for("hrm_pay.inputs"))
    conn = get_db()
    try:
        # lane J: a scoped maker stages rows for their own employees only (the whole file is refused)
        mine, args = SC.sql(conn, current_user())
        if mine:
            ok = {r["employee_code"] for r in conn.execute("SELECT p.employee_code FROM prob_employees p WHERE "
                                                           "COALESCE(p.is_deleted,0)=0" + mine, args).fetchall()}
            for r in rows:
                code = next((v for h, v in r.items() if str(h or "").strip().lower() == "employee_code"), None)
                if str(code or "").strip() not in ok:
                    _err("scope_rows")
                    return redirect(url_for("hrm_pay.inputs"))
        bid, err = pin.stage(conn, request.form.get("period", ""), request.form.get("source", ""),
                             f.filename, rows, request.form.get("declared_total"), current_user())
        if err:
            conn.rollback()
            _err(err)
            return redirect(url_for("hrm_pay.inputs"))
        conn.commit()
    finally:
        conn.close()
    _audit("hrm_pay_batch_stage", f"batch {bid}")
    _ok("hrm.pay.msg.staged")
    return redirect(url_for("hrm_pay.input_batch", batch_id=bid))


@bp.route("/payroll/inputs/<int:batch_id>")
@login_required
@permission_required(*VIEW)
def input_batch(batch_id):
    import json
    conn = get_db()
    try:
        b = conn.execute("SELECT * FROM hrm_pay_batches WHERE id=?", (batch_id,)).fetchone()
        if not b:
            abort(404)
        b = dict(b)
        b["control"] = json.loads(b["control_totals_json"] or "{}")
        rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_inputs WHERE batch_id=? ORDER BY row_no, id "
                                              "LIMIT 2000", (batch_id,)).fetchall()]
        return _render("hrm/payroll/batch.html", b=b, rows=rows, tab="inputs")
    finally:
        conn.close()


@bp.route("/payroll/inputs/<int:batch_id>/decide", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
@permission_required("hrm_pay_amounts_view")          # both: nobody approves an amount they cannot see
def input_decide(batch_id):
    conn = get_db()
    try:
        err = pin.decide(conn, batch_id, request.form.get("decision"), request.form.get("reason"), current_user())
        if err:
            conn.rollback()
            _err(err)
        else:
            conn.commit()
            _audit("hrm_pay_batch_" + request.form.get("decision", ""), f"batch {batch_id}")
            _ok()
    finally:
        conn.close()
    return redirect(url_for("hrm_pay.input_batch", batch_id=batch_id))


# ---- adjustments, penalties ----------------------------------------------------------------------
@bp.route("/payroll/adjustments", methods=["GET", "POST"])
@login_required
@permission_required(*VIEW)
def adjustments():
    conn = get_db()
    try:
        if request.method == "POST":
            if not _can("hrm_payroll_manage"):
                abort(403)
            f = request.form
            emp = _emp_by_code(conn, f.get("employee_code"))
            aid, err = (None, "not_found") if not emp else ledgers.add_adjustment(
                conn, emp, f.get("target_period", ""), (f.get("origin_period") or "").strip() or None,
                f.get("category"), f.get("label"), f.get("amount"), f.get("reason"), f.get("evidence"),
                current_user())
            if err:
                conn.rollback()
                _err(err)
            else:
                conn.commit()
                _audit("hrm_pay_adjustment_add", f"adjustment {aid}")
                _ok()
            return redirect(url_for("hrm_pay.adjustments"))
        per = [r["period"] for r in conn.execute("SELECT period FROM hrm_pay_periods ORDER BY period DESC").fetchall()]
        return _render("hrm/payroll/adjustments.html",
                       rows=SC.filter_rows(conn, current_user(), ledgers.adjustments(conn)), periods=per,   # lane J
                       cats=ADJ_CATEGORIES, tab="adjustments")
    finally:
        conn.close()


_WAS_NOW = {"approve": "pending -> approved", "reject": "pending -> rejected", "void": "approved -> void"}


@bp.route("/payroll/adjustments/<int:adj_id>/move", methods=["POST"])
@bp.route("/payroll/penalties/<int:pen_id>/move", methods=["POST"])
@bp.route("/payroll/inputs/<int:batch_id>/move", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage", "hrm_payroll_approve")
def waiting_move(adj_id=None, pen_id=None, batch_id=None):
    """An undecided item stops the month's run: decide it, or let it wait in the next month."""
    if not pen_id and not _can("hrm_pay_amounts_view"):         # it undoes an approval; penalties are days, not money
        abort(403)
    kind, iid, back = (("adjustment", adj_id, "adjustments") if adj_id else ("penalty", pen_id, "penalties") if pen_id
                       else ("batch", batch_id, "inputs"))
    conn = get_db()
    try:
        old, new = ledgers.move(conn, kind, iid, current_user())
        if old is None:
            conn.rollback()
            _err(new)
        else:
            conn.commit()
            _audit("hrm_pay_item_move", f"{kind} {iid} {old} -> {new}")
            _ok()
    finally:
        conn.close()
    run = request.form.get("run", type=int)
    return redirect(url_for("hrm_pay.run_view", run_id=run) if run else url_for("hrm_pay." + back))


@bp.route("/payroll/adjustments/<int:adj_id>/decide", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
@permission_required("hrm_pay_amounts_view")
def adjustment_decide(adj_id):
    conn = get_db()
    try:
        err = ledgers.decide_adjustment(conn, adj_id, request.form.get("decision"), request.form.get("reason"),
                                        current_user())
        if err:
            conn.rollback()
            _err(err)
        else:
            conn.commit()
            _audit("hrm_pay_adjustment_" + request.form.get("decision", ""), f"adjustment {adj_id} {_WAS_NOW[request.form['decision']]}")
            _ok()
    finally:
        conn.close()
    return redirect(url_for("hrm_pay.adjustments"))


@bp.route("/payroll/penalties", methods=["GET", "POST"])
@login_required
@permission_required(*VIEW)
def penalties():
    conn = get_db()
    try:
        if request.method == "POST":
            if not _can("hrm_payroll_manage"):
                abort(403)
            emp = _emp_by_code(conn, request.form.get("employee_code"))
            pid, err = (None, "not_found") if not emp else ledgers.add_penalty(
                conn, emp, request.form.get("period", ""), request.form.get("days"), request.form.get("reason"),
                current_user(), request.form.get("doc_ref"))
            if err:
                conn.rollback()
                _err(err)
            else:
                conn.commit()
                _audit("hrm_pay_penalty_add", f"penalty {pid}")
                _ok()
            return redirect(url_for("hrm_pay.penalties"))
        per = [r["period"] for r in conn.execute("SELECT period FROM hrm_pay_periods WHERE status='open' "
                                                 "ORDER BY period DESC").fetchall()]
        return _render("hrm/payroll/penalties.html",          # lane J: pay-group scope
                       rows=SC.filter_rows(conn, current_user(), ledgers.penalties(conn, request.args.get("period"))),
                       open_periods=per, tab="penalties")
    finally:
        conn.close()


@bp.route("/payroll/penalties.csv")
@login_required
@permission_required(*VIEW)
def penalties_csv():
    """The penalty register of a month or a range of months (days and reasons, no money)."""
    if not _can("hrm_data_export"):
        abort(403)
    a, b = (request.args.get("from") or "").strip(), (request.args.get("to") or "").strip()
    if any(p and not runs.valid_period(p) for p in (a, b)):
        _err("bad_period")
        return redirect(url_for("hrm_pay.penalties"))
    conn = get_db()
    try:
        rows = SC.filter_rows(conn, current_user(), ledgers.penalties(conn, a or "2000-01", b or "2100-12", limit=None))
    finally:
        conn.close()
    out = io.StringIO()
    w = csv.writer(out)
    cols = ("employee_code", "employee_name", "period", "kind", "days", "status", "doc_ref", "reason", "maker", "checker",
            "decision_reason", "created_at", "decided_at")
    w.writerow(cols)
    w.writerows([[_cell("" if r.get(c) is None else r[c]) for c in cols] for r in rows])
    _audit("hrm_pay_export_penalties", f"{len(rows)} entries {a or 'start'} to {b or 'now'}")
    return _download("\ufeff" + out.getvalue(), f"penalties_{a or 'all'}_{b or 'all'}.csv", "text/csv")


@bp.route("/payroll/penalties/<int:pen_id>/decide", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def penalty_decide(pen_id):
    conn = get_db()
    try:
        err = ledgers.decide_penalty(conn, pen_id, request.form.get("decision"), current_user(),
                                     request.form.get("reason"))
        if err:
            conn.rollback()
            _err(err)
        else:
            conn.commit()
            _audit("hrm_pay_penalty_" + request.form.get("decision", ""), f"penalty {pen_id} {_WAS_NOW[request.form['decision']]}")
            _ok()
    finally:
        conn.close()
    return redirect(url_for("hrm_pay.penalties"))


# ---- advances --------------------------------------------------------------------------------------
@bp.route("/payroll/advances", methods=["GET", "POST"])
@login_required
@permission_required(*VIEW)
def advances():
    if request.method == "POST":
        if not _can("hrm_payroll_manage"):
            abort(403)
        conn = get_db()
        try:
            emp = _emp_by_code(conn, request.form.get("employee_code"))
        finally:
            conn.close()
        aid, err = (None, "not_found") if not emp else adv.request(
            current_user(), emp, request.form.get("kind"), request.form.get("principal"),
            request.form.get("installments"), request.form.get("reason"),
            (request.form.get("first_period") or "").strip() or None)
        _err(err) if err else _ok("hrm.pay.msg.requested")
        return redirect(url_for("hrm_pay.advance_view", adv_id=aid) if aid else url_for("hrm_pay.advances"))
    conn = get_db()
    try:
        return _render("hrm/payroll/advances.html",           # lane J: pay-group scope
                       rows=SC.filter_rows(conn, current_user(), adv.listing(conn, status=request.args.get("status") or None)),
                       kinds=ADV_KINDS, pol=adv.policy(conn), status=request.args.get("status") or "",
                       tab="advances")
    finally:
        conn.close()


@bp.route("/payroll/advances/<int:adv_id>")
@login_required
@permission_required(*VIEW)
def advance_view(adv_id):
    conn = get_db()
    try:
        a = adv.detail(conn, adv_id)
        if not a:
            abort(404)
        log = wf.history(a["wf_instance_id"]) if a["wf_instance_id"] else []
        return _render("hrm/payroll/advance.html", a=a, log=log, tab="advances")
    finally:
        conn.close()


# ---- statutory, rules ---------------------------------------------------------------------------------
@bp.route("/payroll/statutory")
@login_required
@permission_required(*VIEW)
def statutory():
    conn = get_db()
    try:
        locked = [dict(r) for r in conn.execute("SELECT id, period, version, status FROM hrm_pay_runs WHERE status IN "
                                                "('locked','disbursed','paid') ORDER BY period DESC").fetchall()]
        sel = request.args.get("run", type=int) or (locked[0]["id"] if locked else None)
        run = next((r for r in locked if r["id"] == sel), None)
        cat = outputs.catalog(run["period"]) if run else []
        return _render("hrm/payroll/statutory.html", locked=locked, run=run, catalog=cat,
                       this_month=runs.now_cairo().isoformat()[:7], years=sorted({r["period"][:4] for r in locked}, reverse=True),
                       codes=outputs.STATUTORY, tab="statutory")
    finally:
        conn.close()


@bp.route("/payroll/statutory/<int:run_id>/<code>.csv")
@login_required
@permission_required(*VIEW)
def statutory_csv(run_id, code):
    _export_gate()
    if code not in outputs.STATUTORY:
        abort(404)
    conn = get_db()
    try:
        run = _locked_run(conn, run_id)
        data, meta = outputs.statutory(conn, run, code, _can("hrm_sensitive_view"))
    finally:
        conn.close()
    _audit("hrm_pay_export_statutory", f"run {run_id} {code} needs_official_template")
    return _download("﻿" + data, f"{code}_{run['period']}.csv", "text/csv")


@bp.route("/payroll/statutory/form.csv")
@login_required
@permission_required(*VIEW)
def statutory_form():
    """Data for social-insurance Forms 1 / 2 / 6 of a month, tax Form 4 and one employee's tax certificate of a year."""
    _export_gate()
    form, code = request.args.get("form") or "", (request.args.get("employee_code") or "").strip()
    month, year = (request.args.get("month") or "").strip(), (request.args.get("year") or "").strip()
    if form not in forms.MONTH_FORMS + forms.YEAR_FORMS:
        abort(404)
    when = month if form in forms.MONTH_FORMS else year
    if not runs.valid_period(when if form in forms.MONTH_FORMS else when + "-01"):
        _err("bad_period")
        return redirect(url_for("hrm_pay.statutory"))
    sensitive = _can("hrm_sensitive_view")
    conn = get_db()
    try:
        if form in forms.MONTH_FORMS:
            data, n = forms.month_form(conn, form, when, sensitive)
        else:
            emp = None
            if form == "TAX_CERTIFICATE":
                emp = conn.execute("SELECT id, employee_code, employee_name, national_id_enc FROM prob_employees WHERE "
                                   "employee_code=? AND COALESCE(is_deleted,0)=0", (code,)).fetchone()
                if not emp:
                    _err("not_found")
                    return redirect(url_for("hrm_pay.statutory"))
                emp = dict(emp)
            data, n = forms.year_form(conn, form, when, sensitive, emp)
    finally:
        conn.close()
    if data is None:
        _err(n)
        return redirect(url_for("hrm_pay.statutory"))
    who = f" employee {code}" if form == "TAX_CERTIFICATE" else ""
    _audit("hrm_pay_export_form", f"{form} {when}{who}: {n} rows unmasked {int(sensitive)}")
    return _download("\ufeff" + data, f"{form}_{when}.csv", "text/csv")


@bp.route("/payroll/rules")
@login_required
@permission_required(*VIEW)
def rules():
    conn = get_db()
    try:
        hist = R.history(conn)
        cur = R.in_force(conn, runs.now_cairo())
    finally:
        conn.close()
    groups = {}
    for r in hist:
        groups.setdefault(r["rule_key"], []).append(r)
    # seeded notes / decision references are shown through i18n keys (hrm.pay.rul.note.<KEY>, .dref.<code>);
    # a note someone typed on a new version is shown as typed
    from app.hrm.payroll.constants import RULE_SEED
    seed_note = {s[0]: s[5] for s in RULE_SEED}
    dref = {s[4]: c for s in RULE_SEED for c, w in (("fin", "Finance/Legal"), ("alw", "HR to confirm"), ("open", "open "), ("loan", "OP-011"),
                                                     ("in17", "IN-17")) if str(s[4]).startswith(w)}
    return _render("hrm/payroll/rules.html", groups=groups, cur=cur, seed_note=seed_note, dref=dref, tab="rules")


@bp.route("/payroll/rules/new", methods=["POST"])
@login_required
@permission_required("hrm_payroll_manage", "hrm_payroll_approve")
def rule_new():
    conn = get_db()
    try:
        rid, err = R.new_version(conn, request.form.get("rule_key", ""), request.form.get("value"),
                                 request.form.get("effective_from", ""), request.form.get("note"), current_user())
        if err:
            conn.rollback()
            _err(err)
        else:
            conn.commit()
            _audit("hrm_pay_rule_version", f"rule {request.form.get('rule_key')} id {rid} (blocked)")
            _ok()
    finally:
        conn.close()
    return redirect(url_for("hrm_pay.rules"))


@bp.route("/payroll/rules/<int:rule_id>/decide", methods=["POST"])
@login_required
@permission_required("hrm_payroll_approve")
def rule_decide(rule_id):
    conn = get_db()
    try:
        err = R.decide(conn, rule_id, request.form.get("status"), request.form.get("decision_ref"), current_user())
        if err:
            conn.rollback()
            _err(err)
        else:
            conn.commit()
            _audit("hrm_pay_rule_" + (request.form.get("status") or ""), f"rule id {rule_id} "
                   f"ref {request.form.get('decision_ref') or ''}")
            _ok()
    finally:
        conn.close()
    return redirect(url_for("hrm_pay.rules"))


# =============================================================================================
# HR lane J — pay-group scoping: a payroll user with scope rows sees only those pay groups
# =============================================================================================
from app.hrm.payroll import scope_j as SC          # noqa: E402

_J_WHOLE_RUN = {"hrm_pay.run_bank", "hrm_pay.run_bank_xlsx", "hrm_pay.run_gl", "hrm_pay.run_gl_csv",
                "hrm_pay.run_register_csv", "hrm_pay.statutory", "hrm_pay.statutory_csv",
                "hrm_pay.statutory_form"}
_J_RECORDS = {"slip_id": "hrm_payslips", "adv_id": "hrm_advances", "adj_id": "hrm_pay_adjustments",
              "pen_id": "hrm_penalty_ledger"}


_J_RUN_ACTIONS = {"hrm_pay.run_recalc", "hrm_pay.run_act", "hrm_pay.run_lock", "hrm_pay.run_budget",
                  "hrm_pay.run_cancel", "hrm_pay.held_release", "hrm_pay.payment_returned"}


def _j_all_allowed(conn, u, sql, key):
    return SC.allowed_all(conn, u, sql, (key,))


@bp.before_request
def _j_pay_scope():
    """Scoped users: whole-run outputs refused, one employee's record outside the scope is a 404,
    and a POST naming an employee outside it is refused. /hr/me/* is never scoped."""
    ep = request.endpoint or ""
    if not ep.startswith("hrm_pay.") or ep.startswith("hrm_pay.my_") or ep == "hrm_pay.pay_scopes":
        return None
    u = current_user()
    if not u or not user_has_permission(u, VIEW):       # no payroll right at all: the page's own check answers
        return None
    conn = get_db()
    try:
        if not SC.limited(conn, u):
            return None
        if ep in _J_WHOLE_RUN or ep in ("hrm_pay.payroll_run_new", "hrm_pay.period_cutoff"):
            _err("scope_run")                           # shown on the page they go back to
            abort(403)
        va = request.view_args or {}
        # a run- or batch-wide action only when every employee in it is inside the user's groups
        if ep in _J_RUN_ACTIONS and not _j_all_allowed(conn, u, "SELECT employee_id FROM hrm_pay_run_emps "
                                                       "WHERE run_id=?", va.get("run_id")):
            _err("scope_run")
            abort(403)
        if "batch_id" in va and not _j_all_allowed(conn, u, "SELECT employee_id FROM hrm_pay_inputs "
                                                               "WHERE batch_id=?", va.get("batch_id")):
            abort(403)
        emp = va.get("emp_id")
        for key, table in _J_RECORDS.items():
            if key in va:
                r = conn.execute(f"SELECT employee_id FROM {table} WHERE id=?", (va[key],)).fetchone()
                if not r:
                    return None                         # the view answers 404 itself
                emp = r["employee_id"]
        if emp is not None and not SC.allowed(conn, u, emp):
            abort(404)
        if request.method == "POST" and request.form.get("employee_code"):
            e = _emp_by_code(conn, request.form.get("employee_code"))
            if e and not SC.allowed(conn, u, e):
                abort(403)
    finally:
        conn.close()
    return None


@bp.route("/payroll/scopes", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def pay_scopes():
    u = current_user()
    conn = get_db()
    try:
        if request.method == "POST":
            f = request.form
            err = (SC.remove(conn, u, f.get("remove", type=int)) if f.get("remove")
                   else SC.add(conn, u, f.get("user_id", type=int), f.get("pay_group")))
            if err:
                conn.rollback()
                _err(err)
            else:
                conn.commit()
                _audit("hrm_pay_scope_" + ("remove" if f.get("remove") else "add"),
                       f"user {f.get('user_id') or ''} group {f.get('pay_group') or ''} scope {f.get('remove') or ''}")
                _ok()
            return redirect(url_for("hrm_pay.pay_scopes"))
        staff = [dict(r) for r in conn.execute("SELECT id, username, full_name, role FROM users WHERE is_active=1 "
                                               "ORDER BY username").fetchall()
                 if user_has_permission(dict(r), VIEW)]
        return _render("hrm/payroll/scopes.html", rows=SC.listing(conn), staff=staff, groups=SC.all_groups(conn),
                       tab="scopes")
    finally:
        conn.close()
# ---- end lane J ----

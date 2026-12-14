"""Garments IO plan lane — routes under /gio/plan/ (endpoints gio.plan_*)."""
from datetime import timedelta

from flask import jsonify, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.constants import MAX_QTY
from app.gio.plan import services as svc
from app.routes.gio import bp, flash_res, safe_back
from app.security import user_has_permission


def _line_arg(conn, raw):
    lid = core.as_id(raw)
    return lid if lid and core.line(conn, lid) else None


def _period_qs(p, d1, d2, line_id):
    qs = {"p": p}
    if p == "custom":
        qs.update({"from": str(d1), "to": str(d2)})
    if line_id:
        qs["line"] = line_id
    return qs


# ---------------------------------------------------------------- leadership
@bp.route("/plan/leadership")
@login_required
@permission_required("gio_view")
def plan_leadership():
    user = current_user()
    d1, d2, p = svc.period_from(request.args, "7")
    conn = get_db()
    try:
        lid = _line_arg(conn, request.args.get("line"))
        data = svc.compute(conn, d1, d2, lid)
        lines = core.lines(conn)
        target = core.setting(conn, "target_efficiency_pct")
        dhu_alert = core.setting(conn, "dhu_line_alert")
    finally:
        conn.close()
    show_cost = svc.can_see_cost(user)
    if not show_cost:
        data = svc.strip_costs(data)
    return render_template("gio/plan/leadership.html", active="gio", d=data, p=p, lines=lines, line_id=lid,
                           show_cost=show_cost, target=target, dhu_alert=dhu_alert,
                           qs=_period_qs(p, d1, d2, lid), can_setup=user_has_permission(user, "gio_manage"))


@bp.route("/plan/api/kpis.json")
@login_required
@permission_required("gio_view")
def plan_api_kpis():
    raw = core.clean(request.args.get("p"), 10)
    d1, d2, p = svc.period_from(request.args, "today")
    if raw and raw != p:
        return jsonify({"ok": False, "error_key": "gio.plan.err.period"}), 400
    conn = get_db()
    try:
        if request.args.get("line") and not _line_arg(conn, request.args.get("line")):
            return jsonify({"ok": False, "error_key": "gio.err.no_line"}), 400
        data = svc.compute(conn, d1, d2, _line_arg(conn, request.args.get("line")))
    finally:
        conn.close()
    if not svc.can_see_cost(current_user()):
        data = svc.strip_costs(data)
    return jsonify({"ok": True, "total": data["total"], "lines": data["lines"], "series": data["series"],
                    "d1": data["d1"], "d2": data["d2"]})


# ---------------------------------------------------------------- impact
@bp.route("/plan/impact")
@login_required
@permission_required("gio_view")
def plan_impact():
    user = current_user()
    d1, d2, p = svc.period_from(request.args, "30")
    conn = get_db()
    try:
        bls = svc.baselines(conn)
        bid = core.as_id(request.args.get("b"))
        b = next((x for x in bls if x["id"] == bid), None) or (bls[0] if bls else None)
        res = svc.impact(conn, b, d1, d2) if b else None
        lines = core.lines(conn)
    finally:
        conn.close()
    show_cost = svc.can_see_cost(user)
    if res and not show_cost:
        res["rows"] = [r for r in res["rows"] if r["kpi"] not in ("wasted_cost_per_day", "cpm")]
        res["current"] = svc.strip_costs(res["current"])
    names = {ln["id"]: ln["name"] for ln in lines}
    t = svc.today()
    return render_template("gio/plan/impact.html", active="gio", baselines=bls, b=b, res=res, p=p,
                           d1=str(d1), d2=str(d2), lines=lines, names=names, show_cost=show_cost,
                           can_manage=user_has_permission(user, "gio_manage"),
                           def_from=str(t - timedelta(days=60)), def_to=str(t - timedelta(days=31)),
                           max_to=str(t - timedelta(days=1)))


@bp.route("/plan/baselines", methods=["POST"])
@login_required
@permission_required("gio_manage")
def plan_baseline_create():
    user = current_user()
    f = request.form
    conn = get_db()
    try:
        lid = core.as_id(f.get("line_id")) if f.get("line_id") else None
        if f.get("line_id") and not lid:
            flash_res((False, "gio.err.no_line"))
            return redirect(url_for("gio.plan_impact"))
        ok, res = svc.create_baseline(conn, f.get("name"), svc.parse_date(f.get("from")),
                                      svc.parse_date(f.get("to")), lid, user["username"], f.get("notes"))
    finally:
        conn.close()
    flash_res((ok, res), "gio.plan.msg.baseline_saved")
    return redirect(url_for("gio.plan_impact", b=res) if ok else url_for("gio.plan_impact"))


@bp.route("/plan/baselines/<int:bid>/void", methods=["POST"])
@login_required
@permission_required("gio_manage")
def plan_baseline_void(bid):
    conn = get_db()
    try:
        flash_res(svc.void_baseline(conn, bid, current_user()["username"]))
    finally:
        conn.close()
    return redirect(url_for("gio.plan_impact"))


# ---------------------------------------------------------------- schedule
@bp.route("/plan/schedule")
@login_required
@permission_required("gio_plan")
def plan_schedule():
    days = core.as_int(request.args.get("days"), 7, 60, 21)
    conn = get_db()
    try:
        orders = svc.schedulable(conn)
        oid = core.as_id(request.args.get("order_id")) or (orders[0]["id"] if orders else None)
        prop = None
        if oid:
            prop = svc.propose_schedule(conn, oid, core.as_float(request.args.get("qty"), 1, MAX_QTY),
                                        svc.parse_date(request.args.get("start")))
        board = svc.gantt(conn, days)
    finally:
        conn.close()
    return render_template("gio/plan/schedule.html", active="gio", orders=orders, prop=prop, oid=oid,
                           board=board, days=days, today=str(svc.today()))


@bp.route("/plan/schedule/confirm", methods=["POST"])
@login_required
@permission_required("gio_plan")
def plan_schedule_confirm():
    f = request.form
    oid, plid = core.as_id(f.get("order_id")), core.as_id(f.get("pline_id"))
    qty = core.as_float(f.get("qty"), 0.01, MAX_QTY)
    start = svc.parse_date(f.get("start_date"))
    t = svc.today()
    if not oid or not plid or qty is None or not start or not (t - timedelta(days=7) <= start <= t + timedelta(days=365)):
        flash_res((False, "gio.err.bad_value"))
        return redirect(url_for("gio.plan_schedule", order_id=oid) if oid else url_for("gio.plan_schedule"))
    conn = get_db()
    try:
        ok, msg = svc.confirm_schedule(conn, oid, plid, qty, start, current_user()["username"])
    finally:
        conn.close()
    flash_res((ok, msg))
    return redirect(url_for("gio.plan_schedule") if ok else url_for("gio.plan_schedule", order_id=oid))


# ---------------------------------------------------------------- proposals
@bp.route("/plan/proposals")
@login_required
@permission_required("gio_plan")
def plan_proposals():
    from app.planning import services as pl
    conn = get_db()
    try:
        open_ = svc.proposals(conn, "open")
        done = svc.proposals(conn, "done", 30)
        names = {ln["id"]: ln["name"] for ln in core.lines(conn, active_only=False)}
    finally:
        conn.close()
    plines = [ln for ln in pl.list_lines(active_only=True) if ln["capacity"] > 0]
    return render_template("gio/plan/proposals.html", active="gio", open_=open_, done=done, plines=plines,
                           names=names)


@bp.route("/plan/proposals/scan", methods=["POST"])
@login_required
@permission_required("gio_plan")
def plan_proposals_scan():
    conn = get_db()
    try:
        svc.detect(conn, current_user()["username"])
    finally:
        conn.close()
    flash_res((True, "gio.plan.msg.scan_done"))
    return redirect(url_for("gio.plan_proposals"))


@bp.route("/plan/proposals/<int:pid>/apply", methods=["POST"])
@login_required
@permission_required("gio_plan")
def plan_proposal_apply(pid):
    f = request.form
    decision = core.clean(f.get("decision"), 20)
    if decision not in svc.DECISIONS:
        flash_res((False, "gio.err.bad_value"))
        return redirect(url_for("gio.plan_proposals"))
    conn = get_db()
    try:
        res = svc.apply_proposal(conn, pid, decision, current_user()["username"],
                                 core.as_float(f.get("move_qty"), 1, MAX_QTY), core.as_id(f.get("target_pline")),
                                 f.get("note"))
    finally:
        conn.close()
    flash_res(res)
    return redirect(url_for("gio.plan_proposals"))


@bp.route("/plan/proposals/<int:pid>/dismiss", methods=["POST"])
@login_required
@permission_required("gio_plan")
def plan_proposal_dismiss(pid):
    conn = get_db()
    try:
        res = svc.dismiss_proposal(conn, pid, request.form.get("note"), current_user()["username"])
    finally:
        conn.close()
    flash_res(res)
    return redirect(url_for("gio.plan_proposals"))


# ---------------------------------------------------------------- scorecard
def _scorecard_args(conn):
    d1, d2, p = svc.period_from(request.args, "30")
    return d1, d2, p, _line_arg(conn, request.args.get("line"))


@bp.route("/plan/scorecard")
@login_required
@permission_required("gio_plan")
def plan_scorecard():
    user = current_user()
    conn = get_db()
    try:
        d1, d2, p, lid = _scorecard_args(conn)
        sc = svc.scorecard(conn, d1, d2, lid)
        lines = core.lines(conn)
    finally:
        conn.close()
    show_cost = svc.can_see_cost(user)
    if not show_cost:
        sc = svc.strip_costs(sc)
    names = {ln["id"]: ln["name"] for ln in lines}
    return render_template("gio/plan/scorecard.html", active="gio", sc=sc, p=p, lines=lines, names=names,
                           line_id=lid, qs=_period_qs(p, d1, d2, lid), show_cost=show_cost,
                           can_manage=user_has_permission(user, "gio_manage"))


@bp.route("/plan/scorecard.csv")
@login_required
@permission_required("gio_plan")
def plan_scorecard_csv():
    from app.services.export import csv_file
    conn = get_db()
    try:
        d1, d2, p, lid = _scorecard_args(conn)
        sc = svc.scorecard(conn, d1, d2, lid)
    finally:
        conn.close()
    head, rows = svc.scorecard_csv_rows(sc, svc.can_see_cost(current_user()))
    return csv_file(head, rows, "operator-scorecard-%s-%s.csv" % (d1, d2))


@bp.route("/plan/scorecard/weights", methods=["POST"])
@login_required
@permission_required("gio_manage")
def plan_scorecard_weights():
    conn = get_db()
    try:
        flash_res(svc.save_weights(conn, request.form, current_user()["username"]))
    finally:
        conn.close()
    return redirect(safe_back(url_for("gio.plan_scorecard")))

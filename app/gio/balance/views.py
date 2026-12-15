"""Garments IO — line engineering routes (/gio/balance/...). Endpoints: gio.balance_*."""
from flask import abort, jsonify, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.balance import services as svc
from app.routes.gio import bp, flash_res, safe_back

MODES = ("planned", "actual")


def _render(tpl, **kw):
    return render_template("gio/balance/" + tpl, active="gio", **kw)


def _lines_page(target):
    """Pick a line. A supervisor with exactly one line goes straight to it."""
    user = current_user()
    conn = get_db()
    try:
        rows = svc.lines_overview(conn, user.get("username"))
    finally:
        conn.close()
    mine = [r for r in rows if r["mine"]]
    if len(mine) == 1 and not request.args.get("all"):
        ep = "gio.balance_allocate" if target == "allocate" else "gio.balance_line"
        return redirect(url_for(ep, line_id=mine[0]["id"]))
    return _render("index.html", rows=rows, target=target, work_date=core.work_date())


@bp.route("/balance/")
@login_required
@permission_required("gio_view")
def balance_index():
    return _lines_page("line")


@bp.route("/balance/allocate")
@login_required
@permission_required("gio_plan")
def balance_allocate_home():
    return _lines_page("allocate")


@bp.route("/balance/line/<int:line_id>")
@login_required
@permission_required("gio_view")
def balance_line(line_id):
    mode = request.args.get("mode", "planned")
    mode = mode if mode in MODES else "planned"
    conn = get_db()
    try:
        v = svc.line_view(conn, line_id, request.args.get("order"), mode)
        if not v:
            abort(404)
        chart = svc.chart_data(v)
    finally:
        conn.close()
    return _render("line.html", v=v, chart=chart, tab="yamazumi")


@bp.route("/balance/line/<int:line_id>/allocate")
@login_required
@permission_required("gio_plan")
def balance_allocate(line_id):
    conn = get_db()
    try:
        a = svc.allocation(conn, line_id, request.args.get("order"))
        if not a:
            abort(404)
        a["proposal"].pop("cap", None)
    finally:
        conn.close()
    return _render("allocate.html", a=a, v={"line": a["line"]}, tab="allocate")


@bp.route("/balance/line/<int:line_id>/allocate/apply", methods=["POST"])
@login_required
@permission_required("gio_plan")
def balance_allocate_apply(line_id):
    conn = get_db()
    try:
        res = svc.apply_allocation(conn, line_id, current_user(), request.form.get("order"))
        if res[0]:
            conn.commit()
        flash_res(res)
    finally:
        conn.close()
    return redirect(url_for("gio.balance_allocate", line_id=line_id) if res[0]
                    else safe_back(url_for("gio.balance_allocate", line_id=line_id)))


@bp.route("/balance/line/<int:line_id>/machines")
@login_required
@permission_required("gio_view")
def balance_machines(line_id):
    conn = get_db()
    try:
        m = svc.machines(conn, line_id)
        if not m:
            abort(404)
    finally:
        conn.close()
    return _render("machines.html", m=m, v={"line": m["line"]}, tab="machines")


@bp.route("/balance/line/<int:line_id>/targets")
@login_required
@permission_required("gio_view")
def balance_targets(line_id):
    conn = get_db()
    try:
        t = svc.targets(conn, line_id)
        if not t:
            abort(404)
    finally:
        conn.close()
    return _render("targets.html", t=t, v={"line": t["line"]}, tab="targets")


@bp.route("/balance/line/<int:line_id>/targets/push", methods=["POST"])
@login_required
@permission_required("gio_plan")
def balance_targets_push(line_id):
    conn = get_db()
    try:
        res = svc.push_targets(conn, line_id, current_user())
        if res[0]:
            conn.commit()
        flash_res(res)
    finally:
        conn.close()
    return redirect(url_for("gio.balance_targets", line_id=line_id))


@bp.route("/balance/live")
@login_required
@permission_required("gio_view")
def balance_live():
    conn = get_db()
    try:
        d = svc.live(conn)
    finally:
        conn.close()
    return _render("live.html", d=d)


@bp.route("/balance/live.json")
@login_required
@permission_required("gio_view")
def balance_live_json():
    conn = get_db()
    try:
        return jsonify({"ok": True, **svc.live(conn)})
    except Exception:
        conn.rollback()
        return jsonify({"ok": False, "error_key": "gio.balance.err.live"})
    finally:
        conn.close()


@bp.route("/balance/deviations")
@login_required
@permission_required("gio_view")
def balance_deviations():
    conn = get_db()
    try:
        d = svc.deviations(conn, line_id=core.as_id(request.args.get("line")))
        lines = core.lines(conn)
    finally:
        conn.close()
    return _render("deviations.html", d=d, lines=lines, line_id=core.as_id(request.args.get("line")))


@bp.route("/balance/bulletins")
@login_required
@permission_required("gio_view")
def balance_bulletins():
    q = core.clean(request.args.get("q"), 60)
    conn = get_db()
    try:
        rows = svc.bulletin_orders(conn, q)
    finally:
        conn.close()
    return _render("bulletins.html", rows=rows, q=q)


@bp.route("/balance/order/<int:order_id>/bulletin")
@login_required
@permission_required("gio_view")
def balance_bulletin(order_id):
    conn = get_db()
    try:
        b = svc.bulletin_page(conn, order_id)
        if not b:
            abort(404)
    finally:
        conn.close()
    return _render("bulletin.html", b=b)


def _write(fn, *args):
    conn = get_db()
    try:
        res = fn(conn, *args)
        if res[0]:
            conn.commit()
        else:
            conn.rollback()
        flash_res(res)
    finally:
        conn.close()
    return res


@bp.route("/balance/order/<int:order_id>/op", methods=["POST"])
@login_required
@permission_required("gio_plan")
def balance_op_add(order_id):
    _write(svc.add_op, order_id, request.form, current_user())
    return redirect(url_for("gio.balance_bulletin", order_id=order_id))


@bp.route("/balance/op/<int:op_id>/save", methods=["POST"])
@login_required
@permission_required("gio_plan")
def balance_op_save(op_id):
    _write(svc.save_op, op_id, request.form, current_user())
    return redirect(safe_back(url_for("gio.balance_bulletins")))


@bp.route("/balance/op/<int:op_id>/delete", methods=["POST"])
@login_required
@permission_required("gio_plan")
def balance_op_delete(op_id):
    _write(svc.delete_op, op_id, current_user())
    return redirect(safe_back(url_for("gio.balance_bulletins")))


@bp.route("/balance/order/<int:order_id>/copy", methods=["POST"])
@login_required
@permission_required("gio_plan")
def balance_bulletin_copy(order_id):
    _write(svc.copy_bulletin, order_id, request.form.get("from_order"), current_user())
    return redirect(url_for("gio.balance_bulletin", order_id=order_id))

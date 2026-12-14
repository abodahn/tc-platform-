"""Garments IO — Quality lane routes (/gio/quality/...). Endpoints are quality_*."""
from flask import abort, jsonify, redirect, render_template, request, session, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.quality import services as S
from app.routes.gio import bp, flash_res, safe_back
from app.security import user_has_permission


def _lang(user):
    lang = (user or {}).get("lang_pref") or "en"
    return lang if lang in ("en", "ar", "tr") else "en"


def _err(key, status=400):
    return jsonify({"ok": False, "error_key": key, "error": key}), status


def _json_body():
    d = request.get_json(silent=True)
    return d if isinstance(d, dict) else None


def _pick_line(conn, user):
    """?line= (remembered for the session) -> the user's own line -> the first line."""
    ls = core.lines(conn)
    ids = {r["id"] for r in ls}
    lid = core.as_id(request.args.get("line"))
    if lid in ids:
        session["gioq_line"] = lid
    else:
        lid = session.get("gioq_line") if session.get("gioq_line") in ids else None
    if not lid:
        mine = core.user_lines(conn, user.get("username"))
        lid = mine[0]["id"] if mine else (ls[0]["id"] if ls else None)
    return ls, (core.line(conn, lid) if lid else None)


def _orders():
    try:
        from app.quality import services as qcs
        return qcs.order_options()
    except Exception:
        return []


# ------------------------------------------------------------------- inspect
@bp.route("/quality/check")
@login_required
@permission_required("gio_inspect")
def quality_check():
    user = current_user()
    conn = get_db()
    try:
        ls, ln = _pick_line(conn, user)
        stage = request.args.get("stage")
        if stage in S.STAGES:
            session["gioq_stage"] = stage
        stage = session.get("gioq_stage") if session.get("gioq_stage") in S.STAGES else "endline"
        ctx = {"lines": ls, "ln": ln, "stage": stage}
        if ln:
            garment = S.garment_of(ln)
            # ?order= (picked on the screen) else the running order; the op list follows it
            oid = core.as_id(request.args.get("order"))
            if oid and not conn.execute("SELECT 1 FROM ord_orders WHERE id=?", (oid,)).fetchone():
                oid = None
            oid = oid or core.running_order(conn, ln["id"])
            operators = core.line_operators(conn, ln["id"])
            for o in operators:
                o["op_id"] = S.operator_op_today(conn, o["employee_id"], ln["id"])
            ctx.update({
                "garment": garment, "views": list(S.ZONES[garment].keys()),
                "order_id": oid, "order": core.order_label(conn, oid) if oid else None,
                "ops": core.bulletin(conn, oid) if oid else [],
                "operators": operators,
                "counters": S.hour_counters(conn, ln["id"], stage),
                "codes": S.codes(conn), "freq": S.zone_freq(conn, ln["id"]),
                "zone_en": S.ZONE_EN,
            })
        ctx["orders"] = _orders()
    finally:
        conn.close()
    return render_template("gio/quality/check.html", active="gio", **ctx)


@bp.route("/quality/api/piece", methods=["POST"])
@login_required
@permission_required("gio_inspect")
def quality_api_piece():
    data = _json_body()
    if data is None:
        return _err("gio.err.bad_value")
    conn = get_db()
    try:
        ok, res = S.record_piece(conn, data, current_user())
        if not ok:
            conn.rollback()
            return _err(res)
        return jsonify(dict(ok=True, **res))
    finally:
        conn.close()


@bp.route("/quality/api/void", methods=["POST"])
@login_required
@permission_required("gio_inspect")
def quality_api_void():
    data = _json_body()
    if data is None or not core.as_id(data.get("piece_id")):
        return _err("gio.err.bad_value")
    user = current_user()
    conn = get_db()
    try:
        ok, res = S.void_piece(conn, data.get("piece_id"), user, user_has_permission(user, "gio_manage"))
        if not ok:
            conn.rollback()
            return _err(res, 403 if res == "gio.err.forbidden" else 400)
        return jsonify(dict(ok=True, **res))
    finally:
        conn.close()


@bp.route("/quality/api/counters.json")
@login_required
@permission_required("gio_view")
def quality_api_counters():
    stage = request.args.get("stage")
    if stage not in S.STAGES:
        return _err("gio.err.bad_value")
    conn = get_db()
    try:
        ln = core.line(conn, request.args.get("line"))
        if not ln:
            return _err("gio.err.no_line", 404)
        return jsonify({"ok": True, "counters": S.hour_counters(conn, ln["id"], stage)})
    finally:
        conn.close()


@bp.route("/quality/api/lookup.json")
@login_required
@permission_required("gio_inspect")
def quality_api_lookup():
    conn = get_db()
    try:
        hit = S.lookup(conn, request.args.get("code"), core.as_id(request.args.get("line")))
        if not hit:
            return _err("gio.quality.err.unknown_code", 404)
        return jsonify(dict(ok=True, **hit))
    finally:
        conn.close()


# ------------------------------------------------------------------- analytics
def _filter_ctx(conn, f):
    return {"f": f, "lines": core.lines(conn), "orders": _orders(), "codes": S.codes(conn, active_only=False)}


@bp.route("/quality/heatmap")
@login_required
@permission_required("gio_view")
def quality_heatmap():
    user = current_user()
    f = S.parse_filters(request.args)
    conn = get_db()
    try:
        ctx = _filter_ctx(conn, f)
        ln = core.line(conn, f["line_id"]) if f["line_id"] else None
        garment = S.garment_of(ln) if ln else (f["garment"] or "jeans")
        h = S.heatmap(conn, f, garment)
        heat = {z: S.heat_level(n, h["max"]) for z, n in h["zones"].items()}
    finally:
        conn.close()
    return render_template("gio/quality/heatmap.html", active="gio", garment=garment, h=h, heat=heat,
                           views=list(S.ZONES[garment].keys()), zone_en=S.ZONE_EN, garments=list(S.ZONES),
                           lang=_lang(user), **ctx)


@bp.route("/quality/pareto")
@login_required
@permission_required("gio_view")
def quality_pareto():
    user = current_user()
    f = S.parse_filters(request.args)
    by = request.args.get("by") if request.args.get("by") in ("code", "op", "operator") else "code"
    conn = get_db()
    try:
        ctx = _filter_ctx(conn, f)
        rows = S.pareto(conn, f, by, _lang(user))
    finally:
        conn.close()
    return render_template("gio/quality/pareto.html", active="gio", by=by, rows=rows,
                           can_capa=user_has_permission(user, "gio_inspect"), **ctx)


@bp.route("/quality/board")
@login_required
@permission_required("gio_view")
def quality_board():
    user = current_user()
    wd = S._iso(request.args.get("date")) or core.work_date()
    show_cost = S.can_see_cost(user)
    conn = get_db()
    try:
        b = S.board(conn, wd, show_cost, _lang(user))
        alerts = S.line_alerts(conn) if wd == core.work_date() else []
        cmap = S.code_map(conn)
        lim = {k: core.setting(conn, k) for k in ("dhu_line_alert", "defect_repeat_alert", "operator_dhu_alert")}
    finally:
        conn.close()
    for a in alerts:
        if a["kind"] == "repeat":
            a["label"] = S.code_label(cmap, a["code"], _lang(user))
    return render_template("gio/quality/board.html", active="gio", b=b, show_cost=show_cost, alerts=alerts,
                           lim=lim, zone_en=S.ZONE_EN, today=core.work_date(),
                           can_capa=user_has_permission(user, "gio_inspect"))


# ------------------------------------------------------------------- CAPA
@bp.route("/quality/capa")
@login_required
@permission_required("gio_view")
def quality_capa():
    user = current_user()
    st = request.args.get("status") or "active"
    if st not in S.CAPA_STATUSES + ("active", "overdue", "all"):
        st = "active"
    mine = request.args.get("mine") == "1"
    conn = get_db()
    try:
        rows = S.capa_list(conn, None if st == "all" else st, user["username"] if mine else None)
        lnames = {r["id"]: r["name"] for r in core.lines(conn, active_only=False)}
    finally:
        conn.close()
    return render_template("gio/quality/capa_list.html", active="gio", rows=rows, st=st, mine=mine,
                           lnames=lnames, can_edit=user_has_permission(user, "gio_inspect"))


def _users(conn):
    return [r["username"] for r in conn.execute(
        "SELECT username FROM users WHERE COALESCE(is_active,1)=1 ORDER BY username LIMIT 500").fetchall()]


@bp.route("/quality/capa/new", methods=["GET", "POST"])
@login_required
@permission_required("gio_inspect")
def quality_capa_new():
    user = current_user()
    conn = get_db()
    try:
        if request.method == "POST":
            ok, res = S.capa_create(conn, request.form, user)
            if ok:
                conn.commit()
                flash_res((True, "gio.quality.msg.capa_created"))
                return redirect(url_for("gio.quality_capa_detail", capa_id=res))
            conn.rollback()
            flash_res((False, res))
            pre = {k: request.form.get(k) for k in ("source_type", "code", "line_id", "order_id", "problem",
                                                     "owner_user", "due_date", "why1", "why2", "why3", "why4",
                                                     "why5", "root_cause", "action", "preventive")}
            pre["line_id"] = core.as_id(pre.get("line_id"))
            pre["order_id"] = core.as_id(pre.get("order_id"))
        else:
            pre = S.capa_prefill(conn, request.args.get("code"), request.args.get("line"),
                                 request.args.get("order"), _lang(user))
            pre["owner_user"] = pre.get("owner_user") or user["username"]
        ctx = {"pre": pre, "lines": core.lines(conn), "codes": S.codes(conn), "users": _users(conn),
               "orders": _orders()}
    finally:
        conn.close()
    return render_template("gio/quality/capa_new.html", active="gio", **ctx)


@bp.route("/quality/capa/<int:capa_id>")
@login_required
@permission_required("gio_view")
def quality_capa_detail(capa_id):
    user = current_user()
    conn = get_db()
    try:
        c = S.capa_get(conn, capa_id)
        if not c:
            abort(404)
        eff = S.effectiveness(conn, c)
        ln = core.line(conn, c["line_id"]) if c["line_id"] else None
        order = core.order_label(conn, c["order_id"]) if c["order_id"] else None
        cmap = S.code_map(conn)
        users = _users(conn)
    finally:
        conn.close()
    c["overdue"] = c["status"] in ("open", "in_progress") and (c["due_date"] or "9999") < core.work_date()
    return render_template("gio/quality/capa_detail.html", active="gio", c=c, eff=eff, ln=ln, order=order,
                           code=cmap.get(c["code"]) if c["code"] else None, users=users,
                           can_edit=user_has_permission(user, "gio_inspect"))


@bp.route("/quality/capa/<int:capa_id>", methods=["POST"])
@login_required
@permission_required("gio_inspect")
def quality_capa_update(capa_id):
    op = request.form.get("op")
    if op not in ("save", "start", "done", "reopen", "verify", "void"):
        flash_res((False, "gio.err.bad_value"))
        return redirect(url_for("gio.quality_capa_detail", capa_id=capa_id))
    conn = get_db()
    try:
        ok, key = S.capa_update(conn, capa_id, op, request.form, current_user())
        if ok:
            conn.commit()
        else:
            conn.rollback()
        flash_res((ok, key))
    finally:
        conn.close()
    if key == "gio.quality.err.no_capa":
        return redirect(url_for("gio.quality_capa"))
    return redirect(url_for("gio.quality_capa_detail", capa_id=capa_id))


# ------------------------------------------------------------------- defect codes
@bp.route("/quality/codes", methods=["GET", "POST"])
@login_required
@permission_required("gio_manage")
def quality_codes():
    from app.quality.constants import DEFECT_SECTIONS, DEFECT_TYPES
    user = current_user()
    conn = get_db()
    try:
        if request.method == "POST":
            ok, key = S.save_code(conn, request.form, user["username"])
            if ok:
                conn.commit()
            else:
                conn.rollback()
            flash_res((ok, key))
            return redirect(url_for("gio.quality_codes"))
        rows = S.codes(conn, active_only=False)
        used = {r["code"]: r["n"] for r in conn.execute(
            "SELECT code, COUNT(*) AS n FROM gio_qc_piece_defects GROUP BY code").fetchall()}
    finally:
        conn.close()
    return render_template("gio/quality/codes.html", active="gio", rows=rows, used=used,
                           categories=S.CATEGORIES, severities=S.SEVERITIES, qc_types=DEFECT_TYPES,
                           qc_sections=DEFECT_SECTIONS, zone_en=S.ZONE_EN)


@bp.route("/quality/codes/<int:code_id>", methods=["POST"])
@login_required
@permission_required("gio_manage")
def quality_code_save(code_id):
    conn = get_db()
    try:
        ok, key = S.save_code(conn, request.form, current_user()["username"], code_id)
        if ok:
            conn.commit()
        else:
            conn.rollback()
        flash_res((ok, key))
    finally:
        conn.close()
    return redirect(safe_back(url_for("gio.quality_codes")))

"""
Garments IO / pack — routes (all under /gio/pack, endpoints pack_*).

Reads need gio_view; carton planning, the station and send-to-shipping need
gio_pack; reopening a closed carton needs gio_manage. JSON APIs answer
{ok, error_key | msg_key, text, carton} and never 500 on bad input.
"""
from flask import Response, abort, flash, jsonify, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.pack import services as svc
from app.gio.i18n_keys import I18N as CORE_I18N
from app.gio.pack.i18n import I18N
from app.routes.gio import bp, flash_res, safe_back


def _en(key):
    return (I18N.get(key) or CORE_I18N.get(key) or (key,))[0]


def _order_or_404(conn, order_id):
    o = svc._order(conn, order_id)
    if not o:
        abort(404)
    return o


def _dims():
    d = tuple(core.as_float(request.form.get(k), 0, svc.MAX_CM) for k in ("length_cm", "width_cm", "height_cm"))
    return d if all(d) else (None, None, None)


# ------------------------------------------------------------------ orders
@bp.route("/pack/")
@login_required
@permission_required("gio_view")
def pack_orders():
    return _orders_page("orders")


@bp.route("/pack/lists")
@login_required
@permission_required("gio_view")
def pack_lists():
    return _orders_page("lists")


def _orders_page(mode):
    q = core.norm_code(request.args.get("q"))
    conn = get_db()
    try:
        rows = svc.ready_board(conn)
        if mode == "lists":
            rows = [r for r in rows if r["cartons"]["done"]] + _shipped_lists(conn, {r["id"] for r in rows})
        others = []
        if mode == "orders":
            have = {r["id"] for r in rows}
            others = [dict(r) for r in conn.execute(
                "SELECT id, order_no, style_ref, style_name, qty, ship_date FROM ord_orders "
                "WHERE COALESCE(status,'') NOT IN ('closed','cancelled','shipped') "
                "ORDER BY ship_date, id LIMIT 200").fetchall() if r["id"] not in have]
        if q:
            rows = [r for r in rows if q in (r.get("order_no") or "").upper().replace(" ", "")]
            others = [r for r in others if q in (r.get("order_no") or "").upper().replace(" ", "")]
    finally:
        conn.close()
    return render_template("gio/pack/orders.html", active="gio", rows=rows, others=others, mode=mode,
                           q=request.args.get("q") or "")


def _shipped_lists(conn, skip):
    """Orders closed/shipped in the orders module that still have packed cartons (history)."""
    rows = conn.execute(
        "SELECT o.id, o.order_no, o.style_ref, o.style_name, o.ship_date, o.qty, COUNT(c.id) AS n "
        "FROM gio_pack_cartons c JOIN ord_orders o ON o.id=c.order_id WHERE c.status IN ('closed','shipped') "
        "GROUP BY o.id, o.order_no, o.style_ref, o.style_name, o.ship_date, o.qty ORDER BY o.ship_date DESC "
        "LIMIT 100").fetchall()
    return [dict(r, cartons={"live": r["n"], "done": r["n"]}, pct=None, risk="", final=None, missing=[],
                 can_ship=False, days=None, packed=None, ordered=r["qty"])
            for r in rows if r["id"] not in skip]


@bp.route("/pack/order/<int:order_id>")
@login_required
@permission_required("gio_view")
def pack_order(order_id):
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        bd = svc.breakdown(conn, order_id)
        cartons = svc.order_cartons(conn, order_id)
        color = core.clean(request.args.get("color"), 40) or (svc.colors(conn, order_id) or [""])[0]
        grid = svc.grid_text(conn, order_id, color) if color else ""
    finally:
        conn.close()
    return render_template("gio/pack/order.html", active="gio", bd=bd, o=bd["order"], cartons=cartons,
                           color=color, grid=grid)


@bp.route("/pack/order/<int:order_id>/grid", methods=["POST"])
@login_required
@permission_required("gio_pack")
def pack_grid_save(order_id):
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        color = core.clean(request.form.get("color"), 40)
        try:
            res = svc.save_breakdown(conn, order_id, color, core.clean(request.form.get("grid"), 8000),
                                     current_user())
            if res[0]:
                conn.commit()
        except Exception:          # a concurrent save of the same size hit the unique index
            conn.rollback()
            res = (False, "gio.pack.err.try_again")
        flash_res(res)
    finally:
        conn.close()
    return redirect(url_for("gio.pack_order", order_id=order_id, color=color or None))


# --------------------------------------------------------------------- plan
def _plan_args(src):
    mode = src.get("mode") if src.get("mode") in svc.MODES else "solid"
    return (core.clean(src.get("color"), 40), mode, core.as_int(src.get("ppc"), 1, svc.MAX_PPC),
            core.clean(src.get("ratio"), 300))


@bp.route("/pack/order/<int:order_id>/plan")
@login_required
@permission_required("gio_pack")
def pack_plan(order_id):
    conn = get_db()
    try:
        o = _order_or_404(conn, order_id)
        cols = svc.colors(conn, order_id)
        color, mode, ppc, ratio = _plan_args(request.args)
        color = color or (cols[0] if cols else "")
        preview = None
        if request.args.get("go"):
            preview = svc.plan_preview(conn, order_id, color, mode, ppc, ratio)
        grid = svc.grid_rows(conn, order_id, color) if color else []
        planned = svc._planned_by_size(conn, order_id, color) if color else {}
        n_planned = conn.execute("SELECT COUNT(*) AS n FROM gio_pack_cartons WHERE order_id=? AND status='planned' "
                                 "AND UPPER(color)=?", (order_id, svc._k(color))).fetchone()["n"]
    finally:
        conn.close()
    return render_template("gio/pack/plan.html", active="gio", o=o, colors=cols, color=color, mode=mode,
                           ppc=ppc, ratio=ratio, preview=preview, grid=grid, planned=planned,
                           n_planned=n_planned, k=svc._k)


@bp.route("/pack/order/<int:order_id>/plan", methods=["POST"])
@login_required
@permission_required("gio_pack")
def pack_plan_create(order_id):
    color, mode, ppc, ratio = _plan_args(request.form)
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        try:
            res = svc.create_plan(conn, order_id, color, mode, ppc, ratio, _dims(), current_user())
            if res[0]:
                conn.commit()
        except Exception:          # two plans at once took the same carton numbers (unique index)
            conn.rollback()
            res = (False, "gio.pack.err.try_again", 0)
        flash_res(res[:2])
    finally:
        conn.close()
    if not res[0]:
        return redirect(url_for("gio.pack_plan", order_id=order_id, color=color, mode=mode, ppc=ppc,
                                ratio=ratio, go=1))
    return redirect(url_for("gio.pack_order", order_id=order_id, color=color))


@bp.route("/pack/order/<int:order_id>/void", methods=["POST"])
@login_required
@permission_required("gio_pack")
def pack_plan_void(order_id):
    color = core.clean(request.form.get("color"), 40)
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        res = svc.void_planned(conn, order_id, color, current_user())
        if res[0]:
            conn.commit()
        flash_res(res[:2])
    finally:
        conn.close()
    return redirect(url_for("gio.pack_plan", order_id=order_id, color=color or None))


# ------------------------------------------------------------------- labels
@bp.route("/pack/order/<int:order_id>/labels")
@login_required
@permission_required("gio_pack")
def pack_labels(order_id):
    layout = request.args.get("layout") if request.args.get("layout") in ("a6", "a4") else "a6"
    cid = core.as_id(request.args.get("carton"))
    lo = core.as_int(request.args.get("from"), 1, core.MAX_QTY)
    hi = core.as_int(request.args.get("to"), 1, core.MAX_QTY)
    conn = get_db()
    try:
        o = _order_or_404(conn, order_id)
        rows = [c for c in svc.order_cartons(conn, order_id) if c["status"] != "void"]
        of = max([c["carton_no"] for c in rows] or [0])     # numbers are not reused after a void
        if cid:
            rows = [c for c in rows if c["id"] == cid]
        if lo:
            rows = [c for c in rows if c["carton_no"] >= lo]
        if hi:
            rows = [c for c in rows if c["carton_no"] <= hi]
        rows = rows[:400]
    finally:
        conn.close()
    for c in rows:
        c["qr"] = _qr_svg(c["barcode"])
    return render_template("gio/pack/labels.html", active="gio", o=o, rows=rows, of=of, layout=layout,
                           lo=lo, hi=hi)


def _qr_svg(text):
    """Inline SVG QR of the carton barcode (crisp at any print size); '' if qrcode is absent."""
    try:
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=1)
        svg = img.to_string(encoding="unicode")
        return svg[svg.index("<svg"):]
    except Exception:
        return ""


# ------------------------------------------------------------------ station
@bp.route("/pack/station")
@login_required
@permission_required("gio_pack")
def pack_station():
    conn = get_db()
    try:
        c = svc.carton(conn, request.args.get("carton")) if request.args.get("carton") else None
        opened = svc.open_cartons(conn)
        nxt = svc.next_planned(conn)
    finally:
        conn.close()
    return render_template("gio/pack/station.html", active="gio", c=svc.carton_json(c), opened=opened,
                           nxt=nxt, open_hours=svc.OPEN_HOURS)


def _json(ok, key, c=None, status=200):
    body = {"ok": ok, ("msg_key" if ok else "error_key"): key, "text": _en(key), "carton": svc.carton_json(c)}
    if not ok:
        body["error"] = key
    return jsonify(body), status


@bp.route("/pack/api/carton")
@login_required
@permission_required("gio_pack")
def pack_api_carton():
    conn = get_db()
    try:
        c = svc.carton(conn, request.args.get("id")) if request.args.get("id") else \
            svc.find_carton(conn, request.args.get("code"))
    finally:
        conn.close()
    return _json(True, "gio.pack.msg.carton", c) if c else _json(False, "gio.pack.err.no_carton")


@bp.route("/pack/api/scan", methods=["POST"])
@login_required
@permission_required("gio_pack")
def pack_api_scan():
    """One endpoint for the station: a carton label switches carton; anything else
    is a piece for the open carton. size + delta come from the +1 / -1 buttons."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return _json(False, "gio.err.bad_value")
    code = core.clean(data.get("code"), 120)
    size = core.clean(data.get("size"), 20)
    delta = {None: 1, "": 1, "1": 1, "+1": 1, "-1": -1}.get(None if data.get("delta") is None
                                                           else str(data.get("delta")).strip(), 0)
    if not delta:
        return _json(False, "gio.err.bad_value")
    cid = core.as_id(data.get("carton_id"))
    uid = core.clean(data.get("client_uid"), 64)
    conn = get_db()
    try:
        if code:
            hit = svc.find_carton(conn, code)
            if hit:
                return _json(True, "gio.pack.msg.carton", hit)
        if not cid:
            return _json(False, "gio.pack.err.scan_carton_first" if code else "gio.err.bad_value")
        if not code and not size:
            return _json(False, "gio.err.bad_value")
        ok, key, c = svc.pack_piece(conn, cid, code=code or None, size=size or None, delta=delta,
                                    client_uid=uid or None, user=current_user())
        if ok:
            conn.commit()
        else:
            conn.rollback()
        return _json(ok, key, c)
    except Exception:
        conn.rollback()
        return _json(False, "gio.pack.err.try_again")
    finally:
        conn.close()


@bp.route("/pack/api/close", methods=["POST"])
@login_required
@permission_required("gio_pack")
def pack_api_close():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return _json(False, "gio.err.bad_value")
    cid = core.as_id(data.get("carton_id"))
    gross = core.as_float(data.get("gross_kg"), 0, svc.MAX_KG)
    net = core.as_float(data.get("net_kg"), 0, svc.MAX_KG)
    for k, v in (("gross_kg", gross), ("net_kg", net)):
        if str(data.get(k) or "").strip() and v is None:
            return _json(False, "gio.pack.err.weight")
    if not cid:
        return _json(False, "gio.pack.err.no_carton")
    conn = get_db()
    try:
        ok, key, c = svc.close_carton(conn, cid, gross, net, data.get("reason"), current_user())
        if ok:
            conn.commit()
        return _json(ok, key, c)
    except Exception:
        conn.rollback()
        return _json(False, "gio.pack.err.try_again")
    finally:
        conn.close()


@bp.route("/pack/carton/<int:carton_id>/reopen", methods=["POST"])
@login_required
@permission_required("gio_manage")
def pack_reopen(carton_id):
    conn = get_db()
    try:
        res = svc.reopen_carton(conn, carton_id, current_user())
        if res[0]:
            conn.commit()
        flash_res(res)
    finally:
        conn.close()
    return redirect(safe_back(url_for("gio.pack_station", carton=carton_id)))


# ------------------------------------------------------------- packing list
@bp.route("/pack/order/<int:order_id>/packing-list")
@login_required
@permission_required("gio_view")
def pack_list(order_id):
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        pl = svc.packing_list(conn, order_id)
    finally:
        conn.close()
    return render_template("gio/pack/packing_list.html", active="gio", pl=pl, o=pl["order"],
                           shipments=svc.order_shipments(order_id))


@bp.route("/pack/order/<int:order_id>/packing-list.xlsx")
@login_required
@permission_required("gio_view")
def pack_list_xlsx(order_id):
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        pl = svc.packing_list(conn, order_id)
    finally:
        conn.close()
    name = "packing-list-%s.xlsx" % svc._barcode_part(pl["order"].get("order_no"), order_id)
    return Response(svc.packing_list_xlsx(pl),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


@bp.route("/pack/order/<int:order_id>/ship", methods=["POST"])
@login_required
@permission_required("gio_pack")
def pack_ship(order_id):
    raw = (request.form.get("shipment_id") or "").strip()
    if raw not in ("", "new") and not core.as_id(raw):
        flash("gio.err.bad_value", "error")
        return redirect(url_for("gio.pack_list", order_id=order_id))
    conn = get_db()
    try:
        _order_or_404(conn, order_id)
        ok, key, info = svc.send_to_shipping(conn, order_id, raw or "new", current_user())
    except Exception:
        conn.rollback()
        ok, key, info = False, "gio.pack.err.try_again", {}
    finally:
        conn.close()
    flash(key, "success" if ok else "error")
    if ok and info.get("fg_failed"):
        flash("gio.pack.err.fg_partial", "warning")
    if ok and info.get("skipped"):
        flash("gio.pack.err.ship_partial", "warning")
    return redirect(url_for("gio.pack_list", order_id=order_id))


# -------------------------------------------------------------------- ready
@bp.route("/pack/ready")
@login_required
@permission_required("gio_view")
def pack_ready():
    conn = get_db()
    try:
        rows = svc.ready_board(conn)
    finally:
        conn.close()
    crit = [r for r in rows if r["risk"] == "crit"]
    late = [r for r in crit if (r["days"] or 0) < 0]          # past ship date: not "ships within N days"
    soon = [r for r in crit if (r["days"] or 0) >= 0]
    return render_template("gio/pack/ready.html", active="gio", rows=rows, soon=soon, late=late,
                           n_can=sum(1 for r in rows if r["can_ship"]), days=svc.SHIP_SOON_DAYS)


# -------------------------------------------------------------------- trace
@bp.route("/pack/trace")
@login_required
@permission_required("gio_view")
def pack_trace():
    code = core.clean(request.args.get("code"), 120)
    t = None
    if code:
        conn = get_db()
        try:
            t = svc.trace(conn, code)
        finally:
            conn.close()
    from app.security import user_has_permission
    return render_template("gio/pack/trace.html", active="gio", code=code, t=t,
                           can_passport=user_has_permission(current_user(), "trc_view"))

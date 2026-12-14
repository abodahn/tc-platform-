"""
Garments IO / capture — routes (all under /gio/capture, endpoints capture_*).
"""
import hmac
import os

from flask import abort, flash, jsonify, redirect, render_template, request, url_for

from app import csrf as _csrf
from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.capture import services as svc
from app.gio.capture.i18n import I18N
from app.routes.gio import bp, flash_res, safe_back
from app.security import user_has_permission

# Token-authenticated reader endpoint: no session, so no CSRF token — the same
# mechanism as api.machine_event (the shared _EXEMPT set, read per request).
_csrf._EXEMPT.add("gio.capture_device_scan")

_SOURCES = ("camera", "manual", "supervisor")
# English fallbacks for the scan station's dynamic messages (app.js translates when the key is synced)
_JS_MSGS = {k: v[0] for k, v in I18N.items()
            if k.startswith(("gio.capture.err.", "gio.capture.js.", "gio.capture.msg.", "gio.capture.res."))}
_JS_MSGS["gio.err.no_line"] = "Line not found."


def _user():
    return current_user() or {}


def _mgr(user):
    return user_has_permission(user, "gio_manage")


def _body():
    j = request.get_json(silent=True)
    return j if isinstance(j, dict) else request.form.to_dict()


def _err(key, code=400):
    return jsonify({"ok": False, "error_key": key}), code


def _page(tpl, **kw):
    return render_template("gio/capture/" + tpl, active="gio", **kw)


# ---------------------------------------------------------------- scan station
@bp.route("/capture/scan")
@login_required
@permission_required("gio_entry")
def capture_scan():
    user = _user()
    conn = get_db()
    try:
        lid = svc.default_line(conn, user.get("username"), request.args.get("line"))
        ops = core.line_operators(conn, lid) if lid else []
        present = core.present_today(conn, [o["employee_id"] for o in ops])
        for o in ops:
            o["present"] = o["employee_id"] in present
        recent = svc.recent_json(svc.recent_scans(conn, lid, 10, user.get("username"), _mgr(user)))
        return _page("scan.html", lines=core.lines(conn), line_id=lid, line=core.line(conn, lid) if lid else None,
                     operators=ops, recent=recent, undo_min=svc.UNDO_MIN, msgs=_JS_MSGS)
    finally:
        conn.close()


@bp.route("/capture/api/lookup")
@login_required
@permission_required("gio_entry")
def capture_lookup():
    conn = get_db()
    try:
        ok, res = svc.lookup(conn, request.args.get("code"), request.args.get("employee_id"))
        if not ok:
            return _err(res, 404 if res == "gio.capture.err.unknown_code" else 400)
        return jsonify(dict(res, ok=True))
    finally:
        conn.close()


@bp.route("/capture/api/scan", methods=["POST"])
@login_required
@permission_required("gio_entry")
def capture_api_scan():
    user = _user()
    body = _body()
    src = core.clean(body.get("source"), 12)
    conn = get_db()
    try:
        try:
            ok, res = svc.record_scan(conn, body, user.get("username"), src if src in _SOURCES else "manual")
        except Exception:
            conn.rollback()
            return _err("gio.capture.err.server", 500)
        if not ok:
            return _err(res)
        recent = svc.recent_json(svc.recent_scans(conn, body.get("line_id"), 10, user.get("username"), _mgr(user)))
        return jsonify({"ok": True, "scan": res, "recent": recent})
    finally:
        conn.close()


@bp.route("/capture/api/void/<int:scan_id>", methods=["POST"])
@login_required
@permission_required("gio_entry")
def capture_api_void(scan_id):
    user = _user()
    conn = get_db()
    try:
        ok, res = svc.void_scan(conn, scan_id, user.get("username"), _mgr(user))
        if not ok:
            return _err(res, 404 if res == "gio.capture.err.no_scan" else 400)
        recent = svc.recent_json(svc.recent_scans(conn, _body().get("line_id"), 10, user.get("username"), _mgr(user)))
        return jsonify({"ok": True, "msg_key": res, "recent": recent})
    finally:
        conn.close()


@bp.route("/capture/api/device-scan", methods=["POST"])
def capture_device_scan():
    """RFID / fixed station readers. Off (503) until TC_GIO_DEVICE_TOKEN is set."""
    token = os.getenv("TC_GIO_DEVICE_TOKEN") or ""
    if not token:
        return _err("gio.capture.err.device_off", 503)
    sent = request.headers.get("X-Device-Token") or ""
    if not hmac.compare_digest(sent.encode("utf-8"), token.encode("utf-8")):
        return _err("gio.capture.err.device_token", 401)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _err("gio.capture.err.bad_payload")
    device = core.clean(body.get("device"), 60) or "device"
    if body.get("uid") not in (None, ""):   # readers count 1, 2, 3...: one reader's uid must not hit another's scan
        body["uid"] = core.clean("%s:%s" % (device, core.clean(body.get("uid"), 40)), 64)
    body.pop("client_uid", None)
    conn = get_db()
    try:
        try:
            ok, res = svc.record_scan(conn, body, "device:" + device, "device", device)
        except Exception:
            conn.rollback()
            return _err("gio.capture.err.server", 500)
        return jsonify({"ok": True, "scan": res}) if ok else _err(res)
    finally:
        conn.close()


# -------------------------------------------------------------------- operators
@bp.route("/capture/operators")
@login_required
@permission_required("gio_view")
def capture_operators():
    user = _user()
    conn = get_db()
    try:
        f = {"line": core.as_id(request.args.get("line")), "q": core.clean(request.args.get("q"), 60),
             "eq": core.clean(request.args.get("eq"), 60), "inactive": request.args.get("inactive") == "1"}
        rows = svc.list_operators(conn, f["line"], f["q"], f["inactive"])
        mgr = _mgr(user)
        return _page("operators.html", rows=rows, f=f, lines=core.lines(conn), manage=mgr,
                     found=svc.search_employees(conn, f["eq"]) if mgr and f["eq"] else [],
                     depts=svc.departments(conn) if mgr else [], flags=svc.pr_flags(conn) if mgr else [])
    finally:
        conn.close()


@bp.route("/capture/operators", methods=["POST"])
@login_required
@permission_required("gio_manage")
def capture_operators_post():
    user = _user()
    kind = request.form.get("kind")
    conn = get_db()
    try:
        if kind == "save":
            flash_res(svc.save_operator(conn, request.form, user.get("username")))
        elif kind in ("on", "off"):
            flash_res(svc.set_operator_active(conn, request.form.get("employee_id"), kind == "on", user.get("username")))
        elif kind == "bulk":
            dept, _, sec = (request.form.get("dept") or "").partition("||")
            ok, res = svc.bulk_add(conn, dept, sec, request.form.get("line_id"), user.get("username"))
            flash_res((ok, "gio.capture.msg.bulk_done" if ok else res))
        else:
            flash("gio.err.bad_value", "error")
    finally:
        conn.close()
    return redirect(safe_back(url_for("gio.capture_operators")))


@bp.route("/capture/operators/badges")
@login_required
@permission_required("gio_view")
def capture_badges():
    conn = get_db()
    try:
        rows = svc.list_operators(conn, request.args.get("line"), request.args.get("q"), limit=300)
        ln = core.line(conn, request.args.get("line")) if request.args.get("line") else None
        for r in rows:
            r["qr"] = svc.qr_svg(r["badge"] or r["employee_code"])
        return _page("badges.html", rows=rows, line=ln)
    finally:
        conn.close()


# ---------------------------------------------------------------- bundle tickets
@bp.route("/capture/tickets")
@login_required
@permission_required("gio_entry")
def capture_tickets():
    conn = get_db()
    try:
        pv = None
        if request.args.get("lay"):
            pv = svc.lay_preview(conn, request.args.get("lay"), request.args.get("size"))
            if pv is None:
                abort(404)
        return _page("tickets.html", lays=svc.lays(conn), pv=pv, lines=core.lines(conn),
                     default_size=svc.BUNDLE_SIZE, max_size=svc.MAX_BUNDLE_SIZE)
    finally:
        conn.close()


@bp.route("/capture/tickets/generate", methods=["POST"])
@login_required
@permission_required("gio_entry")
def capture_tickets_generate():
    lay = core.as_id(request.form.get("lay_id"))
    conn = get_db()
    try:
        ok, res = svc.generate_bundles(conn, lay, request.form.get("bundle_size"), request.form.get("line_id"),
                                       _user().get("username"))
    finally:
        conn.close()
    flash_res((ok, "gio.capture.msg.generated" if ok else res))
    if not lay:
        return redirect(url_for("gio.capture_tickets"))
    return redirect(url_for("gio.capture_tickets", lay=lay, size=request.form.get("bundle_size") or None))


@bp.route("/capture/tickets/print")
@login_required
@permission_required("gio_entry")
def capture_tickets_print():
    conn = get_db()
    try:
        items = svc.tickets(conn, request.args.get("lay"), request.args.get("bundle"))
        if not items:
            abort(404)
        for it in items:
            it["qr"] = svc.qr_svg(it["b"]["bundle_no"])
        return _page("tickets_print.html", items=items)
    finally:
        conn.close()


@bp.route("/capture/bundle/<int:bundle_id>")
@login_required
@permission_required("gio_view")
def capture_bundle(bundle_id):
    conn = get_db()
    try:
        d = svc.bundle_detail(conn, bundle_id)
        if not d:
            abort(404)
        return _page("bundle.html", d=d)
    finally:
        conn.close()


# ----------------------------------------------------------- line board / my line
@bp.route("/capture/line/<int:line_id>")
@login_required
@permission_required("gio_view")
def capture_line(line_id):
    conn = get_db()
    try:
        bd = svc.line_board(conn, line_id)
        if not bd:
            abort(404)
        return _page("line.html", bd=bd, lines=core.lines(conn), idle_min=svc.IDLE_MIN)
    finally:
        conn.close()


@bp.route("/capture/line/<int:line_id>/move", methods=["POST"])
@login_required
@permission_required("gio_entry")
def capture_line_move(line_id):
    conn = get_db()
    try:
        flash_res(svc.move_operator(conn, line_id, request.form.get("employee_id"), request.form.get("op_id"),
                                    _user().get("username")))
    finally:
        conn.close()
    return redirect(url_for("gio.capture_line", line_id=line_id))


@bp.route("/capture/line/<int:line_id>/output-op", methods=["POST"])
@login_required
@permission_required("gio_manage")
def capture_line_output_op(line_id):
    conn = get_db()
    try:
        flash_res(svc.set_output_op(conn, line_id, request.form.get("seq"), _user().get("username")))
    finally:
        conn.close()
    return redirect(url_for("gio.capture_line", line_id=line_id))


@bp.route("/capture/my-line")
@login_required
@permission_required("gio_view")
def capture_my_line():
    user = _user()
    conn = get_db()
    try:
        lid = svc.default_line(conn, user.get("username"), request.args.get("line"))
        d = svc.my_line(conn, lid) if lid else None
        mine = {r["id"] for r in core.user_lines(conn, user.get("username"))}
        return _page("my_line.html", d=d, lines=core.lines(conn), line_id=lid, mine=mine,
                     stuck_min=svc.STUCK_MIN)
    finally:
        conn.close()

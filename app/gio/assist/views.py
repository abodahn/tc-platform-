"""Garments IO · assist lane routes: /gio/assist/ask (+ .json) and /gio/assist/insights (+ .json)."""
from flask import jsonify, render_template, request

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.assist import services as svc
from app.routes.gio import bp


def _ui_lang(user, raw=None):
    v = (raw or "").strip().lower()
    if v in svc.LANGS:
        return v
    return (user or {}).get("lang_pref") if (user or {}).get("lang_pref") in svc.LANGS else "en"


@bp.route("/assist/ask")
@login_required
@permission_required("gio_view")
def assist_ask():
    """The Ask page. ?q= answers server-side too (works without JavaScript), with the
    offline matcher only: the JS path puts ?q= in the address bar, so a reload is a GET."""
    from app.services import garamento as g
    user = current_user()
    q = core.clean(request.args.get("q"), svc.MAX_Q)
    ans, err = None, None
    conn = get_db()
    try:
        chips = svc.suggestions(conn, user)
        if q:
            try:
                ans = svc.ask(conn, q, user, _ui_lang(user, request.args.get("lang")), ai=False)
            except Exception:                                # noqa: BLE001 — never a 500 on a question
                conn.rollback()
                err = "gio.assist.err.failed"
    finally:
        conn.close()
    return render_template("gio/assist/ask.html", active="gio", q=q, ans=ans, chips=chips, err=err,
                           ai=g.is_enabled())


@bp.route("/assist/ask.json", methods=["POST"])
@login_required
@permission_required("gio_view")
def assist_ask_api():
    user = current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form
    raw = data.get("q")
    if not isinstance(raw, str) or not raw.strip():
        return jsonify({"ok": False, "error_key": "gio.assist.err.empty"}), 400
    if len(raw) > svc.MAX_Q:
        return jsonify({"ok": False, "error_key": "gio.assist.err.too_long"}), 400
    lang = data.get("lang") if isinstance(data.get("lang"), str) else None
    conn = get_db()
    try:
        return jsonify(svc.ask(conn, raw, user, _ui_lang(user, lang)))
    except Exception:                                        # noqa: BLE001 — never a 500 on a question
        conn.rollback()
        return jsonify({"ok": False, "error_key": "gio.assist.err.failed"}), 200
    finally:
        conn.close()


@bp.route("/assist/insights")
@login_required
@permission_required("gio_view")
def assist_insights():
    user = current_user()
    conn = get_db()
    try:
        d = svc.insights(conn, user)
    finally:
        conn.close()
    return render_template("gio/assist/insights.html", active="gio", d=d)


@bp.route("/assist/insights.json")
@login_required
@permission_required("gio_view")
def assist_insights_api():
    conn = get_db()
    try:
        return jsonify(dict(svc.insights(conn, current_user()), ok=True))
    finally:
        conn.close()

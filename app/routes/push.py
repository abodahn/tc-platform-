"""
TC Platform — /push: register this device for Web Push (see app/services/push.py).

All routes need a signed-in user; the POSTs go through the app-wide CSRF check
(X-CSRF-Token header, as every other fetch() in the app).
"""
from flask import Blueprint, jsonify, render_template, request, session

from app.auth import login_required, current_user, permission_required
from app.csrf import get_token
from app.db import get_db
from app.services import push

bp = Blueprint("push", __name__, url_prefix="/push")


def _unavailable():
    return jsonify(ok=False, error="push_unavailable"), 503


@bp.route("/key")
@login_required
def key():
    if not push.available():
        return _unavailable()
    # csrf: the service worker re-subscribes on pushsubscriptionchange and has no
    # page to read the meta tag from. Same-origin JSON, so no wider exposure.
    return jsonify(ok=True, key=push.vapid_keys()["public"], csrf=get_token())


@bp.route("/subscribe", methods=["POST"])
@login_required
def subscribe():
    if not push.available():
        return _unavailable()
    if request.content_length and request.content_length > 4096:
        return jsonify(ok=False, error="invalid"), 400
    parsed = push.validate_subscription(request.get_json(silent=True))
    if not parsed:
        return jsonify(ok=False, error="invalid"), 400
    push.note_origin(request.url_root)
    conn = get_db()
    try:
        # remembered so sign-out can unbind this device (auth.logout)
        session["push_sid"] = push.subscribe(conn, current_user()["username"], *parsed,
                                             user_agent=request.headers.get("User-Agent", ""))
    finally:
        conn.close()
    return jsonify(ok=True)


@bp.route("/unsubscribe", methods=["POST"])
@login_required
def unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint") if isinstance(data, dict) else None
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 1024:
        return jsonify(ok=False, error="invalid"), 400
    conn = get_db()
    try:
        removed = push.unsubscribe(conn, current_user()["username"], endpoint)
    finally:
        conn.close()
    return jsonify(ok=True, removed=removed)


@bp.route("/test", methods=["POST"])
@login_required
def send_test():
    if not push.available():
        return _unavailable()
    user = current_user()
    results = push.send_test(user["username"], user.get("lang_pref") or "en")
    if not results:
        return jsonify(ok=False, error="no_devices"), 404
    # ok only when a push service accepted it; per-device result + status either way
    if any(r["result"] == "ok" for r in results):
        return jsonify(ok=True, devices=len(results), results=results)
    return jsonify(ok=False, error="delivery_failed", devices=len(results), results=results), 502


def _device(ua):
    """'Edge · Windows' from a User-Agent (enough to tell a person's devices apart)."""
    ua = ua or ""
    app = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung"),
                               ("Firefox/", "Firefox"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"),
                               ("Safari/", "Safari")) if k in ua), "")
    osn = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                               ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux")) if k in ua), "")
    return " · ".join(x for x in (app, osn) if x) or "?"


@bp.route("/devices")
@permission_required("users_view")
def devices():
    """Who will get a notification with the app closed: every active account and
    the devices it registered (owner 2026-12-04: notifications on for everyone)."""
    show = request.args.get("show", "missing")
    q = (request.args.get("q") or "").strip().lower()
    conn = get_db()
    try:
        users = [dict(r) for r in conn.execute(
            "SELECT username, full_name, role FROM users WHERE is_active=1 ORDER BY full_name, username").fetchall()]
        subs = {}
        for r in conn.execute("SELECT username, user_agent, last_ok_at, fail_count, retry_json, created_at "
                              "FROM push_subscriptions ORDER BY id").fetchall():
            d = dict(r)
            d["device"] = _device(d.get("user_agent"))
            subs.setdefault(d["username"], []).append(d)
    finally:
        conn.close()
    on = sum(1 for u in users if subs.get(u["username"]))
    rows = []
    for u in users:
        u["subs"] = subs.get(u["username"], [])
        if show == "missing" and u["subs"] or show == "on" and not u["subs"]:
            continue
        if q and q not in (u["username"] or "").lower() and q not in (u["full_name"] or "").lower():
            continue
        rows.append(u)
    return render_template("push_devices.html", active="admin", rows=rows, total=len(users), on=on,
                           show=show, q=q, worker=push._STATE)

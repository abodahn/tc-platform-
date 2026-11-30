"""
TC Platform — /calls: in-app voice / video calls (rules in app/calls/services.py).

Every route needs a signed-in user; POSTs go through the app-wide CSRF check
(X-CSRF-Token header, or a `_csrf` form field — what the pagehide beacon sends).
TC_CALLS=0 turns every route into a 404. Errors are JSON {ok: false, error}.
"""
from flask import Blueprint, abort, jsonify, render_template, request

from app.auth import current_user, login_required
from app.db import get_db
from app.calls import services as calls
from app.calls.services import CallError

bp = Blueprint("calls", __name__, url_prefix="/calls")

MAX_BODY = calls.PAYLOAD_MAX + 4096


@bp.before_request
def _gate():
    if not calls.enabled():
        abort(404)
    me = current_user()
    if me and not calls.allowed(me):   # pilot: not on calls yet (anonymous -> login_required)
        abort(404)
    if request.content_length and request.content_length > MAX_BODY:
        return jsonify(ok=False, error="too_large"), 413


@bp.errorhandler(CallError)
def _call_error(exc):
    return jsonify(ok=False, error=exc.code), exc.status


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _room(conn, code):
    return calls.room_for_member(conn, code, current_user()["username"])


# ---------------------------------------------------------------- pages
@bp.route("")
@login_required
def history():
    conn = get_db()
    try:
        data = calls.history(conn, current_user()["username"])
    finally:
        conn.close()
    return render_template("calls/history.html", active="calls", **data)


@bp.route("/r/<code>")
@login_required
def room(code):
    conn = get_db()
    try:
        try:
            r, me = _room(conn, code)
        except CallError:
            abort(404)
        calls.opened(conn, r, me)
        view = calls.room_view(conn, r)
    finally:
        conn.close()
    return render_template("calls/room.html", active="calls", room=view, me=me,
                           max_people=calls.MAX_PEOPLE)


# ---------------------------------------------------------------- JSON
@bp.route("/start", methods=["POST"])
@login_required
def start():
    d = _body()
    user = current_user()
    conn = get_db()
    try:
        r, callees = calls.start(conn, user, d.get("to"), d.get("mode") or "video",
                                 d.get("context_kind"), d.get("context_ref"))
    finally:
        conn.close()
    calls.ring_async(r["code"], callees, user["username"], r["mode"])
    return jsonify(ok=True, code=r["code"], url="/calls/r/" + r["code"])


@bp.route("/r/<code>/join", methods=["POST"])
@login_required
def join(code):
    conn = get_db()
    try:
        r, _me = _room(conn, code)
        calls.join(conn, r, current_user())
        return jsonify(ok=True, room=calls.room_view(conn, calls.get_room(conn, code)))
    finally:
        conn.close()


@bp.route("/r/<code>/leave", methods=["POST"])
@login_required
def leave(code):
    conn = get_db()
    try:
        r, _me = _room(conn, code)
        calls.leave(conn, r, current_user())
    finally:
        conn.close()
    return jsonify(ok=True)


@bp.route("/r/<code>/stats", methods=["POST"])
@login_required
def stats(code):
    """Connection quality from the browser (candidate types, RTT, bitrate, loss),
    written to the server log so a bad call can be diagnosed afterwards."""
    conn = get_db()
    try:
        r, _me = _room(conn, code)
    finally:
        conn.close()
    calls.log_stats(r["code"], current_user()["username"], _body())
    return jsonify(ok=True)


@bp.route("/r/<code>/decline", methods=["POST"])
@login_required
def decline(code):
    conn = get_db()
    try:
        r, _me = _room(conn, code)
        calls.decline(conn, r, current_user())
    finally:
        conn.close()
    return jsonify(ok=True)


@bp.route("/r/<code>/invite", methods=["POST"])
@login_required
def invite(code):
    user = current_user()
    conn = get_db()
    try:
        r, _me = _room(conn, code)
        rung = calls.invite(conn, r, user, _body().get("to"))
    finally:
        conn.close()
    calls.ring_async(r["code"], rung, user["username"], r["mode"])
    return jsonify(ok=True, invited=rung)


@bp.route("/r/<code>/signal", methods=["POST"])
@login_required
def signal(code):
    d = _body()
    conn = get_db()
    try:
        r, _me = _room(conn, code)
        sid = calls.signal(conn, r, current_user(), d.get("to"), d.get("kind"), d.get("payload"))
    finally:
        conn.close()
    return jsonify(ok=True, id=sid)


@bp.route("/r/<code>/poll")
@login_required
def poll(code):
    after = request.args.get("after", "0")
    conn = get_db()
    try:
        r, _me = _room(conn, code)
        out = calls.poll(conn, r, current_user(), int(after) if after.isdigit() else 0)
    finally:
        conn.close()
    return jsonify(ok=True, **out)


@bp.route("/ring")
@login_required
def ring():
    calls.saw_app(current_user()["username"])
    conn = get_db()
    try:
        return jsonify(ok=True, calls=calls.ring(conn, current_user()))
    finally:
        conn.close()


@bp.route("/ice")
@login_required
def ice():
    resp = jsonify(ok=True, iceServers=calls.ice_servers())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/people")
@login_required
def people():
    conn = get_db()
    try:
        return jsonify(ok=True, people=calls.people(conn, current_user(), request.args.get("q")))
    finally:
        conn.close()


# ---------------------------------------------------------------- template helpers
# The "Call ..." buttons on other pages (PR detail, maintenance ticket) ask these
# who can be called: an active user who is not me. Silent (None / []) when calls
# are off, nobody signed in, or the value names nobody for sure.
def _me():
    try:
        return (current_user() or {}).get("username")
    except Exception:
        return None


@bp.app_template_global()
def call_target(value=None, user_id=None):
    """{'username', 'name'} for a user id, a username, or a full name that only one
    active user has (ticket fields hold names, not usernames)."""
    me = _me()
    if not me or not calls.enabled() or not (value or user_id):
        return None
    conn = get_db()
    try:
        rows = []
        if user_id:
            rows = conn.execute("SELECT * FROM users WHERE id=? AND is_active=1",
                                (user_id,)).fetchall()
        v = str(value or "").strip()
        if not rows and v:
            rows = conn.execute("SELECT * FROM users WHERE username=? AND is_active=1",
                                (v,)).fetchall()
            if not rows:
                rows = conn.execute("SELECT * FROM users WHERE full_name=? AND "
                                    "is_active=1 LIMIT 2", (v,)).fetchall()
    finally:
        conn.close()
    if len(rows) != 1 or rows[0]["username"] == me or not calls.allowed(dict(rows[0])):
        return None
    return {"username": rows[0]["username"], "name": rows[0]["full_name"] or rows[0]["username"]}


@bp.app_template_global()
def call_pr_targets(pr, limit=8):
    """Who a purchase request is waiting for (the people who may sign the current
    rung, or the requester when it is with them), as [{'username', 'name'}]."""
    me = _me()
    if not me or not calls.enabled() or not pr:
        return []
    try:
        from app.approvals import services as asvc
        users = (asvc.waiting_on([pr]).get(pr["id"]) or {}).get("users") or []
    except Exception:
        return []
    users = [u for u in users if u and u != me][:limit]
    if not users:
        return []
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM users WHERE is_active=1 AND username IN (%s) "
                            "ORDER BY full_name, username" % ",".join("?" * len(users)),
                            tuple(users)).fetchall()
    finally:
        conn.close()
    return [{"username": r["username"], "name": r["full_name"] or r["username"]} for r in rows
            if calls.allowed(dict(r))]

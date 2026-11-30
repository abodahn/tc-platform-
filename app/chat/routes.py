"""
TC Platform — /chat: in-app messages (rules in app/chat/services.py).

Every route needs a signed-in user; POSTs go through the app-wide CSRF check
(X-CSRF-Token header). TC_CHAT=0 turns every route into a 404. JSON errors are
{ok: false, error}.
"""
import base64
import io

from flask import Blueprint, abort, jsonify, make_response, render_template, request, send_file, session

from app.auth import current_user, login_required
from app.chat import services as chat
from app.chat.services import ChatError
from app.db import get_db

bp = Blueprint("chat", __name__, url_prefix="/chat")

MAX_BODY = 64 * 1024
UPLOAD_BODY = chat.FILE_MAX + chat.THUMB_MAX + 64 * 1024   # one file + its thumbnail + form fields


@bp.before_request
def _gate():
    if not chat.enabled():
        abort(404)
    cap = UPLOAD_BODY if request.endpoint == "chat.upload" else MAX_BODY
    if request.content_length and request.content_length > cap:
        return jsonify(ok=False, error="too_large"), 413


@bp.errorhandler(ChatError)
def _chat_error(exc):
    return jsonify(ok=False, error=exc.code), exc.status


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _me():
    return current_user()["username"]


def _calls_ok(user):
    try:
        from app.calls.services import allowed
        return allowed(user)
    except Exception:  # noqa: BLE001
        return False


def _callable(conn, names):
    try:
        from app.calls.services import _active_users
        return _active_users(conn, names) == set(names)
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- pages
@bp.route("")
@login_required
def inbox():
    conn = get_db()
    try:
        threads = chat.inbox(conn, _me())
    finally:
        conn.close()
    from app.timefmt import now_local
    return render_template("chat/inbox.html", active="chat", threads=threads,
                           today=now_local().strftime("%Y-%m-%d"))


@bp.route("/t/<int:tid>")
@login_required
def thread(tid):
    user = current_user()
    conn = get_db()
    try:
        try:
            t, me = chat.thread_for_member(conn, tid, user["username"])
        except ChatError:
            abort(404)
        chat.opened(conn, t, me)
        # the cursor before the chips: a reaction made while the page renders comes again by poll, never lost
        rx = chat.rx_now(conn, tid)
        first = chat.page(conn, t, user["username"])
        view = next((x for x in chat.inbox(conn, user["username"], 300) if x["id"] == tid), None)
        others = (view or {}).get("others") or []
        names = [o["username"] for o in others]
        # call buttons only when everyone else here can take a call (else /calls/start says unknown_user)
        can_call = _calls_ok(user) and 0 < len(names) <= 3 and _callable(conn, names)
        reads = chat.reads(conn, tid, user["username"])
    finally:
        conn.close()
    from datetime import timedelta
    from app.timefmt import now_local
    today = now_local()
    data = {"id": tid, "kind": t["kind"], "me": user["username"], "more": first["more"],
            "messages": first["messages"], "creator": t["created_by"] == user["username"],
            "members": [user["username"]] + [o["username"] for o in others],
            "names": {o["username"]: o["name"] for o in others}, "reads": reads,
            "files": chat.files_enabled(),
            "emoji": list(chat.REACTIONS), "rx": rx, "muted": chat.muted_view(me.get("muted_until")),
            "today": today.strftime("%Y-%m-%d"),
            "yesterday": (today - timedelta(days=1)).strftime("%Y-%m-%d")}
    return render_template("chat/thread.html", active="chat", t=t, view=view or {"title": "—"},
                           others=others, data=data, can_call=can_call, muted=data["muted"])


# ---------------------------------------------------------------- JSON
@bp.route("/start", methods=["POST"])
@login_required
def start():
    d = _body()
    conn = get_db()
    try:
        t = chat.start(conn, current_user(), d.get("to"), d.get("title"))
    finally:
        conn.close()
    return jsonify(ok=True, id=t["id"], url="/chat/t/%d" % t["id"])


def _id_arg(s):
    """A message / reaction id from the query string, else None. ASCII digits only
    (str.isdigit() takes '²', which int() refuses) and short enough for a 64-bit column."""
    return int(s) if s.isascii() and s.isdigit() and len(s) < 16 else None


@bp.route("/t/<int:tid>/poll")
@login_required
def poll(tid):
    after = request.args.get("after", "0")
    rx = request.args.get("rx", "")   # absent: a page from before reactions, no reaction changes
    conn = get_db()
    try:
        t, me = chat.thread_for_member(conn, tid, _me())
        out = chat.poll(conn, t, me, _id_arg(after) or 0,
                        visible=request.args.get("v") == "1", rx=_id_arg(rx))
    finally:
        conn.close()
    return jsonify(ok=True, **out)


@bp.route("/t/<int:tid>/older")
@login_required
def older(tid):
    before = request.args.get("before", "")
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())
        out = chat.page(conn, t, _me(), _id_arg(before))
    finally:
        conn.close()
    return jsonify(ok=True, **out)


@bp.route("/t/<int:tid>/send", methods=["POST"])
@login_required
def send(tid):
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())
        d = _body()
        mid, job = chat.send(conn, t, current_user(), d.get("body"), d.get("reply_to"), d.get("mentions"))
        # the new message itself, so the sender's page shows it at once (no wait for a poll)
        msg = chat._view(conn, conn.execute("SELECT * FROM chat_messages WHERE id=?", (mid,)).fetchall(), _me())
    finally:
        conn.close()
    chat.push_async([job])
    return jsonify(ok=True, id=mid, message=msg[0] if msg else None)


@bp.route("/t/<int:tid>/upload", methods=["POST"])
@login_required
def upload(tid):
    """multipart: file, caption, reply_to -> {ok, id, message} (thumbnail + size made here)."""
    if not chat.files_enabled():
        abort(404)
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())   # non-members: 404 before anything else
        f = request.files.get("file")
        if not f:
            raise ChatError("bad_type")
        mid, job = chat.upload(conn, t, current_user(), f.filename, f.read(chat.FILE_MAX + 1),
                               request.form.get("caption"), request.form.get("reply_to"),
                               request.form.getlist("mentions"), voice=request.form.get("voice") == "1",
                               duration=request.form.get("duration"))
        msg = chat._view(conn, conn.execute("SELECT * FROM chat_messages WHERE id=?", (mid,)).fetchall(), _me())
    finally:
        conn.close()
    chat.push_async([job])
    return jsonify(ok=True, id=mid, message=msg[0] if msg else None)


def _file(fid, col="content_b64"):
    conn = get_db()
    try:
        return chat.file_for(conn, fid, _me(), col)
    finally:
        conn.close()


@bp.route("/f/<int:fid>")
@login_required
def file(fid):
    """A chat photo / file through the house viewer rules: ?view=1 the viewer page,
    ?inline=1 raw only for real images / PDFs (never SVG / HTML), else a download.
    A voice message (audio by its bytes) plays inline, with single Range requests
    answered 206 (Safari will not play audio/mp4 without them)."""
    from app.services.file_view import file_response
    f = _file(fid)
    raw = base64.b64decode(f["data"])
    if f["kind"] == "audio" and request.args.get("view") != "1" and request.args.get("download") != "1":
        resp = make_response(raw)
        resp.mimetype = f["content_type"]
        resp = resp.make_conditional(request, accept_ranges=True, complete_length=len(raw))
        resp.headers["Accept-Ranges"] = "bytes"
    else:
        resp = make_response(file_response(raw, f["content_type"], f["filename"]))
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if "no-store" not in (resp.headers.get("Cache-Control") or ""):
        resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/f/<int:fid>/thumb")
@login_required
def thumb(fid):
    from app.services.file_view import sniff
    f = _file(fid, "thumb_b64")
    if f["kind"] != "image":
        abort(404)
    raw = base64.b64decode(f["data"] or _file(fid)["data"])   # no thumbnail: the photo itself (<= 2 MB)
    resp = send_file(io.BytesIO(raw), mimetype=sniff(raw, "", "")[1] or "application/octet-stream")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@bp.route("/t/<int:tid>/typing", methods=["POST"])
@login_required
def typing(tid):
    """{state: 'text' | 'voice' | 'off'} -> {ok}. Memory only: no database write."""
    conn = get_db()
    try:
        chat.thread_for_member(conn, tid, _me())
    finally:
        conn.close()
    chat.typing(tid, _me(), _body().get("state"))
    return jsonify(ok=True)


@bp.route("/t/<int:tid>/m/<int:mid>/delete", methods=["POST"])
@login_required
def delete(tid, mid):
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())
        chat.delete(conn, t, current_user(), mid)
    finally:
        conn.close()
    return jsonify(ok=True)


@bp.route("/t/<int:tid>/m/<int:mid>/react", methods=["POST"])
@login_required
def react(tid, mid):
    """{emoji} -> {ok, reactions} of that message (the same emoji again takes it back)."""
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())
        out = chat.react(conn, t, current_user(), mid, _body().get("emoji"))
    finally:
        conn.close()
    return jsonify(ok=True, reactions=out)


@bp.route("/t/<int:tid>/mute", methods=["POST"])
@login_required
def mute(tid):
    """{for: '8h' | '1w' | 'always' | 'off'} -> {ok, muted: null | 'always' | local end time}."""
    conn = get_db()
    try:
        _t, me = chat.thread_for_member(conn, tid, _me())
        muted = chat.mute(conn, me, _body().get("for"))
    finally:
        conn.close()
    return jsonify(ok=True, muted=muted)


@bp.route("/t/<int:tid>/add", methods=["POST"])
@login_required
def add(tid):
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())
        added = chat.add(conn, t, current_user(), _body().get("to"))
    finally:
        conn.close()
    return jsonify(ok=True, added=added)


@bp.route("/t/<int:tid>/leave", methods=["POST"])
@login_required
def leave(tid):
    conn = get_db()
    try:
        t, _m = chat.thread_for_member(conn, tid, _me())
        chat.leave(conn, t, current_user())
    finally:
        conn.close()
    return jsonify(ok=True, url="/chat")


@bp.route("/unread")
@login_required
def unread():
    conn = get_db()
    try:
        n = chat.unread_total(conn, _me())
    finally:
        conn.close()
    resp = jsonify(ok=True, n=n)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/people")
@login_required
def people():
    conn = get_db()
    try:
        return jsonify(ok=True, people=chat.people(conn, current_user(), request.args.get("q")))
    finally:
        conn.close()


@bp.route("/recent")
@login_required
def recent():
    conn = get_db()
    try:
        rows = chat.inbox(conn, _me(), 8)
    finally:
        conn.close()
    return jsonify(ok=True, chats=[{"id": t["id"], "title": t["title"], "kind": t["kind"]} for t in rows])


def _share_args(d):
    return (d.get("kind"), d.get("id"), d.get("to") or [], d.get("threads") or [])


@bp.route("/share/check", methods=["POST"])
@login_required
def share_check():
    conn = get_db()
    try:
        _rec, targets = chat.share_targets(conn, current_user(), *_share_args(_body()))
    finally:
        conn.close()
    return jsonify(ok=True, targets=[{k: t[k] for k in ("key", "name", "ok", "blocked")} for t in targets])


@bp.route("/share", methods=["POST"])
@login_required
def share():
    d = _body()
    conn = get_db()
    try:
        out, jobs = chat.share(conn, current_user(), *_share_args(d), note=d.get("note"),
                               force=d.get("force") is True)
    finally:
        conn.close()
    chat.push_async(jobs)
    return jsonify(ok=True, **out)


# ---------------------------------------------------------------- template helpers
@bp.app_template_global()
def chat_just_created(kind, rid):
    """True once, on the first view of a record its creator just made (the 'send it
    to someone' prompt). approvals.create sets session['chat_new'] = 'pr:<id>'."""
    key = "%s:%s" % (kind, rid)
    if session.get("chat_new") != key:
        return False
    session.pop("chat_new", None)
    return chat.enabled()

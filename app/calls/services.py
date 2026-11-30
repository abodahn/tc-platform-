"""
TC Platform — in-app voice / video calls: rooms, membership and signalling.

Media goes peer to peer (WebRTC full mesh, max 4 people); the server only
relays the small SDP / ICE messages. Production runs one gunicorn worker with
threads, so there are no websockets: every client polls short HTTP requests and
all state lives in the database (works with any number of workers).

Rules:
  - any active signed-in user calls 1-3 other active users; a room never holds
    more than MAX_PEOPLE invited+joined members (re-inviting someone who left is
    fine within the cap);
  - only members open / poll / signal / join / leave / invite; a member signals
    only another member of the same room; kinds are whitelisted; payload <= 64 KB;
  - poll(after) returns only signals addressed to the caller with id > after
    (and deletes the ones at or below `after`: they were received), the member
    list and room status, and marks the caller online (last_seen);
  - the room ends when nobody joined is online any more, or when one person is
    left alone with nobody still ringing; invites unanswered after RING_SECONDS
    (or whose room ended) become 'missed' and the callee gets a bell row;
  - housekeeping (missed sweep, ending abandoned rooms, deleting old signals)
    runs lazily inside poll / ring / start: no background thread.
"""
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from app.db import get_db, utcnow

log = logging.getLogger("tc.calls")

MAX_PEOPLE = 4
RING_SECONDS = 45
ONLINE_SECONDS = 20
SIGNAL_TTL = 2 * 3600
PAYLOAD_MAX = 64 * 1024
KINDS = frozenset({"offer", "answer", "ice", "bye", "restart"})
MODES = ("video", "audio")
SWEEP_EVERY = 3          # seconds between global sweeps per process (tests set 0)
POLL_BATCH = 200

_TEXT = {
    "missed_title": {"en": "Missed call", "ar": "مكالمة فايتة", "tr": "Cevapsız arama"},
    "missed_body": {"en": "Missed call from %s", "ar": "مكالمة فايتة من %s",
                    "tr": "%s cevapsız arama"},
    "ring_title": {"en": "Incoming call", "ar": "مكالمة جاية", "tr": "Gelen arama"},
    "ring_video": {"en": "%s is calling you (video)", "ar": "%s بيكلمك (فيديو)",
                   "tr": "%s sizi arıyor (görüntülü)"},
    "ring_audio": {"en": "%s is calling you (voice)", "ar": "%s بيكلمك (صوت)",
                   "tr": "%s sizi arıyor (sesli)"},
}


class CallError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def enabled():
    """TC_CALLS=0 switches the whole feature off (nav hidden, routes 404)."""
    return (os.getenv("TC_CALLS") or "1").strip() != "0"


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _lang(code):
    return code if code in ("en", "ar", "tr") else "en"


def _names(conn, usernames):
    usernames = sorted(set(u for u in usernames if u))
    if not usernames:
        return {}
    rows = conn.execute("SELECT username, full_name FROM users WHERE username IN (%s)"
                        % ",".join("?" * len(usernames)), tuple(usernames)).fetchall()
    out = {u: u for u in usernames}
    out.update({r["username"]: (r["full_name"] or r["username"]) for r in rows})
    return out


def _active_users(conn, usernames):
    if not usernames:
        return set()
    rows = conn.execute("SELECT username FROM users WHERE is_active=1 AND username IN (%s)"
                        % ",".join("?" * len(usernames)), tuple(usernames)).fetchall()
    return {r["username"] for r in rows}


def _clean_targets(conn, me, to):
    """A list of distinct active usernames other than me, else CallError."""
    if not isinstance(to, list) or not all(isinstance(u, str) for u in to):
        raise CallError("invalid")
    names = []
    for u in (x.strip() for x in to):
        if u and u != me and u not in names:
            names.append(u)
    if not names:
        raise CallError("no_one")
    if len(names) > MAX_PEOPLE - 1:
        raise CallError("too_many", 409)
    if _active_users(conn, names) != set(names):
        raise CallError("unknown_user")
    return names


def _ctx(value, n):
    value = " ".join(str(value or "").split())
    return value[:n] or None


# --------------------------------------------------------------------------
# rooms + members
# --------------------------------------------------------------------------
def get_room(conn, code):
    if not isinstance(code, str) or not code or len(code) > 40:
        return None
    row = conn.execute("SELECT * FROM call_rooms WHERE code=?", (code,)).fetchone()
    return dict(row) if row else None


def get_member(conn, room_id, username):
    row = conn.execute("SELECT * FROM call_members WHERE room_id=? AND username=?",
                       (room_id, username)).fetchone()
    return dict(row) if row else None


def room_for_member(conn, code, username):
    """(room, member) when `username` belongs to the room, else CallError 404 —
    a non-member cannot even learn the room exists."""
    room = get_room(conn, code)
    member = get_member(conn, room["id"], username) if room else None
    if not member:
        raise CallError("not_found", 404)
    return room, member


def start(conn, user, to, mode="video", context_kind=None, context_ref=None, context_label=None):
    """Create a room: me joined, the others ringing. Returns (room, [callees])."""
    me = user["username"]
    if mode not in MODES:
        raise CallError("invalid")
    sweep(conn)
    names = _clean_targets(conn, me, to)
    now = utcnow()
    code = secrets.token_urlsafe(12)
    cur = conn.execute(
        "INSERT INTO call_rooms (code, created_by, mode, context_kind, context_ref, context_label, "
        "status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (code, me, mode, _ctx(context_kind, 40), _ctx(context_ref, 60), _ctx(context_label, 120),
         "ringing", now))
    rid = cur.lastrowid
    conn.execute("INSERT INTO call_members (room_id, username, invited_by, state, invited_at, "
                 "joined_at, last_seen) VALUES (?,?,?,?,?,?,?)",
                 (rid, me, me, "joined", now, now, now))
    for u in names:
        conn.execute("INSERT INTO call_members (room_id, username, invited_by, state, invited_at) "
                     "VALUES (?,?,?,?,?)", (rid, u, me, "invited", now))
    conn.commit()
    return get_room(conn, code), names


def invite(conn, room, user, to):
    """Add people to a live room within the cap. Returns the usernames rung."""
    if room["status"] == "ended":
        raise CallError("ended", 409)
    me = user["username"]
    names = _clean_targets(conn, me, to)
    rows = {r["username"]: r["state"] for r in conn.execute(
        "SELECT username, state FROM call_members WHERE room_id=?", (room["id"],)).fetchall()}
    live = {u for u, s in rows.items() if s in ("invited", "joined")}
    new = [u for u in names if u not in live]
    if len(live) + len(new) > MAX_PEOPLE:
        raise CallError("full", 409)
    now = utcnow()
    for u in new:
        if u in rows:   # left / declined / missed earlier: ring again
            conn.execute("UPDATE call_members SET state='invited', invited_by=?, invited_at=?, "
                         "left_at=NULL WHERE room_id=? AND username=?", (me, now, room["id"], u))
        else:
            conn.execute("INSERT INTO call_members (room_id, username, invited_by, state, invited_at) "
                         "VALUES (?,?,?,?,?)", (room["id"], u, me, "invited", now))
    conn.commit()
    return new


def join(conn, room, user):
    """Idempotent (a page reload re-joins). The second person joining starts the call."""
    if room["status"] == "ended":
        raise CallError("ended", 409)
    now = utcnow()
    conn.execute("UPDATE call_members SET state='joined', joined_at=COALESCE(joined_at, ?), "
                 "left_at=NULL, last_seen=? WHERE room_id=? AND username=?",
                 (now, now, room["id"], user["username"]))
    n = conn.execute("SELECT COUNT(*) AS c FROM call_members WHERE room_id=? AND state='joined'",
                     (room["id"],)).fetchone()["c"]
    if n >= 2:
        conn.execute("UPDATE call_rooms SET status='active', started_at=COALESCE(started_at, ?) "
                     "WHERE id=? AND status<>'ended'", (now, room["id"]))
    conn.commit()


def leave(conn, room, user):
    conn.execute("UPDATE call_members SET state='left', left_at=? WHERE room_id=? AND username=? "
                 "AND state='joined'", (utcnow(), room["id"], user["username"]))
    _maybe_end(conn, room["id"])
    conn.commit()


def decline(conn, room, user):
    conn.execute("UPDATE call_members SET state='declined', left_at=? WHERE room_id=? AND "
                 "username=? AND state='invited'", (utcnow(), room["id"], user["username"]))
    _maybe_end(conn, room["id"])
    conn.commit()


def _maybe_end(conn, room_id):
    """End the room when nobody joined is online, or one person is alone with
    nobody still ringing. Caller commits. Returns True when it ended it."""
    seen = _ago(ONLINE_SECONDS)
    online = conn.execute("SELECT COUNT(*) AS c FROM call_members WHERE room_id=? AND "
                          "state='joined' AND last_seen>=?", (room_id, seen)).fetchone()["c"]
    ringing = conn.execute("SELECT COUNT(*) AS c FROM call_members WHERE room_id=? AND "
                           "state='invited'", (room_id,)).fetchone()["c"]
    if online >= 2 or (online == 1 and ringing):
        return False
    now = utcnow()
    cur = conn.execute("UPDATE call_rooms SET status='ended', ended_at=? WHERE id=? AND "
                       "status<>'ended'", (now, room_id))
    if not (cur.rowcount or 0):
        return False
    conn.execute("UPDATE call_members SET state='left', left_at=COALESCE(left_at, ?) "
                 "WHERE room_id=? AND state='joined'", (now, room_id))
    conn.execute("DELETE FROM call_signals WHERE room_id=?", (room_id,))
    _miss(conn, "room_id=? AND state='invited'", (room_id,))
    return True


def _miss(conn, where, params):
    """Invites matching `where` become 'missed'; each callee gets one bell row.
    The per-row conditional UPDATE makes concurrent sweeps notify only once."""
    rows = [dict(r) for r in conn.execute(
        "SELECT m.id, m.username, m.invited_by, m.room_id FROM call_members m WHERE " + where,
        params).fetchall()]
    if not rows:
        return 0
    now = utcnow()
    names = _names(conn, [r["invited_by"] for r in rows])
    langs = {r["username"]: r["lang_pref"] for r in conn.execute(
        "SELECT username, lang_pref FROM users WHERE username IN (%s)"
        % ",".join("?" * len(rows)), tuple(r["username"] for r in rows)).fetchall()}
    n = 0
    for r in rows:
        cur = conn.execute("UPDATE call_members SET state='missed' WHERE id=? AND state='invited'",
                           (r["id"],))
        if not (cur.rowcount or 0):
            continue
        lang = _lang(langs.get(r["username"]))
        conn.execute(
            "INSERT INTO notifications (severity, module, title, message, target_user, link, "
            "created_at) VALUES (?,?,?,?,?,?,?)",
            ("warning", "calls", _TEXT["missed_title"][lang],
             _TEXT["missed_body"][lang] % names.get(r["invited_by"], r["invited_by"]),
             r["username"], "/calls", now))
        n += 1
    return n


_SWEPT = {"at": 0.0}
_SWEEP_LOCK = threading.Lock()


def sweep(conn, force=False):
    """Lazy housekeeping, at most once per SWEEP_EVERY seconds per process."""
    with _SWEEP_LOCK:
        if not force and time.monotonic() - _SWEPT["at"] < SWEEP_EVERY:
            return
        _SWEPT["at"] = time.monotonic()
    for r in conn.execute("SELECT id FROM call_rooms WHERE status<>'ended'").fetchall():
        _maybe_end(conn, r["id"])
    _miss(conn, "m.state='invited' AND m.invited_at<?", (_ago(RING_SECONDS),))
    conn.execute("DELETE FROM call_signals WHERE created_at<?", (_ago(SIGNAL_TTL),))
    conn.commit()


# --------------------------------------------------------------------------
# signalling
# --------------------------------------------------------------------------
def signal(conn, room, user, to, kind, payload):
    if room["status"] == "ended":
        raise CallError("ended", 409)
    if kind not in KINDS:
        raise CallError("bad_kind")
    if not isinstance(to, str) or to == user["username"] or not get_member(conn, room["id"], to):
        raise CallError("bad_target")
    if not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > PAYLOAD_MAX:
        raise CallError("too_large", 413)
    cur = conn.execute("INSERT INTO call_signals (room_id, from_user, to_user, kind, payload, "
                       "created_at) VALUES (?,?,?,?,?,?)",
                       (room["id"], user["username"], to, kind, payload, utcnow()))
    conn.commit()
    return cur.lastrowid


def members(conn, room_id):
    seen = _ago(ONLINE_SECONDS)
    rows = [dict(r) for r in conn.execute(
        "SELECT username, state, last_seen, invited_by FROM call_members WHERE room_id=? "
        "ORDER BY id", (room_id,)).fetchall()]
    names = _names(conn, [r["username"] for r in rows])
    return [{"username": r["username"], "name": names.get(r["username"], r["username"]),
             "state": r["state"],
             "online": r["state"] == "joined" and (r["last_seen"] or "") >= seen}
            for r in rows]


def room_view(conn, room):
    return {"code": room["code"], "status": room["status"], "mode": room["mode"],
            "created_by": room["created_by"], "started_at": room["started_at"],
            "ended_at": room["ended_at"],
            "context": {"kind": room["context_kind"], "ref": room["context_ref"],
                        "label": room["context_label"]},
            "members": members(conn, room["id"])}


def poll(conn, room, user, after=0):
    me = user["username"]
    after = max(0, int(after or 0))
    conn.execute("UPDATE call_members SET last_seen=? WHERE room_id=? AND username=?",
                 (utcnow(), room["id"], me))
    if after:   # everything up to `after` reached this client: drop it
        conn.execute("DELETE FROM call_signals WHERE room_id=? AND to_user=? AND id<=?",
                     (room["id"], me, after))
    conn.commit()
    sweep(conn)
    room = get_room(conn, room["code"])
    sigs = [{"id": r["id"], "from": r["from_user"], "kind": r["kind"], "payload": r["payload"]}
            for r in conn.execute(
                "SELECT id, from_user, kind, payload FROM call_signals WHERE room_id=? AND "
                "to_user=? AND id>? ORDER BY id LIMIT %d" % POLL_BATCH,
                (room["id"], me, after)).fetchall()]
    conn.commit()
    out = room_view(conn, room)
    out.update(signals=sigs, last_id=sigs[-1]["id"] if sigs else after)
    return out


# --------------------------------------------------------------------------
# ring list, people, history
# --------------------------------------------------------------------------
def ring(conn, user):
    """My live invites: still ringing, room not ended, younger than RING_SECONDS."""
    sweep(conn)
    rows = [dict(r) for r in conn.execute(
        "SELECT r.id, r.code, r.mode, r.context_kind, r.context_ref, r.context_label, "
        "m.invited_by, m.invited_at FROM call_members m JOIN call_rooms r ON r.id=m.room_id "
        "WHERE m.username=? AND m.state='invited' AND r.status<>'ended' AND m.invited_at>=? "
        "ORDER BY m.invited_at DESC", (user["username"], _ago(RING_SECONDS))).fetchall()]
    names = _names(conn, [r["invited_by"] for r in rows])
    out = []
    for r in rows:
        others = [m["name"] for m in members(conn, r["id"])
                  if m["username"] not in (user["username"], r["invited_by"])
                  and m["state"] in ("invited", "joined")]
        out.append({"code": r["code"], "url": "/calls/r/" + r["code"], "mode": r["mode"],
                    "from": r["invited_by"], "from_name": names.get(r["invited_by"], r["invited_by"]),
                    "others": others, "invited_at": r["invited_at"],
                    "context": {"kind": r["context_kind"], "ref": r["context_ref"],
                                "label": r["context_label"]}})
    return out


def people(conn, user, q, limit=10):
    q = "".join(c for c in str(q or "") if c not in "%_\\").strip().lower()[:60]
    if not q:
        return []
    like = "%" + q + "%"
    rows = conn.execute(
        "SELECT username, full_name FROM users WHERE is_active=1 AND username<>? AND "
        "(LOWER(username) LIKE ? OR LOWER(COALESCE(full_name,'')) LIKE ?) "
        "ORDER BY full_name, username LIMIT %d" % int(limit),
        (user["username"], like, like)).fetchall()
    return [{"username": r["username"], "name": r["full_name"] or r["username"]} for r in rows]


def _calls_query(conn, username, where="", params=(), limit=50):
    rows = [dict(r) for r in conn.execute(
        "SELECT r.id, r.code, r.mode, r.status, r.created_by, r.context_kind, r.context_ref, "
        "r.context_label, r.created_at, r.started_at, r.ended_at, m.state AS my_state "
        "FROM call_members m JOIN call_rooms r ON r.id=m.room_id WHERE m.username=?" + where +
        " ORDER BY r.id DESC LIMIT %d" % int(limit), (username, *params)).fetchall()]
    if not rows:
        return rows
    ids = [r["id"] for r in rows]
    mem = {}
    for m in conn.execute("SELECT room_id, username FROM call_members WHERE room_id IN (%s) "
                          "ORDER BY id" % ",".join("?" * len(ids)), tuple(ids)).fetchall():
        mem.setdefault(m["room_id"], []).append(m["username"])
    names = _names(conn, [u for us in mem.values() for u in us])
    for r in rows:
        r["with"] = [{"username": u, "name": names.get(u, u)}
                     for u in mem.get(r["id"], []) if u != username]
        r["incoming"] = r["created_by"] != username
        r["seconds"] = _seconds(r["started_at"], r["ended_at"])
    return rows


def _seconds(a, b):
    try:
        f = "%Y-%m-%d %H:%M:%S"
        return max(0, int((datetime.strptime(b[:19], f) - datetime.strptime(a[:19], f)).total_seconds()))
    except (TypeError, ValueError):
        return None


def missed_for(conn, username, days=7, limit=10):
    return _calls_query(conn, username, " AND m.state='missed' AND r.created_at>=?",
                        (_ago(days * 86400),), limit)


def history(conn, username, limit=50):
    """{'missed': recent missed calls (7 days), 'calls': everything, newest first}."""
    sweep(conn)
    return {"missed": missed_for(conn, username), "calls": _calls_query(conn, username, limit=limit)}


def ice_servers():
    servers = [{"urls": ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"]}]
    urls = [u.strip() for u in (os.getenv("TC_TURN_URLS") or "").split(",") if u.strip()]
    if urls:
        turn = {"urls": urls}
        if os.getenv("TC_TURN_USERNAME"):
            turn["username"] = os.getenv("TC_TURN_USERNAME")
        if os.getenv("TC_TURN_CREDENTIAL"):
            turn["credential"] = os.getenv("TC_TURN_CREDENTIAL")
        servers.append(turn)
    return servers


# --------------------------------------------------------------------------
# ringing push (Web Push to the callees' devices)
# --------------------------------------------------------------------------
def ring_push(code, usernames, caller, mode):
    """Push 'incoming call' to every device of each callee. Own DB connection;
    best-effort: never raises."""
    try:
        from app.services import push
        if not usernames or not push.available():
            return 0
        conn = get_db()
        try:
            subs = [dict(r) for r in conn.execute(
                "SELECT s.*, u.lang_pref FROM push_subscriptions s JOIN users u ON "
                "u.username=s.username WHERE u.is_active=1 AND s.username IN (%s)"
                % ",".join("?" * len(usernames)), tuple(usernames)).fetchall()]
            if not subs:
                return 0
            name = _names(conn, [caller]).get(caller, caller)
            keys = push.vapid_keys(conn)
            conn.commit()   # no read transaction held during the network sends
            results = []
            for s in subs:
                lang = _lang(s.get("lang_pref"))
                payload = {"title": _TEXT["ring_title"][lang],
                           "body": _TEXT["ring_" + mode][lang] % name,
                           "url": "/calls/r/" + code, "tag": "tc-call-" + code, "kind": "call"}
                results.append((s["id"], push.deliver(s, payload, keys)))
            for sid, res in results:
                push._record(conn, sid, res)
            conn.commit()
            return len(results)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — ringing must never break a call
        log.warning("call ring push failed: %s", type(exc).__name__)
        return 0


def ring_async(code, usernames, caller, mode):
    t = threading.Thread(target=ring_push, args=(code, list(usernames), caller, mode),
                         name="tc-call-ring", daemon=True)
    t.start()
    return t

"""In-app calls: rooms, membership, signalling, ringing.

    PYTHONIOENCODING=utf-8 python -m app.calls.tests_calls

Throwaway SQLite DB + Flask test client; the Web Push send is mocked (nothing
leaves this machine). Proves: login + CSRF on every route; start validation and
the 4-person cap (re-invite within the cap); non-members get 404 everywhere;
signals only to members, kind whitelist, 64 KB cap; poll(after) isolation
between users and ack-deletion; join starts the call; ring list; the missed
sweep writes exactly one bell row (visible to a procurement-only reader); the
room ends when everyone leaves or goes offline and leftover invites become
missed; ICE servers with/without TURN env; people search excludes self and
inactive; the ring push carries kind 'call'; TC_CALLS=0 hides the nav and 404s.
Review fixes: the server names the context (only records the caller can open,
number only); only joined members signal each other ('bye' to anyone); pending
signal caps (429) and the poll byte budget; a left / declined member cannot
rejoin a full room; opening the room restarts the ring clock; ringing is
throttled per caller; a scope-locked (itsm_user) account can use calls.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

OK = [True]


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra else ""))


SENT = []


def fake_webpush(subscription_info, data=None, **kw):
    SENT.append((subscription_info["endpoint"], json.loads(data)))
    return type("R", (), {"status_code": 201})()


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ.pop("DATABASE_URL", None)
    os.environ["TC_CALLS"] = "all"   # these suites test the open feature; pilot gating has its own section
    for k in ("TC_TURN_URLS", "TC_TURN_USERNAME", "TC_TURN_CREDENTIAL"):
        os.environ.pop(k, None)
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="calls_"), "c.db")
    try:
        import pywebpush
        pywebpush.webpush = fake_webpush
        have_push = True
    except Exception:
        have_push = False
    from app import create_app
    from app.db import get_db, utcnow
    from app.calls import services as calls
    calls.SWEEP_EVERY = 0

    app = create_app()
    app.testing = True

    conn = get_db()
    for name, active in (("alice", 1), ("bob", 1), ("carol", 1), ("dave", 1), ("erin", 1),
                         ("frank", 1), ("zed", 0), ("ivan", 1)):
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, "
                     "created_at, is_active) VALUES (?,?,?,?,?,?,?)",
                     (name, "x", name.title() + " Test", "itsm_user" if name == "ivan" else "normal_user",
                      "en", utcnow(), active))
    conn.execute("INSERT INTO pr_requests (pr_no, title, requester, status) VALUES (?,?,?,?)",
                 ("PR-7", "Secret title", "alice", "submitted"))
    conn.execute("INSERT INTO push_subscriptions (username, endpoint, p256dh, auth, created_at, "
                 "fail_count, since_id) VALUES (?,?,?,?,?,0,0)",
                 ("bob", "https://push.example.test/bob", "B" * 87, "A" * 22, utcnow()))
    conn.commit()
    ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    conn.close()

    def client_for(username):
        c = app.test_client()
        with c.session_transaction() as s:
            if username:
                s["uid"] = ids[username]
                s["ep"] = 0
            s["_csrf_token"] = "tok"
        return c

    H = {"X-CSRF-Token": "tok"}

    def q(sql, *p):
        c = get_db()
        try:
            return [dict(r) for r in c.execute(sql, p).fetchall()]
        finally:
            c.close()

    def x(sql, *p):
        c = get_db()
        try:
            c.execute(sql, p)
            c.commit()
        finally:
            c.close()

    def state(code, user):
        return q("SELECT m.state FROM call_members m JOIN call_rooms r ON r.id=m.room_id "
                 "WHERE r.code=? AND m.username=?", code, user)[0]["state"]

    A, B, C, D, E, F, I = (client_for(u) for u in ("alice", "bob", "carol", "dave", "erin", "frank", "ivan"))

    print("\n--- 1. login + CSRF ------------------------------------------------")
    anon = client_for(None)
    chk("GET /calls needs a login", anon.get("/calls").status_code == 302)
    chk("GET /calls/ring needs a login", anon.get("/calls/ring").status_code == 302)
    chk("POST /calls/start without CSRF -> 400",
        A.post("/calls/start", json={"to": ["bob"], "mode": "video"}).status_code == 400)

    print("\n--- 2. start -------------------------------------------------------")
    for label, body, code in (("empty list", {"to": []}, 400), ("self only", {"to": ["alice"]}, 400),
                              ("not a list", {"to": "bob"}, 400),
                              ("4 callees (5 people)", {"to": ["bob", "carol", "dave", "erin"]}, 409),
                              ("inactive user", {"to": ["zed"]}, 400),
                              ("unknown user", {"to": ["nobody"]}, 400),
                              ("bad mode", {"to": ["bob"], "mode": "fax"}, 400)):
        r = A.post("/calls/start", json=body, headers=H)
        chk("start refuses " + label, r.status_code == code, (r.status_code, r.get_json()))
    SENT.clear()
    r = A.post("/calls/start", headers=H, json={
        "to": ["bob"], "mode": "video", "context_kind": "pr", "context_ref": "PR-7",
        "context_label": "Purchase request PR-7"})
    j = r.get_json()
    chk("start returns code + url", r.status_code == 200 and j["url"] == "/calls/r/" + j["code"], j)
    code = j["code"]
    room = q("SELECT * FROM call_rooms WHERE code=?", code)[0]
    chk("room is ringing with its context", room["status"] == "ringing"
        and room["context_ref"] == "PR-7" and room["mode"] == "video")
    chk("context label is the PR number, never the client's text or the title",
        room["context_label"] == "PR-7", room["context_label"])
    r = A.post("/calls/start", headers=H, json={"to": ["carol"], "context_kind": "pr",
                                                "context_ref": "PR-404", "context_label": "CEO approval now"})
    r4 = q("SELECT * FROM call_rooms WHERE code=?", r.get_json()["code"])[0]
    chk("context of a record that does not exist is dropped",
        r4["context_kind"] is None and r4["context_label"] is None, r4)
    x("UPDATE call_rooms SET status='ended' WHERE id=?", r4["id"])
    x("UPDATE call_members SET state='left' WHERE room_id=?", r4["id"])
    chk("caller joined, callee invited", state(code, "alice") == "joined" and state(code, "bob") == "invited")
    if have_push:
        for _ in range(50):
            if SENT:
                break
            time.sleep(0.05)
        p = SENT[0][1] if SENT else {}
        chk("ring push sent to the callee's device with kind 'call'",
            SENT and SENT[0][0].endswith("/bob") and p.get("kind") == "call"
            and p.get("url") == "/calls/r/" + code and p.get("tag") == "tc-call-" + code, SENT)
    else:
        print("  SKIP  pywebpush not installed: ring push not exercised")

    print("\n--- 3. membership --------------------------------------------------")
    chk("non-member: room page 404", C.get("/calls/r/" + code).status_code == 404)
    chk("non-member: poll 404", C.get("/calls/r/%s/poll" % code).status_code == 404)
    chk("non-member: join 404", C.post("/calls/r/%s/join" % code, headers=H).status_code == 404)
    chk("non-member: signal 404", C.post("/calls/r/%s/signal" % code, headers=H,
                                         json={"to": "bob", "kind": "offer", "payload": "x"}).status_code == 404)
    chk("non-member: invite 404", C.post("/calls/r/%s/invite" % code, headers=H,
                                         json={"to": ["dave"]}).status_code == 404)
    chk("unknown code 404", A.get("/calls/r/nope").status_code == 404)
    chk("member: room page 200", B.get("/calls/r/" + code).status_code == 200)

    print("\n--- 4. ring list ---------------------------------------------------")
    rb = B.get("/calls/ring").get_json()["calls"]
    chk("callee sees the ring with caller name + context",
        len(rb) == 1 and rb[0]["code"] == code and rb[0]["from_name"] == "Alice Test"
        and rb[0]["mode"] == "video" and rb[0]["context"]["ref"] == "PR-7", rb)
    chk("caller has no ring", A.get("/calls/ring").get_json()["calls"] == [])
    chk("outsider has no ring", C.get("/calls/ring").get_json()["calls"] == [])

    print("\n--- 5. signalling --------------------------------------------------")
    sig = "/calls/r/%s/signal" % code
    chk("signal to a still-ringing member refused",
        A.post(sig, headers=H, json={"to": "bob", "kind": "offer", "payload": "x"}).status_code == 400)
    chk("a ringing member cannot signal",
        B.post(sig, headers=H, json={"to": "alice", "kind": "offer", "payload": "x"}).status_code == 409)
    x("UPDATE call_members SET invited_at=? WHERE username='bob'", calls._ago(40))
    B.get("/calls/r/" + code)
    chk("opening the room page restarts the ring clock",
        q("SELECT m.invited_at FROM call_members m JOIN call_rooms r ON r.id=m.room_id "
          "WHERE r.code=? AND m.username='bob'", code)[0]["invited_at"] >= calls._ago(5))
    j = B.post("/calls/r/%s/join" % code, headers=H).get_json()
    chk("callee joining makes the room active", j["room"]["status"] == "active"
        and q("SELECT started_at FROM call_rooms WHERE code=?", code)[0]["started_at"])
    r = A.post(sig, headers=H, json={"to": "bob", "kind": "offer", "payload": {"sdp": "v=0"}})
    chk("signal to a member ok", r.status_code == 200 and r.get_json()["id"], r.get_json())
    chk("signal without CSRF -> 400",
        A.post(sig, json={"to": "bob", "kind": "offer", "payload": "x"}).status_code == 400)
    chk("signal to a non-member refused",
        A.post(sig, headers=H, json={"to": "carol", "kind": "offer", "payload": "x"}).status_code == 400)
    chk("signal to myself refused",
        A.post(sig, headers=H, json={"to": "alice", "kind": "offer", "payload": "x"}).status_code == 400)
    chk("unknown kind refused",
        A.post(sig, headers=H, json={"to": "bob", "kind": "hack", "payload": "x"}).get_json()["error"]
        == "bad_kind")
    chk("payload over 64 KB refused",
        A.post(sig, headers=H, json={"to": "bob", "kind": "ice",
                                     "payload": "x" * (64 * 1024 + 1)}).status_code == 413)
    chk("payload of exactly 64 KB accepted",
        A.post(sig, headers=H, json={"to": "bob", "kind": "ice",
                                     "payload": "y" * (64 * 1024)}).status_code == 200)

    print("\n--- 6. poll isolation ----------------------------------------------")
    pb = B.get("/calls/r/%s/poll?after=0" % code).get_json()
    kinds = [s["kind"] for s in pb["signals"]]
    chk("callee gets the caller's signals in order", kinds == ["offer", "ice"]
        and pb["signals"][0]["from"] == "alice" and json.loads(pb["signals"][0]["payload"]) == {"sdp": "v=0"}, kinds)
    pa = A.get("/calls/r/%s/poll?after=0" % code).get_json()
    chk("caller does not get signals addressed to the callee", pa["signals"] == [])
    chk("poll returns members, online flag and status",
        pa["status"] == "active" and {m["username"]: m["state"] for m in pa["members"]}
        == {"alice": "joined", "bob": "joined"} and any(m["online"] for m in pa["members"]), pa["members"])
    B.post(sig, headers=H, json={"to": "alice", "kind": "answer", "payload": "a"})
    pa2 = A.get("/calls/r/%s/poll?after=%d" % (code, pa["last_id"])).get_json()
    chk("caller gets the callee's answer only", [s["kind"] for s in pa2["signals"]] == ["answer"])
    pb2 = B.get("/calls/r/%s/poll?after=%d" % (code, pb["last_id"])).get_json()
    chk("after=last_id returns nothing new", pb2["signals"] == [])
    chk("acknowledged signals are deleted",
        q("SELECT COUNT(*) AS c FROM call_signals WHERE to_user='bob'")[0]["c"] == 0)

    print("\n--- 6b. signal limits ----------------------------------------------")
    calls.PENDING_MAX = 2
    try:
        ok2 = all(A.post(sig, headers=H, json={"to": "bob", "kind": "ice", "payload": "p"}).status_code == 200
                  for _ in range(2))
        r = A.post(sig, headers=H, json={"to": "bob", "kind": "ice", "payload": "p"})
        chk("too many undelivered signals -> 429", ok2 and r.status_code == 429
            and r.get_json()["error"] == "slow_down", r.status_code)
    finally:
        calls.PENDING_MAX = 300
    calls.PENDING_BYTES = 100
    try:
        chk("too many undelivered bytes from one sender -> 429",
            A.post(sig, headers=H, json={"to": "bob", "kind": "ice", "payload": "z" * 200}).status_code == 429)
    finally:
        calls.PENDING_BYTES = 2 * 1024 * 1024
    calls.POLL_BYTES = 1
    try:
        p1 = B.get("/calls/r/%s/poll?after=0" % code).get_json()
        p2 = B.get("/calls/r/%s/poll?after=%d" % (code, p1["last_id"])).get_json()
        chk("poll byte budget: one signal per poll, the rest next time",
            len(p1["signals"]) == 1 and len(p2["signals"]) == 1, (p1["signals"], p2["signals"]))
    finally:
        calls.POLL_BYTES = 1024 * 1024
    B.get("/calls/r/%s/poll?after=%d" % (code, p2["last_id"]))

    print("\n--- 7. join + invite cap -------------------------------------------")
    chk("join is idempotent", B.post("/calls/r/%s/join" % code, headers=H).status_code == 200)
    chk("ring gone once joined", B.get("/calls/ring").get_json()["calls"] == [])
    inv = "/calls/r/%s/invite" % code
    r = A.post(inv, headers=H, json={"to": ["carol", "dave"]})
    chk("invite up to 4 people", r.status_code == 200 and r.get_json()["invited"] == ["carol", "dave"])
    r = B.post(inv, headers=H, json={"to": ["erin"]})
    chk("5th person refused (full)", r.status_code == 409 and r.get_json()["error"] == "full")
    chk("re-inviting a live member is not counted twice",
        A.post(inv, headers=H, json={"to": ["carol"]}).get_json()["invited"] == [])
    C.post("/calls/r/%s/decline" % code, headers=H)
    chk("decline", state(code, "carol") == "declined")
    chk("a decliner cannot signal",
        C.post(sig, headers=H, json={"to": "alice", "kind": "offer", "payload": "x"}).status_code == 409)
    chk("a free slot can be filled", A.post(inv, headers=H, json={"to": ["erin"]}).status_code == 200)
    chk("'bye' may reach a member who is not joined",
        A.post(sig, headers=H, json={"to": "erin", "kind": "bye", "payload": ""}).status_code == 200)
    chk("re-inviting the decliner now exceeds the cap",
        A.post(inv, headers=H, json={"to": ["carol"]}).status_code == 409)
    r = C.post("/calls/r/%s/join" % code, headers=H)
    chk("a decliner cannot join a full room", r.status_code == 409 and r.get_json()["error"] == "full"
        and state(code, "carol") == "declined", r.status_code)

    print("\n--- 8. missed sweep -> bell ----------------------------------------")
    x("UPDATE call_members SET invited_at=? WHERE username='dave'", calls._ago(60))
    B.get("/calls/r/%s/poll" % code)
    B.get("/calls/r/%s/poll" % code)
    chk("unanswered invite becomes missed", state(code, "dave") == "missed")
    rows = q("SELECT * FROM notifications WHERE target_user='dave' AND module='calls'")
    chk("exactly one missed-call bell row", len(rows) == 1 and "Alice Test" in rows[0]["message"]
        and rows[0]["link"] == "/calls", rows)
    from app.services.bell_scope import visible_where
    dave = q("SELECT * FROM users WHERE username='dave'")[0]
    vis, params = visible_where(dave)
    chk("procurement-only reader's bell shows it",
        q("SELECT COUNT(*) AS c FROM notifications WHERE id=? AND " + vis, rows[0]["id"], *params)[0]["c"] == 1)
    mw = D.get("/my-work")
    chk("/my-work renders for the missed callee", mw.status_code == 200)
    c2 = get_db()
    try:
        mf = calls.missed_for(c2, "dave")
    finally:
        c2.close()
    chk("missed_for lists it with the caller", len(mf) == 1 and mf[0]["code"] == code
        and {w["username"] for w in mf[0]["with"]} >= {"alice"}, mf)
    hist = D.get("/calls")
    chk("/calls history page renders", hist.status_code == 200)
    chk("ring list empty for a missed invite", D.get("/calls/ring").get_json()["calls"] == [])
    chk("a decliner may come back when there is room",
        C.post("/calls/r/%s/join" % code, headers=H).status_code == 200 and state(code, "carol") == "joined")
    C.post("/calls/r/%s/leave" % code, headers=H)
    A.post(inv, headers=H, json={"to": ["dave"]})   # alice, bob, erin, dave: full again
    r = C.post("/calls/r/%s/join" % code, headers=H)
    chk("a member who left cannot rejoin a full room", r.status_code == 409
        and state(code, "carol") == "left", r.status_code)

    print("\n--- 9. room ends ---------------------------------------------------")
    A.post(sig, headers=H, json={"to": "bob", "kind": "bye", "payload": ""})
    A.post("/calls/r/%s/leave" % code, headers=H)
    chk("caller leaves: room stays live (bob online, erin ringing)",
        q("SELECT status FROM call_rooms WHERE code=?", code)[0]["status"] == "active")
    B.post("/calls/r/%s/leave" % code, headers=H)
    room = q("SELECT * FROM call_rooms WHERE code=?", code)[0]
    chk("everyone left -> ended", room["status"] == "ended" and room["ended_at"])
    chk("leftover invite becomes missed", state(code, "erin") == "missed")
    chk("signals of the ended room are deleted",
        q("SELECT COUNT(*) AS c FROM call_signals WHERE room_id=?", room["id"])[0]["c"] == 0)
    chk("join after end -> 409", B.post("/calls/r/%s/join" % code, headers=H).status_code == 409)
    chk("signal after end -> 409", A.post(sig, headers=H, json={"to": "bob", "kind": "bye",
                                                                "payload": ""}).status_code == 409)
    chk("invite after end -> 409", A.post(inv, headers=H, json={"to": ["frank"]}).status_code == 409)

    # abandoned: both joined, nobody polls for > 20 s
    code2 = A.post("/calls/start", headers=H, json={"to": ["frank"], "mode": "audio"}).get_json()["code"]
    F.post("/calls/r/%s/join" % code2, headers=H)
    x("UPDATE call_members SET last_seen=? WHERE room_id=(SELECT id FROM call_rooms WHERE code=?)",
      calls._ago(30), code2)
    C.get("/calls/ring")   # any lazy sweep
    chk("room with nobody online ends", q("SELECT status FROM call_rooms WHERE code=?",
                                          code2)[0]["status"] == "ended")
    # callee declines a 1:1 call -> caller alone -> ended
    code3 = A.post("/calls/start", headers=H, json={"to": ["frank"]}).get_json()["code"]
    F.post("/calls/r/%s/decline" % code3, headers=H)
    chk("1:1 declined -> ended", q("SELECT status FROM call_rooms WHERE code=?",
                                   code3)[0]["status"] == "ended")
    # old signals are pruned
    x("INSERT INTO call_signals (room_id, from_user, to_user, kind, payload, created_at) "
      "VALUES (999, 'a', 'b', 'ice', '', ?)", calls._ago(3 * 3600))
    C.get("/calls/ring")
    chk("signals older than 2 h deleted",
        q("SELECT COUNT(*) AS c FROM call_signals WHERE room_id=999")[0]["c"] == 0)

    print("\n--- 10. ICE servers ------------------------------------------------")
    ice = A.get("/calls/ice").get_json()["iceServers"]
    chk("STUN only without TURN env", len(ice) == 1 and "stun:stun.l.google.com:19302" in ice[0]["urls"]
        and "stun:stun1.l.google.com:19302" in ice[0]["urls"], ice)
    os.environ.update(TC_TURN_URLS="turn:turn.example.test:3478, turns:turn.example.test:5349",
                      TC_TURN_USERNAME="u1", TC_TURN_CREDENTIAL="c1")
    ice = A.get("/calls/ice").get_json()["iceServers"]
    chk("TURN added from env", len(ice) == 2 and ice[1] == {
        "urls": ["turn:turn.example.test:3478", "turns:turn.example.test:5349"],
        "username": "u1", "credential": "c1"}, ice)
    for k in ("TC_TURN_URLS", "TC_TURN_USERNAME", "TC_TURN_CREDENTIAL"):
        os.environ.pop(k)
    chk("ICE needs a login", anon.get("/calls/ice").status_code == 302)

    print("\n--- 11. people search ----------------------------------------------")
    ppl = [p["username"] for p in A.get("/calls/people?q=e").get_json()["people"]]
    chk("search matches name/username", {"dave", "erin"} <= set(ppl), ppl)
    chk("search excludes self", A.get("/calls/people?q=alice").get_json()["people"] == [])
    chk("search excludes inactive users", A.get("/calls/people?q=zed").get_json()["people"] == [])
    chk("search is case-insensitive", A.get("/calls/people?q=BOB").get_json()["people"][0]["username"] == "bob")
    chk("empty query -> nothing", A.get("/calls/people?q=").get_json()["people"] == [])
    chk("at most 10 results", len(A.get("/calls/people?q=t").get_json()["people"]) <= 10)

    print("\n--- 11b. scope-locked role (itsm_user) ------------------------------")
    r = I.get("/calls/ring")
    chk("itsm_user gets ring JSON, not a redirect", r.status_code == 200 and r.get_json()["ok"], r.status_code)
    code4 = A.post("/calls/start", headers=H, json={"to": ["ivan"], "mode": "audio"}).get_json()["code"]
    chk("itsm_user can open and join a call",
        I.get("/calls/r/" + code4).status_code == 200
        and I.post("/calls/r/%s/join" % code4, headers=H).status_code == 200)

    print("\n--- 11c. ringing throttle ------------------------------------------")
    oks = [D.post("/calls/start", headers=H, json={"to": ["bob", "carol", "erin"]}).status_code
           for _ in range(3)]
    r = D.post("/calls/start", headers=H, json={"to": ["frank", "bob"]})
    chk("more than 10 people rung in a minute -> 429", oks == [200, 200, 200] and r.status_code == 429
        and r.get_json()["error"] == "slow_down", (oks, r.status_code))
    x("UPDATE call_members SET invited_at=? WHERE invited_by='dave' AND username<>'dave'", calls._ago(120))
    chk("a minute later calls go through again",
        D.post("/calls/start", headers=H, json={"to": ["frank"]}).status_code == 200)

    print("\n--- 12. TC_CALLS=0 -------------------------------------------------")
    html = A.get("/my-work").get_data(as_text=True)
    chk("nav item shown when on", 'data-navkey="calls"' in html)
    os.environ["TC_CALLS"] = "0"
    try:
        chk("/calls 404 when off", A.get("/calls").status_code == 404)
        chk("/calls/ring 404 when off", A.get("/calls/ring").status_code == 404)
        chk("/calls/start 404 when off",
            A.post("/calls/start", headers=H, json={"to": ["bob"]}).status_code == 404)
        html = A.get("/my-work").get_data(as_text=True)
        chk("nav item hidden when off", 'data-navkey="calls"' not in html)
    finally:
        os.environ["TC_CALLS"] = "all"

    print("\n--- 13. pilot: only make_calls holders --------------------------------")
    os.environ.pop("TC_CALLS")
    try:
        x("UPDATE users SET extra_perms=? WHERE username='alice'", '["make_calls"]')
        x("UPDATE users SET extra_perms=NULL WHERE username IN ('bob','erin')")
        chk("pilot: holder sees the nav item", 'data-navkey="calls"' in A.get("/my-work").get_data(as_text=True))
        chk("pilot: others do not", 'data-navkey="calls"' not in B.get("/my-work").get_data(as_text=True))
        chk("pilot: others get 404 on /calls/ring", B.get("/calls/ring").status_code == 404)
        r = A.post("/calls/start", headers=H, json={"to": ["bob"]})
        chk("pilot: cannot ring someone not on calls", r.status_code == 400
            and r.get_json().get("error") == "unknown_user", r.get_json())
        ppl = A.get("/calls/people?q=test").get_json()["people"]
        chk("pilot: people search lists only callable users", "bob" not in {p["username"] for p in ppl}, ppl)
        x("UPDATE users SET extra_perms=? WHERE username='bob'", '["make_calls"]')
        chk("pilot: granting make_calls lets them in", B.get("/calls/ring").status_code == 200)
        chk("pilot: and they can be rung",
            A.post("/calls/start", headers=H, json={"to": ["bob"]}).status_code == 200)
    finally:
        os.environ["TC_CALLS"] = "all"

    print("\n--- 14. Cloudflare TURN credentials -------------------------------------")
    import requests as _rq
    calls._cf_cache.update(at=0.0, servers=None)
    seen = {}

    class _Resp:
        def __init__(self, ok=True):
            self.ok = ok

        def raise_for_status(self):
            if not self.ok:
                raise _rq.HTTPError("boom")

        def json(self):
            return {"iceServers": [{"urls": ["stun:stun.cloudflare.com:3478"]},
                                   {"urls": ["turn:turn.cloudflare.com:3478?transport=udp",
                                             "turn:turn.cloudflare.com:53?transport=udp"],
                                    "username": "u", "credential": "c"}]}

    real_post = _rq.post
    try:
        _rq.post = lambda url, **kw: (seen.update(url=url, auth=kw["headers"]["Authorization"]), _Resp())[1]
        os.environ.update(TC_CF_TURN_KEY_ID="kid", TC_CF_TURN_API_TOKEN="cf-secret-token")
        ice = calls.ice_servers()
        turn = [s for s in ice if s.get("username") == "u"]
        chk("cloudflare TURN added with its credential", len(turn) == 1 and turn[0]["credential"] == "c", ice)
        chk("port 53 url dropped", all(":53" not in u for s in ice for u in s["urls"]), ice)
        chk("key id in the URL, token as bearer",
            seen.get("url", "").endswith("/keys/kid/credentials/generate-ice-servers")
            and seen.get("auth") == "Bearer cf-secret-token", seen)
        seen.clear()
        calls.ice_servers()
        chk("cached: no second call to Cloudflare", not seen)
        calls._cf_cache.update(at=0.0)
        _rq.post = lambda url, **kw: _Resp(ok=False)
        ice = calls.ice_servers()
        chk("Cloudflare down: keeps the last good set", any(s.get("username") == "u" for s in ice), ice)
        calls._cf_cache.update(at=0.0, servers=None)
        ice = calls.ice_servers()
        chk("Cloudflare down, nothing cached: STUN only", all("username" not in s for s in ice), ice)
        calls._cf_cache.update(at=0.0, servers=None)
        _rq.post = lambda url, **kw: _Resp()
        tr = A.get("/calls/ice").get_data(as_text=True)
        chk("/calls/ice serves TURN but never the API token", "turn.cloudflare.com" in tr
            and "cf-secret-token" not in tr and "kid" not in tr, tr)
    finally:
        _rq.post = real_post
        os.environ.pop("TC_CF_TURN_KEY_ID", None)
        os.environ.pop("TC_CF_TURN_API_TOKEN", None)
        calls._cf_cache.update(at=0.0, servers=None)

    print("\n--- 15. can the callee hear it ring? ---------------------------------")
    calls._APP_SEEN.clear()
    r = D.post("/calls/start", headers=H, json={"to": ["carol", "bob"], "mode": "audio"})
    chk("start for the reach checks", r.status_code == 200, r.get_json())
    c15 = (r.get_json() or {}).get("code", "")

    def reach_of():
        ms = D.get("/calls/r/%s/poll" % c15).get_json().get("members", [])
        return {m["username"]: m.get("reach", "-") for m in ms}

    rv = reach_of()
    chk("no open page, no notifications: reach 'none'", rv.get("carol") == "none", rv)
    chk("the caller (joined) carries no reach", rv.get("dave") == "-", rv)
    from app.services import push as _push
    if have_push and _push.available():
        chk("notifications on a device: reach 'push'", rv.get("bob") == "push", rv)
    else:
        print("  SKIP  push not available: 'push' reach not exercised")
    chk("callee's open page asks /calls/ring", C.get("/calls/ring").status_code == 200)
    chk("app open: reach 'app'", reach_of().get("carol") == "app")
    calls._APP_SEEN["carol"] -= calls.APP_OPEN_SECONDS + 1
    chk("page quiet past the window: back to 'none'", reach_of().get("carol") == "none")
    D.post("/calls/r/%s/leave" % c15, headers=H)

    print("\n--- 16. call quality stats -> server log ------------------------------")
    import logging as _lg
    seen_logs = []

    class _Cap(_lg.Handler):
        def emit(self, rec):
            seen_logs.append(rec.getMessage())

    cap = _Cap()
    calls.log.addHandler(cap)
    try:
        calls._STATS_AT.clear()
        r = E.post("/calls/start", headers=H, json={"to": ["frank"], "mode": "video"})
        c16 = (r.get_json() or {}).get("code", "")
        body = {"at": "4g", "peers": [{"peer": "frank", "local": "relay", "remote": "srflx", "proto": "udp",
                                        "rtt": 182, "out_kbps": 950, "send": "1280x720", "loss": 1.5,
                                        "evil": "<script>", "codec": "x" * 500}]}
        chk("non-member cannot post stats", C.post("/calls/r/%s/stats" % c16, headers=H, json=body).status_code == 404)
        chk("stats need CSRF", E.post("/calls/r/%s/stats" % c16, json=body).status_code == 400)
        chk("member posts stats", E.post("/calls/r/%s/stats" % c16, headers=H, json=body).status_code == 200)
        line = [m for m in seen_logs if m.startswith("call-stats " + c16)]
        chk("one log line with the route and numbers", len(line) == 1 and '"local":"relay"' in line[0]
            and '"rtt":182' in line[0] and '"send":"1280x720"' in line[0], line)
        chk("unknown keys dropped, long strings cut", line and "evil" not in line[0] and "x" * 41 not in line[0], line)
        E.post("/calls/r/%s/stats" % c16, headers=H, json=body)
        chk("at most one line per member per 10 s",
            len([m for m in seen_logs if m.startswith("call-stats " + c16)]) == 1)
        chk("junk body is harmless", E.post("/calls/r/%s/stats" % c16, headers=H, data="nope",
                                            content_type="application/json").status_code == 200)
        E.post("/calls/r/%s/leave" % c16, headers=H)
    finally:
        calls.log.removeHandler(cap)

    print("\n" + ("ALL PASS" if OK[0] else "SOME CHECKS FAILED"))
    return 0 if OK[0] else 1


if __name__ == "__main__":
    sys.exit(run())

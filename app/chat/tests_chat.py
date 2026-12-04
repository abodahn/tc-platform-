"""In-app chat: threads, membership, messages, unread, bell, push, shares.

    PYTHONIOENCODING=utf-8 python -m app.chat.tests_chat

Throwaway SQLite DB + Flask test client; the Web Push send is mocked (nothing
leaves this machine). Proves: login + CSRF on every write; direct chats are
unique per pair; group limits (2..20, creator adds, anyone leaves); non-members
get 404 everywhere; poll(after) returns only newer messages; unread counts and
read marking; one bell row per (recipient, thread), cleared on read; the push
carries kind 'chat' and skips people looking at the thread; only the sender
deletes (soft); the 30/min rate limit; shares are checked per recipient with
the record page's own permission test (default skip, force sends, label has no
title, sharing grants no access); TC_CHAT=0; scope-locked roles; user text is
stored verbatim and rendered escaped; global search and /my-work; photos and
files (bytes decide the type, size limits, only members who could see the
message fetch them, delete wipes the bytes and the name, TC_CHAT_FILES=0 also closes
stored files, the thumbnail is made on the server, a byte quota per day, no
file name in the shared bell); reply_to (same thread, visible to the sender,
quote hidden from later joiners, huge ids ignored); the read map behind the
seen ticks (disabled members left out, names included); the schema upgrade;
reactions (whitelist, one per person, replace / take back, the rx change cursor,
later joiners, no bell / push, rate limit); mute (8 h / week / always / off: no
bell, no push, unread still counts, expiry); @mentions (only members named in the
text, groups only, through a mute, 'X mentioned you' in the reader's language,
names with HTML stay text).
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

OK = [True]
COUNT = {"pass": 0, "fail": 0}


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    COUNT["pass" if cond else "fail"] += 1
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)[:300]) if extra else ""))


SENT = []


def fake_webpush(subscription_info, data=None, **kw):
    SENT.append((subscription_info["endpoint"], json.loads(data)))
    return type("R", (), {"status_code": 201})()


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("TC_CHAT", None)
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="chat_"), "c.db")
    try:
        import pywebpush
        pywebpush.webpush = fake_webpush
        have_push = True
    except Exception:
        have_push = False
    from app import create_app
    from app.db import get_db, utcnow
    from app.chat import services as chat

    app = create_app()
    app.testing = True

    conn = get_db()
    people = [("alice", "normal_user", 1), ("bob", "normal_user", 1), ("carol", "purchasing_manager", 1),
              ("dave", "maintenance_manager", 1), ("erin", "normal_user", 1), ("mike", "maintenance_requester", 1),
              ("ivan", "itsm_user", 1), ("zed", "normal_user", 0)]
    people += [("g%02d" % i, "normal_user", 1) for i in range(1, 21)]
    for name, role, active in people:
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, "
                     "created_at, is_active) VALUES (?,?,?,?,?,?,?)",
                     (name, "x", name.title() + " Test", role, "en", utcnow(), active))
    conn.execute("INSERT INTO pr_requests (pr_no, title, requester, status) VALUES (?,?,?,?)",
                 ("PR-CHAT-1", "Secret title", "alice", "pending"))
    conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_code, description, status) VALUES (?,?,?,?)",
                 ("TK-CHAT-1", "M-1", "Secret fault", "submitted"))
    conn.execute("INSERT INTO push_subscriptions (username, endpoint, p256dh, auth, created_at, "
                 "fail_count, since_id) VALUES (?,?,?,?,?,0,0)",
                 ("bob", "https://push.example.test/bob", "B" * 87, "A" * 22, utcnow()))
    conn.commit()
    ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    pr_id = conn.execute("SELECT id FROM pr_requests WHERE pr_no='PR-CHAT-1'").fetchone()["id"]
    tk_id = conn.execute("SELECT id FROM mnt_tickets WHERE ticket_no='TK-CHAT-1'").fetchone()["id"]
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

    def wait_sent(n=1):
        for _ in range(60):
            if len(SENT) >= n:
                return
            time.sleep(0.05)

    def drain():   # pushes go out on daemon threads: let the earlier ones land before counting SENT
        for t in threading.enumerate():
            if t.name == "tc-chat-push":
                t.join(5)

    A, B, C, D, E, M, I = (client_for(u) for u in ("alice", "bob", "carol", "dave", "erin", "mike", "ivan"))

    print("\n--- 1. login + CSRF ------------------------------------------------")
    anon = client_for(None)
    chk("GET /chat needs a login", anon.get("/chat").status_code == 302)
    chk("GET /chat/unread needs a login", anon.get("/chat/unread").status_code == 302)
    chk("POST /chat/start without CSRF -> 400", A.post("/chat/start", json={"to": ["bob"]}).status_code == 400)
    chk("inbox renders (empty)", A.get("/chat").status_code == 200)

    print("\n--- 2. direct chats ------------------------------------------------")
    for label, body in (("empty list", {"to": []}), ("self only", {"to": ["alice"]}),
                        ("not a list", {"to": "bob"}), ("inactive user", {"to": ["zed"]}),
                        ("unknown user", {"to": ["nobody"]})):
        r = A.post("/chat/start", json=body, headers=H)
        chk("start refuses " + label, r.status_code == 400, (r.status_code, r.get_json()))
    j = A.post("/chat/start", json={"to": ["bob"]}, headers=H).get_json()
    dm = j["id"]
    chk("start returns id + url", j["ok"] and j["url"] == "/chat/t/%d" % dm, j)
    chk("starting it again returns the same chat", A.post("/chat/start", json={"to": ["bob"]}, headers=H).get_json()["id"] == dm)
    chk("the other side gets the same chat", B.post("/chat/start", json={"to": ["alice"]}, headers=H).get_json()["id"] == dm)
    chk("one direct thread for the pair", len(q("SELECT id FROM chat_threads WHERE pair_key='alice|bob'")) == 1)

    print("\n--- 3. groups -------------------------------------------------------")
    j = A.post("/chat/start", json={"to": ["bob", "carol"], "title": "  Team <b>x</b>  "}, headers=H).get_json()
    grp = j["id"]
    t = q("SELECT * FROM chat_threads WHERE id=?", grp)[0]
    chk("group made with its title", t["kind"] == "group" and t["title"] == "Team <b>x</b>", t)
    chk("group has 3 members", len(q("SELECT id FROM chat_members WHERE thread_id=?", grp)) == 3)
    chk("a 'created' event is the first message",
        q("SELECT kind, body FROM chat_messages WHERE thread_id=? ORDER BY id", grp)[0] == {"kind": "system", "body": "created"})
    g19 = ["g%02d" % i for i in range(1, 20)]
    r = A.post("/chat/start", json={"to": g19}, headers=H)
    chk("20 people (me + 19) is allowed", r.status_code == 200, r.get_json())
    big = r.get_json()["id"]
    r = A.post("/chat/start", json={"to": g19 + ["g20"]}, headers=H)
    chk("21 people refused (409)", r.status_code == 409, r.get_json())
    r = A.post("/chat/t/%d/add" % big, json={"to": ["g20"]}, headers=H)
    chk("adding past 20 refused (409)", r.status_code == 409, r.get_json())
    r = B.post("/chat/t/%d/add" % grp, json={"to": ["dave"]}, headers=H)
    chk("only the creator adds people (403)", r.status_code == 403, r.get_json())
    r = A.post("/chat/t/%d/add" % grp, json={"to": ["dave"]}, headers=H)
    chk("the creator adds dave", r.status_code == 200 and r.get_json()["added"] == ["dave"], r.get_json())
    r = A.post("/chat/t/%d/add" % dm, json={"to": ["dave"]}, headers=H)
    chk("cannot add to a direct chat (409)", r.status_code == 409)

    print("\n--- 4. membership ---------------------------------------------------")
    chk("non-member: page 404", E.get("/chat/t/%d" % grp).status_code == 404)
    chk("non-member: poll 404", E.get("/chat/t/%d/poll" % grp).status_code == 404)
    chk("non-member: older 404", E.get("/chat/t/%d/older" % grp).status_code == 404)
    chk("non-member: send 404", E.post("/chat/t/%d/send" % grp, json={"body": "x"}, headers=H).status_code == 404)
    chk("non-member: add 404", E.post("/chat/t/%d/add" % grp, json={"to": ["erin"]}, headers=H).status_code == 404)
    chk("non-member: leave 404", E.post("/chat/t/%d/leave" % grp, headers=H).status_code == 404)
    chk("non-member: delete 404", E.post("/chat/t/%d/m/1/delete" % grp, headers=H).status_code == 404)
    chk("unknown thread 404", A.get("/chat/t/999999").status_code == 404)
    chk("member: page 200", B.get("/chat/t/%d" % grp).status_code == 200)

    print("\n--- 5. send, poll, unread, bell, push --------------------------------")
    chat._VIEWING.clear()
    SENT.clear()
    r = A.post("/chat/t/%d/send" % dm, json={"body": "  hello bob  "}, headers=H)
    m1 = r.get_json()["id"]
    chk("send returns the id", r.status_code == 200 and m1 > 0, r.get_json())
    sm = r.get_json().get("message") or {}
    chk("send returns the message itself (shown at once)", sm.get("id") == m1 and sm.get("mine") is True
        and sm.get("body") == "hello bob", sm)
    chk("text trimmed, stored", q("SELECT body FROM chat_messages WHERE id=?", m1)[0]["body"] == "hello bob")
    for label, body, code in (("empty", "   ", 400), ("not text", 5, 400), ("4001 chars", "x" * 4001, 400)):
        rr = A.post("/chat/t/%d/send" % dm, json={"body": body}, headers=H)
        chk("send refuses " + label, rr.status_code == code, rr.get_json())
    chk("4000 chars accepted", A.post("/chat/t/%d/send" % dm, json={"body": "y" * 4000}, headers=H).status_code == 200)
    chk("bob has 2 unread", B.get("/chat/unread").get_json()["n"] == 2)
    chk("alice has 0 unread (own messages)", A.get("/chat/unread").get_json()["n"] == 0)
    bell = q("SELECT * FROM notifications WHERE module='chat' AND target_user='bob' AND ext_key=?", "chat:%d" % dm)
    chk("ONE bell row for bob for this chat", len(bell) == 1 and bell[0]["is_read"] == 0, bell)
    chk("bell row links to the chat, push_claim set", bell and bell[0]["link"] == "/chat/t/%d" % dm
        and bell[0]["push_claim"] == "chat", bell)
    chk("bell row never carries the message text; never sent to the alert channel",
        bell and bell[0]["message"] == "New message" and "hello" not in (bell[0]["message"] or "")
        and bell[0]["alerted"] == 1, bell)
    from app.services import reports as _reports
    rep_rows = _reports.run("notifications", {})["rows"]
    chk("admin Notifications report leaves chat rows out", rep_rows is not None
        and not [x for x in rep_rows if x["module"] == "chat"], [x["module"] for x in rep_rows][:5])
    chk("alice gets no bell row for her own message",
        not q("SELECT id FROM notifications WHERE module='chat' AND target_user='alice'"))
    if have_push:
        wait_sent(2)
        hit = [x for x in SENT if x[1].get("body") == "hello bob"]   # the two pushes may land in any order
        p = hit[0][1] if hit else {}
        chk("push to bob with kind 'chat', thread tag + url",
            hit and hit[0][0].endswith("/bob") and p.get("kind") == "chat"
            and p.get("tag") == "tc-chat-%d" % dm and p.get("url") == "/chat/t/%d" % dm
            and p.get("title") == "Alice Test", SENT)
    else:
        print("  SKIP  pywebpush not installed: push not exercised")
    j = B.get("/chat/t/%d/poll?after=0&v=0" % dm).get_json()
    chk("poll(after=0) returns both", [m["id"] for m in j["messages"]][:1] == [m1] and len(j["messages"]) == 2, j)
    chk("hidden poll does not mark read", B.get("/chat/unread").get_json()["n"] == 2)
    last = j["last_id"]
    j = B.get("/chat/t/%d/poll?after=%d&v=1" % (dm, last)).get_json()
    chk("poll(after=last) returns nothing new", j["messages"] == [] and j["last_id"] == last, j)
    chk("poll carries my unread total (no extra /chat/unread call)", j.get("unread") == 0, j)
    chk("visible poll marks read", B.get("/chat/unread").get_json()["n"] == 0)
    chk("reading removes bob's bell row (no copy left behind)",
        not q("SELECT id FROM notifications WHERE id=?", bell[0]["id"]))
    SENT.clear()
    A.post("/chat/t/%d/send" % dm, json={"body": "you are looking"}, headers=H)
    time.sleep(0.3)
    chk("bob looking at the chat: no push", not SENT, SENT)
    chk("... and no new bell row", not q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob' "
                                         "AND is_read=0"))
    chat._VIEWING.clear()
    A.post("/chat/t/%d/send" % dm, json={"body": "one"}, headers=H)
    A.post("/chat/t/%d/send" % dm, json={"body": "two"}, headers=H)
    rows = q("SELECT * FROM notifications WHERE module='chat' AND target_user='bob' AND is_read=0")
    chk("a burst keeps ONE unread bell row (no text)", len(rows) == 1 and rows[0]["message"] == "New message", rows)
    # 'you are looking' + one + two: no bell while he looked, but unread until his next visible poll
    chk("bob: 3 unread now", B.get("/chat/unread").get_json()["n"] == 3)
    B.get("/chat/t/%d" % dm)
    chk("opening the page marks read + clears the bell",
        B.get("/chat/unread").get_json()["n"] == 0
        and not q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob' AND is_read=0"))
    chk("my message counts as read for me",
        q("SELECT last_read_id FROM chat_members WHERE thread_id=? AND username='alice'", dm)[0]["last_read_id"]
        == q("SELECT last_msg_id FROM chat_threads WHERE id=?", dm)[0]["last_msg_id"])
    j = B.get("/chat/t/%d/older?before=%d" % (dm, last)).get_json()
    chk("older(before) pages back", j["ok"] and [m["id"] for m in j["messages"]] == [m1] and j["more"] is False, j)

    print("\n--- 6. delete -------------------------------------------------------")
    r = B.post("/chat/t/%d/m/%d/delete" % (dm, m1), headers=H)
    chk("someone else's message: 403", r.status_code == 403)
    sys_id = q("SELECT id FROM chat_messages WHERE thread_id=? AND kind='system'", grp)[0]["id"]
    chk("a system event cannot be deleted", A.post("/chat/t/%d/m/%d/delete" % (grp, sys_id), headers=H).status_code == 403)
    chk("a message of another chat: 404", A.post("/chat/t/%d/m/%d/delete" % (grp, m1), headers=H).status_code == 404)
    r = A.post("/chat/t/%d/m/%d/delete" % (dm, m1), headers=H)
    row = q("SELECT body, deleted_at FROM chat_messages WHERE id=?", m1)[0]
    chk("sender deletes own message (soft, text gone)", r.status_code == 200 and row["deleted_at"] and row["body"] == "", row)
    chk("deleting twice is fine", A.post("/chat/t/%d/m/%d/delete" % (dm, m1), headers=H).status_code == 200)
    j = B.get("/chat/t/%d/poll?after=%d&v=1" % (dm, m1 + 50)).get_json()
    chk("poll reports the deletion", m1 in j["deleted"], j)
    j = B.get("/chat/t/%d/older?before=%d" % (dm, m1 + 1)).get_json()
    chk("a deleted message shows as deleted, no text", j["messages"][0]["deleted"] and j["messages"][0]["body"] == "", j)
    chat._VIEWING.clear()
    lone = A.post("/chat/t/%d/send" % dm, json={"body": "oops"}, headers=H).get_json()["id"]
    bk = "chat:%d" % dm
    chk("bob has a bell row for 'oops'", q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob' "
                                            "AND ext_key=?", bk))
    A.post("/chat/t/%d/m/%d/delete" % (dm, lone), headers=H)
    chk("deleting the only unread message removes bob's bell row",
        B.get("/chat/unread").get_json()["n"] == 0
        and not q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob' AND ext_key=?", bk))

    print("\n--- 7. rate limit ---------------------------------------------------")
    edm = E.post("/chat/start", json={"to": ["dave"]}, headers=H).get_json()["id"]
    codes = [E.post("/chat/t/%d/send" % edm, json={"body": "m%d" % i}, headers=H).status_code for i in range(31)]
    chk("30 messages a minute pass, the 31st is 429", codes[:30] == [200] * 30 and codes[30] == 429, codes[-3:])
    chk("429 says slow_down", E.post("/chat/t/%d/send" % edm, json={"body": "x"}, headers=H).get_json()["error"] == "slow_down")

    print("\n--- 8. leave --------------------------------------------------------")
    chk("cannot leave a direct chat (409)", B.post("/chat/t/%d/leave" % dm, headers=H).status_code == 409)
    chat._VIEWING.clear()
    A.post("/chat/t/%d/send" % grp, json={"body": "group hello"}, headers=H)
    chk("bob has a bell row for the group", q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob' "
                                              "AND ext_key=? AND is_read=0", "chat:%d" % grp))
    r = B.post("/chat/t/%d/leave" % grp, headers=H)
    chk("bob leaves the group", r.status_code == 200)
    chk("leaving clears his bell row", not q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob' "
                                             "AND ext_key=? AND is_read=0", "chat:%d" % grp))
    chk("after leaving: page 404", B.get("/chat/t/%d" % grp).status_code == 404)
    c = get_db()
    try:
        chk("... and it is gone from his inbox", grp not in [t["id"] for t in chat.inbox(c, "bob")])
    finally:
        c.close()
    j = C.get("/chat/t/%d/poll?after=0&v=1" % grp).get_json()
    chk("the others see 'left'", any(m["kind"] == "system" and m["body"] == "left" and m["sender"] == "bob"
                                     for m in j["messages"]), j)
    A.post("/chat/t/%d/send" % grp, json={"body": "after bob left"}, headers=H)
    chk("no bell row for someone who left", not q("SELECT id FROM notifications WHERE module='chat' "
                                                  "AND target_user='bob' AND ext_key=? AND is_read=0", "chat:%d" % grp))
    r = A.post("/chat/t/%d/add" % grp, json={"to": ["bob"]}, headers=H)
    chk("the creator can add him back", r.status_code == 200 and r.get_json()["added"] == ["bob"])
    chk("re-added: no backlog counted unread", B.get("/chat/unread").get_json()["n"] == 0)
    seen = [m["body"] for m in B.get("/chat/t/%d/poll?after=0&v=0" % grp).get_json()["messages"]]
    seen += [m["body"] for m in B.get("/chat/t/%d/older?before=999999" % grp).get_json()["messages"]]
    seen += [m["body"] for m in B.get("/chat/t/%d/older" % grp).get_json()["messages"]]
    chk("re-added: cannot read what was said while away (poll / older / page)",
        "after bob left" not in seen and "group hello" not in seen and "added" in seen, seen)
    chk("... nor in the page's first view", "after bob left" not in B.get("/chat/t/%d" % grp).get_data(as_text=True))
    A.post("/chat/t/%d/send" % grp, json={"body": "welcome back"}, headers=H)
    chk("... but reads what comes after", any(m["body"] == "welcome back" for m in
                                              B.get("/chat/t/%d/poll?after=0&v=0" % grp).get_json()["messages"]))
    t0 = time.time()
    r = A.post("/chat/start", json={"to": ["u%05d" % i for i in range(5000)]}, headers=H)
    chk("a huge 'to' list is refused at once (409)", r.status_code == 409 and time.time() - t0 < 2,
        (r.status_code, time.time() - t0))

    print("\n--- 9. share --------------------------------------------------------")
    j = A.post("/chat/share/check", headers=H, json={"kind": "pr", "id": pr_id, "to": ["bob", "carol"]}).get_json()
    tg = {t["key"]: t for t in j.get("targets", [])}
    chk("check: bob cannot open alice's request, carol can",
        tg.get("u:bob", {}).get("ok") is False and tg.get("u:carol", {}).get("ok") is True, j)
    chk("check: the blocked name is listed", tg.get("u:bob", {}).get("blocked") == ["Bob Test"], j)
    j = A.post("/chat/share/check", headers=H, json={"kind": "pr", "id": pr_id, "threads": [grp]}).get_json()
    chk("check: a group with someone who cannot open it is flagged",
        j["targets"][0]["ok"] is False and "Bob Test" in j["targets"][0]["blocked"], j)
    chk("check of a chat I am not in: 404",
        E.post("/chat/share/check", headers=H, json={"kind": "pr", "id": pr_id, "threads": [grp]}).status_code == 404)
    chat._VIEWING.clear()
    SENT.clear()
    j = A.post("/chat/share", headers=H, json={"kind": "pr", "id": pr_id, "to": ["bob", "carol"],
                                               "note": "please look"}).get_json()
    chk("default: sent to carol, bob skipped", j.get("sent") == ["Carol Test"] and j.get("skipped") == ["Bob Test"], j)
    cdm = q("SELECT id FROM chat_threads WHERE pair_key='alice|carol'")
    msg = q("SELECT * FROM chat_messages WHERE thread_id=? AND kind='share'", cdm[0]["id"]) if cdm else []
    chk("share message in alice<->carol chat", len(msg) == 1 and msg[0]["ref_kind"] == "pr"
        and msg[0]["ref_id"] == pr_id and msg[0]["body"] == "please look", msg)
    chk("stored label = number + status, never the title",
        msg and msg[0]["ref_label"] == "PR-CHAT-1 · Pending" and "Secret" not in msg[0]["ref_label"], msg)
    chk("bob got nothing", not q("SELECT id FROM chat_messages WHERE thread_id=? AND kind='share'", dm))
    j = A.post("/chat/share", headers=H, json={"kind": "pr", "id": pr_id, "to": ["bob"], "force": True}).get_json()
    chk("force: bob gets it anyway", j.get("sent") == ["Bob Test"], j)
    j = C.post("/chat/share", headers=H, json={"kind": "pr", "id": pr_id, "to": ["g01", "g02"], "force": True}).get_json()
    got = q("SELECT t.pair_key FROM chat_messages m JOIN chat_threads t ON t.id=m.thread_id "
            "WHERE m.kind='share' AND m.sender='carol'")
    chk("share to two people (one new direct chat each): both cards kept",
        sorted(j.get("sent") or []) == ["G01 Test", "G02 Test"]
        and sorted(x["pair_key"] for x in got) == ["carol|g01", "carol|g02"], (j, got))
    if have_push:
        wait_sent(1)
        chk("share push to bob: number + status, no title", SENT and "PR-CHAT-1" in SENT[-1][1]["body"]
            and all("Secret" not in json.dumps(p) for _e, p in SENT), SENT)
    chk("... and sharing grants no access: bob still cannot open it",
        B.get("/procurement/pr/%d" % pr_id).status_code in (403, 404))
    jj = B.get("/chat/t/%d/poll?after=0&v=1" % dm).get_json()
    card = [m for m in jj["messages"] if m["kind"] == "share"]
    chk("the card links to the normal record page", card and card[0]["ref"]["url"] == "/procurement/pr/%d" % pr_id, card)
    chk("a non-member of the record cannot share it (404)",
        B.post("/chat/share", headers=H, json={"kind": "pr", "id": pr_id, "to": ["carol"]}).status_code == 404)
    chk("unknown record 404", A.post("/chat/share", headers=H, json={"kind": "pr", "id": 999999, "to": ["carol"]}).status_code == 404)
    chk("unknown kind 404", A.post("/chat/share", headers=H, json={"kind": "order", "id": 1, "to": ["carol"]}).status_code == 404)
    chk("share without anyone: 400", A.post("/chat/share", headers=H, json={"kind": "pr", "id": pr_id}).status_code == 400)
    j = M.post("/chat/share/check", headers=H, json={"kind": "ticket", "id": tk_id, "to": ["dave", "alice", "ivan"]}).get_json()
    tg = {t["key"]: t["ok"] for t in j.get("targets", [])}
    chk("ticket: maint_view can open, a procurement-only user and a scope-locked user cannot",
        tg == {"u:dave": True, "u:alice": False, "u:ivan": False}, j)
    chk("ticket: someone without maint_view cannot share it",
        A.post("/chat/share", headers=H, json={"kind": "ticket", "id": tk_id, "to": ["dave"]}).status_code == 404)
    j = M.post("/chat/share", headers=H, json={"kind": "ticket", "id": tk_id, "to": ["dave"]}).get_json()
    lab = q("SELECT ref_label FROM chat_messages WHERE kind='share' AND ref_kind='ticket'")
    chk("ticket share label: number + status only", j.get("sent") == ["Dave Test"]
        and lab and lab[0]["ref_label"] == "TK-CHAT-1 · Submitted", (j, lab))

    print("\n--- 10. XSS: stored verbatim, rendered escaped -----------------------")
    evil = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    mid = A.post("/chat/t/%d/send" % dm, json={"body": evil}, headers=H).get_json()["id"]
    chk("stored verbatim", q("SELECT body FROM chat_messages WHERE id=?", mid)[0]["body"] == evil)
    page = B.get("/chat/t/%d" % dm).get_data(as_text=True)
    chk("thread page never carries the raw tag", "<script>alert(1)" not in page and "<img src=x" not in page)
    chk("it travels JSON-escaped inside the data block", "\\u003cscript\\u003ealert(1)" in page)
    inbox = B.get("/chat").get_data(as_text=True)
    chk("inbox preview escaped", "<script>alert(1)" not in inbox and "&lt;script&gt;alert(1)" in inbox)
    gpage = A.get("/chat").get_data(as_text=True)
    chk("group title escaped in the inbox", "Team <b>x</b>" not in gpage and "Team &lt;b&gt;x&lt;/b&gt;" in gpage)
    j = B.get("/chat/t/%d/poll?after=%d&v=1" % (dm, mid - 1)).get_json()
    chk("poll returns the text as data", j["messages"][0]["body"] == evil)

    print("\n--- 11. search, /my-work, bell scope ---------------------------------")
    s = A.get("/search?q=Team").get_json()
    chk("global search finds my group chat", any(r["type"] == "chat" and r["url"] == "/chat/t/%d" % grp
                                                 for r in s["results"]), s)
    s = E.get("/search?q=Team").get_json()
    chk("... but not for someone outside it", not any(r["type"] == "chat" for r in s["results"]), s)
    chat._VIEWING.clear()
    A.post("/chat/t/%d/send" % dm, json={"body": "check my work"}, headers=H)
    mw = B.get("/my-work").get_data(as_text=True)
    chk("/my-work shows Unread messages", 'data-i18n="chat.unread_head"' in mw and "/chat/t/%d" % dm in mw)
    chk("/my-work has no block when all is read", 'data-i18n="chat.unread_head"' not in C.get("/my-work").get_data(as_text=True)
        or C.get("/chat/unread").get_json()["n"] > 0)
    html = B.get("/my-work").get_data(as_text=True)
    chk("bob's bell lists the chat row", "/chat/t/%d" % dm in html and "Message from Alice Test" in html)

    print("\n--- 12. scope-locked + procurement-only users -------------------------")
    chk("itsm_user opens /chat", I.get("/chat").status_code == 200)
    r = I.post("/chat/start", json={"to": ["alice"]}, headers=H)
    chk("itsm_user starts a chat", r.status_code == 200, r.get_json())
    itd = r.get_json()["id"]
    chat._VIEWING.clear()
    A.post("/chat/t/%d/send" % itd, json={"body": "hi ivan"}, headers=H)
    chk("itsm_user can read it", any(m["body"] == "hi ivan" for m in
                                     I.get("/chat/t/%d/poll?after=0&v=0" % itd).get_json()["messages"]))
    from app.services import bell_scope
    c = get_db()
    try:
        urow = dict(c.execute("SELECT * FROM users WHERE username='ivan'").fetchone())
        rows = bell_scope.bell_rows(c, urow)
        arow = dict(c.execute("SELECT * FROM users WHERE username='alice'").fetchone())
    finally:
        c.close()
    chk("itsm_user's bell shows the chat row", any(r["module"] == "chat" for r in rows), [r["module"] for r in rows])
    from app.proc_scope import is_procurement_only
    chk("alice is procurement-only (test premise)", is_procurement_only(arow))
    chk("a procurement-only user reaches /chat", A.get("/chat").status_code == 200)
    html = I.get("/chat").get_data(as_text=True)
    chk("top-bar messages button + chat.js for every signed-in user",
        'id="chatBtn"' in html and "js/chat.js" in html)

    print("\n--- 13. TC_CHAT=0 ---------------------------------------------------")
    os.environ["TC_CHAT"] = "0"
    try:
        chk("/chat 404", A.get("/chat").status_code == 404)
        chk("/chat/unread 404", A.get("/chat/unread").status_code == 404)
        chk("POST /chat/start 404", A.post("/chat/start", json={"to": ["bob"]}, headers=H).status_code == 404)
        chk("/chat/f + thumb 404", A.get("/chat/f/1").status_code == 404 and A.get("/chat/f/1/thumb").status_code == 404)
        html = A.get("/my-work").get_data(as_text=True)
        chk("no button, no script, no menu link", 'id="chatBtn"' not in html and "js/chat.js" not in html
            and 'href="/chat"' not in html)
    finally:
        os.environ.pop("TC_CHAT", None)
    chk("back on: /chat 200", A.get("/chat").status_code == 200)

    print("\n--- share label in the reader's language ----------------------------")
    chk("Arabic reader: status translated",
        chat.local_label("PR-7 \u00b7 Pending", "ar") == "PR-7 \u00b7 \u0642\u064a\u062f \u0627\u0644\u0645\u0648\u0627\u0641\u0642\u0629")
    chk("English reader: unchanged", chat.local_label("PR-7 \u00b7 Pending", "en") == "PR-7 \u00b7 Pending")
    chk("unknown status kept as is", chat.local_label("TK-9 \u00b7 Waiting parts", "ar") == "TK-9 \u00b7 Waiting parts")
    chk("push / bell preview uses it", "\u0642\u064a\u062f" in chat.preview("share", "", "PR-7 \u00b7 Pending", "ar"))

    print("\n--- 14. photos and files ---------------------------------------------")
    import base64
    import io
    import zipfile
    # fresh senders: alice is near the 30/min limit by now
    P, Q, R, S, T = (client_for(u) for u in ("g05", "g06", "g07", "g08", "g09"))
    gid = P.post("/chat/start", json={"to": ["g06", "g07"]}, headers=H).get_json()["id"]
    pdm = P.post("/chat/start", json={"to": ["g09"]}, headers=H).get_json()["id"]
    JPG = b"\xff\xd8\xff\xe0" + b"\0" * 200          # the magic bytes are what count
    PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 200
    PDF = b"%PDF-1.4\n" + b"x" * 200
    OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 200
    zb = io.BytesIO()
    with zipfile.ZipFile(zb, "w") as z:
        z.writestr("word/document.xml", "<x/>")
    DOCX = zb.getvalue()
    from PIL import Image as _Im

    def pic(color, size, fmt):
        b = io.BytesIO()
        _Im.new("RGB", size, color).save(b, fmt)
        return b.getvalue()

    def look(raw):   # (format, size, centre pixel)
        im = _Im.open(io.BytesIO(raw))
        return im.format, im.size, im.convert("RGB").getpixel((im.width // 2, im.height // 2))

    def red(px):
        return px[0] > 150 and px[1] < 90 and px[2] < 90

    REDJ = pic((220, 0, 0), (900, 1200), "JPEG")
    GREENP = pic((0, 200, 0), (300, 300), "PNG")

    def up(cl, tid, name, raw, thumb=None, ctype="text/html", hdr=True, **form):
        data = {"file": (io.BytesIO(raw), name, ctype)}
        if thumb is not None:
            data["thumb"] = (io.BytesIO(thumb), "thumb.jpg", "image/jpeg")
        data.update({k: str(v) for k, v in form.items()})
        return cl.post("/chat/t/%d/upload" % tid, data=data, headers=H if hdr else {},
                       content_type="multipart/form-data")

    chat._VIEWING.clear()
    r = up(P, gid, "IMG 1.png", REDJ, thumb=GREENP, w=10, h=10, caption="  the line  ")
    j = r.get_json()
    chk("photo upload: 200 + the message", r.status_code == 200 and j["message"]["kind"] == "file", j)
    img = (j.get("message") or {}).get("file") or {}
    img_mid = j.get("id")
    chk("message.file: id, kind image, name follows the bytes (.jpg), size, w/h read from the photo",
        img.get("kind") == "image" and img.get("name") == "IMG 1.jpg" and img.get("size") == len(REDJ)
        and img.get("w") == 900 and img.get("h") == 1200, img)
    chk("caption is the message text", j["message"]["body"] == "the line", j["message"])
    row = q("SELECT * FROM chat_files WHERE id=?", img.get("id"))
    row = row[0] if row else {}
    chk("stored in the DB as base64; type from the bytes, not the claimed text/html",
        base64.b64decode(row.get("content_b64") or "") == REDJ and row.get("content_type") == "image/jpeg"
        and row.get("message_id") == img_mid, {k: str(v)[:60] for k, v in row.items()})
    th = look(base64.b64decode(row.get("thumb_b64") or ""))
    chk("thumbnail made on the server from the photo (the sent green one is ignored)",
        th[0] == "JPEG" and max(th[1]) == 360 and red(th[2]), th)
    chk("no file row left without its message", not q("SELECT id FROM chat_files WHERE message_id=0"))
    chk("bell row says Photo (no caption)", q("SELECT message FROM notifications WHERE module='chat' "
                                             "AND target_user='g06' AND ext_key=?", "chat:%d" % gid)[0]["message"] == "Photo")
    c = get_db()
    try:
        c.execute("UPDATE users SET lang_pref='ar' WHERE username='g06'")
        c.commit()
        box = {t["id"]: t for t in chat.inbox(c, "g06")}
        pv = box[gid]["last"]["text"]
    finally:
        c.close()
    chk("inbox preview in the reader's language: Photo", pv == "\u0635\u0648\u0631\u0629", pv)
    chk("push / bell text: 'File: name'", chat.preview("file", "", "report.pdf", "en", ref_kind="file") == "File: report.pdf"
        and chat.preview("file", "cap", "a.jpg", "tr", ref_kind="image") == "Fotoğraf")
    chk("/my-work line shows the photo preview", "\u0635\u0648\u0631\u0629" in Q.get("/my-work").get_data(as_text=True))
    r = up(P, gid, "report.pdf", PDF)
    pdf = r.get_json()["message"]["file"] if r.status_code == 200 else {}
    chk("PDF upload ok", r.status_code == 200 and pdf.get("kind") == "file" and pdf.get("name") == "report.pdf", r.get_json())
    bell = q("SELECT message FROM notifications WHERE module='chat' AND target_user='g06' AND ext_key=?", "chat:%d" % gid)
    chk("bell row for a document: 'File' in the reader's language, never its name",
        [b["message"] for b in bell] == ["\u0645\u0644\u0641"], bell)
    chk("PDF stored as application/pdf", q("SELECT content_type FROM chat_files WHERE id=?", pdf.get("id"))[0]["content_type"]
        == "application/pdf")
    for name, raw in (("plan.docx", DOCX), ("old.xls", OLE), ("old.doc", OLE), ("list.csv", b"a,b\r\n1,2\r\n"),
                      ("\u062a\u0642\u0631\u064a\u0631.pdf", PDF)):
        r = up(P, pdm, name, raw)
        chk("upload accepted: " + name, r.status_code == 200 and r.get_json()["message"]["file"]["name"] == name, r.get_json())
    ar_fid = q("SELECT id FROM chat_files WHERE filename=?", "\u062a\u0642\u0631\u064a\u0631.pdf")[0]["id"]
    r = T.get("/chat/f/%d" % ar_fid)
    chk("Arabic name download: RFC 5987 filename*", r.status_code == 200 and
        "filename*=UTF-8''%D8%AA%D9%82%D8%B1%D9%8A%D8%B1.pdf" in r.headers.get("Content-Disposition", ""),
        r.headers.get("Content-Disposition"))
    GIF = b"GIF89a" + b"\0" * 100
    WEBP = b"RIFF\0\0\0\0WEBPVP8 " + b"\0" * 100
    for n, raw, want in (("g.gif", GIF, "g.gif"), ("w.webp", WEBP, "w.webp"), ("x.exe", JPG, "x.jpg"),
                         ("x.html", PNG, "x.png")):
        r = up(T, pdm, n, raw)
        chk("a picture by its bytes: %s -> %s" % (n, want),
            r.status_code == 200 and r.get_json()["message"]["file"]["name"] == want, r.get_json())
    r = up(T, pdm, "t.pdf", PDF, thumb=REDJ)
    chk("no thumbnail for a document (a sent one is ignored)",
        r.status_code == 200 and q("SELECT thumb_b64 FROM chat_files WHERE id=?",
                                   r.get_json()["message"]["file"]["id"])[0]["thumb_b64"] is None)
    long_name = "n" * 300 + ".pdf"
    r = up(P, pdm, "../../etc/" + long_name, PDF)
    nm = r.get_json()["message"]["file"]["name"] if r.status_code == 200 else ""
    chk("file name: no path, <= 200 chars, extension kept", len(nm) == 200 and nm.endswith(".pdf") and "/" not in nm, nm)
    for label, name, raw in (("HTML named .pdf", "evil.pdf", b"<html><script>x</script>"),
                             ("an .exe", "tool.exe", b"MZ" + b"\0" * 100),
                             ("SVG named .png", "x.png", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
                             ("a BMP photo", "x.bmp", b"BM" + b"\0" * 4 + b"\0\0\0\0" + b"\0" * 4 + (40).to_bytes(4, "little") + b"\0" * 40),
                             ("a zip named .doc", "x.doc", DOCX), ("OLE named .docx", "x.docx", OLE),
                             ("binary named .csv", "x.csv", b"a,b\0\0\1"), ("PDF named .xlsx", "x.xlsx", PDF),
                             ("an empty file", "e.pdf", b"")):
        r = up(P, pdm, name, raw)
        chk("refused by its bytes: " + label, r.status_code == 400 and r.get_json().get("error") == "bad_type",
            (r.status_code, r.get_json()))
    r = P.post("/chat/t/%d/upload" % pdm, data={"caption": "x"}, headers=H, content_type="multipart/form-data")
    chk("no file part: bad_type", r.status_code == 400 and r.get_json()["error"] == "bad_type", r.get_json())
    r = up(P, pdm, "big.jpg", JPG + b"\0" * (2 * 1024 * 1024))
    chk("photo over 2 MB: 413 too_large", r.status_code == 413 and r.get_json()["error"] == "too_large", r.get_json())
    r = up(P, pdm, "big.pdf", PDF + b"x" * (8 * 1024 * 1024))
    chk("file over 8 MB: 413 too_large", r.status_code == 413 and r.get_json()["error"] == "too_large", r.get_json())
    r = up(P, pdm, "ok.jpg", JPG, thumb=PDF)
    chk("a sent thumbnail is ignored; a photo Pillow cannot read gets none",
        r.status_code == 200 and q("SELECT thumb_b64 FROM chat_files WHERE id=?",
                                   r.get_json()["message"]["file"]["id"])[0]["thumb_b64"] is None, r.get_json())
    r = P.post("/chat/t/%d/upload" % pdm, data=b"x" * (9 * 1024 * 1024), headers=H, content_type="application/octet-stream")
    chk("a body far over the limit: 413", r.status_code == 413, r.status_code)
    r = up(P, gid, "a.jpg", JPG, hdr=False)
    chk("upload without CSRF: 400", r.status_code == 400, r.status_code)
    chk("non-member upload: 404", up(E, gid, "a.jpg", JPG).status_code == 404)
    chk("anonymous upload: login redirect", up(client_for(None), gid, "a.jpg", JPG).status_code in (302, 400))

    fid, pid = img["id"], pdf["id"]
    r = Q.get("/chat/f/%d?inline=1" % fid)
    chk("member: photo inline, real type, nosniff, private cache",
        r.status_code == 200 and r.mimetype == "image/jpeg" and r.data == REDJ
        and r.headers.get("X-Content-Type-Options") == "nosniff" and "private" in r.headers.get("Cache-Control", ""),
        (r.status_code, r.mimetype, dict(r.headers)))
    r = Q.get("/chat/f/%d/thumb" % fid)
    chk("member: thumbnail (the server's red one)", r.status_code == 200 and r.mimetype == "image/jpeg"
        and red(look(r.data)[2]) and "private" in r.headers.get("Cache-Control", ""), (r.status_code, r.mimetype))
    c = get_db()
    try:
        fr = chat.file_for(c, fid, "g06", "thumb_b64")
    finally:
        c.close()
    chk("the thumb path never reads the photo's base64", "content_b64" not in fr and fr["data"] == row["thumb_b64"],
        sorted(fr))
    chk("PDF inline: application/pdf", Q.get("/chat/f/%d?inline=1" % pid).mimetype == "application/pdf")
    r = Q.get("/chat/f/%d" % pid)
    chk("member: a document downloads", r.status_code == 200 and "attachment" in r.headers.get("Content-Disposition", ""),
        dict(r.headers))
    r = Q.get("/chat/f/%d?view=1" % pid)
    chk("?view=1 opens the house viewer", r.status_code == 200 and r.mimetype == "text/html")
    chk("documents have no thumbnail (404)", Q.get("/chat/f/%d/thumb" % pid).status_code == 404)
    chk("non-member: photo 404", E.get("/chat/f/%d?inline=1" % fid).status_code == 404)
    chk("non-member: thumb 404", E.get("/chat/f/%d/thumb" % fid).status_code == 404)
    chk("unknown file 404", Q.get("/chat/f/999999").status_code == 404)
    P.post("/chat/t/%d/add" % gid, json={"to": ["g08"]}, headers=H)
    chk("added later: an earlier photo is 404", S.get("/chat/f/%d?inline=1" % fid).status_code == 404
        and S.get("/chat/f/%d/thumb" % fid).status_code == 404)
    r = up(P, gid, "new.jpg", JPG)
    new_fid = r.get_json()["message"]["file"]["id"]
    chk("... but a photo posted after joining opens", S.get("/chat/f/%d?inline=1" % new_fid).status_code == 200)
    r = S.get("/chat/f/%d/thumb" % new_fid)
    chk("no thumbnail made: the thumb route serves the photo", r.status_code == 200 and r.data == JPG
        and r.mimetype == "image/jpeg" and r.headers.get("X-Content-Type-Options") == "nosniff")
    chk("before leaving: g07 opens it", R.get("/chat/f/%d?inline=1" % fid).status_code == 200)
    R.post("/chat/t/%d/leave" % gid, headers=H)
    chk("after leaving: 404", R.get("/chat/f/%d?inline=1" % fid).status_code == 404)
    chk("after leaving: thumb 404", R.get("/chat/f/%d/thumb" % fid).status_code == 404)
    chk("a member who left cannot upload", up(R, gid, "a.jpg", JPG).status_code == 404)


    rq = Q.post("/chat/t/%d/send" % gid, json={"body": "re", "reply_to": img_mid}, headers=H).get_json()["id"]
    r = Q.post("/chat/t/%d/m/%d/delete" % (gid, img_mid), headers=H)
    chk("someone else's photo: 403", r.status_code == 403)
    P.post("/chat/t/%d/m/%d/delete" % (gid, img_mid), headers=H)
    row = q("SELECT content_b64, thumb_b64, filename FROM chat_files WHERE id=?", fid)[0]
    chk("deleting the message wipes the bytes and the name",
        row["content_b64"] == "" and row["thumb_b64"] is None and row["filename"] == "", row)
    jj = [m for m in Q.get("/chat/t/%d/older?before=999999" % gid).get_json()["messages"] if m["id"] == rq]
    chk("quote of a deleted photo: no name, no kind",
        jj and jj[0]["reply"] == {"id": img_mid, "name": "", "text": "", "deleted": True, "file": None,
                                       "typed": False}, jj)
    chk("... and the file is 404 for everyone", Q.get("/chat/f/%d?inline=1" % fid).status_code == 404
        and P.get("/chat/f/%d/thumb" % fid).status_code == 404)
    msg = [m for m in Q.get("/chat/t/%d/older?before=999999" % gid).get_json()["messages"] if m["id"] == img_mid]
    chk("a deleted photo shows as deleted, no file", msg and msg[0]["deleted"] and msg[0]["file"] is None, msg)

    os.environ["TC_CHAT_FILES"] = "0"
    try:
        chk("TC_CHAT_FILES=0: upload 404", up(P, gid, "a.jpg", JPG).status_code == 404)
        chk("TC_CHAT_FILES=0: stored files and thumbs 404 too", Q.get("/chat/f/%d?inline=1" % pid).status_code == 404
            and S.get("/chat/f/%d/thumb" % new_fid).status_code == 404)
        ms = Q.get("/chat/t/%d/older?before=999999" % gid).get_json()["messages"]
        chk("TC_CHAT_FILES=0: no file cards", any(m["kind"] == "file" for m in ms) and all(m["file"] is None for m in ms))
        page = P.get("/chat/t/%d" % gid).get_data(as_text=True)
        chk("TC_CHAT_FILES=0: no paperclip, data.files false", 'id="chatClip"' not in page and '"files": false' in page)
    finally:
        os.environ.pop("TC_CHAT_FILES", None)
    page = P.get("/chat/t/%d" % gid).get_data(as_text=True)
    chk("back on: paperclip + file input", 'id="chatClip"' in page and 'id="chatFile"' in page)
    chk("back on: files open again", Q.get("/chat/f/%d?inline=1" % pid).status_code == 200)

    print("\n--- 15. reply to a message ------------------------------------------")
    q1 = P.post("/chat/t/%d/send" % gid, json={"body": "where is the " + "long " * 40 + "list?"}, headers=H).get_json()["id"]
    r = Q.post("/chat/t/%d/send" % gid, json={"body": "here", "reply_to": q1}, headers=H)
    rm = r.get_json()["message"]
    chk("reply stored", q("SELECT reply_to FROM chat_messages WHERE id=?", rm["id"])[0]["reply_to"] == q1)
    qt = rm.get("reply") or {}
    chk("message carries the quote {id, name, text <=120, deleted}",
        qt.get("id") == q1 and qt.get("name") == "G05 Test" and qt.get("text", "").startswith("where is the")
        and len(qt.get("text", "")) == 120 and qt.get("deleted") is False and qt.get("file") is None
        and qt.get("typed") is True, qt)
    dmid = q("SELECT id FROM chat_messages WHERE thread_id=? ORDER BY id LIMIT 1", dm)[0]["id"]
    for label, val in (("another chat's message", dmid), ("text", "abc"), ("a bool", True), ("negative", -1),
                       ("unknown id", 99999999), ("a system event", q("SELECT id FROM chat_messages WHERE thread_id=? "
                                                                      "AND kind='system'", gid)[0]["id"])):
        r = Q.post("/chat/t/%d/send" % gid, json={"body": "x", "reply_to": val}, headers=H)
        chk("reply_to ignored (" + label + "), message still sent",
            r.status_code == 200 and q("SELECT reply_to FROM chat_messages WHERE id=?", r.get_json()["id"])[0]["reply_to"] is None,
            r.get_json())
    r = S.post("/chat/t/%d/send" % gid, json={"body": "x", "reply_to": q1 - 10}, headers=H)
    chk("reply_to before my joining is ignored",
        q("SELECT reply_to FROM chat_messages WHERE id=?", r.get_json()["id"])[0]["reply_to"] is None)
    r = up(Q, gid, "answer.pdf", PDF, reply_to=q1)
    chk("upload accepts reply_to", r.status_code == 200 and (r.get_json()["message"]["reply"] or {}).get("id") == q1, r.get_json())
    pdf_mid = r.get_json()["id"]
    r = P.post("/chat/t/%d/send" % gid, json={"body": "ok", "reply_to": pdf_mid}, headers=H)
    qt = r.get_json()["message"]["reply"]
    chk("quote of a file: its name + file kind", qt["file"] == "file" and qt["text"] == "answer.pdf"
        and qt["typed"] is False, qt)
    card = {"id": 1, "sender": "x", "kind": "share", "body": "", "ref_kind": "pr", "ref_label": "PR-7", "deleted_at": None}
    chk("quote of a share card with no note: label, not typed (no translation)",
        chat._quote(card, {}, 0)["text"] == "PR-7" and chat._quote(card, {}, 0)["typed"] is False)
    chk("... with a note: typed", chat._quote(dict(card, body="see this"), {}, 0)["typed"] is True)
    new_mid = q("SELECT message_id FROM chat_files WHERE id=?", new_fid)[0]["message_id"]
    qt = P.post("/chat/t/%d/send" % gid, json={"body": "nice", "reply_to": new_mid}, headers=H).get_json()["message"]["reply"]
    chk("quote of a photo: file kind image, no text", qt["file"] == "image" and qt["text"] == "", qt)
    old_q = q("SELECT message_id FROM chat_files WHERE id=?", pid)[0]["message_id"]   # posted before g08 joined
    rr = Q.post("/chat/t/%d/send" % gid, json={"body": "about that pdf", "reply_to": old_q}, headers=H).get_json()["id"]
    jj = [m for m in S.get("/chat/t/%d/poll?after=%d&v=0" % (gid, rr - 1)).get_json()["messages"] if m["id"] == rr]
    chk("a later joiner sees the reply but not the older quoted text",
        jj and jj[0]["reply"]["deleted"] is True and jj[0]["reply"]["text"] == "" and jj[0]["reply"]["name"] == "", jj)
    jj = [m for m in Q.get("/chat/t/%d/poll?after=%d&v=0" % (gid, rr - 1)).get_json()["messages"] if m["id"] == rr]
    chk("... while an early member sees it", jj and jj[0]["reply"]["deleted"] is False, jj)
    P.post("/chat/t/%d/m/%d/delete" % (gid, q1), headers=H)
    jj = [m for m in Q.get("/chat/t/%d/older?before=999999" % gid).get_json()["messages"] if m["id"] == rm["id"]]
    chk("quote of a deleted message: deleted, no text", jj and jj[0]["reply"]["deleted"] and jj[0]["reply"]["text"] == "", jj)
    dmid2 = P.post("/chat/t/%d/send" % gid, json={"body": "gone"}, headers=H).get_json()["id"]
    P.post("/chat/t/%d/m/%d/delete" % (gid, dmid2), headers=H)
    rp = Q.post("/chat/t/%d/send" % gid, json={"body": "re", "reply_to": dmid2}, headers=H).get_json()["message"]["reply"]
    chk("reply to an already-deleted message: kept, shown as unavailable",
        rp and rp["id"] == dmid2 and rp["deleted"] is True and rp["text"] == "", rp)

    print("\n--- 16. seen ticks (read map) ---------------------------------------")
    last = P.post("/chat/t/%d/send" % pdm, json={"body": "seen?"}, headers=H).get_json()["id"]
    j = P.get("/chat/t/%d/poll?after=%d&v=1" % (pdm, last)).get_json()
    chk("poll carries the other members' [last_read_id, from_id], not mine",
        set(j.get("reads", {})) == {"g09"} and j["reads"]["g09"][0] < last, j.get("reads"))
    T.get("/chat/t/%d/poll?after=0&v=0" % pdm)
    chk("a hidden poll does not move last_read_id", P.get("/chat/t/%d/poll?after=%d&v=1" % (pdm, last)).get_json()["reads"]["g09"][0] < last)
    T.get("/chat/t/%d/poll?after=0&v=1" % pdm)
    chk("a visible poll does: the sender sees it read", P.get("/chat/t/%d/poll?after=%d&v=1" % (pdm, last)).get_json()["reads"]["g09"][0] >= last)
    page = P.get("/chat/t/%d" % gid).get_data(as_text=True)
    import re as _re
    mm = _re.search(r'<script type="application/json" id="chatData">(.*?)</script>', page, _re.S)
    pd = json.loads(mm.group(1)) if mm else {}
    chk("page data: reads for the current others (g07 left), names, files on",
        set(pd.get("reads", {})) == {"g06", "g08"} and pd["reads"]["g08"][1] > 0 and pd["reads"]["g06"][1] == 0
        and pd.get("names", {}).get("g08") == "G08 Test" and pd.get("files") is True, {k: pd.get(k) for k in ("reads", "names", "files")})

    print("\n--- 17. upload limits, odd reply ids, file push, schema upgrade -------")
    U10, U11, U12 = (client_for(u) for u in ("g10", "g11", "g12"))
    qd = U10.post("/chat/start", json={"to": ["g11"]}, headers=H).get_json()["id"]
    old_cap = chat.UPLOAD_DAY_MAX
    chat.UPLOAD_DAY_MAX = 3 * len(PDF)
    try:
        codes = [up(U10, qd, "q%d.pdf" % i, PDF).status_code for i in range(3)]
        r = up(U10, qd, "q3.pdf", PDF)
        chk("bytes one person uploads in 24 h are capped: 429 quota",
            codes == [200] * 3 and r.status_code == 429 and r.get_json()["error"] == "quota", (codes, r.get_json()))
        last_q = max(x["message_id"] for x in q("SELECT message_id FROM chat_files WHERE uploader='g10'"))
        U10.post("/chat/t/%d/m/%d/delete" % (qd, last_q), headers=H)
        chk("... deleting one does not give its bytes back", up(U10, qd, "q4.pdf", PDF).status_code == 429)
        chk("... someone else still uploads", up(U11, qd, "q5.pdf", PDF).status_code == 200)
    finally:
        chat.UPLOAD_DAY_MAX = old_cap
    chk("... and text still sends", U10.post("/chat/t/%d/send" % qd, json={"body": "hi"}, headers=H).status_code == 200)
    r = up(U11, qd, "c.jpg", JPG, caption="x" * (chat.MAX_TEXT + 1))
    chk("upload caption too long: 400 too_long", r.status_code == 400 and r.get_json()["error"] == "too_long", r.get_json())
    for v in (2 ** 70, str(2 ** 70), -2 ** 70, 2 ** 31):
        r = U11.post("/chat/t/%d/send" % qd, json={"body": "x", "reply_to": v}, headers=H)
        chk("reply_to %s...: ignored, message sent" % str(v)[:6], r.status_code == 200
            and q("SELECT reply_to FROM chat_messages WHERE id=?", r.get_json()["id"])[0]["reply_to"] is None, r.status_code)
    r = up(U11, qd, "o.pdf", PDF, reply_to=str(2 ** 70))
    chk("upload with a huge reply_to: sent, reply ignored", r.status_code == 200 and r.get_json()["message"]["reply"] is None)
    rd = U12.post("/chat/start", json={"to": ["g13"]}, headers=H).get_json()["id"]
    codes = [up(U12, rd, "r%d.jpg" % i, JPG).status_code for i in range(31)]
    chk("uploads count in the 30 a minute limit", codes[:30] == [200] * 30 and codes[30] == 429, codes)

    G13 = client_for("g13")
    gg = G13.post("/chat/start", json={"to": ["g14", "g15"]}, headers=H).get_json()["id"]
    c = get_db()
    try:
        c.execute("UPDATE users SET is_active=0 WHERE username='g15'")
        c.commit()
        rd_ = G13.get("/chat/t/%d/poll?after=0&v=1" % gg).get_json()["reads"]
        c.execute("UPDATE users SET is_active=1 WHERE username='g15'")
        c.commit()
    finally:
        c.close()
    chk("read map: a disabled member is left out (ticks can still turn 'Seen'); each entry has the name",
        set(rd_) == {"g14"} and rd_["g14"][2] == "G14 Test", rd_)

    if have_push:
        chat._VIEWING.clear()
        U16 = client_for("g16")
        bt = U16.post("/chat/start", json={"to": ["bob"]}, headers=H).get_json()["id"]
        drain()
        n0 = len(SENT)
        up(U16, bt, "pic.jpg", JPG)
        wait_sent(n0 + 1)
        up(U16, bt, "plan.pdf", PDF)
        wait_sent(n0 + 2)
        bodies = sorted(x[1]["body"] for x in SENT[n0:] if x[1].get("tag") == "tc-chat-%d" % bt)
        chk("push: 'Photo' for a photo, 'File: name' for a file", bodies == ["File: plan.pdf", "Photo"], bodies)
        bell = q("SELECT message FROM notifications WHERE module='chat' AND target_user='bob' AND ext_key=?", "chat:%d" % bt)
        chk("bob's bell: 'File', never the name", [b["message"] for b in bell] == ["File"], bell)
    chk("no file name in any chat bell row", not q("SELECT id FROM notifications WHERE module='chat' AND "
                                                    "(message LIKE '%.pdf%' OR message LIKE '%.jpg%')"))

    print("\n--- 18. reactions -----------------------------------------------------")
    from app.chat.services import REACTIONS as RXS
    P17, P18, P19, P20 = (client_for(u) for u in ("g17", "g18", "g19", "g20"))
    rg = P17.post("/chat/start", json={"to": ["g18", "bob", "g19"], "title": "Rx"}, headers=H).get_json()["id"]
    r1 = P17.post("/chat/t/%d/send" % rg, json={"body": "shift starts at 8"}, headers=H).get_json()["id"]
    page = P18.get("/chat/t/%d" % rg).get_data(as_text=True)
    mm = _re.search(r'<script type="application/json" id="chatData">(.*?)</script>', page, _re.S)
    pd = json.loads(mm.group(1)) if mm else {}
    chk("page data: the six emoji, rx cursor 0, not muted",
        pd.get("emoji") == list(RXS) and len(RXS) == 6 and pd.get("rx") == 0 and pd.get("muted") is None,
        {k: pd.get(k) for k in ("emoji", "rx", "muted")})

    def RX(cl, mid, e, tid=None):
        return cl.post("/chat/t/%d/m/%d/react" % (tid or rg, mid), json={"emoji": e}, headers=H)

    for bad in ("\U0001F44E", "", "x", 5, None, [RXS[0]], RXS[0] * 2, "<b>"):
        r = RX(P18, r1, bad)
        chk("react refuses %r (400 invalid)" % (bad,), r.status_code == 400 and r.get_json()["error"] == "invalid",
            (r.status_code, r.get_json()))
    chk("react without CSRF -> 400", P18.post("/chat/t/%d/m/%d/react" % (rg, r1), json={"emoji": RXS[0]}).status_code == 400
        and not q("SELECT id FROM chat_reactions"))
    bells0 = len(q("SELECT id FROM notifications WHERE module='chat'"))
    drain()
    sent0 = len(SENT)
    r = RX(P18, r1, RXS[0])
    chk("react: ok + the message's chips (count, mine, who)", r.status_code == 200 and r.get_json()["reactions"]
        == [{"e": RXS[0], "n": 1, "mine": True, "who": ["G18 Test"]}], r.get_json())
    r = RX(P19, r1, RXS[0])
    chk("a second person, same emoji: n 2", r.get_json()["reactions"]
        == [{"e": RXS[0], "n": 2, "mine": True, "who": ["G18 Test", "G19 Test"]}], r.get_json())
    r = RX(P18, r1, RXS[2])
    chk("another emoji REPLACES mine (one per person), chips in the fixed order", r.get_json()["reactions"]
        == [{"e": RXS[0], "n": 1, "mine": False, "who": ["G19 Test"]}, {"e": RXS[2], "n": 1, "mine": True, "who": ["G18 Test"]}],
        r.get_json())
    chk("... one row per person per message",
        len(q("SELECT id FROM chat_reactions WHERE message_id=? AND username='g18'", r1)) == 1)
    r = RX(P18, r1, RXS[2])
    chk("the same emoji again takes it back", r.get_json()["reactions"] == [{"e": RXS[0], "n": 1, "mine": False, "who": ["G19 Test"]}]
        and q("SELECT emoji FROM chat_reactions WHERE message_id=? AND username='g18'", r1) == [{"emoji": ""}], r.get_json())
    time.sleep(0.2)
    chk("reactions make no bell row and no push", len(q("SELECT id FROM notifications WHERE module='chat'")) == bells0
        and len(SENT) == sent0)
    sid = q("SELECT id FROM chat_messages WHERE thread_id=? AND kind='system'", rg)[0]["id"]
    chk("not on a system event (403)", RX(P18, sid, RXS[0]).status_code == 403)
    gone_id = P17.post("/chat/t/%d/send" % rg, json={"body": "oops"}, headers=H).get_json()["id"]
    P17.post("/chat/t/%d/m/%d/delete" % (rg, gone_id), headers=H)
    chk("not on a deleted message (403)", RX(P18, gone_id, RXS[0]).status_code == 403)
    chk("a message of another chat: 404", RX(P18, m1, RXS[0]).status_code == 404)
    chk("a huge message id: 404", RX(P18, 2 ** 70, RXS[0]).status_code == 404)
    chk("non-member: react 404", RX(C, r1, RXS[0]).status_code == 404)
    j = P17.get("/chat/t/%d/poll?after=%d&v=0&rx=0" % (rg, gone_id)).get_json()
    rx0 = j.get("rx")
    chk("poll(rx=0): the touched messages' chips + the new cursor",
        j.get("reactions") == {str(r1): [{"e": RXS[0], "n": 1, "mine": False, "who": ["G19 Test"]}]}
        and rx0 == q("SELECT MAX(id) AS m FROM chat_reactions")[0]["m"], j)
    j = P17.get("/chat/t/%d/poll?after=%d&v=0&rx=%d" % (rg, gone_id, rx0)).get_json()
    chk("poll(rx=newest): nothing to deliver", j.get("reactions") == {} and j.get("rx") == rx0, j)
    for bad in ("\u00b2", "1\u00b2", "\u0663", "9" * 30, "9" * 5000, "-1", " 1"):
        codes = (P17.get("/chat/t/%d/poll" % rg, query_string={"after": bad, "rx": bad, "v": "0"}).status_code,
                 P17.get("/chat/t/%d/older" % rg, query_string={"before": bad}).status_code)
        chk("poll / older with id %r: 200, not 500" % bad[:12], codes == (200, 200), codes)
    chk("poll without rx (an old page): no reaction work", "reactions" not in
        P17.get("/chat/t/%d/poll?after=%d&v=0" % (rg, gone_id)).get_json())
    RX(P19, r1, RXS[0])
    j = P17.get("/chat/t/%d/poll?after=%d&v=0&rx=%d" % (rg, gone_id, rx0)).get_json()
    chk("a taken-back reaction is delivered too (empty chips), cursor moves",
        j.get("reactions") == {str(r1): []} and j["rx"] > rx0, j)
    RX(P18, r1, RXS[1])
    ms = P17.get("/chat/t/%d/older?before=%d" % (rg, r1 + 1)).get_json()["messages"]
    chk("messages carry their reactions (page / older / poll)", [m["reactions"] for m in ms if m["id"] == r1]
        == [[{"e": RXS[1], "n": 1, "mine": False, "who": ["G18 Test"]}]], ms)
    P17.post("/chat/t/%d/add" % rg, json={"to": ["g20"]}, headers=H)
    chk("someone added later cannot react to older messages (404)", RX(P20, r1, RXS[0]).status_code == 404)
    r2 = P17.post("/chat/t/%d/send" % rg, json={"body": "welcome g20"}, headers=H).get_json()["id"]
    RX(P20, r2, RXS[4])
    RX(P18, r1, RXS[3])
    j = P20.get("/chat/t/%d/poll?after=%d&v=0&rx=0" % (rg, r2)).get_json()
    chk("poll: a later joiner gets changes only for messages it may see",
        set(j.get("reactions", {})) == {str(r2)}, j.get("reactions"))
    old_lim = chat.RX_PER_MIN
    chat.RX_PER_MIN = 2
    chat._RX_RATE.clear()
    try:
        codes = [RX(P19, r2, RXS[0]).status_code for _ in range(3)]
    finally:
        chat.RX_PER_MIN = old_lim
        chat._RX_RATE.clear()
    chk("reaction changes are rate limited (429 slow_down)", codes == [200, 200, 429], codes)

    print("\n--- 19. mute ----------------------------------------------------------")

    def MU(cl, v, tid=None):
        return cl.post("/chat/t/%d/mute" % (tid or rg), json={"for": v}, headers=H)

    for bad in ("2h", "", None, 5, ["8h"], "OFF"):
        r = MU(B, bad)
        chk("mute refuses %r (400)" % (bad,), r.status_code == 400, r.get_json())
    chk("non-member: mute 404", MU(C, "8h").status_code == 404)
    r = MU(B, "8h")
    mu = q("SELECT muted_until FROM chat_members WHERE thread_id=? AND username='bob'", rg)[0]["muted_until"]
    chk("mute 8h: stored about 8 h ahead, the page gets the end time",
        r.get_json()["muted"] and len(r.get_json()["muted"]) == 16 and chat._ago(-8 * 3600 + 60) < mu <= chat._ago(-8 * 3600 - 5),
        (r.get_json(), mu))
    c = get_db()
    try:
        c.execute("DELETE FROM notifications WHERE module='chat'")
        c.commit()
    finally:
        c.close()
    chat._VIEWING.clear()
    drain()
    n0, s0 = B.get("/chat/unread").get_json()["n"], len(SENT)
    P17.post("/chat/t/%d/send" % rg, json={"body": "muted?"}, headers=H)
    drain()
    chk("muted: no bell row", not q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob'"))
    chk("muted: no push", not [x for x in SENT[s0:] if x[1].get("tag") == "tc-chat-%d" % rg])
    chk("... the others still get theirs", q("SELECT id FROM notifications WHERE module='chat' AND target_user='g18'"))
    chk("muted: the unread count still moves", B.get("/chat/unread").get_json()["n"] == n0 + 1)
    hb = B.get("/chat").get_data(as_text=True)
    chk("inbox: the muted chat shows the bell-off mark", hb.count('class="chat-muted-ic"') == 1 and "#i-bell-off" in hb)
    tp = B.get("/chat/t/%d" % rg).get_data(as_text=True)
    chk("thread page: bell-off on the mute button, Unmute offered", 'id="chatMute"' in tp and "#i-bell-off" in tp
        and 'data-mute="off" data-i18n="chat.unmute">' in tp)
    chk("mute always", MU(B, "always").get_json()["muted"] == "always"
        and q("SELECT muted_until FROM chat_members WHERE thread_id=? AND username='bob'", rg)[0]["muted_until"] == chat.MUTE_ALWAYS)
    chk("mute 1w", MU(B, "1w").get_json()["muted"] is not None)
    r = MU(B, "off")
    chk("unmute: null", r.get_json()["muted"] is None
        and q("SELECT muted_until FROM chat_members WHERE thread_id=? AND username='bob'", rg)[0]["muted_until"] is None)
    chat._VIEWING.clear()
    P17.post("/chat/t/%d/send" % rg, json={"body": "back on"}, headers=H)
    chk("unmuted: the bell row is back", q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob'"))
    c = get_db()
    try:
        c.execute("UPDATE chat_members SET muted_until=? WHERE thread_id=? AND username='bob'", (chat._ago(60), rg))
        c.execute("DELETE FROM notifications WHERE module='chat'")
        c.commit()
    finally:
        c.close()
    chat._VIEWING.clear()
    P17.post("/chat/t/%d/send" % rg, json={"body": "expired"}, headers=H)
    chk("a mute that ran out counts as off", q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob'")
        and not any(t["muted"] for t in chat.inbox(get_db(), "bob") if t["id"] == rg))

    print("\n--- 20. @mentions -----------------------------------------------------")
    MU(B, "always")
    c = get_db()
    try:
        c.execute("DELETE FROM notifications WHERE module='chat'")
        c.commit()
    finally:
        c.close()
    chat._VIEWING.clear()
    drain()
    s0 = len(SENT)
    r = P17.post("/chat/t/%d/send" % rg, headers=H, json={"body": "@Bob Test please check line 4",
                 "mentions": ["bob", "g18", "carol", "nobody", 5, None, {"x": 1}, "g17", "zed", "bob"]})
    mid = r.get_json()["id"]
    chk("send keeps only members whose @Name is in the text (not me, not outsiders, no doubles)",
        r.status_code == 200 and json.loads(q("SELECT mentions FROM chat_messages WHERE id=?", mid)[0]["mentions"]) == ["bob"],
        q("SELECT mentions FROM chat_messages WHERE id=?", mid))
    chk("the message carries [username, name] pairs", r.get_json()["message"]["mentions"] == [["bob", "Bob Test"]],
        r.get_json()["message"])
    bell = q("SELECT title, message FROM notifications WHERE module='chat' AND target_user='bob'")
    chk("a mention gets through bob's mute: bell 'X mentioned you', text still private",
        bell == [{"title": "G17 Test mentioned you", "message": "New message"}], bell)
    chk("... g18 (not mentioned) gets the normal bell title",
        [b["title"] for b in q("SELECT title FROM notifications WHERE module='chat' AND target_user='g18'")] == ["Message from G17 Test"])
    MU(B, "off")
    P18.post("/chat/t/%d/send" % rg, json={"body": "ok"}, headers=H)
    bell = sorted(b["title"] for b in q("SELECT title FROM notifications WHERE module='chat' AND target_user='bob'"))
    chk("a plain message after a mention does not replace the mention in the bell",
        bell == ["G17 Test mentioned you", "Message from G18 Test"], bell)
    B.get("/chat/t/%d" % rg)
    chk("opening the chat clears both bell rows", not q("SELECT id FROM notifications WHERE module='chat' AND target_user='bob'"))
    chat._VIEWING.clear()
    MU(B, "always")
    if have_push:
        wait_sent(s0 + 1)
        hit = [x[1] for x in SENT[s0:] if x[0].endswith("/bob") and x[1].get("tag") == "tc-chat-%d" % rg]
        chk("... and a push titled 'G17 Test mentioned you · Rx'", hit and hit[0]["title"] == "G17 Test mentioned you · Rx", hit)
    chat._VIEWING.clear()
    c = get_db()
    try:
        c.execute("DELETE FROM notifications WHERE module='chat'")
        c.execute("UPDATE users SET lang_pref='ar' WHERE username='bob'")
        c.commit()
    finally:
        c.close()
    P17.post("/chat/t/%d/send" % rg, json={"body": "@Bob Test ok?", "mentions": ["bob"]}, headers=H)
    chk("Arabic: 'X ذكرك'", [b["title"] for b in q("SELECT title FROM notifications WHERE target_user='bob' AND module='chat'")]
        == ["G17 Test ذكرك"])
    c = get_db()
    try:
        c.execute("UPDATE users SET lang_pref='en' WHERE username='bob'")
        c.commit()
    finally:
        c.close()
    chk("Turkish text is there", chat._TEXT["mention"]["tr"] % "X" == "X sizden bahsetti")
    for label, body, ments in (("name not in the text", "hello all", ["bob"]), ("not a list", "@Bob Test", "bob"),
                               ("a left member", "@G19 Test", ["g19"])):
        if label == "a left member":
            P19.post("/chat/t/%d/leave" % rg, headers=H)
        r = P17.post("/chat/t/%d/send" % rg, json={"body": body, "mentions": ments}, headers=H)
        chk("mention dropped: " + label, r.status_code == 200
            and q("SELECT mentions FROM chat_messages WHERE id=?", r.get_json()["id"])[0]["mentions"] is None, r.get_json())
    t0 = time.time()
    r = P17.post("/chat/t/%d/send" % rg, json={"body": "@Bob Test", "mentions": ["u%d" % i for i in range(5000)]}, headers=H)
    chk("a huge mentions list: sent at once, nothing kept", r.status_code == 200 and time.time() - t0 < 2
        and q("SELECT mentions FROM chat_messages WHERE id=?", r.get_json()["id"])[0]["mentions"] is None)
    d17 = P17.post("/chat/start", json={"to": ["g18"]}, headers=H).get_json()["id"]
    r = P17.post("/chat/t/%d/send" % d17, json={"body": "@G18 Test hi", "mentions": ["g18"]}, headers=H)
    chk("direct chat: mentions ignored", q("SELECT mentions FROM chat_messages WHERE id=?", r.get_json()["id"])[0]["mentions"] is None)
    r = up(P17, rg, "m.pdf", PDF, caption="@Bob Test the file", mentions="bob")
    chk("upload caption takes mentions", r.status_code == 200 and r.get_json()["message"]["mentions"] == [["bob", "Bob Test"]],
        r.get_json())
    c = get_db()
    try:
        c.execute("UPDATE users SET full_name=? WHERE username='g18'", ('<img src=x onerror=alert(1)>',))
        c.commit()
    finally:
        c.close()
    evil = P17.post("/chat/t/%d/send" % rg, headers=H, json={"body": "@<img src=x onerror=alert(1)> </script><b>x</b>",
                                                              "mentions": ["g18"]}).get_json()
    chk("a name with HTML is still matched as text", evil["message"]["mentions"] == [["g18", "<img src=x onerror=alert(1)>"]], evil)
    tp = B.get("/chat/t/%d" % rg).get_data(as_text=True)
    chk("... and never lands in the page as HTML", "<img src=x" not in tp and "</script><b>" not in tp)
    c = get_db()
    try:
        c.execute("UPDATE users SET full_name='G18 Test' WHERE username='g18'")
        c.commit()
    finally:
        c.close()
    MU(B, "off")



    print("\n--- 21. voice messages ----------------------------------------------")
    c = get_db()
    try:
        for name, lang in (("vic", "en"), ("wes", "ar"), ("xia", "tr")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, created_at, is_active) "
                      "VALUES (?,?,?,?,?,?,1)", (name, "x", name.title() + " Test", "normal_user", lang, utcnow()))
        c.commit()
        ids.update({r["username"]: r["id"] for r in c.execute("SELECT id, username FROM users")})
    finally:
        c.close()
    V, W, X = client_for("vic"), client_for("wes"), client_for("xia")
    vg = V.post("/chat/start", json={"to": ["wes", "xia"], "title": "Voice"}, headers=H).get_json()["id"]
    chat._VIEWING.clear()
    WEBM = b"\x1a\x45\xdf\xa3" + b"\x9f\x42\x86\x81\x01" + bytes(range(256)) * 4
    OGG = b"OggS\0\2" + b"\0" * 200
    M4A = b"\0\0\0\x1cftypM4A \0\0\0\0" + b"\0" * 200
    r = up(V, vg, "anything.bin", WEBM, voice=1, duration=3)
    j = r.get_json()
    vf = (j.get("message") or {}).get("file") or {}
    chk("voice upload (WebM): kind audio, name voice.webm, length kept",
        r.status_code == 200 and vf.get("kind") == "audio" and vf.get("name") == "voice.webm" and vf.get("dur") == 3, j)
    chk("stored as audio/webm", q("SELECT content_type FROM chat_files WHERE id=?", vf.get("id"))[0]["content_type"]
        == "audio/webm")
    for raw, mime, ext in ((OGG, "audio/ogg", "ogg"), (M4A, "audio/mp4", "m4a")):
        r = up(V, vg, "v", raw, voice=1, duration=2)
        f = r.get_json()["message"]["file"] if r.status_code == 200 else {}
        chk("voice accepted by its bytes: " + mime, f.get("name") == "voice." + ext and q(
            "SELECT content_type FROM chat_files WHERE id=?", f.get("id"))[0]["content_type"] == mime, r.get_json())
    for label, name, raw, form in (("a PDF sent as voice", "v.webm", PDF, {"voice": 1}),
                                   ("HTML renamed .webm", "x.webm", b"<html><script>x</script>" + b"\0" * 50, {"voice": 1}),
                                   ("a JPEG sent as voice", "v.m4a", JPG, {"voice": 1}),
                                   ("audio without voice=1", "x.webm", WEBM, {}),
                                   ("audio named .pdf, no voice=1", "x.pdf", OGG, {})):
        r = up(V, vg, name, raw, **form)
        chk("refused: " + label, r.status_code == 400 and r.get_json().get("error") == "bad_type", r.get_json())
    for sent, want in ((999, 120), (-5, 1), ("abc", 1), (None, 1), ("7.6", 7), ("1e400", 1)):
        form = {"voice": 1} if sent is None else {"voice": 1, "duration": sent}
        r = up(V, vg, "v", OGG, **form)
        chk("duration %r -> %d" % (sent, want), r.status_code == 200 and r.get_json()["message"]["file"]["dur"] == want,
            r.get_json())
    r = up(V, vg, "v", WEBM + b"\0" * (8 * 1024 * 1024), voice=1, duration=5)
    chk("voice over 8 MB: 413", r.status_code == 413 and r.get_json()["error"] == "too_large", r.get_json())
    bell = {b["target_user"]: b["message"] for b in q(
        "SELECT target_user, message FROM notifications WHERE module='chat' AND ext_key=?", "chat:%d" % vg)}
    chk("bell: 'Voice message' in each reader's language, never a file name",
        bell == {"wes": "\u0631\u0633\u0627\u0644\u0629 \u0635\u0648\u062a\u064a\u0629", "xia": "Sesli mesaj"}, bell)
    chk("push / inbox preview: Voice message", chat.preview("file", "", "voice.ogg", "en", ref_kind="audio") == "Voice message")
    c = get_db()
    try:
        pv = [t for t in chat.inbox(c, "wes") if t["id"] == vg][0]["last"]["text"]
    finally:
        c.close()
    chk("inbox preview in Arabic", pv == "\u0631\u0633\u0627\u0644\u0629 \u0635\u0648\u062a\u064a\u0629", pv)
    fid = vf["id"]
    r = W.get("/chat/f/%d?inline=1" % fid)
    chk("member: the whole voice note, audio/webm, Accept-Ranges, nosniff, private",
        r.status_code == 200 and r.data == WEBM and r.mimetype == "audio/webm"
        and r.headers.get("Accept-Ranges") == "bytes" and r.headers.get("X-Content-Type-Options") == "nosniff"
        and "private" in r.headers.get("Cache-Control", ""), (r.status_code, dict(r.headers)))
    r = W.get("/chat/f/%d?inline=1" % fid, headers={"Range": "bytes=0-1"})
    chk("Range bytes=0-1: 206, two bytes, Content-Range", r.status_code == 206 and r.data == WEBM[:2]
        and r.headers.get("Content-Range") == "bytes 0-1/%d" % len(WEBM), (r.status_code, dict(r.headers)))
    r = W.get("/chat/f/%d" % fid, headers={"Range": "bytes=100-"})
    chk("open-ended range (no query): 206, the tail", r.status_code == 206 and r.data == WEBM[100:], r.status_code)
    r = W.get("/chat/f/%d" % fid, headers={"Range": "bytes=99999-"})
    chk("range past the end: 416", r.status_code == 416, r.status_code)
    chk("?download=1 still downloads", "attachment" in W.get("/chat/f/%d?download=1" % fid).headers.get("Content-Disposition", ""))
    chk("non-member: voice 404, with a Range too", E.get("/chat/f/%d?inline=1" % fid).status_code == 404
        and E.get("/chat/f/%d" % fid, headers={"Range": "bytes=0-1"}).status_code == 404)
    chk("voice has no thumbnail", W.get("/chat/f/%d/thumb" % fid).status_code == 404)
    vmid = j["id"]
    rq = W.post("/chat/t/%d/send" % vg, json={"body": "ok", "reply_to": vmid}, headers=H).get_json()
    chk("a reply quotes it as audio (no name)", rq["message"]["reply"]["file"] == "audio"
        and rq["message"]["reply"]["text"] == "", rq["message"]["reply"])
    os.environ["TC_CHAT_FILES"] = "0"
    try:
        chk("TC_CHAT_FILES=0: voice upload 404", up(V, vg, "v", OGG, voice=1).status_code == 404)
        chk("TC_CHAT_FILES=0: stored voice 404", W.get("/chat/f/%d?inline=1" % fid).status_code == 404)
        chk("TC_CHAT_FILES=0: no mic button", 'id="chatMic"' not in V.get("/chat/t/%d" % vg).get_data(as_text=True))
    finally:
        os.environ.pop("TC_CHAT_FILES", None)
    V.post("/chat/t/%d/m/%d/delete" % (vg, vmid), headers=H)
    chk("deleting it wipes the bytes; 404 after", q("SELECT content_b64 FROM chat_files WHERE id=?", fid)[0]["content_b64"] == ""
        and W.get("/chat/f/%d?inline=1" % fid).status_code == 404)

    print("\n--- 22. typing ------------------------------------------------------")
    chat._TYPING.clear()

    def typ(cl, state, tid=vg, hdr=True):
        return cl.post("/chat/t/%d/typing" % tid, json={"state": state}, headers=H if hdr else {})

    def who(cl, tid=vg):
        return cl.get("/chat/t/%d/poll?after=999999&v=1" % tid).get_json().get("typing")

    chk("nobody typing: empty list", who(V) == [])
    chk("POST /typing: 200", typ(W, "text").status_code == 200)
    chk("others see 'Wes Test' typing", who(V) == [{"name": "Wes Test", "state": "text"}], who(V))
    chk("... never me", who(W) == [])
    typ(X, "voice")
    chk("two people, one recording", sorted(who(V), key=lambda t: t["name"])
        == [{"name": "Wes Test", "state": "text"}, {"name": "Xia Test", "state": "voice"}], who(V))
    typ(X, "off")
    chk("'off' clears it", who(V) == [{"name": "Wes Test", "state": "text"}])
    typ(X, "<b>dance</b>")
    chk("an unknown state counts as off", who(V) == [{"name": "Wes Test", "state": "text"}])
    W.post("/chat/t/%d/send" % vg, json={"body": "done"}, headers=H)
    chk("sending a message clears it", who(V) == [])
    typ(W, "text")
    with chat._TYPING_LOCK:
        chat._TYPING[(vg, "wes")] = ("text", time.monotonic() - chat.TYPING_TTL - 1)
    chk("older than 6 s: gone", who(V) == [])
    typ(X, "text")
    chk("... and pruned on the next ping", (vg, "wes") not in chat._TYPING and (vg, "xia") in chat._TYPING)
    chk("non-member: 404", typ(E, "text").status_code == 404)
    chk("no CSRF: 400", typ(W, "text", hdr=False).status_code == 400)
    chk("anonymous: login redirect", typ(client_for(None), "text").status_code in (302, 400))
    dv = V.post("/chat/start", json={"to": ["wes"]}, headers=H).get_json()["id"]
    typ(W, "text")
    chk("typing in one thread does not show in another", who(V, dv) == [] and who(V) != [], who(V, dv))
    from app.chat import routes as chat_routes
    seen_sql, real_db = [], chat_routes.get_db

    class Spy:
        def __init__(self, cn):
            self.cn = cn

        def execute(self, sql, *a):
            seen_sql.append(sql)
            return self.cn.execute(sql, *a)

        def __getattr__(self, n):
            return getattr(self.cn, n)

    before = [q("SELECT COUNT(*) AS n FROM %s" % t)[0]["n"] for t in ("chat_messages", "chat_members", "notifications")]
    chat_routes.get_db = lambda: Spy(real_db())
    try:
        for _ in range(5):
            typ(W, "text")
            typ(W, "voice")
    finally:
        chat_routes.get_db = real_db
    after = [q("SELECT COUNT(*) AS n FROM %s" % t)[0]["n"] for t in ("chat_messages", "chat_members", "notifications")]
    chk("typing writes nothing: only SELECTs, no new rows", seen_sql and before == after
        and all(s.lstrip().upper().startswith("SELECT") for s in seen_sql), seen_sql[:4])
    c = get_db()
    try:
        c.execute("UPDATE chat_members SET left_at=? WHERE thread_id=? AND username='xia'", (utcnow(), vg))
        c.commit()
    finally:
        c.close()
    with chat._TYPING_LOCK:
        chat._TYPING[(vg, "xia")] = ("text", time.monotonic())
    chk("someone who left is not listed", all(t["name"] != "Xia Test" for t in who(V)), who(V))

    import sqlite3
    from app.chat import schema as chat_schema
    sc = sqlite3.connect(":memory:")
    sc.execute("CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id INTEGER NOT NULL, "
               "sender TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'text', body TEXT, ref_kind TEXT, ref_id INTEGER, "
               "ref_label TEXT, created_at TEXT, deleted_at TEXT)")
    sc.execute("INSERT INTO chat_messages (thread_id, sender, body) VALUES (1, 'a', 'old')")
    sc.commit()
    chat_schema.ensure_schema(sc)
    chat_schema.ensure_schema(sc)
    cols = [r[1] for r in sc.execute("PRAGMA table_info(chat_messages)")]
    chk("schema upgrade: adds reply_to, keeps rows, new tables + indexes, runs twice",
        "reply_to" in cols and sc.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 1
        and sc.execute("SELECT 1 FROM sqlite_master WHERE name='chat_files'").fetchone()
        and sc.execute("SELECT 1 FROM sqlite_master WHERE name='ix_chat_files_up'").fetchone(), cols)
    mcols = [r[1] for r in sc.execute("PRAGMA table_info(chat_members)")]
    chk("schema upgrade: mentions + muted_until columns, chat_reactions with its indexes",
        "mentions" in cols and "muted_until" in mcols
        and sc.execute("SELECT 1 FROM sqlite_master WHERE name='chat_reactions'").fetchone()
        and sc.execute("SELECT 1 FROM sqlite_master WHERE name='ix_chat_reactions_thread'").fetchone()
        and sc.execute("SELECT 1 FROM sqlite_master WHERE name='ix_chat_reactions_msg'").fetchone(), (cols, mcols))
    fcols = [r[1] for r in sc.execute("PRAGMA table_info(chat_files)")]
    chk("schema upgrade: chat_files.duration", "duration" in fcols, fcols)
    sc.close()

    print("\n%d passed, %d failed" % (COUNT["pass"], COUNT["fail"]))
    print("ALL PASS" if OK[0] else "SOME CHECKS FAILED")
    return 0 if OK[0] else 1


if __name__ == "__main__":
    sys.exit(run())

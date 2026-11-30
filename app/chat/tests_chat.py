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
stored verbatim and rendered escaped; global search and /my-work.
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

    print("\n%d passed, %d failed" % (COUNT["pass"], COUNT["fail"]))
    print("ALL PASS" if OK[0] else "SOME CHECKS FAILED")
    return 0 if OK[0] else 1


if __name__ == "__main__":
    sys.exit(run())

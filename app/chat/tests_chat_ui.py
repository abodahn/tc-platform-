"""In-app chat — the frontend: pages, entry points, helpers, i18n, JS.

    PYTHONIOENCODING=utf-8 python -m app.chat.tests_chat_ui

Throwaway SQLite DB + Flask test client (nothing leaves this machine). Proves:
the top-bar messages button, user-menu link and chat.js are on every page for a
signed-in user; the inbox renders empty and with rows (unread badge, preview,
filter data); the thread page carries valid JSON data, the composer, call
buttons only when calls are on, group actions for the creator; the Share button
is on the PR and ticket pages and the "just created" prompt shows once; the
templates compile; the service worker collapses chat pushes per thread; every
chat.* key used exists in en/ar/tr, the files stay CRLF with the same keys;
node --check on both scripts.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

OK = [True]
COUNT = {"pass": 0, "fail": 0}
ROOT = Path(__file__).resolve().parents[2]


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    COUNT["pass" if cond else "fail"] += 1
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)[:300]) if extra else ""))


def run():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("TC_CHAT", None)
    os.environ["TC_CALLS"] = "all"
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="chatui_"), "c.db")
    try:
        import pywebpush
        pywebpush.webpush = lambda *a, **k: type("R", (), {"status_code": 201})()
    except Exception:
        pass
    from app import create_app
    from app.db import get_db, utcnow

    app = create_app()
    app.testing = True
    conn = get_db()
    for name, role in (("alice", "normal_user"), ("bob", "normal_user"), ("carol", "normal_user"),
                       ("dave", "maintenance_manager")):
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, "
                     "created_at, is_active) VALUES (?,?,?,?,?,?,1)",
                     (name, "x", name.title() + " Test", role, "en", utcnow()))
    conn.execute("INSERT INTO pr_requests (pr_no, title, requester, status) VALUES (?,?,?,?)",
                 ("PR-UI-9", "Title", "alice", "pending"))
    conn.commit()
    ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    pr_id = conn.execute("SELECT id FROM pr_requests WHERE pr_no='PR-UI-9'").fetchone()["id"]
    conn.close()

    def client_for(username):
        c = app.test_client()
        with c.session_transaction() as s:
            s["uid"] = ids[username]
            s["ep"] = 0
            s["_csrf_token"] = "tok"
        return c

    H = {"X-CSRF-Token": "tok"}
    A, B = client_for("alice"), client_for("bob")

    print("\n--- 1. top bar + script --------------------------------------------")
    html = A.get("/chat").get_data(as_text=True)
    chk("messages button in the top bar", 'id="chatBtn"' in html and 'id="chatBadge"' in html)
    chk("chat.js loaded", "js/chat.js" in html)
    chk("user menu links to /chat", 'href="/chat"' in html and 'data-i18n="nav.chat"' in html)
    chk("chat / send / share icons in the sprite", all('id="i-%s"' % i in html for i in ("chat", "send", "share")))
    chk("sidebar has Messages", 'data-i18n="nav.chat"' in html)

    print("\n--- 2. inbox -------------------------------------------------------")
    chk("empty inbox teaches the feature", 'data-i18n="chat.empty"' in html and "data-chat-new" in html)
    dm = A.post("/chat/start", json={"to": ["bob"]}, headers=H).get_json()["id"]
    A.post("/chat/t/%d/send" % dm, json={"body": "first line"}, headers=H)
    grp = A.post("/chat/start", json={"to": ["bob", "carol"], "title": "Night shift"}, headers=H).get_json()["id"]
    hb = B.get("/chat").get_data(as_text=True)
    rows_n = len(re.findall(r'class="chat-item(?: is-unread)?"', hb))
    chk("rows for both chats", rows_n == 2, rows_n)
    chk("unread chat is bold with a badge", "is-unread" in hb and 'class="chat-unread"' in hb)
    chk("preview shows the last message", "first line" in hb)
    chk("group row: event preview + group avatar", 'data-i18n="chat.sys.created"' in hb and "chat-av grp" in hb)
    chk("filter box + data-find", 'id="chatFind"' in hb and 'data-find="night shift' in hb)

    print("\n--- 3. thread page --------------------------------------------------")
    r = A.get("/chat/t/%d" % grp)
    rt = r.get_data(as_text=True)
    chk("thread renders", r.status_code == 200 and 'id="chatThread"' in rt)
    m = re.search(r'<script type="application/json" id="chatData">(.*?)</script>', rt, re.S)
    data = json.loads(m.group(1)) if m else {}
    chk("data JSON: id, kind, members, messages, today",
        data.get("id") == grp and data.get("kind") == "group" and set(data.get("members", [])) == {"alice", "bob", "carol"}
        and data.get("messages") and data.get("today"), data)
    chk("composer + send + older + chat-thread.js",
        all(s in rt for s in ('id="chatInput"', 'id="chatSend"', 'id="chatOlder"', "js/chat-thread.js")))
    chk("creator sees add + leave", 'id="chatAdd"' in rt and 'id="chatLeave"' in rt)
    chk("composer: paperclip + file input (photos, camera, documents, several at once)",
        'id="chatClip"' in rt and 'id="chatFile"' in rt and 'multiple' in rt
        and 'accept="image/*,.pdf,.xlsx,.xls,.docx,.doc,.csv' in rt)
    chk("composer: reply bar (hidden) with name, snippet, cancel",
        all(s in rt for s in ('id="chatReply" hidden', 'id="chatReplyName"', 'id="chatReplyText"', 'id="chatReplyX"')))
    chk("data JSON: reads map, names, files on", isinstance(data.get("reads"), dict) and set(data["reads"]) == {"bob", "carol"}
        and data.get("names", {}).get("bob") == "Bob Test" and data.get("files") is True, data)
    chk("clip / reply / double-tick icons in the sprite", all('id="i-%s"' % i in rt for i in ("clip", "reply", "checks")))
    chk("composer: mic button (hidden until the script shows it) + recorder bar with timer, trash, send",
        all(s in rt for s in ('id="chatMic" hidden', 'id="chatRec" hidden', 'id="chatRecT"', 'id="chatRecX"',
                              'id="chatRecSend"', 'data-i18n="chat.recording"')))
    chk("header: typing slot (hidden, polite live region)", 'id="chatTyping" aria-live="polite" hidden' in rt)
    chk("play / pause / trash / mic icons in the sprite", all('id="i-%s"' % i in rt for i in ("play", "pause", "trash", "mic")))
    rb = B.get("/chat/t/%d" % grp).get_data(as_text=True)
    chk("a member sees leave, not add", 'id="chatLeave"' in rb and 'id="chatAdd"' not in rb)
    chk("call buttons (calls on, 2 others)", rt.count("data-call-now") == 2 and 'data-call-mode="video"' in rt)
    rd = A.get("/chat/t/%d" % dm).get_data(as_text=True)
    m = re.search(r"data-call-people='([^']*)'", rd)
    chk("direct: call carries the other person", m and json.loads(m.group(1).replace("&#34;", '"'))
        == [{"username": "bob", "name": "Bob Test"}], m and m.group(1))
    chk("direct: no group actions", 'id="chatLeave"' not in rd)
    os.environ["TC_CALLS"] = "0"
    try:
        chk("no call buttons when calls are off", "data-call-now" not in A.get("/chat/t/%d" % dm).get_data(as_text=True))
    finally:
        os.environ["TC_CALLS"] = "all"
    # pilot mode: alice may call, bob may not -> no buttons (the call would fail with unknown_user)
    os.environ["TC_CALLS"] = ""
    c2 = get_db()
    c2.execute("UPDATE users SET extra_perms=? WHERE username='alice'", ('["make_calls"]',))
    c2.commit()
    try:
        chk("no call buttons when the other person cannot take calls",
            "data-call-now" not in A.get("/chat/t/%d" % dm).get_data(as_text=True))
        c2.execute("UPDATE users SET extra_perms=? WHERE username='bob'", ('["make_calls"]',))
        c2.commit()
        chk("call buttons once both can take calls",
            A.get("/chat/t/%d" % dm).get_data(as_text=True).count("data-call-now") == 2)
    finally:
        c2.execute("UPDATE users SET extra_perms=NULL WHERE username IN ('alice','bob')")
        c2.commit()
        c2.close()
        os.environ["TC_CALLS"] = "all"
    chk("Back goes to the inbox", 'data-parent="/chat"' in rd)
    chk("mute: bell button + menu with 8 h / week / always (+ hidden Unmute)",
        all(s in rt for s in ('id="chatMute"', 'id="chatMuteMenu" hidden', 'data-mute="8h"', 'data-mute="1w"',
                              'data-mute="always"', 'data-mute="off" data-i18n="chat.unmute" hidden', "#i-bell")))
    chk("mute is there in a direct chat too", 'id="chatMute"' in rd)
    chk("bell-off icon in the sprite", 'id="i-bell-off"' in rt)
    chk("@mention list: in a group composer, not in a direct chat", 'id="chatMent"' in rt and 'id="chatMent"' not in rd)
    chk("data JSON: six reaction emoji, rx cursor, muted", len(data.get("emoji") or []) == 6 and data.get("rx") == 0
        and "muted" in data, data)
    A.post("/chat/t/%d/mute" % grp, json={"for": "always"}, headers=H)
    chk("muted chat: bell-off in its inbox row", A.get("/chat").get_data(as_text=True).count('class="chat-muted-ic"') == 1)
    rt2 = A.get("/chat/t/%d" % grp).get_data(as_text=True)
    chk("muted chat: bell-off on the button, Unmute shown",
        '<use href="#i-bell-off">' in rt2 and 'data-mute="off" data-i18n="chat.unmute">' in rt2)
    A.post("/chat/t/%d/mute" % grp, json={"for": "off"}, headers=H)

    print("\n--- 4. share entry points ---------------------------------------------")
    from app.chat import routes as cr
    with app.test_request_context("/"):
        from flask import session
        session["chat_new"] = "pr:%d" % pr_id
        chk("just-created prompt: false for another record", cr.chat_just_created("pr", pr_id + 1) is False)
        chk("just-created prompt: true once", cr.chat_just_created("pr", pr_id) is True)
        chk("... then gone", cr.chat_just_created("pr", pr_id) is False)
    src = (ROOT / "app/routes/approvals.py").read_text(encoding="utf-8")
    chk("creating a request sets the prompt", '_s["chat_new"] = "pr:%s" % pr_id' in src)
    with A.session_transaction() as s:
        s["chat_new"] = "pr:%d" % pr_id
    r = A.get("/procurement/pr/%d" % pr_id)
    pt = r.get_data(as_text=True)
    if r.status_code == 200:
        chk("PR page: Share button", 'data-chat-share data-share-kind="pr"' in pt and 'data-share-id="%d"' % pr_id in pt)
        chk("PR page: the just-created prompt", 'data-i18n="chat.share_hint"' in pt)
        chk("PR page: prompt shows once", 'data-i18n="chat.share_hint"' not in A.get("/procurement/pr/%d" % pr_id).get_data(as_text=True))
    else:
        chk("PR page renders for its requester", False, r.status_code)
    for t in ("approvals/detail.html", "maintenance/ticket_detail.html"):
        s = (ROOT / "app/templates" / t).read_text(encoding="utf-8")
        chk(t + ": Share button behind chat_on", "{% if chat_on %}" in s and "data-chat-share" in s)
    for t in ("chat/inbox.html", "chat/thread.html", "chat/_bits.html", "approvals/detail.html",
              "maintenance/ticket_detail.html", "my_work.html", "base.html"):
        try:
            app.jinja_env.get_template(t)
            chk("template compiles: " + t, True)
        except Exception as e:
            chk("template compiles: " + t, False, e)

    print("\n--- 5. service worker -------------------------------------------------")
    sw = (ROOT / "app/static/sw.js").read_text(encoding="utf-8")
    chk("sw handles kind 'chat' (tag per thread, relays to pages)",
        'd.kind === "chat"' in sw and '"tc-chat"' in sw and 'type: "tc-chat"' in sw)

    print("\n--- 6. i18n -----------------------------------------------------------")
    dicts = {}
    for lang in ("en", "ar", "tr"):
        raw = (ROOT / ("app/static/i18n/%s.json" % lang)).read_bytes()
        chk(lang + ".json stays CRLF", raw.count(b"\n") == raw.count(b"\r\n"))
        dicts[lang] = json.loads(raw.decode("utf-8"))
    chk("same keys in en/ar/tr", set(dicts["en"]) == set(dicts["ar"]) == set(dicts["tr"]))
    used = set()
    srcs = list((ROOT / "app/templates/chat").glob("*.html")) + [
        ROOT / "app/static/js/chat.js", ROOT / "app/static/js/chat-thread.js", ROOT / "app/templates/base.html",
        ROOT / "app/templates/my_work.html", ROOT / "app/templates/approvals/detail.html",
        ROOT / "app/templates/maintenance/ticket_detail.html"]
    for f in srcs:
        used |= set(re.findall(r"[\"'](chat\.[a-z_]+(?:\.[a-z_]+)*)[\"']", f.read_text(encoding="utf-8")))
    # built at runtime: chat.sys.<event>, chat.ref.<kind>
    used = (used | {"chat.sys.created", "chat.sys.added", "chat.sys.left", "chat.ref.pr", "chat.ref.ticket",
                    "nav.chat"}) - {"chat.js", "chat.inbox", "chat.thread"}
    for lang, d in dicts.items():
        miss = sorted(k for k in used if not (d.get(k) or "").strip())
        chk("every chat.* key used is in " + lang, not miss, miss)
    new = ("chat.attach", "chat.photo", "chat.file_n", "chat.uploading", "chat.retry", "chat.cancel",
           "chat.upload_failed", "chat.err.too_large", "chat.err.bad_type", "chat.err.five", "chat.sent",
           "chat.seen", "chat.seen_by", "chat.reply", "chat.reply_cancel", "chat.not_loaded", "chat.unavailable",
           "chat.err.quota")
    chk("photo / tick / reply keys in en, ar, tr", all((d.get(k) or "").strip() for d in dicts.values() for k in new)
        and all("{n}" in d["chat.seen_by"] and "{m}" in d["chat.seen_by"] and "{n}" in d["chat.file_n"] for d in dicts.values()))

    print("\n--- 7. JavaScript -----------------------------------------------------")
    node = shutil.which("node")
    if not node:
        print("  SKIP  node not installed")
    for js in ("chat.js", "chat-thread.js"):
        src = (ROOT / "app/static/js" / js).read_text(encoding="utf-8")
        chk(js + ": no emoji", not re.search("[\U0001F300-\U0001FAFF☀-➿]", src))
        chk(js + ": no innerHTML", "innerHTML" not in src)
        if node:
            p = subprocess.run([node, "--check", str(ROOT / "app/static/js" / js)], capture_output=True, text=True)
            chk(js + ": node --check", p.returncode == 0, p.stderr)
    src = (ROOT / "app/static/js/chat-thread.js").read_text(encoding="utf-8")
    m = re.search(r"function seenBy\(m\) \{.*?\n  \}", src, re.S)
    chk("chat-thread.js: seenBy found", m)
    if node and m:   # d joined AT message 10 (from_id 10): it never saw it
        prog = ("var reads = {a: [10, 0], b: [5, 0], c: [20, 12], d: [30, 10]};\n" + m.group(0)
                + "\nconsole.log(JSON.stringify(seenBy({id: 10})));")
        p = subprocess.run([node, "-e", prog], capture_output=True, text=True)
        chk("seen ticks: only people there when it was sent count; read = last_read_id >= id",
            p.stdout.strip() == '{"all":["a","b"],"seen":["a"]}', p.stdout + p.stderr)
    chk("upload status is not a live region (no percent read out)", 'chat-up-st"); st.setAttribute("role"' not in src)
    chk("phones: a long press opens Reply / Delete (a photo too)", "contextmenu" in src and "s.held" in src)
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")
    rules = re.findall(r"\.chat-(?:quote|reply)[^{]*\{[^}]*\}", css)
    opt = re.search(r"\.chat-rx-opt \{([^}]*)\}", css)
    chk("reaction picker: 44 px tap targets", opt and "width: 44px" in opt.group(1) and "height: 44px" in opt.group(1))
    chk("reactions: picker in the action row, chips, react call, rx cursor in the poll",
        all(s in src for s in ('"chat-rx-pick"', '"chat-rx-chip', '"/react"', '"&rx=" + rx', "data.emoji")))
    chk("mentions: list from the read map, usernames sent with text and caption",
        all(s in src for s in ("mentions: ments", 'fd.append("mentions"', "chat-ment-tag", "MENT_RE")))
    chk("mute: POST /mute with the four options", '"/mute"' in src and 'getAttribute("data-mute")' in src)
    chk("voice: MediaRecorder with the three types in order, 2 min cap, tracks stopped, voice=1 + duration",
        all(s in src for s in ('"audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"', "VOICE_MAX = 120",
                               "t.stop()", 'fd.append("voice", "1")', 'fd.append("duration"', "getUserMedia")))
    chk("voice: one player at a time, Range-friendly inline URL", "new Audio(" in src and '"?inline=1"' in src
        and "old.a.pause()" in src)
    chk("typing: POST /typing at most every 3 s, 'voice' while recording, cleared after 6 s",
        all(s in src for s in ('"/typing"', "< 3000", 'ping("voice")', "6000", "paintTyping(j.typing)")))
    m3 = re.search(r"function fmtDur\(s\) \{.*?\}\n", src)
    if node and m3:
        p = subprocess.run([node, "-e", m3.group(0) + "console.log([0, 5.9, 61, 120].map(fmtDur).join(' '))"],
                           capture_output=True, text=True)
        chk("voice timer format m:ss", p.stdout.strip() == "0:00 0:05 1:01 2:00", p.stdout + p.stderr)
    m2 = re.search(r"function reEsc\(s\) \{.*?\n  function textNode\(p, m\) \{.*?\n  \}", src, re.S)
    chk("chat-thread.js: textNode found", m2)
    if node and m2:   # mention highlight: split on the stored names only, regex characters escaped, mine marked
        prog = ("var data = {me: 'bob'}; var out = [];\n"
                "function el(t, c, x) { out.push([c, x]); return {}; }\n"
                "function linkify(p, t) { out.push(['', t]); }\n" + m2.group(0) +
                "\ntextNode({appendChild: function () {}}, {body: 'hi @A.B (x) and @Bob Test! @Al', "
                "mentions: [['ab', 'A.B (x)'], ['bob', 'Bob Test']]});\nconsole.log(JSON.stringify(out));")
        p = subprocess.run([node, "-e", prog], capture_output=True, text=True)
        chk("mention highlight: names with regex characters, mine marked, the rest plain",
            p.stdout.strip() == '[["","hi "],["chat-ment-tag","@A.B (x)"],[""," and "],'
                                '["chat-ment-tag is-me","@Bob Test"],["","! @Al"]]', p.stdout + p.stderr)
    chk("quote + reply bar: no coloured side stripe", rules and not any("border-inline-start" in r for r in rules))

    print("\n%d passed, %d failed" % (COUNT["pass"], COUNT["fail"]))
    print("ALL PASS" if OK[0] else "SOME CHECKS FAILED")
    return 0 if OK[0] else 1


if __name__ == "__main__":
    sys.exit(run())

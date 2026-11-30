"""In-app calls — the frontend: pages, entry points, helpers, i18n, JS.

    PYTHONIOENCODING=utf-8 python -m app.calls.tests_calls_ui

Throwaway SQLite DB + Flask test client (nothing leaves this machine). Proves:
the top-bar call button and calls.js are on every page for a signed-in user and
gone with TC_CALLS=0; /calls renders empty and with rows (missed first, call
back buttons carry the people as JSON); the room page renders for members with
its data and script, 404 for others; /my-work shows the missed-calls block;
call_target / call_pr_targets resolve only active users other than me;
waiting_on carries usernames; the PR / ticket templates compile; the service
worker rings for kind 'call'; every calls.* key used exists in en/ar/tr, the
three files stay CRLF with the same keys; node --check on both scripts.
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
ROOT = Path(__file__).resolve().parents[2]


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)[:300]) if extra else ""))


def run():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ.pop("DATABASE_URL", None)
    os.environ["TC_CALLS"] = "all"   # these suites test the open feature; pilot gating has its own section
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="callsui_"), "c.db")
    try:
        import pywebpush
        pywebpush.webpush = lambda *a, **k: type("R", (), {"status_code": 201})()
    except Exception:
        pass
    from app import create_app
    from app.db import get_db, utcnow
    from app.calls import services as calls
    calls.SWEEP_EVERY = 0

    app = create_app()
    app.testing = True
    conn = get_db()
    for name, full, active in (("alice", "Alice Test", 1), ("bob", "Bob Test", 1), ("carol", "Twin Name", 1),
                               ("dave", "Twin Name", 1), ("zed", "Zed Test", 0)):
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, "
                     "created_at, is_active) VALUES (?,?,?,?,?,?,?)",
                     (name, "x", full, "normal_user", "en", utcnow(), active))
    conn.execute("INSERT INTO pr_requests (pr_no, title, requester, status) VALUES (?,?,?,?)",
                 ("PR-UI-1", "Title", "alice", "submitted"))
    conn.commit()
    ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    conn.close()

    def client_for(username):
        c = app.test_client()
        with c.session_transaction() as s:
            s["uid"] = ids[username]
            s["ep"] = 0
            s["_csrf_token"] = "tok"
        return c

    H = {"X-CSRF-Token": "tok"}
    A, B, CA = client_for("alice"), client_for("bob"), client_for("carol")

    def x(sql, *p):
        c = get_db()
        try:
            c.execute(sql, p)
            c.commit()
        finally:
            c.close()

    print("\n--- 1. top bar + script ------------------------------------------")
    html = A.get("/calls").get_data(as_text=True)
    chk("call button in the top bar", 'id="callBtn"' in html and "data-call-start" in html)
    chk("calls.js loaded for a signed-in user", "js/calls.js" in html)
    chk("user menu links to /calls", 'href="/calls"' in html)
    chk("phone icon in the sprite", 'id="i-phone"' in html and 'id="i-phone-off"' in html)
    os.environ["TC_CALLS"] = "0"
    try:
        html_off = A.get("/my-work").get_data(as_text=True)
        chk("TC_CALLS=0: no button, no script", 'id="callBtn"' not in html_off and "js/calls.js" not in html_off)
    finally:
        os.environ["TC_CALLS"] = "all"

    print("\n--- 2. history page ----------------------------------------------")
    chk("empty history teaches the feature", 'data-i18n="calls.empty"' in html and "calls.missed" not in html)
    code = A.post("/calls/start", headers=H, json={"to": ["bob"], "mode": "video", "context_kind": "pr",
                                                   "context_ref": "PR-UI-1"}
                  ).get_json()["code"]
    # bob never answers: make it a missed call
    x("UPDATE call_members SET invited_at=? WHERE username='bob'", calls._ago(120))
    c = get_db()
    try:
        calls.sweep(c, force=True)
    finally:
        c.close()
    hb = B.get("/calls")
    hbt = hb.get_data(as_text=True)
    chk("/calls renders with rows", hb.status_code == 200 and "call-row" in hbt, hb.status_code)
    chk("missed block shown first", hbt.find('data-i18n="calls.missed"') < hbt.find('data-i18n="calls.recent"')
        and "is-missed" in hbt)
    m = re.search(r"data-call-people='([^']*)'", hbt)
    ppl = json.loads(m.group(1).replace("&#34;", '"')) if m else None
    chk("call-back button carries the caller as JSON", ppl == [{"username": "alice", "name": "Alice Test"}], ppl)
    m = re.search(r"data-call-ctx='([^']*)'", hbt)
    ctx = json.loads(m.group(1)) if m else None
    chk("call-back keeps the context", ctx and ctx["ref"] == "PR-UI-1", ctx)
    chk("history shows the context label", "PR-UI-1" in hbt)

    print("\n--- 3. room page --------------------------------------------------")
    code2 = A.post("/calls/start", headers=H, json={"to": ["bob", "carol"], "mode": "audio"}).get_json()["code"]
    r = A.get("/calls/r/" + code2)
    rt = r.get_data(as_text=True)
    chk("room renders for a member", r.status_code == 200 and 'id="callRoom"' in rt, r.status_code)
    chk("room loads calls-room.js", "js/calls-room.js" in rt)
    m = re.search(r'<script type="application/json" id="callRoomData">(.*?)</script>', rt, re.S)
    view = json.loads(m.group(1)) if m else {}
    chk("room data is valid JSON with members", view.get("code") == code2 and len(view.get("members", [])) == 3, view)
    chk("voice room has no camera buttons", 'id="crCam"' not in rt and 'id="crMic"' in rt and 'id="crHang"' in rt)
    chk("data-me / data-mode set", 'data-me="alice"' in rt and 'data-mode="audio"' in rt)
    rv = B.get("/calls/r/" + code2).get_data(as_text=True)
    chk("callee sees state 'invited' (auto-join)", 'data-my-state="invited"' in rv)
    vid = A.post("/calls/start", headers=H, json={"to": ["bob"], "mode": "video"}).get_json()["code"]
    chk("video room has camera + flip + share", all(i in A.get("/calls/r/" + vid).get_data(as_text=True)
                                                    for i in ('id="crCam"', 'id="crFlip"', 'id="crShare"')))
    chk("non-member gets 404", client_for("dave").get("/calls/r/" + code2).status_code == 404)

    print("\n--- 4. /my-work --------------------------------------------------")
    mw = B.get("/my-work").get_data(as_text=True)
    chk("/my-work missed-calls block", 'data-i18n="calls.missed"' in mw and "call-row" in mw and 'href="/calls"' in mw)
    chk("no block without missed calls", "call-row" not in A.get("/my-work").get_data(as_text=True))

    print("\n--- 5. template helpers ------------------------------------------")
    from app.calls import routes as cr
    with app.test_request_context("/"):
        from flask import session
        session["uid"] = ids["alice"]
        session["ep"] = 0
        chk("username -> user", cr.call_target("bob") == {"username": "bob", "name": "Bob Test"})
        chk("unique full name -> user", (cr.call_target("Bob Test") or {}).get("username") == "bob")
        chk("ambiguous full name -> nobody", cr.call_target("Twin Name") is None)
        chk("me -> nobody", cr.call_target("alice") is None and cr.call_target("Alice Test") is None)
        chk("inactive -> nobody", cr.call_target("zed") is None)
        chk("user id wins", (cr.call_target("nonsense", user_id=ids["bob"]) or {}).get("username") == "bob")
        chk("empty -> nobody", cr.call_target(None) is None and cr.call_target("") is None)
        import app.approvals.services as asvc
        real = asvc.waiting_on
        asvc.waiting_on = lambda prs, steps_out=None: {7: {"users": ["bob", "alice", "zed", "carol"]}}
        try:
            got = [p["username"] for p in cr.call_pr_targets({"id": 7, "status": "pending"})]
        finally:
            asvc.waiting_on = real
        chk("PR targets: active signers, never me", got == ["bob", "carol"] or got == ["carol", "bob"], got)
        chk("PR helper: no PR -> []", cr.call_pr_targets(None) == [])
        os.environ["TC_CALLS"] = "0"
        try:
            chk("helpers silent when calls are off", cr.call_target("bob") is None)
        finally:
            os.environ["TC_CALLS"] = "all"
    w = asvc.waiting_on([{"id": 5, "status": "draft", "requester": "bob", "requester_name": "Bob Test"}])
    chk("waiting_on carries usernames (requester)", w[5].get("users") == ["bob"], w)
    for t in ("approvals/detail.html", "maintenance/ticket_detail.html", "calls/room.html",
              "calls/history.html", "calls/_row.html", "my_work.html", "base.html"):
        try:
            app.jinja_env.get_template(t)
            chk("template compiles: " + t, True)
        except Exception as e:
            chk("template compiles: " + t, False, e)

    print("\n--- 6. service worker -------------------------------------------")
    sw = (ROOT / "app/static/sw.js").read_text(encoding="utf-8")
    chk("sw rings for kind 'call'", 'd.kind === "call"' in sw and "requireInteraction = true" in sw
        and "vibrate" in sw and '"tc-call"' in sw)

    print("\n--- 7. i18n -------------------------------------------------------")
    dicts = {}
    for lang in ("en", "ar", "tr"):
        raw = (ROOT / ("app/static/i18n/%s.json" % lang)).read_bytes()
        chk(lang + ".json stays CRLF", raw.count(b"\n") == raw.count(b"\r\n"))
        dicts[lang] = json.loads(raw.decode("utf-8"))
    chk("same keys in en/ar/tr", set(dicts["en"]) == set(dicts["ar"]) == set(dicts["tr"]))
    used = set()
    srcs = list((ROOT / "app/templates/calls").glob("*.html")) + [
        ROOT / "app/static/js/calls.js", ROOT / "app/static/js/calls-room.js", ROOT / "app/templates/base.html",
        ROOT / "app/templates/my_work.html", ROOT / "app/templates/approvals/detail.html",
        ROOT / "app/templates/maintenance/ticket_detail.html"]
    for f in srcs:
        used |= set(re.findall(r"[\"'](calls\.[a-z_]+(?:\.[a-z_]+)*)[\"']", f.read_text(encoding="utf-8")))
    used = (used | {"calls.video_call", "calls.voice_call"}) - {"calls.history", "calls.room"}
    for lang, d in dicts.items():
        miss = sorted(k for k in used if not (d.get(k) or "").strip())
        chk("every calls.* key used is in " + lang, not miss, miss)

    print("\n--- 8. JavaScript -------------------------------------------------")
    node = shutil.which("node")
    if not node:
        print("  SKIP  node not installed")
    for js in ("calls.js", "calls-room.js"):
        src = (ROOT / "app/static/js" / js).read_text(encoding="utf-8")
        chk(js + ": no emoji", not re.search("[\U0001F300-\U0001FAFF☀-➿]", src))
        if node:
            p = subprocess.run([node, "--check", str(ROOT / "app/static/js" / js)], capture_output=True, text=True)
            chk(js + ": node --check", p.returncode == 0, p.stderr)

    print("\n" + ("ALL PASS" if OK[0] else "SOME CHECKS FAILED"))
    return 0 if OK[0] else 1


if __name__ == "__main__":
    sys.exit(run())

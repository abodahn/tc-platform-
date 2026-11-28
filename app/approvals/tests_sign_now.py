# -*- coding: utf-8 -*-
""""Sign now" from the email / bell (owner request 2026-11-28).

A sign prompt (new request to sign, day-2 and day-4 reminders) carries a Sign now
button to /procurement/pr/<id>?sign=1, as ONE branded HTML email per event in
the reader's language. ?sign=1 opens the page at the decision box only for
someone who may sign the current rung now. Logged out, the login keeps the
?sign=1 and still refuses an external next. No token / one-click signing.
SMTP is stubbed: no connection is ever opened.

    python -m app.approvals.tests_sign_now
"""
import sys
from urllib.parse import quote, unquote

from app.approvals.tests_reminder_emails import (SENT, _app, _ago, html_of, text_of)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    app = _app()
    from flask import g
    # requests run inside this app context, so g.user would leak between clients
    app.before_request(lambda: g.pop("user", None) and None)
    with app.app_context():
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        from app.approvals import services as svc, constants as C

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        pw = generate_password_hash("sn-test-pass")
        ids = {}

        def add(u, role):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                (u, pw, u, role, u + "@example.test"))
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            add("sn_" + stage, role)
            signer[stage] = {"username": "sn_" + stage, "role": role}
        add("sn_req", "executive_viewer")
        conn.commit()
        for r in conn.execute("SELECT id, username FROM users WHERE username LIKE 'sn_%'"):
            ids[r["username"]] = r["id"]
        for st in signer:
            signer[st]["id"] = ids[signer[st]["username"]]
        conn.close()
        reqr = {"username": "sn_req", "id": ids["sn_req"]}

        def q(sql, args=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

        def ex(sql, args=()):
            c = get_db()
            c.execute(sql, args)
            c.commit()
            c.close()

        def to(m):
            return {a.strip() for a in str(m["To"]).split(",")}

        def new_pr(title):
            SENT.clear()
            pid, _ = svc.create_pr({"title": title, "department": "IT", "currency": "EGP"},
                                   [{"item": "Toner", "unit": "Pcs", "qty": 10,
                                     "unit_price": 0}], reqr, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, reqr)
            assert good, msg
            return pid, list(SENT)

        def client(who=None):
            cl = app.test_client()
            if who:
                with cl.session_transaction() as s:
                    s["uid"] = ids[who]
            return cl

        svc.set_budget("IT", 10000000)
        svc.run_escalations()

        print("\n--- new request to sign: branded email with Sign now ---------")
        p1, sent = new_pr("Printer toner")
        pr1 = q("SELECT * FROM pr_requests WHERE id=?", (p1,))[0]
        url = "https://portal.example.test/procurement/pr/%d?sign=1" % p1
        mine = [m for m in sent if "sn_warehouse@example.test" in to(m)]
        ok("exactly one email to whose turn it is", len(mine) == 1,
           [(m["Subject"], m["To"]) for m in sent])
        h = html_of(mine[0]) if mine else ""
        ok("it is HTML (the branded shell)", "<!doctype html>" in h and "TC" in h, h[:200])
        ok("Sign now button to ?sign=1", 'href="%s"' % url in h and ">Sign now</a>" in h, h[-1500:])
        ok("bold sentence names the request", "<b>" in h and pr1["pr_no"] in h)
        ok("plain-text part carries the link", mine and ("Sign now: " + url) in text_of(mine[0]))
        ok("subject kept", mine and mine[0]["Subject"] == "[TC Platform] New request to sign",
           mine and mine[0]["Subject"])
        ok("normal importance (not a reminder)", mine and mine[0]["Importance"] is None)
        bell = q("SELECT link FROM notifications WHERE title='New request to sign' "
                 "AND target_user='sn_warehouse'")
        ok("bell link opens the signature panel",
           bell and bell[-1]["link"] == "/procurement/pr/%d?sign=1" % p1, bell)
        ok("requester gets no sign prompt", not any("sn_req@example.test" in to(m) for m in sent))

        print("\n--- Arabic reader -------------------------------------------")
        ex("UPDATE users SET lang_pref='ar' WHERE username='sn_warehouse'")
        p2, sent = new_pr("Cable ties")
        mine = [m for m in sent if "sn_warehouse@example.test" in to(m)]
        h = html_of(mine[0]) if mine else ""
        ok("one Arabic RTL email", len(mine) == 1 and 'dir="rtl"' in h, len(mine))
        ok("Arabic button + title", "وقّع الآن" in h and "طلب جديد محتاج توقيعك" in h, h[:600])
        ok("...still pointing at ?sign=1", "/procurement/pr/%d?sign=1" % p2 in h)
        ex("UPDATE users SET lang_pref='en' WHERE username='sn_warehouse'")

        print("\n--- day-2 / day-4 reminders carry Sign now ------------------")
        st = q("SELECT id FROM pr_steps WHERE pr_id=? AND status='pending' ORDER BY seq LIMIT 1",
               (p1,))[0]
        ex("UPDATE pr_steps SET activated_at=? WHERE id=?", (_ago(50), st["id"]))
        SENT.clear()
        svc.run_escalations()
        d2 = [m for m in SENT if "sn_warehouse@example.test" in to(m)]
        ok("day 2: one email with Sign now -> ?sign=1", len(d2) == 1
           and ">Sign now</a>" in html_of(d2[0]) and url in html_of(d2[0]),
           [(m["Subject"], m["To"]) for m in SENT])
        ok("day 2: overdue bell opens the signature panel", q(
            "SELECT 1 FROM notifications WHERE title='Approval overdue' AND target_user="
            "'sn_warehouse' AND link=?", ("/procurement/pr/%d?sign=1" % p1,)))
        ex("UPDATE pr_steps SET activated_at=? WHERE id=?", (_ago(100), st["id"]))
        SENT.clear()
        svc.run_escalations()
        d4 = [m for m in SENT if to(m) == {"sn_warehouse@example.test"}]
        ok("day 4: urgent email with Sign now -> ?sign=1", len(d4) == 1
           and ">Sign now</a>" in html_of(d4[0]) and url in html_of(d4[0]),
           [(m["Subject"], m["To"]) for m in SENT])
        heads = [m for m in SENT if to(m) == {"sn_warehouse_manager@example.test"}]
        ok("heads-up to the next rung keeps 'Open the request' (cannot sign yet)",
           heads and "Open the request" in html_of(heads[0])
           and "?sign=1" not in html_of(heads[0]), [m["To"] for m in SENT])

        print("\n--- detail page: ?sign=1 auto-opens only for a signer --------")
        page = "/procurement/pr/%d" % p1
        r = client("sn_warehouse").get(page + "?sign=1")
        body = r.get_data(as_text=True)
        ok("signer + ?sign=1: hook rendered", r.status_code == 200 and "data-sign-now" in body
           and "scrollIntoView" in body, r.status_code)
        ok("...and it stands down once the reader has moved", "if (moved) return;" in body)
        body = client("sn_warehouse").get(page).get_data(as_text=True)
        ok("signer without ?sign=1: no hook", "data-sign-now" not in body and 'id="prDecision"' in body)
        r = client("sn_purchasing").get(page + "?sign=1")   # warehouse_manager may sign Warehouse too
        body = r.get_data(as_text=True)
        ok("later-rung signer + ?sign=1: page opens normally, no hook",
           r.status_code == 200 and "data-sign-now" not in body, r.status_code)
        good, msg = svc.hold_request(p2, "waiting for a sample", signer["warehouse"])
        assert good, msg
        body = client("sn_warehouse").get("/procurement/pr/%d?sign=1" % p2).get_data(as_text=True)
        ok("held request + ?sign=1: no hook (nobody may sign it)", "data-sign-now" not in body)

        print("\n--- signing clears the ?sign=1 prompt ------------------------")
        p3, _ = new_pr("Pallet wrap")
        good, msg = svc.act_on_step(p3, signer["warehouse"], "approve")
        assert good, msg
        left = q("SELECT 1 FROM notifications WHERE link=? AND title='New request to sign' "
                 "AND target_user='sn_warehouse' AND COALESCE(is_read,0)=0",
                 ("/procurement/pr/%d?sign=1" % p3,))
        ok("the signer's own prompt is marked read", not left)

        print("\n--- send-back: the reopened rung gets Sign now ---------------")
        here = q("SELECT stage FROM pr_steps WHERE pr_id=? AND status='pending' ORDER BY seq "
                 "LIMIT 1", (p3,))[0]["stage"]
        wseq = q("SELECT seq FROM pr_steps WHERE pr_id=? AND stage='warehouse'", (p3,))[0]["seq"]
        SENT.clear()
        good, msg = svc.send_back(p3, wseq, "wrong quantity", signer[here])
        assert good, msg
        mine = [m for m in SENT if "sn_warehouse@example.test" in to(m)]
        ok("one email to the reopened rung, with Sign now -> ?sign=1", len(mine) == 1
           and ">Sign now</a>" in html_of(mine[0])
           and "/procurement/pr/%d?sign=1" % p3 in html_of(mine[0])
           and "wrong quantity" in html_of(mine[0]), [(m["Subject"], m["To"]) for m in SENT])
        ok("...bell is a sign prompt (?sign=1), not a second 'Sent back'", q(
            "SELECT 1 FROM notifications WHERE title='New request to sign' AND target_user="
            "'sn_warehouse' AND link=?", ("/procurement/pr/%d?sign=1" % p3,)) and not q(
            "SELECT 1 FROM notifications WHERE title LIKE 'Sent back%%' AND target_user="
            "'sn_warehouse' AND link LIKE ?", ("/procurement/pr/%d%%" % p3,)))
        ok("requester still told 'Sent back' (plain link)", q(
            "SELECT 1 FROM notifications WHERE title LIKE 'Sent back%%' AND target_user='sn_req' "
            "AND link=?", ("/procurement/pr/%d" % p3,)))
        ok("the sender gets no sign prompt", not any(
            signer[here]["username"] + "@example.test" in to(m) for m in SENT), here)

        print("\n--- login keeps ?sign=1, refuses an external next ------------")
        r = client().get(page + "?sign=1")
        loc = r.headers.get("Location", "")
        ok("logged out -> login with the full path as next",
           r.status_code in (301, 302) and "next=" + page + "?sign=1" in unquote(loc), loc)
        r = client().get(page)
        loc = r.headers.get("Location", "")
        ok("...a link with no query keeps a clean next",
           unquote(loc).endswith("next=" + page), loc)

        def login(nxt):
            cl = app.test_client()
            cl.get("/login")
            with cl.session_transaction() as s:
                tok = s.get("_csrf_token")
            return cl, cl.post("/login", data={"username": "sn_warehouse",
                                               "password": "sn-test-pass",
                                               "next": nxt, "_csrf": tok})
        cl = app.test_client()
        cl.get("/login?next=" + quote(page + "?sign=1"))
        with cl.session_transaction() as s:
            tok = s.get("_csrf_token")
        body = cl.post("/login", data={"username": "sn_warehouse", "password": "wrong",
                                       "next": page + "?sign=1", "_csrf": tok}
                       ).get_data(as_text=True)
        ok("a mistyped password keeps next (with ?sign=1) for the retry",
           'value="%s?sign=1"' % page in body, body[body.find('name="next"') - 80:][:200])
        cl, r = login(page + "?sign=1")
        loc = r.headers.get("Location", "")
        ok("after login: back on the same page with ?sign=1",
           loc.endswith(page + "?sign=1"), loc)
        ok("...and still needs the normal signature step (nothing signed by the link)",
           "data-sign-now" in cl.get(loc).get_data(as_text=True)
           and q("SELECT status FROM pr_steps WHERE id=?", (st["id"],))[0]["status"] == "pending")
        for hostile in ("//evil.example.com/x?sign=1", "/\\evil.example.com",
                        "https://evil.example.com/?sign=1", "/\t/evil.example.com",
                        "/\n/evil.example.com"):
            _, r = login(hostile)
            loc = r.headers.get("Location", "")
            ok("external next %r refused" % hostile, "evil.example.com" not in loc, loc)

    print("\n" + ("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
          + " (%d/%d)" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

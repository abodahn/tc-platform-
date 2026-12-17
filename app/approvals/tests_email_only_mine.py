# -*- coding: utf-8 -*-
"""'Email only what needs this person' (owner request 2026-12-08, the CFO).

A user whose notif_prefs carry only_mine=true is emailed only when something is
his: a request waiting for HIS signature, or his step overdue (day 2 / day 4 /
aging). Every other email (comments, heads-up, re-approval, payment broadcasts,
the weekly digest) skips him; his bell rows stay. A normal user is unchanged.
The admin Edit-user dialog sets the flag; the profile email toggle keeps it.
SMTP is stubbed: no connection is ever opened.

    python -m app.approvals.tests_email_only_mine
"""
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SENT = []


class FakeSMTP:
    """Captures messages; never touches the network."""
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **k):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        SENT.append(msg)


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="onlymine_"), "o.db")
    config.Config.DATABASE_URL = ""  # config read DATABASE_URL/TC_DATABASE_URL at import: never a real DB
    from app import create_app
    from app.approvals import services as _whs  # noqa: E402
    _whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified
    app = create_app()
    from app.services import alerts as AL
    AL.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
    config.Config.SMTP_HOST = "smtp.example.test"
    config.Config.SMTP_USER = ""
    config.Config.PUBLIC_URL = "https://portal.example.test"
    return app


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


OM, NORMAL = "om_store@example.test", "rm_warehouse@example.test"
MINE = json.dumps({"email": True, "only_mine": True})


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, constants as C, aging, digest, vendors

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")

        def add(u, role, prefs=None):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, notif_prefs, created_at) "
                "VALUES (?,?,?,?,1,?,'en',?,'2026-01-01')",
                (u, "x", u, role, u + "@example.test", prefs))
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            add("rm_" + stage, role)
            signer[stage] = {"username": "rm_" + stage, "role": role}
        add("om_store", "storekeeper", MINE)                       # the 'CFO': only his own
        add("om_whm", signer["warehouse_manager"]["role"], MINE)
        add("rm_admin", "super_admin")
        add("rm_req", "executive_viewer")
        add("om_edit", "storekeeper", json.dumps({"email": True, "x": 1}))
        conn.execute("INSERT INTO proc_vendors (name, is_active, created_at) "
                     "VALUES ('OM Vendor',1,'2026-01-01')")
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
        conn.close()
        reqr = {"username": "rm_req", "id": ids["rm_req"]}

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

        def cur(pid):
            return q("SELECT s.* FROM pr_steps s JOIN pr_requests p ON p.id=s.pr_id "
                     "WHERE s.pr_id=? AND s.seq=p.current_seq AND s.status='pending'", (pid,))[0]

        def to(m):
            return {a.strip() for a in str(m["To"]).split(",")}

        def got(addr, needle):
            """Did `addr` receive an email whose subject or text contains needle?"""
            for m in SENT:
                if addr in to(m):
                    body = m.get_body(("plain",))
                    if needle in str(m["Subject"]) or (body and needle in body.get_content()):
                        return True
            return False

        def bell(user, title_part):
            return q("SELECT 1 FROM notifications WHERE target_user=? AND title LIKE ?",
                     (user, "%" + title_part + "%"))

        svc.set_budget("IT", 10000000)
        svc.run_escalations()          # anything the seed left pending is out of the way

        print("\n--- sign prompt (his signature) -----------------------------")
        SENT.clear()
        pid, _ = svc.create_pr({"title": "Toner", "department": "IT", "currency": "EGP"},
                               [{"item": "Toner", "unit": "Pcs", "qty": 10, "unit_price": 0}],
                               reqr, submit=False, priced=False)
        good, msg = svc.submit_pr(pid, reqr)
        assert good, msg
        pr = q("SELECT * FROM pr_requests WHERE id=?", (pid,))[0]
        ok("only_mine user gets the sign prompt", got(OM, pr["pr_no"]), [(m["Subject"], m["To"]) for m in SENT])
        ok("normal user gets the sign prompt", got(NORMAL, pr["pr_no"]))

        print("\n--- comment (not his) ---------------------------------------")
        SENT.clear()
        good, msg = vendors.add_comment(pid, "please hurry", reqr)
        assert good, msg
        ok("only_mine user: no comment email", not got(OM, "comment"), [m["To"] for m in SENT])
        ok("...but the comment bell is kept", bell("om_store", "New comment"))
        ok("normal user still gets the comment email", got(NORMAL, "comment"), [m["To"] for m in SENT])

        print("\n--- day 2 / day 4 / aging (his step overdue) ----------------")
        ex("UPDATE pr_steps SET activated_at=? WHERE id=?", (_ago(50), cur(pid)["id"]))
        SENT.clear()
        svc.run_escalations()
        ok("day 2: only_mine user emailed", got(OM, pr["pr_no"]), [(m["Subject"], m["To"]) for m in SENT])
        ok("day 2: normal user emailed", got(NORMAL, pr["pr_no"]))
        ex("UPDATE pr_steps SET activated_at=? WHERE id=?", (_ago(100), cur(pid)["id"]))
        SENT.clear()
        svc.run_escalations()
        urgent = [m for m in SENT if m["Importance"] == "High"]
        ok("day 4: only_mine user emailed", any(OM in to(m) for m in urgent), [m["To"] for m in SENT])
        ok("day 4: normal user emailed", any(NORMAL in to(m) for m in urgent))
        heads = [m for m in SENT if m["Importance"] is None and pr["pr_no"] in str(m["Subject"])]
        ok("heads-up (not his yet): only_mine WHM skipped",
           not any("om_whm@example.test" in to(m) for m in heads), [m["To"] for m in heads])
        ok("...normal WHM still gets the heads-up",
           any("rm_warehouse_manager@example.test" in to(m) for m in heads), [m["To"] for m in SENT])
        ok("...and the heads-up bell is kept for the only_mine WHM", bell("om_whm", "Coming to you"))
        SENT.clear()
        aging.run_aging_alerts()
        ok("aging: only_mine user emailed", got(OM, "Approval waiting"), [(m["Subject"], m["To"]) for m in SENT])
        ok("aging: normal user emailed", got(NORMAL, "Approval waiting"))

        print("\n--- broadcasts that are not his -----------------------------")
        for title in ("Invoice ready for payment", "Re-approval needed on X"):
            SENT.clear()
            c = get_db()
            svc.notify_users(c, ["om_store", "rm_warehouse"], "info", title, "body",
                             link=svc._pr_link(pid))
            c.commit()
            c.close()
            ok(title + ": only_mine skipped", not got(OM, title.split()[0]), [m["To"] for m in SENT])
            ok(title + ": normal user emailed", got(NORMAL, title.split()[0]))
            ok(title + ": bell kept for only_mine", bell("om_store", title))

        print("\n--- signatures withdrawn: back on his desk -------------------")
        c = get_db()
        steps = c.execute("SELECT * FROM pr_steps WHERE pr_id=? ORDER BY seq", (pid,)).fetchall()
        pivot = max(r["seq"] for r in steps if r["stage"] in C.DEMAND_STAGES
                    or r["stage"] == svc.PRICING_GATE_STAGE)
        above = [r for r in steps if r["seq"] > pivot and r["stage"] != C.ITEM_CONTROL_STAGE]
        his, top = above[0], above[-1]
        assert top["seq"] > his["seq"], [(r["seq"], r["stage"]) for r in steps]
        c.execute("UPDATE pr_steps SET status='approved', approver_user='om_store' WHERE id=?",
                  (his["id"],))
        c.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (top["seq"], pid))
        before = dict(svc._commercial_terms(c, pid), grand=-1.0)   # the total changed
        pr2 = c.execute("SELECT * FROM pr_requests WHERE id=?", (pid,)).fetchone()
        SENT.clear()
        n = svc._withdraw_signatures_on_changed_terms(c, pr2, before, "rm_req", "", "test")
        c.commit()
        c.close()
        ok("his signature withdrawn, his step current again",
           n >= 1 and cur(pid)["id"] == his["id"], (n, cur(pid)))
        ok("only_mine signer emailed 'Re-approval needed' (his signature)",
           got(OM, "Re-approval needed"), [(m["Subject"], m["To"]) for m in SENT])
        ok("requester still emailed (default prefs)", got("rm_req@example.test", "Re-approval needed"))

        print("\n--- weekly digest -------------------------------------------")
        SENT.clear()
        rows = q("SELECT * FROM users WHERE username IN ('om_store','rm_warehouse')")
        digest.send(rows)
        ok("digest skips only_mine", not any(OM in to(m) for m in SENT), [m["To"] for m in SENT])
        ok("digest still reaches the normal user", any(NORMAL in to(m) for m in SENT))

        print("\n--- admin Edit user + profile toggle ------------------------")
        from flask import g

        def call(name, method, url, **kw):
            g.pop("user", None)    # the outer app context's g is shared with each request
            cli = app.test_client()
            with cli.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = ids[name], 0, "tok"
            return getattr(cli, method)(url, **kw)

        def prefs(u):
            return json.loads(q("SELECT notif_prefs FROM users WHERE username=?", (u,))[0]["notif_prefs"])

        form = {"full_name": "om_edit", "email": "om_edit@example.test", "role": "storekeeper",
                "_csrf": "tok"}
        r = call("rm_admin", "post", "/admin/users/%d/edit" % ids["om_edit"],
                 data=dict(form, only_mine="1"))
        ok("admin edit saved (redirect)", r.status_code == 302, r.status_code)
        ok("only_mine set, other keys merged", prefs("om_edit") == {"email": True, "x": 1, "only_mine": True},
           prefs("om_edit"))
        ok("audit text records it", q("SELECT 1 FROM audit_logs WHERE action='user_edit' "
                                      "AND detail LIKE '%email only mine=on%'"))
        page = call("rm_admin", "get", "/admin/").get_data(as_text=True)
        ok("Edit dialog has the checkbox + prefill data", 'name="only_mine"' in page
           and "only_mine" in page.split('data-username="om_edit"')[1][:400])
        r = call("om_edit", "post", "/profile/notifications", json={"email": False},
                 headers={"X-CSRF-Token": "tok"})
        ok("profile toggle keeps only_mine, email off wins",
           r.status_code == 200 and prefs("om_edit") == {"email": False, "x": 1, "only_mine": True},
           (r.status_code, prefs("om_edit")))
        ok("email off: not even personal mail", not svc._email_enabled(json.dumps(prefs("om_edit")), True))
        call("rm_admin", "post", "/admin/users/%d/edit" % ids["om_edit"], data=form)
        ok("unticked: only_mine cleared, email choice kept",
           prefs("om_edit") == {"email": False, "x": 1, "only_mine": False}, prefs("om_edit"))
        # Admin "No emails at all" (owner 2026-12-17: stop the CEO's emails)
        ok("Edit dialog has the no-emails box", 'name="email_off"' in page)
        call("rm_admin", "post", "/admin/users/%d/edit" % ids["om_edit"],
             data=dict(form, email_off_shown="1"))
        ok("box shown + unticked: emails back on", prefs("om_edit")["email"] is True, prefs("om_edit"))
        call("rm_admin", "post", "/admin/users/%d/edit" % ids["om_edit"],
             data=dict(form, email_off_shown="1", email_off="1"))
        ok("ticked: no emails, not even personal ones", prefs("om_edit")["email"] is False
           and not svc._email_enabled(json.dumps(prefs("om_edit")), True), prefs("om_edit"))
        ok("audit records it", q("SELECT 1 FROM audit_logs WHERE action='user_edit' "
                                 "AND detail LIKE '%emails=off%'"))

    print("\n" + ("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
          + " (%d/%d)" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

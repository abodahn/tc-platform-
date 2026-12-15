# -*- coding: utf-8 -*-
"""Reminder button (owner 2026-12-15): buzz whose turn it is on a request stuck
2+ days at one signature. Throwaway SQLite DB; no SMTP, no push service.

    python -m app.approvals.tests_remind
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="buzz_"), "b.db")
    config.Config.DATABASE_URL = ""
    config.Config.SMTP_HOST = ""
    from app import create_app
    from app.approvals import services as svc
    svc.wh_fields_missing = lambda items: []
    app = create_app()
    with app.app_context():
        from flask import g
        from app.db import get_db
        from app.approvals import constants as C, remind as R, notif_text as NT
        from app.services import push as P

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "created_at) VALUES (?,?,?,?,1,'2026-01-01')",
                         ("bz_" + stage, "x", "BZ " + stage, role))
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                     "created_at) VALUES ('bz_req','x','BZ Requester','executive_viewer',1,'2026-01-01')")
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                     "created_at) VALUES ('bz_out','x','BZ Outsider','executive_viewer',1,'2026-01-01')")
        conn.commit()
        U = {r["username"]: dict(r) for r in conn.execute("SELECT * FROM users WHERE is_active=1")}
        conn.close()
        req, out = U["bz_req"], U["bz_out"]

        def q(sql, a=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, a).fetchall()]
            finally:
                c.close()

        def ex(sql, a=()):
            c = get_db()
            c.execute(sql, a)
            c.commit()
            c.close()

        svc.set_budget("IT", 10000000)
        pid, _ = svc.create_pr({"title": "Toner", "department": "IT", "currency": "EGP"},
                               [{"item": "Toner", "unit": "Pcs", "qty": 2, "unit_price": 0}],
                               req, submit=False, priced=False)
        good, msg = svc.submit_pr(pid, req)
        assert good, msg
        pr = q("SELECT * FROM pr_requests WHERE id=?", (pid,))[0]
        step = q("SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
                 (pid, pr["current_seq"]))[0]

        def age(hours):
            ex("UPDATE pr_steps SET activated_at=? WHERE id=?", (_ago(hours), step["id"]))

        def steps():
            return q("SELECT * FROM pr_steps WHERE pr_id=?", (pid,))

        def prow():
            return q("SELECT * FROM pr_requests WHERE id=?", (pid,))[0]

        print("\n--- not yet due --------------------------------------------")
        age(10)
        ok("10h: no button", R.page_state(prow(), steps(), req) is None)
        ok("10h: send refused (not_due)", R.send(pid, req) == (False, "not_due"))

        print("\n--- due after 2 days ---------------------------------------")
        age(50)
        st = R.page_state(prow(), steps(), req)
        ok("50h: requester sees the button, 2 days", st == {"days": 2, "sent": False}, st)
        c = get_db()
        targets = R._targets(c, prow())
        c.close()
        ok("someone to remind (not the requester)", targets and "bz_req" not in targets, targets)
        me = U[sorted(targets)[0]]
        ok("whose turn it is sees no button", R.page_state(prow(), steps(), me) is None)
        ok("outsider cannot send (forbidden)", R.send(pid, out) == (False, "forbidden"))
        ok("whose turn it is cannot buzz themselves", R.send(pid, me) == (False, "nobody"))

        ok("requester sends it", R.send(pid, req) == (True, "sent"))
        rows = q("SELECT * FROM notifications WHERE title=?", ("Reminder: " + pr["pr_no"],))
        ok("one critical row per person whose turn it is",
           {r["target_user"] for r in rows} == targets and all(r["severity"] == "critical" for r in rows),
           rows)
        ok("row links to the sign panel and carries the buzz mark",
           rows and rows[0]["link"] == svc._sign_link(pid) + "&buzz=1", rows and rows[0]["link"])
        ok("message names who is waiting and how long",
           rows and "BZ Requester is waiting on" in rows[0]["message"] and "for 2 days" in rows[0]["message"],
           rows and rows[0]["message"])
        ok("audit trail row", q("SELECT 1 FROM pr_events WHERE pr_id=? AND action='reminder'", (pid,)))
        ok("second press within 4h refused (too_soon)", R.send(pid, req) == (False, "too_soon"))
        ok("page shows 'sent'", (R.page_state(prow(), steps(), req) or {}).get("sent") is True)

        print("\n--- push / translation -------------------------------------")
        pl = P.payload_for(rows[0])
        ok("push payload kind=buzz", pl.get("kind") == "buzz", pl)
        ok("ordinary rows are not a buzz", "kind" not in P.payload_for({"id": 1, "title": "x",
                                                                       "link": svc._sign_link(pid)}))
        t, m = NT.localise(rows[0]["title"], rows[0]["message"], "ar")
        ok("title in Arabic", t.startswith("ريمايندر:"), t)
        ok("message in Arabic", "مستني" in m and "يوم" in m, m)

        print("\n--- list rows ----------------------------------------------")
        ex("DELETE FROM pr_events WHERE action='reminder'")
        prs = [prow()]
        so = {}
        w = svc.waiting_on(prs, steps_out=so)
        ls = R.list_state(prs, so, w, req)
        ok("list: button for the requester", ls.get(pid) == {"days": 2, "sent": False}, ls)
        ok("list: none for a signer of the rung", pid not in R.list_state(prs, so, w, me))

        print("\n--- pages -----------------------------------------------------")
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"] = req["id"]
            s["ep"] = 0
        g.pop("user", None)
        html = cl.get("/procurement/pr/%d" % pid).get_data(as_text=True)
        ok("detail page renders the Reminder form", "/procurement/pr/%d/remind" % pid in html)
        g.pop("user", None)
        html = cl.get("/procurement/list").get_data(as_text=True)
        ok("list page renders the Reminder form", "/procurement/pr/%d/remind" % pid in html)
        with cl.session_transaction() as s:
            tok = s.get("_csrf_token")
        g.pop("user", None)
        r = cl.post("/procurement/pr/%d/remind" % pid, data={"_csrf": tok, "next": "/procurement/list"})
        ok("POST redirects back to the list", r.status_code == 302 and r.headers["Location"].endswith("/procurement/list"),
           (r.status_code, r.headers.get("Location")))
        ok("POST stored the reminder", q("SELECT 1 FROM pr_events WHERE pr_id=? AND action='reminder'", (pid,)))
        g.pop("user", None)
        r = cl.post("/procurement/pr/%d/remind" % pid, data={"_csrf": tok, "next": "//evil.example"})
        ok("foreign next is ignored", r.headers.get("Location", "").endswith("/procurement/pr/%d" % pid),
           r.headers.get("Location"))

        print("\n--- on hold / top signatures -------------------------------")
        ex("DELETE FROM pr_events WHERE action='reminder'")
        ex("UPDATE pr_requests SET hold_reason='waiting for samples' WHERE id=?", (pid,))
        ok("on hold: refused", R.send(pid, req) == (False, "not_due"))
        ex("UPDATE pr_requests SET hold_reason=NULL WHERE id=?", (pid,))
        ex("UPDATE pr_steps SET stage='ceo' WHERE id=?", (step["id"],))
        ok("CEO rung: no button", R.page_state(prow(), steps(), req) is None)
        ex("UPDATE pr_steps SET stage='cfo' WHERE id=?", (step["id"],))
        ok("CFO rung: no button", R.page_state(prow(), steps(), req) is None)
        ok("CFO rung: send refused", R.send(pid, req) == (False, "not_due"))

    n = len(PASS)
    print("\n%d/%d passed" % (sum(PASS), n))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

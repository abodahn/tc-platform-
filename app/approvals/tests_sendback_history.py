# -*- coding: utf-8 -*-
"""Every send-back stays on the request page, and Procurement may return it to the requester.

Owner, 2026-12-23. The arcs over the approval ladder are drawn from
services.sendback_history; "requester" is a target at the Procurement rung only.

    python -m app.approvals.tests_sendback_history
"""
import sys

from app.approvals.tests_reminder_emails import _app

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
    app.before_request(lambda: g.pop("user", None) and None)
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, constants as C
        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        who = {}
        for st, role in [(s, "storekeeper" if s == "warehouse" else sorted(r)[0])
                         for s, r in C.STAGE_ROLES.items()] + [("req", "normal_user")]:
            u = "sh_" + st
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
                         "lang_pref, created_at) VALUES (?,'x',?,?,1,?,'en','2026-01-01')",
                         (u, u, role, u + "@example.test"))
            who[st] = {"username": u, "role": role, "id": conn.execute(
                "SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]}
        conn.commit()
        conn.close()

        def q(sql, args=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

        def make():
            pid = svc.create_pr({"title": "SBH", "department": "IT", "currency": "EGP"},
                                [{"item": "SBH-A", "qty": 100, "unit_price": 5000},
                                 {"item": "SBH-B", "qty": 1, "unit_price": 10}],
                                who["req"], submit=True, priced=True)[0]
            return pid

        def move(pid, stage):
            """Sign everything below `stage` (the gates are other tests' business)."""
            c = get_db()
            for s in c.execute("SELECT id, seq, stage FROM pr_steps WHERE pr_id=? AND status='pending' "
                               "ORDER BY seq", (pid,)).fetchall():
                if s["stage"] == stage:
                    c.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (s["seq"], pid))
                    break
                c.execute("UPDATE pr_steps SET status='approved', approver_user=? WHERE id=?",
                          (who[s["stage"]]["username"], s["id"]))
            c.commit()
            c.close()

        def seq(pid, stage):
            return q("SELECT seq FROM pr_steps WHERE pr_id=? AND stage=?", (pid, stage))[0]["seq"]

        def hist(pid, money=True):
            b = svc.get_pr(pid)
            rs = svc.pr_reasons(b["events"], b["pr"], money, b["steps"])
            return svc.sendback_history(b["events"], b["pr"], b["steps"], rs, money)

        def page(st, pid):
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = who[st]["id"], 0, "tok"
            return cl.get("/procurement/pr/%d" % pid).get_data(as_text=True)

        a = make()
        ok("no send-back, no arcs", hist(a) == [] and "data-sbk" not in page("req", a))
        move(a, "purchasing")
        html = page("purchasing", a)
        ok("Procurement is offered every earlier rung and the requester",
           'id="prSendBack"' in html and '<option value="0">' in html
           and '<option value="%d">' % seq(a, "warehouse") in html)
        ok("sent back to the warehouse", svc.send_back(a, seq(a, "warehouse"), "count — again", who["purchasing"])[0])
        h = hist(a)
        ok("the arc runs from Procurement to the Warehouse dot, live, with its reason",
           len(h) == 1 and (h[0]["frm"], h[0]["to"], h[0]["reason"], h[0]["live"])
           == ("purchasing", "warehouse", "count — again", True)
           and (h[0]["from_i"], h[0]["to_i"]) == (seq(a, "purchasing"), seq(a, "warehouse")), h)
        move(a, "cfo")
        ok("CFO sends it to Procurement", svc.send_back(a, seq(a, "purchasing"), "price 5,000 is high", who["cfo"])[0])
        h = hist(a)
        ok("both are kept, oldest first; only the last is live",
           [(r["n"], r["frm"], r["live"]) for r in h] == [(1, "purchasing", False), (2, "cfo", True)], h)
        move(a, "cfo")
        h = hist(a)
        ok("signed again: still recorded, no longer live", len(h) == 2 and not any(r["live"] for r in h), h)
        ok("a reader without prices does not get an old reason",
           [r["reason"] for r in hist(a, money=False)] == ["", ""]
           and "price 5,000" not in page("warehouse", a) and "price 5,000" in page("cfo", a))
        ok("CFO is not offered the requester, and the server refuses it",
           '<option value="0">' not in page("cfo", a)
           and svc.send_back(a, 0, "x", who["cfo"]) == (False, "bad_target"))

        b = make()
        move(b, "purchasing")
        ok("only the Procurement signer may return it", svc.send_back(b, 0, "x", who["req"]) == (False, "forbidden"))
        ok("a reason is needed", svc.send_back(b, 0, " ", who["purchasing"]) == (False, "reason_required"))
        line2 = q("SELECT id FROM pr_items WHERE pr_id=? ORDER BY seq", (b,))[1]["id"]
        done = svc.send_back(b, 0, "spec missing", who["purchasing"], lines=[str(line2)])
        pr = q("SELECT status, rejection_reason FROM pr_requests WHERE id=?", (b,))[0]
        ok("returned to the requester, naming the line", done[0] and pr == {
            "status": "rejected", "rejection_reason": "spec missing (#2)"}, (done, pr))
        note = q("SELECT title FROM notifications WHERE target_user=? ORDER BY id DESC", ("sh_req",))
        ok("the requester is told it was sent back, not rejected",
           note and note[0]["title"].startswith("Sent back:"), note[:1])
        h = hist(b)
        ok("the arc ends on the requester, live", len(h) == 1 and h[0]["to_i"] == 0 and h[0]["live"], h)
        ok("the requester sees it", 'data-to="0"' in page("req", b))
        svc.submit_pr(b, who["req"])
        h = hist(b)
        ok("resubmitted: recorded, not live", len(h) == 1 and not h[0]["live"] and h[0]["to_i"] == 0, h)

        # --- review round, 2026-12-23
        d = make()
        move(d, "cfo")
        svc.send_back(d, seq(d, "purchasing"), "look at it", who["cfo"])
        l1, l2 = [str(r["id"]) for r in q("SELECT id FROM pr_items WHERE pr_id=? ORDER BY seq", (d,))]
        ok("sent on by Procurement for line 2 only",
           svc.send_back(d, seq(d, "warehouse"), "recount", who["purchasing"], lines=[l2])[0])
        ok("the store may not touch line 1, though the CFO sent the whole request",
           svc.warehouse_revise(d, {l1: 7}, {}, who["warehouse"]) == (False, "line_locked"))
        ok("...and may correct line 2", svc.warehouse_revise(d, {l2: 3}, {}, who["warehouse"])[0])
        ok("while the store has it, the newest send-back is the live one", [r["live"] for r in hist(d)] == [False, True])
        c = get_db()
        c.execute("UPDATE pr_steps SET status='approved', approver_user='sh_warehouse' WHERE pr_id=? AND stage='warehouse'", (d,))
        c.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (seq(d, "purchasing"), d))
        c.commit()
        c.close()
        ok("back at Procurement, the CFO's send-back is live again", [r["live"] for r in hist(d)] == [True, False], hist(d))
        ok("...and both lines are open", svc.price_pr(d, {l1: 5001, l2: 11}, {"tax_rate": "0"}, who["purchasing"])[0])

        e = make()
        move(e, "purchasing")
        c = get_db()
        c.execute("UPDATE pr_requests SET requester='auto-reorder' WHERE id=?", (e,))
        c.commit()
        c.close()
        ok("a request nobody raised cannot go back to its requester",
           '<option value="0">' not in page("purchasing", e)
           and svc.send_back(e, 0, "x", who["purchasing"]) == (False, "bad_target"))
        c = get_db()
        c.execute("UPDATE pr_requests SET requester='sh_req' WHERE id=?", (e,))
        c.execute("UPDATE pr_steps SET approver_user='sh_purchasing' WHERE pr_id=? AND stage='warehouse'", (e,))
        c.commit()
        c.close()
        ok("a signer of an earlier step may still return it", svc.send_back(e, 0, "x", who["purchasing"])[0])
        ok("a second tap says it is no longer waiting", svc.send_back(e, 0, "x", who["purchasing"]) == (False, "not_pending"))
        ok("an old label still finds its stage",
           svc._sent_back_parts({"action": "rejected", "detail": "Purchasing rejected: a: b"}) == ("purchasing", "requester", "a: b"))
    print("\n%s  (%d/%d)" % ("ALL PASS" if all(PASS) else "FAILURES", sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

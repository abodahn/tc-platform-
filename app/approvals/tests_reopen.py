# -*- coding: utf-8 -*-
"""Super admin reopens a rejected request at the rung that rejected it.

Owner, 2026-12-06: a request rejected by mistake goes back to pending, waiting
on the rung that rejected it, with every signature below kept. Only the super
admin may do it, only on a rejected request that has not changed since.

    python -m app.approvals.tests_reopen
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
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        from app.approvals import services as svc, constants as C

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        pw = generate_password_hash("ro-test-pass")
        signer = {}

        def add_user(un, role):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                (un, pw, un, role, "%s@example.test" % un))

        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            add_user("ro_" + stage, role)
            signer[stage] = {"username": "ro_" + stage, "role": role}
        add_user("ro_req", "executive_viewer")
        add_user("ro_sa", "super_admin")
        conn.commit()
        ids = {r["username"]: r["id"] for r in
               conn.execute("SELECT id, username FROM users WHERE username LIKE 'ro_%'")}
        conn.close()
        for st in signer:
            signer[st]["id"] = ids[signer[st]["username"]]
        reqr = {"username": "ro_req", "id": ids["ro_req"], "role": "executive_viewer"}
        sa = {"username": "ro_sa", "id": ids["ro_sa"], "role": "super_admin", "full_name": "ro_sa"}

        def q(sql, args=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

        def client(who):
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
            return cl

        def here(pid):
            r = q("SELECT stage, seq FROM pr_steps WHERE pr_id=? AND status='pending' "
                  "ORDER BY seq LIMIT 1", (pid,))
            return r[0] if r else None

        def sign_to(pid, stop):
            """Sign every rung until `stop` is current (None = to the end)."""
            while here(pid) and here(pid)["stage"] != stop:
                st = here(pid)["stage"]
                if st == C.PRICING_GATE_STAGE and not q(
                        "SELECT 1 FROM pr_items WHERE pr_id=? AND unit_price>0", (pid,)):
                    line = q("SELECT id FROM pr_items WHERE pr_id=?", (pid,))[0]["id"]
                    good, msg = svc.price_pr(pid, {line: 5}, {"tax_rate": "0"}, signer[st])
                    assert good, msg
                good, msg = svc.act_on_step(pid, signer[st], "approve")
                if not good and msg == "needs_quotes":
                    for n, mult in (("A", 1.0), ("B", 1.05)):
                        svc.add_quote(pid, {"payment_terms": "30 days", "vendor": "Quote %s" % n,
                                            "amount": 50 * mult}, signer[st], filename="q.pdf",
                                      content_type="application/pdf", content_b64="JVBERi0xLjQK")
                    good, msg = svc.act_on_step(pid, signer[st], "approve")
                assert good, (st, msg)

        def new_pr(title):
            pid, _ = svc.create_pr({"title": title, "department": "IT", "currency": "EGP"},
                                   [{"item": title, "unit": "Pcs", "qty": 10, "unit_price": 0}],
                                   reqr, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, reqr)
            assert good, msg
            return pid

        def bells(user, title_like, pid):
            return q("SELECT title, message FROM notifications WHERE target_user=? AND title LIKE ? "
                     "AND link LIKE ?", (user, title_like, "%%/pr/%d%%" % pid))

        svc.set_budget("IT", 10000000)
        stages = [r["stage"] for r in q(
            "SELECT stage FROM pr_steps WHERE pr_id=? ORDER BY seq", (new_pr("Probe"),))]
        top = "cfo" if "cfo" in stages else stages[-2]

        print("\n--- rejected at the %s rung, then reopened ---------------------" % top)
        pid = new_pr("Toner")
        sign_to(pid, top)
        below = q("SELECT id, seq, stage, status, approver_user, approver_name, sig_png, acted_at "
                  "FROM pr_steps WHERE pr_id=? AND status='approved' ORDER BY seq", (pid,))
        tseq = here(pid)["seq"]
        good, msg = svc.act_on_step(pid, signer[top], "reject", comment="too expensive")
        ok("rejected at %s" % top, good and q("SELECT status FROM pr_requests WHERE id=?",
                                              (pid,))[0]["status"] == "rejected", msg)
        page = "/procurement/pr/%d" % pid
        body = client("ro_sa").get(page).get_data(as_text=True)
        ok("super admin sees the Reopen button", 'data-i18n="proc.reopen.submit"' in body
           and "/procurement/pr/%d/reopen" % pid in body)
        body = client(signer["ceo"]["username"]).get(page).get_data(as_text=True)
        ok("...nobody else does", "/procurement/pr/%d/reopen" % pid not in body)

        r = client(signer["ceo"]["username"]).post(page + "/reopen", data={"_csrf": "tok",
                                                                         "reason": "x"})
        ok("route refuses a non-super-admin (403)", r.status_code == 403, r.status_code)
        ok("service refuses a non-super-admin",
           svc.reopen_rejected(pid, "x", signer["ceo"]) == (False, "forbidden"))
        ok("a reason is required", svc.reopen_rejected(pid, "  ", sa) == (False, "reason_required"))
        ok("still rejected after the refusals",
           q("SELECT status FROM pr_requests WHERE id=?", (pid,))[0]["status"] == "rejected")

        r = client("ro_sa").post(page + "/reopen", data={"_csrf": "tok",
                                                         "reason": "rejected by mistake"})
        pr = q("SELECT status, current_seq, rejection_reason FROM pr_requests WHERE id=?", (pid,))[0]
        ok("super admin reopens it (302)", r.status_code == 302, r.status_code)
        ok("...pending again at the %s rung" % top, pr["status"] == "pending"
           and pr["current_seq"] == tseq and here(pid)["stage"] == top, pr)
        ok("...the rejection reason is cleared", pr["rejection_reason"] is None, pr)
        st = q("SELECT status, approver_user, approver_name, sig_png, acted_at, comment, activated_at "
               "FROM pr_steps WHERE pr_id=? AND seq=?", (pid, tseq))[0]
        ok("...its rung is pending, the rejecter's name and signature gone",
           st["status"] == "pending" and not st["approver_user"] and not st["approver_name"]
           and not st["sig_png"] and not st["acted_at"] and not st["comment"]
           and st["activated_at"], st)
        now_below = q("SELECT id, seq, stage, status, approver_user, approver_name, sig_png, acted_at "
                      "FROM pr_steps WHERE pr_id=? AND status='approved' ORDER BY seq", (pid,))
        ok("...every signature below is kept, unchanged (%d)" % len(below),
           below and now_below == below, (below, now_below))
        ok("...the higher rungs are still pending", all(
            s["status"] == "pending" for s in q("SELECT status FROM pr_steps WHERE pr_id=? "
                                                "AND seq>?", (pid, tseq))))
        ok("...the reject sign event stays on record",
           q("SELECT COUNT(*) n FROM pr_sign_events WHERE pr_id=? AND action='reject'",
             (pid,))[0]["n"] == 1)
        ok("...audited with the reason", any(
            "rejected by mistake" in (e["detail"] or "") for e in q(
                "SELECT detail FROM pr_events WHERE pr_id=? AND action='reopened'", (pid,))))
        ok("the %s signer gets 'New request to sign'" % top,
           bells(signer[top]["username"], "New request to sign", pid))
        ok("the requester is told 'Reopened:'", bells("ro_req", "Reopened:%", pid))
        ok("reopening twice is refused", svc.reopen_rejected(pid, "again", sa)
           == (False, "not_rejected"))

        print("\n--- the rung signs and the request runs to the end ----------")
        sign_to(pid, None)
        ok("fully approved", q("SELECT status FROM pr_requests WHERE id=?", (pid,))[0]["status"]
           not in ("pending", "rejected"),
           q("SELECT status FROM pr_requests WHERE id=?", (pid,))[0]["status"])

        print("\n--- refusals --------------------------------------------------")
        p2 = new_pr("Paper")
        ok("a pending request is refused", svc.reopen_rejected(p2, "x", sa) == (False, "not_rejected"))
        sign_to(p2, C.PRICING_GATE_STAGE)
        good, msg = svc.act_on_step(p2, signer[C.PRICING_GATE_STAGE], "reject", comment="no")
        assert good, msg
        line = q("SELECT id FROM pr_items WHERE pr_id=?", (p2,))[0]["id"]
        good, msg = svc.price_pr(p2, {line: 9}, {"tax_rate": "0"}, signer[C.PRICING_GATE_STAGE])
        ok("priced after the rejection -> refused", good and svc.reopen_rejected(p2, "x", sa)
           == (False, "changed_since_reject"), msg)
        good, msg = svc.submit_pr(p2, reqr)
        ok("resubmitted -> refused (not rejected any more)", good and svc.reopen_rejected(
            p2, "x", sa) == (False, "not_rejected"), msg)
        p3 = new_pr("Ink")
        sign_to(p3, "warehouse_manager")
        svc.act_on_step(p3, signer["warehouse_manager"], "reject", comment="no")
        c = get_db()
        c.execute("UPDATE pr_steps SET status='pending' WHERE pr_id=? AND status='rejected'", (p3,))
        c.commit()
        c.close()
        ok("no rejected rung to go back to -> refused",
           svc.reopen_rejected(p3, "x", sa) == (False, "no_rejected_step"))
        ok("unknown request -> not_found", svc.reopen_rejected(999999, "x", sa)
           == (False, "not_found"))
        p5 = new_pr("Clips")
        sign_to(p5, top)
        svc.act_on_step(p5, signer[top], "reject", comment="no")
        c = get_db()
        c.execute("UPDATE pr_items SET agreement_line_id=999 WHERE pr_id=?", (p5,))
        c.commit()
        c.close()
        ok("framework-agreement lines (ceiling released by the reject) -> refused",
           svc.reopen_rejected(p5, "x", sa) == (False, "agreement_lines"))
        ok("override never skips the framework-agreement refusal",
           svc.reopen_rejected(p5, "x", sa, force=True) == (False, "agreement_lines"))

        print("\n--- override: changed after the rejection (owner 2026-12-07) ----")
        p6 = new_pr("Oil")
        sign_to(p6, top)
        svc.act_on_step(p6, signer[top], "reject", comment="cheaper online")
        c = get_db()
        svc.audit(c, p6, "buyer", "quote_edited", "VAT removed after the rejection")
        svc.audit(c, p6, "buyer", "priced", "re-priced after the rejection")
        c.commit()
        c.close()
        ok("changed after the rejection -> refused without the tick box",
           svc.reopen_rejected(p6, "x", sa) == (False, "changed_since_reject"))
        ok("override is super admin only", svc.reopen_rejected(p6, "x", reqr, force=True)
           == (False, "forbidden"))
        good, msg = svc.reopen_rejected(p6, "maintenance confirmed the brand", sa, force=True)
        ok("override reopens it", good, msg)
        r6 = q("SELECT status, current_seq FROM pr_requests WHERE id=?", (p6,))[0]
        top6 = q("SELECT seq, status FROM pr_steps WHERE pr_id=? AND stage=?", (p6, top))[0]
        ok("pending again, waiting on the rung that rejected it",
           r6["status"] == "pending" and r6["current_seq"] == top6["seq"]
           and top6["status"] == "pending", dict(r6))
        ok("signatures below it kept", q(
            "SELECT COUNT(*) AS n FROM pr_steps WHERE pr_id=? AND seq<? AND status='approved'",
            (p6, top6["seq"]))[0]["n"] > 0)
        ev6 = q("SELECT detail FROM pr_events WHERE pr_id=? AND action='reopened'", (p6,))
        ok("audit names the override and the changes", ev6 and "override" in ev6[-1]["detail"]
           and "quote_edited" in ev6[-1]["detail"] and "priced" in ev6[-1]["detail"],
           ev6 and ev6[-1]["detail"])

        print("\n--- re-routed on today's budget ----------------------------------")
        C.BUDGET_CONTROL = True     # off in production; on here to prove the re-route
        p4 = new_pr("Stapler")
        sign_to(p4, top)
        svc.act_on_step(p4, signer[top], "reject", comment="no")
        before = q("SELECT budget_state FROM pr_requests WHERE id=?", (p4,))[0]["budget_state"]
        svc.set_budget("IT", 1)      # spent elsewhere while it was rejected
        good, msg = svc.reopen_rejected(p4, "rejected by mistake", sa)
        after = q("SELECT budget_state FROM pr_requests WHERE id=?", (p4,))[0]["budget_state"]
        ok("budgeted when rejected, over budget when reopened",
           good and before == "budgeted" and after == "over_budget", (before, after, msg))
        lad = [r["stage"] for r in q("SELECT stage FROM pr_steps WHERE pr_id=? ORDER BY seq", (p4,))]
        ok("...the DOAM Table 4 verdict is on the record, and the ladder reaches %s"
           % C.UNBUDGETED_LEVEL,
           q("SELECT 1 FROM pr_events WHERE pr_id=? AND action='unbudgeted'", (p4,))
           and C.unbudgeted_stage(lad) is None, lad)
        svc.set_budget("IT", 10000000)
        C.BUDGET_CONTROL = False

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

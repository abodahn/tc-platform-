# -*- coding: utf-8 -*-
"""A send-back comes straight back to whoever sent it, and can be for chosen lines.

Owner, 2026-12-09: the CFO sends a request back to Purchasing to fix a price;
Purchasing fixes it and signs; it goes straight to the CFO again, not through
every director in between. Only the rung it went back to and the sender's
reopen; the signatures between them stay, even when the price moves (their
signers are told), while a higher value rung the new total needs is still added.
Ticking lines sends it back for those lines only: every other line is locked.

    python -m app.approvals.tests_sendback_direct
"""
import json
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
        pw = generate_password_hash("sb-test-pass")
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                ("sb_" + stage, pw, "sb_" + stage, role, "sb_%s@example.test" % stage))
            signer[stage] = {"username": "sb_" + stage, "role": role}
        conn.execute(
            "INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
            "lang_pref, created_at) VALUES ('sb_req',?,'sb_req','executive_viewer',1,"
            "'sb_req@example.test','en','2026-01-01')", (pw,))
        conn.commit()
        ids = {r["username"]: r["id"] for r in
               conn.execute("SELECT id, username FROM users WHERE username LIKE 'sb_%'")}
        conn.close()
        reqr = {"username": "sb_req", "id": ids["sb_req"]}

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

        def cur(pid):
            return q("SELECT current_seq FROM pr_requests WHERE id=?", (pid,))[0]["current_seq"]

        def rung(pid, stage):
            return q("SELECT * FROM pr_steps WHERE pr_id=? AND stage=? ORDER BY seq DESC LIMIT 1",
                     (pid, stage))[0]

        def stage_at(pid):
            return q("SELECT stage FROM pr_steps WHERE pr_id=? AND seq=?", (pid, cur(pid)))[0]["stage"]

        def sign(pid):
            st = stage_at(pid)
            good, msg = svc.act_on_step(pid, signer[st], "approve")
            if not good and msg == "needs_quotes":          # the competitive-quote rule
                for n, mult in (("A", 1.0), ("B", 1.05)):
                    svc.add_quote(pid, {"payment_terms": "30 days", "vendor": "Quote %s" % n,
                                        "amount": 2000 * mult}, signer[st], filename="q.pdf",
                                  content_type="application/pdf", content_b64="JVBERi0xLjQK")
                good, msg = svc.act_on_step(pid, signer[st], "approve")
            assert good, (st, msg)

        def scope(pid):
            return q("SELECT sendback_scope s FROM pr_requests WHERE id=?", (pid,))[0]["s"]

        def no_seq_twice(pid):
            seqs = [r["seq"] for r in q("SELECT seq FROM pr_steps WHERE pr_id=?", (pid,))]
            return len(seqs) == len(set(seqs))

        def new_pr():
            pid, _ = svc.create_pr({"title": "Toner", "department": "IT", "currency": "EGP"},
                                   [{"item": "Toner A", "unit": "Pcs", "qty": 10, "unit_price": 0},
                                    {"item": "Toner B", "unit": "Pcs", "qty": 5, "unit_price": 0}],
                                   reqr, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, reqr)
            assert good, msg
            return pid, [r["id"] for r in q("SELECT id FROM pr_items WHERE pr_id=? ORDER BY seq, id",
                                            (pid,))]

        svc.set_budget("IT", 10000000)
        buyer = signer[C.PRICING_GATE_STAGE]
        pid, (a, b) = new_pr()
        while stage_at(pid) != C.PRICING_GATE_STAGE:
            sign(pid)
        good, msg = svc.price_pr(pid, {a: 100, b: 100}, {"tax_rate": "0"}, buyer)
        assert good, msg
        while stage_at(pid) != "cfo":
            sign(pid)
        k = cur(pid)
        mid, low = q("SELECT * FROM pr_steps WHERE pr_id=? AND seq IN (?,?) ORDER BY seq DESC",
                     (pid, k - 1, k - 2))
        ok("ladder walked to the CFO with two signed rungs below (%s, %s)"
           % (low["stage"], mid["stage"]),
           mid["status"] == "approved" and low["status"] == "approved", (mid, low))

        print("\n--- (a) CFO at rung k sends back to rung k-2 ---------------------")
        good, msg = svc.send_back(pid, k - 2, "check the quantity", signer["cfo"])
        ok("sent back", good, msg)
        m2 = q("SELECT * FROM pr_steps WHERE id=?", (mid["id"],))[0]
        ok("rung k-1 keeps its signature, same signer",
           m2["status"] == "approved" and m2["approver_user"] == mid["approver_user"]
           and m2["sig_png"] == mid["sig_png"], m2)
        ok("the request waits on rung k-2", cur(pid) == k - 2, cur(pid))
        t = q("SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (pid, k - 2))[0]
        c = q("SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (pid, k))[0]
        ok("rung k-2 is reopened with its signature columns cleared",
           t["status"] == "pending" and not t["approver_user"] and not t["approver_name"]
           and not t["sig_png"] and not t["acted_at"], t)
        ok("the CFO's rung is pending and unsigned", c["status"] == "pending"
           and not c["approver_user"] and not c["sig_png"], c)
        sc = json.loads(scope(pid) or "{}")
        ok("the send-back is recorded (from cfo, to k-2, no lines)",
           sc.get("from_stage") == "cfo" and sc.get("to_seq") == k - 2 and sc.get("lines") == {}, sc)
        ok("the audit detail keeps its format", any(
            e["detail"].startswith("Sent back from ") for e in
            q("SELECT detail FROM pr_events WHERE pr_id=? AND action='sent_back'", (pid,))))
        sign(pid)
        ok("rung k-2 signs -> straight back to the CFO (current_seq == k)", cur(pid) == k, cur(pid))

        print("\n--- (b) sent back to Purchasing, re-priced with a new total -----")
        pseq = rung(pid, C.PRICING_GATE_STAGE)["seq"]
        kept = q("SELECT id, seq, stage, approver_user FROM pr_steps WHERE pr_id=? AND seq>? "
                 "AND seq<? AND status='approved' ORDER BY seq", (pid, pseq, k))
        good, msg = svc.send_back(pid, pseq, "fix line A's price", signer["cfo"], lines=[str(a), "999999"])
        ok("sent back to Purchasing for line A only", good, msg)
        sc = json.loads(scope(pid) or "{}")
        ok("only this request's ticked line is in scope", list(sc.get("lines") or {}) == [str(a)], sc)
        # the value ladder must still ADD a rung the new total requires: drop the
        # CEO rung so the re-price has one to add, as a higher band would
        c0 = get_db()
        c0.execute("DELETE FROM pr_steps WHERE pr_id=? AND stage='ceo' AND status='pending'", (pid,))
        c0.execute("DELETE FROM notifications")
        c0.commit()
        c0.close()
        good, msg = svc.price_pr(pid, {a: 150}, {"tax_rate": "0"}, buyer)
        ok("re-pricing the ticked line is allowed", good, msg)
        still = q("SELECT id, status, approver_user FROM pr_steps WHERE id IN (%s)"
                  % ",".join(str(r["id"]) for r in kept))
        ok("the kept rungs between stay signed (%d)" % len(kept), kept and all(
            r["status"] == "approved" for r in still), still)
        told = {r["target_user"] for r in q("SELECT target_user FROM notifications "
                                            "WHERE title LIKE 'Changed while sent back%'")}
        ok("their signers are told the request changed",
           told == {r["approver_user"] for r in kept}, told)
        ok("...with the old and new total", any("1,500.00 -> 2,000.00" in r["message"] for r in q(
            "SELECT message FROM notifications WHERE title LIKE 'Changed while sent back%'")))
        ok("no two rungs share a seq", no_seq_twice(pid),
           q("SELECT seq, stage, status FROM pr_steps WHERE pr_id=? ORDER BY seq", (pid,)))
        ceo = q("SELECT seq FROM pr_steps WHERE pr_id=? AND stage='ceo'", (pid,))
        cfo_seq = rung(pid, "cfo")["seq"]
        ok("the higher rung is added back, after the kept ones and the CFO",
           ceo and ceo[0]["seq"] > cfo_seq > max(r["seq"] for r in kept), (ceo, cfo_seq))

        print("\n--- (c) scoped lines: the other line is locked ------------------")
        before = q("SELECT id, unit_price FROM pr_items WHERE pr_id=? ORDER BY id", (pid,))
        good, msg = svc.price_pr(pid, {a: 160, b: 999}, {"tax_rate": "0"}, buyer)
        ok("changing line B is refused: line_locked", (good, msg) == (False, "line_locked"), msg)
        ok("...and nothing changed, line A included",
           q("SELECT id, unit_price FROM pr_items WHERE pr_id=? ORDER BY id", (pid,)) == before)
        good, msg = svc.price_pr(pid, {a: 150, b: 100}, {"tax_rate": "0"}, buyer)
        ok("re-posting B unchanged is not a change", good, msg)
        page = "/procurement/pr/%d" % pid
        body = client(buyer["username"]).get(page).get_data(as_text=True)
        row_b = body.split('name="price_%d"' % b)[0].rsplit("<tr", 1)[-1]
        row_a = body.split('name="price_%d"' % a)[0].rsplit("<tr", 1)[-1]
        ok("the pricing form marks line B locked, not A",
           "data-sb-locked" in row_b and "data-sb-locked" not in row_a)
        r = client(buyer["username"]).post(page + "/price", data={
            "_csrf": "tok", "price_%d" % b: "5", "tax_rate": "0"})
        ok("the route refuses it too", r.status_code == 302 and
           q("SELECT unit_price FROM pr_items WHERE id=?", (b,))[0]["unit_price"] == 100)
        good, msg = svc.act_on_step(pid, buyer, "approve")
        ok("Purchasing signs", good, msg)
        ok("...and it goes straight to the CFO", stage_at(pid) == "cfo", stage_at(pid))

        print("\n--- (e) the CFO sees what moved ---------------------------------")
        body = client("sb_cfo").get(page).get_data(as_text=True)
        tbl = body.split('class="tbl pr-items"')[1] if 'class="tbl pr-items"' in body else ""
        ok("line A is highlighted in the lines table", 'class="sb-line"' in tbl)
        seg = tbl.split('class="sb-line"')[1].split("</tr>")[0] if 'class="sb-line"' in tbl else ""
        ok("...with its earlier price", 'data-i18n="proc.sb_was"' in seg and "100.00" in seg)
        ok("...line B is not", tbl.count('class="sb-line"') == 1)

        print("\n--- (d) the CFO signs: the send-back is over --------------------")
        sign(pid)
        ok("scope cleared once the sender signs", scope(pid) is None, scope(pid))
        ok("it moved on to the CEO", stage_at(pid) == "ceo", stage_at(pid))

        print("\n--- (c) warehouse: a scoped send-back locks the other line ------")
        p2, (a2, b2) = new_pr()
        sign(p2)                              # the store signs; the manager holds it
        good, msg = svc.send_back(p2, 1, "recount A", signer[stage_at(p2)], lines=[a2])
        ok("sent back to the store for line A", good, msg)
        good, msg = svc.warehouse_revise(p2, {b2: 7}, {}, signer["warehouse"])
        ok("changing B's quantity: line_locked", (good, msg) == (False, "line_locked"), msg)
        ok("...B unchanged", q("SELECT qty FROM pr_items WHERE id=?", (b2,))[0]["qty"] == 5)
        good, msg = svc.warehouse_revise(p2, {a2: 8, b2: 5}, {}, signer["warehouse"])
        ok("changing A's quantity is allowed", good and
           q("SELECT qty FROM pr_items WHERE id=?", (a2,))[0]["qty"] == 8, msg)
        good, msg = svc.act_on_step(p2, signer["warehouse"], "reject", comment="no")
        ok("rejecting clears the scope", good and scope(p2) is None, (msg, scope(p2)))

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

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

        def new_pr(n=2):
            pid, _ = svc.create_pr({"title": "Toner", "department": "IT", "currency": "EGP"},
                                   [{"item": "Toner A", "unit": "Pcs", "qty": 10, "unit_price": 0},
                                    {"item": "Toner B", "unit": "Pcs", "qty": 5, "unit_price": 0},
                                    {"item": "Toner C", "unit": "Pcs", "qty": 2, "unit_price": 0}][:n],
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

        def flashes(cl):
            with cl.session_transaction() as s:
                return [m for _c, m in s.get("_flashes") or []]

        print("\n--- (f) the send-back form, two lines ticked --------------------")
        p3, (a3, b3, c3) = new_pr(3)
        while stage_at(p3) != C.PRICING_GATE_STAGE:
            sign(p3)
        good, msg = svc.price_pr(p3, {a3: 100, b3: 100, c3: 100}, {"tax_rate": "0"}, buyer,
                                 vendors={a3: "Acme", b3: "Acme", c3: "Acme"})
        assert good, msg
        while stage_at(p3) != "cfo":
            sign(p3)
        pseq3 = rung(p3, C.PRICING_GATE_STAGE)["seq"]
        page3 = "/procurement/pr/%d" % p3
        cl = client("sb_cfo")
        r = cl.post(page3 + "/send-back", data={"_csrf": "tok", "to_seq": str(pseq3),
                                                "reason": "fix A and B",
                                                "sb_lines": [str(a3), str(b3)]})
        sc = json.loads(scope(p3) or "{}")
        ok("the route saves both ticked lines", r.status_code == 302
           and sorted(sc.get("lines") or {}) == sorted([str(a3), str(b3)]), sc)
        fl = flashes(cl)
        ok("...and flashes where it went", any(m.endswith("Sent back to: " + svc.stage_label(
            C.PRICING_GATE_STAGE)) for m in fl), fl)
        from app.approvals.messages import translate
        ok("...in Arabic and Turkish too", fl and all(
            translate(fl[-1], l) != fl[-1] and translate(fl[-1], l).endswith(
                svc.stage_label(C.PRICING_GATE_STAGE)) for l in ("ar", "tr")),
           [translate(fl[-1], l) for l in ("ar", "tr")] if fl else fl)

        print("\n--- (g) choosing a quote that would move a locked line ----------")
        def quote(prices):
            good, msg = svc.add_quote(p3, {"payment_terms": "30 days", "vendor": "Acme",
                                           "lines": prices}, buyer, filename="q.pdf",
                                      content_type="application/pdf", content_b64="JVBERi0xLjQK")
            assert good, msg
            return q("SELECT MAX(id) m FROM pr_quotes WHERE pr_id=?", (p3,))[0]["m"]
        chosen = lambda: q("SELECT id, is_chosen FROM pr_quotes WHERE pr_id=? ORDER BY id", (p3,))
        head = lambda: q("SELECT vendor, total FROM pr_requests WHERE id=?", (p3,))[0]
        items3 = lambda: q("SELECT id, unit_price, vendor FROM pr_items WHERE pr_id=? ORDER BY id", (p3,))
        bad_q = quote({a3: 120, b3: 120, c3: 90})        # same supplier, C's price moves
        was = (chosen(), head(), items3())
        cl = client(buyer["username"])
        r = cl.post(page3 + "/quote/%d/choose" % bad_q, data={"_csrf": "tok"})
        ok("choosing it is refused up front", (chosen(), head(), items3()) == was,
           (chosen(), head(), items3()))
        fl = flashes(cl)
        ok("...with the line-locked message, nothing claimed as saved",
           fl == ["This request was sent back for certain lines only, and this would change "
                  "another line. Nothing was saved."], fl)
        ok_q = quote({a3: 120, b3: 120, c3: 100})        # C unchanged: allowed
        r = cl.post(page3 + "/quote/%d/choose" % ok_q, data={"_csrf": "tok"})
        ok("a quote that leaves C as it is can be chosen and applied",
           {x["id"]: x["is_chosen"] for x in chosen()}.get(ok_q) == 1 and
           [x["unit_price"] for x in items3()] == [120, 120, 100], (chosen(), items3()))

        print("\n--- (h) a re-price must not prune the sender's rung -------------")
        real_ladder = svc.dept_ladder
        p4, (a4, b4) = new_pr()
        while stage_at(p4) != C.PRICING_GATE_STAGE:
            sign(p4)
        good, msg = svc.price_pr(p4, {a4: 100, b4: 100}, {"tax_rate": "0"}, buyer)
        assert good, msg
        top = q("SELECT stage FROM pr_steps WHERE pr_id=? ORDER BY seq DESC LIMIT 1", (p4,))[0]["stage"]
        while stage_at(p4) != top:
            sign(p4)
        good, msg = svc.send_back(p4, rung(p4, C.PRICING_GATE_STAGE)["seq"], "fix", signer[top])
        assert good, msg
        try:
            # a value threshold above 0: the lower total no longer needs the top rung
            svc.dept_ladder = lambda *x, **kw: [s for s in real_ladder(*x, **kw) if s != top]
            good, msg = svc.price_pr(p4, {a4: 10, b4: 10}, {"tax_rate": "0"}, buyer,
                                     vendors={a4: "Other Co", b4: "Other Co"})
        finally:
            svc.dept_ladder = real_ladder
        ok("re-priced lower", good, msg)
        ok("the sender's rung is still there, pending",
           q("SELECT status FROM pr_steps WHERE pr_id=? AND stage=?", (p4, top)) ==
           [{"status": "pending"}], q("SELECT seq, stage, status FROM pr_steps WHERE pr_id=?", (p4,)))
        sign(p4)
        ok("Purchasing signs -> back to the sender, not approved",
           stage_at(p4) == top and q("SELECT status FROM pr_requests WHERE id=?", (p4,))[0]["status"]
           == "pending", stage_at(p4))

        print("\n--- (i) a rung the new total needs is added after the kept ones -")
        p5, (a5, b5) = new_pr()
        try:
            svc.dept_ladder = lambda *x, **kw: [s for s in real_ladder(*x, **kw) if s != "control"]
            while stage_at(p5) != C.PRICING_GATE_STAGE:
                sign(p5)
            good, msg = svc.price_pr(p5, {a5: 100, b5: 100}, {"tax_rate": "0"}, buyer)
            assert good, msg
        finally:
            svc.dept_ladder = real_ladder
        ok("priced without a Control rung",
           not q("SELECT 1 FROM pr_steps WHERE pr_id=? AND stage='control'", (p5,)))
        while stage_at(p5) != "ceo":
            sign(p5)
        good, msg = svc.send_back(p5, rung(p5, C.PRICING_GATE_STAGE)["seq"], "fix", signer["ceo"])
        assert good, msg
        good, msg = svc.price_pr(p5, {a5: 900, b5: 900}, {"tax_rate": "0"}, buyer)   # now needs Control
        ladder = q("SELECT seq, stage, status FROM pr_steps WHERE pr_id=? ORDER BY seq", (p5,))
        ctl = [x for x in ladder if x["stage"] == "control"]
        ok("Control is added", good and ctl and ctl[0]["status"] == "pending", ladder)
        ok("...after the kept CFO and before the CEO, no seq shared", ctl and
           rung(p5, "cfo")["seq"] < ctl[0]["seq"] < rung(p5, "ceo")["seq"] and no_seq_twice(p5),
           ladder)

        print("\n--- (j) cancel and re-submit clear the send-back -----------------")
        p6, (a6, b6) = new_pr()
        sign(p6)
        good, msg = svc.send_back(p6, 1, "recount", signer[stage_at(p6)], lines=[a6])
        ok("sent back", good and scope(p6), msg)
        good, msg = svc.cancel_pr(p6, reqr)
        ok("cancelling clears the scope", good and scope(p6) is None, (msg, scope(p6)))
        p7, (a7, b7) = new_pr()
        sign(p7)
        good, msg = svc.act_on_step(p7, signer[stage_at(p7)], "reject", comment="no")
        assert good, msg
        c0 = get_db()
        c0.execute("UPDATE pr_requests SET sendback_scope=? WHERE id=?",
                   (json.dumps({"from_stage": "warehouse", "from_seq": 1, "to_seq": 1,
                                "lines": {str(a7): {}}}), p7))
        c0.commit()
        c0.close()
        good, msg = svc.submit_pr(p7, reqr)
        ok("re-submitting clears a left-over scope", good and scope(p7) is None, (msg, scope(p7)))

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

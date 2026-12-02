# -*- coding: utf-8 -*-
"""Sent back to Purchasing for prices: the pricing form opens again.

PR-2026-000062 (2026-12-02): the CFO sent a priced request back to Purchasing to
change the prices and enter the previous price, and Purchasing found nothing
open — the pricing panel only ever showed on a request with NO price yet. Now it
opens whenever an already-priced, pending request sits on Purchasing's own rung,
filled with the current figures, and stays shut on every other rung.

    python -m app.approvals.tests_reprice_sendback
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
        pw = generate_password_hash("rp-test-pass")
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                ("rp_" + stage, pw, "rp_" + stage, role, "rp_%s@example.test" % stage))
            signer[stage] = {"username": "rp_" + stage, "role": role}
        conn.execute(
            "INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
            "lang_pref, created_at) VALUES ('rp_req',?,'rp_req','executive_viewer',1,"
            "'rp_req@example.test','en','2026-01-01')", (pw,))
        conn.commit()
        ids = {r["username"]: r["id"] for r in
               conn.execute("SELECT id, username FROM users WHERE username LIKE 'rp_%'")}
        conn.close()
        for st in signer:
            signer[st]["id"] = ids[signer[st]["username"]]
        reqr = {"username": "rp_req", "id": ids["rp_req"]}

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
            return q("SELECT stage, seq FROM pr_steps WHERE pr_id=? AND status='pending' "
                     "ORDER BY seq LIMIT 1", (pid,))[0]

        svc.set_budget("IT", 10000000)
        pid, _ = svc.create_pr({"title": "Toner", "department": "IT", "currency": "EGP"},
                               [{"item": "Toner", "unit": "Pcs", "qty": 10, "unit_price": 0}],
                               reqr, submit=False, priced=False)
        good, msg = svc.submit_pr(pid, reqr)
        assert good, msg
        line = q("SELECT id FROM pr_items WHERE pr_id=?", (pid,))[0]["id"]
        page = "/procurement/pr/%d" % pid
        buyer = signer[C.PRICING_GATE_STAGE]["username"]

        while here(pid)["stage"] != C.PRICING_GATE_STAGE:          # up to Purchasing
            st = here(pid)["stage"]
            good, msg = svc.act_on_step(pid, signer[st], "approve")
            assert good, (st, msg)

        print("\n--- first pass: unpriced, the usual pricing form ------------")
        body = client(buyer).get(page).get_data(as_text=True)
        ok("pricing form open", 'name="price_%d"' % line in body)
        ok("...with the 'enter pricing' heading", 'data-i18n="proc.pricing_gate"' in body
           and 'data-i18n="proc.reprice_gate"' not in body)
        good, msg = svc.price_pr(pid, {line: 5}, {"tax_rate": "0"}, signer[C.PRICING_GATE_STAGE])
        assert good, msg
        pseq = here(pid)["seq"]
        good, msg = svc.act_on_step(pid, signer[C.PRICING_GATE_STAGE], "approve")
        if not good and msg == "needs_quotes":          # the competitive-quote rule
            for n, mult in (("A", 1.0), ("B", 1.05)):
                svc.add_quote(pid, {"payment_terms": "30 days", "vendor": "Quote %s" % n,
                                    "amount": 50 * mult}, signer[C.PRICING_GATE_STAGE],
                              filename="q.pdf", content_type="application/pdf",
                              content_b64="JVBERi0xLjQK")
            good, msg = svc.act_on_step(pid, signer[C.PRICING_GATE_STAGE], "approve")
        assert good, msg
        above = here(pid)["stage"]
        ok("the request moved above Purchasing (%s)" % above, above != C.PRICING_GATE_STAGE)

        print("\n--- priced, on a rung above Purchasing: form stays shut -----")
        body = client(buyer).get(page).get_data(as_text=True)
        ok("no pricing form while it is not on Purchasing's rung",
           'name="price_%d"' % line not in body)

        print("\n--- sent back to Purchasing for prices (PR-2026-000062) -----")
        good, msg = svc.send_back(pid, pseq, "change prices, add the previous price",
                                  signer[above])
        assert good, msg
        ok("it is back on Purchasing's rung", here(pid)["stage"] == C.PRICING_GATE_STAGE)
        body = client(buyer).get(page).get_data(as_text=True)
        ok("pricing form open again", 'name="price_%d"' % line in body)
        ok("...headed 'change pricing'", 'data-i18n="proc.reprice_gate"' in body)
        ok("...the current price is filled in", 'value="5' in body.split('name="price_%d"' % line)[1][:400])
        ok("...the previous-price box is there", 'name="last_order_price_%d"' % line in body)
        r = client(buyer).post(page + "/price", data={
            "_csrf": "tok", "price_%d" % line: "7", "last_order_price_%d" % line: "6",
            "tax_rate": "0"})
        it = q("SELECT unit_price, last_order_price FROM pr_items WHERE id=?", (line,))[0]
        ok("saving changes the price and the previous price",
           r.status_code == 302 and it["unit_price"] == 7 and it["last_order_price"] == 6,
           (r.status_code, it))
        ok("the total follows", q("SELECT total FROM pr_requests WHERE id=?", (pid,))[0]["total"] == 70)

        print("\n--- a blank previous-price box clears it (every request) ----")
        r = client(buyer).post(page + "/price", data={
            "_csrf": "tok", "price_%d" % line: "7", "last_order_price_%d" % line: "",
            "tax_rate": "0"})
        it = q("SELECT last_order_price FROM pr_items WHERE id=?", (line,))[0]
        ok("emptying the box removes the stored previous price",
           r.status_code == 302 and it["last_order_price"] is None, (r.status_code, it))

        print("\n--- re-pricing does not bring back the quote's discount -----")
        if not q("SELECT id FROM pr_quotes WHERE pr_id=?", (pid,)):
            svc.add_quote(pid, {"payment_terms": "30 days", "vendor": "Quote D", "amount": 70},
                          signer[C.PRICING_GATE_STAGE], filename="q.pdf",
                          content_type="application/pdf", content_b64="JVBERi0xLjQK")
        qid = q("SELECT id FROM pr_quotes WHERE pr_id=? ORDER BY id LIMIT 1", (pid,))[0]["id"]
        c = get_db()
        c.execute("UPDATE pr_quotes SET is_chosen=0 WHERE pr_id=?", (pid,))
        c.execute("UPDATE pr_quotes SET is_chosen=1, disc_type='pct', disc_value=10, "
                  "currency='EGP' WHERE id=?", (qid,))
        c.commit()
        c.close()
        body = client(buyer).get(page).get_data(as_text=True)
        hd = body.split('name="disc_value" class="dp-val pf-hdisc"')
        ok("the request-discount box is not re-filled from the chosen quote",
           len(hd) > 1 and 'value=""' in hd[1][:400], hd[1][:400] if len(hd) > 1 else "no box")

        print("\n--- nobody else gets the form --------------------------------")
        body = client("rp_req").get(page).get_data(as_text=True)
        ok("the requester sees no pricing form", 'name="price_%d"' % line not in body)

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

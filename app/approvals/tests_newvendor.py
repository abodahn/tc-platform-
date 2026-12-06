"""Control D: a first order from a NEW supplier above a value needs an extra review.

    PYTHONIOENCODING=utf-8 python -m app.approvals.tests_newvendor

Checked on real requests through act_on_step: which suppliers are new (name
normalisation, rejected / cancelled history ignored, vendor id), the EGP
threshold with VAT and FX, the rung that gets it (first finance rung, never
the CEO), the server refusing without the checklist and accepting with it, a
supplier change asking again, requests signed before it shipped left alone,
and the money gate on the request page.

Sections 1-8 run with C.NEWVENDOR_REVIEW_REQUIRED switched ON (the control as
built); section 9 is the owner's 2026-12-04 decision, the switch OFF.
"""
import os
import sys
import tempfile
from pathlib import Path

OK = [True]


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra else ""))


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ["TC_ENV"] = "development"
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("TC_DATABASE_URL", None)
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="newvendor_"), "nv.db")
    config.Config.DATABASE_URL = ""
    config.Config.SMTP_HOST = ""             # no real email
    from app import create_app
    from app.approvals import services as _whs  # noqa: E402
    _whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass
    return create_app()


ALL = {"checks": ["registration", "contact", "price"], "note": "Called the office."}


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, constants as C, new_vendor as NV
        C.NEWVENDOR_REVIEW_REQUIRED = True     # sections 1-8: the control switched on

        conn = get_db()
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = sorted(roles)[0]
            u = "nv_" + stage
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "created_at) VALUES (?,?,?,?,1,'2026-01-01')", (u, "x", u, role))
            signer[stage] = dict(conn.execute("SELECT * FROM users WHERE username=?", (u,)).fetchone())
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                     "created_at) VALUES ('nv_store2','x','nv_store2','storekeeper',1,'2026-01-01')")
        outsider = dict(conn.execute("SELECT * FROM users WHERE username='nv_store2'").fetchone())
        conn.commit()
        conn.close()
        svc.set_budget("IT", 50000000)
        reqr = {"username": "nv_req", "id": 901}

        def look(pid):
            conn = get_db()
            try:
                pr = dict(conn.execute("SELECT * FROM pr_requests WHERE id=?", (pid,)).fetchone())
                steps = [dict(r) for r in conn.execute(
                    "SELECT * FROM pr_steps WHERE pr_id=? ORDER BY seq", (pid,)).fetchall()]
                return pr, steps
            finally:
                conn.close()

        def make(vendor, price, currency="EGP", fx=None, tax=0):
            pid, _ = svc.create_pr({"title": "NV " + vendor, "department": "IT", "currency": "EGP"},
                                   [{"item": "Server rack", "unit": "Pcs", "qty": 1, "unit_price": 0}],
                                   reqr, submit=False, priced=False)
            ok, msg = svc.submit_pr(pid, reqr)
            assert ok, msg
            conn = get_db()
            line = conn.execute("SELECT id FROM pr_items WHERE pr_id=?", (pid,)).fetchone()["id"]
            conn.close()
            meta = {"vendor": vendor, "currency": currency, "tax_rate": tax,
                    "payment_condition": "Net 30"}
            if fx:
                meta["fx_rate"] = fx
            ok, msg = svc.price_pr(pid, {line: price}, meta, signer["purchasing"])
            assert ok, msg
            for q in ("Quote A", "Quote B", "Quote C"):     # the RFQ gate is another lane's test
                ok, msg = svc.add_quote(pid, {"payment_terms": "30 days", "vendor": q, "amount": price},
                                        signer["purchasing"], filename="q.pdf",
                                        content_type="application/pdf", content_b64="JVBERi0xLjQK")
                assert ok, msg
            return pid, line

        def sign_until(pid, stage, nv=None):
            """Sign every rung below `stage`; return the pending `stage` step."""
            for _ in range(20):
                pr, steps = look(pid)
                step = next(s for s in steps if s["seq"] == pr["current_seq"] and s["status"] == "pending")
                if step["stage"] == stage:
                    return step
                ok, msg = svc.act_on_step(pid, signer[step["stage"]], "approve", nv_review=nv)
                assert ok, (step["stage"], msg)
            raise AssertionError("ladder never reached " + stage)

        def set_status(pid, status):
            conn = get_db()
            conn.execute("UPDATE pr_requests SET status=? WHERE id=?", (status, pid))
            conn.commit()
            conn.close()

        def assess(pid):
            conn = get_db()
            try:
                pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pid,)).fetchone()
                return NV.assess(conn, pr)
            finally:
                conn.close()

        # ---- 1. history: name normalisation, rejected/cancelled ignored ------------
        print("1. which suppliers are new")
        old, _ = make("Nile Tex", 1000)
        set_status(old, "closed")
        rej, _ = make("Delta Weave", 1000)
        set_status(rej, "rejected")
        can, _ = make("Delta Weave", 1000)
        set_status(can, "cancelled")
        a, _ = make("  NILE   tex ", 80000)
        chk("closed order counts: '  NILE   tex ' is not new", not assess(a)["new"], assess(a)["new"])
        b, _ = make("Delta Weave", 80000)
        chk("rejected + cancelled history ignored: Delta Weave is new",
            [s["name"] for s in assess(b)["new"]] == ["Delta Weave"])
        # vendor id: the master was renamed since the old order
        conn = get_db()
        conn.execute("INSERT INTO proc_vendors (name, status, is_active, created_at) "
                     "VALUES ('Renamed Co','approved',1,'2026-01-01')")
        vid = conn.execute("SELECT id FROM proc_vendors WHERE name='Renamed Co'").fetchone()["id"]
        conn.commit()
        conn.close()
        hist, _ = make("Old Name Co", 1000)
        conn = get_db()
        conn.execute("UPDATE pr_requests SET status='po_issued', vendor_id=? WHERE id=?", (vid, hist))
        conn.commit()
        conn.close()
        c_, _ = make("Renamed Co", 80000)
        chk("same vendor id under a new name is not new", not assess(c_)["new"])

        # ---- 2. threshold in EGP, VAT and FX included -------------------------------
        print("2. the EGP threshold")
        chk("default threshold is 50,000 EGP", assess(b)["threshold"] == 50000.0)
        lo, _ = make("Below Co", 49999)
        chk("49,999 EGP is below", assess(lo)["new"] and not assess(lo)["flagged"])
        eq, _ = make("Equal Co", 50000)
        chk("50,000 EGP is at the threshold", bool(assess(eq)["flagged"]))
        vat, _ = make("Vat Co", 45000, tax=14)
        chk("45,000 + 14% VAT = 51,300 EGP is large", bool(assess(vat)["flagged"]),
            assess(vat)["suppliers"][0]["egp"])
        usd, _ = make("Dollar Co", 1100, currency="USD", fx=50)
        chk("USD 1,100 at 50 = 55,000 EGP is large", bool(assess(usd)["flagged"]))
        usd2, _ = make("Dollar Two", 900, currency="USD", fx=50)
        chk("USD 900 at 50 = 45,000 EGP is not", not assess(usd2)["flagged"])
        svc.set_setting("newvendor_review_egp", 40000)
        chk("the governance setting moves it", bool(assess(usd2)["flagged"]))
        svc.reset_setting("newvendor_review_egp")

        # ---- 3. the right rung; refused without, accepted with -------------------------
        print("3. the first finance rung signs only with the checklist")
        first_fin = next(s for s in look(b)[1] if s["stage"] in NV.FINANCE_STAGES)
        step = sign_until(b, first_fin["stage"])
        chk("rungs below finance signed with no checklist", True, first_fin["stage"])
        ok, msg = svc.act_on_step(b, signer[step["stage"]], "approve")
        chk("server refuses the finance signature without it",
            not ok and msg == "newvendor_review_required", msg)
        ok, msg = svc.act_on_step(b, signer[step["stage"]], "approve",
                                  nv_review={"checks": ["registration", "contact"]})
        chk("...and with one check missing", not ok and msg == "newvendor_review_required", msg)
        chk("the step is still pending", look(b)[1][step["seq"] - 1]["status"] == "pending")
        ok, msg = svc.act_on_step(b, signer[step["stage"]], "approve", nv_review=ALL)
        chk("accepted with every check", ok, msg)
        conn = get_db()
        rv = conn.execute("SELECT * FROM pr_newvendor_reviews WHERE pr_id=?", (b,)).fetchall()
        ev = conn.execute("SELECT detail FROM pr_events WHERE pr_id=? AND action='newvendor_review'",
                          (b,)).fetchall()
        conn.close()
        chk("the answers are stored", len(rv) == 1 and rv[0]["stage"] == step["stage"]
            and "price" in rv[0]["checks"] and rv[0]["note"] == "Called the office.")
        chk("and audited on the trail", len(ev) == 1 and "Delta Weave" in ev[0]["detail"]
            and "Called the office." in ev[0]["detail"], ev and ev[0]["detail"])
        pr, steps = look(b)
        later = [s for s in steps if s["status"] == "pending"]
        for s in later:
            if pr["status"] != "pending":
                break
            ok, msg = svc.act_on_step(b, signer[s["stage"]], "approve")
            chk("%s signs with no second review" % s["stage"], ok, msg)
            pr, _ = look(b)
        chk("the request completes", look(b)[0]["status"] == "approved", look(b)[0]["status"])

        # ---- 4. CEO / Board never -----------------------------------------------------
        print("4. never the CEO or the Board")
        fresh, _ = make("Ceo Test Co", 900000)
        conn = get_db()
        prf = conn.execute("SELECT * FROM pr_requests WHERE id=?", (fresh,)).fetchone()
        chk("open review on a large new-supplier order", bool(NV.open_review(conn, prf)))
        chk("CEO rung never needs it", NV.required_at(conn, prf, {"stage": "ceo"}) is None)
        chk("Board rung never needs it", NV.required_at(conn, prf, {"stage": "bod"}) is None)
        chk("Purchasing rung never needs it", NV.required_at(conn, prf, {"stage": "purchasing"}) is None)
        conn.close()

        # ---- 5. a supplier change asks again -------------------------------------------
        print("5. a supplier change resets it")
        ch, line = make("First Pick Co", 70000)
        step = sign_until(ch, first_fin["stage"])
        ok, msg = svc.act_on_step(ch, signer[step["stage"]], "approve", nv_review=ALL)
        chk("reviewed for First Pick Co", ok, msg)
        ok, msg = svc.price_pr(ch, {line: 70000}, {"vendor": "Second Pick Co", "currency": "EGP",
                                                   "tax_rate": 0, "payment_condition": "Net 30"},
                               signer["purchasing"])
        chk("Purchasing changes the supplier", ok, msg)
        pr, steps = look(ch)
        cur = next(s for s in steps if s["seq"] == pr["current_seq"] and s["status"] == "pending")
        if cur["stage"] != first_fin["stage"]:
            cur = sign_until(ch, first_fin["stage"])
        ok, msg = svc.act_on_step(ch, signer[cur["stage"]], "approve")
        chk("the finance signature is refused again for the new supplier",
            not ok and msg == "newvendor_review_required", msg)
        ok, msg = svc.act_on_step(ch, signer[cur["stage"]], "approve", nv_review=ALL)
        chk("and accepted with a fresh review", ok, msg)
        # vendor-master edit after the review asks the next finance rung
        conn = get_db()
        conn.execute("INSERT INTO proc_vendors (name, phone, status, is_active, created_at) "
                     "VALUES ('Master Edit Co','0100','approved',1,'2026-01-01')")
        conn.commit()
        conn.close()
        me, _ = make("Master Edit Co", 70000)
        step = sign_until(me, first_fin["stage"])
        ok, msg = svc.act_on_step(me, signer[step["stage"]], "approve", nv_review=ALL)
        chk("reviewed for Master Edit Co", ok, msg)
        conn = get_db()
        conn.execute("UPDATE proc_vendors SET phone='0199' WHERE name='Master Edit Co'")
        conn.commit()
        conn.close()
        pr, steps = look(me)
        nxt = next(s for s in steps if s["seq"] == pr["current_seq"] and s["status"] == "pending")
        if nxt["stage"] in NV.FINANCE_STAGES:
            ok, msg = svc.act_on_step(me, signer[nxt["stage"]], "approve")
            chk("contact edited on the master: %s asked again" % nxt["stage"],
                not ok and msg == "newvendor_review_required", msg)

        # ---- 6. requests signed before this shipped are untouched ------------------------
        print("6. existing requests untouched")
        leg, _ = make("Legacy Co", 70000)
        step = sign_until(leg, first_fin["stage"])
        conn = get_db()     # signed the old way: no review on record
        conn.execute("UPDATE pr_steps SET status='approved', approver_user='old_hand', "
                     "acted_at='2026-11-01 10:00:00' WHERE id=?", (step["id"],))
        conn.execute("UPDATE pr_requests SET current_seq=current_seq+1 WHERE id=?", (leg,))
        conn.commit()
        conn.close()
        pr, steps = look(leg)
        nxt = next(s for s in steps if s["seq"] == pr["current_seq"] and s["status"] == "pending")
        ok, msg = svc.act_on_step(leg, signer[nxt["stage"]], "approve")
        chk("next rung (%s) signs with no review" % nxt["stage"], ok, msg)

        # ---- 7. the page: badge for all, value only with money -----------------------------
        print("7. request page and money gate")
        from flask import g

        def get(cl, url, **kw):      # current_user is cached on g, shared by this app context
            g.pop("user", None)
            return (cl.post if "data" in kw else cl.get)(url, **kw)
        pg, _ = make("Page Co", 63000)
        step = sign_until(pg, first_fin["stage"])
        for who, user, money in (("finance signer", signer[step["stage"]], True),
                                 ("no-money viewer", outsider, False)):
            cl = app.test_client()
            with cl.session_transaction() as session:
                session["uid"] = user["id"]
                session["ep"] = 0
            html = get(cl, "/procurement/pr/%d" % pg).get_data(as_text=True)
            chk(who + " sees the new-supplier badge", "New supplier · first order" in html)
            chk(who + (" sees" if money else " does not see") + " the value",
                ("63,000 EGP" in html) == money and ("50,000 EGP" in html) == money)
            chk(who + (" gets" if money else " does not get") + " the checklist",
                ('name="nv_check"' in html) == money)
        cl = app.test_client()
        with cl.session_transaction() as session:
            session["uid"] = signer[step["stage"]]["id"]
            session["ep"] = 0
            session["_csrf_token"] = "tok"
        r = get(cl, "/procurement/pr/%d/approve" % pg, data={"comment": "", "_csrf": "tok"})
        chk("the approve route refuses an unticked post", look(pg)[1][step["seq"] - 1]["status"] == "pending")
        r = get(cl, "/procurement/pr/%d/approve" % pg,
                    data={"nv_check": ["registration", "contact", "price"], "nv_note": "zz checked CR with the supplier", "_csrf": "tok"})
        chk("and signs a ticked one", look(pg)[1][step["seq"] - 1]["status"] == "approved", r.status_code)
        html = get(cl, "/procurement/pr/%d" % pg).get_data(as_text=True)
        # owner 2026-11-29: the audit trail is the super admin's alone
        chk("the signer is not shown the audit trail", "newvendor.audit" not in html)
        chk("...but the review note stays readable on the New supplier panel",
            "zz checked CR with the supplier" in html.split('id="prNewVendor"', 1)[-1])
        with cl.session_transaction() as session:
            _c = get_db()
            session["uid"] = _c.execute("SELECT id FROM users WHERE role='super_admin' AND is_active=1 "
                                          "ORDER BY id LIMIT 1").fetchone()["id"]
            _c.close()
        html = get(cl, "/procurement/pr/%d" % pg).get_data(as_text=True)
        chk("the super admin's trail shows the review", "newvendor.audit" in html)
        conn = get_db()
        fo = NV.pending_first_orders(conn)
        conn.close()
        chk("vendors page: open first orders listed, reviewed ones not",
            "ceo test co" in fo and "page co" not in fo, sorted(fo))
        html = get(cl, "/procurement/vendors").get_data(as_text=True)
        chk("vendors page badges the master supplier still owing it",
            html.count('data-i18n="newvendor.first_pending"') == 1)
        adm = app.test_client()
        conn = get_db()
        admin_id = conn.execute("SELECT id FROM users WHERE role='super_admin' LIMIT 1").fetchone()["id"]
        conn.close()
        with adm.session_transaction() as session:
            session["uid"], session["ep"] = admin_id, 0
        html = get(adm, "/procurement/workflow").get_data(as_text=True)
        chk("the threshold is on the Workflow & Governance screen", "newvendor_review_egp" in html
            and "New supplier: extra Finance review from (EGP)" in html)

        # ---- 8. review fixes --------------------------------------------------------------
        print("8. no false alarms")
        ret, _ = make("Retired Co", 1000)
        set_status(ret, "closed")
        conn = get_db()
        conn.execute("UPDATE pr_requests SET is_active=0 WHERE id=?", (ret,))   # dispose_pr
        conn.commit()
        conn.close()
        rn, _ = make("Retired Co", 80000)
        chk("a closed order retired after retention still counts", not assess(rn)["new"])
        tr, _ = make("İpek Tekstil", 1000)
        set_status(tr, "closed")
        tr2, _ = make("İPEK  tekstil", 80000)
        chk("non-ASCII first word ('İpek') still finds its history", not assess(tr2)["new"])
        conn = get_db()
        kn, _ids = NV.known_suppliers(conn, a, keys=["nile tex", "nobody here co"])
        conn.close()
        chk("history looked up for this request's suppliers only",
            kn == {"nile tex"}, sorted(kn))

        # a vendor-master edit once no finance rung is left to sign
        conn = get_db()
        conn.execute("INSERT INTO proc_vendors (name, phone, status, is_active, created_at) "
                     "VALUES ('Edit Late Co','0100','approved',1,'2026-01-01')")
        conn.commit()
        conn.close()
        el, _ = make("Edit Late Co", 70000)
        for _ in range(20):
            pr, steps = look(el)
            if pr["status"] != "pending" or not any(
                    s["stage"] in NV.FINANCE_STAGES and s["status"] == "pending" for s in steps):
                break
            s = next(s for s in steps if s["seq"] == pr["current_seq"] and s["status"] == "pending")
            ok, msg = svc.act_on_step(el, signer[s["stage"]], "approve", nv_review=ALL)
            assert ok, (s["stage"], msg)

        def owes(pid):
            conn = get_db()
            try:
                conn.execute("UPDATE proc_vendors SET phone=phone||'9' WHERE name='Edit Late Co'")
                conn.commit()
                pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pid,)).fetchone()
                return bool(NV.open_review(conn, pr)), "edit late co" in NV.pending_first_orders(conn)
            finally:
                conn.close()
        if look(el)[0]["status"] == "pending":
            chk("master edit after every finance rung signed: no review owed",
                owes(el) == (False, False), look(el)[0]["current_seq"])
        set_status(el, "approved")
        chk("...nor on an approved request", owes(el) == (False, False))

        # 'Done' belongs to the supplier that was reviewed
        sw, sw_line = make("Switch A Co", 70000)
        step = sign_until(sw, first_fin["stage"])
        ok, msg = svc.act_on_step(sw, signer[step["stage"]], "approve", nv_review=ALL)
        chk("Switch A Co reviewed", ok, msg)
        ok, msg = svc.price_pr(sw, {sw_line: 30000}, {"vendor": "Switch B Co", "currency": "EGP",
                                                      "tax_rate": 0, "payment_condition": "Net 30"},
                               signer["purchasing"])
        chk("switched to Switch B Co at 30,000", ok, msg)
        fin_cl = app.test_client()
        with fin_cl.session_transaction() as session:
            session["uid"], session["ep"] = signer[step["stage"]]["id"], 0
        html = get(fin_cl, "/procurement/pr/%d" % sw).get_data(as_text=True)
        chk("B below the amount: 'Not needed', not A's 'Done'",
            "newvendor.st_below" in html and "newvendor.st_done" not in html)

        # Vendors page money gate
        out_cl = app.test_client()
        with out_cl.session_transaction() as session:
            session["uid"], session["ep"] = outsider["id"], 0
        r = get(out_cl, "/procurement/vendors")
        chk("no-money viewer: no first-order flag on the Vendors page",
            'data-i18n="newvendor.first_pending"' not in r.get_data(as_text=True), r.status_code)

        # ---- 9. owner 2026-12-04: Control D switched OFF ---------------------------------
        print("9. switched off (owner 2026-12-04)")
        C.NEWVENDOR_REVIEW_REQUIRED = False
        off, _ = make("Switched Off Co", 900000)
        step = sign_until(off, first_fin["stage"])
        fcl = app.test_client()
        with fcl.session_transaction() as session:
            session["uid"], session["ep"] = signer[step["stage"]]["id"], 0
        html = get(fcl, "/procurement/pr/%d" % off).get_data(as_text=True)
        chk("no New supplier panel, badge or checklist on the request page",
            'id="prNewVendor"' not in html and 'name="nv_check"' not in html
            and "New supplier · first order" not in html)
        ok, msg = svc.act_on_step(off, signer[step["stage"]], "approve")
        chk("the finance rung signs a large first order with no checklist", ok, msg)
        conn = get_db()
        rv = conn.execute("SELECT 1 FROM pr_newvendor_reviews WHERE pr_id=?", (off,)).fetchall()
        ev = conn.execute("SELECT 1 FROM pr_events WHERE pr_id=? AND action='newvendor_review'",
                          (off,)).fetchall()
        fo = NV.pending_first_orders(conn)
        conn.close()
        chk("no review row and no trail event written", not rv and not ev)
        chk("no first orders owe a review", fo == {}, fo)
        html = get(adm, "/procurement/vendors").get_data(as_text=True)
        chk("vendors page: no first-order badge", 'data-i18n="newvendor.first_pending"' not in html)
        html = get(adm, "/procurement/workflow").get_data(as_text=True)
        chk("governance screen: no new-supplier threshold knob",
            'value="newvendor_review_egp"' not in html
            and "New supplier: extra Finance review from (EGP)" not in html)

    print("PASS" if OK[0] else "FAIL")
    return OK[0]


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

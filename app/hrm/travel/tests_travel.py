"""HR lane I — business travel self-test.

    python -m app.hrm.travel.tests_travel

Throw-away SQLite DB, synthetic demo people only. Covers: request validation (dates, past,
advance over estimate, international needs a valid passport, overlap), the trv_travel
workflow manager -> HR -> booking (approve through /hr/act with the `next` guard), the
booking veto without an itinerary, reject and withdraw paths, IDOR on trips and profiles,
passport encryption / masking / validation, the advance as a payroll advance (once, traveller
only), the expense soft link, the passport-expiry sweep (deduplicated), CSRF, page renders.
"""
import os
import re
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[3]


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    for k in ("TC_SMTP_HOST", "SMTP_HOST", "MAIL_SERVER"):
        os.environ.pop(k, None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_trv_"), "t.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from app.db import get_db
        from app.hrm import workflow as wf
        from app.hrm.core import services as S
        from app.hrm.travel import services as T

        c = get_db()
        emp = {}
        for code, dept in (("TV-MGR", "Demo Sewing"), ("TV-EMP", "Demo Sewing"), ("TV-OTH", "Demo Cutting")):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, "
                      "employment_status) VALUES (?,?,?,1,0,'active')", (code, "Demo " + code, dept))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["TV-MGR"], emp["TV-EMP"]))
        uid = {}
        for un, role, code in (("tv.mgr", "normal_user", "TV-MGR"), ("tv.emp", "normal_user", "TV-EMP"),
                               ("tv.oth", "normal_user", "TV-OTH"), ("tv.hrm", "hr_manager", None),
                               ("tv.coord", "hr_travel_coordinator", None), ("tv.plain", "normal_user", None),
                               ("tv.scoped", "hr_travel_coordinator", None), ("tv.pay", "payroll_maker", None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un, role))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            if code:
                c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
                c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        c.execute("UPDATE users SET scope_department='Demo Sewing' WHERE id=?", (uid["tv.scoped"],))
        c.commit()
        c.close()

        def U(n):
            conn = get_db()
            try:
                return dict(conn.execute("SELECT * FROM users WHERE id=?", (uid[n],)).fetchone())
            finally:
                conn.close()

        def q(sql, a=()):
            conn = get_db()
            try:
                r = conn.execute(sql, a).fetchone()
                return dict(r) if r else None
            finally:
                conn.close()

        cli = app.test_client()

        def login(n):
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"

        def post(n, url, data, csrf=True):
            login(n)
            d = dict(data)
            if csrf:
                d["_csrf"] = "tok"
            return cli.post(url, data=d)

        def page(n, url):
            login(n)
            r = cli.get(url)
            return r.status_code, r.get_data(as_text=True)

        today = S.today()
        D = lambda n: (today + timedelta(days=n)).isoformat()          # noqa: E731
        base = {"purpose": "Demo supplier visit", "destination": "Demo City", "trip_type": "domestic",
                "transport": "car", "depart_date": D(10), "return_date": D(12), "est_cost": "1500.50",
                "advance_amount": "500"}

        # ---- request validation ----
        check("past departure refused", T.create(U("tv.emp"), dict(base, depart_date=D(-1)))[1] == "hrm.trv.err.past")
        check("return before departure refused",
              T.create(U("tv.emp"), dict(base, return_date=D(9)))[1] == "hrm.trv.err.dates")
        check("advance over the estimate refused",
              T.create(U("tv.emp"), dict(base, advance_amount="2000"))[1] == "hrm.trv.err.advance_over")
        check("bad amount refused", T.create(U("tv.emp"), dict(base, est_cost="abc"))[1] == "hrm.trv.err.amount")
        check("purpose + destination required",
              T.create(U("tv.emp"), dict(base, purpose=" "))[1] == "hrm.trv.err.required")
        check("international without passport refused",
              T.create(U("tv.emp"), dict(base, trip_type="international"))[1] == "hrm.trv.err.no_passport")
        check("an employee cannot file for someone else",
              T.create(U("tv.emp"), dict(base, employee_id=emp["TV-OTH"]))[1] == "hrm.trv.err.forbidden")
        check("unlinked user cannot file", T.create(U("tv.plain"), base)[1] == "hrm.trv.err.not_linked")
        check("a department-scoped travel coordinator cannot file outside the scope",
              T.create(U("tv.scoped"), dict(base, employee_id=emp["TV-OTH"]))[1] == "hrm.trv.err.forbidden")
        picks = {x["employee_code"] for x in T.employee_choices(U("tv.coord"))}
        check("the coordinator's employee picker lists employees", {"TV-EMP", "TV-OTH"} <= picks, picks)
        check("the scoped picker stays in scope", "TV-OTH" not in {x["employee_code"]
                                                                   for x in T.employee_choices(U("tv.scoped"))})

        r = post("tv.emp", "/hr/travel/new", base)
        rid = int(re.search(r"/hr/travel/(\d+)", r.headers.get("Location", "")).group(1)) if r.status_code == 302 else 0
        t = q("SELECT * FROM hrm_trv_requests WHERE id=?", (rid,))
        check("trip filed via the page", bool(t) and t["status"] == "in_approval" and t["ref"] == f"TRV-{rid:05d}", t)
        check("money stored as Decimal text", t and t["est_cost"] == "1500.50" and t["advance_amount"] == "500.00", t)
        check("overlapping trip refused", T.create(U("tv.emp"), dict(base, depart_date=D(11), return_date=D(14)))[1]
              == "hrm.trv.err.overlap")

        # ---- visibility / IDOR ----
        check("traveller sees the trip", page("tv.emp", f"/hr/travel/{rid}")[0] == 200)
        check("manager sees the team trip", page("tv.mgr", f"/hr/travel/{rid}")[0] == 200)
        check("unrelated employee gets 404", page("tv.oth", f"/hr/travel/{rid}")[0] == 404)
        check("unrelated employee's list hides it", "TRV-" not in page("tv.oth", "/hr/travel")[1])
        check("leg add by an outsider refused",
              T.add_leg(U("tv.oth"), rid, {"kind": "car", "leg_date": D(10)}) == "hrm.trv.err.forbidden")
        r = post("tv.emp", f"/hr/travel/{rid}/legs", {"kind": "car", "leg_date": D(10)}, csrf=False)
        check("POST without CSRF refused", r.status_code in (400, 403), r.status_code)

        # ---- workflow: manager -> HR -> booking ----
        inst = t["wf_instance_id"]
        mt = [x for x in wf.pending_for(U("tv.mgr")) if x["instance_id"] == inst]
        check("manager has the first step", len(mt) == 1 and mt[0]["step_key"] == "manager", mt)
        check("HR has nothing yet", not [x for x in wf.pending_for(U("tv.hrm")) if x["instance_id"] == inst])
        r = post("tv.mgr", f"/hr/act/{mt[0]['id']}", {"decision": "approve", "next": f"/hr/travel/{rid}"})
        check("act redirects back to the trip", r.status_code == 302 and r.headers["Location"].endswith(f"/hr/travel/{rid}"),
              r.headers.get("Location"))
        ht = [x for x in wf.pending_for(U("tv.hrm")) if x["instance_id"] == inst]
        check("HR manager has the second step", len(ht) == 1 and ht[0]["step_key"] == "hr", ht)
        check("the traveller cannot approve it", wf.act(ht[0]["id"], U("tv.emp"), "approve")["ok"] is False)
        check("HR approves", wf.act(ht[0]["id"], U("tv.hrm"), "approve")["ok"])
        bt = [x for x in wf.pending_for(U("tv.coord")) if x["instance_id"] == inst]
        check("travel coordinator has the booking step", len(bt) == 1 and bt[0]["step_key"] == "booking", bt)
        res = wf.act(bt[0]["id"], U("tv.coord"), "approve")
        check("booking without an itinerary is vetoed", res.get("error") == "hrm.trv.err.no_legs", res)
        check("trip still in approval after the veto",
              q("SELECT status FROM hrm_trv_requests WHERE id=?", (rid,))["status"] == "in_approval")
        check("leg outside the trip dates refused",
              T.add_leg(U("tv.coord"), rid, {"kind": "flight", "leg_date": D(20)}) == "hrm.trv.err.leg_outside")
        check("bad leg time refused",
              T.add_leg(U("tv.coord"), rid, {"kind": "flight", "leg_date": D(10), "leg_time": "25:00"})
              == "hrm.trv.err.time")
        r = post("tv.coord", f"/hr/travel/{rid}/legs", {"kind": "hotel", "leg_date": D(10), "leg_time": "14:00",
                                                         "carrier": "Demo Hotel", "cost": "800", "booking_ref": "DH-1"})
        check("coordinator adds a leg", r.status_code == 302 and
              q("SELECT COUNT(*) AS n FROM hrm_trv_legs WHERE request_id=?", (rid,))["n"] == 1)
        res = wf.act(bt[0]["id"], U("tv.coord"), "approve")
        check("booking approved with a leg", res["ok"], res)
        check("trip is booked", q("SELECT status FROM hrm_trv_requests WHERE id=?", (rid,))["status"] == "booked")
        check("traveller rung: trip booked",
              bool(q("SELECT id FROM notifications WHERE module='hrm' AND target_user='tv.emp' AND link=?",
                     (f"/hr/travel/{rid}",))))
        check("traveller can no longer edit legs of a booked trip",
              T.add_leg(U("tv.emp"), rid, {"kind": "car", "leg_date": D(10)}) == "hrm.trv.err.forbidden")

        # ---- advance -> payroll advance ----
        check("someone else cannot take the advance", T.request_advance(U("tv.mgr"), rid, 1) == "hrm.trv.err.forbidden")
        r = post("tv.emp", f"/hr/travel/{rid}/advance", {"installments": "2"})
        t = q("SELECT * FROM hrm_trv_requests WHERE id=?", (rid,))
        a = t["advance_id"] and q("SELECT * FROM hrm_advances WHERE id=?", (t["advance_id"],))
        check("advance created as a payroll advance", bool(a) and a["employee_id"] == emp["TV-EMP"]
              and a["status"] == "in_approval" and a["principal"] in ("500.00", "500"), a)
        check("the advance is requested only once", T.request_advance(U("tv.emp"), rid, 1) == "hrm.trv.err.advance_done")

        # ---- expense claim soft link ----
        check("bad expense reference refused",
              T.set_expense_ref(U("tv.emp"), rid, "x;drop") == "hrm.trv.err.expense_ref")
        check("outsider cannot link an expense", T.set_expense_ref(U("tv.oth"), rid, "EXP-1") == "hrm.trv.err.forbidden")
        post("tv.emp", f"/hr/travel/{rid}/expense", {"expense_ref": "EXP-2026/0001"})
        check("expense reference stored",
              q("SELECT expense_ref FROM hrm_trv_requests WHERE id=?", (rid,))["expense_ref"] == "EXP-2026/0001")
        s, body = page("tv.emp", f"/hr/travel/{rid}")
        check("detail page shows itinerary + advance + expense", s == 200 and "DH-1" in body and "EXP-2026/0001" in body)

        # ---- reject path ----
        rid2, err = T.create(U("tv.emp"), dict(base, depart_date=D(30), return_date=D(31)))
        i2 = q("SELECT wf_instance_id FROM hrm_trv_requests WHERE id=?", (rid2,))["wf_instance_id"]
        mt = [x for x in wf.pending_for(U("tv.mgr")) if x["instance_id"] == i2]
        check("reject needs a reason", wf.act(mt[0]["id"], U("tv.mgr"), "reject")["ok"] is False)
        check("manager rejects", wf.act(mt[0]["id"], U("tv.mgr"), "reject", "Not this month")["ok"])
        check("trip is rejected", q("SELECT status FROM hrm_trv_requests WHERE id=?", (rid2,))["status"] == "rejected")

        # ---- withdraw path ----
        rid3, _ = T.create(U("tv.emp"), dict(base, depart_date=D(40), return_date=D(41)))
        check("someone else cannot withdraw", T.cancel(U("tv.mgr"), rid3, "x") in
              ("hrm.trv.err.cancel_not_requester", "hrm.trv.err.forbidden"))
        r = post("tv.emp", f"/hr/travel/{rid3}/cancel", {"reason": "Plans changed"})
        check("requester withdraws", q("SELECT status FROM hrm_trv_requests WHERE id=?", (rid3,))["status"] == "cancelled")
        check("booked trip cancel needs travel HR", T.cancel(U("tv.emp"), rid, "x") == "hrm.trv.err.forbidden")
        check("booked trip cancel needs a reason", T.cancel(U("tv.coord"), rid, " ") == "hrm.trv.err.reason")

        # ---- review fixes: cancel with an advance, unbookable trip, no-claim, double post ----
        adv_id = q("SELECT advance_id FROM hrm_trv_requests WHERE id=?", (rid,))["advance_id"]
        adv_inst = q("SELECT wf_instance_id FROM hrm_advances WHERE id=?", (adv_id,))["wf_instance_id"]
        check("travel HR cancels a booked trip", T.cancel(U("tv.coord"), rid, "Visa refused") is None
              and q("SELECT status FROM hrm_trv_requests WHERE id=?", (rid,))["status"] == "cancelled")
        check("its advance still in approval is withdrawn with it",
              q("SELECT status FROM hrm_advances WHERE id=?", (adv_id,))["status"] == "cancelled"
              and q("SELECT status FROM hrm_wf_instances WHERE id=?", (adv_inst,))["status"] == "cancelled"
              and not q("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", (adv_inst,)))
        check("a cancelled advance's status is translated in en/ar/tr (QA crawl)", all(
            '"hrm.pay.ast.cancelled"' in (ROOT / "app/static/i18n" / f"{l}.json").read_text(encoding="utf-8")
            for l in ("en", "ar", "tr")))
        check("the traveller is told", bool(q("SELECT id FROM notifications WHERE ext_key=? AND target_user='tv.emp'",
                                              (f"hrm:trv:cancel:{rid}",))))

        def booked(d0, d1):
            r_, _ = T.create(U("tv.emp"), dict(base, depart_date=D(d0), return_date=D(d1)))
            i_ = q("SELECT wf_instance_id FROM hrm_trv_requests WHERE id=?", (r_,))["wf_instance_id"]
            for who in ("tv.mgr", "tv.hrm"):
                wf.act([x for x in wf.pending_for(U(who)) if x["instance_id"] == i_][0]["id"], U(who), "approve")
            return r_, i_

        rid6, i6 = booked(60, 61)
        bt6 = [x for x in wf.pending_for(U("tv.coord")) if x["instance_id"] == i6]
        s, body = page("tv.coord", f"/hr/travel/{rid6}")
        check("the booking step offers 'cannot be booked'", s == 200 and "hrm.trv.d.unbookable_btn" in body)
        r = post("tv.coord", f"/hr/act/{bt6[0]['id']}", {"decision": "reject", "reason": "No seats",
                                                         "next": f"/hr/travel/{rid6}"})
        check("travel desk closes a trip that cannot be booked",
              q("SELECT status FROM hrm_trv_requests WHERE id=?", (rid6,))["status"] == "rejected")

        rid7, i7 = booked(70, 71)
        T.add_leg(U("tv.coord"), rid7, {"kind": "car", "leg_date": D(70)})
        wf.act([x for x in wf.pending_for(U("tv.coord")) if x["instance_id"] == i7][0]["id"], U("tv.coord"), "approve")
        conn = get_db()
        conn.execute("UPDATE hrm_trv_requests SET advance_id=-1 WHERE id=?", (rid7,))
        conn.commit()
        conn.close()
        check("a second post while the first is filing is refused",
              T.request_advance(U("tv.emp"), rid7, 1) == "hrm.trv.err.advance_done")
        conn = get_db()
        conn.execute("UPDATE hrm_trv_requests SET advance_id=NULL, depart_date=?, return_date=? WHERE id=?",
                     (D(-5), D(-3), rid7))
        conn.commit()
        conn.close()
        mw = dict((k, n) for k, n, _ in T.my_work_items(U("tv.emp")))
        check("a returned trip asks for its expense claim", "hrm.trv.mw.expense" in mw, mw)
        check("'no expense claim' recorded", T.set_expense_ref(U("tv.emp"), rid7, "", True) is None
              and q("SELECT expense_ref FROM hrm_trv_requests WHERE id=?", (rid7,))["expense_ref"] == T.NO_CLAIM)
        mw = dict((k, n) for k, n, _ in T.my_work_items(U("tv.emp")))
        check("... and the reminder clears", "hrm.trv.mw.expense" not in mw, mw)
        check("advance requested once more", T.request_advance(U("tv.emp"), rid7, 1) is None)
        a7 = q("SELECT advance_id FROM hrm_trv_requests WHERE id=?", (rid7,))["advance_id"]
        conn = get_db()
        conn.execute("UPDATE hrm_advances SET status='disbursed' WHERE id=?", (a7,))
        conn.commit()
        conn.close()
        check("cancel with a paid advance", T.cancel(U("tv.coord"), rid7, "Trip called off") is None)
        check("the paid advance is flagged on the trip", T.get(U("tv.coord"), rid7)["advance_orphan"])
        check("payroll is rung about it", bool(q("SELECT id FROM notifications WHERE ext_key LIKE ? AND target_user='tv.pay'",
                                                 (f"hrm:trv:adv_orphan:{a7}:%",))))
        mw = dict((k, n) for k, n, _ in T.my_work_items(U("tv.pay")))
        check("payroll's my-work lists it", mw.get("hrm.trv.mw.orphan_adv") == 1, mw)

        # ---- traveller profile: passport ----
        check("bad passport number refused", T.save_profile(U("tv.emp"), emp["TV-EMP"], {"passport_no": "AB-12"})
              == "hrm.trv.err.passport_no")
        check("bad phone refused", T.save_profile(U("tv.emp"), emp["TV-EMP"], {"emergency_phone": "call me"})
              == "hrm.trv.err.phone")
        r = post("tv.emp", "/hr/travel/profile", {"passport_no": "A1234567", "passport_expiry": D(20),
                                                  "passport_country": "Demo", "seat_pref": "aisle"})
        p = q("SELECT * FROM hrm_trv_profiles WHERE employee_id=?", (emp["TV-EMP"],))
        check("passport stored encrypted", p and p["passport_enc"] and "A1234567" not in p["passport_enc"], p)
        _, body = page("tv.coord", f"/hr/travel/profiles/{emp['TV-EMP']}")
        check("travel coordinator sees the number masked", "A1234567" not in body and "4567" in body)
        check("travel coordinator sees the expiry masked", D(20) not in body and "••••-••-••" in body)
        _, body = page("tv.hrm", f"/hr/travel/profiles/{emp['TV-EMP']}")
        check("sensitive viewer sees it unmasked", "A1234567" in body and D(20) in body)
        check("unmasked view audited", bool(q("SELECT id FROM audit_logs WHERE action='hrm_trv_profile_reveal'")))
        check("employee cannot open another profile",
              page("tv.oth", f"/hr/travel/profiles/{emp['TV-EMP']}")[0] in (302, 403, 404))
        T.save_profile(U("tv.coord"), emp["TV-EMP"], {"meal_pref": "halal", "passport_expiry": ""})
        check("a coordinator's save (expiry masked, posted blank) keeps the expiry",
              q("SELECT passport_expiry, meal_pref FROM hrm_trv_profiles WHERE employee_id=?", (emp["TV-EMP"],))
              == {"passport_expiry": D(20), "meal_pref": "halal"})
        check("the coordinator may edit, a stranger may not",
              T.save_profile(U("tv.oth"), emp["TV-EMP"], {"notes": "x"}) == "hrm.trv.err.forbidden")
        post("tv.emp", "/hr/travel/profile", {"passport_no": "", "passport_expiry": D(20), "seat_pref": "window"})
        check("blank number keeps the stored passport",
              q("SELECT passport_enc FROM hrm_trv_profiles WHERE employee_id=?", (emp["TV-EMP"],))["passport_enc"]
              == p["passport_enc"])
        check("passport expiring before return refused", T.create(U("tv.emp"), dict(
            base, trip_type="international", depart_date=D(50), return_date=D(52)))[1] == "hrm.trv.err.passport_expires")
        rid4, err = T.create(U("tv.emp"), dict(base, trip_type="international", depart_date=D(15), return_date=D(16)))
        check("international trip with a valid passport accepted", rid4 and not err, err)

        # ---- passport expiry sweep (window 60 days: expiry is in 20) ----
        n1 = T.expiry_sweep()
        n2 = T.expiry_sweep()
        check("expiry sweep rings once", n1 == 1 and n2 == 0, (n1, n2))
        check("traveller and the travel coordinators rung", bool(q("SELECT id FROM notifications WHERE target_user='tv.emp' "
                                                                  "AND ext_key LIKE 'hrm:trv:pp:%'")) and
              bool(q("SELECT id FROM notifications WHERE target_user='tv.coord' AND ext_key LIKE 'hrm:trv:pp:hr:%'")))
        mw = dict((k, n) for k, n, _ in T.my_work_items(U("tv.emp")))
        check("my-work shows the expiring passport", "hrm.trv.mw.passport" in mw, mw)
        check("expiring list for travel HR masks the date", T.expiring(U("tv.coord"))[0]["passport_expiry"] is None)
        check("expiring list hidden from employees", T.expiring(U("tv.emp")) == [])

        # ---- the trip's advance comes off its expense claim (HTP-18) ----
        from app.hrm.expenses import services as X
        from app.hrm.payroll.advances import outstanding
        def sql(s_, a=()):
            cx = get_db()
            r_ = cx.execute(s_, a)
            cx.commit()
            i_ = r_.lastrowid
            cx.close()
            return i_
        def trip(a, b, status="booked", who="TV-EMP"):
            return sql("INSERT INTO hrm_trv_requests (ref, employee_id, destination, purpose, depart_date, return_date, status, "
                       "requested_by, created_at) VALUES (?,?,'Demo City','Demo','%s','%s',?,?,'2026-01-01')" % (a, b),
                       (f"T-{a}-{b}", emp[who], status, uid["tv.emp"]))
        def paid_advance(tr, amount):
            aid = sql("INSERT INTO hrm_advances (employee_id, kind, principal, installments, status, first_period, created_at) VALUES "
                      "(?,'advance',?,1,'disbursed',?,'2026-01-01')", (emp["TV-EMP"], amount, S.today().strftime("%Y-%m")))
            sql("INSERT INTO hrm_advance_ledger (advance_id, entry_type, amount, period, created_at) VALUES (?,'disbursement',?,?,"
                "'2026-01-01')", (aid, amount, S.today().strftime("%Y-%m")))
            sql("UPDATE hrm_trv_requests SET advance_id=? WHERE id=?", (aid, tr))
            return aid
        def claim(ref, total, tr):
            i_ = sql("INSERT INTO hrm_exp_claims (ref, employee_id, title, currency, total, status, created_at) VALUES "
                     "(?,?,'Demo trip','EGP',?,'approved','2026-01-01')", (ref, emp["TV-EMP"], total))
            sql("UPDATE hrm_trv_requests SET expense_ref=? WHERE id=?", (ref, tr))
            return i_
        def out_(aid):
            cx = get_db()
            try:
                return str(outstanding(cx, aid))
            finally:
                cx.close()
        sql("UPDATE users SET role='super_admin' WHERE id=?", (uid["tv.pay"],))
        r1 = trip(D(-9), D(-8))
        a1, c1 = paid_advance(r1, "800"), claim("EXP-DEMO-1", "500", r1)
        head, rows_ = X.payment_list(U("tv.pay"))
        check("a claim the advance covers is not on the payment list", "EXP-DEMO-1" not in str(rows_), rows_)
        X.mark_paid(U("tv.pay"), c1, "")
        cl = q("SELECT * FROM hrm_exp_claims WHERE id=?", (c1,))
        check("advance 800, claim 500: nothing is paid out, 300 stays on the advance", cl["status"] == "paid"
              and cl["pay_method"] == "advance" and out_(a1) in ("300", "300.00", "300.000")
              and q("SELECT status FROM hrm_advances WHERE id=?", (a1,))["status"] == "disbursed", (dict(cl), out_(a1)))
        c2 = claim("EXP-DEMO-2", "1000", r1)
        head, rows_ = X.payment_list(U("tv.pay"))
        check("a second claim pays only what the rest of the advance does not cover (700)",
              any(x[0] == "EXP-DEMO-2" and x[4] in ("700", "700.00", "700.000") for x in rows_), rows_)
        X.mark_paid(U("tv.pay"), c2, "")
        cl = q("SELECT * FROM hrm_exp_claims WHERE id=?", (c2,))
        check("... the advance is settled, never negative, and both are audited", out_(a1) in ("0", "0.00", "0.000")
              and q("SELECT status FROM hrm_advances WHERE id=?", (a1,))["status"] == "settled"
              and cl["status"] == "paid" and float(cl["advance_netted"]) == 300
              and q("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_trv_advance_netted'")["n"] == 2,
              (dict(cl), out_(a1)))
        try:
            X.mark_paid(U("tv.pay"), c2, "")
        except Exception:
            pass
        check("... paying twice takes nothing more", q("SELECT COUNT(*) AS n FROM hrm_advance_ledger WHERE advance_id=? AND "
                                                       "entry_type='trip_settlement'", (a1,))["n"] == 1 and out_(a1)[0] == "0")
        # ---- a leaver's trips (finding 101) ----
        lwd = D(100)
        t1, t2, t3, t4 = (trip(D(90), D(91), "in_approval"), trip(D(99), D(105)), trip(D(110), D(112)),
                          trip(D(110), D(112), who="TV-OTH"))
        cx = get_db()
        n = T.cancel_for_leaver(cx, emp["TV-EMP"], lwd, U("tv.hrm"))
        cx.rollback()
        cx.close()
        check("cancel_for_leaver never commits by itself", n >= 2 and
              q("SELECT status FROM hrm_trv_requests WHERE id=?", (t3,))["status"] == "booked", n)
        cx = get_db()
        T.cancel_for_leaver(cx, emp["TV-EMP"], lwd, U("tv.hrm"))
        cx.commit()
        cx.close()
        st = [q("SELECT status FROM hrm_trv_requests WHERE id=?", (i_,))["status"] for i_ in (t1, t2, t3, t4)]
        check("a leaver's undecided trips and those after the last day are cancelled; under way and other people's stay",
              st == ["cancelled", "booked", "cancelled", "booked"], st)
        check("... and the travel desk is told to cancel the bookings", q(
            "SELECT id FROM notifications WHERE target_user='tv.coord' AND ext_key LIKE ?", (f"hrm:trv:leaver:{t3}%",)))
        cx = get_db()
        check("... a second run finds nothing", T.cancel_for_leaver(cx, emp["TV-EMP"], lwd, U("tv.hrm")) == 0)
        cx.close()

        # ---- /hr/approvals names the trip (finding 109) ----
        from app.hrm.core import inbox
        cx = get_db()
        w_ = [inbox._what(cx, {"subject_type": "travel", "subject_id": t3, "process_key": "trv_travel"}, {}, "en", am) for am in (True, False)]
        cx.close()
        check("the approvals inbox says which trip and links to it", "Demo City" in str(w_[1]) and w_[0][2] == f"/hr/travel/{t3}", w_)

        # ---- pages ----
        for n, urls in (("tv.emp", ("/hr/travel", "/hr/travel/new", "/hr/travel/profile", f"/hr/travel/{rid}")),
                        ("tv.coord", ("/hr/travel", "/hr/travel/new", f"/hr/travel/{rid}",
                                      f"/hr/travel/profiles/{emp['TV-EMP']}"))):
            for u in urls:
                s, _ = page(n, u)
                check(f"{n} renders {u}", s == 200, s)
        check("an unlinked user has no HR travel access", page("tv.plain", "/hr/travel/new")[0] in (302, 403))
        s, body = page("tv.coord", "/search?q=TRV")
        check("global search finds trips", s == 200 and f"TRV-{rid:05d}" in body)

    print("\n%d failure(s)" % len(FAIL) if FAIL else "\nALL GREEN")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

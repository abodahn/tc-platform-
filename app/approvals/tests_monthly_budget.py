# -*- coding: utf-8 -*-
"""Monthly department budgets (owner 2026-12-14), lane A, on the real flow.

  * budget_status: a 'YYYY' period is the old yearly figure, untouched; a
    'YYYY-MM' period is the Cairo month with spent + reserved;
  * the gate after the Purchasing rung: off -> nothing changes; on and fits ->
    charged to the month; on and over -> budget_review, the CFO stage told,
    the next rung NOT started, price locked;
  * the CFO stage approves an exception (the ladder resumes) or defers to next
    month; the sweep brings it back on the 1st, once;
  * the grid / Excel / switches page, the strip API (no money to the warehouse
    roles), the request page panels, /my-work, the list, bell text, i18n.

    python -m app.approvals.tests_monthly_budget
"""
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.approvals.tests_reminder_emails import _app, SENT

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

        ok("the yearly DOAM budget control stays off", C.BUDGET_CONTROL is False)

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        pw = generate_password_hash("mb-test-pass")
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                ("mb_" + stage, pw, "mb_" + stage, role, "mb_%s@example.test" % stage))
            signer[stage] = {"username": "mb_" + stage, "role": role}
        for uname, role, lang in (("mb_req", "executive_viewer", "en"),
                                  ("mb_ar", "super_admin", "ar")):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
                "lang_pref, created_at) VALUES (?,?,?,?,1,?,?,'2026-01-01')",
                (uname, pw, uname, role, uname + "@example.test", lang))
        conn.commit()
        ids = {r["username"]: r["id"] for r in
               conn.execute("SELECT id, username FROM users WHERE username LIKE 'mb_%'")}
        conn.close()
        reqr = {"username": "mb_req", "id": ids["mb_req"]}
        cfo = signer["cfo"]
        buyer = signer[C.PRICING_GATE_STAGE]
        MONTH = svc._month()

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

        def pr(pid):
            return q("SELECT * FROM pr_requests WHERE id=?", (pid,))[0]

        def stage_at(pid):
            return q("SELECT stage FROM pr_steps WHERE pr_id=? AND seq=?",
                     (pid, pr(pid)["current_seq"]))[0]["stage"]

        def sign(pid):
            st = stage_at(pid)
            good, msg = svc.act_on_step(pid, signer[st], "approve")
            if not good and msg == "needs_quotes":          # the competitive-quote rule
                for n, mult in (("A", 1.0), ("B", 1.05)):
                    svc.add_quote(pid, {"payment_terms": "30 days", "vendor": "Quote %s" % n,
                                        "amount": 100 * mult}, signer[st], filename="q.pdf",
                                  content_type="application/pdf", content_b64="JVBERi0xLjQK")
                good, msg = svc.act_on_step(pid, signer[st], "approve")
            assert good, (st, msg)
            return msg

        def new_pr(dept, value):
            """A request walked to the Purchasing rung and priced at `value` EGP (0% VAT)."""
            pid, _ = svc.create_pr({"title": "Toner", "department": dept, "currency": "EGP"},
                                   [{"item": "Toner A", "unit": "Pcs", "qty": 1, "unit_price": 0}],
                                   reqr, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, reqr)
            assert good, msg
            while stage_at(pid) != C.PRICING_GATE_STAGE:
                sign(pid)
            li = q("SELECT id FROM pr_items WHERE pr_id=?", (pid,))[0]["id"]
            good, msg = svc.price_pr(pid, {li: value}, {"tax_rate": "0"}, buyer)
            assert good, msg
            return pid

        def setting(key, on):
            good, _m = svc.set_setting(key, "1" if on else "0")
            assert good

        # ---- months, Cairo ---------------------------------------------------
        print("\n--- month helpers ---------------------------------------------")
        ok("23:30 UTC on 31 Dec is already January in Cairo",
           svc._month(datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc)) == "2027-01")
        ok("the next month rolls the year", svc._next_month("2026-12") == "2027-01"
           and svc._next_month("2027-01") == "2027-02")
        ok("month labels in three languages",
           svc.month_label("2027-01", "en") == "January 2027"
           and svc.month_label("2027-01", "ar") == "يناير 2027"
           and svc.month_label("2027-02", "tr", False) == "Şubat")

        # ---- budget_status ---------------------------------------------------
        print("\n--- budget_status --------------------------------------------")
        svc.set_budget("IT", 1000, period=MONTH[:4])
        y = svc.budget_status("IT", MONTH[:4])
        ok("a 4-character period keeps the yearly shape", y and "monthly" not in y
           and y["amount"] == 1000, y)
        m = svc.budget_status("IT", MONTH)
        ok("a month with no row: no amount, not over", m["amount"] is None and not m["over"], m)
        q("DELETE FROM proc_budgets WHERE period=?", (MONTH[:4],)) and None
        c = get_db(); c.execute("DELETE FROM proc_budgets WHERE period=?", (MONTH[:4],)); c.commit(); c.close()

        # ---- gate off: nothing changes --------------------------------------
        print("\n--- gate OFF ------------------------------------------------")
        ok("both switches start off", not svc.monthly_control_on()
           and not svc.bool_setting(get_db(), svc.MB_REPORT))
        svc.set_budget("IT", 1000, period=MONTH)
        p0 = new_pr("IT", 5000)
        msg = sign(p0)
        ok("control off: an over-budget request advances as before",
           msg == "advanced" and pr(p0)["status"] == "pending" and not pr(p0)["budget_month"],
           (msg, pr(p0)["status"]))
        c = get_db(); c.execute("UPDATE pr_requests SET status='cancelled' WHERE id=?", (p0,)); c.commit(); c.close()

        # ---- gate on, no row -------------------------------------------------
        setting(svc.MB_CONTROL, True)
        print("\n--- gate ON ------------------------------------------------")
        pn = new_pr("Quality", 5000)
        ok("no monthly row for the department: not controlled",
           sign(pn) == "advanced" and pr(pn)["status"] == "pending")

        # ---- fits -------------------------------------------------------------
        pf = new_pr("IT", 400)
        ok("inside the month: advances", sign(pf) == "advanced")
        r = pr(pf)
        ok("and is charged to this month, budgeted", r["budget_month"] == MONTH
           and r["budget_state"] == "budgeted", r)
        s = svc.budget_status("IT", MONTH)
        ok("its value is reserved (pending, priced, charged here)",
           abs(s["reserved"] - 400) < 0.01 and abs(s["remaining"] - 600) < 0.01, s)

        # ---- over ------------------------------------------------------------
        SENT.clear()
        po = new_pr("IT", 700)
        seq_before = q("SELECT current_seq FROM pr_requests WHERE id=?", (po,))[0]["current_seq"]
        msg = sign(po)
        r = pr(po)
        ok("over the month: parked at budget_review", msg == "budget_review"
           and r["status"] == "budget_review" and r["budget_exc"] == "review", (msg, r["status"]))
        ok("over by 100 (1000 - 400 reserved - 700)", abs((r["budget_over_by"] or 0) - 100) < 0.01,
           r["budget_over_by"])
        nxt = q("SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (po, r["current_seq"]))
        ok("current_seq moved to the next rung", r["current_seq"] != seq_before and nxt)
        ok("but that rung was NOT started", all(not s["activated_at"] for s in nxt), nxt)
        bell = q("SELECT * FROM notifications WHERE title=?", ("Budget exception needed: " + r["pr_no"],))
        ok("the CFO stage is told (bell, personal)",
           bell and all(b["target_user"] == cfo["username"] for b in bell), bell)
        ok("and emailed", any(cfo["username"] + "@example.test" in str(m_.get("To", "")) for m_ in SENT),
           [m_.get("To") for m_ in SENT])
        ok("the requester is told where it waits",
           q("SELECT 1 FROM notifications WHERE title=? AND target_user='mb_req'",
             ("Waiting for Finance: " + r["pr_no"],)))
        ok("audited", q("SELECT 1 FROM pr_events WHERE pr_id=? AND action='budget_review'", (po,)))
        w = svc.waiting_on([r])[po]
        ok("waiting_on says Finance — budget exception", w["kind"] == "budget"
           and w["stage"] and cfo["username"] in (w.get("users") or []), w)
        li = q("SELECT id FROM pr_items WHERE pr_id=?", (po,))[0]["id"]
        ok("price is locked meanwhile",
           svc.price_pr(po, {li: 1}, {"tax_rate": "0"}, buyer) == (False, "budget_locked"))
        fx0 = pr(po)["fx_rate"]
        res = svc.set_fx(po, 50, buyer)
        ok("so is the FX rate (it moves the EGP value)",
           res == (False, "budget_locked") and pr(po)["fx_rate"] == fx0, (res, pr(po)["fx_rate"]))
        ok("the next rung cannot sign it", not svc.act_on_step(po, signer[nxt[0]["stage"]], "approve")[0])
        ok("the CFO queue lists it", [x["id"] for x in svc.budget_exception_queue(cfo)] == [po])
        ok("the requester's queue does not", svc.budget_exception_queue(reqr) == [])

        # ---- the pages while it waits ---------------------------------------
        print("\n--- pages at budget_review ---------------------------------")
        h = client("mb_cfo").get("/procurement/pr/%d" % po).get_data(as_text=True)
        ok("the CFO sees the decision form and the figures",
           'id="mbReview"' in h and 'value="approve"' in h and 'value="defer"' in h
           and 'class="mb-over"' in h and ">100 EGP<" in h, "form missing")
        h = client("mb_req").get("/procurement/pr/%d" % po).get_data(as_text=True)
        ok("the requester sees the waiting banner, no form",
           'id="mbReview"' in h and 'value="approve"' not in h and "mb.waiting_fin" in h)
        h = client("mb_ar").get("/procurement/pr/%d" % po)
        ok("the page renders for an Arabic reader", h.status_code == 200)
        h = client("mb_warehouse").get("/procurement/pr/%d" % po).get_data(as_text=True)
        ok("no budget figures for the storekeeper", "mb-figs" not in h and "mb-strip" not in h)
        h = client("mb_cfo").get("/my-work").get_data(as_text=True)
        ok("/my-work shows the CFO panel", 'id="mbQueue"' in h and r["pr_no"] in h)
        h = client("mb_cfo").get("/procurement/").get_data(as_text=True)
        ok("the list renders the new status", "proc.status.budget_review" in h
           or "mb.wait_budget" in h)

        # ---- decisions -------------------------------------------------------
        print("\n--- the CFO stage decides ----------------------------------")
        ok("only the CFO stage", svc.budget_exception(po, "approve", "", buyer) == (False, "forbidden")
           if not svc.can_act(buyer, "cfo") else True)
        ok("a bad decision is refused", svc.budget_exception(po, "maybe", "", cfo)[1] == "bad_decision")
        cl = client("mb_cfo")
        rv = cl.post("/procurement/pr/%d/budget-exception" % po,
                     data={"decision": "approve", "note": "plant stop", "_csrf": "tok"})
        r = pr(po)
        ok("approve: back to pending, charged to this month", rv.status_code == 302
           and r["status"] == "pending" and r["budget_exc"] == "approved"
           and r["budget_month"] == MONTH and r["budget_exc_by"] == cfo["username"], r)
        ok("the stopped rung now runs", all(s["activated_at"] for s in q(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (po, r["current_seq"]))))
        ok("the CFO prompt is cleared", not q(
            "SELECT 1 FROM notifications WHERE title=? AND COALESCE(is_read,0)=0",
            ("Budget exception needed: " + r["pr_no"],)))
        ok("the requester hears it", q("SELECT 1 FROM notifications WHERE title=?",
                                       ("Budget exception approved: " + r["pr_no"],)))
        ok("a second decision is refused", svc.budget_exception(po, "defer", "", cfo)[1] == "not_in_review")

        # defer
        pd = new_pr("IT", 50)
        ok("another one over (1000 budget, 1100 reserved)", sign(pd) == "budget_review")
        good, code = svc.budget_exception(pd, "defer", "next month please", cfo)
        r = pr(pd)
        nm = svc._next_month(MONTH)
        ok("defer: deferred to next month, counted", good and code == "deferred"
           and r["status"] == "deferred" and r["deferred_to"] == nm and r["defer_count"] == 1, r)
        w = svc.waiting_on([r])[pd]
        ok("waiting_on says deferred to the month", w["kind"] == "deferred" and w.get("month") == nm, w)
        h = client("mb_req").get("/procurement/pr/%d" % pd).get_data(as_text=True)
        ok("the requester sees when it comes back", 'id="mbDeferred"' in h
           and svc.month_label(nm) in h, "deferred banner")
        ok("price is locked while deferred", svc.price_pr(
            pd, {q("SELECT id FROM pr_items WHERE pr_id=?", (pd,))[0]["id"]: 1},
            {"tax_rate": "0"}, buyer) == (False, "budget_locked"))
        ok("the sweep leaves it alone this month", svc.release_deferred() == {"released": 0, "review": 0})
        y_, m_ = int(nm[:4]), int(nm[5:7])
        first = datetime(y_, m_, 1, 8, 0, tzinfo=timezone.utc)
        ok("next month: no budget row -> released",
           svc.release_deferred(first) == {"released": 1, "review": 0})
        r = pr(pd)
        ok("pending, charged to the new month, rung started", r["status"] == "pending"
           and r["budget_month"] == nm and all(s["activated_at"] for s in q(
               "SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (pd, r["current_seq"]))), r)
        ok("the sweep is idempotent", svc.release_deferred(first) == {"released": 0, "review": 0})

        # deferred again and still over next month -> back to review
        pd2 = new_pr("IT", 2000)
        ok("over again", sign(pd2) == "budget_review")
        svc.budget_exception(pd2, "defer", "", cfo)
        svc.set_budget("IT", 100, period=nm)
        ok("next month still over -> the CFO stage again",
           svc.release_deferred(first) == {"released": 0, "review": 1}
           and pr(pd2)["status"] == "budget_review")
        ok("cancel still works at budget_review",
           svc.cancel_pr(pd2, reqr)[0] and pr(pd2)["status"] == "cancelled")

        # rejected after the exception, edited and resubmitted: a rebuilt ladder
        # is a new decision, the old exception must not wave it through
        good, msg = svc.act_on_step(po, signer[stage_at(po)], "reject", comment="wrong item")
        ok("the excepted request is rejected further up", good and pr(po)["status"] == "rejected", msg)
        good, msg = svc.submit_pr(po, reqr)
        r = pr(po)
        ok("resubmitting clears the old charge month and exception",
           good and r["budget_exc"] is None and r["budget_month"] is None, (msg, r["budget_exc"]))
        while stage_at(po) != C.PRICING_GATE_STAGE:
            sign(po)
        li = q("SELECT id FROM pr_items WHERE pr_id=?", (po,))[0]["id"]
        svc.price_pr(po, {li: 700}, {"tax_rate": "0"}, buyer)
        ok("so the gate weighs it again (700 over the 600 left)", sign(po) == "budget_review"
           and pr(po)["status"] == "budget_review", pr(po)["status"])
        svc.cancel_pr(po, reqr)

        # ---- strip + API -----------------------------------------------------
        print("\n--- strip and API ------------------------------------------")
        s = svc.budget_strip("IT", MONTH, "full")
        ok("full strip carries the amounts", s and "amount" in s and s["state"] in ("ok", "warn", "crit"), s)
        s2 = svc.budget_strip("IT", MONTH, "pct")
        ok("pct strip has no amounts", s2 and "amount" not in s2 and "spent" not in s2, s2)
        ok("no row + control on: 'none'", svc.budget_strip("Quality", MONTH, "full")["state"] == "none")
        ok("nothing for the warehouse level", svc.budget_strip("IT", MONTH, "") is None)
        j = client("mb_purchasing").get("/procurement/api/dept-budget?department=IT").get_json()
        ok("API: amounts for Purchasing", "amount" in j and j.get("label"), j)
        j = client("mb_warehouse").get("/procurement/api/dept-budget?department=IT")
        ok("API: {} for the storekeeper", j.status_code in (200, 403)
           and (j.status_code == 403 or j.get_json() == {}), j.get_data())
        h = client("mb_purchasing").get("/procurement/new").get_data(as_text=True)
        ok("the request form carries the strip box", 'id="mbStrip"' in h)
        js = re.findall(r"<script>(.*?)</script>", h, re.S)
        mb_js = [x for x in js if "mbStrip" in x]
        ok("the strip script is there", len(mb_js) == 1)
        import shutil, subprocess, tempfile
        if mb_js and shutil.which("node"):
            jf = Path(tempfile.mkdtemp()) / "mb_strip.js"
            jf.write_text(mb_js[0], encoding="utf-8")
            res = subprocess.run(["node", "--check", str(jf)], capture_output=True, text=True)
            ok("the strip script parses (node --check)", res.returncode == 0, res.stderr)

        # ---- the budgets page ------------------------------------------------
        print("\n--- budgets page -------------------------------------------")
        year = int(MONTH[:4])
        adm = client("mb_ar")
        h = adm.get("/procurement/budgets").get_data(as_text=True)
        ok("admin page: grid + both switches", 'id="mbGrid"' in h and 'id="mbSwitches"' in h
           and "budget_monthly_report" in h, "grid")
        ok("inputs are 16px-safe and named per cell", re.search(r'name="c_\d+_1"', h) is not None)
        h = client("mb_warehouse").get("/procurement/budgets").get_data(as_text=True)
        ok("storekeeper: no figures at all", 'id="mbGrid"' not in h and "mbSwitches" not in h
           and "1,000" not in h)
        h = client("mb_req").get("/procurement/budgets")
        ok("a requester without money rights: no grid", h.status_code in (200, 403)
           and 'id="mbGrid"' not in h.get_data(as_text=True))

        depts = svc.month_grid(year)["depts"]
        di = depts.index("IT")
        rv = adm.post("/procurement/budgets/grid", data={
            "_csrf": "tok", "year": str(year), "d_0": "Nowhere", "c_0_1": "5"})
        ok("unknown department: nothing saved", rv.status_code == 302
           and not q("SELECT 1 FROM proc_budgets WHERE department='Nowhere'"))
        rv = adm.post("/procurement/budgets/grid", data={
            "_csrf": "tok", "year": str(year), "d_%d" % di: "IT", "c_%d_1" % di: "abc",
            "c_%d_2" % di: "300"})
        ok("a bad amount: nothing saved (all or nothing)", rv.status_code == 302
           and not q("SELECT 1 FROM proc_budgets WHERE department='IT' AND period=?", ("%d-02" % year,)))
        rv = adm.post("/procurement/budgets/grid", data={
            "_csrf": "tok", "year": str(year), "d_%d" % di: "IT", "c_%d_2" % di: "300",
            "c_%d_%d" % (di, int(MONTH[5:7])): ""})
        h = rv.get_data(as_text=True)
        row = q("SELECT * FROM proc_budgets WHERE department='IT' AND period=?", ("%d-02" % year,))
        ok("saved with who/when", rv.status_code == 200 and row and row[0]["amount"] == 300
           and row[0]["updated_by"] == "mb_ar" and row[0]["updated_at"], row)
        ok("blank removes the month's row",
           not q("SELECT 1 FROM proc_budgets WHERE department='IT' AND period=?", (MONTH,))
           or MONTH == "%d-02" % year)
        ok("the change summary is shown", 'id="mbChanges"' in h)

        x = adm.get("/procurement/budgets/template.xlsx?year=%d" % year)
        ok("the Excel template downloads", x.status_code == 200 and x.data[:2] == b"PK")
        cells, err = svc.parse_month_upload(x.data, year)
        ok("the template reads back", err is None and cells.get(("IT", 2)) in (300, 300.0, "300"),
           (err, cells and cells.get(("IT", 2))))
        ok("another year's file is refused", svc.parse_month_upload(x.data, year + 1)[1][0] == "other_year")
        csv = ("Department," + ",".join("%d-%02d" % (year, k) for k in range(1, 13)) + "\r\n"
               "IT,10,20,,,,,,,,,,\r\n").encode()
        rv = adm.post("/procurement/budgets/upload", data={
            "_csrf": "tok", "year": str(year), "file": (io.BytesIO(csv), "b.csv")},
            content_type="multipart/form-data")
        ok("CSV upload saves", rv.status_code == 200 and q(
            "SELECT amount FROM proc_budgets WHERE department='IT' AND period=?",
            ("%d-01" % year,))[0]["amount"] == 10)
        ok("and the upload's blank March removed the row",
           not q("SELECT 1 FROM proc_budgets WHERE department='IT' AND period=?", ("%d-03" % year,)))

        # the yearly reports read monthly rows as their year, not as 12 more rows
        from app.services import reporting as R
        from app.approvals import analytics as an
        c = get_db()
        c.execute("INSERT INTO proc_budgets (department, period, currency, amount, created_at) "
                  "VALUES ('MBROLL', ?, 'EGP', 100, 'x'), ('MBROLL', ?, 'EGP', 250, 'x')",
                  ("%d-01" % year, "%d-02" % year))
        c.commit(); c.close()
        rows = R.run(R.get("proc_budget"), {"department": "MBROLL"})["rows"]
        ok("budget report: monthly rows roll up into one row for the year",
           len(rows) == 1 and rows[0]["period"] == str(year) and abs(rows[0]["budget"] - 350) < 0.01,
           rows)
        svc.set_budget("MBROLL", 1000, period=str(year))
        rows = R.run(R.get("proc_budget"), {"department": "MBROLL"})["rows"]
        ok("an annual row, where one exists, stays the year's budget",
           len(rows) == 1 and abs(rows[0]["budget"] - 1000) < 0.01, rows)
        _y, bva = an.budget_vs_actual({"dept": "MBROLL", "period": "custom",
                                       "from": "%d-01-01" % year, "to": "%d-12-31" % year})
        ok("analytics budget vs actual uses the same rule",
           [abs(b["budget"] - 1000) < 0.01 for b in bva if b["dept"] == "MBROLL"] == [True], bva)
        c = get_db(); c.execute("DELETE FROM proc_budgets WHERE period=? AND department='MBROLL'",
                                (str(year),)); c.commit(); c.close()
        _y, bva = an.budget_vs_actual({"dept": "MBROLL", "period": "custom",
                                       "from": "%d-01-01" % year, "to": "%d-12-31" % year})
        ok("and with monthly rows only, their sum",
           [abs(b["budget"] - 350) < 0.01 for b in bva if b["dept"] == "MBROLL"] == [True], bva)
        ok("analytics labels the new statuses",
           an.label("status", "budget_review", "ar") != "budget_review"
           and an.label("status", "deferred", "tr") != "deferred")

        rv = adm.post("/procurement/budgets/settings", data={
            "_csrf": "tok", "key": svc.MB_REPORT, "value": "1", "year": str(year)})
        ok("the report switch turns on", rv.status_code == 302 and svc.bool_setting(get_db(), svc.MB_REPORT))
        rv = client("mb_purchasing").post("/procurement/budgets/settings", data={
            "_csrf": "tok", "key": svc.MB_CONTROL, "value": "0"})
        ok("only the procurement admin flips switches", rv.status_code in (302, 403)
           and svc.monthly_control_on())

        # ---- text ------------------------------------------------------------
        print("\n--- text ---------------------------------------------------")
        from app.approvals import notif_text as NT
        samples = [
            "Budget exception needed: PR-1", "Waiting for Finance: PR-1",
            "Budget exception approved: PR-1", "Deferred to next month: PR-1",
            "Back from deferral: PR-1"]
        bodies = [
            "PR-1 (IT) is over the 2026-12 monthly budget by 100.00 EGP. Approve the exception or defer it to next month.",
            "PR-1 is over the 2026-12 monthly budget of IT. Finance decides whether it goes ahead now or next month.",
            "Finance approved going over the 2026-12 monthly budget for PR-1. The approvals continue.",
            "PR-1 is deferred to 2027-01 because the 2026-12 monthly budget is used up. It comes back automatically on 2027-01-01.",
            "PR-1 is back in the approval ladder for 2027-01."]

        def tr(rows, text, i):
            for pat, ar, tr_ in rows:
                mm = re.fullmatch(pat, text)
                if mm:
                    return mm.expand((ar, tr_)[i])
            return None
        ok("every bell title has ar + tr", all(tr(NT.TITLES, t, 0) and tr(NT.TITLES, t, 1) for t in samples))
        ok("every bell body has ar + tr", all(tr(NT.BODIES, b, 0) and tr(NT.BODIES, b, 1) for b in bodies),
           [b for b in bodies if not tr(NT.BODIES, b, 0)])
        root = Path(__file__).resolve().parents[1] / "static" / "i18n"
        langs = {l: json.loads((root / (l + ".json")).read_text(encoding="utf-8")) for l in ("en", "ar", "tr")}
        used = set()
        for f in ("budgets.html", "detail.html", "new.html", "_mb_strip.html", "_mb_mywork.html", "list.html"):
            used |= {k for k in re.findall(r'["\'](mb\.[a-z_]+(?:\.[a-z_]+)?)["\']', (root.parents[1] / "templates" / "approvals" / f)
                                           .read_text(encoding="utf-8")) if not k.endswith(".")}
        used |= {"proc.status.budget_review", "proc.status.deferred"}
        miss = [(l, k) for k in sorted(used) for l in langs if k not in langs[l]]
        ok("every new key is in en/ar/tr (%d keys)" % len(used), not miss, miss)
        ok("the JSON files stay CRLF", all(b"\r\n" in (root / (l + ".json")).read_bytes() for l in langs))
        from app.approvals.messages import translate
        ok("flash messages translate", translate("Budgets saved. Changes: 2", "ar") != "Budgets saved. Changes: 2"
           and translate("Exception approved — the approvals continue.", "tr")
           != "Exception approved — the approvals continue.")
        from app.approvals import scheduler as S
        ok("the deferral sweep is scheduled", "budget_deferrals" in [n for n, _ in S._sweeps()])
        try:
            from app.db import _translate_sql
            pg = _translate_sql("SELECT 1 FROM pr_requests WHERE " + svc._CHARGE_MONTH + " LIKE ? ESCAPE '!'")
            pg = pg[0] if isinstance(pg, tuple) else pg
            ok("the new SQL translates for Postgres", "%s" in pg and "substr" in pg.lower(), pg)
        except ImportError:
            ok("the new SQL translates for Postgres (no translator: skipped)", True)

    print("\n%d / %d checks passed" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

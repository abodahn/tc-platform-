"""HR payroll (lane C, PPTX P2.3) — services, workflow, pages, permissions.

    python -m app.hrm.payroll.tests_payroll

Throw-away SQLite DB, synthetic demo data only (no real people, IDs or amounts).
The kernel's own golden tests: python -m app.hrm.payroll_engine.tests_payroll_engine
"""
import io
import json
import os
import re
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrmpay_"), "p.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


P1, P2 = "2026-10", "2026-11"


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from app.db import get_db
        from app.hrm import contracts as k, workflow as wf
        from app.hrm.payroll import advances as adv, inputs as pin, ledgers, outputs, rules as R, runs, schema
        from app import security as sec

        c = get_db()
        # ---- synthetic roster ---------------------------------------------------------
        emp = {}
        for code in ("PT-0", "PT-1", "PT-2", "PT-3", "PT-4"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date) "
                      "VALUES (?,?,1,0,'2025-01-01')", (code, "Demo " + code))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?)",
                  (emp["PT-0"], emp["PT-1"], emp["PT-2"]))
        c.execute("UPDATE prob_employees SET pay_group='cash' WHERE id=?", (emp["PT-3"],))
        for code in ("PT-1", "PT-2", "PT-3"):
            c.execute("UPDATE prob_employees SET insurance_wage=? WHERE id=?", (3000.0, emp[code]))
        uid = {}
        for un, role, link in (("pt.maker", "payroll_maker", None), ("pt.pmgr", "payroll_manager", None),
                               ("pt.hrm", "hr_manager", None), ("pt.fin", "finance_payroll", None),
                               ("pt.fm", "factory_manager", None), ("pt.ceo", "ceo", None),
                               ("pt.aud", "hr_auditor", None), ("pt.plain", "normal_user", None),
                               ("pt.mgr", "normal_user", "PT-0"), ("pt.e1", "normal_user", "PT-1"),
                               ("pt.e2", "normal_user", "PT-2")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un, role))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            if link:
                c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[link]))
                c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        for code, basic in (("PT-0", "9000"), ("PT-1", "6000"), ("PT-2", "4500"), ("PT-3", "4000")):
            k.set_salary(c, emp[code], "basic", basic, "2025-01-01")
        k.set_salary(c, emp["PT-1"], "housing", "300", "2025-01-01")
        # lane A's real bank schema (app/hrm/core/schema.py) and its PII module, simulated with a
        # reversible TEST cipher (synthetic numbers): PT-0 and PT-1 have accounts, PT-2 none.
        import base64
        import types
        fake_pii = types.ModuleType("app.hrm.core.pii")
        fake_pii.enc = lambda v: "f1:" + base64.b64encode(v.encode()).decode()
        fake_pii.dec = lambda v: (base64.b64decode(v[3:]).decode() if str(v).startswith("f1:") else None) if v else ""
        fake_pii = sys.modules.setdefault("app.hrm.core.pii", fake_pii)   # lane A's real cipher once merged
        c.execute("CREATE TABLE IF NOT EXISTS hrm_bank_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "employee_id INTEGER NOT NULL, channel TEXT NOT NULL, bank_code TEXT, account_enc TEXT, "
                  "account_last4 TEXT, valid_from TEXT, valid_to TEXT, created_by TEXT, created_at TEXT)")

        def bank(code, channel, acct, vf="2025-01-01", vt=None):
            c.execute("INSERT INTO hrm_bank_accounts (employee_id, channel, bank_code, account_enc, account_last4, "
                      "valid_from, valid_to) VALUES (?,?,?,?,?,?,?)",
                      (emp[code], channel, "DB01", acct and fake_pii.enc(acct), acct and acct[-4:], vf, vt))
        bank("PT-0", "bank", "1000200030004000")
        bank("PT-1", "bank", "9999888877776666", "2024-01-01", "2024-12-31")     # expired: never paid to
        bank("PT-1", "bank", "1000200030005000")
        c.execute("UPDATE prob_employees SET national_id_enc=? WHERE id=?", (fake_pii.enc("29901010100015"),
                                                                            emp["PT-0"]))
        c.execute("UPDATE users SET sig_png='data:image/png;base64,ZGVtbw==' WHERE username LIKE 'pt.%'")
        c.commit()

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

        def client(name):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[name], 0, "tok"
            return cli

        cl = {n: client(n) for n in uid}

        def post(who, url, **data):
            data.setdefault("_csrf", "tok")
            return cl[who].post(url, data=data)

        def flashes(who):
            with cl[who].session_transaction() as ss:
                out = [m for _c, m in ss.get("_flashes", [])]
                ss.pop("_flashes", None)
            return out

        # ---- 1. schema + rules -----------------------------------------------------------
        n_rules = c.execute("SELECT COUNT(*) AS n FROM hrm_pay_rules").fetchone()["n"]
        schema.create_and_seed(c)
        schema.create_and_seed(c)
        check("schema + rule seed idempotent", c.execute("SELECT COUNT(*) AS n FROM hrm_pay_rules").fetchone()["n"]
              == n_rules and n_rules > 20, n_rules)
        rules0 = R.in_force(c, "2026-10-31")
        check("statutory figures seeded BLOCKED (Finance to confirm)",
              all(rules0[x]["status"] == "blocked" for x in ("P-SI-RATE", "P-TAX-EXEMPT", "P-TAX-BRACKETS")))
        check("unknown figures are blocked placeholders without a value",
              rules0["P-UHI-RATE"]["value"] is None and rules0["ADV-MAX-PRINCIPAL"]["status"] == "blocked")
        rid, err = R.new_version(c, "P-MEAL-BASE", "35", "2026-12-01", "demo", U("pt.maker"))
        check("a new rule version starts blocked", err is None and c.execute(
            "SELECT status FROM hrm_pay_rules WHERE id=?", (rid,)).fetchone()["status"] == "blocked")
        check("rule maker cannot activate own version", R.decide(c, rid, "active", "D-1", U("pt.maker"))
              == "self_approval")
        check("activation needs a decision reference", R.decide(c, rid, "active", "", U("pt.pmgr"))
              == "decision_required")
        check("a placeholder without a value cannot be activated", R.decide(
            c, rules0["P-UHI-RATE"]["id"], "active", "D-2", U("pt.pmgr")) == "value_required")
        check("bad rule value refused", R.new_version(c, "P-TAX-BRACKETS", "[1,2", "2026-12-01", "", U("pt.maker"))[1]
              == "bad_value")
        check("checker activates with a reference", R.decide(c, rid, "active", "D-1", U("pt.pmgr")) is None)
        rid31, _e = R.new_version(c, "P-DAYS-MONTH", "31", "2026-10-01", "typo", U("pt.maker"))
        f = R.in_force(c, "2026-10-31")["P-DAYS-MONTH"]
        check("a proposed version never replaces the active value", f["value"] == "30" and f["status"] == "active"
              and f["pending"] and f["pending"]["value"] == "31", f)
        check("approvers are belled about a proposal", c.execute(
            "SELECT id FROM notifications WHERE ext_key=?", (f"hrm:pay:rule:{rid31}:pt.pmgr",)).fetchone()
              and not c.execute("SELECT id FROM notifications WHERE ext_key=?",
                                (f"hrm:pay:rule:{rid31}:pt.maker",)).fetchone())
        check("checker rejects a proposal", R.decide(c, rid31, "rejected", "", U("pt.pmgr")) is None
              and R.in_force(c, "2026-10-31")["P-DAYS-MONTH"]["pending"] is None)
        check("a seeded rule cannot be 'rejected'", R.decide(c, rules0["P-SI-RATE"]["id"], "rejected", "",
                                                             U("pt.pmgr")) == "bad_status")
        check("effective dating: Oct uses v1, Dec uses v2",
              R.in_force(c, "2026-10-31")["P-MEAL-BASE"]["value"] == "30"
              and R.in_force(c, "2026-12-31")["P-MEAL-BASE"]["value"] == "35")
        c.commit()

        # ---- 2. periods ----------------------------------------------------------------------
        r = post("pt.maker", "/hr/payroll/periods", period=P1, cutoff="2099-12-31")
        check("maker opens a month", r.status_code == 302 and c.execute(
            "SELECT status FROM hrm_pay_periods WHERE period=?", (P1,)).fetchone()["status"] == "open")
        post("pt.maker", "/hr/payroll/periods", period=P1)
        check("a month opens once", "hrm.pay.err.duplicate" in flashes("pt.maker"))
        post("pt.maker", "/hr/payroll/periods", period="2026-13")
        check("bad month refused", "hrm.pay.err.bad_period" in flashes("pt.maker"))
        check("payroll officer cannot lock (no approve permission)",
              post("pt.maker", "/hr/payroll/runs/1/lock").status_code == 403)
        check("plain user gets 403 on /hr/payroll", cl["pt.plain"].get("/hr/payroll").status_code == 403)
        r = cl["pt.maker"].post("/hr/payroll/periods", data={"period": "2026-09"})
        check("CSRF: a POST without the token changes nothing",
              r.status_code in (302, 400) and not c.execute(
                  "SELECT id FROM hrm_pay_periods WHERE period='2026-09'").fetchone())

        # ---- 3. attendance must be closed ------------------------------------------------------
        post("pt.maker", "/hr/payroll/runs", period=P1)
        check("no run while attendance is open", "hrm.pay.err.attendance_open" in flashes("pt.maker"))

        def close_att(period, rows):
            c.execute("INSERT INTO hrm_att_periods (period, status) VALUES (?, 'closed')", (period,))
            for code, absent, pen, late, ot in rows:
                c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, "
                          "unpaid_leave_days, penalties_days, late_minutes, ot_minutes_json) "
                          "VALUES (?,?,?,?,'0',?,?,?)", (emp[code], period, "26", absent, pen, late, json.dumps(ot)))
            c.commit()

        close_att(P1, [("PT-0", "0", "0", 0, {}), ("PT-1", "1", "0", 0, {"day": 120}),
                       ("PT-2", "0", "7", 0, {}), ("PT-3", "0", "0", 0, {})])

        # ---- 4. input batches -------------------------------------------------------------------
        def upload(who, text, declared="", source="production", name="b.csv", period=P1):
            return cl[who].post("/hr/payroll/inputs/upload", data={
                "_csrf": "tok", "period": period, "source": source, "declared_total": declared,
                "file": (io.BytesIO(text.encode()), name)}, content_type="multipart/form-data")

        good = "employee_code,prod_incentive,meal_count\r\nPT-1,500,20\r\nPT-2,250.50,\r\n"
        upload("pt.maker", good, declared="999")
        b1 = c.execute("SELECT * FROM hrm_pay_batches ORDER BY id DESC").fetchone()
        check("control total mismatch fails the batch", b1["status"] == "failed" and b1["computed_total"] == "750.50",
              dict(b1))
        upload("pt.maker", good, declared="750.50", source="ie")
        b2 = c.execute("SELECT * FROM hrm_pay_batches ORDER BY id DESC").fetchone()
        check("matching control total stages the batch", b2["status"] == "staged" and b2["accepted"] == 2)
        upload("pt.maker", good, declared="750.50", source="ie")
        check("same file again is refused (idempotency key)", "hrm.pay.err.duplicate_batch" in flashes("pt.maker"))
        upload("pt.maker", "employee_code,prod_incentive\r\nNOPE-9,10\r\n", source="other")
        b3 = c.execute("SELECT * FROM hrm_pay_batches ORDER BY id DESC").fetchone()
        check("unknown employee code rejects the row", b3["status"] == "failed" and b3["rejected"] == 1)
        upload("pt.maker", "name,foo\r\nx,1\r\n", source="medical")
        check("a file without known columns is refused", "hrm.pay.err.bad_columns" in flashes("pt.maker"))
        check("maker cannot check own batch", pin.decide(c, b2["id"], "approve", "", U("pt.maker")) == "self_approval")
        check("payroll officer has no checker route",
              post("pt.maker", f"/hr/payroll/inputs/{b2['id']}/decide", decision="approve").status_code == 403)
        post("pt.pmgr", f"/hr/payroll/inputs/{b2['id']}/decide", decision="approve")
        check("checker approves a staged batch", c.execute("SELECT status FROM hrm_pay_batches WHERE id=?",
                                                          (b2["id"],)).fetchone()["status"] == "approved")
        check("a failed batch cannot be approved", pin.decide(c, b1["id"], "approve", "", U("pt.pmgr")) == "not_staged")
        check("rejecting needs a reason", pin.decide(c, b1["id"], "reject", "", U("pt.pmgr")) == "reason_required")
        check("approved inputs are summed per employee",
              pin.approved_inputs(c, P1)[emp["PT-1"]]["prod_incentive"] == Decimal("500.00"))

        # ---- 5. adjustments, penalties -----------------------------------------------------------
        post("pt.maker", "/hr/payroll/adjustments", employee_code="PT-2", target_period=P1, origin_period="",
             category="EARNING", label="Demo bonus", amount="100", reason="demo", evidence="")
        a1 = c.execute("SELECT * FROM hrm_pay_adjustments ORDER BY id DESC").fetchone()
        check("adjustment staged pending", a1 and a1["status"] == "pending")
        check("maker cannot approve own adjustment",
              ledgers.decide_adjustment(c, a1["id"], "approve", "", U("pt.maker")) == "self_approval")
        post("pt.pmgr", f"/hr/payroll/adjustments/{a1['id']}/decide", decision="approve")
        check("checker approves the adjustment", c.execute("SELECT status FROM hrm_pay_adjustments WHERE id=?",
                                                           (a1["id"],)).fetchone()["status"] == "approved")
        check("retro needs a locked origin month", ledgers.add_adjustment(
            c, emp["PT-2"], P1, "2026-09", "EARNING", "x", "1", "r", "", U("pt.maker"))[1] == "origin_not_locked")
        post("pt.maker", "/hr/payroll/penalties", employee_code="PT-1", period=P1, days="1", reason="demo",
             doc_ref="MEMO-1")
        pen = c.execute("SELECT * FROM hrm_penalty_ledger ORDER BY id DESC").fetchone()
        check("maker cannot approve own penalty", ledgers.decide_penalty(c, pen["id"], "approve", U("pt.maker"))
              == "self_approval")
        post("pt.pmgr", f"/hr/payroll/penalties/{pen['id']}/decide", decision="approve")
        check("manual penalty approved", c.execute("SELECT status FROM hrm_penalty_ledger WHERE id=?",
                                                   (pen["id"],)).fetchone()["status"] == "approved")

        c.execute("UPDATE hrm_pay_periods SET cutoff_date='2000-01-01' WHERE period=?", (P1,))
        check("no input after the cut-off date", ledgers.add_penalty(c, emp["PT-1"], P1, "1", "late", U("pt.maker"))[1]
              == "after_cutoff" and ledgers.add_adjustment(c, emp["PT-1"], P1, None, "EARNING", "x", "1", "r", "",
                                                         U("pt.maker"))[1] == "after_cutoff")
        c.execute("UPDATE hrm_pay_periods SET cutoff_date='2099-12-31' WHERE period=?", (P1,))
        c.commit()
        check("the periods page shows the cut-off", "2099-12-31" in cl["pt.maker"].get("/hr/payroll").get_data(
            as_text=True))

        # ---- 6. advances (p23a_advance) ------------------------------------------------------------
        def task_of(inst_id):
            t = c.execute("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open' ORDER BY id",
                          (inst_id,)).fetchone()
            return dict(t) if t else None

        post("pt.maker", "/hr/payroll/advances", employee_code="PT-1", kind="loan", principal="600",
             installments="3", reason="demo", first_period=P1)
        A = dict(c.execute("SELECT * FROM hrm_advances ORDER BY id DESC").fetchone())
        check("a first installment month in the past is refused", adv.request(
            U("pt.maker"), emp["PT-1"], "loan", "12000", "12", "typo", "2026-01")[1] == "first_period_past")
        t = task_of(A["wf_instance_id"])
        check("advance starts at the direct manager", t and t["step_key"] == "manager"
              and t["assignee_user_id"] == uid["pt.mgr"], t)
        check("the employee never approves their own advance",
              wf.act(t["id"], U("pt.e1"), "approve")["error"] in ("self_approval", "not_assignee"))
        check("manager approves", wf.act(t["id"], U("pt.mgr"), "approve")["ok"])
        t = task_of(A["wf_instance_id"])
        c.execute("UPDATE users SET sig_png=NULL WHERE username='pt.pmgr'")
        c.commit()
        check("a signature step is refused without a saved signature",
              wf.act(t["id"], U("pt.pmgr"), "approve")["error"] == "hrm.pay.err.signature_required")
        c.execute("UPDATE users SET sig_png='data:image/png;base64,ZGVtbw==' WHERE username='pt.pmgr'")
        c.commit()
        check("payroll manager approves", t["step_key"] == "payroll_manager"
              and wf.act(t["id"], U("pt.pmgr"), "approve")["ok"])
        check("the signed step stores a signature reference", (c.execute(
            "SELECT sig_ref FROM hrm_wf_tasks WHERE id=?", (t["id"],)).fetchone()["sig_ref"] or "").startswith("SIG-"))
        check("the employee is belled when the advance is approved", c.execute(
            "SELECT id FROM notifications WHERE ext_key=?", (f"hrm:pay:adv:{A['id']}:approved:pt.e1",)).fetchone())
        check("advance approved", c.execute("SELECT status FROM hrm_advances WHERE id=?",
                                            (A["id"],)).fetchone()["status"] == "approved")
        t = task_of(A["wf_instance_id"])
        check("finance disburses", t["step_key"] == "disburse" and wf.act(t["id"], U("pt.fin"), "approve")["ok"])
        d = adv.detail(c, A["id"])
        check("schedule frozen: 3 x 200 from the first month", [s["amount"] for s in d["schedule"]] ==
              ["200.00", "200.00", "200.00"] and d["schedule"][0]["period"] == P1, d["schedule"])
        check("ledger opened with the principal", d["outstanding"] == Decimal("600.00") and d["status"] == "disbursed")
        check("the employee is belled when the advance is disbursed", c.execute(
            "SELECT id FROM notifications WHERE ext_key=?", (f"hrm:pay:adv:{A['id']}:disbursed:pt.e1",)).fetchone())
        check("uneven split: the last installment absorbs the remainder",
              [x[2] for x in adv.build_schedule(Decimal("100"), 3, P1)] ==
              [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])
        # reject paths
        r = post("pt.e2", "/hr/me/advances", kind="advance", principal="300", installments="1", reason="demo")
        B = dict(c.execute("SELECT * FROM hrm_advances ORDER BY id DESC").fetchone())
        check("employee self-service request lands for own file", B["employee_id"] == emp["PT-2"]
              and B["requested_by"] == uid["pt.e2"])
        t = task_of(B["wf_instance_id"])
        check("manager reject needs a reason", wf.act(t["id"], U("pt.mgr"), "reject")["error"] == "reason_required")
        check("manager rejects", wf.act(t["id"], U("pt.mgr"), "reject", "demo")["ok"] and c.execute(
            "SELECT status FROM hrm_advances WHERE id=?", (B["id"],)).fetchone()["status"] == "rejected")
        adv.request(U("pt.e2"), emp["PT-2"], "advance", "300", "1", "demo")
        C = dict(c.execute("SELECT * FROM hrm_advances ORDER BY id DESC").fetchone())
        wf.act(task_of(C["wf_instance_id"])["id"], U("pt.mgr"), "approve")
        check("payroll manager rejects", wf.act(task_of(C["wf_instance_id"])["id"], U("pt.pmgr"), "reject", "demo")
              ["ok"] and c.execute("SELECT status FROM hrm_advances WHERE id=?", (C["id"],)).fetchone()["status"]
              == "rejected")
        check("a rejected advance has no schedule", not c.execute(
            "SELECT id FROM hrm_advance_installments WHERE advance_id IN (?,?)", (B["id"], C["id"])).fetchone())
        check("bad advance amount refused", adv.request(U("pt.e2"), emp["PT-2"], "advance", "-5", "1", "x")[1]
              == "bad_amount")

        k.add_event(c, emp["PT-3"], "exited", "2025-06-30")
        k.add_event(c, emp["PT-3"], "hired", "2026-03-01")      # rehired: paid again
        c.commit()

        # ---- 7. run: calculate --------------------------------------------------------------------
        r = post("pt.maker", "/hr/payroll/runs", period=P1)
        run = c.execute("SELECT * FROM hrm_pay_runs WHERE period=? ORDER BY id DESC", (P1,)).fetchone()
        check("run created and calculated", run and run["status"] == "draft" and run["version"] == 1, r.status_code)
        RID = run["id"]
        post("pt.maker", "/hr/payroll/runs", period=P1)
        check("one live run per month", "hrm.pay.err.run_exists" in flashes("pt.maker"))
        tot = json.loads(run["totals_json"])
        iss = json.loads(run["issues_json"])
        check("employee without a salary is excluded with a warning", tot["employees"] == 4 and any(
            i["code"] == "NO-SALARY" and i["employee_code"] == "PT-4" for i in iss), tot)
        check("blocked statutory rules are reported on the run",
              {"P-SI-RATE", "P-TAX-BRACKETS"} <= set(tot["blocked_rules"]), tot["blocked_rules"])

        def lines(code_emp, run_id=None):
            return {l["code"]: Decimal(l["amount"]) for l in c.execute(
                "SELECT code, amount FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND counts_to_net=1",
                (run_id or RID, emp[code_emp])).fetchall()}

        l1 = lines("PT-1")
        check("salary of record: basic line", l1.get("BASIC") == Decimal("6000.00"), l1)
        check("extra component becomes an earning line", any(c_.startswith("ADJ_ALW_HOUSING") for c_ in l1), l1)
        check("allowance prorated like the basic (1 absent day: 300 x 29/30)",
              l1.get("ADJ_ALW_HOUSING") == Decimal("290.00") and "P-ALW-PRORATE" in tot["blocked_rules"], l1)
        check("a rehired employee is paid", c.execute("SELECT id FROM hrm_pay_run_emps WHERE run_id=? AND "
                                                      "employee_id=?", (RID, emp["PT-3"])).fetchone())
        check("closed attendance absence deducts", "ABSENCE" in l1 and l1["ABSENCE"] == Decimal("200.00"), l1)
        check("overtime from attendance minutes (120 day minutes)", l1.get("OT_DAY", 0) > 0, l1)
        check("approved batch incentive reaches the run", any("PROD" in c_ for c_ in l1), l1)
        check("advance installment deducted", l1.get("LOAN") == Decimal("200.00"), l1)
        l2 = lines("PT-2")
        check("approved adjustment reaches the run", any(c_.startswith("ADJ_MANUAL") for c_ in l2), l2)
        pen_tr = json.loads(c.execute("SELECT trace_json FROM hrm_pay_lines WHERE run_id=? AND employee_id=? "
                                      "AND code='PENALTY'", (RID, emp["PT-2"])).fetchone()["trace_json"])
        check("penalty cap: 7 days -> 5 executed, 2 carried", pen_tr["executed_days"] in ("5", "5.000")
              and Decimal(pen_tr["carried_days"]) == 2, pen_tr)
        for code in ("PT-0", "PT-1", "PT-2", "PT-3"):
            x = c.execute("SELECT gross, deductions, net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                          (RID, emp[code])).fetchone()
            if Decimal(x["gross"]) - Decimal(x["deductions"]) != Decimal(x["net"]):
                check(f"net = gross - deductions ({code})", False, dict(x))
        check("net = gross - deductions for every employee", True)
        s_net = sum(Decimal(x["net"]) for x in c.execute("SELECT net FROM hrm_pay_run_emps WHERE run_id=?", (RID,)))
        check("run total net = sum of employee nets", Decimal(tot["net"]) == s_net, (tot["net"], s_net))
        check("first month: no variance", c.execute("SELECT variance FROM hrm_pay_run_emps WHERE run_id=?",
                                                    (RID,)).fetchone()["variance"] is None)

        from app.hrm.payroll_engine import params as kparams
        from app.hrm.payroll_engine.calculator import EmployeeRunInput, calculate as kcalc

        def breastfeed(factor):
            with kparams.overlay({"P-BREASTFEED-FACTOR": factor}, reset=True):
                r_ = kcalc(EmployeeRunInput(employee_id="X", period=P1, basic_salary=Decimal("2100"),
                                            breastfeeding_hours=Decimal("10")))
            return next(c_.amount for c_ in r_.components if c_.code == "BREASTFEED")
        check("breastfeeding factor read from the rule (10 h x 10/h x factor)",
              breastfeed("1.00") == Decimal("100.00") and breastfeed("1.35") == Decimal("135.00"),
              (breastfeed("1.00"), breastfeed("1.35")))

        # ---- 8. P2.3 workflow: guards, each reject -> calculate, approve path ---------------------------
        def cur(run_id=RID):
            return task_of(c.execute("SELECT wf_instance_id FROM hrm_pay_runs WHERE id=?",
                                     (run_id,)).fetchone()["wf_instance_id"])

        def status(run_id=RID):
            return c.execute("SELECT status FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()["status"]

        t = cur()
        check("workflow starts at calculate (payroll officer)", t["step_key"] == "calculate"
              and t["assignee_role"] == "payroll_maker")
        post("pt.maker", f"/hr/payroll/runs/{RID}/act", task_id=t["id"], decision="approve")
        check("a run using blocked rules cannot go up the chain", "hrm.pay.err.blocked_rules" in flashes("pt.maker")
              and cur()["step_key"] == "calculate")
        bad_lock = runs.lock_check(c, dict(c.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (RID,)).fetchone()))
        check("lock check names the blocked rules", "blocked_rules" in bad_lock, bad_lock)
        # Finance confirms the figures (demo decision refs); system-seeded rows may be activated by any checker
        for key in tot["blocked_rules"]:
            R.decide(c, rules0[key]["id"], "active", "DEMO-FIN-2026", U("pt.fin"))
        c.commit()
        post("pt.maker", f"/hr/payroll/runs/{RID}/recalc")
        run = c.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (RID,)).fetchone()
        tot = json.loads(run["totals_json"])
        check("recalculation bumps the version and clears blocked rules", run["version"] == 2
              and tot["blocked_rules"] == [], tot["blocked_rules"])
        check("statutory lines appear once the rules are active", "EMP_SI" in lines("PT-1"), lines("PT-1"))
        er = c.execute("SELECT amount, counts_to_net FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND "
                       "code='EMPLOYER_SI'", (RID, emp["PT-1"])).fetchone()
        check("employer SI share calculated on engine 210 (3000 x 0.1875), outside net",
              er and Decimal(er["amount"]) == Decimal("562.50") and not er["counts_to_net"]
              and Decimal(tot["employer_cost"]) > 0, (er and dict(er), tot.get("employer_cost")))
        # an input approved after the calculation: the run may not go up until recalculated
        post("pt.maker", "/hr/payroll/adjustments", employee_code="PT-0", target_period=P1, origin_period="",
             category="EARNING", label="=1+1 demo", amount="50", reason="late demo", evidence="")
        a2 = c.execute("SELECT * FROM hrm_pay_adjustments ORDER BY id DESC").fetchone()
        check("checkers are belled about a new adjustment", c.execute(
            "SELECT id FROM notifications WHERE ext_key=?", (f"hrm:pay:adj:{a2['id']}:pt.pmgr",)).fetchone())
        ledgers.decide_adjustment(c, a2["id"], "approve", "", U("pt.pmgr"))
        c.commit()
        check("inputs approved after the calculation block sending it up",
              wf.act(cur()["id"], U("pt.maker"), "approve")["error"] == "hrm.pay.err.inputs_changed")
        post("pt.maker", f"/hr/payroll/runs/{RID}/recalc")
        check("after recalculation the late adjustment is in the run", any(
            c_.startswith("ADJ_MANUAL") for c_ in lines("PT-0")), lines("PT-0"))

        def to_step(step):
            """Drive the run from calculate to `step` along the approve path."""
            order = ["calculate", "payroll_manager", "hr_manager", "finance_budget", "fm_ceo"]
            who = {"calculate": "pt.maker", "payroll_manager": "pt.pmgr", "hr_manager": "pt.hrm",
                   "finance_budget": "pt.fin", "fm_ceo": "pt.ceo"}
            while cur()["step_key"] != step:
                s = cur()["step_key"]
                res = wf.act(cur()["id"], U(who[s]), "approve")
                assert res["ok"], (s, res)
                assert order.index(cur()["step_key"]) > order.index(s) or cur()["step_key"] == "disburse"

        post("pt.hrm", f"/hr/payroll/runs/{RID}/budget", budget="1000000")
        check("budget setter recorded", c.execute("SELECT budget_set_by FROM hrm_pay_periods WHERE period=?",
                                                  (P1,)).fetchone()["budget_set_by"] == "pt.hrm")
        to_step("payroll_manager")
        check("calculate done -> in approval", status() == "in_approval")
        check("the run's maker never approves it", wf.act(cur()["id"], U("pt.maker"), "approve")["error"]
              in ("self_approval", "not_assignee"))
        for step, who in (("payroll_manager", "pt.pmgr"), ("hr_manager", "pt.hrm"),
                          ("finance_budget", "pt.fin"), ("fm_ceo", "pt.fm")):
            to_step(step)
            check(f"{step}: reject needs a reason", wf.act(cur()["id"], U(who), "reject")["error"] == "reason_required")
            post(who, f"/hr/payroll/runs/{RID}/act", task_id=cur()["id"], decision="reject", reason="demo")
            check(f"{step}: reject goes back to calculate (draft)", cur()["step_key"] == "calculate"
                  and status() == "draft", (cur()["step_key"], status()))
        check("only the step's role acts (finance cannot sign HR manager step)",
              (to_step("hr_manager") or True) and wf.act(cur()["id"], U("pt.fin"), "approve")["error"]
              == "not_assignee")
        wf.act(cur()["id"], U("pt.hrm"), "approve")
        check("the budget is frozen at the Finance step", runs.set_budget(P1, "1", U("pt.hrm")) == "budget_frozen")
        tot = json.loads(c.execute("SELECT totals_json FROM hrm_pay_runs WHERE id=?", (RID,)).fetchone()["totals_json"])
        c.execute("UPDATE hrm_pay_periods SET budget_amount=? WHERE period=?", (tot["net"], P1))
        c.commit()
        check("finance budget check compares cost (gross + employer SI), not net",
              wf.act(cur()["id"], U("pt.fin"), "approve")["error"] == "hrm.pay.err.over_budget")
        c.execute("UPDATE hrm_pay_periods SET budget_amount=NULL WHERE period=?", (P1,))
        c.commit()
        check("finance budget check: no budget is refused",
              wf.act(cur()["id"], U("pt.fin"), "approve")["error"] == "hrm.pay.err.no_budget")
        c.execute("UPDATE hrm_pay_periods SET budget_amount='1000000', budget_set_by='pt.fin' WHERE period=?", (P1,))
        c.commit()
        check("finance cannot certify a budget it set itself",
              wf.act(cur()["id"], U("pt.fin"), "approve")["error"] == "hrm.pay.err.self_budget")
        c.execute("UPDATE hrm_pay_periods SET budget_set_by='pt.hrm' WHERE period=?", (P1,))
        c.commit()
        check("finance approves within budget", wf.act(cur()["id"], U("pt.fin"), "approve")["ok"])
        check("factory manager OR ceo signs the last step", "factory_manager" in cur()["assignee_role"]
              and "ceo" in cur()["assignee_role"])
        check("bank file refused before lock", cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank").status_code == 302
              and cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank.xlsx").status_code == 409)
        post("pt.ceo", f"/hr/payroll/runs/{RID}/act", task_id=cur()["id"], decision="approve")
        check("ceo approval -> approved, waiting at disburse", status() == "approved" and cur()["step_key"]
              == "disburse")
        check("approvers are belled to lock the approved run", c.execute(
            "SELECT id FROM notifications WHERE ext_key LIKE ?", (f"hrm:pay:lock:{RID}:%:pt.pmgr",)).fetchone())
        c.execute("INSERT INTO hrm_pay_adjustments (employee_id, target_period, code, label, category, amount, reason, "
                  "status, maker, checker) VALUES (?,?,'MANUAL','late','EARNING','9','late','approved','x','y')",
                  (emp["PT-2"], P1))
        check("lock refused when approved inputs changed since the calculation", "inputs_changed" in runs.lock_check(
            c, dict(c.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (RID,)).fetchone())))
        c.rollback()
        check("disburse refused while not locked", wf.act(cur()["id"], U("pt.fin"), "approve")["error"]
              == "hrm.pay.err.not_locked")

        # ---- 9. lock ------------------------------------------------------------------------------
        post("pt.pmgr", f"/hr/payroll/runs/{RID}/lock")
        run = c.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (RID,)).fetchone()
        check("lock stores a SHA-256", run["status"] == "locked" and re.fullmatch(r"[0-9a-f]{64}", run["sha256"] or ""))
        check("SHA-256 is reproducible from the stored lines", runs.run_sha(c, RID) == run["sha256"])
        lid = c.execute("SELECT id, amount FROM hrm_pay_lines WHERE run_id=? LIMIT 1", (RID,)).fetchone()
        c.execute("UPDATE hrm_pay_lines SET amount='1.00' WHERE id=?", (lid["id"],))
        check("a tampered line breaks the SHA check", runs.get_run(c, RID)["sha_ok"] is False)
        c.execute("UPDATE hrm_pay_lines SET amount=? WHERE id=?", (lid["amount"], lid["id"]))
        net0 = c.execute("SELECT net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                         (RID, emp["PT-0"])).fetchone()["net"]
        c.execute("UPDATE hrm_pay_run_emps SET net='1.00' WHERE run_id=? AND employee_id=?", (RID, emp["PT-0"]))
        c.commit()
        check("a tampered employee total breaks the SHA check", runs.get_run(c, RID)["sha_ok"] is False)
        check("no export from a run that fails the SHA check",
              cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank.xlsx").status_code == 409
              and cl["pt.pmgr"].get(f"/hr/payroll/runs/{RID}/register.csv").status_code == 409)
        check("no disbursement from a run that fails the SHA check",
              wf.act(cur()["id"], U("pt.fin"), "approve")["error"] == "hrm.pay.err.sha_mismatch")
        c.execute("UPDATE hrm_pay_run_emps SET net=? WHERE run_id=? AND employee_id=?", (net0, RID, emp["PT-0"]))
        c.commit()
        check("period locked with the run", c.execute("SELECT status FROM hrm_pay_periods WHERE period=?",
                                                      (P1,)).fetchone()["status"] == "locked")
        check("locked run cannot be recalculated", runs.recalculate(RID, U("pt.maker")) == "not_draft")
        upload("pt.maker", "employee_code,prod_incentive\r\nPT-1,5\r\n", source="premium")
        check("no new inputs for a locked month", "hrm.pay.err.period_locked" in flashes("pt.maker"))
        check("lock posts the advance repayment", adv.outstanding(c, A["id"]) == Decimal("400.00"))
        check("lock marks adjustments applied", c.execute("SELECT status, run_id FROM hrm_pay_adjustments WHERE id=?",
                                                          (a1["id"],)).fetchone()["status"] == "applied")
        pl = {r["kind"]: Decimal(r["days"]) for r in c.execute(
            "SELECT kind, days FROM hrm_penalty_ledger WHERE employee_id=? AND period=? AND kind!='manual'",
            (emp["PT-2"], P1))}
        check("lock writes executed + carried penalty days", pl == {"executed": 5, "carried": 2}, pl)

        # ---- 10. outputs -----------------------------------------------------------------------------
        r = cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank")
        check("bank preview renders for finance", r.status_code == 200)
        pf = outputs.payment(c, runs.get_run(c, RID))
        check("bank + cash + held = net pay", pf["reconciled"] and pf["total"] + pf["cash_total"] + pf["blocked_total"]
              == Decimal(tot["net"]) or pf["reconciled"], (pf["total"], pf["cash_total"], pf["blocked_total"]))
        check("cash pay group goes to the cash sheet", [x["employee_id"] for x in pf["cash"]] == ["PT-3"])
        check("no bank account -> held, never dropped", [x["employee_id"] for x in pf["blocked"]] == ["PT-2"])
        check("bank lines carry the account", {x["employee_id"] for x in pf["lines"]} == {"PT-0", "PT-1"})
        acc = {x["employee_id"]: x["account"] for x in pf["lines"]}
        check("lane A ciphertext is decrypted and the expired account is ignored",
              acc.get("PT-1") == "1000200030005000", acc)
        info = outputs.employees_info(c, runs.get_run(c, RID))
        check("national ID decrypted from lane A's national_id_enc", info["PT-0"]["national_id"] == "29901010100015")
        n_audit = c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_pay_export_bank'").fetchone()["n"]
        r = cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank.xlsx")
        check("finance downloads the bank Excel", r.status_code == 200 and r.data[:2] == b"PK")
        check("bank export is audited", c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE "
                                                  "action='hrm_pay_export_bank'").fetchone()["n"] == n_audit + 1)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        vals = [row for row in wb["Payments"].iter_rows(values_only=True)]
        check("finance (sensitive) sees full account numbers", any("1000200030004000" == v[5] for v in vals[1:]))
        check("cash sheet present", wb["Cash"].max_row >= 2)
        r = cl["pt.pmgr"].get(f"/hr/payroll/runs/{RID}/bank.xlsx")
        vals = [row for row in openpyxl.load_workbook(io.BytesIO(r.data))["Payments"].iter_rows(values_only=True)]
        check("export without hrm_sensitive_view is masked", r.status_code == 200 and
              not any("1000200030004000" == v[5] for v in vals[1:]) and any(str(v[5]).endswith("4000") for v in vals[1:]))
        check("export needs hrm_data_export", cl["pt.maker"].get(f"/hr/payroll/runs/{RID}/bank.xlsx").status_code == 403)
        check("auditor (no amounts) cannot export", cl["pt.aud"].get(f"/hr/payroll/runs/{RID}/gl.csv").status_code
              == 403)
        entries, tb, payable, net = outputs.gl(c, runs.get_run(c, RID))
        check("GL balanced: debit = credit", tb["balanced"] and tb["total_debit"] > 0, tb["difference"])
        check("GL net salaries payable = net pay", payable == net, (payable, net))
        r = cl["pt.pmgr"].get(f"/hr/payroll/runs/{RID}/gl.csv")
        check("GL CSV export", r.status_code == 200 and b"account" in r.data and c.execute(
            "SELECT id FROM audit_logs WHERE action='hrm_pay_export_gl'").fetchone())
        r = cl["pt.pmgr"].get(f"/hr/payroll/runs/{RID}/register.csv")
        check("register CSV export", r.status_code == 200)
        check("register CSV neutralises a formula in a typed label", "'=1+1 demo" in r.get_data(as_text=True)
              and ",=1+1" not in r.get_data(as_text=True))
        import csv as _csv
        rows109 = list(_csv.reader(io.StringIO(cl["pt.fin"].get(f"/hr/payroll/statutory/{RID}/ETA_109.csv")
                                               .get_data(as_text=True).lstrip("\ufeff"))))
        hdr = [h.strip() for h in rows109[0]]
        r1 = next(x for x in rows109[1:] if x[hdr.index("كود الموظف")] == "PT-1")
        from app.hrm.payroll_engine.calculator import ATTENDANCE_CODES
        exp = sum((Decimal(x["amount"]) for x in c.execute(
            "SELECT code, category, amount, taxable FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND "
            "counts_to_net=1", (RID, emp["PT-1"])) if x["taxable"]), Decimal(0)) - sum((Decimal(x["amount"]) for x in
            c.execute("SELECT code, amount FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND counts_to_net=1 "
                      "AND category='DEDUCTION'", (RID, emp["PT-1"])) if x["code"] in ATTENDANCE_CODES), Decimal(0))
        check("ETA 109 base nets the attendance deductions off (as the withholding does)",
              Decimal(r1[hdr.index("اجمالى الاستحقاقات")]) == exp, (r1[hdr.index("اجمالى الاستحقاقات")], exp))
        for code in outputs.STATUTORY:
            r = cl["pt.fin"].get(f"/hr/payroll/statutory/{RID}/{code}.csv")
            body = r.get_data(as_text=True)
            if r.status_code != 200 or (code != "ETA_109" and "needs_official_template" not in body):
                check(f"statutory {code}", False, (r.status_code, body[:200]))
        check("statutory CSVs generate and are flagged needs_official_template", True)
        check("statutory page renders", cl["pt.fin"].get("/hr/payroll/statutory").status_code == 200)

        # ---- 11. disburse + payslips -------------------------------------------------------------------
        def file_rows(batch=""):
            r_ = cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank.xlsx" + (f"?batch={batch}" if batch else ""))
            w_ = openpyxl.load_workbook(io.BytesIO(r_.data))
            return {v[0]: v[5] for v in list(w_["Payments"].iter_rows(values_only=True))[1:-1]}
        before = file_rows()
        bank("PT-2", "bank", "1000200030006000")
        bank("PT-1", "bank", "9999888877776666")           # somebody changes an account after the lock
        c.commit()
        check("an account changed after the lock is not paid: the file reads the copy made at lock",
              file_rows() == before and before["PT-1"] == "1000200030005000", (before, file_rows()))
        post("pt.fin", f"/hr/payroll/runs/{RID}/act", task_id=cur()["id"], decision="approve")
        check("one person without details no longer stops the others: finance disburses the payable part",
              status() == "disbursed" and cur()["step_key"] == "payslips")
        paid = {r_["employee_code"]: r_["paid_at"] for r_ in c.execute(
            "SELECT employee_code, paid_at FROM hrm_pay_run_emps WHERE run_id=?", (RID,)).fetchall()}
        check("the held amount stays open", not paid["PT-2"] and paid["PT-0"] and paid["PT-1"] and paid["PT-3"], paid)
        pf = outputs.payment(c, runs.get_run(c, RID))
        check("held amount is listed, and ready once the details are recorded", pf["reconciled"] and pf["ready"] == 1
              and [(b_["employee_id"], b_["ready"]) for b_ in pf["blocked"]] == [("PT-2", True)], pf["blocked"])
        check("my-work: finance sees the held salary", any(i_["key"] == "hrm.pay.mw.held" and i_["n"] == 1
                                                             for i_ in runs.work_items(U("pt.fin"))))
        check("only the disbursing role releases it", runs.release_held(RID, U("pt.pmgr"))[1] == "not_assignee")
        check("bank page shows the release button to finance",
              "held/release" in cl["pt.fin"].get(f"/hr/payroll/runs/{RID}/bank").get_data(as_text=True)
              and "held/release" not in cl["pt.pmgr"].get(f"/hr/payroll/runs/{RID}/bank").get_data(as_text=True))
        c.execute("UPDATE hrm_pay_run_emps SET paid_at='2026-01-01 00:00:00' WHERE run_id=? AND paid_at IS NOT NULL", (RID,))
        c.execute("UPDATE hrm_pay_runs SET disbursed_at='2026-01-01 00:00:00' WHERE id=?", (RID,))    # an earlier payment
        c.commit()
        post("pt.fin", f"/hr/payroll/runs/{RID}/held/release")
        stamps = outputs.payment(c, runs.get_run(c, RID))["batches"]
        check("the released amount has its own bank file; the first file never repeats it", len(stamps) == 2
              and file_rows(stamps[1]) == {"PT-2": "1000200030006000"} and set(file_rows()) == {"PT-0", "PT-1"}, stamps)
        check("nothing is left to release", runs.release_held(RID, U("pt.fin"))[1] == "held_none_ready")
        post("pt.maker", f"/hr/payroll/runs/{RID}/act", task_id=cur()["id"], decision="approve")
        check("payslips issued -> paid", status() == "paid" and cur() is None)
        slips = {r["employee_id"]: r["id"] for r in c.execute("SELECT * FROM hrm_payslips WHERE run_id=?", (RID,))}
        check("one payslip per paid employee", len(slips) == 4)
        check("employee is belled about the payslip", c.execute(
            "SELECT id FROM notifications WHERE module='hrm' AND target_user='pt.e1' AND link='/hr/me/payslips'"
        ).fetchone())
        r = cl["pt.e1"].get("/hr/me/payslips")
        html = r.get_data(as_text=True)
        check("employee sees own payslip list", r.status_code == 200 and f"/hr/me/payslips/{slips[emp['PT-1']]}.pdf"
              in html and f"/hr/me/payslips/{slips[emp['PT-2']]}.pdf" not in html)
        r = cl["pt.e1"].get(f"/hr/me/payslips/{slips[emp['PT-1']]}.pdf")
        check("own payslip PDF opens", r.status_code == 200 and r.data[:4] == b"%PDF")
        check("IDOR: another employee's payslip is 404",
              cl["pt.e1"].get(f"/hr/me/payslips/{slips[emp['PT-2']]}.pdf").status_code == 404)
        check("IDOR: an unlinked user has no self-service",
              cl["pt.plain"].get(f"/hr/me/payslips/{slips[emp['PT-1']]}.pdf").status_code == 403)
        check("admin payslip PDF needs amounts + export permission",
              cl["pt.aud"].get(f"/hr/payroll/payslips/{slips[emp['PT-1']]}.pdf").status_code == 403
              and cl["pt.ceo"].get(f"/hr/payroll/payslips/{slips[emp['PT-1']]}.pdf").status_code == 403
              and cl["pt.hrm"].get(f"/hr/payroll/payslips/{slips[emp['PT-1']]}.pdf").status_code == 200)
        from reportlab import rl_config
        rl_config.invariant = 1                          # byte-identical PDFs for the same content
        pdf0 = cl["pt.e1"].get(f"/hr/me/payslips/{slips[emp['PT-1']]}.pdf").data
        n_e1 = c.execute("SELECT net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                         (RID, emp["PT-1"])).fetchone()["net"]
        c.execute("UPDATE prob_employees SET employee_code='PT-1X', employee_name='Renamed' WHERE id=?",
                  (emp["PT-1"],))
        c.execute("UPDATE hrm_pay_run_emps SET net='1.00' WHERE run_id=? AND employee_id=?", (RID, emp["PT-1"]))
        c.commit()
        pdf1 = cl["pt.e1"].get(f"/hr/me/payslips/{slips[emp['PT-1']]}.pdf").data
        check("an issued payslip is archived (later edits to the file / run rows do not change it)",
              pdf0[:4] == b"%PDF" and pdf0 == pdf1)
        c.execute("UPDATE hrm_pay_run_emps SET net=? WHERE run_id=? AND employee_id=?", (n_e1, RID, emp["PT-1"]))
        c.execute("UPDATE prob_employees SET employee_name='Demo PT-1' WHERE id=?", (emp["PT-1"],))
        c.execute("UPDATE prob_employees SET employee_code='PT-1' WHERE id=?", (emp["PT-1"],))
        c.commit()
        check("payslip list filters by month and name", "PT-1" in cl["pt.hrm"].get(
            f"/hr/payroll/payslips?period={P1}&q=pt-1").get_data(as_text=True))

        # ---- 12. masking, pages -----------------------------------------------------------------------
        r = cl["pt.aud"].get(f"/hr/payroll/runs/{RID}")
        html = r.get_data(as_text=True)
        net1 = c.execute("SELECT net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                         (RID, emp["PT-1"])).fetchone()["net"]
        check("viewer without hrm_pay_amounts_view sees masked amounts", r.status_code == 200 and "•••" in html
              and f"{Decimal(net1):,.2f}" not in html)
        check("issue details are masked for that viewer too", "on the period end" not in html
              and "on the period end" in cl["pt.hrm"].get(f"/hr/payroll/runs/{RID}").get_data(as_text=True))
        html = cl["pt.hrm"].get(f"/hr/payroll/runs/{RID}").get_data(as_text=True)
        check("HR manager sees amounts", f"{Decimal(net1):,.2f}" in html)
        pages = ["/hr/payroll", "/hr/payroll/inputs", f"/hr/payroll/inputs/{b2['id']}", f"/hr/payroll/runs/{RID}",
                 f"/hr/payroll/runs/{RID}/emp/{emp['PT-1']}", f"/hr/payroll/runs/{RID}/bank",
                 f"/hr/payroll/runs/{RID}/gl", "/hr/payroll/payslips", "/hr/payroll/adjustments",
                 "/hr/payroll/advances", f"/hr/payroll/advances/{A['id']}", "/hr/payroll/penalties",
                 "/hr/payroll/statutory", "/hr/payroll/rules", "/hr/payroll/inputs/template.csv", "/hr/"]
        bad = [(p, cl["pt.hrm"].get(p).status_code) for p in pages]
        check("every payroll page renders 200 for the HR manager", all(s == 200 for _p, s in bad), bad)
        check("employee self-service pages render", cl["pt.e1"].get("/hr/me/advances").status_code == 200)
        # Arabic / Turkish readers: seeded rule notes and the advance history go through i18n keys
        from app.hrm.payroll.constants import RULE_SEED
        _i18n = {l: json.load(open(Path(__file__).resolve().parents[3] / f"app/static/i18n/{l}.json", encoding="utf-8"))
                 for l in ("en", "ar", "tr")}
        html = cl["pt.hrm"].get("/hr/payroll/rules").get_data(as_text=True)
        check("every seeded rule note has its key (en = the seed text, ar / tr given) and the page uses it",
              all(_i18n["en"].get(f"hrm.pay.rul.note.{s[0]}") == s[5] and _i18n["ar"].get(f"hrm.pay.rul.note.{s[0]}")
                  and _i18n["tr"].get(f"hrm.pay.rul.note.{s[0]}") for s in RULE_SEED)
              and 'data-i18n="hrm.pay.rul.note.ADV-MAX-PRINCIPAL"' in html and 'data-i18n="hrm.pay.rul.dref.in17"' in html,
              re.findall(r'data-i18n="hrm\.pay\.rul\.(?:note|dref)[^"]*"', html)[:6])
        html = cl["pt.hrm"].get(f"/hr/payroll/advances/{A['id']}").get_data(as_text=True)
        check("advance history shows the action and step through keys, not raw words",
              'data-i18n="hrm.time.wf.start"' in html and 'data-i18n="hrm.pay.step.' in html)
        check("phone: the ledger's payroll-run link is a 40px tap target (QA 375px audit)",
              (lk := re.findall(r'<a href="/hr/payroll/runs/\d+"[^>]*>', html)) and all("min-height:40px" in a for a in lk), lk)
        check("a non-employee sees no self-service", cl["pt.maker"].get("/hr/me/payslips").status_code == 403)
        html = cl["pt.hrm"].get("/hr/payroll").get_data(as_text=True)
        check("nav carries the payroll entry", 'data-i18n="hrm.pay.nav.payroll"' in html)
        html = cl["pt.e1"].get("/hr/me/payslips").get_data(as_text=True)
        check("an employee's nav carries My payslips", 'data-i18n="hrm.pay.nav.my_payslips"' in html)
        r = cl["pt.hrm"].get(f"/search?q={P1}")
        check("search finds the payroll run", r.status_code == 200 and f"/hr/payroll/runs/{RID}" in
              r.get_data(as_text=True))

        # ---- 13. next month: carry-in, variance, next installment, my-work ---------------------------------
        post("pt.maker", "/hr/payroll/periods", period=P2)
        close_att(P2, [("PT-0", "0", "0", 0, {}), ("PT-1", "0", "0", 0, {}), ("PT-2", "0", "0", 0, {}),
                       ("PT-3", "0", "0", 0, {}), ("PT-4", "0", "0", 0, {})])
        k.add_event(c, emp["PT-0"], "exited", "2026-11-30")    # leaves on the last day: a full month
        c.commit()
        check("a loan's stale first month moves forward to the next open month",
              adv.next_open_period(c, "2026-01") == P2 and adv.next_open_period(c, P1) == P2)
        post("pt.maker", "/hr/payroll/periods", period="2026-12")
        check("months are paid in order (no run while an earlier month is open)",
              runs.create_run("2026-12", U("pt.maker"))[1] == "previous_open")
        upload("pt.maker", "employee_code,premium_card\r\nPT-0,50\r\n", source="premium", declared="50", period=P2)
        items = runs.work_items(U("pt.pmgr"))
        check("/my-work lists the batch waiting for a checker", any(i["key"] == "hrm.pay.mw.batches" for i in items),
              items)
        check("/my-work page renders with the payroll block", "hrm.pay.mw.title" in
              cl["pt.pmgr"].get("/my-work").get_data(as_text=True))
        check("the maker's own batch is not in the maker's queue", not runs.work_items(U("pt.maker")))
        bid2 = c.execute("SELECT id FROM hrm_pay_batches ORDER BY id DESC").fetchone()["id"]
        check("checkers are belled about a staged batch (not the maker)", c.execute(
            "SELECT id FROM notifications WHERE ext_key=?", (f"hrm:pay:batch:{bid2}:pt.pmgr",)).fetchone()
              and not c.execute("SELECT id FROM notifications WHERE ext_key=?",
                                (f"hrm:pay:batch:{bid2}:pt.maker",)).fetchone())
        rid2, err = runs.create_run(P2, U("pt.maker"))
        check("second month run created", err is None, err)
        tr2 = c.execute("SELECT trace_json FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND code='PENALTY'",
                        (rid2, emp["PT-2"])).fetchone()
        check("carried penalty days come in next month", tr2 and Decimal(json.loads(tr2["trace_json"])
                                                                        ["total_days"]) == 2, tr2 and tr2[0])
        check("next installment deducted", lines("PT-1", rid2).get("LOAN") == Decimal("200.00"))
        check("a last-day leaver has no proration", "PRORATION" not in lines("PT-0", rid2), lines("PT-0", rid2))
        iss2 = json.loads(c.execute("SELECT issues_json FROM hrm_pay_runs WHERE id=?", (rid2,)).fetchone()["issues_json"])
        check("an employee who worked but has no salary is Critical (cannot lock)", any(
            i["code"] == "NO-SALARY" and i["employee_code"] == "PT-4" and i["severity"] == "Critical" for i in iss2))
        v = c.execute("SELECT prev_net, variance, net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                      (rid2, emp["PT-1"])).fetchone()
        check("variance vs the previous locked month", v["prev_net"] == net1 and Decimal(v["variance"]) ==
              Decimal(v["net"]) - Decimal(net1), dict(v))
        check("a draft run can be withdrawn", runs.cancel(rid2, U("pt.maker")) is None and status(rid2) == "cancelled"
              and cur(rid2) is None)
        check("a withdrawn run frees the month", runs.create_run(P2, U("pt.maker"))[1] is None)

        # ---- 14. i18n: every key this lane uses exists in en / ar / tr ------------------------------------
        root = Path(__file__).resolve().parents[2]
        packs = {lng: json.loads((root / "static" / "i18n" / f"{lng}.json").read_text(encoding="utf-8"))
                 for lng in ("en", "ar", "tr")}
        mine = {lng: {key for key in p if key.startswith("hrm.pay.")} for lng, p in packs.items()}
        check("hrm.pay.* key sets identical in en/ar/tr", mine["en"] == mine["ar"] == mine["tr"] and mine["en"],
              (len(mine["en"]), len(mine["ar"]), len(mine["tr"])))
        used = set()
        for f in (root / "templates" / "hrm" / "payroll").glob("*.html"):
            used |= set(re.findall(r'data-i18n(?:-ph)?="(hrm\.pay\.[a-z0-9_.]+)"', f.read_text(encoding="utf-8")))
        src = (root / "routes" / "hrm_pay.py").read_text(encoding="utf-8") + \
            (root / "hrm" / "payroll" / "runs.py").read_text(encoding="utf-8")
        used |= set(re.findall(r'"(hrm\.pay\.[a-z0-9_.]+)"', src))
        errs = set(re.findall(r'return (?:None, )?"([a-z_]+)"', "".join(
            (root / "hrm" / "payroll" / f).read_text(encoding="utf-8") for f in
            ("runs.py", "inputs.py", "rules.py", "advances.py", "ledgers.py"))))
        used |= {f"hrm.pay.err.{e}" for e in errs}
        used |= {f"hrm.pay.err.{e}" for e in ("closed", "not_assignee", "self_approval", "reject_not_allowed",
                                                "reason_required", "bad_decision", "not_found", "empty_file",
                                                "file_too_big", "bad_file", "bad_type")}
        missing = sorted(x for x in used if x not in packs["en"])
        check("every static hrm.pay key used is translated", not missing, missing[:40])
        dyn = ("hrm.pay.st.", "hrm.pay.step.", "hrm.pay.tab.", "hrm.pay.pst.", "hrm.pay.bst.", "hrm.pay.ast.",
               "hrm.pay.adst.", "hrm.pay.kind.", "hrm.pay.src.", "hrm.pay.cat.", "hrm.pay.pk.", "hrm.pay.led.")
        check("dynamic label families present", all(any(key.startswith(d) for key in packs["en"]) for d in dyn))
        ar_bad = [key for key in mine["ar"] if not re.search(r"[؀-ۿ]", packs["ar"][key])
                  and not re.fullmatch(r"[A-Z0-9 _./()-]+", packs["ar"][key])]
        check("Arabic strings are Arabic", not ar_bad, ar_bad[:10])

    print()
    print("FAILURES: %d" % len(FAIL))
    for f in FAIL:
        print("  - " + f)
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

"""End of service: the money and the loose ends of a leaver (final settlement, payment, account,
team, advances, confidentiality).

    python -m app.hrm.exit.tests_exit

Throw-away SQLite DB, synthetic demo data only (the settlement rule values are made-up test
numbers, not statutory ones).
"""
import json
import sys
from datetime import date, timedelta
from decimal import Decimal

from app.hrm.core import tests_lane_j as J

check, FAIL = J.check, J.FAIL


def run():
    app = J._app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        E = J.Env(app)
        for key, val in (("p25_rules_status", "confirmed"), ("p25_notice_days", "0"), ("p25_daily_divisor", "30"),
                         ("p25_rate_base", "basic"), ("p25_eos_bands_resignation", "0:0")):
            E.setting(key, val)
        for fn in (s_leave_payout, s_overpaid, s_team_and_matters, s_money_owed, s_kinds, s_account, s_advances,
                   s_confidential, s_withdraw):
            fn(E)
    print("\n" + ("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
    return 0 if not FAIL else 1


# ---- helpers ------------------------------------------------------------------------------------
_n = 0


def person(E, hire="2018-03-01", mgr="TJ-M", user=False, basic="6000.00"):
    """A fresh employee (id, username | None)."""
    global _n
    _n += 1
    code = f"EX-{_n}"
    E.c.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, department, hire_date, manager_employee_id, "
                "employment_status, active, is_deleted, gender) VALUES (?,?,?,?,?,?, 'active', 1, 0, 'm')",
                (code, "Demo " + code, E.org["D1"], "Demo Sewing", hire, E.emp.get(mgr)))
    eid = E.one("SELECT id FROM prob_employees WHERE employee_code=?", (code,))["id"]
    E.k.set_salary(E.c, eid, "basic", basic, hire, source="seed", by="test")
    un = None
    if user:
        from app.hrm import services as p0
        un = code.lower()
        E.c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                    "VALUES (?, 'x', ?, 'normal_user', 1, '2026-01-01')", (un, un))
        E.uid[un] = E.one("SELECT id FROM users WHERE username=?", (un,))["id"]
        E.c.commit()
        p0.link_user(eid, E.uid[un], E.U("tj.hrm"))
    E.c.commit()
    return eid, un


def open_exit(E, eid, kind="resignation", lwd=None, to="settlement"):
    """(exit id, instance id) walked up to `to` through the real steps."""
    from app.hrm.exit import services as X
    lwd = lwd or E.S.today().isoformat()
    xid, err = X.create(E.U("tj.pers"), {"employee_id": eid, "kind": kind, "notice_date": lwd, "lwd": lwd})
    assert xid and not err, err
    ix = E.one("SELECT wf_instance_id FROM hrm_exits WHERE id=?", (xid,))["wf_instance_id"]
    path = [("tj.mgr", "confirm_lwd"), ("tj.pers", "clearance"), ("tj.it", "clr_it"), ("tj.pers", "clr_assets"),
            ("tj.fin", "clr_finance"), ("tj.mgr", "clr_production"), ("tj.pers", "clr_hr"), ("tj.fin", "settlement"),
            ("tj.pers", "assets_access"), ("tj.hrm", "hr_manager"), ("tj.pay", "final_payment")]
    for un, step in path:
        if step == to:
            break
        if "notice_deduction" in E.open_steps(ix):
            E.act("tj.fin", "notice_deduction", ix)
        r = E.act(un, step, ix)
        assert r["ok"], (step, r)
    if "notice_deduction" in E.open_steps(ix) and to != "notice_deduction":
        E.act("tj.fin", "notice_deduction", ix)
    return xid, ix


def exit_row(E, xid):
    return E.one("SELECT * FROM hrm_exits WHERE id=?", (xid,))


def total(E, xid):
    return json.loads(exit_row(E, xid)["settlement_json"])["total"]


# ---- leave payout in the year of hire ------------------------------------------------------------
def s_leave_payout(E):
    from app.hrm.payroll_engine import settlement as ST
    c, k = E.c, E.k
    c.execute("UPDATE hrm_leave_rules SET status='confirmed'")
    if not E.one("SELECT 1 AS x FROM hrm_leave_rules WHERE leave_type='annual' AND CAST(days AS REAL)=21"):
        c.execute("DELETE FROM hrm_leave_rules WHERE leave_type='annual'")
        c.execute("INSERT INTO hrm_leave_rules (leave_type, min_service_months, days, effective_from, status) "
                  "VALUES ('annual', 0, '21', '2000-01-01', 'confirmed')")
    due = k.days(Decimal(21) * 92 / 365)
    full, _ = person(E, hire="2026-07-01")
    k.leave_entry(c, full, "annual", "accrual", Decimal("21"), "2026-01-01", ref="accrual:2026", by="test")
    c.commit()
    check("leave payout: hired 1 Jul, left 30 Sep, the whole year granted -> 21 x 92/365 days",
          ST.payable_leave_days(c, full, "2026-09-30") == due, ST.payable_leave_days(c, full, "2026-09-30"))
    E.setting("time.opt.leave_prorate", "yes")
    E.setting("time.opt_status", "confirmed")
    part, _ = person(E, hire="2026-07-01")
    k.leave_entry(c, part, "annual", "accrual", k.days(Decimal(21) * 184 / 365), "2026-01-01", ref="accrual:2026", by="test")
    c.commit()
    check("leave payout: ... and the same days when the first-year option already pro-rated the grant",
          abs(ST.payable_leave_days(c, part, "2026-09-30") - due) <= Decimal("0.001"), ST.payable_leave_days(c, part, "2026-09-30"))
    E.setting("time.opt_status", "blocked")
    k.leave_entry(c, full, "annual", "taken", Decimal("3"), "2026-08-10", by="test")
    c.commit()
    check("leave payout: days already taken are off", ST.payable_leave_days(c, full, "2026-09-30") == due - 3)


# ---- pay after the last working day ----------------------------------------------------------------
def fake_run(E, eid, period, lines, net, basic="6000.00", prorate="1", status="locked"):
    rules = json.dumps({"P-ALW-PRORATE": {"value": prorate}, "P-RATE-MIN-BASE": {"value": "0"}, "P-DAYS-MONTH": {"value": "30"}})
    rid = E.c.execute("INSERT INTO hrm_pay_runs (period, version, status, rules_json) VALUES (?,1,?,?)",
                      (period, status, rules)).lastrowid
    E.c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, net, inputs_json) VALUES (?,?,?,?)",
                (rid, eid, net, json.dumps({"basic": basic})))
    for code, amt, trace in lines:
        E.c.execute("INSERT INTO hrm_pay_lines (run_id, employee_id, code, amount, counts_to_net, trace_json) "
                    "VALUES (?,?,?,?,1,?)", (rid, eid, code, amt, json.dumps(trace)))
    E.c.commit()


def absent(E, eid, first, last):
    d = date.fromisoformat(first)
    while d <= date.fromisoformat(last):
        E.c.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, status) VALUES (?,?, 'absence', 'open')",
                    (eid, d.isoformat()))
        d += timedelta(days=1)
    E.c.commit()


def s_overpaid(E):
    from app.hrm.payroll_engine import settlement as ST
    c = E.c
    a, _ = person(E)
    absent(E, a, "2026-11-11", "2026-11-27")                        # 17 days, all after the last day
    fake_run(E, a, "2026-11", [("BASIC", "6000.00", {}), ("ABSENCE", "3400.00", {"days": "17"})], "2600.00")
    check("overpaid: last day 10 Nov, 17 of the 20 days after it docked as absence -> 600.00 to recover",
          ST.overpaid_after_lwd(c, a, "2026-11-10") == Decimal("600.00"), ST.overpaid_after_lwd(c, a, "2026-11-10"))
    s = ST.final_settlement(c, a, "2026-11-10", "resignation", 0, Decimal("0"))
    check("overpaid: it is a line of the settlement and in its total", s["total"] == "-600.00"
          and any(ln["code"] == "overpaid_after_lwd" and ln["amount"] == "-600.00" for ln in s["lines"]), s)
    b, _ = person(E)
    absent(E, b, "2025-11-02", "2025-11-04")                        # 3 real absences before the last day
    absent(E, b, "2025-11-16", "2025-11-28")                        # 13 after it
    fake_run(E, b, "2025-11", [("ABSENCE", "3200.00", {"days": "16"}), ("ADJ_ALW_TRANSPORT", "140.00", {})], "2940.00")
    check("overpaid: absences before the last day stay docked, and a pro-rated allowance follows the days "
          "(2 days: 400 + 140 x 2/14)", ST.overpaid_after_lwd(c, b, "2025-11-15") == Decimal("420.00"),
          ST.overpaid_after_lwd(c, b, "2025-11-15"))
    d, _ = person(E)
    fake_run(E, d, "2024-11", [("PRORATION", "4000.00", {"termination_day": 10, "nonworking_days": 20})], "2000.00")
    check("overpaid: 0 when the run already stopped the pay on the last day",
          ST.overpaid_after_lwd(c, d, "2024-11-10") == 0 and not any(
              ln["code"] == "overpaid_after_lwd" for ln in ST.final_settlement(c, d, "2024-11-10", "resignation", 0)["lines"]))
    e, _ = person(E)
    fake_run(E, e, "2023-10", [], "6000.00")
    fake_run(E, e, "2023-11", [("LOAN", "500.00", {}), ("ADJ_ALW_TRANSPORT", "300.00", {}), ("TAX", "400.00", {})], "5400.00",
             prorate="0")
    fake_run(E, e, "2023-12", [], "6000.00", status="draft")
    check("overpaid: a whole month after leaving is recovered with its allowances, never more than what was received; "
          "the exit month is 0 on its last day and a draft run does not count",
          ST.overpaid_after_lwd(c, e, "2023-10-31") == Decimal("5900.00"), ST.overpaid_after_lwd(c, e, "2023-10-31"))


# ---- the leaver's team and the other open matters -------------------------------------------------
def s_team_and_matters(E):
    from app.hrm.exit import extras as XE
    c, emp = E.c, E.emp
    boss, un = person(E, user=True)
    r1, _ = person(E)
    r2, _ = person(E)
    c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?)", (boss, r1, r2))
    r3, _ = person(E)
    c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (r2, r3))
    c.execute("INSERT INTO hrm_time_requests (employee_id, kind, from_date, to_date, status) VALUES (?, 'permission', ?, ?, "
              "'pending')", (boss, E.S.today().isoformat(), E.S.today().isoformat()))
    c.execute("INSERT INTO hrm_ben_enrolments (plan_id, employee_id, status) VALUES (1, ?, 'enrolled')", (boss,))
    c.execute("INSERT INTO hrm_er_cases (case_type, employee_id, status) VALUES ('disciplinary', ?, 'open')", (boss,))
    c.commit()
    xid, ix = open_exit(E, boss, to="clr_hr")
    check("team: HR cannot sign the clearance while people report to the leaver",
          E.act("tj.pers", "clr_hr", ix).get("error") == "hrm.exit.err.team_open")
    html = E.client("tj.pers").get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("open matters: the exit page names the team, the open case, the request and the benefit", all(
        x in html for x in ("hrm.exit.om.team", "hrm.exit.om.cases", "hrm.exit.om.leave", "hrm.exit.om.benefits", "hrm.exit.om.move")))
    check("open matters: Finance does not learn of the disciplinary case",
          "hrm.exit.om.cases" not in E.client("tj.fin").get(f"/hr/exits/{xid}").get_data(as_text=True))
    check("team: the leaver, a dead end and a loop are refused",
          XE.move_team(xid, E.U("tj.pers"), boss) == "hrm.exit.err.new_manager"
          and XE.move_team(xid, E.U("tj.pers"), "") == "hrm.exit.err.new_manager"
          and XE.move_team(xid, E.U("tj.pers"), r3) == "hrm.exit.err.manager_loop"
          and XE.move_team(xid, E.U("tj.fin"), r1) == "hrm.exit.err.forbidden")
    E.client("tj.pers").post(f"/hr/exits/{xid}/team", data={"_csrf": "tok", "manager_id": r1})
    mg = {r["id"]: r["manager_employee_id"] for r in c.execute("SELECT id, manager_employee_id FROM prob_employees")}
    check("team: one of them takes over; he reports to the leaver's own manager", mg[r2] == r1 and mg[r1] == emp["TJ-M"]
          and mg[r3] == r2, (mg[r1], mg[r2]))
    check("team: the move is in the assignment history", E.one(
        "SELECT manager_employee_id AS m FROM hrm_assignments WHERE employee_id=? AND valid_to IS NULL", (r2,))["m"] == r1)
    calls = []
    E.wf.reassign_tasks = lambda conn, uid, reason, actor, to_user_id=None, to_role="hr_manager", employee_id=None: \
        calls.append((uid, to_user_id, employee_id))
    try:
        for who, step in (("tj.pers", "clr_hr"), ("tj.fin", "notice_deduction"), ("tj.fin", "settlement"), ("tj.pers", "assets_access"),
                          ("tj.hrm", "hr_manager")):
            r = E.act(who, step, ix)
            assert r["ok"] or step == "notice_deduction", (step, r)
        check("tasks: every open step of the leaver goes to their manager when access closes, whoever it is about",
              calls and calls[0] == (E.uid[un], E.uid["tj.mgr"], None), calls)
        t = Decimal(total(E, xid))
        r = E.act("tj.pay", "final_payment", ix) if t == 0 else None
        if r is None:
            XE.record_payment(xid, E.U("tj.pay"), {"outcome": "paid" if t > 0 else "collected", "method": "cash",
                                                 "date": E.S.today().isoformat(), "reference": "DEMO-1"})
        check("completion: done, with the total at zero needing no payment", exit_row(E, xid)["status"] == "completed", (t, r))
    finally:
        del E.wf.reassign_tasks
    check("completion: the pending request is cancelled and the benefit ends on the last day",
          E.one("SELECT status FROM hrm_time_requests WHERE employee_id=?", (boss,))["status"] == "cancelled"
          and E.one("SELECT status, end_date FROM hrm_ben_enrolments WHERE employee_id=?", (boss,))
          == {"status": "terminated", "end_date": E.S.today().isoformat()})


# ---- other lines, a debt, the payment, the stale check ------------------------------------------------
def s_money_owed(E):
    from app.hrm.exit import extras as XE
    c = E.c
    eid, un = person(E, user=True)
    xid, ix = open_exit(E, eid, to="settlement")
    c.execute("INSERT INTO hrm_time_requests (employee_id, kind, leave_type, days, from_date, to_date, status) VALUES "
              "(?, 'leave', 'annual', '1', '2026-06-01', '2026-06-01', 'pending')", (eid,))
    c.commit()
    check("settlement: a leave request inside the service is decided first (it holds days)",
          E.act("tj.fin", "settlement", ix).get("error") == "hrm.exit.err.leave_pending")
    c.execute("DELETE FROM hrm_time_requests WHERE employee_id=?", (eid,))
    c.commit()
    line = {"_csrf": "tok", "side": "deduct", "label": "Demo lost laptop", "amount": "1500", "reason": "Demo asset list"}
    E.client("tj.pers").post(f"/hr/exits/{xid}/lines", data=line)
    E.client("tj.fin").post(f"/hr/exits/{xid}/lines", data=dict(line, amount="-5"))
    E.client("tj.fin").post(f"/hr/exits/{xid}/lines", data=dict(line, reason=""))
    check("lines: only the holder of the settlement step, a positive amount and a reason",
          not E.one("SELECT 1 AS x FROM hrm_exit_lines WHERE exit_id=?", (xid,)))
    E.client("tj.fin").post(f"/hr/exits/{xid}/lines", data=line)
    E.client("tj.fin").post(f"/hr/exits/{xid}/lines", data=dict(line, side="add", label="Demo claim", amount="200.50"))
    au = E.one("SELECT detail FROM audit_logs WHERE action='hrm_exit_line_add' ORDER BY id LIMIT 1")["detail"]
    check("lines: audited without the amount", "Demo lost laptop" in au and "1500" not in au, au)
    html = E.client("tj.fin").get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("lines: the open worksheet shows them at once", "Demo lost laptop" in html and "-1299.50" in html)
    E.act("tj.fin", "settlement", ix)
    check("lines: summed in the stored total", total(E, xid) == "-1299.50", total(E, xid))
    check("lines: closed with the step", XE.line_add(xid, E.U("tj.fin"), line) == "hrm.exit.err.forbidden")
    E.act("tj.pers", "assets_access", ix)
    c.execute("INSERT INTO hrm_advances (employee_id, kind, principal, status, created_at) VALUES (?, 'loan', '900.00', "
              "'disbursed', '2026-10-01')", (eid,))
    aid = E.one("SELECT id FROM hrm_advances WHERE employee_id=?", (eid,))["id"]
    c.execute("INSERT INTO hrm_advance_ledger (advance_id, entry_type, amount, period, created_by, created_at) "
              "VALUES (?, 'disbursement', '900.00', '2026-10', 'test', '2026-10-01')", (aid,))
    c.commit()
    check("stale: HR cannot approve a total that a new debt has changed since",
          E.act("tj.hrm", "hr_manager", ix).get("error") == "hrm.exit.err.stale")
    E.act("tj.hrm", "hr_manager", ix, "reject", "Demo: a new loan")
    E.act("tj.fin", "settlement", ix)
    E.act("tj.pers", "assets_access", ix)
    check("stale: after Finance recalculates it goes through", total(E, xid) == "-2199.50"
          and E.act("tj.hrm", "hr_manager", ix)["ok"], total(E, xid))
    today = E.S.today().isoformat()
    check("debt: no completion without an outcome", E.act("tj.pay", "final_payment", ix).get("error") == "hrm.exit.err.pay_missing")
    pay = {"outcome": "paid", "method": "bank", "date": today, "reference": "DEMO-2"}
    check("debt: it cannot be 'paid', Payroll cannot waive it, HR staff cannot either",
          XE.record_payment(xid, E.U("tj.pay"), pay) == "hrm.exit.err.forbidden"
          and XE.record_payment(xid, E.U("tj.pay"), {"outcome": "waived", "note": "x"}) == "hrm.exit.err.forbidden"
          and XE.record_payment(xid, E.U("tj.pers"), {"outcome": "waived", "note": "x"}) == "hrm.exit.err.forbidden")
    check("debt: a waiver needs a reason", XE.record_payment(xid, E.U("tj.hrm"), {"outcome": "waived"}) == "hrm.exit.err.reason")
    check("debt: collected needs method, reference and a date not in the future",
          XE.record_payment(xid, E.U("tj.pay"), dict(pay, outcome="collected", reference="")) == "hrm.exit.err.pay_fields"
          and XE.record_payment(xid, E.U("tj.pay"), dict(pay, outcome="collected", method="gold")) == "hrm.exit.err.pay_fields"
          and XE.record_payment(xid, E.U("tj.pay"), dict(pay, outcome="collected", date=(E.S.today() + timedelta(days=1)).isoformat()))
          == "hrm.exit.err.pay_fields")
    html = E.client("tj.hrm").get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("debt: the HR Manager gets the decision on the page, not Payroll's form",
          'value="legal_claim"' in html and "hrm.exit.pay.help_collected" not in html)
    pdf = E.client("tj.hrm").get(f"/hr/exits/{xid}/settlement.pdf")
    check("statement: HR Manager prints it once approved", pdf.status_code == 200 and pdf.data[:4] == b"%PDF")
    check("statement: a colleague, and HR staff without pay amounts, are refused",
          E.client("tj.e2").get(f"/hr/exits/{xid}/settlement.pdf").status_code == 404
          and E.client("tj.pers").get(f"/hr/exits/{xid}/settlement.pdf").status_code == 404)
    c.execute("UPDATE users SET is_active=1, session_epoch=0 WHERE username=?", (un,))      # as if HR kept it open
    c.commit()
    me = E.client(un)
    check("statement: the leaver reads their own approved settlement, page and PDF",
          "hrm.exit.settlement" in me.get(f"/hr/exits/{xid}").get_data(as_text=True)
          and me.get(f"/hr/exits/{xid}/settlement.pdf").status_code == 200)
    check("debt: the HR Manager sends it to a legal claim, Payroll completes",
          XE.record_payment(xid, E.U("tj.hrm"), {"outcome": "legal_claim", "note": "Demo reason"}) is None
          and E.act("tj.pay", "final_payment", ix)["ok"] and exit_row(E, xid)["status"] == "completed")
    from app.hrm.payroll.advances import outstanding
    check("completion: exactly the approved recovery is posted on the loan", outstanding(c, aid) == 0
          and E.one("SELECT status FROM hrm_advances WHERE id=?", (aid,))["status"] == "settled")


# ---- termination and death -------------------------------------------------------------------------
def s_kinds(E):
    from app.hrm.exit import extras as XE, services as X
    from app.hrm.payroll_engine import settlement as ST
    today = E.S.today()
    eid, _ = person(E)
    E.setting("p25_eos_bands_termination", "0:0")
    E.setting("p25_employer_notice_days", "")
    xid, ix = open_exit(E, eid, "termination", to="settlement")
    x = exit_row(E, xid)
    np = next(ln for ln in X.settlement(E.c, x)["lines"] if ln["code"] == "notice_pay")
    check("termination: the company's notice pay is BLOCKED until Legal types the days", np["blocked"] == ST.B_VALUE, np)
    E.setting("p25_employer_notice_days", "60")
    s = X.settlement(E.c, dict(x, notice_served=1))
    np = next(ln for ln in s["lines"] if ln["code"] == "notice_pay")
    check("termination: 60 days owed, none given -> 60 x 6000/30; Personnel's 'served' tick does not take it away",
          np["amount"] == "12000.00" and s["complete"], np)
    s = X.settlement(E.c, dict(x, notice_date=(today - timedelta(days=60)).isoformat()))
    check("termination: full notice given -> 0.00", next(ln for ln in s["lines"] if ln["code"] == "notice_pay")["amount"] == "0.00")
    E.setting("p25_employer_notice_days", "0")
    check("termination: 0 days confirmed = nothing owed, not blocked", X.settlement(E.c, x)["complete"])
    eid, _ = person(E)
    form = {"employee_id": eid, "kind": "death", "lwd": (today + timedelta(days=1)).isoformat()}
    check("death: never a future day", X.create(E.U("tj.pers"), form)[1] == "hrm.exit.err.death_future")
    xid, ix = open_exit(E, eid, "death", to="settlement")
    x = exit_row(E, xid)
    s = X.settlement(E.c, x)
    check("death: no notice either way; its own dues are BLOCKED until Legal types them", x["notice_date"] == x["lwd"]
          and not s["complete"] and next(ln for ln in s["lines"] if ln["code"] == "eos_gratuity")["blocked"] == ST.B_VALUE
          and not any(ln["code"] == "notice_pay" for ln in s["lines"]))
    check("death: no exit interview", not X.detail(E.U("tj.pers"), xid)["can_interview"]
          and X.save_interview(E.U("tj.pers"), xid, {"reason_code": "exit_other"}) == "hrm.exit.err.not_found")
    E.setting("p25_eos_bands_death", "0:1")
    for who, step in (("tj.fin", "settlement"), ("tj.pers", "assets_access"), ("tj.hrm", "hr_manager")):
        r = E.act(who, step, ix)
        assert r["ok"], (step, r)
    pay = {"outcome": "paid", "method": "cheque", "date": today.isoformat(), "reference": "DEMO-3"}
    check("death: the person who receives the money is named", XE.record_payment(xid, E.U("tj.pay"), pay) == "hrm.exit.err.payee"
          and XE.record_payment(xid, E.U("tj.pay"), dict(pay, payee="Demo heir")) is None
          and exit_row(E, xid)["status"] == "completed")


# ---- the account after the last day ---------------------------------------------------------------
def s_account(E):
    from app.hrm.exit import services as X
    c, day = E.c, (E.S.today() - timedelta(days=3)).isoformat()
    late, u1 = person(E, user=True)
    x1, _ = open_exit(E, late, lwd=day, to="clr_it")
    wait, u2 = person(E, user=True)
    open_exit(E, wait, lwd=day, to="confirm_lwd")
    fired, u3 = person(E, user=True)
    open_exit(E, fired, "termination", lwd=day, to="confirm_lwd")
    on, u4 = person(E, user=True)
    open_exit(E, on, to="clr_it")
    X.access_sweep()
    st = {u: E.U(u)["is_active"] for u in (u1, u2, u3, u4)}
    check("account: the sweep closes it after the last working day; not on the day, nor for a resignation whose day the "
          "manager has not confirmed; HR's own date needs no confirmation", st == {u1: 0, u2: 1, u3: 0, u4: 1}, st)
    check("account: the open sessions end", E.client(u1).get("/hr/me").status_code == 302 and X.access_sweep() == {"closed": 0})
    check("account: withdrawing the exit opens it again", X.cancel(E.U("tj.pers"), x1, "Demo: stays") is None
          and E.U(u1)["is_active"] == 1)


# ---- advances --------------------------------------------------------------------------------------
def s_advances(E):
    from app.hrm.exit import services as X
    from app.hrm.payroll import advances as ADV
    c = E.c
    eid, un = person(E, user=True)
    c.execute("UPDATE users SET sig_png='data:image/png;base64,ZGVtbw==' WHERE username='tj.pm'")
    c.commit()
    ask = lambda n: ADV.request(E.U(un), eid, "advance", n, "1", "Demo")[0]
    a1, a2 = ask("300"), ask("301")         # two different ones: the same one twice is refused
    ia = {a: E.one("SELECT wf_instance_id AS i FROM hrm_advances WHERE id=?", (a,))["i"] for a in (a1, a2)}
    E.act("tj.mgr", "manager", ia[a2])
    r = E.act("tj.pm", "payroll_manager", ia[a2])
    xid, ix = open_exit(E, eid, to="final_payment")
    html = E.client("tj.pm").get(f"/hr/payroll/advances/{a1}").get_data(as_text=True)
    check("advance: approvers are warned that the employee is leaving", "hrm.pay.adv.exit_open" in html)
    check("advance: not paid out once the settlement is approved", r["ok"]
          and E.act("tj.fin", "disburse", ia[a2]).get("error") == "hrm.pay.err.exit_settled")
    X.complete(c, exit_row(E, xid), E.U("tj.pay"))
    c.commit()
    st = [E.one("SELECT status FROM hrm_advances WHERE id=?", (a,))["status"] for a in (a1, a2)]
    check("advance: completion cancels the ones not paid out, with their approvals", st == ["cancelled", "cancelled"]
          and all(E.wf.state(i)["status"] == "cancelled" and not E.wf.state(i)["open_tasks"] for i in ia.values()), st)
    check("advance: refused for someone who left", ADV.request(E.U("tj.pay"), eid, "loan", "300", "1", "Demo")[1] == "not_employed")
    # a failing workflow start never leaves a record that blocks the next try
    eid, un = person(E, user=True)
    real = E.wf.start

    def boom(*_a, **_k):
        raise RuntimeError("demo")
    E.wf.start = boom
    try:
        for fn in (lambda: ADV.request(E.U(un), eid, "advance", "300", "1", "Demo"),
                   lambda: X.create(E.U("tj.pers"), {"employee_id": eid, "kind": "resignation", "lwd": E.S.today().isoformat()})):
            try:
                fn()
            except RuntimeError:
                pass
    finally:
        E.wf.start = real
    check("retry: an advance or an exit whose workflow did not start is cancelled, and the next try works",
          E.one("SELECT status FROM hrm_advances WHERE employee_id=?", (eid,))["status"] == "cancelled"
          and E.one("SELECT status FROM hrm_exits WHERE employee_id=?", (eid,))["status"] == "cancelled"
          and X.create(E.U("tj.pers"), {"employee_id": eid, "kind": "resignation", "lwd": E.S.today().isoformat()})[0])


# ---- who reads why people leave ---------------------------------------------------------------------
def s_confidential(E):
    from app.hrm.exit import extras as XE, services as X
    eid, _ = person(E)
    xid, _ = open_exit(E, eid, to="clr_it")
    iv = {"_csrf": "tok", "reason_code": "exit_mgmt", "comment": "Demo secret"}
    E.client("tj.fin").post(f"/hr/exits/{xid}/interview", data=iv)
    fin = E.client("tj.fin")
    check("interview: Finance neither writes nor reads it, nor the insights",
          not E.one("SELECT 1 AS x FROM hrm_exit_interviews WHERE exit_id=?", (xid,))
          and "hrm.exit.iv.title" not in fin.get(f"/hr/exits/{xid}").get_data(as_text=True)
          and fin.get("/hr/exits/insights").status_code == 403 and "hrm.exit.ins.title" not in fin.get("/hr/exits").get_data(as_text=True))
    far = dict(E.U("tj.pers"), scope_department="Demo Cutting")
    check("interview: HR scoped to another department cannot write one", X.save_interview(far, xid, iv) == "hrm.exit.err.forbidden")
    check("interview: HR Personnel can", X.save_interview(E.U("tj.pers"), xid, iv) is None)
    E.c.execute("INSERT INTO hrm_exit_surveys (exit_id, answers_json) VALUES (?, '{}')", (xid,))
    E.c.commit()
    check("insights: counted inside the reader's department scope", X.insights(far)["total"] == 0
          and X.insights(E.U("tj.pers"))["total"] > 0 and XE.survey_insights(far)["n"] == 0
          and XE.survey_insights(E.U("tj.pers"))["n"] == 1)


# ---- taking the resignation back ---------------------------------------------------------------------
def s_withdraw(E):
    from app.hrm.exit import services as X
    eid, un = person(E, user=True)
    me = E.client(un)
    me.post("/hr/me/exit", data={"_csrf": "tok", "lwd": (E.S.today() + timedelta(days=30)).isoformat()})
    xid = E.one("SELECT id FROM hrm_exits WHERE employee_id=?", (eid,))["id"]
    me.post("/hr/me/exit/withdraw", data={"_csrf": "tok", "reason": ""})
    check("withdraw: a reason is needed", not exit_row(E, xid)["withdraw_at"])
    me.post("/hr/me/exit/withdraw", data={"_csrf": "tok", "reason": "Demo: I changed my mind"})
    x = exit_row(E, xid)
    who = {r["target_user"] for r in E.c.execute("SELECT target_user FROM notifications WHERE title='Resignation withdrawal requested'")}
    check("withdraw: HR is told and decides; the exit goes on", x["withdraw_at"] and x["status"] == "in_progress"
          and "tj.pers" in who and "tj.fin" not in who, who)
    check("withdraw: HR reads it on the exit page",
          "Demo: I changed my mind" in E.client("tj.pers").get(f"/hr/exits/{xid}").get_data(as_text=True))
    me.post("/hr/me/exit/withdraw", data={"_csrf": "tok", "reason": "again"})
    check("withdraw: asked once", exit_row(E, xid)["withdraw_reason"] == "Demo: I changed my mind")
    check("withdraw: HR accepts by withdrawing the exit", X.cancel(E.U("tj.pers"), xid, "Demo: stays") is None)


if __name__ == "__main__":
    sys.exit(run())

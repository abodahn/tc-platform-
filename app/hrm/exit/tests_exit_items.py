"""End of service, second round: the whole loan, a total that moved after approval, leave past the last day,
payroll items no salary will take, custody, the leaver's steps, and what stayed open behind them.

    python -m app.hrm.exit.tests_exit_items

Throw-away SQLite DB, synthetic demo data only. The expected figures are worked out by hand in the comments
(basic 6000.00, 30 days = 200.00 a day; the rule values are made-up test numbers, not statutory ones).
"""
import json
import sys
from decimal import Decimal

from app.hrm.core import tests_lane_j as J
from app.hrm.exit.tests_exit import exit_row, open_exit, person, total

check, FAIL = J.check, J.FAIL
LWD, MONTH, NEXT = "2026-12-10", "2026-12", "2027-01"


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
        for fn in (s_loan, s_moved, s_leave, s_items, s_custody, s_steps, s_dates_salary, s_left_open):
            fn(E)
    print("\n" + ("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
    return 0 if not FAIL else 1


def ins(E, table, **kw):
    rid = E.c.execute(f"INSERT INTO {table} ({','.join(kw)}) VALUES ({','.join('?' * len(kw))})", tuple(kw.values())).lastrowid
    E.c.commit()
    return rid


def advance(E, eid, amount, parts=()):
    a = ins(E, "hrm_advances", employee_id=eid, kind="loan", principal=amount, status="disbursed", created_at="2026-11-01")
    ins(E, "hrm_advance_ledger", advance_id=a, entry_type="disbursement", amount=amount, period="2026-11", created_at="2026-11-01")
    for period, amt in parts:
        ins(E, "hrm_advance_installments", advance_id=a, period=period, amount=amt)
    return a


def line(E, xid, side, amount):
    E.client("tj.fin").post(f"/hr/exits/{xid}/lines", data={"_csrf": "tok", "side": side, "label": "Demo line", "amount": amount,
                                                            "reason": "Demo"})


def pay(E, xid, outcome="paid"):
    E.client("tj.pay").post(f"/hr/exits/{xid}/payment", data={"_csrf": "tok", "outcome": outcome, "method": "bank",
                                                              "date": E.S.today().isoformat(), "reference": "DEMO-1"})
    return exit_row(E, xid)


def to_pay(E, ix):
    """From the settlement step to the final payment."""
    for un, step in (("tj.fin", "settlement"), ("tj.pers", "assets_access"), ("tj.hrm", "hr_manager")):
        r = E.act(un, step, ix)
        assert r["ok"], (step, r)


# ---- 19: the whole loan ---------------------------------------------------------------------------
def s_loan(E):
    from app.hrm.payroll.advances import due_for_period, outstanding
    eid, _ = person(E)
    a = advance(E, eid, "9000.00", ((MONTH, "3000.00"), ("2027-01", "3000.00"), ("2027-02", "3000.00")))
    xid, ix = open_exit(E, eid, lwd=LWD, to="settlement")
    line(E, xid, "add", "10000")
    to_pay(E, ix)
    # a payslip may take 10% of 6000 = 600 for loans; leaving it the 3000 instalment would lose 2400
    check("loan: all 9000.00 is taken in the settlement, the month's instalment too: 10000 - 9000 = 1000.00",
          total(E, xid) == "1000.00", total(E, xid))
    x = pay(E, xid)
    check("loan: nothing is left owed, nothing left for the exit month's payslip", x["status"] == "completed"
          and outstanding(E.c, a) == 0 and eid not in due_for_period(E.c, MONTH), (x["status"], outstanding(E.c, a)))


# ---- 20: something moved after the approval ---------------------------------------------------------
def s_moved(E):
    from app.hrm.exit import extras as XE, schema
    from app.hrm.payroll.advances import outstanding
    c = E.c
    eid, _ = person(E)
    a = advance(E, eid, "800.00")
    xid, ix = open_exit(E, eid, lwd=LWD, to="settlement")
    line(E, xid, "add", "2000")
    to_pay(E, ix)
    check("moved: approved at 2000 - 800 = 1200.00", total(E, xid) == "1200.00", total(E, xid))
    ins(E, "hrm_advance_ledger", advance_id=a, entry_type="trip_settlement", amount="-500.00", period=MONTH, created_at="2026-12-12")
    check("moved: a claim netted 500 of the advance since: Payroll cannot record the old total",
          XE.record_payment(xid, E.U("tj.pay"), {"outcome": "paid", "method": "bank", "date": E.S.today().isoformat(),
                                                 "reference": "DEMO"}) == "hrm.exit.err.stale" and not exit_row(E, xid)["pay_outcome"])
    r = E.act("tj.pay", "final_payment", ix, "reject", "Demo: the advance changed")
    check("moved: Payroll sends it back to Finance", r["ok"] and exit_row(E, xid)["status"] == "in_progress"
          and "settlement" in E.open_steps(ix), (r, E.open_steps(ix)))
    to_pay(E, ix)
    x = pay(E, xid)
    check("moved: 2000 - 300 = 1700.00 is paid and the advance ends at zero, not below", x["pay_amount"] == "1700.00"
          and x["status"] == "completed" and outstanding(c, a) == 0, (x["pay_amount"], outstanding(c, a)))

    # a debt sent to a legal claim, then sent back: the decision on the old total goes
    eid, _ = person(E)
    a = advance(E, eid, "400.00")
    xid, ix = open_exit(E, eid, lwd=LWD, to="final_payment")
    err = XE.record_payment(xid, E.U("tj.hrm"), {"outcome": "legal_claim", "note": "Demo"})
    ins(E, "hrm_advance_ledger", advance_id=a, entry_type="repayment", amount="-100.00", period=MONTH, created_at="2026-12-12")
    check("moved: completion refuses a decision on an old total", err is None
          and E.act("tj.pay", "final_payment", ix).get("error") == "hrm.exit.err.stale", err)
    E.act("tj.pay", "final_payment", ix, "reject", "Demo")
    au = E.one("SELECT detail FROM audit_logs WHERE action='hrm_exit_payment' ORDER BY id DESC LIMIT 1")["detail"]
    check("moved: sent back, the old outcome is cleared and audited without the amount", not exit_row(E, xid)["pay_outcome"]
          and "legal_claim" in au and "400" not in au, au)

    # an exit opened before this version gets the way back too
    row = E.one("SELECT definition_json FROM hrm_wf_instances WHERE id=?", (ix,))
    d = json.loads(row["definition_json"])
    for s in d["steps"]:
        if s["key"] == "final_payment":
            s.pop("on_reject", None)
    c.execute("UPDATE hrm_wf_instances SET version=2, definition_json=? WHERE id=?", (json.dumps(d), ix))
    c.commit()
    schema.create_and_seed(c)
    schema.create_and_seed(c)
    row = E.one("SELECT version, definition_json FROM hrm_wf_instances WHERE id=?", (ix,))
    fp = next(s for s in json.loads(row["definition_json"])["steps"] if s["key"] == "final_payment")
    check("moved: an exit already open is given the same way back, once", row["version"] == 3 and fp["on_reject"] == "goto:settlement", fp)


# ---- 21: leave that runs past the last day -----------------------------------------------------------
def s_leave(E):
    c, k = E.c, E.k
    eid, _ = person(E)
    k.leave_entry(c, eid, "annual", "accrual", Decimal("21"), "2026-01-01", ref="accrual:2026", by="test")

    def leave(a, b, n):
        rq = ins(E, "hrm_time_requests", employee_id=eid, kind="leave", leave_type="annual", days=n, from_date=a, to_date=b,
                 status="approved")
        lv = ins(E, "ppl_leave", employee_id=eid, leave_type="annual", from_date=a, to_date=b, days=float(n), status="approved",
                 hrm_request_id=rq)
        c.execute("UPDATE hrm_time_requests SET ppl_leave_id=? WHERE id=?", (lv, rq))
        k.leave_entry(c, eid, "annual", "taken", Decimal(n), a, ref=f"treq:{rq}", by="test")
        c.commit()
        return rq, lv
    c.execute("UPDATE hrm_leave_types SET count_basis='calendar' WHERE code='annual'")
    rq, lv = leave("2026-12-07", "2026-12-16", "10")
    later, lv2 = leave("2026-12-28", "2026-12-29", "2")
    xid, ix = open_exit(E, eid, lwd=LWD, to="settlement")
    to_pay(E, ix)
    # earned 1 Jan .. 10 Dec = 344 of 365 days: 21 x 344 / 365 = 19.792; taken 7, 8, 9, 10 Dec = 4
    # 19.792 - 4 = 15.792 days x 200 = 3158.40
    ws = json.loads(exit_row(E, xid)["settlement_json"])
    check("leave: only the 4 days before the last day count as taken: 15.792 days = 3158.40",
          (ws["leave_days"], ws["total"]) == ("15.792", "3158.40"), (ws["leave_days"], ws["total"]))
    pay(E, xid)
    r, v = E.one("SELECT * FROM hrm_time_requests WHERE id=?", (rq,)), E.one("SELECT * FROM ppl_leave WHERE id=?", (lv,))
    check("leave: the leave ends on the last working day", (r["to_date"], Decimal(r["days"]), v["to_date"], v["days"])
          == (LWD, 4, LWD, 4.0), (dict(r), dict(v)))
    check("leave: one that had not started is cancelled", E.one("SELECT status FROM hrm_time_requests WHERE id=?", (later,))["status"]
          == E.one("SELECT status FROM ppl_leave WHERE id=?", (lv2,))["status"] == "cancelled")
    # 21 - 10 - 2 + 6 + 2 - 15.792 = 1.208 = the part of the year not earned (21 x 21 / 365)
    left = k.leave_balance(c, eid, "annual", "2026-12-31")
    check("leave: the ledger keeps only the unearned 1.208 days, never below zero", left == Decimal("1.208"), left)


# ---- 12 / 24: payroll items no salary will take ---------------------------------------------------------
def s_items(E):
    from app.hrm.exit import pay_items as PI
    from app.hrm.payroll.ledgers import penalty_days_for
    c = E.c
    eid, _ = person(E)
    other, _ = person(E)

    def adj(cat, amt, status="approved", period=NEXT, who=eid):
        return ins(E, "hrm_pay_adjustments", employee_id=who, target_period=period, code="MANUAL", label=f"Demo {cat} {amt}",
                   category=cat, amount=amt, reason="Demo reason", status=status, maker="tj.pay")
    plus, minus, mine, theirs = adj("EARNING", "500.00"), adj("DEDUCTION", "200.00", "pending"), adj("EARNING", "75.00", period=MONTH), \
        adj("EARNING", "999.00", who=other)
    claim = ins(E, "hrm_exp_claims", ref="DEMO-CL", employee_id=eid, title="Demo", status="to_payroll", total="500.00",
                pay_adjustment_id=plus)
    pen = [ins(E, "hrm_penalty_ledger", employee_id=eid, period=p, kind=kd, days=d, status="approved", reason="Demo")
           for p, kd, d in ((NEXT, "manual", "1"), (MONTH, "carried", "2"), ("2026-10", "carried", "3"))]
    bat = ins(E, "hrm_pay_batches", period=NEXT, source="production", idempotency_key="demo-1", status="approved")
    inc, meals = (ins(E, "hrm_pay_inputs", batch_id=bat, period=NEXT, employee_id=eid, code=cd, value=v, status="ok")
                  for cd, v in (("prod_incentive", "350"), ("meal_count", "4")))
    xid, ix = open_exit(E, eid, lwd=LWD, to="settlement")
    x = exit_row(E, xid)
    got = {(i["src"], i["src_id"]): i["amount"] for i in PI.still_open(c, x)}
    # penalty: 6000 / 30 = 200.00 a day. The December item, October's days (November took them) and a colleague's are not here
    check("items: what no salary will take, signed and priced", got == {
        ("adj", plus): Decimal("500.00"), ("adj", minus): Decimal("-200.00"), ("pen", pen[0]): Decimal("-200.00"),
        ("pen", pen[1]): Decimal("-400.00"), ("inp", inc): Decimal("350.00"), ("inp", meals): None}, got)
    page = lambda un: E.client(un).get(f"/hr/exits/{xid}").get_data(as_text=True)          # noqa: E731
    html = page("tj.fin")
    check("items: Finance sees them on the exit with both buttons", 'id="items"' in html and 'value="add"' in html
          and 'value="dismiss"' in html and "Demo DEDUCTION 200.00" in html)
    check("items: HR Personnel sees them without the buttons", 'id="items"' in page("tj.pers") and 'value="dismiss"' not in page("tj.pers"))
    check("items: the settlement step is refused while one is unanswered", E.act("tj.fin", "settlement", ix).get("error")
          == "hrm.exit.err.items_open")

    def post(un, src, sid, do, reason=""):
        E.client(un).post(f"/hr/exits/{xid}/items", data={"_csrf": "tok", "src": src, "src_id": sid, "do": do, "reason": reason})
        return E.one("SELECT amount FROM hrm_exit_lines WHERE exit_id=? AND src=? AND src_id=?", (xid, src, sid))
    check("items: refused for HR, for a colleague's item, without a reason, and for a count without a price",
          not post("tj.pers", "adj", plus, "add") and not post("tj.fin", "adj", theirs, "add")
          and not post("tj.fin", "adj", minus, "dismiss") and not post("tj.fin", "inp", meals, "add"))
    for src, sid in (("adj", plus), ("pen", pen[0]), ("pen", pen[1]), ("inp", inc)):
        post("tj.fin", src, sid, "add")
    post("tj.fin", "adj", plus, "add")
    post("tj.fin", "adj", minus, "dismiss", "Demo: agreed to leave it")
    check("items: still refused with one left", E.act("tj.fin", "settlement", ix).get("error") == "hrm.exit.err.items_open")
    post("tj.fin", "inp", meals, "dismiss", "Demo: eaten in kind")
    au = " ".join(r["detail"] for r in c.execute("SELECT detail FROM audit_logs WHERE action='hrm_exit_item'").fetchall())
    check("items: each answer is audited, never the amount", "not taken: Demo: agreed" in au and "500" not in au and "400" not in au, au)
    to_pay(E, ix)
    # 500 - 200 (1 day) - 400 (2 days) + 350 = 250.00
    check("items: added once each, the ones left out count 0: 250.00", total(E, xid) == "250.00", total(E, xid))
    html = page("tj.hrm")
    check("items: the HR Manager reads what was left out and why", "hrm.exit.it.left_out" in html and "Demo: agreed to leave it" in html
          and "hrm.exit.sl.penalty_days" in html and "hrm.exit.sl.in_prod_incentive" in html)
    pdf = E.client("tj.hrm").get(f"/hr/exits/{xid}/settlement.pdf")
    check("items: the statement prints", pdf.status_code == 200 and pdf.data[:4] == b"%PDF")
    late = adj("EARNING", "60.00")
    check("items: one that arrives after the approval stops the payment", pay(E, xid)["status"] == "approved"
          and E.act("tj.pay", "final_payment", ix).get("error") == "hrm.exit.err.items_open")
    c.execute("UPDATE hrm_pay_adjustments SET status='rejected' WHERE id IN (?,?)", (late, minus))
    c.commit()
    check("items: ... and so does an answered one that Payroll has closed since",
          E.act("tj.pay", "final_payment", ix).get("error") == "hrm.exit.err.items_changed")
    c.execute("UPDATE hrm_pay_adjustments SET status='pending' WHERE id=?", (minus,))
    c.commit()
    check("items: paid", pay(E, xid)["status"] == "completed")
    st = lambda t, i: E.one(f"SELECT status FROM {t} WHERE id=?", (i,))["status"]          # noqa: E731
    check("items: completion closes them at the source; the rest is untouched",
          [st("hrm_pay_adjustments", i) for i in (plus, minus, mine, theirs)] == ["void", "void", "approved", "approved"]
          and [st("hrm_penalty_ledger", i) for i in pen] == ["void", "void", "approved"]
          and [st("hrm_pay_inputs", i) for i in (inc, meals)] == ["settled", "settled"])
    check("items: no later run finds the penalty days, and the expense claim inside is paid",
          eid not in penalty_days_for(c, NEXT, MONTH) and st("hrm_exp_claims", claim) == "paid")
    adj("EARNING", "45.00")
    html = page("tj.pers")
    check("items: one that comes after the exit is still shown", "hrm.exit.it.after" in html)


# ---- 23: custody ---------------------------------------------------------------------------------------
def s_custody(E):
    from app.hrm.exit import extras as XE
    c = E.c
    eid, _ = person(E)
    cus = lambda item: ins(E, "hrm_custody", employee_id=eid, item=item, tag="DT-1", qty=1, given_on="2026-01-05", given_by="tj.pers")  # noqa: E731
    tablet, tools, back = cus("Demo tablet"), cus("Demo tools"), cus("Demo old phone")
    c.execute("UPDATE hrm_custody SET returned_on='2026-02-01' WHERE id=?", (back,))
    c.commit()
    xid, ix = open_exit(E, eid, lwd=LWD, to="clr_assets")
    row = lambda cid: E.one("SELECT * FROM hrm_exit_assets WHERE exit_id=? AND custody_id=?", (xid, cid))          # noqa: E731
    check("custody: what he holds is on the return list from the start, what he gave back is not",
          row(tablet)["status"] == row(tools)["status"] == "pending" and not row(back))
    check("custody: the clearance waits for it", E.act("tj.pers", "clr_assets", ix).get("error") == "hrm.exit.err.assets_pending")
    for cid, status, note in ((tablet, "returned", ""), (tools, "lost", "Demo: never came back")):
        E.client("tj.pers").post(f"/hr/exits/{xid}/assets/{row(cid)['id']}", data={"_csrf": "tok", "status": status, "note": note})
    t, l_ = (E.one("SELECT * FROM hrm_custody WHERE id=?", (i,)) for i in (tablet, tools))
    check("custody: returned here = returned on the employee file", t["returned_on"] == E.S.today().isoformat()
          and t["returned_by"] == "tj.pers", t)
    check("custody: a lost item stays open on the file with the exit and the reason", not l_["returned_on"]
          and l_["note"] == f"{exit_row(E, xid)['reference']}: lost - Demo: never came back", l_)
    late = cus("Demo badge")
    check("custody: an item given after the exit was opened stops the clearance too",
          E.act("tj.pers", "clr_assets", ix).get("error") == "hrm.exit.err.assets_pending")
    html = E.client("tj.pers").get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("custody: ... and the page lists it", "Demo badge" in html and row(late)["status"] == "pending")
    c.execute("UPDATE hrm_custody SET returned_on='2026-12-09', returned_by='tj.pers' WHERE id=?", (late,))
    c.commit()
    check("custody: taken back on the employee file = nothing left to clear", E.act("tj.pers", "clr_assets", ix)["ok"]
          and row(late)["status"] == "returned" and XE.lists(c, xid)["assets"])


# ---- 22: the steps that wait for the leaver ---------------------------------------------------------------
def s_steps(E):
    from app.hrm.exit import extras as XE, services as X
    c = E.c
    boss, bun = person(E, user=True)
    new, nun = person(E, user=True)
    a, _ = person(E)
    b, _ = person(E)
    d, _ = person(E)
    c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?,?)", (boss, a, b, d))
    c.commit()

    def waiting(eid):
        """The exit of a team member waits for its manager to confirm the last day."""
        _x, ix = open_exit(E, eid, lwd=LWD, to="confirm_lwd")
        return lambda: E.one("SELECT assignee_user_id AS u FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", (ix,))["u"]
    wa, wb, wd = waiting(a), waiting(b), waiting(d)
    xid, _ix = open_exit(E, boss, lwd=LWD, to="clr_it")
    check("steps: both wait for the leaver", (wa(), wb()) == (E.uid[bun], E.uid[bun]))
    X._close_access(c, boss, "system", "demo", xid)
    c.commit()
    check("steps: closing the account moves the team's steps, not only the leaver's own", (wa(), wb()) == (E.uid["tj.mgr"],) * 2)
    c.execute("UPDATE hrm_wf_tasks SET assignee_user_id=? WHERE status='open' AND assignee_user_id=? AND instance_id="
              "(SELECT wf_instance_id FROM hrm_exits WHERE employee_id=?)", (E.uid[bun], E.uid["tj.mgr"], b))
    c.commit()
    c.execute("UPDATE hrm_wf_tasks SET assignee_user_id=?, named_by='tj.pers' WHERE status='open' AND instance_id=(SELECT wf_instance_id FROM hrm_exits "
              "WHERE employee_id=?)", (E.uid["tj.fin"], d))
    c.commit()
    check("steps: the team moves", XE.move_team(xid, E.U("tj.pers"), new) is None)
    check("steps: the steps about the team go to the new manager, from the leaver or from whoever got them", (wa(), wb())
          == (E.uid[nun],) * 2, (wa(), wb(), E.uid[nun]))
    check("steps: ... but not one HR had handed to somebody by name", wd() == E.uid["tj.fin"], wd())


# ---- 28 and 43 ---------------------------------------------------------------------------------------------
def s_dates_salary(E):
    from app.hrm.exit import services as X
    eid, _ = person(E, hire="2026-12-05")
    form = {"employee_id": eid, "kind": "termination", "notice_date": "2026-11-01", "lwd": "2026-11-30"}
    check("dates: the last day cannot be before the hire date", X.create(E.U("tj.pers"), form) == (None, "hrm.exit.err.lwd_before_hire"))
    xid, _ = X.create(E.U("tj.pers"), dict(form, lwd=LWD))
    check("dates: ... nor moved before it by the manager", X.set_lwd(E.U("tj.mgr"), xid, "2026-12-04") == "hrm.exit.err.lwd_before_hire"
          and X.set_lwd(E.U("tj.mgr"), xid, "2026-12-05") is None)
    eid, _ = person(E)
    E.c.execute("DELETE FROM hrm_salaries WHERE employee_id=?", (eid,))
    E.k.leave_entry(E.c, eid, "annual", "adjust", Decimal("5"), "2026-01-01", by="test")
    E.c.commit()
    xid, ix = open_exit(E, eid, lwd=LWD, to="settlement")
    E.act("tj.fin", "settlement", ix)
    E.act("tj.pers", "assets_access", ix)
    html = E.client("tj.hrm").get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("salary: the HR Manager is told the salary is missing, not that a rule is blocked",
          E.act("tj.hrm", "hr_manager", ix).get("error") == "hrm.exit.err.no_salary"
          and "hrm.exit.err.no_salary" in html and "hrm.exit.set.blocked_note" not in html)
    E.setting("p25_rules_status", "blocked")
    check("salary: a blocked rule is still named as one", X.blocked_error(X.settlement(E.c, exit_row(E, xid))) == "hrm.exit.err.rules_blocked")
    E.setting("p25_rules_status", "confirmed")


# ---- 8 / 29: what the leaver was still inside of ---------------------------------------------------------------
def s_left_open(E):
    from app.hrm.exit import people_close as PC
    c = E.c
    eid, _ = person(E, hire="2026-11-01")
    other, _ = person(E)
    task = E.wf.start("p14_onboarding", "onb_plan", 1, E.U("tj.pers"), {"employee_id": eid})["id"]
    plan = ins(E, "hrm_onb_plans", ref="DEMO-ON", employee_id=eid, status="active", wf_instance_id=task)
    failed = E.wf.start("p14_onboarding", "onb_plan", 2, E.U("tj.pers"), {"employee_id": eid})["id"]
    c.execute("UPDATE hrm_wf_instances SET status='completed', outcome='dismissed' WHERE id=?", (failed,))
    judged = ins(E, "hrm_onb_plans", ref="DEMO-ON2", employee_id=eid, status="active", wf_instance_id=failed)
    pre = ins(E, "hrm_onb_preboarding", employee_id=eid, status="in_progress")
    it = ins(E, "hrm_it_handoffs", plan_id=plan, employee_id=eid, items="Demo", status="open")
    case = ins(E, "prob_cases", case_no="DEMO-PB", employee_id=eid, status="draft", is_deleted=0)
    ev = ins(E, "prob_evaluations", case_id=case, employee_id=eid, status="draft")
    done = ins(E, "prob_cases", case_no="DEMO-PB0", employee_id=eid, status="rejected", is_deleted=0)
    theirs = ins(E, "prob_cases", case_no="DEMO-PB1", employee_id=other, status="draft", is_deleted=0)
    for who, day in ((eid, LWD), (eid, "2026-12-11"), (eid, "2027-01-02"), (other, "2026-12-11")):
        ins(E, "hrm_roster", employee_id=who, work_date=day, status="planned")
    got = PC.close_people_records(c, eid, LWD, E.U("tj.pay"))
    c.commit()
    st = lambda t, i: E.one(f"SELECT status FROM {t} WHERE id=?", (i,))["status"]          # noqa: E731
    check("left open: the onboarding plan and its workflow are cancelled", st("hrm_onb_plans", plan) == "cancelled"
          and E.wf.state(task)["status"] == "cancelled" and not E.wf.state(task)["open_tasks"], got)
    p = E.one("SELECT status, outcome FROM hrm_onb_plans WHERE id=?", (judged,))
    check("left open: a plan that ended in a failed probation keeps that result", p == {"status": "completed", "outcome": "dismissed"}, p)
    check("left open: preboarding and the IT hand-over stop", st("hrm_onb_preboarding", pre) == st("hrm_it_handoffs", it) == "cancelled")
    check("left open: the open probation case and its evaluation are cancelled; a decided case and a colleague's stay",
          (st("prob_cases", case), st("prob_evaluations", ev), st("prob_cases", done), st("prob_cases", theirs))
          == ("cancelled", "cancelled", "rejected", "draft"))
    check("left open: the case keeps who closed it and why", E.one("SELECT to_status FROM prob_workflow_actions WHERE case_id=?",
                                                                   (case,)) == {"to_status": "cancelled"})
    days = [(r["employee_id"], r["work_date"]) for r in c.execute("SELECT employee_id, work_date FROM hrm_roster ORDER BY id").fetchall()]
    check("left open: only the leaver's roster days after the last one go", days == [(eid, LWD), (other, "2026-12-11")], days)
    check("left open: nothing more the second time", PC.close_people_records(c, eid, LWD, None) == [])


if __name__ == "__main__":
    sys.exit(run())

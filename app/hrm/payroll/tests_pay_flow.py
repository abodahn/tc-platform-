"""Payroll holes found walking the whole HR cycle (2026-12-25): leavers, waiting items, pay that does not
cover its deductions, held payments, penalties with a reference, scope that fails closed.

    python -m app.hrm.payroll.tests_pay_flow

Synthetic demo data only. `flow(app, check)` is the scenario; it also runs on PostgreSQL."""
import json
import os
import re
import tempfile
from decimal import Decimal as D

FAILS = []
P, NXT = "2026-10", "2026-11"


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"  {extra}"))
    if not ok:
        FAILS.append(name)


class Counted:
    """A connection that counts its queries."""
    def __init__(self, conn):
        self.conn, self.n = conn, 0

    def execute(self, *a):
        self.n += 1
        return self.conn.execute(*a)


def flow(app, check):
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    from app.db import get_db
    from app.hrm import bell_text, contracts as k, workflow as wf
    from app.hrm.benefits import services as bs
    from app.hrm.payroll import inputs as pin, ledgers, outputs, runs, scope_j as SC
    from app.hrm.payroll_engine.calculator import ATTENDANCE_CODES
    c = get_db()
    U = lambda n: dict(c.execute("SELECT * FROM users WHERE username=?", (n,)).fetchone())  # noqa: E731
    for un, role in (("pf.maker", "payroll_maker"), ("pf.pmgr", "payroll_manager"), ("pf.hrm", "hr_manager"),
                     ("pf.fin", "finance_payroll"), ("pf.ceo", "ceo"), ("pf.w", "user")):
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at, sig_png) VALUES "
                  "(?,'x',?,?,1,'2026-01-01','data:image/png;base64,ZGVtbw==')", (un, un, role))
    ids = {}
    for code in "LOGUVNBSRW":
        ids[code] = c.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date, "
                              "pay_group) VALUES (?,?,1,0,'2025-01-01',?)",
                              ("PF-" + code, "Demo " + code, "" if code == "W" else "cash")).lastrowid
        if code != "S":
            k.set_salary(c, ids[code], "basic", "9000", "2025-01-01")
            k.set_salary(c, ids[code], "insurance_wage", "4000", "2025-01-01")
    c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (U("pf.w")["id"], ids["W"]))
    c.execute("UPDATE users SET hrm_link_verified=1 WHERE username='pf.w'")
    # L left on the 10th but the exit was completed after the close: 1 absence before, 15 after it
    k.add_event(c, ids["L"], "exited", "2026-10-10")
    for d in [5] + list(range(12, 27)):
        c.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, status) VALUES (?,?,'absence','open')",
                  (ids["L"], f"2026-10-{d:02d}"))
    for code, lwd in (("O", "2026-10-20"), ("G", "2026-09-15")):
        c.execute("INSERT INTO hrm_exits (employee_id, kind, lwd, status) VALUES (?,'resignation',?,'in_progress')",
                  (ids[code], lwd))
    for code, absent, unpaid in (("L", "16", "0"), ("O", "0", "0"), ("U", "0", "31"), ("V", "0", "30"), ("N", "0", "0"),
                                 ("B", "0", "0"), ("R", "0", "0"), ("W", "0", "0")):
        c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, "
                  "penalties_days, sick_days, late_minutes, ot_minutes_json) VALUES (?,?,'26',?,?,'0','0',0,'{}')",
                  (ids[code], P, absent, unpaid))
    c.execute("INSERT INTO hrm_att_periods (period, status) VALUES (?, 'closed')", (P,))
    c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES ('2026-09', 'locked')")
    c.execute("INSERT INTO hrm_pay_periods (period, status, cutoff_date) VALUES (?, 'open', '2026-01-01')", (P,))
    c.execute("UPDATE hrm_pay_rules SET status='active' WHERE status='blocked' AND value_json IS NOT NULL")
    c.commit()
    mk, pm = U("pf.maker"), U("pf.pmgr")

    def client(un):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = U(un)["id"], int(U(un).get("session_epoch") or 0), "tok"
        return cl

    # ---- the cut-off date can be corrected ------------------------------------------------------------
    check("a wrong cut-off date stops the inputs", ledgers.add_penalty(c, ids["W"], P, "1", "x", mk, "M-1")[1] == "after_cutoff")
    r = client("pf.maker").post(f"/hr/payroll/periods/{P}/cutoff", data={"_csrf": "tok", "cutoff": "2099-01-01", "reason": "x"})
    check("cut-off: the maker cannot change it", r.status_code == 403)
    check("cut-off: a reason is required", runs.set_cutoff(P, "2099-01-01", " ", pm) == "reason_required")
    client("pf.pmgr").post(f"/hr/payroll/periods/{P}/cutoff", data={"_csrf": "tok", "cutoff": "2099-01-01", "reason": "typing error"})
    a = c.execute("SELECT detail FROM audit_logs WHERE action='hrm_pay_cutoff' ORDER BY id DESC").fetchone()
    check("cut-off: an approver changes it, old and new are audited",
          a and "2026-01-01 -> 2099-01-01: typing error" in a["detail"] and not ledgers.after_cutoff(c, P), a and a["detail"])

    # ---- inputs: a failed file, twice the same entry, withdraw --------------------------------------------
    rows = [{"employee_code": "PF-S", "prod_incentive": "200"}]
    b1, _ = pin.stage(c, P, "production", "a.csv", rows, "999", mk)
    b2, err = pin.stage(c, P, "production", "a.csv", rows, "200", mk)
    st = lambda i: c.execute("SELECT status FROM hrm_pay_batches WHERE id=?", (i,)).fetchone()["status"]  # noqa: E731
    check("a failed file can be uploaded again", not err and st(b1) == "failed" and st(b2) == "staged", err)
    check("a waiting file still cannot", pin.stage(c, P, "production", "a.csv", rows, "200", mk)[1] == "duplicate_batch")
    pin.decide(c, b2, "approve", "", pm)
    adj = lambda e, cat, label, amt, origin=None: ledgers.add_adjustment(c, ids[e], P, origin, cat, label, amt, "demo", "", mk)  # noqa: E731
    big, _ = adj("N", "DEDUCTION", "Demo tools", "12000")
    check("the same entry twice is refused", adj("N", "DEDUCTION", "Demo tools", "12000.00")[1] == "duplicate_entry")
    retro, _ = adj("R", "DEDUCTION", "Demo overpayment", "1000", "2026-09")
    wrong, _ = adj("B", "EARNING", "Demo mistake", "50")
    for i in (big, retro, wrong):
        ledgers.decide_adjustment(c, i, "approve", "", pm)
    check("withdrawing an approved entry needs a reason", ledgers.decide_adjustment(c, wrong, "void", "", pm) == "reason_required")
    check("...and not its own maker", ledgers.decide_adjustment(c, wrong, "void", "x", mk) == "self_approval")
    check("an approved entry can be withdrawn", ledgers.decide_adjustment(c, wrong, "void", "entered twice", pm) is None
          and ids["B"] not in ledgers.approved_adjustments(c, P))
    c.commit()

    # ---- penalties rest on a case or a document, and the worker hears of them ------------------------------
    for ref, status in (("ER-2026-9001", "closed"), ("ER-2026-9002", "under_investigation")):
        c.execute("INSERT INTO hrm_er_cases (ref, employee_id, case_type, status, outcome_code, sanction_days) VALUES "
                  "(?,?,'disciplinary',?,'deduction','2')", (ref, ids["W"], status))
    pen = lambda days, ref, e="W": ledgers.add_penalty(c, ids[e], P, days, "demo", mk, ref)  # noqa: E731
    check("a manual penalty without a reference is refused", pen("1", "")[1] == "penalty_ref")
    check("an open case gives no penalty", pen("1", "ER-2026-9002")[1] == "penalty_case")
    check("more days than the case decided are refused", pen("3", "ER-2026-9001")[1] == "penalty_case")
    check("another employee's case is refused", pen("1", "ER-2026-9001", "B")[1] == "penalty_case")
    pid, err = pen("2", "er-2026-9001")
    check("the case's own days are accepted", pid and not err, err)
    check("one case is executed once", pen("1", "ER-2026-9001")[1] == "duplicate_entry")
    me = dict(U("pf.w"), role="payroll_manager")
    check("nobody decides their own penalty", ledgers.decide_penalty(c, pid, "approve", me) == "self_approval"
          and ledgers.decide_penalty(c, pid, "void", pm) == "not_pending")
    ledgers.decide_penalty(c, pid, "approve", pm)
    n = c.execute("SELECT title, message FROM notifications WHERE target_user='pf.w' ORDER BY id DESC").fetchone()
    check("the worker is told, in their language", n and n["title"] in bell_text.TITLES and any(
        re.fullmatch(p, n["message"]) for p, *_x in bell_text.BODIES), n and dict(n))
    c.commit()

    # ---- calculate -------------------------------------------------------------------------------------------
    bs_old = getattr(bs, "monthly_deductions", None)
    bs.monthly_deductions = lambda conn, period: {ids["B"]: [("MED", "Demo medical plan", D("150"))]}
    try:
        with app.test_request_context():
            rid, err = runs.create_run(P, mk)
        check("the month calculates", rid and not err, err)

        def lines(e):
            return {x["code"]: x for x in c.execute("SELECT * FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND "
                                                    "counts_to_net=1", (rid, ids[e])).fetchall()}

        def amount(e, code):
            return D(lines(e)[code]["amount"]) if code in lines(e) else None

        def issues(e):
            return {i["code"]: i["severity"] for i in json.loads(c.execute(
                "SELECT issues_json FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()["issues_json"]) if i["employee_code"] == "PF-" + e}
        net = lambda e: D(c.execute("SELECT net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",  # noqa: E731
                                    (rid, ids[e])).fetchone()["net"])
        check("a leaver's absence after the last day is not deducted twice",
              amount("L", "PRORATION") == 6000 and amount("L", "ABSENCE") == 300, dict((x, y["amount"]) for x, y in lines("L").items()))
        check("an open exit is paid to its last working day", amount("O", "PRORATION") == 3000 and "OPEN-EXIT" in issues("O"), issues("O"))
        check("an open exit whose last day is before the month is not paid", not lines("G"))
        check("31 unpaid calendar days are one 30-day month", amount("U", "UNPAID") == 9000 and "PRORATION" not in lines("U"), amount("U", "UNPAID"))
        check("one day worked in a 31-day month stays paid", amount("V", "UNPAID") == 8700, amount("V", "UNPAID"))
        check("nobody goes below zero and nobody is Critical for it", net("U") == 0 and net("N") == 0
              and issues("U").get("NOT-COVERED") == "Warning" and "BR-046" not in issues("N"), (net("U"), net("N")))
        check("insurance on a month without pay is advanced in the open, untaxed", amount("U", "NET_SHORTFALL") == 440
              and amount("U", "EMP_SI") == 440 and not lines("U")["NET_SHORTFALL"]["taxable"], amount("U", "NET_SHORTFALL"))
        cut = 12000 - amount("N", f"ADJ_MANUAL{big}")
        check("only the postponable deduction is cut", cut > 0 and "NET_SHORTFALL" not in lines("N") and amount("N", "EMP_SI") == 440, cut)
        check("the benefit share is a line, after tax", amount("B", "ADJ_BEN_MED") == 150 and "ADJ_BEN_MED" not in ATTENDANCE_CODES)
        check("a missing pay destination is shown at calculation", issues("W").get("NO-PAY-DETAILS") == "Warning"
              and "NO-PAY-DETAILS" not in issues("B"))
        check("approved money for somebody without a salary is Critical", issues("S").get("NO-SALARY") == "Critical", issues("S"))
        tax0 = amount("R", "INCOME_TAX")
        check("taking back old pay does not lower the tax before Finance decides", issues("R").get("RETRO-TAX") == "Warning"
              and tax0 == amount("B", "INCOME_TAX"), (tax0, amount("B", "INCOME_TAX")))
        check("no insurance band without a figure", amount("B", "EMP_SI") == 440)
        c.execute("UPDATE hrm_pay_rules SET value_json='\"1\"', status='active' WHERE rule_key='P-RETRO-TAX'")
        c.execute("UPDATE hrm_pay_rules SET value_json='\"3000\"', status='active' WHERE rule_key='P-SI-CEIL'")
        k.set_salary(c, ids["S"], "basic", "9000", "2025-01-01")
        c.commit()
        with app.test_request_context():
            check("recalculates", runs.recalculate(rid, mk) is None)
        check("P-RETRO-TAX = 1 lowers the tax", amount("R", "INCOME_TAX") < amount("B", "INCOME_TAX")
              and f"ADJ_RETROTAX{retro}" in lines("R"), amount("R", "INCOME_TAX"))
        check("the insurance ceiling is applied once it has a value", amount("B", "EMP_SI") == 330
              and "P-SI-CEIL" in lines("B")["EMP_SI"]["param_refs"], amount("B", "EMP_SI"))
        c.execute("UPDATE hrm_exits SET lwd='2026-10-21' WHERE employee_id=?", (ids["O"],))
        tot = json.loads(c.execute("SELECT totals_json FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()["totals_json"])
        check("a changed last working day forces a recalculation", runs.inputs_fp(c, P) != tot["inputs_fp"])
        c.rollback()

        # ---- waiting items stop the run, and can be moved --------------------------------------------------------
        w1, _ = adj("B", "EARNING", "Demo late one", "70")
        w2, _ = pen("1", "MEMO-7", "B")
        w3, _ = pin.stage(c, P, "ie", "b.csv", [{"employee_code": "PF-B", "piece_incentive": "10"}], "", mk)
        c.commit()

        def step(who):
            with app.test_request_context():
                t = runs.open_task(c, dict(c.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (rid,)).fetchone()))
                return wf.act(t["id"], U(who), "approve")
        check("nobody moves an item about themselves", ledgers.move(c, "penalty", pid, me) == (None, "self_approval"))
        check("undecided items stop the submission", step("pf.maker").get("error") == "hrm.pay.err.pending_items")
        html = client("pf.maker").get(f"/hr/payroll/runs/{rid}").get_data(as_text=True)
        check("the run page lists them with a move button", all(f"/{x}/move" in html for x in (w1, w2, w3)) and 'id="waiting"' in html)
        got = [client("pf.ceo").post(f"/hr/payroll/{url}/move", data={"_csrf": "tok"}).status_code for url in (f"adjustments/{w1}", f"inputs/{w3}")]
        mine = {u: {x["key"] for x in runs.work_items(U(u))} & {"hrm.pay.mw.adjustments", "hrm.pay.mw.batches"} for u in ("pf.ceo", "pf.pmgr")}
        check("money they cannot see is not theirs to move, nor on their list", got == [403, 403] and not mine["pf.ceo"] and len(mine["pf.pmgr"]) == 2, (got, mine))
        for url in (f"adjustments/{w1}", f"penalties/{w2}", f"inputs/{w3}"):
            client("pf.maker").post(f"/hr/payroll/{url}/move", data={"_csrf": "tok", "run": rid})
        check("moved to the next month, still undecided", not ledgers.waiting(c, P) and len(ledgers.waiting(c, NXT)) == 3
              and c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_pay_item_move' AND detail LIKE ?",
                            (f"%{P} -> {NXT}",)).fetchone()["n"] == 3, ledgers.waiting(c, NXT))
        check("no budget is found at submission, not after three signatures", step("pf.maker").get("error") == "hrm.pay.err.no_budget")
        with app.test_request_context():
            runs.set_budget(P, "9000000", U("pf.hrm"))
        # somebody limited to a pay group never decides a whole run, wherever they press the button
        c.execute("INSERT INTO hrm_pay_group_scopes (user_id, pay_group) VALUES (?, 'cash')", (mk["id"],))
        c.commit()
        check("the generic inbox respects the pay-group scope", step("pf.maker").get("error") == "hrm.pay.err.scope_run")
        c.execute("DELETE FROM hrm_pay_group_scopes WHERE user_id=?", (mk["id"],))
        c.commit()
        for who in ("pf.maker", "pf.pmgr", "pf.hrm", "pf.fin", "pf.ceo"):
            res = step(who)
            check(f"{who} passes the run up", res["ok"], res)
        with app.test_request_context():
            err = runs.lock(rid, pm)
        check("the run locks with zero-pay employees in it", err is None, err)
        check("a penalty already deducted is neither withdrawn nor moved (twice deducted)",
              ledgers.decide_penalty(c, pid, "void", U("pf.hrm"), "x") == "period_locked"
              and ledgers.move(c, "penalty", pid, pm) == (None, "period_locked"))
        nx = {x["employee_id"]: x for x in c.execute("SELECT * FROM hrm_pay_adjustments WHERE origin_period=? AND maker='system'", (P,)).fetchall()}
        check("what the pay did not cover waits for a decision next month", set(nx) == {ids["U"], ids["V"], ids["N"]}
              and all(x["status"] == "pending" and x["target_period"] == NXT and x["category"] == "DEDUCTION" for x in nx.values())
              and D(nx[ids["U"]]["amount"]) == 330 and D(nx[ids["V"]]["amount"]) == 30 and nx[ids["U"]]["code"] == "OWED", {e: dict(x) for e, x in nx.items()})
        run = runs.get_run(c, rid)
        _e, tb, payable, total = outputs.gl(c, run)
        check("journal balanced, salaries payable = net pay, SHA-256 holds", tb["balanced"] and payable == total and run["sha_ok"], (payable, total))
        check("rejecting still works after the lock", ledgers.decide_adjustment(c, nx[ids["N"]]["id"], "reject", "settled in cash", pm) is None)
        c.rollback()
    finally:
        if bs_old:
            bs.monthly_deductions = bs_old
        else:
            del bs.monthly_deductions

    # ---- scope fails closed; the months page costs the same for any number of months -------------------------
    class Broken:
        def execute(self, *a):
            raise RuntimeError("no table")

        def rollback(self):
            pass
    check("an unreadable scope shows nobody, never everybody", SC.groups(Broken(), mk) == set() and SC.allowed(c, mk, ids["B"]))
    c.execute("INSERT INTO hrm_pay_group_scopes (user_id, pay_group) VALUES (?, ' ')", (mk["id"],))
    check("a blank pay group is not a free pass", SC.groups(c, mk) == set() and not SC.allowed(c, mk, ids["B"])
          and SC.sql(c, mk) == (" AND 1=0", []) and SC.filter_rows(c, mk, [{"employee_id": ids["B"]}]) == [])
    c.rollback()
    n1 = Counted(c)
    runs.periods(n1)
    for m in range(1, 9):
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES (?, 'paid')", (f"2026-0{m}",))
    n2 = Counted(c)
    check("the months page does not query per month", len(runs.periods(n2)) >= 10 and n1.n == n2.n == 3, (n1.n, n2.n))
    c.rollback()
    c.close()


def main():
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrmpf_"), "p.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    app = create_app()
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        flow(app, check)
    print("FAILED: %d" % len(FAILS) if FAILS else "ALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())

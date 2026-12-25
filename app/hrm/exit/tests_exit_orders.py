"""Each day off costs a leaver once, in whatever order the exit, the month's close and the payroll run happen.

    python -m app.hrm.exit.tests_exit_orders

Throw-away SQLite DB, synthetic demo data only. Every figure is worked out by hand: basic 6000.00, a 30-day
month = 200.00 a day, a sick day costs a quarter (50.00). Everybody's last working day is the 15th of a 30-day
month, so 15 days of pay (3000.00) are outside the employment:

  UNP   unpaid leave 10..25, absent on the 3rd  6 unpaid days + 1 absence are left -> 1200.00 + 200.00
  LAT   unpaid leave 20..26                     nothing before the last day       -> 0
  SIC   sick 8..20                              8 sick days                       -> 400.00
  HAL   half a day unpaid on the 4th, absent the other half; the same on the 24th -> 100.00 + 100.00
"""
import json
import sys
from decimal import Decimal as D

from app.hrm.core import tests_lane_j as J
from app.hrm.exit.tests_exit import exit_row, open_exit, person

check, FAIL = J.check, J.FAIL
CODES = ("PRORATION", "UNPAID", "ABSENCE", "SICK", "NET_SHORTFALL")
HAND = {"UNP": {"PRORATION": 3000, "UNPAID": 1200, "ABSENCE": 200}, "LAT": {"PRORATION": 3000},
        "SIC": {"PRORATION": 3000, "SICK": 400}, "HAL": {"PRORATION": 3000, "UNPAID": 100, "ABSENCE": 100}}
WHOLE = {"UNP": {"UNPAID": 3200, "ABSENCE": 200}, "LAT": {"UNPAID": 1400}, "SIC": {"SICK": 650},
         "HAL": {"UNPAID": 200, "ABSENCE": 200}}          # they stay: 16 / 7 / 13 / 2 x half a day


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
        E.c.execute("UPDATE hrm_leave_types SET count_basis='calendar', is_paid=0 WHERE code='unpaid'")
        E.c.execute("UPDATE hrm_leave_types SET count_basis='calendar', is_paid=1 WHERE code='sick'")
        E.c.execute("UPDATE hrm_pay_rules SET status='active' WHERE rule_key IN ('P-DAYS-MONTH','P-RATE-MIN-BASE','P-SICK-FACTOR')")
        E.c.commit()
        for fn in (s_runs, s_after_lock, s_carried):
            fn(E)
    print("\n" + ("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
    return 0 if not FAIL else 1


class Month:
    """The four people of the table, their month and its steps."""
    def __init__(self, E, p):
        self.E, self.p, self.ids, self.exits = E, p, {}, {}
        for who in HAND:
            self.ids[who], _ = person(E)
        for who, kind, a, b, n in (("UNP", "unpaid", 10, 25, 16), ("LAT", "unpaid", 20, 26, 7), ("SIC", "sick", 8, 20, 13),
                                   ("HAL", "unpaid", 4, 4, .5), ("HAL", "unpaid", 24, 24, .5)):
            E.c.execute("INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, status) VALUES (?,?,?,?,?,'approved')",
                        (self.ids[who], kind, f"{p}-{a:02d}", f"{p}-{b:02d}", n))
        for who, d in (("UNP", 3), ("HAL", 4), ("HAL", 24)):
            E.c.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, status) VALUES (?,?,'absence','open')",
                        (self.ids[who], f"{p}-{d:02d}"))
        E.c.execute("INSERT INTO hrm_pay_periods (period, status, budget_amount) VALUES (?, 'open', '9000000')", (p,))
        E.c.commit()

    def close(self):
        """What engine.close_period writes, without a roster and punches for the whole demo company."""
        from app.hrm.time import engine as T
        c = self.E.c
        for e, t in T.month_totals(c, self.p).items():
            c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, "
                      "penalties_days, sick_days, late_minutes, ot_minutes_json) VALUES (?,?,'0',?,?,'0',?,0,'{}')",
                      (e, self.p, str(t["absent_days"]), str(t["unpaid_leave_days"]), str(t["sick_days"])))
        c.execute("DELETE FROM hrm_att_periods WHERE period=?", (self.p,))
        c.execute("INSERT INTO hrm_att_periods (period, status) VALUES (?, 'closed')", (self.p,))
        c.commit()

    def open(self, to="final_payment"):
        for who, e in self.ids.items():
            self.exits[who] = open_exit(self.E, e, lwd=f"{self.p}-15", to=to)

    def complete(self):
        from app.hrm.exit import extras as XE
        for who, (xid, ix) in self.exits.items():
            tot = D(json.loads(exit_row(self.E, xid)["settlement_json"])["total"])
            if tot:
                err = XE.record_payment(xid, self.E.U("tj.pay"), {"outcome": "paid" if tot > 0 else "collected", "method": "bank",
                                                                  "date": self.E.S.today().isoformat(), "reference": "DEMO-1"})
                assert err is None, (who, err)
            if exit_row(self.E, xid)["status"] != "completed":          # nothing to pay: only the sign-off
                self.E.act("tj.pay", "final_payment", ix)
            assert exit_row(self.E, xid)["status"] == "completed", who

    def calc(self, rid=None):
        from app.hrm.payroll import runs
        with self.E.app.test_request_context():
            if rid:
                err = runs.recalculate(rid, self.E.U("tj.pay"))
            else:
                rid, err = runs.create_run(self.p, self.E.U("tj.pay"))
        assert not err, err
        return rid

    def lines(self, rid):
        out = {}
        for who, e in self.ids.items():
            out[who] = {r["code"]: D(r["amount"]) for r in self.E.c.execute(
                "SELECT code, amount FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND counts_to_net=1", (rid, e)).fetchall()
                if r["code"] in CODES}
        return out

    def lock(self, rid):
        self.E.c.execute("UPDATE hrm_pay_runs SET status='locked' WHERE id=?", (rid,))
        self.E.c.execute("UPDATE hrm_pay_periods SET status='locked' WHERE period=?", (self.p,))
        self.E.c.commit()

    def overpaid(self):
        from app.hrm.payroll_engine.settlement import overpaid_after_lwd
        return {who: overpaid_after_lwd(self.E.c, e, f"{self.p}-15") for who, e in self.ids.items()}


def s_runs(E):
    from app.hrm.payroll import runs
    from app.hrm.time import engine as T

    def right(name, m, rid, want=HAND):
        check(f"{name}: each day off costs once", m.lines(rid) == want, m.lines(rid))

    m = Month(E, "2025-04")
    m.open(), m.complete(), m.close()
    rid = m.calc()
    right("exit completed, then the close", m, rid)
    m.lock(rid)

    m = Month(E, "2025-06")
    m.close(), m.open(), m.complete()
    rid = m.calc()
    right("close, then the exit completed", m, rid)
    with E.app.test_request_context():
        err = T.reopen_period(E.c, m.p, E.U("tj.hrm"), "demo")
    E.c.commit()
    m.close()
    check("the reopened month spoils the run", err.get("runs") == 1 and runs.inputs_fp(E.c, m.p) != json.loads(E.one(
        "SELECT totals_json FROM hrm_pay_runs WHERE id=?", (rid,))["totals_json"])["inputs_fp"], err)
    right("... reopened and closed again", m, m.calc(rid))
    m.lock(rid)

    m = Month(E, "2025-09")
    m.close(), m.open()
    rid = m.calc()
    right("close, a draft run while the exits are open", m, rid)
    E.c.execute("UPDATE hrm_pay_runs SET status='approved' WHERE id=?", (rid,))
    E.c.commit()
    m.complete()
    check("exits completed after the approval: the run cannot lock before a new calculation",
          "inputs_changed" in runs.lock_check(E.c, E.one("SELECT * FROM hrm_pay_runs WHERE id=?", (rid,))))
    with E.app.test_request_context():
        err = runs.cancel(rid, E.U("tj.pay"))
    rid = m.calc()
    right("... and the new run says the same", m, rid)
    right("... however often", m, m.calc(rid))
    check("... nothing false waits for the next month", err is None and not any(json.loads(r["inputs_json"])["owed"] for r in E.c.execute(
        "SELECT inputs_json FROM hrm_pay_run_emps WHERE run_id=? AND employee_id IN (?,?,?,?)", (rid, *m.ids.values())).fetchall()))
    m.lock(rid)
    check("... and the settlement has nothing to take back", set(m.overpaid().values()) == {0}, m.overpaid())

    m = Month(E, "2025-11")
    m.open("settlement"), m.close()
    rid = m.calc()
    right("exits open at the close", m, rid)
    from app.hrm.exit import services as X
    with E.app.test_request_context():
        errs = {X.cancel(E.U("tj.pers"), xid, "Demo: they stay") for xid, _ix in m.exits.values()}
    check("exits withdrawn", errs == {None}, errs)
    right("... they stay: the whole leave counts, once", m, m.calc(rid), WHOLE)
    m.lock(rid)


def s_after_lock(E):
    """The exit is entered after a run that paid the whole month was locked."""
    m = Month(E, "2026-04")
    m.close()
    rid = m.calc()
    check("nobody knew: the run pays the whole month", m.lines(rid) == WHOLE, m.lines(rid))
    m.lock(rid)
    # paid: 30 - 16 - 1 = 13 days, 30 - 7 = 23, 30 - 13/4 = 26.75, 30 - 2 = 28; owed (the table): 8, 15, 13, 14
    want = {"UNP": D("1000.00"), "LAT": D("1600.00"), "SIC": D("2750.00"), "HAL": D("2800.00")}
    check("the settlement takes back only what was really paid after the last day", m.overpaid() == want, m.overpaid())
    m.open()
    got = {who: next((D(ln["amount"]) for ln in json.loads(exit_row(E, x)["settlement_json"])["lines"]
                      if ln["code"] == "overpaid_after_lwd"), None) for who, (x, _i) in m.exits.items()}
    check("... on the settlement sheet", got == {w: -v for w, v in want.items()}, got)
    m.complete()
    check("... the same after the leave was cut at completion", m.overpaid() == want, m.overpaid())

    # a sick leave the company does not pay is unpaid leave: 13 days docked, 17 paid, 15 - 8 = 7 owed
    E.c.execute("UPDATE hrm_leave_types SET is_paid=0 WHERE code='sick'")
    E.c.commit()
    m = Month(E, "2026-06")
    m.close()
    rid = m.calc()
    m.lock(rid)
    check("unpaid sick leave after the lock: 10 days", m.lines(rid)["SIC"] == {"UNPAID": 2600} and m.overpaid()["SIC"] == D("2000.00"),
          (m.lines(rid)["SIC"], m.overpaid()["SIC"]))
    m.open(), m.complete()
    m = Month(E, "2026-09")
    m.close(), m.open(), m.complete()
    rid = m.calc()
    check("... before the run: 8 days", m.lines(rid)["SIC"] == {"PRORATION": 3000, "UNPAID": 1600}, m.lines(rid)["SIC"])
    m.lock(rid)


def s_carried(E):
    """12 penalty days in the exit month: 5 executed there, 7 carried; the next month executed 5 of them and
    carried 2. Its pay is taken back whole, so 7 days are owed: 1400.00, never 9."""
    from app.hrm.exit import pay_items as PI
    eid, _ = person(E)
    rows = [E.c.execute("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, status) VALUES (?,?,?,?,'approved')",
                        (eid, p, kind, d)).lastrowid for p, kind, d in (
        ("2026-10", "executed", "5"), ("2026-10", "carried", "7"), ("2026-11", "executed", "5"), ("2026-11", "carried", "2"))]
    E.c.commit()
    xid, ix = open_exit(E, eid, lwd="2026-10-25")
    got = [(i["src_id"], i["days"], i["amount"]) for i in PI.still_open(E.c, exit_row(E, xid))]
    check("carried penalty days are listed once, as the exit month left them", got == [(rows[1], "7", D("-1400.00"))], got)
    E.client("tj.fin").post(f"/hr/exits/{xid}/items", data={"_csrf": "tok", "src": "pen", "src_id": rows[1], "do": "add"})
    PI.close(E.c, exit_row(E, xid), E.U("tj.pay"))
    st = [E.one("SELECT status FROM hrm_penalty_ledger WHERE id=?", (i,))["status"] for i in rows]
    check("... and closed with what later months carried of them", st == ["approved", "void", "approved", "void"], st)


if __name__ == "__main__":
    sys.exit(run())

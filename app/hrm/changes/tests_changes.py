"""P2.4 job change: pay parts, months already paid, correcting, withdrawing, signature, managers.

    python -m app.hrm.changes.tests_changes        (scenario(app) also runs on PostgreSQL)

Synthetic demo data only.
"""
import json
from datetime import timedelta
from decimal import Decimal as D

from app.hrm.comp.tests_comp import FAIL, check, clients, make_app, roster


def scenario(app):
    from app.db import get_db
    from app.hrm import contracts as k, workflow as wf
    from app.hrm.changes import services as CH
    from app.hrm.core import services as S
    from app.hrm.payroll import runs
    c = get_db()
    emp, uid = roster(c, {
        "CG-M": (None, "20000", None, "2020-01-01", True), "CG-M2": (None, "20000", "CG-M", "2020-01-01", True),
        "CG-1": (None, "9000", "CG-M", "2020-01-01", True), "CG-2": (None, "8000", "CG-M", "2020-01-01", True),
        "CG-3": (None, None, "CG-M", "2020-01-01", True),
    }, {"cg.pers": ("hr_personnel", None), "cg.pers2": ("hr_personnel", None), "cg.ed": ("hr_personnel", None), "cg.pay": ("hr_personnel", None),
        "cg.hrm": ("hr_manager", None), "cg.fm": ("factory_manager", None), "cg.mgr": ("normal_user", "CG-M"),
        "cg.m2": ("normal_user", "CG-M2"), "cg.e1": ("normal_user", "CG-1"), "cg.plain": ("normal_user", None)})
    # one HR person who may both raise a change and see pay amounts (an extra right on the user)
    c.execute("UPDATE users SET extra_perms=? WHERE username='cg.pay'", ('["hrm_pay_amounts_view"]',))
    c.execute("DELETE FROM hrm_settings WHERE key='p24_fm_threshold_pct'")
    c.execute("INSERT INTO hrm_settings (key, value) VALUES ('p24_fm_threshold_pct', '10')")
    c.commit()
    cl = clients(app, uid)

    def U(n):
        return dict(c.execute("SELECT * FROM users WHERE username=?", (n,)).fetchone())

    def one(sql, *a):
        r = c.execute(sql, a).fetchone()
        return dict(r) if r else None

    def ch(cid):
        return one("SELECT * FROM hrm_changes WHERE id=?", cid)

    def mk(un, code, kind="salary", **f):
        return CH.create(U(un), {"employee_id": emp[code], "kind": kind, "reason": "demo",
                                 "effective_date": S.today().isoformat(), **f})

    def act(un, cid, step, decision="approve", reason=None):
        t = one("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key=? AND status='open'",
                ch(cid)["wf_instance_id"], step)
        return wf.act(t["id"], U(un), decision, reason) if t else {"ok": False, "error": "no task"}

    def steps(cid):
        return [r["step_key"] for r in c.execute("SELECT step_key FROM hrm_wf_tasks WHERE instance_id=? AND "
                                                 "status='open'", (ch(cid)["wf_instance_id"],)).fetchall()]

    def post(un, url, **f):
        return cl[un].post(url, data={"_csrf": "tok", **f}).status_code

    def bells(un, title):
        return [dict(r) for r in c.execute("SELECT * FROM notifications WHERE target_user=? AND title=? ORDER BY id",
                                           (un, title)).fetchall()]

    print("\n== the allowance names ==")
    url = "/hr/changes/allowances"
    check("allowance names: HR personnel, a manager and a plain user are refused",
          {post(u, url, code="cg_transport", name_en="x", name_ar="x") for u in ("cg.pers", "cg.mgr", "cg.plain")} == {403}
          and not k.allowances(c).get("cg_transport"))
    post("cg.hrm", url, code="cg_transport", name_en="Demo transport", name_ar="بدل انتقال تجريبي")
    post("cg.hrm", url, code="basic", name_en="x", name_ar="x")
    post("cg.hrm", url, code="Two words", name_en="x", name_ar="x")
    a = k.allowances(c)
    check("allowance names: HR manager adds one; a reserved or bad code is refused",
          a["cg_transport"]["active"] == 1 and "basic" not in a and not any(" " in x for x in a), a)
    check("allowance names page renders", b"cg_transport" in cl["cg.hrm"].get(url).data)

    print("\n== the pay parts ==")
    k.set_salary(c, emp["CG-1"], "cg_transport", "900", "2020-01-01")
    k.set_salary(c, emp["CG-1"], "insurance_wage", "4000", "2020-01-01")
    c.commit()
    check("an amount needs pay-amount access, allowance and insurance wage included",
          {mk("cg.pers", "CG-1", **{f: "500"})[1] for f in ("new_basic", "alw_cg_transport", "new_insurance_wage")}
          == {"hrm.chg.err.amount_perm"})
    check("typed garbage is an error, never ignored", mk("cg.pay", "CG-1", alw_cg_transport="abc")[1] == "hrm.chg.err.bad_amount"
          and mk("cg.pay", "CG-1", new_basic="-5")[1] == "hrm.chg.err.amount"
          and mk("cg.pay", "CG-1", alw_cg_transport="-5")[1] == "hrm.chg.err.bad_amount"
          and mk("cg.pers", "CG-1", pct="abc")[1] == "hrm.chg.err.bad_amount")
    check("the same amounts again are no change", mk("cg.pay", "CG-1", new_basic="9000", alw_cg_transport="900")[1]
          == "hrm.chg.err.salary_required")
    check("no basic on file: a raise cannot be measured", mk("cg.pay", "CG-3", alw_cg_transport="500")[1] == "hrm.chg.err.no_salary")
    cid, err = mk("cg.pay", "CG-2", alw_cg_transport="2000")
    x = ch(cid)
    check("an allowance-only raise is measured on the whole pay (2000 on 8000 = 25%)",
          not err and x["change_pct"] == "25.00" and x["amount_delta"] == "2000.00", (err, x))
    act("cg.pers", cid, "eligibility")
    act("cg.hrm", cid, "hr_manager")
    check("...so it reaches the Factory Manager", steps(cid) == ["factory_manager"], steps(cid))

    print("\n== the Factory Manager signs ==")
    res = act("cg.fm", cid, "factory_manager")
    check("without a saved signature the approval is refused and the step stays open",
          res.get("error") == "hrm.pay.err.signature_required" and steps(cid) == ["factory_manager"], res)
    c.execute("UPDATE users SET sig_png='data:image/png;base64,demo' WHERE username='cg.fm'")
    c.commit()
    res = act("cg.fm", cid, "factory_manager")
    sig = one("SELECT sig_ref FROM hrm_wf_tasks WHERE instance_id=? AND step_key='factory_manager'", x["wf_instance_id"])
    check("with one it is approved and the signature reference is kept", res["ok"] and (sig["sig_ref"] or "").startswith("SIG-"), (res, sig))
    act("cg.pers", cid, "update_record")
    now = k.salary_on(c, emp["CG-2"], S.today())
    check("the allowance is written from the effective date, the basic untouched",
          now["cg_transport"]["amount"] == D("2000.00") and now["basic"]["amount"] == D("8000.00"), now)

    print("\n== sent back, corrected ==")
    day = (S.today() + timedelta(days=20)).isoformat()
    cid, _ = mk("cg.mgr", "CG-1", pct="20")
    iid = ch(cid)["wf_instance_id"]
    act("cg.pers", cid, "eligibility")
    act("cg.hrm", cid, "hr_manager", "reject", "8 percent, from next month")
    b = bells("cg.mgr", "Job change sent back")
    check("the requester hears who, what, from when and why, with a link to it", len(b) == 1 and "CG-1" in b[0]["message"]
          and "8 percent, from next month" in b[0]["message"] and b[0]["link"] == f"/hr/changes/{cid}", b)
    check("a plain user, the employee and the HR manager cannot correct it",
          {CH.amend(U(u), cid, {"effective_date": day, "pct": "1"}) for u in ("cg.plain", "cg.e1", "cg.hrm")} == {"hrm.chg.err.amend"})
    check("the requester sees the correction form", b"/edit" in cl["cg.mgr"].get(f"/hr/changes/{cid}").data)
    post("cg.mgr", f"/hr/changes/{cid}/edit", effective_date=day, pct="8", reason="as agreed")
    x = ch(cid)
    ctx = json.loads(one("SELECT context_json FROM hrm_wf_instances WHERE id=?", iid)["context_json"])
    check("the correction changes amount, percent, date and the approval route",
          x["effective_date"] == day and x["change_pct"] == "8.00" and json.loads(x["to_json"])["salary"] == {"basic": "9720.00"}
          and D(ctx["change_pct"]) == 8 and x["reason"] == "as agreed", (x, ctx))
    log = one("SELECT * FROM hrm_wf_log WHERE instance_id=? AND action='change_edit'", iid)
    check("the history keeps old and new, without amounts", log and "20.00 → 8.00" in log["reason"] and day in log["reason"]
          and "9720" not in log["reason"], log)
    act("cg.pers", cid, "eligibility")
    check("after the eligibility step it can no longer be corrected",
          CH.amend(U("cg.mgr"), cid, {"effective_date": day, "pct": "1"}) == "hrm.chg.err.amend")
    act("cg.hrm", cid, "hr_manager", "reject", "again")
    check("HR personnel holding the step may correct it too, a blank box keeps what was asked",
          CH.amend(U("cg.ed"), cid, {"effective_date": S.today().isoformat()}) is None
          and ch(cid)["change_pct"] == "8.00" and ch(cid)["reason"] == "as agreed", ch(cid))
    c.execute("UPDATE users SET role='hr_manager' WHERE username='cg.ed'")
    c.commit()
    act("cg.pers2", cid, "eligibility")
    check("whoever corrected it cannot approve it", act("cg.ed", cid, "hr_manager").get("error") == "hrm.chg.err.editor")
    c.execute("UPDATE users SET role='hr_personnel' WHERE username='cg.ed'")
    c.commit()

    print("\n== withdrawn ==")
    check("a stranger, the employee and HR personnel cannot withdraw it",
          {CH.withdraw(U(u), cid, "x") for u in ("cg.plain", "cg.e1", "cg.pers")} == {"hrm.chg.err.withdraw"})
    check("a reason is required", CH.withdraw(U("cg.mgr"), cid, " ") == "hrm.chg.err.withdraw_reason")
    post("cg.mgr", f"/hr/changes/{cid}/cancel", reason="not now")
    check("the requester withdraws it at any step: no open task is left", ch(cid)["status"] == "cancelled" and not steps(cid)
          and one("SELECT status FROM hrm_wf_instances WHERE id=?", iid)["status"] == "cancelled", ch(cid))
    check("a withdrawn request is not withdrawn twice", CH.withdraw(U("cg.mgr"), cid, "x") == "hrm.chg.err.withdraw")
    cid, err = mk("cg.mgr", "CG-1", pct="5")
    check("a new request can be raised at once", not err, err)
    check("the HR manager withdraws it and the requester is told", CH.withdraw(U("cg.hrm"), cid, "budget frozen") is None
          and ch(cid)["status"] == "cancelled" and "budget frozen" in bells("cg.mgr", "Job change withdrawn")[0]["message"])
    cid, _ = mk("cg.mgr", "CG-1", pct="5")
    act("cg.pers", cid, "eligibility", "reject", "too early")
    b = [dict(r) for r in c.execute("SELECT title, message FROM notifications WHERE target_user='cg.mgr' AND ext_key=?",
                                    (f"hrm:end:{ch(cid)['wf_instance_id']}:cg.mgr",)).fetchall()]
    check("a final refusal sends one bell, with the case and the reason", len(b) == 1 and b[0]["title"] == "Job change rejected"
          and "CG-1" in b[0]["message"] and "too early" in b[0]["message"], b)
    real = wf.start
    wf.start = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("demo"))
    try:
        mk("cg.mgr", "CG-1", pct="5")
        failed = False
    except RuntimeError:
        failed = True
    finally:
        wf.start = real
    check("a request that could not start leaves nothing behind that blocks the next one", failed and not one(
        "SELECT id FROM hrm_changes WHERE employee_id=? AND status='in_review'", emp["CG-1"]))

    print("\n== a new manager ==")
    check("a circle of managers is refused, directly or through others",
          {mk("cg.pers", "CG-M", "transfer", manager_employee_id=emp[m])[1] for m in ("CG-M2", "CG-1")} == {"hrm.chg.err.circle"})
    c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["CG-1"], emp["CG-2"]))
    c.commit()
    cid, _ = mk("cg.pers", "CG-1", "transfer", manager_employee_id=emp["CG-M2"])
    moved = []
    had = getattr(wf, "reassign_tasks", None)
    wf.reassign_tasks = lambda conn, was, reason, actor, to_user_id=None, to_role="hr_manager", employee_id=None: \
        moved.append((was, to_user_id, employee_id))
    try:
        for un, s in (("cg.pers2", "eligibility"), ("cg.hrm", "hr_manager"), ("cg.pers2", "update_record")):
            res = act(un, cid, s)
    finally:
        wf.reassign_tasks = had
        if not had:
            del wf.reassign_tasks
    check("the transfer moves the employee and hands the old manager's open tasks over", res["ok"]
          and moved == [(uid["cg.mgr"], uid["cg.m2"], emp["CG-1"])]
          and one("SELECT manager_employee_id AS m FROM prob_employees WHERE id=?", emp["CG-1"])["m"] == emp["CG-M2"], (res, moved))
    check("the new manager is told", len(bells("cg.m2", "New team member")) == 1)
    b = bells("cg.e1", "Job change approved")
    check("the employee's bell opens the letter they may read", b and b[-1]["link"].endswith("/letter.pdf")
          and cl["cg.e1"].get(b[-1]["link"]).data[:4] == b"%PDF", b)
    cid, _ = mk("cg.pers", "CG-M2", "transfer", manager_employee_id=emp["CG-2"])
    check("...the circle check follows the new chain (CG-2 -> CG-1 -> CG-M2)", cid is None)

    print("\n== a raise that starts in months already paid ==")
    p0 = runs.add_months(S.today().isoformat()[:7], -3)
    p1, p2 = runs.add_months(p0, 1), runs.add_months(p0, 2)
    for i, p in enumerate((p0, p1)):
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES (?,'open')", (p,))
        c.execute("INSERT INTO hrm_att_periods (period, status) VALUES (?,'closed')", (p,))
        c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, "
                  "penalties_days, sick_days, late_minutes, ot_minutes_json, created_at) VALUES (?,?,'22',?,'0',?,?,?,?,'2026-01-01')",
                  (emp["CG-1"], p, "0" if i else "2", "0" if i else "1", "0" if i else "2", 0 if i else 45,
                   "{}" if i else '{"night": 120, "day": 300}'))
    c.commit()
    admin = {"id": uid["cg.plain"], "username": "cg.run", "role": "super_admin", "extra_perms": None}
    TAXED = ("EMP_SI", "TAX", "INCOME_TAX", "MARTYRS")

    def run(p):
        c.execute("UPDATE hrm_pay_periods SET status='open' WHERE period=?", (p,))
        c.execute("UPDATE hrm_pay_runs SET status='cancelled' WHERE period=?", (p,))
        c.commit()
        rid, e = runs.create_run(p, admin)
        assert rid, e
        c.execute("UPDATE hrm_pay_runs SET status='locked' WHERE id=?", (rid,))
        c.execute("UPDATE hrm_pay_periods SET status='locked' WHERE period=?", (p,))
        c.commit()
        ls = c.execute("SELECT * FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND counts_to_net=1",
                       (rid, emp["CG-1"])).fetchall()
        known = {r["code"] for r in ls}
        return sum(D(r["amount"]) * (-1 if r["category"] == "DEDUCTION" else 1) for r in ls
                   if r["code"] not in TAXED), known
    old = {p: run(p) for p in (p0, p1)}
    cid, err = mk("cg.pay", "CG-1", effective_date=p0 + "-11", new_basic="9900", alw_cg_transport="1500", new_insurance_wage="5000")
    check("one form: basic, allowance and insurance wage from one date", not err and
          json.loads(ch(cid)["to_json"])["salary"] == {"basic": "9900.00", "cg_transport": "1500.00", "insurance_wage": "5000.00"}, err)
    seen = CH.detail(U("cg.hrm"), cid)["arrears"]
    html = cl["cg.hrm"].get(f"/hr/changes/{cid}").get_data(as_text=True)
    low = cl["cg.pers"].get(f"/hr/changes/{cid}").get_data(as_text=True)
    check("the approver sees each paid month and its difference beforehand; HR personnel see no amount",
          [s["period"] for s in seen] == [p0, p1] and str(seen[1]["amount"]) in html
          and str(seen[1]["amount"]) not in low and p1 in low, seen)
    check("a full month costs the full difference: 900 + 600", seen[1]["amount"] == D("1500.00"), seen)
    act("cg.pers", cid, "eligibility")
    act("cg.hrm", cid, "hr_manager")
    act("cg.fm", cid, "factory_manager")
    res = act("cg.pers", cid, "update_record")
    check("no later month is open: nothing is written, the error says what to do", res.get("error") == "hrm.chg.err.no_open_period"
          and k.salary_on(c, emp["CG-1"], S.today())["basic"]["amount"] == D("9000.00") and steps(cid) == ["update_record"], res)
    c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES (?,'open')", (p2,))
    c.commit()
    res = act("cg.pers", cid, "update_record")
    adj = [dict(r) for r in c.execute("SELECT * FROM hrm_pay_adjustments WHERE evidence=? ORDER BY origin_period",
                                      (f"change:{cid}",)).fetchall()]
    check("applied: one PENDING adjustment per paid month, paid in the open month, as shown to the approvers",
          res["ok"] and [(x["origin_period"], x["target_period"], x["status"], x["category"], D(x["amount"])) for x in adj]
          == [(s["period"], p2, "pending", "EARNING", s["amount"]) for s in seen], (res, adj))
    check("the decided change still lists them", len(CH.detail(U("cg.hrm"), cid)["arrears"]) == 2
          and cl["cg.hrm"].get(f"/hr/changes/{cid}").status_code == 200)
    for p, x in zip((p0, p1), adj):          # the payroll engine itself is the judge
        new, codes = run(p)
        check(f"{p}: the difference is what payroll would have paid at the new pay (within rounding)",
              abs(new - old[p][0] - D(x["amount"])) <= D("0.10"), (new, old[p][0], x["amount"], codes))
    cid, err = mk("cg.pay", "CG-1", effective_date=p1 + "-01", new_basic="9000")
    d = CH.arrears(c, emp["CG-1"], p1 + "-01", json.loads(ch(cid)["to_json"])["salary"])
    check("a cut from a paid month is a deduction of the difference", [x["amount"] for x in d] == [D("-900.00")], d)
    CH.withdraw(U("cg.pay"), cid, "demo")
    c.execute("DELETE FROM hrm_settings WHERE key='p24_backdate_days'")
    c.execute("INSERT INTO hrm_settings (key, value) VALUES ('p24_backdate_days', '30')")
    c.commit()
    check("the limit HR may set on backdating holds", mk("cg.pay", "CG-1", effective_date=p0 + "-11", new_basic="9500")[1]
          == "hrm.chg.err.too_old")
    c.execute("UPDATE hrm_settings SET value='' WHERE key='p24_backdate_days'")
    c.commit()
    print("\n== two future moves, and a new manager who leaves first ==")
    c.execute("INSERT INTO hrm_departments (name_en, code, active) VALUES ('Demo Future','CGF',1)")
    dep = one("SELECT id FROM hrm_departments WHERE code='CGF'")["id"]
    for n in ("CG-7", "CG-8", "CG-9"):
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date, employment_status, "
                  "manager_employee_id) VALUES (?,?,1,0,'2020-01-01','active',?)", (n, "Demo " + n, emp["CG-M"] if n != "CG-9" else None))
        emp[n] = one("SELECT id FROM prob_employees WHERE employee_code=?", n)["id"]
    c.commit()

    def approved(code, day, to):
        c.execute("INSERT INTO hrm_changes (employee_id, kind, status, effective_date, to_json, requested_by) VALUES (?,'transfer',"
                  "'in_review',?,?,'cg.pers')", (emp[code], day, json.dumps(to)))
        i = one("SELECT MAX(id) AS id FROM hrm_changes")["id"]
        err_ = CH.apply_change(c, ch(i), U("cg.pers"))
        c.commit()
        return i, err_

    def rows_of(code):
        return [(r["valid_from"], r["valid_to"], r["dept_id"], r["manager_employee_id"]) for r in c.execute(
            "SELECT * FROM hrm_assignments WHERE employee_id=? ORDER BY valid_from, id", (emp[code],)).fetchall()]
    d1, d2 = ((S.today() + timedelta(days=n)).isoformat() for n in (30, 60))
    late, _ = approved("CG-7", d2, {"dept_id": dep})
    early, _ = approved("CG-7", d1, {"manager_employee_id": emp["CG-9"]})
    check("the later transfer keeps its date and takes the manager of the earlier one", rows_of("CG-7") ==
          [(d1, (S.today() + timedelta(days=59)).isoformat(), None, emp["CG-9"]), (d2, None, dep, emp["CG-9"])], rows_of("CG-7"))
    third, _ = approved("CG-7", (S.today() + timedelta(days=90)).isoformat(), {"dept_id": None})
    check("a third one starts from what the first two leave", rows_of("CG-7")[-1][3] == emp["CG-9"], rows_of("CG-7"))
    c.execute("UPDATE prob_employees SET employment_status='exited', active=0 WHERE id=?", (emp["CG-9"],))
    c.execute("UPDATE hrm_changes SET effective_date=? WHERE id=?", (S.today().isoformat(), early))
    c.execute("UPDATE hrm_assignments SET valid_from=? WHERE employee_id=? AND valid_from=?", (S.today().isoformat(), emp["CG-7"], d1))
    c.commit()
    CH.apply_due(c)
    c.commit()
    check("the new manager left before the day: the present one stays, on the file and in the history",
          one("SELECT manager_employee_id AS m FROM prob_employees WHERE id=?", emp["CG-7"])["m"] == emp["CG-M"]
          and {r[3] for r in rows_of("CG-7")} == {emp["CG-M"]} and ch(early)["status"] == "applied", rows_of("CG-7"))
    check("...HR hears of it once, with the change", [b["link"] for b in bells("cg.pers", "New manager has left")]
          == [f"/hr/changes/{early}"])
    from app.hrm.bell_text import localise
    b = bells("cg.pers", "New manager has left")[0]
    check("...in Arabic and Turkish too", all(localise(b["title"], b["message"], x) != (b["title"], b["message"])
                                              and "present manager" not in localise(b["title"], b["message"], x)[1] for x in ("ar", "tr")))
    now_, _ = approved("CG-8", S.today().isoformat(), {"manager_employee_id": emp["CG-9"], "dept_id": dep})
    e8 = one("SELECT dept_id, manager_employee_id FROM prob_employees WHERE id=?", emp["CG-8"])
    check("the last approval comes after he left: the rest of the change is applied, the manager is not",
          (e8["dept_id"], e8["manager_employee_id"]) == (dep, emp["CG-M"]) and rows_of("CG-8")[-1][3] == emp["CG-M"], e8)

    # ---- an older day approved after a newer one (both already in force) --------------------------------------------
    c.execute("INSERT INTO hrm_departments (name_en, code, active) VALUES ('Demo Finishing', 'CGX', 1)")
    fin = one("SELECT id FROM hrm_departments WHERE code='CGX'")["id"]
    c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, employment_status) "
              "VALUES ('CG-10', 'Demo CG-10', 'Demo', 1, 0, 'active')")
    emp["CG-10"] = one("SELECT id FROM prob_employees WHERE employee_code='CG-10'")["id"]
    c.commit()
    d10, d20 = ((S.today() - timedelta(days=n)).isoformat() for n in (10, 20))
    approved("CG-10", d10, {"dept_id": dep})
    approved("CG-10", d20, {"dept_id": fin, "manager_employee_id": emp["CG-M"]})
    m10 = one("SELECT dept_id, manager_employee_id FROM prob_employees WHERE id=?", emp["CG-10"])
    check("the file keeps the department of the newer date, and takes the manager only the older one set",
          (m10["dept_id"], m10["manager_employee_id"]) == (dep, emp["CG-M"]), m10)
    check("the history shows both, the newer one last", [r[2:] for r in rows_of("CG-10")] == [(fin, emp["CG-M"]), (dep, emp["CG-M"])],
          rows_of("CG-10"))

    for p in ("/hr/changes?status=cancelled", f"/hr/changes/new?employee_id={emp['CG-1']}"):
        check(f"page renders: {p[:24]}", cl["cg.pay"].get(p).status_code == 200)
    c.close()


def run():
    app = make_app("hrmchg_")
    with app.app_context():
        scenario(app)
    print(f"\n{len(FAIL)} failed" if FAIL else "\nall passed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(run())

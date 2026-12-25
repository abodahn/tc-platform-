"""HR lane J — payroll pay-group scoping (a payroll user limited to some pay groups).

Runs as a section of `python -m app.hrm.core.tests_lane_j`; synthetic data only.
"""


def section(E, check):
    from app.hrm.payroll import runs, scope_j as SC
    c, emp, uid = E.c, E.emp, E.uid
    hrm, pay, pm = E.client("tj.hrm"), E.client("tj.pay"), E.client("tj.pm")
    c.execute("UPDATE prob_employees SET pay_group='Cash' WHERE id=?", (emp["TJ-1"],))
    c.execute("UPDATE prob_employees SET pay_group='bank' WHERE id=?", (emp["TJ-2"],))
    c.execute("INSERT INTO hrm_pay_periods (period, status, created_at) VALUES ('2026-11', 'open', '2026-11-01')")
    c.execute("INSERT INTO hrm_pay_runs (period, version, status, created_at) VALUES ('2026-11', 1, 'draft', '2026-11-28')")
    run_id = E.one("SELECT id FROM hrm_pay_runs WHERE period='2026-11'")["id"]
    for code in ("TJ-1", "TJ-2"):
        c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, employee_code, gross, net) VALUES (?,?,?,?,?)",
                  (run_id, emp[code], code, "3000.00", "2800.00"))
        c.execute("INSERT INTO hrm_payslips (run_id, employee_id, period, net, verify_ref, issued_by, issued_at) "
                  "VALUES (?,?,?,?,?,?,?)", (run_id, emp[code], "2026-11", "2800.00", "V-" + code, "t", "2026-11-28"))
    c.commit()
    html = pay.get(f"/hr/payroll/runs/{run_id}").get_data(as_text=True)
    check("J7 scope: a run page with its buttons for the whole-company maker", f"/runs/{run_id}/recalc" in html)
    slip1 = E.one("SELECT id FROM hrm_payslips WHERE employee_id=? AND period='2026-11'", (emp["TJ-1"],))["id"]

    check("J7 scope: nobody is scoped by default", SC.groups(c, E.U("tj.pay")) is None
          and len(runs.run_employees(c, run_id, scope=SC.sql(c, E.U("tj.pay")))) == 2)
    check("J7 scope admin: a payroll user cannot open it", pay.get("/hr/payroll/scopes").status_code == 403)
    r = pay.post("/hr/payroll/scopes", data={"_csrf": "tok", "user_id": str(uid["tj.pay"]), "pay_group": "cash"})
    check("J7 scope admin: ...nor widen / set their own", r.status_code == 403 and SC.groups(c, E.U("tj.pay")) is None)
    hrm.post("/hr/payroll/scopes", data={"_csrf": "tok", "user_id": str(uid["tj.hrm"]), "pay_group": "bank"})
    check("J7 scope admin: nobody edits their own scope", SC.groups(c, E.U("tj.hrm")) is None)
    hrm.post("/hr/payroll/scopes", data={"_csrf": "tok", "user_id": str(uid["tj.pay"]), "pay_group": "BANK"})
    check("J7 scope admin: HR limits the payroll maker to 'bank' (case-insensitive)", SC.groups(c, E.U("tj.pay")) == {"bank"})
    check("J7 scope admin: the change is audited",
          E.one("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_pay_scope_add'")["n"] == 1)

    rows = runs.run_employees(c, run_id, scope=SC.sql(c, E.U("tj.pay")))
    check("J7 scope: the run lists only my pay group", [r["employee_code"] for r in rows] == ["TJ-2"], rows)
    check("J7 scope: another group's calculation trace is a 404",
          pay.get(f"/hr/payroll/runs/{run_id}/emp/{emp['TJ-1']}").status_code == 404)
    check("J7 scope: my group's trace opens", pay.get(f"/hr/payroll/runs/{run_id}/emp/{emp['TJ-2']}").status_code == 200)
    html = pay.get(f"/hr/payroll/runs/{run_id}").get_data(as_text=True)
    check("J7 scope: the run page offers nothing that is refused", "TJ-2" in html and not any(
        f"/runs/{run_id}/{x}" in html for x in ("recalc", "cancel", "bank", "gl", "register.csv", "lock", "budget")))
    check("J7 scope: ...nor does the months page", "/payroll/runs/new" not in pay.get("/hr/payroll").get_data(as_text=True))
    html = pay.get("/hr/payroll/payslips?period=2026-11").get_data(as_text=True)
    check("J7 scope: payslip list shows my group only", "TJ-2" in html and "TJ-1" not in html)
    check("J7 scope: an unscoped user still sees every group",
          "TJ-1" in pm.get("/hr/payroll/payslips?period=2026-11").get_data(as_text=True))
    check("J7 scope: another group's payslip PDF is a 404", pay.get(f"/hr/payroll/payslips/{slip1}.pdf").status_code == 404)
    check("J7 scope: whole-run files are refused to a scoped user",
          pay.get(f"/hr/payroll/runs/{run_id}/register.csv").status_code == 403
          and pay.get(f"/hr/payroll/runs/{run_id}/bank").status_code == 403)
    check("J7 scope: ...but not to an unscoped one", pm.get(f"/hr/payroll/runs/{run_id}/register.csv").status_code != 403)
    n0 = E.one("SELECT COUNT(*) AS n FROM hrm_pay_adjustments")["n"]
    r = pay.post("/hr/payroll/adjustments", data={"_csrf": "tok", "employee_code": "TJ-1", "target_period": "2026-11",
                                                  "category": "other", "label": "x", "amount": "10", "reason": "x"})
    check("J7 scope: a POST for another group's employee is refused",
          r.status_code == 403 and E.one("SELECT COUNT(*) AS n FROM hrm_pay_adjustments")["n"] == n0, r.status_code)
    import io
    r = pay.post("/hr/payroll/inputs/upload", data={"_csrf": "tok", "period": "2026-11", "source": "production",
                                                    "file": (io.BytesIO(b"employee_code,prod_incentive\nTJ-1,100\n"), "x.csv")},
                 content_type="multipart/form-data")
    check("J7 scope: an input file with another group's employee is refused (nothing staged)",
          not E.one("SELECT 1 AS x FROM hrm_pay_inputs WHERE employee_id=?", (emp["TJ-1"],)), r.status_code)
    c.execute("INSERT INTO hrm_pay_batches (period, source, idempotency_key, status, created_at) VALUES ('2026-11', 'other', 'tj-k', 'staged', 'x')")
    bid = E.one("SELECT MAX(id) AS id FROM hrm_pay_batches")["id"]
    c.execute("INSERT INTO hrm_pay_inputs (batch_id, period, row_no, employee_code, employee_id, code, value, status) "
              "VALUES (?, '2026-11', 1, 'TJ-1', ?, 'prod_incentive', '100.00', 'ok')", (bid, emp["TJ-1"]))
    c.commit()
    check("J7 scope: another group's input batch cannot be opened", pay.get(f"/hr/payroll/inputs/{bid}").status_code == 403)
    check("J7 scope: a run-wide action on a run with other groups is refused",
          pay.post(f"/hr/payroll/runs/{run_id}/recalc", data={"_csrf": "tok"}).status_code == 403)
    sid = E.one("SELECT id FROM hrm_pay_group_scopes WHERE user_id=?", (uid["tj.pay"],))["id"]
    hrm.post("/hr/payroll/scopes", data={"_csrf": "tok", "remove": str(sid)})
    check("J7 scope: removing the line restores full access",
          SC.groups(c, E.U("tj.pay")) is None and pay.get(f"/hr/payroll/runs/{run_id}/emp/{emp['TJ-1']}").status_code == 200)
    check("J7 page renders: /hr/payroll/scopes", hrm.get("/hr/payroll/scopes").status_code == 200)
    from app.hrm.payroll.constants import OT_CATEGORIES
    check("J7 payroll maps the attendance engine's OT categories (no Critical OT-CATEGORY)",
          all(OT_CATEGORIES.get(x) for x in ("ordinary", "night", "rest_day", "public_holiday")))

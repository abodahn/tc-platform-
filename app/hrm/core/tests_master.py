"""HR core: two-person checks on pay data, agreed salary, rehire, import by a second person, data quality,
custody, document types, readiness.

    python -m app.hrm.core.tests_master

Throw-away SQLite DB, synthetic demo data only."""
import io
import sys
from datetime import timedelta
from decimal import Decimal

from app.hrm.core.tests_core import FAIL, _app, check


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        _run(app)
    print("\n" + ("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
    return 0 if not FAIL else 1


def _run(app):
    from werkzeug.datastructures import FileStorage
    from app.db import get_db
    from app.hrm import contracts as k, services as p0, workflow as wf
    from app.hrm.admin import services as AD
    from app.hrm.core import confirm as CF, importer as imp, pii, profile_ext as PX, readiness, services as S
    c = get_db()

    def one(sql, args=()):
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None
    c.execute("INSERT INTO hrm_departments (name_en, code, active) VALUES ('Demo Sewing','DSW',1)")
    dept = one("SELECT id FROM hrm_departments WHERE code='DSW'")["id"]
    uid = {}
    for un, role in (("m.hrm", "hr_manager"), ("m.hrm2", "hr_manager"), ("m.pers", "hr_personnel"), ("m.pay", "payroll_manager"),
                     ("m.fm", "factory_manager"), ("m.admin", "hr_admin"), ("m.e1", "normal_user"), ("m.maker", "payroll_maker")):
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES (?, 'x', ?, ?, 1, "
                  "'2026-01-01')", (un, un, role))
        uid[un] = one("SELECT id FROM users WHERE username=?", (un,))["id"]
    today = S.today()
    emp = {}
    for code, mgr in (("M-1", None), ("M-2", "M-1"), ("M-3", "M-2"), ("M-PAY", None)):
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, department, hire_date, joining_date, birth_date, "
                  "manager_employee_id, employment_status, active, is_deleted) VALUES (?,?,?,'Demo Sewing','2020-01-15','2020-01-15',"
                  "'1990-05-05',?, 'active', 1, 0)", (code, "Demo " + code, dept, emp.get(mgr)))
        emp[code] = one("SELECT id FROM prob_employees WHERE employee_code=?", (code,))["id"]
    c.commit()

    def U(n):
        return dict(c.execute("SELECT * FROM users WHERE username=?", (n,)).fetchone())

    def client(n):
        cli = app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
        return cli

    def audit(action):
        return " | ".join(r["detail"] for r in c.execute("SELECT detail FROM audit_logs WHERE action=? ORDER BY id", (action,)))

    def bells(user, title):
        return one("SELECT COUNT(*) AS n FROM notifications WHERE target_user=? AND title=?", (user, title))["n"]
    p0.link_user(emp["M-1"], uid["m.e1"], U("m.admin"))
    p0.link_user(emp["M-PAY"], uid["m.pay"], U("m.admin"))
    pay, hrm, e1 = client("m.pay"), client("m.hrm"), client("m.e1")

    # ---- payment account: a second person, the employee told twice -------------------------------
    now = today.isoformat()
    S.add_bank(emp["M-1"], {"channel": "bank", "account": "1111222233334444"}, U("m.pers"))
    CF.decide_bank(CF.bank_waiting(c, emp["M-1"])["id"], True, U("m.pay"))
    S.add_bank(emp["M-1"], {"channel": "bank", "account": "9999888877776666", "valid_from": "2026-01-01"}, U("m.hrm"))
    w = CF.bank_waiting(c, emp["M-1"])
    check("bank: payroll keeps the old account while the new one waits", CF.current_bank(c, emp["M-1"])["account_last4"] == "4444")
    check("bank: the one who typed it cannot confirm it", CF.decide_bank(w["id"], True, U("m.hrm")) == "hrm.core.err.second_person")
    check("bank: personnel without pay access cannot confirm", CF.decide_bank(w["id"], True, U("m.pers")) == "hrm.core.err.forbidden")
    r = pay.get("/hr/confirmations").get_data(as_text=True)
    check("bank: payroll sees it masked on the second-person page", "6666" in r and "9999888877776666" not in r)
    r = pay.post(f"/hr/confirmations/bank/{w['id']}", data={"_csrf": "tok", "decision": "confirm"})
    cur = CF.current_bank(c, emp["M-1"])
    check("bank: confirmed by payroll it is the account from today, not from the back date",
          cur["account_last4"] == "6666" and cur["valid_from"] == now, cur)
    check("bank: decided once only", CF.decide_bank(w["id"], False, U("m.pay")) == "hrm.core.err.decided")
    check("bank: the employee is told at both moments", bells("m.e1", "Your payment account is being changed") == 2
          and bells("m.e1", "Your payment account was changed") == 2)
    a = audit("hrm_bank_request") + audit("hrm_bank_confirm")
    check("bank: audit has the masked old and new digits only", "4444 -> bank ••6666" in a and "88887777" not in a, a)
    S.add_bank(emp["M-PAY"], {"channel": "cash"}, U("m.pers"))
    w = CF.bank_waiting(c, emp["M-PAY"])
    check("bank: nobody confirms their own account", CF.decide_bank(w["id"], True, U("m.pay")) == "hrm.core.err.self_edit")
    check("bank: a normal user cannot reach the confirm route",
          e1.post(f"/hr/confirmations/bank/{w['id']}", data={"_csrf": "tok", "decision": "confirm"}).status_code == 403)
    check("bank: the one who typed it may withdraw it", CF.decide_bank(w["id"], False, U("m.pers")) is None
          and CF.bank_waiting(c, emp["M-PAY"]) is None)

    # ---- raise threshold: both doors wait for the factory manager / CEO -----------------------------
    before = wf._settings().get("p24_fm_threshold_pct")
    cid, err = AD.propose(U("m.hrm"), "p24_fm_threshold_pct", "33", now, "demo")
    check("threshold: a change does not take effect by HR alone", err is None and wf._settings().get("p24_fm_threshold_pct") == before)
    check("threshold: payroll cannot confirm it", CF.decide_threshold(cid, True, U("m.pay")) == "hrm.core.err.forbidden")
    w_fm = CF.waiting(U("m.fm"))
    check("threshold: it is all the factory manager sees on the page, who sees no pay", w_fm["threshold"] and w_fm["n"] == 1 and not (w_fm["bank"] or w_fm["salary"] or w_fm["imports"]), w_fm)
    client("m.fm").post(f"/hr/confirmations/threshold/{cid}", data={"_csrf": "tok", "decision": "confirm"})
    check("threshold: the factory manager's yes makes it live", wf._settings()["p24_fm_threshold_pct"] == "33")

    # ---- agreed salary of the accepted offer -------------------------------------------------------
    c.execute("INSERT INTO hrm_offers (application_id, status, basic_salary, allowances, currency, employee_id, created_at) VALUES "
              "(1,'accepted','7000.00','500.00','EGP',?,?)", (emp["M-2"], now + " 08:00:00"))
    c.commit()
    f = S.employee_file(U("m.pers"), emp["M-2"])
    check("agreed salary: personnel see that it waits, not the amount", f["agreed"] and "basic" not in f["agreed"])
    check("agreed salary: personnel cannot confirm", CF.confirm_salary(emp["M-2"], U("m.pers")) == "hrm.core.err.forbidden")
    pay.post(f"/hr/confirmations/salary/{emp['M-2']}", data={"_csrf": "tok"})
    s = k.salary_on(c, emp["M-2"], now)
    check("agreed salary: payroll's yes writes basic + allowances from the hire date", s["basic"]["amount"] == Decimal("7000.00")
          and s["allowances"]["amount"] == Decimal("500.00")
          and one("SELECT source, valid_from FROM hrm_salaries WHERE employee_id=? AND component='basic'", (emp["M-2"],))
          ["valid_from"] == "2020-01-15", s)
    check("agreed salary: once only", CF.confirm_salary(emp["M-2"], U("m.pay")) == "hrm.core.err.decided"
          and "7000" not in audit("hrm_salary_agreed"))

    # ---- master data checks -------------------------------------------------------------------------
    check("manager loop refused", S.save_master(emp["M-1"], {"manager_employee_id": str(emp["M-3"])}, U("m.admin"))
          == "hrm.core.err.manager_loop")
    kid = today.replace(year=today.year - 15, day=1).isoformat()
    check("under-age refused on opening a file", S.open_file({"employee_code": "M-K", "employee_name": "Demo Kid", "birth_date": kid,
                                                              "hire_date": now, "dept_id": str(dept)}, U("m.pers"))[1]
          == "hrm.core.err.under_age")
    S.save_master(emp["M-3"], {"phone": "0100", "has_disability": "1", "disabled": "1", "disability_cert": "DC-77"}, U("m.pers"))
    a = audit("hrm_employee_update")
    check("master audit: old -> new, health data only 'changed'", "phone: - -> 0100" in a and "disabled: changed" in a
          and "DC-77" not in a, a)
    n = len(c.execute("SELECT id FROM audit_logs").fetchall())
    S.save_master(emp["M-3"], {"phone": "0100"}, U("m.pers"))
    check("saving without a change writes nothing", len(c.execute("SELECT id FROM audit_logs").fetchall()) == n)
    check("disability: hidden without sensitive access", "DC-77" not in client("m.admin").get(f"/hr/employees/{emp['M-3']}").get_data(as_text=True)
          and "DC-77" in client("m.pers").get(f"/hr/employees/{emp['M-3']}").get_data(as_text=True))
    c.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, employment_status, active, file_status, is_deleted, "
              "hire_date) VALUES ('NEW-00009','Demo Hire',?, 'draft', 0, 'open', 0, ?)", (dept, now))
    c.commit()
    ne = one("SELECT * FROM prob_employees WHERE employee_code='NEW-00009'")
    check("temporary NEW- code never leaves the master-data step",
          S._p21_check(c, dict(ne), "master_data") == "hrm.core.err.temp_code"
          and 'name="employee_code"' in client("m.pers").get(f"/hr/employees/{ne['id']}/edit").get_data(as_text=True))

    # ---- rehire --------------------------------------------------------------------------------------
    out = (today - timedelta(days=60)).isoformat()
    c.execute("UPDATE prob_employees SET employment_status='exited', active=0, exit_date=? WHERE id=?", (out, emp["M-3"]))
    c.execute("INSERT INTO hrm_exits (reference, employee_id, kind, status, lwd, rehire_status) VALUES ('EX-D1',?, 'resignation', "
              "'completed', ?, 'blacklisted')", (emp["M-3"], out))
    k.add_event(c, emp["M-3"], "exited", out, ref="exit:1", by="t")
    c.commit()
    check("rehire: blocked when the exit said no", S.rehire(emp["M-3"], {"hire_date": now}, U("m.pers")) == "hrm.core.err.no_rehire")
    c.execute("UPDATE hrm_exits SET rehire_status='eligible' WHERE employee_id=?", (emp["M-3"],))
    c.commit()
    check("rehire: the date must be after the exit", S.rehire(emp["M-3"], {"hire_date": out}, U("m.pers")) == "hrm.core.err.rehire_date")
    client("m.pers").post(f"/hr/employees/{emp['M-3']}/rehire", data={"_csrf": "tok", "hire_date": now})
    e = one("SELECT * FROM prob_employees WHERE id=?", (emp["M-3"],))
    check("rehire: same file, draft, new hire date, old service kept", e["employment_status"] == "draft" and e["hire_date"] == now
          and not e["exit_date"] and S.past_service(c, emp["M-3"]) == [("2020-01-15", out)], e)
    inst = S.file_instance(c, emp["M-3"])
    check("rehire: the employee-file workflow runs again", inst and wf.state(inst)["open_tasks"][0]["step_key"] == "master_data", inst)
    k.add_event(c, emp["M-3"], "hired", now, ref="t", by="t")
    c.commit()
    k.set_salary(c, emp["M-3"], "basic", "3000", "2020-01-15", source="old", by="t")
    c.execute("UPDATE prob_employees SET employment_status='active', active=1 WHERE id=?", (emp["M-3"],))
    c.execute("INSERT INTO hrm_offers (application_id, status, basic_salary, currency, employee_id, created_at) VALUES "
              "(2,'accepted','8000.00','EGP',?,?)", (emp["M-3"], now + " 08:00:00"))
    c.commit()
    check("rehire: the salary of the earlier service does not stand in for the new agreed one",
          emp["M-3"] in {r["employee_id"] for r in CF.waiting(U("m.pay"))["salary"]} and not CF.confirm_salary(emp["M-3"], U("m.pay"))
          and k.salary_on(c, emp["M-3"], now)["basic"]["amount"] == Decimal("8000.00"))
    from app.hrm.time import engine
    check("rehire: attendance no longer treats them as gone", emp["M-3"] not in engine.exited_on(c, {emp["M-3"]}))

    # ---- import ------------------------------------------------------------------------------------
    def stage(user, text):
        return imp.stage(FileStorage(io.BytesIO(text.encode()), filename="demo.csv", content_type="text/csv"), U(user))[0]
    head = "employee_code,employee_name,hire_date,birth_date,manager_code,basic,bank_account,contract_start,contract_end,leave_balance,insurance_no,Shoe size\n"
    body = ("I-1,Demo I1,2024-02-01,1991-01-01,I-2,4100,5555666677778888,2024-02-01,2025-01-31,9,SI-1,42\n"
            "I-2,Demo I2,2023-02-01,1985-01-01,,6000,,2023-02-01,,,SI-2,41\n"
            f"I-3,Demo I3,{now},{kid},,3000,,,,,,40\n")
    bid = stage("m.hrm", head + body)
    b, rows = imp.batch(bid, U("m.pay"))
    check("import: unread columns are listed with the reason", ["Shoe size", "unknown"] in b["ignored"]
          and ["leave_balance", "accrual_first"] in b["ignored"], b["ignored"])
    check("import: an under-age row is an error", [r["error"] for r in rows if r["employee_code"] == "I-3"] == ["hrm.core.err.under_age"])
    raw = str(one("SELECT data_json FROM hrm_import_rows WHERE batch_id=? AND employee_code='I-1'", (bid,)))
    check("import: the account number is never stored in clear", "5555666677778888" not in raw and "4100" in raw)
    check("import: personnel cannot apply a pay batch", imp.apply(bid, U("m.pers"))[1] == "hrm.core.err.forbidden")
    check("import: the uploader cannot apply it", imp.apply(bid, U("m.hrm"))[1] == "hrm.core.imp.err_four_eyes")
    check("import: the uploader is told who can", "m.pay" in hrm.get(f"/hr/import/{bid}").get_data(as_text=True)
          and "m.maker" not in imp.second_people(b))
    r = pay.get(f"/hr/import/{bid}").get_data(as_text=True)
    check("import: payroll sees the amounts and the apply button", "4100" in r and "impApply" in r)
    done, err = imp.apply(bid, U("m.pay"), seconds=-1)
    check("import: out of time -> the rest stays for the next request", err is None and done["left"] == 2 and
          one("SELECT status, lease_until FROM hrm_import_batches WHERE id=?", (bid,)) == {"status": "applying", "lease_until": None}, done)
    pay.post(f"/hr/import/{bid}/apply", data={"_csrf": "tok"})
    i1 = one("SELECT * FROM prob_employees WHERE employee_code='I-1'")
    i2 = one("SELECT * FROM prob_employees WHERE employee_code='I-2'")
    check("import: the payroll manager applies what HR staged", i1 and k.salary_on(c, i1["id"], now)["basic"]["amount"] == Decimal("4100.00")
          and pii.dec(CF.current_bank(c, i1["id"])["account_enc"]) == "5555666677778888")
    check("import: a manager further down the file is still set", i1["manager_employee_id"] == i2["id"]
          and one("SELECT manager_employee_id FROM hrm_assignments WHERE employee_id=?", (i1["id"],))["manager_employee_id"] == i2["id"])
    ct = {r["employee_id"]: r["status"] for r in c.execute("SELECT employee_id, status FROM hrm_contracts")}
    check("import: contracts come in, an ended one as expired", ct.get(i1["id"]) == "expired" and ct.get(i2["id"]) == "active", ct)
    check("import: documents, event and insurance number are there", len(S.docs(c, i1["id"])) == len(S.doc_types(c))
          and S.statutory(c, i1["id"])[0]["number"] == "SI-1" and k.events(c, employee_id=i1["id"], kind="hired"))
    b2 = imp.batch(stage("m.hrm", head + body))[0]
    check("import: the same file again changes nothing", (b2["creates"], b2["updates"]) == (0, 0), b2)
    from app.hrm.time import ledger
    ledger.entry(c, i1["id"], "annual", "accrual", "21", f"{today.year}-01-01", f"accrual:{today.year}", "t")
    c.commit()
    bid = stage("m.pers", "employee_code,leave_balance,basic\nI-1,9,9999\n")
    b, _ = imp.batch(bid)
    check("import: a pay column from someone without pay access is dropped and said", ["basic", "no_pay"] in b["ignored"] and not b["with_salary"])
    imp.apply(bid, U("m.pers"))
    check("import: the opening leave balance is the balance, not added to the accrual", k.leave_balance(c, i1["id"], "annual", now) == 9,
          k.leave_balance(c, i1["id"], "annual", now))
    bid = stage("m.pers", "employee_code,leave_balance\nI-1,15\n")
    check("import: the opening balance is set once", imp.batch(bid)[0]["unchanged"] == 1)
    err = {r["employee_code"]: r["error"] for r in imp.batch(stage("m.pers", "employee_code,manager_code\nI-2,I-1\n"))[1]}
    check("import: a manager loop is an error row", err == {"I-2": "hrm.core.err.manager_loop"}, err)

    p0.link_user(emp["M-3"], uid["m.hrm"], U("m.admin"))
    c.execute("DELETE FROM hrm_salaries WHERE employee_id=?", (emp["M-3"],))
    c.commit()
    text = "employee_code,basic\nM-3,5100\nM-PAY,5200\n"
    bid = stage("m.hrm", text)
    done, _ = imp.apply(bid, U("m.pay"))
    check("import: the HR manager's own first salary loads through payroll; payroll's own row is left for another",
          k.salary_on(c, emp["M-3"], now)["basic"]["amount"] == Decimal("5100.00") and done["skipped"] == 1
          and not k.salary_on(c, emp["M-PAY"], now), done)
    err = {r["employee_code"]: r["error"] for r in imp.batch(stage("m.hrm", "employee_code,basic\nM-3,9100\n"))[1]}
    check("import: a later change of one's own pay stays refused", err == {"M-3": "hrm.core.imp.err_self"}, err)

    # ---- contracts ------------------------------------------------------------------------------------
    c.execute("INSERT INTO hrm_contracts (employee_id, contract_no, contract_type, start_date, end_date, status, seq) VALUES "
              "(?, 'CT-Z', 'fixed_term', '2024-01-01', ?, 'active', 1)", (emp["M-1"], (today - timedelta(days=1)).isoformat()))
    c.commit()
    S.contract_sweep(c)
    c.commit()
    check("contracts: a lapsed contract rings HR and Personnel", bells("m.pers", "Working without a contract") == 1)
    rows, _ = S.contracts_list(U("m.pers"), {})
    check("contracts: lapsed ones lead the default list", rows and rows[0]["status"] == "expired"
          and {i1["id"], emp["M-1"]} <= {r["employee_id"] for r in rows})
    rows, _ = S.contracts_list(U("m.pers"), {"view": "none"})
    check("contracts: people without a live contract have their own view", emp["M-2"] in {r["employee_id"] for r in rows}
          and i2["id"] not in {r["employee_id"] for r in rows})

    # ---- data quality, bulk manager -----------------------------------------------------------------------
    c.execute("UPDATE prob_employees SET employment_status='exited', active=0 WHERE id=?", (i2["id"],))
    c.commit()
    issues = {(r["code"], r["issue"]) for r in S.data_quality(U("m.hrm"))}
    check("data quality: manager who left, no salary, no contract", {("I-1", "manager_exited"), ("M-1", "no_salary"),
                                                                     ("M-1", "no_contract")} <= issues)
    check("bulk: an exited person cannot become a manager",
          PX.bulk_update([str(i1["id"])], "manager_employee_id", str(i2["id"]), U("m.hrm"))[0][1] is None
          and PX.bulk_update([str(emp["M-2"])], "manager_employee_id", str(i2["id"]), U("m.hrm"))[0][1] == "hrm.core.err.manager_exited")
    PX.bulk_update([str(i1["id"])], "manager_employee_id", str(emp["M-1"]), U("m.hrm"))
    check("bulk: the team moves to a new manager", one("SELECT manager_employee_id AS m FROM prob_employees WHERE id=?", (i1["id"],))["m"]
          == emp["M-1"])
    check("bulk: an empty manager changes nobody", PX.bulk_update([str(i1["id"])], "manager_employee_id", "", U("m.hrm"))[0][1])

    # ---- documents: real bytes, HR's own types --------------------------------------------------------------
    d = S.docs(c, i1["id"])[0]
    fake = FileStorage(io.BytesIO(b"<script>x</script>"), filename="id.pdf", content_type="application/pdf")
    check("documents: a wrong file named .pdf is refused", S.set_doc(i1["id"], d["id"], "received", "", fake, U("m.pers"))
          == "hrm.core.err.file_type")
    check("documents: an empty file is refused", S.set_doc(i1["id"], d["id"], "received", "", FileStorage(io.BytesIO(b""), filename="id.pdf"),
                                                           U("m.pers")) == "hrm.core.err.file_empty")
    check("documents: a real PDF is stored with its own type", S.set_doc(i1["id"], d["id"], "received", "", FileStorage(
        io.BytesIO(b"%PDF-1.4 demo"), filename="id.bin", content_type="text/html"), U("m.pers")) is None
        and one("SELECT content_type FROM hrm_employee_docs WHERE id=?", (d["id"],))["content_type"] == "application/pdf")
    hrm.post("/hr/settings/documents", data={"_csrf": "tok", "new": "1", "name_en": "Food handler card", "name_ar": "شهادة", "active": "1",
                                             "sensitive": "1"})
    check("documents: HR adds a type and puts it on a file", S.add_doc(i1["id"], "food_handler_card", U("m.pers")) is None
          and S.docs(c, i1["id"], lang="ar")[-1]["label"] == "شهادة")

    # ---- custody --------------------------------------------------------------------------------------------
    PX.give_custody(emp["M-1"], {"item": "Demo laptop", "qty": "1"}, U("m.pers"))
    cu = one("SELECT * FROM hrm_custody")
    client("m.hrm").post(f"/hr/me/custody/{cu['id']}/sign", data={"_csrf": "tok"})
    check("custody: nobody signs for someone else", not one("SELECT signed_at FROM hrm_custody")["signed_at"])
    e1.post(f"/hr/me/custody/{cu['id']}/sign", data={"_csrf": "tok"})
    check("custody: the employee signs on their own page", one("SELECT signed_how FROM hrm_custody")["signed_how"] == "self"
          and "Demo laptop" in e1.get("/hr/me/profile").get_data(as_text=True))
    check("custody: returned once", PX.return_custody(emp["M-1"], cu["id"], {}, U("m.pers")) is None
          and PX.return_custody(emp["M-1"], cu["id"], {}, U("m.pers")) == "hrm.core.err.decided")

    # ---- account links -----------------------------------------------------------------------------------------
    for un, name, code in (("l.a", "Demo Alpha Person", "M-2"), ("l.b", "Somebody Else", "I-1")):
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, created_at) VALUES "
                  "(?, 'x', ?, 'normal_user', 1, ?, '2026-01-01')", (un, name, code))
    c.execute("UPDATE prob_employees SET employee_name='Alpha Person Demo' WHERE id=?", (emp["M-2"],))
    c.commit()
    sug = {s["username"]: s for s in S.unlinked_suggestions()}
    check("links: only a matching name is ticked", sug["l.a"]["sure"] and not sug["l.b"]["sure"])
    check("links: a pair that is not a suggestion is refused", S.confirm_links([f"{uid['m.fm']}:{emp['M-2']}"], U("m.admin")) == (0, 1))
    client("m.admin").post("/hr/employees/links/confirm", data={"_csrf": "tok", "pair": f"{sug['l.a']['user_id']}:{emp['M-2']}"})
    check("links: the ticked ones are linked together", one("SELECT user_id FROM prob_employees WHERE id=?", (emp["M-2"],))["user_id"]
          == sug["l.a"]["user_id"])

    # ---- readiness + pages -------------------------------------------------------------------------------------
    keys = {i["key"]: i for i in readiness.items(U("m.hrm"))}
    check("readiness: blocked rules, empty roles and data gaps in one list", {"pay_rules", "leave_types", "exit", "min_age", "roles",
                                                                             "disability_quota", "dq_no_contract"} <= set(keys), sorted(keys))
    ar = {i["key"]: i for i in readiness.items(U("m.hrm"), data=False, lang="ar")}
    check("readiness: leave names follow the reader's language", ar["leave_types"]["names"] and
          not any(n.isascii() for n in ar["leave_types"]["names"] + ar["leave_rules"]["names"]), ar["leave_types"]["names"])
    html = hrm.get("/hr/readiness").get_data(as_text=True)
    check("readiness: the page says who decides and links", "hrm.core.rdy.w_legal" in html and "/hr/payroll/rules" in html)
    check("readiness: a card on the HR home for the HR manager", "/hr/readiness" in hrm.get("/hr/").get_data(as_text=True))
    check("readiness: closed to an employee", e1.get("/hr/readiness").status_code == 403)
    check("directory: an account without directory access gets no dead tile",
          "/hr/directory" in e1.get("/hr/me").get_data(as_text=True))
    for un, urls in (("m.hrm", [f"/hr/employees/{emp['M-1']}?tab={t}" for t in ("personal", "assignments", "contracts", "documents", "bank",
                                "custody", "statutory", "time", "history", "account", "family", "qualifications", "cases", "training")]
                               + ["/hr/employees/quality?issue=no_salary", f"/hr/employees/bulk?mgr={emp['M-1']}", "/hr/contracts",
                                  "/hr/contracts?view=none", "/hr/settings/documents", "/hr/settings/lifecycle", "/hr/confirmations",
                                  "/hr/import", "/hr/employees/links", "/hr/documents/expiring", "/hr/admin/config"]),
                     ("m.fm", ["/hr/confirmations", "/hr/"]), ("m.pay", ["/hr/import", "/hr/"])):
        cl = client(un)
        bad = [(u, s) for u in urls for s in [cl.get(u).status_code] if s != 200]
        check(f"pages render for {un}", not bad, bad)
    r = client("m.maker").get("/hr/import")
    check("import page: closed to the payroll maker", r.status_code == 403, r.status_code)
    c.close()


if __name__ == "__main__":
    sys.exit(run())

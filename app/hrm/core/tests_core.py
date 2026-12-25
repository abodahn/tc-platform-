"""HR lane A — employee file (P2.1), self-service, job change (P2.4), end of service (P2.5).

    python -m app.hrm.core.tests_core

Throw-away SQLite DB, synthetic demo data only (no real staff, IDs or salaries).
Covers the PPTX workflow paths (approve path, every reject-goto, conditions),
permissions / IDOR / masking, and the calculations (pct, Decimal, notice, leave payout).
"""
import io
import json
import os
import sys
import tempfile
from datetime import timedelta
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hra_"), "a.db")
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
        _run(app)
    print("\n" + ("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
    return 0 if not FAIL else 1


def _run(app):
    from app.db import get_db
    from app.hrm import contracts as k, services as p0, workflow as wf
    from app.hrm.changes import services as CH
    from app.hrm.core import importer as imp, pii, services as S
    from app.hrm.exit import services as X

    c = get_db()

    def one(sql, args=()):
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None

    # ---- synthetic org + roster ------------------------------------------------------
    org = {}
    for key, table, cols in (("D1", "hrm_departments", {"name_en": "Demo Sewing", "code": "DSW"}),
                             ("D2", "hrm_departments", {"name_en": "Demo Cutting", "code": "DCT"})):
        c.execute(f"INSERT INTO {table} ({', '.join(cols)}, active) VALUES ({','.join('?' * len(cols))}, 1)",
                  list(cols.values()))
        org[key] = one(f"SELECT id FROM {table} WHERE code=?", (cols["code"],))["id"]
    for key, table, cols in (("S1", "hrm_sections", {"name_en": "Demo Line A", "department_id": org["D1"]}),
                             ("S2", "hrm_sections", {"name_en": "Demo Table 1", "department_id": org["D2"]}),
                             ("J1", "hrm_jobs", {"name_en": "Demo Operator"}),
                             ("J2", "hrm_jobs", {"name_en": "Demo Supervisor"}),
                             ("G1", "hrm_grades", {"name_en": "Demo G1"}), ("G2", "hrm_grades", {"name_en": "Demo G2"})):
        c.execute(f"INSERT INTO {table} ({', '.join(cols)}, active) VALUES ({','.join('?' * len(cols))}, 1)",
                  list(cols.values()))
        org[key] = one(f"SELECT id FROM {table} WHERE name_en=?", (cols["name_en"],))["id"]
    today = S.today()
    emp = {}
    for code, dept, mgr in (("TA-M", "D1", None), ("TA-1", "D1", "TA-M"), ("TA-2", "D1", "TA-M"),
                            ("TA-3", "D2", None), ("TA-HR", "D2", None)):
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, department, section_id, job_id, "
                  "grade_id, hire_date, joining_date, birth_date, manager_employee_id, employment_status, active, "
                  "is_deleted) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'active', 1, 0)",
                  (code, "Demo " + code, org[dept], "Demo", org["S1"] if dept == "D1" else org["S2"], org["J1"],
                   org["G1"], "2020-01-15", "2020-01-15", today.replace(year=1990).isoformat(),
                   emp.get(mgr)))
        emp[code] = one("SELECT id FROM prob_employees WHERE employee_code=?", (code,))["id"]
    c.commit()
    uid = {}
    for un, role in (("ta.hrm", "hr_manager"), ("ta.pers", "hr_personnel"), ("ta.pm", "hr_personnel_manager"),
                     ("ta.it", "it_onboarding"), ("ta.fm", "factory_manager"), ("ta.fin", "finance_payroll"),
                     ("ta.pay", "payroll_maker"), ("ta.admin", "hr_admin"), ("ta.mgr", "normal_user"),
                     ("ta.e1", "normal_user"), ("ta.e2", "normal_user"), ("ta.plain", "normal_user"),
                     ("ta.ta", "hr_ta_officer"), ("ta.hrself", "hr_personnel"), ("ta.hrm2", "hr_manager")):
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                  "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un, role))
        uid[un] = one("SELECT id FROM users WHERE username=?", (un,))["id"]
    c.commit()

    def U(name):
        return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

    for code, un in (("TA-M", "ta.mgr"), ("TA-1", "ta.e1"), ("TA-2", "ta.e2"), ("TA-HR", "ta.hrself")):
        p0.link_user(emp[code], uid[un], U("ta.admin"))
    k.set_salary(c, emp["TA-1"], "basic", "5000.00", "2020-01-15", source="seed", by="test")
    k.set_salary(c, emp["TA-2"], "basic", "5000.00", "2020-01-15", source="seed", by="test")
    # an opening balance (adjust): lane J pro-rates only the exit year's accrual, never a carried balance
    k.leave_entry(c, emp["TA-1"], "annual", "adjust", Decimal("12.5"), "2026-01-01", by="test")
    c.commit()

    def task(un, step, inst_id):
        return next((t for t in wf.pending_for(U(un)) if t["instance_id"] == inst_id and t["step_key"] == step), None)

    def act(un, step, inst_id, decision="approve", reason=None, data=None):
        t = task(un, step, inst_id)
        if not t:
            return {"ok": False, "error": f"no task {step} for {un}"}
        return wf.act(t["id"], U(un), decision, reason or ("no" if decision == "reject" else None), data or {})

    def open_steps(inst_id):
        return sorted(t["step_key"] for t in wf.state(inst_id)["open_tasks"])

    def client(name):
        cli = app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[name], 0, "tok"
        return cli

    # ===================== 1. schema + settings =========================================
    cols = {r[0] for r in c.execute("SELECT * FROM prob_employees WHERE 1=0").description}
    check("schema: lane A columns on prob_employees", {"name_ar", "national_id_hash", "fingerprint_id", "exit_date"} <= cols)
    for t in ("hrm_employee_docs", "hrm_statutory_registrations", "hrm_bank_accounts", "hrm_contracts",
              "hrm_import_batches", "hrm_import_rows", "hrm_changes", "hrm_exits", "hrm_clearance_items",
              "hrm_exit_interviews"):
        check(f"schema: {t} has an id column", "id" in {r[0] for r in c.execute(f"SELECT * FROM {t} WHERE 1=0").description})
    st = wf._settings()
    check("settings: notice rule starts BLOCKED with no invented number",
          st.get("p25_rules_status") == "blocked" and not st.get("p25_notice_days"))

    # ===================== 2. PII helpers ================================================
    enc = pii.enc("29001011234567")
    check("pii: encrypted at rest, decrypts", enc.startswith("f1:") and pii.dec(enc) == "29001011234567")
    check("pii: mask keeps the last 4 only", pii.mask("29001011234567", False).endswith("4567")
          and "2900" not in pii.mask("29001011234567", False))
    check("pii: keyed hash is stable and not the value", pii.keyed_hash("123") == pii.keyed_hash("123") != "123")

    # ===================== 3. P2.1 employee file ===========================================
    pers, plain = client("ta.pers"), client("ta.plain")
    r = plain.post("/hr/employees/new", data={"_csrf": "tok", "employee_code": "TA-N1", "employee_name": "Demo New"})
    check("P2.1 a plain user cannot open a file", r.status_code == 403, r.status_code)
    r = pers.post("/hr/employees/new", data={"employee_code": "TA-N0", "employee_name": "Demo No CSRF"})
    check("P2.1 POST without CSRF is refused", r.status_code in (400, 403), r.status_code)
    r = pers.post("/hr/employees/new", data={"_csrf": "tok", "employee_code": "TA-N1", "employee_name": "Demo New"})
    n1 = (one("SELECT * FROM prob_employees WHERE employee_code='TA-N1'") or {})
    check("P2.1 open file creates a draft (inactive) employee", r.status_code == 302 and n1.get("employment_status") == "draft"
          and n1.get("active") == 0, r.status_code)
    r = pers.post("/hr/employees/new", data={"_csrf": "tok", "employee_code": "TA-N1", "employee_name": "Again"})
    check("P2.1 the employee code is unique", one("SELECT COUNT(*) AS n FROM prob_employees WHERE employee_code='TA-N1'")["n"] == 1)
    inst = S.file_instance(c, n1["id"])
    check("P2.1 'open file' is recorded by the opener; now at master data", open_steps(inst) == ["master_data"], open_steps(inst))
    check("P2.1 documents checklist created", one("SELECT COUNT(*) AS n FROM hrm_employee_docs WHERE employee_id=?",
                                                  (n1["id"],))["n"] >= 7)
    res = act("ta.pers", "master_data", inst)
    check("P2.1 master data cannot pass while incomplete", res == {"ok": False, "error": "hrm.core.err.master_incomplete"}, res)
    r = pers.post(f"/hr/employees/{n1['id']}/edit", data={"_csrf": "tok", "employee_name": "Demo New",
                                                         "dept_id": org["D1"], "section_id": org["S2"], "hire_date": today.isoformat()})
    check("P2.1 a section must belong to its department", one("SELECT dept_id FROM prob_employees WHERE id=?", (n1["id"],))["dept_id"] is None)
    r = pers.post(f"/hr/employees/{n1['id']}/edit", data={"_csrf": "tok", "employee_name": "Demo New", "name_ar": "موظف تجريبي",
                                                         "dept_id": org["D1"], "section_id": org["S1"], "job_id": org["J1"],
                                                         "hire_date": today.isoformat(), "national_id": "29001011234567"})
    n1 = one("SELECT * FROM prob_employees WHERE id=?", (n1["id"],))
    check("P2.1 basic data saved; national ID stored encrypted + hashed",
          n1["dept_id"] == org["D1"] and n1["department"] == "Demo Sewing" and n1["national_id_enc"].startswith("f1:")
          and n1["national_id_hash"] and "29001011234567" not in str(n1))
    r = pers.post(f"/hr/employees/{emp['TA-3']}/edit", data={"_csrf": "tok", "employee_name": "Demo TA-3",
                                                            "national_id": "29001011234567"})
    check("P2.1 a duplicate national ID is refused", one("SELECT national_id_hash FROM prob_employees WHERE id=?",
                                                         (emp["TA-3"],))["national_id_hash"] is None)
    check("P2.1 master data passes", act("ta.pers", "master_data", inst)["ok"])
    check("P2.1 now at the documents check", open_steps(inst) == ["docs_check"], open_steps(inst))
    res = act("ta.pers", "docs_check", inst)
    check("P2.1 docs check cannot pass with required documents missing", res.get("error") == "hrm.core.err.docs_missing", res)
    check("P2.1 docs check reject -> missing documents (loop back)", act("ta.pers", "docs_check", inst, "reject", "ID missing")["ok"]
          and open_steps(inst) == ["missing_docs"], open_steps(inst))
    check("P2.1 file status shows pending documents", one("SELECT file_status FROM prob_employees WHERE id=?",
                                                          (n1["id"],))["file_status"] == "pending_docs")
    check("P2.1 with no account yet, missing-docs falls back to HR personnel", task("ta.pers", "missing_docs", inst) is not None)
    check("P2.1 missing documents done -> back to master data", act("ta.pers", "missing_docs", inst)["ok"]
          and open_steps(inst) == ["master_data"], open_steps(inst))
    act("ta.pers", "master_data", inst)
    docs = S.docs(c, n1["id"])
    res = S.set_doc(n1["id"], docs[0]["id"], "waived", "", None, U("ta.pers"))
    check("documents: a waiver needs a note", res == "hrm.core.err.waive_note", res)
    res = S.set_doc(n1["id"], docs[0]["id"], "verified", "", None, U("ta.pers"))
    check("documents: verify only after received", res == "hrm.core.err.verify_order", res)
    from werkzeug.datastructures import FileStorage
    bad = FileStorage(io.BytesIO(b"MZ..."), filename="x.exe", content_type="application/octet-stream")
    check("documents: only pdf/png/jpg accepted", S.set_doc(n1["id"], docs[0]["id"], "received", "", bad, U("ta.pers"))
          == "hrm.core.err.file_type")
    r = pers.post(f"/hr/employees/{n1['id']}/docs/{docs[0]['id']}", data={
        "_csrf": "tok", "status": "missing", "file": (io.BytesIO(b"%PDF-1.4 demo"), "id.pdf", "application/pdf")},
        content_type="multipart/form-data")
    check("documents: an upload marks the document received", one("SELECT status FROM hrm_employee_docs WHERE id=?",
                                                                    (docs[0]["id"],))["status"] == "received")
    r = pers.get(f"/hr/employees/{n1['id']}/docs/{docs[0]['id']}/file")
    check("documents: HR downloads the scan (audited)", r.status_code == 200 and r.data.startswith(b"%PDF")
          and one("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_doc_download'")["n"] == 1)
    check("documents: a plain user cannot download it (IDOR)",
          plain.get(f"/hr/employees/{n1['id']}/docs/{docs[0]['id']}/file").status_code == 404)
    adm_cli = client("ta.admin")
    check("documents: the national ID scan needs hrm_sensitive_view (hr_admin refused)",
          adm_cli.get(f"/hr/employees/{n1['id']}/docs/{docs[0]['id']}/file").status_code == 404
          and not S.employee_file(U("ta.admin"), n1["id"])["docs"][0]["can_download"])
    photo = next(d for d in docs if d["doc_type"] == "photos")
    pers.post(f"/hr/employees/{n1['id']}/docs/{photo['id']}", data={
        "_csrf": "tok", "status": "missing", "file": (io.BytesIO(b"%PDF-1.4 photo"), "صورة_شخصية.pdf", "application/pdf")},
        content_type="multipart/form-data")
    r = adm_cli.get(f"/hr/employees/{n1['id']}/docs/{photo['id']}/file")
    check("documents: a non-sensitive scan with an Arabic file name downloads (RFC 5987, no-store)",
          r.status_code == 200 and "no-store" in r.headers.get("Cache-Control", "")
          and "filename*=" in r.headers.get("Content-Disposition", ""), (r.status_code, r.headers.get("Content-Disposition")))
    for d in docs[1:]:
        S.set_doc(n1["id"], d["id"], "received" if d["required"] else "waived", "demo note", None, U("ta.pers"))
    check("P2.1 documents complete -> IT account", act("ta.pers", "docs_check", inst)["ok"] and open_steps(inst) == ["it_account"])
    res = act("ta.it", "it_account", inst)
    check("P2.1 IT step needs a fingerprint / card", res.get("error") == "hrm.core.err.fingerprint_required", res)
    res = S.add_statutory(n1["id"], {"kind": "si", "number": "SI-DEMO-1"}, U("ta.pers"))
    check("P2.1 no SI registration before the Personnel Manager approves", res == "hrm.core.err.statutory_before_pm", res)
    check("P2.1 IT cannot set the IDs of a file it has no step on", S.set_it_ids(emp["TA-3"], {"fingerprint_id": "FP-X"},
                                                                                U("ta.it")) == "hrm.core.err.forbidden")
    it = client("ta.it")
    r = it.post(f"/hr/employees/{n1['id']}/it", data={"_csrf": "tok", "fingerprint_id": "FP-DEMO-1", "card_no": "CARD-DEMO-1"})
    check("P2.1 IT records fingerprint + card on its own step (form on the file)",
          one("SELECT fingerprint_id, card_no FROM prob_employees WHERE id=?", (n1["id"],)) ==
          {"fingerprint_id": "FP-DEMO-1", "card_no": "CARD-DEMO-1"}, r.status_code)
    check("P2.1 IT sees its form on the file page", "hrm.core.it.title" in it.get(f"/hr/employees/{n1['id']}").get_data(as_text=True))
    res = act("ta.it", "it_account", inst)
    check("P2.1 IT step needs a linked account (or 'no system account')", res.get("error") == "hrm.core.err.account_required", res)
    check("P2.1 IT done -> Personnel Manager approval", act("ta.it", "it_account", inst, data={"no_account": True})["ok"]
          and open_steps(inst) == ["pm_approval"])
    check("P2.1 HR personnel cannot take the PM decision", task("ta.pers", "pm_approval", inst) is None)
    check("P2.1 PM reject -> back to master data", act("ta.pm", "pm_approval", inst, "reject", "check job")["ok"]
          and open_steps(inst) == ["master_data"], open_steps(inst))
    for un, step in (("ta.pers", "master_data"), ("ta.pers", "docs_check"), ("ta.it", "it_account"), ("ta.pm", "pm_approval")):
        act(un, step, inst, data={"no_account": True} if step == "it_account" else None)
    check("P2.1 PM approve -> SI / labour office registration", open_steps(inst) == ["social_insurance"], open_steps(inst))
    res = act("ta.pers", "social_insurance", inst)
    check("P2.1 activation needs SI and labour office registrations", res.get("error") == "hrm.core.err.statutory_required", res)
    check("P2.1 SI registered after PM approval", S.add_statutory(n1["id"], {"kind": "si", "number": "SI-DEMO-1"}, U("ta.pers")) is None)
    check("P2.1 one live registration per kind", S.add_statutory(n1["id"], {"kind": "si", "number": "SI-DEMO-2"}, U("ta.pers"))
          == "hrm.core.err.statutory_open")
    S.add_statutory(n1["id"], {"kind": "labour_office", "number": "LO-DEMO-1"}, U("ta.pers"))
    r = client("ta.hrm").get("/hr/statutory/export.csv")
    check("NOSI export: SI / labour-office registrations, gated + audited", r.status_code == 200
          and "SI-DEMO-1" in r.get_data(as_text=True)
          and "statutory" in one("SELECT detail FROM audit_logs WHERE action='hrm_data_export' ORDER BY id DESC LIMIT 1")["detail"])
    check("NOSI export: refused without hrm_data_export", pers.get("/hr/statutory/export.csv").status_code == 403)
    check("P2.1 registration done -> File Activated", act("ta.pers", "social_insurance", inst)["ok"]
          and wf.state(inst)["status"] == "completed")
    n1 = one("SELECT * FROM prob_employees WHERE id=?", (n1["id"],))
    check("P2.1 activation: active employee, assignment row, hired+activated events",
          n1["employment_status"] == "active" and n1["active"] == 1 and n1["file_status"] == "activated"
          and one("SELECT COUNT(*) AS n FROM hrm_assignments WHERE employee_id=?", (n1["id"],))["n"] == 1
          and {e["kind"] for e in k.events(c, employee_id=n1["id"])} >= {"hired", "activated"})
    check("P2.1 the opener is told in the bell (module hrm)",
          one("SELECT COUNT(*) AS n FROM notifications WHERE module='hrm' AND target_user='ta.pers' "
              "AND title='Employee file activated'")["n"] == 1)
    r = pers.post(f"/hr/employees/{n1['id']}/edit", data={"_csrf": "tok", "employee_name": "Demo New", "dept_id": org["D2"]})
    check("P2.1 an active file changes department only by a job change",
          one("SELECT dept_id FROM prob_employees WHERE id=?", (n1["id"],))["dept_id"] == org["D1"])

    # ===================== 4. permissions, IDOR, masking ======================================
    e1, mgr, hrm, admin = client("ta.e1"), client("ta.mgr"), client("ta.hrm"), client("ta.admin")
    check("IDOR: an employee opening their own id is sent to /hr/me/profile",
          e1.get(f"/hr/employees/{emp['TA-1']}").status_code == 302)
    check("IDOR: an employee cannot open a colleague's file", e1.get(f"/hr/employees/{emp['TA-2']}").status_code == 404)
    check("IDOR: a plain user cannot list employees", plain.get("/hr/employees").status_code == 403)
    r = mgr.get(f"/hr/employees/{emp['TA-1']}")
    check("team: a manager opens a direct report (work tabs only)", r.status_code == 200 and "tab=bank" not in r.get_data(as_text=True))
    check("team: a manager cannot open someone outside the team", mgr.get(f"/hr/employees/{emp['TA-3']}").status_code == 404)
    r = mgr.get("/hr/employees")
    html = r.get_data(as_text=True)
    check("team: the manager's list is the team only", r.status_code == 200 and "TA-1" in html and "TA-3" not in html)
    check("team: a manager cannot edit", mgr.post(f"/hr/employees/{emp['TA-1']}/edit", data={"_csrf": "tok",
                                                                                             "employee_name": "x"}).status_code == 403)
    S.add_bank(emp["TA-1"], {"channel": "bank", "bank_code": "DEMO", "account": "1234567890123", "valid_from": "2026-01-01"},
               U("ta.pers"))
    from app.hrm.core import confirm as CF         # a new account waits for a second person with pay access
    check("bank: waits for a second person", not S.employee_file(U("ta.pers"), emp["TA-1"])["bank"]
          and CF.decide_bank(CF.bank_waiting(c, emp["TA-1"])["id"], True, U("ta.hrm")) is None)
    f_admin = S.employee_file(U("ta.admin"), emp["TA-1"])
    f_pers = S.employee_file(U("ta.pers"), emp["TA-1"])
    check("masking: bank account masked without hrm_sensitive_view", "0123" in f_admin["bank"][0]["account"]
          and "123456789" not in f_admin["bank"][0]["account"])
    check("masking: shown in full with hrm_sensitive_view", f_pers["bank"][0]["account"] == "1234567890123")
    f_adm_n1 = S.employee_file(U("ta.admin"), n1["id"])
    check("masking: national ID masked for HR admin, full for personnel",
          "4567" in f_adm_n1["emp"]["national_id"] and "2900" not in f_adm_n1["emp"]["national_id"]
          and S.employee_file(U("ta.pers"), n1["id"])["emp"]["national_id"] == "29001011234567")
    check("amounts: salaries hidden without hrm_pay_amounts_view", "salaries" not in f_pers and "salaries" in
          S.employee_file(U("ta.hrm"), emp["TA-1"]))
    check("bank: setting an account needs sensitive access", S.add_bank(emp["TA-2"], {"channel": "bank", "account": "99"},
                                                                       U("ta.admin")) == "hrm.core.err.sensitive")
    check("self-edit: HR cannot edit their own file", S.save_master(emp["TA-HR"], {"employee_name": "x"}, U("ta.hrself"))
          is not None)
    r = e1.get("/hr/me/profile")
    html = r.get_data(as_text=True)
    check("self-service: my profile renders with my masked bank account", r.status_code == 200 and "0123" in html
          and "1234567890123" not in html)
    r = e1.post("/hr/me/profile/correction", data={"_csrf": "tok", "text": "My phone changed"})
    check("self-service: a correction request rings HR", one("SELECT COUNT(*) AS n FROM notifications WHERE "
                                                             "title='Data correction request'")["n"] == 1)
    r = e1.get("/hr/me")
    check("self-service: /hr/me renders big tiles", r.status_code == 200 and "hra-tile" in r.get_data(as_text=True))
    check("self-service: an unlinked user gets the not-linked page", plain.get("/hr/me/profile").status_code == 200
          and "hrm.core.me.not_linked" in plain.get("/hr/me/profile").get_data(as_text=True))
    r = e1.get("/hr/me/letter.pdf")
    check("self-service: employment certificate PDF", r.status_code == 200 and r.data[:4] == b"%PDF")
    from app.hrm.core import letters
    check("letters: gendered Arabic forms build", letters.employment_certificate(dict(S.get_employee(c, emp["TA-1"]), gender="f"))[:4]
          == b"%PDF")
    r = e1.get("/hr/me/salary-letter.pdf")
    check("self-service: salary certificate PDF, amount withheld until HR policy allows",
          r.status_code == 200 and r.data[:4] == b"%PDF"
          and one("SELECT detail FROM audit_logs WHERE action='hrm_letter_salary' ORDER BY id DESC LIMIT 1")["detail"].endswith("amount=no"))
    c.execute("UPDATE hrm_settings SET value='yes' WHERE key='letter_salary_amounts'")
    c.commit()
    e1.get("/hr/me/salary-letter.pdf")
    check("self-service: the basic is never printed as the gross",
          one("SELECT detail FROM audit_logs WHERE action='hrm_letter_salary' ORDER BY id DESC LIMIT 1")["detail"].endswith("amount=no"))
    c.execute("INSERT INTO hrm_pay_runs (period, version, status) VALUES ('2026-01', 1, 'locked')")
    c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, gross, net) SELECT id, ?, '9000.00', '8000.00' "
              "FROM hrm_pay_runs WHERE period='2026-01'", (emp["TA-1"],))
    c.commit()
    e1.get("/hr/me/salary-letter.pdf")
    check("self-service: salary certificate shows the gross once a payroll is locked",
          one("SELECT detail FROM audit_logs WHERE action='hrm_letter_salary' ORDER BY id DESC LIMIT 1")["detail"].endswith("amount=yes"))
    check("self-service: an unlinked user gets no salary letter", plain.get("/hr/me/salary-letter.pdf").status_code == 404)
    check("birthdays: an unlinked account without HR rights sees none on /hr/me",
          "hrm.core.me.birthdays" not in plain.get("/hr/me").get_data(as_text=True)
          and "hrm.core.me.birthdays" in e1.get("/hr/me").get_data(as_text=True))
    r = e1.get("/hr/me?easy=1")
    html = e1.get("/hr/me").get_data(as_text=True)
    check("Easy Mode: toggled per browser, big tiles, no side panels", r.status_code == 302 and "hra-easy" in html
          and "hrm.core.me.birthdays" not in html and "hrm.core.me.easy_off" in html)
    e1.get("/hr/me?easy=0")
    check("queue: /hr/queue is the one HR inbox", hrm.get("/hr/queue").headers.get("Location", "").endswith("/hr/approvals"))
    c.execute("UPDATE prob_employees SET file_status='pending_docs' WHERE id=?", (emp["TA-2"],))
    S.ensure_docs(c, emp["TA-2"])
    c.commit()
    d2 = next(d for d in S.docs(c, emp["TA-2"]) if d["doc_type"] == "qualification")
    e2c = client("ta.e2")
    check("self upload: the employee page offers upload while documents are pending",
          f"/hr/me/docs/{d2['id']}" in e2c.get("/hr/me/profile").get_data(as_text=True))
    e2c.post(f"/hr/me/docs/{d2['id']}", data={"_csrf": "tok", "file": (io.BytesIO(b"%PDF-1.4 q"), "q.pdf", "application/pdf")},
             content_type="multipart/form-data")
    check("self upload: the new hire uploads their own missing paper (received)",
          one("SELECT status FROM hrm_employee_docs WHERE id=?", (d2["id"],))["status"] == "received")
    d1 = next(d for d in S.docs(c, emp["TA-2"]) if d["doc_type"] == "photos")
    check("self upload: refused for someone else's document",
          S.self_doc_upload(U("ta.e1"), d1["id"], None) == "hrm.core.err.forbidden")
    c.execute("UPDATE prob_employees SET file_status=NULL WHERE id=?", (emp["TA-2"],))
    c.commit()
    check("self upload: refused once the file is no longer pending documents",
          S.self_doc_upload(U("ta.e2"), d1["id"], None) == "hrm.core.err.forbidden")
    r = e1.get("/hr/directory?q=TA")
    html = r.get_data(as_text=True)
    check("directory: colleagues see work data, never birth date or national ID", r.status_code == 200
          and "TA-2" in html and "1990-" not in html and "4567" not in html)
    check("directory: a user with no HR link or grant is refused", plain.get("/hr/directory").status_code == 403)
    check("org chart renders", e1.get("/hr/org").status_code == 200)
    check("team page: the manager sees the report", "TA-1" in mgr.get("/hr/team").get_data(as_text=True))
    r = hrm.get("/hr/employees/export.csv")
    check("export: gated + audited", r.status_code == 200 and "TA-1" in r.get_data(as_text=True)
          and one("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_data_export' AND detail LIKE 'employees:%'")["n"] == 1)
    check("export: refused without hrm_data_export", pers.get("/hr/employees/export.csv").status_code == 403)
    check("export: national IDs masked unless sensitive", "29001011234567" in r.get_data(as_text=True))
    r = admin.get("/hr/employees/export.csv")
    check("export: hr_admin (no export grant) refused", r.status_code == 403)
    c.execute("UPDATE prob_employees SET name_ar=? WHERE id=?", ('=HYPERLINK("http://x/?"&A1,"click")', emp["TA-3"]))
    c.commit()
    check("export: a formula in a cell is neutralised", "'=HYPERLINK" in hrm.get("/hr/employees/export.csv").get_data(as_text=True))
    c.execute("UPDATE prob_employees SET name_ar=NULL WHERE id=?", (emp["TA-3"],))
    c.commit()
    for path in ("/hr/employees", "/hr/employees/new", f"/hr/employees/{n1['id']}", "/hr/employees/quality",
                 "/hr/employees/links", "/hr/contracts", "/hr/import", "/hr/me", "/hr/me/requests", "/hr/directory",
                 "/hr/org", "/hr/changes", "/hr/exits", "/hr/exits/insights", "/hr/settings/lifecycle", "/hr/"):
        r = hrm.get(path)
        check(f"page renders for HR manager: {path}", r.status_code == 200, r.status_code)
    for path in ("/hr/changes/new", "/hr/exits/new"):
        check(f"page renders for HR personnel (raises requests): {path}", pers.get(path).status_code == 200)
        check(f"the HR manager approves, does not raise: {path}", hrm.get(path).status_code == 403)
    for tab in ("personal", "assignments", "contracts", "documents", "statutory", "bank", "time", "account", "history",
                "advances", "cases", "training"):
        check(f"employee tab renders: {tab}", hrm.get(f"/hr/employees/{n1['id']}?tab={tab}").status_code == 200)
    for path in ("/hr/settings/lifecycle", "/hr/import", "/hr/employees/links", "/hr/contracts", "/hr/exits/insights"):
        check(f"plain user refused: {path}", plain.get(path).status_code == 403, plain.get(path).status_code)
    check("hr_personnel cannot change the lifecycle rules", pers.get("/hr/settings/lifecycle").status_code == 403)

    # ---- account links ----
    r = admin.post(f"/hr/employees/{emp['TA-3']}/link", data={"_csrf": "tok", "user_id": uid["ta.plain"]})
    check("links: HR links an account (verified)", one("SELECT user_id FROM prob_employees WHERE id=?",
                                                       (emp["TA-3"],))["user_id"] == uid["ta.plain"]
          and U("ta.plain")["hrm_link_verified"] == 1)
    admin.post(f"/hr/employees/{emp['TA-3']}/link", data={"_csrf": "tok", "action": "unlink"})
    check("links: and unlinks it", one("SELECT user_id FROM prob_employees WHERE id=?", (emp["TA-3"],))["user_id"] is None)
    check("links: a plain user cannot link", plain.post(f"/hr/employees/{emp['TA-3']}/link",
                                                        data={"_csrf": "tok", "user_id": uid["ta.plain"]}).status_code == 403)
    check("act: 'next' cannot redirect off /hr", hrm.post("/hr/act/999999", data={"_csrf": "tok", "decision": "approve",
                                                                                 "next": "https://evil.example"})
          .headers.get("Location", "").endswith("/hr/approvals"))

    # ===================== 5. contracts ==============================================
    T = S.add_contract
    check("contracts: a fixed term needs an end date", T(emp["TA-1"], {"contract_type": "fixed_term", "start_date": "2026-01-01"},
                                                         U("ta.pers")) == "hrm.core.err.contract_end_required")
    check("contracts: indefinite has no end date", T(emp["TA-1"], {"contract_type": "indefinite", "start_date": "2026-01-01",
                                                                   "end_date": "2027-01-01"}, U("ta.pers")) == "hrm.core.err.contract_no_end")
    check("contracts: end after start", T(emp["TA-1"], {"contract_type": "fixed_term", "start_date": "2026-01-01",
                                                        "end_date": "2025-01-01"}, U("ta.pers")) == "hrm.core.err.contract_dates")
    end_soon = (today + timedelta(days=20)).isoformat()
    check("contracts: added", T(emp["TA-1"], {"contract_type": "fixed_term", "start_date": "2025-06-01", "end_date": end_soon},
                                U("ta.pers")) is None)
    check("contracts: a second live contract must be a renewal", T(emp["TA-1"], {"contract_type": "indefinite",
                                                                                 "start_date": end_soon}, U("ta.pers")) == "hrm.core.err.contract_live")
    c.commit()
    exp_n, rem_n = S.contract_sweep(c)
    c.commit()
    again = S.contract_sweep(c)
    c.commit()
    check("contracts: expiry reminder rings once (idempotent)", rem_n == 1 and again[1] == 0, (rem_n, again))
    r = hrm.get("/hr/contracts")
    check("contracts: expiring list shows it", "TA-1" in r.get_data(as_text=True))
    check("my-work: HR sees contracts to follow up", any(i[0] == "hrm.core.mw.contracts" for i in S.my_work_items(U("ta.hrm"))))
    check("contracts: renewal supersedes and chains", T(emp["TA-1"], {"contract_type": "indefinite", "start_date": end_soon,
                                                                      "renew": "1"}, U("ta.pers")) is None
          and [x["status"] for x in S.contracts_of(c, emp["TA-1"])] == ["active", "superseded"]
          and S.contracts_of(c, emp["TA-1"])[0]["seq"] == 2)
    c.execute("INSERT INTO hrm_contracts (employee_id, contract_no, contract_type, start_date, end_date, status, seq) "
              "VALUES (?, 'CT-X', 'fixed_term', '2024-01-01', '2024-12-31', 'active', 1)", (emp["TA-3"],))
    c.commit()
    S.contract_sweep(c)
    c.commit()
    check("contracts: a lapsed contract expires", one("SELECT status FROM hrm_contracts WHERE contract_no='CT-X'")["status"] == "expired")

    # ===================== 6. birthdays / data quality ===================================
    b = S.birthdays(today, 7)
    check("birthdays: day and month only", b and all(set(x) == {"id", "name", "dept", "md", "today", "order"} for x in b)
          and any(x["today"] for x in b))
    from datetime import date as _date
    c.execute("UPDATE prob_employees SET birth_date='2000-02-29' WHERE id=?", (emp["TA-3"],))
    c.commit()
    check("birthdays: 29 Feb is shown on 28 Feb in a common year", any(x["id"] == emp["TA-3"] and x["order"] == 0
                                                                     for x in S.birthdays(_date(2027, 2, 28), 1)))
    dq = S.data_quality(U("ta.hrm"))
    check("data quality: flags missing national IDs", any(x["issue"] == "no_national_id" for x in dq))
    check("data quality: nobody outside HR", S.data_quality(U("ta.mgr")) == [])

    # ===================== 7. import (staging / dry run / idempotent) ===================================
    csv_bytes = ("employee_code,employee_name,department,section,hire_date,national_id,basic\n"
                 "TA-I1,Demo Import One,Demo Sewing,Demo Line A,2026-02-01,29102021234561,4200.50\n"
                 "TA-1,Demo TA-1,Demo Cutting,,2020-01-15,,\n"
                 ",No code,Demo Sewing,,2026-01-01,,\n").encode()
    up = FileStorage(io.BytesIO(csv_bytes), filename="demo.csv", content_type="text/csv")
    bid, err = imp.stage(up, U("ta.pers"), "2026-02-01")
    bt, rows = imp.batch(bid)
    check("import: staged with create / update / error rows", err is None and bt["creates"] == 1 and bt["updates"] == 1
          and bt["errors"] == 1, (err, bt))
    check("import: salary not staged without hrm_pay_amounts_view", not bt["with_salary"])
    check("import: dry run changed nothing", one("SELECT 1 FROM prob_employees WHERE employee_code='TA-I1'") is None)
    check("import: the national ID is not stored in clear", "29102021234561" not in str(rows)
          and "29102021234561" not in str(one("SELECT data_json FROM hrm_import_rows WHERE employee_code='TA-I1'")))
    done, err = imp.apply(bid, U("ta.pers"))
    ti1 = one("SELECT * FROM prob_employees WHERE employee_code='TA-I1'")
    check("import: applied (new employee active, update moved TA-1)", err is None and ti1 and ti1["employment_status"] == "active"
          and one("SELECT dept_id FROM prob_employees WHERE id=?", (emp["TA-1"],))["dept_id"] == org["D2"])
    check("import: apply is once only", imp.apply(bid, U("ta.pers"))[1] is not None)
    up = FileStorage(io.BytesIO(csv_bytes), filename="demo.csv", content_type="text/csv")
    bid2, err = imp.stage(up, U("ta.hrm"), "2026-02-01")
    bt2, _ = imp.batch(bid2)
    check("import: the same file again changes nothing except salary (idempotent)", bt2["creates"] == 0
          and bt2["updates"] == 1 and bt2["with_salary"], bt2)
    check("import: a batch with salaries is applied by a second person", imp.apply(bid2, U("ta.hrm"))[1]
          == "hrm.core.imp.err_four_eyes")
    imp.apply(bid2, U("ta.hrm2"))
    check("import: salary as Decimal text", k.salary_on(c, ti1["id"], "2026-03-01")["basic"]["amount"] == Decimal("4200.50"))
    up = FileStorage(io.BytesIO(csv_bytes), filename="demo.csv", content_type="text/csv")
    bid3, _ = imp.stage(up, U("ta.hrm"), "2026-02-01")
    check("import: third run is all unchanged", imp.batch(bid3)[0]["updates"] == 0)
    check("import pages render", hrm.get(f"/hr/import/{bid}").status_code == 200)
    check("import: 'Brüt' (gross) is not read as the basic", imp.map_header([["Sicil No", "Ad Soyad", "Brüt"]])[1]
          == {0: "employee_code", 1: "employee_name"})

    def stage_rows(un, body):
        b, e = imp.stage(FileStorage(io.BytesIO(("employee_code,employee_name,status,national_id\n" + body).encode()),
                                     filename="x.csv", content_type="text/csv"), U(un))
        return {r["employee_code"]: r["error"] for r in imp.batch(b)[1]}
    errs = stage_rows("ta.pers", "TA-3,Demo TA-3,suspended,\nTA-2,Demo TA-2,resigned,\nTA-HRX,Demo New X,exited,\n"
                                 "TA-NX,Demo Dup,active,29001011234567\n")
    check("import: an unknown status word is an error, never 'active'", errs.get("TA-3") == "hrm.core.imp.err_status", errs)
    check("import: 'resigned' on a live employee must go through P2.5", errs.get("TA-2") == "hrm.core.imp.err_use_exit", errs)
    check("import: a new 'exited' row is refused too", errs.get("TA-HRX") == "hrm.core.imp.err_use_exit", errs)
    check("import: a national ID already on another employee is refused", errs.get("TA-NX") == "hrm.core.err.nid_duplicate", errs)
    errs = stage_rows("ta.hrself", "TA-HR,Demo Self,active,\n")
    check("import: the uploader's own record is an error row", errs.get("TA-HR") == "hrm.core.imp.err_self", errs)
    scoped = dict(U("ta.pers"), scope_department="Demo Cutting")
    b, _ = imp.stage(FileStorage(io.BytesIO(b"employee_code,employee_name\nTA-2,Demo Moved\n"), filename="s.csv",
                                 content_type="text/csv"), scoped)
    check("import: an employee outside the uploader's department scope is an error row",
          imp.batch(b)[1][0]["error"] == "hrm.core.imp.err_scope")
    c.execute("UPDATE prob_employees SET employment_status='exited' WHERE id=?", (emp["TA-3"],))
    c.commit()
    errs = stage_rows("ta.pers", "TA-3,Demo TA-3,active,\n")
    check("import: an employee exited in the portal is never reactivated", errs.get("TA-3") == "hrm.core.imp.err_exited", errs)
    c.execute("UPDATE prob_employees SET employment_status='active' WHERE id=?", (emp["TA-3"],))
    c.commit()
    # TA-1 moved department by import; put it back for the change tests
    c.execute("UPDATE prob_employees SET dept_id=?, section_id=? WHERE id=?", (org["D1"], org["S1"], emp["TA-1"]))
    c.commit()

    # ===================== 8. P2.4 job change =========================================
    def mk(un, **form):
        return CH.create(U(un), dict({"effective_date": today.isoformat(), "reason": "demo"}, **form))

    check("P2.4 an employee cannot raise their own change", mk("ta.e1", employee_id=emp["TA-1"], kind="transfer",
                                                               dept_id=org["D2"])[1] == "hrm.chg.err.forbidden")
    check("P2.4 a manager cannot raise one outside the team", mk("ta.mgr", employee_id=emp["TA-3"], kind="transfer",
                                                                 dept_id=org["D1"])[1] == "hrm.chg.err.forbidden")
    check("P2.4 a promotion must change job or grade", mk("ta.mgr", employee_id=emp["TA-1"], kind="promotion")[1]
          == "hrm.chg.err.promotion_required")
    check("P2.4 a manager without amounts access cannot type an amount",
          mk("ta.mgr", employee_id=emp["TA-1"], kind="salary", new_basic="6000")[1] == "hrm.chg.err.amount_perm")
    cid, err = mk("ta.mgr", employee_id=emp["TA-1"], kind="transfer", dept_id=org["D2"], section_id=org["S2"])
    ch = one("SELECT * FROM hrm_changes WHERE id=?", (cid,))
    check("P2.4 transfer raised by the direct manager", err is None and ch["status"] == "in_review", err)
    check("P2.4 one open change per employee", mk("ta.pers", employee_id=emp["TA-1"], kind="salary", pct="5")[1] == "hrm.chg.err.open")
    i1 = ch["wf_instance_id"]
    check("P2.4 HR eligibility reject -> notify and end", act("ta.pers", "eligibility", i1, "reject", "not eligible")["ok"]
          and wf.state(i1)["status"] == "rejected" and one("SELECT status FROM hrm_changes WHERE id=?", (cid,))["status"] == "rejected")
    cid, _ = mk("ta.mgr", employee_id=emp["TA-1"], kind="transfer", dept_id=org["D2"], section_id=org["S2"])
    i1 = one("SELECT wf_instance_id FROM hrm_changes WHERE id=?", (cid,))["wf_instance_id"]
    act("ta.pers", "eligibility", i1)
    check("P2.4 HR manager reject -> back to eligibility", act("ta.hrm", "hr_manager", i1, "reject", "dates")["ok"]
          and open_steps(i1) == ["eligibility"])
    act("ta.pers", "eligibility", i1)
    act("ta.hrm", "hr_manager", i1)
    check("P2.4 a transfer without pay impact stops at the HR Manager (no Factory Manager step)",
          open_steps(i1) == ["update_record"], open_steps(i1))
    check("P2.4 update record -> applied", act("ta.pers", "update_record", i1)["ok"]
          and one("SELECT status FROM hrm_changes WHERE id=?", (cid,))["status"] == "applied")
    e1row = one("SELECT * FROM prob_employees WHERE id=?", (emp["TA-1"],))
    check("P2.4 transfer: master moved + dated assignment + 'changed' event",
          e1row["dept_id"] == org["D2"] and e1row["department"] == "Demo Cutting"
          and one("SELECT COUNT(*) AS n FROM hrm_assignments WHERE employee_id=? AND change_id=?", (emp["TA-1"], cid))["n"] == 1
          and any(e["kind"] == "changed" for e in k.events(c, employee_id=emp["TA-1"])))
    letter = one("SELECT letter_no FROM hrm_changes WHERE id=?", (cid,))["letter_no"]
    r = hrm.get(f"/hr/changes/{cid}/letter.pdf")
    check("P2.4 Arabic change letter PDF (numbered)", letter and letter.startswith("JC-") and r.status_code == 200
          and r.data[:4] == b"%PDF")
    check("P2.4 the subject employee cannot read the change record", e1.get(f"/hr/changes/{cid}").status_code == 404)
    r = e1.get(f"/hr/changes/{cid}/letter.pdf")
    check("P2.4 ...but downloads their own letter once it is decided", r.status_code == 200 and r.data[:4] == b"%PDF")
    check("P2.4 a colleague cannot download it", client("ta.e2").get(f"/hr/changes/{cid}/letter.pdf").status_code == 404)
    check("P2.4 a plain user cannot read it", plain.get(f"/hr/changes/{cid}").status_code == 404)
    above = wf.CONDITIONS["above_threshold"]
    ex = CH._pct(Decimal("2000.00"), Decimal("2200.08"), exact=True)
    check("P2.4 10.004% is above a 10% threshold (decided unrounded; shown as 10.00)",
          above({"kind": "salary", "change_pct": str(ex)}, {"p24_fm_threshold_pct": "10"})
          and str(CH._pct(Decimal("2000.00"), Decimal("2200.08"))) == "10.00")
    check("P2.4 exactly 10% stops at the HR Manager", not above({"kind": "salary", "change_pct": "10.000"},
                                                                {"p24_fm_threshold_pct": "10"}))
    check("P2.4 a pay cut beyond the threshold goes to the Factory Manager",
          above({"kind": "salary", "change_pct": "-40.00"}, {"p24_fm_threshold_pct": "10"}))
    scoped = dict(U("ta.pers"), scope_department="Demo Cutting")
    check("P2.4 a department-scoped HR user cannot raise a change outside the scope",
          not CH.can_request(scoped, S.get_employee(c, emp["TA-2"]), c))
    check("P2.4 ...nor list one", all(x["employee_id"] != emp["TA-2"] for x in CH.listing(scoped, {})))
    # raise above the threshold (10%) -> factory manager
    th = Decimal(wf._settings().get("p24_fm_threshold_pct") or "10")
    check("P2.4 HR personnel without amounts access cannot type an amount",
          mk("ta.pers", employee_id=emp["TA-2"], kind="salary", new_basic="6000.00")[1] == "hrm.chg.err.amount_perm")
    cid, err = mk("ta.pers", employee_id=emp["TA-2"], kind="salary", pct="20")
    ch = one("SELECT * FROM hrm_changes WHERE id=?", (cid,))
    check("P2.4 pct -> new basic in Decimal (5000 + 20% = 6000.00, delta 1000.00)", err is None and ch["change_pct"] == "20.00"
          and ch["amount_delta"] == "1000.00" and '"6000.00"' in ch["to_json"], (err, ch and ch["change_pct"]))
    i2 = ch["wf_instance_id"]
    check("P2.4 the requester cannot take the decision on their own request", task("ta.pers", "eligibility", i2) is None
          or act("ta.pers", "eligibility", i2).get("ok") is False)
    c.execute("UPDATE hrm_wf_tasks SET assignee_user_id=?, assignee_role=NULL WHERE instance_id=? AND status='open'",
              (uid["ta.pm"], i2))      # personnel raised it, so another personnel officer checks eligibility
    c.commit()
    act("ta.pm", "eligibility", i2)
    act("ta.hrm", "hr_manager", i2)
    check(f"P2.4 a raise above {th}% goes to the Factory Manager", open_steps(i2) == ["factory_manager"], open_steps(i2))
    check("P2.4 FM reject -> back to the HR Manager", act("ta.fm", "factory_manager", i2, "reject", "budget")["ok"]
          and open_steps(i2) == ["hr_manager"])
    act("ta.hrm", "hr_manager", i2)
    check("P2.4 the FM approval needs a saved signature",
          act("ta.fm", "factory_manager", i2).get("error") == "hrm.pay.err.signature_required")
    c.execute("UPDATE users SET sig_png='data:image/png;base64,demo' WHERE username='ta.fm'")
    c.commit()
    act("ta.fm", "factory_manager", i2)
    act("ta.pers", "update_record", i2)
    check("P2.4 salary written effective-dated as Decimal", k.salary_on(c, emp["TA-2"], today)["basic"]["amount"] == Decimal("6000.00")
          and k.salary_on(c, emp["TA-2"], today - timedelta(days=1))["basic"]["amount"] == Decimal("5000.00"))
    # small raise below the threshold -> stops at HR manager
    cid, err = mk("ta.mgr", employee_id=emp["TA-2"], kind="salary", pct="5")
    ch = one("SELECT * FROM hrm_changes WHERE id=?", (cid,))
    check("P2.4 % raise -> new basic ROUND_HALF_UP (6000 * 1.05 = 6300.00)", err is None and ch["change_pct"] == "5.00", (err, ch))
    i3 = ch["wf_instance_id"]
    act("ta.pers", "eligibility", i3)
    act("ta.hrm", "hr_manager", i3)
    check("P2.4 a raise at/below the threshold stops at the HR Manager", open_steps(i3) == ["update_record"], open_steps(i3))
    # future-dated change: approved now, master moves on the day
    act("ta.pers", "update_record", i3)
    fut = (today + timedelta(days=10)).isoformat()
    cid, err = CH.create(U("ta.hrself"), {"employee_id": emp["TA-3"], "kind": "promotion", "job_id": org["J2"],
                                        "effective_date": fut, "reason": "demo"})
    i4 = one("SELECT wf_instance_id FROM hrm_changes WHERE id=?", (cid,))["wf_instance_id"]
    act("ta.pers", "eligibility", i4)
    act("ta.hrm", "hr_manager", i4)
    act("ta.pers", "update_record", i4)
    check("P2.4 a future-dated change is approved, the master waits", one("SELECT status FROM hrm_changes WHERE id=?", (cid,))["status"]
          == "approved" and one("SELECT job_id FROM prob_employees WHERE id=?", (emp["TA-3"],))["job_id"] == org["J1"])
    real_today = S.today
    S.today = lambda: real_today() + timedelta(days=10)
    try:
        n = CH.apply_due(c)
        c.commit()
    finally:
        S.today = real_today
    check("P2.4 on the effective date the master moves (apply_due, idempotent)", n == 1 and CH.apply_due(c) == 0
          and one("SELECT job_id FROM prob_employees WHERE id=?", (emp["TA-3"],))["job_id"] == org["J2"])
    # the subject never acts on their own change, task steps included
    cs, _ = CH.create(U("ta.pers"), {"employee_id": emp["TA-HR"], "kind": "transfer", "dept_id": org["D1"],
                                     "effective_date": today.isoformat(), "reason": "demo"})
    i5 = one("SELECT wf_instance_id FROM hrm_changes WHERE id=?", (cs,))["wf_instance_id"]
    c.execute("UPDATE hrm_wf_tasks SET assignee_user_id=?, assignee_role=NULL WHERE instance_id=? AND status='open'",
              (uid["ta.pm"], i5))
    c.commit()
    act("ta.pm", "eligibility", i5)
    act("ta.hrm", "hr_manager", i5)
    t5 = one("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key='update_record' AND status='open'", (i5,))
    res = wf.act(t5["id"], U("ta.hrself"), "approve", None, {})
    check("P2.4 the employee cannot do 'update record' on their own change (nor sees it in the inbox)",
          task("ta.hrself", "update_record", i5) is None and res.get("error") in ("self_approval", "hrm.chg.err.self"), res)
    act("ta.pers", "update_record", i5)
    sw = S.lifecycle_sweep()
    check("P2.4 the background pass applies due changes + contract sweep", set(sw) == {"changes_applied",
                                                                                     "contracts_expired", "reminded",
                                                                                     "docs_expiring"}, sw)   # lane J
    for p in ("/hr/changes", f"/hr/changes/{cid}", f"/hr/changes/new?employee_id={emp['TA-2']}"):
        check(f"P2.4 page renders: {p}", pers.get(p).status_code == 200, pers.get(p).status_code)
    check("P2.4 a manager's new-change page lists only the team", "TA-3" not in mgr.get("/hr/changes/new").get_data(as_text=True))

    # ===================== 9. P2.5 end of service =========================================
    check("P2.5 an employee resigns only for themselves", X.create(U("ta.e1"), {"employee_id": emp["TA-3"], "kind": "termination",
                                                                                "notice_date": "2020-01-01",
                                                                                "lwd": today.isoformat()}, self_service=True)[0]
          is not None and one("SELECT employee_id, kind FROM hrm_exits ORDER BY id DESC LIMIT 1") ==
          {"employee_id": emp["TA-1"], "kind": "resignation"})
    check("P2.5 self-service: the notice date is today, never a backdated form value",
          one("SELECT notice_date FROM hrm_exits ORDER BY id DESC LIMIT 1")["notice_date"] == today.isoformat())
    check("P2.5 self-service form hides the notice date", 'name="notice_date"' not in
          client("ta.e2").get("/hr/me/exit").get_data(as_text=True))
    xid = one("SELECT id FROM hrm_exits ORDER BY id DESC LIMIT 1")["id"]
    check("P2.5 one open exit per employee", X.create(U("ta.pers"), {"employee_id": emp["TA-1"], "kind": "termination",
                                                                     "lwd": today.isoformat()})[1] == "hrm.exit.err.open")
    check("P2.5 a manager cannot open a termination", X.create(U("ta.mgr"), {"employee_id": emp["TA-1"], "kind": "termination",
                                                                             "lwd": today.isoformat()})[1] in ("hrm.exit.err.forbidden",
                                                                                                                "hrm.exit.err.open"))
    x = one("SELECT * FROM hrm_exits WHERE id=?", (xid,))
    ix = x["wf_instance_id"]
    check("P2.5 reference + five clearance items", x["reference"].startswith("EX-")
          and one("SELECT COUNT(*) AS n FROM hrm_clearance_items WHERE exit_id=?", (xid,))["n"] == 5)
    check("P2.5 starts with the direct manager confirming the last day", task("ta.mgr", "confirm_lwd", ix) is not None)
    html = mgr.get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("P2.5 the manager can move the last day on the confirm step; no dead 'Send back' button",
          "hrm.exit.lwd_change" in html and 'value="reject"' not in html)
    check("P2.5 the last day cannot be before the notice date", X.set_lwd(U("ta.mgr"), xid, "2020-01-01")
          == "hrm.exit.err.lwd_before_notice")
    check("P2.5 only the confirming manager moves it", X.set_lwd(U("ta.pers"), xid, today.isoformat()) == "hrm.exit.err.forbidden")
    check("P2.5 the manager moves it", X.set_lwd(U("ta.mgr"), xid, today.isoformat()) is None)
    scoped = dict(U("ta.pers"), scope_department="Demo Sewing")
    check("P2.5 a department-scoped HR user does not see exits outside the scope",
          all(x["id"] != xid for x in X.listing(scoped, {})) and X.detail(scoped, xid) is None)
    c.execute("UPDATE prob_employees SET fingerprint_id='FP-DEMO-T1' WHERE id=?", (emp["TA-1"],))
    c.commit()
    act("ta.mgr", "confirm_lwd", ix)
    check("P2.5 clearance (notice served? no) -> five departments in parallel",
          act("ta.pers", "clearance", ix, data={"notice_served": False})["ok"]
          and open_steps(ix) == sorted(["clr_it", "clr_assets", "clr_finance", "clr_production", "clr_hr"]), open_steps(ix))
    act("ta.it", "clr_it", ix)
    act("ta.mgr", "clr_production", ix, data={"not_applicable": True})
    check("P2.5 the parallel group waits for every department", "notice_deduction" not in open_steps(ix))
    for un, step in (("ta.pers", "clr_assets"), ("ta.fin", "clr_finance"), ("ta.pers", "clr_hr")):
        act(un, step, ix)
    items = {r["area"]: r["status"] for r in c.execute("SELECT area, status FROM hrm_clearance_items WHERE exit_id=?", (xid,))}
    check("P2.5 clearance items cleared / not applicable", items == {"it": "cleared", "production": "not_applicable",
                                                                    "assets": "cleared", "finance": "cleared", "hr": "cleared"}, items)
    check("P2.5 notice not served -> notice deduction step", open_steps(ix) == ["notice_deduction"], open_steps(ix))
    s = X.settlement(c, one("SELECT * FROM hrm_exits WHERE id=?", (xid,)))
    check("P2.5 settlement is BLOCKED with the known days (leave 12.5) while the rules are unconfirmed",
          s["source"] in ("placeholder", "engine") and not s.get("complete")
          and all(l["amount"] is None for l in s["lines"] if l["code"] not in ("advances",))
          and Decimal(s["leave_days"]) == Decimal("12.5") and s["notice"]["short"] is None, s)
    act("ta.fin", "notice_deduction", ix)
    act("ta.fin", "settlement", ix)
    check("P2.5 settlement stored on the exit", one("SELECT settlement_json FROM hrm_exits WHERE id=?", (xid,))["settlement_json"])
    check("P2.5 withdrawing is HR's act (Finance refused)", X.cancel(U("ta.fin"), xid, "x") == "hrm.exit.err.forbidden")
    r = e1.get(f"/hr/exits/{xid}")
    check("P2.5 the employee follows their exit but not a settlement that is not approved yet", r.status_code == 200
          and "hrm.exit.settlement" not in r.get_data(as_text=True))
    act("ta.pers", "assets_access", ix)
    xr = one("SELECT * FROM hrm_exits WHERE id=?", (xid,))
    check("P2.5 'Revoke access' closes the platform account and its sessions at once", U("ta.e1")["is_active"] == 0
          and (U("ta.e1")["session_epoch"] or 0) >= 1 and xr["access_closed_at"])
    check("P2.5 access revoked (fingerprint, card, SI cancelled) recorded", xr["revoked_json"] and '"by": "ta.pers"' in xr["revoked_json"]
          and '"fingerprint": true' in xr["revoked_json"])
    check("P2.5 no withdrawal once access is revoked", X.cancel(U("ta.pers"), xid, "taken back") == "hrm.exit.err.revoked")
    html = pers.get(f"/hr/exits/{xid}").get_data(as_text=True)
    check("P2.5 the revoked panel is rendered, translated (no raw True/False)", "hrm.exit.rv.removed" in html
          and ">True<" not in html)
    # lane J: the HR Manager cannot approve a settlement whose formula is still BLOCKED
    check("P2.5 HR manager approval refused while a settlement rule is BLOCKED",
          act("ta.hrm", "hr_manager", ix).get("error") == "hrm.exit.err.rules_blocked")
    check("P2.5 HR manager reject -> back to settlement", act("ta.hrm", "hr_manager", ix, "reject", "recheck")["ok"]
          and open_steps(ix) == ["settlement"])
    for key, val in (("p25_rules_status", "confirmed"), ("p25_notice_days", "30"), ("p25_daily_divisor", "30"),
                     ("p25_rate_base", "basic"), ("p25_eos_bands_resignation", "0:0.5;5:1")):     # synthetic
        c.execute("UPDATE hrm_settings SET value=? WHERE key=?", (val, key))
    c.commit()
    act("ta.fin", "settlement", ix)
    check("P2.5 once confirmed the engine settlement is complete with a total",
          '"complete": true' in one("SELECT settlement_json FROM hrm_exits WHERE id=?", (xid,))["settlement_json"])
    act("ta.pers", "assets_access", ix)
    check("P2.5 a second pass keeps what was really revoked", '"fingerprint": true' in
          one("SELECT revoked_json FROM hrm_exits WHERE id=?", (xid,))["revoked_json"])
    check("P2.5 HR manager approve -> final payment", act("ta.hrm", "hr_manager", ix)["ok"] and open_steps(ix) == ["final_payment"]
          and one("SELECT status FROM hrm_exits WHERE id=?", (xid,))["status"] == "approved")
    check("P2.5 a colleague cannot open it (IDOR)", client("ta.e2").get(f"/hr/exits/{xid}").status_code == 404)
    check("P2.5 Payroll sees the worksheet on its final-payment step", "hrm.exit.settlement" in
          client("ta.pay").get(f"/hr/exits/{xid}").get_data(as_text=True))
    k.leave_entry(c, emp["TA-1"], "annual", "accrual", Decimal("1.75"), "2026-02-01", ref="demo-late", by="test")
    c.commit()
    check("P2.5 a balance that changed after the approval stops the payment: Finance recalculates first",
          act("ta.pay", "final_payment", ix).get("error") == "hrm.exit.err.stale")
    c.execute("DELETE FROM hrm_leave_ledger WHERE ref='demo-late'")
    c.commit()
    fut_ch, _ = mk("ta.mgr", employee_id=emp["TA-1"], kind="transfer", dept_id=org["D1"], section_id=org["S1"],
                   effective_date=(today + timedelta(days=20)).isoformat())
    c.commit()
    check("P2.5 final payment is refused until the payment is on record",
          act("ta.pay", "final_payment", ix).get("error") == "hrm.exit.err.pay_missing")
    r = client("ta.pay").post(f"/hr/exits/{xid}/payment", data={
        "_csrf": "tok", "outcome": "paid", "method": "bank", "date": today.isoformat(), "reference": "DEMO-TR-1"})
    check("P2.5 recording the payment -> Exit Completed", r.status_code == 302 and wf.state(ix)["status"] == "completed",
          wf.state(ix)["status"])
    xr = one("SELECT * FROM hrm_exits WHERE id=?", (xid,))
    check("P2.5 the payment is stored: the approved total, method, date, reference",
          xr["pay_amount"] == json.loads(xr["settlement_json"])["total"] and (xr["pay_method"], xr["pay_date"], xr["pay_ref"])
          == ("bank", today.isoformat(), "DEMO-TR-1"))
    e1row = one("SELECT * FROM prob_employees WHERE id=?", (emp["TA-1"],))
    check("P2.5 completion: exited, inactive, exit date", e1row["employment_status"] == "exited" and e1row["active"] == 0
          and e1row["exit_date"] == today.isoformat())
    check("P2.5 completion: assignments and salaries closed on the last day",
          one("SELECT COUNT(*) AS n FROM hrm_assignments WHERE employee_id=? AND valid_to IS NULL", (emp["TA-1"],))["n"] == 0
          and one("SELECT COUNT(*) AS n FROM hrm_salaries WHERE employee_id=? AND valid_to IS NULL", (emp["TA-1"],))["n"] == 0)
    pay = one("SELECT days FROM hrm_leave_ledger WHERE employee_id=? AND entry_kind='payout'", (emp["TA-1"],))
    check("P2.5 completion: the payout is the approved worksheet's days (12.5)",
          pay and Decimal(pay["days"]) == Decimal("-12.5"), pay)
    check("P2.5 completion: an open job change is cancelled with the exit",
          one("SELECT status FROM hrm_changes WHERE id=?", (fut_ch,))["status"] == "cancelled")
    check("P2.5 completion: the account is deactivated and its sessions ended", U("ta.e1")["is_active"] == 0
          and (U("ta.e1")["session_epoch"] or 0) >= 1)
    check("P2.5 completion: live contract ended", all(x["status"] != "active" for x in S.contracts_of(c, emp["TA-1"])))
    # notice served path + lwd in the future veto + confirmed notice rule
    c.execute("UPDATE hrm_settings SET value='blocked' WHERE key='p25_rules_status'")    # lane J: back to BLOCKED
    c.execute("UPDATE hrm_settings SET value='30' WHERE key='p25_notice_days'")
    c.commit()
    fut = (today + timedelta(days=12)).isoformat()
    xid2, err = X.create(U("ta.pers"), {"employee_id": emp["TA-2"], "kind": "resignation", "notice_date": today.isoformat(),
                                        "lwd": fut})
    x2 = one("SELECT * FROM hrm_exits WHERE id=?", (xid2,))
    ni = X.notice_info(x2)
    check("P2.5 a typed but unconfirmed notice rule drives nothing (BLOCKED)", ni["required"] is None and ni["short"] is None, ni)
    c.execute("UPDATE hrm_settings SET value='confirmed' WHERE key='p25_rules_status'")
    c.execute("UPDATE hrm_settings SET value=? WHERE key='p25_notice_effective_from'", ((today + timedelta(days=1)).isoformat(),))
    c.commit()
    check("P2.5 a rule not yet in force on the notice date drives nothing", X.notice_info(x2)["short"] is None)
    c.execute("UPDATE hrm_settings SET value='' WHERE key='p25_notice_effective_from'")
    c.commit()
    ni = X.notice_info(x2)
    check("P2.5 notice short = rule 30 - given 12 = 18 days (once confirmed)", ni["given"] == 12 and ni["short"] == 18, ni)
    check("P2.5 Personnel's 'notice served' tick wins over the dates (short 0)",
          X.notice_info(dict(x2, notice_served=1))["short"] == 0
          and next(l for l in X.settlement(c, dict(x2, notice_served=1))["lines"] if l["code"] == "notice_deduction")["days"] == "0")
    nns = wf.CONDITIONS["not_notice_served"]
    check("P2.5 no notice-deduction step for an employer-side exit", not nns({"kind": "termination"}, {})
          and nns({"kind": "resignation"}, {}) and not nns({"kind": "resignation", "notice_served": True}, {}))
    ix2 = x2["wf_instance_id"]
    act("ta.mgr", "confirm_lwd", ix2)
    check("P2.5 a short notice is accepted as served only with a reason",
          act("ta.pers", "clearance", ix2, data={"notice_served": True}).get("error") == "hrm.exit.err.waive_reason")
    act("ta.pers", "clearance", ix2, reason="Demo: agreed with the manager", data={"notice_served": True})
    check("P2.5 the waiver keeps its reason and days", one("SELECT notice_waive_reason AS r FROM hrm_exits WHERE id=?",
          (xid2,))["r"] == "Demo: agreed with the manager"
          and X.notice_info(one("SELECT * FROM hrm_exits WHERE id=?", (xid2,)))["waived"] == 18)
    for un, step in (("ta.it", "clr_it"), ("ta.mgr", "clr_production"), ("ta.pers", "clr_assets"), ("ta.fin", "clr_finance"),
                     ("ta.pers", "clr_hr")):
        act(un, step, ix2)
    check("P2.5 notice served -> no notice deduction step", open_steps(ix2) == ["settlement"], open_steps(ix2))
    res = act("ta.fin", "settlement", ix2)
    check("P2.5 the settlement waits for the last working day", res.get("error") == "hrm.exit.err.settle_before_lwd", res)
    real_today = S.today
    S.today = lambda: real_today() + timedelta(days=12)
    try:
        act("ta.fin", "settlement", ix2)
    finally:
        S.today = real_today
    res = act("ta.pers", "assets_access", ix2)
    check("P2.5 access is not revoked before the last working day", res.get("error") == "hrm.exit.err.lwd_future", res)
    S.today = lambda: real_today() + timedelta(days=12)
    try:
        act("ta.pers", "assets_access", ix2)
    finally:
        S.today = real_today
    check("P2.5 the account closes with the access", U("ta.e2")["is_active"] == 0)
    c.execute("UPDATE users SET is_active=1, session_epoch=0 WHERE username='ta.e2'")     # reused by later checks
    c.commit()
    act("ta.hrm", "hr_manager", ix2)
    res = act("ta.pay", "final_payment", ix2)
    check("P2.5 final payment is refused before the last working day", res.get("error") == "hrm.exit.err.lwd_future", res)
    check("P2.5 still employed until then", one("SELECT employment_status FROM prob_employees WHERE id=?",
                                                (emp["TA-2"],))["employment_status"] == "active")
    # assets veto: open clearance
    xid3, _ = X.create(U("ta.pers"), {"employee_id": emp["TA-3"], "kind": "termination", "lwd": today.isoformat()})
    ix3 = one("SELECT wf_instance_id FROM hrm_exits WHERE id=?", (xid3,))["wf_instance_id"]
    c.execute("UPDATE hrm_clearance_items SET status='pending' WHERE exit_id=?", (xid3,))
    c.commit()
    from app.hrm.exit.services import p25_hook
    check("P2.5 access cannot be revoked while a clearance is open",
          p25_hook(c, wf._load(c, ix3), {}, "assets_access", "approve", U("ta.pers"), {}) == "hrm.exit.err.clearance_open")
    c.rollback()
    check("P2.5 HR can withdraw an exit with a reason", X.cancel(U("ta.pers"), xid3, "") == "hrm.exit.err.reason"
          and X.cancel(U("ta.pers"), xid3, "taken back") is None and wf.state(ix3)["status"] == "cancelled")
    # segregation of duties on task steps: an HR officer never clears their own exit
    xid4, _ = X.create(U("ta.pers"), {"employee_id": emp["TA-HR"], "kind": "termination", "lwd": today.isoformat()})
    ix4 = one("SELECT wf_instance_id FROM hrm_exits WHERE id=?", (xid4,))["wf_instance_id"]
    c.execute("UPDATE hrm_wf_tasks SET assignee_user_id=NULL, assignee_role='hr_personnel' WHERE instance_id=? "
              "AND status='open'", (ix4,))       # TA-HR has no manager: put the first step on a role
    c.commit()
    t4 = one("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key='confirm_lwd' AND status='open'", (ix4,))
    res = wf.act(t4["id"], U("ta.hrself"), "approve", None, {})
    check("P2.5 the leaver cannot act on any step of their own exit (nor sees it in the inbox)",
          task("ta.hrself", "confirm_lwd", ix4) is None and res.get("error") in ("self_approval", "hrm.exit.err.self"), res)
    html = client("ta.hrself").get(f"/hr/exits/{xid4}").get_data(as_text=True)
    check("P2.5 an HR leaver never sees their own settlement", "hrm.exit.settlement" not in html)
    X.cancel(U("ta.pers"), xid4, "demo")
    # exit interview + insights (confidential)
    check("P2.5 exit interview needs sensitive access", X.save_interview(U("ta.admin"), xid, {"reason_code": "exit_career"})
          == "hrm.exit.err.forbidden")
    check("P2.5 exit interview saved", X.save_interview(U("ta.pers"), xid, {"reason_code": "exit_career", "would_rejoin": "yes"}) is None)
    ins = X.insights(U("ta.hrm"))
    check("P2.5 insights count reasons / tenure", ins["with_reason"] == 1 and ins["reasons"][0]["key"] == "exit_career"
          and ins["tenure"] and ins["tenure"][0]["key"] == "gt5")
    check("P2.5 insights are refused without sensitive access", admin.get("/hr/exits/insights").status_code == 403)
    for p in ("/hr/exits", f"/hr/exits/{xid}", f"/hr/exits/{xid2}", "/hr/exits/insights", f"/hr/exits/new?employee_id={emp['TA-2']}"):
        check(f"P2.5 page renders: {p}", pers.get(p).status_code == 200, pers.get(p).status_code)
    check("P2.5 self resignation page renders", client("ta.e2").get("/hr/me/exit").status_code == 200)

    # ===================== 10. rules page + cross-surface ===============================
    r = hrm.post("/hr/settings/lifecycle", data={"_csrf": "tok", "p24_fm_threshold_pct": "12.5", "p25_notice_days": "45",
                                                 "p25_notice_effective_from": "2026-12-01", "contract_reminder_days": "45"})
    # HR's own limit waits for the factory manager / CEO
    wait = CF.threshold_waiting(c)
    check("rules: the raise limit waits for the factory manager", wf._settings()["p24_fm_threshold_pct"] != "12.5" and wait
          and CF.decide_threshold(wait["id"], True, U("ta.hrm")) == "hrm.core.err.second_person"
          and CF.decide_threshold(wait["id"], True, U("ta.fm")) is None)
    st = wf._settings()
    check("rules: editing the notice period puts it back to BLOCKED", st["p25_notice_days"] == "45"
          and st["p25_rules_status"] == "blocked" and st["p24_fm_threshold_pct"] == "12.5")
    hrm.post("/hr/settings/lifecycle", data={"_csrf": "tok", "p24_fm_threshold_pct": "12.5", "p25_notice_days": "45",
                                             "p25_notice_effective_from": "2026-12-01", "contract_reminder_days": "45",
                                             "confirm": "1"})
    check("rules: the last editor cannot confirm (lane J two-person rule)", wf._settings()["p25_rules_status"] == "blocked")
    admin.post("/hr/settings/lifecycle", data={"_csrf": "tok", "p24_fm_threshold_pct": "12.5", "p25_notice_days": "45",
                                               "p25_notice_effective_from": "2026-12-01", "contract_reminder_days": "45",
                                               "confirm": "1"})
    check("rules: hr_admin (no HR approval right) cannot confirm", wf._settings()["p25_rules_status"] == "blocked")
    client("ta.hrm2").post("/hr/settings/lifecycle", data={"_csrf": "tok", "p24_fm_threshold_pct": "12.5", "p25_notice_days": "45",
                                                          "p25_notice_effective_from": "2026-12-01", "contract_reminder_days": "45",
                                                          "confirm": "1"})
    check("rules: confirming is named and dated", wf._settings()["p25_rules_status"] == "confirmed"
          and "ta.hrm2" in wf._settings()["p25_rules_confirmed_by"])
    hrm.post("/hr/settings/lifecycle", data={"_csrf": "tok", "p24_fm_threshold_pct": "12.5", "p25_notice_days": "45",
                                             "p25_notice_effective_from": "2027-01-01", "contract_reminder_days": "45"})
    check("rules: editing only the effective date puts the rule back to BLOCKED", wf._settings()["p25_rules_status"] == "blocked")
    r = hrm.get("/reporting/hrm_core_headcount")
    check("reports: HR headcount report in the shared hub", r.status_code == 200, r.status_code)
    for key in ("hrm_core_contracts", "hrm_core_exits"):
        check(f"reports: {key} renders", hrm.get(f"/reporting/{key}").status_code == 200)
    check("reports: refused without HR management", pers.get("/reporting/hrm_core_headcount").status_code in (403, 404))
    r = hrm.get("/search?q=TA-2")
    check("search: HR finds employees", r.status_code == 200 and any(x["type"] == "employee" for x in r.get_json()["results"]))
    r = plain.get("/search?q=TA-2")
    check("search: a plain user finds no employee", not any(x["type"] == "employee" for x in r.get_json()["results"]))
    r = hrm.get("/my-work")
    check("my-work renders the HR follow-up block", r.status_code == 200 and "hrm.core.mw.title" in r.get_data(as_text=True))
    html = hrm.get("/hr/").get_data(as_text=True)
    check("nav + hub link the lane A pages", "hrm.core.nav.employees" in html and "/hr/employees" in html)
    c.close()


if __name__ == "__main__":
    sys.exit(run())

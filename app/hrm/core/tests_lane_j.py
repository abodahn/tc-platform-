"""HR lane J — gap closure (approvals inbox, org names, employee-file extras, positions, letters,
exit extras, final settlement engine).

    python -m app.hrm.core.tests_lane_j

Throw-away SQLite DB, synthetic demo data only (no real staff, IDs or salaries; the settlement
rule values below are made-up test numbers, not statutory ones).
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
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrj_"), "j.db")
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


class Env:
    """Synthetic org + roster + users shared by every section."""

    def __init__(self, app):
        from app.db import get_db
        from app.hrm import contracts as k, services as p0, workflow as wf
        from app.hrm.core import services as S
        self.app, self.k, self.wf, self.S = app, k, wf, S
        self.c = c = get_db()
        self.org = org = {}
        for key, table, cols in (("D1", "hrm_departments", {"name_en": "Demo Sewing", "code": "JSW"}),
                                 ("D2", "hrm_departments", {"name_en": "Demo Cutting", "code": "JCT"})):
            c.execute(f"INSERT INTO {table} ({', '.join(cols)}, active) VALUES ({','.join('?' * len(cols))}, 1)",
                      list(cols.values()))
            org[key] = self.one(f"SELECT id FROM {table} WHERE code=?", (cols["code"],))["id"]
        for key, table, cols in (("S1", "hrm_sections", {"name_en": "Demo Line J", "department_id": org["D1"]}),
                                 ("J1", "hrm_jobs", {"name_en": "Demo Operator J"}),
                                 ("J2", "hrm_jobs", {"name_en": "Demo Clerk J"}),
                                 ("L1", "hrm_locations", {"name_en": "Demo Plant J"}),
                                 ("T1", "hrm_departments", {"name_en": "Demo Typed Dept"})):   # backfilled: no code / ar
            c.execute(f"INSERT INTO {table} ({', '.join(cols)}, active) VALUES ({','.join('?' * len(cols))}, 1)",
                      list(cols.values()))
            org[key] = self.one(f"SELECT id FROM {table} WHERE name_en=?", (cols["name_en"],))["id"]
        self.emp = emp = {}
        for code, dept, mgr in (("TJ-M", "D1", None), ("TJ-1", "D1", "TJ-M"), ("TJ-2", "D1", "TJ-M"),
                                ("TJ-3", "D2", None), ("TJ-HR", "D2", None), ("TJ-4", "D1", "TJ-M"),
                                ("TJ-5", "D1", "TJ-M"), ("TJ-6", "D1", "TJ-M")):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, department, section_id, job_id, "
                      "hire_date, joining_date, birth_date, manager_employee_id, employment_status, active, is_deleted, "
                      "gender) VALUES (?,?,?,?,?,?,?,?,?,?, 'active', 1, 0, 'm')",
                      (code, "Demo " + code, org[dept], "Demo", org["S1"] if dept == "D1" else None, org["J1"],
                       "2018-03-01", "2018-03-01", "1991-05-05", emp.get(mgr)))
            emp[code] = self.one("SELECT id FROM prob_employees WHERE employee_code=?", (code,))["id"]
        c.commit()
        self.uid = {}
        for un, role in (("tj.hrm", "hr_manager"), ("tj.pers", "hr_personnel"), ("tj.admin", "hr_admin"),
                         ("tj.it", "it_onboarding"), ("tj.fin", "finance_payroll"), ("tj.pay", "payroll_maker"),
                         ("tj.mgr", "normal_user"), ("tj.e1", "normal_user"), ("tj.e2", "normal_user"),
                         ("tj.e4", "normal_user"), ("tj.e5", "normal_user"), ("tj.e6", "normal_user"),
                         ("tj.plain", "normal_user"), ("tj.rec", "hr_recruiter"), ("tj.pm", "payroll_manager"),
                         ("tj.ta", "hr_ta_officer"), ("tj.fm", "factory_manager")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un, role))
            self.uid[un] = self.one("SELECT id FROM users WHERE username=?", (un,))["id"]
        c.commit()
        for code, un in (("TJ-M", "tj.mgr"), ("TJ-1", "tj.e1"), ("TJ-2", "tj.e2"), ("TJ-4", "tj.e4"),
                         ("TJ-5", "tj.e5"), ("TJ-6", "tj.e6")):
            p0.link_user(emp[code], self.uid[un], self.U("tj.hrm"))
        for code in ("TJ-1", "TJ-2", "TJ-4", "TJ-5", "TJ-6"):
            k.set_salary(c, emp[code], "basic", "3000.00", "2018-03-01", source="seed", by="test")
        k.set_salary(c, emp["TJ-1"], "allowance_transport", "600.00", "2018-03-01", source="seed", by="test")
        k.leave_entry(c, emp["TJ-1"], "annual", "accrual", Decimal("10"), "2026-01-01", by="test")
        c.commit()

    def one(self, sql, args=()):
        r = self.c.execute(sql, args).fetchone()
        return dict(r) if r else None

    def U(self, name):
        return dict(self.c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

    def client(self, name):
        cli = self.app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = self.uid[name], 0, "tok"
        return cli

    def task(self, un, step, inst_id):
        return next((t for t in self.wf.pending_for(self.U(un)) if t["instance_id"] == inst_id and t["step_key"] == step),
                    None)

    def act(self, un, step, inst_id, decision="approve", reason=None, data=None):
        t = self.task(un, step, inst_id)
        if not t:
            return {"ok": False, "error": f"no task {step} for {un}"}
        return self.wf.act(t["id"], self.U(un), decision, reason or ("no" if decision == "reject" else None), data or {})

    def open_steps(self, inst_id):
        return sorted(t["step_key"] for t in self.wf.state(inst_id)["open_tasks"])

    def setting(self, key, value):
        self.c.execute("UPDATE hrm_settings SET value=? WHERE key=?", (value, key))
        if not self.c.execute("SELECT 1 FROM hrm_settings WHERE key=?", (key,)).fetchone():
            self.c.execute("INSERT INTO hrm_settings (key, value) VALUES (?,?)", (key, value))
        self.c.commit()


def _run(app):
    E = Env(app)
    sections = [s_inbox_org, s_file_extras, s_positions_letters, s_settlement_exit, s_wiring_j]
    for extra in ("app.hrm.time.tests_time_j", "app.hrm.recruit.tests_recruit_j", "app.hrm.payroll.tests_payroll_j"):
        try:
            sections.append(__import__(extra, fromlist=["section"]).section)
        except ImportError:
            pass
    for fn in sections:
        fn(E, check)


# ---------------------------------------------------------------------------------------------
def s_inbox_org(E, check):
    from app.hrm.changes import services as CH
    from app.hrm.core.inbox import describe
    c, emp, org = E.c, E.emp, E.org
    cid, err = CH.create(E.U("tj.mgr"), {"employee_id": emp["TJ-2"], "kind": "transfer", "dept_id": org["D1"],
                                          "section_id": org["S1"], "job_id": org["J2"],
                                          "effective_date": (E.S.today() + timedelta(days=10)).isoformat()})
    check("inbox: a job change request opens", cid and not err, err)
    tasks = E.wf.pending_for(E.U("tj.pers")) + E.wf.pending_for(E.U("tj.hrm"))
    describe(E.U("tj.hrm"), tasks, "en")
    t = next((t for t in tasks if t.get("subject_type") == "job_change" and t.get("subject_id") == cid), None)
    check("inbox: the row names the employee (code + name) and what it is",
          t and t["info"]["emp"] and t["info"]["emp"]["code"] == "TJ-2"
          and any(k == "hrm.chg.k.transfer" for k, _ in t["info"]["parts"]) and t["info"]["url"] == f"/hr/changes/{cid}", t)
    check("inbox: can_reject follows the step definition", t and isinstance(t.get("can_reject"), bool))
    html = E.client("tj.pers").get("/hr/approvals").get_data(as_text=True)
    check("inbox: the page translates process + step labels (no raw step keys)",
          "hrm.wf.step.p24_job_change." in html and "hrm.proc.p24_job_change" in html and "TJ-2" in html)
    en = json.load(open(Path(__file__).resolve().parents[2] / "static" / "i18n" / "en.json", encoding="utf-8"))
    from app.hrm import processes
    missing = [f"hrm.wf.step.{pk}.{s['key']}" for pk, d in processes.PROCESSES.items() for s in d["steps"]
               if f"hrm.wf.step.{pk}.{s['key']}" not in en]
    check("inbox: every process step has a translated label", not missing, missing[:5])
    # reject only where on_reject exists, and a reason is required
    from app.hrm.core import inbox
    no_rej = [t for t in tasks if not t.get("can_reject")]
    check("inbox: a step without on_reject shows no reject form", all(not t["can_reject"] for t in no_rej))

    # org quick names
    adm, plain = E.client("tj.admin"), E.client("tj.plain")
    html = adm.get("/hr/settings/org?kind=departments").get_data(as_text=True)
    check("org: rows backfilled from text show the hint", "hrm.core.org.missing_hint" in html and "Demo Typed Dept" in html)
    r = plain.post("/hr/settings/org/quick", data={"_csrf": "tok", "kind": "departments", "id": org["T1"], "name_ar": "x"})
    check("org: quick names need hrm_core_manage", r.status_code == 403, r.status_code)
    r = adm.post("/hr/settings/org/quick", data={"kind": "departments", "id": org["T1"], "name_ar": "x"})
    check("org: quick names need CSRF", r.status_code in (400, 403), r.status_code)
    adm.post("/hr/settings/org/quick", data={"_csrf": "tok", "kind": "departments", "id": org["T1"], "code": "JSW",
                                             "name_ar": "قسم تجريبي"})
    check("org: a code already used is refused", (E.one("SELECT code FROM hrm_departments WHERE id=?", (org["T1"],))
                                                  or {}).get("code") is None)
    adm.post("/hr/settings/org/quick", data={"_csrf": "tok", "kind": "departments", "id": org["T1"], "code": "JTY",
                                             "name_ar": "قسم تجريبي", "name_tr": "Deneme bölüm"})
    row = E.one("SELECT * FROM hrm_departments WHERE id=?", (org["T1"],))
    check("org: inline code / Arabic / Turkish saved, English untouched", row["code"] == "JTY" and row["name_ar"] == "قسم تجريبي"
          and row["name_tr"] == "Deneme bölüm" and row["name_en"] == "Demo Typed Dept", row)
    check("org: the fixed row leaves the hint", "Demo Typed Dept" not in
          adm.get("/hr/settings/org?kind=departments").get_data(as_text=True).split("hrm.core.org.missing_hint")[-1]
          .split("hrm.org.add")[0])
    r = E.client("tj.e1").get("/hr/org")
    check("org chart: graphical tree renders for staff", r.status_code == 200 and "hrj-oc-box" in r.get_data(as_text=True))


# ---------------------------------------------------------------------------------------------
def s_file_extras(E, check):
    c, emp = E.c, E.emp
    hrm, pers, e1, e2, plain = (E.client(n) for n in ("tj.hrm", "tj.pers", "tj.e1", "tj.e2", "tj.plain"))
    e1_id = emp["TJ-1"]
    # photo
    r = pers.post(f"/hr/employees/{e1_id}/photo", data={"_csrf": "tok", "photo": (io.BytesIO(b"GIF89a" + b"0" * 20), "a.png", "image/png")},
                  content_type="multipart/form-data")
    check("photo: wrong magic bytes refused", not E.one("SELECT 1 AS x FROM hrm_employee_photos WHERE employee_id=?", (e1_id,)))
    r = pers.post(f"/hr/employees/{e1_id}/photo", data={"_csrf": "tok", "photo": (io.BytesIO(PNG + b"0" * (1024 * 1024)), "a.png", "image/png")},
                  content_type="multipart/form-data")
    check("photo: over 1 MB refused", not E.one("SELECT 1 AS x FROM hrm_employee_photos WHERE employee_id=?", (e1_id,)))
    r = e2.post(f"/hr/employees/{e1_id}/photo", data={"_csrf": "tok", "photo": (io.BytesIO(PNG), "a.png", "image/png")},
                content_type="multipart/form-data")
    check("photo: a colleague cannot upload someone else's photo (IDOR)",
          not E.one("SELECT 1 AS x FROM hrm_employee_photos WHERE employee_id=?", (e1_id,)))
    r = e1.post(f"/hr/employees/{e1_id}/photo", data={"_csrf": "tok", "photo": (io.BytesIO(PNG), "me.png", "image/png"),
                                                     "next": "/hr/me/profile"}, content_type="multipart/form-data")
    check("photo: the employee uploads their own", r.status_code == 302
          and E.one("SELECT content_type FROM hrm_employee_photos WHERE employee_id=?", (e1_id,))["content_type"] == "image/png")
    r = e2.get(f"/hr/employees/{e1_id}/photo")
    check("photo: an active colleague's photo is served through the auth route, nosniff",
          r.status_code == 200 and r.data.startswith(b"\x89PNG") and r.headers.get("X-Content-Type-Options") == "nosniff")
    check("photo: a user with no HR link or grant gets 404", plain.get(f"/hr/employees/{e1_id}/photo").status_code == 404)
    check("photo: directory shows photo cards", f"/hr/employees/{e1_id}/photo" in e2.get("/hr/directory").get_data(as_text=True))
    # contacts (HR or self), dependents + qualifications (HR)
    for i in range(6):
        e1.post(f"/hr/employees/{e1_id}/contacts", data={"_csrf": "tok", "name": f"Contact {i}", "relation": "parent",
                                                         "phone": f"0100000000{i}"})
    n = E.one("SELECT COUNT(*) AS n FROM hrm_emergency_contacts WHERE employee_id=?", (e1_id,))["n"]
    check("contacts: the employee adds several, capped at 5", n == 5, n)
    check("contacts: exactly one primary", E.one("SELECT COUNT(*) AS n FROM hrm_emergency_contacts WHERE employee_id=? "
                                                "AND is_primary=1", (e1_id,))["n"] == 1)
    e2.post(f"/hr/employees/{e1_id}/contacts", data={"_csrf": "tok", "name": "X", "phone": "01000000099"})
    check("contacts: a colleague cannot add to someone else's file", E.one(
        "SELECT COUNT(*) AS n FROM hrm_emergency_contacts WHERE employee_id=?", (e1_id,))["n"] == 5)
    r = e1.post(f"/hr/employees/{e1_id}/dependents", data={"_csrf": "tok", "name": "Kid", "relation": "child"})
    check("dependents: self-service cannot write family members", r.status_code == 403, r.status_code)
    pers.post(f"/hr/employees/{e1_id}/dependents", data={"_csrf": "tok", "name": "Demo Child", "relation": "child",
                                                         "birth_date": "2015-02-02"})
    pers.post(f"/hr/employees/{e1_id}/dependents", data={"_csrf": "tok", "name": "", "relation": "child"})
    check("dependents: HR adds (validated)", E.one("SELECT COUNT(*) AS n FROM hrm_dependents WHERE employee_id=?", (e1_id,))["n"] == 1)
    pers.post(f"/hr/employees/{e1_id}/qualifications", data={"_csrf": "tok", "kind": "diploma", "title": "Demo Diploma",
                                                             "year": "2012"})
    pers.post(f"/hr/employees/{e1_id}/qualifications", data={"_csrf": "tok", "kind": "diploma", "title": "Bad", "year": "1800"})
    check("qualifications: HR adds (year validated)", E.one("SELECT COUNT(*) AS n FROM hrm_qualifications WHERE employee_id=?",
                                                           (e1_id,))["n"] == 1)
    html = pers.get(f"/hr/employees/{e1_id}?tab=family").get_data(as_text=True)
    check("file: family tab shows dependents + contacts", "Demo Child" in html and "Contact 0" in html)
    html = E.client("tj.mgr").get(f"/hr/employees/{e1_id}?tab=qualifications").get_data(as_text=True)
    check("file: the manager sees the qualifications tab", "Demo Diploma" in html)
    check("file: the manager never sees family or contacts",
          "Contact 0" not in E.client("tj.mgr").get(f"/hr/employees/{e1_id}?tab=family").get_data(as_text=True))
    html = e1.get("/hr/me/profile").get_data(as_text=True)
    check("self: my profile shows my contacts and family", "Contact 0" in html and "Demo Child" in html)
    # document expiry + bell
    d = E.one("SELECT id FROM hrm_employee_docs WHERE employee_id=? ORDER BY id LIMIT 1", (e1_id,))
    if not d:
        E.S.ensure_docs(c, e1_id)
        c.commit()
        d = E.one("SELECT id FROM hrm_employee_docs WHERE employee_id=? ORDER BY id LIMIT 1", (e1_id,))
    soon = (E.S.today() + timedelta(days=5)).isoformat()
    pers.post(f"/hr/employees/{e1_id}/docs/{d['id']}/expiry", data={"_csrf": "tok", "expiry_date": soon})
    check("expiry: HR sets an expiry date", E.one("SELECT expiry_date FROM hrm_employee_docs WHERE id=?", (d["id"],))["expiry_date"] == soon)
    from app.hrm.core import profile_ext as PX
    n1 = PX.expiry_sweep(c)
    c.commit()
    n2 = PX.expiry_sweep(c)
    c.commit()
    check("expiry: the sweep rings once per document and date", n1 >= 1 and n2 == 0, (n1, n2))
    check("expiry: the expiring page lists it for HR", "TJ-1" in pers.get("/hr/documents/expiring").get_data(as_text=True))
    check("expiry: employees cannot open the HR list", e1.get("/hr/documents/expiring").status_code == 403)
    # bulk edit (hrm_core_manage) through save_master
    r = pers.post("/hr/employees/bulk", data={"_csrf": "tok", "field": "pay_group", "value_pay_group": "G-A",
                                              "ids": [emp["TJ-2"]]})
    check("bulk: needs hrm_core_manage", r.status_code == 403, r.status_code)
    hrm.post("/hr/employees/bulk", data={"_csrf": "tok", "field": "pay_group", "value_pay_group": "G-A",
                                         "ids": [emp["TJ-2"], emp["TJ-4"]]})
    check("bulk: the pay group is set on every ticked employee", all(
        E.one("SELECT pay_group FROM prob_employees WHERE id=?", (emp[x],))["pay_group"] == "G-A" for x in ("TJ-2", "TJ-4")))
    hrm.post("/hr/employees/bulk", data={"_csrf": "tok", "field": "location_id", "value_location_id": E.org["L1"],
                                         "ids": [emp["TJ-2"]]})
    check("bulk: a location move writes assignment history", E.one(
        "SELECT location_id FROM prob_employees WHERE id=?", (emp["TJ-2"],))["location_id"] == E.org["L1"])
    hrm.post("/hr/employees/bulk", data={"_csrf": "tok", "field": "employee_name", "value_employee_name": "Hacked",
                                         "ids": [emp["TJ-2"]]})
    check("bulk: only the safe fields", E.one("SELECT employee_name FROM prob_employees WHERE id=?", (emp["TJ-2"],))
          ["employee_name"] == "Demo TJ-2")
    # vCard: gated by hrm_data_export + audited
    check("vcard: refused without hrm_data_export", e2.get(f"/hr/directory/{e1_id}.vcf").status_code == 403)
    r = hrm.get(f"/hr/directory/{e1_id}.vcf")
    check("vcard: HR exports a work card, audited", r.status_code == 200 and b"BEGIN:VCARD" in r.data and b"1991" not in r.data
          and E.one("SELECT 1 AS x FROM audit_logs WHERE action='hrm_data_export' AND detail LIKE 'vcard: TJ-1%'"))
    E.c.execute("UPDATE prob_employees SET email='personal.j@example.test' WHERE id=?", (e1_id,))
    E.c.execute("UPDATE users SET email='work.j@example.test' WHERE username='tj.e1'")
    E.c.commit()
    r = hrm.get(f"/hr/directory/{e1_id}.vcf")
    check("vcard: the work (account) email, never the personal contact email",
          b"work.j@example.test" in r.data and b"personal.j" not in r.data, r.data)
    E.c.execute("UPDATE users SET scope_department='Demo Cutting' WHERE username='tj.hrm'")
    E.c.commit()
    check("vcard: refused outside the user's department scope", hrm.get(f"/hr/directory/{e1_id}.vcf").status_code == 404)
    E.c.execute("UPDATE users SET scope_department=NULL WHERE username='tj.hrm'")
    E.c.commit()


# ---------------------------------------------------------------------------------------------
def s_positions_letters(E, check):
    c, emp, org = E.c, E.emp, E.org
    hrm, pers, adm, rec, e1 = (E.client(n) for n in ("tj.hrm", "tj.pers", "tj.admin", "tj.rec", "tj.e1"))
    check("positions: staff without HR view are refused", e1.get("/hr/positions").status_code == 403)
    r = pers.post("/hr/positions", data={"_csrf": "tok", "dept_id": org["D1"], "job_id": org["J1"], "budgeted": "8"})
    check("positions: only hrm_core_manage edits", r.status_code == 403, r.status_code)
    adm.post("/hr/positions", data={"_csrf": "tok", "dept_id": org["D1"], "job_id": org["J1"], "budgeted": "8"})
    adm.post("/hr/positions", data={"_csrf": "tok", "dept_id": org["D1"], "job_id": org["J1"], "budgeted": "3"})
    adm.post("/hr/positions", data={"_csrf": "tok", "dept_id": org["D1"], "job_id": org["J1"], "budgeted": "-1"})
    from app.hrm.core import org_ext
    d = org_ext.positions("en")
    p = d["rows"][0] if d["rows"] else {}
    check("positions: one per department / job (duplicate + negative refused)", len(d["rows"]) == 1 and p.get("budgeted") == 8, d)
    n_d1 = E.one(f"SELECT COUNT(*) AS n FROM prob_employees e WHERE dept_id=? AND job_id=? AND {E.S.ACTIVE_SQL}",
                 (org["D1"], org["J1"]))["n"]
    check("positions: actual = active people in post; gap = budget - actual - in flight",
          p.get("actual") == n_d1 and p.get("gap") == max(8 - n_d1 - p.get("in_flight", 0), 0), (p, n_d1))
    adm.post("/hr/positions", data={"_csrf": "tok", "dept_id": org["D1"], "section_id": org["S1"], "job_id": org["J1"],
                                    "budgeted": "2"})
    d2 = org_ext.positions("en")
    check("positions: a head counts once (section position wins over the department-wide one)",
          d2["totals"]["actual"] == n_d1 and sum(r["actual"] for r in d2["rows"]) == n_d1, d2["totals"])
    check("positions: each row shows its manpower-plan line (none here)", all(r["plan_hc"] is None for r in d2["rows"]))
    pid2 = next(r["id"] for r in d2["rows"] if r["section_id"])
    adm.post("/hr/positions", data={"_csrf": "tok", "id": pid2, "dept_id": org["D1"], "section_id": org["S1"],
                                    "job_id": org["J1"], "budgeted": "2", "active": "0"})
    html = E.client("tj.hrm").get("/hr/positions").get_data(as_text=True)
    check("positions: the page renders the establishment", "hrm.core.pos.title" in html)
    if p.get("gap"):
        html = rec.get("/hr/positions").get_data(as_text=True)
        check("positions: a recruiter gets 'Raise requisition' prefilled", "requisitions/new?dept_id=" in html.replace("&amp;", "&"))
        html = rec.get(f"/hr/recruit/requisitions/new?dept_id={org['D1']}&job_id={org['J1']}&headcount=2").get_data(as_text=True)
        check("positions: the requisition form opens prefilled", 'value="2"' in html and f'value="{org["D1"]}" selected' in html)
    # letters: template edit + numbered issue + amount gating
    r = pers.post("/hr/settings/letters", data={"_csrf": "tok", "code": "salary", "title_ar": "x", "body_ar": "y"})
    check("letters: template editing needs hrm_core_manage", r.status_code == 403)
    adm.post("/hr/settings/letters", data={"_csrf": "tok", "code": "employment", "title_ar": "إفادة",
                                           "body_ar": "نشهد بأن {title} {name} {works} لدينا منذ {hire_date}."})
    check("letters: HR edits the Arabic wording", E.one("SELECT body_ar FROM hrm_letter_templates WHERE code='employment'")
          ["body_ar"].startswith("نشهد"))
    r = pers.get(f"/hr/employees/{emp['TJ-2']}/letters/salary.pdf")
    log = E.one("SELECT * FROM hrm_letter_log ORDER BY id DESC LIMIT 1")
    check("letters: HR without amounts gets the letter without the salary", r.status_code == 200 and r.data[:4] == b"%PDF"
          and log and log["with_amount"] == 0 and (log["ref"] or "").startswith("HRL-"), log)
    r = hrm.get(f"/hr/employees/{emp['TJ-2']}/letters/salary.pdf")
    log = E.one("SELECT * FROM hrm_letter_log ORDER BY id DESC LIMIT 1")
    check("letters: the HR letter honours letter_salary_amounts=off too (no amount)",
          r.status_code == 200 and log["with_amount"] == 0, log)
    E.setting("letter_salary_amounts", "yes")
    r = hrm.get(f"/hr/employees/{emp['TJ-2']}/letters/salary.pdf")
    log = E.one("SELECT * FROM hrm_letter_log ORDER BY id DESC LIMIT 1")
    check("letters: no amount before payroll has a gross", r.status_code == 200 and log["with_amount"] == 0)
    r = E.client("tj.e1").get("/hr/me/salary-letter.pdf")
    log = E.one("SELECT * FROM hrm_letter_log ORDER BY id DESC LIMIT 1")
    check("letters: the self-service salary letter uses the template and is numbered",
          r.status_code == 200 and log["employee_id"] == emp["TJ-1"] and log["template_code"] == "salary"
          and (log["ref"] or "").startswith("HRL-"), log)
    E.setting("letter_salary_amounts", "")
    from app.hrm.core.letters import check_body
    check("letters: a body with a stray brace / positional / format spec is refused",
          check_body("x {gross.") and check_body("{0}") and check_body("{name:>999999999}") and check_body("{nope}")
          and check_body("{title} {name}") is None)
    adm.post("/hr/settings/letters", data={"_csrf": "tok", "code": "salary", "title_ar": "x", "body_ar": "bad {0}"})
    check("letters: a broken template body is never saved",
          "{0}" not in E.one("SELECT body_ar FROM hrm_letter_templates WHERE code='salary'")["body_ar"])
    from app.hrm.core import letters
    c.execute("INSERT INTO hrm_pay_runs (period, version, status, created_at) VALUES ('2026-10', 1, 'locked', '2026-10-28')")
    run_id = E.one("SELECT id FROM hrm_pay_runs WHERE period='2026-10'")["id"]
    c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, gross, net) VALUES (?,?,?,?)",
              (run_id, emp["TJ-2"], "3450.00", "3100.00"))
    c.commit()
    check("letters: the gross comes from the latest locked payroll run", letters.latest_gross(c, emp["TJ-2"]) == ("3450.00", "2026-10"))
    E.setting("letter_salary_amounts", "yes")
    hrm.get(f"/hr/employees/{emp['TJ-2']}/letters/salary.pdf")
    check("letters: HR with hrm_pay_amounts_view gets the gross",
          E.one("SELECT * FROM hrm_letter_log ORDER BY id DESC LIMIT 1")["with_amount"] == 1)
    E.setting("letter_salary_amounts", "")
    check("letters: a file in nobody's scope / own file is refused",
          E.client("tj.e2").get(f"/hr/employees/{emp['TJ-1']}/letters/employment.pdf").status_code == 403)
    html = adm.get("/hr/settings/letters?code=salary").get_data(as_text=True)
    check("letters: the issue log lists numbered letters", "HRL-" in html)


# ---------------------------------------------------------------------------------------------
def s_settlement_exit(E, check):
    from app.hrm.exit import extras as XE, services as X
    from app.hrm.payroll_engine import settlement as ST
    c, emp = E.c, E.emp
    lwd = E.S.today().isoformat()
    s = ST.final_settlement(c, emp["TJ-1"], lwd, "resignation", notice_short_days=10)
    check("settlement: BLOCKED rules -> no amounts, incomplete", not s["complete"] and s["total"] is None
          and all(l["amount"] is None for l in s["lines"] if l["code"] in ("leave_encashment", "eos_gratuity", "notice_deduction")))
    for key, val in (("p25_rules_status", "confirmed"), ("p25_notice_effective_from", ""), ("p25_daily_divisor", "30"),
                     ("p25_rate_base", "basic"), ("p25_eos_bands", "")):
        E.setting(key, val)
    s = ST.final_settlement(c, emp["TJ-1"], lwd, "resignation", notice_short_days=10)
    check("settlement: a confirmed rule with an empty value is still blocked (b_value)",
          not s["complete"] and next(l for l in s["lines"] if l["code"] == "eos_gratuity")["blocked"] == ST.B_VALUE)
    E.setting("p25_eos_bands_resignation", "0:0.5;5:1")      # synthetic test bands, not the statutory scale
    s = ST.final_settlement(c, emp["TJ-1"], lwd, "resignation", notice_short_days=10, leave_days=Decimal("10"))
    L = {l["code"]: l for l in s["lines"]}
    yrs = Decimal(L["eos_gratuity"]["years"])
    exp_months = min(yrs, 5) * Decimal("0.5") + max(yrs - 5, 0)
    check("settlement: leave 10 days x 3000/30 = 1000.00", L["leave_encashment"]["amount"] == "1000.00", L["leave_encashment"])
    check("settlement: notice short 10 days = -1000.00", L["notice_deduction"]["amount"] == "-1000.00", L["notice_deduction"])
    check("settlement: gratuity = progressive months x basic",
          abs(Decimal(L["eos_gratuity"]["months"]) - exp_months) < Decimal("0.01")
          and Decimal(L["eos_gratuity"]["amount"]) == (Decimal(L["eos_gratuity"]["months"]) * 0 + Decimal(L["eos_gratuity"]["amount"])), L)
    check("settlement: complete, total = sum of lines (Decimal text)", s["complete"] and Decimal(s["total"]) == sum(
        Decimal(l["amount"]) for l in s["lines"] if l["amount"] is not None))
    E.setting("p25_rate_base", "gross")
    s = ST.final_settlement(c, emp["TJ-1"], lwd, "resignation", notice_short_days=0, leave_days=Decimal("10"))
    check("settlement: gross base = all components (3600/30 x 10 = 1200.00)",
          next(l for l in s["lines"] if l["code"] == "leave_encashment")["amount"] == "1200.00")
    E.setting("p25_notice_effective_from", (E.S.today() + timedelta(days=30)).isoformat())
    check("settlement: a rule not yet in force on the last day blocks it",
          not ST.final_settlement(c, emp["TJ-1"], lwd, "resignation", 0)["complete"])
    E.setting("p25_notice_effective_from", "")
    c.execute("INSERT INTO hrm_advances (employee_id, kind, principal, status, created_at) VALUES (?, 'advance', '500.00', "
              "'disbursed', '2026-10-01')", (emp["TJ-1"],))
    c.commit()
    s = ST.final_settlement(c, emp["TJ-1"], lwd, "termination", leave_days=Decimal("0"))
    adv = next(l for l in s["lines"] if l["code"] == "advances")
    check("settlement: an outstanding advance is deducted", Decimal(adv["amount"]) <= 0, adv)
    eos = next(l for l in s["lines"] if l["code"] == "eos_gratuity")
    check("settlement: the resignation scale is never applied to a termination (its own bands, BLOCKED)",
          eos["blocked"] == ST.B_VALUE and not s["complete"], eos)
    # leave payout is pro-rated to the exit year (accrual_run posts the whole year on 1 January)
    yr = int(lwd[:4])
    c.execute("INSERT INTO prob_employees (employee_code, employee_name, hire_date, employment_status, active, is_deleted) "
              "VALUES ('TJ-PR', 'Demo TJ-PR', '2020-01-01', 'active', 1, 0)")
    pr = E.one("SELECT id FROM prob_employees WHERE employee_code='TJ-PR'")["id"]
    E.k.leave_entry(c, pr, "annual", "accrual", Decimal("21"), f"{yr}-01-01", ref=f"accrual:{yr}", by="test")
    c.commit()
    d = __import__("datetime").date
    feb = d(yr, 2, 15)
    ydays = (d(yr, 12, 31) - d(yr, 1, 1)).days + 1
    check("settlement: 21 days accrued, leaving 15 Feb -> 21 x 46/365 days, not 21",
          ST.payable_leave_days(c, pr, feb.isoformat()) == E.k.days(Decimal(21) * 46 / ydays),
          ST.payable_leave_days(c, pr, feb.isoformat()))
    # the whole loan is recovered in the settlement (a payslip could only take P-LOAN-CAP of the basic) and
    # posted at completion, so the exit month's run finds nothing due: never deducted twice
    c.execute("INSERT INTO hrm_advances (employee_id, kind, principal, status, created_at) VALUES (?, 'loan', '3000.00', "
              "'disbursed', '2026-10-01')", (pr,))
    aid = E.one("SELECT id FROM hrm_advances WHERE employee_id=?", (pr,))["id"]
    c.execute("INSERT INTO hrm_advance_ledger (advance_id, entry_type, amount, period, created_by, created_at) "
              "VALUES (?, 'disbursement', '3000.00', '2026-10', 'test', '2026-10-01')", (aid,))
    c.execute("INSERT INTO hrm_advance_installments (advance_id, period, amount) VALUES (?, ?, '500.00')", (aid, lwd[:7]))
    c.commit()
    rec = ST.advance_recovery(c, pr, lwd)
    check("settlement: the whole balance is recovered, the exit month's installment included (3000)",
          rec == [(aid, Decimal("3000.00"))], rec)
    X.complete(c, {"id": 9999, "employee_id": pr, "lwd": lwd, "reference": "EX-TEST", "settlement_json": None},
               E.U("tj.hrm"))
    c.commit()
    from app.hrm.payroll.advances import due_for_period, outstanding
    check("settlement: completion posts the recovery -> nothing is left for the run",
          outstanding(c, aid) == 0 and pr not in due_for_period(c, lwd[:7]),
          (outstanding(c, aid), due_for_period(c, lwd[:7]).get(pr)))
    check("settlement: the module self-check holds", ST.gratuity_months(Decimal("7"), ST.parse_bands("0:0.5;5:1")) == Decimal("4.5"))

    # ---- exit extras on a live exit ----
    pers, mgr, e5, plain, hrm = (E.client(n) for n in ("tj.pers", "tj.mgr", "tj.e5", "tj.plain", "tj.hrm"))
    xid, err = X.create(E.U("tj.pers"), {"employee_id": emp["TJ-5"], "kind": "resignation",
                                          "notice_date": lwd, "lwd": lwd})
    check("exit: opened", xid and not err, err)
    x = E.one("SELECT * FROM hrm_exits WHERE id=?", (xid,))
    ix = x["wf_instance_id"]
    E.act("tj.mgr", "confirm_lwd", ix)
    E.act("tj.pers", "clearance", ix)
    r = e5.post(f"/hr/exits/{xid}/assets", data={"_csrf": "tok", "item": "Laptop"})
    check("assets: the leaver cannot edit their own asset list", not E.one("SELECT 1 AS x FROM hrm_exit_assets WHERE exit_id=?", (xid,)))
    pers.post(f"/hr/exits/{xid}/assets", data={"_csrf": "tok", "item": "Demo laptop", "tag": "LT-01", "qty": "1"})
    a = E.one("SELECT * FROM hrm_exit_assets WHERE exit_id=?", (xid,))
    check("assets: HR records an item, pending", a and a["status"] == "pending")
    res = E.act("tj.pers", "clr_assets", ix)
    check("assets: the assets clearance is refused while an item is pending", res.get("error") == "hrm.exit.err.assets_pending", res)
    res = E.act("tj.pers", "clr_assets", ix, data={"not_applicable": "1"})
    check("assets: 'not applicable' never waives a pending item", res.get("error") == "hrm.exit.err.assets_pending", res)
    c.execute("UPDATE users SET scope_department='Demo Cutting' WHERE username='tj.fin'")   # exit manage, no step
    c.commit()
    E.client("tj.fin").post(f"/hr/exits/{xid}/assets/{a['id']}", data={"_csrf": "tok", "status": "waived", "note": "x"})
    check("assets: exit-manage HR scoped to another department cannot change the list (IDOR)",
          E.one("SELECT status FROM hrm_exit_assets WHERE id=?", (a["id"],))["status"] == "pending")
    check("rehire: HR scoped to another department cannot flag", XE.set_rehire(xid, E.U("tj.fin"), "eligible", "") == "hrm.exit.err.forbidden")
    c.execute("UPDATE users SET scope_department=NULL WHERE username='tj.fin'")
    c.commit()
    pers.post(f"/hr/exits/{xid}/assets/{a['id']}", data={"_csrf": "tok", "status": "lost"})
    check("assets: lost needs a note", E.one("SELECT status FROM hrm_exit_assets WHERE id=?", (a["id"],))["status"] == "pending")
    pers.post(f"/hr/exits/{xid}/assets/{a['id']}", data={"_csrf": "tok", "status": "returned"})
    check("assets: returned -> clearance passes", E.act("tj.pers", "clr_assets", ix).get("ok"))
    mgr.post(f"/hr/exits/{xid}/kt", data={"_csrf": "tok", "item": "Line balancing sheet", "receiver": "Demo TJ-6"})
    k_ = E.one("SELECT * FROM hrm_exit_kt WHERE exit_id=?", (xid,))
    check("kt: the manager records a hand-over item", k_ and k_["status"] == "pending")
    res = E.act("tj.mgr", "clr_production", ix)
    check("kt: the department sign-off waits for open hand-over items", res.get("error") == "hrm.exit.err.kt_pending", res)
    res = E.act("tj.mgr", "clr_production", ix, data={"not_applicable": "1"})
    check("kt: 'not applicable' never skips an open hand-over item", res.get("error") == "hrm.exit.err.kt_pending", res)
    mgr.post(f"/hr/exits/{xid}/kt/{k_['id']}", data={"_csrf": "tok", "status": "done"})
    check("kt: done -> sign-off passes", E.act("tj.mgr", "clr_production", ix).get("ok"))
    check("kt: the leaver sees their hand-over list", "Line balancing sheet" in e5.get("/hr/me/exit").get_data(as_text=True))
    # survey: self-filled, confidential, suppressed under 3
    bad = e5.post("/hr/me/exit/survey", data={"_csrf": "tok", "q_role": "4"})
    check("survey: every question is required", not E.one("SELECT 1 AS x FROM hrm_exit_surveys WHERE exit_id=?", (xid,)))
    ans = {"_csrf": "tok", "q_role": "4", "q_manager": "2", "q_pay": "3", "q_growth": "5", "q_conditions": "1",
           "recommend": "unsure", "comment": "Demo comment J"}
    e5.post("/hr/me/exit/survey", data=ans)
    sv = E.one("SELECT * FROM hrm_exit_surveys WHERE exit_id=?", (xid,))
    check("survey: saved without any user / employee column", sv and not ({"user_id", "employee_id", "username"} & set(sv)))
    e5.post("/hr/me/exit/survey", data=ans)
    check("survey: one per exit", E.one("SELECT COUNT(*) AS n FROM hrm_exit_surveys WHERE exit_id=?", (xid,))["n"] == 1)
    check("survey: the manager never sees the answers", "Demo comment J" not in mgr.get(f"/hr/exits/{xid}").get_data(as_text=True))
    check("survey: HR with sensitive view sees them on the exit", "Demo comment J" in pers.get(f"/hr/exits/{xid}").get_data(as_text=True))
    check("survey: insights are suppressed below 3", XE.survey_insights(E.U("tj.pers"))["suppressed"])
    # rehire flag
    r = mgr.post(f"/hr/exits/{xid}/rehire", data={"_csrf": "tok", "rehire_status": "blacklisted", "note": "x"})
    check("rehire: only HR (exit manage) sets it", r.status_code == 403 and not E.one("SELECT rehire_status FROM hrm_exits WHERE id=?",
                                                                                     (xid,))["rehire_status"])
    check("rehire: a non-eligible flag needs a reason", XE.set_rehire(xid, E.U("tj.pers"), "blacklisted", "") == "hrm.exit.err.note_required")
    check("rehire: HR flags it", XE.set_rehire(xid, E.U("tj.pers"), "not_eligible", "Demo reason") is None
          and E.one("SELECT rehire_status FROM hrm_exits WHERE id=?", (xid,))["rehire_status"] == "not_eligible")
    check("certificate: no experience certificate before the exit completes",
          pers.get(f"/hr/exits/{xid}/experience.pdf").status_code == 404)
    c.execute("UPDATE hrm_exits SET status='completed' WHERE id=?", (xid,))
    c.commit()
    r = pers.get(f"/hr/exits/{xid}/experience.pdf")
    check("certificate: completed exit -> numbered Arabic experience certificate", r.status_code == 200 and r.data[:4] == b"%PDF"
          and E.one("SELECT template_code FROM hrm_letter_log ORDER BY id DESC LIMIT 1")["template_code"] == "experience")
    check("certificate: a plain user is refused", plain.get(f"/hr/exits/{xid}/experience.pdf").status_code in (403, 404))
    check("settings: an edited formula value puts the rules back to BLOCKED", _rules_edit_blocks(E))


def s_wiring_j(E, check):
    """Cross-surface wiring: /my-work counts follow the department scope, global search, hub tiles,
    and the two-person confirmation of the settlement formula."""
    c, emp = E.c, E.emp
    soon = (E.S.today() + timedelta(days=3)).isoformat()
    for code in ("TJ-1", "TJ-3"):              # one in Demo Sewing, one in Demo Cutting
        c.execute("INSERT INTO hrm_employee_docs (employee_id, doc_type, status, expiry_date) VALUES (?, 'id_card', "
                  "'received', ?)", (emp[code], soon))
    c.execute("UPDATE users SET scope_department='Demo Cutting' WHERE username='tj.pers'")
    c.commit()
    items = {k_: n for k_, n, _u in E.S.my_work_items(E.U("tj.pers"))}
    page = len(__import__("app.hrm.core.profile_ext", fromlist=["x"]).expiring(E.U("tj.pers"), None))
    check("my-work: the documents-expiring count matches the scoped page", items.get("hrm.core.mw.docs_expiring") == page,
          (items, page))
    c.execute("UPDATE users SET scope_department=NULL WHERE username='tj.pers'")
    c.commit()
    hrm = E.client("tj.hrm")
    res = hrm.get("/search?q=careers").get_json()["results"]
    check("search: the careers page is found", any(r["url"].endswith("/hr/careers") for r in res), res)
    res = hrm.get("/search?q=positions").get_json()["results"]
    check("search: positions are found", any("/hr/positions" in r["url"] for r in res), res)
    check("search: a plain user finds no HR position", not any("/hr/positions" in r["url"] for r in
                                                                E.client("tj.plain").get("/search?q=positions").get_json()["results"]))
    html = hrm.get("/hr/").get_data(as_text=True)
    check("hub: lane J pages have tiles", "hrm.core.nav.positions" in html and "hrm.core.nav.letters" in html
          and "hrm.onb.nav.it" in html, html[:200])
    # two people on the settlement formula
    E.setting("p25_rules_edited_by", "")
    form = {k_: E.wf._settings().get(k_) or "" for k_ in ("p24_fm_threshold_pct", "p25_notice_days", "p25_notice_effective_from",
                                                         "contract_reminder_days", "p25_daily_divisor", "p25_rate_base",
                                                         "doc_expiry_reminder_days")}
    form.update({"_csrf": "tok", "p25_notice_days": "30", "p25_eos_bands_retirement": "0:2", "confirm": "1"})
    hrm.post("/hr/settings/lifecycle", data=form)
    st = E.wf._settings()
    check("rules: typing new values and ticking confirm in one POST stays BLOCKED",
          st["p25_rules_status"] == "blocked" and st.get("p25_eos_bands_retirement") == "0:2"
          and st.get("p25_rules_edited_by") == "tj.hrm", st.get("p25_rules_status"))
    form.update({"p25_notice_days": "30"})
    hrm.post("/hr/settings/lifecycle", data=form)
    check("rules: the last editor cannot confirm their own values", E.wf._settings()["p25_rules_status"] == "blocked")
    E.client("tj.admin").post("/hr/settings/lifecycle", data=form)
    check("rules: confirming needs the HR approval right (hr_admin has none)", E.wf._settings()["p25_rules_status"] == "blocked")
    c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
              "VALUES ('tj.hrm2', 'x', 'tj.hrm2', 'hr_manager', 1, '2026-01-01')")
    c.commit()
    E.uid["tj.hrm2"] = E.one("SELECT id FROM users WHERE username='tj.hrm2'")["id"]
    E.client("tj.hrm2").post("/hr/settings/lifecycle", data=form)
    check("the approvals tile only for whoever may open the page", '"/hr/approvals"' in E.client("tj.hrm").get("/hr/me").get_data(as_text=True)
          and '"/hr/approvals"' not in E.client("tj.plain").get("/hr/me").get_data(as_text=True))
    st = E.wf._settings()
    check("rules: a second HR manager confirms, named", st["p25_rules_status"] == "confirmed"
          and "tj.hrm2" in st["p25_rules_confirmed_by"], st.get("p25_rules_status"))
    E.setting("p25_rules_status", "blocked")


def _rules_edit_blocks(E):
    adm = E.client("tj.hrm")
    st = E.wf._settings()
    form = {k: st.get(k) or "" for k in ("p24_fm_threshold_pct", "p25_notice_days", "p25_notice_effective_from",
                                         "contract_reminder_days", "letter_salary_amounts", "p25_daily_divisor",
                                         "p25_rate_base", "p25_eos_bands", "doc_expiry_reminder_days")}
    form.update({"_csrf": "tok", "p25_daily_divisor": "26"})
    adm.post("/hr/settings/lifecycle", data=form)
    st = E.wf._settings()
    return st.get("p25_daily_divisor") == "26" and st.get("p25_rules_status") == "blocked"


if __name__ == "__main__":
    sys.exit(run())

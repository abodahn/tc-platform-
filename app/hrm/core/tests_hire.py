"""From hire to the live file: national ID and birth date, the first day that moves, probation dates, rehire,
the dated position history, the attendance days and the downloads.

    python -m app.hrm.core.tests_hire        (scenario(app) also runs on PostgreSQL)

Synthetic demo data only.
"""
import io
from datetime import date, timedelta

from app.hrm.comp.tests_comp import FAIL, check, clients, make_app, roster


def scenario(app):
    from app.db import get_db, utcnow
    from app.hrm import contracts as k
    from app.hrm.core import importer as imp, pii, services as S
    c = get_db()
    today = S.today()
    now = today.isoformat()
    emp, uid = roster(c, {
        "HC-M": (None, None, None, "2020-01-01", True), "HC-1": (None, None, "HC-M", "2020-01-01", True),
        "HC-2": (None, None, "HC-M", "2020-01-01", True), "HC-3": (None, None, "HC-M", "2020-01-01", True),
        "HC-4": (None, None, "HC-M", now, True),
    }, {"hc.pers": ("hr_personnel", None), "hc.hrm": ("hr_manager", None), "hc.adm": ("hr_admin", None),
        "hc.rec": ("hr_recruiter", None), "hc.mgr": ("normal_user", "HC-M")})
    for i, n in enumerate(("Demo Line A", "Demo Line B", "Demo Line C"), 1):
        c.execute("INSERT INTO hrm_departments (name_en, code, active) VALUES (?,?,1)", (n, f"HCD{i}"))
    c.commit()
    D = [r["id"] for r in c.execute("SELECT id FROM hrm_departments WHERE code LIKE 'HCD%' ORDER BY code").fetchall()]
    cl = clients(app, uid)

    def U(n):
        return dict(c.execute("SELECT * FROM users WHERE username=?", (n,)).fetchone())

    def one(sql, *a):
        r = c.execute(sql, a).fetchone()
        return dict(r) if r else None

    def E(code):
        return one("SELECT * FROM prob_employees WHERE employee_code=?", code)

    def edit(eid, **f):
        return S.save_master(eid, f, U("hc.pers"))

    def issues(code):
        return {r["issue"] for r in S.data_quality(U("hc.hrm")) if r["code"] == code}
    ID90, ID85 = "29003150100018", "28507200100025"          # 1990-03-15, 1985-07-20

    print("\n== the birth date inside the national ID ==")
    kid = f"3{str(today.year - 12)[2:]}0101" + "0100127"
    check("read from the ID; a passport has none; an impossible date is ''", [pii.nid_birth(x) for x in
          (ID90, "30102280100011", "A1234567", "29013150100018", "19003150100018", "39912310100011", None, "")]
          == ["1990-03-15", "2001-02-28", None, "", "", "", None, None])
    check("the same number in Arabic digits is the same ID", pii.keyed_hash(ID90) == pii.keyed_hash("٢٩٠٠٣١٥٠١٠٠٠١٨")
          and pii.nid_birth("٢٩٠٠٣١٥٠١٠٠٠١٨") == "1990-03-15")

    def new(code, **f):
        return S.open_file({"employee_code": code, "employee_name": "Demo " + code, "hire_date": now, "dept_id": D[0], **f},
                           U("hc.pers"))
    n1, err = new("HC-N1", national_id=ID90)
    check("no birth date typed: the ID gives it", not err and E("HC-N1")["birth_date"] == "1990-03-15", err)
    check("a child is refused by the ID alone", new("HC-N2", national_id=kid)[1] == "hrm.core.err.under_age")
    check("a birth date that is not the ID's is refused", new("HC-N2", national_id=kid, birth_date="2000-01-01")[1]
          == "hrm.core.err.nid_birth")
    check("an ID with an impossible date is refused", new("HC-N2", national_id="29013150100018", birth_date="1990-01-01")[1]
          == "hrm.core.err.nid_date")
    r = cl["hc.pers"].post("/hr/employees/new", data={"_csrf": "tok", "employee_code": "HC-N2", "employee_name": "Demo",
                                                      "national_id": ID85, "birth_date": "1999-01-01"})
    check("...the page never repeats the number", r.status_code == 200 and ID85 not in r.get_data(as_text=True) and not E("HC-N2"))
    c.execute("UPDATE prob_employees SET birth_date='1980-01-01', national_id_enc=?, national_id_hash=? WHERE id=?",
              (pii.enc(ID85), pii.keyed_hash(ID85), emp["HC-1"]))
    c.commit()
    check("an old mismatch is on the data-quality page", "nid_birth" in issues("HC-1"))
    check("...and does not block another edit", edit(emp["HC-1"], phone="0100", birth_date="1980-01-01") is None
          and E("HC-1")["phone"] == "0100")
    check("...a new wrong birth date is refused, the right one taken", edit(emp["HC-1"], birth_date="1981-01-01")
          == "hrm.core.err.nid_birth" and edit(emp["HC-1"], birth_date="1985-07-20") is None and "nid_birth" not in issues("HC-1"))
    check("master-data step: a birth date is needed", S._p21_check(c, dict(E("HC-N1"), birth_date=None), "master_data")
          == "hrm.core.err.birth_required")
    check("...and must be the ID's", S._p21_check(c, dict(E("HC-N1"), birth_date="1991-01-01"), "master_data")
          == "hrm.core.err.nid_birth" and S._p21_check(c, E("HC-N1"), "master_data") is None)

    def stage(text):
        f = io.BytesIO(text.encode())
        f.filename = "demo.csv"
        bid, e = imp.stage(f, U("hc.hrm"))
        return bid, e, [dict(r) for r in c.execute("SELECT * FROM hrm_import_rows WHERE batch_id=? ORDER BY id", (bid or 0,)).fetchall()]
    bid, err, rows = stage("employee_code,employee_name,hire_date,birth_date,national_id\n"
                           f"HC-I1,Demo I1,2024-01-01,,29102020100018\nHC-I2,Demo I2,2024-01-01,1970-01-01,29102020100026\n"
                           f"HC-I3,Demo I3,{now},,{kid}\n")
    check("import: the ID gives the birth date, a contradiction and a child are refused", not err and
          [(r["action"], r["error"] or "") for r in rows] == [("create", ""), ("error", "hrm.core.err.nid_birth"),
                                                              ("error", "hrm.core.err.under_age")], (err, rows))
    imp.apply(bid, U("hc.hrm"))
    check("import: ...and it is on the file", (E("HC-I1") or {}).get("birth_date") == "1991-02-02")

    print("\n== probation dates and the first day that moves ==")
    d0, d1 = date(today.year, 11, 3), date(today.year, 11, 18)
    c.execute("UPDATE prob_employees SET hire_date=?, joining_date=?, probation_start_date=?, probation_end_date=? WHERE id=?",
              (d0.isoformat(), d0.isoformat(), d0.isoformat(), S.probation_end(d0), n1))
    c.execute("INSERT INTO hrm_onb_plans (ref, employee_id, start_date, day90_date, status) VALUES ('HC-P',?,?,?,'active')",
              (n1, d0.isoformat(), S.probation_end(d0)))
    pid = one("SELECT id FROM hrm_onb_plans WHERE employee_id=?", n1)["id"]
    for key, st in (("a", "open"), ("b", "done")):
        c.execute("INSERT INTO hrm_onb_tasks (plan_id, phase, step_key, title_en, owner, due_date, status) VALUES (?,'day1',?,'Demo',"
                  "'hr_recruiter',?,?)", (pid, key, d0.isoformat(), st))
    c.execute("INSERT INTO hrm_onb_preboarding (employee_id, joining_date, status) VALUES (?,?,'open')", (n1, d0.isoformat()))
    c.commit()
    check("the first day moves by 15 days", edit(n1, hire_date=d1.isoformat(), probation_end_date=S.probation_end(d0)) is None)
    e, p = E("HC-N1"), one("SELECT * FROM hrm_onb_plans WHERE id=?", pid)
    check("...the probation keeps its three months from the new day", (e["probation_start_date"], e["probation_end_date"])
          == (d1.isoformat(), S.probation_end(d1)) and S.probation_end("2026-11-18") == "2027-02-17", e)
    check("...the plan, its open task and the arrival list follow; a done task stays",
          (p["start_date"], p["day90_date"]) == (d1.isoformat(), S.probation_end(d1))
          and [r["due_date"] for r in c.execute("SELECT due_date FROM hrm_onb_tasks WHERE plan_id=? ORDER BY step_key", (pid,)).fetchall()]
          == [d1.isoformat(), d0.isoformat()]
          and one("SELECT joining_date FROM hrm_onb_preboarding WHERE employee_id=?", n1)["joining_date"] == d1.isoformat(), p)
    check("...old and new are in the audit", "probation_end_date: %s -> %s" % (S.probation_end(d0), S.probation_end(d1)) in
          one("SELECT detail FROM audit_logs WHERE action='hrm_employee_update' ORDER BY id DESC LIMIT 1")["detail"])
    check("HR types a probation end: at most three months", edit(n1, probation_end_date=(d1 + timedelta(days=120)).isoformat())
          == "hrm.core.err.probation_range" and edit(n1, probation_end_date=(d1 + timedelta(days=30)).isoformat()) is None)
    check("the edit page has the field", 'name="probation_end_date"' in cl["hc.pers"].get(f"/hr/employees/{n1}/edit").get_data(as_text=True))

    def live(code, **f):
        i, _ = new(code, birth_date="1990-01-01", **f)
        S.activate(c, S.get_employee(c, i), U("hc.pers"))
        c.commit()
        return i, E(code)
    _, e = live("HC-A1")
    check("a file opened by hand gets its three months at activation", (e["probation_start_date"], e["probation_end_date"])
          == (now, S.probation_end(now)), e)
    _, e = live("HC-A2", contract_type="indefinite")
    check("...an indefinite contract does not", e["probation_end_date"] is None)
    check("data quality lists a new hire without a date, not old staff", "no_probation" in issues("HC-4")
          and "no_probation" not in issues("HC-2") and "no_probation" not in issues("HC-A1") and "no_probation" not in issues("HC-A2"))

    print("\n== rehire ==")
    gone = (today - timedelta(days=30)).isoformat()

    def leave(eid, confirmed=None):
        c.execute("UPDATE prob_employees SET employment_status='exited', active=0, exit_date=?, birth_date='1990-01-01', confirmed_on=?, "
                  "probation_start_date='2020-01-01', probation_end_date='2020-03-31', dept_id=? WHERE id=?", (gone, confirmed, D[0], eid))
        c.execute("INSERT INTO hrm_assignments (employee_id, dept_id, valid_from, valid_to, reason) VALUES (?,?,'2020-01-01',?,'hire')",
                  (eid, D[0], gone))
        k.add_event(c, eid, "exited", gone, ref="t", by="t")
        c.commit()
    leave(emp["HC-2"])
    leave(emp["HC-3"], "2020-03-31")
    for i in ("HC-2", "HC-3"):
        check(f"rehire {i}", S.rehire(emp[i], {"hire_date": now}, U("hc.pers")) is None)
        S.activate(c, S.get_employee(c, emp[i]), U("hc.pers"))
        c.commit()
    a, b = E("HC-2"), E("HC-3")
    check("never confirmed: the old probation dates are gone and no second probation starts by itself",
          a["probation_start_date"] is None and a["probation_end_date"] is None and "no_probation" in issues("HC-2"), a)
    check("confirmed before: stays confirmed", b["confirmed_on"] == "2020-03-31" and b["probation_end_date"] == "2020-03-31")
    check("the new service has its own position row", one("SELECT COUNT(*) AS n FROM hrm_assignments WHERE employee_id=? AND "
                                                         "valid_from=? AND valid_to IS NULL", emp["HC-2"], now)["n"] == 1)
    leave(emp["HC-3"])
    c.execute("UPDATE prob_employees SET national_id_hash=?, national_id_enc=? WHERE id=?",
              (pii.keyed_hash(ID90), pii.enc(ID90), emp["HC-3"]))
    c.commit()
    check("rehire is refused while another file holds the same ID", S.rehire(emp["HC-3"], {"hire_date": now}, U("hc.pers"))
          == "hrm.core.err.nid_live|HC-N1")
    cl["hc.pers"].post(f"/hr/employees/{emp['HC-3']}/rehire", data={"_csrf": "tok", "hire_date": now})
    with cl["hc.pers"].session_transaction() as ss:
        said = [m for _, m in ss.pop("_flashes", [])]
    check("...and the message names it, in words", said and "(HC-N1)" in said[-1] and "hrm." not in said[-1], said)
    check("...the master-data step refuses it too", S._p21_check(c, E("HC-N1"), "master_data") is None and S._p21_check(
        c, dict(E("HC-3"), birth_date="1990-03-15"), "master_data") == "hrm.core.err.nid_live|HC-N1")

    print("\n== the dated position history ==")
    M = emp["HC-M"]
    base = {x: None for x in S.ORG_FK}
    d = [(today + timedelta(days=n)).isoformat() for n in (0, 30, 60)]
    S.write_assignment(c, M, dict(base, dept_id=D[0]), "2020-01-01", "hire", U("hc.pers"))
    S.write_assignment(c, M, dict(base, dept_id=D[1]), d[2], "transfer", U("hc.pers"))
    S.write_assignment(c, M, dict(base, dept_id=D[0], manager_employee_id=emp["HC-1"]), d[1], "promotion", U("hc.pers"))
    c.commit()

    def hist():
        return [(r["valid_from"], r["valid_to"], r["dept_id"], r["manager_employee_id"]) for r in c.execute(
            "SELECT * FROM hrm_assignments WHERE employee_id=? ORDER BY valid_from, id", (M,)).fetchall()]

    def before(x):
        return (date.fromisoformat(x) - timedelta(days=1)).isoformat()
    check("an earlier move written after a later one goes in between; what it changed carries on",
          hist() == [("2020-01-01", before(d[1]), D[0], None), (d[1], before(d[2]), D[0], emp["HC-1"]),
                     (d[2], None, D[1], emp["HC-1"])], hist())
    S.write_assignment(c, M, dict(base, dept_id=D[2]), d[0], "correction", U("hc.pers"))
    c.commit()
    h = hist()
    check("a correction today does not wipe the moves to come", h[1] == (d[0], before(d[1]), D[2], None)
          and h[2][2] == D[2] and h[3] == (d[2], None, D[1], emp["HC-1"]), h)

    print("\n== the time tab, the lists, the downloads ==")
    for n in range(70):
        c.execute("INSERT INTO ppl_attendance (employee_id, work_date, status, check_in, check_out, late_minutes) VALUES (?,?,?,?,?,?)",
                  (emp["HC-4"], (today - timedelta(days=n)).isoformat(), "late", "08:17", "17:01", 17))
    c.commit()
    f = S.employee_file(U("hc.hrm"), emp["HC-4"], tab="time")
    check("the last 62 days, newest first", len(f["days"]) == 62 and f["days"][0]["work_date"] == now
          and f["days"][0]["late_minutes"] == 17)
    page = cl["hc.hrm"].get(f"/hr/employees/{emp['HC-4']}?tab=time").get_data(as_text=True)
    check("...on the page", "08:17" in page and "hrm.time.st.late" in page)
    check("...not for a reader without the attendance right", S.employee_file(U("hc.rec"), emp["HC-4"], tab="time")["days"] is None
          and "08:17" not in cl["hc.rec"].get(f"/hr/employees/{emp['HC-4']}?tab=time").get_data(as_text=True))
    soon = (today + timedelta(days=5)).isoformat()
    had = S.contracts_list(U("hc.hrm"), {"view": "active"})[1]
    for n in range(510):
        c.execute("INSERT INTO hrm_contracts (employee_id, contract_no, contract_type, start_date, end_date, status, seq, created_at) "
                  "VALUES (?,?,'fixed_term','2025-01-01',?,'active',?,?)", (emp["HC-4"], f"HC-CT-{n}", soon, n + 1, utcnow()))
    c.execute("INSERT INTO hrm_statutory_registrations (employee_id, kind, number) VALUES (?,'si','SI-DEMO-4')", (emp["HC-4"],))
    c.execute("UPDATE prob_employees SET birth_date='1992-02-02', address='Demo street', phone='0111', exit_date=NULL WHERE id=?", (emp["HC-4"],))
    c.commit()
    rows, total = S.contracts_list(U("hc.hrm"), {"view": "active"})
    check("contracts: the real total, not the 500 on the page", len(rows) == 500 and total == had + 510, total)
    page = cl["hc.hrm"].get("/hr/contracts?view=active").get_data(as_text=True)
    check("...the page says so and links the download", f"500 / {total}" in page and "/reporting/hrm_core_contracts?status=active" in page)
    check("...the link only for who may download", "/reporting/hrm_core_contracts" not in
          cl["hc.pers"].get("/hr/contracts?view=active").get_data(as_text=True))

    def row(un):
        out = S.export_rows(U(un), {})
        return dict(zip(out[0], next(r for r in out[1:] if r[0] == "HC-4")))
    x, y = row("hc.hrm"), row("hc.adm")
    check("employee download: birth date, address, phone, insurance number, contract", (x["birth_date"], x["address"], x["phone"],
          x["insurance_no"], x["contract_type"], x["contract_end"]) == ("1992-02-02", "Demo street", "0111", "SI-DEMO-4", "fixed_term", soon), x)
    check("...the personal ones empty without the sensitive-data right", (y["birth_date"], y["address"], y["phone"], y["insurance_no"],
          y["contract_type"]) == ("", "", "", "", "fixed_term"), y)
    c.close()


def fresh_index(app):
    from app.db import get_db
    c = get_db()
    check("the first start already has the one-template-per-code index", c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_hrm_lettpl_code'").fetchone() is not None)
    c.close()


def run():
    app = make_app("hrmhire_")
    with app.app_context():
        fresh_index(app)
        scenario(app)
    print(f"\n{len(FAIL)} failed" if FAIL else "\nall passed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(run())

"""HR rights self-test, second round: the real routes, one small factory.

    python -m app.hrm.admin.tests_holes

Throw-away SQLite DB, synthetic users only. scenario(app) also runs on a throw-away PostgreSQL database
(every name carries a run tag, so it can run there again).
Covers: a requisition whose last signer already signed or raised it, moving a decision, what a delegation
hands over, account links and the department limit, the payroll pages of a department-limited account,
double requests, approving and paying one loan, limits and imported roles told to HR, the stand-in on a
highly confidential case, overdue safety actions of somebody who left, the personnel desk's stand-in.
"""
import base64
import io
import sys
import time
from datetime import timedelta

from app.hrm.admin.tests_rights import FAIL, _app, check


def scenario(app):
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    from app.db import get_db
    from app.hrm import workflow as wf
    from app.hrm.admin import services as AD
    T = f"q{int(time.time()) % 1000000}"
    D = lambda n: (AD.today() + timedelta(days=n)).isoformat()          # noqa: E731

    def one(sql, *a):
        conn = get_db()
        try:
            r = conn.execute(sql, a).fetchone()
            return dict(r) if r else None
        finally:
            conn.close()

    def run(sql, *a):
        conn = get_db()
        try:
            i = conn.execute(sql, a).lastrowid
            conn.commit()
            return i
        finally:
            conn.close()

    run("UPDATE users SET is_active=0")
    run("UPDATE hrm_delegations SET active=0")
    run("DELETE FROM hrm_settings WHERE key IN ('wf.role_map', 'hrm_wf.sweep_day')")
    emp, uid = {}, {}
    for code, dept in (("MGR", "Sewing"), ("EMP", "Sewing"), ("HRM", "HR"), ("FM", "HR"), ("CUT", "Cutting"), ("NEW", "Cutting"),
                       ("NODEPT", None)):
        emp[code] = run("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, "
                        "employment_status, joining_date) VALUES (?,?,?,1,0,'active','2020-01-01')",
                        f"{T}-{code}", f"Demo {code}", dept and f"Demo {dept} {T}")
    SEW = f"Demo Sewing {T}"
    run("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?,?)", emp["MGR"], emp["EMP"], emp["CUT"], emp["HRM"])
    for un, role, code in (("hrm", "hr_manager", "HRM"), ("adm", "hr_admin", None), ("fm", "factory_manager", "FM"),
                           ("ceo", "ceo", None), ("root", "super_admin", None), ("it", "it_director", None),
                           ("pm", "payroll_manager", None), ("fin", "finance_payroll", None), ("pers", "hr_personnel", None),
                           ("ppm", "hr_personnel_manager", None), ("er", "hr_er_specialist", None), ("hse", "hse_officer", None),
                           ("mgr", "normal_user", "MGR"), ("emp", "normal_user", "EMP"), ("new", "normal_user", None)):
        uid[un] = run("INSERT INTO users (username, password_hash, full_name, email, role, is_active, account_status, "
                      "sig_png, created_at) VALUES (?, 'x', ?, ?, ?, 1, 'active', 'data:image/png;base64,ZGVtbw==', "
                      "'2026-01-01 00:00:00')", f"{T}.{un}", "Demo " + un,
                      f"{T}.{un}@example.invalid", role)
        if code:
            run("UPDATE prob_employees SET user_id=? WHERE id=?", uid[un], emp[code])
            run("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid[un])
    U = lambda n: one("SELECT * FROM users WHERE id=?", uid[n])                                          # noqa: E731
    on = lambda n, v: run("UPDATE users SET is_active=? WHERE id=?", v, uid[n])                          # noqa: E731
    limit = lambda n, d: run("UPDATE users SET scope_department=? WHERE id=?", d, uid[n])                # noqa: E731
    task = lambda i: one("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", i)          # noqa: E731
    bell = lambda n, like: one("SELECT * FROM notifications WHERE target_user=? AND (ext_key LIKE ? OR message LIKE ?) "   # noqa: E731,E501
                               "ORDER BY id DESC LIMIT 1", f"{T}.{n}", like, like)
    audit = lambda like: one("SELECT * FROM audit_logs WHERE detail LIKE ? ORDER BY id DESC LIMIT 1", like)   # noqa: E731
    clients = {}

    def cl(n):
        if n not in clients:
            clients[n] = app.test_client()
            with clients[n].session_transaction() as s:
                s["uid"], s["ep"], s["auth_at"], s["_csrf_token"] = uid[n], 0, int(time.time()), "tok"
        return clients[n]

    def get(n, url):
        r = cl(n).get(url)
        return r.status_code, r.get_data(as_text=True)

    def post(n, url, **data):
        """(status, the flashed codes)."""
        r = cl(n).post(url, data={"_csrf": "tok", **data}, content_type="multipart/form-data")
        with cl(n).session_transaction() as s:
            return r.status_code, [m for _, m in s.pop("_flashes", [])]

    def act(n, i, decision="approve"):
        return post(n, f"/hr/act/{task(i)['id']}", decision=decision, reason="demo reason")

    def move(n, tid, to):
        return post(n, f"/hr/tasks/{tid}/move", to_user=f"{T}.{to}", reason="demo reason")[1]

    # ---- 1: a requisition whose last signer already signed it or raised it -----------------------------------------------------
    from app.hrm.processes import PROCESSES, S

    def req(who):
        """One requisition straight through the engine, up to where it stops; {step: who signs}."""
        ctx = {"employee_id": None}
        i = wf.start("p11_requisition", "requisition", 0, U(who), ctx)["id"]
        for _ in range(9):
            t = task(i)
            if not t:
                break
            who_ = next((n for n in ("adm", "hrm", "fm", "ceo", who) if U(n)["is_active"] and wf.act(t["id"], U(n), "approve", "ok",
                                                                             {"match": False})["ok"]), None)
            if not who_:
                break
        return i

    i = req("fm")
    st = wf.state(i)
    skipped = one("SELECT * FROM hrm_wf_log WHERE instance_id=? AND action='skip' AND from_step='ceo'", i)
    check("1: the factory manager's own requisition ends although the CEO stood in for them", st["status"] == "completed"
          and skipped and "role:ceo" in skipped["reason"], (st["status"], task(i)))
    conn = get_db()
    who = {r["acted_by"] for r in conn.execute("SELECT acted_by FROM hrm_wf_tasks WHERE instance_id=? AND kind='decision' "
                                               "AND status='done'", (i,))}
    conn.close()
    check("1: ... with two different deciders, none of them the requester", len(who) == 2 and not who & {uid["fm"]}, who)
    check("1: ... and the requester hears it", bell("fm", f"hrm:end:{i}:%"))
    i = req("hrm")
    check("1: the HR manager's own requisition ends too", wf.state(i)["status"] == "completed", task(i))
    i = req("mgr")
    check("1: a normal one still needs the CEO", wf.state(i)["status"] == "completed" and not one(
        "SELECT 1 FROM hrm_wf_log WHERE instance_id=? AND action='skip' AND from_step='ceo'", i))
    on("ceo", 0)
    i = req("mgr")
    check("1: no CEO at all: the factory manager who signed already does not sign twice, it waits",
          wf.state(i)["status"] == "open" and task(i)["step_key"] == "ceo", wf.state(i)["status"])
    on("ceo", 1)
    # one that was already stuck before this fix (the factory manager raised it, the CEO stood in): the daily sweep ends it
    run("UPDATE hrm_wf_instances SET requester_user_id=? WHERE id=?", uid["fm"], i)
    run("UPDATE hrm_wf_tasks SET acted_by=? WHERE instance_id=? AND step_key='factory_manager'", uid["ceo"], i)
    wf.daily_sweep()
    check("1: the daily sweep closes one that was stuck already", wf.state(i)["status"] == "completed" and not task(i),
          (wf.state(i)["status"], task(i)))

    # ---- 30: a decision moves only inside its desk ------------------------------------------------------------------------------
    PROCESSES["zz_hr"] = {"version": 1, "title": "Demo decision", "start": "hr", "steps": [
        S("hr", "role:hr_manager", "end", "decision", "notify_end")]}
    i = wf.start("zz_hr", "employee", emp["EMP"], U("emp"), {"employee_id": emp["EMP"]})["id"]
    t = task(i)
    check("30: an HR specialist cannot be handed the HR manager's decision", move("adm", t["id"], "ppm") == ["hrm.adm.err.move_desk"]
          and move("adm", t["id"], "er") == ["hrm.adm.err.move_desk"] and task(i)["assignee_role"] == "hr_manager", task(i))
    move("adm", t["id"], "fm")
    b = bell("hrm", f"hrm:moved:{t['id']}:%")
    check("30: its stand-in can, and the desk is told who moved it and why", task(i)["assignee_user_id"] == uid["fm"] and b
          and f"{T}.adm" in b["message"] and "demo reason" in b["message"], b)
    from app.hrm.bell_text import localise
    ar = localise(b["title"], b["message"], "ar") if b else ()
    check("30: ... in Arabic too", "نقل" in str(ar) and "moved" not in str(ar), ar)
    check("30: a step held by name keeps its desk", move("adm", task(i)["id"], "ppm") == ["hrm.adm.err.move_desk"])

    i = wf.start("zz_hr", "employee", emp["HRM"], U("hrm"), {"employee_id": emp["HRM"]})["id"]      # goes to the stand-in
    second = run("INSERT INTO users (username, password_hash, role, is_active, account_status, created_at) VALUES (?, 'x', "
                 "'hr_manager', 1, 'active', '2026-01-01')", f"{T}.hrm2")
    check("30: a step that went to a stand-in may come home", task(i)["assignee_role"] == "factory_manager"
          and move("adm", task(i)["id"], "hrm2") == ["hrm.adm.msg.moved"], task(i))
    run("UPDATE users SET is_active=0 WHERE id=?", second)

    # ---- 32: an account link opens a file and a payslip -------------------------------------------------------------------------
    limit("adm", SEW)
    post("adm", f"/hr/employees/{emp['NEW']}/link", user_id=str(uid["new"]))
    check("32: a department-limited account links nobody outside it", not one("SELECT user_id FROM prob_employees WHERE id=?",
                                                                             emp["NEW"])["user_id"])
    run("UPDATE users SET employee_id=? WHERE id=?", f"{T}-NEW", uid["new"])
    pair = f'value="{uid["new"]}:{emp["NEW"]}"'
    check("32: ... nor sees it suggested", pair not in get("adm", "/hr/employees/links")[1])
    post("adm", "/hr/employees/links/confirm", pair=f"{uid['new']}:{emp['NEW']}")
    check("32: ... nor confirms it in bulk", not one("SELECT user_id FROM prob_employees WHERE id=?", emp["NEW"])["user_id"])
    limit("adm", None)
    check("32: without the limit it is suggested", pair in get("adm", "/hr/employees/links")[1])
    post("adm", f"/hr/employees/{emp['NEW']}/link", user_id=str(uid["new"]))
    check("32: ... and linked as before", one("SELECT user_id FROM prob_employees WHERE id=?", emp["NEW"])["user_id"] == uid["new"])

    # ---- 33: a department-limited payroll / onboarding / probation account ---------------------------------------------------------
    if not one("SELECT id FROM hrm_pay_periods WHERE period='2019-01'"):
        run("INSERT INTO hrm_pay_periods (period, status, created_by, created_at) VALUES ('2019-01','locked','demo','2026-01-01')")
    rid = run("INSERT INTO hrm_pay_runs (period, status, created_by, created_at) VALUES ('2019-01','locked','demo','2026-01-01')")
    for n, code in enumerate(("EMP", "CUT", "NODEPT")):
        run("INSERT INTO hrm_pay_run_emps (run_id, employee_id, employee_code, gross, deductions, net, issues_json, inputs_json) "
            "VALUES (?,?,?,'1000','0','1000','[]','{}')", rid, emp[code], f"{T}-{code}")
    c0, all_ = get("pm", f"/hr/payroll/runs/{rid}")
    limit("pm", SEW)
    c1, mine = get("pm", f"/hr/payroll/runs/{rid}")
    check("33: a limited payroll account sees its department only", c0 == c1 == 200 and f"{T}-CUT" in all_ and f"{T}-NODEPT" in all_
          and f"{T}-EMP" in mine and f"{T}-CUT" not in mine and f"{T}-NODEPT" not in mine, (c0, c1))
    check("33: ... and the page says why, to them only", "hrm.pay.dept_limit" in mine and SEW in mine and "hrm.pay.dept_limit" not in all_)
    r = post("pm", f"/hr/payroll/runs/{rid}/act", decision="approve")
    check("33: ... a whole-month action is refused with the reason", r == (403, ["hrm.pay.err.scope_run"]), r)
    check("33: ... the bank file too", get("pm", f"/hr/payroll/runs/{rid}/bank.csv")[0] in (403, 404)
          and get("pm", f"/hr/payroll/runs/{rid}/employees/{emp['CUT']}")[0] in (403, 404))
    check("33: ... the month list opens too", get("pm", "/hr/payroll")[0] == 200)
    limit("pm", None)
    check("33: without the limit nothing changed", f"{T}-CUT" in get("pm", f"/hr/payroll/runs/{rid}")[1])
    run("DELETE FROM hrm_pay_run_emps WHERE run_id=?", rid)
    run("DELETE FROM hrm_pay_runs WHERE id=?", rid)
    plans, cases = {}, {}
    for code in ("EMP", "CUT"):
        plans[code] = run("INSERT INTO hrm_onb_plans (ref, employee_id, start_date, day90_date, status, created_at) "
                          "VALUES (?,?,?,?,'active','2026-01-01')", f"{T}-P-{code}", emp[code], D(-5), D(85))
        cases[code] = run("INSERT INTO prob_cases (case_no, employee_id, department, status, probation_start_date, "
                          "probation_end_date, is_deleted, created_at) VALUES (?,?,'Demo','draft',?,?,0,'2026-01-01')",
                          f"{T}-C-{code}", emp[code], D(-5), D(85))
    from app.hrm.onboard import services as OB
    from app.probation import services as PB

    def sees(n):
        conn = get_db()
        try:
            return ([c for c in plans if OB.can_see_plan(conn, U(n), OB.get_plan(conn, plans[c]))],
                    [c for c in plans if plans[c] in {p["id"] for p in OB.list_plans(conn, user=U(n))}],
                    [c for c in cases if PB.can_view_case(U(n), one("SELECT * FROM prob_cases WHERE id=?", cases[c]))],
                    [c for c in cases if cases[c] in {x["id"] for x in PB.list_cases(U(n))}])
        finally:
            conn.close()
    both, sew = ["EMP", "CUT"], ["EMP"]
    check("33: without a limit HR sees every plan and probation case", sees("hrm") == (both,) * 4, sees("hrm"))
    limit("hrm", SEW)
    check("33: with one, the department only: plans and probation cases", sees("hrm") == (sew,) * 4, sees("hrm"))
    check("33: ... through the pages", get("hrm", f"/hr/probation/cases/{cases['CUT']}")[0] in (403, 404)
          and get("hrm", f"/hr/probation/cases/{cases['EMP']}")[0] == 200
          and f"{T}-P-CUT" not in get("hrm", "/hr/onboarding/plans")[1]
          and post("hrm", "/hr/probation/cases/new", employee_id=str(emp["NODEPT"]))[0] == 403)
    limit("hrm", None)

    # ---- 35: one tap is one request ---------------------------------------------------------------------------------------------
    adv = dict(kind="advance", principal="900", installments="3", reason="demo")
    r = [post("emp", "/hr/me/advances", **adv)[1] for _ in range(2)]
    n = one("SELECT COUNT(*) AS n FROM hrm_advances WHERE employee_id=?", emp["EMP"])["n"]
    check("35: the same advance twice is one request", n == 1 and r[1] == ["hrm.pay.err.adv_twice"], (n, r))
    check("35: another amount is a new request", post("emp", "/hr/me/advances", **dict(adv, principal="700"))[1] == ["hrm.pay.msg.requested"])
    check("35: the form is locked after the first tap", 'method="post" data-once' in get("emp", "/hr/me/advances")[1])

    # ---- 36: whoever approved a loan does not pay it out ----------------------------------------------------------------------------
    a = one("SELECT * FROM hrm_advances WHERE employee_id=? ORDER BY id LIMIT 1", emp["EMP"])
    i = a["wf_instance_id"]
    act("mgr", i)
    r = post("adm", "/hr/tasks/delegations", from_user=f"{T}.pm", to_user=f"{T}.fin", start_date=D(0), end_date=D(2), reason="Leave")
    check("36: Finance stands in for the payroll manager", r[1] and r[1][0].startswith("hrm.adm.msg.delegated"), r)
    act("fin", i)
    check("36: ... and approves the loan", task(i)["step_key"] == "disburse", task(i))
    r = act("fin", i)
    check("36: ... but does not pay it out as well", r[1] == ["hrm.msg.already_decided"] and task(i)
          and one("SELECT status FROM hrm_advances WHERE id=?", a["id"])["status"] != "disbursed", (r, task(i)))
    check("36: ... nor sees it in the inbox", i not in {t["instance_id"] for t in wf.pending_for(U("fin"))})
    run("UPDATE hrm_delegations SET active=0")
    a2 = one("SELECT * FROM hrm_advances WHERE employee_id=? ORDER BY id DESC LIMIT 1", emp["EMP"])["wf_instance_id"]
    act("mgr", a2), act("pm", a2)
    check("36: a loan the payroll manager approved is paid by Finance as before", task(a2)["step_key"] == "disburse"
          and i != a2 and a2 in {t["instance_id"] for t in wf.pending_for(U("fin"))})

    # ---- 31: what a delegation hands over --------------------------------------------------------------------------------------------
    r = post("hrm", "/hr/tasks/delegations", to_user=f"{T}.pm", start_date=D(0), end_date=D(2), reason="Leave")
    body = get("hrm", "/hr/tasks")[1]
    check("31: a partial stand-in: the lender is told, and the page names the steps left behind",
          r[1] == ["hrm.adm.msg.delegated_part"] and 'data-i18n="hrm.adm.tk.left"' in body and 'data-i18n="hrm.proc.p25_exit"' in body, r)
    check("31: ... the stand-in sees the same list", 'data-i18n="hrm.adm.tk.left"' in get("pm", "/hr/tasks")[1])
    i = wf.start("zz_hr", "employee", emp["EMP"], U("emp"), {"employee_id": emp["EMP"]})["id"]
    check("31: ... and cannot take a step outside their own rights", act("pm", i)[1] == ["hrm.msg.not_assignee"] or task(i), task(i))
    run("UPDATE hrm_delegations SET active=0")
    check("31: somebody with none of the rights is refused", post("hrm", "/hr/tasks/delegations", to_user=f"{T}.mgr", start_date=D(0),
                                                              end_date=D(2), reason="Leave")[1] == ["hrm.adm.err.cannot_carry"])
    r = post("hrm", "/hr/tasks/delegations", to_user=f"{T}.fm", start_date=D(0), end_date=D(2), reason="Leave")
    check("31: the stand-in desk takes everything", r[1] == ["hrm.adm.msg.delegated"] and act("fm", i)[0] == 302 and not task(i), (r, task(i)))
    run("UPDATE hrm_delegations SET active=0")

    # ---- 37, 38: the limit and imported roles are told to HR ---------------------------------------------------------------------------
    r = post("it", f"/admin/registrations/{uid['ppm']}/role", role="hr_personnel_manager", scope_department=SEW)
    b = bell("hrm", f"%department limit of {T}.ppm%")
    check("37: a new department limit on an HR account is audited and told to HR", b and f"no limit -> {SEW}" in b["message"]
          and audit(f"{T}.ppm: department no limit -> {SEW}"), (r, b))
    check("37: ... in Arabic", b and "حصر" in localise(b["title"], b["message"], "ar")[1], b)
    post("it", f"/admin/registrations/{uid['ppm']}/role", role="hr_personnel_manager")
    b = bell("hrm", f"%department limit of {T}.ppm%")
    check("37: ... and so is taking it away", b and f"{SEW} -> no limit" in b["message"], b)
    last = b and b["id"]
    post("it", f"/admin/registrations/{uid['ppm']}/role", role="hr_personnel_manager")
    check("37: ... nothing changed, nothing told", bell("hrm", f"%department limit of {T}.ppm%")["id"] == last)
    r = post("root", "/admin/users/import", role="payroll_manager", pw_mode="random", lang="tr", file=(io.BytesIO(
        f"username,full_name,email\n{T}.imp,Demo imp,{T}.imp@example.invalid\n".encode()), "users.csv"))
    b = bell("hrm", f"%{T}.imp%")
    check("38: an HR role given by the user import is told to HR", one("SELECT id FROM users WHERE username=?", f"{T}.imp") and b
          and "payroll_manager" in b["message"] and audit(f"{T}.imp%payroll_manager%"), (r, b))
    u = one("SELECT lang_pref, must_change_password FROM users WHERE username=?", f"{T}.imp")
    check("38: ... the new account starts in the chosen language and must choose its own password", tuple(u.values()) == ("tr", 1), u)
    pw = lambda n: one("SELECT password_hash FROM users WHERE username=?", n)["password_hash"]
    old, root = pw(f"{T}.imp"), pw(f"{T}.root")
    post("root", "/admin/users/add", username=f"{T}.new", password="demo-pass-1", full_name="Demo New", role="hr_manager")
    ink = [(one("SELECT sig_png FROM users WHERE username=?", f"{T}.{n}") or {}).get("sig_png") or "" for n in ("new", "imp")]
    check("a new account can sign at once, made on the page or imported", all(x.startswith("data:image/png") for x in ink), [x[:20] for x in ink])
    again = lambda **f: cl("root").post("/admin/users/import", content_type="multipart/form-data", data={
        "_csrf": "tok", "role": "payroll_manager", "pw_mode": "random", "file": (io.BytesIO(
            f"username,full_name,email\n{T}.imp,Demo imp,\n{T}.root,Demo root,\n".encode()), "users.csv"), **f}).get_data(as_text=True)
    again()
    kept = pw(f"{T}.imp") == old
    page = again(renew="1")
    new = pw(f"{T}.imp")
    from werkzeug.security import check_password_hash
    sheet = base64.b64decode(page.split("base64,")[1].split('"')[0]).decode("utf-8-sig").split()[-1].split(",")[-1]
    run("UPDATE users SET last_login_at='2026-01-01' WHERE username=?", f"{T}.imp")
    again(renew="1")
    check("38: ... a lost sheet: a new password on request only, only for an account nobody used", kept and new != old and check_password_hash(new, sheet)
          and pw(f"{T}.imp") == new and pw(f"{T}.root") == root, (kept, new != old))

    # ---- 39: a highly confidential case about the only HR manager ------------------------------------------------------------------------
    post("er", "/hr/er/cases/new", case_type="general", employee_id=str(emp["HRM"]), title="Demo complaint", severity="high",
         confidentiality="highly_confidential")
    c = one("SELECT * FROM hrm_er_cases WHERE employee_id=? ORDER BY id DESC LIMIT 1", emp["HRM"])
    i, url = c["wf_instance_id"], f"/hr/er/cases/{c['id']}"
    check("39: before the decision the factory manager does not open it", get("fm", url)[0] == 404)
    post("er", url + "/step", stage="notified", body="Demo allegation")
    post("er", url + "/step", stage="responded", outcome="statement", body="Demo answer")
    r = act("er", i)
    t = task(i)
    check("39: the decision went to the factory manager, who can read the case", t["step_key"] == "decide"
          and t["assignee_role"] == "factory_manager" and get("fm", url)[0] == 200, (r, t))
    check("39: ... nobody else can: the HR manager it is about, the CEO, the personnel manager",
          (get("hrm", url)[0], get("ceo", url)[0], get("ppm", url)[0]) in ((302, 404, 404), (404, 404, 404)),
          [get(n, url)[0] for n in ("hrm", "ceo", "ppm")])       # 302: to the employee's own page
    r = post("fm", url + "/decide", outcome="no_action", rationale="Demo")
    c = one("SELECT * FROM hrm_er_cases WHERE id=?", c["id"])
    check("39: ... and decides it", not task(i) and c["outcome_code"] == "no_action", (r, c["status"], c["outcome_code"]))
    check("39: ... and still reads what they decided", get("fm", url)[0] == 200)

    # ---- 27: an overdue safety action whose owner left ---------------------------------------------------------------------------------------
    inc = run("INSERT INTO hrm_safety_incidents (ref, kind, severity, status, occurred_on, summary, created_at) VALUES "
              "(?,'injury','minor','actions_pending',?,'Demo','2026-01-01')", f"{T}-HSE", D(-9))
    for who_ in ("new", "emp"):
        run("INSERT INTO hrm_safety_actions (incident_id, action_type, description, owner_user_id, due_date, status, created_at) "
            "VALUES (?,'corrective','Demo guard',?,?,'open','2026-01-01')", inc, uid[who_], D(-1))
    on("new", 0)
    from app.hrm.safety import services as SF
    SF.sweep()
    conn = get_db()
    rung = sorted(r["target_user"] for r in conn.execute("SELECT target_user FROM notifications WHERE message LIKE ? AND title="
                                                         "'Safety action overdue'", (f"{T}-HSE%",)))
    conn.close()
    check("27: the owner is rung; for one who left, the safety officer", f"{T}.emp" in rung and f"{T}.hse" in rung
          and f"{T}.new" not in rung, rung)

    # ---- 41: the personnel desk's stand-in ---------------------------------------------------------------------------------------------------
    on("pers", 0)
    conn = get_db()
    b = {pk: wf._backup(conn, "hr_personnel", set(), {}, pk)[0] for pk in ("p24_job_change", "p25_exit", "p21_employee_file",
                                                                           "p14_onboarding")}
    conn.close()
    check("41: with no personnel specialist the personnel manager stands in, except where they sign the file or lack the right",
          b == {"p24_job_change": "hr_personnel_manager", "p25_exit": "hr_personnel_manager", "p21_employee_file": "hr_manager",
                "p14_onboarding": "hr_manager"}, b)


def main():
    app = _app()
    with app.app_context():
        scenario(app)
    print("\n%d failure(s)" % len(FAIL) if FAIL else "\nALL GREEN")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if main() else 1)

"""HR engine + rights self-test: who may take a step when somebody is missing, and who may change roles.

    python -m app.hrm.admin.tests_rights

Throw-away SQLite DB, synthetic users only. scenario(app) also runs on a throw-away PostgreSQL database.
Covers: backup roles, "nobody can act" -> super admins, one person never decides twice (directly or by
delegation), reassign_tasks (+ account switched off / suspended), the daily sweep (late, twice late, stuck),
accounts limited to a department, moving a step by hand, the role map, own-role changes, old -> new audit + the HR manager's bell, role and
account-link requests, the record guard on both inbox routes, finance without exit management.
"""
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[3]


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    for k in ("TC_SMTP_HOST", "SMTP_HOST", "MAIL_SERVER"):
        os.environ.pop(k, None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_rights_"), "r.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def scenario(app):
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    from app.db import get_db, utcnow
    from app.accounts import services as ACC
    from app.hrm import workflow as wf
    from app.hrm.admin import services as AD
    from app.hrm.processes import PROCESSES, S
    PROCESSES["zz_demo"] = {"version": 1, "title": "Demo chain", "start": "mgr", "notify_done": True, "steps": [
        S("mgr", "manager_of:subject", "hr", "decision", "notify_end", sla_hours=24),
        S("hr", "role:hr_manager", "fm", "decision", "notify_end", sla_hours=24),
        S("fm", "role:factory_manager", "end", "decision", "notify_end", sla_hours=24)]}
    PROCESSES["zz_task"] = {"version": 1, "title": "Demo task", "start": "rec", "steps": [
        S("rec", "role:hr_recruiter", "end", sla_hours=24)]}

    def one(sql, a=()):
        conn = get_db()
        try:
            r = conn.execute(sql, a).fetchone()
            return dict(r) if r else None
        finally:
            conn.close()

    def run(sql, a=()):
        conn = get_db()
        try:
            conn.execute(sql, a)
            conn.commit()
        finally:
            conn.close()

    # only the demo people below hold anything
    run("UPDATE users SET is_active=0")
    run("DELETE FROM hrm_settings WHERE key IN ('wf.role_map', 'hrm_wf.sweep_day')")
    emp, uid = {}, {}
    for code in ("RG-MGR", "RG-EMP", "RG-HRM", "RG-EMP2", "RG-NEW"):
        run("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, "
            "employment_status) VALUES (?,?,'Demo Rights',1,0,'active')", (code, "Demo " + code))
        emp[code] = one("SELECT id FROM prob_employees WHERE employee_code=?", (code,))["id"]
    for code in ("RG-EMP", "RG-EMP2"):
        run("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["RG-MGR"], emp[code]))
    for un, role, code in (("rg.hrm", "hr_manager", "RG-HRM"), ("rg.adm", "hr_admin", None), ("rg.fm", "factory_manager", None),
                           ("rg.ceo", "ceo", None), ("rg.root", "super_admin", None), ("rg.it", "it_director", None),
                           ("rg.mgr", "normal_user", "RG-MGR"), ("rg.emp", "normal_user", "RG-EMP"),
                           ("rg.fin", "finance_payroll", None), ("rg.pers", "hr_personnel", None),
                           ("rg.new", "normal_user", None), ("rg.onb", "it_onboarding", None), ("rg.std", "cfo", None)):
        run("INSERT INTO users (username, password_hash, full_name, email, role, is_active, account_status, created_at) "
            "VALUES (?, 'x', ?, ?, ?, 1, 'active', '2026-01-01 00:00:00')", (un, "Demo " + un, un + "@example.invalid", role))
        uid[un] = one("SELECT id FROM users WHERE username=?", (un,))["id"]
        if code:
            run("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
            run("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
    U = lambda n: one("SELECT * FROM users WHERE id=?", (uid[n],))                                    # noqa: E731
    on = lambda n, v=1: run("UPDATE users SET is_active=? WHERE id=?", (v, uid[n]))                    # noqa: E731
    start = lambda who, code="RG-EMP", pk="zz_demo": wf.start(pk, "employee", emp[code], U(who),       # noqa: E731
                                                             {"employee_id": emp[code]})["id"]
    task = lambda i: one("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", (i,))     # noqa: E731
    bell = lambda who, like: one("SELECT * FROM notifications WHERE target_user=? AND ext_key LIKE ? "   # noqa: E731
                                 "ORDER BY id DESC LIMIT 1", (who, like))
    logs = lambda i, a: one("SELECT * FROM hrm_wf_log WHERE instance_id=? AND action=? ORDER BY id DESC "  # noqa: E731
                            "LIMIT 1", (i, a))
    audit = lambda a: (one("SELECT detail FROM audit_logs WHERE action=? ORDER BY id DESC LIMIT 1", (a,)) or {}).get("detail", "")  # noqa: E731,E501

    def act(i, who, d="approve", why="demo reason"):
        return wf.act(task(i)["id"], U(who), d, why)

    # ---- the numbers in the bells: every (table, column) exists -----------------------------------------
    for t, (tab, col) in wf._REFS.items():
        try:
            one(f"SELECT {col} FROM {tab} LIMIT 1")
            ok = True
        except Exception:
            ok = False
        check(f"bell reference column exists: {t}", ok)

    # ---- backup roles (j4-0, j4-4) ------------------------------------------------------------------------
    i = start("rg.hrm")                                      # the only HR manager asks
    check("manager decides first", task(i)["assignee_user_id"] == uid["rg.mgr"] and act(i, "rg.mgr")["ok"])
    t = task(i)
    check("the only HR manager is the requester: the step goes to the factory manager", t["assignee_role"] == "factory_manager", t)
    check("the reroute is logged with both roles", "role:hr_manager" in (logs(i, "assignee_fallback") or {}).get("reason", "")
          and "routed to role:factory_manager" in logs(i, "assignee_fallback")["reason"])
    check("only whoever can act is belled", bell("rg.fm", f"hrm:task:{t['id']}:%") and not bell("rg.hrm", f"hrm:task:{t['id']}%"))
    check("the backup acts", act(i, "rg.fm")["ok"])
    t = task(i)
    check("the factory manager decided already: the last step goes to the CEO", t["assignee_role"] == "ceo", t)
    check("and the factory manager cannot take it", act(i, "rg.fm")["error"] in ("not_assignee", "hrm.msg.already_decided"))
    check("CEO closes it", act(i, "rg.ceo")["ok"] and wf.state(i)["status"] == "completed")
    b = bell("rg.hrm", f"hrm:end:{i}:%")
    check("the requester hears it is approved, with the number (j1-12)", b and "RG-EMP was approved" in b["message"], b)

    on("rg.fm", 0), on("rg.ceo", 0)
    i = start("rg.hrm")
    act(i, "rg.mgr")
    t = task(i)
    b = bell("rg.root", f"hrm:stuck:{t['id']}:%")
    check("nobody at all: every super admin is belled with the record link", b and b["link"] and "nobody can act" in b["message"], b)
    on("rg.fm"), on("rg.ceo")
    run("DELETE FROM hrm_settings WHERE key='hrm_wf.sweep_day'")
    wf.daily_sweep()
    check("the daily sweep picks it up once somebody can act", task(i)["assignee_role"] == "factory_manager", task(i))

    # ---- one person, one decision (j4-7) --------------------------------------------------------------------
    i = start("rg.emp")
    act(i, "rg.mgr")
    D = AD.today()
    did, err = AD.add_delegation(U("rg.fm"), {"to_user": "rg.hrm", "start_date": D.isoformat(),
                                              "end_date": (D + timedelta(days=2)).isoformat(), "reason": "demo"})
    check("factory manager delegates to the HR manager", did, err)
    check("HR manager decides her own step", act(i, "rg.hrm")["ok"])
    r = act(i, "rg.hrm")
    check("and not the next one by delegation", r.get("error") == "hrm.msg.already_decided", r)
    check("nor is it in her inbox", not [x for x in wf.pending_for(U("rg.hrm")) if x["instance_id"] == i])
    check("the factory manager still can", act(i, "rg.fm")["ok"])
    AD.end_delegation(U("rg.fm"), did)

    # ---- reassign_tasks (j3-2, j4-3, j3-20) -----------------------------------------------------------------
    a, b2 = start("rg.emp"), start("rg.hrm", "RG-EMP2")
    conn = get_db()
    n = wf.reassign_tasks(conn, uid["rg.mgr"], "transfer", U("rg.adm"), to_user_id=uid["rg.pers"], employee_id=emp["RG-EMP2"])
    conn.commit()
    conn.close()
    check("employee_id: only that employee's case moves", n == 1 and task(b2)["assignee_user_id"] == uid["rg.pers"]
          and task(a)["assignee_user_id"] == uid["rg.mgr"], n)
    check("the move is logged old -> new with the reason", "rg.mgr -> rg.pers: transfer" == logs(b2, "reassign")["reason"]
          and logs(b2, "reassign")["actor"] == "rg.adm")
    check("the new holder is belled", bell("rg.pers", f"hrm:task:{task(b2)['id']}:%"))
    conn = get_db()
    n = wf.reassign_tasks(conn, uid["rg.pers"], "left", "system", to_user_id=uid["rg.hrm"])
    conn.commit()
    conn.close()
    check("never to the requester: it goes on to the backup role", n == 1 and task(b2)["assignee_user_id"] is None
          and task(b2)["assignee_role"] == "factory_manager", task(b2))
    ok, _ = ACC.suspend(U("rg.root"), uid["rg.mgr"])
    check("suspending an account moves its HR steps to the HR manager", ok and task(a)["assignee_role"] == "hr_manager", task(a))
    run("UPDATE users SET is_active=1, account_status='active' WHERE id=?", (uid["rg.mgr"],))
    c = app.test_client()

    def login(n):
        with c.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], U(n).get("session_epoch") or 0, "tok"

    def post(n, url, **data):
        login(n)
        return c.post(url, data=dict({"_csrf": "tok"}, **data))

    def get(n, url):
        login(n)
        r = c.get(url)
        return r.status_code, r.get_data(as_text=True)

    a = start("rg.emp")
    post("rg.root", f"/admin/users/{uid['rg.mgr']}/toggle")
    check("switching an account off does the same", task(a)["assignee_role"] == "hr_manager" and not U("rg.mgr")["is_active"], task(a))
    on("rg.mgr")

    # ---- late steps (j4-5) --------------------------------------------------------------------------------------
    run("DELETE FROM hrm_settings WHERE key='hrm_wf.sweep_day'")
    run("UPDATE hrm_wf_tasks SET status='cancelled' WHERE status='open'")
    a, b2 = start("rg.emp"), start("rg.emp", "RG-EMP2")
    run("UPDATE hrm_wf_tasks SET created_at='2026-01-01 00:00:00', due_at='2026-01-02 00:00:00' WHERE id=?", (task(a)["id"],))
    now = wf.datetime.strptime(utcnow(), "%Y-%m-%d %H:%M:%S")
    run("UPDATE hrm_wf_tasks SET created_at=?, due_at=? WHERE id=?",
        (str(now - timedelta(hours=25)), str(now - timedelta(hours=1)), task(b2)["id"]))
    day = wf._today()
    check("the sweep runs", wf.daily_sweep() >= 2)
    x, y = bell("rg.mgr", f"hrm:late:{day}:%"), bell("rg.hrm", f"hrm:late2:{day}:%")
    check("the holder is reminded once for both late steps", x and x["message"].startswith("2 HR steps"), x)
    check("the HR manager hears only of the one late by a second period", y and y["message"].startswith("1 HR steps"), y)
    check("once a day", wf.daily_sweep() == 0)
    from app.approvals import scheduler
    check("the sweep is on the scheduler", "hrm_wf_overdue" in [n for n, _ in scheduler._sweeps()])
    from app.hrm.bell_text import localise
    check("the late bell reads in Arabic", x and "متأخرة" in "".join(localise(x["title"], x["message"], "ar")), x)

    # ---- moving one step by hand (j3-2, j4-0) -------------------------------------------------------------------
    mv = lambda who, to, why="away", tid=None: AD.move_task(U(who), tid or task(a)["id"], to, why)       # noqa: E731
    check("the reason is required", mv("rg.adm", "rg.hrm", " ") == "hrm.adm.err.reason")
    check("never to oneself", mv("rg.adm", "rg.adm") == "hrm.adm.err.move_self")
    check("never to the requester / subject", mv("rg.adm", "rg.emp") in ("hrm.adm.err.move_barred", "hrm.adm.err.not_hr_user"))
    check("an employee cannot move anything", mv("rg.emp", "rg.hrm") == "hrm.adm.err.move_no")
    check("personnel cannot either", mv("rg.pers", "rg.hrm") == "hrm.adm.err.move_no")
    r = post("rg.pers", f"/hr/tasks/{task(a)['id']}/move", to_user="rg.hrm", reason="x")
    check("... nor through the route", r.status_code in (302, 403) and task(a)["assignee_user_id"] == uid["rg.mgr"])
    login("rg.adm")
    r = c.post(f"/hr/tasks/{task(a)['id']}/move", data={"to_user": "rg.hrm", "reason": "x"})
    check("the move needs the CSRF token", r.status_code in (400, 403) and task(a)["assignee_user_id"] == uid["rg.mgr"])
    s, body = get("rg.adm", "/hr/tasks")
    check("HR admin sees the open steps and the form", s == 200 and f"/hr/tasks/{task(a)['id']}/move" in body, s)
    check("a manager does not", "/move" not in get("rg.mgr", "/hr/tasks")[1])
    post("rg.adm", f"/hr/tasks/{task(a)['id']}/move", to_user="rg.hrm", reason="manager away")
    check("HR admin moves it, logged and audited old -> new", task(a)["assignee_user_id"] == uid["rg.hrm"]
          and "rg.mgr -> rg.hrm: manager away" in logs(a, "reassign")["reason"] and "rg.mgr -> rg.hrm" in audit("hrm_adm_task_move"))
    check("the HR manager acts on it", act(a, "rg.hrm")["ok"])
    t = task(a)
    check("she decided a step, so the next is the factory manager's", t["assignee_role"] == "factory_manager", t)
    check("a role step cannot be handed to somebody outside that desk", mv("rg.adm", "rg.pers") == "hrm.adm.err.move_desk",
          mv("rg.adm", "rg.pers"))
    check("nor to somebody who already decided", mv("rg.adm", "rg.hrm") == "hrm.adm.err.move_barred")
    check("but to its backup", mv("rg.adm", "rg.ceo") is None and task(a)["assignee_user_id"] == uid["rg.ceo"])
    j = start("rg.hrm")
    check("the HR manager cannot move the case she asked for", mv("rg.hrm", "rg.ceo", tid=task(j)["id"]) == "hrm.adm.err.move_no")

    # ---- role map (j4-6) --------------------------------------------------------------------------------------------
    k = start("rg.emp", pk="zz_task")
    check("a recruiter step without a recruiter goes to the HR manager", task(k)["assignee_role"] == "hr_manager", task(k))
    check("the map is empty by default", wf.role_map(get_db()) == {})
    seen = lambda n: [x for x in wf.pending_for(U(n)) if x["instance_id"] == k]                          # noqa: E731
    check("and nobody stands in", not seen("rg.std"))
    check("only a super admin edits it", AD.set_role_map(U("rg.hrm"), "hr_manager", ["cfo"]) == "hrm.adm.err.forbidden"
          and AD.set_role_map(U("rg.it"), "hr_manager", ["cfo"]) == "hrm.adm.err.forbidden")
    check("never the ordinary user role", AD.set_role_map(U("rg.root"), "hr_manager", ["normal_user"]) == "hrm.adm.err.bad_value")
    check("every existing role is offered, the real director and finance ones too", "cfo" in AD.stand_in_roles()
          and "it_manager" in AD.stand_in_roles() and "hr_manager" not in AD.stand_in_roles())
    check("a role that cannot open HR pages is refused with the way out", AD.set_role_map(U("rg.root"), "hr_manager", ["cfo"])
          == "hrm.adm.err.map_no_access")
    from app.security import ROLES
    post("rg.root", "/admin/roles/save", role_key="cfo", label="CFO",
         **{"perms[]": list(ROLES["cfo"]["perms"]) + ["hrm_payroll_view"]})
    check("role permissions: audited by name, the HR manager belled", audit("role_perms_change") ==
          "cfo: added hrm_payroll_view, removed none" and "HR permissions of cfo" in bell("rg.hrm", "hrm:role:0:%")["message"],
          audit("role_perms_change"))
    err = AD.set_role_map(U("rg.root"), "hr_manager", ["cfo"])
    check("a super admin maps an existing role", err is None and wf.role_map(get_db()) == {"hr_manager": ["cfo"]}, err)
    check("audited old -> new", audit("hrm_adm_role_map") == "hr_manager: none -> cfo", audit("hrm_adm_role_map"))
    check("the stand-in sees the step and acts", len(seen("rg.std")) == 1 and act(k, "rg.std")["ok"])
    j = start("rg.hrm")
    act(j, "rg.mgr")
    check("the stand-in is belled, before any backup role", bell("rg.std", f"hrm:task:{task(j)['id']}:%")
          and task(j)["assignee_role"] == "hr_manager")
    AD.set_role_map(U("rg.root"), "hr_manager", [])
    check("the stand-in opens the inbox", get("rg.std", "/hr/approvals")[0] == 200)
    post("rg.root", "/admin/roles/cfo/delete")
    check("removing the map takes it away", not wf.role_map(get_db()) and act(j, "rg.std")["error"] == "not_assignee")
    s, body = get("rg.hrm", "/hr/admin/users-roles")
    check("the HR manager sees the map, not its form", s == 200 and "hrm.adm.ur.map" in body and "/hr/admin/role-map" not in body)
    s, body = get("rg.root", "/hr/admin/users-roles")
    check("a super admin gets the form", s == 200 and "/hr/admin/role-map" in body)

    # ---- empty desks on the matrix, readable names (j4-4, j5-16) ------------------------------------------------------
    s, body = get("rg.hrm", "/hr/admin/approval-matrix")
    check("the matrix marks a role nobody holds", s == 200 and "hrm.adm.mx.empty" in body)
    check("who() never shows a raw code", AD.who("manager_of:subject")[0]["en"] == "Direct manager" and all(
        ":" not in w["en"] and "_" not in w["en"] for a in ("requester", "subject_employee", "manager_of:requester") for w in AD.who(a)))

    # ---- roles and permissions (j4-10, j4-14) ---------------------------------------------------------------------------
    check("the IT director cannot change his own role", ACC.assign_role(U("rg.it"), uid["rg.it"], "hr_manager") ==
          (False, "own_account") and U("rg.it")["role"] == "it_director")
    n0 = one("SELECT COUNT(*) AS n FROM notifications WHERE title='HR or payroll role changed' AND target_user='rg.hrm'")["n"]
    check("he still gives roles to others", ACC.assign_role(U("rg.it"), uid["rg.new"], "hr_personnel")[0]
          and U("rg.new")["role"] == "hr_personnel")
    check("audited old -> new", "rg.new: role normal_user -> hr_personnel" in audit("role_change"), audit("role_change"))
    b = one("SELECT message FROM notifications WHERE title='HR or payroll role changed' AND target_user='rg.hrm' ORDER BY id DESC")
    check("the HR manager is belled", b and b["message"] == "rg.it changed the role of rg.new: normal_user -> hr_personnel", b)
    ACC.assign_role(U("rg.it"), uid["rg.new"], "normal_user")
    ACC.assign_role(U("rg.it"), uid["rg.new"], "storekeeper")
    n1 = one("SELECT COUNT(*) AS n FROM notifications WHERE title='HR or payroll role changed' AND target_user='rg.hrm'")["n"]
    check("also when it is taken away, and not for a role outside HR", n1 == n0 + 2, (n0, n1))
    post("rg.root", f"/admin/users/{uid['rg.new']}/edit", full_name="Demo", email="d@example.invalid", role="storekeeper",
         **{"perms[]": ["hrm_payroll_view"]})
    check("extra permissions: audited by name and belled", "perms added hrm_payroll_view" in audit("role_change")
          and bell("rg.hrm", f"hrm:role:{uid['rg.new']}:%")["message"] == "rg.root changed the HR permissions of rg.new",
          audit("role_change"))

    # ---- requests to IT / HR (j4-15, j1-16) ---------------------------------------------------------------------------------
    post("rg.hrm", "/hr/admin/role-request", username="rg.new", role="hr_training", reason="runs the demo courses")
    b = bell("rg.it", f"hrm:rolereq:{uid['rg.new']}:%")
    check("HR asks IT for a role; nothing is assigned", b and "asks for the role hr_training for rg.new" in b["message"]
          and U("rg.new")["role"] == "storekeeper", b)
    check("only HR roles can be asked for", AD.request_role(U("rg.hrm"), {"username": "rg.new", "role": "super_admin",
                                                                          "reason": "x"}) == "hrm.adm.err.bad_value")
    r = post("rg.emp", "/hr/admin/role-request", username="rg.emp", role="hr_manager", reason="x")
    check("an employee cannot ask", r.status_code in (302, 403) and not bell("rg.it", f"hrm:rolereq:{uid['rg.emp']}:%"))
    check("no link request without the open IT step", AD.ask_link(U("rg.onb"), 0, "rg.new") == "hrm.msg.not_assignee")
    PROCESSES["p21_employee_file"], keep = dict(PROCESSES["p21_employee_file"], start="it_account"), PROCESSES["p21_employee_file"]
    f = wf.start("p21_employee_file", "employee", emp["RG-NEW"], U("rg.pers"), {"employee_id": emp["RG-NEW"]})["id"]
    PROCESSES["p21_employee_file"] = keep
    check("IT names the account of the new employee", AD.ask_link(U("rg.onb"), task(f)["id"], "rg.new") is None)
    check("HR is belled and the link itself is not made", bell("rg.hrm", f"hrm:linkreq:{emp['RG-NEW']}:%")
          and one("SELECT user_id FROM prob_employees WHERE id=?", (emp["RG-NEW"],))["user_id"] is None)

    # ---- one guard on both inbox routes (HRC-09, HTP-25) ------------------------------------------------------------------------
    for pk, st, ctx, where in (("p23_payroll", "pay_run", {}, "/hr/payroll/runs/"), ("p12_sourcing", "vacancy", {}, "/hr/recruit/vacancies/"),
                               ("p7a_appraisal", "employee", {"review_id": 7}, "/hr/perf/appraisals/7"),
                               ("pf_exp_claim", "employee", {"claim_id": 7}, "/hr/expenses/7")):
        conn = get_db()
        iid = conn.execute("INSERT INTO hrm_wf_instances (process_key, version, subject_type, subject_id, requester_user_id, "
                           "status, current_step, context_json, definition_json, created_at) VALUES (?,1,?,1,?,'open','x',?,?,?)",
                           (pk, st, uid["rg.emp"], json.dumps(ctx), json.dumps(PROCESSES[pk]), utcnow())).lastrowid
        tid = conn.execute("INSERT INTO hrm_wf_tasks (instance_id, step_key, assignee_role, status, kind, created_at) "
                           "VALUES (?,?,'hr_manager','open','decision',?)", (iid, PROCESSES[pk]["start"], utcnow())).lastrowid
        conn.commit()
        conn.close()
        for url in (f"/hr/act/{tid}", f"/hr/approvals/{tid}"):
            r = post("rg.hrm", url, decision="approve")
            check(f"{pk}: {url.rsplit('/', 1)[0]} sends to the record, nothing decided", r.status_code == 302
                  and where in r.headers["Location"] and task(iid)["id"] == tid, r.headers.get("Location"))
        run("UPDATE hrm_wf_instances SET status='cancelled' WHERE id=?", (iid,))
        run("UPDATE hrm_wf_tasks SET status='cancelled' WHERE id=?", (tid,))

    # ---- requisitions already running when the budget check became the HR manager's own task (p11 v2) ---------------------
    old = json.dumps(PROCESSES["p11_requisition"]).replace('"key": "budget", "assignee": "role:hr_manager", "kind": "task"',
                                                           '"key": "budget", "assignee": "role:hr_manager", "kind": "decision"')
    conn = get_db()
    iid = conn.execute("INSERT INTO hrm_wf_instances (process_key, version, subject_type, subject_id, requester_user_id, status, "
                       "current_step, context_json, definition_json, created_at) VALUES ('p11_requisition',1,'requisition',1,?,"
                       "'open','budget','{}',?,?)", (uid["rg.emp"], old, utcnow())).lastrowid
    conn.execute("INSERT INTO hrm_wf_tasks (instance_id, step_key, assignee_role, status, kind, created_at) "
                 "VALUES (?,'budget','hr_manager','open','decision',?)", (iid, utcnow()))
    conn.commit()
    conn.close()
    from app.hrm import schema
    kinds = []
    for _ in range(2):
        conn = get_db()
        schema.create_and_seed(conn)
        conn.commit()
        conn.close()
        d = json.loads(one("SELECT definition_json FROM hrm_wf_instances WHERE id=?", (iid,))["definition_json"])
        kinds.append((task(iid)["kind"], [s["kind"] for s in d["steps"] if s["key"] == "budget"]))
    check("an open requisition gets the budget task, twice the same", '"budget"' in old and "decision" in old
          and kinds == [("task", ["task"])] * 2, kinds)
    run("UPDATE hrm_wf_instances SET status='cancelled' WHERE id=?", (iid,))

    # ---- finance: its settlement step, not the exit itself (HRC-10) --------------------------------------------------------------
    from app.security import user_has_permission as has
    check("finance_payroll views exits but cannot open or cancel one", has(U("rg.fin"), "hrm_exit_view")
          and not has(U("rg.fin"), "hrm_exit_manage"))
    r = post("rg.fin", "/hr/exits/new", employee_id=str(emp["RG-EMP"]), kind="resignation", reason="x")
    check("... nor through the route", r.status_code in (302, 403) and not one("SELECT id FROM hrm_exits WHERE employee_id=?",
                                                                              (emp["RG-EMP"],)), r.status_code)
    for n, u in (("rg.hrm", "/hr/tasks"), ("rg.root", "/hr/tasks"), ("rg.hrm", "/hr/approvals"), ("rg.onb", "/hr/tasks"),
                 ("rg.hrm", "/hr/time/leave-admin")):
        check(f"{n} renders {u}", get(n, u)[0] == 200, get(n, u)[0])

    # ---- the approval matrix reads the role holders once ----------------------------------------------------------------------------
    n, real = [], AD.get_db

    class Counted:
        def __init__(self):
            self.c = real()

        def execute(self, *a):
            n.append(a[0])
            return self.c.execute(*a)

        def close(self):
            self.c.close()
    AD.get_db = Counted
    try:
        AD.mark_empty([dict(p, key=k, steps=[dict(s) for s in p["steps"]]) for k, p in PROCESSES.items()])
    finally:
        AD.get_db = real
    check("the approval matrix takes a handful of queries, however many steps", len(n) <= 4, len(n))

    # ---- an account limited to a department (users.scope_department) ---------------------------------------------------------------
    for un, role in (("rg.lhrm", "hr_manager"), ("rg.lpers", "hr_personnel"), ("rg.lit", "it_onboarding"), ("rg.lod", "hr_od"),
                     ("rg.lpay", "payroll_maker")):
        run("INSERT INTO users (username, password_hash, full_name, role, scope_department, is_active, created_at) "
            "VALUES (?, 'x', ?, ?, 'Demo Other', 1, '2026-01-01 00:00:00')", (un, "Demo " + un, role))
        uid[un] = one("SELECT id FROM users WHERE username=?", (un,))["id"]
    dept = lambda n, d: run("UPDATE users SET scope_department=? WHERE id=?", (d, uid[n]))             # noqa: E731
    sees = lambda n, i: any(t["instance_id"] == i for t in wf.pending_for(U(n)))                       # noqa: E731
    i = start("rg.emp")
    act(i, "rg.mgr")
    r = act(i, "rg.lhrm")
    check("limited: a step about somebody outside the department is not in the inbox and not taken",
          task(i)["assignee_role"] == "hr_manager" and sees("rg.hrm", i) and not sees("rg.lhrm", i)
          and r["error"] == "not_assignee" and task(i)["step_key"] == "hr", r)
    r = post("rg.lhrm", f"/hr/act/{task(i)['id']}", decision="approve")
    check("limited: nor through the route", task(i)["step_key"] == "hr" and r.status_code in (302, 403, 404), r.status_code)
    check("limited: only the whole-company HR manager was belled", bell("rg.hrm", f"hrm:task:{task(i)['id']}:%")
          and not bell("rg.lhrm", f"hrm:task:{task(i)['id']}:%"))
    check("limited: HR cannot move the step to them either", AD.move_task(U("rg.adm"), task(i)["id"], "rg.lhrm", "demo reason")
          == "hrm.adm.err.move_barred")
    did, err = AD.add_delegation(U("rg.lhrm"), {"to_user": "rg.fm", "start_date": D.isoformat(),
                                                "end_date": (D + timedelta(days=2)).isoformat(), "reason": "demo"})
    check("limited: their delegate gets no more than they have", did and not sees("rg.fm", i)
          and not act(i, "rg.fm")["ok"], err)
    if did:
        AD.end_delegation(U("rg.lhrm"), did)
    dept("rg.lhrm", " demo rights ")
    check("limited: inside the department they decide as before", sees("rg.lhrm", i) and act(i, "rg.lhrm")["ok"])
    dept("rg.lhrm", "Demo Other")
    dept("rg.mgr", "Demo Other")
    i = start("rg.emp")
    check("limited: the line manager's own step stays theirs", sees("rg.mgr", i) and act(i, "rg.mgr")["ok"])
    dept("rg.mgr", None)
    # only limited accounts hold the desk: the backup desk takes it, for a new step and for one that waits already
    on("rg.hrm", 0)
    i = start("rg.emp")
    act(i, "rg.mgr")
    check("limited: a desk held only by them passes the step to its backup", task(i)["assignee_role"] == "factory_manager", task(i))
    run("UPDATE hrm_wf_tasks SET assignee_role='hr_manager' WHERE id=?", (task(i)["id"],))
    run("DELETE FROM hrm_settings WHERE key='hrm_wf.sweep_day'")
    wf.daily_sweep()
    check("limited: the daily sweep moves one that waits there already", task(i)["assignee_role"] == "factory_manager", task(i))
    on("rg.hrm")
    from app.hrm.core.services import dept_scope_sql
    conn = get_db()
    far = wf.outside_dept(conn, emp.values())
    for n in ("rg.lhrm", "rg.hrm"):
        sql, args = dept_scope_sql(U(n), "e")
        inside = {r["id"] for r in conn.execute(f"SELECT e.id FROM prob_employees e WHERE {sql}", args).fetchall()}
        check(f"limited: the engine and the lists follow one rule ({n})", all((uid[n] in far[e]) == (e not in inside)
                                                                            for e in emp.values()))
    b = [wf._backup(conn, "hr_personnel", {uid["rg.pers"], uid["rg.hrm"], uid["rg.lhrm"], uid["rg.lpers"]}, {},
                    "p21_employee_file", kind)[0] for kind in ("task", "decision")]
    conn.close()
    check("employee-file work with nobody in personnel goes to HR administration, a decision does not",
          b == ["hr_admin", "factory_manager"], b)

    # the lists beside the inbox: IT hand-offs, preboarding, inductions, checklist lines, probation notices, search
    from app.hrm.onboard import services as OB
    from app.hrm.recruit import extras_j as XJ
    from app.probation import services as PB
    e1 = emp["RG-EMP"]
    run("INSERT INTO hrm_onb_plans (ref, employee_id, start_date, status, created_at) VALUES ('ONB-RG',?,?,'active','2026-01-01')",
        (e1, (D - timedelta(days=5)).isoformat()))
    pid = one("SELECT id FROM hrm_onb_plans WHERE ref='ONB-RG'")["id"]
    run("INSERT INTO hrm_onb_preboarding (employee_id, plan_id, status, created_at) VALUES (?,?,'open','2026-01-01')", (e1, pid))
    run("INSERT INTO hrm_onb_tasks (plan_id, phase, step_key, title_en, owner, status) VALUES (?,'before_day1','zz','Demo','it_onboarding',"
        "'open')", (pid,))
    run("INSERT INTO hrm_it_handoffs (plan_id, employee_id, items, status, created_at) VALUES (?,?,'Demo laptop','open','2026-01-01')",
        (pid, e1))
    hid, bid = one("SELECT MAX(id) AS n FROM hrm_it_handoffs")["n"], one("SELECT MAX(id) AS n FROM hrm_onb_preboarding")["n"]
    conn = get_db()
    seen = {n: (len(XJ.it_handoffs(conn, user=U(n))), len(OB.preboarding(conn, user=U(n))), len(OB.induction_due(conn, U(n))),
                len([r for r in OB.my_tasks(conn, U(n)) if r["plan_id"] == pid])) for n in ("rg.lit", "rg.onb")}
    conn.close()
    check("limited: IT hand-offs, preboarding, induction due and checklist lines stay in the department",
          seen["rg.lit"] == (0, 0, 0, 0) and min(seen["rg.onb"]) >= 1, seen)
    code, html = get("rg.onb", "/hr/onboarding/it-handoffs")
    check("the IT hand-off page names what to prepare", code == 200 and "Demo laptop" in html and "built-in method" not in html, code)
    code, html = get("rg.hrm", f"/hr/onboarding/plans/{pid}")
    check("... and so does the plan page", code == 200 and "Demo laptop" in html and "built-in method" not in html, code)
    post("rg.lod", f"/hr/onboarding/it-handoffs/{hid}/done", note="x")
    check("limited: 'done' on another department's hand-off is refused", one("SELECT status FROM hrm_it_handoffs WHERE id=?",
                                                                             (hid,))["status"] == "open")
    check("limited: preboarding and induction records too", OB.preboarding_status(bid, "ready", U("rg.lpers"))[1] == "not_found"
          and OB.record_induction({"employee_id": e1, "delivered_on": D.isoformat(), "trainer": "Demo", "acknowledgement": "signed"},
                                  U("rg.lpers")) == (False, "not_found"))
    post("rg.onb", f"/hr/onboarding/it-handoffs/{hid}/done", note="x")
    check("IT without a limit marks it done", one("SELECT status FROM hrm_it_handoffs WHERE id=?", (hid,))["status"] == "done")
    conn = get_db()
    PB.notify_roles(conn, "prob_hr_review", "info", "Demo notice", "demo", None, None, e1)
    conn.commit()
    conn.close()
    told = {r for r in ("rg.hrm", "rg.lhrm") if one("SELECT 1 AS x FROM prob_notifications WHERE title='Demo notice' AND target_user=?",
                                                   (r,))}
    check("limited: a probation notice rings only the accounts that may open the case", told == {"rg.hrm"}, told)
    check("limited: the notices page too", not [r for r in PB.notification_history(U("rg.lhrm")) if r["employee_id"] == e1]
          and [r for r in PB.notification_history(U("rg.hrm")) if r["employee_id"] == e1])
    run("INSERT INTO hrm_advances (ref, employee_id, kind, principal, status, created_at) VALUES ('ADV-RG',?,'advance','10','active','2026-01-01')",
        (e1,))
    for n, want in (("rg.lhrm", False), ("rg.lpay", False), ("rg.hrm", True)):
        html = get(n, "/search?q=RG-EMP")[1]
        check(f"limited: global search by {n}", [x in html for x in ("ADV-RG", "ONB-RG")] == [want, want],
              [x in html for x in ("ADV-RG", "ONB-RG")])
    get("rg.lod", "/hr/payroll/statutory")
    with c.session_transaction() as ss:
        check("limited: no payroll message for an account without payroll rights", not any(
            "scope_run" in str(f) for f in ss.get("_flashes", ())), ss.get("_flashes"))


def main():
    app = _app()
    with app.app_context():
        scenario(app)
    print("\n%d failure(s)" % len(FAIL) if FAIL else "\nALL GREEN")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if main() else 1)

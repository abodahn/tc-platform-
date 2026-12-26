"""HR lane I — HR administration self-test.

    python -m app.hrm.admin.tests_admin

Throw-away SQLite DB, synthetic users only. Covers: dated setting changes (validation,
reason, no past dates, same value, effective today = applied now, future = pending until
apply_due, cancel), the BLOCKED re-flag when a confirmed rule changes, per-key extra
permissions, the routes' permission and redirect guards, the approval matrix built from
processes.py, delegations (every rule, the bell, and that they really move tasks in
pending_for / act, then stop when ended), /hr/tasks, users-roles and the my-work line.
"""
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_adm_"), "a.db")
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
        from app.db import get_db
        from app.hrm import workflow as wf
        from app.hrm.admin import services as AD
        from app.hrm.travel import services as T

        c = get_db()
        emp = {}
        for code in ("AD-MGR", "AD-EMP", "AD-DEP"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, "
                      "employment_status) VALUES (?,?,'Demo Admin',1,0,'active')", (code, "Demo " + code))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["AD-MGR"], emp["AD-EMP"]))
        uid = {}
        for un, role, code in (("ad.hrm", "hr_manager", None), ("ad.hradm", "hr_admin", None),
                               ("ad.pers", "hr_personnel", None), ("ad.dep", "factory_manager", "AD-DEP"),
                               ("ad.part", "normal_user", None),
                               ("ad.dep2", "normal_user", None), ("ad.mgr", "normal_user", "AD-MGR"),
                               ("ad.emp", "normal_user", "AD-EMP"), ("ad.off", "normal_user", None),
                               ("ad.root", "admin", None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, "Demo " + un, role))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            if code:
                c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
                c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        c.execute("UPDATE users SET is_active=0 WHERE username='ad.off'")
        c.execute("UPDATE users SET extra_perms='[\"hrm_time_approve\"]' WHERE username='ad.part'")
        c.commit()
        c.close()

        def U(n):
            conn = get_db()
            try:
                return dict(conn.execute("SELECT * FROM users WHERE id=?", (uid[n],)).fetchone())
            finally:
                conn.close()

        def q(sql, a=()):
            conn = get_db()
            try:
                r = conn.execute(sql, a).fetchone()
                return dict(r) if r else None
            finally:
                conn.close()

        def setting(k):
            r = q("SELECT value FROM hrm_settings WHERE key=?", (k,))
            return r["value"] if r else None

        def put(k, v):
            conn = get_db()
            try:
                AD._write(conn, k, v, "test", "2026-01-01 00:00:00")
                conn.commit()
            finally:
                conn.close()

        cli = app.test_client()

        def login(n):
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"

        def page(n, url):
            login(n)
            r = cli.get(url)
            return r.status_code, r.get_data(as_text=True)

        today = AD.today()
        D = lambda n: (today + timedelta(days=n)).isoformat()          # noqa: E731
        H = U("ad.hrm")

        # ---- dated setting changes ----
        check("defaults seeded", setting("an.min_cell") == "3" and setting("trv.passport_warn_days") == "60")
        check("reason required", AD.propose(H, "an.min_cell", "5", D(0), " ")[1] == "hrm.adm.err.reason")
        check("not a number refused", AD.propose(H, "an.min_cell", "five", D(0), "r")[1] == "hrm.adm.err.bad_number")
        check("fraction for an int refused", AD.propose(H, "an.min_cell", "2.5", D(0), "r")[1] == "hrm.adm.err.bad_number")
        check("out of range refused", AD.propose(H, "an.min_cell", "500", D(0), "r")[1] == "hrm.adm.err.range")
        check("past date refused", AD.propose(H, "an.min_cell", "5", D(-1), "r")[1] == "hrm.adm.err.past")
        check("same value today refused", AD.propose(H, "an.min_cell", "3", D(0), "r")[1] == "hrm.adm.err.same")
        cid, err = AD.propose(H, "an.min_cell", "5", D(0), "Smaller sites")
        check("effective today applies now", not err and setting("an.min_cell") == "5"
              and q("SELECT status FROM hrm_adm_setting_changes WHERE id=?", (cid,))["status"] == "applied", err)
        check("applied change audited", bool(q("SELECT id FROM audit_logs WHERE action='hrm_adm_setting_applied'")))
        cid2, err = AD.propose(H, "an.min_cell", "7", D(5), "From next week")
        check("future change is pending", not err and setting("an.min_cell") == "5"
              and q("SELECT status FROM hrm_adm_setting_changes WHERE id=?", (cid2,))["status"] == "pending")
        check("apply_due before the date does nothing", AD.apply_due(today + timedelta(days=4)) == 0
              and setting("an.min_cell") == "5")
        check("apply_due on the date applies it", AD.apply_due(today + timedelta(days=5)) == 1
              and setting("an.min_cell") == "7")
        check("apply_due twice applies once", AD.apply_due(today + timedelta(days=6)) == 0)
        cid3, _ = AD.propose(H, "trv.passport_warn_days", "90", D(3), "Longer notice")
        check("pending change cancelled", AD.cancel(H, cid3) is None
              and q("SELECT status FROM hrm_adm_setting_changes WHERE id=?", (cid3,))["status"] == "cancelled")
        check("cancelled twice refused", AD.cancel(H, cid3) == "hrm.adm.err.not_pending")
        # a scheduled change overtaken by a direct edit on the owning page is not applied over it
        cs, _ = AD.propose(H, "trv.passport_warn_days", "90", D(2), "Scheduled")
        put("trv.passport_warn_days", "75")
        AD.apply_due(today + timedelta(days=2))
        check("change overtaken by an edit is superseded, the edit kept", setting("trv.passport_warn_days") == "75"
              and q("SELECT status FROM hrm_adm_setting_changes WHERE id=?", (cs,))["status"] == "superseded")
        check("requester rung about the superseded change",
              bool(q("SELECT id FROM notifications WHERE ext_key=? AND target_user='ad.hrm'", (f"hrm:adm:superseded:{cs}",))))
        c1, _ = AD.propose(H, "trv.passport_warn_days", "80", D(3), "First")
        c2, _ = AD.propose(H, "trv.passport_warn_days", "85", D(4), "Second")
        check("a later change records the earlier pending value as its old value",
              q("SELECT old_value FROM hrm_adm_setting_changes WHERE id=?", (c2,))["old_value"] == "80")
        AD.apply_due(today + timedelta(days=4))
        check("chained changes both apply", setting("trv.passport_warn_days") == "85" and
              {q("SELECT status FROM hrm_adm_setting_changes WHERE id=?", (x,))["status"] for x in (c1, c2)} == {"applied"})
        check("an applied change cannot be cancelled", AD.cancel(H, cid) == "hrm.adm.err.not_pending")
        check("bad date for a date setting", AD.propose(H, "p25_notice_effective_from", "31-02-2026", D(0), "r")[1]
              == "hrm.adm.err.bad_date")
        check("choice setting validated", AD.propose(H, "letter_salary_amounts", "maybe", D(0), "r")[1]
              == "hrm.adm.err.bad_value")

        # ---- BLOCKED status: a confirmed rule that changes needs confirming again ----
        put("p25_rules_status", "confirmed")
        put("p25_rules_confirmed_by", "demo.owner")
        put("p25_notice_days", "30")
        rows = {r["key"]: r for _, grp in AD.config_rows(H) for r in grp}
        check("confirmed rule shows not blocked", rows["p25_notice_days"]["blocked"] is False)
        AD.propose(H, "p25_notice_days", "60", D(0), "Owner decision pending")
        rows = {r["key"]: r for _, grp in AD.config_rows(H) for r in grp}
        check("changed rule is re-blocked", setting("p25_rules_status") == "blocked" and rows["p25_notice_days"]["blocked"])
        check("confirmer cleared on change", setting("p25_rules_confirmed_by") == "")
        check("an UNSET value is blocked", AD.is_blocked("rec_min_age_years", "", {"rec_min_age_confirmed": "1"}))
        check("status flags are not editable here", AD.propose(H, "p25_rules_status", "confirmed", D(0), "r")[1]
              == "hrm.adm.err.forbidden")

        # ---- per-key permissions ----
        A = U("ad.hradm")
        check("HR admin (no time approval) cannot change overtime rules",
              AD.propose(A, "time.ot_min_minutes", "30", D(0), "r")[1] == "hrm.adm.err.forbidden")
        check("HR admin can change an analytics setting", AD.propose(A, "an.min_cell", "4", D(0), "r")[1] is None)
        check("HR manager (time approval) can change the HR leave threshold",
              AD.propose(H, "time.leave_hr_days", "5", D(0), "r")[1] is None)
        check("personnel cannot change settings", AD.propose(U("ad.pers"), "an.min_cell", "6", D(0), "r")[1]
              == "hrm.adm.err.forbidden")

        # ---- routes ----
        check("config page for HR manager", page("ad.hrm", "/hr/admin/config")[0] == 200)
        check("phone: a long comma list value wraps instead of widening the page (QA 375px audit)",
              ".hra-act b, .hra-act code { overflow-wrap: anywhere" in page("ad.hrm", "/hr/admin/config")[1])
        check("config page refused for personnel", page("ad.pers", "/hr/admin/config")[0] in (302, 403))
        check("config page refused for an employee", page("ad.emp", "/hr/admin/config")[0] in (302, 403))
        s, body = page("ad.hrm", "/hr/admin/config")
        check("config shows BLOCKED and the calendars link", "hrm.adm.blocked" in body and "/hr/time/leave-admin" in body)
        check("config shows a confirmation flag through its key, not the raw word",
              'data-i18n="hrm.adm.sv.blocked"' in body)
        login("ad.hrm")
        r = cli.post("/hr/admin/settings", data={"_csrf": "tok", "key": "no.such.key", "value": "1", "reason": "r"})
        check("unknown setting key 404", r.status_code == 404)
        r = cli.post("/hr/admin/settings", data={"_csrf": "tok", "key": "trv.passport_warn_days", "value": "45",
                                                 "effective_from": D(0), "reason": "r", "next": "https://evil.example/x"})
        check("settings POST ignores an outside next", r.status_code == 302 and "evil" not in r.headers["Location"]
              and setting("trv.passport_warn_days") == "45")
        r = cli.post("/hr/admin/settings", data={"key": "an.min_cell", "value": "9", "reason": "r"})
        check("settings POST without CSRF refused", r.status_code in (400, 403) and setting("an.min_cell") != "9")

        # ---- approval matrix ----
        procs = {p["key"]: p for p in AD.matrix()}
        check("matrix lists every process incl. travel", "trv_travel" in procs and "p24_job_change" in procs)
        check("travel steps in order", [s["key"] for s in procs["trv_travel"]["steps"]] == ["manager", "hr", "booking"])
        check("threshold knob attached to p24", "p24_fm_threshold_pct" in procs["p24_job_change"]["knobs"])
        s, body = page("ad.hrm", "/hr/admin/approval-matrix")
        check("matrix page renders with the knob", s == 200 and "hrm.adm.k.p24_fm_threshold_pct" in body)
        check("matrix names roles in Arabic / Turkish",
              'data-loc-ar="' in body and 'data-loc-tr="' in body)
        check("... and the requester / the employee's manager through keys",
              'data-i18n="hrm.adm.mx.as.requester"' in body and 'data-i18n="hrm.adm.mx.as.manager_of"' in body)
        check("matrix refused for an employee", page("ad.emp", "/hr/admin/approval-matrix")[0] in (302, 403))

        # ---- delegations ----
        def add(n, **f):
            f.setdefault("start_date", D(0))
            f.setdefault("end_date", D(7))
            f.setdefault("reason", "Annual leave")
            return AD.add_delegation(U(n), f)
        check("self-delegation refused", add("ad.hrm", to_user="ad.hrm")[1] == "hrm.adm.err.self_delegate")
        check("unknown delegate refused", add("ad.hrm", to_user="nobody")[1] == "hrm.adm.err.no_user")
        check("inactive delegate refused", add("ad.hrm", to_user="ad.off")[1] == "hrm.adm.err.no_user")
        check("past start refused", add("ad.hrm", to_user="ad.dep", start_date=D(-1))[1] == "hrm.adm.err.past")
        check("end before start refused", add("ad.hrm", to_user="ad.dep", end_date=D(-2))[1] == "hrm.adm.err.range_dates")
        check("too long refused", add("ad.hrm", to_user="ad.dep", end_date=D(120))[1] == "hrm.adm.err.too_long")
        check("reason required", add("ad.hrm", to_user="ad.dep", reason=" ")[1] == "hrm.adm.err.reason")
        check("an employee cannot delegate someone else's approvals",
              add("ad.emp", from_user="ad.hrm", to_user="ad.dep")[1] == "hrm.adm.err.forbidden")
        check("the HR manager's approvals never go to someone without approve rights",
              add("ad.hrm", to_user="ad.mgr")[1] == "hrm.adm.err.cannot_carry", add("ad.hrm", to_user="ad.mgr"))
        did, err = add("ad.hrm", to_user="ad.dep")
        check("delegation saved", did and not err, err)
        check("delegate rung", bool(q("SELECT id FROM notifications WHERE ext_key=?", (f"hrm:deleg:{did}",))))
        check("duplicate refused", add("ad.hrm", to_user="ad.dep", start_date=D(2))[1] == "hrm.adm.err.overlap")
        check("two-way swap refused", add("ad.dep", to_user="ad.hrm")[1] == "hrm.adm.err.overlap")
        check("an admin cannot lend someone's authority to themselves",
              add("ad.hradm", from_user="ad.hrm", to_user="ad.hradm")[1] == "hrm.adm.err.admin_to_self")
        check("approvals go only to an HR user",
              add("ad.hradm", from_user="ad.pers", to_user="ad.dep2")[1] == "hrm.adm.err.not_hr_user")
        did2, err = add("ad.hradm", from_user="ad.pers", to_user="ad.hrm")
        check("HR admin delegates on someone's behalf", did2 and not err, err)
        check("the delegator is rung too", bool(q("SELECT id FROM notifications WHERE ext_key=? AND target_user='ad.pers'",
                                                  (f"hrm:deleg:from:{did2}",))))

        check("... the page says nothing is left behind for the stand-in desk", "hrm.adm.tk.left" not in page("ad.hrm", "/hr/tasks")[1])
        # somebody with one of the HR manager's rights gets the steps of that right only, and the page says so
        login("ad.hrm")
        r = cli.post("/hr/tasks/delegations", follow_redirects=True, data={
            "_csrf": "tok", "to_user": "ad.part", "start_date": D(0), "end_date": D(1), "reason": "Partly"})
        body, conn = r.get_data(as_text=True), get_db()
        carried, left = wf.lent_steps(conn, H, U("ad.part"))
        conn.close()
        check("a partial stand-in carries the steps of their own right only", carried == [("p22_request", "hr_review")]
              and ("p24_job_change", "hr_manager") in left and ("trv_travel", "hr") in left, carried)
        check("... and the page lists what is not handed over", "hrm.adm.msg.delegated_part" in body
              and 'data-i18n="hrm.adm.tk.left"' in body and 'data-i18n="hrm.chg.step.hr_manager"' in body)

        # the delegation really moves the HR manager's step to the delegate
        mgr = U("ad.mgr")
        AD_rid, err = T.create(U("ad.emp"), {"purpose": "Demo audit", "destination": "Demo Town", "trip_type": "domestic",
                                             "transport": "bus", "depart_date": D(9), "return_date": D(10)})
        inst = q("SELECT wf_instance_id FROM hrm_trv_requests WHERE id=?", (AD_rid,))["wf_instance_id"]
        mt = [x for x in wf.pending_for(mgr) if x["instance_id"] == inst]
        wf.act(mt[0]["id"], mgr, "approve")
        dt = [x for x in wf.pending_for(U("ad.dep")) if x["instance_id"] == inst]
        check("delegate sees the HR manager's step", len(dt) == 1 and dt[0]["step_key"] == "hr", dt)
        check("... and the partial stand-in does not", not [x for x in wf.pending_for(U("ad.part")) if x["instance_id"] == inst]
              and wf.act(dt[0]["id"], U("ad.part"), "approve")["error"] == "not_assignee")
        tasks, _ = AD.my_tasks(U("ad.dep"))
        mine = [x for x in tasks if x["instance_id"] == inst]
        check("my tasks marks it delegated with the trip link", mine and mine[0]["delegated"]
              and mine[0]["open_url"] == f"/hr/travel/{AD_rid}" and not mine[0]["record_only"], mine)
        c0 = get_db()
        c0.execute("INSERT INTO hrm_exits (reference, employee_id, kind, status) SELECT 'EX-ADM', MIN(id), 'resignation', 'completed' "
                   "FROM prob_employees")
        xid = c0.execute("SELECT id FROM hrm_exits WHERE reference='EX-ADM'").fetchone()["id"]
        c0.execute("INSERT INTO hrm_wf_instances (process_key, version, definition_json, subject_type, subject_id, status, created_at) "
                   "VALUES ('p25_exit', 1, '{}', 'exit', ?, 'completed', '2026-01-01')", (xid,))
        for un in ("ad.dep", "ad.hrm"):
            c0.execute("INSERT INTO hrm_wf_tasks (instance_id, step_key, status, decision, acted_by, acted_at, created_at) SELECT MAX(id), "
                       "'final_settlement', 'done', 'approve', ?, ?, '2026-01-01' FROM hrm_wf_instances", (U(un)["id"], D(0) + " 08:00:00"))
        c0.commit()
        c0.close()
        got = {un: [t["open_url"] for t in AD.my_tasks(U(un))[1] if t["process_key"] == "p25_exit"] for un in ("ad.dep", "ad.hrm")}
        check("a finished exit step links to the exit only for who may open it", got == {"ad.dep": [None], "ad.hrm": [f"/hr/exits/{xid}"]}, got)
        s, body = page("ad.dep", "/hr/tasks")
        check("/hr/tasks renders the delegated step", s == 200 and f"/hr/travel/{AD_rid}" in body
              and "hrm.adm.tk.delegated" in body)
        s, body = page("ad.emp", "/hr/tasks")
        check("/hr/tasks gives no user list to someone with nothing to delegate", s == 200 and 'value="ad.root"' not in body)
        check("an HR admin's pick list holds HR users only", 'value="ad.pers"' in page("ad.hrm", "/hr/tasks")[1]
              and 'value="ad.dep2"' not in page("ad.hrm", "/hr/tasks")[1])
        s, body = page("ad.dep", "/my-work")
        check("my-work shows acting-for", s == 200 and "hrm.adm.mw.acting" in body)
        check("someone else cannot end it", AD.end_delegation(U("ad.emp"), did) == "hrm.adm.err.forbidden")
        login("ad.hrm")
        r = cli.post(f"/hr/tasks/delegations/{did}/end", data={"_csrf": "tok"})
        check("delegator ends it", r.status_code == 302 and q("SELECT active FROM hrm_delegations WHERE id=?",
                                                               (did,))["active"] == 0)
        check("delegate no longer sees the step", not [x for x in wf.pending_for(U("ad.dep")) if x["instance_id"] == inst])
        check("ending twice refused", AD.end_delegation(H, did) == "hrm.adm.err.not_pending")
        res = wf.act(dt[0]["id"], U("ad.dep"), "approve")
        check("an ended delegate cannot act", res["ok"] is False, res)
        check("HR manager acts again", wf.act(dt[0]["id"], H, "approve")["ok"])
        login("ad.emp")
        r = cli.post("/hr/tasks/delegations", data={"_csrf": "tok", "to_user": "ad.mgr", "start_date": D(1),
                                                    "end_date": D(3), "reason": "Away"})
        check("employee delegates own approvals via the page", r.status_code == 302 and
              bool(q("SELECT id FROM hrm_delegations WHERE from_user_id=? AND to_user_id=?",
                     (uid["ad.emp"], uid["ad.mgr"]))))

        # ---- users and roles ----
        s, body = page("ad.hrm", "/hr/admin/users-roles")
        check("users-roles lists the travel coordinator", s == 200 and "hr_travel_coordinator" in body)
        import json as _j
        _i = {l: _j.load(open(ROOT / f"app/static/i18n/{l}.json", encoding="utf-8")) for l in ("en", "ar", "tr")}
        from app.hrm import constants as _HC
        check("users-roles: every permission label has en / ar / tr keys and the page uses them",
              all(_i[l].get(f"hrm.perm.{p}") for l in ("en", "ar", "tr") for v in _HC.HRM_ROLE_PERMS.values() for p in v)
              and 'data-i18n="hrm.perm.hrm_core_view"' in body)
        check("users-roles: role names carry Arabic and Turkish", 'data-loc-ar="' in body and 'data-loc-tr="' in body)
        check("no admin link without access_admin", "/admin/#roles" not in body)
        check("users-roles refused for personnel", page("ad.pers", "/hr/admin/users-roles")[0] in (302, 403))
        for n, u in (("ad.hrm", "/hr/tasks"), ("ad.emp", "/hr/tasks"), ("ad.hradm", "/hr/admin/approval-matrix")):
            check(f"{n} renders {u}", page(n, u)[0] == 200)

    print("\n%d failure(s)" % len(FAIL) if FAIL else "\nALL GREEN")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

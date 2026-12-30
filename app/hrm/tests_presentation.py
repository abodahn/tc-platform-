"""HR presentation — the short sidebar, desk strip, /hr home, the nine-process map and walk-through.

    python -m app.hrm.tests_presentation

Throw-away SQLite DB, synthetic demo data only.
  1. sidebar HR links per role <= 10 (an employee gets exactly Home, Inbox, My HR)
  2. every HR page key (active=...) belongs to a desk; every desk key is a nav key; no desk head is self-service
  3. /hr/d/<desk>: admin -> a page that renders, employee -> 403, unknown -> 404
  4. process map counts on a seeded case (open / late / done in 30 days), scoped users see no numbers
  4b. /hr home: story figures = the seeded counts, ring stage = sum of per-case totals, names only for HR admin,
      a scoped user's story stays in the department, an employee sees only their own corner; /hr/flow lists all nine
  5. /hr/flow/<code>: who may open it, case rows (names only for HR admin), every step labelled en + ar
  6. /hr and /hr/flow render in en / ar / tr and every data-i18n key on them exists in all three
  7. reachability: every parameterless HR GET page is linked from the visible pages, crawling from /hr as admin
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[2]


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrp_"), "h.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


# pages outside the sidebar on purpose (reached from their module's own pages)
_OFF_NAV_ACTIVE = {"ppl_incentive"}
_OFF_NAV_PATHS = {"/people/incentive", "/hr/team/confirm", "/hr/perf/factory-approval"}          # the last two: linked while something waits there
_FILE = re.compile(r"\.(csv|pdf|xlsx|vcf|json|png|jpg)$")


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    from app.db import get_db, utcnow
    from app.hrm import desks, flowmap
    from app.hrm.constants import HRM_ROLE_PERMS, HUB_PERMS
    from app.navigation import NAV, HR_SIDEBAR

    with app.app_context():
        c = get_db()
        emp = {}
        for code in ("PR-1", "PR-2", "PR-3"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted) "
                      "VALUES (?,?,?,1,0)", (code, "Demo " + code, "Demo Sewing"))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["PR-2"], emp["PR-1"]))
        users = [("pr.admin", "super_admin", None, None), ("pr.emp", "normal_user", "PR-1", None),
                 ("pr.mgr", "normal_user", "PR-2", None), ("pr.scoped", "hr_manager", None, "Demo Sewing")]
        users += [("pr." + r, r, None, None) for r in HRM_ROLE_PERMS]
        uid = {}
        for un, role, code, dept in users:
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, created_at, "
                      "scope_department, hrm_link_verified) VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01', ?, ?)",
                      (un, un, role, code, dept, 1 if code else 0))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            if code:
                c.execute("UPDATE prob_employees SET user_id=? WHERE employee_code=?", (uid[un], code))
        c.commit()

        def U(un):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (un,)).fetchone())

        # ---- 1. sidebar counts per role -----------------------------------------------------------
        new_keys = {"hrm_inbox", "hrm_settings_org"} | set(desks.SIDEBAR_DESKS)
        report = []
        with app.test_request_context("/hr/"):
            for un, *_ in users:
                vis = main_routes.visible_nav_for(U(un))
                hr = next((s["items"] for s in vis if s["section"] == "nav.hr"), [])
                after = [it[0] for it in hr if it[0] in HR_SIDEBAR]
                before = len([it for it in hr if it[0] not in new_keys])
                report.append((un, before, len(after)))
                check(f"sidebar: {un} sees <= 10 HR links", len(after) <= 10, after)
                for it in hr:          # a desk link always lands somewhere (never a 403 for someone who sees it)
                    if it[3] == "hrm.desk":
                        check(f"sidebar: {un} desk {it[0]} has a page", desks.desk_landing(vis, it[0]) is not None)
            vis = main_routes.visible_nav_for(U("pr.emp"))
            hr = [it[0] for s in vis if s["section"] == "nav.hr" for it in s["items"] if it[0] in HR_SIDEBAR]
            check("sidebar: an employee gets exactly Home, Inbox, My HR", hr == ["hrm_hub", "hrm_inbox", "hrm_me"], hr)
            from app.proc_scope import is_procurement_only
            vis = main_routes.visible_nav_for(U("pr.mgr"))
            check("sidebar: a procurement-only line manager still has the HR Inbox",
                  is_procurement_only(U("pr.mgr")) and any(it[0] == "hrm_inbox" for s in vis for it in s["items"]))
            vis = main_routes.visible_nav_for(U("pr.admin"))
            hr = [it[0] for s in vis if s["section"] == "nav.hr" for it in s["items"] if it[0] in HR_SIDEBAR]
            check("sidebar: admin gets Home, Inbox, My HR + 7 desks", len(hr) == 10, hr)
        print("SIDEBAR before/after:", "; ".join(f"{u}={b}->{a}" for u, b, a in report))

        # ---- 2. desk data ------------------------------------------------------------------------
        nav_keys = {it[0] for s in NAV for it in s["items"]}
        check("desks: every DESK_OF key is a nav key", all(k in nav_keys for k in desks.DESK_OF))
        hr_keys = {it[0] for s in NAV if s["section"] == "nav.hr" for it in s["items"]}
        orphan = sorted(hr_keys - set(desks.DESK_OF) - set(desks.SIDEBAR_DESKS) - {"hrm_hub"})
        check("desks: every HR nav entry belongs to a desk", not orphan, orphan)
        actives = set()
        for f in list((ROOT / "app" / "routes").glob("hrm*.py")) + [ROOT / "app/routes/probation.py",
                                                                    ROOT / "app/routes/people.py"]:
            actives |= set(re.findall(r"""active=["']([a-z_0-9]+)["']""", f.read_text(encoding="utf-8")))
        bad = sorted(a for a in actives if a not in desks.DESK_OF and a != "hrm_hub" and a not in _OFF_NAV_ACTIVE)
        check("desks: every HR page's active key is on a desk (or the hub)", not bad, bad)
        heads = (desks.DESK_PEOPLE, desks.DESK_TIME, desks.DESK_PAY, desks.DESK_HIRING, desks.DESK_GROWTH,
                 desks.DESK_REL, desks.DESK_SETUP)
        check("desks: no desk head is self-service or the hub perms",
              all("hrm_self" not in h and "prob_view" not in h and h != HUB_PERMS for h in heads))

        # ---- seeded workflow cases (synthetic) -------------------------------------------------------
        now = utcnow()
        past, future = "2000-01-01 00:00:00", "2999-01-01 00:00:00"

        def inst(pk, status="open", closed=None, step=None, ctx="{}"):
            c.execute("INSERT INTO hrm_wf_instances (process_key, version, definition_json, subject_type, subject_id, "
                      "requester_user_id, status, current_step, context_json, created_at, closed_at) "
                      "VALUES (?,1,?,?,?,?,?,?,?,?,?)",
                      (pk, json.dumps({"steps": []}), "job_change", 1, uid["pr.mgr"], status, step, ctx, now, closed))
            return c.execute("SELECT MAX(id) AS i FROM hrm_wf_instances").fetchone()["i"]

        def task(iid, step, due, role="hr_manager"):
            c.execute("INSERT INTO hrm_wf_tasks (instance_id, step_key, kind, assignee_role, status, due_at, created_at) "
                      "VALUES (?,?,?,?,'open',?,?)", (iid, step, "decision", role, due, now))

        a, b = inst("p24_job_change", step="hr_manager"), inst("p24_job_change", step="hr_manager")
        task(a, "hr_manager", past)
        task(b, "hr_manager", future)
        d = inst("p24_job_change", step="eligibility")
        task(d, "eligibility", None, "hr_personnel")
        inst("p24_job_change", status="completed", closed=now, step="end")
        inst("p24_job_change", status="cancelled", closed=now, step="end")
        inst("p24_job_change", status="completed", closed="2000-01-01 00:00:00", step="end")
        # P2.5: one case at the parallel clearance (two open tasks, one late) + two cases with no open task yet
        # (summing per-step task counts gives 2 here, the per-case count is 3)
        x = inst("p25_exit", step="clearance_depts", ctx=json.dumps({"employee_id": emp["PR-3"]}))
        task(x, "clr_it", past, "it_manager")
        task(x, "clr_finance", future, "finance_manager")
        inst("p25_exit", step="confirm_lwd")
        inst("p25_exit", step="confirm_lwd")
        # the home story: what starts / is due / leaves this week, open requisitions, the payroll month, leave asks
        from datetime import timedelta
        from app.hrm.home import today
        d0 = today()

        def day(n):
            return (d0 + timedelta(days=n)).isoformat()
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted) "
                  "VALUES ('PR-4', 'Demo PR-4', 'Demo Cutting', 1, 0)")
        emp["PR-4"] = c.execute("SELECT id FROM prob_employees WHERE employee_code='PR-4'").fetchone()["id"]
        for e, start, d90, st in (("PR-3", day(0), day(3), "active"), ("PR-2", day(4), day(40), "active"),
                                  ("PR-4", day(1), day(60), "active"), ("PR-3", day(12), day(100), "active"),
                                  ("PR-2", day(2), day(2), "cancelled")):
            c.execute("INSERT INTO hrm_onb_plans (employee_id, start_date, day90_date, status) VALUES (?,?,?,?)",
                      (emp[e], start, d90, st))
        for e, lwd, st in (("PR-3", day(2), "in_progress"), ("PR-2", day(20), "in_progress"), ("PR-2", day(1), "cancelled")):
            c.execute("INSERT INTO hrm_exits (employee_id, kind, lwd, status) VALUES (?, 'resignation', ?, ?)", (emp[e], lwd, st))
        for st in ("open", "approved", "draft", "filled"):
            c.execute("INSERT INTO hrm_requisitions (status, headcount) VALUES (?, 1)", (st,))
        c.execute("INSERT INTO hrm_pay_runs (period, version, status) VALUES ('2026-10', 1, 'paid')")
        c.execute("INSERT INTO hrm_pay_runs (period, version, status) VALUES ('2026-11', 1, 'in_approval')")
        for _ in range(2):
            lv = inst("p22_request", step="hr_review")
            task(lv, "hr_review", future, "hr_manager")
        c.execute("UPDATE hrm_wf_instances SET requester_user_id=? WHERE process_key='p22_request'", (uid["pr.admin"],))
        # the employee's own corner: 21 days granted, 7 taken; one payslip
        c.execute("INSERT INTO hrm_leave_ledger (employee_id, leave_type, year, entry_kind, days, entry_date) "
                  "VALUES (?, 'annual', ?, 'accrual', '21', ?)", (emp["PR-1"], d0.year, d0.isoformat()))
        c.execute("INSERT INTO hrm_leave_ledger (employee_id, leave_type, year, entry_kind, days, entry_date) "
                  "VALUES (?, 'annual', ?, 'taken', '-7', ?)", (emp["PR-1"], d0.year, d0.isoformat()))
        c.execute("INSERT INTO hrm_payslips (run_id, employee_id, period, net, issued_at) VALUES (1, ?, '2026-10', '8450.00', ?)",
                  (emp["PR-1"], now))
        c.commit()

        # ---- 4. counts -----------------------------------------------------------------------------
        sc = flowmap.step_counts(["p24_job_change", "p25_exit"])
        check("counts: 2 cases at the HR manager step, 1 late", sc.get(("p24_job_change", "hr_manager")) == (2, 1), sc)
        check("counts: a task with no due date is not late", sc.get(("p24_job_change", "eligibility")) == (1, 0), sc)
        check("counts: done in 30 days counts completed only, inside the window",
              flowmap.done_30(["p24_job_change"]) == {"p24_job_change": 1}, flowmap.done_30(["p24_job_change"]))
        check("counts: no keys, no query", flowmap.step_counts([]) == {} and flowmap.done_30([]) == {})
        # the map's "N open" counts cases, the way "Your requests in progress" does: a case with two parallel
        # tasks counts once, a case with no open task still counts
        check("counts: per-case total, parallel tasks once, a case with no task still open",
              flowmap.totals(flowmap.BY_CODE["p2-5"], sc) == {"cases": 3, "late": 1}, sc)
        check("counts: P2.4 per-case total", flowmap.totals(flowmap.BY_CODE["p2-4"], sc) == {"cases": 3, "late": 1}, sc)
        with app.test_request_context("/hr/"):
            check("scope: a department-scoped HR manager is not unscoped", not flowmap.unscoped(U("pr.scoped")))
            check("scope: the admin is unscoped", flowmap.unscoped(U("pr.admin")))
            check("visible: an employee sees no process", flowmap.visible(U("pr.emp")) == [])
            check("visible: admin sees all nine", len(flowmap.visible(U("pr.admin"))) == 9)
        c.close()

    def client(name, lang=None):
        if lang:
            with app.app_context():
                cc = get_db()
                cc.execute("UPDATE users SET lang_pref=? WHERE username=?", (lang, name))
                cc.commit()
                cc.close()
        cli = app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[name], 0, "tok"
        return cli

    admin, empc, scoped, auditor = client("pr.admin"), client("pr.emp"), client("pr.scoped"), client("pr.hr_auditor")

    # ---- 3. desk redirects ------------------------------------------------------------------------
    for k in desks.SIDEBAR_DESKS:
        r = admin.get(f"/hr/d/{k[4:]}")
        ok = r.status_code == 302 and admin.get(r.headers["Location"]).status_code == 200
        check(f"desk: /hr/d/{k[4:]} -> a page that renders for admin", ok, (r.status_code, r.headers.get("Location")))
    check("desk: employee gets 403 on a desk", empc.get("/hr/d/payroll").status_code == 403)
    check("desk: unknown desk is 404", admin.get("/hr/d/nope").status_code == 404)

    # ---- home: story, ring, me, desks ------------------------------------------------------------
    def facts(h):
        return {m.group(1): m.group(2) for m in re.finditer(r'class="hl-n" href="[^"]*" data-fact="([^"]+)" data-n="([^"]*)"', h)}

    html = admin.get("/hr/").get_data(as_text=True)
    check("home: admin gets the manager layout with the ring", 'data-role="mgr"' in html and 'class="hl-ring"' in html)
    check("home: the 'preview as' mockup switch is not there", "data-role-btn" not in html)
    f = facts(html)
    check("home: story joiners = active plans starting this week (other dept included for admin)", f.get("joiners") == "3", f)
    check("home: story day-90 = active plans due within the week", f.get("day90") == "1", f)
    check("home: story exits = in-progress exits with a last day this week", f.get("exits") == "1", f)
    check("home: story requisitions = approved / open ones", f.get("reqs") == "2", f)
    check("home: story payroll = the latest run's status", f.get("pay.signing") == "in_approval", f)
    hm = client("pr.hr_manager").get("/hr/").get_data(as_text=True)
    with app.test_request_context("/hr/"):
        from app.hrm import workflow as wf_
        cc = get_db()
        hm_user = dict(cc.execute("SELECT * FROM users WHERE username='pr.hr_manager'").fetchone())
        cc.close()
        n_leave = sum(1 for t in wf_.pending_for(hm_user) if t["process_key"] == "p22_request")
    check("home: story leave = the leave requests waiting for this reader", n_leave == 2 and facts(hm).get("leave") == "2",
          (n_leave, facts(hm)))
    check("home: every story figure is a link the reader can open",
          all(admin.get(u).status_code == 200 for u in re.findall(r'class="hl-n" href="([^"]+)"', html)))
    # ring: each stage's count is the sum of its processes' per-case totals
    with app.test_request_context("/hr/"):
        from app.hrm import home
        sc_all = flowmap.step_counts([fl["keys"][0] for fl in flowmap.FLOW])
        for key, codes, _ in home.STAGES:
            want = sum(flowmap.totals(flowmap.BY_CODE[cd], sc_all)["cases"] for cd in codes)
            got = re.search(r'id="hla-%s"[^>]*data-open="(\d+)"' % key, html)
            check(f"ring: {key} = its processes' per-case totals ({want})", bool(got) and int(got.group(1)) == want,
                  got and got.group(1))
    check("ring: a stage with a late case wears the red ring", re.search(r'id="hla-exit".*?class="hl-cb late"', html, re.S) is not None)
    check("ring: seven arcs, one tab stop", html.count('class="hl-arc"') == 7 and html.count('role="tab" aria-selected="true"') == 1)
    pay = admin.get("/hr/?stage=pay").get_data(as_text=True)
    check("ring: works without JS (?stage= opens that stage)",
          'class="hl-chap on" id="hlc-pay"' in pay and 'id="hla-pay" role="tab" aria-selected="true"' in pay)
    check("ring: HR admin sees initials on the arcs", re.search(r'class="hl-bead"><circle[^>]*/><text[^>]*>D<', html) is not None)
    au = auditor.get("/hr/").get_data(as_text=True)
    check("ring: no names for a reader without hrm_admin_manage (dots only)",
          'class="hl-bead dot"' in au and re.search(r'class="hl-bead"><circle', au) is None)
    s = scoped.get("/hr/").get_data(as_text=True)
    fs = facts(s)
    check("scope: a scoped HR user gets the ring without counts and without names",
          'class="hl-ring"' in s and "data-open=" not in s and "hl-bead" not in s and "hrm.flow.scoped" in s)
    check("scope: a scoped HR user's story stays in the department (no payroll, no requisitions)",
          "pay.signing" not in fs and "reqs" not in fs and fs.get("joiners") == "2" and fs.get("exits") == "1", fs)
    check("home: desks directory links the desks", "/hr/d/people" in html and 'class="hl-desk-list"' in html)
    check("home: inbox button + process map button", "/hr/approvals" in html and 'href="/hr/flow"' in html)
    check("home: story, then the ring, then the desks",
          html.index('class="hl-open"') < html.index('id="hl"') < html.index('id="hlDeskT"'))
    check("home: nothing waiting is one line in the panel", 'id="hlWait"' in html and "hrh-clear" in html)
    check("home: the floating assistant is off HR pages", 'id="gmPanel"' not in html and "garamento.js" not in html)
    m = client("pr.mgr").get("/hr/").get_data(as_text=True)
    reqs_m = m[m.find('id="hlReqs"'):][:3000]
    check("home: my open requests say once who they wait with, how long ago, and a status chip",
          'data-i18n="hrm.home.with"' in reqs_m and 'data-i18n="hrm.flow.waits_for"' not in reqs_m
          and "<time datetime=" in reqs_m and 'class="hl-state"' in reqs_m, reqs_m)
    # the story: clauses two to a sentence, the ring's centre tells the oldest case about a person
    story_p = re.search(r'<p class="hl-story">(.*?)</p>', html, re.S).group(1)
    check("home: story clauses are joined two by two into sentences",
          story_p.count(". ") <= (len(facts(html)) + 1) // 2 and ", and " in story_p, story_p)
    check("ring: the centre tells the oldest-due case (late, waiting where) for an HR admin",
          re.search(r'class="hl-core-story is-case">[^<]+\.</p>', html) is not None, html[html.find('id="hlk-exit"'):][:800])
    check("ring: no case story in the centre without hrm_admin_manage", "is-case" not in au and "hl-core-nm" not in au)
    with app.test_request_context("/hr/"):
        from app.hrm import home as hm_
        T_ = hm_.translator("ar")
        check("home: ago() in Egyptian Arabic", hm_.ago(T_, "ar", "2026-11-28 09:00:00", "2026-11-30 10:00:00") == "من يومين"
              and hm_.ago(T_, "ar", "2026-11-30 09:30:00", "2026-11-30 10:00:00") == "من شوية"
              and hm_.ago(T_, "ar", "bad", "2026-11-30 10:00:00") == "")
        check("home: _parts drops a word the next part repeats",
              hm_._parts(hm_.translator("en"), {"parts": [(None, "Leave"), (None, "Annual leave"), (None, "8")]}) == "Annual leave 8")
    r = admin.get("/hr/d/hiring")
    check("desk: the Hiring desk opens on requisitions, not analytics",
          r.headers.get("Location", "").rstrip("/").endswith("/requisitions"), r.headers.get("Location"))
    check("home: the old pill grid is gone", "ac-actions" not in html and 'data-i18n="hrm.hub.phase"' not in html)
    check("sidebar: quiet HR entries stay in the page for the palette / pins",
          'data-navkey="hrm_rec_req"' in html and "nav-quiet" in html)
    check("sidebar: nav.hr prints one band header (Desks)",
          len(re.findall(r'data-i18n="nav\.hr_desks"', html)) == 1 and 'data-i18n="nav.b_workforce"' not in html)
    # the menu and the desk strip arrive in the reader's language: no raw key while the language file loads
    for lang, word in (("en", "Employees"), ("ar", "الموظف"), ("tr", "Çalışan")):
        c = get_db()
        c.execute("UPDATE users SET lang_pref=? WHERE username='pr.admin'", (lang,))
        c.commit()
        c.close()
        pg = client("pr.admin").get("/hr/employees").get_data(as_text=True)
        strip, side = pg[pg.find('<nav class="hr-desk"'):], pg[pg.find('<nav class="nav '):]
        strip, side = strip[:strip.find("</nav>")], side[:side.find("</nav>")]
        raw = re.findall(r">\s*((?:nav|hrm)\.[\w.]+)\s*<", strip + side)
        check(f"menu ({lang}): names, not keys", not raw and word in strip and len(side) > 1000, raw[:5])
    c = get_db()
    c.execute("UPDATE users SET lang_pref='en' WHERE username='pr.admin'")
    c.commit()
    c.close()
    # every history list prints words: each action the engine logs has a key in the three files
    with app.test_request_context("/hr/"):
        wfa = app.jinja_env.get_template("hrm/_wfr.html").module
        for act in ("start", "enter", "approve", "reject", "skip", "reassign", "assignee_fallback", "cancel_reason",
                    "end:completed", "end:rejected", "end:cancelled", "comp_edit", "change_edit", "approve (delegate)"):
            keys = re.findall(r'data-i18n="([^"]+)"', str(wfa.wfa(act)))
            check(f"history: '{act}' has words in en / ar / tr",
                  keys and all(hm_.translator(lg)(k) != k and (lg == "en" or hm_.translator(lg)(k) != hm_.translator("en")(k))
                               for k in keys for lg in ("en", "ar", "tr")), keys)
        check("history: the engine's own codes are not shown as a reason",
              not str(wfa.wfr("skip", "above_threshold")).strip() and not str(wfa.wfr("end:completed", "paid")).strip()
              and "typed" in str(wfa.wfr("reject", "typed")))
        ev = app.jinja_env.get_template("hrm/recruit/_m.html").module.ev
        for e_ in ({"kind": "check", "detail": "identity -> passed"}, {"kind": "sent", "detail": "email: skipped"},
                   {"kind": "email", "detail": "interview_changed: sent"}, {"kind": "shortlist", "detail": "on"},
                   {"kind": "hr_manager:approve", "detail": None}, {"kind": "submitted", "detail": "MPP check: over_plan"},
                   {"kind": "decision", "from_stage": "technical_interview", "detail": "reject: typed"}):
            keys = re.findall(r'data-i18n="([^"]+)"', str(ev(e_)))
            check(f"history: recruitment row {e_['kind']} uses known keys",
                  len(keys) >= 2 and all(hm_.translator("tr")(k) != k for k in keys), keys)
    e = empc.get("/hr/")
    eh = e.get_data(as_text=True)
    fe = facts(eh)
    check("employee: 200, personal layout, no ring and no desks", e.status_code == 200 and 'data-role="emp"' in eh
          and 'class="hl-ring"' not in eh and "hl-desk-list" not in eh and 'id="hlJourT"' in eh)
    check("employee: no HR-desk facts, only their own",
          not ({"joiners", "day90", "exits", "reqs", "pay.signing", "leave"} & set(fe))
          and float(fe.get("my_leave", 0)) == 14 and fe.get("my_slip") == "2026-10", fe)
    check("employee: me panel shows the balance and a request-leave button",
          '<span class="big"><bdi>14</bdi>' in eh and "/hr/me/time-requests/new" in eh, eh[eh.find('id="hlMe"'):][:1500])

    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")
    m = re.search(r"\.hl-mine a\.tx \{[^}]*min-height: (\d+)px", css)
    check("employee: the payslip link is a 40px+ tap target", "hl-mine" in eh and 'class="tx" href=' in eh
          and m is not None and int(m.group(1)) >= 40, m and m.group(0))

    # ---- /hr/flow: the full map (the old home) ---------------------------------------------------
    mp = admin.get("/hr/flow")
    mh = mp.get_data(as_text=True)
    check("map: /hr/flow lists all nine processes", mp.status_code == 200 and mh.count('class="hfm-proc"') == 9)
    check("map: admin sees the P1 lane", 'data-i18n="hrm.flow.lane.p1"' in mh)
    check("map: shows the seeded open count for P2.4",
          re.search(r'hrm\.proc\.p24_job_change">[^<]*</b>\s*<span class="hfm-tot"><bdi>3</bdi>', mh) is not None)
    check("map: every process is one collapsed line, with an Expand all button",
          'class="hfm-proc" open' not in mh and "hrm.flow.expand_all" in mh)
    check("map: step markers carry the waiting count (0 too)", '<span class="dot is-zero"><bdi>0</bdi>' in mh)
    sm = scoped.get("/hr/flow").get_data(as_text=True)
    check("map: a scoped HR user sees it without numbers", "hrm.flow.scoped" in sm and "hrm.flow.lane.p1" in sm)
    check("map: an employee gets 403", empc.get("/hr/flow").status_code == 403)

    # ---- 5. walk-through ----------------------------------------------------------------------------
    r = admin.get("/hr/flow/p1-4")
    check("flow: p1-4 renders for admin", r.status_code == 200)
    h = r.get_data(as_text=True)
    check("flow: p1-4 has its phase headings", all(f"hrm.flow.ph.{p}" in h for p in
                                                   ("before_day1", "day1", "week1", "month1_2", "day90")))
    check("flow: p1-4 is refused to an employee", empc.get("/hr/flow/p1-4").status_code == 403)
    check("flow: unknown code is 404", admin.get("/hr/flow/p9-9").status_code == 404)
    h = scoped.get("/hr/flow/p2-4").get_data(as_text=True)
    check("flow: a scoped HR user gets no stat line and no case rows", "hfw-stats" not in h and "hfw-cases" not in h)
    h = admin.get("/hr/flow/p2-4").get_data(as_text=True)
    check("flow: stat line for admin (3 open, 1 overdue, 1 done)",
          re.search(r'hrm\.flow\.open_now">Open now</span> <b><bdi>3</bdi>', h) is not None
          and re.search(r'hrm\.flow\.done30">Finished in 30 days</span> <b><bdi>1</bdi>', h) is not None)
    h = auditor.get("/hr/flow/p2-4").get_data(as_text=True)
    check("flow: case rows show #id, not names, without hrm_admin_manage", f">#{a}</bdi>" in h, h[-400:])
    with app.app_context():
        en = flowmap._en()
        from app.hrm.analytics.services import _i18n
        ar = _i18n("ar")
        miss = [(f["code"], s["key"]) for f in flowmap.FLOW for s in flowmap.steps(f["keys"][0], en)
                if not (s["name_key"] and s["name_key"] in en and s["name_key"] in ar)]
        check("flow: every step of the nine processes is labelled in en and ar", not miss, miss)

    # every link the map and walk-throughs print opens for that user: an executive sees all nine flows
    # but not every list; an HR officer's flow "leads to" payroll they cannot open
    href_all = re.compile(r'href="(/hr[^"#?]*)')
    for who in ("pr.ceo", "pr.factory_manager", "pr.hr_personnel", "pr.hr_od", "pr.hr_recruiter", "pr.emp", "pr.scoped",
                "pr.hr_auditor", "pr.payroll_maker"):
        if who not in uid:
            continue
        cli = client(who)
        pages = ["/hr/", "/hr/flow"] + [f"/hr/flow/{f['code']}" for f in flowmap.FLOW]
        links = set()
        for pg in pages:
            r = cli.get(pg)
            if r.status_code == 200:
                links |= set(href_all.findall(r.get_data(as_text=True)))
        dead = sorted(u for u in links if not _FILE.search(u) and cli.get(u).status_code == 403)
        check(f"links: nothing on /hr or the walk-throughs 403s for {who}", not dead, dead)

    # ---- 6. languages + keys -----------------------------------------------------------------------
    dicts = {}
    for lang in ("en", "ar", "tr"):
        with open(ROOT / "app" / "static" / "i18n" / f"{lang}.json", encoding="utf-8") as fh:
            dicts[lang] = json.load(fh)
    check("i18n: en / ar / tr have the same keys", set(dicts["en"]) == set(dicts["ar"]) == set(dicts["tr"]))
    for lang in ("en", "ar", "tr"):
        cli = client("pr.admin", lang)
        for url in ("/hr/", "/hr/flow", "/hr/flow/p1-4", "/hr/flow/p2-2", "/hr/flow/p2-3", "/hr/employees"):
            r = cli.get(url)
            body = r.get_data(as_text=True)
            check(f"i18n: {url} renders in {lang}", r.status_code == 200 and (lang != "ar" or 'dir="rtl"' in body))
            keys = {k for k in re.findall(r'data-i18n="([^"{}]+)"', body)
                    if k.startswith(("hrm.flow", "hrm.desk", "hrm.home", "nav.hrm_inbox", "nav.hr_desks", "hrm.hub"))}
            missing = sorted(k for k in keys if not all(k in dicts[x] for x in dicts))
            check(f"i18n: every new key on {url} exists in en/ar/tr ({lang})", not missing, missing)
            if url == "/hr/":
                raw = re.findall(r"\{(?:x|n|m|t|d|name)\}|>hrm\.home\.[a-z_.]+<", body)
                check(f"i18n: the home story is fully written out in {lang} (no raw key / placeholder)", not raw, raw)
        for who in ("pr.emp", "pr.scoped"):
            b2 = client(who, lang).get("/hr/").get_data(as_text=True)
            raw = re.findall(r"\{(?:x|n|m|t|d|name)\}|>hrm\.home\.[a-z_.]+<", b2)
            check(f"i18n: {who}'s home has no raw key / placeholder in {lang}", not raw, raw)
            client(who, "en")
    client("pr.admin", "en")

    # ---- 7. reachability ---------------------------------------------------------------------------
    # one target per page (endpoint): an endpoint with an older second URL is reached through either
    ep_paths = {}
    for rule in app.url_map.iter_rules():
        p = rule.rule
        if "GET" in rule.methods and (p.startswith("/hr") or p.startswith("/people")) and "<" not in p \
                and not _FILE.search(p) and not p.startswith("/hr/d/"):
            ep_paths.setdefault(rule.endpoint, set()).add(p.rstrip("/") or "/")
    targets = {p for ps in ep_paths.values() for p in ps}
    # an alias that only redirects (/hr/comp -> cycles, /hr/queue -> inbox, /hr/easy) is not a page of its own
    aliases = {p for p in targets if admin.get(p, follow_redirects=True).request.path.rstrip("/") != p}
    quiet = re.compile(r'<a class="nav-item[^"]*nav-quiet[^"]*"[^>]*>.*?</a>', re.S)
    href = re.compile(r'(?:href|action)="(/(?:hr|people)[^"#?]*)')

    def crawl(cli):
        seen, linked, queue = set(), set(), ["/hr/"]
        while queue:
            path = queue.pop()
            if path in seen:
                continue
            seen.add(path)
            r = cli.get(path)
            if r.status_code in (301, 302, 303, 308):
                loc = re.sub(r"^https?://[^/]+", "", r.headers.get("Location", "")).split("?")[0].split("#")[0]
                if loc.startswith(("/hr", "/people")):
                    queue.append(loc)
                continue
            if r.status_code != 200 or "html" not in (r.content_type or ""):
                continue
            for u in set(href.findall(quiet.sub("", r.get_data(as_text=True)))):
                u = u.rstrip("/") or "/"
                linked.add(u)
                if (u in targets or u.startswith("/hr/d/")) and u not in seen:
                    queue.append(u)
        return seen, linked

    # the admin walks every desk; a line manager who is also an employee walks the self-service + team pages
    seen, linked = crawl(admin)
    seen2, linked2 = crawl(client("pr.mgr"))
    reached = linked | linked2
    unreached = sorted(p for ps in ep_paths.values() if not (ps & reached) for p in ps
                       if p not in aliases and p != "/hr" and p not in _OFF_NAV_PATHS)
    check(f"reachability: every HR page is linked from visible pages (crawled {len(seen)} + {len(seen2)})",
          not unreached, unreached)

    # a raw key never replaces fallback text, and searchable dropdowns re-read labels after translating
    import os
    js = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "js")
    app_js = open(os.path.join(js, "app.js"), encoding="utf-8").read()
    cb_js = open(os.path.join(js, "tc-combobox.js"), encoding="utf-8").read()
    check("i18n: an untranslated key keeps the fallback text", "if (val && val !== k) el.textContent = val;" in app_js)
    check("i18n: dropdowns resync after translation",
          "tcCombobox.resync()" in app_js and "resync: resync" in cb_js)
    print(f"\n{'FAILED: ' + str(len(FAIL)) if FAIL else 'ALL OK'}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(run())

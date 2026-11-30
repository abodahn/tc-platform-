"""HR presentation — the short sidebar, desk strip, /hr home, the nine-process map and walk-through.

    python -m app.hrm.tests_presentation

Throw-away SQLite DB, synthetic demo data only.
  1. sidebar HR links per role <= 10 (an employee gets exactly Home, Inbox, My HR)
  2. every HR page key (active=...) belongs to a desk; every desk key is a nav key; no desk head is self-service
  3. /hr/d/<desk>: admin -> a page that renders, employee -> 403, unknown -> 404
  4. process map counts on a seeded case (open / late / done in 30 days), scoped users see no numbers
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
_OFF_NAV_PATHS = {"/people/incentive"}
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

        def inst(pk, status="open", closed=None, step=None):
            c.execute("INSERT INTO hrm_wf_instances (process_key, version, definition_json, subject_type, subject_id, "
                      "requester_user_id, status, current_step, context_json, created_at, closed_at) "
                      "VALUES (?,1,?,?,?,?,?,?,?,?,?)",
                      (pk, json.dumps({"steps": []}), "job_change", 1, uid["pr.mgr"], status, step, "{}", now, closed))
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
        x = inst("p25_exit", step="clearance_depts")
        task(x, "clr_it", past, "it_manager")
        task(x, "clr_finance", future, "finance_manager")
        inst("p25_exit", step="confirm_lwd")
        inst("p25_exit", step="confirm_lwd")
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

    # ---- home + map ---------------------------------------------------------------------------------
    html = admin.get("/hr/").get_data(as_text=True)
    check("home: admin sees the P1 lane of the map", 'data-i18n="hrm.flow.lane.p1"' in html)
    check("home: map shows the seeded open count for P2.4",
          re.search(r'hrm\.proc\.p24_job_change">[^<]*</b>\s*<span class="hfm-tot"><bdi>3</bdi>', html) is not None)
    check("home: work areas link the desks", "/hr/d/people" in html and "/hr/perf" in html and "/hr/reports" in html)
    check("home: inbox button", "/hr/approvals" in html)
    check("home: every process is one collapsed line, with an Expand all button",
          'class="hfm-proc"' in html and 'class="hfm-proc" open' not in html and "hrm.flow.expand_all" in html)
    check("home: the map comes before 'Your requests in progress' and the work areas",
          html.index('id="map"') < html.index('id="hwaTitle"')
          and ('id="hrhMine"' not in html or html.index('id="map"') < html.index('id="hrhMine"')))
    check("home: an empty 'Waiting for you' is one line, not a panel",
          'id="hrhWait"' not in html and "hrh-clear" in html)
    check("home: step markers carry the waiting count (0 too)", '<span class="dot is-zero"><bdi>0</bdi>' in html)
    check("home: the floating assistant is off HR pages", 'id="gmPanel"' not in html and "garamento.js" not in html)
    m = client("pr.mgr").get("/hr/").get_data(as_text=True)
    check("home: my open requests name the step and who it waits for",
          'data-i18n="hrm.flow.waits_for"' in m and ('data-i18n="hrm.wf.step.p24_job_change.hr_manager"' in m
                                                    or 'data-i18n="hrm.flow.s.p24_job_change.hr_manager"' in m),
          m[m.find('id="hrhMine"'):][:1500])
    r = admin.get("/hr/d/hiring")
    check("desk: the Hiring desk opens on requisitions, not analytics",
          r.headers.get("Location", "").rstrip("/").endswith("/requisitions"), r.headers.get("Location"))
    check("home: the old pill grid is gone", "ac-actions" not in html and 'data-i18n="hrm.hub.phase"' not in html)
    check("sidebar: quiet HR entries stay in the page for the palette / pins",
          'data-navkey="hrm_rec_req"' in html and "nav-quiet" in html)
    check("sidebar: nav.hr prints one band header (Desks)",
          len(re.findall(r'data-i18n="nav\.hr_desks"', html)) == 1 and 'data-i18n="nav.b_workforce"' not in html)
    e = empc.get("/hr/")
    check("home: employee gets 200 without the map", e.status_code == 200 and "hrm.flow.lane.p1" not in e.get_data(as_text=True))
    s = scoped.get("/hr/").get_data(as_text=True)
    check("home: a scoped HR user sees the map without numbers", "hrm.flow.scoped" in s and "hrm.flow.lane.p1" in s)

    # ---- 5. walk-through ----------------------------------------------------------------------------
    r = admin.get("/hr/flow/p1-4")
    check("flow: p1-4 renders for admin", r.status_code == 200)
    h = r.get_data(as_text=True)
    check("flow: p1-4 has its phase headings", all(f"hrm.flow.ph.{p}" in h for p in
                                                   ("before_day1", "day1", "week1", "month1_2", "day90")))
    check("flow: p1-4 is refused to an employee", empc.get("/hr/flow/p1-4").status_code == 403)
    check("flow: unknown code is 404", admin.get("/hr/flow/p9-9").status_code == 404)
    check("flow: /hr/flow goes to the first visible process", admin.get("/hr/flow").headers.get("Location", "").endswith("/hr/flow/p1-1"))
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
    for who in ("pr.ceo", "pr.factory_manager", "pr.hr_personnel", "pr.hr_od", "pr.hr_recruiter"):
        if who not in uid:
            continue
        cli = client(who)
        pages = ["/hr/"] + [f"/hr/flow/{f['code']}" for f in flowmap.FLOW]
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
        for url in ("/hr/", "/hr/flow/p1-4", "/hr/flow/p2-2", "/hr/flow/p2-3", "/hr/employees"):
            r = cli.get(url)
            body = r.get_data(as_text=True)
            check(f"i18n: {url} renders in {lang}", r.status_code == 200 and (lang != "ar" or 'dir="rtl"' in body))
            keys = {k for k in re.findall(r'data-i18n="([^"{}]+)"', body)
                    if k.startswith(("hrm.flow", "hrm.desk", "hrm.home", "nav.hrm_inbox", "nav.hr_desks", "hrm.hub"))}
            missing = sorted(k for k in keys if not all(k in dicts[x] for x in dicts))
            check(f"i18n: every new key on {url} exists in en/ar/tr ({lang})", not missing, missing)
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

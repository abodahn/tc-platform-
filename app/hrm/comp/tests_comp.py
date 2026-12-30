"""HR lane F: compensation (bands, merit cycles, approval chain, apply, salary of record).

    python -m app.hrm.comp.tests_comp

Throw-away SQLite DB, synthetic demo data only (no real people, IDs or amounts).
"""
import os
import sys
import tempfile
from datetime import date, timedelta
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


def make_app(prefix):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix=prefix), "t.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    app = create_app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    return app


def roster(c, people, users):
    """people: code -> (grade_id, basic|None, manager code|None, hire_date, active);
    users: username -> (role, linked employee code|None). Returns (emp ids, user ids)."""
    from app.hrm import contracts as k
    emp, uid = {}, {}
    for code, (grade, basic, _m, hire, active) in people.items():
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date, grade_id, "
                  "employment_status, contract_type) VALUES (?,?,?,0,?,?,?,?)",
                  (code, "Demo " + code, 1 if active else 0, hire, grade, "active" if active else "terminated",
                   "permanent"))
        emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        if basic:
            k.set_salary(c, emp[code], "basic", basic, "2025-01-01")
    for code, (_g, _b, mgr, _h, _a) in people.items():
        if mgr:
            c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp[mgr], emp[code]))
    for un, (role, link) in users.items():
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                  "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un, role))
        uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        if link:
            c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[link]))
            c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
    c.commit()
    return emp, uid


def clients(app, uid):
    out = {}
    for name, i in uid.items():
        cli = app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = i, 0, "tok"
        out[name] = cli
    return out


def run():
    app = make_app("hrmcomp_")
    with app.app_context():
        from app.db import get_db
        from app.hrm import contracts as k, workflow as wf
        from app.hrm.comp import services as C
        from app.hrm.comp import common as _cc
        for _junk in ("NaN", "abc"):
            try:
                _cc.pct_in(_junk)
                _r = "accepted"
            except _cc.Err:
                _r = "form error"
            except Exception as e:  # noqa: BLE001
                _r = repr(e)
            check(f"pct_in({_junk!r}) is a form error, never a 500 (QA crawl)", _r == "form error", _r)

        c = get_db()
        c.execute("INSERT INTO hrm_grades (code, name_en, level, active) VALUES ('G1','Grade one',1,1)")
        c.execute("INSERT INTO hrm_grades (code, name_en, level, active) VALUES ('G2','Grade two',2,1)")
        g1, g2 = [r["id"] for r in c.execute("SELECT id FROM hrm_grades WHERE code IN ('G1','G2') ORDER BY code")]
        emp, uid = roster(c, {
            "CT-0": (g2, "9000", None, "2025-01-01", True),       # line manager
            "CT-1": (g1, "5000", "CT-0", "2025-01-01", True),
            "CT-2": (g1, "4000", "CT-0", "2025-01-01", True),
            "CT-3": (g1, "6000", None, "2026-06-01", True),       # hired after the cut-off
            "CT-4": (g1, "3000", None, "2025-01-01", False),      # left
            "CT-5": (g2, "12000", None, "2025-01-01", True),      # the factory manager's own file
        }, {"ct.maker": ("hr_personnel_manager", None), "ct.hrm": ("hr_manager", None), "ct.hrm2": ("hr_manager", None),
            "ct.fm": ("factory_manager", "CT-5"), "ct.aud": ("hr_auditor", None), "ct.plain": ("normal_user", None),
            "ct.mgr": ("normal_user", "CT-0"), "ct.e1": ("normal_user", "CT-1"), "ct.e3": ("normal_user", "CT-3")})
        cl = clients(app, uid)

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

        def task_for(name, cid):
            inst = C._cycle(c, cid)["wf_instance_id"]
            return next((t for t in wf.pending_for(U(name)) if t["instance_id"] == inst), None)

        def basic_on(code, on):
            b = k.salary_on(c, emp[code], on).get("basic")
            return b and b["amount"]

        # ---- bands + compa-ratio -------------------------------------------------------
        _, err = C.add_band(U("ct.maker"), {"grade_id": g1, "band_min": "3000", "band_max": "7000",
                                            "effective_from": "2025-01-01"})
        check("band: comp maker adds a band (midpoint defaults halfway)", err is None, err)
        b = C.band_on(c, g1, "2026-01-01")
        check("band: midpoint 5000.00", b and Decimal(b["band_mid"]) == Decimal("5000"), b)
        check("compa: 5500 / 5000 = 1.10", C.compa(b, "5500") == Decimal("1.10"), C.compa(b, "5500"))
        check("band flag below / in / above", (C.band_flag(b, "2999"), C.band_flag(b, "5000"), C.band_flag(b, "7001"))
              == ("below", "in", "above"))
        check("band: min > max refused", C.add_band(U("ct.maker"), {"grade_id": g1, "band_min": "8000", "band_max": "7000",
                                                                  "effective_from": "2026-01-01"})[1]
              == "hrm.comp.err.band_order")
        check("band: same grade + date refused", C.add_band(U("ct.maker"), {"grade_id": g1, "band_min": "3000",
                                                                          "band_max": "7000",
                                                                          "effective_from": "2025-01-01"})[1]
              == "hrm.comp.err.band_dup")
        check("band: auditor (view only) cannot add", C.add_band(U("ct.aud"), {"grade_id": g1, "band_min": "1",
                                                                             "band_max": "2",
                                                                             "effective_from": "2027-01-01"})[1]
              == "hrm.comp.err.forbidden")
        check("band: POST without the CSRF token refused",
              cl["ct.maker"].post("/hr/comp/bands", data={"grade_id": g1}).status_code in (400, 403))
        check("band: plain user gets 403 on the bands page", cl["ct.plain"].get("/hr/comp/bands").status_code == 403)
        r = cl["ct.aud"].get("/hr/comp/bands")
        check("band page: auditor sees it with amounts masked", r.status_code == 200 and b"7,000.00" not in r.data
              and "•••".encode() in r.data)
        r = cl["ct.hrm"].get("/hr/comp/bands")
        check("band page: HR manager sees the figures", r.status_code == 200 and b"7,000.00" in r.data)

        class Counting:                                  # the same connection, counting its statements
            n = 0

            def execute(self, *a):
                self.n += 1
                return c.execute(*a)
        q, one_by_one = Counting(), {}
        stats = C.grade_stats(q, U("ct.hrm"))
        for x in c.execute("SELECT id, grade_id FROM prob_employees WHERE COALESCE(is_deleted,0)=0 AND grade_id IS NOT "
                           "NULL AND (employment_status='active' OR (employment_status IS NULL AND active=1))").fetchall():
            basic = k.salary_on(c, x["id"], C.today()).get("basic")
            if basic:
                s1 = one_by_one.setdefault(x["grade_id"], {"n": 0, "below": 0, "in": 0, "above": 0, "no_band": 0})
                s1["n"] += 1
                s1[C.band_flag(C.band_on(c, x["grade_id"], C.today()), basic["amount"])] += 1
        check("band page: the same counts as reading person by person", one_by_one and one_by_one
              == {g: {a: v for a, v in s1.items() if a != "avg_cr"} for g, s1 in stats.items()}, (one_by_one, stats))
        check("band page: a fixed number of queries, whatever the headcount", q.n <= 4, q.n)

        # ---- cycle 1: population, manager proposals, guideline ------------------------
        form = {"name": "Annual review", "period": "2027", "budget_pct": "8", "guide_min_pct": "3",
                "guide_max_pct": "12", "effective_from": "2027-01-01", "hired_before": "2026-01-01"}
        check("cycle: auditor cannot create", C.create_cycle(U("ct.aud"), form)[1] == "hrm.comp.err.forbidden")
        check("cycle: guideline from > to refused",
              C.create_cycle(U("ct.maker"), dict(form, guide_min_pct="9", guide_max_pct="5"))[1]
              == "hrm.comp.err.guide_order")
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES ('2026-03', 'locked')")
        c.commit()
        check("cycle: an effective date inside a locked payroll month refused",
              C.create_cycle(U("ct.maker"), dict(form, effective_from="2026-02-01"))[1] == "hrm.comp.err.locked_period")
        check("cycle: a malformed department id is a validation error, not a 500",
              C.create_cycle(U("ct.maker"), dict(form, dept_id="x", effective_from="2026-02-01"))[1]
              == "hrm.comp.err.locked_period")
        cid, err = C.create_cycle(U("ct.maker"), form)
        check("cycle: created as draft with a reference", err is None and C._cycle(c, cid)["ref"] == f"CMP-{cid:05d}"
              and C._cycle(c, cid)["status"] == "draft", err)
        check("cycle: open with nobody refused", C.open_cycle(U("ct.maker"), cid)[1] == "hrm.comp.err.no_population")
        n, err = C.generate_population(U("ct.maker"), cid)
        check("population: active, hired before the cut-off, with a basic (CT-0/1/2/5)", n == 4, (n, err))
        check("population: a second draw adds nobody", C.generate_population(U("ct.maker"), cid)[0] == 0)
        ids = {r["employee_id"]: r["id"] for r in c.execute("SELECT id, employee_id FROM hrm_comp_proposals "
                                                          "WHERE cycle_id=?", (cid,)).fetchall()}
        check("population: the late hire and the leaver are out", emp["CT-3"] not in ids and emp["CT-4"] not in ids)
        check("proposal: manager cannot propose before the cycle opens",
              C.save_proposal(U("ct.mgr"), ids[emp["CT-1"]], {"proposed_pct": "5"})[1] == "hrm.comp.err.state")
        check("cycle: opened", C.open_cycle(U("ct.maker"), cid)[1] is None and C._cycle(c, cid)["status"] == "open")
        check("bell: the line manager is told", c.execute("SELECT COUNT(*) AS n FROM notifications WHERE module='hrm' "
                                                         "AND target_user='ct.mgr' AND link=?",
                                                         (f"/hr/comp/cycles/{cid}",)).fetchone()["n"] == 1)
        mw = C.my_work_items(U("ct.mgr"))
        check("my-work: manager has 2 proposals to hand in", mw and mw[0][2] == 2, mw)

        _, err = C.save_proposal(U("ct.mgr"), ids[emp["CT-1"]], {"proposed_pct": "5", "change_reason": "annual_review"})
        check("proposal: manager proposes 5% for a direct report", err is None, err)
        p1 = dict(c.execute("SELECT * FROM hrm_comp_proposals WHERE id=?", (ids[emp["CT-1"]],)).fetchone())
        check("proposal: new basic 5250.00 (Decimal, TEXT)", p1["proposed_basic"] == "5250.00", p1["proposed_basic"])
        check("proposal: 15% outside the guideline needs a justification",
              C.save_proposal(U("ct.mgr"), ids[emp["CT-2"]], {"proposed_pct": "15"})[1] == "hrm.comp.err.justify")
        check("proposal: 15% with a justification accepted",
              C.save_proposal(U("ct.mgr"), ids[emp["CT-2"]], {"proposed_pct": "15", "rationale": "Took over a line"})[1]
              is None)
        check("proposal: a bad reason is refused", C.save_proposal(U("ct.mgr"), ids[emp["CT-1"]],
                                                                  {"proposed_pct": "5", "change_reason": "x"})[1]
              == "hrm.comp.err.reason")
        check("IDOR: the manager cannot touch their own proposal",
              C.save_proposal(U("ct.mgr"), ids[emp["CT-0"]], {"proposed_pct": "20"})[1] == "hrm.comp.err.self_edit")
        check("IDOR: another employee cannot touch a proposal",
              C.save_proposal(U("ct.e3"), ids[emp["CT-1"]], {"proposed_pct": "50"})[1] == "hrm.comp.err.not_found")
        check("IDOR: the employee cannot set their own raise",
              C.save_proposal(U("ct.e1"), ids[emp["CT-1"]], {"proposed_pct": "50"})[1] == "hrm.comp.err.self_edit")
        d = C.cycle_detail(U("ct.mgr"), cid)
        check("IDOR: the manager sees only their reports", d and {p["employee_id"] for p in d["proposals"]}
              == {emp["CT-1"], emp["CT-2"]})
        check("IDOR: an unrelated employee gets 404 on the cycle", C.cycle_detail(U("ct.e3"), cid) is None
              and cl["ct.e3"].get(f"/hr/comp/cycles/{cid}").status_code == 404)
        r = cl["ct.mgr"].get(f"/hr/comp/cycles/{cid}")
        check("page: the manager's cycle page renders", r.status_code == 200 and b"Demo CT-1" in r.data
              and b"Demo CT-5" not in r.data)
        check("masking: no band position (below / in / above) for a line manager",
              all(p["flag_now"] is None and p["flag_new"] is None for p in d["proposals"])
              and b'data-i18n="hrm.comp.flag.' not in r.data)
        check("masking: HR with amounts sees the band position",
              all(p["flag_now"] for p in C.cycle_detail(U("ct.hrm"), cid)["proposals"]))
        check("route: a manager's proposal post goes through with CSRF",
              cl["ct.mgr"].post(f"/hr/comp/proposals/{ids[emp['CT-1']]}",
                                data={"_csrf": "tok", "proposed_pct": "5", "change_reason": "annual_review",
                                      "cycle_id": cid}).status_code == 302)
        n, err = C.submit_team(U("ct.mgr"), cid)
        check("team: the manager hands in 2 proposals", n == 2, (n, err))
        check("team: after handing in, the manager cannot edit",
              C.save_proposal(U("ct.mgr"), ids[emp["CT-1"]], {"proposed_pct": "6"})[1] == "hrm.comp.err.submitted")
        check("HR: the comp maker proposes for the manager",
              C.save_proposal(U("ct.maker"), ids[emp["CT-0"]], {"proposed_pct": "4"})[1] is None)

        # ---- approval chain: HR review -> FM (above threshold, signature) -> apply ----
        check("send: auditor cannot send", C.send_for_approval(U("ct.aud"), cid) == "hrm.comp.err.forbidden")
        check("send: sent for approval", C.send_for_approval(U("ct.maker"), cid) is None
              and C._cycle(c, cid)["status"] == "in_review")
        check("send: a second send is refused", C.send_for_approval(U("ct.maker"), cid) == "hrm.comp.err.state")
        inst = wf.state(C._cycle(c, cid)["wf_instance_id"])
        import json
        check("ctx: the largest raise (15%) drives the FM rule", json.loads(inst["context_json"])["change_pct"]
              == "15.00", inst["context_json"])
        check("chain: the maker has no task (not the HR manager)", task_for("ct.maker", cid) is None)
        t = task_for("ct.hrm", cid)
        check("chain: HR manager review is waiting", t and t["step_key"] == "hr_review", t)
        check("HR review: HR can still adjust a proposal",
              C.save_proposal(U("ct.hrm"), ids[emp["CT-2"]], {"proposed_pct": "14", "rationale": "Took over a line"})[1]
              is None)
        check("ctx: re-synced after the HR edit (14%)",
              json.loads(wf.state(inst["id"])["context_json"])["change_pct"] == "14.00")
        check("HR review: the manager still cannot edit",
              C.save_proposal(U("ct.mgr"), ids[emp["CT-2"]], {"proposed_pct": "1"})[1] == "hrm.comp.err.state")
        check("my-work: the HR manager's task opens the cycle page",
              any(x.get("open_url") == f"/hr/comp/cycles/{cid}" and x.get("title_key") == "hrm.comp.proc.title"
                  for x in __import__("app.hrm.comp.common", fromlist=["x"]).decorate_tasks(wf.pending_for(U("ct.hrm")))))
        r = cl["ct.hrm"].post(f"/hr/approvals/{t['id']}", data={"_csrf": "tok", "decision": "approve"})
        check("approvals page: a lane-F task is redirected to its record", r.status_code == 302
              and r.headers["Location"].endswith(f"/hr/comp/cycles/{cid}") and task_for("ct.hrm", cid))
        check("SoD: the HR manager who changed a raise during review cannot approve it",
              C.act(U("ct.hrm"), cid, t["id"], "approve", "ok") == "hrm.comp.err.reviewer_edited")
        check("SoD: the edit is on the workflow trail", any(h["action"] == "comp_edit" and h["actor"] == "ct.hrm"
                                                           for h in wf.history(inst["id"])))
        check("HR review: approved by a second HR manager", C.act(U("ct.hrm2"), cid, t["id"], "approve", "ok") is None)
        t = task_for("ct.fm", cid)
        check("threshold: 14% > 10% goes to the factory manager", t and t["step_key"] == "factory_manager", t)
        check("FM: no saved signature -> refused", C.act(U("ct.fm"), cid, t["id"], "approve", "")
              == "hrm.comp.err.signature_required")
        c.execute("UPDATE users SET sig_png='data:image/png;base64,ZGVtbw==' WHERE username='ct.fm'")
        c.commit()
        check("FM: approves with the signature", C.act(U("ct.fm"), cid, t["id"], "approve", "") is None
              and C._cycle(c, cid)["status"] == "approved")
        check("FM: a signature reference is stamped on the task",
              (c.execute("SELECT sig_ref FROM hrm_wf_tasks WHERE id=?", (t["id"],)).fetchone()["sig_ref"] or "")
              .startswith("SIG-"))
        check("before apply: no new salary row yet", basic_on("CT-1", "2027-01-01") == Decimal("5000"))
        t = task_for("ct.hrm", cid)
        check("apply: HR manager applies", t and t["step_key"] == "apply"
              and C.act(U("ct.hrm"), cid, t["id"], "approve", "") is None, t)
        check("apply: cycle applied", C._cycle(c, cid)["status"] == "applied")
        check("apply: effective-dated rows (5250 / 4560 / 9360)",
              (basic_on("CT-1", "2027-01-01"), basic_on("CT-2", "2027-01-01"), basic_on("CT-0", "2027-01-01"))
              == (Decimal("5250"), Decimal("4560"), Decimal("9360")),
              (basic_on("CT-1", "2027-01-01"), basic_on("CT-2", "2027-01-01"), basic_on("CT-0", "2027-01-01")))
        check("apply: the day before is unchanged", basic_on("CT-1", "2026-12-31") == Decimal("5000"))
        check("apply: FM (no raise proposed) is untouched", basic_on("CT-5", "2027-01-01") == Decimal("12000"))
        srow = c.execute("SELECT source FROM hrm_salaries WHERE id=(SELECT salary_row_id FROM hrm_comp_proposals "
                         "WHERE id=?)", (ids[emp["CT-1"]],)).fetchone()
        check("apply: the salary row points back to the cycle", srow and srow["source"].startswith(f"comp:{cid}:"))
        check("bell: the employee is told", c.execute("SELECT COUNT(*) AS n FROM notifications WHERE target_user='ct.e1' "
                                                     "AND link=?", (f"/hr/comp/employee/{emp['CT-1']}",)).fetchone()["n"]
              == 1)

        # ---- salary of record: masking + IDOR --------------------------------------------
        r = cl["ct.e1"].get(f"/hr/comp/employee/{emp['CT-1']}")
        check("salary page: the employee sees their own figures", r.status_code == 200 and b"5,250.00" in r.data)
        check("salary page: the employee cannot open a colleague", cl["ct.e1"].get(
            f"/hr/comp/employee/{emp['CT-2']}").status_code == 404)
        r = cl["ct.mgr"].get(f"/hr/comp/employee/{emp['CT-1']}")
        check("salary page: the line manager sees no figures and no history", r.status_code == 200
              and b"5,250.00" not in r.data and b"5,000.00" not in r.data)
        r = cl["ct.aud"].get(f"/hr/comp/employee/{emp['CT-1']}")
        check("salary page: auditor (no pay amounts) is masked", r.status_code == 200 and b"5,250.00" not in r.data)
        r = cl["ct.hrm"].get(f"/hr/comp/employee/{emp['CT-1']}")
        check("salary page: HR manager sees figures + history", r.status_code == 200 and b"5,250.00" in r.data
              and b"5,000.00" in r.data)
        check("salary page: HR viewing someone's pay is audited", c.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_comp_salary_view' AND username='ct.hrm'").fetchone()["n"]
              >= 1)
        check("salary page: plain user 404", cl["ct.plain"].get(f"/hr/comp/employee/{emp['CT-1']}").status_code == 404)

        # ---- cycle 2: below threshold (no FM) + stale guard (all or nothing) -------------
        cid2, _ = C.create_cycle(U("ct.maker"), dict(form, name="Mid-year", effective_from="2027-07-01",
                                                     guide_min_pct="", guide_max_pct=""))
        C.generate_population(U("ct.maker"), cid2)
        C.open_cycle(U("ct.maker"), cid2)
        ids2 = {r["employee_id"]: r["id"] for r in c.execute("SELECT id, employee_id FROM hrm_comp_proposals "
                                                           "WHERE cycle_id=?", (cid2,)).fetchall()}
        C.save_proposal(U("ct.maker"), ids2[emp["CT-1"]], {"proposed_pct": "3"})
        C.save_proposal(U("ct.maker"), ids2[emp["CT-2"]], {"proposed_pct": "2"})
        check("cycle 2: sent", C.send_for_approval(U("ct.maker"), cid2) is None)
        t = task_for("ct.hrm", cid2)
        C.act(U("ct.hrm"), cid2, t["id"], "approve", "")
        t = task_for("ct.hrm", cid2)
        check("threshold: 3% skips the factory manager (straight to apply)", t and t["step_key"] == "apply"
              and task_for("ct.fm", cid2) is None, t)
        k.set_salary(c, emp["CT-1"], "basic", "6000", "2027-03-01")      # a job change since the draw
        c.commit()
        check("stale: apply refused when a salary moved since the proposal",
              C.act(U("ct.hrm"), cid2, t["id"], "approve", "") == "hrm.comp.err.stale")
        check("stale: nothing written for anyone (all or nothing)", basic_on("CT-2", "2027-07-01") == Decimal("4560"))
        check("stale: HR sees the stale row on the cycle page", C.cycle_detail(U("ct.hrm"), cid2)["n_stale"] == 1)
        check("stale: refresh refused while only the apply step is open",
              C.refresh_snapshots(U("ct.hrm"), cid2)[1] == "hrm.comp.err.state")
        check("stale: the apply step sends the cycle back to HR review",
              C.act(U("ct.hrm"), cid2, t["id"], "reject", "Salary moved") is None
              and C._cycle(c, cid2)["status"] == "in_review" and task_for("ct.hrm", cid2)["step_key"] == "hr_review")
        check("stale: refresh at HR review re-reads the salary", C.refresh_snapshots(U("ct.hrm"), cid2)[0] == 1
              and c.execute("SELECT proposed_basic FROM hrm_comp_proposals WHERE id=?",
                            (ids2[emp["CT-1"]],)).fetchone()["proposed_basic"] == "6180.00")
        t = task_for("ct.hrm", cid2)
        C.act(U("ct.hrm"), cid2, t["id"], "approve", "")
        t = task_for("ct.hrm", cid2)
        check("stale: after the refresh the cycle applies", t and t["step_key"] == "apply"
              and C.act(U("ct.hrm"), cid2, t["id"], "approve", "") is None and C._cycle(c, cid2)["status"] == "applied"
              and basic_on("CT-1", "2027-07-01") == Decimal("6180"))

        # ---- cycle 3: HR reject -> back to open; approver's own raise blocks them ---------
        cid3, _ = C.create_cycle(U("ct.maker"), dict(form, name="Correction", effective_from="2028-01-01",
                                                     guide_min_pct="", guide_max_pct=""))
        C.generate_population(U("ct.maker"), cid3)
        C.open_cycle(U("ct.maker"), cid3)
        ids3 = {r["employee_id"]: r["id"] for r in c.execute("SELECT id, employee_id FROM hrm_comp_proposals "
                                                           "WHERE cycle_id=?", (cid3,)).fetchall()}
        C.save_proposal(U("ct.maker"), ids3[emp["CT-5"]], {"proposed_pct": "12"})
        C.submit_team(U("ct.mgr"), cid3)
        C.send_for_approval(U("ct.maker"), cid3)
        t = task_for("ct.hrm", cid3)
        check("HR reject: a reason is required", C.act(U("ct.hrm"), cid3, t["id"], "reject", "") is not None)
        check("HR reject: rejected with a reason", C.act(U("ct.hrm"), cid3, t["id"], "reject", "Recheck") is None)
        c3 = C._cycle(c, cid3)
        check("HR reject: cycle back to open, instance cleared", c3["status"] == "open" and not c3["wf_instance_id"], c3)
        check("HR reject: the managers' hand-in is undone so they can revise",
              c.execute("SELECT COUNT(*) AS n FROM hrm_comp_proposals WHERE cycle_id=? AND submitted_at IS NOT NULL",
                        (cid3,)).fetchone()["n"] == 0
              and C.save_proposal(U("ct.mgr"), ids3[emp["CT-1"]], {"proposed_pct": "1"})[1] is None)
        check("HR reject: the manager is rung and has it in My Work", c.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE target_user='ct.mgr' AND ext_key LIKE ?",
            (f"hrm:comp:returned:{cid3}:%",)).fetchone()["n"] == 1
              and any(x[3] == f"/hr/comp/cycles/{cid3}" for x in C.my_work_items(U("ct.mgr"))))
        C.send_for_approval(U("ct.maker"), cid3)
        t = task_for("ct.hrm", cid3)
        C.act(U("ct.hrm"), cid3, t["id"], "approve", "")
        t = task_for("ct.fm", cid3)
        check("SoD: the FM cannot approve a cycle holding their own raise",
              t and C.act(U("ct.fm"), cid3, t["id"], "approve", "") == "hrm.comp.err.self_in_cycle", t)
        check("cancel: an in-approval cycle cannot be cancelled", C.cancel_cycle(U("ct.maker"), cid3, "x")[1]
              == "hrm.comp.err.state")

        # ---- someone resigns after the draw --------------------------------------------
        cyc = C._cycle(c, cid3)
        full = C.cycle_detail(U("ct.hrm"), cid3)["summary"]
        c.execute("INSERT INTO hrm_exits (employee_id, kind, lwd, status) VALUES (?, 'resignation', ?, 'in_progress')",
                  (emp["CT-1"], cyc["effective_from"]))
        c.commit()
        check("leaver: still counted when the last day is the effective date or later",
              emp["CT-1"] in {p["employee_id"] for p in C._live(c, cid3)})
        c.execute("UPDATE hrm_exits SET lwd=? WHERE employee_id=?",
                  ((date.fromisoformat(cyc["effective_from"]) - timedelta(days=1)).isoformat(), emp["CT-1"]))
        c.commit()
        d3 = C.cycle_detail(U("ct.hrm"), cid3)
        gone = [p for p in d3["proposals"] if p["leaving"]]
        check("leaver: out before the raise starts -> not counted in the total nor raised",
              [p["employee_id"] for p in gone] == [emp["CT-1"]] and d3["summary"]["live"] == full["live"] - 1
              and d3["summary"]["total_current"] == full["total_current"] - Decimal(gone[0]["current_basic"])
              and emp["CT-1"] not in {p["employee_id"] for p in C._live(c, cid3)}, (gone, d3["summary"]))
        check("leaver: a new draw leaves them out", emp["CT-1"] not in {r[0] for r in C.eligible(c, cyc)}
              and emp["CT-2"] in {r[0] for r in C.eligible(c, cyc)})
        check("leaver: the page says so", b"hrm.comp.cy.leaving" in cl["ct.hrm"].get(f"/hr/comp/cycles/{cid3}").data)
        c.execute("DELETE FROM hrm_exits")
        c.commit()

        # ---- cross-surface --------------------------------------------------------------
        check("search: HR finds the cycle by reference", any(x["url"] == f"/hr/comp/cycles/{cid}"
                                                            for x in C.search(U("ct.hrm"), f"cmp-{cid:05d}")))
        check("search: a plain user finds nothing", C.search(U("ct.plain"), "cmp") == [])
        for path in ("/hr/comp/cycles", f"/hr/comp/cycles/{cid}", "/hr/comp/bands", f"/hr/comp/employee/{emp['CT-1']}"):
            r = cl["ct.hrm"].get(path)
            check(f"render (HR manager): {path}", r.status_code == 200, r.status_code)
        r = cl["ct.fm"].get(f"/hr/comp/cycles/{cid3}")
        used = f"{C.cycle_detail(U('ct.hrm'), cid3)['summary']['use_pct']}%".encode()
        check("masking: the share of the budget used is an amount too (two people's % give their pay)", used != b"None%" and used not in r.data and used in cl["ct.hrm"].get(f"/hr/comp/cycles/{cid3}").data, used)
        check("render (FM): the cycle with the FM step", r.status_code == 200)
        r = cl["ct.mgr"].get("/hr/comp/cycles")
        check("render (manager): cycles list holds the cycles with reports", r.status_code == 200
              and f"CMP-{cid:05d}".encode() in r.data)
        r = cl["ct.mgr"].get("/my-work")
        check("my-work renders for the manager", r.status_code == 200)
        r = cl["ct.e1"].get("/hr/comp/me")
        check("my salary: /hr/comp/me opens my own salary of record", r.status_code == 302
              and r.headers["Location"].endswith(f"/hr/comp/employee/{emp['CT-1']}"))
        from app.hrm.comp.common import nav_hidden
        check("nav: a manager with reports gets the team entries", nav_hidden(U("ct.mgr")) == ())
        check("nav: an employee without reports does not", set(nav_hidden(U("ct.e1"))) == {"hrm_comp_team", "hrm_exp_team"})
        r = cl["ct.mgr"].get("/hr/comp/cycles")
        check("nav: the manager's sidebar links their team's merit proposals and their salary",
              b"hrm.comp.nav.team" in r.data and b"hrm.comp.nav.my_salary" in r.data)

        # ---- PostgreSQL: never bind a Python value as a boolean operand ("... OR ?") --------
        import re
        root = Path(__file__).resolve().parents[1]
        bad = [f"{p.name}:{n}" for sub in ("comp", "benefits", "expenses") for p in (root / sub).glob("*.py")
               if not p.name.startswith("tests_")
               for n, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
               if re.search(r"(?:^|\W)(?:OR|AND)\s+\?\s*\)", ln)]
        check("sql: no '(... OR ?)' boolean binds in lane F (PostgreSQL rejects them)", not bad, bad)

    print()
    print("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

"""
HR Probation Management — integration tests.

Self-contained: builds the app against a throwaway SQLite DB, seeds via init_db,
and exercises access control, the workflow, scoring, scope isolation, validation
and a regression check that existing modules still respond.

Run:  pytest tests/test_probation.py -q
(These tests do not touch the real platform DB or any network.)
"""
import os
import re
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("TC_ENV", "development")
os.environ.setdefault("TC_ADMIN_PASSWORD", "Test@1234")

# db.py seeds the super-admin from Config.ADMIN_*, and Config reads the env at
# class-body time (i.e. at import — which conftest.py already triggered before
# this module was imported). So take the credentials from Config rather than
# hardcoding them, or the admin logins here 302 whenever the harness exported a
# different TC_ADMIN_PASSWORD.
from config import Config as _Cfg   # noqa: E402
ADMIN_USER, ADMIN_PASSWORD = _Cfg.ADMIN_USER, _Cfg.ADMIN_PASSWORD


@pytest.fixture(scope="module")
def app():
    import config as cfg
    original_db_path = cfg.Config.DB_PATH
    # A Path, not a str: routes/main.py health() calls Config.DB_PATH.exists(),
    # so a str here 500s /health for every later test in the same process. Fresh
    # dir per run so a leftover locked file can't break collection either.
    cfg.Config.DB_PATH = Path(tempfile.mkdtemp(prefix="prob_pytest_")) / "platform.db"
    from app import create_app
    application = create_app()
    # a low-privilege user (role lacks prob_view; project_manager, because a
    # normal_user is procurement-only and would bounce before the check runs)
    with application.app_context():
        from app.db import get_db
        from werkzeug.security import generate_password_hash
        c = get_db()
        c.execute("INSERT INTO users (username,password_hash,full_name,role,created_at) "
                  "VALUES (?,?,?,?,datetime('now'))",
                  ("low", generate_password_hash("Low@1234"), "Low", "project_manager"))
        c.execute("INSERT INTO users (username,password_hash,full_name,role,created_at) "
                  "VALUES (?,?,?,?,datetime('now'))",
                  ("hr2", generate_password_hash("Passw0rd!hr2"), "Demo HR 2", "super_admin"))
        c.commit(); c.close()
    yield application
    # Config is process-global: leave it as we found it so the suites that run
    # after this one in the same pytest process still hit their own database.
    cfg.Config.DB_PATH = original_db_path


def _csrf(client):
    html = client.get("/login").get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


def _login(client, u, p):
    client.post("/login", data={"username": u, "password": p, "_csrf": _csrf(client), "next": "/"},
                follow_redirects=True)


def _tok(client, path="/hr/probation/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


# -------------------------------------------------------------------- access
def test_requires_login(app):
    r = app.test_client().get("/hr/probation/")
    assert r.status_code == 302  # redirect to login


def test_permission_denied_for_low_priv(app):
    c = app.test_client(); _login(c, "low", "Low@1234")
    assert c.get("/hr/probation/").status_code == 403


def test_all_pages_render_for_admin(app):
    c = app.test_client(); _login(c, ADMIN_USER, ADMIN_PASSWORD)
    for p in ["/", "/cases", "/mine", "/initiate", "/review", "/reminders",
              "/reports", "/import", "/settings"]:
        r = c.get("/hr/probation" + p)
        assert r.status_code == 200, p
        assert "Traceback" not in r.get_data(as_text=True)


def _status(app, cid):
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        try:
            return conn.execute("SELECT status FROM prob_cases WHERE id=?", (cid,)).fetchone()["status"]
        finally:
            conn.close()


# ------------------------------------------------------------------ workflow
def test_full_workflow_confirm(app):
    c = app.test_client(); _login(c, ADMIN_USER, ADMIN_PASSWORD)
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        emp = conn.execute("SELECT id FROM prob_employees WHERE employee_code='TC-1004'").fetchone()["id"]
        conn.close()
    # create case
    c.post("/hr/probation/cases/new", data={"employee_id": emp, "_csrf": _tok(c, "/hr/probation/initiate")},
           follow_redirects=True)
    lst = c.get("/hr/probation/cases").get_data(as_text=True)
    cid = re.findall(r'/hr/probation/cases/(\d+)', lst)[-1]
    # submit with full scores
    tok = _tok(c, f"/hr/probation/cases/{cid}")
    form = {f"score_{k}": "4" for k in ["productivity", "work_quality", "learning_speed",
            "resource_efficiency", "attendance", "responsiveness", "cooperation", "safety_hygiene"]}
    form.update({"_csrf": tok, "manager_comments": "Good", "final_recommendation": "confirm"})
    c.post(f"/hr/probation/cases/{cid}/submit", data=form)
    # the evaluator cannot also decide
    decide = {"decision": "approve", "final_outcome": "confirm"}
    c.post(f"/hr/probation/cases/{cid}/decide", data=dict(decide, _csrf=_tok(c, f"/hr/probation/cases/{cid}")))
    assert "Confirm Employment" not in _status(app, cid)
    # ... another HR person does; a post without a clear decision or outcome changes nothing and never confirms anyone
    from app.probation import services as svc
    h = app.test_client(); _login(h, "hr2", "Passw0rd!hr2")
    tok = _tok(h, f"/hr/probation/cases/{cid}")
    with app.app_context():
        waiting = svc.get_case_full(int(cid))["status"]
    for bad in ({}, {"decision": ""}, {"decision": "aprove", "final_outcome": "confirm"},
                {"decision": "approve", "final_outcome": "maybe"}):
        h.post(f"/hr/probation/cases/{cid}/decide", data=dict(bad, _csrf=tok))
        with h.session_transaction() as s:
            assert "Choose Approve" in s.pop("_flashes")[0][1], bad
        with app.app_context():
            assert svc.get_case_full(int(cid))["status"] == waiting, bad
    h.post(f"/hr/probation/cases/{cid}/decide", data=dict(decide, _csrf=_tok(h, f"/hr/probation/cases/{cid}")))
    assert _status(app, cid) == "approved"
    page = c.get(f"/hr/probation/cases/{cid}").get_data(as_text=True)
    assert "Approved" in page and "Confirm Employment" in page


def test_empty_submit_is_blocked(app):
    from app.probation import services as svc
    with app.app_context():
        HR = {"id": 1, "username": "admin", "full_name": "Admin", "role": "super_admin"}
        emp = svc.list_employees(HR)
        cid, _ = svc.create_case(HR, [e for e in emp if e["employee_code"] == "TC-1003"][0]["id"])
        ok, errors = svc.submit(cid, HR)
        assert not ok and len(errors) >= 9  # 8 scores + recommendation + comments


# ------------------------------------------------------------------- scoring
def test_scoring_and_thresholds(app):
    from app.probation import services as svc
    with app.app_context():
        total, pct = svc.compute_scores({k: 4 for k in
            ["productivity", "work_quality", "learning_speed", "resource_efficiency",
             "attendance", "responsiveness", "cooperation", "safety_hygiene"]})
        assert total == 32 and pct == 80.0
        assert svc.auto_recommendation(80) == "pass"
        assert svc.auto_recommendation(65) == "hr_review"
        assert svc.auto_recommendation(40) == "not_recommended"


# --------------------------------------------------------------------- scope
def test_manager_scope_isolation(app):
    """The real scope rule for a line/department manager (services.can_view_case):

        visible  =  case.department == my scope_department
                 OR case.section    == my scope_section
                 OR I am the case's named direct_manager
                 OR I am the case's named section_head

    Anything else is invisible. Named-manager access is deliberate (a manager
    evaluates the people who report to them even when payroll files them under
    another department), so the isolation half has to be proven with a case that
    names SOMEONE ELSE as both manager and section head.
    """
    from app.probation import services as svc
    with app.app_context():
        HR = {"id": 1, "username": "admin", "role": "super_admin"}
        MGR = {"id": 9, "username": "kn", "full_name": "Khaled Nasser",
               "role": "department_manager", "scope_department": "Sewing", "scope_section": None}
        everyone = svc.list_employees(HR)
        mine = svc.list_employees(MGR)
        assert len(mine) < len(everyone)
        # the manager is a manager, not HR/admin/report-viewer — otherwise the
        # scope branches below are never even reached
        assert svc.is_hr(MGR) is False and svc.is_admin(MGR) is False
        assert svc.can_report(MGR) is False

        by_code = {e["employee_code"]: e for e in everyone}

        def case_for(code):
            cid, err = svc.create_case(HR, by_code[code]["id"])
            assert cid and not err, (code, err)
            return svc.get_case_full(cid)

        # (1) in my department -> visible
        own = case_for("TC-1001")
        assert own["department"] == MGR["scope_department"]
        assert svc.can_view_case(MGR, own) is True

        # (2) another department, but I am the named direct_manager -> visible
        reports_to_me = case_for("TC-1003")
        assert reports_to_me["department"] != MGR["scope_department"]
        assert reports_to_me["direct_manager"] == MGR["full_name"]
        assert svc.can_view_case(MGR, reports_to_me) is True

        # (3) another department, I am the named section_head -> visible
        under_my_section = dict(reports_to_me, department="Finishing", section="Packing",
                                direct_manager="Mona Sabry", section_head=MGR["full_name"])
        assert svc.can_view_case(MGR, under_my_section) is True

        # (4) THE ISOLATION HALF — the assertion with the security value.
        # Another department, another named manager, another named section head:
        # this manager must NOT see the case, and it must never appear in their
        # employee list either. Do not relax this.
        theirs = case_for("TC-1002")
        assert theirs["department"] != MGR["scope_department"]
        assert theirs["section"] not in (MGR["scope_section"], MGR["scope_department"])
        assert theirs["direct_manager"] != MGR["full_name"]
        assert theirs["section_head"] != MGR["full_name"]
        assert svc.can_view_case(MGR, theirs) is False
        assert by_code["TC-1002"]["id"] not in {e["id"] for e in mine}

        # (4b) the scope_section leg, both directions: a manager scoped to a
        # SECTION (no department, name matches nobody) sees the case in that
        # section and only that one. No seed row needed — can_view_case reads
        # department/section/direct_manager/section_head and nothing else.
        SEC_MGR = dict(MGR, id=11, username="sm", full_name="Nobody At All",
                       scope_department=None, scope_section=theirs["section"])
        assert own["section"] != theirs["section"]
        assert svc.can_view_case(SEC_MGR, theirs) is True
        assert svc.can_view_case(SEC_MGR, own) is False

        # (5) a manager whose name matches nothing and whose scope matches
        # nothing sees nothing at all
        OUTSIDER = dict(MGR, id=10, username="zz", full_name="Nobody At All",
                        scope_department="Warehouse", scope_section=None)
        for case in (own, reports_to_me, under_my_section, theirs):
            assert svc.can_view_case(OUTSIDER, case) is False


# --------------------------------------------------------------- regression
def test_duties_extension_reminders_and_import(app):
    from datetime import date, timedelta
    from app.db import get_db
    from app.probation import services as svc
    with app.app_context():
        HR = {"id": 1, "username": "admin", "full_name": "Admin", "role": "super_admin"}
        day = lambda n: (date.today() + timedelta(days=n)).isoformat()
        conn = get_db()
        conn.execute("INSERT INTO prob_employees (employee_code, employee_name, department, direct_manager, active, "
                     "is_deleted, probation_end_date, user_id) VALUES ('TC-9001','Demo Own','Sewing','Demo Boss',1,0,?,777)",
                     (day(-3),))
        conn.commit()
        emp = dict(conn.execute("SELECT * FROM prob_employees WHERE employee_code='TC-9001'").fetchone())
        conn.close()
        cid, err = svc.create_case(HR, emp["id"])
        assert not err and svc.get_case_full(cid)["case_no"] == f"PC-{cid:04d}"
        own = dict(HR, id=777)
        assert svc.submit(cid, own) == (False, [("prob.err.own_case", None)])
        assert svc.save_evaluation(cid, {}, own)[1] == "prob.err.own_case"
        # overdue rings once, not every day
        assert svc.scan_reminders()["overdue"] >= 1
        assert svc.scan_reminders() == {"due": 0, "overdue": 0, "pending": 0}
        # extension: later date + reason, and the evaluation opens again
        assert svc.extend_probation(cid, HR, day(-1), "x")[1] == [("prob.err.date_later", None)]
        assert svc.extend_probation(cid, HR, day(30), " ")[1] == [("prob.err.reason_required", None)]
        assert svc.extend_probation(cid, HR, day(30), "more time")[0] is True
        assert svc.get_case_full(cid)["probation_end_date"] == day(30)
        assert svc.cancel_case(cid, HR, "")[0] is False
        assert svc.cancel_case(cid, HR, "opened by mistake")[0] is True
        assert svc.cancel_case(cid, HR, "again")[1] == [("prob.err.invalid_state", None)]
        # a partial sheet keeps what it does not mention
        svc.import_rows([{"employee_code": "TC-9001", "warnings_count": "2"}], HR)
        now = svc.get_employee(emp["id"])
        assert (now["department"], now["direct_manager"], now["warnings_count"]) == ("Sewing", "Demo Boss", 2)
        # a row the database refuses loses itself only, and the totals say what is really stored
        rep = svc.import_rows([{"employee_code": "TC-9101"}, {"employee_code": "TC-9102", "warnings_count": str(10 ** 30)},
                               {"employee_code": "TC-9103"}], HR)
        conn = get_db()
        kept = [r["employee_code"] for r in conn.execute(
            "SELECT employee_code FROM prob_employees WHERE employee_code LIKE 'TC-910%' ORDER BY employee_code")]
        conn.close()
        assert kept == ["TC-9101", "TC-9103"] and (rep["created"], rep["errors"]) == (2, 1)


def test_line_manager_evaluates_own_report_only(app):
    """The verified employee link makes the manager, not a role permission: they open and submit their own
    report's case, reach nobody else's, never see the HR-only comments; HR decides; the file records it."""
    from datetime import date, timedelta
    from app.db import get_db
    from app.probation import services as svc
    from werkzeug.security import generate_password_hash
    end = (date.today() + timedelta(days=5)).isoformat()
    with app.app_context():
        conn = get_db()
        ids = {}
        for u, role in (("lm.boss", "normal_user"), ("lm.fake", "normal_user"), ("lm.hrm", "hr_manager"),
                        ("lm.pm", "hr_personnel_manager"), ("lm.new", "normal_user")):
            conn.execute("INSERT INTO users (username,password_hash,full_name,role,is_active,created_at) VALUES (?,?,?,?,1,'x')",
                         (u, generate_password_hash("Demo@12345"), "Demo " + u, role))
            ids[u] = conn.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        emp = {}
        for code, user in (("LM-B", "lm.boss"), ("LM-F", "lm.fake"), ("LM-1", "lm.new"), ("LM-2", None)):
            conn.execute("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, probation_end_date, "
                         "user_id) VALUES (?,?,1,0,?,?)", (code, "Demo " + code, end, ids.get(user)))
            emp[code] = conn.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
            if user:
                conn.execute("UPDATE users SET employee_id=? WHERE id=?", (code, ids[user]))
        conn.execute("UPDATE users SET hrm_link_verified=1 WHERE username IN ('lm.boss','lm.new')")
        conn.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["LM-B"], emp["LM-1"]))
        conn.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["LM-F"], emp["LM-2"]))
        conn.commit()
        conn.close()
        root = {"id": 1, "username": "admin", "role": "super_admin"}
        mine, _ = svc.create_case(root, emp["LM-1"])
        other, _ = svc.create_case(root, emp["LM-2"])
        svc.add_comment(mine, root, "HR secret demo note", confidential=True)

    def sign_in(u):
        c = app.test_client()
        _login(c, u, "Demo@12345")
        return c

    boss, fake = sign_in("lm.boss"), sign_in("lm.fake")
    assert boss.get(f"/hr/probation/cases/{mine}").status_code == 200
    assert "HR secret demo note" not in boss.get(f"/hr/probation/cases/{mine}").get_data(as_text=True)
    assert boss.get(f"/hr/probation/cases/{other}").status_code in (403, 404)
    # the link of lm.fake was never verified by HR: being typed as somebody's manager opens nothing
    assert fake.get(f"/hr/probation/cases/{other}").status_code in (302, 403, 404)
    form = {f"score_{k}": "4" for k in ["productivity", "work_quality", "learning_speed", "resource_efficiency",
                                        "attendance", "responsiveness", "cooperation", "safety_hygiene"]}
    form.update(manager_comments="Good", final_recommendation="confirm", _csrf=_tok(boss, f"/hr/probation/cases/{mine}"))
    assert boss.post(f"/hr/probation/cases/{mine}/decide", data=dict(form, decision="approve", final_outcome="confirm")
                     ).status_code == 403
    boss.post(f"/hr/probation/cases/{mine}/submit", data=form)
    assert _status(app, mine) == "pending_hr_review"
    # HR personnel reads, the HR manager decides
    pm, hrm = sign_in("lm.pm"), sign_in("lm.hrm")
    assert pm.get(f"/hr/probation/cases/{mine}").status_code == 200
    assert "HR secret demo note" in hrm.get(f"/hr/probation/cases/{mine}").get_data(as_text=True)
    tok = _tok(hrm, f"/hr/probation/cases/{mine}")
    assert pm.post(f"/hr/probation/cases/{mine}/decide", data={"_csrf": _tok(pm, f"/hr/probation/cases/{mine}"),
                   "decision": "approve", "final_outcome": "confirm"}).status_code == 403
    hrm.post(f"/hr/probation/cases/{mine}/decide", data={"_csrf": tok, "decision": "approve", "final_outcome": "confirm"})
    assert _status(app, mine) == "approved"
    with app.app_context():
        conn = get_db()
        assert conn.execute("SELECT confirmed_on FROM prob_employees WHERE id=?", (emp["LM-1"],)).fetchone()["confirmed_on"]
        assert conn.execute("SELECT COUNT(*) AS n FROM hrm_employee_events WHERE employee_id=? AND kind='confirmed'",
                            (emp["LM-1"],)).fetchone()["n"] == 1
        assert conn.execute("SELECT id FROM notifications WHERE target_user='lm.new' AND title='You are confirmed in your job'"
                            ).fetchone()
        conn.close()
        # the longest probation is HR's figure: nothing is checked until they enter it
        assert svc.extend_probation(other, root, (date.today() + timedelta(days=400)).isoformat(), "demo")[0] is True


def test_every_probation_message_has_three_languages():
    import json
    root = Path(__file__).resolve().parents[1]
    src = "".join((root / f).read_text(encoding="utf-8") for f in ("app/routes/probation.py", "app/probation/services.py",
                                                                  "app/templates/probation/case_detail.html"))
    keys = set(re.findall(r"""["'](prob\.(?:err|msg|ask|form)\.[a-z0-9_]*[a-z0-9])["']""", src))
    assert len(keys) > 30
    for lang in ("en", "ar", "tr"):
        d = json.loads((root / f"app/static/i18n/{lang}.json").read_text(encoding="utf-8"))
        assert not [k for k in keys if k not in d], lang


def test_existing_modules_still_work(app):
    c = app.test_client(); _login(c, ADMIN_USER, ADMIN_PASSWORD)
    assert c.get("/").status_code == 200
    assert c.get("/factory/").status_code in (200, 308)
    assert c.get("/maintenance/").status_code in (200, 308)

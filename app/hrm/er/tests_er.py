"""HR lane G — employee relations self-test.

    python -m app.hrm.er.tests_er

Throw-away SQLite DB, synthetic data only. Covers: a disciplinary case through the workflow
(open -> notice -> hearing gate -> answer -> investigate -> decide -> appeal -> closed), every
due-process gate (no decision without notice + answer, hearing notice days, no-show too early,
the /hr/approvals bypass vetoed), separation of duties (investigator needs a written waiver; the
refusal is audited), the appeal impartiality bar, appeal outcomes on the sanction days, the
payroll penalty link BLOCKED until the rules are confirmed, IDOR on /hr/me/cases and the HR case
page, hidden internal notes, the Arabic letter PDF, a self-service grievance, labour bodies and
agreements (create + edit + supersede), and a render of every lane G ER page.
"""
import os
import re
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


def make_world(prefix):
    """App + synthetic users. Returns (app, uid, emp, client(name), q1(sql, *a), U(name))."""
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    for k in ("TC_SMTP_HOST", "SMTP_HOST", "MAIL_SERVER"):
        os.environ.pop(k, None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix=prefix), "g.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    app = create_app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    from app.db import get_db
    with app.app_context():
        c = get_db()
        emp = {}
        for code in ("G-SUP", "G-W1", "G-W2", "G-SPEC", "G-HRM"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted) "
                      "VALUES (?,?,'Demo Sewing',1,0)", (code, "Demo " + code))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        for code in ("G-W1", "G-W2"):
            c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["G-SUP"], emp[code]))
        uid = {}
        for un, role, code in (("g.spec", "hr_er_specialist", "G-SPEC"), ("g.hrm", "hr_manager", "G-HRM"),
                               ("g.fm", "factory_manager", None), ("g.w1", "normal_user", "G-W1"),
                               ("g.w2", "normal_user", "G-W2"), ("g.sup", "normal_user", "G-SUP"),
                               ("g.plain", "normal_user", None), ("g.hse", "hse_officer", None),
                               ("g.eth", "ethics_officer", None), ("g.cmpl", "compliance_officer", None),
                               ("g.aud", "hr_auditor", None), ("g.owner", "normal_user", None),
                               ("g.pers", "hr_personnel_manager", None), ("g.ta", "hr_ta_officer", None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01')", (un, "Demo " + un, role, code))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            if code:
                c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
                c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        c.commit()
        c.close()

    def client(n):
        cl = app.test_client()
        with cl.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
        return cl

    def q1(sql, *a):
        with app.app_context():
            conn = get_db()
            try:
                r = conn.execute(sql, a).fetchone()
                return dict(r) if r else None
            finally:
                conn.close()

    def U(n):
        return q1("SELECT * FROM users WHERE id=?", uid[n])

    return app, uid, emp, client, q1, U


def render_all(app, prefixes, ids, clients, label):
    """GET every route under the given blueprints: the first client must get 200/302, the rest no 5xx."""
    bad = []
    for rule in app.url_map.iter_rules():
        if "GET" not in rule.methods or not rule.endpoint.split(".")[0] in prefixes:
            continue
        if any(a not in ids for a in rule.arguments):
            continue
        url = rule.rule
        for a in rule.arguments:
            url = re.sub(r"<(?:int:)?%s>" % a, str(ids[a]), url)
        for n, (who, cl) in enumerate(clients):
            code = cl.get(url).status_code
            strict = n == 0 and "/me/" not in url           # self pages are checked with their owner
            if code >= 500 or (strict and code not in (200, 302)):
                bad.append((who, url, code))
    check(label, not bad, bad)


def run():
    app, uid, emp, client, q1, U = make_world("hrm_er_")
    D = {"_csrf": "tok"}
    spec, hrm, fm, w1, w2, plain = (client(n) for n in ("g.spec", "g.hrm", "g.fm", "g.w1", "g.w2", "g.plain"))
    with app.app_context():
        from app.hrm import workflow as wf
        from app.hrm.er import services as E
        from app.hrm.core import services as S
        from app.hrm.er import labour as L

        def case(cid):
            return q1("SELECT * FROM hrm_er_cases WHERE id=?", cid)

        def dp(c):
            from app.db import get_db
            conn = get_db()
            try:
                return E.due_process(conn, c)
            finally:
                conn.close()

        def task(cid, step, inst_col="wf_instance_id"):
            return q1("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND step_key=? AND status='open'",
                      case(cid)[inst_col], step)

        # ---- rules seeded BLOCKED ---------------------------------------------------------------
        r = E.rules()
        check("ER rules seeded as BLOCKED placeholders", r["status"] == "blocked" and r["notice_days"] == 2
              and "deduction" in r["ladder"], r)

        # ---- open a disciplinary case ---------------------------------------------------------
        rv = spec.post("/hr/er/cases/new", data=dict(D, employee_id=emp["G-W1"], case_type="disciplinary",
                                                     severity="medium", title="Demo lateness", description="INTERNAL-ONLY-NOTE"))
        cid = q1("SELECT id FROM hrm_er_cases ORDER BY id DESC LIMIT 1")["id"]
        check("specialist opens a case -> redirect to it", rv.status_code == 302 and f"/hr/er/cases/{cid}" in rv.location)
        c = case(cid)
        check("case has a ref and a running workflow", c["ref"] and c["wf_instance_id"] and c["status"] == "open", c)
        check("investigate task open for the ER role", task(cid, "investigate") is not None)
        check("nobody opens a case about themselves",
              E.open_case(U("g.spec"), {"employee_id": emp["G-SPEC"], "case_type": "investigation",
                                        "title": "x"})[1] == "hrm.er.err.self_case")
        check("highly confidential needs the sensitive-data permission",
              E.open_case(dict(U("g.spec"), role="normal_user", extra_perms='["hrm_er_view", "hrm_er_manage"]'), {"employee_id": emp["G-W2"], "case_type": "investigation", "title": "x",
                                        "confidentiality": "highly_confidential"})[1] == "hrm.er.err.forbidden")

        # ---- IDOR + hidden internal notes -----------------------------------------------------
        check("before any notice the subject cannot see the case (quiet investigation)",
              w1.get(f"/hr/me/cases/{cid}").status_code == 404 and w1.get(f"/hr/er/cases/{cid}").status_code == 404
              and "Demo lateness" not in w1.get("/hr/me/cases").get_data(as_text=True) and E.my_cases(U("g.w1")) == [])
        check("no employee-visible message before the notice",
              E.add_note(U("g.spec"), cid, {"body": "hello", "visibility": "employee"}) == "hrm.er.err.not_notified")
        check("another employee cannot open it (self view)", w2.get(f"/hr/me/cases/{cid}").status_code == 404)
        check("another employee cannot open it (HR view)", w2.get(f"/hr/er/cases/{cid}").status_code == 404)
        check("another employee cannot answer it", w2.post(f"/hr/me/cases/{cid}/respond", data=dict(D, text="x")).status_code == 404)
        check("another employee's case list stays empty", "Demo lateness" not in w2.get("/hr/me/cases").get_data(as_text=True))
        check("HR page shows the internal note to the handler", "INTERNAL-ONLY-NOTE" in spec.get(f"/hr/er/cases/{cid}").get_data(as_text=True))
        check("a plain user has no ER list", plain.get("/hr/er/cases").status_code in (302, 403))
        check("an ER auditor reads but cannot add notes",
              client("g.aud").get(f"/hr/er/cases/{cid}").status_code == 200
              and client("g.aud").post(f"/hr/er/cases/{cid}/note", data=dict(D, body="x")).status_code in (302, 403)
              and not q1("SELECT 1 AS x FROM hrm_er_notes WHERE case_id=? AND body='x'", cid))
        check("no CSRF token -> refused", spec.post(f"/hr/er/cases/{cid}/note", data={"body": "nocsrf"}).status_code in (400, 403)
              and not q1("SELECT 1 AS x FROM hrm_er_notes WHERE body='nocsrf'"))

        # ---- due-process gates -----------------------------------------------------------------
        t = task(cid, "investigate")
        spec.post(f"/hr/act/{t['id']}", data=dict(D, decision="approve"))
        check("no decision step before notice + answer (investigate approve vetoed)", task(cid, "investigate") is not None
              and case(cid)["status"] == "open")
        check("the notice needs the allegation text",
              E.record_step(U("g.spec"), cid, {"stage": "notified"}) == "hrm.er.err.allegation")
        check("hearing before the notice is refused",
              E.record_step(U("g.spec"), cid, {"stage": "hearing_scheduled", "hearing_on": "2030-01-01T10:00"})
              == "hrm.er.err.not_notified")
        spec.post(f"/hr/er/cases/{cid}/step", data=dict(D, stage="notified", body="Late on 3 days (demo)"))
        c = case(cid)
        check("notice -> awaiting the answer, deadline set", c["status"] == "awaiting_response"
              and dp(c)["response_due"])
        page = w1.get(f"/hr/me/cases/{cid}").get_data(as_text=True)
        check("after the notice the employee reads the allegation, not HR's title or internal note",
              "Late on 3 days" in page and "Demo lateness" not in page and "INTERNAL-ONLY-NOTE" not in page)
        check("the employee is sent to their own view", "/hr/me/cases/" in (w1.get(f"/hr/er/cases/{cid}").location or ""))
        check("the notice day is the Cairo day", dp(case(cid))["notified_on"] == S.today().isoformat(), dp(case(cid)))
        too_soon = S.today().isoformat() + "T10:00"
        check("hearing inside the notice period is refused",
              E.record_step(U("g.spec"), cid, {"stage": "hearing_scheduled", "hearing_on": too_soon}) == "hrm.er.err.hearing_notice")
        ok_day = (S.today() + timedelta(days=3)).isoformat() + "T10:00"
        check("hearing after the notice period is accepted",
              E.record_step(U("g.spec"), cid, {"stage": "hearing_scheduled", "hearing_on": ok_day}) is None)
        check("no-show cannot be recorded before the hearing / deadline",
              E.record_step(U("g.spec"), cid, {"stage": "responded", "outcome": "no_show"}) == "hrm.er.err.too_early")
        w1.post(f"/hr/me/cases/{cid}/respond", data=dict(D, text="I was on a demo errand"))
        c = case(cid)
        check("employee answers -> under investigation", c["status"] == "under_investigation")
        spec.post(f"/hr/er/cases/{cid}/evidence", data=dict(D, kind="document", description="Demo gate log"))
        check("evidence recorded", q1("SELECT COUNT(*) AS n FROM hrm_er_evidence WHERE case_id=?", cid)["n"] == 1)
        t = task(cid, "investigate")
        spec.post(f"/hr/act/{t['id']}", data=dict(D, decision="approve"))
        check("a scheduled hearing not yet held blocks the decision", task(cid, "investigate") is not None
              and dp(case(cid))["hearing_pending"] and not dp(case(cid))["can_decide"])
        check("hearing minutes recorded", E.record_step(U("g.spec"), cid, {"stage": "hearing",
                                                                           "body": "Heard the employee (demo)"}) is None)
        t = task(cid, "investigate")
        spec.post(f"/hr/act/{t['id']}", data=dict(D, decision="approve"))
        check("after notice + answer the case goes to decision", case(cid)["status"] == "pending_decision"
              and task(cid, "decide") is not None)

        # ---- the /hr/approvals bypass is vetoed ------------------------------------------------
        td = task(cid, "decide")
        res = wf.act(td["id"], U("g.hrm"), "approve", None)
        check("approving 'decide' from the inbox without a decision is vetoed", not res["ok"]
              and res["error"] == "hrm.er.err.no_decision" and not case(cid)["decided_at"], res)
        check("a non-holder cannot use the decision form", fm.post(f"/hr/er/cases/{cid}/decide",
              data=dict(D, outcome="caution", rationale="x")).status_code == 302 and not case(cid)["decided_at"])
        check("no outcome in days while the rules are BLOCKED (not from the form, not from a prepared draft)",
              E.decide(U("g.hrm"), cid, {"outcome": "deduction", "rationale": "Demo", "days": "2"}) == "hrm.er.err.days_blocked"
              and not case(cid)["decided_at"])

        def confirm(max_days, **over):
            return hrm.post("/hr/er/settings", data=dict(D, **{
                "er.notice_days": "2", "er.response_days": "2", "er.appeal_days": "7", "er.max_deduction_days": max_days,
                "er.rules_effective_from": ""}, ladder=list(E.SANCTIONS), **{"confirm": "1", **over}))
        confirm("5")
        check("deduction needs valid days",
              E.decide(U("g.hrm"), cid, {"outcome": "deduction", "rationale": "Demo", "days": "0"}) == "hrm.er.err.days")
        check("a sanction off the ladder is refused",
              E.decide(U("g.hrm"), cid, {"outcome": "grievance_upheld", "rationale": "Demo"}) == "hrm.er.err.decision_required")
        hrm.post(f"/hr/er/cases/{cid}/decide", data=dict(D, outcome="deduction", days="2", rationale="Three demo late days"))
        c = case(cid)
        check("HR Manager decides: deduction 2 days, appeal window open", c["status"] == "decided"
              and c["outcome_code"] == "deduction" and c["sanction_days"] in ("2", "2.000", "2.0")
              and c["appeal_deadline"] and c["decided_by"] == uid["g.hrm"], c)
        check("the decision text reaches the employee (Arabic notice)", "القرار" in w1.get(f"/hr/me/cases/{cid}").get_data(as_text=True))
        check("decision bell to the employee", q1("SELECT 1 AS x FROM notifications WHERE target_user='g.w1' AND module='hrm' "
                                                   "AND ext_key LIKE 'hrm:er:%decided%'"))
        rv = w1.get(f"/hr/me/cases/{cid}/letter.pdf")
        check("employee downloads the Arabic decision letter (PDF)", rv.status_code == 200 and rv.data[:4] == b"%PDF")
        check("another employee cannot download it", w2.get(f"/hr/me/cases/{cid}/letter.pdf").status_code == 404)
        check("the signer can no longer add internal notes", E.add_note(U("g.hrm"), cid, {"body": "late"})
              in ("hrm.er.err.signer_file", "hrm.er.err.forbidden"))
        check("closing inside the appeal window is refused",
              E.close(U("g.spec"), cid, "x") == "hrm.er.err.appeal_window")
        check("payroll link refused before the case is final",
              E.send_penalty(U("g.spec"), cid) == "hrm.er.err.not_final")
        w1.post(f"/hr/me/cases/{cid}/ack", data=D)
        check("employee acknowledges the decision", dp(case(cid))["acknowledged"])

        # ---- appeal: impartiality bar + reduced days -------------------------------------------
        w1.post(f"/hr/me/cases/{cid}/appeal", data=dict(D, grounds="Two of the days were approved errands"))
        c = case(cid)
        check("employee appeals -> appealed + appeal workflow", c["status"] == "appealed" and c["appeal_wf_instance_id"])
        check("the person who decided cannot hear the appeal",
              E.decide_appeal(U("g.hrm"), cid, {"appeal_outcome": "dismissed", "appeal_text": "x"}) == "hrm.er.err.impartial")
        check("the refusal is audited", q1("SELECT 1 AS x FROM audit_logs WHERE username='g.hrm' AND action='hrm_er_conflict_refused'"))
        check("reduced days must be below the original",
              E.decide_appeal(U("g.fm"), cid, {"appeal_outcome": "partly_upheld", "appeal_text": "x", "appeal_days": "3"})
              == "hrm.er.err.appeal_days")
        fm.post(f"/hr/er/cases/{cid}/appeal-decide", data=dict(D, appeal_outcome="partly_upheld", appeal_days="1",
                                                              appeal_text="One errand is documented"))
        c = case(cid)
        check("factory manager partly upholds: closed, 1 day in force", c["status"] == "closed" and c["appeal_outcome"] == "partly_upheld"
              and str(E.effective_days(c)) in ("1", "1.000"), c)

        # ---- payroll link stays BLOCKED until the rules are confirmed -------------------------
        confirm("6", confirm="")
        check("payroll link refused while rules are BLOCKED", E.send_penalty(U("g.spec"), cid) == "hrm.er.err.rules_blocked"
              and not case(cid)["penalty_id"])
        rv = hrm.post("/hr/er/settings", data=dict(D, **{"er.notice_days": "2", "er.response_days": "2", "er.appeal_days": "7",
                                                        "er.max_deduction_days": "5", "er.rules_effective_from": ""},
                                                  ladder=["written_warning", "deduction", "suspension"], confirm="1"))
        r = E.rules()
        check("HR confirms the rules (named, dated)", r["status"] == "confirmed" and "g.hrm" in r["confirmed_by"]
              and r["max_days"] == 5, r)
        check("a payroll refusal is passed on (no open payroll month yet)",
              E.send_penalty(U("g.spec"), cid) == "hrm.er.err.pay_no_period")
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            cx.execute("INSERT INTO hrm_pay_periods (period, status, created_by, created_at) VALUES (?, 'open', 'test', '2026-01-01')",
                       (S.today().strftime("%Y-%m"),))
            cx.commit()
            cx.close()
        spec.post(f"/hr/er/cases/{cid}/penalty", data=D)
        c = case(cid)
        pen = q1("SELECT * FROM hrm_penalty_ledger WHERE id=?", c["penalty_id"]) if c["penalty_id"] else None
        check("final days go to the payroll penalty ledger (pending its checker)", pen and pen["status"] == "pending"
              and pen["employee_id"] == emp["G-W1"] and str(pen["days"]) in ("1", "1.000"), pen)
        check("sent once only", E.send_penalty(U("g.spec"), cid) == "hrm.er.err.not_final")

        # ---- payroll's checker refuses the days: the case can be sent again ---------------------
        from app.db import get_db as _gdb
        from app.hrm.payroll import ledgers as LG
        cx = _gdb()
        ok_ = LG.decide_penalty(cx, pen["id"], "reject", U("g.fm"), "wrong month (demo)")
        cx.commit()
        cx.close()
        bl = q1("SELECT * FROM notifications WHERE target_user='g.spec' AND ext_key LIKE ?", f"hrm:pay:pen:{pen['id']}:rejected%")
        check("a rejected penalty frees the case and rings its maker with the reason",
              ok_ is None and case(cid)["penalty_id"] is None and bl and "wrong month (demo)" in bl["message"]
              and bl["link"].endswith(f"/hr/er/cases/{cid}")
              and q1("SELECT 1 AS x FROM audit_logs WHERE action='hrm_er_penalty_rejected'"), (ok_, bl))
        check("... and the days can be sent again", E.send_penalty(U("g.spec"), cid) is None and case(cid)["penalty_id"])
        hrm.post("/hr/er/settings", data=dict(D, **{"er.notice_days": "3", "er.response_days": "2", "er.appeal_days": "7",
                                                   "er.max_deduction_days": "5", "er.rules_effective_from": ""},
                                             ladder=["deduction"]))
        check("any edit puts the rules back to BLOCKED", E.rules()["status"] == "blocked")
        check("settings are HR-admin only", spec.get("/hr/er/settings").status_code in (302, 403))

        # ---- separation of duties: an investigator deciding needs a written waiver -------------
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            cx.execute("UPDATE users SET extra_perms=? WHERE username='g.hrm'", ('["hrm_er_manage"]',))
            cx.commit()
            cx.close()
        cid2, err = E.open_case(U("g.spec"), {"employee_id": emp["G-W2"], "case_type": "disciplinary", "title": "Demo 2"})
        E.add_evidence(U("g.hrm"), cid2, {"kind": "observation", "description": "seen by the manager (demo)"})
        E.record_step(U("g.spec"), cid2, {"stage": "notified", "body": "Demo allegation"})
        E.record_step(U("g.spec"), cid2, {"stage": "responded", "outcome": "refused", "body": "refused to answer"})
        check("a refusal recorded on day 0 does not open the gate inside the answer window",
              not dp(case(cid2))["can_decide"] and not wf.act(task(cid2, "investigate")["id"], U("g.spec"), "approve", None)["ok"])
        E.record_step(U("g.spec"), cid2, {"stage": "responded", "outcome": "statement", "body": "Written answer (demo)"})
        check("a statement opens the gate", dp(case(cid2))["can_decide"])
        wf.act(task(cid2, "investigate")["id"], U("g.spec"), "approve", None)
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            check("whoever signed off the investigation counts as an investigator",
                  uid["g.spec"] in E.investigators(cx, case(cid2)))
            cx.close()
        check("'NaN' days is a validation error, not a 500", E._clean_days("NaN", E.rules()) == (None, "hrm.er.err.days")
              and E._clean_days("Infinity", E.rules()) == (None, "hrm.er.err.days"))
        check("an investigator deciding without a waiver is refused",
              E.decide(U("g.hrm"), cid2, {"outcome": "caution", "rationale": "Demo"}) == "hrm.er.err.conflict")
        check("... and the refusal is audited", q1("SELECT COUNT(*) AS n FROM audit_logs WHERE username='g.hrm' AND "
                                                    "action='hrm_er_conflict_refused'")["n"] >= 2)
        confirm("5")
        check("with a written waiver it is recorded and flagged",
              E.decide(U("g.hrm"), cid2, {"outcome": "deduction", "days": "2", "rationale": "Demo",
                                          "conflict_note": "Only HR manager on site (demo)"}) == None
              and case(cid2)["conflict_note"] and q1("SELECT 1 AS x FROM audit_logs WHERE action='hrm_er_decide_conflicted'"))
        check("the waiver is shown to the employee", "مستقل" in client("g.w2").get(f"/hr/me/cases/{cid2}").get_data(as_text=True))

        # ---- a suspension names its days: days off on the roster, only the penalty is deducted -------
        cid6, _ = E.open_case(U("g.spec"), {"employee_id": emp["G-W2"], "case_type": "disciplinary", "title": "Demo 6"})
        E.record_step(U("g.spec"), cid6, {"stage": "notified", "body": "Demo allegation"})
        E.record_step(U("g.spec"), cid6, {"stage": "responded", "outcome": "statement", "body": "Written answer (demo)"})
        wf.act(task(cid6, "investigate")["id"], U("g.spec"), "approve", None)
        Z = {"outcome": "suspension", "days": "2", "rationale": "Demo suspension"}
        check("a suspension without its first day, or from a past day, is refused",
              E.decide(U("g.hrm"), cid6, Z) == "hrm.er.err.suspend_from"
              and E.decide(U("g.hrm"), cid6, dict(Z, suspend_from="2020-01-05")) == "hrm.er.err.suspend_from"
              and E.decide(U("g.hrm"), cid6, dict(Z, days="1.5", suspend_from=S.today().isoformat())) == "hrm.er.err.suspend_whole")
        hrm.post(f"/hr/er/cases/{cid6}/decide", data=dict(D, **Z, suspend_from=S.today().isoformat()))
        c = case(cid6)
        off = (c["suspend_dates"] or "").split(",")
        check("the decision keeps the two working days of the suspension and the employee reads them",
              c["status"] == "decided" and len(off) == 2 and off[0] >= S.today().isoformat()
              and off[1] in client("g.w2").get(f"/hr/me/cases/{cid6}").get_data(as_text=True), c)
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            cx.execute("UPDATE hrm_er_cases SET status='closed' WHERE id=?", (cid6,))        # the appeal window is over
            cx.commit()
            cx.close()
        hrm.post("/hr/er/settings", data=dict(D, **{"er.notice_days": "2", "er.response_days": "2", "er.appeal_days": "7",
                                                    "er.max_deduction_days": "5", "er.rules_effective_from": ""},
                                              ladder=["deduction", "suspension"], confirm="1"))
        rv = E.send_penalty(U("g.spec"), cid6)
        check("sent to payroll: the penalty is two days and both days are off on the roster", rv is None
              and str(q1("SELECT days FROM hrm_penalty_ledger WHERE id=?", case(cid6)["penalty_id"])["days"]).startswith("2")
              and q1("SELECT COUNT(*) AS n FROM hrm_roster WHERE employee_id=? AND status='off' AND source='suspension'",
                     emp["G-W2"])["n"] == 2, rv)

        # ---- the worker appeals the suspension: the days that no longer stand cost them nothing ----------
        from app.hrm.time import engine as T
        off3 = "2026-03-02,2026-03-03,2026-03-04"

        def sql(*stmts):
            cx_ = _gdb()
            for s_, *a_ in stmts:
                cx_.execute(s_, a_)
            cx_.commit()
            cx_.close()
        sql(("INSERT INTO hrm_shifts (code, name_en, start_time, end_time, break_minutes, active) VALUES ('ERDAY','ERDAY','08:00','16:00',30,1)",))
        sh = q1("SELECT id FROM hrm_shifts WHERE code='ERDAY'")["id"]

        def appeal_walk(code, outcome, days, closed, left=False):
            """Three days at home in March, then the appeal through the real pages. -> (employee, case) ids"""
            sql(("INSERT INTO prob_employees (employee_code, employee_name, department, hire_date, active, is_deleted, "
                 "employment_status) VALUES (?, 'Demo suspended', 'Demo Sewing', '2020-01-01', 1, 0, 'active')", code),)
            w = q1("SELECT id FROM prob_employees WHERE employee_code=?", code)["id"]
            for comp, amt in (("basic", "9000"), ("housing", "600"), ("insurance_wage", "3000")):
                sql(("INSERT INTO hrm_salaries (employee_id, component, amount, currency, valid_from) VALUES (?,?,?,'EGP','2020-01-01')",
                     w, comp, amt))
            for d_ in off3.split(","):
                sql(("INSERT INTO hrm_roster (employee_id, work_date, shift_id, status, source) VALUES (?,?,?,'planned','manual')", w, d_, sh))
            i, _ = E.open_case(U("g.spec"), {"employee_id": w, "case_type": "disciplinary", "title": "Demo " + code})
            E.record_step(U("g.spec"), i, {"stage": "notified", "body": "Demo allegation"})
            E.record_step(U("g.spec"), i, {"stage": "responded", "outcome": "statement", "body": "Written answer (demo)"})
            wf.act(task(i, "investigate")["id"], U("g.spec"), "approve", None)
            hrm.post(f"/hr/er/cases/{i}/decide", data=dict(D, outcome="suspension", days="3", rationale="Demo", suspend_from=S.today().isoformat()))
            sql(("UPDATE hrm_er_cases SET suspend_dates=? WHERE id=?", off3, i))
            cx_ = _gdb()
            T.build_range(cx_, "2026-03-02", "2026-03-04", [w], "test")
            cx_.commit()
            cx_.close()
            spec.post(f"/hr/er/cases/{i}/appeal", data=dict(D, grounds="Demo grounds"))
            if closed:
                sql(("INSERT INTO hrm_att_periods (period, status) VALUES ('2026-03', 'closed')",))
            if left:
                sql(("UPDATE prob_employees SET employment_status='exited' WHERE id=?", w))
            fm.post(f"/hr/er/cases/{i}/appeal-decide", data=dict(D, appeal_outcome=outcome, appeal_text="Demo", appeal_days=days))
            out = (w, i, E.send_penalty(U("g.spec"), i))
            sql(("DELETE FROM hrm_att_periods WHERE period='2026-03'",))
            return out

        def absent(w):
            return [r_["work_date"][-2:] for r_ in rows("SELECT work_date FROM hrm_att_exceptions WHERE employee_id=? AND kind='absence' "
                                                       "AND status='open' ORDER BY work_date", w)]

        def back(w):
            return [(r_["amount"], r_["category"], r_["origin_period"], r_["target_period"], r_["status"], r_["maker"])
                    for r_ in rows("SELECT * FROM hrm_pay_adjustments WHERE employee_id=?", w)]

        def rows(s_, *a_):
            cx_ = _gdb()
            try:
                return [dict(r_) for r_ in cx_.execute(s_, a_).fetchall()]
            finally:
                cx_.close()

        def pen_days(w):
            return [str(r_["days"]).split(".")[0] for r_ in rows("SELECT days FROM hrm_penalty_ledger WHERE employee_id=?", w)]
        w, i, rv = appeal_walk("G-U1", "upheld", "", False)
        check("appeal upheld, month open: no absence is left on any of the three days, no penalty, nothing to pay back",
              case(i)["appeal_outcome"] == "upheld" and absent(w) == [] and back(w) == [] and pen_days(w) == []
              and rv == "hrm.er.err.not_final", (absent(w), back(w), rv))
        w, i, rv = appeal_walk("G-U2", "partly_upheld", "1", False)
        check("partly upheld, month open: one penalty day, the other two cost nothing",
              rv is None and absent(w) == [] and back(w) == [] and pen_days(w) == ["1"], (absent(w), back(w), pen_days(w), rv))
        w, i, rv = appeal_walk("G-U3", "dismissed", "", False)
        check("dismissed, month open: three penalty days, no absence on top",
              rv is None and absent(w) == [] and back(w) == [] and pen_days(w) == ["3"], (absent(w), back(w), pen_days(w), rv))
        w, i, rv = appeal_walk("G-U4", "upheld", "", True)          # 9000 / 30 + 600 / 30 = 320 a day
        check("upheld after the month closed: the three absences come back in the next month, for payroll's checker",
              absent(w) == ["02", "03", "04"] and back(w) == [("960.00", "EARNING", "2026-03", "2026-04", "pending", "system")]
              and pen_days(w) == [] and q1("SELECT 1 AS x FROM notifications WHERE ext_key LIKE ?", f"hrm:er:{i}:suspend_back:2026-03:%"),
              (absent(w), back(w), rv))
        check("... audited without the amount", "960" not in q1("SELECT detail FROM audit_logs WHERE action='hrm_er_suspension_back' "
                                                             "ORDER BY id DESC LIMIT 1")["detail"])
        w, i, rv = appeal_walk("G-U5", "partly_upheld", "1", True)
        check("partly upheld after the close: the absence of the first day is its penalty, two days come back",
              rv == "hrm.er.err.suspend_paid" and [b_[0] for b_ in back(w)] == ["640.00"] and pen_days(w) == [], (back(w), pen_days(w), rv))
        w, i, rv = appeal_walk("G-U6", "dismissed", "", True)
        check("dismissed after the close: the absences stay, no penalty on top, nothing back",
              rv == "hrm.er.err.suspend_paid" and back(w) == [] and pen_days(w) == [], (back(w), pen_days(w), rv))
        w, i, rv = appeal_walk("G-U7", "upheld", "", True, left=True)
        check("upheld for somebody who left: no adjustment no salary would pay, payroll is told instead",
              back(w) == [] and q1("SELECT 1 AS x FROM notifications WHERE title='Suspension days to pay back' AND ext_key LIKE ?",
                                   f"hrm:er:{i}:suspend_back:%"), back(w))

        # ---- payroll link: the confirmed cap is re-checked; after the cut-off the next open month -----
        nxt = (S.today().replace(day=1) + timedelta(days=32)).strftime("%Y-%m")
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            cx.execute("UPDATE hrm_er_cases SET status='closed' WHERE id=?", (cid2,))
            cx.commit()
            cx.close()
        settings = {"er.notice_days": "2", "er.response_days": "2", "er.appeal_days": "7", "er.rules_effective_from": ""}
        hrm.post("/hr/er/settings", data=dict(D, **settings, **{"er.max_deduction_days": "1"},
                                              ladder=["written_warning", "deduction"], confirm="1"))
        check("days above a cap confirmed after the decision never reach payroll",
              E.rules()["status"] == "confirmed" and E.send_penalty(U("g.spec"), cid2) == "hrm.er.err.days")
        hrm.post("/hr/er/settings", data=dict(D, **settings, **{"er.max_deduction_days": "5"},
                                              ladder=["written_warning", "deduction"], confirm="1"))
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            cx.execute("UPDATE hrm_pay_periods SET cutoff_date='2000-01-01' WHERE period=?", (S.today().strftime("%Y-%m"),))
            cx.execute("INSERT INTO hrm_pay_periods (period, status, created_by, created_at) VALUES (?, 'open', 'test', "
                       "'2026-01-01')", (nxt,))
            cx.commit()
            cx.close()
        check("after this month's cut-off the days go to the next open month",
              E.send_penalty(U("g.spec"), cid2) is None and case(cid2)["penalty_period"] == nxt, case(cid2))

        # ---- 'no case to answer' closes with no action -----------------------------------------
        cid3, _ = E.open_case(U("g.spec"), {"employee_id": emp["G-W2"], "case_type": "investigation", "title": "Demo 3"})
        spec.post(f"/hr/act/{task(cid3, 'investigate')['id']}", data=dict(D, decision="reject", reason="No evidence (demo)"))
        c = case(cid3)
        check("investigation rejected -> closed, no action", c["status"] == "closed" and c["outcome_code"] == "no_action", c)
        check("... and the un-notified subject is told nothing", not q1("SELECT 1 AS x FROM hrm_er_notes WHERE case_id=? AND "
                                                                         "visibility='employee'", cid3))

        # ---- the case's own subject never moves it (also from /hr/approvals) ------------------------
        cid5, err = E.open_case(U("g.hrm"), {"employee_id": emp["G-SPEC"], "case_type": "disciplinary",
                                             "title": "Covert: demo fraud"})
        t5 = task(cid5, "investigate")
        check("the subject (an ER specialist) cannot close their own case", err is None and
              wf.act(t5["id"], U("g.spec"), "reject", "nothing here")["error"] in ("self_approval", "hrm.er.err.not_found")
              and t5["id"] not in {t["id"] for t in wf.pending_for(U("g.spec"))}
              and case(cid5)["status"] == "open")
        check("... nor see it in /hr/approvals, the list, the queue or search",
              not any(x["subject_id"] == cid5 for x in E.visible_tasks(U("g.spec"), wf.pending_for(U("g.spec"))))
              and f"/hr/er/cases/{cid5}" not in spec.get("/hr/approvals").get_data(as_text=True)
              and not any(r_["id"] == cid5 for r_ in E.listing(U("g.spec"), {}))
              and not any(r_["id"] == cid5 for r_ in E.queue(U("g.spec"))["unassigned"])
              and E.search(U("g.spec"), "covert") == [] and spec.get(f"/hr/er/cases/{cid5}").status_code == 404)
        check("... nor be assigned it", E.assign(U("g.hrm"), cid5, uid["g.spec"]) == "hrm.er.err.bad_owner")
        check("a handler sees the ER step in /hr/approvals, opening on the case page",
              f"/hr/er/cases/{cid5}" in hrm.get("/hr/approvals").get_data(as_text=True))
        with app.app_context():
            from app.db import get_db
            cx = get_db()
            cx.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, created_at) "
                       "VALUES ('g.claim', 'x', 'Demo claim', 'hr_er_specialist', 1, 'G-W2', '2026-01-01')")
            cx.commit()
            claim = dict(cx.execute("SELECT * FROM users WHERE username='g.claim'").fetchone())
            check("a self-typed (unverified) employee code removes handler rights on that employee's case",
                  E.level(cx, claim, case(cid2)) is None and E.level(cx, claim, case(cid)) == "handler")
            cx.close()
        check("... and that user cannot open a case on 'themselves'",
              E.open_case(claim, {"employee_id": emp["G-W2"], "case_type": "general", "title": "x"})[1] == "hrm.er.err.self_case")

        # ---- the decision gate follows the latest notice -----------------------------------------
        cid4, _ = E.open_case(U("g.spec"), {"employee_id": emp["G-W1"], "case_type": "disciplinary", "title": "Demo 4"})
        E.record_step(U("g.spec"), cid4, {"stage": "notified", "body": "Demo allegation 4"})
        w1.post(f"/hr/me/cases/{cid4}/respond", data=dict(D, text="Demo answer 4"))
        wf.act(task(cid4, "investigate")["id"], U("g.spec"), "approve", None)
        check("answered -> pending decision", case(cid4)["status"] == "pending_decision")
        E.record_step(U("g.spec"), cid4, {"stage": "notified", "body": "Amended allegation (demo)"})
        check("an amended notice reopens the answer window and closes the gate",
              case(cid4)["status"] == "awaiting_response" and not dp(case(cid4))["can_decide"]
              and E.decide(U("g.hrm"), cid4, {"outcome": "caution", "rationale": "x"}) in ("hrm.er.err.due_process",)
              and not case(cid4)["decided_at"])
        check("the worker can answer the amended notice", w1.post(f"/hr/me/cases/{cid4}/respond",
              data=dict(D, text="Answer to the amendment")).status_code == 302 and dp(case(cid4))["can_decide"])

        # ---- a highly confidential appeal is heard by the factory manager (no deadlock) ---------
        cid6, _ = E.open_case(U("g.spec"), {"employee_id": emp["G-W1"], "case_type": "disciplinary", "title": "Demo HC",
                                            "confidentiality": "highly_confidential"})
        E.record_step(U("g.spec"), cid6, {"stage": "notified", "body": "Demo HC allegation"})
        w1.post(f"/hr/me/cases/{cid6}/respond", data=dict(D, text="Demo HC answer"))
        wf.act(task(cid6, "investigate")["id"], U("g.spec"), "approve", None)
        hrm_np = dict(U("g.hrm"), extra_perms="[]")
        E.decide(hrm_np, cid6, {"outcome": "caution", "rationale": "Demo HC decision"})
        check("the factory manager cannot open a highly confidential case before an appeal",
              case(cid6)["status"] == "decided" and fm.get(f"/hr/er/cases/{cid6}").status_code == 404)
        w1.post(f"/hr/me/cases/{cid6}/appeal", data=dict(D, grounds="Demo HC grounds"))
        check("... but hears its appeal once it is theirs to hear",
              fm.get(f"/hr/er/cases/{cid6}").status_code == 200
              and E.decide_appeal(U("g.fm"), cid6, {"appeal_outcome": "dismissed", "appeal_text": "Demo"}) is None
              and case(cid6)["status"] == "closed", case(cid6))

        # ---- held-back increment / bonus, dismissal referral -------------------------------------
        def decided(who_, cl, data):
            n, _ = E.open_case(U("g.spec"), {"employee_id": emp[who_], "case_type": "disciplinary", "title": "Demo after"})
            E.record_step(U("g.spec"), n, {"stage": "notified", "body": "Demo allegation"})
            cl.post(f"/hr/me/cases/{n}/respond", data=dict(D, text="Demo answer"))
            wf.act(task(n, "investigate")["id"], U("g.spec"), "approve", None)
            return n, E.decide(hrm_np, n, dict(data, rationale="Demo"))

        def ended(n):                                     # the appeal window passes
            cx_ = _gdb()
            cx_.execute("UPDATE hrm_er_cases SET appeal_deadline='2000-01-01' WHERE id=?", (n,))
            cx_.commit()
            cx_.close()
            E.sweep()
            return case(n)["status"] == "closed"

        def holds():
            cx_ = _gdb()
            try:
                return E.raise_holds(cx_, set(emp.values()))
            finally:
                cx_.close()
        until = (S.today() + timedelta(days=90)).isoformat()
        confirm("5")
        cid7, e7 = decided("G-W1", w1, {"outcome": "increment_postponed"})
        check("holding back an increment needs an end date", e7 == "hrm.er.err.hold_until"
              and E.decide(hrm_np, cid7, {"outcome": "increment_postponed", "rationale": "Demo",
                                          "hold_until": S.today().isoformat()}) == "hrm.er.err.hold_until")
        e7 = E.decide(hrm_np, cid7, {"outcome": "increment_postponed", "rationale": "Demo", "hold_until": until})
        check("... then it is stored and told to the employee", e7 is None and case(cid7)["hold_until"] == until
              and until in w1.get(f"/hr/me/cases/{cid7}").get_data(as_text=True), (e7, case(cid7)))
        check("the hold warns nobody before the decision is final", holds() == {})
        check("... and warns whoever raises the pay once it is", ended(cid7) and holds() == {emp["G-W1"]: until}
              and until in client("g.pers").get(f"/hr/changes/new?employee_id={emp['G-W1']}").get_data(as_text=True)
              and until not in client("g.pers").get(f"/hr/changes/new?employee_id={emp['G-W2']}").get_data(as_text=True))
        cid8, e8 = decided("G-W2", w2, {"outcome": "dismissal_referral"})
        bell8 = ("SELECT * FROM notifications WHERE target_user=? AND ext_key LIKE ?")
        check("a dismissal referral rings nobody while it can be appealed", e8 is None
              and not q1(bell8, "g.pers", f"hrm:er:{cid8}:dismissal%"))
        done8 = ended(cid8)
        b8 = q1(bell8, "g.pers", f"hrm:er:{cid8}:dismissal%")
        check("a final one rings HR with a link that opens the exit for that employee", done8 and b8
              and b8["link"].endswith(f"/hr/exits/new?employee_id={emp['G-W2']}")
              and not q1(bell8, "g.w2", f"hrm:er:{cid8}:dismissal%")
              and client("g.pers").get(f"/hr/exits/new?employee_id={emp['G-W2']}").status_code == 200, b8)
        check("... also when the employee is an HR account: never told in advance",
              "g.spec" in (lambda cx_: (E._subject_accounts(cx_, emp["G-SPEC"]), cx_.close())[0])(_gdb()))

        # ---- a supervisor reports a violation ------------------------------------------------------
        sup = client("g.sup")
        vio = dict(D, title="Demo unsafe forklift use", description="Demo: seen on the line")
        check("the form opens for a direct report only",
              sup.get(f"/hr/team/{emp['G-W1']}/violation").status_code == 200
              and sup.get(f"/hr/team/{emp['G-SPEC']}/violation").status_code == 404
              and sup.get(f"/hr/team/{emp['G-SUP']}/violation").status_code == 404
              and w2.get(f"/hr/team/{emp['G-W1']}/violation").status_code == 404)
        w2.post(f"/hr/team/{emp['G-W1']}/violation", data=vio)
        check("somebody who is not the manager cannot file one",
              not q1("SELECT 1 AS x FROM hrm_er_cases WHERE title='Demo unsafe forklift use'"))
        rv = sup.post(f"/hr/team/{emp['G-W1']}/violation", data=vio)
        v = q1("SELECT * FROM hrm_er_cases WHERE title='Demo unsafe forklift use'")
        check("a manager's report is a disciplinary case with a workflow and the manager as reporter",
              rv.status_code == 302 and v and v["case_type"] == "disciplinary" and v["wf_instance_id"]
              and v["raised_by_employee_id"] == emp["G-SUP"] and v["owner_user_id"] is None and not v["decided_at"], v)
        check("... ER is told, the subject is not, and the manager gets no case page",
              q1("SELECT 1 AS x FROM notifications WHERE target_user='g.spec' AND ext_key LIKE ?", f"hrm:er:{v['id']}:new%")
              and not q1("SELECT 1 AS x FROM notifications WHERE target_user='g.w1' AND ext_key LIKE ?", f"hrm:er:{v['id']}:%")
              and sup.get(f"/hr/er/cases/{v['id']}").status_code in (302, 403, 404)
              and sup.get(f"/hr/me/cases/{v['id']}").status_code == 404
              and not any(x["subject_type"] == "er_case" for x in S.my_requests(U("g.sup")))
              and w1.get(f"/hr/me/cases/{v['id']}").status_code == 404)
        check("the team page offers it", f"/hr/team/{emp['G-W1']}/violation" in sup.get("/hr/team").get_data(as_text=True))

        # ---- evidence files -------------------------------------------------------------------------
        import io as _io
        PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40
        ev = f"/hr/er/cases/{v['id']}/evidence"
        spec.post(ev, data=dict(D, kind="photo" if "photo" in E.EVIDENCE_KINDS else "document", description="Demo photo",
                                file=(_io.BytesIO(PNG), "demo.png")), content_type="multipart/form-data")
        f_ = q1("SELECT * FROM hrm_er_evidence WHERE case_id=? AND file_name='demo.png'", v["id"])
        url = f"{ev}/{f_['id']}/file" if f_ else ""
        rv = spec.get(url)
        check("a handler attaches a photo and opens it; the opening is audited", f_ and rv.status_code == 200 and rv.data == PNG
              and q1("SELECT 1 AS x FROM audit_logs WHERE action='hrm_er_evidence_open' AND username='g.spec'"), rv.status_code)
        check("... nobody else opens it: subject, reporter, another case's address",
              w1.get(url).status_code in (302, 403, 404) and sup.get(url).status_code in (302, 403, 404)
              and spec.get(f"/hr/er/cases/{cid}/evidence/{f_['id']}/file").status_code == 404)
        spec.post(ev, data=dict(D, kind="document", description="Demo script", file=(_io.BytesIO(b"<html>x"), "demo.png")),
                  content_type="multipart/form-data")
        check("a file that is not what its name says is refused with the whole entry",
              not q1("SELECT 1 AS x FROM hrm_er_evidence WHERE description='Demo script'"))

        # ---- self-service grievance -----------------------------------------------------------
        rv = w2.post("/hr/me/cases", data=dict(D, title="Demo shift grievance", description="Demo text"))
        g = q1("SELECT * FROM hrm_er_cases WHERE title='Demo shift grievance'")
        check("employee raises a grievance (own complaint, no due process)", g and g["case_type"] == "grievance"
              and g["raised_by_employee_id"] == emp["G-W2"] and not E.needs_due_process(g))
        check("grievance bell to ER handlers", q1("SELECT 1 AS x FROM notifications WHERE target_user='g.spec' AND ext_key LIKE ?",
                                                    f"hrm:er:{g['id']}:new%"))
        check("an unlinked user has no case list", "not linked" in plain.get("/hr/me/cases").get_data(as_text=True).lower()
              or plain.get("/hr/me/cases").status_code == 200)
        check("queue lists the grievance as unassigned", any(x["id"] == g["id"] for x in E.queue(U("g.spec"))["unassigned"]))
        spec.post(f"/hr/er/cases/{g['id']}/assign", data=dict(D, owner_user_id=uid["g.spec"]))
        check("assign to an ER handler", case(g["id"])["owner_user_id"] == uid["g.spec"])
        check("cannot assign to someone without ER rights", E.assign(U("g.spec"), g["id"], uid["g.plain"]) == "hrm.er.err.bad_owner")
        w1.post("/hr/me/cases", data=dict(D, title="Demo canteen grievance", description="Demo text 2"))
        g2 = q1("SELECT * FROM hrm_er_cases WHERE title='Demo canteen grievance'")
        spec.post(f"/hr/act/{task(g2['id'], 'investigate')['id']}", data=dict(D, decision="reject", reason="Not an HR matter (demo)"))
        c = case(g2["id"])
        check("a grievance closed at investigation is 'not upheld', and the worker is told why",
              c["status"] == "closed" and c["outcome_code"] == "grievance_not_upheld"
              and "Not an HR matter (demo)" in w1.get(f"/hr/me/cases/{g2['id']}").get_data(as_text=True)
              and q1("SELECT 1 AS x FROM notifications WHERE target_user='g.w1' AND ext_key LIKE ?", f"hrm:er:{g2['id']}:closed%"), c)

        # ---- cross-surface ---------------------------------------------------------------------
        check("search finds the case for HR", any(r_["name"].startswith(c["ref"]) for r_ in E.search(U("g.spec"), c["ref"].lower())))
        check("search finds nothing for a plain user", E.search(U("g.plain"), "er-") == [])
        check("my-work: the worker with an undecided notice", isinstance(E.work_items(U("g.w1")), list))
        mw = spec.get("/my-work").get_data(as_text=True)
        check("/my-work renders the lane G panel", "hrm.er.mw.title" in mw)
        check("hub shows the relations card live", "/hr/er/queue" in spec.get("/hr/").get_data(as_text=True))
        check("sidebar has the ER desk for HR", "/hr/er/queue" in spec.get("/hr/er/cases").get_data(as_text=True))
        check("sweep runs", isinstance(E.sweep(), (int, type(None))))

        # ---- labour relations ------------------------------------------------------------------
        rv = spec.post("/hr/labour", data=dict(D, name="Demo Factory Union", kind="trade_union", members_count="120"))
        bid = q1("SELECT id FROM hrm_labour_bodies WHERE name='Demo Factory Union'")["id"]
        spec.post(f"/hr/labour/{bid}", data=dict(D, name="Demo Factory Union", kind="trade_union", members_count="130", active="1"))
        check("labour body created and edited", q1("SELECT members_count FROM hrm_labour_bodies WHERE id=?", bid)["members_count"] == 130)
        spec.post(f"/hr/labour/{bid}/agreements", data=dict(D, reference="CBA-1", effective_from="2026-01-01"))
        spec.post(f"/hr/labour/{bid}/agreements", data=dict(D, reference="CBA-2", effective_from="2026-07-01"))
        a1 = q1("SELECT * FROM hrm_labour_agreements WHERE reference='CBA-1'")
        check("a new agreement ends the old one the day before (superseded is read from the dates)",
              a1["effective_to"] == "2026-06-30" and not next(a for a in L.body(U("g.spec"), bid)["agreements"]
                                                              if a["reference"] == "CBA-1")["in_force"], a1)
        future = (S.today() + timedelta(days=40)).isoformat()
        spec.post(f"/hr/labour/{bid}/agreements", data=dict(D, reference="CBA-3", effective_from=future))
        ag = {a["reference"]: a for a in L.body(U("g.w1"), bid)["agreements"]}
        check("a future agreement leaves the current one in force and visible to employees",
              ag.get("CBA-2", {}).get("in_force") and "CBA-3" in ag and not ag["CBA-3"]["in_force"], ag)
        a2 = q1("SELECT id FROM hrm_labour_agreements WHERE reference='CBA-2'")["id"]
        spec.post(f"/hr/labour/{bid}/agreements/{a2}", data=dict(D, reference="CBA-2", title="Demo wage terms",
                                                                 effective_from="2026-07-01"))
        check("agreement edited", q1("SELECT title FROM hrm_labour_agreements WHERE id=?", a2)["title"] == "Demo wage terms")
        spec.post(f"/hr/labour/{bid}/consultations", data=dict(D, met_on="2026-11-01", topic="Demo shift pattern"))
        con = q1("SELECT id FROM hrm_labour_consults WHERE body_id=?", bid)["id"]
        page = w1.get(f"/hr/labour/{bid}").get_data(as_text=True)
        check("employees see the active agreement but not consultations", "CBA-2" in page and "CBA-1" not in page
              and "Demo shift pattern" not in page)
        check("employees cannot edit labour bodies", w1.post(f"/hr/labour/{bid}", data=dict(D, name="x", kind="other")).status_code
              in (302, 403) and q1("SELECT name FROM hrm_labour_bodies WHERE id=?", bid)["name"] == "Demo Factory Union")
        check("a user without HR or self-service cannot see labour", plain.get("/hr/labour").status_code == 403)

        # ---- every page renders -----------------------------------------------------------------
        ids = {"cid": cid, "bid": bid, "aid": a2, "con_id": con}
        render_all(app, ("hrm_er",), ids, [("hrm", hrm), ("spec", spec), ("w1", w1), ("plain", plain)],
                   "every ER / labour page renders (HR manager all, others no 5xx)")
        check("employee self pages render", all(w1.get(u).status_code == 200 for u in ("/hr/me/cases", f"/hr/me/cases/{cid}")))
        check("Arabic render of the case page", hrm.get(f"/hr/er/cases/{cid}?lang=ar").status_code == 200)
        import json as _jk
        _d = [_jk.loads((ROOT / "app/static/i18n" / f"{l}.json").read_text(encoding="utf-8")) for l in ("en", "ar", "tr")]
        _keys = set()
        for _cid in range(1, q1("SELECT MAX(id) AS n FROM hrm_er_cases")["n"] + 1):
            _keys |= set(re.findall(r'data-i18n="(hrm\.er\.step\.[^"]+)"',
                                    hrm.get(f"/hr/er/cases/{_cid}").get_data(as_text=True)))
        check("every workflow step on every case page is translated, the closing 'end' too (QA crawl)",
              "hrm.er.step.end" in _keys and all(k in d for k in _keys for d in _d),
              sorted(k for k in _keys if any(k not in d for d in _d)))

        # ---- old ethics grants on saved role rows: dropped only while the row is the old default ----
        import json as _j
        from app.db import get_db
        from app.hrm.er import schema as ERS
        from app.security import ROLES
        conn = get_db()
        old_spec = list(ROLES["hr_er_specialist"]["perms"]) + ["hrm_ethics_view", "hrm_ethics_manage"]
        custom_mgr = list(ROLES["hr_manager"]["perms"]) + ["hrm_ethics_view", "proc_view"]   # admin-edited
        for k, p in (("hr_er_specialist", old_spec), ("hr_manager", custom_mgr)):
            conn.execute("DELETE FROM custom_roles WHERE role_key=?", (k,))
            conn.execute("INSERT INTO custom_roles (role_key, label, perms_json, is_builtin) VALUES (?,?,?,1)",
                         (k, k, _j.dumps(p)))
        conn.commit()
        n1, n2 = ERS.drop_old_ethics_defaults(conn), ERS.drop_old_ethics_defaults(conn)
        spec_row = _j.loads(q1("SELECT perms_json FROM custom_roles WHERE role_key='hr_er_specialist'")["perms_json"])
        mgr_row = _j.loads(q1("SELECT perms_json FROM custom_roles WHERE role_key='hr_manager'")["perms_json"])
        check("migration: the old-default specialist row loses the ethics grants, once (idempotent)",
              n1 == 1 and n2 == 0 and not {"hrm_ethics_view", "hrm_ethics_manage"} & set(spec_row)
              and set(spec_row) == set(ROLES["hr_er_specialist"]["perms"]), (n1, n2))
        check("migration: an admin-customised HR manager row is untouched", mgr_row == custom_mgr)
        conn.execute("DELETE FROM custom_roles WHERE role_key IN ('hr_er_specialist','hr_manager')")
        conn.commit()
        conn.close()
        from app.security import refresh_db_roles
        refresh_db_roles()

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

"""HR lane H — communication & engagement self-test.

    python -m app.hrm.engage.tests_engage

Throw-away SQLite DB, synthetic data only. Covers: schema idempotency; campaigns (approval
with separation of duties, send-back to draft, schedule -> publish_due, audience snapshot,
read receipts, RSVP, IDOR); policies (create, version, approval, supersede, acknowledgement
bound to the version, once-a-day reminders, PDF gate + file IDOR, retire, audited CSV
gated by hrm_data_export); surveys (builder validation, launch refused under the privacy
threshold, anonymous rows with no employee and no time, answer once, results withheld
under the threshold, small-group suppression incl. the secondary rule, identified mode);
emergency (send gate, safe / help, help bell, supervisor roll-call, remind, close);
anniversaries (incl. 29 Feb); HR notifications page; /my-work items; search; 403s and
CSRF; a render of every page; and the i18n key check for every template key.
"""
import json
import os
import re
import sys
import tempfile
from datetime import date, timedelta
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_eng_"), "e.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def i18n_check():
    base = ROOT / "app" / "static" / "i18n"
    d = {lg: json.loads((base / f"{lg}.json").read_text(encoding="utf-8")) for lg in ("en", "ar", "tr")}
    check("i18n: identical key sets en/ar/tr", set(d["en"]) == set(d["ar"]) == set(d["tr"]))
    for lg in ("en", "ar", "tr"):
        raw = (base / f"{lg}.json").read_bytes()
        check(f"i18n: {lg}.json stays CRLF", raw.count(b"\n") == raw.count(b"\r\n"))
    used = set()
    for f in (ROOT / "app" / "templates" / "hrm" / "engage").glob("*.html"):
        used |= set(re.findall(r'data-i18n="(hrm\.eng\.[A-Za-z0-9_.]+)"', f.read_text(encoding="utf-8")))
        used |= set(re.findall(r"tcT\('(hrm\.eng\.[A-Za-z0-9_.]+)'\)", f.read_text(encoding="utf-8")))
    for f in (ROOT / "app" / "hrm" / "engage").glob("*.py"):
        used |= {k for k in re.findall(r'"(hrm\.eng\.[A-Za-z0-9_.]+)"', f.read_text(encoding="utf-8"))
                 if not k.endswith(".")}
    missing = sorted(k for k in used if any(k not in d[lg] for lg in d))
    check(f"i18n: every literal hrm.eng key used is translated ({len(used)})", not missing, missing[:10])
    eng = [k for k in d["en"] if k.startswith("hrm.eng.")]
    no_ar = [k for k in eng if not re.search(r"[؀-ۿ]", d["ar"][k])]
    check("i18n: Arabic strings are Arabic", not no_ar, no_ar[:5])
    same_tr = [k for k in eng if d["tr"][k] == d["en"][k] and len(d["en"][k]) > 3]
    check("i18n: Turkish strings are not English copies", not same_tr, same_tr[:5])
    ph = [k for k in eng if sorted(re.findall(r"\{\w+\}", d["en"][k])) != sorted(re.findall(r"\{\w+\}", d["ar"][k]))
          or sorted(re.findall(r"\{\w+\}", d["en"][k])) != sorted(re.findall(r"\{\w+\}", d["tr"][k]))]
    check("i18n: placeholders match across languages", not ph, ph[:5])
    for k in ("hrm.proc.p9_campaign", "hrm.proc.p9_policy"):
        check(f"i18n: approvals inbox label {k}", all(k in d[lg] for lg in d))


def run():
    app = _app()
    from flask import g
    from werkzeug.datastructures import MultiDict
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from app.db import get_db
        from app.hrm import workflow as wf
        from app.hrm.engage import schema as SCH
        from app.hrm.engage import services as E
        from app.hrm.engage import surveys as SV

        c = get_db()
        SCH.create_and_seed(c)
        SCH.create_and_seed(c)                                        # idempotent
        check("schema: create twice is harmless", c.execute("SELECT COUNT(*) AS n FROM hrm_settings WHERE "
                                                            "key='eng.min_group_size'").fetchone()["n"] == 1)
        dept = {}
        for code, name in (("ENG-D1", "Demo Cutting"), ("ENG-D2", "Demo Sewing"), ("ENG-D3", "Demo Lab")):
            dept[code] = c.execute("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) "
                                   "VALUES (?,?,?,?,1)", (code, name, "قسم " + name, name + " TR")).lastrowid
        loc = c.execute("INSERT INTO hrm_locations (code, name_en, active) VALUES ('ENG-L1','Demo Plant',1)").lastrowid
        emp, uid = {}, {}
        plan = [("e%d" % i, "ENG-D1") for i in range(1, 8)] + [("s%d" % i, "ENG-D2") for i in range(1, 7)] + \
               [("l1", "ENG-D3"), ("l2", "ENG-D3"), ("nouser", "ENG-D2")]
        for code, d in plan:
            emp[code] = c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, "
                                  "location_id, active, is_deleted) VALUES (?,?,?,?,?,1,0)",
                                  ("ENG-" + code.upper(), "Demo " + code, d, dept[d], loc)).lastrowid
        for un, role in (("hrm1", "hr_manager"), ("hrm2", "hr_manager"), ("er", "hr_er_specialist"),
                         ("trn", "hr_training"), ("fm", "factory_manager"), ("plain", "normal_user")) + \
                tuple((code, "normal_user") for code, _ in plan if code != "nouser"):
            uid[un] = c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                                "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", ("eng." + un, "Demo " + un, role)).lastrowid
        for code, _ in plan:
            if code != "nouser":
                c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[code], emp[code]))
                c.execute("UPDATE users SET hrm_link_verified=1, employee_id=? WHERE id=?",
                          ("ENG-" + code.upper(), uid[code]))
        c.commit()
        c.close()

        def U(n):
            conn = get_db()
            try:
                return dict(conn.execute("SELECT * FROM users WHERE id=?", (uid[n],)).fetchone())
            finally:
                conn.close()

        def q1(sql, args=()):
            conn = get_db()
            try:
                r = conn.execute(sql, args).fetchone()
                return dict(r) if r else None
            finally:
                conn.close()

        def n_of(sql, args=()):
            return q1(sql, args)["n"]

        def cli(n):
            cl = app.test_client()
            with cl.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
            return cl

        def post(cl, url, data=None, **kw):
            d = {"_csrf": "tok"}
            d.update(data or {})
            return cl.post(url, data=d, **kw)

        def task_of(inst_id, who):
            return [t for t in wf.pending_for(U(who)) if t["instance_id"] == inst_id]

        H1, H2 = cli("hrm1"), cli("hrm2")
        today = E.today()

        # ================================================================ campaigns
        r = post(H1, "/hr/campaigns/new", {"campaign_type": "announcement", "title_en": "Demo canteen hours",
                                           "title_ar": "مواعيد المقصف", "body_en": "New hours from Sunday.",
                                           "aud_scope": "departments", "aud_departments": str(dept["ENG-D1"])})
        check("campaign: create -> redirect", r.status_code == 302, r.status_code)
        cid = q1("SELECT id FROM hrm_campaigns ORDER BY id DESC")["id"]
        check("campaign: saved as draft", q1("SELECT status FROM hrm_campaigns WHERE id=?", (cid,))["status"] == "draft")
        check("campaign: bad audience refused", not E.campaign_save(MultiDict({"campaign_type": "news", "title_en": "x",
                                                                               "body_en": "y", "aud_scope": "departments"}),
                                                                    U("hrm1"))[0])
        post(H1, f"/hr/campaigns/{cid}/submit")
        c0 = q1("SELECT * FROM hrm_campaigns WHERE id=?", (cid,))
        check("campaign: submit -> pending_approval + workflow", c0["status"] == "pending_approval" and c0["wf_instance_id"])
        mine = task_of(c0["wf_instance_id"], "hrm1")
        if mine:
            res = wf.act(mine[0]["id"], U("hrm1"), "approve", "")
            check("campaign: author cannot approve (SoD)", not res["ok"], res)
        else:
            check("campaign: author has no approval task (SoD)", True)
        t2 = task_of(c0["wf_instance_id"], "hrm2")
        check("campaign: other HR manager has the task", len(t2) == 1)
        post(H2, f"/hr/campaigns/{cid}/decide", {"task_id": t2[0]["id"], "decision": "reject", "reason": "Fix the times"})
        c0 = q1("SELECT * FROM hrm_campaigns WHERE id=?", (cid,))
        check("campaign: reject -> back to draft with reason", c0["status"] == "draft" and c0["reject_reason"] == "Fix the times")
        post(H1, f"/hr/campaigns/{cid}/submit")
        c0 = q1("SELECT * FROM hrm_campaigns WHERE id=?", (cid,))
        t2 = task_of(c0["wf_instance_id"], "hrm2")
        post(H2, f"/hr/campaigns/{cid}/decide", {"task_id": t2[0]["id"], "decision": "approve"})
        c0 = q1("SELECT * FROM hrm_campaigns WHERE id=?", (cid,))
        check("campaign: approve with no schedule -> published", c0["status"] == "published", c0["status"])
        check("campaign: audience snapshot = D1 (7)", n_of("SELECT COUNT(*) AS n FROM hrm_campaign_audience WHERE "
                                                           "campaign_id=?", (cid,)) == 7)
        check("campaign: bell to each D1 account", n_of("SELECT COUNT(*) AS n FROM notifications WHERE module='hrm' AND "
                                                        "link=?", (f"/hr/news/{cid}",)) == 7)
        E1, S1 = cli("e1"), cli("s1")
        check("news: outsider gets 404 (IDOR)", S1.get(f"/hr/news/{cid}").status_code == 404)
        check("news: member reads it", E1.get(f"/hr/news/{cid}").status_code == 200)
        check("news: read receipt stored", q1("SELECT read_at FROM hrm_campaign_audience WHERE campaign_id=? AND "
                                              "employee_id=?", (cid, emp["e1"]))["read_at"] is not None)
        check("campaign: stats count the read", E.campaign_detail(cid, "en")["stats"]["rd"] == 1)
        check("news: feed shows it to e1 only", any(x["id"] == cid for x in E.feed(U("e1"), "en"))
              and not any(x["id"] == cid for x in E.feed(U("s1"), "en")))

        fut = (today + timedelta(days=10)).isoformat()
        ok, ev = E.campaign_save(MultiDict({"campaign_type": "event", "title_en": "Demo family day", "body_en": "Join us",
                                           "event_date": fut, "event_location": "Demo garden", "aud_scope": "all",
                                           "scheduled_for": fut + "T09:00"}), U("hrm1"))
        check("event: saved", ok, ev)
        E.campaign_submit(ev, U("hrm1"))
        ce = q1("SELECT * FROM hrm_campaigns WHERE id=?", (ev,))
        wf.act(task_of(ce["wf_instance_id"], "hrm2")[0]["id"], U("hrm2"), "approve", "")
        check("event: approved with a future time -> scheduled",
              q1("SELECT status FROM hrm_campaigns WHERE id=?", (ev,))["status"] == "scheduled")
        E.publish_due()
        check("event: not published before its time", q1("SELECT status FROM hrm_campaigns WHERE id=?", (ev,))["status"] == "scheduled")
        conn = get_db()
        conn.execute("UPDATE hrm_campaigns SET scheduled_for='2000-01-01 00:00:00' WHERE id=?", (ev,))
        conn.commit()
        conn.close()
        check("event: publish_due publishes it", E.publish_due() == 1
              and q1("SELECT status FROM hrm_campaigns WHERE id=?", (ev,))["status"] == "published")
        post(E1, f"/hr/news/{ev}/rsvp", {"rsvp": "yes"})
        check("event: RSVP stored", q1("SELECT rsvp FROM hrm_campaign_audience WHERE campaign_id=? AND employee_id=?",
                                       (ev, emp["e1"]))["rsvp"] == "yes")
        check("event: RSVP to a non-event refused", not E.rsvp(U("e1"), cid, "yes")[0])
        check("event: RSVP by an outsider refused", not E.rsvp(U("plain"), ev, "yes")[0])

        # ================================================================ policies
        r = post(H1, "/hr/policies-admin/new", {"code": "hr att 01", "title_en": "Demo attendance policy",
                                                "title_ar": "سياسة الحضور", "category": "Attendance"})
        check("policy: create -> version editor", r.status_code == 302 and "/versions/" in r.headers["Location"])
        pid = q1("SELECT id FROM hrm_policies WHERE code='HR-ATT-01'")
        check("policy: code normalised", pid is not None)
        pid = pid["id"]
        check("policy: duplicate code refused", not E.policy_save(MultiDict({"code": "HR-ATT-01", "title_en": "x"}),
                                                                  U("hrm1"))[0])
        v1 = q1("SELECT id FROM hrm_policy_versions WHERE policy_id=? AND version=1", (pid,))["id"]
        check("policy: empty version cannot be submitted", not E.version_submit(v1, U("hrm1"))[0])
        import io
        vf = {"body_en": "Be on time.", "summary_en": "Start at 8.", "effective_date": today.isoformat(),
              "requires_ack": "1", "ack_due_days": "7", "aud_scope": "all"}
        r = post(H1, f"/hr/policies-admin/versions/{v1}", dict(vf, file=(io.BytesIO(b"MZ not a pdf"), "x.pdf", "application/pdf")),
                 content_type="multipart/form-data")
        check("policy: non-PDF bytes refused", q1("SELECT file_name FROM hrm_policy_versions WHERE id=?", (v1,))["file_name"] is None)
        post(H1, f"/hr/policies-admin/versions/{v1}", dict(vf, file=(io.BytesIO(b"%PDF-1.4 demo"), "att.pdf", "application/pdf")),
             content_type="multipart/form-data")
        check("policy: PDF attached", q1("SELECT file_name FROM hrm_policy_versions WHERE id=?", (v1,))["file_name"] == "att.pdf")
        post(H1, f"/hr/policies-admin/versions/{v1}/submit")
        vv = q1("SELECT * FROM hrm_policy_versions WHERE id=?", (v1,))
        check("policy: submitted", vv["status"] == "pending_approval")
        check("policy: author has no usable task (SoD)", all(not wf.act(t["id"], U("hrm1"), "approve", "")["ok"]
                                                              for t in task_of(vv["wf_instance_id"], "hrm1")))
        post(H2, f"/hr/policies-admin/versions/{v1}/decide",
             {"task_id": task_of(vv["wf_instance_id"], "hrm2")[0]["id"], "decision": "approve"})
        check("policy: approved -> published", q1("SELECT status FROM hrm_policy_versions WHERE id=?", (v1,))["status"] == "published")
        active_n = len(plan)
        conn = get_db()
        active_n = len(E.members(conn, {"scope": "all", "ids": []}))
        conn.close()
        got = n_of("SELECT COUNT(*) AS n FROM hrm_policy_acks WHERE version_id=?", (v1,))
        check("policy: ack rows for every active employee", got == active_n, (got, active_n))
        due = q1("SELECT due_date FROM hrm_policy_acks WHERE version_id=? AND employee_id=?", (v1, emp["e1"]))["due_date"]
        check("policy: due = effective + 7 days", due == (today + timedelta(days=7)).isoformat(), due)
        check("policy: employee sees it pending", any(p["id"] == v1 for p in E.my_policies(U("e1"), "en")["pending"]))
        post(E1, f"/hr/policies/{v1}/ack")
        check("policy: acknowledged", q1("SELECT acknowledged_at FROM hrm_policy_acks WHERE version_id=? AND "
                                         "employee_id=?", (v1, emp["e1"]))["acknowledged_at"] is not None)
        check("policy: second ack refused", not E.acknowledge(U("e1"), v1)[0])
        check("policy: PDF for an audience member", E1.get(f"/hr/policies/{v1}/file").status_code == 200)
        check("policy: PDF 404 for a user outside the audience (IDOR)", cli("plain").get(f"/hr/policies/{v1}/file").status_code == 404)
        check("policy: page 404 for a user outside the audience", cli("plain").get(f"/hr/policies/{v1}").status_code == 404)
        n1 = E.policy_remind(v1, U("hrm1"))
        check("policy: reminder to every linked account not yet acked", n1 == len(plan) - 2, n1)   # all but nouser, e1
        check("policy: reminder only once a day", E.policy_remind(v1, U("hrm1")) == 0)
        r = cli("er").get(f"/hr/policies-admin/versions/{v1}/acks.csv")
        check("policy: CSV needs hrm_data_export", r.status_code == 403, r.status_code)
        r = H1.get(f"/hr/policies-admin/versions/{v1}/acks.csv")
        check("policy: CSV for HR manager", r.status_code == 200 and b"ENG-E1" in r.data)
        check("policy: CSV export audited", n_of("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_eng_export_policy_acks'") == 1)
        post(H1, f"/hr/policies-admin/{pid}/new-version")
        v2 = q1("SELECT id FROM hrm_policy_versions WHERE policy_id=? AND version=2", (pid,))["id"]
        check("policy: v2 prefilled from v1", q1("SELECT body_en FROM hrm_policy_versions WHERE id=?", (v2,))["body_en"] == "Be on time.")
        check("policy: only one open draft", not E.version_new(pid, U("hrm1"))[0])
        E.version_submit(v2, U("hrm1"))
        vv = q1("SELECT * FROM hrm_policy_versions WHERE id=?", (v2,))
        wf.act(task_of(vv["wf_instance_id"], "hrm2")[0]["id"], U("hrm2"), "approve", "")
        check("policy: v1 superseded by v2", q1("SELECT status FROM hrm_policy_versions WHERE id=?", (v1,))["status"] == "superseded")
        check("policy: ack bound to the version (v2 pending for e1)",
              any(p["id"] == v2 for p in E.my_policies(U("e1"), "en")["pending"]))
        check("policy: superseded version page still opens for the employee", E1.get(f"/hr/policies/{v1}").status_code == 200)

        # ================================================================ surveys
        ok, sid = SV.survey_save(MultiDict({"title_en": "Demo pulse", "anonymity_mode": "anonymous", "min_group_size": "3",
                                           "aud_scope": "departments", "aud_departments": str(dept["ENG-D1"])}), U("hrm1"))
        check("survey: saved", ok, sid)
        check("survey: group size never below the floor", q1("SELECT min_group_size FROM hrm_surveys WHERE id=?",
                                                              (sid,))["min_group_size"] == 5)
        check("survey: unknown mode refused", not SV.survey_save(MultiDict({"title_en": "x", "anonymity_mode": "open"}),
                                                                  U("hrm1"))[0])
        check("survey: launch without questions refused", SV.launch(sid, U("hrm1")) == (False, "hrm.eng.err.no_questions"))
        ok, qa = SV.q_save(sid, MultiDict({"q_type": "scale", "text_en": "I like my work", "required": "1"}), U("hrm1"))
        ok2, qb = SV.q_save(sid, MultiDict({"q_type": "single", "text_en": "Shift", "options_en": "Day\nNight",
                                           "options_ar": "صباحي\nليلي", "required": "1"}), U("hrm1"))
        ok3, qc = SV.q_save(sid, MultiDict({"q_type": "text", "text_en": "Ideas?"}), U("hrm1"))
        check("survey: questions saved", ok and ok2 and ok3)
        check("survey: one-option choice refused", SV.q_save(sid, MultiDict({"q_type": "single", "text_en": "x",
                                                                             "options_en": "Only"}), U("hrm1"))[1] == "hrm.eng.err.options")
        check("survey: mismatched translations refused", SV.q_save(sid, MultiDict({"q_type": "multi", "text_en": "x",
                                                                                   "options_en": "a\nb", "options_tr": "a"}),
                                                                   U("hrm1"))[1] == "hrm.eng.err.options_count")
        check("survey: builder blocked without hrm_engage_manage",
              SV.q_save(sid, MultiDict({"q_type": "text", "text_en": "x"}), U("fm")) == (False, "hrm.eng.err.forbidden"))
        SV.q_move(sid, qc, -1, U("hrm1"))
        order = [q["id"] for q in SV.survey_detail(sid, "en")["questions"]]
        check("survey: move up reorders", order.index(qc) < order.index(qb), order)
        ok, small = SV.survey_save(MultiDict({"title_en": "Demo lab pulse", "anonymity_mode": "anonymous",
                                             "aud_scope": "departments", "aud_departments": str(dept["ENG-D3"])}), U("hrm1"))
        SV.q_save(small, MultiDict({"q_type": "yesno", "text_en": "OK?"}), U("hrm1"))
        check("survey: launch to fewer people than the threshold refused",
              SV.launch(small, U("hrm1")) == (False, "hrm.eng.err.audience_small"))
        post(H1, f"/hr/surveys-admin/{sid}/launch")
        check("survey: launched, 7 invitations", q1("SELECT status, invite_count FROM hrm_surveys WHERE id=?", (sid,))
              == {"status": "open", "invite_count": 7})
        check("survey: builder locked after launch", not SV.q_save(sid, MultiDict({"q_type": "text", "text_en": "x"}),
                                                                    U("hrm1"))[0])
        check("survey: outsider gets 404", S1.get(f"/hr/surveys/{sid}").status_code == 404)
        check("survey: required answer enforced", not SV.submit(U("e1"), sid, MultiDict({f"q{qc}": "hi"}))[0])
        check("survey: invalid option refused", not SV.submit(U("e1"), sid, MultiDict({f"q{qa}": "4", f"q{qb}": "9"}))[0])
        for i in range(1, 5):
            r = post(cli(f"e{i}"), f"/hr/surveys/{sid}", {f"q{qa}": str(i), f"q{qb}": "0", f"q{qc}": f"idea {i}"})
        check("survey: anonymous answers wait in staging under the threshold (4 < 5)",
              n_of("SELECT COUNT(*) AS n FROM hrm_survey_staged WHERE survey_id=?", (sid,)) == 4
              and n_of("SELECT COUNT(*) AS n FROM hrm_survey_responses WHERE survey_id=?", (sid,)) == 0)
        check("survey: anonymous invitation keeps no time", n_of("SELECT COUNT(*) AS n FROM hrm_survey_invites WHERE "
                                                                  "survey_id=? AND responded_at IS NOT NULL", (sid,)) == 0)
        check("survey: no audit row links a person to an anonymous answer",
              n_of("SELECT COUNT(*) AS n FROM audit_logs WHERE action LIKE 'hrm_eng_survey_answer%'") == 0)
        check("survey: answer once", SV.submit(U("e1"), sid, MultiDict({f"q{qa}": "5", f"q{qb}": "1"})) ==
              (False, "hrm.eng.err.already"))
        res = SV.results(U("hrm1"), sid, "en")
        check("survey: results withheld under the threshold (4 < 5)", res["withheld"] and not res["questions"])
        check("survey: results page shows the withheld note", b"hrm.eng.sv.withheld" in H1.get(f"/hr/surveys-admin/{sid}/results").data)
        post(cli("e5"), f"/hr/surveys/{sid}", {f"q{qa}": "5", f"q{qb}": "1", f"q{qc}": "idea 5"})
        check("survey: the 5th answer moves the batch of 5 out of staging (another transaction)",
              n_of("SELECT COUNT(*) AS n FROM hrm_survey_responses WHERE survey_id=?", (sid,)) == 5
              and n_of("SELECT COUNT(*) AS n FROM hrm_survey_staged WHERE survey_id=?", (sid,)) == 0)
        rr = q1("SELECT * FROM hrm_survey_responses WHERE survey_id=?", (sid,))
        check("survey: anonymous response has no employee and no time", rr["employee_id"] is None and rr["submitted_at"] is None)
        res = SV.results(U("hrm1"), sid, "en")
        check("survey: results shown at the threshold", not res["withheld"] and res["n"] == 5)
        agg = {x["q"]["id"]: x["agg"] for x in res["questions"]}
        check("survey: scale average", agg[qa]["avg"] == 3.0, agg[qa])
        check("survey: choice counts", agg[qb]["counts"] == [4, 1], agg[qb])
        check("survey: text answers listed, sorted", agg[qc]["texts"] == sorted(f"idea {i}" for i in range(1, 6)))
        ok, sopt = SV.survey_save(MultiDict({"title_en": "Demo optional", "anonymity_mode": "anonymous",
                                            "aud_scope": "departments", "aud_departments": str(dept["ENG-D1"])}), U("hrm1"))
        qr = SV.q_save(sopt, MultiDict({"q_type": "yesno", "text_en": "Fair rota?", "required": "1"}), U("hrm1"))[1]
        qo = SV.q_save(sopt, MultiDict({"q_type": "yesno", "text_en": "Sensitive optional?"}), U("hrm1"))[1]
        SV.launch(sopt, U("hrm1"))
        for i in range(1, 6):
            SV.submit(U(f"e{i}"), sopt, MultiDict({f"q{qr}": "yes", **({f"q{qo}": "yes"} if i == 1 else {})}))
        ro = SV.results(U("hrm1"), sopt, "en")
        ao = {x["q"]["id"]: x["agg"] for x in ro["questions"]}
        check("survey: an optional question one person answered is withheld overall",
              ao[qo].get("withheld") and "counts" not in ao[qo] and not ao[qr].get("withheld"), ao)
        check("survey: ... and in the department row", ro["groups"] and ro["groups"][0]["scores"] == [100, None], ro["groups"])
        check("survey: results need hrm_engage_results_view", cli("trn").get(f"/hr/surveys-admin/{sid}/results").status_code == 403)
        check("survey: results open for ER specialist", cli("er").get(f"/hr/surveys-admin/{sid}/results").status_code == 200)
        check("survey: suppress keeps big groups", SV.suppress([(1, 6), (2, 7)], 5) == ([1, 2], 0))
        check("survey: suppress primary + secondary", SV.suppress([(1, 6), (2, 7), (3, 2)], 5) == ([2], 8))
        check("survey: suppress counts ungrouped answers", SV.suppress([(1, 6), (2, 7)], 5, 3) == ([2], 9))
        check("survey: suppress hides everything when only one group could be derived",
              SV.suppress([(1, 6), (2, 3)], 5) == ([], 9))
        # whole-company anonymous survey: D1 / D2 keep their group (>= 5 invitations), D3 does not
        ok, sall = SV.survey_save(MultiDict({"title_en": "Demo company pulse", "anonymity_mode": "anonymous",
                                            "aud_scope": "all"}), U("hrm1"))
        qy = SV.q_save(sall, MultiDict({"q_type": "yesno", "text_en": "Safe at work?", "required": "1"}), U("hrm1"))[1]
        SV.launch(sall, U("hrm1"))
        for code in ("e1", "e2", "e3", "e4", "e5", "e6", "s1", "s2", "s3", "s4", "s5", "l1"):
            SV.submit(U(code), sall, MultiDict({f"q{qy}": "yes" if code != "s5" else "no"}))
        res = SV.results(U("hrm1"), sall, "en")
        names = [gr["name"] for gr in res["groups"]]
        # D1 6, D2 5, one ungrouped (D3 too small): the ungrouped 1 would be derivable, so D2 is withheld too
        check("survey: secondary suppression withholds the next-smallest group", names == ["Demo Cutting"], names)
        check("survey: a lone department respondent is never written out with a department (waits in staging)",
              n_of("SELECT COUNT(*) AS n FROM hrm_survey_responses WHERE survey_id=? AND group_id=?", (sall, dept["ENG-D3"])) == 0
              and n_of("SELECT COUNT(*) AS n FROM hrm_survey_staged WHERE survey_id=?", (sall,)) == 1)
        # every stored department has >= threshold respondents: a join to the invitations never narrows below 5
        small_join = n_of("SELECT COUNT(*) AS n FROM hrm_survey_responses r WHERE r.survey_id=? AND r.group_id IS NOT NULL "
                          "AND (SELECT COUNT(*) FROM hrm_survey_invites i WHERE i.survey_id=r.survey_id AND "
                          "i.dept_id=r.group_id AND i.responded=1) < 5", (sall,))
        check("survey: no stored department narrows an answer below the threshold", small_join == 0, small_join)
        check("survey: withheld remainder shown only as one large-enough total", res["other_n"] == 6
              and not res["other_withheld"], (res["other_n"], res["other_withheld"]))
        check("survey: yes-no % per department", res["groups"][0]["scores"][0] == 100, res["groups"])
        ok, sid3 = SV.survey_save(MultiDict({"title_en": "Demo named check", "anonymity_mode": "identified",
                                            "aud_scope": "departments", "aud_departments": str(dept["ENG-D3"])}), U("hrm1"))
        q3 = SV.q_save(sid3, MultiDict({"q_type": "yesno", "text_en": "Got the uniform?"}), U("hrm1"))[1]
        check("survey: identified survey may go to a small group", SV.launch(sid3, U("hrm1"))[0])
        SV.submit(U("l1"), sid3, MultiDict({f"q{q3}": "yes"}))
        res = SV.results(U("hrm1"), sid3, "en")
        check("survey: identified results per person", not res["withheld"] and len(res.get("people") or []) == 1)
        check("survey: identified response keeps the employee", q1("SELECT employee_id FROM hrm_survey_responses WHERE "
                                                                   "survey_id=?", (sid3,))["employee_id"] == emp["l1"])
        check("survey: floor change refused without the privacy right", not SV.set_floor("6", U("er"))[0])
        check("survey: Factory Manager cannot lower the floor", SV.set_floor("2", U("fm")) == (False, "hrm.eng.err.forbidden")
              and post(cli("fm"), "/hr/surveys-admin/floor", {"value": "3"}).status_code == 403)
        check("survey: floor change by HR manager", SV.set_floor("6", U("hrm1")) == (True, 6) and SV.floor() == 6)
        check("survey: floor below 3 refused", not SV.set_floor("2", U("hrm1"))[0])
        SV.set_floor("5", U("hrm1"))
        post(H1, f"/hr/surveys-admin/{sid}/close")
        check("survey: closed", q1("SELECT status FROM hrm_surveys WHERE id=?", (sid,))["status"] == "closed")
        SV.close(sall, U("hrm1"))
        check("survey: close moves the rest, the small department dropped", n_of(
            "SELECT COUNT(*) AS n FROM hrm_survey_staged WHERE survey_id=?", (sall,)) == 0 and n_of(
            "SELECT COUNT(*) AS n FROM hrm_survey_responses WHERE survey_id=? AND group_id IS NULL", (sall,)) == 1)
        # scheduled opening (opens_on)
        tmr = (today + timedelta(days=1)).isoformat()
        ok, ssch = SV.survey_save(MultiDict({"title_en": "Demo scheduled pulse", "anonymity_mode": "anonymous",
                                            "opens_on": tmr, "aud_scope": "departments",
                                            "aud_departments": str(dept["ENG-D1"])}), U("hrm1"))
        SV.q_save(ssch, MultiDict({"q_type": "yesno", "text_en": "Good week?"}), U("hrm1"))
        check("survey: opening date in the past refused", not SV.survey_save(MultiDict({
            "title_en": "x", "anonymity_mode": "anonymous", "opens_on": today.isoformat(), "aud_scope": "all"}), U("hrm1"))[0])
        post(H1, f"/hr/surveys-admin/{ssch}/schedule")
        check("survey: scheduled", q1("SELECT status FROM hrm_surveys WHERE id=?", (ssch,))["status"] == "scheduled")
        check("survey: sweep does not open it early", SV.launch_due() == 0)
        conn = get_db()
        conn.execute("UPDATE hrm_surveys SET opens_on=? WHERE id=?", (today.isoformat(), ssch))
        conn.commit()
        conn.close()
        check("survey: sweep opens it on the day", SV.launch_due() == 1 and q1(
            "SELECT status, invite_count FROM hrm_surveys WHERE id=?", (ssch,)) == {"status": "open", "invite_count": 7})
        check("survey: no answers after close", not SV.submit(U("e6"), sid, MultiDict({f"q{qa}": "3", f"q{qb}": "0"}))[0])

        # ================================================================ emergency
        ER_ = cli("er")
        r = post(ER_, "/hr/emergency-admin", {"title": "x", "message": "y", "severity": "critical", "aud_scope": "all"})
        check("emergency: sending needs hrm_engage_approve", r.status_code == 403, r.status_code)
        r = post(H1, "/hr/emergency-admin", {"title": "Demo fire drill", "message": "Leave by the east gate.",
                                             "severity": "critical", "aud_scope": "all"})
        eid = q1("SELECT id FROM hrm_emergency ORDER BY id DESC")["id"]
        check("emergency: sent -> detail page", r.status_code == 302 and f"/emergency-admin/{eid}" in r.headers["Location"])
        got = {r["employee_id"] or -r["user_id"] for r in [q1("SELECT employee_id, user_id FROM hrm_emergency_acks WHERE "
                                                             "emergency_id=? AND (employee_id=? OR user_id=?)", (eid, e, u))
                                                          for e, u in ((emp["e1"], -1), (emp["nouser"], -1), (-1, uid["plain"]))] if r}
        check("emergency: employees, people with no account and staff accounts with no employee record",
              got == {emp["e1"], emp["nouser"], -uid["plain"]}, got)
        check("emergency: nobody twice", n_of("SELECT COUNT(*) AS n FROM (SELECT user_id FROM hrm_emergency_acks WHERE "
                                              "emergency_id=? AND user_id IS NOT NULL GROUP BY user_id HAVING COUNT(*)>1) x",
                                              (eid,)) == 0)
        check("emergency: critical bells", n_of("SELECT COUNT(*) AS n FROM notifications WHERE link='/hr/emergency' AND "
                                                "severity='critical'") >= len(plan) - 1)
        check("emergency: banner on /hr/me", b"hrm.eng.emg.im_safe" in E1.get("/hr/me").data)
        post(E1, f"/hr/emergency/{eid}/respond", {"status": "safe", "next": "https://evil.example/"})
        check("emergency: e1 safe", q1("SELECT status FROM hrm_emergency_acks WHERE emergency_id=? AND employee_id=?",
                                       (eid, emp["e1"]))["status"] == "safe")
        r = post(cli("e2"), f"/hr/emergency/{eid}/respond", {"status": "help", "note": "Stuck on floor 2"})
        check("emergency: open redirect blocked", r.headers.get("Location", "").endswith("/hr/emergency"))
        check("emergency: help bell to HR / factory manager",
              n_of("SELECT COUNT(*) AS n FROM notifications WHERE link=? AND severity='critical'",
                   (f"/hr/emergency-admin/{eid}",)) >= 2)
        check("emergency: bad status refused", not E.emergency_respond(U("e3"), eid, "maybe")[0])
        ack3 = q1("SELECT id FROM hrm_emergency_acks WHERE emergency_id=? AND employee_id=?", (eid, emp["nouser"]))["id"]
        post(H1, f"/hr/emergency-admin/{eid}/mark", {"ack_id": ack3, "status": "safe"})
        a3 = q1("SELECT * FROM hrm_emergency_acks WHERE id=?", (ack3,))
        check("emergency: supervisor checks in a person with no account", a3["status"] == "safe" and a3["marked_by"] == uid["hrm1"])
        check("emergency: the Factory Manager running the evacuation can check people in",
              E.emergency_mark(eid, ack3, "help", U("fm"))[0])
        check("emergency: a plain user cannot", not E.emergency_mark(eid, ack3, "safe", U("plain"))[0])
        e_cut = E.emergency_detail(eid, "en", limit=2)
        check("emergency: page list is capped and says so", e_cut["truncated"] and len(e_cut["rows"]) == 2)
        check("emergency: CSV path lists everyone", len(E.emergency_detail(eid, "en", limit=None)["rows"]) ==
              q1("SELECT recipients_count FROM hrm_emergency WHERE id=?", (eid,))["recipients_count"])
        hw = [w for w in E.work_items(U("hrm1")) if w["kind"] == "emergency_help"]
        check("my-work: HR sees 'someone needs help'", len(hw) == 1)
        check("my-work: e4 has the emergency check-in", any(w["kind"] == "emergency" for w in E.work_items(U("e4"))))
        check("my-work page lists lane H items", b"hrm.eng.mywork.title" in cli("e4").get("/my-work").data)
        check("emergency: remind", E.emergency_remind(eid, U("hrm1"))[0])
        check("emergency: CSV audited", H1.get(f"/hr/emergency-admin/{eid}/rollcall.csv").status_code == 200 and
              n_of("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_eng_export_rollcall'") == 1)
        post(H1, f"/hr/emergency-admin/{eid}/close")
        check("emergency: closed", q1("SELECT status FROM hrm_emergency WHERE id=?", (eid,))["status"] == "closed")
        check("emergency: no answers after close", E.emergency_respond(U("e4"), eid, "safe") == (False, "hrm.eng.err.closed"))
        check("emergency: gone from the employee view", not E.my_emergencies(U("e4")))

        # ================================================================ celebrations, notifications, search
        conn = get_db()
        conn.execute("UPDATE prob_employees SET hire_date=? WHERE id=?",
                     ((date(today.year - 3, today.month, min(today.day, 28))).isoformat(), emp["e3"]))
        conn.execute("UPDATE prob_employees SET hire_date='2024-02-29' WHERE id=?", (emp["e4"],))
        conn.execute("UPDATE prob_employees SET hire_date=? WHERE id=?", (today.isoformat(), emp["e5"]))
        conn.commit()
        conn.close()
        if today.day <= 28:
            an = [a for a in E.anniversaries(today, 1) if a["id"] == emp["e3"]]
            check("anniversary: 3 years today", an and an[0]["years"] == 3 and an[0]["today"], an)
        check("anniversary: joined today is not an anniversary", all(a["id"] != emp["e5"] for a in E.anniversaries(today, 7)))
        feb = [a for a in E.anniversaries(date(2027, 2, 28), 1) if a["id"] == emp["e4"]]
        check("anniversary: 29 Feb joiner celebrated on 28 Feb", feb and feb[0]["years"] == 3, feb)
        rows = E.my_notifications(U("e1"))
        check("notifications: HR rows for e1", rows and all(r["link"] for r in rows))
        cx = get_db()
        cx.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, created_at) VALUES "
                   "('info','hrm','Safety action done','HSE-1: action 7 is done',?,'/hr/me','2026-01-01')", (U("e1")["username"],))
        cx.commit()
        cx.close()
        ar = [r["title"] + r["message"] for r in E.my_notifications(dict(U("e1"), lang_pref="ar"))]
        check("notifications: the HR page speaks the reader's language, like the bell",
              any("تم تنفيذ الإجراء 7" in t for t in ar), ar[:3])
        post(E1, "/hr/notifications/read")
        check("notifications: mark all read", not E.my_notifications(U("e1"), only_unread=True))
        hits = E.search_entities(U("hrm1"), "hr-att", "en")
        check("search: HR finds the policy", any(h["type"] == "hr_policy" for h in hits), hits)
        check("search: HR finds the drill", any(h["type"] == "hr_emergency" for h in E.search_entities(U("hrm1"), "drill")))
        check("search: employee finds own policy", any(h["url"] == f"/hr/policies/{v2}" for h in
                                                       E.search_entities(U("e1"), "attendance")))
        check("search: employee does not find other people's news", not E.search_entities(U("s1"), "canteen"))
        r = H1.get("/search?q=HR-ATT")
        check("search: global search endpoint answers", r.status_code == 200)

        # ================================================================ permissions, CSRF
        P = cli("plain")
        for url in ("/hr/campaigns", "/hr/policies-admin", "/hr/surveys-admin", "/hr/emergency-admin",
                    f"/hr/campaigns/{cid}", f"/hr/surveys-admin/{sid}/results"):
            check(f"403 for a plain user: {url}", P.get(url).status_code == 403)
        check("403: trainer cannot send an emergency", post(cli("trn"), "/hr/emergency-admin",
                                                            {"title": "x", "message": "y", "aud_scope": "all"}).status_code == 403)
        check("403: viewer cannot edit a policy", post(cli("fm"), f"/hr/policies-admin/{pid}",
                                                       {"code": "X", "title_en": "x"}).status_code == 403)
        r = H1.post("/hr/campaigns/new", data={"campaign_type": "news", "title_en": "x", "body_en": "y", "aud_scope": "all"})
        check("CSRF: POST without token rejected", r.status_code in (400, 403), r.status_code)
        n_c = n_of("SELECT COUNT(*) AS n FROM hrm_campaigns")
        H1.post(f"/hr/campaigns/{cid}/cancel")
        check("CSRF: nothing changed", n_of("SELECT COUNT(*) AS n FROM hrm_campaigns") == n_c)

        # ================================================================ review fixes (lane H)
        # policy reader resolved by employee: verified later / hired later / paper acknowledgement
        conn = get_db()
        late = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, location_id, active, is_deleted) "
                            "VALUES ('ENG-LATE','Demo late',?,?,1,0)", (dept["ENG-D1"], loc)).lastrowid
        uid["late"] = conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at, email) "
                                   "VALUES ('eng.late','x','Demo late','normal_user',1,'2026-01-01','late@example.test')").lastrowid
        conn.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid["late"], late))      # not verified yet
        conn.execute("UPDATE users SET email='e2@example.test' WHERE id=?", (uid["e2"],))
        conn.commit()
        conn.close()
        import app.services.alerts as AL
        sent, real_send = [], AL.send_email_to
        AL.send_email_to = lambda to, subject, body, attachments=None: sent.append((to, subject, body)) or True
        ok, pid3 = E.policy_save(MultiDict({"code": "HR-COC-01", "title_en": "Demo code of conduct"}), U("hrm1"))
        v3 = q1("SELECT id FROM hrm_policy_versions WHERE policy_id=?", (pid3,))["id"]
        E.version_save(v3, MultiDict({"body_en": "Be kind.", "effective_date": today.isoformat(), "requires_ack": "1",
                                      "ack_due_days": "14", "aud_scope": "all"}), None, U("hrm1"))
        E.version_submit(v3, U("hrm1"))
        vv = q1("SELECT * FROM hrm_policy_versions WHERE id=?", (v3,))
        check("p9: the Factory Manager can approve when the author is an HR Manager",
              len(task_of(vv["wf_instance_id"], "fm")) == 1)
        wf.act(task_of(vv["wf_instance_id"], "hrm2")[0]["id"], U("hrm2"), "approve", "")
        import time as _t
        for _ in range(30):
            if sent:
                break
            _t.sleep(0.2)
        check("policy: the acknowledgement request is e-mailed too", any(m[0] == ["e2@example.test"] for m in sent), sent)
        conn = get_db()
        check("policy: _version never loads the PDF", "content_b64" not in E._version(conn, v1)
              and E.version_detail(v1, "en")["has_file"])
        conn.close()
        check("policy: unverified account sees nothing yet", not E.my_policies({"id": uid["late"]}, "en")["pending"])
        conn = get_db()
        conn.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid["late"],))
        conn.commit()
        conn.close()
        check("policy: account verified after publication sees the policy",
              any(p["id"] == v3 for p in E.my_policies(U("late"), "en")["pending"]))
        check("policy: ... and can acknowledge it", E.acknowledge(U("late"), v3)[0] and q1(
            "SELECT user_id FROM hrm_policy_acks WHERE version_id=? AND employee_id=?", (v3, late))["user_id"] == uid["late"])
        conn = get_db()
        hire = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, location_id, active, is_deleted) "
                            "VALUES ('ENG-NEW','Demo new hire',?,?,1,0)", (dept["ENG-D2"], loc)).lastrowid
        uid["hire"] = conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at, "
                                   "hrm_link_verified) VALUES ('eng.hire','x','Demo hire','normal_user',1,'2026-01-01',1)").lastrowid
        conn.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid["hire"], hire))
        conn.commit()
        conn.close()
        check("policy: new joiner not enrolled before the refresh", not E.my_policies(U("hire"), "en")["pending"])
        check("policy: refresh enrols new joiners", E.refresh_audiences() >= 1 and any(
            p["id"] == v3 for p in E.my_policies(U("hire"), "en")["pending"]))
        check("policy: new joiner's due date counts from today", q1(
            "SELECT due_date FROM hrm_policy_acks WHERE version_id=? AND employee_id=?", (v3, hire))["due_date"]
              == (today + timedelta(days=14)).isoformat())
        check("policy: refresh is idempotent", E.refresh_audiences() == 0)
        a_no = q1("SELECT id FROM hrm_policy_acks WHERE version_id=? AND employee_id=?", (v3, emp["nouser"]))["id"]
        check("policy: paper acknowledgement needs hrm_engage_manage", not E.acknowledge_paper(v3, [a_no], U("fm"))[0])
        post(H1, f"/hr/policies-admin/versions/{v3}/paper", {"ack_id": a_no})
        pa = q1("SELECT * FROM hrm_policy_acks WHERE id=?", (a_no,))
        check("policy: HR records a paper acknowledgement (audited)", pa["channel"] == "paper" and pa["acked_by"] == uid["hrm1"]
              and n_of("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_eng_policy_ack_paper'") == 1)
        # many at once: one audit line each, a line already signed keeps its first record
        conn = get_db()
        opened = [r["id"] for r in conn.execute("SELECT id FROM hrm_policy_acks WHERE version_id=? AND acknowledged_at "
                                                "IS NULL ORDER BY id", (v3,)).fetchall()]
        conn.close()
        page = H1.get(f"/hr/policies-admin/versions/{v3}").get_data(as_text=True)
        check("policy: one tick box per open line, one form", len(opened) >= 2 and page.count('name="ack_id"') == len(opened)
              and page.count("/paper\"") == 1, (len(opened), page.count('name="ack_id"')))
        n_a = n_of("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_eng_policy_ack_paper'")
        post(H1, f"/hr/policies-admin/versions/{v3}/paper", {})
        check("policy: nobody ticked = nothing recorded", n_of("SELECT COUNT(*) AS n FROM hrm_policy_acks WHERE version_id=? "
                                                             "AND acknowledged_at IS NULL", (v3,)) == len(opened))
        post(H1, f"/hr/policies-admin/versions/{v3}/paper", {"ack_id": opened + [a_no, 999999]})
        check("policy: the ticked people are recorded together, audited one by one",
              n_of("SELECT COUNT(*) AS n FROM hrm_policy_acks WHERE version_id=? AND acknowledged_at IS NULL", (v3,)) == 0
              and n_of("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_eng_policy_ack_paper'") == n_a + len(opened)
              and q1("SELECT acknowledged_at FROM hrm_policy_acks WHERE id=?", (a_no,))["acknowledged_at"] == pa["acknowledged_at"])
        AL.send_email_to = real_send
        # campaign that must be acknowledged
        ok, cack = E.campaign_save(MultiDict({"campaign_type": "benefits", "title_en": "Demo benefits enrolment",
                                              "body_en": "Enrol by Friday.", "requires_ack": "1", "aud_scope": "departments",
                                              "aud_departments": str(dept["ENG-D1"])}), U("hrm1"))
        E.campaign_submit(cack, U("hrm1"))
        wf.act(task_of(q1("SELECT wf_instance_id FROM hrm_campaigns WHERE id=?", (cack,))["wf_instance_id"], "hrm2")[0]["id"],
               U("hrm2"), "approve", "")
        check("campaign ack: on e2's /my-work", any(w["kind"] == "news_ack" for w in E.work_items(U("e2"))))
        post(cli("e2"), f"/hr/news/{cack}/ack")
        check("campaign ack: stored + counted", E.campaign_detail(cack, "en")["stats"]["acked"] == 1
              and not any(w["kind"] == "news_ack" for w in E.work_items(U("e2"))))
        check("campaign ack: only once", not E.campaign_ack(U("e2"), cack)[0])
        check("campaign ack: an outsider cannot", not E.campaign_ack(U("s1"), cack)[0])
        # recognition nominations
        conn = get_db()
        conn.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?)", (emp["e1"], emp["e2"], emp["e3"]))
        conn.commit()
        conn.close()
        check("nomination: a plain employee may not nominate", post(cli("s2"), "/hr/recognition",
                                                                    {"nominee_employee_id": emp["s1"], "reason": "x"}).status_code == 403)
        check("nomination: a manager cannot nominate outside the team",
              E.nominate(U("e1"), MultiDict({"nominee_employee_id": emp["s1"], "reason": "x"})) == (False, "hrm.eng.err.forbidden"))
        check("nomination: nobody nominates themselves",
              E.nominate(U("e1"), MultiDict({"nominee_employee_id": emp["e1"], "reason": "x"}))[1] == "hrm.eng.err.self_nominate")
        post(E1, "/hr/recognition", {"nominee_employee_id": emp["e2"], "reason": "Fixed the cutting table jam."})
        nom = q1("SELECT * FROM hrm_recognition_nominations ORDER BY id DESC")
        check("nomination: the manager's nomination is pending", nom and nom["status"] == "pending" and nom["nominated_by"] == uid["e1"])
        check("nomination: HR is told (bell + /my-work)", n_of("SELECT COUNT(*) AS n FROM notifications WHERE ext_key=?",
                                                              (f"hrm:eng:nom:{nom['id']}",)) == 1
              and any(w["kind"] == "nomination" for w in E.work_items(U("hrm1"))))
        check("nomination: HR form is prefilled", b"nomination_id" in H1.get(f"/hr/campaigns/new?nomination={nom['id']}").data)
        r = post(H1, "/hr/campaigns/new", {"campaign_type": "recognition", "title_en": "Demo star of the month",
                                           "body_en": "Thank you.", "aud_scope": "all", "nomination_id": nom["id"]})
        nom = q1("SELECT * FROM hrm_recognition_nominations WHERE id=?", (nom["id"],))
        check("nomination: becomes a recognition draft", nom["status"] == "accepted" and q1(
            "SELECT nominee_employee_id FROM hrm_campaigns WHERE id=?", (nom["campaign_id"],))["nominee_employee_id"] == emp["e2"])
        E.nominate(U("e1"), MultiDict({"nominee_employee_id": emp["e3"], "reason": "Always on time."}))
        n2 = q1("SELECT id FROM hrm_recognition_nominations WHERE status='pending'")["id"]
        check("nomination: decline needs hrm_engage_manage", post(cli("e1"), f"/hr/recognition/{n2}/decline").status_code == 403)
        post(H1, f"/hr/recognition/{n2}/decline", {"reason": "Already recognised this quarter"})
        check("nomination: declined with reason + the nominator is told",
              q1("SELECT status FROM hrm_recognition_nominations WHERE id=?", (n2,))["status"] == "declined"
              and n_of("SELECT COUNT(*) AS n FROM notifications WHERE target_user='eng.e1' AND ext_key=?",
                       (f"hrm:eng:nom:{n2}:declined",)) == 1)
        # emergency: one row per person (unverified link) + scope-locked accounts reach the check-in
        conn = get_db()
        pr7 = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, location_id, active, is_deleted) "
                           "VALUES ('ENG-PR7','Demo pr7',?,?,1,0)", (dept["ENG-D3"], loc)).lastrowid
        uid["pr7"] = conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at, employee_id) "
                                  "VALUES ('eng.pr7','x','Demo pr7','normal_user',1,'2026-01-01','ENG-PR7')").lastrowid
        uid["itsm"] = conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                                   "VALUES ('eng.itsm','x','Demo itsm','itsm_user',1,'2026-01-01')").lastrowid
        conn.commit()
        conn.close()
        post(H1, "/hr/emergency-admin", {"title": "Demo gas leak drill", "message": "Go to the car park.",
                                         "severity": "critical", "aud_scope": "all"})
        eid2 = q1("SELECT id FROM hrm_emergency ORDER BY id DESC")["id"]
        rows7 = [dict(r) for r in [q1("SELECT * FROM hrm_emergency_acks WHERE emergency_id=? AND employee_id=?", (eid2, pr7))]]
        check("emergency: unverified account answers on its employee's row (flagged)",
              rows7[0]["user_id"] == uid["pr7"] and rows7[0]["link_unverified"] == 1)
        check("emergency: ... and is not listed a second time", n_of(
            "SELECT COUNT(*) AS n FROM hrm_emergency_acks WHERE emergency_id=? AND user_id=?", (eid2, uid["pr7"])) == 1)
        post(cli("pr7"), f"/hr/emergency/{eid2}/respond", {"status": "safe"})
        check("emergency: their 'I am safe' marks the employee row", q1(
            "SELECT status FROM hrm_emergency_acks WHERE emergency_id=? AND employee_id=?", (eid2, pr7))["status"] == "safe")
        from app.services import bell_scope
        conn = get_db()
        try:
            iv = [r for r in bell_scope.bell_rows(conn, U("itsm"), limit=50) if r.get("ext_key", "").startswith("hrm:eng:emg:")]
            other = [r for r in bell_scope.bell_rows(conn, U("itsm"), limit=50) if r.get("module") == "hrm"
                     and not r.get("ext_key", "").startswith("hrm:eng:emg:")]
        finally:
            conn.close()
        check("emergency: a scope-locked (itsm_user) account sees its alert in the bell", len(iv) == 1 and not other, (iv, other))
        IT = cli("itsm")
        check("emergency: ... can open the check-in page", IT.get("/hr/emergency").status_code == 200)
        post(IT, f"/hr/emergency/{eid2}/respond", {"status": "safe"})
        check("emergency: ... and answer it", q1("SELECT status FROM hrm_emergency_acks WHERE emergency_id=? AND user_id=?",
                                                 (eid2, uid["itsm"]))["status"] == "safe")
        check("emergency: other HR pages stay closed to it", IT.get("/hr/policies").status_code == 302)
        post(H1, f"/hr/emergency-admin/{eid2}/close")

        # ================================================================ render every page
        qid = SV.survey_detail(small, "en")["questions"][0]["id"]
        pages_hr = ["/hr/campaigns", "/hr/campaigns?status=published", "/hr/campaigns/new", f"/hr/campaigns/{cid}",
                    f"/hr/campaigns/{ev}", "/hr/policies-admin", "/hr/policies-admin?status=active", "/hr/policies-admin/new",
                    f"/hr/policies-admin/{pid}", f"/hr/policies-admin/versions/{v1}", f"/hr/policies-admin/versions/{v2}",
                    f"/hr/policies-admin/versions/{v2}?acks=overdue", "/hr/surveys-admin", "/hr/surveys-admin/new",
                    f"/hr/surveys-admin/{small}", f"/hr/surveys-admin/{small}?q={qid}", f"/hr/surveys-admin/{sid}",
                    f"/hr/surveys-admin/{sid}/results", f"/hr/surveys-admin/{sall}/results",
                    f"/hr/surveys-admin/{sid3}/results", "/hr/emergency-admin", f"/hr/emergency-admin/{eid}",
                    f"/hr/emergency-admin/{eid}?show=help", "/hr/", "/hr/approvals", "/my-work"]
        ok, draft_c = E.campaign_save(MultiDict({"campaign_type": "recognition", "title_en": "Demo star", "body_en": "Well done",
                                                "nominee_employee_id": str(emp["e2"]), "aud_scope": "all"}), U("hrm1"))
        pages_hr += [f"/hr/campaigns/{draft_c}", f"/hr/campaigns/{draft_c}/edit"]
        for url in pages_hr:
            r = H1.get(url)
            check(f"render HR {url}", r.status_code == 200, r.status_code)
        check("render: news item with the acknowledgement", cli("e2").get(f"/hr/news/{cack}").status_code == 200)
        pages_hr += ["/hr/recognition", f"/hr/campaigns/{cack}", f"/hr/surveys-admin/{ssch}",
                     f"/hr/policies-admin/versions/{v3}", f"/hr/emergency-admin/{eid2}"]
        for url in pages_hr[-5:]:
            r = H1.get(url)
            check(f"render HR {url}", r.status_code == 200, r.status_code)
        check("render: recognition page for a manager", cli("e1").get("/hr/recognition").status_code == 200)
        pages_emp = ["/hr/news", f"/hr/news/{cid}", f"/hr/news/{ev}", "/hr/policies", f"/hr/policies/{v2}", "/hr/surveys",
                     f"/hr/surveys/{sall}", "/hr/emergency", "/hr/notifications", "/hr/notifications?unread=1",
                     "/hr/me", "/hr/me?easy=1", "/my-work"]
        for url in pages_emp:
            r = cli("e6").get(url, follow_redirects=True)
            check(f"render employee {url}", r.status_code == 200, r.status_code)
        check("easy mode -> /hr/me?easy=1", "easy=1" in cli("e6").get("/hr/easy").headers.get("Location", ""))
        if today.day <= 28:
            from flask import g, has_app_context
            if has_app_context():           # one outer context here: g outlives a request, unlike on the server
                g.pop("eng_widget", None)
            check("hub shows the celebrations widget", b"hrm.eng.cel.title" in H1.get("/hr/").data)
        E.campaign_submit(draft_c, U("hrm1"))
        r = H2.get("/hr/approvals")
        check("approvals inbox lists + labels the campaign", b"hrm.proc.p9_campaign" in r.data and
              f"/hr/campaigns/{draft_c}".encode() in r.data)

    i18n_check()
    print()
    print(("FAILED: " + ", ".join(FAIL)) if FAIL else "ALL OK")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

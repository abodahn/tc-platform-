"""HR lane G — compliance audits + the anonymous ethics channel self-test.

    python -m app.hrm.compliance.tests_compliance

Throw-away SQLite DB, synthetic data only. Covers: an audit created from HR is the same record
app/compliance shows; the standard labour/safety checklist (no duplicates); a non-compliant item
raising a finding; corrective actions with owners (bell, owner-only list, done needs a note); a
finding cannot close while its actions are open; permissions on every write. Ethics: the report
row has no column that could identify the reporter, the key is stored only as a salted hash, no
audit row or bell at submission, the key never travels in a URL, follow-up and replies by key,
the private note never reaches the reporter, the officer's actions are audited under the
officer, one aggregated daily bell, closed reports take no more replies, and every page renders.
"""
import hashlib
import re
import sys

from app.hrm.er.tests_er import FAIL, check, make_world, render_all


def run():
    app, uid, emp, client, q1, U = make_world("hrm_cmpl_")
    D = {"_csrf": "tok"}
    with app.app_context():
        from app.db import get_db
        from app.compliance import services as cmp
        from app.hrm.compliance import services as C
        cx = get_db()
        cx.execute("UPDATE users SET extra_perms=? WHERE username='g.cmpl'",
                   ('["hrm_ethics_view", "hrm_ethics_manage", "hrm_self"]',))
        cx.commit()
        cx.close()
    cm, eth, w1, plain, owner, hrm, aud, spec = (client(n) for n in ("g.cmpl", "g.eth", "g.w1", "g.plain", "g.owner",
                                                                     "g.hrm", "g.aud", "g.spec"))
    with app.app_context():
        # ---- audits on app/compliance records -------------------------------------------------
        rv = cm.post("/hr/compliance/audits/new", data=dict(D, scheme="amfori BSCI", status="planned", site="Demo plant",
                                                            scheduled_date="2026-12-10"))
        aid = q1("SELECT id FROM cmp_audits ORDER BY id DESC LIMIT 1")["id"]
        check("HR compliance creates an audit", rv.status_code == 302 and f"/hr/compliance/audits/{aid}" in rv.location)
        check("it is the same record the Compliance module lists", any(a["id"] == aid for a in cmp.list_audits()))
        check("unknown scheme refused", C.create_audit(U("g.cmpl"), {"scheme": "Made-up", "status": "planned"})[1]
              == "hrm.cmpl.err.bad_input")
        n_aud = q1("SELECT COUNT(*) AS n FROM cmp_audits")["n"]
        check("a plain user cannot create audits", plain.post("/hr/compliance/audits/new", data=dict(D, scheme="WRAP",
              status="planned")).status_code in (302, 403) and q1("SELECT COUNT(*) AS n FROM cmp_audits")["n"] == n_aud)
        check("a plain user cannot list audits", plain.get("/hr/compliance/audits").status_code == 403)
        cm.post(f"/hr/compliance/audits/{aid}", data=dict(D, status="in_progress", site="Demo plant", conducted_date="2026-11-29"))
        check("audit updated (scheme kept)", q1("SELECT status, scheme FROM cmp_audits WHERE id=?", aid)
              == {"status": "in_progress", "scheme": "amfori BSCI"})
        check("a viewer cannot update", aud.post(f"/hr/compliance/audits/{aid}", data=dict(D, status="cancelled")).status_code
              == 302 and q1("SELECT status FROM cmp_audits WHERE id=?", aid)["status"] == "in_progress")

        # ---- checklist -> finding -> actions -------------------------------------------------
        cm.post(f"/hr/compliance/audits/{aid}/checklist", data=dict(D, standard="1"))
        n = q1("SELECT COUNT(*) AS n FROM hrm_cmpl_checklist WHERE audit_id=?", aid)["n"]
        check("standard checklist added", n == len(C.STANDARD))
        cm.post(f"/hr/compliance/audits/{aid}/checklist", data=dict(D, standard="1"))
        check("adding it twice does not duplicate", q1("SELECT COUNT(*) AS n FROM hrm_cmpl_checklist WHERE audit_id=?", aid)["n"] == n)
        cm.post(f"/hr/compliance/audits/{aid}/checklist", data=dict(D, area="social", item="Demo dormitory check"))
        cm.post(f"/hr/compliance/audits/{aid}/checklist", data=dict(D, area="Buyer CoC", item="Demo buyer item"))
        page = cm.get(f"/hr/compliance/audits/{aid}").get_data(as_text=True)
        check("a free-text area is shown as text, never as a raw i18n key (QA crawl)",
              "hrm.cmpl.area.Buyer" not in page and "Buyer CoC" in page and 'data-i18n="hrm.cmpl.area.social"' in page)
        it = q1("SELECT id FROM hrm_cmpl_checklist WHERE item='std:fire_exits_clear' AND audit_id=?", aid)["id"]
        cm.post(f"/hr/compliance/checklist/{it}", data=dict(D, result="non_compliant", note="Exit 3 blocked by cartons (demo)",
                                                           raise_finding="1", severity="major"))
        row = q1("SELECT * FROM hrm_cmpl_checklist WHERE id=?", it)
        f = q1("SELECT * FROM cmp_findings WHERE id=?", row["finding_id"]) if row["finding_id"] else None
        check("non-compliant item raises a major finding on the audit", row["result"] == "non_compliant" and f
              and f["audit_id"] == aid and f["severity"] == "major" and f["status"] == "open", (row, f))
        cm.post(f"/hr/compliance/checklist/{it}", data=dict(D, result="non_compliant", raise_finding="1"))
        check("the same item never raises a second finding", q1("SELECT COUNT(*) AS n FROM cmp_findings WHERE audit_id=?", aid)["n"] == 1)
        cm.post(f"/hr/compliance/findings/{f['id']}/actions", data=dict(D, description="Clear and mark exit 3 (demo)",
                                                                       owner_user_id=uid["g.owner"], due_date="2026-12-05"))
        act = q1("SELECT * FROM hrm_cmpl_actions WHERE finding_id=?", f["id"])
        check("corrective action with an owner; finding in progress", act and act["owner_user_id"] == uid["g.owner"]
              and q1("SELECT status FROM cmp_findings WHERE id=?", f["id"])["status"] == "in_progress")
        check("the owner is notified", q1("SELECT 1 AS x FROM notifications WHERE target_user='g.owner' AND ext_key LIKE ?",
                                          f"hrm:cmpl:act:{act['id']}%"))
        cm.post(f"/hr/compliance/findings/{f['id']}", data=dict(D, status="closed", evidence="x"))
        check("a finding cannot close while its actions are open",
              q1("SELECT status FROM cmp_findings WHERE id=?", f["id"])["status"] == "in_progress")
        cm.post(f"/compliance/findings/{f['id']}/status", data=dict(D, status="closed", evidence="x"))
        check("... not from the Compliance module's own page either",
              q1("SELECT status FROM cmp_findings WHERE id=?", f["id"])["status"] == "in_progress"
              and cmp.set_finding_status(f["id"], "verified", None, U("g.cmpl")) is False)
        C.add_finding(U("g.cmpl"), aid, {"finding": "Demo wage-slip finding", "severity": "minor"})
        f2 = q1("SELECT id FROM cmp_findings WHERE finding='Demo wage-slip finding'")["id"]
        C.add_action(U("g.cmpl"), f2, {"description": "Other owner's demo action", "owner_user_id": str(uid["g.w1"]),
                                       "due_date": "2026-12-20"})
        page = owner.get("/hr/compliance/audits").get_data(as_text=True)
        check("the owner sees their own actions, not the audit list", "Clear and mark exit 3" in page and "Demo plant" not in page)
        page = owner.get(f"/hr/compliance/audits/{aid}").get_data(as_text=True)
        check("the owner opens the audit they work on, seeing only their own finding and action",
              "Clear and mark exit 3" in page and "Demo wage-slip finding" not in page
              and "Other owner's demo action" not in page and 'data-i18n="hrm.cmpl.checklist"' not in page)
        check("another user cannot open it", plain.get(f"/hr/compliance/audits/{aid}").status_code == 403)
        check("my-work: the owner has a compliance action", any(k == "hrm.cmpl.mw.actions" for k, *_ in C.work_items(U("g.owner"))))
        check("done needs a note", C.done_action(U("g.owner"), act["id"], "")[1] == "hrm.cmpl.err.done_note")
        check("someone else cannot close the action", C.done_action(U("g.plain"), act["id"], "x")[1] == "hrm.cmpl.err.not_found")
        owner.post(f"/hr/compliance/actions/{act['id']}", data=dict(D, done_note="Exit cleared and marked (demo)"))
        check("once the action is done the owner's access ends", owner.get(f"/hr/compliance/audits/{aid}").status_code == 403)
        cm.post(f"/hr/compliance/findings/{f['id']}", data=dict(D, status="closed", evidence="Photo ref DEMO-1"))
        check("finding closes once its actions are done", q1("SELECT status FROM cmp_findings WHERE id=?", f["id"])["status"] == "closed")
        check("search (HR compliance without cmp_view) finds the audit",
              C.search(dict(U("g.cmpl"), role="hr_auditor", extra_perms=None), "bsci") != [])
        check("search: nothing for a plain user", C.search(U("g.plain"), "bsci") == [])

        # ---- ethics: anonymous by construction -----------------------------------------------
        cols = {r["name"] for r in get_db().execute("PRAGMA table_info(hrm_ethics_reports)").fetchall()}
        allowed = {"id", "key_hash", "category", "description", "location_hint", "status", "handler_note",
                   "received_on", "updated_on", "closed_on", "bell_on", "source"}   # source: 'paper' or nothing
        check("the report table has no column that could identify the reporter", cols == allowed, cols - allowed)
        mcols = {r["name"] for r in get_db().execute("PRAGMA table_info(hrm_ethics_msgs)").fetchall()}
        check("the message table neither", mcols == {"id", "report_id", "direction", "body", "sent_on"}, mcols)
        n_audit = q1("SELECT COUNT(*) AS n FROM audit_logs")["n"]
        n_bell = q1("SELECT COUNT(*) AS n FROM notifications")["n"]
        check("a too-short report is refused", C.submit({"category": "fraud", "description": "x"})[1] == "hrm.cmpl.err.eth_required")
        check("an account with no employee link cannot post to the ethics channel",
              plain.post("/hr/ethics", data=dict(D, category="fraud", description="Scripted spam report text")).status_code == 403
              and not q1("SELECT 1 AS x FROM hrm_ethics_reports WHERE description LIKE 'Scripted%'"))
        rv = w1.post("/hr/ethics", data=dict(D, category="harassment", location_hint="Demo finishing",
                                             description="A supervisor shouts at the new operators (demo text)"))
        html = rv.get_data(as_text=True)
        m = re.search(r"ETH-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}", html)
        key = m.group(0) if m else ""
        check("the reporter gets a case key once, page not cached", rv.status_code == 200 and key
              and "no-store" in rv.headers.get("Cache-Control", ""))
        r = q1("SELECT * FROM hrm_ethics_reports ORDER BY id DESC LIMIT 1")
        check("only a salted hash of the key is stored", r["key_hash"] != key and key not in str(r)
              and r["key_hash"] == hashlib.sha256(("tc-ethics:" + key).encode()).hexdigest())
        check("nothing in the row names the reporter", all(v is None or ("g.w1" not in str(v) and str(uid["g.w1"]) != str(v))
                                                           for k, v in r.items() if k != "id"))
        check("only the day is kept", len(r["received_on"]) == 10)
        check("no audit row at submission", q1("SELECT COUNT(*) AS n FROM audit_logs")["n"] == n_audit)
        check("no bell at submission (it would carry the time)", q1("SELECT COUNT(*) AS n FROM notifications")["n"] == n_bell)
        check("GET with the key in the URL shows nothing", "supervisor shouts" not in
              w1.get(f"/hr/ethics/follow?key={key}").get_data(as_text=True))
        rv = spec.post("/hr/ethics/follow", data=dict(D, key=key.lower()))
        check("anyone holding the key follows up (case-insensitive)", rv.status_code == 200 and "hrm.cmpl.es.received"
              in rv.get_data(as_text=True) and "no-store" in rv.headers.get("Cache-Control", ""))
        check("a wrong key finds nothing", C.follow("ETH-AAAA-AAAA-AAAA-AAAA") is None)

        # ---- the officer ------------------------------------------------------------------------
        check("a plain user has no inbox", plain.get("/hr/ethics/inbox").status_code in (302, 403))
        check("an HR auditor has no inbox", aud.get("/hr/ethics/inbox").status_code in (302, 403))
        check("the ethics officer sees the report", f"#{r['id']}" in
              eth.get("/hr/ethics/inbox").get_data(as_text=True))
        check("HR managers and ER specialists have no ethics inbox (a report may be about them)",
              hrm.get(f"/hr/ethics/reports/{r['id']}").status_code == 403 and spec.get("/hr/ethics/inbox").status_code == 403
              and C.update_report(U("g.hrm"), r["id"], {"status": "closed"}) == "hrm.cmpl.err.forbidden"
              and C.update_report(U("g.spec"), r["id"], {"status": "closed"}) == "hrm.cmpl.err.forbidden")
        eth.post(f"/hr/ethics/reports/{r['id']}", data=dict(D, status="under_review", handler_note="PRIVATE-HANDLER-NOTE",
                                                            reply="Thank you. Which shift was it?"))
        check("officer triages with a private note and a reply", q1("SELECT status FROM hrm_ethics_reports WHERE id=?", r["id"])
              ["status"] == "under_review")
        check("the officer's action is audited under the officer", q1("SELECT username FROM audit_logs WHERE action='hrm_ethics_update' "
                                                                       "ORDER BY id DESC LIMIT 1")["username"] == "g.eth")
        page = w1.post("/hr/ethics/follow", data=dict(D, key=key)).get_data(as_text=True)
        check("the reporter reads the reply but never the private note", "Which shift" in page and "PRIVATE-HANDLER-NOTE" not in page)
        w1.post("/hr/ethics/follow", data=dict(D, key=key, reply="Night shift, line 2 (demo)"))
        check("the reporter replies with the key", q1("SELECT COUNT(*) AS n FROM hrm_ethics_msgs WHERE report_id=? AND "
                                                      "direction='reporter'", r["id"])["n"] == 1)
        nb = lambda: q1("SELECT COUNT(*) AS n FROM notifications WHERE ext_key LIKE 'hrm:eth:%'")["n"]  # noqa: E731
        C.sweep()
        check("a report / reply of today never rings today (the bell would date it)", nb() == 0
              and q1("SELECT bell_on FROM hrm_ethics_reports WHERE id=?", r["id"])["bell_on"] is None)
        with app.app_context():
            cx = get_db()
            cx.execute("UPDATE hrm_ethics_reports SET received_on='2026-01-01', updated_on='2026-01-01' WHERE id=?", (r["id"],))
            cx.commit()
            cx.close()
        C.sweep()
        n1 = nb()
        check("one aggregated bell a day for what arrived before today", n1 >= 1
              and q1("SELECT 1 AS x FROM notifications WHERE target_user='g.eth' AND ext_key LIKE 'hrm:eth:%'"))
        _k2, _ = C.submit({"category": "fraud", "description": "A second demo report submitted today"})
        C.sweep()
        r2 = q1("SELECT * FROM hrm_ethics_reports ORDER BY id DESC LIMIT 1")
        check("a later report of the same day is not swallowed: it waits, unstamped, for tomorrow's bell",
              nb() == n1 and r2["bell_on"] is None)
        check("the daily bell carries no report content", not q1("SELECT 1 AS x FROM notifications WHERE ext_key LIKE 'hrm:eth:%' "
                                                                 "AND (message LIKE '%shout%' OR message LIKE '%harass%')"))
        check("my-work: the officer sees new reports", isinstance(C.work_items(U("g.eth")), list))
        C.update_report(U("g.eth"), r["id"], {"status": "closed"})
        check("a closed report takes no more replies", C.follow_reply(key, "more") == "hrm.cmpl.err.closed")

        # ---- a report that came on paper: typed in by the officer ------------------------------
        rv = eth.post("/hr/ethics/paper", data=dict(D, category="fraud", description="Demo paper report about overtime sheets"))
        pr = q1("SELECT * FROM hrm_ethics_reports WHERE source='paper'")
        pk = re.search(r"ETH(?:-[A-Z0-9]{4}){4}", rv.get_data(as_text=True))
        check("the ethics officer types in a paper report and gets the case key once", rv.status_code == 200 and pr and pk
              and pr["key_hash"] == hashlib.sha256(("tc-ethics:" + pk.group(0)).encode()).hexdigest()
              and "no-store" in rv.headers.get("Cache-Control", ""))
        au = q1("SELECT * FROM audit_logs WHERE action='hrm_ethics_paper'")
        check("... audited under the officer, without the text", au and au["username"] == "g.eth" and "overtime" not in str(au))
        check("... and nobody else may", all(cl.post("/hr/ethics/paper", data=dict(
            D, category="fraud", description="Demo paper attempt")).status_code in (302, 403) for cl in (w1, hrm, spec, plain))
              and not q1("SELECT 1 AS x FROM hrm_ethics_reports WHERE description='Demo paper attempt'"))

        # ---- open major findings are shown on the audit, not hidden by "completed" --------------
        cx = get_db()
        fx = cx.execute("INSERT INTO cmp_findings (audit_id, finding, severity, status, created_at) VALUES (?, 'Demo blocked exit', "
                        "'critical', 'open', '2026-01-01')", (aid,)).lastrowid
        cx.commit()
        seen = "hrm.cmpl.open_major" in cm.get(f"/hr/compliance/audits/{aid}").get_data(as_text=True)
        cx.execute("UPDATE cmp_findings SET status='verified' WHERE audit_id=?", (aid,))
        cx.commit()
        cx.close()
        check("the audit page warns while a major or critical finding is open, and stops once it is solved", fx and seen
              and "hrm.cmpl.open_major" not in cm.get(f"/hr/compliance/audits/{aid}").get_data(as_text=True))

        # ---- every page renders -----------------------------------------------------------------
        ids = {"aid": aid, "iid": it, "fid": f["id"], "act_id": act["id"], "rid": r["id"]}
        render_all(app, ("hrm_cmpl",), ids, [("cmpl", cm), ("eth", eth), ("w1", w1), ("plain", plain), ("owner", owner)],
                   "every compliance / ethics page renders (compliance officer all, others no 5xx)")
        check("Arabic render of the audit page", cm.get(f"/hr/compliance/audits/{aid}?lang=ar").status_code == 200)
        check("the Compliance module's own audit page still renders", cm.get(f"/compliance/audits/{aid}").status_code in (200, 302))

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

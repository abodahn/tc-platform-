# -*- coding: utf-8 -*-
"""
The audit trail is seen by the super admin ONLY (owner, 2026-11-29) — throwaway database.
    python -m app.approvals.tests_audit_gate

For each of the nine audit surfaces: the super admin sees it, nobody else does
(requester, approver, an IT director holding access_admin, maintenance and HR
users), and the pure audit pages / exports answer 404. And the reasons that
used to live only in those trails still reach the people who need them:
(a) the send-back reason, (b) each rung's approver comment, (c) the warehouse
correction (without a price for a reader who may not see one), (d) HR's return
reason on a probation case, (e) why a maintenance test failed.
"""
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="auditgate_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                         # noqa: E402

from app import create_app                                  # noqa: E402
from app.approvals import services as _whs                  # noqa: E402

_whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass
app = create_app()
PASS, FAIL = [], []


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label)
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra and not cond else ""))


def main():
    with app.test_request_context():
        from werkzeug.security import generate_password_hash
        from app.db import get_db, log_audit
        from app.approvals.schema import create_and_seed as proc_seed
        from app.approvals import services as svc, constants as C
        from app.maintenance.schema import create_and_seed as mnt_seed
        from app.maintenance import services as msvc, workflow as mwf
        from app.probation import services as psvc
        from app.probation.constants import Status

        conn = get_db()
        proc_seed(conn)
        mnt_seed(conn)
        conn.commit()

        def mkuser(username, role, lang="en"):
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, role, "
                "is_active, lang_pref, email, created_at) VALUES (?,?,?,?,1,?,?,'2026-01-01')",
                (username, generate_password_hash("x"), username.title(), role, lang,
                 username + "@example.test"))
            conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        def GET(user, url):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            g.pop("user", None)
            r = c.get(url)
            g.pop("user", None)
            return r

        def html(user, url):
            return GET(user, url).get_data(as_text=True)

        sa = mkuser("ag_super", "super_admin")
        itd = mkuser("ag_itdir", "it_director")
        req = mkuser("ag_req", "production_manager")
        req_ar = mkuser("ag_req_ar", "production_manager", "ar")
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            signer[stage] = mkuser("ag_" + stage,
                                   "storekeeper" if stage == "warehouse" else sorted(roles)[0])
        tech = mkuser("ag_tech", "maintenance_technician")
        mmgr = mkuser("ag_mmgr", "maintenance_manager")
        hr = mkuser("ag_hr", "hr_probation_admin")
        svc.set_budget("Production", 10000000)

        # ------------------------------------------------------------------
        print("\n--- 1. procurement request: audit trail + reasons a/b/c ----------")
        pid, _ = svc.create_pr({"title": "Audit gate", "department": "Production", "currency": "EGP"},
                               [{"item": "Needle: DBx1", "unit": "Pcs", "qty": 2, "unit_price": 0}],
                               req, submit=False, priced=False)
        good, msg = svc.submit_pr(pid, req)
        assert good, msg

        def cur_step():
            return dict(conn.execute(
                "SELECT s.* FROM pr_steps s JOIN pr_requests p ON p.id=s.pr_id "
                "WHERE s.pr_id=? AND s.seq=p.current_seq AND s.status='pending' LIMIT 1",
                (pid,)).fetchone())

        first = cur_step()
        line = conn.execute("SELECT id FROM pr_items WHERE pr_id=?", (pid,)).fetchone()["id"]
        if first["stage"] in C.WAREHOUSE_STAGES:
            good, msg = svc.warehouse_revise(pid, {line: 3}, {}, signer[first["stage"]],
                                             fields={line: {"last_order_price": 987.5}})
            ok("warehouse revised the quantity (and a last-order price)", good, msg)
            bell = " ".join(r["message"] or "" for r in conn.execute(
                "SELECT message FROM notifications WHERE title LIKE 'Quantity corrected%'"))
            ok("(c) the requester's bell tells the qty change but not the last-order price",
               "qty 2 → 3" in bell and "987.5" not in bell, bell)
        good, msg = svc.act_on_step(pid, signer[first["stage"]], "approve", comment="zz first look")
        assert good, msg
        second = cur_step()
        good, msg = svc.send_back(pid, first["seq"], "zz recount the gloves", signer[second["stage"]])
        ok("sent back to the first rung", good, msg)
        conn.commit()
        page = "/procurement/pr/%d" % pid
        b_html = html(req, page)
        ok("(a) requester sees the send-back banner with its reason",
           'id="prSentBack"' in b_html and "zz recount the gloves" in b_html
           and 'data-i18n="proc.sentback_label"' in b_html)
        ok("(a) ...naming both rungs, without the withdrawn-signatures tail",
           "withdrawn:" not in b_html.split('id="prSentBack"', 1)[-1].split("</div>\n</div>", 1)[0])
        good, msg = svc.act_on_step(pid, signer[first["stage"]], "approve",
                                    comment="zz recounted, three is right")
        assert good, msg
        conn.commit()

        s_html = html(sa, page)
        ok("super admin: the audit trail renders", 'data-i18n="proc.timeline"' in s_html
           and "zz recount the gloves" in s_html)
        # owner 2026-12-06: the Warehouse Manager sees the trail too — no IPs, and
        # money details only under the money rule
        whm = mkuser("ag_whm_view", "warehouse_manager")
        w_html = html(whm, page)
        ok("warehouse manager: the audit trail renders (steps, who, when)",
           'data-i18n="proc.timeline"' in w_html and 'class="atr-step"' in w_html)
        _trail = w_html.split('data-i18n="proc.timeline"', 1)[-1]
        _mv = svc.money_view(whm, dict(conn.execute("SELECT * FROM pr_requests WHERE id=?", (pid,)).fetchone()),
                             [dict(r) for r in conn.execute("SELECT * FROM pr_steps WHERE pr_id=?", (pid,))])
        ok("warehouse manager: a non-money detail (the send-back reason) is shown",
           "zz recount the gloves" in _trail)
        ok("warehouse manager: a price in the trail only under the money rule (%r)" % _mv,
           _mv == "full" or "987.5" not in _trail)
        ok("warehouse manager: no IP addresses in it", 'class="atr-ip"' not in w_html)
        _appr = next((s for s in (second["stage"], first["stage"]) if s != "warehouse_manager"),
                     "purchasing")
        for who, u in (("requester", req), ("approver (%s)" % _appr, signer[_appr]),
                       ("it_director (access_admin)", itd)):
            r = GET(u, page)
            h = r.get_data(as_text=True)
            ok("%s: no audit trail on the request" % who,
               r.status_code in (200, 403) and 'data-i18n="proc.timeline"' not in h
               and 'class="tl-act"' not in h, r.status_code)
        r_html = html(req, page)
        ok("(a) once that rung has signed again and the request moved on, the banner is gone",
           'id="prSentBack"' not in r_html)
        ok("(b) requester sees the approver's rung comment", "zz recounted, three is right" in r_html
           and 'class="sname scomment"' in r_html)
        if first["stage"] in C.WAREHOUSE_STAGES:
            ok("(c) requester does NOT see the warehouse correction (super admin only)",
               'id="prWhRevised"' not in r_html and 'data-i18n="proc.whrev_label"' not in r_html)
            ok("(c) the super admin sees the warehouse correction", 'id="prWhRevised"' in s_html
               and "qty 2 → 3" in s_html)
            ok("(c) the super admin does see the price in the correction",
               "last order price" in s_html.split('id="prWhRevised"', 1)[-1].split("Approval ladder", 1)[0])
        conn.execute("UPDATE pr_requests SET requester=? WHERE id=?", (req_ar["username"], pid))
        conn.commit()
        a_html = html(req_ar, page)
        ok("Arabic requester: RTL page, no warehouse correction, no trail",
           'dir="rtl"' in a_html and 'id="prWhRevised"' not in a_html
           and 'data-i18n="proc.timeline"' not in a_html)
        # a later submission makes an older send-back history, not a banner
        conn.execute("UPDATE pr_requests SET requester=? WHERE id=?", (req["username"], pid))
        svc.audit(conn, pid, req["username"], "submitted", "resubmitted")
        conn.commit()
        ok("(a) a send-back from before the latest submission is not shown",
           'id="prSentBack"' not in html(req, page))
        rs = svc.pr_reasons([{"action": "sent_back", "actor": "x", "created_at": "2026-11-29 10:00:00",
                              "detail": "Sent back from Finance to Warehouse — wrong qty | withdrawn: "
                                        "Warehouse (bob)"}], {"status": "pending"}, False)
        ok("pr_reasons parses stages + reason and drops the withdrawn tail",
           rs["sent_back"] and rs["sent_back"]["reason"] == "wrong qty"
           and rs["sent_back"]["to"] == "warehouse", rs)
        for item in ("Needle: DBx1", "Thread: polyester 40/2"):
            rs = svc.pr_reasons([{"action": "warehouse_revised",
                                  "detail": "%s: last order price — → 987.5; qty 2 → 3 | "
                                            "Gloves: last order price — → 4321.5" % item}],
                                {"status": "pending"}, False)
            ok("(c) a colon in the item name (%s) does not leak the price" % item,
               rs["wh_revised"][0]["lines"] == ["%s: qty 2 → 3" % item], rs)
        rs = svc.pr_reasons([{"action": "signatures_recollected", "actor": "x",
                              "detail": "Re-priced: the commercial terms changed (total: 1.00 -> "
                                        "9.00), so these signatures are withdrawn and must be "
                                        "given again: CFO (bob)"}], {"status": "pending"}, False)
        ok("re-collected signatures: noted without amounts or usernames for an unpriced reader",
           rs["recollected"] and rs["recollected"]["why"] == "Re-priced: the commercial terms changed", rs)
        ok("...the warehouse-qty form too",
           svc.pr_reasons([{"action": "signatures_recollected", "detail": "The quantity changed "
                            "after pricing, so the total moved to 9.00. Signatures already given "
                            "above this rung are withdrawn: CFO (bob)"}], {"status": "pending"},
                          False)["recollected"]["why"] == "The quantity changed after pricing")
        ok("...and with the why for a priced reader",
           "total: 1.00 -> 9.00" in svc.pr_reasons(
               [{"action": "signatures_recollected", "detail": "Re-priced: the commercial terms "
                 "changed (total: 1.00 -> 9.00), so these signatures are withdrawn: CFO (bob)"}],
               {"status": "pending"}, True)["recollected"]["why"])
        ok("pr_reasons: no banner once the request is no longer pending",
           svc.pr_reasons([{"action": "sent_back", "detail": "Sent back from A to B — r"}],
                          {"status": "approved"}, True)["sent_back"] is None)

        # ------------------------------------------------------------------
        print("\n--- 2. Admin Center 'Audit Logs' ---------------------------------")
        log_audit("ag_super", "zz_admin_probe", "zz admin probe detail", "")
        h = html(sa, "/admin/")
        ok("super admin: tab, count card and rows", 'data-tab="audit"' in h and 'id="auditBody"' in h
           and "zz_admin_probe" in h)
        r = GET(itd, "/admin/")
        h = r.get_data(as_text=True)
        ok("it_director: Admin Center opens without the audit tab, card or rows",
           r.status_code == 200 and 'data-tab="audit"' not in h and 'id="auditBody"' not in h
           and "zz_admin_probe" not in h, r.status_code)

        ok("admin backup ZIP (all audit tables): super admin 200, it_director 404",
           GET(sa, "/admin/backup.zip").status_code == 200
           and GET(itd, "/admin/backup.zip").status_code == 404)
        ok("...and the it_director's Admin Center has no backup button",
           "backup.zip" not in html(itd, "/admin/") and "backup.zip" in html(sa, "/admin/"))

        # ------------------------------------------------------------------
        print("\n--- 3. /reports/audit and its exports ----------------------------")
        ok("super admin: the audit report opens and exports",
           GET(sa, "/reports/audit").status_code == 200
           and GET(sa, "/reports/audit.csv").status_code == 200)
        ok("super admin: the reports catalogue lists it", "/reports/audit" in html(sa, "/reports"))
        ok("it_director: /reports/audit is 404", GET(itd, "/reports/audit").status_code == 404)
        for fmt in ("csv", "xlsx", "pdf"):
            ok("it_director: /reports/audit.%s is 404" % fmt,
               GET(itd, "/reports/audit.%s" % fmt).status_code == 404)
        h = html(itd, "/reports")
        ok("it_director: the catalogue no longer lists it, other reports still do",
           "/reports/audit" not in h and "/reports/users" in h)

        # ------------------------------------------------------------------
        print("\n--- 4. account security history + registration email log ----------")
        page = "/admin/registrations/%d" % req["id"]
        ok("super admin: security history panel", 'data-i18n="acc.admin.history"' in html(sa, page))
        r = GET(itd, page)
        ok("it_director (users_view_security_audit): page opens, no security history",
           r.status_code == 200 and 'data-i18n="acc.admin.history"' not in r.get_data(as_text=True),
           r.status_code)
        ok("email log: super admin 200, it_director 404",
           GET(sa, "/admin/registrations/email-log").status_code == 200
           and GET(itd, "/admin/registrations/email-log").status_code == 404)
        ok("...and the registrations list hides the link from the it_director",
           "registrations/email-log" not in html(itd, "/admin/registrations")
           and "registrations/email-log" in html(sa, "/admin/registrations"))

        # ------------------------------------------------------------------
        print("\n--- 5. procurement Workflow change log ---------------------------")
        svc._wf_audit(conn, "ag_super", "wf_probe", "zz wf probe change")
        conn.commit()
        ok("super admin: change log with the row", 'data-i18n="pwf.log"' in html(sa, "/procurement/workflow")
           and "zz wf probe change" in html(sa, "/procurement/workflow"))
        for who, u in (("requester", req), ("it_director (proc_admin)", itd)):
            r = GET(u, "/procurement/workflow")
            h = r.get_data(as_text=True)
            ok("%s: workflow page opens without the change log" % who,
               r.status_code == 200 and 'data-i18n="pwf.log"' not in h
               and "zz wf probe change" not in h, r.status_code)
        ok("workflow_view(with_log=False) does not read the log",
           svc.workflow_view(None, "en", with_log=False)["log"] == []
           and svc.workflow_view(None, "en")["log"])

        # ------------------------------------------------------------------
        print("\n--- 6. maintenance ticket timeline + (e) failed test ---------------")
        tid, err = msvc.create_ticket({"description": "zz oil leak", "priority": "medium",
                                       "allow_duplicate": True}, mmgr)
        assert tid, err
        conn.execute("UPDATE mnt_tickets SET status='testing' WHERE id=?", (tid,))
        conn.commit()
        good, msg = msvc.record_test(tid, {"test_result": "fail", "reason": "zz still leaking oil"}, mmgr)
        ok("the test was recorded as failed", good, msg)
        page = "/maintenance/tickets/%d" % tid
        ok("super admin: ticket timeline", 'data-i18n="m.timeline"' in html(sa, page))
        for who, u in (("technician", tech), ("maintenance manager", mmgr), ("it_director", itd)):
            r = GET(u, page)
            h = r.get_data(as_text=True)
            ok("%s: ticket opens, no timeline, failed-test reason shown" % who,
               r.status_code == 200 and 'data-i18n="m.timeline"' not in h
               and 'id="mTestFailed"' in h and "zz still leaking oil" in h, r.status_code)
        conn.execute("UPDATE mnt_tickets SET status='testing' WHERE id=?", (tid,))
        conn.commit()
        good, msg = msvc.record_test(tid, {"test_result": "pass", "safety_check": "ok"}, mmgr)
        ok("a later passed test retires the failed-test note",
           good and 'id="mTestFailed"' not in html(tech, page), msg)

        # ------------------------------------------------------------------
        print("\n--- 7. maintenance Workflow change log ---------------------------")
        mwf._write_audit(conn, sa, "setting_set", "mnt_setting", "1", "2", "zz_mwf_probe")
        conn.commit()
        h = html(sa, "/maintenance/workflow")
        ok("super admin: change log", 'data-i18n="mwf.changelog"' in h and "zz_mwf_probe" in h)
        for who, u in (("technician", tech), ("it_director (maint_admin)", itd)):
            r = GET(u, "/maintenance/workflow")
            h = r.get_data(as_text=True)
            ok("%s: workflow page opens without the change log" % who,
               r.status_code == 200 and 'data-i18n="mwf.changelog"' not in h
               and "zz_mwf_probe" not in h, r.status_code)

        # ------------------------------------------------------------------
        print("\n--- 8. probation workflow timeline + (d) returned by HR ------------")
        emp = conn.execute("SELECT id FROM prob_employees ORDER BY id LIMIT 1").fetchone()["id"]
        cid, err = psvc.create_case(sa, emp)
        assert cid, err
        ev = conn.execute("SELECT id FROM prob_evaluations WHERE case_id=?", (cid,)).fetchone()
        crits = [r["criterion_key"] for r in conn.execute(
            "SELECT criterion_key FROM prob_scores WHERE evaluation_id=?", (ev["id"],)).fetchall()]
        form = {"score_" + k: "4" for k in crits}
        form.update({"manager_comments": "Good", "final_recommendation": "confirm"})
        psvc.save_evaluation(cid, form, sa)
        good, errs = psvc.submit(cid, sa)
        assert good, errs
        good, errs = psvc.hr_decide(cid, sa, "return", reason="zz fix the attendance score")
        ok("HR returned the evaluation", good, errs)
        st = conn.execute("SELECT status FROM prob_evaluations WHERE case_id=? ORDER BY id DESC",
                          (cid,)).fetchone()["status"]
        ok("...it is in the returned state", st == Status.RETURNED, st)
        page = "/hr/probation/cases/%d" % cid
        h = html(sa, page)
        ok("super admin: workflow timeline", 'data-i18n="prob.section.timeline"' in h)
        r = GET(hr, page)
        h = r.get_data(as_text=True)
        ok("HR user: case opens, no timeline, 'Returned by HR' banner with the reason",
           r.status_code == 200 and 'data-i18n="prob.section.timeline"' not in h
           and 'id="probReturned"' in h and "zz fix the attendance score" in h, r.status_code)
        psvc.save_evaluation(cid, form, sa)
        good, errs = psvc.submit(cid, sa)
        assert good, errs
        h = html(hr, page)
        ok("(d) resubmitted: the old return reason is no longer a banner", 'id="probReturned"' not in h)
        good, errs = psvc.hr_decide(cid, sa, "reject", reason="zz not confirmed: attendance")
        assert good, errs
        h = html(hr, page)
        ok("(d) HR's not-confirm reason is shown", 'id="probReturned"' in h
           and 'data-i18n="prob.not_confirmed_by_hr"' in h and "zz not confirmed: attendance" in h)
        good, errs = psvc.admin_reopen(cid, sa, "zz reopened for a second look")
        ok("admin reopened the case", good, errs)
        h = html(hr, page)
        ok("(d) after a reopen the banner carries the reopen reason, not the old one",
           'data-i18n="prob.reopened_by_admin"' in h and "zz reopened for a second look" in h
           and "zz not confirmed: attendance" not in h and "[ADMIN REOPEN]" not in h)

        # ------------------------------------------------------------------
        print("\n--- 9. item master change history --------------------------------")
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('ZZ-1','Probe','Pcs',1)")
        item = conn.execute("SELECT id FROM proc_items WHERE code='ZZ-1'").fetchone()["id"]
        conn.commit()
        log_audit("ag_super", "catalogue_edit", "#%d — zz item probe change" % item, "")
        page = "/procurement/items?edit=%d" % item
        h = html(sa, page)
        ok("super admin: change history", 'data-i18n="items.history"' in h and "zz item probe change" in h)
        r = GET(signer["warehouse"], page)       # storekeeper holds proc_catalogue
        h = r.get_data(as_text=True)
        ok("storekeeper: item editor opens without the change history",
           r.status_code == 200 and 'data-i18n="items.history"' not in h
           and "zz item probe change" not in h, r.status_code)
        conn.close()

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    if FAIL:
        print("FAILED:\n  - " + "\n  - ".join(FAIL))
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if main() else 1)

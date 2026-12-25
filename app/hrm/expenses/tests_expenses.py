"""HR lane F: expense claims (lines, receipts, limits, manager -> finance approval, payroll hand-off).

    python -m app.hrm.expenses.tests_expenses

Throw-away SQLite DB, synthetic demo data only (no real people, IDs or amounts).
"""
import io
import sys

from app.hrm.comp.tests_comp import clients, make_app, roster

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


class Up:
    """A minimal werkzeug FileStorage stand-in for the service layer."""
    def __init__(self, data, name, mime):
        self._b, self.filename, self.mimetype = io.BytesIO(data), name, mime

    def read(self, n=-1):
        return self._b.read(n)


def run():
    app = make_app("hrmexp_")
    with app.app_context():
        from app.db import get_db
        from app.hrm import workflow as wf
        from app.hrm.comp.common import decorate_tasks, today
        from app.hrm.expenses import services as X
        from app.hrm.payroll import ledgers
        from app.security import user_has_permission

        c = get_db()
        emp, uid = roster(c, {
            "EX-0": (None, "9000", None, "2020-01-01", True),       # line manager
            "EX-1": (None, "5000", "EX-0", "2024-01-01", True),
            "EX-2": (None, "4000", "EX-0", "2024-01-01", True),
            "EX-3": (None, "7000", None, "2024-01-01", True),       # a finance officer's own file
            "EX-4": (None, "3000", "EX-3", "2024-01-01", True),     # reports to that finance officer
        }, {"ex.e1": ("normal_user", "EX-1"), "ex.e2": ("normal_user", "EX-2"), "ex.mgr": ("normal_user", "EX-0"),
            "ex.e4": ("normal_user", "EX-4"), "ex.fin3": ("finance_payroll", None),
            "ex.fin": ("finance_payroll", "EX-3"), "ex.fin2": ("finance_payroll", None),
            "ex.hrp": ("hr_personnel", None), "ex.pmgr": ("payroll_manager", None), "ex.plain": ("normal_user", None)})
        period = today()[:7]
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES (?, 'open')", (period,))
        c.execute("INSERT INTO hrm_pay_periods (period, status) VALUES ('2020-01', 'locked')")
        c.commit()
        cl = clients(app, uid)

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

        def claim(cid):
            return X._claim(c, cid)

        def task_for(name, cid):
            inst = claim(cid)["wf_instance_id"]
            return next((t for t in wf.pending_for(U(name)) if t["instance_id"] == inst), None)

        cats = {r["code"]: dict(r) for r in c.execute("SELECT * FROM hrm_exp_categories").fetchall()}
        check("categories: seeded with limits blocked (needs HR / Finance confirmation)",
              cats and all(x["limit_status"] == "blocked" and not x["line_limit"] for x in cats.values()), cats.keys())
        travel, meals = cats["travel"]["id"], cats["meals"]["id"]

        # ---- categories / limits ---------------------------------------------------------------
        check("category: HR personnel (view) cannot set a limit",
              X.save_category(U("ex.hrp"), meals, {"line_limit": "100", "limit_status": "active"})[1]
              == "hrm.exp.err.forbidden")
        check("category: 'active' without a date refused",
              X.save_category(U("ex.fin"), meals, {"line_limit": "100", "limit_status": "active", "active": "1",
                                                   "receipt_required": "1"})[1] == "hrm.exp.err.limit_incomplete")
        check("category: a blocked limit value is stored but not enforced",
              X.save_category(U("ex.fin"), meals, {"line_limit": "100", "limit_status": "blocked", "active": "1",
                                                   "receipt_required": "1"})[1] is None
              and X.limit_of(dict(c.execute("SELECT * FROM hrm_exp_categories WHERE id=?", (meals,)).fetchone()),
                             today()) is None)

        # ---- a claim: lines, receipts, limits ----------------------------------------------------
        check("claim: not linked -> refused", X.create(U("ex.plain"), {"title": "x"})[1] == "hrm.exp.err.not_linked")
        check("claim: a title is required", X.create(U("ex.e1"), {"title": " "})[1] == "hrm.exp.err.title")
        cid, err = X.create(U("ex.e1"), {"title": "Supplier visit"})
        check("claim: draft created with a reference", err is None and claim(cid)["ref"] == f"EXP-{cid:05d}"
              and claim(cid)["status"] == "draft", err)
        line = {"category_id": travel, "amount": "250.50", "incurred_date": today(), "description": "Train"}
        check("line: amount must be > 0", X.add_line(U("ex.e1"), cid, dict(line, amount="0"))[1] == "hrm.exp.err.amount")
        check("line: a future date refused", X.add_line(U("ex.e1"), cid, dict(line, incurred_date="2999-01-01"))[1]
              == "hrm.exp.err.future")
        check("line: an inactive / unknown category refused", X.add_line(U("ex.e1"), cid, dict(line, category_id=999))[1]
              == "hrm.exp.err.category")
        check("receipt: a non-PDF/PNG/JPEG file refused",
              X.add_line(U("ex.e1"), cid, line, Up(b"MZ\x90\x00 not a receipt", "r.exe", "application/octet-stream"))[1]
              == "hrm.exp.err.file_type")
        check("receipt: a renamed text file is judged by its bytes",
              X.add_line(U("ex.e1"), cid, line, Up(b"hello", "r.pdf", "application/pdf"))[1] == "hrm.exp.err.file_type")
        check("receipt: larger than 5 MB refused",
              X.add_line(U("ex.e1"), cid, line, Up(PDF + b"0" * X.MAX_BYTES, "big.pdf", "application/pdf"))[1]
              == "hrm.exp.err.file_big")
        l1, err = X.add_line(U("ex.e1"), cid, line, Up(PDF, "train.pdf", "application/pdf"))
        check("line: added with a PDF receipt", err is None, err)
        l2, err = X.add_line(U("ex.e1"), cid, dict(line, category_id=meals, amount="180"))
        check("line: 180 over a BLOCKED 100 limit is accepted (not enforced)", err is None, err)
        check("claim: total kept as TEXT decimal 430.50", claim(cid)["total"] == "430.50", claim(cid)["total"])
        check("submit: a line without its required receipt refused", X.submit(U("ex.e1"), cid)
              == "hrm.exp.err.receipt_missing")
        check("IDOR: a colleague cannot attach to my line",
              X.attach_receipt(U("ex.e2"), cid, l2, Up(PNG, "x.png", "image/png"))[1] == "hrm.exp.err.not_found")
        check("receipt: PNG attached", X.attach_receipt(U("ex.e1"), cid, l2, Up(PNG, "meal.png", "image/png"))[1] is None)
        X.save_category(U("ex.fin"), meals, {"line_limit": "100", "limit_status": "active", "limit_from": "2020-01-01",
                                            "active": "1", "receipt_required": "1"})
        check("limit: once confirmed, a line above it blocks the submit", X.submit(U("ex.e1"), cid)
              == "hrm.exp.err.over_limit")
        check("limit: and a new line above it is refused",
              X.add_line(U("ex.e1"), cid, dict(line, category_id=meals, amount="100.01"))[1] == "hrm.exp.err.over_limit")
        X.remove_line(U("ex.e1"), cid, l2)
        X.add_line(U("ex.e1"), cid, dict(line, category_id=meals, amount="100"), Up(PNG, "meal.png", "image/png"))
        check("claim: total recomputed after remove/add (350.50)", claim(cid)["total"] == "350.50", claim(cid)["total"])
        check("IDOR: a draft is invisible to the manager", X.detail(U("ex.mgr"), cid) is None)
        check("IDOR: a colleague cannot submit my claim", X.submit(U("ex.e2"), cid) == "hrm.exp.err.not_found")

        # ---- manager -> finance -> approved --------------------------------------------------------
        check("submit: sent", X.submit(U("ex.e1"), cid) is None and claim(cid)["status"] == "submitted")
        check("submit: lines locked after sending", X.add_line(U("ex.e1"), cid, line)[1] == "hrm.exp.err.not_draft")
        t = task_for("ex.mgr", cid)
        check("chain: the direct manager has the first step", t and t["step_key"] == "manager", t)
        check("chain: the employee has no task on their own claim", task_for("ex.e1", cid) is None)
        check("chain: finance waits for the manager", task_for("ex.fin", cid) is None)
        check("my-work: the task opens the claim page",
              any(x.get("open_url") == f"/hr/expenses/{cid}" for x in decorate_tasks(wf.pending_for(U("ex.mgr")))))
        check("IDOR: a colleague cannot see a sent claim", X.detail(U("ex.e2"), cid) is None
              and cl["ex.e2"].get(f"/hr/expenses/{cid}").status_code == 404)
        rid = c.execute("SELECT id FROM hrm_exp_receipts WHERE claim_id=? ORDER BY id LIMIT 1", (cid,)).fetchone()["id"]
        check("IDOR: a colleague cannot open the receipt", cl["ex.e2"].get(f"/hr/expenses/{cid}/receipts/{rid}")
              .status_code == 404)
        r = cl["ex.mgr"].get(f"/hr/expenses/{cid}/receipts/{rid}")
        check("receipt: the manager opens it (bytes intact)", r.status_code == 200 and r.data == PDF, r.status_code)
        check("receipt: someone else's view is audited", c.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_exp_receipt_view' AND username='ex.mgr'").fetchone()["n"]
              == 1)
        r = cl["ex.mgr"].get(f"/hr/expenses/{cid}")
        check("page: the manager's claim page with the approve form", r.status_code == 200
              and b"hrm_expenses" not in r.data and f"/hr/expenses/{cid}/act/{t['id']}".encode() in r.data)
        r = cl["ex.mgr"].get("/hr/expenses/queue")
        check("queue: the manager sees their report's claim", r.status_code == 200 and f"EXP-{cid:05d}".encode() in r.data)
        check("withdraw: the employee takes it back before anyone decides", X.withdraw(U("ex.e1"), cid) is None
              and claim(cid)["status"] == "draft" and not claim(cid)["wf_instance_id"])
        X.submit(U("ex.e1"), cid)
        t = task_for("ex.mgr", cid)
        check("manager: approves", X.act(U("ex.mgr"), cid, t["id"], "approve", "") is None)
        check("withdraw: refused once decided", X.withdraw(U("ex.e1"), cid) == "hrm.exp.err.decided")
        t = task_for("ex.fin", cid)
        check("chain: finance step next", t and t["step_key"] == "finance", t)
        check("finance: a task id from another claim is refused", X.act(U("ex.fin"), cid + 999, t["id"], "approve", "")
              == "hrm.exp.err.not_found")
        r = cl["ex.fin"].post(f"/hr/expenses/{cid}/act/{t['id']}", data={"decision": "approve"})
        check("finance: POST without CSRF refused", r.status_code in (400, 403) and claim(cid)["status"] == "submitted")
        r = cl["ex.fin"].post(f"/hr/expenses/{cid}/act/{t['id']}", data={"_csrf": "tok", "decision": "approve"})
        check("finance: approves -> claim approved", r.status_code == 302 and claim(cid)["status"] == "approved")
        check("bell: the employee and the settlers are told", c.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE link=? AND target_user='ex.e1'",
            (f"/hr/me/expenses/{cid}",)).fetchone()["n"] >= 1 and c.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE link=? AND target_user='ex.fin2'",
            (f"/hr/expenses/{cid}",)).fetchone()["n"] == 1)
        mw = X.my_work_items(U("ex.fin2"))
        check("my-work: finance has 1 approved claim to settle", mw and mw[0][2] == 1, mw)

        # ---- settle: payroll hand-off + sync ---------------------------------------------------------
        check("settle: HR personnel (view only) cannot", X.send_to_payroll(U("ex.hrp"), cid, period)[1]
              == "hrm.exp.err.forbidden")
        check("settle: a bad period refused", X.send_to_payroll(U("ex.fin2"), cid, "2026/11")[1] == "hrm.exp.err.period")
        check("settle: a locked payroll period refused", X.send_to_payroll(U("ex.fin2"), cid, "2020-01")[1]
              == "hrm.exp.err.pay_period_locked")
        check("settle: a payroll month nobody opened yet says so", X.send_to_payroll(U("ex.fin2"), cid, "2019-12")[1]
              == "hrm.exp.err.pay_no_period" and claim(cid)["status"] == "approved")
        aid, err = X.send_to_payroll(U("ex.fin2"), cid, period)
        check("settle: handed to payroll", err is None and claim(cid)["status"] == "to_payroll", err)
        a = dict(c.execute("SELECT * FROM hrm_pay_adjustments WHERE id=?", (aid,)).fetchone())
        check("payroll: a PENDING EARNING adjustment for the claim total", a["status"] == "pending"
              and a["category"] == "EARNING" and a["amount"] == "350.50" and a["evidence"] == f"EXP-{cid:05d}"
              and a["maker"] == "ex.fin2", a)
        check("payroll: the hand-off maker cannot check it", ledgers.decide_adjustment(c, aid, "approve", "", U("ex.fin2"))
              == "self_approval")
        c.rollback()
        c.execute("UPDATE hrm_pay_adjustments SET status='rejected', decision_reason='Pay it in cash' WHERE id=?", (aid,))
        c.commit()
        X.detail(U("ex.e1"), cid)          # any read syncs
        check("sync: a payroll rejection puts the claim back to approved with the reason",
              claim(cid)["status"] == "approved" and "Pay it in cash" in (claim(cid)["pay_note"] or ""))
        aid, _ = X.send_to_payroll(U("ex.fin2"), cid, period)
        rid = c.execute("INSERT INTO hrm_pay_runs (period, version, status) VALUES (?,1,'locked')", (period,)).lastrowid
        eid = claim(cid)["employee_id"]
        c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, employee_code, net, pay_channel) VALUES (?,?,'X','1.00','')",
                  (rid, eid))
        c.execute("UPDATE hrm_pay_adjustments SET status='applied', run_id=? WHERE id=?", (rid, aid))
        c.commit()
        X.queue(U("ex.fin2"), {})
        check("sync: locked but no money sent yet -> not 'paid'", claim(cid)["status"] == "to_payroll")
        c.execute("UPDATE hrm_pay_runs SET status='disbursed' WHERE id=?", (rid,))
        c.commit()
        X.queue(U("ex.fin2"), {})
        check("sync: the run is paid but this person is held -> still not 'paid'", claim(cid)["status"] == "to_payroll")
        c.execute("UPDATE hrm_pay_run_emps SET paid_at='2026-01-01 00:00:00' WHERE run_id=?", (rid,))
        c.commit()
        X.queue(U("ex.fin2"), {})
        check("sync: the money is sent -> claim paid through payroll", claim(cid)["status"] == "paid"
              and claim(cid)["pay_method"] == "payroll")
        check("settle: a paid claim cannot be paid again", X.mark_paid(U("ex.fin2"), cid, "")[1] == "hrm.exp.err.state")

        # ---- reject, copy, self-settlement, direct payment ------------------------------------------
        cid2, _ = X.create(U("ex.e2"), {"title": "Stationery"})
        X.add_line(U("ex.e2"), cid2, {"category_id": cats["supplies"]["id"], "amount": "80", "incurred_date": today()},
                   Up(PNG, "s.png", "image/png"))
        X.submit(U("ex.e2"), cid2)
        t = task_for("ex.mgr", cid2)
        check("reject: a reason is required", X.act(U("ex.mgr"), cid2, t["id"], "reject", "") is not None)
        check("reject: manager rejects", X.act(U("ex.mgr"), cid2, t["id"], "reject", "Personal purchase") is None
              and claim(cid2)["status"] == "rejected")
        new, err = X.copy_rejected(U("ex.e2"), cid2)
        check("copy: a rejected claim starts a new draft with its lines and receipt", err is None
              and claim(new)["status"] == "draft" and len(X.lines_of(c, new)) == 1 and X.lines_of(c, new)[0]["receipt_id"])
        check("copy: only the owner", X.copy_rejected(U("ex.e1"), cid2)[1] == "hrm.exp.err.not_found")
        cid3, _ = X.create(U("ex.fin"), {"title": "Bank visit"})
        X.add_line(U("ex.fin"), cid3, {"category_id": travel, "amount": "60", "incurred_date": today()},
                   Up(PDF, "t.pdf", "application/pdf"))
        X.submit(U("ex.fin"), cid3)
        t = next((x for x in wf.pending_for(U("ex.fin")) if x["instance_id"] == claim(cid3)["wf_instance_id"]), None)
        check("SoD: no task for the claimant on their own claim (no manager -> fallback)", t is None)
        c.execute("UPDATE hrm_exp_claims SET status='approved' WHERE id=?", (cid3,))     # skip the chain for this check
        c.commit()
        check("SoD: Finance cannot settle their own claim", X.mark_paid(U("ex.fin"), cid3, "")[1] == "hrm.exp.err.self")
        check("settle: another finance officer pays it directly", X.mark_paid(U("ex.fin2"), cid3, "Cash slip 12")[1] is None
              and claim(cid3)["pay_method"] == "direct" and claim(cid3)["status"] == "paid")

        # ---- two levels = two people; Finance outside its scope; settle once; period locked -------------
        cid4, _ = X.create(U("ex.e4"), {"title": "Courier"})
        check("line: a malformed category id is a validation error, not a 500",
              X.add_line(U("ex.e4"), cid4, {"category_id": "abc", "amount": "5", "incurred_date": today()})[1]
              == "hrm.exp.err.category")
        X.add_line(U("ex.e4"), cid4, {"category_id": travel, "amount": "40", "incurred_date": today()},
                   Up(PDF, "c.pdf", "application/pdf"))
        rid4 = c.execute("SELECT id FROM hrm_exp_receipts WHERE claim_id=?", (cid4,)).fetchone()["id"]
        X.submit(U("ex.e4"), cid4)
        t = task_for("ex.fin", cid4)
        check("chain: the finance officer is EX-4's direct manager", t and t["step_key"] == "manager", t)
        X.act(U("ex.fin"), cid4, t["id"], "approve", "")
        t = task_for("ex.fin3", cid4)
        check("SoD: the manager who approved cannot also approve as Finance (two decisions, two people)",
              t and t["step_key"] == "finance" and task_for("ex.fin", cid4) is None
              and X.act(U("ex.fin"), cid4, t["id"], "approve", "") is not None, t)
        c.execute("UPDATE users SET scope_department='Finance' WHERE username='ex.fin3'")
        c.commit()
        check("scope: a Finance account limited to another department neither sees nor approves the claim",
              task_for("ex.fin3", cid4) is None and X.detail(U("ex.fin3"), cid4) is None
              and X.act(U("ex.fin3"), cid4, t["id"], "approve", "") is not None
              and wf.act(t["id"], U("ex.fin3"), "approve")["error"] == "not_assignee" and claim(cid4)["status"] == "submitted",
              claim(cid4)["status"])
        c.execute("UPDATE users SET scope_department=NULL WHERE username='ex.fin3'")
        c.commit()
        check("scope: the approver of the whole company opens the claim and its receipt",
              X.detail(U("ex.fin3"), cid4) is not None
              and cl["ex.fin3"].get(f"/hr/expenses/{cid4}").status_code == 200
              and cl["ex.fin3"].get(f"/hr/expenses/{cid4}/receipts/{rid4}").status_code == 200)
        check("scope: and approves it", X.act(U("ex.fin3"), cid4, t["id"], "approve", "") is None
              and claim(cid4)["status"] == "approved")
        aid4, err = X.send_to_payroll(U("ex.fin2"), cid4, period)
        check("settle: a second hand-off or direct payment is refused (one adjustment only)", err is None
              and X.send_to_payroll(U("ex.fin2"), cid4, period)[1] == "hrm.exp.err.state"
              and X.mark_paid(U("ex.fin2"), cid4, "")[1] == "hrm.exp.err.state"
              and c.execute("SELECT COUNT(*) AS n FROM hrm_pay_adjustments WHERE evidence=?",
                            (f"EXP-{cid4:05d}",)).fetchone()["n"] == 1)
        c.execute("UPDATE hrm_pay_periods SET status='locked' WHERE period=?", (period,))
        c.commit()
        X.queue(U("ex.fin2"), {})
        check("sync: the period locked with the adjustment still pending -> back to Finance, adjustment voided",
              claim(cid4)["status"] == "approved" and not claim(cid4)["pay_adjustment_id"]
              and c.execute("SELECT status FROM hrm_pay_adjustments WHERE id=?", (aid4,)).fetchone()["status"]
              == "rejected", claim(cid4))
        c.execute("UPDATE hrm_pay_periods SET status='open' WHERE period=?", (period,))
        c.commit()
        check("settle: Finance pays it directly afterwards", X.mark_paid(U("ex.fin2"), cid4, "Cash")[1] is None
              and claim(cid4)["status"] == "paid")

        # ---- exports ---------------------------------------------------------------------------------
        X.create(U("ex.e1"), {"title": "=HYPERLINK(\"http://x\")"})
        check("csv: a formula-looking cell is neutralised", X.to_csv(["t"], [["=1+1"], ["-2"], ["ok"], ["\t=1"], [" @x"]])
              .splitlines()[1:] == ["'=1+1", "'-2", "ok", "'\t=1", "' @x"])
        exp = user_has_permission(U("ex.fin2"), "hrm_data_export")
        r = cl["ex.fin2"].get("/hr/expenses/queue.csv")
        check("export: finance (holds hrm_data_export) downloads the CSV", exp and r.status_code == 200
              and r.data.decode("utf-8-sig").startswith("reference,"), (exp, r.status_code))
        check("export: audited", c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_exp_export' "
                                           "AND username='ex.fin2'").fetchone()["n"] == 1)
        r = cl["ex.hrp"].get("/hr/expenses/queue.csv")
        check("export: without hrm_data_export -> 403", not user_has_permission(U("ex.hrp"), "hrm_data_export")
              and r.status_code == 403)
        check("export: the manager (no export grant) -> 403", cl["ex.mgr"].get("/hr/expenses/payment-list.csv")
              .status_code == 403)
        r = cl["ex.fin2"].get("/hr/expenses/payment-list.csv")
        check("payment list: approved claims only (none waiting now)", r.status_code == 200
              and len(r.data.decode("utf-8-sig").strip().splitlines()) == 1)

        # ---- pages ---------------------------------------------------------------------------------------
        for who, path in (("ex.e1", "/hr/me/expenses"), ("ex.e1", f"/hr/me/expenses/{cid}"), ("ex.e2", f"/hr/me/expenses/{new}"),
                          ("ex.fin2", "/hr/expenses/queue"), ("ex.fin2", "/hr/expenses/queue?status=paid"),
                          ("ex.fin2", f"/hr/expenses/{cid}"), ("ex.fin2", "/hr/expenses/categories"),
                          ("ex.hrp", "/hr/expenses/queue")):
            r = cl[who].get(path)
            check(f"render ({who}): {path}", r.status_code == 200, r.status_code)
        r = cl["ex.e1"].get(f"/hr/expenses/{cid}")
        check("page: the owner on the approver URL is sent to their own page", r.status_code == 302
              and r.headers["Location"].endswith(f"/hr/me/expenses/{cid}"))
        check("page: another employee's claim on the self URL -> 404", cl["ex.e2"].get(f"/hr/me/expenses/{cid}")
              .status_code == 404)
        check("page: a plain user cannot open the queue", cl["ex.plain"].get("/hr/expenses/queue").status_code == 403)
        r = cl["ex.e1"].post(f"/hr/me/expenses/{new}/lines", data={"_csrf": "tok", "category_id": travel, "amount": "5",
                                                                  "incurred_date": today()})
        check("route: posting a line onto someone else's draft is refused (no line added)", r.status_code == 302
              and len(X.lines_of(c, new)) == 1)
        r = cl["ex.e2"].post(f"/hr/me/expenses/{new}/lines", data={"_csrf": "tok", "category_id": travel, "amount": "5",
                                                                  "incurred_date": today(),
                                                                  "receipt": (io.BytesIO(PNG), "r.png", "image/png")},
                             content_type="multipart/form-data")
        check("route: multipart upload of a line + receipt", r.status_code == 302 and len(X.lines_of(c, new)) == 2
              and X.lines_of(c, new)[-1]["receipt_id"])
        check("search: the owner finds their claim", any(x["url"].endswith(f"/{cid}") for x in X.search(U("ex.e1"), "supplier")))
        check("search: a colleague does not", not any(x["url"].endswith(f"/{cid}") for x in X.search(U("ex.e2"), "supplier")))

    print()
    print("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

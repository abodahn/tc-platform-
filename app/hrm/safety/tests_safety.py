"""HR lane G — health and safety self-test.

    python -m app.hrm.safety.tests_safety

Throw-away SQLite DB, synthetic data only. Covers: reporting (validation, reference, bell to HSE,
anyone signed in), who sees what (HSE / the reporter / the line manager's team / an action owner
without the injury details / nobody else), investigation and root cause, corrective actions with
owners and due dates (bell, owner may update, done needs a note), the close gates (root cause,
all actions done, lost days for a lost-time injury only), reopen, the dashboard figures (lost days
as Decimal, days since the last lost-time injury, the 12-month trend), the overdue sweep,
my-work items, search, and a render of every safety page.
"""
import sys
from datetime import timedelta
from decimal import Decimal

from app.hrm.er.tests_er import FAIL, check, make_world, render_all


def run():
    app, uid, emp, client, q1, U = make_world("hrm_safe_")
    D = {"_csrf": "tok"}
    hse, w1, w2, sup, plain, owner = (client(n) for n in ("g.hse", "g.w1", "g.w2", "g.sup", "g.plain", "g.owner"))
    with app.app_context():
        from app.db import get_db
        from app.hrm.core import services as S
        from app.hrm.safety import services as H

        def inc(iid):
            return q1("SELECT * FROM hrm_safety_incidents WHERE id=?", iid)

        today = S.today()
        # ---- reporting -----------------------------------------------------------------------
        check("future date refused", H.report(U("g.w1"), {"kind": "injury", "summary": "x",
                                                          "occurred_on": (today + timedelta(days=1)).isoformat()})[1]
              == "hrm.safe.err.future")
        check("bad time refused", H.report(U("g.w1"), {"kind": "injury", "summary": "x", "occurred_time": "9am"})[1]
              == "hrm.safe.err.time")
        check("a description is required", H.report(U("g.w1"), {"kind": "injury"})[1] == "hrm.safe.err.required")
        check("unknown kind refused", H.report(U("g.w1"), {"kind": "meteor", "summary": "x"})[1] == "hrm.safe.err.bad_input")
        day = (today - timedelta(days=3)).isoformat()
        rv = w1.post("/hr/me/safety-report", data=dict(D, kind="injury", severity="moderate", occurred_on=day,
                                                       occurred_time="10:15", location="Demo line 4",
                                                       summary="Needle went into finger (demo)", i_was_injured="1"))
        iid = q1("SELECT id FROM hrm_safety_incidents ORDER BY id DESC LIMIT 1")["id"]
        i = inc(iid)
        check("worker reports an injury -> HSE reference, injured = me", rv.status_code == 302 and
              i["ref"] == f"HSE-{today.year}-{iid:04d}" and i["injured_employee_id"] == emp["G-W1"]
              and i["status"] == "reported", i)
        check("HSE is notified, the reporter is not", q1("SELECT 1 AS x FROM notifications WHERE target_user='g.hse' AND "
                                                         "ext_key LIKE ?", f"hrm:safe:{iid}:new%")
              and not q1("SELECT 1 AS x FROM notifications WHERE target_user='g.w1' AND ext_key LIKE ?", f"hrm:safe:{iid}:new%"))
        check("an account with no employee link cannot report (no bell spam)",
              plain.post("/hr/me/safety-report", data=dict(D, kind="near_miss", severity="minor",
                                                           summary="spam")).status_code == 403
              and not q1("SELECT 1 AS x FROM hrm_safety_incidents WHERE summary='spam'"))
        rv = sup.post("/hr/me/safety-report", data=dict(D, kind="near_miss", severity="minor",
                                                        summary="Oil on the floor near cutting (demo)"))
        nm = q1("SELECT id FROM hrm_safety_incidents WHERE kind='near_miss'")["id"]
        check("an employee reports a near miss", rv.status_code == 302 and inc(nm)["reporter_employee_id"] == emp["G-SUP"])

        # ---- serious incidents ring further ---------------------------------------------------
        nt = "SELECT * FROM notifications WHERE target_user=? AND ext_key LIKE ?"
        check("a moderate injury does not ring the factory manager", not q1(nt, "g.fm", f"hrm:safe:{iid}:serious%"))

        # ---- who sees what --------------------------------------------------------------------
        check("the reporter sees it in My safety", "Needle went into finger" in w1.get("/hr/me/safety").get_data(as_text=True))
        check("the reporter opens it", w1.get(f"/hr/safety/{iid}").status_code == 200)
        check("another worker cannot open it", w2.get(f"/hr/safety/{iid}").status_code == 404)
        check("a worker without a team is sent to My safety", "/hr/me/safety" in (w2.get("/hr/safety").location or ""))
        page = sup.get("/hr/safety").get_data(as_text=True)
        check("the line manager sees the team's incident only", f"HSE-{today.year}-{iid:04d}" in page
              and f"HSE-{today.year}-{nm:04d}" not in page)
        check("the line manager opens it read-only", sup.get(f"/hr/safety/{iid}").status_code == 200)
        check("a worker cannot investigate", w1.post(f"/hr/safety/{iid}/investigate", data=dict(D, kind="injury",
              severity="minor", root_cause="x")).status_code in (302, 403) and not inc(iid)["root_cause"])

        # ---- investigate + actions ------------------------------------------------------------
        check("investigation needs a root cause", H.investigate(U("g.hse"), iid, {"kind": "injury", "severity": "moderate"})
              == "hrm.safe.err.root_cause")
        hse.post(f"/hr/safety/{iid}/investigate", data=dict(D, kind="injury", severity="serious", root_cause_category="machine",
                                                            root_cause="Needle guard missing (demo)", injury_nature="Puncture",
                                                            injury_body_part="Finger", first_aid="1",
                                                            injured_employee_id=emp["G-W1"]))
        i = inc(iid)
        check("HSE records the root cause and re-rates", i["status"] == "under_investigation" and i["severity"] == "serious"
              and i["root_cause_category"] == "machine" and i["first_aid"] == 1, i)
        check("re-rated to serious: the injured worker's manager and the factory manager are told, once each",
              all(q1("SELECT COUNT(*) AS n FROM notifications WHERE target_user=? AND ext_key LIKE ?", u_,
                     f"hrm:safe:{iid}:serious%")["n"] == 1 for u_ in ("g.sup", "g.fm"))
              and not q1(nt, "g.w1", f"hrm:safe:{iid}:serious%"))
        check("no lost time yet: the time office is not told", not q1("SELECT 1 AS x FROM notifications WHERE ext_key LIKE ?",
                                                                     f"hrm:safe:{iid}:lost%"))
        check("action needs an owner and a due date", H.add_action(U("g.hse"), iid, {"action_type": "corrective",
              "description": "x"}) == "hrm.safe.err.date")
        hse.post(f"/hr/safety/{iid}/actions", data=dict(D, action_type="corrective", description="Fit needle guards (demo)",
                                                        owner_user_id=uid["g.owner"], due_date=(today + timedelta(days=7)).isoformat()))
        act = q1("SELECT * FROM hrm_safety_actions WHERE incident_id=?", iid)
        check("corrective action with owner and due date", act and act["owner_user_id"] == uid["g.owner"]
              and inc(iid)["status"] == "actions_pending")
        check("the owner is notified", q1("SELECT 1 AS x FROM notifications WHERE target_user='g.owner' AND ext_key LIKE ?",
                                          f"hrm:safe:act:{act['id']}%"))
        page = owner.get(f"/hr/safety/{iid}").get_data(as_text=True)
        check("the action owner opens the incident without the injury details", "Fit needle guards" in page
              and "Puncture" not in page and "Demo G-W1" not in page)
        check("my-work: the owner has a safety action", any(k == "hrm.safe.mw.actions" for k, *_ in H.work_items(U("g.owner"))))
        check("HSE marks it lost-time while actions are still open (injured person kept when not posted)",
              H.investigate(U("g.hse"), iid, {"kind": "injury", "severity": "serious", "root_cause": "Needle guard missing (demo)",
                                              "injury_nature": "Puncture", "injury_body_part": "Finger",
                                              "is_lost_time": "1", "lost_days": "1"}) is None
              and inc(iid)["is_lost_time"] == 1 and inc(iid)["injured_employee_id"] == emp["G-W1"]
              and inc(iid)["status"] == "actions_pending")
        b_ = q1("SELECT * FROM notifications WHERE target_user='g.ta' AND ext_key LIKE ?", f"hrm:safe:{iid}:lost%")
        check("lost time tells the time office, with a link to record the leave and no medical detail", b_
              and f"employee_id={emp['G-W1']}" in b_["link"] and "Puncture" not in b_["message"], b_)
        st = H.stats(U("g.hse"))
        check("... and the dashboard counts it before the incident closes", st["days_since_lti"] == 3
              and ((day[:4] != str(today.year)) or st["lti"] == 1), st)
        check("'NaN' lost days is a validation error", H.investigate(U("g.hse"), iid, {
              "kind": "injury", "severity": "serious", "root_cause": "x", "is_lost_time": "1", "lost_days": "NaN"})
              == "hrm.safe.err.lost_days")
        check("closing with an open action is refused", H.close(U("g.hse"), iid, {}) == "hrm.safe.err.actions_open")
        check("someone else cannot update the action", H.update_action(U("g.w2"), act["id"], {"status": "done",
              "done_note": "x"})[1] == "hrm.safe.err.not_found")
        check("done needs a note", H.update_action(U("g.owner"), act["id"], {"status": "done"})[1] == "hrm.safe.err.done_note")
        owner.post(f"/hr/safety/actions/{act['id']}", data=dict(D, status="done", done_note="Guards fitted on line 4 (demo)"))
        check("the owner closes their action", q1("SELECT status FROM hrm_safety_actions WHERE id=?", act["id"])["status"] == "done")
        check("... and HSE hears it is done", q1(nt, "g.hse", f"hrm:safe:act:{act['id']}:done%"))

        # ---- close gates ----------------------------------------------------------------------
        check("lost-time needs the lost days", H.close(U("g.hse"), iid, {"is_lost_time": "1"}) == "hrm.safe.err.lost_days")
        check("'NaN' lost days at close is a validation error, not a 500",
              H.close(U("g.hse"), iid, {"is_lost_time": "1", "lost_days": "NaN"}) == "hrm.safe.err.lost_days")
        hse.post(f"/hr/safety/{iid}/close", data=dict(D, is_lost_time="1", lost_days="2.5"))
        i = inc(iid)
        check("closed as a lost-time injury, lost days exact", i["status"] == "closed" and i["is_lost_time"] == 1
              and Decimal(i["lost_days"]) == Decimal("2.5"), i)
        H.investigate(U("g.hse"), nm, {"kind": "near_miss", "severity": "minor", "root_cause": "Leaking machine (demo)"})
        check("a near miss cannot be lost-time", H.close(U("g.hse"), nm, {"is_lost_time": "1", "lost_days": "1"})
              == "hrm.safe.err.lost_time_injury")
        check("a closed incident cannot be edited", H.investigate(U("g.hse"), iid, {"kind": "injury", "severity": "minor",
              "root_cause": "x"}) == "hrm.safe.err.closed")
        check("reopen needs a reason", H.reopen(U("g.hse"), iid, "") == "hrm.safe.err.required")
        check("a worker cannot reopen", H.reopen(U("g.w1"), iid, "x") == "hrm.safe.err.not_found")

        # ---- dashboard figures ----------------------------------------------------------------
        rows, lvl = H.register(U("g.hse"), {}, "en")
        st = H.stats(U("g.hse"))
        same_year = day[:4] == str(today.year)
        check("HSE level sees every incident", lvl == "hse" and len(rows) == 2)
        check("injuries / near misses / lost-time counted", (not same_year) or (st["injuries"] == 1
              and st["near_misses"] == 1 and st["lti"] == 1), st)
        check("lost days are Decimal", isinstance(st["lost_days"], Decimal) and ((not same_year) or st["lost_days"] == Decimal("2.5")))
        check("days since the last lost-time injury", st["days_since_lti"] == 3, st["days_since_lti"])
        check("12-month trend ends this month", len(st["trend"]) == 12 and st["trend"][-1][0] == today.strftime("%Y-%m")
              and sum(n for _m, n, _p in st["trend"]) == 2)
        check("filter by kind", [r["id"] for r in H.register(U("g.hse"), {"kind": "near_miss"}, "en")[0]] == [nm])
        page = hse.get("/hr/safety").get_data(as_text=True)
        check("dashboard renders with the figures", "hrm.safe.st_days" in page and "2.5" in page)
        with app.app_context():
            cx = get_db()
            cx.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, created_at) "
                       "VALUES ('g.scoped', 'x', 'Demo scoped', 'hr_personnel', 1, 'Demo Washing', '2026-01-01')")
            cx.commit()
            scoped = dict(cx.execute("SELECT * FROM users WHERE username='g.scoped'").fetchone())
            check("a department-scoped HR viewer sees no other department's incident",
                  H.register(scoped, {}, "en")[0] == [] and H.access(cx, scoped, inc(iid)) is None
                  and H.stats(scoped)["lti"] == 0 and H.detail(scoped, iid) is None)
            cx.close()

        # ---- a co-worker who reported someone else's injury does not read their medical details --
        w2.post("/hr/me/safety-report", data=dict(D, kind="injury", severity="minor", summary="Press burn (demo)"))
        other = q1("SELECT id FROM hrm_safety_incidents WHERE summary='Press burn (demo)'")["id"]
        H.investigate(U("g.hse"), other, {"kind": "injury", "severity": "minor", "root_cause": "Hot plate (demo)",
                                          "injured_employee_id": str(emp["G-SUP"]), "injury_nature": "BurnDemo"})
        check("the reporter does not see the injured person's injury", w2.get(f"/hr/safety/{other}").status_code == 200
              and "BurnDemo" not in w2.get(f"/hr/safety/{other}").get_data(as_text=True))
        check("the injured person does", "BurnDemo" in sup.get(f"/hr/safety/{other}").get_data(as_text=True))

        # ---- photos and papers ----------------------------------------------------------------
        import io
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 30
        def send(cl, n, name="demo.png", raw=png):
            cl.post(f"/hr/safety/{n}/files", data=dict(D, file=(io.BytesIO(raw), name)), content_type="multipart/form-data")
            return q1("SELECT * FROM hrm_safety_files WHERE incident_id=? ORDER BY id DESC LIMIT 1", n)
        fh = send(hse, other)
        furl = f"/hr/safety/{other}/files/{fh['id']}" if fh else ""
        got = hse.get(furl)
        check("HSE adds a photo and opens it; the opening is audited", fh and got.status_code == 200 and got.data == png
              and q1("SELECT 1 AS x FROM audit_logs WHERE action='hrm_safety_file_open' AND username='g.hse'"))
        check("a photo of an injury follows the medical details: the injured person yes, the co-worker who reported it no",
              sup.get(furl).status_code == 200 and w2.get(furl).status_code == 404 and w1.get(furl).status_code == 404
              and "demo.png" not in w2.get(f"/hr/safety/{other}").get_data(as_text=True))
        fw = send(w2, other, "mine.png")
        check("... but the reporter adds their own and opens it", fw and fw["file_name"] == "mine.png"
              and w2.get(f"/hr/safety/{other}/files/{fw['id']}").status_code == 200)
        n0 = q1("SELECT COUNT(*) AS n FROM hrm_safety_files")["n"]
        send(w1, other)
        send(hse, other, "x.pdf", b"<script>")
        send(hse, iid)                                     # closed
        check("refused: a stranger, a file that is not what it says, a closed incident",
              q1("SELECT COUNT(*) AS n FROM hrm_safety_files")["n"] == n0)
        w1.post("/hr/me/safety-report", content_type="multipart/form-data", data=dict(
            D, kind="unsafe_condition", severity="critical", summary="Broken rail (demo)", file=(io.BytesIO(png), "rail.png")))
        br = q1("SELECT * FROM hrm_safety_incidents WHERE summary='Broken rail (demo)'")
        check("a photo can come with the report, and a critical report rings the managers at once",
              br and q1("SELECT 1 AS x FROM hrm_safety_files WHERE incident_id=? AND file_name='rail.png'", br["id"])
              and q1(nt, "g.fm", f"hrm:safe:{br['id']}:serious%") and q1(nt, "g.sup", f"hrm:safe:{br['id']}:serious%"))

        # ---- reopen + overdue sweep -----------------------------------------------------------
        hse.post(f"/hr/safety/{iid}/reopen", data=dict(D, reason="Second worker hurt on the same machine (demo)"))
        check("HSE reopens with a reason", inc(iid)["status"] == "under_investigation")
        H.add_action(U("g.hse"), iid, {"action_type": "preventive", "description": "Daily guard check (demo)",
                                       "owner_user_id": str(uid["g.owner"]), "due_date": (today - timedelta(days=1)).isoformat()})
        H.sweep()
        check("overdue action rings its owner", q1("SELECT 1 AS x FROM notifications WHERE target_user='g.owner' AND "
                                                   "title LIKE '%overdue%'"))
        check("search finds the incident for HSE", any(r["url"] == f"/hr/safety/{iid}" for r in H.search(U("g.hse"), "HSE-")))
        check("search finds nothing for a worker", H.search(U("g.w2"), "HSE-") == [])

        # ---- every page renders ---------------------------------------------------------------
        aid = q1("SELECT id FROM hrm_safety_actions ORDER BY id DESC LIMIT 1")["id"]
        render_all(app, ("hrm_safety",), {"iid": iid, "aid": aid},
                   [("hse", hse), ("w1", w1), ("sup", sup), ("plain", plain), ("owner", owner)],
                   "every safety page renders (HSE all, others no 5xx)")
        check("Arabic render of the register", hse.get("/hr/safety?lang=ar").status_code == 200)

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

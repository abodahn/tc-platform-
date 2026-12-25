"""HR exit — a completed exit closes what the leaver was still inside of (finding 101).

    python -m app.hrm.exit.tests_people_close

Throw-away SQLite DB, synthetic demo data only. Covers: reviews (being written -> withdrawn with their engine
instance, shared -> completed, appealed -> left for HR), improvement plans, training requests (with their
instance), enrolments, needs, class seats after the last day (the waitlist moves up; an earlier class keeps its
register), raise proposals (the cycle's approval context follows), unsigned policy lines, nothing of a colleague
touched, a failing part undone alone, and the audit rows. scenario() also runs against PostgreSQL.
"""
import json
import os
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


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    for k in ("TC_SMTP_HOST", "SMTP_HOST", "MAIL_SERVER"):
        os.environ.pop(k, None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_pclose_"), "x.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def scenario(tag="PC"):
    from app.db import get_db, utcnow
    from app.hrm import workflow as wf
    from app.hrm.core import services as S
    from app.hrm.exit import people_close as PC, services as X
    low, now = tag.lower(), utcnow()
    lwd = S.today().isoformat()

    def q(sql, *a):
        conn = get_db()
        try:
            return [dict(r) for r in conn.execute(sql, a).fetchall()]
        finally:
            conn.close()

    def one(sql, *a):
        return (q(sql, *a) or [None])[0]

    c = get_db()
    ins = lambda t, **kw: c.execute(                                                     # noqa: E731
        f"INSERT INTO {t} ({','.join(kw)}) VALUES ({','.join('?' * len(kw))})", tuple(kw.values())).lastrowid
    uid, emp = {}, {}
    for un, role in (("hrm", "hr_manager"), ("leave", "normal_user"), ("stay", "normal_user")):
        uid[un] = ins("users", username=f"{low}.{un}", password_hash="x", full_name=f"Demo {un}", role=role, is_active=1,
                      hrm_link_verified=1, created_at="2026-01-01")
    for code, u in (("L", "leave"), ("S", "stay")):
        emp[code] = ins("prob_employees", employee_code=f"{tag}-{code}", employee_name=f"Demo {tag} {code}",
                        department="Demo Close", active=1, is_deleted=0, employment_status="active",
                        hire_date="2024-01-01", user_id=uid[u])
    cyc = ins("hrm_appr_cycles", ref=f"{tag}-CY", name="Demo cycle", status="open", created_at=now)
    rev = {}
    for who, st in (("L", "manager_review"), ("L", "shared"), ("L", "appealed"), ("S", "manager_review")):
        cy = cyc if st == "manager_review" else ins("hrm_appr_cycles", ref=f"{tag}-{st}", name=f"Demo {st}", status="open",
                                                    created_at=now)
        rev[who, st] = ins("hrm_appr_reviews", cycle_id=cy, employee_id=emp[who], status=st, final_rating=3, created_at=now)
    pip = ins("hrm_pips", ref=f"{tag}-P", employee_id=emp["L"], start_date="2026-01-01", end_date="2027-01-01",
              reason="Demo", objectives="Demo", status="active", created_by=uid["hrm"], created_at=now)
    crs = ins("hrm_courses", code=f"{tag}-CRS", title_en="Demo course", active=1, created_at=now)
    enr = ins("hrm_enrolments", course_id=crs, employee_id=emp["L"], status="in_progress", created_at=now)
    enr_s = ins("hrm_enrolments", course_id=crs, employee_id=emp["S"], status="assigned", created_at=now)
    done = ins("hrm_enrolments", course_id=crs, employee_id=emp["L"], status="completed", completed_at=now, created_at=now)
    need = ins("hrm_training_needs", employee_id=emp["L"], title="Demo need", status="open", created_at=now)
    req = ins("hrm_training_requests", employee_id=emp["L"], requested_title="Demo", status="requested",
              requested_by=uid["leave"], created_at=now)
    utc = lambda n: (S.today() + timedelta(days=n)).isoformat() + " 09:00:00"             # noqa: E731
    after, before = (ins("hrm_course_sessions", ref=f"{tag}-{n}", course_id=crs, starts_at=utc(n), capacity=1, status="open",
                         created_at=now) for n in (5, -2))
    seat = ins("hrm_course_invites", session_id=after, employee_id=emp["L"], status="confirmed", created_at=now)
    wait = ins("hrm_course_invites", session_id=after, employee_id=emp["S"], status="waitlisted", responded_at=now,
               created_at=now)
    past = ins("hrm_course_invites", session_id=before, employee_id=emp["L"], status="confirmed", created_at=now)
    comp = ins("hrm_comp_cycles", ref=f"{tag}-RC", name="Demo raises", status="in_review", created_at=now)
    prop = {w: ins("hrm_comp_proposals", cycle_id=comp, employee_id=emp[w], status="open", proposed_pct=p, created_at=now)
            for w, p in (("L", "20"), ("S", "4"))}
    pol = ins("hrm_policies", code=f"{tag}-POL", title_en="Demo policy", status="active", created_at=now)
    ver, ver2 = (ins("hrm_policy_versions", policy_id=pol, version=v, status=st, requires_ack=1, audience_count=2,
                     created_at=now) for v, st in ((2, "published"), (1, "retired")))
    ins("hrm_policy_acks", version_id=ver, employee_id=emp["L"], due_date="2026-01-01")
    ins("hrm_policy_acks", version_id=ver, employee_id=emp["S"], due_date="2026-01-01")
    ins("hrm_policy_acks", version_id=ver2, employee_id=emp["L"], acknowledged_at=now)
    x = ins("hrm_exits", reference=f"{tag}-X", employee_id=emp["L"], kind="resignation", status="in_progress", lwd=lwd,
            created_at=now)
    c.commit()
    c.close()
    H = one("SELECT * FROM users WHERE id=?", uid["hrm"])
    i_rev = wf.start("p7a_appraisal", "appraisal", rev["L", "manager_review"], H,
                     {"employee_id": emp["L"], "review_id": rev["L", "manager_review"], "self_review": 0})["id"]
    i_req = wf.start("p7a_training", "hrm_training_request", req, one("SELECT * FROM users WHERE id=?", uid["leave"]),
                     {"employee_id": emp["L"], "request_id": req})["id"]
    i_comp = wf.start("pf_comp_cycle", "comp_cycle", comp, H, {"kind": "salary", "change_pct": "20", "cycle_id": comp})["id"]
    c = get_db()
    c.execute("UPDATE hrm_appr_reviews SET wf_instance_id=?, status='manager_review' WHERE id=?",
              (i_rev, rev["L", "manager_review"]))
    c.execute("UPDATE hrm_training_requests SET wf_instance_id=? WHERE id=?", (i_req, req))
    c.execute("UPDATE hrm_comp_cycles SET wf_instance_id=? WHERE id=?", (i_comp, comp))
    c.commit()

    # ---- a part that breaks is undone alone and never stops the others
    real = PC._parts

    def broken(conn, emp_id, lwd_, user, reason):
        conn.execute("UPDATE hrm_pips SET status='closed' WHERE id=?", (pip,))
        raise ValueError("demo")
    PC._parts = lambda: (broken, real()[1])
    c.execute("UPDATE prob_employees SET updated_at='2026-01-01' WHERE id=?", (emp["L"],))     # as in complete(): writes came first
    try:
        got = PC.close_people_records(c, emp["L"], lwd, None)
        st = c.execute("SELECT status FROM hrm_pips WHERE id=?", (pip,)).fetchone()["status"]
        note = c.execute("SELECT username, detail FROM audit_logs WHERE action='hrm_exit_close_failed' ORDER BY id DESC "
                         "LIMIT 1").fetchone()
    finally:
        PC._parts = real
        c.rollback()
    check("a failing part is undone alone, audited, and the next part still runs",
          st == "cancelled" and len(got) == 1 and note and note["username"] == "system" and "broken (ValueError)"
          in note["detail"], (st, got, note and dict(note)))
    check("... and the caller still owns the transaction (rolled back: the plan is active again)",
          one("SELECT status FROM hrm_pips WHERE id=?", pip)["status"] == "active")

    # ---- the real exit
    X.complete(c, dict(c.execute("SELECT * FROM hrm_exits WHERE id=?", (x,)).fetchone()), H)
    c.commit()
    c.close()

    def s(table, rid):
        return one(f"SELECT status FROM {table} WHERE id=?", rid)["status"]
    r = one("SELECT * FROM hrm_appr_reviews WHERE id=?", rev["L", "manager_review"])
    check("exit completed", s("hrm_exits", x) == "completed")
    check("a review being written is withdrawn, its instance closed, no open step left",
          r["status"] == "cancelled" and r["cancelled_by"] == uid["hrm"] and s("hrm_wf_instances", i_rev) == "cancelled"
          and not q("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", i_rev), r)
    check("a shared review keeps its result and stops waiting", s("hrm_appr_reviews", rev["L", "shared"]) == "completed"
          and one("SELECT final_rating FROM hrm_appr_reviews WHERE id=?", rev["L", "shared"])["final_rating"] == 3)
    check("an appeal already raised stays for HR to decide", s("hrm_appr_reviews", rev["L", "appealed"]) == "appealed")
    check("the improvement plan is cancelled", s("hrm_pips", pip) == "cancelled")
    rq = one("SELECT * FROM hrm_training_requests WHERE id=?", req)
    check("the training request and its instance are cancelled, with the reason", rq["status"] == "cancelled"
          and rq["decision_reason"] and s("hrm_wf_instances", i_req) == "cancelled", rq)
    check("the open enrolment is cancelled, the completed one kept", s("hrm_enrolments", enr) == "cancelled"
          and s("hrm_enrolments", done) == "completed")
    check("the training need is dismissed", s("hrm_training_needs", need) == "dismissed")
    check("the seat in a later class is freed and the waitlist moves up", s("hrm_course_invites", seat) == "declined"
          and s("hrm_course_invites", wait) == "confirmed")
    check("a class before the last day keeps its line for the register", s("hrm_course_invites", past) == "confirmed")
    ctx = json.loads(one("SELECT context_json FROM hrm_wf_instances WHERE id=?", i_comp)["context_json"])
    check("the raise proposal is out and the approval context follows (20% -> 4%)",
          s("hrm_comp_proposals", prop["L"]) == "rejected" and ctx["change_pct"] == "4", ctx)
    acks = {(a["version_id"], a["employee_id"]) for a in q("SELECT version_id, employee_id FROM hrm_policy_acks WHERE "
                                                           "version_id IN (?,?)", ver, ver2)}
    check("the unsigned policy line goes, the signed one and the colleague's stay",
          acks == {(ver, emp["S"]), (ver2, emp["L"])}
          and one("SELECT audience_count FROM hrm_policy_versions WHERE id=?", ver)["audience_count"] == 1, acks)
    check("nothing of the colleague is touched", s("hrm_appr_reviews", rev["S", "manager_review"]) == "manager_review"
          and s("hrm_enrolments", enr_s) == "assigned" and s("hrm_comp_proposals", prop["S"]) == "open")
    log = [a["detail"] for a in q("SELECT detail FROM audit_logs WHERE action='hrm_exit_close' AND detail LIKE ?",
                                  f"employee {emp['L']}:%")]
    check("every closed record is audited old -> new", len(log) == 9 and
          f"employee {emp['L']}: review {rev['L', 'manager_review']}: manager_review -> cancelled" in log, log)
    c = get_db()
    check("running it again closes nothing more", PC.close_people_records(c, emp["L"], lwd, H) == [])
    c.rollback()
    c.close()


def run():
    app = _app()
    with app.app_context():
        scenario()
    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

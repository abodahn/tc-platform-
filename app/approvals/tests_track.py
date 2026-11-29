# -*- coding: utf-8 -*-
"""
"Where is my request?" tracker self-test — throwaway database.
    python -m app.approvals.tests_track

Covered: the ETA arithmetic on fixed fixtures (median with enough samples, SLA
fallback without), the current rung counting only what is LEFT of its median,
held / rejected / draft / cancelled giving no date (and saying why), approved
reading complete, the detail page in English and in Arabic RTL, the requester's
list and /my-work line, and the query budget (stats cached; a list = 1 query).
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="track_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                         # noqa: E402

from app import create_app                                  # noqa: E402

app = create_app()
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra else ""))


def main():
    from app.approvals import constants as C
    from app.approvals import track as T
    NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def at(hours_ago):
        return (NOW - timedelta(hours=hours_ago)).strftime(TS)

    print("\n--- 1. ETA arithmetic on fixtures --------------------------------")
    st = {"median": {"warehouse": 30.0, "finance": 10.0}, "samples": {"warehouse": 5, "finance": 4},
          "warn": 2, "overdue": 4}
    sla = float(C.SLA_HOURS_PER_STAGE)
    ok("5 samples -> the median", T.stage_hours("warehouse", st) == 30.0)
    ok("4 samples -> the SLA fallback", T.stage_hours("finance", st) == sla)
    ok("no history -> the SLA fallback", T.stage_hours("cfo", st) == sla)
    pr = {"status": "pending", "current_seq": 2, "submitted_at": at(100)}
    steps = [
        {"seq": 1, "stage": "item_control", "status": "approved", "activated_at": at(100), "acted_at": at(76)},
        {"seq": 2, "stage": "warehouse", "status": "pending", "activated_at": at(12)},
        {"seq": 3, "stage": "finance", "status": "pending"},
        {"seq": 4, "stage": "cfo", "status": "skipped"},
    ]
    t = T.tracker(pr, steps, st, NOW)
    want = NOW + timedelta(hours=(30 - 12) + sla)
    ok("pending: ETA = what is left of the current median + upcoming SLA",
       t["eta"] == want.date(), (t["eta"], want.date()))
    ok("skipped rungs are not shown", [r["stages"] for r in t["rungs"]]
       == [["item_control"], ["warehouse"], ["finance"]])
    ok("done rung: signed date + took 24h",
       t["rungs"][0]["state"] == "done" and t["rungs"][0]["took_h"] == 24.0
       and t["rungs"][0]["signed"] == (NOW - timedelta(hours=76)).date())
    ok("current rung: 12h waited, tone ok", (t["rungs"][1]["state"], t["rungs"][1]["waited_h"],
                                             t["rungs"][1]["tone"]) == ("current", 12.0, "ok"))
    ok("upcoming rung carries an expected date",
       t["rungs"][2]["state"] == "upcoming" and t["rungs"][2]["expected"] == want.date())
    steps[1]["activated_at"] = at(50)        # past its 30h median: nothing left, never negative
    t = T.tracker(pr, steps, st, NOW)
    ok("an overrun current rung adds 0, not a negative",
       t["eta"] == (NOW + timedelta(hours=sla)).date(), t["eta"])
    ok("waited 50h with warn=2d -> amber", t["rungs"][1]["tone"] == "warn")
    steps[1]["activated_at"] = at(100)
    ok("waited 100h with overdue=4d -> red", T.tracker(pr, steps, st, NOW)["rungs"][1]["tone"] == "crit")
    ok("held 100h -> no ageing colour (the clock is stopped)",
       T.tracker(dict(pr, hold_reason="spec"), steps, st, NOW)["rungs"][1]["tone"] == "ok")
    ok("parallel rung: the slower stage counts",
       T.tracker(pr, steps[:2] + [{"seq": 2, "stage": "finance", "status": "pending",
                                   "activated_at": at(100)}], st, NOW)["eta"] == NOW.date())
    for status, extra, want_state in (("pending", {"hold_reason": "waiting for spec"}, "held"),
                                      ("rejected", {}, "rejected"), ("draft", {}, "draft"),
                                      ("cancelled", {}, "cancelled")):
        t = T.tracker(dict(pr, status=status, **extra), steps, st, NOW)
        ok("%s -> no ETA, no expected dates" % want_state,
           t["state"] == want_state and t["eta"] is None
           and not any(r["expected"] for r in t["rungs"]), t["state"])
    done = [dict(s, status="approved", activated_at=at(10), acted_at=at(5)) for s in steps[:3]]
    t = T.tracker(dict(pr, status="approved", approved_at=at(5)), done, st, NOW)
    ok("approved -> complete, every rung done, approved_on set, no ETA",
       t["state"] == "complete" and all(r["state"] == "done" for r in t["rungs"])
       and t["approved_on"] == (NOW - timedelta(hours=5)).date() and t["eta"] is None)

    with app.app_context():
        from app.db import get_db
        from app.approvals.schema import create_and_seed
        from app.approvals import services as svc
        conn = get_db()
        create_and_seed(conn)
        conn.commit()

        def mkuser(username, role, lang="en"):
            from werkzeug.security import generate_password_hash
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, role, "
                "is_active, lang_pref, created_at) VALUES (?,?,?,?,1,?,'2026-01-01')",
                (username, generate_password_hash("x"), username.title(), role, lang))
            conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        def GET(user, url):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            g.pop("user", None)
            return c.get(url)

        print("\n--- 2. medians from the database ---------------------------------")
        real_now = datetime.now(timezone.utc)

        def ago(h):
            return (real_now - timedelta(hours=h)).strftime(TS)

        # History: 5 approved warehouse rungs (10..50h -> median 30), 3 finance
        # (too few), one warehouse rung on a REJECTED request and one 200 days old
        # (both must be ignored).
        def history(no, status, stage, hours, acted_h):
            cur = conn.execute(
                "INSERT INTO pr_requests (pr_no, title, status, is_active, current_seq, created_at) "
                "VALUES (?,?,?,1,1,?)", (no, "hist", status, ago(acted_h + hours)))
            conn.execute(
                "INSERT INTO pr_steps (pr_id, seq, stage, status, activated_at, acted_at, created_at) "
                "VALUES (?,?,?,?,?,?,?)", (cur.lastrowid, 1, stage, "approved",
                                           ago(acted_h + hours), ago(acted_h), ago(acted_h + hours)))
        for i, h in enumerate((10, 20, 30, 40, 50)):
            history("H-W%d" % i, "approved" if i % 2 else "closed", "warehouse", h, 24)
        for i, h in enumerate((1, 2, 3)):
            history("H-F%d" % i, "approved", "finance", h, 24)
        history("H-RJ", "rejected", "warehouse", 999, 24)
        history("H-OLD", "approved", "warehouse", 999, 24 * 200)
        conn.commit()
        s = T.stats(conn, refresh=True)
        ok("warehouse median 30h over 5 samples", (s["median"].get("warehouse"), s["samples"].get("warehouse"))
           == (30.0, 5), (s["median"].get("warehouse"), s["samples"].get("warehouse")))
        ok("finance has 3 samples -> falls back to SLA", s["samples"].get("finance") == 3
           and T.stage_hours("finance", s) == sla)
        ok("aging knobs read (defaults 2 / 4)", (s["warn"], s["overdue"]) == (2, 4))

        print("\n--- 3. query budget ----------------------------------------------")
        calls = []

        class Counting:
            def __init__(self, c):
                self.c = c

            def execute(self, *a, **k):
                calls.append(a[0])
                return self.c.execute(*a, **k)

            def __getattr__(self, n):
                return getattr(self.c, n)

        orig = T.get_db
        T.get_db = lambda: Counting(orig())
        try:
            T.stats(refresh=True)
            ok("stats() = 2 queries (steps + 2 knobs)", len(calls) == 2, len(calls))
            del calls[:]
            T.stats()
            ok("stats() again within 10 min = 0 queries (cached)", len(calls) == 0, len(calls))
        finally:
            T.get_db = orig

        requester = mkuser("trk_req", "production_manager")
        arabic = mkuser("trk_ar", "production_manager", "ar")
        made = [svc.create_pr({"title": "Tracker %d" % i, "department": "Production", "currency": "EGP"},
                              [{"item": "Gloves", "qty": 2, "unit_price": 100}], requester, submit=True)
                for i in range(5)]
        prs = [dict(conn.execute("SELECT * FROM pr_requests WHERE id=?", (p,)).fetchone()) for p, _ in made]
        nd, _ = svc.create_pr({"title": "No department", "department": "", "currency": "EGP"},
                              [{"item": "Gloves", "qty": 1, "unit_price": 10}], requester, submit=False)
        good, why = svc.submit_pr(nd, requester)
        ok("a request without a department cannot be submitted (owner, 2026-11-29)",
           not good and why == "dept_required", why)
        T.get_db = lambda: Counting(orig())
        try:
            del calls[:]
            rs = T.row_status(prs)
            ok("row_status() for 5 requests = 1 query (stats cached)", len(calls) == 1, len(calls))
        finally:
            T.get_db = orig
        ok("every pending request gets a line with a stage and an ETA",
           len(rs) == 5 and all(v["stages"] and v["eta"] for v in rs.values()), rs)
        steps_seen = {}
        svc.waiting_on(prs, steps_out=steps_seen)
        T.get_db = lambda: Counting(orig())
        try:
            del calls[:]
            rs2 = T.row_status(prs, steps=steps_seen)
            ok("row_status() on waiting_on's steps = 0 queries", len(calls) == 0, len(calls))
        finally:
            T.get_db = orig
        ok("... and gives the same lines", rs2 == rs)

        print("\n--- 4. the pages -------------------------------------------------")
        pid, pno = made[0]
        # owner 2026-11-28: the tracker is for the super admin only (for now)
        plain = [GET(requester, u).get_data(as_text=True) for u in
                 ("/procurement/pr/%d" % pid, "/procurement/list?mine=1", "/my-work")]
        ok("non-super-admin sees no tracker (detail / list / my-work)",
           'id="prTrack"' not in plain[0] and all('class="trk-line"' not in h for h in plain[1:]))
        conn.execute("UPDATE users SET role='super_admin' WHERE username IN ('trk_req','trk_ar')")
        conn.commit()
        r = GET(requester, "/procurement/pr/%d" % pid)
        html = r.get_data(as_text=True)
        ok("detail 200", r.status_code == 200, r.status_code)
        ok("tracker panel rendered with an ETA and the estimate note",
           'id="prTrack"' in html and 'data-i18n="track.eta"' in html
           and 'data-i18n="track.estimate"' in html)
        ok("current step marked aria-current", 'aria-current="step"' in html)
        # The state hold_request leaves behind (who may hold is tests_workflow's job).
        conn.execute("UPDATE pr_requests SET hold_reason='waiting for the spec', held_by='x', "
                     "held_at=? WHERE id=?", (ago(0), pid))
        conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND status='pending'", (ago(130), pid))
        conn.commit()
        held = GET(requester, "/procurement/pr/%d" % pid).get_data(as_text=True)
        ok("held request: no ETA, says why", 'data-i18n="track.why_held"' in held
           and 'data-i18n="track.eta"' not in held)
        ok("held 130h: not called overdue, no red", 'data-i18n="track.overdue"' not in held
           and "is-crit" not in held)
        dpid, _ = svc.create_pr({"title": "Tracker draft", "department": "Production", "currency": "EGP"},
                                [{"item": "Gloves", "qty": 1, "unit_price": 10}], requester, submit=False)
        dr = GET(requester, "/procurement/pr/%d" % dpid).get_data(as_text=True)
        ok("draft (no ladder yet): the panel says why there is no estimate",
           'id="prTrack"' in dr and 'data-i18n="track.why_draft"' in dr and 'class="trk-steps"' not in dr)
        conn.execute("UPDATE pr_requests SET status='approved', hold_reason=NULL, approved_at=? WHERE id=?",
                     (ago(1), made[1][0]))
        conn.execute("UPDATE pr_steps SET status='approved', acted_at=? WHERE pr_id=?", (ago(1), made[1][0]))
        conn.commit()
        appr = GET(requester, "/procurement/pr/%d" % made[1][0]).get_data(as_text=True)
        ok("approved request: 'Fully approved', no ETA", 'data-i18n="track.complete"' in appr
           and 'data-i18n="track.eta"' not in appr)
        conn.execute("UPDATE pr_requests SET requester=? WHERE id=?", (arabic["username"], made[2][0]))
        conn.commit()
        ar = GET(arabic, "/procurement/pr/%d" % made[2][0]).get_data(as_text=True)
        ok("Arabic reader: page is RTL and the tracker renders",
           'dir="rtl"' in ar and 'id="prTrack"' in ar and 'data-i18n="track.title"' in ar)
        lst = GET(requester, "/procurement/list?mine=1").get_data(as_text=True)
        ok("requester's list rows carry the one-line status", lst.count('class="trk-line"') >= 2,
           lst.count('class="trk-line"'))
        real_rs = T.row_status

        def boom(*a, **k):
            raise RuntimeError("tracker broke")
        T.row_status = boom
        try:
            r = GET(requester, "/procurement/list?mine=1")
            ok("a broken tracker never 500s the list", r.status_code == 200
               and 'class="trk-line"' not in r.get_data(as_text=True), r.status_code)
        finally:
            T.row_status = real_rs
        mw = GET(requester, "/my-work").get_data(as_text=True)
        ok("/my-work rows carry the one-line status", 'class="trk-line"' in mw)

        print("\n--- 5. i18n -----------------------------------------------------")
        import json
        import re
        used = set(re.findall(r'data-i18n="(track\.[a-z_]+)', open(
            REPO / "app/templates/approvals/_track.html", encoding="utf-8").read()
            + open(REPO / "app/templates/approvals/_track_line.html", encoding="utf-8").read()))
        used |= {"track.why_" + s for s in ("draft", "held", "rejected", "cancelled")}
        used.discard("track.why_")
        for lang in ("en", "ar", "tr"):
            d = json.load(open(REPO / ("app/static/i18n/%s.json" % lang), encoding="utf-8"))
            ok("%s has every track.* key" % lang, not (used - set(d)), used - set(d))

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    if FAIL:
        print("FAILED:\n  " + "\n  ".join(FAIL))
        sys.exit(1)


if __name__ == "__main__":
    main()

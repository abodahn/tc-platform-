# -*- coding: utf-8 -*-
"""
Approval bottleneck report self-test — throwaway database.
    python -m app.approvals.tests_bottleneck

Covered: the wait timeline on fixtures (straight ladder = activated_at -> acted_at,
parallel signers, on-hold time excluded but the pre-hold part kept, a send-back
loop counted as two waits, rejection -> resubmission, legacy rows), the report on
a seeded database (per stage / role / department / priority, p90, threshold
shares, open + held waits, draft and PO-revision signs excluded, the period
filter, slowest requests, the per-person table only on request), the query
budget, the page / Excel / permissions (super_admin + proc_admin only), the nav,
global search, the digest line, and the i18n keys in EN / AR / TR.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="bottleneck_"))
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
    from app.approvals import bottleneck as B
    NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def T(h):
        return NOW - timedelta(hours=h)

    def sign(h, seq, stage, action="sign", key=None):
        return {"t": T(h), "seq": seq, "stage": stage, "action": action, "key": key or (seq, stage, h)}

    def mark(h, action, detail=""):
        return {"t": T(h), "action": action, "detail": detail}

    print("\n--- 1. the wait timeline on fixtures ------------------------------")
    pr = {"status": "approved", "current_seq": 3, "submitted_at": None}
    w = B._waits(pr, [sign(90, 1, "warehouse"), sign(60, 2, "purchasing"), sign(10, 3, "finance")],
                 [mark(100, "submitted")], {})
    ok("straight ladder: 10h, 30h, 50h", [round(x["hours"]) for x in w] == [10, 30, 50],
       [x["hours"] for x in w])
    w = B._waits(pr, [sign(90, 1, "warehouse"), sign(80, 2, "purchasing"), sign(50, 2, "finance"),
                      sign(40, 3, "cfo")], [mark(100, "submitted")], {})
    ok("parallel rung: both signers wait from when the rung opened (10h, 40h); next from the last",
       [round(x["hours"]) for x in w] == [10, 10, 40, 10], [x["hours"] for x in w])
    w = B._waits(pr, [sign(90, 1, "warehouse"), sign(20, 2, "finance")],
                 [mark(100, "submitted"), mark(80, "held"), mark(40, "resumed")], {})
    ok("hold: 10h before + 20h after resume, the 40h on hold not counted",
       round(w[1]["hours"]) == 30, w[1]["hours"])
    w = B._waits(dict(pr, current_seq=2),
                 [sign(90, 1, "warehouse"), sign(80, 2, "finance", "sign"), sign(50, 1, "warehouse"),
                  sign(30, 2, "finance")],
                 [mark(100, "submitted"), mark(70, "sent_back")], {})
    ok("send-back loop: warehouse waited twice (10h, 20h), finance twice (10h, 20h)",
       [(x["stage"], round(x["hours"])) for x in w]
       == [("warehouse", 10), ("finance", 10), ("warehouse", 20), ("finance", 20)],
       [(x["stage"], x["hours"]) for x in w])
    w = B._waits(pr, [sign(90, 1, "warehouse", "reject"), sign(20, 1, "warehouse")],
                 [mark(100, "submitted"), mark(30, "submitted")], {})
    ok("reject -> resubmit: the requester's 60h is nobody's wait (10h, 10h)",
       [round(x["hours"]) for x in w] == [10, 10], [x["hours"] for x in w])
    w = B._waits(dict(pr, submitted_at=T(100).strftime(TS)), [sign(90, 1, "warehouse", key="k")],
                 [], {"k": T(95)})
    ok("legacy row with no trail: its own activated_at (5h)", round(w[0]["hours"]) == 5, w[0]["hours"])
    w = B._waits(dict(pr, submitted_at=T(100).strftime(TS)), [sign(90, 1, "warehouse")], [], {})
    ok("no trail, no activated_at: from submitted_at (10h)", round(w[0]["hours"]) == 10)
    from app.approvals import constants as C
    lad = {1: {"warehouse"}, 2: {"purchasing"}, 3: {"finance"}}
    w = B._waits(dict(pr, id=1), [sign(90, 1, "warehouse"), sign(80, 2, "purchasing"),
                                  sign(50, 2, "purchasing"), sign(40, 3, "finance")],
                 [mark(100, "submitted"),
                  mark(60, "sent_back", "Sent back from %s to %s — fix the spec"
                       % (C.stage_label("finance"), C.stage_label("purchasing")))], {}, lad)
    fin = [x for x in w if x["stage"] == "finance"]
    ok("send-back: the sender's wait counts too (finance 20h + 10h = 30h, 2 waits)",
       len(fin) == 2 and round(sum(x["hours"] for x in fin)) == 30
       and fin[0]["action"] == "sent_back" and fin[0]["user"] == "",
       [(x["stage"], x["action"], x["hours"]) for x in w])
    w = B._waits(dict(pr, id=1, status="cancelled"), [sign(90, 1, "warehouse")],
                 [mark(100, "submitted"), mark(70, "cancelled", "x")], {}, lad)
    ok("cancel: the open rung's 20h is a wait of that rung",
       [(x["stage"], round(x["hours"])) for x in w] == [("warehouse", 10), ("purchasing", 20)],
       [(x["stage"], x["hours"]) for x in w])
    ic = C.ITEM_CONTROL_STAGE
    w = B._waits(dict(pr, id=1), [sign(95, 1, "warehouse"), sign(60, 2, ic), sign(50, 3, "warehouse_manager")],
                 [mark(100, "submitted"), mark(70, "item_control_added",
                                               "Item control ...; the request now waits for their signature.")],
                 {}, {1: {"warehouse"}, 2: {ic}, 3: {"warehouse_manager"}})
    ok("item control put in front of the live rung: IC 10h, WHM 25h + 10h = 35h",
       [(x["stage"], round(x["hours"])) for x in w] == [("warehouse", 5), (ic, 10), ("warehouse_manager", 35)],
       [(x["stage"], x["hours"]) for x in w])
    w = B._waits(dict(pr, id=1), [sign(95, 1, "warehouse"), sign(80, 2, "finance"), sign(60, 2, "finance"),
                                  sign(50, 2, "cfo")],
                 [mark(100, "submitted"), mark(70, "signatures_recollected", "x")], {},
                 {1: {"warehouse"}, 2: {"finance", "cfo"}})
    ok("recollection of a co-signer on the live rung: the rung keeps waiting (cfo 45h)",
       round(w[-1]["hours"]) == 45 and w[-1]["stage"] == "cfo", [(x["stage"], x["hours"]) for x in w])
    w = B._waits(dict(pr, id=1), [sign(95, 1, "warehouse"), sign(80, 2, "finance"), sign(60, 2, "finance"),
                                  sign(50, 3, "cfo")],
                 [mark(100, "submitted"), mark(70, "signatures_recollected", "x")], {},
                 {1: {"warehouse"}, 2: {"finance"}, 3: {"cfo"}})
    ok("recollection below the live rung: it re-lands (finance re-sign 10h, cfo 10h)",
       [round(x["hours"]) for x in w] == [5, 15, 10, 10], [(x["stage"], x["hours"]) for x in w])
    f, t = B.period({}, NOW)
    ok("default period = last 90 days ending today", (t - f).days == 89 and t == NOW.date())
    f, t = B.period({"from": "2020-01-01", "to": "2030-01-01"}, NOW)
    ok("period: never past today, at most 400 days", t == NOW.date() and (t - f).days == 399)
    for bad in ({"to": "0001-01-01"}, {"to": "0001-01-05"}, {"from": "9999-12-31"},
                {"from": "0001-01-01", "to": "9999-12-31"}, {"from": "2027-06-01"}):
        try:
            f, t = B.period(bad, NOW)
            B.datetime(t.year, t.month, t.day) + timedelta(days=1)
            good = f <= t <= NOW.date() and f.year >= 2000
        except (OverflowError, ValueError) as e:
            good, f, t = False, e, None
        ok("period %s: no crash, ends no later than today" % bad, good, (f, t))
    ok("hours(): 7.5 / 31 / —", (B.hours(7.46), B.hours(31.4), B.hours(None)) == ("7.5", "31", "—"))

    with app.app_context():
        from app.db import get_db
        from app.approvals.schema import create_and_seed
        conn = get_db()
        create_and_seed(conn)
        for t in ("pr_sign_events", "pr_events", "pr_steps", "pr_requests"):   # the demo seed
            conn.execute("DELETE FROM %s" % t)
        conn.commit()

        def mkuser(username, role, lang="en"):
            from werkzeug.security import generate_password_hash
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, role, "
                "is_active, lang_pref, created_at) VALUES (?,?,?,?,1,?,'2026-01-01')",
                (username, generate_password_hash("x"), "Test " + username, role, lang))
            conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        def GET(user, url):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            g.pop("user", None)
            return c.get(url)

        real = datetime.now(timezone.utc)

        def ago(h):
            return (real - timedelta(hours=h)).strftime(TS)

        signer = mkuser("bn_store", "storekeeper")
        fin = mkuser("bn_fin", "finance_manager")

        def mkpr(no, status, dept, prio, cur, submitted_h, hold_h=None):
            c = conn.execute(
                "INSERT INTO pr_requests (pr_no, title, status, department, priority, current_seq, "
                "is_active, submitted_at, hold_reason, held_at, created_at) VALUES (?,?,?,?,?,?,1,?,?,?,?)",
                (no, "Fake " + no, status, dept, prio, cur, ago(submitted_h) if submitted_h else None,
                 "spec query" if hold_h else None, ago(hold_h) if hold_h else None, ago(500)))
            pid = c.lastrowid
            if submitted_h:
                conn.execute("INSERT INTO pr_events (pr_id, actor, action, detail, created_at) "
                             "VALUES (?,?,?,?,?)", (pid, "x", "submitted", "", ago(submitted_h)))
            return pid

        def step(pid, seq, stage, status, act_h=None, acted_h=None, user=None, role=None):
            conn.execute(
                "INSERT INTO pr_steps (pr_id, seq, stage, status, activated_at, acted_at, approver_user, "
                "approver_role, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (pid, seq, stage, status, ago(act_h) if act_h is not None else None,
                 ago(acted_h) if acted_h is not None else None, user, role, ago(500)))

        def ev(pid, seq, stage, h, user, action="approve"):
            conn.execute("INSERT INTO pr_sign_events (code, pr_id, seq, stage, action, signer, created_at) "
                         "VALUES (?,?,?,?,?,?,?)", ("c%d_%d_%s_%d" % (pid, seq, stage, h), pid, seq,
                                                    stage, action, user, ago(h)))

        print("\n--- 2. the report on a seeded database ----------------------------")
        # A: approved. warehouse 10h, finance 100h (over the 4-day red line).
        a = mkpr("BN-A", "approved", "Sewing", "urgent", 2, 200)
        step(a, 1, "warehouse", "approved", 200, 190, "bn_store", "storekeeper")
        step(a, 2, "finance", "approved", 190, 90, "bn_fin", "finance_manager")
        ev(a, 1, "warehouse", 190, "bn_store")
        ev(a, 2, "finance", 90, "bn_fin")
        ev(a, 1001, "finance", 80, "bn_fin")              # a PO revision sign: not a rung
        # B: pending on finance for 60h (open), warehouse 20h.
        b = mkpr("BN-B", "pending", "Cutting", "normal", 2, 80)
        step(b, 1, "warehouse", "approved", 80, 60, "bn_store", "storekeeper")
        step(b, 2, "finance", "pending", 60)
        ev(b, 1, "warehouse", 60, "bn_store")
        # C: on hold — open on warehouse, activated 30h ago, held 10h ago -> 20h.
        c = mkpr("BN-C", "pending", "Cutting", "top_urgent", 1, 30, hold_h=10)
        step(c, 1, "warehouse", "pending", 30)
        # D: a draft: never submitted, nothing counts.
        d = mkpr("BN-D", "draft", "Sewing", "normal", 1, None)
        step(d, 1, "warehouse", "pending", None)
        # E: legacy, signed before sign events existed: warehouse 30h, in pr_steps only.
        e = mkpr("BN-E", "approved", "Sewing", "normal", 1, 50)
        step(e, 1, "warehouse", "approved", 50, 20, "bn_store", "storekeeper")
        # F: signed 200 days ago — outside the 90-day window.
        f_ = mkpr("BN-F", "approved", "Sewing", "normal", 1, 24 * 200 + 5)
        step(f_, 1, "warehouse", "approved", 24 * 200 + 5, 24 * 200, "bn_store", "storekeeper")
        ev(f_, 1, "warehouse", 24 * 200, "bn_store")
        conn.commit()

        v = B.report({}, people=True)
        st = {r["key"]: r for r in v["stages"]}
        ok("warehouse: A 10h + B 20h + E 30h + C 20h open = 4 waits, median 20",
           (st["warehouse"]["n"], round(st["warehouse"]["median"])) == (4, 20),
           (st["warehouse"]["n"], st["warehouse"]["median"]))
        ok("finance: A 100h + B 60h open = 2 waits, median 80, p90 100",
           (st["finance"]["n"], round(st["finance"]["median"]), round(st["finance"]["p90"])) == (2, 80, 100),
           (st["finance"]["n"], st["finance"]["median"], st["finance"]["p90"]))
        ok("finance: 100% over the 2-day amber line, 50% over the 4-day red",
           (st["finance"]["warn_pct"], st["finance"]["over_pct"]) == (100, 50),
           (st["finance"]["warn_pct"], st["finance"]["over_pct"]))
        ok("open now: finance 1 (60h), warehouse 1 held (20h — the clock stopped at held_at)",
           (st["finance"]["open_n"], round(st["finance"]["open_oldest"]), st["warehouse"]["open_n"],
            st["warehouse"]["open_held"], round(st["warehouse"]["open_oldest"])) == (1, 60, 1, 1, 20),
           (st["finance"]["open_n"], st["finance"]["open_oldest"], st["warehouse"]["open_oldest"]))
        ok("draft and the 200-day-old sign are not counted; the PO-revision sign is not a rung",
           v["n"] == 6 and set(st) == {"warehouse", "finance"}, (v["n"], list(st)))
        ok("headline: requests wait most at finance (160h of 240h = 67%)",
           v["top"]["key"] == "finance" and round(v["top"]["total"]) == 160 and v["top"]["share"] == 67,
           (v["top"]["key"], v["top"]["total"], v["top"]["share"]))
        roles = {r["key"]: r for r in v["roles"]}
        ok("by signer ROLE: storekeeper 3 completed, finance manager 1 (open waits have no signer)",
           (roles["storekeeper"]["n"], roles["finance_manager"]["n"]) == (3, 1), list(roles))
        ok("role names are labels, not keys", all(r["label"] != "finance_manager" for r in v["roles"]))
        depts = {r["key"]: r["n"] for r in v["depts"]}
        ok("by department: Sewing 3, Cutting 3", depts == {"Sewing": 3, "Cutting": 3}, depts)
        prios = [(r["key"], r["n"]) for r in v["prios"]]
        ok("by priority, most urgent first", prios == [("top_urgent", 1), ("urgent", 2), ("normal", 3)], prios)
        ok("per person: two signers", sorted(r["key"] for r in v["people"]) == ["bn_fin", "bn_store"])
        ok("per person only on request", B.report({})["people"] == [])
        ok("slowest: A (110h) first, longest at finance",
           v["slowest"][0]["pr_no"] == "BN-A" and round(v["slowest"][0]["hours"]) == 110
           and v["slowest"][0]["worst"] == "finance", v["slowest"][:1])
        ok("slowest: the held request is flagged",
           any(r["pr_no"] == "BN-C" and r["held"] for r in v["slowest"]))
        ok("trend: one point per week of the period, per stage",
           v["trend"] and all(len(t["points"]) == len(v["weeks"]) for t in v["trend"])
           and 13 <= len(v["weeks"]) <= 14, len(v["weeks"]))
        old = B.report({"from": (real - timedelta(days=300)).date().isoformat(),
                        "to": (real - timedelta(days=150)).date().isoformat()})
        ok("a past period: only the old sign, and no open waits in the distribution",
           old["n"] == 1 and old["stages"][0]["key"] == "warehouse", old["n"])
        ss = B.slowest_stage(conn)
        ok("slowest_stage(): finance 100h — waits that ENDED this week only (B's open 60h is not one)",
           ss is not None and ss[0] == "finance" and round(ss[1]) == 100, ss)
        # a request idle on the CEO rung for 60 days must not become "this week's slowest stage"
        z = mkpr("BN-Z", "pending", "Sewing", "normal", 1, 24 * 60)
        step(z, 1, "ceo", "pending", 24 * 60)
        conn.commit()
        ss = B.slowest_stage(conn)
        ok("slowest_stage(): a stale open request does not win the digest line", ss and ss[0] != "ceo", ss)
        conn.execute("DELETE FROM pr_steps WHERE pr_id=?", (z,))
        conn.execute("DELETE FROM pr_events WHERE pr_id=?", (z,))
        conn.execute("DELETE FROM pr_requests WHERE id=?", (z,))
        conn.commit()
        empty = B.report({"from": (real - timedelta(days=120)).date().isoformat(),
                          "to": (real - timedelta(days=110)).date().isoformat()})
        ok("an empty past period: no completed waits in it", empty["n"] == 0, empty["n"])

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

        orig = B.get_db
        B.get_db = lambda: Counting(orig())
        try:
            B.report({}, people=True)
            ok("report() = 5 queries, whatever the row count", len(calls) == 5, len(calls))
        finally:
            B.get_db = orig

        print("\n--- 4. page, Excel, permissions, nav, search ------------------------")
        sa = dict(conn.execute("SELECT * FROM users WHERE role='super_admin' ORDER BY id").fetchone())
        pa = mkuser("bn_padmin", "it_director")
        pa_ar = mkuser("bn_padmin_ar", "it_director", "ar")
        req = mkuser("bn_req", "production_manager")
        r = GET(sa, "/procurement/bottlenecks")
        html = r.get_data(as_text=True)
        ok("super admin: 200 with the per-person table", r.status_code == 200 and "proc-bn-people" in html,
           r.status_code)
        r = GET(pa, "/procurement/bottlenecks")
        html = r.get_data(as_text=True)
        ok("proc_admin: 200, no per-person table", r.status_code == 200 and "proc-bn-people" not in html)
        ok("page: headline, stage table, trend, slowest link",
           "bn.where" in html and "bn-stat" in html and "bn-bars" in html
           and "/procurement/pr/%d" % a in html)
        ok("one view switcher only (Slowest): the aggregate tables do not share ?view",
           html.count("data-lv-bar=") == 1 and html.count("data-lv-key=") == 1
           and 'data-lv-bar="proc-bn-slow"' in html)
        ok("hour unit is translatable, no bare ' h<'", 'data-i18n="track.hours"' in html
           and " h</bdi>" not in html)
        ok("trend: row LTR like the axis, per-week values for screen readers",
           'class="bn-tr" dir="ltr"' in html and 'class="sr-only"' in html)
        r = GET(pa, "/procurement/bottlenecks?to=0001-01-05")
        ok("?to=0001-01-05: 200, not a 500", r.status_code == 200, r.status_code)
        r = GET(pa, "/procurement/bottlenecks.xlsx?from=9999-12-31")
        ok("Excel ?from=9999-12-31: 200, not a 500", r.status_code == 200, r.status_code)
        conn.execute("UPDATE pr_requests SET is_active=0")     # nothing open, nothing signed
        conn.commit()
        eh = GET(pa, "/procurement/bottlenecks").get_data(as_text=True)
        conn.execute("UPDATE pr_requests SET is_active=1")
        conn.commit()
        ok("empty period: one empty state, no KPIs or empty tables",
           'data-i18n="bn.empty"' in eh and "bn.none" not in eh and 'class="kpi' not in eh)
        ok("page carries no money", "data-lv-amount" not in html)
        ok("sidebar: Bottlenecks for proc_admin", 'data-navkey="proc_bottleneck"' in html)
        r = GET(pa_ar, "/procurement/bottlenecks")
        ok("Arabic reader: 200, stage names in Arabic",
           r.status_code == 200 and re.search("[؀-ۿ]", r.get_data(as_text=True)))
        for who, u in (("requester (proc_view)", req), ("storekeeper (signer)", signer),
                       ("finance manager (signer)", fin)):
            r = GET(u, "/procurement/bottlenecks")
            ok("%s: refused" % who, r.status_code in (302, 403), r.status_code)
            r = GET(u, "/procurement/bottlenecks.xlsx")
            ok("%s: Excel refused" % who, r.status_code in (302, 403), r.status_code)
            ok("%s: no sidebar entry" % who,
               'data-navkey="proc_bottleneck"' not in GET(u, "/procurement/").get_data(as_text=True))
        r = GET(sa, "/procurement/bottlenecks.xlsx")
        ok("Excel: an xlsx attachment", r.status_code == 200
           and r.headers["Content-Type"].startswith("application/vnd.openxmlformats")
           and "attachment" in r.headers.get("Content-Disposition", ""), r.status_code)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        cells = [c for row in wb.active.iter_rows(values_only=True) for c in row if c is not None]
        ok("Excel: stage table, person table (super admin), slowest requests",
           "By stage" in cells and "By person (completed waits)" in cells and "BN-A" in cells)
        r = GET(pa, "/procurement/bottlenecks.xlsx")
        cells = [c for row in openpyxl.load_workbook(io.BytesIO(r.data)).active.iter_rows(values_only=True)
                 for c in row if c is not None]
        ok("Excel for proc_admin: no person table", "By person (completed waits)" not in cells)
        hits = GET(pa, "/search?q=bottleneck").get_json() or {}
        ok("global search finds the page for proc_admin",
           any(x.get("url") == "/procurement/bottlenecks" for x in hits.get("results", [])), hits)
        hits = GET(pa_ar, "/search?q=" + "اختناقات").get_json() or {}
        hit = [x for x in hits.get("results", []) if x.get("url") == "/procurement/bottlenecks"]
        ok("global search result is in the reader's language (Arabic)",
           hit and re.search("[؀-ۿ]", hit[0]["name"]) and re.search("[؀-ۿ]", hit[0]["sub"]), hit)
        hits = GET(req, "/search?q=bottleneck").get_json() or {}
        ok("... and not for a requester",
           not any(x.get("url") == "/procurement/bottlenecks" for x in hits.get("results", [])))

        print("\n--- 5. weekly digest line -----------------------------------------")
        from app.approvals import digest as D
        data = D.collect(conn)
        ok("digest data carries the slowest stage", data.get("slowest") and data["slowest"][0] == "finance",
           data.get("slowest"))
        _s, html_en, text_en = D.build("en", data, False, None, bottleneck=True)
        from app.approvals.reminder_emails import stage_name
        ok("EN line for the report's readers",
           "Slowest stage this week: %s, median 100 h" % stage_name("finance", "en") in text_en,
           text_en[:300])
        _s, html_ar, _t = D.build("ar", data, True, None, bottleneck=True)
        ok("AR line", "أبطأ مرحلة هذا الأسبوع" in html_ar)
        _s, html_no, text_no = D.build("en", data, True, None)
        ok("no line for other digest readers", "Slowest stage" not in text_no)
        ok("approved value still lands on the approvals line", "EGP" in text_no.splitlines()[2])

        conn.close()

    print("\n--- 6. i18n --------------------------------------------------------")
    dicts = {l: json.loads((REPO / ("app/static/i18n/%s.json" % l)).read_text(encoding="utf-8"))
             for l in ("en", "ar", "tr")}
    tpl = (REPO / "app/templates/approvals/bottleneck.html").read_text(encoding="utf-8")
    used = set(re.findall(r'data-i18n="([a-z][\w.]*)"', tpl)) | {"bn.nav", "bn.role", "bn.role_note",
                                                               "bn.person", "bn.person_note"}
    used |= {"bn.p." + p for p in B._PRIO} | {"bn.d", "bn.d1", "bn.d2", "bn.d11"}
    missing = [(l, k) for l in dicts for k in used if k not in dicts[l]]
    ok("every key the page uses exists in EN / AR / TR", not missing, missing[:5])
    bn = [k for k in dicts["en"] if k.startswith("bn.")]
    ok("bn.* keys translated (AR differs from EN)", all(dicts["ar"][k] != dicts["en"][k] for k in bn))
    ok("Arabic day counts agree with the number (يومين / أيام)",
       dicts["ar"]["bn.d2"] == "يومين" and dicts["ar"]["bn.d"] == "أيام")
    raw = (REPO / "app/static/i18n/en.json").read_bytes()
    ok("i18n JSON stays CRLF", b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""))

    print("\n%d passed, %d failed" % (sum(PASS), len(FAIL)))
    for f in FAIL:
        print("  FAILED: " + f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())

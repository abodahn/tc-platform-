"""On the way: the team dashboard, the tracker past approval, and the super
admin's audit trail as a table.

    python -m app.approvals.tests_on_the_way
"""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "otw.db")
    config.Config.SMTP_HOST = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def run():
    app = _app()
    from flask import g
    # First of all hooks: the app-wide ones (scope lock, item control) read
    # current_user too, and one app context would hand them the previous user.
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    with app.app_context():
        from app.approvals import services as svc, otw
        from app.db import get_db

        today = svc.now_local().date()
        day = lambda n: (today + timedelta(days=n)).isoformat()            # noqa: E731
        ago = lambda d: (datetime.now(timezone.utc) - timedelta(days=d)).strftime(  # noqa: E731
            "%Y-%m-%d %H:%M:%S")

        c = get_db()
        ids, U = {}, {}
        for un, name, role in (("ow.buyer", "Bilal Buyer", "purchasing_manager"),
                               ("ow.store", "Sara Store", "storekeeper"),
                               ("ow.whm", "Walid Warehouse", "warehouse_manager"),
                               ("ow.alice", "Alice Ahmed", "normal_user"),
                               ("ow.bob", "Bob Badr", "normal_user"),
                               ("ow.sa", "Super Sam", "super_admin"),
                               ("ow.itsm", "Ian Itsm", "itsm_user")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                      "created_at) VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, name, role))
            ids[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            U[un] = {"username": un, "id": ids[un], "role": role}
        c.commit()
        c.close()
        buyer, store, alice, bob = U["ow.buyer"], U["ow.store"], U["ow.alice"], U["ow.bob"]
        svc.create_vendor({"name": "OTW Alpha", "email": "a@example.test"}, buyer)

        def x(sql, *a):
            conn = get_db()
            try:
                conn.execute(sql, a)
                conn.commit()
            finally:
                conn.close()

        def q(sql, *a):
            conn = get_db()
            try:
                return [dict(r) for r in conn.execute(sql, a).fetchall()]
            finally:
                conn.close()

        def client(un):
            cli = app.test_client()
            with cli.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = ids[un], 0, "tok"
            return cli

        def ordered(title, who, promised, opened=10, approved=7):
            pid, _ = svc.create_pr({"title": title, "department": "IT"},
                                   [{"item": title + " item", "qty": 4, "unit_price": 100,
                                     "vendor": "OTW Alpha"}], who, submit=False, priced=True)
            x("UPDATE proc_vendors SET status='approved' WHERE name='OTW Alpha'")
            x("UPDATE pr_requests SET status='approved', created_at=?, approved_at=? WHERE id=?",
              ago(opened), ago(approved), pid)
            ok, msg = svc.issue_po(pid, buyer)
            assert ok, msg
            x("UPDATE pr_purchase_orders SET promised_date=? WHERE pr_id=?", promised, pid)
            return pid

        p_late = ordered("Late cones", alice, day(-3))
        assert svc.mark_in_transit(p_late, buyer, "DHL 4471")[0]
        p_bob = ordered("Bob paper", bob, day(2))
        p_part = ordered("Part thread", alice, day(5))
        item = q("SELECT id FROM pr_items WHERE pr_id=?", p_part)[0]["id"]
        assert svc.receive_items(p_part, {item: 1}, store)[0]
        p_today = ordered("Today zips", bob, day(0))
        assert svc.mark_in_transit(p_today, buyer)[0]
        p_wait, _ = svc.create_pr({"title": "Still pending", "department": "IT"},
                                  [{"item": "Pen", "qty": 1, "unit_price": 5}], alice,
                                  submit=True, priced=True)
        # fully approved, PO not issued yet: the board's first station
        p_appr, _ = svc.create_pr({"title": "Approved boxes", "department": "IT"},
                                  [{"item": "Box", "qty": 2, "unit_price": 50, "vendor": "OTW Alpha"}],
                                  bob, submit=False, priced=True)
        x("UPDATE pr_requests SET status='approved', vendor='OTW Alpha', created_at=?, "
          "approved_at=? WHERE id=?", ago(10), ago(7), p_appr)
        pr_no = {r["id"]: r["pr_no"] for r in q("SELECT id, pr_no FROM pr_requests")}

        # -- (1) grouping, late flag, sort, counts
        v = otw.board(buyer)
        sec = {s["key"]: [r["id"] for r in s["rows"]] for s in v["sections"]}
        assert [s["key"] for s in v["sections"]] == ["late", "in_transit", "po_issued",
                                                     "partially_received", "approved"]
        assert sec["approved"] == [p_appr], sec
        # late orders sit in their own group whatever their stage, then soonest first
        assert sec["late"] == [p_late] and sec["in_transit"] == [p_today], sec
        assert sec["po_issued"] == [p_bob] and sec["partially_received"] == [p_part], sec
        assert p_wait not in sum(sec.values(), [])
        rows = {r["id"]: r for s in v["sections"] for r in s["rows"]}
        assert rows[p_late]["chip"] == "late" and rows[p_late]["late"] == 3
        assert rows[p_late]["note"] == "DHL 4471", rows[p_late]["note"]
        assert rows[p_today]["chip"] == "today" and rows[p_bob]["chip"] == "week"
        assert rows[p_bob]["left"] == 2
        a_row = next(r for s in v["sections"] for r in s["rows"] if r["id"] == p_appr)
        assert a_row["chip"] == "none" and a_row["date"] is None, a_row
        assert [o["vendor"] for o in a_row["vendors"]] == ["OTW Alpha"], a_row["vendors"]
        assert [s["state"] for s in a_row["steps"]][:3] == ["done", "done", "current"], a_row["steps"]
        assert v["counts"] == {"in_transit": 2, "po_issued": 1, "partially_received": 1,
                               "approved": 1, "late": 1, "today": 1, "week": 3, "received": 0}, v["counts"]
        st = {s["key"]: s for s in rows[p_late]["steps"]}
        assert [s["key"] for s in rows[p_late]["steps"]] == ["opened", "approved", "po_issued",
                                                             "in_transit", "received"]
        assert st["in_transit"]["state"] == "done" and st["received"]["state"] == "current"
        assert st["approved"]["took_h"] and 70 < st["approved"]["took_h"] < 74      # 3 days
        assert v["cycle"]["approve"]["days"] == 3.0 and v["cycle"]["approve"]["n"] == 5
        # pipeline: ordered -> on the way -> partly received, late counted per station
        assert [(p["key"], p["n"], p["late"]) for p in v["pipe"]] == [
            ("approved", 1, 0), ("po_issued", 1, 0), ("in_transit", 2, 1), ("partially_received", 1, 0)], v["pipe"]
        assert [d["late"] for d in v["pipe"][2]["dots"]] == [True, False]     # late dot first
        assert all(0 < d["p"] < 100 for p in v["pipe"] for d in p["dots"])
        # arrivals week: the late pile, today, then each day to today+6
        wk = v["week"]
        assert [d["key"] for d in wk] == ["late", "today"] + ["day"] * 6, wk
        assert [o["id"] for o in wk[0]["rows"]] == [p_late] and wk[0]["rows"][0]["late"] == 3
        assert wk[1]["date"] == day(0) and [o["id"] for o in wk[1]["rows"]] == [p_today]
        assert [o["id"] for o in wk[3]["rows"]] == [p_bob] and wk[3]["date"] == day(2)
        assert [o["id"] for o in wk[6]["rows"]] == [p_part] and wk[7]["date"] == day(6)
        assert wk[0]["rows"][0]["vendor"] == "OTW Alpha"
        fake = [{"id": i, "pr_no": "P%d" % i, "chip": c, "late": lt, "date": d,
                 "vendors": [{"vendor": "V"}]}
                for i, c, lt, d in ((1, "later", 0, day(6)), (2, "later", 0, day(7)),
                                    (3, "none", 0, None), (4, "today", 0, day(0)))]
        wk = otw.arrivals_week(fake, today)
        assert [d["key"] for d in wk] == ["today"] + ["day"] * 6, "no late column without late"
        assert [o["id"] for o in wk[6]["rows"]] == [1] and [o["id"] for o in wk[0]["rows"]] == [4]
        assert sum(len(d["rows"]) for d in wk) == 2, "day+7 and undated stay out"
        # on the way a week ago: both were marked just now, so +2; backdate one -> +1
        assert v["deltas"] == {"in_transit": 2}, v["deltas"]
        x("UPDATE pr_events SET created_at=? WHERE pr_id=? AND action='marked_in_transit'",
          ago(10), p_late)
        assert otw.board(buyer)["deltas"] == {"in_transit": 1}
        # ... one that was on the way a week ago and was closed short since still
        # counts in "then"; re-marking keeps the FIRST stamp
        p_gone = ordered("Gone cones", alice, day(1))
        assert svc.mark_in_transit(p_gone, buyer)[0]
        x("UPDATE pr_events SET created_at=? WHERE pr_id=? AND action='marked_in_transit'",
          ago(10), p_gone)
        otw._recent_received(refresh=True)
        assert otw.board(buyer)["deltas"] == {"in_transit": 1}       # 3 now, 2 then
        assert svc.close_pr(p_gone, buyer, reason="supplier stopped")[0]
        otw._recent_received(refresh=True)
        assert otw.board(buyer)["deltas"] == {"in_transit": 0}       # 2 now, still 2 then
        x("INSERT INTO pr_events (pr_id, actor, action, detail, created_at) "
          "VALUES (?, 'ow.buyer', 'marked_in_transit', 'on the way (again)', ?)", p_gone, ago(1))
        conn = get_db()
        try:
            mg = otw.milestones(conn, [p_gone])[p_gone]
        finally:
            conn.close()
        assert mg["in_transit_first"] < mg["in_transit"] and mg["note"] == "again", mg
        # value on the way: purchasing (full money view) yes, the storekeeper no
        assert v["value"] and v["value"] == round(sum(r["total"] for r in rows.values() if r["status"] != "approved")), v["value"]
        assert otw.board(store)["value"] is None, "storekeeper must not see the value"
        assert otw.board(alice)["value"] is not None       # her own requests: she sees each value
        # cycle bar: four legs, known ones proportional, unknown ones a neutral slice
        bar = v["cycle"]["bar"]
        assert [b["key"] for b in bar] == ["approve", "po", "ship", "arrive"]
        assert bar[3]["days"] is None and bar[3]["pct"] == 12.0
        assert abs(sum(b["pct"] for b in bar) - 100) < 0.1
        # the number at the end of the bar is what the bar adds up to
        assert v["cycle"]["bar_total"] == round(sum(b["days"] for b in bar if b["days"] is not None), 1)
        assert otw.bar_total(otw.cycle_bar({k: {"days": None, "n": 0} for k in otw.LEGS})) is None
        # a known 0-day leg is 0 wide and not "no data"; all-zero does not divide by 0
        z = otw.cycle_bar({"approve": {"days": 1.0, "n": 1}, "po": {"days": 0.0, "n": 1},
                           "ship": {"days": 2.0, "n": 1}, "arrive": {"days": None, "n": 0}})
        assert [b["pct"] for b in z] == [29.33, 0.0, 58.67, 12.0], z
        assert otw.bar_total(z) == 3.0
        z0 = otw.cycle_bar({k: {"days": 0.0, "n": 1} for k in otw.LEGS})
        assert [b["pct"] for b in z0] == [0.0] * 4
        assert [r["id"] for r in otw.board(buyer, f="late")["sections"][0]["rows"]] == [p_late]
        hits = otw.board(buyer, q="bob paper")
        assert [r["id"] for s in hits["sections"] for r in s["rows"]] == [p_bob]

        # -- (1b) supplier on-time math (pure), and the received station
        noon = lambda n: (datetime.combine(today + timedelta(days=n), datetime.min.time())  # noqa: E731
                          .replace(hour=10).strftime("%Y-%m-%d %H:%M:%S"))
        rec = [{"received_at": noon(-10), "pos": [("Acme", day(-10)), ("Beta", day(-9))]},
               {"received_at": noon(-5), "pos": [("Acme", day(-7)), ("Acme", None)]},
               {"received_at": noon(-3), "pos": [("Beta", day(-3)), ("Gone", None)]},
               {"received_at": None, "pos": [("Acme", day(-30))]}]
        opn = [{"vendor": "Acme", "promised_date": day(-4), "days_late": 4},
               {"vendor": "Beta", "promised_date": day(3), "days_late": 0},
               {"vendor": "Gone", "promised_date": None, "days_late": 0}]
        sup = otw.suppliers(rec, opn)
        assert [x["vendor"] for x in sup] == ["Acme", "Beta"], sup       # worst first, no-date out
        a, b = sup
        assert (a["on_time"], a["late"], a["late_now"], a["n"]) == (1, 1, 1, 3), a
        assert a["pct"] == 33 and a["avg_late"] == 3.0 and a["tone"] == "crit", a   # (2 + 4) / 2
        assert (b["pct"], b["n"], b["late_now"], b["avg_late"], b["tone"]) == (100, 2, 0, None, "good")
        assert otw.suppliers([], []) == []
        p_rec = ordered("Got buttons", alice, day(-6))
        p_old = ordered("Old labels", alice, day(-50))
        x("UPDATE pr_requests SET status='received', received_at=? WHERE id=?", ago(5), p_rec)
        x("UPDATE pr_requests SET status='received', received_at=? WHERE id=?", ago(45), p_old)
        otw._recent_received(refresh=True)
        vr = otw.board(buyer)
        assert vr["counts"]["received"] == 1, vr["counts"]              # 45 days ago is not "last 30"
        alpha = {x["vendor"]: x for x in vr["suppliers"]}["OTW Alpha"]
        # received 5 days ago vs promised 6 days ago: late 1; 45 ago vs 50 ago: late 5; open late: 3
        assert (alpha["on_time"], alpha["late"], alpha["late_now"]) == (0, 2, 1), alpha
        assert alpha["pct"] == 0 and alpha["avg_late"] == 3.0, alpha
        assert otw.board(bob)["counts"]["received"] == 0, "requester sees only their own"
        assert otw.board(alice)["counts"]["received"] == 1

        # -- (1c) Trends: the chart math on crafted dates (pure), then on the board
        from datetime import date as _date
        T0 = _date(2026, 6, 15)
        dd = lambda n: T0 + timedelta(days=n)                                # noqa: E731
        H = lambda pos, rec=None, end=None: {"requester": "x", "received": rec,  # noqa: E731
                                             "ended": end, "pos": pos}
        O = lambda iss, due, end=None, gone=False: (iss, due, end, gone)    # noqa: E731
        hA = H([O(dd(-10), dd(-5))])                         # open, late from -4
        hB = H([O(dd(-10), dd(-6))], rec=dd(-6))             # received ON the promised day
        hC = H([O(dd(-10), dd(-8))], rec=dd(-3))             # received late
        hD = H([O(dd(-10), dd(-9))], end=dd(-2))             # cancelled / closed short on -2
        hE = H([O(dd(-2), dd(-20))])                         # ordered after its promise
        hF = H([O(dd(-10), None)])                           # no promised date: never late
        lpd = otw.late_per_day([hA, hB, hC, hD, hE, hF], T0)
        assert len(lpd) == 30 and lpd[-1]["date"] == T0.isoformat()
        at = {x["date"]: x["n"] for x in lpd}
        for n, want in ((0, 2), (-2, 2), (-3, 2), (-4, 3), (-5, 2), (-6, 2), (-8, 1), (-9, 0)):
            assert at[dd(n).isoformat()] == want, (n, at[dd(n).isoformat()], want)
        assert not any(x["n"] for x in otw.late_per_day([hB], T0)), "received on the day is on time"
        dl_ = {x["date"]: x["n"] for x in otw.late_per_day([hD], T0)}
        assert dl_[dd(-3).isoformat()] == 1 and dl_[dd(-2).isoformat()] == 0, "cancelled stays out after"
        # a split request: one order delivered early, the other not due yet -> never late;
        # one order cancelled on -2 counts up to its cancel day only
        hS = H([O(dd(-20), dd(-10), dd(-12)), O(dd(-20), dd(5))])
        assert not any(x["n"] for x in otw.late_per_day([hS], T0)), "delivered order counted late"
        hX = H([O(dd(-20), dd(-6), dd(-2), True), O(dd(-20), dd(5))])
        lx = {x["date"]: x["n"] for x in otw.late_per_day([hX], T0)}
        assert [lx[dd(n).isoformat()] for n in (-6, -5, -3, -2, 0)] == [0, 1, 1, 0, 0], lx
        mo = otw.on_time_by_month([
            H([O(None, _date(2026, 6, 3))], rec=_date(2026, 6, 3)),          # on time (same day)
            H([O(None, _date(2026, 6, 5))], rec=_date(2026, 6, 10)),         # late
            H([O(None, _date(2026, 5, 1))], rec=_date(2026, 4, 20)),         # early
            H([O(None, None)], rec=_date(2026, 4, 2)),                        # no promise: out
            H([O(None, _date(2025, 12, 1))], rec=_date(2025, 12, 30)),       # before the window
            H([O(None, _date(2026, 3, 1)), O(None, _date(2026, 3, 12))], rec=_date(2026, 3, 10)),
            # a cancelled order's promise is not the request's expected arrival
            H([O(None, _date(2026, 6, 1)), O(None, _date(2026, 6, 30), _date(2026, 6, 2), True)],
              rec=_date(2026, 6, 8)),
            H([O(None, _date(2026, 6, 1))])], T0)                             # not received
        assert [m["month"] for m in mo] == ["2026-%02d" % i for i in range(1, 7)], mo
        assert [(m["n"], m["pct"]) for m in mo] == [(0, None), (0, None), (1, 100), (1, 100),
                                                    (0, None), (3, 33)], mo
        assert mo[5]["tone"] == "crit" and mo[2]["tone"] == "good" and mo[0]["tone"] is None
        assert [m["month"] for m in otw.on_time_by_month([], _date(2026, 2, 10))][0] == "2025-09"
        bk = otw.late_buckets([1, 2, 3, 4, 7, 8, 14, 15], [3, 30, 0])
        assert [(b["key"], b["open"], b["received"]) for b in bk] == [
            ("1", 1, 0), ("2-3", 2, 1), ("4-7", 2, 0), ("8-14", 2, 0), ("15+", 1, 1)], bk
        assert otw.bucket(0) is None and otw.bucket(15) == otw.bucket(400) == "15+"
        tb = otw.top_bars({"v%d" % i: i for i in range(1, 11)}, k=8)
        assert [b["label"] for b in tb][:2] == ["v10", "v9"] and tb[-1]["label"] is None
        assert tb[-1]["v"] == 3 and tb[-1]["n_more"] == 2 and tb[0]["pct"] == 100.0
        assert otw._scale(0) == (1, [0, 1]) and otw._scale(7) == (8, [0, 2, 4, 6, 8])
        # on the board: scoped like the list, today's point is the Late counter
        otw._history(refresh=True)
        tb_ = otw.board(buyer)
        tr = tb_["trends"]
        assert tr["late"]["now"] == tb_["counts"]["late"] == 1, (tr["late"]["now"], tb_["counts"])
        # p_rec received 1 day late, p_old 5 days late (both alice), p_late open 3 days late
        assert [(b["key"], b["open"], b["received"]) for b in tr["buckets"]] == [
            ("1", 0, 1), ("2-3", 1, 0), ("4-7", 0, 1), ("8-14", 0, 0), ("15+", 0, 0)], tr["buckets"]
        assert tr["bars"]["kind"] == "value" and tr["months_any"]
        assert abs(sum(b["v"] for b in tr["bars"]["rows"]) - tb_["value"]) <= len(tr["bars"]["rows"])
        assert otw.board(store)["trends"]["bars"]["kind"] == "dept", "no money, no value chart"
        tbob, tal = otw.board(bob)["trends"], otw.board(alice)["trends"]
        assert tbob["late"]["now"] == 0 and tal["late"]["now"] == 1
        assert not tbob["months_any"] and tal["months_any"], "bob received nothing; alice did"
        assert sum(b["open"] + b["received"] for b in tbob["buckets"]) == 0
        # bob sees his own values: his bars are his two open orders only
        assert sum(b["v"] for b in tbob["bars"]["rows"]) == otw.board(bob)["value"] == 800, tbob
        sb = otw.board(store)
        assert [(b["label"], b["v"]) for b in sb["trends"]["bars"]["rows"]] == [
            ("IT", sum(len(s["rows"]) for s in sb["sections"] if s["key"] != "approved"))], sb["trends"]["bars"]
        # ... and from the database: what _history builds for closed-short, split,
        # cancel_po'd and cancel_pr'd requests
        from app.approvals import delivery as dlv

        def hist(pid):
            h = next(h for h in otw._history(refresh=True) if h["id"] == pid)
            return h, {x["date"]: x["n"] for x in otw.late_per_day([h], today)}
        hg, lg = hist(p_gone)
        assert hg["ended"] == today and hg["received"] is None and not any(lg.values()), hg
        svc.create_vendor({"name": "OTW Beta", "email": "b@example.test"}, buyer)

        def split(title, due_a, due_b):
            pid, _ = svc.create_pr({"title": title, "department": "IT"},
                                   [{"item": title + " A", "qty": 2, "unit_price": 100,
                                     "vendor": "OTW Alpha"},
                                    {"item": title + " B", "qty": 3, "unit_price": 50,
                                     "vendor": "OTW Beta"}], alice, submit=False, priced=True)
            x("UPDATE proc_vendors SET status='approved' WHERE name LIKE 'OTW %'")
            x("UPDATE pr_requests SET status='approved', created_at=?, approved_at=? WHERE id=?",
              ago(30), ago(25), pid)
            assert svc.issue_po(pid, buyer)[0]
            x("UPDATE pr_purchase_orders SET issued_at=? WHERE pr_id=?", ago(20), pid)
            x("UPDATE pr_purchase_orders SET promised_date=? WHERE pr_id=? AND vendor='OTW Alpha'",
              due_a, pid)
            x("UPDATE pr_purchase_orders SET promised_date=? WHERE pr_id=? AND vendor='OTW Beta'",
              due_b, pid)
            return pid, {p["vendor"]: p["id"] for p in q(
                "SELECT id, vendor FROM pr_purchase_orders WHERE pr_id=?", pid)}
        # Alpha delivered in full 12 days ago (promised 10 ago), Beta due in 5: never late
        s1, _ = split("Split early", day(-10), day(5))
        it_a = q("SELECT id FROM pr_items WHERE pr_id=? AND vendor='OTW Alpha'", s1)[0]["id"]
        assert svc.receive_items(s1, {it_a: 2}, store)[0]
        x("UPDATE pr_grn SET created_at=? WHERE pr_id=?", ago(12), s1)
        h1, l1 = hist(s1)
        assert not any(l1.values()), ("delivered order counted late", h1)
        b1 = otw.board(buyer)
        assert b1["trends"]["late"]["now"] == b1["counts"]["late"], (b1["trends"]["late"], b1["counts"])
        # Alpha (promised 6 ago) cancelled alone 2 days ago: late on -5..-3 only
        s2, po2 = split("Split cancel", day(-6), day(5))
        assert dlv.cancel_po(po2["OTW Alpha"], "supplier gone", buyer, email_vendor=False)[0]
        x("UPDATE pr_purchase_orders SET cancelled_at=? WHERE id=?", ago(2), po2["OTW Alpha"])
        want = {-6: 0, -5: 1, -3: 1, -2: 0, 0: 0}
        _, l2 = hist(s2)
        assert {n: l2[day(n)] for n in want} == want, l2
        # ... then the last order too: the request ends 'cancelled' by po_cancelled, still there
        assert dlv.cancel_po(po2["OTW Beta"], "all gone", buyer, email_vendor=False,
                             is_admin=True)[0]
        assert q("SELECT status FROM pr_requests WHERE id=?", s2)[0]["status"] == "cancelled"
        h2, l2 = hist(s2)
        assert h2["ended"] == today and {n: l2[day(n)] for n in want} == want, (h2, l2)
        # a whole request cancelled 3 days ago (cancel_pr stamps no order date)
        s3 = ordered("Cancelled whole", alice, day(-8))
        x("UPDATE pr_purchase_orders SET issued_at=? WHERE pr_id=?", ago(20), s3)
        assert svc.cancel_pr(s3, U["ow.sa"], is_admin=True)[0]
        x("UPDATE pr_events SET created_at=? WHERE pr_id=? AND action='cancelled'", ago(3), s3)
        h3, l3 = hist(s3)
        assert h3["ended"] == today - timedelta(days=3), h3
        assert [l3[day(n)] for n in (-8, -7, -4, -3, 0)] == [0, 1, 1, 0, 0], l3
        x("UPDATE pr_requests SET is_active=0 WHERE id IN (?,?,?)", s1, s2, s3)
        otw._history(refresh=True)
        otw._recent_received(refresh=True)

        # -- (2) who sees the dashboard, and money
        b_html = client("ow.buyer").get("/procurement/on-the-way").get_data(as_text=True)
        # PO documents still open once it is on the way (PR-69 answered 400, 2026-12-08)
        for ext in ("pdf", "xlsx"):
            r = client("ow.buyer").get("/procurement/pr/%d/po.%s" % (p_today, ext))
            assert r.status_code == 200, (ext, r.status_code)
        d_html = client("ow.buyer").get("/procurement/pr/%d" % p_today).get_data(as_text=True)
        assert "/procurement/pr/%d/po.pdf" % p_today in d_html
        for pid in (p_late, p_bob, p_part, p_today):
            assert pr_no[pid] in b_html, pid
        assert pr_no[p_wait] not in b_html
        assert 'data-i18n="otw.value"' in b_html, "purchasing sees the order value"
        assert 'data-i18n="otw.t.value"' in b_html and 'class="otw-flow"' in b_html
        assert 'data-otw-count="received"' in b_html and 'class="otw-run"' in b_html
        assert "otw-sup-r" in b_html and 'class="otw-wk-col is-late"' in b_html
        assert 'id="otwTrends"' in b_html and 'href="#otwTrends"' in b_html
        assert 'class="otw-lc-svg"' in b_html and "data-tip=" in b_html and 'class="sr-only"' in b_html
        assert 'data-otw-bars="value"' in b_html
        assert 'aria-expanded="true"' in b_html and " hidden>" in b_html   # rows open without JS
        assert "proc.mark_transit" in b_html and 'name="next"' in b_html
        s_cli = client("ow.store")
        s_html = s_cli.get("/procurement/on-the-way").get_data(as_text=True)
        for pid in (p_late, p_bob, p_part, p_today):
            assert pr_no[pid] in s_html, pid
        assert 'data-i18n="otw.value"' not in s_html, "receiver must not see amounts"
        # the warehouse (storekeeper, warehouse manager): every order, the nav link too
        w_html = client("ow.whm").get("/procurement/on-the-way").get_data(as_text=True)
        for pid in (p_late, p_bob, p_part, p_today, p_appr):
            assert pr_no[pid] in w_html and pr_no[pid] in s_html, pid
        assert 'href="/procurement/on-the-way"' in w_html and 'href="/procurement/on-the-way"' in s_html
        assert 'data-i18n="otw.t.value"' not in s_html, "receiver must not see the value on the way"
        assert "#prReceive" in s_html and "proc.mark_transit" not in s_html
        assert 'data-otw-bars="dept"' in s_html and "otw.tr.val_t" not in s_html, "money chart leaked"
        assert "otw.tr.dep_t" in s_html and 'id="otwTrends"' in s_html
        a_cli = client("ow.alice")
        a_html = a_cli.get("/procurement/on-the-way").get_data(as_text=True)
        assert pr_no[p_late] in a_html and pr_no[p_part] in a_html
        assert pr_no[p_bob] not in a_html and pr_no[p_today] not in a_html, "requester sees others"
        assert "proc.mark_transit" not in a_html and "#prReceive" not in a_html
        j = json.loads(a_cli.get("/procurement/on-the-way.json").get_data(as_text=True))
        assert j["counts"]["in_transit"] == 1 and j["counts"]["po_issued"] == 0, j
        assert client("ow.itsm").get("/procurement/on-the-way").status_code in (302, 403)
        assert client("ow.itsm").get("/procurement/on-the-way.json").status_code in (302, 403)

        # -- (3) mark on the way from the board: back to the board, local paths only
        b_cli = client("ow.buyer")
        r = b_cli.post("/procurement/pr/%d/in-transit" % p_bob,
                       data={"_csrf": "tok", "note": "Aramex 99",
                             "next": "/procurement/on-the-way?f=po_issued"})
        assert r.status_code == 302 and r.headers["Location"].endswith(
            "/procurement/on-the-way?f=po_issued"), r.headers.get("Location")
        assert q("SELECT status FROM pr_requests WHERE id=?", p_bob)[0]["status"] == "in_transit"
        told = {n["target_user"] for n in q("SELECT target_user FROM notifications "
                                            "WHERE title LIKE 'On the way:%'")}
        assert {"ow.bob", "ow.store"} <= told, told
        x("UPDATE pr_requests SET status='po_issued' WHERE id=?", p_bob)
        for bad in ("//evil.example/x", "https://evil.example/", "/procurement/..//evil", "/admin"):
            r = b_cli.post("/procurement/pr/%d/in-transit" % p_bob,
                           data={"_csrf": "tok", "next": bad})
            assert r.headers["Location"].endswith("/procurement/pr/%d" % p_bob), (bad, r.headers)
            x("UPDATE pr_requests SET status='po_issued' WHERE id=?", p_bob)
        # a requester cannot mark it
        assert a_cli.post("/procurement/pr/%d/in-transit" % p_late,
                          data={"_csrf": "tok"}).status_code in (302, 403)

        # -- (4) the tracker carries on past approval
        pr = svc.get_pr(p_late)["pr"]
        dv = otw.delivery_track(pr)
        ks = [s["key"] for s in dv["steps"]]
        assert ks == ["po_issued", "in_transit", "received", "closed"], ks
        assert dv["steps"][0]["state"] == "done" and dv["steps"][0]["day"] is not None
        assert dv["steps"][0]["took_h"] is not None                    # approval -> PO
        assert dv["steps"][1]["state"] == "done" and dv["note"] == "DHL 4471"
        assert dv["steps"][2]["state"] == "current" and dv["steps"][2]["waited_h"] is not None
        assert dv["late"] == 3 and dv["chip"] == "late" and dv["date"] == day(-3)
        dp = otw.delivery_track(svc.get_pr(p_part)["pr"])
        assert [s["key"] for s in dp["steps"]][2] == "partly" and dp["steps"][2]["state"] == "done"
        sa = client("ow.sa")
        html = sa.get("/procurement/pr/%d" % p_late).get_data(as_text=True)
        assert 'class="trk-dlv"' in html and "DHL 4471" in html and "otw.trk_title" in html
        assert "trk-step is-current is-crit" in html, "late current step not flagged"

        # -- (5) the audit trail table: super admin only, phases, since-previous, names
        assert "proc.atr.since" in html and 'class="tbl atr"' in html
        assert "Bilal Buyer" in html and "proc.atr.ph.delivery" in html and "proc.atr.ph.order" in html
        atr = otw.audit_view(q("SELECT * FROM pr_events WHERE pr_id=?", p_late), "en", "full")
        assert atr["rows"][0]["since_h"] is None and all(
            r["since_h"] is not None for r in atr["rows"][1:])
        assert [r["n"] for r in atr["rows"]] == list(range(1, len(atr["rows"]) + 1))
        ph = {r["action"]: r["phase"] for r in atr["rows"]}
        assert ph["created"] == "request" and ph["po_issued"] == "order"
        assert ph["marked_in_transit"] == "delivery"
        assert otw.phase("invoice_added") == "money" and otw.phase("mystery") == "other"
        assert otw.phase("approved") == "approvals"
        who = {r["action"]: r for r in atr["rows"]}["po_issued"]
        assert who["name"] == "Bilal Buyer" and who["role"], who
        hidden = otw.audit_view([{"id": 1, "action": "invoice_added", "detail": "INV 5,000",
                                  "actor": "ow.buyer", "created_at": ago(1)}], "en", "own")
        assert hidden["rows"][0]["detail"] == "", "invoice detail leaked without full money view"
        for un in ("ow.buyer", "ow.store", "ow.alice"):
            page = client(un).get("/procurement/pr/%d" % p_late).get_data(as_text=True)
            assert "proc.atr." not in page and "data-atr" not in page, un
            # the delivery half is for everyone who can open the request
            assert 'class="trk-dlv"' in page and "DHL 4471" in page, un
        assert '<time dir="ltr"' in html                          # dates read LTR in Arabic

        # -- (6) /my-work: receivers and purchasing get the On the way line
        x("UPDATE pr_purchase_orders SET promised_date=? WHERE pr_id=?", day(-1), p_bob)
        mw = s_cli.get("/my-work").get_data(as_text=True)
        assert "otw.mw_on_way" in mw and "/procurement/on-the-way" in mw
        # both numbers count shipped orders only: a late unshipped PO is not "late on the way"
        assert re.search(r"<b>2</b> <span data-i18n=\"otw.mw_on_way\">", mw), mw
        assert re.search(r"crit\)\">1</b> <span data-i18n=\"otw.mw_late\">", mw)
        assert "otw.mw_on_way" not in a_cli.get("/my-work").get_data(as_text=True)

        # -- (7) every new key, in all three languages
        root = Path(__file__).resolve().parents[1]
        used = set()
        for f in ("templates/approvals/on_the_way.html", "templates/approvals/_track.html",
                  "templates/approvals/_otw_chip.html", "templates/approvals/_otw_macros.html",
                  "templates/approvals/detail.html", "templates/my_work.html",
                  "templates/approvals/list.html", "navigation.py"):
            # keys sit in quotes: data-i18n="...", T(lang, '...'), the nav tuple
            used |= set(re.findall(r"[\"']((?:otw|proc\.atr)\.[a-z_.]*[a-z_])",
                                   (root / f).read_text(encoding="utf-8")))
        used -= {"otw.t", "otw.c", "otw.st", "otw.s", "otw.p", "otw.wd", "otw.mon",
                 "proc.atr.ph"}  # dynamic
        used |= {"otw.mon.%d" % i for i in range(1, 13)}
        used |= {"otw.t." + k for k in ("in_transit", "po_issued", "partially_received", "late",
                                       "today", "week")}
        used |= {"otw.c." + k for k in ("approve", "po", "ship", "arrive", "total", "n", "sum")}
        used |= {"otw.st." + k for k in ("opened", "approved", "po_issued", "in_transit", "received")}
        used |= {"otw.s." + k for k in otw.SECTIONS + ("late",)}
        used |= {"otw.p." + k for k in otw.SECTIONS + ("received",)}
        used |= {"otw.wd.%d" % i for i in range(7)}
        used |= {"proc.atr.ph." + k for k in otw.PHASES}
        for lang in ("en", "ar", "tr"):
            raw = (root / "static" / "i18n" / ("%s.json" % lang)).read_bytes()
            assert raw.count(b"\n") == raw.count(b"\r\n"), "%s.json lost its CRLF" % lang
            d = json.loads(raw.decode("utf-8"))
            missing = sorted(k for k in used | {"track.days_many", "proc.audit.po_overdue"}
                             if not d.get(k))
            assert not missing, (lang, missing)
            if lang == "ar":
                assert re.search("[؀-ۿ]", d["otw.title"])
    print("tests_on_the_way: all passed")


if __name__ == "__main__":
    run()

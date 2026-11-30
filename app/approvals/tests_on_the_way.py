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
        pr_no = {r["id"]: r["pr_no"] for r in q("SELECT id, pr_no FROM pr_requests")}

        # -- (1) grouping, late flag, sort, counts
        v = otw.board(buyer)
        sec = {s["key"]: [r["id"] for r in s["rows"]] for s in v["sections"]}
        assert [s["key"] for s in v["sections"]] == ["in_transit", "po_issued", "partially_received"]
        assert sec["in_transit"] == [p_late, p_today], sec        # late first, then soonest
        assert sec["po_issued"] == [p_bob] and sec["partially_received"] == [p_part], sec
        assert p_wait not in sum(sec.values(), [])
        rows = {r["id"]: r for s in v["sections"] for r in s["rows"]}
        assert rows[p_late]["chip"] == "late" and rows[p_late]["late"] == 3
        assert rows[p_late]["note"] == "DHL 4471", rows[p_late]["note"]
        assert rows[p_today]["chip"] == "today" and rows[p_bob]["chip"] == "week"
        assert rows[p_bob]["left"] == 2
        assert v["counts"] == {"in_transit": 2, "po_issued": 1, "partially_received": 1,
                               "late": 1, "today": 1, "week": 3}, v["counts"]
        st = {s["key"]: s for s in rows[p_late]["steps"]}
        assert [s["key"] for s in rows[p_late]["steps"]] == ["opened", "approved", "po_issued",
                                                             "in_transit", "received"]
        assert st["in_transit"]["state"] == "done" and st["received"]["state"] == "current"
        assert st["approved"]["took_h"] and 70 < st["approved"]["took_h"] < 74      # 3 days
        assert v["cycle"]["approve"]["days"] == 3.0 and v["cycle"]["approve"]["n"] == 4
        assert v["chart"]["arrivals"][0] == 1 and v["chart"]["stages"] == [2, 1, 1]
        assert [r["id"] for r in otw.board(buyer, f="late")["sections"][0]["rows"]] == [p_late]
        hits = otw.board(buyer, q="bob paper")
        assert [r["id"] for s in hits["sections"] for r in s["rows"]] == [p_bob]

        # -- (2) who sees the dashboard, and money
        b_html = client("ow.buyer").get("/procurement/on-the-way").get_data(as_text=True)
        for pid in (p_late, p_bob, p_part, p_today):
            assert pr_no[pid] in b_html, pid
        assert pr_no[p_wait] not in b_html
        assert 'data-i18n="otw.value"' in b_html, "purchasing sees the order value"
        assert "proc.mark_transit" in b_html and 'name="next"' in b_html
        s_cli = client("ow.store")
        s_html = s_cli.get("/procurement/on-the-way").get_data(as_text=True)
        for pid in (p_late, p_bob, p_part, p_today):
            assert pr_no[pid] in s_html, pid
        assert 'data-i18n="otw.value"' not in s_html, "receiver must not see amounts"
        assert "#prReceive" in s_html and "proc.mark_transit" not in s_html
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
        used -={"otw.t", "otw.c", "otw.st", "otw.s", "proc.atr.ph"}       # dynamic prefixes
        used |= {"otw.t." + k for k in ("in_transit", "po_issued", "partially_received", "late",
                                       "today", "week")}
        used |= {"otw.c." + k for k in ("approve", "po", "ship", "arrive", "total", "n")}
        used |= {"otw.st." + k for k in ("opened", "approved", "po_issued", "in_transit", "received")}
        used |= {"otw.s." + k for k in otw.SECTIONS}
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

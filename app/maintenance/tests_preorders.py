# -*- coding: utf-8 -*-
"""
Suggested pre-orders self-test — throwaway database.
    python -m app.maintenance.tests_preorders

Covered: machine / same-model / no-history bases, the "used in k of the last n"
share rule and rounded-up quantity, cover from available stock + open PR lines
(received netted, closed ignored, drafts counted), the risk-threshold setting,
snooze + dismiss (dismiss returns on a new failure), the draft PR (one draft,
never submitted, maintenance + preorder:<machine> source, spare-linked lines,
forged picks dropped, suggestion gone afterwards), a constant query count as the
fleet grows, the Postgres RETURNING-id trap, the page (EN + AR, permissions),
/my-work, global search, the sidebar, the PR's back-link and the weekly bell.
Review fixes: manager-only gate (maint_approve AND maint_manage) on page + act +
nav + search, audited hide, forged / malformed picks, restore, legacy header-ref
PRs and cancelled-PO lines in "on order", draft tickets, per-row allocation,
Table-only action bar, no pre-ticked rows, data-once.
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="preorders_"))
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


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(TS)


def main():
    with app.app_context():
        from app.db import get_db, _NO_ID_TABLES
        from app.maintenance import preorders as P
        from app.maintenance import workflow as wf
        from app.maintenance import ai
        conn = get_db()

        def x(sql, a=()):
            cur = conn.execute(sql, a)
            conn.commit()
            return cur.lastrowid

        def mkuser(username, role, lang="en"):
            from werkzeug.security import generate_password_hash
            x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, "
              "lang_pref, created_at) VALUES (?,?,?,?,1,?,'2026-01-01')",
              (username, generate_password_hash("x"), username.title(), role, lang))
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        def machine(code, model="PX-1", mtype="Lockstitch", brand="Acme"):
            return x("INSERT INTO mnt_machines (code,name,type,brand,model,criticality,status,is_active,"
                     "created_at) VALUES (?,?,?,?,?,'critical','stopped',1,?)",
                     (code, "Test " + code, mtype, brand, model, ago(400)))

        def failures(mid, code, days=(50, 40, 30, 20)):
            """Four failures, 10 days apart, last one 20 days ago -> MTBF overdue; the
            newest is still open and critical -> risk clamps to 100."""
            ids = []
            for i, d in enumerate(days):
                last = i == len(days) - 1
                ids.append(x("INSERT INTO mnt_tickets (ticket_no,machine_id,machine_code,priority,status,"
                             "is_active,created_at) VALUES (?,?,?,?,?,1,?)",
                             ("T-%s-%d" % (code, i), mid, code, "critical" if last else "medium",
                              "diagnosis" if last else "closed", ago(d))))
            return ids

        def spare(code, stock=0.0, lead=14):
            return x("INSERT INTO mnt_spare_parts (code,name,uom,stock_qty,reserved_qty,lead_time_days,"
                     "is_active,created_at) VALUES (?,?,?,?,0,?,1,?)",
                     (code, "Part " + code, "pcs", stock, lead, ago(400)))

        def issue(tid, mid, sid, qty):
            x("INSERT INTO mnt_stock_movements (type,spare_id,qty,ticket_id,machine_id,created_at) "
              "VALUES ('issue',?,?,?,?,?)", (sid, -qty, tid, mid, ago(1)))

        print("\n--- 1. fixtures --------------------------------------------------")
        m1 = machine("PO-1")
        m2 = machine("PO-2")                       # same brand+model, no own parts history
        m3 = machine("PO-3", model="", mtype="Unique-press")   # nothing to learn from
        t1 = failures(m1, "PO-1")
        failures(m2, "PO-2")
        failures(m3, "PO-3")
        sa = spare("SA-HOOK", stock=1, lead=30)
        sb = spare("SB-BELT", stock=0)
        sc = spare("SC-NEEDLE", stock=0)
        issue(t1[0], m1, sa, 2)
        issue(t1[1], m1, sa, 2)
        issue(t1[3], m1, sa, 3)                    # SA: 3 of the last 4 failures, avg 7/3 -> 3
        issue(t1[2], m1, sb, 1)                    # SB: 1 of 4 -> below the 50% share
        issue(t1[0], m1, sc, 5)
        issue(t1[1], m1, sc, 5)
        x("INSERT INTO mnt_stock_movements (type,spare_id,qty,ticket_id,machine_id,created_at) "
          "VALUES ('return',?,?,?,?,?)", (sc, 5, t1[1], m1, ago(1)))   # SC net: 1 of 4 -> out
        risks = {r["machine_id"]: r for r in ai.risk_ranking(conn, candidates_only=True)}
        ok("fixture machines are high risk", all(risks.get(m, {}).get("risk", 0) >= 66 for m in (m1, m2, m3)),
           [risks.get(m, {}).get("risk") for m in (m1, m2, m3)])

        # Cover: one open PR line for SA (qty 3, 2 already received -> 1 open) and a
        # closed PR line for SA (ignored).
        p_open = x("INSERT INTO pr_requests (pr_no,title,status,is_active,current_seq,created_at) "
                   "VALUES ('PR-T1','open','pending',1,1,?)", (ago(2),))
        x("INSERT INTO pr_items (pr_id,seq,item,qty,received_qty,spare_id) VALUES (?,1,'SA',3,2,?)", (p_open, sa))
        p_closed = x("INSERT INTO pr_requests (pr_no,title,status,is_active,current_seq,created_at) "
                     "VALUES ('PR-T2','closed','closed',1,1,?)", (ago(9),))
        x("INSERT INTO pr_items (pr_id,seq,item,qty,spare_id) VALUES (?,1,'SA',50,?)", (p_closed, sa))

        def rows_for(data, mid):
            return {r["spare_id"]: r for r in data["rows"] if r["machine_id"] == mid}

        print("\n--- 2. suggestions -----------------------------------------------")
        d = P.suggestions(conn)
        r1 = rows_for(d, m1)
        ok("PO-1 gets SA only (SB 1/4 and SC net 1/4 are below the share)", set(r1) == {sa}, set(r1))
        a = r1.get(sa, {})
        ok("reason: used in 3 of the last 4 failures, own machine",
           (a.get("k"), a.get("n"), a.get("basis")) == (3, 4, "machine"), (a.get("k"), a.get("n"), a.get("basis")))
        ok("need = ceil(avg 7/3) = 3; on hand 1, on order 1 (received netted, closed ignored)",
           (a.get("need"), a.get("on_hand"), a.get("on_order")) == (3, 1, 1),
           (a.get("need"), a.get("on_hand"), a.get("on_order")))
        r2 = rows_for(d, m2)
        ok("PO-2 learns from the same model (PO-1's failures)", r2.get(sa, {}).get("basis") == "model", r2)
        # PO-1 and PO-2 both need 3 SA; cover 2 is used once, highest risk first.
        ok("cover is shared, not double-counted: 3+3 needed - 2 cover = 4 suggested",
           a.get("suggested", 0) + r2.get(sa, {}).get("suggested", 0) == 4,
           (a.get("suggested"), r2.get(sa, {}).get("suggested")))
        ok("lead 30 d >= predicted failure -> flagged late", a.get("lead_late") is True)
        ok("PO-3 has no parts history -> counted, no row", not rows_for(d, m3) and d["no_history"] >= 1)

        print("\n--- 3. threshold setting -----------------------------------------")
        ok("default threshold 66 (the 'high' band)", d["threshold"] == 66.0, d["threshold"])
        admin = mkuser("po_admin", "super_admin")
        okset, _m = wf.set_setting(conn, "preorder_risk_threshold", "99", admin)
        ok("threshold is an admin setting (stored, bounded)", okset and P.suggestions(conn)["threshold"] == 99.0)
        bad, _m = wf.set_setting(conn, "preorder_risk_threshold", "150", admin)
        ok("out-of-range threshold refused", not bad)
        wf.reset_setting(conn, "preorder_risk_threshold", admin)

        print("\n--- 4. snooze / dismiss ------------------------------------------")
        mgr = mkuser("po_mgr", "maintenance_manager")
        P.hide(conn, [(m2, sa)], "snooze", mgr)
        d = P.suggestions(conn)
        ok("snoozed pair is hidden and counted", sa not in rows_for(d, m2) and d["hidden"] == 1)
        ok("hidden need consumes no cover: PO-1 now gets 3-2 = 1", rows_for(d, m1)[sa]["suggested"] == 1,
           rows_for(d, m1)[sa]["suggested"])
        x("UPDATE mnt_preorder_dismissals SET until=? WHERE machine_id=?", (ago(1), m2))
        ok("snooze expires", sa in rows_for(P.suggestions(conn), m2))
        P.hide(conn, [(m2, sa)], "dismiss", mgr)
        ok("dismissed pair is hidden", sa not in rows_for(P.suggestions(conn), m2))
        x("UPDATE mnt_preorder_dismissals SET created_at=? WHERE machine_id=? AND action='dismiss'", (ago(5), m2))
        x("INSERT INTO mnt_tickets (ticket_no,machine_id,machine_code,priority,status,is_active,created_at) "
          "VALUES ('T-PO-2-new',?,'PO-2','medium','closed',1,?)", (m2, ago(1)))
        ok("dismissal ends when the machine fails again", sa in rows_for(P.suggestions(conn), m2))
        ok("bad action rejected", P.hide(conn, [(m1, sa)], "delete", mgr) == 0)

        print("\n--- 5. query budget (constant as the fleet grows) ----------------")
        calls = []

        class Counting:
            def __init__(self, c):
                self.c = c

            def execute(self, *a, **k):
                calls.append(a[0])
                return self.c.execute(*a, **k)

            def __getattr__(self, n):
                return getattr(self.c, n)

        orig_rank = ai.risk_ranking
        try:
            fixed = orig_rank(conn, candidates_only=True)
            ai.risk_ranking = lambda c, **k: fixed
            P.suggestions(Counting(conn))
            small = len(calls)
            for i in range(40):
                mid = machine("PO-X%d" % i)
                ts = failures(mid, "PO-X%d" % i)
                issue(ts[0], mid, sb, 1)
                issue(ts[1], mid, sb, 1)
            fixed = orig_rank(conn, candidates_only=True)
            ai.risk_ranking = lambda c, **k: fixed
            del calls[:]
            d = P.suggestions(Counting(conn))
            ok("queries do not grow with machines (%d -> %d) for %d at-risk"
               % (small, len(calls), d["at_risk"]), len(calls) == small and d["at_risk"] > 40)
        finally:
            ai.risk_ranking = orig_rank

        print("\n--- 6. draft request ---------------------------------------------")
        before = conn.execute("SELECT COUNT(*) c FROM pr_requests").fetchone()["c"]
        none_id, code = P.create_draft(conn, [(m1, 999999, 5), (m3, sa, 2)], mgr)
        ok("forged / stale picks create nothing", none_id is None and code == "pp_nothing_picked"
           and conn.execute("SELECT COUNT(*) c FROM pr_requests").fetchone()["c"] == before)
        d = P.suggestions(conn)
        want = [(r["machine_id"], r["spare_id"], r["suggested"]) for r in d["rows"]
                if r["machine_id"] in (m1, m2) and r["spare_id"] == sa]
        x_mid = [r for r in d["rows"] if r["spare_id"] == sb][0]
        want.append((x_mid["machine_id"], sb, x_mid["suggested"]))
        pr_id, pr_no = P.create_draft(conn, want, mgr)
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        items = conn.execute("SELECT * FROM pr_items WHERE pr_id=? ORDER BY seq", (pr_id,)).fetchall()
        ok("ONE draft PR, never submitted, owned by the manager",
           pr and pr["status"] == "draft" and pr["requester"] == "po_mgr"
           and conn.execute("SELECT COUNT(*) c FROM pr_requests").fetchone()["c"] == before + 1, pr and pr["status"])
        ok("source: maintenance + preorder:<machine>", (pr["source_module"], pr["source_ref"][:9])
           == ("maintenance", "preorder:"), (pr["source_module"], pr["source_ref"]))
        ok("lines merge per spare and stay spare-linked (2 parts, SA qty summed)",
           sorted(i["spare_id"] for i in items) == sorted([sa, sb])
           and [i["qty"] for i in items if i["spare_id"] == sa][0] == sum(w[2] for w in want if w[1] == sa))
        ok("no price on the draft (Purchasing prices it)", pr["pricing_status"] == "unpriced"
           and all((i["unit_price"] or 0) == 0 for i in items))
        d = P.suggestions(conn)
        ok("the draft now counts as on order -> those suggestions are gone",
           not any(r["spare_id"] == sa and r["machine_id"] in (m1, m2) for r in d["rows"]))

        print("\n--- 7. Postgres RETURNING-id trap --------------------------------")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(mnt_preorder_dismissals)").fetchall()]
        ok("mnt_preorder_dismissals has an id column and is not a no-id table",
           "id" in cols and "mnt_preorder_dismissals" not in _NO_ID_TABLES, cols)

        print("\n--- 8. page, permissions, cross-surface --------------------------")
        tech = mkuser("po_tech", "maintenance_technician")
        store = mkuser("po_store", "storekeeper")
        ar = mkuser("po_ar", "maintenance_manager", "ar")
        # a fresh suggestion for the page: new spare used on PO-3's failures
        sd = spare("SD-SENSOR", stock=0)
        for t in conn.execute("SELECT id FROM mnt_tickets WHERE machine_id=? ORDER BY id", (m3,)).fetchall()[:3]:
            issue(t["id"], m3, sd, 1)
        P._CACHE.clear()

        def client(user):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            g.pop("user", None)
            return c

        r = client(mgr).get("/maintenance/pre-orders")
        html = r.get_data(as_text=True)
        ok("manager: page 200 with the suggestion and the draft button",
           r.status_code == 200 and "SD-SENSOR" in html and 'value="draft"' in html, r.status_code)
        ok("page uses the shared table views", 'data-lv-key="mnt-preorders"' in html)
        ok("no money on the page", "avg_cost" not in html and "unit_price" not in html)
        ok("technician (no maint_approve): 403", client(tech).get("/maintenance/pre-orders").status_code == 403)
        rar = client(ar).get("/maintenance/pre-orders").get_data(as_text=True)
        ok("Arabic: RTL and the reason in Arabic", 'dir="rtl"' in rar and "استُخدمت في" in rar)

        c = client(mgr)
        with c.session_transaction() as s:
            s.setdefault("_csrf_token", "tok")
            tok = s["_csrf_token"]
        r = c.post("/maintenance/pre-orders/act", data={"_csrf": tok, "do": "snooze",
                                                         "pick": f"{m3}:{sd}", f"qty_{m3}_{sd}": "1"})
        ok("snooze via the form", r.status_code == 302
           and conn.execute("SELECT COUNT(*) c FROM mnt_preorder_dismissals WHERE spare_id=?", (sd,)).fetchone()["c"] == 1)
        x("DELETE FROM mnt_preorder_dismissals WHERE spare_id=?", (sd,))
        r = c.post("/maintenance/pre-orders/act", data={"_csrf": tok, "do": "draft",
                                                         "pick": f"{m3}:{sd}", f"qty_{m3}_{sd}": "2"})
        newest = conn.execute("SELECT id, status, source_ref FROM pr_requests ORDER BY id DESC LIMIT 1").fetchone()
        ok("draft via the form -> redirect to the draft PR", r.status_code == 302
           and ("/procurement/pr/%d" % newest["id"]) in r.headers.get("Location", "")
           and newest["status"] == "draft" and newest["source_ref"] == "preorder:%d" % m3,
           (r.status_code, r.headers.get("Location"), dict(newest)))
        detail = client(mgr).get("/procurement/pr/%d" % newest["id"]).get_data(as_text=True)
        ok("the PR links back to the machine", "/maintenance/machines/%d" % m3 in detail)
        r = c.post("/maintenance/pre-orders/act", data={"_csrf": tok, "do": "draft"})
        ok("nothing ticked -> back to the page, nothing created", r.status_code == 302
           and conn.execute("SELECT MAX(id) m FROM pr_requests").fetchone()["m"] == newest["id"])

        # /my-work: one line for managers (maint_approve + maint_manage), not the store
        x("UPDATE mnt_stock_movements SET ticket_id=ticket_id")   # no-op; keeps a fresh suggestion
        sd2 = spare("SE-MOTOR", stock=0)
        for t in conn.execute("SELECT id FROM mnt_tickets WHERE machine_id=? ORDER BY id", (m3,)).fetchall()[:3]:
            issue(t["id"], m3, sd2, 1)
        P._CACHE.clear()
        mw = client(mgr).get("/my-work").get_data(as_text=True)
        ok("/my-work shows the pre-order line to the manager", "pp.mywork_line" in mw)
        ok("sidebar links the page for the manager", 'href="/maintenance/pre-orders"' in mw)
        ok("sidebar has no link for the technician", 'href="/maintenance/pre-orders"'
           not in client(tech).get("/my-work").get_data(as_text=True))
        ok("/my-work hides it from the storekeeper",
           "pp.mywork_line" not in client(store).get("/my-work").get_data(as_text=True))
        sj = client(mgr).get("/search?q=pre-order").get_json() or {}
        ok("global search finds the page", any("/maintenance/pre-orders" in (h.get("url") or "")
                                               for h in sj.get("results", [])), sj)
        sj = client(tech).get("/search?q=pre-order").get_json() or {}
        ok("global search hides it without maint_approve",
           not any("/maintenance/pre-orders" in (h.get("url") or "") for h in sj.get("results", [])))

        print("\n--- 9. weekly bell -----------------------------------------------")
        P._CACHE.clear()
        x("DELETE FROM notifications WHERE link='/maintenance/pre-orders'")
        sent = P.weekly_bell(conn)
        n1 = conn.execute("SELECT COUNT(*) c FROM notifications WHERE link='/maintenance/pre-orders'").fetchone()["c"]
        mgrs = sum(1 for u in conn.execute("SELECT * FROM users WHERE is_active=1").fetchall()
                   if P.can_review(dict(u)))
        ok("bell sent once to each reviewer (/my-work audience)", sent and n1 == mgrs, (n1, mgrs))
        ok("bell does not reach the storekeeper", not conn.execute(
            "SELECT 1 FROM notifications WHERE link='/maintenance/pre-orders' AND target_user='po_store'").fetchone())
        ar_note = conn.execute("SELECT title FROM notifications WHERE link='/maintenance/pre-orders' "
                               "AND target_user='po_ar'").fetchone()
        ok("bell in the reader's language", ar_note and "طلبات" in ar_note["title"], ar_note and ar_note["title"])
        P._CACHE.clear()
        ok("second call in the same week sends nothing", P.weekly_bell(conn) is False
           and conn.execute("SELECT COUNT(*) c FROM notifications WHERE link='/maintenance/pre-orders'")
           .fetchone()["c"] == n1)

        print("\n--- 10. review fixes ---------------------------------------------")
        prod = mkuser("po_prod", "production_manager")
        ok("production manager (maint_approve only): page 403",
           client(prod).get("/maintenance/pre-orders").status_code == 403)
        ok("storekeeper: page 403", client(store).get("/maintenance/pre-orders").status_code == 403)
        cp = client(prod)
        with cp.session_transaction() as s_:
            s_.setdefault("_csrf_token", "tok")
            ptok = s_["_csrf_token"]
        P._CACHE.clear()
        before_n = len(P.suggestions(conn)["rows"])
        one = P.suggestions(conn)["rows"][0]
        r = cp.post("/maintenance/pre-orders/act", data={"_csrf": ptok, "do": "dismiss",
                                                          "pick": f"{one['machine_id']}:{one['spare_id']}"})
        ok("production manager: dismiss 403, nothing hidden", r.status_code == 403
           and len(P.suggestions(conn)["rows"]) == before_n, r.status_code)
        ok("sidebar hides the page from the production manager", 'href="/maintenance/pre-orders"'
           not in client(prod).get("/my-work").get_data(as_text=True))
        sj = client(prod).get("/search?q=pre-order").get_json() or {}
        ok("search hides it from the production manager",
           not any("/maintenance/pre-orders" in (h.get("url") or "") for h in sj.get("results", [])))
        sj = client(ar).get("/search?q=" + "طلبات مسبقة").get_json() or {}
        hit = [h for h in sj.get("results", []) if "/maintenance/pre-orders" in (h.get("url") or "")]
        ok("search result is in the reader's language", hit and hit[0]["name"] != "Suggested pre-orders", hit)

        # audit + forged pairs
        n_dis = conn.execute("SELECT COUNT(*) c FROM mnt_preorder_dismissals").fetchone()["c"]
        n_aud = conn.execute("SELECT COUNT(*) c FROM mnt_audit WHERE action LIKE 'preorder_%'").fetchone()["c"]
        forged = [(900000 + i, 900000 + i) for i in range(50)]
        ok("forged pairs are dropped by hide()", P.hide(conn, forged, "dismiss", mgr) == 0
           and conn.execute("SELECT COUNT(*) c FROM mnt_preorder_dismissals").fetchone()["c"] == n_dis)
        ok("hide() writes one audit row per pair", P.hide(conn, [(one["machine_id"], one["spare_id"])], "snooze", mgr) == 1
           and conn.execute("SELECT COUNT(*) c FROM mnt_audit WHERE action='preorder_snooze' AND username='po_mgr'")
           .fetchone()["c"] >= 1
           and conn.execute("SELECT COUNT(*) c FROM mnt_audit WHERE action LIKE 'preorder_%'").fetchone()["c"] == n_aud + 1)
        d = P.suggestions(conn)
        hr = [h for h in d["hidden_rows"] if (h["machine_id"], h["spare_id"]) == (one["machine_id"], one["spare_id"])]
        ok("hidden list shows who and when", hr and hr[0]["by_user"] == "po_mgr" and hr[0]["action"] == "snooze", hr)
        page = client(mgr).get("/maintenance/pre-orders").get_data(as_text=True)
        ok("page lists the hidden row with Restore", 'value="restore"' in page and "po_mgr" in page)
        r = c.post("/maintenance/pre-orders/act", data={"_csrf": tok, "do": "restore",
                                                         "pick": f"{one['machine_id']}:{one['spare_id']}"})
        ok("restore shows it again (audited)", r.status_code == 302
           and any((x_["machine_id"], x_["spare_id"]) == (one["machine_id"], one["spare_id"])
                   for x_ in P.suggestions(conn)["rows"])
           and conn.execute("SELECT COUNT(*) c FROM mnt_audit WHERE action='preorder_restore'").fetchone()["c"] == 1)

        # malformed picks: dropped, never a 500
        for bad in ("1:\u00b2", "9999999999999999999999999:1", "x:1", ":", "1:-2"):
            r = c.post("/maintenance/pre-orders/act", data={"_csrf": tok, "do": "dismiss", "pick": bad})
            ok("malformed pick %r -> 302, no 500" % bad, r.status_code == 302, r.status_code)

        # page contract: Table-only bar, nothing pre-ticked, one submit, qty max = cap
        page = client(mgr).get("/maintenance/pre-orders").get_data(as_text=True)
        ok("action bar is Table-only", 'class="pp-bar" data-lv-tableonly="mnt-preorders"' in page)
        ok("order cell (tick + qty) is Table-only, nothing pre-ticked",
           page.count('<td data-lv-tableonly="mnt-preorders"><div class="pp-ord">') == len(P.suggestions(conn)["rows"])
           and 'name="pick" value' in page and " checked>" not in page)
        ok("draft form has data-once", "data-once data-pp-form" in page)
        ok("qty input carries the 10x cap as max", 'max="' in page)

        # a fresh, isolated machine for the cover rules
        def lone(code):
            mid = machine(code, model="M-" + code, mtype="T-" + code)
            ts = failures(mid, code)
            return mid, ts
        ma, ta = lone("PL-A")
        sx = spare("SX-LEGACY", stock=0)
        for t in ta[:3]:
            issue(t, ma, sx, 2)
        P._CACHE.clear()
        ok("PL-A: SX suggested before any PR", sx in rows_for(P.suggestions(conn), ma))
        pl = x("INSERT INTO pr_requests (pr_no,title,status,is_active,current_seq,source_module,source_ref,created_at) "
               "VALUES ('PR-LEG','legacy','pending',1,1,'maintenance',?,?)", ("spare:%d" % sx, ago(1)))
        x("INSERT INTO pr_items (pr_id,seq,item,qty) VALUES (?,1,'SX',10)", (pl,))
        ok("legacy bridge PR (header spare:<id>, no line link) counts as on order",
           sx not in rows_for(P.suggestions(conn), ma))

        mb, tb = lone("PL-B")
        sy = spare("SY-DEADPO", stock=0)
        for t in tb[:3]:
            issue(t, mb, sy, 1)
        pd = x("INSERT INTO pr_requests (pr_no,title,status,is_active,current_seq,created_at) "
               "VALUES ('PR-DEAD','dead po','po_issued',1,1,?)", (ago(1),))
        x("INSERT INTO pr_items (pr_id,seq,item,qty,vendor,spare_id) VALUES (?,1,'SY',5,'VendDead',?)", (pd, sy))
        x("INSERT INTO pr_items (pr_id,seq,item,qty,vendor) VALUES (?,2,'other',1,'VendLive')", (pd,))
        x("INSERT INTO pr_purchase_orders (pr_id,po_no,vendor,status) VALUES (?,'PO-D1','VendDead','cancelled')", (pd,))
        x("INSERT INTO pr_purchase_orders (pr_id,po_no,vendor,status) VALUES (?,'PO-D2','VendLive','issued')", (pd,))
        ry = rows_for(P.suggestions(conn), mb).get(sy)
        ok("a line left only on a cancelled PO is not 'on order'", ry and ry["on_order"] == 0, ry)

        # draft tickets are not failures
        P.hide(conn, [(mb, sy)], "dismiss", mgr)
        x("UPDATE mnt_preorder_dismissals SET created_at=? WHERE machine_id=?", (ago(2), mb))
        x("INSERT INTO mnt_tickets (ticket_no,machine_id,machine_code,priority,status,is_active,created_at) "
          "VALUES ('T-PL-B-draft',?,'PL-B','medium','draft',1,?)", (mb, ago(0)))
        ok("a draft ticket does not lift a dismissal", sy not in rows_for(P.suggestions(conn), mb))

        # per-row allocation: on hand / on order are what is left for THIS row
        mc, tc = lone("PL-C")
        md, td = lone("PL-D")
        sz = spare("SZ-SHARED", stock=2)
        for t in tc[:3]:
            issue(t, mc, sz, 2)
        for t in td[:3]:
            issue(t, md, sz, 2)
        d = P.suggestions(conn)
        both = [r_ for r_ in d["rows"] if r_["spare_id"] == sz]
        ok("shared stock: one row, and need - on_hand - on_order = suggested on it",
           len(both) == 1 and both[0]["need"] - both[0]["on_hand"] - both[0]["on_order"] == both[0]["suggested"]
           and both[0]["on_hand"] == 0 and both[0]["on_hand_total"] == 2, both)
        page = client(mgr).get("/maintenance/pre-orders").get_data(as_text=True)
        ok("row explains stock held for higher-risk machines", "2 in total; the rest covers higher-risk machines" in page)
        conn.close()

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    for f in FAIL:
        print("  FAILED: " + f)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

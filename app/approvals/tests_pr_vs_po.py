# -*- coding: utf-8 -*-
"""PR vs PO: the list, the per-request life cycle and the Excel.

    python -m app.approvals.tests_pr_vs_po

Covered: a buyer sees money (page, detail, Excel); a storekeeper sees none
(page, detail, Excel has no money column at all); a plain requester sees only
their own requests (list, Excel, 404 on someone else's detail) and no invoice /
payment figures; filters; the SQL runs; the Arabic page renders RTL; sidebar,
global search and the request page's link; i18n CRLF and line-aligned.
"""
import io
import json
import re
import sys
from pathlib import Path

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

REPO = Path(__file__).resolve().parents[2]
PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        conn = get_db()
        ids = {}
        for u, role, lang in (("pp_buyer", "purchasing_manager", "en"), ("pp_keeper", "storekeeper", "en"),
                              ("pp_alice", "normal_user", "en"), ("pp_bob", "normal_user", "en"),
                              ("pp_sa", "super_admin", "ar")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?, 'x', ?, ?, 1, ?, ?, '2026-01-01')",
                         (u, u.title(), role, u + "@example.test", lang))
            ids[u] = conn.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        conn.commit()
        conn.close()

        def mk(who, title):
            user = {"username": who, "id": ids[who], "role": "normal_user"}
            pid, no = svc.create_pr({"title": title, "department": "IT", "currency": "EGP"},
                                    [{"item": "Thread", "qty": 5, "unit_price": 98765}], user,
                                    submit=True, priced=True)
            return pid, no
        a, a_no = mk("pp_alice", "PRPO alice received")
        b, b_no = mk("pp_bob", "PRPO bob late")
        c, c_no = mk("pp_alice", "PRPO alice pending")
        s_id, _ = svc.create_pr({"title": "PRPO split", "department": "IT", "currency": "EGP"},
                                [{"item": "Split one", "qty": 5, "unit_price": 10},
                                 {"item": "Split two", "qty": 3, "unit_price": 10}],
                                {"username": "pp_bob", "id": ids["pp_bob"], "role": "normal_user"},
                                submit=True, priced=True)
        conn = get_db()
        conn.execute("UPDATE pr_requests SET status='received', vendor='PP Supplier', po_no=?, "
                     "created_at='2026-10-01 08:00:00', approved_at='2026-10-03 08:00:00', "
                     "received_at='2026-10-20 08:00:00', paid_amount=111 WHERE id=?", ("PO-PP-%d" % a, a))
        conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, currency, grand, status, issued_at, "
                     "issued_by, promised_date) VALUES (?, ?, 'PP Supplier', 'EGP', 493825, 'issued', "
                     "'2026-10-05 08:00:00', 'pp_buyer', '2026-10-25')", (a, "PO-PP-%d" % a))
        conn.execute("UPDATE pr_items SET received_qty=4 WHERE pr_id=?", (a,))
        item_a = conn.execute("SELECT id FROM pr_items WHERE pr_id=?", (a,)).fetchone()["id"]
        conn.execute("INSERT INTO pr_grn (grn_no, pr_id, seq, lines_json, accepted_qty, quarantined_qty, "
                     "received_by, created_at) VALUES ('GRN-PP-1', ?, 1, ?, 4, 0, 'pp_keeper', "
                     "'2026-10-20 08:00:00')",
                     (a, json.dumps([{"item_id": item_a, "item": "Thread", "ordered": 5, "accepted": 4,
                                      "quarantined": 0, "rejected": 1, "rejected_surplus": 0}])))
        conn.execute("INSERT INTO pr_invoices (pr_id, invoice_no, amount, tax, currency, status, created_by, "
                     "created_at) VALUES (?, 'INV-PP-1', 222, 0, 'EGP', 'received', 'pp_buyer', "
                     "'2026-10-21 08:00:00')", (a,))
        conn.execute("INSERT INTO pr_sign_events (code, pr_id, seq, stage, action, signer, signer_name, created_at) "
                     "VALUES ('pp1', ?, 1, 'warehouse', 'approve', 'pp_keeper', 'Pp_Keeper', "
                     "'2026-10-02 08:00:00')", (a,))
        conn.execute("UPDATE pr_requests SET status='po_issued', vendor='PP Other', po_no=?, "
                     "approved_at='2026-11-01 08:00:00' WHERE id=?", ("PO-PP-%d" % b, b))
        conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, currency, grand, status, issued_at, "
                     "promised_date) VALUES (?, ?, 'PP Other', 'EGP', 493825, 'issued', "
                     "'2026-11-02 08:00:00', '2026-11-10')", (b, "PO-PP-%d" % b))
        # One request, two suppliers' orders: the header vendor covers the line that names
        # none, and only that first order is fully received.
        conn.execute("UPDATE pr_requests SET status='partially_received', vendor='PP Split A', po_no=? "
                     "WHERE id=?", ("PO-PP-SA", s_id))
        for no, v, g in (("PO-PP-SA", "PP Split A", 50), ("PO-PP-SB", "PP Split B", 30)):
            conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, currency, grand, status, "
                         "issued_at, promised_date) VALUES (?, ?, ?, 'EGP', ?, 'issued', '2026-11-02 08:00:00', "
                         "'2026-11-10')", (s_id, no, v, g))
        conn.execute("UPDATE pr_items SET vendor=NULL, received_qty=5 WHERE pr_id=? AND item='Split one'", (s_id,))
        conn.execute("UPDATE pr_items SET vendor='PP Split B', received_qty=0 WHERE pr_id=? AND item='Split two'",
                     (s_id,))
        s_one = conn.execute("SELECT id FROM pr_items WHERE pr_id=? AND item='Split one'", (s_id,)).fetchone()["id"]
        conn.execute("INSERT INTO pr_grn (grn_no, pr_id, seq, lines_json, accepted_qty, quarantined_qty, "
                     "received_by, created_at) VALUES ('GRN-PP-S', ?, 1, ?, 5, 0, 'pp_keeper', "
                     "'2026-11-12 08:00:00')", (s_id, json.dumps([{"item_id": s_one, "accepted": 5}])))
        conn.commit()
        conn.close()

    def GET(who, url):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
        return cl.get(url)

    money = ("98765", "98,765", "493825", "493,825")

    # --- the SQL itself, every status set -----------------------------------
    with app.app_context():
        from app.approvals import lifecycle as LC
        sa = {"username": "pp_sa", "id": ids["pp_sa"], "role": "super_admin", "account_status": "active"}
        for st in LC.STATUS_SETS:
            v = LC.report(sa, {"st": st})
            ok("report runs for status set %r" % st, isinstance(v["rows"], list))
        rows = {r["id"]: r for r in LC.report(sa, {"st": "all"})["rows"]}
        ra, rb = rows.get(a), rows.get(b)
        ok("received order: requested/ordered/received/rejected 5/5/4/1",
           ra and (ra["qty_req"], ra["qty_ord"], ra["qty_rcv"], ra["qty_rej"]) == (5, 5, 4, 1), ra and ra["qty_rej"])
        ok("received order: days approve 2, PO 2, PO->received 15, total 19",
           ra and [round(ra[k]) for k in ("d_approve", "d_po", "d_recv", "d_total")] == [2, 2, 15, 19])
        ok("received order: on time (received before the promise)", ra and ra["on_time"] is True and ra["late"] == 0)
        ok("open order past its promise is late", rb and rb["late"] > 0 and rb["on_time"] is False)
        ok("money figures: PO value, invoiced 222, paid 111",
           ra and ra["po_value"] == 493825 and ra["invoiced"] == 222 and ra["paid"] == 111, ra and ra["po_value"])
        ok("pending request appears only with st=pending/all",
           c in rows and c not in {r["id"] for r in LC.report(sa, {})["rows"]})
        ok("filters: q by PO number", [r["id"] for r in LC.report(sa, {"q": "PO-PP-%d" % b})["rows"]] == [b])
        ok("filters: supplier", [r["id"] for r in LC.report(sa, {"sup": "pp supplier"})["rows"]] == [a])
        ok("filters: date range excludes", not LC.report(sa, {"from": "2099-01-01"})["rows"])

    # --- buyer: money ---------------------------------------------------------
    r = GET("pp_buyer", "/procurement/pr-vs-po")
    h = r.get_data(as_text=True)
    ok("buyer: list opens", r.status_code == 200, r.status_code)
    ok("buyer: sees both orders", a_no in h and b_no in h)
    ok("buyer: sees money", any(m in h for m in money))
    ok("buyer: table-views contract", 'data-lv-key="proc-prpo"' in h and "data-lv-bar=" in h)
    ok("buyer: sidebar entry lit", re.search(r'class="nav-item[^"]*active[^"]*" href="/procurement/pr-vs-po"', h))
    d = GET("pp_buyer", "/procurement/pr-vs-po/%d" % a).get_data(as_text=True)
    ok("buyer: detail shows the GRN, signer and invoice", "GRN-PP-1" in d and "Pp_Keeper" in d and "INV-PP-1" in d)
    ok("buyer: detail shows money", any(m in d for m in money))
    x = GET("pp_buyer", "/procurement/pr-vs-po.xlsx")
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(x.data))
    heads = [c.value for c in wb["Orders"][1]]
    ok("buyer: Excel has Orders/Lines/Timeline", wb.sheetnames == ["Orders", "Lines", "Timeline"], wb.sheetnames)
    ok("buyer: Excel has money columns", "PO value" in heads and "Invoiced" in heads, heads)
    tl = [[c.value for c in row] for row in wb["Timeline"].iter_rows(min_row=2)]
    ok("buyer: Timeline sheet times in CLT", tl and all(str(t[5]).endswith(" CLT") for t in tl), tl[:1])

    # --- a request split over two suppliers (PAP-03) ------------------------------
    try:
        r = GET("pp_buyer", "/procurement/pr-vs-po/%d" % s_id)
        ok("split request: detail opens", r.status_code == 200 and "PO-PP-SB" in r.get_data(as_text=True),
           r.status_code)
        with app.app_context():
            sp = LC.detail(sa, s_id)["orders"]
            st = {o["po_no"]: o["state"] for o in sp}
            late = {o["po_no"]: o["late"] for o in sp}
        ok("split request: A received, B still open", st == {"PO-PP-SA": "received", "PO-PP-SB": "open"}, st)
        ok("split request: A's lateness stops at its own receipt, B's runs on",
           late["PO-PP-SA"] == 2 and late["PO-PP-SB"] > 2, late)
    except KeyError as e:
        ok("split request: detail opens", False, e)

    # --- storekeeper: no money anywhere ------------------------------------------
    r = GET("pp_keeper", "/procurement/pr-vs-po")
    h = r.get_data(as_text=True)
    ok("keeper: list opens", r.status_code == 200, r.status_code)
    ok("keeper: no money on the list", not any(m in h for m in money) and "proc.prpo.c_money" not in h)
    d = GET("pp_keeper", "/procurement/pr-vs-po/%d" % a).get_data(as_text=True)
    ok("keeper: detail opens without money", "GRN-PP-1" in d and not any(m in d for m in money)
       and "INV-PP-1" not in d)
    wb = openpyxl.load_workbook(io.BytesIO(GET("pp_keeper", "/procurement/pr-vs-po.xlsx").data))
    cells = [str(c.value) for sh in wb for row in sh.iter_rows() for c in row if c.value is not None]
    ok("keeper: Excel has no money column", not any(h in cells for h in
                                                    ("PO value", "Estimated value", "Invoiced", "Amount",
                                                     "Line value", "PO unit price")))
    ok("keeper: Excel has no money figure", not any(m in c for c in cells for m in money))

    # --- plain requester: own only -----------------------------------------------
    h = GET("pp_alice", "/procurement/pr-vs-po?st=all").get_data(as_text=True)
    ok("requester: sees own requests", a_no in h and c_no in h)
    ok("requester: not someone else's", b_no not in h and ("PO-PP-%d" % b) not in h)
    ok("requester: sees own prices, not invoices", any(m in h for m in money) and "proc.prpo.invoiced" not in h)
    ok("requester: 404 on someone else's detail", GET("pp_alice", "/procurement/pr-vs-po/%d" % b).status_code == 404)
    wb = openpyxl.load_workbook(io.BytesIO(GET("pp_alice", "/procurement/pr-vs-po.xlsx?st=all").data))
    prs = {row[0].value for row in wb["Orders"].iter_rows(min_row=2)}
    heads = [c.value for c in wb["Orders"][1]]
    ok("requester: Excel own rows only", prs == {a_no, c_no}, prs)
    ok("requester: Excel prices but no invoice/payment columns", "PO value" in heads and "Invoiced" not in heads)

    # --- Arabic RTL ---------------------------------------------------------------
    r = GET("pp_sa", "/procurement/pr-vs-po")
    h = r.get_data(as_text=True)
    ok("ar: list renders RTL", r.status_code == 200 and 'dir="rtl"' in h)
    r = GET("pp_sa", "/procurement/pr-vs-po/%d" % a)
    ok("ar: detail renders RTL", r.status_code == 200 and 'dir="rtl"' in r.get_data(as_text=True))

    # --- cross-surface ------------------------------------------------------------
    dd = GET("pp_alice", "/procurement/pr/%d" % a).get_data(as_text=True)
    ok("request page links to PR vs PO", ("/procurement/pr-vs-po/%d" % a) in dd)
    res = GET("pp_buyer", "/search?q=pr+vs+po").get_json()["results"]
    ok("global search finds the page", any(x["url"] == "/procurement/pr-vs-po" for x in res))
    res = GET("pp_buyer", "/search?q=" + "أمر الشراء").get_json()["results"]
    ok("global search in Arabic", any(x["url"] == "/procurement/pr-vs-po" for x in res))

    lines = {}
    for lang in ("en", "ar", "tr"):
        raw = (REPO / ("app/static/i18n/%s.json" % lang)).read_bytes()
        txt = raw.decode("utf-8")
        lines[lang] = [i for i, l in enumerate(txt.split("\r\n")) if '"proc.prpo.' in l]
        ok("%s.json: CRLF only, valid, has the nav key" % lang,
           raw.count(b"\n") == raw.count(b"\r\n") and json.loads(txt).get("proc.prpo.nav"))
    ok("i18n keys on the same lines in en/ar/tr", lines["en"] == lines["ar"] == lines["tr"])

    print("\nRESULT: " + ("ALL GREEN" if all(PASS) else "%d FAILED" % PASS.count(False)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

# -*- coding: utf-8 -*-
"""
Table views on the procurement tables — throwaway database. Sections 1-6: the
request list (/procurement/list); section 7: the approval queue (/procurement/),
aging, open orders and new-item requests; section 8: the item master, off-catalogue
lines, the vendor directory and the framework-agreement register; section 9:
budgets, forecasts, delegations and the fast-signature list; section 10: the
procurement reports in the reporting hub.
    python -m app.approvals.tests_listviews

Covered: every view (table / board / grouped / preview, and no ?view) answers 200
for the super admin, a buyer and a plain requester; the requester sees only their
own rows in every view and gets 404 for anyone else's preview; an amount hidden
from a viewer never reaches data-lv-amount, the page or the preview; the quick
filter chips filter and carry into list.xlsx; "overdue in stage" is the super
admin's only; ?view= rides on the page's links; the default view is the table.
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
TMP = Path(tempfile.mkdtemp(prefix="listviews_"))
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
VIEWS = ("", "table", "board", "grouped", "preview")


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" | " + str(extra)) if extra else ""))


def rows(html):
    """Request ids of the list's rows, in order."""
    return [int(x) for x in re.findall(r'data-lv-href="/procurement/pr/(\d+)"', html)]


def row_tag(html, pid):
    m = re.search(r'<tr[^>]*data-lv-href="/procurement/pr/%d"[^>]*>' % pid, html, re.S)
    return m.group(0) if m else ""


def main():
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        from app.approvals import delivery as DL
        conn = get_db()
        ids, roles = {}, {}
        for un, role in (("lv.super", "super_admin"), ("lv.buyer", "purchasing_manager"),
                         ("lv.keeper", "storekeeper"), ("lv.alice", "normal_user"), ("lv.bob", "normal_user"),
                         ("lv.desk", "itsm_user")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                         "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un.title(), role))
            ids[un] = conn.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
            roles[un] = role
        conn.commit()
        conn.close()
        U = {k: {"username": k, "id": v, "role": roles[k]} for k, v in ids.items()}

        def mk(who, title, amount, cur="EGP", submit=True, prio="normal", item="Widget"):
            return svc.create_pr({"title": title, "department": "IT", "currency": cur, "priority": prio},
                                 [{"item": item, "qty": 1, "unit_price": amount}], U[who],
                                 submit=submit, priced=True)

        a1, a1no = mk("lv.alice", "LV alice chem", 1111, prio="urgent", item="00-CHM-0001 reactive dye")
        a2, a2no = mk("lv.alice", "LV alice draft", 2222, cur="USD", submit=False)
        b1, b1no = mk("lv.bob", "LV bob held", 3333)
        b2, b2no = mk("lv.bob", "LV bob nobody", 4444)
        b3, b3no = mk("lv.bob", "LV bob old", 6666)
        b4, b4no = mk("lv.bob", "LV bob draft", 5555, cur="USD", submit=False)
        conn = get_db()
        conn.execute("UPDATE pr_requests SET hold_reason='Waiting for a spec' WHERE id=?", (b1,))
        # an item-control rung with no controller assigned: b2 waits on a rung no one may sign
        conn.execute("UPDATE pr_steps SET stage='item_control', assignee=NULL WHERE pr_id=? AND status='pending' AND seq="
                     "(SELECT current_seq FROM pr_requests WHERE id=?)", (b2, b2))
        old = (datetime.now(timezone.utc) - timedelta(days=12)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND status='pending'", (old, b3))
        conn.commit()
        conn.close()
        # b3 has an open order that is on time (days 0): late_map lists it, the Late chip must not
        DL.late_map = lambda conn=None: {b1: {"days": 3, "promised": "2026-11-01"}, b3: {"days": 0, "promised": "2099-01-01"}}

        def GET(who, url):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"], s["ep"] = ids[who], 0
            g.pop("user", None)
            return c.get(url)

        print("\n--- 1. every view, every kind of reader ----------------------------")
        for who in ("lv.super", "lv.buyer", "lv.alice"):
            for v in VIEWS:
                r = GET(who, "/procurement/list" + ("?view=" + v if v else ""))
                html = r.get_data(as_text=True)
                ok("%s view=%s -> 200 with the view bar and table contract" % (who, v or "(none)"),
                   r.status_code == 200 and 'data-lv-bar="proc-list"' in html
                   and 'data-lv-key="proc-list"' in html and "table-views.js" in html, r.status_code)
                if who == "lv.alice":
                    got = set(rows(html))
                    ok("requester view=%s: own rows only" % (v or "(none)"), got == {a1, a2}, sorted(got))
        html = GET("lv.super", "/procurement/list").get_data(as_text=True)
        ok("super admin sees every request", {a1, a2, b1, b2, b3, b4} <= set(rows(html)))

        print("\n--- 2. preview fragment --------------------------------------------")
        r = GET("lv.alice", "/procurement/pr/%d/preview" % a1)
        ph = r.get_data(as_text=True)
        ok("requester: own preview 200", r.status_code == 200 and a1no in ph and "lv-pv" in ph)
        ok("preview is a fragment (no page chrome, no audit trail, no tracker)",
           "<html" not in ph and "appSidebar" not in ph and "tl-act" not in ph and "trk-" not in ph)
        for pid in (b1, b2, b4):
            ok("requester: someone else's preview -> 404 (%d)" % pid,
               GET("lv.alice", "/procurement/pr/%d/preview" % pid).status_code == 404)
        ok("buyer: any preview, with the total",
           "3,333" in GET("lv.buyer", "/procurement/pr/%d/preview" % b1).get_data(as_text=True))
        ok("super admin: preview 200", GET("lv.super", "/procurement/pr/%d/preview" % b2).status_code == 200)

        print("\n--- 3. hidden money stays hidden -----------------------------------")
        keeper_levels = svc.money_views(U["lv.keeper"], [svc.get_pr(i)["pr"] for i in (a1, a2, b1, b2, b3, b4)])
        ok("fixture: the storekeeper has no money view on bob's draft", not keeper_levels.get(b4), keeper_levels)
        kh = GET("lv.keeper", "/procurement/list?view=board").get_data(as_text=True)
        tag = row_tag(kh, b4)
        ok("storekeeper sees the row", bool(tag))
        ok("...but no data-lv-amount / data-lv-ccy on it", tag and "data-lv-amount" not in tag
           and "data-lv-ccy" not in tag, tag[:300])
        ok("...and the figure is nowhere on the page", "5,555" not in kh and "5555" not in kh)
        kp = GET("lv.keeper", "/procurement/pr/%d/preview" % b4).get_data(as_text=True)
        ok("...nor in its preview", "5,555" not in kp and "5555" not in kp and b4no in kp)
        with_amount = {i for i in (a1, a2, b1, b2, b3, b4) if "data-lv-amount" in row_tag(kh, i)}
        ok("an amount rides only on rows the viewer may see money on",
           with_amount == {i for i, lv in keeper_levels.items() if lv}, (with_amount, keeper_levels))
        bh = GET("lv.buyer", "/procurement/list").get_data(as_text=True)
        ok("buyer rows carry amount + currency",
           'data-lv-amount="5555.00" data-lv-ccy="USD"' in row_tag(bh, b4), row_tag(bh, b4)[-120:])
        ah = GET("lv.alice", "/procurement/list").get_data(as_text=True)
        ok("requester sees the amount on her own request", 'data-lv-amount="1111.00"' in row_tag(ah, a1))

        print("\n--- 4. quick filters + Excel ---------------------------------------")
        from openpyxl import load_workbook

        def xlsx_nos(who, qs):
            r = GET(who, "/procurement/list.xlsx?" + qs)
            ws = load_workbook(io.BytesIO(r.data)).active
            return {c.value for c in ws["A"][1:]}
        for qf, exp in {"urgent": {a1}, "hold": {b1}, "chm": {a1}, "late": {b1}}.items():
            got = set(rows(GET("lv.super", "/procurement/list?qf=" + qf).get_data(as_text=True)))
            ok("qf=%s filters the list" % qf, got == exp, sorted(got))
        nob = set(rows(GET("lv.super", "/procurement/list?qf=nosigner").get_data(as_text=True)))
        conn = get_db()
        pend = [dict(x) for x in conn.execute("SELECT * FROM pr_requests WHERE status='pending'").fetchall()]
        conn.close()
        wt = svc.waiting_on(pend)
        truth = {p["id"] for p in pend if (wt.get(p["id"]) or {}).get("kind") == "nobody"}
        ok("qf=nosigner = exactly the rungs nobody may sign (b2 among them)", nob == truth and b2 in nob,
           (sorted(nob), sorted(truth)))
        ok("qf=nosigner leaves out the held request", b1 not in nob)
        over = set(rows(GET("lv.super", "/procurement/list?qf=overdue").get_data(as_text=True)))
        ok("qf=overdue (super admin): the 12-day rung only", over == {b3}, sorted(over))
        bo = GET("lv.buyer", "/procurement/list?qf=overdue").get_data(as_text=True)
        ok("qf=overdue is ignored for a buyer (whole list)", {b1, b2, b3} <= set(rows(bo)))
        ok("buyer gets no 'Overdue in stage' chip", "lv.qf.overdue" not in bo)
        ok("super admin gets the 'Overdue in stage' chip", "lv.qf.overdue" in html)
        ok("list.xlsx honours qf=hold", xlsx_nos("lv.super", "qf=hold") == {b1no})
        ok("list.xlsx honours qf=urgent", xlsx_nos("lv.super", "qf=urgent") == {a1no})
        ok("list.xlsx honours qf=overdue for the super admin", xlsx_nos("lv.super", "qf=overdue") == {b3no})
        ok("list.xlsx ignores qf=overdue for a buyer", {b1no, b2no, b3no} <= xlsx_nos("lv.buyer", "qf=overdue"))
        ok("list.xlsx keeps a requester to her own rows", xlsx_nos("lv.alice", "qf=urgent") == {a1no})
        hh = GET("lv.super", "/procurement/list?qf=hold").get_data(as_text=True)
        ok("the Excel link on a filtered page carries qf", re.search(r'list\.xlsx\?[^"]*qf=hold', hh))
        ok("Apply keeps qf (hidden input)", 'name="qf" value="hold"' in hh)
        ok("a requester's chips stay inside her own rows",
           set(rows(GET("lv.alice", "/procurement/list?qf=urgent").get_data(as_text=True))) == {a1})

        print("\n--- 5. ?view and the default ---------------------------------------")
        bv = GET("lv.super", "/procurement/list?view=board&qf=hold").get_data(as_text=True)
        sort_links = re.findall(r'class="pl-sort[^"]*" href="([^"]+)"', bv)
        ok("?view=board rides on the sort headers",
           sort_links and all("view=board" in h for h in sort_links), sort_links[:2])
        ok("...and on the quick-filter chips", re.search(r'class="lv-qf-chip[^"]*"\s+href="[^"]*view=board', bv))
        menu = dict(re.findall(r'data-lv-view="(\w+)"\s+href="([^"]+)"', bv))
        ok("the View menu offers all four views", set(menu) == {"table", "board", "grouped", "preview"}, menu)
        ok("the Table entry drops ?view (table is the default)", "view=" not in menu.get("table", "view="))
        ok("a bogus ?view is not echoed into links",
           "view=evil" not in GET("lv.super", "/procurement/list?view=evil").get_data(as_text=True))
        js = (REPO / "app/static/js/table-views.js").read_text(encoding="utf-8")
        ok("JS default view is the table", '|| "table"' in js)
        ok("the no-flash snippet hides the table only for a non-table view",
           'v==="board"||v==="grouped"||v==="preview"' in html and "lv-boot" in html)
        ok("JS documents the data-attribute contract", "DATA-ATTRIBUTE CONTRACT" in js)
        ok("board key = waiting stage / hold / requester",
           'data-lv-board="hold|' in row_tag(html, b1) and 'data-lv-board="requester|' in row_tag(html, b4)
           and 'data-lv-board="item_control|' in row_tag(html, b2), row_tag(html, b2)[:400])
        ok("grouped offers status / stage / department / priority",
           'data-lv-groups="status|Status|proc.status,stage|Stage|lv.g.stage,dept|Department|proc.dept,'
           'priority|Priority|proc.prio_l"' in html)

        print("\n--- 6. trilingual keys ---------------------------------------------")
        dicts = {lang: json.loads((REPO / ("app/static/i18n/%s.json" % lang)).read_text(encoding="utf-8"))
                 for lang in ("en", "ar", "tr")}
        used = set(re.findall(r'(lv\.[a-z_]+(?:\.[a-z_]+)?)', "\n".join(
            (REPO / p).read_text(encoding="utf-8") for p in (
                "app/templates/_views.html", "app/templates/approvals/list.html",
                "app/templates/approvals/_preview.html", "app/routes/approvals.py",
                "app/templates/approvals/_porev_queue.html", "app/templates/approvals/aging.html",
                "app/templates/approvals/deliveries.html", "app/templates/approvals/item_requests.html",
                "app/templates/approvals/off_catalogue.html", "app/templates/approvals/items.html",
                "app/templates/approvals/vendors.html", "app/templates/approvals/agreements.html"))))
        used |= {"lv.v.%s%s" % (v, s) for v in ("table", "board", "grouped", "preview") for s in ("", "_d")}
        used |= {"lv.step.%s" % s for s in ("done", "stop", "now", "next")} | {"lv.qf." + q for q in svc.QUICK_FILTERS}
        used = {k for k in used if not any(x.startswith(k + ".") for x in used)}   # "lv.qf.{{ q }}" stems
        missing = [(lang, k) for lang in dicts for k in sorted(used) if k not in dicts[lang]]
        ok("every lv.* key exists in en / ar / tr", not missing, missing[:8])

        print("\n--- 7. the other procurement tables --------------------------------")

        def tag_of(html, href_re):
            m = re.search(r'<tr[^>]*data-lv-href="%s"[^>]*>' % href_re, html, re.S)
            return m.group(0) if m else ""

        def views_ok(key, url, who):
            for v in VIEWS:
                r = GET(who, url + ("&" if "?" in url else "?") + ("view=" + v if v else ""))
                h = r.get_data(as_text=True)
                ok("%s %s %s view=%s -> 200 with the bar and the table contract" % (key, url, who, v or "(none)"),
                   r.status_code == 200 and ('data-lv-bar="%s"' % key) in h and ('data-lv-key="%s"' % key) in h
                   and "table-views.js" in h, r.status_code)

        def refused(url, who):
            r = GET(who, url)
            ok("%s is still refused %s" % (who, url), r.status_code in (302, 403)
               and "data-lv-key" not in r.get_data(as_text=True), r.status_code)

        # approval queue (home): bulk-sign tick boxes + Sign bar are Table-only, the bar is outside the form
        conn = get_db()
        conn.execute("UPDATE users SET sig_png='data:image/png;base64,AA==' WHERE username='lv.super'")
        conn.commit()
        conn.close()
        views_ok("proc-queue", "/procurement/", "lv.super")
        qh = GET("lv.super", "/procurement/?view=board").get_data(as_text=True).replace("\r\n", "\n")
        qrows = re.findall(r'<tr[^>]*data-lv-href="/procurement/pr/(\d+)"[^>]*>', qh, re.S)
        ok("queue: the super admin's queue has rows", len(qrows) >= 3, qrows)
        ok("queue: every tick box sits in a Table-only cell",
           qh.count('<input type="checkbox" name="pr_id"') == qh.count('<td class="porev-tick" data-lv-tableonly="proc-queue">') > 0)
        ok("queue: the Sign bar is Table-only",
           '<div data-lv-tableonly="proc-queue">\n      <div class="porev-bulkbar">' in qh)
        ok("queue: the View bar (and its save form) is outside the bulk-sign form",
           qh.index('data-lv-bar="proc-queue"') < qh.index("data-porev-bulk"))
        ok("queue: every row has a board column",
           all('data-lv-board="' in tag_of(qh, "/procurement/pr/%s" % i) for i in qrows))
        ok("queue: super admin rows carry amount + currency",
           all("data-lv-amount=" in tag_of(qh, "/procurement/pr/%s" % i) for i in qrows))
        refused("/procurement/", "lv.desk")

        # aging: values follow the money rule now (they were shown to every proc_view reader)
        views_ok("proc-aging", "/procurement/aging", "lv.super")
        views_ok("proc-aging", "/procurement/aging", "lv.alice")
        sh = GET("lv.super", "/procurement/aging").get_data(as_text=True)
        ah = GET("lv.alice", "/procurement/aging").get_data(as_text=True)
        ok("aging: super admin rows carry an EGP amount",
           'data-lv-amount="3333.00" data-lv-ccy="EGP"' in tag_of(sh, "/procurement/pr/%d" % b1),
           tag_of(sh, "/procurement/pr/%d" % b1)[-200:])
        ok("aging: board = overdue / due soon / on time",
           'data-lv-board="overdue|' in tag_of(sh, "/procurement/pr/%d" % b3)
           and 'data-lv-board="ok|' in tag_of(sh, "/procurement/pr/%d" % b2))
        ok("aging: a requester sees bob's row but not its amount",
           tag_of(ah, "/procurement/pr/%d" % b2) and "data-lv-amount" not in tag_of(ah, "/procurement/pr/%d" % b2))
        ok("aging: ...nor bob's figures anywhere on the page",
           not any(x in ah for x in ("3,333", "3333", "4,444", "4444", "6,666", "6666")))
        ok("aging: ...but her own request's amount", 'data-lv-amount="1111.00"' in tag_of(ah, "/procurement/pr/%d" % a1))
        ok("aging: the all-requests value KPI is hidden from her", "1,111" not in ah.split("data-lv-bar")[0])
        refused("/procurement/aging", "lv.desk")

        # open orders: one late PO
        o1, o1no = mk("lv.bob", "LV bob ordered", 7777)
        conn = get_db()
        conn.execute("UPDATE pr_requests SET status='po_issued', vendor='LV Supplier' WHERE id=?", (o1,))
        conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, status, issued_at, promised_date) "
                     "VALUES (?, 'PO-LV-1', 'LV Supplier', 'issued', '2026-10-01 09:00:00', '2026-10-15')", (o1,))
        conn.execute("UPDATE pr_items SET eta='2026-10-20' WHERE pr_id=?", (o1,))
        conn.commit()
        conn.close()
        views_ok("proc-deliveries", "/procurement/deliveries", "lv.buyer")
        views_ok("proc-deliveries", "/procurement/deliveries?late=1", "lv.buyer")
        dh = GET("lv.buyer", "/procurement/deliveries").get_data(as_text=True)
        dt = tag_of(dh, "/procurement/pr/%d#delivery" % o1)
        ok("deliveries: the late order is on the Overdue board column", 'data-lv-board="overdue|' in dt, dt[:300])
        ok("deliveries: grouped by supplier / status / month", 'data-lv-group-vendor="LV Supplier|' in dt
           and 'data-lv-group-status="po_issued|' in dt and 'data-lv-group-month="2026-10|' in dt, dt[:600])
        ok("deliveries: no money on the page", "data-lv-amount" not in dh)
        # open to every procurement viewer, but alice sees only what she raised
        ah2 = GET("lv.alice", "/procurement/deliveries")
        ok("deliveries: alice may open it, without bob's order", ah2.status_code == 200
           and "/procurement/pr/%d#delivery" % o1 not in ah2.get_data(as_text=True), ah2.status_code)
        ok("deliveries: department column and group", 'data-lv-col="dept"' in dh
           and 'data-lv-group-dept="' in dt and 'data-lv-col="eta"' in dh)
        xr = GET("lv.buyer", "/procurement/deliveries.xlsx?late=1")
        import io as _io, openpyxl as _ox
        _ws = _ox.load_workbook(_io.BytesIO(xr.data)).active
        _vals = [[c.value for c in r] for r in _ws.iter_rows()]
        ok("deliveries: Excel export of the late list, with Department and ETA",
           xr.status_code == 200 and _vals[0][3:6] == ["Department", "Vendor", "ETA"]
           and any(v[0] == o1no and v[5] == "2026-10-20" for v in _vals[1:]), _vals[:3])
        ax = GET("lv.alice", "/procurement/deliveries.xlsx")
        ok("deliveries: alice's export has no one else's order", ax.status_code == 200
           and o1no not in [r[0].value for r in _ox.load_workbook(_io.BytesIO(ax.data)).active.iter_rows()])
        _row = dh.split("/procurement/pr/%d#delivery" % o1, 1)[1].split("data-lv-href=", 1)[0]
        ok("deliveries: the ETA typed on the request shows", '<td class="nw" data-lv-card>2026-10-20</td>' in _row, _row[-600:])
        ok("deliveries: the + opens the order's lines", 'class="dl-items"' in _row and "dl-items-l" in _row, _row[:900])
        # "Signed by me": alice signed a step of bob's order -> listed under signed=1 and openable
        conn = get_db()
        conn.execute("INSERT INTO pr_steps (pr_id, seq, stage, status, approver_user) "
                     "VALUES (?, 99, 'item_control', 'approved', 'lv.alice')", (o1,))
        conn.commit()
        conn.close()
        sg = GET("lv.alice", "/procurement/list?signed=1").get_data(as_text=True)
        ok("signed by me: alice sees bob's request she signed", "/procurement/pr/%d" % o1 in sg)
        ok("signed by me: ...but not in her own list", "/procurement/pr/%d\"" % o1
           not in GET("lv.alice", "/procurement/list").get_data(as_text=True))
        ok("signed by me: ...and may open it", GET("lv.alice", "/procurement/pr/%d" % o1).status_code == 200)
        ok("signed by me: the tab is on the list", 'data-i18n="proc.signed_by_me"' in sg)
        conn = get_db()
        conn.execute("DELETE FROM pr_steps WHERE pr_id=? AND seq=99", (o1,))
        conn.commit()
        conn.close()
        _it = _ox.load_workbook(_io.BytesIO(xr.data))["Items"]
        _iv = [[c.value for c in r] for r in _it.iter_rows()]
        ok("deliveries: Excel Items sheet, one row per line of the order",
           _iv[0][4:11] == ["Item", "Description", "Unit", "Qty", "Received", "Outstanding", "ETA"]
           and any(v[0] == o1no and v[10] == "2026-10-20" and v[9] == v[7] for v in _iv[1:]), _iv[:3])

        # new-item requests: no row page, so no data-lv-href
        from app.approvals import item_requests as IR
        IR.create_item_request({"name": "LV gizmo", "unit": "Pcs", "category_name": "Spares",
                                "reason": "line stop"}, U["lv.alice"])
        views_ok("proc-items", "/procurement/item-requests", "lv.buyer")
        views_ok("proc-items", "/procurement/item-requests?status=all", "lv.buyer")
        ih = GET("lv.buyer", "/procurement/item-requests").get_data(as_text=True)
        ok("item requests: board by status, grouped by category",
           'data-lv-board="pending|' in ih and 'data-lv-group-cat="Spares|' in ih)
        ok("item requests: the decide forms are still in the table", "/approve" in ih and "/reject" in ih)
        refused("/procurement/item-requests", "lv.alice")

        print("\n--- 8. item master, off-catalogue, vendors, agreements ---------------")

        def trs(html):
            return re.findall(r"<tr[^>]*data-lv-board=[^>]*>", html.replace("\r\n", "\n"), re.S)

        conn = get_db()
        for code, name, cost, has in (("LV-1", "LV priced bolt", 12.5, 1), ("LV-2", "LV unpriced nut", None, 0)):
            conn.execute("INSERT INTO proc_items (code, name, unit, category_name, cost_price, has_cost, source, "
                         "active, updated_by, updated_at) VALUES (?, ?, 'Pcs', 'LV Spares', ?, ?, 'manual', 1, "
                         "'lv.super', '2026-11-01 09:00:00')", (code, name, cost, has))
        conn.execute("INSERT INTO proc_agreements (ref, vendor, title, valid_from, valid_to, currency, ceiling_value, "
                     "status, created_by, created_at) VALUES ('FA-LV-1', 'LV Supplier', 'LV frame', '2026-01-01', "
                     "'2027-12-31', 'USD', 98765, 'active', 'lv.super', '2026-01-01 09:00:00')")
        conn.commit()
        conn.close()

        # item master (proc_catalogue): the store and Purchasing; no amounts in any view
        views_ok("proc-catalogue", "/procurement/items?q=LV", "lv.keeper")
        views_ok("proc-catalogue", "/procurement/items?active=all", "lv.buyer")
        kh = GET("lv.keeper", "/procurement/items?q=LV").get_data(as_text=True)
        ok("items: the store sees no cost, no priced split (Purchasing + management only)",
           "12.50" not in kh and 'data-lv-col="cost"' not in kh and "data-lv-group-priced" not in kh
           and any('data-lv-board="active|' in t for t in trs(kh)))
        ch = GET("lv.buyer", "/procurement/items?q=LV").get_data(as_text=True)
        ok("items: board priced / not priced, grouped by category / unit / pricing",
           any('data-lv-board="priced|' in t and 'data-lv-group-cat="LV Spares|' in t for t in trs(ch))
           and any('data-lv-board="unpriced|' in t and 'data-lv-group-priced="unpriced|' in t for t in trs(ch)),
           trs(ch)[:2])
        ok("items: every row links to its edit form", all("edit=" in t and "#edit" in t for t in trs(ch)) and trs(ch))
        ok("items: a unit cost is never a header total", "data-lv-amount" not in ch)
        ok("items: search / pagination form still there", 'name="q"' in ch and 'name="active"' in ch)
        refused("/procurement/items", "lv.alice")

        # off-catalogue (proc_purchasing): the typed texts of the requests above
        views_ok("proc-offcat", "/procurement/off-catalogue", "lv.buyer")
        views_ok("proc-offcat", "/procurement/off-catalogue?all=1", "lv.buyer")
        oh = GET("lv.buyer", "/procurement/off-catalogue").get_data(as_text=True)
        ok("off-catalogue: rows carry a decision board column and the three groupings",
           trs(oh) and all(re.search(r'data-lv-board="(pending|match|decided)\|', t) and "data-lv-group-who=" in t
                           and "data-lv-group-unit=" in t and "data-lv-group-month=" in t for t in trs(oh)), trs(oh)[:1])
        ok("off-catalogue: the add / reject forms are still in the table",
           "/off-catalogue/add" in oh and "/off-catalogue/reject" in oh)
        ok("off-catalogue: no money", "data-lv-amount" not in oh)
        refused("/procurement/off-catalogue", "lv.keeper")
        refused("/procurement/off-catalogue", "lv.alice")

        # vendors (proc_view): the card list is a table now; dues stay full-money only
        ok("vendors: a supplier is recorded", svc.create_vendor(
            {"name": "LV Vendor Co", "category": "LV Fabric", "payment_terms": "30 days"}, U["lv.buyer"]) is not None)
        views_ok("proc-vendors", "/procurement/vendors", "lv.super")
        views_ok("proc-vendors", "/procurement/vendors?status=pending&q=LV", "lv.alice")
        vh = GET("lv.super", "/procurement/vendors?q=LV").get_data(as_text=True)
        va = GET("lv.alice", "/procurement/vendors?q=LV").get_data(as_text=True)
        vt = [t for t in trs(vh)]
        ok("vendors: board by status, grouped by status / category / documents / terms",
           any('data-lv-board="%s|' % ("pending" if __import__("app.approvals.constants", fromlist=["x"]).VENDOR_APPROVAL_REQUIRED else "approved") in t and 'data-lv-group-category="LV Fabric|' in t
               and 'data-lv-group-docs="docs_ok|' in t and 'data-lv-group-terms="30 days|' in t for t in vt), vt[:1])
        ok("vendors: the dues column is the super admin's (full money) only",
           'data-lv-col="dues"' in vh and 'data-lv-col="dues"' not in va)
        ok("vendors: no row carries an amount", "data-lv-amount" not in vh and "data-lv-amount" not in va)
        ok("vendors: the edit form is only for Purchasing", "/vendors/" in vh and "proc.vendor.edit" in vh
           and "proc.vendor.edit" not in va)
        refused("/procurement/vendors", "lv.desk")

        # agreements (proc_view): the used value is an amount for full-money readers only
        views_ok("proc-agreements", "/procurement/agreements", "lv.super")
        views_ok("proc-agreements", "/procurement/agreements?status=active", "lv.keeper")
        gh = GET("lv.super", "/procurement/agreements").get_data(as_text=True)
        gr = GET("lv.keeper", "/procurement/agreements")
        ga = gr.get_data(as_text=True)
        gt = [t for t in trs(gh) if "/procurement/agreements/" in t]
        ok("agreements: board by state, grouped by supplier / expiry / currency",
           gt and 'data-lv-board="active|' in gt[0] and 'data-lv-group-vendor="LV Supplier|' in gt[0]
           and 'data-lv-group-expiry="later|' in gt[0] and 'data-lv-group-ccy="USD|' in gt[0], gt[:1])
        ok("agreements: super admin row carries the used value in its currency",
           gt and 'data-lv-amount="0.00" data-lv-ccy="USD"' in gt[0], gt[:1])
        ok("agreements: the store (not full money) gets no amount and no ceiling",
           gr.status_code == 200 and svc.money_view(U["lv.keeper"]) != "full" and "data-lv-amount" not in ga and "98,765" not in ga and "98765" not in ga)
        ok("agreements: the Excel export link is untouched", "/procurement/agreements.xlsx" in gh)
        refused("/procurement/agreements", "lv.desk")

        print("\n--- 9. budgets, forecasts, delegations, fast signatures ---------------")

        # budgets (proc_view): usage board + header total for full-money readers only
        year = str(datetime.now(timezone.utc).year)          # the page lists the newest year first
        svc.set_budget("IT", 1000, period=year)
        views_ok("proc-budgets", "/procurement/budgets", "lv.super")
        views_ok("proc-budgets", "/procurement/budgets", "lv.keeper")
        bs = [x for x in trs(GET("lv.super", "/procurement/budgets").get_data(as_text=True)) if 'data-lv-group-dept="IT|' in x]
        bk_html = GET("lv.keeper", "/procurement/budgets").get_data(as_text=True)
        bk = [x for x in trs(bk_html) if 'data-lv-group-dept="IT|' in x]
        ok("budgets: super admin boards by usage band, grouped by year / department / currency",
           bs and re.search(r'data-lv-board="(over|near|under)\|', bs[0]) and 'data-lv-group-period="%s|' % year in bs[0]
           and 'data-lv-group-dept="IT|' in bs[0] and 'data-lv-group-ccy="EGP|' in bs[0], bs[:1])
        ok("budgets: super admin row carries the budget in its currency",
           bs and 'data-lv-amount="1000.00" data-lv-ccy="EGP"' in bs[0], bs[:1])
        ok("budgets: the store (not full money) boards by year, no amount, no usage band",
           bk and 'data-lv-board="%s|' % year in bk[0] and "data-lv-amount" not in bk_html
           and not re.search(r'data-lv-board="(over|near|under)\|', bk_html), bk[:1])
        refused("/procurement/budgets", "lv.desk")

        # forecasts (proc_view): draft / active / out of date; no money
        ok("forecasts: a draft is recorded", svc.create_forecast({"ref": "FC-LV-1", "period": "2026 Q4"}, U["lv.buyer"])[0])
        ok("forecasts: a second one is recorded", svc.create_forecast({"ref": "FC-LV-2", "period": "2026 Q1"}, U["lv.buyer"])[0])
        conn = get_db()
        conn.execute("UPDATE proc_forecasts SET status='agreed', agreed_by='lv.super', agreed_at='2026-01-02 09:00:00', "
                     "valid_from='2026-01-01', valid_to='2026-01-31' WHERE ref='FC-LV-2'")
        conn.commit()
        conn.close()
        views_ok("proc-forecasts", "/procurement/forecasts", "lv.super")
        views_ok("proc-forecasts", "/procurement/forecasts", "lv.alice")
        ft = trs(GET("lv.super", "/procurement/forecasts").get_data(as_text=True))
        ok("forecasts: the draft is on the Draft column, not agreed",
           any('data-lv-board="draft|' in x and 'data-lv-group-agreed="none|' in x and 'data-lv-group-period="2026 Q4|' in x for x in ft), ft[:2])
        ok("forecasts: the lapsed agreed one is Out of date, grouped by who agreed and the month it ends",
           any('data-lv-board="lapsed|' in x and 'data-lv-group-agreed="lv.super|' in x and 'data-lv-group-ends="2026-01|' in x for x in ft), ft[:2])
        fh = GET("lv.super", "/procurement/forecasts").get_data(as_text=True)
        ok("forecasts: no money, the Agree form is still in the row", "data-lv-amount" not in fh and "/agree" in fh)
        refused("/procurement/forecasts", "lv.desk")

        # delegations (proc_view): active / revoked; the status label is translated now
        conn = get_db()
        conn.execute("INSERT INTO proc_delegations (from_user, to_user, from_date, to_date, note, is_active, created_at) "
                     "VALUES ('lv.super', 'lv.buyer', '2026-11-01', '2026-11-30', '', 1, '2026-11-01 09:00:00')")
        conn.execute("INSERT INTO proc_delegations (from_user, to_user, from_date, to_date, note, is_active, created_at) "
                     "VALUES ('lv.buyer', 'lv.super', NULL, NULL, '', 0, '2026-10-01 09:00:00')")
        conn.commit()
        conn.close()
        views_ok("proc-delegations", "/procurement/delegations", "lv.super")
        views_ok("proc-delegations", "/procurement/delegations", "lv.keeper")
        dt_ = trs(GET("lv.super", "/procurement/delegations").get_data(as_text=True))
        ok("delegations: active / revoked board, grouped by from / to / start month",
           any('data-lv-board="active|' in x and 'data-lv-group-from="lv.super|' in x and 'data-lv-group-to="lv.buyer|' in x
               and 'data-lv-group-month="2026-11|' in x for x in dt_)
           and any('data-lv-board="revoked|' in x and 'data-lv-group-month="none|' in x for x in dt_), dt_[:2])
        dh_ = GET("lv.super", "/procurement/delegations").get_data(as_text=True)
        ok("delegations: status label is an i18n key, Revoke form still there",
           'data-i18n="lv.b.revoked"' in dh_ and "/revoke" in dh_ and "data-lv-amount" not in dh_)
        refused("/procurement/delegations", "lv.desk")

        # fast signatures (proc_pay / proc_admin and full money): every row's EGP value is an amount
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        stamp = lambda d: (now - d).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_db()
        conn.execute("DELETE FROM proc_settings WHERE key='fastsign_min_value'")
        conn.execute("INSERT INTO proc_settings (key, value) VALUES ('fastsign_min_value', '1000')")
        for pid, opened in ((b2, True), (b3, False)):
            sid = conn.execute("SELECT id FROM pr_steps WHERE pr_id=? ORDER BY seq LIMIT 1", (pid,)).fetchone()["id"]
            conn.execute("UPDATE pr_steps SET status='approved', approver_user='lv.buyer', approver_name='LV Buyer', "
                         "activated_at=?, acted_at=? WHERE id=?", (stamp(timedelta(seconds=60)), stamp(timedelta(seconds=55)), sid))
            if opened:
                conn.execute("INSERT INTO pr_step_views (step_id, pr_id, username, first_open) VALUES (?,?,?,?)",
                             (sid, pid, "lv.buyer", stamp(timedelta(seconds=60))))
        conn.commit()
        conn.close()
        views_ok("proc-fastsign", "/procurement/fast-signatures", "lv.super")
        views_ok("proc-fastsign", "/procurement/fast-signatures?signer=lv.buyer", "lv.super")
        sh9 = GET("lv.super", "/procurement/fast-signatures").get_data(as_text=True)
        st9 = trs(sh9)
        ok("fastsign: a fast and a not-opened signature, by rung / signer / files",
           any('data-lv-board="fast|' in x and "data-lv-group-rung=" in x and 'data-lv-group-signer="lv.buyer|' in x
               and 'data-lv-group-files="nofiles|' in x for x in st9)
           and any('data-lv-board="not_opened|' in x for x in st9), st9[:2])
        ok("fastsign: every row carries its EGP value", st9 and all('data-lv-ccy="EGP"' in x and "data-lv-amount=" in x for x in st9))
        ok("fastsign: rows open the request and preview it",
           st9 and all('data-lv-href="/procurement/pr/' in x and "/preview" in x for x in st9))
        ok("fastsign: filter form and CSV link untouched", 'name="signer"' in sh9 and "/fast-signatures.csv" in sh9)
        refused("/procurement/fast-signatures", "lv.alice")
        refused("/procurement/fast-signatures", "lv.keeper")

        print("\n--- 10. procurement reports in the reporting hub ---------------------")
        from app.services import reporting as RP
        conn = get_db()
        conn.execute("UPDATE pr_requests SET status='po_issued', payment_status='unpaid', currency='USD' WHERE id=?", (b3,))
        conn.execute("UPDATE pr_requests SET retention_until='2000-01-01' WHERE id=?", (a1,))
        conn.commit()
        conn.close()
        money = ("proc_requests", "proc_budget", "proc_waiting", "proc_payables", "proc_retention")
        for k in money + ("proc_off_catalogue",):
            ok("report %s declares views" % k, bool(RP.get(k).get("views")))
            views_ok("rpt-" + k, "/reporting/" + k, "lv.super")
        views_ok("rpt-proc_off_catalogue", "/reporting/proc_off_catalogue", "lv.alice")
        for k in money:
            r = GET("lv.alice", "/reporting/" + k)
            ok("requester still refused the money report %s" % k,
               r.status_code == 403 and "data-lv-key" not in r.get_data(as_text=True), r.status_code)
            refused("/reporting/" + k, "lv.desk")
        rq = trs(GET("lv.super", "/reporting/proc_requests").get_data(as_text=True))
        ok("proc_requests: board by status, grouped by status/department/vendor, EGP amount on every row",
           rq and all('data-lv-ccy="EGP"' in x and "data-lv-amount=" in x for x in rq)
           and any('data-lv-group-department="IT|' in x for x in rq)
           and any('data-lv-board="pending|pending|proc.status.pending"' in x for x in rq), rq[:2])
        py = trs(GET("lv.super", "/reporting/proc_payables").get_data(as_text=True))
        ok("proc_payables: board by payment status, outstanding in the order's own currency",
           any('data-lv-board="unpaid|' in x and 'data-lv-ccy="USD"' in x for x in py), py[:2])
        rt = trs(GET("lv.super", "/reporting/proc_retention").get_data(as_text=True))
        ok("proc_retention: disposal-due and still-kept columns",
           any('data-lv-board="1|1|lv.b.ret_due_1"' in x for x in rt) and any('data-lv-board="0|' in x for x in rt), rt[:2])
        oc = GET("lv.alice", "/reporting/proc_off_catalogue").get_data(as_text=True)
        ok("proc_off_catalogue: never-asked bucket, no money on rows",
           'data-lv-board="never|' in oc and "data-lv-amount" not in oc, trs(oc)[:2])
        sv = GET("lv.super", "/reporting/proc_requests?view=board&sort=title&dir=asc").get_data(as_text=True)
        ok("report: sort links and exports keep ?view", "view=board" in sv and ".csv?" in sv)
        for fmt in ("csv", "xlsx"):
            ok("report export %s still works with ?view" % fmt,
               GET("lv.super", "/reporting/proc_requests.%s?view=board" % fmt).status_code == 200)
        other = next((s for s in RP.all_reports() if s["module"] != RP.get("proc_requests")["module"]), None)
        if other:
            oh = GET("lv.super", "/reporting/" + other["key"]).get_data(as_text=True)
            ok("other modules' reports are untouched (%s: no view bar)" % other["key"],
               "data-lv-key" not in oh and "table-views.js" not in oh)

        print("\n--- 11. review fixes ---------------------------------------------------")
        def vlinks(html):
            return dict(re.findall(r'data-lv-view="(\w+)"\s*href="([^"]*)"', html))
        for url in ("/procurement/list", "/procurement/", "/procurement/aging", "/procurement/vendors",
                    "/reporting/proc_requests"):
            for qs in ("_method=BOGUS", "endpoint=x", "_external=1&_anchor=x"):
                r = GET("lv.super", url + "?" + qs)
                lk = vlinks(r.get_data(as_text=True))
                ok("%s?%s -> 200, view links stay relative" % (url, qs),
                   r.status_code == 200 and lk.get("board", "").startswith(url + "?")
                   and "#" not in lk.get("board", "#") and "://" not in lk.get("board", ""),
                   (r.status_code, lk.get("board")))
        lk = vlinks(GET("lv.super", "/procurement/list?status=pending&prio=1&prio=2&view=grouped").get_data(as_text=True))
        ok("view links keep repeated query keys and swap only ?view",
           lk.get("board") == "/procurement/list?status=pending&amp;prio=1&amp;prio=2&amp;view=board"
           and lk.get("table") == "/procurement/list?status=pending&amp;prio=1&amp;prio=2", lk)
        ah = GET("lv.alice", "/procurement/aging").get_data(as_text=True)
        sh = GET("lv.super", "/procurement/aging").get_data(as_text=True)
        ok("aging: only the super admin boards by days on the rung (owner 2026-11-28)",
           not re.search(r'data-lv-board="(overdue|warn|ok)\|', ah) and 'data-lv-open="overdue,warn"' not in ah
           and re.search(r'data-lv-board="(overdue|warn|ok)\|', sh) is not None)
        bd = re.findall(r'data-lv-board="([^"]*)"', ah)
        ok("aging: everyone else boards by rung", bd and all(re.match(r"[^|]+\|\d+\. ", x) for x in bd), bd[:3])
        ok("report pages keep their server saved views only (no device Saved views menu)",
           "data-lv-saved" not in GET("lv.super", "/reporting/proc_requests").get_data(as_text=True)
           and "data-lv-saved" in GET("lv.super", "/procurement/list").get_data(as_text=True))

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    if FAIL:
        print("FAILED:\n  " + "\n  ".join(FAIL))
        sys.exit(1)


if __name__ == "__main__":
    main()

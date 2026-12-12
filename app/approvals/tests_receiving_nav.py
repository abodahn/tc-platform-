# -*- coding: utf-8 -*-
"""The store's Receiving entry: sidebar, open-orders rows with a Receive button,
/my-work "see all" + true total, On the way at po_issued, global search, and
no price on the store's pages while a buyer still sees it.

    python -m app.approvals.tests_receiving_nav
"""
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


def nav_item(html, key):
    m = re.search(r'<a class="nav-item([^"]*)" href="([^"]+)"\s+data-i18n-title="[^"]*" data-navkey="%s"' % key, html)
    return m and (m.group(1), m.group(2))


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        conn = get_db()
        ids = {}
        for u, role in (("rcv_keeper", "storekeeper"), ("rcv_whm", "warehouse_manager"),
                        ("rcv_buyer", "purchasing_manager"), ("rcv_sa", "super_admin"),
                        ("rcv_alice", "normal_user")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?, 'x', ?, ?, 1, ?, 'en', '2026-01-01')",
                         (u, u, role, u + "@example.test"))
            ids[u] = conn.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        conn.commit()
        conn.close()
        alice = {"username": "rcv_alice", "id": ids["rcv_alice"], "role": "normal_user"}
        prs = []
        for n in range(11):   # one more than the /my-work card lists
            pid, _no = svc.create_pr({"title": "RCV order %d" % n, "department": "IT", "currency": "EGP"},
                                     [{"item": "Thread", "qty": 5, "unit_price": 98765}], alice,
                                     submit=True, priced=True)
            prs.append(pid)
        conn = get_db()
        for pid in prs:
            conn.execute("UPDATE pr_requests SET status='po_issued', vendor='RCV Supplier' WHERE id=?", (pid,))
            conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, status, issued_at, promised_date) "
                         "VALUES (?, ?, 'RCV Supplier', 'issued', '2026-10-01 09:00:00', '2099-01-15')",
                         (pid, "PO-RCV-%d" % pid))
        conn.commit()
        conn.close()
    # requests run outside the app context: inside it flask.g would keep the first user
    p0 = prs[0]

    def GET(who, url):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
        return cl.get(url)

    money = ("98765", "98,765", "493825", "493,825")

    for who in ("rcv_keeper", "rcv_whm"):
        r = GET(who, "/procurement/deliveries")
        h = r.get_data(as_text=True)
        nav = nav_item(h, "wh_receiving")
        ok("%s: deliveries page opens" % who, r.status_code == 200, r.status_code)
        ok("%s: sidebar has Receiving -> the open-orders list, lit" % who,
           nav and nav[1] == "/procurement/deliveries" and "active" in nav[0], nav)
        ok("%s: each row has a Receive button to the receive form" % who,
           h.count("#prReceive") >= 11 and ('/procurement/pr/%d#prReceive' % p0) in h)
        ok("%s: no money on the deliveries page" % who, not any(m in h for m in money))

    kd = GET("rcv_keeper", "/procurement/pr/%d" % p0).get_data(as_text=True)
    ok("keeper: the request page carries the receive form", 'id="prReceive"' in kd)
    ok("keeper: ...and no price on it", not any(m in kd for m in money))

    bh = GET("rcv_buyer", "/procurement/deliveries").get_data(as_text=True)
    ok("buyer: no Receiving entry (no proc_receive), 'Late deliveries' stays lit",
       not nav_item(bh, "wh_receiving") and "active" in (nav_item(bh, "proc_deliveries") or ("",))[0])
    ok("buyer: rows still link to the PO dates panel", ('/procurement/pr/%d#delivery' % p0) in bh)
    bd = GET("rcv_buyer", "/procurement/pr/%d" % p0).get_data(as_text=True)
    ok("buyer: still sees the price on the request", any(m in bd for m in money))
    sd = GET("rcv_sa", "/procurement/pr/%d" % p0).get_data(as_text=True)
    ok("super admin: still sees the price on the request", any(m in sd for m in money))
    ok("super admin: has the Receiving entry", nav_item(sd, "wh_receiving"))
    ok("requester: no Receiving entry",
       not nav_item(GET("rcv_alice", "/procurement/").get_data(as_text=True), "wh_receiving"))

    mw = GET("rcv_keeper", "/my-work").get_data(as_text=True)
    ok("my-work: the card badge shows the true total (11, list shows 10)",
       re.search(r'<span class="badge-count">11</span>', mw[mw.find('mywork.recv_queue'):][:300]))
    ok("my-work: 'View all' goes to the open-orders list",
       re.search(r'href="/procurement/deliveries" data-i18n="mywork.view_all"', mw))
    ok("my-work: no money", not any(m in mw for m in money))

    ow = GET("rcv_keeper", "/procurement/on-the-way").get_data(as_text=True)
    ok("on the way: Receive button also at po_issued", ('/procurement/pr/%d#prReceive' % p0) in ow)
    ok("on the way: no money for the keeper", not any(m in ow for m in money))

    def search(who, q):
        return GET(who, "/search?q=" + q).get_json()["results"]
    ok("search: 'receiving' finds the Receiving page for the store",
       any(x["url"] == "/procurement/deliveries" for x in search("rcv_keeper", "receiving")))
    ok("search: ...in Arabic too",
       any(x["url"] == "/procurement/deliveries" for x in search("rcv_keeper", "الاستلام")))
    ok("search: not for a requester",
       not any(x["url"] == "/procurement/deliveries" for x in search("rcv_alice", "receiving")))

    lines = {}
    for lang in ("en", "ar", "tr"):
        raw = (REPO / ("app/static/i18n/%s.json" % lang)).read_bytes()
        txt = raw.decode("utf-8")
        lines[lang] = next(i for i, l in enumerate(txt.split("\r\n")) if '"proc.delivery.recv_nav"' in l)
        ok("%s.json: CRLF only, valid, has the key" % lang,
           raw.count(b"\n") == raw.count(b"\r\n") and json.loads(txt).get("proc.delivery.recv_nav"))
    ok("i18n key on the same line in en/ar/tr", len(set(lines.values())) == 1, lines)

    print("\nRESULT: " + ("ALL GREEN" if all(PASS) else "%d FAILED" % PASS.count(False)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

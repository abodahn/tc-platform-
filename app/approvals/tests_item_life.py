# -*- coding: utf-8 -*-
"""Item life cycle (app/approvals/item_life.py): the Item history page + Excel,
the form's "requested before" hint and "request again" chips. A buyer sees the
money; the store sees none (page and Excel); a plain requester sees their own
requests and only date/department/qty/status of anyone else's.

    python -m app.approvals.tests_item_life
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
MONEY = ("98765", "98,765")


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        from app.approvals import item_life as IL
        conn = get_db()
        ids = {}
        for u, role, lang in (("il_buyer", "purchasing_manager", "en"), ("il_keeper", "storekeeper", "en"),
                              ("il_alice", "normal_user", "en"), ("il_bob", "normal_user", "en"),
                              ("il_carla", "normal_user", "ar")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?, 'x', ?, ?, 1, ?, ?, '2026-01-01')",
                         (u, u.replace("il_", "Person ").title(), role, u + "@example.test", lang))
            ids[u] = conn.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('NDL-01', 'Sewing Needle DBx1', 'Pcs', 1)")
        cat_id = conn.execute("SELECT id FROM proc_items WHERE code='NDL-01'").fetchone()["id"]
        conn.commit()
        conn.close()

        def user(u):
            return {"username": u, "id": ids[u], "role": "normal_user"}

        # alice: received a while ago (PO -> GRN); bob: same text, other spacing, still on order;
        # bob again: a catalogue-linked line under another name (matches by item_id)
        a1, _ = svc.create_pr({"title": "Needles A", "department": "Sewing", "currency": "EGP"},
                              [{"item": "Sewing Needle DBx1", "qty": 5, "unit_price": 98765}],
                              user("il_alice"), submit=True, priced=True)
        b1, _ = svc.create_pr({"title": "Needles B", "department": "Cutting", "currency": "EGP"},
                              [{"item": "sewing  needle   dbx1", "qty": 7, "unit_price": 98765}],
                              user("il_bob"), submit=True, priced=True)
        b2, _ = svc.create_pr({"title": "Needles C", "department": "Cutting", "currency": "EGP"},
                              [{"item": "Needle from catalogue", "qty": 2, "unit_price": 98765}],
                              user("il_bob"), submit=True, priced=True)
        conn = get_db()
        conn.execute("UPDATE pr_items SET item_id=? WHERE pr_id=?", (cat_id, b2))
        conn.execute("UPDATE pr_requests SET status='received', vendor='Needle Co', received_at='2026-10-11 08:00:00', "
                     "created_at='2026-10-01 07:00:00' WHERE id=?", (a1,))
        conn.execute("UPDATE pr_items SET received_qty=5 WHERE pr_id=?", (a1,))
        line_a = conn.execute("SELECT id FROM pr_items WHERE pr_id=?", (a1,)).fetchone()["id"]
        conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, status, issued_at) "
                     "VALUES (?, 'PO-IL-1', 'Needle Co', 'issued', '2026-10-02 09:00:00')", (a1,))
        conn.execute("INSERT INTO pr_grn (grn_no, pr_id, seq, lines_json, accepted_qty, quarantined_qty, "
                     "received_by, created_at) VALUES ('GRN-IL-1', ?, 1, ?, 5, 0, 'il_keeper', "
                     "'2026-10-08 09:00:00')", (a1, json.dumps([{"item_id": line_a, "accepted": 5}])))
        conn.execute("UPDATE pr_requests SET status='po_issued', vendor='Needle Co', "
                     "created_at='2026-11-01 07:00:00' WHERE id=?", (b1,))
        conn.execute("UPDATE pr_requests SET status='closed', created_at='2026-09-01 07:00:00' WHERE id=?", (b2,))
        conn.commit()
        no = {r["id"]: r["pr_no"] for r in conn.execute(
            "SELECT id, pr_no FROM pr_requests WHERE id IN (?,?,?)", (a1, b1, b2)).fetchall()}

        h = IL.history(conn, "  SEWING needle dbx1 ")
        got = {r["pr_id"] for r in h["rows"]}
        ok("SQL: text key matches spacing/case variants AND the catalogue-linked line",
           got == {a1, b1, b2}, got)
        ra = next(r for r in h["rows"] if r["pr_id"] == a1)
        ok("SQL: PO no + lead time PO -> GRN (6 days)", ra["po_no"] == "PO-IL-1" and ra["lead_days"] == 6.0, ra)
        ok("SQL: catalogue code works as the key", {r["pr_id"] for r in IL.history(conn, "ndl-01")["rows"]} == got)
        ok("SQL: item_id key", {r["pr_id"] for r in IL.history(conn, cat_id)["rows"]} == got)
        g = IL.for_user(conn, {"username": "il_alice", "id": ids["il_alice"], "role": "normal_user"}, "sewing needle dbx1")
        ok("summary: times / open / lead", g["summary"]["times"] == 3 and g["summary"]["lead_avg"] == 6.0
           and [o["pr_id"] for o in g["summary"]["open"]] == [b1], g["summary"])
        ok("summary: requester gets no cross-request price", "last_price" not in g["summary"])
        mine = IL.my_items(conn, "il_alice")
        ok("my_items: alice's own line, last qty", len(mine) == 1 and mine[0]["qty"] == 5, mine)
        conn.close()

    def GET(who, url):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
        return cl.get(url)

    U = "/procurement/item-life?q=Sewing+Needle+DBx1"
    X = "/procurement/item-life.xlsx?q=Sewing+Needle+DBx1"

    def xl(who):
        import openpyxl
        r = GET(who, X)
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        return r.status_code, [[c for c in row] for row in wb.active.iter_rows(values_only=True)]

    bh = GET("il_buyer", U)
    b = bh.get_data(as_text=True)
    ok("buyer: page 200, every request number", bh.status_code == 200 and all(no[i] in b for i in no), bh.status_code)
    ok("buyer: sees the money", "98,765.00" in b)
    ok("buyer: sidebar entry lit", re.search(r'class="nav-item[^"]*active[^"]*"[^>]*data-navkey="proc_itemlife"', b))
    st, rows = xl("il_buyer")
    ok("buyer: Excel has the price column + value", st == 200 and "Unit price" in rows[0]
       and any(98765 in r for r in rows[1:]), rows[:2])

    kh = GET("il_keeper", U)
    k = kh.get_data(as_text=True)
    ok("keeper: page 200, no money", kh.status_code == 200 and not any(m in k for m in MONEY))
    st, rows = xl("il_keeper")
    flat = " ".join(str(c) for r in rows for c in r)
    ok("keeper: Excel without price column or value", st == 200 and "Unit price" not in rows[0]
       and not any(m in flat for m in MONEY), rows[0])
    ks = GET("il_keeper", "/procurement/api/item-seen?item=sewing+needle+dbx1")
    ok("keeper: no price in the form hint", "price" not in (ks.get_json() or {}) if ks.status_code == 200 else True)

    ah = GET("il_alice", U)
    a = ah.get_data(as_text=True)
    ok("requester: page 200 with her own request", ah.status_code == 200 and no[a1] in a)
    ok("requester: no other request number or requester name",
       no[b1] not in a and no[b2] not in a and "Person Bob" not in a and "il_bob" not in a)
    ok("requester: others' rows still show date/department/qty", "Cutting" in a and "<bdi>7 " in a)
    ok("requester: sees the price of her own request only",
       a.count("98,765.00") == 1, a.count("98,765.00"))
    st, rows = xl("il_alice")
    flat = " ".join(str(c) for r in rows for c in r)
    ok("requester: Excel masks others", st == 200 and no[a1] in flat and no[b1] not in flat
       and "Person Bob" not in flat and len(rows) == 4, rows)

    sj = GET("il_alice", "/procurement/api/item-seen?item=sewing+needle+dbx1").get_json()
    ok("hint: times, last, avg lead", sj["times"] == 3 and sj["lead_avg"] == 6.0 and sj["last"]["qty"] == 7, sj)
    ok("hint: open request without its number for a requester",
       sj["open"] == [{"pr_no": None, "status": "po_issued"}] and "price" not in sj, sj)
    bj = GET("il_buyer", "/procurement/api/item-seen?item=sewing+needle+dbx1").get_json()
    ok("hint: buyer sees the open PR no and the last price",
       bj["open"][0]["pr_no"] == no[b1] and bj.get("price") == 98765 and bj.get("supplier") == "Needle Co", bj)
    mj = GET("il_alice", "/procurement/api/my-items").get_json()
    ok("request again: alice's own items, no price",
       [i["description"] for i in mj["items"]] == ["Sewing Needle DBx1"] and "98765" not in json.dumps(mj), mj)
    ok("request again: bob gets his own lines",
       GET("il_bob", "/procurement/api/my-items").get_json()["items"] != [] )

    ch = GET("il_carla", U)
    c = ch.get_data(as_text=True)
    ok("Arabic: page renders RTL", ch.status_code == 200 and 'dir="rtl"' in c and 'data-i18n="proc.itemlife.title"' in c)

    nf = GET("il_alice", "/procurement/new").get_data(as_text=True)
    ok("new form: chips strip, line hint, tcAddLine",
       'id="againChips"' in nf and "li-seen" in nf and "window.tcAddLine" in nf and "/procurement/api/item-seen" in nf)
    dt = GET("il_alice", "/procurement/pr/%d" % a1).get_data(as_text=True)
    ok("detail: a History link per line", "/procurement/item-life?q=" in dt, "")

    res = GET("il_alice", "/search?q=item+history").get_json()["results"]
    ok("search: finds Item history", any(x["url"] == "/procurement/item-life" for x in res), res)
    res = GET("il_alice", "/search?q=" + "تاريخ الصنف").get_json()["results"]
    ok("search: in Arabic too", any(x["url"] == "/procurement/item-life" for x in res))

    lines = {}
    for lang in ("en", "ar", "tr"):
        raw = (REPO / ("app/static/i18n/%s.json" % lang)).read_bytes()
        txt = raw.decode("utf-8")
        lines[lang] = [i for i, l in enumerate(txt.split("\r\n")) if '"proc.itemlife.' in l]
        ok("%s.json: CRLF only, valid" % lang, raw.count(b"\n") == raw.count(b"\r\n") and json.loads(txt))
    ok("i18n keys on the same lines in en/ar/tr", lines["en"] == lines["ar"] == lines["tr"] and lines["en"])

    print("\nRESULT: " + ("ALL GREEN" if all(PASS) else "%d FAILED" % PASS.count(False)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

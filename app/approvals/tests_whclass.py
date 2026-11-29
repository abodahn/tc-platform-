# -*- coding: utf-8 -*-
"""Warehouse rungs: Item classification + Proposed safety stock per PR line.

    python -m app.approvals.tests_whclass

Throwaway SQLite. Drives the real Save-quantities POST as the warehouse rung,
then checks: both values persist, the requester sees them read-only, a bad
classification / negative number is refused (and nothing is written), a user
who is not on the warehouse rung cannot set them, the PR PDF and Excel carry
them, the 3-vs-6-month consumption hint, and the Arabic labels.
"""
import io
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="whclass_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                         # noqa: E402

from app import create_app                                  # noqa: E402

app = create_app()
app.config["WTF_CSRF_ENABLED"] = False
PASS, FAIL = [], []


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra else ""))


def main():
    from app.db import get_db
    from app.approvals import services as svc, pdf as P, xlsx as X

    def q(sql, *a, one=True):
        c = get_db()
        try:
            cur = c.execute(sql, a)
            if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
                c.commit()
                return cur.lastrowid
            return cur.fetchone() if one else cur.fetchall()
        finally:
            c.close()

    wh = q("SELECT id, username FROM users WHERE role IN ('storekeeper','warehouse_manager') "
           "AND is_active=1 ORDER BY id LIMIT 1")
    # A plain requester: holds no procurement approval permission at all.
    from app.security import user_has_permission
    req = next((dict(u) for u in q("SELECT * FROM users WHERE is_active=1 ORDER BY id", one=False)
                if user_has_permission(dict(u), "proc_view")
                and not any(user_has_permission(dict(u), p)
                            for p in ("proc_approve", "proc_admin"))), None)
    if not (wh and req):
        print("  SKIP  no warehouse user / plain requester on this database")
        return
    pr_id, _ = svc.create_pr({"title": "WH class", "department": "Maintenance"},
                             [{"item": "BEARING-6204", "qty": 4, "unit": "pcs",
                               "unit_price": 0}],
                             {"username": req["username"], "id": req["id"]}, priced=False)
    line = q("SELECT id FROM pr_items WHERE pr_id=?", pr_id)["id"]

    # Issues 1 and 4 months ago, 2 returned 20 days ago -> 3m = 5 - 2 = 3, 6m = 3 + 7 = 10.
    sid = q("INSERT INTO mnt_spare_parts (code, name, is_active) VALUES ('SP-FAKE-1','Fake',1)")
    q("UPDATE pr_items SET spare_id=? WHERE id=?", sid, line)
    now = datetime.now(timezone.utc)
    for typ, days, qty in (("issue", 30, -5), ("issue", 120, -7), ("issue", 300, -50),
                           ("return", 20, 2)):
        q("INSERT INTO mnt_stock_movements (type, spare_id, qty, created_at) VALUES "
          "(?,?,?,?)", typ, sid, qty, (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S"))

    def client(uid):
        g.pop("user", None)
        c = app.test_client()
        with c.session_transaction() as s:
            s["uid"] = uid
            s["ep"] = 0
        c.get("/procurement/pr/%d" % pr_id)
        with c.session_transaction() as s:
            tok = s.get("_csrf_token")
        get, post = c.get, c.post

        # main() runs inside one app context, so g.user would leak between clients.
        def _get(url, **kw):
            g.pop("user", None)
            return get(url, **kw)

        def _post(url, data=None, **kw):
            g.pop("user", None)
            return post(url, data=dict(data or {}, _csrf=tok), **kw)
        c.get, c.post = _get, _post
        return c

    print("\n--- 1. the warehouse rung saves both fields ----------------------")
    wc = client(wh["id"])
    page = wc.get("/procurement/pr/%d" % pr_id).get_data(as_text=True)
    ok("the WH panel offers the classification dropdown", "whitem_class_%d" % line in page)
    ok("and the safety stock box", "whsafety_stock_%d" % line in page)
    ok("with the consumption hint, returns netted off (local -> 3 months)",
       'class="wh-use"><span data-i18n="whc.cons_3m">' in page and "<b>3</b>" in page
       and "<b>10</b>" in page)
    r = wc.post("/procurement/pr/%d/warehouse" % pr_id,
                data={"whitem_class_%d" % line: "new_stock",
                      "whsafety_stock_%d" % line: "12.5"})
    ok("the form is accepted", r.status_code in (200, 302), r.status_code)
    row = q("SELECT item_class, safety_stock FROM pr_items WHERE id=?", line)
    ok("classification is stored as its key", row["item_class"] == "new_stock", row["item_class"])
    ok("safety stock is stored with its decimals", row["safety_stock"] == 12.5, row["safety_stock"])
    ev = q("SELECT detail FROM pr_events WHERE pr_id=? AND action='warehouse_revised' "
           "ORDER BY id DESC LIMIT 1", pr_id)
    ok("the edit is on the audit trail", ev and "item class" in ev["detail"]
       and "safety stock" in ev["detail"], ev and ev["detail"])
    nt = q("SELECT message FROM notifications WHERE message LIKE '%item class%' ORDER BY id DESC LIMIT 1")
    ok("the requester's notice names the class, not its key",
       nt and "New stock item" in nt["message"] and "new_stock" not in nt["message"], nt and nt["message"])

    print("\n--- 2. validation -------------------------------------------------")
    for data, why in (({"whitem_class_%d" % line: "bogus"}, "bad classification"),
                      ({"whsafety_stock_%d" % line: "-3"}, "negative safety stock"),
                      ({"whsafety_stock_%d" % line: "abc"}, "non-numeric safety stock"),
                      ({"whsafety_stock_%d" % line: "inf"}, "infinite safety stock")):
        wc.post("/procurement/pr/%d/warehouse" % pr_id,
                data=dict(data, **{"whstock_days_%d" % line: "77"}))
        row = q("SELECT item_class, safety_stock, stock_days FROM pr_items WHERE id=?", line)
        ok("%s is refused and nothing else is written" % why,
           row["item_class"] == "new_stock" and row["safety_stock"] == 12.5
           and row["stock_days"] != 77, dict(row))
    why = svc.warehouse_revise(pr_id, {}, {}, dict(q("SELECT * FROM users WHERE id=?", wh["id"])),
                               fields={line: {"item_class": "x"}})[1]
    ok("service says why", why == "bad_item_class", why)
    wc.post("/procurement/pr/%d/warehouse" % pr_id, data={"whitem_class_%d" % line: "",
                                                         "whsafety_stock_%d" % line: ""})
    row = q("SELECT item_class, safety_stock FROM pr_items WHERE id=?", line)
    ok("both are optional: blank clears them", row["item_class"] is None
       and row["safety_stock"] is None, dict(row))
    wc.post("/procurement/pr/%d/warehouse" % pr_id,
            data={"whitem_class_%d" % line: "stock", "whsafety_stock_%d" % line: "0"})
    row = q("SELECT item_class, safety_stock FROM pr_items WHERE id=?", line)
    ok("0 is a valid safety stock", row["item_class"] == "stock" and row["safety_stock"] == 0)

    print("\n--- 3. nobody else can set them; the requester sees them ---------")
    rc = client(req["id"])
    rc.post("/procurement/pr/%d/warehouse" % pr_id,
            data={"whitem_class_%d" % line: "non_stock", "whsafety_stock_%d" % line: "99"})
    row = q("SELECT item_class, safety_stock FROM pr_items WHERE id=?", line)
    ok("a non-warehouse user cannot change them", row["item_class"] == "stock"
       and row["safety_stock"] == 0, dict(row))
    page = rc.get("/procurement/pr/%d" % pr_id).get_data(as_text=True)
    ok("the requester sees the classification read-only",
       'data-i18n="whc.class.stock">Stock item</b>' in page)
    ok("and the safety stock", 'data-i18n="whc.safety">Proposed safety stock</span>:' in page)
    ok("but not the editable boxes", "whitem_class_%d" % line not in page)

    print("\n--- 4. PDF and Excel ----------------------------------------------")
    wc.post("/procurement/pr/%d/warehouse" % pr_id,
            data={"whitem_class_%d" % line: "non_stock", "whsafety_stock_%d" % line: "37"})
    b = svc.get_pr(pr_id)
    ok("PDF has the Safety stock column", any(c[1] == "Safety stock" for c in P._PR_COLS)
       and any(c[1] == "Safety stock" for c in P._PR_COLS_DISC))
    raw = P.pr_pdf(b)
    raw = raw if isinstance(raw, (bytes, bytearray)) else raw.getvalue()
    ok("the PR PDF still generates", raw[:4] == b"%PDF")
    try:
        from pypdf import PdfReader
        words = " ".join(pg.extract_text() or "" for pg in PdfReader(io.BytesIO(raw)).pages)
        ok("the Safety stock heading prints whole", "Safety" in words.split()
           and "stock" in words.split() and "Sa…" not in words)
        text = "".join(words.split())
        ok("PDF prints the classification (in Description) and safety stock",
           "Non-stockitem" in text and "37" in text)
    except ImportError:
        print("  note  pypdf not installed - PDF text not read back")
    xb = X.pr_xlsx(b)
    xb = xb if isinstance(xb, (bytes, bytearray)) else xb.getvalue()
    from openpyxl import load_workbook
    vals = [c.value for r in load_workbook(io.BytesIO(xb)).active.iter_rows() for c in r]
    ok("Excel has the two headings", "Item class" in vals and "Safety stock" in vals)
    ok("and the values", "Non-stock item" in vals and 37 in vals)

    print("\n--- 5. import -> 6-month window; Arabic -------------------------")
    q("UPDATE pr_requests SET order_type='export' WHERE id=?", pr_id)
    its = svc.attach_consumption(svc.get_pr(pr_id)["pr"], svc.get_pr(pr_id)["items"])
    ok("an import request uses the 6-month figure", its[0].get("cons_window") == 6
       and its[0]["cons_6m"] == 10 and its[0]["cons_3m"] == 3, its[0].get("cons_window"))
    ar = json.loads((REPO / "app/static/i18n/ar.json").read_text(encoding="utf-8"))
    tr = json.loads((REPO / "app/static/i18n/tr.json").read_text(encoding="utf-8"))
    keys = ("whc.class", "whc.class.stock", "whc.class.new_stock", "whc.class.non_stock",
            "whc.safety", "whc.cons", "whc.cons_3m", "whc.cons_6m", "whc.safety_hint")
    ok("Arabic labels present", all(ar.get(k) for k in keys)
       and ar["whc.class.non_stock"] == "صنف غير مخزني")
    ok("Turkish labels present", all(tr.get(k) for k in keys))


if __name__ == "__main__":
    with app.app_context():
        main()
    print("\n%d passed, %d failed" % (sum(PASS), len(PASS) - sum(PASS)))
    for f in FAIL:
        print("  FAILED: " + f)
    sys.exit(1 if FAIL else 0)

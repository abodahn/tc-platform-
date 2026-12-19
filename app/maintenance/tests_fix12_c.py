# -*- coding: utf-8 -*-
"""
Maintenance fix12 lane C (spare stock / part picker / approval refusals / numeric input) —
executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_fix12_c

  1. Stock adjust below the reserved quantity is refused (translated), stock untouched.
  2. The ticket part picker and /api/lookup/spares show AVAILABLE (stock - reserved).
  3. A second Approve on the same rung flashes a translated sentence, not 'already_decided';
     every refusal code of the approval / request services reaches the reader as words.
  4. Non-numeric / nan / inf / negative input on spare create / adjust / receive is refused
     (no 500, no corrupted row); a spare with stock_qty NULL renders its page.
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="fix12c_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"
config.Config.UPLOAD_DIR = TMP / "uploads"
config.Config.PUBLIC_URL = ""

from flask import g                                             # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from app.maintenance import services as svc                     # noqa: E402
from app.maintenance.messages import MESSAGES                   # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
ARABIC = re.compile(r"[؀-ۿ]")


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def q(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def one(sql, a=()):
    rows = q(sql, a)
    return rows[0] if rows else None


def x(sql, a=()):
    c = get_db()
    try:
        cur = c.execute(sql, a)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def mkuser(username, role, lang="en"):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,?,'2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role, lang))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
        s.pop("_flashes", None)
    return cl


def post(cl, url, data):
    return cl.post(url, data=dict(data, _csrf=cl.tok), content_type="multipart/form-data")


def flashes(cl):
    with cl.session_transaction() as s:
        return [m for _, m in s.pop("_flashes", [])]


def spare(code, stock, reserved=0):
    return x("INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,reserved_qty,reorder_level,"
             "avg_cost,criticality,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
             (code, "Part " + code, "other", "pcs", stock, reserved, 1, 10.0, "medium", now()))


def sp(sid):
    return one("SELECT * FROM mnt_spare_parts WHERE id=?", (sid,))


with app.app_context():
    STORE = mkuser("f12_store", "storekeeper", "ar")
    ADMIN = mkuser("f12_admin", "super_admin", "ar")
    TECH = mkuser("f12_tech", "maintenance_technician")
    store, admin = client(STORE), client(ADMIN)

    # 1 -- adjust below reserved -------------------------------------------------------
    print("1. stock adjust below reserved")
    S1 = spare("F12-RES", 5, reserved=3)
    ok, msg = svc.adjust_stock(S1, 2, "recount", STORE)
    ck("service refuses new stock 2 < reserved 3", not ok and msg.startswith("below_reserved"), msg)
    ck("stock untouched after refusal", sp(S1)["stock_qty"] == 5)
    post(store, f"/maintenance/spares/{S1}/adjust", {"new_qty": "1", "reason": "recount"})
    f = flashes(store)
    ck("route flashes an Arabic sentence naming the reserved qty",
       len(f) == 1 and ARABIC.search(f[0]) and "3" in f[0] and "below_reserved" not in f[0], f)
    ok, _ = svc.adjust_stock(S1, 3, "recount", STORE)
    ck("adjust down to exactly the reserved qty is allowed", ok and sp(S1)["stock_qty"] == 3)

    # race: an approval reserves 3 (guarded UPDATE) between adjust's read and its write
    import sqlite3
    SR = spare("F12-RACE", 5)
    raced = {}

    class _Racer:
        def __init__(self, conn):
            self._c = conn

        def __getattr__(self, name):
            return getattr(self._c, name)

        def execute(self, sql, *a):
            if sql.startswith("SELECT stock_qty, reserved_qty") and "tried" not in raced:
                raced["tried"] = True
                row = self._c.execute(sql, *a).fetchone()      # adjust has read stock 5 ...
                other = sqlite3.connect(str(config.Config.DB_PATH), timeout=0.2)
                try:
                    other.execute("UPDATE mnt_spare_parts SET reserved_qty=COALESCE(reserved_qty,0)+3 "
                                  "WHERE id=? AND COALESCE(stock_qty,0)-COALESCE(reserved_qty,0)>=3", (SR,))
                    other.commit()
                    raced["reserved"] = True
                except sqlite3.OperationalError:        # locked: adjust holds the row
                    raced["reserved"] = False
                finally:
                    other.close()
                return type("Cur", (), {"fetchone": lambda _s: row})()   # ... and acts on it
            return self._c.execute(sql, *a)

    _real_get_db = svc.get_db
    svc.get_db = lambda: _Racer(_real_get_db())
    try:
        svc.adjust_stock(SR, 1, "recount", STORE)
    finally:
        svc.get_db = _real_get_db
    r = sp(SR)
    ck("concurrent reservation cannot slip between adjust's read and write (available >= 0)",
       raced.get("tried") and (r["stock_qty"] or 0) - (r["reserved_qty"] or 0) >= 0,
       (raced, r["stock_qty"], r["reserved_qty"]))

    # 2 -- part picker shows available ---------------------------------------------------
    print("2. part picker shows available")
    S2 = spare("F12-AVL", 10, reserved=7)
    M = x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,is_active,"
          "created_at) VALUES ('F12-M','M','Lockstitch','Production','A','L1','medium','running',1,?)", (now(),))
    tid, err = svc.create_ticket({"machine_id": M, "machine_code": "F12-M", "description": "broken",
                                  "allow_duplicate": True}, TECH)
    svc.review_assign(tid, TECH["full_name"], None, None, None, ADMIN)
    svc.add_diagnosis(tid, {"fault_found": "worn", "spare_needed": True}, TECH)
    html = client(TECH).get(f"/maintenance/tickets/{tid}").get_data(as_text=True)
    opt = re.search(r"F12-AVL · Part F12-AVL \(([^)]*)\)", html)
    ck("ticket picker option shows available 3, not stock 10",
       opt and opt.group(1).split()[0] in ("3", "3.0"), opt and opt.group(1))
    js = client(TECH).get("/api/lookup/spares?q=F12-AVL").get_json() or {}
    row = [r for r in js.get("results", []) if r.get("label", "").startswith("F12-AVL")]
    ck("lookup API data.stock is available 3",
       row and float((row[0].get("data") or {}).get("stock")) == 3, row)

    # 3 -- double-tap approve --------------------------------------------------------------
    print("3. approval refusals translated")
    S3 = spare("F12-APP", 50)
    rid, err = svc.create_request(tid, [{"spare_id": S3, "qty": 1}], "need", "normal", TECH)
    aid = (one("SELECT id FROM mnt_approvals WHERE request_id=? ORDER BY level, id", (rid,)) or {"id": None})["id"]
    ck("request has an approval rung", rid and aid, (rid, err))
    post(admin, f"/maintenance/approvals/{aid}/decide", {"decision": "approve", "comment": "ok"})
    flashes(admin)
    post(admin, f"/maintenance/approvals/{aid}/decide", {"decision": "approve", "comment": "ok"})
    f = flashes(admin)
    ck("second approve: Arabic sentence, no raw 'already_decided'",
       len(f) == 1 and ARABIC.search(f[0]) and "already_decided" not in f[0], f)
    post(admin, "/maintenance/approvals/999999/decide", {"decision": "approve"})
    f = flashes(admin)
    ck("unknown approval: translated, no raw 'not_found'", f and ARABIC.search(f[0]) and "not_found" not in f[0], f)

    # every refusal code these services return is either an i18n key or a translated sentence
    import json
    from app.routes import maintenance as rm
    root = Path(__file__).resolve().parents[2]
    en = json.loads((root / "app/static/i18n/en.json").read_text(encoding="utf-8"))
    src = "".join((root / "app/maintenance" / n).read_text(encoding="utf-8")
                  for n in ("services.py", "parts_flow.py"))
    codes = set(re.findall(r'return (?:False|None), f?"([a-z0-9_.]+)', src)) | {"error", "bad_number"}
    raw = sorted(c for c in codes if c not in en and c not in rm._REFUSALS)
    flow = {"already_decided", "not_found", "spare_not_found", "invalid_qty", "bad_ticket_id",
            "error", "bad_number", "below_reserved"}
    ck("every approval/request/stock refusal code has words", flow <= set(rm._REFUSALS), flow - set(rm._REFUSALS))
    ck("every _REFUSALS sentence has ar + tr in messages.py",
       all(MESSAGES.get(t, {}).get("ar") and MESSAGES.get(t, {}).get("tr") for t in rm._REFUSALS.values()))
    print("     (codes outside this lane still raw: %s)" % ", ".join(raw))
    for key, val, code in (("response_sla_hours", "abc", "not_a_number"),
                           ("response_sla_hours", "-5", "out_of_range"),
                           ("no_such_knob", "1", "unknown_setting")):
        post(admin, "/maintenance/workflow/setting", {"key": key, "value": val})
        f = flashes(admin)
        ck(f"workflow setting {key}={val!r}: Arabic sentence, no raw {code!r}",
           len(f) == 1 and ARABIC.search(f[0]) and code not in f[0], f)

    # 4 -- numeric input ---------------------------------------------------------------------
    print("4. numeric validation")
    S4 = spare("F12-NUM", 4)
    for bad in ("abc", "nan", "inf", "-1"):
        r = post(store, f"/maintenance/spares/{S4}/adjust", {"new_qty": bad, "reason": "x"})
        f = flashes(store)
        ck(f"adjust new_qty={bad!r}: no 500, refused in Arabic, stock kept",
           r.status_code == 302 and f and ARABIC.search(f[0]) and sp(S4)["stock_qty"] == 4, (r.status_code, f))
    for qty, price in (("nan", ""), ("inf", ""), ("2", "-5"), ("2", "abc"), ("2", "nan")):
        r = post(store, f"/maintenance/spares/{S4}/receive", {"qty": qty, "price": price})
        f = flashes(store)
        ck(f"receive qty={qty!r} price={price!r}: refused, stock kept",
           r.status_code == 302 and f and sp(S4)["stock_qty"] == 4, (r.status_code, f, sp(S4)["stock_qty"]))
    ok, _ = svc.receive_stock(S4, 2, "", STORE)
    ck("receive with blank price still works", ok and sp(S4)["stock_qty"] == 6)
    for field, bad in (("min_level", "abc"), ("reorder_level", "-1"), ("avg_cost", "nan"),
                       ("max_level", "inf"), ("stock_qty", "x")):
        code = "F12-C-" + field
        r = post(store, "/maintenance/spares", {"code": code, "name": "n", field: bad})
        f = flashes(store)
        ck(f"create {field}={bad!r}: no 500, refused, no row",
           r.status_code == 302 and f and ARABIC.search(f[0])
           and not one("SELECT id FROM mnt_spare_parts WHERE code=?", (code,)), (r.status_code, f))
    post(store, "/maintenance/spares", {"code": "F12-C-OK", "name": "n", "reorder_level": "2", "stock_qty": "3"})
    row = one("SELECT * FROM mnt_spare_parts WHERE code='F12-C-OK'")
    ck("valid create still works", row and row["reorder_level"] == 2 and row["stock_qty"] == 3)
    SN = x("INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,reorder_level,is_active,created_at) "
           "VALUES ('F12-NULL','Null','other','pcs',NULL,NULL,1,?)", (now(),))
    r = store.get(f"/maintenance/spares/{SN}")
    ck("spare with stock_qty NULL: profile renders", r.status_code == 200, r.status_code)
    ck("spare list renders with a NULL row", store.get("/maintenance/spares").status_code == 200)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

# -*- coding: utf-8 -*-
"""Demo-data removal (app/maintenance/demo_data.py) on a throwaway database.

Run:  python -m app.maintenance.tests_demo_data

  1. only the super admin sees the panel / may post; DELETE must be typed
  2. seeded machines, spares, tickets, PM plans go; a real machine + its ticket stay
  3. a demo ticket that used REAL stock is kept and its demo machine only hidden
  4. the seed never comes back on the next boot (demo_removed)
"""
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mntdemo_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from flask import g                                             # noqa: E402
from werkzeug.security import generate_password_hash            # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
app.config["TESTING"] = True
FAIL = []


def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        FAIL.append(name)


def user(name, role):
    c = get_db()
    c.execute("INSERT INTO users (username,password_hash,full_name,role,is_active,lang_pref,created_at) "
              "VALUES (?,?,?,?,1,'en','2026-01-01')", (name, generate_password_hash("x"), name, role))
    c.commit()
    c.close()


def login(name):
    c = get_db()
    uid = c.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()["id"]
    c.close()
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = uid
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        tok = s.get("_csrf_token")
    return cl, tok


with app.app_context():
    user("root1", "super_admin")
    user("mgr1", "maintenance_manager")
    c = get_db()
    # a real machine with a real ticket and a real spare used on a demo ticket
    c.execute("INSERT INTO mnt_machines (code,name,serial,status,is_active,created_at) "
              "VALUES ('REAL-1','Real','X1','running',1,'2026-01-01')")
    rm = c.execute("SELECT id FROM mnt_machines WHERE code='REAL-1'").fetchone()["id"]
    c.execute("INSERT INTO mnt_tickets (ticket_no,machine_id,machine_code,description,status,created_at) "
              "VALUES ('MNT-2026-900001',?,'REAL-1','real fault','submitted','2026-01-01')", (rm,))
    c.execute("INSERT INTO mnt_spare_parts (code,name,stock_qty,is_active,created_at) "
              "VALUES ('REAL-SP','Real part',5,1,'2026-01-01')")
    rs = c.execute("SELECT id FROM mnt_spare_parts WHERE code='REAL-SP'").fetchone()["id"]
    m5 = c.execute("SELECT id FROM mnt_machines WHERE code='M-005'").fetchone()["id"]
    c.execute("INSERT INTO mnt_tickets (ticket_no,machine_id,machine_code,description,status,created_at) "
              "VALUES ('MNT-2026-900002',?,'M-005','trial on demo machine','closed','2026-01-01')", (m5,))
    t5 = c.execute("SELECT id FROM mnt_tickets WHERE ticket_no='MNT-2026-900002'").fetchone()["id"]
    c.execute("INSERT INTO mnt_stock_movements (movement_no,type,spare_id,qty,ticket_id,created_at) "
              "VALUES ('STK-X','issue',?,1,?,'2026-01-01')", (rs, t5))
    c.commit()
    c.close()

mgr, mtok = login("mgr1")
check("manager does not see the panel", b"remove-demo" not in mgr.get("/maintenance/settings").data)
check("manager may not post", mgr.post("/maintenance/settings/remove-demo",
                                       data={"_csrf": mtok, "confirm": "DELETE"}).status_code == 403)
root, tok = login("root1")
page = root.get("/maintenance/settings").data.decode()
check("super admin sees the panel with M-001", "remove-demo" in page and "M-001" in page)
root.post("/maintenance/settings/remove-demo", data={"_csrf": tok, "confirm": "nope"})
with app.app_context():
    c = get_db()
    check("wrong word deletes nothing", c.execute("SELECT COUNT(*) n FROM mnt_machines").fetchone()["n"] == 6)
    c.close()
root.post("/maintenance/settings/remove-demo", data={"_csrf": tok, "confirm": "DELETE"})
with app.app_context():
    c = get_db()
    codes = {r["code"]: r["is_active"] for r in c.execute("SELECT code,is_active FROM mnt_machines").fetchall()}
    check("demo machines gone, M-005 only hidden, real kept", codes == {"REAL-1": 1, "M-005": 0})
    check("demo spares gone, real spare kept",
          [r["code"] for r in c.execute("SELECT code FROM mnt_spare_parts").fetchall()] == ["REAL-SP"])
    tn = sorted(r["ticket_no"] for r in c.execute("SELECT ticket_no FROM mnt_tickets").fetchall())
    check("seed tickets gone; real + real-stock ticket kept", tn == ["MNT-2026-900001", "MNT-2026-900002"])
    check("real stock movement kept", c.execute("SELECT COUNT(*) n FROM mnt_stock_movements WHERE spare_id=?",
                                                (rs,)).fetchone()["n"] == 1)
    check("PM plans gone or switched off", c.execute("SELECT COUNT(*) n FROM mnt_pm_plans WHERE active=1").fetchone()["n"] == 0)
    check("audited", c.execute("SELECT COUNT(*) n FROM mnt_audit WHERE action='demo_removed'").fetchone()["n"] == 1)
    c.execute("DELETE FROM mnt_tickets")
    c.execute("DELETE FROM mnt_stock_movements")
    c.execute("DELETE FROM mnt_machines")
    c.commit()
    from app.maintenance import schema
    schema.create_and_seed(c)
    check("seed does not come back", c.execute("SELECT COUNT(*) n FROM mnt_machines").fetchone()["n"] == 0)
    c.close()
page = root.get("/maintenance/settings").data.decode()
check("page says nothing left", "mtd.none" in page)

print("DONE", "FAILED: %s" % FAIL if FAIL else "all passed")
sys.exit(1 if FAIL else 0)

# -*- coding: utf-8 -*-
"""
Fix 12 lane B - executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_fix12_B

  1. The public sticker page (/maintenance/q/<token>) works for signed-in staff with no
     maintenance role (itsm_user, normal_user, purchasing): page, report saved with their
     name as requester; no other maintenance page opens for them.
  2. Global search: a full / prefix ticket number (or work-order number) finds the right
     ticket first, even when it is older than the newest few hundred; LIKE is escaped.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="fix12b_"))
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
from app.maintenance import machine_screen as ms                # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"
ROOT = Path(__file__).resolve().parents[2]


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime(TS)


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


def mkuser(username, role):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,'en','2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def machine(code, name="Test", line="L9", area="Hall Q"):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
             (code, name, "Lockstitch", "Production", area, line, "medium", "running", ago(0)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def anon(ip):
    cl = app.test_client()
    cl.ip = ip
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def post(cl, url, data, files=None, headers=None):
    d = dict(data, _csrf=cl.tok)
    if files:
        d.update(files)
    return cl.post(url, data=d, content_type="multipart/form-data", headers=headers or {},
                   environ_base={"REMOTE_ADDR": getattr(cl, "ip", "127.0.0.1")})


def photo(name="p.jpg"):
    return (io.BytesIO(b"\xff\xd8\xff\xe0fake-jpeg"), name)


def bells(username, like="%"):
    return one("SELECT COUNT(*) n FROM notifications WHERE target_user=? AND title LIKE ?", (username, like))["n"]


def fc(code):
    return one("SELECT id FROM mnt_fault_codes WHERE code=?", (code,))["id"]


def done(r):
    m_ = re.search(r"done=([a-z]+)", r.headers.get("Location", ""))
    return m_.group(1) if m_ else None



def make_ticket(no, wo=None, desc="belt slipping"):
    return x("INSERT INTO mnt_tickets (ticket_no, work_order_no, machine_code, description, status, "
             "is_active, created_at) VALUES (?,?,?,?,'closed',1,?)", (no, wo, "S-1", desc, ago(60)))


with app.app_context():
    print("\n(1) sticker page for signed-in staff with no maintenance role")
    MGR = mkuser("b_mgr", "maintenance_manager")
    ITSM = mkuser("b_itsm", "itsm_user")
    NORM = mkuser("b_norm", "normal_user")
    BUY = mkuser("b_buy", "purchasing_manager")
    for i, u in enumerate((ITSM, NORM, BUY)):
        mid = machine("FB-%03d" % i)
        c = get_db()
        try:
            tok = ms.ensure_qr_token(c, mid)
        finally:
            c.close()
        cl = client(u)
        cl.ip = "10.9.0.%d" % (i + 1)
        r = cl.get("/maintenance/q/%s?lang=en" % tok)
        ck(u["role"] + ": GET sticker page -> 200 (not a redirect)", r.status_code == 200,
           (r.status_code, r.headers.get("Location")))
        with cl.session_transaction() as s:
            cl.tok = s.get("_csrf_token")
        r = post(cl, "/maintenance/q/%s/report" % tok, {"fault_code_id": fc("sew_thread"), "stopped": "1",
                                                        "lang": "en"})
        ck(u["role"] + ": POST report -> back to the sticker page, done=new",
           done(r) == "new", (r.status_code, r.headers.get("Location")))
        t = one("SELECT requester FROM mnt_tickets WHERE machine_id=?", (mid,))
        ck(u["role"] + ": ticket saved, requester = their name", t and t["requester"] == "QR: " + u["full_name"],
           t and dict(t))
        ck(u["role"] + ": still no other maintenance page",
           cl.get("/maintenance/floor").status_code in (302, 403)
           and cl.get("/maintenance/tickets").status_code in (302, 403))
    # a typed name still wins over the signed-in name
    mid = machine("FB-009")
    c = get_db()
    try:
        tok = ms.ensure_qr_token(c, mid)
    finally:
        c.close()
    cl = client(NORM)
    cl.ip = "10.9.0.9"
    cl.get("/maintenance/q/%s" % tok)
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    post(cl, "/maintenance/q/%s/report" % tok, {"fault_code_id": fc("sew_thread"), "reporter": "Mona"})
    t = one("SELECT requester FROM mnt_tickets WHERE machine_id=?", (mid,))
    ck("typed reporter name kept", t and t["requester"] == "QR: Mona", t and dict(t))
    ck("anonymous still works", anon("10.9.1.1").get("/maintenance/q/%s" % tok).status_code == 200)
    ck("signed-in, no maintenance role: no dead-end staff / sign-in link",
       b"/login" not in cl.get("/maintenance/q/%s" % tok).data)
    ck("anonymous: staff / sign-in link still shown", b"/login" in anon("10.9.1.2").get("/maintenance/q/%s" % tok).data)
    # an account that must still change its starting password can use the sticker too
    PW = mkuser("b_pw", "normal_user")
    x("UPDATE users SET must_change_password=1 WHERE id=?", (PW["id"],))
    mid = machine("FB-010")
    c = get_db()
    try:
        tok = ms.ensure_qr_token(c, mid)
    finally:
        c.close()
    cl = client(PW)
    cl.ip = "10.9.0.10"
    r = cl.get("/maintenance/q/%s" % tok)
    ck("must_change_password: GET sticker page -> 200", r.status_code == 200, (r.status_code, r.headers.get("Location")))
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    r = post(cl, "/maintenance/q/%s/report" % tok, {"fault_code_id": fc("sew_thread"), "stopped": "1"})
    ck("must_change_password: POST report saved", done(r) == "new" and one(
        "SELECT id FROM mnt_tickets WHERE machine_id=?", (mid,)), (r.status_code, r.headers.get("Location")))
    ck("must_change_password: other pages still go to the profile",
       cl.get("/maintenance/floor", headers={"Accept": "text/html"}).headers.get("Location", "").endswith("/profile"))

    print("\n(2) global search finds any ticket by number")
    target = make_ticket("MNT-2026-001100", wo="WO-777123")
    for n in range(1101, 1140):                 # 39 newer, near-identical numbers
        make_ticket("MNT-2026-%06d" % n)
    cm = client(MGR)

    def hits(qs):
        return (cm.get("/search?q=" + qs).get_json() or {}).get("results", [])

    res = hits("MNT-2026-001100")
    tick = [h for h in res if h["type"] == "ticket"]
    ck("exact ticket number: the right ticket comes first",
       tick and tick[0]["url"].endswith("/tickets/%d" % target), [h["name"] for h in tick[:3]])
    ck("exact ticket number: not flooded with the newest tickets", len(tick) == 1, len(tick))
    x("UPDATE mnt_tickets SET created_at=? WHERE id=?", (ago(9999), target))
    for n in range(1140, 1400):                 # 260 newer tickets: the old one is outside any 'newest N'
        make_ticket("MNT-2026-%06d" % n, desc="other")
    res = [h for h in hits("mnt-2026-001100") if h["type"] == "ticket"]
    ck("old ticket (300 newer) still found, lower-case query", res and res[0]["url"].endswith("/tickets/%d" % target),
       [h["name"] for h in res[:3]])
    res = [h for h in hits("WO-777123") if h["type"] == "ticket"]
    ck("work-order number finds the ticket", res and res[0]["url"].endswith("/tickets/%d" % target), res[:2])
    res = [h for h in hits("MNT-2026-0011") if h["type"] == "ticket"]
    ck("prefix match returns a capped list", 0 < len(res) <= 25, len(res))
    ck("LIKE wildcards are escaped ('%' finds nothing)", not [h for h in hits("%25") if h["type"] == "ticket"])
    ck("description words still searchable", [h for h in hits("belt slipping") if h["type"] == "ticket"])
    for n in range(30):
        machine("MX-%03d" % n, "Juki")
    res = hits("m")
    ck("short letter query ('m'): machines are not pushed out by ticket prefix hits",
       sum(h["type"] == "machine" for h in res) >= 10, [h["type"] for h in res])
    res = hits("MNT-2026-001100")
    ck("exact number still ahead of machines", res and [h["type"] for h in res if h["type"] != "module"][0] == "ticket",
       [h["type"] for h in res])
    cn = client(NORM)
    ck("no maint_view -> no tickets in search",
       not [h for h in (cn.get("/search?q=MNT-2026-001100").get_json() or {}).get("results", []) if h["type"] == "ticket"])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
print(f"PASS {len(PASS)} FAIL {len(FAIL)}")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

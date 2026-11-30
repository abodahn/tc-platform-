# -*- coding: utf-8 -*-
"""
Public fault report from the machine's QR sticker (no sign-in) — executable proof,
throwaway database.

Run:  python -m app.maintenance.tests_public_qr

  1. ensure_qr_token makes one secret token and keeps it; the QR encodes /maintenance/q/<token>.
  2. bad / malformed token -> 404; anonymous GET -> the Arabic 3-tap page.
  3. anonymous report -> a ticket through report_fault (requester 'QR: <name>', source QR,
     no user id), managers notified exactly like a signed-in report.
  4. open ticket -> no duplicate, a 'reported again from QR' comment; the page shows the stage.
  5. throttle: 1 per machine per 2 min, 5 per IP per 10 min.
  6. CSRF required; setting OFF -> 'ask your supervisor' + login, no ticket; admin toggle.
  7. no technician name / cost / history on the public page; XSS in the name escaped.
  8. signed-in user -> redirected to /maintenance/m/<code>; new sticker code kills the old URL.
  9. labels: sticker line, admin-only toggle; every new mf.* key in en/ar/tr, files CRLF.
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="pubqr_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                             # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from app.maintenance import machine_screen as ms                # noqa: E402

app = create_app()
# one outer app context below: drop the per-request user cache so clients do not share it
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


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
             (code, "Test " + code, "Lockstitch", "Production", "Hall Q", "L9", "medium", "running", ago(0)))


def token(mid):
    c = get_db()
    try:
        return ms.ensure_qr_token(c, mid)
    finally:
        c.close()


def fc(code):
    return one("SELECT id FROM mnt_fault_codes WHERE code=?", (code,))["id"]


def anon(ip="10.0.0.1"):
    cl = app.test_client()
    cl.ip = ip
    cl.get("/maintenance/floor")                       # any request mints the CSRF token
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def report(cl, tok, data, csrf=True):
    d = dict(data)
    if csrf:
        d["_csrf"] = cl.tok
    return cl.post("/maintenance/q/%s/report" % tok, data=d, environ_base={"REMOTE_ADDR": getattr(cl, "ip", "127.0.0.1")})


def done(r):
    m_ = re.search(r"done=([a-z]+)", r.headers.get("Location", ""))
    return m_.group(1) if m_ else None


def tickets(mid):
    return q("SELECT * FROM mnt_tickets WHERE machine_id=? ORDER BY id", (mid,))


def free_throttle():
    x("UPDATE mnt_audit SET created_at=? WHERE action='qr_report'", (ago(60),))


with app.app_context():
    MGR = mkuser("pq_mgr", "maintenance_manager")
    TECH = mkuser("pq_tech", "maintenance_technician")
    VIEWER = mkuser("pq_viewer", "finance_user")
    ADMIN = {"id": 1}

    print("\n(1) token + QR")
    M1 = machine("PQ-001")
    t1 = token(M1)
    ck("ensure_qr_token makes a secret token", t1 and len(t1) >= 12 and "PQ" not in t1, t1)
    ck("ensure_qr_token keeps it", token(M1) == t1)
    ck("token is not the guessable qr_token",
       one("SELECT qr_token FROM mnt_machines WHERE id=?", (M1,))["qr_token"] != t1)
    try:
        import qrcode
        seen, _orig = [], qrcode.make
        qrcode.make = lambda data, **k: (seen.append(data), _orig(data, **k))[1]
        try:
            client(VIEWER).get("/maintenance/qr/machine/%d.png" % M1)
        finally:
            qrcode.make = _orig
        ck("QR encodes /maintenance/q/<token>", seen and seen[-1].endswith("/maintenance/q/" + t1), seen[-1:])
    except ImportError:
        ck("qrcode installed (QR check skipped)", True)

    print("\n(2) public page")
    A = anon()
    ck("unknown token -> 404", A.get("/maintenance/q/AAAAAAAAAAAA").status_code == 404)
    ck("malformed token -> 404", A.get("/maintenance/q/x").status_code == 404)
    ck("POST to unknown token -> 404",
       report(A, "AAAAAAAAAAAA", {"fault_code_id": fc("sew_needle"), "stopped": "1"}).status_code == 404)
    r = A.get("/maintenance/q/" + t1)
    b = r.get_data(as_text=True)
    ck("anonymous GET 200, Arabic RTL by default", r.status_code == 200 and 'dir="rtl"' in b and 'lang="ar"' in b,
       r.status_code)
    ck("page shows the machine code + group tiles + name field",
       "PQ-001" in b and "data-group=" in b and 'name="reporter"' in b and 'maxlength="60"' in b)
    ck("no sidebar (standalone page)", "sidebar" not in b)
    ck("?lang=en switches language", 'dir="ltr"' in A.get("/maintenance/q/%s?lang=en" % t1).get_data(as_text=True))

    print("\n(3) anonymous report -> ticket, managers notified")
    n_before = one("SELECT COUNT(*) n FROM notifications WHERE target_user=?", (MGR["username"],))["n"]
    r = report(A, t1, {"fault_code_id": fc("sew_needle"), "stopped": "1", "reporter": "Worker 7", "note": "loud", "lang": "ar"})
    T = tickets(M1)
    ck("report -> redirect done=new", r.status_code == 302 and done(r) == "new", (r.status_code, r.headers.get("Location")))
    ck("one ticket created", len(T) == 1, len(T))
    t = T[-1]
    ck("ticket: fault code, stopped, submitted", t["fault_code_id"] == fc("sew_needle") and t["production_stopped"] == 1
       and t["status"] == "submitted", dict(t))
    ck("ticket: requester 'QR: Worker 7', source QR, no user id",
       t["requester"] == "QR: Worker 7" and t["remarks"] == "source: QR" and t["requester_user_id"] is None, dict(t))
    ck("ticket: note kept in description", "loud" in (t["description"] or ""))
    ck("machine marked stopped", one("SELECT status FROM mnt_machines WHERE id=?", (M1,))["status"] == "stopped")
    n_after = q("SELECT title, link FROM notifications WHERE target_user=? ORDER BY id", (MGR["username"],))
    ck("maintenance manager notified (bell) with the ticket link",
       len(n_after) > n_before and any(n["link"] == "/maintenance/tickets/%d" % t["id"] for n in n_after), n_after[-2:])
    # the same notice a signed-in report produces
    M0 = machine("PQ-000")
    t0, _ = ms.report_fault(M0, fc("sew_needle"), True, "", None, dict(MGR, lang_pref="en"))
    titles = {n["title"] for n in q("SELECT title, link FROM notifications WHERE link IN (?,?)",
                                    ("/maintenance/tickets/%d" % t0, "/maintenance/tickets/%d" % t["id"]))}
    ck("same notice title as a signed-in report", len(titles) == 1, titles)
    ck("audit: ticket_create by qr_public with the IP",
       one("SELECT 1 FROM mnt_audit WHERE action='ticket_create' AND entity_id=? AND username='qr_public' AND ip=?",
           (t["id"], "10.0.0.1")) is not None)

    print("\n(4) duplicate suppression + stage")
    b = A.get("/maintenance/q/%s?lang=en" % t1).get_data(as_text=True)
    ck("open ticket: stage shown, no wizard", 'aria-current="step"' in b and "data-group=" not in b)
    free_throttle()
    r = report(A, t1, {"fault_code_id": fc("mech_belt"), "stopped": "0", "reporter": "Worker 8"})
    ck("second report -> done=again, still ONE ticket", done(r) == "again" and len(tickets(M1)) == 1,
       (done(r), len(tickets(M1))))
    cm = q("SELECT body, username FROM mnt_comments WHERE ticket_id=?", (t["id"],))
    ck("comment 'reported again from QR' added", any(c["body"].startswith("reported again from QR")
                                                     and "Worker 8" in c["body"] for c in cm), [dict(c) for c in cm])
    free_throttle()
    r = report(A, t1, {})
    ck("'tell them again' (no fault code) on an open ticket -> again", done(r) == "again", done(r))

    print("\n(5) throttle")
    r = report(A, t1, {})
    ck("same machine within 2 min -> wait, no comment", done(r) == "wait"
       and len(q("SELECT 1 FROM mnt_comments WHERE ticket_id=?", (t["id"],))) == len(cm) + 1, done(r))
    free_throttle()
    B = anon("10.0.0.99")
    res = []
    for i in range(6):
        mid = machine("PQ-1%02d" % i)
        res.append(done(report(B, token(mid), {"fault_code_id": fc("elec_power"), "stopped": "0"})))
    ck("5 per IP per 10 min, the 6th -> busy", res == ["new"] * 5 + ["busy"], res)
    ck("the busy one made no ticket", not tickets(mid))
    r = report(anon("10.0.0.7"), token(mid), {"fault_code_id": fc("elec_power"), "stopped": "0"})
    ck("another IP still can", done(r) == "new", done(r))

    print("\n(6) CSRF + setting")
    M2 = machine("PQ-002")
    t2 = token(M2)
    r = report(A, t2, {"fault_code_id": fc("sew_needle"), "stopped": "1"}, csrf=False)
    ck("no CSRF token -> refused, no ticket", r.status_code in (302, 400) and not tickets(M2)
       and "/q/" not in r.headers.get("Location", ""), r.status_code)
    r = A.post("/maintenance/q/%s/report" % t2, data={"_csrf": "wrong", "fault_code_id": fc("sew_needle")},
               headers={"Accept": "application/json"})
    ck("wrong CSRF token (fetch) -> 400", r.status_code == 400 and not tickets(M2), r.status_code)
    x("UPDATE mnt_settings SET value='0' WHERE key='public_qr_report'")
    b = A.get("/maintenance/q/" + t2).get_data(as_text=True)
    ck("setting OFF: 'ask your supervisor' + login redirect, no wizard",
       "/login" in b and 'http-equiv="refresh"' in b and "data-group=" not in b and "المشرف" in b)
    r = report(A, t2, {"fault_code_id": fc("sew_needle"), "stopped": "1"})
    ck("setting OFF: POST makes no ticket", done(r) == "off" and not tickets(M2), done(r))
    cv0 = client(VIEWER)
    r = cv0.post("/maintenance/labels/public-qr", data={"on": "1", "_csrf": cv0.tok})
    ck("non-admin cannot switch it", r.status_code in (302, 400, 403)
       and one("SELECT value FROM mnt_settings WHERE key='public_qr_report'")["value"] == "0")
    ca = client(ADMIN)
    ca.post("/maintenance/labels/public-qr", data={"on": "1", "_csrf": ca.tok})
    ck("admin switches it back ON", one("SELECT value FROM mnt_settings WHERE key='public_qr_report'")["value"] == "1")
    ck("default row exists (seeded ON at boot)", one("SELECT 1 FROM mnt_settings WHERE key='public_qr_report'"))

    print("\n(7) nothing private on the public page; XSS escaped")
    M3 = machine("PQ-003")
    t3 = token(M3)
    old, _ = ms.report_fault(M3, fc("sew_thread"), False, "", None, dict(MGR, lang_pref="en"))
    x("UPDATE mnt_tickets SET status='closed', closed_at=?, cost=4321.5 WHERE id=?", (ago(0), old))
    free_throttle()
    xss = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'
    report(A, t3, {"fault_code_id": fc("sew_needle"), "stopped": "1", "reporter": xss})
    tx_ = tickets(M3)[-1]
    ok, err = ms.start_work(tx_["id"], TECH)
    x("UPDATE mnt_tickets SET cost=9876.5, assigned_to='Hidden Tech Name' WHERE id=?", (tx_["id"],))
    b = A.get("/maintenance/q/" + t3).get_data(as_text=True)
    ck("stage = technician working", ok and re.search(r'class="now" aria-current="step">[^<]+</li>', b)
       and "🔧" in b, err)
    leaks = [s for s in ("Hidden Tech Name", TECH["full_name"], TECH["username"], "4321", "9876",
                         MGR["full_name"], tx_["ticket_no"], one("SELECT ticket_no FROM mnt_tickets WHERE id=?",
                                                                  (old,))["ticket_no"], "<script>alert")
             if s and s in b]
    ck("no technician name, cost, ticket no. or history on the public page", not leaks, leaks)
    ck("reporter stored at most 60 chars with the QR prefix",
       tx_["requester"].startswith("QR: <script>") and len(tx_["requester"]) <= 64, tx_["requester"])
    page = client(MGR).get("/maintenance/tickets/%d" % tx_["id"]).get_data(as_text=True)
    ck("XSS name is escaped on the ticket page", "<script>alert(1)" not in page and "&lt;script&gt;" in page)

    print("\n(8) signed-in redirect, new sticker code")
    r = client(VIEWER).get("/maintenance/q/" + t1)
    ck("signed-in user -> /maintenance/m/<code>", r.status_code == 302
       and r.headers["Location"].endswith("/maintenance/m/PQ-001"), r.headers.get("Location"))
    r = A.get("/maintenance/m/PQ-001")
    ck("old /m/<code> stays login-only", r.status_code == 302 and "/login" in r.headers["Location"])
    cv = client(VIEWER)
    ck("viewer cannot make a new sticker code",
       cv.post("/maintenance/labels/%d/new-code" % M1, data={"_csrf": cv.tok}).status_code == 403)
    cmg = client(MGR)
    r = cmg.post("/maintenance/labels/%d/new-code" % M1, data={"_csrf": cmg.tok})
    new = one("SELECT report_token FROM mnt_machines WHERE id=?", (M1,))["report_token"]
    ck("manager makes a new sticker code -> labels for that machine", r.status_code == 302
       and "q=PQ-001" in r.headers["Location"] and new and new != t1, r.headers.get("Location"))
    ck("old sticker URL -> 404, new one works", A.get("/maintenance/q/" + t1).status_code == 404
       and A.get("/maintenance/q/" + new).status_code == 200)
    ck("rotation audited", one("SELECT 1 FROM mnt_audit WHERE action='qr_token_rotate' AND entity_id=?", (M1,)))

    print("\n(9) labels + i18n")
    lb = cmg.get("/maintenance/labels?q=PQ-001").get_data(as_text=True)
    ck("sticker line + new-code button, QR cache-busted by token",
       "عطل؟ صوّر الكود" in lb and "Fault? Scan me" in lb and "/new-code" in lb and "t=" + new[:6] in lb)
    ck("public-report switch shown to admins only",
       "/labels/public-qr" in client(ADMIN).get("/maintenance/labels").get_data(as_text=True)
       and "/labels/public-qr" not in cv.get("/maintenance/labels").get_data(as_text=True))

import json  # noqa: E402
I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
used = set()
for p in ("templates/maintenance/public_report.html", "templates/maintenance/labels.html",
          "routes/maintenance_machine.py"):
    used |= set(re.findall(r"\bmf\.[a-z_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
need = {k for k in used if not k.endswith("_")} | {"mf.pub_done_" + d for d in ("new", "again", "wait", "busy", "err")} \
    | {"mf.stage_" + s for s in ms.STAGES[:4]} | {"mf.wait_" + s for s in ms.STAGES[:4]} \
    | {"me.cat_" + k for k in ("sew", "mech", "elec", "motor", "air", "cut", "safety", "other")}
missing = sorted(k for k in need for lg in dicts if k not in dicts[lg])
ck("every key the public page / labels use is in en, ar and tr", not missing, missing[:8])
ck("Arabic mf.pub_* are Arabic script",
   all(re.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mf.pub_")))
ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

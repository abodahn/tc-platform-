# -*- coding: utf-8 -*-
"""
Maintenance fix lane E (worker / QR / easy report / machine screen / setup) — executable
proof on a throwaway database.

Run:  python -m app.maintenance.tests_mnt2_e

  1. Easy Report on an already-open machine: 409 + the note and photo go on the open ticket,
     the technician is rung once (a second tap inside 2 minutes adds the note, no 2nd bell).
  2. Easy Report without a photo creates the ticket; fault code from the tile; shift from the clock.
  3. Easy Report page: search by code / name / line, capped list, own machines first, ?machine=.
  4. Shift helpers + the Settings shift editor (valid / invalid / not admin).
  5. QR: a second worker within 2 minutes -> 'again', name + note kept, no second bell.
  6. QR hand-back 'works fine' needs the tester's name; kept as a comment + audit.
  7. Machine screen Finish takes an optional repair photo.
  8. New-ticket form: essentials first, the rest under "More details", shift pre-selected.
  9. Settings page: live keys only, translated, editable (back to Settings), admin only.
 10. Locations: add / edit / hide for maint_admin; others refused; duplicate code refused.
 11. Scan page: translated fallback + phone-camera tip; manual code is case-insensitive.
 12. Labels warn when no PUBLIC_URL is set.
 13. Every mt2e.* key is in en / ar / tr (Arabic script), files valid JSON + CRLF; bell texts translated.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mnt2e_"))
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


with app.app_context():
    MGR = mkuser("e_mgr", "maintenance_manager")
    FM = mkuser("e_fm", "factory_manager")        # maint_manage, no maint_admin
    TECH = mkuser("e_tech", "maintenance_technician")
    SUP1 = mkuser("e_sup1", "production_supervisor")
    SUP2 = mkuser("e_sup2", "production_supervisor")
    SUP3 = mkuser("e_sup3", "production_supervisor")
    VIEW = mkuser("e_view", "finance_user")
    ITM = mkuser("e_itm", "it_manager")              # maint_admin (+ view)
    c1, c2, c3, cv, ca = client(SUP1), client(SUP2), client(SUP3), client(VIEW), client(ITM)

    # ------------------------------------------------------------------
    print("\n(1) Easy Report on an already-open machine")
    M1 = machine("E-001", "Juki lockstitch", "A01")
    easy = {"machine_id": str(M1), "issue_category": "mechanical", "production_stopped": "on",
            "priority": "high", "severity": "major", "requester": "x", "source": "easy",
            "description": "[Easy] Sewing → Needle", "fault_code": "sew_needle"}
    r = post(c1, "/maintenance/tickets/new", easy, {"photos": photo()})
    ck("first easy report -> 201 + ticket number", r.status_code == 201 and (r.get_json() or {}).get("ticket_no"),
       (r.status_code, r.get_data(as_text=True)[:200]))
    T1 = (r.get_json() or {}).get("ticket_id")
    x("UPDATE mnt_tickets SET assigned_to=? WHERE id=?", (TECH["full_name"], T1))
    b0 = bells(TECH["username"], "Reported again%")
    r = post(c2, "/maintenance/tickets/new", dict(easy, description="[Easy] still broken"), {"photos": photo("b.jpg")})
    j = r.get_json() or {}
    ck("second worker -> 409 duplicate_open naming the open ticket, added=true",
       r.status_code == 409 and j.get("ticket_id") == T1 and j.get("added") is True, (r.status_code, j))
    ck("still ONE ticket on the machine", one("SELECT COUNT(*) n FROM mnt_tickets WHERE machine_id=?", (M1,))["n"] == 1)
    cm = q("SELECT body, username FROM mnt_comments WHERE ticket_id=?", (T1,))
    ck("the second worker's note is a comment on the open ticket",
       any(c["body"].startswith("reported again: ") and "still broken" in c["body"] and c["username"] == SUP2["username"]
           for c in cm), [dict(c) for c in cm])
    ck("the second worker's photo is on the open ticket (issue)",
       one("SELECT COUNT(*) n FROM mnt_attachments WHERE entity_type='ticket' AND entity_id=? AND kind='issue' "
           "AND uploaded_by=?", (T1, SUP2["username"]))["n"] == 1)
    ck("the assigned technician is rung once", bells(TECH["username"], "Reported again%") == b0 + 1,
       bells(TECH["username"], "Reported again%"))
    r = post(c3, "/maintenance/tickets/new", dict(easy, description="[Easy] smoke now"))
    ck("third worker inside 2 min -> note kept, no second bell (no photo is fine)",
       r.status_code == 409 and any("smoke now" in c["body"] for c in q("SELECT body FROM mnt_comments WHERE ticket_id=?", (T1,)))
       and bells(TECH["username"], "Reported again%") == b0 + 1, r.status_code)
    x("UPDATE mnt_comments SET created_at=? WHERE ticket_id=?", (ago(5), T1))
    post(c3, "/maintenance/tickets/new", dict(easy, description="[Easy] again later"))
    ck("after 2 minutes the technician is rung again", bells(TECH["username"], "Reported again%") == b0 + 2)
    r = post(c2, "/maintenance/tickets/new", dict(easy, source="", description="classic dup"))
    ck("classic form duplicate unchanged: page re-rendered with the override, nothing added",
       r.status_code == 200 and 'name="allow_duplicate"' in r.get_data(as_text=True)
       and not any("classic dup" in c["body"] for c in q("SELECT body FROM mnt_comments WHERE ticket_id=?", (T1,))))
    ck("viewer cannot post an easy report (403)",
       post(cv, "/maintenance/tickets/new", dict(easy)).status_code == 403)

    # ------------------------------------------------------------------
    print("\n(2) Easy Report: photo optional, fault code, shift")
    M2 = machine("E-002", "Overlock", "A02")
    r = post(c1, "/maintenance/tickets/new", dict(easy, machine_id=str(M2), fault_code="elec_power"))
    j = r.get_json() or {}
    t2 = one("SELECT * FROM mnt_tickets WHERE id=?", (j.get("ticket_id"),))
    ck("no photo -> 201, ticket created", r.status_code == 201 and t2 is not None, r.status_code)
    ck("the tile's fault code is stored", t2 and t2["fault_code_id"] == fc("elec_power"))
    c = get_db()
    try:
        now_shift = ms.current_shift(c)
    finally:
        c.close()
    ck("shift taken from the clock (not a hard-coded A)", t2 and t2["shift"] == now_shift, (t2 and t2["shift"], now_shift))
    from app.maintenance import services as svc
    tid_b, _e = svc.create_ticket({"description": "svc shift kept", "shift": "B"}, SUP2)
    tid_n, _e2 = svc.create_ticket({"description": "svc no shift"}, SUP2)
    ck("create_ticket keeps a given shift, fills a missing one from the clock",
       one("SELECT shift FROM mnt_tickets WHERE id=?", (tid_b,))["shift"] == "B"
       and one("SELECT shift FROM mnt_tickets WHERE id=?", (tid_n,))["shift"] == now_shift, (_e, _e2))
    M3 = machine("E-003")
    r = post(c1, "/maintenance/tickets/new", dict(easy, machine_id=str(M3), fault_code="no_such_code"))
    ck("unknown fault code -> ticket still created, no fault code",
       r.status_code == 201 and one("SELECT fault_code_id FROM mnt_tickets WHERE id=?",
                                    ((r.get_json() or {}).get("ticket_id"),))["fault_code_id"] is None)
    tpl = (ROOT / "app/templates/maintenance/easy_report.html").read_text(encoding="utf-8")
    ck("template: SEND not disabled, no photo requirement, no hard-coded shift",
       'id="erSubmit" type="button">' in tpl and "!state.photo" not in tpl and "fd.append(\"shift\"" not in tpl)
    ck("template: description built from the translated labels",
       'T("me.cat_" + state.cat.k' in tpl and 'T("me.sub_" + state.sub.k' in tpl)

    # ------------------------------------------------------------------
    print("\n(3) Easy Report page: search, cap, own machines, ?machine=")
    for i in range(60):
        machine("Z-%03d" % i, "Filler %d" % i, "Z%02d" % (i % 7))
    machine("K-777", "Kansai special", "LINE-K")
    b = c1.get("/maintenance/easy").get_data(as_text=True)
    n_cards = b.count('class="er-card"')
    ck("no search -> at most EASY_CAP cards (not the whole fleet)", 0 < n_cards <= 48, n_cards)
    ck("the worker's own reported machines come first",
       b.find(">E-001<") != -1 and b.find(">E-001<") < b.find(">Z-000<"), (b.find(">E-001<"), b.find(">Z-000<")))
    ck("own machines: latest report first (E-003 before E-002 before E-001, not code order)",
       -1 < b.find(">E-003<") < b.find(">E-002<") < b.find(">E-001<"),
       (b.find(">E-003<"), b.find(">E-002<"), b.find(">E-001<")))
    ck("requester index exists", any(r["name"] == "ix_mnt_ticket_requester"
                                     for r in q("SELECT name FROM sqlite_master WHERE type='index'")))
    ck("search box + Scan button on the page", 'name="q"' in b and "/maintenance/scan" in b)
    b = c1.get("/maintenance/easy?q=kansai").get_data(as_text=True)
    ck("search by name finds it, only it", "K-777" in b and b.count('class="er-card"') == 1, b.count('class="er-card"'))
    b = c1.get("/maintenance/easy?q=line-k").get_data(as_text=True)
    ck("search by line", "K-777" in b and b.count('class="er-card"') == 1)
    b = c1.get("/maintenance/easy?q=nothing-like-this").get_data(as_text=True)
    ck("no match -> 'No machines found'", 'class="er-card"' not in b and "m.no_machines" in b)
    b = c1.get("/maintenance/easy?machine=%d" % M2).get_data(as_text=True)
    ck("?machine=<id> preselects it (skips step 1)", "var PRE = %d;" % M2 in b, re.findall(r"var PRE = [^;]*;", b))
    b = c1.get("/maintenance/easy?machine=k-777").get_data(as_text=True)
    k777 = one("SELECT id FROM mnt_machines WHERE code='K-777'")["id"]
    ck("?machine=<code> (any case) preselects it too", "var PRE = %d;" % k777 in b and ">K-777<" in b)
    ck("?machine=<unknown> -> normal page", "var PRE = null;" in c1.get("/maintenance/easy?machine=nope").get_data(as_text=True))
    ck("viewer -> 403 on /easy", cv.get("/maintenance/easy").status_code == 403)

    # ------------------------------------------------------------------
    print("\n(4) shift helpers + settings editor")
    ck("parse '07:00,15:00,23:00'", ms.parse_shift_starts("07:00,15:00,23:00") == [420, 900, 1380])
    ck("parse keeps typed order (A, B, C) and trims", ms.parse_shift_starts(" 15:00, 6:30 ") == [900, 390])
    ck("parse refuses junk / 25:00 / 4 shifts / duplicates / empty",
       all(ms.parse_shift_starts(v) is None for v in ("abc", "25:00", "07:61", "1:00,2:00,3:00,4:00", "07:00,07:00", "")))

    class _T:
        def __init__(self, h, m):
            self.hour, self.minute = h, m
    c = get_db()
    try:
        got = [ms.current_shift(c, _T(h, m)) for h, m in ((7, 0), (14, 59), (15, 0), (22, 59), (23, 0), (3, 0), (6, 59))]
    finally:
        c.close()
    ck("current_shift: A 07-15, B 15-23, C 23-07 (night spans midnight)", got == ["A", "A", "B", "B", "C", "C", "C"], got)
    r = post(ca, "/maintenance/settings", {"shift_starts": "06:00, 14:00 ,22:00"})
    ck("admin saves shift starts (normalised)", r.status_code == 302
       and one("SELECT value FROM mnt_settings WHERE key='shift_starts'")["value"] == "06:00,14:00,22:00")
    ck("setting change audited", one("SELECT 1 FROM mnt_audit WHERE action='setting_change' AND new_value LIKE 'shift_starts=%'"))
    c = get_db()
    try:
        ck("current_shift follows the setting", ms.current_shift(c, _T(5, 59)) == "C" and ms.current_shift(c, _T(6, 0)) == "A")
    finally:
        c.close()
    post(ca, "/maintenance/settings", {"shift_starts": "7am"})
    ck("invalid shift starts refused, old value kept",
       one("SELECT value FROM mnt_settings WHERE key='shift_starts'")["value"] == "06:00,14:00,22:00")
    ck("manager without maint_admin -> 403 on settings POST",
       post(client(FM), "/maintenance/settings", {"shift_starts": "08:00"}).status_code == 403)
    post(ca, "/maintenance/settings", {"shift_starts": "23:00,07:00,15:00"})
    ck("night-first order saved as typed",
       one("SELECT value FROM mnt_settings WHERE key='shift_starts'")["value"] == "23:00,07:00,15:00")
    c = get_db()
    try:
        got = [ms.current_shift(c, _T(h, m)) for h, m in ((23, 0), (2, 0), (6, 59), (7, 0), (14, 59), (15, 0), (22, 59))]
    finally:
        c.close()
    ck("A = night shift when typed first (23-07 A, 07-15 B, 15-23 C)", got == ["A", "A", "A", "B", "B", "C", "C"], got)
    x("UPDATE mnt_settings SET value='zzz' WHERE key='shift_starts'")
    c = get_db()
    try:
        ck("a broken stored value falls back to the default shifts", ms.current_shift(c, _T(8, 0)) == "A")
    finally:
        c.close()
    x("DELETE FROM mnt_settings WHERE key='shift_starts'")

    # ------------------------------------------------------------------
    print("\n(5) QR second report within 2 minutes")
    M5 = machine("E-005")
    c = get_db()
    try:
        tok5 = ms.ensure_qr_token(c, M5)
    finally:
        c.close()
    A1, A2 = anon("10.1.1.1"), anon("10.3.3.3")
    r = post(A1, "/maintenance/q/%s/report" % tok5, {"fault_code_id": fc("sew_thread"), "stopped": "1",
                                                     "reporter": "Ali", "lang": "ar"})
    ck("first QR report -> new", done(r) == "new", r.headers.get("Location"))
    T5 = one("SELECT id FROM mnt_tickets WHERE machine_id=?", (M5,))["id"]
    ck("QR-opened ticket gets the shift from the clock",
       one("SELECT shift FROM mnt_tickets WHERE id=?", (T5,))["shift"] in ("A", "B", "C"))
    x("UPDATE mnt_tickets SET assigned_to=? WHERE id=?", (TECH["full_name"], T5))
    bq = bells(TECH["username"], "Reported again from QR")
    r = post(A2, "/maintenance/q/%s/report" % tok5, {"reporter": "Sara", "note": "oil leak", "lang": "ar"})
    ck("second worker 1 s later -> again (not 'wait')", done(r) == "again", done(r))
    ck("her name + note kept as a comment",
       any("Sara" in c["body"] and "oil leak" in c["body"] for c in q("SELECT body FROM mnt_comments WHERE ticket_id=?", (T5,))))
    ck("no second bell inside the 2-minute window", bells(TECH["username"], "Reported again from QR") == bq)
    x("UPDATE mnt_audit SET created_at=? WHERE action='qr_report'", (ago(5),))
    post(A2, "/maintenance/q/%s/report" % tok5, {"reporter": "Sara", "lang": "ar"})
    ck("after the window the technician is rung again", bells(TECH["username"], "Reported again from QR") == bq + 1)
    b = A2.get("/maintenance/q/%s?lang=en" % tok5).get_data(as_text=True)
    ck("'tell them again' form now has name + note fields",
       "Tell them again" in b and b.count('name="reporter"') == 1 and b.count('name="note"') == 1)
    x("UPDATE mnt_audit SET created_at=? WHERE action='qr_report'", (ago(5),))
    M6 = machine("E-006")
    c = get_db()
    try:
        tok6 = ms.ensure_qr_token(c, M6)
    finally:
        c.close()
    post(A1, "/maintenance/q/%s/report" % tok6, {"fault_code_id": fc("sew_thread"), "stopped": "0"})
    ck("a NEW ticket on a machine is still throttled per machine (2 min)",
       one("SELECT COUNT(*) n FROM mnt_tickets WHERE machine_id=?", (M6,))["n"] == 1)
    # open ticket: 'again' comments capped per machine (QR_AGAIN_MAX in 10 min), whatever the IP
    x("UPDATE mnt_audit SET created_at=? WHERE action='qr_report'", (ago(11),))
    n0 = one("SELECT COUNT(*) n FROM mnt_comments WHERE ticket_id=?", (T5,))["n"]
    res = [done(post(anon("10.9.0.%d" % i), "/maintenance/q/%s/report" % tok5,
                     {"reporter": "W%d" % i, "note": "flood", "lang": "ar"})) for i in range(ms.QR_AGAIN_MAX + 2)]
    ck("open ticket: %d 'again' from different IPs, then 'wait'" % ms.QR_AGAIN_MAX,
       res == ["again"] * ms.QR_AGAIN_MAX + ["wait", "wait"], res)
    ck("no comments past the per-machine cap",
       one("SELECT COUNT(*) n FROM mnt_comments WHERE ticket_id=?", (T5,))["n"] == n0 + ms.QR_AGAIN_MAX)
    x("UPDATE mnt_audit SET created_at=? WHERE action='qr_report'", (ago(11),))
    ck("after 10 minutes 'again' is accepted again",
       done(post(anon("10.9.1.1"), "/maintenance/q/%s/report" % tok5, {"reporter": "Z", "lang": "ar"})) == "again")
    x("UPDATE mnt_audit SET created_at=? WHERE action='qr_report'", (ago(11),))

    # ------------------------------------------------------------------
    print("\n(6) QR hand-back needs the tester's name")
    ok, err = ms.start_work(T5, TECH)
    cause = one("SELECT id FROM mnt_fault_codes WHERE kind='cause' ORDER BY id")["id"]
    ok2, err2 = ms.finish_work(T5, cause, True, "", TECH)
    ck("ticket in testing", ok and ok2 and one("SELECT status FROM mnt_tickets WHERE id=?", (T5,))["status"] == "testing",
       (err, err2))
    b = A1.get("/maintenance/q/%s?lang=en" % tok5).get_data(as_text=True)
    ck("'works fine' form asks for the tester's name (required)", 'name="tester"' in b and "required" in b)
    r = post(A1, "/maintenance/q/%s/handback" % tok5, {"ok": "1", "tester": "   ", "lang": "en"})
    ck("works fine without a name -> 'who', still testing", done(r) == "who"
       and one("SELECT status FROM mnt_tickets WHERE id=?", (T5,))["status"] == "testing", done(r))
    b = A1.get(r.headers["Location"]).get_data(as_text=True)
    ck("the page says to write the name", "Write your name" in b)
    r = post(A1, "/maintenance/q/%s/handback" % tok5, {"ok": "1", "tester": "Mona <b>", "lang": "en"})
    ck("with a name -> tested, resolved", done(r) == "tested"
       and one("SELECT status FROM mnt_tickets WHERE id=?", (T5,))["status"] == "resolved", done(r))
    ck("tester's name kept as a comment on the ticket",
       any("works fine" in c["body"] and "Mona" in c["body"] for c in q("SELECT body FROM mnt_comments WHERE ticket_id=?", (T5,))))
    ck("tester's name in the audit row", one("SELECT 1 FROM mnt_audit WHERE action='qr_report' AND new_value='handback' "
                                             "AND comment LIKE 'Mona%'"))
    r = post(A1, "/maintenance/q/%s/handback" % tok5, {"ok": "1", "tester": "Again", "lang": "en"})
    ck("not in testing any more -> refused (err)", done(r) == "err", done(r))

    # ------------------------------------------------------------------
    print("\n(7) machine screen Finish takes a repair photo")
    M7 = machine("E-007")
    tid7, _e = ms.report_fault(M7, fc("mech_belt"), True, "", None, SUP1)
    ct = client(TECH)
    ms.start_work(tid7, TECH)
    H = {"X-Requested-With": "fetch"}
    b = ct.get("/maintenance/m/E-007").get_data(as_text=True)
    ck("finish sheet has a photo input + multipart", 'value="finish"' in b and "mt2e.repair_photo" in b
       and b.count('enctype="multipart/form-data"') >= 1)
    r = post(ct, "/maintenance/m/E-007/work", {"action": "finish", "ticket_id": str(tid7), "cause_code_id": str(cause),
                                               "running": "1"}, {"photos": photo("fix.jpg")}, headers=H)
    ck("finish with photo -> ok, testing", (r.get_json() or {}).get("ok") is True
       and one("SELECT status FROM mnt_tickets WHERE id=?", (tid7,))["status"] == "testing", r.get_data(as_text=True)[:200])
    ck("repair photo stored as kind 'repair'", one("SELECT COUNT(*) n FROM mnt_attachments WHERE entity_type='ticket' "
                                                   "AND entity_id=? AND kind='repair'", (tid7,))["n"] == 1)
    M8 = machine("E-008")
    tid8, _e = ms.report_fault(M8, fc("mech_belt"), True, "", None, SUP1)
    ms.start_work(tid8, TECH)
    r = post(ct, "/maintenance/m/E-008/work", {"action": "finish", "ticket_id": str(tid8), "cause_code_id": str(cause),
                                               "running": "1"}, headers=H)
    ck("finish without photo still works (photo optional)", (r.get_json() or {}).get("ok") is True
       and not one("SELECT 1 FROM mnt_attachments WHERE entity_id=? AND kind='repair'", (tid8,)))
    M9 = machine("E-009")
    tid9, _e = ms.report_fault(M9, fc("mech_belt"), True, "", None, SUP1)
    r = post(ct, "/maintenance/m/E-009/work", {"action": "finish", "ticket_id": str(tid9), "cause_code_id": str(cause),
                                               "running": "1"}, {"photos": photo("no.jpg")}, headers=H)
    ck("a refused finish (not in repair) saves no photo", (r.get_json() or {}).get("ok") is False
       and not one("SELECT 1 FROM mnt_attachments WHERE entity_id=? AND kind='repair'", (tid9,)))

    # ------------------------------------------------------------------
    print("\n(8) new-ticket form")
    b = c1.get("/maintenance/tickets/new").get_data(as_text=True)
    i_more = b.find('id="moreDetails"')
    ck("'More details' block exists", i_more > 0)
    ck("essentials before it: machine, description, stopped, photos",
       all(0 < b.find(s_) < i_more for s_ in ('name="machine_id"', 'name="description"', 'name="production_stopped"',
                                               'name="photos"')))
    ck("the rest inside it: shift, severity, downtime, remarks, requester",
       all(b.find(s_) > i_more for s_ in ('name="shift"', 'name="severity"', 'name="est_downtime_min"',
                                          'name="remarks"', 'name="requester"')))
    ck("current shift pre-selected", "<option selected>%s</option>" % now_shift in b, now_shift)

    # ------------------------------------------------------------------
    print("\n(9) settings page")
    r = ca.get("/maintenance/settings")
    b = r.get_data(as_text=True)
    ck("admin -> 200", r.status_code == 200)
    body = b[b.find('class="page-head"'):]          # the page itself, not the shared nav
    ck("dead keys gone (reopen_window_days, currency) and no false roadmap line",
       "reopen_window_days" not in body and "Reopen Window Days" not in body and "module roadmap" not in body
       and "mx.currency" not in body)
    ck("live knobs listed with explanations", "mt2e.set_response_sla" in b and "mt2e.set_dup_guard" in b
       and 'value="duplicate_ticket_guard"' in b)
    ck("each knob editable, posting back to Settings", b.count('name="back" value="settings"') >= 10)
    ck("links to Workflow, Import, Locations, Fault codes, Labels",
       all(u in b for u in ("/maintenance/workflow", "/maintenance/import", "/maintenance/locations",
                            "/maintenance/fault-codes", "/maintenance/labels")))
    ck("headings translated (data-i18n)", 'data-i18n="mt2e.set_matrix"' in b and 'data-i18n="mt2e.set_live"' in b)
    ck("shift row + current shift shown", 'name="shift_starts"' in b and "mt2e.set_shift_now" in b)
    r = post(ca, "/maintenance/workflow/setting", {"key": "response_sla_hours", "value": "6", "back": "settings"})
    ck("saving a knob from Settings returns to Settings", r.status_code == 302
       and r.headers["Location"].endswith("/maintenance/settings"), r.headers.get("Location"))
    r = post(ca, "/maintenance/workflow/setting", {"key": "response_sla_hours", "value": "4"})
    ck("...and from Workflow still returns to Workflow", r.headers.get("Location", "").endswith("/maintenance/workflow"))
    ck("manager (no maint_admin) -> 403", client(FM).get("/maintenance/settings").status_code == 403)

    # ------------------------------------------------------------------
    print("\n(10) locations add / edit / hide")
    r = post(ca, "/maintenance/locations", {"code": " line-b-02 ", "level": "line", "label_en": "Line B02",
                                            "line_no": "B02", "department": "Sewing"})
    row = one("SELECT * FROM mnt_locations WHERE code='LINE-B-02'")
    ck("admin adds a place (code upper-cased, trimmed)", r.status_code == 302 and row and row["label_en"] == "Line B02"
       and row["level"] == "line" and row["is_active"] == 1, row and dict(row))
    ck("add audited", one("SELECT 1 FROM mnt_audit WHERE action='location_add' AND entity_id=?", (row["id"],)))
    post(ca, "/maintenance/locations", {"code": "LINE-B-02", "label_en": "dup"})
    ck("same code again -> refused", one("SELECT COUNT(*) n FROM mnt_locations WHERE UPPER(code)='LINE-B-02'")["n"] == 1)
    post(ca, "/maintenance/locations", {"code": "", "label_en": "no code"})
    ck("no code -> refused", not one("SELECT 1 FROM mnt_locations WHERE label_en='no code'"))
    post(ca, "/maintenance/locations", {"code": "X-1", "label_en": "Bad level", "level": "galaxy"})
    ck("unknown level stored as empty", one("SELECT level FROM mnt_locations WHERE code='X-1'")["level"] is None)
    b = ca.get("/maintenance/locations?edit=%d" % row["id"]).get_data(as_text=True)
    ck("?edit fills the form", 'name="id" value="%d"' % row["id"] in b and 'value="Line B02"' in b)
    post(ca, "/maintenance/locations", {"id": str(row["id"]), "label_en": "Line B-02 (new)", "level": "line",
                                        "line_no": "B02"})
    ck("edit saves", one("SELECT label_en FROM mnt_locations WHERE id=?", (row["id"],))["label_en"] == "Line B-02 (new)")
    post(ca, "/maintenance/locations", {"id": str(row["id"]), "label_en": ""})
    ck("edit without a name -> refused", one("SELECT label_en FROM mnt_locations WHERE id=?", (row["id"],))["label_en"]
       == "Line B-02 (new)")
    post(ca, "/maintenance/locations", {"id": str(row["id"]), "label_en": "Line B-02 (new)", "hide": "1"})
    ck("hide -> is_active 0, gone from the list", one("SELECT is_active FROM mnt_locations WHERE id=?", (row["id"],))
       ["is_active"] == 0 and "LINE-B-02" not in ca.get("/maintenance/locations").get_data(as_text=True))
    r = post(ca, "/maintenance/locations", {"code": "line-b-02", "label_en": "Line B02 again"})
    ck("re-adding a removed code opens its edit form (not 'already exists')",
       r.status_code == 302 and "edit=%d" % row["id"] in r.headers.get("Location", ""), r.headers.get("Location"))
    ck("still one row with that code", one("SELECT COUNT(*) n FROM mnt_locations WHERE UPPER(code)='LINE-B-02'")["n"] == 1)
    post(ca, "/maintenance/locations", {"id": str(row["id"]), "label_en": "Line B-02 (new)", "level": "line"})
    ck("saving the edit form brings it back",
       one("SELECT is_active FROM mnt_locations WHERE id=?", (row["id"],))["is_active"] == 1
       and "LINE-B-02" in ca.get("/maintenance/locations").get_data(as_text=True))
    r = post(ca, "/maintenance/locations", {"code": "LINE-B-02", "label_en": "dup"})
    ck("active duplicate still refused (?q=)", "q=LINE-B-02" in r.headers.get("Location", ""), r.headers.get("Location"))
    ck("edit of an unknown id -> 404", post(ca, "/maintenance/locations", {"id": "999999", "label_en": "x"}).status_code == 404)
    ck("manager (no maint_admin) POST -> 403",
       post(client(FM), "/maintenance/locations", {"code": "M-X", "label_en": "x"}).status_code == 403)
    b = client(FM).get("/maintenance/locations").get_data(as_text=True)
    ck("non-admin sees the list but no add/edit form", 'id="locForm"' not in b and "Places on file" in b)
    ck("viewer can still read the list", cv.get("/maintenance/locations").status_code == 200)

    # ------------------------------------------------------------------
    ck("maintenance manager now holds maint_admin (owner decision 2026-12-14)",
       client(MGR).get("/maintenance/settings").status_code == 200)

    print("\n(11) scan page")
    b = c1.get("/maintenance/scan").get_data(as_text=True)
    ck("fallback messages go through say() with mt2e keys", "noLive('mt2e.scan_unsupported'" in b
       and "say('mt2e.scan_scanning'" in b and "noLive('mt2e.scan_no_camera'" in b)
    ck("no hard-coded English textContent left", 'msg.textContent = "' not in b)
    ck("phone-camera tip present", 'data-i18n="mt2e.scan_tip"' in b)
    eb = c1.get("/maintenance/easy").get_data(as_text=True)
    ck("screen-reader text is translatable (no English-only aria-label on scan / easy search)",
       'aria-label="' not in b.split('id="scanCode"')[0].split("<form")[-1] and 'data-i18n="m.machine_code"' in b
       and 'aria-label="Search"' not in eb and 'aria-label="Scan QR"' not in eb
       and 'aria-label="Machine number' not in eb and 'class="sr-only" data-i18n="m.reg_search"' in eb)
    r = c1.get("/maintenance/scan?code=e-001")
    ck("manual code in lower case -> machine screen", r.status_code == 302 and "/maintenance/m/E-001" in r.headers["Location"],
       r.headers.get("Location"))
    r = c1.get("/maintenance/scan?code=nope-0")
    ck("unknown code -> page again, no redirect", r.status_code == 200)

    # ------------------------------------------------------------------
    print("\n(12) labels: no PUBLIC_URL warning")
    b = ca.get("/maintenance/labels?q=E-001").get_data(as_text=True)
    ck("PUBLIC_URL unset -> warning naming the host the sticker opens", "mt2e.lbl_no_public" in b and "http://localhost" in b)
    config.Config.PUBLIC_URL = "https://example.invalid"
    try:
        b = ca.get("/maintenance/labels?q=E-001").get_data(as_text=True)
        ck("PUBLIC_URL set -> no such warning", "mt2e.lbl_no_public" not in b)
    finally:
        config.Config.PUBLIC_URL = ""

    print("\n(12b) Arabic readers")
    x("UPDATE users SET lang_pref='ar' WHERE username IN ('e_itm','e_sup1')")
    ca_ar, c1_ar = client(ITM), client(SUP1)
    for cl_, url in ((ca_ar, "/maintenance/settings"), (ca_ar, "/maintenance/locations"), (ca_ar, "/maintenance/labels"),
                     (c1_ar, "/maintenance/easy"), (c1_ar, "/maintenance/tickets/new"), (c1_ar, "/maintenance/scan")):
        r = cl_.get(url)
        ck("ar: %s -> 200, RTL" % url, r.status_code == 200 and 'dir="rtl"' in r.get_data(as_text=True), r.status_code)
    b = ca_ar.get("/maintenance/settings").get_data(as_text=True)
    ck("ar: knob names rendered in Arabic server-side", re.search(r'data-loc-ar="[^"]*[؀-ۿ]', b) is not None)

# ----------------------------------------------------------------------
print("\n(13) i18n")
I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: json.loads(b_.decode("utf-8")) for lg, b_ in raw.items()}
used = set()
for p in ("templates/maintenance/easy_report.html", "templates/maintenance/public_report.html",
          "templates/maintenance/machine_screen.html", "templates/maintenance/ticket_new.html",
          "templates/maintenance/settings.html", "templates/maintenance/locations.html",
          "templates/maintenance/scan.html", "templates/maintenance/labels.html",
          "routes/maintenance.py", "routes/maintenance_machine.py"):
    used |= set(re.findall(r"\bmt2e\.[a-z0-9_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
need = {k for k in used if not k.endswith("_")} | {"mt2e.lvl_" + v for v in ("site", "building", "floor", "department", "line")}
missing = sorted(k + ":" + lg for k in need for lg in dicts if k not in dicts[lg])
ck("every mt2e.* key used is in en, ar and tr", not missing and len(need) > 40, missing[:8])
ck("Arabic mt2e.* are Arabic script", all(re.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mt2e.")))
ck("Turkish differs from English for sentences",
   all(dicts["tr"][k] != dicts["en"][k] for k in need if len(dicts["en"].get(k, "")) > 25))
ck("i18n files CRLF", all(b_.count(b"\n") == b_.count(b"\r\n") for b_ in raw.values()))
from app.maintenance.messages import MESSAGES                   # noqa: E402
ck("easy re-report bell texts translated",
   all(k in MESSAGES and MESSAGES[k].get("ar") and MESSAGES[k].get("tr") for k in (
       "Reported again", "%s (%s): another worker reported this machine again",
       "%s (%s): another worker reported this machine again - the machine is stopped")))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
print(f"PASS {len(PASS)} FAIL {len(FAIL)}")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

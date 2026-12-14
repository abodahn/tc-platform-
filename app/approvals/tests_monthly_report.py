# -*- coding: utf-8 -*-
"""Monthly procurement report (owner request 2026-12-14) — throwaway SQLite, fake data only.

    python -m app.approvals.tests_monthly_report

Covered: figures of a seeded month (two departments, committed vs not, the charge
month — budget_month beats request_date —, reserved, exception, deferral, FX, the
EGP share of each line, receipts on both sides of a Cairo month boundary); scope
of the page and the Excel (finance all with money / mapped manager own / warehouse
no amount anywhere / plain requester 403); the department-manager mapping
(proc_admin only, duplicate, unknown department, remove); the email (due 1st 08:00
Cairo, once, later in the month if never claimed, switched off = nothing, one
message per recipient in his language with the Excel attached, only_mine still
mailed, email-off and board left out, bell row once); the admin's send-me button;
sidebar + search; i18n (3 languages, Arabic script, flash messages, bell text);
PostgreSQL-safe SQL. SMTP is stubbed: no connection is ever opened.
"""
import io
import json
import os
import re
import sys
import tempfile
import types
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="mrep_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ.pop("TC_SCHEDULER", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

SENT = []


class FakeSMTP:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **k):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        SENT.append(msg)


import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                         # noqa: E402
from app import create_app                                  # noqa: E402

app = create_app()
from app.services import alerts as AL                       # noqa: E402
AL.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
config.Config.SMTP_HOST = "smtp.example.test"
config.Config.SMTP_USER = ""
config.Config.PUBLIC_URL = "https://portal.example.test"

CAIRO = ZoneInfo("Africa/Cairo")
PASS, FAIL = [], []
I18N_KEY = re.compile(r'data-i18n(?:-ph|-title)?="([^"]+)"')
AMOUNTS = ("2,780", "10,000", "6,220", "5,000", "1,140", "2,280", "1,000")


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" | " + str(extra)) if extra else ""))


def near(a, b):
    return a is not None and abs(float(a) - float(b)) < 0.01


def main():
    with app.app_context():
        from app.db import get_db, _translate_sql
        from app.approvals.schema import create_and_seed
        from app.approvals import monthly_report as MR
        from app.approvals import scheduler as S
        from app.approvals.notif_text import localise
        from app.approvals.messages import MESSAGES
        from app.approvals.tests_messages_i18n import user_facing_strings
        from app.navigation import NAV
        from app.routes.main import visible_nav_for

        conn = get_db()
        create_and_seed(conn)
        # the budget-engine lane's columns (additive; harmless when already there)
        for col in ("budget_month TEXT", "budget_exc TEXT", "deferred_to TEXT"):
            try:
                conn.execute("ALTER TABLE pr_requests ADD COLUMN " + col)
                conn.commit()
            except Exception:
                conn.rollback()
        conn.execute("DELETE FROM pr_grn")
        conn.execute("DELETE FROM pr_items")
        conn.execute("DELETE FROM pr_requests")
        conn.execute("DELETE FROM proc_budgets")
        conn.commit()

        def mkuser(username, role, lang="en", prefs=None, email=True):
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, "
                "created_at, email, lang_pref, notif_prefs) VALUES (?,?,?,?,1,'2026-01-01',?,?,?)",
                (username, "x", username.replace("_", " ").title(), role,
                 (username + "@example.test") if email else None, lang, prefs))
            conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        admin = mkuser("mr_admin", "it_director")
        cfo = mkuser("mr_cfo", "cfo", prefs=json.dumps({"only_mine": True}))
        ceo = mkuser("mr_ceo", "ceo", lang="tr")
        board = mkuser("mr_board", "board")
        store = mkuser("mr_store", "storekeeper")
        mgr = mkuser("mr_mgr", "production_manager", lang="ar")
        req = mkuser("mr_req", "normal_user")
        fm = mkuser("mr_fm", "finance_manager", prefs=json.dumps({"email": False}))
        conn.execute("UPDATE users SET is_active=0 WHERE username NOT LIKE 'mr!_%' ESCAPE '!'")
        conn.commit()

        def client_as(user):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            return c

        def GET(u, url):
            g.pop("user", None)
            return client_as(u).get(url)

        def POST(u, url, data):
            g.pop("user", None)
            c = client_as(u)
            with c.session_transaction() as s:
                s["_csrf_token"] = "t"
            return c.post(url, data=dict(data, _csrf="t"))

        seq = [0]

        def pr(dept, status, total, lines=(), *, rdate="2026-11-05", cur="EGP", fx=1.0, vat=0.0,
               bm=None, exc=None, defer=None, pricing="priced"):
            seq[0] += 1
            c = conn.execute(
                "INSERT INTO pr_requests (pr_no, title, requester, department, request_date, currency, "
                "fx_rate, tax_rate, total, status, pricing_status, budget_month, budget_exc, deferred_to, "
                "created_at, is_active) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                ("PR-MR%03d" % seq[0], "T%d" % seq[0], "mr_req", dept, rdate, cur, fx, vat, total, status,
                 pricing, bm, exc, defer, rdate + " 08:00:00"))
            pid = c.lastrowid
            ids = []
            for n, (item, unit, qty, price) in enumerate(lines, 1):
                ids.append(conn.execute(
                    "INSERT INTO pr_items (pr_id, seq, item, unit, qty, unit_price, est_cost) "
                    "VALUES (?,?,?,?,?,?,?)", (pid, n, item, unit, qty, price, qty * price)).lastrowid)
            conn.commit()
            return pid, ids

        conn.execute("INSERT INTO proc_budgets (department, period, currency, amount, created_at) "
                     "VALUES ('Sewing','2026-11','EGP',10000,'2026-11-01')")
        conn.execute("INSERT INTO proc_budgets (department, period, currency, amount, created_at) "
                     "VALUES ('Sewing','2026','EGP',999999,'2026-01-01')")       # yearly row: not this month
        a, _ = pr("Sewing", "po_issued", 2000, [("Needle  DBx1", "Pcs", 10, 100), ("Thread", "Cone", 5, 200)],
                  vat=14)                                                         # 2,280 gross
        pr("Sewing", "pending", 1000, bm="2026-11")                               # reserved 1,000
        pr("Sewing", "pending", 777, pricing="unpriced", bm=None)                 # counted, not reserved
        pr("Sewing", "draft", 50000)                                              # never counted
        pr("Sewing", "approved", 500, [("Needle DBX1", "pcs", 2, 250)], rdate="2026-10-31",
           bm="2026-11", exc="approved")                                          # charged to Nov
        pr("Sewing", "approved", 9000, rdate="2026-11-20", bm="2026-12")          # charged to Dec
        pr("Sewing", "deferred", 3000, rdate="2026-11-25", exc="deferred", defer="2026-12")
        f, fl = pr("Cutting", "received", 100, [("Blade", "Pcs", 3, 100)], cur="USD", fx=50)   # 5,000 EGP
        for when, q in (("2026-11-15 10:00:00", 3), ("2026-10-31 22:30:00", 1),   # 00:30 1 Nov Cairo
                        ("2026-11-30 22:30:00", 7)):                              # 00:30 1 Dec Cairo
            conn.execute("INSERT INTO pr_grn (grn_no, pr_id, seq, lines_json, accepted_qty, created_at) "
                          "VALUES (?,?,1,?,?,?)", ("GRN-" + when[:10] + str(q), f,
                                                   json.dumps([{"item_id": fl[0], "item": "Blade",
                                                                "accepted": q}]), q, when))
        conn.commit()

        print("\n--- 1. months ---------------------------------------------------")
        ok("last closed month from a Cairo date", MR.last_closed(datetime(2026, 12, 14, tzinfo=CAIRO)) == "2026-11")
        ok("00:30 on 1 Dec Cairo (22:30Z on 30 Nov) is already December",
           MR.current(datetime(2026, 11, 30, 22, 30, tzinfo=ZoneInfo("UTC"))) == "2026-12")
        ok("shift across the year", MR.shift("2026-12", 1) == "2027-01" and MR.shift("2027-01", -1) == "2026-12")
        ok("bad month argument falls back", MR.month_arg("2026-13", datetime(2026, 12, 3, tzinfo=CAIRO)) == "2026-11"
           and MR.month_arg("x';--") == MR.last_closed())
        ok("month names", MR.label("2026-11", "ar") == "نوفمبر 2026" and MR.label("2026-02", "tr") == "Şubat 2026")

        print("\n--- 2. figures --------------------------------------------------")
        v = MR.report(conn, "2026-11")
        rows = {r["department"]: r for r in v["rows"]}
        sw, ct = rows.get("Sewing"), rows.get("Cutting")   # requests: A, reserved, unpriced, D, deferred
        ok("two departments", set(rows) == {"Sewing", "Cutting"}, list(rows))
        ok("Sewing budget is the monthly row only", near(sw["budget"], 10000), sw["budget"])
        ok("spent = committed gross, charge month (2,280 + 500)", near(sw["spent"], 2780), sw["spent"])
        ok("reserved = priced pending charged to the month", near(sw["reserved"], 1000), sw["reserved"])
        ok("remaining = budget - spent - reserved", near(sw["remaining"], 6220), sw["remaining"])
        ok("percent used and state", sw["pct"] == 38 and sw["state"] == "ok", (sw["pct"], sw["state"]))
        ok("requests counted without drafts / other months (5)", sw["requests"] == 5, sw["requests"])
        ok("approved = committed (2)", sw["approved"] == 2, sw["approved"])
        ok("one exception, one deferral", sw["exceptions"] == 1 and sw["deferred"] == 1,
           (sw["exceptions"], sw["deferred"]))
        it = {(i["item"].lower(), i["unit"].lower()): i for i in sw["items"]}
        nd = it.get(("needle  dbx1", "pcs")) or it.get(("needle dbx1", "pcs"))
        ok("same item, other spelling / unit case, one line", len(sw["items"]) == 2 and nd
           and near(nd["qty"], 12) and nd["requests"] == 2, sw["items"])
        ok("EGP shared by line value (1,140 + 500)", nd and near(nd["egp"], 1640), nd)
        ok("items add up to spent", near(sw["items_egp"], sw["spent"]))
        ok("USD request converted (5,000 EGP), no budget", near(ct["spent"], 5000) and ct["budget"] is None
           and ct["state"] == "none" and ct["remaining"] is None, ct)
        ok("receipts in the Cairo month (15 Nov + 00:30 1 Nov, not 00:30 1 Dec)", ct["receipts"] == 2
           and len(ct["received"]) == 1 and near(ct["received"][0]["qty"], 4), ct["received"])
        ok("totals", near(v["totals"]["spent"], 7780) and near(v["totals"]["budget"], 10000)
           and near(v["totals"]["remaining"], 6220) and v["totals"]["requests"] == 6, v["totals"])
        q = MR.report(conn, "2026-11", None, money=False)
        ok("quantities-only view carries no amount at all",
           all(r[k] is None for r in q["rows"] for k in ("budget", "spent", "reserved", "remaining", "pct"))
           and all(i["egp"] is None for r in q["rows"] for i in r["items"])
           and "spent" not in q["totals"], q["totals"])
        cheap, _ = pr("Sewing", "approved", 100, [("Buttons", "Pcs", 1000, 0.1)])   # most pieces, least EGP

        def order(money):
            return [i["item"] for r in MR.report(conn, "2026-11", None, money)["rows"]
                    if r["department"] == "Sewing" for i in r["items"]]
        ok("quantities-only lists follow the quantity, not the hidden EGP ranking",
           order(False)[0] == "Buttons" and order(True)[-1] == "Buttons", (order(False), order(True)))
        conn.execute("DELETE FROM pr_items WHERE pr_id=?", (cheap,))
        conn.execute("DELETE FROM pr_requests WHERE id=?", (cheap,))
        conn.commit()
        m = MR.report(conn, "2026-11", ["Sewing", "Quality"])
        ok("a manager's view: his departments only, quiet ones listed",
           [r["department"] for r in m["rows"]] == ["Quality", "Sewing"])
        ok("December carries the request charged there", near(
            {r["department"]: r for r in MR.report(conn, "2026-12")["rows"]}["Sewing"]["spent"], 9000))

        print("\n--- 3. page + Excel scope ---------------------------------------")
        import openpyxl
        conn.execute("INSERT INTO proc_dept_managers (department, username, created_at) VALUES ('Sewing','mr_mgr','x')")
        conn.commit()
        r = GET(cfo, "/procurement/monthly-report?month=2026-11")
        body = r.get_data(as_text=True)
        ok("CFO: 200, every department, amounts", r.status_code == 200 and "Cutting" in body
           and "2,780" in body and "6,220" in body, r.status_code)
        r = GET(store, "/procurement/monthly-report?month=2026-11")
        body = r.get_data(as_text=True)
        ok("storekeeper: 200, every department", r.status_code == 200 and "Cutting" in body and "Blade" in body)
        ok("...no amount anywhere on the page", not [a for a in AMOUNTS if a in body],
           [a for a in AMOUNTS if a in body])
        x = GET(store, "/procurement/monthly-report.xlsx?month=2026-11")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        cells = [c for ws in wb for row in ws.iter_rows(values_only=True) for c in row if c is not None]
        ok("storekeeper Excel: no money column, no amount", x.status_code == 200
           and not [c for c in cells if isinstance(c, str) and ("EGP" in c or "Budget" in c)]
           and not [c for c in cells if isinstance(c, (int, float)) and c in (2780, 10000, 5000, 2280, 1140)],
           [c for c in cells if isinstance(c, str) and "EGP" in c])
        r = GET(mgr, "/procurement/monthly-report?month=2026-11")
        body = r.get_data(as_text=True)
        ok("mapped manager: his department with amounts, not the others", r.status_code == 200
           and "Sewing" in body and "2,780" in body and "Blade" not in body)
        x = GET(mgr, "/procurement/monthly-report.xlsx?month=2026-11")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        ok("manager Excel: sheets, money columns, own department only",
           wb.sheetnames == ["By department", "Items", "Received"]
           and "Spent (EGP)" in [c.value for c in wb["By department"][1]]
           and {r[0] for r in wb["By department"].iter_rows(min_row=2, values_only=True)} - {"Total"} == {"Sewing"})
        for who in (req, board):
            ok("%s: page and Excel refused" % who["role"],
               GET(who, "/procurement/monthly-report").status_code == 403
               and GET(who, "/procurement/monthly-report.xlsx").status_code == 403)
        conn.execute("UPDATE pr_items SET item='=HYPERLINK(\"x\")' WHERE pr_id=?", (a,))
        conn.commit()
        x = GET(cfo, "/procurement/monthly-report.xlsx?month=2026-11")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        ok("Excel: typed text cannot become a formula",
           not [c for row in wb["Items"].iter_rows(values_only=True) for c in row
                if isinstance(c, str) and c.startswith("=")])
        conn.execute("UPDATE pr_items SET item='Thread' WHERE pr_id=? AND seq=2", (a,))
        conn.execute("UPDATE pr_items SET item='Needle  DBx1' WHERE pr_id=? AND seq=1", (a,))
        conn.commit()
        for lg in ("ar", "tr"):
            conn.execute("UPDATE users SET lang_pref=? WHERE id=?", (lg, cfo["id"]))
            conn.commit()
            r = GET(cfo, "/procurement/monthly-report?month=2026-11")
            ok("[%s] page renders, tab title translated" % lg, r.status_code == 200
               and "<title>Monthly report" not in r.get_data(as_text=True))
        conn.execute("UPDATE users SET lang_pref='en' WHERE id=?", (cfo["id"],))
        conn.commit()
        ok("an empty month renders", GET(cfo, "/procurement/monthly-report?month=2020-01").status_code == 200)

        print("\n--- 4. department managers --------------------------------------")
        conn.execute("DELETE FROM proc_dept_managers")
        conn.commit()
        r = POST(cfo, "/procurement/monthly-report/managers", {"department": "Sewing", "username": "mr_req"})
        ok("non-admin cannot add", r.status_code == 403)
        r = POST(admin, "/procurement/monthly-report/managers", {"department": "Sewing", "username": "mr_req"})
        ok("admin adds", r.status_code == 302 and MR.managed(conn, "mr_req") == ["Sewing"])
        POST(admin, "/procurement/monthly-report/managers", {"department": "Sewing", "username": "mr_req"})
        ok("no duplicate row", conn.execute("SELECT COUNT(*) c FROM proc_dept_managers").fetchone()["c"] == 1)
        POST(admin, "/procurement/monthly-report/managers", {"department": "Nowhere", "username": "mr_req"})
        POST(admin, "/procurement/monthly-report/managers", {"department": "Sewing", "username": "ghost"})
        ok("unknown department / user refused",
           conn.execute("SELECT COUNT(*) c FROM proc_dept_managers").fetchone()["c"] == 1)
        ok("audited", conn.execute("SELECT COUNT(*) c FROM pr_events WHERE action='wf_dept_manager'")
           .fetchone()["c"] == 1)
        ok("now the requester may open his department", GET(req, "/procurement/monthly-report").status_code == 200)
        body = GET(admin, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)
        ok("admin page lists the mapping and the email switch state", "mr_req" in body and 'id="managers"' in body
           and "mrep.off" in body)
        rid = conn.execute("SELECT id FROM proc_dept_managers").fetchone()["id"]
        ok("non-admin cannot remove",
           POST(cfo, "/procurement/monthly-report/managers/%d/delete" % rid, {}).status_code == 403)
        POST(admin, "/procurement/monthly-report/managers/%d/delete" % rid, {})
        ok("admin removes", not MR.managed(conn, "mr_req"))
        conn.execute("INSERT INTO proc_dept_managers (department, username, created_at) VALUES ('Sewing','mr_mgr','x')")
        conn.commit()

        print("\n--- 5. automatic email ------------------------------------------")
        first = datetime(2026, 12, 1, 8, 0, tzinfo=CAIRO)
        ok("not due 07:59 on the 1st", MR.month_key(datetime(2026, 12, 1, 7, 59, tzinfo=CAIRO)) is None)
        ok("due 08:00 for the month that closed", MR.month_key(first) == "monthrep:2026-11")
        SENT.clear()
        ok("switched off: nothing", MR.maybe_send_monthly(first) is None and not SENT)
        conn.execute("INSERT INTO proc_settings (key, value) VALUES ('budget_monthly_report','1')")
        conn.commit()
        ok("07:59 still nothing", MR.maybe_send_monthly(datetime(2026, 12, 1, 7, 59, tzinfo=CAIRO)) is None)
        n = MR.maybe_send_monthly(first)
        to = {m["To"]: m for m in SENT}
        ok("sent at 08:00", n and n == len(SENT), (n, len(SENT)))
        ok("one recipient per message", all("," not in m["To"] for m in SENT))
        ok("recipients: admin, CFO (only_mine), CEO, storekeeper, manager",
           set(to) == {u["email"] for u in (admin, cfo, ceo, store, mgr)}, sorted(to))
        ok("board / plain requester / email-off left out",
           not ({board["email"], req["email"], fm["email"]} & set(to)))
        ok("second call: no-op", MR.maybe_send_monthly(first) is None and len(SENT) == n)

        def parts(msg):
            html = next(p for p in msg.walk() if p.get_content_type() == "text/html").get_content()
            att = [p for p in msg.walk() if p.get_filename()]
            return html, att
        html, att = parts(to[mgr["email"]])
        ok("manager's email in Arabic, right to left", "تقرير المشتريات الشهري" in to[mgr["email"]]["Subject"]
           and 'dir="rtl"' in html, to[mgr["email"]]["Subject"])
        ok("...with the Excel attached", len(att) == 1 and att[0].get_filename()
           == "procurement_monthly_report_2026-11.xlsx")
        wb = openpyxl.load_workbook(io.BytesIO(att[0].get_content()))
        ok("...for his department only", {r[0] for r in wb["By department"].iter_rows(min_row=2, values_only=True)}
           <= {"Sewing", "Total"} and "Cutting" not in html)
        ok("CEO's email in Turkish", "Aylık satın alma raporu" in to[ceo["email"]]["Subject"])
        html, att = parts(to[store["email"]])
        ok("storekeeper's email: no amount", not [a for a in AMOUNTS if a in html] and "Blade" in html,
           [a for a in AMOUNTS if a in html])
        wb = openpyxl.load_workbook(io.BytesIO(att[0].get_content()))
        ok("...nor in his attachment", "Spent (EGP)" not in [c.value for c in wb["By department"][1]])
        html, _ = parts(to[cfo["email"]])
        ok("CFO's email: all departments with amounts and the link",
           "Cutting" in html and "2,780" in html and "/procurement/monthly-report?month=2026-11" in html)
        bells = conn.execute("SELECT target_user, title, link FROM notifications WHERE title LIKE 'Monthly report ready%'").fetchall()
        ok("one bell row per recipient, email off included",
           sorted(b["target_user"] for b in bells) == sorted(u["username"] for u in (admin, cfo, ceo, store, mgr, fm))
           and all(b["link"].endswith("month=2026-11") for b in bells), len(bells))
        ok("bell text in Arabic / Turkish",
           localise("Monthly report ready: 2026-11", "The procurement report for 2026-11 is ready.", "ar")
           == ("التقرير الشهري جاهز: 2026-11", "تقرير المشتريات لشهر 2026-11 جاهز.")
           and localise("Monthly report ready: 2026-11", "", "tr")[0] == "Aylık rapor hazır: 2026-11")
        SENT.clear()
        late = datetime(2027, 1, 3, 10, 0, tzinfo=CAIRO)
        ok("3rd of the next month still sends a month never claimed",
           MR.maybe_send_monthly(late) and SENT and conn.execute(
               "SELECT 1 FROM proc_job_runs WHERE job='monthrep:2026-12'").fetchone())
        ok("in the scheduler pass after the weekly digest",
           [x for x, _ in S._sweeps()].index("monthly_report")
           == [x for x, _ in S._sweeps()].index("weekly_digest") + 1)

        SENT.clear()
        jobs = conn.execute("SELECT COUNT(*) c FROM proc_job_runs").fetchone()["c"]
        r = POST(admin, "/procurement/monthly-report/send-me", {"month": "2026-11"})
        ok("send me now: only the admin, no claim", r.status_code == 302 and [m["To"] for m in SENT]
           == [admin["email"]] and conn.execute("SELECT COUNT(*) c FROM proc_job_runs").fetchone()["c"] == jobs)
        ok("...admins only", POST(cfo, "/procurement/monthly-report/send-me", {"month": "2026-11"}).status_code == 403)

        print("\n--- 6. sidebar + search -----------------------------------------")
        ent = [it for sec in NAV for it in sec["items"] if it[0] == "proc_monthly"]
        ok("one sidebar entry in the insight band", len(ent) == 1 and ent[0][3] == "approvals.monthly_report"
           and ent[0][5] == "nav.b_insight")

        def in_nav(u):
            g.pop("user", None)
            return any(it[0] == "proc_monthly" for sec in visible_nav_for(u) for it in sec["items"])
        ok("shown to finance, warehouse, mapped manager", in_nav(cfo) and in_nav(store) and in_nav(mgr))
        ok("hidden from a plain requester and the board", not in_nav(req) and not in_nav(board))

        class _BrokenConn:                       # e.g. the table missing on PostgreSQL
            rolled = False

            def execute(self, *a):
                raise RuntimeError("no such table")

            def rollback(self):
                _BrokenConn.rolled = True

            def close(self):
                pass
        real_get_db, MR.get_db = MR.get_db, lambda: _BrokenConn()
        try:
            hidden = MR.nav_hidden(req)
        finally:
            MR.get_db = real_get_db
        ok("a failed sidebar check hides the entry and rolls back the shared connection",
           hidden == ("proc_monthly",) and _BrokenConn.rolled)
        hit = lambda u: any(h["url"].endswith("/procurement/monthly-report")      # noqa: E731
                            for h in GET(u, "/search?q=monthly%20report").get_json()["results"])
        ok("global search finds it for the CFO, not for a plain requester", hit(cfo) and not hit(req))

        print("\n--- 7. i18n -----------------------------------------------------")
        shipped = {}
        for lg in ("en", "ar", "tr"):
            raw = (REPO / "app" / "static" / "i18n" / ("%s.json" % lg)).read_bytes()
            ok("%s.json keeps CRLF" % lg, raw.count(b"\r\n") == raw.count(b"\n"))
            shipped[lg] = json.loads(raw.decode("utf-8"))
        own = [k for k in shipped["en"] if k.startswith("mrep.")]
        ok("%d mrep.* keys, the same set in en/ar/tr" % len(own), own and all(
            {k for k in shipped[lg] if k.startswith("mrep.")} == set(own) for lg in ("ar", "tr")))
        arabic = re.compile(r"[؀-ۿ]")
        ok("every Arabic value is Arabic", not [k for k in own if not arabic.search(shipped["ar"][k])])
        keys = set()
        for u in (admin, store):
            keys |= set(I18N_KEY.findall(GET(u, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)))
        missing = [k for k in sorted(keys) if any(k not in shipped[lg] for lg in ("en", "ar", "tr"))]
        ok("all %d data-i18n keys on the page are shipped" % len(keys), not missing, missing)
        flashes = user_facing_strings(REPO / "app" / "routes" / "approvals_monthly.py")
        ok("every flash of the routes has ar + tr", flashes and all(
            MESSAGES.get(s, {}).get("ar") and MESSAGES.get(s, {}).get("tr") for s in flashes),
           [s for s in flashes if s not in MESSAGES])

        print("\n--- 8. PostgreSQL-safe SQL --------------------------------------")
        src = (REPO / "app" / "approvals" / "monthly_report.py").read_text(encoding="utf-8")
        sqls = re.findall(r'"((?:SELECT|FROM|WHERE|INSERT|DELETE|AND|GROUP|LEFT|CREATE)[^"]*)"', src)
        ok("no SQLite-only functions", sqls and not re.search(
            r"julianday|strftime\(|datetime\(|\bdate\(|ifnull|group_concat|printf\(", " ".join(sqls), re.I))
        pg, ignore = _translate_sql("INSERT OR IGNORE INTO proc_job_runs (job, ran_at) VALUES (?,?)")
        ok("the claim is an INSERT OR IGNORE (ON CONFLICT DO NOTHING on PostgreSQL)", ignore and "%s" in pg, pg)
        pg, _ = _translate_sql("SELECT id FROM pr_requests WHERE status <> 'draft' AND "
                               + MR.charge_month_sql() + " = ?")
        ok("the charge-month query translates", "%s" in pg and "?" not in pg, pg)
        ok("new table has an id primary key", "id INTEGER PRIMARY KEY AUTOINCREMENT" in MR.DDL)
        conn.close()

    print("\n================ %d passed, %d failed ================" % (len(PASS) - len(FAIL), len(FAIL)))
    for f in FAIL:
        print("  FAILED: " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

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
PostgreSQL-safe SQL; the live report (the running month by default, "day X of N",
comparisons with last month, trend, top items, suppliers, pipeline, requests table,
the keyed stamp that moves on a new request and never carries an amount, the
quantities-only view of every new section, the nine Excel sheets, a constant query
count, the page script parsing under node); a year and all months (period argument, sums
over months, month-by-month rows, no comparison, quantities only, Excel By month, stamp,
query count) and the compact requests list. SMTP is stubbed: no connection is ever opened.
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
        ok("bad or future month argument falls back to the running month",
           MR.month_arg("2026-13", datetime(2026, 12, 3, tzinfo=CAIRO)) == "2026-12"
           and MR.month_arg("2027-05", datetime(2026, 12, 3, tzinfo=CAIRO)) == "2026-12"
           and MR.month_arg("2026-11", datetime(2026, 12, 3, tzinfo=CAIRO)) == "2026-11"
           and MR.month_arg("x';--") == MR.current())
        ok("days in a month", MR.ndays("2026-02") == 28 and MR.ndays("2028-02") == 29 and MR.ndays("2026-12") == 31)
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
        gid, _ = pr("Gate", "pending", 400, bm=None)                               # priced, not past the gate
        ok("gate off: a priced pending request is reserved",
           near({r["department"]: r for r in MR.report(conn, "2026-11")["rows"]}["Gate"]["reserved"], 400))
        conn.execute("INSERT INTO proc_settings (key, value) VALUES (?, ?)", ("budget_monthly_control", "1"))
        conn.commit()
        ok("gate on: only what passed the gate is reserved (as budget_status)",
           near({r["department"]: r for r in MR.report(conn, "2026-11")["rows"]}["Gate"]["reserved"], 0)
           and near({r["department"]: r for r in MR.report(conn, "2026-11")["rows"]}["Sewing"]["reserved"], 1000))
        conn.execute("DELETE FROM proc_settings WHERE key = ?", ("budget_monthly_control",))
        conn.execute("DELETE FROM pr_requests WHERE id = ?", (gid,))
        conn.commit()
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
        ok("a manager's view: his departments only, quiet ones listed, biggest spender first",
           [r["department"] for r in m["rows"]] == ["Sewing", "Quality"])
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
           wb.sheetnames == ["Summary KPIs", "By department", "Daily trend", "Top items", "Suppliers",
                             "Pipeline", "Requests", "Items", "Received"]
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

        print("\n--- 9. the live report: sections, comparisons, stamp, speed -----")
        conn.execute("UPDATE pr_items SET vendor='Acme Needles Co' WHERE pr_id=? AND seq=1", (a,))
        conn.execute("UPDATE pr_items SET vendor='Thread House' WHERE pr_id=? AND seq=2", (a,))
        for po, ven in (("PO-MR1", "Acme Needles Co"), ("PO-MR2", "Thread House")):
            conn.execute("INSERT INTO pr_purchase_orders (pr_id, po_no, vendor, issued_at) VALUES (?,?,?,?)",
                         (a, po, ven, "2026-11-06 09:00:00"))
        rsv = conn.execute("SELECT id FROM pr_requests WHERE status='pending' AND pricing_status='priced' "
                           "AND department='Sewing'").fetchone()["id"]
        conn.execute("UPDATE pr_requests SET current_seq=2 WHERE id=?", (rsv,))
        conn.execute("INSERT INTO pr_steps (pr_id, seq, stage, status) VALUES (?,1,'purchasing','approved')", (rsv,))
        conn.execute("INSERT INTO pr_steps (pr_id, seq, stage, status) VALUES (?,2,'cfo','pending')", (rsv,))
        conn.commit()
        octo, _ = pr("Sewing", "approved", 1000, rdate="2026-10-10")              # last month, for the comparison
        v = MR.report(conn, "2026-11")
        rows = {r["department"]: r for r in v["rows"]}
        ok("departments sorted by spend (Cutting 5,000 before Sewing 2,780)",
           [r["department"] for r in v["rows"]] == ["Cutting", "Sewing"], [r["department"] for r in v["rows"]])
        ok("vs last month: spent +678% overall, Sewing +178%, Cutting new",
           v["vs"]["spent"]["pct"] == 678 and rows["Sewing"]["vs_spent"]["pct"] == 178
           and rows["Cutting"]["vs_spent"]["dir"] == "new", (v["vs"]["spent"], rows["Sewing"]["vs_spent"]))
        ok("vs last month: requests 6 against 1", v["vs"]["requests"]["diff"] == 5
           and v["vs"]["requests"]["prev"] == 1, v["vs"]["requests"])
        ok("waiting = the two pending", v["totals"]["waiting"] == 2 and rows["Sewing"]["waiting"] == 2)
        ok("purchase orders: two POs of one request", v["totals"]["pos"] == 2 and rows["Sewing"]["pos"] == 2)
        ok("received lines counted", v["totals"]["received_lines"] == 2 and v["vs"]["receipts"]["prev"] == 0,
           (v["totals"]["received_lines"], v["vs"]["receipts"]))
        tr = v["trend"]
        ok("trend: a closed month runs to its last day", not v["is_current"] and v["day"] == 30
           and tr["days"] == 30 and len(tr["spent"]) == 30 and None not in tr["spent"])
        ok("trend: cumulative spend by day (500 on day 1, 7,780 from day 5)", near(tr["spent"][0], 500)
           and near(tr["spent"][3], 500) and near(tr["spent"][4], 7780) and near(tr["spent"][29], 7780), tr["spent"][:6])
        ok("trend: last month cumulative (on this month's 30 days) and the budget line",
           len(tr["prev"]) == 30 and near(tr["prev"][9], 1000)
           and near(tr["prev"][29], 1000) and near(tr["budget"], 10000))
        ok("trend: requests raised per day", sum(x or 0 for x in tr["requests"]) == 6 and tr["requests"][4] == 4,
           tr["requests"][:6])
        top = v["top_items"]
        ok("top items by value: Blade first, average price, departments",
           top[0]["item"] == "Blade" and near(top[0]["egp"], 5000) and near(top[0]["avg"], 5000 / 3)
           and top[0]["departments"] == ["Cutting"], top[:2])
        sup = {s["name"]: s for s in v["suppliers"]}
        ok("suppliers from the line vendor, POs per supplier, shares",
           near(sup["Acme Needles Co"]["egp"], 1140) and sup["Acme Needles Co"]["pos"] == 1
           and near(sup["Thread House"]["egp"], 1140) and near(sup[""]["egp"], 5500)
           and abs(sum(s["share"] for s in v["suppliers"]) - 100) < 0.5, v["suppliers"])
        pipe = {p["key"]: p for p in v["pipeline"]}
        ok("pipeline: the ladder stage now, then the statuses",
           pipe.get("cfo", {}).get("n") == 1 and pipe["cfo"]["stage"] and pipe.get("pending", {}).get("n") == 1
           and pipe["deferred"]["n"] == 1 and pipe["approved"]["n"] == 1 and pipe["po_issued"]["n"] == 1
           and pipe["received"]["n"] == 1 and pipe["received"]["group"] == "done"
           and sum(p["n"] for p in v["pipeline"]) == 6, v["pipeline"])
        rq = {r["id"]: r for r in v["requests"]}
        ok("requests table: every request of the month, stage, lines, value",
           len(rq) == 6 and rq[rsv]["stage"] == "cfo" and rq[a]["lines"] == 2 and near(rq[a]["egp"], 2280)
           and rq[a]["requester"] and octo not in rq)
        q = MR.report(conn, "2026-11", None, money=False)
        ok("quantities only: no money section, no money key, ranked by count / quantity",
           q["suppliers"] == [] and "spent" not in q["trend"] and "spent" not in q["vs"]
           and all(r["egp"] is None for r in q["requests"]) and all(i["egp"] is None and i["avg"] is None
                                                                   for i in q["top_items"])
           and q["top_items"][0]["item"] == "Needle  DBx1"
           and [r["department"] for r in q["rows"]] == ["Sewing", "Cutting"], [i["item"] for i in q["top_items"]])

        body = GET(cfo, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)
        need = ("mrep.s_trend\"", "mrep.by_dept", "mrep.s_top_value", "mrep.s_suppliers", "mrep.s_pipeline",
                "mrep.s_requests", "mrep.items\"", "Acme Needles Co", "PR-MR001", "/procurement/pr/%d" % a,
                "mrep.closed", "+178%")
        ok("CFO page: every section, suppliers, the comparison", not [n for n in need if n not in body],
           [n for n in need if n not in body])
        ok("no Python object leaks into the page", "built-in method" not in body and "<bound method" not in body)
        body = GET(mgr, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)
        ok("manager page: the sections, his department's figures only", "mrep.s_suppliers" in body
           and "Acme Needles Co" in body and "Blade" not in body and "5,000" not in body and "PR-MR001" in body)
        body = GET(store, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)
        ok("storekeeper page: count chart, top by quantity, pipeline, requests",
           "mrep.s_trend_n" in body and "mrep.s_top_qty" in body and "mrep.s_pipeline" in body
           and "PR-MR001" in body)
        leak = [x for x in AMOUNTS + ("7,780", "5,500", "1,640", "Acme Needles Co", "Thread House",
                                       "mrep.s_suppliers", "mrep.c_value", "mrep.k_spent", "+178%")
                if x in body]
        ok("...no amount, no supplier total, no money column", not leak, leak)
        data = json.loads(re.search(r'<script type="application/json" id="mr-data">(.*?)</script>', body, re.S).group(1))
        ok("...and none in the chart data", set(data["trend"]) == {"days", "upto", "requests"})
        x = GET(store, "/procurement/monthly-report.xlsx?month=2026-11")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        cells = [c for ws in wb for row in ws.iter_rows(values_only=True) for c in row if c is not None]
        ok("storekeeper Excel: the sections, no Suppliers sheet, no amount",
           wb.sheetnames == ["Summary KPIs", "By department", "Daily trend", "Top items", "Pipeline",
                             "Requests", "Items", "Received"]
           and not [c for c in cells if isinstance(c, str) and ("EGP" in c or "Acme" in c)]
           and not [c for c in cells if isinstance(c, (int, float)) and c in (2780, 7780, 5000, 2280, 1140, 5500)],
           wb.sheetnames)
        x = GET(cfo, "/procurement/monthly-report.xlsx?month=2026-11")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        sup_rows = list(wb["Suppliers"].iter_rows(min_row=2, values_only=True))
        ok("CFO Excel: summary, daily trend, suppliers, pipeline, requests",
           ("Spent (EGP)", 7780, 1000) in [tuple(r[:3]) for r in wb["Summary KPIs"].iter_rows(values_only=True)]
           and wb["Daily trend"].max_row == 31 and any(r[0] == "Acme Needles Co" for r in sup_rows)
           and ("CFO", 1) in [tuple(r) for r in wb["Pipeline"].iter_rows(values_only=True)]
           and wb["Requests"].max_row == 7, [tuple(r) for r in wb["Pipeline"].iter_rows(values_only=True)])

        # the running month: the default view, labelled, and live
        cur = MR.current()
        today = datetime.now(CAIRO).strftime("%Y-%m-%d")
        r = GET(cfo, "/procurement/monthly-report")
        body = r.get_data(as_text=True)
        ok("no month given: the running month, 'so far — day X of N'", r.status_code == 200
           and MR.label(cur) in body and "mrep.so_far" in body and "mrep.closed" not in body
           and ">%d</bdi> <span data-i18n=\"mrep.of\"" % datetime.now(CAIRO).day in body)
        ok("...next month disabled, last updated in Cairo time", 'aria-disabled="true"' in body
           and "CLT</bdi>" in body)
        cv = MR.report(conn, cur)
        ok("running month trend stops today", cv["is_current"] and cv["day"] == datetime.now(CAIRO).day
           and (cv["day"] == cv["ndays"] or cv["trend"]["spent"][-1] is None))

        def stamp(u, month=cur):
            resp = GET(u, "/procurement/monthly-report/stamp?month=" + month)
            return resp.status_code, (resp.get_json() or {}), resp.get_data(as_text=True)
        code, j1, raw1 = stamp(cfo)
        _, s1, _ = stamp(store)
        ok("stamp: JSON with a short keyed hash", code == 200 and set(j1) == {"month", "stamp"}
           and re.fullmatch(r"[0-9a-f]{20}", j1["stamp"]) and j1["month"] == cur)
        ok("stamp refused to a reader with no scope", stamp(req)[0] == 403)
        new, _ = pr("Sewing", "pending", 4321.5, [("Pins", "Box", 3, 1440.5)], rdate=today)
        _, j2, raw2 = stamp(cfo)
        _, s2, raw_s = stamp(store)
        ok("a new request moves the stamp (finance and warehouse)", j2["stamp"] != j1["stamp"]
           and s2["stamp"] != s1["stamp"])
        ok("...and the stamp carries no amount", "4321" not in raw2 + raw_s and "4,321" not in raw2 + raw_s)
        conn.execute("UPDATE pr_requests SET total=9999 WHERE id=?", (new,))
        conn.commit()
        ok("a price change moves the money reader's stamp only",
           stamp(cfo)[1]["stamp"] != j2["stamp"] and stamp(store)[1]["stamp"] == s2["stamp"])
        pr("Cutting", "pending", 10, rdate=today)            # another department, whatever the running month is
        ok("the manager's stamp follows his departments only",
           stamp(mgr)[1]["stamp"] != MR.stamp(conn, cur, None, True))
        body = GET(cfo, "/procurement/monthly-report").get_data(as_text=True)
        ok("the page shows the new request at once (no cache)", "PR-MR%03d" % seq[0] in body)

        # speed: a handful of aggregate queries, whatever the number of requests
        from app.routes import approvals_monthly as RM

        class _Count:
            def __init__(self, c):
                object.__setattr__(self, "_c", c)

            def execute(self, sql, params=()):
                N[0] += 1
                return self._c.execute(sql, params)

            def __getattr__(self, k):
                return getattr(object.__getattribute__(self, "_c"), k)
        for _ in range(40):
            pr("Cutting", "approved", 10, [("Tape", "Roll", 1, 10)], rdate="2026-11-12")
        real = RM.get_db
        N = [0]
        RM.get_db = lambda: _Count(real())
        try:
            ok("page renders", GET(cfo, "/procurement/monthly-report?month=2026-11").status_code == 200)
            n_page = N[0]
            N[0] = 0
            GET(cfo, "/procurement/monthly-report/stamp?month=2026-11")
            n_stamp = N[0]
        finally:
            RM.get_db = real
        ok("query count is a small constant: page %d (<= 16), stamp %d (<= 4)" % (n_page, n_stamp),
           0 < n_page <= 16 and 0 < n_stamp <= 4)

        # the inline script parses (node --check)
        import shutil
        import subprocess
        node = shutil.which("node")
        js = "\n".join(s for s in re.findall(r"<script>(.*?)</script>", GET(cfo, "/procurement/monthly-report")
                                             .get_data(as_text=True), re.S) if "mr-data" in s)
        if node:
            f = TMP / "mrep.js"
            f.write_text(js, encoding="utf-8")
            res = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            ok("the page script is valid JavaScript", js and res.returncode == 0, res.stderr[:300])
        else:
            print("  SKIP  node not installed: JavaScript syntax not checked")
        keys = set()
        for u in (cfo, store, mgr):
            keys |= set(I18N_KEY.findall(GET(u, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)))
        missing = [k for k in sorted(keys) if any(k not in shipped[lg] for lg in ("en", "ar", "tr"))]
        ok("every data-i18n key of the new sections is shipped (%d keys)" % len(keys), not missing, missing)
        ok("pipeline labels have Arabic text", all(arabic.search(shipped["ar"]["mrep.p_" + k])
                                                  for k in ("hold", "pending", "budget_review", "deferred")))

        print("\n--- 10. review fixes ---------------------------------------------")
        from app.approvals import constants as C
        nolabel = [(s, lg) for s in C.STAGE_LABELS for lg in ("en", "ar", "tr")
                   if "proc.analytics.stg." + s not in shipped[lg] and "mrep.p_" + s not in shipped[lg]]
        ok("every ladder stage has a pipeline label in 3 languages (the board too)", not nolabel, nolabel)
        early = MR.report(conn, "2026-11", now=datetime(2026, 11, 5, 12, tzinfo=CAIRO))
        ok("running month on the 5th: compared with 1-5 October, not all of it",
           early["same_days"] and early["vs"]["spent"]["prev"] == 0 and early["vs"]["spent"]["dir"] == "new"
           and early["vs"]["requests"]["prev"] == 0 and early["vs"]["pos"] is None
           and early["vs"]["exceptions"] is None, early["vs"])
        wb = openpyxl.load_workbook(io.BytesIO(MR.xlsx(early)))
        ok("...and the Excel says so", wb["Summary KPIs"]["C1"].value == "Previous month, same days")
        mid = MR.report(conn, "2026-11", now=datetime(2026, 11, 15, 12, tzinfo=CAIRO))
        ok("...on the 15th the 10 October order is in", near(mid["vs"]["spent"]["prev"], 1000)
           and mid["vs"]["requests"]["prev"] == 1 and mid["vs"]["approved"]["prev"] == 1, mid["vs"]["spent"])
        end = MR.report(conn, "2026-11", now=datetime(2026, 11, 30, 12, tzinfo=CAIRO))
        ok("...on the last day: all of October, every comparison back", not end["same_days"]
           and near(end["vs"]["spent"]["prev"], 1000) and end["vs"]["pos"] is not None)
        if datetime.now(CAIRO).day < MR.ndays(cur):
            body = GET(cfo, "/procurement/monthly-report").get_data(as_text=True)
            ok("running-month page labels the comparison 'same days'", "mrep.c_vs_same_days" in body
               and 'data-i18n="mrep.c_vs_last"' not in body)
        oct31, _ = pr("Cutting", "approved", 200, rdate="2026-10-31")
        tp = MR.report(conn, "2026-11")["trend"]["prev"]
        ok("a 31-day last month folds its 31st into day 30", len(tp) == 30 and near(tp[28], 1000)
           and near(tp[29], 1200), tp[-3:])
        conn.execute("DELETE FROM pr_requests WHERE id=?", (oct31,))
        conn.execute("INSERT INTO proc_budgets (department, period, currency, amount, created_at) "
                     "VALUES ('Cutting','2026-11','EGP',0,'2026-11-01')")
        conn.commit()
        z = MR.report(conn, "2026-11", ["Cutting"])
        ok("a zero budget with spend reads 100% used in the total as in the row",
           z["totals"]["pct"] == 100 and z["totals"]["state"] == "crit" and z["rows"][0]["pct"] == 100, z["totals"])
        conn.execute("DELETE FROM proc_budgets WHERE department='Cutting'")
        conn.commit()
        ok("a year-0 month falls back instead of crashing", MR.month_arg("0000-05") == MR.current()
           and GET(cfo, "/procurement/monthly-report?month=0001-01").status_code == 200
           and GET(cfo, "/procurement/monthly-report/stamp?month=0000-01").status_code == 200)
        from app.ut import core as UT
        calls, real_cached = [0], UT.cached

        def counting(c, texts, lang):
            calls[0] += 1
            return real_cached(c, texts, lang)
        conn.execute("UPDATE pr_requests SET title='Spare parts for the sewing line ' || id")   # words, not codes
        conn.execute("UPDATE users SET lang_pref='ar' WHERE id=?", (cfo["id"],))
        conn.commit()
        UT.cached = counting
        seen, real_prime = [], RM._prime_titles
        try:
            for prime in (real_prime, lambda *a: None):           # with the fix, then without it
                RM._prime_titles = prime
                calls[0] = 0
                g.pop("_ut_memo", None)
                r = GET(cfo, "/procurement/monthly-report?month=2026-11")
                seen.append((r.status_code, calls[0]))
        finally:
            RM._prime_titles = real_prime
            UT.cached = real_cached
            conn.execute("UPDATE users SET lang_pref='en' WHERE id=?", (cfo["id"],))
            conn.commit()
        ok("request titles: one translation-cache lookup for the page, not one per title %s" % seen,
           seen[0] == (200, 1) and seen[1][1] > 20)

        print("\n--- 11. a year and all months; the compact requests list ----------")
        now = datetime(2026, 12, 3, tzinfo=CAIRO)
        ok("period argument: 'all', a started year, else the running month",
           MR.month_arg("all", now) == "all" and MR.month_arg(" ALL ", now) == "all"
           and MR.month_arg("2026", now) == "2026" and MR.month_arg("2025", now) == "2025"
           and MR.month_arg("2027", now) == "2026-12" and MR.month_arg("1999", now) == "2026-12"
           and MR.month_arg("20255", now) == "2026-12" and MR.month_arg("all'--", now) == "2026-12")
        ok("period labels", MR.label("all") == "All months" and MR.label("2025", "ar") == "سنة 2025"
           and MR.label("2025", "tr") == "2025 yılı" and MR.is_range("2025") and not MR.is_range("2025-03"))
        b1, _ = pr("RangeDept", "approved", 1000, [("Bolt", "Pcs", 10, 100)], rdate="2025-03-10")
        b2, _ = pr("RangeDept", "approved", 2000, [("Bolt", "pcs", 5, 400)], rdate="2025-05-04")
        pr("RangeDept", "pending", 500, rdate="2025-05-20")
        for per, amt in (("2025-03", 3000), ("2025-05", 4000), ("2025", 99999)):
            conn.execute("INSERT INTO proc_budgets (department, period, currency, amount, created_at) "
                         "VALUES ('RangeDept',?,'EGP',?,'2025-01-01')", (per, amt))
        conn.execute("INSERT INTO pr_grn (grn_no, pr_id, seq, lines_json, accepted_qty, created_at) "
                     "VALUES ('GRN-R1',?,1,'[]',0,'2025-05-31 22:30:00')", (b2,))   # 00:30 1 June Cairo
        conn.commit()
        y = MR.report(conn, "2025")
        rd = {r["department"]: r for r in y["rows"]}.get("RangeDept") or {}
        ok("year: spent, requests, approved summed over its months", near(rd.get("spent"), 3000)
           and rd.get("requests") == 3 and rd.get("approved") == 2 and near(rd.get("reserved"), 500), rd)
        ok("year: budget = the monthly rows inside it (the yearly row ignored)", near(rd.get("budget"), 7000)
           and rd.get("remaining") == 3500, (rd.get("budget"), rd.get("remaining")))
        ok("year: items summed across months", len(rd["items"]) == 1 and near(rd["items"][0]["qty"], 15)
           and near(rd["items"][0]["egp"], 3000) and rd["items"][0]["requests"] == 2, rd["items"])
        bm = y["by_month"]
        ok("year: one row per month Jan..Dec, newest first", [x["month"] for x in bm]
           == ["2025-%02d" % k for k in range(12, 0, -1)], [x["month"] for x in bm][:3])
        bmm = {x["month"]: x for x in bm}
        ok("by month: May 2 requests / 1 approved / 2,000, March 1,000, the June receipt",
           bmm["2025-05"]["requests"] == 2 and bmm["2025-05"]["approved"] == 1 and near(bmm["2025-05"]["spent"], 2000)
           and near(bmm["2025-03"]["spent"], 1000) and bmm["2025-06"]["receipts"] == 1
           and bmm["2025-05"]["receipts"] == 0 and sum(x["requests"] for x in bm) == 3, bmm["2025-05"])
        ok("by month: change vs the month before (April nothing -> May new; June -100%)",
           bmm["2025-05"]["vs_spent"]["dir"] == "new" and bmm["2025-06"]["vs_spent"]["pct"] == -100
           and bmm["2025-01"]["vs_spent"] is None, (bmm["2025-05"]["vs_spent"], bmm["2025-06"]["vs_spent"]))
        ok("year: trend per month with a running total", y["trend"]["months"][0] == "2025-01"
           and near(y["trend"]["cum"][-1], 3000) and near(y["trend"]["spent"][4], 2000) and "days" not in y["trend"])
        ok("a range has no comparison: every vs is None, rows too",
           y["range"] and all(x is None for x in y["vs"].values()) and "spent" in y["vs"]
           and all(r["vs_spent"] is None for r in y["rows"]) and not y["same_days"], y["vs"])
        ok("year = the sum of its single months (spent, requests)",
           near(sum(MR.report(conn, "2026-%02d" % k)["totals"]["spent"] for k in range(1, 13)),
                MR.report(conn, "2026")["totals"]["spent"])
           and sum(MR.report(conn, "2026-%02d" % k)["totals"]["requests"] for k in range(1, 13))
           == MR.report(conn, "2026")["totals"]["requests"])
        al = MR.report(conn, "all")
        ok("all months: every year since 2025, oldest data month .. this month",
           al["totals"]["requests"] == sum(MR.report(conn, str(k))["totals"]["requests"]
                                           for k in range(2025, int(MR.current()[:4]) + 1))
           and al["by_month"][-1]["month"] == "2025-03" and al["by_month"][0]["month"] == MR.current()
           and al["span"] == ("2025-03", MR.current()), al["span"])
        qy = MR.report(conn, "2025", None, money=False)
        ok("quantities only: no amount in the range sections",
           all(x["spent"] is None and x["cum"] is None and x["vs_spent"] is None for x in qy["by_month"])
           and set(qy["trend"]) == {"months", "requests"} and qy["suppliers"] == [])
        ok("a manager's year: his departments only",
           {r["department"] for r in MR.report(conn, "2025", ["Sewing"])["rows"]} == {"Sewing"}
           and sum(x["requests"] for x in MR.report(conn, "2025", ["Sewing"])["by_month"]) == 0)

        body = GET(cfo, "/procurement/monthly-report?month=2025").get_data(as_text=True)
        need = ('id="by-month"', "mrep.s_by_month", "?month=2025-05", "3,000", "7,000", "mrep.s_trend_m\"",
                "mrep.range_note", '<option value="2025" selected>', 'id="mr-seg"', "mrep.p_all")
        ok("CFO year page: month by month, links to the months, totals, the picker",
           not [n for n in need if n not in body], [n for n in need if n not in body])
        ok("...no 'vs last month' anywhere on a range", "mrep.c_vs_last" not in body and "mrep.vs_last" not in body
           and "mrep.c_vs_same_days" not in body and "mrep.send_me" not in body)
        body = GET(cfo, "/procurement/monthly-report?month=all").get_data(as_text=True)
        ok("all-months page: 200, 'All months' selected, both years listed",
           'aria-current="page" data-i18n="mrep.p_all"' in body and "?month=2025-03" in body
           and "?month=" + MR.current() in body)
        body = GET(store, "/procurement/monthly-report?month=2025").get_data(as_text=True)
        leak = [x for x in ("3,000", "2,000", "7,000", "1,000", "mrep.c_spent", "mrep.c_vs_prev_month",
                            "mrep.k_spent", "mrep.c_cum") if x in re.sub(r"<script.*?</script>", "", body, flags=re.S)]
        ok("storekeeper year page: by month, no amount", "mrep.s_by_month" in body and "mrep.s_trend_mn" in body
           and not leak, leak)
        data = json.loads(re.search(r'<script type="application/json" id="mr-data">(.*?)</script>', body, re.S).group(1))
        ok("...and none in the chart data", set(data["trend"]) == {"months", "requests"} and len(data["mlabels"]) == 12)
        x = GET(store, "/procurement/monthly-report.xlsx?month=all")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        cells = [c for ws in wb for row in ws.iter_rows(values_only=True) for c in row if c is not None]
        ok("storekeeper Excel for all months: By month sheet, no amount, named for the period",
           "By month" in wb.sheetnames and "Daily trend" not in wb.sheetnames and "Suppliers" not in wb.sheetnames
           and not [c for c in cells if isinstance(c, str) and ("EGP" in c or "Spent" in c)]
           and not [c for c in cells if isinstance(c, (int, float)) and c in (3000, 2000, 7000)]
           and "procurement_monthly_report_all.xlsx" in x.headers.get("Content-Disposition", ""), wb.sheetnames)
        x = GET(cfo, "/procurement/monthly-report.xlsx?month=2025")
        wb = openpyxl.load_workbook(io.BytesIO(x.get_data()))
        bym = {r[0]: r for r in wb["By month"].iter_rows(min_row=2, values_only=True)}
        ok("CFO Excel for a year: By month with spend, no previous-month column, file name",
           bym.get("May 2025", ())[3:4] == (2000,) and len(list(bym)) == 12
           and wb["Summary KPIs"].max_column == 2
           and not [c.value for c in wb["By department"][1] if "Previous" in str(c.value)]
           and "procurement_monthly_report_2025.xlsx" in x.headers.get("Content-Disposition", ""),
           (bym.get("May 2025"), wb["Summary KPIs"].max_column))
        _, ja, _ = stamp(cfo, "all")
        _, jy, _ = stamp(cfo, "2025")
        ok("stamp for 'all' and a year", ja.get("month") == "all" and jy.get("month") == "2025"
           and re.fullmatch(r"[0-9a-f]{20}", ja.get("stamp", "")))
        pr("RangeDept", "pending", 10, rdate="2025-07-01")
        ok("...a new request in 2025 moves both", stamp(cfo, "all")[1]["stamp"] != ja["stamp"]
           and stamp(cfo, "2025")[1]["stamp"] != jy["stamp"] and stamp(store, "all")[0] == 200)
        conn.execute("UPDATE users SET lang_pref='ar' WHERE id=?", (cfo["id"],))
        conn.commit()
        r = GET(cfo, "/procurement/monthly-report?month=all")
        ok("Arabic all-months page renders", r.status_code == 200 and "كل الشهور" in r.get_data(as_text=True))
        conn.execute("UPDATE users SET lang_pref='en' WHERE id=?", (cfo["id"],))
        conn.commit()
        keys = set()
        for u, per in ((cfo, "all"), (store, "2025"), (mgr, "2025"), (admin, "all")):
            keys |= set(I18N_KEY.findall(GET(u, "/procurement/monthly-report?month=" + per).get_data(as_text=True)))
        missing = [k for k in sorted(keys) if any(k not in shipped[lg] for lg in ("en", "ar", "tr"))]
        ok("every data-i18n key of the range pages is shipped (%d keys)" % len(keys), not missing, missing)
        new_keys = ("mrep.p_all", "mrep.s_by_month", "mrep.f_search_ph", "mrep.more", "mrep.c_cum", "mrep.how_p")
        sh = {lg: json.loads((REPO / "app" / "static" / "i18n" / ("%s.json" % lg)).read_text(encoding="utf-8"))
              for lg in ("en", "ar", "tr")}
        ok("the new keys in en / ar (Arabic script) / tr", all(k in sh["en"] and k in sh["tr"]
                                                                and arabic.search(sh["ar"].get(k, "")) for k in new_keys))
        N[0] = 0
        RM.get_db = lambda: _Count(real())
        try:
            ok("all-months page renders", GET(cfo, "/procurement/monthly-report?month=all").status_code == 200)
            n_all = N[0]
            N[0] = 0
            GET(cfo, "/procurement/monthly-report/stamp?month=all")
            n_sall = N[0]
        finally:
            RM.get_db = real
        ok("query count for all months stays a small constant: page %d (<= 16), stamp %d (<= 4)"
           % (n_all, n_sall), 0 < n_all <= 16 and 0 < n_sall <= 4)
        SENT.clear()
        POST(admin, "/procurement/monthly-report/send-me", {"month": "all"})
        att = [p.get_filename() for m in SENT for p in m.walk() if p.get_filename()]
        ok("send me on a range emails the running month (the email is one month)",
           att == ["procurement_monthly_report_%s.xlsx" % MR.current()], att)

        # the requests list: the first rows, search, show more
        body = GET(cfo, "/procurement/monthly-report?month=2026-11").get_data(as_text=True)
        tbl = re.search(r'<table class="tbl mr-tbl" id="mr-reqs" data-cap="(\d+)">(.*?)</table>', body, re.S)
        trs = re.findall(r"<tr data-dept[^>]*>", tbl.group(2)) if tbl else []
        ok("requests list: %d rows, the first %s visible, the rest hidden until 'Show more'"
           % (len(trs), tbl and tbl.group(1)), tbl and tbl.group(1) == str(MR.REQ_VISIBLE) and len(trs) > 15
           and not [t for t in trs[:15] if " hidden" in t] and all(t.endswith(" hidden>") for t in trs[15:])
           and 'id="mr-more"' in body and 'id="mr-all-rows"' in body)
        ok("...a search box, a counter 'x of y', one dense line (title in a tooltip, no Lines column)",
           'id="mr-f-q"' in body and 'data-i18n-ph="mrep.f_search_ph"' in body and 'id="mr-count-t"' in body
           and 'class="mr-rq-title" dir="auto" title="' in body and "mrep.c_lines" not in body
           and 'data-q="pr-mr' in body)
        js = "\n".join(s for per in ("all", "2025", "2026-11") for s in re.findall(
            r"<script>(.*?)</script>", GET(cfo, "/procurement/monthly-report?month=" + per).get_data(as_text=True), re.S)
            if "mr-data" in s)
        if node:
            f = TMP / "mrep_range.js"
            f.write_text(js, encoding="utf-8")
            res = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            ok("the range page script is valid JavaScript", js and res.returncode == 0, res.stderr[:300])
        conn.close()

    print("\n================ %d passed, %d failed ================" % (len(PASS) - len(FAIL), len(FAIL)))
    for f in FAIL:
        print("  FAILED: " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

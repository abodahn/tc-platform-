# -*- coding: utf-8 -*-
"""
Savings tracker self-test — throwaway SQLite database, fake data only.
    python -m app.approvals.tests_savings

Requests are written as the procurement cycle leaves them (lines, quotations,
quote lines, discounts re-derived by the real services._reprice, market-check
rows, PO-revision snapshots, an agreement draw) and the report is read back.

Covered: competition per line (average / highest, same-supplier re-quote and
foreign-without-rate quotes ignored, dearer choice clamps to 0, single-source
skipped), total-only competition, discounts in a foreign currency converted with
the request's rate, market check vs negotiation split, negotiation from a PO
revision, agreement vs last price paid, cancelled requests never count, one
method per line (no double count), month / year / department / buyer roll-ups
and drill-down filters, a fixed number of queries whatever the number of
requests, the Excel export (formula guard), management-only permission (page
and workbook), sidebar + search wiring, the digest line for management only,
trilingual keys, PostgreSQL-safe SQL.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="savings_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"
config.Config.SMTP_HOST = ""                                # no email, ever

from flask import g                                         # noqa: E402

from app import create_app                                  # noqa: E402

app = create_app()
PASS, FAIL = [], []
I18N_KEY = re.compile(r'data-i18n(?:-ph|-title)?="([^"]+)"')


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra else ""))


def near(a, b):
    return abs(float(a) - float(b)) < 0.01


def main():
    now = datetime.now(timezone.utc)
    this_m = now.strftime("%Y-%m")
    prev_m = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    with app.app_context():
        from app.db import get_db, _translate_sql
        from app.approvals.schema import create_and_seed
        from app.approvals import services as svc
        from app.approvals import savings as S
        from app.approvals import digest as D
        from app.navigation import NAV
        from app.security import user_has_permission

        conn = get_db()
        create_and_seed(conn)
        conn.commit()

        def mkuser(username, role, lang="en"):
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, "
                "created_at, email, lang_pref) VALUES (?,?,?,?,1,'2026-01-01',?,?)",
                (username, "x", username.replace("_", " ").title(), role,
                 username + "@example.test", lang))
            conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        def client_as(user):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            return c

        def GET(cl, url):
            g.pop("user", None)
            return cl.get(url)

        admin = mkuser("sv_admin", "super_admin")
        cfo = mkuser("sv_cfo", "cfo")
        itadm = mkuser("sv_itadm", "it_director")
        buyer = mkuser("sv_buyer", "purchasing_manager")
        store = mkuser("sv_store", "storekeeper")

        seq = [0]

        def pr(title, lines, *, month=this_m, day=10, status="po_issued", cur="EGP", fx=1.0,
               vat=14.0, dept="Sewing", by="sv_buyer", single=None, hdisc=None, priced_at=None):
            seq[0] += 1
            approved = "%s-%02d 09:00:00" % (month, day)
            c = conn.execute(
                "INSERT INTO pr_requests (pr_no, title, requester, department, currency, fx_rate, "
                "tax_rate, total, status, is_active, approved_at, priced_at, priced_by, "
                "single_source_reason, disc_type, disc_value, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?)",
                ("PR-T%03d" % seq[0], title, "sv_req", dept, cur, fx, vat, 0, status, approved,
                 priced_at or approved, by, single, hdisc and hdisc[0], hdisc and hdisc[1], approved))
            pid = c.lastrowid
            ids = []
            for n, ln in enumerate(lines, start=1):
                c = conn.execute(
                    "INSERT INTO pr_items (pr_id, seq, item, item_id, qty, unit_price, est_cost, "
                    "disc_type, disc_value, agreement_line_id, vendor) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, n, ln.get("item", "Part %d" % n), ln.get("item_id"), ln["qty"], ln["unit"],
                     round(ln["qty"] * ln["unit"], 2), ln.get("dt"), ln.get("dv"),
                     ln.get("agr"), ln.get("vendor")))
                ids.append(c.lastrowid)
            net = svc._reprice(conn, pid)
            if net is None:
                net = sum(round(ln["qty"] * ln["unit"], 2) for ln in lines)
            conn.execute("UPDATE pr_requests SET total=? WHERE id=?", (net, pid))
            conn.commit()
            return pid, ids

        def quote(pid, vendor, lines=None, amount=None, chosen=False, cur="EGP", fx=None):
            c = conn.execute(
                "INSERT INTO pr_quotes (pr_id, vendor, amount, currency, fx_rate, is_chosen, "
                "content_b64, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (pid, vendor, 0, cur, fx, 1 if chosen else 0, "eA==", "2026-01-01 00:00:00"))
            qid = c.lastrowid
            tot = 0.0
            for item_id, qty, unit in (lines or []):
                conn.execute("INSERT INTO pr_quote_lines (quote_id, pr_item_id, unit_price, qty, "
                             "line_total) VALUES (?,?,?,?,?)", (qid, item_id, unit, qty, qty * unit))
                tot += qty * unit
            conn.execute("UPDATE pr_quotes SET amount=? WHERE id=?",
                         (amount if amount is not None else tot, qid))
            conn.commit()
            return qid

        print("\n--- 1. fixtures ------------------------------------------------")
        # A — competition per line; a same-supplier re-quote must be ignored
        a, (a1, a2) = pr("Thread cones", [{"qty": 10, "unit": 100, "vendor": "Alpha"},
                                          {"qty": 4, "unit": 50, "vendor": "Alpha"}], dept="Sewing")
        qa = quote(a, "Alpha", [(a1, 10, 100), (a2, 4, 50)], chosen=True)
        quote(a, "Beta", [(a1, 10, 120), (a2, 4, 60)])
        quote(a, "Gamma", [(a1, 10, 140)])
        quote(a, " alpha ", [(a1, 10, 400)])                         # same supplier, re-quoted
        conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=?", (qa, a))
        # B — USD request, 10% line discount, fx 50
        b, _ = pr("Imported needles", [{"qty": 2, "unit": 100, "dt": "pct", "dv": 10}],
                  cur="USD", fx=50.0, month=prev_m, dept="Maintenance")
        # C — market check found a cheaper offer, then the price fell below it
        c_, (c1,) = pr("Cutting blades", [{"qty": 10, "unit": 75}], dept="Cutting",
                       priced_at="%s-09 12:00:00" % this_m)
        conn.execute("INSERT INTO pr_market_checks (pr_id, line_id, query, ref_unit_price, currency, "
                     "status, best_price, diff_pct, created_at, done_at) VALUES "
                     "(?,?,?,?,?,?,?,?,?,?)", (c_, c1, "blade", 114.0, "EGP", "done", 91.2, -20.0,
                                               "%s-08 10:00:00" % this_m, "%s-08 10:05:00" % this_m))
        conn.execute("INSERT INTO pr_market_checks (pr_id, line_id, query, ref_unit_price, currency, "
                     "status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (c_, c1, "blade", 85.5, "EGP", "offline", "%s-09 12:00:00" % this_m))
        # D — PO revision lowered the price after the order went out
        d, (d1,) = pr("Boiler gasket", [{"qty": 5, "unit": 100}], dept="Maintenance", by="sv_cfo")
        conn.execute("INSERT INTO pr_po_revisions (pr_id, rev_no, snapshot_json, status, created_at) "
                     "VALUES (?,?,?,?,?)", (d, 1, json.dumps({"items": [{"id": d1, "qty": 5,
                                                                          "unit_price": 120}]}),
                                            "applied", "2026-01-01"))
        # E — agreement price vs the last price paid without one (P0, earlier)
        pr("Earlier buttons", [{"qty": 100, "unit": 0.6, "item_id": 77}], month=prev_m, day=2)
        e, _ = pr("Buttons on agreement", [{"qty": 1000, "unit": 0.5, "item_id": 77, "agr": 1}])
        # F — cancelled: never counts;  G — single-source: no competition
        pr("Cancelled order", [{"qty": 1, "unit": 1000, "dt": "val", "dv": 100}], status="cancelled")
        gg, (g1,) = pr("Sole supplier", [{"qty": 1, "unit": 500}], single="Only maker")
        qg = quote(gg, "Solo", [(g1, 1, 500)], chosen=True)
        quote(gg, "Other", [(g1, 1, 900)])
        conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=?", (qg, gg))
        # H — total-only quotations, compared request to request
        h, _ = pr("Forklift service", [{"qty": 1, "unit": 1000}], dept="Warehouse")
        quote(h, "X Co", amount=1000, chosen=True)
        quote(h, "Y Co", amount=1300)
        # I — the only other quote is foreign with no rate: unknown cost, not compared
        i_, (i1,) = pr("Spare motor", [{"qty": 1, "unit": 800}])
        qi = quote(i_, "Local", [(i1, 1, 800)], chosen=True)
        quote(i_, "Abroad", [(i1, 1, 30)], cur="USD", fx=None)
        conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=?", (qi, i_))
        # J — a dearer supplier chosen on purpose, with a discount on the same line
        j, (j1,) = pr("Fast delivery fabric", [{"qty": 1, "unit": 150, "dt": "val", "dv": 10}])
        qj = quote(j, "Quick", [(j1, 1, 140)], chosen=True)
        quote(j, "Slow", [(j1, 1, 100)])
        conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=?", (qj, j))
        # K — last year: outside this year's report
        pr("Old discount", [{"qty": 1, "unit": 1000, "dt": "val", "dv": 300}],
           month="%d-06" % (now.year - 1))
        # L — requester-typed title that would be a formula in Excel
        pr("=HYPERLINK(\"http://x\")", [{"qty": 1, "unit": 100, "dt": "val", "dv": 5}])
        # M — the same rival quoted twice (200, then a revised 110): one price per supplier
        m_, (m1,) = pr("Revised rival", [{"qty": 1, "unit": 100}], dept="Packing")
        qm = quote(m_, "Winner", [(m1, 1, 100)], chosen=True)
        quote(m_, "Beta", [(m1, 1, 200)])
        quote(m_, "beta", [(m1, 1, 110)])
        conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=?", (qm, m_))

        def mc_ref(pid, line, ref):
            conn.execute("INSERT INTO pr_market_checks (pr_id, line_id, query, ref_unit_price, "
                         "currency, status, created_at) VALUES (?,?,?,?,?,?,?)",
                         (pid, line, "q", ref, "EGP", "offline", "%s-08 10:00:00" % this_m))
        # N — checked at 14% (ref 114), request made VAT-free later; price never moved
        n_, (n1,) = pr("VAT dropped later", [{"qty": 10, "unit": 100}], vat=0.0)
        mc_ref(n_, n1, 114.0)
        # O — a typo of 1000 corrected to 100 before approval: not a negotiation
        o_, (o1,) = pr("Typo corrected", [{"qty": 10, "unit": 100}])
        mc_ref(o_, o1, 1140.0)
        # P — piastre rounding of the ref on a cheap, high-quantity line
        p_, (p1,) = pr("Buttons rounding", [{"qty": 100000, "unit": 0.329}])
        mc_ref(p_, p1, 0.38)
        # Q — USD request with the unset rate 1: unknown EGP value, never 1:1
        q_, (q1,) = pr("USD no rate", [{"qty": 1, "unit": 100}], cur="USD", fx=1.0)
        qq = quote(q_, "Abroad Co", [(q1, 1, 100)], chosen=True, cur="USD", fx=None)
        quote(q_, "Local Co", [(q1, 1, 5200)])
        conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=?", (qq, q_))
        conn.commit()
        ok("fixtures written", True)

        print("\n--- 2. the arithmetic -----------------------------------------")
        y0, y1 = S._year_bounds(now.year)
        rows, src = S.compute(conn, y0, y1, "avg")
        by = {r["id"]: r for r in rows}
        ok("A competition vs average = (130-100)x10 + (60-50)x4 = 340",
           a in by and near(by[a]["saving"]["competition"], 340), by.get(a, {}).get("saving"))
        ok("A: the same supplier's re-quote is not a competitor", by[a]["quotes"] == 3, by[a]["quotes"])
        rows_max, _ = S.compute(conn, y0, y1, "max")
        ok("A competition vs highest = 400 + 40", near({r["id"]: r for r in rows_max}[a]["total"], 440))
        ok("B discount 20 USD x 50 = 1,000 EGP", near(by[b]["saving"]["discount"], 1000)
           and near(by[b]["total"], 1000), by[b]["saving"])
        ok("C market check = 1,000 - 800 (the offer) = 200, the rest 50 is negotiation",
           near(by[c_]["saving"]["market"], 200) and near(by[c_]["saving"]["negotiation"], 50),
           by[c_]["saving"])
        ok("D negotiation from the PO revision = (120-100)x5 = 100",
           near(by[d]["saving"]["negotiation"], 100) and near(by[d]["total"], 100), by[d]["saving"])
        ok("E agreement vs the last price paid = (0.6-0.5)x1000 = 100",
           near(by[e]["saving"]["agreement"], 100) and near(by[e]["total"], 100), by[e]["saving"])
        cancelled = conn.execute("SELECT id FROM pr_requests WHERE title='Cancelled order'").fetchone()["id"]
        ok("F cancelled request never counts", cancelled not in by)
        ok("G single-source: no competition saving", gg not in by)
        ok("H total-only quotations: 1,300 - 1,000 = 300", near(by[h]["saving"]["competition"], 300))
        ok("I foreign quote without a rate is not compared", i_ not in by)
        ok("J dearer choice clamps to 0 and its discount is NOT counted on top (one method per line)",
           j not in by)
        ok("K last year's request is outside this year", all(r["title"] != "Old discount" for r in rows))
        ok("every request: total = sum of its methods (no double count)",
           all(near(r["total"], sum(r["saving"].values())) for r in rows))
        ok("source counts: quotes on %d requests, %d agreement line(s), %d market checks, %d revision(s)"
           % (src["quotes"], src["agreement_lines"], src["market_checks"], src["revisions"]),
           src["quotes"] >= 4 and src["agreement_lines"] == 1 and src["market_checks"] == 5
           and src["revisions"] == 1)

        ok("M a revised rival quote counts once (its lowest): 110 - 100 = 10",
           near(by[m_]["saving"]["competition"], 10), by.get(m_, {}).get("saving"))
        ok("M ...also vs the highest = 10, not 100",
           near({r["id"]: r for r in rows_max}[m_]["saving"]["competition"], 10))
        ok("N VAT dropped after the check: no negotiation booked", n_ not in by,
           by.get(n_, {}).get("saving"))
        ok("O a 10x typo corrected before approval is not a negotiation", o_ not in by
           and src["capped"] >= 1, by.get(o_, {}).get("saving"))
        ok("P piastre rounding of the reference is not a saving", p_ not in by,
           by.get(p_, {}).get("saving"))
        ok("Q a foreign request with no rate is left out and counted as such",
           q_ not in by and src["no_fx"] >= 1, src.get("no_fx"))
        ok("months follow Cairo: 23:30 UTC on 31 Oct is November",
           S._month_of("2026-10-31 23:30:00") == "2026-11" and S._month_of("2026-10-31 20:00:00") == "2026-10")
        ok("the year starts at Cairo midnight", S._year_bounds(2026) == ("2025-12-31 22:00:00",
                                                                         "2026-12-31 22:00:00"))

        print("\n--- 3. roll-ups and drill-down --------------------------------")
        v = S.report({})
        exp_month = sum(r["total"] for r in rows if r["month"] == this_m)
        ok("this month's KPI = the month's rows", near(v["kpi_month"], exp_month), (v["kpi_month"], exp_month))
        ok("year to date = all rows", near(v["ytd"], sum(r["total"] for r in rows)))
        ok("12 months, previous month carries B", len(v["months"]) == 12 and near(
            next(m["total"] for m in v["months"] if m["key"] == prev_m), 1000))
        ok("by method adds up to the year", near(sum(m["total"] for m in v["by_method"]), v["ytd"]))
        ok("by department adds up to the year", near(sum(x["total"] for x in v["by_dept"]), v["ytd"]))
        ok("by buyer names the buyer", any(x["name"] == "Sv Cfo" for x in v["by_buyer"]))
        ok("top list is 10 at most, largest first",
           len(v["shown"]) <= 10 and v["shown"][0]["total"] >= v["shown"][-1]["total"])
        vm = S.report({"method": "market"})
        ok("method filter lists only market-check requests", [r["id"] for r in vm["rows"]] == [c_])
        ok("month filter", all(r["month"] == prev_m for r in S.report({"month": prev_m})["rows"]))
        ok("department filter", all(r["dept"] == "Maintenance"
                                    for r in S.report({"dept": "Maintenance"})["rows"]))
        ok("buyer filter", [r["id"] for r in S.report({"buyer": "sv_cfo"})["rows"]] == [d])
        ok("a bad year falls back to this year", S.report({"year": "abc"})["year"] == now.year)
        ok("month total for the digest", near(S.month_total(now), exp_month))

        print("\n--- 4. no per-row queries --------------------------------------")

        class Counting:
            def __init__(self, c):
                self.c, self.n = c, 0

            def execute(self, *a):
                self.n += 1
                return self.c.execute(*a)

            def __getattr__(self, k):
                return getattr(self.c, k)

        c1_ = Counting(conn)
        S.compute(c1_, y0, y1)
        for k in range(30):
            pr("Bulk %d" % k, [{"qty": 1, "unit": 100, "dt": "val", "dv": 1}])
        c2_ = Counting(conn)
        S.compute(c2_, y0, y1)
        ok("query count does not grow with requests (%d -> %d)" % (c1_.n, c2_.n),
           c1_.n == c2_.n and c2_.n <= 12)

        print("\n--- 5. permission, export, wiring -----------------------------")
        for u, code in ((admin, 200), (cfo, 200), (itadm, 200), (buyer, 403), (store, 403)):
            r1 = GET(client_as(u), "/procurement/savings")
            r2 = GET(client_as(u), "/procurement/savings.xlsx")
            ok("%s: page %d, workbook %d" % (u["role"], r1.status_code, r2.status_code),
               r1.status_code == code and r2.status_code == code)
        anon = app.test_client().get("/procurement/savings")
        ok("anonymous is sent to sign in", anon.status_code in (302, 401, 403))
        page = GET(client_as(cfo), "/procurement/savings").get_data(as_text=True)
        ok("page shows the top request and the how-we-count section",
           "PR-T%03d" % 2 in page and 'id="how"' in page and "chart.umd.min.js" in page)
        ok("drill-down page renders", GET(client_as(cfo), "/procurement/savings?method=competition&vs=max")
           .status_code == 200)
        page = GET(client_as(cfo), "/procurement/savings?dept=Maintenance").get_data(as_text=True)
        ok("drill-down links land on the list (#requests)",
           page.count("#requests") >= 8 and "dept=Maintenance" in page.split("savings.xlsx", 1)[1][:120])
        page = GET(client_as(cfo), "/procurement/savings?method=discount").get_data(as_text=True)
        ok("the method filter is a chip", '<span class="badge" data-i18n="sav.m.discount">' in page)
        import openpyxl
        wbf = openpyxl.load_workbook(io.BytesIO(GET(client_as(cfo),
                                     "/procurement/savings.xlsx?dept=Maintenance").data))
        depts = {c.value for c in wbf["Requests"]["D"][1:]}
        ok("the workbook follows the on-screen filter", depts == {"Maintenance"}, depts)
        wb = openpyxl.load_workbook(io.BytesIO(GET(client_as(cfo), "/procurement/savings.xlsx").data))
        ok("workbook sheets", wb.sheetnames == ["By month", "Requests", "How we count"], wb.sheetnames)
        titles = [c.value for c in wb["Requests"]["B"][1:]]
        ok("a formula-like title is neutralised", any(str(t).startswith("'=HYPERLINK") for t in titles)
           and not any(str(t).startswith("=") for t in titles))
        entries = [it for sec in NAV for it in sec["items"] if it[0] == "proc_savings"]
        ok("sidebar entry once, management permission", len(entries) == 1
           and entries[0][4] == ("proc_pay", "proc_admin"))
        perm = entries[0][4]
        ok("...shown to CFO/admin, not to Purchasing or the store",
           user_has_permission(cfo, perm) and user_has_permission(itadm, perm)
           and not user_has_permission(buyer, perm) and not user_has_permission(store, perm))
        hits = GET(client_as(cfo), "/search?q=savings").get_json()["results"]
        ok("global search finds the page for management",
           any(h["url"].endswith("/procurement/savings") for h in hits))
        hits = GET(client_as(buyer), "/search?q=savings").get_json()["results"]
        ok("...but not for Purchasing", not any(h["url"].endswith("/procurement/savings") for h in hits))

        print("\n--- 6. weekly digest ------------------------------------------")
        subj, html, text = D.build("en", D.collect(conn), True, None, saved=1234.0)
        ok("digest line for management", "Saved this month: 1,234 EGP" in text and "1,234 EGP" in html)
        subj, html, text = D.build("ar", D.collect(conn), True, None, saved=1234.0)
        ok("...in Arabic", "التوفير هذا الشهر" in text)
        _, _, text = D.build("en", D.collect(conn), True, None)
        ok("no line without the figure", "Saved this month" not in text)
        sent = []
        import app.services.alerts as AL
        real = AL.send_html_to
        AL.send_html_to = lambda emails, s, h, t: sent.append((list(emails), t)) or True
        try:
            conn.execute("UPDATE users SET notif_prefs=NULL")
            conn.commit()
            D.send([dict(cfo), dict(buyer), dict(itadm)], now)
        finally:
            AL.send_html_to = real
        got = {e: t for emails, t in sent for e in emails}
        ok("CFO and admin digests carry the saving", "Saved this month" in got.get(cfo["email"], "")
           and "Saved this month" in got.get(itadm["email"], ""), list(got))
        ok("Purchasing's digest does not", buyer["email"] in got
           and "Saved this month" not in got[buyer["email"]])

        print("\n--- 7. trilingual ---------------------------------------------")
        shipped = {}
        for lg in ("en", "ar", "tr"):
            with open(REPO / "app" / "static" / "i18n" / ("%s.json" % lg), encoding="utf-8") as fh:
                shipped[lg] = json.load(fh)
        own = [k for k in shipped["en"] if k.startswith("sav.")]
        ok("%d sav.* keys, the same set in en/ar/tr" % len(own),
           own and all(set(k for k in shipped[lg] if k.startswith("sav.")) == set(own)
                       for lg in ("ar", "tr")))
        arabic = re.compile(r"[؀-ۿ]")
        ok("no Arabic value is English copied over",
           not [k for k in own if not arabic.search(shipped["ar"][k])])
        keys = set()
        for url in ("/procurement/savings", "/procurement/savings?all=1",
                    "/procurement/savings?method=market"):
            keys |= set(I18N_KEY.findall(GET(client_as(cfo), url).get_data(as_text=True)))
        missing = [k for k in sorted(keys) if any(k not in shipped[lg] for lg in ("en", "ar", "tr"))]
        ok("all %d data-i18n keys on the page are shipped in en/ar/tr" % len(keys), not missing, missing)
        for lg in ("ar", "tr"):
            conn.execute("UPDATE users SET lang_pref=? WHERE id=?", (lg, cfo["id"]))
            conn.commit()
            ok("[%s] renders" % lg, GET(client_as(cfo), "/procurement/savings").status_code == 200)

        print("\n--- 8. PostgreSQL-safe SQL ------------------------------------")
        src_py = (REPO / "app" / "approvals" / "savings.py").read_text(encoding="utf-8")
        ok("no new table (nothing for _NO_ID_TABLES / RETURNING id)",
           "CREATE TABLE" not in src_py and "INSERT" not in src_py)
        sqls = re.findall(r'"((?:SELECT|FROM|WHERE)[^"]*)"', src_py)
        ok("no SQLite-only functions in the report queries",
           bool(sqls) and not re.search(r"julianday|strftime|datetime\(|date\(|ifnull|group_concat",
                                        " ".join(sqls), re.I))
        pg, _ = _translate_sql(S._PR_SQL % ",".join("?" * len(S.COMMITTED)))
        ok("the request query translates to %s placeholders", pg.count("%s") == 2 + len(S.COMMITTED))

        conn.close()

    print("\n================ %d passed, %d failed ================"
          % (len(PASS) - len(FAIL), len(FAIL)))
    for f in FAIL:
        print("  FAILED: " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

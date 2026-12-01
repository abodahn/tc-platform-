# -*- coding: utf-8 -*-
"""Silent market-price check (owner request 2026-11-28).

Pricing queues a background online search per priced line; a worker holding a
DB lease works the queue; when the request waits on a Finance-family rung and a
store is >= the setting cheaper than the request's like-for-like unit price,
the request page shows it (prominent for that signer, informational for other
money viewers, nothing for readers without a money view) and the signer gets
one bell + email per rung. CEO never. No network: garamento.price_search is
stubbed and SMTP is captured.

    python -m app.approvals.tests_market_check
"""
import os
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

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


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="mkt_"), "m.db")
    config.Config.OPENROUTER_API_KEY = "test-key-not-real"
    config.Config.SERPAPI_API_KEY = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    from app.approvals import services as _whs  # noqa: E402
    _whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass
    app = create_app()
    from app.services import alerts as AL
    AL.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
    config.Config.SMTP_HOST = "smtp.example.test"
    config.Config.SMTP_USER = ""
    config.Config.PUBLIC_URL = "https://portal.example.test"
    return app


PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


# ---- the stubbed search: offers per query word ------------------------------
CALLS = []
LIVE = {"now": 0, "max": 0}
OFFERS = {
    "Toner": [{"store": "shop-a.example", "title": "Toner 85A", "price": 980.0, "currency": "EGP",
               "url": "https://shop-a.example/toner", "status": "confirmed", "in_stock": True},
              {"store": "shop-b.example", "title": "Toner 85A", "price": 400.0, "currency": "EGP",
               "url": "https://shop-b.example/toner", "status": "unconfirmed"}],   # implausible
    "Bolt": [{"store": "bolts.example", "title": "Bolt M8", "price": 4.8, "currency": "EGP",
              "url": "https://bolts.example/m8", "status": "confirmed"}],
}
SLOW = [0.0]
FAIL = [False]      # every search answers like a rate limit / timeout


def fake_search(query, lang="en", country="Egypt", currency="EGP", fresh=False):
    CALLS.append(query)
    LIVE["now"] += 1
    LIVE["max"] = max(LIVE["max"], LIVE["now"])
    try:
        if SLOW[0]:
            time.sleep(SLOW[0])
        if FAIL[0]:
            return {"ok": False, "error": "rate limited"}
        key = next((k for k in OFFERS if k.lower() in query.lower()), None)
        offers = [dict(o) for o in OFFERS.get(key, [])]
        return {"ok": True, "query": query, "currency": currency, "offers": offers,
                "stats": {"low": min((o["price"] for o in offers), default=None)},
                "sources": [], "summary": "", "cached": False, "age_s": 0}
    finally:
        LIVE["now"] -= 1


def run():
    app = _app()
    import config
    from app.services import garamento as gm
    gm.price_search = fake_search
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, constants as C, market_check as mc
        mc.AUTO_KICK[0] = False            # the test drives process_queue() itself

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")

        def add(u, role, extra=None):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "extra_perms, email, lang_pref, created_at) VALUES (?,?,?,?,1,?,?,'en','2026-01-01')",
                (u, "x", u, role, extra, u + "@example.test"))
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = sorted(roles)[0]
            if stage == "warehouse":
                role = "storekeeper"
            add("mk_" + stage, role)
            signer[stage] = {"username": "mk_" + stage, "role": role}
        add("mk_admin", "super_admin")
        add("mk_req", "executive_viewer")
        add("mk_view", "normal_user", '["proc_receive"]')      # sees every request, no money
        for v in ("MK Vendor", "MK A", "MK B", "MK C"):
            conn.execute("INSERT INTO proc_vendors (name, is_active, created_at) "
                         "VALUES (?,1,'2026-01-01')", (v,))
        conn.commit()
        uid = {r["username"]: r["id"] for r in conn.execute(
            "SELECT id, username FROM users WHERE username LIKE 'mk_%'").fetchall()}
        for st in signer:
            signer[st]["id"] = uid[signer[st]["username"]]
        conn.close()
        reqr = {"username": "mk_req", "id": uid["mk_req"]}
        buyer = signer["purchasing"]
        admin = {"username": "mk_admin", "id": uid["mk_admin"], "role": "super_admin"}

        def q(sql, args=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

        def ex(sql, args=()):
            c = get_db()
            c.execute(sql, args)
            c.commit()
            c.close()

        def cur(pid):
            return q("SELECT s.* FROM pr_steps s JOIN pr_requests p ON p.id=s.pr_id "
                     "WHERE s.pr_id=? AND s.seq=p.current_seq AND s.status='pending'", (pid,))[0]

        def lines(pid):
            return {r["item"]: r["id"] for r in q("SELECT id, item FROM pr_items WHERE pr_id=?", (pid,))}

        def price(pid, toner=1250, bolt=5):
            li = lines(pid)
            good, msg = svc.price_pr(pid, {li["Toner cartridge"]: toner, li["Bolt M8"]: bolt},
                                     {"vendor": "MK Vendor", "currency": "EGP", "tax_rate": 0}, buyer)
            assert good, msg

        def new_pr(title):
            pid, _ = svc.create_pr({"title": title, "department": "IT", "currency": "EGP"},
                                   [{"item": "Toner cartridge", "unit": "Pcs", "qty": 10, "unit_price": 0},
                                    {"item": "Bolt M8", "unit": "Pcs", "qty": 100, "unit_price": 0}],
                                   reqr, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, reqr)
            assert good, msg
            return pid

        def sign_until(pid, stop):
            for _ in range(20):
                st = cur(pid)
                if st["stage"] == stop:
                    return
                if st["stage"] == "purchasing" and q("SELECT pricing_status FROM pr_requests "
                                                     "WHERE id=?", (pid,))[0]["pricing_status"] == "unpriced":
                    price(pid)
                good, msg = svc.act_on_step(pid, signer[st["stage"]], "approve")
                if not good and msg == "needs_quotes":
                    for v in ("MK A", "MK B", "MK C"):
                        svc.add_quote(pid, {"payment_terms": "30 days", "vendor": v, "amount": 13000},
                                      buyer, filename="q.pdf", content_type="application/pdf",
                                      content_b64="JVBERi0xLjQK")
                    continue
                assert good, (st["stage"], msg)
            raise AssertionError("ladder did not reach " + stop)

        def checks(pid):
            return q("SELECT * FROM pr_market_checks WHERE pr_id=? ORDER BY id", (pid,))

        def client(user):
            cli = app.test_client()
            with cli.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = uid[user], 0, "tok"
            return cli

        def page(user, pid):
            with app.app_context():        # a fresh `g`: the outer context caches the user
                r = client(user).get("/procurement/pr/%d" % pid)
                return r.status_code, r.get_data(as_text=True)

        def bells(pid, user=None):
            sql, a = "SELECT * FROM notifications WHERE link=? AND title LIKE 'Cheaper in the market%'", \
                [svc._pr_link(pid)]
            if user:
                sql, a = sql + " AND target_user=?", a + [user]
            return q(sql, a)

        svc.set_budget("IT", 10000000)

        print("\n--- PostgreSQL-safe DDL ----------------------------------------")
        import re as _re
        from app import db as DB
        bad = [t for t, body in _re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\);", mc.DDL, _re.S)
               if "id INTEGER PRIMARY KEY" not in body and t not in DB._NO_ID_TABLES]
        ok("every new table has an id (db.py adds RETURNING id on PostgreSQL)", not bad, bad)

        print("\n--- pricing queues the check, quietly -------------------------")
        p1 = new_pr("Printer toner")
        sign_until(p1, "purchasing")
        price(p1)
        rows = checks(p1)
        ok("pricing queues one check per priced line", len(rows) == 2
           and {r["status"] for r in rows} == {"queued"}, rows)
        ok("like-for-like unit price stored (net, VAT incl.)",
           sorted(r["ref_unit_price"] for r in rows) == [5.0, 1250.0], [r["ref_unit_price"] for r in rows])
        ok("nobody searched yet (off the request thread)", CALLS == [], CALLS)
        ok("audit 'market_check' queued", q("SELECT 1 FROM pr_events WHERE pr_id=? AND "
                                            "action='market_check' AND detail LIKE '%queued%'", (p1,)))

        price(p1)
        ok("same price again while queued -> nothing new", len(checks(p1)) == 2)
        price(p1, toner=1260)
        rows = checks(p1)
        ok("price moved while queued -> the waiting row follows it",
           len(rows) == 2 and 1260.0 in [r["ref_unit_price"] for r in rows], rows)
        price(p1, toner=1250)

        print("\n--- the worker ------------------------------------------------")
        ex("INSERT OR IGNORE INTO proc_job_leases (name, holder, expires_at) VALUES ('market_check','','')")
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        ex("UPDATE proc_job_leases SET holder='another-process', expires_at=? WHERE name='market_check'",
           (future,))
        ok("another runner holds the lease -> this one does nothing",
           mc.process_queue() == 0 and CALLS == [], CALLS)
        ex("UPDATE proc_job_leases SET expires_at='2000-01-01 00:00:00' WHERE name='market_check'")
        n = mc.process_queue()
        rows = checks(p1)
        ok("expired lease is taken over; both lines searched once", n == 2 and len(CALLS) == 2, (n, CALLS))
        ok("rows done with the best offer", {r["status"] for r in rows} == {"done"}, rows)
        tr = next(r for r in rows if r["ref_unit_price"] == 1250.0)
        ok("best = cheapest CONFIRMED plausible offer (980, not the 400 claim)",
           tr["best_price"] == 980.0 and tr["best_confirmed"] == 1 and tr["diff_pct"] == -21.6, tr)
        ok("lease released", q("SELECT holder FROM proc_job_leases")[0]["holder"] == "")
        ok("finding audited with its numbers", q(
            "SELECT 1 FROM pr_events WHERE pr_id=? AND action='market_check' AND detail LIKE "
            "'Toner cartridge: online 980.00 EGP%-21.6%%1,250.00%confirmed%'", (p1,)))

        CALLS.clear()
        price(p1)
        ok("same line + price checked < 24h ago -> not queued again", len(checks(p1)) == 2)
        price(p1, toner=1300)
        rows = checks(p1)
        ok("price changed -> re-checked (one new row, that line only)",
           len(rows) == 3 and rows[-1]["status"] == "queued" and rows[-1]["ref_unit_price"] == 1300.0, rows)
        mc.process_queue()
        price(p1, toner=1250)
        mc.process_queue()
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
        ex("UPDATE pr_market_checks SET created_at=? WHERE pr_id=?", (old, p1))
        n0 = len(checks(p1))
        price(p1)
        ok("older than 24h -> checked again", len(checks(p1)) == n0 + 2, len(checks(p1)) - n0)
        mc.process_queue()

        print("\n--- one runner across threads, max 2 searches at once --------")
        p2 = new_pr("Second toner")
        sign_until(p2, "purchasing")
        price(p2, toner=1251, bolt=5.01)
        p3 = new_pr("Third toner")
        sign_until(p3, "purchasing")
        price(p3, toner=1252, bolt=5.02)
        CALLS.clear()
        SLOW[0] = 0.3
        LIVE["max"] = 0
        got = []
        ts = [threading.Thread(target=lambda: got.append(mc.process_queue())) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        SLOW[0] = 0.0
        ok("4 queued rows searched exactly once in total", len(CALLS) == 4 and sum(got) == 4,
           (CALLS, got))
        ok("never more than 2 searches at once", LIVE["max"] <= 2, LIVE["max"])

        print("\n--- the request page ------------------------------------------")
        SENT.clear()
        sign_until(p1, "control")
        ctl = signer["control"]["username"]
        code, html = page(ctl, p1)
        ok("finance signer: prominent alert near the lines",
           code == 200 and 'id="prMarket"' in html and "mkt-act" in html, code)
        ok("alert explains itself with numbers",
           "1,250.00 EGP" in html and "980.00 EGP" in html and "−22%" in html
           and "shop-a.example" in html, "")
        ok("confirmed status shown", "mktcheck.confirmed" in html)
        ok("store link is the offer's own page", 'href="https://shop-a.example/toner"' in html)
        ok("chip on the line", "mkt-chip-line" in html)
        ok("bolt (-4%) is under the threshold -> not alerted", "bolts.example" not in html)
        ok("implausible -68% claim never shown", "shop-b.example/toner\"" not in html.split('id="mktData"')[0])
        ok("'See all offers' opens the stored result (no new search)",
           'data-mkt-line=' in html and 'id="mktData"' in html)
        n_calls = len(CALLS)
        page(ctl, p1)
        ok("viewing the page searches nothing", len(CALLS) == n_calls)

        code, html = page(buyer["username"], p1)
        ok("other money viewer: informational, not prominent",
           'id="prMarket"' in html and "mkt-info" in html and "mkt-act" not in html,
           (code, 'id="prMarket"' in html, "mkt-info" in html, "mkt-act" in html))
        code, html = page("mk_view", p1)
        ok("no money view: page opens", code == 200, code)
        ok("no money view: no alert, no stored JSON, no prices",
           'id="prMarket"' not in html and "mktData" not in html and "980.00" not in html
           and "shop-a.example" not in html and "mkt-chip" not in html,
           ['id="prMarket"' not in html, "mktData" not in html, "980.00" not in html,
            "shop-a.example" not in html, "mkt-chip" not in html])  # "980.00", not "980": a static ?v= hash can contain 980

        good, msg = svc.set_setting("market_check_cheaper_pct", "25", user=admin)
        ok("threshold is a governance setting", good, msg)
        code, html = page(ctl, p1)
        ok("cheaper by less than the threshold (22% < 25%) -> no alert", 'id="prMarket"' not in html)
        svc.set_setting("market_check_cheaper_pct", "10", user=admin)

        print("\n--- bell + email to whose turn it is, once per rung ----------")
        b = bells(p1, ctl)
        ok("Financial Control told once on reaching the rung", len(b) == 1, b)
        ok("bell names lines and percentage, no amounts",
           b and "cheaper online by up to 22%" in b[0]["message"] and "980" not in b[0]["message"], b)
        mails = [m for m in SENT if "Cheaper in the market" in str(m["Subject"])]
        ok("one email to that signer", len(mails) == 1 and ctl + "@example.test" in str(mails[0]["To"]),
           [(m["Subject"], m["To"]) for m in SENT])
        ok("email carries no amounts", mails and "980" not in mails[0].get_body(("plain",)).get_content())
        c = get_db()
        mc.maybe_alert(c, p1)
        c.commit()
        c.close()
        ok("not told twice on the same rung", len(bells(p1, ctl)) == 1)
        ok("audited who was told", q("SELECT 1 FROM pr_events WHERE pr_id=? AND action='market_check' "
                                     "AND detail LIKE 'Financial Control told%'", (p1,)))
        sign_until(p1, "cfo")
        ok("the CFO rung is told on its own turn", len(bells(p1, signer["cfo"]["username"])) == 1)
        sign_until(p1, "ceo")
        ok("CEO never told", not bells(p1, signer["ceo"]["username"])
           and len(bells(p1)) == 2, bells(p1))
        c = get_db()
        ok("maybe_alert at the CEO rung tells nobody", mc.maybe_alert(c, p1) == 0)
        c.close()

        print("\n--- worker finishing while Finance already waits -------------")
        p4 = new_pr("Fourth toner")
        sign_until(p4, "purchasing")
        price(p4, toner=1253, bolt=5.03)
        ex("UPDATE pr_market_checks SET status='running' WHERE pr_id=?", (p4,))   # still searching
        sign_until(p4, "control")
        ok("no bell before the search finished", not bells(p4))
        mc.process_queue()                 # the dead runner's rows are requeued and run
        ok("worker tells Financial Control when it finds the offer", len(bells(p4, ctl)) == 1, bells(p4))

        print("\n--- a failed search is retried after a short backoff --------")
        p8 = new_pr("Failing toner")
        sign_until(p8, "purchasing")
        FAIL[0] = True
        price(p8, toner=1257, bolt=5.07)
        mc.process_queue()
        FAIL[0] = False
        ok("rate-limited search ends as 'error'", {r["status"] for r in checks(p8)} == {"error"}, checks(p8))
        price(p8, toner=1257, bolt=5.07)
        ok("error < 30 min ago -> not hammered again", len(checks(p8)) == 2, len(checks(p8)))
        old = (datetime.now(timezone.utc) - timedelta(minutes=31)).strftime("%Y-%m-%d %H:%M:%S")
        ex("UPDATE pr_market_checks SET created_at=? WHERE pr_id=?", (old, p8))
        price(p8, toner=1257, bolt=5.07)
        rows = checks(p8)
        ok("error older than 30 min -> retried (not blocked 24 h)",
           len(rows) == 4 and [r["status"] for r in rows[2:]] == ["queued", "queued"], rows)
        mc.process_queue()

        print("\n--- raised already priced: queued at submit -------------------")
        p7, _ = svc.create_pr({"title": "Priced toner", "department": "IT", "currency": "EGP"},
                              [{"item": "Toner cartridge", "unit": "Pcs", "qty": 10, "unit_price": 1256},
                               {"item": "Bolt M8", "unit": "Pcs", "qty": 100, "unit_price": 5.06}],
                              reqr, submit=True)
        rows = checks(p7)
        ok("priced at creation -> both lines queued on submit (no price_pr)",
           len(rows) == 2 and {r["status"] for r in rows} == {"queued"}, rows)
        mc.process_queue()
        ex("UPDATE pr_steps SET esc_role='ceo' WHERE pr_id=? AND stage='cfo'", (p7,))
        sign_until(p7, "cfo")
        ok("control rung told for the submitted-priced request", len(bells(p7, ctl)) == 1, bells(p7))
        ok("CFO rung escalated to the CEO -> CEO never told, nobody else either",
           not bells(p7, signer["ceo"]["username"]) and not bells(p7, signer["cfo"]["username"])
           and len(bells(p7)) == 1, bells(p7))

        print("\n--- offline: OpenRouter not configured ------------------------")
        config.Config.OPENROUTER_API_KEY = ""
        CALLS.clear()
        p5 = new_pr("Offline toner")
        sign_until(p5, "purchasing")
        price(p5, toner=1254, bolt=5.04)
        rows = checks(p5)
        ok("rows recorded 'offline' quietly", rows and {r["status"] for r in rows} == {"offline"}, rows)
        ok("nothing searched", mc.process_queue() == 0 and CALLS == [], CALLS)
        sign_until(p5, "control")
        code, html = page(ctl, p5)
        ok("offline -> no alert, no bell", 'id="prMarket"' not in html and not bells(p5))
        config.Config.OPENROUTER_API_KEY = "test-key-not-real"
        page(ctl, p5)
        rows = checks(p5)
        ok("search configured again -> the page re-queues the offline lines at once",
           len(rows) == 4 and [r["status"] for r in rows[2:]] == ["queued", "queued"], rows)
        mc.process_queue()

        print("\n--- switched off ---------------------------------------------")
        svc.set_setting("market_check_enabled", "0", user=admin)
        p6 = new_pr("Off toner")
        sign_until(p6, "purchasing")
        price(p6, toner=1255, bolt=5.05)
        ok("market_check_enabled=0 -> nothing queued", not checks(p6))
        code, html = page(ctl, p1)
        ok("and nothing shown", 'id="prMarket"' not in html)
        svc.set_setting("market_check_enabled", "1", user=admin)

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

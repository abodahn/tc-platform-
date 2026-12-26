# -*- coding: utf-8 -*-
"""Background scheduler + weekly management digest (owner request 2026-11-28).

  * the 'sweep' lease lets exactly one process run a pass at a time; a failing
    sweep never stops the pass; the thread is off in development by default;
  * POST /api/cron/tick: 404 while TC_CRON_TOKEN is unset, 403 for a missing or
    wrong token, one pass with the right one;
  * the digest: due Sunday from 08:00 Africa/Cairo, sent once per ISO week however
    many ticks race for it, to DIGEST_ROLES + proc_admin, never to the CEO / MD /
    Board; the approved value only for readers allowed to see money; no signer
    names; the admin "test digest" button mails the admin only.
SMTP is stubbed: no connection is ever opened.

    python -m app.approvals.tests_digest
"""
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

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
    os.environ.pop("TC_SCHEDULER", None)
    os.environ.pop("TC_CRON_TOKEN", None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="digest_"), "d.db")
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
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


def _ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def html_of(m):
    part = m.get_body(("html",))
    return part.get_content() if part else ""


def to_of(m):
    return {a.strip() for a in (m["To"] or "").split(",")}


CAIRO = ZoneInfo("Africa/Cairo")


def run():
    app = _app()
    with app.app_context():
        from flask import g
        from app.db import get_db
        from app.approvals import constants as C, digest as D, scheduler as S

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        conn.execute("UPDATE pr_requests SET is_active=0, status='closed'")

        def add(u, role, lang="en", extra=None):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "extra_perms, email, lang_pref, created_at) VALUES (?,?,?,?,1,?,?,?,'2026-01-01')",
                (u, "x", "Person " + u, role, extra, u + "@example.test", lang))
        add("dg_buyer", "purchasing_manager")
        add("dg_cfo", "cfo", "ar")
        add("dg_fin", "finance_user", "tr")         # a finance role WITHOUT money rights
        add("dg_admin", "super_admin")
        add("dg_ceo", "ceo")
        add("dg_ceo_admin", "ceo", extra="proc_admin")   # CEO stays out even with proc_admin
        add("dg_md", "managing_director")
        add("dg_board", "board")
        add("dg_req", "normal_user")
        add("dg_store", "storekeeper")

        def pr(no, title, stage, days_on_rung, approved_days=None, total=1000.0):
            status = "approved" if approved_days is not None else "pending"
            cur = conn.execute(
                "INSERT INTO pr_requests (pr_no, title, requester, department, currency, total, "
                "status, current_seq, is_active, submitted_at, created_at, approved_at) "
                "VALUES (?,?,?,?,?,?,?,1,1,?,?,?)",
                (no, title, "dg_req", "IT", "EGP", total, status, _ago(days_on_rung + 1),
                 _ago(days_on_rung + 1),
                 _ago(approved_days) if approved_days is not None else None))
            pid = cur.lastrowid
            conn.execute(
                "INSERT INTO pr_steps (pr_id, seq, stage, status, activated_at, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (pid, 1, stage, "pending" if status == "pending" else "approved",
                 _ago(days_on_rung), _ago(days_on_rung)))
            return pid

        pr("DG-001", "Toner", "warehouse", 5.0)
        pr("DG-002", "Chairs", "warehouse", 3.0)
        pr("DG-003", "Laptop", "finance", 4.5)
        pr("DG-004", "Pens", "cfo", 0.5)
        pr("DG-005", "Paint", "purchasing", 2.5)
        pr("DG-006", "Desk", "control", 6.0)
        pr("DG-007", "Approved A", "cfo", 1.0, approved_days=2, total=12345.0)
        pr("DG-008", "Approved old", "cfo", 1.0, approved_days=10, total=99999.0)
        # an acted rung this week (2 days) and one last week (6 days) at 'finance'
        for act_ago, took in ((1.0, 2.0), (9.0, 6.0)):
            conn.execute(
                "INSERT INTO pr_steps (pr_id, seq, stage, status, activated_at, acted_at, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (1, 9, "finance", "approved", _ago(act_ago + took), _ago(act_ago), _ago(act_ago + took)))
        conn.commit()

        # ---------------- lease ----------------
        print("lease")
        ok("A takes the free lease", S.claim("A"))
        ok("B cannot take it while A holds it", not S.claim("B"))
        ok("run_pass while another process holds it does nothing", S.run_pass() is None)
        S.release("B")
        ok("B's release does not free A's lease", not S.claim("B"))
        S.release("A")
        ok("after A releases, B takes it", S.claim("B"))
        ok("an expired lease is taken over (crashed holder)",
           S.claim("C", now=datetime.now(timezone.utc) + timedelta(seconds=S.LEASE_SECONDS + 5)))
        conn.execute("UPDATE proc_job_runs SET expires_at='' WHERE job='sweep'")
        conn.commit()

        real = S._sweeps
        calls = []
        S._sweeps = lambda: (("boom", lambda: 1 / 0), ("after", lambda: calls.append(1) or 7))
        out = S.run_pass()
        ok("a failing sweep is logged and the pass goes on", out == {"boom": "error", "after": 7}, out)
        ok("the lease is released after the pass", S.claim("D"))
        S.release("D")
        S._sweeps = real

        # a sweep module that cannot even be imported (no tz database) costs only itself
        real_import = S.importlib.import_module
        def no_digest(name, *a):
            if name == "app.approvals.digest":
                raise ImportError("no tz database")
            return real_import(name, *a)
        S.importlib.import_module = no_digest
        import app.routes.main as _main
        _kick, _main._kick_notification_sync = _main._kick_notification_sync, lambda: None
        out = S.run_pass()
        _main._kick_notification_sync = _kick
        S.importlib.import_module = real_import
        ok("an unimportable digest does not stop the other sweeps",
           out and out["weekly_digest"] == "error"
           and all(out[k] != "error" for k in out if k != "weekly_digest"), out)

        # the page / poller triggers share the lease, so they never overlap a pass
        from app.approvals import delivery as DLV, services as SV
        S.claim("busy")
        DLV._LAST[0] = SV._QW_LAST[0] = float("-inf")
        ran_x = []
        ok("exclusive() does not run fn while the lease is held",
           S.exclusive(lambda: ran_x.append(1)) is None and not ran_x)
        ok("overdue-delivery trigger skips while a pass runs", DLV.maybe_run_overdue_alerts() == 0)
        ok("quote-wait trigger skips while a pass runs", SV.maybe_run_quote_wait_sweep() == 0)
        S.release("busy")
        ok("exclusive() runs fn when the lease is free", S.exclusive(lambda: 5) == 5)
        ok("...and frees it afterwards", S.claim("E"))
        S.release("E")

        ok("thread off in development by default", not S.enabled(app))
        os.environ["TC_SCHEDULER"] = "1"
        ok("TC_SCHEDULER=1 turns it on", S.enabled(app))
        os.environ["TC_SCHEDULER"] = "0"
        ok("TC_SCHEDULER=0 turns it off", not S.enabled(app))
        os.environ.pop("TC_SCHEDULER")

        # ---------------- tick endpoint ----------------
        print("tick endpoint")
        cl = app.test_client()
        ran = []
        S._sweeps = lambda: (("probe", lambda: ran.append(1) or 1),)
        r = cl.post("/api/cron/tick")
        ok("404 while TC_CRON_TOKEN is unset", r.status_code == 404, r.status_code)
        os.environ["TC_CRON_TOKEN"] = "unit-test-token-123"
        r = cl.post("/api/cron/tick")
        ok("403 without the header", r.status_code == 403, r.status_code)
        r = cl.post("/api/cron/tick", headers={"X-TC-Cron-Token": "wrong"})
        ok("403 with a wrong token", r.status_code == 403, r.status_code)
        ok("no pass ran for a refused tick", not ran)
        r = cl.post("/api/cron/tick", headers={"X-TC-Cron-Token": "unit-test-token-123"})
        ok("200 and one pass with the right token",
           r.status_code == 200 and r.get_json().get("ran") is True and ran == [1], r.get_data())
        S.claim("busy")
        r = cl.post("/api/cron/tick", headers={"X-TC-Cron-Token": "unit-test-token-123"})
        ok("a tick while a pass runs elsewhere skips it", r.status_code == 200
           and r.get_json().get("ran") is False and ran == [1], r.get_data())
        S.release("busy")
        os.environ.pop("TC_CRON_TOKEN")
        S._sweeps = real
        ok("the real pass includes the digest and the overdue sweeps",
           [n for n, _ in S._sweeps()] == ["escalations",
                                          "mnt_parts_pm",        # maintenance lane D: PM + stalled parts
                                          "aging_alerts", "quote_wait",
                                          "overdue_deliveries", "weekly_digest",
                                          "monthly_report",     # monthly report email (1st, 08:00 Cairo)
                                          "market_checks",
                                          "budget_deferrals",   # monthly budget lane A
                                          "hrm_lifecycle",      # HR lane A
                                          "hrm_exit_access",    # a leaver's account closes
                                          "hrm_time_daily_build",   # lane B
                                          "hrm_day90",           # HR lane D: day-90 reminder
                                          "hrm_appr_follow",     # a changed manager gets the appraisal waiting for the one before
                                          "hrm_wf_overdue", "probation_reminders",
                                          "hrm_offer_expiry",    # HR lane J
                                          "hrm_learn_certs", "hrm_perf_lc",   # HR lane E
                                          "hrm_g_sweep",         # HR lane G
                                          "hrm_engage",          # HR lane H
                                          "hrm_adm_settings_due", "hrm_trv_passports", "gio_sweep",   # HR lane I
                                          "maintenance_alerts",
                                          "integrated_notifications"])   # system alerts -> bell without a browser

        # ---------------- schedule boundary ----------------
        print("schedule")
        sun = datetime(2026, 11, 29, 8, 0, tzinfo=CAIRO)      # a Sunday
        ok("Sunday 07:59 Cairo: not due", D.week_key(sun - timedelta(minutes=1)) is None)
        ok("Sunday 08:00 Cairo: due", D.week_key(sun) == "digest:2026-W48", D.week_key(sun))
        ok("same instant given in UTC (06:00Z) is due",
           D.week_key(sun.astimezone(timezone.utc)) == "digest:2026-W48")
        ok("Saturday 23:00Z (01:00 Sunday Cairo) is before 08:00: not due",
           D.week_key(datetime(2026, 11, 28, 23, 0, tzinfo=timezone.utc)) is None)
        ok("Monday: not due", D.week_key(sun + timedelta(days=1)) is None)

        # ---------------- recipients ----------------
        print("recipients")
        who = {u["username"] for u in D.recipients(conn)}
        ok("purchasing manager, CFO, finance user and admin get it",
           {"dg_buyer", "dg_cfo", "dg_fin", "dg_admin"} <= who, who)
        ok("never the CEO / MD / Board (not even a CEO holding proc_admin)",
           not who & {"dg_ceo", "dg_ceo_admin", "dg_md", "dg_board"}, who)
        ok("not a requester or the store", not who & {"dg_req", "dg_store"}, who)

        # ---------------- weekly send ----------------
        print("weekly send")
        SENT.clear()
        ok("nothing on Saturday", D.maybe_send_weekly(sun - timedelta(days=1)) is None and not SENT)
        n = D.maybe_send_weekly(sun)
        ok("sent on Sunday 08:00 to the four recipients", n == 4 and len(SENT) >= 3, (n, len(SENT)))
        first = list(SENT)
        ok("a second tick the same Sunday sends nothing",
           D.maybe_send_weekly(sun + timedelta(hours=3)) is None and len(SENT) == len(first))
        ok("another worker racing the same week sends nothing", D.maybe_send_weekly(sun) is None)
        n2 = D.maybe_send_weekly(sun + timedelta(days=7))
        ok("the next Sunday sends again", n2 == 4, n2)

        rcpt = {}
        for m in first:
            for a in to_of(m):
                rcpt[a] = m
        allto = set(rcpt)
        ok("CEO / MD / Board addresses never in To",
           not allto & {"dg_ceo@example.test", "dg_ceo_admin@example.test",
                        "dg_md@example.test", "dg_board@example.test"}, allto)
        fin, cfo, buyer = (html_of(rcpt[x + "@example.test"]) for x in ("dg_fin", "dg_cfo", "dg_buyer"))
        ok("money shown to a reader with money rights (12,345 EGP)", "12,345 EGP" in buyer)
        ok("money shown to the CFO", "12,345 EGP" in cfo)
        ok("money hidden from the finance user", "EGP" not in fin and "12,345" not in fin)
        ok("old approval (10 days) not counted", "99,999" not in buyer)
        ok("reader's language: Arabic for the CFO, RTL", 'dir="rtl"' in cfo and "الملخص" in cfo)
        ok("reader's language: Turkish for the finance user", "Haftalık" in fin)
        ok("open count (6 pending)", "approval: 6" in buyer, buyer[:2000])
        ok("stuck > 2 days: 5, > 4 days: 3", "more than 2 days: 5" in buyer
           and "more than 4 days: 3" in buyer)
        oldest = buyer.split("5 oldest")[1] if "5 oldest" in buyer else ""
        ok("5 oldest: DG-006 first, DG-004 (0.5 d) left out",
           oldest.find("DG-006") < oldest.find("DG-001") and "DG-004" not in oldest
           and oldest.count("<bdi>DG-") == 5, oldest[:400])
        ok("average days per stage: finance 2.0 this week vs 6.0 before",
           "2.0" in buyer.split("Average days")[1] and "6.0" in buyer.split("Average days")[1])
        ok("no signer names in the digest", "Person dg_" not in buyer)
        ok("aging board button", "https://portal.example.test/procurement/aging" in buyer
           and "Open the aging board" in buyer)

        # ---------------- admin test button ----------------
        print("admin test button")
        SENT.clear()
        admin = dict(conn.execute("SELECT * FROM users WHERE username='dg_admin'").fetchone())
        c = app.test_client()
        with c.session_transaction() as s:
            s["uid"] = admin["id"]
            s["ep"] = 0
            s["_csrf_token"] = "t"
        g.pop("user", None)
        r = c.get("/procurement/settings")
        page = r.get_data(as_text=True)
        ok("settings page shows the test digest button", r.status_code == 200
           and 'data-i18n="digest.test_btn"' in page, r.status_code)
        g.pop("user", None)
        r = c.post("/procurement/jobs/digest-test", data={"_csrf": "t"})
        ok("test digest redirects back to settings", r.status_code == 302
           and "/procurement/settings" in r.headers.get("Location", ""), r.status_code)
        ok("sent to the admin only", len(SENT) == 1 and to_of(SENT[0]) == {"dg_admin@example.test"},
           [m["To"] for m in SENT])
        ok("the test does not stamp a week",
           conn.execute("SELECT COUNT(*) c FROM proc_job_runs WHERE job LIKE 'digest:%'")
           .fetchone()["c"] == 2)
        fin_u = dict(conn.execute("SELECT * FROM users WHERE username='dg_fin'").fetchone())
        c2 = app.test_client()
        with c2.session_transaction() as s:
            s["uid"] = fin_u["id"]
            s["ep"] = 0
            s["_csrf_token"] = "t"
        g.pop("user", None)
        r = c2.post("/procurement/jobs/digest-test", data={"_csrf": "t"})
        ok("a non-admin cannot trigger it", r.status_code in (302, 403) and len(SENT) == 1,
           r.status_code)
        g.pop("user", None)

        import json
        for lang in ("en", "ar", "tr"):
            d = json.load(open(Path(app.static_folder) / "i18n" / (lang + ".json"), encoding="utf-8"))
            ok("i18n %s has every digest key" % lang, all(
                k in d for k in ("digest.title", "digest.sub", "digest.test_btn",
                                 "digest.test_sent", "digest.test_not_sent")))

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)

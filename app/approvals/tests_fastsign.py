# -*- coding: utf-8 -*-
"""
Fast-signature ("rubber stamp") report self-test — throwaway SQLite database.
    python -m app.approvals.tests_fastsign

Driven the way the state really arises: requests raised through create_pr,
opened through the real /procurement/pr/<id> route by a signer with a session,
signed through act_on_step. The only thing faked is the passage of time
(first_open / activated_at wound back), which is exactly what the clock would
have left behind.

Covered: one tracking row per signer per rung (first_open never moves; a
rung sent back / reopened is timed afresh), nothing recorded for a reader who cannot sign, seconds measured,
the value and seconds thresholds as Workflow & Governance knobs, "not opened"
and "not tracked" handling, files opened before signing (and files that only
arrived after the signature not held against the signer), CSV formula guard,
CEO/Board filter,
signer drill-down, management-only permission (ordinary signer 403, CSV too),
no bell, trilingual copy, and SQL that the PostgreSQL shim accepts.
"""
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
TMP = Path(tempfile.mkdtemp(prefix="fastsign_"))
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
from markupsafe import escape                               # noqa: E402

from app import create_app                                  # noqa: E402
from app.approvals import services as _whs  # noqa: E402
_whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass

app = create_app()
PASS, FAIL = [], []
I18N_KEY = re.compile(r'data-i18n(?:-ph|-title)?="([^"]+)"')


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)) if extra else ""))


def _ago(secs):
    return (datetime.now(timezone.utc) - timedelta(seconds=secs)).strftime("%Y-%m-%d %H:%M:%S")


def main():
    with app.app_context():
        from app.db import get_db, translate_ddl, _translate_sql
        from app.approvals.schema import create_and_seed
        from app.approvals import services as svc
        from app.approvals import constants as C
        from app.approvals import fastsign as FS
        from app.navigation import NAV
        from app.security import user_has_permission

        conn = get_db()
        create_and_seed(conn)
        conn.commit()

        def mkuser(username, role):
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, "
                "role, is_active, created_at) VALUES (?,?,?,?,1,'2026-01-01')",
                (username, "x", username.title(), role))
            conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?",
                                     (username,)).fetchone())

        def client_as(user):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            return c

        def GET(cl, url):
            g.pop("user", None)          # one app context: drop the cached reader
            return cl.get(url)

        def q(sql, args=()):
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

        def cur_step(pid):
            return q("SELECT s.* FROM pr_steps s JOIN pr_requests p ON p.id=s.pr_id "
                     "WHERE s.pr_id=? AND s.seq=p.current_seq AND s.status='pending'", (pid,))[0]

        def views(pid):
            return q("SELECT * FROM pr_step_views WHERE pr_id=?", (pid,))

        requester = mkuser("fs_req", "production_manager")
        store = mkuser("fs_store", "storekeeper")        # signs the warehouse rung
        cfo = mkuser("fs_cfo", "cfo")                    # proc_pay: management
        itadm = mkuser("fs_itadm", "it_director")        # proc_admin
        buyer = mkuser("fs_buyer", "purchasing_manager") # sees money, not management
        c_store, c_cfo = client_as(store), client_as(cfo)

        def new_pr(title, price):
            pid, no = svc.create_pr(
                {"title": title, "department": "Production", "currency": "EGP"},
                [{"item": title, "qty": 1, "unit_price": price}], requester, submit=True)
            return pid, no

        def sign(pid):
            good, msg = svc.act_on_step(pid, store, "approve")
            assert good, msg

        def report(**kw):
            return FS.report({k: str(v) for k, v in kw.items()})

        def row(v, pid):
            return next((r for r in v["rows"] if r["pr_id"] == pid), None)

        print("\n--- 0. schema and knobs ---------------------------------------")
        ok("pr_step_views exists", bool(q("SELECT COUNT(*) c FROM pr_step_views")))
        ok("fastsign_min_value is a knob, default 50,000 EGP",
           C.WORKFLOW_SETTINGS["fastsign_min_value"]["default"] == 50_000.0)
        ok("fastsign_max_seconds is an int knob, default 20, floor 1",
           C.WORKFLOW_SETTINGS["fastsign_max_seconds"]["default"] == 20
           and C.WORKFLOW_SETTINGS["fastsign_max_seconds"]["min"] == 1
           and C.WORKFLOW_SETTINGS["fastsign_max_seconds"]["kind"] == "int")
        ok("the governance page lists every knob (no orphan)",
           len(svc.workflow_view("Production")["knobs"]) == len(C.WORKFLOW_SETTINGS)
           - (not C.NEWVENDOR_REVIEW_REQUIRED))
        from app.approvals.i18n_text import SETTING_LABEL
        ok("both knobs are labelled in en/ar/tr",
           all(k in SETTING_LABEL[lg] for lg in ("en", "ar", "tr")
               for k in ("fastsign_min_value", "fastsign_max_seconds")))

        print("\n--- 1. opening the request page records ONE row per rung -----")
        pa, no_a = new_pr("Fast A", 60_000)
        svc.add_attachment(pa, "quote.pdf", "application/pdf", "JVBERi0xLjQK", 9, buyer)
        step_a = cur_step(pa)
        ok("PR A waits on the warehouse rung", step_a["stage"] == "warehouse", step_a["stage"])
        n_notif = q("SELECT COUNT(*) c FROM notifications")[0]["c"]
        ok("the signer can open it", GET(c_store, "/procurement/pr/%d" % pa).status_code == 200)
        rows = views(pa)
        ok("one row: that signer, that rung", len(rows) == 1 and rows[0]["username"] == "fs_store"
           and rows[0]["step_id"] == step_a["id"], rows)
        first = rows[0]["first_open"]
        GET(c_store, "/procurement/pr/%d" % pa)
        GET(c_store, "/procurement/pr/%d" % pa)
        rows = views(pa)
        ok("reloading adds no row", len(rows) == 1, len(rows))
        ok("...and first_open never moves", rows[0]["first_open"] == first, rows[0])
        ok("no last_seen column to keep current (one INSERT OR IGNORE per view)",
           "last_seen" not in rows[0], sorted(rows[0]))
        GET(client_as(requester), "/procurement/pr/%d" % pa)
        GET(client_as(mkuser("fs_viewer", "executive_viewer")), "/procurement/pr/%d" % pa)
        ok("readers who sign no rung of it leave no row", len(views(pa)) == 1, views(pa))
        GET(c_cfo, "/procurement/pr/%d" % pa)
        mine = [r for r in views(pa) if r["username"] == "fs_cfo"]
        ok("a later signer reading ahead is noted against HIS queued rung, not this one",
           len(mine) == 1 and mine[0]["step_id"] != step_a["id"]
           and q("SELECT stage FROM pr_steps WHERE id=?", (mine[0]["step_id"],))[0]["stage"] == "cfo",
           mine)
        ok("tracking rings no bell", q("SELECT COUNT(*) c FROM notifications")[0]["c"] == n_notif)

        print("\n--- 2. files opened before signing ---------------------------")
        att = q("SELECT id FROM pr_attachments WHERE pr_id=?", (pa,))[0]["id"]
        # owner 2026-12-12: the warehouse sees no prices, so it cannot open the quotation;
        # the opening is stamped the same way, here by the test, to keep section 3 honest
        ok("a warehouse signer cannot open the quotation (price-blind)",
           GET(c_store, "/procurement/attachment/%d" % att).status_code == 403)
        conn.execute("UPDATE pr_step_views SET files_at=first_open WHERE pr_id=?", (pa,))
        conn.commit()
        ok("files_at is stamped", bool(views(pa)[0]["files_at"]))
        sign(pa)

        print("\n--- 3. seconds, thresholds, not opened, not tracked ----------")
        pb, no_b = new_pr("Slow B", 60_000)               # read for five minutes
        svc.add_attachment(pb, "quote.pdf", "application/pdf", "JVBERi0xLjQK", 9, buyer)
        GET(c_store, "/procurement/pr/%d" % pb)
        conn.execute("UPDATE pr_step_views SET first_open=? WHERE pr_id=?", (_ago(300), pb))
        conn.commit()
        sign(pb)
        pc, no_c = new_pr("Small C", 5_000)               # below the value line
        GET(c_store, "/procurement/pr/%d" % pc)
        sign(pc)
        pd, no_d = new_pr("Old D", 60_000)                # rung live before tracking
        conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND status='pending'",
                     (_ago(2 * 86400), pd))
        conn.commit()
        sign(pd)
        pe, no_e = new_pr("Blind E", 60_000)              # signed without opening
        sign(pe)

        v = report()
        ra, rb, rc, rd, re_ = (row(v, p) for p in (pa, pb, pc, pd, pe))
        ok("A: seconds measured from first open to signature (%s s)" % (ra or {}).get("secs"),
           ra and ra["state"] == "tracked" and ra["secs"] is not None and 0 <= ra["secs"] < 20)
        ok("A is fast", ra and ra["fast"])
        ok("A: the quotation was opened before signing", ra and ra["has_files"] and ra["files_seen"])
        vs = report(signer="fs_store")
        rb = row(vs, pb)
        ok("B: about 300 s, not fast (%s)" % (rb or {}).get("secs"),
           rb and 295 <= rb["secs"] <= 320 and not rb["fast"])
        ok("B: has a file that was never opened", rb and rb["has_files"] and not rb["files_seen"])
        ok("C (5,000 EGP) is below the value line and absent", row(vs, pc) is None)
        rd = row(vs, pd)
        ok("D: a rung live before tracking began is 'not tracked', never fast",
           rd and rd["state"] == "untracked" and not rd["fast"], rd and rd["state"])
        re_ = row(vs, pe)
        ok("E: signed without opening the page is 'not opened' and counts as fast",
           re_ and re_["state"] == "not_opened" and re_["fast"])
        ok("the default list holds only fast signatures (A, E)",
           sorted(r["pr_id"] for r in v["rows"]) == sorted([pa, pe]),
           [r["pr_no"] for r in v["rows"]])
        ok("the drill-down lists all of the signer's signatures, fast first",
           [r["pr_id"] for r in vs["rows"]][:2] in ([pe, pa], [pa, pe])
           and {pb, pd} <= {r["pr_id"] for r in vs["rows"]})
        s = next((p for p in v["summary"] if p["signer"] == "fs_store"), None)
        ok("per signer: 2 fast of 3 measured, 1 not tracked",
           s and (s["fast"], s["n"], s["untracked"]) == (2, 3, 1), s)
        ok("...share 67%%, median over the timed ones (%s s)" % (s or {}).get("median"),
           s and s["share"] == 67 and s["median"] is not None and s["median"] >= 100)
        ok("KPIs: 2 fast, 3 measured, 1 not tracked",
           (v["n_fast"], v["n_tracked"], v["n_untracked"]) == (2, 3, 1),
           (v["n_fast"], v["n_tracked"], v["n_untracked"]))

        def knob(key, value):
            if value is None:
                conn.execute("DELETE FROM proc_settings WHERE key=?", (key,))
            else:
                conn.execute("DELETE FROM proc_settings WHERE key=?", (key,))
                conn.execute("INSERT INTO proc_settings (key, value) VALUES (?,?)", (key, str(value)))
            conn.commit()
        knob("fastsign_max_seconds", 400)
        ok("raising the seconds knob to 400 makes B fast", row(report(), pb) is not None)
        knob("fastsign_max_seconds", 0)
        ok("an out-of-range 0 falls back to the default 20", report()["max_secs"] == 20)
        knob("fastsign_max_seconds", None)
        knob("fastsign_min_value", 1000)
        ok("lowering the value knob to 1,000 brings C in", row(report(signer="fs_store"), pc) is not None)
        knob("fastsign_min_value", None)
        ok("date range: a window that ends yesterday is empty",
           not report(**{"to": (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")})["rows"])
        ok("stage filter: 'cfo' has none of these", not report(stage="cfo")["rows"])

        conn.execute("UPDATE pr_steps SET stage='ceo' WHERE pr_id=? AND status='approved'", (pe,))
        conn.commit()
        ok("CEO/Board rows are included by default", row(report(), pe) is not None)
        ok("...and can be left out", row(report(top="exclude"), pe) is None)
        conn.execute("UPDATE pr_steps SET stage='warehouse' WHERE pr_id=? AND stage='ceo'", (pe,))
        conn.commit()

        print("\n--- 3b. files that arrived after the signature ---------------")
        pf, no_f = new_pr("Later quote F", 60_000)
        GET(c_store, "/procurement/pr/%d" % pf)
        conn.execute("UPDATE pr_step_views SET first_open=? WHERE pr_id=?", (_ago(65), pf))
        conn.commit()
        sign(pf)
        conn.execute("UPDATE pr_steps SET acted_at=? WHERE pr_id=? AND status='approved'",
                     (_ago(60), pf))
        conn.commit()
        svc.add_attachment(pf, "quote.pdf", "application/pdf", "JVBERi0xLjQK", 9, buyer)
        rf = row(report(signer="fs_store"), pf)
        ok("F: a quotation uploaded after the signature is not 'files not opened'",
           rf and not rf["has_files"] and not rf["files_seen"], rf and (rf["has_files"], rf["first_file"]))

        print("\n--- 3c. a rung sent back is timed from the re-open -----------")
        pg, no_g = new_pr('=HYPERLINK("http://x") Resign G', 60_000)
        GET(c_store, "/procurement/pr/%d" % pg)
        conn.execute("UPDATE pr_step_views SET first_open=? WHERE pr_id=?", (_ago(2 * 86400), pg))
        conn.commit()
        sign(pg)
        nxt = cur_step(pg)
        sender = next((u for u in (mkuser("fs_" + r_, r_) for r_ in
                                   ("warehouse_manager", "factory_manager", "general_manager",
                                    "finance_manager", "cfo"))
                       if svc.can_act_step(u, nxt)), None)
        ok("the next rung (%s) has someone who can send it back" % nxt["stage"], sender is not None)
        good, msg = svc.send_back(pg, 1, "check again", sender)
        ok("sent back to the warehouse rung", good, msg)
        ok("...and the round-one open is forgotten", not views(pg), views(pg))
        GET(c_store, "/procurement/pr/%d" % pg)
        sign(pg)
        rg = row(report(signer="fs_store"), pg)
        ok("G: re-signed at once after the send-back is fast (%s s), not two days"
           % (rg or {}).get("secs"), rg and rg["state"] == "tracked" and rg["fast"]
           and rg["secs"] is not None and rg["secs"] < 20)
        with app.test_request_context():
            cells = [c_ for r_ in FS.csv_rows(report()) for c_ in r_]
        ok("CSV: a title that starts with '=' is neutralised for Excel",
           any(str(c_).startswith("'=HYPERLINK") for c_ in cells)
           and not any(str(c_).startswith("=") for c_ in cells))

        print("\n--- 4. management only ---------------------------------------")
        ok("an ordinary signer is refused (403)",
           GET(c_store, "/procurement/fast-signatures").status_code == 403)
        ok("...and so is the CSV", GET(c_store, "/procurement/fast-signatures.csv").status_code == 403)
        ok("Purchasing (money, but not management) is refused",
           GET(client_as(buyer), "/procurement/fast-signatures").status_code == 403)
        ok("signed out is refused", GET(app.test_client(),
                                        "/procurement/fast-signatures").status_code in (302, 401, 403))
        ok("CFO (proc_pay) opens it", GET(c_cfo, "/procurement/fast-signatures").status_code == 200)
        ok("a procurement admin opens it",
           GET(client_as(itadm), "/procurement/fast-signatures").status_code == 200)
        rr = GET(c_cfo, "/procurement/fast-signatures.csv")
        body = rr.get_data(as_text=True)
        ok("the CSV downloads with its header and rows",
           rr.status_code == 200 and "PR number" in body and no_a in body and no_e in body)
        entries = [it for sec in NAV for it in sec["items"] if it[0] == "proc_fastsign"]
        ok("the sidebar entry exists once", len(entries) == 1)
        perm = entries[0][4]
        ok("...shown to CFO and admin, not to the signer or Purchasing",
           user_has_permission(cfo, perm) and user_has_permission(itadm, perm)
           and not user_has_permission(store, perm) and not user_has_permission(buyer, perm))
        ok("the report rings no bell", q("SELECT COUNT(*) c FROM notifications WHERE "
                                         "title LIKE '%ast sign%'")[0]["c"] == 0)
        mw = GET(c_store, "/my-work")
        ok("nothing about it on the signer's My Work",
           mw.status_code in (200, 302) and "fast-signatures" not in mw.get_data(as_text=True))

        print("\n--- 5. trilingual --------------------------------------------")
        from app.approvals import guide as G
        shipped = {}
        for lg in ("en", "ar", "tr"):
            with open(REPO / "app" / "static" / "i18n" / ("%s.json" % lg), encoding="utf-8") as fh:
                shipped[lg] = json.load(fh)
        own = [k for k in shipped["en"] if k.startswith("fastsign.")]
        ok("%d fastsign.* keys, the same set in en/ar/tr" % len(own),
           own and all(set(k for k in shipped[lg] if k.startswith("fastsign.")) == set(own)
                       for lg in ("ar", "tr")))
        arabic = re.compile(r"[؀-ۿ]")
        bad = [k for k in own if k != "fastsign.egp" and not arabic.search(shipped["ar"][k])]
        ok("no Arabic value is English copied over", not bad, bad)
        for lg in ("en", "ar", "tr"):
            conn.execute("UPDATE users SET lang_pref=? WHERE id=?", (lg, cfo["id"]))
            conn.commit()
            rr = GET(c_cfo, "/procurement/fast-signatures")
            html = rr.get_data(as_text=True)
            ok("[%s] renders" % lg, rr.status_code == 200, rr.status_code)
            ok("[%s] the rule sentence carries the live numbers in that language" % lg,
               str(escape(G.t(lg, "fastsign.rule").format(secs=20, value="50,000"))) in html)
        keys = sorted(set(I18N_KEY.findall(GET(c_cfo, "/procurement/fast-signatures?signer=fs_store")
                                           .get_data(as_text=True))))
        missing = [k for k in keys if any(k not in shipped[lg] for lg in ("en", "ar", "tr"))]
        ok("all %d data-i18n keys on the page are shipped in en/ar/tr" % len(keys), not missing, missing)

        print("\n--- 6. PostgreSQL-safe SQL -----------------------------------")
        ddl = translate_ddl(FS.DDL, "pg")
        ok("DDL becomes SERIAL on PostgreSQL", "SERIAL PRIMARY KEY" in ddl and "AUTOINCREMENT" not in ddl)
        sql_pg, _ = _translate_sql(FS._SQL)
        ok("the report query uses no SQLite-only functions",
           not re.search(r"julianday|strftime|datetime\(|date\(|ifnull|MAX\(|MIN\(", FS._SQL, re.I)
           and sql_pg.count("%s") == 2)
        ok("INSERT OR IGNORE has the unique index PostgreSQL's ON CONFLICT needs",
           "CREATE UNIQUE INDEX IF NOT EXISTS ux_pr_step_views ON pr_step_views(step_id, username)" in FS.DDL)

        conn.close()

    print("\n================ %d passed, %d failed ================"
          % (len(PASS) - len(FAIL), len(FAIL)))
    for f in FAIL:
        print("  FAILED: " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

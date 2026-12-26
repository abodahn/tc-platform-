"""Live monitor (app/livemon.py): what is counted, what is never kept, who may look.
Run: python -m app.tests_livemon"""
import os
import re
import sys
from contextlib import contextmanager
import tempfile
import time

os.environ.pop("DATABASE_URL", None)
import config                                                    # noqa: E402
config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "live.db")

from flask import g                                              # noqa: E402
from app import create_app, livemon as lm                        # noqa: E402
from app.db import get_db, log_audit                             # noqa: E402

FAILS = []
NAV = {"Sec-Fetch-Mode": "navigate", "Accept": "text/html"}
XHR = {"Sec-Fetch-Mode": "cors", "Accept": "application/json"}


def ok(name, cond, extra=""):
    print("  %s  %s%s" % ("PASS" if cond else "FAIL", name, "" if cond else "  -> %r" % (extra,)))
    if not cond:
        FAILS.append(name)


def q(sql, *a):
    c = get_db()
    try:
        return [dict(r) for r in c.execute(sql, a).fetchall()]
    finally:
        c.close()


@contextmanager
def get_db_for(app):
    with app.app_context():
        c = get_db()
        try:
            yield c
        finally:
            c.close()


def past(app, ids, pr, sup, get):
    """backfill(): the days before the monitor, from the system's own records."""
    print("8. the days before the monitor")
    lm.flush()                                                   # what the steps above left
    c = get_db()
    for t in ("live_events", "live_days", "audit_logs", "pr_events", "mnt_audit", "mnt_comments", "wh_movements",
              "chat_messages", "pr_stock_postings"):
        c.execute("DELETE FROM " + t)
    noon = lm._epoch(lm._day(time.time() - 10 * 86400) + " 10:00:00")
    at = lambda m, s=0: lm._utc(noon + m * 60 + s)               # noqa: E731
    ev = "INSERT INTO pr_events (pr_id, actor, action, created_at) VALUES (?,?,?,?)"
    au = "INSERT INTO audit_logs (username, action, detail, ip, created_at) VALUES (?,?,'','10.0.0.1',?)"
    c.execute(au, ("lm.req", "login", at(0)))
    c.execute(ev, (pr, "lm.req", "created", at(5)))
    c.execute(ev, (pr, "lm.req", "submitted", at(5, 1)))         # one press, two records
    c.execute(ev, (pr, "system", "budget_review", at(5, 1)))
    c.execute(ev, (pr, "lm.req", "fully_approved", at(6)))       # follows by itself
    c.execute(ev, (pr, "nobody.now", "approved", at(6)))         # no such account any more
    mt = "INSERT INTO mnt_audit (username, action, entity_type, entity_id, created_at) VALUES (?,?,'ticket',7,?)"
    c.execute(mt, ("lm.req", "ticket_status", at(60)))
    c.execute(mt, ("lm.req", "diagnosis_add", at(60, 1)))        # the exact name wins over "working on it"
    wh = "INSERT INTO wh_movements (type, qty, performed_by, created_at) VALUES ('purchase_receiving',1,?,?)"
    for i in range(3):                                           # one delivery of three items, saved one by one
        c.execute(wh, ("lm.req", at(70, i * 3)))
    # what the system does by itself, in the name of whoever is there
    c.execute(wh, ("lm.req", at(72)))
    c.execute("INSERT INTO pr_stock_postings (pr_id, ref, item_id, target, status, posted_at) VALUES (?,'G',1,'wh','posted',?)",
              (pr, at(72, 1)))
    c.execute("INSERT INTO mnt_audit (username, action, entity_type, entity_id, new_value, created_at) "
              "VALUES ('lm.req','ticket_status','ticket',9,'approved_issue',?)", (at(73),))
    c.execute(ev, (pr, "lm.req", "priced", at(74)))              # choosing a supplier prices the line on the way
    c.execute(ev, (pr, "lm.req", "quote_line_awarded", at(74, 1)))
    c.execute("INSERT INTO chat_messages (thread_id, sender, kind, body, created_at) VALUES (1,'lm.req','text','secret words',?)",
              (at(75),))
    c.execute("INSERT INTO chat_messages (thread_id, sender, kind, body, created_at) VALUES (1,'lm.req','system','x',?)", (at(76),))
    c.execute(au, ("MyPassw0rd!", "login_failed", at(80)))
    c.execute(au, ("lm.admin", "login_failed", at(80)))
    c.execute(au, ("lm.req", "hrm_pay_advance_request", at(81)))  # HR: not told
    c.execute(ev, (pr, "lm.req", "comment", lm._utc(time.time() - 70 * 86400)))      # older than KEEP_DAYS
    # today: something 10 minutes before the monitor saw them, and one thing it recorded itself
    now = time.time()
    c.execute(ev, (pr, "lm.req", "comment", lm._utc(now - 900)))
    c.execute("INSERT INTO live_events (at, username, kind, act) VALUES (?,'lm.req','do','live.do.comment')", (lm._utc(now - 300),))
    c.execute(ev, (pr, "lm.req", "comment", lm._utc(now - 300)))
    c.execute("INSERT INTO live_days (username, day, first_at, last_at, visits, minutes, views, actions) "
              "VALUES ('lm.req',?,?,?,1,4,2,1)", (lm._day(now), lm._utc(now - 300), lm._utc(now - 60)))
    c.commit()
    before = {t: c.execute("SELECT COUNT(*) n FROM " + t).fetchone()["n"]
              for t in ("audit_logs", "pr_events", "mnt_audit", "wh_movements", "chat_messages")}
    c.close()
    lm._write(False)
    ok("not while the system is starting", len(q("SELECT id FROM live_events")) == 1)
    lm._write()
    ok("the first round fills it in", lm._t["fill"] == float("inf"), lm._t["fill"])
    rows = q("SELECT * FROM live_events ORDER BY at, id")
    old = [(r["kind"], r["act"], r["ref"] or "") for r in rows if r["username"] == "lm.req" and r["at"][:10] == at(0)[:10]]
    ok("one line per thing done, with its record", old == [
        ("in", "live.do.in", ""), ("do", "live.do.pr_new", "pr:%d" % pr), ("do", "live.do.tk_diag", "tk:7"),
        ("do", "live.do.stock_in", ""), ("do", "live.do.quote_pick", "pr:%d" % pr), ("do", "live.do.msg", "")], old)
    text = repr(rows)
    ok("no typed password, no words, no removed account, nothing from HR, nothing too old",
       not [w for w in ("MyPassw0rd", "secret", "nobody.now", "system", "advance") if w in text] and len(rows) == 9,
       (len(rows), rows))
    day = q("SELECT * FROM live_days WHERE username='lm.req' ORDER BY day")
    ok("that day: 1 visit, 5 actions, and no time or pages made up", len(day) == 2 and
       [day[0][k] for k in ("visits", "actions", "minutes", "views", "refused")] == [1, 5, 0, 0, 0], day)
    ok("today: the action before it is added, the visit is not counted twice",
       [day[1][k] for k in ("visits", "actions", "minutes", "views")] == [1, 2, 4, 2]
       and day[1]["first_at"] == lm._utc(now - 900), day[1])
    ok("a wrong password is not a visit", not q("SELECT * FROM live_days WHERE username='lm.admin'"))
    ok("a second time adds nothing", lm.backfill() == 0 and len(q("SELECT id FROM live_events")) == len(rows))
    ok("the records themselves are as they were", before == {t: q("SELECT COUNT(*) n FROM " + t)[0]["n"] for t in before})
    o = get("/admin/live/overview?days=30")
    row = [r for r in o["rows"] if r["u"] == "lm.req"][0]
    ok("30 days on the screen", (row["logins"], row["visits"], row["actions"], row["minutes"]) == (1, 2, 7, 4), row)
    ok("time is said to count from today, not from then", o["since"] == o["partial"] == lm._day(now)
       and not get("/admin/live/overview?days=1")["partial"], o["since"])
    f = get("/admin/live/person/lm.req")
    ok("the person's file: old days, in order of time", f["since"] == lm._day(now)
       and [e["t"] for e in f["events"]] == sorted(e["t"] for e in f["events"]) and len(f["events"]) == 8
       and [d["actions"] for d in f["days"]][3] == 5, (f["since"], [d["actions"] for d in f["days"]]))
    import io
    import openpyxl
    head = lambda n: [c.value for c in openpyxl.load_workbook(io.BytesIO(     # noqa: E731
        sup.get("/admin/live.xlsx?days=%d" % n, headers=NAV).data)).active[1]]
    ok("the sheet says since when time is counted", "Minutes online (from %s)" % lm._day(now) in head(30)
       and "Minutes online" in head(1), head(30))


def main():
    app = create_app()
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    ids = {}
    with app.app_context():
        c = get_db()
        for u, role in (("lm.super", "super_admin"), ("lm.admin", "admin"), ("lm.req", "super_admin"),
                        ("lm.anon", "super_admin"), ("=lm.cell()", "admin")):
            c.execute("INSERT INTO users (username,password_hash,full_name,role,is_active,email,created_at) "
                      "VALUES (?,'x',?,?,1,?,'2026-01-01')", (u, u.title(), role, u + "@example.test"))
            ids[u] = c.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        c.commit()
        c.close()
        from app.approvals import services as svc
        pr = svc.create_pr({"title": "Live", "department": "IT", "currency": "EGP"},
                           [{"item": "A", "qty": 1, "unit_price": 5, "vendor": "V"}],
                           {"id": ids["lm.req"], "username": "lm.req", "role": "super_admin", "full_name": "R"},
                           submit=True, priced=True)[0]
        no = q("SELECT pr_no FROM pr_requests WHERE id=?", pr)[0]["pr_no"]

    def client(u):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[u], 0, "tok"
        return cl
    sup, adm, req = client("lm.super"), client("lm.admin"), client("lm.req")

    def poll(since=0):
        return sup.get("/admin/live/poll?since=%d" % since, headers=XHR).get_json()

    def mine(d, u="lm.req"):
        return [e for e in d["feed"] if e["u"] == u]

    print("1. every action name is a real page, every text exists in three languages")
    import json
    posts = {r.endpoint for r in app.url_map.iter_rules() if "POST" in r.methods}
    ok("ACTS name real POST endpoints", not [e for e in lm.ACTS if e not in posts], [e for e in lm.ACTS if e not in posts])
    keys = set(lm.ACTS.values()) | {a for _k, a in lm._AUDIT.values()} | {"live.room." + r for r in lm.ROOMS} \
        | set(lm._REF_PAGE.values()) | {"live.do.err", "live.do.denied", "live.do.save", "live.do.download"}
    for lang in ("en", "ar", "tr"):
        d = json.load(open(os.path.join(app.static_folder, "i18n", lang + ".json"), encoding="utf-8"))
        ok("texts in " + lang, not [k for k in keys if k not in d], [k for k in keys if k not in d])
    ok("every room is known", {lm.room_of(r.endpoint) for r in app.url_map.iter_rules()} <= set(lm.ROOMS))

    print("2. only a super admin sees it")
    for path in ("/admin/live", "/admin/live/poll", "/admin/live/overview", "/admin/live/person/lm.req", "/admin/live.xlsx"):
        code = adm.get(path, headers=NAV).status_code
        ok("%s refuses an admin" % path, code in (403, 404), code)
        code = sup.get(path, headers=NAV).status_code
        ok("%s opens for a super admin" % path, code == 200, code)
        code = app.test_client().get(path, headers=NAV).status_code
        ok("%s needs a sign-in" % path, code == 302, code)

    print("3. pages, actions, refusals")
    seq = poll()["seq"]
    req.get("/procurement/pr/%d" % pr, headers=NAV)
    d = poll(seq)
    p = [x for x in d["people"] if x["u"] == "lm.req"][0]
    ok("a page opened: the person is in Procurement on that request",
       p["room"] == "procurement" and d["names"][p["r"]] == no and not p["idle"], p)
    ok("and one line says so", [e["k"] for e in mine(d)] == ["view"], mine(d))
    req.get("/procurement/pr/%d" % pr, headers=NAV)
    ok("a reload adds no line", not mine(poll(d["seq"])))
    req.get("/chat/unread", headers=dict(XHR, Referer="http://localhost/maintenance/machines"))
    d = poll(d["seq"])
    p = [x for x in d["people"] if x["u"] == "lm.req"][0]
    ok("the tab in front says where they are, without a line", p["room"] == "maintenance" and not mine(d), p)
    r = req.post("/procurement/pr/%d/comment" % pr, data={"_csrf": "tok", "body": "secret words"}, headers=NAV)
    d = poll(d["seq"])
    ok("a comment is an action", [(e["k"], e["a"]) for e in mine(d)] == [("do", "live.do.comment")], (r.status_code, mine(d)))
    ok("what was written is not in it", "secret words" not in json.dumps(d))
    req.post("/procurement/pr/%d/send-back" % pr, data={"_csrf": "tok"}, headers=NAV)
    d = poll(d["seq"])
    ok("a refused action is a refusal, with the reason they were given",
       [e["k"] for e in mine(d)] == ["no"] and mine(d)[0]["n"], mine(d))
    adm.get("/admin/errors", headers=NAV)
    ok("the monitor and its polls count for nobody", not [e for e in poll(d["seq"])["feed"] if "poll" in e["p"]])

    req.post("/procurement/pr/99999999999/comment", data={"_csrf": "tok", "body": "x"}, headers=NAV)
    ok("a number no record can have is not kept as one", not [e for e in mine(poll(d["seq"])) if e["r"]])
    s = poll()["seq"]
    with req.session_transaction() as sess:
        sess["_flashes"] = [("error", "an old refusal")]
    req.post("/procurement/pr/%d/comment" % pr, data={"_csrf": "tok", "body": "again"}, headers=NAV)
    ok("an old message does not make a new action a refusal", [e["k"] for e in mine(poll(s))] == ["do"], mine(poll(s)))
    s = poll()["seq"]
    with get_db_for(app) as c:
        c.execute("UPDATE users SET sig_png='data:image/png;base64,AA==' WHERE username='lm.req'")
        c.commit()
    r = req.post("/procurement/bulk-sign", data={"_csrf": "tok", "pr_id": ["987654"]}, headers=NAV)
    ok("signing several, all refused, is a refusal", [e["k"] for e in mine(poll(s))] == ["no"], (r.status_code, mine(poll(s))))

    with get_db_for(app) as c:
        c.execute("UPDATE users SET lang_pref='ar' WHERE username='lm.super'")
        c.commit()
    said = [e["n"] for e in mine(poll(d["seq"])) if e["k"] == "no" and e["n"]]
    ok("what a refusal said is in the reader's language", said and re.search("[\u0600-\u06ff]", "".join(said)), said)

    print("4. never kept")
    d = poll()
    before, room = d["seq"], [x["room"] for x in d["people"] if x["u"] == "lm.req"]
    for path in ("/hr/ethics", "/hr/surveys"):
        req.get(path, headers=NAV)
    req.post("/hr/ethics", data={"_csrf": "tok", "category": "x", "body": "report"}, headers=NAV)
    req.get("/chat/unread", headers=dict(XHR, Referer="http://localhost/hr/ethics"))
    d = poll(before)
    ok("ethics reports and surveys leave no line", not mine(d), mine(d))
    ok("and the person stays where they were", [x["room"] for x in d["people"] if x["u"] == "lm.req"] == room,
       [x for x in d["people"] if x["u"] == "lm.req"])
    anon = client("lm.anon")                                     # opens nothing but the ethics page
    page = anon.get("/hr/ethics", headers=NAV).status_code
    anon.post("/hr/ethics", data={"_csrf": "tok", "category": "x", "body": "report"}, headers=NAV)
    for path in ("/chat/unread", "/notifications/feed", "/api/status"):
        anon.get(path, headers=dict(XHR, Referer="http://localhost/hr/ethics"))
    lm.flush()
    ok("someone who only reports to ethics was never here", page == 200 and "lm.anon" not in lm._people
       and not q("SELECT * FROM live_days WHERE username='lm.anon'"), (page, lm._people.get("lm.anon")))
    from app.services import errlog
    kept = []
    real, errlog.record = errlog.record, lambda *a, **k: kept.append(a) or "E-TEST"
    ep = next(r.endpoint for r in app.url_map.iter_rules() if r.rule == "/hr/ethics" and "GET" in r.methods)
    view, app.view_functions[ep] = app.view_functions[ep], lambda *a, **k: 1 / 0
    app.config["PROPAGATE_EXCEPTIONS"] = False
    anon.get("/hr/ethics", headers=NAV)
    app.view_functions[ep], errlog.record = view, real
    ok("a fault on that page is kept without the name", kept and kept[0][3] == "", [k[1:] for k in kept])
    with app.test_request_context():
        log_audit("MyPassw0rd!", "login_failed", "Invalid credentials", "10.0.0.1")
        log_audit("LM.REQ@example.test", "login_failed", "Invalid credentials", "10.0.0.1")
    d = poll(d["seq"])
    ok("a password typed as the name is not shown", "MyPassw0rd" not in json.dumps(d)
       and [e["u"] for e in d["feed"] if e["k"] == "fail"] == ["", "lm.req"], d["feed"])

    print("5. the database keeps the same story")
    lm.flush()
    rows = q("SELECT * FROM live_events ORDER BY id")
    ok("no typed password in the table", "MyPassw0rd!" not in json.dumps(rows))
    ok("no ethics or survey row", not [r for r in rows if "ethic" in json.dumps(r) or "survey" in json.dumps(r)])
    day = q("SELECT * FROM live_days WHERE username='lm.req'")
    ok("one row for the day: 1 visit, 1 page, 2 actions, 3 refusals",
       len(day) == 1 and (day[0]["visits"], day[0]["views"], day[0]["actions"], day[0]["refused"]) == (1, 1, 2, 3), day)
    lm._people.clear()                                           # the server restarts within the visit
    req.get("/procurement/", headers=NAV)
    lm.flush()
    ok("a restart is not a new visit", q("SELECT visits FROM live_days WHERE username='lm.req'")[0]["visits"] == 1)
    lm._people["lm.req"]["seen"] -= lm.VISIT_GAP + 5             # back after half an hour
    req.get("/procurement/vendors", headers=NAV)
    lm.flush()
    ok("coming back later is", q("SELECT visits FROM live_days WHERE username='lm.req'")[0]["visits"] == 2)
    n = len(q("SELECT id FROM live_events"))
    c = get_db()
    c.execute("ALTER TABLE live_days RENAME TO live_days_x")
    c.commit()
    c.close()
    req.get("/my-work", headers=NAV)
    lm.flush()
    c = get_db()
    c.execute("ALTER TABLE live_days_x RENAME TO live_days")
    c.commit()
    c.close()
    lm.flush()
    ok("a failed write is kept for the next round, once", len(q("SELECT id FROM live_events")) == n + 1)

    import app.db as db_mod
    n = len(q("SELECT id FROM live_events"))
    req.get("/profile", headers=NAV)
    real_db, db_mod.get_db = db_mod.get_db, lambda: 1 / 0          # the database does not answer at all
    lm.flush()
    db_mod.get_db = real_db
    lm.flush()
    ok("nothing is lost while the database is away", len(q("SELECT id FROM live_events")) == n + 1)
    d = {"minutes": 9, "visits": 0}
    lm._was_here(d)
    ok("online since before midnight is one visit, not none", d["visits"] == 1)
    import io
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(sup.get("/admin/live.xlsx", headers=NAV).data)).active
    ok("a name cannot become a formula in the sheet", not [c for row in ws.iter_rows() for c in row if c.data_type == "f"])

    print("6. sign-in, sign-out, table, person")
    with app.test_request_context():
        log_audit("lm.req", "login", "Successful login", "10.0.0.9")
    o = sup.get("/admin/live/overview", headers=XHR).get_json()
    row = [r for r in o["rows"] if r["u"] == "lm.req"][0]
    ok("the table counts sign-ins and visits", (row["logins"], row["visits"]) == (1, 2), row)
    ok("the week has this hour", len(o["week"]) == 1 and list(o["week"].values())[0][0] >= 1, o["week"])
    f = sup.get("/admin/live/person/lm.req", headers=XHR).get_json()
    ok("the person's file has the story", len(f["days"]) == 14 and f["events"] and f["logins_today"] == 1, f["days"][-1])
    ok("nobody = 404", sup.get("/admin/live/person/nobody", headers=XHR).status_code == 404)
    with app.test_request_context():
        log_audit("lm.req", "logout", "User logged out", "10.0.0.9")
    ok("signing out leaves the room at once", "lm.req" not in [x["u"] for x in poll()["people"]])
    sup.get("/my-work", headers=NAV)
    ok("an open screen is online", [x for x in poll()["people"] if x["u"] == "lm.super"])
    lm._people["lm.super"]["seen"] = time.time() - lm.ONLINE_SECONDS - 1
    ok("a closed screen is offline", not [x for x in poll()["people"] if x["u"] == "lm.super"])

    get = lambda path: sup.get(path, headers=XHR).get_json()     # noqa: E731
    print("7. the pulse")
    b = sup.get("/admin/live/poll", headers=XHR).get_json()
    n = b["beat"]
    req.get("/api/health")
    app.test_client().get("/login", headers=NAV)
    b2 = sup.get("/admin/live/poll?beat=%d" % n, headers=XHR).get_json()
    ok("one request, one beat; health checks and the monitor are not beats", len(b2["beats"]) == 1, b2["beats"])
    lm_record, lm._record = lm._record, lambda resp: 1 / 0
    ok("a fault in the monitor never breaks a page", app.test_client().get("/login", headers=NAV).status_code == 200)
    lm._record = lm_record

    past(app, ids, pr, sup, get)

    print("\n%s" % ("ALL PASS" if not FAILS else "FAILED: %s" % FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

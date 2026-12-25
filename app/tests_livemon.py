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

    print("\n%s" % ("ALL PASS" if not FAILS else "FAILED: %s" % FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

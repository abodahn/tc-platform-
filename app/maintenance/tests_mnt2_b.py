# -*- coding: utf-8 -*-
"""
Lane B (board, lists, dashboard, queues) — executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_mnt2_b

  1. kanban: a drop never rejects / cancels / closes / assigns-to-nobody; safe moves
     (assigned->diagnosis, diagnosis->repair) still work; assign / test / close drops
     return goto=<ticket page>; a raw 'target' gets the same allowlist; 403 for non-managers.
  2. tickets list: open-only by default, 'show closed' toggle, status=open / parts,
     chips mine / none / reported / close / parts / overdue, technician, line, search,
     paging (and bad page values), list view with age + SLA.
  3. dashboard: tiles link to lists that count the same; workload panel by permission
     (extra_perms technician counted, requester not), the running session shown;
     downtime this month only counts tickets that stopped production.
  4. /floor: matched by username too, testing/resolved split off, 'My reports'.
  5. /my-work: translated status, 'Try the machine' for the reporter, 'Your turn' for the
     technician, 'Waiting for you to close' for managers only.
  6. every mt2b.* key in en/ar/tr, Arabic script, files still CRLF.
"""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mnt2b_"))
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
from app.maintenance import queues as mq                        # noqa: E402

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


def mkuser(username, role, full_name=None, extra=None):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at, extra_perms) VALUES (?,?,?,?,1,'en','2026-01-01',?)",
      (username, generate_password_hash("x"), full_name if full_name is not None else "T " + username,
       role, extra))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


N = [0]


def ticket(status, assigned=None, requester=None, req_uid=None, line="LB1", code="B-001",
           stopped=0, due=None, created=None, priority="medium", desc="belt noise"):
    N[0] += 1
    tid = x("INSERT INTO mnt_tickets (ticket_no, requester, requester_user_id, line_no, machine_code, "
            "description, priority, status, assigned_to, production_stopped, resolution_due, created_at, "
            "is_active) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
            ("TB-%04d" % N[0], requester, req_uid, line, code, desc, priority, status, assigned, stopped,
             due, created or ago(90)))
    return tid


def status_of(tid):
    return one("SELECT status FROM mnt_tickets WHERE id=?", (tid,))["status"]


def move(cl, tid, **body):
    return cl.post("/maintenance/tickets/%d/move" % tid, json=body, headers={"X-CSRF-Token": cl.tok})


def page(cl, url):
    r = cl.get(url)
    return r.status_code, r.get_data(as_text=True)


def total(html):
    m_ = re.search(r"data-count-plain>(\d+)<", html)
    return int(m_.group(1)) if m_ else -1


with app.app_context():
    x("UPDATE mnt_tickets SET is_active=0")        # demo seed out of the way
    MGR = mkuser("b_mgr", "maintenance_manager", "Boss B")
    TECH = mkuser("b_tech", "maintenance_technician", "Tech One")
    TECH2 = mkuser("b_tech2", "maintenance_technician", "")          # no full name: label = username
    XTECH = mkuser("b_xtech", "finance_user", "Extra Tech", json.dumps(["maint_view", "maint_technician"]))
    REQ = mkuser("b_req", "maintenance_requester", "Line Leader")
    cm, ct, ct2, cr = client(MGR), client(TECH), client(TECH2), client(REQ)

    # ------------------------------------------------------------------ (1)
    print("\n(1) kanban drag rules")
    t_new = ticket("submitted")
    r = move(cm, t_new, col=1).get_json()
    ck("submitted -> Assigned column: refused, goto ticket page",
       r["ok"] is False and r["error"] == "mt2b.kb_use_form" and r["goto"].endswith("/tickets/%d" % t_new), r)
    ck("... and stays submitted (nobody 'assigned')", status_of(t_new) == "submitted")
    r = move(cm, t_new, col=5).get_json()
    ck("submitted -> Closed column: refused, NOT rejected", r["ok"] is False and status_of(t_new) == "submitted", r)
    ck("submitted -> Ready-to-close column refused", move(cm, t_new, col=4).get_json()["ok"] is False)
    r = move(cm, t_new, target="rejected").get_json()
    ck("raw target=rejected refused", r["ok"] is False and status_of(t_new) == "submitted", r)
    ck("allow list of a new card = Assigned column only", r["allow"] == [1], r["allow"])

    t_as = ticket("assigned", "Tech One")
    ck("assigned -> Closed column: refused, NOT cancelled",
       move(cm, t_as, col=5).get_json()["ok"] is False and status_of(t_as) == "assigned")
    r = move(cm, t_as, target="cancelled").get_json()
    ck("raw target=cancelled refused", r["ok"] is False and status_of(t_as) == "assigned")
    r = move(cm, t_as, col=1).get_json()
    ck("assigned -> diagnosis (same column) is a safe move", r["ok"] is True and status_of(t_as) == "diagnosis", r)
    ck("diagnosis -> Spare column refused (needs the diagnosis form)",
       move(cm, t_as, col=2).get_json()["ok"] is False and status_of(t_as) == "diagnosis")
    r = move(cm, t_as, col=3).get_json()
    ck("diagnosis -> repair is a safe move", r["ok"] is True and status_of(t_as) == "repair", r)
    ck("repair dropped on its own column does NOT skip to testing",
       move(cm, t_as, col=3).get_json()["ok"] is False and status_of(t_as) == "repair")
    ck("repair -> Spare column refused", move(cm, t_as, col=2).get_json()["ok"] is False)
    ck("repair card may not be dragged anywhere", move(cm, t_as, col=0).get_json()["allow"] == [])

    t_test = ticket("testing", "Tech One")
    r = move(cm, t_test, col=4).get_json()
    ck("testing -> Ready to close: goto (record test form), still testing",
       r["ok"] is False and r["goto"] and status_of(t_test) == "testing", r)
    t_res = ticket("resolved", "Tech One")
    r = move(cm, t_res, col=5).get_json()
    ck("resolved -> Closed: goto (close form), NOT closed by the board",
       r["ok"] is False and r["goto"] and status_of(t_res) == "resolved", r)
    ck("closed tickets cannot be dragged", move(cm, ticket("closed"), col=0).get_json()["ok"] is False)
    ck("bad column index refused", move(cm, t_new, col=99).get_json()["ok"] is False)
    ck("technician cannot move (403)", move(ct, t_new, col=1).status_code == 403)
    _, html = page(cm, "/maintenance/tickets")
    allow = re.search(r'data-move-url="/maintenance/tickets/%d/move"\s+data-allow="([^"]*)"' % t_new, html)
    ck("board renders a new card droppable on column 1 only", allow and allow.group(1).split() == ["1"],
       allow and allow.group(1))
    ck("board has the Ready to close + Closed columns", "mt2b.col_ready" in html and "mt2b.col_closed" in html)

    # ------------------------------------------------------------------ (2)
    print("\n(2) tickets list")
    x("UPDATE mnt_tickets SET is_active=0 WHERE id>0")
    a1 = ticket("assigned", "Tech One", line="LB1", code="SM-777", desc="needle breaks")
    a2 = ticket("repair", "b_tech", line="LB2", code="SM-778")                   # stored by username
    a3 = ticket("submitted", None, requester="Line Leader", req_uid=REQ["id"], line="LB2", due=ago(30))
    a4 = ticket("waiting_approval", "Tech One", line="LB1")
    a5 = ticket("resolved", "Tech One", line="LB1")
    a6 = ticket("closed", "Tech One", line="LB1", code="SM-777")
    a7 = ticket("submitted", "", requester="Someone", line="LB3", due=ago(-600))  # not overdue
    a8 = ticket("testing", "Tech One", requester="Line Leader", line="LB1", due=ago(30))  # waiting others: not overdue

    def ids(html):
        return {int(i) for i in re.findall(r'/maintenance/tickets/(\d+)"', html)}

    s_, h = page(cm, "/maintenance/tickets")
    ck("default list = open only (closed hidden)", s_ == 200 and a6 not in ids(h) and a1 in ids(h), ids(h))
    ck("count shows 7 open", total(h) == 7, total(h))
    _, h = page(cm, "/maintenance/tickets?closed=1")
    ck("'show closed' toggle includes closed", a6 in ids(h) and total(h) == 8)
    _, h = page(cm, "/maintenance/tickets?status=open")
    ck("status=open (dashboard link) is NOT empty", total(h) == 7, total(h))
    _, h = page(cm, "/maintenance/tickets?status=closed")
    ck("explicit status=closed shows closed", ids(h) & {a1, a6} == {a6})
    _, h = page(cm, "/maintenance/tickets?status=parts")
    ck("status=parts = spare & approval statuses", ids(h) & {a1, a2, a3, a4, a5} == {a4})
    _, h = page(ct, "/maintenance/tickets?f=mine")
    ck("Mine matches the full name AND the username", {a1, a2, a4, a5, a8} <= ids(h) and a3 not in ids(h), ids(h))
    _, h = page(cm, "/maintenance/tickets?f=none")
    ck("Unassigned = NULL or empty technician", ids(h) & {a1, a3, a7} == {a3, a7})
    _, h = page(cr, "/maintenance/tickets?f=reported")
    ck("Reported by me = by user id or name", ids(h) & {a3, a8, a7, a1} == {a3, a8}, ids(h))
    _, h = page(cm, "/maintenance/tickets?f=close")
    ck("Waiting to close = resolved", ids(h) & {a1, a5, a8} == {a5})
    _, h = page(cm, "/maintenance/tickets?f=overdue")
    ck("Overdue = past due, not yet repaired", ids(h) & {a3, a7, a8, a1} == {a3}, ids(h))
    ck("overdue badge on the board card", 'mt2b.overdue' in page(cm, "/maintenance/tickets")[1])
    _, h = page(cm, "/maintenance/tickets?tech=Tech+One")
    ck("technician filter (by name, also rows stored by his username)", ids(h) & {a1, a2, a4, a3} == {a1, a2, a4})
    _, h = page(cm, "/maintenance/tickets?line=LB2")
    ck("line filter", ids(h) & {a1, a2, a3} == {a2, a3})
    _, h = page(cm, "/maintenance/tickets?q=sm-777")
    ck("search by machine code, case-insensitive, open only", ids(h) & {a1, a6, a2} == {a1})
    _, h = page(cm, "/maintenance/tickets?q=TB-")
    ck("search by ticket no", total(h) == 7)
    _, h = page(cm, "/maintenance/tickets?q=needle")
    ck("search in the problem text", ids(h) & {a1, a2} == {a1})
    _, h = page(cm, "/maintenance/tickets?q=%27%3B--")
    ck("search with quotes is safe", "data-count-plain>0<" in h)
    _, h = page(cm, "/maintenance/tickets?view=list")
    ck("list view: table with age and SLA, no drag script",
       "<table" in h and "mt2b.u_" in h and "tc-kanban.js" not in h and "mt2b.overdue" in h)
    ck("list view shows Unassigned tag", "mt2b.f_none" in h)
    ck("filter bar: search, technician, line, closed toggle, chips",
       all(k in h for k in ('name="q"', 'name="tech"', 'name="line"', 'name="closed"', "f=reported", "f=overdue")))
    for _ in range(mq.PAGE + 3):
        ticket("submitted", None, line="LBP")
    _, h1 = page(cm, "/maintenance/tickets?line=LBP&view=list")
    _, h2 = page(cm, "/maintenance/tickets?line=LBP&view=list&page=2")
    ck("paging: page 1 = %d rows, page 2 = 3" % mq.PAGE,
       len(ids(h1)) == mq.PAGE and len(ids(h2)) == 3 and total(h1) == mq.PAGE + 3, (len(ids(h1)), len(ids(h2))))
    ck("pager keeps the filters", "line=LBP" in h1 and "page=2" in h1)
    ck("bad page values -> 200", all(cm.get("/maintenance/tickets?page=" + v).status_code == 200
                                     for v in ("abc", "-1", "0", "%C2%B2", "99999999999", "1234567abc")))
    _, h = page(cm, "/maintenance/tickets?_external=1&_scheme=javascript&_anchor=x&line=LBP")
    ck("url_for control args from the query string are not echoed into links",
       "javascript:" not in h and "#x" not in h and "_scheme" not in h)
    x("UPDATE mnt_tickets SET is_active=0 WHERE line_no='LBP'")
    # queue chips carry the other filters, replace the status; status=open = 'All open'
    _, h = page(cm, "/maintenance/tickets?q=needle&line=LB2&tech=Tech+One&priority=high&closed=1&status=closed&view=list&page=2")
    nav = h.split('data-i18n-title="mt2b.queues"')[1].split("</nav>")[0]
    mine = [a for a in re.findall(r'href="([^"]*)"', nav) if "f=mine" in a]
    ck("chip link keeps q / line / tech / priority / closed / view",
       mine and all(k in mine[0] for k in ("q=needle", "line=LB2", "tech=Tech", "priority=high", "closed=1", "view=list")), mine)
    ck("chip link drops status and page", mine and "status=" not in mine[0] and "page=" not in mine[0], mine)
    ck("a non-open status highlights no chip", "aria-current" not in nav)
    for url in ("/maintenance/tickets?status=open", "/maintenance/tickets"):
        nav = page(cm, url)[1].split('data-i18n-title="mt2b.queues"')[1].split("</nav>")[0]
        cur = re.search(r'aria-current="page"\s+href="[^"]*"><span data-i18n="([^"]+)"', nav)
        ck("%s highlights the All open chip" % url, cur and cur.group(1) == "mt2b.all_open", nav[:300])
    nav = page(ct, "/maintenance/tickets?f=mine&status=open")[1].split('data-i18n-title="mt2b.queues"')[1].split("</nav>")[0]
    cur = re.search(r'aria-current="page"\s+href="[^"]*"><span data-i18n="([^"]+)"', nav)
    ck("f=mine&status=open highlights Mine", cur and cur.group(1) == "mt2b.f_mine")
    form = h.split("m-filters-form")[1].split("</form>")[0]
    ck("no hard-coded English aria-label in the filter bar / queue / pager navs",
       'aria-label="' not in form and 'aria-label="Queues"' not in h and 'aria-label="Pages"' not in h)
    ck("filter controls named via translated title",
       all('data-i18n-title="%s"' % k in form for k in ("mt2b.search", "m.status", "m.priority", "mt2b.technician", "mt2b.line")))

    # ------------------------------------------------------------------ (3)
    print("\n(3) dashboard")
    _, h = page(cm, "/maintenance/")
    ck("Open tile -> status=open", 'href="/maintenance/tickets?status=open"' in h)
    ck("Waiting spare tile -> tickets?status=parts (not machines)",
       'href="/maintenance/tickets?status=parts"' in h and "machines?status=waiting_spare" not in h)
    ck("Unassigned / Overdue / Waiting to close tiles",
       all('href="/maintenance/tickets?f=%s"' % f in h for f in ("none", "overdue", "close")))

    def tile(html, href):
        m_ = re.search(r'href="%s">.*?data-count="(\d+)"' % re.escape(href), html, re.S)
        return int(m_.group(1)) if m_ else -1
    for href in ("/maintenance/tickets?status=open", "/maintenance/tickets?status=parts",
                 "/maintenance/tickets?f=none", "/maintenance/tickets?f=overdue", "/maintenance/tickets?f=close"):
        ck("tile count == list count: " + href, tile(h, href) == total(page(cm, href)[1]),
           (tile(h, href), total(page(cm, href)[1])))
    ck("workload panel lists technicians by permission",
       "Tech One" in h and "Extra Tech" in h and "b_tech2" in h and "Line Leader" not in h.split("mt2b.workload")[1][:4000])
    x("INSERT INTO mnt_labour (ticket_id, user_id, username, started_at, created_at) VALUES (?,?,?,?,?)",
      (a1, TECH["id"], "b_tech", ago(20), ago(20)))
    _, h = page(cm, "/maintenance/")
    wl = h.split("mt2b.workload")[1].split("</table>")[0]
    row = re.search(r"<b>Tech One</b>.*?</tr>", wl, re.S).group(0)
    ck("workload: open count (name + username, not testing/resolved) links to his list", "tickets?tech=Tech+One" in row and "<b>3</b>" in row, row)
    ck("workload: working now on SM-777", "SM-777" in row)
    ck("workload: idle technician is Free", "mt2b.free" in re.search(r"<b>Extra Tech</b>.*?</tr>", wl, re.S).group(0))
    ck("dashboard renders for a requester", cr.get("/maintenance/").status_code == 200)
    month = datetime.now(timezone.utc).strftime(TS)
    d1 = ticket("closed", "Tech One", stopped=1)
    d2 = ticket("closed", "Tech One", stopped=0)
    x("UPDATE mnt_tickets SET total_downtime_min=?, closed_at=? WHERE id=?", (40, month, d1))
    x("UPDATE mnt_tickets SET total_downtime_min=?, closed_at=? WHERE id=?", (500, month, d2))
    _, h = page(cm, "/maintenance/")
    m_ = re.search(r'data-count="(\d+)"[^>]*>[^<]*</div>\s*<div class="klabel" data-i18n="mt2b.downtime_stopped"', h)
    ck("downtime this month counts only production-stopped tickets (40, not 540)", m_ and m_.group(1) == "40",
       m_ and m_.group(1))
    rep = cm.get("/maintenance/reports/export/downtime.csv").get_data(as_text=True)
    ck("downtime report skips tickets that did not stop production", "540" not in rep and "500" not in rep, rep[:200])

    # ------------------------------------------------------------------ (4)
    print("\n(4) /floor")
    _, h = page(ct, "/maintenance/floor")
    mine_part = h.split("mt2b.waiting_others")[0]
    ck("floor: ticket stored by username shows in My work", "/maintenance/tickets/%d\"" % a2 in mine_part)
    ck("floor: testing/resolved moved to 'waiting for others'",
       "/maintenance/tickets/%d\"" % a5 not in mine_part and "/maintenance/tickets/%d\"" % a5 in h)
    _, h = page(cr, "/maintenance/floor")
    ck("floor: line leader sees 'My reports' with his ticket",
       "mt2b.my_reports" in h and "/maintenance/tickets/%d\"" % a3 in h.split("mt2b.my_reports")[1])
    ck("floor: link to all my reports", "f=reported" in h)

    # ------------------------------------------------------------------ (5)
    print("\n(5) /my-work")
    _, h = page(cr, "/my-work")
    ck("my-work: status translated (no raw code in a tag)", 'data-i18n="mx.testing"' in h and '<span class="tag">testing<' not in h)
    ck("my-work: reporter gets 'Try the machine' on a testing ticket", "mf.try_it" in h)
    ck("my-work: no close queue for a requester", "mt2b.close_queue" not in h)
    _, h = page(ct, "/my-work")
    ck("my-work: technician sees 'Your turn'", "mt2b.your_turn" in h)
    ck("my-work: technician gets no 'Try the machine' on his own repair", "mf.try_it" not in h)
    ck("my-work: technician gets no close queue", "mt2b.close_queue" not in h)
    _, h = page(cm, "/my-work")
    ck("my-work: manager sees 'Waiting for you to close' with the resolved ticket",
       "mt2b.close_queue" in h and "/maintenance/tickets/%d\"" % a5 in h.split("mt2b.close_queue")[1])

    # ------------------------------------------------------------------ RTL / phone sanity
    x("UPDATE users SET lang_pref='ar' WHERE id=?", (MGR["id"],))
    for url in ("/maintenance/tickets", "/maintenance/tickets?view=list", "/maintenance/", "/maintenance/floor", "/my-work"):
        s_, h = page(cm, url)
        ck("ar render 200: " + url, s_ == 200)
    ck("no fixed px widths on the new filter inputs", "width:2" not in page(cm, "/maintenance/tickets")[1].split("m-filters")[1][:3000])

# ---------------------------------------------------------------------- (6)
print("\n(6) i18n")
I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
used = set()
for p in ("templates/maintenance/tickets.html", "templates/maintenance/dashboard.html",
          "templates/maintenance/floor.html", "templates/my_work.html", "routes/maintenance.py",
          "maintenance/constants.py"):
    used |= set(re.findall(r"\bmt2b\.[a-z_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
need = {k for k in used if not k.endswith("_")} | {"mt2b.u_" + u for u in "mhd"}
missing = sorted(k for k in need for lg in dicts if k not in dicts[lg])
ck("every mt2b key in en, ar and tr", not missing, missing[:8])
ck("Arabic mt2b values are Arabic script",
   all(re.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mt2b.")))
ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
print("PASS %d FAIL %d" % (len(PASS), len(FAIL)))
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

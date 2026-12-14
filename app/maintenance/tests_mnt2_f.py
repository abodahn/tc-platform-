# -*- coding: utf-8 -*-
"""
Machine heat map (/maintenance/heatmap) — executable proof, throwaway database.

Run:  python -m app.maintenance.tests_mnt2_f

  1. state rules, most urgent wins: stopped > repair > idle > pm_overdue > pm_due > at_risk > ok;
     a fixed ticket waiting for close does not keep a machine 'stopped'; inactive machines are left out.
  2. JSON shape (fleet + one machine), gzip when asked, 404 for an unknown machine.
  3. permissions: no maint_view -> refused (403) on page, JSON and drill-down; signed out -> login.
  4. cost only for cost-allowed users; a price-blind storekeeper and a plain viewer get none.
  5. the fleet costs the SAME number of queries for 10 and for 200 machines.
  6. page renders (nav entry, RTL rules, reduced motion), global search finds it,
     every mt2f.* key in en/ar/tr, Arabic script, files still CRLF.
"""
import gzip
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mnt2f_"))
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
from app.maintenance import heatmap as hm                       # noqa: E402
from app.timefmt import now_local                               # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"
ROOT = Path(__file__).resolve().parents[2]
TODAY = now_local().date()


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def ago(days=0, minutes=0):
    return (datetime.now(timezone.utc) - timedelta(days=days, minutes=minutes)).strftime(TS)


def day(n):
    return (TODAY + timedelta(days=n)).isoformat()


def x(sql, a=()):
    c = get_db()
    try:
        cur = c.execute(sql, a)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def one(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchone()
    finally:
        c.close()


def mkuser(username, role):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,'en','2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    return cl


def machine(code, status="running", line="L1", area="Hall T", crit="medium", active=1, breakdowns=0, cost=0):
    return x("INSERT INTO mnt_machines (code,name,type,brand,model,department,area,line_no,location,criticality,status,"
             "breakdowns,cost_to_date,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (code, "Test " + code, "Lockstitch", "BrandX", "M-1", "Sewing", area, line, "P" + code[-2:], crit, status,
              breakdowns, cost, active, ago()))


_seq = [0]


def ticket(mid, status="submitted", stopped=0, created=None, prio="medium", tech=None, downtime=0):
    _seq[0] += 1
    code = one("SELECT code FROM mnt_machines WHERE id=?", (mid,))["code"]
    return x("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, status, priority, production_stopped, "
             "created_at, assigned_to, total_downtime_min, is_active) VALUES (?,?,?,?,?,?,?,?,?,1)",
             ("MNT-T-%05d" % _seq[0], mid, code, status, prio, stopped, created or ago(minutes=90), tech, downtime))


def plan(mid, due, title="Weekly oiling"):
    return x("INSERT INTO mnt_pm_plans (machine_id, title, frequency, interval_days, next_due, active, created_at) "
             "VALUES (?,?,?,?,?,1,?)", (mid, title, "weekly", 7, due, ago()))


def state_map(data):
    return {m["code"]: m for m in data["machines"]}


def fleet():
    c = get_db()
    try:
        return hm.fleet(c)
    finally:
        c.close()


class Counting:
    """A connection that counts execute() calls."""
    def __init__(self, conn):
        self.conn, self.n = conn, 0

    def execute(self, *a, **k):
        self.n += 1
        return self.conn.execute(*a, **k)


with app.app_context():
    MGR = mkuser("hm_mgr", "maintenance_manager")
    VIEW = mkuser("hm_view", "executive_viewer")
    STORE = mkuser("hm_store", "storekeeper")
    NOBODY = mkuser("hm_nobody", "normal_user")

    print("\n(1) state rules")
    for t_ in ("mnt_tickets", "mnt_pm_work_orders", "mnt_pm_plans", "mnt_machines"):   # drop any seeded demo fleet
        x("DELETE FROM " + t_)
    A = machine("HM-A01")                                  # open ticket, production stopped
    ticket(A, "assigned", stopped=1, tech="Tech One", prio="high")
    plan(A, day(-5))                                       # ... and PM overdue: stopped still wins
    B = machine("HM-B02", status="stopped")                # machine status says stopped
    C = machine("HM-C03", status="stopped")                # stopped, but its ticket is fixed (resolved)
    ticket(C, "resolved", stopped=1)
    D = machine("HM-D04", line="L2")                       # open ticket, still running
    ticket(D, "repair")
    plan(D, day(-2))                                       # PM overdue too: repair wins
    E = machine("HM-E05", status="under_maintenance", line="L2")
    F = machine("HM-F06", line="L2")
    plan(F, day(-1), "Monthly service")
    G = machine("HM-G07", line="L3")                       # plan fine, but an open PM WO is late
    pid = plan(G, day(30))
    x("INSERT INTO mnt_pm_work_orders (pm_no, plan_id, machine_id, scheduled_date, status, created_at) "
      "VALUES ('PM-T-1', ?, ?, ?, 'scheduled', ?)", (pid, G, day(-3), ago()))
    H = machine("HM-H08", line="L3")
    plan(H, day(3))
    H2 = machine("HM-H09", line="L3")                      # due in 20 days: not 'due soon'
    plan(H2, day(20))
    Iid = machine("HM-I10", line="L3", crit="critical", breakdowns=10, cost=1234.5)
    for d_ in (25, 20, 15, 10):                            # 4 repaired faults, every 5 days, last 10 days ago
        ticket(Iid, "closed", created=ago(days=d_), downtime=30)
    I2 = machine("HM-I11", line="L3", crit="critical", breakdowns=10)
    for d_ in (25, 20, 15, 10):
        ticket(I2, "closed", created=ago(days=d_))
    plan(I2, day(-1))                                      # at risk AND PM overdue: PM overdue wins
    J = machine("HM-J12", line="L3")
    K = machine("HM-K13", status="decommissioned", line="L3")
    machine("HM-Z99", active=0)

    data = fleet()
    S = state_map(data)
    expect = {"HM-A01": "stopped", "HM-B02": "stopped", "HM-C03": "ok", "HM-D04": "repair", "HM-E05": "repair",
              "HM-F06": "pm_overdue", "HM-G07": "pm_overdue", "HM-H08": "pm_due", "HM-H09": "ok",
              "HM-I10": "at_risk", "HM-I11": "pm_overdue", "HM-J12": "ok", "HM-K13": "idle"}
    for code, st in expect.items():
        ck(f"{code} -> {st}", S.get(code, {}).get("state") == st, S.get(code))
    ck("inactive machine left out", "HM-Z99" not in S)
    ck("fixed-waiting-close flagged", S["HM-C03"].get("fixed") == 1)
    ck("counts add up to the fleet", sum(data["counts"].values()) == len(data["machines"]) == len(expect), data["counts"])
    ck("counts per state", data["counts"]["stopped"] == 2 and data["counts"]["repair"] == 2
       and data["counts"]["pm_overdue"] == 3 and data["counts"]["idle"] == 1, data["counts"])
    ck("at-risk score >= threshold with reasons", S["HM-I10"]["risk"] >= hm.RISK_AT
       and {w[0] for w in S["HM-I10"]["why"]} >= {"recent_failures", "mtbf"}, S["HM-I10"])
    ck("PM overdue days + plan title", S["HM-F06"]["pm"]["late_days"] == 1 and S["HM-F06"]["pm"]["title"] == "Monthly service",
       S["HM-F06"].get("pm"))
    ck("late PM work order number shown", S["HM-G07"]["pm"]["wo"] == "PM-T-1" and S["HM-G07"]["pm"]["late_days"] == 3,
       S["HM-G07"].get("pm"))
    ck("PM due soon has no late days", "late_days" not in S["HM-H08"]["pm"] or S["HM-H08"]["pm"]["late_days"] == 0)
    ta = S["HM-A01"]["ticket"]
    ck("ticket summary: no, stage, tech, priority, stopped, age",
       ta["no"].startswith("MNT-T-") and ta["stage"] == "reported" and ta["tech"] == "Tech One"
       and ta["priority"] == "high" and ta["stopped"] is True and 85 <= ta["age_min"] <= 95, ta)
    ck("repair ticket stage = working", S["HM-D04"]["ticket"]["stage"] == "working", S["HM-D04"]["ticket"])
    x("UPDATE mnt_tickets SET status='closed' WHERE machine_id=?", (A,))
    x("UPDATE mnt_machines SET status='running' WHERE id=?", (A,))
    ck("closing the ticket: stopped -> pm_overdue", state_map(fleet())["HM-A01"]["state"] == "pm_overdue")

    print("\n(2) JSON shape")
    cm, cv, cs, cn = client(MGR), client(VIEW), client(STORE), client(NOBODY)
    ch = client(mkuser("hm_hr", "hr_user"))
    r = cv.get("/maintenance/heatmap.json")
    body = r.get_json()
    ck("fleet JSON 200 + no-store", r.status_code == 200 and "no-store" in r.headers.get("Cache-Control", ""))
    ck("top-level keys", set(body) >= {"today", "risk_at", "pm_soon_days", "counts", "machines"}, list(body))
    ck("every row has id/code/state, state is known",
       all({"id", "code", "state"} <= set(m) and m["state"] in hm.STATES for m in body["machines"]))
    ck("ok rows are compact (no empty / default fields)",
       all(v not in ("", None, 0) for m in body["machines"] for v in m.values()))
    r = cv.get("/maintenance/heatmap.json", headers={"Accept-Encoding": "gzip, deflate"})
    ck("gzip when the browser accepts it", r.headers.get("Content-Encoding") == "gzip"
       and json.loads(gzip.decompress(r.data))["counts"] == body["counts"])
    d = cm.get("/maintenance/heatmap/m/%d.json" % Iid).get_json()
    ck("drill-down shape", {"code", "brand", "model", "risk", "why", "mtbf", "f90", "downtime_90", "downtime_total",
                            "faults", "plans", "health"} <= set(d), sorted(d))
    ck("drill-down history: 4 faults in 90 d, last 3 listed, MTBF 5 d, 120 min downtime",
       d["f90"] == 4 and len(d["faults"]) == 3 and d["mtbf"] == 5.0 and d["downtime_90"] == 120, d)
    ck("unknown machine -> 404", cm.get("/maintenance/heatmap/m/999999.json").status_code == 404)

    print("\n(3) permissions")
    for url in ("/maintenance/heatmap", "/maintenance/heatmap.json", "/maintenance/heatmap/m/%d.json" % Iid):
        r = cn.get(url)
        # 403, or sent away by the procurement-only scope guard (normal_user): never the data
        ck("no maint_view -> refused " + url, r.status_code == 403 or (r.status_code == 302 and "heatmap" not in
           r.headers.get("Location", "")), (r.status_code, r.headers.get("Location")))
        r = ch.get(url)
        ck("hr_user (no maint_view) -> 403 " + url, r.status_code == 403, (r.status_code, r.headers.get("Location")))
        ck("signed out -> login " + url, app.test_client().get(url).status_code in (302, 401))
    ck("maint_view -> page 200", cv.get("/maintenance/heatmap").status_code == 200)

    print("\n(4) cost")
    ck("manager sees cost to date", cm.get("/maintenance/heatmap/m/%d.json" % Iid).get_json().get("cost_to_date") == 1234.5)
    ck("price-blind storekeeper sees no cost", "cost_to_date" not in cs.get("/maintenance/heatmap/m/%d.json" % Iid).get_json())
    ck("plain viewer sees no cost", "cost_to_date" not in cv.get("/maintenance/heatmap/m/%d.json" % Iid).get_json())
    ck("fleet JSON carries no money at all", "cost" not in cm.get("/maintenance/heatmap.json").get_data(as_text=True))

    print("\n(5) query count does not grow with the fleet")

    def count_for(n):
        x("DELETE FROM mnt_tickets"); x("DELETE FROM mnt_pm_plans"); x("DELETE FROM mnt_pm_work_orders")
        x("DELETE FROM mnt_machines")
        for i in range(n):
            mid = machine("QC-%04d" % i, line="L%d" % (i % 7), crit="critical" if i % 5 == 0 else "medium",
                          breakdowns=i % 3)
            if i % 3 == 0:                      # repeat failures: the advice lookup would be 1 query each
                for d_ in (40, 30, 20):
                    ticket(mid, "closed", created=ago(days=d_))
            if i % 4 == 0:
                ticket(mid, "repair")
            if i % 6 == 0:
                plan(mid, day(-1))
        c = Counting(get_db())
        try:
            out = hm.fleet(c)
        finally:
            c.conn.close()
        return c.n, len(out["machines"])

    q10, n10 = count_for(10)
    q200, n200 = count_for(200)
    ck("10 and 200 machines scored", n10 == 10 and n200 == 200, (n10, n200))
    ck(f"same query count ({q10} vs {q200}) and few of them", q10 == q200 and q10 <= 12, (q10, q200))

    print("\n(6) page, nav, search, i18n")
    html = cv.get("/maintenance/heatmap").get_data(as_text=True)
    ck("page wires the JSON + drill-down + machine screen",
       "/maintenance/heatmap.json" in html and "/maintenance/heatmap/m/0.json" in html and "/maintenance/m/__K__" in html)
    ck("title + chips are i18n keys", 'data-i18n="mt2f.nav"' in html and 'data-i18n="mt2f.st_stopped"' in html)
    ck("seven state chips, 44px targets", html.count('class="hm-chip"') == 7 and "min-height: 44px" in html)
    ck("RTL: arrows + panel flip, reduced motion turns animation off",
       '[dir="rtl"] .hm-panel' in html and 'document.documentElement.dir === "rtl"' in html
       and "prefers-reduced-motion: reduce" in html and "animation: none" in html)
    ck("lines scroll inside their own box", "overflow-x: auto" in html)
    ck("nav shows the heat map to maint_view", 'href="/maintenance/heatmap"' in html)
    ck("nav hides it without maint_view",
       "/maintenance/heatmap" not in cn.get("/my-work").get_data(as_text=True))
    ck("report button only for ticket creators", 'data-report="0"' in html
       and 'data-report="1"' in cm.get("/maintenance/heatmap").get_data(as_text=True))
    res = cv.get("/search?q=heat map").get_json()["results"]
    ck("global search finds the heat map", any(r_["url"] == "/maintenance/heatmap" for r_ in res), res[:3])
    x("UPDATE users SET lang_pref='ar' WHERE id=?", (VIEW["id"],))
    ck("Arabic page renders RTL", 'dir="rtl"' in client(VIEW).get("/maintenance/heatmap").get_data(as_text=True))

    raw = {lg: (ROOT / "app" / "static" / "i18n" / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
    dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
    used = set()
    for p in ("templates/maintenance/heatmap.html", "routes/maintenance_heatmap.py", "navigation.py", "routes/main.py"):
        used |= set(re.findall(r"\bmt2f\.[a-z0-9_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
    need = {k for k in used if not k.endswith("_")} | {"mt2f.st_" + s for s in hm.STATES} \
        | {"mt2f.why_" + k for k in ("recent_failures", "open_critical", "mtbf", "pm_overdue", "critical", "health")}
    missing = sorted(k for k in need for lg in dicts if k not in dicts[lg])
    ck("every mt2f key in en, ar and tr", not missing, missing[:8])
    ck("Arabic mt2f.* are Arabic script (units/names aside)",
       all(re.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mt2f.")))
    ck("{n} placeholders kept in every language",
       all("{n}" in dicts[lg][k] for lg in dicts for k in dicts[lg] if k.startswith("mt2f.why_") and "{n}" in dicts["en"][k]))
    ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

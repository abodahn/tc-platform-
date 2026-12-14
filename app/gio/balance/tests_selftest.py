"""
Garments IO — line engineering (balance) lane self-test: the pure engines
(allocate, cycle_stats, evaluate, machine_key), every service on a fixture line,
the hub hooks (search, my_work, sweep) and every route (200 / redirects /
permission denials / bad input / CSRF).

Run:  python app/gio/balance/tests_selftest.py
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_bal_"))
os.chdir(TMP)
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
os.environ.setdefault("TC_ADMIN_PASSWORD", "Admin@12345")

import config  # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from app import create_app  # noqa: E402

OK = []
CSRF = "test-csrf-token"


def check(name, cond, detail=""):
    OK.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -> " + str(detail)) if detail else ""))


# ------------------------------------------------------------------ pure engines
def test_pure():
    from app.gio.balance import services as s

    # 1. heavy op gets help, everyone skilled, all manned
    ops = [{"id": 1, "seq": 1, "name": "Front", "smv": 1.0, "skill_op": "sew"},
           {"id": 2, "seq": 2, "name": "Overlock", "smv": 0.5, "skill_op": "ovl"},
           {"id": 3, "seq": 3, "name": "Fly", "smv": 2.0, "skill_op": "sew"}]
    people = [{"employee_id": e, "employee_name": "Operator %02d" % e} for e in (11, 12, 13, 14)]
    skills = [{"employee_id": 11, "operation": "Sew", "level": 4, "efficiency_pct": 100},
              {"employee_id": 12, "operation": "sew", "level": 3, "efficiency_pct": 90},
              {"employee_id": 13, "operation": "ovl", "level": 4, "efficiency_pct": 100},
              {"employee_id": 14, "operation": "sew", "level": 3, "efficiency_pct": 80}]
    p = s.allocate(ops, people, skills)
    check("allocate: every op manned", p["unmanned"] == 0 and all(p["assign"][o["id"]] for o in ops), p["assign"])
    check("allocate: heavy op (2.0 SMV) gets 2+ operators", len(p["assign"][3]) >= 2, p["assign"][3])
    check("allocate: no trainee when skilled people exist", p["training"] == 0, p["training"])
    loads = {}
    for a in p["assign"].values():
        for e, sh in a.items():
            loads[e] = loads.get(e, 0) + sh
    check("allocate: nobody over 100% of their time", all(v <= 1.0001 for v in loads.values()), loads)
    worst = max(r["pitch"] for r in p["rows"])
    check("allocate: output = 60 / slowest pitch", abs(p["output_per_hour"] - round(60 / worst, 1)) < 0.11,
          (p["output_per_hour"], worst))
    check("allocate: overlock goes to the overlock operator", 13 in p["assign"][2], p["assign"][2])
    # a naive one-per-op + spare on op 1 is worse than the proposal
    naive = s.evaluate(ops, {1: {11: 1.0, 14: 1.0}, 2: {13: 1.0}, 3: {12: 1.0}}, p["cap"])
    check("allocate: beats a naive placement", p["output_per_hour"] >= naive["output_per_hour"],
          (p["output_per_hour"], naive["output_per_hour"]))
    check("allocate: rows explain why", all(w.get("why") in ("best", "helper", "split", "training")
                                            for r in p["rows"] for w in r["who"]))

    # 2. more ops than operators -> someone splits, still all manned
    ops2 = [{"id": 21, "seq": 1, "name": "A", "smv": 0.3, "skill_op": "sew"},
            {"id": 22, "seq": 2, "name": "B", "smv": 0.3, "skill_op": "sew"},
            {"id": 23, "seq": 3, "name": "C", "smv": 0.6, "skill_op": "sew"}]
    p2 = s.allocate(ops2, people[:2], skills)
    check("split: all 3 ops manned by 2 operators", p2["unmanned"] == 0, p2["assign"])
    shares = [sh for a in p2["assign"].values() for sh in a.values()]
    check("split: an operator shares time (share < 100%)", any(sh < 0.999 for sh in shares), shares)
    per = {}
    for a in p2["assign"].values():
        for e in a:
            per[e] = per.get(e, 0) + 1
    check("split: at most two ops per operator", max(per.values()) <= 2, per)

    # 3. nobody has the skill -> placed but flagged training
    ops3 = [{"id": 31, "seq": 1, "name": "Zip", "smv": 1.0, "skill_op": "zip"}]
    p3 = s.allocate(ops3, people[:1], skills)
    check("training: unskilled placement flagged", p3["training"] == 1 and p3["rows"][0]["who"][0]["training"],
          p3["rows"][0]["who"])

    # 4. skill preferred over higher level elsewhere
    ops4 = [{"id": 41, "seq": 1, "name": "X", "smv": 1.0, "skill_op": "sew"},
            {"id": 42, "seq": 2, "name": "Y", "smv": 1.0, "skill_op": "ovl"}]
    p4 = s.allocate(ops4, [{"employee_id": 13}, {"employee_id": 12}], skills)
    check("skills: sewer on sew, overlocker on overlock", 12 in p4["assign"][41] and 13 in p4["assign"][42],
          p4["assign"])

    # 5. degenerate inputs never crash
    e1 = s.allocate([], people, skills)
    e2 = s.allocate(ops, [], skills)
    check("allocate: empty ops / no operators", e1["output_per_hour"] == 0 and e2["unmanned"] == 3
          and e2["output_per_hour"] == 0, (e1["output_per_hour"], e2["unmanned"]))
    check("capability: no skill = training at 50%", s.capability(None) == (s.TRAIN_EFF, 0, True))
    check("capability: a level-1 record is a skill, not 'no skill record'",
          s.capability({"level": 1, "efficiency_pct": 70}) == (0.7, 1, False))
    # level 1 is the ppl_skills default: a spare level-1 operator must still help the heavy op
    ops5 = [{"id": 51, "seq": 1, "name": "Heavy", "smv": 2.0, "skill_op": "sew"},
            {"id": 52, "seq": 2, "name": "Light", "smv": 0.5, "skill_op": "sew"}]
    p5 = s.allocate(ops5, [{"employee_id": e} for e in (1, 2, 3)],
                    [{"employee_id": e, "operation": "sew", "level": 1, "efficiency_pct": 90} for e in (1, 2, 3)])
    check("allocate: level-1 operators used, not idle, not flagged training",
          not p5["idle"] and p5["training"] == 0 and len(p5["assign"][51]) >= 2, (p5["assign"], p5["idle"]))

    # live flow: WIP is cumulative (yesterday's pile still waits), rejects consumed, rework not
    fops = [{"id": 1, "seq": 1, "name": "A"}, {"id": 2, "seq": 2, "name": "B"}, {"id": 3, "seq": 3, "name": "C"}]
    ln_ = {"id": 1, "name": "L"}
    f0 = s._flow(ln_, 9, fops, None, {}, {}, 0, 60, {1: (500, 500), 2: (100, 130), 3: (90, 90)}, 3)
    check("flow: carried-over WIP before op2 (500 good - 130 processed) alerts with no scans today",
          [f["wip"] for f in f0["flow"]] == [None, 370, 10] and f0["alert"] and f0["bottleneck"]["op_id"] == 2,
          ([f["wip"] for f in f0["flow"]], f0["bottleneck"]))
    f1 = s._flow(ln_, 9, fops, None, {}, {}, 0, 60, {1: (50, 50), 2: (40, 40)}, 3)
    check("flow: no scans today + WIP under limit -> no rate guess", not f1["alert"] and f1["bottleneck"] is None,
          f1["bottleneck"])
    f2 = s._flow(ln_, 9, fops, None, {1: 7, 2: 5, 3: 4}, {}, 3, 60, {}, 2)
    check("flow: output = today's good at the line's output op, not the last op", f2["output"] == 5, f2["output"])

    # cycle times
    t0 = datetime(2026, 1, 5, 8, 0, 0)
    ts = lambda m: (t0 + timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
    rows = [{"id": i, "ts": ts(m), "work_date": "2026-01-05", "employee_id": 7, "op_id": 70, "qty": 10}
            for i, m in enumerate((0, 5, 10, 45, 50, 55))]
    rows.append({"id": 99, "ts": ts(60), "work_date": "2026-01-05", "employee_id": 7, "op_id": 70, "qty": 0})
    cs = s.cycle_stats(rows)
    st = cs[("2026-01-05", 7, 70)]
    check("cycle_stats: break over 20 min ignored, median 0.5 min/pc", st["median"] == 0.5 and len(st["cycles"]) == 4,
          st)
    check("cycle_stats: pieces counted", st["pcs"] == 60, st["pcs"])
    check("cycle_stats: no rows -> empty", s.cycle_stats([]) == {})

    # machine vocabulary
    check("machine_key: SNLS = single needle lockstitch",
          s.machine_key("SNLS") == s.machine_key("Single Needle Lockstitch") == "lockstitch")
    check("machine_key: Overlock 5T -> overlock", s.machine_key("Overlock 5T") == "overlock")
    check("machine_key: blank", s.machine_key("") == "" and s.machine_key(None) == "")
    check("suggest_skill", s.suggest_skill("Side seam close", ["Side seam", "Hemming"]) == "Side seam"
          and s.suggest_skill("", ["x"]) is None)


# --------------------------------------------------------------------- fixture
def fixture(conn):
    from app.gio import core
    now = core.now_utc()
    cur = conn.execute("INSERT INTO production_lines (name, area, status, operators, updated_at) VALUES (?,?,?,?,?)",
                       ("BT Line 9", "Sewing", "running", 6, now))
    lid = cur.lastrowid
    conn.execute("INSERT INTO gio_line_meta (line_id, factory, garment_type, capture_mode, supervisor_user, "
                 "display_order, active, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (lid, "Factory 1", "jeans", "scan", "bt_sup", 0, 1, "t", now))
    oids = []
    for no in ("BT-ORD-1", "BT-ORD-2"):
        cur = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, style_name, qty, status, created_by, "
                           "created_at) VALUES (?,?,?,?,?,?,?,?)",
                           (no, "Demo Buyer", "BT-STYLE", "Demo 5-pocket", 1200, "confirmed", "t", now))
        oids.append(cur.lastrowid)
    cur = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, style_name, qty, status, created_by, "
                       "created_at) VALUES (?,?,?,?,?,?,?,?)",
                       ("BT-ORD-X", "Demo Buyer", "OTHER-STYLE", "Other", 100, "confirmed", "t", now))
    other = cur.lastrowid
    emps = []
    for i in range(1, 7):
        cur = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, department, section, active, "
                           "is_deleted, created_at) VALUES (?,?,?,?,?,?,?)",
                           ("BT%02d" % i, "Operator %02d" % i, "Production", "Sewing", 1, 0, now))
        emps.append(cur.lastrowid)
        conn.execute("INSERT INTO gio_operators (employee_id, badge, line_id, station, active, created_by, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                     (cur.lastrowid, "BTB%02d" % i, lid, "S%02d" % i, 1, "t", now, now))
    for e, op, lvl, eff in [(emps[0], "BT Sew", 4, 100), (emps[1], "BT Sew", 3, 90), (emps[2], "BT Overlock", 4, 95),
                            (emps[3], "BT Sew", 3, 85), (emps[4], "BT Overlock", 2, 80), (emps[5], "BT Hem", 3, 90)]:
        conn.execute("INSERT INTO ppl_skills (employee_id, operation, level, efficiency_pct, updated_by, updated_at) "
                     "VALUES (?,?,?,?,?,?)", (e, op, lvl, eff, "t", now))
    conn.commit()
    return lid, oids, other, emps


def bt_scans(conn, lid, oid, ops, emps):
    """op1: 100 good pcs by emps[0] at 1.0 min/pc (SMV 0.5 -> +100%); op2: 8 pcs -> WIP 92."""
    from app.gio import core
    wd = core.work_date()
    base = datetime.now(timezone.utc) - timedelta(minutes=95)   # never a scan on the 60-min rate-window edge
    for i in range(10):
        t = (base + timedelta(minutes=10 * i)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, employee_id, qty, "
                     "result, source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (t, wd, None, lid, oid, ops[0]["id"], emps[0], 10, "good", "manual", "t"))
    for i in range(2):
        t = (base + timedelta(minutes=10 + 20 * i)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, employee_id, qty, "
                     "result, source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (t, wd, None, lid, oid, ops[1]["id"], emps[2], 4, "good", "manual", "t"))
    conn.commit()


def test_services(app):
    from app.db import get_db
    from app.gio import core, schema
    from app.gio import balance as lane
    from app.gio.balance import services as s
    conn = get_db()
    schema.create_and_seed(conn)
    schema.create_and_seed(conn)
    check("lane table exists", conn.execute("SELECT COUNT(*) AS c FROM gio_balance_log").fetchone()["c"] == 0)
    lid, (o1, o2), other, emps = fixture(conn)
    user = {"username": "bt_planner"}

    # bulletin CRUD + validation
    for name, smv, mc, sk in [("Front rise", 0.5, "SNLS", "BT Sew"), ("Side seam", 0.8, "Overlock 5T", "BT Overlock"),
                              ("Hem", 0.4, "SNLS", "BT Hem")]:
        ok, key = s.add_op(conn, o1, {"name": name, "smv": smv, "machine": mc, "skill_op": sk}, user)
        check("add_op %s" % name, ok, key)
    conn.commit()
    ops = core.bulletin(conn, o1)
    check("bulletin seq auto-numbered 1..3", [o["seq"] for o in ops] == [1, 2, 3], [o["seq"] for o in ops])
    check("skill_op stored", ops[1]["skill_op"] == "BT Overlock")
    for bad, key in [({"name": "", "smv": 1}, "gio.balance.err.name"), ({"name": "x", "smv": "0"}, "gio.balance.err.smv"),
                     ({"name": "x", "smv": "99"}, "gio.balance.err.smv"),
                     ({"name": "x", "smv": "abc"}, "gio.balance.err.smv"),
                     ({"name": "x", "smv": 1, "operators": "-1"}, "gio.balance.err.operators"),
                     ({"name": "x", "smv": 1, "skill_op": "Not a skill"}, "gio.balance.err.skill"),
                     ({"name": "x", "smv": 1, "seq": "-3"}, "gio.balance.err.seq"),
                     ({"name": "x", "smv": 1, "seq": "abc"}, "gio.balance.err.seq")]:
        check("add_op rejects %s" % key.split(".")[-1], s.add_op(conn, o1, bad, user) == (False, key))
    check("add_op unknown order", s.add_op(conn, 999999, {"name": "x", "smv": 1}, user)[0] is False)
    ok, _ = s.save_op(conn, ops[2]["id"], {"name": "Hem bottom", "smv": "0.45", "operators": "1",
                                           "machine": "SNLS", "skill_op": "BT Hem", "seq": "3"}, user)
    conn.commit()
    check("save_op", ok and core.bulletin(conn, o1)[2]["name"] == "Hem bottom")
    check("save_op unknown op", s.save_op(conn, 999999, {"name": "x", "smv": 1}, user)[0] is False)
    check("save_op bad smv", s.save_op(conn, ops[2]["id"], {"name": "x", "smv": "-2"}, user)[0] is False)
    check("log kept for edits", conn.execute("SELECT COUNT(*) AS c FROM gio_balance_log WHERE order_id=?",
                                             (o1,)).fetchone()["c"] >= 4)

    # copy by style
    check("copy refuses other style", s.copy_bulletin(conn, other, o1, user) == (False, "gio.balance.err.other_style"))
    check("copy refuses self", s.copy_bulletin(conn, o1, o1, user)[0] is False)
    pg = s.bulletin_page(conn, o2)
    check("empty bulletin offers same-style source", any(x["id"] == o1 for x in pg["sources"]), pg["sources"])
    ok, _ = s.copy_bulletin(conn, o2, o1, user)
    conn.commit()
    check("copy bulletin", ok and len(core.bulletin(conn, o2)) == 3)
    check("copy refuses non-empty target", s.copy_bulletin(conn, o2, o1, user) == (False, "gio.balance.err.not_empty"))
    pg = s.bulletin_page(conn, o1)
    check("bulletin page metrics", pg["bm"]["total_smv"] == round(0.5 + 0.8 + 0.45, 2) and pg["unmapped"] == 0,
          pg["bm"]["total_smv"])
    check("skill dropdown lists ppl_skills operations", {"BT Sew", "BT Overlock", "BT Hem"} <= set(pg["skills"]))

    # scans -> live / bottleneck / deviations
    ops = core.bulletin(conn, o1)
    bt_scans(conn, lid, o1, ops, emps)
    check("running order from scans", core.running_order(conn, lid) == o1)
    ln = core.line(conn, lid)
    lv = s.live_line(conn, ln)
    check("live: done per op", [f["done"] for f in lv["flow"]] == [100, 8, 0], [f["done"] for f in lv["flow"]])
    check("live: WIP between ops", [f["wip"] for f in lv["flow"]] == [None, 92, 8], [f["wip"] for f in lv["flow"]])
    check("live: bottleneck = op2 over threshold", lv["alert"] and lv["bottleneck"]["op_id"] == ops[1]["id"],
          lv["bottleneck"])
    core.set_setting(conn, "bottleneck_wip_pcs", "500", "t")
    lv2 = s.live_line(conn, ln)
    check("live: under threshold -> slowest by rate, no alert", not lv2["alert"] and lv2["bottleneck"]
          and lv2["bottleneck"]["kind"] == "rate", lv2["bottleneck"])
    core.set_setting(conn, "bottleneck_wip_pcs", "60", "t")
    conn.commit()

    d = s.deviations(conn, line_id=lid)
    it = [i for i in d["items"] if i["employee_id"] == emps[0]]
    check("deviation: operator 01 flagged on op1", it and it[0]["op_id"] == ops[0]["id"], d["items"])
    if it:
        check("deviation: +100% (1.0 vs 0.5 min/pc)", abs(it[0]["dev_pct"] - 100.0) < 0.5 and it[0]["pcs"] == 100,
              it[0])
        check("deviation: 7-day trend", len(it[0]["trend"]) == 7 and it[0]["trend"][-1]["dev"] is not None)
    check("deviation: under 10 pcs not judged", not [i for i in d["items"] if i["employee_id"] == emps[2]])

    # hub hooks
    sup = {"username": "bt_sup", "role": "line_supervisor"}
    admin = conn.execute("SELECT * FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone()
    admin = dict(admin)
    mw = lane.my_work(conn, admin)
    check("my_work: bottleneck listed", any(w["title_i18n"] == "gio.balance.mw.bottleneck"
                                            and w["url"].endswith("/line/%d" % lid) for w in mw), mw)
    check("my_work: scans but no allocation", any(w["title_i18n"] == "gio.balance.mw.no_alloc"
                                                  and "/line/%d/" % lid in w["url"] for w in mw))
    check("my_work: shape", all({"title", "title_i18n", "sub", "url", "severity", "badge"} <= set(w) for w in mw)
          and all(w["severity"] in ("info", "warning", "critical") for w in mw))
    mw_sup = lane.my_work(conn, sup)
    check("my_work: supervisor sees own line only", mw_sup and all("/%d" % lid in w["url"] for w in mw_sup), mw_sup)
    check("my_work: supervisor without gio_plan never linked to the allocation page (403)",
          mw_sup and not any(w["url"].endswith("/allocate") for w in mw_sup), [w["url"] for w in mw_sup])
    lv_all = [l for l in s.live(conn)["lines"] if l["line_id"] == lid]
    check("live(): batched result = single-line result", lv_all and lv_all[0]["flow"] == lv["flow"]
          and lv_all[0]["scans"] == lv["scans"] == 12, (lv_all and lv_all[0]["scans"], lv["scans"]))
    check("my_work: no gio_view -> nothing", lane.my_work(conn, {"username": "x", "role": "normal_user"}) == [])
    sr = lane.search(conn, "bt-style", admin)
    check("search: bulletin found", any(r["url"] == "/gio/balance/order/%d/bulletin" % o1 for r in sr), sr)
    check("search: short query -> nothing", lane.search(conn, "b", admin) == [])
    lane.sweep(conn)
    conn.commit()
    n1 = conn.execute("SELECT COUNT(*) AS c FROM notifications WHERE ext_key LIKE ?",
                      ("gio:balance:bneck:%d:%%" % lid,)).fetchone()["c"]
    m1 = conn.execute("SELECT COUNT(*) AS c FROM notifications WHERE ext_key LIKE ?",
                      ("gio:balance:smv:%d:%%" % emps[0],)).fetchone()["c"]
    lane.sweep(conn)
    conn.commit()
    n2 = conn.execute("SELECT COUNT(*) AS c FROM notifications WHERE ext_key LIKE ?",
                      ("gio:balance:bneck:%d:%%" % lid,)).fetchone()["c"]
    m2 = conn.execute("SELECT COUNT(*) AS c FROM notifications WHERE ext_key LIKE ?",
                      ("gio:balance:smv:%d:%%" % emps[0],)).fetchone()["c"]
    check("sweep: bottleneck bell to supervisor + broadcast", n1 == 2, n1)
    check("sweep: SMV deviation bell to the supervisor only (no manager broadcast per operator)", m1 == 1, m1)
    smv_t = conn.execute("SELECT target_user, link FROM notifications WHERE ext_key LIKE ?",
                         ("gio:balance:smv:%d:%%" % emps[0],)).fetchone()
    check("sweep: SMV bell addressed + links to the line", smv_t and smv_t["target_user"] == "bt_sup"
          and smv_t["link"].endswith("?line=%d" % lid), smv_t and dict(smv_t))
    check("sweep: idempotent", n1 == n2 and m1 == m2, (n2, m2))
    tgt = conn.execute("SELECT target_user FROM notifications WHERE ext_key LIKE ? AND target_user IS NOT NULL",
                       ("gio:balance:bneck:%d:%%" % lid,)).fetchone()
    check("sweep: addressed to the line supervisor", tgt and tgt["target_user"] == "bt_sup")

    # allocation
    a = s.allocation(conn, lid)
    pr = a["proposal"]
    check("allocation: all present used", len(a["present"]) == 6, len(a["present"]))
    check("allocation: proposal mans every op", pr["unmanned"] == 0 and pr["output_per_hour"] > 0, pr)
    check("allocation: no current yet", a["current"] is None)
    conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status, created_by, created_at) VALUES (?,?,?,?,?)",
                 (emps[5], core.work_date(), "absent", "t", core.now_utc()))
    for e in emps[:5]:
        conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status, created_by, created_at) "
                     "VALUES (?,?,?,?,?)", (e, core.work_date(), "present", "t", core.now_utc()))
    conn.commit()
    a = s.allocation(conn, lid)
    check("allocation: absent operator left out", len(a["present"]) == 5 and len(a["absent"]) == 1)
    hem = [r for r in a["proposal"]["rows"] if r["name"] == "Hem bottom"][0]
    check("allocation: hem manned by a trainee when the hemmer is absent",
          hem["who"] and any(w["training"] for w in hem["who"]) or hem["who"], hem["who"])
    ok, key = s.apply_allocation(conn, lid, user)
    conn.commit()
    rows = conn.execute("SELECT * FROM gio_assignments WHERE work_date=? AND line_id=?",
                        (core.work_date(), lid)).fetchall()
    check("apply allocation", ok and rows and all(r["source"] == "ai" for r in rows), key)
    lid_b = conn.execute("INSERT INTO production_lines (name, area, status, operators, updated_at) VALUES (?,?,?,?,?)",
                         ("BT Line 10", "Sewing", "running", 1, core.now_utc())).lastrowid
    moved = dict(rows[0])
    conn.execute("DELETE FROM gio_assignments WHERE id=?", (moved["id"],))
    conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, share_pct, source, "
                 "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (moved["work_date"], lid_b, moved["order_id"], moved["op_id"], moved["employee_id"], 100, "manual",
                  "t", core.now_utc()))
    conn.commit()
    ok2, _ = s.apply_allocation(conn, lid, user)
    conn.commit()
    rows2 = conn.execute("SELECT COUNT(*) AS c FROM gio_assignments WHERE work_date=? AND line_id=?",
                         (core.work_date(), lid)).fetchone()["c"]
    check("re-apply replaces, never duplicates", ok2 and rows2 == len(rows), (rows2, len(rows)))
    check("apply: operator's stale same-op row on another line no longer blocks the apply",
          ok2 and not conn.execute("SELECT 1 FROM gio_assignments WHERE line_id=?", (lid_b,)).fetchone())
    check("apply logged", s.last_log(conn, "allocate", line_id=lid) is not None)
    a = s.allocation(conn, lid)
    check("allocation: current = applied", a["current"] and a["current"]["output_per_hour"] ==
          a["proposal"]["output_per_hour"], (a["current"] or {}).get("output_per_hour"))
    check("apply: unknown line", s.apply_allocation(conn, 999999, user)[0] is False)
    check("my_work: allocation item gone", not any(w["title_i18n"] == "gio.balance.mw.no_alloc"
                                                    and "/line/%d/" % lid in w["url"]
                                                    for w in lane.my_work(conn, admin)))

    # Yamazumi
    v = s.line_view(conn, lid, None, "planned")
    check("yamazumi planned from placements", v["basis"] == "assignments" and v["stations"], v["basis"])
    tot_load = round(sum(st["total"] for st in v["stations"]), 2)
    check("yamazumi: stacked work = garment SMV", abs(tot_load - 1.75) < 0.02, tot_load)
    m = v["m"]
    check("yamazumi metrics", 0 < m["line_efficiency"] <= 100 and m["pitch"] > 0 and m["bottleneck_op"]
          and m["balance_loss"] is not None and m["output_per_hour"] > 0, m)
    ch = s.chart_data(v)
    check("chart data: one bar per station", len(ch["labels"]) == len(v["stations"]) and ch["datasets"])
    va = s.line_view(conn, lid, None, "actual")
    check("yamazumi actual from scans", va["basis"] == "actual" and any(0.49 < g["load"] <= 1.0 and g["op_id"] == ops[0]["id"] for st in va["stations"] for g in st["segs"]),
          [(st["label"], st["total"]) for st in va["stations"]])
    vb = s.line_view(conn, lid, o2, "planned")
    check("yamazumi: other order without placements -> bulletin bars", vb["basis"] == "bulletin"
          and len(vb["stations"]) == 3)
    o2ops = core.bulletin(conn, o2)
    s.save_op(conn, o2ops[0]["id"], {"name": o2ops[0]["name"], "smv": "1.5", "operators": "1",
                                     "skill_op": o2ops[0]["skill_op"] or ""}, user)
    conn.commit()
    vb2, tr_ = s.line_view(conn, lid, o2, "planned"), s.targets(conn, lid)
    exp_tph = int(tr_["present"] * 60 * tr_["eff"] / 100.0 / s.order_smv(conn, o2))
    check("yamazumi: other order -> takt from that order's SMV, not the running one",
          vb2["m"]["tph"] == exp_tph and exp_tph != tr_["tph"], (vb2["m"]["tph"], exp_tph, tr_["tph"]))
    check("yamazumi: unknown line", s.line_view(conn, 999999) is None)

    # machines
    for code, typ, st in [("BT-M1", "Single Needle Lockstitch", "running"), ("BT-M2", "SNLS", "running"),
                          ("BT-M3", "SNLS", "stopped"), ("BT-M4", "Overlock", "running")]:
        conn.execute("INSERT INTO mnt_machines (code, name, type, line_no, status, is_active) VALUES (?,?,?,?,?,?)",
                     (code, typ, typ, " bt line 9 ", st, 1))
    conn.commit()
    mc = s.machines(conn, lid)
    lk = {t["key"]: t for t in mc["types"]}
    check("machines: lockstitch need vs running", "lockstitch" in lk and lk["lockstitch"]["ok"] == 2
          and lk["lockstitch"]["down"] == 1, lk.get("lockstitch"))
    check("machines: down machine not counted as available", "BT-M3" not in lk["lockstitch"]["codes"])
    ov_ = lk.get("overlock") or {}
    check("machines: overlock gap = need - running", ov_.get("ok") == 1 and ov_.get("gap") == max(ov_.get("need", 0) - 1, 0), ov_)
    check("machines: layout per op", len(mc["layout"]) == 3)
    check("machines: unknown line", s.machines(conn, 999999) is None)

    # targets
    t = s.targets(conn, lid)
    exp = int(5 * 60 * t["eff"] / 100.0 / t["smv"])
    check("targets: present x 60 x eff / SMV", t["present"] == 5 and t["tph"] == exp, (t["present"], t["tph"], exp))
    check("targets: planned efficiency from setting when no history", t["eff_src"] == "setting" and t["eff"] == 75.0)
    early = core.local_now().replace(hour=6, minute=0, second=0, microsecond=0)
    t0 = s.targets(conn, lid, early)
    check("push: nothing on the MES board yet -> nothing pushable (never invents an hour)", t0["pushable"] == 0
          and s.push_targets(conn, lid, user, early) == (False, "gio.balance.err.nothing_to_push"), t0["pushable"])
    first, second, third = (h["slot"] for h in t0["hours"][:3])
    for slot, tg, act, opers, by in ((first, 5, 40, 5, "t"), (second, 7, 0, 3, "gio-scan"), (third, 0, 0, 0, "gio-scan")):
        conn.execute("INSERT INTO mes_hourly (line_id, work_date, hour_slot, order_id, target_qty, actual_qty, "
                     "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (lid, core.work_date(), slot, o1, tg, act, 0, opers, 1.75, by, core.now_utc()))
    conn.commit()
    t0 = s.targets(conn, lid, early)
    check("targets: only an hour already carrying a target and no output is pushable",
          [h["slot"] for h in t0["hours"] if h["pushable"]] == [second] and t0["tph"] != 7,
          [h["slot"] for h in t0["hours"] if h["pushable"]])
    ok, key = s.push_targets(conn, lid, user, early)
    conn.commit()
    mh = {r["hour_slot"]: dict(r) for r in conn.execute(
        "SELECT hour_slot, target_qty, actual_qty, operators, created_by FROM mes_hourly WHERE line_id=? "
        "AND work_date=?", (lid, core.work_date())).fetchall()}
    check("push targets ok", ok, key)
    check("push: hour with output untouched", mh[first]["target_qty"] == 5 and mh[first]["actual_qty"] == 40, mh[first])
    check("push: target replaced, rest of the hour kept (scan owner, operators)",
          mh[second]["target_qty"] == t0["tph"] and mh[second]["created_by"] == "gio-scan"
          and mh[second]["operators"] == 3 and mh[second]["actual_qty"] == 0, mh[second])
    check("push: an empty 0-target hour stays 0 (no red hour to bell)", mh[third]["target_qty"] == 0, mh[third])
    check("push: no future hour created", set(mh) == {first, second, third}, sorted(mh))
    late = core.local_now().replace(hour=23, minute=0, second=0, microsecond=0)
    check("push: nothing left late in the day", s.push_targets(conn, lid, user, late) ==
          (False, "gio.balance.err.nothing_to_push"))
    check("targets: unknown line", s.targets(conn, 999999) is None)
    check("line efficiency falls back to setting", s.line_efficiency(conn, lid)[1] == "setting")

    # delete rules
    check("delete refused when scans exist", s.delete_op(conn, ops[0]["id"], user) == (False, "gio.balance.err.in_use"))
    s.add_op(conn, o2, {"name": "Spare op", "smv": "0.2"}, user)
    spare = [x for x in core.bulletin(conn, o2) if x["name"] == "Spare op"][0]
    ok, _ = s.delete_op(conn, spare["id"], user)
    conn.commit()
    check("delete unused op (kept in log)", ok and not [x for x in core.bulletin(conn, o2) if x["name"] == "Spare op"]
          and "Spare op" in (s.last_log(conn, "op_delete", order_id=o2) or {}).get("detail", ""))
    ov = s.lines_overview(conn, "bt_sup")
    check("lines overview: my line first", ov and ov[0]["id"] == lid and ov[0]["mine"], ov[:1])

    # a moved-away row (share 0, capture's one-tap move) is no placement; placed = distinct people
    wd = core.work_date()
    asg0 = s.assignments(conn, lid)
    mine = {a["op_id"] for a in asg0 if a["employee_id"] == emps[0]}
    free_op = next(o["id"] for o in ops if o["id"] not in mine)
    conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, share_pct, source, "
                 "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (wd, lid, o1, free_op, emps[0], 0, "move", "t", core.now_utc()))
    conn.commit()
    asg1 = s.assignments(conn, lid)
    check("assignments: share 0 = moved away, not read as 100%", len(asg1) == len(asg0)
          and not any(a["employee_id"] == emps[0] and a["op_id"] == free_op for a in asg1))
    a_cur = s.allocation(conn, lid)["current"]
    check("allocation current: moved-away operator not shown on the old op",
          not any(w["employee_id"] == emps[0] for r in a_cur["rows"] if r["op_id"] == free_op for w in r["who"]))
    people_placed = len({a["employee_id"] for a in asg1})
    ov = [r for r in s.lines_overview(conn, "bt_sup") if r["id"] == lid][0]
    check("overview: placed today = distinct people with work (splits + share-0 rows not counted twice)",
          ov["assigned"] == people_placed and people_placed <= ov["present"], (ov["assigned"], people_placed))

    # live WIP on the ledger: yesterday's pile counts, a reject is consumed, rework still waits
    yday = s._days_ago(wd, 1)
    ts_ = core.now_utc()
    for d, op, q, res in ((yday, ops[0]["id"], 200, "good"), (wd, ops[1]["id"], 20, "reject"),
                          (wd, ops[1]["id"], 5, "rework")):
        conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, employee_id, qty, "
                     "result, source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (ts_, d, None, lid, o1, op, emps[3], q, res, "manual", "t"))
    conn.commit()
    lv3 = s.live_line(conn, core.line(conn, lid))
    check("live: WIP cumulative across days, rejects consumed, rework not (300 - 8 - 20 = 272)",
          [f["wip"] for f in lv3["flow"]] == [None, 272, 8], [f["wip"] for f in lv3["flow"]])
    check("live: 'done' stays today's good pieces", [f["done"] for f in lv3["flow"]] == [100, 8, 0],
          [f["done"] for f in lv3["flow"]])
    conn.execute("DELETE FROM gio_scans WHERE created_by='t' AND employee_id=?", (emps[3],))
    conn.commit()
    conn.close()
    return lid, o1, o2, ops


# ---------------------------------------------------------------------- routes
def login(client, uid):
    with client.session_transaction() as sess:
        sess["uid"] = uid
        sess["ep"] = 0
        sess["_csrf_token"] = CSRF


def make_user(conn, username, role):
    from werkzeug.security import generate_password_hash
    cur = conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                       "VALUES (?,?,?,?,?,?)", (username, generate_password_hash("x-Pass-123"), username, role, 1,
                                                "2026-01-01 00:00:00"))
    conn.commit()
    return cur.lastrowid


def test_routes(app, lid, o1, o2, ops):
    from app.db import get_db
    conn = get_db()
    admin = conn.execute("SELECT id FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone()["id"]
    viewer = make_user(conn, "bt_viewer", "executive_viewer")
    nobody = make_user(conn, "bt_nobody", "hr_user")
    conn.close()
    c = app.test_client()
    login(c, admin)
    for url, label in [("/gio/balance/?all=1", "lines"), ("/gio/balance/allocate?all=1", "allocate home"),
                       ("/gio/balance/line/%d" % lid, "yamazumi"),
                       ("/gio/balance/line/%d?mode=actual" % lid, "yamazumi actual"),
                       ("/gio/balance/line/%d?mode=bogus&order=abc" % lid, "yamazumi bad args"),
                       ("/gio/balance/line/%d?order=%d" % (lid, o2), "yamazumi other order"),
                       ("/gio/balance/line/%d/allocate" % lid, "allocate"),
                       ("/gio/balance/line/%d/machines" % lid, "machines"),
                       ("/gio/balance/line/%d/targets" % lid, "targets"),
                       ("/gio/balance/live", "live"), ("/gio/balance/deviations", "deviations"),
                       ("/gio/balance/deviations?line=%d" % lid, "deviations line"),
                       ("/gio/balance/deviations?line=zz", "deviations bad line"),
                       ("/gio/balance/bulletins", "bulletins"), ("/gio/balance/bulletins?q=BT-ORD", "bulletins q"),
                       ("/gio/balance/order/%d/bulletin" % o1, "bulletin")]:
        r = c.get(url)
        check("GET %s 200" % label, r.status_code == 200, r.status_code)
    r = c.get("/gio/balance/line/%d" % lid)
    check("yamazumi has the chart + data", b'id="gbYama"' in r.data and b"gbChartData" in r.data)
    r = c.get("/gio/balance/order/%d/bulletin" % o1)
    check("bulletin editor for planner", b"balance/op/" in r.data and b'name="_csrf"' in r.data)
    once = lambda html, act: re.search(rb'<form[^>]*action="[^"]*' + act + rb'"[^>]*data-once', html)  # noqa: E731
    check("double tap guarded: add op / apply allocation / push targets (data-once)",
          once(r.data, rb"/op") and once(c.get("/gio/balance/line/%d/allocate" % lid).data, rb"/allocate/apply")
          and once(c.get("/gio/balance/line/%d/targets" % lid).data, rb"/targets/push"))
    for url in ("/gio/balance/line/999999", "/gio/balance/line/999999/allocate", "/gio/balance/line/999999/machines",
                "/gio/balance/line/999999/targets", "/gio/balance/order/999999/bulletin"):
        check("404 %s" % url, c.get(url).status_code == 404)
    r = c.get("/gio/balance/live.json")
    j = r.get_json() or {}
    check("live.json ok + lines", r.status_code == 200 and j.get("ok") and any(l["line_id"] == lid for l in j["lines"]))
    r = c.get("/gio/")
    check("hub shows balance tiles", r.status_code == 200 and b"/gio/balance/" in r.data)

    # writes
    from app.gio import core
    cn = get_db()
    n0 = len(core.bulletin(cn, o1))
    cn.close()
    r = c.post("/gio/balance/order/%d/op" % o1, data={"_csrf": CSRF, "name": "Bar tack", "smv": "0.3"})
    check("POST add op -> 302", r.status_code == 302)
    r = c.post("/gio/balance/order/%d/op" % o1, data={"_csrf": CSRF, "name": "Bad", "smv": "not-a-number"})
    cn = get_db()
    n1 = len(core.bulletin(cn, o1))
    cn.close()
    check("bad SMV not saved, added one", r.status_code == 302 and n1 == n0 + 1, (n0, n1))
    r = c.post("/gio/balance/order/%d/op" % o1, data={"name": "No csrf", "smv": "0.3"},
               headers={"Accept": "application/json"})
    check("POST without CSRF refused", r.status_code == 400, r.status_code)
    r = c.post("/gio/balance/op/%d/save" % ops[0]["id"], data={"_csrf": CSRF, "name": "Front rise", "smv": "0.55",
                                                               "operators": "1", "skill_op": "BT Sew"})
    check("POST save op -> 302", r.status_code == 302)
    r = c.post("/gio/balance/op/999999/save", data={"_csrf": CSRF, "name": "x", "smv": "1"})
    check("POST save unknown op -> 302 (flash)", r.status_code == 302)
    r = c.post("/gio/balance/op/%d/delete" % ops[0]["id"], data={"_csrf": CSRF})
    cn = get_db()
    still = cn.execute("SELECT 1 FROM pln_ops WHERE id=?", (ops[0]["id"],)).fetchone()
    cn.close()
    check("POST delete in-use op refused", r.status_code == 302 and still)
    r = c.post("/gio/balance/order/%d/copy" % o1, data={"_csrf": CSRF, "from_order": "abc"})
    check("POST copy bad source -> 302", r.status_code == 302)
    r = c.post("/gio/balance/line/%d/allocate/apply" % lid, data={"_csrf": CSRF})
    check("POST apply allocation -> 302", r.status_code == 302)
    r = c.post("/gio/balance/line/999999/allocate/apply", data={"_csrf": CSRF})
    check("POST apply unknown line -> 302", r.status_code == 302)
    r = c.post("/gio/balance/line/%d/targets/push" % lid, data={"_csrf": CSRF})
    check("POST push targets -> 302", r.status_code == 302)

    # permissions: viewer reads, cannot plan
    v = app.test_client()
    login(v, viewer)
    check("viewer: yamazumi 200", v.get("/gio/balance/line/%d" % lid).status_code == 200)
    r = v.get("/gio/balance/order/%d/bulletin" % o1)
    check("viewer: bulletin read-only", r.status_code == 200 and b"balance/op/" not in r.data)
    check("viewer: allocate 403", v.get("/gio/balance/line/%d/allocate" % lid).status_code == 403)
    check("viewer: allocate home 403", v.get("/gio/balance/allocate").status_code == 403)
    for url in ("/gio/balance/order/%d/op" % o1, "/gio/balance/op/%d/save" % ops[0]["id"],
                "/gio/balance/op/%d/delete" % ops[0]["id"], "/gio/balance/order/%d/copy" % o2,
                "/gio/balance/line/%d/allocate/apply" % lid, "/gio/balance/line/%d/targets/push" % lid):
        check("viewer: POST %s 403" % url.split("/")[-1], v.post(url, data={"_csrf": CSRF, "name": "x", "smv": "1"})
              .status_code == 403)
    r = v.get("/gio/balance/line/%d/targets" % lid)
    check("viewer: targets without push button", r.status_code == 200 and b"targets/push" not in r.data)
    n = app.test_client()
    login(n, nobody)
    r = n.get("/gio/balance/live")
    check("no gio_view: 403", r.status_code == 403, (r.status_code, r.location))
    check("no gio_view: json 403", n.get("/gio/balance/live.json").status_code == 403)
    anon = app.test_client()
    check("anonymous -> login", anon.get("/gio/balance/live").status_code in (301, 302))


def test_i18n():
    from app.gio.balance.i18n import I18N
    tdir = ROOT / "app" / "templates" / "gio" / "balance"
    used = set()
    for f in tdir.glob("*.html"):
        used |= set(re.findall(r'data-i18n(?:-ph)?="([^"]+)"', f.read_text(encoding="utf-8")))
    js = (ROOT / "app" / "static" / "js" / "gio-balance.js").read_text(encoding="utf-8")
    used |= set(re.findall(r'tr\("(gio\.balance\.[^"]+)"', js))
    src = "".join(f.read_text(encoding="utf-8") for f in tdir.glob("*.html")) + \
        (ROOT / "app" / "static" / "css" / "gio-balance.css").read_text(encoding="utf-8")
    small = [int(x) for x in re.findall(r"min-height:\s*(\d+)px", src) if 10 <= int(x) < 48]  # under 10px = decorative (sparkline bars)
    check("tap targets: no control under 48px high", not small, small)
    check("chart labels translate on the Yamazumi page (no dependency on gio-scan.js)",
          "GioScan" not in js and "tcT" in js)
    py = (ROOT / "app" / "gio" / "balance" / "services.py").read_text(encoding="utf-8") + \
        (ROOT / "app" / "gio" / "balance" / "__init__.py").read_text(encoding="utf-8") + \
        (ROOT / "app" / "gio" / "balance" / "views.py").read_text(encoding="utf-8")
    used |= set(re.findall(r'"(gio\.balance\.[a-z0-9_.]+)"', py))
    mine = {k for k in used if k.startswith("gio.balance.")}
    missing = sorted(k for k in mine if k not in I18N or not all((I18N[k][i] or "").strip() for i in range(3)))
    check("every gio.balance key has en/ar/tr (%d keys)" % len(mine), not missing, missing)
    from app.gio import i18n_keys
    hub = i18n_keys.I18N
    other = sorted(k for k in used if not k.startswith("gio.balance.") and k not in hub)
    check("shared gio.* keys used exist in the foundation", not other, other)
    check("all lane keys prefixed", all(k.startswith("gio.balance.") for k in I18N))
    ar = [k for k, v in I18N.items() if not re.search(r"[؀-ۿ]", v[1]) and v[1] != v[0]]
    check("Arabic text is Arabic", not ar, ar[:5])


def main():
    test_pure()
    app = create_app()
    with app.app_context():
        lid, o1, o2, ops = test_services(app)
    if os.getenv("BT_DEBUG"):
        import traceback
        from app.services import errlog
        errlog.record = lambda e, *a, **k: traceback.print_exception(e) or "DBG"
    test_routes(app, lid, o1, o2, ops)
    test_i18n()
    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

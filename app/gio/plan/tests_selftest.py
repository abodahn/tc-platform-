"""
Garments IO plan lane self-test: KPI engine, snapshots, baselines/impact, schedule wizard,
disruption detection + apply/dismiss, scorecard, hub hooks and every route.

Run:  python app/gio/plan/tests_selftest.py
"""
import os
import re
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_plan_"))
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


def check(name, cond, detail=""):
    OK.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -> " + str(detail)) if detail else ""))


def _order(conn, no, qty, ship, smv=None):
    cur = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, style_name, qty, ship_date, status, "
                       "created_by) VALUES (?,?,?,?,?,?,?,?)", (no, "Demo Buyer", None, "Test jean", qty, ship,
                                                               "confirmed", "test"))
    oid = cur.lastrowid
    if smv:
        conn.execute("INSERT INTO pln_order_smv (order_id, smv, updated_at) VALUES (?,?,?)", (oid, smv, "x"))
    conn.commit()
    return oid


def _user(conn, username, role):
    conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, created_at) "
                 "VALUES (?,?,?,?,?,?)", (username, "x", username, role, "en", "2026-01-01 00:00:00"))
    conn.commit()
    return conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()["id"]


def main():
    app = create_app()
    with app.app_context():
        from app.db import get_db
        from app.gio import core, schema
        from app.gio.plan import schema as pschema
        from app.gio.plan import services as svc
        from app.planning import services as pl
        conn = get_db()
        schema.create_and_seed(conn)
        b0 = conn.execute("SELECT COUNT(*) c FROM gio_plan_baselines").fetchone()["c"]
        pschema.create_and_seed(conn)
        b1 = conn.execute("SELECT COUNT(*) c FROM gio_plan_baselines").fetchone()["c"]
        check("lane schema idempotent + one demo baseline (%d==%d)" % (b0, b1), b0 == b1 == 1)

        # ---------------------------------------------------------------- period parsing
        t = svc.today()
        check("period today", svc.period_from({"p": "today"})[:2] == (t, t))
        d1, d2, p = svc.period_from({"p": "7"})
        check("period 7 days", (d2 - d1).days == 6 and p == "7")
        a = svc.period_from({"p": "custom", "from": "2026-01-01", "to": "2026-01-10"})
        check("period custom", a[2] == "custom" and str(a[0]) == "2026-01-01")
        check("period custom reversed -> default", svc.period_from({"p": "custom", "from": "2026-02-01",
                                                                     "to": "2026-01-01"})[2] == "7")
        check("period junk -> default", svc.period_from({"p": "<script>"}, "30")[2] == "30")
        check("parse_date guards", svc.parse_date("1999-01-01") is None and svc.parse_date("x") is None)

        # ---------------------------------------------------------------- KPI engine
        conn.execute("INSERT INTO production_lines (name, area, status, operators) VALUES (?,?,?,?)",
                     ("Test Line X", "Sewing", "running", 20))
        lx = conn.execute("SELECT id FROM production_lines WHERE name='Test Line X'").fetchone()["id"]
        core.save_line_meta(conn, lx, {"factory": "Factory 2", "supervisor_user": "sup_x", "active": "1"}, "t")
        o_kpi = _order(conn, "SO-T-KPI", 5000, str(t + timedelta(days=60)), smv=12.0)
        y, y2 = t - timedelta(days=1), t - timedelta(days=2)
        slots = ["08:00-09:00", "09:00-10:00", "10:00-11:00", "11:00-12:00"]
        for s in slots:   # day before: 30 pcs/h, 20 ops; yesterday: 15 pcs/h (efficiency halves)
            conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, "
                         "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (lx, o_kpi, str(y2), s, 40, 30, 1, 20, 10.0, "test", core.now_utc()))
            conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, "
                         "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (lx, o_kpi, str(y), s, 40, 15, 0, 20, 10.0, "test", core.now_utc()))
        conn.execute("INSERT INTO mes_downtime (line_id, work_date, reason, minutes, created_by, created_at) "
                     "VALUES (?,?,?,?,?,?)", (lx, str(y), "machine_breakdown", 30, "test", core.now_utc()))
        conn.commit()
        kd = svc.compute(conn, y2, y2, lx)
        k = kd["total"]
        check("pieces summed", k["pieces"] == 120, k["pieces"])
        check("earned uses the hour's SMV like MES (10, not planned 12)", k["earned_min"] == 1200.0, k["earned_min"])
        check("planned SMV that differs is flagged, not used", kd["smv_differs"] == 1, kd["smv_differs"])
        check("available = operators x 60 x hours", k["avail_min"] == 4800.0, k["avail_min"])
        check("efficiency = earned/available", k["efficiency"] == 25.0, k["efficiency"])
        check("OEE computed", k["oee"] is not None and 0 < k["oee"] <= 100, k["oee"])
        check("minutes per worker", k["mpw"] == 60.0, k["mpw"])
        ky = svc.compute(conn, y, y, lx)
        check("downtime + operator-minutes lost", ky["total"]["downtime_min"] == 30 and ky["total"]["wasted_min"] == 600,
              (ky["total"]["downtime_min"], ky["total"]["wasted_min"]))
        check("costs unset -> None, never a fake number", ky["total"]["cpm"] is None and ky["total"]["wasted_cost"] is None
              and not ky["cost_set"])
        core.set_setting(conn, "labour_cost_per_min", "2", "t")
        core.set_setting(conn, "overhead_cost_per_min", "1", "t")
        conn.commit()
        k2 = svc.compute(conn, y2, y2, lx)["total"]
        check("cost per earned minute", k2["cpm"] == round(3 * 4800 / 1200, 3), k2["cpm"])
        check("wasted cost = op-min lost x labour", svc.compute(conn, y, y, lx)["total"]["wasted_cost"] == 1200.0)
        s = svc.strip_costs(svc.compute(conn, y2, y, lx))
        check("strip_costs removes money", "cpm" not in s["total"] and "wasted_cost" not in s["lines"][0]
              and "cost_by_reason" not in s)
        rng = svc.compute(conn, y2, y, lx)
        check("period roll-up recomputes ratios from sums", rng["total"]["pieces"] == 180 and rng["total"]["days"] == 2
              and rng["total"]["efficiency"] == round(1800 / 9600 * 100, 1), rng["total"]["efficiency"])
        check("series covers every day", len(rng["series"]) == 2)
        check("factory roll-up", any(f["factory"] == "Factory 2" for f in svc.compute(conn, y2, y)["factories"]))
        check("empty period -> no data, no crash", svc.compute(conn, t - timedelta(days=400),
                                                               t - timedelta(days=399))["total"]["has_data"] == 0)

        # workers = core.present_today over the line roster (unmarked = present), same as the floor
        conn.execute("INSERT INTO production_lines (name, area, status, operators) VALUES (?,?,?,?)",
                     ("Test Line W", "Sewing", "running", 4))
        lw = conn.execute("SELECT id FROM production_lines WHERE name='Test Line W'").fetchone()["id"]
        wids = []
        for i in range(4):
            cur = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, department) VALUES (?,?,?)",
                               ("TW%02d" % i, "Roster %02d" % i, "Production"))
            wids.append(cur.lastrowid)
            conn.execute("INSERT INTO gio_operators (employee_id, badge, line_id, station, active, created_by, "
                         "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                         (cur.lastrowid, "TWB%02d" % i, lw, "S%d" % i, 1, "t", "x", "x"))
        conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, "
                     "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (lw, o_kpi, str(y2), slots[0], 40, 30, 0, 10, 10.0, "test", core.now_utc()))
        for e, st in ((wids[0], "late"), (wids[1], "absent")):      # only exceptions marked
            conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status) VALUES (?,?,?)", (e, str(y2), st))
        conn.commit()
        kw = svc.compute(conn, y2, y2, lw)["total"]
        want = len(core.present_today(conn, wids, str(y2)))
        check("workers = present_today over the roster (3 of 4, unmarked count)", kw["workers"] == want == 3,
              (kw["workers"], want))
        # one attendance read for the window = present_today day by day (marked day, unmarked day, absent-only)
        conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status) VALUES (?,?,?)",
                     (wids[2], str(y), "absent"))
        conn.commit()
        days = [str(y2 - timedelta(days=1)), str(y2), str(y)]
        pb = svc._present_by_day(conn, wids, set(days), days[0], days[-1])
        check("_present_by_day == core.present_today on every day",
              all(pb[d] == core.present_today(conn, wids, d) for d in days) and len(pb[days[0]]) == 4
              and len(pb[str(y)]) == 3, {d: sorted(pb[d]) for d in days})
        conn.execute("DELETE FROM mes_hourly WHERE line_id=?", (lw,))
        conn.commit()

        # ---------------------------------------------------------------- snapshots + drops
        n1 = svc.snapshot_day(conn, y)
        c1 = conn.execute("SELECT COUNT(*) c FROM gio_plan_kpi_daily WHERE work_date=?", (str(y),)).fetchone()["c"]
        svc.snapshot_day(conn, y)
        c2 = conn.execute("SELECT COUNT(*) c FROM gio_plan_kpi_daily WHERE work_date=?", (str(y),)).fetchone()["c"]
        check("snapshot idempotent (%d==%d rows, %d scopes)" % (c1, c2, n1), c1 == c2 > 0)
        svc.snapshot_day(conn, y2)
        check("line snapshot stored", svc.snapshots(conn, y, lx).get("pieces") == 60)
        drops = svc.kpi_drops(conn)
        check("day-over-day drop detected (efficiency)", any(d["kpi"] == "efficiency" for d in drops), drops)
        filled = svc.snapshot_missing(conn)
        check("snapshot_missing fills only missing days", filled == 5 and svc.snapshot_missing(conn) == 0, filled)

        # late hours for yesterday reach the snapshot on the next hourly sweep (no false KPI drop)
        conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, "
                     "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (lx, o_kpi, str(y), "12:00-13:00", 40, 15, 0, 20, 10.0, "test", core.now_utc()))
        conn.commit()
        svc._LAST["snap"], svc._LAST["detect"] = "stale", 9e18
        svc.sweep(conn)
        svc._LAST["detect"] = 0.0
        check("hourly sweep refreshes yesterday", svc.snapshots(conn, y, lx).get("pieces") == 75,
              svc.snapshots(conn, y, lx).get("pieces"))
        conn.execute("DELETE FROM mes_hourly WHERE work_date=? AND hour_slot='12:00-13:00'", (str(y),))
        conn.commit()
        svc.snapshot_day(conn, y)
        # on-time delivery: dispatched_at is UTC, the ship date is a Cairo day
        o_late = _order(conn, "SO-T-OTD", 10, str(y2))
        conn.execute("INSERT INTO shp_shipments (order_id, status, dispatched_at) VALUES (?,?,?)",
                     (o_late, "shipped", "%s 23:30:00" % y2))      # 01:30 next day in Cairo
        conn.commit()
        otd = svc._otd(conn, y2, y2)
        check("OTD reads the UTC dispatch as the Cairo day (late)", any(x["id"] == o_late for x in otd["late"]), otd)
        conn.execute("UPDATE ord_orders SET status='cancelled' WHERE id=?", (o_late,))
        conn.commit()

        # ---------------------------------------------------------------- baselines + impact
        check("baseline needs a name", svc.create_baseline(conn, "", y2, y, None, "t") == (False, "gio.plan.err.name"))
        check("baseline must be past", svc.create_baseline(conn, "B", y2, t, None, "t")[1] == "gio.plan.err.baseline_past")
        check("baseline reversed period", svc.create_baseline(conn, "B", y, y2, None, "t")[1] == "gio.plan.err.period")
        check("baseline without data", svc.create_baseline(conn, "B", t - timedelta(days=500), t - timedelta(days=499),
                                                           None, "t")[1] == "gio.plan.err.no_data")
        ok, bid = svc.create_baseline(conn, "Before test", y2, y2, lx, "t", "n")
        check("baseline frozen", ok and isinstance(bid, int), bid)
        b = next(x for x in svc.baselines(conn) if x["id"] == bid)
        imp = svc.impact(conn, b, y, y)
        eff = next(r for r in imp["rows"] if r["kpi"] == "efficiency")
        check("impact verdict worse on efficiency drop", eff["verdict"] == "worse" and eff["pct"] == -50.0, eff)
        check("impact reports coverage", imp["cov_before"] == (1, 1) and imp["cov_after"] == (1, 1))
        check("void baseline", svc.void_baseline(conn, bid, "t")[0] and svc.void_baseline(conn, bid, "t")[0] is False)
        ok, bid = svc.create_baseline(conn, "Before test 2", y2, y2, lx, "t")

        # ---------------------------------------------------------------- schedule wizard
        o_s = _order(conn, "SO-T-SCH", 1000, str(t + timedelta(days=45)), smv=12.0)
        o_nosmv = _order(conn, "SO-T-NOSMV", 500, str(t + timedelta(days=45)))
        sch = svc.schedulable(conn)
        check("unplanned order listed", any(o["id"] == o_s and o["unplanned_qty"] == 1000 for o in sch))
        pr = svc.propose_schedule(conn, o_s)
        check("proposal ranks lines", pr["ok"] and pr["options"] and pr["best"]["finish"], pr.get("error_key"))
        check("no SMV -> explicit error", svc.propose_schedule(conn, o_nosmv)["error_key"] == "gio.plan.err.no_smv")
        check("unknown order -> error", svc.propose_schedule(conn, 99999)["ok"] is False)
        best = pr["best"]
        check("qty over unplanned refused", svc.confirm_schedule(conn, o_s, best["pline_id"], 5000,
                                                                 svc.parse_date(best["start"]), "t")[1]
              == "gio.plan.err.qty_over")
        okc = svc.confirm_schedule(conn, o_s, best["pline_id"], 1000, svc.parse_date(best["start"]), "t")
        check("confirm creates allocation", okc == (True, "gio.plan.msg.scheduled"), okc)
        check("order leaves the list", not any(o["id"] == o_s for o in svc.schedulable(conn)))
        conn.execute("INSERT INTO pln_lines (code, name, section, operators, working_minutes, efficiency_pct, active, "
                     "created_at) VALUES (?,?,?,?,?,?,?,?)", ("OLD", "Retired line", "Sewing", 30, 480, 70, 0, "x"))
        conn.commit()
        old_pl = conn.execute("SELECT id FROM pln_lines WHERE code='OLD'").fetchone()["id"]
        o_r = _order(conn, "SO-T-RET", 100, str(t + timedelta(days=45)), smv=10.0)
        check("confirm onto a retired line refused", svc.confirm_schedule(conn, o_r, old_pl, 100, t, "t")
              == (False, "gio.plan.err.line"))
        check("confirm twice refused", svc.confirm_schedule(conn, o_s, best["pline_id"], 10, t, "t")[1]
              == "gio.plan.err.order_planned")
        g = svc.gantt(conn, 21)
        check("gantt shows the new bar", any(bar["order_id"] == o_s for row in g["grid"] for bar in row["bars"]))

        # ---------------------------------------------------------------- disruption -> proposals
        conn.execute("INSERT INTO pln_lines (line_id, code, name, section, operators, working_minutes, efficiency_pct, "
                     "active, created_at) VALUES (?,?,?,?,?,?,?,?,?)", (lx, "TST", "Test Line X", "Sewing", 20, 480,
                                                                     60, 1, "x"))
        conn.commit()
        plx = conn.execute("SELECT id FROM pln_lines WHERE code='TST'").fetchone()["id"]
        o_b = _order(conn, "SO-T-BEH", 2000, str(t + timedelta(days=20)), smv=10.0)
        ok, aid = pl.create_allocation({"order_id": o_b, "pline_id": plx, "qty": 2000,
                                        "start_date": str(t - timedelta(days=5))}, {"username": "t"})
        check("test allocation created", ok, aid)
        for i, s in enumerate(slots[:3]):
            conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, "
                         "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (lx, o_b, str(t - timedelta(days=4)), s, 100, 100, 0, 20, 10, "test", core.now_utc()))
        from datetime import datetime, timezone
        three_h = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO mnt_machines (code, name, line_no, status, is_active, created_at) VALUES (?,?,?,?,?,?)",
                     ("TST-M1", "SNLS test", "TLX  01", "stopped", 1, three_h))
        conn.execute("INSERT INTO gio_floor_line_alias (alias, line_id, created_by, created_at, updated_at) "
                     "VALUES (?,?,?,?,?)", ("tlx 01", lx, "t", "x", "x"))     # matches only through the alias
        mid = conn.execute("SELECT id FROM mnt_machines WHERE code='TST-M1'").fetchone()["id"]
        conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_id, line_no, status, is_active, created_at) "
                     "VALUES (?,?,?,?,?,?)", ("MT-TST-1", mid, "Test Line X", "in_progress", 1, three_h))
        conn.commit()
        new = svc.detect(conn, "t")
        props = {p["kind"]: p for p in svc.proposals(conn) if p["allocation_id"] == aid}
        check("behind-plan proposal", "behind" in props, list(props))
        check("machine-down proposal (> 2 h) via a floor line alias", "machine_down" in props, list(props))
        pb = props.get("behind") or {}
        pj = pb.get("proposal") or {}
        check("proposal carries new end, slip, overtime, split",
              pj.get("slip_days", 0) > 0 and pj.get("new_end") and "overtime_hours" in pj and "split" in pj, pj)
        check("planners belled once", conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                                                   ("gio:plan:proposal:behind:%s:%%" % aid,)).fetchone()["c"] == 1)
        again = svc.detect(conn, "t")
        check("detect is deduped", not any(i in new for i in again) and
              len([p for p in svc.proposals(conn) if p["allocation_id"] == aid]) == len(props))
        check("bad decision refused", svc.apply_proposal(conn, pb["id"], "boom", "t") == (False, "gio.err.bad_value"))
        pm = props["machine_down"]
        alt = svc.alt_lines(plx)
        check("split needs a valid qty", svc.apply_proposal(conn, pm["id"], "split", "t", 0, alt[0]["id"])[1]
              == "gio.plan.err.qty")
        check("split needs a valid line", svc.apply_proposal(conn, pm["id"], "split", "t", 100, plx)[1]
              == "gio.plan.err.line")
        res = svc.apply_proposal(conn, pm["id"], "split", "t", 300, alt[0]["id"], "test split")
        check("split applied", res == (True, "gio.plan.msg.applied"), res)
        row = conn.execute("SELECT status, prev_json, result_json FROM gio_plan_proposals WHERE id=?",
                           (pm["id"],)).fetchone()
        check("old allocation kept in prev_json", row["status"] == "applied" and '"id": %d' % aid in row["prev_json"])
        old = conn.execute("SELECT status FROM pln_allocations WHERE id=?", (aid,)).fetchone()
        check("old allocation cancelled, not deleted", old and old["status"] == "cancelled")
        live = conn.execute("SELECT SUM(qty) q FROM pln_allocations WHERE order_id=? AND status<>'cancelled'",
                            (o_b,)).fetchone()["q"]
        check("split keeps the order quantity", float(live) == 2000.0, live)
        st_pb = conn.execute("SELECT status, decided_by FROM gio_plan_proposals WHERE id=?", (pb["id"],)).fetchone()
        check("other open proposal on the re-planned allocation closed with who", st_pb["status"] == "dismissed"
              and st_pb["decided_by"] == "t", dict(st_pb))
        check("stale proposal refused", svc.apply_proposal(conn, pb["id"], "extend", "t")[1] == "gio.plan.err.not_open")
        refire = svc.detect(conn, "t")
        check("re-plan does not re-ring the same order/line today",
              not [x for x in svc.proposals(conn) if x["order_id"] == o_b], refire)
        check("absenteeism judged on the registered roster", svc._absent_base(10, 40) == 10
              and svc._absent_base(40, 30) == 30 and svc._absent_base(12, 0) == 12 and svc._absent_base(0, 25) == 25)
        check("applied twice refused", svc.apply_proposal(conn, pm["id"], "extend", "t")[1] == "gio.plan.err.not_open")
        keep = conn.execute("SELECT id FROM pln_allocations WHERE order_id=? AND pline_id=? AND status<>'cancelled'",
                            (o_b, plx)).fetchone()["id"]

        def _prop(kind, alloc):
            cur = conn.execute("INSERT INTO gio_plan_proposals (work_date, kind, line_id, pline_id, allocation_id, "
                               "order_id, reason, proposal_json, status, created_by, created_at) "
                               "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                               (str(t), kind, lx, plx, alloc, o_b, "Test Line X manual test", '{"slip_days": 3, '
                                '"overtime_hours": 1.5, "overtime_days": 4}', "open", "t", core.now_utc()))
            conn.commit()
            return cur.lastrowid
        p_ext = _prop("behind", keep)
        before = conn.execute("SELECT start_date FROM pln_allocations WHERE id=?", (keep,)).fetchone()["start_date"]
        check("extend applied", svc.apply_proposal(conn, p_ext, "extend", "t")[0])
        moved = conn.execute("SELECT start_date FROM pln_allocations WHERE order_id=? AND pline_id=? AND "
                             "status<>'cancelled'", (o_b, plx)).fetchone()["start_date"]
        check("extend shifts the start by the slip", str(svc.parse_date(moved) - svc.parse_date(before)) .startswith("3 day"),
              (before, moved))
        keep2 = conn.execute("SELECT id FROM pln_allocations WHERE order_id=? AND pline_id=? AND status<>'cancelled'",
                             (o_b, plx)).fetchone()["id"]
        p_ot = _prop("absenteeism", keep2)
        check("overtime applied", svc.apply_proposal(conn, p_ot, "overtime", "t")[0])
        check("overtime belled to the line supervisor", conn.execute(
            "SELECT COUNT(*) c FROM notifications WHERE ext_key=? AND target_user='sup_x'",
            ("gio:plan:ot:%s:sup_x" % p_ot,)).fetchone()["c"] == 1)
        p_dis = _prop("absenteeism", keep2)
        check("dismiss needs a reason", svc.dismiss_proposal(conn, p_dis, "x", "t") == (False, "gio.plan.err.reason"))
        check("dismiss", svc.dismiss_proposal(conn, p_dis, "Operators back after lunch", "t")[0])
        check("dismiss twice refused", svc.dismiss_proposal(conn, p_dis, "again", "t")[1] == "gio.plan.err.not_open")

        # ---------------------------------------------------------------- scorecard
        check("balanced score renormalises missing parts",
              svc.balanced_score({"eff": 80, "quality": None, "att": 100, "skill": 40},
                                 {"eff": 40, "quality": 30, "att": 20, "skill": 10}) == round((80 * 40 + 100 * 20 + 40 * 10) / 70))
        check("balanced score none", svc.balanced_score({"eff": None}, {"eff": 40}) is None)
        op = conn.execute("SELECT employee_id, line_id FROM gio_operators WHERE active=1 ORDER BY id LIMIT 1").fetchone()
        bop = conn.execute("SELECT id FROM pln_ops ORDER BY id LIMIT 1").fetchone()
        bsmv = float(conn.execute("SELECT smv FROM pln_ops WHERE id=?", (bop["id"],)).fetchone()["smv"] or 0)
        conn.execute("DELETE FROM gio_scans WHERE employee_id=? AND work_date>=?", (op["employee_id"], str(y)))
        conn.execute("DELETE FROM ppl_piece_rate WHERE employee_id=? AND work_date>=?", (op["employee_id"], str(y)))
        conn.execute("DELETE FROM ppl_attendance WHERE employee_id=? AND work_date>=?", (op["employee_id"], str(y)))
        sids = []
        for qty, res in ((20, "good"), (5, "rework"), (5, "good")):
            cur = conn.execute("INSERT INTO gio_scans (ts, work_date, line_id, op_id, employee_id, qty, result, source, "
                               "created_by) VALUES (?,?,?,?,?,?,?,?,?)",
                               (core.now_utc(), str(t), op["line_id"], bop["id"], op["employee_id"], qty, res,
                                "manual", "test"))
            sids.append(cur.lastrowid)
        conn.commit()
        # merged build: the quality lane's demo seeds tally pieces; start this part from none
        for _t in ("gio_qc_piece_defects", "gio_qc_pieces"):
            try:
                conn.execute("DELETE FROM " + _t)
                conn.commit()
            except Exception:
                conn.rollback()
        sc = svc.scorecard(conn, t, t)
        check("scorecard has the roster", len(sc["rows"]) > 0, len(sc["rows"]))
        scored = [r for r in sc["rows"] if r["score"] is not None]
        check("scores within 0..100", scored and all(0 <= r["score"] <= 100 for r in scored))
        check("scan operators earn minutes", any(r["earned_min"] > 0 for r in sc["rows"]))
        check("incentive preview computed", any(r["incentive"] is not None for r in sc["rows"] if r["earned_min"] > 0))
        e0 = next(r for r in sc["rows"] if r["employee_id"] == op["employee_id"])
        check("scan DHU used without QC checks", e0["dhu_source"] == "scan" and e0["dhu"] is not None, e0["dhu"])
        check("rework is not output: 25 good pcs, earned on good only", e0["pieces"] == 25
              and abs(e0["earned_min"] - round(25 * bsmv, 1)) < 0.05, (e0["pieces"], e0["earned_min"]))
        check("scan DHU denominator = good + reject (rework counted once)", e0["dhu"] == round(5 / 25 * 100, 1), e0["dhu"])
        # one minutes-worked rule: elapsed shift today, attendance hours / full shift for a closed day
        check("minutes_worked closed day: full shift / attendance hours",
              svc.minutes_worked(str(y)) == 480 and svc.minutes_worked(str(y), 6) == 360)
        check("minutes_worked today = elapsed shift (<= shift)", 0 <= svc.minutes_worked(str(t)) <= 480)
        check("scorecard today uses the shared rule", abs(e0["minutes_worked"] - svc.minutes_worked(str(t))) <= 1,
              (e0["minutes_worked"], svc.minutes_worked(str(t))))
        from app.gio.assist import services as asvc
        osum = asvc.operator_summary(conn, conn.execute("SELECT employee_code FROM prob_employees WHERE id=?",
                                                        (op["employee_id"],)).fetchone()["employee_code"])
        check("assistant uses the same minutes worked", osum and abs(osum["worked_min"] - e0["minutes_worked"]) <= 1,
              (osum and osum["worked_min"], e0["minutes_worked"]))
        # a piece-rate row posted from a scan never replaces the day (unposted scans still count);
        # a piece-rate row entered outside Garments IO is added
        cur = conn.execute("INSERT INTO ppl_piece_rate (employee_id, work_date, operation, pieces, smv, minutes_worked, "
                           "earned_minutes, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (op["employee_id"], str(t), "posted", 20, bsmv, 30, 20 * bsmv, "test", "x"))
        conn.execute("INSERT INTO gio_capture_pr_links (scan_id, pr_id, status, created_at, updated_at) "
                     "VALUES (?,?,?,?,?)", (sids[0], cur.lastrowid, "posted", "x", "x"))
        conn.execute("INSERT INTO ppl_piece_rate (employee_id, work_date, operation, pieces, smv, minutes_worked, "
                     "earned_minutes, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (op["employee_id"], str(y), "manual", 7, 1, 300, 7, "test", "x"))
        conn.commit()
        e2 = next(r for r in svc.scorecard(conn, t, t)["rows"] if r["employee_id"] == op["employee_id"])
        check("posted piece-rate does not drop unposted scans (25, not 20)", e2["pieces"] == 25, e2["pieces"])
        e3 = next(r for r in svc.scorecard(conn, y, t)["rows"] if r["employee_id"] == op["employee_id"])
        check("manual piece-rate row added on its own day", e3["pieces"] == 32 and e3["days"] == 2, (e3["pieces"], e3["days"]))
        # a scan-feeder row whose link is still pending (pr_id NULL) or orphaned is not counted twice
        from app.gio.capture.services import SCAN_BY
        conn.execute("INSERT INTO gio_capture_pr_links (scan_id, pr_id, status, created_at, updated_at) "
                     "VALUES (?,?,?,?,?)", (sids[1], None, "pending", "x", "x"))
        for _ in range(2):          # one for the pending link, one orphan (no link at all)
            conn.execute("INSERT INTO ppl_piece_rate (employee_id, work_date, operation, pieces, smv, minutes_worked, "
                         "earned_minutes, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                         (op["employee_id"], str(t), "scan", 5, bsmv, 10, 5 * bsmv, SCAN_BY, "x"))
        conn.commit()
        e5 = next(r for r in svc.scorecard(conn, y, t)["rows"] if r["employee_id"] == op["employee_id"])
        check("pending/orphan scan-feeder piece-rate not double counted (still 32)", e5["pieces"] == 32, e5["pieces"])
        # quality lane tables (minimal shape) -> inline QC checks win over scan results
        conn.executescript("CREATE TABLE IF NOT EXISTS gio_qc_pieces (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, "
                           "work_date TEXT, hour_slot TEXT, line_id INTEGER, stage TEXT, employee_id INTEGER, "
                           "result TEXT, voided INTEGER DEFAULT 0);"
                           "CREATE TABLE IF NOT EXISTS gio_qc_piece_defects (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                           "piece_id INTEGER, code TEXT, employee_id INTEGER);")
        pids = []
        for i in range(10):
            cur = conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, employee_id, result, "
                               "voided) VALUES (?,?,?,?,?,?,?,?)", (core.now_utc(), str(t), "08:00-09:00", op["line_id"],
                                                                    "inline", op["employee_id"],
                                                                    "defect" if i < 2 else "pass", 1 if i == 9 else 0))
            pids.append(cur.lastrowid)
        for pid_ in pids[:2]:
            conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code, employee_id) VALUES (?,?,?)",
                         (pid_, "SKIP", op["employee_id"]))
        conn.commit()
        e1 = next(r for r in svc.scorecard(conn, t, t)["rows"] if r["employee_id"] == op["employee_id"])
        check("QC-check DHU preferred (2 defects / 9 live pieces)", e1["dhu_source"] == "qc"
              and e1["dhu"] == round(2 / 9 * 100, 2), (e1["dhu_source"], e1["dhu"]))
        from app.gio.quality.services import board
        bo = next((o for o in board(conn, str(t))["operators"] if o["employee_id"] == op["employee_id"]), None)
        check("scorecard Defects/100 + quality part = quality board", bo and e1["dhu"] == bo["dhu"]
              and e1["parts"]["quality"] == round(bo["score"]), (e1["dhu"], e1["parts"], bo))
        # an end-line defect blamed on the operator counts on both screens (board attribution)
        cur = conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, employee_id, result, "
                           "voided) VALUES (?,?,?,?,?,?,?,?)", (core.now_utc(), str(t), "09:00-10:00", op["line_id"],
                                                                "endline", None, "defect", 0))
        conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code, employee_id) VALUES (?,?,?)",
                     (cur.lastrowid, "SKIP", op["employee_id"]))
        conn.commit()
        e4 = next(r for r in svc.scorecard(conn, t, t)["rows"] if r["employee_id"] == op["employee_id"])
        bo = next((o for o in board(conn, str(t))["operators"] if o["employee_id"] == op["employee_id"]), None)
        check("end-line defect attributed like the board", bo and bo["defects"] == 3 and e4["dhu"] == bo["dhu"],
              (e4["dhu"], bo and bo["dhu"]))
        check("weights refuse junk", svc.save_weights(conn, {"eff": "x", "quality": 1, "att": 1, "skill": 1}, "t")[0] is False)
        check("weights refuse all zero", svc.save_weights(conn, {"eff": 0, "quality": 0, "att": 0, "skill": 0}, "t")[1]
              == "gio.plan.err.weights")
        check("weights saved", svc.save_weights(conn, {"eff": 50, "quality": 25, "att": 15, "skill": 10}, "t")[0]
              and svc.weights(conn)["eff"] == 50.0)
        h, rows = svc.scorecard_csv_rows(sc, False)
        check("CSV without money for no-cost users", "incentive_preview" not in h and len(rows) == len(sc["rows"]))
        check("CSV formula guard", svc._cell("=HYPERLINK(1)") == "'=HYPERLINK(1)" and svc._cell("\t=1") == "'\t=1")

        # ---------------------------------------------------------------- hooks + cost visibility
        admin = dict(conn.execute("SELECT * FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone())
        _prop("behind", keep2)            # one open proposal for the hooks below
        check("search finds proposals", any("Test Line X" in r["name"] for r in svc.search(conn, "test line", admin)))
        check("search needs gio_plan", svc.search(conn, "test line", {"role": "quality_inspector"}) == [])
        mw = svc.my_work(conn, admin)
        check("my_work: open proposals for planners", any(i["title_i18n"] == "gio.plan.mw.proposals" for i in mw))
        check("my_work: KPI drop for managers", any(i["title_i18n"] == "gio.plan.mw.kpi_drop" for i in mw), mw)
        check("cost visibility", svc.can_see_cost(admin) and svc.can_see_cost({"role": "executive_viewer"})
              and not svc.can_see_cost({"role": "storekeeper"}) and not svc.can_see_cost({"role": "quality_inspector"}))
        svc.sweep(conn, force=True)
        check("sweep runs (forced)", True)
        from app.gio.plan import TILES
        check("tiles well formed", len(TILES) == 5 and all(x["endpoint"].startswith("gio.plan_") for x in TILES))
        qi = _user(conn, "qi_test", "quality_inspector")
        sk = _user(conn, "sk_test", "storekeeper")
        conn.close()

    # ---------------------------------------------------------------- routes
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["uid"] = admin["id"]
        sess["ep"] = 0
        sess["_csrf_token"] = "tok"
    for url in ("/gio/plan/leadership", "/gio/plan/leadership?p=today", "/gio/plan/leadership?p=30&line=%d" % lx,
                "/gio/plan/leadership?p=custom&from=%s&to=%s" % (y2, y), "/gio/plan/leadership?p=custom&from=bad",
                "/gio/plan/leadership?p=%3Cx%3E&line=abc", "/gio/plan/impact", "/gio/plan/impact?b=%d" % bid,
                "/gio/plan/impact?b=junk&p=7", "/gio/plan/schedule", "/gio/plan/schedule?order_id=%d&qty=10" % o_nosmv,
                "/gio/plan/schedule?order_id=abc&days=9999", "/gio/plan/proposals", "/gio/plan/scorecard",
                "/gio/plan/scorecard?p=7&line=%d" % lx):
        r = c.get(url)
        check("GET %s 200" % url, r.status_code == 200, r.status_code)
    r = c.get("/gio/plan/leadership?p=custom&from=%s&to=%s" % (y2, y))
    check("leadership shows cost KPI to admin", b"gio.plan.k.cpm" in r.data and b"Test Line X" in r.data)
    r = c.get("/gio/plan/api/kpis.json?p=7")
    check("kpis json", r.status_code == 200 and r.get_json()["ok"] is True)
    r = c.get("/gio/plan/api/kpis.json?p=junk")
    check("kpis json bad period -> 400 + error_key", r.status_code == 400 and r.get_json()["error_key"] == "gio.plan.err.period")
    r = c.get("/gio/plan/api/kpis.json?line=999999")
    check("kpis json bad line -> 400", r.status_code == 400 and r.get_json()["ok"] is False)
    r = c.get("/gio/plan/scorecard.csv?p=30")
    check("scorecard CSV", r.status_code == 200 and b"employee_code" in r.data and b"incentive_preview" in r.data)
    # writes
    r = c.post("/gio/plan/baselines", data={"name": "Route baseline", "from": str(y2), "to": str(y2)})
    check("POST without CSRF refused", r.status_code in (400, 302) and r.status_code != 200)
    r = c.post("/gio/plan/baselines", data={"_csrf": "tok", "name": "Route baseline", "from": str(y2), "to": str(y2)})
    check("POST baseline -> redirect", r.status_code == 302 and "/gio/plan/impact" in r.headers["Location"])
    r = c.post("/gio/plan/baselines", data={"_csrf": "tok", "name": "x", "from": "bad", "to": "bad"})
    check("POST baseline bad dates -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/baselines", data={"_csrf": "tok", "name": "x", "from": str(y2), "to": str(y2), "line_id": "zz"})
    check("POST baseline bad line -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/baselines/%d/void" % bid, data={"_csrf": "tok"})
    check("POST void -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/baselines/999999/void", data={"_csrf": "tok"})
    check("POST void unknown -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/schedule/confirm", data={"_csrf": "tok", "order_id": "x", "pline_id": "1", "qty": "1",
                                                   "start_date": str(t)})
    check("confirm bad input -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/schedule/confirm", data={"_csrf": "tok", "order_id": o_nosmv, "pline_id": plx, "qty": "inf",
                                                   "start_date": str(t)})
    check("confirm inf qty -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/schedule/confirm", data={"_csrf": "tok", "order_id": o_nosmv, "pline_id": plx, "qty": "10",
                                                   "start_date": "2001-01-01"})
    check("confirm far-past start -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/proposals/scan", data={"_csrf": "tok"})
    check("POST scan -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/proposals/999999/apply", data={"_csrf": "tok", "decision": "extend"})
    check("apply unknown -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/proposals/1/apply", data={"_csrf": "tok", "decision": "drop table"})
    check("apply bad decision -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/proposals/999999/dismiss", data={"_csrf": "tok", "note": "fine"})
    check("dismiss unknown -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/scorecard/weights", data={"_csrf": "tok", "eff": "-5", "quality": "1", "att": "1", "skill": "1"})
    check("weights bad -> redirect", r.status_code == 302)
    r = c.post("/gio/plan/scorecard/weights", data={"_csrf": "tok", "eff": "40", "quality": "30", "att": "20", "skill": "10"})
    check("weights ok -> redirect", r.status_code == 302)
    # hub, search, my-work still render with the lane loaded
    check("hub shows lane tiles", b"gio.plan.tile.leadership" in c.get("/gio/").data)
    check("global search ok", c.get("/search?q=test+line").status_code == 200)
    check("my-work ok", c.get("/my-work").status_code == 200)

    # permission denials: quality inspector (gio_view only for this lane), storekeeper (no gio)
    q = app.test_client()
    with q.session_transaction() as sess:
        sess["uid"] = qi
        sess["ep"] = 0
        sess["_csrf_token"] = "tok"
    r = q.get("/gio/plan/leadership?p=custom&from=%s&to=%s" % (y2, y))
    check("viewer sees leadership", r.status_code == 200)
    check("viewer sees no cost", b"gio.plan.k.cpm" not in r.data and b"gio.plan.k.wasted_cost" not in r.data)
    check("viewer JSON has no cost", "cpm" not in q.get("/gio/plan/api/kpis.json?p=7").get_json()["total"])
    for url in ("/gio/plan/schedule", "/gio/plan/proposals", "/gio/plan/scorecard", "/gio/plan/scorecard.csv"):
        check("viewer denied %s" % url, q.get(url).status_code == 403)
    for url, data in (("/gio/plan/baselines", {"name": "x"}), ("/gio/plan/schedule/confirm", {}),
                      ("/gio/plan/proposals/1/apply", {"decision": "extend"}), ("/gio/plan/scorecard/weights", {})):
        data["_csrf"] = "tok"
        check("viewer denied POST %s" % url, q.post(url, data=data).status_code == 403)
    s2 = app.test_client()
    with s2.session_transaction() as sess:
        sess["uid"] = sk
        sess["ep"] = 0
    check("storekeeper denied leadership", s2.get("/gio/plan/leadership").status_code == 403)
    check("anonymous redirected to login", app.test_client().get("/gio/plan/leadership").status_code in (301, 302))

    # ---------------------------------------------------------------- i18n coverage
    from app.gio.plan.i18n import I18N
    tdir = ROOT / "app" / "templates" / "gio" / "plan"
    keys = set()
    for f in tdir.glob("*.html"):
        keys |= set(re.findall(r'data-i18n(?:-ph|-title)?="(gio\.plan\.[^"{}]+)"', f.read_text(encoding="utf-8")))
    import app.gio.plan.services as sv
    src = Path(sv.__file__).read_text(encoding="utf-8") + (ROOT / "app/gio/plan/views.py").read_text(encoding="utf-8") \
        + (ROOT / "app/gio/plan/__init__.py").read_text(encoding="utf-8")
    keys |= set(re.findall(r'"(gio\.plan\.(?:err|msg|tile|mw)\.[a-z_]+)"', src))
    for st in ("on_time", "at_risk", "late", "no_ship_date"):
        keys.add("gio.plan.st." + st)
    for d in ("extend", "split", "overtime"):
        keys.add("gio.plan.dec." + d)
    missing = sorted(k for k in keys if k not in I18N or not all(x.strip() for x in I18N[k]))
    check("every gio.plan key has en/ar/tr (%d keys)" % len(keys), not missing, missing)
    sided = [k for k, v in I18N.items() if re.search(r"on the (left|right)", v[0])]
    check("no left/right directions in copy (RTL + phone stack)", not sided, sided)
    from app.gio.i18n_keys import I18N as HUB
    used_hub = set()
    for f in tdir.glob("*.html"):
        used_hub |= set(re.findall(r'data-i18n="(gio\.(?!plan\.)[^"{}]+)"', f.read_text(encoding="utf-8")))
    check("hub keys used exist", not (used_hub - set(HUB)), sorted(used_hub - set(HUB)))

    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

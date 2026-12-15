"""
Garments IO / floor lane self-test: services (hand-computed numbers) + every route
(200 / redirects / permission denials / bad input / TV public switch).

Run:  python app/gio/floor/tests_selftest.py
"""
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_floor_"))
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
JS = (ROOT / "app" / "static" / "js" / "gio-floor.js").read_text(encoding="utf-8")


def check(name, cond, detail=""):
    OK.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -> " + str(detail)) if detail else ""))


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def main():
    app = create_app()
    with app.app_context():
        from app.db import get_db
        from app.gio import core, schema
        from app.gio.floor import services as svc
        conn = get_db()
        schema.create_and_seed(conn)
        d1 = conn.execute("SELECT COUNT(*) c FROM gio_floor_displays").fetchone()["c"]
        a1 = conn.execute("SELECT COUNT(*) c FROM gio_floor_line_alias").fetchone()["c"]
        schema.create_and_seed(conn)
        d2 = conn.execute("SELECT COUNT(*) c FROM gio_floor_displays").fetchone()["c"]
        a2 = conn.execute("SELECT COUNT(*) c FROM gio_floor_line_alias").fetchone()["c"]
        check("schema + demo idempotent (displays %d==%d, aliases %d==%d)" % (d1, d2, a1, a2),
              d1 == d2 == 1 and a1 == a2)

        # --- fixture: one test line, its supervisor, a machine, two tickets, scans ---
        now = core.now_utc()
        cur = conn.execute("INSERT INTO production_lines (name, area, status, operators, target_output) "
                           "VALUES (?,?,?,?,?)", ("Test Line Z", "Sewing", "running", 10, 400))
        lz = cur.lastrowid
        core.save_line_meta(conn, lz, {"garment_type": "jeans", "capture_mode": "scan", "factory": "Factory 9",
                                       "supervisor_user": "admin", "active": "1"}, "t")
        mid = conn.execute("INSERT INTO mnt_machines (code, name, type, department, line_no, status, is_active, "
                           "created_at) VALUES (?,?,?,?,?,?,?,?)",
                           ("TZM-01", "Lockstitch test", "Sewing Machine", "Sewing Z", "tz-1", "stopped", 1,
                            now)).lastrowid
        mid2 = conn.execute("INSERT INTO mnt_machines (code, name, type, department, line_no, status, is_active, "
                            "created_at) VALUES (?,?,?,?,?,?,?,?)",
                            ("TZM-02", "Overlock test", "Overlock", "Sewing Z", "TZ-1", "running", 1,
                             now)).lastrowid
        ta = conn.execute("INSERT INTO mnt_tickets (ticket_no, line_no, machine_id, machine_code, priority, "
                          "production_stopped, status, created_at, is_active) VALUES (?,?,?,?,?,?,?,?,?)",
                          ("MNT-T-A", None, mid, "TZM-01", "high", 1, "submitted", ago(30), 1)).lastrowid
        created_b = ago(2 * 24 * 60)
        b0 = datetime.strptime(created_b, "%Y-%m-%d %H:%M:%S")
        f = lambda m: (b0 + timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        tb = conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, priority, production_stopped, "
                          "status, assigned_to, created_at, diag_started_at, repair_started_at, repair_done_at, "
                          "closed_at, total_downtime_min, is_active) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          ("MNT-T-B", mid2, "TZM-02", "medium", 1, "closed", "Tech 01", created_b, f(10), f(12),
                           f(52), f(60), 60, 1)).lastrowid
        conn.commit()
        check("unmapped code listed", any(u["code"] == "tz-1" and u["machines"] == 2 for u in svc.unmapped_codes(conn)),
              svc.unmapped_codes(conn))
        check("alias bad line rejected", svc.save_alias(conn, "tz-1", 999999, "t") == (False, "gio.err.no_line"))
        check("alias empty rejected", svc.save_alias(conn, "  ", lz, "t") == (False, "gio.err.bad_value"))
        check("alias saved", svc.save_alias(conn, " TZ-1 ", lz, "t")[0])
        conn.commit()
        check("unmapped code gone after alias", not any(u["code"] == "tz-1" for u in svc.unmapped_codes(conn)))
        check("line_map case/space-insensitive", svc.line_map(conn).get(svc._norm("  Tz-1 ")) == lz)

        # KPIs by hand: A open, unanswered 30 min (SLA 15 -> missed); B response 10, MTTR 40, downtime 60
        k = svc.machine_kpis(conn, 30, "line")
        g = next((x for x in k["groups"] if x["key"] == "Test Line Z"), None)
        check("group found for Test Line Z", g is not None, [x["key"] for x in k["groups"]])
        if g:
            check("breakdowns = 2", g["breakdowns"] == 2, g)
            check("open now = 1", g["open"] == 1)
            check("mean response = 10", g["response"] == 10.0, g["response"])
            check("SLA 1 met / 1 missed = 50%", g["met"] == 1 and g["missed"] == 1 and g["sla_pct"] == 50.0, g)
            check("MTTR = 40", g["mttr"] == 40.0, g["mttr"])
            check("fleet on line = 2 machines", g["machines"] == 2, g["machines"])
            # MTBF = (2 machines x 720 h x 60 - (60 + ~30 live)) / 60 / 2
            check("MTBF ~ 719 h", g["mtbf_h"] is not None and 718.5 <= g["mtbf_h"] <= 719.6, g["mtbf_h"])
        kd = svc.machine_kpis(conn, 30, "department")
        check("department grouping", any(x["key"] == "Sewing Z" and x["breakdowns"] == 2 for x in kd["groups"]))
        kt = svc.machine_kpis(conn, 7, "type")
        check("type grouping + 7-day window", kt["days"] == 7 and any(x["key"] == "Overlock" for x in kt["groups"]))
        check("bad window/group fall back", svc.machine_kpis(conn, 5, "evil")["days"] == 30)
        check("technician row", any(x["who"] == "Tech 01" and x["response"] == 10.0 for x in k["techs"]), k["techs"])
        check("top machines include TZM-01", any(m["code"] == "TZM-01" for m in k["top"]))
        check("trend has 30 daily buckets", len(k["trend"]["labels"]) == 30 and len(k["trend"]["breakdowns"]) == 30)

        quick = svc._decorate({"id": 1, "ticket_no": "X", "status": "closed", "priority": "low", "production_stopped": 1,
                               "created_at": ago(90), "assigned_to": None, "diag_started_at": None,
                               "repair_started_at": ago(60), "repair_done_at": ago(60), "closed_at": ago(50),
                               "total_downtime_min": 90, "t_line": None, "t_dept": None, "machine_id": None,
                               "machine_code": "Q", "m_code": None, "m_name": None, "m_type": None, "m_dept": None,
                               "m_line": None, "m_status": None}, {}, {}, 15, svc._utcnow(), ())
        check("a repair done within the minute is MTTR 0, not the whole downtime", quick["repair_min"] == 0, quick["repair_min"])
        down, sla = svc.down_now(conn, lz)
        a = next((x for x in down if x["ticket_id"] == ta), None)
        check("down_now shows ticket A waiting, over SLA", a and a["state"] == "waiting" and a["over_sla"]
              and 29 <= a["minutes"] <= 31, a)
        check("down_now SLA default 15", sla == 15)
        conn.execute("UPDATE mnt_tickets SET repair_started_at=?, status='repair' WHERE id=?", (ago(5), ta))
        conn.commit()
        a = next((x for x in svc.down_now(conn, lz)[0] if x["ticket_id"] == ta), None)
        check("responded ticket -> working, not over SLA", a and a["state"] == "working" and not a["over_sla"], a)
        conn.execute("UPDATE mnt_tickets SET repair_started_at=NULL, status='submitted' WHERE id=?", (ta,))
        # a stop ticket left open 10 days (> stale_down_days 7): listed as old, never counted as down
        mid3 = conn.execute("INSERT INTO mnt_machines (code, name, type, department, line_no, status, is_active, "
                            "created_at) VALUES (?,?,?,?,?,?,?,?)",
                            ("TZM-03", "Old ticket test", "Overlock", "Sewing Z", "TZ-1", "stopped", 1, now)).lastrowid
        ts = conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, priority, production_stopped, "
                          "status, created_at, is_active) VALUES (?,?,?,?,?,?,?,?)",
                          ("MNT-T-S", mid3, "TZM-03", "high", 1, "submitted", ago(10 * 24 * 60), 1)).lastrowid
        th = conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_code, line_no, priority, production_stopped, "
                          "status, created_at, is_active) VALUES (?,?,?,?,?,?,?,?)",
                          ("MNT-T-H", "TZM-HR", "TZ-1", "high", 1, "submitted", ago(60), 1)).lastrowid
        conn.commit()
        cur_z, old_z = svc.down_now(conn, lz)[0], svc.down_now(conn, lz, old=True)[0]
        check("10-day-old stop ticket is old: not in down_now, only in old=True (machine not re-listed as no-ticket)",
              not any(x["ticket_id"] == ts or x["machine_id"] == mid3 for x in cur_z)
              and [x["ticket_id"] for x in old_z] == [ts] and old_z[0]["stale"], (cur_z, old_z))
        check("1-hour-old stop counts as down", any(x["ticket_id"] == th and not x["stale"] for x in cur_z), cur_z)
        core.set_setting(conn, "stale_down_days", 0, "t")
        check("stale_down_days 0 = off: the old ticket counts again",
              any(x["ticket_id"] == ts for x in svc.down_now(conn, lz)[0]) and not svc.down_now(conn, lz, old=True)[0])
        core.set_setting(conn, "stale_down_days", 7, "t")
        conn.execute("UPDATE mnt_tickets SET is_active=0 WHERE id=?", (th,))   # keep the hand numbers below
        conn.commit()
        ld = svc.line_downtime(conn)
        z = next((x for x in ld["lines"] if x["line_id"] == lz), None)
        check("line_downtime: Z has 1 stopped, live minutes > 0", z and len(z["machines"]) == 1 and z["live"] > 0, z)

        # --- scans on line Z: op1 100 good + 5 reject, op2 70 good + 10 rework (hand numbers) ---
        oid = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, qty, status, created_by, created_at) "
                           "VALUES (?,?,?,?,?,?,?)", ("TZ-ORD-1", "Demo Buyer", "STY-Z", 500, "in_production",
                                                      "test", now)).lastrowid
        op1 = conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, created_at) VALUES (?,?,?,?,?,?)",
                           (oid, 1, "Op A", 0.5, 1, now)).lastrowid
        op2 = conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, created_at) VALUES (?,?,?,?,?,?)",
                           (oid, 2, "Op B", 0.7, 1, now)).lastrowid
        wd = core.work_date()
        for op, qty, res in ((op1, 100, "good"), (op1, 5, "reject"), (op2, 70, "good"), (op2, 10, "rework")):
            conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, qty, result, "
                         "source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (now, wd, "09:00-10:00", lz, oid, op, qty, res, "manual", "test"))
        conn.commit()
        wip = svc.line_wip(conn, lz, oid)
        # rework is the same piece (not done); op B's front = 100 good at A - 70 processed at B
        check("line_wip by hand: done = good only, op B WIP 30 (rework never done)",
              [w["wip"] for w in wip] == [0, 30] and [w["done"] for w in wip] == [100, 70], wip)
        q = svc.line_quality(conn).get(lz) or {}
        # per 100 garments: 105 entered (busiest op = A: 100 good + 5 reject), 15 defects (5 reject + 10 rework)
        check("quality by hand: DHU 15/105 garments, RFT 90/105 (not over 175 op-passes)", q.get("day")
              and q["day"]["checked"] == 105 and q["day"]["dhu"] == round(15 / 105 * 100, 1)
              and q["day"]["rft"] == round(90 / 105 * 100, 1) and q["source"] == "scans", q)
        lb = svc.line_board(conn, lz)
        lzb = lb["lines"][0] if lb["lines"] else {}
        check("line board Z: output 70 good at the output op (10 rework not output), order shown",
              lzb.get("output") == 70 and lzb.get("source") == "scans"
              and lzb.get("order_no") == "TZ-ORD-1" and lzb.get("style") == "STY-Z", lzb)
        check("line board Z: 8 hourly bars, 09-10 = 70", len(lzb.get("hours", [])) == 8 and
              next(h for h in lzb["hours"] if h["slot"] == "09:00-10:00")["actual"] == 70)
        conn.execute("UPDATE gio_line_meta SET output_op_seq=1 WHERE line_id=?", (lz,))
        conn.commit()
        check("line board Z: the configured output op (seq 1) is the output, not max(seq)",
              svc.line_board(conn, lz)["lines"][0]["output"] == 100)
        conn.execute("UPDATE gio_line_meta SET output_op_seq=NULL WHERE line_id=?", (lz,))
        conn.commit()
        xid = conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, qty, result, "
                           "source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (now, wd, "09:00-10:00", lz, oid, op1, 100, "rework", "manual", "t")).lastrowid
        qd = (svc.line_quality(conn).get(lz) or {}).get("day") or {}
        check("scan DHU: 100 rework at op A -> 115 per 105 garments (rework adds no garment)",
              qd.get("checked") == 105 and qd.get("dhu") == round(115 / 105 * 100, 1), qd)
        conn.execute("DELETE FROM gio_scans WHERE id=?", (xid,))
        conn.commit()
        T9 = datetime(2026, 1, 5, 9, 15)
        check("quality slot = quality lane's: MES slot on shift, clock hour in overtime",
              svc._qc_slot(T9) == "09:00-10:00" and svc._qc_slot(datetime(2026, 1, 5, 17, 5)) == "17:00-18:00")
        try:
            from app.gio.quality.services import slot_now
            check("floor slot == quality.slot_now (overtime 17:05)",
                  svc._qc_slot(datetime(2026, 1, 5, 17, 5)) == slot_now(datetime(2026, 1, 5, 17, 5)))
        except ImportError:
            pass
        from app.mes.constants import HOUR_SLOTS
        due = svc.target_so_far(400, HOUR_SLOTS)
        check("line board Z: machines down = 1, target = the share due so far (not the whole day)",
              lzb.get("down") == 1 and abs((lzb.get("target") or 0) - due) <= 1, (lzb.get("target"), due))
        T = lambda h, m=0: datetime(2026, 1, 5, h, m)  # noqa: E731
        check("target_so_far: before shift 0, 10:30 = 2.5/8, after shift all",
              svc.target_so_far(400, HOUR_SLOTS, T(7)) == 0 and svc.target_so_far(400, HOUR_SLOTS, T(10, 30)) == 125
              and svc.target_so_far(400, HOUR_SLOTS, T(17)) == 400 and svc.target_so_far(0, HOUR_SLOTS, T(12)) == 0)
        check("scan line hourly bars carry the per-slot target", all(h["target"] == 50 for h in lzb.get("hours", [])))
        full = svc.line_board(conn)
        same = all(b["operators"] == len(core.line_operators(conn, b["id"])) and b["present"] == len(core.present_today(
            conn, [o["employee_id"] for o in core.line_operators(conn, b["id"])])) for b in full["lines"])
        check("batched operators/present == per-line core helpers", same and full["lines"])
        bb = svc.bottleneck_board(conn, lz)
        check("bottleneck Z = Op B (20 pcs, under limit 60)", bb["lines"] and bb["lines"][0]["bottleneck"]["name"] == "Op B"
              and not bb["lines"][0]["flagged"], bb)
        core.set_setting(conn, "bottleneck_wip_pcs", 10, "t")
        check("bottleneck flagged when limit 10", svc.bottleneck_board(conn, lz)["lines"][0]["flagged"])
        core.set_setting(conn, "bottleneck_wip_pcs", 60, "t")
        ov = svc.overview(conn, None, "admin")
        oz = next((x for x in ov["lines"] if x["id"] == lz), None)
        check("overview Z red: down + dhu", oz and oz["status"] == "red" and "down" in oz["alerts"]
              and "dhu" in oz["alerts"] and oz["mine"], oz and oz["alerts"])
        check("overview: my line first", ov["lines"][0]["id"] == lz)
        check("overview totals: target only from lines working today",
              ov["totals"]["target"] == sum(x["target"] for x in ov["lines"] if x["source"]), ov["totals"])
        # line Y: no data today, big target -> grey and outside the totals
        ly = conn.execute("INSERT INTO production_lines (name, area, status, operators, target_output) "
                          "VALUES (?,?,?,?,?)", ("Test Line Y", "Sewing", "running", 10, 8000)).lastrowid
        core.save_line_meta(conn, ly, {"garment_type": "jeans", "capture_mode": "scan", "factory": "Factory 9",
                                       "active": "1"}, "t")
        conn.commit()
        ov2 = svc.overview(conn, None, "admin")
        oy = next((x for x in ov2["lines"] if x["id"] == ly), None)
        check("idle line Y not in the target total", oy and oy["source"] is None and oy["target"] > 0
              and ov2["totals"]["target"] == ov["totals"]["target"], (oy and oy["target"], ov2["totals"]))
        # one rejected piece on line Y: DHU 100 on 1 piece is noise, not a red line
        conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, qty, result, "
                     "source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (now, wd, svc._qc_slot(), ly, oid, op1, 1, "reject", "manual", "t"))
        conn.commit()
        oy = next(x for x in svc.overview(conn, None, "admin")["lines"] if x["id"] == ly)
        qy = next(x for x in svc.quality_board(conn, ly)["lines"])
        check("DHU on 1 checked piece: no dhu alert (overview + TV quality)", "dhu" not in oy["alerts"]
              and oy["status"] != "red" and not qy["alert"], (oy["alerts"], qy))
        core.set_setting(conn, "dhu_min_checked", 1, "t")
        oy = next(x for x in svc.overview(conn, None, "admin")["lines"] if x["id"] == ly)
        check("dhu_min_checked setting lowers the minimum", "dhu" in oy["alerts"], oy["alerts"])
        core.set_setting(conn, "dhu_min_checked", 10, "t")
        conn.execute("DELETE FROM gio_scans WHERE line_id=?", (ly,))
        conn.execute("UPDATE gio_line_meta SET active=0 WHERE line_id=?", (ly,))
        conn.commit()
        # --- line X: a 5-op order. DHU per 100 GARMENTS, not per op-pass; TV quality shows the judged figure ---
        lx = conn.execute("INSERT INTO production_lines (name, area, status, operators, target_output) "
                          "VALUES (?,?,?,?,?)", ("Test Line X", "Sewing", "running", 10, 400)).lastrowid
        core.save_line_meta(conn, lx, {"garment_type": "jeans", "capture_mode": "scan", "active": "1"}, "t")
        ox = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, qty, status, created_by, created_at) "
                          "VALUES (?,?,?,?,?,?,?)", ("TX-ORD-1", "Demo Buyer", "STY-X", 500, "in_production",
                                                     "test", now)).lastrowid
        xops = [conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, created_at) "
                             "VALUES (?,?,?,?,?,?)", (ox, i, "X%d" % i, 0.5, 1, now)).lastrowid for i in range(1, 6)]
        cs = svc._qc_slot()
        other = "06:00-07:00" if cs != "06:00-07:00" else "05:00-06:00"
        rows = [(0, 55, "good", cs), (1, 55, "good", cs), (1, 10, "rework", cs), (2, 50, "good", cs),
                (2, 5, "reject", cs), (3, 50, "good", cs), (4, 50, "good", cs), (0, 20, "good", other)]
        old_wd = (date.fromisoformat(wd) - timedelta(days=400)).isoformat()
        for i, qty, res, sl in rows + [(1, 999, "good", "OLD")]:
            conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, qty, result, "
                         "source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (now, old_wd if sl == "OLD" else wd, "09:00-10:00" if sl == "OLD" else sl,
                          lx, ox, xops[i], qty, res, "manual", "t"))
        conn.commit()
        qx = svc.line_quality(conn).get(lx) or {}
        check("5-op DHU per garment: day 15/75 entered, hour 15/55 (old sum-over-ops gave 15/285)",
              qx.get("day", {}).get("checked") == 75 and qx["day"]["dhu"] == 20.0
              and qx.get("hour", {}).get("checked") == 55 and qx["hour"]["dhu"] == round(15 / 55 * 100, 1), qx)
        bx = svc.quality_board(conn, lx)["lines"][0]
        check("5-op line: DHU over limit 8 -> alert fires; TV gets the judged hour figure + basis",
              bx["alert"] and bx["basis"] == "hour" and bx["cur"] == qx["hour"], bx)
        core.set_setting(conn, "dhu_min_checked", 60, "t")
        bx = svc.quality_board(conn, lx)["lines"][0]
        check("hour under min checked: TV figure = the day, basis 'day' (never hour label on day numbers)",
              bx["basis"] == "day" and bx["cur"] == qx["day"] and bx["alert"], bx)
        core.set_setting(conn, "dhu_min_checked", 10, "t")
        check("TV quality card labels by basis", 'l.basis === "hour"' in JS and "l.cur ||" in JS)
        wx = svc.line_wip(conn, lx, ox)
        cum = {k[2]: v for k, v in core.op_wip(conn, [(lx, ox)]).items()}
        ref = core.wip_before(core.bulletin(conn, ox), cum)
        check("line_wip = core.op_wip + wip_before (window drops the 400-day-old 999)",
              [w["wip"] for w in wx] == [0, 20, 0, 0, 0] and [w["wip"] for w in wx[1:]] == [ref[o] for o in xops[1:]]
              and [w["done"] for w in wx] == [75, 55, 50, 50, 50] and wx[2]["reject"] == 5, wx)
        conn.execute("DELETE FROM gio_scans WHERE line_id=?", (lx,))
        conn.execute("UPDATE gio_line_meta SET active=0 WHERE line_id=?", (lx,))
        conn.commit()
        check("overview factory filter", [x["id"] for x in svc.overview(conn, "Factory 9", "admin")["lines"]] == [lz])
        check("overview total down = hub (every stopped machine, mapped to a line or not)",
              svc.overview(conn, None, "admin")["totals"]["down"] == len(svc.down_now(conn)[0]))
        check("factories listed", "Factory 9" in ov["factories"])
        # the quality lane's own piece tally wins over the scan fallback (table read guarded)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS gio_qc_pieces (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
              work_date TEXT NOT NULL, hour_slot TEXT NOT NULL, line_id INTEGER NOT NULL, order_id INTEGER,
              bundle_id INTEGER, stage TEXT NOT NULL, op_id INTEGER, employee_id INTEGER, inspector TEXT,
              result TEXT NOT NULL DEFAULT 'pass', client_uid TEXT, voided INTEGER DEFAULT 0, voided_by TEXT,
              voided_at TEXT);
            CREATE TABLE IF NOT EXISTS gio_qc_piece_defects (id INTEGER PRIMARY KEY AUTOINCREMENT,
              piece_id INTEGER NOT NULL, code TEXT NOT NULL, zone TEXT, severity TEXT, op_id INTEGER,
              employee_id INTEGER, qc_defect_id INTEGER, created_at TEXT);""")
        pids = []
        for res in ("pass", "pass", "pass", "defect", "reject"):
            pids.append(conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, result, voided) "
                                     "VALUES (?,?,?,?,?,?,?)", (now, wd, "09:00-10:00", lz, "endline", res,
                                                                1 if res == "reject" else 0)).lastrowid)
        for code in ("BRK", "SKP"):
            conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code, created_at) VALUES (?,?,?)",
                         (pids[3], code, now))
        conn.commit()
        q = svc.line_quality(conn).get(lz) or {}
        check("quality lane tally: 4 live pieces, 2 defects on 1 -> DHU 50, RFT 75 (voided ignored)",
              q.get("source") == "quality" and q["day"]["checked"] == 4 and q["day"]["dhu"] == 50.0
              and q["day"]["rft"] == 75.0, q)
        # demo scan line: the ledger rule wip[k] = done[k-1] - done[k]
        demo = [b for b in svc.bottleneck_board(conn)["lines"] if b["id"] != lz]
        if demo:
            ops = demo[0]["ops"]
            check("demo WIP follows ledger (good at k-1 minus good+reject at k)",
                  all(ops[i]["wip"] == max(0, ops[i - 1]["done"] - ops[i]["done"] - ops[i]["reject"])
                      for i in range(1, len(ops))))
        import types
        fake_pkg, fake = types.ModuleType("app.gio.pack"), types.ModuleType("app.gio.pack.services")
        fake.ready_board = lambda c: [{"id": 1, "order_no": "PK-1", "buyer": "Demo Buyer", "po_no": "PO-9",
                                       "style_ref": "S1", "qty": 100, "ordered": 120, "packed": 60, "pct": 50.0,
                                       "ship_date": "2026-12-31"}]
        fake_pkg.services = fake
        sys.modules["app.gio.pack"], sys.modules["app.gio.pack.services"] = fake_pkg, fake
        try:
            pkl = svc.packing_board(conn)
        finally:
            sys.modules.pop("app.gio.pack", None)
            sys.modules.pop("app.gio.pack.services", None)
        pk1 = next((o for o in pkl["orders"] if o["order_no"] == "PK-1"), {})
        check("pack lane rows used, buyer/PO stripped for the TV", pkl["source"] == "pack" and pk1.get("qty") == 120
              and pk1.get("pct") == 50.0 and "Demo Buyer" not in json.dumps(pkl) and "PO-9" not in json.dumps(pkl), pkl)
        check("orders without a carton plan still listed next to pack rows (sorted by ship date)",
              any(o["order_no"] == "TZ-ORD-1" for o in pkl["orders"])
              and [o["ship_date"] or "9999" for o in pkl["orders"]] == sorted(o["ship_date"] or "9999" for o in pkl["orders"]))
        pk = svc.packing_board(conn)
        check("packing board lists TZ-ORD-1 (0 packed of 500)", any(o["order_no"] == "TZ-ORD-1" and o["qty"] == 500
                                                                    and o["packed"] == 0 for o in pk["orders"]), pk)
        for s in svc.SCREENS:
            sd = svc.screen_data(conn, s, None)
            txt = json.dumps(sd)
            check("screen %s: data, no cost/price/names" % s, sd and sd["screen"] == s and "cost" not in txt
                  and "price" not in txt and "employee_name" not in txt and "buyer" not in txt and "Demo Buyer" not in txt)
        check("screen unknown -> None", svc.screen_data(conn, "evil") is None)
        c1 = svc.cached_screen(conn, "machines")
        check("cache returns same object within 15 s", svc.cached_screen(conn, "machines") is c1)
        from app.routes.gio import _summary
        sm, ovt, tvm = _summary(conn), svc.overview(conn, None, "admin")["totals"], svc.machines_screen(conn)
        check("hub down = overview down = TV down = down_now (old ticket left out, counted apart)",
              sm["down"] == ovt["down"] == tvm["count"] == len(svc.down_now(conn)[0])
              and sm["down_old"] == ovt["down_old"] == tvm["old"] == len(svc.down_now(conn, old=True)[0]) >= 1
              and not any(x["code"] == "TZM-03" for x in tvm["down"]), (sm["down"], ovt, tvm["count"], tvm["old"]))

        # --- displays ---
        from werkzeug.datastructures import MultiDict
        bad = [
            (MultiDict({"name": "", "screens": "line"}), "gio.floor.err.name"),
            (MultiDict({"name": "TV", "screens": "evil"}), "gio.floor.err.screens"),
            (MultiDict([("name", "TV"), ("screens", "line"), ("line_id", "999999")]), "gio.err.no_line"),
            (MultiDict([("name", "TV"), ("screens", "line"), ("line_id", "abc")]), "gio.err.no_line"),
            (MultiDict([("name", "TV"), ("screens", "line"), ("lang", "fr")]), "gio.err.bad_value"),
        ]
        for form, key in bad:
            check("create_display rejects -> %s" % key, svc.create_display(conn, form, "t") == (False, key))
        ok, did = svc.create_display(conn, MultiDict([("name", "Hall TV"), ("screens", "machines"), ("screens", "line"),
                                                      ("line_id", str(lz)), ("lang", "ar")]), "t")
        conn.commit()
        d = [x for x in svc.displays(conn) if x["id"] == did][0]
        check("display created: screens in canonical order, line kept", ok and d["playlist"]["screens"] ==
              ["line", "machines"] and d["playlist"]["line_id"] == lz and len(d["token"]) >= 30)
        check("token lookup", svc.display_by_token(conn, d["token"])["id"] == did)
        check("bad token formats -> None", svc.display_by_token(conn, "short") is None and
              svc.display_by_token(conn, "x" * 40) is None and svc.display_by_token(conn, "'; DROP--" * 3) is None)
        check("search displays (manager)", any(r["name"] == "Hall TV" for r in svc.search(conn, "hall", {"role": "super_admin"})))
        check("search hidden for viewers", svc.search(conn, "hall", {"role": "normal_user"}) == [])

        # --- sweep + my work ---
        td = conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, priority, production_stopped, "
                          "status, created_at, is_active) VALUES (?,?,?,?,?,?,?,?)",
                          ("MNT-T-D", mid2, "TZM-02", "low", 0, "submitted", ago(40), 1)).lastrowid
        conn.commit()
        svc.sweep(conn)
        conn.commit()
        n_down = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                              ("gio:floor:down:%d:%%" % ta,)).fetchone()["c"]
        n_sla = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                             ("gio:floor:sla:%d:%%" % ta,)).fetchone()["c"]
        sup = conn.execute("SELECT target_user, link, module FROM notifications WHERE ext_key LIKE ? AND target_user='admin'",
                           ("gio:floor:down:%d:%%" % ta,)).fetchone()
        check("sweep: supervisor + one broadcast for the stop", n_down == 2 and sup and sup["module"] == "gio"
              and sup["link"] == "/gio/floor/downtime?line=%d" % lz, n_down)
        check("sweep: response-SLA bell raised", n_sla >= 1, n_sla)
        sla_link = conn.execute("SELECT link FROM notifications WHERE ext_key LIKE ?", ("gio:floor:sla:%d:%%" % ta,)).fetchone()
        check("SLA bell links the ticket", sla_link and sla_link["link"] == "/maintenance/tickets/%d" % ta)
        check("closed ticket B never belled", not conn.execute("SELECT 1 FROM notifications WHERE ext_key LIKE ?",
                                                               ("gio:floor:%%:%d:%%" % tb,)).fetchone())
        svc.sweep(conn)
        conn.commit()
        n2 = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE 'gio:floor:%'").fetchone()["c"]
        check("sweep dedupes on re-run", n2 == n_down + n_sla + conn.execute(
            "SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE 'gio:floor:%' AND ext_key NOT LIKE ? AND ext_key NOT LIKE ?",
            ("gio:floor:down:%d:%%" % ta, "gio:floor:sla:%d:%%" % ta)).fetchone()["c"])
        admin = dict(conn.execute("SELECT * FROM users WHERE username='admin'").fetchone())
        mw = svc.my_work(conn, admin)
        check("my_work: SLA item for maintenance owner", any(x["title_i18n"] == "gio.floor.mw.sla" and
                                                             x["severity"] == "critical" for x in mw), mw)
        check("my_work: 10-day-old stop ticket is not a 'waiting for a technician' item",
              not any(x["url"] == "/maintenance/tickets/%d" % ts for x in mw), mw)
        check("my_work: machine down on my line", any(x["title_i18n"] == "gio.floor.mw.down" and
                                                      "TZM-01" in x["sub"] for x in mw))
        check("non-stop ticket over SLA: no bell, no my-work item (PM requests are not floor alarms)",
              not conn.execute("SELECT 1 FROM notifications WHERE ext_key LIKE ?", ("gio:floor:%%:%d:%%" % td,)).fetchone()
              and not any(x["url"] == "/maintenance/tickets/%d" % td for x in mw))
        check("my_work: nothing for a stranger", svc.my_work(conn, {"username": "nobody", "role": "normal_user"}) == [])
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                     "VALUES (?,?,?,?,?,?)", ("qc_t", "x", "QC Test", "quality_inspector", 1, now))
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                     "VALUES (?,?,?,?,?,?)", ("plain_t", "x", "Plain Test", "normal_user", 1, now))
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users").fetchall()}
        token = d["token"]
        conn.execute("INSERT INTO mes_downtime (line_id, work_date, reason, minutes, created_by, created_at) "
                     "VALUES (?,?,?,?,?,?)", (lz, core.work_date(), "machine", 60, "t", now))
        conn.commit()
        ldz = svc.line_downtime(conn)
        lost_exp = int(round(sum(x["booked"] for x in ldz["lines"])))
        live_now = sum(x["live"] for x in ldz["lines"])
        demo_token = conn.execute("SELECT token FROM gio_floor_displays WHERE created_by='seed'").fetchone()["token"]
        conn.close()

    # ---------------------------------------------------------------- routes
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["uid"] = ids["admin"]
        sess["ep"] = 0
        sess["_csrf_token"] = "T" * 64
    csrf = "T" * 64
    r = c.get("/gio/")
    check("hub shows the floor tiles", r.status_code == 200 and b"gio.floor.tile.overview" in r.data
          and b"gio.floor.tile.machines" in r.data)
    for url in ("/gio/floor/overview", "/gio/floor/overview?factory=Factory%209", "/gio/floor/overview?factory=%3Cx%3E",
                "/gio/floor/machines", "/gio/floor/machines?days=7&group=type", "/gio/floor/machines?days=abc&group=evil",
                "/gio/floor/machines?days=90&group=department", "/gio/floor/downtime", "/gio/floor/downtime?line=%d" % lz,
                "/gio/floor/downtime?line=xyz", "/gio/floor/tv", "/gio/floor/tv/live",
                "/gio/floor/tv/live?screens=line,evil&line=%d&lang=ar" % lz, "/gio/floor/tv/live?line=abc&lang=zz"):
        r = c.get(url)
        check("GET %s 200" % url, r.status_code == 200, r.status_code)
    r = c.get("/gio/floor/downtime")
    m = re.search(r'<div class="v">(\d+)</div><div class="l"><span data-i18n="gio.floor.lost_today">', r.data.decode())
    check("downtime: 'minutes lost' = MES-booked line minutes only, live machine-minutes not added",
          m and int(m.group(1)) == lost_exp and live_now > 0 and b'data-i18n="gio.floor.live_min"' in r.data,
          (m and m.group(1), lost_exp, live_now))
    r = c.get("/gio/floor/overview")
    check("overview shows Test Line Z", b"Test Line Z" in r.data and b"gio.floor.alert.down" in r.data)
    r = c.get("/gio/floor/overview?factory=Nowhere")
    check("unknown factory falls back to every line", r.status_code == 200 and b"Test Line Z" in r.data)
    r = c.get("/gio/floor/machines")
    check("machines page shows KPIs + chart data", b"gflTrendData" in r.data and b"TZM-01" in r.data)
    check("machines page lists the old ticket after current stops, muted, linked to the ticket",
          r.data.find(b"TZM-01") < r.data.find(b'class="gfl-old"') < r.data.find(b"TZM-03")
          and b'data-i18n="gio.floor.check_ticket"' in r.data and b"/maintenance/tickets/%d" % ts in r.data
          and b'data-i18n="gio.floor.old_open"' in r.data)
    r = c.get("/gio/floor/overview")
    check("overview: +N old open tickets note links to the machines page",
          b'data-i18n="gio.floor.old_open"' in r.data and b"/gio/floor/machines#hDown" in r.data)
    check("TV machines screen shows the old-ticket note", 't("old_open"' in JS and "d.old ?" in JS)
    r = c.get("/gio/floor/tv")
    check("TV page lists displays with links (manager)", token.encode() in r.data and b"Hall TV" in r.data)
    r = c.get("/gio/floor/tv/live?lang=ar")
    check("TV live: arabic, RTL, translated, no base nav", b'dir="rtl"' in r.data and b"tvConf" in r.data
          and "لوحة الخط".encode() in r.data and b"sidebar" not in r.data)
    for s in ("line", "bottleneck", "quality", "machines", "packing"):
        r = c.get("/gio/floor/tv/live/data.json?screen=%s&line=%d" % (s, lz))
        check("live data %s ok" % s, r.status_code == 200 and r.is_json and r.get_json()["ok"]
              and r.get_json()["data"]["screen"] == s)
    # a running TV drives the throttled sweep: a new stop bells the supervisor without anyone opening /gio
    import app.routes.gio as gio_routes
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        tc_id = conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, priority, production_stopped, "
                             "status, created_at, is_active) VALUES (?,?,?,?,?,?,?,?)",
                             ("MNT-T-C", mid2, "TZM-02", "high", 1, "submitted", ago(3), 1)).lastrowid
        conn.commit()
        conn.close()
    gio_routes._SWEEP_AT[0] = 0
    r = c.get("/gio/floor/tv/live/data.json?screen=machines")
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        belled = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                              ("gio:floor:down:%d:%%" % tc_id,)).fetchone()["c"]
        conn.close()
    check("TV poll runs the sweep: new stop belled", r.status_code == 200 and belled >= 1, belled)
    r = c.get("/gio/floor/tv/live/data.json?screen=evil")
    check("live data bad screen 400 json", r.status_code == 400 and r.get_json()["error_key"] == "gio.err.bad_value")
    r = c.get("/gio/floor/tv/live/data.json?screen=line&line=abc")
    check("live data bad line 400 json", r.status_code == 400 and not r.get_json()["ok"])
    # displays: create / revoke via routes
    r = c.post("/gio/floor/displays", data={"_csrf": csrf, "name": "Route TV", "screens": ["quality"], "lang": "tr"})
    check("POST display -> 302", r.status_code == 302, r.status_code)
    r = c.post("/gio/floor/displays", data={"_csrf": csrf, "name": "", "screens": ["quality"]})
    check("POST display bad -> 302 back", r.status_code == 302)
    r = c.post("/gio/floor/displays", data={"name": "No CSRF", "screens": ["line"]})
    check("POST display without CSRF refused", r.status_code in (302, 400))
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        rt = conn.execute("SELECT id, lang, playlist_json FROM gio_floor_displays WHERE name='Route TV'").fetchone()
        nocsrf = conn.execute("SELECT 1 FROM gio_floor_displays WHERE name='No CSRF'").fetchone()
        conn.close()
    check("route-created display stored", rt and rt["lang"] == "tr" and json.loads(rt["playlist_json"])["screens"] == ["quality"])
    check("no display stored without CSRF", nocsrf is None)
    r = c.post("/gio/floor/displays/%d/revoke" % rt["id"], data={"_csrf": csrf})
    check("revoke -> 302", r.status_code == 302)
    r = c.post("/gio/floor/displays/999999/revoke", data={"_csrf": csrf})
    check("revoke unknown -> 302 (flash)", r.status_code == 302)
    r = c.post("/gio/floor/machines/alias", data={"_csrf": csrf, "alias": "C9", "line_id": str(lz)})
    check("alias route -> 302", r.status_code == 302)
    r = c.post("/gio/floor/machines/alias", data={"_csrf": csrf, "alias": "C9", "line_id": "abc"})
    check("alias route bad line -> 302", r.status_code == 302)
    # TV token: logged in, public off
    r = c.get("/gio/floor/tv/%s" % token)
    check("TV token (signed in, public off) 200 in display language", r.status_code == 200 and b'dir="rtl"' in r.data)
    r = c.get("/gio/floor/tv/%s/data.json?screen=machines" % token)
    check("TV token data ok", r.status_code == 200 and r.get_json()["ok"])
    r = c.get("/gio/floor/tv/%s/data.json?screen=packing" % token)
    check("TV token: screen not in playlist -> 400", r.status_code == 400)
    anon = app.test_client()
    r = anon.get("/gio/floor/tv/%s" % token)
    check("TV token anonymous + public off -> polite 403 with sign-in", r.status_code == 403
          and b"/auth/login" in r.data or (r.status_code == 403 and b"login" in r.data), r.status_code)
    gio_routes._SWEEP_AT[0] = 0
    r = anon.get("/gio/floor/tv/%s/data.json?screen=line" % token)
    check("refused TV poll does not run the hub sweep", gio_routes._SWEEP_AT[0] == 0)
    check("TV data anonymous + public off -> 403 json", r.status_code == 403 and
          r.get_json()["error_key"] == "gio.floor.tv.private")
    with app.app_context():
        from app.db import get_db
        from app.gio import core
        conn = get_db()
        core.set_setting(conn, "tv_public", 1, "t")
        conn.commit()
        conn.close()
    r = anon.get("/gio/floor/tv/%s" % token)
    check("TV token anonymous + public on -> 200", r.status_code == 200 and b"tvConf" in r.data)
    r = anon.get("/gio/floor/tv/%s/data.json?screen=line" % token)
    j = r.get_json() or {}
    check("TV data anonymous + public on -> ok, only line Z", r.status_code == 200 and j.get("ok")
          and [x["name"] for x in j["data"]["lines"]] == ["Test Line Z"], j.get("data", {}).get("lines"))
    r = anon.get("/gio/floor/tv/%s?lang=en" % demo_token)
    check("demo display + ?lang=en override", r.status_code == 200 and b'dir="ltr"' in r.data)
    r = anon.get("/gio/floor/tv/%s" % ("Z" * 32))
    check("unknown token -> 404 page", r.status_code == 404)
    r = anon.get("/gio/floor/tv/%s/data.json?screen=line" % ("Z" * 32))
    check("unknown token data -> 404 json", r.status_code == 404 and not r.get_json()["ok"])
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        rt_token = conn.execute("SELECT token FROM gio_floor_displays WHERE name='Route TV'").fetchone()["token"]
        last_seen = conn.execute("SELECT last_seen_at FROM gio_floor_displays WHERE token=?", (token,)).fetchone()
        conn.close()
    check("TV poll stamps last_seen_at", last_seen and last_seen["last_seen_at"])
    r = anon.get("/gio/floor/tv/%s" % rt_token)
    check("revoked token -> 404", r.status_code == 404)
    r = anon.get("/gio/floor/overview")
    check("anonymous overview -> login redirect", r.status_code in (301, 302))
    r = anon.get("/gio/floor/tv/live")
    check("anonymous live TV -> login redirect", r.status_code in (301, 302))
    # permission denials
    qc = app.test_client()
    with qc.session_transaction() as sess:
        sess["uid"] = ids["qc_t"]
        sess["ep"] = 0
        sess["_csrf_token"] = csrf
    check("viewer: overview 200", qc.get("/gio/floor/overview").status_code == 200)
    r = qc.get("/gio/floor/tv")
    check("viewer: TV page without display admin", r.status_code == 200 and token.encode() not in r.data)
    check("viewer: create display 403", qc.post("/gio/floor/displays",
                                               data={"_csrf": csrf, "name": "X", "screens": ["line"]}).status_code == 403)
    check("viewer: revoke 403", qc.post("/gio/floor/displays/%d/revoke" % did, data={"_csrf": csrf}).status_code == 403)
    check("viewer: alias 403", qc.post("/gio/floor/machines/alias",
                                      data={"_csrf": csrf, "alias": "x", "line_id": str(lz)}).status_code == 403)
    pl = app.test_client()
    with pl.session_transaction() as sess:
        sess["uid"] = ids["plain_t"]
        sess["ep"] = 0
    for url in ("/gio/floor/overview", "/gio/floor/machines", "/gio/floor/downtime", "/gio/floor/tv",
                "/gio/floor/tv/live", "/gio/floor/tv/live/data.json?screen=line"):
        rr = pl.get(url)
        # 403, or the platform's own bounce for a procurement-only account (never into /gio)
        check("no gio perms: %s denied" % url, rr.status_code == 403 or (
            rr.status_code == 302 and "/gio" not in (rr.headers.get("Location") or "")),
            (rr.status_code, rr.headers.get("Location")))
    r = c.get("/my-work")
    check("my-work 200 with floor items", r.status_code == 200 and b"gio.floor.mw." in r.data)
    r = c.get("/search?q=hall")
    check("global search 200", r.status_code == 200)

    # ---------------------------------------------------------------- i18n
    from app.gio.floor.i18n import I18N
    from app.gio.floor import TILES
    from app.gio.floor import services as svc
    tdir = ROOT / "app" / "templates" / "gio" / "floor"
    html = "".join(p.read_text(encoding="utf-8") for p in tdir.glob("*.html"))
    used = set(re.findall(r'data-i18n="(gio\.floor\.[a-z0-9_.]+)"', html))
    used |= set(re.findall(r"tx\('(gio\.floor\.[a-z0-9_.]+)'\)", html))
    js = (ROOT / "app" / "static" / "js" / "gio-floor.js").read_text(encoding="utf-8")
    used |= {"gio.floor.tv." + k for k in re.findall(r'\bt\("([a-z_]+)"', js) if k not in ("s_", "st_")}
    py = "".join((ROOT / "app" / "gio" / "floor" / n).read_text(encoding="utf-8")
                 for n in ("services.py", "views.py", "__init__.py"))
    used |= {k for k in re.findall(r'"(gio\.floor\.[a-z0-9_.]+)"', py) if not k.endswith(".")}
    used |= {"gio.floor.rag." + x for x in ("red", "amber", "green", "none")}
    used |= {"gio.floor.alert." + x for x in ("down", "red_hours", "dhu", "bottleneck", "behind")}
    used |= {"gio.floor.group." + x for x in svc.GROUPS}
    used |= {"gio.floor.tv.s_" + x for x in svc.SCREENS}
    used |= {"gio.floor.tv.st_" + x for x in ("waiting", "working", "parts", "testing", "no_ticket")}
    used |= {k + "_d" for k in ("gio.floor.tv.private", "gio.floor.tv.forbidden", "gio.floor.tv.unknown")}
    used |= {t["i18n"] for t in TILES} | {t["desc_i18n"] for t in TILES}
    check("TV player re-loads a screen that rotated in while a fetch was in flight", "if (screens[idx] !== s) load();" in js)
    missing = sorted(k for k in used if k not in I18N)
    check("every lane key defined (%d used)" % len(used), not missing, missing)
    blank = sorted(k for k, v in I18N.items() if len(v) != 3 or not all((x or "").strip() for x in v))
    check("every key has en/ar/tr", not blank, blank)
    check("keys prefixed gio.floor. (or the lane's own gio.set. setting label)",
          all(k.startswith("gio.floor.") or k == "gio.set.stale_down_days" for k in I18N))
    other = set(re.findall(r'data-i18n="((?!gio\.floor\.)[a-z0-9_.]+)"', html)) - {"x"}
    from app.gio.i18n_keys import all_keys
    allk = all_keys()
    en = json.loads((ROOT / "app" / "static" / "i18n" / "en.json").read_text(encoding="utf-8"))
    miss2 = sorted(k for k in other if "{" not in k and k not in allk and k not in en)
    check("shared keys used by templates exist", not miss2, miss2)
    check("TILES shape", all({"lane", "key", "i18n", "en", "icon", "endpoint", "perm", "group"} <= set(t) for t in TILES))

    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

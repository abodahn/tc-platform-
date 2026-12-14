"""
Garments IO / capture lane self-test: services (operators, lay -> bundles, scans,
undo, MES sync, piece-rate feed, board, stuck bundles, hub hooks) and every route
(200 / redirects / permission denials / bad input / device API).

Run:  python app/gio/capture/tests_selftest.py
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_cap_"))
os.chdir(TMP)
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ.pop("TC_GIO_DEVICE_TOKEN", None)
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


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def fixtures(conn, core):
    """A test line in scan mode (supervised by admin), 5 operators, an order with a
    3-operation bulletin, two cut lays. Neutral demo names only."""
    now = core.now_utc()
    cur = conn.execute("INSERT INTO production_lines (name, area, status, target_output, operators) "
                       "VALUES (?,?,?,?,?)", ("Sew Test Line", "Sewing", "running", 800, 5))
    lid = cur.lastrowid
    cur = conn.execute("INSERT INTO production_lines (name, area, status) VALUES (?,?,?)",
                       ("Sew Test Line B", "Sewing", "running"))
    lid_b = cur.lastrowid
    emps = []
    for i in range(1, 7):
        cur = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, department, section, "
                           "active, is_deleted, created_at) VALUES (?,?,?,?,1,0,?)",
                           ("T90%02d" % i, "Operator T%02d" % i, "Test Sewing", "Line T" if i <= 4 else "Line U", now))
        emps.append(cur.lastrowid)
    cur = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, style_name, qty, status, created_by, "
                       "created_at) VALUES (?,?,?,?,?,?,?,?)",
                       ("GIO-T-001", "Demo Buyer", "ST-T1", "Test jean", 1000, "confirmed", "test", now))
    oid = cur.lastrowid
    ops = []
    for seq, name, smv in ((1, "Pocket hem", 0.5), (2, "Side seam", 0.8), (3, "Hem", 0.6)):
        cur = conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, created_at) "
                           "VALUES (?,?,?,?,?,?)", (oid, seq, name, smv, 1, now))
        ops.append(cur.lastrowid)
    cur = conn.execute("INSERT INTO ord_orders (order_no, buyer, qty, status, created_by, created_at) "
                       "VALUES (?,?,?,?,?,?)", ("GIO-T-002", "Demo Buyer", 10, "confirmed", "test", now))
    oid2 = cur.lastrowid
    cur = conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, created_at) VALUES (?,?,?,?,?)",
                       (oid2, 1, "Other op", 0.4, now))
    foreign_op = cur.lastrowid
    cur = conn.execute("INSERT INTO cut_lays (lay_no, order_id, plies, size_ratio, pieces_per_ply, colour, "
                       "shade_lot, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                       ("LAY-T-1", oid, 15, "S:2, M:4", 8, "Indigo", "LOT-7", "cut", now))
    lay = cur.lastrowid
    cur = conn.execute("INSERT INTO cut_lays (lay_no, order_id, plies, size_ratio, status, created_at) "
                       "VALUES (?,?,?,?,?,?)", ("LAY-T-2", None, 10, "S:0", "planned", now))
    lay_bad = cur.lastrowid
    conn.commit()
    core.save_line_meta(conn, lid, {"garment_type": "jeans", "capture_mode": "scan",
                                    "supervisor_user": "admin", "active": "1", "display_order": "0"}, "t")
    conn.commit()
    return {"lid": lid, "lid_b": lid_b, "emps": emps, "oid": oid, "ops": ops, "foreign_op": foreign_op,
            "lay": lay, "lay_bad": lay_bad}


def services_test(conn, core, svc, cap, fx):
    lid, emps, ops = fx["lid"], fx["emps"], fx["ops"]
    # ---------------------------------------------------------------- ratio parser
    pr = svc.parse_ratio
    check("ratio S:2,M:4,L:2", pr("S:2,M:4,L:2") == [("S", 2), ("M", 4), ("L", 2)], pr("S:2,M:4,L:2"))
    check("ratio 30x2 32x4", pr("30x2 32x4") == [("30", 2), ("32", 4)], pr("30x2 32x4"))
    check("ratio S2:M3:L2:XL1", pr("S2:M3:L2:XL1") == [("S", 2), ("M", 3), ("L", 2), ("XL", 1)])
    check("ratio 30/32*2; 32/32*3", pr("30/32*2; 32/32*3") == [("30/32", 2), ("32/32", 3)])
    check("ratio 'S 2, M 4'", pr("S 2, M 4") == [("S", 2), ("M", 4)], pr("S 2, M 4"))
    check("ratio 28:2:30:4", pr("28:2:30:4") == [("28", 2), ("30", 4)], pr("28:2:30:4"))
    check("ratio S,M,L one each", pr("S,M,L") == [("S", 1), ("M", 1), ("L", 1)])
    check("ratio repeats merge", pr("S:1 S:2") == [("S", 3)])
    check("ratio junk / empty / zero", pr("") == [] and pr(None) == [] and pr("S:0") == [] and pr("S:500") == [])
    # -------------------------------------------------------------------- QR
    svg = svc.qr_svg("OP-T9001")
    check("qr svg rendered inline", svg.startswith("<svg") and "gc-qr" in svg, svg[:40])
    # ------------------------------------------------------------- operators
    ok, res = svc.save_operator(conn, {"employee_id": emps[0], "line_id": lid, "station": "S01"}, "t")
    o = conn.execute("SELECT * FROM gio_operators WHERE employee_id=?", (emps[0],)).fetchone()
    check("add operator, default badge OP-<code>", ok and o and o["badge"] == "OP-T9001", (res, o and o["badge"]))
    for i, e in enumerate(emps[1:4], 2):
        svc.save_operator(conn, {"employee_id": e, "line_id": lid, "station": "S%02d" % i, "badge": "op-t90%02d" % i}, "t")
    check("badge normalised upper", core.find_operator(conn, "OP-T9002") is not None)
    check("badge clash refused",
          svc.save_operator(conn, {"employee_id": emps[4], "badge": "OP-T9001"}, "t") == (False, "gio.capture.err.badge_taken"))
    check("badge = someone's employee code refused",
          svc.save_operator(conn, {"employee_id": emps[4], "badge": "T9001"}, "t") == (False, "gio.capture.err.badge_taken"))
    check("bad badge refused", svc.save_operator(conn, {"employee_id": emps[4], "badge": "a b!"}, "t")[1]
          == "gio.capture.err.bad_badge")
    check("unknown employee refused", svc.save_operator(conn, {"employee_id": 999999}, "t")[0] is False)
    check("unknown line refused", svc.save_operator(conn, {"employee_id": emps[4], "line_id": 999999}, "t")
          == (False, "gio.err.no_line"))
    check("deactivate", svc.set_operator_active(conn, emps[3], False, "t") == (True, "gio.capture.msg.operator_off")
          and core.find_operator(conn, "OP-T9004") is None)
    check("reactivate", svc.set_operator_active(conn, emps[3], True, "t")[0] and core.find_operator(conn, "OP-T9004"))
    check("deactivate unknown", svc.set_operator_active(conn, 999999, False, "t")[0] is False)
    ok, n = svc.bulk_add(conn, "Test Sewing", "Line U", fx["lid_b"], "t")
    check("bulk add a section to line B", ok and n == 2, (ok, n))
    check("bulk: badge OP-<code>, line B", core.find_operator(conn, "OP-T9005")["line_id"] == fx["lid_b"])
    check("bulk: needs department", svc.bulk_add(conn, "", "", lid, "t") == (False, "gio.capture.err.pick_department"))
    check("bulk: unknown department", svc.bulk_add(conn, "Nope", "", lid, "t") == (False, "gio.capture.err.no_employees"))
    check("bulk: bad line", svc.bulk_add(conn, "Test Sewing", "", 999999, "t") == (False, "gio.err.no_line"))
    check("list operators by line", len(svc.list_operators(conn, lid)) == 4, len(svc.list_operators(conn, lid)))
    check("list operators by query", [r["employee_code"] for r in svc.list_operators(conn, q="t9003")] == ["T9003"])
    check("search employees", any(r["employee_code"] == "T9006" for r in svc.search_employees(conn, "T900")))
    check("search employees min 2 chars", svc.search_employees(conn, "T") == [])
    check("departments listed", any(d["department"] == "Test Sewing" for d in svc.departments(conn)))
    # --------------------------------------------------------- lay -> bundles
    pv = svc.lay_preview(conn, fx["lay"])
    check("lay preview: 90 pcs in 5 bundles (S 20+10, M 20x3)",
          pv["pieces"] == 90 and pv["count"] == 5 and pv["plan"][0]["bundles"] == [20, 10], (pv["pieces"], pv["count"]))
    check("lay preview: ratio vs pieces/ply warning", "gio.capture.warn.ratio_vs_ppp" in pv["warnings"])
    check("lay preview bundle size 30", svc.lay_preview(conn, fx["lay"], 30)["count"] == 3)
    pvb = svc.lay_preview(conn, fx["lay_bad"])
    check("bad lay: no order + bad ratio", {"gio.capture.err.lay_no_order", "gio.capture.err.bad_ratio"} <= set(pvb["problems"]))
    check("bad lay refused", svc.generate_bundles(conn, fx["lay_bad"], 20, "", "t")[0] is False)
    check("unknown lay", svc.lay_preview(conn, 999999) is None and
          svc.generate_bundles(conn, 999999, 20, "", "t") == (False, "gio.capture.err.no_lay"))
    check("generate refuses bad line", svc.generate_bundles(conn, fx["lay"], 20, "999999", "t") == (False, "gio.err.no_line"))
    ok, n = svc.generate_bundles(conn, fx["lay"], 20, str(lid), "t")
    bs = [dict(r) for r in conn.execute("SELECT * FROM mes_bundles WHERE lay_id=? ORDER BY id", (fx["lay"],)).fetchall()]
    check("generate 5 bundles", ok and n == 5 and len(bs) == 5, (ok, n))
    b0 = bs[0]
    check("bundle fields (order, size, colour, shade, line, sections, created_by)",
          b0["order_id"] == fx["oid"] and b0["size"] == "S" and b0["color"] == "Indigo" and b0["shade_lot"] == "LOT-7"
          and b0["line_id"] == lid and b0["origin_section"] == "cutting" and b0["section"] == "sewing"
          and b0["created_by"] == "gio-capture" and b0["bundle_no"] == "BDL-%06d" % b0["id"], b0)
    check("never twice for one lay", svc.generate_bundles(conn, fx["lay"], 20, "", "t") == (False, "gio.capture.err.lay_done"))
    real_pv = svc.lay_preview   # a double-clicked Create: the second request previewed before the first committed
    svc.lay_preview = lambda c, l, z=None: dict(real_pv(c, l, z), problems=[], existing=0)
    try:
        raced = svc.generate_bundles(conn, fx["lay"], 20, "", "t")
    finally:
        svc.lay_preview = real_pv
    check("double-submit race: second batch rolled back", raced == (False, "gio.capture.err.lay_done") and conn.execute(
        "SELECT COUNT(*) c FROM mes_bundles WHERE lay_id=?", (fx["lay"],)).fetchone()["c"] == 5, raced)
    tk = svc.tickets(conn, lay_id=fx["lay"])
    check("ticket sheet: 5 tickets x 3 coupons", len(tk) == 5 and len(tk[0]["ops"]) == 3)
    check("ticket for one bundle", len(svc.tickets(conn, bundle_id=b0["id"])) == 1 and svc.tickets(conn) == [])
    # ------------------------------------------------------------------ lookup
    ok, d = svc.lookup(conn, "op-t9001")
    check("lookup badge -> operator", ok and d["kind"] == "operator" and d["operator"]["employee_id"] == emps[0])
    ok, d = svc.lookup(conn, b0["bundle_no"].lower())
    check("lookup bundle -> op 1 suggested, qty 20", ok and d["kind"] == "bundle" and d["suggested_op_id"] == ops[0]
          and d["qty"] == 20, d.get("suggested_op_id"))
    check("lookup unknown / empty", svc.lookup(conn, "ZZZ-404") == (False, "gio.capture.err.unknown_code")
          and svc.lookup(conn, "  ") == (False, "gio.capture.err.empty_code"))
    # ------------------------------------------------------------------- scans
    rs = svc.record_scan
    ok, s1 = rs(conn, {"badge": "OP-T9001", "bundle": b0["bundle_no"], "line_id": lid, "uid": "u-1"}, "admin")
    check("scan: op + qty default (op 1, 20 good)", ok and s1["op_id"] == ops[0] and s1["qty"] == 20
          and s1["result"] == "good", s1)
    ok, dup = rs(conn, {"badge": "OP-T9001", "bundle": b0["bundle_no"], "line_id": lid, "uid": "u-1"}, "admin")
    check("scan idempotent on uid", ok and dup.get("duplicate") and dup["scan_id"] == s1["scan_id"])
    real_ops = svc.bundle_ops   # a second phone read the bundle before the first scan landed
    svc.bundle_ops = lambda c, b: [dict(o, remaining=20) for o in real_ops(c, b)]
    try:
        raced = rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "op_id": ops[0], "qty": 5}, "admin")
    finally:
        svc.bundle_ops = real_ops
    check("simultaneous scans cannot overshoot the bundle", raced == (False, "gio.capture.err.qty_over") and
          conn.execute("SELECT COALESCE(SUM(qty),0) q FROM gio_scans WHERE bundle_id=? AND op_id=? AND voided=0",
                       (b0["id"], ops[0])).fetchone()["q"] == 20, raced)
    check("op done refused", rs(conn, {"badge": "OP-T9001", "bundle_id": b0["id"], "op_id": ops[0]}, "admin")
          == (False, "gio.capture.err.op_done"))
    check("qty over remaining refused", rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "op_id": ops[1],
                                                   "qty": 21}, "admin") == (False, "gio.capture.err.qty_over"))
    check("op not in bulletin refused", rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"],
                                                  "op_id": fx["foreign_op"]}, "admin")
          == (False, "gio.capture.err.op_not_in_bulletin"))
    check("op_seq not in bulletin refused", rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "op_seq": 9}, "admin")
          == (False, "gio.capture.err.op_not_in_bulletin"))
    check("bad result refused", rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "result": "great"}, "admin")
          == (False, "gio.capture.err.bad_result"))
    check("bad qty refused", rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "qty": "-3"}, "admin")
          == (False, "gio.capture.err.bad_qty"))
    check("unknown operator refused", rs(conn, {"badge": "NOBODY", "bundle_id": b0["id"]}, "admin")
          == (False, "gio.capture.err.no_operator"))
    check("unknown bundle refused", rs(conn, {"employee_id": emps[1], "bundle": "BDL-X"}, "admin")
          == (False, "gio.capture.err.no_bundle"))
    check("garbage payload refused", rs(conn, "not a dict", "admin")[0] is False)
    # op 2 by operator 2: rework 5 does not consume, good 15 does
    ok, s2 = rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "op_seq": 2, "qty": 5, "result": "rework"}, "admin")
    check("rework keeps remaining", ok and s2["remaining"] == 20, s2)
    ok, s3 = rs(conn, {"employee_id": emps[1], "bundle_id": b0["id"], "qty": 15}, "admin")
    check("next op suggested after op 1 is done (op 2)", ok and s3["op_id"] == ops[1] and s3["remaining"] == 5, s3)
    # assigned op wins: operator 3 assigned to op 3 today
    conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, share_pct, source, "
                 "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (core.work_date(), lid, fx["oid"], ops[2], emps[2], 100, "manual", "t", core.now_utc()))
    conn.commit()
    ok, d = svc.lookup(conn, bs[1]["bundle_no"], emps[2])
    check("assigned op suggested for the operator", ok and d["suggested_op_id"] == ops[2], d.get("suggested_op_id"))
    ok, s4 = rs(conn, {"employee_id": emps[2], "bundle_id": b0["id"], "qty": 20, "uid": "u-4"}, "someone")
    check("scan at output op (op 3, 20 good)", ok and s4["op_id"] == ops[2], s4)
    bd = svc.bundle_detail(conn, b0["id"])
    check("bundle detail progress", [(o["good"], o["remaining"]) for o in bd["ops"]] == [(20, 0), (15, 5), (20, 0)],
          [(o["good"], o["remaining"]) for o in bd["ops"]])
    mv = conn.execute("SELECT COALESCE(SUM(qty),0) q FROM mes_bundle_moves WHERE bundle_id=? AND from_section='cutting'",
                      (b0["id"],)).fetchone()["q"]
    check("first scan issued the bundle cutting -> sewing in MES", mv == 20, mv)
    # ------------------------------------------------------------------- undo
    check("void someone else's scan refused", svc.void_scan(conn, s4["scan_id"], "admin", False)
          == (False, "gio.capture.err.not_yours"))
    conn.execute("UPDATE gio_scans SET ts=? WHERE id=?", (_ago(15), s2["scan_id"]))
    conn.commit()
    check("void own scan after 10 min refused", svc.void_scan(conn, s2["scan_id"], "admin", False)
          == (False, "gio.capture.err.too_late"))
    check("void unknown scan", svc.void_scan(conn, 999999, "admin", True) == (False, "gio.capture.err.no_scan"))
    ok, k = svc.void_scan(conn, s3["scan_id"], "admin", False)
    check("void own fresh scan", ok and k == "gio.capture.msg.voided", k)
    check("void twice refused", svc.void_scan(conn, s3["scan_id"], "admin", True) == (False, "gio.capture.err.already_voided"))
    bd = svc.bundle_detail(conn, b0["id"])
    check("voided scan excluded from remaining", bd["ops"][1]["remaining"] == 20, bd["ops"][1]["remaining"])
    rec = svc.recent_scans(conn, lid, 10, "admin", False)
    check("recent scans: own fresh scan undoable, voided not",
          any(r["id"] == s1["scan_id"] and r["can_undo"] for r in rec)
          and any(r["id"] == s3["scan_id"] and not r["can_undo"] for r in rec)
          and any(r["id"] == s4["scan_id"] and not r["can_undo"] for r in rec))
    check("recent json shape", set(svc.recent_json(rec)[0]) >= {"id", "at", "qty", "result", "bundle_no", "can_undo"})
    check("manager may undo any", any(r["id"] == s4["scan_id"] and r["can_undo"]
                                      for r in svc.recent_scans(conn, lid, 10, "admin", True)))
    # --------------------------------------------------------------- MES sync
    wd = core.work_date()
    conn.execute("UPDATE gio_scans SET hour_slot='09:00-10:00' WHERE id IN (?,?)", (s1["scan_id"], s4["scan_id"]))
    conn.commit()
    res = svc.sync(conn, lid, wd)
    h = conn.execute("SELECT * FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot='09:00-10:00'",
                     (lid, wd)).fetchone()
    check("sync posts output-op good pieces to MES", h and h["actual_qty"] == 20 and h["created_by"] == "gio-scan"
          and h["order_id"] == fx["oid"], dict(h) if h else res)
    check("sync target from line target / slots", h and h["target_qty"] > 0, h and h["target_qty"])
    check("sync idempotent", svc.sync(conn, lid, wd)["conflicts"] == [] and conn.execute(
        "SELECT COUNT(*) c FROM mes_hourly WHERE line_id=? AND work_date=?", (lid, wd)).fetchone()["c"] >= 1)
    conn.execute("UPDATE mes_hourly SET actual_qty=18 WHERE line_id=? AND work_date=? AND hour_slot='09:00-10:00'", (lid, wd))
    conn.commit()   # a supervisor corrects the scan-made hour in the MES form (created_by stays gio-scan)
    res = svc.sync(conn, lid, wd)
    h = conn.execute("SELECT actual_qty FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot='09:00-10:00'",
                     (lid, wd)).fetchone()
    check("hand-corrected scan hour not overwritten -> conflict", "09:00-10:00" in res["conflicts"]
          and h["actual_qty"] == 18, (res, h["actual_qty"]))
    check("hand-corrected hour stays the supervisor's", "09:00-10:00" in svc.sync(conn, lid, wd)["conflicts"])
    check("sync of one empty hour touches nothing else", svc.sync(conn, lid, wd, ["15:00-16:00"])
          == {"synced": 0, "conflicts": []})
    conn.execute("INSERT INTO mes_hourly (line_id, work_date, hour_slot, target_qty, actual_qty, created_by, created_at) "
                 "VALUES (?,?,?,?,?,?,?)", (lid, wd, "10:00-11:00", 100, 77, "admin", core.now_utc()))
    ok, s5 = rs(conn, {"employee_id": emps[2], "bundle_id": bs[1]["id"], "op_id": ops[2], "qty": 5}, "admin")
    conn.execute("UPDATE gio_scans SET hour_slot='10:00-11:00' WHERE id=?", (s5["scan_id"],))
    conn.commit()
    res = svc.sync(conn, lid, wd)
    h2 = conn.execute("SELECT actual_qty FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot='10:00-11:00'",
                      (lid, wd)).fetchone()
    check("hand-typed hour never overwritten -> conflict", "10:00-11:00" in res["conflicts"] and h2["actual_qty"] == 77, res)
    check("conflict recorded", conn.execute("SELECT status FROM gio_capture_sync WHERE line_id=? AND hour_slot='10:00-11:00'",
                                            (lid,)).fetchone()["status"] == "conflict")
    check("manual line not synced", svc.sync(conn, fx["lid_b"], wd) == {"synced": 0, "conflicts": []})
    check("output op setting", svc.set_output_op(conn, lid, 2, "t")[0] and svc.output_seq(conn, lid, core.bulletin(conn, fx["oid"])) == 2)
    check("output op not on bulletin -> last op", svc.set_output_op(conn, lid, 77, "t")[0]
          and svc.output_seq(conn, lid, core.bulletin(conn, fx["oid"])) == 3)
    check("output op bad input", svc.set_output_op(conn, lid, "x", "t") == (False, "gio.err.bad_value")
          and svc.set_output_op(conn, 999999, 1, "t") == (False, "gio.err.no_line"))
    svc.set_output_op(conn, lid, "", "t")
    # ------------------------------------------------- client clock (offline queue)
    at = int((datetime.now(timezone.utc) - timedelta(minutes=90)).timestamp() * 1000)
    ok, live = rs(conn, {"employee_id": emps[3], "bundle_id": bs[4]["id"], "op_seq": 1, "qty": 2, "at": at}, "admin")
    ts_live = conn.execute("SELECT ts FROM gio_scans WHERE id=?", (live["scan_id"],)).fetchone()["ts"]
    check("live tap ignores the phone clock", ok and ts_live >= _ago(2), ts_live)
    from app.people import services as people
    real_add = people.add_piece_rate
    racing_sid = []

    def racing(data, user):   # the scan is undone while its piece-rate row is being written
        sid = conn.execute("SELECT scan_id FROM gio_capture_pr_links WHERE status='pending'").fetchone()["scan_id"]
        racing_sid.append(sid)
        svc.void_scan(conn, sid, "admin", True)
        return real_add(data, user)
    people.add_piece_rate = racing
    try:   # the queued scan is past the undo window, so record_scan feeds piece-rate at once
        ok, qd = rs(conn, {"employee_id": emps[3], "bundle_id": bs[4]["id"], "op_seq": 1, "qty": 2, "at": at,
                           "queued": 1}, "admin")
    finally:
        people.add_piece_rate = real_add
    ts_q = conn.execute("SELECT ts FROM gio_scans WHERE id=?", (qd["scan_id"],)).fetchone()["ts"]
    check("queued offline scan keeps its tap time", ok and _ago(92) <= ts_q <= _ago(88), ts_q)
    lk = conn.execute("SELECT * FROM gio_capture_pr_links WHERE scan_id=?", (qd["scan_id"],)).fetchone()
    check("void during posting keeps the HR reversal flag", racing_sid == [qd["scan_id"]] and lk
          and lk["status"] == "reversal_needed" and lk["pr_id"],
          dict(lk) if lk else None)
    old_wd = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    cur = conn.execute("INSERT INTO gio_scans (ts, work_date, line_id, order_id, bundle_id, op_id, employee_id, qty, "
                       "result, voided) VALUES (?,?,?,?,?,?,?,?,?,0)",
                       (old_wd + " 09:00:00", old_wd, lid, fx["oid"], bs[4]["id"], ops[0], emps[3], 1, "good"))
    old_sid = cur.lastrowid
    conn.commit()
    # ----------------------------------------------------------- piece rate
    n_fresh = svc.feed_piece_rate(conn, employee_id=emps[0])
    check("piece rate waits for the undo window", n_fresh == 0, n_fresh)
    posted = svc.feed_piece_rate(conn, older_than_min=0, limit=5000)
    lk = conn.execute("SELECT * FROM gio_capture_pr_links WHERE scan_id=?", (s1["scan_id"],)).fetchone()
    pr = conn.execute("SELECT * FROM ppl_piece_rate WHERE id=?", (lk["pr_id"] or 0,)).fetchone() if lk else None
    check("good scan -> ppl_piece_rate row, linked", posted >= 1 and lk and lk["status"] == "posted" and pr
          and pr["pieces"] == 20 and pr["employee_id"] == emps[0] and pr["operation"] == "Pocket hem",
          (posted, dict(lk) if lk else None))
    check("piece-rate feed reads a bounded window (30-day-old scan untouched)", conn.execute(
        "SELECT 1 FROM gio_capture_pr_links WHERE scan_id=?", (old_sid,)).fetchone() is None)
    check("rework scan not paid", conn.execute("SELECT 1 FROM gio_capture_pr_links WHERE scan_id=?",
                                               (s2["scan_id"],)).fetchone() is None)
    n_pr = conn.execute("SELECT COUNT(*) c FROM ppl_piece_rate").fetchone()["c"]
    again = svc.feed_piece_rate(conn, older_than_min=0, limit=5000)
    check("never counted twice", again == 0 and conn.execute("SELECT COUNT(*) c FROM ppl_piece_rate").fetchone()["c"] == n_pr,
          again)
    ok, k = svc.void_scan(conn, s1["scan_id"], "admin", True)
    check("void after piece-rate -> flagged for HR", ok and k == "gio.capture.msg.voided_flag" and conn.execute(
        "SELECT status FROM gio_capture_pr_links WHERE scan_id=?", (s1["scan_id"],)).fetchone()["status"] == "reversal_needed")
    check("pr flags listed", any(f["scan_id"] == s1["scan_id"] for f in svc.pr_flags(conn)))
    # ------------------------------------------------------- board / move / my line
    bd = svc.line_board(conn, lid)
    row = next(r for r in bd["rows"] if r["employee_id"] == emps[2])
    check("board: operator today pieces", row["today"] == 25, row["today"])
    check("board: current op from assignment", row["op_id"] == ops[2])
    check("board: kpis", bd["kpi"]["present"] + bd["kpi"]["absent"] == len(bd["rows"]) and bd["kpi"]["today"] >= 25)
    conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status, created_at) VALUES (?,?,?,?)",
                 (emps[3], wd, "absent", core.now_utc()))
    conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status, created_at) VALUES (?,?,?,?)",
                 (emps[0], wd, "present", core.now_utc()))
    conn.commit()
    bd = svc.line_board(conn, lid)
    check("board: absent from attendance", not next(r for r in bd["rows"] if r["employee_id"] == emps[3])["present"])
    check("board: unknown line", svc.line_board(conn, 999999) is None)
    ok, k = svc.move_operator(conn, lid, emps[0], ops[1], "admin")
    a = conn.execute("SELECT * FROM gio_assignments WHERE work_date=? AND employee_id=? AND op_id=?",
                     (wd, emps[0], ops[1])).fetchone()
    check("move operator -> gio_assignments manual", ok and a and a["source"] == "manual" and a["share_pct"] == 100, k)
    svc.move_operator(conn, lid, emps[2], ops[0], "admin")
    old = conn.execute("SELECT share_pct FROM gio_assignments WHERE work_date=? AND employee_id=? AND op_id=?",
                       (wd, emps[2], ops[2])).fetchone()
    check("move keeps the old assignment at share 0", old and old["share_pct"] == 0)
    check("move: op of another order refused", svc.move_operator(conn, lid, emps[0], fx["foreign_op"], "admin")
          == (False, "gio.capture.err.op_not_in_bulletin"))
    check("move: unknown operator / line", svc.move_operator(conn, lid, 999999, ops[0], "a")[0] is False
          and svc.move_operator(conn, 999999, emps[0], ops[0], "a") == (False, "gio.err.no_line"))
    # stuck: the clock is pinned to 11:00 factory time so the test does not depend on when it runs
    T = svc._shift_start_utc(wd) + timedelta(hours=3)
    real_now = svc._utc_now
    conn.execute("UPDATE gio_scans SET ts=? WHERE id=?", ((T - timedelta(minutes=120)).strftime("%Y-%m-%d %H:%M:%S"),
                                                          s5["scan_id"]))
    conn.commit()
    svc._utc_now = lambda: T - timedelta(hours=4)    # 07:00, before the shift
    check("nothing is stuck off shift", svc.stuck_bundles(conn, lid) == [])
    svc._utc_now = lambda: T - timedelta(hours=2, minutes=30)    # 08:30: first hour of the shift
    check("nothing is stuck in the shift's first hour (overnight WIP)", svc.stuck_bundles(conn, lid) == [])
    svc._utc_now = lambda: svc._shift_start_utc(wd) + timedelta(minutes=10)
    check("nobody is idle in the shift's first 30 min", svc.line_board(conn, lid)["kpi"]["idle"] == 0)
    svc._utc_now = lambda: T
    try:
        _stuck_block(conn, core, svc, cap, fx, bs, b0, wd, lid)
    finally:
        svc._utc_now = real_now
    return {"b0": b0, "bs": bs}


def _stuck_block(conn, core, svc, cap, fx, bs, b0, wd, lid):
    stuck = svc.stuck_bundles(conn, lid)
    check("stuck bundle found (> 60 min, output op open)", any(s["bundle_id"] == bs[1]["id"] and s["minutes"] == 120
                                                             for s in stuck), stuck)
    check("stuck: other line's bundles not listed", not any(s["bundle_id"] == bs[1]["id"]
                                                            for s in svc.stuck_bundles(conn, fx["lid_b"])))
    check("finished bundle not stuck", not any(s["bundle_id"] == b0["id"] for s in stuck))
    ml = svc.my_line(conn, lid)
    check("my line: hour/day/top/stuck", ml and "pct" in ml["day"] and ml["day"]["actual"] >= 20 and ml["top"]
          and ml["stuck"] and ml["conflicts"], ml and ml["day"])
    check("default line: own line first", svc.default_line(conn, "admin") == lid
          and svc.default_line(conn, "admin", str(fx["lid_b"])) == fx["lid_b"]
          and svc.default_line(conn, "admin", "999999") == lid)
    # ---------------------------------------------------------- hub hooks
    hits = cap.search(conn, b0["bundle_no"], {"username": "admin"})
    check("search: bundle", any(h["url"] == "/gio/capture/bundle/%d" % b0["id"] for h in hits), hits)
    hits = cap.search(conn, "Operator T03", {"username": "admin"})
    check("search: operator", any(h["type"] == "Operator" and "T9003" in h["url"] for h in hits), hits)
    check("search: short query", cap.search(conn, "a", {}) == [])
    admin = dict(conn.execute("SELECT * FROM users WHERE username='admin'").fetchone())
    mw = cap.my_work(conn, admin)
    keys = {m["title_i18n"] for m in mw}
    check("my_work: stuck + reversal + conflict", {"gio.capture.mw.stuck", "gio.capture.mw.reversal",
                                                   "gio.capture.mw.conflict"} <= keys, keys)
    check("my_work shape", all({"title", "title_i18n", "sub", "url", "severity", "badge"} <= set(m) for m in mw))
    cap.sweep(conn)
    ext = "gio:capture:stuck:%s:%s" % (bs[1]["id"], wd)
    n1 = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?", (ext + "%",)).fetchone()["c"]
    cap.sweep(conn)
    n2 = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?", (ext + "%",)).fetchone()["c"]
    check("sweep bells a stuck bundle once (supervisor + broadcast)", n1 == 2 and n2 == 2, (n1, n2))
    check("tiles: 4, endpoints capture_*", len(cap.TILES) == 4 and all(t["endpoint"].startswith("gio.capture_")
                                                                      for t in cap.TILES))


def review_fixes_test(conn, core, svc, fx):
    """Review findings: upstream rejects net out downstream, off-shift scans reach MES,
    target-only MES hours are filled by scans, MES operators = present roster,
    My line live-hour target, borrowed operators outside present/absent."""
    from app.timefmt import TZ
    lid, emps, ops, wd = fx["lid"], fx["emps"], fx["ops"], core.work_date()
    now = core.now_utc()
    cur = conn.execute("INSERT INTO cut_lays (lay_no, order_id, plies, size_ratio, status, created_at) "
                       "VALUES (?,?,?,?,?,?)", ("LAY-T-3", fx["oid"], 10, "M:2", "cut", now))
    conn.commit()
    ok, n = svc.generate_bundles(conn, cur.lastrowid, 20, str(lid), "t")
    bx = dict(conn.execute("SELECT * FROM mes_bundles WHERE lay_id=?", (cur.lastrowid,)).fetchone())
    rs = svc.record_scan
    # --- 437: 18 good + 2 reject at op 1 -> ops 2 and 3 only get 18
    rs(conn, {"employee_id": emps[0], "bundle_id": bx["id"], "op_id": ops[0], "qty": 18, "line_id": lid}, "admin")
    rs(conn, {"employee_id": emps[0], "bundle_id": bx["id"], "op_id": ops[0], "qty": 2, "result": "reject",
              "line_id": lid}, "admin")
    bo = svc.bundle_ops(conn, bx)
    check("upstream rejects net out: op 2/3 remaining 18", [o["remaining"] for o in bo] == [0, 18, 18],
          [(o["cap"], o["remaining"]) for o in bo])
    ok, d = svc.lookup(conn, bx["bundle_no"])
    check("upstream rejects: default qty 18 (no phantom pieces)", ok and d["qty"] == 18, d.get("qty"))
    check("upstream rejects: 19 at op 2 refused", rs(conn, {"employee_id": emps[1], "bundle_id": bx["id"],
                                                            "op_id": ops[1], "qty": 19, "line_id": lid}, "admin")
          == (False, "gio.capture.err.qty_over"))
    ok, s = rs(conn, {"employee_id": emps[1], "bundle_id": bx["id"], "op_id": ops[1], "line_id": lid}, "admin")
    check("upstream rejects: one-tap scan books 18", ok and s["qty"] == 18 and s["remaining"] == 0, s)
    real_ops = svc.bundle_ops
    svc.bundle_ops = lambda c, b: [dict(o, remaining=20) for o in real_ops(c, b)]
    try:
        raced = rs(conn, {"employee_id": emps[1], "bundle_id": bx["id"], "op_id": ops[1], "qty": 1, "line_id": lid}, "admin")
    finally:
        svc.bundle_ops = real_ops
    check("upstream rejects: overshoot guard uses the netted cap", raced == (False, "gio.capture.err.qty_over"), raced)
    # --- 564: off-shift scans are booked to the nearest MES hour
    d0 = datetime(2026, 1, 5, 0, 0, tzinfo=TZ)
    check("book slot: in shift / early start / overtime",
          svc._book_slot(d0.replace(hour=10, minute=15)) == "10:00-11:00"
          and svc._book_slot(d0.replace(hour=7, minute=40)) == svc._slots()[0]
          and svc._book_slot(d0.replace(hour=16, minute=30)) == svc._slots()[-1])
    real_now = svc._utc_now
    svc._utc_now = lambda: svc._shift_start_utc(wd) + timedelta(hours=9, minutes=30)   # 17:30 overtime
    try:
        ok, s = rs(conn, {"employee_id": emps[2], "bundle_id": bx["id"], "op_id": ops[2], "qty": 3, "line_id": lid}, "admin")
    finally:
        svc._utc_now = real_now
    sl = conn.execute("SELECT hour_slot FROM gio_scans WHERE id=?", (s["scan_id"],)).fetchone()["hour_slot"]
    check("overtime scan booked to the last MES hour", ok and sl == svc._slots()[-1], sl)
    # --- balance:815 (capture side): a target-only MES hour by a person is filled by the scans
    slot = "13:00-14:00"
    conn.execute("DELETE FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?", (lid, wd, slot))
    conn.execute("INSERT INTO mes_hourly (line_id, work_date, hour_slot, target_qty, actual_qty, operators, created_by, "
                 "created_at) VALUES (?,?,?,?,?,?,?,?)", (lid, wd, slot, 120, 0, 2, "planner", now))
    ok, s = rs(conn, {"employee_id": emps[2], "bundle_id": bx["id"], "op_id": ops[2], "qty": 10, "line_id": lid}, "admin")
    conn.execute("UPDATE gio_scans SET hour_slot=? WHERE id=?", (slot, s["scan_id"]))
    conn.commit()
    res = svc.sync(conn, lid, wd, [slot])
    h = dict(conn.execute("SELECT * FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?",
                          (lid, wd, slot)).fetchone())
    check("target-only hour by a person: scans fill actual, target kept", slot not in res["conflicts"]
          and h["actual_qty"] == 10 and h["target_qty"] == 120, (res, h))
    check("target-only hour: re-sync stays ours", svc.sync(conn, lid, wd, [slot])["conflicts"] == [])
    # --- 792: MES operators = present roster + that hour's scanners
    roster = core.present_today(conn, [r["employee_id"] for r in core.line_operators(conn, lid)], wd)
    check("MES operators = present roster, not hour scanners", h["operators"] == len(roster | {emps[2]})
          and h["operators"] >= 3, (h["operators"], roster))
    conn.execute("UPDATE mes_hourly SET actual_qty=9 WHERE line_id=? AND work_date=? AND hour_slot=?", (lid, wd, slot))
    conn.commit()
    res = svc.sync(conn, lid, wd, [slot])
    check("filled hour then hand-typed -> conflict, kept", slot in res["conflicts"] and conn.execute(
        "SELECT actual_qty FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?",
        (lid, wd, slot)).fetchone()["actual_qty"] == 9, res)
    # --- 897: a borrowed operator is "helping", not present/absent of this line
    ok, s = rs(conn, {"employee_id": emps[4], "bundle_id": bx["id"], "op_id": ops[2], "qty": 1, "line_id": lid}, "admin")
    bd = svc.line_board(conn, lid)
    own = [r for r in bd["rows"] if not r["borrowed"]]
    check("board: borrowed operator listed + flagged", ok and any(r["employee_id"] == emps[4] and r["borrowed"]
                                                                 for r in bd["rows"]))
    check("board: present/absent = own roster, helping separate", bd["kpi"]["present"] + bd["kpi"]["absent"] == len(own)
          == len(core.line_operators(conn, lid)) and bd["kpi"]["helping"] == 1, bd["kpi"])
    # --- 1048: My line at 11:30 -> live hour has the line's hourly target; day target counts half of it
    live = "11:00-12:00"
    conn.execute("DELETE FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?", (lid, wd, live))
    conn.commit()
    real_local = core.local_now
    t1130 = datetime.combine(datetime.fromisoformat(wd).date(), datetime.min.time(), tzinfo=TZ).replace(hour=11, minute=30)
    core.local_now = lambda: t1130
    try:
        ml = svc.my_line(conn, lid)
    finally:
        core.local_now = real_local
    hours = [dict(r) for r in conn.execute("SELECT hour_slot, target_qty FROM mes_hourly WHERE line_id=? AND work_date=?",
                                           (lid, wd)).fetchall()]
    ht = svc._hour_target(core.line(conn, lid), hours)
    others = sum(int(r["target_qty"] or 0) for r in hours if r["hour_slot"] != live and r["hour_slot"] < live)
    check("my line: live hour shows the hourly target", ht > 0 and ml["hour"]["target"] == ht
          and ml["hour"]["pct"] is not None, ml["hour"])
    check("my line: day target = finished hours + elapsed part of the live hour",
          ml["day"]["target"] == others + int(round(ht * 0.5)), (ml["day"], others, ht))
    # --- fix2: an early-start scan (07:45) books into the first slot but gives it NO target:
    # target 100 / actual 5 was bell-red forever (mes alert_sweep dedupes on mes:red:<id>)
    from app.mes import services as mes
    first = svc._slots()[0]
    conn.execute("DELETE FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?", (lid, wd, first))
    conn.execute("DELETE FROM gio_capture_sync WHERE line_id=? AND work_date=? AND hour_slot=?", (lid, wd, first))
    conn.commit()
    t0745 = t1130.replace(hour=int(first[:2]) - 1, minute=45)
    real_utc = svc._utc_now
    core.local_now, svc._utc_now = (lambda: t0745), (lambda: t0745.astimezone(timezone.utc))
    try:
        ok, s = rs(conn, {"employee_id": emps[2], "bundle_id": bx["id"], "op_id": ops[2], "qty": 2, "line_id": lid}, "admin")
        h = dict(conn.execute("SELECT * FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?",
                              (lid, wd, first)).fetchone() or {})
        ml = svc.my_line(conn, lid)
    finally:
        core.local_now, svc._utc_now = real_local, real_utc
    check("early-start scan: first slot gets actual, target 0", ok and h.get("actual_qty") == 2
          and h.get("target_qty") == 0, (ok, s, h))
    mes.alert_sweep(wd)
    check("early-start scan: mes alert_sweep raises no red bell", h and not conn.execute(
        "SELECT COUNT(*) AS c FROM notifications WHERE ext_key=?", ("mes:red:%s" % h.get("id"),)).fetchone()["c"])
    check("early-start scan: My line shows no red (hour + day so far)", ml["hour"]["rag"] != "red"
          and ml["day"]["rag"] != "red" and ml["day"]["target"] == 0, (ml["hour"], ml["day"]))
    # once the hour is over, a later sync gives it the line's hourly target
    core.local_now = lambda: t0745.replace(hour=int(first[:2]) + 1, minute=10)
    try:
        svc.sync(conn, lid, wd, [first])
    finally:
        core.local_now = real_local
    check("early-start hour: target filled after it is over", conn.execute(
        "SELECT target_qty FROM mes_hourly WHERE line_id=? AND work_date=? AND hour_slot=?",
        (lid, wd, first)).fetchone()["target_qty"] > 0)


def routes_test(app, fx, data):
    from app.db import get_db
    c = app.test_client()
    with app.app_context():
        conn = get_db()
        uid = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
        users = {}
        for name, role in (("t_viewer", "executive_viewer"), ("t_sup", "line_supervisor"), ("t_none", "normal_user")):
            cur = conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                               "VALUES (?,?,?,?,1,?)", (name, "x", name, role, "2026-01-01 00:00:00"))
            users[name] = cur.lastrowid
        conn.commit()
        conn.close()

    def login(client, user_id):
        with client.session_transaction() as sess:
            sess["uid"] = user_id
            sess["ep"] = 0
            sess["_csrf_token"] = "tok"

    login(c, uid)
    H = {"X-CSRF-Token": "tok", "Accept": "application/json"}
    lid, bs = fx["lid"], data["bs"]
    gets = [
        ("/gio/capture/scan", 200), ("/gio/capture/scan?line=%d" % fx["lid_b"], 200), ("/gio/capture/scan?line=x", 200),
        ("/gio/capture/operators", 200), ("/gio/capture/operators?eq=T90&line=%d" % lid, 200),
        ("/gio/capture/operators?inactive=1&q=zz", 200),
        ("/gio/capture/operators/badges", 200), ("/gio/capture/operators/badges?line=%d" % lid, 200),
        ("/gio/capture/tickets", 200), ("/gio/capture/tickets?lay=%d" % fx["lay"], 200),
        ("/gio/capture/tickets?lay=%d&size=abc" % fx["lay_bad"], 200), ("/gio/capture/tickets?lay=999999", 404),
        ("/gio/capture/tickets/print?lay=%d" % fx["lay"], 200), ("/gio/capture/tickets/print?bundle=%d" % bs[0]["id"], 200),
        ("/gio/capture/tickets/print", 404), ("/gio/capture/tickets/print?lay=abc", 404),
        ("/gio/capture/bundle/%d" % bs[0]["id"], 200), ("/gio/capture/bundle/999999", 404),
        ("/gio/capture/line/%d" % lid, 200), ("/gio/capture/line/%d" % fx["lid_b"], 200), ("/gio/capture/line/999999", 404),
        ("/gio/capture/my-line", 200), ("/gio/capture/my-line?line=%d" % fx["lid_b"], 200),
        ("/gio/capture/my-line?line=junk", 200),
    ]
    for url, code in gets:
        r = c.get(url)
        check("GET %s -> %d" % (url, code), r.status_code == code, r.status_code)
    r = c.get("/gio/capture/tickets/print?lay=%d" % fx["lay"])
    check("ticket sheet carries QR + coupons", r.data.count(b"gc-qr") == 5 and b"gc-coupon" in r.data)
    r = c.get("/gio/capture/operators/badges?line=%d" % lid)
    check("badge cards carry QR", b"gc-qr" in r.data and b"OP-T9001" in r.data)
    r = c.get("/gio/capture/operators")
    check("bulk picker: whole department with its full head-count, then sections",
          b'value="Test Sewing||">Test Sewing (6)' in r.data and b'value="Test Sewing||Line T"' in r.data)
    js = (ROOT / "app" / "static" / "js" / "gio-capture.js").read_text(encoding="utf-8")
    check("offline queue marks scans queued (server trusts 'at' only then)", "body.queued = 1" in js)
    r = c.get("/gio/capture/scan?line=%d" % lid)
    check("scan page: operator pad + csrf", b"data-emp=" in r.data and b"_csrf" in r.data and b"gio-capture.js" in r.data)
    check("hub shows capture tiles", b"gio.capture.tile.scan" in c.get("/gio/").data)
    r = c.get("/search?q=" + bs[0]["bundle_no"])
    check("global search finds bundle", r.status_code == 200 and bs[0]["bundle_no"].encode() in r.data)
    check("my-work page", c.get("/my-work").status_code == 200)
    # --- JSON APIs
    r = c.get("/gio/capture/api/lookup?code=OP-T9002")
    check("api lookup badge", r.status_code == 200 and r.json["ok"] and r.json["kind"] == "operator")
    r = c.get("/gio/capture/api/lookup?code=%s" % bs[2]["bundle_no"])
    check("api lookup bundle", r.status_code == 200 and r.json["kind"] == "bundle" and r.json["qty"] == bs[2]["qty"])
    r = c.get("/gio/capture/api/lookup?code=%%00%%FF")
    check("api lookup junk -> 4xx json", r.status_code in (400, 404) and r.json["ok"] is False)
    r = c.post("/gio/capture/api/scan", json={"badge": "OP-T9002", "bundle": bs[2]["bundle_no"], "line_id": lid,
                                              "uid": "r-1", "result": "good", "source": "camera"}, headers=H)
    check("api scan ok + recent", r.status_code == 200 and r.json["ok"] and r.json["recent"], r.get_data(as_text=True)[:200])
    sid = r.json["scan"]["scan_id"]
    r = c.post("/gio/capture/api/scan", json={"badge": "OP-T9002", "bundle": bs[2]["bundle_no"], "line_id": lid,
                                              "uid": "r-1"}, headers=H)
    check("api scan retry is the same scan", r.json["ok"] and r.json["scan"]["scan_id"] == sid)
    r = c.post("/gio/capture/api/scan", json={"badge": "OP-T9002", "bundle": bs[2]["bundle_no"], "qty": 999999}, headers=H)
    check("api scan bad qty -> 400 json", r.status_code == 400 and r.json["error_key"] == "gio.capture.err.bad_qty")
    r = c.post("/gio/capture/api/scan", data="not json", headers=dict(H, **{"Content-Type": "application/json"}))
    check("api scan junk body -> 400 json", r.status_code == 400 and r.json["ok"] is False)
    r = c.post("/gio/capture/api/scan", json={"badge": "OP-T9002", "bundle": bs[2]["bundle_no"]},
               headers={"Accept": "application/json"})
    check("api scan without CSRF refused", r.status_code == 400)
    r = c.post("/gio/capture/api/void/%d" % sid, json={"line_id": lid}, headers=H)
    check("api void own", r.status_code == 200 and r.json["ok"] and r.json["msg_key"].startswith("gio.capture.msg.voided"))
    r = c.post("/gio/capture/api/void/%d" % sid, json={}, headers=H)
    check("api void twice -> 400", r.status_code == 400 and r.json["error_key"] == "gio.capture.err.already_voided")
    r = c.post("/gio/capture/api/void/999999", json={}, headers=H)
    check("api void unknown -> 404", r.status_code == 404)
    # --- device API
    dev = {"badge": "OP-T9003", "bundle": bs[3]["bundle_no"], "op_seq": 1, "qty": 5, "result": "good",
           "device": "RFID-01", "uid": "d-1"}
    r = c.post("/gio/capture/api/device-scan", json=dev, headers={"X-Device-Token": "abc"})
    check("device api off without env -> 503", r.status_code == 503 and r.json["error_key"] == "gio.capture.err.device_off")
    os.environ["TC_GIO_DEVICE_TOKEN"] = "secret-test-token"
    try:
        anon = app.test_client()
        r = anon.post("/gio/capture/api/device-scan", json=dev, headers={"X-Device-Token": "wrong"})
        check("device api wrong token -> 401", r.status_code == 401)
        r = anon.post("/gio/capture/api/device-scan", data="x", headers={"X-Device-Token": "secret-test-token"})
        check("device api bad payload -> 400", r.status_code == 400 and r.json["error_key"] == "gio.capture.err.bad_payload")
        r = anon.post("/gio/capture/api/device-scan", json=dev, headers={"X-Device-Token": "secret-test-token"})
        check("device api scan without session/CSRF", r.status_code == 200 and r.json["ok"] and r.json["scan"]["qty"] == 5,
              r.get_data(as_text=True)[:200])
        r2 = anon.post("/gio/capture/api/device-scan", json=dict(dev, device="RFID-02"),
                       headers={"X-Device-Token": "secret-test-token"})
        check("device uid scoped per reader (same uid, other reader = new scan)", r2.status_code == 200
              and not r2.json["scan"].get("duplicate") and r2.json["scan"]["scan_id"] != r.json["scan"]["scan_id"],
              r2.get_data(as_text=True)[:200])
        r = anon.post("/gio/capture/api/device-scan", json=dict(dev, uid="d-2", qty=999),
                      headers={"X-Device-Token": "secret-test-token"})
        check("device api guards qty", r.status_code == 400 and r.json["error_key"] == "gio.capture.err.qty_over")
    finally:
        os.environ.pop("TC_GIO_DEVICE_TOKEN", None)
    with app.app_context():
        conn = get_db()
        s = conn.execute("SELECT source, device, created_by FROM gio_scans WHERE client_uid='RFID-01:d-1'").fetchone()
        conn.close()
    check("device scan recorded as device", s and s["source"] == "device" and s["device"] == "RFID-01")
    # --- form posts
    F = {"_csrf": "tok"}
    r = c.post("/gio/capture/operators", data=dict(F, kind="save", employee_id=fx["emps"][5], badge="", line_id=lid))
    check("POST operator save -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/operators", data=dict(F, kind="off", employee_id=fx["emps"][5]))
    check("POST operator off -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/operators", data=dict(F, kind="bulk", dept="Test Sewing||Line T", line_id=lid))
    check("POST bulk -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/operators", data=dict(F, kind="hack"))
    check("POST operators unknown kind -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/tickets/generate", data=dict(F, lay_id=fx["lay"], bundle_size=20))
    check("POST generate again -> redirect (refused, flashed)", r.status_code == 302 and "lay=%d" % fx["lay"] in r.location)
    r = c.post("/gio/capture/tickets/generate", data=dict(F, lay_id="junk"))
    check("POST generate junk -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/line/%d/move" % lid, data=dict(F, employee_id=fx["emps"][1], op_id=fx["ops"][2]))
    check("POST move -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/line/%d/move" % lid, data=dict(F, employee_id="x", op_id="y"))
    check("POST move junk -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/line/%d/output-op" % lid, data=dict(F, seq="2"))
    check("POST output op -> redirect", r.status_code == 302)
    r = c.post("/gio/capture/line/%d/move" % lid, data={"employee_id": fx["emps"][1], "op_id": fx["ops"][2]},
               headers={"Accept": "text/html"})
    check("form without CSRF bounced to login", r.status_code == 302 and "login" in r.location)
    # --- permissions
    v = app.test_client()
    login(v, users["t_viewer"])
    check("viewer: my line 200", v.get("/gio/capture/my-line").status_code == 200)
    check("viewer: operators read-only 200", v.get("/gio/capture/operators").status_code == 200
          and b"kind\" value=\"save\"" not in v.get("/gio/capture/operators").data)
    check("viewer: scan station 403", v.get("/gio/capture/scan").status_code == 403)
    check("viewer: tickets 403", v.get("/gio/capture/tickets").status_code == 403)
    check("viewer: api scan 403", v.post("/gio/capture/api/scan", json={}, headers=H).status_code == 403)
    check("viewer: operators edit 403", v.post("/gio/capture/operators", data=dict(F, kind="off",
                                                                                 employee_id=fx["emps"][0])).status_code == 403)
    s = app.test_client()
    login(s, users["t_sup"])
    check("supervisor: scan station 200", s.get("/gio/capture/scan").status_code == 200)
    check("supervisor: output-op 403 (gio_manage)", s.post("/gio/capture/line/%d/output-op" % lid,
                                                           data=dict(F, seq="1")).status_code == 403)
    r = s.post("/gio/capture/api/void/%d" % data["b0"]["id"], json={}, headers=H)
    check("supervisor: cannot void another user's scan", r.status_code in (400, 404))
    n = app.test_client()
    login(n, users["t_none"])
    r = n.get("/gio/capture/my-line")
    check("no gio perms: my line refused", r.status_code in (302, 403), r.status_code)
    anon = app.test_client()
    r = anon.get("/gio/capture/scan")
    check("anonymous -> login", r.status_code in (301, 302) and "login" in r.location)


def i18n_test():
    from app.gio.capture.i18n import I18N
    from app.gio.i18n_keys import all_keys
    allk = all_keys()
    check("lane keys prefixed + complete", all(k.startswith("gio.capture.") and len(v) == 3 and all(x.strip() for x in v)
                                                for k, v in I18N.items()))
    check("lane does not override foundation keys", "gio.capture.scan" not in I18N and "gio.capture.manual" not in I18N)
    tpl = ROOT / "app" / "templates" / "gio" / "capture"
    used, other = set(), set()
    for f in tpl.glob("*.html"):
        txt = f.read_text(encoding="utf-8")
        for k in re.findall(r'data-i18n="([a-z0-9_.]+)"', txt):
            (used if k.startswith("gio.capture.") else other).add(k)
    missing = sorted(k for k in used if k not in I18N)
    check("every template gio.capture key in I18N (%d keys)" % len(used), not missing, missing)
    miss_o = sorted(k for k in other if k not in allk)
    check("every other template key exists in the foundation", not miss_o, miss_o)
    code = ""
    for f in ("services.py", "views.py", "__init__.py"):
        code += (ROOT / "app" / "gio" / "capture" / f).read_text(encoding="utf-8")
    code += (ROOT / "app" / "static" / "js" / "gio-capture.js").read_text(encoding="utf-8")
    keys = set(re.findall(r'"(gio\.capture\.[a-z0-9_.]+[a-z0-9_])"', code)) - {"gio.capture.queue"}  # localStorage key
    miss_c = sorted(k for k in keys if k not in I18N)
    check("every key used in code is in I18N (%d)" % len(keys), not miss_c, miss_c)
    from app.gio.capture import TILES
    check("tile keys in I18N", all(t["i18n"] in I18N and t["desc_i18n"] in I18N for t in TILES))


def main():
    app = create_app()
    with app.app_context():
        from app.db import get_db
        from app.gio import core, schema
        from app.gio import capture as cap
        from app.gio.capture import schema as cschema
        from app.gio.capture import services as svc
        conn = get_db()
        schema.create_and_seed(conn)
        cschema.create_and_seed(conn)
        cschema.create_and_seed(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(gio_line_meta)").fetchall()}
        check("lane schema idempotent + output_op_seq column", "output_op_seq" in cols)
        fx = fixtures(conn, core)
        data = services_test(conn, core, svc, cap, fx)
        review_fixes_test(conn, core, svc, fx)
        conn.close()
    routes_test(app, fx, data)
    i18n_test()
    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

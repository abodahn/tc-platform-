"""
Garments IO / pack self-test: size grid, carton plan maths, packing station rules,
packing list + send-to-shipping (idempotent), ready board, trace, hub hooks, every
route (200 / redirects / permission denials / bad input) and i18n coverage.

Run:  python app/gio/pack/tests_selftest.py
"""
import os
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_pack_"))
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


def _order(conn, no, ship_days, qty=1000):
    now = "2026-01-01 00:00:00"
    cur = conn.execute("INSERT INTO ord_orders (order_no, buyer, po_no, style_ref, style_name, qty, ship_date, status, "
                       "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (no, "Demo Buyer", "PO-T1", "TST-01", "Test Jean", qty,
                        (date.today() + timedelta(days=ship_days)).isoformat(), "in_production", "test", now))
    return cur.lastrowid


def services_tests(app):
    from app.db import get_db
    from app.gio import schema
    from app.gio.pack import services as svc
    admin = {"username": "admin"}
    conn = get_db()
    schema.create_and_seed(conn)
    c1 = (conn.execute("SELECT COUNT(*) c FROM gio_pack_breakdown").fetchone()["c"],
          conn.execute("SELECT COUNT(*) c FROM gio_pack_cartons").fetchone()["c"],
          conn.execute("SELECT COUNT(*) c FROM gio_pack_events").fetchone()["c"])
    schema.create_and_seed(conn)
    c2 = (conn.execute("SELECT COUNT(*) c FROM gio_pack_breakdown").fetchone()["c"],
          conn.execute("SELECT COUNT(*) c FROM gio_pack_cartons").fetchone()["c"],
          conn.execute("SELECT COUNT(*) c FROM gio_pack_events").fetchone()["c"])
    check("schema + demo idempotent %s == %s" % (c1, c2), c1 == c2)
    check("demo seeded grid, cartons and packing events", all(x > 0 for x in c1), c1)
    check("demo closed cartons exist", conn.execute(
        "SELECT COUNT(*) c FROM gio_pack_cartons WHERE status='closed'").fetchone()["c"] > 0)

    # --- parsers
    rows, bad = svc.parse_grid("Size\tQty\n30\t105\n32\t50\n\n34, 0\n")
    check("parse_grid: header skipped, tab + comma", rows == [("30", 105, ""), ("32", 50, ""), ("34", 0, "")] and not bad,
          (rows, bad))
    rows, bad = svc.parse_grid("30\t10\t5012345678900\n30\t5\nxx\n31\tabc")
    check("parse_grid: sku kept, dup / bad lines flagged", rows == [("30", 10, "5012345678900")] and bad == [2, 3, 4],
          (rows, bad))
    check("parse_grid: negative / huge qty refused", svc.parse_grid("30\t-1")[1] and svc.parse_grid("30\t1e12")[1])
    rows, bad = svc.parse_grid("30\t1,200\n32\t2,500\t5012345678900")
    check("parse_grid: Excel thousands comma kept whole (1,200 -> 1200, not 1 + sku 200)",
          rows == [("30", 1200, ""), ("32", 2500, "5012345678900")] and not bad, (rows, bad))
    check("parse_grid: decimals refused, never truncated", svc.parse_grid("30\t1.200")[1] == [1]
          and svc.parse_grid("30\t12.7")[1] == [1] and svc.parse_grid("30\t12.0")[0] == [("30", 12, "")])
    check("parse_grid: comma CSV without tab still works", svc.parse_grid("30,12\n32;5")[0] == [("30", 12, ""), ("32", 5, "")])
    check("parse_ratio ok", svc.parse_ratio("30:2, 32:4;34=4") == [("30", 2), ("32", 4), ("34", 4)])
    check("parse_ratio bad", svc.parse_ratio("30-2") is None and svc.parse_ratio("") is None
          and svc.parse_ratio("30:2,30:1") is None and svc.parse_ratio("30:0") is None)
    check("size order natural", sorted(["XL", "S", "34", "30", "M", "28"], key=svc.size_key) ==
          ["28", "30", "34", "S", "M", "XL"])

    # --- grid
    oid = _order(conn, "TST 900/1", 2)
    conn.commit()
    check("grid: no colour refused", svc.save_breakdown(conn, oid, "", "30\t1", admin) == (False, "gio.pack.err.color"))
    check("grid: unreadable refused", svc.save_breakdown(conn, oid, "Blue", "30 x", admin) == (False, "gio.pack.err.grid"))
    check("grid: unknown order", svc.save_breakdown(conn, 999999, "Blue", "30\t1", admin)[1] == "gio.pack.err.no_order")
    ok, _ = svc.save_breakdown(conn, oid, "Blue", "30\t105\t5012345678900\n32\t50\n36\t9", admin)
    ok2, _ = svc.save_breakdown(conn, oid, "Blue", "30\t105\t5012345678900\n32\t50", admin)   # 36 -> 0
    conn.commit()
    g = {r["size"]: r["qty"] for r in svc.grid_rows(conn, oid, "blue")}
    check("grid saved + left-out size goes to 0 (kept)", ok and ok2 and g == {"30": 105, "32": 50, "36": 0}, g)
    svc.save_breakdown(conn, oid, "BLUE", "30\t105\t5012345678900\n32\t50\n38\t0", admin)
    conn.commit()
    cols = {r["color"] for r in conn.execute("SELECT color FROM gio_pack_breakdown WHERE order_id=?", (oid,)).fetchall()}
    check("grid: colour re-typed in another case keeps one spelling", cols == {"Blue"}, cols)

    # --- plan maths
    p = svc.plan_preview(conn, oid, "Blue", "solid", 50, "")
    check("solid: 30=2 full+5, 32=1 full -> 4 cartons, 1 partial, 155 pcs",
          p["ok"] and len(p["cartons"]) == 4 and p["partial"] == 1 and p["pcs"] == 155, p)
    check("solid: ranges grouped", [(r["first"], r["last"]) for r in p["ranges"]] == [(1, 2), (3, 3), (4, 4)],
          p.get("ranges"))
    check("solid: bad ppc", svc.plan_preview(conn, oid, "Blue", "solid", None, "")["error"] == "gio.pack.err.ppc")
    check("bad mode", svc.plan_preview(conn, oid, "Blue", "mixed", 5, "")["error"] == "gio.pack.err.mode")
    check("unknown colour", svc.plan_preview(conn, oid, "Red", "solid", 5, "")["error"] == "gio.pack.err.no_grid")
    a = svc.plan_preview(conn, oid, "Blue", "assorted", None, "30:2,32:1")
    # sets = min(105//2, 50//1) = 50 -> 50 cartons of 3; leftover 30: 5 -> 2 full mixed (3) ... 5 = 3 + 2 partial
    check("assorted: 50 ratio cartons + leftovers 3 + 2(partial)",
          a["ok"] and len(a["cartons"]) == 52 and a["partial"] == 1 and a["pcs"] == 155 and not a["left"], a.get("pcs"))
    check("assorted: size not in grid", svc.plan_preview(conn, oid, "Blue", "assorted", None, "30:2,40:1")["error"]
          == "gio.pack.err.ratio_size")
    check("one piece per carton is fine", svc.plan_preview(conn, oid, "Blue", "solid", 1, "")["ok"] is True)
    keep, svc.MAX_CARTONS = svc.MAX_CARTONS, 3
    check("too many cartons refused", svc.plan_preview(conn, oid, "Blue", "solid", 1, "")["error"] == "gio.pack.err.too_many")
    svc.MAX_CARTONS = keep
    res = svc.create_plan(conn, oid, "Blue", "solid", 50, "", (60, 40, 30), admin)
    conn.commit()
    cartons = svc.order_cartons(conn, oid)
    check("create_plan -> 4 cartons", res[0] and len(cartons) == 4, res)
    check("barcode CTN-<order>-0001 sequential", [c["barcode"] for c in cartons] ==
          ["CTN-TST9001-0001", "CTN-TST9001-0002", "CTN-TST9001-0003", "CTN-TST9001-0004"], [c["barcode"] for c in cartons])
    check("nothing left to plan", svc.plan_preview(conn, oid, "Blue", "solid", 50, "")["error"] == "gio.pack.err.nothing_left")
    check("grid below planned refused", svc.save_breakdown(conn, oid, "Blue", "30\t10\n32\t50", admin)
          == (False, "gio.pack.err.below_planned"))

    # --- station rules
    c30 = cartons[0]["id"]          # 30 x 50
    c32 = cartons[3]["id"]          # 32 x 50
    ok, key, c = svc.pack_piece(conn, c30, size="30", client_uid="u1", user=admin)
    check("+1 by size -> packing", ok and c["pcs_packed"] == 1 and c["status"] == "packing", key)
    ok, key, c = svc.pack_piece(conn, c30, size="30", client_uid="u1", user=admin)
    check("same client_uid counted once", ok and key == "gio.pack.msg.dup" and svc.carton(conn, c30)["pcs_packed"] == 1)
    ok, key, _ = svc.pack_piece(conn, c30, code="30", client_uid="u2", user=admin)
    check("scan size code", ok and svc.carton(conn, c30)["pcs_packed"] == 2)
    ok, key, _ = svc.pack_piece(conn, c30, code="5012345678900", client_uid="u3", user=admin)
    check("scan SKU/EAN", ok and svc.carton(conn, c30)["pcs_packed"] == 3, key)
    ok, key, _ = svc.pack_piece(conn, c30, code="32", client_uid="u4", user=admin)
    check("wrong size refused", not ok and key == "gio.pack.err.wrong_size", key)
    ok, key, _ = svc.pack_piece(conn, c30, code="ZZZ", client_uid="u5", user=admin)
    check("unknown code refused", not ok and key == "gio.pack.err.unknown_code", key)
    ok, key, _ = svc.pack_piece(conn, c30, size="30", delta=-1, client_uid="u6", user=admin)
    check("-1 takes one out", ok and svc.carton(conn, c30)["pcs_packed"] == 2)
    ok, key, _ = svc.pack_piece(conn, c30, size="30", delta=5, client_uid="u7", user=admin)
    check("bad delta refused", not ok and key == "gio.err.bad_value")
    for n in range(48):
        svc.pack_piece(conn, c30, size="30", client_uid="f%d" % n, user=admin)
    ok, key, _ = svc.pack_piece(conn, c30, size="30", client_uid="over", user=admin)
    check("over-pack refused at 50/50", not ok and key == "gio.pack.err.over" and svc.carton(conn, c30)["pcs_packed"] == 50)
    conn.commit()
    check("event ledger = packed (50 + 1 out + 1 back)", conn.execute(
        "SELECT SUM(delta) s FROM gio_pack_events WHERE carton_id=?", (c30,)).fetchone()["s"] == 50)
    check("close: gross below net refused", svc.close_carton(conn, c30, 5, 10, "", admin)[1] == "gio.pack.err.weight")
    ok, key, c = svc.close_carton(conn, c30, 12.5, 11.0, "", admin)
    check("complete carton closes", ok and c["status"] == "closed")
    check("pack into closed refused", svc.pack_piece(conn, c30, size="30", client_uid="x1", user=admin)[1]
          == "gio.pack.err.closed")
    check("close empty refused", svc.close_carton(conn, c32, None, None, "", admin)[1] == "gio.pack.err.empty")
    for n in range(10):
        svc.pack_piece(conn, c32, size="32", client_uid="s%d" % n, user=admin)
    check("short close needs a reason", svc.close_carton(conn, c32, None, None, "", admin)[1]
          == "gio.pack.err.short_reason")
    ok, _, c = svc.close_carton(conn, c32, None, None, "Fabric shortage", admin)
    check("short close with reason", ok and c["short_reason"] == "Fabric shortage")
    check("reopen closed", svc.reopen_carton(conn, c32, admin) == (True, "gio.pack.msg.reopened")
          and svc.carton(conn, c32)["status"] == "packing")
    check("reopen packing refused", svc.reopen_carton(conn, c32, admin)[0] is False)
    svc.close_carton(conn, c32, 4, 3.5, "Fabric shortage", admin)
    conn.commit()
    check("find carton by scanned code (lower case, spaces)", svc.find_carton(conn, " ctn-tst9001-0001 ")["id"] == c30)

    # --- packing list + shipping
    pl = svc.packing_list(conn, oid)
    check("packing list: 2 ranges, 60 pcs, 2 cartons", len(pl["groups"]) == 2 and pl["total"]["pcs"] == 60
          and pl["total"]["cartons"] == 2 and pl["open"] == 2, pl["total"])
    check("packing list weights + CBM", pl["total"]["gross"] == 16.5 and pl["total"]["cbm"] == round(2 * 0.072, 3),
          pl["total"])
    x = svc.packing_list_xlsx(pl)
    check("xlsx bytes", x[:2] == b"PK" and len(x) > 1000)
    ok, key, info = svc.send_to_shipping(conn, oid, "new", admin)
    sid = info.get("shipment_id")
    lines = conn.execute("SELECT * FROM shp_cartons WHERE shipment_id=?", (sid,)).fetchall() if sid else []
    check("send to shipping: new shipment, 2 lines", ok and len(lines) == 2 and info["cartons"] == 2, (key, info))
    check("shipping line = range/size/qty", sorted((r["carton_no"], r["size"], r["qty_per_carton"], r["cartons"])
                                                   for r in lines) == [("1", "30", 50, 1), ("4", "32", 10, 1)],
          [dict(r) for r in lines])
    ok, key, _ = svc.send_to_shipping(conn, oid, "new", admin)
    check("send again -> nothing (never twice)", not ok and key == "gio.pack.err.nothing_to_ship")
    fg = {r["size"]: r["packed_qty"] for r in conn.execute(
        "SELECT size, packed_qty FROM wh_fg WHERE order_id=?", (oid,)).fetchall()}
    check("finished goods booked once per size", fg == {"30": 50, "32": 10}, fg)
    check("fg_posted flag", conn.execute("SELECT COUNT(*) c FROM gio_pack_cartons WHERE order_id=? AND fg_posted=1",
                                         (oid,)).fetchone()["c"] == 2)
    other = _order(conn, "TST-OTHER", 40)
    conn.commit()
    check("foreign shipment refused", svc.send_to_shipping(conn, other, sid, admin)[1] == "gio.pack.err.shipment"
          or svc.send_to_shipping(conn, other, sid, admin)[1] == "gio.pack.err.no_order")
    conn.execute("UPDATE shp_shipments SET status='dispatched' WHERE id=?", (sid,))
    conn.commit()
    svc.sync_shipped(conn, oid)
    conn.commit()
    check("closed -> shipped after dispatch", svc.carton(conn, c30)["status"] == "shipped")
    check("reopen shipped refused", svc.reopen_carton(conn, c30, admin)[0] is False)
    bd = svc.breakdown(conn, oid)
    row30 = next(r for r in bd["groups"][0]["rows"] if r["size"] == "30")
    check("breakdown stages: ordered/planned/packed/shipped", (row30["ordered"], row30["planned"], row30["packed"],
                                                                 row30["shipped"]) == (105, 105, 50, 50), row30)

    # --- ready board
    rb = {r["id"]: r for r in svc.ready_board(conn)}
    r = rb.get(oid)
    check("ready board: crit (ships in 2 days, 60/155 packed)", r and r["risk"] == "crit" and not r["can_ship"]
          and r["pct"] == round(100 * 60 / 155, 1), r)
    check("ready board: missing by size", r and dict(r["missing"]) == {"30": 55, "32": 40}, r and r["missing"])

    oid2 = _order(conn, "TST-DONE", 20, qty=20)
    svc.save_breakdown(conn, oid2, "Black", "M\t20", admin)
    svc.create_plan(conn, oid2, "Black", "solid", 20, "", None, admin)
    cid = svc.order_cartons(conn, oid2)[0]["id"]
    for n in range(20):
        svc.pack_piece(conn, cid, size="M", client_uid="d%d" % n, user=admin)
    svc.close_carton(conn, cid, None, None, "", admin)
    conn.commit()
    check("no final audit -> cannot ship", not {r["id"]: r for r in svc.ready_board(conn)}[oid2]["can_ship"])
    conn.execute("INSERT INTO qc_inspections (order_id, stage, verdict, inspection_date, created_by) VALUES (?,?,?,?,?)",
                 (oid2, "final", "pass", date.today().isoformat(), "test"))
    conn.commit()
    r2 = {r["id"]: r for r in svc.ready_board(conn)}[oid2]
    check("all closed + final pass + 100% -> can ship", r2["can_ship"] and r2["risk"] == "ok", r2)

    # --- void
    svc.save_breakdown(conn, oid2, "Navy", "S\t30\nM\t30", admin)
    svc.create_plan(conn, oid2, "Navy", "assorted", None, "S:1,M:1", None, admin)
    n_before = conn.execute("SELECT COUNT(*) c FROM gio_pack_cartons WHERE order_id=? AND status='planned'",
                            (oid2,)).fetchone()["c"]
    ok, key, n = svc.void_planned(conn, oid2, "Navy", admin)
    conn.commit()
    check("void unpacked planned (kept, flagged)", ok and n == n_before == 30 and conn.execute(
        "SELECT COUNT(*) c FROM gio_pack_cartons WHERE order_id=? AND status='void' AND voided_by='admin'",
        (oid2,)).fetchone()["c"] == 30)
    check("void again -> nothing", svc.void_planned(conn, oid2, "Navy", admin)[0] is False)
    check("after void the colour can be planned again", svc.plan_preview(conn, oid2, "Navy", "solid", 10, "")["ok"])

    # --- "n of N" after a void: numbers are not reused, so N is the highest live number
    svc.create_plan(conn, oid2, "Navy", "solid", 10, "", (50, 40, 30), admin)
    conn.commit()
    navy = [c for c in svc.order_cartons(conn, oid2) if c["status"] == "planned"]
    last = svc.carton(conn, navy[-1]["id"])
    check("carton n of N never reads n > N after a void (%s / %s)" % (last["carton_no"], last["of"]),
          last["carton_no"] == last["of"] == 37 and len(navy) == 6)

    # --- weights: per-carton mean of the WEIGHED cartons (an unweighed carton is not 0 kg)
    s1, s2 = navy[0]["id"], navy[1]["id"]
    for cid_, tag in ((s1, "w1"), (s2, "w2")):
        for n in range(10):
            svc.pack_piece(conn, cid_, size="S", client_uid="%s-%d" % (tag, n), user=admin)
    svc.close_carton(conn, s1, 5.0, 4.5, "", admin)
    svc.close_carton(conn, s2, None, None, "", admin)
    conn.commit()
    g = [x for x in svc.packing_list(conn, oid2)["groups"] if s1 in x["ids"]][0]
    check("packing list: range of 2, one weighed -> 5.0/4.5 per carton, 10/9 total",
          g["cartons"] == 2 and (g["gross_per"], g["net_per"], g["gross"], g["net"]) == (5.0, 4.5, 10.0, 9.0), g)
    ok, key, info = svc.send_to_shipping(conn, oid2, "new", admin)
    ln = conn.execute("SELECT * FROM shp_cartons WHERE shipment_id=? AND carton_no=?",
                      (info.get("shipment_id"), g["range"])).fetchone()
    check("shipping line carries the per-carton weight (not halved by the unweighed carton)",
          ok and ln and (ln["gross_weight"], ln["net_weight"], ln["cartons"]) == (5.0, 4.5, 2), ln and dict(ln))

    # --- assorted cartons leave finished goods when their shipment leaves
    from app.shipping import services as shp
    oid4 = _order(conn, "TST-ASSORT", 30, qty=8)
    svc.save_breakdown(conn, oid4, "Ecru", "S\t4\nM\t4", admin)
    svc.create_plan(conn, oid4, "Ecru", "assorted", None, "S:1,M:1", None, admin)
    a4 = svc.order_cartons(conn, oid4)
    for c_ in a4[:2]:
        for sz in ("S", "M"):
            svc.pack_piece(conn, c_["id"], size=sz, client_uid="a4-%d-%s" % (c_["id"], sz), user=admin)
        svc.close_carton(conn, c_["id"], None, None, "", admin)
    conn.commit()
    ok, key, info = svc.send_to_shipping(conn, oid4, "new", admin)
    sid4 = info.get("shipment_id")
    ln = conn.execute("SELECT size FROM shp_cartons WHERE shipment_id=?", (sid4,)).fetchone()
    check("assorted range goes to shipping as one line 'S:1 M:1'", ok and ln and ln["size"] == "S:1 M:1", ln and dict(ln))
    conn.commit()
    shp.update_shipment(sid4, {"status": "dispatched"}, admin)      # shipping's own FG post cannot match "S:1 M:1"
    from app.gio import pack as pack_mod
    for _ in range(2):
        pack_mod.sweep(conn)
        conn.commit()
    fg = {r["size"]: (r["packed_qty"], r["shipped_qty"]) for r in conn.execute(
        "SELECT size, packed_qty, shipped_qty FROM wh_fg WHERE order_id=?", (oid4,)).fetchall()}
    check("assorted cartons shipped out of finished goods once (sweep x2)", fg == {"S": (2, 2), "M": (2, 2)}, fg)
    check("fg_shipped flag + carton shipped", all(c_["fg_shipped"] == 1 and c_["status"] == "shipped"
                                                  for c_ in svc.order_cartons(conn, oid4)[:2]))

    # --- spreadsheet export never turns typed text into a formula
    import io as _io
    from openpyxl import load_workbook
    pl_x = svc.packing_list(conn, oid2)
    pl_x["order"] = dict(pl_x["order"], order_no="=HYPERLINK(\"http://x\",\"x\")")
    pl_x["groups"][0]["color"] = "+cmd"
    ws = load_workbook(_io.BytesIO(svc.packing_list_xlsx(pl_x))).active
    cells = [c_ for r_ in ws.iter_rows() for c_ in r_ if c_.value is not None]
    check("xlsx: no formula cells from typed text", not any(c_.data_type == "f" for c_ in cells)
          and ws["B1"].value.startswith("'="), [c_.coordinate for c_ in cells if c_.data_type == "f"])

    # --- trace
    t = svc.trace(conn, "CTN-TST9001-0001")
    check("trace carton -> order, carton, shipment, events", t and t["hit"]["kind"] == "carton" and t["shipments"]
          and t["events"], t and t["hit"]["kind"])
    b = conn.execute("SELECT bundle_no, order_id FROM mes_bundles WHERE created_by='gio-seed' LIMIT 1").fetchone()
    if b:
        t = svc.trace(conn, b["bundle_no"].lower())
        check("trace bundle -> operations with operator", t and t["hit"]["kind"] == "bundle" and t["ops"]
              and t["ops"][0].get("employee_code"), t and len(t["ops"]))
    t = svc.trace(conn, "CTN-TST9001-0001")
    check("trace carton: only the carton's own shipment", t and [s_["id"] for s_ in t["shipments"]] == [sid],
          t and [s_["id"] for s_ in t["shipments"]])
    t = svc.trace(conn, "TST 900/1")
    check("trace order no", t and t["hit"]["kind"] == "order" and t["order"]["id"] == oid)
    so = conn.execute("SELECT order_id, SUM(CASE WHEN result='rework' THEN 0 ELSE qty END) q FROM gio_scans "
                      "WHERE voided=0 AND order_id IS NOT NULL "
                      "GROUP BY order_id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
    if so:
        t = svc.trace(conn, conn.execute("SELECT order_no FROM ord_orders WHERE id=?", (so["order_id"],)).fetchone()[0])
        check("trace order: per-operation totals cover every scan (%s)" % so["q"],
              t and sum(g_["qty"] for g_ in t["op_summary"]) == so["q"], t and sum(g_["qty"] for g_ in t["op_summary"]))
    # sewn = good pieces at each line's OUTPUT op (core.output_seq), MES fallback per colour/size
    o5 = _order(conn, "TST 950/1", 30, 40)
    op5 = [conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv) VALUES (?,?,?,?)",
                        (o5, q_, "Op %d" % q_, 1.0)).lastrowid for q_ in (1, 2, 3)]
    ln5 = conn.execute("INSERT INTO production_lines (name, area, status) VALUES (?,?,?)",
                       ("Pack Test Line", "Sewing", "running")).lastrowid
    conn.execute("INSERT INTO gio_line_meta (line_id, garment_type, capture_mode, active, output_op_seq) "
                 "VALUES (?,?,?,?,?)", (ln5, "jeans", "scan", 1, 2))
    bb = {sz: conn.execute("INSERT INTO mes_bundles (bundle_no, order_id, size, color, qty) VALUES (?,?,?,?,?)",
                           ("BT-SEW-" + sz, o5, sz, "Blue", 10)).lastrowid for sz in ("30", "32")}

    def scan5(bid, op, q_, res="good"):
        conn.execute("INSERT INTO gio_scans (ts, work_date, line_id, order_id, bundle_id, op_id, qty, result) "
                     "VALUES (?,?,?,?,?,?,?,?)", ("2026-01-01 08:00:00", "2026-01-01", ln5, o5, bid, op, q_, res))
    scan5(bb["30"], op5[1], 10)
    scan5(bb["30"], op5[2], 4)                 # last op, not the line's output op
    for sz, q_ in (("30", 9), ("32", 8)):
        conn.execute("INSERT INTO mes_bundle_moves (bundle_id, from_section, to_section, qty) VALUES (?,?,?,?)",
                     (bb[sz], "sewing", "washing", q_))
    for q_, res in ((3, "rework"), (7, "good"), (3, "good")):
        scan5(bb["32"], op5[0], q_, res)       # rework comes back and is scanned again
    conn.commit()
    st5 = svc._stage_rows(conn, o5)
    check("sewn: the line's output op (seq 2), not the bulletin's last op",
          st5.get((svc._k("Blue"), "30"), {}).get("sewn") == 10, st5)
    check("sewn: a size with no output scans falls back to MES moves",
          st5.get((svc._k("Blue"), "32"), {}).get("sewn") == 8, st5)
    t = svc.trace(conn, "bt-sew-32")
    g5 = next((g_ for g_ in (t or {}).get("op_summary", []) if g_["seq"] == 1), None)
    check("trace: rework is not extra pieces (10 for a bundle of 10)", g5 and g5["qty"] == 10, g5)
    # fabric chain: wh_rolls -> cut_lay_rolls -> cut_lays -> mes_bundles (lay_id)
    rid = conn.execute("INSERT INTO wh_rolls (roll_no, material_id, supplier_lot, shade_lot, grade) VALUES (?,?,?,?,?)",
                       ("R-T1", 1, "SUP-LOT-9", "A1", "A")).lastrowid
    lay = conn.execute("INSERT INTO cut_lays (order_id, lay_no, plies) VALUES (?,?,?)", (oid, "LAY-T1", 40)).lastrowid
    conn.execute("INSERT INTO cut_lay_rolls (lay_id, roll_id, roll_no, shade_lot, meters) VALUES (?,?,?,?,?)",
                 (lay, rid, "R-T1", "A1", 80))
    conn.execute("INSERT INTO mes_bundles (bundle_no, order_id, size, color, qty, lay_id) VALUES (?,?,?,?,?,?)",
                 ("BT-TRACE-1", oid, "30", "Blue", 20, lay))
    conn.commit()
    t = svc.trace(conn, "bt-trace-1")
    check("trace bundle -> lay -> roll with supplier lot", t and t["lays"] and t["rolls"]
          and t["rolls"][0].get("supplier_lot") == "SUP-LOT-9" and "unit_cost" not in t["rolls"][0],
          t and t["rolls"])
    # piece-level QC of the Garments IO quality lane (built in parallel): read when its table exists
    check("trace without the quality lane table -> no piece rows, no error", t and t["qc_pieces"] == [])
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS gio_qc_pieces (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
            work_date TEXT NOT NULL, hour_slot TEXT NOT NULL, line_id INTEGER NOT NULL, order_id INTEGER,
            bundle_id INTEGER, stage TEXT NOT NULL, op_id INTEGER, employee_id INTEGER, inspector TEXT,
            result TEXT NOT NULL DEFAULT 'pass', client_uid TEXT, voided INTEGER DEFAULT 0, voided_by TEXT,
            voided_at TEXT);
        CREATE TABLE IF NOT EXISTS gio_qc_piece_defects (id INTEGER PRIMARY KEY AUTOINCREMENT,
            piece_id INTEGER NOT NULL, code TEXT NOT NULL, zone TEXT, severity TEXT, op_id INTEGER,
            employee_id INTEGER, qc_defect_id INTEGER, created_at TEXT);""")
    bt = conn.execute("SELECT id FROM mes_bundles WHERE bundle_no='BT-TRACE-1'").fetchone()["id"]
    pid = conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, order_id, bundle_id, stage, "
                       "result) VALUES (?,?,?,?,?,?,?,?)", ("2026-01-01 08:00:00", "2026-01-01", "08:00-09:00", 1,
                                                            oid, bt, "endline", "defect")).lastrowid
    conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code) VALUES (?,?)", (pid, "OPEN-SEAM"))
    conn.commit()
    t = svc.trace(conn, "bt-trace-1")
    check("trace bundle shows the quality lane's piece checks", t and len(t["qc_pieces"]) == 1
          and t["qc_pieces"][0]["defect"] == "OPEN-SEAM" and t["qc_pieces"][0]["when"], t and t["qc_pieces"])
    t = svc.trace(conn, "CTN-TST9001-0001")
    check("trace carton reaches the fabric roll of its bundles", t and any(r.get("roll_no") == "R-T1" for r in t["rolls"]))
    check("trace unknown -> None", svc.trace(conn, "NOPE-404") is None and svc.trace(conn, "") is None)

    # --- hub hooks
    from app.gio import pack
    from app.security import user_has_permission
    u = dict(conn.execute("SELECT * FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone())
    s = pack.search(conn, "ctn-tst9001", u)
    check("search finds cartons", any(x["name"] == "CTN-TST9001-0001" for x in s), s[:2])
    check("search finds order", any(x["url"] == "/gio/pack/order/%d" % oid for x in pack.search(conn, "TST900", u)))
    check("search short query -> []", pack.search(conn, "ct", u) == [])
    w = pack.my_work(conn, u)
    check("my_work: ship-soon order", any(i["title_i18n"] == "gio.pack.work.ship_soon" for i in w), w)
    # an order whose ship date has passed is "late", never "ships soon" with negative days
    _sd = conn.execute("SELECT ship_date FROM ord_orders WHERE id=?", (oid,)).fetchone()["ship_date"]
    conn.execute("UPDATE ord_orders SET ship_date='2020-01-01' WHERE id=?", (oid,))
    conn.commit()
    wl = [i for i in pack.my_work(conn, u) if (i.get("sub") or "").startswith("TST 900/1")]
    check("my_work: past ship date -> ship_late, not ship_soon",
          any(i["title_i18n"] == "gio.pack.work.ship_late" for i in wl)
          and not any(i["title_i18n"] == "gio.pack.work.ship_soon" for i in wl),
          (wl, [(r["order_no"], r["days"], r["pct"], r["risk"]) for r in svc.ready_board(conn)]))
    conn.execute("UPDATE ord_orders SET ship_date=? WHERE id=?", (_sd, oid))
    conn.commit()
    conn.execute("UPDATE gio_pack_cartons SET opened_at='2020-01-01 00:00:00' WHERE id=?", (c32,))
    conn.execute("UPDATE gio_pack_cartons SET status='packing' WHERE id=?", (c32,))
    conn.commit()
    check("my_work: carton open > 4h", any(i["title_i18n"] == "gio.pack.work.open" for i in pack.my_work(conn, u)))
    check("my_work only for gio_pack", pack.my_work(conn, {"role": "quality_inspector", "username": "q"}) == []
          or not user_has_permission({"role": "quality_inspector"}, "gio_pack"))
    pack.sweep(conn)
    conn.commit()
    pack.sweep(conn)
    conn.commit()
    n_open = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE 'gio:pack:open:%'").fetchone()["c"]
    n_risk = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE 'gio:pack:ship_risk:%d:%%'"
                          % oid).fetchone()["c"]
    check("sweep bells once (open carton + ship risk)", n_open >= 1 and n_risk == 1, (n_open, n_risk))
    conn.execute("UPDATE gio_pack_cartons SET status='closed' WHERE id=?", (c32,))
    conn.commit()
    conn.close()
    return oid, c30, cartons


def route_tests(app, oid, c30):
    from app.db import get_db
    conn = get_db()
    uid = conn.execute("SELECT id FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone()["id"]
    now = "2026-01-01 00:00:00"
    ids = {}
    for name, role in (("t_qc", "quality_inspector"), ("t_exp", "export_officer")):
        cur = conn.execute("INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?,?,?,?,?)",
                           (name, "x", role, 1, now))
        ids[name] = cur.lastrowid
    o3 = _order(conn, "TST-ROUTE", 10)
    conn.commit()
    conn.close()

    def client(user_id):
        c = app.test_client()
        with c.session_transaction() as sess:
            sess["uid"] = user_id
            sess["ep"] = 0
            sess["_csrf_token"] = "tok"
        return c

    c = client(uid)
    H = {"X-CSRF-Token": "tok"}
    for url in ("/gio/pack/", "/gio/pack/lists", "/gio/pack/ready", "/gio/pack/station",
                "/gio/pack/order/%d" % oid, "/gio/pack/order/%d/plan" % oid,
                "/gio/pack/order/%d/plan?go=1&color=Blue&mode=solid&ppc=10" % oid,
                "/gio/pack/order/%d/labels" % oid, "/gio/pack/order/%d/labels?layout=a4&from=1&to=2" % oid,
                "/gio/pack/order/%d/packing-list" % oid, "/gio/pack/trace", "/gio/pack/trace?code=CTN-TST9001-0001",
                "/gio/pack/trace?code=nothing-here", "/gio/pack/station?carton=%d" % c30, "/gio/pack/?q=tst",
                "/gio/pack/order/%d/plan?go=1&mode=assorted&ratio=bad" % oid, "/gio/pack/station?carton=abc"):
        r = c.get(url)
        check("GET %s 200" % url, r.status_code == 200, r.status_code)
    r = c.get("/gio/pack/order/%d/labels?carton=%d" % (oid, c30))
    check("label has QR svg + barcode", b"<svg" in r.data and b"CTN-TST9001-0001" in r.data)
    r = c.get("/gio/pack/order/%d/packing-list.xlsx" % oid)
    check("xlsx download", r.status_code == 200 and "spreadsheetml" in r.content_type and r.data[:2] == b"PK")
    check("unknown order 404", c.get("/gio/pack/order/999999").status_code == 404
          and c.get("/gio/pack/order/999999/packing-list").status_code == 404)
    r = c.get("/gio/")
    check("hub shows pack tiles", b"gio.pack.tile.station" in r.data and b"/gio/pack/station" in r.data)
    check("global search ok", c.get("/search?q=CTN-TST9001").status_code == 200)
    check("my-work ok", c.get("/my-work").status_code == 200)

    # writes
    r = c.post("/gio/pack/order/%d/grid" % o3, data={"_csrf": "tok", "color": "Stone", "grid": "S\t12\nM\t12"})
    check("grid POST redirects", r.status_code in (302, 303), r.status_code)
    r = c.post("/gio/pack/order/%d/grid" % o3, data={"_csrf": "tok", "color": "", "grid": "S\t12"})
    check("grid POST bad -> redirect (flash)", r.status_code in (302, 303))
    r = c.post("/gio/pack/order/%d/plan" % o3, data={"_csrf": "tok", "color": "Stone", "mode": "assorted",
                                                      "ratio": "S:1,M:1", "length_cm": "50", "width_cm": "40",
                                                      "height_cm": "30"})
    check("plan POST redirects to order", r.status_code in (302, 303) and "/gio/pack/order/%d" % o3 in r.location)
    r = c.post("/gio/pack/order/%d/plan" % o3, data={"_csrf": "tok", "color": "Stone", "mode": "solid", "ppc": "x"})
    check("plan POST bad -> back to plan", r.status_code in (302, 303) and "/plan" in r.location)
    from app.gio.pack import services as svc
    conn = get_db()
    ctn = svc.order_cartons(conn, o3)
    conn.close()
    check("route plan created 12 cartons with dims", len(ctn) == 12 and ctn[0]["length_cm"] == 50, len(ctn))
    r = c.get("/gio/pack/api/carton?code=" + ctn[0]["barcode"].lower())
    check("api carton by code", r.is_json and r.json["ok"] and r.json["carton"]["id"] == ctn[0]["id"])
    check("api carton unknown", c.get("/gio/pack/api/carton?code=zz").json["ok"] is False)
    j = c.post("/gio/pack/api/scan", json={"code": ctn[0]["barcode"]}, headers=H).json
    check("api scan carton label switches carton", j["ok"] and j["carton"]["id"] == ctn[0]["id"])
    j = c.post("/gio/pack/api/scan", json={"code": "S", "carton_id": ctn[0]["id"], "client_uid": "r1"}, headers=H).json
    check("api scan piece", j["ok"] and j["carton"]["pcs_packed"] == 1, j)
    j = c.post("/gio/pack/api/scan", json={"size": "M", "carton_id": ctn[0]["id"], "client_uid": "r2"}, headers=H).json
    check("api +1 button", j["ok"] and j["carton"]["complete"], j)
    j = c.post("/gio/pack/api/scan", json={"size": "M", "carton_id": ctn[0]["id"], "client_uid": "r3"}, headers=H).json
    check("api over-pack refused with key", not j["ok"] and j["error_key"] == "gio.pack.err.over" and j["text"])
    j = c.post("/gio/pack/api/scan", json={"code": "S"}, headers=H).json
    check("api piece before carton", not j["ok"] and j["error_key"] == "gio.pack.err.scan_carton_first")
    for bad in ({"carton_id": "abc", "size": "S"}, {"carton_id": ctn[0]["id"]}, [], "x",
                {"carton_id": 10 ** 12, "size": "S"}, {"carton_id": ctn[0]["id"], "size": "S", "delta": "7"}):
        r = c.post("/gio/pack/api/scan", json=bad, headers=H)
        check("api scan bad input %r -> json, no 500" % (bad,), r.status_code == 200 and r.is_json
              and "ok" in r.json, r.status_code)
    r = c.post("/gio/pack/api/scan", data="not json", headers=dict(H, **{"Content-Type": "application/json"}))
    check("api scan junk body -> json error", r.status_code == 200 and r.json["ok"] is False)
    j = c.post("/gio/pack/api/close", json={"carton_id": ctn[0]["id"], "gross_kg": "abc"}, headers=H).json
    check("api close bad weight", not j["ok"] and j["error_key"] == "gio.pack.err.weight")
    j = c.post("/gio/pack/api/close", json={"carton_id": ctn[0]["id"], "gross_kg": "1.2", "net_kg": "1"}, headers=H).json
    check("api close ok", j["ok"] and j["carton"]["status"] == "closed", j)
    j = c.post("/gio/pack/api/close", json={"carton_id": "zz"}, headers=H).json
    check("api close no carton", not j["ok"])
    r = c.post("/gio/pack/api/scan", json={"size": "S", "carton_id": ctn[1]["id"]})
    check("api without CSRF refused", r.status_code in (400, 302))
    r = c.post("/gio/pack/carton/%d/reopen" % ctn[0]["id"], data={"_csrf": "tok"})
    check("reopen (super admin) redirects", r.status_code in (302, 303))
    c.post("/gio/pack/api/close", json={"carton_id": ctn[0]["id"]}, headers=H)
    r = c.post("/gio/pack/order/%d/ship" % o3, data={"_csrf": "tok", "shipment_id": "new"})
    check("ship POST redirects", r.status_code in (302, 303))
    conn = get_db()
    sent = conn.execute("SELECT COUNT(*) c FROM gio_pack_cartons WHERE order_id=? AND shipment_id IS NOT NULL",
                        (o3,)).fetchone()["c"]
    conn.close()
    check("ship POST sent the closed carton", sent == 1, sent)
    conn = get_db()
    conn.execute("UPDATE shp_shipments SET status='dispatched' WHERE id=(SELECT shipment_id FROM gio_pack_cartons "
                 "WHERE id=?)", (ctn[0]["id"],))
    conn.commit()
    conn.close()
    r = c.get("/gio/pack/order/%d" % o3)
    r2 = c.get("/gio/pack/order/%d/packing-list" % o3)
    r3 = c.get("/gio/pack/ready")
    conn = get_db()
    st = conn.execute("SELECT status FROM gio_pack_cartons WHERE id=?", (ctn[0]["id"],)).fetchone()["status"]
    conn.close()
    check("GET pages never write: carton reads 'shipped', the row is left to the sweep",
          r.status_code == r2.status_code == r3.status_code == 200 and st == "closed"
          and b'data-i18n="gio.pack.st.shipped"' in r.data, st)
    conn = get_db()
    _sd = conn.execute("SELECT ship_date FROM ord_orders WHERE id=?", (oid,)).fetchone()["ship_date"]
    conn.execute("UPDATE ord_orders SET ship_date='2020-01-01' WHERE id=?", (oid,))
    conn.commit()
    rl = c.get("/gio/pack/ready")
    conn.execute("UPDATE ord_orders SET ship_date=? WHERE id=?", (_sd, oid))
    conn.commit()
    conn.close()
    check("ready page: a past ship date gets its own 'ship date passed' card",
          rl.status_code == 200 and b'data-i18n="gio.pack.work.ship_late"' in rl.data)
    j = c.post("/gio/pack/api/scan", json={"size": "S", "carton_id": ctn[1]["id"], "delta": "7",
                                           "client_uid": "bad-delta"}, headers=H).json
    check("api scan: unknown delta refused, not counted as +1", not j["ok"] and j["error_key"] == "gio.err.bad_value", j)
    from app.gio.pack import views as pv

    def boom(*a, **k):
        raise RuntimeError("unique index")
    keep_cp, keep_sb = pv.svc.create_plan, pv.svc.save_breakdown
    pv.svc.create_plan, pv.svc.save_breakdown = boom, boom
    try:
        r = c.post("/gio/pack/order/%d/plan" % o3, data={"_csrf": "tok", "color": "Stone", "mode": "solid", "ppc": "5"})
        r2 = c.post("/gio/pack/order/%d/grid" % o3, data={"_csrf": "tok", "color": "Stone", "grid": "S\t12"})
    finally:
        pv.svc.create_plan, pv.svc.save_breakdown = keep_cp, keep_sb
    check("plan / grid POST: a DB clash redirects with a message, never 500",
          r.status_code in (302, 303) and r2.status_code in (302, 303), (r.status_code, r2.status_code))
    r = c.post("/gio/pack/order/%d/ship" % o3, data={"_csrf": "tok", "shipment_id": "abc"})
    check("ship POST bad shipment id -> redirect", r.status_code in (302, 303))
    r = c.post("/gio/pack/order/%d/void" % o3, data={"_csrf": "tok", "color": "Stone"})
    check("void POST redirects", r.status_code in (302, 303))
    check("grid POST unknown order 404", c.post("/gio/pack/order/999999/grid",
                                                data={"_csrf": "tok", "color": "A", "grid": "S\t1"}).status_code == 404)

    # permissions
    q = client(ids["t_qc"])
    check("qc role: ready 200 (gio_view)", q.get("/gio/pack/ready").status_code == 200)
    check("qc role: trace 200", q.get("/gio/pack/trace?code=TST-ROUTE").status_code == 200)
    check("qc role: station 403", q.get("/gio/pack/station").status_code == 403)
    check("qc role: plan 403", q.get("/gio/pack/order/%d/plan" % oid).status_code == 403)
    check("qc role: grid POST 403", q.post("/gio/pack/order/%d/grid" % o3,
                                           data={"_csrf": "tok", "color": "A", "grid": "S\t1"}).status_code == 403)
    check("qc role: api scan 403", q.post("/gio/pack/api/scan", json={"code": "x"}, headers=H).status_code == 403)
    check("qc role: ship 403", q.post("/gio/pack/order/%d/ship" % o3, data={"_csrf": "tok"}).status_code == 403)
    e = client(ids["t_exp"])
    check("export officer: station 200", e.get("/gio/pack/station").status_code == 200)
    check("export officer: reopen 403 (needs gio_manage)",
          e.post("/gio/pack/carton/%d/reopen" % ctn[0]["id"], data={"_csrf": "tok"}).status_code == 403)
    anon = app.test_client()
    check("no login -> redirect", anon.get("/gio/pack/ready").status_code in (301, 302)
          and anon.get("/gio/pack/api/carton?code=x").status_code in (301, 302))


def i18n_tests():
    from app.gio.i18n_keys import I18N as CORE
    from app.gio.pack.i18n import I18N
    tdir = ROOT / "app" / "templates" / "gio" / "pack"
    used, core_used = set(), set()
    for f in tdir.glob("*.html"):
        txt = f.read_text(encoding="utf-8")
        used |= set(re.findall(r'data-i18n="(gio\.pack\.[a-z0-9_.]+)"', txt))
        core_used |= set(re.findall(r'data-i18n="(gio\.(?!pack\.)[a-z0-9_.]+)"', txt))
    for f in (ROOT / "app" / "gio" / "pack").glob("*.py"):
        txt = f.read_text(encoding="utf-8")
        used |= set(k for k in re.findall(r'"(gio\.pack\.[a-z0-9_.]+)"', txt) if not k.endswith("."))
    js = (ROOT / "app" / "static" / "js" / "gio-pack.js").read_text(encoding="utf-8")
    used |= set(k for k in re.findall(r'"(gio\.pack\.[a-z0-9_.]+)"', js) if not k.endswith("."))
    used |= {"gio.pack.st." + s for s in ("planned", "packing", "closed", "shipped", "void")}   # data-i18n="gio.pack.st.{{ status }}"
    missing = sorted(k for k in used if k not in I18N)
    check("every gio.pack key used is defined (%d keys)" % len(used), not missing, missing)
    blank = sorted(k for k, v in I18N.items() if len(v) != 3 or not all(str(x).strip() for x in v))
    check("every key has en/ar/tr", not blank, blank)
    arabic = [k for k, v in I18N.items() if not re.search(r"[؀-ۿ]", v[1]) and k not in
              ("gio.pack.pl.excel", "gio.pack.labels.a6", "gio.pack.labels.a4")]
    check("Arabic column is Arabic", not arabic, arabic[:5])
    missing_core = sorted(k for k in core_used if k not in CORE)
    check("foundation keys used exist", not missing_core, missing_core)
    unused = sorted(k for k in I18N if k not in used)
    check("no dead keys", not unused, unused)


def main():
    app = create_app()
    with app.app_context():
        oid, c30, _ = services_tests(app)
    route_tests(app, oid, c30)
    i18n_tests()
    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

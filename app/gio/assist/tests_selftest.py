# -*- coding: utf-8 -*-
"""
Garments IO · assist lane self-test: production tools (offline path), the scope
gate, the offline intent matcher in 3 languages, the AI path (OpenRouter mocked,
never the network), daily insights + the bell sweep, every route, and i18n.

Run:  python app/gio/assist/tests_selftest.py
"""
import json
import os
import re
import string
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_assist_"))
os.chdir(TMP)
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
os.environ.setdefault("TC_ADMIN_PASSWORD", "Admin@12345")

import config  # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"
config.Config.OPENROUTER_API_KEY = ""

from app import create_app  # noqa: E402

OK = []


def check(name, cond, detail=""):
    OK.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -> " + str(detail)) if detail else ""))


class FakeResp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(response=self)

    def json(self):
        return self.body


CALLS, SCRIPT = [], []


def fake_post(url, headers=None, json=None, timeout=None):      # noqa: A002
    CALLS.append(json)
    step = SCRIPT.pop(0) if SCRIPT else {"content": "ok"}
    if step.get("status"):
        return FakeResp({"error": {"message": "boom"}}, step["status"])
    msg = {"role": "assistant", "content": step.get("content", "")}
    if step.get("tool"):
        msg["tool_calls"] = [{"id": "c1", "type": "function", "function": {
            "name": step["tool"], "arguments": step.get("args", "{}")}}]
    return FakeResp({"choices": [{"message": msg}], "usage": {"total_tokens": 50}})


def seed(conn):
    """A test line (97) with 7 good days then a bad today, an order at risk, a 3-op
    bulletin with scans piling up at op 2, a repeat defect, a machine breaking down,
    an operator improving. Everything clearly test data; nothing priced."""
    from app.gio import core
    wd = date.fromisoformat(core.work_date())
    now = core.now_utc()
    lid = conn.execute("INSERT INTO production_lines (name, area, status, operators, target_output) "
                       "VALUES ('Assist Test Line 97','Sewing','running',10,300)").lastrowid
    sd = (wd + timedelta(days=5)).isoformat()
    oid = conn.execute("INSERT INTO ord_orders (order_no, buyer, style_ref, style_name, qty, ship_date, status, "
                       "created_by) VALUES ('SO-9701','Demo Buyer','TST-97','Test jean',5000,?,'in_production','test')",
                       (sd,)).lastrowid
    for k in range(1, 8):
        conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, "
                     "reject_qty, operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (lid, oid, (wd - timedelta(days=k)).isoformat(), "08:00-09:00", 30, 30, 0, 10, 20, "test", now))
    conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, target_qty, actual_qty, reject_qty, "
                 "operators, smv, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (lid, oid, wd.isoformat(), "08:00-09:00", 30, 25, 6, 10, 12, "test", now))
    conn.execute("INSERT INTO mes_downtime (line_id, work_date, reason, minutes, created_by, created_at) "
                 "VALUES (?,?,?,?,?,?)", (lid, wd.isoformat(), "machine_breakdown", 500, "test", now))
    ops = []
    for s, (nm, smv) in enumerate((("Assist op A", 0.5), ("Assist op B", 1.2), ("Assist op C", 0.6)), 1):
        ops.append(conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, created_at) "
                                "VALUES (?,?,?,?,?,?)", (oid, s, nm, smv, 1, now)).lastrowid)
    emp = conn.execute("SELECT o.employee_id, o.badge FROM gio_operators o WHERE NOT EXISTS (SELECT 1 FROM gio_scans s "
                       "WHERE s.employee_id=o.employee_id) ORDER BY o.id LIMIT 1").fetchone()
    eid, badge = emp["employee_id"], emp["badge"]
    for op, qty, res in ((ops[0], 100, "good"), (ops[1], 40, "good"), (ops[1], 4, "rework"), (ops[2], 30, "good"),
                         (ops[2], 2, "reject")):
        conn.execute("INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, op_id, employee_id, qty, "
                     "result, source, created_by, voided) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                     (now, wd.isoformat(), "08:00-09:00", lid, oid, op, eid, qty, res, "manual", "test"))
    for k, day in enumerate((wd, wd - timedelta(days=1))):
        iid = conn.execute("INSERT INTO qc_inspections (order_id, stage, lot_size, units_inspected, defective_units, "
                           "verdict, inspector, inspection_date, created_by, created_at) VALUES "
                           "(?,?,?,?,?,?,?,?,?,?)", (oid, "end_line", 500, 200, 20, "fail", "QC 01", day.isoformat(),
                                                     "test", now)).lastrowid
        conn.execute("INSERT INTO qc_defects (inspection_id, defect_type, section, qty, severity, created_at) "
                     "VALUES (?,?,?,?,?,?)", (iid, "Assist skip stitch", "sewing", 60, "major", now))
    mid = conn.execute("INSERT INTO mnt_machines (code, name, line_no, status, is_active) "
                       "VALUES ('AST-97','Test overlock','Assist Test Line 97','stopped',1)").lastrowid
    utc = datetime.now(timezone.utc)
    for k in range(5):
        conn.execute("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, status, priority, is_active, "
                     "total_downtime_min, created_at) VALUES (?,?,?,?,?,1,?,?)",
                     ("MNT-T97-%d" % k, mid, "AST-97", "repair" if k == 4 else "closed", "high", 40,
                      (utc - timedelta(days=k % 3, minutes=30 + k)).strftime("%Y-%m-%d %H:%M:%S")))
    other = conn.execute("SELECT id FROM prob_employees WHERE id<>? AND id NOT IN (SELECT employee_id FROM "
                         "ppl_piece_rate WHERE employee_id IS NOT NULL) ORDER BY id LIMIT 1", (eid,)).fetchone()["id"]
    for k in range(10):
        day = wd - timedelta(days=k)
        good = k < 7
        conn.execute("INSERT INTO ppl_piece_rate (employee_id, work_date, operation, pieces, smv, minutes_worked, "
                     "earned_minutes, efficiency_pct, incentive, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (other, day.isoformat(), "Side seam", 100, 1, 480, 470 if good else 240,
                      97.9 if good else 50, 999.99, "test", now))
    for k in range(7, 14):
        conn.execute("INSERT INTO ppl_piece_rate (employee_id, work_date, operation, pieces, smv, minutes_worked, "
                     "earned_minutes, efficiency_pct, incentive, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (other, (wd - timedelta(days=k)).isoformat(), "Side seam", 100, 1, 480, 240, 50, 999.99,
                      "test", now))
    conn.commit()
    return {"line_id": lid, "order_id": oid, "ops": ops, "badge": badge, "eid": eid, "mid": mid, "other": other}


def main():
    app = create_app()
    with app.app_context():
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        from app.gio import core, schema
        from app.gio.assist import services as svc
        from app.gio.assist.i18n import I18N
        from app.services import garamento as gm
        from app.services import garamento_tools as gt
        gm.requests.post = fake_post                          # never the network
        conn = get_db()
        schema.create_and_seed(conn)
        S = seed(conn)

        def mkuser(username, role):
            if not conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
                             "created_at) VALUES (?,?,?,?,1,'en','2026-01-01')",
                             (username, generate_password_hash("x"), "Test " + role, role))
                conn.commit()
            return dict(conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

        boss = dict(conn.execute("SELECT * FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone())
        sup = mkuser("ga_sup", "line_supervisor")         # gio_view + gio_entry, no gio_manage
        req = mkuser("ga_req", "normal_user")             # no gio_view
        tech = mkuser("ga_tech", "maintenance_technician")
        core.save_line_meta(conn, S["line_id"], {"supervisor_user": "ga_sup", "active": "1"}, "t")
        conn.commit()

        print("\n--- 1. line resolution + language ---------------------------------")
        for raw in ("97", "Line 97", "line 97", "الخط 97", "خط ٩٧", "Assist Test Line 97", "97. hat"):
            ln, err = svc.resolve_line(conn, raw)
            check("resolve_line(%r)" % raw, ln and ln["id"] == S["line_id"], err)
        ln, err = svc.resolve_line(conn, "line 555")
        check("unknown line -> not_found + known list", ln is None and err.get("not_found") and err.get("known"))
        check("detect_lang ar/en/tr", svc.detect_lang("الخط 3 عامل كام") == "ar"
              and svc.detect_lang("which line") == "en" and svc.detect_lang("Hangi hat bugün") == "tr"
              and svc.detect_lang("97", "tr") == "tr")

        print("\n--- 2. data functions ---------------------------------------------")
        d = svc.line_status(conn, S["line_id"])
        l97 = d["lines"][0] if d["lines"] else {}
        check("line_status: today's output/target/efficiency/order",
              d["today"] and l97.get("actual") == 25 and l97.get("target") == 30
              and l97.get("efficiency") == 50.0 and l97.get("order_no") == "SO-9701", l97)
        wd0 = core.work_date()
        ids = [x["id"] for x in core.lines(conn, active_only=False)]
        ro = svc.running_orders(conn, ids, wd0)
        check("running_orders (batched) == core.running_order for every line",
              all(ro.get(i) == core.running_order(conn, i, wd0) for i in ids), ro)

        class Counting:
            def __init__(self, c):
                self.c, self.n = c, 0

            def execute(self, *a):
                self.n += 1
                return self.c.execute(*a)

            def __getattr__(self, k):
                return getattr(self.c, k)
        cc = Counting(conn)
        svc.bottlenecks(cc)
        nb = cc.n
        cc.n = 0
        svc.line_status(cc)
        check("no per-line query loop: bottlenecks <= 8 and line_status <= 8 queries (%d lines)" % len(ids),
              nb <= 8 and cc.n <= 8, (nb, cc.n))
        b = svc.bottlenecks(conn)
        mine = [r for r in b["rows"] if r["line_id"] == S["line_id"]]
        check("bottlenecks: core WIP rule, 60 in front of op B (100 good at A - 40 good at B; rework not consumed)",
              mine and mine[0]["op"] == "Assist op B" and mine[0]["wip"] == 60 and mine[0]["basis"] == "scan"
              and mine[0]["kind"] == "wip" and mine[0]["alert"], mine)
        from app.gio.balance import services as bal
        bl = [x for x in bal.live(conn, [S["line_id"]])["lines"] if x["line_id"] == S["line_id"]]
        check("bottlenecks names the same op + WIP as /gio/balance/live", mine and bl and bl[0]["bottleneck"]
              and bl[0]["bottleneck"]["name"] == mine[0]["op"] and bl[0]["bottleneck"]["wip"] == mine[0]["wip"],
              (mine, bl and bl[0]["bottleneck"]))
        core.set_setting(conn, "bottleneck_wip_pcs", "500", "t")
        mine2 = [r for r in svc.bottlenecks(conn)["rows"] if r["line_id"] == S["line_id"]]
        bl2 = [x for x in bal.live(conn, [S["line_id"]])["lines"] if x["line_id"] == S["line_id"]]
        core.set_setting(conn, "bottleneck_wip_pcs", "60", "t")
        check("under the threshold: slowest op in the last hour, same as balance live", mine2 and bl2
              and mine2[0]["kind"] == "rate" and not mine2[0]["alert"] and bl2[0]["bottleneck"]
              and bl2[0]["bottleneck"]["name"] == mine2[0]["op"], (mine2, bl2 and bl2[0]["bottleneck"]))
        # merged build: the quality lane's demo seeds tally pieces; this check is about the
        # fallback, so empty them in this throwaway DB first
        for _t in ("gio_qc_piece_defects", "gio_qc_pieces"):
            try:
                conn.execute("DELETE FROM " + _t)
                conn.commit()
            except Exception:
                conn.rollback()
        q = svc.quality(conn)
        check("quality (lots fallback): DHU from today's lots, line rejects", q["basis"] == "lots"
              and q["units"] >= 200 and any(r["line_id"] == S["line_id"] and r["defects"] == 6 for r in q["lines"]), q)
        check("quality: top defect named", any(t[0] == "Assist skip stitch" for t in q["top"]), q["top"])
        # the quality lane's real piece tally (merged build): a line with no checked pieces
        # has NO DHU / RFT (was reported as DHU 0.00, RFT 0%)
        conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, result, voided) "
                     "VALUES (?,?,?,?,?,?,0)", ("2026-01-01 08:00:00", wd0, "08:00-09:00", S["line_id"] + 1000,
                                                "endline", "pass"))
        q0 = svc.quality(conn, S["line_id"])
        check("quality (pieces): a line with nothing checked has no DHU/RFT, not 0", q0["basis"] == "pieces"
              and q0["units"] == 0 and q0["dhu"] is None and q0["rft"] is None, q0)
        # two defects on one piece: 2 checked, 1 bad piece, 2 defects -> DHU 100, RFT 50, code named
        pid = conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, result, voided) "
                           "VALUES (?,?,?,?,?,?,0)", ("2026-01-01 08:10:00", wd0, "08:00-09:00", S["line_id"],
                                                      "endline", "defect")).lastrowid
        for code in ("SKIP", "OPEN"):
            conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code) VALUES (?,?)", (pid, code))
        conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, result, voided) "
                     "VALUES (?,?,?,?,?,?,0)", ("2026-01-01 08:20:00", wd0, "08:00-09:00", S["line_id"],
                                                "endline", "pass"))
        q1 = svc.quality(conn, S["line_id"])
        check("quality (pieces, real schema): units 2, defects 2, DHU 100, RFT 50, codes named",
              q1["units"] == 2 and q1["defects"] == 2 and q1["dhu"] == 100.0 and q1["rft"] == 50.0
              and {t[0] for t in q1["top"]} == {"SKIP", "OPEN"}, q1)
        conn.execute("DELETE FROM gio_qc_piece_defects")
        conn.execute("DELETE FROM gio_qc_pieces")
        conn.commit()
        md = svc.machines_down(conn)
        check("machines_down: stopped test machine with open ticket + minutes",
              any(m["code"] == "AST-97" and m["ticket_no"] == "MNT-T97-4" and m["down_min"] is not None for m in md))
        op = svc.operator_summary(conn, S["badge"].lower())
        check("operator_summary by badge: good/rework/reject/earned", op and op["good"] == 170 and op["rework"] == 4
              and op["reject"] == 2 and abs(op["earned_min"] - (100 * .5 + 40 * 1.2 + 30 * .6)) < 0.01, op)
        check("operator_summary: earned minutes from good scans only (rework is the same piece)",
              op and abs(op["earned_min"] - 116.0) < 0.01, op and op["earned_min"])
        check("operator_summary: scan DHU base = good + reject (rework not another piece)",
              op and op["quality_basis"] == "scans" and op["dhu"] == round(6 / 172 * 100, 2), op and op["dhu"])
        _src = (REPO / "app/gio/assist/services.py").read_text(encoding="utf-8")
        check("no assist scan counter treats rework as output (no <>'reject' / != 'reject')",
              "<>'reject'" not in _src and '!= "reject"' not in _src)
        from app.gio.plan.services import minutes_worked
        check("operator_summary minutes worked = the plan scorecard's shared rule",
              op and abs(op["worked_min"] - minutes_worked(op["work_date"])) <= 1, op and op["worked_min"])
        check("operator_summary: no pay in the payload", "incentive" not in json.dumps(op)
              and "999.99" not in json.dumps(op))
        check("operator_summary unknown -> None", svc.operator_summary(conn, "NOPE-000") is None)
        p = svc.order_progress(conn, "so-9701")
        check("order_progress: ordered / sewn good / days left", p and p["qty"] == 5000
              and p["sewn"] == 7 * 30 + 25 - 6 and p["days_left"] == 5, p)
        cid = conn.execute("INSERT INTO gio_pack_cartons (order_id, carton_no, barcode, status) VALUES (?,?,?,?)",
                           (S["order_id"], 1, "CTN-T97-0001", "closed")).lastrowid
        conn.execute("INSERT INTO gio_pack_carton_items (carton_id, size, qty_planned, qty_packed) VALUES (?,?,?,?)",
                     (cid, "32", 12, 12))
        conn.execute("INSERT INTO gio_pack_carton_items (carton_id, size, qty_planned, qty_packed) VALUES (?,?,?,?)",
                     (cid, "34", 12, 7))
        vid = conn.execute("INSERT INTO gio_pack_cartons (order_id, carton_no, barcode, status) VALUES (?,?,?,?)",
                           (S["order_id"], 2, "CTN-T97-0002", "void")).lastrowid
        conn.execute("INSERT INTO gio_pack_carton_items (carton_id, size, qty_planned, qty_packed) VALUES (?,?,?,?)",
                     (vid, "32", 12, 12))
        conn.commit()
        pk = svc.order_progress(conn, "so-9701")
        check("order_progress: packed = real carton items (19), void carton ignored", pk["packed"] == 19, pk)
        check("order_progress by digits only", svc.order_progress(conn, "9701")["order_id"] == S["order_id"])
        check("order_progress unknown -> None", svc.order_progress(conn, "SO-0000001") is None)
        dt = svc.downtime(conn, 7)
        check("downtime by reason over 7 days", dt["rows"] and dt["rows"][0]["reason"] == "machine_breakdown"
              and dt["total"] >= 500, dt["rows"][:2])
        check("downtime days clamped (999 -> default 7)", svc.downtime(conn, 999)["days"] == 7)

        print("\n--- 3. garamento tools: catalogue, gate, shape --------------------")
        prod = {k for k, v in gt.CATALOGUE.items() if v["area"] == "prod"}
        check("7 production tools in the catalogue", prod == {"line_status", "bottlenecks_now", "quality_today",
                                                               "machines_down", "operator_summary", "order_progress",
                                                               "downtime_reasons"}, prod)
        check("scope gate: user without gio_view gets NO production tool",
              not prod & {s["function"]["name"] for s in gt.specs(req)})
        check("scope gate: technician still gets maintenance only",
              [s["function"]["name"] for s in gt.specs(tech)] == ["maintenance_open"])
        check("supervisor (gio_view only) gets exactly the production tools",
              {s["function"]["name"] for s in gt.specs(sup)} == prod and gt.available(sup))
        check("strict schemas", all(s["function"]["parameters"]["additionalProperties"] is False
                                    for s in gt.specs(sup)))
        r = gt.run("line_status", {}, req)
        check("run(): no gio_view -> denied, no rows", not r["ok"] and r["ui"]["denied"] and "rows" not in r["ui"])
        check("validate: line too long / bad days refused",
              gt.validate("line_status", {"line": "x" * 99}) == (None, "bad_value")
              and gt.validate("downtime_reasons", {"days": 500}) == (None, "bad_value")
              and gt.validate("operator_summary", {"sql": "1"}) == (None, "unknown_arg"))
        with app.test_request_context("/"):
            r = gt.run("line_status", {"line": "97"}, sup, lang="ar")
            check("run(line_status 97): one row, Arabic sentence, source + asof",
                  r["ok"] and len(r["ui"]["rows"]) == 1 and r["ui"]["say"][0] == "gio.assist.say.line"
                  and r["ui"]["source"] == "gio.assist.src.mes" and r["ui"]["asof"].endswith("CLT"), r["ui"])
            check("model gets English columns + method + source",
                  r["model"]["columns"][0] == "Line" and r["model"]["source"] == "MES hourly board"
                  and "efficiency" in r["model"]["method"].lower())
            check("supervisor without mes_view: link goes to the hub, never a 403",
                  all(x["url"] for x in r["ui"]["links"]))
            r = gt.run("line_status", {"line": "line 555"}, sup)
            check("unknown line: filter problem for the model", not r["ok"]
                  and r["model"]["filter_problem"]["filter"] == "line")
            r = gt.run("quality_today", {"line": "97"}, sup)
            check("quality for ONE line: that line's rejects, not the factory DHU as if it were the line's",
                  r["ok"] and r["ui"]["say"][0] == "gio.assist.say.quality_line"
                  and r["ui"]["say"][1]["line"] == "Assist Test Line 97" and r["ui"]["say"][1]["defects"] == "6",
                  r["ui"].get("say"))
            real_md = svc.machines_down
            svc.machines_down = lambda _c: [{"code": "X-1", "name": "", "line_name": "L", "status": "stopped",
                                             "ticket_no": None, "down_min": None}]
            r = gt.run("machines_down", {}, sup)
            svc.machines_down = real_md
            check("machine down with no open ticket: minutes '—', not '0 min'", r["ok"]
                  and r["ui"]["say"][1]["min"] == "—", r["ui"].get("say"))
            r = gt.run("operator_summary", {}, sup)
            check("operator without code: refused (missing)", not r["ok"]
                  and r["model"]["filter_problem"]["missing"] == "code")
            for name, args in (("bottlenecks_now", {"top": 3}), ("quality_today", {}), ("machines_down", {}),
                               ("operator_summary", {"code": S["badge"]}), ("order_progress", {"order_no": "SO-9701"}),
                               ("downtime_reasons", {"days": 30})):
                r = gt.run(name, args, sup, lang="tr")
                check("run(%s) ok, rows <= 25, sentence key known" % name,
                      r["ok"] and len(r["ui"]["rows"]) <= 25 and r["ui"]["say"][0] in I18N, r.get("model"))
            blob = json.dumps([gt.run(n, a, boss) for n, a in (("operator_summary", {"code": S["badge"]}),
                                                                ("order_progress", {"order_no": "SO-9701"}))],
                              default=str)
            check("no price / cost / pay leaves a production tool",
                  "999.99" not in blob and "unit_price" not in blob and "incentive" not in blob)
            check("chips: gio_view user gets the production chip", "gio.assist.chip.lines" in gt.chips(sup)
                  and "gio.assist.chip.lines" not in gt.chips(req))
            check("scope note tells the model production is data (gio_view only)",
                  "production tools" in gt.scope_note(sup) and "production" not in gt.scope_note(req))
            check("text(): gio.assist keys resolve in 3 languages",
                  gt.text("gio.assist.col.line", "ar") == "الخط" and gt.text("gio.assist.col.line") == "Line")

            print("\n--- 4. offline intent matcher ---------------------------------")
            cases = (("الخط 97 عامل كام النهارده؟", "line_status", "ar"),
                     ("How is line 97 doing today?", "line_status", "en"),
                     ("97. hat bugün ne durumda?", "line_status", "tr"),
                     ("which line has the most defects today?", "quality_today", "en"),
                     ("أنهي خط فيه أكتر عيوب النهارده؟", "quality_today", "ar"),
                     ("Where is the bottleneck now?", "bottlenecks_now", "en"),
                     ("فين الاختناق دلوقتي؟", "bottlenecks_now", "ar"),
                     ("Which machines are down?", "machines_down", "en"),
                     ("Hangi makineler duruyor?", "machines_down", "tr"),
                     ("أنهي مكن واقف؟", "machines_down", "ar"),
                     ("Downtime reasons this week", "downtime_reasons", "en"),
                     ("أسباب التوقف الأسبوع ده", "downtime_reasons", "ar"),
                     ("Progress of order SO-9701", "order_progress", "en"),
                     ("تقدم الأوردر SO-9701", "order_progress", "ar"),
                     ("Sipariş ilerlemesi SO-9701", "order_progress", "tr"),
                     ("operator %s today" % S["badge"], "operator_summary", "en"),
                     ("How is my line doing today?", "line_status", "en"))
            for qq, want, lang in cases:
                a = svc.ask(conn, qq, sup if "my line" in qq else boss, "en")
                check("ask %r -> %s (%s)" % (qq, want, lang),
                      a["mode"] == "offline" and a.get("intent") == want and a["lang"] == lang and a["text"]
                      and not a["text"].startswith("gio.assist."), (a.get("intent"), a["lang"], a["text"][:90]))
            a = svc.ask(conn, "الخط 97 عامل كام النهارده؟", boss)
            check("Arabic answer names the line and the numbers, cites the source",
                  "Assist Test Line 97" in a["text"] and "25" in a["text"] and a["source"] == I18N["gio.assist.src.mes"][1]
                  and a["table"]["cols"][0] == "الخط" and a["links"], a)
            a = svc.ask(conn, "How is my line doing today?", sup)
            check("'my line' = the supervisor's own line", "Assist Test Line 97" in a["text"], a["text"])
            a = svc.ask(conn, "line 555 output today", boss)
            check("unknown line: says so and lists the lines", "555" in a["text"] and "Assist Test Line 97" in a["text"])
            a = svc.ask(conn, "operator NOPE-999 today", boss)
            check("unknown operator: says so", "NOPE-999" in a["text"] and a["table"] is None, a["text"])
            a = svc.ask(conn, "الخط 555 النهارده", boss)
            check("Arabic unknown line quotes the number, not an English 'line 555'",
                  '"555"' in a["text"] and "line 555" not in a["text"], a["text"])
            a = svc.ask(conn, "order progress?", boss)
            check("'order' with no number asks which order (not the generic help)",
                  a.get("intent") == "order_progress" and a["text"] == I18N["gio.assist.say.missing_order_no"][0], a)
            a = svc.ask(conn, "operator?", boss)
            check("'operator' with no code asks for the code",
                  a.get("intent") == "operator_summary" and a["text"] == I18N["gio.assist.say.missing_code"][0], a)
            a = svc.ask(conn, "running order of line 97", boss)
            check("'running order of line 97' still answers the line", a.get("intent") == "line_status", a)
            a = svc.ask(conn, "hello there", boss)
            check("no intent: help text, matched False", a["matched"] is False and "line 3" in a["text"])
            a = svc.ask(conn, "Which machines are down?", req)
            check("no gio_view: offline answer is a denial, no table", a["table"] is None
                  and a["text"] == I18N["gio.assist.say.denied"][0], a)
            a = svc.ask(conn, "x" * 5000, boss)
            check("question capped at 300 chars, no crash", a["ok"])

            print("\n--- 5. AI path (OpenRouter mocked) ----------------------------")
            config.Config.OPENROUTER_API_KEY = "test-key"
            gt._USES.clear()
            del CALLS[:]
            SCRIPT[:] = [{"tool": "line_status", "args": '{"line":"97"}'},
                         {"content": "Line 97 made 25 of 30 today."}]
            a = svc.ask(conn, "How is line 97 doing today?", sup)
            check("AI: two model calls, production tool offered", len(CALLS) == 2 and "line_status" in
                  {t["function"]["name"] for t in CALLS[0]["tools"]}, len(CALLS))
            check("AI: reply + table + source, mode ai", a["mode"] == "ai" and a["text"].startswith("Line 97")
                  and a["table"]["rows"] and a["intent"] == "line_status" and a["source"], a)
            check("AI: tool result reaches the model only as tool DATA with the source",
                  CALLS[1]["messages"][-1]["role"] == "tool" and "MES hourly board" in CALLS[1]["messages"][-1]["content"])
            check("AI: system prompt says production is platform data",
                  "production tools" in CALLS[0]["messages"][0]["content"])
            del CALLS[:]
            SCRIPT[:] = [{"status": 500}]
            a = svc.ask(conn, "Which machines are down?", sup)
            check("AI down -> offline answer instead", a["mode"] == "offline" and a["intent"] == "machines_down", a)
            del CALLS[:]
            SCRIPT[:] = [{"tool": "spend_by", "args": "{}"}, {"content": "No access."}]
            a = svc.ask(conn, "how much did we spend", sup)
            check("AI: supervisor cannot reach procurement through the model",
                  a["mode"] == "ai" and a["table"] is None and "spend_by" not in
                  {t["function"]["name"] for t in CALLS[0]["tools"]})
            config.Config.OPENROUTER_API_KEY = ""
            gt._USES.clear()

            print("\n--- 6. insights + sweep ----------------------------------------")
            ins = svc.insights(conn, boss)
            by = {c["key"]: c for c in ins["cards"]}
            check("eff_drop: test line 50% vs 100%", by.get("eff_drop", {}).get("subject") == "Assist Test Line 97"
                  and by["eff_drop"]["metrics"][0]["value"] == "50.0%" and by["eff_drop"]["severity"] == "critical",
                  by.get("eff_drop"))
            check("dhu_rise: reject rate up on the test line",
                  by.get("dhu_rise", {}).get("subject") == "Assist Test Line 97", by.get("dhu_rise"))
            check("repeat_defect: same defect 2 of 3 days",
                  by.get("repeat_defect", {}).get("subject", "").startswith("Assist skip stitch"), by.get("repeat_defect"))
            check("machine_breaks: 5 tickets this week", by.get("machine_breaks", {}).get("subject", "").startswith(
                "AST-97") and by["machine_breaks"]["metrics"][0]["value"] == "5", by.get("machine_breaks"))
            check("order_risk: SO-9701 cannot be sewn in 5 days", by.get("order_risk", {}).get("subject") == "SO-9701"
                  and by["order_risk"]["severity"] == "warning", by.get("order_risk"))
            check("op_improve: piece-rate efficiency up", "op_improve" in by
                  and by["op_improve"]["metrics"][0]["value"] == "97.9%", by.get("op_improve"))
            check("cards ranked by score, each with a link and a bell sentence",
                  [c["score"] for c in ins["cards"]] == sorted((c["score"] for c in ins["cards"]), reverse=True)
                  and all(c["url"] and c["bell"] for c in ins["cards"]))
            check("insights never carry pay", "999.99" not in json.dumps(ins, default=str))
            conn.execute("DELETE FROM notifications WHERE ext_key LIKE 'gio:assist:%'")
            conn.commit()
            n = svc.sweep(conn, force=True)
            rows = conn.execute("SELECT ext_key, target_user, title FROM notifications WHERE ext_key LIKE "
                                "'gio:assist:insight:%'").fetchall()
            owners = {r["target_user"] for r in rows}
            check("sweep: top 3 insights to each gio_manage owner", n >= 3 and len({r["ext_key"].split(":")[4]
                                                                                       for r in rows}) == 3
                  and boss["username"] in owners and "ga_sup" not in owners, (n, owners))
            check("sweep: ext_key carries the production day", all(core.work_date() in r["ext_key"] for r in rows))
            check("sweep: second run the same day adds nothing", svc.sweep(conn, force=True) == 0)
            svc._SWEEP["day"] = None
            check("hub sweep entry point never raises", __import__("app.gio.assist", fromlist=["sweep"]).sweep(conn)
                  is None)
        conn.close()

    print("\n--- 7. routes ------------------------------------------------------")

    def client(user):
        cli = app.test_client()
        with cli.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = user["id"], 0, "tok"
        return cli

    H = {"X-CSRF-Token": "tok"}
    c = client(boss)
    r = c.get("/gio/")
    check("hub shows both assist tiles", r.status_code == 200 and b"Ask the floor" in r.data
          and b"Daily insights" in r.data, r.status_code)
    r = c.get("/gio/assist/ask")
    check("ask page 200 with chips", r.status_code == 200 and b"data-ga-chip" in r.data
          and "SO-".encode() in r.data, r.status_code)
    r = c.get("/gio/assist/ask?q=" + "line 97 today")
    check("ask ?q= answers server-side (no JS)", r.status_code == 200 and b"Assist Test Line 97" in r.data
          and b"MES hourly board" in r.data)
    config.Config.OPENROUTER_API_KEY = "test-key"
    del CALLS[:]
    r = c.get("/gio/assist/ask?q=" + "line 97 today")
    check("ask ?q= (a reload) never buys a model call, still answers offline", r.status_code == 200
          and not CALLS and b"Assist Test Line 97" in r.data, len(CALLS))
    config.Config.OPENROUTER_API_KEY = ""
    from app.gio.assist import services as _svc
    real_ask = _svc.ask

    def boom(*_a, **_k):
        raise RuntimeError("db gone")
    _svc.ask = boom
    r = c.get("/gio/assist/ask?q=line+97")
    _svc.ask = real_ask
    check("ask ?q= failure -> 200 with an error line, never a 500", r.status_code == 200
          and b"gio.assist.err.failed" in r.data, r.status_code)
    r = c.get("/gio/assist/ask?q=" + "%3Cscript%3Ealert(1)%3C%2Fscript%3E")
    check("question is escaped in the page", r.status_code == 200 and b"<script>alert(1)" not in r.data)
    r = c.post("/gio/assist/ask.json", headers=H, json={"q": "Which machines are down?", "lang": "ar"})
    d = r.get_json() or {}
    check("ask.json: answer with table + source", r.status_code == 200 and d.get("ok") and d.get("table")
          and d.get("intent") == "machines_down", d)
    r = c.post("/gio/assist/ask.json", headers=H, json={"q": "   "})
    check("ask.json: empty -> 400 error_key", r.status_code == 400
          and r.get_json() == {"ok": False, "error_key": "gio.assist.err.empty"})
    r = c.post("/gio/assist/ask.json", headers=H, json={"q": "x" * 301})
    check("ask.json: too long -> 400", r.status_code == 400 and r.get_json()["error_key"] == "gio.assist.err.too_long")
    r = c.post("/gio/assist/ask.json", headers=H, json=["not", "an", "object"])
    check("ask.json: non-object JSON -> 400, no 500", r.status_code == 400)
    r = c.post("/gio/assist/ask.json", headers=H, json={"q": 12345, "lang": ["x"]})
    check("ask.json: non-string q -> 400", r.status_code == 400)
    r = c.post("/gio/assist/ask.json", headers=H, data={"q": "downtime this week"})
    check("ask.json: form body works too", r.status_code == 200 and r.get_json()["intent"] == "downtime_reasons")
    r = c.post("/gio/assist/ask.json", json={"q": "line 97"})
    check("ask.json: no CSRF token -> refused", r.status_code in (400, 403), r.status_code)
    r = c.get("/gio/assist/insights")
    check("insights page 200 with cards", r.status_code == 200 and b"ga-card" in r.data
          and b"Assist Test Line 97" in r.data, r.status_code)
    r = c.get("/gio/assist/insights.json")
    check("insights.json", r.status_code == 200 and r.get_json()["ok"] and r.get_json()["cards"])
    s = client(sup)
    check("supervisor (gio_view) opens both pages", s.get("/gio/assist/ask").status_code == 200
          and s.get("/gio/assist/insights").status_code == 200)
    for who in (req, tech):
        n = client(who)
        codes = [n.get("/gio/assist/ask").status_code,
                 n.post("/gio/assist/ask.json", headers=H, json={"q": "x"}).status_code,
                 n.get("/gio/assist/insights").status_code, n.get("/gio/assist/insights.json").status_code]
        check("no gio_view (%s): every assist route refused" % who["role"],
              all(x == 403 or (x in (301, 302) and who is req) for x in codes), codes)
    anon = app.test_client()
    check("not logged in -> login redirect", anon.get("/gio/assist/ask").status_code in (301, 302)
          and anon.get("/gio/assist/insights").status_code in (301, 302))

    print("\n--- 8. i18n --------------------------------------------------------")
    used = set()
    for tpl in (REPO / "app" / "templates" / "gio" / "assist").glob("*.html"):
        used |= set(re.findall(r'data-i18n(?:-ph)?="(gio\.assist\.[a-z0-9_.]+)"', tpl.read_text(encoding="utf-8")))
    from app.gio.assist import TILES
    from app.gio.assist.services import RULES
    for t in TILES:
        used |= {t["i18n"], t["desc_i18n"]}
    for k, _fn in RULES:
        used |= {"gio.assist.ins." + k, "gio.assist.ins.%s.hint" % k}
    used |= {"gio.assist.sev." + s for s in ("critical", "warning", "info", "ok")}
    from app.mes.constants import DOWNTIME_REASONS
    used |= {"gio.assist.reason." + r for r in DOWNTIME_REASONS}
    used |= {"gio.assist.mstat." + s for s in ("stopped", "under_maintenance", "waiting_spare", "under_testing")}
    src = (REPO / "app/gio/assist/services.py").read_text(encoding="utf-8")
    used |= {k for k in re.findall(r'"(gio\.assist\.[a-z0-9_.]+[a-z0-9])"', src)}
    missing = sorted(k for k in used if not (k in I18N and all(I18N[k])))
    check("every assist i18n key exists with en/ar/tr (%d keys)" % len(used), not missing, missing)
    bad = [k for k, v in I18N.items() if not k.startswith("gio.assist.") or len(v) != 3
           or len({frozenset(x[1] for x in string.Formatter().parse(s) if x[1]) for s in v}) != 1]
    check("keys prefixed + placeholders identical in 3 languages", not bad, bad)
    js = (REPO / "app/static/js/gio-assist.js").read_text(encoding="utf-8")
    check("JS writes server text with textContent only", "innerHTML" not in js)
    check("JS answer links: same-site paths only ('//host' refused)", r"/^\/(?![\/\\])/" in js
          and 'charAt(0) !== "/"' not in js)

    failed = [nm for nm, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

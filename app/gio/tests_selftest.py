"""
Garments IO foundation self-test (shared schema, core helpers, hub routes).

Run:  python app/gio/tests_selftest.py
"""
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gio_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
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


def main():
    app = create_app()
    with app.app_context():
        from app.db import get_db
        from app.gio import core, schema
        conn = get_db()
        schema.create_and_seed(conn)
        n1 = conn.execute("SELECT COUNT(*) c FROM gio_operators").fetchone()["c"]
        s1 = conn.execute("SELECT COUNT(*) c FROM gio_scans").fetchone()["c"]
        schema.create_and_seed(conn)
        n2 = conn.execute("SELECT COUNT(*) c FROM gio_operators").fetchone()["c"]
        s2 = conn.execute("SELECT COUNT(*) c FROM gio_scans").fetchone()["c"]
        check("schema + demo idempotent (operators %d==%d, scans %d==%d)" % (n1, n2, s1, s2),
              n1 == n2 and s1 == s2)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(mes_bundles)").fetchall()}
        check("additive columns on mes_bundles", {"lay_id", "shade_lot", "line_id"} <= cols, cols)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(qc_defects)").fetchall()}
        check("qc_defects.zone added", "zone" in cols)
        # settings round trip + type coercion
        check("setting default", core.setting(conn, "smv_deviation_pct") == 20.0)
        core.set_setting(conn, "smv_deviation_pct", "25", "t")
        core.set_setting(conn, "tv_rotate_sec", "30", "t")
        check("setting float", core.setting(conn, "smv_deviation_pct") == 25.0)
        check("setting int", core.setting(conn, "tv_rotate_sec") == 30)
        # guards
        check("as_int guards", core.as_int("12") == 12 and core.as_int("x") is None and core.as_int(-1) is None
              and core.as_int("1e9") is None)
        check("as_float rejects nan/inf", core.as_float("nan") is None and core.as_float("inf") is None)
        # one WIP rule: in front of op N = good out of N-1 minus (good + reject) at N, never negative
        ops3 = [{"id": 1}, {"id": 2}, {"id": 3}]
        w = core.wip_before(ops3, {1: (100, 100), 2: (60, 70), 3: (80, 80)})
        check("wip_before: first op None, rejects consumed, clipped at 0",
              w == {1: None, 2: 30, 3: 0}, w)
        check("op_wip: no pairs -> {}", core.op_wip(conn, []) == {})
        # per-request GET cache: the 3-query batch gives exactly what line-by-line gives
        all_ids = [r["id"] for r in conn.execute("SELECT id FROM production_lines").fetchall()]
        one_by_one = {lid: core.running_order(conn, lid) for lid in all_ids}
        with app.test_request_context("/gio/", method="GET"):
            batched = {lid: core.running_order(conn, lid) for lid in all_ids}
            v0 = core.setting(conn, "tv_rotate_sec")
            core.set_setting(conn, "tv_rotate_sec", "45", "t")
            v1 = core.setting(conn, "tv_rotate_sec")
        check("running_order batch == line by line", batched == one_by_one, (batched, one_by_one))
        check("set_setting clears the request cache", v1 == 45 and v0 != 45, (v0, v1))
        with app.test_request_context("/gio/x", method="POST"):
            core.set_setting(conn, "tv_rotate_sec", "30", "t")
            check("POST never cached", core.setting(conn, "tv_rotate_sec") == 30)
        # one day-quality rule: a day with a piece tally uses it, never tally + lots together
        qd = core.quality_by_day(conn, "2000-01-01", "2099-12-31")
        tdays = {str(r["d"])[:10] for r in conn.execute(
            "SELECT DISTINCT work_date AS d FROM gio_qc_pieces WHERE voided=0").fetchall()}
        ok = all(qd[d][0] == conn.execute("SELECT COUNT(*) c FROM gio_qc_pieces WHERE voided=0 AND work_date=?",
                                          (d,)).fetchone()["c"] for d in tdays if d in qd)
        check("quality_by_day: tally days count tally pieces only", ok and set(tdays) <= set(qd), (tdays, qd))
        # hour slot
        from datetime import datetime
        check("hour_slot 09:30 -> 09:00-10:00", core.hour_slot(datetime(2026, 1, 1, 9, 30)) == "09:00-10:00")
        check("hour_slot 20:00 -> None", core.hour_slot(datetime(2026, 1, 1, 20, 0)) is None)
        # lines + meta
        ls = core.lines(conn, active_only=False)
        check("lines listed", len(ls) >= 1, len(ls))
        lid = ls[0]["id"]
        ok, _ = core.save_line_meta(conn, lid, {"garment_type": "shirt", "capture_mode": "scan",
                                                "supervisor_user": "admin", "active": "1"}, "t")
        check("save line meta", ok and core.line(conn, lid)["garment_type"] == "shirt")
        bad = core.save_line_meta(conn, lid, {"garment_type": "boat"}, "t")
        check("bad garment rejected", bad == (False, "gio.err.bad_value"))
        check("unknown line rejected", core.save_line_meta(conn, 999999, {}, "t")[0] is False)
        check("user_lines", any(r["id"] == lid for r in core.user_lines(conn, "ADMIN")))
        # operator lookup (badge, code, arabic digits)
        op = conn.execute("SELECT o.badge, e.employee_code FROM gio_operators o JOIN prob_employees e "
                          "ON e.id=o.employee_id LIMIT 1").fetchone()
        if op:
            check("find by badge", core.find_operator(conn, op["badge"].lower()) is not None)
            check("find by employee code", core.find_operator(conn, op["employee_code"]) is not None)
        check("find unknown -> None", core.find_operator(conn, "NOPE-000") is None)
        # bell dedupe + addressed
        a = core.bell(conn, "gio:test:1", "warning", "T", "M", "/gio")
        b = core.bell(conn, "gio:test:1", "warning", "T", "M", "/gio")
        check("bell dedupe", a is True and b is False)
        core.bell_line(conn, lid, "gio:test:line", "warning", "T", "M", "/gio")
        r = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE 'gio:test:line%'").fetchone()["c"]
        check("bell_line addresses supervisor + one broadcast", r == 2, r)
        conn.commit()
        # hub strip: DHU/RFT of ONE production day (tally first, else that day's /quality lots)
        from app.routes import gio as hub
        d0 = "2020-02-02"
        check("hub quality: nothing checked -> no figure", hub._quality_today(conn, d0) == {})
        iid = conn.execute("INSERT INTO qc_inspections (stage, units_inspected, defective_units, inspection_date) "
                           "VALUES (?,?,?,?)", ("final", 100, 5, d0)).lastrowid
        conn.execute("INSERT INTO qc_defects (inspection_id, defect_type, qty) VALUES (?,?,?)", (iid, "Other", 8))
        q = hub._quality_today(conn, d0)
        check("hub quality: day's /quality lots when no tally (DHU 8, RFT 95)",
              q.get("dhu") == 8.0 and q.get("rft") == 95.0, q)
        for i, res in enumerate(("pass", "pass", "pass", "defect")):
            pid = conn.execute("INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, stage, result) "
                               "VALUES (?,?,?,?,?,?)", ("2020-02-02 08:00:00", d0, "08:00-09:00", lid, "endline",
                                                        res)).lastrowid
        for _ in range(2):
            conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code) VALUES (?,?)", (pid, "ST03"))
        q = hub._quality_today(conn, d0)
        check("hub quality: the piece tally wins (DHU 50, RFT 75)", q.get("dhu") == 50.0 and q.get("rft") == 75.0, q)
        check("hub quality: other days never leak in", hub._quality_today(conn, "2020-02-03") == {})
        # hub 'machines down' = the floor's down_now set (stop ticket with no machine counts)
        from app.gio.floor.services import down_now
        conn.execute("INSERT INTO mnt_tickets (ticket_no, status, production_stopped, is_active, machine_code, "
                     "created_at) VALUES (?,?,?,?,?,?)", ("T-HUB-1", "submitted", 1, 1, "TYPED-1", core.now_utc()))
        sm = hub._summary(conn)
        n_down = len(down_now(conn)[0])
        check("hub down = floor down_now (%s)" % n_down, sm.get("down") == n_down and n_down >= 1, sm.get("down"))
        check("hub DHU colour limit = dhu_line_alert setting",
              sm.get("dhu_limit") == core.setting(conn, "dhu_line_alert"), sm.get("dhu_limit"))
        conn.rollback()
        # setup & onboarding: readiness checklist + linking maintenance line codes
        rd = core.readiness(conn)
        check("readiness: 6 steps with bools", len(rd) == 6 and all(isinstance(x["done"], bool) for x in rd)
              and [x["key"] for x in rd] == list(core.READY_STEPS), rd)
        # the 4 yes/no probes run as one query: each must still match its own table
        rdk = {x["key"]: x["done"] for x in rd}
        has_codes = conn.execute("SELECT COUNT(*) c FROM gio_defect_codes WHERE COALESCE(active,1)=1").fetchone()["c"] > 0
        check("readiness: batched defect-codes probe matches the table", rdk["defect_codes"] == has_codes, rdk)
        conn.execute("UPDATE gio_defect_codes SET active=0")
        check("readiness: no active defect codes -> step open",
              not next(x for x in core.readiness(conn) if x["key"] == "defect_codes")["done"])
        conn.rollback()
        for code, mc in (("ZQ New 1", "ZQM-1"), ("zq  new 1", "ZQM-2"), ("ZQ-LINK", "ZQM-3")):
            conn.execute("INSERT INTO mnt_machines (code, name, type, department, line_no, status, is_active, "
                         "created_at) VALUES (?,?,?,?,?,?,?,?)", (mc, "t", "Sewing", "Sewing Q", code, "running", 1,
                                                                  core.now_utc()))
        ul = {u["code"]: u for u in core.unlinked_lines(conn)}
        check("unlinked: spellings merged, count + department",
              ul.get("ZQ New 1", {}).get("machines") == 2 and ul["ZQ New 1"]["department"] == "Sewing Q"
              and "ZQ-LINK" in ul, ul)
        check("readiness: unlinked lines -> step open with a count",
              next(x for x in core.readiness(conn) if x["key"] == "lines_linked")["n"] >= 2)
        res = core.link_lines(conn, ["zq new 1", "ZQ-LINK", "NOT-A-MACHINE-LINE"], [("ZQ-LINK", lid), ("ZQ New 1", "")], "t")
        check("link_lines: 1 added, 1 linked (link wins, unknown code ignored)", res == (1, 1), res)
        nl = conn.execute("SELECT name, area FROM production_lines WHERE name=?", ("ZQ New 1",)).fetchone()
        check("link_lines: line created as written", nl and nl["area"] == "Sewing Q", dict(nl) if nl else None)
        check("link_lines: alias saved", conn.execute("SELECT line_id FROM gio_floor_line_alias WHERE alias=?",
                                                      ("zq-link",)).fetchone()["line_id"] == lid)
        check("link_lines: nothing left, re-run adds nothing",
              not {"ZQ New 1", "ZQ-LINK"} & {u["code"] for u in core.unlinked_lines(conn)}
              and core.link_lines(conn, ["ZQ New 1"], [], "t") == (0, 0)
              and conn.execute("SELECT COUNT(*) c FROM production_lines WHERE name='NOT-A-MACHINE-LINE'").fetchone()["c"] == 0)
        conn.rollback()
        check("demo_allowed off prod", core.demo_allowed())
        os.environ["TC_ENV"] = "production"
        check("demo blocked on prod", not core.demo_allowed())
        os.environ["TC_ENV"] = "development"
        conn.close()

    # routes
    c = app.test_client()
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        uid = conn.execute("SELECT id FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone()["id"]
        conn.close()
    with c.session_transaction() as sess:
        sess["uid"] = uid
        sess["ep"] = 0
    r = c.get("/gio/")
    check("hub 200", r.status_code == 200, r.status_code)
    # empty factory (prod on day one): no checks today and no MES -> dashes, never a 500
    import app.routes.gio as _hub
    _q = _hub._quality_today
    _hub._quality_today = lambda conn, wd: {}
    try:
        r0 = c.get("/gio/")
        check("hub 200 with no quality data today", r0.status_code == 200, r0.status_code)
        r0 = c.get("/gio/api/summary.json")
        check("summary.json keeps dhu/rft keys (None)", r0.status_code == 200
              and r0.get_json().get("dhu") is None and "rft" in r0.get_json(), r0.get_data(as_text=True)[:200])
    finally:
        _hub._quality_today = _q
    # hub layout: stale MES day relabels the output card; old down tickets get a link
    _s = _hub._summary
    def _fake(conn, extra):
        d = _s(conn)
        d.update(extra)
        return d
    try:
        _hub._summary = lambda conn: _fake(conn, {"mes_date": "2000-01-01", "down_old": 3})
        h = c.get("/gio/").get_data(as_text=True)
        check("hub stale day -> 'Last production day' + date",
              "<span data-stale><span data-i18n=\"gio.kpi.last_day\"" in h and "2000-01-01" in h
              and '<span data-fresh hidden data-i18n="gio.kpi.output"' in h)
        check("hub refresh toggles the stale/fresh label", "d.mes_date !== d.work_date" in h
              and '"[data-stale]").hidden = !st' in h)
        od = h.split('id="gioDownOld"')[1][:300]
        check("hub down_old link shown", "floor/machines" in od and ">3</span>" in od and " hidden>" not in od, od)
        _hub._summary = lambda conn: _fake(conn, {"down_old": None, "mes_date": None})
        h = c.get("/gio/").get_data(as_text=True)
        check("hub fresh day -> 'Output today' shown, stale label hidden",
              "<span data-stale hidden>" in h and '<span data-fresh data-i18n="gio.kpi.output"' in h)
        check("hub down_old None -> link hidden", ' hidden>' in h.split('id="gioDownOld"')[1][:200])
        check("hub 4x2 strip + guide link", 'class="gio-kpis hub"' in h and 'href="/gio/guide"' in h)
        tiles = h.split('class="gio-tiles"')[1].split("</section>")[0]
        check("hub group leads with its primary tile", 'class="gio-tile primary"' in tiles
              and tiles.index('class="gio-tile ') == tiles.index('class="gio-tile primary"'))
        # motion layer: numbers are still rendered server-side (the count-up only animates them)
        _hub._summary = lambda conn: _fake(conn, {"output": 4321, "down_old": None, "mes_date": None})
        h = c.get("/gio/").get_data(as_text=True)
        check("hub KPI number rendered without JS", 'data-k="output">4321</div>' in h)
    finally:
        _hub._summary = _s
    check("hub has title", b"Garments IO" in r.data)
    check("gio page loads the motion layer (css + js)",
          b"css/gio-motion.css" in r.data and b"js/gio-motion.js" in r.data)
    r_home = c.get("/", follow_redirects=True)
    check("non-gio page does not load the motion layer",
          r_home.status_code == 200 and b"gio-motion" not in r_home.data, r_home.status_code)
    motion_css = (Path(__file__).resolve().parents[1] / "static" / "css" / "gio-motion.css").read_text(encoding="utf-8")
    check("gio-motion.css has a prefers-reduced-motion: reduce block",
          "@media (prefers-reduced-motion: reduce)" in motion_css)
    r = c.get("/gio/api/summary.json")
    check("summary json", r.status_code == 200 and r.is_json, r.status_code)
    r = c.get("/gio/setup")
    check("setup 200", r.status_code == 200, r.status_code)
    check("setup shows the link-lines panel", b'id="link-lines"' in r.data)
    r = c.get("/gio/guide")
    check("guide 200", r.status_code == 200 and b"gio.guide.sup.1" in r.data, r.status_code)
    with c.session_transaction() as sess:
        sess["_csrf_token"] = "tok"
    r = c.post("/gio/setup", data={"_csrf": "tok", "kind": "link_lines"})
    check("link_lines POST with nothing chosen -> back to setup", r.status_code == 302, r.status_code)
    r = c.get("/search?q=garments")
    check("search ok", r.status_code == 200)
    r = c.get("/my-work")
    check("my-work ok", r.status_code == 200, r.status_code)
    c2 = app.test_client()
    check("hub needs login", c2.get("/gio/").status_code in (301, 302))

    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

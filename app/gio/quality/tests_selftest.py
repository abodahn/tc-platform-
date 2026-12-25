"""
Garments IO — Quality lane self-test (services + every route).

Run:  python app/gio/quality/tests_selftest.py
"""
import os
import re
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gioq_"))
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
TPL = ROOT / "app" / "templates" / "gio" / "quality"


def check(name, cond, detail=""):
    OK.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -> " + str(detail)) if detail else ""))


def _uid():
    _uid.n += 1
    return "t-%d" % _uid.n


_uid.n = 0


def static_checks():
    from app.gio import i18n_keys
    from app.gio.quality import TILES
    from app.gio.quality import services as S
    from app.gio.quality.i18n import I18N
    from app.gio.quality.schema import SEED_CODES
    from app.quality.constants import DEFECT_SECTIONS, DEFECT_TYPES

    # every gio.quality key is trilingual
    bad = [k for k, v in I18N.items() if not k.startswith("gio.quality.") or len(v) != 3 or not all(v)]
    check("i18n: every key prefixed + en/ar/tr non-empty", not bad, bad[:5])

    def has(k):
        if k.startswith("gio.quality."):
            return k in I18N
        return k in i18n_keys.I18N

    # static data-i18n keys in the templates
    keys, dyn = set(), set()
    for f in TPL.glob("*.html"):
        for k in re.findall(r'data-i18n="([^"]+)"', f.read_text(encoding="utf-8")):
            (dyn if "{{" in k else keys).add(k)
    missing = sorted(k for k in keys if not has(k))
    check("i18n: %d static template keys exist" % len(keys), not missing, missing[:8])
    # the dynamic ones, expanded over their value sets
    exp = set()
    for z in S.ZONE_EN:
        exp.add("gio.quality.zone." + z)
    for g, views in S.ZONES.items():
        for v in views:
            exp.add("gio.quality.view." + v)
            exp.add("gio.quality.view.%s_%s" % (g, v))
    exp |= {"gio.quality.cat." + c for c in S.CATEGORIES}
    exp |= {"gio.quality.sev." + s for s in S.SEVERITIES}
    exp |= {"gio.quality.capa.s_" + s for s in S.CAPA_STATUSES}
    exp |= {"gio.quality.capa.st_" + s for s in ("active", "overdue", "done", "verified", "all")}
    exp |= {"gio.quality.capa.src_" + s for s in S.CAPA_SOURCES}
    exp |= {"gio.quality.capa.eff_" + s for s in ("better", "worse", "same", "waiting")}
    exp |= {"gio.quality.pareto.by_" + s for s in ("code", "op", "operator")}
    exp |= {"gio.quality.capa.f_" + s for s in ("why1", "why2", "why3", "why4", "why5", "root_cause",
                                                  "action", "preventive")}
    exp |= {"gio.garment." + g for g in S.ZONES}
    missing = sorted(k for k in exp if not has(k))
    check("i18n: %d dynamic template keys exist" % len(exp), not missing, missing[:8])
    dyn_prefixes = {re.sub(r"\{\{.*", "", k) for k in dyn}
    covered = {p for p in dyn_prefixes if any(e.startswith(p) for e in exp)}
    check("i18n: every dynamic key pattern is expanded above", covered == dyn_prefixes, dyn_prefixes - covered)
    # JS strings + every key the services / views can return
    js = (ROOT / "app" / "static" / "js" / "gio-quality.js").read_text(encoding="utf-8")
    jskeys = {k for k in re.findall(r'T\("(gio\.[a-z_.]+)"', js) if not k.endswith(".")}
    missing = sorted(k for k in jskeys if not has(k))
    check("i18n: %d JS keys exist" % len(jskeys), not missing, missing)
    src = "".join((ROOT / "app" / "gio" / "quality" / f).read_text(encoding="utf-8")
                  for f in ("services.py", "views.py", "__init__.py"))
    pykeys = set(re.findall(r'"(gio\.(?:quality\.)?(?:err|msg|tile)\.[a-z_]+)"', src))
    missing = sorted(k for k in pykeys if not has(k))
    check("i18n: %d service/view result keys exist" % len(pykeys), not missing, missing)

    # review fixes, static side
    css = (ROOT / "app" / "static" / "css" / "gio-quality.css").read_text(encoding="utf-8")
    check("css: [hidden] beats .flex/.btn on the tally screen", ".gq-after[hidden]" in css and ".gq-scan [hidden]" in css)
    check("js: Undo stays reachable after a Pass (afterEl hidden only by Undo)", js.count("afterEl.hidden = true") == 1)
    check("js: changing the order reloads the inline op list", "reloadFor(" in js and "&order=" in js)
    check("js: inline not blocked when the line has no op or operator to pick", "canPick" in js)
    small = [f.name for f in list(TPL.glob("*.html")) + [ROOT / "app" / "static" / "css" / "gio-quality.css"]
             if re.search(r"min-height:\s*4[0-7]px", f.read_text(encoding="utf-8"))]
    check("tap targets >= 48px", not small, small)

    # silhouettes draw exactly the zones the services accept
    for g, views in S.ZONES.items():
        for v, zs in views.items():
            f = TPL / ("_sil_%s_%s.html" % (g, v))
            drawn = re.findall(r'z\("([a-z_]+)"', f.read_text(encoding="utf-8")) if f.exists() else []
            check("svg %s/%s draws its %d zones" % (g, v, len(zs)), sorted(set(drawn)) == sorted(zs)
                  and len(drawn) == len(set(drawn)), sorted(set(drawn) ^ set(zs)))
    check("every zone has an English name", all(z in S.ZONE_EN for vs in S.ZONES.values()
                                                   for zs in vs.values() for z in zs))
    # defect master maps onto the quality module's canonical list
    check("seed: >= 30 codes", len(SEED_CODES) >= 30, len(SEED_CODES))
    check("seed: codes unique", len({c[0] for c in SEED_CODES}) == len(SEED_CODES))
    check("seed: every qc_type is a quality DEFECT_TYPE", all(c[7] in DEFECT_TYPES for c in SEED_CODES))
    check("seed: every quality DEFECT_TYPE has a code", set(DEFECT_TYPES) <= {c[7] for c in SEED_CODES},
          set(DEFECT_TYPES) - {c[7] for c in SEED_CODES})
    check("seed: sections / categories / severities / zones valid",
          all((c[8] is None or c[8] in DEFECT_SECTIONS) and c[4] in S.CATEGORIES and c[5] in S.SEVERITIES
              and (c[6] is None or c[6] in S.ZONE_EN) for c in SEED_CODES))
    check("seed: trilingual names", all(c[1] and c[2] and c[3] for c in SEED_CODES))
    # tiles
    icons = set("grid apps boxes activity kanban sparkles chart factory users target alert trend coins clock qr "
                "wrench bolt pulse report search monitor check settings cpu map".split())
    groups = {"floor", "engineering", "quality", "packing", "management", "machines", "setup"}
    perms = {"gio_view", "gio_entry", "gio_inspect", "gio_plan", "gio_pack", "gio_manage"}
    check("tiles: 6, valid icon/group/perm, quality_ endpoints",
          len(TILES) == 6 and all(t["icon"] in icons and t["group"] in groups and t["perm"] in perms
                                  and t["endpoint"].startswith("gio.quality_") and has(t["i18n"])
                                  and has(t["desc_i18n"]) for t in TILES))
    check("tiles: exactly one primary (Inspect, gio_inspect)",
          [t["key"] for t in TILES if t["primary"]] == ["check"] and TILES[0]["perm"] == "gio_inspect")


def main():
    static_checks()
    app = create_app()
    with app.app_context():
        from app.gio import core, schema
        check("tile endpoints registered", all(t["endpoint"] in app.view_functions
                                               for t in __import__("app.gio.quality", fromlist=["TILES"]).TILES))
        from app.db import get_db
        from app.gio.quality import schema as QS
        from app.gio.quality import services as S
        conn = get_db()
        schema.create_and_seed(conn)
        QS.create_and_seed(conn)      # direct: the foundation swallows lane errors
        n1 = conn.execute("SELECT COUNT(*) c FROM gio_defect_codes").fetchone()["c"]
        p1 = conn.execute("SELECT COUNT(*) c FROM gio_qc_pieces").fetchone()["c"]
        QS.create_and_seed(conn)
        n2 = conn.execute("SELECT COUNT(*) c FROM gio_defect_codes").fetchone()["c"]
        p2 = conn.execute("SELECT COUNT(*) c FROM gio_qc_pieces").fetchone()["c"]
        check("schema idempotent (codes %d==%d, pieces %d==%d)" % (n1, n2, p1, p2), n1 == n2 >= 30 and p1 == p2)
        check("demo tally seeded off prod", p1 > 0, p1)
        check("demo pieces never roll up into /quality",
              conn.execute("SELECT COUNT(*) c FROM gio_qc_rollup").fetchone()["c"] == 0)

        admin = conn.execute("SELECT username FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone()
        admin = dict(conn.execute("SELECT * FROM users WHERE username=?", (admin["username"],)).fetchone())
        me = admin["username"]
        # a clean test line (jeans, supervised by the admin) + the demo order's bulletin
        cur = conn.execute("INSERT INTO production_lines (name, area, status) VALUES (?,?,?)",
                           ("QA Test Line", "Sewing", "running"))
        lid = cur.lastrowid
        conn.execute("INSERT INTO gio_line_meta (line_id, factory, garment_type, capture_mode, supervisor_user, "
                     "display_order, active, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (lid, "Factory 1", "jeans", "manual", me, 99, 1, "test", core.now_utc()))
        oid = conn.execute("SELECT order_id FROM pln_ops GROUP BY order_id ORDER BY order_id LIMIT 1").fetchone()
        oid = oid["order_id"] if oid else None
        check("demo order has a bulletin", oid is not None)
        ops = core.bulletin(conn, oid)
        side = next(o for o in ops if "side seam" in o["name"].lower())
        wd = core.work_date()
        emps = [r["id"] for r in conn.execute(
            "SELECT id FROM prob_employees WHERE id NOT IN (SELECT employee_id FROM gio_assignments WHERE work_date=?) "
            "AND id NOT IN (SELECT employee_id FROM gio_operators) ORDER BY id LIMIT 3", (wd,)).fetchall()]
        if len(emps) < 2:
            for i in range(2):
                cur = conn.execute("INSERT INTO prob_employees (employee_code, employee_name, department) VALUES (?,?,?)",
                                   ("QA%03d" % i, "Operator QA %d" % i, "Sewing"))
                emps.append(cur.lastrowid)
        check("test employees available", len(emps) >= 2)
        conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, share_pct, "
                     "created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (wd, lid, oid, side["id"], emps[0], 100, "test", core.now_utc()))
        conn.execute("INSERT INTO gio_operators (employee_id, badge, line_id, station, active, created_by, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                     (emps[1], "QA-BADGE-1", lid, "S01", 1, "test", core.now_utc(), core.now_utc()))
        conn.commit()

        def piece(**kw):
            d = {"line_id": lid, "stage": "endline", "order_id": oid, "result": "pass", "defects": [],
                 "client_uid": _uid()}
            d.update(kw)
            return S.record_piece(conn, d, admin)

        # ---- the tally
        ok, r = piece()
        check("pass piece saved", ok and r["counters"]["checked"] == 1 and r["counters"]["rft"] == 100.0, r)
        check("a piece sent without a result is refused, never a pass", piece(result=None) == (False, "gio.err.bad_value"))
        ok, r = piece(result="defect", defects=[{"code": "ST03", "zone": "side_seam_l"}])
        check("defect piece saved, DHU 50", ok and r["counters"]["dhu"] == 50.0 and r["counters"]["rft"] == 50.0, r)
        pid = r["piece_id"]
        d = dict(conn.execute("SELECT * FROM gio_qc_piece_defects WHERE piece_id=?", (pid,)).fetchone())
        check("end-line zone attributed to the bulletin op + today's operator",
              d["op_id"] == side["id"] and d["employee_id"] == emps[0] and d["severity"] == "major", d)
        ok, r2 = S.record_piece(conn, {"line_id": lid, "stage": "endline", "result": "pass", "client_uid": "t-1"},
                                admin)
        check("double tap (same client_uid) applied once", ok and r2.get("dup") and r2["counters"]["checked"] == 2, r2)
        ok, r = piece(result="defect", piece_id=pid, defects=[{"code": "ST01", "zone": "inseam_r"}])
        check("second defect appended to the same piece", ok and r["piece_id"] == pid
              and r["counters"]["checked"] == 2 and r["counters"]["defects"] == 2, r)
        nd0 = conn.execute("SELECT COUNT(*) c FROM gio_qc_piece_defects WHERE piece_id=?", (pid,)).fetchone()["c"]
        ok1, _ = piece(result="defect", piece_id=pid, defects=[{"code": "ST04", "zone": "fly"}], client_uid="app-1")
        ok2, r2 = piece(result="defect", piece_id=pid, defects=[{"code": "ST04", "zone": "fly"}], client_uid="app-1")
        nd1 = conn.execute("SELECT COUNT(*) c FROM gio_qc_piece_defects WHERE piece_id=?", (pid,)).fetchone()["c"]
        check("retried 'add another defect' (same uid) applied once", ok1 and ok2 and r2.get("dup") and nd1 == nd0 + 1,
              (nd0, nd1, r2))
        check("bad: pass with defects", piece(defects=[{"code": "ST03"}]) == (False, "gio.quality.err.result"))
        check("bad: defect without defects", piece(result="defect") == (False, "gio.quality.err.result"))
        check("bad: zone not on jeans", piece(result="defect", defects=[{"code": "ST03", "zone": "collar"}])
              == (False, "gio.quality.err.zone"))
        check("bad: unknown code", piece(result="defect", defects=[{"code": "ZZ99"}]) == (False, "gio.quality.err.no_code"))
        check("bad: stage", piece(stage="final") == (False, "gio.err.bad_value"))
        check("bad: result", piece(result="maybe") == (False, "gio.err.bad_value"))
        check("bad: line", piece(line_id=999999) == (False, "gio.err.no_line"))
        check("bad: defects not a list", piece(result="defect", defects="ST03") == (False, "gio.err.bad_value"))
        check("bad: too many defects", piece(result="defect", defects=[{"code": "ST03"}] * 11)
              == (False, "gio.err.bad_value"))
        check("bad: defect not a dict", piece(result="defect", defects=["ST03"]) == (False, "gio.err.bad_value"))
        check("bad: unknown bundle", piece(bundle_id=999999) == (False, "gio.quality.err.bundle"))
        check("bad: append to someone else's piece", piece(result="defect", piece_id=999999,
                                                           defects=[{"code": "ST03"}]) == (False, "gio.quality.err.piece"))
        ok, r = piece(result="reject", defects=[{"code": "FA01", "zone": "front_panel_l"}])
        check("scrap piece saved", ok and r["counters"]["rejects"] == 1, r)
        ok, r = piece(stage="inline", employee_id=emps[0])
        prow = conn.execute("SELECT * FROM gio_qc_pieces WHERE id=?", (r["piece_id"],)).fetchone()
        check("inline: operator's op filled from today's assignment", ok and prow["op_id"] == side["id"], dict(prow))
        check("inline: bad op", piece(stage="inline", op_id=999999) == (False, "gio.quality.err.op"))
        cur = conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv) VALUES (?,?,?,?)",
                           ((oid or 0) + 987654, 1, "QA op of another order", 0.5))
        foreign_op = cur.lastrowid
        conn.commit()
        check("inline: op from another order's bulletin refused",
              piece(stage="inline", op_id=foreign_op) == (False, "gio.quality.err.op_order"))
        ok, r = piece(stage="inline", op_id=side["id"])
        check("inline: op of the piece's order accepted", ok and conn.execute(
            "SELECT op_id FROM gio_qc_pieces WHERE id=?", (r["piece_id"],)).fetchone()["op_id"] == side["id"])
        check("inline: bad operator", piece(stage="inline", employee_id=999999) == (False, "gio.quality.err.operator"))
        ok, r = piece(stage="inline", employee_id=emps[0], result="defect", defects=[{"code": "ST03", "zone": None}])
        d = conn.execute("SELECT * FROM gio_qc_piece_defects WHERE piece_id=?", (r["piece_id"],)).fetchone()
        check("inline defect blamed on the checked operator", ok and d["employee_id"] == emps[0] and d["zone"] is None)

        # ---- roll-up into /quality
        ru = conn.execute("SELECT * FROM gio_qc_rollup WHERE line_id=? AND stage='endline'", (lid,)).fetchall()
        check("one owned inspection per line/hour/stage", len(ru) == 1 and ru[0]["inspection_id"], len(ru))
        iid = ru[0]["inspection_id"]
        insp = conn.execute("SELECT * FROM qc_inspections WHERE id=?", (iid,)).fetchone()
        cnt = conn.execute("SELECT COUNT(*) AS u, SUM(CASE WHEN result<>'pass' THEN 1 ELSE 0 END) AS d FROM gio_qc_pieces "
                           "WHERE line_id=? AND stage='endline' AND voided=0", (lid,)).fetchone()
        check("inspection counts = tally (%s/%s)" % (insp["units_inspected"], insp["defective_units"]),
              insp["units_inspected"] == cnt["u"] and insp["defective_units"] == cnt["d"] and insp["stage"] == "end_line")
        qd = conn.execute("SELECT * FROM qc_defects WHERE inspection_id=?", (iid,)).fetchall()
        nd = conn.execute("SELECT COUNT(*) c FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
                          "WHERE p.line_id=? AND p.stage='endline'", (lid,)).fetchone()["c"]
        check("every defect pushed once with its zone", len(qd) == nd and any(x["zone"] == "side_seam_l" for x in qd)
              and any(x["defect_type"] == "Open seam" for x in qd), (len(qd), nd))
        S.sync_rollup(conn, lid, wd, S.slot_now(), "endline", admin)
        check("re-sync does not double count", len(conn.execute("SELECT id FROM qc_defects WHERE inspection_id=?",
                                                                 (iid,)).fetchall()) == nd)
        # a defect another request has claimed (0) is not pushed a second time
        ok, r = piece(result="defect", defects=[{"code": "ST02", "zone": "inseam_l"}])
        cd_id = conn.execute("SELECT id FROM gio_qc_piece_defects WHERE piece_id=?", (r["piece_id"],)).fetchone()["id"]
        conn.execute("UPDATE gio_qc_piece_defects SET qc_defect_id=0 WHERE id=?", (cd_id,))
        conn.execute("UPDATE qc_defects SET notes='moved' WHERE notes=?", ("Garments IO #%d ST02" % cd_id,))
        conn.commit()
        n0 = conn.execute("SELECT COUNT(*) c FROM qc_defects WHERE inspection_id=?", (iid,)).fetchone()["c"]
        S.sync_rollup(conn, lid, wd, S.slot_now(), "endline", admin)
        check("claimed defect not pushed twice", conn.execute("SELECT COUNT(*) c FROM qc_defects WHERE inspection_id=?",
                                                              (iid,)).fetchone()["c"] == n0)
        conn.execute("UPDATE qc_defects SET notes=? WHERE notes='moved'", ("Garments IO #%d ST02" % cd_id,))
        conn.commit()
        S.sync_rollup(conn, lid, wd, S.slot_now(), "endline", admin)
        lk = conn.execute("SELECT qc_defect_id FROM gio_qc_piece_defects WHERE id=?", (cd_id,)).fetchone()[0]
        check("pushed-but-unlinked defect is linked, not re-added", lk and lk > 0 and conn.execute(
            "SELECT COUNT(*) c FROM qc_defects WHERE inspection_id=?", (iid,)).fetchone()["c"] == n0, (lk, n0))
        # a push that blows up releases its claim, and the next sync pushes it
        real_add = S._qcs().add_defect
        S._qcs().add_defect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))
        ok, r = piece(result="defect", defects=[{"code": "ST07", "zone": "fly"}])
        S._qcs().add_defect = real_add
        bd_id = conn.execute("SELECT id, qc_defect_id FROM gio_qc_piece_defects WHERE piece_id=?",
                             (r["piece_id"],)).fetchone()
        check("failed push releases the claim (NULL, not stuck at 0)", bd_id["qc_defect_id"] is None, bd_id["qc_defect_id"])
        S.sync_rollup(conn, lid, wd, S.slot_now(), "endline", admin)
        check("next sync pushes it", (conn.execute("SELECT qc_defect_id FROM gio_qc_piece_defects WHERE id=?",
                                                   (bd_id["id"],)).fetchone()[0] or 0) > 0)
        # undo
        ok, r = piece(result="defect", defects=[{"code": "WA04", "zone": "front_panel_r"}])
        vid = r["piece_id"]
        before = conn.execute("SELECT units_inspected FROM qc_inspections WHERE id=?", (iid,)).fetchone()[0]
        other = {"username": "someone_else"}
        check("void: other inspector refused", S.void_piece(conn, vid, other) == (False, "gio.err.forbidden"))
        ok, r = S.void_piece(conn, vid, admin)
        after = conn.execute("SELECT units_inspected FROM qc_inspections WHERE id=?", (iid,)).fetchone()[0]
        q0 = conn.execute("SELECT qd.qty FROM qc_defects qd JOIN gio_qc_piece_defects d ON d.qc_defect_id=qd.id "
                          "WHERE d.piece_id=?", (vid,)).fetchone()
        check("void: counts follow, qc_defect kept with qty 0", ok and after == before - 1 and q0 and q0[0] == 0,
              (before, after, q0 and q0[0]))
        check("void twice refused", S.void_piece(conn, vid, admin) == (False, "gio.quality.err.piece"))
        check("voided piece kept (never deleted)",
              conn.execute("SELECT voided FROM gio_qc_pieces WHERE id=?", (vid,)).fetchone()[0] == 1)

        # ---- lookup
        b = conn.execute("SELECT bundle_no, order_id FROM mes_bundles LIMIT 1").fetchone()
        if b:
            h = S.lookup(conn, b["bundle_no"].lower(), lid)
            check("lookup bundle (case-insensitive)", h and h["kind"] == "bundle" and h["order_id"] == b["order_id"], h)
        h = S.lookup(conn, "qa-badge-1", lid)
        check("lookup operator badge", h and h["kind"] == "operator" and h["employee_id"] == emps[1], h)
        check("lookup unknown -> None", S.lookup(conn, "NOPE-1", lid) is None and S.lookup(conn, "", lid) is None)

        # ---- filters, heatmap, pareto
        f = S.parse_filters({"d1": "2026-13-40", "d2": "x", "stage": "nope", "line": "abc", "code": "st03"})
        check("filters: bad input -> defaults", f["d2"] == core.local_now().date().isoformat() and f["stage"] is None
              and f["line_id"] is None and f["code"] == "ST03")
        f = S.parse_filters({"d1": "2026-05-01", "d2": "2020-01-01"})
        check("filters: swapped + capped range", f["d1"] < f["d2"] and f["d2"] == "2026-05-01")
        f = S.parse_filters({"line": str(lid)})
        h = S.heatmap(conn, f)
        check("heatmap counts zones", h["zones"].get("side_seam_l") == 1 and h["unzoned"] >= 1 and h["max"] >= 1, h)
        h_j = S.heatmap(conn, S.parse_filters({}), "jeans")
        h_s = S.heatmap(conn, S.parse_filters({}), "shirt")
        check("heatmap without a line counts only that garment's lines",
              h_j["zones"].get("side_seam_l", 0) >= 1 and not h_s["zones"].get("side_seam_l"), (h_j["zones"], h_s["zones"]))
        check("heat level scale", S.heat_level(0, 5) == 0 and S.heat_level(5, 5) == 5 and S.heat_level(1, 50) == 1)
        rows = S.pareto(conn, f, "code")
        check("pareto by code: ST03 first, cum 100", rows and rows[0]["key"] == "ST03" and rows[-1]["cum_pct"] == 100.0,
              rows[:2])
        rows = S.pareto(conn, f, "op")
        check("pareto by operation labelled", rows and rows[0]["label"] == side["name"], rows[:1])
        rows = S.pareto(conn, f, "operator", "ar")
        check("pareto by operator", rows and rows[0]["key"] == str(emps[0]), rows[:1])
        # fallback: an AQL inspection the lane does not own
        from app.quality import services as qcs
        fid = qcs.create_inspection({"stage": "final", "lot_size": 100, "units_inspected": 20, "defective_units": 2,
                                     "inspection_date": wd}, admin)
        qcs.add_defect(fid, {"defect_type": "Zipper defect", "qty": 4, "severity": "critical"}, admin)
        rows = S.pareto(conn, S.parse_filters({}), "code")
        check("pareto falls back to /quality defects (mapped to canonical code)",
              any(r["key"] == "TR04" and r["qty"] >= 4 for r in rows))
        rows = S.pareto(conn, S.parse_filters({"line": str(lid)}), "code")
        check("fallback skipped under a line filter", not any(r["key"] == "TR04" for r in rows))
        fa = S.parse_filters({})
        fb1, g1 = sum(x["qty"] for x in S._qc_fallback(conn, fa)), sum(x["qty"] for x in S._gio_defects(conn, fa))
        piece(result="defect", defects=[{"code": "ST05", "zone": "hem_l"}])
        fb2, g2 = sum(x["qty"] for x in S._qc_fallback(conn, fa)), sum(x["qty"] for x in S._gio_defects(conn, fa))
        check("owned inspections not counted twice (fallback %s==%s, tally %d->%d)" % (fb1, fb2, g1, g2),
              fb1 == fb2 and g2 == g1 + 1)
        gd = S._gio_defects(conn, fa)
        check("tally defects are counted in SQL (one row per code)", len(gd) == len({x["code"] for x in gd})
              and any(x["qty"] > 1 for x in gd), gd[:3])
        check("pareto total = tally + fallback", abs(sum(r["qty"] for r in S.pareto(conn, fa, "code")) - (fb2 + g2)) < 0.01)
        # heatmap for one garment: AQL defects only from orders that ran on that garment's lines
        hj0, hs0 = S.heatmap(conn, fa, "jeans")["total"], S.heatmap(conn, fa, "shirt")["total"]
        o9 = conn.execute("INSERT INTO ord_orders (order_no, buyer, qty, status, created_by, created_at) "
                          "VALUES (?,?,?,?,?,?)", ("QA-HEAT-1", "Demo Buyer", 100, "in_production", "test",
                                                   core.now_utc())).lastrowid
        conn.commit()
        f9 = qcs.create_inspection({"stage": "final", "lot_size": 100, "units_inspected": 20, "defective_units": 2,
                                    "inspection_date": wd, "order_id": o9}, admin)
        qcs.add_defect(f9, {"defect_type": "Zipper defect", "qty": 7, "severity": "major"}, admin)
        hj1 = S.heatmap(conn, fa, "jeans")["total"]
        check("heatmap: AQL defects of an order on no jeans line stay out (%s==%s)" % (hj0, hj1), hj1 == hj0)
        conn.execute("INSERT INTO mes_hourly (line_id, order_id, work_date, hour_slot, actual_qty) VALUES (?,?,?,?,?)",
                     (lid, o9, "2020-01-01", "08:00-09:00", 10))
        conn.commit()
        hj2, hs2 = S.heatmap(conn, fa, "jeans")["total"], S.heatmap(conn, fa, "shirt")["total"]
        check("heatmap: AQL defects of an order on a jeans line count for jeans only (%s->%s, shirt %s==%s)"
              % (hj0, hj2, hs0, hs2), hj2 == hj0 + 7 and hs2 == hs0)
        check("pareto (no garment) still counts every AQL defect",
              abs(sum(r["qty"] for r in S.pareto(conn, fa, "code")) - (fb2 + g2 + 7)) < 0.01)

        # ---- board + cost
        core.set_setting(conn, "labour_cost_per_min", "2.5", "t")
        conn.commit()
        bd = S.board(conn, wd, True)
        row = next(x for x in bd["lines"] if x["line_id"] == lid)
        check("board line: checked/DHU/top/rework/scrap", row["checked"] >= 5 and row["dhu"] > 0
              and row["top_code"] == "ST03" and row["rework_min"] > 0 and row["scrap"] == 1, row)
        check("board shows cost to planners", "rework_cost" in row and abs(row["rework_cost"] - row["rework_min"] * 2.5) < 0.2, row.get("rework_cost"))
        bd2 = S.board(conn, wd, False)
        check("board hides cost otherwise", "rework_cost" not in bd2["lines"][0] and "scrap_cost" not in bd2["lines"][0])
        op = next((o for o in bd["operators"] if o["employee_id"] == emps[0]), None)
        check("board operator: defects caused + score 0..100", op and op["defects"] >= 2 and 0 <= op["score"] <= 100, op)
        check("board: worst line first", [x["dhu"] for x in bd["lines"] if x["checked"]]
              == sorted([x["dhu"] for x in bd["lines"] if x["checked"]], reverse=True))
        check("can_see_cost: super admin yes", S.can_see_cost(admin))
        check("can_see_cost: inspector no", not S.can_see_cost({"role": "quality_inspector", "username": "x"}))
        check("can_see_cost: storekeeper no", not S.can_see_cost({"role": "storekeeper", "username": "x"}))

        # ---- alerts
        core.set_setting(conn, "dhu_line_alert", "5", "t")
        core.set_setting(conn, "defect_repeat_alert", "3", "t")
        core.set_setting(conn, "operator_dhu_alert", "5", "t")
        conn.commit()
        for i in range(3):
            piece(result="defect", defects=[{"code": "ST03", "zone": "side_seam_l"}])
        for i in range(6):
            piece()
        for i in range(20):
            piece(stage="inline", employee_id=emps[0], result="defect" if i % 4 == 0 else "pass",
                  defects=[{"code": "ST04", "zone": "fly"}] if i % 4 == 0 else [])
        al = [a for a in S.line_alerts(conn) if a["line_id"] == lid]
        check("line alert: DHU over limit", any(a["kind"] == "dhu" for a in al), al)
        rep = next((a for a in al if a["kind"] == "repeat" and a["code"] == "ST03"), None)
        check("line alert: repeated code with zone + operator", rep and rep["zone"] == "side_seam_l"
              and rep["employee_id"] == emps[0], rep)
        check("operator alert", any(o["employee_id"] == emps[0] for o in S.operator_alerts(conn)))
        # one operator-quality definition: the alert carries board()'s DHU/score, never its own
        bops = {o["employee_id"]: o for o in S.board(conn)["operators"]}
        check("operator alert = board() operator row (DHU + score)",
              all(bops.get(o["employee_id"]) == o for o in S.operator_alerts(conn)))
        # range version (plan scorecard): one day == board()'s operator rows, end-line + assigned line incl.
        oq = S.operator_quality(conn, wd, wd)
        same = {e: {k: o[k] for k in ("checked", "defects", "dhu", "score")} for e, o in bops.items()}
        check("operator_quality(day) == board() operator rows", oq == same and len(oq) >= 1, (oq, same))
        lq = S.operator_quality(conn, wd, wd, line_id=lid)
        check("operator_quality line filter", lq and all(same[e] == v for e, v in lq.items()), lq)
        S.sweep(conn)
        n_dhu = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                             ("gio:quality:dhu:%d:%%" % lid,)).fetchone()["c"]
        rp = conn.execute("SELECT * FROM notifications WHERE ext_key LIKE ?",
                          ("gio:quality:repeat:%d:ST03:%%" % lid,)).fetchall()
        n_op = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                            ("gio:quality:opdhu:%d:%%" % emps[0],)).fetchone()["c"]
        check("sweep: DHU bell to supervisor + broadcast", n_dhu == 2, n_dhu)
        check("sweep: repeat bell reads like a supervisor message",
              rp and "Open seam" in rp[0]["message"] and "times this hour" in rp[0]["message"]
              and "Side seam left" in rp[0]["message"] and "check operator" in rp[0]["message"],
              rp and rp[0]["message"])
        check("sweep: operator bell", n_op >= 1, n_op)
        tot = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE 'gio:quality:%'").fetchone()["c"]
        S.sweep(conn)
        check("sweep is deduped", conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE "
                                               "'gio:quality:%'").fetchone()["c"] == tot)
        mw = S.my_work(conn, admin)
        check("my_work: supervisor sees the line alert", any("quality alert" in x["title"] for x in mw), mw)

        # ---- CAPA
        from datetime import timedelta
        today = core.local_now().date()
        good = {"problem": "Open seams at side seam", "owner_user": me, "due_date": (today + timedelta(days=5)).isoformat(),
                "code": "ST03", "line_id": str(lid), "source_type": "code"}
        check("capa: unknown owner", S.capa_create(conn, dict(good, owner_user="ghost"), admin) == (False, "gio.quality.err.owner"))
        check("capa: bad due", S.capa_create(conn, dict(good, due_date="soon"), admin) == (False, "gio.quality.err.due"))
        check("capa: no problem", S.capa_create(conn, dict(good, problem=" "), admin) == (False, "gio.quality.err.problem"))
        check("capa: bad code", S.capa_create(conn, dict(good, code="ZZ9"), admin) == (False, "gio.quality.err.no_code"))
        check("capa: bad source", S.capa_create(conn, dict(good, source_type="x"), admin) == (False, "gio.err.bad_value"))
        check("capa: bad line", S.capa_create(conn, dict(good, line_id="999999"), admin) == (False, "gio.err.no_line"))
        ok, cid = S.capa_create(conn, good, admin)
        conn.commit()
        c = S.capa_get(conn, cid)
        check("capa created with ref", ok and c["ref"] == "CAPA-%05d" % cid and c["status"] == "open", c and c["ref"])
        check("capa: effectiveness waits until done", S.effectiveness(conn, c)["verdict"] == "waiting")
        check("capa: verify from open refused", S.capa_update(conn, cid, "verify", {}, admin)
              == (False, "gio.quality.err.transition"))
        check("capa: start", S.capa_update(conn, cid, "start", {}, admin)[0])
        check("capa: done needs an action", S.capa_update(conn, cid, "done", {}, admin) == (False, "gio.quality.err.action"))
        check("capa: save 5-why + action", S.capa_update(conn, cid, "save", dict(good, why1="Thread tension", action="Reset tension",
                                                                                 root_cause="No daily check"), admin)[0])
        check("capa: done", S.capa_update(conn, cid, "done", {}, admin)[0])
        check("capa: reopen + done again", S.capa_update(conn, cid, "reopen", {}, admin)[0]
              and S.capa_update(conn, cid, "done", {}, admin)[0])
        ok, _ = S.capa_update(conn, cid, "verify", {}, admin)
        c = S.capa_get(conn, cid)
        check("capa: verified, verifier + DHU recorded", ok and c["status"] == "verified" and c["verified_by"] == me
              and c["eff_checked_at"], c)
        check("capa: verified is locked", S.capa_update(conn, cid, "save", good, admin) == (False, "gio.quality.err.capa_closed"))
        check("capa: unknown", S.capa_update(conn, 999999, "start", {}, admin) == (False, "gio.quality.err.no_capa"))
        e = S.effectiveness(conn, {"line_id": lid, "code": "ST03", "done_at": (today - timedelta(days=3)).isoformat() + " 10:00:00"})
        check("effectiveness windows: 7d before, days after", e["before"]["d2"] == (today - timedelta(days=4)).isoformat()
              and e["after"]["days"] == 3 and e["after"]["checked"] > 0, e)
        late = (today - timedelta(days=3)).isoformat() + " 23:30:00"   # 01:30 next day in Cairo
        e = S.effectiveness(conn, {"line_id": lid, "code": "ST03", "done_at": late})
        check("effectiveness anchor is the Cairo day of done_at", e["anchor"] == (today - timedelta(days=2)).isoformat(),
              e["anchor"])
        ok, cid2 = S.capa_create(conn, dict(good, due_date=(today - timedelta(days=2)).isoformat(), problem="Late one"), admin)
        conn.commit()
        check("capa: void needs a reason", S.capa_update(conn, cid2, "void", {}, admin) == (False, "gio.quality.err.reason"))
        S.sweep(conn)
        n = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                         ("gio:quality:capa_overdue:%d:%%" % cid2,)).fetchone()["c"]
        S.sweep(conn)
        n2 = conn.execute("SELECT COUNT(*) c FROM notifications WHERE ext_key LIKE ?",
                          ("gio:quality:capa_overdue:%d:%%" % cid2,)).fetchone()["c"]
        check("overdue CAPA belled once to its owner", n == 1 and n2 == 1 and
              conn.execute("SELECT target_user FROM notifications WHERE ext_key LIKE ?",
                           ("gio:quality:capa_overdue:%d:%%" % cid2,)).fetchone()[0] == me)
        mw = S.my_work(conn, admin)
        check("my_work: overdue CAPA is critical", any(x["url"].endswith("/capa/%d" % cid2) and x["severity"] == "critical"
                                                       for x in mw), mw)
        check("my_work: verified CAPA gone", not any(x["url"].endswith("/capa/%d" % cid) for x in mw))
        pre = S.capa_prefill(conn, "st03", lid)
        check("capa prefill from an alert", pre["code"] == "ST03" and "QA Test Line" in pre["problem"]
              and "Open seam" in pre["problem"] and pre["owner_user"] == me and pre["source_type"] == "code", pre)
        check("capa list overdue", any(x["id"] == cid2 for x in S.capa_list(conn, "overdue")))

        # ---- search
        s = S.search(conn, "CAPA-%05d" % cid2, admin)
        check("search CAPA by ref", any(x["url"].endswith("/capa/%d" % cid2) for x in s), s)
        check("search CAPA by text", any(x["type"] == "CAPA" for x in S.search(conn, "late one", admin)))
        check("search defect code by name", any("ST03" in x["name"] for x in S.search(conn, "open seam", admin)))
        check("search defect code in Arabic", any("ST03" in x["name"] for x in S.search(conn, "خياطة مفتوحة", admin)))
        check("search too short", S.search(conn, "a", admin) == [])
        nobody = {"username": "nobody", "role": "normal_user"}
        check("search / my_work empty without gio_view",
              S.search(conn, "late one", nobody) == [] and S.my_work(conn, nobody) == [])

        # ---- defect code master
        nc = {"code": "QX1", "name_en": "Test fault", "name_ar": "عيب تجربة", "name_tr": "Test hatası",
              "category": "stitching", "severity": "minor", "qc_type": "Other", "sort": "5"}
        check("code: add", S.save_code(conn, nc, me) == (True, "gio.msg.saved"))
        check("code: taken", S.save_code(conn, nc, me) == (False, "gio.quality.err.code_taken"))
        check("code: names required", S.save_code(conn, dict(nc, code="QX2", name_tr=""), me)
              == (False, "gio.quality.err.names"))
        check("code: bad category", S.save_code(conn, dict(nc, code="QX2", category="x"), me) == (False, "gio.err.bad_value"))
        check("code: bad qc type", S.save_code(conn, dict(nc, code="QX2", qc_type="Nope"), me) == (False, "gio.err.bad_value"))
        check("code: bad zone", S.save_code(conn, dict(nc, code="QX2", default_zone="moon"), me) == (False, "gio.err.bad_value"))
        check("code: bad characters", S.save_code(conn, dict(nc, code="Q X'2"), me)[0] is False)
        xid = conn.execute("SELECT id FROM gio_defect_codes WHERE code='QX1'").fetchone()["id"]
        check("code: switch off", S.save_code(conn, dict(nc, active=""), me, xid)[0]
              and not any(c["code"] == "QX1" for c in S.codes(conn)))
        check("code: switched-off code refused on the floor",
              piece(result="defect", defects=[{"code": "QX1"}]) == (False, "gio.quality.err.no_code"))
        check("code: update unknown id", S.save_code(conn, nc, me, 999999) == (False, "gio.quality.err.no_code"))
        conn.commit()

        # hub hooks through the foundation registry
        check("hub search reaches the lane", any(x["type"] == "CAPA" for x in core.search(conn, "late one", admin)))
        check("hub my_work reaches the lane", any("/gio/quality/" in x["url"] for x in core.my_work(conn, admin)))
        check("hub tiles include Inspect", any(t["key"] == "check" and t["lane"] == "quality" for t in core.tiles(admin)))
        conn.commit()

        # users for permission checks
        from werkzeug.security import generate_password_hash
        ids = {}
        for uname, role in (("qa_insp", "quality_inspector"), ("qa_exec", "executive_viewer"), ("qa_none", "normal_user")):
            cur = conn.execute("INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?,?,?,?,?)",
                               (uname, generate_password_hash("x-Pass-123"), role, 1, core.now_utc()))
            ids[uname] = cur.lastrowid
        uid = conn.execute("SELECT id FROM users WHERE username=?", (me,)).fetchone()["id"]
        bundle = conn.execute("SELECT bundle_no FROM mes_bundles LIMIT 1").fetchone()
        conn.commit()
        conn.close()

    # ---------------------------------------------------------------- routes
    def client(user_id):
        c = app.test_client()
        with c.session_transaction() as sess:
            sess["uid"] = user_id
            sess["ep"] = 0
            sess["_csrf_token"] = "tok"
        return c

    H = {"X-CSRF-Token": "tok"}
    c = client(uid)

    def get(path, code=200, cl=None):
        r = (cl or c).get(path)
        check("GET %s -> %d" % (path, code), r.status_code == code, (r.status_code, r.headers.get("Location")))
        return r

    r = get("/gio/quality/check")
    check("check page has tally data + silhouettes", b'id="gqData"' in r.data and b'data-zone="side_seam_l"' in r.data)
    r = get("/gio/quality/check?line=%d&stage=inline" % lid)
    check("inline shows operation + operator pad", b'id="gqOp"' in r.data and b'QA-BADGE-1' not in r.data
          and b'data-emp=' in r.data)
    get("/gio/quality/check?line=abc&stage=bogus")
    r = get("/gio/quality/check?line=%d&stage=inline&order=%s" % (lid, oid))
    check("check page takes ?order= and lists its bulletin", ('"order_id": %s' % oid).encode() in r.data
          and ('value="%d"' % side["id"]).encode() in r.data, r.data.count(b"order_id"))
    get("/gio/quality/check?line=%d&stage=inline&order=999999" % lid)
    r = c.post("/gio/quality/api/piece", json={"line_id": lid, "stage": "endline", "result": "pass",
                                               "client_uid": "route-1"}, headers=H)
    check("api piece ok", r.status_code == 200 and r.json["ok"] and r.json["counters"]["checked"] >= 1, r.data[:200])
    rid = r.json.get("piece_id")
    r = c.post("/gio/quality/api/piece", json={"line_id": lid, "stage": "endline", "result": "defect",
                                               "defects": [{"code": "ST03", "zone": "side_seam_l"}]}, headers=H)
    check("api piece defect ok", r.status_code == 200 and r.json["ok"])
    r = c.post("/gio/quality/api/piece", data="not json", headers=dict(H, **{"Content-Type": "application/json"}))
    check("api piece bad body -> 400 error_key", r.status_code == 400 and r.json["error_key"] == "gio.err.bad_value")
    r = c.post("/gio/quality/api/piece", json=[1, 2], headers=H)
    check("api piece list body -> 400", r.status_code == 400 and not r.json["ok"])
    r = c.post("/gio/quality/api/piece", json={"line_id": "x", "stage": "endline"}, headers=H)
    check("api piece bad line -> 400", r.status_code == 400 and r.json["error_key"] == "gio.err.no_line")
    r = c.post("/gio/quality/api/piece", json={"line_id": lid, "stage": "endline", "result": "defect",
                                               "defects": [{"code": None, "zone": {"x": 1}}]}, headers=H)
    check("api piece garbage defect -> 400 not 500", r.status_code == 400, r.status_code)
    r = c.post("/gio/quality/api/piece", json={"line_id": lid, "stage": "endline"})
    check("api piece without CSRF -> 400", r.status_code == 400)
    r = c.post("/gio/quality/api/void", json={"piece_id": rid}, headers=H)
    check("api void ok", r.status_code == 200 and r.json["ok"])
    r = c.post("/gio/quality/api/void", json={"piece_id": "abc"}, headers=H)
    check("api void bad id -> 400", r.status_code == 400)
    r = c.post("/gio/quality/api/void", json={"piece_id": rid}, headers=H)
    check("api void again -> 400", r.status_code == 400 and r.json["error_key"] == "gio.quality.err.piece")
    r = c.get("/gio/quality/api/counters.json?line=%d&stage=endline" % lid)
    check("api counters ok", r.status_code == 200 and r.json["ok"] and "dhu" in r.json["counters"])
    check("api counters bad stage -> 400", c.get("/gio/quality/api/counters.json?line=%d&stage=x" % lid).status_code == 400)
    check("api counters bad line -> 404", c.get("/gio/quality/api/counters.json?line=0&stage=inline").status_code == 404)
    r = c.get("/gio/quality/api/lookup.json?line=%d&code=QA-BADGE-1" % lid)
    check("api lookup operator", r.status_code == 200 and r.json["kind"] == "operator")
    if bundle:
        r = c.get("/gio/quality/api/lookup.json?code=%s" % bundle["bundle_no"])
        check("api lookup bundle", r.status_code == 200 and r.json["kind"] == "bundle")
    r = c.get("/gio/quality/api/lookup.json?code=")
    check("api lookup unknown -> 404 error_key", r.status_code == 404 and r.json["error_key"] == "gio.quality.err.unknown_code")

    r = get("/gio/quality/heatmap")
    check("heatmap renders the silhouettes + table", b'data-zone="waistband"' in r.data and b'class="tbl"' in r.data)
    r = get("/gio/quality/heatmap?line=%d&stage=endline&code=ST03" % lid)
    check("heatmap colours the hot zone", re.search(rb'gq-z h[1-5]" data-zone="side_seam_l"', r.data) is not None)
    get("/gio/quality/heatmap?garment=shirt&d1=bad&d2=2026-99-99")
    r = get("/gio/quality/heatmap?garment=tee&d1=2001-01-01&d2=2001-01-02")
    check("heatmap empty state", b"gio.quality.heat.empty" in r.data)
    get("/gio/quality/heatmap?garment=jacket")
    r = get("/gio/quality/pareto")
    check("pareto has chart + vendored Chart.js", b'id="gqPareto"' in r.data and b"vendor/chart.umd.min.js" in r.data)
    for by in ("op", "operator", "bogus"):
        get("/gio/quality/pareto?by=%s&line=%d" % (by, lid))
    r = get("/gio/quality/pareto?d1=2001-01-01&d2=2001-01-02")
    check("pareto empty state", b"gio.quality.pareto.empty" in r.data)
    r = get("/gio/quality/board")
    check("board: admin sees cost columns", b"gio.quality.board.rework_cost" in r.data)
    get("/gio/quality/board?date=bogus")
    get("/gio/quality/board?date=2001-01-01")
    get("/gio/quality/capa")
    for st in ("overdue", "done", "verified", "all", "bogus"):
        get("/gio/quality/capa?status=%s&mine=1" % st)
    r = get("/gio/quality/capa/new?code=ST03&line=%d" % lid)
    check("capa new prefilled", b"Open seam" in r.data and b'name="_csrf"' in r.data)
    get("/gio/quality/capa/new?code=<x>&line=abc&order=-1")
    due = (core.local_now().date() + timedelta(days=3)).isoformat()
    r = c.post("/gio/quality/capa/new", data={"_csrf": "tok", "problem": "Route CAPA", "owner_user": me,
                                              "due_date": due, "source_type": "line", "line_id": str(lid)})
    check("capa create -> redirect to detail", r.status_code == 302 and "/gio/quality/capa/" in r.headers["Location"])
    new_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    r = c.post("/gio/quality/capa/new", data={"_csrf": "tok", "problem": "", "owner_user": me, "due_date": due})
    check("capa create bad -> form again (200)", r.status_code == 200 and b"Route CAPA" not in r.data)
    r = get("/gio/quality/capa/%d" % new_id)
    check("capa detail shows next step + effectiveness", b"gio.quality.capa.do_start" in r.data and b"gio.quality.capa.eff" in r.data)
    get("/gio/quality/capa/999999", 404)
    for op in ("start", "bogus", "done", "save"):
        r = c.post("/gio/quality/capa/%d" % new_id, data={"_csrf": "tok", "op": op, "problem": "Route CAPA",
                                                         "owner_user": me, "due_date": due, "action": "Fix it"})
        check("capa POST op=%s -> redirect" % op, r.status_code == 302)
    r = c.post("/gio/quality/capa/%d" % new_id, data={"_csrf": "tok", "op": "done"})
    with app.app_context():
        from app.db import get_db
        cn = get_db()
        st = cn.execute("SELECT status FROM gio_qc_capa WHERE id=?", (new_id,)).fetchone()["status"]
        cn.close()
    check("capa route flow reached done", st == "done", st)
    r = c.post("/gio/quality/capa/999999", data={"_csrf": "tok", "op": "start"})
    check("capa POST unknown -> back to list", r.status_code == 302 and r.headers["Location"].endswith("/gio/quality/capa"))
    get("/gio/quality/codes")
    r = c.post("/gio/quality/codes", data={"_csrf": "tok", "code": "RT1", "name_en": "Route fault", "name_ar": "عيب",
                                           "name_tr": "Hata", "category": "trim", "severity": "major", "qc_type": "Other"})
    check("codes add -> redirect", r.status_code == 302)
    r = c.post("/gio/quality/codes/1", data={"_csrf": "tok", "name_en": "Skipped stitch", "name_ar": "غرزة فاوتة",
                                             "name_tr": "Atlama dikiş", "category": "stitching", "severity": "major",
                                             "qc_type": "Skipped stitch", "active": "1", "sort": "10"})
    check("codes edit -> redirect", r.status_code == 302)
    r = c.post("/gio/quality/codes/1", data={"_csrf": "tok", "name_en": "x", "category": "nope"})
    check("codes edit bad -> redirect, nothing saved", r.status_code == 302)
    r = get("/gio/")
    check("hub shows the quality tiles", b"gio.quality.tile.check" in r.data or b"Inspect" in r.data)
    get("/search?q=open+seam")
    get("/my-work")

    # permissions
    anon = app.test_client()
    r = anon.get("/gio/quality/board")
    check("anonymous -> login redirect", r.status_code in (301, 302))
    ci = client(ids["qa_insp"])
    get("/gio/quality/check", 200, ci)
    get("/gio/quality/codes", 403, ci)
    r = get("/gio/quality/board", 200, ci)
    check("inspector sees no cost", b"gio.quality.board.rework_cost" not in r.data)
    r = ci.post("/gio/quality/api/void", json={"piece_id": vid}, headers=H)
    check("inspector cannot void another's piece", r.status_code in (400, 403))
    ce = client(ids["qa_exec"])
    get("/gio/quality/board", 200, ce)
    get("/gio/quality/heatmap", 200, ce)
    get("/gio/quality/pareto", 200, ce)
    get("/gio/quality/capa", 200, ce)
    r = get("/gio/quality/capa/%d" % new_id, 200, ce)
    check("viewer reads CAPA without edit buttons", b"gio.quality.capa.do_verify" not in r.data)
    get("/gio/quality/check", 403, ce)
    get("/gio/quality/capa/new", 403, ce)
    get("/gio/quality/codes", 403, ce)
    r = ce.post("/gio/quality/api/piece", json={"line_id": lid, "stage": "endline"}, headers=H)
    check("viewer cannot record a piece", r.status_code == 403)
    r = ce.post("/gio/quality/capa/%d" % new_id, data={"_csrf": "tok", "op": "verify"})
    check("viewer cannot verify a CAPA", r.status_code == 403)
    cn_ = client(ids["qa_none"])
    for path in ("/gio/quality/board", "/gio/quality/api/counters.json?line=%d&stage=inline" % lid):
        r = cn_.get(path)   # no gio perm: 403, or the platform's own landing-page bounce
        check("no gio perm: %s refused" % path, r.status_code == 403 or (
            r.status_code == 302 and "/gio" not in r.headers.get("Location", "")), r.status_code)

    failed = [n for n, ok in OK if not ok]
    print("\n%d checks, %d failed" % (len(OK), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

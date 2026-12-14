"""
Garments IO — Quality lane tables.

  gio_defect_codes      trilingual defect master; every code MAPS to one of the quality
                        module's DEFECT_TYPES (qc_type) so /quality's Pareto stays whole
  gio_qc_pieces         one inspected piece (inline / end-line tally), append-only, voidable
  gio_qc_piece_defects  the defects found on a piece (zone on the silhouette, who caused it)
  gio_qc_rollup         the qc_inspections row this lane owns per line / day / hour / stage
  gio_qc_capa           corrective / preventive actions with 5-why and effectiveness check

Additive only. The defect master is a lookup (seeded when empty, on every env);
demo pieces only off production (core.demo_allowed()) and only when the tally is empty.
"""
from datetime import timedelta

from app.gio import core

SCHEMA = """
CREATE TABLE IF NOT EXISTS gio_defect_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name_en TEXT NOT NULL, name_ar TEXT, name_tr TEXT,
    category TEXT DEFAULT 'other',         -- stitching | fabric | measurement | wash | trim | other
    severity TEXT DEFAULT 'minor',         -- minor | major | critical
    default_zone TEXT,                     -- where it usually shows (orders the picker)
    qc_type TEXT NOT NULL,                 -- app.quality DEFECT_TYPES value it rolls up as
    qc_section TEXT,                       -- app.quality DEFECT_SECTIONS: where it was created
    sort INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1,
    updated_by TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS gio_qc_pieces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,                      -- UTC
    work_date TEXT NOT NULL,               -- Cairo production day
    hour_slot TEXT NOT NULL,               -- MES slot, or the clock hour off-shift
    line_id INTEGER NOT NULL,
    order_id INTEGER,
    bundle_id INTEGER,
    stage TEXT NOT NULL,                   -- inline | endline
    op_id INTEGER,                         -- pln_ops.id checked (inline)
    employee_id INTEGER,                   -- prob_employees.id whose work was checked (inline)
    inspector TEXT,
    result TEXT NOT NULL DEFAULT 'pass',   -- pass | defect (rework) | reject (scrap)
    client_uid TEXT,
    voided INTEGER DEFAULT 0, voided_by TEXT, voided_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_qc_pieces_uid ON gio_qc_pieces(client_uid);
CREATE INDEX IF NOT EXISTS ix_gio_qc_pieces_day ON gio_qc_pieces(work_date, line_id, stage);
CREATE INDEX IF NOT EXISTS ix_gio_qc_pieces_ts ON gio_qc_pieces(ts);
CREATE INDEX IF NOT EXISTS ix_gio_qc_pieces_emp ON gio_qc_pieces(employee_id, work_date);

CREATE TABLE IF NOT EXISTS gio_qc_piece_defects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    piece_id INTEGER NOT NULL,
    code TEXT NOT NULL,                    -- gio_defect_codes.code
    zone TEXT,                             -- silhouette zone, NULL = whole garment
    severity TEXT,
    op_id INTEGER,                         -- operation held responsible (inline: checked op;
    employee_id INTEGER,                   --   end-line: zone -> bulletin op -> today's operator)
    qc_defect_id INTEGER,                  -- qc_defects.id once rolled up into /quality (0 = being pushed)
    client_uid TEXT,                       -- the request that added it (retry of "add another defect")
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_qc_pd_piece ON gio_qc_piece_defects(piece_id);
CREATE INDEX IF NOT EXISTS ix_gio_qc_pd_code ON gio_qc_piece_defects(code);

CREATE TABLE IF NOT EXISTS gio_qc_rollup (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id INTEGER NOT NULL,
    work_date TEXT NOT NULL,
    hour_slot TEXT NOT NULL,
    stage TEXT NOT NULL,
    inspection_id INTEGER,                 -- qc_inspections.id
    created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_qc_rollup ON gio_qc_rollup(line_id, work_date, hour_slot, stage);
CREATE INDEX IF NOT EXISTS ix_gio_qc_rollup_insp ON gio_qc_rollup(inspection_id);

CREATE TABLE IF NOT EXISTS gio_qc_capa (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT,
    source_type TEXT DEFAULT 'code',       -- code | line | order | other
    code TEXT, line_id INTEGER, order_id INTEGER,
    problem TEXT NOT NULL,
    why1 TEXT, why2 TEXT, why3 TEXT, why4 TEXT, why5 TEXT,
    root_cause TEXT,
    action TEXT,                           -- corrective
    preventive TEXT,
    owner_user TEXT,
    due_date TEXT,
    status TEXT DEFAULT 'open',            -- open | in_progress | done | verified
    done_at TEXT,
    verified_by TEXT, verified_at TEXT,
    eff_before_dhu REAL, eff_after_dhu REAL, eff_checked_at TEXT,
    overdue_alerted INTEGER DEFAULT 0,
    voided INTEGER DEFAULT 0, voided_by TEXT, voided_at TEXT, void_reason TEXT,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_qc_capa_owner ON gio_qc_capa(owner_user, status);
CREATE INDEX IF NOT EXISTS ix_gio_qc_capa_status ON gio_qc_capa(status, due_date);
"""

# (code, en, ar, tr, category, severity, default_zone, qc_type, qc_section)
# qc_type is one of app.quality.constants.DEFECT_TYPES — the canonical list. The
# first code per qc_type is its canonical code (old /quality rows map back to it).
SEED_CODES = [
    ("ST01", "Skipped stitch", "غرزة فاوتة", "Atlama dikiş", "stitching", "major", "side_seam_l", "Skipped stitch", "sewing"),
    ("ST02", "Broken stitch", "غرزة مقطوعة", "Kopuk dikiş", "stitching", "major", "inseam_l", "Broken stitch", "sewing"),
    ("ST03", "Open seam", "خياطة مفتوحة", "Açık dikiş", "stitching", "major", "side_seam_l", "Open seam", "sewing"),
    ("ST04", "Puckering", "كرمشة في الخياطة", "Büzgü", "stitching", "minor", "fly", "Puckering", "sewing"),
    ("ST05", "Uneven hem", "الثنية مش مستوية", "Düzensiz paça", "stitching", "minor", "hem_l", "Uneven hem", "sewing"),
    ("ST06", "Loose / untrimmed thread", "فتلة سايبة مش متقصّة", "Kesilmemiş iplik", "stitching", "minor", "hem_l", "Loose thread", "finishing"),
    ("ST07", "Needle hole", "خرم إبرة", "İğne deliği", "stitching", "major", "fly", "Needle hole", "sewing"),
    ("ST08", "Seam slippage", "الخياطة بتفلت من القماش", "Dikiş kayması", "stitching", "major", "inseam_l", "Open seam", "sewing"),
    ("ST09", "Raw edge not caught", "حرف سايب مش مقفول", "Yakalanmamış ham kenar", "stitching", "major", "inseam_r", "Open seam", "sewing"),
    ("ST10", "Uneven stitch density (SPI)", "عدد الغرز مش منتظم", "Düzensiz dikiş sıklığı", "stitching", "minor", "back_pocket_l", "Other", "sewing"),
    ("ST11", "Run-off stitch", "الخياطة طالعة برة الحرف", "Dikiş kaçması", "stitching", "minor", "back_pocket_l", "Other", "sewing"),
    ("ST12", "Bartack missing", "بارتاك ناقص", "Punteriz eksik", "stitching", "major", "belt_loops", "Other", "sewing"),
    ("ST13", "Belt loop misplaced / loose", "حلقة الحزام مش في مكانها أو سايبة", "Kemer köprüsü hatalı", "stitching", "major", "belt_loops", "Other", "sewing"),
    ("ST14", "Pocket misplaced / uneven", "الجيب مش في مكانه أو مش مستوي", "Cep yeri hatalı", "stitching", "major", "back_pocket_l", "Other", "sewing"),
    ("ST15", "Waistband twisted / uneven", "الوسط ملفوف أو مش مستوي", "Bel bandı bükük", "stitching", "major", "waistband", "Other", "sewing"),
    ("ST16", "Twisted leg (roping)", "الرجل ملفوفة", "Paça burulması", "stitching", "major", "inseam_l", "Other", "sewing"),
    ("ST17", "Collar / cuff uneven", "الياقة أو الأساور مش متساوية", "Yaka / manşet düzensiz", "stitching", "major", "collar", "Other", "sewing"),
    ("ST18", "Buttonhole defect", "عروة بايظة", "İlik hatası", "stitching", "major", "placket", "Button / snap insecure", "sewing"),
    ("FA01", "Fabric hole", "خرم في القماش", "Kumaş deliği", "fabric", "critical", "front_panel_l", "Fabric hole", "fabric"),
    ("FA02", "Shade variation", "اختلاف درجة اللون", "Renk tonu farkı", "fabric", "major", "front_panel_l", "Shading", "fabric"),
    ("FA03", "Fabric flaw (slub / knot)", "عيب نسيج (عقدة أو تخانة)", "Kumaş hatası (flam / düğüm)", "fabric", "minor", "front_panel_r", "Other", "fabric"),
    ("FA04", "Mis-cut panel", "قص غلط", "Hatalı kesim", "fabric", "major", "front_panel_l", "Mis-cut panel", "cutting"),
    ("ME01", "Measurement out of tolerance", "المقاس خارج السماحية", "Ölçü tolerans dışı", "measurement", "major", None, "Measurement out of tolerance", "sewing"),
    ("ME02", "Waist measurement out", "مقاس الوسط غلط", "Bel ölçüsü hatalı", "measurement", "major", "waistband", "Measurement out of tolerance", "sewing"),
    ("ME03", "Inseam length out", "طول الرجل من جوه غلط", "İç bacak boyu hatalı", "measurement", "major", "inseam_l", "Measurement out of tolerance", "cutting"),
    ("WA01", "Wash streaks", "خطوط غسيل", "Yıkama çizgisi", "wash", "major", "front_panel_l", "Shading", "washing"),
    ("WA02", "Uneven / patchy wash", "الغسيل مش متساوي (بقع)", "Düzensiz yıkama", "wash", "major", "back_panel_l", "Shading", "washing"),
    ("WA03", "Over-abrasion damage", "تآكل زيادة من الغسيل", "Aşırı aşındırma hasarı", "wash", "critical", "front_panel_l", "Fabric hole", "washing"),
    ("WA04", "Stain / soil mark", "بقعة أو اتساخ", "Leke / kir", "wash", "major", "front_panel_r", "Stain / soil mark", "finishing"),
    ("WA05", "Chemical spot (PP / bleach)", "بقعة كيماويات (برمنجنات أو كلور)", "Kimyasal lekesi (PP / çamaşır suyu)", "wash", "major", "back_panel_r", "Stain / soil mark", "washing"),
    ("TR01", "Button / snap insecure", "زرار أو كبسون مش ثابت", "Düğme / çıtçıt sağlam değil", "trim", "critical", "waistband", "Button / snap insecure", "finishing"),
    ("TR02", "Rivet missing", "مسمار برشام ناقص", "Perçin eksik", "trim", "major", "front_pocket_l", "Button / snap insecure", "finishing"),
    ("TR03", "Wrong / missing label", "ليبل غلط أو ناقص", "Yanlış / eksik etiket", "trim", "major", "waistband", "Label missing / wrong", "finishing"),
    ("TR04", "Zipper defect", "سوستة بايظة", "Fermuar hatası", "trim", "critical", "fly", "Zipper defect", "sewing"),
    ("TR05", "Pressing mark / shine", "علامة مكوة أو لمعة", "Ütü izi / parlama", "trim", "minor", "front_panel_l", "Pressing mark", "finishing"),
    ("OT99", "Other", "أخرى", "Diğer", "other", "minor", None, "Other", None),
]


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    try:   # additive: tables created before the column existed
        conn.execute("ALTER TABLE gio_qc_piece_defects ADD COLUMN client_uid TEXT")
        conn.commit()
    except Exception:
        conn.rollback()
    conn.execute("CREATE INDEX IF NOT EXISTS ix_gio_qc_pd_uid ON gio_qc_piece_defects(client_uid)")
    conn.commit()
    _seed_codes(conn)
    conn.commit()
    if core.demo_allowed():
        try:
            _seed_demo(conn)
            conn.commit()
        except Exception:
            conn.rollback()


def _seed_codes(conn):
    if conn.execute("SELECT COUNT(*) AS c FROM gio_defect_codes").fetchone()["c"]:
        return
    now = core.now_utc()
    for i, (code, en, ar, tr, cat, sev, zone, qtype, qsec) in enumerate(SEED_CODES):
        conn.execute("INSERT INTO gio_defect_codes (code, name_en, name_ar, name_tr, category, severity, "
                     "default_zone, qc_type, qc_section, sort, active, updated_by, updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (code, en, ar, tr, cat, sev, zone, qtype, qsec, (i + 1) * 10, 1, "seed", now))


def _seed_demo(conn):
    """Yesterday + today's tally on the demo scan line so the heatmap, Pareto and
    board are not blank. Lane tables only (no /quality roll-up for demo rows)."""
    if conn.execute("SELECT COUNT(*) AS c FROM gio_qc_pieces").fetchone()["c"]:
        return
    from app.gio import demo
    from app.gio.quality.services import attribute
    demo.seed(conn)   # idempotent; the hub's demo floor must exist before ours (lanes seed first)
    conn.commit()
    meta = conn.execute("SELECT line_id FROM gio_line_meta WHERE updated_by='seed' "
                        "ORDER BY display_order, line_id LIMIT 1").fetchone()
    if not meta:
        return
    line_id = meta["line_id"]
    order_id = core.running_order(conn, line_id)
    staff = [dict(r) for r in conn.execute(
        "SELECT a.op_id, a.employee_id FROM gio_assignments a WHERE a.line_id=? AND a.work_date=? "
        "ORDER BY a.id", (line_id, core.work_date())).fetchall()]
    sev = {r["code"]: r["severity"] for r in conn.execute("SELECT code, severity FROM gio_defect_codes")}
    # (stage, code, zone, every-nth piece) — a believable spread with a clear Pareto head
    pattern = [("endline", "ST03", "side_seam_l", 7), ("endline", "ST01", "inseam_r", 9),
               ("endline", "ST06", "hem_l", 11), ("endline", "WA04", "front_panel_r", 23),
               ("endline", "ST14", "back_pocket_l", 17), ("inline", "ST04", "fly", 13),
               ("inline", "ST12", "belt_loops", 19)]
    from datetime import timezone
    now_local = core.local_now()
    n = 0
    for days_ago in (1, 0):
        day = now_local - timedelta(days=days_ago)
        wd = day.date().isoformat()
        for k in range(120 if days_ago else 60):
            t_local = day.replace(hour=8, minute=0, second=0, microsecond=0) + timedelta(minutes=4 * k)
            if t_local > now_local:
                break
            stage = "inline" if k % 3 == 0 else "endline"
            st = staff[k % len(staff)] if (staff and stage == "inline") else {}
            hit = next((p for p in pattern if p[0] == stage and k % p[3] == 0 and k), None)
            n += 1
            cur = conn.execute(
                "INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, order_id, stage, op_id, "
                "employee_id, inspector, result, client_uid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (t_local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), wd,
                 core.hour_slot(t_local) or "%02d:00-%02d:00" % (t_local.hour, t_local.hour + 1),
                 line_id, order_id, stage, st.get("op_id"), st.get("employee_id"), "seed",
                 ("reject" if hit[1] == "WA04" else "defect") if hit else "pass", "seed-%d" % n))
            if hit:
                if st:
                    aop, aemp = st.get("op_id"), st.get("employee_id")
                else:
                    aop, aemp = attribute(conn, line_id, order_id, core.work_date(), hit[2])
                conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code, zone, severity, op_id, "
                             "employee_id, created_at) VALUES (?,?,?,?,?,?,?)",
                             (cur.lastrowid, hit[1], hit[2], sev.get(hit[1], "minor"), aop, aemp, core.now_utc()))

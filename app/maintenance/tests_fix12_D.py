# -*- coding: utf-8 -*-
"""
Maintenance fix12 lane D — executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_fix12_D

  1. A PM date that is not ISO ('14/12/2026', from the plan import) no longer 500s the heat
     map; it is read as 2026-12-14, an unreadable one is skipped. pm/new and the PM plan
     import store ISO; an unreadable date in the import is a row error, not a stored value.
  2. Report CSV exports carry the UTF-8 BOM and neutralise formula cells.
  3. Machine / spare / reports pages: the English labels now carry data-i18n keys, and every
     new key is in i18n_new.json in en / ar (Arabic script) / tr.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="fix12d_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"
config.Config.UPLOAD_DIR = TMP / "uploads"
config.Config.PUBLIC_URL = ""

from flask import g                                             # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
ROOT = Path(__file__).resolve().parents[2]


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def q(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def one(sql, a=()):
    rows = q(sql, a)
    return rows[0] if rows else None


def x(sql, a=()):
    c = get_db()
    try:
        cur = c.execute(sql, a)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def mkuser(username, role):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,'en','2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
             (code, "Test", "Lockstitch", "Production", "Hall Q", "L9", "medium", "running",
              datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def post(cl, url, data):
    return cl.post(url, data=dict(data, _csrf=cl.tok), content_type="multipart/form-data")


with app.app_context():
    from app.maintenance import services as svc
    from app.maintenance import notify_flow

    MGR = mkuser("d_mgr", "maintenance_manager")
    ITM = mkuser("d_itm", "it_manager")                 # maint_admin
    cm, ca = client(MGR), client(ITM)

    # ------------------------------------------------------------------
    print("\n(1) PM dates that are not ISO")
    ck("iso_day reads ISO / dd/mm/yyyy / dd-mm-yyyy / with time",
       [svc.iso_day(v) for v in ("2026-12-14", "14/12/2026", "14-12-2026", "14.12.2026",
                                 "2026-12-14 08:00:00", "14/12/2026 08:00", "2026-12-14T08:00")]
       == ["2026-12-14"] * 7)
    ck("iso_day: unreadable -> None", [svc.iso_day(v) for v in (None, "", "soon", "31/02/2026", "12/31/2026")]
       == [None] * 5)
    ck("iso_day: date / datetime objects",
       svc.iso_day(datetime(2026, 12, 14, 9, 0)) == "2026-12-14" and svc.iso_day(datetime(2026, 12, 14).date()) == "2026-12-14")

    m1, m2, m3 = machine("FX-D1"), machine("FX-D2"), machine("FX-D3")
    x("INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,next_due,active,created_at) "
      "VALUES (?,?,?,?,?,1,datetime('now'))", (m1, "Imported plan", "monthly", 30, "14/12/2026"))
    x("INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,next_due,active,created_at) "
      "VALUES (?,?,?,?,?,1,datetime('now'))", (m2, "Garbage plan", "monthly", 30, "soon"))
    x("INSERT INTO mnt_pm_work_orders (plan_id,machine_id,scheduled_date,status,created_at) "
      "VALUES (NULL,?,?,?,datetime('now'))", (m3, "15/12/2026 08:00", "scheduled"))
    r = cm.get("/maintenance/heatmap.json")
    ck("heat map 200 with a '14/12/2026' plan and WO", r.status_code == 200, r.status_code)
    rows = {m["code"]: m for m in (r.get_json() or {}).get("machines", [])}
    ck("dd/mm/yyyy plan read as 2026-12-14", (rows.get("FX-D1") or {}).get("pm", {}).get("due") == "2026-12-14",
       rows.get("FX-D1"))
    ck("unreadable plan date skipped (no pm, machine ok)",
       "pm" not in (rows.get("FX-D2") or {}) and (rows.get("FX-D2") or {}).get("state") == "ok", rows.get("FX-D2"))
    ck("dd/mm/yyyy WO date read as 2026-12-15", (rows.get("FX-D3") or {}).get("pm", {}).get("due") == "2026-12-15",
       rows.get("FX-D3"))
    ck("PM page 200 with bad dates", cm.get("/maintenance/pm").status_code == 200)
    try:
        notify_flow.pm_due()
        ok = True
    except Exception as e:                                          # noqa: BLE001
        ok = repr(e)
    ck("PM-due sweep runs with bad dates", ok is True, ok)
    ck("PM-due sweep keys the dd/mm plan by its ISO day",
       one("SELECT 1 FROM mnt_notifications WHERE entity_type='pm_due' AND message LIKE ?",
           ("%due 2026-12-14",)) is not None)
    ck("PM-due sweep skips the unreadable one",
       one("SELECT 1 FROM mnt_notifications WHERE entity_type='pm_due' AND message LIKE ?", ("%soon",)) is None)

    r = post(cm, "/maintenance/pm/new", {"machine_code": "FX-D2", "title": "Typed plan",
                                          "frequency": "monthly", "next_due": "20/01/2027"})
    ck("pm/new: dd/mm/yyyy saved as ISO",
       (one("SELECT next_due FROM mnt_pm_plans WHERE title='Typed plan'") or {"next_due": None})["next_due"] == "2027-01-20",
       r.status_code)
    post(cm, "/maintenance/pm/new", {"machine_code": "FX-D2", "title": "Bad typed plan",
                                      "frequency": "monthly", "next_due": "someday"})
    ck("pm/new: unreadable date refused", one("SELECT 1 FROM mnt_pm_plans WHERE title='Bad typed plan'") is None)

    csv_bytes = ("machine_code,title,frequency,interval_days,assigned_to,last_done,next_due,active\r\n"
                 "FX-D3,Import A,monthly,30,,01/11/2026,14/12/2026,1\r\n"
                 "FX-D3,Import B,monthly,30,,,next week,1\r\n").encode("utf-8")
    r = ca.post("/maintenance/import/pm_plans", data={"_csrf": ca.tok, "file": (io.BytesIO(csv_bytes), "pm.csv")},
                content_type="multipart/form-data")
    a = one("SELECT next_due, last_done FROM mnt_pm_plans WHERE title='Import A'")
    ck("import: dates stored ISO", a is not None and a["next_due"] == "2026-12-14" and a["last_done"] == "2026-11-01",
       a and dict(a))
    body = r.get_data(as_text=True)
    ck("import: unreadable date is a row error, nothing stored",
       one("SELECT 1 FROM mnt_pm_plans WHERE title='Import B'") is None and "next_due is not a date" in body)

    # ------------------------------------------------------------------
    print("\n(2) Report CSV exports")
    x("INSERT INTO mnt_spare_parts (code,name,category,stock_qty,min_level,reorder_level,avg_cost,created_at) "
      "VALUES (?,?,?,?,?,?,?,datetime('now'))", ("=1+2", "إبرة ماكينة", "needle", 5, 1, 2, 3.5))
    keys = ("tickets", "downtime", "consumption", "inventory", "lowstock", "approvals", "stock")
    res = {k: cm.get(f"/maintenance/reports/export/{k}.csv") for k in keys}
    ck("all 7 exports 200", all(v.status_code == 200 for v in res.values()),
       {k: v.status_code for k, v in res.items()})
    ck("all 7 exports start with the UTF-8 BOM", all(v.get_data().startswith(b"\xef\xbb\xbf") for v in res.values()))
    ck("one charset in Content-Type", all(v.headers["Content-Type"] == "text/csv; charset=utf-8" for v in res.values()),
       res["inventory"].headers["Content-Type"])
    inv = res["inventory"].get_data().decode("utf-8-sig")
    ck("Arabic survives", "إبرة ماكينة" in inv)
    ck("formula cell neutralised", "'=1+2" in inv and "\n=1+2" not in inv, inv[:200])

    # ------------------------------------------------------------------
    print("\n(3) English labels carry i18n keys")
    h = cm.get(f"/maintenance/machines/{m1}").get_data(as_text=True)
    for k in ("mf.breakdowns", "prod.downtime_min", "mf12.maint_history", "mf.serial", "mf.next_pm",
              "mf12.compatible_spares", "mf12.pm_plans", "mf12.info"):
        ck(f"machine profile: {k}", f'data-i18n="{k}"' in h)
    ck("machine profile: health band keyed", re.search(r'data-i18n="mf12\.band_(good|warn|crit)"', h) is not None)
    h = cm.get("/maintenance/reports").get_data(as_text=True)
    ck("reports: titles keyed", all(f'data-i18n="mf12.rep_{k}"' in h for k in keys))
    ck("reports: no roadmap line", "via print and roadmap" not in h and "mf12.reports_sub" in h)
    src = (ROOT / "app/templates/maintenance/spare_profile.html").read_text(encoding="utf-8")
    ck("spare profile: stock actions keyed",
       all(f'data-i18n="mf12.{k}"' in src for k in ("stock_actions", "receive_qty", "receive_stock",
                                                    "adjust_qty", "adjust_stock", "compatible_machines")))

    src = (ROOT / "app/templates/maintenance/ai.html").read_text(encoding="utf-8")
    ck("ai page: no bare MTBF / 'd' unit", "(MTBF {{" not in src and "}}d" not in src and "' d'" not in src)

    # i18n_new.json was folded into the i18n files (2e6ce608): check the keys there
    files = {lg: json.loads((ROOT / f"app/static/i18n/{lg}.json").read_text(encoding="utf-8")) for lg in ("en", "ar", "tr")}
    en = files["en"]
    used = set()
    for p in (ROOT / "app/templates/maintenance").glob("*.html"):
        used |= set(re.findall(r'data-i18n(?:-title|-ph)?="(mf12\.[a-z0-9_]+)', p.read_text(encoding="utf-8")))
    used |= {"mf12.band_" + b for b in ("good", "warn", "crit")} | {"mf12.rep_" + k for k in keys}
    used = {k for k in used if not k.endswith("_")}
    ck("every mf12.* key used is in en.json", used <= set(en), sorted(used - set(en)))
    ck("every mf12.* key has en/ar/tr, ar in Arabic script",
       all(files["en"].get(k) and files["tr"].get(k) and re.search(r"[؀-ۿ]", files["ar"].get(k) or "") for k in used))
    reused = ("mf.breakdowns", "prod.downtime_min", "mt2f.cost", "mt2a.downtime", "mf.serial", "mf.next_pm",
              "items.code", "items.name", "gio.floor.k.mtbf", "mf.back", "m.machine")
    ck("reused keys exist in en.json", all(k in en for k in reused), [k for k in reused if k not in en])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

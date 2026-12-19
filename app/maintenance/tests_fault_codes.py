# -*- coding: utf-8 -*-
"""
Fault codes that come from the factory — executable proof, throwaway database.

Run:  python -m app.maintenance.tests_fault_codes

  1. export (xlsx, csv, empty template) has the import columns; 403 for a technician.
  2. import OK: upsert by code (added / changed / same), never deletes, audited.
  3. a file with one bad row writes nothing and lists the row; a missing header is refused.
  4. export -> edit -> import round trip; the terminal number travels with it.
  5. "from your history": hand-typed ticket titles counted, coded tickets left out,
     one tap pre-fills the add form.
  6. TC Terminal: a fault type tied to a code (ext_key) opens its ticket with fault_code_id;
     an unmapped one keeps the old behaviour; a number on two codes is refused.
  7. every new mf.* key in en/ar/tr, Arabic script, files CRLF.
"""
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="fcodes_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                             # noqa: E402
from openpyxl import Workbook, load_workbook                    # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from app.maintenance import machine_events as mev               # noqa: E402
from app.maintenance import machine_screen as ms                # noqa: E402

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


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/fault-codes")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def upload(cl, data, name):
    return cl.post("/maintenance/fault-codes/import", content_type="multipart/form-data",
                   data={"_csrf": cl.tok, "file": (io.BytesIO(data), name)})


def xlsx(rows):
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def codes():
    return {r["code"]: dict(r) for r in q("SELECT * FROM mnt_fault_codes")}


def ticket(desc, cat="mechanical", fc_id=None):
    return x("INSERT INTO mnt_tickets (ticket_no, issue_category, description, status, fault_code_id, "
             "is_active, created_at) VALUES (?,?,?,'closed',?,1,'2026-11-01 08:00:00')",
             ("FCT-%d" % (len(q("SELECT id FROM mnt_tickets")) + 1), cat, desc, fc_id))


HDR = list(ms.FC_COLS)

with app.app_context():
    MGR = mkuser("fc_mgr", "maintenance_manager")
    TECH = mkuser("fc_tech", "maintenance_technician")
    cm, ct = client(MGR), client(TECH)

    print("\n(1) export")
    ck("ext_key column added", "ext_key" in codes()["sew_needle"])
    n0 = len(codes())
    r = cm.get("/maintenance/fault-codes/export")
    ws = load_workbook(io.BytesIO(r.data)).active
    grid = [[("" if c is None else c) for c in row] for row in ws.iter_rows(values_only=True)]
    ck("xlsx export: import columns + one row per code", r.status_code == 200 and grid[0] == HDR
       and len(grid) == n0 + 1, (r.status_code, grid[:1], len(grid), n0))
    ck("xlsx export carries the seed names", any(g_[1] == "sew_needle" and g_[0] == "symptom" for g_ in grid))
    r = cm.get("/maintenance/fault-codes/export?fmt=csv")
    ck("csv export", r.status_code == 200 and r.data.decode("utf-8-sig").splitlines()[0] == ",".join(HDR))
    r = cm.get("/maintenance/fault-codes/export?template=1")
    tgrid = list(load_workbook(io.BytesIO(r.data)).active.iter_rows(values_only=True))
    ck("empty template = header row only", tgrid == [tuple(HDR)], tgrid)
    ck("export 403 for a technician", ct.get("/maintenance/fault-codes/export").status_code == 403)
    ck("import 403 for a technician", upload(ct, b"kind,code\n", "a.csv").status_code == 403)

    print("\n(2) import OK")
    f1 = xlsx([HDR,
               ["symptom", "sew_hook_fc", "mechanical", "Hook hits needle", "الخطاف بيخبط في الإبرة", "Kanca", "1", "41"],
               ["Cause", "cause_oil_fc", "mechanical", "No oil", "مفيش زيت", "", "", ""],
               ["symptom", "sew_needle", "mechanical", "Needle breaks (factory)", "الإبرة بتتكسر", "İğne", "1", ""]])
    r = upload(cm, f1, "codes.xlsx")
    body = r.get_data(as_text=True)
    c1 = codes()
    ck("import page shows the counted summary",
       r.status_code == 200 and 'data-i18n="mf.fc_import_ok"' in body and "+ 2" in body, r.status_code)
    ck("2 added, 1 changed, nothing deleted", len(c1) == n0 + 2 and c1["sew_needle"]["name_en"] == "Needle breaks (factory)"
       and c1["sew_hook_fc"]["ext_key"] == "41" and c1["cause_oil_fc"]["kind"] == "cause"
       and c1["cause_oil_fc"]["is_active"] == 1, len(c1))
    ck("an untouched seed keeps its icon", c1["sew_needle"]["icon"] == codes()["sew_needle"]["icon"] and c1["sew_needle"]["icon"])
    ck("import audited", one("SELECT COUNT(*) n FROM mnt_audit WHERE action='fault_code_import'")["n"] == 1)
    csv1 = "kind;code;group;name_en;active\r\nsymptom;sew_hook_fc;mechanical;Hook hits needle;0\r\n".encode("utf-8-sig")
    upload(cm, csv1, "codes.csv")
    c2 = codes()
    ck("semicolon CSV with fewer columns: turns off, keeps ext_key + Arabic + Turkish",
       c2["sew_hook_fc"]["is_active"] == 0 and c2["sew_hook_fc"]["ext_key"] == "41"
       and c2["sew_hook_fc"]["name_ar"] == "الخطاف بيخبط في الإبرة" and c2["sew_hook_fc"]["name_tr"] == "Kanca",
       c2["sew_hook_fc"])

    print("\n(3) bad rows write nothing")
    before = codes()
    bad = xlsx([HDR,
                ["symptom", "sew_new_ok", "mechanical", "Fine row", "", "", "1", ""],
                ["machine", "Bad Code!", "nowhere", "", "", "", "maybe", "x1"],
                ["symptom", "sew_new_ok", "mechanical", "Twice", "", "", "1", ""],
                ["symptom", "sew_grp_x", "nowhere", "Bad group", "", "", "1", ""],
                ["cause", "sew_needle", "mechanical", "Kind flip", "", "", "1", ""],
                ["symptom", "sew_thread", "mechanical", "Thread", "", "", "1", "41"]])
    r = upload(cm, bad, "bad.xlsx")
    body = r.get_data(as_text=True)
    ck("nothing written when any row is bad", codes() == before)
    for key in ("mf.fci_bad_kind", "mf.fci_bad_code", "mf.fci_bad_group", "mf.fci_no_name", "mf.fci_bad_active",
                "mf.fci_bad_terminal", "mf.fci_dup_code", "mf.fci_kind_change", "mf.fci_dup_terminal"):
        ck("error listed: " + key, 'data-i18n="%s"' % key in body)
    ck("errors name the spreadsheet row", re.search(r'mf\.fci_row">Row</span> <b>3</b>', body) is not None)
    ck("no summary when refused", 'data-i18n="mf.fc_import_ok"' not in body and 'data-i18n="mf.fc_import_bad"' in body)
    r = upload(cm, xlsx([["code", "name"], ["a", "b"]]), "nohdr.xlsx")
    ck("missing header refused", 'data-i18n="mf.fci_no_header"' in r.get_data(as_text=True) and codes() == before)
    s, e = ms.import_fault_codes(get_db(), [["", ""], HDR], MGR)
    ck("header only -> 'no rows'", s is None and e[0]["key"] == "mf.fci_empty")

    print("\n(4) export -> edit -> import round trip")
    wb = load_workbook(io.BytesIO(cm.get("/maintenance/fault-codes/export").data))
    for row in wb.active.iter_rows(min_row=2):
        if row[1].value == "motor_hot":
            row[3].value, row[7].value = "Motor too hot", "77"
    buf = io.BytesIO()
    wb.save(buf)
    before = codes()
    r = upload(cm, buf.getvalue(), "round.xlsx")
    after = codes()
    ck("round trip: only the edited code changes",
       r.status_code == 200 and after["motor_hot"]["name_en"] == "Motor too hot" and after["motor_hot"]["ext_key"] == "77"
       and {k: v for k, v in after.items() if k != "motor_hot"} == {k: v for k, v in before.items() if k != "motor_hot"})
    ck("round trip summary: 1 changed, rest same", "+ 0" in r.get_data(as_text=True))
    ck("export again == database", [list(map(lambda v: "" if v is None else v, t)) for t in
                                    load_workbook(io.BytesIO(cm.get("/maintenance/fault-codes/export").data))
                                    .active.iter_rows(min_row=2, values_only=True)]
       == [[d[k] for k in HDR] for d in ms.export_fault_codes(get_db())])

    print("\n(5) from your history")
    for _ in range(3):
        ticket("Hook timing slipped")
    ticket("Hook timing slipped - again after lunch")
    ticket("الموتور بيصفّر", "motor")
    ticket("الموتور بيصفّر", "motor")
    ticket("Hook timing slipped", fc_id=c1["sew_needle"]["id"])     # coded: not history
    ticket("Motor too hot", "motor")                                 # already a code name
    ticket("Hook timing slipped (TC Terminal, machine 17 M17)")
    with app.test_request_context():
        h = ms.history_titles(get_db())
    top = h[0] if h else {}
    ck("most frequent hand-typed title first, coded ticket left out",
       top.get("title") == "Hook timing slipped" and top.get("n") == 5 and top.get("category") == "mechanical", h[:2])
    ck("suggested code from the title", top.get("code") == "hook_timing_slipped" and top.get("name_en") == top["title"])
    ar = next((d for d in h if d["category"] == "motor"), {})
    ck("Arabic title -> name_ar, no code guess", ar.get("n") == 2 and ar.get("name_ar") == "الموتور بيصفّر"
       and ar.get("code") == "" and ar.get("name_en") == "", ar)
    ck("a title that is already a code name is skipped", all(d["title"] != "Motor too hot" for d in h))
    body = cm.get("/maintenance/fault-codes").get_data(as_text=True)
    ck("history panel + one-tap link on the page", 'data-i18n="mf.fc_history"' in body
       and "code=hook_timing_slipped" in body and 'data-i18n="mf.fc_make"' in body)
    body = cm.get("/maintenance/fault-codes?code=hook_timing_slipped&grp=motor&name_en=Hook+timing+slipped").get_data(as_text=True)
    ck("the link pre-fills the add form", 'value="hook_timing_slipped"' in body and 'value="Hook timing slipped"' in body
       and re.search(r'value="motor"[^>]*\bselected\b', body))

    print("\n(6) TC Terminal mapping")
    hook = codes()["sew_hook_fc"]
    x("UPDATE mnt_fault_codes SET is_active=1 WHERE id=?", (hook["id"],))

    def edit(cid, ext):
        c_ = one("SELECT * FROM mnt_fault_codes WHERE id=?", (cid,))
        return cm.post("/maintenance/fault-codes", data={
            "_csrf": cm.tok, "action": "edit", "id": cid, "kind": c_["kind"], "grp": c_["grp"],
            "icon": c_["icon"] or "", "name_en": c_["name_en"], "name_ar": c_["name_ar"] or "",
            "name_tr": c_["name_tr"] or "", "sort": c_["sort"], "ext_key": ext})

    edit(hook["id"], "042")
    ck("edit sets the terminal number (normalised)", codes()["sew_hook_fc"]["ext_key"] == "42")
    edit(codes()["sew_thread"]["id"], "42")
    ck("same number on a second code refused", codes()["sew_thread"]["ext_key"] is None)
    edit(codes()["sew_thread"]["id"], "4x")
    ck("non-number refused", codes()["sew_thread"]["ext_key"] is None)
    x("INSERT INTO mnt_ext_map (ext_key, ext_name, created_at) VALUES ('fault:42','Hook (terminal)','2026-11-01')")
    ck("terminal fault types offered on the page", 'value="42">Hook (terminal)' in cm.get("/maintenance/fault-codes")
       .get_data(as_text=True))

    def event(n, type_id):
        ev, err = mev.validate({"event": "fault_opened", "event_uid": "evt-fc-%04d" % n, "fault_uid": "flt-fc-%04d" % n,
                                "machine_code": "T%d" % n, "machine_name": "Test", "machine_stopped": True,
                                "fault_type": {"id": type_id, "name": "Type %d" % type_id}})
        assert not err, err
        code, ans = mev.handle(ev)
        return code, one("SELECT * FROM mnt_tickets WHERE ticket_no=?", (ans.get("ticket_no"),))

    code, t = event(1, 42)
    ck("mapped terminal fault -> ticket gets fault_code_id", code == 200 and t and t["fault_code_id"] == hook["id"], t and dict(t))
    ck("ticket category follows the code", t and t["issue_category"] == "mechanical")
    code, t = event(2, 43)
    ck("unmapped terminal fault -> no code, category 'other' as before",
       code == 200 and t and t["fault_code_id"] is None and t["issue_category"] == "other")
    x("INSERT INTO mnt_ext_map (ext_key, local_value, created_at) VALUES ('fault:44','electrical','2026-11-01')")
    code, t = event(3, 44)
    ck("ext_map category still used when no code is tied", t and t["issue_category"] == "electrical" and t["fault_code_id"] is None)
    x("UPDATE mnt_fault_codes SET is_active=0 WHERE id=?", (hook["id"],))
    code, t = event(4, 42)
    ck("a turned-off code is not used", t and t["fault_code_id"] is None)

    print("\n(7) i18n")
    I18N = ROOT / "app" / "static" / "i18n"
    raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
    dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
    used = set(re.findall(r"\bmf\.[a-z_]+", (ROOT / "app/templates/maintenance/fault_codes.html").read_text("utf-8")))
    used |= set(ms.FCI_MSG) | {"mf.err_terminal_taken"}
    missing = sorted(k for k in used for lg in dicts if k not in dicts[lg])
    ck("every fault-codes key in en, ar and tr", not missing, missing[:8])
    ck("Arabic fci/fc keys are Arabic script",
       all(re.search(r"[؀-ۿ]", dicts["ar"][k]) for k in used if k.startswith("mf.fc")))
    ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

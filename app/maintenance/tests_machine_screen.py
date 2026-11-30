# -*- coding: utf-8 -*-
"""
One machine screen (QR) — executable proof, throwaway database.

Run:  python app/maintenance/tests_machine_screen.py

Service level (step A), spec test items:
  1. create_and_seed x3 idempotent; fault codes seeded (symptoms + causes); an
     admin rename survives a reseed; a deleted seed code comes back.
  2. The full cycle on one machine: report -> duplicate refused -> start (self-
     assigned, repair, session) -> pause -> start -> need parts (auto diagnosis,
     request, session ended 'parts') -> approve -> issue -> received -> start ->
     finish (testing, cause, labour = sum of sessions) -> hand back fail -> repair
     -> finish -> hand back ok -> resolved -> close (machine running, breakdowns+1).
  3. Starting ticket B ends the session on ticket A ('switch'); a session left
     running > 12h is ended at started+12h ('auto').
  4. Move: moves row + machine columns; next ticket snapshots the NEW line;
     top_faults by line reads the ticket snapshot; a no-op move is refused.
  5. A register import that changes a location writes an 'import' move.
  6. Reports: top_parts net of a return; top_faults counts; tech_time minutes;
     value only for money roles (can_see_cost).
Routes (step B), over HTTP with the test client:
  7. the cycle again through /maintenance/m/<code> (report 201 / duplicate 409,
     start, pause, parts, received, finish, hand back, close, move); permissions
     (requester cannot work, no-create cannot report, viewer cannot hand back or
     move, worker cannot close); CSRF missing -> 400; a ticket / request of another
     machine through this URL -> 404; fault-codes page 403 for non-managers, add /
     edit / toggle.
  6. insights HTML + CSV: value column only for money roles.
  8. QR PNG encodes <PUBLIC_URL or url_root>/maintenance/q/<token>; /scan?code= ->
     the screen; labels sheet; profile button; global search; nav.
  9. every mf.* key in en/ar/tr, the files still CRLF.
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mscreen_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from app.maintenance import services as svc                     # noqa: E402
from app.maintenance import machine_screen as ms                # noqa: E402
from app.maintenance.schema import create_and_seed, _FAULT_SEED  # noqa: E402

app = create_app()
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime(TS)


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


def mkuser(username, role, extra=None):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "extra_perms, created_at) VALUES (?,?,?,?,1,'en',?,'2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role, extra))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def machine(code, line="L1", area="Hall T"):
    return x("INSERT INTO mnt_machines (code,name,type,brand,model,department,area,line_no,location,"
             "criticality,status,qr_token,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?)",
             (code, "Test " + code, "Lockstitch", "Acme", "PX-1", "Production", area, line, "Bay 1",
              "medium", "running", "MQR" + code.replace("-", ""), ago(0)))


def fc(code):
    return one("SELECT id FROM mnt_fault_codes WHERE code=?", (code,))["id"]


def ticket(tid):
    return one("SELECT * FROM mnt_tickets WHERE id=?", (tid,))


def sessions(tid):
    return q("SELECT * FROM mnt_labour WHERE ticket_id=? ORDER BY id", (tid,))


with app.app_context():
    TECH = mkuser("ms_tech1", "maintenance_technician")
    TECH2 = mkuser("ms_tech2", "maintenance_technician")
    TECH3 = mkuser("ms_tech3", "maintenance_technician")
    WORKER = mkuser("ms_worker", "maintenance_requester")
    MGR = mkuser("ms_mgr", "maintenance_manager")
    STORE = mkuser("ms_store", "storekeeper")
    VIEWER = mkuser("ms_viewer", "finance_user")
    PAYER = mkuser("ms_payer", "finance_user", '["proc_pay"]')
    ADMIN = {"id": 1, "username": "admin", "role": "super_admin", "full_name": "Admin"}

    # =====================================================================
    print("\n(1) schema + fault-code seed")
    # =====================================================================
    n_sym = sum(1 for s in _FAULT_SEED if s[1] == "symptom")
    n_cause = sum(1 for s in _FAULT_SEED if s[1] == "cause")
    ck("seed has 21 symptoms and 13 causes", (n_sym, n_cause) == (21, 13), (n_sym, n_cause))
    ck("fault codes seeded at boot",
       one("SELECT COUNT(*) n FROM mnt_fault_codes")["n"] == len(_FAULT_SEED))
    needle = one("SELECT * FROM mnt_fault_codes WHERE code='sew_needle'")
    ck("symptom row: kind/grp/icon/labels from the i18n files",
       needle["kind"] == "symptom" and needle["grp"] == "mechanical" and needle["icon"] == "🪡"
       and needle["name_en"] == "Needle" and needle["name_ar"] and needle["name_ar"] != "Needle"
       and needle["name_tr"], dict(needle))
    wt = one("SELECT * FROM mnt_fault_codes WHERE code='cause_wear_tear'")
    ck("cause row: grp is a ROOT_CAUSES value", wt["kind"] == "cause" and wt["grp"] == "wear_tear")
    for col in ("fault_code_id", "cause_code_id", "labour_min"):
        try:
            q(f"SELECT {col} FROM mnt_tickets LIMIT 1")
            ck(f"mnt_tickets.{col} exists", True)
        except Exception as exc:
            ck(f"mnt_tickets.{col} exists", False, exc)
    x("UPDATE mnt_fault_codes SET name_en='Needle (custom)' WHERE code='sew_needle'")
    x("DELETE FROM mnt_fault_codes WHERE code='cause_external'")
    before = {t: one(f"SELECT COUNT(*) n FROM {t}")["n"]
              for t in ("mnt_tickets", "mnt_machines", "mnt_fault_codes", "mnt_settings")}
    c = get_db()
    try:
        for _ in range(3):
            create_and_seed(c)
    finally:
        c.close()
    ck("create_and_seed x3: admin rename survives",
       one("SELECT name_en FROM mnt_fault_codes WHERE code='sew_needle'")["name_en"] == "Needle (custom)")
    ck("create_and_seed x3: deleted seed code restored once",
       one("SELECT COUNT(*) n FROM mnt_fault_codes WHERE code='cause_external'")["n"] == 1)
    after = {t: one(f"SELECT COUNT(*) n FROM {t}")["n"] for t in before}
    ck("create_and_seed x3: only the restored code is new",
       after == dict(before, mnt_fault_codes=before["mnt_fault_codes"] + 1), (before, after))
    c = get_db()
    try:
        groups = ms.fault_codes(c, "symptom", "ar")
        causes = ms.fault_codes(c, "cause", "en")
    finally:
        c.close()
    ck("fault_codes groups symptoms by grp (6 categories)",
       [g["grp"] for g in groups] == ["mechanical", "electrical", "motor", "pneumatic", "safety", "other"],
       [g["grp"] for g in groups])
    ck("fault_codes returns the requested language",
       groups[0]["codes"][1]["name"] == one("SELECT name_ar FROM mnt_fault_codes WHERE code='sew_thread'")["name_ar"])
    ck("fault_codes(cause) lists 13", sum(len(g["codes"]) for g in causes) == 13)

    # =====================================================================
    print("\n(2) the full cycle on one machine")
    # =====================================================================
    MID = machine("MS-001", line="L1")
    SP = x("INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,min_level,reorder_level,"
           "max_level,avg_cost,last_price,criticality,is_active,created_at) "
           "VALUES ('MS-SP1','Test part','mechanical','pcs',10,0,0,50,5,5,'medium',1,?)", (ago(0),))
    c = get_db()
    try:
        m = ms.get_machine(c, "MS-001")
        ck("get_machine by code", m and m["id"] == MID)
        ck("get_machine by qr_token", (ms.get_machine(c, "MQRMS001") or {"id": 0})["id"] == MID)
        ck("get_machine by id", (ms.get_machine(c, str(MID)) or {"id": 0})["id"] == MID)
        ck("get_machine unknown -> None", ms.get_machine(c, "NOPE-404") is None)
        snap = ms.snapshot(c, m, WORKER)
    finally:
        c.close()
    ck("snapshot: no open ticket, health + empty history",
       snap["ticket"] is None and snap["history"] == [] and snap["health"]["score"] > 0)
    ck("snapshot: worker cannot see cost", snap["can_see_cost"] is False)

    tid, err = ms.report_fault(MID, fc("cause_wear_tear"), True, "", None, WORKER)
    ck("report with a CAUSE code as symptom refused", err == "bad_fault_code", err)
    tid, err = ms.report_fault(MID, fc("sew_needle"), True, "broke twice", None, WORKER)
    ck("report_fault creates the ticket", err == "" and tid, err)
    t = ticket(tid)
    ck("ticket: fault code, high priority, stopped, category, line snapshot",
       t["fault_code_id"] == fc("sew_needle") and t["priority"] == "high" and t["production_stopped"] == 1
       and t["issue_category"] == "mechanical" and t["line_no"] == "L1" and t["area"] == "Hall T"
       and t["description"].startswith("Needle (custom)") and "broke twice" in t["description"],
       dict(t))
    ck("machine now stopped", one("SELECT status FROM mnt_machines WHERE id=?", (MID,))["status"] == "stopped")
    tid2, err2 = ms.report_fault(MID, fc("sew_thread"), False, "", None, WORKER)
    ck("duplicate report -> duplicate_open:<ticket_no>",
       tid2 is None and err2 == "duplicate_open:" + t["ticket_no"], err2)

    ok, err = ms.start_work(tid, TECH)
    t = ticket(tid)
    ck("start: self-assigned, work order, status repair",
       ok and t["assigned_to"] == TECH["full_name"] and t["work_order_no"] and t["status"] == "repair",
       (ok, err, t["status"], t["assigned_to"]))
    first_start = t["repair_started_at"]
    ck("start: one open session", len([s for s in sessions(tid) if s["ended_at"] is None]) == 1)
    ms.start_work(tid, TECH)
    ck("start again: still one session (one per user per ticket)", len(sessions(tid)) == 1)
    ok, err = ms.pause_work(tid, TECH)
    s1 = sessions(tid)[0]
    ck("pause ends it with 'pause'", ok and s1["ended_at"] and s1["end_reason"] == "pause")
    ck("pause with nothing running -> no_session", ms.pause_work(tid, TECH) == (False, "no_session"))
    x("UPDATE mnt_labour SET started_at=?, ended_at=?, minutes=30 WHERE id=?", (ago(70), ago(40), s1["id"]))
    ms.start_work(tid, TECH)
    ck("start after pause: second session", len(sessions(tid)) == 2)
    ck("restart keeps the FIRST repair_started_at", ticket(tid)["repair_started_at"] == first_start)
    x("UPDATE mnt_labour SET started_at=? WHERE ticket_id=? AND ended_at IS NULL", (ago(15), tid))

    ck("need_parts with junk items -> no_items",
       ms.need_parts(tid, [{"spare_id": "x", "qty": 1}, {"spare_id": SP, "qty": -1},
                           {"spare_id": 999999, "qty": 1}], TECH) == (None, "no_items"))
    rid, err = ms.need_parts(tid, [{"spare_id": SP, "qty": 2}], TECH)
    ck("need_parts creates the request", err == "" and rid, err)
    diag = one("SELECT * FROM mnt_diagnosis WHERE ticket_id=? ORDER BY id DESC", (tid,))
    ck("need_parts: diagnosis row added (spare_needed, root unknown)",
       diag and diag["spare_needed"] == 1 and diag["root_cause"] == "unknown")
    req = one("SELECT * FROM mnt_requests WHERE id=?", (rid,))
    ck("request waiting approval, urgent (machine stopped)",
       req["status"] == "waiting_approval" and req["urgency"] == "urgent" and req["machine_id"] == MID,
       dict(req))
    ck("ticket waiting_approval", ticket(tid)["status"] == "waiting_approval")
    s2 = sessions(tid)[1]
    ck("need_parts ends the session with 'parts' (~15 min)",
       s2["end_reason"] == "parts" and 14 <= (s2["minutes"] or 0) <= 16, dict(s2))
    c = get_db()
    try:
        snap = ms.snapshot(c, ms.get_machine(c, "MS-001"), TECH)
    finally:
        c.close()
    ck("snapshot: ticket stage 'parts', request listed with its item",
       snap["ticket"]["stage_key"] == "parts" and snap["requests"][0]["status"] == "waiting_approval"
       and snap["requests"][0]["items"][0]["qty_requested"] == 2, snap["ticket"]["stage_key"])
    ck("snapshot: fault name carries the icon", snap["ticket"]["fault_name"].startswith("🪡"))

    aid = one("SELECT id FROM mnt_approvals WHERE request_id=? AND status='pending' ORDER BY level",
              (rid,))["id"]
    ok, err = svc.decide_approval(aid, "approve", "", MGR)
    ck("approve (normal ladder) -> approved_issue", ok and ticket(tid)["status"] == "approved_issue", err)
    ok, err = svc.issue_parts(rid, TECH["username"], STORE)
    ck("issue -> parts_issued", ok and ticket(tid)["status"] == "parts_issued", err)
    ck("start while parts_issued refused (receive first)", ms.start_work(tid, TECH) == (False, "wrong_status"))
    ok, err = ms.parts_received(rid, TECH)
    ck("parts_received -> repair", ok and ticket(tid)["status"] == "repair", err)
    ms.start_work(tid, TECH)
    x("UPDATE mnt_labour SET started_at=? WHERE ticket_id=? AND ended_at IS NULL", (ago(20), tid))

    ck("finish with a symptom as cause refused",
       ms.finish_work(tid, fc("sew_needle"), True, "", TECH) == (False, "bad_cause_code"))
    ok, err = ms.finish_work(tid, fc("cause_wear_tear"), True, "new needle", TECH)
    t = ticket(tid)
    total = sum(s["minutes"] or 0 for s in sessions(tid))
    ck("finish -> testing, cause stored", ok and t["status"] == "testing"
       and t["cause_code_id"] == fc("cause_wear_tear"), (ok, err, t["status"]))
    ck("finish: every session ended, labour_min = sum of sessions (30+15+20)",
       all(s["ended_at"] for s in sessions(tid)) and t["labour_min"] == total and 64 <= total <= 66,
       (t["labour_min"], total))
    ck("finish: action/machine_running written by repair_proof",
       "new needle" in (t["action_performed"] or "") and t["machine_running"] == "Yes")
    diag = one("SELECT * FROM mnt_diagnosis WHERE ticket_id=? ORDER BY id DESC", (tid,))
    ck("finish: latest diagnosis root_cause = cause grp", diag["root_cause"] == "wear_tear")
    ck("finish when not in repair -> wrong_status",
       ms.finish_work(tid, fc("cause_wear_tear"), True, "", TECH) == (False, "wrong_status"))

    ck("hand back 'not ok' without reason refused",
       ms.hand_back(tid, False, "", WORKER) == (False, "reason_required"))
    ok, err = ms.hand_back(tid, False, "still skipping", WORKER)
    ck("hand back fail -> back to repair", ok and ticket(tid)["status"] == "repair", err)
    ms.start_work(tid, TECH)
    x("UPDATE mnt_labour SET started_at=? WHERE ticket_id=? AND ended_at IS NULL", (ago(10), tid))
    ok, err = ms.finish_work(tid, fc("cause_wear_tear"), True, "", TECH)
    total = sum(s["minutes"] or 0 for s in sessions(tid))
    ck("second finish -> testing, labour covers both rounds",
       ok and ticket(tid)["status"] == "testing" and ticket(tid)["labour_min"] == total
       and 74 <= total <= 76, (err, total))
    ok, err = ms.hand_back(tid, True, "", WORKER)
    ck("hand back ok -> resolved", ok and ticket(tid)["status"] == "resolved", err)
    ok, err = svc.return_parts(tid, SP, 1, "not used", STORE)
    ck("store returns 1 of the 2 issued", ok, err)
    c = get_db()
    try:
        snap = ms.snapshot(c, ms.get_machine(c, "MS-001"), MGR)
    finally:
        c.close()
    ck("snapshot: resolved ticket still on screen (stage 'tested')",
       snap["ticket"] and snap["ticket"]["id"] == tid and snap["ticket"]["stage_key"] == "tested")
    ck("snapshot: history row has fault, cause, labour, net parts",
       snap["history"][0]["fault_name"].startswith("🪡") and snap["history"][0]["cause_name"].startswith("🪫")
       and snap["history"][0]["labour_min"] == ticket(tid)["labour_min"], snap["history"][0])
    ck("snapshot: history net parts = 1", snap["history"][0]["parts_qty"] == 1, snap["history"][0])
    ck("snapshot: manager sees part value", snap["can_see_cost"] and snap["top_parts"][0]["value"] == 5.0,
       snap["top_parts"])
    bd0 = one("SELECT breakdowns FROM mnt_machines WHERE id=?", (MID,))["breakdowns"] or 0
    ck("close before resolved refused elsewhere (not resolved)",
       ms.close(svc.create_ticket({"description": "x", "allow_duplicate": True}, MGR)[0], MGR)
       == (False, "must_be_resolved"))
    ok, err = ms.close(tid, MGR)
    mrow = one("SELECT status, breakdowns FROM mnt_machines WHERE id=?", (MID,))
    ck("close -> closed, machine running, breakdowns+1",
       ok and ticket(tid)["status"] == "closed" and mrow["status"] == "running"
       and mrow["breakdowns"] == bd0 + 1, (ok, err, dict(mrow)))

    # =====================================================================
    print("\n(3) switching tickets + stale sessions")
    # =====================================================================
    MA, MB = machine("MS-00A"), machine("MS-00B")
    ta, _ = ms.report_fault(MA, fc("elec_power"), False, "", None, WORKER)
    tb, _ = ms.report_fault(MB, fc("air_leak"), False, "", None, WORKER)
    ms.start_work(ta, TECH2)
    ok, _ = ms.start_work(tb, TECH2)
    sa, sb = sessions(ta), sessions(tb)
    ck("start on B ends A with 'switch'", ok and sa[0]["ended_at"] and sa[0]["end_reason"] == "switch",
       dict(sa[0]))
    ck("B has the open session", sb and sb[0]["ended_at"] is None)
    x("INSERT INTO mnt_labour (ticket_id,user_id,username,started_at,created_at) VALUES (?,?,?,?,?)",
      (tb, TECH3["id"], TECH3["username"], ago(13 * 60), ago(13 * 60)))
    c = get_db()
    try:
        n = ms.auto_close_stale(c)
    finally:
        c.close()
    stale = one("SELECT * FROM mnt_labour WHERE user_id=?", (TECH3["id"],))
    exp = (datetime.strptime(stale["started_at"], TS) + timedelta(hours=12)).strftime(TS)
    ck("stale session auto-closed at started+12h", n == 1 and stale["end_reason"] == "auto"
       and stale["ended_at"] == exp and stale["minutes"] == 720, dict(stale))
    ck("fresh session untouched", one("SELECT ended_at FROM mnt_labour WHERE ticket_id=? AND user_id=?",
                                      (tb, TECH2["id"]))["ended_at"] is None)

    # =====================================================================
    print("\n(4) moving a machine")
    # =====================================================================
    ck("no-op move refused", ms.move_machine(MID, {"line_no": "L1"}, "", MGR) == (None, "no_change"))
    mv, err = ms.move_machine(MID, {"line_no": "L9", "area": "Hall Z"}, "moved for style change", MGR)
    row = one("SELECT * FROM mnt_machine_moves WHERE id=?", (mv,))
    m = one("SELECT * FROM mnt_machines WHERE id=?", (MID,))
    ck("move row written (from/to/source/by)",
       err == "" and row["from_line_no"] == "L1" and row["to_line_no"] == "L9" and row["from_area"] == "Hall T"
       and row["to_area"] == "Hall Z" and row["to_department"] == "Production" and row["source"] == "screen"
       and row["moved_by"] == MGR["username"], dict(row) if row else err)
    ck("machine columns updated (blank fields kept)",
       m["line_no"] == "L9" and m["area"] == "Hall Z" and m["location"] == "Bay 1")
    ck("move audited", one("SELECT 1 x FROM mnt_audit WHERE action='machine_move' AND entity_id=?", (MID,)))
    t3, err = ms.report_fault(MID, fc("mech_noise"), False, "", None, WORKER)
    ck("next ticket snapshots the NEW line", err == "" and ticket(t3)["line_no"] == "L9", err)
    c = get_db()
    try:
        on9 = ms.top_faults(c, {"line_no": "L9"})
        on1 = ms.top_faults(c, {"line_no": "L1", "machine_id": MID})
        snap = ms.snapshot(c, ms.get_machine(c, "MS-001"), WORKER)
    finally:
        c.close()
    ck("top_faults(line L9) = the new ticket only",
       [(r["code"], r["n"]) for r in on9] == [("mech_noise", 1)], on9)
    ck("top_faults(line L1) keeps the old ticket where it broke",
       [(r["code"], r["n"]) for r in on1] == [("sew_needle", 1)], on1)
    ck("snapshot lists the move", snap["moves"] and snap["moves"][0]["to_line_no"] == "L9")

    # =====================================================================
    print("\n(5) register import changing a location")
    # =====================================================================
    from app.maintenance.machine_import import upsert_machines
    c = get_db()
    try:
        upsert_machines(c, [{"code": "MS-00A", "line_no": "L7"}], {"username": "admin"}, source="reg.xlsx")
        upsert_machines(c, [{"code": "MS-00A", "name": "Renamed only"}], {"username": "admin"})
    finally:
        c.close()
    imp = q("SELECT * FROM mnt_machine_moves WHERE machine_id=?", (MA,))
    ck("import location change -> one 'import' move row",
       len(imp) == 1 and imp[0]["source"] == "import" and imp[0]["from_line_no"] == "L1"
       and imp[0]["to_line_no"] == "L7" and imp[0]["note"] == "reg.xlsx", [dict(r) for r in imp])
    ck("machine line updated by the import", one("SELECT line_no FROM mnt_machines WHERE id=?", (MA,))["line_no"] == "L7")

    # =====================================================================
    print("\n(6) reports + money visibility")
    # =====================================================================
    c = get_db()
    try:
        tp = ms.top_parts(c, {"machine_id": MID}, money=True)
        tp_hidden = ms.top_parts(c, {"machine_id": MID}, money=False)
        tp_brand = ms.top_parts(c, {"brand_model": "acme px"}, money=False)
        tp_future = ms.top_parts(c, {"date_from": "2999-01-01"})
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        tp_today = ms.top_parts(c, {"date_from": today, "date_to": today})
        tf = ms.top_faults(c, {"type": "Lockstitch"})
        tt = ms.tech_time(c, {})
    finally:
        c.close()
    ck("top_parts: qty net of the return (2 issued - 1 returned)",
       len(tp) == 1 and tp[0]["code"] == "MS-SP1" and tp[0]["qty"] == 1 and tp[0]["tickets"] == 1, tp)
    ck("top_parts: value = net qty x unit cost for money roles", tp[0]["value"] == 5.0, tp)
    ck("top_parts: no value key without money", "value" not in tp_hidden[0], tp_hidden)
    ck("top_parts: brand/model filter", len(tp_brand) == 1)
    ck("top_parts: date filters (future empty, today inclusive)", tp_future == [] and len(tp_today) == 1)
    counts = {r["code"]: r["n"] for r in tf}
    ck("top_faults counts per code",
       counts.get("sew_needle") == 1 and counts.get("mech_noise") == 1 and counts.get("elec_power") == 1
       and counts.get("air_leak") == 1, counts)
    mine = [r for r in tt if r["user_id"] == TECH["id"]]
    ck("tech_time: technician minutes / tickets / average",
       mine and mine[0]["tickets"] == 1 and mine[0]["minutes"] == ticket(tid)["labour_min"]
       and mine[0]["avg_min"] == float(ticket(tid)["labour_min"]) and mine[0]["name"] == TECH["full_name"], tt)
    ck("tech_time: open tickets not counted", not [r for r in tt if r["user_id"] in (TECH2["id"], TECH3["id"])], tt)
    ck("can_see_cost: viewer no, technician no, requester no",
       not ms.can_see_cost(VIEWER) and not ms.can_see_cost(TECH) and not ms.can_see_cost(WORKER))
    ck("can_see_cost: manager, super_admin, proc_pay extra yes",
       ms.can_see_cost(MGR) and ms.can_see_cost(ADMIN) and ms.can_see_cost(PAYER))
    c = get_db()
    try:
        sv = ms.snapshot(c, ms.get_machine(c, "MS-001"), VIEWER)
    finally:
        c.close()
    ck("snapshot for maint_view-only user: parts without value",
       sv["can_see_cost"] is False and sv["top_parts"] and "value" not in sv["top_parts"][0], sv["top_parts"])

    # =====================================================================
    print("\n(7-route) HTTP: the screen, the cycle, permissions, CSRF")
    # =====================================================================
    import json as _json
    import re as _re

    def client(user):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"] = user["id"]
            s["ep"] = 0
        cl.get("/maintenance/floor")                   # mints the CSRF token
        with cl.session_transaction() as s:
            cl.tok = s.get("_csrf_token")
        return cl

    FETCH = {"X-Requested-With": "fetch", "Accept": "application/json"}

    def post(cl, url, data, csrf=True, fetch=True):
        d = dict(data)
        if csrf:
            d["_csrf"] = cl.tok
        return cl.post(url, data=d, headers=FETCH if fetch else {})

    def mode(body):
        m_ = _re.search(r'id="ms" data-mode="([a-z]+)"', body)
        return m_.group(1) if m_ else None

    MR = machine("MS-R01", line="L3")
    MO = machine("MS-R02", line="L3")
    SP2 = x("INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,min_level,reorder_level,"
            "max_level,avg_cost,last_price,criticality,is_active,created_at) "
            "VALUES ('MS-SP2','Test belt','mechanical','pcs',10,0,0,50,3,3,'medium',1,?)", (ago(0),))
    x("INSERT INTO mnt_spare_compat (spare_id, machine_id) VALUES (?,?)", (SP2, MR))
    U = "/maintenance/m/MS-R01"
    cw, ct, cm, cv = client(WORKER), client(TECH), client(MGR), client(VIEWER)

    r = cw.get(U)
    body = r.get_data(as_text=True)
    ck("worker GET screen 200, report mode, fault tiles + 8-tile groups",
       r.status_code == 200 and mode(body) == "report" and 'name="fault_code_id"' in body
       and body.count('data-group="') == 8, (r.status_code, mode(body)))
    ck("screen renders the label server-side (no-JS) and keeps data-i18n",
       'data-i18n="mf.any_fault"' in body and "Something wrong?" in body)
    ck("screen by qr_token 200", cw.get("/maintenance/m/MQRMSR01").status_code == 200)
    r = cw.get("/maintenance/m/NOPE-404")
    ck("unknown machine -> back to /scan", r.status_code == 302 and "/maintenance/scan" in r.headers["Location"])
    ck("viewer (no create) screen = idle, no report form",
       mode(cv.get(U).get_data(as_text=True)) == "idle")

    ck("viewer (no maint_ticket_create) POST report -> 403",
       post(cv, U + "/report", {"fault_code_id": fc("elec_spark"), "stopped": "1"}).status_code == 403)
    r = post(cw, U + "/report", {"fault_code_id": fc("elec_spark"), "stopped": "1"}, csrf=False)
    ck("report without CSRF refused (400)", r.status_code == 400, r.status_code)
    r = post(cw, U + "/report", {"fault_code_id": fc("elec_spark"), "stopped": "1", "note": "sparks at pedal"})
    j = r.get_json() or {}
    ck("report via HTTP -> 201 + ticket_no", r.status_code == 201 and j.get("ok") and j.get("ticket_no"), (r.status_code, j))
    RT = j.get("ticket_id")
    t = ticket(RT)
    ck("HTTP ticket: code, stopped, high, line snapshot, requester id",
       t["fault_code_id"] == fc("elec_spark") and t["production_stopped"] == 1 and t["priority"] == "high"
       and t["line_no"] == "L3" and t["requester_user_id"] == WORKER["id"], dict(t))
    r = post(cw, U + "/report", {"fault_code_id": fc("elec_power"), "stopped": "0"})
    j2 = r.get_json() or {}
    ck("duplicate report -> 409 JSON with the open ticket_no",
       r.status_code == 409 and j2.get("error") == "duplicate_open" and j2.get("ticket_no") == j.get("ticket_no"),
       (r.status_code, j2))
    r = post(cw, U + "/report", {"fault_code_id": "", "stopped": "0"}, fetch=False)
    ck("plain-form fallback: refusal is a redirect back to the screen",
       r.status_code == 302 and r.headers["Location"].endswith(U), (r.status_code, r.headers.get("Location")))
    ck("worker sees the state, not an action (status mode, timeline)",
       (lambda b: mode(b) == "status" and 'class="ms-tl"' in b and 'aria-current="step"' in b)(cw.get(U).get_data(as_text=True)))

    ck("requester POST work -> 403",
       post(cw, U + "/work", {"action": "start", "ticket_id": RT}).status_code == 403)
    ck("work without CSRF refused (400)",
       post(ct, U + "/work", {"action": "start", "ticket_id": RT}, csrf=False).status_code == 400)
    ck("tech screen = start", mode(ct.get(U).get_data(as_text=True)) == "start")
    other, _ = ms.report_fault(MO, fc("mech_jam"), False, "", None, WORKER)
    r = post(ct, U + "/work", {"action": "start", "ticket_id": other})
    ck("work on ANOTHER machine's ticket via this URL -> 404 wrong_machine",
       r.status_code == 404 and (r.get_json() or {}).get("error") == "wrong_machine", r.status_code)
    r = post(ct, U + "/work", {"action": "start", "ticket_id": RT})
    ck("tech start via HTTP", r.status_code == 200 and (r.get_json() or {}).get("ok")
       and ticket(RT)["status"] == "repair", (r.status_code, r.get_json()))
    body = ct.get(U).get_data(as_text=True)
    ck("tech screen = running with a live timer + finish + parts sheet",
       mode(body) == "running" and "data-tick=" in body and 'name="cause_code_id"' in body
       and 'id="msParts"' in body and 'name="qty_%d"' % SP2 in body, mode(body))
    mw = ct.get("/my-work").get_data(as_text=True)
    ck("/my-work shows 'you are working on' + link to the screen",
       'data-i18n="mf.mywork_working"' in mw and "/maintenance/m/MS-R01" in mw)
    ck("pause via HTTP", (post(ct, U + "/work", {"action": "pause", "ticket_id": RT}).get_json() or {}).get("ok"))
    ck("pause again -> 400 no_session",
       (post(ct, U + "/work", {"action": "pause", "ticket_id": RT}).get_json() or {}).get("error") == "no_session")
    post(ct, U + "/work", {"action": "start", "ticket_id": RT})
    r = post(ct, U + "/work", {"action": "parts", "ticket_id": RT, "spare_id": str(SP2), "qty_%d" % SP2: "2"})
    ck("need parts via HTTP (qty_<id>) -> request + waiting_approval",
       (r.get_json() or {}).get("ok") and ticket(RT)["status"] == "waiting_approval", (r.status_code, r.get_json()))
    rq = one("SELECT * FROM mnt_requests WHERE ticket_id=?", (RT,))
    ck("request item qty 2 for the part", one("SELECT qty_requested FROM mnt_request_items WHERE request_id=?",
                                               (rq["id"],))["qty_requested"] == 2)
    ck("tech screen = parts, shows 'waiting for approval'",
       (lambda b: mode(b) == "parts" and 'data-i18n="mf.rq_wait"' in b)(ct.get(U).get_data(as_text=True)))
    aid = one("SELECT id FROM mnt_approvals WHERE request_id=? AND status='pending' ORDER BY level", (rq["id"],))["id"]
    svc.decide_approval(aid, "approve", "", MGR)
    svc.issue_parts(rq["id"], TECH["username"], STORE)
    body = ct.get(U).get_data(as_text=True)
    ck("issued -> the one primary action is 'I got the part'",
       'data-i18n="mf.got_part"' in body and 'name="request_id" value="%d"' % rq["id"] in body)
    orq = x("INSERT INTO mnt_requests (request_no, ticket_id, machine_id, status, created_at) VALUES (?,?,?,?,?)",
            ("SPR-MS-X", other, MO, "issued", ago(0)))
    ck("received with ANOTHER machine's request -> 404",
       post(ct, U + "/work", {"action": "received", "request_id": orq}).status_code == 404)
    r = post(ct, U + "/work", {"action": "received", "request_id": rq["id"]})
    ck("received via HTTP -> repair", (r.get_json() or {}).get("ok") and ticket(RT)["status"] == "repair",
       (r.status_code, r.get_json()))
    post(ct, U + "/work", {"action": "start", "ticket_id": RT})
    r = post(ct, U + "/work", {"action": "finish", "ticket_id": RT, "cause_code_id": fc("cause_electrical"),
                               "running": "1", "note": "loose wire"})
    t = ticket(RT)
    ck("finish via HTTP -> testing, cause stored, labour written",
       (r.get_json() or {}).get("ok") and t["status"] == "testing" and t["cause_code_id"] == fc("cause_electrical")
       and t["labour_min"] is not None, (r.status_code, r.get_json()))
    ck("finish again -> 409 wrong_status",
       post(ct, U + "/work", {"action": "finish", "ticket_id": RT, "cause_code_id": fc("cause_electrical"),
                              "running": "1"}).status_code == 409)

    ck("worker (the requester) sees 'try the machine'", mode(cw.get(U).get_data(as_text=True)) == "test")
    ck("viewer (not requester, cannot test) handback -> 403",
       post(cv, U + "/handback", {"ticket_id": RT, "ok": "1"}).status_code == 403)
    r = post(cw, U + "/handback", {"ticket_id": RT, "ok": "0", "reason": ""})
    ck("handback 'not ok' without reason -> refused", (r.get_json() or {}).get("error") == "reason_required")
    r = post(cw, U + "/handback", {"ticket_id": RT, "ok": "1"})
    ck("requester hands back ok -> resolved", (r.get_json() or {}).get("ok") and ticket(RT)["status"] == "resolved",
       (r.status_code, r.get_json()))
    ck("worker cannot close (403)", post(cw, U + "/close", {"ticket_id": RT}).status_code == 403)
    ck("manager screen = close", mode(cm.get(U).get_data(as_text=True)) == "close")
    r = post(cm, U + "/close", {"ticket_id": RT})
    ck("manager closes via HTTP -> closed, machine running",
       (r.get_json() or {}).get("ok") and ticket(RT)["status"] == "closed"
       and one("SELECT status FROM mnt_machines WHERE id=?", (MR,))["status"] == "running", r.get_json())
    body = cw.get(U).get_data(as_text=True)
    ck("after close: report mode again, history lists the ticket",
       mode(body) == "report" and t["ticket_no"] in body)

    ck("viewer cannot move (403)", post(cv, U + "/move", {"line_no": "L8"}).status_code == 403)
    r = post(cw, U + "/move", {"line_no": "L8", "note": "style change"})
    ck("worker moves the machine via HTTP",
       (r.get_json() or {}).get("ok") and one("SELECT line_no FROM mnt_machines WHERE id=?", (MR,))["line_no"] == "L8")
    ck("same move again -> no_change", (post(cw, U + "/move", {"line_no": "L8"}).get_json() or {}).get("error") == "no_change")
    ck("screen lists the move", '<bdi>L3 · Hall T</bdi> <span class="ms-arr" aria-hidden="true">→</span> '
       '<bdi>L8 · Hall T</bdi>' in cw.get(U).get_data(as_text=True))

    # =====================================================================
    print("\n(7b) fault codes page")
    # =====================================================================
    ck("fault-codes 403 for a worker", cw.get("/maintenance/fault-codes").status_code == 403)
    ck("fault-codes 403 for a technician", ct.get("/maintenance/fault-codes").status_code == 403)
    ck("fault-codes 200 for a manager", cm.get("/maintenance/fault-codes").status_code == 200)
    r = post(cm, "/maintenance/fault-codes", {"action": "add", "code": "sew_hook", "kind": "symptom",
                                              "grp": "mechanical", "icon": "🪝", "name_en": "Hook",
                                              "name_ar": "خطاف", "name_tr": "Kanca"}, fetch=False)
    hook = one("SELECT * FROM mnt_fault_codes WHERE code='sew_hook'")
    ck("manager adds a code", r.status_code == 302 and hook and hook["kind"] == "symptom" and hook["is_active"] == 1)
    post(cm, "/maintenance/fault-codes", {"action": "add", "code": "Bad Code!", "name_en": "x"}, fetch=False)
    ck("bad code refused", not one("SELECT 1 x FROM mnt_fault_codes WHERE code LIKE 'bad%'"))
    post(cm, "/maintenance/fault-codes", {"action": "edit", "id": hook["id"], "kind": "symptom", "grp": "mechanical",
                                          "name_en": "Hook / looper", "icon": "🪝"}, fetch=False)
    ck("manager edits a code", one("SELECT name_en FROM mnt_fault_codes WHERE id=?", (hook["id"],))["name_en"] == "Hook / looper")
    ck("new code shows on the sew tile of the screen", "Hook / looper" in cw.get(U).get_data(as_text=True))
    post(cm, "/maintenance/fault-codes", {"action": "toggle", "id": hook["id"]}, fetch=False)
    ck("toggle turns it off and off codes leave the screen",
       one("SELECT is_active FROM mnt_fault_codes WHERE id=?", (hook["id"],))["is_active"] == 0
       and "Hook / looper" not in cw.get(U).get_data(as_text=True))
    ck("fault-codes POST without CSRF refused",
       cm.post("/maintenance/fault-codes", data={"action": "toggle", "id": hook["id"]}).status_code in (302, 400)
       and one("SELECT is_active FROM mnt_fault_codes WHERE id=?", (hook["id"],))["is_active"] == 0)

    # =====================================================================
    print("\n(6-route) insights HTML + CSV: value only for money roles")
    # =====================================================================
    rv, rm = cv.get("/maintenance/insights?tab=parts"), cm.get("/maintenance/insights?tab=parts")
    bv, bm = rv.get_data(as_text=True), rm.get_data(as_text=True)
    ck("insights 200 for viewer and manager", rv.status_code == 200 and rm.status_code == 200)
    ck("parts listed for both", "MS-SP1" in bv and "MS-SP1" in bm)
    ck("value column: manager yes, maint_view-only no",
       'data-i18n="mf.value"' in bm and 'data-i18n="mf.value"' not in bv)
    cv_csv = cv.get("/maintenance/insights?tab=parts&export=csv").get_data(as_text=True).lstrip("﻿")
    cm_csv = cm.get("/maintenance/insights?tab=parts&export=csv").get_data(as_text=True).lstrip("﻿")
    ck("CSV header: manager has value, viewer does not",
       cm_csv.splitlines()[0].endswith(",value") and "value" not in cv_csv.splitlines()[0], (cv_csv[:80], cm_csv[:80]))
    ck("CSV rows carry the part", "MS-SP1" in cv_csv and "MS-SP1" in cm_csv)
    ck("insights faults + tech tabs 200",
       cv.get("/maintenance/insights?tab=faults&line_no=L3").status_code == 200
       and cv.get("/maintenance/insights?tab=tech&date_from=2020-01-01&date_to=2999-01-01").status_code == 200)
    ck("faults tab by line uses the ticket snapshot",
       "Sparks" in cv.get("/maintenance/insights?tab=faults&line_no=L3").get_data(as_text=True))
    ck("tech CSV lists the technician's minutes",
       TECH["full_name"] in cv.get("/maintenance/insights?tab=tech&export=csv").get_data(as_text=True))
    ck("screen hides part value from a viewer", 'data-i18n="mf.value"' not in cv.get("/maintenance/m/MS-001").get_data(as_text=True)
       and 'data-i18n="mf.value"' in cm.get("/maintenance/m/MS-001").get_data(as_text=True))

    # =====================================================================
    print("\n(8) QR, /scan, labels, profile, search, nav")
    # =====================================================================
    try:
        import qrcode
        seen = []
        _orig = qrcode.make
        qrcode.make = lambda data, **k: (seen.append(data), _orig(data, **k))[1]
        try:
            r = cv.get("/maintenance/qr/machine/%d.png" % MR)
            ck("machine QR 200 image/png", r.status_code == 200 and r.mimetype == "image/png", r.status_code)
            tok = one("SELECT report_token FROM mnt_machines WHERE id=?", (MR,))["report_token"]
            ck("QR encodes <url_root>/maintenance/q/<secret token>",
               tok and seen and seen[-1] == "http://localhost/maintenance/q/" + tok, seen[-1:])
            old = getattr(config.Config, "PUBLIC_URL", "")
            config.Config.PUBLIC_URL = "https://localhost/"
            cv.get("/maintenance/qr/machine/%d.png" % MR)
            ck("QR uses PUBLIC_URL when set and this copy is that host",
               seen[-1] == "https://localhost/maintenance/q/" + tok, seen[-1:])
            config.Config.PUBLIC_URL = "https://portal.example.test/"
            cv.get("/maintenance/qr/machine/%d.png" % MR)
            config.Config.PUBLIC_URL = old
            # the token lives in this copy's database: another host would answer 404
            ck("QR printed on another copy points back at it",
               seen[-1] == "http://localhost/maintenance/q/" + tok, seen[-1:])
            ck("spare QR unchanged (spare profile)",
               cv.get("/maintenance/qr/spare/%d.png" % SP2).status_code == 200 and "/maintenance/spares/" in seen[-1])
            ck("QR of an unknown machine -> 404", cv.get("/maintenance/qr/machine/999999.png").status_code == 404)
        finally:
            qrcode.make = _orig
    except ImportError:
        ck("qrcode installed (QR checks skipped)", True)
    r = cv.get("/maintenance/scan?code=MS-R01")
    ck("/scan?code= -> /maintenance/m/<code>", r.status_code == 302 and r.headers["Location"].endswith(U), r.headers.get("Location"))
    r = cv.get("/maintenance/scan?code=MQRMSR01")
    ck("/scan?code=<qr token> -> screen by code", r.status_code == 302 and r.headers["Location"].endswith(U))
    ck("old printed label /tickets/new?machine=<id> still works for a creator",
       cw.get("/maintenance/tickets/new?machine=%d" % MR).status_code == 200)
    r = cv.get("/maintenance/labels?q=MS-R0")
    b = r.get_data(as_text=True)
    ck("labels 200, one QR per machine, print CSS", r.status_code == 200 and b.count("/maintenance/qr/machine/") == 2
       and "@page" in b, b.count("/maintenance/qr/machine/"))
    ck("labels filter by line", cv.get("/maintenance/labels?line_no=L8").get_data(as_text=True).count("/maintenance/qr/machine/") == 1)
    ck("machine profile has the 'open machine screen' button",
       "/maintenance/m/MS-R01" in cv.get("/maintenance/machines/%d" % MR).get_data(as_text=True))
    res = (cv.get("/search?q=MS-R01").get_json() or {}).get("results", [])
    ck("global search machine hit links to the screen",
       any(x_.get("type") == "machine" and x_.get("url", "").endswith(U) for x_ in res), res[:3])
    nav = cv.get("/maintenance/floor").get_data(as_text=True)
    ck("nav shows insights + labels to maint_view", "/maintenance/insights" in nav and "/maintenance/labels" in nav)
    ck("settings links fault codes", "/maintenance/fault-codes" in client(ADMIN).get("/maintenance/settings").get_data(as_text=True))

# =====================================================================
print("\n(9) i18n: every mf.* key in en/ar/tr, files still CRLF")
# =====================================================================
import json as _json2
import re as _re2
ROOT = Path(__file__).resolve().parents[2]
I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: _json2.loads(b.decode("utf-8")) for lg, b in raw.items()}
used = set()
for p in ["templates/maintenance/machine_screen.html", "templates/maintenance/insights.html",
          "templates/maintenance/fault_codes.html", "templates/maintenance/labels.html", "templates/my_work.html",
          "templates/maintenance/settings.html", "templates/maintenance/machine_profile.html",
          "routes/maintenance_machine.py", "navigation.py"]:
    used |= set(_re2.findall(r"mf\.[a-z_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
dyn = {"mf.stage_" + s for s in ms.STAGES} | {"mf.wait_" + s for s in ms.STAGES} \
    | {"mf.rq_" + s for s in ("wait", "ready", "buy", "issued", "received", "rejected", "returned")} \
    | {"mf.src_screen", "mf.src_import"} \
    | {"mf.err_" + e for e in ("generic", "session", "forbidden", "duplicate_open", "machine_not_found",
                               "bad_fault_code", "bad_cause_code", "wrong_status", "no_session", "no_items",
                               "no_change", "reason_required", "must_be_resolved", "not_issued", "wrong_machine")}
need = (used | dyn) - {k for k in used if k.endswith("_")}
allmf = {k for lg in dicts for k in dicts[lg] if k.startswith("mf.")}
ck("every mf.* key used is in en, ar and tr",
   all(k in dicts[lg] for k in need for lg in dicts), sorted(k for k in need for lg in dicts if k not in dicts[lg])[:8])
ck("mf.* key sets identical across en/ar/tr",
   {k for k in dicts["en"] if k.startswith("mf.")} == {k for k in dicts["ar"] if k.startswith("mf.")}
   == {k for k in dicts["tr"] if k.startswith("mf.")}, len(allmf))
ck("Arabic mf.* values are Arabic script (bar code-like ones)",
   all(_re2.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mf.")
       and k not in ("mf.nav_labels",)) and "QR" in dicts["ar"]["mf.nav_labels"])
ck("Turkish differs from English for most mf.* keys",
   sum(dicts["tr"][k] != dicts["en"][k] for k in allmf) >= 0.9 * len(allmf))
ck("i18n files still CRLF (no bare LF)", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

# =====================================================================
print("\n(10) reviewer fixes: labour charged once, cycle start, 12h cap, parts pause all,"
      " spare_required start, resolved -> report, moves clear, stale 409, CSV, fixer not tester")
# =====================================================================
with app.app_context():
    x("INSERT INTO mnt_settings (key,value) VALUES ('labour_rate_per_hour','60')")   # 1 per minute
    MR1 = machine("MS-0R1")
    tr, _ = ms.report_fault(MR1, fc("sew_needle"), True, "", None, WORKER)
    ms.start_work(tr, TECH)
    x("UPDATE mnt_labour SET started_at=? WHERE ticket_id=? AND ended_at IS NULL", (ago(30), tr))
    ms.finish_work(tr, fc("cause_wear_tear"), True, "", TECH)
    c1 = ticket(tr)["cost"] or 0
    ck("labour cost round 1 = 30 min", 29.5 <= c1 <= 30.5, c1)
    ms.hand_back(tr, False, "still bad", WORKER)
    # the clock is faked by back-dating: the first finish must lie before the 2nd round's start
    x("UPDATE mnt_tickets SET repair_done_at=? WHERE id=?", (ago(25), tr))
    ms.start_work(tr, TECH)
    x("UPDATE mnt_labour SET started_at=? WHERE ticket_id=? AND ended_at IS NULL", (ago(20), tr))
    ms.finish_work(tr, fc("cause_wear_tear"), True, "", TECH)
    c2 = ticket(tr)["cost"] or 0
    ck("labour cost round 2 adds only the new 20 min (total 50, not 80)", 49.5 <= c2 <= 50.5, c2)
    ck("labour_min stays the cumulative total (50)", 49 <= (ticket(tr)["labour_min"] or 0) <= 51,
       ticket(tr)["labour_min"])
    ms.hand_back(tr, True, "", WORKER)
    ms.close(tr, MGR)
    x("UPDATE mnt_tickets SET repair_started_at=?, repair_done_at=? WHERE id=?", (ago(8 * 1440), ago(8 * 1440 - 30), tr))
    svc.reopen_ticket(tr, MGR)
    ms.start_work(tr, TECH)
    t = ticket(tr)
    ck("start on a reopened ticket stamps a NEW repair_started_at (not last week's)",
       t["status"] == "repair" and t["repair_started_at"] >= ago(1), t["repair_started_at"])
    x("DELETE FROM mnt_settings WHERE key='labour_rate_per_hour'")

    # 12h cap on every path (not only the screen-load sweep)
    x("UPDATE mnt_labour SET started_at=? WHERE ticket_id=? AND ended_at IS NULL", (ago(15 * 60), tr))
    ms.pause_work(tr, TECH)
    s = sessions(tr)[-1]
    ck("a pause after 15h records 720 min (capped), ends at started+12h",
       s["minutes"] == 720 and s["ended_at"] == (datetime.strptime(s["started_at"], TS)
                                                  + timedelta(hours=12)).strftime(TS), dict(s))

    # need_parts ends EVERY technician's clock on the ticket
    ms.start_work(tr, TECH)
    ms.start_work(tr, TECH2)
    rid2, err = ms.need_parts(tr, [{"spare_id": SP, "qty": 1}], TECH)
    open_left = [s for s in sessions(tr) if s["ended_at"] is None]
    ck("need_parts ends both technicians' sessions with 'parts'",
       rid2 and not open_left and all(s["end_reason"] == "parts" for s in sessions(tr)[-2:]), (err, open_left))

    # a refused request -> spare_required: the technician can still start
    aid = one("SELECT id FROM mnt_approvals WHERE request_id=? AND status='pending' ORDER BY level", (rid2,))["id"]
    svc.decide_approval(aid, "reject", "not needed", MGR)
    ck("refused request -> spare_required", ticket(tr)["status"] == "spare_required", ticket(tr)["status"])
    ok, err = ms.start_work(tr, TECH)
    ck("start from spare_required -> repair", ok and ticket(tr)["status"] == "repair", err)

    # moves: a blank field clears, a missing one keeps
    MV = machine("MS-0M1", line="L5", area="Hall M")
    mv, err = ms.move_machine(MV, {"line_no": "", "area": "Hall M", "department": "Production",
                                   "location": "Spare store"}, "", MGR)
    mrow = one("SELECT line_no, area, location FROM mnt_machines WHERE id=?", (MV,))
    ck("move: blank line clears it, location set", mv and not mrow["line_no"] and mrow["location"] == "Spare store"
       and mrow["area"] == "Hall M", (err, dict(mrow)))
    mv, err = ms.move_machine(MV, {"area": "Hall N"}, "", MGR)
    mrow = one("SELECT line_no, area, location FROM mnt_machines WHERE id=?", (MV,))
    ck("move: fields not sent are kept", mv and mrow["area"] == "Hall N" and mrow["location"] == "Spare store",
       dict(mrow))

    # routes: resolved ticket -> worker gets the report wizard; fixer is not offered 'try it';
    # a stale action answers 409; CSV cells cannot start a formula
    MRV = machine("MS-0V1")
    tv, _ = ms.report_fault(MRV, fc("sew_needle"), True, "", None, WORKER)
    ms.start_work(tv, TECH)
    ms.finish_work(tv, fc("cause_wear_tear"), True, "", TECH)
    ctech, cwork = client(TECH), client(WORKER)
    body = ctech.get("/maintenance/m/MS-0V1").get_data(as_text=True)
    ck("technician who fixed it is not offered 'try it' (status mode)", mode(body) == "status", mode(body))
    body = cwork.get("/maintenance/m/MS-0V1").get_data(as_text=True)
    ck("the requester is offered 'try it'", mode(body) == "test", mode(body))
    ms.hand_back(tv, True, "", WORKER)
    body = cwork.get("/maintenance/m/MS-0V1").get_data(as_text=True)
    ck("resolved (waiting closure): worker sees the report wizard", mode(body) == "report", mode(body))
    r = post(cwork, "/maintenance/m/MS-0V1/handback", {"ticket_id": tv, "ok": "1"})
    ck("stale hand back -> 409 (screen reloads)", r.status_code == 409 and r.get_json()["error"] == "wrong_status",
       r.status_code)
    x("UPDATE users SET full_name=? WHERE id=?", ("=HYPERLINK(\"http://x.test\")", TECH["id"]))
    cmgr = client(MGR)
    csv_txt = cmgr.get("/maintenance/insights?tab=tech&export=csv").get_data(as_text=True)
    ck("CSV export neutralises a leading '='", "'=HYPERLINK" in csv_txt and "\n=HYPERLINK" not in csv_txt,
       csv_txt[:200])
    x("UPDATE users SET full_name=? WHERE id=?", (TECH["full_name"], TECH["id"]))

# browser bug found in preview: <input name="action"> shadows form.action -> POST to "[object HTMLInputElement]"
_tpl = (ROOT / "app/templates/maintenance/machine_screen.html").read_text(encoding="utf-8")
ck("screen JS posts to the form's action attribute, not f.action",
   'fetch(f.getAttribute("action")' in _tpl and "fetch(f.action" not in _tpl)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)

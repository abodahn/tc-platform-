"""
TC Platform — Maintenance: the one machine screen (QR on every machine).

Thin layer over services.py: every ticket / parts state change goes through the
existing service functions (create_ticket, review_assign, add_diagnosis,
create_request, confirm_receiving, repair_proof, record_test, close_ticket), so
there is no second lifecycle. What is new here: fault codes, the technician's
hands-on time (mnt_labour), machine moves (mnt_machine_moves) and three reports.

Connection rule: the service functions open and commit their own connection, so
this module never holds an uncommitted write while it calls one (SQLite would
report "database is locked", PostgreSQL would wait on itself).
"""
import re
import secrets
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.maintenance import services as svc
from app.maintenance.constants import ISSUE_CATEGORIES, ROOT_CAUSES
from app.maintenance.services import OPEN_TICKET_STATUSES, _now, _parse_dt, _as_ticket_id

STALE_HOURS = 12
# A technician's tap on "start" moves these to 'repair' (assigning him first if nobody is).
EARLY = ("draft", "submitted", "under_review", "assigned", "reopened")
# spare_required: a refused parts request lands here; the technician may still repair without it.
STARTABLE = EARLY + ("diagnosis", "repair", "spare_required")
PARTS_OK = STARTABLE
# The screen's ticket: still being worked, or repaired and only waiting for closure.
SCREEN_STATUSES = OPEN_TICKET_STATUSES + ("resolved",)
_LOC = ("department", "area", "line_no", "location")
_TS = "%Y-%m-%d %H:%M:%S"
# Worker timeline: reported -> technician started -> waiting part -> done -> tested -> closed
STAGES = ("reported", "working", "parts", "done", "tested", "closed")
_STAGE_OF = {
    "draft": 0, "submitted": 0, "under_review": 0, "assigned": 0, "reopened": 0,
    "diagnosis": 1, "repair": 1,
    "spare_required": 2, "waiting_stock": 2, "waiting_approval": 2,
    "approved_issue": 2, "parts_issued": 2,
    "testing": 3, "resolved": 4, "closed": 5,
}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def can_see_cost(user):
    """Parts value / labour cost: maintenance managers, admins and procurement money roles."""
    if not user:
        return False
    from app.security import user_has_permission
    from app.approvals.constants import MONEY_PERMS
    return user_has_permission(user, ("maint_manage", "maint_admin") + tuple(MONEY_PERMS))


def _lang(user):
    lang = ((user or {}).get("lang_pref") or "en")[:2].lower()
    return lang if lang in ("en", "ar", "tr") else "en"


def _name(row, lang):
    if not row:
        return ""
    return row[f"name_{lang}"] or row["name_en"] or row["code"]


def _who(user):
    return (user or {}).get("full_name") or (user or {}).get("username") or "system"


def _mins(start, end):
    s, e = _parse_dt(start), _parse_dt(end)
    if not s or not e:
        return 0
    return max(0, int(round((e - s).total_seconds() / 60)))


def _end_sessions(conn, rows, reason):
    """End the given open mnt_labour rows, each at most STALE_HOURS long (on every path,
    not only the screen-load sweep). Returns how many were ended."""
    n = 0
    for r in rows:
        stop, start = _now(), _parse_dt(r["started_at"])
        if start and (cap := (start + timedelta(hours=STALE_HOURS)).strftime(_TS)) < stop:
            stop = cap
        cur = conn.execute(
            "UPDATE mnt_labour SET ended_at=?, minutes=?, end_reason=? WHERE id=? AND ended_at IS NULL",
            (stop, _mins(r["started_at"], stop), reason, r["id"]))
        n += cur.rowcount or 0
    return n


def _open_sessions(conn, ticket_id=None, user_id=None):
    sql, args = "SELECT * FROM mnt_labour WHERE ended_at IS NULL", []
    if ticket_id is not None:
        sql += " AND ticket_id=?"
        args.append(ticket_id)
    if user_id is not None:
        sql += " AND user_id=?"
        args.append(user_id)
    return conn.execute(sql + " ORDER BY id", tuple(args)).fetchall()


def _labour_total(conn, ticket_id, since=None):
    """Hands-on minutes on a ticket; with since, only sessions started at/after it."""
    sql, args = "SELECT COALESCE(SUM(minutes),0) n FROM mnt_labour WHERE ticket_id=?", [ticket_id]
    if since:
        sql += " AND started_at >= ?"
        args.append(since)
    return conn.execute(sql, tuple(args)).fetchone()["n"] or 0


def _ticket(conn, ticket_id):
    return conn.execute("SELECT * FROM mnt_tickets WHERE id=?", (ticket_id,)).fetchone()


def _code(conn, code_id, kind):
    if _as_ticket_id(code_id) is None:
        return None
    return conn.execute("SELECT * FROM mnt_fault_codes WHERE id=? AND kind=? AND is_active=1",
                        (int(code_id), kind)).fetchone()


# --------------------------------------------------------------------------
# reads
# --------------------------------------------------------------------------
def get_machine(conn, key):
    """Active machine by code, then qr_token, then numeric id."""
    key = str(key or "").strip()
    if not key:
        return None
    for col in ("code", "qr_token"):
        r = conn.execute(f"SELECT * FROM mnt_machines WHERE {col}=? AND is_active=1", (key,)).fetchone()
        if r:
            return r
    if key.isdigit():
        return conn.execute("SELECT * FROM mnt_machines WHERE id=? AND is_active=1",
                            (int(key),)).fetchone()
    return None


def fault_codes(conn, kind="symptom", lang="en"):
    """Active codes of one kind -> [{grp, codes:[{id,code,icon,name,grp}]}], in (sort, id) order."""
    groups = {}
    for r in conn.execute("SELECT * FROM mnt_fault_codes WHERE kind=? AND is_active=1 "
                          "ORDER BY sort, id", (kind,)).fetchall():
        groups.setdefault(r["grp"] or "other", []).append(
            {"id": r["id"], "code": r["code"], "icon": r["icon"] or "", "grp": r["grp"],
             "name": _name(r, lang)})
    return [{"grp": g, "codes": c} for g, c in groups.items()]


def screen_ticket(conn, machine_id):
    """The ticket the screen is about: newest still-open one, else newest resolved one."""
    ph = ",".join("?" * len(OPEN_TICKET_STATUSES))
    t = conn.execute(f"SELECT * FROM mnt_tickets WHERE machine_id=? AND is_active=1 AND status IN ({ph}) "
                     "ORDER BY id DESC LIMIT 1", (machine_id, *OPEN_TICKET_STATUSES)).fetchone()
    return t or conn.execute("SELECT * FROM mnt_tickets WHERE machine_id=? AND is_active=1 "
                             "AND status='resolved' ORDER BY id DESC LIMIT 1", (machine_id,)).fetchone()


def snapshot(conn, machine, user):
    """Everything the machine screen shows, as one dict."""
    auto_close_stale(conn)
    lang, mid, money = _lang(user), machine["id"], can_see_cost(user)
    now = _now()
    codes = {r["id"]: r for r in conn.execute("SELECT * FROM mnt_fault_codes").fetchall()}

    def fname(t):
        fc = codes.get(t["fault_code_id"])
        return (fc["icon"] + " " + _name(fc, lang)).strip() if fc else (t["issue_category"] or "")

    def cname(t):
        cc = codes.get(t["cause_code_id"])
        return (cc["icon"] + " " + _name(cc, lang)).strip() if cc else ""

    ticket, sessions, requests = None, [], []
    t = screen_ticket(conn, mid)
    if t:
        ticket = dict(t)
        ticket["fault_name"] = fname(t)
        ticket["stage"] = _STAGE_OF.get(t["status"], 0)
        ticket["stage_key"] = STAGES[ticket["stage"]]
        ticket["elapsed_min"] = _mins(t["created_at"], now)
        ticket["labour_so_far"] = _labour_total(conn, t["id"])
        sessions = [dict(s, elapsed_min=_mins(s["started_at"], now))
                    for s in _open_sessions(conn, ticket_id=t["id"])]
        if sessions and ticket["stage"] == 0:
            ticket["stage"], ticket["stage_key"] = 1, STAGES[1]
        for r in conn.execute("SELECT id, request_no, status, created_at FROM mnt_requests "
                              "WHERE ticket_id=? ORDER BY id", (t["id"],)).fetchall():
            items = [dict(i) for i in conn.execute(
                "SELECT spare_id, part_code, part_name, qty_requested, qty_issued, uom "
                "FROM mnt_request_items WHERE request_id=? ORDER BY id", (r["id"],)).fetchall()]
            # returned for clarification: the approver's question, so the screen can ask for an answer
            back = conn.execute("SELECT comment FROM mnt_approvals WHERE request_id=? AND status='returned' "
                                "ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()                 if r["status"] == "returned" else None
            requests.append(dict(r, items=items, comment=back["comment"] if back else None))
    uid = (user or {}).get("id")
    mine = (_open_sessions(conn, user_id=uid) or [None])[0] if uid else None
    my_session = dict(mine, elapsed_min=_mins(mine["started_at"], now)) if mine else None

    history = []
    for h in conn.execute("SELECT * FROM mnt_tickets WHERE machine_id=? AND is_active=1 "
                          "ORDER BY id DESC LIMIT 10", (mid,)).fetchall():
        parts = conn.execute("SELECT -COALESCE(SUM(qty),0) n FROM mnt_stock_movements WHERE ticket_id=? "
                             "AND type IN ('issue','return')", (h["id"],)).fetchone()["n"] or 0
        history.append({"id": h["id"], "ticket_no": h["ticket_no"], "status": h["status"],
                        "created_at": h["created_at"], "closed_at": h["closed_at"],
                        "fault_name": fname(h), "cause_name": cname(h),
                        "labour_min": h["labour_min"], "repair_min": svc.repair_minutes(h),
                        "parts_qty": parts, "line_no": h["line_no"], "area": h["area"]})

    pm = conn.execute("SELECT MIN(next_due) d FROM mnt_pm_plans WHERE machine_id=? AND active=1",
                      (mid,)).fetchone()["d"]
    score, band = svc.machine_health(conn, machine)
    return {
        "machine": dict(machine), "ticket": ticket, "sessions": sessions,
        "my_session": my_session, "requests": requests, "history": history,
        "top_faults": top_faults(conn, {"machine_id": mid}, limit=5, lang=lang),
        "top_parts": top_parts(conn, {"machine_id": mid}, limit=5, money=money),
        "moves": [dict(r) for r in conn.execute(
            "SELECT * FROM mnt_machine_moves WHERE machine_id=? ORDER BY created_at DESC, id DESC "
            "LIMIT 20", (mid,)).fetchall()],
        "next_pm": pm or machine["next_pm_date"],
        "health": {"score": score, "band": band},
        "can_see_cost": money,
    }


# --------------------------------------------------------------------------
# the cycle
# --------------------------------------------------------------------------
def report_fault(machine_id, fault_code_id, stopped, note, files, user, ip=None, requester=None):
    """Worker reports a fault from the screen. -> (ticket_id, err); err may be duplicate_open:<no>.
    requester: the typed name of an anonymous QR reporter (public_report)."""
    conn = get_db()
    try:
        m = conn.execute("SELECT * FROM mnt_machines WHERE id=? AND is_active=1",
                         (_as_ticket_id(machine_id),)).fetchone()
        if not m:
            return None, "machine_not_found"
        fc = _code(conn, fault_code_id, "symptom")
        if not fc:
            return None, "bad_fault_code"
    finally:
        conn.close()
    note = (note or "").strip()[:500]
    data = {
        "machine_id": m["id"], "machine_code": m["code"],
        "department": m["department"], "area": m["area"], "line_no": m["line_no"],
        "issue_category": fc["grp"] if fc["grp"] in ISSUE_CATEGORIES else "other",
        "description": _name(fc, _lang(user)) + (" - " + note if note else ""),
        "priority": "high" if stopped else "medium",
        "severity": "major" if stopped else "moderate",
        "production_stopped": 1 if stopped else 0,
    }
    if requester:
        data["requester"], data["remarks"] = requester, "source: QR"
    tid, err = svc.create_ticket(data, user, ip)
    if err:
        return tid, err
    conn = get_db()
    try:
        conn.execute("UPDATE mnt_tickets SET fault_code_id=? WHERE id=?", (fc["id"], tid))
        conn.commit()
    finally:
        conn.close()
    if files:
        svc.save_attachments(files, "ticket", tid, "issue", user)
    return tid, ""


# --------------------------------------------------------------------------
# public report from the sticker (no sign-in): /maintenance/q/<report_token>
# --------------------------------------------------------------------------
QR_USER = "qr_public"
_TOKEN_OK = re.compile(r"[A-Za-z0-9_-]{8,40}")


def ensure_qr_token(conn, machine_id):
    """The machine's secret sticker token (mnt_machines.report_token), made on first use. Commits."""
    sql = "SELECT report_token FROM mnt_machines WHERE id=?"
    r = conn.execute(sql, (machine_id,)).fetchone()
    if not r:
        return None
    if not r["report_token"]:
        # guarded: two label sheets printing at once keep ONE token
        conn.execute("UPDATE mnt_machines SET report_token=? WHERE id=? AND "
                     "(report_token IS NULL OR report_token='')", (secrets.token_urlsafe(9), machine_id))
        conn.commit()
        r = conn.execute(sql, (machine_id,)).fetchone()
    return r["report_token"]


def rotate_qr_token(conn, machine_id, user, ip=None):
    """New sticker code: the old sticker's URL stops working at once. Commits."""
    tok = secrets.token_urlsafe(9)
    if not conn.execute("UPDATE mnt_machines SET report_token=? WHERE id=?", (tok, machine_id)).rowcount:
        return None
    svc.audit(conn, user, "qr_token_rotate", "machine", machine_id, None, None, ip=ip)
    conn.commit()
    return tok


def machine_by_token(conn, token):
    token = str(token or "")
    if not _TOKEN_OK.fullmatch(token):
        return None
    return conn.execute("SELECT * FROM mnt_machines WHERE report_token=? AND is_active=1",
                        (token,)).fetchone()


def open_ticket(conn, machine_id):
    ph = ",".join("?" * len(OPEN_TICKET_STATUSES))
    return conn.execute(f"SELECT * FROM mnt_tickets WHERE machine_id=? AND is_active=1 AND status IN ({ph}) "
                        "ORDER BY id DESC LIMIT 1", (machine_id, *OPEN_TICKET_STATUSES)).fetchone()


def public_stage(conn, machine_id):
    """The open ticket's stage only (reported / working / parts / done=testing), else None."""
    t = open_ticket(conn, machine_id)
    if not t:
        return None
    st = min(_STAGE_OF.get(t["status"], 0), 3)
    if st == 0 and _open_sessions(conn, ticket_id=t["id"]):
        st = 1
    return STAGES[st]


def public_report(machine_id, fault_code_id, stopped, reporter, note, ip, lang="ar"):
    """Anonymous report from the sticker. -> (ticket_id, result): 'new' | 'again' (open ticket:
    a comment, no duplicate) | 'wait' (this machine, < 2 min) | 'busy' (this ip, 5 in 10 min) |
    an error key. Throttles count mnt_audit 'qr_report' rows (one per accepted attempt)."""
    reporter = " ".join(str(reporter or "").split())[:60]     # no newlines / control runs
    note = (note or "").strip()[:300]
    user = {"id": None, "username": QR_USER, "full_name": "QR", "role": "", "lang_pref": lang}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn = get_db()
    try:
        m = conn.execute("SELECT id FROM mnt_machines WHERE id=? AND is_active=1",
                         (_as_ticket_id(machine_id),)).fetchone()
        if not m:
            return None, "machine_not_found"
        mid = m["id"]
        recent = "SELECT COUNT(*) n FROM mnt_audit WHERE action='qr_report' AND created_at>=? AND "
        if conn.execute(recent + "entity_type='machine' AND entity_id=?",
                        ((now - timedelta(minutes=2)).strftime(_TS), mid)).fetchone()["n"]:
            return None, "wait"
        if ip and conn.execute(recent + "ip=?", ((now - timedelta(minutes=10)).strftime(_TS), ip)
                               ).fetchone()["n"] >= 5:
            return None, "busy"
        t = open_ticket(conn, mid)
        if not t and not _code(conn, fault_code_id, "symptom"):
            return None, "bad_fault_code"
        svc.audit(conn, user, "qr_report", "machine", mid, None, reporter or None, ip=ip)
        conn.commit()
    finally:
        conn.close()

    def again(tid):
        svc.add_comment(tid, user, "reported again from QR" + "".join(" - " + s for s in (reporter, note) if s))
        return tid, "again"

    if t:
        return again(t["id"])
    tid, err = report_fault(mid, fault_code_id, stopped, note, None, user, ip,
                            requester="QR: " + reporter if reporter else "QR")
    if err.startswith("duplicate_open"):      # opened between our check and the insert
        conn = get_db()
        try:
            t = open_ticket(conn, mid)
        finally:
            conn.close()
        return again(t["id"]) if t else (None, "generic")
    return (tid, "new") if not err else (None, err)


def start_work(ticket_id, user, ip=None):
    """Technician taps start: self-assign if nobody is, move to repair, open a labour session."""
    if (tid := _as_ticket_id(ticket_id)) is None or not (user or {}).get("id"):
        return False, "bad_ticket_id"
    conn = get_db()
    try:
        t = _ticket(conn, tid)
    finally:
        conn.close()
    if not t:
        return False, "ticket_not_found"
    if t["status"] not in STARTABLE:
        return False, "wrong_status"
    if t["status"] in EARLY and not (t["assigned_to"] or "").strip():
        # atomic claim: of two technicians tapping start together only one assigns himself
        conn = get_db()
        try:
            won = conn.execute("UPDATE mnt_tickets SET assigned_to=? WHERE id=? AND "
                               "(assigned_to IS NULL OR assigned_to='')", (_who(user), tid)).rowcount == 1
            conn.commit()
        finally:
            conn.close()
        if won:
            ok, err = svc.review_assign(tid, _who(user), None, None, None, user, ip)
            if not ok:
                return ok, err
    conn = get_db()
    try:
        # no-op UPDATE claims the row first, so a double submit cannot open two sessions
        conn.execute("UPDATE mnt_tickets SET status=status WHERE id=?", (tid,))
        t = _ticket(conn, tid)
        if t["status"] not in STARTABLE:
            conn.rollback()
            return False, "wrong_status"
        if t["status"] != "repair":
            first = t["repair_started_at"]
            svc.set_ticket_status(conn, tid, "repair", user, ip, force=True, comment="machine screen: start")
            # set_ticket_status re-stamps; keep the first start of THIS cycle only (not one from
            # before a finish or a reopen, which would stretch MTTR and the labour fallback over days)
            if first and t["status"] != "reopened" and (t["repair_done_at"] or "") < first:
                conn.execute("UPDATE mnt_tickets SET repair_started_at=? WHERE id=?", (first, tid))
        mine = _open_sessions(conn, user_id=user["id"])
        _end_sessions(conn, [s for s in mine if s["ticket_id"] != tid], "switch")
        if not any(s["ticket_id"] == tid for s in mine):
            now = _now()
            conn.execute("INSERT INTO mnt_labour (ticket_id,user_id,username,started_at,created_at) "
                         "VALUES (?,?,?,?,?)", (tid, user["id"], user.get("username"), now, now))
        svc.audit(conn, user, "labour_start", "ticket", tid, None, None, ip=ip)
        conn.commit()
        svc._flush_notes(conn)
        return True, ""
    finally:
        conn.close()


def pause_work(ticket_id, user, ip=None, reason="pause", everyone=False):
    """End the user's open session on the ticket (everyone=True: every technician's)."""
    if (tid := _as_ticket_id(ticket_id)) is None or not (user or {}).get("id"):
        return False, "bad_ticket_id"
    conn = get_db()
    try:
        n = _end_sessions(conn, _open_sessions(conn, ticket_id=tid,
                                               user_id=None if everyone else user["id"]), reason)
        if not n:
            return False, "no_session"
        svc.audit(conn, user, "labour_stop", "ticket", tid, None, reason, ip=ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def need_parts(ticket_id, items, user, ip=None):
    """Technician asks for parts. -> (request_id, err). The approval ladder is the normal one."""
    if (tid := _as_ticket_id(ticket_id)) is None:
        return None, "bad_ticket_id"
    conn = get_db()
    try:
        t = _ticket(conn, tid)
        if not t:
            return None, "ticket_not_found"
        if t["status"] not in PARTS_OK:
            return None, "wrong_status"
        clean = []
        for it in items or []:
            sid = _as_ticket_id((it or {}).get("spare_id"))
            try:
                qty = float((it or {}).get("qty"))
            except (TypeError, ValueError):
                continue
            if sid is None or not (0 < qty <= 10000):
                continue
            if conn.execute("SELECT 1 FROM mnt_spare_parts WHERE id=? AND is_active=1", (sid,)).fetchone():
                clean.append({"spare_id": sid, "qty": qty})
        if not clean:
            return None, "no_items"
        has_diag = conn.execute("SELECT 1 FROM mnt_diagnosis WHERE ticket_id=?", (tid,)).fetchone()
        fc = _code(conn, t["fault_code_id"], "symptom") if t["fault_code_id"] else None
        fault = _name(fc, "en") if fc else (t["description"] or "")[:200]
    finally:
        conn.close()
    if not has_diag:
        svc.add_diagnosis(tid, {"fault_found": fault, "root_cause": "unknown", "spare_needed": 1}, user, ip)
    rid, err = svc.create_request(tid, clean, fault, "urgent" if t["production_stopped"] else "normal",
                                  user, ip)
    if err:
        return rid, err
    # the ticket now waits for approval / stock: nobody's clock may keep running on it
    pause_work(tid, user, ip, reason="parts", everyone=True)
    return rid, ""


def parts_received(request_id, user, ip=None):
    return svc.confirm_receiving(request_id, user, ip)


def finish_work(ticket_id, cause_code_id, running, note, user, ip=None):
    """Technician taps done: end every session, store cause + labour, repair_proof -> testing."""
    if (tid := _as_ticket_id(ticket_id)) is None:
        return False, "bad_ticket_id"
    conn = get_db()
    try:
        t = _ticket(conn, tid)
        if not t:
            return False, "ticket_not_found"
        if t["status"] != "repair":
            return False, "wrong_status"
        cause = _code(conn, cause_code_id, "cause")
        if not cause:
            return False, "bad_cause_code"
        _end_sessions(conn, _open_sessions(conn, ticket_id=tid), "finish")
        labour = _labour_total(conn, tid)
        # repair_proof adds labour cost on every finish: charge only this cycle's sessions
        # (started after the previous finish), never the earlier rounds again
        fresh = _labour_total(conn, tid, since=t["repair_done_at"])
        conn.execute("UPDATE mnt_tickets SET cause_code_id=?, labour_min=? WHERE id=?",
                     (cause["id"], labour, tid))
        conn.commit()
        diag = conn.execute("SELECT root_cause FROM mnt_diagnosis WHERE ticket_id=? ORDER BY id DESC "
                            "LIMIT 1", (tid,)).fetchone()
        fc = _code(conn, t["fault_code_id"], "symptom") if t["fault_code_id"] else None
        fault = _name(fc, "en") if fc else (t["description"] or "")[:200]
    finally:
        conn.close()
    root = cause["grp"] if cause["grp"] in ROOT_CAUSES else "unknown"
    if not diag or diag["root_cause"] != root:
        # a new latest row (the ticket stays in repair): an engineer's earlier row is kept
        svc.add_diagnosis(tid, {"fault_found": fault, "root_cause": root, "spare_needed": 0}, user, ip)
    note = (note or "").strip()[:500]
    return svc.repair_proof(tid, {
        "action_performed": _name(cause, "en") + (" - " + note if note else ""),
        "machine_running": "Yes" if running else "No",
        "labour_hours": fresh / 60.0, "old_part_returned": ""}, user, ip)


def hand_back(ticket_id, ok, reason, user, ip=None):
    """The worker tries the machine: ok -> resolved; not ok (reason required) -> back to repair."""
    if (tid := _as_ticket_id(ticket_id)) is None:
        return False, "bad_ticket_id"
    conn = get_db()
    try:
        t = _ticket(conn, tid)
    finally:
        conn.close()
    if not t:
        return False, "ticket_not_found"
    if t["status"] != "testing":
        return False, "wrong_status"
    return svc.record_test(tid, {
        "test_result": "Pass" if ok else "Fail", "safety_check": "OK" if ok else "",
        "machine_running": "Yes" if ok else "No", "reason": (reason or "").strip()[:500]}, user, ip)


def close(ticket_id, user, ip=None):
    if (tid := _as_ticket_id(ticket_id)) is None:
        return False, "bad_ticket_id"
    ok, err = svc.close_ticket(tid, user, ip)
    if not ok:
        return ok, err
    conn = get_db()
    try:
        if _end_sessions(conn, _open_sessions(conn, ticket_id=tid), "auto"):
            conn.execute("UPDATE mnt_tickets SET labour_min=? WHERE id=?", (_labour_total(conn, tid), tid))
        conn.commit()
    finally:
        conn.close()
    return True, ""


def auto_close_stale(conn):
    """Sessions left running > 12h end at started_at + 12h ('auto'). Commits. -> count."""
    cutoff = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=STALE_HOURS)).strftime(_TS)
    n = _end_sessions(conn, conn.execute("SELECT id, started_at FROM mnt_labour WHERE ended_at IS NULL "
                                         "AND started_at < ?", (cutoff,)).fetchall(), "auto")
    if n:
        conn.commit()
    return n


def move_machine(machine_id, to, note, user, ip=None):
    """Record a move and update the machine's location. A field missing from `to` keeps the
    current value; a blank one clears it (the screen prefills every field). -> (move_id, err)."""
    conn = get_db()
    try:
        m = conn.execute("SELECT * FROM mnt_machines WHERE id=? AND is_active=1",
                         (_as_ticket_id(machine_id),)).fetchone()
        if not m:
            return None, "machine_not_found"
        to = to or {}
        new = {f: m[f] if to.get(f) is None else (str(to[f]).strip()[:120] or None) for f in _LOC}
        if all((new[f] or "") == (m[f] or "") for f in _LOC):
            return None, "no_change"
        cur = conn.execute(
            "INSERT INTO mnt_machine_moves (machine_id,from_department,from_area,from_line_no,"
            "from_location,to_department,to_area,to_line_no,to_location,source,moved_by,note,"
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (m["id"], *(m[f] for f in _LOC), *(new[f] for f in _LOC), "screen",
             (user or {}).get("username"), (note or "").strip()[:300] or None, _now()))
        conn.execute("UPDATE mnt_machines SET department=?, area=?, line_no=?, location=? WHERE id=?",
                     (*(new[f] for f in _LOC), m["id"]))
        svc.audit(conn, user, "machine_move", "machine", m["id"],
                  " / ".join(m[f] or "" for f in _LOC), " / ".join(new[f] or "" for f in _LOC),
                  comment=note, ip=ip)
        conn.commit()
        return cur.lastrowid, ""
    finally:
        conn.close()


# --------------------------------------------------------------------------
# reports — f = {date_from, date_to, type, brand_model, area, line_no, machine_id}
# --------------------------------------------------------------------------
def _where(f, date_col):
    f = f or {}
    sql, args = [], []
    if f.get("date_from"):
        sql.append(f"{date_col} >= ?")
        args.append(str(f["date_from"])[:10])
    if f.get("date_to"):
        sql.append(f"{date_col} < ?")   # date_to is inclusive: the whole day
        try:
            args.append((datetime.strptime(str(f["date_to"])[:10], "%Y-%m-%d")
                         + timedelta(days=1)).strftime("%Y-%m-%d"))
        except ValueError:
            args.append("9999-12-31")
    if f.get("type"):
        sql.append("m.type=?")
        args.append(f["type"])
    if f.get("brand_model"):
        sql.append("LOWER(COALESCE(m.brand,'') || ' ' || COALESCE(m.model,'')) LIKE ?")
        args.append("%" + str(f["brand_model"]).lower() + "%")
    for col in ("area", "line_no"):          # the ticket's snapshot: where it stood when it broke
        if f.get(col):
            sql.append(f"t.{col}=?")
            args.append(f[col])
    if _as_ticket_id(f.get("machine_id")) is not None:
        sql.append("t.machine_id=?")
        args.append(int(f["machine_id"]))
    return "".join(" AND " + s for s in sql), args


def top_parts(conn, f, limit=50, money=False):
    """Most replaced parts, net of returns. value only when money=True."""
    w, args = _where(f, "mv.created_at")
    rows = conn.execute(
        "SELECT s.id spare_id, s.code, s.name, s.uom, -SUM(mv.qty) qty, "
        "-SUM(mv.qty*COALESCE(mv.unit_cost, s.avg_cost, 0)) value, "
        "COUNT(DISTINCT mv.ticket_id) tickets, COUNT(DISTINCT t.machine_id) machines "
        "FROM mnt_stock_movements mv JOIN mnt_tickets t ON t.id=mv.ticket_id "
        "JOIN mnt_machines m ON m.id=t.machine_id JOIN mnt_spare_parts s ON s.id=mv.spare_id "
        "WHERE mv.type IN ('issue','return') AND mv.ticket_id IS NOT NULL" + w +
        " GROUP BY s.id, s.code, s.name, s.uom HAVING -SUM(mv.qty) > 0 "
        "ORDER BY -SUM(mv.qty) DESC, s.code LIMIT ?", (*args, int(limit))).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["qty"] = round(d["qty"] or 0, 3)
        if money:
            d["value"] = round(d["value"] or 0, 2)
        else:
            d.pop("value", None)
        out.append(d)
    return out


def top_faults(conn, f, limit=50, lang="en"):
    """Most frequent faults: by fault code, else (old/TC Terminal tickets) by issue category."""
    w, args = _where(f, "t.created_at")
    rows = conn.execute(
        "SELECT t.fault_code_id, CASE WHEN t.fault_code_id IS NULL THEN t.issue_category END cat, "
        "COUNT(*) n, COUNT(DISTINCT t.machine_id) machines, "
        "SUM(CASE WHEN t.production_stopped=1 THEN 1 ELSE 0 END) stopped, "
        "COALESCE(SUM(t.labour_min),0) labour_min "
        "FROM mnt_tickets t LEFT JOIN mnt_machines m ON m.id=t.machine_id "
        "WHERE t.is_active=1 AND t.status NOT IN ('draft','cancelled','rejected')" + w +
        " GROUP BY t.fault_code_id, CASE WHEN t.fault_code_id IS NULL THEN t.issue_category END "
        "ORDER BY COUNT(*) DESC LIMIT ?", (*args, int(limit))).fetchall()
    codes = {r["id"]: r for r in conn.execute("SELECT * FROM mnt_fault_codes").fetchall()}
    out = []
    for r in rows:
        fc = codes.get(r["fault_code_id"])
        out.append({"fault_code_id": r["fault_code_id"], "category": r["cat"],
                    "code": fc["code"] if fc else None, "icon": fc["icon"] if fc else "",
                    "label": _name(fc, lang) if fc else (r["cat"] or "other"),
                    "n": r["n"], "machines": r["machines"], "stopped": r["stopped"] or 0,
                    "labour_min": r["labour_min"] or 0})
    return out


def tech_time(conn, f, limit=200):
    """Per technician over resolved/closed tickets: tickets, hands-on minutes, average (MTTR)."""
    w, args = _where(f, "l.started_at")
    rows = conn.execute(
        "SELECT l.user_id, MAX(l.username) username, COUNT(DISTINCT l.ticket_id) tickets, "
        "COALESCE(SUM(l.minutes),0) minutes "
        "FROM mnt_labour l JOIN mnt_tickets t ON t.id=l.ticket_id "
        "LEFT JOIN mnt_machines m ON m.id=t.machine_id "
        "WHERE l.ended_at IS NOT NULL AND t.status IN ('resolved','closed')" + w +
        " GROUP BY l.user_id ORDER BY COALESCE(SUM(l.minutes),0) DESC LIMIT ?",
        (*args, int(limit))).fetchall()
    names = {r["id"]: r["full_name"] for r in conn.execute("SELECT id, full_name FROM users").fetchall()}
    return [{"user_id": r["user_id"], "username": r["username"],
             "name": names.get(r["user_id"]) or r["username"], "tickets": r["tickets"],
             "minutes": r["minutes"],
             "avg_min": round(r["minutes"] / r["tickets"], 1) if r["tickets"] else 0}
            for r in rows]

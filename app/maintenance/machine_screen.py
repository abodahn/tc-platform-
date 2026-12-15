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
    from app.auth import price_blind
    if not user or price_blind(user):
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


def _labour_total(conn, ticket_id, since=None, unpaid=False):
    """Hands-on minutes on a ticket; with since, only sessions started at/after it;
    unpaid: without manual entries whose cost was already posted when they were typed."""
    sql, args = "SELECT COALESCE(SUM(minutes),0) n FROM mnt_labour WHERE ticket_id=?", [ticket_id]
    if since:
        sql += " AND started_at >= ?"
        args.append(since)
    if unpaid:
        sql += " AND COALESCE(end_reason,'')<>'manual_paid'"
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
# per IP per 10 min: every phone on the factory Wi-Fi shares ONE public address, so this is
# only a ceiling against a script; the per-machine 2-minute limit is the real flood guard
QR_IP_MAX = 30
# sticker actions per machine per 10 min once it already has an open ticket: a second worker
# is still recorded, but someone hopping IPs cannot flood the ticket's comment thread
QR_AGAIN_MAX = 5


def _qr_user(lang):
    return {"id": None, "username": QR_USER, "full_name": "QR", "role": "", "lang_pref": lang}


def _qr_throttle(conn, machine_id, ip, per_machine=True, machine_max=1, machine_minutes=2):
    """'wait' (this machine, machine_max in machine_minutes) | 'busy' (this ip, QR_IP_MAX in
    10 min) | None. Counts mnt_audit 'qr_report' rows (one per accepted sticker action)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    recent = "SELECT COUNT(*) n FROM mnt_audit WHERE action='qr_report' AND created_at>=? AND "
    if per_machine and conn.execute(recent + "entity_type='machine' AND entity_id=?",
                    ((now - timedelta(minutes=machine_minutes)).strftime(_TS), machine_id)
                                    ).fetchone()["n"] >= machine_max:
        return "wait"
    if ip and conn.execute(recent + "ip=?", ((now - timedelta(minutes=10)).strftime(_TS), ip)
                           ).fetchone()["n"] >= QR_IP_MAX:
        return "busy"
    return None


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
    """-> (stage, fixed_at): the screen ticket's stage only (reported / working / parts /
    done=testing / tested=resolved, with when it was tried OK), else (None, None)."""
    t = screen_ticket(conn, machine_id)
    if not t:
        return None, None
    st = min(_STAGE_OF.get(t["status"], 0), 4)
    if st == 0 and _open_sessions(conn, ticket_id=t["id"]):
        st = 1
    return STAGES[st], t["testing_done_at"] if st == 4 else None


def _tell_again(tid, user, body, bell=True, easy=False):
    """'Still waiting? Tell them again': a comment AND a bell to the assigned technician
    (every technician when nobody is assigned), like a failed test. bell=False: the
    comment only (the same machine was already rung inside the 2-minute window)."""
    svc.add_comment(tid, user, body)
    if not bell:
        return tid, "again"
    conn = get_db()
    try:
        t = _ticket(conn, tid)
        if easy:
            title = "Reported again"
            msg = ("%s (%s): another worker reported this machine again - the machine is stopped"
                   if t["production_stopped"] else "%s (%s): another worker reported this machine again")
        else:
            title = "Reported again from QR"
            msg = ("%s (%s): reported again from the machine sticker - the machine is stopped"
                   if t["production_stopped"] else "%s (%s): reported again from the machine sticker")
        args, link = (t["ticket_no"], t["machine_code"] or ""), f"/maintenance/tickets/{tid}"
        who = svc._usernames_for(conn, [t["assigned_to"]])
        svc.notify(conn, "maintenance_technician", title, msg % args, "ticket", tid,
                   "critical" if t["production_stopped"] else "warning", link, bell=not who)
        svc._notify_people(conn, who, title, msg, link, args=args)
        conn.commit()
        svc._flush_notes(conn)
    finally:
        conn.close()
    return tid, "again"


def public_report(machine_id, fault_code_id, stopped, reporter, note, ip, lang="ar"):
    """Anonymous report from the sticker. -> (ticket_id, result): 'new' | 'again' (open ticket:
    a comment + a bell, no duplicate) | 'wait' / 'busy' (_qr_throttle) | an error key."""
    reporter = " ".join(str(reporter or "").split())[:60]     # no newlines / control runs
    note = (note or "").strip()[:300]
    ip = (ip or "")[:64]
    user = _qr_user(lang)
    conn = get_db()
    try:
        m = conn.execute("SELECT id, status, is_active FROM mnt_machines WHERE id=? AND is_active=1",
                         (_as_ticket_id(machine_id),)).fetchone()
        if not m:
            return None, "machine_not_found"
        if svc.machine_out_of_service(m):   # before 'again': an out-of-service machine takes no reports
            return None, "machine_decommissioned"
        mid = m["id"]
        t = open_ticket(conn, mid)
        # already reported: a second worker's name and note are kept (up to QR_AGAIN_MAX per
        # machine in 10 min); the machine's 2-minute window just mutes the second bell
        if (held := _qr_throttle(conn, mid, ip, machine_max=QR_AGAIN_MAX if t else 1,
                                 machine_minutes=10 if t else 2)):
            return None, held
        quiet = bool(t) and _qr_throttle(conn, mid, None) == "wait"
        if not t and not _code(conn, fault_code_id, "symptom"):
            return None, "bad_fault_code"
        svc.audit(conn, user, "qr_report", "machine", mid, None, reporter or None, ip=ip)
        conn.commit()
    finally:
        conn.close()

    def again(tid, bell=True):
        return _tell_again(tid, user, "reported again from QR" + "".join(" - " + s for s in (reporter, note) if s),
                           bell=bell)

    if t:
        return again(t["id"], bell=not quiet)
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


def public_handback(machine_id, ok, reason, ip, lang="ar", tester=None):
    """The worker tries the machine from the sticker (no account): hand_back as the QR user.
    'Works fine' needs the tester's name: it is kept on the ticket (comment + audit) so the
    manager who closes it knows who said so.
    -> 'tested' | 'back' | 'reason' (not ok, no reason) | 'who' (ok, no name) | 'wait' / 'busy' | an error key."""
    reason = (reason or "").strip()[:300]
    tester = " ".join(str(tester or "").split())[:60]
    ip = (ip or "")[:64]
    user = _qr_user(lang)
    conn = get_db()
    try:
        m = conn.execute("SELECT id FROM mnt_machines WHERE id=? AND is_active=1",
                         (_as_ticket_id(machine_id),)).fetchone()
        t = open_ticket(conn, m["id"]) if m else None
        if not t or t["status"] != "testing":
            return "wrong_status"
        if not ok and not reason:
            return "reason"          # before the throttle: a missed reason must not lock 2 minutes
        if ok and not tester:
            return "who"
        # per-IP only: the 'testing' status already makes a hand-back one-shot, and the
        # machine's own 2-minute report window must not block trying the fixed machine
        if (held := _qr_throttle(conn, m["id"], ip, per_machine=False)):
            return held
        svc.audit(conn, user, "qr_report", "machine", m["id"], None, "handback", comment=tester or None, ip=ip)
        conn.commit()
    finally:
        conn.close()
    done, err = hand_back(t["id"], ok, reason, user, ip)
    if done and ok:
        svc.add_comment(t["id"], user, "tried from the QR sticker - works fine - " + tester)
    return ("tested" if ok else "back") if done else (err or "generic")


def tell_again_signed(ticket_id, user, body, files=None):
    """A signed-in worker (Easy Report) reports a machine that is already open: the note and
    the photo / voice go on the open ticket instead of being dropped. The technician is rung
    at most once per 2 minutes per ticket, so a crowd of taps is one bell. -> files saved."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime(_TS)
    conn = get_db()
    try:
        quiet = conn.execute("SELECT 1 FROM mnt_comments WHERE ticket_id=? AND body LIKE ? AND created_at>=? "
                             "LIMIT 1", (ticket_id, "reported again%", cutoff)).fetchone() is not None
    finally:
        conn.close()
    n = svc.save_attachments(files, "ticket", ticket_id, "issue", user) if files else 0
    _tell_again(ticket_id, user, ("reported again: " + (body or "").strip())[:600], bell=not quiet, easy=True)
    return n


# Shift letters from the clock: mnt_settings.shift_starts = the start times (Cairo, HH:MM) of
# shifts A, B, C in that order (A may be the night shift). Before the earliest start of the
# day it is still the shift that started latest the evening before.
SHIFT_DEFAULT = "07:00,15:00,23:00"


def parse_shift_starts(value):
    """'23:00,07:00,15:00' -> [1380, 420, 900] (typed order = A, B, C; 1-3 distinct times) | None when invalid."""
    out = []
    for part in str(value or "").split(","):
        mt = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", part)
        if not mt or int(mt.group(1)) > 23 or int(mt.group(2)) > 59:
            return None
        out.append(int(mt.group(1)) * 60 + int(mt.group(2)))
    return out if 1 <= len(out) <= 3 and len(set(out)) == len(out) else None


def current_shift(conn, now=None):
    """'A' / 'B' / 'C' for the local (Cairo) time `now` (default: the clock)."""
    from app.timefmt import now_local
    starts = parse_shift_starts(svc._setting(conn, "shift_starts", SHIFT_DEFAULT)) \
        or parse_shift_starts(SHIFT_DEFAULT)
    now = now or now_local()
    mins = now.hour * 60 + now.minute
    # the latest start at or before now; none yet today -> the latest start overall (wraps midnight)
    started = [st for st in starts if st <= mins] or starts
    return "ABC"[starts.index(max(started))]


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
    finally:
        conn.close()
    fault = ensure_diagnosis(tid, user, ip)
    rid, err = svc.create_request(tid, clean, fault, "urgent" if t["production_stopped"] else "normal",
                                  user, ip)
    if err:
        return rid, err
    # the ticket now waits for approval / stock: nobody's clock may keep running on it
    pause_work(tid, user, ip, reason="parts", everyone=True)
    return rid, ""


def ensure_diagnosis(tid, user, ip=None):
    """'Start work' goes straight to repair with no diagnosis; a parts request needs one, so
    the minimal one (fault = the reported fault, cause unknown) is added. -> the fault text."""
    conn = get_db()
    try:
        t = _ticket(conn, tid)
        has_diag = conn.execute("SELECT 1 FROM mnt_diagnosis WHERE ticket_id=?", (tid,)).fetchone()
        fc = _code(conn, t["fault_code_id"], "symptom") if t["fault_code_id"] else None
        fault = _name(fc, "en") if fc else (t["description"] or "")[:200]
    finally:
        conn.close()
    if not has_diag:
        svc.add_diagnosis(tid, {"fault_found": fault, "root_cause": "unknown", "spare_needed": 1}, user, ip)
    return fault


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
        fresh = _labour_total(conn, tid, since=t["repair_done_at"], unpaid=True)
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


def stop_for_finish(ticket_id):
    """The ticket page's "Complete repair": end every open session as finish_work does.
    -> this cycle's not-yet-charged minutes (0 if the ticket is not in repair)."""
    if (tid := _as_ticket_id(ticket_id)) is None:
        return 0
    conn = get_db()
    try:
        t = _ticket(conn, tid)
        if not t or t["status"] != "repair":
            return 0
        _end_sessions(conn, _open_sessions(conn, ticket_id=tid), "finish")
        fresh = _labour_total(conn, tid, since=t["repair_done_at"], unpaid=True)
        conn.execute("UPDATE mnt_tickets SET labour_min=? WHERE id=?", (_labour_total(conn, tid), tid))
        conn.commit()
        return fresh
    finally:
        conn.close()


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


def history_since(conn):
    """The oldest ticket date: the reports read every older record, not only the screen's."""
    r = conn.execute("SELECT MIN(created_at) d FROM mnt_tickets WHERE is_active=1").fetchone()
    return r["d"] if r else None


def top_parts(conn, f, limit=50, money=False):
    """Most replaced parts, net of returns. value only when money=True.
    Every spare movement is history already: services.issue_parts (the old ticket flow and
    the screen's) writes ticket_id + machine_id; a movement booked to a machine with no
    ticket counts too, placed where that machine stands now."""
    w, args = _where(f, "t.created_at")
    rows = conn.execute(
        "SELECT s.id spare_id, s.code, s.name, s.uom, -SUM(t.qty) qty, "
        "-SUM(t.qty*COALESCE(t.unit_cost, s.avg_cost, 0)) value, "
        "COUNT(DISTINCT t.ticket_id) tickets, COUNT(DISTINCT t.machine_id) machines "
        "FROM (SELECT mv.spare_id, mv.qty, mv.unit_cost, mv.ticket_id, mv.created_at, "
        "COALESCE(tk.machine_id, mv.machine_id) machine_id, "
        "CASE WHEN tk.id IS NULL THEN mm.area ELSE tk.area END area, "
        "CASE WHEN tk.id IS NULL THEN mm.line_no ELSE tk.line_no END line_no "
        "FROM mnt_stock_movements mv LEFT JOIN mnt_tickets tk ON tk.id=mv.ticket_id "
        "LEFT JOIN mnt_machines mm ON mm.id=mv.machine_id "
        "WHERE mv.type IN ('issue','return') AND (mv.ticket_id IS NOT NULL OR mv.machine_id IS NOT NULL)) t "
        "JOIN mnt_machines m ON m.id=t.machine_id JOIN mnt_spare_parts s ON s.id=t.spare_id "
        "WHERE 1=1" + w +
        " GROUP BY s.id, s.code, s.name, s.uom HAVING -SUM(t.qty) > 0 "
        "ORDER BY -SUM(t.qty) DESC, s.code LIMIT ?", (*args, int(limit))).fetchall()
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
        # old = a ticket from before fault codes (or TC Terminal): grouped by its old category
        out.append({"fault_code_id": r["fault_code_id"], "category": r["cat"], "old": 0 if fc else 1,
                    "code": fc["code"] if fc else None, "icon": fc["icon"] if fc else "",
                    "label": _name(fc, lang) if fc else (r["cat"] or "other"),
                    "n": r["n"], "machines": r["machines"], "stopped": r["stopped"] or 0,
                    "labour_min": r["labour_min"] or 0})
    return out


def tech_time(conn, f, limit=200):
    """Per technician over resolved/closed tickets: tickets, hands-on minutes, average (MTTR).
    Minutes = mnt_labour (screen taps + manual entries). An older ticket with NO mnt_labour
    row at all adds an estimate (est_min): repair start -> repair done, max STALE_HOURS,
    credited to its assigned technician. A ticket is never counted both ways."""
    w, args = _where(f, "l.started_at")
    users = conn.execute("SELECT id, username, full_name FROM users").fetchall()
    names = {r["id"]: r["full_name"] for r in users}
    out = {}
    for r in conn.execute(
            "SELECT l.user_id, MAX(l.username) username, COUNT(DISTINCT l.ticket_id) tickets, "
            "COALESCE(SUM(l.minutes),0) minutes "
            "FROM mnt_labour l JOIN mnt_tickets t ON t.id=l.ticket_id "
            "LEFT JOIN mnt_machines m ON m.id=t.machine_id "
            "WHERE l.ended_at IS NOT NULL AND t.status IN ('resolved','closed')" + w +
            " GROUP BY l.user_id", tuple(args)).fetchall():
        out[r["user_id"]] = {"user_id": r["user_id"], "username": r["username"],
                             "name": names.get(r["user_id"]) or r["username"], "tickets": r["tickets"],
                             "minutes": r["minutes"], "est_min": 0, "est_tickets": 0}
    # assigned_to holds a full name or a username (review_assign / start_work): match a unique one
    by_name = {}
    for u in users:
        by_name.setdefault((u["username"] or "").strip().lower(), []).append(u)
        if (u["full_name"] or "").strip().lower() != (u["username"] or "").strip().lower():
            by_name.setdefault((u["full_name"] or "").strip().lower(), []).append(u)
    w, args = _where(f, "t.repair_started_at")
    for t in conn.execute(
            "SELECT t.assigned_to, t.repair_started_at, t.repair_done_at FROM mnt_tickets t "
            "LEFT JOIN mnt_machines m ON m.id=t.machine_id "
            "WHERE t.is_active=1 AND t.status IN ('resolved','closed') AND t.assigned_to IS NOT NULL "
            "AND t.assigned_to<>'' AND t.repair_started_at IS NOT NULL AND t.repair_done_at IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM mnt_labour l WHERE l.ticket_id=t.id)" + w, tuple(args)).fetchall():
        mins = min(_mins(t["repair_started_at"], t["repair_done_at"]), STALE_HOURS * 60)
        if mins <= 0:
            continue
        who = t["assigned_to"].strip()
        hit = by_name.get(who.lower(), [])
        u = hit[0] if len(hit) == 1 else None
        key = u["id"] if u else "name:" + who.lower()
        d = out.setdefault(key, {"user_id": u["id"] if u else None, "username": u["username"] if u else None,
                                 "name": (u["full_name"] or u["username"]) if u else who,
                                 "tickets": 0, "minutes": 0, "est_min": 0, "est_tickets": 0})
        d["tickets"] += 1
        d["minutes"] += mins
        d["est_min"] += mins
        d["est_tickets"] += 1
    rows = sorted(out.values(), key=lambda d: (-d["minutes"], (d["name"] or "").lower()))[:int(limit)]
    for d in rows:
        d["avg_min"] = round(d["minutes"] / d["tickets"], 1) if d["tickets"] else 0
    return rows


# --------------------------------------------------------------------------
# technician time typed by a supervisor (the technician has no phone at the machine)
# --------------------------------------------------------------------------
MANUAL_MAX_MIN = 720


def technicians(conn):
    """Active users who hold maint_technician by their role or an extra grant (not via '*')."""
    from app.security import user_permissions
    return [{"id": r["id"], "username": r["username"], "name": r["full_name"] or r["username"]}
            for r in conn.execute("SELECT id, username, full_name, role, extra_perms FROM users "
                                  "WHERE is_active=1 ORDER BY full_name, username").fetchall()
            if "maint_technician" in user_permissions(dict(r))]


def _post_labour_cost(conn, ticket_id, minutes, user, ip):
    """Labour cost straight onto the ticket (minutes < 0 reverses), as repair_proof does."""
    rate = svc.wf.num(conn, "labour_rate_per_hour")
    if rate > 0 and minutes:
        conn.execute("UPDATE mnt_tickets SET cost=COALESCE(cost,0)+? WHERE id=?",
                     (round(minutes / 60.0 * rate, 2), ticket_id))
        svc.audit(conn, user, "labour_cost", "ticket", ticket_id, None,
                  f"{minutes / 60.0:.2f}h x {rate} (manual)", ip=ip)


def _charged_at_finish(t, started_at):
    """finish_work charges sessions started at/after the last finish, while the ticket can
    still be finished; any other manual entry gets its cost posted when it is typed."""
    return (t["status"] in OPEN_TICKET_STATUSES and t["status"] != "testing"
            and started_at >= (t["repair_done_at"] or ""))


def manual_entries(conn, ticket_id):
    return [dict(r) for r in conn.execute(
        "SELECT l.id, l.user_id, l.username, l.started_at, l.minutes, l.note, l.added_by, u.full_name "
        "FROM mnt_labour l LEFT JOIN users u ON u.id=l.user_id "
        "WHERE l.ticket_id=? AND l.source='manual' ORDER BY l.started_at DESC, l.id DESC",
        (ticket_id,)).fetchall()]


def add_manual_time(ticket_id, tech_id, minutes, day, note, user, ip=None):
    """-> (labour_id, err). Minutes 1..720 on a day from a year ago to today (Cairo may be
    a day ahead of UTC); counted in the ticket's labour_min and in tech_time."""
    if (tid := _as_ticket_id(ticket_id)) is None or not (user or {}).get("id"):
        return None, "bad_ticket_id"
    try:
        mins = int(str(minutes).strip())
    except (TypeError, ValueError):
        return None, "bad_minutes"
    if not 1 <= mins <= MANUAL_MAX_MIN:
        return None, "bad_minutes"
    try:
        d = datetime.strptime(str(day or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None, "bad_date"
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    if not today - timedelta(days=366) <= d <= today + timedelta(days=1):
        return None, "bad_date"
    conn = get_db()
    try:
        t = _ticket(conn, tid)
        if not t or not t["is_active"]:
            return None, "ticket_not_found"
        if t["status"] not in SCREEN_STATUSES:
            return None, "wrong_status"
        tech = next((x for x in technicians(conn) if x["id"] == _as_ticket_id(tech_id)), None)
        if not tech:
            return None, "bad_technician"
        start = d.strftime(_TS)
        paid = not _charged_at_finish(t, start)
        cur = conn.execute(
            "INSERT INTO mnt_labour (ticket_id,user_id,username,started_at,ended_at,minutes,end_reason,"
            "source,note,added_by,created_at) VALUES (?,?,?,?,?,?,?,'manual',?,?,?)",
            (tid, tech["id"], tech["username"], start, (d + timedelta(minutes=mins)).strftime(_TS), mins,
             "manual_paid" if paid else "manual", (note or "").strip()[:300] or None, user["id"], _now()))
        if paid:
            _post_labour_cost(conn, tid, mins, user, ip)
        conn.execute("UPDATE mnt_tickets SET labour_min=? WHERE id=?", (_labour_total(conn, tid), tid))
        svc.audit(conn, user, "labour_manual_add", "ticket", tid, None,
                  "%s %d min %s" % (tech["username"], mins, d.strftime("%Y-%m-%d")), ip=ip)
        conn.commit()
        return cur.lastrowid, ""
    finally:
        conn.close()


def delete_manual_time(labour_id, ticket_id, user, ip=None):
    """Only the user who typed a manual entry may delete it. -> (ok, err)"""
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM mnt_labour WHERE id=? AND ticket_id=? AND source='manual'",
                         (_as_ticket_id(labour_id), _as_ticket_id(ticket_id))).fetchone()
        if not r:
            return False, "not_found"
        if r["added_by"] != (user or {}).get("id"):
            return False, "not_yours"
        t = _ticket(conn, r["ticket_id"])
        # its cost was posted when typed, or by the first finish after it was typed
        # shortcut: reversed at today's rate; if the rate changed since, the difference stays
        if r["end_reason"] == "manual_paid" or (t["repair_done_at"] or "") >= (r["created_at"] or "~"):
            _post_labour_cost(conn, r["ticket_id"], -(r["minutes"] or 0), user, ip)
        conn.execute("DELETE FROM mnt_labour WHERE id=?", (r["id"],))
        conn.execute("UPDATE mnt_tickets SET labour_min=? WHERE id=?",
                     (_labour_total(conn, r["ticket_id"]), r["ticket_id"]))
        svc.audit(conn, user, "labour_manual_delete", "ticket", r["ticket_id"],
                  "%s %s min" % (r["username"], r["minutes"]), None, ip=ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


# --------------------------------------------------------------------------
# the factory's own fault codes: Excel/CSV import + export, codes from history
# --------------------------------------------------------------------------
FC_COLS = ("kind", "code", "group", "name_en", "name_ar", "name_tr", "active", "terminal_fault")
FC_REQUIRED = ("kind", "code", "group", "name_en")
FC_IMPORT_MAX = 2000
_FC_CODE = re.compile(r"[a-z0-9_]{2,40}")
_TERM = re.compile(r"\d{1,9}")
_YES = ("", "1", "yes", "y", "true", "on", "نعم", "evet")
_NO = ("0", "no", "n", "false", "off", "لا", "hayır", "hayir")
# Error key -> English. The page shows the mf.* translation; the English is the fallback.
FCI_MSG = {
    "mf.fci_no_header": "No header row with: kind, code, group, name_en",
    "mf.fci_too_many": "Too many rows (max 2000)",
    "mf.fci_empty": "No rows to import",
    "mf.fci_bad_kind": "kind must be symptom or cause",
    "mf.fci_bad_code": "code: 2-40 small letters, numbers or _",
    "mf.fci_dup_code": "This code is twice in the file",
    "mf.fci_kind_change": "This code exists with the other kind",
    "mf.fci_bad_group": "group is not a known category",
    "mf.fci_no_name": "name_en is empty",
    "mf.fci_bad_active": "active must be 1 or 0",
    "mf.fci_bad_terminal": "terminal_fault must be a number, symptoms only",
    "mf.fci_dup_terminal": "This terminal fault number is on another code",
}


def export_fault_codes(conn):
    """Every code as FC_COLS dicts (what import_fault_codes reads back)."""
    return [{"kind": r["kind"], "code": r["code"], "group": r["grp"] or "", "name_en": r["name_en"] or "",
             "name_ar": r["name_ar"] or "", "name_tr": r["name_tr"] or "",
             "active": 1 if r["is_active"] else 0, "terminal_fault": r["ext_key"] or ""}
            for r in conn.execute("SELECT * FROM mnt_fault_codes ORDER BY kind DESC, sort, id").fetchall()]


def _fci_err(errors, row, key, val=""):
    errors.append({"row": row, "key": key, "en": FCI_MSG[key], "val": str(val)[:60]})


def import_fault_codes(conn, rows, user=None, ip=None):
    """Grid from app.tabular.read_grid -> (summary, errors). Upserts by code, never deletes.
    Any error -> nothing is written (every row is checked before the first write)."""
    errors = []
    hdr_i = next((i for i, r in enumerate(rows) if any((c or "").strip() for c in r)), None)
    col = {}
    if hdr_i is not None:
        for j, h in enumerate(rows[hdr_i]):
            col.setdefault((h or "").strip().lower(), j)
    if hdr_i is None or any(h not in col for h in FC_REQUIRED):
        _fci_err(errors, (hdr_i or 0) + 1, "mf.fci_no_header")
        return None, errors
    has_term = "terminal_fault" in col
    data = [(i + 1, r) for i, r in enumerate(rows[hdr_i + 1:], start=hdr_i + 1)
            if any((c or "").strip() for c in r)]
    if len(data) > FC_IMPORT_MAX:
        _fci_err(errors, len(rows), "mf.fci_too_many", len(data))
        return None, errors
    if not data:
        _fci_err(errors, hdr_i + 1, "mf.fci_empty")
        return None, errors
    have = {r["code"]: r for r in conn.execute("SELECT * FROM mnt_fault_codes").fetchall()}
    terms = {c: r["ext_key"] for c, r in have.items() if r["ext_key"]}   # code -> terminal no after import
    parsed, seen = [], set()
    for n, r in data:
        def cell(h):
            j = col.get(h)
            return (r[j] or "").strip() if j is not None and j < len(r) else ""
        kind, code, grp = cell("kind").lower(), cell("code").lower(), cell("group").lower()
        bad = len(errors)
        if kind not in ("symptom", "cause"):
            _fci_err(errors, n, "mf.fci_bad_kind", kind)
        if not _FC_CODE.fullmatch(code):
            _fci_err(errors, n, "mf.fci_bad_code", code)
        elif code in seen:
            _fci_err(errors, n, "mf.fci_dup_code", code)
        elif code in have and kind in ("symptom", "cause") and have[code]["kind"] != kind:
            _fci_err(errors, n, "mf.fci_kind_change", code)
        seen.add(code)
        if kind in ("symptom", "cause") and grp not in (ISSUE_CATEGORIES if kind == "symptom" else ROOT_CAUSES):
            _fci_err(errors, n, "mf.fci_bad_group", grp)
        if not cell("name_en"):
            _fci_err(errors, n, "mf.fci_no_name")
        act = cell("active").lower()
        if act not in _YES and act not in _NO:
            _fci_err(errors, n, "mf.fci_bad_active", act)
        term = cell("terminal_fault")
        if term and (not _TERM.fullmatch(term) or kind != "symptom"):
            _fci_err(errors, n, "mf.fci_bad_terminal", term)
        if len(errors) > bad:
            continue
        if has_term:
            term = str(int(term)) if term else None
            if term:
                terms[code] = term
            else:
                terms.pop(code, None)
        parsed.append((n, {"code": code, "kind": kind, "grp": grp, "name_en": cell("name_en")[:80],
                           "name_ar": cell("name_ar")[:80] or None, "name_tr": cell("name_tr")[:80] or None,
                           "is_active": 0 if act in _NO else 1,
                           "ext_key": term if has_term else (have[code]["ext_key"] if code in have else None)}))
        for h, k in (("name_ar", "name_ar"), ("name_tr", "name_tr"), ("active", "is_active")):
            if h not in col and code in have:   # a column left out of the file keeps what is saved
                parsed[-1][1][k] = have[code][k]
    owners = {}
    for c, t in terms.items():
        owners.setdefault(t, []).append(c)
    for n, p in parsed:
        if p["ext_key"] and len(owners.get(p["ext_key"], ())) > 1:
            _fci_err(errors, n, "mf.fci_dup_terminal", p["ext_key"])
    if errors:
        return None, errors
    added = updated = same = 0
    keys = ("grp", "name_en", "name_ar", "name_tr", "is_active", "ext_key")
    for _n, p in parsed:
        old = have.get(p["code"])
        if old is None:
            conn.execute("INSERT INTO mnt_fault_codes (code,kind,grp,name_en,name_ar,name_tr,sort,is_active,"
                         "ext_key,created_at) VALUES (?,?,?,?,?,?,100,?,?,?)",
                         (p["code"], p["kind"], p["grp"], p["name_en"], p["name_ar"], p["name_tr"],
                          p["is_active"], p["ext_key"], _now()))
            added += 1
        elif any((old[k] if old[k] != "" else None) != p[k] for k in keys):
            conn.execute("UPDATE mnt_fault_codes SET grp=?, name_en=?, name_ar=?, name_tr=?, is_active=?, "
                         "ext_key=? WHERE id=?", tuple(p[k] for k in keys) + (old["id"],))
            updated += 1
        else:
            same += 1
    summary = {"added": added, "updated": updated, "same": same}
    svc.audit(conn, user, "fault_code_import", "fault_code", 0, None,
              "+%d ~%d =%d" % (added, updated, same), ip=ip)
    conn.commit()
    return summary, []


_AR = re.compile(r"[؀-ۿ]")


def _title(desc):
    """A ticket description -> its short 'title': first line, before ' - ' / ' (TC Terminal'."""
    lines = (desc or "").strip().splitlines()
    t = (lines[0] if lines else "").split(" (TC Terminal", 1)[0].split(" - ", 1)[0]
    return re.sub(r"\s+", " ", t).strip(" .,:;-")[:60]


def history_titles(conn, limit=12, scan=5000):
    """Most frequent titles of tickets with no fault code yet, each with a suggested new code.
    shortcut: reads only the newest `scan` tickets; enough to show habits, not an all-time count."""
    have = conn.execute("SELECT code, name_en, name_ar, name_tr FROM mnt_fault_codes").fetchall()
    codes = {r["code"] for r in have}
    known = {(r[k] or "").strip().lower() for r in have for k in ("name_en", "name_ar", "name_tr")}
    counts = {}
    for r in conn.execute("SELECT issue_category, description FROM mnt_tickets WHERE fault_code_id IS NULL "
                          "AND is_active=1 ORDER BY id DESC LIMIT ?", (int(scan),)).fetchall():
        title = _title(r["description"])
        if len(title) < 3 or title.lower() in known:
            continue
        cat = r["issue_category"] if r["issue_category"] in ISSUE_CATEGORIES else "other"
        d = counts.setdefault((cat, title.lower()), {"category": cat, "title": title, "n": 0})
        d["n"] += 1
    out = sorted(counts.values(), key=lambda d: (-d["n"], d["title"].lower()))[:limit]
    for d in out:
        ar = bool(_AR.search(d["title"]))
        slug = "" if ar else re.sub(r"[^a-z0-9]+", "_", d["title"].lower()).strip("_")[:40]
        d.update(code=slug if _FC_CODE.fullmatch(slug) and slug not in codes else "",
                 name_en="" if ar else d["title"], name_ar=d["title"] if ar else "")
    return out

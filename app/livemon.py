"""Live monitor (owner, 2026-12-26): who is on the system, where, doing what, and
how the server feels, for super admins only (/admin/live).

One after_request hook sees every request and keeps the live picture in memory:
the monitor asks every 3 s and that never costs a database scan. A background
thread writes what happened to the database every FLUSH_SECONDS:

  live_events   one row per page opened / action / sign-in / refusal, KEEP_DAYS days
  live_days     one row per person per day (visits, minutes, pages, actions), kept

The first time it runs, backfill() writes the KEEP_DAYS days before the monitor from
the system's own records. Those days have no minutes, pages or refusals: nobody noted them,
and one visit a day: records alone cannot tell a screen left open from coming back.

"Online" = a screen of theirs is open and visible: every page asks /chat/unread
each 20 s while it is visible, and that request's Referer says which page it is.

Never recorded: the anonymous channels (ethics reports, surveys, exit survey),
what is written in chat, the address of a page beyond its name and record number.

shortcut: memory of ONE server process (Render runs one worker with threads);
with more workers each would show its own people: move `_people` to the database then.
"""
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import current_app, g, request, session
from flask.globals import request_ctx

from app.hrm.time.options import client_ip
from app.timefmt import TZ

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,
    username  TEXT,
    kind      TEXT NOT NULL,
    act       TEXT,
    page      TEXT,
    ref       TEXT,
    note      TEXT,
    ip        TEXT,
    device    TEXT
);
CREATE INDEX IF NOT EXISTS ix_live_events_at ON live_events(at);
CREATE INDEX IF NOT EXISTS ix_live_events_user ON live_events(username, at);
CREATE TABLE IF NOT EXISTS live_days (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    username  TEXT NOT NULL,
    day       TEXT NOT NULL,
    first_at  TEXT,
    last_at   TEXT,
    visits    INTEGER DEFAULT 0,
    minutes   INTEGER DEFAULT 0,
    views     INTEGER DEFAULT 0,
    actions   INTEGER DEFAULT 0,
    refused   INTEGER DEFAULT 0,
    UNIQUE(username, day)
);
"""

ONLINE_SECONDS = 75        # three missed 20 s polls and a bit: the screen is closed
IDLE_SECONDS = 300         # open screen, nothing clicked for this long
VISIT_GAP = 1800           # back after this long = a new visit
FLUSH_SECONDS = 20
KEEP_DAYS = 60
FEED_MAX = 400

# ---------------------------------------------------------------- where is it?
ROOMS = ("procurement", "maintenance", "warehouse", "factory", "orders",
         "hr", "home", "reports", "talk")
_ROOM_OF = {
    "approvals": "procurement", "proc_aging": "procurement", "proc_bottleneck": "procurement",
    "maintenance": "maintenance", "warehouse": "warehouse",
    "production": "factory", "smartfactory": "factory", "mes": "factory", "cutroom": "factory",
    "quality": "factory", "wash": "factory", "gio": "factory",
    "orders": "orders", "plm": "orders", "planning": "orders", "costing": "orders",
    "trace": "orders", "shipping": "orders", "compliance": "orders",
    "people": "hr", "probation": "hr",
    "bi": "reports", "intelligence": "reports", "reports_hub": "reports", "governance": "reports",
    "calls": "talk", "chat": "talk",
}


def room_of(endpoint):
    bp = (endpoint or "").split(".")[0]
    return "hr" if bp.startswith("hrm") else _ROOM_OF.get(bp, "home")


# Anonymous by promise: a time next to a name would undo it. Nothing is kept.
_ANON = re.compile(r"^(hrm_cmpl\.ethics|hrm_engage\.survey|hrm_exit\.me_exit_survey|hrm_safety\.report)")
# Confidential: shown as "HR", never which page or what was done.
_PRIVATE = ("hrm_er.",)

# url argument -> what record the page is about: (kind, SQL for its number)
_REFS = {
    ("approvals", "pr_id"): ("pr", "SELECT pr_no AS n FROM pr_requests WHERE id=?"),
    ("maintenance", "tid"): ("tk", "SELECT ticket_no AS n FROM mnt_tickets WHERE id=?"),
    ("maintenance", "mid"): ("mc", "SELECT code AS n FROM mnt_machines WHERE id=?"),
}
_REF_SQL = {k: sql for k, sql in _REFS.values()}
_REF_PAGE = {"pr": "live.pg.pr", "tk": "live.pg.tk", "mc": "live.pg.mc"}
_names = {}                # "pr:143" -> "PR-2026-000143"
_nav = {"map": None, "paths": None}


def _nav_maps():
    """endpoint -> menu name, and path -> menu name for the pages below it."""
    if _nav["map"] is None:
        from app.navigation import NAV
        by_ep = {}
        for sec in NAV:
            for it in sec["items"]:
                by_ep.setdefault(it[3], it[1])
        for generic in ("main.module", "hrm.desk"):      # one endpoint, many pages
            by_ep.pop(generic, None)
        by_ep["admin.live"] = "live.title"
        paths = [(r.rule.rstrip("/"), by_ep[r.endpoint]) for r in current_app.url_map.iter_rules()
                 if r.endpoint in by_ep and not r.arguments and len(r.rule) > 1]
        _nav["paths"] = sorted(paths, key=lambda p: -len(p[0]))
        _nav["map"] = by_ep
    return _nav["map"], _nav["paths"]


def page_of(endpoint, args, path):
    """(page name key, "pr:143" or "")"""
    if endpoint.startswith(_PRIVATE):
        return "live.room.hr", ""
    bp = endpoint.split(".")[0]
    for a in (args or {}):
        hit = _REFS.get((bp, a))
        if hit and args[a] < 2 ** 31:           # a bigger number is no record, and PostgreSQL refuses it
            return _REF_PAGE[hit[0]], "%s:%s" % (hit[0], args[a])
    by_ep, paths = _nav_maps()
    if endpoint in by_ep:
        return by_ep[endpoint], ""
    for base, key in paths:
        if path.startswith(base + "/"):
            return key, ""
    return "live.room." + room_of(endpoint), ""


# ------------------------------------------------------------ what did they do?
def _acts(prefix, text):
    return {prefix + "." + e: "live.do." + k for e, k in (p.split("=") for p in text.split())}


ACTS = dict(
    _acts("approvals", "create=pr_new submit=pr_submit edit_save=pr_edit approve=pr_sign bulk_sign=pr_sign "
          "reject=pr_reject porev_propose=po_edit porev_sign=decide po_cancel=po_cancel po_promised=transit "
          "item_request_approve=item items_new=item items_edit=item reopen_rejected=reopen attach_ejr=attach "
          "send_back=pr_back price=pr_price add_quote=quote choose_quote=quote_pick "
          "award_quote_line=quote_pick issue_rfq=rfq issue_po=po email_po=po_mail revise_po=po_edit "
          "receive=grn issue_from_stock=issue add_invoice=invoice add_payment=pay add_comment=comment "
          "attach=attach hold=hold resume=resume cancel=cancel close=close remind_signer=remind "
          "warehouse_revise=wh_check mark_in_transit=transit create_vendor=vendor item_request_create=item"),
    **_acts("maintenance", "ticket_new=tk_new ticket_assign=tk_assign ticket_take=tk_take ticket_work=tk_work "
            "ticket_diagnosis=tk_diag ticket_repair=tk_repair ticket_test=tk_test ticket_close=tk_close "
            "ticket_reopen=tk_reopen ticket_comment=comment ticket_attach=attach ticket_request_parts=tk_parts "
            "machine_report=tk_new machine_work=tk_work machine_close=tk_close pm_complete=pm "
            "request_issue=issue approval_decide=decide spare_receive=stock_in spare_adjust=stock_adj"),
    **_acts("warehouse", "receive_post=stock_in issue_post=issue issue_internal=issue adjust=stock_adj "
            "issue_all_reserved=issue allocation_issue=issue count_approve=count"),
    **_acts("chat", "send=msg upload=msg share=share start=msg"),
    **_acts("calls", "start=call join=call"),
    **_acts("garamento", "chat=ai market_research=market market_research_bulk=market"),
    **{"intelligence.assistant_ask": "live.do.ai", "gio.assist_ask_api": "live.do.ai"})

# actions the audit trail already names (log_audit) -> (kind, what)
_AUDIT = {
    "login": ("in", "live.do.in"), "logout": ("out", "live.do.out"),
    "login_failed": ("fail", "live.do.fail"), "login_locked": ("lock", "live.do.lock"),
    "login_blocked": ("lock", "live.do.blocked"),
    "user_create": ("do", "live.do.user_new"), "users_import": ("do", "live.do.user_new"),
    "user_edit": ("do", "live.do.user_edit"), "user_toggle": ("do", "live.do.user_edit"),
    "role_save": ("do", "live.do.role"), "role_delete": ("do", "live.do.role"),
    "password_change": ("do", "live.do.pw"), "passkey_register": ("do", "live.do.passkey"),
    "signature_save": ("do", "live.do.sig"), "signature_quick": ("do", "live.do.sig"),
    "backup_download": ("do", "live.do.backup"), "report_export": ("do", "live.do.export"),
    "maintenance_on": ("do", "live.do.maint_on"), "maintenance_off": ("do", "live.do.maint_off"),
    "sso_launch": ("do", "live.do.sso"),
}

# What the system's own records call an action, for the days before the monitor.
# Only a step a person takes: what follows from it by itself is not listed.
def _past(text):
    return {a: "live.do." + k for a, k in (p.split("=") for p in text.split())}


_PAST_PR = _past(
    "created=pr_new submitted=pr_submit edited=pr_edit reviewed=pr_sign approved=pr_sign endorsed=pr_sign "
    "rejected=decide sent_back=pr_back priced=pr_price quote_added=quote quote_chosen=quote_pick "
    "quote_line_awarded=quote_pick rfq_issued=rfq po_issued=po po_emailed=po_mail po_revised=po_edit "
    "po_revision_requested=po_edit po_revision_signed=decide po_revision_rejected=decide po_cancelled=po_cancel "
    "po_promised=transit marked_in_transit=transit shipment_updated=transit goods_received=grn "
    "issued_from_stock=issue met_from_stock=issue invoice_added=invoice payment=pay comment=comment "
    "attachment=attach ejr_attached=attach held=hold resumed=resume reopened=reopen cancelled=cancel closed=close "
    "reminder=remind warehouse_revised=wh_check item_request_approved=item item_request_rejected=item "
    "quote_edited=quote quote_removed=quote rfq_edited=rfq goods_rejected=save invoice_voided=save "
    "payment_reversed=save receipt_reversed=save returned_after_receipt=save stock_issue_reversed=save")
_PAST_MNT = _past(
    "ticket_create=tk_new ticket_assign=tk_assign ticket_reassign=tk_assign ticket_status=tk_work "
    "labour_start=tk_work diagnosis_add=tk_diag repair_complete=tk_repair test_record=tk_test test_failed=tk_test "
    "ticket_close=tk_close ticket_reopen=tk_reopen request_create=tk_parts parts_issue=issue "
    "approval_approve=decide approval_reject=decide approval_return=decide stock_receive=stock_in "
    "stock_adjust=stock_adj pm_complete=pm ticket_cancel=save ticket_reject=save request_cancel=save "
    "request_resubmit=save parts_received=save parts_return=save labour_stop=save")
# the system moves a fault to these by itself, in the name of whoever received the part
_PAST_AUTO = ("spare_required", "waiting_stock", "waiting_approval", "approved_issue", "parts_issued")
# One press, two records: the first names it, unless it is only what the second one does on the way.
_PAST_WEAK = {("live.do.tk_work", None), ("live.do.save", None), ("live.do.pr_price", "live.do.quote_pick"),
              ("live.do.grn", "live.do.po_edit")}
_PAST_WH = _past("purchase_receiving=stock_in issue=issue adjustment=stock_adj")

# -------------------------------------------------------------------- memory
_lock = threading.Lock()
_people = {}                       # username -> live state
_feed = deque(maxlen=FEED_MAX)     # newest last
_beats = deque(maxlen=4000)        # (seq, time, ms, bad): every request the server answered
_slow = {}                         # endpoint -> deque of page times (ms)
_pending = []                      # events not written yet
_days = {}                         # (username, day) -> counters not written yet
_n = {"feed": int(time.time()), "beat": 0}      # line numbers go on above those from before a restart
_t = {"boot": time.time(), "flush": 0.0, "fill": 0.0, "purge": "", "users": 0.0, "db_at": 0.0, "db_ms": None}
_users = {}                        # username -> {name, role, label}
_logins = {}                       # what people type at sign-in -> username


def _utc(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _day(t):
    return datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%d")


def _device():
    ua = request.user_agent.string or ""
    if re.search(r"iPad|Tablet|Android(?!.*Mobile)", ua):
        return "tablet"
    return "phone" if re.search(r"Mobi|iPhone|Android", ua) else "computer"


def _event(now, username, kind, act="", page="", ref="", note="", ip="", device=""):
    _n["feed"] += 1
    ev = {"id": _n["feed"], "t": now, "u": username or "", "k": kind, "a": act or "", "p": page or "",
          "r": ref or "", "n": (note or "")[:200], "ip": ip, "d": device}
    _feed.append(ev)
    _pending.append(ev)
    if len(_pending) > 5000:       # the database is away: keep the newest
        del _pending[:1000]


def _count(username, now, **add):
    c = _days.setdefault((username, _day(now)),
                         {"first": now, "last": now, "visits": 0, "minutes": 0, "views": 0,
                          "actions": 0, "refused": 0})
    c["last"] = now
    for k, v in add.items():
        c[k] += v
    return c


def _touch(username, now):
    """The person's live row; opens a visit when they come (back) in."""
    p = _people.get(username)
    if p is None:
        p = _people[username] = {"seen": now, "active": 0, "since": now, "minute": 0, "page": "", "ref": "",
                                 "room": "home", "at": now, "trail": {}, "device": "", "ip": "", "last_view": None}
        # nobody is known after a restart: flush() asks live_days whether this is a new visit
        _count(username, now)["check"] = True
    elif now - p["seen"] > ONLINE_SECONDS:
        p["since"], p["last_view"] = now, None
        if now - p["seen"] > VISIT_GAP:
            _count(username, now, visits=1)
    return p


def _record(resp):
    ep = request.endpoint or ""
    if ep in ("static", "api.health") or ep.startswith("admin.live"):
        if ep != "admin.live":
            return
    now = time.time()
    ms = (now - g.get("_lm_t0", now)) * 1000
    nav = _is_navigation()
    with _lock:
        _n["beat"] += 1
        _beats.append((_n["beat"], now, round(ms), resp.status_code >= 500))
        if nav and ep:
            _slow.setdefault(ep, deque(maxlen=40)).append((now, ms))
    user = g.get("user")
    if not user or not ep:
        return
    name = user["username"]
    here = None if nav else _referer_page()
    if _ANON.match(ep) or here is False:
        return                                    # not even that they were online at that minute
    page, ref = page_of(ep, request.view_args, request.path)
    kind = act = note = ""
    if resp.status_code >= 500:
        kind, act, note = "err", "live.do.err", g.get("err_code") or ""
    elif request.method == "GET":
        if nav and resp.status_code == 403:
            kind, act = "no", "live.do.denied"
        elif resp.status_code == 200 and "attachment" in (resp.headers.get("Content-Disposition") or ""):
            kind, act = "do", "live.do.download"
        elif nav and resp.status_code == 200 and resp.mimetype == "text/html":
            kind = "view"
    elif request.method == "POST" and (nav or ep in ACTS):
        why = _refusal(resp)
        kind = "do" if why is None else "no"
        act, note = ACTS.get(ep, "live.do.save"), why or ""
    if kind == "do" and g.get("_lm_audited"):
        kind = ""                                 # on_audit() already told it
    if room_of(ep) == "hr":
        note = "" if kind != "err" else note      # HR messages can name people and amounts
        if ep.startswith(_PRIVATE) and kind in ("do", "no"):
            kind = ""
    with _lock:
        p = _touch(name, now)
        p["device"], p["ip"] = _device(), client_ip(request)
        minute = int(now // 60)
        if minute != p["minute"]:
            p["minute"] = minute
            _count(name, now, minutes=1)
        p["seen"] = now
        if here and ep == "chat.unread" and (here[1], here[2]) != (p["page"], p["ref"]):       # another tab came to the front
            p["room"], p["page"], p["ref"], p["at"] = here[0], here[1], here[2], now
        if not kind and not g.get("_lm_audited"):
            return
        if kind == "view" and (page, ref) == (p["page"], p["ref"]) and p["last_view"] == (page, ref):
            return            # a reload (some boards reload themselves), or back on the page after saving
        p["active"] = now
        p["trail"][minute] = p["trail"].get(minute, 0) + 1
        for old in [m for m in p["trail"] if m < minute - 30]:
            del p["trail"][old]
        if not kind:
            return
        if kind == "view":
            p["last_view"] = (page, ref)
            p["room"], p["page"], p["ref"], p["at"] = room_of(ep), page, ref, now
            _count(name, now, views=1)
        else:
            _count(name, now, **({"refused": 1} if kind in ("no", "err") else {"actions": 1}))
        _event(now, name, kind, act, page, ref, note, p["ip"], p["device"])


def _is_navigation():
    mode = request.headers.get("Sec-Fetch-Mode")     # absent on plain http from another computer
    return mode == "navigate" if mode else "text/html" in (request.headers.get("Accept") or "")


def _referer_page():
    """The page a background request comes from: (room, page, ref), None when it is
    not one of ours, False when it is an anonymous one."""
    try:
        path = urlsplit(request.referrer or "").path
        if not path:
            return None
        ep, args = current_app.url_map.bind("").match(path, method="GET")
    except Exception:  # noqa: BLE001 - not one of our pages
        return None
    if _ANON.match(ep):
        return False
    page, ref = page_of(ep, args, path)
    return room_of(ep), page, ref


def _refusal(resp):
    """None when the action went through, else what the person was told ("" = no words)."""
    if g.get("live_refused"):                        # a page that lists its refusals instead of flashing them
        return g.live_refused
    said = (getattr(request_ctx, "flashes", None) or session.get("_flashes") or [])[g.get("_lm_said", 0):]
    if said and said[-1][0] == "error":
        return str(said[-1][1])
    return "" if resp.status_code >= 400 else None


def on_audit(username, action, ip=""):
    """log_audit() names sign-ins, lock-outs and admin changes better than a URL does."""
    try:
        kind, act = _AUDIT.get(action, ("", ""))
        if not kind:
            return
        from flask import has_request_context
        dev = _device() if has_request_context() else ""
        if has_request_context():
            g._lm_audited = True
        now = time.time()
        with _lock:
            _event(now, username, kind, act, "", "", "", ip, dev)
            if kind == "out":
                _people.pop(username, None)
            elif kind == "do":
                _count(username, now, actions=1)
    except Exception:  # noqa: BLE001 - watching must never break a sign-in
        log.debug("live monitor: audit hook failed", exc_info=True)


def init_app(app):
    @app.before_request
    def _live_start():
        g._lm_t0 = time.time()
        if request.method == "POST":
            g._lm_said = len(session.get("_flashes") or ())      # messages from before this request

    @app.after_request
    def _live_record(resp):
        try:
            _record(resp)
            # Only a real server writes (wsgi/run/serve set the flag): a test suite
            # must not find a thread holding its database.
            if app.config.get("PUSH_DISPATCHER") and time.time() - _t["flush"] > FLUSH_SECONDS:
                _t["flush"] = time.time()
                threading.Thread(target=_write, args=(app._db_ready,), daemon=True, name="tc-live-flush").start()
        except Exception:  # noqa: BLE001 - watching must never break a page
            log.debug("live monitor: record failed", exc_info=True)
        return resp


# ------------------------------------------------------------------ database
def ensure_schema(conn):
    """Additive + idempotent (SQLite and PostgreSQL). Called from init_db."""
    conn.executescript(SCHEMA)
    conn.commit()


def _load_users(conn, max_age=60):
    if _users and time.time() - _t["users"] < max_age:
        return
    from app.security import role_label
    fresh, typed = {}, {}
    for r in conn.execute("SELECT id, username, full_name, email, role, is_active FROM users").fetchall():
        fresh[r["username"]] = {"id": r["id"], "name": r["full_name"] or r["username"], "role": r["role"],
                                "label": role_label(r["role"]), "active": bool(r["is_active"])}
        typed[r["username"].lower()] = r["username"]
        if r["email"]:
            typed.setdefault(r["email"].lower(), r["username"])
    for old, new in ((_users, fresh), (_logins, typed)):    # never empty: other threads are reading
        old.update(new)
        for gone in set(old) - set(new):
            old.pop(gone, None)
    _t["users"] = time.time()


def known(typed):
    """The account behind what was typed at sign-in, "" when there is none: people
    type their password in the name box, and that must not end up on a screen."""
    return _logins.get((typed or "").strip().lower(), "")


def flush():
    """Write what is waiting. Own connection: never inside somebody's request."""
    from app.db import get_db
    with _lock:
        events, _pending[:] = _pending[:], []
        days = dict(_days)
        _days.clear()
    if not events and not days:
        return
    conn = None
    try:
        conn = get_db()
        _load_users(conn, 0 if any(e["k"] in ("fail", "lock") for e in events) else 60)
        for i in range(0, len(events), 80):
            part = events[i:i + 80]
            vals = []
            for e in part:
                vals += [_utc(e["t"]), known(e["u"]) if e["k"] in ("fail", "lock") else e["u"], e["k"],
                         e["a"], e["p"], e["r"], e["n"], e["ip"], e["d"]]
            conn.execute("INSERT INTO live_events (at, username, kind, act, page, ref, note, ip, device) VALUES "
                         + ",".join(["(?,?,?,?,?,?,?,?,?)"] * len(part)), tuple(vals))
        for (u, day), c in sorted(days.items()):
            visits = c["visits"]
            if c.get("check"):          # first sight since the server started: a new visit, or the same one?
                last = conn.execute("SELECT MAX(last_at) m FROM live_days WHERE username=?", (u,)).fetchone()["m"]
                visits += 1 if not last or last < _utc(c["first"] - VISIT_GAP) else 0
            conn.execute(
                "INSERT INTO live_days (username, day, first_at, last_at, visits, minutes, views, actions, refused) "
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(username, day) DO UPDATE SET last_at=excluded.last_at, "
                "visits=live_days.visits+excluded.visits, minutes=live_days.minutes+excluded.minutes, "
                "views=live_days.views+excluded.views, actions=live_days.actions+excluded.actions, "
                "refused=live_days.refused+excluded.refused",
                (u, day, _utc(c["first"]), _utc(c["last"]), visits, c["minutes"], c["views"], c["actions"],
                 c["refused"]))
        today = _day(time.time())
        if _t["purge"] != today:
            conn.execute("DELETE FROM live_events WHERE at < ?", (_utc(time.time() - KEEP_DAYS * 86400),))
            _t["purge"] = today
        conn.commit()
    except Exception:  # noqa: BLE001 - keep them for the next round
        log.warning("live monitor: flush failed", exc_info=True)
        with _lock:
            _pending[:0] = events[-4000:]
            for key, c in days.items():
                now = _days.get(key)
                if now is None:
                    _days[key] = c
                    continue
                now["first"] = c["first"]
                now["check"] = now.get("check") or c.get("check")
                for k in ("visits", "minutes", "views", "actions", "refused"):
                    now[k] += c[k]
        try:
            if conn is not None:
                conn.rollback()
        except Exception:  # noqa: BLE001 - the connection itself is gone
            pass
    finally:
        if conn is not None:
            conn.close()


def _write(ready=True):
    flush()
    if ready and time.time() > _t["fill"]:        # never while the start-up is still altering tables
        _t["fill"] = time.time() + 3600           # before it starts: the next round is 20 s away
        try:
            backfill()
            _t["fill"] = float("inf")
        except Exception:  # noqa: BLE001 - tried again in an hour
            log.warning("live monitor: the days before it were not filled in", exc_info=True)


_FILLED = "live_backfill"          # auth_settings key: done, never again


def _past_events(conn, start, end):
    """[(epoch, username, kind, act, ref)] by time: what the records say people did from start up to end."""
    span = (start, end)
    out = []

    def add(at, user, kind, act, ref=""):
        if act and user in _users:                # "system", removed accounts and demo names are nobody
            t = _epoch_or_none(str(at)[:19].replace("T", " "))
            if t:
                out.append((t, user, kind, act, ref))
    for r in conn.execute("SELECT username, action, created_at FROM audit_logs WHERE created_at>=? AND created_at<? "
                          "ORDER BY id", span).fetchall():
        kind, act = _AUDIT.get(r["action"], ("", ""))
        add(r["created_at"], known(r["username"]) if kind in ("fail", "lock") else r["username"], kind, act)
    for r in conn.execute("SELECT pr_id, actor, action, created_at FROM pr_events WHERE created_at>=? AND created_at<? "
                          "ORDER BY id", span).fetchall():
        add(r["created_at"], r["actor"], "do", _PAST_PR.get(r["action"]), "pr:%s" % r["pr_id"] if r["pr_id"] else "")
    # A delivery on a request posts its stock by itself, sometimes later and in the name of
    # whoever opens the request next; goods_received has already told it.
    posted = {str(r["posted_at"])[:19] for r in conn.execute(
        "SELECT posted_at FROM pr_stock_postings WHERE posted_at>=?", (start,)).fetchall()}

    def by_itself(at):
        t = _epoch_or_none(str(at)[:19].replace("T", " "))
        return t is not None and any(_utc(t + s) in posted for s in range(-1, 6))
    for r in conn.execute("SELECT username, action, entity_type, entity_id, new_value, created_at FROM mnt_audit "
                          "WHERE created_at>=? AND created_at<? ORDER BY id", span).fetchall():
        if (r["action"] == "ticket_status" and r["new_value"] in _PAST_AUTO) \
                or (r["action"] == "stock_receive" and by_itself(r["created_at"])):
            continue
        add(r["created_at"], r["username"], "do", _PAST_MNT.get(r["action"]),
            "tk:%s" % r["entity_id"] if r["entity_type"] == "ticket" and r["entity_id"] else "")
    for r in conn.execute("SELECT ticket_id, username, created_at FROM mnt_comments WHERE created_at>=? AND "
                          "created_at<? ORDER BY id", span).fetchall():
        add(r["created_at"], r["username"], "do", "live.do.comment", "tk:%s" % r["ticket_id"])
    for r in conn.execute("SELECT performed_by, type, created_at FROM wh_movements WHERE created_at>=? AND "
                          "created_at<? ORDER BY id", span).fetchall():
        if not (r["type"] == "purchase_receiving" and by_itself(r["created_at"])):
            add(r["created_at"], r["performed_by"], "do", _PAST_WH.get(r["type"]))
    for r in conn.execute("SELECT sender, kind, created_at FROM chat_messages WHERE kind<>'system' AND created_at>=? "
                          "AND created_at<? ORDER BY id", span).fetchall():
        add(r["created_at"], r["sender"], "do", "live.do.share" if r["kind"] == "share" else "live.do.msg")
    out.sort(key=lambda e: e[0])
    kept, last = [], {}      # person -> (place in kept, time of the newest record in it)
    for e in out:            # one press can leave several records: same person, same thing, same moment
        i, at = last.get(e[1], (None, 0))
        b = kept[i] if i is not None else None
        if b and b[2] == e[2] == "do" and not {b[3], e[3]} & {"live.do.msg", "live.do.share"} \
                and (b[4] == e[4] or not b[4] or not e[4]) and e[0] - at <= (10 if b[3] == e[3] else 2):
            weak = {(b[3], None), (b[3], e[3])} & _PAST_WEAK
            kept[i] = (b[0], b[1], "do", e[3] if weak else b[3], b[4] or e[4])
            last[e[1]] = (i, e[0])
            continue
        last[e[1]] = (len(kept), e[0])
        kept.append(e)
    return kept


def backfill():
    """Once per database: the days before the monitor, from the system's own records.
    Reads those records only; writes nothing but the monitor's two tables."""
    from app.db import get_db
    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM auth_settings WHERE key=?", (_FILLED,)).fetchone():
            return 0
        _load_users(conn, 0)
        first = conn.execute("SELECT MIN(at) a FROM live_events").fetchone()["a"] or _utc(time.time())
        events = _past_events(conn, _utc(time.time() - KEEP_DAYS * 86400), first)
        seen = {(r["username"], r["day"]) for r in conn.execute("SELECT username, day FROM live_days").fetchall()}
        conn.rollback()                           # let go of the tables it read: writing takes a while
        # Claims it: a second server waits here for the first one's commit, then finds it done.
        if not conn.execute("INSERT OR IGNORE INTO auth_settings (key,value) VALUES (?,?)",
                            (_FILLED, _utc(time.time()))).rowcount:
            conn.rollback()
            return 0
        days = {}
        for t, u, kind, act, ref in events:
            if kind in ("fail", "lock"):
                continue                          # somebody typed the name: not proof they were here
            key = (u, _day(t))                    # one visit a day, none if the monitor counted that day already
            d = days.setdefault(key, {"first": t, "last": t, "visits": int(key not in seen), "actions": 0})
            d["last"] = t
            d["actions"] += kind == "do"
        for i in range(0, len(events), 80):
            time.sleep(.02)                       # people are using this same server
            part, vals = events[i:i + 80], []
            for t, u, kind, act, ref in part:
                vals += [_utc(t), u, kind, act, _REF_PAGE[ref[:2]] if ref else "", ref, "", "", ""]
            conn.execute("INSERT INTO live_events (at, username, kind, act, page, ref, note, ip, device) VALUES "
                         + ",".join(["(?,?,?,?,?,?,?,?,?)"] * len(part)), tuple(vals))
        rows = sorted(days.items(), key=lambda kv: kv[0][::-1])      # today last: flush() writes there
        for i in range(0, len(rows), 80):
            time.sleep(.02)
            part, vals = rows[i:i + 80], []
            for (u, day), d in part:
                vals += [u, day, _utc(d["first"]), _utc(d["last"]), d["visits"], d["actions"]]
            conn.execute("INSERT INTO live_days (username, day, first_at, last_at, visits, actions) VALUES "
                         + ",".join(["(?,?,?,?,?,?)"] * len(part))
                         + " ON CONFLICT(username, day) DO UPDATE SET first_at=excluded.first_at, "
                         "visits=live_days.visits+excluded.visits, actions=live_days.actions+excluded.actions",
                         tuple(vals))
        conn.commit()
        log.info("live monitor: %d lines from before it, %d person-days", len(events), len(days))
        return len(events)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def counted_since(conn):
    """The first day somebody's minutes were counted (days before it come from backfill), or None."""
    return conn.execute("SELECT MIN(day) d FROM live_days WHERE minutes>0").fetchone()["d"]


def _ref_names(conn, refs):
    out = {}
    for ref in {r for r in refs if r}:
        if ref not in _names:
            kind, rid = ref.split(":", 1)
            row = conn.execute(_REF_SQL[kind], (rid,)).fetchone()
            if len(_names) > 5000:
                _names.clear()
            _names[ref] = (row["n"] if row else "") or "#" + rid
        out[ref] = _names[ref]
    return out


# ----------------------------------------------------------------- the monitor
def _memory_mb():
    try:
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * 4096 / 1048576)
    except (OSError, ValueError, IndexError):
        return None                # Windows: not shown


def _public(ev):
    """An event for the screen; the sign-in name only when it is a real account."""
    return dict(ev, u=known(ev["u"]) if ev["k"] in ("fail", "lock") else ev["u"])


def _in_my_language(events):
    """What a refusal said, in the reader's language (the store keeps what was said)."""
    from app.approvals.messages import translate as proc
    from app.maintenance.messages import translate as mnt
    lang = (g.get("user") or {}).get("lang_pref") or "en"
    for e in events:
        if e["k"] == "no" and e["n"]:
            e["n"] = proc(mnt(e["n"], lang), lang)


def poll(conn, since=0, beat=0):
    """The live picture. Memory only, but for a database ping every 10 s."""
    now = time.time()
    if now - _t["db_at"] > 10:
        _t["db_at"] = now
        t0 = time.perf_counter()
        try:
            conn.execute("SELECT 1").fetchone()
            _t["db_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        except Exception:  # noqa: BLE001 - that is the reading
            conn.rollback()
            _t["db_ms"] = None
    _load_users(conn)
    with _lock:
        for u in [u for u, p in _people.items() if now - p["seen"] > 86400]:
            del _people[u]
        live = [(u, dict(p, trail=dict(p["trail"]))) for u, p in _people.items()
                if now - p["seen"] <= ONLINE_SECONDS]
        feed = [_public(e) for e in _feed if e["id"] > since]
        beats = [b for b in _beats if b[0] > beat]
        recent = [b for b in _beats if now - b[1] <= 300]
        ids = dict(_n)
    minute = int(now // 60)
    people = []
    for u, p in live:
        who = _users.get(u) or {"id": None, "name": u, "label": ""}
        people.append({
            "u": u, "id": who["id"], "name": who["name"], "role": who["label"], "room": p["room"],
            "p": p["page"], "r": p["ref"], "at": p["at"], "since": p["since"], "d": p["device"],
            "idle": now - p["active"] > IDLE_SECONDS, "active": p["active"],
            "trail": [p["trail"].get(m, 0) for m in range(minute - 29, minute + 1)]})
    people.sort(key=lambda x: (x["idle"], x["name"].lower()))
    if not since and len(feed) < 40:       # the server just started: older lines from the database
        feed = _history(conn, limit=60, before=feed[0]["t"] if feed else None) + feed
    names = _ref_names(conn, [x["r"] for x in people] + [e["r"] for e in feed])
    _in_my_language(feed)
    for e in feed:
        e["name"] = (_users.get(e["u"]) or {}).get("name") or e["u"]
    times = sorted(b[2] for b in recent)
    from app import maint_mode
    return {
        "now": now, "seq": ids["feed"], "beat": ids["beat"], "boot": _t["boot"], "people": people,
        "feed": feed[-120:], "names": names,
        # how long ago each answer went out, how long it took, whether it failed
        "beats": [[round((now - b[1]) * 1000), b[2], int(b[3])] for b in beats if now - b[1] < 15],
        "sys": {"rpm": sum(1 for b in recent if now - b[1] <= 60),
                "ms": times[len(times) // 2] if times else None,
                "slowest": times[-1] if times else None,
                "errors": sum(1 for b in recent if b[3]), "db": _t["db_ms"], "mem": _memory_mb(),
                "maint": bool(maint_mode.last_known())},
    }


def _history(conn, username=None, since=None, limit=200, before=None):
    where, args = ["1=1"], []
    for sql, v in (("username=?", username), ("at>=?", since), ("at<?", before and _utc(before))):
        if v:
            where.append(sql)
            args.append(v)
    rows = conn.execute("SELECT * FROM live_events WHERE %s ORDER BY at DESC, id DESC LIMIT %d"
                        % (" AND ".join(where), limit), tuple(args)).fetchall()
    return [{"id": 0, "t": _epoch(r["at"]), "u": r["username"] or "", "k": r["kind"], "a": r["act"] or "",
             "p": r["page"] or "", "r": r["ref"] or "", "n": r["note"] or "", "ip": r["ip"] or "",
             "d": r["device"] or ""} for r in reversed(rows)]


def _epoch(text):
    return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def _day_start(days):
    """UTC text of midnight in Cairo, `days`-1 days ago (1 = today)."""
    d = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    return d.strftime("%Y-%m-%d"), d.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def partial(conn, days):
    """The first day time was counted, when the last `days` days begin before it; else ""."""
    since = counted_since(conn)
    return since if since and since > _day_start(days)[0] else ""


def people_table(conn, days=1):
    """Every account that may sign in, with what it did in the last `days` days."""
    _load_users(conn, 0)
    day0, utc0 = _day_start(days)
    logins = {r["username"]: r["n"] for r in conn.execute(
        "SELECT username, COUNT(*) n FROM audit_logs WHERE action='login' AND created_at>=? "
        "GROUP BY username", (utc0,)).fetchall()}
    done = {r["username"]: r for r in conn.execute(
        "SELECT username, SUM(visits) visits, SUM(minutes) minutes, SUM(views) views, SUM(actions) actions, "
        "SUM(refused) refused FROM live_days WHERE day>=? GROUP BY username", (day0,)).fetchall()}
    last = {r["username"]: r["m"] for r in conn.execute(
        "SELECT username, MAX(last_at) m FROM live_days GROUP BY username").fetchall()}
    for r in conn.execute("SELECT username, last_login_at FROM users WHERE last_login_at IS NOT NULL").fetchall():
        at = str(r["last_login_at"])[:19].replace("T", " ")
        last[r["username"]] = max(last.get(r["username"]) or "", at)
    rows = []
    for u, who in _users.items():
        d = done.get(u)
        if not who["active"] and not d and u not in logins:
            continue
        rows.append(dict({"u": u, "id": who["id"], "name": who["name"], "role": who["label"],
                          "logins": logins.get(u, 0), "last": _epoch_or_none(last.get(u))},
                         **{k: int((d[k] if d else 0) or 0)
                            for k in ("visits", "minutes", "views", "actions", "refused")}))
        _was_here(rows[-1])
    rows.sort(key=lambda r: (-(r["last"] or 0), r["name"].lower()))
    return rows


def _was_here(d):
    """Online since before midnight: the visit was counted on the day it began."""
    if d["minutes"] and not d["visits"]:
        d["visits"] = 1


def _epoch_or_none(text):
    try:
        return _epoch(text) if text else None
    except ValueError:
        return None


def overview(conn, days=1):
    """The slower half of the screen: the table, the week by hour, what needs a look."""
    flush()                                       # today's numbers, up to this second
    rows = people_table(conn, days)
    since = counted_since(conn)
    _, week0 = _day_start(7)
    week = {}
    for r in conn.execute("SELECT substr(at,1,13) h, COUNT(*) n, COUNT(DISTINCT username) u FROM live_events "
                          "WHERE at>=? AND kind IN ('view','do','no','in') GROUP BY substr(at,1,13)", (week0,)).fetchall():
        t = datetime.strptime(r["h"], "%Y-%m-%d %H").replace(tzinfo=timezone.utc).astimezone(TZ)
        week["%s %02d" % (t.strftime("%Y-%m-%d"), t.hour)] = [r["u"], r["n"]]
    today = datetime.now(TZ).date()
    return {"rows": rows, "since": since, "partial": partial(conn, days), "week": week,
            "week_days": [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)],
            "alerts": _alerts(conn, rows)}


def _alerts(conn, rows):
    """What a super admin would want to act on, worst first: {sev, key, v (values), href}."""
    now = time.time()
    out = []
    day = _utc(now - 86400)
    for r in conn.execute("SELECT code, COUNT(*) n, MAX(path) path FROM app_errors e WHERE created_at>=? AND "
                          "NOT EXISTS (SELECT 1 FROM app_error_fixes f WHERE f.code=e.code AND "
                          "f.status IN ('fixed','ignored')) GROUP BY code ORDER BY COUNT(*) DESC LIMIT 5",
                          (day,)).fetchall():
        out.append({"sev": "crit", "key": "live.al.error", "v": {"x": r["code"], "n": r["n"]},
                    "href": "/admin/errors?code=%s" % r["code"]})
    fails = {}
    for r in conn.execute("SELECT username, COUNT(*) n FROM audit_logs WHERE action='login_failed' AND created_at>=? "
                          "GROUP BY username", (day,)).fetchall():
        u = known(r["username"])
        fails[u] = fails.get(u, 0) + r["n"]
    for u, n in sorted(fails.items(), key=lambda kv: -kv[1])[:5]:
        if n >= 3:
            out.append({"sev": "warn", "key": "live.al.fail" if u else "live.al.fail_unknown",
                        "v": {"x": _users[u]["name"] if u else "", "n": n}, "u": u})
    for r in conn.execute("SELECT username FROM users WHERE locked_until IS NOT NULL AND locked_until>? AND is_active=1",
                          (_utc(now),)).fetchall():
        out.append({"sev": "warn", "key": "live.al.locked", "u": r["username"],
                    "v": {"x": (_users.get(r["username"]) or {}).get("name") or r["username"]}})
    for r in conn.execute("SELECT username, COUNT(*) n FROM live_events WHERE kind='no' AND at>=? GROUP BY username "
                          "HAVING COUNT(*)>=3 ORDER BY COUNT(*) DESC LIMIT 5", (_utc(now - 7200),)).fetchall():
        out.append({"sev": "warn", "key": "live.al.stuck", "u": r["username"],
                    "v": {"x": (_users.get(r["username"]) or {}).get("name") or r["username"], "n": r["n"]}})
    with _lock:
        slow = [(ep, sorted(ms for t, ms in q if now - t < 3600)) for ep, q in _slow.items()]
    slow = sorted(((v[len(v) // 2], ep) for ep, v in slow if len(v) >= 3 and v[len(v) // 2] >= 1500), reverse=True)
    for ms, ep in slow[:3]:
        by_ep, _paths = _nav_maps()
        out.append({"sev": "info", "key": "live.al.slow", "page": by_ep.get(ep) or "live.room." + room_of(ep),
                    "v": {"n": round(ms / 1000, 1)}})
    never = sum(1 for r in rows if not r["last"])
    if never:
        out.append({"sev": "info", "key": "live.al.never", "v": {"n": never}, "filter": "never"})
    gone = sum(1 for r in rows if r["last"] and now - r["last"] > 30 * 86400)
    if gone:
        out.append({"sev": "info", "key": "live.al.gone", "v": {"n": gone}, "filter": "gone"})
    return out


def person(conn, username):
    """One person's file: today, the last 14 days, sign-ins, and what they did."""
    flush()
    _load_users(conn)
    who = _users.get(username)
    if not who:
        return None
    day0, _ = _day_start(14)
    days = {r["day"]: {k: r[k] for k in ("first_at", "last_at", "visits", "minutes", "views", "actions", "refused")}
            for r in conn.execute("SELECT * FROM live_days WHERE username=? AND day>=?", (username, day0)).fetchall()}
    today = datetime.now(TZ).date()
    strip = [dict({"day": (today - timedelta(days=i)).isoformat(), "minutes": 0, "views": 0, "actions": 0,
                   "visits": 0, "refused": 0}, **days.get((today - timedelta(days=i)).isoformat(), {}))
             for i in range(13, -1, -1)]
    for d in strip:
        _was_here(d)
        d["first"], d["last"] = _epoch_or_none(d.pop("first_at", None)), _epoch_or_none(d.pop("last_at", None))
    events = _history(conn, username=username, limit=150)
    _in_my_language(events)
    logins = [{"t": _epoch(r["created_at"]), "ip": r["ip"] or "", "how": r["detail"] or ""} for r in conn.execute(
        "SELECT created_at, ip, detail FROM audit_logs WHERE username=? AND action='login' ORDER BY id DESC LIMIT 8",
        (username,)).fetchall()]
    n = conn.execute("SELECT COUNT(*) c FROM audit_logs WHERE username=? AND action='login' AND created_at>=?",
                     (username, _day_start(1)[1])).fetchone()["c"]
    return {"u": username, "id": who["id"], "name": who["name"], "role": who["label"], "days": strip,
            "since": counted_since(conn), "logins_today": n, "logins": logins, "events": events, "names": _ref_names(conn, [e["r"] for e in events])}

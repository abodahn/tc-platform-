"""HR lane I — HR administration: dated settings changes, the approval matrix, delegations, my tasks.

Settings (hrm_settings) are edited here only through propose(): every change is a row in
hrm_adm_setting_changes with the Cairo day it takes effect. A change dated today (or
earlier) is applied at once; a later one waits for apply_due() (scheduler + page loads).
A value that has a confirmation flag (META status) puts that flag back to BLOCKED when it
changes: confirming stays on the owning page (lifecycle rules, time settings, recruitment).
Keys this lane does not know are shown read-only, never edited blind.
"""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.db import get_db, utcnow
from app.hrm import contracts as k, workflow as wf
from app.security import user_has_permission

MANAGE = "hrm_admin_manage"
DELEGATION_MAX_DAYS = 90        # operational cap on one delegation (not statutory)


def today():
    from app.timefmt import now_local
    return now_local().date()


# key -> dict(group, kind, lo, hi, status=(flag key, blocked value), perm=extra perms (any of),
#             page=endpoint that confirms it, routing=(process, condition))
_R = lambda g, k, lo=None, hi=None, **kw: dict(group=g, kind=k, lo=lo, hi=hi, **kw)    # noqa: E731
_TIME = ("time.settings_status", "blocked")
_TPERM = ("hrm_time_manage", "hrm_time_approve")
META = {
    "p24_fm_threshold_pct": _R("changes", "dec", 0, 100, page="hrm_core.rules",
                               routing=("p24_job_change", "above_threshold")),
    "contract_reminder_days": _R("core", "int", 1, 365, page="hrm_core.rules"),
    "letter_salary_amounts": _R("core", "choice", choices=("", "yes"), page="hrm_core.rules"),
    "p25_notice_days": _R("exit", "int", 0, 365, status=("p25_rules_status", "blocked"), page="hrm_core.rules"),
    "p25_notice_effective_from": _R("exit", "date", status=("p25_rules_status", "blocked"), page="hrm_core.rules"),
    "time.ot_rate.ordinary": _R("time", "dec", 0, 10, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.ot_rate.night": _R("time", "dec", 0, 10, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.ot_rate.rest_day": _R("time", "dec", 0, 10, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.ot_rate.public_holiday": _R("time", "dec", 0, 10, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.ot_daily_cap_minutes": _R("time", "int", 0, 1440, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.ot_monthly_cap_minutes": _R("time", "int", 0, 44640, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.ot_min_minutes": _R("time", "int", 0, 600, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    "time.late_grace_minutes": _R("time", "int", 0, 120, status=_TIME, perm=_TPERM, page="hrm_time.overtime"),
    # lane B: the HR routing knob is the HR manager's (hrm_time_approve), applied without re-blocking rates
    "time.leave_hr_days": _R("time", "dec", 0, 365, perm=("hrm_time_approve",), page="hrm_time.leave_admin",
                             routing=("p22_request", "leave_above_hr_days")),
    "rec_min_age_years": _R("recruit", "int", 14, 70, status=("rec_min_age_confirmed", "0"),
                            page="hrm_recruit.settings"),
    "an.min_cell": _R("analytics", "int", 1, 50),
    "trv.passport_warn_days": _R("travel", "int", 1, 365),
}
# English names (i18n hrm.adm.k.<key>); a key not listed here is shown as its raw name
LABELS = {
    "p24_fm_threshold_pct": "Raise above this % goes to the factory manager",
    "contract_reminder_days": "Contract expiry reminder (days before)",
    "letter_salary_amounts": "Salary amounts on certificates",
    "p25_notice_days": "Resignation notice period (days)",
    "p25_notice_effective_from": "Notice rule effective from",
    "p25_rules_status": "Exit rules confirmed",
    "p25_rules_confirmed_by": "Exit rules confirmed by",
    "time.ot_rate.ordinary": "Overtime rate, ordinary day",
    "time.ot_rate.night": "Overtime rate, night",
    "time.ot_rate.rest_day": "Overtime rate, rest day",
    "time.ot_rate.public_holiday": "Overtime rate, public holiday",
    "time.ot_daily_cap_minutes": "Overtime daily cap (minutes)",
    "time.ot_monthly_cap_minutes": "Overtime monthly cap (minutes)",
    "time.ot_min_minutes": "Shortest overtime counted (minutes)",
    "time.late_grace_minutes": "Late arrival grace (minutes)",
    "time.leave_hr_days": "Leave longer than this (days) also goes to HR",
    "time.settings_status": "Time and overtime rules confirmed",
    "rec_min_age_years": "Minimum hiring age (years)",
    "rec_min_age_confirmed": "Minimum hiring age confirmed",
    "an.min_cell": "Smallest group shown in HR analytics",
    "trv.passport_warn_days": "Warn before passport expiry (days)",
}
STATUS_PAGES = {m["status"][0]: m["page"] for m in META.values() if m.get("status") and m.get("page")}
STATUS_PAGES["p25_rules_confirmed_by"] = "hrm_core.rules"
STATUS_KEYS = {m["status"][0] for m in META.values() if m.get("status")} | {"p25_rules_confirmed_by"}
HIDDEN = ("hrm_time.",)          # internal bookkeeping (last daily build day)
ROUTING = [k for k, m in META.items() if m.get("routing")]
GROUPS = ("changes", "core", "exit", "time", "recruit", "analytics", "travel", "other")


class Err(Exception):
    pass


def _settings(conn):
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM hrm_settings").fetchall()}


def is_blocked(key, value, st):
    """True when a value is not confirmed: an empty (UNSET) value, or its flag not confirmed."""
    m = META.get(key) or {}
    if key in STATUS_KEYS:
        return key != "p25_rules_confirmed_by" and str(value or "") not in ("confirmed", "1")
    if m.get("status"):
        return str(st.get(m["status"][0]) or "") not in ("confirmed", "1") or value in (None, "")
    return False


def can_edit(user, key):
    m = META.get(key)
    if not m or not user_has_permission(user, MANAGE):
        return False
    return not m.get("perm") or user_has_permission(user, m["perm"])


def clean(key, raw):
    """Validated text for key, '' = unset. Raises Err(i18n key)."""
    m = META[key]
    v = str(raw or "").strip()
    if v == "":
        return ""
    if m["kind"] == "choice":
        if v not in m["choices"]:
            raise Err("hrm.adm.err.bad_value")
        return v
    if m["kind"] == "date":
        try:
            return date.fromisoformat(v[:10]).isoformat()
        except ValueError:
            raise Err("hrm.adm.err.bad_date")
    try:
        d = Decimal(k.western(v).replace(",", ""))
    except InvalidOperation:
        raise Err("hrm.adm.err.bad_number")
    if not d.is_finite() or (m["kind"] == "int" and d != d.to_integral_value()):
        raise Err("hrm.adm.err.bad_number")
    if (m["lo"] is not None and d < m["lo"]) or (m["hi"] is not None and d > m["hi"]):
        raise Err("hrm.adm.err.range")
    return str(int(d)) if m["kind"] == "int" else format(d.normalize(), "f")


def _write(conn, key, value, who, now):
    if conn.execute("SELECT 1 FROM hrm_settings WHERE key=?", (key,)).fetchone():
        conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key=?", (value, now, who, key))
    else:
        conn.execute("INSERT INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                     (key, value, now, who))


def _audit(conn, who, action, detail):
    conn.execute("INSERT INTO audit_logs (username, action, detail, ip, created_at) VALUES (?,?,?,?,?)",
                 (who or "system", action, str(detail)[:500], "", utcnow()))


def _apply(conn, ch, now):
    old = conn.execute("SELECT value FROM hrm_settings WHERE key=?", (ch["key"],)).fetchone()
    live = old["value"] if old else None
    if (live or "") != (ch["old_value"] or ""):
        # edited on its owning page since this was scheduled: never overwrite that silently
        conn.execute("UPDATE hrm_adm_setting_changes SET status='superseded', applied_at=? WHERE id=?", (now, ch["id"]))
        _audit(conn, ch["requested_by"], "hrm_adm_setting_superseded",
               f"{ch['key']}: expected {ch['old_value']!r}, found {live!r}; {ch['new_value']!r} not applied "
               f"(change {ch['id']})")
        from app.hrm.core.services import bell
        bell(conn, "Scheduled HR setting not applied", f"{ch['key']} was changed meanwhile; your change "
             f"to {ch['new_value']!r} was not applied", "/hr/admin/config", ext_key=f"hrm:adm:superseded:{ch['id']}",
             target_user=ch["requested_by"])
        return
    _write(conn, ch["key"], ch["new_value"], ch["requested_by"], now)
    m = META.get(ch["key"]) or {}
    if m.get("status") and (old["value"] if old else None) != ch["new_value"]:
        _write(conn, m["status"][0], m["status"][1], ch["requested_by"], now)    # a changed value needs confirming again
        if m["status"][0] == "p25_rules_status":
            _write(conn, "p25_rules_confirmed_by", "", ch["requested_by"], now)
    conn.execute("UPDATE hrm_adm_setting_changes SET status='applied', applied_at=? WHERE id=?", (now, ch["id"]))
    _audit(conn, ch["requested_by"], "hrm_adm_setting_applied",
           f"{ch['key']}: {ch['old_value']!r} -> {ch['new_value']!r} from {ch['effective_from']} (change {ch['id']})")


def apply_due(on=None):
    """Write every pending change whose day has come, oldest first. Returns how many."""
    d = (on or today()).isoformat()
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_adm_setting_changes WHERE status='pending' AND effective_from<=? "
            "ORDER BY effective_from, id", (d,)).fetchall()]
        now = utcnow()
        for ch in rows:
            # claim it: a parallel apply (two workers) never writes one change twice
            if conn.execute("UPDATE hrm_adm_setting_changes SET status='applying' WHERE id=? AND status='pending'",
                            (ch["id"],)).rowcount:
                _apply(conn, ch, now)
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        return 0
    finally:
        conn.close()


def propose(user, key, raw, effective_from, reason):
    """(change_id, None) or (None, i18n error key). Today or earlier = applied now."""
    if not can_edit(user, key):
        return None, "hrm.adm.err.forbidden"
    try:
        value = clean(key, raw)
    except Err as e:
        return None, str(e)
    reason = (reason or "").strip()
    if not reason:
        return None, "hrm.adm.err.reason"
    try:
        eff = date.fromisoformat(str(effective_from or "").strip()[:10]) if effective_from else today()
    except ValueError:
        return None, "hrm.adm.err.bad_date"
    if eff < today():
        return None, "hrm.adm.err.past"          # history is never rewritten
    conn = get_db()
    try:
        cur = conn.execute("SELECT value FROM hrm_settings WHERE key=?", (key,)).fetchone()
        old = cur["value"] if cur else None
        prior = conn.execute("SELECT new_value FROM hrm_adm_setting_changes WHERE key=? AND status='pending' AND "
                             "effective_from<=? ORDER BY effective_from DESC, id DESC LIMIT 1",
                             (key, eff.isoformat())).fetchone()
        if prior:                # the value live just before this one takes effect
            old = prior["new_value"]
        if (old or "") == value and eff == today():
            return None, "hrm.adm.err.same"
        now, who = utcnow(), user.get("username")
        cid = conn.execute("INSERT INTO hrm_adm_setting_changes (key, old_value, new_value, effective_from, status, "
                           "reason, requested_by, requested_at) VALUES (?,?,?,?,'pending',?,?,?)",
                           (key, old, value, eff.isoformat(), reason[:500], who, now)).lastrowid
        if key == "p24_fm_threshold_pct":        # HR never moves its own approval limit alone
            from app.hrm.core.confirm import hold_threshold
            hold_threshold(conn, cid, old, value, who)
        _audit(conn, who, "hrm_adm_setting_change", f"{key}: {old!r} -> {value!r} from {eff} ({reason[:200]})")
        conn.commit()
    finally:
        conn.close()
    apply_due()
    return cid, None


def cancel(user, change_id):
    if not user_has_permission(user, MANAGE):
        return "hrm.adm.err.forbidden"
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_adm_setting_changes WHERE id=?", (change_id,)).fetchone()
        if not r or not can_edit(user, r["key"]):
            return "hrm.adm.err.forbidden"
        if not conn.execute("UPDATE hrm_adm_setting_changes SET status='cancelled', cancelled_by=?, cancelled_at=? "
                            "WHERE id=? AND status IN ('pending','to_confirm')", (user["username"], utcnow(), change_id)).rowcount:
            return "hrm.adm.err.not_pending"
        _audit(conn, user["username"], "hrm_adm_setting_cancel", f"change {change_id} {r['key']}")
        conn.commit()
    finally:
        conn.close()
    return None


def changes(key=None, limit=50):
    conn = get_db()
    try:
        sql, a = "SELECT * FROM hrm_adm_setting_changes", []
        if key:
            sql, a = sql + " WHERE key=?", [key]
        return [dict(r) for r in conn.execute(sql + " ORDER BY id DESC LIMIT %d" % int(limit), a).fetchall()]
    finally:
        conn.close()


def config_rows(user):
    """Every hrm_settings row grouped: value, blocked flag, editable, pending change."""
    conn = get_db()
    try:
        st = _settings(conn)
        pend = {}
        for r in conn.execute("SELECT * FROM hrm_adm_setting_changes WHERE status IN ('pending','to_confirm') ORDER BY effective_from"):
            pend.setdefault(r["key"], dict(r))
    finally:
        conn.close()
    groups = {g: [] for g in GROUPS}
    for key in sorted(st):
        if key.startswith(HIDDEN):
            continue
        m = META.get(key) or {}
        g = m.get("group") or next((META[k]["group"] for k in META if (META[k].get("status") or ("",))[0] == key),
                                   "other")
        groups[g].append({"key": key, "value": st[key], "meta": m, "status_key": key in STATUS_KEYS,
                          "blocked": is_blocked(key, st[key], st), "editable": can_edit(user, key),
                          "pending": pend.get(key)})
    return [(g, rows) for g, rows in groups.items() if rows]


# ---- approval matrix: generated from the process definitions ---------------------------------
def matrix():
    from app.hrm.processes import PROCESSES
    out = []
    for pk, d in PROCESSES.items():
        steps = []
        for n, s in enumerate(d["steps"], 1):
            r = s.get("on_reject")
            steps.append({"n": n, "key": s["key"], "assignee": s["assignee"], "kind": s["kind"],
                          "condition": s.get("condition"), "group": s.get("parallel_group"),
                          "reject": "back" if (r or "").startswith("goto:") else (r or "none"),
                          "reject_to": r[5:] if (r or "").startswith("goto:") else None,
                          "sla": s.get("sla_hours"), "sig": bool(s.get("requires_signature"))})
        out.append({"key": pk, "title": d["title"], "version": d["version"], "start": d["start"], "steps": steps,
                    "knobs": [k for k in ROUTING if META[k]["routing"][0] == pk]})
    return out


_STEP_PFX = {"p21_employee_file": "hrm.core.step.", "p24_job_change": "hrm.chg.step.", "p25_exit": "hrm.exit.step.",
             "trv_travel": "hrm.trv.step."}


def who(a):
    """An assignee as labels: role codes -> the role names in en / ar / tr; requester / manager /
    employee -> i18n keys (hrm.adm.mx.as.*)."""
    from app.approvals.i18n_text import ROLE_LABEL
    from app.security import ROLES
    if not a.startswith("role:"):
        return [{"key": "hrm.adm.mx.as." + ("manager_of_requester" if a == "manager_of:requester" else a.split(":")[0]),
                 "en": a}]
    return [{"en": (ROLES.get(r) or {}).get("label") or r, "ar": ROLE_LABEL["ar"].get(r), "tr": ROLE_LABEL["tr"].get(r)}
            for r in a[5:].split("|") if r]


def annotate(procs, en):
    """matrix() rows + display labels: has_title, and per step label_key / who / reject_key.
    Shared by the approval-matrix page and the HR process map (app/hrm/flowmap.py)."""
    for p in procs:
        p["has_title"] = f"hrm.proc.{p['key']}" in en
        step_key = {}
        for s in p["steps"]:
            k = _STEP_PFX.get(p["key"], f"hrm.wf.step.{p['key']}.") + s["key"]
            s["label_key"] = k if k in en else None
            s["who"] = who(s["assignee"])
            step_key[s["key"]] = s["label_key"]
        for s in p["steps"]:
            s["reject_key"] = step_key.get(s["reject_to"])
    return procs


# ---- delegations (hrm_delegations: the engine honours them in _delegators) -----------------------
def _user(conn, username):
    r = conn.execute("SELECT * FROM users WHERE LOWER(username)=LOWER(?)",       # full row: permission checks
                     ((username or "").strip(),)).fetchone()
    return dict(r) if r else None


def delegations(user):
    """(given, received, all_for_admin) — each row with both usernames."""
    conn = get_db()
    try:
        sql = ("SELECT d.*, f.username AS from_un, f.full_name AS from_name, t.username AS to_un, "
               "t.full_name AS to_name FROM hrm_delegations d JOIN users f ON f.id=d.from_user_id "
               "JOIN users t ON t.id=d.to_user_id ")
        given = [dict(r) for r in conn.execute(sql + "WHERE d.from_user_id=? ORDER BY d.id DESC LIMIT 50", (user["id"],))]
        recv = [dict(r) for r in conn.execute(sql + "WHERE d.to_user_id=? ORDER BY d.id DESC LIMIT 50", (user["id"],))]
        every = ([dict(r) for r in conn.execute(sql + "WHERE d.active=1 AND d.end_date>=? ORDER BY d.start_date",
                                                (today().isoformat(),))]
                 if user_has_permission(user, MANAGE) else [])
        return given, recv, every
    finally:
        conn.close()


def add_delegation(user, form):
    """Delegate my HR approvals (or, for hrm_admin_manage, someone else's) for a date range.
    (id, None) or (None, error key)."""
    conn = get_db()
    try:
        frm_name = (form.get("from_user") or "").strip()
        frm = _user(conn, frm_name) if frm_name and frm_name.lower() != user["username"].lower() else \
            {"id": user["id"], "username": user["username"], "is_active": 1}
        if not frm or not frm["is_active"]:
            return None, "hrm.adm.err.no_user"
        if frm["id"] != user["id"] and not user_has_permission(user, MANAGE):
            return None, "hrm.adm.err.forbidden"
        to = _user(conn, form.get("to_user"))
        if not to or not to["is_active"]:
            return None, "hrm.adm.err.no_user"
        if to["id"] == frm["id"]:
            return None, "hrm.adm.err.self_delegate"
        if frm["id"] != user["id"] and to["id"] == user["id"]:
            return None, "hrm.adm.err.admin_to_self"    # an admin never lends someone's authority to themselves
        from app.hrm.constants import HUB_PERMS
        if not user_has_permission(to, HUB_PERMS):
            return None, "hrm.adm.err.not_hr_user"      # only an HR user can carry HR approvals
        full = lambda uid: dict(conn.execute("SELECT role, extra_perms FROM users WHERE id=?", (uid,)).fetchone())
        if not wf.can_carry(full(frm["id"]), full(to["id"])):
            return None, "hrm.adm.err.cannot_carry"
        try:
            s = date.fromisoformat((form.get("start_date") or "").strip()[:10])
            e = date.fromisoformat((form.get("end_date") or "").strip()[:10])
        except ValueError:
            return None, "hrm.adm.err.bad_date"
        if e < s:
            return None, "hrm.adm.err.range_dates"
        if s < today():
            return None, "hrm.adm.err.past"
        if (e - s).days + 1 > DELEGATION_MAX_DAYS:
            return None, "hrm.adm.err.too_long"
        reason = (form.get("reason") or "").strip()[:300]
        if not reason:
            return None, "hrm.adm.err.reason"
        overlap = conn.execute(
            "SELECT 1 FROM hrm_delegations WHERE active=1 AND start_date<=? AND end_date>=? AND "
            "((from_user_id=? AND to_user_id=?) OR (from_user_id=? AND to_user_id=?))",
            (e.isoformat(), s.isoformat(), frm["id"], to["id"], to["id"], frm["id"])).fetchone()
        if overlap:          # a duplicate, or a two-way swap (A acting for B while B acts for A)
            return None, "hrm.adm.err.overlap"
        now = utcnow()
        did = conn.execute("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active, "
                           "created_by, created_at, reason) VALUES (?,?,?,?,1,?,?,?)",
                           (frm["id"], to["id"], s.isoformat(), e.isoformat(), user["username"], now, reason)).lastrowid
        _audit(conn, user["username"], "hrm_adm_delegation_add",
               f"{frm['username']} -> {to['username']} {s}..{e}: {reason[:120]}")
        from app.hrm.core.services import bell
        bell(conn, "HR approvals delegated to you", f"{frm['username']} delegated HR approvals to you {s} – {e}",
             "/hr/tasks", ext_key=f"hrm:deleg:{did}", target_user=to["username"])
        if frm["id"] != user["id"]:          # the person whose authority is lent always hears of it
            bell(conn, "Your HR approvals were delegated", f"{user['username']} delegated your HR approvals to "
                 f"{to['username']} {s} – {e}", "/hr/tasks", ext_key=f"hrm:deleg:from:{did}",
                 target_user=frm["username"])
        conn.commit()
        return did, None
    finally:
        conn.close()


def end_delegation(user, did):
    conn = get_db()
    try:
        d = conn.execute("SELECT * FROM hrm_delegations WHERE id=?", (did,)).fetchone()
        if not d:
            return "hrm.adm.err.not_found"
        if user["id"] not in (d["from_user_id"], d["to_user_id"]) and not user_has_permission(user, MANAGE):
            return "hrm.adm.err.forbidden"
        if not conn.execute("UPDATE hrm_delegations SET active=0, ended_by=?, ended_at=? WHERE id=? AND active=1",
                            (user["username"], utcnow(), did)).rowcount:
            return "hrm.adm.err.not_pending"
        _audit(conn, user["username"], "hrm_adm_delegation_end", f"delegation {did}")
        conn.commit()
        return None
    finally:
        conn.close()


def acting_for(user):
    """Delegations active today where I am the delegate (for /my-work)."""
    conn = get_db()
    try:
        d = today().isoformat()
        return [dict(r) for r in conn.execute(
            "SELECT d.id, d.end_date, u.username AS from_un, u.full_name AS from_name FROM hrm_delegations d "
            "JOIN users u ON u.id=d.from_user_id WHERE d.to_user_id=? AND d.active=1 AND d.start_date<=? "
            "AND d.end_date>=?", (user["id"], d, d)).fetchall()]
    finally:
        conn.close()


# ---- my tasks: every HR process, with the page that owns the record ------------------------------
def record_url(task):
    import json
    pk, sid = task.get("process_key"), task.get("subject_id")
    try:
        from app.hrm.recruit.common import record_url as lane_d
        u = lane_d(task)
        if u:
            return u, True               # lane D: acted on its record page only (evidence gates)
    except Exception:
        pass
    ctx = json.loads(task.get("context_json") or "{}")
    url = {"p21_employee_file": "/hr/employees/%s", "p24_job_change": "/hr/changes/%s", "p25_exit": "/hr/exits/%s",
           "p23_payroll": "/hr/payroll/runs/%s", "p22_request": "/hr/me/time-requests/%s",
           "trv_travel": "/hr/travel/%s"}.get(pk)
    if pk == "p23a_advance" and ctx.get("advance_id"):
        return "/hr/payroll/advances/%d" % int(ctx["advance_id"]), False
    return (url % int(sid) if url and sid else None), False


def my_tasks(user):
    tasks = wf.pending_for(user)
    now = utcnow()
    for t in tasks:
        t["open_url"], t["record_only"] = record_url(t)
        t["overdue"] = bool(t.get("due_at") and t["due_at"] < now)
        t["delegated"] = (t.get("assignee_user_id") != user["id"]          # neither mine nor my role's
                          and user.get("role") not in (t.get("assignee_role") or "").split("|"))
    conn = get_db()
    try:
        since = (today() - timedelta(days=30)).isoformat()
        done = [dict(r) for r in conn.execute(
            "SELECT t.id, t.step_key, t.decision, t.acted_at, t.delegated_from, i.process_key, i.subject_id, "
            "i.context_json, i.status AS inst_status FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id "
            "WHERE t.acted_by=? AND t.acted_at>=? ORDER BY t.acted_at DESC LIMIT 30", (user["id"], since)).fetchall()]
    finally:
        conn.close()
    for t in done:
        t["open_url"] = record_url(t)[0]
    return tasks, done

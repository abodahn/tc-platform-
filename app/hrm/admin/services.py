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
    "p24_backdate_days": _R("changes", "int", 0, 3650),
    "contract_reminder_days": _R("core", "int", 1, 365, page="hrm_core.rules"),
    "letter_salary_amounts": _R("core", "choice", choices=("", "yes"), page="hrm_core.rules"),
    "p25_notice_days": _R("exit", "int", 0, 365, status=("p25_rules_status", "blocked"), page="hrm_core.rules"),
    "p25_notice_effective_from": _R("exit", "date", status=("p25_rules_status", "blocked"), page="hrm_core.rules"),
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
    "perf.appeal_days": _R("perf", "int", 1, 365),
    "trv.passport_warn_days": _R("travel", "int", 1, 365),
}
# English names (i18n hrm.adm.k.<key>); a key not listed here is shown as its raw name
LABELS = {
    "p24_fm_threshold_pct": "Raise above this % goes to the factory manager",
    "p24_backdate_days": "A job change may start at most this many days back (empty = no limit)",
    "contract_reminder_days": "Contract expiry reminder (days before)",
    "letter_salary_amounts": "Salary amounts on certificates",
    "p25_notice_days": "Resignation notice period (days)",
    "p25_notice_effective_from": "Notice rule effective from",
    "p25_rules_status": "Exit rules confirmed",
    "p25_rules_confirmed_by": "Exit rules confirmed by",
    "time.ot_daily_cap_minutes": "Overtime daily cap (minutes)",
    "time.ot_monthly_cap_minutes": "Overtime monthly cap (minutes)",
    "time.ot_min_minutes": "Shortest overtime counted (minutes)",
    "time.late_grace_minutes": "Late arrival grace (minutes)",
    "time.leave_hr_days": "Leave longer than this (days) also goes to HR",
    "time.settings_status": "Time and overtime rules confirmed",
    "rec_min_age_years": "Minimum hiring age (years)",
    "rec_min_age_confirmed": "Minimum hiring age confirmed",
    "an.min_cell": "Smallest group shown in HR analytics",
    "perf.appeal_days": "Days to appeal an appraisal after acknowledging it (empty: while the cycle is open)",
    "trv.passport_warn_days": "Warn before passport expiry (days)",
}
STATUS_PAGES = {m["status"][0]: m["page"] for m in META.values() if m.get("status") and m.get("page")}
STATUS_PAGES["p25_rules_confirmed_by"] = "hrm_core.rules"
STATUS_KEYS = {m["status"][0] for m in META.values() if m.get("status")} | {"p25_rules_confirmed_by"}
HIDDEN = ("hrm_time.", "hrm_wf.", "perf.worker_template", "perf.staff_template", wf.ROLE_MAP_KEY)     # internal bookkeeping (last daily run); own form
ROUTING = [k for k, m in META.items() if m.get("routing")]
GROUPS = ("changes", "core", "exit", "time", "recruit", "perf", "analytics", "travel", "other")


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
                          "sla": s.get("sla_hours"), "sig": bool(s.get("requires_signature")), "optional": bool(s.get("optional"))})
        out.append({"key": pk, "title": d["title"], "version": d["version"], "start": d["start"], "steps": steps,
                    "knobs": [k for k in ROUTING if META[k]["routing"][0] == pk]})
    return out


_STEP_PFX = {"p21_employee_file": "hrm.core.step.", "p24_job_change": "hrm.chg.step.", "p25_exit": "hrm.exit.step.",
             "trv_travel": "hrm.trv.step."}


_AS = {"requester": "Requester", "manager_of": "Direct manager", "manager_of_requester": "Requester's manager", "manager_above": "The direct manager's own manager",
       "subject_employee": "The employee"}


def role_name(r):
    from app.approvals.i18n_text import ROLE_LABEL
    from app.security import effective_roles
    return {"key": None, "en": (effective_roles().get(r) or {}).get("label") or r, "ar": ROLE_LABEL["ar"].get(r),
            "tr": ROLE_LABEL["tr"].get(r)}


def who(a):
    """An assignee as labels: role codes -> the role names in en / ar / tr; requester / manager /
    employee -> i18n keys (hrm.adm.mx.as.*)."""
    if not a.startswith("role:"):
        k = "manager_of_requester" if a == "manager_of:requester" else a.split(":")[0]
        return [{"key": "hrm.adm.mx.as." + k, "en": _AS.get(k, a)}]
    return [role_name(r) for r in a[5:].split("|") if r]


_SKIPPED = {"en": "the step is skipped", "ar": "تُتخطى الخطوة", "tr": "adım atlanır"}


def mark_empty(procs):
    """On matrix() rows: `empty` = nobody active holds the step's role, `stands_in` = the desk it goes to (an optional step: none, it is skipped)."""
    conn = get_db()
    try:
        rmap, seen = wf.role_map(conn), {}
        users = conn.execute("SELECT id, role, extra_perms FROM users WHERE is_active=1 AND role<>'normal_user'").fetchall()
        for p in procs:
            for s in p["steps"]:
                role = s["assignee"][5:] if s["assignee"].startswith("role:") else None
                if role and s.get("optional"):
                    s["empty"], s["stands_in"] = not wf._holders(conn, role, rmap, users=users), [_SKIPPED]
                    continue
                if role and (role, p["key"], s["kind"]) not in seen:
                    r, ids = wf._backup(conn, role, set(), rmap, p["key"], s["kind"], users)
                    seen[role, p["key"], s["kind"]] = (r != role or not ids, who("role:" + r) if ids else [])
                s["empty"], s["stands_in"] = seen.get((role, p["key"], s["kind"]), (False, []))
    finally:
        conn.close()
    return procs


# ---- role map: an existing role standing for an HR role (empty until a super admin fills it) --------
def step_roles():
    from app.hrm.processes import PROCESSES
    return sorted({r for d in PROCESSES.values() for s in d["steps"] for a in (s["assignee"],)
                   if a.startswith("role:") for r in a[5:].split("|")})


def stand_in_roles():
    """Existing roles that may stand for an HR role: never one that already is a step's role."""
    from app.hrm.constants import HRM_ROLE_PERMS
    from app.security import effective_roles
    return sorted(r for r in effective_roles() if r not in HRM_ROLE_PERMS and r not in ("super_admin", "normal_user"))


def set_role_map(user, hr_role, roles):
    """A super admin says which existing roles also act for `hr_role` in HR steps ([] = none)."""
    import json
    if (user or {}).get("role") != "super_admin":
        return "hrm.adm.err.forbidden"
    roles = sorted({r for r in roles if r})
    if hr_role not in step_roles() or set(roles) - set(stand_in_roles()):
        return "hrm.adm.err.bad_value"
    from app.hrm.constants import HUB_PERMS
    if not all(user_has_permission({"role": r}, HUB_PERMS) for r in roles):
        return "hrm.adm.err.map_no_access"          # a stand-in who cannot open HR pages would hold steps for ever
    conn = get_db()
    try:
        m = wf.role_map(conn)
        old = m.pop(hr_role, [])
        if roles:
            m[hr_role] = roles
        conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value) VALUES (?, '')", (wf.ROLE_MAP_KEY,))
        conn.execute("UPDATE hrm_settings SET value=? WHERE key=?", (json.dumps(m, sort_keys=True), wf.ROLE_MAP_KEY))
        _audit(conn, user["username"], "hrm_adm_role_map",
               f"{hr_role}: {', '.join(old) or 'none'} -> {', '.join(roles) or 'none'}")
        conn.commit()
    finally:
        conn.close()
    return None


# ---- role / permission changes: old -> new in the audit log, and the HR manager hears of HR rights ----
def _extra(u):
    import json
    try:
        v = json.loads(u.get("extra_perms") or "[]")
        return set(v) if isinstance(v, list) else set()
    except (TypeError, ValueError):
        return set()


def _hr_rights(u):
    from app.security import user_permissions
    return {p for p in user_permissions(u) if p == "*" or p.startswith("hrm_") and p != "hrm_self"}


def _tell_hr(conn, actor, target, message):
    """Bell the HR manager (the super admins when there is none), never the two people in the change."""
    from uuid import uuid4          # every change rings: two in the same second are two bells
    skip = {actor.get("id"), target}
    who_ = wf._holders(conn, "hr_manager", {}) - skip or wf._holders(conn, "super_admin", {}) - skip
    wf._bell(conn, who_, f"hrm:role:{target}:{uuid4().hex[:12]}", "HR or payroll role changed", message,
             "/hr/admin/users-roles", "warning")


def role_changed(conn, actor, uid, username, old, new):
    """Record one account's role / extra permissions / department limit `old` -> `new` (dicts; a limit missing
    from `new` did not change) on the caller's transaction."""
    from app.hrm.constants import HRM_ROLE_PERMS
    actor = actor or {}
    a, b, x, y = old.get("role"), new.get("role"), _extra(old), _extra(new)
    watch = set(HRM_ROLE_PERMS) | {"cfo", "finance_manager"}
    was, now = (" / ".join(v.strip() for v in (u.get("scope_department"), u.get("scope_section")) if (v or "").strip())
                or "no limit" for u in (old, dict(old, **new)))
    if was != now:            # the limit decides whose files and salaries an HR account opens
        _audit(conn, actor.get("username"), "scope_change", f"{username}: department {was} -> {now}")
        if watch & {a, b} or _hr_rights(old) or _hr_rights(new):
            _tell_hr(conn, actor, uid, f"{actor.get('username')} changed the department limit of {username}: {was} -> {now}")
    if a == b and x == y:
        return
    _audit(conn, actor.get("username"), "role_change",
           f"{username}: role {a or 'none'} -> {b or 'none'}, perms added {', '.join(sorted(y - x)) or 'none'}, "
           f"removed {', '.join(sorted(x - y)) or 'none'}")
    if a != b and (watch & {a, b} or _hr_rights(old) != _hr_rights(new)):
        _tell_hr(conn, actor, uid, f"{actor.get('username')} changed the role of {username}: {a or 'none'} -> {b or 'none'}")
    elif _hr_rights(old) != _hr_rights(new):
        _tell_hr(conn, actor, uid, f"{actor.get('username')} changed the HR permissions of {username}")


def role_perms_changed(conn, actor, role, old, new):
    """The same for a role edited on the Roles page: every account holding it changes."""
    old, new = set(old), set(new)
    if old == new:
        return
    _audit(conn, actor.get("username"), "role_perms_change",
           f"{role}: added {', '.join(sorted(new - old)) or 'none'}, removed {', '.join(sorted(old - new)) or 'none'}")
    if any(p == "*" or p.startswith("hrm_") for p in old ^ new):
        _tell_hr(conn, actor, 0, f"{actor.get('username')} changed the HR permissions of {role}")


def request_role(user, form):
    """HR asks IT for an HR role on an account; HR never assigns roles itself."""
    from app.hrm.constants import HRM_ROLE_PERMS
    from app.accounts.services import _users_with_perm
    role, reason = (form.get("role") or "").strip(), " ".join((form.get("reason") or "").split())[:200]
    if role not in HRM_ROLE_PERMS:
        return "hrm.adm.err.bad_value"
    if not reason:
        return "hrm.adm.err.reason"
    conn = get_db()
    try:
        to = _user(conn, form.get("username"))
        if not to or not to["is_active"]:
            return "hrm.adm.err.no_user"
        ids = {r["id"] for r in conn.execute("SELECT id, username FROM users").fetchall()
               if r["username"] in set(_users_with_perm(conn, "users_assign_role"))} - {to["id"]}
        if not ids:
            return "hrm.adm.err.no_user"
        wf._bell(conn, ids, f"hrm:rolereq:{to['id']}:{role}:{today()}", "HR role requested",
                 f"{user['username']} asks for the role {role} for {to['username']}: {reason}",
                 f"/admin/registrations/{to['id']}")
        _audit(conn, user["username"], "hrm_adm_role_request", f"{to['username']}: {to['role']} -> {role}: {reason}")
        conn.commit()
    finally:
        conn.close()
    return None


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


def _user_row(conn, uid):
    r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None


def lent_labels(conn, frm, to):
    """The steps of `frm`'s role that `to` could not take: [{key, steps}] per process."""
    out = {}
    for pk, step in wf.lent_steps(conn, frm, to)[1]:
        out.setdefault(pk, []).append(step)
    return [{"key": pk, "steps": steps} for pk, steps in out.items()]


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
        live = [d for d in given + recv + every if d["active"] and d["end_date"] >= today().isoformat()]
        for d in live:              # said on the page before the day comes: the steps this delegate will not get
            d["left"] = lent_labels(conn, _user_row(conn, d["from_user_id"]), _user_row(conn, d["to_user_id"]))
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
        carried, left = wf.lent_steps(conn, _user_row(conn, frm["id"]), to)
        if left and not carried:                        # part of it: the page lists what stays behind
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
    """(record page or None, True when the step may only be acted on there: its evidence gates,
    signature, ratings or amounts are on that page)."""
    import json
    from app.hrm.comp.common import record_url as lane_f
    from app.hrm.perf.services import record_url as lane_e
    from app.hrm.recruit.common import record_url as lane_d
    pk, sid = task.get("process_key") or "", task.get("subject_id")
    u = lane_d(task) or lane_e(task) or lane_f(task)
    if u:
        return u, True
    if pk.startswith("p8_er") and sid:
        return "/hr/er/cases/%d" % int(sid), False
    ctx = json.loads(task.get("context_json") or "{}")
    url = {"p21_employee_file": "/hr/employees/%s", "p24_job_change": "/hr/changes/%s", "p25_exit": "/hr/exits/%s",
           "p23_payroll": "/hr/payroll/runs/%s", "p22_request": "/hr/me/time-requests/%s",
           "p9_campaign": "/hr/campaigns/%s", "p9_policy": "/hr/policies-admin/versions/%s",
           "trv_travel": "/hr/travel/%s"}.get(pk)
    if pk == "p23a_advance" and ctx.get("advance_id"):
        return "/hr/payroll/advances/%d" % int(ctx["advance_id"]), False
    return (url % int(sid) if url and sid else None), pk in ("p23_payroll", "p9_campaign", "p9_policy")


def record_guard(task_id):
    """The page a step must be acted on, when the generic inbox may not take it; else None."""
    conn = get_db()
    try:
        r = conn.execute("SELECT i.process_key, i.subject_id, i.context_json FROM hrm_wf_tasks t JOIN "
                         "hrm_wf_instances i ON i.id=t.instance_id WHERE t.id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    url, only = record_url(dict(r)) if r else (None, False)
    return url if only else None


# ---- every open step, and moving one to somebody else -------------------------------------------------
MOVE = "hrm_core_manage"


def open_steps(user, limit=200):
    """Open steps of every HR process for whoever may move them: stuck first, then the longest waiting.
    Never a case about me or one I asked for; ER cases only for their handlers; my departments only."""
    import json
    from app.hrm.core.services import dept_scope_sql
    from app.hrm.er.services import visible_tasks
    if not user_has_permission(user, MOVE):
        return []
    conn = get_db()
    try:
        rows = conn.execute(wf._TASK_SQL + "ORDER BY t.id").fetchall()
        stuck = wf._stuck(conn, rows, wf.role_map(conn))
        emp = {t["id"]: wf._subject_employee(t, json.loads(t["context_json"] or "{}")) for t in rows}
        subj = wf._subject_map(conn, emp.values())
        sql, args = dept_scope_sql(user, "e")
        ok = None if sql == "1=1" else {r["id"] for r in conn.execute(
            f"SELECT e.id FROM prob_employees e WHERE {sql}", args).fetchall()}
        rows = [t for t in rows if user["id"] != t["requester_user_id"] and user["id"] not in subj.get(emp[t["id"]], ())
                and (ok is None or emp[t["id"]] is None or emp[t["id"]] in ok)]
        names = {r["id"]: r["full_name"] or r["username"] for r in conn.execute(
            "SELECT id, username, full_name FROM users").fetchall()}
        out = visible_tasks(user, wf._with_titles(rows))
        now = utcnow()
        for t in out:
            t["open_url"] = record_url(t)[0]
            t["stuck"], t["overdue"] = t["id"] in stuck, bool(t["due_at"] and t["due_at"] < now)
            t["holder"] = names.get(t["assignee_user_id"]) if t["assignee_user_id"] else None
            t["who"] = [] if t["holder"] else who("role:" + (t["assignee_role"] or ""))
        out.sort(key=lambda t: (not t["stuck"], not t["overdue"], t["created_at"]))
        out = out[:limit]
        refs = wf._refs(conn, out)
        for t in out:
            t["ref"] = refs[t["subject_type"], t["subject_id"]]
        return out
    finally:
        conn.close()


def move_task(user, task_id, to_username, reason):
    """HR admin hands one open step to somebody else. An i18n error key, or None when done."""
    import json
    from app.hrm.constants import HUB_PERMS
    reason = " ".join((reason or "").split())[:300]
    if not reason:
        return "hrm.adm.err.reason"
    t = next((x for x in open_steps(user, None) if x["id"] == task_id), None)
    if not t:                                    # not mine to move, or already closed
        return "hrm.adm.err.move_no"
    conn = get_db()
    try:
        to = _user(conn, to_username)
        if not to or not to["is_active"]:
            return "hrm.adm.err.no_user"
        if to["id"] == user["id"]:
            return "hrm.adm.err.move_self"
        if not user_has_permission(to, HUB_PERMS):
            return "hrm.adm.err.not_hr_user"
        inst = wf._load(conn, t["instance_id"])
        need = wf._NEED.get(t["process_key"])
        ctx = json.loads(inst["context_json"] or "{}")
        own = wf._resolve(conn, inst, ctx, t["assignee_scope"] or "role:")[0] == to["id"]       # the line manager themself
        home = own and t["kind"] != "decision"      # their own work step comes home, and follows the employee file again
        if to["id"] in wf._bar(conn, inst, t["kind"], t["step_key"], to["id"], t["assignee_scope"] if own else "role:") \
                | (set() if home else wf._blocked(conn, inst, ctx, t["step_key"])) or need and not user_has_permission(to, need):
            return "hrm.adm.err.move_barred"
        # a decision stays with its desk, the desk's mapped roles, its backups or a super admin: whoever moves it
        # must not pick the person who controls them. Work steps: also whoever holds one of the desk's rights.
        role, rmap, desk = wf.desk(t), wf.role_map(conn), set()
        first = t["assignee_scope"][5:] if (t["assignee_scope"] or "").startswith("role:") else role
        for r in role.split("|") + first.split("|"):            # a step that went to a stand-in may come home
            desk |= wf._acting_roles(r, rmap) | set(wf.BACKUP.get(r, ("hr_manager",)))
        old = _user_row(conn, t["assignee_user_id"]) if t["assignee_user_id"] else None
        rights = {"*"} | {p for r in role.split("|") for p in _hr_rights({"role": r})
                          if t["kind"] != "decision" and p.endswith(("_manage", "_approve"))}
        if not home and role and to["role"] not in desk and not rights & _hr_rights(to):
            return "hrm.adm.err.move_desk" if t["kind"] == "decision" else "hrm.adm.err.cannot_carry"
        if not wf._move(conn, inst, t, reason, user["username"], to["id"], None, named=None if home else user["username"]):
            conn.rollback()
            return "hrm.adm.err.move_no"
        if t["kind"] == "decision":          # the desk it was taken from hears who moved it, to whom and why
            lost = {t["assignee_user_id"]} | (wf._holders(conn, role, rmap, need) if role else set())
            wf._bell(conn, lost - wf._bar(conn, inst, t["kind"], t["step_key"]) - {None, user["id"], to["id"]},
                     f"hrm:moved:{t['id']}:{utcnow()}", "HR step moved from your desk",
                     f"{wf._label(conn, inst, t['process_title'])} was moved from your desk to {to['username']} "
                     f"by {user['username']}: {reason}", "/hr/tasks", "warning")
        _audit(conn, user["username"], "hrm_adm_task_move",
               f"task {t['id']} {t['process_key']}/{t['step_key']}: "
               f"{(old or {}).get('username') or 'role:' + role} -> {to['username']}: {reason}")
        conn.commit()
        return None
    finally:
        conn.close()


def ask_link(user, task_id, username):
    """IT, on its open 'system account' step, names the account of the new employee; HR confirms the link."""
    t = next((x for x in wf.pending_for(user) if x["id"] == task_id and x["step_key"] == "it_account"), None)
    if not t:
        return "hrm.msg.not_assignee"
    conn = get_db()
    try:
        to = _user(conn, username)
        if not to or not to["is_active"]:
            return "hrm.adm.err.no_user"
        if conn.execute("SELECT id FROM prob_employees WHERE user_id=?", (to["id"],)).fetchone():
            return "hrm.adm.err.already_linked"
        e = conn.execute("SELECT employee_code, user_id FROM prob_employees WHERE id=?", (t["subject_id"],)).fetchone()
        if not e or e["user_id"]:
            return "hrm.adm.err.already_linked"
        from app.accounts.services import _users_with_perm
        names = set(_users_with_perm(conn, MOVE)) - {user["username"], to["username"]}
        ids = {r["id"] for r in conn.execute("SELECT id, username FROM users").fetchall() if r["username"] in names}
        wf._bell(conn, ids, f"hrm:linkreq:{t['subject_id']}:{to['id']}:{today()}", "Account link requested",
                 f"{user['username']} asks to link the account {to['username']} to employee {e['employee_code'].replace(' ', '-')}",
                 "/hr/employees/links")
        _audit(conn, user["username"], "hrm_adm_link_request", f"employee {t['subject_id']} <- {to['username']}")
        conn.commit()
        return None
    finally:
        conn.close()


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
        # a finished exit step (payroll, IT) opens the exit only for whoever may open the exit itself
        from app.hrm.exit.services import _visible_sql
        ids, (sql, args) = [t["subject_id"] for t in done if t["process_key"] == "p25_exit"], _visible_sql(user, conn)
        exits = {r["id"] for r in conn.execute(
            "SELECT x.id FROM hrm_exits x JOIN prob_employees e ON e.id=x.employee_id WHERE x.id IN "
            f"({','.join('?' * len(ids))}) AND {sql}", ids + list(args)).fetchall()} if ids else set()
    finally:
        conn.close()
    for t in done:
        t["open_url"] = record_url(t)[0] if t["process_key"] != "p25_exit" or t["subject_id"] in exits else None
    return tasks, done

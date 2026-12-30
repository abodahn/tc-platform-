"""
TC Platform — Procurement & Approvals service layer.

All workflow logic lives here so routes stay thin: creating a PR, building the
threshold-driven approval ladder, stamping an approver's digital signature,
advancing/rejecting, and auto-generating the Purchase Order on final approval.
Each mutating action writes an immutable audit event and surfaces the right
platform-bell notification.
"""
import base64
import hashlib
import json
import logging
import math
import re
import secrets
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.timefmt import local, now_local
from app.security import has_permission, user_has_permission, effective_roles
from app.approvals import constants as C
from app.approvals.constants import (
    build_ladder, ladder_rungs, rungs_from_stages, stage_label, STAGE_ROLES,
    PR_STATUSES, LADDER, APPROVAL_MATRIX, DEPARTMENTS,
    VALUE_STAGES, DEMAND_STAGES, PRICING_GATE_STAGE)

log = logging.getLogger("tc.procurement")

# Wording for the two facts ladder_signer_health() now returns about a rung whose
# configured roles do not hold its DOAM authority level. Kept here rather than in
# app/static/i18n/*.json, which this module does not own; the same pattern as
# app/approvals/catalogue.py. Read by /governance/findings.
I18N = {
    "gov.find.level": ("Authority level required",
                       "مستوى الصلاحية المطلوب",
                       "Gereken yetki seviyesi"),
    "gov.find.underlevel": (
        "Below the authority level this rung commits at, so it cannot sign:",
        "أقل من مستوى الصلاحية المطلوب لهذه الدرجة، لذلك لا يمكنه التوقيع:",
        "Bu basamağın taahhüt ettiği yetki seviyesinin altında olduğu için imzalayamaz:"),
}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _today():
    """Today's calendar date in company time (Config.TC_TZ), "YYYY-MM-DD": what a
    person picking a date on a form means by "today" (UTC is yesterday 00:00-02:00 Cairo)."""
    return now_local().date().isoformat()


def _year():
    return datetime.now(timezone.utc).year


def _age_hours(ts):
    """Hours elapsed since an ISO 'YYYY-MM-DD HH:MM:SS' timestamp (UTC), or None."""
    if not ts:
        return None
    try:
        t = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0.0, (datetime.now(timezone.utc) - t).total_seconds() / 3600.0)


def doc_no(prefix, n):
    return f"{prefix}-{_year()}-{n:06d}"


# --------------------------------------------------------------------------
# audit + notifications
# --------------------------------------------------------------------------
def audit(conn, pr_id, actor, action, detail="", ip=None):
    conn.execute(
        "INSERT INTO pr_events (pr_id, actor, action, detail, ip, created_at) "
        "VALUES (?,?,?,?,?,?)", (pr_id, actor, action, detail, ip, _now()))


def notify_users(conn, usernames, severity, title, message, link=None, module="procurement",
                 email=True, personal=False):
    """Send a per-user bell notification to each username (deduped, skips blanks),
    and, when SMTP is configured, an email to those who allow it (email=False:
    the caller sends its own email for this event, e.g. _remind_email).
    personal=True: waiting for the reader's own signature or overdue at his step,
    so it is still emailed to a user whose notif_prefs say only_mine.
    email=<list>: the email is added to that list for the caller to send after its
    commit (_send_queued), so a transaction that is rolled back mails nobody."""
    targets = {u for u in usernames if u}
    for u in targets:
        conn.execute(
            "INSERT INTO notifications (severity, module, title, message, target_user, link, created_at) "
            "VALUES (?,?,?,?,?,?,?)", (severity, module, title, message, u, link, _now()))
    if isinstance(email, list):
        email.append((targets, title, message, link, module, personal))
        return
    if not email:
        return
    _send_queued(conn, [(targets, title, message, link, module, personal)])


def _send_queued(conn, mails):
    for mail in mails:
        try:
            _email_targets(conn, *mail)
        except Exception:
            pass  # email is best-effort; never block the workflow


def _email_enabled(prefs, personal=False):
    """Per-user email preference (default ON if unset). only_mine (owner
    2026-12-08): email only what is personally the reader's (personal=True)."""
    if not prefs:
        return True
    try:
        import json
        p = json.loads(prefs) if isinstance(prefs, str) else prefs
        return bool(p.get("email", True)) and (personal or not p.get("only_mine"))
    except Exception:
        return True


def _email_targets(conn, usernames, title, message, link, module="procurement", personal=False):
    from config import Config
    if not getattr(Config, "SMTP_HOST", "") or not usernames:
        return
    ph = ",".join(["?"] * len(usernames))
    rows = conn.execute(
        f"SELECT email, notif_prefs, lang_pref FROM users WHERE username IN ({ph}) AND is_active=1",
        tuple(usernames)).fetchall()
    # one email per language, so each reader gets the procurement text in theirs
    by_lang = {}
    for r in rows:
        if r["email"] and _email_enabled(r["notif_prefs"], personal):
            lang = (r["lang_pref"] or "en") if module == "procurement" else "en"
            by_lang.setdefault(lang, []).append(r["email"])
    if not by_lang:
        return
    base = (getattr(Config, "PUBLIC_URL", "") or "").rstrip("/")
    url = (base + link) if (base and link) else (link or "")
    from app.services.alerts import send_email_to
    from app.approvals.notif_text import localise
    for lang, recips in by_lang.items():
        t, m = localise(title, message, lang)
        body = f"{m}\n\n{('Open: ' + url) if url else 'Open the TC Platform to review.'}\n\n— TC Platform"
        send_email_to(recips, f"[TC Platform] {t}", body)


def _remind_email(conn, usernames, build, important=False, link=None, personal=True):
    """One branded HTML email per reader language (reminder_emails builders):
    build(lang, url) -> (subject, html, text). Same audience rules as
    _email_targets: active accounts with an address whose email pref is on.
    personal defaults True: these are sign prompts and overdue reminders."""
    from config import Config
    if not getattr(Config, "SMTP_HOST", "") or not usernames:
        return
    try:
        ph = ",".join(["?"] * len(usernames))
        rows = conn.execute(
            f"SELECT email, notif_prefs, lang_pref FROM users WHERE username IN ({ph}) AND is_active=1",
            tuple(usernames)).fetchall()
        by_lang = {}
        for r in rows:
            if r["email"] and _email_enabled(r["notif_prefs"], personal):
                by_lang.setdefault(r["lang_pref"] or "en", []).append(r["email"])
        base = (getattr(Config, "PUBLIC_URL", "") or "").rstrip("/")
        url = (base + link) if (base and link) else None
        from app.services.alerts import send_html_to
        for lang, recips in by_lang.items():
            subject, html, text = build(lang, url)
            send_html_to(recips, subject, html, text, important=important)
    except Exception:
        pass  # email is best-effort; never block the workflow


# --------------------------------------------------------------------------
# Workflow & Governance — DB override -> constants.py default
# --------------------------------------------------------------------------
# Every accessor below reads a tiny override table on each call (no cache), so a
# setting an admin saves takes effect on the next request with no restart. When
# the row is absent, blank, or fails coercion, the constant is used — which is
# exactly why a database with NO override rows behaves as the module always has.
def _raw_setting(conn, key):
    """Stored string for a knob, or None. Tolerates a pre-migration database
    (table not created yet) so the engine falls back to the constant instead of
    raising on a money path."""
    try:
        r = conn.execute("SELECT value FROM proc_settings WHERE key=?", (key,)).fetchone()
    except Exception:
        return None
    return r["value"] if r else None


def num_setting(conn, key, *, rows=None):
    """Numeric knob: the override coerced against its spec, else the constant.
    Blank, non-numeric, NaN, infinity and out-of-bounds all fall back, so a bad
    entry can never disable a gate or widen a payment cap."""
    spec = C.WORKFLOW_SETTINGS.get(key) or {}
    default = spec.get("default")
    raw = _raw_setting(conn, key) if rows is None else rows.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):     # NaN / +-inf
        return default
    lo, hi = spec.get("min"), spec.get("max")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        return default
    return int(v) if spec.get("kind") == "int" else v


_TRUE_WORDS = {"1", "true", "yes", "on"}
_FALSE_WORDS = {"0", "false", "no", "off"}


def bool_setting(conn, key, *, rows=None):
    """Boolean knob. Only an unambiguous word counts; anything else (blank,
    "maybe", a number) falls back to the constant rather than silently turning a
    control off."""
    raw = _raw_setting(conn, key) if rows is None else rows.get(key)
    s = str(raw).strip().lower() if raw is not None else ""
    if s in _TRUE_WORDS:
        return True
    if s in _FALSE_WORDS:
        return False
    return bool((C.WORKFLOW_SETTINGS.get(key) or {}).get("default"))


def live_matrix(conn, kind="opex", *, rows=None):
    """Fixed owner-approved matrix; stored thresholds no longer affect routing.
    `rows` kept so the perf callers that already hold the settings still work."""
    return C.matrix_for(kind, lambda key: num_setting(conn, key, rows=rows))


def effective_thresholds(kind="opex", *, rows=None):
    """The amounts in force, for a caller with no connection (the settings and
    governance screens). Pre-DOAM the paper form's matrix is still the policy,
    so the flag is honoured here rather than at each of the three call sites."""
    if not C.DOAM_IN_FORCE and (kind or "opex").strip().lower() != "capex":
        return {k: float(v) for k, v in C.ACTIVE_MATRIX.items()}
    if rows is not None:                 # settings already in hand: no connection needed
        return live_matrix(None, kind, rows=rows)
    conn = get_db()
    try:
        return live_matrix(conn, kind)
    finally:
        conn.close()


def stage_roles_map(conn=None):
    """{stage: set(role_keys)} — constants.STAGE_ROLES with any admin override
    from proc_stage_meta applied. `role` may hold a comma-separated list.

    Unknown role keys are dropped, and if nothing valid remains the constant is
    kept: a typo must never leave a stage that nobody but an admin can sign."""
    own = conn is None
    if own:
        conn = get_db()
    try:
        try:
            rows = conn.execute("SELECT stage, role FROM proc_stage_meta "
                                "WHERE role IS NOT NULL AND role<>''").fetchall()
        except Exception:
            rows = []                       # pre-migration database -> constants
    finally:
        if own:
            conn.close()
    out = {k: set(v) for k, v in STAGE_ROLES.items()}
    valid = set(effective_roles())
    for r in rows:
        if r["stage"] not in C.SIGNING_STAGES:
            continue                        # only ladder stages are ever signed
        picked = {x.strip() for x in str(r["role"] or "").split(",") if x.strip()} & valid
        if picked:
            out[r["stage"]] = picked
    return out


def stage_role(stage):
    """Effective roles that sign `stage` (override -> constant)."""
    return stage_roles_map().get(stage, set())


def _may_sign(user):
    """The per-PERSON half of can_act(): proc_approve or proc_admin, from the role (DB custom_roles overlay included) plus the user's own extra_perms."""
    u = dict(user) if user else {}
    return user_has_permission(u, "proc_approve") or user_has_permission(u, "proc_admin")


def role_holders(conn, roles):
    """Usernames who may sign on behalf of any of `roles`: everyone actively
    holding one, plus anyone with an active delegation from such a person.
    Only active accounts with procurement signing permission are counted.
    Two queries regardless of how many roles are passed."""
    roles = {r for r in (roles or ()) if r}
    if not roles:
        return set()
    ph = ",".join(["?"] * len(roles))
    out = {r["username"] for r in conn.execute(
        f"SELECT username, role, extra_perms FROM users WHERE is_active=1 "
        f"AND COALESCE(account_status,'active')='active' AND role IN ({ph})",
        tuple(roles)).fetchall() if _may_sign(r)}
    today = _today()
    sql = (f"SELECT d.to_user u, tu.role, tu.extra_perms FROM proc_delegations d "
           f"JOIN users usr ON usr.username=d.from_user JOIN users tu ON tu.username=d.to_user "
           f"WHERE d.is_active=1 AND usr.role IN ({ph}) "
           f"AND tu.is_active=1 AND COALESCE(tu.account_status,'active')='active' "
           f"AND (d.from_date IS NULL OR d.from_date<=?) AND (d.to_date IS NULL OR d.to_date>=?)")
    for r in conn.execute(sql, tuple(roles) + (today, today)).fetchall():
        if _may_sign(r):
            out.add(r["u"])
    return out


def stage_signers(conn, stage, roles):
    """Usernames who may ACTUALLY sign `stage`: role_holders() minus anyone whose
    role sits below the rung's DOAM §3.2 authority level.

    THE one definition of "who can sign this rung", because two of them is how
    the ladder deadlocks. can_act() refuses an under-level signer, so any caller
    that asks "is this rung covered?" with the unfiltered set gets yes for a rung
    nobody may commit — and the SoD climb, which exists precisely to break that,
    concludes a colleague can sign and stays put. Measured before this existed:
    the CFO rung mapped to {cfo, purchasing_manager} (an admin adding the buyer
    so he could help chase approvals), the CFO raises a 600,000 request himself,
    and the rung parked forever — buyer 'forbidden', CFO 'self_approval', nothing
    escalated, status 'pending' with no error anywhere.

    Roles are filtered, not people: authority is a property of the role, and a
    delegation deliberately conveys the DELEGATED role's authority."""
    return role_holders(conn, [r for r in (roles or ()) if C.holds_authority(r, stage)])


def ladder_signer_health(conn=None):
    """Every ladder rung with the roles that sign it and whether anyone can.

    A rung whose roles have no active holder is a SILENT deadlock, not an error:
    resolve_escalation() treats "nobody eligible at all" as unchanged, so the
    request simply sits there until somebody is given the role or a delegation,
    or the super admin signs it in place (proc_admin cannot). This reports the condition before a request lands
    on it.

    Covers the DOAM ladder and any legacy rung not in it, so the answer stays
    right whichever ladder DOAM_IN_FORCE selects. Per rung:
      roles         the role keys that may sign it (stage-role override applied)
      level         the DOAM §3.2 authority level the rung commits at
      underlevel    those roles that do NOT hold it (they cannot sign the rung)
      unregistered  those roles that are in no role registry at all
      holders       count of active users (incl. delegates) who hold one
      ok            False = nobody can sign this rung
    """
    own = conn is None
    if own:
        conn = get_db()
    try:
        rmap = stage_roles_map(conn)
        registry = set(effective_roles())
        stages = [C.HR_HEAD_STAGE] + list(C.DOAM_LADDER) + [
            s for s in C.LADDER if s not in C.DOAM_LADDER]
        out = []
        for stage in stages:
            roles = sorted(rmap.get(stage, ()))
            # A role mapped to the rung but BELOW its DOAM authority level cannot
            # sign it (can_act applies the same filter), so it must not be counted
            # as a holder — a rung nobody may commit would otherwise read as
            # staffed and the deadlock would be silent again. Same for a role with
            # no level recorded at all, which fails closed by design.
            holders = stage_signers(conn, stage, roles)
            out.append({"stage": stage, "label": C.stage_label(stage),
                        "roles": roles,
                        "level": C.DOAM_LEVEL.get(stage),
                        "underlevel": [r for r in roles
                                       if not C.holds_authority(r, stage)],
                        "unregistered": [r for r in roles if r not in registry],
                        "holders": len(holders),
                        "ok": bool(holders)})
        return out
    finally:
        if own:
            conn.close()


def eligible_approvers(conn, stage, roles=None):
    """Usernames allowed to act on a stage: everyone holding a qualifying role,
    plus anyone with an active delegation from such a person.

    `roles` overrides the stage's configured roles — pass a step's escalated role
    set so a notification reaches whoever actually has to sign that rung.

    Roles below the rung's DOAM authority level are dropped, the same filter
    can_act() applies, so a rung never sends a signature request to somebody who
    would be refused when they opened it."""
    if roles is None:
        roles = stage_roles_map(conn).get(stage, set())
    return list(stage_signers(conn, stage, roles))


def _perm_holders(conn, perm):
    """Active accounts holding `perm` (a name or a tuple of names) through their
    role — DB overlay included, '*' counts — or their own extra_perms."""
    return [r["username"] for r in conn.execute(
        "SELECT username, role, extra_perms FROM users WHERE is_active=1 "
        "AND COALESCE(account_status,'active')='active'").fetchall()
        if user_has_permission(dict(r), perm)]


def _proc_admins(conn):
    """Usernames alerted to fix a stuck ladder (by assigning a role or a
    delegation — they do not sign it): super_admin plus every active account
    holding proc_admin, by role or per-user grant."""
    return _perm_holders(conn, "proc_admin")


def _memo(cache, key, fn):
    """fn() once per `cache` (a dict one batch job passes down), or every call
    when cache is None. Roles and delegations do not change inside one pass."""
    if cache is None:
        return fn()
    if key not in cache:
        cache[key] = fn()
    return cache[key]


def _step_signers(conn, pr, step, cache=None):
    """Who may sign this pending step of this request — never the requester.
    Empty for a parked rung (esc_role '': the climb found nobody free) and for a
    rung whose roles have no active holder; both need an admin, not a prompt."""
    if _pr_field(step, "stage") == C.ITEM_CONTROL_STAGE:
        from app.approvals import item_control as IC
        return IC.signers(conn, _pr_field(step, "assignee")) - {pr["requester"]}
    esc = _pr_field(step, "esc_role")
    if esc == "":
        return set()
    roles = frozenset(_csv_set(esc) or _memo(cache, "rmap", lambda: stage_roles_map(conn))
                      .get(step["stage"], ()))
    people = _memo(cache, ("signers", step["stage"], roles),
                   lambda: set(stage_signers(conn, step["stage"], roles)))
    return set(people) - {pr["requester"]}


def _step_notify(conn, pr, step, cache=None):
    """Who to TELL that this pending step is on their desk — a subset of
    _step_signers (who MAY sign; can_act and SoD are untouched).

    A role that is also the dedicated signer of a LATER pending rung of the same
    request (warehouse_manager on the 'warehouse' rung) is left out while anybody
    else can sign this one, so the manager hears about the request when it reaches
    THEIR rung. Nobody else (a site with no storekeeper, or the requester is the
    only one) -> the full set, so the request still moves. An escalated step is
    already pointed at its signers and is not narrowed. A person told here with an
    active delegation to another signer of the rung is replaced by that delegate.

    `cache` (a dict) lets a batch job (aging, escalations) share the role and
    delegation lookups across rows: one pending-steps query per request remains."""
    signers = _step_signers(conn, pr, step, cache)
    people = signers
    if signers and not _pr_field(step, "esc_role"):
        rmap = _memo(cache, "rmap", lambda: stage_roles_map(conn))
        roles = set(rmap.get(step["stage"]) or ())
        pending = _memo(cache, ("pending", pr["id"]), lambda: conn.execute(
            "SELECT stage, seq, esc_role FROM pr_steps WHERE pr_id=? "
            "AND status='pending'", (pr["id"],)).fetchall())
        seq = _pr_field(step, "seq")
        if seq is None:   # a rung described by stage only (the submit prompt)
            seq = min((r["seq"] for r in pending if r["stage"] == step["stage"]), default=None)
        later = set()
        for r in pending:
            if seq is not None and r["seq"] > seq:
                later |= step_roles(r, rmap)
        if roles & later:
            narrow = frozenset(roles - later)
            people = (set(_memo(cache, ("signers", step["stage"], narrow),
                                lambda: set(stage_signers(conn, step["stage"], narrow))))
                      - {pr["requester"]}) or signers
    if people:
        # away: someone told here handed their signature (an active delegation) to
        # another person who may sign this rung -> tell the delegate instead, even
        # one the narrowing above left out. A delegation to the requester (who never
        # signs their own request) or an expired one changes nothing.
        today = _today()
        frm, to = sorted(people), sorted(signers)
        pairs = _memo(cache, ("away", tuple(frm), tuple(to)), lambda: [
            (r["from_user"], r["to_user"]) for r in conn.execute(
                f"SELECT from_user, to_user FROM proc_delegations WHERE is_active=1 "
                f"AND from_user IN ({','.join('?' * len(frm))}) "
                f"AND to_user IN ({','.join('?' * len(to))}) AND from_user <> to_user "
                f"AND (from_date IS NULL OR from_date<=?) AND (to_date IS NULL OR to_date>=?)",
                tuple(frm) + tuple(to) + (today, today)).fetchall()])
        if pairs:
            people = (set(people) - {f for f, _ in pairs}) | {t for _, t in pairs}
    return set(people)


def _prompt_rung(conn, pr, rows, message, exclude=(), alerted=()):
    """'New request to sign' to the people whose turn `rows` (the rung that just
    became current) is — _step_notify. A step nobody may sign sends the proc admins
    one critical alert instead, unless its stage is in `alerted` (already told)."""
    targets, orphan = set(), []
    for r in rows:
        people = _step_notify(conn, pr, r)
        targets |= people
        if not people and r["stage"] not in alerted:
            orphan.append(r["stage"])
    targets -= set(exclude)
    _sign_prompt(conn, targets, message, pr["id"])
    _alert_no_signer(conn, pr, orphan)
    try:   # a Finance rung is now current: tell it about a cheaper market offer
        from app.approvals import market_check
        market_check.on_rung(conn, pr, rows)
    except Exception:
        pass
    return targets


def _sign_prompt(conn, users, message, pr_id):
    """'New request to sign': the bell row plus ONE branded HTML email per reader
    language, both opening the signature panel (?sign=1). Signing still needs the
    login and the normal signature step; the link only scrolls to it."""
    users = {u for u in users if u}
    link = _sign_link(pr_id)
    notify_users(conn, users, "warning", "New request to sign", message, link=link, email=False)
    from app.approvals import reminder_emails as RE
    _remind_email(conn, users, lambda lang, url: RE.sign_prompt(lang, message, url), link=link)


def _alert_no_signer(conn, pr, stages):
    if C.ITEM_CONTROL_STAGE in stages:      # signed by assignment: the fix is a new assignee
        from app.approvals import item_control as IC
        IC.alert_no_signer(conn, pr)
        stages = [s for s in stages if s != C.ITEM_CONTROL_STAGE]
    if not stages:
        return
    labels = " + ".join(stage_label(s) for s in stages)
    notify_users(conn, _proc_admins(conn), "critical", "Approval rung has no signer",
                 f"{pr['pr_no']} is waiting at {labels}, but nobody other than the "
                 f"requester ({pr['requester']}) may sign it. The super admin can sign it in "
                 f"place, or delegate the authority or add a second role holder.", link=_pr_link(pr["id"]))


_SIGN_PROMPTS = ("New request to sign", "Approval overdue", "Approval overdue (level 2)")


def _clear_sign_prompts(conn, pr, steps, keep=()):
    """A rung left pending: mark read the unread sign/overdue prompts this request
    sent to anyone who could sign `steps`, except whoever can still sign a `keep`
    step (a co-pending parallel rung). Proc admins count as recipients for any rung:
    they get the overdue alerts (they cannot sign it). Other rows are left alone."""
    def holders(rows):
        out = set(_proc_admins(conn)) if rows else set()
        for s in rows:
            if _pr_field(s, "stage") == C.ITEM_CONTROL_STAGE:
                from app.approvals import item_control as IC
                out |= IC.signers(conn, _pr_field(s, "assignee"))
                continue
            out |= set(eligible_approvers(
                conn, s["stage"], roles=_csv_set(_pr_field(s, "esc_role")) or None))
        return out
    still = holders(keep)
    if keep:  # whoever already signed a rung of this request may not sign another
        still -= {r["approver_user"] for r in conn.execute(
            "SELECT approver_user FROM pr_steps WHERE pr_id=? AND status='approved'",
            (pr["id"],)).fetchall()}
    users = holders(steps) - still
    if not users:
        return
    ph = ",".join(["?"] * len(users))
    conn.execute(
        f"UPDATE notifications SET is_read=1 WHERE module='procurement' AND link IN (?,?) "
        f"AND COALESCE(is_read,0)=0 AND title IN (?,?,?) AND target_user IN ({ph})",
        (_pr_link(pr["id"]), _sign_link(pr["id"])) + _SIGN_PROMPTS + tuple(users))


def _pr_link(pr_id):
    return f"/procurement/pr/{pr_id}"


def _sign_link(pr_id):
    """A sign prompt's link: the detail page opened at the signature panel."""
    return _pr_link(pr_id) + "?sign=1"


def _requester_people(conn, pr):
    """Who hears 'your request' news: the requester when that is a real active
    account. A request raised by the maintenance bridge has a system requester
    ('auto-reorder'), so its news goes to the linked ticket's requester and
    assignee — the people waiting on the part. Only when there is no such person
    (a spare-stock sweep, or the ticket's people left) does it go to the
    maintenance managers and storekeepers, so it never reaches nobody."""
    who = _pr_field(pr, "requester")
    active = "is_active=1 AND COALESCE(account_status,'active')='active'"
    if who and conn.execute(f"SELECT 1 FROM users WHERE username=? AND {active}",
                            (who,)).fetchone():
        return {who}
    if _pr_field(pr, "source_module") != "maintenance" and who != "auto-reorder":
        return {who} if who else set()
    out = set()
    ref = str(_pr_field(pr, "source_ref") or "")
    if ref.startswith("ticket:") and ref[7:].isdigit():
        from app.maintenance.services import _requester_usernames, _usernames_for
        t = conn.execute("SELECT assigned_to FROM mnt_tickets WHERE id=?",
                         (int(ref[7:]),)).fetchone()
        out |= set(_requester_usernames(conn, int(ref[7:])))
        out |= set(_usernames_for(conn, [t["assigned_to"]] if t else []))
    return out or {r["username"] for r in conn.execute(
        f"SELECT username FROM users WHERE {active} "
        "AND role IN ('maintenance_manager','storekeeper')").fetchall()}


def _other_side(conn, user):
    """Purchasing and Finance correct each other's documents: whoever did not act."""
    return set(_perm_holders(conn, "proc_purchasing" if user_has_permission(
        dict(user or {}), "proc_pay") else "proc_pay"))


# --------------------------------------------------------------------------
# authority
# --------------------------------------------------------------------------
def active_delegator_roles(username):
    """Roles the given user has been delegated (active window) by others."""
    if not username:
        return set()
    conn = get_db()
    try:
        today = _today()
        rows = conn.execute(
            """SELECT d.from_user, u.role FROM proc_delegations d
               JOIN users u ON u.username = d.from_user
               WHERE d.to_user=? AND d.is_active=1
                 AND (d.from_date IS NULL OR d.from_date<=?)
                 AND (d.to_date IS NULL OR d.to_date>=?)""",
            (username, today, today)).fetchall()
        return {r["role"] for r in rows if r["role"]}
    finally:
        conn.close()


def can_act(user, stage, _deleg=None, _roles=None):
    """May this user approve/reject the given ladder stage? True for the stage's
    own roles, for super_admin (any rung, audited), or for anyone actively
    delegated a qualifying role by another user. proc_admin gets no bypass. Pass `_deleg` (a prefetched set from
    active_delegator_roles) and `_roles` (a prefetched stage_roles_map) when
    checking many stages in a loop so those lookups run one query in total
    instead of one per stage."""
    if not user:
        return False
    if (user.get("account_status") or "active") != "active":
        return False
    role = user.get("role")
    # super_admin holds every authority and may sign ANY rung in place of its
    # holder (owner's decision, 2026-11-23); each such signature is audited as
    # "in place of". proc_admin gets NO bypass: a purchasing user holding
    # proc_admin once signed a Warehouse Manager rung through it.
    if role == "super_admin":
        return True
    if not (user_has_permission(user, "proc_approve") or user_has_permission(user, "proc_admin")):
        return False
    if _roles is None:
        _roles = stage_roles_map()
    # DOAM §3.2 / Table 4: being MAPPED to a rung is not the same as holding the
    # authority that rung commits. A role signs here only if it carries at least
    # the rung's level, which is what stops an admin stage override (or a role
    # invented in Admin -> Roles with proc_approve) from buying L1 authority with
    # a role name. Filtering `allowed` covers the delegated path in the same
    # line: a delegation conveys the DELEGATED role's authority, which is what a
    # delegation is, and it is dated, revocable and audited — unlike the ambient
    # membership this closes.
    allowed = {r for r in _roles.get(stage, ()) if C.holds_authority(r, stage)}
    if role in allowed:
        return True
    if _deleg is None:
        _deleg = active_delegator_roles(user.get("username"))
    return bool(allowed & _deleg)


# --------------------------------------------------------------------------
# Segregation-of-duties escalation: WHO signs a rung whose only eligible
# signer is the originator. Nothing here changes WHICH rungs exist, their
# order or any gate.
# --------------------------------------------------------------------------
def escalation_map(conn=None):
    """{role_key: superior_role} as CONFIGURED. proc_escalations is authoritative:
    a role with no row (or a blank superior) has nobody above it. Only a database
    that predates the table falls back to constants.DEFAULT_ESCALATION, so an
    owner who deliberately blanked a superior is never second-guessed."""
    own = conn is None
    if own:
        conn = get_db()
    try:
        rows = conn.execute("SELECT role_key, superior_role FROM proc_escalations").fetchall()
    except Exception:
        # MANDATORY rollback: PostgreSQL aborts the whole transaction on a failed
        # statement, and this runs on submit_pr's shared connection — without it a
        # pre-migration database would fail every later write of the submit too.
        try:
            conn.rollback()
        except Exception:
            pass
        return dict(C.DEFAULT_ESCALATION)     # pre-migration database
    finally:
        if own:
            conn.close()
    return {r["role_key"]: (r["superior_role"] or "").strip() for r in rows}


def _sole_signers(holders, requester, skip=None):
    """Usernames who are the ONLY person able to sign some OTHER rung of the same
    ladder (`holders` = {stage: eligible usernames}).

    An escalation must not land on one of them: they would sign the escalated
    rung and the dual-role rule would then refuse them their own, which just
    moves the same deadlock one rung down instead of clearing it."""
    out = set()
    for stage, people in (holders or {}).items():
        if stage == skip:
            continue
        free = set(people) - {requester}
        if len(free) == 1:
            out |= free
    return out


def can_sign_role(role_key, stage=None):
    """Can a holder of this role sign an approval rung AT ALL? An escalation that
    lands on a role without proc_approve produces a rung whose "new signer" is
    refused ("forbidden") by can_act — a silent permanent deadlock, exactly what
    this feature exists to prevent — so such a role is never a candidate. Mirrors
    can_act's own predicate.

    With `stage` given it mirrors the WHOLE predicate, authority level included:
    an escalation chain an admin pointed at a junior role must not stamp that
    role onto an L1 rung, and the climb walks past it to somebody who really can
    commit that money rather than parking on a signature can_act would refuse.
    Called without a stage (the settings dropdown) it answers the permission
    half only, which is the question that screen asks."""
    if not (has_permission(role_key, "proc_approve")
            or has_permission(role_key, "proc_admin")):
        return False
    return stage is None or C.holds_authority(role_key, stage)


def resolve_escalation(conn, stage, requester, _roles=None, _chain=None,
                       _holders=None, _busy=()):
    """Decide who signs `stage` on a request raised by `requester`.

    Returns (roles, reason):
      (None, "")             nothing changes — either somebody OTHER than the
                             requester can already sign this stage, or nobody at
                             all is eligible for it (an unstaffed stage: it
                             waits, and ladder_signer_health() reports it);
      ({roles}, "escalated") nobody who normally signs the stage may sign it on
                             THIS request (they are the requester, or `_busy` — they
                             already signed another rung and the dual-role rule
                             refuses them), so the rung climbs one or more levels up;
      (set(), "no_superior") same, and the climb ran out — nobody can sign this rung.

    The climb never resolves to the requester at any depth, and a cycle an admin
    configured (A -> B -> A) is broken by the visited set and the depth bound.

    `_holders` ({stage: eligible usernames} for the whole ladder) and `_busy`
    (people who already signed a rung of this request) keep the climb off anyone
    the DUAL-ROLE rule would then refuse — a candidate is only accepted if it has
    an eligible person who is neither the requester nor spoken for elsewhere on
    the same ladder. Without that, warehouse_manager -> factory_manager hands the
    warehouse rung to the sole factory manager, who is then refused his own rung
    ("dual_role") and the request is stuck exactly as before.
    """
    roles = set((_roles if _roles is not None else stage_roles_map(conn)).get(stage) or ())
    if not roles:
        return None, ""
    people = (_holders or {}).get(stage)
    if people is None:
        people = stage_signers(conn, stage, roles)
    if not people:
        return None, ""                       # nobody eligible at all: unchanged
    if people - {requester} - set(_busy):
        return None, ""                       # a colleague can sign: unchanged
    # Nobody who normally signs this rung is allowed to: they are the originator,
    # or they already signed another rung of THIS request and the dual-role rule
    # will refuse them. `_busy` also includes sole signers committed to earlier
    # rungs on submit, so later rungs cannot rely on their second signature.
    busy = set(_busy) | _sole_signers(_holders, requester, skip=stage)
    chain = escalation_map(conn) if _chain is None else _chain
    seen, level = set(roles), set(roles)
    for _ in range(C.ESCALATION_MAX_DEPTH):
        nxt = {chain.get(r) or "" for r in level} - {""} - seen
        if not nxt:
            break
        # Role half (holds the rung's authority level — admin roles get no
        # shortcut, can_act would refuse them) here; the per-person half
        # (active, proc_approve incl. extra_perms) is role_holders'.
        found = {r for r in nxt
                 if C.holds_authority(r, stage)
                 and role_holders(conn, {r}) - {requester} - busy}
        if found:
            return found, "escalated"
        seen |= nxt
        level = nxt
    return set(), "no_superior"


def _csv_set(value):
    return {x.strip() for x in str(value or "").split(",") if x.strip()}


def step_roles(step, _roles=None):
    """Effective signing roles for ONE ladder step: the escalated superior role(s)
    when the rung was escalated, else the stage's configured roles. A step whose
    esc_role is the empty string (the climb found nobody) keeps the stage's own
    roles, so a holder of those roles (or a delegate) can still sign it."""
    esc = _csv_set(_pr_field(step, "esc_role"))
    if esc:
        return esc
    stage = _pr_field(step, "stage")
    return set((_roles if _roles is not None else stage_roles_map()).get(stage) or ())


def can_act_step(user, step, _deleg=None, _roles=None, _ic_from=None):
    """can_act for a CONCRETE ladder step — identical to can_act except that an
    escalated rung is signed by the superior role instead of the stage's own."""
    stage = _pr_field(step, "stage")
    if stage == C.ITEM_CONTROL_STAGE:        # signed by assignment, not by role
        from app.approvals import item_control as IC
        return IC.can_sign(user, step, _deleg=_deleg, _ic_from=_ic_from)
    esc = _csv_set(_pr_field(step, "esc_role"))
    if not esc:
        return can_act(user, stage, _deleg=_deleg, _roles=_roles)
    roles = dict(_roles if _roles is not None else stage_roles_map())
    roles[stage] = esc
    return can_act(user, stage, _deleg=_deleg, _roles=roles)


def money_view(user, pr=None, steps=None, _deleg=None, _roles=None):
    """Return "full", "own" or "" for this request's money.

    Purchasing, finance and admins see all money. Approvers on this request's
    ladder see money as personal signers or eligible current approvers. Requesters see prices,
    quotes and their PO, but no invoices, payments, debit notes or match figures.
    With no request, only privileged viewers qualify for cross-request money.
    """
    if not user or (_pr_field(user, "account_status") or "active") != "active":
        return ""
    user = dict(user)
    if user.get("role") in C.NO_PRICE_ROLES:
        return ""
    if user.get("role") == "super_admin" or any(
            user_has_permission(user, perm) for perm in C.MONEY_PERMS):
        return "full"
    if pr is None:
        return ""
    if steps is None:
        conn = get_db()
        try:
            steps = conn.execute("SELECT * FROM pr_steps WHERE pr_id=?",
                                 (_pr_field(pr, "id"),)).fetchall()
        finally:
            conn.close()
    username = user.get("username")
    # The Item control rung is signed by ASSIGNMENT, without proc_approve
    # (item_control.can_sign), so its controller counts as a signer of THIS
    # request here too — they saw no prices at all (owner, 2026-12-02).
    may_approve = user_has_permission(user, "proc_approve")
    signs = [s for s in steps
             if may_approve or _pr_field(s, "stage") == C.ITEM_CONTROL_STAGE]
    if signs:
        if _roles is None:
            _roles = stage_roles_map()
        if _deleg is None:
            _deleg = active_delegator_roles(username)
        me = str(username or "").lower()
        if any(_pr_field(step, "approver_user") == username
               # the controller assigned to this request's Item control rung keeps
               # seeing its prices once Purchasing enters them, whoever signed it
               or (_pr_field(step, "stage") == C.ITEM_CONTROL_STAGE and me
                   and str(_pr_field(step, "assignee") or "").lower() == me)
               or (_pr_field(step, "status") == "pending"
                   and _pr_field(step, "seq") == _pr_field(pr, "current_seq")
                   and _pr_field(pr, "status") == "pending"
                   and can_act_step(user, step, _deleg=_deleg, _roles=_roles))
               for step in signs):
            return "full"
    if _pr_field(pr, "requester") == username:
        return "own"
    return ""


def money_views(user, prs):
    """Request money levels, with one batched steps/roles/delegation lookup."""
    prs = list(prs)
    ids = list(dict.fromkeys(_pr_field(pr, "id") for pr in prs))
    if money_view(user) == "full":
        return {pid: "full" for pid in ids}
    if not ids:
        return {}
    conn = get_db()
    try:
        ph = ",".join("?" for _ in ids)
        steps = conn.execute(f"SELECT * FROM pr_steps WHERE pr_id IN ({ph})",
                             tuple(ids)).fetchall()
        roles = stage_roles_map(conn)
    finally:
        conn.close()
    deleg = active_delegator_roles(_pr_field(user, "username"))
    by_pr = {}
    for step in steps:
        by_pr.setdefault(_pr_field(step, "pr_id"), []).append(step)
    return {_pr_field(pr, "id"): money_view(
        user, pr, by_pr.get(_pr_field(pr, "id"), []), _deleg=deleg, _roles=roles)
        for pr in prs}


def _esc_columns(conn, stage, requester, _roles, _chain, _holders=None, _busy=()):
    """(esc_role, esc_from, reason) to store on a new pr_steps row for `stage`."""
    found, why = resolve_escalation(conn, stage, requester, _roles=_roles, _chain=_chain,
                                    _holders=_holders, _busy=_busy)
    if not why:
        return None, None, ""
    origin = ",".join(sorted((_roles or {}).get(stage) or ()))
    return ",".join(sorted(found)), origin, why


def _user_sig(username):
    """Return (sig_png, sig_name) for a user, or (None, None)."""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT sig_png, sig_name, full_name FROM users WHERE username=?",
            (username,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None, None
    return row["sig_png"], (row["sig_name"] or row["full_name"] or username)


# --------------------------------------------------------------------------
# reads
# --------------------------------------------------------------------------
def _amount(item):
    """Line total: prefer est_cost, else qty * unit_price."""
    est = item.get("est_cost")
    if est not in (None, "", 0, "0") or item.get("disc_amount"):   # a 100% discount nets to 0
        try:
            return float(est)
        except (TypeError, ValueError):
            pass
    try:
        return float(item.get("qty") or 0) * float(item.get("unit_price") or 0)
    except (TypeError, ValueError):
        return 0.0


# --- discounts (owner's request, 2026-11-24) --------------------------------
# ONE calculation, used by the pricing gate, quotations and every reader:
#   line gross = qty x unit price -> minus the line discount = line net (est_cost)
#   -> their sum -> minus the request discount = NET (pr_requests.total)
#   -> VAT on the NET -> grand.
DISC_TYPES = ("pct", "val")


def disc_off(base, kind, value):
    """(money off `base`, the value as it applies). 'pct' is clamped to 0..100,
    'val' (an amount off the whole base, not per unit) to 0..base. Anything else,
    blank or non-positive is no discount."""
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        v = 0.0
    base = max(float(base or 0), 0.0)
    if kind not in DISC_TYPES or not math.isfinite(v) or v <= 0:
        return 0.0, 0.0
    if kind == "pct":
        v = min(v, 100.0)
        return round(base * v / 100.0, 2), v
    v = min(v, base)
    return round(v, 2), v


def price_breakdown(lines, hdr_type=None, hdr_value=None, tax_rate=0):
    """The whole money ladder of a request (or a quotation) from its lines.

    `lines` = dicts with qty, unit_price, disc_type, disc_value. Returns
    {"lines": [{gross, disc, net, disc_value}], gross, line_discount, after_lines,
     header_discount, header_value, discount_total, net, tax_rate, tax, grand}."""
    out, gross, ldisc = [], 0.0, 0.0
    for ln in lines:
        g = round(float(ln.get("qty") or 0) * float(ln.get("unit_price") or 0), 2)
        d, v = disc_off(g, ln.get("disc_type"), ln.get("disc_value"))
        out.append({"gross": g, "disc": d, "net": round(g - d, 2), "disc_value": v})
        gross += g
        ldisc += d
    after = round(sum(x["net"] for x in out), 2)
    hd, hv = disc_off(after, hdr_type, hdr_value)
    net = round(after - hd, 2)
    rate = float(tax_rate or 0)
    tax = round(net * rate / 100.0, 2)
    return {"lines": out, "gross": round(gross, 2), "line_discount": round(ldisc, 2),
            "after_lines": after, "header_discount": hd, "header_value": hv,
            "discount_total": round(ldisc + hd, 2), "net": net, "tax_rate": rate,
            "tax": tax, "grand": round(net + tax, 2)}


def net_unit_price(row):
    """What one unit of a request line really costs: pr_items.net_price (after
    its own and its share of the request discount), else the list unit price."""
    try:
        v = row["net_price"]
    except (KeyError, IndexError, TypeError):
        v = None
    if v is None:
        try:
            v = row["unit_price"]
        except (KeyError, IndexError, TypeError):
            v = 0
    return float(v or 0)


def _reprice(conn, pr_id):
    """Apply the stored discounts to a request's lines and total.

    Returns the new NET total when any discount is set; None when none is, after
    clearing any stale figures, so the caller's own (pre-discount) arithmetic
    stands byte-for-byte as it always did."""
    pr = conn.execute("SELECT disc_type, disc_value, disc_amount, line_disc, tax_rate "
                      "FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    items = conn.execute("SELECT id, qty, unit_price, disc_type, disc_value, disc_amount, "
                         "net_price FROM pr_items WHERE pr_id=? ORDER BY seq, id",
                         (pr_id,)).fetchall()
    if not pr:
        return None
    lines = [dict(i) for i in items]
    b = price_breakdown(lines, pr["disc_type"], pr["disc_value"], pr["tax_rate"])
    if not b["discount_total"]:
        if float(pr["disc_amount"] or 0) or float(pr["line_disc"] or 0):
            conn.execute("UPDATE pr_requests SET disc_amount=NULL, line_disc=NULL "
                         "WHERE id=?", (pr_id,))
        for it in items:
            if float(it["disc_amount"] or 0) or it["net_price"] is not None:
                conn.execute("UPDATE pr_items SET disc_amount=NULL, net_price=NULL "
                             "WHERE id=?", (it["id"],))
        return None
    # The request discount reaches every line in proportion to its net, so a
    # received unit, a split PO and a debit note are all valued at what it costs.
    factor = b["net"] / b["after_lines"] if b["after_lines"] else 1.0
    for it, x in zip(items, b["lines"]):
        qty = float(it["qty"] or 0)
        np_ = (x["net"] * factor / qty) if qty else None
        # disc_value stays as entered: a value clamped to a shrunk base today
        # must come back whole when the quantity does.
        conn.execute("UPDATE pr_items SET est_cost=?, disc_amount=?, net_price=? WHERE id=?",
                     (x["net"], x["disc"] or None, np_, it["id"]))
    conn.execute("UPDATE pr_requests SET total=?, disc_amount=?, line_disc=? "
                 "WHERE id=?", (b["net"], b["header_discount"] or None,
                                b["line_discount"] or None, pr_id))

    return b["net"]



# --- purchase history on a request line (Procurement & Warehouse spec §1) ----
# Committed = the same status set budget_status() counts as spend. A draft or a
# rejected request is not an order and must not become somebody's "last order".
_HISTORY_STATUSES = ("approved", "po_issued", "in_transit", "partially_received", "received", "closed")
# Still owed by a supplier: ordered, not yet fully received.
_PENDING_STATUSES = ("po_issued", "in_transit", "partially_received")
_DEMAND_WINDOW_DAYS = 365


def _line_key(row):
    """What makes two lines the same part.

    item_id when the line was picked from the catalogue, otherwise the typed
    code folded to lower case -- the catalogue's own UNIQUE is case-sensitive
    and the store's sheet has imported the same code in two cases before.
    """
    def g(k):
        try:
            return row.get(k) if isinstance(row, dict) else row[k]
        except (KeyError, IndexError):
            return None
    iid = g("item_id")
    if iid:
        return ("id", int(iid))
    code = (g("item") or "").strip().lower()
    return ("code", code) if code else None


def attach_item_history(conn, pr_id, items):
    """Fill the purchase-history figures on each line of a request, in place.

    last_order_qty, last_order_date and last_order_price are columns that have
    existed since the first release, are PRINTED on the RFQ PDF, and that no
    code has ever written -- so those three columns on that PDF have always come
    out blank. They are computed here at read time rather than stored, because a
    stored copy is wrong the moment the next order for the same part lands.

    Also fills, for the warehouse rung:
        pending_qty   still owed on orders already placed
        eta           when the earliest of those is due, from the chosen quote's
                      lead time
        stock_days    how long current_stock lasts at the last year's demand

    stock_days is None, not 0, when the part has no demand history: a part
    ordered for the first time has unknown coverage, and printing "0 days" next
    to it would read as "out of stock" on every new part the plant ever buys.
    """
    keys = {}
    for it in items:
        k = _line_key(it)
        # setdefault, not assignment: these are real columns now, and a value
        # the warehouse saved must survive this function.
        it.setdefault("pending_qty", None)
        it.setdefault("eta", None)
        it.setdefault("stock_days", None)
        it.setdefault("last_stock", None)
        it.setdefault("lead_time_days", None)
        if k:
            keys.setdefault(k, []).append(it)
    if not keys:
        return items

    ids = [v for (kind, v) in keys if kind == "id"]
    codes = [v for (kind, v) in keys if kind == "code"]
    where, args = [], []
    if ids:
        where.append("i.item_id IN (%s)" % ",".join("?" * len(ids)))
        args += ids
    if codes:
        where.append("LOWER(COALESCE(i.item,'')) IN (%s)" % ",".join("?" * len(codes)))
        args += codes
    if not where:
        return items
    scope = "(" + " OR ".join(where) + ")"

    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=_DEMAND_WINDOW_DAYS)).strftime("%Y-%m-%d")

    rows = conn.execute(
        "SELECT i.item_id, LOWER(COALESCE(i.item,'')) item, i.qty, i.received_qty, "
        "       COALESCE(i.net_price, i.unit_price) AS unit_price, r.status, r.po_sent_at, "
        "       COALESCE(r.request_date, r.created_at) ordered_on "
        "FROM pr_items i JOIN pr_requests r ON r.id = i.pr_id "
        "WHERE r.is_active=1 AND i.pr_id <> ? AND " + scope +
        " AND r.status IN (%s) ORDER BY ordered_on" % ",".join("?" * len(_HISTORY_STATUSES)),
        [pr_id] + args + list(_HISTORY_STATUSES)).fetchall()

    last, demand, pending, first_po = {}, {}, {}, {}
    for r in rows:
        k = _line_key(r)
        if not k:
            continue
        last[k] = r                                   # ORDER BY date, so the last wins
        if (r["ordered_on"] or "") >= cutoff:
            demand[k] = demand.get(k, 0.0) + float(r["qty"] or 0)
        if r["status"] in _PENDING_STATUSES:
            owed = float(r["qty"] or 0) - float(r["received_qty"] or 0)
            if owed > 0:
                pending[k] = pending.get(k, 0.0) + owed
                if k not in first_po and r["po_sent_at"]:
                    first_po[k] = r["po_sent_at"]

    # The description the WAREHOUSE maintains, not the one the requester typed.
    # DOAM aside, this is what an RFQ must quote: the requester describes a need,
    # the item master describes the part, and a vendor prices the part.
    master = {}
    if ids:
        for r in conn.execute(
                "SELECT id, code, name FROM proc_items WHERE id IN (%s)"
                % ",".join("?" * len(ids)), ids).fetchall():
            master[("id", int(r["id"]))] = (r["code"], r["name"])

    # Spec §2 — the supplier on a purchase line, linked to the vendor master.
    # pr_items.vendor is free text, so a line could name a supplier that is not
    # on the master at all and nothing said so: vendor scoring, the approved-
    # supplier check and the three-way match all key on the id. Resolved on read
    # rather than migrated, so an existing line links the moment its supplier is
    # added to the master. vendor_known=False is the buyer's cue, not an error.
    names = {(it.get("vendor") or "").strip().lower() for it in items}
    names.discard("")
    vendors = {}
    if names:
        try:
            for r in conn.execute(
                    "SELECT id, name FROM proc_vendors WHERE LOWER(name) IN (%s)"
                    % ",".join("?" * len(names)), list(names)).fetchall():
                vendors[(r["name"] or "").strip().lower()] = r["id"]
        except Exception:
            conn.rollback()
    for it in items:
        v = (it.get("vendor") or "").strip().lower()
        it["vendor_id"] = vendors.get(v)
        it["vendor_known"] = bool(v) and v in vendors

    for k, lines in keys.items():
        prev = last.get(k)
        mc, mn = master.get(k, (None, None))
        rate = demand.get(k, 0.0) / _DEMAND_WINDOW_DAYS
        eta = _eta_from(conn, k, first_po[k]) if k in first_po else None
        for it in lines:
            # A figure Purchasing typed on the line WINS over the computed one
            # (spec §2). The history is a convenience, not an authority: the
            # buyer may know the last price was negotiated, or carried freight,
            # or came from a supplier the plant has since dropped. Filling only
            # the empty fields is what makes that edit stick instead of being
            # silently overwritten on the next page load.
            if prev is not None:
                # `is None`, not falsiness: a stored 0 is the buyer stating that
                # the part cost nothing last time (a free replacement, a warranty
                # swap), and `not 0` is True — which would have thrown that away
                # and put the computed figure back on every page load.
                if it.get("last_order_qty") is None:
                    it["last_order_qty"] = float(prev["qty"] or 0)
                if not it.get("last_order_date"):
                    it["last_order_date"] = (prev["ordered_on"] or "")[:10]
                if it.get("last_order_price") is None:
                    it["last_order_price"] = float(prev["unit_price"] or 0) or None
            # Same rule as the figures above: what the STORE saved on the line
            # wins, and an empty column falls back to what the history computes.
            # `is None` and not falsiness — a saved 0 is the store telling you
            # the shelf is empty, which is a different statement from silence.
            # Filled only when earlier orders are really still owed; with no
            # such history the field stays EMPTY for the store to type in -- a
            # computed 0 read as "we checked and nothing is coming".
            if it.get("pending_qty") in (None, "") and pending.get(k, 0.0) > 0:
                it["pending_qty"] = round(pending[k], 3)
            if not it.get("eta"):
                it["eta"] = eta
            it["master_code"] = mc
            it["master_description"] = mn
            if it.get("stock_days") is None and rate > 0:
                it["stock_days"] = int(float(it.get("current_stock") or 0) / rate)
    return items


def _eta_from(conn, key, po_sent_at):
    """Due date of an order already placed: the chosen quote's lead time added to
    the day the PO went out. No chosen quote with a lead time means no promise
    was made, so there is no ETA to show -- better blank than invented."""
    kind, val = key
    sql = ("SELECT q.lead_time_days d FROM pr_quotes q "
           "JOIN pr_items i ON i.pr_id = q.pr_id "
           "WHERE q.is_chosen=1 AND q.lead_time_days IS NOT NULL AND " +
           ("i.item_id=?" if kind == "id" else "LOWER(COALESCE(i.item,''))=?") +
           " ORDER BY q.id DESC LIMIT 1")
    try:
        row = conn.execute(sql, (val,)).fetchone()
    except Exception:
        return None
    if not row or not row["d"]:
        return None
    try:
        base = datetime.strptime((po_sent_at or "")[:10], "%Y-%m-%d")
    except (ValueError, TypeError):
        return None
    return (base + timedelta(days=float(row["d"]))).strftime("%Y-%m-%d")


def get_pr(pr_id):
    """Return the full PR bundle: header, items, steps, events, attachments meta."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return None
        items = conn.execute(
            "SELECT * FROM pr_items WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()
        steps = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()
        events = conn.execute(
            "SELECT * FROM pr_events WHERE pr_id=? ORDER BY id DESC", (pr_id,)).fetchall()
        atts = conn.execute(
            "SELECT id, filename, content_type, size, uploaded_by, created_at "
            "FROM pr_attachments WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()
        _qcols = ("id, pr_id, vendor, amount, currency, lead_time_days, warranty, "
                  "filename, is_chosen, notes, created_at, " + _Q_HAS_FILE + " AS has_file")
        # Newest columns first, falling back for a database predating them. The
        # request page is the hottest read in the module; it must never depend
        # on a migration having landed.
        for _extra in (", rfq_id, payment_terms, vat_applies, vat_rate, disc_type, "
                       "disc_value, disc_amount, fx_rate",
                       ", rfq_id, payment_terms, vat_applies, vat_rate, disc_type, "
                       "disc_value, disc_amount",
                       ", rfq_id, payment_terms, vat_applies, vat_rate", ", rfq_id", ""):
            try:
                quotes = conn.execute(
                    "SELECT " + _qcols + _extra + " FROM pr_quotes WHERE pr_id=?",
                    (pr_id,)).fetchall()
                break
            except Exception:
                conn.rollback()
        quotes = [dict(r) for r in quotes]
        _attach_quote_lines(conn, quotes, items)
        for q in quotes:
            q["after_vat"] = quote_after_vat(q)
            _quote_fx_fields(q)
        # Cheapest real cost first: on the EGP equivalent when the quotes mix
        # currencies (a foreign one with no rate last), else on after-VAT as ever.
        _mixed = len({q["currency"] for q in quotes}) > 1
        quotes.sort(key=lambda q: (q["after_vat_egp"] is None, q["after_vat_egp"] or 0)
                    if _mixed else (False, q["after_vat"]))
        rfqs = rfqs_for(conn, pr_id)
        money = {}
        for table, cols in (
            ("pr_invoices", "id, pr_id, invoice_no, invoice_date, amount, tax, currency, status, filename, notes, created_by, created_at"),
            ("pr_payments", "id, pr_id, invoice_id, amount, currency, method, reference, paid_at, notes, created_at")):
            try:
                money[table] = conn.execute("SELECT " + cols + ", reversal_of FROM " + table
                                            + " WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()
            except Exception:
                conn.rollback()
                money[table] = conn.execute("SELECT " + cols + " FROM " + table
                                            + " WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()
        invoices, payments = money["pr_invoices"], money["pr_payments"]
        try:
            sig_evs = conn.execute(
                "SELECT seq, stage, code FROM pr_sign_events WHERE pr_id=? ORDER BY id",
                (pr_id,)).fetchall()
        except Exception:
            sig_evs = []
        try:
            grns = [dict(r) for r in conn.execute(
                "SELECT * FROM pr_grn WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()]
            import json
            for g in grns:
                try:
                    vs = [l.get("vendor") for l in json.loads(g.get("lines_json") or "[]")]
                except Exception:
                    vs = []
                seen = {}
                for v in vs:
                    if v:
                        seen.setdefault(C.vendor_key(v), v)   # "Nile" and "NILE" are one supplier
                g["vendors"] = ", ".join(seen.values())
            quarantine = [dict(r) for r in conn.execute(
                "SELECT * FROM pr_grn_quarantine WHERE pr_id=? ORDER BY id",
                (pr_id,)).fetchall()]
        except Exception:
            grns, quarantine = [], []    # database predating the GRN tables
        pos = _pos_for(conn, pr)     # one per vendor; falls back to pr.po_no
        returns_ok = True
        try:
            returns = [dict(r) for r in conn.execute(
                "SELECT * FROM pr_returns WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()]
        except Exception as exc:
            # Empty is NOT the same answer as unreadable: the payable ceiling is
            # derived from this list, so swallowing the failure quietly removed
            # the cap instead of reporting it. three_way_match reads the flag.
            log.warning("pr_returns unavailable for PR %s: %s", pr_id, exc)
            returns, returns_ok = [], False
        # Inside the try on purpose: this reads pr_items/pr_quotes and the
        # `finally` below closes the connection. Doing it after the return
        # statement cost a second connection, which on Render is 333ms.
        item_ds = attach_item_history(conn, pr_id, [dict(r) for r in items])
        # A line raised with the item box blank stores NULL (or, from an old
        # form, the text "None"): its description IS its name. Fixed once here
        # so the page, the PDFs and the e-mails never print "None".
        for _it in item_ds:
            if not _it.get("item") or str(_it.get("item")).strip() in ("None", "null"):
                _it["item"] = _it.get("description") or ""
    finally:
        conn.close()
    pr_d = dict(pr)
    # latest verification code per (seq, stage) — printed on the PDF signature grid
    codes = {(e["seq"], e["stage"]): e["code"] for e in sig_evs}
    step_ds = []
    for r in steps:
        s = dict(r)
        s["verify_code"] = codes.get((s.get("seq"), s.get("stage")))
        # DOAM Table 5 letter for this rung, normalised so the page and the PDF
        # never have to cope with a NULL from a row written pre-migration.
        s["action"] = step_action_of(s)
        s["action_code"] = C.STEP_ACTION_CODE[s["action"]]
        s["action_label"] = "%s (%s)" % (C.STEP_ACTION_LABELS[s["action"]],
                                         s["action_code"])
        # aging only meaningful for the current pending step
        if s.get("status") == "pending" and s.get("seq") == pr_d.get("current_seq") \
           and pr_d.get("status") == "pending":
            hrs = _age_hours(s.get("activated_at") or pr_d.get("submitted_at"))
            if hrs is not None:
                s["age_hours"] = round(hrs, 1)
                s["overdue"] = hrs > C.SLA_HOURS_PER_STAGE
                s["due_soon"] = (not s["overdue"]) and hrs > C.SLA_WARN_HOURS
        step_ds.append(s)
    # DOAM Table 4 L2 — the verdict, from the rows already in hand. The request
    # page needs it to decide whether the split is WHY a director is missing;
    # computing it here costs nothing, where l2_domain_of() would open a second
    # connection and re-query the same two tables on every view.
    return {"pr": pr_d, "items": item_ds, "steps": step_ds,
            "l2_domain": C.l2_domain(pr_d.get("department"), pr_d.get("source_module"),
                                     any(_pr_field(r, "spare_id") for r in items)),
            "events": [dict(r) for r in events], "attachments": [dict(r) for r in atts],
            "quotes": quotes, "rfqs": rfqs,
            "invoices": [dict(r) for r in invoices], "payments": [dict(r) for r in payments],
            "grns": grns, "quarantine": quarantine, "returns": returns,
            "returns_ok": returns_ok, "pos": pos}



# A warehouse-correction note carrying money. Matched after ": " or "; " rather
# than by splitting on the first ": ", because item names contain colons
# ("Needle: DBx1").
_PRICE_NOTE = re.compile(r"(?<=: |; )last order price [^;|]*(?:; )?")


def _no_price(part):
    """One 'item: note; note' correction line without its last-order price,
    or '' when the price was the only thing corrected on that line."""
    part = _PRICE_NOTE.sub("", part).rstrip("; ")
    return "" if part.endswith(":") else part


def _sent_back_parts(e):
    """(from, to, reason) of a 'sent_back' / 'rejected' event; stage keys where the
    label is still known (a reject lands on the requester's desk), else the label."""
    # labels since renamed: rows written under them are still on file
    by_label = {"Purchasing": "purchasing", "Factory Manager": "factory_manager",
                "Finance": "finance", "Managing Director": "ceo"}
    by_label.update({stage_label(k): k for k in C.STAGE_LABELS})
    detail = e.get("detail") or ""
    if e.get("action") == "rejected":
        frm, _, reason = detail.partition(" rejected: ")
        return by_label.get(frm, frm), "requester", reason
    head, _, reason = detail.partition(" — ")
    frm, _, to = head[len("Sent back from "):].partition(" to ")
    return by_label.get(frm, frm), by_label.get(to, to), reason.rsplit(" | withdrawn: ", 1)[0]


def sendback_history(events, pr, steps, reasons, show_money):
    """Every time this request went back, oldest first, for the arcs over the
    approval ladder: who sent it, from / to, why, when. "from_i" / "to_i" are the
    dots on today's ladder (0 = the requester), None when that rung is no longer
    on it. "live": it is still back there. An older reason may quote a price, so
    a reader without prices gets it only while live, as the page banner does."""
    out = []
    for e in reversed(events or []):          # get_pr() returns them newest first
        if e.get("action") not in ("sent_back", "rejected"):
            continue
        frm, to, reason = _sent_back_parts(e)
        at = [i for i, s in enumerate(steps or [], 1) if s["stage"] == frm]
        from_i = at[-1] if at else None
        back = [i for i, s in enumerate(steps or [], 1) if s["stage"] == to and i < (from_i or 0)]
        to_i = 0 if to == "requester" else (back[-1] if back else None)
        out.append({"n": len(out) + 1, "frm": frm, "to": to, "reason": reason,
                    "actor": e.get("actor"), "at": local(e.get("created_at"), 16),
                    "from_i": from_i, "to_i": to_i if from_i else None, "live": False})
    if out:
        last = out[-1]
        last["live"] = (pr["status"] == "rejected" if last["to"] == "requester"
                        else bool((reasons or {}).get("sent_back")))
        # CFO -> Purchasing -> store, and the store has signed: it waits at
        # Purchasing again for the CFO's reason, not the newest one.
        sc = None if last["live"] else _sb_scope(pr, steps)
        if sc and (pr["current_seq"] or 0) <= int(sc.get("to_seq") or 0):
            for r in reversed(out):
                if r["frm"] == sc["from_stage"]:
                    r["live"] = True
                    break
        for r in out:
            if not (show_money or r["live"]):
                r["reason"] = ""
    return out


def pr_reasons(events, pr, show_money, steps=None):
    """The reasons the request page must keep showing although only the super
    admin sees the audit trail they live in (owner, 2026-11-29): the latest
    send-back while the request is pending (send_back wipes the step comment, so
    the 'sent_back' row is the only copy), and every warehouse correction.
    `events` newest first, as get_pr() returns them. A last-order price is
    dropped from a correction unless the reader may see prices (`show_money`)."""
    back, wh, since_submit, again = None, [], True, None
    for e in events or []:
        act, detail = e.get("action"), e.get("detail") or ""
        if act == "submitted":
            since_submit = False      # an older send-back belongs to a past round
        elif (act == "sent_back" and since_submit and back is None
              and (pr or {}).get("status") == "pending"):
            frm, to, why = _sent_back_parts(e)
            back = {"frm": frm, "to": to, "reason": why,
                    "actor": e.get("actor"), "at": local(e.get("created_at"), 16)}
        elif (act == "signatures_recollected" and since_submit and again is None
              and (pr or {}).get("status") == "pending"):
            # The why, without the withdrawn usernames; amounts only to priced readers.
            why = detail.split(", so these signatures")[0].split(". Signatures already")[0]
            if not show_money:
                why = why.split(" (")[0].split(", so the total")[0]
            again = {"why": why, "actor": e.get("actor"),
                     "at": local(e.get("created_at"), 16)}
        elif act == "warehouse_revised":
            lines = [p for p in (part if show_money else _no_price(part)
                                 for part in detail.split(" | ")) if p]
            if lines:
                wh.append({"lines": lines, "actor": e.get("actor"),
                           "at": local(e.get("created_at"), 16)})
    # Once the rung it went back to has signed again and the request moved on,
    # the send-back is history, not a warning.
    seqs = [s.get("seq") for s in steps or [] if back and s.get("stage") == back["to"]]
    # (max: a stage that appears twice keeps the banner until both are past).
    if seqs and ((pr or {}).get("current_seq") or 0) > max(seqs):
        back = None
    return {"sent_back": back, "wh_revised": wh, "recollected": again}


# --- RFQ editing (Procurement & Warehouse spec §4) --------------------------
def rfq_excluded(conn, rfq_id):
    """pr_items.id dropped from this RFQ. Empty = the whole request, which is
    what every RFQ issued before this feature means."""
    try:
        return {r["pr_item_id"] for r in conn.execute(
            "SELECT pr_item_id FROM pr_rfq_excluded WHERE rfq_id=?", (rfq_id,)).fetchall()}
    except Exception:
        return set()                      # database predating the table


def rfq_lines(conn, rfq_id, items):
    """The lines one RFQ actually asks for, in request order."""
    gone = rfq_excluded(conn, rfq_id)
    return [it for it in items if it.get("id") not in gone]


def update_rfq(rfq_id, vendor=None, reply_by=None, notes=None, keep_items=None,
               user=None, ip=None, payment_terms=None):
    """Correct an RFQ after it was issued, and choose which lines it asks for.

    Locked once the RFQ has been answered: a quotation on file was priced
    against a specific list of lines, and silently changing that list afterwards
    would leave a comparison nobody could reproduce.

    Returns (ok, msg).
    """
    conn = get_db()
    try:
        rfq = conn.execute("SELECT * FROM pr_rfqs WHERE id=?", (rfq_id,)).fetchone()
        if not rfq:
            return False, "not_found"
        answered = conn.execute(
            "SELECT COUNT(*) n FROM pr_quotes WHERE rfq_id=?", (rfq_id,)).fetchone()["n"]
        if answered:
            return False, "answered"
        pr_id = rfq["pr_id"]
        pr = conn.execute("SELECT status FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if pr and pr["status"] in ("approved", "po_issued", "in_transit",
                                   "partially_received", "received", "closed", "cancelled"):
            return False, "locked"

        uname = (user or {}).get("username") or "system"
        changed = []
        sets, args = [], []
        if payment_terms is not None and not payment_terms.strip():
            return False, "terms_required"
        for col, val in (("vendor", vendor), ("reply_by", reply_by), ("notes", notes),
                         ("payment_terms", payment_terms)):
            if val is None:
                continue
            val = val.strip()
            if ((rfq[col] if col in rfq.keys() else None) or "") != val:
                sets.append("%s=?" % col)
                args.append(val or None)
                changed.append("%s: %s -> %s" % (
                    col, (rfq[col] if col in rfq.keys() else None) or "—", val or "—"))
        if sets:
            conn.execute("UPDATE pr_rfqs SET %s WHERE id=?" % ", ".join(sets),
                         args + [rfq_id])

        if keep_items is not None:
            valid = {r["id"] for r in conn.execute(
                "SELECT id FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()}
            # The form posts the lines that are TICKED (an unticked checkbox is
            # simply absent), so what is stored — the exclusions — is everything
            # else. Inverting here rather than in the route keeps the one place
            # that knows the full line list as the one place that decides.
            keep = {int(i) for i in keep_items if str(i).strip().isdigit()} & valid
            want = valid - keep
            if want == valid and valid:
                # An RFQ that asks for nothing is not an RFQ. Refuse rather than
                # issue a document a vendor cannot answer.
                return False, "all_removed"
            have = rfq_excluded(conn, rfq_id)
            for iid in want - have:
                conn.execute(
                    "INSERT OR IGNORE INTO pr_rfq_excluded "
                    "(rfq_id, pr_item_id, removed_by, removed_at) VALUES (?,?,?,?)",
                    (rfq_id, iid, uname, _now()))
            for iid in have - want:
                conn.execute("DELETE FROM pr_rfq_excluded WHERE rfq_id=? AND pr_item_id=?",
                             (rfq_id, iid))
            if want != have:
                changed.append("lines asked for: %d of %d" % (len(valid) - len(want), len(valid)))

        if not changed:
            return True, "no_change"
        audit(conn, pr_id, uname, "rfq_edited",
              "%s amended — %s" % (rfq["rfq_no"] or "RFQ", "; ".join(changed)), ip)
        conn.commit()
        return True, ""
    except Exception as exc:                                      # noqa: BLE001
        conn.rollback()
        log.warning("update_rfq %s failed: %s", rfq_id, exc)
        return False, "unavailable"
    finally:
        conn.close()


_PR_DATE = "COALESCE(NULLIF(request_date, ''), SUBSTR(created_at, 1, 10))"
_PR_EGP = ("COALESCE(total, 0) * CASE WHEN UPPER(COALESCE(currency, 'EGP')) = 'EGP' "
           "THEN 1 ELSE COALESCE(NULLIF(fx_rate, 0), 1) END")
# The list's sort keys -> ORDER BY. A whitelist: the key comes from the URL.
LIST_SORTS = {
    "new": "id DESC",
    "old": "id ASC",
    "date_desc": _PR_DATE + " DESC, id DESC",
    "date_asc": _PR_DATE + " ASC, id ASC",
    "value_desc": _PR_EGP + " DESC, id DESC",
    "value_asc": _PR_EGP + " ASC, id DESC",
    "priority": ("CASE COALESCE(priority, 'normal') WHEN 'top_urgent' THEN 0 "
                 "WHEN 'urgent' THEN 1 ELSE 2 END, id DESC"),
    "requester": "LOWER(COALESCE(NULLIF(requester_name, ''), requester, '')) ASC, id DESC",
    "dept": "LOWER(COALESCE(department, '')) ASC, id DESC",
    "status": "status ASC, id DESC",
    # Where the request waits: pending rungs in ladder order (the earliest stage
    # of the current rung), then on hold, the CFO stage's budget decision,
    # deferred to next month, back with the requester, the rest.
    "waiting": ("CASE WHEN status = 'pending' AND COALESCE(hold_reason, '') <> '' THEN 100 "
                "WHEN status = 'budget_review' THEN 110 WHEN status = 'deferred' THEN 120 "

                "WHEN status = 'pending' THEN COALESCE((SELECT MIN(CASE s.stage "
                + " ".join("WHEN '%s' THEN %d" % (st, n) for n, st in enumerate(C.LADDER_RANK))
                + " ELSE 50 END) FROM pr_steps s WHERE s.pr_id = pr_requests.id "
                "AND s.status = 'pending' AND s.seq = pr_requests.current_seq), 99) "
                "WHEN status IN ('draft', 'rejected') THEN 200 ELSE 300 END, id DESC"),
}


# The list's quick-filter chips (?qf=), honoured by /list and /list.xlsx alike.
# "overdue" (days on the current rung) is super-admin only: the route drops it for
# anyone else (owner rule 2026-11-28 — the tracker figures are not for everyone).
QUICK_FILTERS = ("urgent", "hold", "nosigner", "chm", "late", "overdue")
_QUICK_SQL = {
    "urgent": " AND COALESCE(priority, 'normal') IN ('urgent', 'top_urgent')",
    "hold": " AND status = 'pending' AND COALESCE(hold_reason, '') <> ''",
    "nosigner": " AND status = 'pending' AND COALESCE(hold_reason, '') = ''",
    "overdue": " AND status = 'pending' AND COALESCE(hold_reason, '') = ''",
    # a superset; the CHM token rule (item_control.is_chm) is applied after the fetch
    "chm": (" AND EXISTS (SELECT 1 FROM pr_items i LEFT JOIN proc_items p ON p.id = i.item_id"
            " WHERE i.pr_id = pr_requests.id AND (UPPER(COALESCE(p.code, '')) LIKE ?"
            " OR UPPER(COALESCE(i.item, '')) LIKE ?))"),
}


def _quick_keep(conn, rows, quick):
    """The rows a quick filter keeps that SQL alone cannot decide."""
    if not rows or quick not in ("nosigner", "overdue", "chm"):
        return rows
    ids = [r["id"] for r in rows]
    ph = ",".join("?" * len(ids))
    if quick == "nosigner":
        w = waiting_on(rows)
        return [r for r in rows if (w.get(r["id"]) or {}).get("kind") == "nobody"]
    if quick == "chm":
        from app.approvals import item_control as IC
        hit = {x["pr_id"] for x in conn.execute(
            "SELECT i.pr_id, i.item, p.code FROM pr_items i LEFT JOIN proc_items p ON p.id = i.item_id "
            "WHERE i.pr_id IN (%s)" % ph, ids).fetchall() if IC.is_chm(x["code"]) or IC.is_chm(x["item"])}
        return [r for r in rows if r["id"] in hit]
    # overdue: the aging screen's rule — days on the current rung >= aging_overdue_days
    days = float(num_setting(conn, "aging_overdue_days"))
    since = {}
    for s in conn.execute(
            "SELECT s.pr_id, s.activated_at FROM pr_steps s JOIN pr_requests r ON r.id = s.pr_id "
            "WHERE s.pr_id IN (%s) AND s.status = 'pending' AND s.seq = r.current_seq" % ph, ids).fetchall():
        since.setdefault(s["pr_id"], s["activated_at"])
    out = []
    for r in rows:
        hrs = _age_hours(since.get(r["id"]) or r.get("submitted_at"))
        if hrs is not None and hrs / 24.0 >= days:
            out.append(r)
    return out


def list_prs(status=None, requester=None, limit=500, q="", dept="", priority="",
             date_from="", date_to="", sort="new", vendor="", cat="", cc="", kind="",
             committed="", cur="", quick="", signer="", depts=()):
    """The request register. `signer` = only requests that user signed a step of. `depts`
    widens `requester` to that person's requests OR these departments' (list_scope). Every filter is optional; `sort` is a LIST_SORTS
    key (anything else = newest first). `q` matches the PR number, title,
    requester, department or any line's item / description. vendor / cat / cc /
    kind / committed / cur are the analytics drill-down and count a request
    exactly as analytics.py does: a supplier = the vendor of a live purchase
    order (the header vendor when there is none); an item category on any line;
    the cost centre; OPEX / CAPEX; committed "1" = approved-or-later, "open" =
    approved but not yet received; the request currency."""
    conn = get_db()
    try:
        sql = "SELECT * FROM pr_requests WHERE is_active=1"
        args = []
        if status and status != "all":
            sql += " AND status=?"
            args.append(status)
        if requester:
            sql += " AND (requester=?" + (" OR department IN (%s)" % ",".join("?" * len(depts))
                                          if depts else "") + ")"
            args += [requester, *depts]
        if signer:
            sql += (" AND EXISTS (SELECT 1 FROM pr_steps s WHERE s.pr_id = pr_requests.id"
                    " AND s.status='approved' AND LOWER(COALESCE(s.approver_user,''))=LOWER(?))")
            args.append(signer)
        q = (q or "").strip()[:100]
        if q:
            like = "%" + q.lower() + "%"
            sql += (" AND (LOWER(COALESCE(pr_no, '')) LIKE ? OR LOWER(COALESCE(title, '')) LIKE ?"
                    " OR LOWER(COALESCE(requester_name, '')) LIKE ? OR LOWER(COALESCE(requester, '')) LIKE ?"
                    " OR LOWER(COALESCE(department, '')) LIKE ?"
                    " OR EXISTS (SELECT 1 FROM pr_items i WHERE i.pr_id = pr_requests.id AND"
                    " (LOWER(COALESCE(i.item, '')) LIKE ? OR LOWER(COALESCE(i.description, '')) LIKE ?)))")
            args += [like] * 7
        if dept:
            sql += " AND TRIM(COALESCE(department, ''))=?"
            args.append(dept.strip())
        if priority in C.PRIORITY_LABELS:
            sql += " AND COALESCE(priority, 'normal')=?"
            args.append(priority)
        if date_from:
            sql += " AND " + _PR_DATE + " >= ?"
            args.append(date_from)
        if date_to:
            sql += " AND " + _PR_DATE + " <= ?"
            args.append(date_to)
        if vendor:
            sql += (" AND (EXISTS (SELECT 1 FROM pr_purchase_orders o WHERE o.pr_id = pr_requests.id"
                    " AND TRIM(COALESCE(o.vendor, '')) = ? AND COALESCE(o.status, 'issued') <> 'cancelled')"
                    " OR (TRIM(COALESCE(vendor, '')) = ? AND NOT EXISTS (SELECT 1 FROM pr_purchase_orders o2"
                    " WHERE o2.pr_id = pr_requests.id AND COALESCE(o2.status, 'issued') <> 'cancelled')))")
            args += [vendor] * 2
        if committed in ("1", "open"):
            from app.approvals import analytics as _an
            sts = _an.COMMITTED if committed == "1" else _an.OPEN
            sql += " AND status IN (" + ",".join("?" for _ in sts) + ")"
            args += list(sts)
        if cur:
            sql += " AND UPPER(TRIM(COALESCE(NULLIF(currency, ''), 'EGP'))) = ?"
            args.append(cur.upper())
        if cat:
            sql += (" AND EXISTS (SELECT 1 FROM pr_items i JOIN proc_items pi ON pi.id = i.item_id"
                    " WHERE i.pr_id = pr_requests.id AND TRIM(COALESCE(pi.category_name, '')) = ?)")
            args.append(cat)
        if cc:
            sql += " AND TRIM(COALESCE(cost_center, '')) = ?"
            args.append(cc)
        if kind in ("opex", "capex"):
            sql += " AND LOWER(COALESCE(NULLIF(TRIM(expenditure_kind), ''), 'opex')) = ?"
            args.append(kind)
        if quick in _QUICK_SQL:
            sql += _QUICK_SQL[quick]
            if quick == "chm":
                args += ["%CHM%", "%CHM%"]
        elif quick == "late":
            from app.approvals import delivery as _dl
            late = [k for k, m in _dl.late_map(conn).items() if (m or {}).get("days")]   # late_map lists every open order
            sql += (" AND id IN (%s)" % ",".join("?" * len(late))) if late else " AND 1=0"
            args += late
        sql += " ORDER BY " + LIST_SORTS.get(sort, LIST_SORTS["new"]) + " LIMIT ?"
        args.append(limit)
        rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        # shortcut: nosigner/overdue/chm are decided after the 500-row LIMIT; fine while
        # the open (pending) queue is far below 500 — move into SQL if it ever is not.
        return _quick_keep(conn, rows, quick)
    finally:
        conn.close()


def list_departments():
    """Departments that appear on live requests, for the list's filter."""
    conn = get_db()
    try:
        return [r["department"] for r in conn.execute(
            "SELECT DISTINCT department FROM pr_requests WHERE is_active=1 AND "
            "COALESCE(department, '') <> '' ORDER BY department").fetchall()]
    finally:
        conn.close()


def waiting_on(prs, steps_out=None):
    """{pr_id: {"stage": label or None, "stages": [(key, label)], "who": [full
    names], "kind": ...}}. The list shows `stages` only (no names); /my-work and
    tests read `who`, and `who` is what tells 'sign' from 'nobody'. kind: 'sign' (a pending rung: who may sign it,
    delegates included, never the requester), 'nobody' (a pending rung nobody
    may sign), 'requester' (draft / sent back), 'hold', 'budget' (waiting for the
    CFO stage's monthly-budget decision; `who` = its signers), 'deferred'
    (`month` = the 'YYYY-MM' it comes back in). Others are absent.
    Signer sets are computed once per (stage, escalated roles), so a long list
    costs a handful of queries, not one per row. `steps_out`, if given, is filled
    with {pr_id: [every step row]} of the live pending requests, from the same
    query, for track.row_status()."""
    out = {}
    pend = [p for p in prs if p.get("status") == "pending"]
    for p in prs:
        if p.get("status") == "pending" and p.get("hold_reason"):
            out[p["id"]] = {"kind": "hold", "stage": None, "who": []}
        elif p.get("status") in ("draft", "rejected"):
            out[p["id"]] = {"kind": "requester", "stage": None,
                            "who": [p.get("requester_name") or p.get("requester") or ""],
                            "users": [p.get("requester") or ""]}
        elif p.get("status") == "deferred":
            out[p["id"]] = {"kind": "deferred", "stage": None, "who": [],
                            "month": p.get("deferred_to") or ""}
    _revision_waits(prs, out)
    review = [p for p in prs if p.get("status") == "budget_review"]
    if review:
        conn = get_db()
        try:
            cfo = set(eligible_approvers(conn, "cfo"))
            names = {r["username"]: r["full_name"] or r["username"] for r in conn.execute(
                "SELECT username, full_name FROM users WHERE username IN (%s)"
                % ",".join("?" * len(cfo)), tuple(cfo)).fetchall()} if cfo else {}
        finally:
            conn.close()
        for p in review:
            ppl = sorted(cfo - {p.get("requester")})
            out[p["id"]] = {"kind": "budget", "stage": stage_label("cfo"),
                            "stages": [("cfo", stage_label("cfo"))],
                            "who": sorted(names.get(u, u) for u in ppl), "users": ppl}
    pend = [p for p in pend if p["id"] not in out]
    if not pend:
        return out
    conn = get_db()
    try:
        ph = ",".join("?" * len(pend))
        steps = conn.execute(
            "SELECT s.pr_id, s.seq, s.stage, s.status, s.esc_role, s.assignee, s.activated_at, "
            "s.acted_at, r.current_seq FROM pr_steps s JOIN pr_requests r "
            "ON r.id=s.pr_id WHERE s.pr_id IN (%s) ORDER BY s.pr_id, s.id" % ph,
            tuple(p["id"] for p in pend)).fetchall()
        cache, names = {}, {}
        by_pr = {}
        for st in steps:
            if steps_out is not None:
                steps_out.setdefault(st["pr_id"], []).append(dict(st))
            if st["status"] != "pending" or st["seq"] != st["current_seq"]:
                continue
            key = (st["stage"], st["esc_role"], st["assignee"])
            if key not in cache:
                esc = st["esc_role"]
                if st["stage"] == C.ITEM_CONTROL_STAGE:
                    from app.approvals import item_control as IC
                    cache[key] = IC.signers(conn, st["assignee"])
                else:
                    cache[key] = set() if esc == "" else set(
                        eligible_approvers(conn, st["stage"], roles=_csv_set(esc) or None))
            by_pr.setdefault(st["pr_id"], []).append((st["stage"], cache[key]))
        users = set().union(*cache.values()) if cache else set()
        if users:
            uph = ",".join("?" * len(users))
            for r in conn.execute("SELECT username, full_name FROM users WHERE username IN (%s)"
                                  % uph, tuple(users)).fetchall():
                names[r["username"]] = r["full_name"] or r["username"]
    finally:
        conn.close()
    for p in pend:
        rungs = by_pr.get(p["id"], [])
        if not rungs:
            continue
        who = sorted({names.get(u, u) for _, ppl in rungs for u in ppl
                      if u != p.get("requester")})
        stages = list(dict.fromkeys(st for st, _ in rungs))   # parallel rungs: each stage once
        out[p["id"]] = {"kind": "sign" if who else "nobody",
                        "stage": " + ".join(stage_label(st) for st in stages),
                        "stages": [(st, stage_label(st)) for st in stages],
                        "who": who,
                        # usernames behind `who` (the call button on the request page)
                        "users": sorted({u for _, ppl in rungs for u in ppl
                                         if u != p.get("requester")})}
    return out


def _revision_waits(prs, out):
    """kind 'revision' (owner 2026-12-15): an issued order whose PO revision waits
    for a rung — the request itself is past its ladder, so without this the list
    shows nobody. `po_no` = the order being revised."""
    ids = [p["id"] for p in prs if p["id"] not in out
           and p.get("status") in ("po_issued", "in_transit", "partially_received")]
    if not ids:
        return
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT v.pr_id, v.po_no, s.stage, s.esc_role FROM pr_po_revisions v "
            "JOIN pr_po_rev_steps s ON s.rev_id = v.id AND s.status = 'pending' "
            "WHERE v.status = 'pending' AND v.pr_id IN (%s) ORDER BY s.seq DESC"
            % ",".join("?" * len(ids)), tuple(ids)).fetchall()
        req = {p["id"]: p.get("requester") for p in prs}
        for r in rows:          # seq DESC: the lowest pending rung is written last
            ppl = set(eligible_approvers(conn, r["stage"], roles=_csv_set(r["esc_role"]) or None))
            ppl.discard(req.get(r["pr_id"]))
            names = {x["username"]: x["full_name"] or x["username"] for x in conn.execute(
                "SELECT username, full_name FROM users WHERE username IN (%s)"
                % ",".join("?" * len(ppl)), tuple(ppl)).fetchall()} if ppl else {}
            out[r["pr_id"]] = {"kind": "revision", "po_no": r["po_no"],
                               "stage": stage_label(r["stage"]),
                               "stages": [(r["stage"], stage_label(r["stage"]))],
                               "who": sorted(names.get(u, u) for u in ppl), "users": sorted(ppl)}
    finally:
        conn.close()


def items_preview(prs, shown=3):
    """{pr_id: (first `shown` lines as {item, qty, unit}, count of the rest)} for
    the list rows, in ONE query. Name/qty/unit only — never a price column, so
    the line is safe to show a requester who must not see money."""
    ids = list(dict.fromkeys(_pr_field(pr, "id") for pr in prs))
    if not ids:
        return {}
    conn = get_db()
    try:
        ph = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT pr_id, item, qty, unit FROM pr_items WHERE pr_id IN ({ph}) "
            "ORDER BY pr_id, seq, id", tuple(ids)).fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        lines, more = out.get(r["pr_id"], ([], 0))
        if len(lines) < shown:
            lines.append({"item": r["item"] or "", "qty": r["qty"], "unit": r["unit"] or ""})
        else:
            more += 1
        out[r["pr_id"]] = (lines, more)
    return out


def my_queue(user, own_only=False):
    """PRs currently waiting on a stage this user is allowed to act on.

    Batched: one query for the PRs, one for ALL their pending steps, and one
    delegation lookup — regardless of how many PRs are pending. (The previous
    per-PR connection loop multiplied database round-trips by the queue size,
    which is what made procurement pages crawl once auto-reorder PRs landed.)"""
    if not user:
        return []
    # No row cap: a queue silently cut at list_prs' default 500 hid signatures.
    prs = list_prs(status="pending", limit=1_000_000_000)
    if not prs:
        return []
    ids = [pr["id"] for pr in prs]
    conn = get_db()
    try:
        ph = ",".join("?" for _ in ids)
        step_rows = conn.execute(
            f"SELECT * FROM pr_steps WHERE status='pending' AND pr_id IN ({ph})",
            tuple(ids)).fetchall()
        roles_map = stage_roles_map(conn)      # one read, reused for every PR below
    finally:
        conn.close()
    by_pr = {}
    for s in step_rows:
        by_pr.setdefault(s["pr_id"], []).append(s)
    # own_only: the user's own rungs, not ones they hold only through someone's delegation
    deleg = set() if own_only else active_delegator_roles(user.get("username"))
    from app.approvals import item_control as IC     # item-control delegations, one query
    ic_from = IC.delegators(user.get("username")) if deleg else set()
    out = []
    for pr in prs:
        cur = [s for s in by_pr.get(pr["id"], []) if s["seq"] == pr["current_seq"]]
        mine = next((s for s in cur if can_act_step(user, s, _deleg=deleg,
                                                    _roles=roles_map, _ic_from=ic_from)), None)
        if mine:
            pr = dict(pr)
            pr["_stage"] = mine["stage"]
            pr["_stage_label"] = stage_label(mine["stage"])
            # how long it has sat on this desk — the same clock and SLA as get_pr()
            hrs = _age_hours(mine["activated_at"] or pr.get("submitted_at"))
            pr["_age_hours"] = hrs
            pr["_overdue"] = hrs is not None and hrs > C.SLA_HOURS_PER_STAGE
            pr["_due_soon"] = hrs is not None and not pr["_overdue"] and hrs > C.SLA_WARN_HOURS
            out.append(pr)
    return out


def counts(user=None):
    """Small KPI bundle for the module landing page (a requester's own only; the
    HR Director's own + Human Resources)."""
    own = user is not None and not sees_all_prs(user)
    depts = hr_depts(user) if own else []
    conn = get_db()
    try:
        def c(sql, a=()):
            if own:
                sql += (" AND " if " WHERE " in sql else " WHERE ") + "(LOWER(requester)=LOWER(?)" + (
                    " OR department IN (%s)" % ",".join("?" * len(depts)) if depts else "") + ")"
                a = tuple(a) + (user.get("username") or "", *depts)
            return conn.execute(sql, a).fetchone()["c"]
        data = {
            "total": c("SELECT COUNT(*) c FROM pr_requests WHERE is_active=1"),
            "pending": c("SELECT COUNT(*) c FROM pr_requests WHERE status='pending'"),
            "approved": c("SELECT COUNT(*) c FROM pr_requests WHERE status IN ('approved','po_issued','in_transit','closed')"),
            "rejected": c("SELECT COUNT(*) c FROM pr_requests WHERE status='rejected'"),
            "value_pending": c("SELECT COALESCE(SUM(total),0) c FROM pr_requests WHERE status='pending'"),
        }
    finally:
        conn.close()
    data["my_queue"] = len(my_queue(user)) if user else 0
    return data


# --------------------------------------------------------------------------
# create / submit
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Responsibility (approval) matrix — per department
# --------------------------------------------------------------------------
def pr_l2_domain(conn, pr_id):
    """DOAM Table 4 L2 — which director owns THIS request: ("plant" |
    "supply_chain" | None, reason).

    Reads only master data the request already carries: the department, the
    source module it was raised from, and whether any line is a stocked spare.
    None = it cannot be told apart, and the caller must keep both directors.

    Never raises: a missing column on an old database, or a table the deploy has
    not reached, means "cannot be told apart", which is the today behaviour.
    """
    try:
        pr = conn.execute(
            "SELECT department, source_module FROM pr_requests WHERE id=?",
            (pr_id,)).fetchone()
        if not pr:
            return None, "no_request"
        spare = conn.execute(
            "SELECT 1 FROM pr_items WHERE pr_id=? AND spare_id IS NOT NULL LIMIT 1",
            (pr_id,)).fetchone() is not None
    except Exception:                     # noqa: BLE001 — see docstring
        return None, "unreadable"
    dom = C.l2_domain(_pr_field(pr, "department"), _pr_field(pr, "source_module"),
                      spare)
    if not dom:
        return None, "ambiguous"
    src = str(_pr_field(pr, "source_module") or "").strip().lower()
    # Every branch below is reachable and the last one is total: with item text
    # out of the signal set, a non-None domain can only have come from the
    # source module, a spare line or the department.
    why = ("maintenance_origin" if src in C.PD_SOURCE_MODULES else
           "spare_part_line" if spare and dom == "plant" else
           "costing_origin" if src in C.SCD_SOURCE_MODULES else "department")
    return dom, why


def l2_domain_of(pr_id):
    """pr_l2_domain() on its own connection, for the request page."""
    conn = get_db()
    try:
        return pr_l2_domain(conn, pr_id)
    finally:
        conn.close()


def dept_ladder(conn, department, total, kind="opex", pr_id=None):
    """Ordered stage list required for a PR of `total` in `department`. Uses the
    department's custom responsibility matrix if one exists, else the DOAM ladder
    selected by `kind` ("opex" §4.1 / "capex" §4.2).

    `pr_id`, when given, also applies the DOAM Table 4 L2 domain split: PD owns
    production and maintenance, SC-D owns operational and inventory
    replenishment, so only one of them signs a request whose domain is clear.
    Called WITHOUT it (the governance screens, "what would a 120,000 request
    look like") the ladder is the amount-only one it has always been.

    A department override still wins, because a department that has set its own
    matrix has deliberately said so — but it is only consulted for OPEX. Capital
    expenditure is a company-level authority in the DOAM, not a departmental one,
    so a department cannot quietly give itself a shorter ladder for machinery.

    DOAM Table 4's unbudgeted escalation is NOT here: like §4.3 single-source it
    is a control rung appended after the value ladder (apply_budget_state), so
    the L1 signature is the last one collected rather than landing mid-ladder
    ahead of the directors."""
    try:
        t = float(total or 0)
    except (TypeError, ValueError):
        t = 0.0
    kind = (kind or "opex").strip().lower()
    floor = build_ladder(t, kind, live_matrix(conn, kind))
    if kind == "capex":
        return floor
    # Table 4 L2 split, applied to the FLOOR only: a department that has put the
    # dropped director in its own matrix below gets them back, because that
    # department configured the signature deliberately.
    if pr_id:
        _dom, _why = pr_l2_domain(conn, pr_id)
        _split = C.apply_l2_domain(floor, _dom)
        if _split != floor:
            _dropped = [s for s in floor if s not in _split]
            _note = (
                "DOAM Table 4 L2: %s signs and %s does not — %s owns %s, and this "
                "request is %s (%s). Both directors used to join on amount alone."
                % (stage_label(C.L2_DOMAIN_STAGE[_dom]), stage_label(_dropped[0]),
                   stage_label(C.L2_DOMAIN_STAGE[_dom]),
                   "production and maintenance commitments" if _dom == "plant"
                   else "operational and inventory replenishment",
                   "a maintenance/production commitment" if _dom == "plant"
                   else "an inventory replenishment", _why))
            # Same ladder rebuilt twice (re-pricing) must not stack duplicates.
            if not conn.execute(
                    "SELECT 1 FROM pr_events WHERE pr_id=? AND action='l2_domain' "
                    "AND detail=? LIMIT 1", (pr_id, _note)).fetchone():
                audit(conn, pr_id, "system", "l2_domain", _note)
        floor = _split
    rows = conn.execute(
        "SELECT stage, threshold FROM proc_resp_matrix "
        "WHERE department=? AND active=1 ORDER BY seq, id", (department or "",)).fetchall()
    if not rows:
        return floor
    dept = [r["stage"] for r in rows if t >= float(r["threshold"] or 0)]
    if not C.DOAM_IN_FORCE:
        return dept              # pre-DOAM behaviour: the matrix fully replaces
    # DOAM in force: the ladder is a FLOOR, not a default. A department matrix may
    # ADD signatures, never remove one the DOAM requires.
    #
    # This is defence in depth, and it is needed: a single row (department,
    # 'warehouse', threshold 0) used to collapse a whole department to ONE
    # signature — which also dropped 'purchasing', the pricing-gate stage, so the
    # pricing, RFQ and engineering gates were skipped along with it. Enforcing the
    # floor HERE means an existing bad row in the database cannot do that either.
    merged = list(floor) + [s for s in dept if s in C.DOAM_LADDER and s not in floor]
    order = {s: i for i, s in enumerate(C.DOAM_LADDER)}
    return sorted(merged, key=lambda s: order.get(s, len(order)))


def list_departments():
    """Departments for the dropdown: constant defaults + any already used by a
    budget or a responsibility matrix, de-duplicated, order preserved."""
    conn = get_db()
    try:
        used = [r["department"] for r in conn.execute(
            "SELECT DISTINCT department FROM proc_budgets WHERE department IS NOT NULL "
            "UNION SELECT DISTINCT department FROM proc_resp_matrix WHERE department IS NOT NULL"
        ).fetchall()]
    finally:
        conn.close()
    out = []
    for d in list(DEPARTMENTS) + used:
        d = (d or "").strip()
        if d and d not in out:
            out.append(d)
    return out


def all_dept_matrices():
    """{department: {stage: threshold}} for departments with a custom matrix —
    drives the live approval-route preview on the new-request form."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT department, stage, threshold FROM proc_resp_matrix WHERE active=1").fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["department"], {})[r["stage"]] = float(r["threshold"] or 0)
    return out


def get_dept_matrix(department):
    """For the settings UI: {stage: {included, threshold, seq}} across the whole
    canonical LADDER (a department's custom rows override the defaults)."""
    conn = get_db()
    try:
        rows = {r["stage"]: r for r in conn.execute(
            "SELECT stage, threshold, seq FROM proc_resp_matrix WHERE department=? AND active=1",
            (department or "",)).fetchall()}
    finally:
        conn.close()
    out = {}
    for i, stage in enumerate(LADDER):
        if stage in rows:
            seq = rows[stage]["seq"]
            out[stage] = {"included": True, "threshold": float(rows[stage]["threshold"] or 0),
                          "seq": seq if seq is not None else i}
        else:
            out[stage] = {"included": False, "threshold": float(APPROVAL_MATRIX.get(stage, 0)),
                          "seq": i}
    return out


def set_dept_matrix(department, stage_rows, user=None):
    """Replace a department's responsibility matrix. `stage_rows` = ordered list
    of {stage, threshold} for the INCLUDED stages. Empty list clears it (the
    department reverts to the global default)."""
    department = (department or "").strip()
    if not department:
        return False, "no_department"
    rows = [r for r in stage_rows if r.get("stage") in LADDER]
    if C.DOAM_IN_FORCE and rows:
        # The DOAM ladder is a floor. A department may add signatures or demand
        # them earlier (a LOWER threshold), never drop a stage the matrix
        # requires or push its threshold higher. Refused at the write, and
        # enforced again at read time in dept_ladder() — a matrix saved before
        # this rule existed must not keep working either.
        given = {r["stage"]: float(r.get("threshold") or 0) for r in rows}
        weakened = []
        # The LIVE floor, not C.OPEX_MATRIX: an admin who moved a threshold on the
        # governance screen moved the floor with it, and a department matrix must
        # be measured against the policy in force rather than the shipped one.
        for stage, floor_at in effective_thresholds("opex").items():
            if stage not in given:
                weakened.append("%s is required by the DOAM and is not in the matrix"
                                % stage_label(stage))
            elif given[stage] > floor_at:
                # "company-wide", not "in the DOAM": the floor is now whatever
                # number an admin has in force on the governance screen, which
                # may be lower than the manual's.
                weakened.append(
                    "{} starts at {:,.0f} company-wide but {:,.0f} here".format(
                        stage_label(stage), floor_at, given[stage]))
        if weakened:
            return False, "below_doam_floor: " + "; ".join(weakened)
    conn = get_db()
    try:
        conn.execute("DELETE FROM proc_resp_matrix WHERE department=?", (department,))
        now = _now()
        for i, r in enumerate(rows):
            conn.execute(
                "INSERT INTO proc_resp_matrix (department, stage, threshold, seq, active, updated_at) "
                "VALUES (?,?,?,?,1,?)",
                (department, r["stage"], float(r.get("threshold") or 0), i, now))
        conn.commit()
    finally:
        conn.close()
    # Who changed a department's approval routing is exactly the kind of thing an
    # auditor asks about, and it was not being recorded at all.
    try:
        from app.db import log_audit
        log_audit((user or {}).get("username") or "system", "proc_resp_matrix",
                  "%s: %s" % (department, ", ".join(
                      "%s@%g" % (r["stage"], float(r.get("threshold") or 0)) for r in rows) or "cleared"))
    except Exception:
        pass
    return True, ""


def delete_dept_matrix(department):
    """Remove a department's custom responsibility matrix. A custom-added
    department disappears from the list; a built-in one reverts to the global
    default route. Returns (ok, was_builtin)."""
    department = (department or "").strip()
    if not department:
        return False, False
    was_builtin = department in DEPARTMENTS
    conn = get_db()
    try:
        conn.execute("DELETE FROM proc_resp_matrix WHERE department=?", (department,))
        conn.commit()
    finally:
        conn.close()
    return True, was_builtin


def rename_dept(old, new):
    """Rename a custom department everywhere it is referenced (matrix + budgets).
    Built-in departments (defined in code) cannot be renamed. Returns (ok, msg)."""
    old = (old or "").strip()
    new = (new or "").strip()[:60]
    if not old or not new:
        return False, "empty"
    if old == new:
        return True, ""
    if old in DEPARTMENTS:
        return False, "builtin"
    if new in list_departments():
        return False, "exists"
    conn = get_db()
    try:
        conn.execute("UPDATE proc_resp_matrix SET department=? WHERE department=?", (new, old))
        try:
            conn.execute("UPDATE proc_budgets SET department=? WHERE department=?", (new, old))
        except Exception:  # noqa: BLE001 — budgets table/column optional
            pass
        conn.commit()
        return True, ""
    finally:
        conn.close()


def _real_spares(ids):
    """{id: [every text the MASTER holds for it]} for those of `ids` that are
    rows which actually exist in the maintenance spares master.

    `pr_items.spare_id` is a hidden form field with no foreign key behind it, so
    every control that treats "linked to a spare" as master data has to resolve
    the link first — an unchecked integer is requester-supplied text, not master
    data. The master's own wording comes back with it because knowing which
    words came from the master and which the requester typed is the whole
    difference (see cost_object_check): the maintenance bridge copies the
    spare's name into the PR title and its spec into the line description, and
    a sewing-machine spare is legitimately called "thread guide bracket, for the
    washing line feeder".

    Own connection on purpose: the maintenance module may not be installed, and
    on PostgreSQL a failed statement aborts the CALLER's transaction."""
    want = {int(i) for i in ids if str(i or "").strip().lstrip("-").isdigit()}
    if not want:
        return {}
    conn = get_db()
    try:
        return {int(r["id"]): [r["code"], r["name"], r["spec"], r["description"]]
                for r in conn.execute(
                    "SELECT id, code, name, spec, description FROM mnt_spare_parts "
                    "WHERE id IN (%s)" % ",".join("?" * len(want)),
                    tuple(sorted(want))).fetchall()}
    except Exception:
        return {}
    finally:
        conn.close()


def create_pr(header, items, user, ip=None, submit=True, priced=None):
    """Create a PR (+items). When submit=True, build the ladder and route it.

    `priced` records whether the request already carries commercial pricing:
    when None it is inferred (a request with a positive total is 'priced', a
    zero-value requester-raised request is 'unpriced' and must be priced by
    Purchasing at the pricing gate). Returns (pr_id, pr_no)."""
    # Resolved BEFORE the first write: spare_id arrives as a hidden form field
    # and is stored with no foreign key, so a fabricated id used to persist and
    # then switch the DOAM cost-object gate off. A link that does not resolve to
    # a real spare is dropped, not kept.
    real_spares = _real_spares([it.get("spare_id") for it in items])
    conn = get_db()
    try:
        total = round(sum(_amount(it) for it in items), 2)
        if priced is None:
            priced = total > 0
        now = _now()
        uname = user.get("username") if user else "system"
        cur = conn.execute(
            """INSERT INTO pr_requests
               (pr_no, title, request_for, request_for_kind, requester,
                requester_name, requester_user_id,
                department, request_date, currency, vendor, payment_condition,
                delivery_condition, req_del_date, asset_code, total, status,
                current_seq, notes, created_at, priority, order_type)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (None, header.get("title"), header.get("request_for"),
             header.get("request_for_kind"), uname,
             user.get("full_name") or uname if user else uname,
             user.get("id") if user else None,
             header.get("department"), header.get("request_date") or _today(),
             header.get("currency") or "EGP", header.get("vendor"),
             header.get("payment_condition"), header.get("delivery_condition"),
             header.get("req_del_date"), header.get("asset_code"),
             total, "draft", 0, header.get("notes"), now,
             C.normalise_priority(header.get("priority")),
             C.normalise_order_type(header.get("order_type"))))
        pr_id = cur.lastrowid
        pr_no = doc_no("PR", pr_id)
        conn.execute("UPDATE pr_requests SET pr_no=? WHERE id=?", (pr_no, pr_id))
        fill_units_from_catalogue(conn, items)
        for i, it in enumerate(items, start=1):
            conn.execute(
                """INSERT INTO pr_items
                   (pr_id, seq, item, description, unit, qty, current_stock, vendor,
                    unit_price, est_cost, notes, spare_id, item_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pr_id, i, it.get("item"), it.get("description"), it.get("unit") or "Pcs",
                 float(it.get("qty") or 0), float(it.get("current_stock") or 0),
                 it.get("vendor") or header.get("vendor"),
                 float(it.get("unit_price") or 0), round(_amount(it), 2), it.get("notes"),
                 (int(it["spare_id"])
                  if str(it.get("spare_id") or "").strip().isdigit()
                  and int(it["spare_id"]) in real_spares else None),
                 int(it["item_id"]) if str(it.get("item_id") or "").strip().isdigit() else None))
        # §4.2 — an unrecognised value must not quietly take the WEAKER ladder.
        kind, _known = C.normalise_expenditure_kind(header.get("expenditure_kind"))
        try:
            # retention_until is stamped HERE, at creation, from the same two
            # numbers the controlled-forms register prints as prose: 10 years for
            # capital expenditure, 5 for everything else. A record that carries
            # its own disposal date is a control; a page that says "5 years" is
            # a claim.
            conn.execute("UPDATE pr_requests SET tax_rate=?, pricing_status=?, "
                         "expenditure_kind=?, so_no=?, cost_center=?, "
                         "forecast_ref=?, retention_until=? WHERE id=?",
                         (float(header.get("tax_rate") or 0),
                          "priced" if priced else "unpriced", kind,
                          header.get("so_no") or None,
                          header.get("cost_center") or None,
                          header.get("forecast_ref") or None,
                          C.retention_until(now, kind), pr_id))
        except Exception as exc:  # noqa: BLE001
            # Fails safe (an unstamped row reads as retained) but not silently:
            # this one statement also carries tax_rate, expenditure_kind, so_no
            # and cost_center, and the only other signal was a report KPI.
            logging.getLogger(__name__).warning(
                "PR %s header update failed: %s", pr_id, exc)
        audit(conn, pr_id, uname, "created",
              f"PR {pr_no} created" + (f" (total {total})" if priced else " (pricing pending)"), ip)
        conn.commit()
    finally:
        conn.close()
    if submit:
        submit_pr(pr_id, user, ip)
    return pr_id, pr_no


def link_source(pr_id, module, ref, user=None, ip=None):
    """Persistently tag WHERE a PR came from (e.g. module='maintenance',
    ref='ticket:12'). Powers two-way links (ticket page shows its PRs, the PR
    shows its origin) and the parts-arrived notification on goods receipt."""
    conn = get_db()
    try:
        conn.execute("UPDATE pr_requests SET source_module=?, source_ref=? WHERE id=?",
                     (module, ref, pr_id))
        audit(conn, pr_id, (user or {}).get("username") or "system", "linked",
              f"Linked to {module} {ref}", ip)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False
    finally:
        conn.close()


def update_pr(pr_id, header, items, user, ip=None, can_price=True):
    """Replace a DRAFT (or rejected) PR's header + line items. Only the owner /
    an admin should reach this. Returns (ok, msg).

    `can_price=False` (a requester editing): the edit replaces the lines with
    zero prices, so any pricing Purchasing had entered is gone — the PR MUST
    drop back to 'unpriced' and pass the pricing gate again. Without this, an
    edit-after-reject kept pricing_status='priced' on a now-zero total, which
    skipped the pricing gate AND the value-based Finance/CFO/CEO rungs."""
    real_spares = _real_spares([it.get("spare_id") for it in items])  # see create_pr
    conn = get_db()
    try:
        pr = conn.execute(
            "SELECT status, requester, tax_rate, payment_condition, pricing_status, "
            "created_at, expenditure_kind FROM pr_requests WHERE id=?",
            (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("draft", "rejected"):
            return False, "not_editable"
        existing = {r["id"]: r for r in conn.execute(
            "SELECT id, item, item_id, issued_qty FROM pr_items WHERE pr_id=?",
            (pr_id,)).fetchall()}
        claimed = set()
        line_ids = []
        for it in items:
            raw_id = str(it.get("line_id") or "")
            lid = int(raw_id) if raw_id.isdigit() else None
            if lid not in existing or lid in claimed:
                lid = None
            else:
                claimed.add(lid)
                old = existing[lid]
                from app.approvals.arabic_pdf import has_arabic
                if (float(old["issued_qty"] or 0) > 0 and has_arabic(old["item"] or "")
                        and str(it.get("item_id") or "").strip() == str(old["item_id"] or "")):
                    it["item"] = old["item"]   # issued: its name is frozen, Arabic or not
                # An issued line must stay the same item, or its issue reads as another item's.
                if float(old["issued_qty"] or 0) > 0 and (
                        (it.get("item") or "") != (old["item"] or "")
                        or str(it.get("item_id") or "").strip() != str(old["item_id"] or "")):
                    return False, "issued_line_changed"
            line_ids.append(lid)
        if any(float(r["issued_qty"] or 0) > 0 and lid not in claimed
               for lid, r in existing.items()):
            return False, "issued_line_removed"
        total = round(sum(_amount(it) for it in items), 2)
        # Requesters can't set commercial terms: keep whatever Purchasing entered.
        tax_rate = float(header.get("tax_rate") or 0) if can_price \
            else float(pr["tax_rate"] or 0)
        pay_cond = header.get("payment_condition") if can_price \
            else pr["payment_condition"]
        kind, _known = C.normalise_expenditure_kind(header.get("expenditure_kind"))
        # A re-file after rejection could change capex to opex and drop the
        # Managing Director, and pr_events said only "edited". Which ladder a
        # request routes on is exactly the kind of change an auditor asks about.
        _was = (_pr_field(pr, "expenditure_kind") or "opex")
        if _was != kind:
            audit(conn, pr_id, (user or {}).get("username") or "system",
                  "expenditure_kind_changed",
                  f"Expenditure type changed from {_was.upper()} to {kind.upper()} — "
                  f"this changes which DOAM ladder the request routes on.", ip)
        # fx_rate: a rate belongs to one currency, so a new currency drops it (1 =
        # not set) and the pricing gate asks for the new one.
        conn.execute(
            """UPDATE pr_requests SET title=?, request_for=?, request_for_kind=?,
               department=?,
               fx_rate=CASE WHEN COALESCE(currency,'EGP')=? THEN fx_rate ELSE 1 END,
               currency=?, vendor=?, payment_condition=?, delivery_condition=?, req_del_date=?,
               asset_code=?, notes=?, tax_rate=?, expenditure_kind=?, so_no=?,
               cost_center=?, forecast_ref=?, total=?, priority=?,
               order_type=? WHERE id=?""",
            (header.get("title"), header.get("request_for"),
             header.get("request_for_kind"), header.get("department"),
             header.get("currency") or "EGP", header.get("currency") or "EGP",
             header.get("vendor"), pay_cond, header.get("delivery_condition"),
             header.get("req_del_date"), header.get("asset_code"), header.get("notes"),
             tax_rate, kind, header.get("so_no") or None,
             header.get("cost_center") or None,
             header.get("forecast_ref") or None, total,
             C.normalise_priority(header.get("priority")),
             C.normalise_order_type(header.get("order_type")), pr_id))
        # An edit can flip OPEX -> CAPEX, which lengthens retention from 5 years
        # to 10. Extend it, NEVER shorten it: a record whose kind changes the
        # other way has already been kept under the longer promise, and quietly
        # bringing a disposal date forward is exactly the move a retention rule
        # exists to prevent.
        _ru = C.retention_until(pr["created_at"] if "created_at" in pr.keys()
                                else None, kind)
        conn.execute("UPDATE pr_requests SET retention_until=? WHERE id=? AND "
                     "(retention_until IS NULL OR retention_until < ?)",
                     (_ru, pr_id, _ru))
        if not can_price and (pr["pricing_status"] or "priced") == "priced":
            # the lines were replaced unpriced -> back through the pricing gate
            conn.execute("UPDATE pr_requests SET pricing_status='unpriced', "
                         "priced_at=NULL, priced_by=NULL WHERE id=?", (pr_id,))
        for lid in existing.keys() - claimed:
            # a dropped line's photo stays in pr_attachments: signers may have judged it
            conn.execute("DELETE FROM pr_items WHERE id=? AND pr_id=?", (lid, pr_id))
        fill_units_from_catalogue(conn, items)
        for i, (it, lid) in enumerate(zip(items, line_ids), start=1):
            values = (i, it.get("item"), it.get("description"), it.get("unit") or "Pcs",
                      float(it.get("qty") or 0), float(it.get("current_stock") or 0),
                      it.get("vendor") or header.get("vendor"),
                      float(it.get("unit_price") or 0), round(_amount(it), 2), it.get("notes"),
                      (int(it["spare_id"])
                       if str(it.get("spare_id") or "").strip().isdigit()
                       and int(it["spare_id"]) in real_spares else None),
                      int(it["item_id"]) if str(it.get("item_id") or "").strip().isdigit() else None)
            if lid is not None:
                conn.execute(
                    """UPDATE pr_items SET seq=?, item=?, description=?, unit=?, qty=?,
                       current_stock=?, vendor=?, unit_price=?, est_cost=?, notes=?,
                       spare_id=?, item_id=? WHERE id=? AND pr_id=?""",
                    values + (lid, pr_id))
            else:
                conn.execute(
                    """INSERT INTO pr_items (pr_id, seq, item, description, unit, qty,
                       current_stock, vendor, unit_price, est_cost, notes, spare_id, item_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (pr_id,) + values)
        # Purchasing's discounts stay on the request, like its VAT rate does,
        # and are re-applied to the edited lines (a no-op when there are none).
        _net = _reprice(conn, pr_id)
        total = total if _net is None else _net
        audit(conn, pr_id, user.get("username") if user else "system", "edited",
              f"Draft updated (total {total})", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def _record_in_place(conn, pr_id, step, roles, signer, ip=None):
    """A super admin just signed a rung its own role does not hold: stamp the
    step with WHO it stood in for, write a warning to the audit trail, and tell
    the people who were prompted for it. Returns the "in place of" text."""
    roles = set(roles or ())
    holders = []
    if _pr_field(step, "stage") == C.ITEM_CONTROL_STAGE and _pr_field(step, "assignee"):
        holders = conn.execute("SELECT username, full_name FROM users WHERE username=?",
                               (_pr_field(step, "assignee"),)).fetchall()
    elif roles:
        marks = ",".join("?" * len(roles))
        holders = conn.execute(
            "SELECT username, full_name FROM users WHERE role IN (%s) "
            "AND COALESCE(account_status,'active')='active' ORDER BY id" % marks,
            tuple(sorted(roles))).fetchall()
    names = ", ".join((h["full_name"] or h["username"]) for h in holders)
    label = stage_label(step["stage"])
    who = ("%s (%s)" % (names, label)) if names else label
    try:
        conn.execute("UPDATE pr_steps SET in_place_of=? WHERE id=?", (who, step["id"]))
    except Exception:
        pass                    # pre-migration database: the audit row below still records it
    audit(conn, pr_id, signer, "signed_in_place",
          "\u26a0 Super admin %s signed %s IN PLACE OF %s." % (signer, label, who), ip)
    pr = conn.execute("SELECT id, pr_no, requester FROM pr_requests WHERE id=?",
                      (pr_id,)).fetchone()
    # only the people who were prompted for this rung (_step_notify), not every
    # holder of its roles: the warehouse manager was never asked to sign 'warehouse'
    told = _step_notify(conn, pr, step) if pr else set()
    notify_users(conn, sorted(told - {signer}),
                 "warning", "Signed in your place",
                 "%s: the super admin (%s) signed the %s step in your place."
                 % (pr["pr_no"] if pr else pr_id, signer, label), link=_pr_link(pr_id),
                 personal=True)
    return who


def pr_amounts(pr):
    """Return {subtotal, tax_rate, tax, grand} for a PR dict/row — plus the
    discount breakdown {gross, line_discount, header_discount, discount_total,
    net}. `subtotal` keeps its meaning: the pre-VAT figure the request routes on,
    which is the NET after every discount (= `net`)."""
    subtotal = float(pr.get("total") or 0) if isinstance(pr, dict) else float(pr["total"] or 0)
    rate = float((pr.get("tax_rate") if isinstance(pr, dict) else pr["tax_rate"]) or 0)
    tax = round(subtotal * rate / 100.0, 2)
    ld = float(_pr_field(pr, "line_disc") or 0)
    hd = float(_pr_field(pr, "disc_amount") or 0)
    return {"subtotal": round(subtotal, 2), "tax_rate": rate, "tax": tax,
            "grand": round(subtotal + tax, 2), "net": round(subtotal, 2),
            "gross": round(subtotal + ld + hd, 2), "line_discount": round(ld, 2),
            "header_discount": round(hd, 2), "discount_total": round(ld + hd, 2),
            "disc_type": _pr_field(pr, "disc_type"),
            "disc_value": float(_pr_field(pr, "disc_value") or 0)}


def egp_commitment(pr):
    """EGP-equivalent TOTAL COMMITTED VALUE — tax included.

    DOAM §3.4: "All limits ... represent the total value of a commitment." The
    purchase order the company signs is gross (pdf.py prints Grand Total =
    subtotal + VAT), so routing on the ex-VAT subtotal left a live gap under
    EVERY threshold: at 14% VAT a net 9,900 order commits 11,286 but routed in
    the "up to 10,000" tier. The same gap sat under 200,000, 500,000, 2,000,000
    and 5,000,000 — and the tax rate is entered by Purchasing at the very gate
    that sets the price, so it was the buyer's to exploit.

    egp_total() (net) is deliberately kept for everything that reports or
    reconciles a subtotal; only APPROVAL ROUTING moves to this one.
    """
    if pr is None:
        return 0.0
    def _g(key):
        try:
            return pr.get(key) if isinstance(pr, dict) else pr[key]
        except (KeyError, IndexError):
            return None
    # Built from _g, not pr_amounts(pr): a row selected before this change
    # exists without a tax_rate column, and routing must degrade to the net
    # figure rather than raise on the way to deciding who signs.
    try:
        subtotal = float(_g("total") or 0)
    except (TypeError, ValueError):
        subtotal = 0.0
    try:
        rate_pct = float(_g("tax_rate") or 0)
    except (TypeError, ValueError):
        rate_pct = 0.0
    grand = round(subtotal + subtotal * rate_pct / 100.0, 2)
    cur = str(_g("currency") or "EGP").strip().upper()
    if cur == "EGP":
        return round(grand, 2)
    try:
        rate = float(_g("fx_rate") or 1)
    except (TypeError, ValueError):
        rate = 1.0
    return round(grand * (rate if rate > 0 else 1.0), 2)


def fill_units_from_catalogue(conn, items):
    """Give every PICKED line the unit its catalogue row carries.

    The requester may now state a unit (2026-10-14), because a line the catalogue
    does not hold — five DAYS of contract labour, a rental by the MONTH — has
    nothing to inherit from and used to be forced to "Pcs".

    Where the catalogue DOES hold the line, it still wins outright: a picked
    item's unit is master data, and the requester's choice is overwritten rather
    than merely filled in behind it. That difference matters — filling only a
    blank unit would have let anyone override master data simply by typing
    something, which is the lock this function exists to support.

    So a line linked to a catalogue item takes THAT item's unit.

    A FREE-TEXT line still falls back to "Pcs" at the INSERT below, as it always
    has. That is a placeholder, not a fact — on a line of fabric or dye it is
    wrong until Purchasing correct it at the pricing gate. It is left alone here
    because a NULL unit would reach receiving, the purchase order and the
    three-way match, none of which expect one, and widening this fix that far is
    a bigger change than the lock it exists to support.
    """
    want = {}
    for it in items:
        iid = str(it.get("item_id") or "").strip()
        # No blank test: a PICKED line takes the catalogue's unit whatever was
        # posted against it. Free-text lines keep what the requester typed.
        if iid.isdigit():
            want.setdefault(int(iid), []).append(it)
    if not want:
        return items
    marks = ",".join("?" for _ in want)
    for r in conn.execute(
            "SELECT id, unit FROM proc_items WHERE id IN (%s)" % marks,
            list(want)).fetchall():
        for it in want.get(r["id"], []):
            if r["unit"]:
                it["unit"] = r["unit"]
    return items


def stamp_step_actions(conn, pr_id):
    """DOAM Table 5 — stamp WHAT each pending rung's signature is (R/A/E).
    Caller commits.

    Must run after EVERY change to the ladder's shape. Where §4.1 names ONE
    authority per tier the letter follows the ladder's top rung, so it moves when
    the ladder does: an unpriced request submits with Purchasing on top and
    Purchasing is the Approve; pricing pulls a director in above it and
    Purchasing becomes the Review. The pricing gate guarantees that reshuffle
    happens before the purchasing rung can be signed, so no rung is ever signed
    under a letter the ladder later contradicts. Where the DOAM names a JOINT
    approval instead (§4.2 PD + CFO, §4.1 tier 5 MD *and* CFO) the letter is the
    stage's, not the position's — see C.step_action.

    Only PENDING rows are RE-stamped. A signature already given said what it
    said, and rewriting it afterwards is exactly the thing an audit trail exists
    to prevent. The one exception is a signed row carrying no readable letter at
    all — written before action_type existed — which is a blank being filled
    rather than a signature being rewritten. See the loop.
    """
    rows = conn.execute(
        "SELECT id, stage, status, COALESCE(origin,'ladder') AS origin FROM pr_steps "
        "WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()
    ladder = [r for r in rows if r["origin"] not in C.CONTROL_ORIGINS]
    top = ladder[-1]["id"] if ladder else None
    top_stage = ladder[-1]["stage"] if ladder else None
    # §4.2 assigns the CAPEX letters by ROLE, so which ladder this is decides
    # them. Read through normalise_expenditure_kind, the same reader that chose
    # the ladder — a raw column value that routed as OPEX must not be lettered
    # as CAPEX, or the two would describe different requests.
    _k = conn.execute("SELECT expenditure_kind FROM pr_requests WHERE id=?",
                      (pr_id,)).fetchone()
    kind = C.normalise_expenditure_kind(_k["expenditure_kind"] if _k else None)[0]
    acts = {r["id"]: C.step_action(r["origin"], r["id"] == top, r["stage"],
                                   top_stage, kind) for r in rows}
    # A ladder whose every rung reads as a Review commits nothing — the document
    # would evidence a purchase nobody approved. A department responsibility
    # matrix can produce exactly that on the CAPEX ladder (name only reviewing
    # stages), so the top rung carries the A rather than the request printing
    # with none.
    if top and "approve" not in acts.values():
        acts[top] = "approve"
    # Read what each row currently carries, so a blank can be told from a letter.
    have = {r["id"]: str(r["action_type"] or "").strip().lower()
            for r in conn.execute(
                "SELECT id, action_type FROM pr_steps WHERE pr_id=?",
                (pr_id,)).fetchall()}
    for r in rows:
        readable = have.get(r["id"]) in C.STEP_ACTIONS
        if r["status"] != "pending" and readable:
            continue
        # A signed row that carries NO readable letter was never stamped — a row
        # written before action_type existed. Filling a blank is not rewriting a
        # signature, and the alternative is worse: with the fallback now being
        # the weaker letter, such a request would print every rung as a Review
        # and evidence a purchase nobody approved. A row that DOES carry a letter
        # is never touched once signed, which is the rule above.
        conn.execute("UPDATE pr_steps SET action_type=? WHERE id=?",
                     (acts[r["id"]], r["id"]))


def step_action_of(step):
    """The Table 5 action a step carries, tolerant of a pre-migration row.

    Absent and unreadable are answered differently on purpose — see the two
    constants. A row that predates the column meant Approve, and still does. A
    row holding a value nobody can parse gets the weaker letter, because this
    decides what a document CLAIMS about a named person.
    """
    raw = _pr_field(step, "action_type")
    act = str(raw or "").strip().lower()
    if act in C.STEP_ACTIONS:
        return act
    return C.STEP_ACTION_DEFAULT if not act else C.STEP_ACTION_UNREADABLE


def submit_pr(pr_id, user, ip=None):
    """Build the approval ladder and move the PR into 'pending'. Idempotent-ish:
    only acts on draft/rejected PRs. Returns (ok, msg)."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("draft", "rejected"):
            return False, "not_submittable"
        # the department is mandatory to submit (owner, 2026-11-29); a draft may wait
        if not (pr["department"] or "").strip():
            return False, "dept_required"
        # DOAM §5 — direct materials must name the sales order they are for,
        # before they enter the ladder. Without it the spend has no cost object
        # and the order's margin can never be closed out.
        # A sales order that is closed, cancelled or simply not a real order is
        # refused here too — a free-text "n/a" is not a cost object.
        _co_ok, _co_need = cost_object_check(conn, pr_id, pr)
        if not _co_ok:
            return False, _co_need
        # Department-aware ladder: use the department's responsibility matrix if
        # it has one, else the global default. Each rung = parallel stages.
        # Thresholds are EGP-based, so a foreign-currency PR routes on its
        # EGP-equivalent total (total * fx_rate), never the raw foreign figure.
        # DOAM §3.4 — route on the 30-day aggregate when related purchases exist,
        # so three 9,000 requests cannot each duck a 10,000 threshold. The
        # aggregate can only ever LENGTHEN the ladder (max of the two).
        _own = egp_commitment(pr)          # DOAM §3.4: tax-inclusive
        _agg, _sibs = aggregated_total(conn, pr_id, pr, _own)
        _route_on = max(_own, _agg)
        # DOAM Table 4 — budgeted or not, decided HERE, while the ladder is being
        # built, not afterwards on the request page. Measured on this request's
        # own committed value: the aggregate is a §3.4 ROUTING figure, and the
        # siblings already sitting in 'spent' would otherwise be counted twice.
        #
        # An UNPRICED request is skipped, exactly as §3.4's aggregate effectively
        # is: it carries no commitment value yet, so there is nothing to weigh
        # against the budget, and apply_budget_state asks again the moment
        # Purchasing prices it. Not a hole — the purchasing rung cannot be signed
        # while a request is unpriced, so nothing reaches a decision unasked.
        _bud = (budget_check(conn, pr["department"], _own, pr_id=pr_id)
                if (_pr_field(pr, "pricing_status") or "priced") == "priced"
                else {"unbudgeted": False, "state": None, "over_by": None, "status": None})
        _stages = dept_ladder(conn, pr["department"], _route_on,
                              _pr_field(pr, "expenditure_kind"), pr_id=pr_id)
        # HR Director signs every Human Resources request first (OPEX and CAPEX),
        # unless the requester holds that rung's role: DOAM §3.4 self-approval is
        # absolute, and raising the request is already their signature.
        if C.is_hr_department(pr["department"]):
            _req_role = conn.execute("SELECT role FROM users WHERE username=?",
                                     (pr["requester"],)).fetchone()
            if not (_req_role and _req_role["role"] in
                    stage_roles_map(conn).get(C.HR_HEAD_STAGE, ())
                    and C.holds_authority(_req_role["role"], C.HR_HEAD_STAGE)):
                _stages = [C.HR_HEAD_STAGE] + _stages
        # Item control (2026-11-26): General Maintenance, Chemicals & Stones and
        # Sewing & Cutting requests are signed by that department's assigned
        # controller after purchasing (2026-12-06); a request with a CHM line is also signed by
        # the Chemicals & Stones controller (2026-11-28) — up to two rungs, one
        # per person, department first. A rung nobody may sign is left off with a
        # note rather than written to wait forever (see item_control.py).
        from app.approvals import item_control as IC
        _ic = IC.resolve_all(conn, pr["department"], pr["requester"], pr_id)
        if any(x[1] for x in _ic):
            _stages = IC.insert_stage(_stages)
        # DOAM §4.3 — a single-source award is signed one level above the value
        # tier. Applied here as well as in set_single_source(), because the
        # justification can be recorded on the draft before it is ever submitted.
        # `_origin` carries WHICH control put a stage on the ladder through to the
        # INSERT below. Defaulting them all to 'ladder' stamped the Table 5 letter
        # of a value rung onto a control rung, and put them outside the scope the
        # controls use to take their own rungs back off again.
        _origin = {}
        if str(_pr_field(pr, "single_source_reason") or "").strip():
            _extra = C.single_source_stage(_stages, _pr_field(pr, "expenditure_kind"))
            if _extra:
                _stages = _stages + [_extra]
                _origin[_extra] = "single_source"
        # DOAM Table 4 — §4.1 is the BUDGETED ladder, so spend with no approved
        # plan behind it takes the L1 signature on top, whatever its value.
        if _bud["unbudgeted"]:
            _ux = C.unbudgeted_stage(_stages, _pr_field(pr, "expenditure_kind"))
            if _ux:
                _stages = _stages + [_ux]
                _origin[_ux] = "unbudgeted"
        rungs = IC.expand_rungs(rungs_from_stages(_stages), sum(1 for x in _ic if x[1]))
        # SoD escalation, resolved BEFORE anything is written: a rung whose only
        # eligible signer is the requester or committed to an earlier rung climbs
        # one level up the org chart. A
        # rung with nobody above it can never be signed, so the request is refused
        # here rather than parked in a queue forever.
        _roles = stage_roles_map(conn)
        _chain = escalation_map(conn)
        flat_stages = [s for rung in rungs for s in rung]
        # Who may sign each rung of THIS ladder, resolved once (2 queries a stage):
        # the climb reads it so an escalation never lands on the only person able
        # to sign another rung — signing two rungs is refused by the dual-role
        # rule, so that would just move the deadlock one rung down.
        _holders = {s: stage_signers(conn, s, _roles.get(s) or ()) for s in flat_stages}
        _ic_live = [x for x in _ic if x[1]]       # one per Item control rung, in order
        for _k, x in enumerate(_ic_live):          # each controller is that rung's sole signer
            _holders[C.ITEM_CONTROL_STAGE if _k == 0 else (C.ITEM_CONTROL_STAGE, _k)] = {x[1]}
        esc, blocked = {}, []
        _committed = set()
        _k = 0
        for stage in flat_stages:
            if stage == C.ITEM_CONTROL_STAGE and _k < len(_ic_live):
                x = _ic_live[_k]
                _k += 1
                if x[1] in _committed:
                    # the controller is the only signer of an earlier rung: one person
                    # may not sign two, and nobody else may sign this one
                    x[1], x[2] = None, "dual_role"
                else:
                    _committed.add(x[1])
                continue
            _free = _holders[stage] - {pr["requester"]}
            e_role, e_from, why = _esc_columns(conn, stage, pr["requester"], _roles,
                                               _chain, _holders=_holders,
                                               _busy=_committed if _free else ())
            if not why and len(_free) == 1:
                _committed |= _free
            if why == "escalated":
                esc[stage] = (e_role, e_from)
            elif why == "no_superior":
                blocked.append(stage)
        if any(not x[1] for x in _ic_live):        # drop the rungs the loop above skipped
            _keep = iter([bool(x[1]) for x in _ic_live])
            rungs = [r for r in ([s for s in rung if s != C.ITEM_CONTROL_STAGE or next(_keep, True)]
                                 for rung in rungs) if r]
        _ic_live = [x for x in _ic_live if x[1]]
        if blocked:
            # A rung the climb cannot resolve is PARKED, not a reason to refuse the
            # whole submit. Refusing looked tidy but was far worse in practice: on a
            # one-holder-per-role chart — and with no active cfo/ceo user, which is
            # the live roster — it stopped senior staff raising ANY request at all.
            # That trades one stuck rung for a person who cannot work, which is not
            # a trade worth making.
            #
            # Parking keeps every guarantee that matters: the rung is written with
            # esc_role='' so step_roles() falls back to the stage's own roles, which
            # means the REQUESTER is still refused by the self-approval check and only
            # a delegate or a newly assigned role holder can clear it (admins have no
            # signing bypass). Nothing is silently stuck either — every proc_admin
            # gets a CRITICAL alert naming the rung and the two ways to unblock it. This is exactly what
            # _reconcile_value_ladder already does for a value rung that joins after
            # pricing, so submit and reconcile now behave the same way.
            labels = ", ".join(stage_label(s) for s in blocked)
            for s in blocked:
                esc.setdefault(s, ("", ""))
            audit(conn, pr_id, user.get("username") if user else "system",
                  "escalation_parked",
                  f"Submitted with {labels} parked: the requester is the only eligible "
                  f"signer for it, and no superior above that role has anyone free to "
                  f"sign it (either nobody is configured above it, or every superior is "
                  f"the requester or the only possible signer of another rung of this "
                  f"same request). The super admin (in place), a delegate or a newly assigned role holder must clear that rung.", ip)
            notify_users(conn, _proc_admins(conn), "critical",
                         "Approval rung needs a signer",
                         f"{pr['pr_no']} is circulating, but {labels} has no one who may "
                         f"sign it: {pr['requester']} raised the request and is the only "
                         f"eligible signer. The super admin can sign it in place, or "
                         f"delegate the authority or add a second role holder.",
                         link=_pr_link(pr_id))
        # Two ADJACENT rungs that both escalate to the SAME role are one
        # signature, not two, and asking for both is a deadlock: segregation of
        # duties refuses the second from the person who gave the first, so the
        # request stops there forever.
        #
        # It appeared the moment the Warehouse Manager rung was added above the
        # store (2026-10-13): a site with one warehouse person who raises a
        # request escalates BOTH of those rungs to the same superior. The later
        # rung is absorbed into the earlier one — a second signature from the
        # same individual is not independent review, which is the only reason
        # the second rung exists.
        _absorbed, _prev = set(), None
        for _st in flat_stages:
            if _st == C.ITEM_CONTROL_STAGE:     # never escalated; must not split the pair
                continue
            _e = esc.get(_st)
            if _e and _prev and _e[0] and _e[0] == _prev[0]:
                _absorbed.add(_st)
            else:
                _prev = _e
        if _absorbed:
            rungs = [[s for s in rung if s not in _absorbed] for rung in rungs]
            rungs = [r for r in rungs if r]
            labels = ", ".join(stage_label(s) for s in sorted(_absorbed))
            audit(conn, pr_id, user.get("username") if user else "system",
                  "escalation_absorbed",
                  f"{labels} was absorbed into the rung below it: both escalated "
                  f"to the same person because the requester holds the normal "
                  f"signing role for each. One individual signing twice is not a "
                  f"second review, and segregation of duties would refuse it, "
                  f"leaving the request unable to move.", ip)

        # clear any prior steps (resubmit after rejection)
        conn.execute("DELETE FROM pr_steps WHERE pr_id=?", (pr_id,))
        now = _now()
        _ic_seq = iter(_ic_live)                  # Item control rungs, in ladder order
        _ic_row = [[next(_ic_seq, None) if s == C.ITEM_CONTROL_STAGE else None for s in rung]
                   for rung in rungs]
        for i, rung in enumerate(rungs, start=1):
            for j, stage in enumerate(rung):
                e_role, e_from = esc.get(stage, (None, None))
                _icx = _ic_row[i - 1][j]
                conn.execute(
                    """INSERT INTO pr_steps (pr_id, seq, stage, status, approver_role,
                       activated_at, created_at, esc_role, esc_from, origin, assignee,
                       ic_group) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (pr_id, i, stage, "pending", stage_label(stage),
                     now if i == 1 else None, now, e_role, e_from,
                     _origin.get(stage, "ladder"),
                     _icx[1] if _icx else None, _icx[0]["group_key"] if _icx else None))
                if e_role:
                    audit(conn, pr_id, user.get("username") if user else "system",
                          "escalated_stage",
                          (f"{stage_label(stage)}: signing escalated from "
                           f"{e_from or '—'} to {e_role} — the requester holds the "
                           f"normal signing role." if pr["requester"] in _holders.get(stage, ()) else
                           f"{stage_label(stage)}: signing escalated from {e_from or '—'} to {e_role} — "
                           f"its only eligible signer must sign an earlier rung of this request, "
                           f"and one person may not sign two rungs."), ip)
        stamp_step_actions(conn, pr_id)          # DOAM Table 5 (R / A / E)
        conn.execute(
            "UPDATE pr_requests SET status='pending', current_seq=1, submitted_at=?, "
            "rejection_reason=NULL, agg_total=?, budget_state=?, budget_over_by=?, "
            # a rebuilt ladder is a new decision: the old monthly charge and any
            # CFO exception granted for the old lines no longer stand
            "sendback_scope=NULL, budget_month=NULL, "
            "budget_exc=CASE WHEN budget_exc IN ('approved','review') THEN NULL ELSE budget_exc END "
            "WHERE id=?",
            (now, _agg if _sibs else None, _bud["state"], _bud["over_by"], pr_id))
        if _sibs and _agg > _own:
            # Record it on the request, not just in a log: the approver about to
            # sign needs to see WHY this rung is on their desk for a small value.
            refs = ", ".join(s["pr_no"] or ("#%s" % s["id"]) for s in _sibs)
            audit(conn, pr_id, user.get("username") if user else "system",
                  "aggregated",
                  f"DOAM §3.4: routed on the {C.AGGREGATION_WINDOW_DAYS}-day "
                  f"aggregate of {_agg:,.2f} EGP (this request {_own:,.2f}) — "
                  f"related open requests for the same items: {refs}.", ip)
        uname = user.get("username") if user else "system"
        if _bud["unbudgeted"]:
            # On the request, not only in a log: the approver about to sign is
            # owed the reason the DOAM pulled their signature in.
            audit(conn, pr_id, uname, "unbudgeted",
                  unbudgeted_note(_bud, pr["department"],
                                  _pr_field(pr, "expenditure_kind")), ip)
        for x in _ic:
            if not x[1]:
                audit(conn, pr_id, uname, "item_control_skipped", IC.skip_note(x[0], x[2]), ip)
        flat = [s for rung in rungs for s in rung]
        audit(conn, pr_id, uname, "submitted",
              f"Routed through {len(flat)} approvals: "
              f"{' -> '.join(' + '.join(stage_label(s) for s in rung) for rung in rungs)}", ip)
        # Notify every approver on the first rung that a request needs signing —
        # the ESCALATED role when that rung was re-pointed, so the notification
        # reaches whoever actually has to sign it.
        first_label = " + ".join(stage_label(s) for s in rungs[0])
        _prompt_rung(conn, pr, [{"stage": s, "esc_role": (esc.get(s) or (None,))[0],
                                 "assignee": _ic_row[0][j][1] if _ic_row[0][j] else None}
                                for j, s in enumerate(rungs[0])],
                     f"{pr['pr_no']} ({pr['title'] or ''}) needs your {first_label} approval.",
                     alerted=blocked)
        conn.commit()
        # A request raised already priced never passes price_pr: queue it here.
        from app.approvals import market_check
        market_check.enqueue_pr(pr_id)     # background market check; never raises
        return True, ""
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Pricing gate (Purchasing enters the commercial value)
# --------------------------------------------------------------------------
def _item_keys(rows):
    """Normalised identity for a set of PR lines: the catalogue id when the line
    came from the catalogue, else the item name folded to lowercase. Two lines
    for "Bearing 6204" and "bearing 6204 " are the same purchase being split."""
    keys = set()
    for r in rows:
        cat = _pr_field(r, "item_id") or _pr_field(r, "spare_id")
        if cat:
            keys.add("cat:%s" % cat)
        name = str(_pr_field(r, "item") or "").strip().lower()
        if name:
            keys.add("name:%s" % " ".join(name.split()))
    return keys


def aggregated_total(conn, pr_id, pr, own_egp=None):
    """DOAM §3.4 — related purchases inside a 30-day window are aggregated, so
    splitting an order cannot buy a lower approval level.

    "Related" is read narrowly and defensibly: the SAME DEPARTMENT buying at
    least one of the SAME ITEMS. A broader rule (everything a department buys in
    a month) would drag genuinely unrelated purchases up to the Board and the
    control would be switched off within a week, which protects nothing.

    Returns (aggregate_egp, [siblings]) where each sibling is
    {"pr_no", "id", "egp"}. The PR's own value is included in the aggregate."""
    own = egp_commitment(pr) if own_egp is None else own_egp
    mine = _item_keys(conn.execute(
        "SELECT item, item_id, spare_id FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall())
    if not mine:
        return own, []
    since = (datetime.now(timezone.utc)
             - timedelta(days=C.AGGREGATION_WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        "SELECT id, pr_no, total, currency, fx_rate, tax_rate FROM pr_requests "
        "WHERE department=? AND id<>? AND created_at>=? "
        "AND COALESCE(expenditure_kind,'opex')=? "
        "AND status NOT IN ('draft','cancelled','rejected')",
        (_pr_field(pr, "department") or "", pr_id, since,
         # Capital and operating spend are not the same purchase being split —
         # a machine and a box of consumables share nothing but a department.
         (_pr_field(pr, "expenditure_kind") or "opex"))).fetchall()
    if not rows:
        return own, []
    by_id = {r["id"]: r for r in rows}
    lines = conn.execute(
        "SELECT pr_id, item, item_id, spare_id FROM pr_items WHERE pr_id IN (%s)"
        % ",".join("?" * len(by_id)), tuple(by_id)).fetchall()
    related = {}
    for ln in lines:
        pid = ln["pr_id"]
        if pid in related or not (_item_keys([ln]) & mine):
            continue
        related[pid] = egp_commitment(by_id[pid])
    total = round(own + sum(related.values()), 2)
    sibs = [{"id": pid, "pr_no": by_id[pid]["pr_no"], "egp": amt}
            for pid, amt in related.items()]
    return total, sibs


def _fx_of(pr):
    """The EGP rate a request's value is measured with (1.0 for EGP), as egp_value() does."""
    if str(pr["currency"] or "EGP").strip().upper() == "EGP":
        return 1.0
    try:
        rate = float(pr["fx_rate"] or 1)
    except (TypeError, ValueError):
        rate = 1.0
    return rate if rate > 0 else 1.0


def _commercial_terms(conn, pr_id):
    """The commercial terms an approval signature stands on."""
    pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    try:
        tax_rate = float(pr["tax_rate"] or 0)
    except (TypeError, ValueError):
        tax_rate = 0.0
    total = float(pr["total"] or 0)
    return {
        "vendor": (pr["vendor"] or "").strip(),
        "currency": (pr["currency"] or "EGP").strip().upper(),
        "payment_condition": (pr["payment_condition"] or "").strip(),
        "grand": total + total * tax_rate / 100,
        "fx_rate": _fx_of(pr),
        "line_vendors": tuple((r["vendor"] or "").strip() for r in conn.execute(
            "SELECT vendor FROM pr_items WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()),
    }


def _forget_step_views(conn, step_ids):
    """Rungs put back to pending: their next signature is timed from the next
    open, not the first round's (fast-signature report, app/approvals/fastsign.py)."""
    ids = [int(i) for i in step_ids]
    if ids:
        conn.execute("DELETE FROM pr_step_views WHERE step_id IN (%s)"
                     % ",".join("?" * len(ids)), tuple(ids))


def _withdraw_signatures_on_changed_terms(conn, pr, before, uname, ip, why):
    after = _commercial_terms(conn, pr["id"])
    changed = []
    if before["vendor"] != after["vendor"] or before["line_vendors"] != after["line_vendors"]:
        changed.append("vendor: %s -> %s" % (before["vendor"] or "-", after["vendor"] or "-")
                       if before["vendor"] != after["vendor"] else "line vendors changed")
    for key, label in (("currency", "currency"), ("payment_condition", "payment terms")):
        if before[key] != after[key]:
            changed.append("%s: %s -> %s" % (label, before[key], after[key]))
    if abs(before["grand"] - after["grand"]) > 0.005:
        changed.append("total: %.2f -> %.2f" % (before["grand"], after["grand"]))
    # the EGP commitment moves with the rate even when the foreign total does not
    if abs(before.get("fx_rate", 1.0) - after["fx_rate"]) > 1e-9:
        changed.append("FX rate: %g -> %g" % (before.get("fx_rate", 1.0), after["fx_rate"]))
    if not changed:
        return 0

    pivot = conn.execute(
        "SELECT MIN(seq) AS pivot FROM pr_steps WHERE pr_id=? AND stage=?",
        (pr["id"], PRICING_GATE_STAGE)).fetchone()["pivot"]
    if pivot is None:
        demand = conn.execute("SELECT seq, stage FROM pr_steps WHERE pr_id=?",
                              (pr["id"],)).fetchall()
        pivot = max((r["seq"] for r in demand if r["stage"] in C.DEMAND_STAGES), default=0)
    # Demand rungs below pricing signed the need; pricing makes the change.
    # Every rung above it signed the old commercial terms — except Item control,
    # which confirms the items and quantities (the need), not the terms.
    steps = conn.execute(
        "SELECT id, seq, stage, approver_user FROM pr_steps "
        "WHERE pr_id=? AND seq>? AND status='approved' AND stage<>? ORDER BY seq",
        (pr["id"], pivot, C.ITEM_CONTROL_STAGE)).fetchall()
    # A send-back in force keeps the signatures between the two rungs it
    # reopened (owner, 2026-12-09): their signers are told, not withdrawn.
    sc = _sb_scope_db(conn, pr)
    kept = _sb_kept(sc, steps)
    if kept:
        _sb_tell_kept(conn, pr, sc, kept, before["grand"], after["grand"])
        steps = [s for s in steps if s["id"] not in {k["id"] for k in kept}]
    if not steps:
        return 0
    now = _now()
    for step in steps:
        conn.execute(
            "UPDATE pr_steps SET status='pending', approver_user=NULL, approver_name=NULL, "
            "approver_role=NULL, sig_png=NULL, acted_at=NULL, comment=NULL, "
            "escalated=0, escalated_at=NULL, escalated2_at=NULL WHERE id=?",
            (step["id"],))
    _forget_step_views(conn, [step["id"] for step in steps])
    reapproval_users = {s["approver_user"] for s in steps if s["approver_user"]} | _requester_people(conn, pr)
    new_seq = min(step["seq"] for step in steps)
    if new_seq < (pr["current_seq"] or 0):
        _clear_sign_prompts(conn, pr, conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr["id"], pr["current_seq"])).fetchall())
        conn.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (new_seq, pr["id"]))
        conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND seq=?",
                     (now, pr["id"], new_seq))
        rows = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr["id"], new_seq)).fetchall()
        _prompt_rung(conn, pr, rows,
                     f"{pr['pr_no']} needs your "
                     f"{' + '.join(stage_label(r['stage']) for r in rows)} approval.",
                     exclude=reapproval_users)
    who = ", ".join("%s (%s)" % (stage_label(s["stage"]), s["approver_user"] or "")
                    for s in steps)
    audit(conn, pr["id"], uname, "signatures_recollected",
          "%s: the commercial terms changed (%s), so these signatures are withdrawn "
          "and must be given again: %s" % (why, "; ".join(changed), who), ip)
    # Whose withdrawn step is now the current rung waits for his own signature,
    # and _prompt_rung excluded him: email him even under only_mine.
    now_cur = new_seq if new_seq < (pr["current_seq"] or 0) else pr["current_seq"]
    mine = {s["approver_user"] for s in steps if s["approver_user"] and s["seq"] == now_cur}
    for users, personal in ((mine, True), (reapproval_users - mine, False)):
        notify_users(conn, users, "warning",
                     "Re-approval needed on %s" % (pr["pr_no"] or "a request"),
                     "The commercial terms changed after you approved, so your approval "
                     "was withdrawn and is needed again.", link=_sign_link(pr["id"]),
                     personal=personal)
    return len(steps)


def _ladder_floor(steps, cur_seq):
    """Rank of the highest signed or current rung. A rung ranked at/below it would
    sign out of order (control after cfo, anything after ceo), so none is added."""
    return max([C.ladder_rank(r["stage"]) for r in steps
                if r["status"] == "approved" or (cur_seq and r["seq"] == cur_seq)] or [-1])


def _resort_future_rungs(conn, pr_id, cur_seq):
    """Put the pending rungs after the current one into LADDER_RANK order."""
    # Shared sequence numbers represent parallel rungs; preserve those groups.
    if cur_seq and not C.PARALLEL_GROUPS:
        # A send-back keeps signed rungs above the current one: only the pending
        # rungs past the last of them are re-sorted, so none lands on its seq.
        # With none signed above, base == cur_seq, as it always was.
        base = conn.execute(
            "SELECT MAX(seq) m FROM pr_steps WHERE pr_id=? AND seq>? AND status='approved'",
            (pr_id, cur_seq)).fetchone()["m"] or cur_seq
        future = conn.execute(
            "SELECT id, seq, stage FROM pr_steps WHERE pr_id=? AND status='pending' AND seq>?",
            (pr_id, base)).fetchall()
        future = sorted(future, key=lambda r: (C.ladder_rank(r["stage"]), r["seq"], r["id"]))
        for seq, r in enumerate(future, base + 1):
            if r["seq"] != seq:
                conn.execute("UPDATE pr_steps SET seq=? WHERE id=?", (seq, r["id"]))


def _reconcile_value_ladder(conn, pr_id, department, total):
    """Restore missing post-pricing rungs and prune future retired ladder rungs.
    Preserve completed and currently active steps; order future sequential rungs
    by the current ladder before re-stamping their actions."""
    row = conn.execute(
        "SELECT id, current_seq, currency, fx_rate, requester, pr_no, department, "
        "expenditure_kind, tax_rate, status, sendback_scope FROM pr_requests WHERE id=?",
        (pr_id,)).fetchone()
    cur_seq = (row["current_seq"] or 0) if row else 0
    # Read the OPEX/CAPEX flag here rather than making both callers pass it —
    # it lives on the row we are already fetching.
    kind = _pr_field(row, "expenditure_kind") or "opex"
    # Thresholds are EGP-based: convert `total` (PR currency) to its EGP
    # equivalent using the row's currency/fx_rate. Reading them HERE (instead of
    # making each caller convert) keeps the call sites unchanged — price_pr and
    # set_fx pass the raw total, and any currency/fx_rate they just UPDATEd in
    # this same transaction is already visible to this SELECT.
    total_egp = egp_commitment({"total": total,
                                "tax_rate": row["tax_rate"] if row else 0,
                                "currency": row["currency"] if row else "EGP",
                                "fx_rate": row["fx_rate"] if row else 1})
    # DOAM §3.4, and this is where it actually bites: every request the UI
    # creates is submitted at zero (the requester price lockout), so the
    # aggregate computed at submit carried nothing. Pricing is the first moment
    # a real value exists, so the 30-day aggregate must be recomputed HERE or
    # the anti-split control never fires on a real request.
    _agg, _sibs = aggregated_total(conn, pr_id, row, total_egp)
    _route_on = max(total_egp, _agg)
    if _sibs and _agg > total_egp:
        conn.execute("UPDATE pr_requests SET agg_total=? WHERE id=?", (_agg, pr_id))
        audit(conn, pr_id, "system", "aggregated",
              f"DOAM §3.4: repriced and routed on the {C.AGGREGATION_WINDOW_DAYS}-day "
              f"aggregate of {_agg:,.2f} EGP (this request {total_egp:,.2f}) — related: "
              + ", ".join(x["pr_no"] or ("#%s" % x["id"]) for x in _sibs) + ".")
    target = [s for s in dept_ladder(conn, department, _route_on, kind, pr_id=pr_id)
              if s in VALUE_STAGES]
    # DOAM Table 4's rung is re-decided from scratch on every re-price, so drop
    # the not-yet-reached one HERE and let apply_budget_state (which both callers
    # run immediately after this) put it back on top of the freshly reconciled
    # value rungs. Without this the control rung keeps the low seq it was first
    # written at, so the CFO is asked to sign before the directors below it and
    # the ladder becomes a function of pricing HISTORY rather than of (value,
    # budget state). Signed / active rungs are never touched (seq > cur_seq).
    # Never the rung a send-back in force came from: it re-reviews the change.
    _sc0 = _sb_scope_db(conn, row) if row else None
    _keep = (_sc0["seq"], _sc0["from_stage"]) if _sc0 else (-1, "")
    conn.execute("DELETE FROM pr_steps WHERE pr_id=? AND origin='unbudgeted' "
                 "AND status='pending' AND seq>? AND NOT (seq=? AND stage=?)",
                 (pr_id, cur_seq) + _keep)
    # §4.3's single-source rung has exactly the same problem, and it was left
    # behind when Table 4's was fixed. "Approved one level above the value tier"
    # is a function of the CURRENT value, and it was computed once at the waiver
    # and never re-read. Measured through the screen: price 30,000, waive
    # competition, re-price to 600,000 — the waiver rung was still the CFO, a
    # signature 600,000 requires anyway, so waiving competition bought ZERO
    # extra approval and the Board was never asked. Dropped here and re-derived
    # by apply_single_source_state below, against the ladder as it now stands.
    conn.execute("DELETE FROM pr_steps WHERE pr_id=? AND origin='single_source' "
                 "AND status='pending' AND seq>? AND NOT (seq=? AND stage=?)",
                 (pr_id, cur_seq) + _keep)
    existing = conn.execute(
        "SELECT id, seq, stage, status, esc_role, approver_user, "
        "COALESCE(origin,'ladder') AS origin FROM pr_steps "
        "WHERE pr_id=? ORDER BY seq", (pr_id,)).fetchall()
    # Every rung still here is one the value ladder may count on: §4.3 and §4.4
    # rungs are only ever ADDED and never removed, and the one control rung that
    # IS removable (Table 4's) was just dropped above if it is still ahead of the
    # request. What survives that DELETE has been signed or is being signed, so
    # the signature it stands for genuinely exists. Filtering by origin here
    # instead would append a SECOND cfo rung behind a deviation one.
    have = {r["stage"] for r in existing}
    max_seq = max([r["seq"] for r in existing] or [0])
    now = _now()
    # A send-back in force: the sender's rung must survive (it re-reviews the
    # change the kept signatures were not asked about), and the kept rungs do not
    # raise the floor (a value rung the new total needs is still added after them).
    sc = _sb_scope(row, existing) if row else None
    sender = (sc["seq"], sc["from_stage"]) if sc else None
    kept_ids = {r["id"] for r in _sb_kept(sc, existing)}
    # 1) prune future, still-pending value rungs that no longer qualify
    for r in existing:
        if r["stage"] in VALUE_STAGES and r["stage"] not in target \
           and r["status"] == "pending" and r["seq"] > cur_seq:
            # A rung placed by a CONTROL (§4.3 single source, §4.4 deviation)
            # is not a value rung and must survive a re-price. Without this,
            # anyone able to price a request could strip its escalations by
            # saving the same price again, and nothing was written down.
            if r["origin"] != "ladder" or (r["seq"], r["stage"]) == sender:
                continue
            conn.execute("DELETE FROM pr_steps WHERE id=?", (r["id"],))
            audit(conn, pr_id, "system", "ladder_rung_removed",
                  f"{stage_label(r['stage'])} dropped: the repriced value "
                  f"{_route_on:,.2f} EGP no longer requires it.")
    # 2) append any newly-required value rungs (in ladder order) after the last seq
    #    — with the same SoD escalation the submit-time ladder gets, because a
    #    value rung that only the requester could sign would deadlock identically.
    #    A rung the climb cannot resolve is still appended (removing it would drop
    #    a required financial approval) but stamped esc_role='' and reported to the
    #    Procurement admins, who can delegate or sign it.
    nxt = max_seq
    requester = row["requester"] if row else None
    _roles = stage_roles_map(conn)
    _chain = escalation_map(conn)
    # Same dual-role guard the submit-time climb uses, over the ladder as it will
    # stand: the rungs that survive above plus the ones being appended. `_busy`
    # adds whoever ALREADY signed a rung of this request — the dual-role rule can
    # never let them sign another one, so escalating onto them would deadlock.
    _live = [r["stage"] for r in existing
             if not (r["stage"] in VALUE_STAGES and r["stage"] not in target
                     and r["status"] == "pending" and r["seq"] > cur_seq
                     and (r["seq"], r["stage"]) != sender)]
    _esc = {r["stage"]: r["esc_role"] for r in existing}
    _holders = {s: stage_signers(conn, s, _csv_set(_esc.get(s)) or _roles.get(s) or ())
                for s in dict.fromkeys(_live + list(target))}
    _busy = {r["approver_user"] for r in existing
             if r["status"] in ("approved", "rejected") and r["approver_user"]}
    _floor = _ladder_floor([r for r in existing if r["id"] not in kept_ids], cur_seq)
    for s in target:
        if s not in have and C.ladder_rank(s) > _floor:
            nxt += 1
            e_role, e_from, why = _esc_columns(conn, s, requester, _roles, _chain,
                                               _holders=_holders, _busy=_busy)
            conn.execute(
                "INSERT INTO pr_steps (pr_id, seq, stage, status, approver_role, "
                "created_at, esc_role, esc_from, origin) VALUES (?,?,?,?,?,?,?,?,?)",
                (pr_id, nxt, s, "pending", stage_label(s), now,
                 "" if why == "no_superior" else e_role, e_from, "ladder"))
            if why == "escalated":
                audit(conn, pr_id, "system", "escalated_stage",
                      f"{stage_label(s)}: signing escalated from {e_from or '—'} to "
                      f"{e_role} — nobody who normally signs it may on this request "
                      f"(the originator, or they already signed another rung).")
            elif why == "no_superior":
                audit(conn, pr_id, "system", "escalation_blocked",
                      f"{stage_label(s)} joined the ladder after pricing, but nobody who "
                      f"normally signs it may on this request (the originator, or they "
                      f"already signed another rung) and no superior above that role has "
                      f"anyone free to sign it — the super admin can sign it in place, or a delegation or a second role holder is needed.")
                notify_users(conn, _proc_admins(conn), "critical",
                             "Approval stage cannot be signed",
                             f"{(row['pr_no'] if row else pr_id)}: {stage_label(s)} was "
                             f"added by pricing, but nobody who normally signs it may on "
                             f"this request ({requester} raised it, or the signer already "
                             f"signed another rung) and no superior above that role has "
                             f"anyone free to sign it.", link=_pr_link(pr_id))
    _resort_future_rungs(conn, pr_id, cur_seq)
    # The ladder's shape just changed, so the Table 5 letters move with it: the
    # rung that WAS the top (and so the Approve) is now a Review below the
    # director pricing pulled in.
    stamp_step_actions(conn, pr_id)


def _refuse_self_commercial(pr, user, what):
    """May this person perform a PURCHASING act on this request?

    Not if they raised it. The ladder has always refused a requester their own
    SIGNATURE; it never covered the commercial acts that decide what the
    signature is even for — the price, the quotes that satisfy the competitive
    rule, the waiver of that rule, the exchange rate the value routes on, and
    the order itself. Each of those lets the requester set the conditions their
    own request is judged by, which is the thing segregation of duties exists to
    prevent.

    An admin may still act, exactly as an admin may sign a stuck rung: a visible,
    audited act by somebody who is not the requester.

    Returns a refusal code, or None when it is allowed.
    """
    uname = (user or {}).get("username")
    if not uname or pr["requester"] != uname:
        return None
    role = (user or {}).get("role") or ""
    if role == "super_admin" or user_has_permission(user, "proc_admin"):
        return None
    log.info("refused self-%s on PR %s by %s", what, pr["id"] if "id" in pr.keys() else "?", uname)
    return "self_%s" % what

def price_pr(pr_id, prices, meta, user, ip=None, vendors=None, line_fields=None,
             discounts=None):
    """Purchasing enters commercial pricing for a request — the pricing gate.

    `vendors` maps pr_items.id -> the supplier for THAT line. It is set here
    rather than on the request form because naming a supplier is a sourcing
    decision, not a statement of need — the requester says what they want, and
    Purchasing decide who supplies it at the same moment they record what that
    supplier charges. A blank leaves the line on the request's header vendor,
    which is how every request raised before per-line vendors still behaves.

    `prices` maps pr_items.id -> unit_price; `meta` may carry tax_rate,
    payment_condition, vendor and currency (all Purchasing-owned) and the
    request discount as disc_type ('pct' | 'val') + disc_value; `discounts` maps
    pr_items.id -> (disc_type, disc_value) for a line's own discount. A key not
    given leaves that discount as it is. The line
    costs and PR total are recomputed, the PR is marked 'priced', and — if it is
    already circulating — the value-based approval rungs the new total requires
    are added to the ladder. Returns (ok, msg)."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] in ("approved", "po_issued", "in_transit",
                             "partially_received", "received", "closed", "cancelled"):
            return False, "locked"
        # Waiting for the CFO stage's monthly-budget decision: the value that
        # decision rests on may not move under it.
        if pr["status"] in ("budget_review", "deferred"):
            return False, "budget_locked"

        # --- segregation of duties on the PRICING GATE ------------------------
        # Pricing is not a signature, so the self-approval rule never covered it
        # — and pricing is the single most consequential commercial act in the
        # module: it decides the value the whole ladder routes on. A buyer who
        # raises a request and prices it himself has set his own threshold.
        #
        # An admin may still do it, exactly as an admin may sign a stuck rung;
        # that is a visible, audited act by somebody who is not the requester.
        _uname = (user or {}).get("username")
        _role = (user or {}).get("role") or ""
        _is_admin = _role == "super_admin" or user_has_permission(user, "proc_admin")
        if _uname and pr["requester"] == _uname and not _is_admin:
            return False, "self_pricing"

        # NOTE on the other half of this hole. Pricing early used to make the
        # warehouse rung a rubber stamp, because warehouse_revise() refused to
        # correct a quantity once a request carried money — so a buyer could
        # neutralise the store simply by pricing on arrival.
        #
        # Blocking early pricing was the wrong fix: it reorders how every buyer
        # works to defend a control that should defend itself. The right one is
        # that the warehouse can correct a quantity WHENEVER, and the ladder is
        # re-collected from the changed rung up. See warehouse_revise().

        # Foreign-currency guard (fail fast, before any write): a non-EGP PR must carry
        # a REAL exchange rate at pricing time. Otherwise egp_total() falls back to 1:1
        # and the entire value ladder (Finance/CFO/CEO) + the RFQ gate route on the raw
        # foreign figure — a 20,000 USD (~1,000,000 EGP) order would clear a mid-level
        # ladder. EGP requests are unaffected.
        eff_cur = str(meta.get("currency") or pr["currency"] or "EGP").strip().upper()
        if eff_cur != "EGP":
            eff_fx = meta.get("fx_rate")
            if str("" if eff_fx is None else eff_fx).strip() == "" and \
                    eff_cur == str(pr["currency"] or "EGP").strip().upper():
                eff_fx = pr["fx_rate"]   # blank box: the stored rate, only for the same currency
            if _valid_fx(eff_fx) is None:
                return False, "fx_required"
        before = _commercial_terms(conn, pr_id)
        sb_before = _sb_lines(conn, pr_id)
        # A new currency re-denominates every locked line's price (a rate-only
        # refresh stays allowed: the kept signers are told the total moved).
        if _sb_only(pr, _sb_scope_db(conn, pr)) and \
                eff_cur != str(pr["currency"] or "EGP").strip().upper():
            return False, "line_locked"
        items = conn.execute(
            # the stored last-order price / lead days too: without them a blank box (= clear) never cleared
            "SELECT id, qty, unit_price, vendor, last_order_price, lead_time_days "
            "FROM pr_items WHERE pr_id=? ORDER BY seq",
            (pr_id,)).fetchall()
        total = 0.0
        for it in items:
            up = prices.get(it["id"], prices.get(str(it["id"])))
            try:
                up = float(up)
                if not math.isfinite(up):
                    raise ValueError(up)
            except (TypeError, ValueError):
                up = float(it["unit_price"] or 0)   # keep existing if not supplied
            up = max(up, 0.0)
            est = round(float(it["qty"] or 0) * up, 2)
            conn.execute("UPDATE pr_items SET unit_price=?, est_cost=? WHERE id=?",
                         (up, est, it["id"]))
            moved = abs(up - float(it["unit_price"] or 0)) > 1e-9
            # The supplier for this line, if Purchasing named one. A key that was
            # not posted at all leaves the line alone; a key posted BLANK clears
            # it back to the header vendor, which is how a buyer un-splits a
            # request they had split across suppliers.
            if vendors:
                lv = vendors.get(it["id"], vendors.get(str(it["id"])))
                if lv is not None:
                    lv = str(lv).strip()[:120] or None
                    moved = moved or (lv or "") != (it["vendor"] or "")
                    conn.execute("UPDATE pr_items SET vendor=? WHERE id=?", (lv, it["id"]))
            if moved:
                # No longer the awarded quotation's figure; an award re-sets it after.
                conn.execute("UPDATE pr_items SET quote_id=NULL WHERE id=?", (it["id"],))
            # Purchasing's own two figures on the line (spec §2): what this part
            # cost the last time it was bought, and how long this supplier says
            # it takes. Same blank-is-not-zero rule as the warehouse rung — a
            # cleared box hands the figure back to the computed one, a typed 0 is
            # a statement. A key not posted at all leaves the line untouched.
            posted = (line_fields or {}).get(it["id"],
                                             (line_fields or {}).get(str(it["id"]))) or {}
            for col in ("last_order_price", "lead_time_days"):
                if col not in posted:
                    continue
                val = _wh_value(posted.get(col), "num")
                if val is _UNSET:
                    continue
                was = it[col] if col in it.keys() else None
                if _wh_same(was, val):
                    continue
                conn.execute("UPDATE pr_items SET %s=? WHERE id=?" % col,
                             (val, it["id"]))
            total += est
            # The line's own discount, when Purchasing posted one (blank = none).
            if discounts:
                dd = discounts.get(it["id"], discounts.get(str(it["id"])))
                if dd is not None:
                    kind = dd[0] if dd[0] in DISC_TYPES else None
                    _amt, val = disc_off(est, kind, dd[1])
                    conn.execute("UPDATE pr_items SET disc_type=?, disc_value=? WHERE id=?",
                                 (kind if val else None, val or None, it["id"]))
        total = round(total, 2)
        if "disc_type" in meta or "disc_value" in meta:
            kind = meta.get("disc_type") if meta.get("disc_type") in DISC_TYPES else None
            _v = disc_off(10 ** 15, kind, meta.get("disc_value"))[1]   # clamped to the subtotal below
            conn.execute("UPDATE pr_requests SET disc_type=?, disc_value=? WHERE id=?",
                         (kind if _v else None, _v or None, pr_id))
        _net = _reprice(conn, pr_id)
        if meta.get("disc_type") == "val":
            # Clamped once, as typed; _reprice keeps it as entered afterwards.
            conn.execute("UPDATE pr_requests SET disc_value=disc_amount WHERE id=? AND "
                         "disc_amount IS NOT NULL AND disc_value > disc_amount", (pr_id,))

        total = total if _net is None else _net

        sets = ["total=?", "pricing_status='priced'", "priced_at=?", "priced_by=?"]
        params = [total, _now(), (user or {}).get("username")]
        tax_rate = meta.get("tax_rate")
        if tax_rate is not None and str(tax_rate).strip() != "":
            sets.append("tax_rate=?"); params.append(float(tax_rate or 0))
        # FX rate (EGP per unit of the PR currency) — Purchasing may set it while
        # pricing so the value ladder below routes on the true EGP equivalent.
        fx_val = _valid_fx(meta.get("fx_rate"))
        if fx_val:
            sets.append("fx_rate=?"); params.append(fx_val)
        for col in ("payment_condition", "vendor", "currency"):
            val = meta.get(col)
            if val:
                sets.append(f"{col}=?"); params.append(val)
        params.append(pr_id)
        conn.execute("UPDATE pr_requests SET " + ", ".join(sets) + " WHERE id=?", params)
        # The lines follow the header vendor Purchasing just corrected — the ones
        # still carrying the OLD one, that is; a line deliberately pointed at
        # another supplier keeps its own. create_pr() seeds every line from the
        # header (the REQUESTER's suggestion), and the purchase order, its PDF
        # and the email now all resolve the supplier from the line. Without this
        # the order went to the company the requester guessed at instead of the
        # one Purchasing chose — worst on the maintenance auto-reorder bridge,
        # whose requests are unpriced by design and all pass through here.
        if meta.get("vendor") and meta["vendor"] != pr["vendor"]:
            conn.execute("UPDATE pr_items SET vendor=?, quote_id=NULL WHERE pr_id=? AND "
                         "(vendor IS NULL OR vendor='' OR vendor=?)",
                         (meta["vendor"], pr_id, pr["vendor"]))
        if _sb_locked(conn, pr, sb_before):
            conn.rollback()
            return False, "line_locked"

        if pr["status"] == "pending":
            _withdraw_signatures_on_changed_terms(
                conn, pr, before, (user or {}).get("username") or "system", ip,
                "Re-priced while approval was pending")
            _reconcile_value_ladder(conn, pr_id, pr["department"], total)
            # DOAM §4.4 — deviation grading runs HERE, immediately after the
            # value ladder is reconciled: the prices being graded are the ones
            # just entered, and the extra rungs sit on top of the value rungs
            # rather than being reshuffled by the reconcile that follows.
            apply_deviation_stages(conn, pr_id, pr)
            # DOAM Table 4 — budgeted or unbudgeted, decided on the value that
            # was just entered. LAST, so the L1 signature this may add is the
            # senior one at the top of the ladder rather than a rung the
            # directors sign after.
            apply_budget_state(conn, pr_id, ip=ip)
            apply_single_source_state(conn, pr_id, ip=ip)

        cur = meta.get("currency") or pr["currency"]
        audit(conn, pr_id, (user or {}).get("username"), "priced",
              f"Pricing entered by Purchasing — total {total:,.2f} {cur}", ip)
        notify_users(conn, _requester_people(conn, pr), "info", "Request priced",
                     f"{pr['pr_no']} has been priced by Purchasing and is moving "
                     f"through the approval ladder.", link=_pr_link(pr_id))
        conn.commit()
        from app.approvals import market_check
        market_check.enqueue_pr(pr_id)     # background market check; never raises
        return True, "priced"
    finally:
        conn.close()


# --------------------------------------------------------------------------
# approve / reject
# --------------------------------------------------------------------------
def _record_sign_event(conn, pr, step, decision, uname, signer_name, now, ip=None):
    """Immutable, publicly-verifiable record of one signature. The doc_hash
    anchors exactly what was signed; `code` is the handle printed on the PDF
    (…/procurement/verify/<code>). Best-effort: never blocks the decision."""
    try:
        code = secrets.token_urlsafe(9)
        payload = "|".join(str(x) for x in (
            pr["pr_no"], step["seq"], step["stage"], decision, uname,
            f"{float(pr['total'] or 0):.2f}", pr["currency"] or "", now))
        doc_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        conn.execute(
            """INSERT INTO pr_sign_events
               (code, pr_id, seq, stage, action, signer, signer_name, doc_hash, ip, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (code, pr["id"], step["seq"], step["stage"], decision, uname,
             signer_name, doc_hash, ip, now))
        return code
    except Exception:
        return None


def sign_events(pr_id):
    conn = get_db()
    try:
        return conn.execute(
            "SELECT * FROM pr_sign_events WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()
    finally:
        conn.close()


def verify_sign_code(code):
    """Public verification: look a signature event up by its printed code.
    Returns (event, pr) or (None, None)."""
    if not code or len(str(code)) > 40:
        return None, None
    conn = get_db()
    try:
        ev = conn.execute("SELECT * FROM pr_sign_events WHERE code=?", (str(code),)).fetchone()
        if not ev:
            return None, None
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (ev["pr_id"],)).fetchone()
        return ev, pr
    finally:
        conn.close()


def _at_or_past_pricing_gate(conn, pr_id, step):
    """True on Purchasing's rung and on every rung ABOVE it.

    The document gates (quotes, §4.4 memo) run from here up, not from the
    bottom: Purchasing owns both documents, so a rung below theirs could only
    block on something its signer cannot supply. Running them only ON the
    Purchasing rung was the other half of the mistake — price_pr stays open
    while a request circulates, so a request priced on plan, signed, then
    re-priced 40% over reached 'approved' with no memo and no third quote.
    """
    if step["stage"] == PRICING_GATE_STAGE:
        return True
    return bool(conn.execute(
        "SELECT 1 FROM pr_steps WHERE pr_id=? AND stage=? AND status='approved' "
        "LIMIT 1", (pr_id, PRICING_GATE_STAGE)).fetchone())




# --- send-back in force (pr_requests.sendback_scope) ---------------------------
# The line figures a send-back for chosen lines locks on every other line.
_SB_FIELDS = ("qty", "unit_price", "vendor", "disc_type", "disc_value", "item", "description")


def _sb_scope(pr, steps):
    """The send-back still in force on this request, or None: the stored JSON
    plus "seq", where the sender's rung sits NOW. Found by stage, the stored seq
    only breaking ties, because re-pricing re-sequences future rungs. Over once
    the request leaves pending or the sender's rung is no longer waiting."""
    raw = _pr_field(pr, "sendback_scope")
    if not raw or _pr_field(pr, "status") != "pending":
        return None
    try:
        sc = json.loads(raw)
    except ValueError:
        return None
    seqs = [s["seq"] for s in steps or []
            if s["stage"] == sc.get("from_stage") and s["status"] == "pending"]
    if not seqs:
        return None
    sc["seq"] = min(seqs, key=lambda q: abs(q - int(sc.get("from_seq") or 0)))
    return sc


def _sb_only(pr, sc):
    """The lines a send-back leaves open while every other one is locked, or {}
    when nothing is locked. The lock binds whoever it was sent back TO: once the
    request is home again at a rung that fills in the lines itself (Purchasing,
    the warehouse), all of them are open (owner, 2026-12-23: Procurement could
    not price the lines it had not sent back). A sender that only signs, such as
    the CFO, keeps the lock until it signs: the signatures between are kept."""
    inner = (sc or {}).get("inner")        # sent further back, for fewer lines
    if inner and (_pr_field(pr, "current_seq") or 0) <= inner["to_seq"]:
        return dict.fromkeys(inner["lines"], True)
    if not sc or (sc.get("from_stage") in (PRICING_GATE_STAGE,) + tuple(C.WAREHOUSE_STAGES)
                  and _pr_field(pr, "current_seq") == sc["seq"]):
        return {}
    return sc.get("lines") or {}


def _sb_scope_db(conn, pr):
    return _sb_scope(pr, conn.execute(
        "SELECT seq, stage, status FROM pr_steps WHERE pr_id=?", (pr["id"],)).fetchall())


def _sb_lines(conn, pr_id):
    """{line id: its _SB_FIELDS}, normalised so a no-op rewrite (NULL vs 0, a
    stray space, a type kept on a zero discount) is not read as a change."""
    out = {}
    for r in conn.execute("SELECT id, %s FROM pr_items WHERE pr_id=?"
                          % ", ".join(_SB_FIELDS), (pr_id,)).fetchall():
        v = {f: (round(float(r[f] or 0), 6) if f in ("qty", "unit_price", "disc_value")
                 else str(r[f] or "").strip()) for f in _SB_FIELDS}
        if not v["disc_value"]:
            v["disc_type"] = ""
        out[r["id"]] = v
    return out


def _sb_locked(conn, pr, before):
    """Did a line OUTSIDE a send-back for chosen lines change since `before`
    (_sb_lines taken ahead of the writes)? The caller then rolls back."""
    only = _sb_only(pr, _sb_scope_db(conn, pr))
    if not only:
        return False
    after = _sb_lines(conn, pr["id"])
    return any(str(i) not in only and after.get(i) != v for i, v in before.items())


def _sb_quote_locked(conn, pr, quote_id):
    """Would this quotation's line prices (as apply_chosen_quote carries them)
    move a line that a send-back for chosen lines locked? Read-only."""
    only = _sb_only(pr, _sb_scope_db(conn, pr))
    if not only:
        return False
    cur = _sb_lines(conn, pr["id"])
    rows = []
    for cols in (", disc_type, disc_value", ""):
        try:
            rows = conn.execute("SELECT pr_item_id, unit_price" + cols + " FROM "
                                "pr_quote_lines WHERE quote_id=?", (quote_id,)).fetchall()
            break
        except Exception:
            conn.rollback()
    for l in rows:
        v = cur.get(l["pr_item_id"])
        if v is None or str(l["pr_item_id"]) in only or l["unit_price"] is None:
            continue
        p = float(l["unit_price"])
        kind = l["disc_type"] if "disc_type" in l.keys() else None
        dv = disc_off(v["qty"] * p, kind, l["disc_value"] if "disc_type" in l.keys() else None)[1]
        if (abs(p - v["unit_price"]) > 1e-6 or abs(dv - v["disc_value"]) > 1e-6
                or (dv and kind != v["disc_type"])):
            return True
    return False


def _sb_kept(sc, steps):
    """Of `steps` (signed rungs), the ones a send-back in force keeps: between
    the rung it went back to and the sender's."""
    if not sc:
        return []
    return [s for s in steps if int(sc.get("to_seq") or 0) < s["seq"] < sc["seq"]]


def _sb_tell_kept(conn, pr, sc, kept, old, new):
    """A change made during a send-back leaves the kept signatures standing
    (owner, 2026-12-09); their signers are told what moved instead."""
    users = {s["approver_user"] for s in kept if s["approver_user"]}
    total = (" (total %s -> %s)" % (f"{old:,.2f}", f"{new:,.2f}")
             if abs(old - new) > 0.005 else "")
    seen = set()
    if users and total:  # the figures only to signers with a money view (no warehouse)
        steps = conn.execute("SELECT * FROM pr_steps WHERE pr_id=?", (pr["id"],)).fetchall()
        seen = {u for u in users if money_view(conn.execute(
            "SELECT * FROM users WHERE username=?", (u,)).fetchone(), pr, steps)}
    for group, extra in ((seen, total), (users - seen, "")):
        if group:
            notify_users(conn, group, "info",
                         "Changed while sent back: %s" % (pr["pr_no"] or "a request"),
                         "%s changed while it was sent back%s. Your approval stands; it "
                         "goes straight back to %s." % (
                             pr["pr_no"] or "This request", extra,
                             stage_label(sc["from_stage"])),
                         link=_pr_link(pr["id"]))


def sendback_view(pr, items, steps, show_money):
    """What the request page marks while a send-back is in force, or None:
    "lines" {line id: {"n": line no, "was": {field: earlier value shown}}} for
    the lines it was sent back for (only figures that moved; money only when
    `show_money`), "nums" their line numbers, "locked" the other lines' ids
    when it was sent back for chosen lines only."""
    sc = _sb_scope(pr, steps)
    if not sc:
        return None
    snap = sc.get("lines") or {}
    only = _sb_only(pr, sc)
    out = {"lines": {}, "nums": [], "locked": set(), "seq": sc.get("seq")}
    for n, it in enumerate(items or [], 1):
        if only and str(it["id"]) not in only:
            out["locked"].add(it["id"])
            continue
        old = snap.get(str(it["id"]))
        if old is None:
            if only:
                out["nums"].append(n)
            continue
        was = {}
        if abs(float(old.get("qty") or 0) - float(it["qty"] or 0)) > 1e-9:
            was["qty"] = "%g" % float(old.get("qty") or 0)
        for f in ("item", "vendor"):
            if str(old.get(f) or "").strip() != str(it[f] or "").strip():
                was[f] = old.get(f) or "—"
        if show_money:
            if abs(float(old.get("unit_price") or 0) - float(it["unit_price"] or 0)) > 1e-9:
                was["unit_price"] = "{:,.2f}".format(float(old.get("unit_price") or 0))
            ov, nv = float(old.get("disc_value") or 0), float(it["disc_value"] or 0)
            if abs(ov - nv) > 1e-9 or (ov and old.get("disc_type") != it["disc_type"]):
                was["disc"] = (("%g%%" % ov) if old.get("disc_type") == "pct"
                               else "{:,.2f}".format(ov)) if ov else "—"
        out["lines"][it["id"]] = {"n": n, "was": was}
        out["nums"].append(n)
    return out


def requester_can_fix(conn, pr):
    """Is there an active account to edit and submit it again? The maintenance
    auto-reorder raises requests under a name nobody signs in with."""
    return bool(conn.execute(
        "SELECT 1 FROM users WHERE username=? AND is_active=1 "
        "AND COALESCE(account_status,'active')='active'", (pr["requester"],)).fetchone())


def _return_to_requester(pr_id, reason, user, ip, lines):
    conn = get_db()
    try:
        pr = conn.execute("SELECT status, requester FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "pending":
            return False, "not_pending"
        at_gate = conn.execute(
            "SELECT 1 FROM pr_steps s JOIN pr_requests p ON p.id=s.pr_id AND p.current_seq=s.seq "
            "WHERE p.id=? AND s.stage=? AND s.status='pending'",
            (pr_id, PRICING_GATE_STAGE)).fetchone()
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM pr_items WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()]
        if not at_gate or not requester_can_fix(conn, pr):
            return False, "bad_target"
    finally:
        conn.close()
    want = {str(x).strip() for x in (lines or [])}
    nums = ["#%d" % n for n, i in enumerate(ids, 1) if str(i) in want]
    if nums:
        reason = "%s (%s)" % (reason, ", ".join(nums))
    ok, msg = act_on_step(pr_id, user, "reject", reason, ip=ip, returned=True)
    return ok, stage_label("requester") if ok else msg


def send_back(pr_id, to_seq, reason, user, ip=None, lines=None):
    """Send a request BACK to an earlier rung, with a reason.

    The only way back used to be rejection, which tears the whole ladder down
    and lands the request on the requester's desk — far too blunt when the
    problem is that one rung below got something wrong. A quantity the store
    mis-recorded does not need the Managing Director's signature collected
    again from scratch; it needs the store to look at it again.

    WHAT IT REOPENS: the chosen rung and the sender's own, nothing else. The
    signatures in between stay, so once the chosen rung signs again the request
    comes straight back to the sender (owner, 2026-12-09: the CFO sending a price
    back to Purchasing must not wait for every director again). A change made
    while it is back does not withdraw those kept signatures either; their
    signers are told (_withdraw_signatures_on_changed_terms, warehouse_revise),
    and a higher value rung the new total needs is still added on top.

    `lines` (pr_items ids) sends it back for those lines only: every other line
    is locked until it is back with the sender (_sb_only: price_pr, choose_quote, warehouse_revise,
    issue_from_stock refuse with "line_locked"). Either way the send-back is kept
    in pr_requests.sendback_scope, with the chosen lines' figures as they were,
    so the request page can show the sender what moved.

    BACKWARDS ONLY. Sending a request "back" to a rung above the current one
    would be a way to skip the rungs in between, which is the one thing the
    ladder exists to prevent.

    to_seq 0 is the REQUESTER, offered at the Procurement rung only (owner,
    2026-12-23). They have no rung to sign, so it is the reject path: they edit
    the request, submit it again, and the approvals start from the first rung.

    Returns (ok, msg).
    """
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    try:
        to_seq = int(to_seq)
    except (TypeError, ValueError):
        return False, "bad_target"
    if to_seq == 0:
        return _return_to_requester(pr_id, reason, user, ip, lines)
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "pending":
            return False, "not_pending"
        here = pr["current_seq"] or 0
        if to_seq >= here:
            return False, "not_backwards"
        if to_seq < 1:
            return False, "bad_target"

        cur = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, here)).fetchall()
        if not any(can_act_step(user, st) for st in cur):
            return False, "forbidden"

        target = conn.execute(
            "SELECT stage FROM pr_steps WHERE pr_id=? AND seq=? LIMIT 1",
            (pr_id, to_seq)).fetchone()
        if not target:
            return False, "no_such_rung"
        # Sent back again by the rung it was sent back TO (e.g. Purchasing -> Warehouse):
        # the first sender's lock and "was" figures stay; only its own lines may go on.
        prev = _sb_scope_db(conn, pr)
        nested = bool(prev) and here != prev["seq"]
        only = _sb_only(pr, prev) if nested else {}
        if only and not lines:
            lines = list(only)            # nothing ticked: back for the same lines it came for
        if only and not {str(x).strip() for x in lines} <= set(only):
            return False, "line_locked"

        reopened = conn.execute(
            "SELECT id, seq, stage, approver_user FROM pr_steps WHERE pr_id=? AND seq IN (?,?) "
            "ORDER BY seq", (pr_id, to_seq, here)).fetchall()
        conn.execute(
            "UPDATE pr_steps SET status='pending', approver_user=NULL, approver_name=NULL, "
            "approver_role=NULL, sig_png=NULL, acted_at=NULL, comment=NULL, "
            "escalated=0, escalated_at=NULL, escalated2_at=NULL "
            "WHERE pr_id=? AND seq IN (?,?)", (pr_id, to_seq, here))
        _forget_step_views(conn, [r["id"] for r in reopened])
        want = {str(x).strip() for x in (lines or [])}
        uname = (user or {}).get("username") or "system"
        scope = {"from_stage": next(st for st in cur if can_act_step(user, st))["stage"],
                 "from_seq": here, "to_seq": to_seq, "by": uname, "at": _now(),
                 "total": _commercial_terms(conn, pr_id)["grand"],
                 # only this request's own lines; their figures as they are now
                 "lines": {str(r["id"]): {k: r[k] for k in _SB_FIELDS + ("est_cost", "net_price")}
                           for r in conn.execute("SELECT * FROM pr_items WHERE pr_id=?",
                                                 (pr_id,)).fetchall()
                           if str(r["id"]) in want}}
        if nested:
            # shortcut: one inner level; a third send-back replaces the second's lines.
            outer = json.loads(pr["sendback_scope"])
            outer.pop("inner", None)
            if set(scope["lines"]) != set(outer.get("lines") or {}):
                outer["inner"] = {"to_seq": to_seq, "lines": list(scope["lines"])}
            scope = outer
        conn.execute("UPDATE pr_requests SET current_seq=?, sendback_scope=? WHERE id=?",
                     (to_seq, json.dumps(scope), pr_id))
        # the overdue clock restarts: it has only just landed back on this desk
        conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND seq=?",
                     (_now(), pr_id, to_seq))
        _clear_sign_prompts(conn, pr, cur)

        # the reopened rung is a sign prompt (Sign now, ?sign=1) — also alerts a signerless rung
        prompted = _prompt_rung(conn, pr, conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (pr_id, to_seq)).fetchall(),
            "%s was sent back to you for %s by %s: %s" % (
                pr["pr_no"] or "A request", stage_label(target["stage"]), uname, reason),
            exclude=(uname,))
        lost = [r for r in reopened if r["approver_user"]]
        audit(conn, pr_id, uname, "sent_back",
              "Sent back from %s to %s — %s%s"
              % (stage_label(cur[0]["stage"]), stage_label(target["stage"]), reason,
                 ("" if not lost else
                  " | withdrawn: " + ", ".join("%s (%s)" % (stage_label(r["stage"]),
                                                           r["approver_user"])
                                               for r in lost))), ip)
        # one notice per person: whoever got the sign prompt above is not told twice
        notify_users(conn, {r["approver_user"] for r in lost if r["approver_user"]}
                     .union(_requester_people(conn, pr)) - prompted, "warning",
                     "Sent back: %s" % (pr["pr_no"] or "a request"),
                     "%s sent this back to %s: %s" % (uname, stage_label(target["stage"]),
                                                      reason),
                     link=_pr_link(pr_id))
        conn.commit()
        return True, stage_label(target["stage"])
    finally:
        conn.close()


# What a rejected request may still go through (edit, pricing, quotes, RFQ, FX,
# single source, requester change, framework draw...): after any of them it is no
# longer the request that was rejected, so reopen_rejected() refuses it.
_REOPEN_BLOCKERS = ("edited", "priced", "fx_set", "single_source", "requester_changed",
                    "expenditure_kind_changed", "submitted", "cancelled", "disposed",
                    "warehouse_revised", "agreement_drawn", "agreement_released")


def reopen_rejected(pr_id, reason, user, ip=None, force=False):
    """Super admin (owner, 2026-12-06): put a REJECTED request back to pending at
    the rung that rejected it. Every signature below stays; the rejecting rung is
    reset to pending and its signers are prompted again; the immutable reject sign
    event stays on the record. A reject writes nothing else on the request, but
    while it was rejected the department budget and the 30-day aggregate stopped
    counting it, so a priced request is re-routed on today's figures (value
    ladder, DOAM Table 4 budget rung, single source) exactly as an FX change
    does; and the Item control rung is put in its current place.
    Refused once the request changed after the rejection, and for a request with
    framework-agreement lines (the reject released their ceiling, which other
    requests may since have drawn: resubmit those the normal way). Returns (ok, msg).
    force=True (owner, 2026-12-07, PR-2026-000043): the super admin reopens it even
    though it changed after the rejection; the changes are named in the audit event.
    It never overrides the framework-agreement refusal."""
    reason = (reason or "").strip()[:1000]
    if (user or {}).get("role") != "super_admin":
        return False, "forbidden"
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "rejected":
            return False, "not_rejected"
        if _pr_field(pr, "is_active", 1) == 0:
            return False, "retired"
        rj = conn.execute("SELECT * FROM pr_steps WHERE pr_id=? AND status='rejected'",
                          (pr_id,)).fetchall()
        ev = conn.execute("SELECT MAX(id) AS id FROM pr_events WHERE pr_id=? AND action='rejected'",
                          (pr_id,)).fetchone()
        if len(rj) != 1 or rj[0]["seq"] != pr["current_seq"] or not ev or ev["id"] is None:
            return False, "no_rejected_step"
        ph = ",".join("?" * len(_REOPEN_BLOCKERS))
        changed = [r["action"] for r in conn.execute(
            f"SELECT action FROM pr_events WHERE pr_id=? AND id>? AND (action IN ({ph}) "
            "OR action LIKE 'quote%' OR action LIKE 'rfq%') ORDER BY id",
            (pr_id, ev["id"]) + _REOPEN_BLOCKERS).fetchall()]
        if changed and not force:
            return False, "changed_since_reject"
        if conn.execute("SELECT 1 FROM pr_items WHERE pr_id=? AND agreement_line_id IS NOT NULL "
                        "LIMIT 1", (pr_id,)).fetchone():
            return False, "agreement_lines"
        step, uname, now = rj[0], user.get("username") or "system", _now()
        if conn.execute("UPDATE pr_requests SET status='pending', rejection_reason=NULL, "
                        "current_seq=? WHERE id=? AND status='rejected'",
                        (step["seq"], pr_id)).rowcount != 1:
            conn.rollback()
            return False, "not_rejected"
        conn.execute(
            "UPDATE pr_steps SET status='pending', approver_user=NULL, approver_name=NULL, "
            "approver_role=?, sig_png=NULL, acted_at=NULL, comment=NULL, escalated=0, "
            "escalated_at=NULL, escalated2_at=NULL, activated_at=? WHERE id=?",
            (stage_label(step["stage"]), now, step["id"]))
        _forget_step_views(conn, [step["id"]])
        if (_pr_field(pr, "pricing_status") or "") == "priced":   # re-route on today's figures
            _reconcile_value_ladder(conn, pr_id, pr["department"], pr["total"])
            apply_budget_state(conn, pr_id, ip=ip)
            apply_single_source_state(conn, pr_id, ip=ip)
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        label = stage_label(step["stage"])
        prompted = _prompt_rung(conn, pr, conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, step["seq"])).fetchall(),
            "%s was reopened for %s by %s: %s" % (pr["pr_no"] or "A request", label, uname, reason),
            exclude=(uname,))
        audit(conn, pr_id, uname, "reopened",
              "Reopened at %s — %s | rejection by %s withdrawn: %s%s" % (
                  label, reason, step["approver_user"] or "", step["comment"] or "",
                  (" | override: changed after the rejection (%s)"
                   % ", ".join(dict.fromkeys(changed))) if changed else ""), ip)
        notify_users(conn, _requester_people(conn, pr) - prompted, "info",
                     "Reopened: %s" % (pr["pr_no"] or "a request"),
                     "%s reopened this at %s: %s" % (uname, label, reason), link=_pr_link(pr_id))
        conn.commit()
        from app.approvals import item_control as IC
        IC.reorder_one(conn, pr_id)   # rejected in the pre-2026-12-06 order: put it right
        return True, label
    finally:
        conn.close()


def rungs_behind(steps, current_seq):
    """The rungs a request could be sent BACK to — everything below the live one.

    Takes the bundle's own steps rather than opening a connection: get_pr() has
    already read them, and the request page is the only caller. The chooser then
    offers real rungs of THIS request rather than a generic ladder — a request
    whose value never reached the CFO has no CFO rung to go back to.
    """
    try:
        here = int(current_seq or 0)
    except (TypeError, ValueError):
        return []
    out, seen = [], set()
    for st in steps or []:
        seq = st.get("seq") if isinstance(st, dict) else st["seq"]
        if not seq or seq >= here or seq in seen:
            continue
        seen.add(seq)
        stage = st.get("stage") if isinstance(st, dict) else st["stage"]
        who = (st.get("approver_user") if isinstance(st, dict)
               else st["approver_user"])
        out.append({"seq": seq, "stage": stage, "label": stage_label(stage),
                    "signed_by": who})
    return sorted(out, key=lambda r: r["seq"])

def hold_request(pr_id, reason, user, ip=None):
    """Park a request without killing it.

    Reject sends a request back to the requester and tears the ladder down; a
    hold keeps everything exactly where it is while something is sorted out — a
    specification query, a supplier who has gone quiet, a budget conversation.
    Before this, an approver with a question had only two moves: reject work that
    was not wrong, or sit on it silently. The second is worse, because the aging
    report cannot tell a request somebody is thinking about from one nobody has
    opened.

    The REASON is mandatory, for the same reason a rejection's is: a request
    parked with no explanation is indistinguishable from one forgotten.

    Returns (ok, msg).
    """
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "pending":
            return False, "not_pending"
        if (_pr_field(pr, "hold_reason") or "").strip():
            return False, "already_held"
        # Only somebody who could have SIGNED this rung may hold it. Otherwise a
        # hold is a way for anyone at all to freeze somebody else's request.
        cur = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, pr["current_seq"])).fetchall()
        if not any(can_act_step(user, st) for st in cur):
            return False, "forbidden"
        uname = (user or {}).get("username") or "system"
        conn.execute("UPDATE pr_requests SET hold_reason=?, held_by=?, held_at=? "
                     "WHERE id=?", (reason[:1000], uname, _now(), pr_id))
        audit(conn, pr_id, uname, "held",
              "Put ON HOLD at %s — %s" % (stage_label(cur[0]["stage"]), reason), ip)
        notify_users(conn, _requester_people(conn, pr), "warning",
                     "On hold: %s" % (pr["pr_no"] or "your request"),
                     "%s put this on hold: %s" % (uname, reason),
                     link=_pr_link(pr_id))
        conn.commit()
        return True, "held"
    finally:
        conn.close()


def resume_request(pr_id, note, user, ip=None):
    """Lift a hold and let the ladder move again.

    Deliberately open to anyone who could sign the rung, not only to whoever
    placed the hold: the person who parked it may be on leave, and a request
    nobody can unstick is worse than one nobody paused. Who resumed it, and why,
    is on the record.

    Returns (ok, msg).
    """
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        held = (_pr_field(pr, "hold_reason") or "").strip()
        if not held:
            return False, "not_held"
        cur = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, pr["current_seq"])).fetchall()
        if not any(can_act_step(user, st) for st in cur):
            return False, "forbidden"
        uname = (user or {}).get("username") or "system"
        conn.execute("UPDATE pr_requests SET hold_reason=NULL, held_by=NULL, "
                     "held_at=NULL WHERE id=?", (pr_id,))
        # the overdue clock (and its day-2 / day-4 reminders) restarts on release
        conn.execute("UPDATE pr_steps SET activated_at=?, escalated=0, escalated_at=NULL, "
                     "escalated2_at=NULL WHERE pr_id=? AND seq=? AND status='pending'",
                     (_now(), pr_id, pr["current_seq"]))
        audit(conn, pr_id, uname, "resumed",
              "Hold lifted — was: %s%s"
              % (held, (" | " + note.strip()) if (note or "").strip() else ""), ip)
        notify_users(conn, _requester_people(conn, pr), "info",
                     "Resumed: %s" % (pr["pr_no"] or "your request"),
                     "%s lifted the hold and the approvals are moving again." % uname,
                     link=_pr_link(pr_id))
        conn.commit()
        # held through the one-time Item control re-order (2026-12-06): do it now
        from app.approvals import item_control as IC
        IC.reorder_one(conn, pr_id)
        return True, "resumed"
    finally:
        conn.close()

def _reescalate_dual_role(conn, pr_id, pr, seq):
    """Re-route pending steps at this seq when all signers already acted.
    Keep requester-only stages on their existing submission escalation path.
    """
    steps = conn.execute("SELECT * FROM pr_steps WHERE pr_id=?", (pr_id,)).fetchall()
    busy = {s["approver_user"] for s in steps
            if s["status"] in ("approved", "rejected") and s["approver_user"]}
    escalated = []
    if not busy:
        return escalated
    _roles = stage_roles_map(conn)
    chain = escalation_map(conn)
    requester = pr["requester"]
    pending = [s for s in steps if s["status"] == "pending"]
    holders = {s["stage"]: stage_signers(conn, s["stage"], step_roles(s, _roles))
               for s in pending}
    for s in pending:
        if s["seq"] != seq:
            continue
        stage = s["stage"]
        roles = step_roles(s, _roles)
        people = holders[stage]
        free = people - {requester}
        if not people or not free or (free - busy):
            continue
        found, why = resolve_escalation(conn, stage, requester, _roles={stage: roles},
                                        _chain=chain, _holders=holders, _busy=busy)
        if why == "escalated":
            esc_role = ",".join(sorted(found))
            esc_from = _pr_field(s, "esc_from") or ",".join(sorted(roles))
            conn.execute("UPDATE pr_steps SET esc_role=?, esc_from=? WHERE id=?",
                         (esc_role, esc_from, s["id"]))
            escalated.append({"stage": stage, "esc_role": esc_role})
            audit(conn, pr_id, "system", "escalated_stage",
                  f"{stage_label(stage)}: signing escalated from {esc_from} to {esc_role} — "
                  f"everyone who may normally sign it already signed another rung of this "
                  f"request, and one person may not sign two rungs.")
        elif why == "no_superior":
            audit(conn, pr_id, "system", "escalation_blocked",
                  f"{stage_label(stage)} has no free signer because everyone eligible already "
                  f"signed another rung of this request and no superior has anyone free to sign.")
            notify_users(conn, _proc_admins(conn), "critical", "Approval stage cannot be signed",
                         f"{pr['pr_no']}: {stage_label(stage)} can only be signed by someone who "
                         f"already signed another rung of this request, and no superior above "
                         f"that role has anyone free to sign it.", link=_pr_link(pr_id))
    return escalated


def act_on_step(pr_id, user, decision, comment=None, ip=None, nv_review=None, returned=False):
    """Approve or reject the PR's current pending step.
    decision in {'approve','reject'}. Returns (ok, msg).
    nv_review: {"checks": [...], "note": str}, the new-supplier checklist
    (new_vendor.py), required only where that control asks for it.
    returned: a reject chosen as "send back to the requester"; only the notice differs."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "pending":
            return False, "not_pending"
        # A record retired from the register (dispose_pr) is out of the register
        # for every purpose, signing included — it was still signable all the
        # way to 'approved'. Only an explicit 0 blocks: a NULL is a pre-migration
        # row, not a retirement.
        if _pr_field(pr, "is_active", 1) == 0:
            return False, "retired"
        # A held request is still pending and still in every queue — that is the
        # point of a hold rather than a rejection — but nothing may be SIGNED
        # while the reason is unanswered. Resume it first; that is a visible,
        # audited act by a named person.
        if (_pr_field(pr, "hold_reason") or "").strip():
            return False, "on_hold"
        # current rung may hold several parallel steps; pick the one this user
        # is eligible for (a co-approver only acts on their own stage).
        cur_steps = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, pr["current_seq"])).fetchall()
        if not cur_steps:
            return False, "no_active_step"
        _roles = stage_roles_map(conn)     # reuse this transaction's connection
        # can_act_step, not can_act: a rung the ladder escalated (because the
        # requester is its only normal signer) is signed by the superior role.
        step = next((s for s in cur_steps if can_act_step(user, s, _roles=_roles)), None)
        if not step:
            return False, "forbidden"

        uname = user.get("username")

        # Segregation of Duties (P6). Two independence rules:
        #   (a) self-approval — the requester may never sign a stage of their own
        #       request: raising it IS their signature, so signing it again would
        #       collapse originator and approver into one person;
        #   (b) dual-role — one person may not sign two DIFFERENT stages of the
        #       same request (e.g. warehouse, then factory via a delegation): each
        #       rung must be an independent pair of eyes. Steps of a rejected +
        #       resubmitted PR are rebuilt from scratch, so old history rows never
        #       trip this check.
        # Platform admins (super_admin / proc_admin — the same predicate can_act
        # uses) are exempt while the 'sod_admin_exempt' setting is on (DB override
        # -> C.SOD_ADMIN_EXEMPT), so a small team can still operate the full
        # ladder. `_is_admin` is tested FIRST so the setting is only read for the
        # handful of admin signatures — same result, one fewer query for everyone.
        role = user.get("role")
        _is_admin = role == "super_admin" or user_has_permission(user, "proc_admin")
        # DOAM §3.4: "No person may approve a transaction that also names that
        # person as requestor or beneficiary." That one is absolute — it is the
        # single control standing between one account and a self-authorised
        # purchase, so NO setting and no admin role waives it. Only the
        # dual-role rule below stays waivable, because a genuinely small team
        # can have one person legitimately holding two ladder roles.
        # ...but only for an APPROVAL. The clause governs approving; rejecting
        # your own request is withdrawing it, which is legitimate and harmless.
        # Blocking that too stranded the request with nobody able to close it.
        # The one waiver is the admin's explicit, temporary allow_self_approval switch.
        if (decision == "approve" and pr["requester"] == uname
                and not bool_setting(conn, "allow_self_approval")):
            return False, "self_approval"
        # super_admin may sign several rungs of one request (full authority);
        # only the self-approval rule above still applies to them.
        # A return to the requester signs nothing, like every other send-back.
        if not returned and role != "super_admin" and not (
                _is_admin and bool_setting(conn, "sod_admin_exempt")):
            other = conn.execute(
                "SELECT 1 FROM pr_steps WHERE pr_id=? AND id!=? AND approver_user=? "
                "AND status IN ('approved','rejected') LIMIT 1",
                (pr_id, step["id"], uname)).fetchone()
            if other:
                return False, "dual_role"
            # the assignee of a pending Item control rung keeps their signature for
            # it: signing another rung first would leave theirs unsignable (dual role,
            # and only they may sign it) — unless nobody else can sign this one
            if (step["stage"] != C.ITEM_CONTROL_STAGE and conn.execute(
                    "SELECT 1 FROM pr_steps WHERE pr_id=? AND stage=? AND status='pending' "
                    "AND LOWER(COALESCE(assignee,''))=LOWER(?) LIMIT 1",
                    (pr_id, C.ITEM_CONTROL_STAGE, uname)).fetchone()
                    and _step_signers(conn, pr, step) - {uname}):
                return False, "dual_role"

        # Pricing gate: the purchasing stage cannot be signed off until Purchasing
        # has entered the commercial value. Approving it unpriced would let a
        # zero-value request slip past the value-based Finance / CFO / CEO rungs.
        if decision == "approve" and step["stage"] == PRICING_GATE_STAGE \
           and (pr["pricing_status"] or "priced") != "priced":
            return False, "needs_pricing"

        # RFQ gate: high-value orders need competitive quotes (or a recorded
        # single-source justification) before Purchasing signs off.
        if decision == "approve" and _at_or_past_pricing_gate(conn, pr_id, step):
            ok_rfq, rfq_msg = rfq_gate_check(conn, pr)
            if not ok_rfq:
                _quote_refusal_notice(conn, pr, step)
                return False, rfq_msg
            # The chosen supplier's own quotation file is what the price rests
            # on. Only a quote recorded before files were required can be here.
            if conn.execute("SELECT 1 FROM pr_quotes WHERE pr_id=? AND is_chosen=1 AND NOT "
                            + _Q_HAS_FILE + " LIMIT 1", (pr_id,)).fetchone():
                _quote_refusal_notice(conn, pr, step)
                return False, "chosen_quote_no_file"
            # A chosen quotation in another currency than the request was never
            # applied (apply_chosen_quote refuses a foreign quote with no rate),
            # so the value the ladder routed on is not the order. Sign nothing
            # against it until the quotation carries its rate and is applied.
            _ch = _chosen_quote(conn, pr_id)
            if _ch and _ch["currency"] != (C.currency_code(pr["currency"] or "EGP")
                                           or pr["currency"]):
                return False, "chosen_quote_not_applied"

        # Engineering gate (DOAM §6): a spares / MRO / workshop requisition needs
        # an Engineering-Head-signed justification before Procurement accepts it,
        # AT ANY VALUE. Enforced here because the Purchasing stage IS Procurement's
        # acceptance point. Automatic min/max replenishment is exempt — the DOAM
        # says so, and gating it would break the auto-reorder bridge.
        #
        # An EVALUATION that raises fails CLOSED: a control that stops working
        # silently because a query raised is worse than one that blocks.
        # A missing maintenance module is a different fact — no maintenance
        # module means no maintenance requisitions to gate, and freezing every
        # department's purchasing over an ImportError is not a safer failure,
        # it is a bigger one.
        if decision == "approve" and step["stage"] == PRICING_GATE_STAGE:
            try:
                from app.maintenance.eng_justification import ejr_gate_check
                items = conn.execute("SELECT * FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
                ok_ejr, ejr_msg = ejr_gate_check(conn, pr, items)
            except ImportError:
                ok_ejr, ejr_msg = True, "maintenance_module_absent"
            except Exception as exc:  # noqa: BLE001
                return False, f"ejr_check_failed:{type(exc).__name__}"
            if not ok_ejr:
                return False, ejr_msg

        # DOAM §4.4 — the justification memo (T&C-PUF-12). An order graded
        # off-plan collects extra signatures AND has to carry the memo those
        # signers are meant to read. Checked at Procurement's acceptance point,
        # beside the other document gates.
        if decision == "approve" and _at_or_past_pricing_gate(conn, pr_id, step):
            # …and the SAME reading of stock has to buy the SIGNATURES, not only
            # the memo. Grading ran once, at pricing, while this gate recomputes
            # from stock as it is now — so a delivery landing after pricing left
            # the buyer blocked for a memo, deviation_findings asking for a
            # Plant Director, and no rung and no audit row ever created. Re-run
            # the escalation here so both halves of §4.4 read the same numbers
            # at the same moment. Add-only and idempotent; committed straight
            # away because the escalation is a fact whether or not this
            # signature then goes through — the blocked case is precisely the
            # one where the rung must survive.
            if (pr["pricing_status"] or "priced") == "priced":
                apply_deviation_stages(conn, pr_id, pr)
                conn.commit()
            ok_memo, memo_msg = deviation_memo_gate(conn, pr_id, pr)
            if not ok_memo:
                return False, memo_msg

        # DOAM §4.1 tier 7 / §4.2 tier 4 — above BUSINESS_CASE_OVER the Board
        # signs "with a business case". Checked TWICE, and both are load-bearing:
        # at the Purchasing rung so an oversized request never even circulates
        # without one, and again at the Board rung because a request can be
        # RE-PRICED upward after Purchasing has already signed (price_pr stays
        # open while the request is pending) — the second check is the one that
        # catches the 5M order that became 12M on its way up the ladder.
        # CEO is the final rung; retain the historic Board document gate too.
        if decision == "approve" and step["stage"] in (PRICING_GATE_STAGE, "bod", "ceo"):
            ok_bc, bc_msg = business_case_gate(pr)
            if not ok_bc:
                return False, bc_msg

        # Control D: a first order from a new supplier at or above
        # newvendor_review_egp is signed at the first finance rung only with the
        # new-supplier checklist ticked (new_vendor.py).
        nv = nv_note = None
        if decision == "approve" and C.NEWVENDOR_REVIEW_REQUIRED:   # off: owner 2026-12-04
            from app.approvals import new_vendor as NV
            nv = NV.required_at(conn, pr, step)
            if nv:
                ok_nv, _nv_keys, nv_note = NV.parse_answers(nv_review)
                if not ok_nv:
                    return False, "newvendor_review_required"

        # Owner rule: a warehouse rung signs only once every line is classified
        # and every stock / new stock line has a proposed safety stock.
        if decision == "approve" and step["stage"] in C.WAREHOUSE_STAGES:
            miss = wh_fields_missing(conn.execute(
                "SELECT item, item_class, safety_stock FROM pr_items WHERE pr_id=? "
                "ORDER BY seq, id", (pr_id,)).fetchall())
            if miss:
                return False, "wh_fields_missing:" + ", ".join(miss)

        sig_png, sig_name = _user_sig(uname)
        now = _now()
        # lock the request row before any pr_steps row: the order backfill takes
        # them in, so the two never deadlock on PostgreSQL
        conn.execute("UPDATE pr_requests SET current_seq=current_seq WHERE id=?", (pr_id,))

        if decision == "reject":
            cur = conn.execute(
                "UPDATE pr_steps SET status='rejected', approver_user=?, approver_name=?, "
                "approver_role=?, comment=?, sig_png=?, acted_at=? WHERE id=? AND status='pending' "
                "AND seq=(SELECT current_seq FROM pr_requests WHERE id=? AND status='pending')",
                (uname, sig_name or user.get("full_name") or uname, user.get("role"),
                 comment, sig_png, now, step["id"], pr_id))
            if cur.rowcount == 0:  # someone else signed this step a moment ago
                conn.rollback()
                return False, "not_pending"
            _record_sign_event(conn, pr, step, "reject", uname,
                               sig_name or user.get("full_name") or uname, now, ip)
            conn.execute(
                "UPDATE pr_requests SET status='rejected', rejection_reason=?, "
                "sendback_scope=NULL WHERE id=?",
                (comment or f"Rejected at {stage_label(step['stage'])}", pr_id))
            audit(conn, pr_id, uname, "rejected",
                  f"{stage_label(step['stage'])} rejected: {comment or ''}", ip)
            _clear_sign_prompts(conn, pr, conn.execute(
                "SELECT * FROM pr_steps WHERE pr_id=? AND seq=?",
                (pr_id, step["seq"])).fetchall())
            if returned:
                notify_users(conn, _requester_people(conn, pr), "warning",
                             "Sent back: %s" % (pr["pr_no"] or "a request"),
                             "%s sent this back to %s: %s" % (uname, stage_label("requester"), comment),
                             link=_pr_link(pr_id))
            else:
                notify_users(conn, _requester_people(conn, pr), "warning", "Request rejected",
                             f"{pr['pr_no']} was rejected at {stage_label(step['stage'])}"
                             + (f": {comment}" if comment else "."), link=_pr_link(pr_id))
            conn.commit()
            return True, "rejected"

        # approve — DOAM Table 5: WHICH of R / A / E this signature is was decided
        # when the rung was written, and the trail records it as its own event
        # ('reviewed' / 'approved' / 'endorsed'), so a Review can be told from an
        # Approve by a query and not only by reading the sentence.
        act = step_action_of(step)
        sb = _sb_scope_db(conn, pr)
        cur = conn.execute(
            "UPDATE pr_steps SET status='approved', approver_user=?, approver_name=?, "
            "approver_role=?, comment=?, sig_png=?, acted_at=? WHERE id=? AND status='pending' "
                "AND seq=(SELECT current_seq FROM pr_requests WHERE id=? AND status='pending')",
            (uname, sig_name or user.get("full_name") or uname, user.get("role"),
             comment, sig_png, now, step["id"], pr_id))
        if cur.rowcount == 0:  # concurrent approve/reject won the race; don't double-sign
            conn.rollback()
            return False, "not_pending"
        if sb and step["stage"] == sb["from_stage"] and step["seq"] == sb["seq"]:
            # the sender has seen the fix and signed: the send-back is over
            conn.execute("UPDATE pr_requests SET sendback_scope=NULL WHERE id=?", (pr_id,))
        _record_sign_event(conn, pr, step, act, uname,
                           sig_name or user.get("full_name") or uname, now, ip)
        if nv:
            NV.record(conn, pr, step, nv, uname, sig_name or user.get("full_name") or uname,
                      nv_note, now, ip)
        audit(conn, pr_id, uname, C.STEP_ACTION_PAST[act],
              f"{stage_label(step['stage'])} {C.STEP_ACTION_PAST[act]} "
              f"({C.STEP_ACTION_CODE[act]}) — {C.STEP_ACTION_WHY[act]}"
              + (f" {comment}" if comment else ""), ip)
        _rung_roles = _csv_set(_pr_field(step, "esc_role")) or _roles.get(step["stage"], set())
        if role == "super_admin" and role not in _rung_roles:
            _record_in_place(conn, pr_id, step, _rung_roles, uname, ip)

        # Parallel rung: if co-approvers at this seq are still pending, wait.
        remaining = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, step["seq"])).fetchall()
        if remaining:
            escalated = _reescalate_dual_role(conn, pr_id, pr, step["seq"])
            # re-read: the re-escalation may have moved the co-pending rung to a superior
            _clear_sign_prompts(conn, pr, [step], keep=conn.execute(
                "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
                (pr_id, step["seq"])).fetchall())
            for r in escalated:
                _prompt_rung(conn, pr, [r],
                             f"{pr['pr_no']} needs your {stage_label(r['stage'])} approval.")
            conn.commit()
            return True, "partial"
        _clear_sign_prompts(conn, pr, [step])

        # Whole rung approved -> advance to the next rung (activate all its steps).
        nxt_seq = conn.execute(
            "SELECT MIN(seq) m FROM pr_steps WHERE pr_id=? AND seq>? AND status='pending'",
            (pr_id, step["seq"])).fetchone()["m"]
        if nxt_seq is not None:
            conn.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (nxt_seq, pr_id))
            # Monthly budget gate (owner 2026-12-14): the value is final once the
            # Purchasing rung is signed. Over the month -> the request waits for
            # the CFO stage at budget_review, its next rung NOT started yet.
            if step["stage"] == PRICING_GATE_STAGE and _monthly_gate(conn, pr_id, ip) == "review":
                conn.commit()
                return True, "budget_review"
            conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND seq=?",
                         (now, pr_id, nxt_seq))
            _reescalate_dual_role(conn, pr_id, pr, nxt_seq)
            nxt_rows = conn.execute(
                "SELECT * FROM pr_steps WHERE pr_id=? AND seq=?", (pr_id, nxt_seq)).fetchall()
            nxt_stages = [r["stage"] for r in nxt_rows]
            _prompt_rung(conn, pr, nxt_rows,
                         f"{pr['pr_no']} needs your "
                         f"{' + '.join(stage_label(s) for s in nxt_stages)} approval.")
            conn.commit()
            return True, "advanced"

        # last step approved -> PR approved, auto-generate a PO number
        po_no = doc_no("PO", pr_id)
        conn.execute(
            "UPDATE pr_requests SET status='approved', current_seq=0, approved_at=?, "
            "po_no=?, sendback_scope=NULL WHERE id=?", (now, po_no, pr_id))
        audit(conn, pr_id, uname, "fully_approved",
              f"All approvals complete. PO {po_no} drafted.", ip)
        # tell the requester it's approved, and purchasing that a PO is ready
        notify_users(conn, _requester_people(conn, pr), "info", "Request approved",
                     f"{pr['pr_no']} is fully approved. PO {po_no} drafted.", link=_pr_link(pr_id))
        notify_users(conn, eligible_approvers(conn, "purchasing"), "info", "PO ready to issue",
                     f"{pr['pr_no']} approved — issue PO {po_no}.", link=_pr_link(pr_id))
        conn.commit()
        return True, "approved"
    finally:
        conn.close()


def _unbudgeted_authority_given(pr_id, pr):
    """True when this request was ROUTED as unbudgeted and the L1 rung Table 4
    added for it has actually been signed.

    The note the L1 approver read says the spend "is not refused — it needs
    higher authority, not refusal". Refusing the PO afterwards contradicts the
    signature the control itself asked for. A request that reached 'approved'
    without ever being routed as unbudgeted (budget_state NULL or 'budgeted' —
    e.g. the budget was cut after approval) never got that signature, so the
    original block still applies to it.
    """
    if (_pr_field(pr, "budget_state") or "") not in ("no_budget", "over_budget"):
        return False
    conn = get_db()
    try:
        return conn.execute(
            "SELECT 1 FROM pr_steps WHERE pr_id=? AND origin='unbudgeted' "
            "AND status='approved' LIMIT 1", (pr_id,)).fetchone() is not None
    finally:
        conn.close()


def po_groups(items, pr):
    """Order lines grouped by the supplier whose document they belong on.

    A line with no vendor of its own belongs to the request's header vendor —
    which is every line of every request raised before per-line vendors existed.
    Insertion-ordered, so the FIRST line's vendor owns the primary PO (the number
    pr_requests.po_no keeps).

    Grouped on C.vendor_key (trimmed, case-folded) so 'Alphatex' and 'ALPHATEX'
    are one supplier and one document, as issue_rfqs already treats them; the
    first spelling seen is the one printed. Keys stay the DISPLAY name — the RFQ
    vendor list on the detail page reads them straight."""
    groups, first = {}, {}
    for it in items:
        d = it if isinstance(it, dict) else dict(it)
        v = (d.get("vendor") or _pr_field(pr, "vendor") or "").strip()
        name = first.setdefault(C.vendor_key(v), v)
        groups.setdefault(name, []).append(d)
    return groups


def _issue_po_rows(conn, pr_id, pr, base_no, user):
    """Write one pr_purchase_orders row per distinct vendor on the request.

    The first vendor keeps `base_no` — the number drafted at full approval and
    already quoted in the bell, the audit trail and every link — so a
    single-vendor request is numbered exactly as it is today. Later vendors hang
    off the same number (-2, -3 …): unique by construction, where a second
    id-based sequence through doc_no() would collide with the PO-YYYY-<pr id>
    numbers already in the register.

    Idempotent: rows already written are returned untouched."""
    existing = conn.execute(
        "SELECT * FROM pr_purchase_orders WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()
    if existing:
        return [dict(r) for r in existing]
    items = conn.execute("SELECT * FROM pr_items WHERE pr_id=? ORDER BY seq, id",
                         (pr_id,)).fetchall()
    groups = po_groups(items, pr) or {(_pr_field(pr, "vendor") or ""): []}
    try:
        rate = float(_pr_field(pr, "tax_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    cur_code, now = _pr_field(pr, "currency") or "EGP", _now()
    uname = (user or {}).get("username")
    rev = int(_pr_field(pr, "po_rev") or 0)
    head_sub = round(float(_pr_field(pr, "total") or 0), 2)
    rows = list(groups.items())
    # Single vendor -> the header total itself, so the document is byte-for-byte
    # what it prints today; only a split re-adds the lines per supplier.
    subs = [head_sub if len(rows) == 1 else round(sum(_amount(l) for l in lines), 2)
            for _v, lines in rows]
    # A request discount is shared across the suppliers' orders in proportion
    # to each order's net line value; the rounding residue goes to the PRIMARY
    # order so the orders still sum exactly to the request.
    if len(subs) > 1 and float(_pr_field(pr, "disc_amount") or 0) and sum(subs):
        f = head_sub / sum(subs)
        subs = [round(s * f, 2) for s in subs]
        subs[0] = round(head_sub - sum(subs[1:]), 2)
    taxes = [round(s * rate / 100.0, 2) for s in subs]
    # The orders must sum to the request they came from: three lines of 100.05 at
    # 14% round to 342.18 across three documents where pr_amounts() reports
    # 342.17, so the three suppliers' orders were a piastre more than the
    # requisition that authorised them. The residual goes to the PRIMARY order —
    # and only when the split genuinely ties to the request total, so no order is
    # ever given tax its own subtotal does not carry.
    if len(subs) > 1 and abs(sum(subs) - head_sub) < 0.005:
        taxes[0] = round(round(head_sub * rate / 100.0, 2) - sum(taxes[1:]), 2)
    out = []
    for n, ((vendor, _lines), sub, tax) in enumerate(zip(rows, subs, taxes), start=1):
        po_no = base_no if n == 1 else f"{base_no}-{n}"
        row = {"pr_id": pr_id, "po_no": po_no, "vendor": vendor or None,
               "currency": cur_code, "subtotal": sub, "tax": tax,
               "grand": round(sub + tax, 2), "rev": rev, "status": "issued",
               "issued_at": now, "issued_by": uname}
        c = conn.execute(
            """INSERT INTO pr_purchase_orders
               (pr_id, po_no, vendor, currency, subtotal, tax, grand, rev, status,
                issued_at, issued_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (pr_id, po_no, row["vendor"], cur_code, sub, tax, row["grand"], rev,
             "issued", now, uname))
        row["id"] = c.lastrowid
        out.append(row)
    from app.approvals import delivery as _delivery
    _delivery.stamp_promised(conn, pr, out)
    return out


def _pos_for(conn, pr):
    """Every purchase order issued for a request — the read-through helper.

    FALLBACK, not a migration: a request issued before the per-vendor split has
    no rows here and its one order lives in pr_requests.po_no, so it is
    synthesised on read. Historic rows are never rewritten."""
    pr_id = _pr_field(pr, "id")
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM pr_purchase_orders WHERE pr_id=? ORDER BY id",
            (pr_id,)).fetchall()]
    except Exception:
        conn.rollback()          # database predating the table
        rows = []
    if rows:
        return rows
    po_no = (_pr_field(pr, "po_no") or "").strip()
    if not po_no:
        return []
    amt = pr_amounts(dict(pr))
    return [{"id": None, "pr_id": pr_id, "po_no": po_no,
             "vendor": _pr_field(pr, "vendor"), "currency": _pr_field(pr, "currency"),
             "subtotal": amt["subtotal"], "tax": amt["tax"], "grand": amt["grand"],
             "rev": int(_pr_field(pr, "po_rev") or 0),
             "status": "issued" if _pr_field(pr, "status") != "approved" else "drafted",
             "issued_at": None, "issued_by": None}]


def split_order(conn, pr, po_id):
    """The purchase order an invoice or a payment on a SPLIT requisition belongs
    to. Returns (order_row, error).

    (None, None) means the requisition is NOT split — one supplier, so the
    request IS the order and every existing request-level cap already bounds it
    exactly as it did before per-line vendors existed. The caller then skips the
    per-order caps entirely and behaves bit-for-bit as before.

    (None, "po_required") means it IS split and the caller did not say which
    supplier's order the money is for. Fail closed: without it, one supplier can
    be billed and paid up to the combined value of every other supplier's
    order."""
    pos = _pos_for(conn, pr)
    if len(pos) < 2:
        return None, None
    try:
        want = int(po_id)
    except (TypeError, ValueError):
        return None, "po_required"
    po = next((p for p in pos if p.get("id") == want), None)
    if po and po.get("status") == "cancelled":
        return None, "po_cancelled"      # cancelled alone (delivery.cancel_po): owed nothing
    return (po, None) if po else (None, "po_required")


def _cancelled_grand(conn, pr_id):
    """Value of a split request's orders cancelled one by one (delivery.cancel_po):
    never owed, so never payable. 0 once every order is cancelled (cancel_pr)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(grand),0) s FROM pr_purchase_orders WHERE pr_id=? AND status='cancelled' "
        "AND EXISTS (SELECT 1 FROM pr_purchase_orders o2 WHERE o2.pr_id=? "
        "AND COALESCE(o2.status,'issued')<>'cancelled')", (pr_id, pr_id)).fetchone()
    return round(float(row["s"] or 0), 2)


def po_exposure(conn, pr, po):
    """What ONE purchase order has been billed and paid, and the most it may be.

    The same arithmetic three_way_match applies to a requisition, restricted to
    one order's vendor: ordered is the order's own grand total, received is its
    own lines, and the debit notes are the ones raised against its own supplier.
    Only a split requisition needs it — see split_order()."""
    pr_id, po_id = _pr_field(pr, "id"), po.get("id")
    vendor = (po.get("vendor") or "").strip()
    # Line matching uses the same supplier identity po_groups() grouped on and
    # the PDF filters on: a line counted INTO this order's subtotal must count as
    # received against it. The debit-note lookup below stays on the exact stored
    # name — it is a money ceiling, and SQL's LOWER() folds differently from
    # Python's for non-ASCII names.
    vkey = C.vendor_key(vendor)
    head = _pr_field(pr, "vendor")
    try:
        rate = float(_pr_field(pr, "tax_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    items = conn.execute(
        "SELECT vendor, received_qty, unit_price, net_price FROM pr_items WHERE pr_id=?",
        (pr_id,)).fetchall()
    received = round(sum(float(i["received_qty"] or 0) * net_unit_price(i)
                         for i in items
                         if C.vendor_key(i["vendor"] or head) == vkey), 2)
    received_grand = round(received * (1 + rate / 100.0), 2)

    def _sum(sql, *args):
        row = conn.execute(sql, args).fetchone()
        try:
            return round(float(row["s"] or 0), 2) if row else 0.0
        except (TypeError, ValueError):
            return 0.0

    invoiced = _sum("SELECT COALESCE(SUM(COALESCE(amount,0)+COALESCE(tax,0)),0) AS s "
                    "FROM pr_invoices WHERE pr_id=? AND po_id=?", pr_id, po_id)
    paid = _sum("SELECT COALESCE(SUM(COALESCE(amount,0)),0) AS s "
                "FROM pr_payments WHERE pr_id=? AND po_id=?", pr_id, po_id)
    # Keyed on the NAME, the way a PR names its supplier and the way
    # _record_return writes it.
    debit_open = _sum("SELECT COALESCE(SUM(COALESCE(total,0)),0) AS s FROM pr_returns "
                      "WHERE pr_id=? AND status='open' AND COALESCE(TRIM(vendor),'')=?",
                      pr_id, vendor)
    ordered = round(float(po.get("grand") or 0), 2)
    return {"ordered": ordered, "invoiced": invoiced, "paid": paid,
            "received_grand": received_grand, "debit_open": debit_open,
            "payable": round(max(0.0, min(received_grand, ordered - debit_open)), 2)}


def missing_master_vendors(pr_id):
    """The supplier names on a request (per line, else the header) with no vendor-master
    row: exactly what issue_po refuses as vendor_not_in_master, named for the message."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return []
        items = conn.execute("SELECT * FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
        known = {C.vendor_key(r["name"]) for r in conn.execute("SELECT name FROM proc_vendors").fetchall()}
        return [v for v in po_groups(items, pr) if C.vendor_key(v) and C.vendor_key(v) not in known]
    finally:
        conn.close()


def issue_po(pr_id, user, ip=None, force=False):
    """Mark an approved PR's PO as issued (purchasing action). When an explicit
    department budget exists and this PO would leave it exceeded, issuing is
    blocked unless an admin overrides (audited). Departments with no budget row
    configured are never blocked."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("approved",):
            return False, "not_approved"
        items = conn.execute("SELECT * FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
        from app.approvals import vendors as V
        state = {C.vendor_key(r["name"]): V.status_of(r) for r in conn.execute(
            "SELECT * FROM proc_vendors").fetchall()}
        for vendor in po_groups(items, pr):
            if not C.vendor_key(vendor):
                return False, "vendor_required"
            if state.get(C.vendor_key(vendor)) in ("pending", "blocked"):
                return False, "vendor_" + state[C.vendor_key(vendor)]
            if state.get(C.vendor_key(vendor)) != "approved":
                return False, "vendor_not_in_master"
    finally:
        conn.close()
    if C.BUDGET_CONTROL and not force and not _unbudgeted_authority_given(pr_id, pr):
        b = budget_status(pr["department"])   # PR already counted in 'spent' (approved)
        if b and b.get("amount") is not None and b.get("over"):
            return False, "over_budget"
    conn = get_db()
    try:
        # First write: of two presses only one claims the request, before any order row.
        if conn.execute("UPDATE pr_requests SET status='po_issued' WHERE id=? AND status='approved'",
                        (pr_id,)).rowcount != 1:
            conn.rollback()
            return False, "not_approved"
        if force:
            audit(conn, pr_id, (user or {}).get("username"), "po_override",
                  "PO issued with admin override (budget exceeded)", ip)
        pos = _issue_po_rows(conn, pr_id, pr, pr["po_no"] or doc_no("PO", pr_id), user)
        # The PRIMARY order's number stays on pr_requests.po_no: it is what every
        # screen, PDF link, report and the maintenance bridge resolve against.
        po_no = pos[0]["po_no"]
        conn.execute("UPDATE pr_requests SET po_no=? WHERE id=?", (po_no, pr_id))
        each = ", ".join(f"{p['po_no']} ({p['vendor'] or '—'})" for p in pos)
        audit(conn, pr_id, user.get("username"), "po_issued",
              f"PO {po_no} issued" if len(pos) == 1
              else f"{len(pos)} purchase orders issued, one per vendor: {each}", ip)
        notify_users(conn, _requester_people(conn, pr) | set(_perm_holders(conn, "proc_receive")),
                     "info", "Purchase Order issued",
                     f"{po_no} issued for {pr['pr_no']}." if len(pos) == 1
                     else f"{len(pos)} purchase orders issued for {pr['pr_no']}, "
                          f"one per vendor: {each}.", link=_pr_link(pr_id))
        conn.commit()
        return True, po_no
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Foreign currency (FX) + PO revisions
# --------------------------------------------------------------------------
def egp_total(pr):
    """EGP-equivalent total for a PR dict/row: total * fx_rate when the PR is in
    a foreign currency, else the total unchanged. Defensive on missing columns
    and bad values so ladder routing never crashes on a legacy row."""
    def _g(key):
        try:
            return pr.get(key) if isinstance(pr, dict) else pr[key]
        except (KeyError, IndexError):
            return None
    if pr is None:
        return 0.0
    try:
        total = float(_g("total") or 0)
    except (TypeError, ValueError):
        total = 0.0
    cur = str(_g("currency") or "EGP").strip().upper()
    if cur == "EGP":
        return round(total, 2)
    try:
        rate = float(_g("fx_rate") or 1)
    except (TypeError, ValueError):
        rate = 1.0
    if rate <= 0:
        rate = 1.0
    return round(total * rate, 2)


def set_fx(pr_id, rate, user, ip=None):
    """Purchasing sets the EGP conversion rate for a foreign-currency request so
    the EGP-based value thresholds route on the true equivalent. Locked once the
    request is approved or beyond (the signed ladder must never shift under a
    finished approval). While the PR is still pending, the value rungs (Finance /
    CFO / CEO) are reconciled against the NEW EGP-equivalent total — the rate is
    UPDATEd first, so _reconcile_value_ladder reads it in-transaction and the
    raw `total` it receives converts with the fresh rate. Returns (ok, msg)."""
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return False, "bad_rate"
    if not math.isfinite(rate) or rate <= 0:
        return False, "bad_rate"
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        # The rate decides the EGP figure every threshold is measured against:
        # 1.0 on a USD order routes it at a fiftieth of its value.
        _bad = _refuse_self_commercial(pr, user, "fx")
        if _bad:
            return False, _bad
        if str(pr["currency"] or "EGP").strip().upper() != "EGP" and _valid_fx(rate) is None:
            return False, "bad_rate"
        if pr["status"] in ("approved", "po_issued", "in_transit",
                            "partially_received", "received", "closed", "cancelled"):
            return False, "locked"
        # the rate moves the EGP value the CFO stage's budget decision rests on
        if pr["status"] in ("budget_review", "deferred"):
            return False, "budget_locked"
        before = _commercial_terms(conn, pr_id)
        conn.execute("UPDATE pr_requests SET fx_rate=? WHERE id=?", (rate, pr_id))
        uname = (user or {}).get("username")
        audit(conn, pr_id, uname, "fx_set",
              f"FX rate set to {rate:g} ({pr['currency'] or 'EGP'} -> EGP)", ip)
        if pr["status"] == "pending":
            _withdraw_signatures_on_changed_terms(
                conn, pr, before, uname or "system", ip, "FX rate changed while approval was pending")
            _reconcile_value_ladder(conn, pr_id, pr["department"], pr["total"])
            # The EGP figure just moved, so the budget verdict can have moved too.
            apply_budget_state(conn, pr_id, ip=ip)
            apply_single_source_state(conn, pr_id, ip=ip)
        conn.commit()
        return True, "fx_set"
    finally:
        conn.close()


def revise_po(pr_id, reason, user, ip=None):
    """Open a numbered revision on an issued Purchase Order: freeze the current
    order lines + total + PO number into pr_po_revisions (immutable history),
    bump po_rev, audit the reason and ring the bell. Only an issued or partially
    received order can be revised. Returns (True, new_rev) or (False, msg)."""
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("po_issued", "in_transit", "partially_received"):
            return False, "not_revisable"
        items = conn.execute(
            "SELECT id, item, qty, unit_price, est_cost, disc_type, disc_value, disc_amount "
            "FROM pr_items WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()
        snapshot = _json_dumps({
            "items": [dict(r) for r in items],
            "total": float(pr["total"] or 0),
            "discount": float(pr["disc_amount"] or 0),
            "po_no": pr["po_no"],
        })
        new_rev = int(pr["po_rev"] or 0) + 1
        uname = (user or {}).get("username")
        conn.execute(
            """INSERT INTO pr_po_revisions
               (pr_id, rev_no, reason, po_no, snapshot_json, created_by, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (pr_id, new_rev, reason, pr["po_no"], snapshot, uname, _now()))
        conn.execute("UPDATE pr_requests SET po_rev=? WHERE id=?", (new_rev, pr_id))
        audit(conn, pr_id, uname, "po_revised", f"PO revision {new_rev}: {reason}", ip)
        notify_users(conn, _requester_people(conn, pr) | set(_perm_holders(conn, "proc_receive")),
                     "info", "PO revised",
                     f"{pr['po_no']} (ref {pr['pr_no']}) revised — Rev {new_rev}: {reason}",
                     link=_pr_link(pr_id))
        conn.commit()
        return True, new_rev
    finally:
        conn.close()


def _record_grn(conn, pr_id, pr, lines, user, notes=None, reject_reason=None, email=True):
    """Allocate and persist ONE Goods Received Note for ONE receipt event.

    `lines` = [{item_id, item, ordered, accepted, quarantined}] for the lines that
    moved on THIS delivery. The number comes from the row id, so two partial
    receipts on the same PR get two different numbers — the old behaviour derived
    it from the PR number at print time and reprinted GRN-YYYY-NNNNNN forever.
    Returns (grn_id, grn_no)."""
    seq = (conn.execute("SELECT COUNT(*) c FROM pr_grn WHERE pr_id=?",
                        (pr_id,)).fetchone()["c"] or 0) + 1
    uname = (user or {}).get("username") or "system"
    # A rejected quantity rides in lines_json, not in a rollup column: the GRN PDF
    # and the detail page both read the lines anyway, and the money side of a
    # rejection lives on the debit note, which is its own document.
    cur = conn.execute(
        """INSERT INTO pr_grn (pr_id, seq, lines_json, accepted_qty, quarantined_qty,
           notes, received_by, created_at) VALUES (?,?,?,?,?,?,?,?)""",
        (pr_id, seq, _json_dumps(lines),
         round(sum(l["accepted"] for l in lines), 6),
         round(sum(l["quarantined"] for l in lines), 6),
         notes, uname, _now()))
    grn_id = cur.lastrowid
    grn_no = doc_no("GRN", grn_id)
    conn.execute("UPDATE pr_grn SET grn_no=? WHERE id=?", (grn_no, grn_id))

    excess = [l for l in lines if l["quarantined"] > 0]
    for l in excess:
        conn.execute(
            """INSERT INTO pr_grn_quarantine (pr_id, grn_id, item_id, item, ordered_qty,
               accepted_qty, qty, status, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,'quarantined',?,?)""",
            (pr_id, grn_id, l["item_id"], l["item"], l["ordered"], l["accepted"],
             l["quarantined"], uname, _now()))
    if excess:
        detail = ", ".join(f"{l['item']} +{l['quarantined']:g}" for l in excess)
        audit(conn, pr_id, uname, "over_delivery_quarantined",
              f"{grn_no}: over-delivery held in quarantine — {detail}")
        # Purchasing decides; the requester side is told once; never the booker
        buyers = set(_perm_holders(conn, "proc_purchasing")) - {uname}
        notify_users(conn, buyers, "warning", "Over-delivery awaiting decision",
                     f"{grn_no} ({pr['pr_no']}): {detail}. Not added to stock — accept or "
                     f"return it.", link=_pr_link(pr_id), email=email)
        notify_users(conn, _requester_people(conn, pr) - buyers - {uname},
                     "warning", "Over-delivery quarantined",
                     f"{pr['pr_no']}: the supplier delivered more than ordered "
                     f"({detail}). Held in quarantine on {grn_no}.", link=_pr_link(pr_id),
                     email=email)

    # Rejected AND surplus: goods the order never covered, refused at the door and
    # sent straight back. Recorded here rather than on a debit note because there
    # is nothing to debit — the supplier was never owed for them — and recorded
    # 'resolved' because the decision was taken on the spot: they left with the
    # driver, so offering "accept as free issue" would post stock that is gone.
    surplus = [l for l in lines if float(l.get("rejected_surplus") or 0) > 0]
    for l in surplus:
        conn.execute(
            """INSERT INTO pr_grn_quarantine (pr_id, grn_id, item_id, item, ordered_qty,
               accepted_qty, qty, status, resolution, resolved_by, resolved_at,
               created_by, created_at)
               VALUES (?,?,?,?,?,?,?,'resolved','rejected_surplus',?,?,?,?)""",
            (pr_id, grn_id, l["item_id"], l["item"], l["ordered"], l["accepted"],
             l["rejected_surplus"], uname, _now(), uname, _now()))
    if surplus:
        detail = ", ".join(f"{l['item']} {float(l['rejected_surplus']):g}"
                           for l in surplus)
        audit(conn, pr_id, uname, "surplus_rejected",
              f"{grn_no}: rejected over-delivery returned with the driver — {detail}"
              + (f" ({reject_reason})" if reject_reason else "")
              + ". No debit note: the order did not cover it.")
        notify_users(conn, _perm_holders(conn, "proc_purchasing"),
                     "warning", "Surplus delivery rejected",
                     f"{grn_no} ({pr['pr_no']}): {detail} was above the ordered quantity "
                     f"and was refused. Not stocked, not payable, no debit note.",
                     link=_pr_link(pr_id), email=email)
    return grn_id, grn_no


def _record_return(conn, pr_id, pr, lines, reason, user, grn_id=None):
    """Return-to-vendor + debit note for the lines REJECTED on one receipt.

    `lines` = [{item_id, item, qty, unit_price}] — the rejected quantities only.
    One row is both documents because they are one event: the goods go back and
    the supplier is debited for them. The debit-note number is allocated from the
    row id, exactly like a GRN number, so every return carries a distinct one.

    ONE ROW PER SUPPLIER, split exactly the way _issue_po_rows splits the order:
    the vendor is resolved from the REJECTED LINES, never from the header. Taking
    it from the header debited the header's supplier for goods a different
    supplier shipped — real money off the wrong payable, and the wrong ceiling in
    three_way_match. A request with one supplier still writes exactly one row.
    Returns [(return_id, dn_no), ...] — the primary first."""
    uname = (user or {}).get("username") or "system"
    try:
        rate = float(pr["tax_rate"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        rate = 0.0
    # Stripped, so the grouping key matches the one po_groups/_issue_po_rows use.
    head_vendor = (pr["vendor"] or "").strip() or None
    # Each rejected line belongs to the supplier its ORDER line names; a line
    # naming none belongs to the header vendor, which is every line of every
    # request raised before per-line vendors existed.
    groups = {}
    for l in lines:
        row = conn.execute("SELECT vendor FROM pr_items WHERE id=?",
                           (l.get("item_id"),)).fetchone()
        vendor = ((row["vendor"] if row else None) or head_vendor or "").strip() or None
        groups.setdefault(vendor, []).append(l)
    out = []
    for vendor, glines in groups.items():
        qty = round(sum(float(l["qty"]) for l in glines), 6)
        net = round(sum(float(l["qty"]) * float(l["unit_price"] or 0) for l in glines), 2)
        tax = round(net * rate / 100.0, 2)
        # The register id belongs to the HEADER's supplier and to no other. Every
        # reader (vendor_dues, the debit note, the payable ceiling) keys on the
        # NAME, so an unknown id is honest where a borrowed one is a lie.
        vendor_id = pr["vendor_id"] if vendor == head_vendor else None
        cur = conn.execute(
            """INSERT INTO pr_returns (pr_id, grn_id, vendor, vendor_id, lines_json, qty,
               net, tax, total, currency, reason, status, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'open',?,?)""",
            (pr_id, grn_id, vendor, vendor_id, _json_dumps(glines), qty,
             net, tax, round(net + tax, 2), pr["currency"] or "EGP", reason, uname, _now()))
        ret_id = cur.lastrowid
        dn_no = doc_no("DN", ret_id)
        conn.execute("UPDATE pr_returns SET dn_no=? WHERE id=?", (dn_no, ret_id))
        detail = ", ".join(f"{l['item']} {float(l['qty']):g}" for l in glines)
        audit(conn, pr_id, uname, "goods_rejected",
              f"{dn_no}: returned to {vendor or 'the supplier'} — {detail}"
              + (f" ({reason})" if reason else ""))
        # carries the amount, so Purchasing and Payables only — never the requester
        notify_users(conn, set(_perm_holders(conn, ("proc_purchasing", "proc_pay")))
                     - _requester_people(conn, pr) - {uname}, "warning",
                     "Goods rejected — debit note raised",
                     f"{dn_no} ({pr['pr_no']}): {detail} returned to "
                     f"{vendor or 'the supplier'}. Payable value reduced by "
                     f"{round(net + tax, 2):,.2f}.", link=_pr_link(pr_id))
        notify_users(conn, _requester_people(conn, pr) - {uname}, "warning",
                     "Goods rejected on receipt",
                     f"{pr['pr_no']}: {detail} rejected and returned to "
                     f"{vendor or 'the supplier'}. Debit note {dn_no}"
                     + (f" — {reason}" if reason else "") + ".", link=_pr_link(pr_id))
        out.append((ret_id, dn_no))
    return out


def get_return(ret_id):
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM pr_returns WHERE id=?", (ret_id,)).fetchone()
        return dict(r) if r else None
    except Exception:
        return None          # pre-migration database: no returns table yet
    finally:
        conn.close()


SETTLE_TYPES = ("credit_note", "replacement", "offset")


def settle_return(ret_id, user, ip=None, settle_type="", ref="", amount=None):
    """Mark a debit note settled — the supplier has credited it (or replaced the
    goods). Procurement's half of the story ends here: the dues drop off the
    vendor's outstanding balance and the payable ceiling rises back.

    Deliberately NOT a payment or a journal entry: what the credit was actually
    applied against is a finance-system question.

    Needs the supplier's document behind it: a credit note (number + amount),
    a replacement delivery (its delivery-note number) or an offset on an
    invoice (the invoice number + amount)."""
    settle_type = (settle_type or "").strip()
    ref = (ref or "").strip()[:120]
    if settle_type not in SETTLE_TYPES:
        return False, "settle_type_required"
    if not ref:
        return False, "settle_ref_required"
    amt = None
    if settle_type != "replacement":
        try:
            amt = float(amount)
        except (TypeError, ValueError):
            return False, "settle_amount_required"
        if not math.isfinite(amt) or amt <= 0:
            return False, "settle_amount_required"
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM pr_returns WHERE id=?", (ret_id,)).fetchone()
        if not r:
            return False, "not_found"
        if r["status"] != "open":
            return False, "already_settled"
        uname = (user or {}).get("username") or "system"
        conn.execute("UPDATE pr_returns SET status='settled', settled_by=?, settled_at=?, "
                     "settle_type=?, settle_ref=?, settle_amount=? WHERE id=?",
                     (uname, _now(), settle_type, ref, amt, ret_id))
        audit(conn, r["pr_id"], uname, "debit_note_settled",
              f"{r['dn_no']} settled by {settle_type} {ref}"
              + (f" ({amt:,.2f})" if amt is not None else "")
              + f" against {float(r['total'] or 0):,.2f}", ip)
        conn.commit()
        return True, r["dn_no"]
    finally:
        conn.close()


def vendor_dues(conn=None):
    """Open debit-note value per vendor NAME — what each supplier owes back for
    goods returned. Keyed by name because that is how a PR names its supplier.

    Pass a live `conn` to borrow it: list_vendors does, so rendering the Vendors
    screen stays one connection rather than two round trips on PostgreSQL."""
    own = conn is None
    conn = conn or get_db()
    try:
        rows = conn.execute(
            "SELECT vendor, COUNT(*) n, SUM(total) t FROM pr_returns "
            "WHERE status='open' GROUP BY vendor").fetchall()
    except Exception:
        return {}                # database predating the returns table
    finally:
        if own:
            conn.close()
    return {r["vendor"]: {"count": r["n"], "amount": round(float(r["t"] or 0), 2)}
            for r in rows if r["vendor"]}


def tolerance_qty(ordered):
    """The over-delivery a supplier may send without authorisation.

    DOAM §7.3.3 — 5% of quantity. The clause is already the three-way match's
    rule; an over-delivery is the same question asked at the gate instead of at
    the invoice, so it gets the same number rather than a second one that could
    drift away from it."""
    try:
        o = abs(float(ordered or 0))
    except (TypeError, ValueError):
        return 0.0
    return o * C.MATCH_QTY_TOLERANCE_PCT / 100.0


def resolve_quarantine(q_id, decision, user, ip=None):
    """Decide a quarantined over-delivery.

        return            send it back to the supplier
        accept_tolerance  keep it and PAY for it, within DOAM §7.3.3 tolerance
        accept            keep it as a FREE issue — no invoice, zero cost

    The three EXECUTE differently; they are not one UPDATE with different text.

    'accept_tolerance' is the one a buyer wants on an ordinary short over-ship:
    the excess is inside the 5%-of-quantity tolerance the three-way match already
    allows, so it joins received_qty and becomes payable like the rest of the
    line. Beyond that tolerance it is REFUSED and stays quarantined — the clause
    is the whole point, and a buyer waving through any quantity at full price is
    exactly what quarantine exists to stop.

    'accept' keeps the goods for nothing, so they must still land on the shelf —
    at zero unit cost, since the PO is not re-opened and nobody is invoicing for
    them. Recording it and posting nothing left the quantity physically in the
    building and in no stock record, permanently."""
    if decision not in ("return", "accept", "accept_tolerance"):
        return False, "bad_decision"
    conn = get_db()
    try:
        q = conn.execute("SELECT * FROM pr_grn_quarantine WHERE id=?", (q_id,)).fetchone()
        if not q:
            return False, "not_found"
        if q["status"] != "quarantined":
            return False, "already_resolved"
        allowed = tolerance_qty(q["ordered_qty"])
        if decision == "accept_tolerance" and float(q["qty"] or 0) > allowed + 1e-9:
            # Refused, not silently downgraded to a free issue: the buyer asked to
            # PAY for this, and an excess beyond the clause needs authorising, not
            # a different answer given quietly on their behalf.
            return False, "over_tolerance:%g:%g" % (float(q["qty"] or 0), allowed)
        uname = (user or {}).get("username") or "system"
        conn.execute(
            "UPDATE pr_grn_quarantine SET status='resolved', resolution=?, "
            "resolved_by=?, resolved_at=? WHERE id=?", (decision, uname, _now(), q_id))
        _how = {
            "return": "returned to the supplier",
            "accept": "accepted as a FREE issue, posted to stock at zero cost — "
                      "not payable",
            "accept_tolerance": "accepted WITHIN the DOAM §7.3.3 tolerance of "
                                "%g (5%% of %g ordered) — posted to stock at the "
                                "order price and payable on the invoice"
                                % (allowed, float(q["ordered_qty"] or 0)),
        }[decision]
        audit(conn, q["pr_id"], uname, "quarantine_resolved",
              f"Over-delivery of {q['item']} ({q['qty']:g}) — {_how}", ip)
        pr_id, item_id, qty = q["pr_id"], q["item_id"], float(q["qty"] or 0)
        if qty > 0 and decision in ("accept", "accept_tolerance"):
            _queue_stock_postings(conn, pr_id, "quar:%s" % q_id, {item_id: qty},
                                  free=(decision == "accept"))
        conn.commit()
    finally:
        conn.close()
    if qty > 0 and decision in ("accept", "accept_tolerance"):
        post_stock_postings(pr_id, user)
        from app.maintenance.procure_bridge import notify_ticket_parts_arrived
        notify_ticket_parts_arrived(pr_id)   # no-op unless the PR was raised from a ticket
    if decision == "accept_tolerance" and qty > 0:
        # Payable means RECEIVED: the three-way match and the payable ceiling both
        # read received_qty, so an excess kept and paid for has to be in it. Done
        # here rather than in receive_items because the quantity is deliberately
        # ABOVE the ordered figure, which that function caps.
        conn = get_db()
        try:
            conn.execute("UPDATE pr_items SET received_qty = "
                         "COALESCE(received_qty,0) + ? WHERE id=?", (qty, item_id))
            conn.commit()
        except Exception as exc:                                  # noqa: BLE001
            conn.rollback()
            log.warning("could not add accepted over-delivery to received_qty "
                        "on item %s: %s", item_id, exc)
        finally:
            conn.close()
    return True, decision



def mark_in_transit(pr_id, user, note=None, ip=None):
    """The supplier has dispatched the order: ON ORDER -> ON THE WAY.

    A status and nothing else. It moves no stock, touches no quantity and
    commits no money — a buyer telling the plant that the lorry has left is not
    a receipt, and must never be mistaken for one.

    Only an order that is actually on order can be dispatched. Going back is
    deliberately not offered here: if a delivery turns out not to have left,
    that is a conversation with the supplier, not a status toggle.
    """
    conn = get_db()
    try:
        # The whole row: _requester_people reads requester / source_module off it.
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "po_issued":
            return False, "not_on_order"
        conn.execute("UPDATE pr_requests SET status='in_transit' WHERE id=?", (pr_id,))
        uname = (user or {}).get("username") or "system"
        audit(conn, pr_id, uname, "marked_in_transit",
              "Order dispatched by the supplier — on the way"
              + (" (%s)" % note.strip() if (note or "").strip() else ""), ip)
        title = "On the way: %s" % (pr["pr_no"] or "your request")
        msg = ("The supplier has dispatched this order."
               + (" %s" % note.strip() if (note or "").strip() else ""))
        people = _requester_people(conn, pr)
        notify_users(conn, people, "info", title, msg, link=_pr_link(pr_id))
        # The receivers too, as issue_po tells them — bell only: the list is every
        # proc_receive holder ('*' roles included), not this request's receiver.
        notify_users(conn, set(_perm_holders(conn, "proc_receive")) - people, "info", title, msg,
                     link=_pr_link(pr_id), email=False)
        conn.commit()
        return True, "in_transit"
    finally:
        conn.close()


def pr_requester(conn, pr_id):
    row = conn.execute("SELECT requester FROM pr_requests WHERE id=?",
                       (pr_id,)).fetchone()
    return (row["requester"] if row else None) or ""

def receive_items(pr_id, receipts, user, notes=None, ip=None, post_stock=True,
                  rejects=None, reject_reason=None, suppliers=None, stock=None):
    """Record a line-level goods receipt. `receipts` = {item_id: qty_ACCEPTED_now},
    `rejects` = {item_id: qty_REJECTED_now}. Adds the accepted quantity to each
    line's received_qty (capped at ordered), then sets the PR status to 'received'
    (all lines fulfilled) or 'partially_received'.

    A REJECTED quantity is the other half of the same delivery and is deliberately
    the mirror image of an accepted one: it never touches received_qty, so it never
    counts as received, never reaches `effective` (the only thing that posts to
    stock), and leaves the line outstanding. It goes back to the supplier as a
    return with its own debit note (_record_return), and that debit note is what
    reduces the payable ceiling in three_way_match/add_payment — but only for the
    part of it the ORDER covers. A rejection beyond the ordered quantity is
    surplus the supplier sent uninvited: it is refused and quarantined, never
    debited, because there is nothing on this PO to debit it against.

    Anything delivered ABOVE the ordered quantity is NOT added to stock and NOT
    thrown away: it is written to pr_grn_quarantine with an explicit state and a
    notification. Every call allocates its own GRN number.

    post_stock=False when the CALLER books the stock itself (the warehouse door
    keeps roll/lot data the bridge cannot carry) — the PR bookkeeping, the GRN and
    the quarantine still happen here so both doors obey one rule. That caller passes
    stock(conn, {item_id: accepted}) -> (ok, msg): it books the stock on THIS
    transaction (no commit, no other connection), and its refusal undoes the receipt."""
    rejects = rejects or {}
    mails = []
    conn = get_db()
    try:
        # Same lock cancel_pr takes: a second receipt waits, then reads the first one's received_qty.
        conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr_id,))
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        # 'received' belongs here: a supplier sending MORE after the order is
        # closed out is the commonest over-delivery there is, and refusing it left
        # the operator with no door at all — the goods reached the shelf through
        # /warehouse/receive with no GRN and no quarantine. Outstanding is 0, so
        # the arithmetic below yields accepted=0 / over=everything and the whole
        # excess routes into quarantine without touching stock.
        if pr["status"] not in ("po_issued", "in_transit", "partially_received", "received"):
            return False, "not_receivable"
        items = conn.execute("SELECT * FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
        now = _now()
        any_recv = False
        # What actually entered the building, per line, AFTER capping at the
        # ordered quantity. This — not the raw form input — is what may be
        # posted onward into warehouse stock, otherwise typing "6" twice on a
        # 10-piece order books 10 but would inflate the spare stock by 12.
        effective = {}
        grn_lines = []
        reject_lines = []

        def _qty(src, iid):
            v = src.get(str(iid)) or src.get(iid) or 0
            try:
                return max(0.0, float(v))
            except (TypeError, ValueError):
                return 0.0

        # Lines of a supplier's order cancelled alone (delivery.cancel_po) are
        # owed by nobody: refuse the whole receipt rather than book against them.
        from app.approvals import delivery as _delivery
        dead = _delivery.cancelled_item_ids(conn, pr_id)
        if any(_qty(receipts, i) > 0 or _qty(rejects, i) > 0 for i in dead):
            return False, "po_cancelled"
        for it in items:
            add = _qty(receipts, it["id"])
            rej = _qty(rejects, it["id"])
            if add <= 0 and rej <= 0:
                continue
            ordered = float(it["qty"] or 0)
            if ordered <= 0:
                continue    # never book receipts against a zero-quantity line
            already = float(it["received_qty"] or 0)
            # already > ordered: an over-delivery bought within tolerance (resolve_quarantine).
            new_total = max(already, min(ordered, already + add))
            accepted = round(max(0.0, new_total - already), 6)
            # The excess is what the truncation used to swallow. It is recorded,
            # never stocked: `effective` (what goes to the store) stays capped.
            over = round(max(0.0, (already + add) - max(ordered, already)), 6)
            if accepted > 0:
                effective[it["id"]] = accepted
            # A rejection is split at the SAME ordered ceiling the acceptance is.
            # A debit note is money taken off THIS order, so only the part of the
            # rejection the order actually covers can be debited: 10 ordered, 13
            # delivered, 3 faulty means the supplier still delivered the 10 that
            # were bought and owes nothing back. Debiting the surplus withheld
            # payment for goods that WERE accepted, and made the same physical
            # delivery pay two different amounts depending on which box the clerk
            # typed in. The surplus goes where "they sent what we did not order"
            # already goes — quarantine, deliberately outside the payable sums.
            within = round(min(rej, max(0.0, ordered - already - accepted)), 6)
            surplus = round(rej - within, 6)
            conn.execute("UPDATE pr_items SET received_qty=? WHERE id=?", (new_total, it["id"]))
            # Who actually delivered, typed at the door — may differ from the order's
            # supplier. Recorded on the GRN only; debit notes/payables stay on the order.
            typed = str((suppliers or {}).get(str(it["id"])) or (suppliers or {}).get(it["id"]) or "").strip()[:120]
            grn_lines.append({"item_id": it["id"], "item": it["item"], "ordered": ordered,
                              "accepted": accepted, "quarantined": over, "rejected": rej,
                              "rejected_surplus": surplus,
                              "vendor": typed or (it["vendor"] or pr["vendor"] or "").strip() or None})
            if within > 0:
                reject_lines.append({"item_id": it["id"], "item": it["item"], "qty": within,
                                     "unit": it["unit"], "unit_price": net_unit_price(it)})
            any_recv = True
        if not any_recv:
            return False, "nothing_received"
        # recompute fulfilment
        items = conn.execute("SELECT id, qty, received_qty FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
        fully = all(float(i["received_qty"] or 0) >= float(i["qty"] or 0) for i in items
                    if i["id"] not in dead)
        new_status = "received" if fully else "partially_received"
        conn.execute(
            "UPDATE pr_requests SET status=?, received_at=?, received_by=?, "
            "receipt_notes=COALESCE(?, receipt_notes) WHERE id=?",
            (new_status, now if fully else pr["received_at"],
             user.get("username") if user else "system", notes, pr_id))
        grn_id, grn_no = _record_grn(conn, pr_id, pr, grn_lines, user, notes,
                                     reject_reason, email=mails)
        if reject_lines:
            _record_return(conn, pr_id, pr, reject_lines, reject_reason, user, grn_id)
        audit(conn, pr_id, user.get("username") if user else "system", "goods_received",
              ("Fully received" if fully else "Partial receipt") + f" — {grn_no}"
              + (f": {notes}" if notes else ""), ip)
        if effective:      # nothing accepted = a pure over-delivery, not a confirmation
            booker = (user or {}).get("username") or "system"
            buyers = set(_perm_holders(conn, "proc_purchasing")) - {booker}
            notify_users(conn, buyers, "info", "Goods received - record the invoice",
                         f"{pr['pr_no']}: {'full' if fully else 'partial'} receipt booked "
                         f"({grn_no}). Record the supplier invoice.", link=_pr_link(pr_id),
                         email=mails)
            notify_users(conn, _requester_people(conn, pr) - buyers - {booker}, "info",
                         "Delivery confirmed" if fully else "Partial delivery received",
                         f"{pr['pr_no']} fully received ({grn_no})." if fully else
                         f"{pr['pr_no']}: part of the order arrived ({grn_no}); the rest "
                         f"is still outstanding.", link=_pr_link(pr_id), email=mails)
        # PostgreSQL: a failed read that a helper above swallowed (the role cache, an email
        # lookup) has already rolled the shared connection back. Never stock without the receipt.
        if not conn.execute("SELECT 1 FROM pr_grn WHERE id=?", (grn_id,)).fetchone():
            conn.rollback()
            return False, "receipt_failed"
        if post_stock:
            _queue_stock_postings(conn, pr_id, "grn:%s" % grn_id, effective, grn_id=grn_id)
        elif stock and effective:      # last: the material stays locked only until the commit
            ok, msg = stock(conn, effective)
            if not ok:
                conn.rollback()
                return False, msg
        conn.commit()
        if post_stock:
            post_stock_postings(pr_id, user)
            # The ticket team hears about ANY accepted goods on a ticket-raised PR
            # (its line is usually free text with no spare link, so it is not tied
            # to a spare posting — and a page-load retry must not repeat the notice).
            if any(float(v or 0) > 0 for v in effective.values()) and                     str(pr["source_ref"] or "").startswith("ticket:"):
                from app.maintenance.procure_bridge import notify_ticket_parts_arrived
                notify_ticket_parts_arrived(pr_id)
        _send_queued(conn, mails)
        return True, ("received" if fully else "partial")
    except Exception:
        conn.rollback()      # PostgreSQL shares this connection: the error page would commit half a receipt
        raise
    finally:
        conn.close()


def _queue_stock_postings(conn, pr_id, ref, receipts, free=False, grn_id=None):
    """Write one pr_stock_postings row per received line, INSIDE the caller's GRN
    transaction, so a receipt can never commit without its stock postings queued.

    Dispatch is per LINE: a spare-linked line goes to maintenance spare stock,
    any other line of a non-maintenance PR to warehouse materials (resolved at post
    time — a lookup in another module's table must not risk poisoning this
    transaction on PostgreSQL). Maintenance-origin PRs never post to materials;
    a legacy bridge PR ('spare:<id>', no line links) posts every line to that spare."""
    pr = conn.execute("SELECT source_module, source_ref FROM pr_requests WHERE id=?",
                      (pr_id,)).fetchone()
    items = conn.execute("SELECT id, spare_id FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()
    has_links = any(it["spare_id"] for it in items)
    src = str(pr["source_ref"] or "")
    legacy = src.split(":", 1)[1] if src.startswith("spare:") else ""
    for it in items:
        try:
            qty = float(receipts.get(str(it["id"])) or receipts.get(it["id"]) or 0)
        except (TypeError, ValueError):
            continue
        if not qty > 0:
            continue
        if it["spare_id"]:
            target, target_id = "spare", it["spare_id"]
        elif pr["source_module"] == "maintenance":
            if has_links or not legacy.isdigit():
                continue
            target, target_id = "spare", int(legacy)
        else:
            target, target_id = "material", None
        conn.execute(
            "INSERT INTO pr_stock_postings "
            "(pr_id,grn_id,ref,item_id,target,target_id,qty,free,status,created_at) "
            "SELECT ?,?,?,?,?,?,?,?,'pending',? WHERE NOT EXISTS "
            "(SELECT 1 FROM pr_stock_postings WHERE ref=? AND item_id=? AND target=?)",
            (pr_id, grn_id, ref, it["id"], target, target_id, qty, int(free), _now(),
             ref, it["id"], target))


def _set_posting(sql, args):
    """One committed UPDATE on pr_stock_postings; returns rowcount."""
    conn = get_db()
    try:
        n = conn.execute(sql, args).rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def post_stock_postings(pr_id, user=None, manual=False):
    """Post this PR's queued stock rows (pending, or failed: auto retry stops after
    5 attempts, a manual retry does not). Never raises.

    A row is CLAIMED ('posting') in its own commit before the store is touched, and
    a 'posting' row is never retried, automatically or manually: if the process
    died after the store committed, retrying would post the same goods twice."""
    result = {"posted": 0, "failed": 0}
    actor = user or {"username": "system"}
    cap = "" if manual else " AND COALESCE(attempts,0)<5"
    eligible = ("(status IN ('pending','failed') OR "
                "(status='skipped' AND COALESCE(last_error,'no_matching_material')='no_matching_material'))" if manual
                else "status IN ('pending','failed')")
    selected = eligible.replace("status", "p.status").replace("last_error", "p.last_error")
    landed = {}      # imports.stock_unit_cost: the landed view once per receipt
    try:
        conn = get_db()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT p.*, COALESCE(i.net_price, i.unit_price) AS unit_price, i.item, "
                "r.pr_no, r.source_ref, r.currency, r.fx_rate "
                "FROM pr_stock_postings p LEFT JOIN pr_items i ON i.id=p.item_id "
                "JOIN pr_requests r ON r.id=p.pr_id WHERE p.pr_id=? "
                "AND " + selected + cap + " ORDER BY p.id",
                (pr_id,)).fetchall()]
        finally:
            conn.close()
        for row in rows:
            ok, err = False, ""
            try:
                if row["target"] == "material" and not row["target_id"]:
                    from app.warehouse.services import _match_material
                    conn = get_db()
                    try:
                        mat, reason = _match_material(conn, row["item"])
                    finally:
                        conn.close()
                    if not mat:
                        changed = _set_posting(
                            "UPDATE pr_stock_postings SET status=?, last_error=? WHERE id=? AND " + eligible,
                            ("failed" if reason == "ambiguous_material" else "skipped", reason, row["id"]))
                        if changed == 1 and reason == "ambiguous_material":
                            result["failed"] += 1
                            # Sweeps revisit failed rows; one warning per unresolved ambiguity is enough.
                            if row["last_error"] == "ambiguous_material":
                                continue
                            bell = None
                            try:
                                bell = get_db()
                                notify_users(bell, _perm_holders(bell, ("proc_purchasing", "proc_receive")),
                                             "warning", "Receipt not booked: ambiguous material",
                                             f"{row['pr_no']}: {row['item']}", link=_pr_link(pr_id))
                                bell.commit()
                            except Exception:
                                if bell is not None:
                                    bell.rollback()
                                log.warning("ambiguous material notification failed", exc_info=True)
                            finally:
                                if bell is not None:
                                    bell.close()
                        continue
                    row["target_id"] = mat["id"]
                if _set_posting(
                        "UPDATE pr_stock_postings SET status='posting', target_id=?, "
                        "attempts=COALESCE(attempts,0)+1 WHERE id=? "
                        "AND " + eligible + cap,
                        (row["target_id"], row["id"])) != 1:
                    continue      # another request claimed it
                price = 0.0 if row["free"] else float(row["unit_price"] or 0) * _pr_fx(row)
                if price and float(row["qty"]) > 0:
                    # Landed cost: unchanged unless the admin switched it on.
                    from app.approvals import imports as _imp
                    price = _imp.stock_unit_cost(row["pr_id"], row["item_id"], price, cache=landed)
                try:
                    if float(row["qty"]) < 0:
                        ok, err = _unpost(row, actor)
                    elif row["target"] == "spare":
                        from app.maintenance.services import receive_stock
                        source_ref = str(row["source_ref"] or "")
                        ticket_id = source_ref[7:] if source_ref.startswith("ticket:") else ""
                        skip_ticket = int(ticket_id) if ticket_id.isdecimal() else None
                        ok, err = receive_stock(int(row["target_id"]), row["qty"], price, actor,
                                                skip_ticket=skip_ticket)
                    else:
                        from app.warehouse.services import post_line_to_material
                        ok, err = post_line_to_material(row["target_id"], row["qty"], price,
                                                        row["pr_no"], actor)
                except Exception as exc:                          # noqa: BLE001
                    # Outcome unknown (the store may have committed): stay 'posting'
                    # so a person checks the store instead of a retry doubling it.
                    log.warning("stock posting %s crashed", row["id"], exc_info=True)
                    try:
                        get_db().rollback()   # the shared PG connection may be aborted
                    except Exception:
                        pass
                    _set_posting("UPDATE pr_stock_postings SET last_error=? WHERE id=?",
                                 (repr(exc)[:300], row["id"]))
                    result["failed"] += 1
                    continue
                _set_posting("UPDATE pr_stock_postings SET status=?, posted_at=?, "
                             "last_error=? WHERE id=?",
                             ("posted" if ok else "failed", _now() if ok else None,
                              None if ok else str(err)[:300], row["id"]))
                result["posted" if ok else "failed"] += 1
            except Exception:
                log.warning("stock posting row %s failed", row["id"], exc_info=True)
    except Exception:
        log.warning("stock postings failed for PR %s", pr_id, exc_info=True)
    return result


def stock_posting_issues(pr_id, statuses=("failed", "posting")):
    """Rows that have not reached stock and need a person: failed, or stuck mid-post."""
    if not statuses:
        return []
    try:
        conn = get_db()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT p.*, i.item FROM pr_stock_postings p "
                "LEFT JOIN pr_items i ON i.id=p.item_id "
                "WHERE p.pr_id=? AND p.status IN (" + ",".join("?" for _ in statuses) + ") ORDER BY p.id",
                (pr_id, *statuses)).fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def resolve_stuck_posting(pr_id, posting_id, outcome, note, user, ip=None):
    """A person checked the store for a row stuck in 'posting' (outcome unknown):
    record what they found. Never touches stock; 'failed' lets a manual retry run."""
    if outcome not in ("posted", "failed"):
        return False, "bad_outcome"
    note = (note or "").strip()
    if not note:
        return False, "note_required"
    conn = get_db()
    try:
        cur = conn.execute(
            "UPDATE pr_stock_postings SET status=?, posted_at=?, last_error=? "
            "WHERE id=? AND pr_id=? AND status='posting'",
            (outcome, _now() if outcome == "posted" else None,
             None if outcome == "posted" else ("Resolved manually: " + note)[:300],
             posting_id, pr_id))
        if cur.rowcount == 0:
            return False, "not_stuck"
        row = conn.execute(
            "SELECT p.target, p.qty, i.item FROM pr_stock_postings p "
            "LEFT JOIN pr_items i ON i.id=p.item_id WHERE p.id=?", (posting_id,)).fetchone()
        audit(conn, pr_id, (user or {}).get("username") or "system", "stock_posting_resolved",
              f"{row['item'] or '-'} -> {row['target']} x{float(row['qty'] or 0):g}: "
              f"marked {outcome} after checking the store - {note}", ip)
        conn.commit()
        return True, outcome
    finally:
        conn.close()


def _due_date(payment_condition, base_date):
    """Compute an invoice due date from the payment terms (Net 15/30/60)."""
    import re
    from datetime import datetime, timedelta
    m = re.search(r"net\s*(\d+)", (payment_condition or "").lower())
    if not m:
        return None
    try:
        d = datetime.strptime(str(base_date)[:10], "%Y-%m-%d")
        return (d + timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")
    except Exception:
        return None


def _invoice_supplier(conn, pr, po):
    """vendor_key of the supplier an invoice bills: its split order's vendor, else
    the request's single order, else the request's header vendor."""
    if po is None:
        pos = _pos_for(conn, pr)
        po = pos[0] if len(pos) == 1 else None
    return C.vendor_key((po or {}).get("vendor") or _pr_field(pr, "vendor") or "")


def add_invoice(pr_id, data, user, filename=None, content_type=None, content_b64=None, ip=None):
    """Record a vendor invoice, then (re)run the 3-way match for the PR.

    On a requisition SPLIT across suppliers the invoice must say WHICH order it
    bills (`data["po_id"]`), and it may not bill that order for more than the
    order is worth. Without that, one supplier's invoice could be accepted up to
    the combined value of every other supplier's order — the request-level
    ceiling bounds the three together, not one against its own. A single-supplier
    request has no order to choose and is bounded exactly as it always was."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        # invoices only make sense once the request is an actual order
        if pr["status"] not in ("approved", "po_issued", "in_transit",
                                "partially_received", "received", "closed"):
            return False, "not_invoicable"
        if not _money(data.get("amount")) or _money(data.get("tax")) is None:
            return False, "bad_amount"
        po, po_err = split_order(conn, pr, data.get("po_id"))
        if po_err:
            return False, po_err
        if po is not None:
            ex = po_exposure(conn, pr, po)
            gross = round(float(data.get("amount") or 0) + float(data.get("tax") or 0), 2)
            tol = C.match_tolerance_value(ex["ordered"], fx_rate=_pr_fx(pr)) \
                if C.DOAM_IN_FORCE else max(1.0, ex["ordered"] * 0.01)
            if ex["invoiced"] + gross > ex["ordered"] + tol:
                return False, "exceeds_po"
        inv_no = (data.get("invoice_no") or "").strip()
        if inv_no:
            # Dedup on (resolved order supplier, normalized invoice number) across all PRs.
            # Normalized in Python: SQLite's LOWER() folds ASCII only, so a SQL
            # filter would let a non-ASCII number through on SQLite.
            # shortcut: scans every invoice number, add a normalized column if this grows large.
            norm = inv_no.lower()
            candidates = [r for r in conn.execute(
                "SELECT pr_id, po_id, invoice_no FROM pr_invoices "
                "WHERE invoice_no IS NOT NULL AND COALESCE(status,'') != 'void'").fetchall()
                if (r["invoice_no"] or "").strip().lower() == norm]
            mine = _invoice_supplier(conn, pr, po)
            seen = {}
            for r in candidates:
                if r["pr_id"] not in seen:
                    row = conn.execute("SELECT * FROM pr_requests WHERE id=?",
                                       (r["pr_id"],)).fetchone()
                    seen[r["pr_id"]] = dict(row) if row else None
                opr = seen[r["pr_id"]]
                if not opr:
                    continue
                that_po = next((p for p in _pos_for(conn, opr) if p.get("id") == r["po_id"]),
                               None) if r["po_id"] is not None else None
                if _invoice_supplier(conn, opr, that_po) == mine:
                    return False, "duplicate_invoice"
        now = _now()
        conn.execute(
            """INSERT INTO pr_invoices (pr_id, po_id, invoice_no, invoice_date, amount, tax,
               currency, status, filename, content_type, content_b64, notes, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pr_id, (po or {}).get("id"),
             data.get("invoice_no"), data.get("invoice_date") or _today(),
             float(data.get("amount") or 0), float(data.get("tax") or 0),
             data.get("currency") or pr["currency"] or "EGP", "received",
             filename, content_type, content_b64, data.get("notes"),
             user.get("username") if user else "system", now))
        # set a due date from the payment terms if not already set
        due = _due_date(pr["payment_condition"], data.get("invoice_date") or _today())
        if due and not pr["due_date"]:
            conn.execute("UPDATE pr_requests SET due_date=? WHERE id=?", (due, pr_id))
        audit(conn, pr_id, user.get("username") if user else "system", "invoice_added",
              f"Invoice {data.get('invoice_no')} @ {data.get('amount')}", ip)
        conn.commit()
    finally:
        conn.close()
    match = three_way_match(pr_id) or {}   # refresh cached match
    _notify_invoice(pr_id, (data.get("invoice_no") or "").strip() or "invoice",
                    (user or {}).get("username") or "system", match)
    return True, ""


def _notify_invoice(pr_id, inv_no, recorder, match):
    """Payables hear an invoice is in; a failed 3-way match also goes to whoever
    recorded it and to Purchasing. Amounts stay inside Purchasing/Finance."""
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        bad = match.get("status") == "mismatch"
        told = set()
        if bad:
            told = (set(_perm_holders(conn, "proc_purchasing")) | {recorder}) - {"system"}
            notify_users(conn, told, "warning", "3-way match mismatch",
                         f"{inv_no} on {pr['pr_no']} does not match the order and receipt: "
                         + ("; ".join(match.get("flags") or []) or "check the lines")[:600],
                         link=_pr_link(pr_id))
        notify_users(conn, set(_perm_holders(conn, "proc_pay")) - told - {recorder},
                     "warning" if bad else "info", "Invoice ready for payment",
                     f"{inv_no} recorded on {pr['pr_no']}"
                     + (" — the 3-way match FAILED, check it before paying." if bad else
                        " and matched to the order and receipt."), link=_pr_link(pr_id))
        conn.commit()
    finally:
        conn.close()


def three_way_match(pr_id):
    """Compare ORDERED (PO) vs RECEIVED (GRN) vs INVOICED. Returns a dict with
    per-check verdicts and flags, and caches it on the latest invoice."""
    bundle = get_pr(pr_id)
    if not bundle:
        return None
    bundle["invoices"] = [iv for iv in bundle["invoices"] if iv.get("status") != "void"]
    pr, items = bundle["pr"], bundle["items"]
    amt = pr_amounts(pr)
    ordered_grand = amt["grand"]
    # A supplier's order cancelled alone (delivery.cancel_po) is owed nothing:
    # its lines and value leave the match, as they leave add_payment's cap.
    from app.approvals import delivery as _delivery
    conn = get_db()
    try:
        dead = _delivery.cancelled_item_ids(conn, pr_id)
        if dead and len(dead) < len(items):      # all dead = cancel_pr: match as before
            ordered_grand = round(ordered_grand - _cancelled_grand(conn, pr_id), 2)
            items = [i for i in items if i["id"] not in dead]
    finally:
        conn.close()
    ordered_qty = sum(float(i["qty"] or 0) for i in items)
    received_qty = sum(float(i["received_qty"] or 0) for i in items)
    received_value = round(sum(float(i["received_qty"] or 0) * net_unit_price(i)
                               for i in items), 2)
    invoiced = round(sum(float(iv["amount"] or 0) + float(iv["tax"] or 0)
                         for iv in bundle["invoices"]), 2)          # gross (with tax)
    invoiced_net = round(sum(float(iv["amount"] or 0) for iv in bundle["invoices"]), 2)  # pre-tax

    # DOAM §7.3.3: "within tolerance of 2% of value or 500 EGP ... whichever is
    # greater". The floor is the binding half on a small invoice — on 1,000 EGP,
    # 2% is 20 and the DOAM allows 500. The old flat 1% with a 1-unit floor was
    # therefore both too tight on small invoices and too loose on large ones.
    # MATCH_TOLERANCE_ABS is 500 EGP, but every figure here is in the PR's own
    # currency, so applying it raw gave a USD order a 500 USD tolerance — on a
    # 1,000 USD PO at fx 50 that is 25,000 EGP, fifty times the rule, and a
    # 1,450 USD invoice on a 1,000 USD PO came back "matched" with no flags.
    # Convert the EGP floor into the PR's currency instead of converting every
    # amount: one division, and the percentage half needs no conversion because
    # a ratio is currency-agnostic.
    _fx = _pr_fx(pr)
    tol = C.match_tolerance_value(ordered_grand, fx_rate=_fx) if C.DOAM_IN_FORCE \
        else max(1.0, ordered_grand * 0.01)
    # ...and the QUANTITY half of the same clause ("or 5% of quantity"), which
    # until now was a constant with no reader at all: the match compared value
    # only, so 4 units short of 100 and 40 units short of 100 were both simply
    # "short", and neither had a number the payment side could act on.
    qty_pct = C.MATCH_QTY_TOLERANCE_PCT if C.DOAM_IN_FORCE else 0.0
    qty_tol = ordered_qty * qty_pct / 100.0    # display only — see qty_ok below
    flags = []
    # The shortfall is stated in BOTH units and money: the units are what the
    # tolerance is measured in, the money is what add_payment caps against.
    short_qty = round(max(0.0, ordered_qty - received_qty), 6)
    received_grand = round(received_value * (1 + amt["tax_rate"] / 100.0), 2)
    short_value = round(max(0.0, ordered_grand - received_grand), 2)
    # Goods rejected on receipt and sent back: an open debit note is value the
    # supplier owes us, so it comes off what this PO can still be paid.
    #
    # min(), NOT a subtraction from received_grand: a rejection on receipt shows
    # up TWICE — the quantity is missing from received_qty AND it carries a debit
    # note — and they are two views of the same units, so subtracting both would
    # deduct the rejection twice. The ceiling is the tighter of "what actually
    # arrived and stayed" and "the order less what the supplier owes back"; a
    # return raised AFTER a line was fully received is caught by the second half.
    debit_open = round(sum(float(r.get("total") or 0) for r in (bundle.get("returns") or [])
                           if (r.get("status") or "open") == "open"), 2)
    payable = round(max(0.0, min(received_grand, ordered_grand - debit_open)), 2)
    # PER LINE, never on the sum of quantities. "5% of quantity" is a per-line
    # notion, and summing across lines makes it meaningless: 1,000 metres of
    # thread arriving in full swamps two 5,000 EGP machines that never did, and
    # the order reads "matched" with 10/11ths of its value missing.
    qty_ok = all(float(i["received_qty"] or 0)
                 >= float(i["qty"] or 0) * (1 - qty_pct / 100.0) - 1e-9
                 for i in items)
    if short_qty > 0:
        flags.append(
            f"Short delivery: received {received_qty:g} of {ordered_qty:g} ordered "
            f"- short {short_qty:g} ({short_value:,.2f}); "
            + (f"every line within the {qty_pct:g}% quantity tolerance"
               if qty_ok else
               f"a line is beyond the {qty_pct:g}% quantity tolerance")
            # `payable`, not received_grand: an open debit note lowers the
            # ceiling below the received value, and this is the number
            # add_payment actually enforces (plus the payment tolerance).
            + f"; payment is capped at {payable:,.2f}")
    price_ok = invoiced <= ordered_grand + tol
    if invoiced > ordered_grand + tol:
        flags.append(f"Over-billing: invoiced {invoiced:,.2f} vs PO {ordered_grand:,.2f}")
    # compare like-for-like: invoice net (pre-tax) vs received goods value (pre-tax)
    receipt_inv_ok = (not bundle["invoices"]) or invoiced_net <= received_value + tol
    if bundle["invoices"] and invoiced_net > received_value + tol:
        flags.append(f"Invoiced more than received ({invoiced_net:,.2f} vs received value {received_value:,.2f})")

    if debit_open > 0:
        flags.append(
            f"Goods returned to the supplier: open debit notes {debit_open:,.2f}; "
            f"payment is capped at {payable:,.2f}")
    # A control that could not evaluate itself must say so rather than pass. The
    # returns register is the only input to the payable ceiling, so if get_pr
    # could not read it, debit_open above is 0 by ignorance, not by fact.
    returns_ok = bundle.get("returns_ok", True)
    if not returns_ok:
        flags.append("The return-to-vendor register could not be read: the payable "
                     "ceiling is NOT evaluated on this order.")
    matched = (bool(bundle["invoices"]) and qty_ok and price_ok and receipt_inv_ok
               and returns_ok)
    result = {
        "ordered_grand": ordered_grand, "ordered_qty": ordered_qty,
        "received_qty": received_qty, "received_value": received_value,
        "received_grand": received_grand, "short_qty": short_qty,
        "debit_open": debit_open, "payable": payable, "returns_ok": returns_ok,
        "short_value": short_value, "qty_tol": qty_tol, "tol": tol,
        "invoiced": invoiced, "qty_ok": qty_ok, "price_ok": price_ok,
        "receipt_inv_ok": receipt_inv_ok, "flags": flags,
        "status": "matched" if matched else ("mismatch" if bundle["invoices"] else "pending"),
        "has_invoice": bool(bundle["invoices"]),
    }
    # cache on the most recent invoice + mark matched/disputed
    if bundle["invoices"]:
        conn = get_db()
        try:
            last = bundle["invoices"][-1]["id"]
            conn.execute("UPDATE pr_invoices SET match_json=?, status=? WHERE id=? "
                         "AND COALESCE(status,'')<>'void'",   # voided since it was read: stays void
                         (_json_dumps(result), "matched" if matched else "disputed", last))
            conn.commit()
        finally:
            conn.close()
    return result


def _json_dumps(d):
    import json
    try:
        return json.dumps(d)
    except Exception:
        return "{}"


def get_invoice(inv_id):
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM pr_invoices WHERE id=?", (inv_id,)).fetchone()
    finally:
        conn.close()


def list_sales_orders(limit=300):
    """Live sales-order numbers for the PR form's picker (DOAM §5). Reads the
    orders module directly; returns [] if it is not installed, because a missing
    picker must not stop anyone raising a request."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT order_no FROM ord_orders WHERE order_no IS NOT NULL "
            "AND order_no<>'' AND status NOT IN (%s) ORDER BY id DESC LIMIT ?"
            % ",".join("?" * len(C.SO_CLOSED_STATUSES)),
            tuple(C.SO_CLOSED_STATUSES) + (limit,)).fetchall()
        return [r["order_no"] for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def sales_order_state(so_no):
    """Is `so_no` a real, open sales order? "open" / "closed" / "unknown", or
    None when there is nothing to check it against.

    The PR form's sales-order field is a free-text datalist: the picker offers
    real orders, but "x", "-" or "n/a" typed over it used to satisfy the DOAM's
    "valid client sales order reference" just as well. It is validated here.

    None (skip the check) covers exactly ONE case: the orders module is not
    installed, so the query raises. An EMPTY register is not that case — it is
    the state of a freshly deployed production database, which is precisely
    when the golden thread most needs protecting, and since the forecast
    register landed there IS something a requester can cite instead. With
    neither an order nor a forecast on file, a direct-material purchase has no
    cost object and is refused.

    Reads on its OWN connection, never the caller's: submit_pr is mid
    transaction when this runs, and on PostgreSQL a failed statement aborts the
    whole transaction — the bare except would then hide the cause and every
    later write in submit_pr would fail with "transaction is aborted".
    """
    ref = str(so_no or "").strip().lower()
    if not ref:
        return None
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT status FROM ord_orders WHERE LOWER(TRIM(order_no))=?",
            (ref,)).fetchall()
    except Exception:
        return None
    finally:
        conn.close()
    if not rows:
        return "unknown"
    closed = set(C.SO_CLOSED_STATUSES)
    # Any live row wins: the same order number can legitimately appear more than
    # once (split shipments), and one open line is an open order.
    return "open" if any(str(r["status"] or "").strip().lower() not in closed
                         for r in rows) else "closed"


# --------------------------------------------------------------------------
# DOAM §3.4 — the OTHER half of the sales-order gate: "...OR AGREED FORECAST".
# A forecast is a REGISTER entry, not a free-text box. It satisfies the gate
# only while it is BOTH agreed (signed off by the DOAM planning authority) and
# inside its validity dates — an expired or still-draft forecast is no cost
# object at all, which is the whole point of the word "agreed".
# --------------------------------------------------------------------------
FORECAST_DEFAULT_DAYS = 90       # one production quarter — see agree_forecast()


def forecast_state(ref):
    """Is `ref` an agreed production forecast that is in force today?
    Returns "active" | "expired" | "unapproved" | "unknown".

    Unlike sales_order_state() there is no "skip the check" answer: the register
    lives in THIS module, so if the query fails there is no register, and with no
    register there is no reference a requester could legitimately give.

    Own connection, for the same reason as sales_order_state()."""
    r = str(ref or "").strip().lower()
    if not r:
        return "unknown"
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT status, valid_from, valid_to FROM proc_forecasts "
            "WHERE LOWER(TRIM(ref))=?", (r,)).fetchone()
    except Exception:
        return "unknown"
    finally:
        conn.close()
    if not row:
        return "unknown"
    if str(row["status"] or "").strip().lower() != "agreed":
        return "unapproved"
    today = _today()
    if not (str(row["valid_from"] or "0000-01-01") <= today
            <= str(row["valid_to"] or "9999-12-31")):
        return "expired"
    return "active"


def list_forecasts(active_only=False):
    """The forecast register. `active_only` returns just the refs that would
    satisfy the gate today — that is what the request form's picker offers."""
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM proc_forecasts ORDER BY id DESC").fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    today = _today()
    for f in rows:
        f["active"] = (str(f.get("status") or "").lower() == "agreed"
                       and str(f.get("valid_from") or "0000-01-01") <= today
                       and str(f.get("valid_to") or "9999-12-31") >= today)
    return [f for f in rows if f["active"]] if active_only else rows


def create_forecast(data, user):
    """Record a forecast as a DRAFT. Anyone who may raise a request may draft
    one; it buys nothing until it is agreed. Returns (ok, ref_or_error)."""
    # Stored UPPER because every lookup is LOWER(TRIM(ref)): without it the
    # UNIQUE constraint (case-sensitive) would accept 'FC-Q1' and 'fc-q1' as two
    # rows and a citation would resolve to whichever the scan reached first —
    # the document could then say "agreed" while the register says "draft".
    ref = str(data.get("ref") or "").strip().upper()[:80]
    if not ref:
        return False, "ref_required"
    # The dates decide when this stops being a cost object, so they are parsed,
    # not trusted: the form posts <input type="date">, a hand-rolled POST can
    # post anything, and a date the gate cannot compare is a hole.
    vf = str(data.get("valid_from") or "").strip() or _today()
    vt = str(data.get("valid_to") or "").strip()
    try:
        start = datetime.strptime(vf, "%Y-%m-%d")
        # Written back NORMALISED, never as posted: strptime accepts '2026-8-1'
        # but the gate compares these as TEXT, and '2026-8-1' sorts above
        # '2026-08-18' — an expired window would read "active".
        vf = start.strftime("%Y-%m-%d")
        # Default validity: FORECAST_DEFAULT_DAYS from the start date. A forecast
        # with no end date would never expire, and "agreed forever" is not agreed.
        vt = vt or (start + timedelta(days=FORECAST_DEFAULT_DAYS)).strftime("%Y-%m-%d")
        end = datetime.strptime(vt, "%Y-%m-%d")
        if end < start:
            return False, "bad_dates"
        vt = end.strftime("%Y-%m-%d")
    except ValueError:
        return False, "bad_dates"
    conn = get_db()
    try:
        # Checked explicitly so a real write failure is not mislabelled as a
        # duplicate. LOWER(TRIM(...)) = the lookup the gate uses.
        if conn.execute("SELECT 1 FROM proc_forecasts WHERE LOWER(TRIM(ref))=?",
                        (ref.lower(),)).fetchone():
            return False, "duplicate_ref"
        conn.execute(
            "INSERT INTO proc_forecasts (ref, description, period, valid_from, "
            "valid_to, status, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (ref, str(data.get("description") or "").strip()[:500],
             str(data.get("period") or "").strip()[:80], vf, vt, "draft",
             (user or {}).get("username"), _now()))
        conn.commit()
        return True, ref
    except Exception:
        conn.rollback()
        return False, "write_failed"
    finally:
        conn.close()


def agree_forecast(fc_id, user):
    """Sign a forecast off so it can carry direct-material spend.

    WHO: the DOAM planning authority. Table 4 L2 — "SC-D owns operational and
    inventory replenishment" — so this is exactly the authority that signs the
    'scd' rung of the approval ladder, and it is checked with the SAME can_act()
    the ladder uses rather than a new permission: supply_chain_director or an
    active delegate of one. Admin roles get no override here either.

    Separation of duties: the drafter may not be the agreer. Anyone who may
    raise a request may draft a forecast — without this guard one SC-D could
    draft a forecast, agree it themselves and then raise unlimited
    direct-material spend against it with no client order and no second
    signature. Same shape as the SoD escalation in submit_pr.
    Returns (ok, msg)."""
    if not can_act(user, "scd"):
        return False, "not_authorised"
    conn = get_db()
    try:
        row = conn.execute("SELECT ref, status, created_by, valid_to FROM "
                           "proc_forecasts WHERE id=?", (fc_id,)).fetchone()
        if not row:
            return False, "not_found"
        if str(row["status"] or "").lower() == "agreed":
            return False, "already_agreed"
        # Signing a window that has already closed produces a row marked
        # 'agreed' that can never satisfy the gate — a signature meaning nothing.
        if str(row["valid_to"] or "9999-12-31") < _today():
            return False, "fc_expired"
        if str(row["created_by"] or "") == (user or {}).get("username"):
            return False, "own_forecast"
        conn.execute(
            "UPDATE proc_forecasts SET status='agreed', agreed_by=?, "
            "agreed_by_name=?, agreed_role=?, agreed_at=? WHERE id=?",
            ((user or {}).get("username"),
             (user or {}).get("full_name") or (user or {}).get("username"),
             (user or {}).get("role"), _now(), fc_id))
        conn.commit()
        return True, row["ref"]
    finally:
        conn.close()


def cost_object_check(conn, pr_id, pr):
    """DOAM §5 / Table 12 — does this request carry the cost object it must?
    Returns (ok, reason) where `reason` is the refusal code — "so_unknown",
    "so_closed", "fc_unknown", "fc_expired", "fc_unapproved" or
    "cost_object_required" — and None when the request is fine.

    DOAM §3.4 allows EITHER a valid client sales order OR an agreed forecast.
    BOTH cited references are validated, whichever else is present: either one
    is persisted, shown on the request and printed on the PO, the GRN and the
    debit note, so junk in one field is refused even when the other is fine.
    The sales order stays decisive when both are valid. Cite one or the other."""
    fc = str(_pr_field(pr, "forecast_ref") or "").strip()
    if fc:
        fc_state = forecast_state(fc)
        if fc_state != "active":
            return False, "fc_" + fc_state
    so = str(_pr_field(pr, "so_no") or "").strip()
    if so:
        state = sales_order_state(so)
        if state in ("open", None):
            return True, None
        return False, "so_closed" if state == "closed" else "so_unknown"
    if fc:
        return True, None        # already checked above
    # Citing a sales order / forecast / cost centre is OPTIONAL (owner's call,
    # 2026-11-10): a request that cites nothing is never refused, whatever
    # the old cost_object_gate setting says. A reference that IS typed is
    # still validated above, so junk never prints on the PO.
    return True, None


def _pr_fx(pr):
    """EGP per unit of the PR's currency, as a positive float.

    One place, because getting it wrong is silent and one-directional: every
    currency in CURRENCIES trades above the pound, so a missing conversion always
    makes a foreign figure look SMALLER than it is — under-collecting approvals
    and over-granting tolerance, never the reverse. An EGP request, a missing
    rate and a nonsense rate all return 1.0, which is the identity and therefore
    the safe default."""
    if pr is None:
        return 1.0
    def _g(key):
        try:
            return pr.get(key) if isinstance(pr, dict) else pr[key]
        except (KeyError, IndexError):
            return None
    if str(_g("currency") or "EGP").strip().upper() == "EGP":
        return 1.0
    try:
        fx = float(_g("fx_rate") or 1.0)
    except (TypeError, ValueError):
        return 1.0
    return fx if fx > 0 else 1.0


def deviation_findings(conn, pr_id):
    """DOAM §4.4 — grade every line of a PR against its target price, its
    maximum stock ceiling and its NET REQUIREMENT. Returns
    {"lines": [...], "stages": [...], "memo": bool, "quotes": bool,
     "unassessable": int, "coverage_blind": int} where `stages` are the EXTRA
    approvals the deviations require, de-duplicated across lines.

    Three facts per line, all read from the masters the buyer cannot edit: the
    target price (proc_items.cost_price, the ERP cost), the ceiling
    (mnt_spare_parts.max_level) and the coverage (stock on hand + quantity
    already on order). A line with none of them is reported, not graded — the
    control must not pretend to have checked something it could not see.

    DOAM §3.4 / Table 11 (T&C-PUF-10 "Coverage Check") — "procurement quantity
    is capped at the net requirement after inventory netting". Per line:

        nettable  = max(0, on_hand - reserved - reorder_level) + on_order
        net_need  = max(0, requested - nettable)
        excess    = requested - net_need          -> "a quantity above plan"

    Three deliberate choices in that formula, each of which changes the answer:

      * pr_items.current_stock is NOT the source. It is a snapshot the requester
        types and can edit, and a control whose input the controlled party owns
        is not a control. mnt_spare_parts is.
      * pr_items.spare_id is not trusted to be PRESENT either. It is a hidden
        field the requester's own form posts, set only when the type-ahead is
        used, so skipping the type-ahead would buy the free pass of being
        "unassessable" — the same objection, one keystroke away. A line with no
        link is therefore matched to the spares master by EXACT code or name,
        and only when exactly one active spare matches; the panel says the line
        was matched by name rather than netted from a link.
      * RESERVED stock and the REORDER LEVEL are not free to net against.
        Reserved quantity is already committed to a work order, and the reorder
        level is the buffer the stocking policy says to hold — netting against
        either would flag every legitimate replenishment. The maintenance
        auto-reorder raises its PR precisely when available <= reorder_level, so
        without this term the control would escalate 100% of MRO replenishment
        and jam the lane it is supposed to police.
      * A line with no stock record is UNASSESSABLE, never zero-stock and never
        fully covered. Assuming zero stock would rubber-stamp every free-text
        line; assuming coverage would block them all."""
    rows = conn.execute(
        "SELECT i.id, i.item, i.description, i.qty, "
        "COALESCE(i.net_price, i.unit_price) AS unit_price, i.item_id, "
        "i.spare_id FROM pr_items i WHERE i.pr_id=? ORDER BY i.seq",
        (pr_id,)).fetchall()
    if not rows:
        return {"lines": [], "stages": [], "memo": False, "quotes": False,
                "unassessable": 0, "coverage_blind": 0}
    # The item-master targets below are EGP; pr_items.unit_price is in the PR's
    # own currency. Read the rate once here so the comparison is like for like.
    _fx_rate = _pr_fx(conn.execute(
        "SELECT currency, fx_rate FROM pr_requests WHERE id=?", (pr_id,)).fetchone())
    cat = {}
    iids = [r["item_id"] for r in rows if r["item_id"]]
    if iids:
        cat = {r["id"]: r for r in conn.execute(
            "SELECT id, cost_price, has_cost FROM proc_items WHERE id IN (%s)"
            % ",".join("?" * len(iids)), tuple(iids)).fetchall()}
    spares = {}
    sids = [r["spare_id"] for r in rows if r["spare_id"]]
    if sids:
        # mnt_spare_parts, not "mnt_spares", and the cost column is avg_cost.
        # The wrong names inside a bare `except Exception: spares = {}` meant the
        # quantity-over-ceiling half of §4.4 silently never ran — no error, no
        # log, just a control that always found nothing. The except is narrowed
        # so a genuinely absent maintenance module still degrades to price-only
        # grading, but a query mistake is logged instead of swallowed.
        try:
            spares = {r["id"]: r for r in conn.execute(
                "SELECT id, stock_qty, reserved_qty, reorder_level, max_level, "
                "avg_cost FROM mnt_spare_parts WHERE id IN (%s)"
                % ",".join("?" * len(sids)), tuple(sids)).fetchall()}
        except Exception as exc:
            spares = {}
            logging.getLogger(__name__).warning(
                "DOAM 4.4: spare-part ceilings unavailable, grading on price only (%s)", exc)

    # Lines that carry no spare_id: match them to the master by exact code or
    # name. Omitting the hidden field is completely unguarded otherwise, and
    # "not assessable" must never be cheaper than "assessed". Exact match only,
    # and only when ONE active spare matches — an ambiguous name stays
    # unassessed rather than netted against the wrong part.
    line_sid = {r["id"]: r["spare_id"] for r in rows}
    named_lines = set()
    free = {}
    for r in rows:
        if r["spare_id"]:
            continue
        for t in (r["item"], r["description"]):
            t = str(t or "").strip().lower()
            if t:
                free.setdefault(t, []).append(r["id"])
    if free:
        keys = list(free)
        ph = ",".join("?" * len(keys))
        hits = {}
        try:
            for s in conn.execute(
                    "SELECT id, code, name, stock_qty, reserved_qty, reorder_level, "
                    "max_level, avg_cost FROM mnt_spare_parts WHERE is_active=1 "
                    "AND (LOWER(TRIM(code)) IN (%s) OR LOWER(TRIM(name)) IN (%s))"
                    % (ph, ph), tuple(keys) * 2).fetchall():
                for t in (str(s["code"] or "").strip().lower(),
                          str(s["name"] or "").strip().lower()):
                    if t in free:
                        hits.setdefault(t, []).append(s)
        except Exception as exc:
            hits = {}
            logging.getLogger(__name__).warning(
                "DOAM 3.4: name matching against the spares master unavailable (%s)", exc)
        for r in rows:
            if r["spare_id"]:
                continue
            for t in (r["item"], r["description"]):
                cands = hits.get(str(t or "").strip().lower()) or []
                if len(cands) == 1:
                    spares[cands[0]["id"]] = cands[0]
                    line_sid[r["id"]] = cands[0]["id"]
                    named_lines.add(r["id"])
                    break

    # Quantity already on order and not yet received, per spare. An issued PO is
    # a commitment that has not landed yet, so it covers the requirement just as
    # shelf stock does — this is the half of netting that catches the duplicate
    # order raised while the first one is still in transit. A PR that is still
    # in the ladder counts too: it is a planned order (an MRP scheduled receipt),
    # and it is the commonest duplicate of all — the definition matches
    # procure_bridge's "open PR", which already dedups the auto-reorder on it.
    # Only requests raised BEFORE this one are netted against it, so two
    # simultaneous requests do not each declare the other a duplicate; the later
    # one is. The current request is excluded so a re-price never nets a line
    # against itself.
    on_order = {}
    sids_all = sorted({v for v in line_sid.values() if v})
    if sids_all and spares:
        try:
            for r in conn.execute(
                    "SELECT i.spare_id AS sid, "
                    "SUM(COALESCE(i.qty,0) - COALESCE(i.received_qty,0)) AS q "
                    "FROM pr_items i JOIN pr_requests p ON p.id = i.pr_id "
                    "WHERE i.spare_id IN (%s) AND i.pr_id <> ? AND p.is_active=1 "
                    "AND (p.status IN ('po_issued','in_transit','partially_received') "
                    "     OR (p.status IN ('pending','approved') AND i.pr_id < ?)) "
                    "GROUP BY i.spare_id" % ",".join("?" * len(sids_all)),
                    tuple(sids_all) + (pr_id, pr_id)).fetchall():
                on_order[r["sid"]] = max(float(r["q"] or 0), 0.0)
        except Exception as exc:
            on_order = {}
            logging.getLogger(__name__).warning(
                "DOAM 3.4: open-order netting unavailable (%s)", exc)

    lines, stages, memo, quotes, blind, cov_blind = [], [], False, False, 0, 0
    for r in rows:
        c = cat.get(r["item_id"])
        s = spares.get(line_sid.get(r["id"]))
        target = None
        if c is not None and c["has_cost"]:
            target = float(c["cost_price"] or 0)
        elif s is not None and (s["avg_cost"] or 0) > 0:
            target = float(s["avg_cost"])
        ceiling = float(s["max_level"]) if s is not None and (s["max_level"] or 0) > 0 else None
        over_ceiling = bool(
            ceiling is not None
            and float(s["stock_qty"] or 0) + float(r["qty"] or 0) > ceiling)
        qty = float(r["qty"] or 0)
        cov = None
        if s is None:
            cov_blind += 1                      # no stock record: not nettable
        else:
            oo = on_order.get(line_sid.get(r["id"]), 0.0)
            nettable = max(float(s["stock_qty"] or 0)
                           - float(s["reserved_qty"] or 0)
                           - float(s["reorder_level"] or 0), 0.0) + oo
            need = max(qty - nettable, 0.0)
            cov = {"qty": qty, "on_hand": float(s["stock_qty"] or 0),
                   "reserved": float(s["reserved_qty"] or 0), "on_order": oo,
                   "net_need": round(need, 3), "excess": round(qty - need, 3),
                   "by_name": r["id"] in named_lines}
        over_plan = bool(cov and cov["excess"] > 1e-9)
        # The target is an EGP figure off the item master; the unit price is in
        # the PR's currency. Comparing them raw made the grader FX-blind and it
        # failed in one direction only — every currency here has fx > 1, so a
        # foreign price always looked smaller than it is and never graded over
        # target. Proved: 1,200 EGP x 200 grades price_over_15 and pulls in the
        # Managing Director, while USD 24 at fx 50 — the identical 240,000 EGP —
        # graded on_plan and added nothing.
        pct = C.price_deviation_pct(float(r["unit_price"] or 0) * _fx_rate, target)
        g = C.deviation_grade(pct, over_ceiling, over_plan)
        if target is None and ceiling is None:
            blind += 1
        lines.append({"item": r["item"], "qty": qty,
                      "unit_price": float(r["unit_price"] or 0), "target": target,
                      "pct_over": round(pct, 1) if pct is not None else None,
                      "ceiling": ceiling, "over_ceiling": over_ceiling,
                      "coverage": cov, "over_plan": over_plan,
                      "spare_id": line_sid.get(r["id"]),
                      "grade": g["grade"]})
        for st in g["stages"]:
            if st not in stages:
                stages.append(st)
        memo = memo or g["memo"]
        quotes = quotes or g["quotes"]
    # Keep ladder order, not discovery order: an extra rung must still be
    # collected after the ones below it.
    stages = [s for s in C.DOAM_LADDER if s in stages]
    return {"lines": lines, "stages": stages, "memo": memo, "quotes": quotes,
            "unassessable": blind, "coverage_blind": cov_blind}


def _master_moved_by_requester(conn, pr_id, pr, dev):
    """§3.4 nets against the spares master, and on this platform the storekeeper
    who raises a maintenance request is the same person who may adjust the
    stock on that part (`maint_store` and `proc_create` sit together in the
    seeded storekeeper role). So the input to the cap is movable by the party
    the cap controls — the same objection §4.4 raises against
    pr_items.current_stock, one table over.

    The formula stays as it is; the FACT goes on the request, where the signers
    read it: a manual stock adjustment made by this PR's own requester, on a
    part this PR is buying, inside the last 30 days. Written whether or not the
    cap fired — the interesting case is precisely the one where it did not.

    Ceiling: only stock movements are attributable. `reorder_level` has no edit
    route at all (it is set when the part is created) and mnt_spare_parts
    records no creator, so a part CREATED with a generous buffer by the
    requester cannot be named here without a created_by column in the
    maintenance schema — a change in that module, not this one."""
    sids = sorted({l["spare_id"] for l in dev["lines"] if l.get("spare_id")})
    who = _pr_field(pr, "requester")
    if not (sids and who):
        return
    since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        # 'adjustment' only: receipts and issues are documented by the flow that
        # made them, while a manual adjustment is the discretionary write. Flag
        # every maintenance movement and the note fires on every request, which
        # is the same as not firing at all.
        rows = conn.execute(
            "SELECT s.code, m.before_qty, m.after_qty, m.created_at "
            "FROM mnt_stock_movements m JOIN mnt_spare_parts s ON s.id = m.spare_id "
            "WHERE m.spare_id IN (%s) AND m.type='adjustment' AND m.performed_by=? "
            "AND m.created_at >= ? ORDER BY m.created_at"
            % ",".join("?" * len(sids)), tuple(sids) + (who, since)).fetchall()
    except Exception as exc:                            # noqa: BLE001
        logging.getLogger(__name__).warning(
            "DOAM 3.4: spare movement history unavailable, self-edit not checked (%s)", exc)
        return
    if not rows:
        return
    detail = ("DOAM §3.4 segregation — the requester (%s) adjusted the stock this "
              "coverage check nets against, inside the last 30 days: %s. The netted "
              "figures below come from a master this requester can move." % (
                  who, "; ".join(
                      "%s %g -> %g on %s" % (r["code"], float(r["before_qty"] or 0),
                                             float(r["after_qty"] or 0), str(r["created_at"])[:10])
                      for r in rows)))
    if not conn.execute(
            "SELECT 1 FROM pr_events WHERE pr_id=? AND action='coverage_self_edit' "
            "AND detail=?", (pr_id, detail)).fetchone():
        audit(conn, pr_id, "system", "coverage_self_edit", detail)


def apply_deviation_stages(conn, pr_id, pr):
    """Append the §4.4 extra rungs a priced request has earned. Caller commits.
    Only ever ADDS, and only rungs not already on the ladder — a deviation can
    make an order need more signatures, never fewer."""
    dev = deviation_findings(conn, pr_id)
    _master_moved_by_requester(conn, pr_id, pr, dev)
    if not dev["stages"]:
        return dev
    rows = conn.execute("SELECT seq, stage, status FROM pr_steps WHERE pr_id=? ORDER BY seq",
                        (pr_id,)).fetchall()
    # re-read: a re-price may have withdrawn signatures and moved current_seq
    cur_seq = conn.execute("SELECT current_seq FROM pr_requests WHERE id=?",
                           (pr_id,)).fetchone()["current_seq"] or 0
    have = {r["stage"] for r in rows}
    seq = max([r["seq"] for r in rows] or [0])
    floor = _ladder_floor(rows, cur_seq)
    _roles = stage_roles_map(conn)
    _chain = escalation_map(conn)
    added, skipped = [], []
    for st in dev["stages"]:
        if st in have:
            continue
        if C.ladder_rank(st) <= floor:      # same out-of-order guard as the re-price
            skipped.append(st)
            continue
        seq += 1
        e_role, e_from, why = _esc_columns(conn, st, pr["requester"], _roles, _chain)
        conn.execute(
            "INSERT INTO pr_steps (pr_id, seq, stage, status, approver_role, created_at, "
            "esc_role, esc_from, origin) VALUES (?,?,?,?,?,?,?,?,?)",
            (pr_id, seq, st, "pending", stage_label(st), _now(),
             "" if why == "no_superior" else e_role, e_from, "deviation"))
        added.append(st)
    grades = ", ".join(sorted({l["grade"] for l in dev["lines"]
                               if l["grade"] != "on_plan"}))
    # T&C-PUF-10 is a form retained for a year, and the coverage numbers are
    # computed from stock as it is TODAY — read the panel next year and it will
    # say something different. So the netting that actually triggered the
    # escalation is written into the audit trail, where it stays with the
    # request. This is the retained form, and it is retained whether or not a
    # rung was ADDED: when the stage §4.4 asks for is already on the ladder
    # nothing is appended, and logging only on `added` meant the deviation that
    # blocked a sign-off left no record of itself at all.
    cov = "".join(
        " Coverage check — %s: requested %g, on hand %g, on order %g, "
        "net need %g, excess %g." % (
            l["item"], l["coverage"]["qty"], l["coverage"]["on_hand"],
            l["coverage"]["on_order"], l["coverage"]["net_need"],
            l["coverage"]["excess"])
        for l in dev["lines"] if l.get("over_plan"))
    on_ladder = [s for s in dev["stages"] if s not in added and s not in skipped]
    detail = "DOAM §4.4 deviation (%s): %s%s%s" % (
        grades,
        ("added %s on top of the value ladder."
         % ", ".join(stage_label(s) for s in added)) if added else
        ("%s already on the ladder — no rung added."
         % ", ".join(stage_label(s) for s in on_ladder)) if on_ladder else "no rung added.",
        "".join(" %s not added: the ladder is already signed past it." % stage_label(s)
                for s in skipped),
        cov)
    # This runs again at every rung from Purchasing up, so an unchanged reading
    # must not file the same form twice.
    if not conn.execute(
            "SELECT 1 FROM pr_events WHERE pr_id=? AND action='deviation_approval' "
            "AND detail=?", (pr_id, detail)).fetchone():
        audit(conn, pr_id, "system", "deviation_approval", detail)
    if added:
        _resort_future_rungs(conn, pr_id, cur_seq)
        stamp_step_actions(conn, pr_id)     # the new rungs are Table 5 endorsements
    return dev


def vendor_approved(conn, name):
    """DOAM §4.3 — "No advance to a supplier off the approved vendor list."
    The approved list is the vendor master's APPROVED suppliers; a pending,
    blocked or unknown supplier is off it (see app/approvals/vendors.py)."""
    if not str(name or "").strip():
        return False
    from app.approvals import vendors as V
    return V.vendor_state(conn, name) == "approved"


def advance_required_authority(pr, pct):
    """The DOAM §4.3 rule for this request: which stages may authorise an advance
    of `pct`, and whether a bank guarantee is required. Split out so the gate,
    the authorising call and the UI all read the SAME rule.

    The 500,000 guarantee threshold is an EGP figure, so the PO value must be
    converted first. Passing the raw PR total let a USD 20,000 order (about
    1,000,000 EGP) read as 20,000 and walk past the guarantee rule entirely."""
    return C.advance_rule(egp_commitment(pr), pct)


def authorize_advance(pr_id, pct, guarantee_ref, user, ip=None):
    """Record the DOAM §4.3 authorisation for an advance payment. Returns
    (ok, msg). Refuses when the signer does not hold the required authority, the
    supplier is off the approved list, or a required bank guarantee is missing."""
    try:
        pct = float(pct or 0)
    except (TypeError, ValueError):
        return False, "bad_pct"
    if not 0 < pct <= 100:
        return False, "bad_pct"
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("po_issued", "in_transit", "partially_received", "received"):
            return False, "no_po"        # there is no PO value to advance against
        if not vendor_approved(conn, pr["vendor"]):
            return False, "vendor_not_approved"
        rule = advance_required_authority(pr, pct)
        guarantee_ref = str(guarantee_ref or "").strip()[:120]
        if rule["guarantee"] and not guarantee_ref:
            return False, "guarantee_required"
        # Who is signing. can_act() already encodes delegation, the authority
        # level and the permission check (no admin bypass) — a second role test
        # here would drift from it.
        _roles = stage_roles_map(conn)
        stage = next((s for s in rule["stages"] if can_act(user, s, _roles=_roles)), None)
        if not stage:
            return False, "not_authorised"
        conn.execute(
            "UPDATE pr_requests SET advance_pct=?, advance_auth_by=?, "
            "advance_auth_stage=?, advance_auth_at=?, bank_guarantee_ref=? WHERE id=?",
            (pct, (user or {}).get("username") or "system", stage or "proc_admin",
             _now(), guarantee_ref or None, pr_id))
        audit(conn, pr_id, (user or {}).get("username") or "system", "advance_authorised",
              f"DOAM §4.3: advance of {pct:.1f}% authorised by "
              f"{stage_label(stage) if stage else 'Procurement admin'}"
              + (f", bank guarantee {guarantee_ref}" if guarantee_ref else ""), ip)
        notify_users(conn, set(_perm_holders(conn, "proc_pay")) - {(user or {}).get("username")},
                     "info", "Advance payment authorised",
                     f"{pr['pr_no']}: an advance of {pct:.1f}% was authorised by "
                     f"{stage_label(stage)} — it can now be paid.", link=_pr_link(pr_id))
        conn.commit()
        return True, ""
    finally:
        conn.close()


def advance_gate_check(conn, pr, amount, vendor=None):
    """Is this payment an advance, and if so is it authorised? Returns
    (ok, msg). `vendor` is the supplier of the order being paid (a split
    request's line supplier); the header supplier when not given. An advance is a payment made before the supplier has invoiced —
    that is the money genuinely at risk, and the only money §4.3 governs."""
    invoiced = conn.execute(
        # GROSS (amount + tax): it is compared against paid_amount, which is
        # gross. Netting the tax out made every VAT-bearing payment look like an
        # unauthorised advance and refused it with the wrong reason.
        "SELECT COALESCE(SUM(COALESCE(amount,0)+COALESCE(tax,0)),0) AS t "
        "FROM pr_invoices WHERE pr_id=?",
        (pr["id"],)).fetchone()["t"]
    already = float(_pr_field(pr, "paid_amount") or 0)
    if float(invoiced or 0) >= already + amount - 0.01:
        return True, ""                  # covered by invoices — not an advance
    # The PERCENTAGE is currency-agnostic (paid / total, same units), so it uses
    # the PR's own grand total; the RULE below needs EGP for its 500,000 test.
    grand = pr_amounts(pr)["grand"]
    pct = ((already + amount) / grand * 100.0) if grand > 0 else 100.0
    if not vendor_approved(conn, vendor if vendor is not None else _pr_field(pr, "vendor")):
        return False, "advance_vendor_not_approved"
    authorised = float(_pr_field(pr, "advance_pct") or 0)
    if authorised <= 0:
        return False, "advance_not_authorised"
    if pct > authorised + 0.01:
        return False, "advance_exceeds_authorised"
    rule = C.advance_rule(egp_commitment(pr), pct)
    if rule["guarantee"] and not str(_pr_field(pr, "bank_guarantee_ref") or "").strip():
        return False, "advance_guarantee_required"
    return True, ""


def add_payment(pr_id, data, user, ip=None, force=False):
    """Record a payment against the PR/invoice and roll up the payment status.

    Business gates (bypassable only with `force` = admin override, audited):
      * payments start once a PO exists (po_issued and later) — never on a
        draft/pending/cancelled request;
      * the 3-way match must not show over-billing (invoice > PO, or invoice >
        received value) — "payment block on mismatch";
      * total paid may not exceed the PO grand total (+ the payment tolerance,
        setting 'payment_tolerance_pct' -> C.PAYMENT_TOLERANCE_PCT, default 1%);
      * on a SHORT DELIVERY the cap drops to the value actually received. Paying
        for what arrived is legitimate; paying the whole PO for part of it is
        not, and the DOAM asks for the shortfall to be stated, not waved past;
      * on a requisition SPLIT across suppliers the payment says which order it
        settles (`data["po_id"]`) and the three caps above are applied a second
        time to THAT order alone — computed on the requisition they bound three
        suppliers together, so one could be paid the other two's money."""
    # run the match first (own connections) — before opening ours
    match = three_way_match(pr_id)
    conn = get_db()
    try:
        # Lock the PR row first (no-op write) so two payments can't both pass the
        # cap and then overwrite paid_amount with an understated total.
        conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr_id,))
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("po_issued", "in_transit", "partially_received", "received", "closed"):
            return False, "not_payable"
        amount = _money(data.get("amount"))
        if amount is None or amount <= 0:
            return False, "bad_amount"
        # WHICH supplier's order this money is for. Only a SPLIT requisition has
        # a choice to make; with one supplier this is (None, None) and every cap
        # below is bit-for-bit what it was. Resolved before any write so the
        # read-through in split_order cannot roll one back.
        po, po_err = split_order(conn, pr, data.get("po_id"))
        if po_err and (not force or po_err == "po_cancelled"):
            return False, po_err
        # The supplier this money goes to must be APPROVED right now: a bank or
        # email change sends it back to pending, and paying before Finance has
        # re-approved those details is how a payment gets diverted, so pending
        # is never overridable. Blocked is, by an admin (audited as an
        # override): an invoiced debt may still have to be settled. Advances to
        # either stay refused by the advance gate below. A supplier that is not
        # on the master at all keeps today's behaviour.
        if po is not None:
            pay_vendor = po.get("vendor")
        else:
            _one = _pos_for(conn, pr)
            pay_vendor = (_one[0].get("vendor") if _one else None) or _pr_field(pr, "vendor")
        from app.approvals import vendors as V
        _vs = V.vendor_state(conn, pay_vendor)
        if _vs == "pending" or (_vs == "blocked" and not force):
            return False, "vendor_" + _vs
        role = (user or {}).get("role")
        exempt = (role == "super_admin" or user_has_permission(user, "proc_admin")) and bool_setting(conn, "sod_admin_exempt")
        # Scoped by request/order, never by a posted invoice_id, which the payer controls.
        scope, args = "pr_id=?", [pr_id]
        if po is not None:
            scope += " AND po_id=?"
            args.append(po["id"])
        if not exempt and conn.execute(
                "SELECT id FROM pr_invoices WHERE " + scope
                + " AND COALESCE(status,'') != 'void' AND reversal_of IS NULL AND created_by=?",
                tuple(args + [(user or {}).get("username")])).fetchone():
            return False, "sod_invoice_payer"
        # over-billing block (short delivery alone does not block the payment,
        # it caps it — see the received-value cap further down)
        if match and match["has_invoice"] and not force \
           and (not match["price_ok"] or not match["receipt_inv_ok"]):
            return False, "match_blocked"
        # DOAM §4.3 — money leaving before the supplier has invoiced is an
        # advance, and needs its own authority, an approved vendor, and a bank
        # guarantee on large orders. Checked here rather than in the UI so it
        # holds for the API and for anything else that posts a payment.
        adv_ok, adv_msg = advance_gate_check(conn, pr, amount, vendor=pay_vendor or "")
        # "No advance to a supplier off the approved vendor list" is written
        # without exception, so that one holds even for an admin override — the
        # others stay overridable like every other gate here.
        if not adv_ok and (not force or adv_msg == "advance_vendor_not_approved"):
            return False, adv_msg
        grand = pr_amounts(pr)["grand"] - _cancelled_grand(conn, pr_id)
        # Configurable slack on the caps. Written as x * (pct/100.0), NOT
        # x * pct / 100.0: with the default 1.0 the first form is bit-for-bit the
        # old `x * 0.01`, the second can differ in the last bit.
        _tol_pct = num_setting(conn, "payment_tolerance_pct") / 100.0
        tol = max(1.0, grand * _tol_pct)
        already = float(pr["paid_amount"] or 0)
        if not force and grand > 0 and already + amount > grand + tol:
            return False, "over_payment"
        # You cannot pay more than you have been BILLED: once invoices exist, cap
        # cumulative payment at the invoiced (gross) total — not just the PO total.
        # (No-invoice advance payments are unchanged, governed by the PO cap above.)
        if match and match["has_invoice"] and not force:
            billed = float(match.get("invoiced") or 0)
            if billed > 0 and already + amount > billed + max(1.0, billed * _tol_pct):
                return False, "exceeds_invoiced"
        # DOAM 7.3.3 short delivery — the third cap, and the one that was missing:
        # goods short, invoice for the full order, every other gate green, and the
        # company paid the whole PO for part of a delivery. Cumulative payment is
        # capped at the GROSS value of what was actually received. Only bites when
        # something is genuinely short, so a fully received order and an advance
        # (no invoice yet, governed above) are untouched. Same payment tolerance
        # as its two siblings above, for rounding and bank charges.
        #
        # Goods REJECTED on receipt ride the same cap: they never entered
        # received_qty, so they are already short here, and their debit note
        # tightens the ceiling further whenever the return was raised after the
        # line had been received in full (match["payable"] does that arithmetic).
        if match and match["has_invoice"] and not force \
           and (float(match.get("short_qty") or 0) > 0
                or float(match.get("debit_open") or 0) > 0):
            rcv = float(match.get("payable", match.get("received_grand")) or 0)
            if already + amount > rcv + max(1.0, rcv * _tol_pct):
                return False, "exceeds_received"
        # The same three caps AGAIN, this time against ONE supplier's own order.
        # The three above are computed on the requisition, which is the right
        # answer while a requisition is one supplier — and the wrong one the
        # moment it is three, because they bound the three together: Gammaknit's
        # 350 order could be invoiced and paid 3,350 without any of them firing.
        # Reuses the existing refusal codes, so the message the payer reads is
        # the one that already describes the cap that stopped them.
        if po is not None and not force:
            ex = po_exposure(conn, pr, po)
            done = ex["paid"]
            if ex["ordered"] > 0 and done + amount > ex["ordered"] + max(
                    1.0, ex["ordered"] * _tol_pct):
                return False, "over_payment"
            if ex["invoiced"] > 0 and done + amount > ex["invoiced"] + max(
                    1.0, ex["invoiced"] * _tol_pct):
                return False, "exceeds_invoiced"
            if (ex["received_grand"] < ex["ordered"] - 0.01 or ex["debit_open"] > 0) \
               and done + amount > ex["payable"] + max(1.0, ex["payable"] * _tol_pct):
                return False, "exceeds_received"
        now = _now()
        if not force and _repeat_payment(conn, pr_id, amount, data.get("reference"),
                                         (user or {}).get("username")):
            return False, "duplicate_payment"
        if force:
            audit(conn, pr_id, (user or {}).get("username"), "payment_override",
                  "Payment recorded with admin override (match/limit checks bypassed)", ip)
        conn.execute(
            """INSERT INTO pr_payments (pr_id, po_id, invoice_id, amount, currency, method,
               reference, paid_at, notes, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (pr_id, (po or {}).get("id"),
             data.get("invoice_id") or None, amount, pr["currency"] or "EGP",
             data.get("method"), data.get("reference"), data.get("paid_at") or _today(),
             data.get("notes"), user.get("username") if user else "system", now))
        paid = float(pr["paid_amount"] or 0) + amount
        grand = pr_amounts(pr)["grand"] - _cancelled_grand(conn, pr_id)
        pstatus = _payment_status(paid, match, grand)
        conn.execute("UPDATE pr_requests SET paid_amount=?, payment_status=? WHERE id=?",
                     (round(paid, 2), pstatus, pr_id))
        audit(conn, pr_id, user.get("username") if user else "system", "payment",
              f"Paid {amount:,.2f} ({pstatus})", ip)
        if pstatus == "paid":
            buyers = set(_perm_holders(conn, "proc_purchasing"))
            notify_users(conn, buyers, "info", "Ready to close",
                         f"{pr['pr_no']} is fully paid — close the request.",
                         link=_pr_link(pr_id))
            notify_users(conn, _requester_people(conn, pr) - buyers, "info",
                         "Payment complete", f"{pr['pr_no']} is fully paid.",
                         link=_pr_link(pr_id))
        conn.commit()
        return True, pstatus
    finally:
        conn.close()


def close_pr(pr_id, user, ip=None, reason=None):
    conn = get_db()
    try:
        conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr_id,))
        pr = conn.execute("SELECT status FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("received", "po_issued", "in_transit", "partially_received"):
            return False, "not_closable"
        items = conn.execute("SELECT id, qty, received_qty, unit_price, net_price FROM pr_items "
                             "WHERE pr_id=?", (pr_id,)).fetchall()
        from app.approvals import delivery as _delivery
        dead = _delivery.cancelled_item_ids(conn, pr_id)
        short = any(it["id"] not in dead and float(it["qty"] or 0) > 0 and
                    round(float(it["received_qty"] or 0), 6) < round(float(it["qty"] or 0), 6)
                    for it in items)
        reason = (reason or "").strip()
        if short and not reason:
            return False, "reason_required"
        released = sum(max(0.0, float(it["qty"] or 0) - float(it["received_qty"] or 0))
                       * net_unit_price(it) for it in items)
        conn.execute("UPDATE pr_requests SET status='closed', closed_at=?, budget_released=? WHERE id=?",
                     (_now(), released, pr_id))
        audit(conn, pr_id, user.get("username") if user else "system", "closed",
              ("Short-closed: " + reason[:500] if short else "Closed")
              + (f"; budget released {released:,.2f}" if released else ""), ip)
        if short:
            full = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
            notify_users(conn, _requester_people(conn, full) - {(user or {}).get("username")},
                         "warning", "Request short-closed",
                         f"{full['pr_no']} was closed before everything arrived; the rest "
                         f"will not be delivered. Reason: {reason[:300]}", link=_pr_link(pr_id))
        conn.commit()
        return True, ""
    finally:
        conn.close()


def email_po_to_vendor(pr_id, user, pdf_bytes=None, ip=None, po_id=None):
    """Email each Purchase Order (PDF attached) to ITS OWN vendor's address.

    One send per order, never one broadcast: a request split across suppliers
    has one document per supplier, and each supplier may only ever receive the
    document carrying their own lines and prices. `pdf_bytes` (if supplied) is
    the primary order's PDF, as before. `po_id` sends that ONE order only (a
    revised order goes to its own supplier, the others are not re-sent)."""
    bundle = get_pr(pr_id)
    if not bundle:
        return False, "not_found"
    pr = bundle["pr"]
    if pr["status"] not in ("approved", "po_issued", "in_transit", "received", "closed")             and not (po_id and pr["status"] == "partially_received"):
        return False, "not_approved"
    pos = bundle.get("pos") or []
    # One document but lines for another supplier (a split request still at
    # 'approved' has only the stand-in order): its PDF would carry every line.
    head = pr.get("vendor")
    if len(pos) == 1 and {C.vendor_key(it.get("vendor") or head) for it in bundle["items"]} \
            - {C.vendor_key(pos[0].get("vendor"))}:
        return False, "issue_first"
    if po_id:
        pos = [p for p in pos if p.get("id") == po_id]
    if not pos:
        return False, "no_vendor_email"
    # find each vendor's email
    # Only to an APPROVED supplier: an email change sends a supplier back to
    # pending, and the order (with its prices) must not go to an address nobody
    # has approved yet. A pending / blocked supplier's order is skipped.
    from app.approvals import vendors as V
    conn = get_db()
    try:
        emails, refused = {}, {}
        for p in pos:
            v = V.vendor_row(conn, p.get("vendor"))
            st = V.status_of(v)
            if st in ("pending", "blocked"):
                refused[p["po_no"]] = "vendor_" + st
                continue
            if v and v.get("email"):
                emails[p["po_no"]] = v["email"]
    finally:
        conn.close()
    if not emails:
        return False, next(iter(refused.values()), "no_vendor_email")
    from app.services.alerts import send_email_to
    from app.approvals import pdf as _pdf
    sent, log_lines = False, []
    for i, p in enumerate(pos):
        if p.get("status") == "cancelled":
            continue          # never re-send an order cancelled alone
        vendor_email = emails.get(p["po_no"])
        if p["po_no"] in refused:
            log_lines.append(f"{p['po_no']}: not sent, {p.get('vendor') or '—'} is "
                             f"{refused[p['po_no']][7:]}")
            continue
        if not vendor_email:
            log_lines.append(f"{p['po_no']}: no email on file for {p.get('vendor') or '—'}")
            continue
        blob = pdf_bytes if (i == 0 and pdf_bytes is not None) else None
        if blob is None:
            try:
                blob = _pdf.po_pdf(bundle, p)
            except Exception:
                blob = None
        body = (f"Dear {p.get('vendor') or pr.get('vendor')},\n\n"
                f"Please find attached Purchase Order {p['po_no']} "
                f"(ref {pr.get('pr_no')}) from T&C Garments.\n\n"
                f"Total: {float(p.get('grand') or 0):,.2f} {p.get('currency') or pr.get('currency') or ''}\n"
                f"Payment: {_pdf.po_view(bundle, p)[0]['payment_condition'] or '-'}\n"
                f"Delivery: {pr.get('delivery_condition') or '-'}\n\n"
                f"Regards,\nT&C Garments — Purchasing")
        atts = [(f"{p['po_no']}.pdf", blob, "application/pdf")] if blob else None
        ok = send_email_to([vendor_email], f"Purchase Order {p['po_no']}"
                           + (f" Rev {p['rev']}" if po_id and p.get("rev") else "")
                           + " — T&C Garments",
                           body, attachments=atts)
        sent = sent or ok
        log_lines.append(f"{p['po_no']} -> {vendor_email}"
                         + ("" if ok else " (SMTP not configured)"))
    conn = get_db()
    try:
        conn.execute("UPDATE pr_requests SET po_sent_at=? WHERE id=?", (_now(), pr_id))
        audit(conn, pr_id, user.get("username") if user else "system", "po_emailed",
              "PO emailed — " + "; ".join(log_lines), ip)
        conn.commit()
    finally:
        conn.close()
    return (True, "sent") if sent else (True, "logged")   # logged = SMTP not set yet


def cancel_pr(pr_id, user, ip=None, is_purchasing=False, is_admin=False):
    """Withdraw a request. Authority: the requester may cancel their OWN request
    while it is still in flight (draft/pending/rejected); Purchasing may cancel
    anything not yet approved (incl. bridge auto-PRs); only an admin may cancel
    after approval — and never once goods have been received."""
    conn = get_db()
    try:
        conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr_id,))
        paid = conn.execute("SELECT COALESCE(SUM(amount),0) n FROM pr_payments WHERE pr_id=?",
                            (pr_id,)).fetchone()["n"]
        if float(paid) > 0.005:
            return False, "has_payments"
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] in ("closed", "cancelled"):
            return False, "already_closed"
        if pr["status"] in ("partially_received", "received"):
            return False, "already_received"     # goods in the door — close it, don't erase it
        uname = (user or {}).get("username")
        is_owner = uname and pr["requester"] == uname
        # An order already on the way is committed spend just as much as one only
        # placed — more so, in fact, since the lorry has left. Cancelling it is
        # an admin decision for exactly the same reason.
        if pr["status"] in ("approved", "po_issued", "in_transit"):
            if not is_admin:
                return False, "needs_admin"      # committed spend: admin decision only
        elif not (is_owner or is_purchasing or is_admin):
            return False, "forbidden"
        told = _requester_people(conn, pr)
        if pr["status"] == "budget_review":
            _clear_mb_prompts(conn, pr)        # the CFO stage's decision is moot now
        if pr["status"] == "pending":
            cur = conn.execute(
                "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
                (pr_id, pr["current_seq"])).fetchall()
            for st in cur:
                told |= _step_notify(conn, pr, st)   # the ones who were prompted
            _clear_sign_prompts(conn, pr, cur)
        on_order = pr["status"] in ("po_issued", "in_transit")
        if on_order:
            told |= set(_perm_holders(conn, "proc_receive"))
        notify_users(conn, told - {uname}, "warning", "Request cancelled",
                     f"{pr['pr_no']} was cancelled by {uname}."
                     + (f" Its purchase order {pr['po_no'] or ''} is cancelled too — do not "
                        f"receive goods against it." if on_order else ""),
                     link=_pr_link(pr_id))
        conn.execute("UPDATE pr_requests SET status='cancelled', current_seq=0, "
                     "sendback_scope=NULL WHERE id=?", (pr_id,))
        conn.execute("UPDATE pr_purchase_orders SET status='cancelled' WHERE pr_id=?", (pr_id,))
        audit(conn, pr_id, uname, "cancelled", "Request and purchase orders cancelled", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Records retention (audit 3.4-b9b)
# --------------------------------------------------------------------------
# The DOAM's retention rule used to exist only as the strings "5 yrs" / "10 yrs"
# printed in the controlled-forms register. Three things make it a control:
#   1. every request is stamped with retention_until at creation (create_pr);
#   2. NOTHING may remove a record while that date is in the future — the guard
#      below is the single chokepoint, and it fails CLOSED on a missing date;
#   3. a REPORT (reports.proc_retention) lists what has passed its date, and a
#      human disposes of records one at a time through dispose_pr.
# There is deliberately NO unattended purge job. An automated process that
# destroys financial records is a far larger risk than keeping them too long:
# over-retention is a storage cost, an erroneous purge is unrecoverable.


def retention_state(pr):
    """{'until', 'years', 'expired'} for one pr_requests row or dict.

    `expired` means "past its retention date and therefore ELIGIBLE for
    disposal" — never "should be deleted". A row with no date reads as NOT
    expired: an unknown retention date is a reason to keep a record, not to
    remove it.
    """
    kind = _pr_field(pr, "expenditure_kind") or "opex"
    until = str(_pr_field(pr, "retention_until") or "").strip()
    if not until:
        # Never stamped (created before the column existed and not yet
        # backfilled): derive it for DISPLAY so the page is not blank, and treat
        # the record as retained.
        until = C.retention_until(_pr_field(pr, "created_at")
                                  or _pr_field(pr, "request_date"), kind)
        return {"until": until, "years": C.retention_years(kind), "expired": False}
    return {"until": until, "years": C.retention_years(kind),
            # `until` is the last day KEPT, as the page words it, so the record
            # only becomes disposable the day AFTER. ISO dates compare as text.
            "expired": until < _today()}


def retention_guard(conn, pr_id):
    """(ok, msg) — may this record be removed from the register?

    THE chokepoint. Any future delete/purge/archive path must call this rather
    than writing its own comparison; a rule copied into two callers is a rule
    that will disagree with itself.
    """
    pr = conn.execute("SELECT id, created_at, request_date, expenditure_kind, "
                      "retention_until FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    if not pr:
        return False, "not_found"
    st = retention_state(pr)
    if not st["expired"]:
        return False, "retained_until:" + st["until"]
    return True, st["until"]


def dispose_pr(pr_id, user, ip=None):
    """Retire a record that has passed its retention date. Returns (ok, msg).

    Deliberately a SOFT retirement: is_active=0, which every listing and report
    in this module already filters on, so the record leaves the register while
    the row, its lines, its signatures and its audit trail stay on disk. That is
    what "a human acts" should mean for a financial record — reversible, logged,
    and one record at a time.
    """
    conn = get_db()
    try:
        ok, msg = retention_guard(conn, pr_id)
        if not ok:
            return False, msg
        row = conn.execute("SELECT pr_no, is_active FROM pr_requests WHERE id=?",
                           (pr_id,)).fetchone()
        if not row["is_active"]:
            return False, "already_disposed"
        conn.execute("UPDATE pr_requests SET is_active=0 WHERE id=?", (pr_id,))
        audit(conn, pr_id, (user or {}).get("username") or "system", "disposed",
              f"Record retired from the register — retention expired {msg}", ip)
        conn.commit()
        return True, msg
    finally:
        conn.close()


# --------------------------------------------------------------------------
# DOAM documents that are CONDITIONS, not attachments
# --------------------------------------------------------------------------
def set_doam_document(pr_id, field, text, user, ip=None):
    """Record the business case (§4.1 t7 / §4.2 t4) or the §4.4 justification
    memo (T&C-PUF-12) on a request. Returns (ok, msg).

    One writer for both because they are the same shape: a piece of written
    reasoning the DOAM makes a PRECONDITION of a signature. `field` is checked
    against a fixed allow-list — it is interpolated into the SQL, so it may
    never come from a request unvalidated.
    """
    if field not in ("business_case", "deviation_memo"):
        return False, "bad_field"
    body = str(text or "").strip()
    if len(body) < 20:
        # A memo is a justification, not a checkbox. Twenty characters is the
        # smallest thing that cannot be typed by accident; it does not pretend
        # to judge quality, only to stop "ok" from clearing a Board-level rule.
        return False, "too_short"
    conn = get_db()
    try:
        pr = conn.execute("SELECT pr_no, status FROM pr_requests WHERE id=?",
                          (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] in ("closed", "cancelled"):
            return False, "locked"
        conn.execute(f"UPDATE pr_requests SET {field}=? WHERE id=?", (body, pr_id))
        audit(conn, pr_id, (user or {}).get("username") or "system", field,
              ("Business case recorded" if field == "business_case"
               else "DOAM §4.4 justification memo recorded"), ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def business_case_gate(pr):
    """DOAM §4.1 tier 7 / §4.2 tier 4 — "above 10,000,000: Board approval, WITH a
    business case". Returns (ok, msg).

    Compared on egp_commitment(), the same tax-inclusive EGP figure the ladder
    routes on: the business case is a condition of the tier, so it must be
    triggered by the number that decides the tier. Using the raw net total would
    let a 9.9M + VAT order (10.9M committed) past a 10M rule.
    """
    if egp_commitment(pr) <= C.BUSINESS_CASE_OVER:
        return True, ""
    if str(_pr_field(pr, "business_case") or "").strip():
        return True, ""
    return False, "business_case_required"


def deviation_memo_gate(conn, pr_id, pr):
    """DOAM §4.4 — every off-plan grade in the table requires a JUSTIFICATION
    MEMO (T&C-PUF-12) as well as the extra signatures. deviation_grade() has
    always returned that "memo" flag and nothing has ever read it, so the extra
    approvers were being collected while the document they are supposed to be
    reading was never asked for. Returns (ok, msg)."""
    if (_pr_field(pr, "pricing_status") or "priced") != "priced":
        return True, ""              # unpriced: the pricing gate rules first
    if str(_pr_field(pr, "deviation_memo") or "").strip():
        return True, ""
    if not deviation_findings(conn, pr_id)["memo"]:
        return True, ""
    return False, "deviation_memo_required"


# --------------------------------------------------------------------------
# vendors
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Item catalogue (proc_items) — read side
# --------------------------------------------------------------------------
_ITEM_PAGE = 20        # hard cap: 19k rows must never be serialised in one go


def search_items(q, category=None, limit=_ITEM_PAGE, offset=0):
    """Type-ahead over the catalogue. Returns (results, has_more).

    COMMERCIAL LOCKOUT: cost_price is deliberately NOT selected here. Any
    requester can reach this, and a requester states WHAT they need, never what
    it costs — the cost reference is Purchasing-only, at the pricing gate.
    """
    q = (q or "").strip()
    cat = (category or "").strip()
    if len(q) < 2 and not cat:
        return [], False
    limit = max(1, min(int(limit or _ITEM_PAGE), _ITEM_PAGE))
    offset = max(0, int(offset or 0))
    where, params = ["active=1"], []
    if q:
        # code matches from the START (it is an opaque key people type in full);
        # name matches anywhere, which is how a human searches a description.
        # LOWER() on both sides: SQLite's LIKE ignores ASCII case, PostgreSQL's
        # does not, so in production "needle" matched nothing in a catalogue whose
        # rows are overwhelmingly mixed case.
        where.append("(LOWER(code) LIKE LOWER(?) OR LOWER(name) LIKE LOWER(?))")
        params += [q + "%", "%" + q + "%"]
    if cat:
        where.append("category_code=?")
        params.append(cat)
    sql = ("SELECT id, code, name, unit, category_code, category_name FROM proc_items "
           "WHERE " + " AND ".join(where) + " ORDER BY code LIMIT ? OFFSET ?")
    conn = get_db()
    try:
        rows = conn.execute(sql, tuple(params) + (limit + 1, offset)).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    has_more = len(rows) > limit
    out = [{"id": r["id"], "code": r["code"], "name": r["name"] or "",
            "unit": r["unit"] or "Pcs", "category_code": r["category_code"] or "",
            "category": r["category_name"] or ""} for r in rows[:limit]]
    if q and not offset and len(out) < limit:
        out += _near_items(q, cat, {r["id"] for r in out}, limit - len(out))
    return out, has_more


def _near_items(q, cat, skip, n):
    """The same catalogue items written differently ("paper a4" for "A4 Paper",
    "اكياس" for "أكياس", a typo). Flagged near=True so the picker does not
    treat them as a complete prefix set."""
    from app.approvals import fuzzy as fz
    if len(fz.fold(q)) < 3 or n <= 0:
        return []
    conn = get_db()
    try:
        near = [r["id"] for r in fz.search(fz.catalogue(conn), q, limit=500 if cat else n, skip=skip)]
        if not near:
            return []
        # what is shown is read live (unit, category, an item switched off since the cache)
        live = {r["id"]: r for r in conn.execute(
            "SELECT id, code, name, unit, category_code, category_name FROM proc_items "
            "WHERE active=1 AND id IN (%s)" % ",".join("?" * len(near))
            + (" AND category_code=?" if cat else ""), near + ([cat] if cat else [])).fetchall()}
    except Exception:
        return []
    finally:
        conn.close()
    return [{"id": r["id"], "code": r["code"], "name": r["name"] or "",
             "unit": r["unit"] or "Pcs", "category_code": r["category_code"] or "",
             "category": r["category_name"] or "", "near": True}
            for r in (live[i] for i in near if i in live)
            if fz.fits(q, r["name"])][:n]          # renamed since the cache, sizes kept with their labels


def item_categories():
    """[(code, name)] for the picker's category filter. Empty until an import."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT category_code cc, category_name cn FROM proc_items WHERE active=1 "
            "GROUP BY category_code, category_name ORDER BY category_code").fetchall()
        return [(r["cc"] or "", r["cn"] or "") for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def item_costs(item_ids):
    """{pr_items.item_id: {'cost': float, 'has_cost': int, 'code': str}} — the last
    known catalogue cost, for the Purchasing pricing gate ONLY. Callers must gate
    this on proc_purchasing; it is never handed to a requester."""
    ids = [int(i) for i in (item_ids or []) if str(i).strip().isdigit()]
    if not ids:
        return {}
    conn = get_db()
    try:
        ph = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, code, cost_price, has_cost FROM proc_items WHERE id IN ({ph})",
            tuple(ids)).fetchall()
        return {r["id"]: {"cost": float(r["cost_price"] or 0),
                          "has_cost": int(r["has_cost"] or 0),
                          "code": r["code"]} for r in rows}
    except Exception:
        return {}
    finally:
        conn.close()


def list_vendors(active_only=True):
    """Every vendor, each carrying its OUTSTANDING DUES — the open debit-note value
    the supplier owes back for rejected goods. Attached here, on one grouped query,
    so the figure appears wherever vendor information is already rendered instead
    of only on the one PR that raised it."""
    conn = get_db()
    try:
        sql = "SELECT * FROM proc_vendors"
        if active_only:
            sql += " WHERE is_active=1"
        sql += " ORDER BY name"
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
        dues = vendor_dues(conn)
        from app.approvals import vendors as V
        for v in rows:
            v["status"] = V.status_of(v)   # pending reads approved while that control is off
            d = dues.get(v.get("name")) or {}
            v["dues_count"], v["dues"] = d.get("count", 0), d.get("amount", 0.0)
        return rows
    finally:
        conn.close()


def _save_vendor(vendor_id, data, user, ip):
    name = (data.get("name") or "").strip()
    tax_id = (data.get("tax_id") or "").strip()
    if not name:
        return False, "name_required"
    conn = get_db()
    try:
        rows = conn.execute("SELECT id, name, tax_id FROM proc_vendors").fetchall()
        if vendor_id is not None and not any(r["id"] == vendor_id for r in rows):
            return False, "not_found"
        for r in rows:
            if r["id"] != vendor_id and (C.vendor_key(r["name"]) == C.vendor_key(name)
                    or (tax_id and tax_id.casefold() == (r["tax_id"] or "").strip().casefold())):
                return False, "duplicate_vendor"
        from app.approvals import vendors as V
        extra, bad = V.master_values(data)
        if bad:
            return False, bad
        old = None
        if vendor_id is not None:
            old = dict(conn.execute("SELECT * FROM proc_vendors WHERE id=?",
                                    (vendor_id,)).fetchone())
            old_name = next(r["name"] for r in rows if r["id"] == vendor_id)
            # History is joined by the exact name string (dues, approval, scores), so any
            # change - even case or spacing - orphans it. Compare in Python: SQLite LOWER()
            # folds ASCII only, so Turkish/accented names would slip past an SQL match.
            if name != (old_name or "").strip():
                old_key = C.vendor_key(old_name)
                for table in ("pr_requests", "pr_items", "pr_quotes", "pr_returns",
                              "pr_purchase_orders", "pr_rfqs", "mnt_spare_parts", "mnt_machines"):
                    try:
                        used = conn.execute("SELECT DISTINCT vendor FROM " + table
                                            + " WHERE vendor IS NOT NULL").fetchall()
                    except Exception:
                        conn.rollback()  # optional module table absent; clear PG's aborted txn
                        continue
                    if any(C.vendor_key(u["vendor"]) == old_key for u in used):
                        return False, "vendor_in_use"
        fields = ("name", "contact_person", "phone", "email", "address", "payment_terms",
                  "category", "rating", "notes", "tax_id")
        values = tuple(name if k == "name" else tax_id if k == "tax_id" else
                       float(data.get(k) or 0) if k == "rating" else (data.get(k) or "").strip() or None
                       for k in fields)
        uname = (user or {}).get("username") or "system"
        if vendor_id is None:
            # A new supplier is stored PENDING. With C.VENDOR_APPROVAL_REQUIRED off,
            # vendors.status_of reads pending as approved, so it works at once; if the
            # switch goes back on, nobody-approved suppliers are pending again.
            ecols = tuple(extra) + ("status", "created_by", "submitted_by")
            evals = tuple(extra.values()) + ("pending", uname, uname)
            cur = conn.execute("INSERT INTO proc_vendors (" + ",".join(fields + ecols)
                               + ",created_at) VALUES ("
                               + ",".join("?" * (len(fields) + len(ecols) + 1)) + ")",
                               values + evals + (_now(),))
            vendor_id = cur.lastrowid
            action = "vendor_created"
        else:
            conn.execute("UPDATE proc_vendors SET "
                         + ",".join(k + "=?" for k in fields + tuple(extra))
                         + " WHERE id=?", values + tuple(extra.values()) + (vendor_id,))
            action = "vendor_updated"
            changes = V.sensitive_changes(old, dict(zip(fields, values), **extra))
            if changes:
                V.back_to_pending(conn, vendor_id, old, changes, user, ip)
        # bank numbers never reach the audit in clear (masked to the last 4)
        shown = dict(zip(fields, values), **{k: (V.mask(v) if k == "bank_account_no" else v)
                                             for k, v in extra.items()})
        _wf_audit(conn, uname, action,
                  f"Vendor #{vendor_id}: {name}; fields={_json_dumps(shown)}", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def create_vendor(data, user, ip=None):
    return _save_vendor(None, data, user, ip)


def update_vendor(vendor_id, data, user, ip=None):
    return _save_vendor(vendor_id, data, user, ip)


def set_vendor_active(vendor_id, active, user, ip=None, reason=None):
    """Activate = approve / unblock (Finance or an admin, never the creator);
    deactivate = block, with a reason. See app/approvals/vendors.py."""
    from app.approvals import vendors as V
    if active:
        return V.approve_vendor(vendor_id, user, ip=ip)
    return V.block_vendor(vendor_id, reason, user, ip=ip)


# --------------------------------------------------------------------------
# attachments (vendor quotations)
# --------------------------------------------------------------------------
def add_attachment(pr_id, filename, content_type, content_b64, size, user, ip=None):
    conn = get_db()
    try:
        conn.execute(
            """INSERT INTO pr_attachments
               (pr_id, filename, content_type, size, content_b64, uploaded_by, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (pr_id, filename, content_type, size, content_b64,
             user.get("username") if user else "system", _now()))
        audit(conn, pr_id, user.get("username") if user else "system",
              "attachment", f"Attached {filename}", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def get_attachment(att_id):
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM pr_attachments WHERE id=?", (att_id,)).fetchone()
    finally:
        conn.close()


def set_item_photo(pr_id, line_id, user, ip=None, raw=None, kind=None):
    """Attach (raw + kind from rcvscan.photo_kind) or remove (raw None) the photo of
    one request line. A line has one photo: pr_items.photo_att_id is re-pointed and
    the previous photo stays with the request's documents as evidence (never deleted)."""
    uname = (user or {}).get("username") or "system"
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT i.seq, i.photo_att_id, p.pr_no FROM pr_items i "
            "JOIN pr_requests p ON p.id=i.pr_id WHERE i.id=? AND i.pr_id=?",
            (line_id, pr_id)).fetchone()
        if not row or not (raw or row["photo_att_id"]):
            return
        att_id = None
        name = "%s line %s photo%s" % (row["pr_no"] or "PR", row["seq"], kind[0] if raw else "")
        if raw:
            att_id = conn.execute(
                """INSERT INTO pr_attachments
                   (pr_id, filename, content_type, size, content_b64, uploaded_by, created_at,
                    item_photo)
                   VALUES (?,?,?,?,?,?,?,1)""",
                (pr_id, name, kind[1], len(raw), base64.b64encode(raw).decode("ascii"),
                 uname, _now())).lastrowid
        conn.execute("UPDATE pr_items SET photo_att_id=? WHERE id=?", (att_id, line_id))
        audit(conn, pr_id, uname, "attachment",
              ("Attached " + name) if raw else ("Removed the photo of line %s" % row["seq"]), ip)
        conn.commit()
    finally:
        conn.close()


def item_photo(pr_id, line_id):
    """The photo row of one line of this request, or None."""
    conn = get_db()
    try:
        return conn.execute(
            "SELECT a.filename, a.content_type, a.content_b64 FROM pr_items i "
            "JOIN pr_attachments a ON a.id=i.photo_att_id AND a.pr_id=i.pr_id "
            "WHERE i.id=? AND i.pr_id=?", (line_id, pr_id)).fetchone()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Requests for Quotation — the document that PRODUCES the competitive quotes
# --------------------------------------------------------------------------
def issue_rfqs(pr_id, vendors, user, reply_by=None, notes=None, ip=None,
               payment_terms=None):
    """Issue ONE Request for Quotation per vendor and return the rows written.

    A request for INFORMATION, not a commitment: nothing here touches the
    request's status, total, vendor or approval ladder — asking three suppliers
    what something costs must leave the requisition exactly as it was.

    Each RFQ takes its own number from doc_no(), so it is a controlled document
    like the PR and the PO. Vendors are de-duplicated within the call; asking the
    same supplier again later is a legitimate re-issue and gets its own number.

    Sourcing CLOSES once the request is approved, ordered or cancelled — the
    same rule the page applies when it hides the form. Checked here, not only in
    the template, because a direct POST reaches the endpoint whatever the page
    shows, and it wrote controlled RFQ numbers against cancelled requests.
    """
    names, seen = [], set()
    for v in (vendors or []):
        v = (v or "").strip()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            names.append(v)
    if not names:
        return False, "no_vendors"
    # The payment terms we ask for are part of the question; an RFQ without
    # them gets back prices nobody can compare.
    terms = (payment_terms or "").strip()
    if not terms:
        return False, "terms_required"
    conn = get_db()
    try:
        pr = conn.execute("SELECT pr_no, status FROM pr_requests WHERE id=?",
                          (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] in ("approved", "po_issued", "in_transit",
                            "partially_received", "received", "closed", "cancelled"):
            return False, "locked"
        uname = (user or {}).get("username") or "system"
        now = _now()
        out = []
        # Every READ path in this feature degrades on a database predating the
        # table (rfqs_for -> [], get_pr -> rfqs: [], add_quote -> no link); the
        # write was the one place left that answered a missing table with a 500.
        try:
            for vendor in names:
                cur = conn.execute(
                    """INSERT INTO pr_rfqs (pr_id, vendor, reply_by, status, sent_at,
                       created_by, notes, payment_terms) VALUES (?,?,?,'sent',?,?,?,?)""",
                    (pr_id, vendor, (reply_by or None), now, uname, (notes or None), terms))
                rfq_id = cur.lastrowid
                rfq_no = doc_no("RFQ", rfq_id)
                conn.execute("UPDATE pr_rfqs SET rfq_no=? WHERE id=?", (rfq_no, rfq_id))
                out.append({"id": rfq_id, "rfq_no": rfq_no, "vendor": vendor})
            audit(conn, pr_id, uname, "rfq_issued",
                  "%d request(s) for quotation issued: %s" % (
                      len(out), ", ".join("%s (%s)" % (r["rfq_no"], r["vendor"])
                                          for r in out)), ip)
            conn.commit()
        except Exception:
            conn.rollback()
            return False, "unavailable"
        return True, out
    finally:
        conn.close()


def rfqs_for(conn, pr_id):
    """Every RFQ issued for a request. Empty on a database predating the table.

    Each carries `excluded`: the pr_items.id this particular RFQ does NOT ask
    for. One query for the whole request rather than one per RFQ, and an empty
    set keeps every RFQ issued before §4 meaning what it meant — all lines.
    """
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM pr_rfqs WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()]
    except Exception:
        conn.rollback()
        return []
    if not rows:
        return rows
    drop = {}
    try:
        for r in conn.execute(
                "SELECT x.rfq_id, x.pr_item_id FROM pr_rfq_excluded x "
                "JOIN pr_rfqs q ON q.id = x.rfq_id WHERE q.pr_id=?", (pr_id,)).fetchall():
            drop.setdefault(r["rfq_id"], set()).add(r["pr_item_id"])
    except Exception:
        conn.rollback()                 # database predating pr_rfq_excluded
    for r in rows:
        r["excluded"] = drop.get(r["id"], set())
    return rows


# --------------------------------------------------------------------------
# multi-quote comparison
# --------------------------------------------------------------------------
def _vat_flag(raw):
    """The form's 'Subject to 14% VAT' answer as 1/0. Absent = Yes (the default)."""
    return 0 if str(raw if raw is not None else "1").strip().lower() in (
        "0", "no", "false", "off", "") else 1


def quote_after_vat(q):
    """What a quotation really costs: amount x (1 + VAT) when VAT applies, the
    bare amount when it does not or is unknown (rows older than the VAT column).
    Every ranking of quotes goes through this, so a VAT-free price is compared
    with a VAT-able one fairly."""
    amt = float(q.get("amount") or 0)
    if q.get("vat_applies"):
        return round(amt * (1 + float(q.get("vat_rate") or C.QUOTE_VAT_RATE)), 2)
    return amt


def _valid_fx(raw):
    """A usable EGP rate: a finite number above 0 and not 1 (1 is the unset
    default price_pr refuses). None otherwise."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 and abs(v - 1.0) > 1e-9 else None


def _quote_fx_fields(q):
    """Normalise a quote dict's currency ('euro' -> EUR; stored rows are never
    rewritten) and add egp_rate / after_vat_egp / rate_needed. after_vat_egp is
    None for a foreign quote with no rate: its EGP cost is unknown."""
    raw = q.get("currency")
    q["currency"] = C.currency_code(raw or "EGP") or str(raw).strip().upper()
    q["egp_rate"] = 1.0 if q["currency"] == "EGP" else _valid_fx(q.get("fx_rate"))
    q["rate_needed"] = q["egp_rate"] is None
    q["after_vat_egp"] = (None if q["rate_needed"]
                          else round(float(q.get("after_vat", quote_after_vat(q))) * q["egp_rate"], 2))
    return q


def _attach_quote_lines(conn, quotes, items):
    """Give each quote its per-line prices: q["lines"] = {pr_item_id: row} and
    q["partial"] when it prices some of the request's lines but not all. A quote
    with no lines is total-only, as every quote was before pr_quote_lines.

    The request's lines can change after quoting (warehouse qty review, owner
    deletes a line), so lines are read against the CURRENT items: a line whose
    item is gone is dropped, line_total = unit price x current qty, and the
    quote's amount becomes their sum (q["stale"] flags that it moved). Ranking
    and the matrix then agree with what is on screen."""
    qty_of = {it["id"]: float(it["qty"] or 0) for it in items}
    by_q = {}
    ids = [q["id"] for q in quotes]
    if ids:
        for cols in (", disc_type, disc_value, disc_amount", ""):
            try:
                for r in conn.execute(
                        "SELECT quote_id, pr_item_id, unit_price, qty, line_total" + cols +
                        " FROM pr_quote_lines WHERE quote_id IN (%s)" % ",".join("?" for _ in ids),
                        ids).fetchall():
                    by_q.setdefault(r["quote_id"], {})[r["pr_item_id"]] = dict(r)
                break
            except Exception:
                conn.rollback()  # database predating the table/columns
                by_q = {}
    for q in quotes:
        stored = by_q.get(q["id"], {})
        lines = {}
        for item_id, ln in stored.items():
            if item_id not in qty_of:
                continue
            qty = qty_of[item_id]
            gross = round(float(ln["unit_price"] or 0) * qty, 2)
            d, _v = disc_off(gross, ln.get("disc_type"), ln.get("disc_value"))
            lines[item_id] = dict(ln, qty=qty, line_total=round(gross - d, 2), disc_amount=d,
                                  net_unit=(round((gross - d) / qty, 4) if d and qty
                                            else float(ln["unit_price"] or 0)),
                                  # the line discount as a % of the line, for the matrix
                                  disc_pct=(round(d * 100 / gross, 2) if d and gross else 0))
        q["lines"] = lines
        q["partial"] = bool(lines) and bool(set(qty_of) - set(lines))
        q["stale"] = len(lines) != len(stored) or any(
            abs(float(stored[i]["qty"] or 0) - lines[i]["qty"]) > 1e-9 for i in lines)
        if q["stale"]:
            base = round(sum(ln["line_total"] for ln in lines.values()), 2)
            q["disc_amount"] = disc_off(base, q.get("disc_type"), q.get("disc_value"))[0]
            q["amount"] = round(base - q["disc_amount"], 2)
        # What the supplier's figure was before the quote-level discount (the
        # edit form's "amount" box): the sum of the lines, or the typed total.
        q["gross_amount"] = round(float(q.get("amount") or 0) + float(q.get("disc_amount") or 0), 2)
        f = 1.0
        if float(q.get("disc_amount") or 0) and q["gross_amount"]:
            # The quote-level discount reaches each unit too, so the per-item
            # matrix compares what the ranking does.
            f = float(q.get("amount") or 0) / q["gross_amount"]
            for ln in lines.values():
                ln["net_unit"] = round(ln["net_unit"] * f, 4)
        q["disc_pct"] = round((1 - f) * 100, 2)        # the quote discount as a %
        for ln in lines.values():
            ln["net_total"] = round(ln["line_total"] * f, 2)

        q["disc_total"] = round(float(q.get("disc_amount") or 0)
                                + sum(float(ln.get("disc_amount") or 0) for ln in lines.values()), 2)


def _quote_lines_from(conn, pr_id, posted, discs=None):
    """Validate posted unit prices {pr_item_id: raw} against THIS request's lines.

    Returns (lines, error) with lines = [(pr_item_id, unit, qty, line_total,
    disc_type, disc_value, disc_amount)]; `discs` maps pr_item_id -> (type,
    value) for the supplier's discount on that line. A blank = the supplier did
    not quote that line. The line total (after its discount) uses the request's
    own quantity, never a posted figure."""
    discs = discs or {}
    lines = []
    for it in conn.execute("SELECT id, qty FROM pr_items WHERE pr_id=? ORDER BY seq, id",
                           (pr_id,)).fetchall():
        raw = posted.get(it["id"], posted.get(str(it["id"])))
        if raw is None or not str(raw).strip():
            continue
        try:
            unit = float(str(raw).strip())
        except ValueError:
            return None, "bad_amount"
        if not math.isfinite(unit) or unit < 0:
            return None, "bad_amount"
        qty = float(it["qty"] or 0)
        gross = round(unit * qty, 2)
        kind, raw_d = discs.get(it["id"], discs.get(str(it["id"]))) or (None, None)
        kind = kind if kind in DISC_TYPES else None
        d, v = disc_off(gross, kind, raw_d)
        lines.append((it["id"], unit, qty, round(gross - d, 2),
                      kind if v else None, v or None, d or None))
    return lines, ""


def _save_quote_lines(conn, quote_id, lines):
    conn.execute("DELETE FROM pr_quote_lines WHERE quote_id=?", (quote_id,))
    now = _now()
    for item_id, unit, qty, total, dk, dv, da in lines:
        if dk:
            conn.execute("INSERT INTO pr_quote_lines (quote_id, pr_item_id, unit_price, qty, "
                         "line_total, created_at, disc_type, disc_value, disc_amount) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (quote_id, item_id, unit, qty, total, now, dk, dv, da))
        else:   # byte-for-byte the insert that always ran
            conn.execute("INSERT INTO pr_quote_lines (quote_id, pr_item_id, unit_price, qty, "
                         "line_total, created_at) VALUES (?,?,?,?,?,?)",
                         (quote_id, item_id, unit, qty, total, now))


def quote_matrix(items, quotes):
    """Items x the quotes that carry line prices, for the per-item comparison.
    Each cell is the quote's line (or None = not quoted); cell["best"] marks the
    lowest unit price on that item when two or more suppliers priced it (ties
    are all marked). None when no quote has line prices."""
    cols = [q for q in quotes if q.get("lines")]
    if not cols:
        return None
    # One currency: compared as quoted. Mixed: on the EGP equivalent, and a
    # foreign column with no rate is never called the best.
    mixed = len({C.currency_code(q.get("currency") or "EGP") or q.get("currency")
                 for q in cols}) > 1
    fac = [(_quote_fx_fields(dict(q))["egp_rate"] if mixed else 1.0) for q in cols]
    rows = []
    for it in items:
        cells = [q["lines"].get(it["id"]) for q in cols]
        # Compared AFTER each supplier's line discount: the unit that is paid for.
        cmp_ = [(c.get("net_unit", c["unit_price"]) * f if c and f is not None else None)
                for c, f in zip(cells, fac)]
        prices = [p for p in cmp_ if p is not None]
        best = min(prices) if len(prices) > 1 else None
        rows.append({"item": it, "cells": [
            dict(c, best=(best is not None and p is not None and abs(p - best) < 1e-9))
            if c else None for c, p in zip(cells, cmp_)]})
    return {"quotes": cols, "rows": rows}


# A quotation counts only with the supplier's own document behind it: a figure
# typed into a form is not evidence. Rows from before this rule may lack one.
_Q_HAS_FILE = "(content_b64 IS NOT NULL AND content_b64 <> '')"


def add_quote(pr_id, data, user, filename=None, content_type=None, content_b64=None, ip=None):
    terms = (data.get("payment_terms") or "").strip()
    if not terms:
        return False, "terms_required"
    if not content_b64:
        return False, "attachment_required"
    vat = _vat_flag(data.get("vat_applies"))
    # A known code only ("euro" -> EUR), and a foreign one carries its EGP rate:
    # without it the quote can be neither ranked nor applied to the request.
    qcur = C.currency_code(data.get("currency") or "EGP")
    if not qcur:
        return False, "bad_currency"
    fx = _valid_fx(data.get("fx_rate")) if qcur != "EGP" else None
    if qcur != "EGP" and not fx:
        return False, "quote_fx_required"
    conn = get_db()
    try:
        if any(C.vendor_key(r["name"]) == C.vendor_key(data.get("vendor") or "")
               for r in conn.execute("SELECT name FROM proc_vendors WHERE is_active=0").fetchall()):
            return False, "vendor_inactive"
        # The RFQ this quotation answers, when it answers one. Validated against
        # A requester supplying the "competitive" quotes for their own request is
        # the cheapest way past DOAM §4.3 there is: the RFQ gate counts suppliers,
        # and it cannot tell a real three-vendor comparison from three names typed
        # by the person who wants the purchase.
        _pr = conn.execute("SELECT id, requester, status FROM pr_requests WHERE id=?",
                           (pr_id,)).fetchone()
        if not _pr:
            return False, "not_found"
        if _pr["status"] in _LOCKED_SOURCING:
            return False, "locked"      # same lock as editing a quote
        _bad = _refuse_self_commercial(_pr, user, "quote")
        if _bad:
            return False, _bad
        # Priced lines make the amount: their sum, computed here. A posted
        # total is ignored then; with no priced line it is a total-only quote.
        lines, err = _quote_lines_from(conn, pr_id, data.get("lines") or {},
                                       data.get("line_discs"))
        if err:
            return False, err
        amount = (round(sum(ln[3] for ln in lines), 2) if lines
                  else _money(data.get("amount")))
        if amount is None:
            return False, "bad_amount"
        # The supplier's discount on the whole quotation: amount is stored
        # AFTER it, so ranking, the lowest badge and the RFQ gate compare what
        # would really be paid.
        qkind = data.get("disc_type") if data.get("disc_type") in DISC_TYPES else None
        qdisc, qval = disc_off(amount, qkind, data.get("disc_value"))
        amount = round(amount - qdisc, 2)

        # THIS request, so a stray id cannot attach a quote to another PR's RFQ.
        # Unresolvable (bad id, or a database predating the table) -> no link,
        # and the INSERT below is then byte-for-byte the one that always ran.
        rfq_id = None
        if str(data.get("rfq_id") or "").strip():
            try:
                row = conn.execute("SELECT id FROM pr_rfqs WHERE id=? AND pr_id=?",
                                   (int(data["rfq_id"]), pr_id)).fetchone()
                rfq_id = row["id"] if row else None
            except Exception:
                conn.rollback()
                rfq_id = None
        cur = conn.execute(
            """INSERT INTO pr_quotes
               (pr_id, vendor, amount, currency, lead_time_days, warranty,
                filename, content_type, content_b64, notes, uploaded_by, created_at,
                payment_terms, vat_applies, vat_rate"""
            + (", rfq_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)" if rfq_id
               else ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"),
            (pr_id, data.get("vendor"), amount, qcur,
             int(data["lead_time_days"]) if str(data.get("lead_time_days") or "").strip() else None,
             data.get("warranty"), filename, content_type, content_b64, data.get("notes"),
             user.get("username") if user else "system", _now(),
             terms, vat, C.QUOTE_VAT_RATE)
            + ((rfq_id,) if rfq_id else ()))
        if lines:
            _save_quote_lines(conn, cur.lastrowid, lines)
        if qval:
            conn.execute("UPDATE pr_quotes SET disc_type=?, disc_value=?, disc_amount=? "
                         "WHERE id=?", (qkind, qval, qdisc, cur.lastrowid))
        if fx:
            conn.execute("UPDATE pr_quotes SET fx_rate=? WHERE id=?", (fx, cur.lastrowid))
        if rfq_id:
            conn.execute("UPDATE pr_rfqs SET status='answered' WHERE id=?", (rfq_id,))
        audit(conn, pr_id, user.get("username") if user else "system", "quote_added",
              f"Quote from {data.get('vendor')} @ {amount:,.2f}"
              + (f" ({len(lines)} line price(s))" if lines else "")
              + (f" (answers RFQ #{rfq_id})" if rfq_id else ""), ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def _sync_line_vendors(conn, pr_id, quote_id, vendor):
    """The chosen quotation's supplier becomes the supplier on the lines it
    prices — exactly as the quote names it (Arabic or English), so the line,
    the header and the PO never show two spellings of one supplier. A quote
    with per-item lines sets only those lines; one without sets every line."""
    vendor = (vendor or "").strip()
    if not vendor:
        return
    try:
        ids = [r["pr_item_id"] for r in conn.execute(
            "SELECT pr_item_id FROM pr_quote_lines WHERE quote_id=?", (quote_id,)).fetchall()]
    except Exception:
        ids = []
    # A line whose supplier changes no longer rests on the quotation it was awarded from.
    keep = "quote_id=CASE WHEN COALESCE(vendor,'')=? THEN quote_id ELSE NULL END, vendor=?"
    if ids:
        conn.execute("UPDATE pr_items SET " + keep + " WHERE pr_id=? AND id IN (%s)"
                     % ",".join("?" * len(ids)), (vendor, vendor, pr_id, *ids))
    else:
        conn.execute("UPDATE pr_items SET " + keep + " WHERE pr_id=?", (vendor, vendor, pr_id))


def choose_quote(pr_id, quote_id, user, ip=None):
    """Mark one quote as chosen (clears the others) and adopt its vendor on the PR."""
    conn = get_db()
    try:
        q = conn.execute("SELECT * FROM pr_quotes WHERE id=? AND pr_id=?",
                         (quote_id, pr_id)).fetchone()
        if not q:
            return False, "not_found"
        if not q["content_b64"]:
            return False, "no_attachment"
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?",
                          (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        # Choosing which supplier wins, on your own request.
        _bad = _refuse_self_commercial(pr, user, "quote_choice")
        if _bad:
            return False, _bad
        if pr["status"] in ("approved", "po_issued", "in_transit",
                            "partially_received", "received", "closed", "cancelled"):
            return False, "locked"   # the vendor is fixed once the PR is approved
        from app.approvals import vendors as V
        _bad = V.award_refusal(conn, q["vendor"])   # only an APPROVED supplier wins
        if _bad:
            return False, _bad
        if _sb_quote_locked(conn, pr, quote_id):
            return False, "line_locked"   # apply_chosen_quote would refuse it after the choice
        before = _commercial_terms(conn, pr_id)
        sb_before = _sb_lines(conn, pr_id)
        conn.execute("UPDATE pr_quotes SET is_chosen=0 WHERE pr_id=?", (pr_id,))
        conn.execute("UPDATE pr_quotes SET is_chosen=1 WHERE id=?", (quote_id,))
        conn.execute("UPDATE pr_requests SET vendor=? WHERE id=?", (q["vendor"], pr_id))
        _sync_line_vendors(conn, pr_id, quote_id, q["vendor"])
        if _sb_locked(conn, pr, sb_before):
            conn.rollback()
            return False, "line_locked"
        if pr["status"] == "pending":
            _withdraw_signatures_on_changed_terms(
                conn, pr, before, (user or {}).get("username") or "system", ip,
                "Quote chosen while approval was pending")
        audit(conn, pr_id, user.get("username") if user else "system", "quote_chosen",
              f"Selected {q['vendor']} @ {q['amount']}", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()



def apply_chosen_quote(pr_id, quote_id, user, ip=None):
    """Carry the chosen quotation's prices onto the request (owner's request,
    2026-11-23): per-item quote lines set each line's unit price; a one-line
    request with no lines takes amount / qty. The quote's VAT answer becomes the
    request's VAT and its currency the request's currency. Goes through
    price_pr(), so the total, the value ladder and every pricing guard apply
    exactly as if the buyer had typed the figures.
    Returns (ok, msg); msg 'no_lines' = a multi-line quote with no per-item
    prices, which cannot be split safely; 'quote_fx_required' = a foreign quote
    with no EGP rate (on it, or on a request already in that currency) — nothing
    is applied, and the Purchasing sign-off refuses while the currencies differ
    (act_on_step), so the stale value cannot be signed; 'bad_currency' = a
    stored currency that is no known code; 'partial_other_currency' = a quote
    pricing only some lines, in another currency than the request's priced lines."""
    conn = get_db()
    try:
        q = conn.execute("SELECT * FROM pr_quotes WHERE id=? AND pr_id=?",
                         (quote_id, pr_id)).fetchone()
        if not q:
            return False, "not_found"
        from app.approvals import vendors as V
        _bad = V.award_refusal(conn, q["vendor"])
        if _bad:
            return False, _bad
        pr = conn.execute("SELECT currency, fx_rate FROM pr_requests WHERE id=?",
                          (pr_id,)).fetchone()
        items = conn.execute("SELECT id, qty, unit_price FROM pr_items WHERE pr_id=? "
                             "ORDER BY seq, id", (pr_id,)).fetchall()
        lines = []
        for cols in (", disc_type, disc_value", ""):
            try:
                lines = conn.execute("SELECT pr_item_id, unit_price" + cols + " FROM "
                                     "pr_quote_lines WHERE quote_id=?", (quote_id,)).fetchall()
                break
            except Exception:
                conn.rollback()
                lines = []
    finally:
        conn.close()
    ids = {it["id"] for it in items}
    keys = q.keys()
    qcur = C.currency_code(q["currency"] or "EGP") if "currency" in keys else "EGP"
    if not qcur:
        return False, "bad_currency"
    fx = None
    if qcur != "EGP":
        fx = _valid_fx(q["fx_rate"] if "fx_rate" in keys else None)
        if not fx and pr and C.currency_code(pr["currency"]) == qcur:
            fx = _valid_fx(pr["fx_rate"])
        if not fx:
            return False, "quote_fx_required"
    prices = {l["pr_item_id"]: float(l["unit_price"]) for l in lines
              if l["pr_item_id"] in ids and l["unit_price"] is not None}
    # A partial quote in another currency would move the whole request to that
    # currency while the lines it does not price keep figures in the old one.
    # Refuse (the sign-off gate then holds) unless those lines are still unpriced.
    if prices and set(prices) != ids and qcur != (
            C.currency_code((pr["currency"] if pr else None) or "EGP") or "") and any(
            float(it["unit_price"] or 0) for it in items if it["id"] not in prices):
        return False, "partial_other_currency"
    # The supplier's discounts travel with its prices: each quoted line's own,
    # and the quote-level one as the request discount. Every line the quote
    # prices is posted, so a discount left over from an earlier price is cleared.
    discounts = {}
    for l in lines:
        if l["pr_item_id"] in prices and "disc_type" in l.keys():
            discounts[l["pr_item_id"]] = (l["disc_type"], l["disc_value"])
    q_disc = float(q["disc_amount"] or 0) if "disc_amount" in keys else 0.0
    if not prices:
        if len(items) != 1 or not float(items[0]["qty"] or 0):
            return False, "no_lines"
        # amount is after the quote discount; the unit price is the list price
        # before it, and the discount is carried as the request discount below.
        prices = {items[0]["id"]: round((float(q["amount"] or 0) + q_disc)
                                        / float(items[0]["qty"]), 4)}
    vat_on = bool(q["vat_applies"]) if "vat_applies" in keys else False
    rate = (float(q["vat_rate"] or 0.14) if "vat_rate" in keys else 0.14) if vat_on else 0.0
    if 0 < rate <= 1:          # quotes store VAT as a fraction (0.14); requests as a percent
        rate = round(rate * 100, 4)
    meta = {"tax_rate": str(rate), "currency": qcur, "vendor": q["vendor"] or "",
            "disc_type": q["disc_type"] if "disc_type" in keys else None,
            "disc_value": q["disc_value"] if "disc_value" in keys else None}
    if fx:
        meta["fx_rate"] = str(fx)
    if q_disc and set(prices) != ids:
        # A partial quote's discount is the supplier's money off ITS lines only;
        # as a request percent it would also cut lines it never priced.
        meta.update(disc_type="val", disc_value=q_disc)
    res = price_pr(pr_id, prices, meta, user, ip=ip,
                   vendors={i: (q["vendor"] or "") for i in prices},
                   discounts={i: discounts.get(i, (None, None)) for i in prices})
    if res[0]:
        # The per-item matrix marks these lines as awarded to this quotation.
        conn = get_db()
        try:
            conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=? AND id IN (%s)"
                         % ",".join("?" * len(prices)), (quote_id, pr_id, *prices))
            conn.commit()
        finally:
            conn.close()
    return res


_LOCKED_SOURCING = ("approved", "po_issued", "in_transit", "partially_received",
                    "received", "closed", "cancelled")


def award_quote_line(pr_id, item_id, quote_id, user, ip=None):
    """Award ONE request line to ONE quotation (owner, 2026-11-25): supplier A
    may win line 1 and supplier B line 2. The line takes that quotation's unit
    price, its own line discount and its supplier; the quote-level discount is
    NOT carried (it was the supplier's money off its whole offer). The price is
    written only through price_pr(), so every pricing guard, the total, the
    ladder and the signature withdrawal apply. One PO per line vendor already
    follows from po_groups().

    The request has ONE currency and ONE VAT rate that every split PO uses, so
    a line from a quotation in another currency or with another VAT than the
    lines already priced is refused rather than silently mixed.

    Afterwards: all priced lines from one quotation -> that quotation is the
    chosen one; a mixed award -> no quotation is 'chosen' and the request's
    header vendor is the first line's (the primary PO's owner).
    Returns (ok, msg)."""
    conn = get_db()
    try:
        q = conn.execute("SELECT * FROM pr_quotes WHERE id=? AND pr_id=?",
                         (quote_id, pr_id)).fetchone()
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        item = conn.execute("SELECT id FROM pr_items WHERE id=? AND pr_id=?",
                            (item_id, pr_id)).fetchone()
        if not q or not pr or not item:
            return False, "not_found"
        _bad = _refuse_self_commercial(pr, user, "quote_choice")
        if _bad:
            return False, _bad
        if pr["status"] in _LOCKED_SOURCING:
            return False, "locked"
        if not q["content_b64"]:
            return False, "no_attachment"
        from app.approvals import vendors as V
        _bad = V.award_refusal(conn, q["vendor"])   # only an APPROVED supplier wins a line
        if _bad:
            return False, _bad
        ln = None
        for cols in (", disc_type, disc_value", ""):
            try:
                ln = conn.execute("SELECT unit_price" + cols + " FROM pr_quote_lines "
                                  "WHERE quote_id=? AND pr_item_id=?",
                                  (quote_id, item_id)).fetchone()
                break
            except Exception:
                conn.rollback()
        if not ln or ln["unit_price"] is None:
            return False, "no_line_price"
        # Lines priced by a whole-quote choice before quote_id existed rest on the
        # chosen quotation: mark them, where its price and supplier still match.
        ch = conn.execute("SELECT id, vendor FROM pr_quotes WHERE pr_id=? AND is_chosen=1",
                          (pr_id,)).fetchone()
        if ch:
            conn.execute("UPDATE pr_items SET quote_id=? WHERE pr_id=? AND quote_id IS NULL "
                         "AND unit_price>0 AND COALESCE(vendor,'')=? AND EXISTS (SELECT 1 "
                         "FROM pr_quote_lines l WHERE l.quote_id=? AND l.pr_item_id=pr_items.id "
                         "AND ABS(l.unit_price - pr_items.unit_price) < 0.0001)",
                         (ch["id"], pr_id, ch["vendor"] or "", ch["id"]))
            conn.commit()
        others = conn.execute("SELECT id, unit_price, quote_id FROM pr_items "
                              "WHERE pr_id=? AND id<>?", (pr_id, item_id)).fetchall()
        before = _commercial_terms(conn, pr_id)
    finally:
        conn.close()
    keys = q.keys()
    qcur = C.currency_code(q["currency"] or "EGP") if "currency" in keys else "EGP"
    if not qcur:
        return False, "bad_currency"
    prcur = C.currency_code(pr["currency"] or "EGP") or ""
    fx = None
    if qcur != "EGP":
        fx = _valid_fx(q["fx_rate"] if "fx_rate" in keys else None)
        if not fx and prcur == qcur:
            fx = _valid_fx(pr["fx_rate"])
        if not fx:
            return False, "quote_fx_required"
    priced = [o for o in others if float(o["unit_price"] or 0)]
    if priced and qcur != prcur:
        return False, "partial_other_currency"
    vat_on = bool(q["vat_applies"]) if "vat_applies" in keys else False
    rate = (float(q["vat_rate"] or 0.14) if "vat_rate" in keys else 0.14) if vat_on else 0.0
    if 0 < rate <= 1:          # quotes store VAT as a fraction (0.14); requests as a percent
        rate = round(rate * 100, 4)
    if priced and abs(rate - float(pr["tax_rate"] or 0)) > 1e-6:
        return False, "vat_mismatch"
    meta = {"tax_rate": str(rate), "currency": qcur}
    if fx:
        meta["fx_rate"] = str(fx)
    # A request-level discount was one supplier's money off its whole offer; once
    # the lines come from more than one quotation it belongs to nobody's PO.
    sources = {o["quote_id"] for o in priced} | {quote_id}   # None = priced by hand: its own source
    if len(sources) > 1 and (pr["disc_type"] or pr["disc_value"]):
        meta.update(disc_type=None, disc_value=None)
    dd = ((ln["disc_type"], ln["disc_value"]) if "disc_type" in ln.keys()
          else (None, None))
    price = float(ln["unit_price"])
    ok, msg = price_pr(pr_id, {item_id: price}, meta, user, ip=ip,
                       vendors={item_id: q["vendor"] or ""}, discounts={item_id: dd})
    if not ok:
        return False, msg
    conn = get_db()
    try:
        conn.execute("UPDATE pr_items SET quote_id=? WHERE id=?", (quote_id, item_id))
        rows = conn.execute("SELECT id, vendor, unit_price, quote_id FROM pr_items "
                            "WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()
        srcs = {r["quote_id"] for r in rows if float(r["unit_price"] or 0)}
        mine = {r["id"] for r in rows if r["quote_id"] == quote_id}
        # 'Chosen' = this quotation's WHOLE offer is taken: every priced line is
        # from it and every line it prices is awarded to it.
        whole = srcs == {quote_id} and all(
            r["pr_item_id"] in mine for r in conn.execute(
                "SELECT pr_item_id FROM pr_quote_lines WHERE quote_id=?", (quote_id,)).fetchall())
        conn.execute("UPDATE pr_quotes SET is_chosen=0 WHERE pr_id=?", (pr_id,))
        if whole:
            conn.execute("UPDATE pr_quotes SET is_chosen=1 WHERE id=?", (quote_id,))
        if srcs == {quote_id}:
            head = q["vendor"]
        else:
            head = (rows[0]["vendor"] if rows else None) or pr["vendor"]
        conn.execute("UPDATE pr_requests SET vendor=? WHERE id=?", (head, pr_id))
        if pr["status"] == "pending":
            # price_pr already withdrew for the price; this catches the header vendor.
            _withdraw_signatures_on_changed_terms(
                conn, pr, before, (user or {}).get("username") or "system", ip,
                "Line awarded while approval was pending")
        audit(conn, pr_id, (user or {}).get("username") or "system", "quote_line_awarded",
              "Line %s awarded to %s @ %s %s" % (item_id, q["vendor"], price, qcur), ip)
        conn.commit()
    finally:
        conn.close()
    if whole:
        # The whole offer again: price it exactly as whole-quote Choose does, so
        # its quote-level discount (cleared while the award was mixed) is back.
        ok2, msg2 = apply_chosen_quote(pr_id, quote_id, user, ip=ip)
        if not ok2:
            log.warning("award_quote_line: re-applying quote %s failed: %s", quote_id, msg2)
    return True, ""


def reaward_quote_lines(pr_id, quote_id, user, ip=None):
    """A corrected quotation that lines were awarded from (not the chosen one,
    which is re-applied whole) carries its new figures to those lines, through
    award_quote_line and so every refusal. A line it can no longer be awarded
    on keeps its price but loses the award mark, which would no longer be true.
    Returns (ok, first refusal)."""
    conn = get_db()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM pr_items WHERE pr_id=? AND quote_id=? ORDER BY seq, id",
            (pr_id, quote_id)).fetchall()]
    finally:
        conn.close()
    bad, applied = "", False
    for i in ids:
        ok, msg = award_quote_line(pr_id, i, quote_id, user, ip=ip)
        if ok:
            applied = True
            continue
        bad = bad or msg
        if msg == "line_locked":
            continue   # the line is untouched and still that quotation's award
        conn = get_db()
        try:
            conn.execute("UPDATE pr_items SET quote_id=NULL WHERE id=?", (i,))
            conn.commit()
        finally:
            conn.close()
    if bad == "line_locked" and applied:
        bad = "line_locked_partial"
    return not bad, bad


# --- supplier quotation editing (Procurement & Warehouse spec §5) -----------
_QUOTE_EDITABLE = ("vendor", "amount", "currency", "lead_time_days", "warranty", "notes",
                   "payment_terms", "vat_applies")


def _vendor_id_for(conn, name):
    """The vendors row this quotation belongs to, matched on name without case.

    A quotation line that is not linked to a vendor is a price with nobody
    behind it: vendor scoring, the approved-supplier check and the three-way
    match all key on the id, and all three silently skipped a quote typed by
    hand. NULL stays legal — a one-off supplier that is not on the master yet
    should not block a price being recorded.
    """
    name = (name or "").strip()
    if not name:
        return None
    try:
        row = conn.execute(
            "SELECT id FROM proc_vendors WHERE LOWER(name)=LOWER(?) LIMIT 1",
            (name,)).fetchone()
        return row["id"] if row else None
    except Exception:
        return None


def update_quote(quote_id, data, user=None, ip=None, filename=None, content_type=None,
                 content_b64=None, pr_id=None):
    """Correct a supplier quotation already on file.

    The CHOSEN quotation may be corrected too (owner, 2026-11-24: with one
    quotation there is no "choose another first"), but only while the request
    is open — the same statuses price_pr() locks — and not by its requester.
    The caller re-applies it to the request (apply_chosen_quote), and price_pr
    withdraws any signature the changed terms invalidate. It still cannot be
    REMOVED (delete_quote).

    The currency must be a known code ("euro" -> EUR), and a foreign one needs
    its EGP rate. A bare file attach (no fields posted) moves no figure and is
    never held up for either.

    Returns (ok, msg).
    """
    conn = get_db()
    try:
        q = conn.execute("SELECT * FROM pr_quotes WHERE id=?", (quote_id,)).fetchone()
        if not q or (pr_id is not None and q["pr_id"] != pr_id):
            return False, "not_found"
        pr = conn.execute("SELECT id, requester, status FROM pr_requests WHERE id=?",
                          (q["pr_id"],)).fetchone()
        if pr and pr["status"] in ("approved", "po_issued", "in_transit",
                                   "partially_received", "received", "closed", "cancelled"):
            return False, "locked"
        if pr and (q["is_chosen"] or conn.execute(
                "SELECT 1 FROM pr_items WHERE quote_id=? LIMIT 1", (quote_id,)).fetchone()):
            # Re-pricing the chosen (or a line's awarded) offer is choosing its
            # price: same rule as choose_quote.
            _bad = _refuse_self_commercial(pr, user, "quote_choice")
            if _bad:
                return False, _bad
            # Its corrected prices could not reach the request (apply_chosen_quote
            # / award refuse a supplier that is not approved), so the quote and
            # the request lines would disagree: refuse before saving either.
            from app.approvals import vendors as V
            for _v in {q["vendor"], data.get("vendor", q["vendor"])}:
                _bad = V.award_refusal(conn, _v)
                if _bad:
                    return False, _bad

        # Line prices, when the form posted them: they replace the quote's lines
        # and, when any is priced, their sum replaces the posted amount.
        lines = None
        if "lines" in data:
            lines, err = _quote_lines_from(conn, q["pr_id"], data.get("lines") or {},
                                           data.get("line_discs"))
            if err:
                return False, err
            if lines:
                data = dict(data, amount=round(sum(ln[3] for ln in lines), 2))
        # The quote-level discount: posted, or the one already on file. The
        # posted amount (or the lines' sum) is BEFORE it; the stored amount after.
        qk = lambda c: q[c] if c in q.keys() else None             # noqa: E731
        disc_posted = "disc_type" in data or "disc_value" in data
        dkind = data.get("disc_type") if disc_posted else qk("disc_type")
        dkind = dkind if dkind in DISC_TYPES else None
        dval_in = data.get("disc_value") if disc_posted else qk("disc_value")
        qdisc, qval = 0.0, 0.0
        if dkind or qk("disc_amount"):
            if "amount" in data:
                base = _money(data.get("amount"))
                if base is None:
                    return False, "bad_amount"
            else:
                base = float(q["amount"] or 0) + float(qk("disc_amount") or 0)
            qdisc, qval = disc_off(base, dkind, dval_in)
            data = dict(data, amount=round(base - qdisc, 2))

        sets, args, changed = [], [], []
        for col in _QUOTE_EDITABLE:
            if col not in data:
                continue
            raw = data.get(col)
            if col == "amount":
                try:
                    val = float(raw or 0)
                except (TypeError, ValueError):
                    return False, "bad_amount"
                if val < 0:
                    return False, "bad_amount"
            elif col == "lead_time_days":
                val = int(raw) if str(raw or "").strip().isdigit() else None
            elif col == "vat_applies":
                if not str(raw or "").strip():
                    continue                  # "Unknown" left as is: not an answer
                val = _vat_flag(raw)
            elif col == "payment_terms" and not str(raw or "").strip():
                return False, "terms_required"
            elif col == "currency":
                val = C.currency_code(raw or "EGP")
                if not val:
                    return False, "bad_currency"
            else:
                val = (str(raw).strip() or None) if raw is not None else None
            if (q[col] if col in q.keys() else None) == val:
                continue
            sets.append("%s=?" % col)
            args.append(val)
            changed.append("%s: %s -> %s" % (col, q[col] if col in q.keys() else "—", val))

        if (dkind if qval else None, qval or None, qdisc or None) != (
                qk("disc_type"), qk("disc_value"), qk("disc_amount")) and (
                qval or qk("disc_amount") or qk("disc_type")):
            sets += ["disc_type=?", "disc_value=?", "disc_amount=?"]
            args += [dkind if qval else None, qval or None, qdisc or None]
            changed.append("discount: %s -> %s" % (qk("disc_amount") or 0, qdisc))
        if data:
            cur_after = C.currency_code(
                (data.get("currency") if "currency" in data else q["currency"]) or "EGP")
            if not cur_after:
                return False, "bad_currency"
            fx_new = None
            if cur_after != "EGP":
                # A posted rate, or the one on file — but only for the SAME currency.
                fx_new = _valid_fx(
                    data["fx_rate"] if str(data.get("fx_rate") or "").strip()
                    else qk("fx_rate") if cur_after == C.currency_code(q["currency"] or "EGP")
                    else None)
                if not fx_new:
                    return False, "quote_fx_required"
            if (fx_new or None) != (qk("fx_rate") or None):
                sets.append("fx_rate=?")
                args.append(fx_new)
                changed.append("FX rate: %s -> %s" % (qk("fx_rate") or "—", fx_new or "—"))
        if "vat_applies=?" in sets and not (q["vat_rate"] if "vat_rate" in q.keys() else None):
            sets.append("vat_rate=?")         # an old row gets the rate with its answer
            args.append(C.QUOTE_VAT_RATE)
        if "vendor" in data:
            vid = _vendor_id_for(conn, data.get("vendor"))
            if vid != (q["vendor_id"] if "vendor_id" in q.keys() else None):
                sets.append("vendor_id=?")
                args.append(vid)
        lines_changed = False
        if lines is not None:
            # Unit price AND qty: a re-save after the request's qty changed must
            # refresh the frozen line totals. Tolerance, not ==, on floats.
            old = {r["pr_item_id"]: (r["unit_price"], r["qty"], r["line_total"])
                   for r in conn.execute(
                       "SELECT pr_item_id, unit_price, qty, line_total FROM pr_quote_lines "
                       "WHERE quote_id=?", (quote_id,)).fetchall()}
            new = {ln[0]: (ln[1], ln[2], ln[3]) for ln in lines}
            # line_total is after the line discount, so a discount change shows here.
            lines_changed = old.keys() != new.keys() or any(
                abs(float(old[k][0] or 0) - new[k][0]) > 1e-9
                or abs(float(old[k][1] or 0) - new[k][1]) > 1e-9
                or abs(float(old[k][2] or 0) - new[k][2]) > 1e-9 for k in new)
            if lines_changed:
                changed.append("line prices: %d line(s)" % len(lines))
        if content_b64:
            sets += ["filename=?", "content_type=?", "content_b64=?"]
            args += [filename, content_type, content_b64]
            changed.append("file: %s -> %s" % (q["filename"] or "none", filename))
        if not sets and not lines_changed:
            return True, "no_change"

        if sets:
            conn.execute("UPDATE pr_quotes SET %s WHERE id=?" % ", ".join(sets),
                         args + [quote_id])
        if lines_changed:
            _save_quote_lines(conn, quote_id, lines)
        audit(conn, q["pr_id"], (user or {}).get("username") or "system", "quote_edited",
              "Quotation from %s amended — %s" % (q["vendor"] or "?", "; ".join(changed) or "vendor link"),
              ip)
        conn.commit()
        return True, ""
    except Exception as exc:                                      # noqa: BLE001
        conn.rollback()
        log.warning("update_quote %s failed: %s", quote_id, exc)
        return False, "unavailable"
    finally:
        conn.close()


def delete_quote(quote_id, user=None, ip=None):
    """Remove a supplier quotation.

    The chosen quotation cannot be removed: it is what the request's price
    rests on (it can be corrected — update_quote). Everything else is a price that was offered and is no longer on the
    table, and the audit line keeps what it said.
    """
    conn = get_db()
    try:
        q = conn.execute("SELECT * FROM pr_quotes WHERE id=?", (quote_id,)).fetchone()
        if not q:
            return False, "not_found"
        if q["is_chosen"]:
            return False, "chosen"
        if conn.execute("SELECT 1 FROM pr_items WHERE quote_id=? LIMIT 1",
                        (quote_id,)).fetchone():
            return False, "awarded"   # a line's price rests on it
        pr = conn.execute("SELECT status FROM pr_requests WHERE id=?",
                          (q["pr_id"],)).fetchone()
        if pr and pr["status"] in ("approved", "po_issued", "in_transit",
                                   "partially_received", "received", "closed", "cancelled"):
            return False, "locked"
        conn.execute("DELETE FROM pr_quote_lines WHERE quote_id=?", (quote_id,))
        conn.execute("DELETE FROM pr_quotes WHERE id=?", (quote_id,))
        # The RFQ it answered is unanswered again if nothing else replied to it.
        rid = q["rfq_id"] if "rfq_id" in q.keys() else None
        if rid:
            left = conn.execute("SELECT COUNT(*) n FROM pr_quotes WHERE rfq_id=?",
                                (rid,)).fetchone()["n"]
            if not left:
                conn.execute("UPDATE pr_rfqs SET status='sent' WHERE id=?", (rid,))
        audit(conn, q["pr_id"], (user or {}).get("username") or "system", "quote_removed",
              "Quotation from %s (%s %s) removed"
              % (q["vendor"] or "?", q["amount"], q["currency"] or ""), ip)
        conn.commit()
        return True, ""
    except Exception as exc:                                      # noqa: BLE001
        conn.rollback()
        log.warning("delete_quote %s failed: %s", quote_id, exc)
        return False, "unavailable"
    finally:
        conn.close()


def get_quote(quote_id):
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM pr_quotes WHERE id=?", (quote_id,)).fetchone()
    finally:
        conn.close()


def quote_comparison(quotes):
    """Given a PR's quotes, return the min and the potential saving vs the max —
    on the AFTER-VAT figure, so a VAT-free quote is compared fairly.

    Quotes in ONE currency compare as quoted (basis 'same', figures in that
    currency). Mixed currencies compare on the EGP equivalent (basis 'egp'); a
    foreign quote with no rate is left out — it is never called the lowest."""
    quotes = [q for q in quotes if q.get("amount")]
    curs = {C.currency_code(q.get("currency") or "EGP") or q.get("currency") for q in quotes}
    if len(curs) <= 1:
        basis, cur = "same", (curs.pop() if curs else "EGP")
        amts = [quote_after_vat(q) for q in quotes]
    else:
        basis, cur = "egp", "EGP"
        amts = [v for v in (_quote_fx_fields(dict(q, after_vat=quote_after_vat(q)))["after_vat_egp"]
                            for q in quotes) if v is not None]
    out = {"basis": basis, "currency": cur}
    if basis == "egp" and (len(amts) < len(quotes) or len(amts) < 2):
        # a foreign quote's EGP cost is unknown: nothing can be called lowest
        return dict(out, lowest=None, saving=0)
    if len(amts) < 2:
        return dict(out, lowest=min(amts) if amts else None, saving=0)
    return dict(out, lowest=min(amts), highest=max(amts), saving=round(max(amts) - min(amts), 2))


def _pr_field(pr, key, default=None):
    """Read a column off a PR row (dict, sqlite3.Row or _PGRow) tolerantly —
    a missing column (pre-migration database) returns `default`, never raises."""
    if pr is None:
        return default
    try:
        if isinstance(pr, dict):
            return pr.get(key, default)
        return pr[key]
    except (KeyError, IndexError):
        return default


def _chosen_quote(conn, pr_id):
    """The request's chosen quotation as a dict with the _quote_fx_fields
    figures, or None. Fails soft (None) on a database without the columns."""
    # Never SELECT *: content_b64 is the supplier's file (MBs), read on every
    # request page and sign-off. Newest columns first, as in get_pr.
    r = None
    for extra in (", vat_applies, vat_rate, disc_type, disc_value, disc_amount, fx_rate",
                  ", vat_applies, vat_rate, disc_type, disc_value, disc_amount",
                  ", vat_applies, vat_rate", ""):
        try:
            r = conn.execute("SELECT id, pr_id, vendor, amount, currency, is_chosen" + extra
                             + " FROM pr_quotes WHERE pr_id=? AND is_chosen=1 "
                             "ORDER BY id LIMIT 1", (pr_id,)).fetchone()
            break
        except Exception:
            conn.rollback()
    if not r:
        return None
    q = dict(r)
    # Against the CURRENT lines, as the page shows it (a qty cut after quoting).
    _attach_quote_lines(conn, [q], conn.execute(
        "SELECT id, qty FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall())
    q["after_vat"] = quote_after_vat(q)
    return _quote_fx_fields(q)


def rfq_gate_check(conn, pr):
    """RFQ / competitive-quotation gate for the Purchasing sign-off: see
    rfq_requirement(). Returns (ok, msg)."""
    r = rfq_requirement(conn, pr)
    return r["ok"], r["msg"]


def rfq_requirement(conn, pr):
    """RFQ / competitive-quotation gate for the Purchasing sign-off (pure check,
    no writes). A PRICED request whose total is at/above the rfq_value_threshold
    setting (override -> C.RFQ_VALUE_THRESHOLD) must carry at least
    rfq_quote_min (override -> C.RFQ_QUOTE_MIN) competing vendor quotes — unless
    Purchasing has recorded a single-source justification on the PR.

    `pr` is the pr_requests row (dict or Row). Returns (ok, msg):
    (False, "needs_quotes") when the rule blocks the sign-off, else (True, "").

    rfq_requirement() is the same rule reporting its numbers — required, have
    (distinct suppliers with a file), value (EGP, BEFORE VAT) — so the page
    badge and the refusal can never disagree with the gate again."""
    out = {"ok": True, "msg": "", "required": 0, "have": 0, "value": 0.0,
           "single_source": False}
    if (_pr_field(pr, "pricing_status") or "priced") != "priced":
        return out               # unpriced: the pricing gate rules first
    # Threshold is EGP-based: compare the EGP-EQUIVALENT total (fx-converted),
    # not the raw foreign figure — a 60,000 TRY (~3,000 EGP) order must not
    # trigger the competitive-quote rule meant for 25,000+ EGP purchases.
    # The quote COUNT is judged BEFORE VAT (owner's decision, 2026-11-24);
    # approval ROUTING still uses the VAT-inclusive egp_commitment().
    try:
        total = float(egp_total(pr))
    except (TypeError, ValueError):
        total = 0.0
    # The chosen quotation is what will really be ordered: when its EGP cost is
    # known and above the request's (its prices did not reach the request), the
    # rule counts IT, never the stale lower figure. Only ever raises the value.
    # Same currency = it was applied (or priced by hand): the request value rules.
    ch = _chosen_quote(conn, _pr_field(pr, "id"))
    _pcur = _pr_field(pr, "currency") or "EGP"
    if ch and ch["egp_rate"] and ch["currency"] != (C.currency_code(_pcur) or _pcur):
        total = max(total, round(float(ch.get("amount") or 0) * ch["egp_rate"], 2))
    # Framework agreements: a line drawn against an agreement (see
    # imports.rfq_waiver) needs no competitive quotes; the rest of the request
    # is judged on its own NET value. DOAM 4.4 below still applies to every
    # line, agreement price included. Nothing here touches the ladder.
    from app.approvals import imports as _imp
    _fa = _imp.rfq_waiver(conn, pr)
    if _fa["lines"]:
        out["agreement_lines"] = _fa["lines"]
        out["agreement"] = _fa["all"]
        total = max(0.0, total - _fa["egp"])
    out["value"] = round(total, 2)
    # DOAM §4.3 bands when the matrix is in force: 1 quote up to 50,000, three to
    # 500,000, three plus negotiation to 2,000,000, formal tender above that. The
    # flat "2 quotes at 25,000" setting was the pre-DOAM rule and stays as the
    # fallback so a database with the matrix switched off behaves as it always did.
    if C.DOAM_IN_FORCE:
        band = C.sourcing_band(total)
        required_quotes = band["quotes"]
        # The lowest band is "One quotation — buyer records the price basis". It
        # is ONE, not none: returning early here let a 48,000 EGP purchase be
        # signed with no recorded price basis at all, which is the opposite of
        # what the band says. A genuinely uncontested buy still has to carry a
        # single-source justification, which is checked just below.
        required_quotes = max(1, required_quotes)
        if _fa["all"]:
            required_quotes = 0      # every line rests on an approved agreement price
    else:
        if total < num_setting(conn, "rfq_value_threshold"):
            return out           # below the competitive-quote threshold
        required_quotes = num_setting(conn, "rfq_quote_min")
    # DOAM §4.4 — an off-plan PRICE (anything over the target) requires three
    # competitive quotes whatever the order is worth. deviation_grade() has
    # always returned that flag and nothing read it, so a small order priced 40%
    # over target satisfied the value band's single quote and nothing else. Only
    # ever RAISES the requirement; a band that already demands three stays three.
    # Fails soft: a grading error must not invent a quote requirement.
    try:
        if deviation_findings(conn, _pr_field(pr, "id"))["quotes"]:
            required_quotes = max(required_quotes, 3)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "DOAM 4.4: deviation quote requirement unavailable (%s)", exc)
    if _fa["all"] and not required_quotes:
        return out               # all-agreement request priced on plan
    out["required"] = int(required_quotes)
    if str(_pr_field(pr, "single_source_reason") or "").strip():
        out["single_source"] = True
        # Justified single/sole-source purchase — but a quote on file for it
        # still has to be the supplier's document, not a typed figure.
        row = conn.execute("SELECT COUNT(*) n, SUM(CASE WHEN " + _Q_HAS_FILE
                           + " THEN 1 ELSE 0 END) f FROM pr_quotes WHERE pr_id=?",
                           (_pr_field(pr, "id"),)).fetchone()
        out["have"] = int(row["f"] or 0)
        if int(row["n"] or 0) and not int(row["f"] or 0):
            out.update(ok=False, msg="needs_quote_file")
        return out
    # "Competitive" means distinct VENDORS, not just distinct quote rows — two quotes
    # typed against the same supplier must not satisfy the rule. Only quotes
    # with the supplier's file attached count.
    try:
        n = conn.execute("SELECT COUNT(DISTINCT NULLIF(TRIM(vendor),'')) c FROM pr_quotes "
                         "WHERE pr_id=? AND " + _Q_HAS_FILE,
                         (_pr_field(pr, "id"),)).fetchone()["c"]
    except Exception:
        n = conn.execute("SELECT COUNT(*) c FROM pr_quotes WHERE pr_id=? AND " + _Q_HAS_FILE,
                         (_pr_field(pr, "id"),)).fetchone()["c"]
    out["have"] = int(n or 0)
    if out["have"] < required_quotes:
        out.update(ok=False, msg="needs_quotes")
    return out


# --------------------------------------------------------------------------
# Waiting for Purchasing (quotes): a rung ABOVE a signed Purchasing rung that
# the quote rule blocks. Only Purchasing can fix it (quotes with files from
# distinct suppliers, or a single-source justification), so the page says so
# up front and Purchasing — nobody else — is told. act_on_step stays the guard.
# --------------------------------------------------------------------------
QUOTE_WAIT_NOTICE = "quotes_needed_notice"
_QW_SWEEP_EVERY = 300           # seconds between quote-wait sweeps per process
_QW_LAST = [float("-inf")]


def _qw_since():
    return (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")


def quote_wait(conn, pr):
    """rfq_requirement()'s dict plus 'stage' (the blocked rung) when the CURRENT
    rung sits past a signed Purchasing rung and the quote checks act_on_step
    runs there would refuse it — same checks, same order, same numbers, msg in
    needs_quotes / needs_quote_file / chosen_quote_no_file — else None. Read only."""
    if _pr_field(pr, "status") != "pending":
        return None
    pr_id = _pr_field(pr, "id")
    cur = conn.execute("SELECT stage FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
                       (pr_id, _pr_field(pr, "current_seq"))).fetchall()
    if (not cur or any(s["stage"] == PRICING_GATE_STAGE for s in cur)
            or not _at_or_past_pricing_gate(conn, pr_id, cur[0])):
        return None
    r = rfq_requirement(conn, pr)
    if r["ok"]:
        if not conn.execute("SELECT 1 FROM pr_quotes WHERE pr_id=? AND is_chosen=1 AND NOT "
                            + _Q_HAS_FILE + " LIMIT 1", (pr_id,)).fetchone():
            return None
        r["msg"] = "chosen_quote_no_file"
    r["stage"] = cur[0]["stage"]
    return r


def _quote_wait_body(pr, w):
    # English source; notif_text.BODIES carries the AR / TR patterns.
    where = "%s cannot be signed at %s" % (_pr_field(pr, "pr_no"), stage_label(w["stage"]))
    if w["msg"] == "needs_quotes" and w["required"] == 1:
        return ("%s until it has a quotation with the supplier's file. "
                "Add it or record a single-source justification." % where)
    if w["msg"] == "needs_quotes":
        return ("%s until it has %d quotes from different suppliers, each with its file "
                "(it has %d). Add them or record a single-source justification."
                % (where, w["required"], w["have"]))
    if w["msg"] == "needs_quote_file":
        return ("%s: a quotation on file has no supplier document. "
                "Attach the file to each quotation." % where)
    return "%s: the chosen quotation has no supplier file. Attach it." % where


def quotes_needed_notice(conn, pr, w):
    """Tell Purchasing that the rung past theirs waits on quotes `w` (quote_wait):
    the person who signed THIS request's Purchasing rung while their account is
    active and still signs Purchasing, else whoever may sign the Purchasing stage,
    else (nobody there) the proc admins who fix the ladder — never the requester.
    At most once per request per 24h — the audit row is the stamp, names who was
    told and is written even when nobody could be. Returns the usernames told.
    The caller commits."""
    pr_id = _pr_field(pr, "id")
    # shortcut: check-then-insert, so two workers in the same instant can both
    # tell once; the stamp stops anything more. Lock the pr_requests row if it matters.
    if conn.execute("SELECT 1 FROM pr_events WHERE pr_id=? AND action=? AND created_at>? LIMIT 1",
                    (pr_id, QUOTE_WAIT_NOTICE, _qw_since())).fetchone():
        return []
    row = conn.execute(
        "SELECT s.approver_user u FROM pr_steps s JOIN users x ON x.username=s.approver_user "
        "WHERE s.pr_id=? AND s.stage=? AND s.status='approved' AND x.is_active=1 "
        "AND COALESCE(x.account_status,'active')='active' ORDER BY s.id DESC LIMIT 1",
        (pr_id, PRICING_GATE_STAGE)).fetchone()
    me = {_pr_field(pr, "requester")}
    staff = set(eligible_approvers(conn, PRICING_GATE_STAGE)) - me
    told = (([row["u"]] if row and row["u"] in staff else sorted(staff))
            or sorted(set(_proc_admins(conn)) - me))
    if told:
        notify_users(conn, told, "warning", "Quotes needed before the next signature",
                     _quote_wait_body(pr, w), link=_pr_link(pr_id) + "#prQuotes")
    audit(conn, pr_id, "system", QUOTE_WAIT_NOTICE,
          "%s waits on quotes (%s) — Purchasing told: %s"
          % (stage_label(w["stage"]), w["msg"], ", ".join(told) or "nobody"))
    return told


def _quote_refusal_notice(conn, pr, step):
    """act_on_step refused a rung on the quote rule: when that rung is past
    Purchasing, tell Purchasing (deduped). A notice failure never changes the refusal."""
    if step["stage"] == PRICING_GATE_STAGE:
        return
    try:
        w = quote_wait(conn, pr)
        if w and quotes_needed_notice(conn, pr, w):
            conn.commit()
    except Exception:  # noqa: BLE001
        log.warning("quotes-needed notice skipped", exc_info=True)


def mark_quote_wait(rows, cap=10):
    """Queue rows (my_queue dicts) waiting on Purchasing for quotes get
    pr['_quote_wait'] (truthy). Cheap for any queue length: one IN query finds the
    rows Purchasing was told about in the last 24h (the stamp the sweep and every
    refusal write); only those rerun quote_wait, so a request Purchasing has just
    fixed drops the badge at once. A brand-new wait shows from the next sweep."""
    rows = [r for r in rows if r.get("_stage") != PRICING_GATE_STAGE]
    if not rows:
        return
    conn = get_db()
    try:
        ids = [r["id"] for r in rows]
        stamped = {x["pr_id"] for x in conn.execute(
            "SELECT DISTINCT pr_id FROM pr_events WHERE action=? AND created_at>? "
            "AND pr_id IN (%s)" % ",".join("?" * len(ids)),
            [QUOTE_WAIT_NOTICE, _qw_since()] + ids)}
        for i, r in enumerate([r for r in rows if r["id"] in stamped]):
            # shortcut: stamped rows past `cap` keep the badge unchecked (stamp <= 24h old)
            w = quote_wait(conn, r) if i < cap else {"msg": "stamped"}
            if w:
                r["_quote_wait"] = w["msg"]
    except Exception:  # noqa: BLE001 — a hint must never cost the queue
        log.warning("quote-wait queue badge skipped", exc_info=True)
    finally:
        conn.close()


def run_quote_wait_sweep():
    """Tell Purchasing about each pending request whose current rung, past a
    signed Purchasing rung, waits on quotes. Requests already stamped in the last
    24h are dropped in SQL before the rule runs. Own connection, one commit per
    request: a failing check rolls back only itself (PostgreSQL aborts the whole
    transaction on any error), never the SLA escalations. Returns how many told."""
    conn = get_db()
    n = 0
    try:
        prs = conn.execute(
            "SELECT * FROM pr_requests p WHERE p.status='pending' "
            "AND p.id IN (SELECT pr_id FROM pr_steps WHERE stage=? AND status='approved') "
            "AND NOT EXISTS (SELECT 1 FROM pr_events e WHERE e.pr_id=p.id "
            "AND e.action=? AND e.created_at>?)",
            (PRICING_GATE_STAGE, QUOTE_WAIT_NOTICE, _qw_since())).fetchall()
        for pr in prs:
            try:
                w = quote_wait(conn, pr)
                if w and quotes_needed_notice(conn, pr, w):
                    n += 1
                conn.commit()
            except Exception:  # noqa: BLE001
                conn.rollback()
                log.warning("quotes-needed sweep skipped %s", pr["id"], exc_info=True)
    finally:
        conn.close()
    return n


def maybe_run_quote_wait_sweep():
    """Throttled entry for the notification feed's background pass — it may
    email, so it never rides a page load."""
    now = time.monotonic()
    if now - _QW_LAST[0] < _QW_SWEEP_EVERY:
        return 0
    _QW_LAST[0] = now
    from app.approvals import scheduler
    return scheduler.exclusive(run_quote_wait_sweep) or 0   # 0 while a pass runs


def attach_ejr(pr_id, ejr_id, user, ip=None):
    """Cite an APPROVED Engineering Justification Report on a requisition.

    Without this the DOAM §6 gate is unsatisfiable: it refuses any spares/MRO
    request that has no report, and nothing could put one there — so switching
    the gate on blocked maintenance purchasing outright. The report must already
    be approved, because the whole control is that Engineering signs BEFORE
    Procurement accepts (Table 13 step 3); letting a draft be attached would let
    the requester supply their own justification and move on.
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, ejr_no, status FROM mnt_eng_justifications "
            "WHERE id=? AND is_active=1", (ejr_id,)).fetchone()
        if not row:
            return False, "ejr_not_found"
        if row["status"] != "approved":
            return False, "ejr_not_approved"
        conn.execute("UPDATE pr_requests SET ejr_id=? WHERE id=?", (ejr_id, pr_id))
        audit(conn, pr_id, (user or {}).get("username") or "system", "ejr_attached",
              f"Engineering Justification {row['ejr_no']} cited", ip)
        conn.commit()
        return True, row["ejr_no"]
    except Exception:
        conn.rollback()
        return False, "error"
    finally:
        conn.close()


def _append_single_source_rung(conn, pr_id, pr):
    """Add the DOAM §4.3 escalation rung to a PR already in flight. Caller
    commits. Idempotent: a PR whose justification is edited twice does not
    collect two extra signatures."""
    rows = conn.execute("SELECT seq, stage FROM pr_steps WHERE pr_id=? ORDER BY seq",
                        (pr_id,)).fetchall()
    stages = [r["stage"] for r in rows]
    kind = _pr_field(pr, "expenditure_kind")
    extra = C.single_source_stage(stages, kind)
    if not extra:
        return None
    seq = max([r["seq"] for r in rows] or [0]) + 1
    _roles = stage_roles_map(conn)
    e_role, e_from, why = _esc_columns(conn, extra, pr["requester"], _roles,
                                       escalation_map(conn))
    conn.execute(
        "INSERT INTO pr_steps (pr_id, seq, stage, status, approver_role, created_at, "
        "esc_role, esc_from, origin) VALUES (?,?,?,?,?,?,?,?,?)",
        (pr_id, seq, extra, "pending", stage_label(extra), _now(),
         "" if why == "no_superior" else e_role, e_from, "single_source"))
    audit(conn, pr_id, "system", "single_source_escalation",
          f"Competition waived — DOAM §4.3 adds {stage_label(extra)} as the "
          f"approval one level above the value tier.")
    stamp_step_actions(conn, pr_id)     # a level-above rung is a Table 5 endorsement
    return extra


def set_single_source(pr_id, reason, user, ip=None):
    """Purchasing records why competitive quotes are waived for this PR (single/
    sole-source purchase: only OEM vendor, proprietary part, emergency, ...).
    Satisfies rfq_gate_check without C.RFQ_QUOTE_MIN quotes. Returns (ok, msg)."""
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    reason = reason[:1000]       # keep the justification a sane size
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        # Waiving the competitive-quote rule ON YOUR OWN REQUEST is the cheapest
        # way past DOAM §4.3 there is.
        _bad = _refuse_self_commercial(pr, user, "single_source")
        if _bad:
            return False, _bad
        if pr["status"] in ("approved", "po_issued", "in_transit",
                            "partially_received", "received", "closed", "cancelled"):
            return False, "locked"   # sourcing is fixed once the PR is approved
        conn.execute("UPDATE pr_requests SET single_source_reason=? WHERE id=?",
                     (reason, pr_id))
        audit(conn, pr_id, (user or {}).get("username") or "system", "single_source",
              f"Single-source justification recorded: {reason}", ip)
        # DOAM §4.3 — waiving competition costs one extra signature, one level
        # above the value tier. A draft picks this up when it is submitted; a PR
        # already in flight needs the rung appended now, or the waiver would be
        # recorded with no consequence at all.
        # Only on the FIRST waiver: the extra signature is owed for waiving
        # competition, not for each time the wording is edited.
        if pr["status"] == "pending" and not str(
                _pr_field(pr, "single_source_reason") or "").strip():
            _append_single_source_rung(conn, pr_id, pr)
        conn.commit()
        return True, ""
    finally:
        conn.close()


# --------------------------------------------------------------------------
# department budgets
# --------------------------------------------------------------------------
def _period():
    return str(_year())


def list_budgets(period=None):
    conn = get_db()
    try:
        if period:
            rows = conn.execute("SELECT * FROM proc_budgets WHERE period=? ORDER BY department",
                                (period,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM proc_budgets ORDER BY period DESC, department").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def set_budget(department, amount, period=None, currency="EGP", user=None):
    if _money(amount) is None:
        raise ValueError("bad_amount")
    period = period or _period()
    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM proc_budgets WHERE department=? AND period=?",
                           (department, period)).fetchone()
        if row:
            conn.execute("UPDATE proc_budgets SET amount=?, currency=? WHERE id=?",
                         (float(amount or 0), currency, row["id"]))
        else:
            conn.execute(
                "INSERT INTO proc_budgets (department, period, currency, amount, created_at) "
                "VALUES (?,?,?,?,?)", (department, period, currency, float(amount or 0), _now()))
        conn.commit()
        return True, ""
    finally:
        conn.close()


# The SQL twin of egp_commitment(): tax-inclusive, fx-converted EGP. `spent` and
# the request being weighed against it MUST be the same kind of number — summing
# raw `total` counted a 100 USD @ 50 commitment as 100 EGP, i.e. a fiftieth of
# itself, and compared an ex-VAT sum against a tax-inclusive request.
# The currency test is the half egp_commitment() has and this twin did not. fx_rate
# is NOT cleared when a request is repriced back to EGP (see reports.py), so an EGP
# row can carry a leftover 48 — and 2,000 EGP was summed into `spent` as 96,000.
# Latent only while every rate is still 1.0.
_EGP_GROSS_SQL = ("(COALESCE(total,0) - COALESCE(budget_released,0)) "
                  "* (CASE WHEN UPPER(COALESCE(currency,'EGP')) = 'EGP' THEN 1 "
                  "ELSE COALESCE(NULLIF(fx_rate,0),1) END) "
                  "* (1 + COALESCE(tax_rate,0)/100.0)")


def budget_status(department, period=None, extra=0.0, conn=None, exclude=None):
    """Return {amount, spent, remaining, pct, over} for a department+period.
    'spent' = committed spend (approved / po_issued / closed) this period; 'extra'
    lets a not-yet-submitted PR test whether it would breach.

    `conn` reuses a caller's OPEN connection. Routing calls this in the middle of
    the transaction that writes the ladder, and on SQLite a second connection
    would read the pre-transaction snapshot (or block on the writer's lock), so
    the answer has to come from the same connection the ladder is being built on.

    A 'YYYY-MM' period is a MONTH (monthly budgets, owner 2026-12-14): spent is
    matched on the request's charge month (_CHARGE_MONTH), and `reserved` adds
    the requests still circulating that already passed the monthly gate
    (pending, priced, budget_month = this month), `exclude` = a request id left
    out of reserved (the one being weighed). remaining = amount - spent -
    reserved - extra. A 'YYYY' period keeps the yearly shape exactly.
    """
    if not department:
        return None
    period = period or _period()
    if len(str(period)) == 7:
        return _month_status(department, str(period), extra, conn, exclude)
    own_conn = conn is None
    conn = conn or get_db()
    try:
        b = conn.execute("SELECT amount, currency FROM proc_budgets WHERE department=? AND period=?",
                         (department, period)).fetchone()
        spent = conn.execute(
            "SELECT COALESCE(SUM(" + _EGP_GROSS_SQL + "),0) s FROM pr_requests WHERE department=? "
            "AND status IN ('approved','po_issued','in_transit','partially_received','received','closed') "
            "AND substr(COALESCE(request_date, created_at),1,4)=?", (department, period)).fetchone()["s"]
    finally:
        if own_conn:
            conn.close()
    if not b:

        return {"amount": None, "spent": spent, "remaining": None, "pct": None,
                "over": False, "currency": "EGP", "period": period}
    amount = b["amount"] or 0
    projected = spent + (extra or 0)
    remaining = amount - projected
    pct = round(100 * projected / amount) if amount else 0
    return {"amount": amount, "spent": spent, "remaining": remaining, "pct": pct,
            "over": projected > amount, "currency": b["currency"] or "EGP", "period": period}


# --- DOAM Table 4: budgeted vs unbudgeted, decided at ROUTING time -----------
BUDGET_STATES = ("budgeted", "no_budget", "over_budget")


def budget_check(conn, department, egp_total, period=None, pr_id=None):
    """Is this commitment inside the department's approved budget for the period?

    Answered with budget_status() — the same proc_budgets row and the same
    'spent' sum the request page already shows — so there is exactly one piece
    of budget arithmetic in this module. All this adds is the routing verdict:

        budgeted      a budget exists and this request still fits inside it
        no_budget     no budget row for this department + period at all
        over_budget   a budget exists and this request pushes past it

    Returns {"unbudgeted", "state", "over_by", "status"}. `over_by` is how far
    past the budget the request takes the department (None when the department
    simply has no budget — there is no line to be over).
    """
    if not C.BUDGET_CONTROL:
        return {"unbudgeted": False, "state": None, "over_by": None, "status": None}
    if not department:
        # No cost owner means no approved plan behind the spend, and a blank
        # department must not be the cheap way past this gate.
        return {"unbudgeted": True, "state": "no_budget", "over_by": None, "status": None}
    # The other requests already circulating priced against this same budget are
    # LIVE commitment too, and 'spent' cannot see them (they are not approved
    # yet). Weighing only this request's own value made the control splittable:
    # three concurrent 8,000 requests against a 10,000 budget each read
    # "budgeted" and none picked up the L1 rung. Counted only for the ROUTING
    # verdict — budget_status()'s displayed 'spent' still means settled spend.
    live = 0.0
    if pr_id:
        live = conn.execute(
            "SELECT COALESCE(SUM(" + _EGP_GROSS_SQL + "),0) s FROM pr_requests "
            "WHERE department=? AND status='pending' AND pricing_status='priced' "
            "AND id<>? AND substr(COALESCE(request_date, created_at),1,4)=?",
            (department, pr_id, period or _period())).fetchone()["s"] or 0.0
    st = budget_status(department, period, extra=(egp_total or 0) + live, conn=conn)
    if not st or st.get("amount") is None:
        return {"unbudgeted": True, "state": "no_budget", "over_by": None, "status": st}
    if st.get("over"):
        return {"unbudgeted": True, "state": "over_budget",
                "over_by": round(-float(st["remaining"] or 0), 2), "status": st}
    return {"unbudgeted": False, "state": "budgeted", "over_by": None, "status": st}


def apply_single_source_state(conn, pr_id, pr=None, ip=None):
    """DOAM §4.3 — re-derive the single-source escalation against the value the
    request now carries. Caller commits.

    "Single source (any value): written justification, approved ONE LEVEL ABOVE
    THE VALUE TIER." One level above WHAT depends on the value, so the rung has
    to move when the value does. It was derived once when competition was waived
    and never revisited, which made the escalation a function of pricing history
    rather than of the money being committed — and re-pricing upward quietly
    turned the waiver into no extra approval at all.

    Runs at the pricing gate for the same reason apply_budget_state does: every
    request the UI creates is submitted at zero, so the value that decides this
    does not exist until Purchasing prices it.
    """
    pr = pr or conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    if not pr or not str(_pr_field(pr, "single_source_reason") or "").strip():
        return None
    if (_pr_field(pr, "status") or "") != "pending":
        return None
    rows = conn.execute("SELECT seq, stage, COALESCE(origin,'ladder') AS origin "
                        "FROM pr_steps WHERE pr_id=? ORDER BY seq", (pr_id,)).fetchall()
    stages = [r["stage"] for r in rows]
    kind = _pr_field(pr, "expenditure_kind")
    extra = C.single_source_stage(stages, kind)
    if not extra:
        return None                      # the ladder already reaches that high
    seq = max([r["seq"] for r in rows] or [0]) + 1
    _roles = stage_roles_map(conn)
    e_role, e_from, why = _esc_columns(conn, extra, _pr_field(pr, "requester"),
                                       _roles, escalation_map(conn))
    conn.execute(
        "INSERT INTO pr_steps (pr_id, seq, stage, status, approver_role, created_at, "
        "esc_role, esc_from, origin) VALUES (?,?,?,?,?,?,?,?,?)",
        (pr_id, seq, extra, "pending", stage_label(extra), _now(),
         "" if why == "no_superior" else e_role, e_from, "single_source"))
    audit(conn, pr_id, "system", "single_source_escalation",
          f"Competition waived — DOAM §4.3 puts the approval one level above the "
          f"value tier, which at this value is {stage_label(extra)}.", ip)
    # The ladder's shape changed, so the Table 5 letters have to move with it —
    # the same call _append_single_source_rung and apply_budget_state make after
    # their own INSERT. Without it this rung kept the column default (A) instead
    # of the E a control rung carries, so a waiver re-derived at the pricing gate
    # printed a SECOND final authority beside the value tier's own.
    stamp_step_actions(conn, pr_id)
    return extra


def apply_budget_state(conn, pr_id, pr=None, ip=None):
    """DOAM Table 4, applied to a request that now has a real value: record
    whether it is budgeted, and if it is not, add the L1 rung. Caller commits.

    Called from the PRICING gate (and from set_fx, which moves the EGP figure
    the same way), because the requester price lockout means every request the
    UI creates is submitted at zero — a budget test at submit would be weighing
    nothing. Exactly why §3.4's aggregate is recomputed there too.

    Idempotent, and never lengthens the ladder twice: unbudgeted_stage() returns
    None once the ladder already reaches L1. Appended LAST, after the value and
    §4.4 deviation rungs, because it is the senior signature.

    Returns the budget_check verdict.
    """
    pr = pr or conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    if not pr:
        return {"unbudgeted": False, "state": None, "over_by": None, "status": None}
    department = _pr_field(pr, "department")
    kind = _pr_field(pr, "expenditure_kind") or "opex"
    bud = budget_check(conn, department, egp_commitment(pr), pr_id=pr_id)
    was = _pr_field(pr, "budget_state") or ""
    conn.execute("UPDATE pr_requests SET budget_state=?, budget_over_by=? WHERE id=?",
                 (bud["state"], bud["over_by"], pr_id))
    if bud["unbudgeted"] and was != bud["state"]:
        # On the request, not only in a log: the approver about to sign is owed
        # the reason the DOAM put their signature on this ladder.
        audit(conn, pr_id, "system", "unbudgeted",
              unbudgeted_note(bud, department, kind), ip)
    if _pr_field(pr, "status") != "pending":
        return bud
    if not bud["unbudgeted"]:
        # It fits the budget now (the price was corrected down, or Finance
        # loaded the budget) — so take the rung back off. Scoped to rows this
        # control itself added and only while they are still ahead of the
        # request: the §4.3 / §4.4 rungs, and anything already signed or being
        # signed, are untouchable, which is the R3 invariant re-pricing must not
        # break. A control that never lets go is a control nobody keeps.
        # ...except the rung a send-back in force came from (it re-reviews).
        _sc = _sb_scope_db(conn, pr)
        _gone_args = (pr_id, _pr_field(pr, "current_seq") or 0) + (
            (_sc["seq"], _sc["from_stage"]) if _sc else (-1, ""))
        gone = conn.execute(
            "SELECT stage FROM pr_steps WHERE pr_id=? AND origin='unbudgeted' "
            "AND status='pending' AND seq>? AND NOT (seq=? AND stage=?)",
            _gone_args).fetchall()
        if gone:
            conn.execute("DELETE FROM pr_steps WHERE pr_id=? AND origin='unbudgeted' "
                         "AND status='pending' AND seq>? AND NOT (seq=? AND stage=?)",
                         _gone_args)
            audit(conn, pr_id, "system", "ladder_rung_removed",
                  "DOAM Table 4: the request is inside the approved budget again, "
                  "so " + ", ".join(stage_label(r["stage"]) for r in gone) +
                  " is no longer required for it.", ip)
            stamp_step_actions(conn, pr_id)   # the Approve moves back down a rung
        return bud
    rows = conn.execute("SELECT seq, stage FROM pr_steps WHERE pr_id=? ORDER BY seq",
                        (pr_id,)).fetchall()
    extra = C.unbudgeted_stage([r["stage"] for r in rows], kind)
    if not extra:
        return bud                     # the ladder already reaches L1
    e_role, e_from, why = _esc_columns(conn, extra, _pr_field(pr, "requester"),
                                       stage_roles_map(conn), escalation_map(conn))
    conn.execute(
        "INSERT INTO pr_steps (pr_id, seq, stage, status, approver_role, created_at, "
        "esc_role, esc_from, origin) VALUES (?,?,?,?,?,?,?,?,?)",
        (pr_id, max([r["seq"] for r in rows] or [0]) + 1, extra, "pending",
         stage_label(extra), _now(),
         "" if why == "no_superior" else e_role, e_from, "unbudgeted"))
    audit(conn, pr_id, "system", "unbudgeted_escalation",
          f"DOAM Table 4 adds {stage_label(extra)} ({C.UNBUDGETED_LEVEL}) — "
          f"unbudgeted spend is an {C.UNBUDGETED_LEVEL} commitment.", ip)
    stamp_step_actions(conn, pr_id)         # an L1 rung above the tier endorses
    return bud


def unbudgeted_note(bud, department, kind=None):
    """The sentence written onto the request so the approver reads WHY an extra
    signature is on their desk. English here; the request page renders its own
    translated wording from budget_state / budget_over_by."""
    st = bud.get("status") or {}
    period = st.get("period") or _period()
    cur = st.get("currency") or "EGP"
    stage = C.unbudgeted_stage(C.build_ladder(0, kind), kind)
    # Owner's ladder (2026-11-17) already ends on the CFO and CEO, so usually
    # nothing is added — and the note must not claim otherwise.
    added = (f"so {stage_label(stage)} is added to the ladder" if stage else
             "which this ladder already carries (CFO and CEO)")
    tail = (f"DOAM Table 4 puts unbudgeted spend at {C.UNBUDGETED_LEVEL} "
            f"(up to the {C.UNBUDGETED_LEVEL} limit), {added}. The spend is not "
            f"refused — it needs higher authority, not refusal.")
    if bud.get("state") == "over_budget":
        return (f"UNBUDGETED: this request takes {department} "
                f"{float(bud.get('over_by') or 0):,.2f} {cur} past its approved "
                f"{period} budget of {float(st.get('amount') or 0):,.2f} {cur} "
                f"(already committed {float(st.get('spent') or 0):,.2f}). " + tail)
    return (f"UNBUDGETED: no approved {period} budget exists for "
            f"{department or '—'}. §4.1 is the BUDGETED ladder. " + tail)


# --------------------------------------------------------------------------
# Monthly department budgets (owner 2026-12-14)
# --------------------------------------------------------------------------
# Spent = committed spend (the same statuses and the same _EGP_GROSS_SQL as the
# yearly budget). Reserved = requests still circulating that already passed the
# monthly gate. Remaining = budget - spent - reserved. The gate runs when the
# Purchasing rung is complete (the value is final there); over the month, the
# request waits at a request-level status for the CFO stage, never as a pr_steps
# row (a CFO who signed an exception row could not sign the real CFO rung later:
# dual role, and the re-sort / floor rules would move that row).
#
# The month a request is charged to: the month it passed the gate (or the CFO
# stage's exception, or its return from a deferral), else its request date's.
_CHARGE_MONTH = "COALESCE(budget_month, substr(COALESCE(request_date, created_at),1,7))"
_COMMITTED_IN = "('approved','po_issued','in_transit','partially_received','received','closed')"
MB_CONTROL, MB_REPORT = "budget_monthly_control", "budget_monthly_report"
_MB_TITLE = "Budget exception needed: %s"
_MONTH_NAMES = {
    "en": ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"),
    "ar": ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو",
           "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"),
    "tr": ("Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz",
           "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"),
}


def _month(now=None):
    """The CAIRO month 'YYYY-MM' of `now` (default: this moment). UTC would put
    00:00-02:00 on the 1st in the previous month."""
    if now is None:
        return now_local().strftime("%Y-%m")
    from app.timefmt import TZ
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(TZ).strftime("%Y-%m")


def _next_month(ym):
    y, m = int(ym[:4]), int(ym[5:7])
    return "%04d-%02d" % (y + (m == 12), m % 12 + 1)


def month_label(ym, lang="en", year=True):
    """'2027-01' -> 'January 2027' (year=False: 'January') in the reader's
    language; junk comes back as is."""
    try:
        y, m = int(str(ym)[:4]), int(str(ym)[5:7])
        name = _MONTH_NAMES.get(lang, _MONTH_NAMES["en"])[m - 1]
        return "%s %d" % (name, y) if year else name
    except (TypeError, ValueError, IndexError):
        return str(ym or "")



def monthly_control_on(conn=None):
    """Is the monthly budget gate switched on (proc_settings, default off)?"""
    own = conn is None
    conn = conn or get_db()
    try:
        return bool_setting(conn, MB_CONTROL)
    finally:
        if own:
            conn.close()


def _month_status(department, month, extra, conn, exclude):
    own_conn = conn is None
    conn = conn or get_db()
    try:
        b = conn.execute("SELECT amount, currency FROM proc_budgets WHERE department=? AND period=?",
                         (department, month)).fetchone()
        spent = conn.execute(
            "SELECT COALESCE(SUM(" + _EGP_GROSS_SQL + "),0) s FROM pr_requests WHERE department=? "
            "AND status IN " + _COMMITTED_IN + " AND " + _CHARGE_MONTH + "=?",
            (department, month)).fetchone()["s"]
        reserved = conn.execute(
            "SELECT COALESCE(SUM(" + _EGP_GROSS_SQL + "),0) s FROM pr_requests WHERE department=? "
            "AND status='pending' AND pricing_status='priced' AND budget_month=? AND id<>?",
            (department, month, int(exclude or 0))).fetchone()["s"]
    finally:
        if own_conn:
            conn.close()
    spent, reserved = float(spent or 0), float(reserved or 0)
    if not b:
        return {"amount": None, "spent": spent, "reserved": reserved, "remaining": None,
                "pct": None, "over": False, "currency": "EGP", "period": month, "monthly": True}
    amount = float(b["amount"] or 0)
    projected = spent + reserved + float(extra or 0)
    pct = round(100 * projected / amount) if amount else (100 if projected > 0 else 0)
    return {"amount": amount, "spent": spent, "reserved": reserved,
            "remaining": amount - projected, "pct": pct, "over": projected > amount + 0.005,
            "currency": b["currency"] or "EGP", "period": month, "monthly": True}


def _monthly_verdict(conn, pr, month):
    """(verdict, status, over_by) for one priced request against `month`:
    'no_budget' (no row: not controlled), 'fits' or 'over'. The request itself is
    left out of reserved, so a re-check never counts it twice."""
    st = budget_status(_pr_field(pr, "department"), month, conn=conn,
                       exclude=_pr_field(pr, "id"))
    if not st or st.get("amount") is None:
        return "no_budget", st, 0.0
    room = st["amount"] - st["spent"] - st["reserved"]
    over_by = round(egp_commitment(pr) - room, 2)
    return ("over" if over_by > 0.005 else "fits"), st, max(over_by, 0.0)


def _tell_budget_review(conn, pr, month, over_by):
    """The CFO stage hears it is their decision (bell + email in their language,
    personal: it is addressed to them); the requester hears where it waits."""
    pr_no, dept = pr["pr_no"], _pr_field(pr, "department") or "—"
    cfo = set(eligible_approvers(conn, "cfo")) - {pr["requester"]}
    if cfo:
        notify_users(conn, cfo, "warning", _MB_TITLE % pr_no,
                     "%s (%s) is over the %s monthly budget by %s EGP. Approve the "
                     "exception or defer it to next month." % (pr_no, dept, month,
                                                               "{:,.2f}".format(over_by)),
                     link=_pr_link(pr["id"]), personal=True)
    else:
        _alert_no_signer(conn, pr, ["cfo"])
    notify_users(conn, _requester_people(conn, pr), "info", "Waiting for Finance: %s" % pr_no,
                 "%s is over the %s monthly budget of %s. Finance decides whether it goes "
                 "ahead now or next month." % (pr_no, month, dept), link=_pr_link(pr["id"]))


def _clear_mb_prompts(conn, pr):
    conn.execute("UPDATE notifications SET is_read=1 WHERE module='procurement' AND link=? "
                 "AND title=? AND COALESCE(is_read,0)=0",
                 (_pr_link(pr["id"]), _MB_TITLE % pr["pr_no"]))


def _monthly_gate(conn, pr_id, ip=None):
    """The monthly budget gate, run by act_on_step when the Purchasing rung is
    complete and a next rung exists. Caller commits. Returns 'review' when the
    request is parked for the CFO stage (the caller must NOT activate the next
    rung), else None (the ladder continues exactly as before).

    Off unless budget_monthly_control is on; a department with no budget row for
    the month is not controlled; an exception the CFO stage already approved
    for this same month is not asked again (a re-sign after a send-back)."""
    if not bool_setting(conn, MB_CONTROL):
        return None
    pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    if not pr or (_pr_field(pr, "pricing_status") or "priced") != "priced":
        return None
    month = _month()
    if _pr_field(pr, "budget_exc") == "approved" and _pr_field(pr, "budget_month") == month:
        return None
    verdict, st, over_by = _monthly_verdict(conn, pr, month)
    dept = _pr_field(pr, "department") or "—"
    if verdict == "no_budget":
        return None
    if verdict == "fits":
        conn.execute("UPDATE pr_requests SET budget_month=?, budget_state='budgeted', "
                     "budget_over_by=NULL WHERE id=?", (month, pr_id))
        audit(conn, pr_id, "system", "budget_month",
              "Inside the %s monthly budget of %s: charged to %s." % (month, dept, month), ip)
        return None
    conn.execute("UPDATE pr_requests SET status='budget_review', budget_exc='review', "
                 "budget_state='over_budget', budget_over_by=?, budget_month=NULL WHERE id=?",
                 (over_by, pr_id))
    audit(conn, pr_id, "system", "budget_review",
          "Over the %s monthly budget of %s by %s EGP (budget %s, spent %s, reserved %s). "
          "Waiting for Finance (the CFO stage) to approve an exception or defer it."
          % (month, dept, "{:,.2f}".format(over_by), "{:,.2f}".format(st["amount"]),
             "{:,.2f}".format(st["spent"]), "{:,.2f}".format(st["reserved"])), ip)
    _tell_budget_review(conn, pr, month, over_by)
    return "review"


def _activate_current(conn, pr, message):
    """Start the clock on the request's current rung and prompt its signers —
    what resume_request does after a hold. Caller commits."""
    seq, now = pr["current_seq"], _now()
    conn.execute("UPDATE pr_steps SET activated_at=?, escalated=0, escalated_at=NULL, "
                 "escalated2_at=NULL WHERE pr_id=? AND seq=? AND status='pending'",
                 (now, pr["id"], seq))
    _reescalate_dual_role(conn, pr["id"], pr, seq)
    rows = conn.execute("SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
                        (pr["id"], seq)).fetchall()
    if rows:
        _prompt_rung(conn, pr, rows, message % " + ".join(stage_label(r["stage"]) for r in rows))
    return rows


def budget_exception(pr_id, decision, note, user, ip=None):
    """The CFO stage's decision on a request over its monthly budget:
    'approve' (it goes on now, charged to this month, the ladder resumes at the
    rung it stopped before) or 'defer' (it waits for next month and comes back
    on the 1st by itself, release_deferred). Returns (ok, code)."""
    if decision not in ("approve", "defer"):
        return False, "bad_decision"
    uname = (user or {}).get("username")
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] != "budget_review":
            return False, "not_in_review"
        if not can_act(user, "cfo"):
            return False, "forbidden"
        if pr["requester"] == uname:     # DOAM §3.4: never on your own request
            return False, "self_approval"
        note = (note or "").strip()[:1000] or None
        now, month = _now(), _month()
        pr_no = pr["pr_no"]
        if decision == "approve":
            verdict, _st, over_by = _monthly_verdict(conn, pr, month)
            over = verdict == "over"
            cur = conn.execute(
                "UPDATE pr_requests SET status='pending', budget_exc='approved', budget_exc_by=?, "
                "budget_exc_at=?, budget_exc_note=?, budget_month=?, budget_state=?, "
                "budget_over_by=? WHERE id=? AND status='budget_review'",
                (uname, now, note, month, "over_budget" if over else "budgeted",
                 over_by if over else None, pr_id))
            if cur.rowcount != 1:
                conn.rollback()
                return False, "not_in_review"
            audit(conn, pr_id, uname, "budget_exception_approved",
                  "Monthly budget exception approved for %s (over by %s EGP)%s"
                  % (month, "{:,.2f}".format(over_by), (" — " + note) if note else ""), ip)
            _clear_mb_prompts(conn, pr)
            _activate_current(conn, pr, pr_no + " needs your %s approval.")
            notify_users(conn, _requester_people(conn, pr), "info",
                         "Budget exception approved: %s" % pr_no,
                         "Finance approved going over the %s monthly budget for %s. "
                         "The approvals continue." % (month, pr_no), link=_pr_link(pr_id))
            conn.commit()
            from app.approvals import item_control as IC
            IC.reorder_one(conn, pr_id)
            return True, "approved"
        to = _next_month(month)
        cur = conn.execute(
            "UPDATE pr_requests SET status='deferred', budget_exc='deferred', budget_exc_by=?, "
            "budget_exc_at=?, budget_exc_note=?, deferred_to=?, "
            "defer_count=COALESCE(defer_count,0)+1, budget_month=NULL "
            "WHERE id=? AND status='budget_review'", (uname, now, note, to, pr_id))
        if cur.rowcount != 1:
            conn.rollback()
            return False, "not_in_review"
        audit(conn, pr_id, uname, "budget_deferred",
              "Deferred to %s: the %s monthly budget is used up%s"
              % (to, month, (" — " + note) if note else ""), ip)
        _clear_mb_prompts(conn, pr)
        notify_users(conn, _requester_people(conn, pr), "warning",
                     "Deferred to next month: %s" % pr_no,
                     "%s is deferred to %s because the %s monthly budget is used up. "
                     "It comes back automatically on %s-01." % (pr_no, to, month, to),
                     link=_pr_link(pr_id), personal=True)
        conn.commit()
        return True, "deferred"
    finally:
        conn.close()


def _release_one(conn, pid, month, on):
    pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pid,)).fetchone()
    if not pr or pr["status"] != "deferred":
        return None
    verdict, _st, over_by = _monthly_verdict(conn, pr, month) if on else ("off", None, 0.0)
    if verdict == "over":
        if conn.execute("UPDATE pr_requests SET status='budget_review', budget_exc='review', "
                        "budget_state='over_budget', budget_over_by=? "
                        "WHERE id=? AND status='deferred'", (over_by, pid)).rowcount != 1:
            return None
        audit(conn, pid, "system", "budget_review",
              "Back from deferral in %s, but still over the %s monthly budget by %s EGP. "
              "Waiting for Finance again." % (month, month, "{:,.2f}".format(over_by)))
        _tell_budget_review(conn, pr, month, over_by)
        return "review"
    if conn.execute("UPDATE pr_requests SET status='pending', budget_month=?, budget_state=?, "
                    "budget_over_by=NULL WHERE id=? AND status='deferred'",
                    (month, "budgeted" if verdict == "fits" else _pr_field(pr, "budget_state"),
                     pid)).rowcount != 1:
        return None
    audit(conn, pid, "system", "budget_released",
          "Back from deferral: charged to %s and back in the approval ladder." % month)
    _activate_current(conn, pr, pr["pr_no"] + " needs your %s approval.")
    notify_users(conn, _requester_people(conn, pr), "info", "Back from deferral: %s" % pr["pr_no"],
                 "%s is back in the approval ladder for %s." % (pr["pr_no"], month),
                 link=_pr_link(pid), personal=True)
    return "released"


def release_deferred(now=None):
    """Scheduler sweep: every request deferred to this Cairo month (or earlier)
    comes back. Inside the new month's budget (or the control is off, or the
    department has no row) -> pending at the rung it stopped before, its signers
    prompted; still over -> the CFO stage decides again. Idempotent: each row
    moves once (UPDATE ... WHERE status='deferred'), so a second run, or two
    processes, change nothing. One transaction per request."""
    month = _month(now)
    out = {"released": 0, "review": 0}
    conn = get_db()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM pr_requests WHERE status='deferred' AND COALESCE(deferred_to,'')<>'' "
            "AND deferred_to<=? ORDER BY id", (month,)).fetchall()]
        if not ids:
            return out
        on = bool_setting(conn, MB_CONTROL)
        from app.approvals import item_control as IC
        for pid in ids:
            try:
                r = _release_one(conn, pid, month, on)
                conn.commit()
            except Exception:                                    # noqa: BLE001
                conn.rollback()
                log.exception("release_deferred: request %s", pid)
                continue
            if r:
                out[r] += 1
            if r == "released":
                IC.reorder_one(conn, pid)
        return out
    finally:
        conn.close()


def budget_exception_queue(user):
    """Requests waiting for THIS user's budget-exception decision (the CFO stage,
    never their own), with the figures the decision rests on."""
    if not user or not can_act(user, "cfo"):
        return []
    uname = user.get("username")
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM pr_requests WHERE status='budget_review' "
                            "AND COALESCE(is_active,1)=1 ORDER BY id").fetchall()
        month, out = _month(), []
        for r in rows:
            if r["requester"] == uname:
                continue
            _v, st, over_by = _monthly_verdict(conn, r, month)
            d = dict(r)
            d.update(_month=month, _value=egp_commitment(r), _over_by=over_by,
                     _budget=(st or {}).get("amount"))
            out.append(d)
        return out
    finally:
        conn.close()


def budget_strip(department, month=None, level="full"):
    """The monthly budget strip for a department: None = show nothing.
    level 'full' -> amounts (budget, spent, reserved, remaining); 'pct' -> the
    % bar and state only. Shown while the monthly control is on (a department
    with no row then reads 'no budget set') or a row exists for the month."""
    if not level or not department:
        return None
    month = month or _month()
    conn = get_db()
    try:
        on = bool_setting(conn, MB_CONTROL)
        st = budget_status(department, month, conn=conn)
    finally:
        conn.close()
    if st["amount"] is None:
        return {"month": month, "state": "none", "on": on} if on else None
    pct = st["pct"] or 0
    out = {"month": month, "on": on, "pct": pct,
           "state": "crit" if pct >= 100 else "warn" if pct >= 80 else "ok"}
    if level == "full":
        out.update({k: st[k] for k in ("amount", "spent", "reserved", "remaining", "currency")})
    return out


def month_grid(year, with_spent=False):
    """The budget entry grid for one year: {"months": [...12 'YYYY-MM'], "depts",
    "rows": {dept: [amount | None] * 12}, "spent": {dept: [EGP] * 12} (with_spent
    only), "last": (by, at) of the latest change}. Departments: the request
    form's list plus any that only has a monthly row."""
    months = ["%04d-%02d" % (year, m) for m in range(1, 13)]
    depts = list_departments()
    conn = get_db()
    try:
        rows = conn.execute("SELECT department, period, amount, updated_by, updated_at "
                            "FROM proc_budgets WHERE period LIKE ? ESCAPE '!' ORDER BY id",
                            ("%04d-%%" % year,)).fetchall()
        spent = conn.execute(
            "SELECT department, " + _CHARGE_MONTH + " AS m, COALESCE(SUM(" + _EGP_GROSS_SQL
            + "),0) s FROM pr_requests WHERE status IN " + _COMMITTED_IN + " AND "
            + _CHARGE_MONTH + " LIKE ? ESCAPE '!' GROUP BY department, " + _CHARGE_MONTH,
            ("%04d-%%" % year,)).fetchall() if with_spent else []
    finally:
        conn.close()
    grid, last = {d: [None] * 12 for d in depts}, None
    for r in rows:
        p = str(r["period"] or "")
        if len(p) != 7 or not p[5:7].isdigit() or not 1 <= int(p[5:7]) <= 12:
            continue
        cells = grid.setdefault(r["department"], [None] * 12)
        if cells[int(p[5:7]) - 1] is None:          # a duplicate row: the first one wins
            cells[int(p[5:7]) - 1] = float(r["amount"] or 0)
        if r["updated_at"] and (last is None or r["updated_at"] > last[1]):
            last = (r["updated_by"], r["updated_at"])
    sp = {}
    for r in spent:
        m = str(r["m"] or "")
        if r["department"] and len(m) == 7 and m[5:7].isdigit() and 1 <= int(m[5:7]) <= 12:
            sp.setdefault(r["department"], [0.0] * 12)[int(m[5:7]) - 1] += float(r["s"] or 0)
    return {"months": months, "depts": list(grid), "rows": grid,
            "spent": {d: sp.get(d, [0.0] * 12) for d in grid} if with_spent else {},
            "last": last}


def save_month_budgets(year, cells, user=None, ip=None):
    """Write the monthly grid, ALL OR NOTHING. cells: {(department, 1..12): text};
    blank = no budget for that month (an existing row is removed), else a number
    >= 0. Unknown departments and bad numbers refuse the whole save. Returns
    (ok, code, detail): detail = [(dept, 'YYYY-MM', old, new)] on success, the
    offending department / cell otherwise."""
    known = set(month_grid(year)["depts"])   # the form's list + any with a monthly row
    clean = {}
    for (dept, m), raw in cells.items():
        dept = (dept or "").strip()
        if dept not in known:
            return False, "unknown_dept", dept
        s = str(raw if raw is not None else "").strip()
        if s == "":
            clean[(dept, m)] = None
            continue
        v = _money(s)
        if v is None:
            return False, "bad_amount", "%s %04d-%02d" % (dept, year, m)
        clean[(dept, m)] = round(v, 2)
    uname, now = (user or {}).get("username"), _now()
    conn = get_db()
    try:
        have = {}
        for r in conn.execute("SELECT department, period, amount FROM proc_budgets "
                              "WHERE period LIKE ? ESCAPE '!' ORDER BY id",
                              ("%04d-%%" % year,)).fetchall():
            p = str(r["period"] or "")
            if len(p) == 7 and p[5:7].isdigit():
                have.setdefault((r["department"], int(p[5:7])), float(r["amount"] or 0))
        changes = []
        for (dept, m), v in sorted(clean.items()):
            period, old = "%04d-%02d" % (year, m), have.get((dept, m))
            key_exists = (dept, m) in have
            if v is None:
                if key_exists:
                    conn.execute("DELETE FROM proc_budgets WHERE department=? AND period=?",
                                 (dept, period))
                    changes.append((dept, period, old, None))
            elif not key_exists:
                conn.execute("INSERT INTO proc_budgets (department, period, currency, amount, "
                             "created_at, updated_by, updated_at) VALUES (?,?,?,?,?,?,?)",
                             (dept, period, "EGP", v, now, uname, now))
                changes.append((dept, period, None, v))
            elif abs(old - v) > 0.004:
                conn.execute("UPDATE proc_budgets SET amount=?, updated_by=?, updated_at=? "
                             "WHERE department=? AND period=?", (v, uname, now, dept, period))
                changes.append((dept, period, old, v))
        if changes:
            fmt = lambda x: "—" if x is None else "{:,.2f}".format(x)
            _wf_audit(conn, uname, "wf_budget", ("Monthly budgets %d: %d change(s) — %s" % (
                year, len(changes), "; ".join("%s %s: %s -> %s" % (d, p, fmt(o), fmt(n))
                                               for d, p, o, n in changes)))[:2000], ip)
        conn.commit()
        return True, "", changes
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def month_template_xlsx(year):
    """The grid as an Excel file to fill in: Department + the 12 months of
    `year`, current values in place (blank = no budget)."""
    from app.approvals.xlsx import _Sheet, MONEY
    g = month_grid(year)
    sh = _Sheet("Budgets %d" % year)
    sh.table([("Department", None)] + [(m, MONEY) for m in g["months"]],
             [[d] + g["rows"][d] for d in g["depts"]])
    return sh.save()


def parse_month_upload(raw, year):
    """(cells, None) from an uploaded budget file (xlsx / xls / csv), or
    (None, (code, detail)). Header row: 'Department' then the 12 months, by
    position; a header naming another year's months is refused."""
    from app.tabular import read_grid
    try:
        rows, _meta = read_grid(raw)
    except Exception as exc:                                     # noqa: BLE001
        return None, ("unreadable", str(exc)[:200])
    hdr = next((i for i, r in enumerate(rows)
                if r and str(r[0] or "").strip().lower() == "department"), None)
    if hdr is None:
        return None, ("no_header", "")
    head = [str(x or "").strip() for x in rows[hdr]]
    if len(head) > 1 and re.match(r"^\d{4}-\d{2}$", head[1]) and head[1][:4] != str(year):
        return None, ("other_year", head[1][:4])
    cells = {}
    for r in rows[hdr + 1:]:
        dept = str((r[0] if r else "") or "").strip()
        if not dept:
            continue
        for m in range(1, 13):
            cells[(dept, m)] = r[m] if len(r) > m else ""
    return cells, None


# --------------------------------------------------------------------------
# delegations
# --------------------------------------------------------------------------
def list_delegations(active_only=False):
    conn = get_db()
    try:
        sql = "SELECT * FROM proc_delegations"
        if active_only:
            sql += " WHERE is_active=1"
        sql += " ORDER BY id DESC"
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def add_delegation(from_user, to_user, from_date, to_date, note, user=None):
    if not from_user or not to_user or from_user == to_user:
        return False, "invalid"
    conn = get_db()
    try:
        # role_holders() silently drops a delegate who cannot sign, so refuse one
        # here rather than save a delegation that covers nobody.
        to = conn.execute("SELECT * FROM users WHERE username=? AND is_active=1 "
                          "AND COALESCE(account_status,'active')='active'",
                          (to_user,)).fetchone()
        if not to or not _may_sign(to):
            return False, "delegate_cannot_sign"
        conn.execute(
            """INSERT INTO proc_delegations (from_user, to_user, from_date, to_date, note, created_at)
               VALUES (?,?,?,?,?,?)""",
            (from_user, to_user, from_date or None, to_date or None, note, _now()))
        conn.commit()
        frm = conn.execute("SELECT * FROM users WHERE username=?", (from_user,)).fetchone()
    finally:
        conn.close()
    # own rungs only: delegation does not chain, so the delegate cannot sign the rest
    waiting = len(my_queue(dict(frm), own_only=True)) if frm else 0
    window = f"{from_date or 'now'} to {to_date or 'until revoked'}"
    conn = get_db()
    try:
        notify_users(conn, [to_user], "info", "You can now sign for " + from_user,
                     f"{from_user} delegated their procurement signing to you, {window}. "
                     f"{waiting} request(s) are waiting on their rungs now.",
                     link="/procurement/", personal=True)
        notify_users(conn, [from_user], "info", "Signing delegated to " + to_user,
                     f"{to_user} may sign for you, {window}. {waiting} request(s) are "
                     f"waiting on your rungs now.", link="/procurement/", personal=True)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def revoke_delegation(deleg_id):
    conn = get_db()
    try:
        d = conn.execute("SELECT * FROM proc_delegations WHERE id=? AND is_active=1",
                         (deleg_id,)).fetchone()
        conn.execute("UPDATE proc_delegations SET is_active=0 WHERE id=?", (deleg_id,))
        if d:
            notify_users(conn, [d["from_user"], d["to_user"]], "info", "Delegation revoked",
                         f"The delegation from {d['from_user']} to {d['to_user']} was revoked; "
                         f"{d['to_user']} can no longer sign for {d['from_user']}.",
                         link="/procurement/")
        conn.commit()
        return True, ""
    finally:
        conn.close()


# --------------------------------------------------------------------------
# "On leave" - self-service delegation (owner request 2026-11-28).
# A signer hands their OWN signature to a deputy for a dated window. It is an
# ordinary proc_delegations row, so can_act / role_holders / _step_notify (and
# with it every reminder email) pick the deputy up with no other change.
# --------------------------------------------------------------------------
LEAVE_MAX_DAYS = 60

# overlapping-window test on a delegation row `d` (NULL dates = open-ended)
_OVERLAP = "(d.from_date IS NULL OR d.from_date<=?) AND (d.to_date IS NULL OR d.to_date>=?)"


def my_leave(username, conn=None):
    """The user's own active delegation that has not ended yet (today or later),
    with the deputy's display name, or None."""
    own = conn is None
    conn = conn or get_db()
    try:
        r = conn.execute(
            "SELECT d.*, COALESCE(u.full_name, d.to_user) AS deputy_name FROM proc_delegations d "
            "LEFT JOIN users u ON u.username=d.to_user WHERE d.from_user=? AND d.is_active=1 "
            "AND (d.to_date IS NULL OR d.to_date>=?) ORDER BY d.from_date, d.id",
            (username, _today())).fetchone()
        return dict(r) if r else None
    finally:
        if own:
            conn.close()


def leave_state(user):
    """What the leave card shows: {eligible, leave, deputies, today}. Only signers
    are eligible; deputies (active accounts that may sign procurement, never the
    user) are listed only when there is no leave to show."""
    out = {"eligible": bool(user) and _may_sign(user), "leave": None, "deputies": [],
           "today": _today()}
    if not out["eligible"]:
        return out
    from app.security import role_label
    conn = get_db()
    try:
        out["leave"] = my_leave(user["username"], conn)
        if not out["leave"]:
            out["deputies"] = sorted(
                ({"username": r["username"], "label": r["full_name"] or r["username"],
                  "hint": role_label(r["role"] or "")}
                 for r in conn.execute(
                     "SELECT username, full_name, role, extra_perms FROM users WHERE is_active=1 "
                     "AND COALESCE(account_status,'active')='active' AND username<>?",
                     (user["username"],)).fetchall() if _may_sign(r)),
                key=lambda d: d["label"].lower())
            # the picker matches on the visible text, so twins need telling apart
            seen = Counter((d["label"], d["hint"]) for d in out["deputies"])
            for d in out["deputies"]:
                if seen[(d["label"], d["hint"])] > 1:
                    d["hint"] = (d["hint"] + " " if d["hint"] else "") + "(" + d["username"] + ")"
    finally:
        conn.close()
    return out


def start_leave(user, deputy, from_date, to_date, note="", ip=""):
    """The signed-in signer sets their OWN leave. Returns (ok, code); code is the
    reason on failure (leave.err_<code> on screen) or the new delegation id."""
    me = (user or {}).get("username")
    if not me or not _may_sign(user):
        return False, "not_signer"
    deputy = (deputy or "").strip()
    if not deputy:
        return False, "no_deputy"
    if deputy == me:
        return False, "self_deputy"
    try:
        d0 = datetime.strptime((from_date or "").strip(), "%Y-%m-%d").date()
        d1 = datetime.strptime((to_date or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return False, "bad_dates"
    today = now_local().date()
    if d0 < today:
        return False, "past_start"
    if d1 < d0:
        return False, "bad_dates"
    if (d1 - d0).days + 1 > LEAVE_MAX_DAYS:
        return False, "too_long"
    f, t = d0.isoformat(), d1.isoformat()
    note = (note or "").strip()[:300]
    conn = get_db()
    try:
        dep = conn.execute("SELECT * FROM users WHERE username=? AND is_active=1 "
                           "AND COALESCE(account_status,'active')='active'", (deputy,)).fetchone()
        if not dep or not _may_sign(dep):
            return False, "deputy_cannot_sign"
        # one leave at a time; delegation does not chain, so neither the deputy
        # nor anyone I am covering for may be away in the same window (this also
        # rules out a cycle: the deputy handing their signature back to me)
        clash = "SELECT 1 FROM proc_delegations d WHERE d.is_active=1 AND d.{}=? AND " + _OVERLAP
        if conn.execute(clash.format("from_user"), (me, t, f)).fetchone():
            return False, "already_away"
        if conn.execute(clash.format("from_user"), (deputy, t, f)).fetchone():
            return False, "deputy_away"
        if conn.execute(clash.format("to_user"), (me, t, f)).fetchone():
            return False, "covering"
        new_id = conn.execute(
            "INSERT INTO proc_delegations (from_user, to_user, from_date, to_date, note, created_at) "
            "VALUES (?,?,?,?,?,?)", (me, deputy, f, t, note or "On leave (self-service)", _now())).lastrowid
        conn.commit()
        # a double tap can race past the clash check: the oldest overlapping row wins
        first = conn.execute("SELECT MIN(d.id) AS m FROM proc_delegations d WHERE d.is_active=1 "
                             "AND d.from_user=? AND " + _OVERLAP, (me, t, f)).fetchone()["m"]
        if first != new_id:
            conn.execute("UPDATE proc_delegations SET is_active=0 WHERE id=?", (new_id,))
            conn.commit()
            return False, "already_away"
    finally:
        conn.close()
    from app.db import log_audit
    log_audit(me, "proc_leave_start", f"delegation {new_id}: to {deputy}, {f} to {t}", ip or "")
    # own rungs only: delegation does not chain, so the deputy cannot sign the rest.
    # A scheduled leave gives no "waiting now" count: the deputy cannot sign until f.
    waiting = None if d0 > today else len(my_queue(user, own_only=True))
    name = user.get("full_name") or me
    dep_name = dep["full_name"] or deputy
    conn = get_db()
    try:
        body = (f"{name} is on leave from {f} to {t} and handed their procurement signing to you. "
                + (f"You can sign for them from {f}." if waiting is None
                   else f"{waiting} request(s) are waiting on their rungs now."))
        notify_users(conn, [deputy], "info", "You can now sign for " + name, body,
                     link="/procurement/", email=False)
        notify_users(conn, [me], "info", "Signing delegated to " + dep_name,
                     f"{dep_name} may sign for you from {f} to {t}.", link="/my-work", email=False)
        from app.approvals import reminder_emails as RE
        _remind_email(conn, [deputy], lambda lang, url: RE.leave_deputy(
            lang, name, f, t, waiting, note, url), link="/procurement/")
        conn.commit()
    finally:
        conn.close()
    return True, new_id


def end_leave(user, deleg_id, ip=""):
    """End (or cancel, if not started) the user's OWN leave. Someone else's
    delegation is refused: only admins revoke those, on their own screen."""
    me = (user or {}).get("username")
    conn = get_db()
    try:
        d = conn.execute("SELECT * FROM proc_delegations WHERE id=? AND is_active=1",
                         (deleg_id,)).fetchone()
    finally:
        conn.close()
    if not me or not d or d["from_user"] != me:
        return False, "not_yours"
    revoke_delegation(deleg_id)
    from app.db import log_audit
    log_audit(me, "proc_leave_end", f"delegation {deleg_id}: to {d['to_user']} ended early", ip or "")
    return True, ""


# --------------------------------------------------------------------------
# SLA escalation job (call from a scheduler / admin action)
# --------------------------------------------------------------------------
def run_escalations():
    """Escalate stuck approvals, once per level per step (P7).

    Level 1: the active step is older than SLA_HOURS_PER_STAGE ->
      flag it (escalated / escalated_at) and warn the stage's approvers.
    Reminder emails (owner request 2026-11-28) ride on the same stamps: day 2
      one high-importance HTML email to whose turn it is; day 4 whose turn
      it is (high importance) + a heads-up to the next rung. None while on
      hold, none to C.NO_REMINDER_STAGES (CEO / Board).
    Level 2: the same step is older than 2x the SLA and escalated2_at is not
      set yet -> stamp escalated2_at and notify (CRITICAL) the stage's
      approvers plus every active proc admin — one row each, no broadcast.
    Pricing stall: a pending, still-unpriced PR submitted more than
      SLA_HOURS_PER_STAGE (48h) ago -> remind Purchasing once per PR (the
      audit trail's 'pricing_reminder' event doubles as the dedupe flag).

    Each level dedupes on its own stamp (escalated_at / escalated2_at / the
    audit row), so repeated scheduler runs never re-alert. Returns the total
    number of newly raised escalations + reminders."""
    conn = get_db()
    n = 0
    try:   # Item control after purchasing (2026-12-06): open ladders in order first
        from app.approvals import item_control as IC
        IC.reorder_open(conn)
        IC.drop_unrouted(conn)       # owner 2026-12-08: a listed account's group alone
    except Exception:                                        # noqa: BLE001
        conn.rollback()
        log.exception("item control re-order pass failed")
    try:
        prs = conn.execute("SELECT * FROM pr_requests WHERE status='pending'").fetchall()
        reminders = {r["pr_id"] for r in conn.execute(
            "SELECT DISTINCT pr_id FROM pr_events WHERE action='pricing_reminder' "
            "AND pr_id IN (SELECT id FROM pr_requests WHERE status='pending')")}
        pending_steps, cache = {}, {}
        for r in conn.execute(
                "SELECT * FROM pr_steps WHERE status='pending' AND pr_id IN "
                "(SELECT id FROM pr_requests WHERE status='pending') ORDER BY id"):
            pending_steps.setdefault((r["pr_id"], r["seq"]), r)
        for pr in prs:
            # ---- pricing-stall reminder (independent of the ladder position) ----
            if (pr["pricing_status"] or "priced") == "unpriced":
                sub_hrs = _age_hours(pr["submitted_at"])
                if sub_hrs is not None and sub_hrs > C.SLA_HOURS_PER_STAGE:
                    if pr["id"] not in reminders:
                        audit(conn, pr["id"], "system", "pricing_reminder",
                              f"Unpriced for {round(sub_hrs)}h — Purchasing reminded")
                        notify_users(conn, eligible_approvers(conn, "purchasing"),
                                     "warning", "Pricing pending",
                                     f"{pr['pr_no']} has waited {round(sub_hrs)}h without "
                                     f"commercial pricing — enter the value so it can move on.",
                                     link=_pr_link(pr["id"]))
                        n += 1

            step = pending_steps.get((pr["id"], pr["current_seq"]))
            if not step:
                continue
            hrs = _age_hours(step["activated_at"] or pr["submitted_at"])
            if hrs is None:
                continue
            from app.approvals import reminder_emails as RE
            link, sign = _pr_link(pr["id"]), _sign_link(pr["id"])
            lvl1 = not step["escalated"] and hrs > C.SLA_HOURS_PER_STAGE
            lvl2 = step["escalated2_at"] is None and hrs > 2 * C.SLA_HOURS_PER_STAGE
            # signer reminder emails: never while ON HOLD (the wait is deliberate)
            # and never to the top signatures (owner rule)
            mail_ok = (not (_pr_field(pr, "hold_reason") or "").strip()
                       and step["stage"] not in C.NO_REMINDER_STAGES)
            later = conn.execute(
                "SELECT * FROM pr_steps WHERE pr_id=? AND status='pending' AND seq>? "
                "ORDER BY seq, id", (pr["id"], pr["current_seq"])).fetchall() \
                if mail_ok and (lvl1 or lvl2) else []
            # ---- level 1: overdue (once, keyed on escalated/escalated_at) ----
            if lvl1:
                conn.execute("UPDATE pr_steps SET escalated=1, escalated_at=? WHERE id=?",
                             (_now(), step["id"]))
                audit(conn, pr["id"], "system", "escalated",
                      f"{stage_label(step['stage'])} overdue ({round(hrs)}h)")
                # nobody may sign it (parked / unstaffed): the admins, never the requester
                turn = _step_notify(conn, pr, step, cache)
                notify_users(conn, turn or _proc_admins(conn), "warning", "Approval overdue",
                             f"{pr['pr_no']} has waited {round(hrs)}h at {stage_label(step['stage'])}.",
                             link=sign if turn else link, email=not turn)
                # the signer gets ONE email for this event: the HTML reminder (none
                # when day 4 fires in this same run — that email supersedes it)
                if turn and mail_ok and not lvl2:
                    chain = list(dict.fromkeys(s["stage"] for s in later))
                    _remind_email(conn, turn, lambda lang, url: RE.day2(
                        lang, pr["pr_no"], pr["title"], step["stage"], chain, url),
                        important=True, link=sign)
                n += 1
            # ---- level 2: > 2x SLA (once, keyed on escalated2_at) ----
            if lvl2:
                conn.execute("UPDATE pr_steps SET escalated2_at=? WHERE id=?",
                             (_now(), step["id"]))
                audit(conn, pr["id"], "system", "escalated2",
                      f"{stage_label(step['stage'])} critically overdue ({round(hrs)}h, >2x SLA)")
                # critically late: EVERYONE who may sign it (not only whose turn it
                # is — the storekeeper may be away), plus the admins; one set, so a
                # signer who is also an admin gets one row
                signers = _step_signers(conn, pr, step, cache) | _step_notify(conn, pr, step, cache)
                msg = (f"{pr['pr_no']} has waited {round(hrs)}h at "
                       f"{stage_label(step['stage'])} — management attention needed.")
                notify_users(conn, signers, "critical", "Approval overdue (level 2)", msg,
                             link=sign, email=False)
                notify_users(conn, set(_proc_admins(conn)) - signers, "critical",
                             "Approval overdue (level 2)", msg, link=link)
                if mail_ok:
                    days = int(hrs // 24)
                    # the NEXT rung (all parallel rungs at that seq) hears it is held
                    nxt = [s for s in later if s["seq"] == later[0]["seq"]
                           and s["stage"] not in C.NO_REMINDER_STAGES] if later else []
                    heads = set()
                    for s in nxt:
                        heads |= _step_signers(conn, pr, s, cache)
                    turn = _step_notify(conn, pr, step, cache)
                    heads -= turn
                    told = list(dict.fromkeys(s["stage"] for s in nxt)) if heads else []
                    if heads:
                        notify_users(conn, heads, "info", f"Coming to you: {pr['pr_no']}",
                                     f"{pr['pr_no']} is held at {stage_label(step['stage'])} "
                                     f"for {days} days; it will reach you after that signature.",
                                     link=link, email=False)
                        _remind_email(conn, heads, lambda lang, url: RE.heads_up(
                            lang, pr["pr_no"], pr["title"], step["stage"], days, url), link=link,
                            personal=False)   # not his step yet
                    _remind_email(conn, turn, lambda lang, url: RE.day4(
                        lang, pr["pr_no"], pr["title"], step["stage"], days, told, url),
                        important=True, link=sign)
                n += 1
        conn.commit()
    finally:
        conn.close()
    return n


# --------------------------------------------------------------------------
# spend analytics
# --------------------------------------------------------------------------
def analytics_summary():
    """Aggregate procurement KPIs + breakdowns for the analytics dashboard."""
    conn = get_db()
    try:
        prs = [dict(r) for r in conn.execute(
            "SELECT * FROM pr_requests WHERE is_active=1").fetchall()]
        steps = [dict(r) for r in conn.execute(
            "SELECT * FROM pr_steps").fetchall()]
        # One definition of spend for every screen and export: analytics.py.
        from app.approvals import analytics as _an
        spend_dept = {r[0]: r[2] for r in _an.spend_rows("department", conn=conn)}
        spend_vendor = {r[0]: r[2] for r in _an.spend_rows("supplier", conn=conn)}
        monthly = sorted((r[0], r[2]) for r in _an.spend_rows("month", conn=conn) if r[0] != "—")
    finally:
        conn.close()

    # cycle time (submitted -> approved), in days
    durs = []
    for p in prs:
        if p.get("submitted_at") and p.get("approved_at"):
            h = _age_hours(p["submitted_at"])
            a = _age_hours(p["approved_at"])
            if h is not None and a is not None:
                durs.append((h - a) / 24.0)
    avg_cycle = round(sum(durs) / len(durs), 1) if durs else 0

    # bottleneck: avg hours a stage takes to be acted on + rejection counts
    stage_times, stage_rej = {}, {}
    for s in steps:
        if s.get("status") in ("approved", "rejected") and s.get("activated_at") and s.get("acted_at"):
            act = _age_hours(s["activated_at"])
            done = _age_hours(s["acted_at"])
            if act is not None and done is not None:
                stage_times.setdefault(s["stage"], []).append(max(0, act - done))
        if s.get("status") == "rejected":
            stage_rej[s["stage"]] = stage_rej.get(s["stage"], 0) + 1
    stage_avg = {k: round(sum(v) / len(v), 1) for k, v in stage_times.items() if v}
    bottleneck = max(stage_avg, key=stage_avg.get) if stage_avg else None

    status_counts = {}
    for p in prs:
        status_counts[p["status"]] = status_counts.get(p["status"], 0) + 1

    return {
        "total_prs": len(prs),
        "committed_spend": round(sum(spend_vendor.values()), 2),
        "pending_value": round(sum(egp_commitment(p) for p in prs if p["status"] == "pending"), 2),
        "avg_cycle_days": avg_cycle,
        "status_counts": status_counts,
        "spend_by_dept": spend_dept,
        "spend_by_vendor": dict(sorted(spend_vendor.items(), key=lambda kv: -kv[1])[:8]),
        "monthly": monthly,
        "stage_avg_hours": stage_avg,
        "stage_rejections": stage_rej,
        "bottleneck": stage_label(bottleneck) if bottleneck else None,
    }


# Statuses that represent committed (approved-or-later) spend for reporting.
_SPEND_STATUSES = ("approved", "po_issued", "in_transit", "partially_received", "received", "closed")


def export_dataset(key):
    """Rows for a named CSV report: returns (headers, rows) or (None, None).

    Keys: register | spend_dept | spend_vendor | open_orders | payments.
    Headers are plain-English column titles; rows are lists in header order,
    ready for csv.writer (None values serialise as empty cells).
    """
    conn = get_db()
    try:
        if key == "register":
            rows = conn.execute(
                "SELECT pr_no, title, department, requester, vendor, status, "
                "pricing_status, currency, total, tax_rate, request_date, "
                "approved_at, po_no, payment_status, paid_amount "
                "FROM pr_requests WHERE is_active=1 ORDER BY id").fetchall()
            return (["PR No", "Title", "Department", "Requester", "Vendor",
                     "Status", "Pricing", "Currency", "Total", "Tax %",
                     "Request Date", "Approved At", "PO No", "Payment Status",
                     "Paid Amount"],
                    [[r["pr_no"], r["title"], r["department"], r["requester"],
                      r["vendor"], r["status"], r["pricing_status"], r["currency"],
                      r["total"], r["tax_rate"], r["request_date"], local(r["approved_at"]),
                      r["po_no"], r["payment_status"], r["paid_amount"]]
                     for r in rows])

        if key in ("spend_dept", "spend_vendor"):
            # The analytics definition of spend, so the CSV, the dashboard and
            # the report builder can only ever show one number.
            from app.approvals import analytics as _an
            rows = _an.spend_rows("supplier" if key == "spend_vendor" else "department", conn=conn)
            return (["Vendor" if key == "spend_vendor" else "Department", "PRs", "Total (EGP)"], rows)

        if key == "open_orders":
            rows = conn.execute(
                "SELECT p.pr_no, p.po_no, p.vendor, p.department, p.total, "
                "p.currency, p.payment_status, "
                "COALESCE(SUM(i.received_qty),0) rq, COALESCE(SUM(i.qty),0) oq "
                "FROM pr_requests p LEFT JOIN pr_items i ON i.pr_id = p.id "
                "WHERE p.is_active=1 AND p.status IN (?,?,?) "
                "GROUP BY p.id ORDER BY p.id",
                ("po_issued", "in_transit", "partially_received")).fetchall()
            return (["PR No", "PO No", "Vendor", "Department", "Total",
                     "Currency", "Received", "Payment Status"],
                    [[r["pr_no"], r["po_no"], r["vendor"], r["department"],
                      r["total"], r["currency"],
                      "{:g}/{:g}".format(r["rq"] or 0, r["oq"] or 0),
                      r["payment_status"]] for r in rows])

        if key == "payments":
            rows = conn.execute(
                "SELECT y.paid_at, p.pr_no, p.vendor, y.amount, y.currency, "
                "y.method, y.reference "
                "FROM pr_payments y JOIN pr_requests p ON p.id = y.pr_id "
                "ORDER BY y.paid_at, y.id").fetchall()
            return (["Paid At", "PR No", "Vendor", "Amount", "Currency",
                     "Method", "Reference"],
                    [[r["paid_at"], r["pr_no"], r["vendor"], r["amount"],
                      r["currency"], r["method"], r["reference"]]
                     for r in rows])
    finally:
        conn.close()
    return (None, None)


# --------------------------------------------------------------------------
# auto-PR from a maintenance work order
# --------------------------------------------------------------------------
def ticket_prefill(ticket_id):
    """Return header + item prefill for a new PR seeded from a maintenance ticket."""
    conn = get_db()
    try:
        t = conn.execute("SELECT * FROM mnt_tickets WHERE id=?", (ticket_id,)).fetchone()
    except Exception:
        t = None
    finally:
        conn.close()
    if not t:
        return None
    t = dict(t)
    label = t.get("machine_code") or t.get("ticket_no") or ""
    return {
        "title": f"Repair: {t.get('description') or t.get('ticket_no') or ''}"[:120],
        "request_for": (f"{label} — {t.get('issue_category') or ''}").strip(" —"),
        "department": t.get("department") or "General Maintenance",
        "notes": f"Raised from maintenance ticket {t.get('ticket_no') or ticket_id}.",
        "item": (t.get("issue_category") or "Repair").replace("_", " ").title(),
        "description": t.get("description") or "",
        # mesh: carried as a hidden form field so create() persists the link
        "ticket_id": t.get("id"),
        "ticket_no": t.get("ticket_no"),
    }


# ==========================================================================
# Workflow & Governance — editors + the page model
# ==========================================================================
# Writers are deliberately small and each one audits "who: key old -> new".
# A RESET always DELETES the override (or NULLs the overriding column) — it never
# writes the constant's current value, otherwise a future change to the code
# default would be masked by a frozen copy of today's default.
def _wf_audit(conn, actor, action, detail, ip=None):
    """Governance audit row. pr_id NULL = a module-level change, not a request;
    surfaced by governance_log() on the workflow page."""
    audit(conn, None, actor or "system", action, detail, ip)


def governance_log(limit=25):
    """Recent workflow/governance changes (newest first)."""
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT actor, action, detail, created_at FROM pr_events "
            "WHERE pr_id IS NULL AND action LIKE ? ORDER BY id DESC LIMIT ?",
            ("wf%", int(limit))).fetchall()]
    finally:
        conn.close()


def set_setting(key, value, user=None, ip=None):
    """Store a module knob. Refuses a value that would be ignored at read time,
    so the admin sees an error instead of a silently unchanged setting.
    Returns (ok, msg)."""
    spec = C.WORKFLOW_SETTINGS.get(key)
    if not spec:
        return False, "unknown_setting"
    raw = str(value if value is not None else "").strip()
    if spec["kind"] == "bool":
        if raw.lower() not in _TRUE_WORDS | _FALSE_WORDS:
            return False, "bad_value"
        raw = "1" if raw.lower() in _TRUE_WORDS else "0"
    else:
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return False, "bad_value"
        if v != v or v in (float("inf"), float("-inf")):
            return False, "bad_value"
        lo, hi = spec.get("min"), spec.get("max")
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            return False, "out_of_range"
        raw = str(int(v)) if spec["kind"] == "int" else f"{v:g}"
    conn = get_db()
    try:
        old = _raw_setting(conn, key)
        now, uname = _now(), (user or {}).get("username")
        if old is None:
            conn.execute("INSERT INTO proc_settings (key, value, updated_by, updated_at) "
                         "VALUES (?,?,?,?)", (key, raw, uname, now))
        else:
            conn.execute("UPDATE proc_settings SET value=?, updated_by=?, updated_at=? "
                         "WHERE key=?", (raw, uname, now, key))
        _wf_audit(conn, uname, "wf_setting",
                  f"{key}: {old if old is not None else 'default'} -> {raw}", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def reset_setting(key, user=None, ip=None):
    """Delete a knob's override so the constant applies again. Returns (ok, msg)."""
    if key not in C.WORKFLOW_SETTINGS:
        return False, "unknown_setting"
    conn = get_db()
    try:
        old = _raw_setting(conn, key)
        conn.execute("DELETE FROM proc_settings WHERE key=?", (key,))
        _wf_audit(conn, (user or {}).get("username"), "wf_setting_reset",
                  f"{key}: {old if old is not None else 'default'} -> default", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def escalation_rows(lang="en"):
    """The escalation chain as the settings editor renders it: one row per role
    that signs somewhere in the ladder (plus any role already configured), with
    its superior resolved and labelled for `lang`."""
    conn = get_db()
    try:
        chain = escalation_map(conn)
        roles_map = stage_roles_map(conn)
    finally:
        conn.close()
    L = _labels(lang if lang in _LANGS else "en")
    keys = set(chain)
    for v in roles_map.values():
        keys |= set(v)
    out = []
    for k in sorted(keys):
        sup = chain.get(k) or ""
        out.append({
            "role_key": k, "label": L["role"].get(k, k),
            "superior": sup, "superior_label": L["role"].get(sup, sup),
            "is_default": sup == (C.DEFAULT_ESCALATION.get(k) or ""),
            "signs": [L["stage"].get(s, s) for s in C.SIGNING_STAGES
                      if k in roles_map.get(s, set())],
        })
    return out


def role_names(csv, lang="en"):
    """'storekeeper,warehouse_manager' -> the readable role names for `lang`.
    Used for the escalation stamp, whose value is a stored role key list."""
    L = labels(lang)
    return ", ".join(L["role"].get(r, r) for r in sorted(_csv_set(csv)))


def role_choices(lang="en"):
    """[{key, label, can_approve}] for every real platform role, labelled for
    `lang` — the superior dropdown on the settings page. `can_approve` is False for
    a role that may not sign an approval rung at all: picking it as a superior
    would make the escalation land nowhere, so the option is marked (and the
    resolver skips it — see can_sign_role)."""
    L = labels(lang)
    return sorted(({"key": k, "label": L["role"].get(k) or v.get("label") or k,
                    "can_approve": can_sign_role(k)}
                   for k, v in effective_roles().items()),
                  key=lambda r: r["label"].lower())


def set_escalation(role_key, superior_role, user=None, ip=None):
    """Store one rung of the escalation chain. Returns (ok, msg).

    Refuses an unknown role on either side and a role set as its own superior. A
    blank superior is legitimate and means "nobody above" — that is how the top of
    the chart is expressed, and it makes the terminal case explicit rather than
    silently climbing somewhere unexpected."""
    role_key = (role_key or "").strip()
    superior_role = (superior_role or "").strip()
    known = effective_roles()
    if role_key not in known:
        return False, "unknown_role"
    if superior_role and superior_role not in known:
        return False, "unknown_role"
    if superior_role and superior_role == role_key:
        return False, "self_superior"
    conn = get_db()
    try:
        now, uname = _now(), (user or {}).get("username")
        old = conn.execute("SELECT superior_role FROM proc_escalations WHERE role_key=?",
                           (role_key,)).fetchone()
        if old is None:
            conn.execute("INSERT INTO proc_escalations (role_key, superior_role, "
                         "updated_by, updated_at) VALUES (?,?,?,?)",
                         (role_key, superior_role, uname, now))
        else:
            conn.execute("UPDATE proc_escalations SET superior_role=?, updated_by=?, "
                         "updated_at=? WHERE role_key=?",
                         (superior_role, uname, now, role_key))
        _wf_audit(conn, uname, "wf_escalation",
                  f"escalation {role_key}: "
                  f"{(old['superior_role'] if old else None) or 'none'} -> "
                  f"{superior_role or 'none'}", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def _stage_meta_row(conn, stage):
    try:
        row = conn.execute("SELECT * FROM proc_stage_meta WHERE stage=?",
                           (stage,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


# --- Trilingual prose -----------------------------------------------------
# Each prose column has two siblings: <col>_ar and <col>_tr (see
# app/approvals/schema.py _PROSE_MIGRATIONS). English stays in <col>.
_LANGS = ("en", "ar", "tr")
_SUFFIX = {"en": "", "ar": "_ar", "tr": "_tr"}


def _labels(lang):
    """Every short LABEL the workflow page names, resolved for `lang`.

    Server-side, not data-i18n: the keys these would need live in
    app/static/i18n/*.json, which this module does not own, and app.js prints a
    key it cannot find RAW on the page ("Warehouse" -> "proc.stage.warehouse")
    in every language, English included. See app/approvals/i18n_text.py LABELS.

    Role labels follow the same rule as an admin-edited explanation: a role an
    admin RENAMED keeps the admin's name in every language; a role still on its
    code-default name is translated."""
    from app.approvals import i18n_text as T
    from app.security import ROLES as _CODE_ROLES

    def pick(m, key, en):
        return (m.get(lang) or {}).get(key) or en

    live = effective_roles()
    roles = {}
    for k, v in live.items():
        label = v.get("label") or k
        default = (_CODE_ROLES.get(k) or {}).get("label")
        roles[k] = label if (default and label != default) else pick(T.ROLE_LABEL, k, label)
    return {
        "stage": {k: pick(T.STAGE_LABEL, k, v) for k, v in C.STAGE_LABELS.items()},
        "gate": {k: pick(T.GATE_LABEL, k, v) for k, v in T.GATE_LABEL["en"].items()},
        "status": {k: pick(T.STATUS_LABEL, k, v) for k, v in T.STATUS_LABEL["en"].items()},
        "setting": {k: pick(T.SETTING_LABEL, k, v) for k, v in T.SETTING_LABEL["en"].items()},
        "setting_warn": {k: pick(T.SETTING_WARN, k, v)
                         for k, v in T.SETTING_WARN["en"].items()},
        "role": roles,
        "ui": dict(T.UI["en"], **(T.UI.get(lang) or {})),
    }


def labels(lang="en"):
    """Public alias for _labels: every short stage / role / status / UI string
    resolved SERVER-SIDE for one reader. Used by the PR page and the settings page
    for text that has no data-i18n key in app/static/i18n (which this module does
    not own) — app.js prints an unknown key raw, in every language."""
    return _labels(lang if lang in _LANGS else "en")


def _prose_columns(col, texts, limit):
    """{column: trimmed text} for the languages actually SUBMITTED.

    A language that was not submitted at all (absent / None) is not written, so
    saving one language can never blank another. A language submitted EMPTY is
    written as '' — not skipped and not NULL — because '' is how "the admin
    cleared this box on purpose" is recorded: readers fall back to the English
    (see _localise) and the boot seed refuses to refill a non-NULL column (see
    schema.seed_translations). Reset is still the way back to the code default."""
    out = {}
    for lang, sfx in _SUFFIX.items():
        v = (texts or {}).get(lang)
        if isinstance(v, str):
            out[col + sfx] = v.strip()[:limit]
    return out


def _localise(row, col, lang, def_en, def_lang):
    """Pick one prose field for `lang`, server-side.

    Order: DB <col>_<lang> -> DB <col> (English) -> code default in <lang> ->
    code default in English -> ''. Blank/whitespace counts as absent, so a panel
    is never rendered empty. Returns (text, is_override), where is_override means
    the text shown is not one of the code defaults, i.e. an admin wrote it."""
    row = row or {}
    def_lang = (def_lang or "").strip()
    def_en = (def_en or "").strip()
    for c in ([col] if lang == "en" else [col + _SUFFIX.get(lang, ""), col]):
        txt = (row.get(c) or "").strip()
        if txt:
            return txt, txt not in (def_lang, def_en)
    return def_lang or def_en, False


def _prose(row, col, key, def_en, defaults, lang):
    """One prose field resolved for `lang`, plus the three editable values.
    `defaults` is a {lang: {key: text}} map from app/approvals/i18n_text.py.

    The editor shows what is STORED. Only a column that is NULL (never written)
    is pre-filled with the code default — a column holding '' was cleared on
    purpose and must render as an empty box, or the next save would silently put
    the shipped translation back."""
    text, custom = _localise(row, col, lang, def_en, (defaults.get(lang) or {}).get(key))
    edit = {}
    for lg in _LANGS:
        stored = (row or {}).get(col + _SUFFIX[lg])
        edit[lg] = (stored.strip() if isinstance(stored, str)
                    else (def_en if lg == "en"
                          else (defaults.get(lg) or {}).get(key) or "") or "")
    return {"text": text, "custom": custom, "edit": edit,
            "updated_by": (row or {}).get("updated_by"),
            "updated_at": (row or {}).get("updated_at")}


def set_stage_meta(stage, roles=None, explanation=None, user=None, ip=None,
                   reset_role=False, reset_explanation=False,
                   explanation_ar=None, explanation_tr=None):
    """Save a stage's signing roles and/or its explanation. `roles` is a list of
    role keys (stored comma-separated). Only role keys that exist on the platform
    are accepted, so an override can never leave a stage unsignable.

    explanation / explanation_ar / explanation_tr are independent: a language not
    submitted at all is left untouched, so editing the Arabic never blanks the
    English or the Turkish. A language submitted EMPTY is stored as '' — the
    admin cleared it on purpose, its readers fall back to the English, and the
    boot seed will not refill it.

    reset_role / reset_explanation NULL the respective column (the "delete the
    override" case); when both end up empty the row is removed entirely.
    Returns (ok, msg)."""
    if stage not in C.STAGE_LABELS:
        return False, "unknown_stage"
    if roles and stage not in C.SIGNING_STAGES:
        return False, "not_a_signing_stage"     # the requester signs by submitting
    valid = set(effective_roles())
    picked = [r for r in (roles or []) if r in valid]
    if roles and not picked:
        return False, "unknown_role"
    conn = get_db()
    try:
        row = _stage_meta_row(conn, stage)
        old_role = (row or {}).get("role") or "default"
        new_role = None if reset_role else (",".join(sorted(picked)) if picked
                                            else (row or {}).get("role"))
        # Per-language explanation: submitted text wins, blank keeps what is
        # stored, reset clears all three so the code defaults apply again.
        submitted = _prose_columns("explanation", {"en": explanation,
                                                   "ar": explanation_ar,
                                                   "tr": explanation_tr}, 4000)
        expl = {}
        for lang, sfx in _SUFFIX.items():
            col = "explanation" + sfx
            expl[col] = (None if reset_explanation
                         else submitted.get(col, (row or {}).get(col)))
        now, uname = _now(), (user or {}).get("username")
        cols = ["role"] + list(expl)
        vals = [new_role] + [expl[c] for c in expl]
        if row is None:
            names = ", ".join(cols)
            qs = ",".join("?" * len(cols))
            conn.execute(f"INSERT INTO proc_stage_meta (stage, {names}, updated_by, "
                         f"updated_at) VALUES (?,{qs},?,?)",
                         (stage, *vals, uname, now))
        elif new_role is None and all(v is None for v in expl.values()):
            # Nothing stored at all (reset NULLs every column) -> drop the row and
            # let the code defaults apply. A column holding '' is a deliberate
            # clear, NOT an empty row, so it must survive.
            conn.execute("DELETE FROM proc_stage_meta WHERE stage=?", (stage,))
        else:
            sets = ", ".join(f"{c}=?" for c in cols)
            conn.execute(f"UPDATE proc_stage_meta SET {sets}, updated_by=?, updated_at=? "
                         f"WHERE stage=?", (*vals, uname, now, stage))
        detail = f"stage {stage} role: {old_role} -> {new_role or 'default'}"
        changed = [lg for lg, sfx in _SUFFIX.items()
                   if ((row or {}).get("explanation" + sfx) or "")
                   != (expl["explanation" + sfx] or "")]
        if changed:
            detail += ("; explanation reset to default" if reset_explanation
                       else "; explanation edited (%s)" % ", ".join(sorted(changed)))
        _wf_audit(conn, uname, "wf_stage", detail, ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def set_role_meta(role_key, explanation=None, user=None, ip=None, reset=False,
                  explanation_ar=None, explanation_tr=None):
    """Save (or reset) what a role is responsible for, per language. Only the
    languages actually submitted are written; the others keep what they hold. A
    language submitted empty is stored as '' (cleared on purpose -> its readers
    see the English, and the boot seed leaves it alone). Returns (ok, msg)."""
    role_key = (role_key or "").strip()
    if not role_key or role_key not in set(effective_roles()) | set(C.ROLE_EXPLAIN):
        return False, "unknown_role"
    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM proc_role_meta WHERE role_key=?",
                           (role_key,)).fetchone()
        now, uname = _now(), (user or {}).get("username")
        if reset:
            conn.execute("DELETE FROM proc_role_meta WHERE role_key=?", (role_key,))
            _wf_audit(conn, uname, "wf_role_reset", f"role {role_key}: -> default text", ip)
        else:
            cols = _prose_columns("explanation", {"en": explanation,
                                                  "ar": explanation_ar,
                                                  "tr": explanation_tr}, 4000)
            if not cols:
                return False, "empty"
            if row:
                sets = ", ".join(f"{c}=?" for c in cols)
                conn.execute(f"UPDATE proc_role_meta SET {sets}, updated_by=?, updated_at=? "
                             f"WHERE role_key=?", (*cols.values(), uname, now, role_key))
            else:
                names = ", ".join(cols)
                qs = ",".join("?" * len(cols))
                conn.execute(f"INSERT INTO proc_role_meta (role_key, {names}, updated_by, "
                             f"updated_at) VALUES (?,{qs},?,?)",
                             (role_key, *cols.values(), uname, now))
            _wf_audit(conn, uname, "wf_role",
                      f"role {role_key}: explanation edited ({', '.join(sorted(cols))})", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


def _doc_default(section):
    """Code default for a documentation block: a gate/overview body, or a PR
    status meaning ('status.<key>')."""
    if section.startswith("status."):
        return C.STATUS_MEANING.get(section[7:])
    return C.DOC_SECTIONS.get(section)


def set_doc(section, body=None, user=None, ip=None, reset=False,
            body_ar=None, body_tr=None):
    """Save (or reset) one free-text block, per language. Only the languages
    actually submitted are written; the others keep what they hold. A language
    submitted empty is stored as '' (cleared on purpose -> its readers see the
    English, and the boot seed leaves it alone). Returns (ok, msg)."""
    section = (section or "").strip()
    if _doc_default(section) is None:
        return False, "unknown_section"      # only the known blocks are editable
    conn = get_db()
    try:
        now, uname = _now(), (user or {}).get("username")
        if reset:
            conn.execute("DELETE FROM proc_doc WHERE section=?", (section,))
            _wf_audit(conn, uname, "wf_doc_reset", f"doc {section}: -> default text", ip)
        else:
            cols = _prose_columns("body", {"en": body, "ar": body_ar,
                                           "tr": body_tr}, 8000)
            if not cols:
                return False, "empty"
            row = conn.execute("SELECT id FROM proc_doc WHERE section=?", (section,)).fetchone()
            if row:
                sets = ", ".join(f"{c}=?" for c in cols)
                conn.execute(f"UPDATE proc_doc SET {sets}, updated_by=?, updated_at=? "
                             f"WHERE section=?", (*cols.values(), uname, now, section))
            else:
                names = ", ".join(cols)
                qs = ",".join("?" * len(cols))
                conn.execute(f"INSERT INTO proc_doc ({names}, section, updated_by, updated_at) "
                             f"VALUES ({qs},?,?,?)", (*cols.values(), section, uname, now))
            _wf_audit(conn, uname, "wf_doc",
                      f"doc {section}: edited ({', '.join(sorted(cols))})", ip)
        conn.commit()
        return True, ""
    finally:
        conn.close()


# --- the page model -------------------------------------------------------
def _effective_matrix(department, *, settings=None):
    """(ordered [(stage, threshold)], source) actually applied to `department`.
    A department with its own responsibility matrix uses it; everyone else uses
    the global default from constants.APPROVAL_MATRIX."""
    if department in all_dept_matrices():
        m = get_dept_matrix(department)
        rows = sorted(((s, v) for s, v in m.items() if v["included"]),
                      key=lambda kv: kv[1]["seq"])
        return [(s, v["threshold"]) for s, v in rows], "department"
    # The LIVE thresholds, not the constant: the numbers shown to an admin must
    # be the ones the request will actually route on, including their own edits.
    live = effective_thresholds("opex", rows=settings)
    return [(s, float(live.get(s, 0))) for s in LADDER], "default"


def _stage_gates(stage, is_last):
    """Which gates fire at a stage — derived, so it cannot drift from the engine."""
    gates = ["sod"]                                    # every signature
    if stage == PRICING_GATE_STAGE:
        gates = ["pricing_gate", "rfq"] + gates        # act_on_step checks both here
    if is_last:
        gates.append("budget_gate")                    # PO issue follows this signature
    return gates


def workflow_view(department=None, lang="en", with_log=True):
    """Everything the Workflow & Governance page renders, read from the database
    so the page can never drift from the engine that enforces it.

    `lang` ('en' | 'ar' | 'tr', normally the reader's users.lang_pref) selects the
    prose column SERVER-SIDE — database text cannot use the client-side data-i18n
    swap. See _localise for the exact fallback order."""
    lang = lang if lang in _LANGS else "en"
    depts = list_departments()
    department = department or (depts[0] if depts else "")
    conn = get_db()
    try:
        # SELECT * so a database whose _ar/_tr ALTER has not run yet still reads.
        smeta = {r["stage"]: dict(r) for r in conn.execute(
            "SELECT * FROM proc_stage_meta").fetchall()}
        rmeta = {r["role_key"]: dict(r) for r in conn.execute(
            "SELECT * FROM proc_role_meta").fetchall()}
        docs = {r["section"]: dict(r) for r in conn.execute(
            "SELECT * FROM proc_doc").fetchall()}
        knob_rows = {r["key"]: dict(r) for r in conn.execute(
            "SELECT key, value, updated_by, updated_at FROM proc_settings").fetchall()}
        settings = {key: row["value"] for key, row in knob_rows.items()}
        roles_map = stage_roles_map(conn)
        knobs = []
        for key, spec in C.WORKFLOW_SETTINGS.items():
            if key == "newvendor_review_egp" and not C.NEWVENDOR_REVIEW_REQUIRED:
                continue    # Control D is off: a knob that does nothing is not offered
            row = knob_rows.get(key) or {}
            eff = (bool_setting(conn, key, rows=settings) if spec["kind"] == "bool"
                   else num_setting(conn, key, rows=settings))
            stored = row.get("value")
            knobs.append({
                "key": key, "kind": spec["kind"], "default": spec["default"],
                "stored": stored, "effective": eff,
                "is_override": stored is not None,
                # a stored value the coercion rejected: shown so nobody has to
                # wonder why their edit "did nothing"
                "ignored": stored is not None and not _same_value(spec, stored, eff),
                "min": spec.get("min"), "max": spec.get("max"),
                "updated_by": row.get("updated_by"), "updated_at": row.get("updated_at"),
            })
    finally:
        conn.close()

    matrix, thr_source = _effective_matrix(department, settings=settings)
    if C.is_hr_department(department):          # submit_pr puts it first for HR
        matrix = [(C.HR_HEAD_STAGE, 0.0)] + list(matrix)
    from app.approvals import item_control as IC
    _icc = get_db()
    try:
        _ic_who = IC.resolve(_icc, department, None)[1]
        if _ic_who:                                 # submit_pr puts it after purchasing
            _thr = dict(matrix)
            matrix = [(s, _thr.get(s, 0.0)) for s in IC.insert_stage([s for s, _ in matrix])]
    finally:
        _icc.close()
    all_roles = effective_roles()

    from app.approvals import i18n_text as T

    L = _labels(lang)            # short labels, resolved server-side (see _labels)

    stages = []
    for i, (stage, thr) in enumerate(matrix, start=1):
        roles = sorted(roles_map.get(stage, set()))
        default_roles = sorted(STAGE_ROLES.get(stage, set()))
        p = _prose(smeta.get(stage), "explanation", stage,
                   C.STAGE_EXPLAIN.get(stage), T.STAGE, lang)
        txt, custom, by, at = p["text"], p["custom"], p["updated_by"], p["updated_at"]
        stages.append({
            "seq": i, "stage": stage, "label": L["stage"].get(stage) or stage_label(stage),
            "roles": roles, "default_roles": default_roles,
            "role_override": roles != default_roles,
            # a role without proc_approve could only be signed by an admin — worth
            # showing rather than silently producing a stuck request
            "roles_cannot_approve": [r for r in roles
                                     if not has_permission(r, "proc_approve")],
            "threshold": thr, "always": thr <= 0,
            "gates": _stage_gates(stage, i == len(matrix)),
            "explanation": txt, "explanation_custom": custom,
            "edit": p["edit"],
            "updated_by": by, "updated_at": at,
            # signed by the person assigned on /procurement/item-control, not a role
            "assignee": (IC.assignee_name(_ic_who) if stage == C.ITEM_CONTROL_STAGE
                         else None),
        })

    role_keys = set(C.ROLE_EXPLAIN)          # documented even if no stage points at one
    for v in roles_map.values():
        role_keys |= set(v)
    roles = []
    for k in sorted(role_keys):
        p = _prose(rmeta.get(k), "explanation", k, C.ROLE_EXPLAIN.get(k), T.ROLE, lang)
        perms = list((all_roles.get(k) or {}).get("perms") or [])
        roles.append({
            "key": k, "label": L["role"].get(k) or (all_roles.get(k) or {}).get("label", k),
            "exists": k in all_roles,
            "perms": ["*"] if "*" in perms else [p2 for p2 in perms if p2.startswith("proc_")],
            "can_approve": has_permission(k, "proc_approve"),
            "signs": [s for s in C.SIGNING_STAGES if k in roles_map.get(s, set())],
            "explanation": p["text"], "explanation_custom": p["custom"],
            "edit": p["edit"],
            "updated_by": p["updated_by"], "updated_at": p["updated_at"],
        })

    def _doc(section):
        p = _prose(docs.get(section), "body", section, _doc_default(section), T.DOC, lang)
        return {"section": section, "body": p["text"], "custom": p["custom"],
                "edit": p["edit"], "updated_by": p["updated_by"],
                "updated_at": p["updated_at"]}

    return {
        "lang": lang,
        "department": department, "departments": depts,
        "threshold_source": thr_source,
        "stages": stages, "roles": roles, "knobs": knobs,
        "overview": _doc("overview"),
        "gates": [_doc(s) for s in ("pricing_gate", "rfq", "sod",
                                    "budget_gate", "three_way_match", "payment_cap")],
        "statuses": [dict(_doc("status." + s), key=s) for s in PR_STATUSES],
        # SoD escalation: the prose plus the chain exactly as configured, so the
        # page documents the rule AND the live wiring rather than a drawing.
        "escalation": dict(_doc("sod_escalation"), chain=escalation_rows(lang)),
        "role_choices": sorted(
            ({"key": k, "label": L["role"].get(k) or v["label"],
              "can_approve": has_permission(k, "proc_approve")}
             for k, v in all_roles.items()), key=lambda r: r["label"].lower()),
        # Every short label already resolved for this reader's language.
        "L": L,
        "sla_hours": C.SLA_HOURS_PER_STAGE, "sla_warn": C.SLA_WARN_HOURS,
        # What three_way_match actually applies, so the governance page never
        # states a tolerance the code does not use.
        "match_tolerance_pct": C.MATCH_TOLERANCE_PCT if C.DOAM_IN_FORCE else 1.0,
        "match_tolerance_abs": C.MATCH_TOLERANCE_ABS if C.DOAM_IN_FORCE else 1.0,
        "match_qty_tolerance_pct": C.MATCH_QTY_TOLERANCE_PCT if C.DOAM_IN_FORCE else 0.0,
        # the change log is audit trail: the super admin's alone (owner, 2026-11-29)
        "log": governance_log() if with_log else [],
    }


def _same_value(spec, stored, effective):
    """Did the stored override survive coercion? Used only to badge a rejected
    value in the UI, never to decide behaviour."""
    if spec["kind"] == "bool":
        return (str(stored).strip().lower() in _TRUE_WORDS) == bool(effective)
    try:
        return float(str(stored).strip()) == float(effective)
    except (TypeError, ValueError):
        return False


def visible_fields(conn=None):
    """Which optional request fields are switched on, as {key: bool}.

    One read for the whole set, so a page renders from a single snapshot rather
    than asking the database once per field. Absent rows mean "as it always
    was": every field defaults to visible.
    """
    own = conn is None
    conn = conn or get_db()
    try:
        return {key: bool_setting(conn, key) for key, _l, _w in C.OPTIONAL_FIELDS}
    finally:
        if own:
            conn.close()


# The warehouse rung's own columns, and how each is read off the form. These are
# the figures the STORE is the authority on — the history in
# attach_item_history() is a starting point, not an answer: it cannot see a
# damaged pallet, a supplier's phone call, or a part the plant has stopped using.
# A value saved here wins; cleared, the computed figure comes back.
_WH_FIELDS = (
    ("item", "text"),              # item code
    ("description", "text"),
    ("stock_days", "num"),
    ("pending_qty", "num"),
    ("last_order_qty", "num"),
    ("last_order_date", "text"),
    ("last_order_price", "num"),
    ("last_stock", "num"),
    ("eta", "text"),
    ("item_class", "text"),        # one of C.ITEM_CLASSES, checked in warehouse_revise
    ("safety_stock", "num"),
)


def _wh_value(raw, kind):
    """One posted warehouse field -> what to store, or _UNSET to leave alone.

    A BLANK box means "I have nothing to say", which clears the override and
    lets the computed figure show again. It does NOT mean zero: a stock-days of
    0 is a claim that the shelf is empty, and typing nothing is not that claim.
    """
    if raw is None:
        return _UNSET
    raw = str(raw).strip()
    if raw == "":
        return None
    if kind == "num":
        try:
            return float(raw)
        except (TypeError, ValueError):
            return _UNSET              # unreadable: keep what is there
    return raw


def _wh_same(a, b):
    """Is this warehouse figure unchanged?

    None and "" both mean "nothing recorded" and are the same answer. ZERO IS
    NOT. `(a or None) == (b or None)` reads naturally and is wrong here: it folds
    0 into None, so a store typing 0 into an empty box — stating that the shelf
    is empty — was silently discarded as "no change".
    """
    a = None if a in (None, "") else a
    b = None if b in (None, "") else b
    if a is None or b is None:
        return a is b
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


class _Unset(object):
    def __repr__(self):
        return "<unset>"


_UNSET = _Unset()



def _qty_moved(changes):
    """Did a QUANTITY change, as opposed to one of the store's own figures?

    Only a quantity moves the total, and only a moved total invalidates a
    signature. Correcting stock-on-hand or a last-order date must not withdraw
    anybody's approval — doing so would make the warehouse screen unusable.
    """
    return any("qty " in c for c in changes)

def attach_consumption(pr, items):
    """Hint beside Proposed safety stock: what the store issued of each line's
    spare part in the last 3 and 6 months (mnt_stock_movements): issues net of
    returns, as maintenance counts it (issue qty is negative, return positive).

    ONE query for every line of the request. Only lines linked to a spare part
    (pr_items.spare_id) have consumption on record; the others get no hint.
    cons_window says which figure applies: 6 months for an import request
    (order_type 'export' = imports.is_import), otherwise 3.
    """
    sids = sorted({it["spare_id"] for it in items if it.get("spare_id")})
    if not sids:
        return items
    now = datetime.now(timezone.utc)
    d3 = (now - timedelta(days=91)).strftime("%Y-%m-%d")
    d6 = (now - timedelta(days=182)).strftime("%Y-%m-%d")
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT spare_id, "
            "COALESCE(SUM(CASE WHEN created_at >= ? THEN -qty ELSE 0 END),0) c3, "
            "COALESCE(SUM(-qty),0) c6 FROM mnt_stock_movements "
            "WHERE type IN ('issue','return') AND created_at >= ? AND spare_id IN (%s) "
            "GROUP BY spare_id"
            % ",".join("?" * len(sids)), [d3, d6] + sids).fetchall()
    except Exception:                                   # noqa: BLE001 - a hint, never the page
        return items
    finally:
        conn.close()
    # a return of something issued before the window can push it below 0
    got = {r["spare_id"]: (max(0.0, float(r["c3"] or 0)), max(0.0, float(r["c6"] or 0)))
           for r in rows}
    window = 6 if _pr_field(pr, "order_type") == "export" else 3
    for it in items:
        if it.get("spare_id"):
            it["cons_3m"], it["cons_6m"] = got.get(it["spare_id"], (0.0, 0.0))
            it["cons_window"] = window
    return items


def wh_fields_missing(items):
    """'n (item)' for each line (1-based, page order) a warehouse rung may not sign
    over: no classification, or stock / new stock with no safety stock (0 counts)."""
    return ["%d (%s)" % (n, (it["item"] or "")[:40]) for n, it in enumerate(items, 1)
            if not it["item_class"]
            or (it["item_class"] != "non_stock" and it["safety_stock"] is None)]


def warehouse_revise(pr_id, qtys, stocks, user, ip=None, fields=None):
    """The warehouse rung corrects the QUANTITY and records what is on the shelf.

    DOAM §4.1 makes Warehouse a demand rung: the question it answers is "is this
    already in stock, and is the quantity right?". Answering it used to mean
    approving a figure the store knew was wrong, or rejecting the whole request
    to have one number changed. Now the store fixes it in place.

    WHAT IT CANNOT TOUCH: price, supplier, and the item itself. Those belong to
    Purchasing, and a warehouse edit must never move commercial value.

    AFTER PRICING IT IS STILL ALLOWED, and re-collects the signatures above.
    This used to be refused outright, and that refusal was a hole rather than a
    control: a buyer who priced a request the moment it was raised removed the
    store's ability to correct the quantity at all, and the warehouse rung — the
    one rung whose entire job is "is this the right quantity, is it on the shelf"
    — became a rubber stamp. PR-2026-000035 is exactly that.

    So a quantity may be corrected whenever, and the honest consequence is paid
    rather than avoided: every signature ALREADY GIVEN ABOVE the correcting rung
    is cleared and must be given again, and the value ladder is rebuilt in case
    the new total crosses a threshold. Signatures below are kept — they were
    given on what is still true. Nobody ends up having signed a figure that
    moved underneath them. The one exception is a send-back in force: the
    signatures it skipped stay and their signers are told (see send_back).
    Returns (ok, msg).
    """
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if (pr["status"] or "") != "pending":
            return False, "not_pending"
        was_priced = (_pr_field(pr, "pricing_status") or "unpriced") == "priced"
        rung = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, pr["current_seq"])).fetchall()
        # EITHER warehouse rung. The store records what is on the shelf and
        # issues against it; the Warehouse Manager reviews and corrects on the
        # rung above. Both are demand rungs on a request carrying no money yet,
        # so the reason this gate exists — never moving a signed total — holds
        # for both. Restricting it to the store rung would also mean nothing
        # could be issued once the request moved up, which is a capability the
        # store has today.
        here_step = next((r for r in rung if r["stage"] in C.WAREHOUSE_STAGES), None)
        if not here_step:
            return False, "not_warehouse_rung"
        here = here_step["stage"]
        # The real row, like act_on_step: an escalated rung (esc_role) is worked
        # by the superior, who must be able to fill what the sign gate asks for.
        if not can_act_step(user, here_step):
            return False, "not_eligible"

        # Refused, not silently dropped like the older figures: these two are new
        # and a bad value must reach the store as an error, before anything is written.
        for posted in (fields or {}).values():
            cls = str(posted.get("item_class") or "").strip()
            if cls and cls not in C.ITEM_CLASSES:
                return False, "bad_item_class"
            ss = str(posted.get("safety_stock") or "").strip()
            if ss:
                try:
                    ok_ss = math.isfinite(float(ss)) and float(ss) >= 0
                except ValueError:
                    ok_ss = False
                if not ok_ss:
                    return False, "bad_safety_stock"
        # English only: the store may not write Arabic into a line's item or
        # description. Text already stored is posted back unchanged and passes.
        from app.approvals.arabic_pdf import has_arabic
        _n = lambda s: " ".join(str(s or "").split())   # a text box drops line breaks
        stored = {str(r["id"]): r for r in conn.execute(
            "SELECT id, item, description FROM pr_items WHERE pr_id=?", (pr_id,)).fetchall()}
        for lid, posted in (fields or {}).items():
            for col in ("item", "description"):
                v = _n(posted.get(col))
                was = _n((stored.get(str(lid)) or {col: ""})[col])
                if has_arabic(v) and v != was:
                    return False, "arabic_text"

        changed = []
        sb = _sb_scope_db(conn, pr)
        sb_only = _sb_only(pr, sb)             # sent back for these lines only
        for row in conn.execute("SELECT * FROM pr_items WHERE pr_id=?",
                                (pr_id,)).fetchall():
            new_q = qtys.get(row["id"], qtys.get(str(row["id"])))
            new_s = stocks.get(row["id"], stocks.get(str(row["id"])))
            sets, args, note = [], [], []
            if new_q is not None:
                try:
                    q = max(0.0, float(new_q))
                except (TypeError, ValueError):
                    q = None
                if q is not None and abs(q - float(row["qty"] or 0)) > 1e-9:
                    sets.append("qty=?")
                    args.append(q)
                    note.append("qty %g → %g" % (float(row["qty"] or 0), q))
            if new_s is not None:
                try:
                    st = max(0.0, float(new_s))
                except (TypeError, ValueError):
                    st = None
                if st is not None and abs(st - float(row["current_stock"] or 0)) > 1e-9:
                    sets.append("current_stock=?")
                    args.append(st)
                    note.append("on hand %g → %g"
                                % (float(row["current_stock"] or 0), st))
            # The rest of the warehouse's own figures (spec §1/§3). Saved on the
            # LINE, so they print on the PR PDF and travel with the request.
            posted = (fields or {}).get(row["id"], (fields or {}).get(str(row["id"]))) or {}
            for col, kind in _WH_FIELDS:
                if col not in posted:
                    continue
                val = _wh_value(posted.get(col), kind)
                if val is _UNSET:
                    continue
                was = row[col] if col in row.keys() else None
                if _wh_same(was, val):
                    continue
                sets.append("%s=?" % col)
                args.append(val)
                # the class is stored as a key; people read its label
                lbl = C.ITEM_CLASS_LABELS if col == "item_class" else {}
                note.append("%s %s → %s" % (col.replace("_", " "),
                                            lbl.get(was, was) if was not in (None, "") else "—",
                                            lbl.get(val, val) if val not in (None, "") else "—"))
            if sets and sb_only and str(row["id"]) not in sb_only:
                conn.rollback()
                return False, "line_locked"
            if sets:
                conn.execute("UPDATE pr_items SET %s WHERE id=?" % ", ".join(sets),
                             tuple(args) + (row["id"],))
                changed.append("%s: %s" % (row["item"], "; ".join(note)))

        if not changed:
            return True, "unchanged"
        # Every correction on the record, by line and by figure. A quantity that
        # moved between the requester asking and the buyer ordering is exactly
        # what an auditor asks about.
        audit(conn, pr_id, (user or {}).get("username"), "warehouse_revised",
              " | ".join(changed)[:2000], ip)

        # A quantity moved on a request that already carries money, so the total
        # every rung above read is no longer the total. Those signatures are
        # withdrawn and must be given again; the ones below stand, because they
        # were given on what is still true.
        requoted = 0
        if was_priced and _qty_moved(changed):
            new_total = conn.execute(
                "SELECT COALESCE(SUM(COALESCE(qty,0) * COALESCE(unit_price,0)),0) t "
                "FROM pr_items WHERE pr_id=?", (pr_id,)).fetchone()["t"]
            conn.execute("UPDATE pr_items SET est_cost = ROUND(CAST(COALESCE(qty,0) * "
                         "COALESCE(unit_price,0) AS NUMERIC), 2) WHERE pr_id=?", (pr_id,))
            conn.execute("UPDATE pr_requests SET total=? WHERE id=?",
                         (round(float(new_total or 0), 2), pr_id))
            # A discounted request is re-netted on the new quantities.
            _net = _reprice(conn, pr_id)
            new_total = new_total if _net is None else _net
            above = conn.execute(
                "SELECT id, seq, stage, approver_user FROM pr_steps "
                "WHERE pr_id=? AND seq > ? AND status <> 'pending' ORDER BY seq",
                (pr_id, pr["current_seq"])).fetchall()
            # a send-back in force keeps the signatures it skipped (see send_back)
            kept = _sb_kept(sb, above)
            if kept:
                _sb_tell_kept(conn, pr, sb, kept, float(pr["total"] or 0),
                              float(new_total or 0))
                above = [st for st in above if st["id"] not in {k["id"] for k in kept}]
            for st in above:
                conn.execute(
                    "UPDATE pr_steps SET status='pending', approver_user=NULL, "
                    "approver_name=NULL, approver_role=NULL, sig_png=NULL, acted_at=NULL, "
                    "comment=NULL, escalated=0, escalated_at=NULL, escalated2_at=NULL "
                    "WHERE id=?", (st["id"],))
            _forget_step_views(conn, [st["id"] for st in above])
            requoted = len(above)
            if requoted:
                who = ", ".join(
                    "%s (%s)" % (stage_label(st["stage"]), st["approver_user"] or "—")
                    for st in above)
                audit(conn, pr_id, (user or {}).get("username"), "signatures_recollected",
                      "The quantity changed after pricing, so the total moved to "
                      "%.2f. Signatures already given above this rung are withdrawn "
                      "and must be given again: %s" % (float(new_total or 0), who), ip)
                notify_users(conn, [st["approver_user"] for st in above
                                    if st["approver_user"]], "warning",
                             "Re-approval needed on %s" % (pr["pr_no"] or "a request"),
                             "The warehouse corrected a quantity after this request "
                             "was priced. The total changed, so your approval has "
                             "been withdrawn and is needed again.",
                             link="/procurement/pr/%d" % pr_id)
            # The new value may need rungs the old one did not.
            _reconcile_value_ladder(conn, pr_id, pr["department"], new_total)

        # The requester is not a priced reader, so the bell (and email) leave
        # the last-order price out; the page shows it to those who may see it.
        told = " | ".join(p for p in map(_no_price, changed) if p)
        if told:
            notify_users(conn, _requester_people(conn, pr), "info",
                         "Quantity corrected on %s" % (pr["pr_no"] or "your request"),
                         "The warehouse checked stock and adjusted your request: "
                         + told[:400],
                         link="/procurement/pr/%d" % pr_id)
        conn.commit()
        return True, ("recollected" if requoted else "revised")
    finally:
        conn.close()


def issue_from_stock(pr_id, issues, user, ip=None):
    """The store hands part of a request over off the shelf instead of buying it.

    `issues` maps pr_items.id -> {"code": <stock code>, "qty": <how many>}. Both
    are chosen explicitly by the storekeeper — nothing is inferred from the item
    text, and nothing moves that they did not pick. A line with no entry is left
    entirely alone.

    WHAT HAPPENS TO THE REQUEST
      every line fully covered -> closed, stock_outcome 'met_from_stock'. It
                                  never reaches Purchasing, no order, no money.
      partly covered           -> the issued amount comes OFF the line's quantity
                                  and the request continues for the shortfall.
      nothing covered          -> unchanged.

    THE SHELF REALLY MOVES. This is the first thing in procurement that changes
    physical inventory, so it goes through maintenance's own _move_stock: the
    same negative-stock guard, the same movement row, the same numbering. Issuing
    on paper while the shelf stays full is worse than not issuing at all — the
    next person reads stock that is not there.

    issued_qty is kept beside qty rather than replacing it: qty becomes what must
    still be bought, and without the separate figure that drop reads as the
    requester changing their mind. Returns (ok, msg).
    """
    from app.maintenance.services import _move_stock
    conn = get_db()
    try:
        # lock the request before reading it: a second press must see what the first did
        conn.execute("UPDATE pr_requests SET current_seq=current_seq WHERE id=?", (pr_id,))
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if (pr["status"] or "") != "pending":
            return False, "not_pending"
        if (_pr_field(pr, "pricing_status") or "unpriced") == "priced":
            return False, "already_priced"
        rung = conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
            (pr_id, pr["current_seq"])).fetchall()
        # EITHER warehouse rung. The store records what is on the shelf and
        # issues against it; the Warehouse Manager reviews and corrects on the
        # rung above. Both are demand rungs on a request carrying no money yet,
        # so the reason this gate exists — never moving a signed total — holds
        # for both. Restricting it to the store rung would also mean nothing
        # could be issued once the request moved up, which is a capability the
        # store has today.
        here_step = next((r for r in rung if r["stage"] in C.WAREHOUSE_STAGES), None)
        if not here_step:
            return False, "not_warehouse_rung"
        # The real row, like act_on_step: an escalated rung (esc_role) is worked
        # by the superior, the signer the page shows this panel to.
        if not can_act_step(user, here_step):
            return False, "not_eligible"

        lines = [dict(r) for r in conn.execute(
            "SELECT id, item, qty, issued_qty, issued_from FROM pr_items WHERE pr_id=?",
            (pr_id,)).fetchall()]
        sb_only = _sb_only(pr, _sb_scope_db(conn, pr))          # sent back for these only
        # lock every item before reading any, always in id order: two requests that
        # share items cannot wait on each other
        spares = set()
        for spec in issues.values():
            code = str((spec or {}).get("code") or "").strip()
            spares.update(r["id"] for r in conn.execute(
                "SELECT id FROM mnt_spare_parts WHERE code=? OR LOWER(code)=LOWER(?)",
                (code, code)).fetchall())
        for spare_id in sorted(spares):
            conn.execute("UPDATE mnt_spare_parts SET stock_qty=stock_qty WHERE id=?", (spare_id,))
        done = []
        for ln in lines:
            spec = issues.get(ln["id"], issues.get(str(ln["id"])))
            if not spec:
                continue
            code = str(spec.get("code") or "").strip()
            try:
                want = float(spec.get("qty") or 0)
            except (TypeError, ValueError):
                want = 0.0
            if not code or want <= 0:
                continue
            want = min(want, float(ln["qty"] or 0))     # never issue more than asked
            if want <= 0:
                continue
            if sb_only and str(ln["id"]) not in sb_only:
                conn.rollback()
                return False, "line_locked"
            sp = conn.execute(
                "SELECT id, stock_qty, COALESCE(reserved_qty,0) AS res FROM "
                "mnt_spare_parts WHERE code=? OR LOWER(code)=LOWER(?)",
                (code, code)).fetchone()
            if not sp:
                # Only the spare store can be moved from here. The materials
                # warehouse issues against a production order, not a purchase
                # request, and reaching into it from this screen would be the
                # kind of change that needs asking about first.
                return False, "not_a_spare"
            free = float(sp["stock_qty"] or 0) - float(sp["res"] or 0)
            if want > free:
                return False, "not_enough_free_stock"
            ok, msg = _move_stock(
                conn, sp["id"], "issue", -want, user, request_id=pr_id,
                notes="Issued against %s" % (pr["pr_no"] or ("PR#%d" % pr_id)))
            if not ok:
                return False, msg
            if float(ln["issued_qty"] or 0) > 0 and not conn.execute(
                    "SELECT id FROM pr_item_issues WHERE pr_item_id=?",
                    (ln["id"],)).fetchone():
                conn.execute(
                    "INSERT INTO pr_item_issues (pr_id, pr_item_id, source_code, qty) "
                    "VALUES (?,?,?,?)",
                    (pr_id, ln["id"], ln["issued_from"], ln["issued_qty"]))
            conn.execute(
                "INSERT INTO pr_item_issues (pr_id, pr_item_id, spare_id, source_code, "
                "qty, issued_by, issued_at) VALUES (?,?,?,?,?,?,?)",
                (pr_id, ln["id"], sp["id"], code, want, (user or {}).get("username"), _now()))
            sources = list(dict.fromkeys(r["source_code"] for r in conn.execute(
                "SELECT source_code FROM pr_item_issues WHERE pr_item_id=? "
                "AND reversed_at IS NULL ORDER BY id", (ln["id"],)).fetchall()
                if r["source_code"]))
            conn.execute(
                "UPDATE pr_items SET qty=?, issued_qty=COALESCE(issued_qty,0)+?, "
                "issued_from=? WHERE id=?",
                (float(ln["qty"] or 0) - want, want, ", ".join(sources), ln["id"]))
            done.append("%s: %g issued from %s" % (ln["item"], want, code))

        if not done:
            return True, "nothing_issued"

        left = conn.execute(
            "SELECT COALESCE(SUM(qty),0) AS n FROM pr_items WHERE pr_id=?",
            (pr_id,)).fetchone()["n"]
        fully = float(left or 0) <= 0
        conn.execute("UPDATE pr_requests SET stock_outcome=? WHERE id=?",
                     ("met_from_stock" if fully else "partial", pr_id))
        if fully:
            # 'closed' is an existing terminal status, deliberately reused rather
            # than inventing a new one: every list, report and filter in the
            # module already understands it, and a new status word would have to
            # be taught to all of them at once.
            conn.execute(
                "UPDATE pr_requests SET status='closed', closed_at=?, current_seq=0, "
                "sendback_scope=NULL WHERE id=?", (_now(), pr_id))
            _clear_sign_prompts(conn, pr, conn.execute(
                "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
                (pr_id, pr["current_seq"])).fetchall())
            conn.execute(
                "UPDATE pr_steps SET status='skipped' WHERE pr_id=? AND status='pending'",
                (pr_id,))
        audit(conn, pr_id, (user or {}).get("username"),
              "issued_from_stock" if not fully else "met_from_stock",
              " | ".join(done)[:2000], ip)
        notify_users(
            conn, _requester_people(conn, pr), "info",
            ("%s met from stock" if fully else "%s partly met from stock")
            % (pr["pr_no"] or "Your request"),
            (" | ".join(done)[:400]) + ("" if fully else
             " — the rest continues to Purchasing."),
            link="/procurement/pr/%d" % pr_id)
        conn.commit()
        return True, "met_from_stock" if fully else "partly_issued"
    finally:
        conn.rollback()      # a refusal part-way must not leave half the stock moved
        conn.close()


def reverse_stock_issue(pr_id, line_id, user, ip=None):
    """Put back what was issued off the shelf, and restore the line.

    A storekeeper issues the wrong quantity, or against the wrong request, and
    until now there was no way back from procurement: the movement would have to
    be hand-written in the maintenance module, and the request's own figures
    would stay wrong regardless. An action that changes physical stock and cannot
    be undone from the screen that did it is a trap, not a feature.

    It is a REVERSAL, not a delete: a second movement of the opposite sign, so
    the shelf's history reads "issued 4, returned 4" rather than pretending the
    first one never happened. That is the same reason a rejected receipt raises a
    debit note instead of editing the receipt.

    Returns (ok, msg).
    """
    from app.maintenance.services import _move_stock
    conn = get_db()
    try:
        # lock the request before reading it: a second press must see what the first did
        conn.execute("UPDATE pr_requests SET current_seq=current_seq WHERE id=?", (pr_id,))
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        ln = conn.execute("SELECT * FROM pr_items WHERE id=? AND pr_id=?",
                          (line_id, pr_id)).fetchone()
        if not ln:
            return False, "line_not_found"
        issued = float(_pr_field(ln, "issued_qty") or 0)
        code = str(_pr_field(ln, "issued_from") or "").strip()
        issue_rows = conn.execute(
            "SELECT * FROM pr_item_issues WHERE pr_item_id=? AND reversed_at IS NULL "
            "ORDER BY id", (line_id,)).fetchall()
        if issued <= 0 or (not issue_rows and not code):
            return False, "nothing_issued"
        # Reversible only while the request has not moved on. Once it is priced,
        # ordered or received, putting stock back would restore a quantity that
        # people have since signed, priced or bought against.
        if (_pr_field(pr, "pricing_status") or "unpriced") == "priced":
            return False, "already_priced"
        if (pr["status"] or "") not in ("pending", "closed", "rejected"):
            return False, "not_reversible"
        # The storekeeper who could have issued it, or a procurement admin — the
        # same pair who can unstick anything else in this module. An admin is
        # included deliberately: the person who made the mistake may be the one
        # person unable to come back and fix it.
        _role = (user or {}).get("role") or ""
        _admin = _role == "super_admin" or user_has_permission(user, "proc_admin")
        if not can_act_step(user, {"stage": "warehouse", "pr_id": pr_id}) and not _admin:
            return False, "not_eligible"
        sb_only = _sb_only(pr, _sb_scope_db(conn, pr))
        if sb_only and str(line_id) not in sb_only:
            return False, "line_locked"

        returns = []
        for row in issue_rows or [{"spare_id": None, "source_code": code, "qty": issued}]:
            if row["spare_id"] is not None:
                sp = conn.execute("SELECT id FROM mnt_spare_parts WHERE id=?",
                                  (row["spare_id"],)).fetchone()
            else:
                sp = conn.execute("SELECT id FROM mnt_spare_parts WHERE code=? OR "
                                  "LOWER(code)=LOWER(?)",
                                  (row["source_code"], row["source_code"])).fetchone()
            if not sp:
                return False, "stock_item_gone"
            returns.append((sp["id"], float(row["qty"]), row["source_code"]))
        for spare_id, qty, source in sorted(returns):      # id order, as issue_from_stock
            ok, msg = _move_stock(
                conn, spare_id, "receipt", qty, user, request_id=pr_id,
                notes="Issue reversed on %s" % (pr["pr_no"] or ("PR#%d" % pr_id)))
            if not ok:
                return False, msg
        if issue_rows:
            conn.execute("UPDATE pr_item_issues SET reversed_at=? WHERE pr_item_id=? "
                         "AND reversed_at IS NULL", (_now(), line_id))
            issued = sum(qty for _, qty, _ in returns)
        returned = ", ".join("%g to %s" % (qty, source) for _, qty, source in returns)

        conn.execute(
            "UPDATE pr_items SET qty=COALESCE(qty,0)+?, issued_qty=0, "
            "issued_from=NULL WHERE id=?", (issued, line_id))
        # A request CLOSED because stock covered it has to start circulating
        # again — the need is back, and nobody has bought anything.
        reopened = False
        if (pr["status"] or "") == "closed":
            _forget_step_views(conn, [r["id"] for r in conn.execute(
                "SELECT id FROM pr_steps WHERE pr_id=? AND status='skipped'", (pr_id,))])
            conn.execute(
                "UPDATE pr_steps SET status='pending', escalated=0, escalated_at=NULL, "
                "escalated2_at=NULL WHERE pr_id=? AND status='skipped'", (pr_id,))
            first = conn.execute(
                "SELECT MIN(seq) AS s FROM pr_steps WHERE pr_id=? AND status='pending'",
                (pr_id,)).fetchone()["s"] or 1
            conn.execute(
                "UPDATE pr_requests SET status='pending', closed_at=NULL, "
                "current_seq=? WHERE id=?", (first, pr_id))
            # back in circulation now: the overdue clock starts today, not at submit
            conn.execute("UPDATE pr_steps SET activated_at=? WHERE pr_id=? AND seq=?",
                         (_now(), pr_id, first))
            reopened = True
        still = conn.execute(
            "SELECT COALESCE(SUM(issued_qty),0) AS n FROM pr_items WHERE pr_id=?",
            (pr_id,)).fetchone()["n"]
        conn.execute("UPDATE pr_requests SET stock_outcome=? WHERE id=?",
                     ("partial" if float(still or 0) > 0 else None, pr_id))

        audit(conn, pr_id, (user or {}).get("username"), "stock_issue_reversed",
              "%s: %s%s" % (ln["item"], returned if issue_rows else
                                    "%g returned to %s" % (issued, code),
                                           " — request reopened" if reopened else ""), ip)
        notify_users(
            conn, _requester_people(conn, pr), "info",
            "Stock issue reversed on %s" % (pr["pr_no"] or "your request"),
            "%g %s went back to stock%s." % (issued, ln["item"],
                                             " and the request is circulating again"
                                             if reopened else "")
            + ((" " + returned) if issue_rows else ""),
            link="/procurement/pr/%d" % pr_id)
        conn.commit()
        if reopened:      # its rungs come back in their stored (maybe pre-2026-12-06) order
            from app.approvals import item_control as IC
            IC.reorder_one(conn, pr_id)
        return True, "reopened" if reopened else "reversed"
    finally:
        conn.rollback()      # a refusal part-way must not leave half the stock moved
        conn.close()


def _payment_status(paid, match, grand):
    target = float(match.get("payable") or 0) if (
        match and float(match.get("debit_open") or 0) > 0) else grand
    return "paid" if paid >= target - 0.01 else ("partial" if paid > 0 else "unpaid")


def _reversal_stock(conn, target, target_id, qty, pr_no):
    # shortcut: a roll-tracked reversal must fit in ONE roll of this PR; reverse roll by roll if not.
    if target == "spare":
        row = conn.execute("SELECT stock_qty, reserved_qty FROM mnt_spare_parts WHERE id=?",
                           (target_id,)).fetchone()
    else:
        row = conn.execute("SELECT stock_qty, reserved_qty, roll_tracked FROM wh_materials WHERE id=?",
                           (target_id,)).fetchone()
        if row and row["roll_tracked"]:
            roll = conn.execute(
                "SELECT id FROM wh_rolls WHERE material_id=? AND grn_ref=? "
                "AND remaining_m-COALESCE(reserved_m,0)>=? ORDER BY id DESC",
                (target_id, pr_no, qty)).fetchone()
            return (bool(roll), roll["id"] if roll else None)
    return (bool(row) and float(row["stock_qty"] or 0) - float(row["reserved_qty"] or 0) >= qty, None)


def _unreceive(conn, pr, item, qty, ref, user):
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM pr_stock_postings WHERE item_id=? AND free=0 ORDER BY id",
        (item["id"],)).fetchall()]
    if any(r["status"] in ("pending", "failed", "posting") for r in rows):
        return False, "posting_unsettled"
    net = {}
    for r in rows:
        if r["status"] == "posted" and not str(r["ref"] or "").startswith("door:"):
            key = (r["target"], r["target_id"])
            net[key] = net.get(key, 0.0) + float(r["qty"] or 0)
    plan, left = [], qty
    for (t, tid), n in net.items():
        if n > 0 and left > 0:
            plan.append((t, tid, min(left, n)))
            left -= min(left, n)
    door, mat = [], None
    try:
        for target, target_id, amount in plan:
            if not _reversal_stock(conn, target, target_id, amount, ref)[0]:
                return False, "stock_issued"
        if (left > 1e-9 and not _pr_field(item, "spare_id")
                and _pr_field(pr, "source_module") != "maintenance"):
            from app.warehouse.services import _resolve_material, _move_stock as wh_move
            def _mat(text):  # an inactive material still holds the stock its receipt booked
                return _resolve_material(conn, text) or _resolve_material(conn, text, active_only=False)
            mat = _mat(item["item"])
            refs = [str(pr["pr_no"]).strip().upper()]
            if _pr_field(pr, "po_no"):
                refs.append(str(pr["po_no"]).strip().upper())
            placeholders = ",".join("?" for _ in refs)
            if mat:
                received = conn.execute(
                    "SELECT COALESCE(SUM(qty),0) AS n FROM wh_movements "
                    "WHERE type='purchase_receiving' AND material_id=? AND UPPER(TRIM(ref)) IN ("
                    + placeholders + ")", (mat["id"], *refs)).fetchone()["n"]
                bridged = conn.execute(
                    "SELECT COALESCE(SUM(qty),0) AS n FROM pr_stock_postings "
                    "WHERE pr_id=? AND target='material' AND target_id=? AND status='posted' "
                    "AND qty>0 AND ref NOT LIKE 'door:%'",
                    (pr["id"], mat["id"])).fetchone()["n"]
                door_reversed = -float(conn.execute(
                    "SELECT COALESCE(SUM(qty),0) AS n FROM pr_stock_postings "
                    "WHERE pr_id=? AND target='material' AND target_id=? "
                    "AND ref LIKE 'door:%' AND status='posted'",
                    (pr["id"], mat["id"])).fetchone()["n"])
                door_net = round(float(received) - float(bridged) - door_reversed, 6)
                if door_net > 1e-9:
                    # Both receipt paths share the same free stock; reverse them separately.
                    if plan:
                        return False, "stock_not_posted"
                    if door_net < left:
                        return False, "stock_not_posted"
                    if mat["roll_tracked"]:
                        rolls = conn.execute(
                            "SELECT id, remaining_m-COALESCE(reserved_m,0) AS free "
                            "FROM wh_rolls WHERE material_id=? AND UPPER(TRIM(grn_ref)) IN ("
                            + placeholders + ") AND remaining_m-COALESCE(reserved_m,0)>? "
                            "ORDER BY id DESC", (mat["id"], *refs, 1e-9)).fetchall()
                        needed = left
                        for roll in rolls:
                            amount = min(needed, float(roll["free"]))
                            door.append((roll["id"], amount))
                            needed -= amount
                            if needed <= 1e-9:
                                break
                        if needed > 1e-9:
                            return False, "stock_issued"
                    else:
                        available = conn.execute(
                            "SELECT stock_qty-COALESCE(reserved_qty,0) AS free "
                            "FROM wh_materials WHERE id=?", (mat["id"],)).fetchone()["free"]
                        if float(available or 0) < left:
                            return False, "stock_issued"
                        door.append((None, left))
            if not mat or door_net <= 1e-9:
                # Door stock for this PR that no line (nor this line's own material) explains may be this line's: refuse, never skip it.
                others = {m["id"] for m in (_mat(o["item"]) for o in conn.execute(
                    "SELECT item FROM pr_items WHERE pr_id=? AND id<>?",
                    (pr["id"], item["id"])).fetchall()) if m} | ({mat["id"]} if mat else set())
                door_rows = conn.execute(
                    "SELECT DISTINCT material_id FROM wh_movements WHERE type='purchase_receiving' "
                    "AND UPPER(TRIM(ref)) IN (" + placeholders + ")", refs).fetchall()
                if any(r["material_id"] not in others for r in door_rows):
                    return False, "stock_not_posted"
    except Exception:
        conn.rollback()
        return False, "stock_unknown"
    # Probe other modules before the first write, then lock and revalidate.
    conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr["id"],))
    current = conn.execute("SELECT status FROM pr_requests WHERE id=?", (pr["id"],)).fetchone()
    line = conn.execute("SELECT received_qty FROM pr_items WHERE id=?", (item["id"],)).fetchone()
    latest = [dict(r) for r in conn.execute(
        "SELECT * FROM pr_stock_postings WHERE item_id=? AND free=0 ORDER BY id",
        (item["id"],)).fetchall()]
    if current["status"] not in ("partially_received", "received"):
        return False, "not_reversible"
    if float(line["received_qty"] or 0) != float(item["received_qty"] or 0) or rows != latest:
        return False, "posting_unsettled"
    if door:
        # Lock stock counters and recheck free quantities before changing the receipt.
        conn.execute("UPDATE wh_materials SET stock_qty=stock_qty WHERE id=?", (mat["id"],))
        for rid, amount in door:
            if rid:
                conn.execute("UPDATE wh_rolls SET remaining_m=remaining_m WHERE id=?", (rid,))
                available = conn.execute(
                    "SELECT remaining_m-COALESCE(reserved_m,0) AS free FROM wh_rolls WHERE id=?",
                    (rid,)).fetchone()
            else:
                available = conn.execute(
                    "SELECT stock_qty-COALESCE(reserved_qty,0) AS free FROM wh_materials WHERE id=?",
                    (mat["id"],)).fetchone()
            if not available or float(available["free"] or 0) < amount:
                conn.rollback()
                return False, "stock_issued"
    conn.execute("UPDATE pr_items SET received_qty=received_qty-? WHERE id=?", (qty, item["id"]))
    lines = conn.execute("SELECT qty, received_qty FROM pr_items WHERE pr_id=?", (pr["id"],)).fetchall()
    status = "received" if all(float(i["received_qty"] or 0) >= float(i["qty"] or 0) for i in lines) else (
        "partially_received" if any(float(i["received_qty"] or 0) > 0 for i in lines) else "po_issued")
    conn.execute("UPDATE pr_requests SET status=? WHERE id=?", (status, pr["id"]))
    if door:
        for rid, amount in door:
            ok, err = wh_move(conn, "adjustment", -amount, user,
                              material_id=None if rid else mat["id"], roll_id=rid,
                              ref=ref, notes=f"Receipt correction door:{item['id']} ({ref})")
            if not ok:
                conn.rollback()
                return False, err
        door_n = sum(1 for r in rows if str(r["ref"] or "").startswith(f"door:{item['id']}:")) + 1
        conn.execute("INSERT INTO pr_stock_postings "
                     "(pr_id,grn_id,ref,item_id,target,target_id,qty,free,status,created_at,posted_at) "
                     "VALUES (?,NULL,?,?,'material',?,?,0,'posted',?,?)",
                     (pr["id"], f"door:{item['id']}:{door_n}", item["id"], mat["id"],
                      -sum(amount for _, amount in door), _now(), _now()))
    n = sum(1 for r in rows if str(r["ref"] or "").startswith("rev:")) + 1
    for target, target_id, amount in plan:
        conn.execute("INSERT INTO pr_stock_postings "
                     "(pr_id,grn_id,ref,item_id,target,target_id,qty,free,status,created_at) "
                     "VALUES (?,NULL,?,?,?,?,?,0,'pending',?)",
                     (pr["id"], f"rev:{item['id']}:{n}", item["id"], target, target_id, -amount, _now()))
        n += 1
    return True, sum(amount for _, _, amount in plan) + sum(amount for _, amount in door)


def _correct_receipt(pr_id, item_id, qty, reason, user, ip, returned):
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        return False, "bad_qty"
    conn = get_db()
    try:
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        if pr["status"] not in ("partially_received", "received"):
            return False, "not_reversible"
        item = conn.execute("SELECT * FROM pr_items WHERE id=? AND pr_id=?", (item_id, pr_id)).fetchone()
        if not item or not 0 < qty <= float(item["received_qty"] or 0):
            return False, "bad_qty"
        ok, result = _unreceive(conn, pr, item, qty, pr["pr_no"], user)
        if not ok:
            return False, result
        if returned:
            _record_return(conn, pr_id, pr, [{"item_id": item["id"], "item": item["item"],
                "qty": qty, "unit": item["unit"], "unit_price": net_unit_price(item)}], reason, user, grn_id=None)
        note = f"; only {result:g} had reached stock" if result < qty else ""
        audit(conn, pr_id, (user or {}).get("username"),
              "returned_after_receipt" if returned else "receipt_reversed",
              f"{item['item']} (line {item['id']}): {qty:g}; {reason}{note}", ip)
        if not returned:   # a return was already announced by _record_return
            _notify_correction(conn, pr, user, "Receipt corrected",
                               f"{qty:g} {item['item']} taken off the receipt: {reason}")
        conn.commit()
    finally:
        conn.close()
    post_stock_postings(pr_id, user)
    return True, ""


def _notify_correction(conn, pr, user, title, what):
    """A void / reversal: the requester side and the other desk hear it, with no
    amounts (the requester reads this), never the person who made it."""
    notify_users(conn, (_requester_people(conn, pr) | _other_side(conn, user))
                 - {(user or {}).get("username")}, "warning", f"{title}: {pr['pr_no']}",
                 f"{pr['pr_no']}: {what}"[:600], link=_pr_link(pr["id"]))


def reverse_receipt(pr_id, item_id, qty, reason, user, ip=None):
    return _correct_receipt(pr_id, item_id, qty, reason, user, ip, False)


def return_to_supplier(pr_id, item_id, qty, reason, user, ip=None):
    return _correct_receipt(pr_id, item_id, qty, reason, user, ip, True)


def _unpost(row, actor):
    conn = get_db()
    try:
        q = -float(row["qty"])
        try:
            # no-op write locks the stock row so two corrections cannot both pass the check
            conn.execute("UPDATE " + ("mnt_spare_parts" if row["target"] == "spare" else "wh_materials")
                         + " SET stock_qty=stock_qty WHERE id=?", (row["target_id"],))
            available, roll_id = _reversal_stock(conn, row["target"], row["target_id"], q, row["pr_no"])
        except Exception:
            conn.rollback()
            return False, "stock_unknown"
        if not available:
            conn.rollback()
            return False, "stock_issued"
        notes = f"Receipt correction {row['ref']} ({row['pr_no']})"
        if row["target"] == "spare":
            from app.maintenance.services import _move_stock
            ok, err = _move_stock(conn, row["target_id"], "correction", -q, actor, notes=notes)
        else:
            from app.warehouse.services import _move_stock as wh_move
            ok, err = wh_move(conn, "adjustment", -q, actor,
                              material_id=None if roll_id else row["target_id"], roll_id=roll_id,
                              ref=row["pr_no"], notes=notes)
        if ok:
            conn.commit()
        else:
            conn.rollback()
        return ok, err
    except Exception as exc:
        conn.rollback()
        return False, str(exc)
    finally:
        conn.close()


def void_invoice(inv_id, reason, user, ip=None):
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        inv = conn.execute("SELECT * FROM pr_invoices WHERE id=?", (inv_id,)).fetchone()
        if not inv:
            return False, "not_found"
        pr_id = inv["pr_id"]
        conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr_id,))
        inv = conn.execute("SELECT * FROM pr_invoices WHERE id=?", (inv_id,)).fetchone()
        if inv["reversal_of"] is not None or inv["status"] == "void" or conn.execute(
                "SELECT id FROM pr_invoices WHERE reversal_of=?", (inv_id,)).fetchone():
            return False, "already_void"
        scope, args = "pr_id=?", (pr_id,)
        if inv["po_id"] is not None:
            scope += " AND po_id=?"
            args += (inv["po_id"],)
        paid = conn.execute("SELECT COALESCE(SUM(amount),0) n FROM pr_payments WHERE " + scope, args).fetchone()["n"]
        other = conn.execute("SELECT COALESCE(SUM(amount+COALESCE(tax,0)),0) n FROM pr_invoices WHERE "
                             + scope + " AND id!=? AND COALESCE(status,'')!='void'",
                             args + (inv_id,)).fetchone()["n"]
        direct = conn.execute("SELECT COALESCE(SUM(amount),0) n FROM pr_payments WHERE invoice_id=?",
                              (inv_id,)).fetchone()["n"]
        if float(paid) > float(other) + 0.01 or float(direct) > 0.01:
            return False, "invoice_paid"
        conn.execute("UPDATE pr_invoices SET status='void' WHERE id=?", (inv_id,))
        conn.execute("INSERT INTO pr_invoices (pr_id,po_id,invoice_no,currency,amount,tax,status,"
                     "reversal_of,notes,created_by,created_at) VALUES (?,?,?,?,?,?,'void',?,?,?,?)",
                     (pr_id, inv["po_id"], inv["invoice_no"], inv["currency"], -float(inv["amount"] or 0),
                      -float(inv["tax"] or 0), inv_id, reason, (user or {}).get("username"), _now()))
        audit(conn, pr_id, (user or {}).get("username"), "invoice_voided", f"Invoice #{inv_id}: {reason}", ip)
        _notify_correction(conn, conn.execute("SELECT * FROM pr_requests WHERE id=?",
                                              (pr_id,)).fetchone(), user, "Invoice voided",
                           f"invoice {inv['invoice_no'] or ''} was voided: {reason}")
        conn.commit()
    finally:
        conn.close()
    three_way_match(pr_id)
    return True, ""


def reverse_payment(pay_id, reason, user, ip=None):
    reason = (reason or "").strip()
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        pay = conn.execute("SELECT * FROM pr_payments WHERE id=?", (pay_id,)).fetchone()
    finally:
        conn.close()
    if not pay:
        return False, "not_found"
    pr_id = pay["pr_id"]
    match = three_way_match(pr_id)
    conn = get_db()
    try:
        conn.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pr_id,))
        pay = conn.execute("SELECT * FROM pr_payments WHERE id=?", (pay_id,)).fetchone()
        if pay["reversal_of"] is not None or conn.execute(
                "SELECT id FROM pr_payments WHERE reversal_of=?", (pay_id,)).fetchone():
            return False, "already_reversed"
        pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
        now = _now()
        conn.execute("INSERT INTO pr_payments (pr_id,po_id,invoice_id,amount,currency,method,reference,"
                     "paid_at,notes,reversal_of,created_by,created_at) VALUES (?,?,?,?,?,'reversal',?,?,?,?,?,?)",
                     (pr_id, pay["po_id"], pay["invoice_id"], -float(pay["amount"] or 0), pay["currency"],
                      pay["reference"], _today(), reason, pay_id, (user or {}).get("username"), now))
        paid = float(pr["paid_amount"] or 0) - float(pay["amount"] or 0)
        status = _payment_status(paid, match, pr_amounts(pr)["grand"] - _cancelled_grand(conn, pr_id))
        conn.execute("UPDATE pr_requests SET paid_amount=?, payment_status=? WHERE id=?", (round(paid, 2), status, pr_id))
        audit(conn, pr_id, (user or {}).get("username"), "payment_reversed", f"Payment #{pay_id}: {reason}", ip)
        _notify_correction(conn, pr, user, "Payment reversed", f"a payment was reversed: {reason}")
        conn.commit()
        return True, ""
    finally:
        conn.close()


def change_requester(pr_id, username, actor, reason="", ip=None):
    """Make another user the requester of a request (keyed in on their behalf).
    Procurement admins only (the route checks). Returns (ok, msg):
    not_found / no_user / inactive / same / reason_required / signed_own."""
    reason = (reason or "").strip()[:300]
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        pr = conn.execute("SELECT id, requester, department FROM pr_requests WHERE id=?",
                          (pr_id,)).fetchone()
        if not pr:
            return False, "not_found"
        u = conn.execute("SELECT id, username, full_name, is_active FROM users "
                         "WHERE LOWER(username)=LOWER(?)", ((username or "").strip(),)).fetchone()
        if not u:
            return False, "no_user"
        if not u["is_active"]:
            return False, "inactive"
        if (pr["requester"] or "").lower() == u["username"].lower():
            return False, "same"
        # They would then have approved their own request.
        if conn.execute("SELECT 1 FROM pr_steps WHERE pr_id=? AND status='approved' AND "
                        "LOWER(COALESCE(approver_user,''))=LOWER(?)",
                        (pr_id, u["username"])).fetchone():
            return False, "signed_own"
        # ...or hold its waiting Item control rung, which nobody else may sign.
        if conn.execute("SELECT 1 FROM pr_steps WHERE pr_id=? AND stage=? AND status='pending' "
                        "AND LOWER(COALESCE(assignee,''))=LOWER(?)",
                        (pr_id, C.ITEM_CONTROL_STAGE, u["username"])).fetchone():
            return False, "item_controller"
        conn.execute("UPDATE pr_requests SET requester=?, requester_name=?, requester_user_id=? "
                     "WHERE id=?", (u["username"], u["full_name"] or u["username"], u["id"], pr_id))
        audit(conn, pr_id, (actor or {}).get("username") or "system", "requester_changed",
              "%s -> %s: %s" % (pr["requester"], u["username"], reason), ip)
        conn.commit()
        # The new requester may be listed on an Item control group: add its rung now
        # (backfill: own transaction per request, idempotent, skip rules included).
        from app.approvals import item_control as IC
        for g in IC.groups_for(conn, pr["department"], u["username"], pr_id):
            IC.backfill(conn, g, (actor or {}).get("username") or "system", ip,
                        limit=None, pr_id=pr_id)
        return True, u["full_name"] or u["username"]
    finally:
        conn.close()


def active_users_brief():
    """(username, full name) of every active user, for the change-requester picker."""
    conn = get_db()
    try:
        return [(r["username"], r["full_name"] or r["username"]) for r in conn.execute(
            "SELECT username, full_name FROM users WHERE is_active=1 "
            "ORDER BY LOWER(COALESCE(full_name, username))").fetchall()]
    finally:
        conn.close()


def _repeat_payment(conn, pr_id, amount, reference, username, window_s=120):
    """True when the same person booked the same amount and reference on this
    request in the last `window_s` seconds and it was not reversed: a double tap
    on a slow phone, not a second instalment."""
    r = conn.execute(
        "SELECT created_at FROM pr_payments p WHERE pr_id=? AND ABS(amount-?)<0.005 "
        "AND COALESCE(reference,'')=? AND created_by=? AND reversal_of IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM pr_payments x WHERE x.reversal_of=p.id) "
        "ORDER BY id DESC LIMIT 1",
        (pr_id, amount, (reference or "").strip(), username or "system")).fetchone()
    if not r or not r["created_at"]:
        return False
    try:
        at = datetime.strptime(str(r["created_at"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - at).total_seconds() < window_s


def _money(raw):
    """A money value as a finite, non-negative float; None for '1,500', 'nan',
    'inf', negatives or junk. Blank counts as 0 (callers decide if 0 is allowed)."""
    try:
        v = float(raw if raw not in (None, "") else 0)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def sees_all_prs(user):
    """True for admins and anyone with a working procurement role; a plain
    requester (proc_view / proc_create only) sees only the requests they raised,
    and the HR Director only Human Resources' (hr_depts)."""
    if not user:
        return False
    if user.get("role") == "super_admin":
        return True
    return any(user_has_permission(user, p) for p in C.ALL_PR_PERMS
               if not (p == "proc_approve" and user.get("role") in C.HR_SCOPED_ROLES))


def hr_scoped(user):
    """An HR Director who may sign, and holds nothing that opens every request."""
    return bool(user and user.get("role") in C.HR_SCOPED_ROLES
                and user_has_permission(user, "proc_approve") and not sees_all_prs(user))


def hr_depts(user):
    """The Human Resources spellings actually written on requests, for an HR-scoped signer; else []."""
    if not hr_scoped(user):
        return []
    conn = get_db()
    try:
        return [r["department"] for r in conn.execute(
            "SELECT DISTINCT department FROM pr_requests").fetchall()
            if C.is_hr_department(r["department"])]
    finally:
        conn.close()


def list_scope(user, mine=False):
    """list_prs() arguments for what this user may list: everything, their own
    requests, or (HR Director) their own plus Human Resources'."""
    if sees_all_prs(user) and not mine:
        return {}
    return {"requester": user["username"], "depts": () if mine else hr_depts(user)}


def _waits_on(user, pr):
    """Is the request's current rung one this user may sign (a delegation included)?"""
    if _pr_field(pr, "status") != "pending":
        return False
    conn = get_db()
    try:
        steps = conn.execute("SELECT * FROM pr_steps WHERE pr_id=? AND status='pending' AND seq=?",
                             (_pr_field(pr, "id"), _pr_field(pr, "current_seq"))).fetchall()
    finally:
        conn.close()
    return any(can_act_step(user, s) for s in steps)


def can_view_pr(user, pr):
    """May this user open this request (page, PDFs, files)?"""
    if sees_all_prs(user):
        return True
    if not user or not pr:
        return False
    un = (user.get("username") or "").lower()
    if bool(un) and ((_pr_field(pr, "requester") or "").lower() == un
                     or (_pr_field(pr, "requester_user_id") is not None
                         and _pr_field(pr, "requester_user_id") == user.get("id"))):
        return True
    if hr_scoped(user) and (C.is_hr_department(_pr_field(pr, "department")) or _waits_on(user, pr)):
        return True
    # Anyone who signed a step may open it again (the "Signed by me" list, owner 2026-12-09).
    if bool(un) and _signed_by(un, _pr_field(pr, "id")):
        return True
    # The item controller opens the requests assigned to them and those they signed.
    from app.approvals import item_control as IC
    return IC.can_view(user, _pr_field(pr, "id"))


def _signed_by(username, pr_id):
    conn = get_db()
    try:
        return bool(conn.execute(
            "SELECT 1 FROM pr_steps WHERE pr_id=? AND status='approved' "
            "AND LOWER(COALESCE(approver_user,''))=LOWER(?) LIMIT 1", (pr_id, username)).fetchone())
    except Exception:                                        # noqa: BLE001
        conn.rollback()
        return False
    finally:
        conn.close()


# Route argument -> the table whose pr_id says which request a file/document belongs to.
_PR_OF_ARG = {"quote_id": "pr_quotes", "inv_id": "pr_invoices", "ret_id": "pr_returns",
              "att_id": "pr_attachments", "charge_id": "pr_landed_charges",
              "rev_id": "pr_po_revisions"}


def pr_for_args(view_args):
    """The pr_requests row a procurement URL points at, or None."""
    view_args = view_args or {}
    conn = get_db()
    try:
        pid = view_args.get("pr_id")
        if pid is None:
            for arg, table in _PR_OF_ARG.items():
                if arg in view_args:
                    try:
                        r = conn.execute("SELECT pr_id FROM %s WHERE id=?" % table,
                                         (view_args[arg],)).fetchone()
                    except Exception:
                        conn.rollback()
                        r = None
                    pid = r["pr_id"] if r else None
                    break
        if pid is None:
            return None
        return conn.execute("SELECT id, requester, requester_user_id, department, status, current_seq "
                            "FROM pr_requests WHERE id=?",
                            (pid,)).fetchone()
    finally:
        conn.close()

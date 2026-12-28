"""
HR lane H — communication & engagement services (ported from the HR package's
communications / policies / emergency modules, rebuilt on the platform DB).

  audience   all / departments / locations, resolved to active employees and their
             HR-verified accounts; snapshotted when an item goes live.
  campaigns  draft -> p9_campaign approval (HR Manager, never the author) ->
             scheduled | published; reject -> back to draft; read receipts + RSVP.
  policies   policy -> numbered versions: draft -> p9_policy approval -> published
             (the previous published version becomes superseded) -> retired.
             Acknowledgement is bound to one version; reminders via the bell.
  emergency  send at once to all / departments / locations (bell + push + email),
             'I am safe' / 'I need help' check-in, supervisor check-in, close.
  celebrations birthdays (lane A) + work anniversaries; greetings on the day.

Every write here checks the caller's right itself (routes check too). Bell rows are
addressed (target_user) with module 'hrm'; web push follows the bell automatically.
"""
import base64
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.db import get_db, utcnow
from app.hrm import workflow as wf
from app.hrm.core import services as core
from app.hrm.dbx import bulk_insert
from app.security import user_has_permission

log = logging.getLogger("tc.hrm.engage")

EV, EM, EA, ER = "hrm_engage_view", "hrm_engage_manage", "hrm_engage_approve", "hrm_engage_results_view"
SELF = ("hrm_self", "hrm_core_view")          # who sees colleagues' celebrations (lane A's rule)
LANGS = ("en", "ar", "tr")
CAMPAIGN_TYPES = ("announcement", "news", "event", "greeting", "benefits", "recognition")
SCOPES = ("all", "departments", "locations")
SEVERITIES = ("info", "warning", "critical")
RSVPS = ("yes", "no", "maybe")
FILE_MIME = {"application/pdf"}
FILE_MAX = 5 * 1024 * 1024
REMIND_BEFORE_DAYS = 3                        # policy: daily bell from 3 days before the due date


class Err(Exception):
    """A user-facing refusal; .code is an i18n key (hrm.eng.err.*)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _run(fn):
    """fn(conn) in one transaction -> (True, value) or (False, i18n code)."""
    conn = get_db()
    try:
        val = fn(conn)
        conn.commit()
        return True, val
    except Err as e:
        conn.rollback()
        return False, e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def can(user, perm):
    return bool(user) and user_has_permission(user, perm)


def need(user, perm):
    if not can(user, perm):
        raise Err("hrm.eng.err.forbidden")


def lang_of(user):
    lg = (user or {}).get("lang_pref") or "en"
    return lg if lg in LANGS else "en"


def L(row, base, lang):
    """Localised column (falls back to English)."""
    return (row.get(f"{base}_{lang}") if lang != "en" else None) or row.get(f"{base}_en") or ""


def today():
    return core.today()


def _txt(v, n):
    return (str(v or "")).strip()[:n]


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _date(v, required=False):
    s = _txt(v, 10)
    if not s:
        if required:
            raise Err("hrm.eng.err.date")
        return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise Err("hrm.eng.err.date")


def local_to_utc(v):
    """'YYYY-MM-DDTHH:MM' typed in company time -> naive UTC text, or None."""
    s = _txt(v, 16).replace(" ", "T")
    if not s:
        return None
    from app.timefmt import TZ
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=TZ)
    except ValueError:
        raise Err("hrm.eng.err.datetime")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def utc_to_local_input(v):
    from app.timefmt import local
    return local(v, 16, clt=False).replace(" ", "T") if v else ""


# ---- server-side text for bell rows / emails, read from the same i18n files ----------------
_I18N = {}
_I18N_DIR = Path(__file__).resolve().parents[2] / "static" / "i18n"


def tx(key, lang="en", **kw):
    if lang not in _I18N:
        try:
            _I18N[lang] = json.loads((_I18N_DIR / f"{lang}.json").read_text(encoding="utf-8"))
        except Exception:
            _I18N[lang] = {}
    s = _I18N[lang].get(key) or (tx(key, "en") if lang != "en" else key)
    try:
        return s.format(**kw) if kw else s
    except (KeyError, IndexError, ValueError):
        return s


def _bell(conn, username, title_key, msg_key, link, ext_key, lang="en", severity="info", **kw):
    if not username:
        return False
    return core.bell(conn, tx(title_key, lang, **kw)[:200], tx(msg_key, lang, **kw)[:500], link,
                     ext_key=ext_key, target_user=username, severity=severity)


def _users(conn, ids):
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    out = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in conn.execute("SELECT id, username, full_name, email, lang_pref FROM users WHERE is_active=1 AND id IN "
                              f"({','.join('?' * len(part))})", part).fetchall():
            out[r["id"]] = dict(r)
    return out


def my_employee(conn, user):
    return wf._employee_of_user(conn, user["id"]) if user else None


def _reader(conn, user, alias="a"):
    """(sql, args) for 'my' rows in a campaign / policy snapshot. Rows are written per employee,
    so they are matched through my HR-verified employee record as it is NOW: an account linked
    or verified after the item went out still sees it, and a link HR removed no longer does."""
    return f"{alias}.employee_id=?", [my_employee(conn, user) or -1]


# ---- audience ---------------------------------------------------------------------------------
def org_options(lang="en"):
    conn = get_db()
    try:
        out = {}
        for kind, table in (("departments", "hrm_departments"), ("locations", "hrm_locations")):
            rows = conn.execute(f"SELECT id, name_en, name_ar, name_tr FROM {table} WHERE COALESCE(active,1)=1 "
                                "ORDER BY name_en").fetchall()
            out[kind] = [{"id": r["id"], "name": L(dict(r), "name", lang)} for r in rows]
        return out
    finally:
        conn.close()


def audience_from_form(form, conn):
    scope = form.get("aud_scope") or "all"
    if scope not in SCOPES:
        raise Err("hrm.eng.err.audience")
    if scope == "all":
        return {"scope": "all", "ids": []}
    table = "hrm_departments" if scope == "departments" else "hrm_locations"
    ids = sorted({i for i in (_int(v) for v in form.getlist("aud_" + scope)) if i})
    if not ids:
        raise Err("hrm.eng.err.audience")
    found = {r["id"] for r in conn.execute(f"SELECT id FROM {table} WHERE id IN ({','.join('?' * len(ids))})",
                                           ids).fetchall()}
    if found != set(ids):
        raise Err("hrm.eng.err.audience")
    return {"scope": scope, "ids": ids}


def parse_audience(text):
    try:
        a = json.loads(text or "{}")
    except (TypeError, ValueError):
        a = {}
    scope = a.get("scope") if a.get("scope") in SCOPES else "all"
    return {"scope": scope, "ids": [int(i) for i in (a.get("ids") or []) if str(i).isdigit()]}


_ACTIVE = core.ACTIVE_SQL + " AND COALESCE(e.is_deleted,0)=0"


def members(conn, aud):
    """[{employee_id, user_id (verified link or None), dept_id}] of active employees in the audience."""
    sql = ("SELECT e.id AS employee_id, e.dept_id, u.id AS user_id FROM prob_employees e "
           "LEFT JOIN users u ON u.id = e.user_id AND u.is_active=1 AND u.hrm_link_verified=1 "
           f"WHERE {_ACTIVE}")
    args = []
    if aud["scope"] != "all":
        col = "e.dept_id" if aud["scope"] == "departments" else "e.location_id"
        if not aud["ids"]:
            return []
        sql += f" AND {col} IN ({','.join('?' * len(aud['ids']))})"
        args = list(aud["ids"])
    return [dict(r) for r in conn.execute(sql + " ORDER BY e.id", args).fetchall()]


def audience_label(conn, aud, lang="en"):
    if aud["scope"] == "all":
        return tx("hrm.eng.aud.everyone", lang)
    table = "hrm_departments" if aud["scope"] == "departments" else "hrm_locations"
    if not aud["ids"]:
        return "—"
    rows = conn.execute(f"SELECT name_en, name_ar, name_tr FROM {table} WHERE id IN "
                        f"({','.join('?' * len(aud['ids']))}) ORDER BY name_en", aud["ids"]).fetchall()
    return ", ".join(L(dict(r), "name", lang) for r in rows)


def audience_preview(aud_text):
    conn = get_db()
    try:
        m = members(conn, parse_audience(aud_text))
        return {"employees": len(m), "reachable": sum(1 for x in m if x["user_id"])}
    finally:
        conn.close()


# ---- campaigns (news & announcements) ---------------------------------------------------------
def _campaign(conn, cid):
    r = conn.execute("SELECT * FROM hrm_campaigns WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def campaign_save(form, user, cid=None):
    def go(conn):
        need(user, EM)
        c = _campaign(conn, cid) if cid else None
        if cid and not c:
            raise Err("hrm.eng.err.not_found")
        if c and c["status"] != "draft":
            raise Err("hrm.eng.err.not_draft")
        ctype = form.get("campaign_type")
        if ctype not in CAMPAIGN_TYPES:
            raise Err("hrm.eng.err.type")
        vals = {"campaign_type": ctype}
        for lg in LANGS:
            vals[f"title_{lg}"] = _txt(form.get(f"title_{lg}"), 200) or None
            vals[f"body_{lg}"] = _txt(form.get(f"body_{lg}"), 8000) or None
        if not vals["title_en"] or not vals["body_en"]:
            raise Err("hrm.eng.err.title_body")
        vals["audience_json"] = json.dumps(audience_from_form(form, conn))
        vals["scheduled_for"] = local_to_utc(form.get("scheduled_for"))
        if vals["scheduled_for"] and vals["scheduled_for"] <= utcnow():
            raise Err("hrm.eng.err.past")
        vals["event_date"] = _date(form.get("event_date"), required=ctype == "event")
        vals["event_location"] = _txt(form.get("event_location"), 200) or None
        nom = _int(form.get("nominee_employee_id")) if ctype == "recognition" else None
        if nom and not conn.execute("SELECT id FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0",
                                    (nom,)).fetchone():
            raise Err("hrm.eng.err.not_found")
        vals["nominee_employee_id"] = nom
        vals["pinned"] = 1 if form.get("pinned") else 0
        vals["requires_ack"] = 1 if form.get("requires_ack") else 0
        now = utcnow()
        if c:
            conn.execute(f"UPDATE hrm_campaigns SET {', '.join(k + '=?' for k in vals)}, updated_at=? WHERE id=?",
                         list(vals.values()) + [now, cid])
            core.audit(conn, user, "hrm_eng_campaign_update", f"campaign {cid}")
            return cid
        cols = list(vals) + ["status", "created_by", "created_at", "updated_at"]
        new = conn.execute(f"INSERT INTO hrm_campaigns ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                           list(vals.values()) + ["draft", user["id"], now, now]).lastrowid
        conn.execute("UPDATE hrm_campaigns SET ref=? WHERE id=?", (f"COM-{new:05d}", new))
        core.audit(conn, user, "hrm_eng_campaign_create", f"campaign {new}")
        nid = _int(form.get("nomination_id"))
        if nid and ctype == "recognition":
            _nomination_accept(conn, nid, new, user)
        return new
    return _run(go)


def campaign_submit(cid, user):
    """Draft -> pending_approval + a p9_campaign instance (the HR Manager signs it off)."""
    def claim(conn):
        need(user, EM)
        c = _campaign(conn, cid)
        if not c:
            raise Err("hrm.eng.err.not_found")
        if not (conn.execute("UPDATE hrm_campaigns SET status='pending_approval', submitted_at=?, reject_reason=NULL, "
                             "updated_at=? WHERE id=? AND status='draft'", (utcnow(), utcnow(), cid)).rowcount or 0):
            raise Err("hrm.eng.err.not_draft")
        return c
    ok, c = _run(claim)
    if not ok:
        return ok, c
    try:
        st = wf.start("p9_campaign", "campaign", cid, user, {"title": c["title_en"], "ref": c["ref"]})
    except Exception:
        _run(lambda conn: conn.execute("UPDATE hrm_campaigns SET status='draft' WHERE id=?", (cid,)))
        raise
    _run(lambda conn: conn.execute("UPDATE hrm_campaigns SET wf_instance_id=? WHERE id=?", (st["id"], cid)))
    return True, cid


def campaign_withdraw(cid, user):
    """The author takes a campaign back from approval (workflow cancel -> draft)."""
    conn = get_db()
    try:
        c = _campaign(conn, cid)
    finally:
        conn.close()
    if not c or c["status"] != "pending_approval" or not c["wf_instance_id"]:
        return False, "hrm.eng.err.not_pending"
    res = wf.cancel(c["wf_instance_id"], user, "withdrawn")
    return (True, cid) if res["ok"] else (False, "hrm.eng.err.not_author")


def campaign_cancel(cid, user):
    def go(conn):
        need(user, EM)
        if not (conn.execute("UPDATE hrm_campaigns SET status='cancelled', cancelled_at=?, updated_at=? "
                             "WHERE id=? AND status IN ('draft','scheduled')", (utcnow(), utcnow(), cid)).rowcount or 0):
            raise Err("hrm.eng.err.not_cancellable")
        core.audit(conn, user, "hrm_eng_campaign_cancel", f"campaign {cid}")
        return cid
    return _run(go)


def campaign_publish_now(cid, user):
    def go(conn):
        need(user, EM)
        c = _campaign(conn, cid)
        if not c or c["status"] != "scheduled":
            raise Err("hrm.eng.err.not_scheduled")
        _publish_campaign(conn, c)
        core.audit(conn, user, "hrm_eng_campaign_publish_now", f"campaign {cid}")
        return cid
    return _run(go)


def _publish_campaign(conn, c):
    """Snapshot the audience, mark published, ring every reachable member. Caller's transaction."""
    if not (conn.execute("UPDATE hrm_campaigns SET status='published', published_at=?, updated_at=? "
                         "WHERE id=? AND status IN ('pending_approval','scheduled')",
                         (utcnow(), utcnow(), c["id"])).rowcount or 0):
        return 0
    m = members(conn, parse_audience(c["audience_json"]))
    for x in m:
        conn.execute("INSERT OR IGNORE INTO hrm_campaign_audience (campaign_id, employee_id, user_id) VALUES (?,?,?)",
                     (c["id"], x["employee_id"], x["user_id"]))
    conn.execute("UPDATE hrm_campaigns SET audience_count=? WHERE id=?", (len(m), c["id"]))
    us = _users(conn, [x["user_id"] for x in m])
    for u in us.values():
        lg = lang_of(u)
        _bell(conn, u["username"], "hrm.eng.bell.news_title", "hrm.eng.bell.news_msg", f"/hr/news/{c['id']}",
              f"hrm:eng:camp:{c['id']}:{u['username']}", lg, title=L(c, "title", lg))
    return len(m)


def _last_task(conn, inst_id, status):
    r = conn.execute("SELECT acted_by, reason FROM hrm_wf_tasks WHERE instance_id=? AND status=? ORDER BY id DESC",
                     (inst_id, status)).fetchone()
    return dict(r) if r else {}


def _campaign_closed(conn, inst, status, outcome):
    c = _campaign(conn, inst["subject_id"])
    if not c or c["status"] != "pending_approval":
        return
    if status == "completed":
        t = _last_task(conn, inst["id"], "done")
        conn.execute("UPDATE hrm_campaigns SET approved_by=?, approved_at=? WHERE id=?",
                     (t.get("acted_by"), utcnow(), c["id"]))
        if c["scheduled_for"] and c["scheduled_for"] > utcnow():
            conn.execute("UPDATE hrm_campaigns SET status='scheduled', updated_at=? WHERE id=?", (utcnow(), c["id"]))
        else:
            _publish_campaign(conn, c)
    else:            # rejected (reason kept) or withdrawn: back to draft for the author to fix
        reason = _last_task(conn, inst["id"], "rejected").get("reason") if status == "rejected" else None
        conn.execute("UPDATE hrm_campaigns SET status='draft', reject_reason=?, updated_at=? WHERE id=?",
                     (reason, utcnow(), c["id"]))


def list_campaigns(status=None, ctype=None, lang="en"):
    conn = get_db()
    try:
        sql, args = ("SELECT c.*, u.full_name AS author, (SELECT COUNT(*) FROM hrm_campaign_audience a WHERE "
                     "a.campaign_id=c.id AND a.read_at IS NOT NULL) AS read_n FROM hrm_campaigns c "
                     "LEFT JOIN users u ON u.id=c.created_by WHERE 1=1"), []
        if status:
            sql, args = sql + " AND c.status=?", args + [status]
        if ctype:
            sql, args = sql + " AND c.campaign_type=?", args + [ctype]
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY c.id DESC LIMIT 300", args).fetchall()]
        for r in rows:
            r["title"] = L(r, "title", lang)
        return rows
    finally:
        conn.close()


def campaign_detail(cid, lang="en"):
    conn = get_db()
    try:
        c = _campaign(conn, cid)
        if not c:
            return None
        aud = parse_audience(c["audience_json"])
        c["aud"] = aud
        c["aud_label"] = audience_label(conn, aud, lang)
        c["title"], c["body"] = L(c, "title", lang), L(c, "body", lang)
        st = {"audience": c["audience_count"] or 0}
        r = conn.execute("SELECT COUNT(*) AS n, SUM(CASE WHEN read_at IS NOT NULL THEN 1 ELSE 0 END) AS rd, "
                         "SUM(CASE WHEN user_id IS NOT NULL THEN 1 ELSE 0 END) AS reach, "
                         "SUM(CASE WHEN rsvp='yes' THEN 1 ELSE 0 END) AS yes, "
                         "SUM(CASE WHEN rsvp='no' THEN 1 ELSE 0 END) AS no, "
                         "SUM(CASE WHEN rsvp='maybe' THEN 1 ELSE 0 END) AS maybe, "
                         "SUM(CASE WHEN ack_at IS NOT NULL THEN 1 ELSE 0 END) AS acked "
                         "FROM hrm_campaign_audience WHERE campaign_id=?", (cid,)).fetchone()
        st.update({k: int(r[k] or 0) for k in ("rd", "reach", "yes", "no", "maybe", "acked")})
        st["ack_pct"] = round(100 * st["acked"] / st["audience"]) if st["audience"] else 0
        st["pct"] = round(100 * st["rd"] / st["reach"]) if st["reach"] else 0
        c["stats"] = st
        c["nominee"] = _emp_name(conn, c["nominee_employee_id"], lang)
        a = conn.execute("SELECT full_name, username FROM users WHERE id=?", (c["created_by"],)).fetchone()
        c["author"] = (a["full_name"] or a["username"]) if a else "—"
        return c
    finally:
        conn.close()


def _emp_name(conn, emp_id, lang):
    if not emp_id:
        return None
    e = core.get_employee(conn, emp_id, lang)
    return {"name": e["display_name"], "code": e["employee_code"], "dept": e["dept"]} if e else None


def feed(user, lang="en", limit=60):
    """Published campaigns whose snapshot includes me (my verified employee record), pinned first."""
    conn = get_db()
    try:
        me, args = _reader(conn, user)
        rows = [dict(r) for r in conn.execute(
            "SELECT c.*, a.read_at, a.rsvp, a.ack_at FROM hrm_campaign_audience a JOIN hrm_campaigns c ON "
            f"c.id=a.campaign_id WHERE {me} AND c.status='published' ORDER BY c.pinned DESC, c.published_at DESC, "
            f"c.id DESC LIMIT {int(limit)}", args).fetchall()]
        for r in rows:
            r["title"], r["body"] = L(r, "title", lang), L(r, "body", lang)
        return rows
    finally:
        conn.close()


def news_item(user, cid, lang="en"):
    """One published item for a member of its audience (else None); the first open is the read receipt."""
    conn = get_db()
    try:
        me, args = _reader(conn, user)
        a = conn.execute("SELECT a.id, a.read_at, a.rsvp, a.ack_at FROM hrm_campaign_audience a JOIN hrm_campaigns c "
                         f"ON c.id=a.campaign_id WHERE a.campaign_id=? AND {me} AND c.status='published'",
                         [cid] + args).fetchone()
        if not a:
            return None
        if not a["read_at"]:
            conn.execute("UPDATE hrm_campaign_audience SET read_at=? WHERE id=? AND read_at IS NULL", (utcnow(), a["id"]))
            conn.commit()
        c = _campaign(conn, cid)
        c["title"], c["body"], c["rsvp"], c["ack_at"] = L(c, "title", lang), L(c, "body", lang), a["rsvp"], a["ack_at"]
        c["nominee"] = _emp_name(conn, c["nominee_employee_id"], lang)
        return c
    finally:
        conn.close()


def rsvp(user, cid, answer):
    def go(conn):
        if answer not in RSVPS:
            raise Err("hrm.eng.err.rsvp")
        c = _campaign(conn, cid)
        if not c or c["status"] != "published" or c["campaign_type"] != "event":
            raise Err("hrm.eng.err.rsvp")
        if c["event_date"] and c["event_date"] < today().isoformat():
            raise Err("hrm.eng.err.event_past")
        me, args = _reader(conn, user, "hrm_campaign_audience")
        if not (conn.execute("UPDATE hrm_campaign_audience SET rsvp=?, rsvp_at=?, read_at=COALESCE(read_at, ?), "
                             f"user_id=? WHERE campaign_id=? AND {me}",
                             [answer, utcnow(), utcnow(), user["id"], cid] + args).rowcount or 0):
            raise Err("hrm.eng.err.not_found")
        return cid
    return _run(go)


def campaign_ack(user, cid):
    """'I have read and understood' on a published campaign that asks for it (once)."""
    def go(conn):
        c = _campaign(conn, cid)
        if not c or c["status"] != "published" or not c.get("requires_ack"):
            raise Err("hrm.eng.err.not_found")
        me, args = _reader(conn, user, "hrm_campaign_audience")
        if not conn.execute(f"SELECT id FROM hrm_campaign_audience WHERE campaign_id=? AND {me}",
                            [cid] + args).fetchone():
            raise Err("hrm.eng.err.not_found")
        if not (conn.execute("UPDATE hrm_campaign_audience SET ack_at=?, read_at=COALESCE(read_at, ?), user_id=? "
                             f"WHERE campaign_id=? AND {me} AND ack_at IS NULL",
                             [utcnow(), utcnow(), user["id"], cid] + args).rowcount or 0):
            raise Err("hrm.eng.err.already")
        core.audit(conn, user, "hrm_eng_campaign_ack", c["ref"] or f"campaign {cid}")
        return cid
    return _run(go)


# ---- recognition nominations (HR package POST /campaigns/recognition): a manager proposes,
# HR turns it into a recognition campaign (which then goes through p9_campaign) or declines it.
def nominate(user, form):
    def go(conn):
        emp, reason = _int(form.get("nominee_employee_id")), _txt(form.get("reason"), 1000)
        if not emp or not reason:
            raise Err("hrm.eng.err.nomination")
        me = my_employee(conn, user)
        if emp == me:
            raise Err("hrm.eng.err.self_nominate")
        sql, args = "SELECT e.id FROM prob_employees e WHERE e.id=? AND " + _ACTIVE, [emp]
        hr = can(user, EM)
        if not hr:                            # a line manager nominates their own team only
            sql, args = sql + " AND e.manager_employee_id=?", args + [me or -1]
        if not conn.execute(sql, args).fetchone():
            raise Err("hrm.eng.err.not_found" if hr else "hrm.eng.err.forbidden")
        nid = conn.execute("INSERT INTO hrm_recognition_nominations (nominee_employee_id, reason, status, nominated_by, "
                           "created_at) VALUES (?,?,?,?,?)", (emp, reason, "pending", user["id"], utcnow())).lastrowid
        core.bell(conn, tx("hrm.eng.bell.nom_title"), tx("hrm.eng.bell.nom_msg", name=_emp_name(conn, emp, "en")["name"]),
                  "/hr/campaigns#nominations", ext_key=f"hrm:eng:nom:{nid}")      # no target: the HR owners
        core.audit(conn, user, "hrm_eng_nominate", f"nomination {nid}")
        return nid
    return _run(go)


def may_nominate(user):
    return can(user, EM) or core.has_team(user)


def nomination_options(user, lang="en"):
    """Who this user may nominate: HR anyone active, a line manager their own team."""
    conn = get_db()
    try:
        sql, args = "SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE " + _ACTIVE, []
        if not can(user, EM):
            sql, args = sql + " AND e.manager_employee_id=?", [my_employee(conn, user) or -1]
        out = []
        for r in conn.execute(sql + " ORDER BY e.employee_name LIMIT 20000", args).fetchall():
            d = dict(r)
            d["name"] = d["name_ar"] if lang == "ar" and d.get("name_ar") else d["employee_name"]
            out.append(d)
        return out
    finally:
        conn.close()


def list_nominations(user, status=None, lang="en"):
    """HR (view): every nomination; anyone else: the ones they made."""
    conn = get_db()
    try:
        sql, args = ("SELECT n.*, u.full_name AS by_name, u.username AS by_user FROM hrm_recognition_nominations n "
                     "LEFT JOIN users u ON u.id=n.nominated_by WHERE 1=1"), []
        if not can(user, EV):
            sql, args = sql + " AND n.nominated_by=?", [user["id"]]
        if status:
            sql, args = sql + " AND n.status=?", args + [status]
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY n.id DESC LIMIT 200", args).fetchall()]
        for r in rows:
            r["nominee"] = _emp_name(conn, r["nominee_employee_id"], lang)
        return rows
    finally:
        conn.close()


def nomination(nid, lang="en"):
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_recognition_nominations WHERE id=?", (nid,)).fetchone()
        if not r:
            return None
        r = dict(r)
        r["nominee"] = _emp_name(conn, r["nominee_employee_id"], lang)
        return r
    finally:
        conn.close()


def _nomination_decided(conn, n, key):
    u = _users(conn, [n["nominated_by"]]).get(n["nominated_by"])
    if u:
        lg = lang_of(u)
        _bell(conn, u["username"], f"hrm.eng.bell.nom_{key}_title", f"hrm.eng.bell.nom_{key}_msg", "/hr/recognition",
              f"hrm:eng:nom:{n['id']}:{key}", lg,
              name=(_emp_name(conn, n["nominee_employee_id"], lg) or {}).get("name", ""))


def _nomination_accept(conn, nid, cid, user):
    if not (conn.execute("UPDATE hrm_recognition_nominations SET status='accepted', campaign_id=?, decided_by=?, "
                         "decided_at=? WHERE id=? AND status='pending'", (cid, user["id"], utcnow(), nid)).rowcount or 0):
        raise Err("hrm.eng.err.not_pending")
    n = dict(conn.execute("SELECT * FROM hrm_recognition_nominations WHERE id=?", (nid,)).fetchone())
    conn.execute("UPDATE hrm_campaigns SET nominee_employee_id=? WHERE id=?", (n["nominee_employee_id"], cid))
    _nomination_decided(conn, n, "accepted")


def nomination_decline(nid, reason, user):
    def go(conn):
        need(user, EM)
        if not (conn.execute("UPDATE hrm_recognition_nominations SET status='declined', decline_reason=?, decided_by=?, "
                             "decided_at=? WHERE id=? AND status='pending'",
                             (_txt(reason, 500) or None, user["id"], utcnow(), nid)).rowcount or 0):
            raise Err("hrm.eng.err.not_pending")
        _nomination_decided(conn, dict(conn.execute("SELECT * FROM hrm_recognition_nominations WHERE id=?",
                                                    (nid,)).fetchone()), "declined")
        core.audit(conn, user, "hrm_eng_nomination_decline", f"nomination {nid}")
        return nid
    return _run(go)


def publish_due():
    """Scheduler: scheduled campaigns whose time has come."""
    conn = get_db()
    n = 0
    try:
        for r in conn.execute("SELECT * FROM hrm_campaigns WHERE status='scheduled' AND scheduled_for<=?",
                              (utcnow(),)).fetchall():
            _publish_campaign(conn, dict(r))
            n += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return n


# ---- policies ---------------------------------------------------------------------------------
def _policy(conn, pid):
    r = conn.execute("SELECT * FROM hrm_policies WHERE id=?", (pid,)).fetchone()
    return dict(r) if r else None


_V_COLS = ", ".join("v." + c for c in (
    "id", "policy_id", "version", "summary_en", "summary_ar", "summary_tr", "body_en", "body_ar", "body_tr",
    "change_note", "effective_date", "requires_ack", "ack_due_days", "audience_json", "status", "file_name",
    "content_type", "file_size", "reject_reason", "wf_instance_id", "audience_count", "created_by", "created_at",
    "updated_at", "submitted_at", "published_at", "published_by", "retired_at"))


def _version(conn, vid):
    """One version WITHOUT its PDF (content_b64 can be ~7 MB; version_file reads it on its own)."""
    r = conn.execute(f"SELECT {_V_COLS}, CASE WHEN v.content_b64 IS NULL THEN 0 ELSE 1 END AS has_blob, p.code, "
                     "p.title_en, p.title_ar, p.title_tr, p.category, p.status AS policy_status "
                     "FROM hrm_policy_versions v JOIN hrm_policies p ON p.id=v.policy_id WHERE v.id=?",
                     (vid,)).fetchone()
    return dict(r) if r else None


def policy_save(form, user, pid=None):
    def go(conn):
        need(user, EM)
        code = _txt(form.get("code"), 30).upper().replace(" ", "-")
        if not code or not _txt(form.get("title_en"), 200):
            raise Err("hrm.eng.err.code_title")
        dup = conn.execute("SELECT id FROM hrm_policies WHERE UPPER(code)=?", (code,)).fetchone()
        if dup and dup["id"] != pid:
            raise Err("hrm.eng.err.duplicate")
        vals = {"code": code, "category": _txt(form.get("category"), 60) or None}
        for lg in LANGS:
            vals[f"title_{lg}"] = _txt(form.get(f"title_{lg}"), 200) or None
        now = utcnow()
        if pid:
            p = _policy(conn, pid)
            if not p or p["status"] != "active":
                raise Err("hrm.eng.err.not_found")
            conn.execute(f"UPDATE hrm_policies SET {', '.join(k + '=?' for k in vals)}, updated_at=? WHERE id=?",
                         list(vals.values()) + [now, pid])
            core.audit(conn, user, "hrm_eng_policy_update", code)
            return pid
        cols = list(vals) + ["owner_user_id", "status", "created_by", "created_at", "updated_at"]
        new = conn.execute(f"INSERT INTO hrm_policies ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                           list(vals.values()) + [user["id"], "active", user["id"], now, now]).lastrowid
        conn.execute("INSERT INTO hrm_policy_versions (policy_id, version, status, requires_ack, ack_due_days, "
                     "audience_json, effective_date, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (new, 1, "draft", 1, 14, json.dumps({"scope": "all", "ids": []}), today().isoformat(),
                      user["id"], now, now))
        core.audit(conn, user, "hrm_eng_policy_create", code)
        return new
    return _run(go)


def version_new(pid, user):
    """A new draft version, prefilled from the latest one."""
    def go(conn):
        need(user, EM)
        p = _policy(conn, pid)
        if not p or p["status"] != "active":
            raise Err("hrm.eng.err.not_found")
        if conn.execute("SELECT id FROM hrm_policy_versions WHERE policy_id=? AND status IN ('draft','pending_approval')",
                        (pid,)).fetchone():
            raise Err("hrm.eng.err.open_draft")
        last = conn.execute("SELECT * FROM hrm_policy_versions WHERE policy_id=? ORDER BY version DESC",
                            (pid,)).fetchone()
        last = dict(last) if last else {}
        now = utcnow()
        keep = ["summary_en", "summary_ar", "summary_tr", "body_en", "body_ar", "body_tr", "requires_ack",
                "ack_due_days", "audience_json", "file_name", "content_type", "file_size", "content_b64"]
        vals = {k: last.get(k) for k in keep}
        vals.update(policy_id=pid, version=(last.get("version") or 0) + 1, status="draft",
                    effective_date=today().isoformat(), created_by=user["id"], created_at=now, updated_at=now)
        vid = conn.execute(f"INSERT INTO hrm_policy_versions ({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                           list(vals.values())).lastrowid
        core.audit(conn, user, "hrm_eng_policy_version_new", f"{p['code']} v{vals['version']}")
        return vid
    return _run(go)


def version_save(vid, form, upload, user):
    def go(conn):
        need(user, EM)
        v = _version(conn, vid)
        if not v:
            raise Err("hrm.eng.err.not_found")
        if v["status"] != "draft":
            raise Err("hrm.eng.err.not_draft")
        vals = {}
        for lg in LANGS:
            vals[f"summary_{lg}"] = _txt(form.get(f"summary_{lg}"), 1000) or None
            vals[f"body_{lg}"] = _txt(form.get(f"body_{lg}"), 30000) or None
        vals["change_note"] = _txt(form.get("change_note"), 500) or None
        vals["effective_date"] = _date(form.get("effective_date"), required=True)
        vals["requires_ack"] = 1 if form.get("requires_ack") else 0
        d = _int(form.get("ack_due_days"))
        if vals["requires_ack"] and (d is None or not 1 <= d <= 180):
            raise Err("hrm.eng.err.due_days")
        vals["ack_due_days"] = d if d is not None else 14
        vals["audience_json"] = json.dumps(audience_from_form(form, conn))
        if form.get("remove_file"):
            vals.update(file_name=None, content_type=None, file_size=None, content_b64=None)
        if upload is not None and getattr(upload, "filename", ""):
            raw = upload.read(FILE_MAX + 1)
            if len(raw) > FILE_MAX:
                raise Err("hrm.eng.err.file_big")
            if (upload.mimetype or "").lower() not in FILE_MIME or not raw.startswith(b"%PDF"):
                raise Err("hrm.eng.err.file_type")
            vals.update(file_name=_txt(upload.filename, 120), content_type="application/pdf", file_size=len(raw),
                        content_b64=base64.b64encode(raw).decode())
        conn.execute(f"UPDATE hrm_policy_versions SET {', '.join(k + '=?' for k in vals)}, updated_at=? WHERE id=?",
                     list(vals.values()) + [utcnow(), vid])
        core.audit(conn, user, "hrm_eng_policy_version_save", f"{v['code']} v{v['version']}")
        return vid
    return _run(go)


def version_submit(vid, user):
    def claim(conn):
        need(user, EM)
        v = _version(conn, vid)
        if not v:
            raise Err("hrm.eng.err.not_found")
        if v["policy_status"] != "active":
            raise Err("hrm.eng.err.not_found")
        if not (v["body_en"] or v["summary_en"] or v["has_blob"]):
            raise Err("hrm.eng.err.no_content")
        if not (conn.execute("UPDATE hrm_policy_versions SET status='pending_approval', submitted_at=?, "
                             "reject_reason=NULL, updated_at=? WHERE id=? AND status='draft'",
                             (utcnow(), utcnow(), vid)).rowcount or 0):
            raise Err("hrm.eng.err.not_draft")
        return v
    ok, v = _run(claim)
    if not ok:
        return ok, v
    try:
        st = wf.start("p9_policy", "policy_version", vid, user, {"title": v["title_en"], "code": v["code"],
                                                                 "version": v["version"]})
    except Exception:
        _run(lambda conn: conn.execute("UPDATE hrm_policy_versions SET status='draft' WHERE id=?", (vid,)))
        raise
    _run(lambda conn: conn.execute("UPDATE hrm_policy_versions SET wf_instance_id=? WHERE id=?", (st["id"], vid)))
    return True, vid


def version_withdraw(vid, user):
    conn = get_db()
    try:
        v = _version(conn, vid)
    finally:
        conn.close()
    if not v or v["status"] != "pending_approval" or not v["wf_instance_id"]:
        return False, "hrm.eng.err.not_pending"
    res = wf.cancel(v["wf_instance_id"], user, "withdrawn")
    return (True, vid) if res["ok"] else (False, "hrm.eng.err.not_author")


def _publish_version(conn, v, actor_id):
    if not (conn.execute("UPDATE hrm_policy_versions SET status='published', published_at=?, published_by=?, "
                         "updated_at=? WHERE id=? AND status='pending_approval'",
                         (utcnow(), actor_id, utcnow(), v["id"])).rowcount or 0):
        return 0
    conn.execute("UPDATE hrm_policy_versions SET status='superseded', updated_at=? WHERE policy_id=? AND id<>? "
                 "AND status='published'", (utcnow(), v["policy_id"], v["id"]))
    m = members(conn, parse_audience(v["audience_json"]))
    start = max(v["effective_date"] or today().isoformat(), today().isoformat())
    due = (date.fromisoformat(start) + timedelta(days=int(v["ack_due_days"] or 14))).isoformat() \
        if v["requires_ack"] else None
    for x in m:
        conn.execute("INSERT OR IGNORE INTO hrm_policy_acks (version_id, employee_id, user_id, due_date) "
                     "VALUES (?,?,?,?)", (v["id"], x["employee_id"], x["user_id"], due))
    conn.execute("UPDATE hrm_policy_versions SET audience_count=? WHERE id=?", (len(m), v["id"]))
    vid = v["id"]
    mails = _ring_policy(conn, v, _users(conn, [x["user_id"] for x in m]).values(), due)
    _mail_later(mails, lambda: _version_status(vid) == "published")     # the HR package e-mails the request too
    return len(m)


def _ring_policy(conn, v, people, due):
    """Bell each person about a published version; returns their e-mails [(to, subject, body)]."""
    key = "ack" if v["requires_ack"] else "new"
    link = f"/hr/policies/{v['id']}"
    mails = []
    for u in people:
        lg = lang_of(u)
        kw = {"title": L(v, "title", lg), "due": due or ""}
        _bell(conn, u["username"], f"hrm.eng.bell.pol_{key}_title", f"hrm.eng.bell.pol_{key}_msg", link,
              f"hrm:eng:pol:{v['id']}:{u['username']}", lg, **kw)
        if u.get("email"):
            mails.append((u["email"], tx(f"hrm.eng.bell.pol_{key}_title", lg, **kw),
                          tx(f"hrm.eng.bell.pol_{key}_msg", lg, **kw) + "\n\n" + _public_link(link)))
    return mails


def _version_status(vid):
    conn = get_db()
    try:
        r = conn.execute("SELECT status FROM hrm_policy_versions WHERE id=?", (vid,)).fetchone()
        return r["status"] if r else None
    finally:
        conn.close()


def _public_link(path):
    import os
    base = (os.environ.get("TC_PUBLIC_URL") or "").rstrip("/")
    return base + path


def _mail_later(mails, ready=None):
    """[(to, subject, body)] on a background thread, one message per person, once ready() is true
    (i.e. the caller's transaction committed; gives up after ~15 s). Best effort; never raises."""
    if not mails:
        return

    def go():
        try:
            for _ in range(15):
                if ready is None or ready():
                    break
                time.sleep(1)
            else:
                return
            from app.services.alerts import send_email_to
            for to, subject, body in mails:
                send_email_to([to], subject, body)
        except Exception:
            log.warning("engage email failed", exc_info=True)
    threading.Thread(target=go, daemon=True).start()


def _policy_closed(conn, inst, status, outcome):
    v = _version(conn, inst["subject_id"])
    if not v or v["status"] != "pending_approval":
        return
    if status == "completed":
        _publish_version(conn, v, _last_task(conn, inst["id"], "done").get("acted_by"))
    else:
        reason = _last_task(conn, inst["id"], "rejected").get("reason") if status == "rejected" else None
        conn.execute("UPDATE hrm_policy_versions SET status='draft', reject_reason=?, updated_at=? WHERE id=?",
                     (reason, utcnow(), v["id"]))


def version_retire(vid, user):
    def go(conn):
        need(user, EM)
        v = _version(conn, vid)
        if not v or v["status"] != "published":
            raise Err("hrm.eng.err.not_published")
        conn.execute("UPDATE hrm_policy_versions SET status='retired', retired_at=?, updated_at=? WHERE id=?",
                     (utcnow(), utcnow(), vid))
        core.audit(conn, user, "hrm_eng_policy_version_retire", f"{v['code']} v{v['version']}")
        return vid
    return _run(go)


def policy_retire(pid, user):
    def go(conn):
        need(user, EM)
        p = _policy(conn, pid)
        if not p or p["status"] != "active":
            raise Err("hrm.eng.err.not_found")
        if conn.execute("SELECT id FROM hrm_policy_versions WHERE policy_id=? AND status='pending_approval'",
                        (pid,)).fetchone():
            raise Err("hrm.eng.err.pending_first")
        now = utcnow()
        conn.execute("UPDATE hrm_policies SET status='retired', retired_at=?, updated_at=? WHERE id=?", (now, now, pid))
        conn.execute("UPDATE hrm_policy_versions SET status='retired', retired_at=?, updated_at=? WHERE policy_id=? "
                     "AND status='published'", (now, now, pid))
        conn.execute("DELETE FROM hrm_policy_versions WHERE policy_id=? AND status='draft'", (pid,))
        core.audit(conn, user, "hrm_eng_policy_retire", p["code"])
        return pid
    return _run(go)


def list_policies(lang="en", status=None):
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT p.*, (SELECT MAX(version) FROM hrm_policy_versions v WHERE v.policy_id=p.id) AS last_version "
            "FROM hrm_policies p" + (" WHERE p.status=?" if status else "") + " ORDER BY p.status, p.code",
            (status,) if status else ()).fetchall()]
        for p in rows:
            p["title"] = L(p, "title", lang)
            cur = conn.execute("SELECT id, version, status, requires_ack, effective_date FROM hrm_policy_versions "
                               "WHERE policy_id=? AND status IN ('published','pending_approval','draft') "
                               "ORDER BY CASE status WHEN 'published' THEN 0 ELSE 1 END, version DESC",
                               (p["id"],)).fetchall()
            p["versions_live"] = [dict(x) for x in cur]
            pub = next((x for x in p["versions_live"] if x["status"] == "published"), None)
            p["published"] = pub
            p["compliance"] = _compliance_counts(conn, pub["id"]) if pub and pub["requires_ack"] else None
        return rows
    finally:
        conn.close()


def _compliance_counts(conn, vid):
    t = today().isoformat()
    r = conn.execute("SELECT COUNT(*) AS n, SUM(CASE WHEN acknowledged_at IS NOT NULL THEN 1 ELSE 0 END) AS acked, "
                     "SUM(CASE WHEN acknowledged_at IS NULL AND due_date<? THEN 1 ELSE 0 END) AS overdue, "
                     "SUM(CASE WHEN user_id IS NULL AND acknowledged_at IS NULL THEN 1 ELSE 0 END) AS no_account "
                     "FROM hrm_policy_acks WHERE version_id=?", (t, vid)).fetchone()
    n, acked = int(r["n"] or 0), int(r["acked"] or 0)
    return {"n": n, "acked": acked, "overdue": int(r["overdue"] or 0), "no_account": int(r["no_account"] or 0),
            "pct": round(100 * acked / n) if n else 0}


def policy_detail(pid, lang="en"):
    conn = get_db()
    try:
        p = _policy(conn, pid)
        if not p:
            return None
        p["title"] = L(p, "title", lang)
        vs = [dict(r) for r in conn.execute("SELECT id, version, status, effective_date, requires_ack, ack_due_days, "
                                            "published_at, retired_at, change_note, reject_reason, file_name, "
                                            "audience_count, created_at FROM hrm_policy_versions WHERE policy_id=? "
                                            "ORDER BY version DESC", (pid,)).fetchall()]
        for v in vs:
            v["compliance"] = _compliance_counts(conn, v["id"]) if v["status"] in ("published", "superseded",
                                                                                   "retired") else None
        p["versions"] = vs
        return p
    finally:
        conn.close()


def version_detail(vid, lang="en"):
    conn = get_db()
    try:
        v = _version(conn, vid)
        if not v:
            return None
        v["aud"] = parse_audience(v["audience_json"])
        v["aud_label"] = audience_label(conn, v["aud"], lang)
        v["title"], v["summary"], v["body"] = L(v, "title", lang), L(v, "summary", lang), L(v, "body", lang)
        v["has_file"] = bool(v.pop("has_blob", 0))
        if v["status"] in ("published", "superseded", "retired"):
            v["compliance"] = _compliance_counts(conn, vid)
        return v
    finally:
        conn.close()


def ack_rows(vid, lang="en", which="all"):
    """Per-employee acknowledgement status of one version (HR view)."""
    conn = get_db()
    try:
        sql = ("SELECT a.*, e.employee_code, e.employee_name, e.name_ar, d.name_en AS d_en, d.name_ar AS d_ar, "
               "d.name_tr AS d_tr FROM hrm_policy_acks a JOIN prob_employees e ON e.id=a.employee_id "
               "LEFT JOIN hrm_departments d ON d.id=e.dept_id WHERE a.version_id=?")
        t = today().isoformat()
        if which == "pending":
            sql += " AND a.acknowledged_at IS NULL"
        args = [vid]
        if which == "overdue":
            sql += " AND a.acknowledged_at IS NULL AND a.due_date<?"
            args.append(t)
        elif which == "done":
            sql += " AND a.acknowledged_at IS NOT NULL"
        out = []
        for r in conn.execute(sql + " ORDER BY CASE WHEN a.acknowledged_at IS NULL THEN 0 ELSE 1 END, e.employee_name",
                              args).fetchall():
            d = dict(r)
            d["name"] = d["name_ar"] if lang == "ar" and d.get("name_ar") else d["employee_name"]
            d["dept"] = L(d, "d", lang)
            d["overdue"] = not d["acknowledged_at"] and bool(d["due_date"]) and d["due_date"] < t
            out.append(d)
        return out
    finally:
        conn.close()


def version_file(user, vid):
    """(name, bytes) for HR (view) or a member of the version's audience; else None."""
    conn = get_db()
    try:
        r = conn.execute("SELECT file_name, content_b64, status FROM hrm_policy_versions WHERE id=? AND "
                         "content_b64 IS NOT NULL", (vid,)).fetchone()
        if not r:
            return None
        if not can(user, EV):
            me, args = _reader(conn, user)
            if r["status"] not in ("published", "superseded") or not conn.execute(
                    f"SELECT 1 FROM hrm_policy_acks a WHERE a.version_id=? AND {me}", [vid] + args).fetchone():
                return None
        return r["file_name"] or "policy.pdf", base64.b64decode(r["content_b64"])
    finally:
        conn.close()


def my_policies(user, lang="en"):
    """{'pending': [...], 'library': [...]} — the current published version of every policy I was given."""
    conn = get_db()
    try:
        me, args = _reader(conn, user)
        rows = [dict(r) for r in conn.execute(
            "SELECT v.id, v.version, v.effective_date, v.requires_ack, v.summary_en, v.summary_ar, v.summary_tr, "
            "p.code, p.category, p.title_en, p.title_ar, p.title_tr, a.due_date, a.acknowledged_at "
            "FROM hrm_policy_acks a JOIN hrm_policy_versions v ON v.id=a.version_id JOIN hrm_policies p "
            f"ON p.id=v.policy_id WHERE {me} AND v.status='published' AND p.status='active' "
            "ORDER BY p.code", args).fetchall()]
        t = today().isoformat()
        for r in rows:
            r["title"], r["summary"] = L(r, "title", lang), L(r, "summary", lang)
            r["overdue"] = bool(r["requires_ack"] and not r["acknowledged_at"] and r["due_date"] and r["due_date"] < t)
        pending = [r for r in rows if r["requires_ack"] and not r["acknowledged_at"]]
        pending.sort(key=lambda r: r["due_date"] or "9999")
        return {"pending": pending, "library": rows}
    finally:
        conn.close()


def policy_for_employee(user, vid, lang="en"):
    conn = get_db()
    try:
        me, args = _reader(conn, user)
        a = conn.execute(f"SELECT a.due_date, a.acknowledged_at, a.channel FROM hrm_policy_acks a WHERE a.version_id=? "
                         f"AND {me}", [vid] + args).fetchone()
        v = _version(conn, vid) if a else None
        if not v or v["status"] not in ("published", "superseded"):
            return None
        v.update(dict(a))
        v["title"], v["summary"], v["body"] = L(v, "title", lang), L(v, "summary", lang), L(v, "body", lang)
        v["has_file"] = bool(v.pop("has_blob", 0))
        v["current"] = v["status"] == "published" and v["policy_status"] == "active"
        return v
    finally:
        conn.close()


def acknowledge(user, vid, channel="web"):
    """Bound to this version only, and only while it is the current published one."""
    def go(conn):
        v = _version(conn, vid)
        if not v or v["status"] != "published" or v["policy_status"] != "active" or not v["requires_ack"]:
            raise Err("hrm.eng.err.not_found")
        me, args = _reader(conn, user, "hrm_policy_acks")
        if not conn.execute(f"SELECT id FROM hrm_policy_acks WHERE version_id=? AND {me}", [vid] + args).fetchone():
            raise Err("hrm.eng.err.not_found")
        if not (conn.execute(f"UPDATE hrm_policy_acks SET acknowledged_at=?, channel=?, user_id=? WHERE version_id=? "
                             f"AND {me} AND acknowledged_at IS NULL",
                             [utcnow(), "easy" if channel == "easy" else "web", user["id"], vid] + args).rowcount or 0):
            raise Err("hrm.eng.err.already")
        core.audit(conn, user, "hrm_eng_policy_ack", f"{v['code']} v{v['version']}")
        return vid
    return _run(go)


def acknowledge_paper(vid, ack_ids, user):
    """HR records the signed paper acknowledgements of one or many people (no account / no phone): one audit
    line each. A line signed in the meantime is left as it is; nothing left to record = refused."""
    def go(conn):
        need(user, EM)
        v = _version(conn, vid)
        if not v or v["status"] != "published" or not v["requires_ack"]:
            raise Err("hrm.eng.err.not_found")
        if not ack_ids:
            raise Err("hrm.eng.err.pick_people")
        want, now, done = sorted(set(ack_ids)), utcnow(), []
        for i in range(0, len(want), 900):                      # under SQLite's bind limit
            part = want[i:i + 900]
            done += [r["id"] for r in conn.execute(
                "UPDATE hrm_policy_acks SET acknowledged_at=?, channel='paper', acked_by=? WHERE version_id=? AND "
                f"acknowledged_at IS NULL AND id IN ({','.join('?' * len(part))}) RETURNING id",
                [now, user["id"], vid] + part).fetchall()]
        if not done:
            raise Err("hrm.eng.err.already")
        bulk_insert(conn, "audit_logs", ("username", "action", "detail", "ip", "created_at"),
                    [(user["username"], "hrm_eng_policy_ack_paper", f"{v['code']} v{v['version']} ack {a}", "", now)
                     for a in sorted(done)])
        return vid
    return _run(go)


def exit_policy_acks(conn, emp_id, lwd, user, reason):
    """A leaver no longer owes an acknowledgement (called by exit/people_close, the caller commits): the
    unsigned lines of published policies go, a signed one stays as the record. -> what was closed."""
    vids = [r["version_id"] for r in conn.execute(
        "SELECT a.version_id FROM hrm_policy_acks a JOIN hrm_policy_versions v ON v.id=a.version_id WHERE "
        "a.employee_id=? AND a.acknowledged_at IS NULL AND v.status='published' ORDER BY a.version_id",
        (emp_id,)).fetchall()]
    for vid in vids:
        conn.execute("DELETE FROM hrm_policy_acks WHERE version_id=? AND employee_id=? AND acknowledged_at IS NULL",
                     (vid, emp_id))
        conn.execute("UPDATE hrm_policy_versions SET audience_count=audience_count-1 WHERE id=? AND audience_count>0",
                     (vid,))
    return [f"policy version {vid}: unsigned -> removed from the list" for vid in vids]


_REFRESHED_ON = [None]       # Cairo date of the last refresh_audiences run in this process


def refresh_audiences():
    """Daily: a published policy version (and a pinned news item) also reaches people who joined
    its audience after it went out (due date counted from today), and the account on every open
    acknowledgement follows the employee's current HR-verified link (for bells / reminders)."""
    t = today()
    conn = get_db()
    added = 0
    try:
        cur = ("(SELECT u.id FROM prob_employees e JOIN users u ON u.id=e.user_id AND u.is_active=1 AND "
               "u.hrm_link_verified=1 WHERE e.id=hrm_policy_acks.employee_id)")
        conn.execute(f"UPDATE hrm_policy_acks SET user_id={cur} WHERE acknowledged_at IS NULL AND employee_id IS NOT NULL "
                     f"AND COALESCE(user_id, 0) <> COALESCE({cur}, 0) AND version_id IN "
                     "(SELECT id FROM hrm_policy_versions WHERE status='published')")
        for r in conn.execute("SELECT v.id FROM hrm_policy_versions v JOIN hrm_policies p ON p.id=v.policy_id "
                              "WHERE v.status='published' AND p.status='active'").fetchall():
            v = _version(conn, r["id"])
            have = {x["employee_id"] for x in conn.execute("SELECT employee_id FROM hrm_policy_acks WHERE version_id=?",
                                                           (v["id"],)).fetchall()}
            new = [x for x in members(conn, parse_audience(v["audience_json"])) if x["employee_id"] not in have]
            if not new:
                continue
            due = (t + timedelta(days=int(v["ack_due_days"] or 14))).isoformat() if v["requires_ack"] else None
            for x in new:
                conn.execute("INSERT OR IGNORE INTO hrm_policy_acks (version_id, employee_id, user_id, due_date) "
                             "VALUES (?,?,?,?)", (v["id"], x["employee_id"], x["user_id"], due))
            conn.execute("UPDATE hrm_policy_versions SET audience_count=COALESCE(audience_count,0)+? WHERE id=?",
                         (len(new), v["id"]))
            _mail_later(_ring_policy(conn, v, _users(conn, [x["user_id"] for x in new]).values(), due))
            added += len(new)
        for r in conn.execute("SELECT * FROM hrm_campaigns WHERE status='published' AND pinned=1").fetchall():
            c = dict(r)
            have = {x["employee_id"] for x in conn.execute("SELECT employee_id FROM hrm_campaign_audience WHERE "
                                                           "campaign_id=?", (c["id"],)).fetchall()}
            new = [x for x in members(conn, parse_audience(c["audience_json"])) if x["employee_id"] not in have]
            for x in new:
                conn.execute("INSERT OR IGNORE INTO hrm_campaign_audience (campaign_id, employee_id, user_id) "
                             "VALUES (?,?,?)", (c["id"], x["employee_id"], x["user_id"]))
            if new:
                conn.execute("UPDATE hrm_campaigns SET audience_count=COALESCE(audience_count,0)+? WHERE id=?",
                             (len(new), c["id"]))
                added += len(new)
        conn.commit()
        _REFRESHED_ON[0] = t
        return added
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def policy_remind(vid, user=None, only_due=False):
    """Bell every member who still has to acknowledge (once per Cairo day). only_due: the sweep's
    window (due within REMIND_BEFORE_DAYS, or overdue). Returns the number rung."""
    conn = get_db()
    t = today()
    try:
        if user is not None and not can(user, EM):
            return 0
        v = _version(conn, vid)
        if not v or v["status"] != "published" or not v["requires_ack"]:
            return 0
        sql = ("SELECT a.id, a.due_date, u.username, u.lang_pref FROM hrm_policy_acks a JOIN users u ON u.id=a.user_id "
               "AND u.is_active=1 WHERE a.version_id=? AND a.acknowledged_at IS NULL AND "
               "(a.last_reminded_on IS NULL OR a.last_reminded_on<?)")
        args = [vid, t.isoformat()]
        if only_due:
            sql += " AND a.due_date<=?"
            args.append((t + timedelta(days=REMIND_BEFORE_DAYS)).isoformat())
        n = 0
        for r in conn.execute(sql, args).fetchall():
            r = dict(r)
            lg = lang_of(r)
            key = "overdue" if r["due_date"] and r["due_date"] < t.isoformat() else "remind"
            if _bell(conn, r["username"], f"hrm.eng.bell.pol_{key}_title", f"hrm.eng.bell.pol_{key}_msg",
                     f"/hr/policies/{vid}", f"hrm:eng:polrem:{r['id']}:{t.isoformat()}", lg,
                     severity="warning" if key == "overdue" else "info", title=L(v, "title", lg),
                     due=r["due_date"] or ""):
                n += 1
            conn.execute("UPDATE hrm_policy_acks SET last_reminded_on=? WHERE id=?", (t.isoformat(), r["id"]))
        if user is not None:
            core.audit(conn, user, "hrm_eng_policy_remind", f"{v['code']} v{v['version']}: {n}")
        conn.commit()
        return n
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---- emergency broadcast ---------------------------------------------------------------------
def _emergency(conn, eid):
    r = conn.execute("SELECT * FROM hrm_emergency WHERE id=?", (eid,)).fetchone()
    return dict(r) if r else None


def emergency_send(form, user):
    """Snapshot + bell (critical) to everyone in scope; 'all' also reaches accounts with no
    employee link. One row per person (rollcall_rows). Email goes out after the commit, on its
    own thread, one message per person."""
    def go(conn):
        need(user, EA)
        title, message = _txt(form.get("title"), 200), _txt(form.get("message"), 2000)
        if not title or not message:
            raise Err("hrm.eng.err.title_body")
        sev = form.get("severity") if form.get("severity") in SEVERITIES else None
        if not sev:
            raise Err("hrm.eng.err.severity")
        aud = audience_from_form(form, conn)
        now = utcnow()
        eid = conn.execute("INSERT INTO hrm_emergency (title, message, severity, audience_json, status, created_by, "
                           "sent_at) VALUES (?,?,?,?,?,?,?)",
                           (title, message, sev, json.dumps(aud), "active", user["id"], now)).lastrowid
        conn.execute("UPDATE hrm_emergency SET ref=? WHERE id=?", (f"EMG-{eid:05d}", eid))
        rows = rollcall_rows(conn, aud)
        for emp_id, uid, unverified in rows:
            conn.execute("INSERT INTO hrm_emergency_acks (emergency_id, employee_id, user_id, status, link_unverified) "
                         "VALUES (?,?,?,?,?)", (eid, emp_id, uid, "pending", unverified))
        conn.execute("UPDATE hrm_emergency SET recipients_count=? WHERE id=?", (len(rows), eid))
        us = _users(conn, [u for _, u, _ in rows])
        for u in us.values():
            _bell(conn, u["username"], "hrm.eng.bell.emg_title", "hrm.eng.bell.emg_msg", "/hr/emergency",
                  f"hrm:eng:emg:{eid}:{u['username']}", lang_of(u), severity="critical" if sev != "info" else "warning",
                  title=title, message=message[:300])
        core.audit(conn, user, "hrm_eng_emergency_send", f"EMG-{eid:05d} {sev} to {len(rows)}")
        return eid, [u for u in us.values() if u.get("email")], title, message
    ok, val = _run(go)
    if not ok:
        return ok, val
    eid, mail_to, title, message = val
    if mail_to:
        threading.Thread(target=_email_all, args=(eid, mail_to, title, message), daemon=True).start()
    return True, eid


def rollcall_rows(conn, aud):
    """[(employee_id, user_id, link_unverified)] — one row per person. An employee whose account is
    linked only by an unverified link (prob_employees.user_id without HR verification, or a
    self-typed users.employee_id) answers on the employee's own row, flagged so the roll-call shows
    the check-in came through an unverified link. 'all' adds every other active account."""
    rows = [[x["employee_id"], x["user_id"], 0] for x in members(conn, aud)]
    taken = {r[1] for r in rows if r[1]}
    open_ = {r[0]: r for r in rows if not r[1]}
    ids = list(open_)
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for m in conn.execute("SELECT e.id AS eid, u.id AS uid FROM prob_employees e JOIN users u ON u.is_active=1 AND "
                              "(u.id=e.user_id OR (COALESCE(u.employee_id,'')<>'' AND u.employee_id=e.employee_code)) "
                              f"WHERE e.id IN ({','.join('?' * len(part))}) ORDER BY u.id", part).fetchall():
            r = open_[m["eid"]]
            if not r[1] and m["uid"] not in taken:
                r[1], r[2] = m["uid"], 1
                taken.add(m["uid"])
    if aud["scope"] == "all":
        rows += [[None, r["id"], 0] for r in conn.execute("SELECT id FROM users WHERE is_active=1 ORDER BY id").fetchall()
                 if r["id"] not in taken]
    return [tuple(r) for r in rows]


def _email_all(eid, people, title, message):
    """Best effort; never raises. One message per person (no address is shown to anyone else)."""
    try:
        from app.services.alerts import send_email_to
        sent = 0
        for u in people:
            lg = lang_of(u)
            if send_email_to([u["email"]], f"{tx('hrm.eng.mail.emg_subject', lg)}: {title}",
                             f"{message}\n\n{tx('hrm.eng.mail.emg_footer', lg)}"):
                sent += 1
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_emergency SET emailed=? WHERE id=?", (sent, eid))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        log.warning("emergency email failed for %s", eid, exc_info=True)


def emergency_respond(user, eid, status, note=None):
    def go(conn):
        if status not in ("safe", "help"):
            raise Err("hrm.eng.err.bad_status")
        e = _emergency(conn, eid)
        if not e or e["status"] != "active":
            raise Err("hrm.eng.err.closed")
        if not (conn.execute("UPDATE hrm_emergency_acks SET status=?, note=?, responded_at=?, marked_by=NULL "
                             "WHERE emergency_id=? AND user_id=?",
                             (status, _txt(note, 500) or None, utcnow(), eid, user["id"])).rowcount or 0):
            raise Err("hrm.eng.err.not_found")
        if status == "help":        # the sender (and their deputies) must hear of it at once
            who = (user.get("full_name") or user.get("username") or "")
            ids = {e["created_by"]} | {r["id"] for r in conn.execute(
                "SELECT id FROM users WHERE is_active=1 AND role IN ('hr_manager','factory_manager')").fetchall()}
            for u in _users(conn, ids).values():
                _bell(conn, u["username"], "hrm.eng.bell.help_title", "hrm.eng.bell.help_msg",
                      f"/hr/emergency-admin/{eid}", f"hrm:eng:help:{eid}:{user['id']}:{u['username']}:{utcnow()}",
                      lang_of(u), severity="critical", who=who, note=_txt(note, 200))
        return eid
    return _run(go)


def emergency_mark(eid, ack_id, status, user):
    """A supervisor checks in someone who has no phone / account (roll-call): HR, or the person
    who runs the evacuation (emergency send / close right)."""
    def go(conn):
        need(user, (EM, EA))
        if status not in ("safe", "help", "pending"):
            raise Err("hrm.eng.err.bad_status")
        e = _emergency(conn, eid)
        if not e or e["status"] != "active":
            raise Err("hrm.eng.err.closed")
        if not (conn.execute("UPDATE hrm_emergency_acks SET status=?, responded_at=?, marked_by=? WHERE id=? "
                             "AND emergency_id=?", (status, utcnow() if status != "pending" else None,
                                                    user["id"] if status != "pending" else None, ack_id,
                                                    eid)).rowcount or 0):
            raise Err("hrm.eng.err.not_found")
        core.audit(conn, user, "hrm_eng_emergency_mark", f"{e['ref']} ack {ack_id} -> {status}")
        return eid
    return _run(go)


def emergency_remind(eid, user):
    """Ring again everyone who has not answered."""
    def go(conn):
        need(user, EA)
        e = _emergency(conn, eid)
        if not e or e["status"] != "active":
            raise Err("hrm.eng.err.closed")
        ids = [r["user_id"] for r in conn.execute("SELECT user_id FROM hrm_emergency_acks WHERE emergency_id=? AND "
                                                  "status='pending' AND user_id IS NOT NULL", (eid,)).fetchall()]
        stamp = utcnow()
        for u in _users(conn, ids).values():
            _bell(conn, u["username"], "hrm.eng.bell.emg_title", "hrm.eng.bell.emg_again", "/hr/emergency",
                  f"hrm:eng:emg:{eid}:{u['username']}:{stamp}", lang_of(u), severity="critical", title=e["title"],
                  message=e["message"][:300])
        core.audit(conn, user, "hrm_eng_emergency_remind", f"{e['ref']}: {len(ids)}")
        return len(ids)
    return _run(go)


def emergency_close(eid, user):
    def go(conn):
        need(user, EA)
        if not (conn.execute("UPDATE hrm_emergency SET status='closed', closed_at=?, closed_by=? WHERE id=? AND "
                             "status='active'", (utcnow(), user["id"], eid)).rowcount or 0):
            raise Err("hrm.eng.err.closed")
        core.audit(conn, user, "hrm_eng_emergency_close", f"emergency {eid}")
        return eid
    return _run(go)


def _emg_counts(conn, eid):
    r = conn.execute("SELECT COUNT(*) AS n, SUM(CASE WHEN status='safe' THEN 1 ELSE 0 END) AS safe, "
                     "SUM(CASE WHEN status='help' THEN 1 ELSE 0 END) AS help, "
                     "SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending, "
                     "SUM(CASE WHEN status='pending' AND user_id IS NULL THEN 1 ELSE 0 END) AS no_account "
                     "FROM hrm_emergency_acks WHERE emergency_id=?", (eid,)).fetchone()
    out = {k: int(r[k] or 0) for k in ("n", "safe", "help", "pending", "no_account")}
    out["pct"] = round(100 * (out["safe"] + out["help"]) / out["n"]) if out["n"] else 0
    return out


def list_emergencies(lang="en"):
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_emergency ORDER BY CASE WHEN status='closed' THEN 1 ELSE 0 END, id DESC "
                                              "LIMIT 200").fetchall()]
        for e in rows:
            e["counts"] = _emg_counts(conn, e["id"])
            e["aud_label"] = audience_label(conn, parse_audience(e["audience_json"]), lang)
        return rows
    finally:
        conn.close()


def emergency_detail(eid, lang="en", which="all", limit=3000):
    """limit=None: every row (the CSV export); otherwise e['truncated'] says rows were cut."""
    conn = get_db()
    try:
        e = _emergency(conn, eid)
        if not e:
            return None
        e["counts"] = _emg_counts(conn, eid)
        e["aud_label"] = audience_label(conn, parse_audience(e["audience_json"]), lang)
        sql = ("SELECT a.*, e.employee_code, e.employee_name, e.name_ar, d.name_en AS d_en, d.name_ar AS d_ar, "
               "d.name_tr AS d_tr, u.full_name AS u_name, u.username FROM hrm_emergency_acks a "
               "LEFT JOIN prob_employees e ON e.id=a.employee_id LEFT JOIN hrm_departments d ON d.id=e.dept_id "
               "LEFT JOIN users u ON u.id=a.user_id WHERE a.emergency_id=?")
        args = [eid]
        if which in ("pending", "safe", "help"):
            sql += " AND a.status=?"
            args.append(which)
        rows = []
        sql += " ORDER BY CASE a.status WHEN 'help' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, COALESCE(e.employee_name, u.full_name, u.username)"
        if limit:
            sql += f" LIMIT {int(limit) + 1}"
        for r in conn.execute(sql, args).fetchall():
            d = dict(r)
            d["name"] = (d["name_ar"] if lang == "ar" and d.get("name_ar") else d["employee_name"]) or d["u_name"] \
                or d["username"]
            d["dept"] = L(d, "d", lang) if d.get("d_en") else ""
            rows.append(d)
        e["truncated"] = bool(limit) and len(rows) > limit
        e["rows"] = rows[:limit] if limit else rows
        return e
    finally:
        conn.close()


def my_emergencies(user):
    """Active broadcasts addressed to me, with my answer."""
    if not user:
        return []
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT e.id, e.ref, e.title, e.message, e.severity, e.sent_at, a.status AS my_status, a.responded_at "
            "FROM hrm_emergency_acks a JOIN hrm_emergency e ON e.id=a.emergency_id WHERE a.user_id=? "
            "AND e.status='active' ORDER BY e.id DESC", (user["id"],)).fetchall()]
    except Exception:
        conn.rollback()
        return []
    finally:
        conn.close()


# ---- celebrations ------------------------------------------------------------------------------
def anniversaries(start=None, n_days=7, lang="en"):
    """Work anniversaries (whole years of service, >= 1) in the next n_days, from hire / joining date."""
    import calendar
    start = start or today()
    window = [start + timedelta(days=i) for i in range(max(1, min(n_days, 31)))]
    conn = get_db()
    try:
        rows = conn.execute(core._EMP_SQL + f"WHERE {_ACTIVE} AND COALESCE(e.hire_date, e.joining_date) IS NOT NULL "
                            "AND COALESCE(e.hire_date, e.joining_date)<>''").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            hd = date.fromisoformat(str(r["hire_date"] or r["joining_date"])[:10])
        except ValueError:
            continue
        for i, d in enumerate(window):
            md = (hd.month, hd.day)
            if md == (2, 29) and not calendar.isleap(d.year):
                md = (2, 28)               # 29 Feb joiners celebrate on 28 Feb in a common year
            if (d.month, d.day) == md and d.year - hd.year >= 1:
                e = core.decorate(r, lang)
                out.append({"id": e["id"], "name": e["display_name"], "dept": e["dept"], "years": d.year - hd.year,
                            "md": d.strftime("%m-%d"), "today": i == 0, "order": i})
                break
    return sorted(out, key=lambda x: (x["order"], x["name"] or ""))


def celebrations(user, n_days=7):
    if not can(user, SELF):
        return {"birthdays": [], "anniversaries": []}
    lg = lang_of(user)
    return {"birthdays": core.birthdays(n_days=n_days, lang=lg), "anniversaries": anniversaries(n_days=n_days, lang=lg)}


def greet_today():
    """Scheduler: one bell per employee per year on their birthday / work anniversary."""
    t = today()
    n = 0
    conn = get_db()
    try:
        for b in core.birthdays(start=t, n_days=1):
            u = core.username_of_employee(conn, b["id"])
            if u and _bell(conn, u, "hrm.eng.bell.bday_title", "hrm.eng.bell.bday_msg", "/hr/me",
                           f"hrm:eng:bday:{b['id']}:{t.year}", _lang_of_username(conn, u)):
                n += 1
        for a in anniversaries(start=t, n_days=1):
            u = core.username_of_employee(conn, a["id"])
            if u and _bell(conn, u, "hrm.eng.bell.anniv_title", "hrm.eng.bell.anniv_msg", "/hr/me",
                           f"hrm:eng:anniv:{a['id']}:{t.year}", _lang_of_username(conn, u), years=a["years"]):
                n += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return n


def _lang_of_username(conn, username):
    r = conn.execute("SELECT lang_pref FROM users WHERE username=?", (username,)).fetchone()
    return lang_of(dict(r)) if r else "en"


# ---- HR notifications inbox (the HR package's /notifications, over the platform bell) ----------
def my_notifications(user, only_unread=False, limit=100):
    from app.services import bell_scope
    conn = get_db()
    try:
        rows = [r for r in bell_scope.bell_rows(conn, user, limit=400) if r.get("module") == "hrm"]
        if only_unread:
            rows = [r for r in rows if not r["is_read"]]
        from app.approvals.notif_text import localise_rows
        return localise_rows(rows[:limit], lang_of(user))
    finally:
        conn.close()


def mark_notifications(user, nid=None):
    """One HR row, or every unread HR row, read for this reader (bell_scope.mark_read rules)."""
    from app.services import bell_scope
    conn = get_db()
    try:
        ids = [nid] if nid else [r["id"] for r in my_notifications(user, only_unread=True, limit=400)]
        for i in ids:
            bell_scope.mark_read(conn, user, i)
        conn.commit()
        return len(ids)
    finally:
        conn.close()


# ---- cross-surface: /my-work, search, widgets, scheduler ------------------------------------
def work_items(user):
    """/my-work rows. Never raises."""
    out = []
    try:
        lg = lang_of(user)
        for e in my_emergencies(user):
            if e["my_status"] == "pending":
                out.append({"kind": "emergency", "title": e["title"], "url": "/hr/emergency", "due": None,
                            "urgent": True})
        pol = my_policies(user, lg)
        for p in pol["pending"][:8]:
            out.append({"kind": "policy", "title": f"{p['code']} · {p['title']}", "url": f"/hr/policies/{p['id']}",
                        "due": p["due_date"], "urgent": p["overdue"]})
        for c in feed(user, lg, limit=200):
            if c.get("requires_ack") and not c["ack_at"]:
                out.append({"kind": "news_ack", "title": c["title"], "url": f"/hr/news/{c['id']}", "due": None,
                            "urgent": False})
        from app.hrm.engage import surveys as SV
        for s in SV.my_surveys(user, lg):
            if not s["responded"]:
                out.append({"kind": "survey", "title": s["title"], "url": f"/hr/surveys/{s['id']}",
                            "due": s["closes_on"], "urgent": False})
        if can(user, EV):
            conn = get_db()
            try:
                for r in conn.execute("SELECT e.id, e.ref, e.title, COUNT(a.id) AS n FROM hrm_emergency e JOIN "
                                      "hrm_emergency_acks a ON a.emergency_id=e.id AND a.status='help' WHERE "
                                      "e.status='active' GROUP BY e.id, e.ref, e.title").fetchall():
                    out.append({"kind": "emergency_help", "title": f"{r['ref']} · {r['title']} ({r['n']})",
                                "url": f"/hr/emergency-admin/{r['id']}", "due": None, "urgent": True})
            finally:
                conn.close()
        if can(user, EM):
            for n in list_nominations(user, "pending", lg)[:8]:
                out.append({"kind": "nomination", "title": (n["nominee"] or {}).get("name", "—"),
                            "url": "/hr/campaigns#nominations", "due": None, "urgent": False})
    except Exception:
        log.warning("engage work_items failed", exc_info=True)
    return out


def search_entities(user, q, lang="en"):
    """Global search rows: HR sees campaigns / policies / surveys / emergencies; an employee
    finds the policies and news addressed to them."""
    s = (q or "").strip().casefold()
    if len(s) < 2:
        return []
    out = []
    conn = get_db()
    try:
        def hit(*parts):
            return s in " ".join(str(p or "") for p in parts).casefold()
        if can(user, EV):
            for r in conn.execute("SELECT * FROM hrm_campaigns ORDER BY id DESC LIMIT 300").fetchall():
                r = dict(r)
                if hit(r["ref"], r["title_en"], r["title_ar"], r["title_tr"]):
                    out.append({"type": "hr_campaign", "name": f"{r['ref']} · {L(r, 'title', lang)}",
                                "sub": "HR campaign", "url": f"/hr/campaigns/{r['id']}"})
            for r in conn.execute("SELECT * FROM hrm_policies ORDER BY code LIMIT 300").fetchall():
                r = dict(r)
                if hit(r["code"], r["title_en"], r["title_ar"], r["title_tr"], r["category"]):
                    out.append({"type": "hr_policy", "name": f"{r['code']} · {L(r, 'title', lang)}",
                                "sub": "HR policy", "url": f"/hr/policies-admin/{r['id']}"})
            for r in conn.execute("SELECT * FROM hrm_surveys ORDER BY id DESC LIMIT 200").fetchall():
                r = dict(r)
                if hit(r["ref"], r["title_en"], r["title_ar"], r["title_tr"]):
                    out.append({"type": "hr_survey", "name": f"{r['ref']} · {L(r, 'title', lang)}",
                                "sub": "HR survey", "url": f"/hr/surveys-admin/{r['id']}"})
            for r in conn.execute("SELECT id, ref, title FROM hrm_emergency ORDER BY id DESC LIMIT 200").fetchall():
                if hit(r["ref"], r["title"]):
                    out.append({"type": "hr_emergency", "name": f"{r['ref']} · {r['title']}",
                                "sub": "Emergency broadcast", "url": f"/hr/emergency-admin/{r['id']}"})
        elif user:
            for p in my_policies(user, lang)["library"]:
                if hit(p["code"], p["title_en"], p["title_ar"], p["title_tr"]):
                    out.append({"type": "hr_policy", "name": f"{p['code']} · {p['title']}", "sub": "Policy",
                                "url": f"/hr/policies/{p['id']}"})
            for c in feed(user, lang, limit=200):
                if hit(c["title_en"], c["title_ar"], c["title_tr"]):
                    out.append({"type": "hr_news", "name": c["title"], "sub": "HR news", "url": f"/hr/news/{c['id']}"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out[:30]


def me_widget(user):
    """What /hr/me and the hub show for lane H: active alerts, counts, celebrations."""
    lg = lang_of(user)
    d = {"emergencies": [e for e in my_emergencies(user)], "news_unread": 0, "pol_pending": 0, "surveys_open": 0}
    try:
        conn = get_db()
        try:
            me, args = _reader(conn, user)
            d["news_unread"] = conn.execute("SELECT COUNT(*) AS n FROM hrm_campaign_audience a JOIN hrm_campaigns c ON "
                                            f"c.id=a.campaign_id WHERE {me} AND a.read_at IS NULL AND "
                                            "c.status='published'", args).fetchone()["n"]
        finally:
            conn.close()
        d["pol_pending"] = len(my_policies(user, lg)["pending"])
        from app.hrm.engage import surveys as SV
        d["surveys_open"] = sum(1 for s in SV.my_surveys(user, lg) if not s["responded"])
    except Exception:
        log.warning("engage me_widget failed", exc_info=True)
    d.update(celebrations(user))
    return d


def daily_sweep():
    """Scheduler pass (every 15 min, idempotent): due campaigns, audience refresh (once a day),
    policy reminders (once a day per person), scheduled surveys opening, surveys past their
    closing date, anonymous answers waiting for a batch, birthday / anniversary greetings."""
    out = {"published": publish_due()}
    if _REFRESHED_ON[0] != today():
        out["joined"] = refresh_audiences()
    conn = get_db()
    try:
        vids = [r["id"] for r in conn.execute("SELECT id FROM hrm_policy_versions WHERE status='published' AND "
                                              "requires_ack=1").fetchall()]
    finally:
        conn.close()
    out["reminded"] = sum(policy_remind(v, None, only_due=True) for v in vids)
    from app.hrm.engage import surveys as SV
    out["surveys_opened"] = SV.launch_due()
    out["surveys_closed"] = SV.close_due()
    out["answers_moved"] = SV.flush_all()
    out["greetings"] = greet_today()
    return out


# workflow wiring: the engine calls these when an approval closes (inside its transaction)
wf.ON_CLOSE["p9_campaign"] = _campaign_closed
wf.ON_CLOSE["p9_policy"] = _policy_closed

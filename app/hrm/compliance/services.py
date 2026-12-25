"""HR lane G — compliance audits on the platform's existing app/compliance records, and the
anonymous ethics channel (HR package `compliance`).

Audits: cmp_audits / cmp_findings are written through app.compliance.services (the compliance
officer's /compliance pages see the same audit); this lane adds the checklist (hrm_cmpl_checklist)
and owned, dated corrective actions per finding (hrm_cmpl_actions).

Ethics: submit() takes no user at all, so nothing identifying can reach the row. The reporter gets a
random case key once; only its SHA-256 is stored. Officers are told about new reports by the daily
sweep (an aggregated, delayed bell), never at the moment of submission."""
import hashlib
import secrets

from app.compliance import services as cmp
from app.compliance.constants import AUDIT_STATUS, FINDING_SEVERITY, FINDING_STATUS, SCHEMES
from app.db import get_db, utcnow
from app.hrm.core import services as S
from app.hrm.payroll import bell as B
from app.security import user_has_permission

VIEW, MANAGE = ("hrm_cmpl_view", "hrm_cmpl_manage", "cmp_view", "cmp_manage"), ("hrm_cmpl_manage", "cmp_manage")
RESULTS = ("pending", "compliant", "non_compliant", "not_applicable")
# a generic social-compliance checklist (BSCI / SMETA / WRAP performance areas); the buyer's own
# code of conduct is added item by item. Items are i18n codes, rendered as hrm.cmpl.std.<code>.
STANDARD = (("social", "age_verification"), ("social", "no_forced_labour"), ("social", "working_hours"),
            ("social", "overtime_voluntary"), ("social", "minimum_wage_paid"), ("social", "payslips_issued"),
            ("social", "freedom_of_association"), ("social", "no_discrimination"), ("social", "grievance_channel"),
            ("social", "disciplinary_procedure"), ("hs", "fire_exits_clear"), ("hs", "fire_drills"),
            ("hs", "first_aid"), ("hs", "ppe_issued"), ("hs", "machine_guards"), ("hs", "chemical_storage"),
            ("environment", "waste_handling"), ("management", "policies_displayed"), ("management", "records_kept"))
ETHICS_CATEGORIES = ("harassment", "discrimination", "fraud", "bribery", "safety", "wages", "forced_or_child_labour",
                     "retaliation", "other")
ETHICS_STATUSES = ("received", "under_review", "substantiated", "unsubstantiated", "closed")


def today():
    return S.today().isoformat()


def can_view(user):
    return user_has_permission(user, VIEW)


def can_manage(user):
    return user_has_permission(user, MANAGE)


# ---- audits ---------------------------------------------------------------------------------------
def audits(f):
    rows = cmp.list_audits(f.get("scheme") or None, f.get("status") or None)
    if not rows:
        return rows
    conn = get_db()
    try:
        for a in rows:
            c = conn.execute("SELECT COUNT(*) AS n, SUM(CASE WHEN result!='pending' THEN 1 ELSE 0 END) AS done "
                             "FROM hrm_cmpl_checklist WHERE audit_id=?", (a["id"],)).fetchone()
            a["chk_total"], a["chk_done"] = c["n"] or 0, c["done"] or 0
            a["open_findings"] = conn.execute("SELECT COUNT(*) AS n FROM cmp_findings WHERE audit_id=? AND status IN "
                                              "('open','in_progress')", (a["id"],)).fetchone()["n"]
        return rows
    finally:
        conn.close()


def _clean_audit(form):
    data = {k: (form.get(k) or "").strip()[:200] for k in ("scheme", "audit_type", "site", "auditor", "buyer",
                                                           "grade", "status", "report_ref")}
    data["notes"] = (form.get("notes") or "").strip()[:2000]
    if data["status"] not in AUDIT_STATUS or (data["scheme"] and data["scheme"] not in SCHEMES):
        return None, "hrm.cmpl.err.bad_input"
    try:
        for k in ("scheduled_date", "conducted_date", "valid_until"):
            data[k] = S.iso(form.get(k)) or ""
    except S.Err:
        return None, "hrm.cmpl.err.date"
    return data, None


def create_audit(user, form):
    if not can_manage(user):
        return None, "hrm.cmpl.err.forbidden"
    data, err = _clean_audit(form)
    if err or not data["scheme"]:
        return None, err or "hrm.cmpl.err.required"
    aid = cmp.create_audit(data, user)
    _audit_row(user, "hrm_cmpl_audit_create", aid)
    return aid, None


def update_audit(user, aid, form):
    if not can_manage(user):
        return "hrm.cmpl.err.forbidden"
    if not cmp.get_audit(aid):
        return "hrm.cmpl.err.not_found"
    data, err = _clean_audit(form)
    if err:
        return err
    data.pop("scheme")                      # the scheme is the audit's identity (as on /compliance)
    cmp.update_audit(aid, data, user)
    _audit_row(user, "hrm_cmpl_audit_update", aid)
    return None


def _audit_row(user, action, ref):
    conn = get_db()
    try:
        S.audit(conn, user, action, str(ref))
        conn.commit()
    finally:
        conn.close()


def audit_detail(user, aid):
    """The whole audit for a compliance viewer; an action owner (no view right) gets only the
    findings that carry their own open actions, with only those actions, and no checklist."""
    b = cmp.get_audit(aid)
    if not b:
        return None
    b["full"] = can_view(user)
    conn = get_db()
    try:
        b["checklist"] = [dict(r) for r in conn.execute("SELECT * FROM hrm_cmpl_checklist WHERE audit_id=? "
                                                        "ORDER BY sort, id", (aid,))] if b["full"] else []
        t = today()
        for fnd in b["findings"]:
            fnd["actions"] = [dict(r) for r in conn.execute(
                "SELECT a.*, u.username AS owner_name FROM hrm_cmpl_actions a LEFT JOIN users u ON u.id=a.owner_user_id "
                "WHERE a.finding_id=? ORDER BY a.id", (fnd["id"],))]
            if not b["full"]:
                fnd["actions"] = [a for a in fnd["actions"] if a["owner_user_id"] == user["id"] and a["status"] != "done"]
            for a in fnd["actions"]:
                a["overdue"] = a["status"] != "done" and a["due_date"] and a["due_date"] < t
                a["can_update"] = a["status"] != "done" and (a["owner_user_id"] == user["id"] or can_manage(user))
        if not b["full"]:
            b["findings"] = [f for f in b["findings"] if f["actions"]]
        b["owners"] = [dict(r) for r in conn.execute("SELECT id, username, full_name FROM users WHERE is_active=1 "
                                                     "ORDER BY username")] if can_manage(user) else []
        b["chk_done"] = sum(1 for c in b["checklist"] if c["result"] != "pending")
        return b
    finally:
        conn.close()


def add_items(user, aid, form):
    if not can_manage(user):
        return "hrm.cmpl.err.forbidden"
    if not cmp.get_audit(aid):
        return "hrm.cmpl.err.not_found"
    conn = get_db()
    try:
        have = {r["item"] for r in conn.execute("SELECT item FROM hrm_cmpl_checklist WHERE audit_id=?", (aid,))}
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_cmpl_checklist WHERE audit_id=?", (aid,)).fetchone()["n"]
        if form.get("standard") == "1":
            items = [(a, "std:" + c) for a, c in STANDARD if "std:" + c not in have]
        else:
            item = (form.get("item") or "").strip()[:300]
            if not item:
                return "hrm.cmpl.err.required"
            items = [((form.get("area") or "").strip()[:80] or None, item)]
        for i, (area, item) in enumerate(items):
            conn.execute("INSERT INTO hrm_cmpl_checklist (audit_id, area, item, sort, result, created_at) "
                         "VALUES (?,?,?,?,'pending',?)", (aid, area, item, n + i + 1, utcnow()))
        S.audit(conn, user, "hrm_cmpl_checklist_add", f"audit {aid}: {len(items)}")
        conn.commit()
        return None
    finally:
        conn.close()


def set_item(user, iid, form):
    """Returns (audit_id, error). A non-compliant item may raise a finding on the audit."""
    result, note = form.get("result"), (form.get("note") or "").strip()[:1000] or None
    if not can_manage(user):
        return None, "hrm.cmpl.err.forbidden"
    if result not in RESULTS:
        return None, "hrm.cmpl.err.bad_input"
    conn = get_db()
    try:
        it = conn.execute("SELECT * FROM hrm_cmpl_checklist WHERE id=?", (iid,)).fetchone()
        if not it:
            return None, "hrm.cmpl.err.not_found"
        conn.execute("UPDATE hrm_cmpl_checklist SET result=?, note=?, checked_by=?, checked_at=? WHERE id=?",
                     (result, note, user["username"], utcnow(), iid))
        S.audit(conn, user, "hrm_cmpl_checklist_set", f"item {iid}: {result}")
        conn.commit()
        aid, raise_it = it["audit_id"], result == "non_compliant" and form.get("raise_finding") == "1" \
            and not it["finding_id"]
    finally:
        conn.close()
    if raise_it:
        sev = form.get("severity") if form.get("severity") in FINDING_SEVERITY else "minor"
        text = (it["item"][4:] if it["item"].startswith("std:") else it["item"]) + (f" — {note}" if note else "")
        cmp.add_finding(aid, {"clause": it["area"], "finding": text, "severity": sev, "owner": None,
                              "due_date": None}, user)
        conn = get_db()
        try:
            fid = conn.execute("SELECT MAX(id) AS id FROM cmp_findings WHERE audit_id=?", (aid,)).fetchone()["id"]
            conn.execute("UPDATE hrm_cmpl_checklist SET finding_id=? WHERE id=?", (fid, iid))
            conn.commit()
        finally:
            conn.close()
    return aid, None


def add_finding(user, aid, form):
    if not can_manage(user):
        return "hrm.cmpl.err.forbidden"
    text = (form.get("finding") or "").strip()[:2000]
    if not cmp.get_audit(aid) or not text or form.get("severity") not in FINDING_SEVERITY:
        return "hrm.cmpl.err.required"
    try:
        due = S.iso(form.get("due_date"))
    except S.Err:
        return "hrm.cmpl.err.date"
    cmp.add_finding(aid, {"clause": (form.get("clause") or "").strip()[:120], "finding": text,
                          "severity": form["severity"], "owner": (form.get("owner") or "").strip()[:120],
                          "due_date": due}, user)
    _audit_row(user, "hrm_cmpl_finding_add", f"audit {aid}")
    return None


def _finding(conn, fid):
    r = conn.execute("SELECT * FROM cmp_findings WHERE id=?", (fid,)).fetchone()
    return dict(r) if r else None


def set_finding(user, fid, form):
    """Returns (audit_id, error). A finding closes only when its actions are done."""
    status = form.get("status")
    if not can_manage(user):
        return None, "hrm.cmpl.err.forbidden"
    if status not in FINDING_STATUS:
        return None, "hrm.cmpl.err.bad_input"
    conn = get_db()
    try:
        f = _finding(conn, fid)
        if not f:
            return None, "hrm.cmpl.err.not_found"
        if status in ("closed", "verified") and conn.execute(
                "SELECT 1 FROM hrm_cmpl_actions WHERE finding_id=? AND status!='done'", (fid,)).fetchone():
            return f["audit_id"], "hrm.cmpl.err.actions_open"
    finally:
        conn.close()
    cmp.set_finding_status(fid, status, (form.get("evidence") or "").strip()[:2000] or None, user)
    _audit_row(user, "hrm_cmpl_finding_" + status, f"finding {fid}")
    return f["audit_id"], None


def add_action(user, fid, form):
    """Returns (audit_id, error)."""
    if not can_manage(user):
        return None, "hrm.cmpl.err.forbidden"
    desc, owner = (form.get("description") or "").strip()[:1000], S.to_int(form.get("owner_user_id"))
    try:
        due = S.iso(form.get("due_date"), required=True)
    except S.Err:
        return None, "hrm.cmpl.err.date"
    conn = get_db()
    try:
        f = _finding(conn, fid)
        if not f:
            return None, "hrm.cmpl.err.not_found"
        if not desc or not owner or not conn.execute("SELECT 1 FROM users WHERE id=? AND is_active=1",
                                                     (owner,)).fetchone():
            return f["audit_id"], "hrm.cmpl.err.required"
        aid = conn.execute("INSERT INTO hrm_cmpl_actions (finding_id, description, owner_user_id, due_date, status, "
                           "created_by, created_at) VALUES (?,?,?,?,'open',?,?)",
                           (fid, desc, owner, due, user["username"], utcnow())).lastrowid
        if f["status"] == "open":
            conn.execute("UPDATE cmp_findings SET status='in_progress' WHERE id=?", (fid,))
        B.to_users(conn, [B.username_of(conn, owner)], f"hrm:cmpl:act:{aid}", "Compliance action assigned to you",
                   f"Due {due}", f"/hr/compliance/audits/{f['audit_id']}")
        S.audit(conn, user, "hrm_cmpl_action_add", f"finding {fid} action {aid}")
        conn.commit()
        return f["audit_id"], None
    finally:
        conn.close()


def done_action(user, aid, note):
    """Returns (audit_id, error). The owner or a compliance manager closes an action with a note."""
    note = (note or "").strip()[:1000]
    conn = get_db()
    try:
        a = conn.execute("SELECT a.*, f.audit_id FROM hrm_cmpl_actions a JOIN cmp_findings f ON f.id=a.finding_id "
                         "WHERE a.id=?", (aid,)).fetchone()
        if not a or not (a["owner_user_id"] == user["id"] or can_manage(user)):
            return None, "hrm.cmpl.err.not_found"
        if a["status"] == "done":
            return a["audit_id"], "hrm.cmpl.err.closed"
        if not note:
            return a["audit_id"], "hrm.cmpl.err.done_note"
        conn.execute("UPDATE hrm_cmpl_actions SET status='done', done_note=?, done_by=?, done_at=? WHERE id=?",
                     (note, user["username"], utcnow(), aid))
        S.audit(conn, user, "hrm_cmpl_action_done", f"action {aid}")
        conn.commit()
        return a["audit_id"], None
    finally:
        conn.close()


def my_actions(user):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT a.*, f.audit_id, f.finding FROM hrm_cmpl_actions a JOIN cmp_findings f ON f.id=a.finding_id "
            "WHERE a.owner_user_id=? AND a.status!='done' ORDER BY a.due_date", (user["id"],))]
    finally:
        conn.close()


# ---- ethics (anonymous) -------------------------------------------------------------------------
def _hash(key):
    return hashlib.sha256(("tc-ethics:" + "".join(str(key or "").upper().split())).encode()).hexdigest()


def new_key():
    alpha = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"            # no 0/O/1/I to misread
    return "ETH-" + "-".join("".join(secrets.choice(alpha) for _ in range(4)) for _ in range(4))


def submit(form):
    """Returns (case_key, error). Deliberately takes no user: the row cannot learn who sent it."""
    cat, text = form.get("category"), (form.get("description") or "").strip()[:6000]
    if cat not in ETHICS_CATEGORIES or len(text) < 10:
        return None, "hrm.cmpl.err.eth_required"
    key = new_key()
    conn = get_db()
    try:
        conn.execute("INSERT INTO hrm_ethics_reports (key_hash, category, description, location_hint, status, "
                     "received_on, updated_on) VALUES (?,?,?,?,'received',?,?)",
                     (_hash(key), cat, text, (form.get("location_hint") or "").strip()[:200] or None, today(), today()))
        conn.commit()            # no audit row: an audit row carries the username and the time
        return key, None
    finally:
        conn.close()


def submit_paper(user, form):
    """The ethics officer types in a report that came on paper or by word of mouth (a worker without an
    account). Same record and case key; only the officer is audited, never who brought it."""
    if not user_has_permission(user, "hrm_ethics_manage"):
        return None, "hrm.cmpl.err.forbidden"
    key, err = submit(form)
    if err:
        return None, err
    conn = get_db()
    try:
        rid = _by_key(conn, key)["id"]
        conn.execute("UPDATE hrm_ethics_reports SET source='paper' WHERE id=?", (rid,))
        S.audit(conn, user, "hrm_ethics_paper", f"report {rid}: typed in from paper")
        conn.commit()
        return key, None
    finally:
        conn.close()


def _by_key(conn, key):
    r = conn.execute("SELECT * FROM hrm_ethics_reports WHERE key_hash=?", (_hash(key),)).fetchone()
    return dict(r) if r else None


def _msgs(conn, rid):
    return [dict(r) for r in conn.execute("SELECT direction, body, sent_on FROM hrm_ethics_msgs WHERE report_id=? "
                                          "ORDER BY id", (rid,))]


def follow(key):
    """What the reporter may see: category, status, days, the conversation. Never the handler note."""
    if not key or len(str(key)) > 40:
        return None
    conn = get_db()
    try:
        r = _by_key(conn, key)
        if not r:
            return None
        return {"category": r["category"], "status": r["status"], "received_on": r["received_on"],
                "updated_on": r["updated_on"], "msgs": _msgs(conn, r["id"]), "closed": r["status"] == "closed"}
    finally:
        conn.close()


def follow_reply(key, body):
    body = (body or "").strip()[:4000]
    if not body:
        return "hrm.cmpl.err.required"
    conn = get_db()
    try:
        r = _by_key(conn, key) if key and len(str(key)) <= 40 else None
        if not r:
            return "hrm.cmpl.err.eth_key"
        if r["status"] == "closed":
            return "hrm.cmpl.err.closed"
        conn.execute("INSERT INTO hrm_ethics_msgs (report_id, direction, body, sent_on) VALUES (?,?,?,?)",
                     (r["id"], "reporter", body, today()))
        conn.execute("UPDATE hrm_ethics_reports SET updated_on=?, bell_on=NULL WHERE id=?", (today(), r["id"]))
        conn.commit()
        return None
    finally:
        conn.close()


def inbox(user, f):
    if not user_has_permission(user, ("hrm_ethics_view", "hrm_ethics_manage")):
        return []
    where, args = [], []
    for k in ("status", "category"):
        if f.get(k):
            where.append(f"{k}=?")
            args.append(f[k])
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, category, status, received_on, updated_on, closed_on, substr(description, 1, 140) AS excerpt, "
            "(SELECT COUNT(*) FROM hrm_ethics_msgs m WHERE m.report_id=hrm_ethics_reports.id) AS msgs "
            "FROM hrm_ethics_reports" + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY id DESC LIMIT 500", args)]
    finally:
        conn.close()


def report(user, rid):
    if not user_has_permission(user, ("hrm_ethics_view", "hrm_ethics_manage")):
        return None
    conn = get_db()
    try:
        r = conn.execute("SELECT id, category, description, location_hint, status, source, handler_note, received_on, "
                         "updated_on, closed_on FROM hrm_ethics_reports WHERE id=?", (rid,)).fetchone()
        return dict(dict(r), msgs=_msgs(conn, rid)) if r else None
    finally:
        conn.close()


def update_report(user, rid, form):
    if not user_has_permission(user, "hrm_ethics_manage"):
        return "hrm.cmpl.err.forbidden"
    status, reply = form.get("status"), (form.get("reply") or "").strip()[:4000]
    if status not in ETHICS_STATUSES:
        return "hrm.cmpl.err.bad_input"
    conn = get_db()
    try:
        r = conn.execute("SELECT id, status FROM hrm_ethics_reports WHERE id=?", (rid,)).fetchone()
        if not r:
            return "hrm.cmpl.err.not_found"
        conn.execute("UPDATE hrm_ethics_reports SET status=?, handler_note=?, updated_on=?, closed_on=? WHERE id=?",
                     (status, (form.get("handler_note") or "").strip()[:4000] or None, today(),
                      today() if status == "closed" else None, rid))
        if reply:
            conn.execute("INSERT INTO hrm_ethics_msgs (report_id, direction, body, sent_on) VALUES (?,?,?,?)",
                         (rid, "officer", reply, today()))
        S.audit(conn, user, "hrm_ethics_update", f"report {rid}: {status}")    # the officer, never the reporter
        conn.commit()
        return None
    finally:
        conn.close()


# ---- sweep / cross-surface ----------------------------------------------------------------------
def sweep():
    """Overdue compliance actions -> their owner; new ethics reports / replies -> one aggregated
    bell a day to the ethics officers (never at submission time)."""
    conn = get_db()
    try:
        t = today()
        for a in conn.execute("SELECT a.id, a.owner_user_id, a.due_date, f.audit_id FROM hrm_cmpl_actions a JOIN "
                              "cmp_findings f ON f.id=a.finding_id WHERE a.status!='done' AND a.due_date<?", (t,)).fetchall():
            B.to_users(conn, [B.username_of(conn, a["owner_user_id"])], f"hrm:cmpl:overdue:{a['id']}:{a['due_date']}",
                       "Compliance action overdue", f"Was due {a['due_date']}", f"/hr/compliance/audits/{a['audit_id']}")
        # one bell per Cairo day, for what arrived on earlier days only: today's reports / replies wait
        # for tomorrow's bell, so the bell time never points at the moment of submission
        pend = "bell_on IS NULL AND COALESCE(updated_on, received_on) < ?"
        n = conn.execute(f"SELECT COUNT(*) AS n FROM hrm_ethics_reports WHERE {pend}", (t,)).fetchone()["n"]
        if n:
            B.to_perm(conn, "hrm_ethics_manage", f"hrm:eth:{t}", "Ethics channel",
                      f"{n} new ethics report(s) or replies", "/hr/ethics/inbox")
            conn.execute(f"UPDATE hrm_ethics_reports SET bell_on=? WHERE {pend}", (t, t))
        conn.commit()
        return n
    finally:
        conn.close()


def search(user, q, lang="en"):
    """Audits for an HR compliance user who does not already get them from /compliance's search."""
    if not user_has_permission(user, ("hrm_cmpl_view", "hrm_cmpl_manage")) or user_has_permission(user, "cmp_view") \
            or len((q or "").strip()) < 2:
        return []
    ql = q.strip().lower()
    return [{"type": "Compliance audit", "name": f"{a['ref']} · {a['scheme']}", "sub": a["site"] or "",
             "url": f"/hr/compliance/audits/{a['id']}"}
            for a in cmp.list_audits() if ql in f"{a['ref']} {a['scheme']} {a['site'] or ''}".lower()][:10]


def work_items(user):
    out = []
    n = len(my_actions(user))
    if n:
        out.append(("hrm.cmpl.mw.actions", "Compliance actions assigned to me", n, "/hr/compliance/audits"))
    if user_has_permission(user, "hrm_ethics_manage"):
        conn = get_db()
        try:
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_ethics_reports WHERE status='received'").fetchone()["n"]
        finally:
            conn.close()
        if n:
            out.append(("hrm.cmpl.mw.ethics", "Ethics reports to review", n, "/hr/ethics/inbox?status=received"))
    return out
